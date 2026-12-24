"""Core Windows target guard, launcher, UIA probe, and safe input driver for Antigravity.

Security invariants:
- No shell=True anywhere; subprocess calls pass explicit argument vectors.
- No private API, CSRF token, or undocumented local port scraping.
- Target ownership is verified by canonical full executable path (never bare
  process name, since both Antigravity App and Antigravity IDE are named
  ``Antigravity.exe``).
- Foreground HWND and executable path are re-checked immediately before every
  keystroke or paste so input cannot leak into unrelated windows or Jarvis's
  own HUD window.
- Process-close protection in ``core/appidentity.py`` is never weakened.
- Clipboard contents and prompt text are never logged.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import platform
import re
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from core import appidentity
from core.lazyimport import LazyModule, installed
from core.runtime_log import get_logger

TargetApp = Literal["app", "ide"]

_OS = platform.system()
_LOG = get_logger("antigravity")

_PYAUTOGUI = installed("pyautogui")
_PYPERCLIP = installed("pyperclip")
_PSUTIL = installed("psutil")


def _configure_pyautogui(module: Any) -> None:
    module.FAILSAFE = True
    module.PAUSE = 0.03


pyautogui = LazyModule("pyautogui", _configure_pyautogui)
pyperclip = LazyModule("pyperclip")

_ACTION_LOCK = threading.Lock()
_LOCK_WAIT_S = 1.5
_PASTE_SETTLE_S = 0.16
_KEY_SETTLE_S = 0.10
_LAUNCH_POLL_S = 0.25
_LAUNCH_TIMEOUT_S = 12.0
_MIN_WINDOW_W = 120
_MIN_WINDOW_H = 80
_THIN_INTERACTABLE = 4

_TEXT_CLIPBOARD_FORMATS = frozenset({1, 7, 13, 16})  # CF_TEXT/OEM/UNICODE/LOCALE
_SINGLE_LINE_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_MULTI_LINE_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_KEY_TOKEN_RE = re.compile(
    r"^(?:[a-z0-9`\[\],.;/'=\\-]|enter|esc|tab|space|up|down|left|right|home|end|pageup|pagedown|backspace|delete|ctrl|alt|shift)$"
)

# Verified against https://antigravity.google/docs/cheatsheet.md (Windows).
DEFAULT_APP_SHORTCUTS: dict[str, str] = {
    "new_conversation": "ctrl+n",
    "focus_composer": "ctrl+l",
    "record_audio": "ctrl+m",
    "send_message": "enter",
    "new_line": "shift+enter",
    "cancel_response": "ctrl+d",
    "model_selector": "ctrl+/",
    "project_selector": "ctrl+;",
    "search_projects": "ctrl+shift+k",
    "environment_selector": "ctrl+.",
    "search_conversations": "ctrl+k",
    "prev_conversation": "alt+up",
    "next_conversation": "alt+down",
    "go_back": "ctrl+[",
    "go_forward": "ctrl+]",
    "search_files": "ctrl+p",
    "command_palette": "ctrl+shift+p",
    "toggle_terminal": "ctrl+j",
    "toggle_sidebar": "ctrl+b",
    "toggle_side_panel": "ctrl+shift+b",
    "toggle_overview": "ctrl+alt+o",
    "open_settings": "ctrl+,",
    "open_shortcuts": "ctrl+shift+/",
}

DEFAULT_IDE_SHORTCUTS: dict[str, str] = {
    "command_palette": "ctrl+shift+p",
    "toggle_terminal": "ctrl+`",
    "focus_composer": "ctrl+l",
    "record_audio": "ctrl+m",
    "new_conversation": "ctrl+shift+l",
    "search_files": "ctrl+p",
    "open_settings": "ctrl+,",
}

_INTERACTABLE_UIA_TYPES = frozenset(
    {
        "Button",
        "SplitButton",
        "Edit",
        "ComboBox",
        "MenuItem",
        "ListItem",
        "TabItem",
        "Hyperlink",
        "TreeItem",
        "CheckBox",
        "RadioButton",
    }
)

# Numeric UIA control type IDs (language-independent API constants).
_UIA_TYPE_IDS: dict[str, int] = {
    "Button": 50000,
    "CheckBox": 50002,
    "ComboBox": 50003,
    "Edit": 50004,
    "Hyperlink": 50005,
    "ListItem": 50007,
    "Menu": 50009,
    "MenuItem": 50011,
    "RadioButton": 50013,
    "TabItem": 50019,
    "TreeItem": 50024,
    "SplitButton": 50031,
}
_UIA_ID_TO_ROLE: dict[int, str] = {v: k for k, v in _UIA_TYPE_IDS.items()}
_UIA_DEFAULT_INTERACTABLE_IDS = (
    50000,  # Button
    50003,  # ComboBox
    50004,  # Edit
    50005,  # Hyperlink
    50007,  # ListItem
    50009,  # Menu
    50011,  # MenuItem
    50013,  # RadioButton
    50019,  # TabItem
    50031,  # SplitButton
)

MODEL_BUTTON_PREFIX = "select model, current:"
CONVERSATION_BUTTON_PREFIX = "conversation:"
PROJECT_ACTION_MARKERS = (
    "new project",
    "no project",
    "search projects",
    "create project",
    "add folder",
)
PROJECT_PICKER_EXCLUDES = (
    "select model",
    "model,",
    "new project",
    "no project",
    "search projects",
    "create project",
    "project options",
    "archive conversation",
    "more options",
    "record voice",
    "start voice",
    "stop voice",
    "voice mode",
    "conversation:",
    "go back",
    "go forward",
    "this computer",
    "remote",
    "worktree",
    "sandbox",
    "devcontainer",
    "ssh",
    "paid plan",
    "upgrade",
    "view usage",
    "billing",
)
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_PROJECT_FOLDER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,79}$")
PAID_OR_UPGRADE_MARKERS = (
    "paid plan",
    "upgrade",
    "view usage",
    "not included",
    "start paid",
    "subscribe",
    "billing",
    "pricing",
)


@dataclass(frozen=True)
class AntigravityWindow:
    target: TargetApp
    pid: int
    hwnd: int
    exe: str
    title: str
    rect: tuple[int, int, int, int]  # left, top, width, height
    is_ancestor: bool = False


@dataclass(frozen=True)
class UiaSnapshot:
    mode: Literal["uia", "shortcut_vision"]
    element_count: int
    interactable_count: int
    reason: str = ""


@dataclass(frozen=True)
class UiaElementInfo:
    role: str
    name: str
    enabled: bool = True
    in_menu: bool = False


def is_windows() -> bool:
    return _OS == "Windows"


def normalize_target(raw: Any) -> TargetApp | None:
    val = str(raw or "app").strip().lower()
    if val in ("", "app", "antigravity", "antigravity app", "desktop", "2.0"):
        return "app"
    if val in ("ide", "antigravity ide", "editor", "vscode"):
        return "ide"
    return None


def norm_exe(path: str) -> str:
    if not path:
        return ""
    return os.path.normcase(os.path.normpath(path))


def load_plugin_settings() -> dict[str, Any]:
    """Read plugin_config['antigravity'] through config_manager safely."""
    try:
        from memory.config_manager import get_plugin_config

        cfg = get_plugin_config("antigravity")
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _allowed_install_roots() -> list[Path]:
    roots: list[Path] = []
    for env_key in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
        raw = os.environ.get(env_key, "").strip()
        if not raw:
            continue
        try:
            base = Path(raw).resolve()
            if env_key == "LOCALAPPDATA":
                candidate = base / "Programs"
            else:
                candidate = base
            if not candidate.is_symlink() and candidate.is_dir():
                roots.append(candidate.resolve())
        except OSError:
            continue
    return roots


def _validate_exe_override(raw_path: Any) -> str | None:
    if not isinstance(raw_path, str):
        return None
    text = raw_path.strip()
    if not text:
        return None
    try:
        path = Path(text)
        if path.is_symlink() or path.suffix.lower() != ".exe":
            return None
        resolved = path.resolve()
        if not resolved.is_file():
            return None
        if resolved.name.lower() != "antigravity.exe":
            return None
        for root in _allowed_install_roots():
            try:
                resolved.relative_to(root)
                return str(resolved)
            except ValueError:
                continue
    except OSError:
        return None
    return None


def resolve_executable(target: TargetApp = "app") -> str | None:
    """Resolve the canonical ``Antigravity.exe`` path for App or IDE."""
    if not is_windows():
        return None

    cfg = load_plugin_settings()
    override_key = "app_exe" if target == "app" else "ide_exe"
    override = _validate_exe_override(cfg.get(override_key))
    if override:
        return override

    raw_local = os.environ.get("LOCALAPPDATA", "").strip()
    if not raw_local:
        return None
    subdir = "Antigravity" if target == "app" else "Antigravity IDE"
    try:
        programs = (Path(raw_local).resolve() / "Programs").resolve()
        candidate_dir = programs / subdir
        if candidate_dir.is_symlink() or not candidate_dir.is_dir():
            return None
        candidate_exe = candidate_dir / "Antigravity.exe"
        if candidate_exe.is_symlink() or not candidate_exe.is_file():
            return None
        resolved = candidate_exe.resolve()
        resolved.relative_to(programs)
        return str(resolved)
    except (OSError, ValueError):
        return None


def validate_shortcut(chord: str) -> str | None:
    """Validate and normalize a keyboard shortcut chord."""
    cleaned = str(chord or "").strip().lower().replace(" ", "")
    if not cleaned or len(cleaned) > 40:
        return None
    parts = [p for p in cleaned.split("+") if p]
    if not parts or len(parts) > 4:
        return None
    for part in parts:
        if not _KEY_TOKEN_RE.match(part):
            return None
    return "+".join(parts)


def get_shortcut(action_key: str, target: TargetApp = "app") -> str | None:
    """Return the configured or official verified shortcut chord for an action."""
    defaults = DEFAULT_APP_SHORTCUTS if target == "app" else DEFAULT_IDE_SHORTCUTS
    cfg = load_plugin_settings()
    overrides = cfg.get("shortcuts")
    if isinstance(overrides, dict):
        scoped = overrides.get(target)
        if isinstance(scoped, dict) and action_key in scoped:
            valid = validate_shortcut(str(scoped[action_key]))
            if valid:
                return valid
        if action_key in overrides and isinstance(overrides[action_key], str):
            valid = validate_shortcut(overrides[action_key])
            if valid:
                return valid
    return defaults.get(action_key)


def accessibility_launch_enabled() -> bool:
    """True only when user explicitly opted in to --force-renderer-accessibility."""
    cfg = load_plugin_settings()
    return bool(cfg.get("enable_uia_launch", False))


def _ancestor_pids() -> set[int]:
    pids: set[int] = set()
    if not _PSUTIL:
        return pids
    try:
        import psutil

        parent = psutil.Process(os.getpid()).parent()
        seen: set[int] = set()
        while parent is not None and parent.pid not in seen and parent.pid > 1:
            seen.add(parent.pid)
            pids.add(parent.pid)
            try:
                parent = parent.parent()
            except Exception:
                break
    except Exception:
        pass
    return pids


def _get_foreground_hwnd() -> int:
    if not is_windows():
        return 0
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        return int(user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def _hwnd_pid(hwnd: int) -> int:
    if not is_windows() or not hwnd:
        return 0
    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def _pid_exe(pid: int) -> str:
    if not _PSUTIL or pid <= 0:
        return ""
    try:
        import psutil

        return str(psutil.Process(pid).exe() or "")
    except Exception:
        return ""


def _get_owner_hwnds(hwnd: int) -> tuple[int, int]:
    if not is_windows() or not hwnd:
        return (0, 0)
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        owner = int(user32.GetWindow(hwnd, 4) or 0)  # GW_OWNER
        root_owner = int(user32.GetAncestor(hwnd, 3) or 0)  # GA_ROOTOWNER
        return (owner, root_owner)
    except Exception:
        return (0, 0)


def _window_rect(hwnd: int) -> tuple[int, int, int, int]:
    if not is_windows() or not hwnd:
        return (0, 0, 0, 0)
    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        rc = wintypes.RECT()
        if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rc)):
            return (0, 0, 0, 0)
        return (int(rc.left), int(rc.top), int(rc.right - rc.left), int(rc.bottom - rc.top))
    except Exception:
        return (0, 0, 0, 0)


def _window_title(hwnd: int) -> str:
    if not is_windows() or not hwnd:
        return ""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        length = int(user32.GetWindowTextLengthW(hwnd) or 0)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value or ""
    except Exception:
        return ""


def _enum_visible_hwnds_for_pids(pids: set[int]) -> list[tuple[int, int]]:
    """Return list of (hwnd, pid) for visible top-level windows belonging to ``pids``."""
    if not is_windows() or not pids:
        return []
    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        found: list[tuple[int, int]] = []
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _visit(hwnd: int, _lparam: int) -> bool:
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                owner = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                pid = int(owner.value)
                if pid in pids:
                    found.append((int(hwnd), pid))
            except Exception:
                pass
            return True

        user32.EnumWindows(enum_proc(_visit), 0)
        return found
    except Exception:
        return []


def find_windows(target: TargetApp = "app") -> list[AntigravityWindow]:
    """Find visible top-level windows whose executable exactly matches ``target``."""
    if not is_windows() or not _PSUTIL:
        return []
    expected_exe = resolve_executable(target)
    if not expected_exe:
        return []
    expected_norm = norm_exe(expected_exe)
    own_pid = os.getpid()
    ancestors = _ancestor_pids()

    matching_pids: set[int] = set()
    try:
        import psutil

        for proc in psutil.process_iter(["pid", "exe"]):
            try:
                pid = int(proc.info.get("pid") or 0)
                exe = str(proc.info.get("exe") or "")
                if pid <= 0 or pid == own_pid or not exe:
                    continue
                if norm_exe(exe) == expected_norm:
                    matching_pids.add(pid)
            except Exception:
                continue
    except Exception:
        return []

    if not matching_pids:
        return []

    fg = _get_foreground_hwnd()
    results: list[AntigravityWindow] = []
    for hwnd, pid in _enum_visible_hwnds_for_pids(matching_pids):
        rect = _window_rect(hwnd)
        if rect[2] < _MIN_WINDOW_W or rect[3] < _MIN_WINDOW_H:
            continue
        title = _window_title(hwnd)
        if not title.strip():
            continue
        results.append(
            AntigravityWindow(
                target=target,
                pid=pid,
                hwnd=hwnd,
                exe=expected_exe,
                title=title,
                rect=rect,
                is_ancestor=pid in ancestors,
            )
        )

    results.sort(key=lambda w: (w.hwnd != fg, -(w.rect[2] * w.rect[3])))
    if any(w.is_ancestor for w in results):
        _LOG.info(
            "Jarvis appears to be running inside an ancestor Antigravity process; "
            "process-close protection remains enabled"
        )
    return results


def assert_safe_target_hwnd(
    hwnd: int, expected_exe: str, *, allow_owned_popup: bool = False
) -> bool:
    """Verify ``hwnd`` belongs to ``expected_exe`` and never to Jarvis's own PID."""
    if not is_windows() or not hwnd or not expected_exe:
        return False
    fg_pid = _hwnd_pid(hwnd)
    if fg_pid <= 0 or fg_pid == os.getpid():
        return False
    fg_exe = _pid_exe(fg_pid)
    if fg_exe and norm_exe(fg_exe) == norm_exe(expected_exe):
        return True
    if not allow_owned_popup:
        return False
    owner, root_owner = _get_owner_hwnds(hwnd)
    for parent_hwnd in (owner, root_owner):
        if not parent_hwnd:
            continue
        parent_pid = _hwnd_pid(parent_hwnd)
        if parent_pid <= 0 or parent_pid == os.getpid():
            continue
        parent_exe = _pid_exe(parent_pid)
        if parent_exe and norm_exe(parent_exe) == norm_exe(expected_exe):
            return True
    return False


