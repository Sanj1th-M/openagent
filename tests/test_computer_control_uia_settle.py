"""Focused mocked unit tests for PR 3 DWM bounds, stale-target checks, UIA patterns, and ChangeGate."""

from __future__ import annotations

import ctypes
import sys
import threading
import types as pytypes
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image, ImageDraw

from core import killswitch, screenact, screenview


def _make_element(
    *,
    eid: int = 1,
    role: str = screenview.ROLE_BUTTON,
    name: str = "Confirm",
    value: str = "",
    left: int = 100,
    top: int = 120,
    width: int = 120,
    height: int = 36,
    enabled: bool = True,
    protected: bool = False,
    handle: Any = None,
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
        _handle=handle,
    )


def _patch_screenact_env(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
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
        keyUp=lambda key: calls.append(("keyUp", key)),
        mouseUp=lambda button="left": calls.append(("mouseUp", button)),
        write=lambda text, interval=0.0: calls.append(("write", text, interval)),
        FailSafeException=FailSafeException,
        failSafeCheck=lambda: None,
    )
    monkeypatch.setattr(screenact, "_HAS_PYAUTOGUI", True)
    monkeypatch.setattr(screenact, "pyautogui", fake_pg)
    monkeypatch.setattr(screenact, "_permitted", lambda: (True, ""))
    monkeypatch.setattr(screenact, "_on_screen", lambda _x, _y: True)
    monkeypatch.setattr(screenact, "_lands_on_self", lambda _x, _y: False)
    monkeypatch.setattr(screenact, "_self_has_keyboard", lambda: False)
    monkeypatch.setattr(screenact.time, "sleep", lambda _s: None)
    killswitch.DEFAULT_KILLSWITCH.reset()
    return calls


# ---------------------------------------------------------------------------
# 1. DWM extended frame bounds with GetWindowRect fallback
# ---------------------------------------------------------------------------
def test_window_rect_windows_prefers_dwm_and_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(screenview, "_OS", "windows")

    def _build_fake_ctypes(
        *, dwm_hr: int, dwm_rect: tuple[int, int, int, int]
    ) -> pytypes.ModuleType:
        mod = pytypes.ModuleType("ctypes")
        for attr in dir(ctypes):
            setattr(mod, attr, getattr(ctypes, attr))

        def _dwm_attr(_hwnd: Any, attr: Any, buf: Any, _size: int) -> int:
            assert int(attr.value) == screenview._DWMWA_EXTENDED_FRAME_BOUNDS
            if dwm_hr == 0:
                target = buf._obj
                target.left, target.top, target.right, target.bottom = dwm_rect
            return dwm_hr

        def _get_window_rect(_hwnd: Any, buf: Any) -> int:
            target = buf._obj
            target.left, target.top, target.right, target.bottom = (93, 200, 907, 707)
            return 1

        dwmapi = SimpleNamespace(DwmGetWindowAttribute=_dwm_attr)
        user32 = SimpleNamespace(GetWindowRect=_get_window_rect)
        setattr(mod, "WinDLL", lambda name, **_kw: dwmapi if "dwmapi" in name.lower() else user32)
        return mod

    # Case 1: DWM succeeds -> returns shadow-free bounds (100, 200, 900, 700)
    monkeypatch.setitem(
        sys.modules,
        "ctypes",
        _build_fake_ctypes(dwm_hr=0, dwm_rect=(100, 200, 900, 700)),
    )
    assert screenview._window_rect_windows(12345) == (100, 200, 900, 700)
    assert screenview._foreground_rect(12345, pid=1, scale=1.0) == (100, 200, 800, 500)

    # Case 2: DWM fails (non-zero HRESULT) -> falls back to GetWindowRect
    monkeypatch.setitem(
        sys.modules,
        "ctypes",
        _build_fake_ctypes(dwm_hr=-2147467259, dwm_rect=(0, 0, 0, 0)),
    )
    assert screenview._window_rect_windows(12345) == (93, 200, 907, 707)

    # Case 3: Non-Windows returns None cleanly
    monkeypatch.setattr(screenview, "_OS", "linux")
    assert screenview._window_rect_windows(12345) is None


