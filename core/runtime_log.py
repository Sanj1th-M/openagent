"""
Persistent, thread-safe, secret-redacting runtime logging and environment
diagnostics for OpenAgent / Jarvis.

Design goals:
  • Never crash the caller — every logging and initialization path fails safely.
  • Never expose secrets — API keys, bearer tokens, passwords, and raw audio
    or conversation payloads are redacted or excluded.
  • User-writable storage — logs live under the OS user data directory
    (e.g. %LOCALAPPDATA%/OpenAgent/logs on Windows), with temp-dir fallback.
  • Low overhead on audio paths — RateLimitedLogger aggregates high-frequency
    events (dropped frames, threshold misses, PortAudio status flags).
"""
from __future__ import annotations

import logging
import os
import platform
import re
import stat
import sys
import tempfile
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable

DEFAULT_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB per file
DEFAULT_BACKUP_COUNT = 5
MAX_LOG_LINE_LEN = 2000

_LOGGER_NAME = "openagent.runtime"
_INIT_LOCK = threading.Lock()
_ENV_LOCK = threading.Lock()
_CONFIGURED_LOG_FILE: Path | None = None
_ACTIVE_HANDLER: logging.Handler | None = None
_EXTRA_SECRETS: set[str] = set()

_SECRET_ENV_VARS = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
    "ELEVENLABS_API_KEY",
    "OPENROUTER_API_KEY",
    "ANTHROPIC_API_KEY",
)

_CREDENTIAL_FIELDS = (
    r"gemini_api_key|google_api_key|api[_-]?key|x[-_]api[-_]key|xi-api-key|"
    r"access[_-]?token|auth[_-]?token|refresh[_-]?token|id[_-]?token|session[_-]?token|"
    r"client[_-]?secret|private[_-]?key|authorization|bearer|token|secret|password|passwd"
)

# Patterns matched case-insensitively or structurally to scrub accidental leaks
# in exception messages, URLs, or third-party library errors.
_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Google / Gemini API keys
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "[REDACTED_KEY]"),
    # OpenAI / Anthropic / generic sk- tokens
    (re.compile(r"\bsk-(?:proj-|ant-)?[0-9A-Za-z_\-]{16,}"), "[REDACTED_TOKEN]"),
    # Bearer / Authorization tokens
    (re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=\-]{8,}"), r"\1 [REDACTED_TOKEN]"),
    # Match quoted values before query parameters can strip their escapes.
    # Without a closing quote, consume through the line boundary, including
    # any dangling backslash, and close the replacement for repeated sanitization.
    (
        re.compile(
            rf"""(?i)(["']?\b(?:{_CREDENTIAL_FIELDS})\b["']?\s*[:=]\s*)(?=(["']))"""
            rf"""(?:"(?:[^"\\\r\n]|\\(?:(?="\s+\b(?:{_CREDENTIAL_FIELDS})\b\s*[:=]\s*")|[^\r\n]))*"|"""
            rf"""'(?:[^'\\\r\n]|\\(?:(?='\s+\b(?:{_CREDENTIAL_FIELDS})\b\s*[:=]\s*')|[^\r\n]))*'|"""
            r"""[^\r\n]*)"""
        ),
        r"\1\2[REDACTED]\2",
    ),
    # URL query parameters holding keys/tokens
    (
        re.compile(
            rf"(?i)([?&](?:{_CREDENTIAL_FIELDS}|key|auth)=)[^&\s'\"]+"
        ),
        r"\1[REDACTED]",
    ),
    # Unquoted key-value pairs in text (keep existing [REDACTED*] markers intact).
    (
        re.compile(
            rf"(?i)(['\"]?\b(?:{_CREDENTIAL_FIELDS})\b['\"]?\s*[:=]\s*)"
            r"(?:[^\s,'\"&;}\]\[]|\[(?:REDACTED(?:_KEY|_TOKEN)?\]|(?!REDACTED(?:_KEY|_TOKEN)?\])))+"
        ),
        r"\1[REDACTED]",
    ),
)


def register_secret(secret: str | None) -> None:
    """Register an exact secret value to be scrubbed from all log output."""
    if not secret or not isinstance(secret, str):
        return
    cleaned = secret.strip()
    if len(cleaned) < 8:
        return
    with _ENV_LOCK:
        _EXTRA_SECRETS.add(cleaned)


