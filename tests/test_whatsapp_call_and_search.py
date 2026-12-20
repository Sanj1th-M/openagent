"""Unit tests for plugins/_whatsapp_core.py, whatsapp_call.py, and whatsapp_search.py."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from core import confirm, outcome, plugin_loader
from plugins import _whatsapp_core as wa
from plugins import whatsapp_call as wc
from plugins import whatsapp_search as ws


class _FakePlayer:
    def __init__(self) -> None:
        self.logs: list[str] = []
        self.spoken: list[str] = []

    def write_log(self, msg: str) -> None:
        self.logs.append(msg)

    def request_say(self, msg: str) -> None:
        self.spoken.append(msg)


class _FakeRect:
    def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom

    def width(self) -> int:
        return self.right - self.left

    def height(self) -> int:
        return self.bottom - self.top


class _FakeCtrl:
    def __init__(self, name: str, left: int, top: int, right: int, bottom: int) -> None:
        self.element_info = SimpleNamespace(name=name, automation_id="")
        self._rect = _FakeRect(left, top, right, bottom)
        self.invoked = False

    def rectangle(self) -> _FakeRect:
        return self._rect

    def is_enabled(self) -> bool:
        return True

    def invoke(self) -> None:
        self.invoked = True


class _FakeWin:
    def __init__(
        self,
        rect: _FakeRect,
        *,
        buttons: list[_FakeCtrl] | None = None,
        edits: list[_FakeCtrl] | None = None,
        texts: list[_FakeCtrl] | None = None,
    ) -> None:
        self._rect = rect
        self._by_type = {
            "Button": buttons or [],
            "Edit": edits or [],
            "Text": texts or [],
        }

    def rectangle(self) -> _FakeRect:
        return self._rect

    def descendants(self, control_type: str = "") -> list[_FakeCtrl]:
        return list(self._by_type.get(control_type, []))


@pytest.fixture(autouse=True)
def _isolate_all_whatsapp_state():
    with wa.state_lock:
        old_draft = wa.pending_draft
        old_chat = wa.active_chat
        old_sent = wa.last_sent
        wa.pending_draft = None
        wa.active_chat = None
        wa.last_sent = None
    with wc._call_lock:
        old_call = wc._pending_call
        old_last_call = wc._last_call
        wc._pending_call = None
        wc._last_call = None
    yield
    with wa.state_lock:
        wa.pending_draft = old_draft
        wa.active_chat = old_chat
        wa.last_sent = old_sent
    with wc._call_lock:
        wc._pending_call = old_call
        wc._last_call = old_last_call


def _patch_wa_env(monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], dict[str, Any]]:
    events: list[str] = []
    state: dict[str, Any] = {
        "pid": 9120,
        "tier": 1,
        "uia": True,
        "fg": True,
        "call_active": False,
        "wait_call_ui": True,
        "btn_found": True,
        "btn_err": "",
        "open_chat_name": "Sanju",
        "nav_ok": True,
        "calls_search_ok": True,
        "calls_search_err": "",
        "calls_matches": [
            wa.CallsContactRow(
                name="Dad",
                name_key="dad",
                has_video=True,
                has_voice=True,
                left=109,
                top=342,
                right=671,
                bottom=465,
            )
        ],
        "calls_click_ok": True,
        "calls_click_err": "",
    }
    fake_gui = SimpleNamespace(
        press=lambda key: events.append(f"press:{key}"),
        hotkey=lambda *keys: events.append(f"hotkey:{'+'.join(keys)}"),
    )

    def _ensure(contact: str, *, allow_tier1: bool = True):
        events.append(f"ensure:{contact}")
        if state["pid"] is None:
            return None, 3, "WhatsApp could not be brought to the foreground"
        wa.set_active_chat(contact, state["pid"])
        return state["pid"], state["tier"], None

    def _click_header(pid: int, kind: str, *, expected_chat: str | None = None):
        events.append(f"click_header:{pid}:{kind}")
        if not state["btn_found"]:
            return False, state["btn_err"] or "missing"
        return True, ""

    def _find_header(pid: int, kind: str):
        events.append(f"find_header:{pid}:{kind}")
        return bool(state["btn_found"]), state["btn_err"]

    def _focus_strict():
        events.append("focus_strict")
        return state["pid"] if state["fg"] else None

    def _launch_and_focus():
        events.append("launch_and_focus")
        return state["pid"]

    def _search_calls(pid: int, contact: str) -> tuple[bool, str]:
        events.append(f"search_calls:{pid}:{contact}")
        state["searched_calls"] = True
        return bool(state["calls_search_ok"]), state["calls_search_err"]

    def _find_calls_matches(pid: int, contact: str) -> list[wa.CallsContactRow]:
        events.append(f"find_calls_matches:{pid}:{contact}")
        if not state.get("calls_visible_immediately") and not state.get("searched_calls"):
            return []
        q_key = wa.fold_receiver(contact)
        return [
            row for row in state["calls_matches"] if q_key in row.name_key or row.name_key in q_key
        ]

    def _click_calls_btn(pid: int, resolved: str, call_type: str) -> tuple[bool, str]:
        events.append(f"click_calls:{pid}:{resolved}:{call_type}")
        if not state["calls_click_ok"]:
            return False, state["calls_click_err"] or "failed"
        return True, ""

    def _nav(_pid: int, d: str) -> tuple[bool, str]:
        events.append(f"nav:{d}")
        return bool(state["nav_ok"]), ""

    monkeypatch.setattr(wa, "_PYAUTOGUI", True)
    monkeypatch.setattr(wa, "_PYPERCLIP", True)
    monkeypatch.setattr(wa, "pyautogui", fake_gui)
    monkeypatch.setattr(wa.time, "sleep", lambda _s: None)
    monkeypatch.setattr(wa, "is_uia_available", lambda: bool(state["uia"]))
    monkeypatch.setattr(wa, "is_whatsapp_foreground", lambda _pid: bool(state["fg"]))
    monkeypatch.setattr(wa, "focus_whatsapp_strict", _focus_strict)
    monkeypatch.setattr(wa, "launch_and_focus_whatsapp", _launch_and_focus)
    monkeypatch.setattr(wa, "ensure_chat_open", _ensure)
    monkeypatch.setattr(wa, "find_header_button_info", _find_header)
    monkeypatch.setattr(wa, "click_header_button", _click_header)
    monkeypatch.setattr(wa, "search_calls_contact", _search_calls)
    monkeypatch.setattr(wa, "find_calls_contact_matches", _find_calls_matches)
    monkeypatch.setattr(wa, "click_calls_contact_button", _click_calls_btn)
    monkeypatch.setattr(wa, "is_call_active", lambda _pid: bool(state["call_active"]))
    monkeypatch.setattr(
        wa, "wait_for_call_ui", lambda _pid, timeout=3.0: bool(state["wait_call_ui"])
    )
    monkeypatch.setattr(wa, "get_open_chat_name", lambda _pid: state["open_chat_name"])
    monkeypatch.setattr(wa, "search_global", lambda q: events.append(f"search_global:{q}"))
    monkeypatch.setattr(wa, "clear_and_paste", lambda q: events.append(f"clear_and_paste:{q}"))
    monkeypatch.setattr(wa, "find_in_chat_search_input", lambda _pid: None)
    monkeypatch.setattr(wa, "click_in_chat_nav", _nav)
    monkeypatch.setattr(confirm, "_pending", None)
    monkeypatch.setattr(
        confirm, "_show_cb", lambda _title, _detail, answer: state.update(answer=answer)
    )
    monkeypatch.setattr(confirm, "_hide_cb", None)
    monkeypatch.setattr(confirm, "_log_cb", lambda message: state.update(confirm_log=message))
    return events, state


def _approve(monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]) -> str:
    with monkeypatch.context() as ctx:
        ctx.setattr(
            confirm.threading, "Thread", lambda *, target, **_: SimpleNamespace(start=target)
        )
        state["answer"](True)
    return str(state.get("confirm_log", ""))


# ── Plugin loader checks ─────────────────────────────────────────────────────


def test_plugin_loader_discovers_call_and_search_and_skips_core() -> None:
    reg = plugin_loader.discover_plugins(Path("plugins"), set())
    names = {d["name"] for d in reg.get_tool_declarations()}
    assert "whatsapp_call" in names
    assert "whatsapp_search" in names
    assert "_whatsapp_core" not in names


# ── Live-probed UIA header & Calls-tab selector checks ───────────────────────


def test_select_header_button_exact_live_names() -> None:
    buttons = [
        _FakeCtrl("Video call", 1540, 84, 1609, 153),
        _FakeCtrl("Voice call", 1635, 84, 1704, 153),
        _FakeCtrl("Search", 1730, 84, 1799, 153),
        _FakeCtrl("Menu", 1825, 84, 1894, 153),
    ]
    assert wa._select_header_button_from_list(buttons, "video") is buttons[0]
    assert wa._select_header_button_from_list(buttons, "voice") is buttons[1]
    assert wa._select_header_button_from_list(buttons, "search") is buttons[2]
    assert wa._select_header_button_from_list(buttons, "menu") is buttons[3]


def test_header_click_rechecks_chat_after_button_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    invoked = []
    btn = SimpleNamespace(invoke=lambda: invoked.append(True))
    monkeypatch.setattr(wa, "is_uia_available", lambda: True)
    monkeypatch.setattr(wa, "is_whatsapp_foreground", lambda _pid: True)
    monkeypatch.setattr(wa, "find_webview_hwnds", lambda _pid: [1])
    monkeypatch.setattr(wa, "_uia_window", lambda _hwnd: object())
    monkeypatch.setattr(wa, "_chat_header_buttons", lambda _win: [])
    monkeypatch.setattr(wa, "_select_header_button_from_list", lambda *_args: btn)
    monkeypatch.setattr(wa, "get_open_chat_name", lambda _pid: "Other")

    clicked, _ = wa.click_header_button(1, "voice", expected_chat="Sanju")
    assert not clicked
    assert invoked == []


def test_select_header_button_localized_row_fallback() -> None:
    buttons = [
        _FakeCtrl("വീഡിയോ കോൾ", 1540, 84, 1609, 153),
        _FakeCtrl("വോയ്സ് കോൾ", 1635, 84, 1704, 153),
        _FakeCtrl("തിരയുക", 1730, 84, 1799, 153),
        _FakeCtrl("കൂടുതൽ", 1825, 84, 1894, 153),
    ]
    assert wa._select_header_button_from_list(buttons, "video") is buttons[0]
    assert wa._select_header_button_from_list(buttons, "voice") is buttons[1]
    assert wa._select_header_button_from_list(buttons, "search") is buttons[2]
    assert wa._select_header_button_from_list(buttons, "menu") is buttons[3]


def test_select_header_button_fails_closed_when_ambiguous() -> None:
    dup_buttons = [
        _FakeCtrl("Menu", 487, 84, 556, 153),
        _FakeCtrl("Menu", 1825, 84, 1894, 153),
    ]
    assert wa._select_header_button_from_list(dup_buttons, "menu") is None
    assert (
        wa._select_header_button_from_list([_FakeCtrl("Only one", 1500, 84, 1560, 153)], "voice")
        is None
    )


def test_calls_search_edit_excludes_hidden_chats_box() -> None:
    # Exact live coordinates from WhatsApp Desktop 2.2645.101.0 Calls tab probe.
    chats_box = _FakeCtrl("Search or start a new chat", 226, 193, 637, 228)
    calls_box = _FakeCtrl("", 225, 194, 549, 229)
    win = _FakeWin(_FakeRect(0, 0, 1920, 1140), edits=[chats_box, calls_box])
    assert wa._find_calls_search_edit(win) is calls_box

    named_calls_box = _FakeCtrl("Search name, number or @username", 225, 194, 549, 229)
    win_named = _FakeWin(_FakeRect(0, 0, 1920, 1140), edits=[chats_box, calls_box, named_calls_box])
    assert wa._find_calls_search_edit(win_named) is named_calls_box

    only_chats = _FakeWin(_FakeRect(0, 0, 1920, 1140), edits=[chats_box])
    assert wa._find_calls_search_edit(only_chats) is None


def test_focus_and_fill_calls_search_clicks_and_verifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class _FakeEdit:
        def __init__(self, values: list[str]) -> None:
            self._values = list(values)

        def click_input(self) -> None:
            calls.append("click_input")

        def set_focus(self) -> None:
            calls.append("set_focus")

        def get_value(self) -> str:
            return self._values.pop(0) if self._values else ""

    monkeypatch.setattr(wa, "is_whatsapp_foreground", lambda _pid: True)
    monkeypatch.setattr(wa.time, "sleep", lambda _s: None)
    monkeypatch.setattr(wa, "clear_and_paste", lambda q: calls.append(f"paste:{q}"))
    monkeypatch.setattr(wa, "read_focused_box_text", lambda: "")

    # Verified success: click_input() runs first (not silent set_focus()).
    good_edit = _FakeEdit(["Dad"])
    assert wa._focus_and_fill_calls_search(11116, good_edit, "Dad") is True
    assert calls == ["click_input", "paste:Dad"]

    # Box stayed empty -> returns False so caller retries / fails honestly.
    calls.clear()
    empty_edit = _FakeEdit([""])
    assert wa._focus_and_fill_calls_search(11116, empty_edit, "Dad") is False
    assert calls == ["click_input", "paste:Dad"]


def test_check_multiline_safe_blocks_carriage_returns_without_pyperclip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(wa, "_PYPERCLIP", False)
    assert wa.check_multiline_safe("line1\rline2", label="search queries") is not None


def test_recent_duplicate_send_history_keeps_interleaved_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]
    monkeypatch.setattr(wa.time, "monotonic", lambda: now[0])

    wa.record_last_sent("a", wa.message_hash("Hi"))
    now[0] = 105.0
    wa.record_last_sent("b", wa.message_hash("Hello"))

    assert wa.is_recent_duplicate("a", wa.message_hash("Hi")) is True
    assert wa.is_recent_duplicate("b", wa.message_hash("Hello")) is True
    assert wa.is_recent_duplicate("a", wa.message_hash("Other")) is False

    now[0] = 116.0
    assert wa.is_recent_duplicate("a", wa.message_hash("Hi")) is False
    assert wa.is_recent_duplicate("b", wa.message_hash("Hello")) is True


def test_focus_and_fill_calls_search_fails_when_both_readbacks_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class _UnreadableEdit:
        def click_input(self) -> None:
            events.append("click_input")

        def set_focus(self) -> None:
            events.append("set_focus")

        def get_value(self) -> str:
            raise RuntimeError("ValuePattern unavailable")

    edit = _UnreadableEdit()
    monkeypatch.setattr(wa, "is_whatsapp_foreground", lambda _pid: True)
    monkeypatch.setattr(wa, "clear_and_paste", lambda text: events.append(f"paste:{text}"))
    monkeypatch.setattr(wa, "read_focused_box_text", lambda: None)
    monkeypatch.setattr(wa, "read_focused_box_text", lambda: None)
    monkeypatch.setattr(wa.time, "sleep", lambda _seconds: None)

    assert wa._focus_and_fill_calls_search(9120, edit, "Dad") is False
    assert events == ["click_input", "paste:Dad"]


def test_search_calls_contact_retries_once_and_fails_honestly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = {"n": 0}
    fake_edit = _FakeCtrl("Search name, number or @username", 225, 194, 549, 229)
    fake_win = _FakeWin(_FakeRect(0, 0, 1920, 1140), edits=[fake_edit])

    monkeypatch.setattr(wa, "open_calls_tab", lambda _pid: (True, ""))
    monkeypatch.setattr(wa, "find_webview_hwnds", lambda _pid: [67400])
    monkeypatch.setattr(wa, "_uia_window", lambda _h: fake_win)
    monkeypatch.setattr(wa, "is_whatsapp_foreground", lambda _pid: True)
    monkeypatch.setattr(wa.time, "sleep", lambda _s: None)

    def _fill_fail_always(_pid: int, _edit: Any, _contact: str) -> bool:
        attempts["n"] += 1
        return False

    monkeypatch.setattr(wa, "_focus_and_fill_calls_search", _fill_fail_always)
    ok, err = wa.search_calls_contact(11116, "Dad")
    assert ok is False
    assert attempts["n"] == 2
    assert "could not type" in err

    attempts["n"] = 0

    def _fill_ok_second(_pid: int, _edit: Any, _contact: str) -> bool:
        attempts["n"] += 1
        return attempts["n"] == 2

    monkeypatch.setattr(wa, "_focus_and_fill_calls_search", _fill_ok_second)
    ok2, err2 = wa.search_calls_contact(11116, "Dad")
    assert ok2 is True and err2 == ""
    assert attempts["n"] == 2


def test_extract_calls_contacts_filters_recent_history_section() -> None:
    texts = [
        _FakeCtrl("Calls", 143, 96, 569, 144),
        _FakeCtrl("Contacts", 143, 294, 637, 329),
        _FakeCtrl("Calls", 143, 498, 637, 533),  # recent history header below Contacts
    ]
    buttons = [
        _FakeCtrl("Dad Video call Voice call", 109, 342, 671, 465),
        _FakeCtrl("Video call", 482, 369, 551, 438),
        _FakeCtrl("Voice call", 563, 369, 632, 438),
        # Recent-call history entry below y=498 must be ignored.
        _FakeCtrl("Dad Missed Video call Voice call", 109, 540, 671, 650),
        _FakeCtrl("Video call", 482, 560, 551, 620),
        _FakeCtrl("Voice call", 563, 560, 632, 620),
    ]
    win = _FakeWin(_FakeRect(0, 0, 1920, 1140), buttons=buttons, texts=texts)
    entries = wa._extract_calls_contacts(win, "dad")
    assert len(entries) == 1
    row, v_btn, a_btn = entries[0]
    assert row.name == "Dad"
    assert row.has_video is True and row.has_voice is True
    assert v_btn is buttons[1]
    assert a_btn is buttons[2]


def test_resolve_calls_contact_row_exact_partial_and_disambiguate() -> None:
    def _row(name: str) -> wa.CallsContactRow:
        return wa.CallsContactRow(name, wa.fold_receiver(name), True, True, 0, 0, 100, 50)

    # Exact match wins over partial matches.
    chosen, cands = wa.resolve_calls_contact_row([_row("Sanju"), _row("Sanju Bro")], "sanju")
    assert chosen is not None and chosen.name == "Sanju" and cands == []

    # Multiple partial matches with no exact match -> disambiguate, never guess.
    chosen, cands = wa.resolve_calls_contact_row(
        [_row("Sanju Bro"), _row("Rathesh Sanju"), _row("Vhse Sanju")], "sanju"
    )
    assert chosen is None and cands == ["Sanju Bro", "Rathesh Sanju", "Vhse Sanju"]

    # Sole partial match -> returns full display name for confirmation.
    chosen, cands = wa.resolve_calls_contact_row([_row("Sajith Poly")], "sajith")
    assert chosen is not None and chosen.name == "Sajith Poly" and cands == []

    # Zero matches.
    assert wa.resolve_calls_contact_row([], "nobody") == (None, [])


def test_wa_get_compatibility_hook() -> None:
    transport, reason = wa.get()
    assert transport is None
    assert isinstance(reason, str) and reason


# ── whatsapp_call tests (Path A chat header + Path B Calls tab + no guess) ───


def test_call_path_a_uses_chat_header_when_same_chat_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, state = _patch_wa_env(monkeypatch)
    state["open_chat_name"] = "Sanju"
    now = [100.0]
    monkeypatch.setattr(wc.time, "monotonic", lambda: now[0])
    player = _FakePlayer()

    res = wc._prepare_call("Sanju", "voice", player=player)
    assert res.startswith("[AWAITING_CALL_CONFIRMATION]")
    assert "source=chat_header" in res
    assert "find_header:9120:voice" in events
    assert not any(e.startswith("search_calls:") for e in events)

    now[0] = 103.0
    ok = _approve(monkeypatch, state)
    assert f"status={outcome.DONE} " in ok
    assert "source=chat_header" in ok
    assert events.count("click_header:9120:voice") == 1


@pytest.mark.parametrize("current_chat", ["Other", "", "San-ju"])
def test_approved_call_refuses_changed_or_unknown_chat(
    monkeypatch: pytest.MonkeyPatch, current_chat: str
) -> None:
    events, state = _patch_wa_env(monkeypatch)
    assert "source=chat_header" in wc._prepare_call("Sanju", "voice")
    state["open_chat_name"] = current_chat
    assert f"status={outcome.FAILED} " in _approve(monkeypatch, state)
    assert not any(event.startswith("click_") for event in events)


def test_stale_hud_approval_cannot_dial_a_replacement_call(monkeypatch: pytest.MonkeyPatch) -> None:
    events, state = _patch_wa_env(monkeypatch)
    wc._prepare_call("Sanju", "voice")
    old_answer = state["answer"]
    wc._prepare_call("Sanju", "video")
    new_answer = state["answer"]

    state["answer"] = old_answer
    _approve(monkeypatch, state)
    assert not any(event.startswith("click_") for event in events)

    state["answer"] = new_answer
    assert f"status={outcome.DONE} " in _approve(monkeypatch, state)
    assert "click_header:9120:video" in events


def test_call_without_hud_cannot_be_model_confirmed(monkeypatch: pytest.MonkeyPatch) -> None:
    events, _ = _patch_wa_env(monkeypatch)
    monkeypatch.setattr(confirm, "_show_cb", None)
    assert wc._prepare_call("Sanju", "voice").startswith(f"status={outcome.FAILED} ")
    wc.run({"mode": "confirm"})
    assert wc._pending_call is None
    assert not any(event.startswith("click_") for event in events)


def test_call_path_b_uses_calls_tab_when_no_chat_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, state = _patch_wa_env(monkeypatch)
    state["open_chat_name"] = ""  # Chats list view, no chat open!
    now = [100.0]
    monkeypatch.setattr(wc.time, "monotonic", lambda: now[0])
    player = _FakePlayer()

    res = wc._prepare_call("Dad", "voice", player=player)
    assert res.startswith("[AWAITING_CALL_CONFIRMATION]")
    assert "source=calls_tab" in res
    assert "search_calls:9120:Dad" in events
    assert "find_calls_matches:9120:Dad" in events
    assert not any(e.startswith("find_header:") for e in events)
    assert not any(e.startswith("click_calls:") for e in events)

    # An elapsed delay and a model tool call still cannot authorize dialing.
    now[0] = 110.0
    early = wc.run({"mode": "confirm"}, player=player)
    assert early.startswith(f"status={outcome.ASK} ")
    assert not any(e.startswith("click_calls:") for e in events)

    # After user confirms -> clicks inline Voice call button in Calls tab once.
    ok = _approve(monkeypatch, state)
    assert f"status={outcome.DONE} " in ok
    assert "source=calls_tab" in ok
    assert "verified=true" in ok
    assert events.count("click_calls:9120:Dad:voice") == 1

    # Duplicate confirm -> idempotent refusal, never clicks twice.
    _approve(monkeypatch, state)
    assert events.count("click_calls:9120:Dad:voice") == 1


def test_call_path_b_falls_back_when_chat_header_button_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, state = _patch_wa_env(monkeypatch)
    state["open_chat_name"] = "Dad"
    state["btn_found"] = False  # Header button missing/hidden!

    res = wc._prepare_call("Dad", "video", player=_FakePlayer())
    assert res.startswith("[AWAITING_CALL_CONFIRMATION]")
    assert "source=calls_tab" in res
    assert "search_calls:9120:Dad" in events


def test_call_path_b_reuses_visible_calls_row_without_searching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, state = _patch_wa_env(monkeypatch)
    state["calls_visible_immediately"] = True  # Dad row already on screen in Calls tab!
    state["open_chat_name"] = "Dad"  # even if hidden DOM still holds Dad's chat
    now = [100.0]
    monkeypatch.setattr(wc.time, "monotonic", lambda: now[0])
    player = _FakePlayer()

    res = wc._prepare_call("Dad", "voice", player=player)
    assert res.startswith("[AWAITING_CALL_CONFIRMATION]")
    assert "source=calls_tab" in res
    assert not any(e.startswith("search_calls:") for e in events)
    assert not any(e.startswith("find_header:") for e in events)

    ok = _approve(monkeypatch, state)
    assert f"status={outcome.DONE} " in ok
    assert "source=calls_tab" in ok
    assert events.count("click_calls:9120:Dad:voice") == 1


def test_call_path_b_asks_to_disambiguate_multiple_contacts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, state = _patch_wa_env(monkeypatch)
    state["open_chat_name"] = ""
    state["calls_matches"] = [
        wa.CallsContactRow("Sanju Bro", "sanju bro", True, True, 0, 0, 100, 50),
        wa.CallsContactRow("Rathesh Sanju", "rathesh sanju", True, True, 0, 60, 100, 110),
    ]

    res = wc._prepare_call("Sanju", "voice", player=_FakePlayer())
    assert res.startswith(f"status={outcome.ASK} ")
    assert "Sanju Bro" in res and "Rathesh Sanju" in res
    assert wc._pending_call is None
    assert not any(e.startswith("click_calls:") for e in events)


def test_call_path_b_confirms_full_resolved_name_on_sole_partial_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _events, state = _patch_wa_env(monkeypatch)
    state["open_chat_name"] = ""
    state["calls_matches"] = [
        wa.CallsContactRow("Sajith Poly", "sajith poly", True, True, 0, 0, 100, 50),
    ]

    res = wc._prepare_call("Sajith", "video", player=_FakePlayer())
    assert res.startswith("[AWAITING_CALL_CONFIRMATION]")
    assert "Sajith Poly" in res
    assert wc._pending_call is not None
    assert wc._pending_call.resolved_name == "Sajith Poly"


def test_call_empty_contact_never_guesses_active_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repro: garbled STT 'Can you call me there?' must NOT default to active_chat 'Sanju'."""
    events, _state = _patch_wa_env(monkeypatch)
    wa.set_active_chat("Sanju", 9120)

    res = wc.run({"mode": "call"}, player=_FakePlayer())
    assert res.startswith(f"status={outcome.ASK} ")
    assert "Sanju" not in res
    assert wc._pending_call is None
    assert events == []


