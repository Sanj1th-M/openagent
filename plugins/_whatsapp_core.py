"""Shared WhatsApp Desktop session, safety, and Windows UIA driver.

Leading underscore keeps core/plugin_loader.py from registering this file as a
tool; plugins/whatsapp_call.py, plugins/whatsapp_search.py, and
actions/send_message.py import their shared locks, state, focus guards, and
verified Windows UIA helpers from here.

Live-probed against WhatsApp Desktop 2.2645.101.0 (WhatsApp.Root.exe + child
msedgewebview2.exe Chrome_WidgetWin_1 HWND containing the WebView2 UIA tree):
  - Chat header right cluster (same horizontal row):
      Button 'Video call'
      Button 'Voice call'
      Button 'Search'
      Button 'Menu'
  - Active chat indicators:
      Button 'Contact info <name>'
      Edit   'Type a message to <name>'
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Literal

from core import appidentity, outcome, runtime_log, screenview
from core.lazyimport import LazyModule, installed

_log = runtime_log.get_logger("whatsapp")

_PYAUTOGUI = installed("pyautogui")
_PYPERCLIP = installed("pyperclip")


def _configure_pyautogui(module: Any) -> None:
    module.FAILSAFE = True
    module.PAUSE = 0.06


pyautogui = LazyModule("pyautogui", _configure_pyautogui)
pyperclip = LazyModule("pyperclip")

DRAFT_TIMEOUT_SECONDS = 90.0
ACTIVE_CHAT_TTL_SECONDS = 300.0
DUPLICATE_SEND_WINDOW_SECONDS = 15.0
MIN_CONFIRM_DELAY_SECONDS = 1.0
LAUNCH_POLL_TIMEOUT_SECONDS = 8.0
LAUNCH_POLL_INTERVAL_SECONDS = 0.25

HeaderButtonKind = Literal["video", "voice", "search", "menu"]

# Exact button names observed in live WhatsApp Desktop 2.2645.101.0 UIA tree.
_HEADER_BUTTON_NAMES: dict[HeaderButtonKind, tuple[str, ...]] = {
    "video": ("video call",),
    "voice": ("voice call",),
    "search": ("search", "search in chat"),
    "menu": ("menu", "more options"),
}

# Language-independent fallback indices inside the rightmost 4-button chat header row.
_HEADER_BUTTON_CLUSTER_INDEX: dict[HeaderButtonKind, int] = {
    "video": -4,
    "voice": -3,
    "search": -2,
    "menu": -1,
}

CallControlAction = Literal["end", "mute", "unmute", "share_screen"]

# Call-state indicators checked inside visible WhatsApp windows.
_ACTIVE_CALL_MARKERS = (
    "calling",
    "ringing",
    "end call",
    "leave call",
    "hang up",
    "mute microphone",
    "unmute microphone",
    "turn off camera",
    "turn on camera",
    "share screen",
    "stop sharing",
    "connecting",
)

_CALL_END_NAMES = ("end call", "leave call", "hang up", "decline")
_CALL_MUTE_NAMES = ("mute", "mute microphone", "mute mic", "mute audio")
_CALL_UNMUTE_NAMES = ("unmute", "unmute microphone", "unmute mic", "unmute audio")
_CALL_SHARE_NAMES = (
    "share screen",
    "screen share",
    "start sharing",
    "stop sharing",
    "stop screen share",
    "share your screen",
)
_CALL_DROPDOWN_NOISE = ("arrow", "options", "select ", "chevron", "dropdown", "settings", "devices")


@dataclass
class PendingWhatsAppDraft:
    receiver: str
    receiver_key: str
    message: str
    message_hash: str
    pid: int | None
    created_at: float


@dataclass
class ActiveWhatsAppChat:
    receiver_key: str
    receiver_display: str
    pid: int
    updated_at: float


@dataclass
class LastSentRecord:
    receiver_key: str
    message_hash: str
    sent_at: float


@dataclass
class CallsContactRow:
    name: str
    name_key: str
    has_video: bool
    has_voice: bool
    left: int
    top: int
    right: int
    bottom: int


pending_draft: PendingWhatsAppDraft | None = None
active_chat: ActiveWhatsAppChat | None = None
last_sent: dict[tuple[str, str], float] | None = None
state_lock = threading.Lock()
ui_lock = threading.Lock()


def get() -> tuple[None, str]:
    """Compatibility hook for actions/send_message.py legacy driver lookup."""
    return None, "using shared draft/UIA helpers directly"


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def get_os() -> str:
    try:
        cfg = json.loads((_base_dir() / "config" / "api_keys.json").read_text(encoding="utf-8"))
        return str(cfg.get("os_system", "windows")).lower()
    except Exception:
        return "windows"


def require_pyautogui() -> None:
    if not _PYAUTOGUI:
        raise RuntimeError("PyAutoGUI not installed. Run: pip install pyautogui")


def message_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def fold_receiver(name: str) -> str:
    return appidentity.fold(name)


def check_multiline_safe(message: str, label: str = "messages") -> str | None:
    """Block multiline typing when pyperclip is missing (write() turns \\n into Enter)."""
    if ("\n" in message or "\r" in message) and not _PYPERCLIP:
        return (
            f"pyperclip is not installed, so multiline {label} cannot be safely "
            "typed without pressing Enter on newlines"
        )
    return None


def get_live_draft(*, include_expired: bool = False) -> PendingWhatsAppDraft | None:
    """Keep expired drafts for compose cleanup; never return them as sendable."""
    with state_lock:
        draft = pending_draft
        if draft is not None:
            elapsed = time.monotonic() - draft.created_at
            if elapsed >= 0 and (
                include_expired or elapsed <= DRAFT_TIMEOUT_SECONDS
            ):
                return draft
        return None


def get_pending_draft_receiver() -> str:
    draft = get_live_draft()
    return draft.receiver if draft is not None else ""


def set_pending_draft(draft: PendingWhatsAppDraft | None) -> None:
    global pending_draft
    with state_lock:
        pending_draft = draft


def get_live_active_chat() -> ActiveWhatsAppChat | None:
    global active_chat
    with state_lock:
        if active_chat is None:
            return None
        if time.monotonic() - active_chat.updated_at > ACTIVE_CHAT_TTL_SECONDS:
            active_chat = None
            return None
        return active_chat


def set_active_chat(receiver_display: str, pid: int | None) -> None:
    global active_chat
    if pid is None:
        return
    with state_lock:
        active_chat = ActiveWhatsAppChat(
            receiver_key=fold_receiver(receiver_display),
            receiver_display=receiver_display,
            pid=int(pid),
            updated_at=time.monotonic(),
        )


def clear_active_chat() -> None:
    global active_chat
    with state_lock:
        active_chat = None


def invalidate_if_pid_changed(current_pid: int | None) -> None:
    """Clear stale chat/draft state when WhatsApp closes or restarts with a new PID."""
    global active_chat, pending_draft
    with state_lock:
        if current_pid is None:
            active_chat = None
            pending_draft = None
            return
        if active_chat is not None and active_chat.pid != current_pid:
            active_chat = None
        if pending_draft is not None and pending_draft.pid not in (None, current_pid):
            pending_draft = None


def can_reuse_active_chat(receiver_key: str, pid: int) -> bool:
    chat = get_live_active_chat()
    if chat is None:
        return False
    return chat.pid == pid and chat.receiver_key == receiver_key


def is_recent_duplicate(receiver_key: str, msg_hash: str) -> bool:
    key = (receiver_key, msg_hash)
    now = time.monotonic()
    global last_sent
    with state_lock:
        if last_sent is None:
            return False
        expired = [
            item for item, sent_at in last_sent.items()
            if now - sent_at > DUPLICATE_SEND_WINDOW_SECONDS
        ]
        for item in expired:
            del last_sent[item]
        return key in last_sent


def record_last_sent(receiver_key: str, msg_hash: str) -> None:
    global last_sent
    now = time.monotonic()
    with state_lock:
        if last_sent is None:
            last_sent = {}
        expired = [
            item for item, sent_at in last_sent.items()
            if now - sent_at > DUPLICATE_SEND_WINDOW_SECONDS
        ]
        for item in expired:
            del last_sent[item]
        last_sent[(receiver_key, msg_hash)] = now


def is_whatsapp_match(match: Any) -> bool:
    """Return True only when `match` is genuinely WhatsApp — never a title-only hit."""
    name = getattr(match, "name", "") or ""
    stem = appidentity.fold(os.path.splitext(name)[0])
    if not stem:
        return False
    if "whatsapp" in stem:
        return True
    if stem == "applicationframehost":
        titles = getattr(match, "titles", None) or []
        return any(appidentity.fold(t) == "whatsapp" for t in titles)
    return False


def whatsapp_allowed_pids(root_pid: int) -> set[int]:
    """Return `root_pid` plus recursive child PIDs (handles WebView2 focus)."""
    allowed = {int(root_pid)}
    try:
        import psutil

        for child in psutil.Process(int(root_pid)).children(recursive=True):
            allowed.add(int(child.pid))
    except Exception:
        pass
    return allowed


def is_whatsapp_foreground(root_pid: int) -> bool:
    """Return True only when the keyboard-focused window belongs to WhatsApp."""
    try:
        fg_pid = int(screenview.foreground_pid() or 0)
    except Exception:
        return False
    if fg_pid == 0:
        return False
    return fg_pid in whatsapp_allowed_pids(root_pid)


def focus_whatsapp_strict() -> int | None:
    """Focus a verified WhatsApp process and confirm it owns foreground focus."""
    for match in appidentity.running("WhatsApp"):
        if not is_whatsapp_match(match):
            continue
        pid = int(match.pid)
        if appidentity.focus(match) and is_whatsapp_foreground(pid):
            return pid
    return None


def _open_app_fallback(app_name: str) -> bool:
    require_pyautogui()
    os_name = get_os()
    try:
        if os_name == "windows":
            pyautogui.press("win")
            time.sleep(0.5)
            paste_text(app_name)
            time.sleep(0.6)
            pyautogui.press("enter")
            time.sleep(2.5)
            return True
        if os_name == "mac":
            res = subprocess.run(
                ["open", "-a", app_name],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            time.sleep(2.5)
            return res.returncode == 0
        for launcher in (["gtk-launch", app_name.lower()], [app_name.lower()]):
            try:
                subprocess.Popen(
                    launcher,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                time.sleep(2.5)
                return True
            except FileNotFoundError:
                continue
        return False
    except Exception as exc:
        print(f"[WhatsAppCore] Could not open {app_name}: {type(exc).__name__}")
        return False


def trigger_whatsapp_launch() -> bool:
    """Wake/launch WhatsApp Desktop cleanly without hijacking unrelated windows."""
    if get_os() == "windows":
        startfile = getattr(os, "startfile", None)
        if callable(startfile):
            try:
                startfile("whatsapp:")  # hardcoded constant protocol URI
                return True
            except Exception as exc:
                print(
                    f"[WhatsAppCore] whatsapp: URI launch failed ({type(exc).__name__}); falling back."
                )
    return _open_app_fallback("WhatsApp")


def launch_and_focus_whatsapp(timeout: float = LAUNCH_POLL_TIMEOUT_SECONDS) -> int | None:
    """Launch/wake WhatsApp and poll until a verified WhatsApp window holds focus."""
    if not trigger_whatsapp_launch():
        return None
    deadline = time.monotonic() + timeout
    while True:
        pid = focus_whatsapp_strict()
        if pid is not None:
            return pid
        if time.monotonic() >= deadline:
            return None
        time.sleep(LAUNCH_POLL_INTERVAL_SECONDS)


def focus_lost_failure(action_label: str, receiver: str = "") -> str:
    return outcome.failed(
        "whatsapp",
        f"WhatsApp lost foreground focus before {action_label} - nothing was clicked or typed",
        platform="WhatsApp",
        to=receiver,
    )


def paste_text(text: str) -> None:
    require_pyautogui()
    os_name = get_os()
    paste_hotkey = ("command", "v") if os_name == "mac" else ("ctrl", "v")
    if _PYPERCLIP:
        pyperclip.copy(text)
        time.sleep(0.15)
        pyautogui.hotkey(*paste_hotkey)
        time.sleep(0.1)
    else:
        pyautogui.write(text, interval=0.03)


def clear_text_box() -> None:
    require_pyautogui()
    os_name = get_os()
    select_all = ("command", "a") if os_name == "mac" else ("ctrl", "a")
    pyautogui.hotkey(*select_all)
    time.sleep(0.1)
    pyautogui.press("delete")
    time.sleep(0.1)


def clear_and_paste(text: str) -> None:
    clear_text_box()
    paste_text(text)


def search_global(query: str) -> None:
    require_pyautogui()
    os_name = get_os()
    search_hotkey = ("command", "f") if os_name == "mac" else ("ctrl", "f")
    pyautogui.hotkey(*search_hotkey)
    time.sleep(0.5)
    clear_and_paste(query)
    time.sleep(1.0)


def read_focused_box_text() -> str | None:
    """Read focused input box via unique sentinel clipboard probe; restores clipboard."""
    if not _PYPERCLIP:
        return None
    require_pyautogui()
    try:
        prev_clip = pyperclip.paste()
    except Exception:
        prev_clip = None

    sentinel = f"__OA_PROBE_{uuid.uuid4().hex}__"
    os_name = get_os()
    select_all = ("command", "a") if os_name == "mac" else ("ctrl", "a")
    copy_key = ("command", "c") if os_name == "mac" else ("ctrl", "c")

    try:
        pyperclip.copy(sentinel)
        time.sleep(0.06)
        pyautogui.hotkey(*select_all)
        time.sleep(0.08)
        pyautogui.hotkey(*copy_key)
        time.sleep(0.12)
        val = pyperclip.paste()
        if val == sentinel:
            return ""
        return str(val)
    except Exception:
        return None
    finally:
        if prev_clip is not None:
            try:
                pyperclip.copy(prev_clip)
            except Exception:
                pass


def say(player: Any, prompt: str) -> None:
    if player and hasattr(player, "request_say"):
        try:
            player.request_say(prompt)
        except Exception:
            pass


def write_log(player: Any, msg: str) -> None:
    if player and hasattr(player, "write_log"):
        try:
            player.write_log(msg)
        except Exception:
            pass


# ── Windows UIA Adapter (verified live against WhatsApp.Root.exe 2.2645.101.0) ──


def is_uia_available() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import pywinauto  # noqa: F401
        import win32gui  # noqa: F401
        import win32process  # noqa: F401

        return True
    except Exception:
        return False


@contextmanager
def _com_apartment() -> Iterator[None]:
    """Initialize COM on worker threads before pywinauto UIA calls."""
    coinit = None
    couninit = None
    try:
        import pythoncom

        pythoncom.CoInitialize()
        coinit = True
        couninit = pythoncom.CoUninitialize
    except Exception:
        pass
    try:
        yield
    finally:
        if coinit and couninit is not None:
            try:
                couninit()
            except Exception:
                pass


def find_webview_hwnds(root_pid: int) -> list[int]:
    """Find visible WebView2 Chrome_WidgetWin_1 HWNDs owned by WhatsApp's PID family."""
    if sys.platform != "win32":
        return []
    try:
        import win32gui
        import win32process
    except Exception:
        return []

    allowed = whatsapp_allowed_pids(root_pid)
    hits: list[int] = []

    def _cb(hwnd: int, _extra: Any) -> bool:
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if int(pid) not in allowed:
                return True
            cls = win32gui.GetClassName(hwnd) or ""
            title = (win32gui.GetWindowText(hwnd) or "").lower()
            if cls == "Chrome_WidgetWin_1" and "whatsapp" in title:
                hits.append(int(hwnd))
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_cb, None)
    except Exception:
        return []
    return hits