def verify_foreground_target(
    expected_hwnd: int,
    expected_exe: str,
    *,
    allow_owned_popup: bool = False,
) -> bool:
    """True only when ``expected_hwnd`` (or an owned popup) owns foreground focus."""
    if not expected_hwnd or not expected_exe:
        return False
    fg = _get_foreground_hwnd()
    if not fg:
        return False
    if fg == expected_hwnd:
        return assert_safe_target_hwnd(fg, expected_exe, allow_owned_popup=False)
    if not allow_owned_popup:
        return False
    owner, root_owner = _get_owner_hwnds(fg)
    if owner == expected_hwnd or root_owner == expected_hwnd:
        return assert_safe_target_hwnd(fg, expected_exe, allow_owned_popup=True)
    return False


def focus_and_verify(win: AntigravityWindow, *, timeout_s: float = 2.0) -> bool:
    """Restore and focus ``win``, then verify foreground HWND and executable match."""
    if not is_windows() or not win.hwnd:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        sw_restore = 9

        if not user32.IsWindow(win.hwnd):
            return False
        if user32.IsIconic(win.hwnd):
            user32.ShowWindow(win.hwnd, sw_restore)

        if not user32.SetForegroundWindow(win.hwnd):
            fore = user32.GetForegroundWindow()
            if fore:
                their = user32.GetWindowThreadProcessId(fore, None)
                ours = kernel32.GetCurrentThreadId()
                if their != ours and user32.AttachThreadInput(ours, their, True):
                    try:
                        user32.BringWindowToTop(win.hwnd)
                        user32.SetForegroundWindow(win.hwnd)
                    finally:
                        user32.AttachThreadInput(ours, their, False)

        deadline = time.monotonic() + max(0.2, timeout_s)
        while time.monotonic() < deadline:
            if verify_foreground_target(win.hwnd, win.exe, allow_owned_popup=False):
                return True
            time.sleep(0.08)
        return False
    except Exception as exc:
        _LOG.warning(f"Antigravity focus failed ({type(exc).__name__})")
        return False


def launch(
    target: TargetApp = "app",
    *,
    enable_accessibility: bool | None = None,
    timeout_s: float = _LAUNCH_TIMEOUT_S,
) -> AntigravityWindow | None:
    """Reuse an existing window or launch ``target`` cleanly (never restarts a live session)."""
    existing = find_windows(target)
    if existing:
        win = existing[0]
        focus_and_verify(win)
        return win

    exe = resolve_executable(target)
    if not exe:
        return None

    use_a11y = (
        accessibility_launch_enabled()
        if enable_accessibility is None
        else bool(enable_accessibility)
    )
    argv = [exe, "--force-renderer-accessibility"] if use_a11y else [exe]

    try:
        # Redirect all three std streams to DEVNULL so Electron/GUI apps launched
        # from pythonw.exe do not receive a pre-broken stdout/stderr pipe.
        subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    except Exception as exc:
        _LOG.warning(f"Antigravity launch failed ({type(exc).__name__})")
        return None

    deadline = time.monotonic() + max(1.0, timeout_s)
    while time.monotonic() < deadline:
        wins = find_windows(target)
        if wins:
            focus_and_verify(wins[0])
            return wins[0]
        time.sleep(_LAUNCH_POLL_S)
    return None


def ensure_window(target: TargetApp = "app") -> tuple[AntigravityWindow | None, bool]:
    """Return ``(window, launched_new)`` for ``target``."""
    existing = find_windows(target)
    if existing:
        return (existing[0], False)
    launched = launch(target)
    return (launched, launched is not None)


