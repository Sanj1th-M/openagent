---
name: openagent-engineering
description: >-
  Use this skill before designing, implementing, modifying, or testing any
  feature or fix in the openagent repository. Enforces architecture awareness,
  secure coding controls, testing standards, and CI/CodeQL/CodeRabbit readiness
  grounded in verified repository history.
---

# openagent Engineering Skill

## 1. Skill Purpose

Use this skill whenever an AI coding agent designs, implements, modifies, refactors, documents, or tests code in the `openagent` repository (`Sanj1th-M/openagent`).

Its purpose is to eliminate recurring review, security, concurrency, and CI failures **before** opening a pull request by encoding verified lessons from:
- Historical merged and closed pull requests (`#1`–`#10`).
- CodeQL code-scanning alerts (`#1`–`#25`, `#38`–`#39`, plus PR-scoped alerts `#26`–`#37`).
- CodeRabbit automated review findings.
- GitHub Actions workflow runs (`.github/workflows/ci.yml` and `.github/workflows/security.yml`).

This skill supplements—and must remain consistent with—root `AGENTS.md`, `docs/ARCHITECTURE.md`, `docs/SECURITY.md`, `docs/TESTING.md`, `docs/API.md`, `docs/CONFIGURATION.md`, and `docs/development/CODING_STANDARDS.md`.

---

## 2. Historical Failure Patterns (Verified Evidence)

Every pattern below is backed by repository history, CodeQL alerts, CodeRabbit threads, or CI runs.

### A. Clear-Text Logging & Credential Redaction Edge Cases
- **Unredacted diagnostics / exceptions / device labels** (CodeQL `#2`–`#14` [dismissed], `#36`–`#37` [fixed in PR `#9`], `#38`–`#39` [currently **open** at `main.py:2295` and `main.py:2566`]):
  - Logging raw exception strings, config/device values (`_mic_name`, `_spk_name`), CLI commands, or API error payloads triggered CodeQL `py/clear-text-logging-sensitive-data` and CodeRabbit CWE-532 findings.
  - Note that in PR `#9` (`76fb744`, `09e16c2`), logging constant source/mode labels and omitting saved device names from `self._audio_log` resolved CodeQL alerts `#36`/`#37` on the runtime log path, while `print()` calls at `main.py:2295` and `main.py:2566` remain open alerts `#38`/`#39` on `main`.
- **Autofix regressions that destroy observability** (PR `#9`, commit `7e6042e` → fixed in `dc79f39`):
  - Copilot Autofix replaced `logger.log(level, safe_msg, ...)` with `logger.log(level, "[redacted event]", ...)` in `core/runtime_log.py`, silently discarding all runtime diagnostics. CodeRabbit caught this in PR `#9` Thread 7.
- **Regex redaction bypasses under quoting, escaping, ordering, and continuations** (PR `#4` Threads 4–13, 16–17, 19, 22, 24; PR `#9` Thread 2; PR `#10` Threads 1, 3, 4):
  - **Pattern ordering**: URL query-parameter matching running before quoted-credential matching stripped partial query parameters inside quoted URLs (fixed in PR `#10`, `891e66d`).
  - **Unregistered / multi-word / JSON-escaped values**: `{"token":"..."}`, `password="correct horse battery"`, `{\"password\": \"...\"}`, `Authorization: Basic ...`, `AWS_SECRET_ACCESS_KEY=...`, `--password value`, database URI passwords, and leading commas (`--password ,val`) bypassed naive single-token regexes.
  - **Trailing backslashes & escaped quotes**: A trailing `\` before a closing quote caused the regex to treat `\"` as escaped and leak either the whole secret or the *next* credential on the same line; conversely, overly aggressive lookaheads broke valid escaped quotes inside secrets (fixed across PR `#10` commits `dc467a5` and `61a27e1`).
  - **Truncate-after-redact**: Truncating diagnostic strings *before* redaction severed closing quotes and left secret tails unredacted (PR `#4`, `86f723a`).
  - **ReDoS risk**: Overlapping backslash/character alternatives in regexes caused exponential backtracking on repeated backslashes (`CWE-1333`, PR `#4` Thread 24).
  - **Console capture leaks**: `_Tee` in `core/cloud.py` captured explicit pairing stdout until `_write_operator_output` wrote directly to `sys.__stdout__` (`0c7c580`, `07e35c6`).

