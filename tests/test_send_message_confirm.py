"""Unit tests for WhatsApp voice-only 3-tier business logic and focus safety."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from actions import send_message as sm
from core import confirm, outcome
from plugins import _whatsapp_core as wa


class _FakePlayer:
    def __init__(self) -> None:
        self.logs: list[str] = []
        self.spoken: list[str] = []

    def write_log(self, msg: str) -> None:
        self.logs.append(msg)

    def request_say(self, msg: str) -> None:
        self.spoken.append(msg)


class _FakeMatch:
    def __init__(self, pid: int, name: str = "WhatsApp.Root.exe", titles: list[str] | None = None):
        self.pid = pid
        self.name = name
        self.titles = list(titles) if titles is not None else []


@pytest.fixture(autouse=True)
def _isolate_whatsapp_state():
    """Ensure draft, active chat, and duplicate-send state never leak between tests."""
    with wa.state_lock:
        old_draft = wa.pending_draft
        old_chat = wa.active_chat
        old_sent = wa.last_sent
        wa.pending_draft = None
        wa.active_chat = None
        wa.last_sent = None
    yield
    with wa.state_lock:
        wa.pending_draft = old_draft
        wa.active_chat = old_chat
        wa.last_sent = old_sent


def _patch_desktop(monkeypatch: pytest.MonkeyPatch, pids: list[int] | None = None):
    """Patch pyautogui, time.sleep, launch/search/paste, appidentity, and screenview."""
    events: list[str] = []
    state: dict[str, Any] = {
        "pids": list(pids) if pids is not None else [],
        "focus_ok": True,
        "fg_pid": None,
        "children": {},
        "matches": None,  # optional explicit list[_FakeMatch]
        "box_reads": ["Hi", ""],  # pre-send non-empty, post-send empty
    }
    fake_pyautogui = SimpleNamespace(
        press=lambda key: events.append(f"press:{key}"),
        hotkey=lambda *keys: events.append(f"hotkey:{'+'.join(keys)}"),
        write=lambda text, **_kw: events.append(f"write:{text}"),
    )

    def _open(app: str) -> bool:
        events.append(f"open:{app}")
        if not state["pids"]:
            state["pids"] = [1001]
        return True

    def _trigger_launch() -> bool:
        events.append("launch:WhatsApp")
        if not state["pids"]:
            state["pids"] = [1001]
        return True

    def _running(app: str) -> list[_FakeMatch]:
        events.append(f"running:{app}")
        if state["matches"] is not None:
            return list(state["matches"])
        return [_FakeMatch(p) for p in state["pids"]]

    def _focus(m: _FakeMatch) -> bool:
        events.append(f"focus:{m.pid}")
        if state["focus_ok"]:
            if state["fg_pid"] is None or state["fg_pid"] != m.pid:
                state["fg_pid"] = m.pid
            return True
        return False

    def _fg_pid() -> int:
        return int(state["fg_pid"] or 0)

    def _allowed_pids(root_pid: int) -> set[int]:
        out = {int(root_pid)}
        out.update(state["children"].get(int(root_pid), ()))
        return out

    def _read_box() -> str | None:
        reads = state["box_reads"]
        if reads:
            return reads.pop(0)
        return ""

    monkeypatch.setattr(sm, "_PYAUTOGUI", True)
    monkeypatch.setattr(sm, "_PYPERCLIP", True)
    monkeypatch.setattr(sm, "_get_os", lambda: "windows")
    monkeypatch.setattr(sm, "pyautogui", fake_pyautogui)
    monkeypatch.setattr(sm.time, "sleep", lambda _s: None)
    monkeypatch.setattr(sm, "_open_app", _open)
    monkeypatch.setattr(sm, "_trigger_whatsapp_launch", _trigger_launch)
    monkeypatch.setattr(sm, "_search_in_app", lambda q: events.append(f"search:{q}"))
    monkeypatch.setattr(sm, "_paste_text", lambda t: events.append(f"paste:{t}"))
    monkeypatch.setattr(sm.appidentity, "running", _running)
    monkeypatch.setattr(sm.appidentity, "focus", _focus)
    monkeypatch.setattr(sm.screenview, "foreground_pid", _fg_pid)
    monkeypatch.setattr(sm, "_whatsapp_allowed_pids", _allowed_pids)
    monkeypatch.setattr(sm, "_read_focused_box_text", _read_box)
    monkeypatch.setattr(wa, "get_open_chat_name", lambda _pid: "")
    return events, state


def test_is_whatsapp_match_rejects_antigravity_and_browser_tabs() -> None:
    assert sm._is_whatsapp_match(_FakeMatch(9120, "WhatsApp.Root.exe", [])) is True
    assert sm._is_whatsapp_match(_FakeMatch(100, "WhatsApp.exe", ["WhatsApp"])) is True
    assert sm._is_whatsapp_match(_FakeMatch(200, "ApplicationFrameHost.exe", ["WhatsApp"])) is True
    assert (
        sm._is_whatsapp_match(
            _FakeMatch(23324, "Antigravity.exe", ["WhatsApp Tools Overview A..."])
        )
        is False
    )
    assert (
        sm._is_whatsapp_match(_FakeMatch(300, "chrome.exe", ["WhatsApp - Google Chrome"])) is False
    )
    assert (
        sm._is_whatsapp_match(
            _FakeMatch(400, "ApplicationFrameHost.exe", ["WhatsApp Tools Overview"])
        )
        is False
    )


def test_antigravity_title_only_match_is_never_focused_or_typed_into(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repro: WhatsApp.Root.exe has no HWND; Antigravity title contains 'WhatsApp'."""
    events, state = _patch_desktop(monkeypatch, pids=[])
    state["fg_pid"] = 23324
    state["matches"] = [
        _FakeMatch(9120, "WhatsApp.Root.exe", []),
        _FakeMatch(23324, "Antigravity.exe", ["WhatsApp Tools Overview A..."]),
    ]

    def _focus_only_real_window(m: _FakeMatch) -> bool:
        events.append(f"focus:{m.pid}:{m.name}")
        if m.pid == 9120:
            return False  # minimized/tray, no visible HWND
        state["fg_pid"] = m.pid
        return True

    # Launch wakes WhatsApp? Simulate failure to wake so we prove ZERO keystrokes hit Antigravity.
    monkeypatch.setattr(sm.appidentity, "focus", _focus_only_real_window)
    monkeypatch.setattr(sm, "_launch_and_focus_whatsapp", lambda: None)

    res = sm._draft_whatsapp("Sanju", "ഹായ്", player=_FakePlayer())

    assert res.startswith(f"status={outcome.FAILED} ")
    assert "focus:23324:Antigravity.exe" not in events
    assert "search:Sanju" not in events
    assert "paste:ഹായ്" not in events
    assert "press:enter" not in events


