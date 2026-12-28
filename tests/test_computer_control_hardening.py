"""Focused mocked unit tests for PR 1 computer-control security hardening."""

from __future__ import annotations

import ctypes
import subprocess
import sys
import types as pytypes
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import pytest
from PIL import Image

from actions import computer_control, screen_processor
from core import runtime_log, screen_redact, screenact, screenview


def _patch_screenact_basics(
    monkeypatch: pytest.MonkeyPatch,
    *,
    self_focus: bool = False,
    self_hit: bool = False,
) -> tuple[list[tuple[Any, ...]], SimpleNamespace]:
    calls: list[tuple[Any, ...]] = []

    class FailSafeException(Exception):
        pass

    fake_pg = SimpleNamespace(
        position=lambda: (200, 200),
        size=lambda: (1920, 1080),
        moveTo=lambda x, y, duration=0.0: calls.append(("moveTo", x, y, duration)),
        click=lambda button="left", clicks=1, interval=0.0: calls.append(
            ("click", button, clicks, interval)
        ),
        press=lambda key: calls.append(("press", key)),
        hotkey=lambda *keys: calls.append(("hotkey", keys)),
        write=lambda text, interval=0.0: calls.append(("write", text, interval)),
        FailSafeException=FailSafeException,
        failSafeCheck=lambda: None,
    )
    monkeypatch.setattr(screenact, "_HAS_PYAUTOGUI", True)
    monkeypatch.setattr(screenact, "pyautogui", fake_pg)
    monkeypatch.setattr(screenact, "_permitted", lambda: (True, ""))
    monkeypatch.setattr(screenact, "_on_screen", lambda _x, _y: True)
    monkeypatch.setattr(screenact, "_lands_on_self", lambda _x, _y: self_hit)
    monkeypatch.setattr(screenact, "_self_has_keyboard", lambda: self_focus)
    monkeypatch.setattr(screenact.time, "sleep", lambda _s: None)
    return calls, fake_pg


def _make_element(
    *,
    eid: int = 1,
    role: str = screenview.ROLE_EDIT,
    name: str = "Field",
    value: str = "",
    left: int = 100,
    top: int = 100,
    width: int = 120,
    height: int = 32,
    enabled: bool = True,
    protected: bool = False,
) -> screenview.Element:
    return screenview.Element(
        eid=eid,
        role=role,
        name=name,
        value=value,
        left=left,
        top=top,
        width=width,
        height=height,
        enabled=enabled,
        protected=protected,
    )


# ---------------------------------------------------------------------------
# 1. _focus_window injection safety
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "payload",
    [
        'Notepad"); Start-Process calc #',
        'Finder" to true; do shell script "id',
        "$(whoami)",
    ],
)
def test_focus_window_routes_injection_payload_through_screenact(
    monkeypatch: pytest.MonkeyPatch,
    payload: str,
) -> None:
    seen: list[str] = []

    def _fake_focus_app(name: str) -> screenact.Act:
        seen.append(name)
        return screenact.Act(ok=True, action="focus_app", target=name, detail="window raised")

    monkeypatch.setattr(screenact, "focus_app", _fake_focus_app)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("subprocess must not run")),
    )

    assert not hasattr(computer_control, "subprocess")
    result = computer_control.computer_control({"action": "focus_window", "title": payload})
    assert seen == [payload]
    assert "status=unverified" in result
    assert "action=computer_control.focus_app" in result


def test_focus_window_empty_and_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    empty_res = computer_control.computer_control({"action": "focus_window", "title": "   "})
    assert "status=failed" in empty_res

    monkeypatch.setattr(
        screenact,
        "focus_app",
        lambda name: screenact.Act(ok=False, action="focus_app", target=name, error="not running"),
    )
    fail_res = computer_control.computer_control({"action": "focus_window", "title": "MissingApp"})
    assert "status=failed" in fail_res
    assert "not running" in fail_res