### B. Path Traversal, Symlink Abuse, and Shared-Temp Race Conditions
- **Naive separator stripping instead of directory containment** (CodeQL `#22`–`#24` [fixed in PR `#3`], `#26` [PR `#3`], `#27` [PR `#4`]):
  - `dashboard/server.py` (`GET /uploads/{filename}`) originally only stripped `/` and `\` and joined `{filename}` to `self._uploads_dir`.
  - Fix in PR `#3` (`86bb9ad`, `2f79169`) and `security_best_practices_report.md`: validate against an allowlist (`[A-Za-z0-9._ -]+`), resolve `base`, select an *existing* entry via `base.iterdir()` matching `entry.name == safe`, reject `is_symlink()`, resolve and check `path.relative_to(base)`, verify `is_file()`, and return opaque `404` on errors.
- **Shared temp directory & symlinked log file attacks** (PR `#9` Thread 3; PR `#10`, `5eb046d`, `5222d98`):
  - Falling back to `/tmp/openagent-logs` without checking ownership or symlinks allowed another local user to pre-create the directory or a `.write_probe` / `openagent.log` symlink (`CWE-59`).
  - Fix in `core/runtime_log.py`: `_is_safe_owned_dir` (`os.lstat`, reject symlinks/non-dirs, check `st_uid == os.getuid()` on POSIX), `_probe_writable_dir` (`O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW`), private `tempfile.mkdtemp(prefix="openagent-logs-")`, and `_SafeRotatingFileHandler._open` using `is_symlink()` + `os.O_NOFOLLOW`.

### C. Reflected XSS, Redirects, and URL Validation
- **Unescaped script interpolation** (CodeQL `#18` [merged in PR `#7`, `e2bccf6`]):
  - `dashboard/server.py` `/auto-login` interpolated `tok`, `key`, and `dev_tok` directly inside `<script>` string literals; fixed by serializing with `json.dumps(...)`.
- **Hostname / URL substring checks & HTTP redirects** (CodeQL `#19`–`#21` [dismissed on `main`], PR `#4` Thread 15):
  - `providers/llm_openai.py` (lines 363, 433, 544) uses `"generativelanguage.googleapis.com" in self.base`. In closed PR `#4` (`99dfc64`) and PR `#6` (`eda667d`), CodeRabbit flagged that substring checks can match spoofed URLs, non-HTTPS URLs must not receive stored Gemini keys, and HTTP `3xx` redirects with `follow_redirects=False` must be explicitly rejected (`status_code >= 300`, not `>= 400`).

### D. Async Concurrency, State Races, and Blocking Real-Time Callbacks
- **Blocking file I/O inside audio callbacks** (PR `#9` Thread 4, fixed in `fb05501`):
  - `core/wake_word.py::WakeWordDetector.feed()` runs on the real-time `sounddevice` microphone callback. Calling `RateLimitedLogger.record()` inside `feed()` could acquire locks, write to disk, or rotate logs on the audio thread. Fixed by incrementing counters in `feed()` and flushing logs in `_flush_feed_diagnostics()` from the worker thread / `stop()`.
- **TaskGroup / caller-contract mismatches** (documented in `providers/_tests.py`):
  - `main.py` passes `types.Blob` (not `dict`) to `send_realtime_input`, and answers tool calls from inside its `async for ... in eng.receive()` loop. Raising inside `TaskGroup` silently tore down sessions, and waiting synchronously deadlocked turns.
