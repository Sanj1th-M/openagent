import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from core import appidentity, outcome, screenview
from core.lazyimport import LazyModule, installed
from plugins import _whatsapp_core as wa

# Imported on first USE, not at launch — see core/lazyimport.py. PAUSE is 0.06
# here rather than computer_control's 0.05, as it always was: typing into
# somebody else's chat window wants a little more room than a hotkey does.
_PYAUTOGUI = installed("pyautogui")
_PYPERCLIP = installed("pyperclip")


def _configure_pyautogui(module) -> None:
    module.FAILSAFE = True
    module.PAUSE    = 0.06


pyautogui = LazyModule("pyautogui", _configure_pyautogui)
pyperclip = LazyModule("pyperclip")

def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent

def _get_os() -> str:
    try:
        cfg = json.loads(
            (_base_dir() / "config" / "api_keys.json").read_text(encoding="utf-8")
        )
        return cfg.get("os_system", "windows").lower()
    except Exception:
        return "windows"


def _require_pyautogui():
    if not _PYAUTOGUI:
        raise RuntimeError("PyAutoGUI not installed. Run: pip install pyautogui")


def _paste_text(text: str, *, ready: Callable[[], bool] | None = None) -> bool:
    _require_pyautogui()

    os_name = _get_os()
    paste_hotkey = ("command", "v") if os_name == "mac" else ("ctrl", "v")

    if _PYPERCLIP:
        pyperclip.copy(text)
        time.sleep(0.15)
        if ready is not None and not ready():
            return False
        pyautogui.hotkey(*paste_hotkey)
        time.sleep(0.1)
    else:
        if ready is not None and not ready():
            return False
        pyautogui.write(text, interval=0.03)
    return True


def _clear_and_paste(text: str) -> None:
    _require_pyautogui()
    os_name = _get_os()
    select_all = ("command", "a") if os_name == "mac" else ("ctrl", "a")
    pyautogui.hotkey(*select_all)
    time.sleep(0.1)
    pyautogui.press("delete")
    time.sleep(0.1)
    _paste_text(text)