def relaunch_with_accessibility(
    target: TargetApp = "app",
    *,
    close_timeout_s: float = 8.0,
) -> tuple[bool, str]:
    """Politely ask ``target`` to close via WM_CLOSE, then relaunch with UIA enabled.

    Must ONLY be called from an explicit ``core/confirm.py`` human-approved callback.
    Never force-kills the process: if it stays open (e.g. unsaved dialog), aborts cleanly.
    """
    if not is_windows():
        return (False, "Accessibility relaunch is only supported on Windows.")
    existing = find_windows(target)
    if any(w.is_ancestor for w in existing):
        return (
            False,
            "Cannot restart Antigravity while Jarvis is running inside it; start Jarvis "
            "standalone or enable Settings > Appearance > Screen reader mode.",
        )

    if existing:
        pids = {w.pid for w in existing}
        for pid in pids:
            match = appidentity.Match(pid=pid, name="Antigravity.exe", score=100, is_self=False)
            closed, reason = appidentity.request_close(match, timeout=close_timeout_s)
            if not closed:
                return (False, reason or "Antigravity did not exit cleanly; nothing was restarted.")

    launched = launch(target, enable_accessibility=True)
    if launched is None:
        return (
            False,
            "Antigravity closed, but relaunch with accessibility could not be confirmed.",
        )
    return (True, "Relaunched Antigravity with accessibility enabled.")


@contextlib.contextmanager
def action_lock(timeout_s: float = _LOCK_WAIT_S):
    """Serialize UI actions so concurrent voice requests never interleave input."""
    acquired = _ACTION_LOCK.acquire(timeout=max(0.1, timeout_s))
    try:
        yield acquired
    finally:
        if acquired:
            _ACTION_LOCK.release()


def wake_uia(hwnd: int) -> None:
    """Ask a running Electron/Chromium window to expose its accessibility tree (bounded)."""
    if not is_windows() or not hwnd:
        return
    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.NotifyWinEvent(0x0002, wintypes.HWND(hwnd), -4, 0)
        result = ctypes.c_size_t(0)
        user32.SendMessageTimeoutW(
            wintypes.HWND(hwnd),
            0x003D,
            0,
            -4,
            0x0002,
            400,
            ctypes.byref(result),
        )
    except Exception:
        return


@contextlib.contextmanager
def _com_initialized():
    """Initialize COM on the current worker thread for native UIAutomation calls."""
    import comtypes

    initialized = False
    try:
        comtypes.CoInitialize()
        initialized = True
    except OSError:
        initialized = False
    try:
        yield
    finally:
        if initialized:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass


def _open_uia_root(hwnd: int):
    import comtypes.client

    mod = comtypes.client.GetModule("UIAutomationCore.dll")
    uia = comtypes.client.CreateObject(
        "{ff48dba4-60ef-4201-aa87-54103eef594e}",
        interface=mod.IUIAutomation,
    )
    root = uia.ElementFromHandle(hwnd)
    return (uia, mod, root)


def _build_role_condition(uia: Any, mod: Any, role_ids: tuple[int, ...]):
    cond = uia.CreatePropertyCondition(mod.UIA_ControlTypePropertyId, int(role_ids[0]))
    for rid in role_ids[1:]:
        cond = uia.CreateOrCondition(
            cond, uia.CreatePropertyCondition(mod.UIA_ControlTypePropertyId, int(rid))
        )
    return cond


def _is_forbidden_label(folded_label: str, forbidden: tuple[str, ...]) -> bool:
    if not forbidden:
        return False
    return any(appidentity.fold(term) in folded_label for term in forbidden if term)


def _match_label(
    folded_label: str,
    wanted: list[str],
    *,
    exact: bool = False,
) -> int:
    """Return match score (>0 when matched, higher is better), 0 when unmatched."""
    if not folded_label:
        return 0
    best = 0
    for w in wanted:
        if folded_label == w:
            best = max(best, 100)
        elif exact:
            continue
        elif folded_label.startswith(w):
            best = max(best, 70)
        elif w in folded_label:
            best = max(best, 40)
    return best


def _invoke_com_element(el: Any, mod: Any, *, prefer_focus: bool = False) -> bool:
    """Invoke, select, expand, or focus a COM IUIAutomationElement without pixel clicks."""
    if prefer_focus:
        try:
            el.SetFocus()
            return True
        except Exception:
            pass
    for pattern_id, iface_attr, method in (
        (mod.UIA_InvokePatternId, "IUIAutomationInvokePattern", "Invoke"),
        (mod.UIA_SelectionItemPatternId, "IUIAutomationSelectionItemPattern", "Select"),
        (mod.UIA_ExpandCollapsePatternId, "IUIAutomationExpandCollapsePattern", "Expand"),
        (mod.UIA_TogglePatternId, "IUIAutomationTogglePattern", "Toggle"),
    ):
        try:
            pat = el.GetCurrentPattern(pattern_id)
            if pat is not None:
                iface = getattr(mod, iface_attr)
                getattr(pat.QueryInterface(iface), method)()
                return True
        except Exception:
            continue
    if prefer_focus:
        try:
            el.SetFocus()
            return True
        except Exception:
            pass
    return False


def _read_com_elements_from_container(
    container: Any,
    uia: Any,
    mod: Any,
    role_ids: tuple[int, ...],
    *,
    in_menu: bool,
) -> list[tuple[Any, str, str, bool, bool]]:
    cond = _build_role_condition(uia, mod, role_ids)
    arr = container.FindAll(4, cond)  # TreeScope_Descendants = 4
    if not arr:
        return []
    items: list[tuple[Any, str, str, bool, bool]] = []
    for idx in range(int(arr.Length or 0)):
        try:
            el = arr.GetElement(idx)
            if el is None:
                continue
            try:
                if bool(el.CurrentIsPassword):
                    continue
            except Exception:
                pass
            ct_id = int(el.CurrentControlType or 0)
            role = _UIA_ID_TO_ROLE.get(ct_id, "")
            name = str(el.CurrentName or "").strip()
            enabled = True
            try:
                enabled = bool(el.CurrentIsEnabled)
            except Exception:
                enabled = True
            if role and name:
                items.append((el, role, name, enabled, in_menu))
        except Exception:
            continue
    return items


def list_uia_elements(
    hwnd: int,
    expected_exe: str,
    *,
    roles: tuple[str, ...] = (),
    wake: bool = False,
) -> list[UiaElementInfo]:
    """List interactive UIA elements across the full DOM via native COM FindAll."""
    if not is_windows() or not hwnd or not assert_safe_target_hwnd(hwnd, expected_exe):
        return []
    if not installed("comtypes"):
        return []
    if wake:
        wake_uia(hwnd)

    role_ids = (
        tuple(_UIA_TYPE_IDS[r] for r in roles if r in _UIA_TYPE_IDS)
        or _UIA_DEFAULT_INTERACTABLE_IDS
    )
    results: list[UiaElementInfo] = []
    try:
        with _com_initialized():
            uia, mod, root = _open_uia_root(hwnd)
            if not root:
                return []
            menu_cond = uia.CreatePropertyCondition(
                mod.UIA_ControlTypePropertyId, _UIA_TYPE_IDS["Menu"]
            )
            menus = root.FindAll(4, menu_cond)
            seen_menu_labels: set[tuple[str, str]] = set()
            if menus:
                for m_idx in range(int(menus.Length or 0)):
                    try:
                        menu = menus.GetElement(m_idx)
                        if menu is None:
                            continue
                        for _el, role, name, enabled, _in_m in _read_com_elements_from_container(
                            menu, uia, mod, role_ids, in_menu=True
                        ):
                            seen_menu_labels.add((role, name))
                            results.append(
                                UiaElementInfo(role=role, name=name, enabled=enabled, in_menu=True)
                            )
                    except Exception:
                        continue
            for _el, role, name, enabled, _in_m in _read_com_elements_from_container(
                root, uia, mod, role_ids, in_menu=False
            ):
                if (role, name) in seen_menu_labels:
                    continue
                results.append(UiaElementInfo(role=role, name=name, enabled=enabled, in_menu=False))
    except Exception as exc:
        _LOG.warning(f"COM UIA list failed ({type(exc).__name__})")
        return []
    return results


def read_current_model_label(hwnd: int, expected_exe: str) -> str:
    """Read the live active model/effort string from the Antigravity model button."""
    prefix_fold = appidentity.fold(MODEL_BUTTON_PREFIX)
    for info in list_uia_elements(hwnd, expected_exe, roles=("Button",), wake=False):
        if appidentity.fold(info.name).startswith(prefix_fold):
            raw = info.name
            idx = raw.lower().find("current:")
            if idx != -1:
                tail = raw[idx + len("current:") :].strip()
                dot = tail.find(".")
                return (tail[:dot] if dot != -1 else tail).strip()[:120]
            return raw[:120]
    return ""


_LOCAL_SCAN_SKIP = frozenset(
    {
        "appdata",
        "node_modules",
        ".venv",
        "venv",
        ".git",
        ".cache",
        "__pycache__",
        "anaconda3",
        "miniconda3",
        "dist",
        "build",
    }
)


def _configured_search_roots() -> list[Path]:
    """Return optional validated ``plugin_config['antigravity']['search_roots']``.

    Each entry must be an existing non-symlink directory and must not be Desktop.
    """
    raw = load_plugin_settings().get("search_roots")
    if not isinstance(raw, list):
        return []
    try:
        desktop = (Path.home().resolve() / "Desktop").resolve()
    except OSError:
        desktop = None
    roots: list[Path] = []
    seen: set[str] = set()
    for item in raw[:8]:
        if not isinstance(item, str) or not item.strip():
            continue
        try:
            p = Path(item.strip()).expanduser()
            if p.is_symlink():
                continue
            resolved = p.resolve()
            if not resolved.is_dir():
                continue
            if desktop is not None and (resolved == desktop or resolved.is_relative_to(desktop)):
                continue
            key = norm_exe(str(resolved))
            if key not in seen:
                seen.add(key)
                roots.append(resolved)
        except OSError:
            continue
    return roots