def test_webview2_child_pid_passes_foreground_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _events, state = _patch_desktop(monkeypatch, pids=[9120])
    state["children"][9120] = {20752, 664}
    state["fg_pid"] = 20752

    assert sm._is_whatsapp_foreground(9120) is True

    state["fg_pid"] = 23324  # Antigravity
    assert sm._is_whatsapp_foreground(9120) is False


def test_focus_lost_before_keystrokes_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    events, state = _patch_desktop(monkeypatch, pids=[2002])
    # First draft succeeds normally so we have an active chat & pending draft.
    sm._draft_whatsapp("Sanju", "Hi", player=_FakePlayer())
    events.clear()

    # Now steal focus to Antigravity immediately whenever foreground_pid() is checked.
    monkeypatch.setattr(sm.screenview, "foreground_pid", lambda: 23324)

    res_edit = sm.send_message(
        {"platform": "whatsapp", "mode": "edit", "message_text": "Edited"},
        player=_FakePlayer(),
    )
    res_cancel = sm.send_message({"platform": "whatsapp", "mode": "cancel"})
    assert res_edit.startswith(f"status={outcome.FAILED} ")
    assert res_cancel.startswith(f"status={outcome.FAILED} ")
    assert "search:Sanju" not in events
    assert "hotkey:ctrl+a" not in events
    assert "press:delete" not in events
    assert "paste:Edited" not in events
    assert "press:enter" not in events


def test_tier3_launch_timeout_fails_closed_with_zero_keystrokes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, state = _patch_desktop(monkeypatch, pids=[])
    now = [0.0]

    def _mono() -> float:
        now[0] += 3.0
        return now[0]

    monkeypatch.setattr(sm.time, "monotonic", _mono)
    monkeypatch.setattr(sm, "_focus_whatsapp_strict", lambda: None)

    res = sm._draft_whatsapp("Sanju", "Hi", player=_FakePlayer())
    assert res.startswith(f"status={outcome.FAILED} ")
    assert "launch:WhatsApp" in events
    assert "search:Sanju" not in events
    assert "paste:Hi" not in events
    assert "press:enter" not in events