def test_call_unverified_when_call_ui_not_observed(monkeypatch: pytest.MonkeyPatch) -> None:
    _events, state = _patch_wa_env(monkeypatch)
    state["wait_call_ui"] = False
    now = [100.0]
    monkeypatch.setattr(wc.time, "monotonic", lambda: now[0])

    wc._prepare_call("Sanju", "voice", player=_FakePlayer())
    now[0] = 103.0
    res = _approve(monkeypatch, state)
    assert f"status={outcome.UNVERIFIED} " in res


def test_call_switches_voice_to_video_for_same_contact(monkeypatch: pytest.MonkeyPatch) -> None:
    _events, _state = _patch_wa_env(monkeypatch)
    player = _FakePlayer()

    wc._prepare_call("Sanju", "voice", player=player)
    res = wc._prepare_call("sanju", "video", player=player)
    assert res.startswith("[AWAITING_CALL_CONFIRMATION]")
    assert wc._pending_call is not None
    assert wc._pending_call.call_type == "video"
    assert "Switched to a video call" in res


def test_call_guards_active_call_duplicate_missing_btn_and_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, state = _patch_wa_env(monkeypatch)
    now = [100.0]
    monkeypatch.setattr(wc.time, "monotonic", lambda: now[0])

    # Cross-tool unsent draft guard for different contact.
    wa.set_pending_draft(
        wa.PendingWhatsAppDraft(
            receiver="Abhi",
            receiver_key="abhi",
            message="Hi",
            message_hash=wa.message_hash("Hi"),
            pid=9120,
            created_at=now[0],
        )
    )
    res_draft = wc._prepare_call("Sanju", "voice")
    assert res_draft.startswith(f"status={outcome.ASK} ")
    assert "Abhi" in res_draft
    wa.set_pending_draft(None)

    # Not found in Calls tab.
    state["open_chat_name"] = ""
    state["calls_matches"] = []
    monkeypatch.setattr(wc, "_poll_calls_matches", lambda _pid, _c: [])
    res_missing = wc._prepare_call("Nobody", "voice")
    assert res_missing.startswith(f"status={outcome.FAILED} ")

    # Already in an active call.
    state["call_active"] = True
    res_active = wc._prepare_call("Sanju", "voice")
    assert res_active.startswith(f"status={outcome.FAILED} ")
    state["call_active"] = False

    # 30s duplicate-dial guard. The resolved contact must be visible before
    # the duplicate key can be compared with the recorded full contact name.
    state["calls_visible_immediately"] = True
    state["calls_matches"] = [
        wa.CallsContactRow(
            name="Sanju",
            name_key="sanju",
            has_video=True,
            has_voice=True,
            left=109,
            top=342,
            right=671,
            bottom=465,
        )
    ]
    wc._record_last_call("sanju", "voice")
    res_dup = wc._prepare_call("Sanju", "voice")
    assert res_dup.startswith(f"status={outcome.ASK} ")
    assert not any(e.startswith("click_header:") for e in events)
    assert not any(e.startswith("click_calls:") for e in events)