def _uia_window(hwnd: int) -> Any | None:
    try:
        from pywinauto import Desktop

        return Desktop(backend="uia").window(handle=int(hwnd))
    except Exception:
        return None


def _chat_header_buttons(win: Any) -> list[Any]:
    """Return enabled visible Button controls inside the right-side chat header strip."""
    wr = win.rectangle()
    min_left = wr.left + int(wr.width() * 0.4)
    max_top = wr.top + max(200, int(wr.height() * 0.25))
    found: list[Any] = []
    for ctrl in win.descendants(control_type="Button"):
        try:
            r = ctrl.rectangle()
            if r.width() <= 0 or r.height() <= 0:
                continue
            if r.left >= min_left and r.top <= max_top and ctrl.is_enabled():
                found.append(ctrl)
        except Exception:
            continue
    return found


def _select_header_button_from_list(buttons: list[Any], kind: HeaderButtonKind) -> Any | None:
    """Resolve one unambiguous chat-header button by live name, then row order."""
    wanted_names = _HEADER_BUTTON_NAMES[kind]
    exact: list[Any] = []
    for btn in buttons:
        try:
            nm = (btn.element_info.name or "").strip().casefold()
            if nm in wanted_names:
                exact.append(btn)
        except Exception:
            continue
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None

    # Language-independent fallback: rightmost 4 horizontally aligned header buttons.
    # Group buttons whose vertical centers fall within 25px of each other.
    rows: list[list[Any]] = []
    for btn in buttons:
        try:
            r = btn.rectangle()
            cy = (r.top + r.bottom) // 2
        except Exception:
            continue
        placed = False
        for row in rows:
            try:
                rr = row[0].rectangle()
                rcy = (rr.top + rr.bottom) // 2
            except Exception:
                continue
            if abs(cy - rcy) <= 25:
                row.append(btn)
                placed = True
                break
        if not placed:
            rows.append([btn])

    candidate_rows = [row for row in rows if len(row) >= 4]
    if len(candidate_rows) != 1:
        return None
    aligned = sorted(candidate_rows[0], key=lambda b: b.rectangle().left)
    idx = _HEADER_BUTTON_CLUSTER_INDEX[kind]
    return aligned[idx]