def _known_secrets() -> tuple[str, ...]:
    secrets: set[str] = set()
    for var in _SECRET_ENV_VARS:
        val = (os.environ.get(var) or "").strip()
        if len(val) >= 8:
            secrets.add(val)
    with _ENV_LOCK:
        secrets.update(_EXTRA_SECRETS)
    return tuple(sorted(secrets, key=len, reverse=True))


def sanitize_text(text: Any, max_len: int = MAX_LOG_LINE_LEN) -> str:
    """Scrub secrets/credentials and bound line length. Never raises."""
    try:
        out = str(text)
    except Exception:
        return "<unprintable>"

    for secret in _known_secrets():
        if secret in out:
            out = out.replace(secret, "[REDACTED]")

    for pattern, repl in _REDACT_PATTERNS:
        out = pattern.sub(repl, out)

    out = out.replace("\r", " ").replace("\n", " | ")
    if max_len > 0 and len(out) > max_len:
        out = out[: max_len - 15] + "…[truncated]"
    return out


def format_exception(exc: BaseException) -> str:
    """Return a sanitized, single-line exception summary."""
    try:
        detail = sanitize_text(str(exc))
        name = type(exc).__name__
        return f"{name}: {detail}" if detail else name
    except Exception:
        return type(exc).__name__


# ---------------------------------------------------------------------------
# Luhn card detection & typed-input / action-parameter scrubbing
# ---------------------------------------------------------------------------
# Bounded, non-overlapping digit runs optionally separated by a single space or
# hyphen. Avoids adjacent alphanumeric tokens (hashes, IDs, timestamps).
_CARD_CANDIDATE_RE = re.compile(r"(?<![0-9A-Za-z])(?:\d[ -]?){12,18}\d(?![0-9A-Za-z])")
_CREDENTIAL_TOKEN_RES: tuple[re.Pattern[str], ...] = (
    _REDACT_PATTERNS[0][0],  # Google / Gemini API keys
    _REDACT_PATTERNS[1][0],  # OpenAI / Anthropic / sk- tokens
    _REDACT_PATTERNS[2][0],  # Bearer / Basic auth tokens
)

_ALWAYS_REDACTED_PARAM_KEYS = frozenset({
    "text",
    "value",
    "password",
    "passwd",
    "token",
    "secret",
    "api_key",
    "key_value",
})
_SAFE_SCALAR_PARAM_KEYS = frozenset({
    "action",
    "x",
    "y",
    "x1",
    "y1",
    "x2",
    "y2",
    "button",
    "clicks",
    "direction",
    "amount",
    "seconds",
    "clear_first",
    "confirmed",
})
_KEY_SPEC_PARAM_KEYS = frozenset({"keys", "key"})
_TEXT_META_PARAM_KEYS = frozenset({
    "title",
    "description",
    "path",
    "app_name",
    "type",
    "field",
})


def is_luhn_number(digits: str) -> bool:
    """Return True when `digits` is a 13-19 digit Luhn-valid card number."""
    if not isinstance(digits, str):
        return False
    if not (13 <= len(digits) <= 19) or not (digits.isascii() and digits.isdigit()):
        return False
    if len(set(digits)) <= 1:
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        d = ord(ch) - 48
        if idx % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return (total % 10) == 0


def contains_luhn_card(text: Any) -> bool:
    """Return True if `text` contains a Luhn-valid payment card number."""
    try:
        raw = "" if text is None else str(text)
    except Exception:
        return False
    for match in _CARD_CANDIDATE_RE.finditer(raw):
        digits = match.group(0).replace(" ", "").replace("-", "")
        if is_luhn_number(digits):
            return True
    return False


def redact_luhn_cards(text: Any) -> str:
    """Replace Luhn-valid payment card numbers in `text` with `[REDACTED_CARD]`."""
    try:
        raw = "" if text is None else str(text)
    except Exception:
        return "<unprintable>"

    def _replace(match: re.Match[str]) -> str:
        digits = match.group(0).replace(" ", "").replace("-", "")
        return "[REDACTED_CARD]" if is_luhn_number(digits) else match.group(0)

    return _CARD_CANDIDATE_RE.sub(_replace, raw)


def scrub_log_text(text: Any, max_len: int = MAX_LOG_LINE_LEN) -> str:
    """Redact Luhn card numbers and credentials before truncating for logs."""
    return sanitize_text(redact_luhn_cards(text), max_len=max_len)