def test_call_expired_cancel_status_and_non_uia(monkeypatch: pytest.MonkeyPatch) -> None:
    events, state = _patch_wa_env(monkeypatch)
    now = [100.0]
    monkeypatch.setattr(wc.time, "monotonic", lambda: now[0])

    assert "no pending call" in wc.run({"mode": "status"})

    wc._prepare_call("Sanju", "voice", player=_FakePlayer())
    assert "Sanju" in wc.run({"mode": "status"})

    state["answer"](False)
    assert wc._pending_call is None

    wc._prepare_call("Sanju", "voice", player=_FakePlayer())
    now[0] = 100.0 + wc._CALL_TIMEOUT_SECONDS + 1.0
    expired = _approve(monkeypatch, state)
    assert f"status={outcome.FAILED} " in expired
    assert not any(e.startswith("click_header:") for e in events)

    state["uia"] = False
    assert wc.run({"contact": "Sanju", "call_type": "voice"}).startswith(
        f"status={outcome.FAILED} "
    )


# ── whatsapp_search tests ────────────────────────────────────────────────────


def test_search_contact_results_only_vs_open_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    events, _state = _patch_wa_env(monkeypatch)
    player = _FakePlayer()

    res_show = ws._search_contact("Sanju", open_chat=False, player=player)
    assert res_show.startswith(f"status={outcome.DONE} ")
    assert "search_global:Sanju" in events
    assert "press:enter" not in events

    events.clear()
    res_open = ws._search_contact("Sanju", open_chat=True, player=player)
    assert res_open.startswith(f"status={outcome.DONE} ")
    assert "search_global:Sanju" in events
    assert "press:enter" in events
    active = wa.get_live_active_chat()
    assert active is not None and active.receiver_display == "Sanju"