_COMPOSE_LABEL = "type a message to "


def _chat_controls(win: Any, control_type: str, prefix: str) -> list[tuple[Any, str]]:
    controls = []
    for ctrl in win.descendants(control_type=control_type):
        name = (ctrl.element_info.name or "").strip()
        if name.casefold().startswith(prefix) and ctrl.is_visible():
            controls.append((ctrl, name[len(prefix) :].strip()))
    return controls


def get_open_chat_name(root_pid: int) -> str:
    """Read the currently open WhatsApp chat contact name via UIA, or '' if unknown."""
    if not is_uia_available():
        return ""
    hwnds = find_webview_hwnds(root_pid)
    if len(hwnds) != 1:
        return ""
    with _com_apartment():
        win = _uia_window(hwnds[0])
        if win is None:
            return ""
        try:
            controls = _chat_controls(win, "Edit", _COMPOSE_LABEL)
            if not controls:
                controls = _chat_controls(win, "Button", "contact info ")
            return controls[0][1] if len(controls) == 1 else ""
        except Exception:
            return ""


def read_chat_compose(
    root_pid: int, receiver: str, *, take_focus: bool = False
) -> str | None:
    """Read the uniquely identified, focused compose control for this exact chat."""
    return _read_chat_edit(root_pid, _COMPOSE_LABEL, receiver, take_focus=take_focus)


def read_global_chat_search(root_pid: int) -> str | None:
    """Read the focused Chats search box, never the in-chat or Calls search."""
    return _read_chat_edit(root_pid, "search or start a new chat", "")