def classify_typed_text(text: Any) -> str:
    """Classify text shape without exposing any character of the content."""
    try:
        raw = "" if text is None else str(text)
    except Exception:
        return "unprintable"
    if not raw:
        return "empty"
    if contains_luhn_card(raw):
        return "card"
    if any(secret in raw for secret in _known_secrets()):
        return "secret"
    if any(rx.search(raw) for rx in _CREDENTIAL_TOKEN_RES):
        return "secret"
    stripped = raw.strip()
    if stripped and stripped.isascii() and stripped.isdigit():
        return "digits"
    if "\n" in raw or "\r" in raw:
        return "multiline"
    return "text"


def describe_redacted_text(text: Any, *, kind: str | None = None) -> str:
    """Return a non-leaking placeholder such as `[typed 12 chars: text]`."""
    try:
        raw = "" if text is None else str(text)
    except Exception:
        return "[typed ? chars: unprintable]"
    resolved_kind = kind if kind is not None else classify_typed_text(raw)
    return f"[typed {len(raw)} chars: {resolved_kind}]"


def scrub_action_params(params: dict[str, Any] | None) -> dict[str, Any]:
    """Return a log-safe copy of computer-control parameters (fail-closed on unknown keys)."""
    if not isinstance(params, dict):
        return {}
    safe: dict[str, Any] = {}
    for raw_key, val in params.items():
        key = str(raw_key)
        key_lower = key.lower()
        if key_lower in _ALWAYS_REDACTED_PARAM_KEYS:
            safe[key] = describe_redacted_text(val)
        elif key_lower in _KEY_SPEC_PARAM_KEYS:
            if isinstance(val, (list, tuple)):
                joined = "+".join(str(part) for part in val)
            else:
                joined = "" if val is None else str(val)
            if len(joined) > 32 or contains_luhn_card(joined):
                safe[key] = describe_redacted_text(joined)
            else:
                safe[key] = scrub_log_text(joined, max_len=40)
        elif key_lower in _SAFE_SCALAR_PARAM_KEYS:
            if val is None or isinstance(val, (bool, int, float)):
                safe[key] = val
            else:
                safe[key] = scrub_log_text(val, max_len=40)
        elif key_lower in _TEXT_META_PARAM_KEYS:
            safe[key] = scrub_log_text(val, max_len=120)
        else:
            safe[key] = describe_redacted_text(val, kind="redacted")
    return safe


class _RedactingFilter(logging.Filter):
    """Sanitize formatted log records and inject default component metadata."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "component"):
            record.component = "runtime"  # type: ignore[attr-defined]
        try:
            msg = record.getMessage()
            record.msg = sanitize_text(msg)
            record.args = ()
        except Exception:
            record.msg = "<log-format-error>"
            record.args = ()
        return True


class _SafeRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that refuses symlinks and swallows filesystem/encoding errors."""

    def _open(self):
        if Path(self.baseFilename).is_symlink():
            raise PermissionError("Refusing symlinked log file")
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | (os.O_TRUNC if "w" in self.mode else os.O_APPEND)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        fd = os.open(self.baseFilename, flags, 0o600)
        try:
            return os.fdopen(fd, self.mode, encoding=self.encoding, errors=self.errors)
        except Exception:
            os.close(fd)
            raise

    def handleError(self, record: logging.LogRecord) -> None:  # pragma: no cover
        return

    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
        except Exception:
            pass