- **Concurrent start/stop UI state races** (PR `#8` Threads 1 & 2, still open review items):
  - In `main.py` (`start_screen_sharing` / `stop_screen_sharing`), publishing UI state after releasing `_screen_share_lock` or before task creation on the event loop can let stale notifications overwrite newer generations or leave `_screen_sharing` out of sync with the running task.

### E. Configuration Durability & Permission Failure Handling
- **Non-atomic read-modify-write & silent data loss** (`memory/config_manager.py`, `core/code_checks.py`):
  - Concurrent writers previously overwrote `config/api_keys.json` in place, wiping settings. `config_manager.py` now uses `_locked` (`threading.RLock`), `_write_config` via `.tmp` + `os.replace` with retry, and `.broken-<timestamp>` backups.
- **Unmerged config-permission pitfalls surfaced in PR `#4`** (Threads 14, 18, 20, 23, 25, 26, 28, 30, 31):
  - Calling `os.chmod` unconditionally fails on read-only mounts (`EROFS`); refusing a read must **never** return `{}` to a mutating setter that then overwrites the whole `providers` block; `os.fsync` on temp file + parent dir prevents crash truncation; `Path.exists()` can raise `PermissionError` (`EACCES`) on Python 3.11+ if placed outside `try/except`; and UI toggles must catch `PermissionError` from config saves.

### F. Weak Tests, Environment Coupling, and CI Mismatches
- **Weak assertions that miss partial failures** (PR `#4` Thread 6, PR `#8` Thread 3, PR `#10` Thread 2):
  - Asserting only `[REDACTED] in contents` or `assert '[REDACTED]"val\\"end' not in contents` missed surviving tails (`val\"end`) or tokens (`xyz.def.ghi`).
  - Patching inside a helper whose scope exits before `await` runs left async tasks calling real unpatched functions, and polling loops without asserting `video_calls` could pass when zero frames were sent (`tests/test_gemini_live_screen_sharing.py:514`).
- **Environment-dependent tests** (PR `#4` Thread 21, PR `#9` Thread 5, `security_best_practices_report.md`):
  - Tests assuming default `umask 022` break under `umask 077`.
  - Tests mocking `Path.mkdir` still hit an existing shared `/tmp/openagent-logs` directory.
  - Windows without Developer Mode raises `OSError` (`winerror 1314`) on symlinks—tests must explicitly `pytest.skip(...)` when OS symlink creation is unavailable, while running cleanly on Linux CI.
- **CI dependency & formatting drift** (CI runs `45642668765`, `45649009947`, `45650134835`, `45689818688`):
  - `pip-audit` failed until `PyPDF2` was removed in `9fb2cc0` (PR `#3`); CodeQL v3 deprecated until upgraded to v4 in `debbe54`.
  - CI test matrix failed when tests imported `fastapi`/`starlette` or `python-multipart` before adding them to `.github/workflows/ci.yml` (`e5d3ea0`, `3eb0362`).
  - `sounddevice` import in `core/tts.py` crashed headless Linux CI until guarded with `try/except Exception` (`0c7c580`, `52b69db`).
  - `ruff format --check` failed CI (`45642668765`) when new test files were not formatted with Ruff.
- **Docs diverging from implementation** (PR `#1` Threads 3–5, 14–16, 21–40):
  - Examples using wrong provider IDs, wrong parameter names (`path_or_url` vs `source`), wrong `os_system` value (`"darwin"` vs `"mac"`), wrong config schema, or claiming `dashboard/` is in the wheel (`pyproject.toml` excludes `dashboard`).

---

## 3. Architecture Awareness

Before designing or editing any code, inspect the actual files involved—never guess component boundaries, signatures, or configuration schemas.

1. **Three-Tier Threading Model** (`docs/ARCHITECTURE.md`, `main.py`, `ui.py`, `gui/window.py`):
   - **Qt Main Thread**: `ui.py` creates the single `QApplication` and `MainWindow` (`gui/`). All widget creation and updates must happen here.
   - **Asyncio Voice Loop Thread**: `main.py` (`JarvisLive`) runs `asyncio.run(...)`, manages Gemini Live WebSocket (`client.aio.live.connect`) or `providers/engine_pipeline.py`, audio I/O (`sounddevice`), and background monitors.
   - **Worker Thread Pool / Background Threads**: `actions/*.py`, `plugins/*.py`, `core/tasks/engine.py`, and `dashboard/server.py` (uvicorn) run off the Qt main thread.