def _read_chat_edit(
    root_pid: int, prefix: str, suffix: str, *, take_focus: bool = False
) -> str | None:
    if not is_uia_available() or not is_whatsapp_foreground(root_pid):
        return None
    hwnds = find_webview_hwnds(root_pid)
    if len(hwnds) != 1:
        return None
    with _com_apartment():
        win = _uia_window(hwnds[0])
        if win is None:
            return None
        try:
            controls = _chat_controls(win, "Edit", prefix)
            if len(controls) != 1:
                return None
            edit, name = controls[0]
            if name.casefold() != suffix.strip().casefold() or not edit.is_enabled():
                return None
            if take_focus and not edit.has_keyboard_focus():
                edit.set_focus()
            if not edit.has_keyboard_focus() or not is_whatsapp_foreground(root_pid):
                return None
            value = _read_edit_value(edit)
            if value is not None:
                return value.replace("\r\n", "\n").replace("\r", "\n")
        except Exception:
            return None
    return None


def find_header_button_info(root_pid: int, kind: HeaderButtonKind) -> tuple[bool, str]:
    """Check whether a chat header button is currently present, enabled, and unambiguous."""
    if not is_uia_available():
        return False, "Windows UI Automation (pywinauto/pywin32) is not available"
    hwnds = find_webview_hwnds(root_pid)
    if not hwnds:
        return False, "could not locate the WhatsApp WebView2 window"
    with _com_apartment():
        win = _uia_window(hwnds[0])
        if win is None:
            return False, "could not attach to the WhatsApp UIA window"
        try:
            btn = _select_header_button_from_list(_chat_header_buttons(win), kind)
        except Exception as exc:
            return False, f"UIA lookup failed ({type(exc).__name__})"
        if btn is None:
            return False, f"could not find an enabled '{kind}' button in this chat header"
        return True, ""


def click_header_button(
    root_pid: int, kind: HeaderButtonKind, *, expected_chat: str | None = None
) -> tuple[bool, str]:
    """Verify foreground focus, locate the exact header button, and invoke/click it."""
    if not is_uia_available():
        return False, "Windows UI Automation (pywinauto/pywin32) is not available"
    if not is_whatsapp_foreground(root_pid):
        return False, "WhatsApp lost foreground focus before clicking the button"
    hwnds = find_webview_hwnds(root_pid)
    if not hwnds:
        return False, "could not locate the WhatsApp WebView2 window"
    with _com_apartment():
        win = _uia_window(hwnds[0])
        if win is None:
            return False, "could not attach to the WhatsApp UIA window"
        try:
            btn = _select_header_button_from_list(_chat_header_buttons(win), kind)
        except Exception as exc:
            return False, f"UIA lookup failed ({type(exc).__name__})"
        if btn is None:
            return False, f"could not find an enabled '{kind}' button in this chat header"

        def can_activate() -> bool:
            return (
                expected_chat is None
                or get_open_chat_name(root_pid).casefold() == expected_chat.casefold()
            ) and is_whatsapp_foreground(root_pid)

        if not can_activate():
            return False, "WhatsApp lost focus or changed chats before clicking the button"
        try:
            btn.invoke()
            return True, ""
        except Exception:
            if not can_activate():
                return False, "WhatsApp lost focus or changed chats before clicking the button"
            try:
                btn.click_input()
                return True, ""
            except Exception as exc:
                return False, f"could not activate '{kind}' button ({type(exc).__name__})"


