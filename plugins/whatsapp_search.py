"""WhatsApp Desktop search plugin: global contact search and in-chat message search.

Reuses shared locking, active-chat tracking, strict window identity, WebView2
foreground verification, and live-probed Windows UIA helpers from
plugins/_whatsapp_core.py.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Literal

from core import outcome
from plugins import _whatsapp_core as wa

_MAX_QUERY_LEN = 200
SearchScope = Literal["contact", "chat"]
SearchMode = Literal["search", "next", "prev", "close"]


def _validate_query(query: str) -> str | None:
    if not query:
        return "no search query was given"
    if len(query) > _MAX_QUERY_LEN:
        return f"search query is too long (max {_MAX_QUERY_LEN} characters)"
    return wa.check_multiline_safe(query, label="search queries")


def _search_contact(query: str, open_chat: bool, player: Any = None) -> str:
    if not wa.ui_lock.acquire(timeout=0.5):
        return outcome.ask(
            "whatsapp_search",
            "WhatsApp is still finishing the previous step - ask the user to wait a moment",
            platform="WhatsApp",
        )
    try:
        if open_chat:
            draft = wa.get_live_draft()
            if draft is not None and draft.receiver_key != wa.fold_receiver(query):
                return outcome.ask(
                    "whatsapp_search",
                    f"there is an unsent WhatsApp draft for {draft.receiver} - ask the user "
                    "if they want to send or discard it before opening another chat",
                    platform="WhatsApp",
                )

        pid = wa.focus_whatsapp_strict()
        if pid is not None:
            wa.invalidate_if_pid_changed(pid)
        else:
            wa.invalidate_if_pid_changed(None)
            pid = wa.launch_and_focus_whatsapp()
            if pid is None:
                return outcome.failed(
                    "whatsapp_search",
                    "WhatsApp could not be brought to the foreground",
                    platform="WhatsApp",
                )

        time.sleep(0.35)
        if not wa.is_whatsapp_foreground(pid):
            return wa.focus_lost_failure("searching WhatsApp")

        wa.search_global(query)
        if open_chat:
            if not wa.is_whatsapp_foreground(pid):
                return wa.focus_lost_failure("opening the searched chat")
            wa.pyautogui.press("enter")
            time.sleep(0.8)
            wa.set_active_chat(query, pid)
            print(f"[WhatsAppSearch] contact search+open (pid={pid}, {len(query)} chars)")
            wa.write_log(player, f"[search] Opened WhatsApp chat matching query ({len(query)} chars)")
            return outcome.done(
                "whatsapp_search",
                platform="WhatsApp",
                scope="contact",
                opened=True,
                verified=False,
            )

        print(f"[WhatsAppSearch] contact search results shown (pid={pid}, {len(query)} chars)")
        wa.write_log(player, f"[search] Showing WhatsApp search results ({len(query)} chars)")
        return outcome.done(
            "whatsapp_search",
            platform="WhatsApp",
            scope="contact",
            opened=False,
            verified=True,
        )
    finally:
        wa.ui_lock.release()


def _search_in_chat(query: str, contact: str, player: Any = None) -> str:
    if not wa.is_uia_available():
        return outcome.failed(
            "whatsapp_search",
            "in-chat WhatsApp search requires Windows UI Automation (pywinauto/pywin32), "
            "which is not available in this environment",
            platform="WhatsApp",
        )

    if not wa.ui_lock.acquire(timeout=0.5):
        return outcome.ask(
            "whatsapp_search",
            "WhatsApp is still finishing the previous step - ask the user to wait a moment",
            platform="WhatsApp",
        )
    try:
        target = contact
        if not target:
            pid_now = wa.focus_whatsapp_strict()
            if pid_now is None:
                return outcome.failed(
                    "whatsapp_search",
                    "could not identify the currently open WhatsApp chat because WhatsApp is not focused",
                    platform="WhatsApp",
                )
            open_name = wa.get_open_chat_name(pid_now)
            if not open_name:
                return outcome.failed(
                    "whatsapp_search",
                    "could not identify the currently open WhatsApp chat; provide a contact name",
                    platform="WhatsApp",
                )
            target = open_name
            wa.set_active_chat(open_name, pid_now)

        if target:
            draft = wa.get_live_draft()
            if draft is not None and draft.receiver_key != wa.fold_receiver(target):
                return outcome.ask(
                    "whatsapp_search",
                    f"there is an unsent WhatsApp draft for {draft.receiver} - ask the user "
                    "if they want to send or discard it before switching chats",
                    platform="WhatsApp",
                )
            pid, tier, err = wa.ensure_chat_open(target)
            if pid is None:
                return outcome.failed(
                    "whatsapp_search",
                    err or "could not bring WhatsApp to the foreground",
                    platform="WhatsApp",
                    to=target,
                )
        else:
            pid = wa.focus_whatsapp_strict()
            if pid is None:
                return outcome.failed(
                    "whatsapp_search",
                    "no WhatsApp chat is currently open and no contact was given",
                    platform="WhatsApp",
                )
            tier = 1

        clicked, click_err = wa.click_header_button(pid, "search")
        if not clicked:
            return outcome.failed(
                "whatsapp_search",
                click_err or "could not click the in-chat Search button",
                platform="WhatsApp",
                to=target,
            )

        time.sleep(0.35)
        if not wa.is_whatsapp_foreground(pid):
            return wa.focus_lost_failure("typing the in-chat search query", target)

        search_input = wa.find_in_chat_search_input(pid)
        if search_input is not None:
            try:
                search_input.set_focus()
                time.sleep(0.1)
            except Exception:
                pass

        wa.clear_and_paste(query)
        time.sleep(0.15)
        if not wa.is_whatsapp_foreground(pid):
            return wa.focus_lost_failure("running the in-chat search", target)
        wa.pyautogui.press("enter")
        time.sleep(0.3)

        print(f"[WhatsAppSearch] in-chat search (tier={tier}, pid={pid}, {len(query)} chars)")
        wa.write_log(player, f"[search] Searched inside WhatsApp chat ({len(query)} chars)")
        return outcome.done(
            "whatsapp_search",
            platform="WhatsApp",
            scope="chat",
            to=target or "",
            verified=True,
        )
    finally:
        wa.ui_lock.release()


def _navigate_in_chat(mode: Literal["next", "prev", "close"]) -> str:
    if not wa.ui_lock.acquire(timeout=0.5):
        return outcome.ask(
            "whatsapp_search",
            "WhatsApp is still finishing the previous step - ask the user to wait a moment",
            platform="WhatsApp",
        )
    try:
        pid = wa.focus_whatsapp_strict()
        if pid is None:
            return outcome.failed(
                "whatsapp_search",
                "could not focus WhatsApp to control the search pane",
                platform="WhatsApp",
            )
        time.sleep(0.2)
        if not wa.is_whatsapp_foreground(pid):
            return wa.focus_lost_failure(f"search {mode}")

        if mode == "close":
            wa.pyautogui.press("escape")
            return outcome.done("whatsapp_search", platform="WhatsApp", action="closed")

        ok, err = wa.click_in_chat_nav(pid, mode)
        if not ok:
            return outcome.failed(
                "whatsapp_search",
                err or f"could not jump to the {mode} match",
                platform="WhatsApp",
            )
        return outcome.done("whatsapp_search", platform="WhatsApp", action=mode, verified=True)
    finally:
        wa.ui_lock.release()


def _run_and_report(
    player: Any,
    scope: SearchScope,
    query: str,
    contact: str,
    open_chat: bool,
) -> None:
    try:
        if scope == "chat":
            res = _search_in_chat(query, contact, player=player)
        else:
            res = _search_contact(query, open_chat, player=player)
    except Exception as exc:
        res = outcome.failed(
            "whatsapp_search",
            f"search failed ({type(exc).__name__})",
            platform="WhatsApp",
        )
    if outcome.is_problem(res):
        wa.say(
            player,
            f"Tell the user briefly in their own language what happened with the WhatsApp search: {res}",
        )


def run(parameters: dict, player=None, session_memory=None) -> str:
    try:
        params = parameters or {}
        mode = str(params.get("mode", "search") or "search").strip().lower() or "search"
        if mode not in ("search", "next", "prev", "close"):
            return outcome.failed(
                "whatsapp_search",
                "invalid mode; use 'search', 'next', 'prev', or 'close'",
                platform="WhatsApp",
            )

        if mode == "next":
            return _navigate_in_chat("next")
        if mode == "prev":
            return _navigate_in_chat("prev")
        if mode == "close":
            return _navigate_in_chat("close")

        scope = str(params.get("scope", "contact") or "contact").strip().lower() or "contact"
        if scope not in ("contact", "chat"):
            return outcome.failed(
                "whatsapp_search",
                "invalid scope; use 'contact' or 'chat'",
                platform="WhatsApp",
            )

        query = str(params.get("query", "") or "").strip()
        err = _validate_query(query)
        if err:
            return outcome.failed("whatsapp_search", err, platform="WhatsApp")

        contact = str(params.get("contact", "") or "").strip()
        open_chat = bool(params.get("open_chat", False))

        if scope == "chat" and not wa.is_uia_available():
            return outcome.failed(
                "whatsapp_search",
                "in-chat WhatsApp search requires Windows UI Automation (pywinauto/pywin32), "
                "which is not available in this environment",
                platform="WhatsApp",
            )

        if not wa._PYAUTOGUI:
            return outcome.failed(
                "whatsapp_search",
                "PyAutoGUI is not installed, so WhatsApp cannot be driven",
                platform="WhatsApp",
            )

        # Fast-reject cross-tool draft conflict before starting a thread.
        target = contact if scope == "chat" else (query if open_chat else "")
        if target:
            draft = wa.get_live_draft()
            if draft is not None and draft.receiver_key != wa.fold_receiver(target):
                return outcome.ask(
                    "whatsapp_search",
                    f"there is an unsent WhatsApp draft for {draft.receiver} - ask the user "
                    "if they want to send or discard it before switching chats",
                    platform="WhatsApp",
                )

        threading.Thread(
            target=_run_and_report,
            args=(player, scope, query, contact, open_chat),
            daemon=True,
            name="whatsapp-search",
        ).start()
        return outcome.started("whatsapp_search", platform="WhatsApp", scope=scope)
    except Exception as exc:
        return outcome.failed(
            "whatsapp_search",
            f"unexpected error ({type(exc).__name__})",
            platform="WhatsApp",
        )


PLUGIN = {
    "name": "whatsapp_search",
    "description": (
        "Searches WhatsApp Desktop — either globally for contacts/chats "
        "(scope='contact', default) or inside a chat for specific messages "
        "(scope='chat', clicks the magnifying glass icon in the chat header). "
        "For scope='contact', open_chat=false (default) shows matching results; "
        "set open_chat=true when the user asks to find and open that chat. "
        "For scope='chat', contact may be omitted to search the currently open chat. "
        "Use mode='next', 'prev', or 'close' to step through or close in-chat results."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "query": {
                "type": "STRING",
                "description": "Contact name (scope='contact') or message text (scope='chat').",
            },
            "scope": {
                "type": "STRING",
                "description": "'contact' (default, global search) or 'chat' (in-chat search).",
            },
            "contact": {
                "type": "STRING",
                "description": "Optional target chat name for scope='chat'.",
            },
            "open_chat": {
                "type": "BOOLEAN",
                "description": "For scope='contact': true opens the top match, false only shows results.",
            },
            "mode": {
                "type": "STRING",
                "description": "'search' (default), 'next', 'prev', or 'close'.",
            },
        },
        "required": [],
    },
}
