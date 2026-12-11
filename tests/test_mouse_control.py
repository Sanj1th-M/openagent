from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any, cast

import pytest

from actions import computer_control
from core import screenact, screenview


def _make_element(
    eid: int = 1,
    name: str = "Save",
    x: int = 100,
    y: int = 200,
    w: int = 80,
    h: int = 30,
    *,
    enabled: bool = True,
) -> screenview.Element:
    return screenview.Element(
        eid=eid,
        role=screenview.ROLE_BUTTON,
        name=name,
        value="",
        left=x,
        top=y,
        width=w,
        height=h,
        enabled=enabled,
    )


def _patch_screenact_env(monkeypatch: pytest.MonkeyPatch, *, self_hit: bool = False):
    calls: list[tuple] = []

    class FailSafeException(Exception):
        pass

    fake_pg = SimpleNamespace(
        position=lambda: (320, 240),
        size=lambda: (1920, 1080),
        moveTo=lambda x, y, duration=0.0: calls.append(("moveTo", x, y, duration)),
        click=lambda button="left", clicks=1, interval=0.0: calls.append(
            ("click", button, clicks, interval)
        ),
        dragTo=lambda x, y, duration=0.0, button="left": calls.append(
            ("dragTo", x, y, duration, button)
        ),
        scroll=lambda amount: calls.append(("scroll", amount)),
        hscroll=lambda amount: calls.append(("hscroll", amount)),
        FailSafeException=FailSafeException,
        failSafeCheck=lambda: None,
    )
    monkeypatch.setattr(screenact, "_HAS_PYAUTOGUI", True)
    monkeypatch.setattr(screenact, "pyautogui", fake_pg)
    monkeypatch.setattr(screenact, "_permitted", lambda: (True, ""))
    monkeypatch.setattr(screenact, "_on_screen", lambda x, y: True)
    monkeypatch.setattr(screenact, "_lands_on_self", lambda x, y: self_hit)
    monkeypatch.setattr(screenact.time, "sleep", lambda _s: None)
    return calls, fake_pg


def test_tool_schema_exposes_mouse_actions_and_params() -> None:
    params = cast(dict[str, Any], computer_control.TOOL["parameters"])
    props = cast(dict[str, Any], params["properties"])
    action_desc = props["action"]["description"]
    for act in ("click", "double_click", "right_click", "move", "hover", "drag", "scroll"):
        assert act in action_desc
    for key in ("x", "y", "x1", "y1", "x2", "y2", "button", "clicks", "direction", "amount"):
        assert key in props


def test_click_at_coordinates_and_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, _ = _patch_screenact_env(monkeypatch)

    res1 = computer_control.computer_control({"action": "click", "x": 150, "y": 250})
    assert "status=unverified" in res1
    assert ("moveTo", 150, 250, screenact.MOVE_S) in calls
    assert ("click", "left", 1, 0.0) in calls

    calls.clear()
    res2 = computer_control.computer_control({"action": "click"})
    assert "status=unverified" in res2
    assert not any(c[0] == "moveTo" for c in calls)
    assert ("click", "left", 1, 0.0) in calls