def _focus_hwnd(hwnd: int) -> bool:
    """Bring a specific Windows HWND to the foreground (mirrors core/appidentity.py)."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        SW_RESTORE = 9
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        if user32.SetForegroundWindow(hwnd):
            return True
        fore = user32.GetForegroundWindow()
        if not fore:
            return False
        their = user32.GetWindowThreadProcessId(fore, None)
        ours = kernel32.GetCurrentThreadId()
        if their == ours:
            return False
        if not user32.AttachThreadInput(ours, their, True):
            return False
        try:
            user32.BringWindowToTop(hwnd)
            return bool(user32.SetForegroundWindow(hwnd))
        finally:
            user32.AttachThreadInput(ours, their, False)
    except Exception:
        return False


_IGNORED_WINDOW_CLASS_PREFIXES = (
    "ime",
    "msctfime",
    "gdi+ hook",
    ".net-broadcasteventwindow",
    "h.notifyicon",
    "intermediate d3d window",
    "inputnonclientpointersource",
    "progman",
    "shell_traywnd",
)


def find_whatsapp_window_hwnds(root_pid: int) -> list[tuple[int, str, int]]:
    """Return `(hwnd, title, area)` for visible WhatsApp windows, smallest first."""
    if sys.platform != "win32":
        return []
    try:
        import win32gui
        import win32process
    except Exception:
        return []

    allowed = whatsapp_allowed_pids(root_pid)
    hits: list[tuple[int, str, int]] = []

    def _cb(hwnd: int, _extra: Any) -> bool:
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if int(pid) not in allowed:
                return True
            cls = (win32gui.GetClassName(hwnd) or "").strip()
            cl = cls.casefold()
            if not cl or any(cl.startswith(prefix) for prefix in _IGNORED_WINDOW_CLASS_PREFIXES):
                return True
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            w, h = right - left, bottom - top
            if w < 250 or h < 180:
                return True
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            hits.append((int(hwnd), title, w * h))
        except Exception:
            pass
        return True

    try:
        win32gui.EnumWindows(_cb, None)
    except Exception:
        return []
    # Smaller popup windows come first so active call popups beat the main chat window.
    hits.sort(key=lambda item: item[2])
    return hits


def _call_controls_in_window(win: Any) -> list[Any]:
    """Return enabled visible Button/ToggleButton controls from a WhatsApp window."""
    out: list[Any] = []
    for ct in ("Button", "ToggleButton"):
        try:
            ctrls = win.descendants(control_type=ct)
        except Exception:
            continue
        for ctrl in ctrls:
            try:
                r = ctrl.rectangle()
                if r.width() <= 0 or r.height() <= 0 or not ctrl.is_enabled():
                    continue
                out.append(ctrl)
            except Exception:
                continue
    return out


def _select_call_control(
    win_rect: Any,
    controls: list[Any],
    action: CallControlAction,
    *,
    is_popup: bool,
) -> tuple[str, Any | None]:
    """Select an active-call control. Returns `(status, ctrl)`.

    Status is one of:
      - `"found"`   : unambiguous control matched by exact ARIA name (verified semantics)
      - `"approx"`  : positional bottom-bar fallback inside a verified call popup window
      - `"already"` : mute/unmute already in the requested state (do not click!)
      - `"none"`    : no safe unambiguous control found
    """

    def _name(c: Any) -> str:
        try:
            return (c.element_info.name or "").strip().casefold()
        except Exception:
            return ""

    if action == "end":
        exact = [c for c in controls if _name(c) in _CALL_END_NAMES]
        if len(exact) == 1:
            return "found", exact[0]
        if len(exact) > 1:
            return "none", None
    elif action == "mute":
        if any(_name(c) in _CALL_UNMUTE_NAMES for c in controls):
            return "already", None
        exact = [c for c in controls if _name(c) in _CALL_MUTE_NAMES]
        if len(exact) == 1:
            return "found", exact[0]
        # Avoid clicking a mismatched chevron/label if ambiguous.
        if len(exact) > 1:
            return "none", None
    elif action == "unmute":
        if any(_name(c) in _CALL_MUTE_NAMES for c in controls):
            return "already", None
        exact = [c for c in controls if _name(c) in _CALL_UNMUTE_NAMES]
        if len(exact) == 1:
            return "found", exact[0]
        if len(exact) > 1:
            return "none", None
    elif action == "share_screen":
        exact = [c for c in controls if _name(c) in _CALL_SHARE_NAMES]
        if len(exact) == 1:
            return "found", exact[0]
        if len(exact) > 1:
            return "none", None

    # Positional bottom-bar fallback ONLY inside a dedicated smaller call popup window
    # (never inside the main chat window, so 'Voice message' or 'Close' can never match).
    if not is_popup:
        return "none", None

    w = max(1, win_rect.right - win_rect.left)
    h = max(1, win_rect.bottom - win_rect.top)
    min_top = win_rect.top + int(h * 0.78)
    bottom_btns: list[Any] = []
    for c in controls:
        try:
            r = c.rectangle()
            if r.top < min_top or r.width() < 28 or r.height() < 28:
                continue
            nm = _name(c)
            if any(tok in nm for tok in _CALL_DROPDOWN_NOISE):
                continue
            bottom_btns.append(c)
        except Exception:
            continue

    if not bottom_btns:
        return "none", None

    if action == "end":
        right_group = [c for c in bottom_btns if c.rectangle().left >= win_rect.left + int(w * 0.70)]
        if right_group:
            right_group.sort(key=lambda c: c.rectangle().right)
            return "approx", right_group[-1]
        return "none", None

    if action in ("mute", "unmute"):
        left_group = [
            c
            for c in bottom_btns
            if c.rectangle().left < win_rect.left + int(w * 0.35) and c.rectangle().width() >= 36
        ]
        left_group.sort(key=lambda c: c.rectangle().left)
        # Bottom-bar order verified in screenshot: [0]=camera pill, [1]=mic mute/unmute pill.
        if len(left_group) >= 2:
            return "approx", left_group[1]
        return "none", None

    if action == "share_screen":
        center_group: list[Any] = []
        for c in bottom_btns:
            r = c.rectangle()
            cx_ratio = ((r.left + r.right) / 2 - win_rect.left) / w
            if 0.30 <= cx_ratio <= 0.70:
                center_group.append(c)
        center_group.sort(key=lambda c: c.rectangle().left)
        # Center group verified in screenshot: [0]=reactions, [1]=share screen, [2]=add, [3]=chat.
        if len(center_group) == 4:
            return "approx", center_group[1]
        return "none", None

    return "none", None


def _find_active_call_window(root_pid: int) -> tuple[int | None, bool]:
    """Return `(hwnd, is_popup)` for an active WhatsApp call popup without stalling.

    Never scans `win.descendants()` on the massive maximized main chat window
    (which previously blocked voice confirmation for ~30.9 seconds).
    """
    wins = find_whatsapp_window_hwnds(root_pid)
    if not wins:
        return None, False
    max_area = max(area for _h, _t, area in wins)

    for hwnd, title, area in wins:
        tl = title.casefold()
        if tl and any(tok in tl for tok in ("voice call", "video call", "calling")):
            return hwnd, True
        is_small_popup = (len(wins) >= 2 and area < max_area * 0.85) or (
            len(wins) == 1 and area < 1_000_000
        )
        if not is_small_popup:
            continue
        with _com_apartment():
            win = _uia_window(hwnd)
            if win is None:
                continue
            try:
                ctrls = _call_controls_in_window(win)
                names = {(c.element_info.name or "").strip().casefold() for c in ctrls}
                if names.intersection(_ACTIVE_CALL_MARKERS):
                    return hwnd, True
                for txt in win.descendants(control_type="Text"):
                    tn = (txt.element_info.name or "").strip().casefold()
                    if tn in (
                        "calling...",
                        "calling",
                        "ringing...",
                        "ringing",
                        "connecting...",
                    ):
                        return hwnd, True
            except Exception:
                continue
    return None, False


def is_call_active(root_pid: int) -> bool:
    """Return True if WhatsApp currently shows an active/outgoing call window or control."""
    if not is_uia_available():
        return False
    hwnd, _is_popup = _find_active_call_window(root_pid)
    return hwnd is not None


def control_active_call(
    root_pid: int,
    action: CallControlAction,
) -> tuple[bool, bool, str]:
    """Perform `end`, `mute`, `unmute`, or `share_screen` on the active WhatsApp call.

    Returns `(ok, verified, detail)`. Never closes the main WhatsApp window and
    never clicks outside a verified WhatsApp call window.
    """
    if not is_uia_available():
        _log.info(f"Call control aborted (action={action}, reason=uia_unavailable)")
        return False, False, "Windows UI Automation (pywinauto/pywin32) is not available"

    wins = find_whatsapp_window_hwnds(root_pid)
    hwnd, is_popup = _find_active_call_window(root_pid)
    if hwnd is None:
        _log.info(
            f"Call control aborted (action={action}, reason=no_call_window, win_count={len(wins)})"
        )
        return False, False, "there is no active WhatsApp call window on screen"

    if not _focus_hwnd(hwnd):
        if focus_whatsapp_strict() is None:
            _log.info(f"Call control aborted (action={action}, reason=focus_failed)")
            return False, False, "could not bring the WhatsApp call window to the foreground"
    time.sleep(0.2)
    if not is_whatsapp_foreground(root_pid):
        _log.info(f"Call control aborted (action={action}, reason=focus_lost)")
        return False, False, "WhatsApp lost foreground focus before controlling the call"

    with _com_apartment():
        win = _uia_window(hwnd)
        if win is None:
            _log.info(f"Call control aborted (action={action}, reason=uia_attach_failed)")
            return False, False, "could not attach to the WhatsApp call window"
        try:
            wr = win.rectangle()
            controls = _call_controls_in_window(win)
        except Exception as exc:
            _log.info(
                f"Call control aborted (action={action}, reason=uia_inspect_error, "
                f"err={type(exc).__name__})"
            )
            return False, False, f"could not inspect the call window ({type(exc).__name__})"

        status, target = _select_call_control(wr, controls, action, is_popup=is_popup)
        if status == "already":
            state_word = "muted" if action == "mute" else "unmuted"
            _log.info(f"Call control skipped (action={action}, reason=already_{state_word})")
            return True, True, f"already {state_word}"
        if status == "none" or target is None:
            _log.info(
                f"Call control aborted (action={action}, reason=button_not_found, "
                f"is_popup={is_popup}, ctrl_count={len(controls)})"
            )
            return False, False, f"could not safely locate the '{action}' button in the call window"

        if not is_whatsapp_foreground(root_pid):
            _log.info(f"Call control aborted (action={action}, reason=focus_lost_pre_click)")
            return False, False, "WhatsApp lost foreground focus before clicking the call control"

        try:
            target.click_input()
        except Exception:
            try:
                target.invoke()
            except Exception as exc:
                _log.info(
                    f"Call control aborted (action={action}, reason=click_failed, "
                    f"err={type(exc).__name__})"
                )
                return False, False, f"could not click '{action}' ({type(exc).__name__})"

    if action == "end":
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            time.sleep(0.2)
            if not is_call_active(root_pid):
                _log.info(f"Call control done (action=end, verified=True, match={status})")
                return True, True, "call ended"
        _log.info(f"Call control unverified (action=end, reason=still_visible, match={status})")
        return True, False, "clicked End call, but the call window was still visible"

    if action in ("mute", "unmute"):
        if status == "found":
            time.sleep(0.2)
            with _com_apartment():
                win2 = _uia_window(hwnd)
                if win2 is not None:
                    try:
                        c2 = _call_controls_in_window(win2)
                        check_status, _ = _select_call_control(
                            win2.rectangle(), c2, action, is_popup=is_popup
                        )
                        if check_status == "already":
                            word = "muted" if action == "mute" else "unmuted"
                            _log.info(f"Call control done (action={action}, verified=True)")
                            return True, True, f"call {word}"
                    except Exception:
                        pass
        _log.info(f"Call control unverified (action={action}, match={status})")
        return True, False, f"clicked the {action} control, but could not confirm state"

    _log.info(
        f"Call control done (action=share_screen, verified={status == 'found'}, match={status})"
    )
    return True, status == "found", "clicked Share screen"


def wait_for_call_ui(root_pid: int, timeout: float = 1.5) -> bool:
    """Fast-poll until an outgoing/active WhatsApp call popup is observed."""
    deadline = time.monotonic() + timeout
    while True:
        if is_call_active(root_pid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


def ensure_chat_open(
    contact: str,
    *,
    allow_tier1: bool = True,
) -> tuple[int | None, int, str | None]:
    """Ensure WhatsApp is focused on `contact` using 3-tier reuse + UIA check.

    Returns `(pid, tier, error_message)`. On failure, `pid` is None and zero
    keystrokes were sent into any non-WhatsApp window.
    """
    receiver_key = fold_receiver(contact)
    pid = focus_whatsapp_strict()
    if pid is not None:
        invalidate_if_pid_changed(pid)
        open_name = get_open_chat_name(pid)
        header_matches = bool(open_name and fold_receiver(open_name) == receiver_key)
        if allow_tier1 and (header_matches or can_reuse_active_chat(receiver_key, pid)):
            # Tier 1: verified UIA header match (or live active-chat match when UIA unavailable).
            if not open_name or header_matches:
                set_active_chat(contact, pid)
                return pid, 1, None
        # Tier 2: WhatsApp already running, switch to target contact via Ctrl+F.
        time.sleep(0.35)
        if not is_whatsapp_foreground(pid):
            return None, 2, "WhatsApp lost foreground focus before searching for the contact"
        search_global(contact)
        pyautogui.press("enter")
        time.sleep(0.8)
        set_active_chat(contact, pid)
        return pid, 2, None

    # Tier 3: wake/launch WhatsApp from tray or cold state, poll until foreground.
    invalidate_if_pid_changed(None)
    pid = launch_and_focus_whatsapp()
    if pid is None:
        return None, 3, "WhatsApp could not be brought to the foreground"
    time.sleep(0.5)
    if not is_whatsapp_foreground(pid):
        return None, 3, "WhatsApp lost foreground focus before searching for the contact"
    search_global(contact)
    pyautogui.press("enter")
    time.sleep(0.8)
    set_active_chat(contact, pid)
    return pid, 3, None


def find_in_chat_search_input(root_pid: int) -> Any | None:
    """Locate the in-chat message search Edit box (right pane, upper half)."""
    if not is_uia_available():
        return None
    hwnds = find_webview_hwnds(root_pid)
    if not hwnds:
        return None
    with _com_apartment():
        win = _uia_window(hwnds[0])
        if win is None:
            return None
        wr = win.rectangle()
        min_left = wr.left + int(wr.width() * 0.4)
        max_top = wr.top + int(wr.height() * 0.4)
        for ctrl in win.descendants(control_type="Edit"):
            try:
                r = ctrl.rectangle()
                if r.width() <= 0 or r.height() <= 0:
                    continue
                if r.left >= min_left and r.top <= max_top and ctrl.is_enabled():
                    return ctrl
            except Exception:
                continue
    return None


def click_in_chat_nav(root_pid: int, direction: Literal["next", "prev"]) -> tuple[bool, str]:
    """Click the next/previous match chevron inside the WhatsApp in-chat search pane."""
    if not is_uia_available():
        return False, "Windows UI Automation is not available"
    if not is_whatsapp_foreground(root_pid):
        return False, "WhatsApp lost foreground focus before navigating search matches"
    hwnds = find_webview_hwnds(root_pid)
    if not hwnds:
        return False, "could not locate the WhatsApp WebView2 window"
    if direction == "prev":
        wanted: tuple[str, ...] = ("previous", "prev", "up")
    else:
        wanted = ("next", "down")
    with _com_apartment():
        win = _uia_window(hwnds[0])
        if win is None:
            return False, "could not attach to the WhatsApp UIA window"
        wr = win.rectangle()
        min_left = wr.left + int(wr.width() * 0.5)
        max_top = wr.top + int(wr.height() * 0.4)
        for ctrl in win.descendants(control_type="Button"):
            try:
                r = ctrl.rectangle()
                if r.width() <= 0 or r.height() <= 0 or not ctrl.is_enabled():
                    continue
                if r.left < min_left or r.top > max_top:
                    continue
                nm = (ctrl.element_info.name or "").strip().casefold()
                if any(tok in nm for tok in wanted):
                    if not is_whatsapp_foreground(root_pid):
                        return False, "WhatsApp lost foreground focus before navigating matches"
                    try:
                        ctrl.invoke()
                    except Exception:
                        ctrl.click_input()
                    return True, ""
            except Exception:
                continue
    return False, f"could not find the '{direction}' search match button"


# ── Live-verified Calls-tab helpers (WhatsApp Desktop 2.2645.101.0) ──────────


def _is_center_inside(inner: Any, outer: Any) -> bool:
    cx = (inner.left + inner.right) // 2
    cy = (inner.top + inner.bottom) // 2
    return bool(outer.left <= cx <= outer.right and outer.top <= cy <= outer.bottom)


def _parse_calls_contact_name(row_name: str) -> str:
    """Strip trailing 'Video call' / 'Voice call' button labels from a Contacts row."""
    cleaned = " ".join((row_name or "").split()).strip()
    lower = cleaned.casefold()
    for suffix in (
        " video call voice call",
        " voice call video call",
        " video call",
        " voice call",
    ):
        if lower.endswith(suffix):
            return cleaned[: len(cleaned) - len(suffix)].strip()
    return cleaned


def resolve_calls_contact_row(
    matches: list[CallsContactRow],
    query: str,
) -> tuple[CallsContactRow | None, list[str]]:
    """Choose one unambiguous contact row or return up to 5 candidate names to ask about.

    Priority:
      1. Unique exact folded match -> return it.
      2. Multiple exact matches -> disambiguate (never guess).
      3. Sole partial match -> return it (caller confirms using full resolved name).
      4. Multiple partial matches -> disambiguate (never guess).
      5. Zero matches -> (None, []).
    """
    if not matches:
        return None, []
    q_key = fold_receiver(query)
    exact = [m for m in matches if m.name_key == q_key]
    if len(exact) == 1:
        return exact[0], []
    if len(exact) > 1:
        return None, [m.name for m in exact[:5]]
    if len(matches) == 1:
        return matches[0], []
    return None, [m.name for m in matches[:5]]


def _find_calls_sidebar_button(win: Any) -> Any | None:
    """Locate the left-sidebar 'Calls' navigation button (left < wr.left + 120)."""
    wr = win.rectangle()
    max_left = wr.left + 120
    for ctrl in win.descendants(control_type="Button"):
        try:
            r = ctrl.rectangle()
            if r.width() <= 0 or r.height() <= 0 or not ctrl.is_enabled():
                continue
            if r.left >= max_left:
                continue
            nm = (ctrl.element_info.name or "").strip().casefold()
            if nm == "calls":
                return ctrl
        except Exception:
            continue
    return None


def _find_calls_search_edit(win: Any) -> Any | None:
    """Locate the active Calls panel search Edit box, excluding the hidden Chats box."""
    wr = win.rectangle()
    max_left = wr.left + 720
    min_top = wr.top + 140
    max_top = wr.top + 280
    preferred: list[Any] = []
    fallback: list[Any] = []
    for ctrl in win.descendants(control_type="Edit"):
        try:
            r = ctrl.rectangle()
            if r.width() <= 0 or r.height() <= 0 or not ctrl.is_enabled():
                continue
            if r.left < wr.left or r.right > wr.right or r.top < wr.top or r.bottom > wr.bottom:
                continue
            if r.left >= max_left or not (min_top <= r.top <= max_top):
                continue
            nm = (ctrl.element_info.name or "").strip().casefold()
            if nm == "search or start a new chat":
                continue
            if "search name" in nm or "username" in nm:
                preferred.append(ctrl)
            else:
                fallback.append(ctrl)
        except Exception:
            continue
    if preferred:
        return preferred[0]
    if fallback:
        return fallback[0]
    return None


def _read_edit_value(edit: Any) -> str | None:
    """Read an Edit control's current text via UIA ValuePattern, or None if unavailable."""
    try:
        val = edit.get_value()
        if val is not None:
            return str(val)
    except Exception:
        pass
    try:
        iface = getattr(edit, "iface_value", None)
        if iface is not None:
            val = iface.CurrentValue
            if val is not None:
                return str(val)
    except Exception:
        pass
    return None