def test_close_app_does_not_log_raw_query_text(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_query = "CloseAppSecretValue-98765"
    matches = [
        SimpleNamespace(label="Discord", score=100, is_self=False),
        SimpleNamespace(label="DiscordCanary", score=60, is_self=False),
    ]
    monkeypatch.setattr(computer_control.appidentity, "_PSUTIL", True)
    monkeypatch.setattr(computer_control.appidentity, "running", lambda *_a, **_kw: matches)
    monkeypatch.setattr(computer_control.appidentity, "request_close", lambda _m: (True, ""))

    res = computer_control.computer_control({"action": "close_app", "text": secret_query})
    captured = capsys.readouterr().out
    assert "status=done" in res
    assert "-> Discord" in captured
    assert "DiscordCanary" in captured
    assert secret_query not in captured
    assert "98765" not in captured


# ---------------------------------------------------------------------------
# 2. Log & return-string scrubbing + Luhn detection
# ---------------------------------------------------------------------------
def test_luhn_detection_and_redaction() -> None:
    visa_plain = "4111111111111111"
    visa_spaced = "4111 1111 1111 1111"
    visa_dashed = "4111-1111-1111-1111"
    amex_valid = "378282246310005"
    invalid_luhn = "4111111111111112"
    all_zeros = "0000000000000000"

    assert runtime_log.is_luhn_number(visa_plain) is True
    assert runtime_log.is_luhn_number(amex_valid) is True
    assert runtime_log.is_luhn_number(invalid_luhn) is False
    assert runtime_log.is_luhn_number(all_zeros) is False
    assert runtime_log.is_luhn_number("12345") is False

    assert runtime_log.contains_luhn_card(visa_spaced) is True
    assert runtime_log.contains_luhn_card(f"card={visa_dashed}") is True
    assert runtime_log.contains_luhn_card(invalid_luhn) is False
    assert runtime_log.contains_luhn_card(all_zeros) is False

    redacted = runtime_log.redact_luhn_cards(f"pay {visa_dashed} and {amex_valid}")
    assert redacted == "pay [REDACTED_CARD] and [REDACTED_CARD]"
    assert "4111" not in redacted
    assert "3782" not in redacted
    assert "1111" not in redacted
    assert "0005" not in redacted

    assert runtime_log.redact_luhn_cards(f"ref {invalid_luhn}") == f"ref {invalid_luhn}"


def test_describe_redacted_text_and_scrub_action_params() -> None:
    api_key = "AIzaSy" + ("AbCdEf12" * 4)
    card = "4111-1111-1111-1111"

    assert runtime_log.describe_redacted_text("") == "[typed 0 chars: empty]"
    assert runtime_log.describe_redacted_text("hello world") == "[typed 11 chars: text]"
    assert runtime_log.describe_redacted_text("123456") == "[typed 6 chars: digits]"
    assert runtime_log.describe_redacted_text("a\nb") == "[typed 3 chars: multiline]"
    assert runtime_log.describe_redacted_text(card) == f"[typed {len(card)} chars: card]"
    assert runtime_log.describe_redacted_text(api_key) == f"[typed {len(api_key)} chars: secret]"

    scrubbed = runtime_log.scrub_action_params(
        {
            "action": "type",
            "text": card,
            "password": "SuperSecretPassword!99",
            "keys": "ctrl+s",
            "title": f"Vault {card}",
            "unknown_extra": "should-never-appear",
        }
    )
    assert scrubbed["action"] == "type"
    assert scrubbed["text"] == f"[typed {len(card)} chars: card]"
    assert scrubbed["password"] == "[typed 22 chars: text]"
    assert scrubbed["keys"] == "ctrl+s"
    assert scrubbed["title"] == "Vault [REDACTED_CARD]"
    assert scrubbed["unknown_extra"] == "[typed 19 chars: redacted]"
    rendered = str(scrubbed)
    for leak in (card, "4111", "SuperSecretPassword", "should-never-appear"):
        assert leak not in rendered


def test_logs_and_returns_never_leak_typed_text_or_secrets(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_screenact_basics(monkeypatch)
    monkeypatch.setattr(screenact, "_deliver_text", lambda _text: ("unicode input", ""))
    monkeypatch.setattr(screenact, "_paste", lambda _text: None)

    secrets = [
        ("ordinary phrase 42", "text"),
        ("CorrectHorseBatteryStaple!", "text"),
        ("4111-1111-1111-1111", "card"),
    ]
    for action in ("type", "smart_type", "paste"):
        for value, kind in secrets:
            res = computer_control.computer_control({"action": action, "text": value})
            captured = capsys.readouterr().out
            expected = f"[typed {len(value)} chars: {kind}]"
            assert "status=unverified" in res
            assert expected in res
            assert expected in captured
            assert value not in res
            assert value not in captured
            # Also verify tails do not survive
            assert value[-6:] not in res
            assert value[-6:] not in captured

    # Direct screenact.type_text caller must also receive a scrubbed detail.
    direct = screenact.type_text("my-direct-secret-value")
    assert direct.ok is True
    assert direct.detail == "[typed 22 chars: text] (unicode input)"
    assert "my-direct-secret-value" not in direct.detail

    # random_data(type='password') must not print generated password to stdout.
    pw = computer_control.computer_control({"action": "random_data", "type": "password"})
    out = capsys.readouterr().out
    assert pw
    assert pw not in out
    assert f"[typed {len(pw)} chars:" in out

    # user_data fallback must not print generated value to stdout.
    monkeypatch.setattr(computer_control, "_user_profile", lambda: {})
    fallback_val = computer_control.computer_control({"action": "user_data", "field": "password"})
    out2 = capsys.readouterr().out
    assert fallback_val
    assert fallback_val not in out2
    assert f"[typed {len(fallback_val)} chars:" in out2


# ---------------------------------------------------------------------------
# 3. Routing type, smart_type, hotkey, press, paste, clear_field via screenact
# ---------------------------------------------------------------------------
def test_input_actions_route_through_screenact(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_screenact_basics(monkeypatch)
    events: list[tuple[Any, ...]] = []

    def _fake_type_text(
        text: str,
        *,
        target: screenact.Target | None = None,
        clear_first: bool = False,
    ) -> screenact.Act:
        events.append(("type_text", text, target, clear_first))
        return screenact.Act(
            ok=True,
            action="type",
            detail=f"{runtime_log.describe_redacted_text(text)} (unicode input)",
        )

    def _fake_press(keys: str, *, presses: int = 1) -> screenact.Act:
        events.append(("press", keys, presses))
        return screenact.Act(ok=True, action="press", target=keys, detail=keys)

    def _fake_paste(text: str) -> str | None:
        events.append(("paste", text))
        return None

    monkeypatch.setattr(screenact, "type_text", _fake_type_text)
    monkeypatch.setattr(screenact, "press", _fake_press)
    monkeypatch.setattr(screenact, "_paste", _fake_paste)

    assert "status=unverified" in computer_control.computer_control(
        {"action": "type", "text": "hello"}
    )
    assert "status=unverified" in computer_control.computer_control(
        {"action": "smart_type", "text": "world", "clear_first": True, "x": 50, "y": 60}
    )
    assert "status=unverified" in computer_control.computer_control(
        {"action": "hotkey", "keys": "ctrl+shift+n"}
    )
    assert "status=unverified" in computer_control.computer_control(
        {"action": "hotkey", "keys": ["ctrl", "c"]}
    )
    assert "status=failed" in computer_control.computer_control({"action": "hotkey", "keys": 123})
    assert "status=unverified" in computer_control.computer_control(
        {"action": "press", "key": "enter"}
    )
    assert "status=unverified" in computer_control.computer_control(
        {"action": "paste", "text": "clip-secret"}
    )
    assert "status=unverified" in computer_control.computer_control({"action": "paste", "text": ""})

    assert events[0] == ("type_text", "hello", None, False)
    assert events[1][0] == "type_text"
    assert events[1][1] == "world"
    assert isinstance(events[1][2], screenact.Point)
    assert (events[1][2].x, events[1][2].y) == (50, 60)
    assert events[1][3] is True
    assert events[2] == ("press", "ctrl+shift+n", 1)
    assert events[3] == ("press", "ctrl+c", 1)
    assert events[4] == ("press", "enter", 1)
    assert events[5] == ("paste", "clip-secret")
    assert len(events) == 6


def test_paste_saves_and_restores_clipboard_and_blocks_self_focus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, _ = _patch_screenact_basics(monkeypatch, self_focus=False)
    clipboard_state = {"text": "ORIGINAL_CLIP"}
    clip_ops: list[tuple[str, str]] = []

    def _copy(val: str) -> None:
        clip_ops.append(("copy", val))
        clipboard_state["text"] = val

    fake_clip = SimpleNamespace(paste=lambda: clipboard_state["text"], copy=_copy)
    monkeypatch.setattr(screenact, "_HAS_PYPERCLIP", True)
    monkeypatch.setattr(screenact, "pyperclip", fake_clip)
    monkeypatch.setattr(screenact, "_OS", "windows")

    res = computer_control.computer_control({"action": "paste", "text": "TEMP_VALUE"})
    assert "status=unverified" in res
    assert "TEMP_VALUE" not in res
    assert clipboard_state["text"] == "ORIGINAL_CLIP"
    assert clip_ops == [("copy", "TEMP_VALUE"), ("copy", "ORIGINAL_CLIP")]
    assert ("hotkey", ("ctrl", "v")) in calls

    # When self has keyboard, paste must refuse without touching clipboard.
    clip_ops.clear()
    calls.clear()
    monkeypatch.setattr(screenact, "_self_has_keyboard", lambda: True)
    blocked = computer_control.computer_control({"action": "paste", "text": "NOPE"})
    assert "status=failed" in blocked
    assert screenact.SELF_FOCUS in blocked
    assert clip_ops == []
    assert calls == []


def test_clear_field_self_focus_guard_protected_and_ctrl_a_abort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, _ = _patch_screenact_basics(monkeypatch, self_focus=True)
    res_self = computer_control.computer_control({"action": "clear_field"})
    assert "status=failed" in res_self
    assert screenact.SELF_FOCUS in res_self
    assert calls == []

    # Protected element target must be refused without clicking or pressing keys.
    secret_el = _make_element(name="Password", protected=True)
    res_prot = computer_control._clear_field(target=secret_el)
    assert "status=failed" in res_prot
    assert "password" in res_prot.lower()
    assert calls == []

    # Non-self focus: sends ctrl+a and delete.
    monkeypatch.setattr(screenact, "_self_has_keyboard", lambda: False)
    res_ok = computer_control.computer_control({"action": "clear_field"})
    assert "status=unverified" in res_ok
    assert calls == [("hotkey", ("ctrl", "a")), ("press", "delete")]

    # If ctrl+a fails, delete must NOT be sent.
    pressed: list[str] = []

    def _fail_ctrl_a(keys: str, *, presses: int = 1) -> screenact.Act:
        del presses
        pressed.append(keys)
        return screenact.Act(ok=False, action="press", target=keys, error="focus lost")

    monkeypatch.setattr(screenact, "press", _fail_ctrl_a)
    res_abort = computer_control._clear_field()
    assert "status=failed" in res_abort
    assert pressed == ["ctrl+a"]


# ---------------------------------------------------------------------------
# 4. _type_windows 1-char SendInput, surrogate pair, OUR_TAG, cap & fallback
# ---------------------------------------------------------------------------
def _install_fake_sendinput(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[list[dict[str, int]]], list[float]]:
    sent_calls: list[list[dict[str, int]]] = []
    sleeps: list[float] = []

    def _send_input(n: int, array: Any, cb_size: int) -> int:
        assert n == len(array)
        assert cb_size > 0
        records: list[dict[str, int]] = []
        for idx in range(n):
            ki = array[idx].ki
            records.append(
                {
                    "type": int(array[idx].type),
                    "wVk": int(ki.wVk),
                    "wScan": int(ki.wScan),
                    "dwFlags": int(ki.dwFlags),
                    "dwExtraInfo": int(ki.dwExtraInfo),
                }
            )
        sent_calls.append(records)
        return n

    fake_user32 = SimpleNamespace(SendInput=_send_input)
    monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: fake_user32, raising=False)
    monkeypatch.setattr(screenact.time, "sleep", lambda s: sleeps.append(s))
    return sent_calls, sleeps


def test_type_windows_single_char_surrogate_pair_tag_and_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent_calls, sleeps = _install_fake_sendinput(monkeypatch)
    err = screenact._type_windows("A\n\t😀")
    assert err is None
    assert len(sent_calls) == 4

    # 'A' -> 2 Unicode records (down, up)
    assert len(sent_calls[0]) == 2
    assert sent_calls[0][0]["wScan"] == ord("A")
    assert sent_calls[0][0]["dwFlags"] == 0x0004
    assert sent_calls[0][1]["dwFlags"] == (0x0004 | 0x0002)

    # '\n' -> VK_RETURN down/up
    assert len(sent_calls[1]) == 2
    assert sent_calls[1][0]["wVk"] == 0x0D
    assert sent_calls[1][1]["dwFlags"] == 0x0002

    # '\t' -> VK_TAB down/up
    assert len(sent_calls[2]) == 2
    assert sent_calls[2][0]["wVk"] == 0x09

    # '😀' -> surrogate pair kept together in 1 single SendInput call of 4 records
    assert len(sent_calls[3]) == 4
    emoji_units = [int.from_bytes("😀".encode("utf-16-le")[i : i + 2], "little") for i in (0, 2)]
    assert [r["wScan"] for r in sent_calls[3]] == [
        emoji_units[0],
        emoji_units[0],
        emoji_units[1],
        emoji_units[1],
    ]

    # Every record carries OUR_TAG.
    for call in sent_calls:
        for rec in call:
            assert rec["dwExtraInfo"] == screenact.OUR_TAG
            assert rec["dwExtraInfo"] != 0

    # TYPE_GAP_S between characters (3 gaps for 4 characters).
    assert sleeps == [screenact.TYPE_GAP_S] * 3


def test_type_windows_cap_and_deliver_text_secret_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent_calls, _ = _install_fake_sendinput(monkeypatch)
    long_text = "x" * (screenact.MAX_SENDINPUT_CHARS + 1)
    err = screenact._type_windows(long_text)
    assert err is not None
    assert "exceeds SendInput cap" in err
    assert sent_calls == []

    # Long non-secret text falls back to _paste.
    pasted: list[str] = []

    def _fake_paste(txt: str) -> str | None:
        pasted.append(txt)
        return None

    monkeypatch.setattr(screenact, "_OS", "windows")
    monkeypatch.setattr(screenact, "_paste", _fake_paste)
    how, deliver_err = screenact._deliver_text(long_text)
    assert (how, deliver_err) == ("clipboard", "")
    assert pasted == [long_text]

    # Long secret/card text must NOT fall back to clipboard or pyautogui.write.
    pasted.clear()
    calls, _ = _patch_screenact_basics(monkeypatch)
    secret_long = "4111-1111-1111-1111 " + ("y" * screenact.MAX_SENDINPUT_CHARS)
    how_s, err_s = screenact._deliver_text(secret_long)
    assert how_s == ""
    assert "clipboard" in err_s.lower()
    assert pasted == []
    assert calls == []
    assert "4111" not in err_s


def test_type_linux_timeout_does_not_leak_text(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "linux-typed-secret-999"
    monkeypatch.setattr("shutil.which", lambda _name: "/usr/bin/xdotool")

    def _timeout(*_a: Any, **_kw: Any) -> None:
        raise subprocess.TimeoutExpired(cmd=["xdotool", "type", "--", secret], timeout=1.0)

    monkeypatch.setattr(subprocess, "run", _timeout)
    err = screenact._type_linux(secret)
    assert err == "xdotool timed out"
    assert secret not in err


# ---------------------------------------------------------------------------
# 5. screen_redact mapping, z-order occlusion, fallback & capture wiring
# ---------------------------------------------------------------------------
def test_screen_redact_map_rect_dpi_and_monitor_offset() -> None:
    # Secondary monitor to the left with negative offset and 1.5x DPI.
    monitor = {"left": -1920, "top": 0, "width": 1920, "height": 1080}
    box = screen_redact.map_rect_to_image((-1500, 100, 400, 300), monitor, 1.5, (2880, 1620))
    assert box == (630, 150, 1230, 600)

    # Fractional rounding uses floor on min edge and ceil on max edge.
    box_frac = screen_redact.map_rect_to_image((1, 1, 2, 2), {"left": 0, "top": 0}, 1.5, (100, 100))
    assert box_frac == (1, 1, 5, 5)

    # Off-monitor rect returns None; partial overlap clips cleanly.
    assert screen_redact.map_rect_to_image((5000, 0, 100, 100), monitor, 1.0, (1920, 1080)) is None
    clipped = screen_redact.map_rect_to_image((-2000, -10, 200, 50), monitor, 1.0, (1920, 1080))
    assert clipped == (0, 0, 120, 40)


def test_screen_redact_z_order_occlusion_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(screenview, "is_own_pid", lambda pid: pid == 42)

    # Case 1: Opaque foreground app completely covers Bitwarden -> nothing redacted.
    covered = [
        (100, "notepad.exe", "Notes", (0, 0, 800, 600), True),
        (200, "Bitwarden.exe", "Bitwarden", (100, 100, 300, 300), True),
    ]
    assert screen_redact.visible_sensitive_rects(covered) == []

    # Case 2: Opaque foreground app partially covers Bitwarden -> only visible strips remain.
    partial = [
        (100, "notepad.exe", "Notes", (0, 0, 200, 600), True),
        (200, "Bitwarden.exe", "Bitwarden", (100, 100, 300, 300), True),
    ]
    assert screen_redact.visible_sensitive_rects(partial) == [(200, 100, 200, 300)]

    # Case 3: Layered/non-opaque overlay above own window does NOT hide it.
    layered = [
        (300, "overlay.exe", "Toast", (0, 0, 800, 600), False),
        (42, "python.exe", "JARVIS", (50, 60, 100, 80), True),
    ]
    assert screen_redact.visible_sensitive_rects(layered) == [(50, 60, 100, 80)]

    # Case 4: Enumeration failure falls back to screenview.own_window_rects() without crashing.
    monkeypatch.setattr(screen_redact, "_enumerate_windows_front_to_back", lambda: None)
    monkeypatch.setattr(screenview, "own_window_rects", lambda: [(10, 20, 30, 40)])
    assert screen_redact.sensitive_rects() == [(10, 20, 30, 40)]

    # Case 5: Both failing still returns [] cleanly.
    def _boom() -> list[tuple[int, int, int, int]]:
        raise RuntimeError("enum failed")

    monkeypatch.setattr(screenview, "own_window_rects", _boom)
    assert screen_redact.sensitive_rects() == []


def test_redact_image_masks_pixels_without_mutating_original() -> None:
    img = Image.new("RGB", (200, 100), color=(255, 0, 0))
    monitor = {"left": 100, "top": 50, "width": 100, "height": 50}
    out = screen_redact.redact_image(
        img,
        monitor=monitor,
        px_per_unit=2.0,
        rects=[(110, 60, 20, 10)],  # -> pixel box (20, 20, 60, 40)
    )
    assert out is not img
    assert img.getpixel((30, 30)) == (255, 0, 0)
    assert out.getpixel((30, 30)) == (0, 0, 0)
    assert out.getpixel((10, 10)) == (255, 0, 0)


def test_find_target_screenshot_and_capture_screen_call_redact(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from google.genai import types as gtypes

    import core.gemini

    redact_calls: list[tuple[dict[str, Any], float]] = []

    def _spy_redact(img: Any, *, monitor: dict[str, Any], px_per_unit: float = 1.0, **_kw: Any):
        redact_calls.append((dict(monitor), float(px_per_unit)))
        return img

    monkeypatch.setattr(screen_redact, "redact_image", _spy_redact)

    # 1. _find_target vision path
    empty_view = screenview.View(app="chrome.exe", title="Browser", elements=[], degraded=True)
    monkeypatch.setattr(screenview, "look", lambda **_kw: empty_view)
    mon = {"left": 1920, "top": 0, "width": 1000, "height": 500}
    monkeypatch.setattr(screenview, "monitor_rect", lambda _view: mon)
    monkeypatch.setattr(
        screenview,
        "capture",
        lambda _m=None: (Image.new("RGB", (1500, 750), (20, 30, 40)), mon, 1.5),
    )
    monkeypatch.setattr(core.gemini, "call", lambda *_a, **_kw: SimpleNamespace(text="NOT_FOUND"))
    monkeypatch.setattr(gtypes.Part, "from_bytes", staticmethod(lambda **_kw: b"part"))
    assert computer_control._find_target("Button") is None
    assert redact_calls == [(mon, 1.5)]

    # 2. _screenshot save path
    redact_calls.clear()
    save_target = tmp_path / "shot.png"
    monkeypatch.setattr(computer_control, "_safe_screenshot_path", lambda _p: save_target)
    msg = computer_control._screenshot(str(save_target))
    assert save_target.exists()
    assert str(save_target) in msg
    assert redact_calls == [(mon, 1.5)]

    # 3. screen_processor._capture_screen path
    redact_calls.clear()
    rgb = bytes([30, 120, 210]) * (32 * 16)
    fake_shot = SimpleNamespace(rgb=rgb, size=(32, 16))
    fake_sct = SimpleNamespace(
        monitors=[
            {"left": 0, "top": 0, "width": 16, "height": 8},
            {"left": 100, "top": 200, "width": 16, "height": 8},
        ],
        grab=lambda _target: fake_shot,
    )

    class _FakeCtx:
        def __enter__(self) -> SimpleNamespace:
            return fake_sct

        def __exit__(self, *_a: Any) -> Literal[False]:
            return False

    fake_mss = pytypes.SimpleNamespace(
        mss=lambda: _FakeCtx(),
        tools=pytypes.SimpleNamespace(to_png=lambda *_a: b"png"),
    )
    monkeypatch.setattr(screen_processor, "_MSS", True)
    monkeypatch.setattr(screen_processor, "_PIL", True)
    monkeypatch.setattr(screen_processor, "mss", fake_mss, raising=False)
    data, mime = screen_processor._capture_screen()
    assert mime == "image/jpeg"
    assert data.startswith(b"\xff\xd8\xff")
    assert redact_calls == [({"left": 100, "top": 200, "width": 16, "height": 8}, 2.0)]


# ---------------------------------------------------------------------------
# 6. screenview Cf stripping, deque BFS, and under_password propagation
# ---------------------------------------------------------------------------
def test_screenview_strips_unicode_cf_characters_for_matching() -> None:
    el = _make_element(
        role=screenview.ROLE_BUTTON,
        name="De\u200ble\u202ete\ufeff",
        value="\u00adCon\u2060firm",
    )
    view = screenview.View(
        app="Ch\u200brome.exe",
        title="Se\u200cttings\u200d",
        windows=[("No\u200btepad.exe", "Doc\u202eument")],
        elements=[el],
    )
    assert view.first("Delete") is el
    assert view.first("D\u200belete") is el
    assert view.contains_text("Confirm") is True
    assert view.contains_text("Settings") is True
    assert view.contains_text("Document") is True
    assert view.window_titled("Settings") is True
    assert view.app_running("Notepad") is True
    assert screenview._looks_like_browser("Ch\u200brome.exe") is True


def test_screenview_scan_windows_uses_deque_and_propagates_under_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value_reads: list[str] = []

    class FakeRect:
        def __init__(self, left: int = 0, top: int = 0, right: int = 100, bottom: int = 40) -> None:
            self.left = left
            self.top = top
            self.right = right
            self.bottom = bottom

    class FakeRaw:
        def __init__(self, label: str, is_password: bool) -> None:
            self._label = label
            self.CurrentIsPassword = is_password

        def GetCurrentPattern(self, _pid: int) -> Any:
            value_reads.append(self._label)
            return None

    class FakeNode:
        def __init__(
            self,
            name: str,
            ctrl: str,
            *,
            is_password: bool = False,
            rich: str = "",
            rect: FakeRect | None = None,
            children: list[FakeNode] | None = None,
        ) -> None:
            self.name = name
            self.control_type = ctrl
            self.enabled = True
            self.visible = True
            self.rectangle = rect if rect is not None else FakeRect()
            self._rich = rich
            self.element = FakeRaw(name, is_password)
            self._children = list(children or [])

        @property
        def rich_text(self) -> str:
            value_reads.append(f"rich:{self.name}")
            return self._rich

        def children(self) -> list[FakeNode]:
            return self._children

    grandchild = FakeNode("SecretInner", "Edit", rich="TOP_SECRET_VALUE")
    # Invisible/zero-size password container returns None from _element_from_uia,
    # yet MUST still propagate under_password=True to all descendants.
    hidden_pw_container = FakeNode(
        "",
        "Pane",
        is_password=True,
        rect=FakeRect(0, 0, 0, 0),
        children=[grandchild],
    )
    normal_edit = FakeNode("Username", "Edit", rich="alice")
    root = FakeNode(
        "Login",
        "Window",
        children=[normal_edit, hidden_pw_container],
    )

    fake_uia_mod = pytypes.ModuleType("pywinauto.uia_element_info")
    fake_uia_mod.UIAElementInfo = lambda _hwnd: root  # type: ignore[attr-defined]
    fake_pkg = pytypes.ModuleType("pywinauto")
    fake_pkg.uia_element_info = fake_uia_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pywinauto", fake_pkg)
    monkeypatch.setitem(sys.modules, "pywinauto.uia_element_info", fake_uia_mod)

    popleft_calls = 0

    class _SpyDeque(deque[Any]):
        def popleft(self) -> Any:
            nonlocal popleft_calls
            popleft_calls += 1
            return super().popleft()

    monkeypatch.setattr(screenview, "deque", _SpyDeque)
    monkeypatch.setattr(screenview.time, "monotonic", lambda: 0.0)

    elements = screenview._scan_windows(hwnd=123, scale=1.0, deadline=10.0)
    assert popleft_calls == 4  # root, normal_edit, hidden_pw_container, grandchild

    by_name = {el.name: el for el in elements}
    assert by_name["Username"].protected is False
    assert by_name["Username"].value == "alice"
    assert by_name["SecretInner"].protected is True
    assert by_name["SecretInner"].value == ""
    assert "TOP_SECRET_VALUE" not in repr(elements)
    assert "SecretInner" not in value_reads
    assert "rich:SecretInner" not in value_reads
