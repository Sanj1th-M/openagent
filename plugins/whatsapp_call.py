"""WhatsApp Desktop voice and video call plugin with smart 2-path calling.

Path A (chat_header):
    Used ONLY when the requested contact's chat is ALREADY open on screen and
    its chat-header 'Voice call' / 'Video call' button is enabled.
Path B (calls_tab):
    Used whenever WhatsApp was closed/tray-hidden, sitting on the Chats list,
    or showing a different chat. Uses the dedicated left-sidebar 'Calls' tab,
    searches the contact in the active Calls search box (never Chats search),
    resolves an unambiguous row under Contacts, and clicks its inline
    'Voice call' / 'Video call' button.

Zero recipient guessing: if `contact` is missing or unclear, asks the user
to clarify instead of silently falling back to an active chat.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Literal

from core import confirm, outcome, runtime_log
from plugins import _whatsapp_core as wa

_log = runtime_log.get_logger("whatsapp")

CallType = Literal["voice", "video"]
CallSource = Literal["chat_header", "calls_tab"]

_CALL_TIMEOUT_SECONDS = 60.0
_DUPLICATE_CALL_WINDOW_SECONDS = 30.0
_CALLS_SEARCH_POLL_SECONDS = 2.5


@dataclass
class _PendingCall:
    contact: str
    resolved_name: str
    receiver_key: str
    call_type: CallType
    source: CallSource
    pid: int
    created_at: float


@dataclass
class _LastCallRecord:
    receiver_key: str
    call_type: CallType
    called_at: float


_pending_call: _PendingCall | None = None
_last_call: _LastCallRecord | None = None
_call_lock = threading.Lock()


def _get_live_pending_call() -> _PendingCall | None:
    global _pending_call
    with _call_lock:
        if _pending_call is None:
            return None
        if time.monotonic() - _pending_call.created_at > _CALL_TIMEOUT_SECONDS:
            _pending_call = None
            return None
        return _pending_call


def _is_recent_duplicate_call(receiver_key: str, call_type: CallType) -> bool:
    global _last_call
    with _call_lock:
        if _last_call is None:
            return False
        if time.monotonic() - _last_call.called_at > _DUPLICATE_CALL_WINDOW_SECONDS:
            _last_call = None
            return False
        return _last_call.receiver_key == receiver_key and _last_call.call_type == call_type


def _record_last_call(receiver_key: str, call_type: CallType) -> None:
    global _last_call
    with _call_lock:
        _last_call = _LastCallRecord(
            receiver_key=receiver_key,
            call_type=call_type,
            called_at=time.monotonic(),
        )


def _normalize_call_type(raw: Any) -> CallType | None:
    val = str(raw or "voice").strip().lower() or "voice"
    if val in ("voice", "audio", "phone"):
        return "voice"
    if val in ("video", "cam", "camera"):
        return "video"
    return None


def _call_status() -> str:
    now = time.monotonic()
    pending = _get_live_pending_call()
    chat = wa.get_live_active_chat()
    parts: list[str] = []
    if pending is not None:
        left = max(0, int(_CALL_TIMEOUT_SECONDS - (now - pending.created_at)))
        parts.append(
            f"pending {pending.call_type} call to {pending.resolved_name} "
            f"(via {pending.source}, {left}s left)"
        )
    if chat is not None:
        left = max(0, int(wa.ACTIVE_CHAT_TTL_SECONDS - (now - chat.updated_at)))
        parts.append(f"active chat: {chat.receiver_display} ({left}s left)")
    if not parts:
        return outcome.done(
            "whatsapp_call",
            platform="WhatsApp",
            state="no pending call and no active chat tracked",
        )
    return outcome.done("whatsapp_call", platform="WhatsApp", state="; ".join(parts))


def _poll_calls_matches(pid: int, contact: str) -> list[wa.CallsContactRow]:
    deadline = time.monotonic() + _CALLS_SEARCH_POLL_SECONDS
    while True:
        matches = wa.find_calls_contact_matches(pid, contact)
        if matches:
            return matches
        if time.monotonic() >= deadline:
            return []
        time.sleep(0.25)


def _prepare_call(contact: str, call_type: CallType, player: Any = None) -> str:
    """Resolve call path (Path A chat header or Path B Calls tab) and request HUD approval."""
    global _pending_call

    if not wa.is_uia_available():
        return outcome.failed(
            "whatsapp_call",
            "WhatsApp calling requires Windows UI Automation (pywinauto/pywin32), "
            "which is not available in this environment",
            platform="WhatsApp",
            to=contact,
        )

    if not wa.ui_lock.acquire(timeout=0.5):
        return outcome.ask(
            "whatsapp_call",
            "WhatsApp is still finishing the previous step - ask the user to wait a moment",
            platform="WhatsApp",
            to=contact,
        )

    try:
        receiver_key = wa.fold_receiver(contact)

        # Cross-tool safety: never silently abandon another contact's unsent draft.
        draft = wa.get_live_draft()
        if draft is not None and draft.receiver_key != receiver_key:
            return outcome.ask(
                "whatsapp_call",
                f"there is an unsent WhatsApp draft for {draft.receiver} - ask the user "
                "if they want to send or discard it before calling someone else",
                platform="WhatsApp",
                to=contact,
            )

        existing = _get_live_pending_call()
        if existing is not None and existing.receiver_key != receiver_key:
            return outcome.ask(
                "whatsapp_call",
                f"there is already a pending {existing.call_type} call for "
                f"{existing.resolved_name} - ask the user whether to confirm or cancel it first",
                platform="WhatsApp",
                to=contact,
            )

        pid = wa.focus_whatsapp_strict()
        if pid is not None:
            wa.invalidate_if_pid_changed(pid)
        else:
            wa.invalidate_if_pid_changed(None)
            pid = wa.launch_and_focus_whatsapp()
            if pid is None:
                return outcome.failed(
                    "whatsapp_call",
                    "WhatsApp could not be brought to the foreground",
                    platform="WhatsApp",
                    to=contact,
                )

        if wa.is_call_active(pid):
            return outcome.failed(
                "whatsapp_call",
                "a WhatsApp call is already active - end it before starting another",
                platform="WhatsApp",
                to=contact,
            )

        source: CallSource
        resolved_name = contact

        # Simplified direct routing (no unnecessary chat opening):
        # 1. If the contact's row with Voice/Video buttons is ALREADY visible in Calls,
        #    reuse it directly without re-searching or opening any chat.
        # 2. Else if the contact's chat is already open and has an enabled header button,
        #    use the chat header button directly.
        # 3. Else open the Calls tab, search the contact, and click its inline button.
        visible_calls_matches = wa.find_calls_contact_matches(pid, contact)
        existing_chosen, existing_cands = wa.resolve_calls_contact_row(
            visible_calls_matches, contact
        )
        if existing_chosen is not None:
            has_btn = existing_chosen.has_video if call_type == "video" else existing_chosen.has_voice
            if not has_btn:
                return outcome.failed(
                    "whatsapp_call",
                    f"'{existing_chosen.name}' does not have an enabled {call_type} call button in Calls",
                    platform="WhatsApp",
                    to=existing_chosen.name,
                )
            source = "calls_tab"
            resolved_name = existing_chosen.name
        elif existing_cands:
            names = ", ".join(existing_cands)
            return outcome.ask(
                "whatsapp_call",
                f"found multiple matching contacts in WhatsApp Calls: {names} - "
                "ask the user which exact contact to call instead of guessing",
                platform="WhatsApp",
                to=contact,
            )
        else:
            open_name = wa.get_open_chat_name(pid)
            if open_name and wa.fold_receiver(open_name) == receiver_key:
                found, _btn_err = wa.find_header_button_info(pid, call_type)
                if found:
                    source = "chat_header"
                    resolved_name = open_name
                else:
                    source = "calls_tab"
            else:
                source = "calls_tab"

            if source == "calls_tab":
                searched, search_err = wa.search_calls_contact(pid, contact)
                if not searched:
                    return outcome.failed(
                        "whatsapp_call",
                        search_err or "could not search inside the WhatsApp Calls tab",
                        platform="WhatsApp",
                        to=contact,
                    )
                matches = _poll_calls_matches(pid, contact)
                chosen, candidates = wa.resolve_calls_contact_row(matches, contact)
                if chosen is None:
                    if candidates:
                        names = ", ".join(candidates)
                        return outcome.ask(
                            "whatsapp_call",
                            f"found multiple matching contacts in WhatsApp Calls: {names} - "
                            "ask the user which exact contact to call instead of guessing",
                            platform="WhatsApp",
                            to=contact,
                        )
                    return outcome.failed(
                        "whatsapp_call",
                        f"could not find '{contact}' under Contacts in WhatsApp Calls",
                        platform="WhatsApp",
                        to=contact,
                    )
                has_btn = chosen.has_video if call_type == "video" else chosen.has_voice
                if not has_btn:
                    return outcome.failed(
                        "whatsapp_call",
                        f"'{chosen.name}' does not have an enabled {call_type} call button in Calls",
                        platform="WhatsApp",
                        to=chosen.name,
                    )
                resolved_name = chosen.name

        resolved_key = wa.fold_receiver(resolved_name)
        if _is_recent_duplicate_call(resolved_key, call_type):
            return outcome.ask(
                "whatsapp_call",
                f"I just started a {call_type} call to {resolved_name} a moment ago - "
                "ask the user to wait a few seconds before dialing again",
                platform="WhatsApp",
                to=resolved_name,
            )

        switching_type = (
            existing is not None
            and existing.receiver_key == resolved_key
            and existing.call_type != call_type
        )
        pending = _PendingCall(
            contact=contact,
            resolved_name=resolved_name,
            receiver_key=resolved_key,
            call_type=call_type,
            source=source,
            pid=pid,
            created_at=time.monotonic(),
        )
        with _call_lock:
            _pending_call = pending

        label = "video call" if call_type == "video" else "voice call"
        approval = confirm.request(
            "whatsapp-call",
            f"WhatsApp {label} with {resolved_name}",
            f"Start this WhatsApp {label} with {resolved_name}?",
            lambda: _confirm_call(pending, player=player),
            on_cancel=lambda: _clear_pending_call(pending),
        )
        if not approval.startswith("[CONFIRMATION_PENDING]"):
            _clear_pending_call(pending)
            return outcome.failed("whatsapp_call", approval, platform="WhatsApp", to=resolved_name)

        question = f"Switched to a {label} with {resolved_name}. " if switching_type else ""
        wa.say(
            player,
            f"{question}Tell the user in one short sentence in their own language to approve "
            f"the WhatsApp {label} with {resolved_name} on the HUD.",
        )
        return (
            f"[AWAITING_CALL_CONFIRMATION] {question}Ready for HUD approval for "
            f"WhatsApp {label} with {resolved_name} (source={source})."
        )
    finally:
        wa.ui_lock.release()


def _clear_pending_call(expected: _PendingCall) -> None:
    global _pending_call
    with _call_lock:
        if _pending_call is expected:
            _pending_call = None


def _confirm_call(pending: _PendingCall, player: Any = None) -> str:
    """Dial only the specific pending call approved through the HUD."""
    global _pending_call

    if not wa.is_uia_available():
        return outcome.failed(
            "whatsapp_call",
            "WhatsApp calling requires Windows UI Automation (pywinauto/pywin32)",
            platform="WhatsApp",
        )

    if not wa.ui_lock.acquire(timeout=0.5):
        return outcome.ask(
            "whatsapp_call",
            "WhatsApp is still finishing the previous step - ask the user to wait a moment",
            platform="WhatsApp",
        )

    try:
        with _call_lock:
            if _pending_call is not pending:
                return outcome.failed(
                    "whatsapp_call",
                    "there is no pending WhatsApp call to confirm",
                    platform="WhatsApp",
                )
            elapsed = time.monotonic() - pending.created_at
            if elapsed > _CALL_TIMEOUT_SECONDS:
                _pending_call = None
                return outcome.failed(
                    "whatsapp_call",
                    "the pending WhatsApp call confirmation expired - nothing was dialed",
                    platform="WhatsApp",
                    to=pending.resolved_name,
                )
            # Atomically clear before clicking so duplicate confirms cannot double-dial.
            _pending_call = None

        pid = wa.focus_whatsapp_strict()
        if pid is None:
            wa.clear_active_chat()
            return outcome.failed(
                "whatsapp_call",
                "could not refocus WhatsApp to place the call - nothing was dialed",
                platform="WhatsApp",
                to=pending.resolved_name,
            )
        if pid != pending.pid:
            wa.invalidate_if_pid_changed(pid)
            return outcome.failed(
                "whatsapp_call",
                "WhatsApp restarted since preparing the call - nothing was dialed",
                platform="WhatsApp",
                to=pending.resolved_name,
            )

        if wa.is_call_active(pid):
            return outcome.failed(
                "whatsapp_call",
                "a WhatsApp call is already active - did not dial again",
                platform="WhatsApp",
                to=pending.resolved_name,
            )

        if pending.source == "chat_header":
            current_name = wa.get_open_chat_name(pid)
            if (
                wa.fold_receiver(current_name) != pending.receiver_key
                or current_name.casefold() != pending.resolved_name.casefold()
            ):
                return outcome.failed(
                    "whatsapp_call",
                    "the WhatsApp chat changed or could not be verified - nothing was dialed",
                    platform="WhatsApp",
                    to=pending.resolved_name,
                )
            clicked, click_err = wa.click_header_button(
                pid, pending.call_type, expected_chat=pending.resolved_name
            )
        else:
            clicked, click_err = wa.click_calls_contact_button(
                pid, pending.resolved_name, pending.call_type
            )

        if not clicked:
            return outcome.failed(
                "whatsapp_call",
                click_err or f"could not click the {pending.call_type} call button",
                platform="WhatsApp",
                to=pending.resolved_name,
            )

        _record_last_call(pending.receiver_key, pending.call_type)
        if pending.source == "chat_header":
            wa.set_active_chat(pending.resolved_name, pid)

        label = "video call" if pending.call_type == "video" else "voice call"
        if wa.wait_for_call_ui(pid, timeout=1.5):
            _log.info(
                f"Call confirm verified (type={pending.call_type}, source={pending.source})"
            )
            wa.write_log(player, f"[call] WhatsApp {label} started for {pending.resolved_name}")
            return outcome.done(
                "whatsapp_call",
                platform="WhatsApp",
                to=pending.resolved_name,
                call_type=pending.call_type,
                source=pending.source,
                verified=True,
            )

        _log.info(f"Call confirm unverified (type={pending.call_type}, source={pending.source})")
        return outcome.unverified(
            "whatsapp_call",
            f"clicked the {label} button for {pending.resolved_name}, but could not confirm "
            "the call screen appeared",
            platform="WhatsApp",
            to=pending.resolved_name,
            call_type=pending.call_type,
            source=pending.source,
        )
    finally:
        wa.ui_lock.release()


def _cancel_call(player: Any = None) -> str:
    global _pending_call
    with _call_lock:
        pending = _pending_call
        _pending_call = None
    if pending is None:
        return outcome.failed(
            "whatsapp_call",
            "there is no pending WhatsApp call to cancel",
            platform="WhatsApp",
        )
    wa.write_log(
        player,
        f"[call] WhatsApp {pending.call_type} call cancelled for {pending.resolved_name}",
    )
    return outcome.done(
        "whatsapp_call",
        platform="WhatsApp",
        to=pending.resolved_name,
        call_type=pending.call_type,
        cancelled=True,
    )


def _normalize_mode(raw: Any) -> str:
    val = str(raw or "call").strip().lower() or "call"
    aliases = {
        "hangup": "end",
        "hang_up": "end",
        "cut": "end",
        "end_call": "end",
        "disconnect": "end",
        "screen_share": "share_screen",
        "share": "share_screen",
        "stop_share": "share_screen",
        "stop_sharing": "share_screen",
        "unmute_mic": "unmute",
        "mute_mic": "mute",
    }
    return aliases.get(val, val)


def _active_call_action(action: wa.CallControlAction, player: Any = None) -> str:
    """Run end / mute / unmute / share_screen on the currently active WhatsApp call."""
    global _pending_call

    if not wa.is_uia_available():
        return outcome.failed(
            "whatsapp_call",
            "controlling an active WhatsApp call requires Windows UI Automation (pywinauto/pywin32)",
            platform="WhatsApp",
            action=action,
        )

    if not wa.ui_lock.acquire(timeout=0.5):
        return outcome.ask(
            "whatsapp_call",
            "WhatsApp is still finishing the previous step - ask the user to wait a moment",
            platform="WhatsApp",
            action=action,
        )

    try:
        # Focus the call popup directly inside control_active_call() rather than
        # pulling the main chat window over it first.
        from core import appidentity

        matches = [m for m in appidentity.running("WhatsApp") if wa.is_whatsapp_match(m)]
        if matches:
            pid = int(matches[0].pid)
        else:
            fallback_pid = wa.focus_whatsapp_strict()
            if fallback_pid is None:
                return outcome.failed(
                    "whatsapp_call",
                    "WhatsApp is not running, so there is no active call to control",
                    platform="WhatsApp",
                    action=action,
                )
            pid = fallback_pid

        t0 = time.monotonic()
        ok, verified, detail = wa.control_active_call(pid, action)
        ms = int((time.monotonic() - t0) * 1000)
        _log.info(
            f"Call action finished (action={action}, ok={ok}, verified={verified}, ms={ms})"
        )
        if not ok:
            return outcome.failed(
                "whatsapp_call",
                detail,
                platform="WhatsApp",
                action=action,
            )

        if action == "end":
            with _call_lock:
                _pending_call = None

        wa.write_log(player, f"[call] WhatsApp call {action}: {detail}")
        if verified:
            return outcome.done(
                "whatsapp_call",
                platform="WhatsApp",
                action=action,
                detail=detail,
                verified=True,
            )
        return outcome.unverified(
            "whatsapp_call",
            detail,
            platform="WhatsApp",
            action=action,
        )
    finally:
        wa.ui_lock.release()


def _prepare_and_report(player: Any, contact: str, call_type: CallType) -> None:
    try:
        res = _prepare_call(contact, call_type, player=player)
    except Exception as exc:
        res = outcome.failed(
            "whatsapp_call",
            f"call preparation failed ({type(exc).__name__})",
            platform="WhatsApp",
            to=contact,
        )
    if res.startswith("[AWAITING_CALL_CONFIRMATION]"):
        return
    print(f"[WhatsAppCall] {res[:160]}")
    if outcome.is_problem(res):
        wa.say(
            player,
            "Tell the user briefly in their own language what happened with the WhatsApp call "
            f"(if multiple contacts matched, ask which one they meant; never guess): {res}",
        )


def run(parameters: dict, player=None, session_memory=None) -> str:
    try:
        params = parameters or {}
        mode = _normalize_mode(params.get("mode", "call"))
        valid_modes = (
            "call",
            "confirm",
            "cancel",
            "status",
            "end",
            "mute",
            "unmute",
            "share_screen",
        )
        if mode not in valid_modes:
            return outcome.failed(
                "whatsapp_call",
                "invalid mode; use 'call', 'confirm', 'cancel', 'end', 'mute', "
                "'unmute', 'share_screen', or 'status'",
                platform="WhatsApp",
            )

        if mode == "status":
            return _call_status()
        if mode == "cancel":
            return _cancel_call(player=player)
        if mode == "confirm":
            if _get_live_pending_call() is None:
                return outcome.failed(
                    "whatsapp_call",
                    "there is no pending WhatsApp call to confirm",
                    platform="WhatsApp",
                )
            return outcome.ask(
                "whatsapp_call",
                "approve the pending call on the HUD to dial",
                platform="WhatsApp",
            )
        if mode == "end":
            return _active_call_action("end", player=player)
        if mode == "mute":
            return _active_call_action("mute", player=player)
        if mode == "unmute":
            return _active_call_action("unmute", player=player)
        if mode == "share_screen":
            return _active_call_action("share_screen", player=player)

        call_type = _normalize_call_type(params.get("call_type", "voice"))
        if call_type is None:
            return outcome.failed(
                "whatsapp_call",
                "invalid call_type; use 'voice' or 'video'",
                platform="WhatsApp",
            )

        # NEVER silently guess a contact from active_chat! If unclear or missing, ask.
        contact = str(params.get("contact", "") or "").strip()
        if not contact:
            return outcome.ask(
                "whatsapp_call",
                "I didn't catch who you want to call - ask the user for the exact contact "
                "name instead of guessing or reusing a previous chat",
                platform="WhatsApp",
            )

        if not wa.is_uia_available():
            return outcome.failed(
                "whatsapp_call",
                "WhatsApp calling requires Windows UI Automation (pywinauto/pywin32), "
                "which is not available in this environment",
                platform="WhatsApp",
                to=contact,
            )

        # Fast-reject cross-tool draft conflict before spawning a background thread.
        draft = wa.get_live_draft()
        if draft is not None and draft.receiver_key != wa.fold_receiver(contact):
            return outcome.ask(
                "whatsapp_call",
                f"there is an unsent WhatsApp draft for {draft.receiver} - ask the user "
                "if they want to send or discard it before calling someone else",
                platform="WhatsApp",
                to=contact,
            )

        threading.Thread(
            target=_prepare_and_report,
            args=(player, contact, call_type),
            daemon=True,
            name="whatsapp-call",
        ).start()
        return outcome.started(
            "whatsapp_call",
            platform="WhatsApp",
            to=contact,
            call_type=call_type,
        )
    except Exception as exc:
        return outcome.failed(
            "whatsapp_call",
            f"unexpected error ({type(exc).__name__})",
            platform="WhatsApp",
        )


PLUGIN = {
    "name": "whatsapp_call",
    "description": (
        "Starts and controls WhatsApp Desktop voice and video calls using a safe "
        "HUD confirmation flow: "
        "- Starting a call: checks visible Calls tab first (clicks inline Voice/Video "
        "button directly without opening chat), else chat header if that exact chat is "
        "open, else opens Calls tab and searches the contact. "
        "CRITICAL — NEVER GUESS: Only call mode='call' when the user clearly named who "
        "to call. If speech is garbled, cut off, or ambiguous (e.g. 'call me there'), "
        "do NOT call this tool and do NOT reuse a previous chat — ask who to call first. "
        "1) First call with mode='call' (default), explicit contact, and call_type "
        "('voice' or 'video'). Wait for confirmation prompt. "
        "2) The user must approve the specific call on the HUD. "
        "3) To abort a pending unplaced call, use mode='cancel' (never close WhatsApp). "
        "4) Active call controls (no contact needed): "
        "   - mode='end' (cut / hang up / disconnect the active call) "
        "   - mode='mute' / mode='unmute' (microphone toggle, idempotent when labeled) "
        "   - mode='share_screen' (click Share screen / stop sharing in the active call) "
        "5) Call mode='status' to inspect pending call / active chat state. "
        "Report status=done with verified=true plainly; on status=failed say why; on "
        "status=unverified be honest that the control was clicked without confirmation."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "contact": {
                "type": "STRING",
                "description": (
                    "Explicit contact name to call (REQUIRED for mode='call'; never guess "
                    "or default to an earlier chat; omit for end/mute/unmute/share_screen)."
                ),
            },
            "call_type": {
                "type": "STRING",
                "description": "'voice' (default) or 'video'.",
            },
            "mode": {
                "type": "STRING",
                "description": (
                    "'call' (default), 'cancel', 'end' (cut/hang up active call), "
                    "'mute', 'unmute', 'share_screen', or 'status'."
                ),
            },
        },
        "required": [],
    },
}