# ---------------------------------------------------------------------------
# 2. Element._handle exclusion from repr/equality/serialization & protected
# ---------------------------------------------------------------------------
def test_element_handle_is_non_serialized_and_omitted_for_protected() -> None:
    sentinel = object()
    el_a = _make_element(name="Open", handle=sentinel)
    el_b = _make_element(name="Open", handle=object())
    assert el_a == el_b
    assert "_handle" not in repr(el_a)
    assert "_handle" not in el_a.to_dict()

    class FakeRect:
        left = 10
        top = 20
        right = 150
        bottom = 50

    class FakeRaw:
        def __init__(self, is_pw: bool) -> None:
            self.CurrentIsPassword = is_pw

    class FakeInfo:
        def __init__(self, is_pw: bool) -> None:
            self.rectangle = FakeRect()
            self.visible = True
            self.name = "Field"
            self.control_type = "Edit"
            self.enabled = True
            self.element = FakeRaw(is_pw)

    plain = screenview._element_from_uia(FakeInfo(False), eid=1, depth=1, scale=1.0)
    assert plain is not None and plain._handle is not None
    secret = screenview._element_from_uia(FakeInfo(True), eid=2, depth=1, scale=1.0)
    assert secret is not None and secret.protected is True and secret._handle is None


# ---------------------------------------------------------------------------
# 3. Stale-target re-check
# ---------------------------------------------------------------------------
def test_stale_target_recheck_refuses_moved_renamed_role_changed_or_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_screenact_env(monkeypatch)
    target = _make_element(role=screenview.ROLE_BUTTON, name="Delete", left=100, top=100)

    # Disappeared
    act_missing = screenact.click(target, recheck=lambda: None)
    assert act_missing.ok is False and "stale_target" in act_missing.error

    # Moved beyond tolerance
    moved = _make_element(role=screenview.ROLE_BUTTON, name="Delete", left=200, top=100)
    act_moved = screenact.click(target, recheck=lambda: moved, tolerance_px=12)
    assert act_moved.ok is False and "stale_target" in act_moved.error

    # Name changed
    renamed = _make_element(role=screenview.ROLE_BUTTON, name="Cancel", left=100, top=100)
    act_renamed = screenact.click(target, recheck=lambda: renamed)
    assert act_renamed.ok is False and "stale_target" in act_renamed.error

    # Role changed
    re_roled = _make_element(role=screenview.ROLE_TEXT, name="Delete", left=100, top=100)
    act_role = screenact.click(target, recheck=lambda: re_roled)
    assert act_role.ok is False and "stale_target" in act_role.error

    # Recheck callback raises
    def _boom() -> None:
        raise RuntimeError("UIA gone")

    act_err = screenact.click(target, recheck=_boom)
    assert act_err.ok is False and "stale_target" in act_err.error
    assert calls == []

    # Small drift within tolerance + Cf-equivalent name succeeds
    monkeypatch.setattr(screenact, "_uia_click", lambda _el: None)
    close_match = _make_element(
        role=screenview.ROLE_BUTTON,
        name="De\u200blete",
        left=104,
        top=103,
    )
    act_ok = screenact.click(target, recheck=lambda: close_match, tolerance_px=12)
    assert act_ok.ok is True
    assert any(c[0] == "click" for c in calls)