2. **Qt Thread-Safety Bridge**:
   - `actions/` and `plugins/` must **never** import or touch `PyQt6.QtWidgets` or `PyQt6.QtGui` or spawn separate GUI subprocesses.
   - Call thread-safe methods on `player` (`JarvisUI` in `ui.py`): `write_log`, `show_content`, `show_quiz`, `show_review`, `show_video`, `set_screen_sharing`, etc.
   - To add a UI capability in `gui/`, declare a `pyqtSignal` on `MainWindow` (`gui/window.py`), connect it in `__init__`, and expose a thin signal-emitting method on `JarvisUI` (`ui.py`). Use colors from `C` in `gui/theme.py` and fonts from `gui/style.py`.
3. **Plugin & Action Contracts** (`core/plugin_loader.py`, `core/action_loader.py`, `docs/API.md`):
   - Plugins live at `plugins/<name>.py` (helpers use leading underscore `_helper.py`).
   - Must define `PLUGIN` dict and `run(parameters: dict, player=None, session_memory=None) -> str`.
   - `run()` must never raise, must return quickly (offload slow work to `threading.Thread`), must return a short speakable string, and must handle `player=None`.
4. **LLM & Provider Layer** (`core/gemini.py`, `providers/`):
   - One-shot LLM calls outside the live audio stream must go through `core/gemini.py` (`gemini.text(...)` returns `""` on failure by default; `gemini.as_json(...)` returns `None` by default).
   - Modular providers implement `PROVIDER` + `available()` (using `importlib.util.find_spec`) and protocols in `providers/base.py` (`LLM`, `STT`, `TTS`).
5. **Configuration & Persistence** (`memory/config_manager.py`, `core/tasks/store.py`):
   - Always use `memory/config_manager.py` APIs; never read/write `config/api_keys.json` directly in actions/plugins.
   - Note that `pyproject.toml` currently packages `["gui", "core", "memory", "actions", "plugins", "providers"]` and `["main", "ui", "setup"]`—`dashboard/` is only available in source checkouts.
6. **Built-in Security Primitives**:
   - `core/confirm.py`: Mandatory human-in-the-loop HUD confirmation gate for irreversible/destructive actions (`request(key, title, detail, run)`). Never rely on LLM-supplied `confirmed=yes` parameters.
   - `core/appidentity.py`: `own_pids()` prevents process/window management actions from terminating openagent or its parent terminal.
   - `core/runtime_log.py`: Thread-safe rotating logger with `sanitize_text()`, `format_exception()`, `RateLimitedLogger`, and `ComponentLogger`.
   - Untrusted external content fencing (`<<<UNTRUSTED ...>>>`) for web/file data passed to prompts.

---

## 4. Secure Design Requirements

Apply these controls whenever a change touches the corresponding surface:

1. **Secret & Credential Handling**:
   - Never hardcode API keys, tokens, passwords, or private keys in code, tests, or docs.
   - Keep `config/api_keys.json` and `config/certs/*` out of git (`.gitignore`) and out of LLM prompts (`core/code_checks.py` enforces `_SECRET_RE`).
   - Register runtime secrets via `core/runtime_log.register_secret(...)` when appropriate, and never pass secrets in CLI args or unencrypted HTTP query params unless structurally required (like `/uploads/{filename}?token=` for `<a download>`, which must stay over HTTPS when enabled).
   - When modifying settings loaders/writers, fail closed on permission/ownership errors and never let a failed read cause a setter to overwrite existing configuration with `{}`.