def _is_safe_owned_dir(path: Path) -> bool:
    """Reject symlinks and directories owned by another user (POSIX)."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    getuid = getattr(os, "getuid", None)
    if getuid is not None and st.st_uid != getuid():
        return False
    return True


def _probe_writable_dir(cand: Path, private_mode: bool = False) -> bool:
    """Create/validate `cand` and atomically probe writability without following symlinks."""
    if cand.is_symlink():
        return False
    if cand.exists():
        if not _is_safe_owned_dir(cand):
            return False
    else:
        cand.mkdir(mode=0o700 if private_mode else 0o755, parents=True, exist_ok=True)
        if not _is_safe_owned_dir(cand):
            return False

    probe = cand / ".write_probe"
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(probe), flags, 0o600)
    try:
        pass
    finally:
        os.close(fd)
        probe.unlink(missing_ok=True)
    return True


def get_log_dir(override: str | Path | None = None) -> Path:
    """Return a user-writable log directory, creating it if possible."""
    candidates: list[tuple[Path, bool]] = []
    if override is not None:
        candidates.append((Path(override), False))
    env_dir = (os.environ.get("OPENAGENT_LOG_DIR") or "").strip()
    if env_dir:
        candidates.append((Path(env_dir), False))

    system = platform.system()
    if system == "Windows":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        candidates.append((base / "OpenAgent" / "logs", False))
    elif system == "Darwin":
        candidates.append((Path.home() / "Library" / "Application Support" / "OpenAgent" / "logs", False))
    else:
        base = Path(
            os.environ.get("XDG_STATE_HOME")
            or os.environ.get("XDG_DATA_HOME")
            or (Path.home() / ".local" / "state")
        )
        candidates.append((base / "openagent" / "logs", False))

    candidates.append((Path(tempfile.gettempdir()) / "openagent-logs", True))

    for cand, is_shared_tmp in candidates:
        try:
            if _probe_writable_dir(cand, private_mode=is_shared_tmp):
                return cand
        except Exception:
            continue

    private_tmp = Path(tempfile.mkdtemp(prefix="openagent-logs-"))
    if not _is_safe_owned_dir(private_tmp):
        raise PermissionError("No safe writable log directory available")
    return private_tmp


def get_log_file() -> Path | None:
    """Return the active rotating log file path, or None if file logging is inactive."""
    with _INIT_LOCK:
        return _CONFIGURED_LOG_FILE


def init_logging(
    log_dir: str | Path | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
    level: int = logging.INFO,
    force: bool = False,
) -> Path | None:
    """Initialize rotating file logging for OpenAgent. Idempotent and never raises."""
    global _CONFIGURED_LOG_FILE, _ACTIVE_HANDLER
    with _INIT_LOCK:
        if _ACTIVE_HANDLER is not None and not force:
            return _CONFIGURED_LOG_FILE

        logger = logging.getLogger(_LOGGER_NAME)
        logger.setLevel(level)
        logger.propagate = False

        if _ACTIVE_HANDLER is not None:
            try:
                logger.removeHandler(_ACTIVE_HANDLER)
                _ACTIVE_HANDLER.close()
            except Exception:
                pass
            _ACTIVE_HANDLER = None
            _CONFIGURED_LOG_FILE = None

        # Remove any stray NullHandlers before attaching fresh handler
        for existing in list(logger.handlers):
            try:
                logger.removeHandler(existing)
                existing.close()
            except Exception:
                pass

        try:
            target_dir = get_log_dir(override=log_dir)
            log_path = target_dir / "openagent.log"
            if log_path.is_symlink():
                raise PermissionError("Refusing symlinked log file")
            handler = _SafeRotatingFileHandler(
                log_path,
                maxBytes=max(1024, int(max_bytes)),
                backupCount=max(1, int(backup_count)),
                encoding="utf-8",
                errors="replace",
                delay=False,
            )
            handler.setLevel(level)
            handler.setFormatter(
                logging.Formatter(
                    fmt="%(asctime)s.%(msecs)03d %(levelname)s [%(component)s] [%(threadName)s] %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S",
                )
            )
            handler.addFilter(_RedactingFilter())
            logger.addHandler(handler)
            _ACTIVE_HANDLER = handler
            _CONFIGURED_LOG_FILE = log_path
            return log_path
        except Exception:
            try:
                logger.addHandler(logging.NullHandler())
            except Exception:
                pass
            _ACTIVE_HANDLER = None
            _CONFIGURED_LOG_FILE = None
            return None


def shutdown_logging() -> None:
    """Flush and close the active log handler. Safe to call multiple times."""
    global _ACTIVE_HANDLER, _CONFIGURED_LOG_FILE
    with _INIT_LOCK:
        logger = logging.getLogger(_LOGGER_NAME)
        if _ACTIVE_HANDLER is not None:
            try:
                _ACTIVE_HANDLER.flush()
            except Exception:
                pass
            try:
                logger.removeHandler(_ACTIVE_HANDLER)
                _ACTIVE_HANDLER.close()
            except Exception:
                pass
            _ACTIVE_HANDLER = None
        _CONFIGURED_LOG_FILE = None


class ComponentLogger:
    """Thin component-tagged logger whose methods never raise."""

    def __init__(self, component: str):
        self._component = component

    def _log(self, level: int, msg: str) -> None:
        try:
            safe_msg = sanitize_text(msg)
            logger = logging.getLogger(_LOGGER_NAME)
            if not logger.handlers:
                logger.addHandler(logging.NullHandler())
            logger.log(level, safe_msg, extra={"component": self._component})
        except Exception:
            pass

    def debug(self, msg: str) -> None:
        self._log(logging.DEBUG, msg)

    def info(self, msg: str) -> None:
        self._log(logging.INFO, msg)

    def warning(self, msg: str) -> None:
        self._log(logging.WARNING, msg)

    def error(self, msg: str) -> None:
        self._log(logging.ERROR, msg)

    def exception_safe(self, prefix: str, exc: BaseException, level: int = logging.ERROR) -> None:
        self._log(level, f"{prefix}: {format_exception(exc)}")


def get_logger(component: str) -> ComponentLogger:
    """Return a safe, component-tagged logger."""
    return ComponentLogger(component)


class RateLimitedLogger:
    """Aggregate high-frequency events so logs stay bounded without losing counts."""

    def __init__(self, logger: ComponentLogger, interval_s: float = 5.0):
        self._logger = logger
        self._interval_s = max(0.0, float(interval_s))
        self._lock = threading.Lock()
        self._state: dict[str, dict[str, Any]] = {}

    def record(
        self,
        key: str,
        level: int,
        builder: Callable[[int, dict[str, Any]], str],
        **meta: Any,
    ) -> bool:
        """Record an event occurrence; emit at most once per `interval_s` per `key`.

        Returns True if a log line was emitted on this call.
        """
        now = time.monotonic()
        emit_msg: str | None = None
        with self._lock:
            entry = self._state.get(key)
            if entry is None:
                entry = {"last_emit": 0.0, "suppressed": 0, "meta": {}}
                self._state[key] = entry
            for mk, mv in meta.items():
                if isinstance(mv, (int, float)) and isinstance(entry["meta"].get(mk), (int, float)):
                    entry["meta"][mk] = max(entry["meta"][mk], mv)
                else:
                    entry["meta"][mk] = mv

            if entry["last_emit"] == 0.0 or (now - entry["last_emit"]) >= self._interval_s:
                suppressed = int(entry["suppressed"])
                merged_meta = dict(entry["meta"])
                entry["suppressed"] = 0
                entry["meta"] = {}
                entry["last_emit"] = now
                try:
                    emit_msg = builder(suppressed, merged_meta)
                except Exception:
                    emit_msg = key
            else:
                entry["suppressed"] = int(entry["suppressed"]) + 1

        if emit_msg is not None:
            self._logger._log(level, emit_msg)
            return True
        return False


def get_project_root(project_root: Path | None = None) -> Path:
    """Return the repository/application root without relying on CWD."""
    if project_root is not None:
        return Path(project_root)
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def find_project_venv_python(
    project_root: Path | None = None,
    *,
    windowless: bool = False,
) -> Path | None:
    """Locate the project `.venv` Python executable if present on disk."""
    root = get_project_root(project_root)
    venv_dir = root / ".venv"
    system = platform.system()
    if system == "Windows":
        if windowless:
            candidates = (
                venv_dir / "Scripts" / "pythonw.exe",
                venv_dir / "Scripts" / "python.exe",
            )
        else:
            candidates = (venv_dir / "Scripts" / "python.exe",)
    elif system in {"Linux", "Darwin"}:
        candidates = (
            venv_dir / "bin" / "python",
            venv_dir / "bin" / "python3",
        )
    else:
        # Never select a foreign-platform executable that cannot run here.
        return None
    for candidate in candidates:
        if _safe_is_file(candidate):
            return candidate
    return None


def _norm_abspath(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _is_path_within(child: str | Path, parent: str | Path) -> bool:
    child_norm = _norm_abspath(child)
    parent_norm = _norm_abspath(parent)
    try:
        return os.path.commonpath([child_norm, parent_norm]) == parent_norm
    except ValueError:
        return False


def is_interpreter_in_project_venv(
    executable: str | Path | None = None,
    project_root: Path | None = None,
) -> bool:
    """Return True if *executable* resides inside `<project_root>/.venv`.

    Avoids resolving symlinks on *executable* because POSIX virtualenvs use a
    symlinked `bin/python` pointing to the base interpreter.
    """
    root = get_project_root(project_root)
    venv_dir = root / ".venv"
    exe = executable or sys.executable
    if exe and _is_path_within(exe, venv_dir):
        return True
    if executable is None and sys.prefix:
        return _norm_abspath(sys.prefix) == _norm_abspath(venv_dir)
    return False


def _match_console_or_windowless(exe: str, *, windowless: bool) -> str:
    """Switch between `python.exe` and `pythonw.exe` in the same directory when present."""
    p = Path(exe)
    name_lower = p.name.lower()
    if windowless and name_lower == "python.exe":
        sibling = p.with_name("pythonw.exe")
        if _safe_is_file(sibling):
            return str(sibling)
    elif not windowless and name_lower == "pythonw.exe":
        sibling = p.with_name("python.exe")
        if _safe_is_file(sibling):
            return str(sibling)
    return exe


def resolve_project_python(
    *,
    windowless: bool = False,
    project_root: Path | None = None,
    executable: str | None = None,
) -> str:
    """Return the explicit Python interpreter path for OpenAgent subprocesses and launches.

    Prefers the project's `.venv` when present; otherwise uses the active
    `sys.executable` (switching between `python.exe` and `pythonw.exe` as
    requested when the sibling exists). Never returns a bare `'python'` command.
    """
    exe = executable or sys.executable
    if getattr(sys, "frozen", False):
        return exe

    root = get_project_root(project_root)
    if is_interpreter_in_project_venv(exe, root):
        return _match_console_or_windowless(exe, windowless=windowless)

    venv_py = find_project_venv_python(root, windowless=windowless)
    if venv_py is not None:
        return str(venv_py)

    return _match_console_or_windowless(exe, windowless=windowless)


def check_python_environment(
    wake_enabled: bool,
    wake_installed_fn: Callable[[], bool] | None = None,
    wake_ready_fn: Callable[[], bool] | None = None,
    project_root: Path | None = None,
    executable: str | None = None,
) -> dict[str, Any]:
    """Inspect the active Python interpreter and wake-word readiness.

    Detects mismatches such as running from system Python instead of the
    project's `.venv`, which can silently disable wake-word mode when models
    are installed only in `.venv`. Never modifies anything.
    """
    exe = executable or sys.executable
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    root = get_project_root(project_root)
    venv_py = find_project_venv_python(root, windowless=False)
    expected_venv: str | None = str(venv_py) if venv_py is not None else None

    if expected_venv is not None:
        in_venv = is_interpreter_in_project_venv(exe, root)
    else:
        exe_parts = {part.lower() for part in Path(exe).parts}
        in_venv = (
            executable is None and sys.prefix != getattr(sys, "base_prefix", sys.prefix)
        ) or bool(exe_parts & {".venv", "venv"})

    wake_installed = False
    wake_ready = False
    if wake_installed_fn is not None:
        try:
            wake_installed = bool(wake_installed_fn())
        except Exception:
            wake_installed = False
    if wake_ready_fn is not None:
        try:
            wake_ready = bool(wake_ready_fn())
        except Exception:
            wake_ready = False

    warning: str | None = None
    if wake_enabled and not wake_ready:
        if expected_venv and not in_venv:
            warning = (
                f"Wake word is enabled, but models are not ready in active interpreter "
                f"'{exe}' (Python {py_ver}, installed={wake_installed}, ready={wake_ready}). "
                f"Launch using project virtualenv '{expected_venv}' or download models for this interpreter."
            )
        else:
            warning = (
                f"Wake word is enabled, but models are not ready in active interpreter "
                f"'{exe}' (Python {py_ver}, installed={wake_installed}, ready={wake_ready})."
            )
    elif expected_venv and not in_venv:
        warning = (
            f"Running outside project virtualenv via '{exe}' (Python {py_ver}); "
            f"expected '{expected_venv}'."
        )

    return {
        "interpreter": exe,
        "python_version": py_ver,
        "in_venv": in_venv,
        "expected_venv": expected_venv,
        "wake_enabled": bool(wake_enabled),
        "wake_installed": wake_installed,
        "wake_ready": wake_ready,
        "warning": warning,
    }