def test_tier3_cold_launch_drafts_without_popup_or_send_enter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, _state = _patch_desktop(monkeypatch, pids=[])
    confirm_spy = MagicMock()
    monkeypatch.setattr(confirm, "request", confirm_spy)
    player = _FakePlayer()

    res = sm._draft_whatsapp("Sanju", "Hi", player=player)

    assert res.startswith("[AWAITING_VOICE_CONFIRMATION]")
    assert "tier=3" in res
    confirm_spy.assert_not_called()
    assert events == [
        "running:WhatsApp",
        "launch:WhatsApp",
        "running:WhatsApp",
        "focus:1001",
        "search:Sanju",
        "press:enter",  # opens chat only
        "paste:Hi",  # NO second press:enter to send
    ]
    assert len(player.spoken) == 1
    assert "Can I send that?" in player.spoken[0]
    assert "Do not mention any popup" in player.spoken[0]
    assert sm._get_pending_draft_receiver() == "Sanju"
    active = sm._get_live_active_chat()
    assert active is not None
    assert active.pid == 1001


def test_tier1_reuses_open_chat_after_confirm_without_reopen_or_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, _state = _patch_desktop(monkeypatch, pids=[2002])
    now = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])
    player = _FakePlayer()

    res1 = sm._draft_whatsapp("Sanju", "Hi", player=player)
    assert "tier=2" in res1
    assert "launch:WhatsApp" not in events
    assert "search:Sanju" in events

    now[0] = 103.0
    send_res = sm.send_message({"platform": "whatsapp", "mode": "confirm"})
    assert send_res.startswith(f"status={outcome.DONE} ")
    assert "verified=true" in send_res

    events.clear()
    now[0] = 120.0
    res2 = sm._draft_whatsapp("  sanju  ", "Are you free?", player=player)
    assert "tier=1" in res2
    assert events == [
        "running:WhatsApp",
        "focus:2002",
        "paste:Are you free?",
    ]
    assert "launch:WhatsApp" not in events
    assert "search:sanju" not in events
    assert "press:enter" not in events


def test_tier1_reuses_open_chat_after_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    events, _state = _patch_desktop(monkeypatch, pids=[2002])
    player = _FakePlayer()

    sm._draft_whatsapp("Sanju", "Hi", player=player)
    events.clear()

    cancel_res = sm.send_message({"platform": "whatsapp", "mode": "cancel"}, player=player)
    assert cancel_res.startswith(f"status={outcome.DONE} ")
    assert events == [
        "running:WhatsApp",
        "focus:2002",
        "hotkey:ctrl+a",
        "press:delete",
    ]

    events.clear()
    res2 = sm._draft_whatsapp("Sanju", "Hey again", player=player)
    assert "tier=1" in res2
    assert events == [
        "running:WhatsApp",
        "focus:2002",
        "paste:Hey again",
    ]


def test_tier2_switches_chat_without_reopening_whatsapp(monkeypatch: pytest.MonkeyPatch) -> None:
    events, _state = _patch_desktop(monkeypatch, pids=[2002])
    now = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])
    player = _FakePlayer()

    sm._draft_whatsapp("Sanju", "Hi", player=player)
    now[0] = 103.0
    sm.send_message({"platform": "whatsapp", "mode": "confirm"})

    events.clear()
    now[0] = 110.0
    res2 = sm._draft_whatsapp("Abhi", "Hello", player=player)
    assert "tier=2" in res2
    assert "launch:WhatsApp" not in events
    assert events == [
        "running:WhatsApp",
        "focus:2002",
        "search:Abhi",
        "press:enter",
        "paste:Hello",
    ]


def test_pid_change_invalidates_active_chat_and_pending_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, state = _patch_desktop(monkeypatch, pids=[2002])
    now = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])
    player = _FakePlayer()

    sm._draft_whatsapp("Sanju", "Hi", player=player)
    now[0] = 103.0

    state["pids"] = [3003]
    events.clear()
    confirm_res = sm.send_message({"platform": "whatsapp", "mode": "confirm"})
    assert confirm_res.startswith(f"status={outcome.FAILED} ")
    assert "press:enter" not in events
    assert sm._get_live_active_chat() is None
    assert sm._get_live_draft() is None

    events.clear()
    res2 = sm._draft_whatsapp("Sanju", "Hi again", player=player)
    assert "tier=2" in res2
    assert "search:Sanju" in events
    assert "launch:WhatsApp" not in events