def _focus_and_fill_calls_search(root_pid: int, edit: Any, contact: str) -> bool:
    """Click inside the WebView2 Calls search box, paste `contact`, and verify it landed."""
    wanted = fold_receiver(contact)
    # In WebView2, click_input() reliably gives HTML DOM focus (green ring + cursor),
    # whereas set_focus() can silently return without moving DOM focus off the tab button.
    try:
        edit.click_input()
    except Exception:
        try:
            edit.set_focus()
        except Exception:
            return False

    time.sleep(0.15)
    if not is_whatsapp_foreground(root_pid):
        return False

    clear_and_paste(contact)
    time.sleep(0.2)

    val = _read_edit_value(edit)
    if val is not None and wanted in fold_receiver(val):
        return True
    box_text = read_focused_box_text()
    if box_text is not None and wanted in fold_receiver(box_text):
        return True
    # If neither UIA ValuePattern nor clipboard read-back could read anything at all,
    # return False so we retry cleanly instead of falsely claiming contact not found.
    if val is None and box_text is None:
        return False
    return False


def open_calls_tab(root_pid: int, timeout: float = 2.0) -> tuple[bool, str]:
    """Open the dedicated left-sidebar Calls tab and wait for its search input."""
    if not is_uia_available():
        return False, "Windows UI Automation (pywinauto/pywin32) is not available"
    if not is_whatsapp_foreground(root_pid):
        return False, "WhatsApp lost foreground focus before opening Calls"
    hwnds = find_webview_hwnds(root_pid)
    if not hwnds:
        return False, "could not locate the WhatsApp WebView2 window"

    with _com_apartment():
        win = _uia_window(hwnds[0])
        if win is None:
            return False, "could not attach to the WhatsApp UIA window"
        if _find_calls_search_edit(win) is not None:
            return True, ""
        btn = _find_calls_sidebar_button(win)
        if btn is None:
            return False, "could not find the Calls tab button in WhatsApp"
        if not is_whatsapp_foreground(root_pid):
            return False, "WhatsApp lost foreground focus before clicking Calls"
        try:
            btn.invoke()
        except Exception:
            try:
                btn.click_input()
            except Exception as exc:
                return False, f"could not open Calls tab ({type(exc).__name__})"

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.15)
            if _find_calls_search_edit(win) is not None:
                time.sleep(0.25)  # allow WebView2 panel transition to settle
                return True, ""
    return False, "WhatsApp Calls search box did not appear after opening Calls"