def _shallow_find_dirs(
    base: Path,
    target_fold: str,
    boundary: Path,
    *,
    max_depth: int = 2,
    max_dirs: int = 600,
) -> list[str]:
    """Bounded, symlink-safe BFS case-insensitive directory lookup inside ``base``.

    Uses breadth-first traversal so depth-0 and depth-1 project folders are always
    checked before descending into deep subdirectories of large repos.
    """
    results: list[str] = []
    seen: set[str] = set()
    visited = 0
    queue: deque[tuple[Path, int]] = deque([(base, 0)])
    while queue and visited < max_dirs:
        cur, depth = queue.popleft()
        if depth > max_depth:
            continue
        try:
            entries = list(cur.iterdir())
        except OSError:
            continue
        for entry in entries:
            visited += 1
            if visited > max_dirs:
                break
            try:
                if entry.is_symlink() or not entry.is_dir():
                    continue
                low = entry.name.lower()
                if low in _LOCAL_SCAN_SKIP or low.startswith("."):
                    continue
                resolved = entry.resolve()
                if not (resolved == boundary or resolved.is_relative_to(boundary)):
                    continue
                key = norm_exe(str(resolved))
                if appidentity.fold(entry.name) == target_fold and key not in seen:
                    seen.add(key)
                    results.append(str(resolved))
                if depth < max_depth:
                    queue.append((resolved, depth + 1))
            except OSError:
                continue
    return results


def resolve_project_paths_locally(
    project_name: str,
    *,
    max_depth: int = 2,
    max_dirs: int = 600,
) -> list[str]:
    """Resolve an Antigravity project name to matching canonical directories.

    Search order (fastest & highest-signal first; never follows symlinks):
    1. ``default_projects_dir()`` itself (if its name matches, e.g. ``PROJECT``).
    2. Direct child of ``default_projects_dir()`` (e.g. ``~/PROJECT/openagent``).
    3. Bounded BFS depth-2 scan inside ``default_projects_dir()``.
    4. Optional configured ``plugin_config['antigravity']['search_roots']`` (excludes Desktop).
    5. Bounded BFS depth-2 scan inside ``Path.home()`` if still unmatched.
    """
    # Lookup accepts existing Unicode names; creation keeps its stricter allowlist.
    valid_name = str(project_name or "").strip()
    if (
        not valid_name or len(valid_name) > 120
        or any(ch in valid_name for ch in ("/", "\\", ":", "\x00"))
        or valid_name in (".", "..") or ".." in valid_name
    ):
        return []
    target_fold = appidentity.fold(valid_name)
    try:
        home = Path.home().resolve()
    except OSError:
        return []

    seen_roots: set[str] = set()
    proj_root = default_projects_dir()
    if proj_root is not None:
        seen_roots.add(norm_exe(str(proj_root)))
        if appidentity.fold(proj_root.name) == target_fold:
            return [str(proj_root)]
        try:
            for entry in proj_root.iterdir():
                if entry.is_symlink() or not entry.is_dir():
                    continue
                if appidentity.fold(entry.name) == target_fold:
                    resolved = entry.resolve()
                    if resolved == home or resolved.is_relative_to(home):
                        return [str(resolved)]
        except OSError:
            pass
        nested = _shallow_find_dirs(
            proj_root, target_fold, home, max_depth=max_depth, max_dirs=max_dirs
        )
        if nested:
            return nested

    for extra_root in _configured_search_roots():
        root_key = norm_exe(str(extra_root))
        if root_key in seen_roots:
            continue
        seen_roots.add(root_key)
        if appidentity.fold(extra_root.name) == target_fold:
            return [str(extra_root)]
        hits = _shallow_find_dirs(
            extra_root, target_fold, extra_root, max_depth=max_depth, max_dirs=max_dirs
        )
        if hits:
            return hits

    return _shallow_find_dirs(home, target_fold, home, max_depth=max_depth, max_dirs=max_dirs)


def _parse_project_from_doc_title(title: str) -> str:
    """Extract ``<Project>`` from Antigravity's ``<Chat> - <Project> - Antigravity`` title."""
    raw = str(title or "").strip()
    if not raw:
        return ""
    parts = [p.strip() for p in raw.split(" - ") if p.strip()]
    if len(parts) >= 3 and parts[-1].lower() == "antigravity":
        return parts[-2][:120]
    return ""


def read_current_project_label(hwnd: int, expected_exe: str) -> str:
    """Read the currently open Antigravity project name locally via UIA (no terminal, no vision).

    Checks the composer-bar project pill on the New Conversation screen first,
    then falls back to Antigravity's ``<Chat> - <Project> - Antigravity`` document title.
    """
    if not is_windows() or not hwnd or not assert_safe_target_hwnd(hwnd, expected_exe):
        return ""
    if not installed("comtypes"):
        return ""
    try:
        with _com_initialized():
            uia, mod, root = _open_uia_root(hwnd)
            if not root:
                return ""
            el, _reason, _rect, _count = _find_composer_project_in_root(root, uia, mod)
            if el is not None:
                raw_name = sanitize_text_input(
                    str(el.CurrentName or ""), single_line=True, max_len=120
                )
                folded = appidentity.fold(raw_name)
                if raw_name and folded not in ("noproject", "selectproject", "projects"):
                    for prefix in ("select project:", "project:", "current project:"):
                        if raw_name.lower().startswith(prefix):
                            raw_name = raw_name[len(prefix) :].strip()
                            break
                    if raw_name:
                        return raw_name[:120]

            # Active conversation screen: read Document (50030) title '<Chat> - <Project> - Antigravity'.
            doc_cond = uia.CreatePropertyCondition(mod.UIA_ControlTypePropertyId, 50030)
            docs = root.FindAll(4, doc_cond)
            if docs:
                for idx in range(min(int(docs.Length or 0), 8)):
                    try:
                        d_el = docs.GetElement(idx)
                        if d_el is None:
                            continue
                        parsed = _parse_project_from_doc_title(str(d_el.CurrentName or ""))
                        if parsed:
                            return parsed
                    except Exception:
                        continue
    except Exception as exc:
        _LOG.warning(f"COM UIA project read failed ({type(exc).__name__})")
    return _parse_project_from_doc_title(_window_title(hwnd))


def read_active_conversation_label(hwnd: int, expected_exe: str) -> str:
    """Read the active conversation title from the Antigravity header button."""
    prefix_fold = appidentity.fold(CONVERSATION_BUTTON_PREFIX)
    for info in list_uia_elements(hwnd, expected_exe, roles=("Button",), wake=False):
        if appidentity.fold(info.name).startswith(prefix_fold):
            raw = info.name
            idx = raw.find(":")
            return (raw[idx + 1 :] if idx != -1 else raw).strip()[:160]
    return ""


def probe_uia_mode(
    hwnd: int,
    *,
    budget_s: float = 0.9,
    max_nodes: int = 250,
    wake: bool = True,
) -> UiaSnapshot:
    """Detect whether ``hwnd`` exposes enough interactive UIA controls to drive directly."""
    if not is_windows() or not hwnd:
        return UiaSnapshot("shortcut_vision", 0, 0, "windows_uia_unavailable")

    if wake:
        wake_uia(hwnd)

    if installed("comtypes"):
        try:
            with _com_initialized():
                uia, mod, root = _open_uia_root(hwnd)
                if root:
                    cond = _build_role_condition(uia, mod, _UIA_DEFAULT_INTERACTABLE_IDS)
                    arr = root.FindAll(4, cond)
                    count = int(arr.Length or 0) if arr else 0
                    if count >= _THIN_INTERACTABLE:
                        return UiaSnapshot("uia", count, count, "")
                    return UiaSnapshot("shortcut_vision", count, count, "thin_electron_tree")
        except Exception as exc:
            _LOG.warning(f"COM UIA probe failed ({type(exc).__name__})")

    if not installed("pywinauto"):
        return UiaSnapshot("shortcut_vision", 0, 0, "pywinauto_missing")

    t0 = time.monotonic()
    total = 0
    interactable = 0
    try:
        from pywinauto import Desktop

        win = Desktop(backend="uia").window(handle=hwnd)
        stack: list[tuple[Any, int]] = [(win, 0)]
        while stack and total < max_nodes and (time.monotonic() - t0) < budget_s:
            el, depth = stack.pop()
            if depth > 18:
                continue
            try:
                ct = str(el.element_info.control_type or "")
                total += 1
                if ct in _INTERACTABLE_UIA_TYPES:
                    interactable += 1
                for child in el.children():
                    stack.append((child, depth + 1))
            except Exception:
                continue
    except Exception as exc:
        return UiaSnapshot("shortcut_vision", total, interactable, type(exc).__name__)

    if interactable >= _THIN_INTERACTABLE:
        return UiaSnapshot("uia", total, interactable, "")
    return UiaSnapshot("shortcut_vision", total, interactable, "thin_electron_tree")