def test_double_and_right_click_and_invalid_button(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, _ = _patch_screenact_env(monkeypatch)

    res_dbl = computer_control.computer_control({"action": "double_click", "x": 10, "y": 20})
    assert "status=unverified" in res_dbl
    assert ("click", "left", 2, 0.06) in calls

    calls.clear()
    res_r = computer_control.computer_control({"action": "right_click", "x": 30, "y": 40})
    assert "status=unverified" in res_r
    assert ("click", "right", 1, 0.0) in calls

    res_bad = computer_control.computer_control({"action": "click", "button": "side"})
    assert "status=failed" in res_bad


def test_move_and_hover_require_valid_coordinates(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, _ = _patch_screenact_env(monkeypatch)

    res_missing = computer_control.computer_control({"action": "move"})
    assert "status=failed" in res_missing
    assert calls == []

    res_bool = computer_control.computer_control({"action": "hover", "x": True, "y": 10})
    assert "status=failed" in res_bool
    assert calls == []

    res_ok = computer_control.computer_control({"action": "move", "x": 400, "y": 500})
    assert "status=unverified" in res_ok
    assert ("moveTo", 400, 500, screenact.MOVE_S) in calls


def test_drag_validates_coordinates_and_executes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, _ = _patch_screenact_env(monkeypatch)

    res_bad = computer_control.computer_control({"action": "drag", "x1": 10, "y1": 20})
    assert "status=failed" in res_bad
    assert calls == []

    res_ok = computer_control.computer_control(
        {"action": "drag", "x1": 10, "y1": 20, "x2": 110, "y2": 220}
    )
    assert "status=unverified" in res_ok
    assert ("moveTo", 10, 20, screenact.MOVE_S) in calls
    assert ("dragTo", 110, 220, 0.45, "left") in calls


def test_scroll_with_target_and_windows_hwheel(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, _ = _patch_screenact_env(monkeypatch)

    monkeypatch.setattr(screenact, "_OS", "linux")
    res = computer_control.computer_control(
        {"action": "scroll", "direction": "down", "amount": 4, "x": 500, "y": 600}
    )
    assert "status=unverified" in res
    assert ("moveTo", 500, 600, screenact.MOVE_S) in calls
    assert ("scroll", -4) in calls

    hwheel_calls: list[tuple] = []

    class FakeUser32:
        def mouse_event(self, flags: int, dx: int, dy: int, data: int, extra: int) -> None:
            hwheel_calls.append((flags, dx, dy, data, extra))

    monkeypatch.setattr(screenact, "_OS", "windows")
    fake_ctypes = SimpleNamespace(WinDLL=lambda _name: FakeUser32())
    monkeypatch.setitem(sys.modules, "ctypes", fake_ctypes)
    act = screenact.scroll("right", 2)
    assert act.ok is True
    assert hwheel_calls == [(0x01000, 0, 0, 240, 0)]


def test_screen_find_prefers_accessibility_tree_and_ocr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import core.gemini

    _patch_screenact_env(monkeypatch)
    el = _make_element(name="Submit", x=100, y=200, w=80, h=40)
    view = screenview.View(app="app.exe", title="App", elements=[el])
    look_calls: list[tuple[float, bool]] = []

    def _look(*, budget_s: float = 1.2, allow_ocr: bool = False) -> screenview.View:
        look_calls.append((budget_s, allow_ocr))
        return view

    monkeypatch.setattr(screenview, "look", _look)

    called_gemini = False

    def _boom(*_a, **_kw):
        nonlocal called_gemini
        called_gemini = True
        return None

    monkeypatch.setattr(core.gemini, "call", _boom)

    res = computer_control.computer_control({"action": "screen_find", "description": "Submit"})
    assert "status=done" in res
    assert "point=140,220" in res
    assert "origin=element" in res
    assert look_calls == [(0.4, True)]
    assert called_gemini is False


def test_encode_vision_image_downscales_and_uses_jpeg() -> None:
    from PIL import Image

    img = Image.new("RGB", (2560, 1440), color=(10, 20, 30))
    data, mime = computer_control._encode_vision_image(img, max_w=1280, max_h=720, with_grid=True)
    assert mime == "image/jpeg"
    assert len(data) > 0
    # Original image must not be mutated in place
    assert img.size == (2560, 1440)


def test_screen_find_vision_fallback_single_pass_uses_fast_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from google.genai import types as gtypes

    import core.gemini

    calls, _ = _patch_screenact_env(monkeypatch)
    empty_view = screenview.View(app="chrome.exe", title="Browser", elements=[], degraded=True)
    monkeypatch.setattr(
        screenview,
        "look",
        lambda *, budget_s=1.2, allow_ocr=False: empty_view,
    )

    class FakeImage:
        def __init__(self, width: int, height: int) -> None:
            self.width = width
            self.height = height

        def save(self, buf, format: str = "PNG", **_kw) -> None:
            buf.write(b"img")

    root_img = FakeImage(3000, 1800)
    monitor = {"left": 1920, "top": 0, "width": 2000, "height": 1200}
    monkeypatch.setattr(screenview, "monitor_rect", lambda _view: monitor)
    monkeypatch.setattr(screenview, "capture", lambda _monitor=None: (root_img, monitor, 1.5))

    seen_tiers: list[str] = []

    def _fake_call(*_a, **kw):
        seen_tiers.append(kw.get("tier", ""))
        # 200,100,400,200 on 3000x1800 -> x1=300..600 (center 450), y1=360..720 (center 540)
        return SimpleNamespace(text="200,100,400,200")

    monkeypatch.setattr(core.gemini, "call", _fake_call)
    monkeypatch.setattr(gtypes.Part, "from_bytes", staticmethod(lambda **_kw: b"part"))

    res = computer_control.computer_control({"action": "screen_click", "description": "Upgrade"})
    assert "status=unverified" in res
    assert seen_tiers == [core.gemini.FAST_REST]
    # 1920 + round(450 / 1.5) = 2220; 0 + round(540 / 1.5) = 360
    assert ("moveTo", 2220, 360, screenact.MOVE_S) in calls
    assert ("click", "left", 1, 0.0) in calls


def test_parse_normalized_box_handles_bounds_and_not_found() -> None:
    assert computer_control._parse_normalized_box("NOT_FOUND", 1000, 1000) is None
    assert computer_control._parse_normalized_box("100, 200", 1000, 1000) is None
    assert computer_control._parse_normalized_box("500,300,100,100", 1000, 1000) == (
        100,
        100,
        300,
        500,
    )
    assert (
        computer_control._parse_normalized_box("2FA button: [100,200,300,400]", 1000, 1000)
        is None
    )
    assert computer_control._parse_normalized_box("100,200,300,400 extra 7", 1000, 1000) is None
    assert computer_control._parse_normalized_box("100,200,300.5,400", 1000, 1000) is None


def test_self_window_protection_and_failsafe(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_screenact_env(monkeypatch, self_hit=True)
    res = computer_control.computer_control({"action": "click", "x": 100, "y": 100})
    assert "status=failed" in res
    assert "assistant's own window" in res

    _, fake_pg = _patch_screenact_env(monkeypatch, self_hit=False)

    def _raise_failsafe(*_a, **_kw):
        raise fake_pg.FailSafeException("corner")

    monkeypatch.setattr(fake_pg, "moveTo", _raise_failsafe)
    act = screenact.hover(screenact.Point(0, 0, origin="user"))
    assert act.ok is False
    assert "failsafe" in act.error



def test_act_delivery_is_unverified_and_preserves_evidence() -> None:
    act = screenact.Act(
        ok=True,
        action="click",
        target="Save",
        origin="vision",
        point=(12, 34),
        detail="button center",
        warnings=["coordinate came from vision"],
    )
    result = computer_control._act_to_outcome(act, attempt=2)
    assert "status=unverified" in result
    assert "point=12,34" in result
    assert "warnings=" in result
    assert "target=Save" in result
    assert "attempt=2" in result


def test_windows_horizontal_scroll_honors_failsafe(monkeypatch: pytest.MonkeyPatch) -> None:
    calls, fake_pg = _patch_screenact_env(monkeypatch)
    monkeypatch.setattr(screenact, "_OS", "windows")

    class FakeUser32:
        def mouse_event(self, *args) -> None:
            calls.append(("mouse_event", *args))

    monkeypatch.setitem(sys.modules, "ctypes", SimpleNamespace(WinDLL=lambda _name: FakeUser32()))

    def _raise_failsafe() -> None:
        raise fake_pg.FailSafeException("corner")

    monkeypatch.setattr(fake_pg, "failSafeCheck", _raise_failsafe)
    act = screenact.scroll("right", 2)
    assert act.ok is False
    assert "failsafe" in act.error.lower()
    assert not any(call[0] == "mouse_event" for call in calls)


def test_vision_target_is_clamped_inside_monitor(monkeypatch: pytest.MonkeyPatch) -> None:
    from google.genai import types as gtypes

    import core.gemini

    _patch_screenact_env(monkeypatch)
    view = screenview.View(
        app="app.exe",
        title="App",
        elements=[],
        window_rect=(0, 0, 960, 540),
        degraded=True,
    )
    monkeypatch.setattr(screenview, "look", lambda **_kw: view)

    class FakeImage:
        width = 1920
        height = 1080

        def save(self, buf, format="PNG", **_kw) -> None:
            buf.write(b"img")

    monitor = {"left": 0, "top": 0, "width": 960, "height": 540}
    monkeypatch.setattr(screenview, "monitor_rect", lambda _view: monitor)
    monkeypatch.setattr(screenview, "capture", lambda _monitor=None: (FakeImage(), monitor, 2.0))
    monkeypatch.setattr(
        core.gemini, "call", lambda *_a, **_kw: SimpleNamespace(text="999,999,1000,1000")
    )
    monkeypatch.setattr(gtypes.Part, "from_bytes", staticmethod(lambda **_kw: b"part"))

    target = computer_control._find_target("Save")
    assert isinstance(target, screenact.Point)
    assert (target.x, target.y) == (959, 539)