def search_calls_contact(root_pid: int, contact: str) -> tuple[bool, str]:
    """Open Calls tab, click its search box, paste `contact`, and verify text landed."""
    ok, err = open_calls_tab(root_pid)
    if not ok:
        return False, err
    hwnds = find_webview_hwnds(root_pid)
    if not hwnds:
        return False, "could not locate the WhatsApp WebView2 window"

    filled = False
    with _com_apartment():
        win = _uia_window(hwnds[0])
        if win is None:
            return False, "could not attach to the WhatsApp UIA window"
        for attempt in range(2):
            edit = _find_calls_search_edit(win)
            if edit is None:
                return False, "could not locate the WhatsApp Calls search box"
            if not is_whatsapp_foreground(root_pid):
                return False, "WhatsApp lost foreground focus before typing in Calls search"
            if _focus_and_fill_calls_search(root_pid, edit, contact):
                filled = True
                break
            if attempt == 0:
                time.sleep(0.25)

    if not filled:
        return False, "could not type the contact name into the WhatsApp Calls search box"
    time.sleep(0.5)
    return True, ""


def _extract_calls_contacts(win: Any, query: str) -> list[tuple[CallsContactRow, Any, Any]]:
    """Extract (row_info, video_btn, voice_btn) tuples from the Calls -> Contacts section."""
    wr = win.rectangle()
    max_left = wr.left + 720
    contacts_top: int | None = None
    recent_calls_top: int | None = None

    for ctrl in win.descendants(control_type="Text"):
        try:
            r = ctrl.rectangle()
            if r.width() <= 0 or r.height() <= 0 or r.left >= max_left or r.top < wr.top + 220:
                continue
            nm = (ctrl.element_info.name or "").strip().casefold()
            if nm == "contacts" and contacts_top is None:
                contacts_top = int(r.top)
            elif nm == "calls" and contacts_top is not None and r.top > contacts_top:
                recent_calls_top = int(r.top)
                break
        except Exception:
            continue

    if contacts_top is None:
        return []

    buttons = win.descendants(control_type="Button")
    inline_video: list[Any] = []
    inline_voice: list[Any] = []
    row_buttons: list[Any] = []

    for btn in buttons:
        try:
            r = btn.rectangle()
            if r.width() <= 0 or r.height() <= 0 or not btn.is_enabled():
                continue
            if r.left >= max_left or r.top <= contacts_top:
                continue
            if recent_calls_top is not None and r.top >= recent_calls_top:
                continue
            nm = (btn.element_info.name or "").strip().casefold()
            if nm == "video call":
                inline_video.append(btn)
            elif nm == "voice call":
                inline_voice.append(btn)
            elif r.width() >= 200 and ("video call" in nm or "voice call" in nm):
                row_buttons.append(btn)
        except Exception:
            continue

    q_key = fold_receiver(query)
    out: list[tuple[CallsContactRow, Any, Any]] = []
    for row_btn in row_buttons:
        try:
            rr = row_btn.rectangle()
            display_name = _parse_calls_contact_name(row_btn.element_info.name or "")
            name_key = fold_receiver(display_name)
            if not name_key:
                continue
            if q_key and q_key not in name_key and name_key not in q_key:
                continue
            v_btn = next(
                (b for b in inline_video if _is_center_inside(b.rectangle(), rr)),
                None,
            )
            a_btn = next(
                (b for b in inline_voice if _is_center_inside(b.rectangle(), rr)),
                None,
            )
            if v_btn is None and a_btn is None:
                continue
            out.append(
                (
                    CallsContactRow(
                        name=display_name,
                        name_key=name_key,
                        has_video=v_btn is not None,
                        has_voice=a_btn is not None,
                        left=int(rr.left),
                        top=int(rr.top),
                        right=int(rr.right),
                        bottom=int(rr.bottom),
                    ),
                    v_btn,
                    a_btn,
                )
            )
        except Exception:
            continue
    return out