def _open_app(app_name: str) -> bool:
    _require_pyautogui()
    os_name = _get_os()

    try:
        if os_name == "windows":
            pyautogui.press("win")
            time.sleep(0.5)
            _paste_text(app_name)
            time.sleep(0.6)
            pyautogui.press("enter")
            time.sleep(2.5)
            return True

        elif os_name == "mac":
            result = subprocess.run(
                ["open", "-a", app_name],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            )
            if result.returncode != 0:
                result = subprocess.run(
                    ["open", "-a", f"{app_name}.app"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                )
            time.sleep(2.5)
            return result.returncode == 0

        else: 
            launched = False
            for launcher in [
                ["gtk-launch", app_name.lower()],
                [app_name.lower()],
            ]:
                try:
                    subprocess.Popen(
                        launcher,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    launched = True
                    break
                except FileNotFoundError:
                    continue
            time.sleep(2.5)
            return launched

    except Exception as e:
        print(f"[SendMessage] ⚠️ Could not open {app_name}: {e}")
        return False


def _open_browser_url(url: str) -> bool:
    import webbrowser
    try:
        webbrowser.open(url)
        time.sleep(4.0) 
        return True
    except Exception as e:
        print(f"[SendMessage] ⚠️ Could not open browser: {e}")
        return False

def _search_in_app(query: str) -> None:
    _require_pyautogui()
    os_name = _get_os()
    search_hotkey = ("command", "f") if os_name == "mac" else ("ctrl", "f")

    pyautogui.hotkey(*search_hotkey)
    time.sleep(0.5)
    _clear_and_paste(query)
    time.sleep(1.0)

_DRAFT_TIMEOUT_SECONDS = wa.DRAFT_TIMEOUT_SECONDS
_ACTIVE_CHAT_TTL_SECONDS = wa.ACTIVE_CHAT_TTL_SECONDS
_DUPLICATE_SEND_WINDOW_SECONDS = wa.DUPLICATE_SEND_WINDOW_SECONDS
_MIN_CONFIRM_DELAY_SECONDS = wa.MIN_CONFIRM_DELAY_SECONDS
_LAUNCH_POLL_TIMEOUT_SECONDS = wa.LAUNCH_POLL_TIMEOUT_SECONDS
_LAUNCH_POLL_INTERVAL_SECONDS = wa.LAUNCH_POLL_INTERVAL_SECONDS

# Shared type aliases and locks so send_message, whatsapp_call, and whatsapp_search
# share ONE state store and ONE UI lock (zero cross-tool interleaving or drift).
_PendingWhatsAppDraft = wa.PendingWhatsAppDraft
_ActiveWhatsAppChat = wa.ActiveWhatsAppChat
_LastSentRecord = wa.LastSentRecord
_draft_lock = wa.state_lock
_ui_lock = wa.ui_lock


def _message_hash(text: str) -> str:
    return wa.message_hash(text)


def _fold_receiver(name: str) -> str:
    return wa.fold_receiver(name)


def _check_multiline_safe(message: str) -> str | None:
    """Block multiline typing when pyperclip is missing (write() turns \\n into Enter)."""
    if ("\n" in message or "\r" in message) and not _PYPERCLIP:
        return (
            "pyperclip is not installed, so multiline messages cannot be safely "
            "drafted without pressing Enter on newlines"
        )
    return None


def _get_live_draft() -> _PendingWhatsAppDraft | None:
    return wa.get_live_draft()


def _get_pending_draft_receiver() -> str:
    return wa.get_pending_draft_receiver()


def _get_live_active_chat() -> _ActiveWhatsAppChat | None:
    return wa.get_live_active_chat()


def _set_active_chat(receiver_display: str, pid: int | None) -> None:
    wa.set_active_chat(receiver_display, pid)


def _clear_active_chat() -> None:
    wa.clear_active_chat()


def _invalidate_if_pid_changed(current_pid: int | None) -> None:
    wa.invalidate_if_pid_changed(current_pid)


def _is_recent_duplicate(receiver_key: str, msg_hash: str) -> bool:
    return wa.is_recent_duplicate(receiver_key, msg_hash)


def _record_last_sent(receiver_key: str, msg_hash: str) -> None:
    wa.record_last_sent(receiver_key, msg_hash)


def _draft_desktop(app_name: str, receiver: str, message: str) -> bool:
    """Open app, open the chat, and paste the message WITHOUT pressing Enter."""
    if not _open_app(app_name):
        return False

    time.sleep(1.0)
    _search_in_app(receiver)
    pyautogui.press("enter")
    time.sleep(0.8)

    _paste_text(message)
    time.sleep(0.2)
    return True


def _is_whatsapp_match(match) -> bool:
    """Return True only when `match` is genuinely WhatsApp — never a title-only hit.

    Rejects editors/IDEs/browsers (e.g. Antigravity, Code, Chrome) whose window
    title happens to contain "WhatsApp". Allows ApplicationFrameHost.exe only
    when a window title matches "WhatsApp" exactly.
    """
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


def _whatsapp_allowed_pids(root_pid: int) -> set[int]:
    """Return `root_pid` plus recursive child PIDs (handles WebView2 focus)."""
    allowed = {int(root_pid)}
    try:
        import psutil

        for child in psutil.Process(int(root_pid)).children(recursive=True):
            allowed.add(int(child.pid))
    except Exception:
        pass
    return allowed


def _is_whatsapp_foreground(root_pid: int) -> bool:
    """Return True only when the keyboard-focused window belongs to WhatsApp."""
    try:
        fg_pid = int(screenview.foreground_pid() or 0)
    except Exception:
        return False
    if fg_pid == 0:
        return False
    return fg_pid in _whatsapp_allowed_pids(root_pid)


def _focus_whatsapp_strict() -> int | None:
    """Focus a verified WhatsApp process and confirm it owns foreground focus."""
    for match in appidentity.running("WhatsApp"):
        if not _is_whatsapp_match(match):
            continue
        pid = int(match.pid)
        if appidentity.focus(match) and _is_whatsapp_foreground(pid):
            return pid
    return None


def _trigger_whatsapp_launch() -> bool:
    """Wake/launch WhatsApp Desktop cleanly without hijacking unrelated windows."""
    if _get_os() == "windows":
        startfile = getattr(os, "startfile", None)
        if callable(startfile):
            try:
                startfile("whatsapp:")  # constant protocol URI; wakes Store WhatsApp
                return True
            except Exception as exc:
                print(f"[SendMessage] whatsapp: URI launch failed ({type(exc).__name__}); falling back.")
    return _open_app("WhatsApp")


def _launch_and_focus_whatsapp(timeout: float = _LAUNCH_POLL_TIMEOUT_SECONDS) -> int | None:
    """Launch/wake WhatsApp and poll until a verified WhatsApp window holds focus."""
    if not _trigger_whatsapp_launch():
        return None
    deadline = time.monotonic() + timeout
    while True:
        pid = _focus_whatsapp_strict()
        if pid is not None:
            return pid
        if time.monotonic() >= deadline:
            return None
        time.sleep(_LAUNCH_POLL_INTERVAL_SECONDS)


def _focus_lost_failure(action_label: str, receiver: str) -> str:
    return outcome.failed(
        "send_message",
        f"WhatsApp lost foreground focus before {action_label} - nothing was typed or sent",
        platform="WhatsApp",
        to=receiver,
    )


def _focus_app_pid(app_name: str) -> int | None:
    """Bring `app_name` to the foreground and return its PID, or None on failure."""
    if app_name.lower().strip() == "whatsapp":
        return _focus_whatsapp_strict()
    matches = appidentity.running(app_name)
    for match in matches:
        if appidentity.focus(match):
            return int(match.pid)
    return None


def _refocus_app(app_name: str) -> bool:
    """Bring `app_name` to the foreground; return True only if focus succeeded."""
    return _focus_app_pid(app_name) is not None


def _clear_verified_text(read: Callable[[], str | None], expected: str) -> bool:
    """Clear the identified input only while it still contains the expected text."""
    if read() != expected:
        return False
    if expected:
        select_all = ("command", "a") if _get_os() == "mac" else ("ctrl", "a")
        pyautogui.hotkey(*select_all)
        if read() != expected:
            return False
        pyautogui.press("delete")
    return read() == ""


def _clear_compose(pid: int, receiver: str, expected: str) -> bool:
    return _clear_verified_text(lambda: wa.read_chat_compose(pid, receiver), expected)


def _select_whatsapp_chat(pid: int, receiver: str) -> bool:
    _require_pyautogui()
    if not _is_whatsapp_foreground(pid) or "\n" in receiver or "\r" in receiver:
        return False

    def read_search() -> str | None:
        return wa.read_global_chat_search(pid)

    search_hotkey = ("command", "f") if _get_os() == "mac" else ("ctrl", "f")
    pyautogui.hotkey(*search_hotkey)
    time.sleep(0.5)
    before = read_search()
    if before is None or not _clear_verified_text(read_search, before):
        return False
    query = receiver.strip()
    if not _paste_text(query, ready=lambda: read_search() == ""):
        return False
    time.sleep(1.0)
    if read_search() != query:
        return False
    pyautogui.press("enter")
    time.sleep(0.8)
    return True


def _compose_failure(receiver: str) -> str:
    return outcome.failed(
        "send_message",
        "could not verify the expected WhatsApp chat, focused compose box, and text; "
        "open the chat and check the message box before trying again",
        platform="WhatsApp",
        to=receiver,
    )


def _compose_text(message: str) -> str:
    return message.replace("\r\n", "\n").replace("\r", "\n")


def _say(player, prompt: str) -> None:
    if player and hasattr(player, "request_say"):
        try:
            player.request_say(prompt)
        except Exception:
            pass


def _whatsapp_status() -> str:
    """Read-only inspection of current WhatsApp draft and active chat state."""
    now = time.monotonic()
    draft = _get_live_draft()
    chat = _get_live_active_chat()
    parts: list[str] = []
    if draft is not None:
        left = max(0, int(_DRAFT_TIMEOUT_SECONDS - (now - draft.created_at)))
        parts.append(
            f"pending draft for {draft.receiver} ({len(draft.message)} chars, {left}s left)"
        )
    if chat is not None:
        left = max(0, int(_ACTIVE_CHAT_TTL_SECONDS - (now - chat.updated_at)))
        parts.append(f"active chat: {chat.receiver_display} ({left}s left)")
    if not parts:
        return outcome.done(
            "send_message",
            platform="WhatsApp",
            state="no pending draft and no active chat tracked",
        )
    return outcome.done(
        "send_message",
        platform="WhatsApp",
        state="; ".join(parts),
    )


def _refocus_and_send(draft: _PendingWhatsAppDraft) -> tuple[str, int | None]:
    """Submit only the recorded text in the verified recipient's compose box."""
    _require_pyautogui()
    receiver = draft.receiver
    pid = _focus_app_pid("WhatsApp")
    if pid is None:
        return _focus_lost_failure("sending the draft", receiver), None
    if draft.pid is not None and pid != draft.pid:
        _invalidate_if_pid_changed(pid)
        return outcome.failed(
            "send_message",
            "WhatsApp appears to have restarted since drafting - nothing was sent",
            platform="WhatsApp",
            to=receiver,
        ), pid

    time.sleep(0.35)
    expected = _compose_text(draft.message)
    if not expected.strip() or wa.read_chat_compose(pid, receiver) != expected:
        return _compose_failure(receiver), pid

    if time.monotonic() - draft.created_at > _DRAFT_TIMEOUT_SECONDS:
        return outcome.failed(
            "send_message",
            "the WhatsApp draft expired before sending",
            platform="WhatsApp",
            to=receiver,
        ), pid

    pyautogui.press("enter")
    after = None
    for delay in (0.45, 0.45):
        time.sleep(delay)
        after = wa.read_chat_compose(pid, receiver)
        if after in ("", None):
            break

    if after == "":
        return outcome.done(
            "send_message",
            platform="WhatsApp",
            to=receiver,
            verified=True,
        ), pid
    if after == expected:
        return outcome.failed(
            "send_message",
            "the message was NOT sent - the draft is still in the WhatsApp message box",
            platform="WhatsApp",
            to=receiver,
        ), pid
    return outcome.unverified(
        "send_message",
        "Enter was pressed in WhatsApp, but the message box could not be verified empty",
        platform="WhatsApp",
        to=receiver,
    ), pid


def _draft_whatsapp(receiver: str, message: str, player=None) -> str:
    """Draft a WhatsApp message using 3-tier chat reuse and voice confirmation."""
    multiline_err = _check_multiline_safe(message)
    if multiline_err:
        return outcome.failed("send_message", multiline_err, platform="WhatsApp", to=receiver)

    if not _ui_lock.acquire(timeout=0.5):
        return outcome.ask(
            "send_message",
            "WhatsApp is still finishing the previous step - ask the user to wait a moment",
            platform="WhatsApp",
            to=receiver,
        )

    try:
        receiver_key = _fold_receiver(receiver)
        existing = _get_live_draft()
        if existing is not None:
            if existing.receiver.strip().casefold() == receiver.strip().casefold():
                return _edit_whatsapp_draft_locked(message, player=player)
            return outcome.ask(
                "send_message",
                f"there is already an unsent WhatsApp draft for {existing.receiver} waiting "
                "for confirmation - ask the user if they want to send or discard it first",
                platform="WhatsApp",
                to=receiver,
            )

        msg_hash = _message_hash(message)
        if _is_recent_duplicate(receiver_key, msg_hash):
            return outcome.ask(
                "send_message",
                f"that exact message was just sent to {receiver} a moment ago - "
                "ask the user if they really want to send it again after a few seconds",
                platform="WhatsApp",
                to=receiver,
            )

        expired = wa.get_live_draft(include_expired=True)
        if expired is not None and expired.receiver.strip().casefold() != receiver.strip().casefold():
            return outcome.ask(
                "send_message",
                f"the expired WhatsApp draft for {expired.receiver} may still be in the "
                "message box; open that chat and cancel it before drafting for another recipient",
                platform="WhatsApp",
                to=receiver,
            )

        if not wa.is_uia_available():
            return outcome.failed(
                "send_message",
                "verifying the WhatsApp compose box requires Windows UI Automation",
                platform="WhatsApp",
                to=receiver,
            )

        pid = _focus_whatsapp_strict()
        tier = 2
        if pid is None:
            tier = 3
            pid = _launch_and_focus_whatsapp()
            if pid is None:
                return _focus_lost_failure("searching for the contact", receiver)
        else:
            open_name = wa.get_open_chat_name(pid)
            if open_name.casefold() == receiver.strip().casefold():
                tier = 1
        _invalidate_if_pid_changed(pid)

        if tier != 1 and not _select_whatsapp_chat(pid, receiver):
            return outcome.failed(
                "send_message",
                "could not verify the WhatsApp contact search field or its text",
                platform="WhatsApp",
                to=receiver,
            )

        before = wa.read_chat_compose(pid, receiver, take_focus=tier != 1)
        if before != "":
            if (
                before is None
                or expired is None
                or before != _compose_text(expired.message)
                or not _clear_compose(pid, receiver, before)
            ):
                return _compose_failure(receiver)

        if not _paste_text(message, ready=lambda: wa.read_chat_compose(pid, receiver) == ""):
            return _compose_failure(receiver)

        _set_active_chat(receiver, pid)
        wa.set_pending_draft(
            _PendingWhatsAppDraft(
                receiver=receiver,
                receiver_key=receiver_key,
                message=message,
                message_hash=msg_hash,
                pid=pid,
                created_at=time.monotonic(),
            )
        )

        print(f"[SendMessage] WhatsApp draft ready (tier={tier}, pid={pid}, {len(message)} chars)")
        if player:
            player.write_log(f"[msg] WhatsApp draft ready for {receiver} — awaiting voice confirmation")
            _say(
                player,
                f"You typed the WhatsApp message for {receiver} into the chat box "
                "without sending it yet. Ask the user out loud in one short sentence "
                "in their own language: 'Can I send that?' Do not mention any popup "
                "or button, and do not claim the message is sent.",
            )

        return (
            f"[AWAITING_VOICE_CONFIRMATION] WhatsApp draft for {receiver} is typed "
            f"(tier={tier}) in the chat box and NOT sent yet. Ask the user 'Can I send that?' "
            "and wait for their spoken reply before calling send_message with "
            "platform='whatsapp' and mode='confirm' (or mode='edit'/'cancel')."
        )
    finally:
        _ui_lock.release()


def _confirm_whatsapp_draft() -> str:
    """Submit the pending WhatsApp draft after the user confirms by voice."""
    if not _ui_lock.acquire(timeout=0.5):
        return outcome.ask(
            "send_message",
            "WhatsApp is still finishing the previous step - ask the user to wait a moment",
            platform="WhatsApp",
        )

    try:
        with _draft_lock:
            draft = wa.pending_draft
            if draft is None:
                return outcome.failed(
                    "send_message",
                    "there is no pending WhatsApp draft to send",
                    platform="WhatsApp",
                )
            elapsed = time.monotonic() - draft.created_at
            if elapsed < 0:
                return outcome.failed(
                    "send_message",
                    "the pending WhatsApp draft has an invalid confirmation timestamp - nothing was sent",
                    platform="WhatsApp",
                    to=draft.receiver,
                )
            if elapsed > _DRAFT_TIMEOUT_SECONDS:
                return outcome.failed(
                    "send_message",
                    "the pending WhatsApp draft confirmation expired - nothing was sent",
                    platform="WhatsApp",
                    to=draft.receiver,
                )
            if elapsed < _MIN_CONFIRM_DELAY_SECONDS:
                return outcome.ask(
                    "send_message",
                    "wait for the user to actually reply before confirming the WhatsApp draft",
                    platform="WhatsApp",
                    to=draft.receiver,
                )
        result, pid = _refocus_and_send(draft)
        if not result.startswith(f"status={outcome.FAILED} "):
            wa.set_pending_draft(None)
            _record_last_sent(draft.receiver_key, draft.message_hash)
            _set_active_chat(draft.receiver, pid)
        elif pid is None:
            _clear_active_chat()
        return result
    finally:
        _ui_lock.release()


def _edit_whatsapp_draft_locked(new_message: str, player=None) -> str:
    """Replace the pending WhatsApp draft text in place. Caller must hold _ui_lock."""
    multiline_err = _check_multiline_safe(new_message)
    if multiline_err:
        return outcome.failed("send_message", multiline_err, platform="WhatsApp")

    draft = _get_live_draft()
    if draft is None:
        return outcome.failed(
            "send_message",
            "there is no pending WhatsApp draft to edit",
            platform="WhatsApp",
        )

    _require_pyautogui()
    pid = _focus_app_pid("WhatsApp")
    if pid is None:
        _invalidate_if_pid_changed(None)
        return outcome.failed(
            "send_message",
            "could not refocus WhatsApp to edit the draft - nothing was changed",
            platform="WhatsApp",
            to=draft.receiver,
        )
    if draft.pid is not None and pid != draft.pid:
        _invalidate_if_pid_changed(pid)
        return outcome.failed(
            "send_message",
            "WhatsApp appears to have restarted since drafting - start the message again",
            platform="WhatsApp",
            to=draft.receiver,
        )

    time.sleep(0.35)
    if not _clear_compose(pid, draft.receiver, _compose_text(draft.message)):
        return _compose_failure(draft.receiver)
    if not _paste_text(new_message, ready=lambda: wa.read_chat_compose(pid, draft.receiver) == ""):
        return _compose_failure(draft.receiver)

    _set_active_chat(draft.receiver, pid)
    wa.set_pending_draft(
        _PendingWhatsAppDraft(
            receiver=draft.receiver,
            receiver_key=draft.receiver_key,
            message=new_message,
            message_hash=_message_hash(new_message),
            pid=pid,
            created_at=time.monotonic(),
        )
    )

    print(f"[SendMessage] WhatsApp draft edited (pid={pid}, {len(new_message)} chars)")
    if player:
        player.write_log(f"[msg] WhatsApp draft updated for {draft.receiver} — awaiting voice confirmation")
        _say(
            player,
            "You updated the WhatsApp draft in the chat box without sending it yet. "
            "Ask the user out loud in one short sentence in their own language: "
            "'Updated. Can I send that?' Do not mention any popup or button, and do not claim it is sent.",
        )

    return (
        f"[AWAITING_VOICE_CONFIRMATION] WhatsApp draft for {draft.receiver} has been "
        "edited in the chat box and NOT sent yet. Ask the user 'Updated. Can I send that?' "
        "and wait for their spoken reply before calling send_message with "
        "platform='whatsapp' and mode='confirm' (or mode='edit'/'cancel')."
    )


def _edit_whatsapp_draft(new_message: str, player=None) -> str:
    """Acquire _ui_lock and replace the pending WhatsApp draft text in place."""
    if not _ui_lock.acquire(timeout=0.5):
        return outcome.ask(
            "send_message",
            "WhatsApp is still finishing the previous step - ask the user to wait a moment",
            platform="WhatsApp",
        )
    try:
        return _edit_whatsapp_draft_locked(new_message, player=player)
    finally:
        _ui_lock.release()


def _cancel_whatsapp_draft() -> str:
    """Discard the pending WhatsApp draft by clearing the text box (no app close)."""
    if not _ui_lock.acquire(timeout=0.5):
        return outcome.ask(
            "send_message",
            "WhatsApp is still finishing the previous step - ask the user to wait a moment",
            platform="WhatsApp",
        )

    try:
        draft = wa.get_live_draft(include_expired=True)

        if draft is None:
            return outcome.failed(
                "send_message",
                "there is no pending WhatsApp draft to cancel",
                platform="WhatsApp",
            )

        _require_pyautogui()
        pid = _focus_app_pid("WhatsApp")
        if pid is None:
            _clear_active_chat()
            return outcome.failed(
                "send_message",
                "WhatsApp could not be refocused to clear the draft - please open the chat",
                platform="WhatsApp",
                to=draft.receiver,
            )
        if draft.pid is not None and pid != draft.pid:
            _invalidate_if_pid_changed(pid)
            return outcome.failed(
                "send_message",
                "WhatsApp restarted since drafting, so the old draft was discarded from memory",
                platform="WhatsApp",
                to=draft.receiver,
            )

        time.sleep(0.35)
        before = wa.read_chat_compose(pid, draft.receiver)
        if before != "" and (
            before is None
            or before != _compose_text(draft.message)
            or not _clear_compose(pid, draft.receiver, before)
        ):
            return _compose_failure(draft.receiver)
        wa.set_pending_draft(None)
        _set_active_chat(draft.receiver, pid)

        return outcome.done(
            "send_message",
            platform="WhatsApp",
            to=draft.receiver,
            discarded=True,
        )
    finally:
        _ui_lock.release()


def _desktop_send(app_name: str, receiver: str, message: str) -> str:
    if not _open_app(app_name):
        return outcome.failed(
            "send_message", f"{app_name} could not be opened, so nothing was "
            f"typed and no message was sent",
            platform=app_name, to=receiver,
        )

    time.sleep(1.0)
    _search_in_app(receiver)
    pyautogui.press("enter")
    time.sleep(0.8)

    _paste_text(message)
    time.sleep(0.2)
    pyautogui.press("enter")
    time.sleep(0.3)

    # UNVERIFIED, AND THAT IS THE HONEST ANSWER.
    #
    # Everything above is keystrokes with sleeps between them: press Win, type
    # the app name, Ctrl+F, type the contact, Enter, paste, Enter. Nothing
    # reads back which window received any of it. On a machine one second
    # slower than these sleeps assume, the whole sequence lands somewhere else
    # — and the old code still returned "Message sent to X via Y."
    #
    # There is no read-back to add here without a driver per application, and
    # `_send_whatsapp` shows what that costs to build. Until one exists for a
    # given app, the truthful thing is to say the keystrokes went out and the
    # result is unconfirmed, which is something the user can glance at their
    # screen and check.
    return outcome.unverified(
        "send_message",
        f"the message was typed into {app_name} blind - no confirmation is "
        f"available for this app, so it is NOT known to have been sent",
        platform=app_name, to=receiver,
    )

def _send_whatsapp(receiver: str, message: str, player=None) -> str:
    """Route WhatsApp messages through the shared voice-only draft-then-confirm flow."""
    return _draft_whatsapp(receiver, message, player=player)

def _send_telegram(receiver: str, message: str) -> str:
    return _desktop_send("Telegram", receiver, message)

def _send_signal(receiver: str, message: str) -> str:
    return _desktop_send("Signal", receiver, message)


def _send_discord(receiver: str, message: str) -> str:
    return _desktop_send("Discord", receiver, message)


def _send_instagram(receiver: str, message: str) -> str:
    _require_pyautogui()

    if not _open_browser_url("https://www.instagram.com/direct/new/"):
        return outcome.failed(
            "send_message", "Instagram could not be opened in the browser, so "
            "nothing was sent", platform="Instagram", to=receiver)

    _paste_text(receiver)
    time.sleep(1.5)

    pyautogui.press("down")
    time.sleep(0.3)
    pyautogui.press("enter")   
    time.sleep(0.4)

    for _ in range(4):
        pyautogui.press("tab")
        time.sleep(0.15)
    pyautogui.press("enter")
    time.sleep(2.0)

    _paste_text(message)
    time.sleep(0.2)
    pyautogui.press("enter")
    time.sleep(0.3)

    return outcome.unverified(
        "send_message",
        "the message was typed into Instagram in the browser blind - the page "
        "was never read back, so it is NOT known to have been sent",
        platform="Instagram", to=receiver)


def _send_messenger(receiver: str, message: str) -> str:
    _require_pyautogui()

    if not _open_browser_url("https://www.messenger.com/"):
        return outcome.failed(
            "send_message", "Messenger could not be opened in the browser, so "
            "nothing was sent", platform="Messenger", to=receiver)


    _search_in_app(receiver)
    time.sleep(0.5)
    pyautogui.press("down")
    time.sleep(0.3)
    pyautogui.press("enter")
    time.sleep(1.0)

    _paste_text(message)
    time.sleep(0.2)
    pyautogui.press("enter")
    time.sleep(0.3)

    return outcome.unverified(
        "send_message",
        "the message was typed into Messenger in the browser blind - the page "
        "was never read back, so it is NOT known to have been sent",
        platform="Messenger", to=receiver)

_WHATSAPP_KEYWORDS = {"whatsapp", "wp", "wapp"}

_PLATFORM_MAP = [
    (_WHATSAPP_KEYWORDS,                      _send_whatsapp),
    ({"telegram", "tg"},                      _send_telegram),
    ({"instagram", "ig", "insta"},            _send_instagram),
    ({"signal"},                               _send_signal),
    ({"discord"},                              _send_discord),
    ({"messenger", "facebook", "fb"},         _send_messenger),
]


def _is_whatsapp_platform(platform_str: str) -> bool:
    key = platform_str.lower().strip()
    return any(k in key for k in _WHATSAPP_KEYWORDS)


def _resolve_platform(platform_str: str):
    key = platform_str.lower().strip()
    for keywords, handler in _PLATFORM_MAP:
        if any(k in key for k in keywords):
            return handler
    return lambda r, m: _desktop_send(platform_str.strip().title(), r, m)


def send_message(
    parameters: dict,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    params       = parameters or {}
    receiver     = params.get("receiver", "").strip()
    message_text = params.get("message_text", "").strip()
    platform     = params.get("platform", "whatsapp").strip()
    mode         = str(params.get("mode", "send")).strip().lower() or "send"

    if mode not in ("send", "confirm", "edit", "cancel", "status"):
        return outcome.failed(
            "send_message",
            "invalid mode; use 'send', 'confirm', 'edit', 'cancel', or 'status'",
            platform=platform,
        )

    if mode == "status":
        if not _is_whatsapp_platform(platform):
            return outcome.failed(
                "send_message",
                "draft status is only supported for WhatsApp",
                platform=platform,
            )
        return _whatsapp_status()

    if mode == "edit":
        if not _is_whatsapp_platform(platform):
            return outcome.failed(
                "send_message",
                "editing a pending draft is only supported for WhatsApp",
                platform=platform,
            )
        if not message_text:
            return outcome.failed(
                "send_message",
                "no new message text was given to edit the draft",
                platform=platform,
            )
        if not _PYAUTOGUI:
            return outcome.failed(
                "send_message",
                "PyAutoGUI is not installed, so the desktop cannot be driven - "
                "run: pip install pyautogui",
                platform=platform,
            )
        if _get_live_draft() is None and receiver:
            # Draft expired/absent, but receiver given: start a fresh draft (reuses chat if open).
            return _draft_whatsapp(receiver, message_text, player=player)
        return _edit_whatsapp_draft(message_text, player=player)

    if mode == "cancel":
        if not _is_whatsapp_platform(platform):
            return outcome.failed(
                "send_message",
                "cancelling a pending draft is only supported for WhatsApp",
                platform=platform,
            )
        if not _PYAUTOGUI:
            return outcome.failed(
                "send_message",
                "PyAutoGUI is not installed, so the desktop cannot be driven - "
                "run: pip install pyautogui",
                platform=platform,
            )
        result = _cancel_whatsapp_draft()
        if player and result.startswith(f"status={outcome.DONE} "):
            player.write_log("[msg] WhatsApp draft discarded and cleared")
        return result

    if mode == "confirm":
        if not _is_whatsapp_platform(platform):
            return outcome.failed(
                "send_message",
                "confirming a pending draft is only supported for WhatsApp",
                platform=platform,
            )
        if not _PYAUTOGUI:
            return outcome.failed(
                "send_message",
                "PyAutoGUI is not installed, so the desktop cannot be driven - "
                "run: pip install pyautogui",
                platform=platform,
            )
        return _confirm_whatsapp_draft()

    if not receiver and _is_whatsapp_platform(platform):
        active = _get_live_active_chat()
        if active is not None:
            receiver = active.receiver_display

    if not receiver:
        return outcome.failed("send_message", "no recipient was given")
    if not message_text:
        return outcome.failed("send_message", "no message text was given",
                              to=receiver)
    if not _PYAUTOGUI:
        return outcome.failed(
            "send_message",
            "PyAutoGUI is not installed, so the desktop cannot be driven - "
            "run: pip install pyautogui",
            to=receiver, platform=platform,
        )

    if _is_whatsapp_platform(platform):
        existing = _get_live_draft()
        if existing is not None:
            if existing.receiver.strip().casefold() == receiver.strip().casefold():
                return _edit_whatsapp_draft(message_text, player=player)
            return outcome.ask(
                "send_message",
                f"there is already an unsent WhatsApp draft for {existing.receiver} waiting "
                "for voice confirmation - ask the user if they want to send or discard it first",
                platform="WhatsApp",
                to=receiver,
            )

    print(f"[SendMessage] {platform} -> {receiver} ({len(message_text)} chars)")
    if player:
        player.write_log(f"[msg] {platform} → {receiver}")   # the message itself IS the news

    threading.Thread(
        target=_send_and_report,
        args=(player, platform, receiver, message_text),
        daemon=True, name="send-message",
    ).start()

    # Sending opens an application, searches for a person and types — several
    # seconds during which the old code held the whole conversation still. The
    # answer goes out now and the result follows, which is the shape
    # whatsapp_call.py settled on for the same reason.
    return outcome.started("send_message", platform=platform, to=receiver)


def _send_and_report(player, platform: str, receiver: str,
                     message_text: str) -> None:
    """Do the sending, then say what actually happened — including when it did
    not happen, and including when nobody can tell.

    Every path here reports. A tool that says `started` and then goes quiet on
    failure has only moved the false success one step later, which is the whole
    thing this rewrite exists to stop.
    """
    try:
        if _is_whatsapp_platform(platform):
            result = _send_whatsapp(receiver, message_text, player=player)
        else:
            result = _resolve_platform(platform)(receiver, message_text)
    except Exception as exc:
        print(f"[SendMessage] {type(exc).__name__}: {exc}")
        result = outcome.failed("send_message", f"it failed: {exc}",
                                to=receiver, platform=platform)

    if result.startswith("[AWAITING_VOICE_CONFIRMATION]"):
        # The draft is typed and the spoken question ("Can I send that?") has
        # already been queued; nothing has been sent yet.
        print(f"[SendMessage] awaiting voice confirmation for {receiver}")
        return

    # A prefix test on a fixed vocabulary, not a search for the word "sent".
    # The old check was `"sent" in text and "not sent" not in text`, which is
    # one careless rewording away from putting a tick next to a message that
    # never went.
    verified = result.startswith(f"status={outcome.DONE} ")

    # The full status line goes to the TERMINAL, where a developer reads it.
    # The activity log beside the assistant's own sentences is for the
    # conversation and for things that went wrong — a line reading
    # `status=done action=send_message verified=true` there is machinery
    # showing through, and it was reported as exactly that.
    print(f"[SendMessage] {'✅' if verified else '⚠️'} {result[:160]}")
    if player and outcome.is_problem(result):
        player.write_log(f"[msg] could not confirm the message to {receiver} — "
                         f"see the terminal")

    if verified:
        # It went, and the user asked for it to go. Announcing a success they
        # already expect is noise — the log and the panel carry the record.
        return

    if player and hasattr(player, "request_say"):
        try:
            player.request_say(
                "Tell the user, in one or two short sentences in their own "
                "language, exactly what this says happened — and if it says "
                "the message was not sent or not confirmed, say that plainly "
                "rather than claiming it was sent: " + result
            )
        except Exception:
            pass


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "send_message",
    "description": (
        "Sends a text message via WhatsApp, Telegram, or another messaging "
        "platform. Write 'message_text' in the USER'S OWN LANGUAGE, exactly "
        "what they asked to be said. "
        "For WhatsApp (when no verified driver is installed), this uses a "
        "voice-only draft-then-confirm flow with NO popup window: "
        "1) First call with mode='send' (default), receiver, and message_text. "
        "It types the message into the WhatsApp chat box WITHOUT pressing Enter "
        "and asks the user 'Can I send that?'. "
        "2) ONLY after the user explicitly replies yes (e.g., 'yeah send that'), "
        "call send_message(platform='whatsapp', mode='confirm') to press Enter. "
        "3) If the user wants to edit/change the draft text, call "
        "send_message(platform='whatsapp', mode='edit', message_text=<new text>) "
        "to replace the text in the chat box without sending, then ask 'Can I send that?'. "
        "4) If the user says no/cancel/discard, call send_message(platform='whatsapp', "
        "mode='cancel') to clear the text box in place — NEVER close WhatsApp to discard a draft. "
        "5) Call send_message(platform='whatsapp', mode='status') to check the current draft "
        "or active chat without touching WhatsApp. "
        "For follow-up messages to the already-open contact, WhatsApp reuses the open window "
        "and chat automatically (no reopen, no re-search), and 'receiver' can be omitted. "
        "NEVER guess a contact name when speech is garbled, cut off, or unclear — ask the "
        "user who to message first. "
        "Never call mode='confirm' in the same turn as mode='send' or mode='edit'. "
        "On status=done with verified=true, tell the user plainly that the message "
        "was sent — do NOT ask them to check. On status=failed, tell them plainly it "
        "was NOT sent and why. On status=unverified, say honestly that it could not "
        "be verified. On status=started say only that you are preparing/sending it, "
        "never that it is sent."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "receiver": {
                "type": "STRING",
                "description": (
                    "Recipient contact name (required for first mode='send'; optional "
                    "for follow-ups while the same WhatsApp chat is still active)."
                )
            },
            "message_text": {
                "type": "STRING",
                "description": "The message text (required for mode='send' and mode='edit')"
            },
            "platform": {
                "type": "STRING",
                "description": "Platform: WhatsApp, Telegram, etc."
            },
            "mode": {
                "type": "STRING",
                "description": (
                    "WhatsApp confirmation mode: 'send' (default, reuses open chat if active, "
                    "types draft and asks 'Can I send that?'), 'edit' (replaces pending draft "
                    "text in place without sending), 'confirm' (sends pending draft after user "
                    "says yes), 'cancel' (clears pending draft text box in place without closing "
                    "WhatsApp), or 'status' (read-only check of pending draft / active chat)."
                )
            }
        },
        "required": [
            "platform"
        ]
    },
    "handler": send_message,
}