def invoke_uia_control(
    hwnd: int,
    expected_exe: str,
    *,
    names: tuple[str, ...] = (),
    roles: tuple[str, ...] = (),
    exact: bool = False,
    exclude_substrings: tuple[str, ...] = (),
    menu_only: bool = False,
    prefer_menu: bool = False,
    prefer_focus: bool = False,
    budget_s: float = 1.5,
    max_nodes: int = 2000,
) -> bool:
    """Invoke a matching UIA control inside ``hwnd`` using full-DOM COM FindAll.

    Refuses disabled controls and any label matching ``exclude_substrings``.
    When ``menu_only=True``, only controls inside an open UIA ``Menu`` (or
    ``MenuItem``/``RadioButton`` popup roles) are eligible so chat transcript
    text can never be clicked by mistake.
    """
    del budget_s, max_nodes
    if not is_windows() or not hwnd or not assert_safe_target_hwnd(hwnd, expected_exe):
        return False
    if not names:
        return False

    wanted = [appidentity.fold(n) for n in names if appidentity.fold(n)]
    if not wanted:
        return False

    role_ids = (
        tuple(_UIA_TYPE_IDS[r] for r in roles if r in _UIA_TYPE_IDS)
        or _UIA_DEFAULT_INTERACTABLE_IDS
    )

    if not installed("comtypes"):
        return False

    try:
        with _com_initialized():
            uia, mod, root = _open_uia_root(hwnd)
            if not root:
                return False

            candidates: list[tuple[int, int, Any, str]] = []
            # 1) Inspect open Menu containers first (popup menus like Model/Environment).
            menu_cond = uia.CreatePropertyCondition(
                mod.UIA_ControlTypePropertyId, _UIA_TYPE_IDS["Menu"]
            )
            menus = root.FindAll(4, menu_cond)
            if menus:
                for m_idx in range(int(menus.Length or 0)):
                    try:
                        menu = menus.GetElement(m_idx)
                        if menu is None:
                            continue
                        for el, role, name, enabled, _in_m in _read_com_elements_from_container(
                            menu, uia, mod, role_ids, in_menu=True
                        ):
                            if not enabled:
                                continue
                            folded = appidentity.fold(name)
                            if _is_forbidden_label(folded, exclude_substrings):
                                continue
                            score = _match_label(folded, wanted, exact=exact)
                            if score > 0:
                                menu_bonus = 200 if (prefer_menu or menu_only) else 100
                                candidates.append((score + menu_bonus, -len(folded), el, name))
                    except Exception:
                        continue

            # 2) Search full window if not restricted to open Menu containers (or popup uses non-Menu role).
            if not menu_only or not candidates:
                for el, role, name, enabled, _in_m in _read_com_elements_from_container(
                    root, uia, mod, role_ids, in_menu=False
                ):
                    if not enabled:
                        continue
                    if menu_only and role not in ("MenuItem", "RadioButton"):
                        continue
                    folded = appidentity.fold(name)
                    if _is_forbidden_label(folded, exclude_substrings):
                        continue
                    score = _match_label(folded, wanted, exact=exact)
                    if score > 0:
                        candidates.append((score, -len(folded), el, name))

            if not candidates:
                return False
            candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            for _score, _neg_len, el, _name in candidates[:3]:
                if _invoke_com_element(el, mod, prefer_focus=prefer_focus):
                    return True
    except Exception as exc:
        _LOG.warning(f"COM UIA invoke failed ({type(exc).__name__})")
        return False
    return False


def open_menu_item_submenu(
    hwnd: int,
    expected_exe: str,
    names: tuple[str, ...],
    *,
    exclude_substrings: tuple[str, ...] = (),
    settle_s: float = 0.25,
) -> bool:
    """Focus a menu row and press Right to expand its submenu without invoking the row.

    In Antigravity's model picker, invoking/expanding a model row directly can
    select it and close the popup immediately, whereas ``SetFocus`` + ``Right``
    opens its thinking-effort ``RadioButton`` submenu (Low/Medium/High/Extra High).
    """
    if not is_windows() or not hwnd or not assert_safe_target_hwnd(hwnd, expected_exe):
        return False
    if not names or not installed("comtypes"):
        return False

    wanted = [appidentity.fold(n) for n in names if appidentity.fold(n)]
    if not wanted:
        return False

    focused = False
    try:
        with _com_initialized():
            uia, mod, root = _open_uia_root(hwnd)
            if not root:
                return False
            menu_cond = uia.CreatePropertyCondition(
                mod.UIA_ControlTypePropertyId, _UIA_TYPE_IDS["Menu"]
            )
            menus = root.FindAll(4, menu_cond)
            if not menus or not int(menus.Length or 0):
                return False

            candidates: list[tuple[int, int, Any]] = []
            for m_idx in range(int(menus.Length or 0)):
                try:
                    menu = menus.GetElement(m_idx)
                    if menu is None:
                        continue
                    for el, _role, name, enabled, _in_m in _read_com_elements_from_container(
                        menu, uia, mod, (_UIA_TYPE_IDS["MenuItem"],), in_menu=True
                    ):
                        if not enabled:
                            continue
                        folded = appidentity.fold(name)
                        if _is_forbidden_label(folded, exclude_substrings):
                            continue
                        score = _match_label(folded, wanted, exact=False)
                        if score > 0:
                            candidates.append((score, -len(folded), el))
                except Exception:
                    continue

            if not candidates:
                return False
            candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            candidates[0][2].SetFocus()
            focused = True
    except Exception as exc:
        _LOG.warning(f"COM UIA submenu focus failed ({type(exc).__name__})")
        return False

    if not focused:
        return False
    time.sleep(settle_s)
    if not send_chord(hwnd, expected_exe, "right", allow_owned_popup=True, settle_s=0.15):
        return False

    # Wait briefly for a submenu container or RadioButton items to appear.
    deadline = time.monotonic() + 0.8
    while time.monotonic() < deadline:
        for info in list_uia_elements(hwnd, expected_exe, roles=("RadioButton",), wake=False):
            if info.in_menu:
                return True
        time.sleep(0.1)
    return False


def has_open_menu(hwnd: int, expected_exe: str, *, name_prefix: str = "") -> bool:
    """True when an open UIA Menu container (or MenuItem/RadioButton) is present."""
    prefix_fold = appidentity.fold(name_prefix)
    for info in list_uia_elements(
        hwnd,
        expected_exe,
        roles=("Menu", "MenuItem", "RadioButton"),
        wake=False,
    ):
        if prefix_fold:
            if info.role == "Menu" and appidentity.fold(info.name).startswith(prefix_fold):
                return True
            if info.in_menu and info.role in ("MenuItem", "RadioButton"):
                return True
        elif info.in_menu or info.role in ("Menu", "MenuItem", "RadioButton"):
            return True
    return False


def list_available_models(
    hwnd: int,
    expected_exe: str,
    *,
    max_items: int = 12,
    max_label_len: int = 80,
) -> list[str]:
    """Return selectable (non-paid/non-upgrade) model labels from the open model menu."""
    models: list[str] = []
    seen: set[str] = set()
    for info in list_uia_elements(
        hwnd,
        expected_exe,
        roles=("MenuItem", "RadioButton"),
        wake=False,
    ):
        if not info.in_menu and info.role not in ("MenuItem", "RadioButton"):
            continue
        if not info.enabled:
            continue
        cleaned = sanitize_text_input(info.name, single_line=True, max_len=max_label_len)
        folded = appidentity.fold(cleaned)
        if not folded or folded in seen:
            continue
        if _is_forbidden_label(folded, PAID_OR_UPGRADE_MARKERS):
            continue
        if folded.startswith(appidentity.fold(MODEL_BUTTON_PREFIX)):
            continue
        seen.add(folded)
        models.append(cleaned)
        if len(models) >= max_items:
            break
    return models


def find_paid_plan_match(
    hwnd: int,
    expected_exe: str,
    target_name: str,
    *,
    roles: tuple[str, ...] = ("MenuItem", "RadioButton", "Button", "ListItem"),
) -> bool:
    """True when ``target_name`` appears inside the model popup as a paid-plan/upgrade row."""
    want = appidentity.fold(target_name)
    if not want:
        return False
    for info in list_uia_elements(hwnd, expected_exe, roles=roles, wake=False):
        if not info.in_menu and info.role not in ("MenuItem", "RadioButton"):
            continue
        folded = appidentity.fold(info.name)
        if want in folded and _is_forbidden_label(folded, PAID_OR_UPGRADE_MARKERS):
            return True
    return False


def default_projects_dir() -> Path | None:
    """Return the safe default parent directory for new Antigravity projects.

    Reads ``plugin_config['antigravity']['default_project_dir']`` if configured,
    otherwise falls back to ``Path.home() / "PROJECT"`` only when it already
    exists and is a real directory inside the user's home directory.
    Never returns Desktop.
    """
    home = Path.home().resolve()
    desktop = (home / "Desktop").resolve()
    candidates: list[str] = []
    cfg_val = load_plugin_settings().get("default_project_dir")
    if isinstance(cfg_val, str) and cfg_val.strip():
        candidates.append(cfg_val.strip())
    candidates.append(str(home / "PROJECT"))

    for raw in candidates:
        try:
            p = Path(raw).expanduser()
            if p.is_symlink():
                continue
            resolved = p.resolve()
            if not resolved.is_dir():
                continue
            if resolved == desktop or resolved.is_relative_to(desktop):
                continue
            if resolved == home or resolved.is_relative_to(home):
                return resolved
        except OSError:
            continue
    return None


def validate_parent_dir(raw_path: str) -> tuple[Path | None, str]:
    """Validate a user-specified parent directory (must exist inside ``Path.home()``)."""
    text = str(raw_path or "").strip().strip('"').strip("'")
    if not text or "\x00" in text or len(text) > 500:
        return (None, "Invalid parent folder path.")
    try:
        home = Path.home().resolve()
        candidate = Path(text).expanduser()
        if candidate.is_symlink():
            return (None, "Symlink parent directories are refused for safety.")
        resolved = candidate.resolve()
        if not resolved.is_dir():
            return (None, f"Parent folder does not exist: {resolved}")
        if not (resolved == home or resolved.is_relative_to(home)):
            return (None, "Parent folder must be inside your home directory.")
        return (resolved, "")
    except OSError:
        return (None, "Parent folder could not be accessed.")


def validate_project_folder_name(raw_name: str) -> tuple[str | None, str]:
    """Validate a single-segment new project folder name (no traversal or separators)."""
    cleaned = str(raw_name or "").strip()
    if not cleaned:
        return (None, "Project folder name is required.")
    if (
        "/" in cleaned
        or "\\" in cleaned
        or ":" in cleaned
        or ".." in cleaned
        or cleaned.endswith((".", " "))
    ):
        return (None, "Project folder name must be a simple folder name with no path separators.")
    if not _PROJECT_FOLDER_NAME_RE.match(cleaned):
        return (
            None,
            "Project folder name may only contain letters, numbers, spaces, dots, hyphens, and underscores.",
        )
    stem = cleaned.split(".", 1)[0].lower()
    if stem in _WINDOWS_RESERVED_NAMES:
        return (None, "Project folder name is reserved on Windows.")
    return (cleaned, "")