def test_active_chat_ttl_expiry_forces_tier2_research(monkeypatch: pytest.MonkeyPatch) -> None:
    events, _state = _patch_desktop(monkeypatch, pids=[2002])
    now = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])
    player = _FakePlayer()

    sm._draft_whatsapp("Sanju", "Hi", player=player)
    now[0] = 103.0
    sm.send_message({"platform": "whatsapp", "mode": "confirm"})

    events.clear()
    now[0] = 103.0 + sm._ACTIVE_CHAT_TTL_SECONDS + 1.0
    res2 = sm._draft_whatsapp("Sanju", "Still there?", player=player)
    assert "tier=2" in res2
    assert "search:Sanju" in events
    assert "launch:WhatsApp" not in events


def test_omitted_receiver_reuses_active_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    events, _state = _patch_desktop(monkeypatch, pids=[2002])
    now = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])
    thread_spy = MagicMock()
    monkeypatch.setattr(sm.threading, "Thread", thread_spy)
    player = _FakePlayer()

    sm._draft_whatsapp("Sanju", "Hi", player=player)
    now[0] = 103.0
    sm.send_message({"platform": "whatsapp", "mode": "confirm"})

    events.clear()
    now[0] = 120.0
    res = sm.send_message(
        {"platform": "whatsapp", "message_text": "On my way"},
        player=player,
    )
    assert res.startswith(f"status={outcome.STARTED} ")
    thread_spy.assert_called_once()
    call_args = thread_spy.call_args.kwargs["args"]
    assert call_args[2] == "Sanju"
    assert call_args[3] == "On my way"


def test_same_receiver_send_while_draft_pending_auto_edits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, _state = _patch_desktop(monkeypatch, pids=[2002])
    now = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])
    player = _FakePlayer()

    sm._draft_whatsapp("Sanju", "Hi", player=player)
    events.clear()
    now[0] = 105.0

    res = sm.send_message(
        {"platform": "whatsapp", "receiver": "sanju", "message_text": "Hey Sanju!"},
        player=player,
    )
    assert res.startswith("[AWAITING_VOICE_CONFIRMATION]")
    assert events == [
        "running:WhatsApp",
        "focus:2002",
        "hotkey:ctrl+a",
        "press:delete",
        "paste:Hey Sanju!",
    ]
    assert "press:enter" not in events
    assert wa.pending_draft is not None
    assert wa.pending_draft.message == "Hey Sanju!"
    assert wa.pending_draft.created_at == 105.0
    assert "Updated. Can I send that?" in player.spoken[-1]


def test_different_receiver_send_while_draft_pending_asks_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, _state = _patch_desktop(monkeypatch, pids=[2002])
    thread_spy = MagicMock()
    monkeypatch.setattr(sm.threading, "Thread", thread_spy)
    player = _FakePlayer()

    sm._draft_whatsapp("Sanju", "Hi", player=player)
    events.clear()

    res = sm.send_message(
        {"receiver": "Bob", "message_text": "Hello", "platform": "whatsapp"},
        player=player,
    )
    assert res.startswith(f"status={outcome.ASK} ")
    assert "Sanju" in res
    thread_spy.assert_not_called()
    assert events == []


def test_confirm_too_soon_refuses_and_keeps_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    events, _state = _patch_desktop(monkeypatch, pids=[2002])
    now = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])

    sm._draft_whatsapp("Sanju", "Hi", player=_FakePlayer())
    now[0] = 100.2
    res = sm.send_message({"platform": "whatsapp", "mode": "confirm"})

    assert res.startswith(f"status={outcome.ASK} ")
    assert events.count("press:enter") == 1  # chat open only
    assert sm._get_pending_draft_receiver() == "Sanju"


def test_double_confirm_is_idempotent_never_sends_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    events, _state = _patch_desktop(monkeypatch, pids=[2002])
    now = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])

    sm._draft_whatsapp("Sanju", "Hi", player=_FakePlayer())
    events.clear()
    now[0] = 103.0

    first = sm.send_message({"platform": "whatsapp", "mode": "confirm"})
    second = sm.send_message({"platform": "whatsapp", "mode": "confirm"})

    assert first.startswith(f"status={outcome.DONE} ")
    assert second.startswith(f"status={outcome.FAILED} ")
    assert events.count("press:enter") == 1