2. **Safe Logging & Redaction**:
   - Route new runtime diagnostics through `core/runtime_log.get_logger(component)` and `exception_safe(prefix, exc)`—never log raw `Exception` objects, environment dicts, API keys, bearer/basic tokens, session handles, screen pixel bytes, or user credentials to `print()`, `player.write_log()`, or job snapshots.
   - Always sanitize **before** truncating strings so truncation cannot break closing quotes and leak secret suffixes.
   - Keep `sanitize_text()` idempotent, fail-closed on malformed quotes/trailing backslashes, and free of catastrophic regex backtracking (disjoint escape alternatives).
   - Never replace meaningful sanitized log calls with placeholder constants just to silence a scanner.
3. **Input Validation & Reflected XSS Prevention**:
   - Validate and bound all external, route, WebSocket, and LLM-supplied inputs explicitly (types, lengths, character sets, allowed enum values).
   - Never interpolate server values or user-controlled data into HTML or `<script>` blocks with raw f-strings; inside `<script>`, use HTML-safe JSON serialization (escape `<` as `\u003c` after `json.dumps(...)` or use an HTML-safe JSON serializer so `</script>` cannot break out of the tag), and use proper HTML escaping in HTML text/attributes.
4. **URL Validation & Network Security**:
   - Never trust substring checks like `"example.com" in url` for security or key-routing decisions. Parse with `urllib.parse.urlsplit`, verify `scheme == "https"` (for sensitive credentials/tokens) and exact `hostname` equality (or explicit allowlist).
   - Disable automatic redirects (`follow_redirects=False`) when sending credentials/API keys, and explicitly reject `3xx` responses (`status_code >= 300`) so redirects do not silently succeed with empty bodies or leak headers.
   - Require at least `ssl.TLSVersion.TLSv1_2` on custom `ssl.SSLContext` objects (e.g., `core/cloud.py::fetch_pinned_pem`).
5. **Filesystem & Path Security**:
   - Never construct filesystem paths by concatenating or stripping characters from user/route/LLM input.
   - Enforce canonical containment: resolve the trusted base directory, validate input against a strict name allowlist, match against existing directory entries where applicable (`base.iterdir()`), reject symlinks (`is_symlink()` and `os.O_NOFOLLOW` where supported), resolve and verify `path.relative_to(base)`, and verify `is_file()`.
   - For temp or log directories in shared locations, verify ownership (`os.lstat` + `st_uid == os.getuid()` on POSIX), probe with `O_CREAT | O_EXCL | O_NOFOLLOW`, or use `tempfile.mkdtemp(...)`.
6. **Authentication & Authorization**:
   - Enforce session/bearer token validation (`_auth` / `_valid`) on every dashboard HTTP route and WebSocket endpoint, except the application bootstrap route (`GET /`, which serves the client before browser-side authentication) and the login/bootstrap endpoints (`/login`, `/auto-login`, and `POST /api/device-login`, which must validate their own credentials or device token before issuing a session token). Revoke active live tokens alongside persistent device tokens on revocation.
   - Use `hmac.compare_digest` for secret comparisons (`core/cloud.py::secret_matches`).
   - Route destructive/irreversible assistant actions through `core/confirm.py::request(...)`, never model-controlled confirmation flags.
7. **Safe Subprocess Execution**:
   - Pass argument lists (`subprocess.run([...], shell=False)`), never `shell=True` with interpolated input.
   - Always specify a `timeout`, log or capture output safely (never discard errors silently to `DEVNULL`), and sanitize captured output before logging.
8. **Async & Thread Safety**:
   - Never run blocking disk I/O, synchronous network calls, or lock-heavy logging inside `sounddevice` audio callbacks (`feed()`, `callback()`) or the Qt main thread.
   - Protect shared state across threads/tasks with explicit locks (`threading.Lock` / `asyncio.Lock`), serialize or version state updates (e.g., generation counters) when publishing to UI signals asynchronously, and never hold locks across blocking I/O or `await` when avoidable.
   - Keep `asyncio` `TaskGroup` contracts intact: validate exact argument shapes passed by `main.py` (`types.Blob`, `FunctionResponse`), and avoid raising unhandled exceptions inside background streaming tasks.