def _find_composer_project_in_root(
    root: Any, uia: Any, mod: Any
) -> tuple[Any | None, str, tuple[int, int, int, int] | None, int]:
    """Find the composer-bar project pill inside an ACTIVE COM apartment.

    Returns ``(element_or_None, reason, rect_or_None, bar_count)``.
    Never inspects the left sidebar (so ``Project options`` ``⋮`` or sidebar
    project rows can never be clicked by mistake).
    """
    msg_rect: tuple[int, int, int, int] | None = None
    input_ids = (_UIA_TYPE_IDS["ComboBox"], _UIA_TYPE_IDS["Edit"])
    for el, _role, name, enabled, _in_m in _read_com_elements_from_container(
        root, uia, mod, input_ids, in_menu=False
    ):
        if not enabled:
            continue
        folded = appidentity.fold(name)
        if folded in ("messageinput", "askanything") or "messageinput" in folded:
            try:
                rc = el.CurrentBoundingRectangle
                msg_rect = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
                break
            except Exception:
                continue
    if msg_rect is None:
        return (None, "composer_not_found", None, 0)

    m_left, m_top, m_right, _m_bottom = msg_rect
    bar_controls: list[tuple[int, int, int, int, Any, str]] = []
    btn_ids = (_UIA_TYPE_IDS["Button"], _UIA_TYPE_IDS["ComboBox"], _UIA_TYPE_IDS["SplitButton"])
    for el, _role, name, enabled, _in_m in _read_com_elements_from_container(
        root, uia, mod, btn_ids, in_menu=False
    ):
        if not enabled:
            continue
        try:
            rc = el.CurrentBoundingRectangle
            left, top, right, bottom = int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)
        except Exception:
            continue
        # Strictly inside the horizontal strip right above Message input.
        if (
            left >= m_left - 24
            and right <= m_right + 24
            and bottom <= m_top + 14
            and top >= m_top - 110
            and (right - left) >= 24
            and (bottom - top) >= 16
        ):
            bar_controls.append((left, top, right, bottom, el, name))

    if not bar_controls:
        return (None, "not_on_new_conversation", None, 0)

    bar_controls.sort(key=lambda item: item[0])
    env_markers = ("this computer", "remote", "worktree", "sandbox", "devcontainer", "ssh")
    non_env: list[tuple[int, int, int, int, Any, str]] = []
    for item in bar_controls:
        folded = appidentity.fold(item[5])
        if any(appidentity.fold(m) in folded for m in env_markers):
            continue
        if _is_forbidden_label(
            folded, ("project options", "archive conversation", "more options", "select model")
        ):
            continue
        non_env.append(item)

    if not non_env:
        return (None, "not_on_new_conversation", None, len(bar_controls))

    # On New Conversation bar: [This Computer] [Project pill] [Branch pill]
    for l_pos, t_pos, r_pos, b_pos, el, name in non_env:
        folded = appidentity.fold(name)
        if "noproject" in folded or "selectproject" in folded or "project:" in folded:
            return (el, "composer_label", (l_pos, t_pos, r_pos, b_pos), len(bar_controls))
    l_pos, t_pos, r_pos, b_pos, el, _name = non_env[0]
    tag = "composer_middle" if len(bar_controls) >= 3 else "composer_first"
    return (el, tag, (l_pos, t_pos, r_pos, b_pos), len(bar_controls))


def _click_verified_rect(
    hwnd: int, expected_exe: str, rect: tuple[int, int, int, int]
) -> bool:
    """Click the exact center of a UIA-verified element rect inside ``hwnd``."""
    if not _PYAUTOGUI:
        return False
    if not verify_foreground_target(hwnd, expected_exe, allow_owned_popup=False):
        return False
    left, top, right, bottom = rect
    if right <= left or bottom <= top:
        return False
    cx = (left + right) // 2
    cy = (top + bottom) // 2
    try:
        pyautogui.click(cx, cy)
        return True
    except Exception as exc:
        _LOG.warning(f"Composer rect click failed ({type(exc).__name__})")
        return False


def invoke_composer_project_picker(
    hwnd: int, expected_exe: str
) -> tuple[bool, str]:
    """Find AND invoke the composer-bar project pill within one COM apartment.

    Falls back to a single foreground-verified click at the element's own UIA
    center rect if the Electron pill ignores UIA InvokePattern.
    """
    if not is_windows() or not hwnd or not assert_safe_target_hwnd(hwnd, expected_exe):
        return (False, "unsafe_window")
    if not installed("comtypes"):
        return (False, "comtypes_missing")

    invoked = False
    reason = "not_found"
    rect: tuple[int, int, int, int] | None = None
    bar_count = 0

    try:
        with _com_initialized():
            uia, mod, root = _open_uia_root(hwnd)
            if not root:
                return (False, "no_root")
            el, reason, rect, bar_count = _find_composer_project_in_root(root, uia, mod)
            if el is None:
                _LOG.info(
                    f"Composer project pill not found (reason={reason}, bar_count={bar_count})"
                )
                return (False, reason)
            invoked = _invoke_com_element(el, mod)
    except Exception as exc:
        _LOG.warning(f"Composer project invoke failed ({type(exc).__name__})")
        return (False, "invoke_failed")

    _LOG.info(
        f"Composer project pill invoked (reason={reason}, bar_count={bar_count}, "
        f"rect={rect}, invoked={invoked})"
    )
    if invoked:
        deadline = time.monotonic() + 0.7
        while time.monotonic() < deadline:
            if has_open_project_picker(hwnd, expected_exe):
                return (True, reason)
            time.sleep(0.1)

    # Electron dropdown pills sometimes ignore InvokePattern; click the exact UIA rect center.
    if rect is not None and _click_verified_rect(hwnd, expected_exe, rect):
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if has_open_project_picker(hwnd, expected_exe):
                return (True, f"{reason}_rect_click")
            time.sleep(0.1)
        _LOG.warning(f"Composer project pill rect click did not open menu (rect={rect})")
        return (False, "picker_did_not_open")

    return (False, "picker_did_not_open" if invoked else "invoke_failed")


def wait_for_composer_project_picker(
    hwnd: int,
    expected_exe: str,
    *,
    timeout_s: float = 1.8,
) -> tuple[bool, str]:
    """Poll briefly (e.g. after ``Ctrl+N``) until the composer-bar pill appears and opens."""
    deadline = time.monotonic() + max(0.3, timeout_s)
    last_reason = "not_on_new_conversation"
    while True:
        if has_open_project_picker(hwnd, expected_exe):
            return (True, "already_open")
        clicked, reason = invoke_composer_project_picker(hwnd, expected_exe)
        if clicked:
            return (True, f"uia:{reason}")
        last_reason = reason
        if reason not in ("not_on_new_conversation", "composer_not_found"):
            return (False, reason)
        if time.monotonic() >= deadline:
            return (False, last_reason)
        time.sleep(0.18)


def open_project_picker(
    hwnd: int,
    expected_exe: str,
    target: TargetApp = "app",
    *,
    use_uia: bool = True,
) -> tuple[bool, str]:
    """Open Antigravity's composer-bar project/folder selector dropdown.

    Never clicks the left sidebar ``Project options`` (``⋮``) button. Always
    verifies ``Search Projects`` / ``New Project`` actually opened.
    """
    if not verify_foreground_target(hwnd, expected_exe, allow_owned_popup=False):
        return (False, "focus_lost")

    if use_uia:
        if has_open_project_picker(hwnd, expected_exe):
            _LOG.info("Project picker already open")
            return (True, "already_open")
        clicked, reason = invoke_composer_project_picker(hwnd, expected_exe)
        if clicked:
            return (True, f"uia:{reason}")
        _LOG.info(f"open_project_picker UIA miss (reason={reason})")
        if reason in ("not_on_new_conversation", "composer_not_found"):
            return (False, reason)

    for key in ("project_selector", "search_projects"):
        chord = get_shortcut(key, target)
        if chord and send_chord(hwnd, expected_exe, chord):
            time.sleep(0.35)
            if not use_uia or has_open_project_picker(hwnd, expected_exe):
                _LOG.info(f"Project picker opened via shortcut ({key})")
                return (True, f"shortcut:{key}")
            send_chord(hwnd, expected_exe, "esc", allow_owned_popup=True)
    _LOG.warning("Project picker failed to open")
    return (False, "open_failed")