def test_search_without_contact_uses_current_chat_not_stale_cached_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, state = _patch_wa_env(monkeypatch)
    wa.set_active_chat("Bob", 9120)
    state["open_chat_name"] = "Sanju"

    res = ws._search_in_chat("address", "", player=_FakePlayer())

    assert res.startswith(f"status={outcome.DONE} ")
    assert "ensure:Sanju" in events
    assert "ensure:Bob" not in events
    active = wa.get_live_active_chat()
    assert active is not None and active.receiver_display == "Sanju"


def test_call_duplicate_guard_uses_resolved_contact_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, state = _patch_wa_env(monkeypatch)
    state["calls_visible_immediately"] = True
    state["calls_matches"] = [
        wa.CallsContactRow(
            name="Sajith Poly",
            name_key="sajithpoly",
            has_video=True,
            has_voice=True,
            left=109,
            top=342,
            right=671,
            bottom=465,
        )
    ]

    now = [100.0]
    monkeypatch.setattr(wc.time, "monotonic", lambda: now[0])
    prepared = wc._prepare_call("Sajith", "voice", player=_FakePlayer())
    assert prepared.startswith("[AWAITING_CALL_CONFIRMATION]")
    assert wc._pending_call is not None
    assert wc._pending_call.receiver_key == "sajithpoly"

    now[0] = 103.0
    confirmed = _approve(monkeypatch, state)
    assert f"status={outcome.DONE} " in confirmed

    events.clear()
    duplicate = wc._prepare_call("Sajith", "voice", player=_FakePlayer())
    assert duplicate.startswith(f"status={outcome.ASK} ")
    assert "Sajith Poly" in duplicate
    assert not any(event.startswith("click_calls:") for event in events)