def test_send_not_sent_when_draft_remains_in_box_and_restores_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, state = _patch_desktop(monkeypatch, pids=[2002])
    now = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])

    sm._draft_whatsapp("Sanju", "Hi", player=_FakePlayer())
    events.clear()
    now[0] = 103.0
    # Pre-send sees "Hi"; both post-send retries still see "Hi".
    state["box_reads"] = ["Hi", "Hi", "Hi"]

    res = sm.send_message({"platform": "whatsapp", "mode": "confirm"})
    assert res.startswith(f"status={outcome.FAILED} ")
    assert "still in the WhatsApp message box" in res
    assert events.count("press:enter") == 1
    assert sm._get_pending_draft_receiver() == "Sanju"


def test_send_retries_post_probe_for_slow_ui_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    events, state = _patch_desktop(monkeypatch, pids=[2002])
    now = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])

    sm._draft_whatsapp("Sanju", "Hi", player=_FakePlayer())
    events.clear()
    now[0] = 103.0
    # First post-send check still sees "Hi", second retry sees empty "".
    state["box_reads"] = ["Hi", "Hi", ""]

    res = sm.send_message({"platform": "whatsapp", "mode": "confirm"})
    assert res.startswith(f"status={outcome.DONE} ")
    assert "verified=true" in res
    assert events.count("press:enter") == 1


def test_send_aborts_if_box_empty_before_enter(monkeypatch: pytest.MonkeyPatch) -> None:
    events, state = _patch_desktop(monkeypatch, pids=[2002])
    now = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])

    sm._draft_whatsapp("Sanju", "Hi", player=_FakePlayer())
    events.clear()
    now[0] = 103.0
    state["box_reads"] = [""]

    res = sm.send_message({"platform": "whatsapp", "mode": "confirm"})
    assert res.startswith(f"status={outcome.FAILED} ")
    assert "press:enter" not in events


def test_send_aborts_if_wrong_large_element_focused(monkeypatch: pytest.MonkeyPatch) -> None:
    events, state = _patch_desktop(monkeypatch, pids=[2002])
    now = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])

    sm._draft_whatsapp("Sanju", "Hi", player=_FakePlayer())
    events.clear()
    now[0] = 103.0
    state["box_reads"] = ["x" * 200]

    res = sm.send_message({"platform": "whatsapp", "mode": "confirm"})
    assert res.startswith(f"status={outcome.FAILED} ")
    assert "press:enter" not in events


def test_send_returns_unverified_when_clipboard_probe_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _events, state = _patch_desktop(monkeypatch, pids=[2002])
    now = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])

    sm._draft_whatsapp("Sanju", "Hi", player=_FakePlayer())
    now[0] = 103.0
    state["box_reads"] = [None, None]

    res = sm.send_message({"platform": "whatsapp", "mode": "confirm"})
    assert res.startswith(f"status={outcome.UNVERIFIED} ")


def test_send_stays_unverified_when_pre_read_fails_but_post_read_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, state = _patch_desktop(monkeypatch, pids=[2002])
    now = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])

    sm._draft_whatsapp("Sanju", "Hi", player=_FakePlayer())
    events.clear()
    now[0] = 103.0
    # The pre-read is unavailable; an empty post-read alone cannot prove a send.
    state["box_reads"] = [None, ""]

    res = sm.send_message({"platform": "whatsapp", "mode": "confirm"})
    assert res.startswith(f"status={outcome.UNVERIFIED} ")
    assert "verified=true" not in res
    assert events.count("press:enter") == 1


def test_read_focused_box_text_sentinel_and_clipboard_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clip = {"val": "original clipboard"}
    fake_clip = SimpleNamespace(
        paste=lambda: clip["val"],
        copy=lambda v: clip.__setitem__("val", v),
    )
    hotkeys: list[tuple[str, ...]] = []
    fake_gui = SimpleNamespace(
        hotkey=lambda *keys: hotkeys.append(keys),
    )
    monkeypatch.setattr(sm, "_PYPERCLIP", True)
    monkeypatch.setattr(sm, "_PYAUTOGUI", True)
    monkeypatch.setattr(sm, "_get_os", lambda: "windows")
    monkeypatch.setattr(sm, "pyperclip", fake_clip)
    monkeypatch.setattr(sm, "pyautogui", fake_gui)
    monkeypatch.setattr(sm.time, "sleep", lambda _s: None)

    # Empty box: Ctrl+C leaves the sentinel untouched -> returns "" and restores clipboard.
    assert sm._read_focused_box_text() == ""
    assert clip["val"] == "original clipboard"
    assert hotkeys == [("ctrl", "a"), ("ctrl", "c")]

    # Non-empty box: Ctrl+C overwrites clipboard with box text -> returns it and restores.
    hotkeys.clear()

    def _hotkey_copy(*keys: str) -> None:
        hotkeys.append(keys)
        if keys == ("ctrl", "c"):
            clip["val"] = "ഹായ്"

    fake_gui_copy = SimpleNamespace(hotkey=_hotkey_copy)
    monkeypatch.setattr(sm, "pyautogui", fake_gui_copy)
    assert sm._read_focused_box_text() == "ഹായ്"
    assert clip["val"] == "original clipboard"