def select_folder_in_open_workspace_dialog(
    folder_path: str,
    expected_hwnd: int,
    expected_exe: str,
    *,
    timeout_s: float = 4.0,
) -> tuple[bool, str]:
    """Populate the ``Folder:`` edit box and click ``Select Folder`` in ``Open workspace``.

    Security invariants:
    - Only interacts with a visible top-level window titled ``Open workspace``
      owned by ``expected_hwnd`` or matching ``expected_exe``.
    - Uses UIA ``ValuePattern.SetValue`` and ``InvokePattern.Invoke`` (no blind
      keystrokes that could leak into another window).
    """
    if not is_windows() or not installed("comtypes"):
        return (False, "uia_unavailable")
    resolved, err = validate_parent_dir(folder_path)
    if resolved is None:
        return (False, err)

    target_str = str(resolved)
    deadline = time.monotonic() + max(0.5, timeout_s)
    dialog_hwnd = 0

    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        while time.monotonic() < deadline and not dialog_hwnd:
            found: list[int] = []

            def _visit(h: int, _lp: int) -> bool:
                try:
                    if not user32.IsWindowVisible(h):
                        return True
                    title = _window_title(int(h)).strip().lower()
                    if title != "open workspace":
                        return True
                    owner, root_owner = _get_owner_hwnds(int(h))
                    if owner == expected_hwnd or root_owner == expected_hwnd:
                        found.append(int(h))
                        return False
                    if assert_safe_target_hwnd(int(h), expected_exe, allow_owned_popup=True):
                        found.append(int(h))
                        return False
                except Exception:
                    pass
                return True

            user32.EnumWindows(enum_proc(_visit), 0)
            if found:
                dialog_hwnd = found[0]
                break
            time.sleep(0.15)
    except Exception as exc:
        _LOG.warning(f"Open workspace dialog scan failed ({type(exc).__name__})")
        return (False, "scan_failed")

    if not dialog_hwnd:
        return (False, "dialog_not_found")

    try:
        with _com_initialized():
            uia, mod, dlg_root = _open_uia_root(dialog_hwnd)
            if not dlg_root:
                return (False, "no_dialog_root")

            # Find the "Folder:" Edit box at the bottom of the dialog.
            edit_el = None
            for el, _role, name, enabled, _in_m in _read_com_elements_from_container(
                dlg_root, uia, mod, (_UIA_TYPE_IDS["Edit"],), in_menu=False
            ):
                if not enabled:
                    continue
                folded = appidentity.fold(name)
                if folded in ("folder", "folder:") or folded.startswith("folder"):
                    edit_el = el
                    break
            if edit_el is None:
                return (False, "folder_box_not_found")

            pat = edit_el.GetCurrentPattern(mod.UIA_ValuePatternId)
            if pat is None:
                return (False, "folder_box_not_writable")
            pat.QueryInterface(mod.IUIAutomationValuePattern).SetValue(target_str)
            time.sleep(0.15)

            # Click "Select Folder" button.
            for btn, _role, name, enabled, _in_m in _read_com_elements_from_container(
                dlg_root, uia, mod, (_UIA_TYPE_IDS["Button"],), in_menu=False
            ):
                if not enabled:
                    continue
                if appidentity.fold(name) == "selectfolder":
                    if _invoke_com_element(btn, mod):
                        return (True, "selected")
            return (False, "select_button_not_found")
    except Exception as exc:
        _LOG.warning(f"Open workspace dialog fill failed ({type(exc).__name__})")
        return (False, "fill_failed")


def has_open_project_picker(hwnd: int, expected_exe: str) -> bool:
    """True when the Antigravity ``Search Projects`` dropdown is visibly open."""
    for info in list_uia_elements(
        hwnd,
        expected_exe,
        roles=("Edit", "Menu", "MenuItem", "ListItem", "Button"),
        wake=False,
    ):
        folded = appidentity.fold(info.name)
        if folded in ("searchprojects", "newproject"):
            return True
        if info.in_menu and folded == "noproject":
            return True
    return False


def list_available_projects(
    hwnd: int,
    expected_exe: str,
    *,
    max_items: int = 30,
    max_label_len: int = 100,
) -> list[str]:
    """Read project folder names from the open Antigravity Projects picker menu."""
    projects: list[str] = []
    seen_labels: set[str] = set()
    action_folds = {appidentity.fold(m) for m in PROJECT_ACTION_MARKERS}
    elements = list_uia_elements(
        hwnd,
        expected_exe,
        roles=("MenuItem", "ListItem", "Button"),
        wake=False,
    )
    menu_items = [e for e in elements if e.in_menu or e.role in ("MenuItem", "ListItem")]
    source = menu_items if menu_items else []
    for info in source:
        if not info.enabled:
            continue
        cleaned = sanitize_text_input(info.name, single_line=True, max_len=max_label_len)
        folded = appidentity.fold(cleaned)
        label_key = cleaned.casefold()
        if not folded or label_key in seen_labels or folded in action_folds:
            continue
        if _is_forbidden_label(folded, ("search projects", "new project", "no project")):
            continue
        if len(cleaned) > max_label_len:
            continue
        seen_labels.add(label_key)
        projects.append(cleaned)
        if len(projects) >= max_items:
            break
    return projects


def find_project_matches(projects: list[str], query: str) -> tuple[str | None, list[str]]:
    """Match ``query`` strictly against ``projects``.

    Returns ``(exact_match, partial_matches)``:
    - Exact case-insensitive/folded match -> ``(label, [label])``.
    - No exact match -> ``(None, [matching labels...])``.
    """
    raw_query = str(query or "").strip().casefold()
    if not raw_query:
        return (None, [])
    exact = [label for label in projects if str(label).strip().casefold() == raw_query]
    if len(exact) == 1:
        return (exact[0], [exact[0]])
    if len(exact) > 1:
        return (None, exact)
    want = appidentity.fold(query)
    if not want:
        return (None, [])
    normalized = [label for label in projects if appidentity.fold(label) == want]
    if len(normalized) == 1:
        return (normalized[0], [normalized[0]])
    if len(normalized) > 1:
        return (None, normalized)
    return (None, [label for label in projects if want in appidentity.fold(label)])


def has_open_terminal_uia(hwnd: int, expected_exe: str) -> bool:
    """Fast local UIA check for an already-open integrated terminal pane (no vision delay)."""
    markers = ("windowspowershell", "powershell", "cmd.exe", "commandprompt", "gitbash", "pwsh")
    for info in list_uia_elements(
        hwnd,
        expected_exe,
        roles=("TabItem", "Button", "MenuItem", "ComboBox"),
        wake=False,
    ):
        folded = appidentity.fold(info.name)
        if not folded:
            continue
        if any(m in folded for m in markers):
            return True
    return False


def has_create_project_modal(hwnd: int, expected_exe: str) -> bool:
    """True when Antigravity's ``Create Project`` modal is visible."""
    has_add = False
    has_title = False
    for info in list_uia_elements(
        hwnd,
        expected_exe,
        roles=("Button", "TabItem", "RadioButton", "ListItem"),
        wake=False,
    ):
        folded = appidentity.fold(info.name)
        if "addfolder" in folded:
            has_add = True
        if "createproject" in folded:
            has_title = True
    return has_add or has_title


def sanitize_text_input(text: str, *, single_line: bool, max_len: int = 8000) -> str:
    """Strip unsafe control characters and cap length without touching regular prose."""
    raw = str(text or "")
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    if single_line:
        raw = _SINGLE_LINE_CTRL_RE.sub(" ", raw).strip()
    else:
        raw = _MULTI_LINE_CTRL_RE.sub("", raw)
    return raw[:max_len]


def _clipboard_has_non_text_windows() -> bool:
    if not is_windows():
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        if not user32.OpenClipboard(0):
            return True
        try:
            fmt = 0
            while True:
                fmt = int(user32.EnumClipboardFormats(fmt) or 0)
                if not fmt:
                    return False
                if fmt not in _TEXT_CLIPBOARD_FORMATS:
                    return True
        finally:
            user32.CloseClipboard()
    except Exception:
        return True


def _save_text_clipboard() -> tuple[bool, str]:
    if not _PYPERCLIP or _clipboard_has_non_text_windows():
        return (False, "")
    try:
        value = pyperclip.paste()
        if isinstance(value, str):
            return (True, value)
    except Exception:
        pass
    return (False, "")


def _restore_text_clipboard(saved: bool, previous: str, *, written: str) -> None:
    if not saved or not _PYPERCLIP or not written:
        return
    try:
        if pyperclip.paste() == written:
            pyperclip.copy(previous)
    except Exception:
        pass


def _type_unicode_windows(text: str) -> bool:
    if not is_windows() or not text:
        return False
    try:
        from ctypes import wintypes

        class _MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", wintypes.LONG),
                ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class _KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", wintypes.WORD),
                ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class _HARDWAREINPUT(ctypes.Structure):
            _fields_ = [
                ("uMsg", wintypes.DWORD),
                ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD),
            ]

        class _INPUT_UNION(ctypes.Union):
            _fields_ = [
                ("mi", _MOUSEINPUT),
                ("ki", _KEYBDINPUT),
                ("hi", _HARDWAREINPUT),
            ]

        class _INPUT(ctypes.Structure):
            _fields_ = [
                ("type", wintypes.DWORD),
                ("union", _INPUT_UNION),
            ]

        raw = text.encode("utf-16-le")
        code_units = [int.from_bytes(raw[i : i + 2], "little") for i in range(0, len(raw), 2)]
        arr = (_INPUT * (len(code_units) * 2))()
        for idx, unit in enumerate(code_units):
            down = arr[idx * 2]
            down.type = 1
            down.union.ki = _KEYBDINPUT(0, unit, 0x0004, 0, 0)
            up = arr[idx * 2 + 1]
            up.type = 1
            up.union.ki = _KEYBDINPUT(0, unit, 0x0004 | 0x0002, 0, 0)

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        sent = int(user32.SendInput(len(arr), arr, ctypes.sizeof(_INPUT)) or 0)
        return sent == len(arr)
    except Exception:
        return False


def send_chord(
    hwnd: int,
    expected_exe: str,
    chord: str,
    *,
    allow_owned_popup: bool = False,
    settle_s: float = _KEY_SETTLE_S,
) -> bool:
    """Send a validated key chord strictly to the verified foreground Antigravity window."""
    if not _PYAUTOGUI:
        return False
    valid = validate_shortcut(chord)
    if not valid:
        return False
    if not verify_foreground_target(hwnd, expected_exe, allow_owned_popup=allow_owned_popup):
        _LOG.warning("Aborted key chord because foreground focus drifted from target")
        return False
    parts = valid.split("+")
    try:
        if len(parts) == 1:
            pyautogui.press(parts[0])
        else:
            pyautogui.hotkey(*parts)
        if settle_s > 0:
            time.sleep(settle_s)
        return True
    except Exception as exc:
        _LOG.warning(f"Key chord failed ({type(exc).__name__})")
        return False


def _read_com_text_value(el: Any, mod: Any) -> str:
    """Try reading text from an Edit/ComboBox via UIA ValuePattern or TextPattern."""
    try:
        pat = el.GetCurrentPattern(mod.UIA_ValuePatternId)
        if pat is not None:
            val = pat.QueryInterface(mod.IUIAutomationValuePattern).CurrentValue
            if isinstance(val, str):
                return val
    except Exception:
        pass
    try:
        pat = el.GetCurrentPattern(mod.UIA_TextPatternId)
        if pat is not None:
            rng = pat.QueryInterface(mod.IUIAutomationTextPattern).DocumentRange
            if rng is not None:
                val = rng.GetText(8000)
                if isinstance(val, str):
                    return val
    except Exception:
        pass
    return ""