def test_search_in_chat_clicks_header_icon_and_submits(monkeypatch: pytest.MonkeyPatch) -> None:
    events, _state = _patch_wa_env(monkeypatch)
    wa.set_active_chat("Sanju", 9120)
    player = _FakePlayer()

    res = ws._search_in_chat("address", "", player=player)
    assert res.startswith(f"status={outcome.DONE} ")
    assert events == [
        "focus_strict",
        "ensure:Sanju",
        "click_header:9120:search",
        "clear_and_paste:address",
        "press:enter",
    ]


def test_search_nav_close_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    events, state = _patch_wa_env(monkeypatch)

    assert ws._navigate_in_chat("next").startswith(f"status={outcome.DONE} ")
    assert "nav:next" in events

    events.clear()
    assert ws._navigate_in_chat("close").startswith(f"status={outcome.DONE} ")
    assert "press:escape" in events

    # Focus lost -> zero keys pressed.
    events.clear()
    state["fg"] = False
    assert ws._navigate_in_chat("close").startswith(f"status={outcome.FAILED} ")
    assert "press:escape" not in events

    # Validation: empty, >200 chars, multiline without pyperclip, non-UIA in-chat.
    state["fg"] = True
    assert ws.run({"query": ""}).startswith(f"status={outcome.FAILED} ")
    assert ws.run({"query": "a" * 201}).startswith(f"status={outcome.FAILED} ")
    monkeypatch.setattr(wa, "_PYPERCLIP", False)
    assert ws.run({"query": "line1\nline2"}).startswith(f"status={outcome.FAILED} ")
    assert ws.run({"query": "line1\rline2"}).startswith(f"status={outcome.FAILED} ")
    monkeypatch.setattr(wa, "_PYPERCLIP", True)
    state["uia"] = False
    assert ws.run({"scope": "chat", "query": "hi"}).startswith(f"status={outcome.FAILED} ")