# ---------------------------------------------------------------------------
# 4. Windows UIA direct pattern actuation & readback fallback
# ---------------------------------------------------------------------------
def _install_fake_uia(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    class _InvokeIface:
        pass

    class _ToggleIface:
        pass

    class _SelectIface:
        pass

    class _ValueIface:
        pass

    fake_uia = SimpleNamespace(
        IUIAutomationInvokePattern=_InvokeIface,
        IUIAutomationTogglePattern=_ToggleIface,
        IUIAutomationSelectionItemPattern=_SelectIface,
        IUIAutomationValuePattern=_ValueIface,
    )
    monkeypatch.setattr(screenact, "_OS", "windows")
    monkeypatch.setattr(screenact, "_uia_client", lambda: fake_uia)
    return {
        "invoke": _InvokeIface,
        "toggle": _ToggleIface,
        "select": _SelectIface,
        "value": _ValueIface,
    }


def test_uia_click_patterns_invoke_toggle_select_and_com_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_screenact_env(monkeypatch)
    _install_fake_uia(monkeypatch)
    invoked: list[str] = []

    class _Pattern:
        def __init__(self, label: str) -> None:
            self._label = label

        def QueryInterface(self, _iface: Any) -> Any:
            return self

        def Invoke(self) -> None:
            invoked.append("invoke")

        def Toggle(self) -> None:
            invoked.append("toggle")

        def Select(self) -> None:
            invoked.append("select")

    def _raw_for(pid_map: dict[int, Any], is_pw: bool = False) -> Any:
        return SimpleNamespace(
            CurrentIsPassword=is_pw,
            CurrentHasKeyboardFocus=True,
            SetFocus=lambda: None,
            GetCurrentPattern=lambda pid: pid_map.get(pid),
        )

    # Button -> InvokePattern
    btn = _make_element(
        role=screenview.ROLE_BUTTON,
        name="OK",
        handle=_raw_for({screenact._UIA_INVOKE_PATTERN_ID: _Pattern("invoke")}),
    )
    act_btn = screenact.click(btn)
    assert act_btn.ok is True and act_btn.origin == "uia" and "uia:invoke" in act_btn.detail
    assert invoked == ["invoke"]
    assert calls == []

    # Checkbox -> TogglePattern
    chk = _make_element(
        role=screenview.ROLE_CHECKBOX,
        name="Enable",
        handle=_raw_for({screenact._UIA_TOGGLE_PATTERN_ID: _Pattern("toggle")}),
    )
    act_chk = screenact.click(chk)
    assert act_chk.ok is True and act_chk.origin == "uia" and "uia:toggle" in act_chk.detail

    # Tab -> SelectionItemPattern
    tab = _make_element(
        role=screenview.ROLE_TAB,
        name="Settings",
        handle=_raw_for({screenact._UIA_SELECTION_ITEM_PATTERN_ID: _Pattern("select")}),
    )
    act_tab = screenact.click(tab)
    assert act_tab.ok is True and act_tab.origin == "uia" and "uia:select" in act_tab.detail

    # Protected element must NEVER invoke UIA pattern
    invoked.clear()
    pw_btn = _make_element(
        role=screenview.ROLE_BUTTON,
        name="Secret",
        protected=True,
        handle=_raw_for({screenact._UIA_INVOKE_PATTERN_ID: _Pattern("invoke")}),
    )
    assert screenact._uia_click(pw_btn) is None
    assert invoked == []

    # COM error falls back cleanly to mouse click
    def _raise_com(_pid: int) -> Any:
        raise OSError("COMError 0x80040201")

    broken = _make_element(
        role=screenview.ROLE_BUTTON,
        name="Retry",
        handle=SimpleNamespace(
            CurrentIsPassword=False,
            CurrentHasKeyboardFocus=True,
            SetFocus=lambda: None,
            GetCurrentPattern=_raise_com,
        ),
    )
    act_fb = screenact.click(broken)
    assert act_fb.ok is True and act_fb.origin == "element"
    assert any(c[0] == "click" for c in calls)


def test_uia_click_falls_back_when_keyboard_focus_cannot_be_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _patch_screenact_env(monkeypatch)
    _install_fake_uia(monkeypatch)
    invoked: list[str] = []

    class _Pattern:
        def QueryInterface(self, _iface: Any) -> Any:
            return self

        def Invoke(self) -> None:
            invoked.append("invoke")

    target = _make_element(
        role=screenview.ROLE_BUTTON,
        name="Submit",
        handle=SimpleNamespace(
            CurrentIsPassword=False,
            CurrentHasKeyboardFocus=False,
            SetFocus=lambda: None,
            GetCurrentPattern=lambda _pid: _Pattern(),
        ),
    )
    result = screenact.click(target)
    assert result.ok is True
    assert result.origin == "element"
    assert invoked == []
    assert any(call[0] == "click" for call in calls)


def test_uia_value_set_readback_verify_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _patch_screenact_env(monkeypatch)
    _install_fake_uia(monkeypatch)

    class _ValuePattern:
        def __init__(self, *, accept_write: bool, read_only: bool = False) -> None:
            self.accept_write = accept_write
            self.CurrentIsReadOnly = read_only
            self.CurrentValue = ""
            self.writes: list[str] = []

        def QueryInterface(self, _iface: Any) -> Any:
            return self

        def SetValue(self, val: str) -> None:
            self.writes.append(val)
            if self.accept_write:
                self.CurrentValue = val

    # 1. Successful SetValue + matching readback -> skips mouse click & SendInput
    vp_ok = _ValuePattern(accept_write=True)
    edit_ok = _make_element(
        role=screenview.ROLE_EDIT,
        name="Search",
        handle=SimpleNamespace(
            CurrentIsPassword=False,
            GetCurrentPattern=lambda _p: vp_ok,
            SetFocus=lambda: None,
        ),
    )
    act_ok = screenact.type_text("hello world", target=edit_ok, clear_first=True)
    assert act_ok.ok is True and act_ok.origin == "uia" and "uia:value" in act_ok.detail
    assert "hello world" not in act_ok.detail
    assert "[typed 11 chars: text]" in act_ok.detail
    assert calls == []

    # 2. Unchanged readback -> type_not_delivered warning + fallback to _deliver_text (SendInput)
    vp_bad = _ValuePattern(accept_write=False)
    delivered: list[str] = []

    def _fake_deliver_unicode(txt: str) -> tuple[str, str]:
        delivered.append(txt)
        return "unicode input", ""

    monkeypatch.setattr(screenact, "_deliver_text", _fake_deliver_unicode)
    edit_bad = _make_element(
        role=screenview.ROLE_EDIT,
        name="Search",
        handle=SimpleNamespace(
            CurrentIsPassword=False,
            GetCurrentPattern=lambda _p: vp_bad,
            SetFocus=lambda: None,
        ),
    )
    act_bad = screenact.type_text("short", target=edit_bad, clear_first=True)
    assert act_bad.ok is True
    assert delivered == ["short"]
    assert any("type_not_delivered" in w for w in act_bad.warnings)
    assert "short" not in act_bad.detail

    # 3. Long non-secret text after type_not_delivered falls back through _deliver_text -> _paste
    long_text = "a" * (screenact.MAX_SENDINPUT_CHARS + 5)
    pasted: list[str] = []

    def _fake_paste(txt: str) -> str | None:
        pasted.append(txt)
        return None

    monkeypatch.setattr(
        screenact, "_deliver_text", lambda txt: ("clipboard", _fake_paste(txt) or "")
    )
    act_long = screenact.type_text(long_text, target=edit_bad, clear_first=True)
    assert act_long.ok is True and pasted == [long_text]

    # 4. Protected field NEVER invokes ValuePattern.SetValue
    vp_pw = _ValuePattern(accept_write=True)
    pw_el = _make_element(
        role=screenview.ROLE_EDIT,
        name="Password",
        protected=True,
        handle=SimpleNamespace(CurrentIsPassword=True, GetCurrentPattern=lambda _p: vp_pw),
    )
    act_pw = screenact.type_text("hunter2", target=pw_el)
    assert act_pw.ok is False
    assert vp_pw.writes == []


def test_uia_uncertain_write_is_not_replayed_and_append_mode_uses_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_screenact_env(monkeypatch)
    _install_fake_uia(monkeypatch)
    delivered: list[str] = []

    def _record_delivery(value: str) -> tuple[str, str]:
        delivered.append(value)
        return "unicode input", ""

    monkeypatch.setattr(screenact, "_deliver_text", _record_delivery)

    class _UncertainValuePattern:
        CurrentIsReadOnly = False

        def __init__(self) -> None:
            self.reads = 0

        def QueryInterface(self, _iface: Any) -> Any:
            return self

        def SetValue(self, value: str) -> None:
            self.written = value

        @property
        def CurrentValue(self) -> str:
            self.reads += 1
            if self.reads == 1:
                return ""
            raise OSError("readback unavailable")

    uncertain = _UncertainValuePattern()
    target = _make_element(
        role=screenview.ROLE_EDIT,
        name="Search",
        handle=SimpleNamespace(
            CurrentIsPassword=False,
            GetCurrentPattern=lambda _pid: uncertain,
            SetFocus=lambda: None,
        ),
    )
    result = screenact.type_text("hello", target=target, clear_first=True)
    assert result.ok is False
    assert "could not be verified" in result.error
    assert uncertain.written == "hello"
    assert delivered == []

    # Without clear_first, SetValue must not replace the field, even when the
    # earlier snapshot says the field is empty.
    append_pattern = _UncertainValuePattern()
    append_target = _make_element(
        role=screenview.ROLE_EDIT,
        name="Search",
        value="",
        handle=SimpleNamespace(
            CurrentIsPassword=False,
            GetCurrentPattern=lambda _pid: append_pattern,
            SetFocus=lambda: None,
        ),
    )
    append_result = screenact.type_text("tail", target=append_target, clear_first=False)
    assert append_result.ok is True
    assert not hasattr(append_pattern, "written")
    assert delivered == ["tail"]


def test_uia_direct_actions_honor_mouse_corner_failsafe_and_focus_before_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_screenact_env(monkeypatch)
    _install_fake_uia(monkeypatch)
    fail_safe = type("FailSafeException", (Exception,), {})
    monkeypatch.setattr(
        screenact.pyautogui,
        "failSafeCheck",
        lambda: (_ for _ in ()).throw(fail_safe()),
    )
    invoked: list[str] = []

    class _Pattern:
        def QueryInterface(self, _iface: Any) -> Any:
            return self

        def Invoke(self) -> None:
            invoked.append("invoke")

    button = _make_element(
        role=screenview.ROLE_BUTTON,
        name="Submit",
        handle=SimpleNamespace(
            CurrentIsPassword=False,
            GetCurrentPattern=lambda _pid: _Pattern(),
        ),
    )
    click_result = screenact.click(button)
    assert click_result.ok is False
    assert "mouse-corner failsafe" in click_result.error
    assert invoked == []

    focus_calls: list[str] = []

    class _ValuePattern:
        CurrentIsReadOnly = False
        CurrentValue = "done"

        def QueryInterface(self, _iface: Any) -> Any:
            return self

        def SetValue(self, value: str) -> None:
            focus_calls.append("write")

    value_target = _make_element(
        role=screenview.ROLE_EDIT,
        name="Search",
        handle=SimpleNamespace(
            CurrentIsPassword=False,
            GetCurrentPattern=lambda _pid: _ValuePattern(),
            SetFocus=lambda: focus_calls.append("focus"),
        ),
    )
    type_result = screenact.type_text("done", target=value_target, clear_first=True)
    assert type_result.ok is False
    assert "mouse-corner failsafe" in type_result.error
    assert focus_calls == []


def test_uia_focus_failure_falls_back_before_writing(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_screenact_env(monkeypatch)
    _install_fake_uia(monkeypatch)
    delivered: list[str] = []

    def _record_delivery(value: str) -> tuple[str, str]:
        delivered.append(value)
        return "unicode input", ""

    monkeypatch.setattr(screenact, "_deliver_text", _record_delivery)

    class _ValuePattern:
        CurrentIsReadOnly = False
        CurrentValue = ""

        def QueryInterface(self, _iface: Any) -> Any:
            return self

        def SetValue(self, _value: str) -> None:
            raise AssertionError("SetValue must not run when focus fails")

    target = _make_element(
        role=screenview.ROLE_EDIT,
        name="Search",
        handle=SimpleNamespace(
            CurrentIsPassword=False,
            GetCurrentPattern=lambda _pid: _ValuePattern(),
            SetFocus=lambda: (_ for _ in ()).throw(OSError("focus failed")),
        ),
    )
    result = screenact.type_text("fallback", target=target, clear_first=True)
    assert result.ok is True
    assert delivered == ["fallback"]


# ---------------------------------------------------------------------------
# 5. Pure-Pillow ChangeGate & wait_stable integration
# ---------------------------------------------------------------------------
def test_change_gate_ignores_caret_blink_tracks_bbox_and_heartbeats() -> None:
    gate = screenview.ChangeGate(
        cols=16,
        rows=12,
        pixel_delta=12,
        cell_fraction=0.04,
        min_cells=1,
        min_changed_pixels=64,
        heartbeat_s=2.0,
    )
    base = Image.new("RGB", (320, 240), (30, 30, 30))

    r0 = gate.update(base, now=0.0)
    assert r0.changed is True and r0.reason == "initial" and r0.bbox == (0, 0, 320, 240)

    # Identical frame within heartbeat window -> unchanged
    r1 = gate.update(base, now=0.5)
    assert r1.changed is False and r1.reason == "unchanged" and r1.bbox is None

    # Tiny caret blink (2x16 = 32 px < min_changed_pixels=64) -> ignored
    caret = base.copy()
    ImageDraw.Draw(caret).rectangle((40, 40, 41, 55), fill=(240, 240, 240))
    r2 = gate.update(caret, now=0.8)
    assert r2.changed is False and r2.reason == "unchanged"

    # Real UI update (40x40 block) -> changed with localized bbox
    panel = base.copy()
    ImageDraw.Draw(panel).rectangle((120, 80, 160, 120), fill=(240, 240, 240))
    r3 = gate.update(panel, now=1.0)
    assert r3.changed is True and r3.reason == "changed" and r3.bbox is not None
    assert r3.bbox[0] <= 120 and r3.bbox[1] <= 80
    assert r3.bbox[2] >= 160 and r3.bbox[3] >= 120
    assert r3.bbox != (0, 0, 320, 240)

    # Static after heartbeat_s -> emits heartbeat
    r4 = gate.update(panel, now=3.1)
    assert r4.changed is True and r4.reason == "heartbeat" and r4.bbox is None

    # Resized frame -> changed with reason='resized'
    r5 = gate.update(Image.new("RGB", (400, 300), (30, 30, 30)), now=3.5)
    assert r5.changed is True and r5.reason == "resized" and r5.bbox == (0, 0, 400, 300)


def test_wait_stable_uses_change_gate_and_honors_stop_and_killswitch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killswitch.DEFAULT_KILLSWITCH.reset()
    looks = 0

    def _fake_look(*, budget_s: float = 1.2) -> screenview.View:
        nonlocal looks
        del budget_s
        looks += 1
        return screenview.View(
            app="app.exe",
            title="App",
            source="none",
            degraded=True,
            digest=f"d{looks}",
            stable_digest=f"d{looks}",
            scan_ms=5.0,
        )

    base = Image.new("RGB", (160, 120), (20, 20, 20))
    monkeypatch.setattr(screenview, "look", _fake_look)

    # Quiet pixel frames settle even when digests differ
    gate = screenview.ChangeGate(heartbeat_s=10.0)
    settled = screenview.wait_stable(
        timeout_s=1.0,
        quiet_s=0.05,
        poll_s=0.02,
        gate=gate,
        capture_fn=lambda: base,
    )
    assert settled.app == "app.exe"
    assert looks >= 2

    # Stop event terminates wait_stable immediately
    stop = threading.Event()
    stop.set()
    before = looks
    screenview.wait_stable(timeout_s=2.0, stop=stop)
    assert looks == before + 1

    # KillSwitch stops wait_stable immediately
    killswitch.DEFAULT_KILLSWITCH.trigger("test stop")
    before_ks = looks
    screenview.wait_stable(timeout_s=2.0)
    assert looks == before_ks + 1
    killswitch.DEFAULT_KILLSWITCH.reset()