def find_calls_contact_matches(root_pid: int, contact: str) -> list[CallsContactRow]:
    """Return matching Contacts rows inside the WhatsApp Calls tab."""
    if not is_uia_available():
        return []
    hwnds = find_webview_hwnds(root_pid)
    if not hwnds:
        return []
    with _com_apartment():
        win = _uia_window(hwnds[0])
        if win is None:
            return []
        try:
            return [row for row, _vb, _ab in _extract_calls_contacts(win, contact)]
        except Exception:
            return []


def click_calls_contact_button(
    root_pid: int,
    resolved_name: str,
    call_type: Literal["voice", "video"],
) -> tuple[bool, str]:
    """Verify foreground focus, re-find `resolved_name` in Calls -> Contacts, and click."""
    if not is_uia_available():
        return False, "Windows UI Automation (pywinauto/pywin32) is not available"
    if not is_whatsapp_foreground(root_pid):
        return False, "WhatsApp lost foreground focus before placing the call"
    hwnds = find_webview_hwnds(root_pid)
    if not hwnds:
        return False, "could not locate the WhatsApp WebView2 window"

    with _com_apartment():
        win = _uia_window(hwnds[0])
        if win is None:
            return False, "could not attach to the WhatsApp UIA window"
        try:
            entries = _extract_calls_contacts(win, resolved_name)
        except Exception as exc:
            return False, f"UIA lookup in Calls failed ({type(exc).__name__})"

        target_key = fold_receiver(resolved_name)
        exact = [entry for entry in entries if entry[0].name_key == target_key]
        if len(exact) != 1:
            return False, f"could not uniquely confirm '{resolved_name}' in WhatsApp Calls"

        _row, v_btn, a_btn = exact[0]
        btn = v_btn if call_type == "video" else a_btn
        if btn is None:
            return False, f"'{resolved_name}' has no enabled {call_type} call button in Calls"
        if not is_whatsapp_foreground(root_pid):
            return False, "WhatsApp lost foreground focus before clicking the call button"
        # Prefer a direct pointer click on the nested inline icon button so WebView2
        # activates ONLY the Voice/Video icon instead of bubbling to the parent row.
        try:
            btn.click_input()
            return True, ""
        except Exception:
            try:
                btn.invoke()
                return True, ""
            except Exception as exc:
                return False, f"could not click {call_type} call button ({type(exc).__name__})"