# ── Active call control tests (end / mute / unmute / share_screen) ───────────


def test_select_call_control_exact_names_and_idempotent_mute() -> None:
    wr = _FakeRect(0, 0, 800, 600)
    end_btn = _FakeCtrl("End call", 680, 520, 760, 570)
    mute_btn = _FakeCtrl("Mute microphone", 120, 520, 175, 570)
    share_btn = _FakeCtrl("Share screen", 340, 520, 395, 570)
    ctrls = [end_btn, mute_btn, share_btn]

    assert wa._select_call_control(wr, ctrls, "end", is_popup=True) == ("found", end_btn)
    assert wa._select_call_control(wr, ctrls, "mute", is_popup=True) == ("found", mute_btn)
    assert wa._select_call_control(wr, ctrls, "share_screen", is_popup=True) == (
        "found",
        share_btn,
    )
    # Already unmuted when 'Mute microphone' is shown -> do NOT click!
    assert wa._select_call_control(wr, ctrls, "unmute", is_popup=True) == ("already", None)

    unmute_btn = _FakeCtrl("Unmute microphone", 120, 520, 175, 570)
    assert wa._select_call_control(wr, [end_btn, unmute_btn], "mute", is_popup=True) == (
        "already",
        None,
    )
    assert wa._select_call_control(wr, [end_btn, unmute_btn], "unmute", is_popup=True) == (
        "found",
        unmute_btn,
    )