9. **Error Handling**:
   - Catch expected exceptions explicitly and return clear, non-secret diagnostics; never swallow critical failures silently without logging or returning status.
   - Preserve Windows console safety (`UnicodeEncodeError`-safe output or ASCII fallbacks where needed).
10. **Dependency Security**:
    - Stick to `requirements.txt` and keep minimum versions above known CVEs (`pip-audit -r requirements.txt` must pass). Never reintroduce deprecated/vulnerable packages like `PyPDF2` or vulnerable `pypdf` floors.
    - Guard optional/platform-dependent imports (`sounddevice`, `python-multipart`, `piper`) gracefully so headless/minimal CI environments do not crash at import time.

---

## 5. Implementation Requirements

- **Prefer minimal, focused changes**: Touch only the files required for the task. Avoid drive-by refactors in unrelated modules.
- **Preserve existing behavior**: Maintain existing public APIs, branding separation (`openagent` product vs customizable `Jarvis` default assistant name, wake word `hey_jarvis`), and tool/plugin signatures unless a change is explicitly intended and tested.
- **Avoid unnecessary rewrites**: Extend existing helpers (`core/runtime_log.py`, `memory/config_manager.py`, `core/gemini.py`, `core/confirm.py`) instead of inventing parallel implementations.
- **Handle failure paths explicitly**: Check `None` vs `""` (`gemini.as_json` vs `gemini.text`), `OSError`/`PermissionError`, `asyncio.TimeoutError`/`CancelledError`, and missing optional dependencies.
- **Avoid blocking latency-sensitive callbacks**: Keep audio callbacks (`sounddevice`), `WakeWordDetector.feed()`, and Qt slots fast and non-blocking.
- **Follow project conventions**: `from __future__ import annotations` in new modules, Python 3.11+ typing (`X | None`, `list[str]`), Ruff line length 100, and accurate doc/comment updates matching actual code.

---

## 6. Testing Requirements

- **Test new behavior and failure paths**: Every feature or bugfix must test both happy paths and error/boundary paths (unauthorized access, malformed input, missing dependencies, permission errors, timeouts, disconnects).
- **Add regression tests for recurring bugs**: Include targeted assertions for historical failure modes (e.g., redaction edge cases, path traversal/symlinks, async race/cancel paths, `PermissionError` handling).
- **Test async and concurrent behavior realistically**:
  - Mirror real caller shapes from `main.py` (like `providers/_tests.py` does with `types.Blob` and `asyncio.TaskGroup`).
  - Keep `patch` / monkeypatch context managers active across the **entire** `await` lifetime of spawned async tasks, and assert actual side effects (e.g., frames/messages sent), not just absence of exceptions.
- **Isolate tests completely**:
  - Never mutate the user's real `config/api_keys.json` or log directory without isolation (`tmp_path`, `monkeypatch`, and restoring state in `finally`, as in `tests/test_runtime_observability.py` and `providers/_tests.py`).
  - Do not rely on host `umask` (explicitly `chmod` in POSIX permission tests), pre-existing `/tmp` directories, or live network/API keys.
  - Handle OS-specific capabilities cleanly (e.g., `pytest.skip` when Windows cannot create symlinks due to `OSError` / `NotImplementedError`).
- **Write strong assertions**:
  - In redaction tests, assert both the expected full sanitized output AND that every sensitive substring/suffix/token is absent—never rely on loose checks that pass on partial leaks.

---

## 7. GitHub Actions Compatibility

Before considering any change ready for PR, run the exact checks defined in `.github/workflows/ci.yml`, `.github/workflows/security.yml`, and `pyproject.toml`:

1. **Code Quality & Linting** (`ci.yml` `quality` job; configured in `pyproject.toml`):
   ```bash
   ruff check tests/ setup.py
   ruff format --check tests/ setup.py
   mypy tests/
   ```
   *(If you modify other Python files, also run `ruff check` / `ruff format --check` on your changed files as good hygiene, while ensuring `tests/` and `setup.py` pass CI's exact targets.)*
2. **Security & Dependency Audits** (`ci.yml` `security` job & `security.yml`):
   ```bash
   bandit -ll -r actions core gui memory plugins main.py ui.py setup.py tests
   pip-audit -r requirements.txt
   ```
   *(Note: `dashboard/` is not in Bandit's `-r` target list in `ci.yml`/`security.yml`, but IS scanned by CodeQL on GitHub.)*
3. **Test Suites** (`ci.yml` `test` job across Ubuntu/Windows/macOS, Python 3.11 & 3.12):
   ```bash
   # Set QT_QPA_PLATFORM=offscreen and PYTHONPATH=.
   python -m pytest tests/ -v
   python -m providers._tests
   ```
   *(Caution: `python -m providers._tests` writes test values to the real `config/api_keys.json`—restored in a `finally` block—so run it only in a disposable checkout until `test_panel_settings_survive()` uses an isolated config path.)*
4. **Packaging Validation** (`ci.yml` `build-validation` job):
   ```bash
   python -m py_compile setup.py
   python -m build --sdist
   ```
5. **Cross-Platform & Headless Safety**:
   - Ensure imports work under `QT_QPA_PLATFORM=offscreen` and without audio hardware or optional packages (`piper`, etc.) installed.
   - Remember that `ci.yml` `test` explicitly installs: `pytest httpx fastapi python-multipart numpy psutil pillow PyQt6 sounddevice google-genai requests certifi`. If new tests require another package from `requirements.txt`, verify whether CI installs it or whether `ci.yml` / optional skips need consideration.

---

## 8. CodeRabbit and CodeQL Prevention

- **Never suppress or weaken checks to force green builds**:
  - Do not add `# nosec`, `noqa`, `type: ignore`, or CodeQL dismissals to hide real issues.
  - Do not accept automated security autofixes blindly—always verify that the fix preserves functional behavior (lesson from `7e6042e` in PR `#9`, which wiped all log messages) and add regression tests.
- **Address root causes that CodeQL flags in this repo**:
  - `py/clear-text-logging-sensitive-data`: Never pass raw secret-bearing variables, device/config names, or unsanitized exceptions to loggers or `print()`.
  - `py/path-injection`: Use canonical allowlist + `iterdir()` entry selection + `is_symlink()` check + `resolve().relative_to(base)`, not string stripping.
  - `py/reflective-xss`: Use HTML-safe JSON serialization (escape `<` as `\u003c` after `json.dumps(...)`) for inline `<script>` / JS contexts, or proper HTML escaping for HTML text/attribute contexts.
  - `py/insecure-protocol`: Set `minimum_version = ssl.TLSVersion.TLSv1_2` on `SSLContext`.
  - `py/incomplete-url-substring-sanitization`: Parse URLs with `urlsplit` and check exact `scheme` + `hostname`.
- **Pre-empt frequent CodeRabbit review findings**:
  - Check regexes for ReDoS, edge-case escapes, trailing backslashes, and ordering interactions.
  - Verify config read/write error paths, rollback paths, and permission checks (`EROFS`, `EACCES`, `PermissionError`).
  - Audit concurrency boundaries (locks vs UI signal dispatch vs event-loop scheduling).
  - Verify documentation matches exact code identifiers, signatures, config keys, and deployment limitations.

---

## 9. Pre-PR Checklist

- [ ] **Architecture Review**: Inspected all affected modules, threading boundaries (Qt main / asyncio loop / workers), and `AGENTS.md` rules.
- [ ] **Security Review**: Verified secrets, log redaction, path containment, URL/redirect validation, auth checks, `core/confirm.py` gates, and `own_pids()` safety.
- [ ] **Regression Tests**: Added targeted tests for new behavior, failure paths, edge cases, and async/concurrency invariants with strong assertions and full isolation.
- [ ] **Existing Test Suite**: Ran `python -m pytest tests/ -v` and `python -m providers._tests` after the final edit and observed all non-OS-skipped cases pass.
- [ ] **Static Analysis**: Ran `ruff check tests/ setup.py`, `ruff format --check tests/ setup.py`, `mypy tests/`, and `bandit -ll -r actions core gui memory plugins main.py ui.py setup.py tests`.
- [ ] **Dependency Checks**: Verified no unapproved dependency changes or vulnerable pins (`pip-audit -r requirements.txt` where network/tooling permits).
- [ ] **Git Diff Review**: Inspected `git diff` and `git status` for unintended edits, debug prints, hardcoded secrets, or stale docs.
- [ ] **GitHub Actions Compatibility**: Confirmed all applicable checks match `.github/workflows/ci.yml` and `.github/workflows/security.yml`.

---

## 10. Evidence and Maintenance

### Primary Evidence Index
- **PR `#1`** (`docs/engineering-documentation`, merged): Docs accuracy vs code (`providers/registry.py`, `providers/base.py`, `memory/config_manager.py`, `ui.py`, `dashboard/server.py` multipart check `50c58e8`, `pyproject.toml` wheel scope).
- **PR `#2`** (`fix/security-tls-bootstrap-minimum`, merged): CodeQL `#25` (`core/cloud.py::fetch_pinned_pem` TLS 1.2 minimum).
- **PR `#3`** (`alert-autofix-24`, merged): CodeQL `#22`–`#24`, `#26` (`dashboard/server.py::download_file` path injection + `tests/test_dashboard_download_security.py` + `security_best_practices_report.md` + CI `PyPDF2` removal `9fb2cc0`, CodeQL v4 `debbe54`, `python-multipart` CI install `3eb0362`).
- **PR `#4`** (`security/codeql-remediation`, closed) & **PR `#5`** (`fix/phase1-audit-findings`, merged into `#4`): Extensive CodeRabbit findings on credential redaction edge cases, ReDoS, `config_manager.py` permission/fsync/rollback handling, `core/gemini.py` `api_key()` recovery, redirect rejection, `pypdf` floor, and `umask`/Ruff CI failures (`45642668765`).
- **PR `#6`** (`security/codeql-remaining-alerts`, closed): CodeQL `#28`–`#34` on `core/cloud.py`, `_write_operator_output` stdout isolation (`0c7c580`, `07e35c6`), and headless `sounddevice` import guard (`core/tts.py`, `52b69db`).
- **PR `#7`** (`alert-autofix-18`, merged): CodeQL `#18` (`dashboard/server.py` `/auto-login` reflected XSS fixed with `json.dumps`, `e2bccf6`).
- **PR `#8`** (`feat/gemini-live-screen-sharing`, merged): `main.py` screen-sharing lock/generation races and async test patch scope (`tests/test_gemini_live_screen_sharing.py`).
- **PR `#9`** (`fix/runtime-reliability`, merged): `core/runtime_log.py`, `core/wake_word.py` non-blocking callback (`fb05501`), CodeQL `#36`–`#37` (`76fb744`, `09e16c2`), Copilot autofix regression (`7e6042e` → `dc79f39`).
- **PR `#10`** (`fix/runtime-log-security`, merged): `core/runtime_log.py` regex ordering (`891e66d`), `O_NOFOLLOW` (`5222d98`), trailing backslash & escaped quote redaction (`dc467a5`, `61a27e1`), and strong redaction assertions (`tests/test_runtime_observability.py`).
- **Open CodeQL Alerts on `main`**: `#38` (`main.py:2295`) and `#39` (`main.py:2566`) (`py/clear-text-logging-sensitive-data`).

### Skill Maintenance Rule
Whenever a future PR, CodeRabbit review, CodeQL alert, or CI run uncovers a significant new or recurring engineering failure pattern in `openagent`, update this skill (`SKILL.md`) in the same or follow-up PR with the verified root cause, fix, and regression rule.