def _read_composer_via_uia(hwnd: int, expected_exe: str) -> tuple[bool, str]:
    """Non-destructive UIA read of Antigravity's composer (``ComboBox 'Message input'``)."""
    if not is_windows() or not hwnd or not assert_safe_target_hwnd(hwnd, expected_exe):
        return (False, "")
    if not installed("comtypes"):
        return (False, "")
    wanted = [
        appidentity.fold(n)
        for n in ("message input", "message", "ask anything", "prompt", "composer")
    ]
    role_ids = (_UIA_TYPE_IDS["ComboBox"], _UIA_TYPE_IDS["Edit"])
    try:
        with _com_initialized():
            uia, mod, root = _open_uia_root(hwnd)
            if not root:
                return (False, "")
            candidates: list[tuple[int, Any]] = []
            for el, _role, name, enabled, _in_m in _read_com_elements_from_container(
                root, uia, mod, role_ids, in_menu=False
            ):
                if not enabled:
                    continue
                score = _match_label(appidentity.fold(name), wanted, exact=False)
                if score > 0:
                    candidates.append((score, el))
            candidates.sort(key=lambda item: item[0], reverse=True)
            for _score, el in candidates[:2]:
                text = _read_com_text_value(el, mod)
                if text and text.strip():
                    return (True, sanitize_text_input(text, single_line=False, max_len=8000))
    except Exception as exc:
        _LOG.warning(f"COM UIA composer read failed ({type(exc).__name__})")
    return (False, "")


def toggle_record_audio(
    hwnd: int,
    expected_exe: str,
    target: TargetApp = "app",
    *,
    expect_recording: bool = False,
) -> tuple[bool, str]:
    """Toggle Antigravity's native ``Record voice memo`` / ``Record Audio`` (``Ctrl+M``).

    When ``expect_recording=True`` (stopping) and UIA clearly shows the idle
    record button with no active stop control, returns ``(True, "already_stopped")``
    instead of accidentally restarting recording. Never touches ``Start Voice mode``.
    """
    if not verify_foreground_target(hwnd, expected_exe, allow_owned_popup=False):
        return (False, "focus_lost")

    snap = probe_uia_mode(hwnd, wake=True)
    if snap.mode == "uia":
        buttons = list_uia_elements(hwnd, expected_exe, roles=("Button",), wake=False)
        stop_names = ("stop voice memo", "stop recording", "stop audio", "cancel recording")
        idle_names = ("record voice memo", "record audio", "start recording")
        stop_folded = tuple(appidentity.fold(s) for s in stop_names)
        idle_folded = tuple(appidentity.fold(i) for i in idle_names)
        has_stop = any(
            any(s in appidentity.fold(b.name) for s in stop_folded)
            and "voicemode" not in appidentity.fold(b.name)
            for b in buttons
            if b.enabled
        )
        has_idle = any(
            any(i in appidentity.fold(b.name) for i in idle_folded)
            and "voicemode" not in appidentity.fold(b.name)
            and "stop" not in appidentity.fold(b.name)
            for b in buttons
            if b.enabled
        )
        _LOG.info(
            f"Record toggle probe (expect_recording={expect_recording}, "
            f"has_stop={has_stop}, has_idle={has_idle})"
        )
        if expect_recording:
            if has_stop and invoke_uia_control(
                hwnd,
                expected_exe,
                names=stop_names,
                roles=("Button",),
                exclude_substrings=("voice mode",),
            ):
                return (True, "uia_stopped")
            # Do NOT assume idle name means stopped: Electron may keep the label
            # 'Record voice memo' while the button is red/active. Fall through to Ctrl+M.
        else:
            if has_stop and not has_idle:
                return (True, "already_recording")
            if has_idle and invoke_uia_control(
                hwnd,
                expected_exe,
                names=idle_names,
                roles=("Button",),
                exclude_substrings=("stop", "voice mode"),
            ):
                return (True, "uia_started")

    chord = get_shortcut("record_audio", target) or "ctrl+m"
    if send_chord(hwnd, expected_exe, chord):
        return (True, "shortcut")
    return (False, "toggle_failed")


def read_composer_text_safely(
    hwnd: int,
    expected_exe: str,
    target: TargetApp = "app",
) -> tuple[bool, str, str]:
    """Read text from Antigravity's composer without losing clipboards or logging prose.

    Prefers non-destructive UIA ``ValuePattern``/``TextPattern``; falls back to
    clipboard-preserving ``Ctrl+A`` + ``Ctrl+C`` with an ephemeral sentinel.
    Returns ``(ok, text, method)``.
    """
    if not verify_foreground_target(hwnd, expected_exe, allow_owned_popup=False):
        return (False, "", "focus_lost")

    ok_uia, uia_text = _read_composer_via_uia(hwnd, expected_exe)
    if ok_uia and uia_text.strip():
        return (True, uia_text, "uia_value")

    if not _PYAUTOGUI or not _PYPERCLIP:
        return (False, "", "clipboard_unavailable")
    if _clipboard_has_non_text_windows():
        return (False, "", "non_text_clipboard")

    # Focus composer cleanly before Ctrl+A / Ctrl+C.
    focused = invoke_uia_control(
        hwnd,
        expected_exe,
        names=("message input", "message", "ask anything", "prompt", "composer"),
        roles=("ComboBox", "Edit"),
        prefer_focus=True,
    )
    if not focused:
        chord = get_shortcut("focus_composer", target)
        if chord:
            send_chord(hwnd, expected_exe, chord)

    saved, previous = _save_text_clipboard()
    if not saved:
        return (False, "", "clipboard_snapshot_failed")
    sentinel = f"__OPENAGENT_AG_COPY_{time.monotonic_ns()}__"
    copied = ""
    try:
        pyperclip.copy(sentinel)
        if not send_chord(hwnd, expected_exe, "ctrl+a", settle_s=0.06):
            return (False, "", "focus_lost")
        if not send_chord(hwnd, expected_exe, "ctrl+c", settle_s=0.06):
            return (False, "", "focus_lost")
        deadline = time.monotonic() + 0.55
        while time.monotonic() < deadline:
            cur = pyperclip.paste()
            if isinstance(cur, str) and cur != sentinel:
                copied = cur
                break
            time.sleep(0.05)
    except Exception as exc:
        _LOG.warning(f"Composer copy failed ({type(exc).__name__})")
        return (False, "", type(exc).__name__)
    finally:
        if saved:
            try:
                pyperclip.copy(previous)
            except Exception:
                pass
        # Without a successful snapshot we never write a sentinel or clear the clipboard.

    cleaned = sanitize_text_input(copied, single_line=False, max_len=8000).strip()
    if not cleaned:
        return (True, "", "clipboard_empty")
    return (True, cleaned, "clipboard")


def replace_composer_text_safely(
    hwnd: int,
    expected_exe: str,
    text: str,
    target: TargetApp = "app",
) -> tuple[bool, str]:
    """Select all composer text and replace with ``text`` WITHOUT pressing Enter."""
    if not verify_foreground_target(hwnd, expected_exe, allow_owned_popup=False):
        return (False, "focus_lost")
    focused = invoke_uia_control(
        hwnd,
        expected_exe,
        names=("message input", "message", "ask anything", "prompt", "composer"),
        roles=("ComboBox", "Edit"),
        prefer_focus=True,
    )
    if not focused:
        chord = get_shortcut("focus_composer", target)
        if chord:
            send_chord(hwnd, expected_exe, chord)
    if not send_chord(hwnd, expected_exe, "ctrl+a", settle_s=0.06):
        return (False, "focus_lost")
    return paste_text_safely(hwnd, expected_exe, text, single_line=False, allow_owned_popup=False)


def paste_text_safely(
    hwnd: int,
    expected_exe: str,
    text: str,
    *,
    single_line: bool = False,
    allow_owned_popup: bool = False,
) -> tuple[bool, str]:
    """Insert draft text safely into ``hwnd`` without pressing Enter or clobbering clipboards.

    Returns ``(ok, method_or_reason)``. Never logs the inserted text.
    """
    cleaned = sanitize_text_input(text, single_line=single_line)
    if not cleaned:
        return (False, "empty_text")
    if not _PYAUTOGUI:
        return (False, "pyautogui_missing")
    if not verify_foreground_target(hwnd, expected_exe, allow_owned_popup=allow_owned_popup):
        return (False, "focus_lost")

    has_non_text = _clipboard_has_non_text_windows()
    if not has_non_text and _PYPERCLIP:
        saved, previous = _save_text_clipboard()
        if saved:
            try:
                pyperclip.copy(cleaned)
                if not verify_foreground_target(
                    hwnd, expected_exe, allow_owned_popup=allow_owned_popup
                ):
                    return (False, "focus_lost")
                pyautogui.hotkey("ctrl", "v")
                time.sleep(_PASTE_SETTLE_S)
                return (True, "clipboard")
            except Exception as exc:
                _LOG.warning(f"Clipboard paste failed ({type(exc).__name__})")
                return (False, type(exc).__name__)
            finally:
                _restore_text_clipboard(saved, previous, written=cleaned)

    # Clipboard snapshot unavailable or non-text clipboard: preserve it via SendInput.
    lines = cleaned.split("\n")
    for idx, line in enumerate(lines):
        if not verify_foreground_target(hwnd, expected_exe, allow_owned_popup=allow_owned_popup):
            return (False, "focus_lost")
        if line and not _type_unicode_windows(line):
            return (False, "unicode_input_failed")
        if idx < len(lines) - 1 and not single_line:
            if not send_chord(
                hwnd,
                expected_exe,
                "shift+enter",
                allow_owned_popup=allow_owned_popup,
                settle_s=0.04,
            ):
                return (False, "newline_failed")
    time.sleep(_PASTE_SETTLE_S)
    return (True, "unicode_input_clipboard_preserved")