def test_select_call_control_popup_bottom_bar_matches_screenshot_layout() -> None:
    # Unlabeled fallback mirroring the live screenshot (800x600 call popup):
    # left: [camera pill, mic pill]; center: [reactions, share screen, add, chat]; right: [end].
    wr = _FakeRect(0, 0, 800, 600)
    cam = _FakeCtrl("", 30, 525, 85, 575)
    mic = _FakeCtrl("", 100, 525, 155, 575)
    react = _FakeCtrl("", 300, 525, 340, 565)
    share = _FakeCtrl("", 360, 525, 400, 565)
    add_p = _FakeCtrl("", 420, 525, 460, 565)
    chat = _FakeCtrl("", 480, 525, 520, 565)
    end_b = _FakeCtrl("", 690, 525, 765, 575)
    # Small arrow chevron must be ignored (width < 28 / noise).
    arrow = _FakeCtrl("Audio options arrow", 156, 525, 176, 575)
    ctrls = [cam, mic, arrow, react, share, add_p, chat, end_b]

    assert wa._select_call_control(wr, ctrls, "end", is_popup=True) == ("approx", end_b)
    assert wa._select_call_control(wr, ctrls, "mute", is_popup=True) == ("approx", mic)
    assert wa._select_call_control(wr, ctrls, "share_screen", is_popup=True) == (
        "approx",
        share,
    )

    # CRITICAL: positional fallback MUST refuse inside the main chat window (is_popup=False)!
    assert wa._select_call_control(wr, ctrls, "end", is_popup=False) == ("none", None)
    assert wa._select_call_control(wr, ctrls, "mute", is_popup=False) == ("none", None)
    assert wa._select_call_control(wr, ctrls, "share_screen", is_popup=False) == ("none", None)