def test_duplicate_send_guard_blocks_identical_message_within_15s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events, _state = _patch_desktop(monkeypatch, pids=[2002])
    now = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: now[0])
    player = _FakePlayer()

    sm._draft_whatsapp("Sanju", "Hi", player=player)
    now[0] = 103.0
    sm.send_message({"platform": "whatsapp", "mode": "confirm"})

    events.clear()
    now[0] = 108.0
    dup = sm._draft_whatsapp("Sanju", "Hi", player=player)
    assert dup.startswith(f"status={outcome.ASK} ")
    assert events == []

    now[0] = 103.0 + sm._DUPLICATE_SEND_WINDOW_SECONDS + 1.0
    ok = sm._draft_whatsapp("Sanju", "Hi", player=player)
    assert ok.startswith("[AWAITING_VOICE_CONFIRMATION]")
    assert "tier=1" in ok


def test_refocus_failure_does_not_press_enter_or_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    events, state = _patch_desktop(monkeypatch, pids=[2002])
    state["focus_ok"] = False

    res, pid = sm._refocus_and_send("WhatsApp", "Sanju")
    assert res.startswith(f"status={outcome.FAILED} ")
    assert pid is None
    assert "press:enter" not in events

    with wa.state_lock:
        wa.pending_draft = wa.PendingWhatsAppDraft(
            receiver="Sanju",
            receiver_key="sanju",
            message="Hi",
            message_hash=sm._message_hash("Hi"),
            pid=2002,
            created_at=100.0,
        )
    events.clear()
    res_cancel = sm.send_message({"platform": "whatsapp", "mode": "cancel"})
    assert res_cancel.startswith(f"status={outcome.FAILED} ")
    assert "hotkey:ctrl+a" not in events
    assert "press:delete" not in events


def test_ui_lock_busy_returns_ask_without_interleaving(monkeypatch: pytest.MonkeyPatch) -> None:
    events, _state = _patch_desktop(monkeypatch, pids=[2002])
    assert sm._ui_lock.acquire(blocking=False)
    try:
        res = sm._draft_whatsapp("Sanju", "Hi", player=_FakePlayer())
        assert res.startswith(f"status={outcome.ASK} ")
        assert events == []
    finally:
        sm._ui_lock.release()


def test_multiline_refused_without_pyperclip(monkeypatch: pytest.MonkeyPatch) -> None:
    events, _state = _patch_desktop(monkeypatch, pids=[2002])
    monkeypatch.setattr(sm, "_PYPERCLIP", False)

    res = sm._draft_whatsapp("Sanju", "Line 1\nLine 2", player=_FakePlayer())
    assert res.startswith(f"status={outcome.FAILED} ")
    assert "pyperclip" in res.lower()
    assert events == []


def test_status_mode_is_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    events, _state = _patch_desktop(monkeypatch, pids=[2002])
    player = _FakePlayer()

    empty_status = sm.send_message({"platform": "whatsapp", "mode": "status"})
    assert empty_status.startswith(f"status={outcome.DONE} ")
    assert "no pending draft" in empty_status
    assert events == []

    sm._draft_whatsapp("Sanju", "Hi", player=player)
    events.clear()
    live_status = sm.send_message({"platform": "whatsapp", "mode": "status"})
    assert live_status.startswith(f"status={outcome.DONE} ")
    assert "Sanju" in live_status
    assert events == []


def test_invalid_mode_fails_cleanly() -> None:
    res = sm.send_message({"platform": "whatsapp", "mode": "force"})
    assert res.startswith(f"status={outcome.FAILED} ")


def test_non_whatsapp_keeps_direct_desktop_send(monkeypatch: pytest.MonkeyPatch) -> None:
    events, _state = _patch_desktop(monkeypatch, pids=[])
    res = sm._resolve_platform("telegram")("Sanju", "Hi")

    assert res.startswith(f"status={outcome.UNVERIFIED} ")
    assert events == [
        "open:Telegram",
        "search:Sanju",
        "press:enter",
        "paste:Hi",
        "press:enter",
    ]