def test_call_modes_end_cut_mute_unmute_and_share_screen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    _events, state = _patch_wa_env(monkeypatch)
    fake_match = SimpleNamespace(pid=11116, name="WhatsApp.Root.exe", titles=[])
    monkeypatch.setattr("core.appidentity.running", lambda _name: [fake_match])
    monkeypatch.setattr(wa, "is_whatsapp_match", lambda _m: True)

    def _control(pid: int, action: str) -> tuple[bool, bool, str]:
        calls.append(f"{pid}:{action}")
        if state.get("fail_control"):
            return False, False, "there is no active WhatsApp call window on screen"
        return True, True, f"{action} ok"

    monkeypatch.setattr(wa, "control_active_call", _control)

    assert wc.run({"mode": "cut"}).startswith(f"status={outcome.DONE} ")
    assert wc.run({"mode": "hangup"}).startswith(f"status={outcome.DONE} ")
    assert wc.run({"mode": "mute"}).startswith(f"status={outcome.DONE} ")
    assert wc.run({"mode": "unmute"}).startswith(f"status={outcome.DONE} ")
    assert wc.run({"mode": "share"}).startswith(f"status={outcome.DONE} ")
    assert calls == [
        "11116:end",
        "11116:end",
        "11116:mute",
        "11116:unmute",
        "11116:share_screen",
    ]

    # When no active call exists -> clean failure.
    state["fail_control"] = True
    assert wc.run({"mode": "end"}).startswith(f"status={outcome.FAILED} ")
    assert wc.run({"mode": "mute"}).startswith(f"status={outcome.FAILED} ")
    assert wc.run({"mode": "share_screen"}).startswith(f"status={outcome.FAILED} ")

    # Non-UIA environment -> clean failure without raising.
    state["uia"] = False
    assert wc.run({"mode": "end"}).startswith(f"status={outcome.FAILED} ")


def test_find_active_call_window_skips_huge_main_chat_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: never call _uia_window/descendants on the massive main chat window."""
    uia_called: list[int] = []
    # Main WinUI window + WebView2 main window (same full-screen area).
    monkeypatch.setattr(
        wa,
        "find_whatsapp_window_hwnds",
        lambda _pid: [
            (67400, "(88) WhatsApp", 1920 * 1140),
            (132604, "WhatsApp", 1920 * 1149),
        ],
    )

    def _no_uia(h: int):
        uia_called.append(h)
        return None

    monkeypatch.setattr(wa, "_uia_window", _no_uia)

    assert wa._find_active_call_window(11116) == (None, False)
    assert uia_called == []

    # When a smaller call popup window IS present, only THAT popup is inspected.
    popup_win = _FakeWin(
        _FakeRect(100, 100, 900, 700),
        buttons=[_FakeCtrl("End call", 780, 620, 860, 670)],
    )
    monkeypatch.setattr(
        wa,
        "find_whatsapp_window_hwnds",
        lambda _pid: [
            (99999, "WhatsApp", 800 * 600),
            (67400, "(88) WhatsApp", 1920 * 1140),
            (132604, "WhatsApp", 1920 * 1149),
        ],
    )

    def _attach(h: int):
        uia_called.append(h)
        return popup_win if h == 99999 else None

    monkeypatch.setattr(wa, "_uia_window", _attach)
    assert wa._find_active_call_window(11116) == (99999, True)
    assert uia_called == [99999]
