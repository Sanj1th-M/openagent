#computer_control.py
import io
import json
import platform
import random
import re
import string
import sys
import time
from pathlib import Path

from core import (
    appidentity,
    outcome,
    runtime_log,
    screen_redact,
    screen_safety,
    screenact,
    screenview,
)
from core.lazyimport import LazyModule, installed

# pyautogui and pyperclip are imported on first USE, not at launch — see
# core/lazyimport.py for why and for what stays the same. The flags still mean
# "is it installed?" and still answer without importing anything.
_PYAUTOGUI = installed("pyautogui")
_PYPERCLIP = installed("pyperclip")


def _configure_pyautogui(module) -> None:
    """Settings that used to sit beside the import, run once when it happens."""
    module.FAILSAFE = True
    module.PAUSE    = 0.05


pyautogui = LazyModule("pyautogui", _configure_pyautogui)
pyperclip = LazyModule("pyperclip")

def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


_BASE         = _base_dir()
_CONFIG_PATH  = _BASE / "config" / "api_keys.json"
_MEMORY_PATH  = _BASE / "memory" / "long_term.json"

def _load_config() -> dict:
    try:
        return json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}

def _platform_os() -> str:
    return {"Windows": "windows", "Darwin": "mac", "Linux": "linux"}.get(
        platform.system(), "linux"
    )

def _get_os() -> str:
    return _load_config().get("os_system", _platform_os()).lower()


def _get_api_key() -> str:
    return _load_config().get("gemini_api_key", "")

_SAFE_SCREENSHOT_ROOTS = (
    Path.home(),
)

def _safe_screenshot_path(requested: str | None) -> Path:
    fallback = Path.home() / "Desktop" / "jarvis_screenshot.png"
    if not requested:
        return fallback
    try:
        p = Path(requested).expanduser().resolve()
        for root in _SAFE_SCREENSHOT_ROOTS:
            if p.is_relative_to(root.resolve()):
                p.parent.mkdir(parents=True, exist_ok=True)
                return p
    except Exception:
        pass
    return fallback

def _require_pyautogui():
    """Refuse early, with the sentence that says what to install.

    The import itself is the module `__getattr__`'s job; this stays exactly
    what it was — the check that turns a missing optional dependency into an
    instruction rather than a traceback.
    """
    if not _PYAUTOGUI:
        raise RuntimeError("PyAutoGUI not installed. Run: pip install pyautogui")


def _require_pyperclip() -> bool:
    """Is the clipboard usable? Returns a bool rather than raising, because
    every caller already has a hotkey fallback written for the case where it
    is not — turning that into an exception would break the path built to
    survive it."""
    return _PYPERCLIP

_FIRST_NAMES = [
    "Alex", "Jordan", "Taylor", "Morgan", "Casey", "Riley", "Drew", "Quinn",
    "Avery", "Blake", "Cameron", "Dakota", "Emerson", "Finley", "Harper",
]
_LAST_NAMES = [
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller",
    "Davis", "Wilson", "Moore", "Taylor", "Anderson", "Thomas", "Jackson",
]
_DOMAINS = ["gmail.com", "yahoo.com", "outlook.com", "proton.me", "mail.com"]


def _random_data(data_type: str) -> str:
    dt = data_type.lower().strip()

    if dt == "first_name":
        return random.choice(_FIRST_NAMES)

    if dt == "last_name":
        return random.choice(_LAST_NAMES)

    if dt == "name":
        return f"{random.choice(_FIRST_NAMES)} {random.choice(_LAST_NAMES)}"

    if dt == "email":
        first = random.choice(_FIRST_NAMES).lower()
        last  = random.choice(_LAST_NAMES).lower()
        num   = random.randint(10, 999)
        return f"{first}.{last}{num}@{random.choice(_DOMAINS)}"

    if dt == "username":
        return f"{random.choice(_FIRST_NAMES).lower()}{random.randint(100, 9999)}"

    if dt == "password":
        chars = string.ascii_letters + string.digits + "!@#$%"
        raw   = (
            random.choice(string.ascii_uppercase)
            + random.choice(string.digits)
            + random.choice("!@#$%")
            + "".join(random.choices(chars, k=9))
        )
        return "".join(random.sample(raw, len(raw)))

    if dt == "phone":
        return f"+1{random.randint(200,999)}{random.randint(1_000_000, 9_999_999)}"

    if dt == "birthday":
        y = random.randint(1980, 2000)
        m = random.randint(1, 12)
        d = random.randint(1, 28)
        return f"{m:02d}/{d:02d}/{y}"

    if dt == "address":
        num    = random.randint(100, 9999)
        street = random.choice(["Main St", "Oak Ave", "Park Blvd", "Elm St", "Cedar Ln"])
        return f"{num} {street}"

    if dt == "zip_code":
        return str(random.randint(10000, 99999))

    if dt == "city":
        return random.choice(["New York", "Los Angeles", "Chicago", "Houston", "Phoenix"])

    return f"random_{data_type}_{random.randint(1000, 9999)}"

def _user_profile() -> dict:
    """Read identity fields from long-term memory."""
    try:
        if _MEMORY_PATH.exists():
            data     = json.loads(_MEMORY_PATH.read_text(encoding="utf-8"))
            identity = data.get("identity", {})
            return {k: v.get("value", "") for k, v in identity.items()}
    except Exception:
        pass
    return {}

def _optional_target(params: dict) -> tuple[screenact.Target | None, str | None]:
    """Resolve an optional target from x/y/description params."""
    if (
        params.get("x") is not None
        or params.get("y") is not None
        or str(params.get("description") or "").strip()
    ):
        return _resolve_target(params, allow_current=False)
    return None, None


def _type(
    text: str,
    interval: float = 0.03,
    *,
    target: screenact.Target | None = None,
) -> str:
    del interval  # Pacing is controlled by core.screenact Unicode typing.
    raw = "" if text is None else str(text)
    return _act_to_outcome(screenact.type_text(raw, target=target))


def _smart_type(
    text: str,
    clear_first: bool = True,
    *,
    target: screenact.Target | None = None,
) -> str:
    raw = "" if text is None else str(text)
    return _act_to_outcome(
        screenact.type_text(raw, target=target, clear_first=bool(clear_first))
    )


def _click(x=None, y=None, button: str = "left", clicks: int = 1) -> str:
    _require_pyautogui()
    if x is not None and y is not None:
        pyautogui.click(x, y, button=button, clicks=clicks)
        return f"{'Double-c' if clicks == 2 else 'C'}licked ({x}, {y}) [{button}]"
    pyautogui.click(button=button, clicks=clicks)
    return f"Clicked at current position [{button}]"


def _hotkey(*keys) -> str:
    parts = [str(k).strip() for k in keys if str(k or "").strip()]
    return _act_to_outcome(screenact.press("+".join(parts)))


def _press(key: str) -> str:
    return _act_to_outcome(screenact.press(str(key or "")))


def _scroll(direction: str = "down", amount: int = 3) -> str:
    _require_pyautogui()
    vertical   = direction in ("up", "down")
    amount     = max(1, min(60, abs(int(amount))))
    # `amount` is wheel notches. pyautogui counts 1/120 of a notch on Windows and
    # whole notches elsewhere, so "scroll 3" moved the page by nothing on Windows.
    units      = amount * 120 if sys.platform == "win32" else amount
    clicks     = units if direction in ("up", "right") else -units
    pyautogui.scroll(clicks) if vertical else pyautogui.hscroll(clicks)
    return f"Scrolled {direction} ×{amount}"


def _move(x: int, y: int, duration: float = 0.3) -> str:
    _require_pyautogui()
    pyautogui.moveTo(x, y, duration=duration)
    return f"Mouse → ({x}, {y})"


def _drag(x1: int, y1: int, x2: int, y2: int, duration: float = 0.5) -> str:
    _require_pyautogui()
    pyautogui.moveTo(x1, y1, duration=0.2)
    pyautogui.dragTo(x2, y2, duration=duration, button="left")
    return f"Dragged ({x1},{y1}) → ({x2},{y2})"


def _clipboard_get() -> str:
    if _require_pyperclip():
        return pyperclip.paste()
    _hotkey("ctrl", "c")
    time.sleep(0.2)
    return "(copied — pyperclip unavailable for read)"


def _clipboard_paste(text: str) -> str:
    raw = "" if text is None else str(text)
    ok, why = screenact.available()
    if not ok:
        return outcome.failed("computer_control.paste", why)
    if screenact._self_has_keyboard():
        return outcome.failed("computer_control.paste", screenact.SELF_FOCUS)
    if not raw:
        return _act_to_outcome(
            screenact.Act(
                ok=True,
                action="paste",
                detail=runtime_log.describe_redacted_text(""),
            )
        )
    try:
        err = screenact._paste(raw)
    except Exception as exc:
        if type(exc).__name__ == "FailSafeException":
            return outcome.failed("computer_control.paste", "aborted by the mouse-corner failsafe")
        return outcome.failed("computer_control.paste", runtime_log.format_exception(exc))
    if err:
        return outcome.failed("computer_control.paste", runtime_log.scrub_log_text(err))
    return _act_to_outcome(
        screenact.Act(
            ok=True,
            action="paste",
            detail=f"{runtime_log.describe_redacted_text(raw)} (clipboard)",
        )
    )


def _screenshot(save_path: str | None = None) -> str:
    path = _safe_screenshot_path(save_path)
    try:
        img, monitor, px_per_unit = screenview.capture()
    except Exception:
        _require_pyautogui()
        lw, lh = pyautogui.size()
        img = pyautogui.screenshot()
        monitor = {"left": 0, "top": 0, "width": int(lw), "height": int(lh)}
        px_per_unit = (img.width / float(lw)) if lw else 1.0
    img = screen_redact.redact_image(img, monitor=monitor, px_per_unit=px_per_unit)
    img.save(str(path))
    return f"Screenshot saved: {path}"


def _clear_field(target: screenact.Target | None = None) -> str:
    ok, why = screenact.available()
    if not ok:
        return outcome.failed("computer_control.clear_field", why)

    label, origin = "", ""
    if target is not None:
        point, refusal = screenact._resolve(target, "clear_field", for_typing=True)
        if refusal is not None:
            return _act_to_outcome(refusal)
        assert point is not None
        label, origin = point.label, point.origin
        clicked = screenact.click(target)
        if not clicked.ok:
            return _act_to_outcome(clicked)
        time.sleep(screenact.HOVER_S)
    elif screenact._self_has_keyboard():
        return outcome.failed("computer_control.clear_field", screenact.SELF_FOCUS)

    cleared = screenact.press("ctrl+a")
    if not cleared.ok:
        return _act_to_outcome(cleared)
    deleted = screenact.press("delete")
    if not deleted.ok:
        return _act_to_outcome(deleted)
    return _act_to_outcome(
        screenact.Act(
            ok=True,
            action="clear_field",
            target=label,
            origin=origin,
            detail="ctrl+a, delete",
        )
    )


def _focus_window(title: str) -> str:
    target = str(title or "").strip()
    if not target:
        return outcome.failed(
            "computer_control.focus_window",
            "no window title or app name was given",
        )
    return _act_to_outcome(screenact.focus_app(target))

def _close_app(app_name: str, confirmed_index: int | None = None) -> str:
    """Close the application the user named — that one, and never this one.

    THE BUG THIS REPLACES
        `computer_settings.close_app` was two lines:

            if _OS == "Darwin": pyautogui.hotkey("command", "q")
            else:               pyautogui.hotkey("alt", "f4")

        No target. It sent Alt+F4 to whatever window had focus, and while
        somebody is talking to the assistant the window with focus is very
        often the assistant — which is why people reported that asking it to
        close an app closed JARVIS itself. It also returned nothing at all, so
        the model announced a success it had no information about.

        The keystroke is not fixable by aiming it better. "The focused window"
        is the wrong idea: the user named an application, so the application is
        what should be found and asked to close.

    HOW THIS ONE BEHAVES
        * The name is matched against what is actually RUNNING — no list of
          applications, so anything on any machine in any country works.
        * The assistant's own process tree is never a candidate. When the only
          thing matching is the assistant, that is said out loud rather than
          obeyed.
        * Two equally good matches is a question, not a coin toss. Closing the
          wrong window loses somebody's unsaved work.
        * It asks politely — WM_CLOSE on Windows, SIGTERM elsewhere — so an
          application with unsaved changes gets to say so, and it NEVER
          escalates to a kill.
        * It then checks whether the process is gone, and answers `done` only
          if it is.
    """
    app_name = (app_name or "").strip()
    if not app_name:
        return outcome.failed("close_app", "no application name was given")

    if not appidentity._PSUTIL:
        return outcome.failed(
            "close_app",
            "psutil is not installed, so running applications cannot be found "
            "- run: pip install psutil",
            app=app_name,
        )

    matches = appidentity.running(app_name)

    if not matches:
        # Nothing, or nothing that is not us. Telling those two apart matters:
        # "it is not running" and "the only thing by that name is me" need
        # completely different sentences.
        including_self = appidentity.running(app_name, include_self=True)
        if any(m.is_self for m in including_self):
            return outcome.failed(
                "close_app",
                "the only thing matching that name is the assistant itself, "
                "and it will not close itself - if the user really wants the "
                "assistant closed they should close its window themselves",
                app=app_name,
            )
        return outcome.failed(
            "close_app",
            "no running application matches that name - it may already be "
            "closed, or be running under a different name",
            app=app_name,
        )

    # Group by process NAME, because twenty `opera.exe` are one application
    # with nineteen helpers, not twenty applications — and closing "Opera"
    # means all of them. `matches` is already best-first, so insertion order
    # here ranks the groups.
    by_name: dict[str, list] = {}
    for match in matches:
        by_name.setdefault(match.label, []).append(match)

    ranked = list(by_name.items())          # [(name, [matches...]), ...]
    target_name, group = ranked[0]

    # Two DIFFERENT applications that answer equally well is a question, not a
    # coin toss. Only when they tie: "discord" beating "discordcanary" on an
    # exact match is a clear winner and interrupting the user to confirm it
    # would be the assistant refusing to do an unambiguous thing.
    if len(ranked) > 1 and not confirmed_index:
        best_score = group[0].score
        tied = [name for name, ms in ranked if ms[0].score == best_score]
        if len(tied) > 1:
            return outcome.ask(
                "close_app",
                f"more than one application matches '{app_name}' equally well: "
                f"{', '.join(tied[:4])} - which one should be closed?",
                app=app_name, candidates=len(tied),
            )
        print(
            f"[ComputerControl] close_app -> {target_name} "
            f"(also matched: {', '.join(n for n, _ in ranked[1:5])})"
        )

    closed, still_open, reason = 0, 0, ""
    for match in group:
        gone, detail = appidentity.request_close(match)
        if gone:
            closed += 1
        else:
            still_open += 1
            reason = reason or detail

    if closed and not still_open:
        return outcome.done(
            "close_app", app=app_name, closed=target_name,
            processes=closed, verified=True,
        )

    if closed and still_open:
        # Partly gone. Common and benign for multi-process applications: the
        # window is shut and a background helper is taking its time. Said as
        # `unverified` because that is exactly what it is.
        return outcome.unverified(
            "close_app",
            f"{closed} of {closed + still_open} processes closed; the rest are "
            f"still running - {reason}",
            app=app_name, closed=target_name,
        )

    return outcome.failed(
        "close_app", reason or "the application did not close",
        app=app_name, matched=target_name,
    )


def _act_to_outcome(act: screenact.Act, **extra) -> str:
    """Convert input delivery into an outcome without claiming unobserved completion."""
    action_name = f"computer_control.{act.action}"
    if act.ok:
        fields: dict = {}
        if act.target:
            fields["target"] = act.target
        if act.origin:
            fields["origin"] = act.origin
        if act.point != (0, 0) or act.action in (
            "click", "double_click", "right_click", "hover", "drag"
        ):
            fields["point"] = f"{act.point[0]},{act.point[1]}"
        if act.detail:
            fields["detail"] = act.detail
        if act.warnings:
            fields["warnings"] = "; ".join(act.warnings)
        fields.update({k: v for k, v in extra.items() if v is not None})
        return outcome.unverified(
            action_name,
            "input was delivered, but the requested UI result was not observed",
            **fields,
        )
    return outcome.failed(
        action_name,
        act.error or "action failed",
        target=act.target or None,
        origin=act.origin or None,
        point=f"{act.point[0]},{act.point[1]}" if act.point != (0, 0) else None,
        warnings="; ".join(act.warnings) if act.warnings else None,
    )


def _parse_int(value, name: str) -> tuple[int | None, str | None]:
    """Parse an integer coordinate/count strictly, rejecting booleans and None."""
    if value is None or isinstance(value, bool):
        return None, f"invalid or missing integer '{name}'"
    try:
        return int(value), None
    except (TypeError, ValueError):
        return None, f"invalid integer '{name}': {value!r}"


def _parse_normalized_box(text: str, width: int, height: int) -> tuple[int, int, int, int] | None:
    """Parse a 0..1000 [ymin, xmin, ymax, xmax] response into image pixel bounds."""
    raw = (text or "").strip()
    if not raw or "NOT_FOUND" in raw.upper():
        return None
    # Accept only the exact four-coordinate protocol. Extracting the first
    # four numbers from prose (or decimals) can silently redirect a click.
    match = re.fullmatch(
        r"\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*",
        raw,
    )
    if match is None:
        return None
    ymin, xmin, ymax, xmax = (int(value) for value in match.groups())
    ymin = max(0, min(1000, ymin))
    xmin = max(0, min(1000, xmin))
    ymax = max(0, min(1000, ymax))
    xmax = max(0, min(1000, xmax))
    if ymin > ymax:
        ymin, ymax = ymax, ymin
    if xmin > xmax:
        xmin, xmax = xmax, xmin
    x1 = int(round(xmin * width / 1000.0))
    y1 = int(round(ymin * height / 1000.0))
    x2 = int(round(xmax * width / 1000.0))
    y2 = int(round(ymax * height / 1000.0))
    return x1, y1, x2, y2


def _draw_coordinate_grid(img):
    """Overlay a lightweight 0..1000 coordinate grid on `img` so vision hits in 1 pass."""
    try:
        from PIL import ImageDraw
    except Exception:
        return img
    if not hasattr(img, "size") or not hasattr(img, "mode"):
        return img
    try:
        base = img.convert("RGBA")
        overlay = base.copy()
        draw = ImageDraw.Draw(overlay)
        w, h = overlay.size
        line_color = (0, 220, 255, 70)
        pill_color = (0, 0, 0, 175)
        text_color = (0, 240, 255, 235)
        for step in range(100, 1000, 100):
            gx = int(round(w * step / 1000.0))
            gy = int(round(h * step / 1000.0))
            draw.line([(gx, 0), (gx, h)], fill=line_color, width=1)
            draw.line([(0, gy), (w, gy)], fill=line_color, width=1)
            label = str(step)
            draw.rectangle([(gx + 2, 2), (gx + 28, 16)], fill=pill_color)
            draw.text((gx + 4, 3), label, fill=text_color)
            draw.rectangle([(2, gy + 2), (28, gy + 16)], fill=pill_color)
            draw.text((4, gy + 3), label, fill=text_color)
        return overlay.convert("RGB")
    except Exception:
        return img


def _encode_vision_image(
    img, *, max_w: int | None = None, max_h: int | None = None, with_grid: bool = False
) -> tuple[bytes, str]:
    """Encode a PIL image to compact JPEG bytes (or PNG fallback) for fast vision upload."""
    work = img
    if max_w and max_h and hasattr(work, "copy") and hasattr(work, "thumbnail"):
        if work.width > max_w or work.height > max_h:
            work = work.copy()
            work.thumbnail((max_w, max_h))
    if with_grid:
        work = _draw_coordinate_grid(work)
    if hasattr(work, "convert") and getattr(work, "mode", "RGB") != "RGB":
        work = work.convert("RGB")
    buf = io.BytesIO()
    try:
        work.save(buf, format="JPEG", quality=82, optimize=False)
        return buf.getvalue(), "image/jpeg"
    except Exception:
        buf = io.BytesIO()
        work.save(buf, format="PNG")
        return buf.getvalue(), "image/png"


def _vision_locate_box(img, desc: str, gemini_mod, gtypes_mod) -> tuple[int, int, int, int] | None:
    """Ask Gemini for a normalized 0..1000 bounding box for `desc` using a gridded image."""
    image_bytes, mime_type = _encode_vision_image(img, max_w=1280, max_h=720, with_grid=True)

    prompt = (
        f"Locate the exact UI element '{desc}' in this screenshot. "
        "A 0-to-1000 coordinate grid is drawn on the image (horizontal X: 0 left to 1000 right, "
        "vertical Y: 0 top to 1000 bottom). "
        "Use the grid lines to return ONLY four integers: ymin,xmin,ymax,xmax "
        "tightly around the target button/icon+label itself, not neighboring items. "
        "If not visible, reply: NOT_FOUND"
    )
    tier = getattr(gemini_mod, "FAST_REST", getattr(gemini_mod, "FAST", "fast"))
    response = gemini_mod.call(
        [gtypes_mod.Part.from_bytes(data=image_bytes, mime_type=mime_type), prompt],
        tier=tier,
        timeout_ms=10_000,
    )
    if response is None:
        return None
    return _parse_normalized_box(response.text or "", img.width, img.height)


def _find_target(description: str) -> screenact.Target | None:
    """Locate a UI element via accessibility tree/OCR, then single-pass gridded vision."""
    desc = str(description or "").strip()
    if not desc:
        return None

    view: screenview.View | None = None
    try:
        view = screenview.look(budget_s=0.4, allow_ocr=True)
        el = view.first(desc, interactable_only=True) or view.first(desc)
        if el is not None:
            return el
    except Exception as e:
        print(f"[ComputerControl] ⚠️ screenview lookup failed: {runtime_log.format_exception(e)}")

    try:
        from google.genai import types as gtypes

        from core import gemini

        try:
            capture_monitor = screenview.monitor_rect(view) if view is not None else None
            img, monitor, px_per_unit = screenview.capture(capture_monitor)
        except Exception:
            _require_pyautogui()
            lw, lh = pyautogui.size()
            img = pyautogui.screenshot()
            monitor = {"left": 0, "top": 0, "width": int(lw), "height": int(lh)}
            px_per_unit = (img.width / float(lw)) if lw else 1.0

        img = screen_redact.redact_image(img, monitor=monitor, px_per_unit=px_per_unit)
        box = _vision_locate_box(img, desc, gemini, gtypes)
        if box is None:
            return None

        x1, y1, x2, y2 = box
        px_x = (x1 + x2) / 2.0
        px_y = (y1 + y2) / 2.0

        scale = px_per_unit if px_per_unit > 0 else 1.0
        local_x = int(round(px_x / scale))
        local_y = int(round(px_y / scale))
        monitor_width = int(monitor["width"])
        monitor_height = int(monitor["height"])
        # Monitor rectangles are half-open: the final valid pixel is width - 1.
        if monitor_width > 0:
            local_x = max(0, min(monitor_width - 1, local_x))
        if monitor_height > 0:
            local_y = max(0, min(monitor_height - 1, local_y))
        lx = int(monitor["left"]) + local_x
        ly = int(monitor["top"]) + local_y
        return screenact.Point(lx, ly, origin="vision", label=desc)

    except Exception as e:
        print(f"[ComputerControl] ⚠️ screen_find failed: {runtime_log.format_exception(e)}")

    return None


def _screen_find(description: str) -> tuple[int, int] | None:
    target = _find_target(description)
    if target is None:
        return None
    if isinstance(target, screenview.Element):
        return target.center
    return target.x, target.y


def _resolve_target(
    params: dict, *, allow_current: bool = False
) -> tuple[screenact.Target | None, str | None]:
    """Resolve explicit (x, y) or element description into a screenact.Target."""
    has_x = params.get("x") is not None
    has_y = params.get("y") is not None
    if has_x or has_y:
        x, err_x = _parse_int(params.get("x"), "x")
        if err_x:
            return None, outcome.failed("computer_control", err_x)
        y, err_y = _parse_int(params.get("y"), "y")
        if err_y:
            return None, outcome.failed("computer_control", err_y)
        assert x is not None and y is not None
        return screenact.Point(x, y, origin="user"), None

    desc = str(params.get("description") or "").strip()
    if desc:
        target = _find_target(desc)
        if target is None:
            return None, outcome.failed(
                "computer_control",
                f"element not found on screen: '{desc}'",
                description=desc,
            )
        return target, None

    if allow_current:
        return None, None
    return None, outcome.failed(
        "computer_control",
        "coordinates (x, y) or element description are required",
    )

def computer_control(
    parameters: dict,
    response=None,
    player=None,
    session_memory=None,
) -> str:
    """
    Dispatch table for all computer control actions.

    parameters keys (all optional unless noted):
      action        : (required) one of the actions listed below
      text          : text to type or paste
      x, y          : screen coordinates
      button        : 'left' | 'right' (default: left)
      keys          : hotkey string, e.g. 'ctrl+c'
      key           : single key name, e.g. 'enter'
      direction     : 'up' | 'down' | 'left' | 'right'
      amount        : scroll amount (default: 3)
      seconds       : wait duration
      title         : window title fragment for focus_window
      description   : natural-language element description for screen_find/click
      type          : data type for random_data
      field         : memory field name for user_data
      clear_first   : bool, clear field before typing (default: true)
      path          : save path for screenshot (must be inside home dir)

    Actions:
      type          — type text at cursor
      smart_type    — clear field + type (clipboard-backed)
      click         — left click
      double_click  — double left click
      right_click   — right click
      move          — move mouse
      drag          — click-drag between two points
      hotkey        — key combination
      press         — single key
      scroll        — scroll the wheel
      copy          — read clipboard
      paste         — write + paste clipboard
      screenshot    — capture screen (safe path only)
      wait          — sleep N seconds
      clear_field   — select-all + delete
      focus_window  — bring window to foreground
      screen_find   — AI element finder (returns x,y)
      screen_click  — AI element finder + click
      random_data   — generate fake form data
      user_data     — pull real data from memory
    """
    params = parameters or {}
    action = params.get("action", "").lower().strip()

    if not action:
        return "No action specified for computer_control."

    # Terminal only (never HUD) and strictly scrubbed so typed text, secrets,
    # and card numbers never hit stdout. See core/runtime_log.scrub_action_params().
    print(f"[ComputerControl] {action} {runtime_log.scrub_action_params(params)}")

    try:

        if action == "type":
            target, err = _optional_target(params)
            if err:
                return err
            raw_text = params.get("text", "")
            text_str = "" if raw_text is None else str(raw_text)
            return screen_safety.guard_action(
                action="type",
                text=text_str,
                target=target,
                description=str(params.get("description") or ""),
                run=lambda: _type(raw_text, target=target),
            )

        if action == "smart_type":
            target, err = _optional_target(params)
            if err:
                return err
            raw_text = params.get("text", "")
            text_str = "" if raw_text is None else str(raw_text)
            clear_first = params.get("clear_first", True)
            return screen_safety.guard_action(
                action="smart_type",
                text=text_str,
                target=target,
                description=str(params.get("description") or ""),
                run=lambda: _smart_type(raw_text, clear_first=clear_first, target=target),
            )

        if action in ("click", "left_click"):
            button = str(params.get("button") or "left").strip().lower()
            raw_clicks = params.get("clicks", 1)
            clicks, err_c = _parse_int(raw_clicks, "clicks")
            if err_c or clicks is None or clicks < 1:
                return outcome.failed("computer_control.click", err_c or "clicks must be >= 1")
            target, err = _resolve_target(params, allow_current=True)
            if err:
                return err
            return screen_safety.guard_action(
                action="click",
                target=target,
                description=str(params.get("description") or ""),
                run=lambda: _act_to_outcome(screenact.click(target, button=button, clicks=clicks)),
            )

        if action == "double_click":
            target, err = _resolve_target(params, allow_current=True)
            if err:
                return err
            return screen_safety.guard_action(
                action="double_click",
                target=target,
                description=str(params.get("description") or ""),
                run=lambda: _act_to_outcome(screenact.double_click(target)),
            )

        if action == "right_click":
            target, err = _resolve_target(params, allow_current=True)
            if err:
                return err
            return screen_safety.guard_action(
                action="right_click",
                target=target,
                description=str(params.get("description") or ""),
                run=lambda: _act_to_outcome(screenact.right_click(target)),
            )

        if action in ("move", "hover"):
            target, err = _resolve_target(params, allow_current=False)
            if err:
                return err
            assert target is not None
            return _act_to_outcome(screenact.hover(target))

        if action == "drag":
            x1, err1 = _parse_int(params.get("x1"), "x1")
            if err1:
                return outcome.failed("computer_control.drag", err1)
            y1, err2 = _parse_int(params.get("y1"), "y1")
            if err2:
                return outcome.failed("computer_control.drag", err2)
            x2, err3 = _parse_int(params.get("x2"), "x2")
            if err3:
                return outcome.failed("computer_control.drag", err3)
            y2, err4 = _parse_int(params.get("y2"), "y2")
            if err4:
                return outcome.failed("computer_control.drag", err4)
            assert x1 is not None and y1 is not None and x2 is not None and y2 is not None
            return screen_safety.guard_action(
                action="drag",
                description=str(params.get("description") or ""),
                run=lambda: _act_to_outcome(
                    screenact.drag(
                        screenact.Point(x1, y1, origin="user"),
                        screenact.Point(x2, y2, origin="user"),
                    )
                ),
            )

        if action == "hotkey":
            raw = params.get("keys", "")
            if isinstance(raw, str):
                keys = [k.strip() for k in raw.split("+")]
            elif isinstance(raw, (list, tuple)):
                keys = list(raw)
            else:
                return outcome.failed(
                    "computer_control.hotkey",
                    "keys must be a string or list of key names",
                )
            joined_keys = "+".join(str(k).strip() for k in keys if str(k or "").strip())
            return screen_safety.guard_action(
                action="hotkey",
                keys=joined_keys,
                run=lambda: _hotkey(*keys),
            )

        if action == "press":
            raw_key = params.get("key", "enter")
            return screen_safety.guard_action(
                action="press",
                keys=str(raw_key or ""),
                run=lambda: _press(raw_key),
            )

        if action == "scroll":
            target, err = _optional_target(params)
            if err:
                return err
            raw_amount = params.get("amount", 3)
            amount, err_a = _parse_int(raw_amount, "amount")
            if err_a or amount is None:
                return outcome.failed("computer_control.scroll", err_a or "invalid amount")
            return _act_to_outcome(
                screenact.scroll(
                    direction=str(params.get("direction") or "down"),
                    amount=amount,
                    target=target,
                )
            )

        if action == "copy":
            return _clipboard_get()

        if action == "paste":
            raw_text = params.get("text", "")
            text_str = "" if raw_text is None else str(raw_text)
            return screen_safety.guard_action(
                action="paste",
                text=text_str,
                description=str(params.get("description") or ""),
                run=lambda: _clipboard_paste(raw_text),
            )

        if action == "screenshot":
            return _screenshot(params.get("path"))

        if action == "screen_find":
            desc = str(params.get("description") or "").strip()
            if not desc:
                return outcome.failed("computer_control.screen_find", "description is required")
            target = _find_target(desc)
            if target is None:
                return outcome.failed(
                    "computer_control.screen_find",
                    f"element not found on screen: '{desc}'",
                    description=desc,
                )
            if isinstance(target, screenview.Element):
                tx, ty = target.center
                origin = "element"
            else:
                tx, ty = target.x, target.y
                origin = target.origin
            return outcome.done(
                "computer_control.screen_find",
                x=tx, y=ty, point=f"{tx},{ty}", origin=origin, description=desc,
            )

        if action == "screen_click":
            desc = str(params.get("description") or "").strip()
            if not desc:
                return outcome.failed("computer_control.screen_click", "description is required")
            target = _find_target(desc)
            if target is None:
                return outcome.failed(
                    "computer_control.screen_click",
                    f"element not found on screen: '{desc}'",
                    description=desc,
                )
            return screen_safety.guard_action(
                action="screen_click",
                target=target,
                description=desc,
                run=lambda: _act_to_outcome(screenact.click(target)),
            )

        if action == "wait":
            secs = float(params.get("seconds", 1.0))
            secs = min(secs, 30.0)
            time.sleep(secs)
            return f"Waited {secs}s"

        if action == "clear_field":
            target, err = _optional_target(params)
            if err:
                return err
            return screen_safety.guard_action(
                action="clear_field",
                target=target,
                description=str(params.get("description") or ""),
                run=lambda: _clear_field(target=target),
            )

        if action == "focus_window":
            return _focus_window(params.get("title", ""))

        if action in ("close_app", "close_application", "quit_app"):
            return _close_app(
                params.get("app_name") or params.get("text") or "",
                confirmed_index=params.get("confirmed"),
            )

        if action == "random_data":
            dt = str(params.get("type", "name"))
            result = _random_data(dt)
            safe_dt = runtime_log.scrub_log_text(dt, max_len=40)
            print(
                f"[ComputerControl] random {safe_dt} -> "
                f"{runtime_log.describe_redacted_text(result)}"
            )
            return result

        if action == "user_data":
            field = str(params.get("field", "name"))
            profile = _user_profile()
            value = profile.get(field, "")
            if not value:
                value = _random_data(field)
                safe_field = runtime_log.scrub_log_text(field, max_len=40)
                print(
                    f"[ComputerControl] ⚠️ No '{safe_field}' in memory, using random "
                    f"{runtime_log.describe_redacted_text(value)}"
                )
            return value

        return f"Unknown action: '{action}'"

    except Exception as e:
        safe_err = runtime_log.format_exception(e)
        print(f"[ComputerControl] ❌ {action}: {safe_err}")
        return f"computer_control '{action}' failed: {safe_err}"


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "computer_control",
    "description": (
        "Direct computer control: type, click, hotkeys, scroll, move mouse, "
        "screenshots, find elements on screen, and CLOSE an application. "
        "Use action='close_app' with 'app_name' whenever the user asks to "
        "close, quit or exit a program - 'close Spotify', 'quit Chrome'. "
        "Always name the application in 'app_name'; there is no action that "
        "closes 'whatever is in front', because that is usually the assistant. "
        "To OPEN an application use the open_app tool instead. "
        "Read the status the tool returns: 'done' means it was confirmed, "
        "'unverified' means it was requested and could NOT be confirmed - say "
        "so rather than claiming success - and 'ask' means nothing was done "
        "and the question must go to the user first."
    ),
    # Used in place of `description` only when a small model is on a tool
    # budget - Gemini still gets the full text. See providers/schema.py.
    "brief": (
        "Controls the computer: type, click, hotkeys, scroll, screenshots, and close_app to close a named application (put its name in 'app_name'). Use open_app to open one."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "type | smart_type | click | double_click | right_click | move | hover | drag | hotkey | press | scroll | copy | paste | screenshot | wait | clear_field | focus_window | close_app | screen_find | screen_click | random_data | user_data"
            },
            "app_name": {
                "type": "STRING",
                "description": (
                    "For close_app: the application to close, named as the "
                    "user said it. Any application running on the machine "
                    "works - there is no fixed list. Never leave this empty."
                )
            },
            "confirmed": {
                "type": "BOOLEAN",
                "description": (
                    "For close_app: set true only after the tool asked which "
                    "application was meant AND the user answered. Pass their "
                    "answer in 'app_name'."
                )
            },
            "text": {
                "type": "STRING",
                "description": "Text to type or paste"
            },
            "x": {
                "type": "INTEGER",
                "description": "X coordinate"
            },
            "y": {
                "type": "INTEGER",
                "description": "Y coordinate"
            },
            "x1": {
                "type": "INTEGER",
                "description": "Start X coordinate for drag"
            },
            "y1": {
                "type": "INTEGER",
                "description": "Start Y coordinate for drag"
            },
            "x2": {
                "type": "INTEGER",
                "description": "End X coordinate for drag"
            },
            "y2": {
                "type": "INTEGER",
                "description": "End Y coordinate for drag"
            },
            "button": {
                "type": "STRING",
                "description": "Mouse button for click: left | right | middle (default: left)"
            },
            "clicks": {
                "type": "INTEGER",
                "description": "Number of clicks for click action (default: 1)"
            },
            "keys": {
                "type": "STRING",
                "description": "Key combination e.g. 'ctrl+c'"
            },
            "key": {
                "type": "STRING",
                "description": "Single key e.g. 'enter'"
            },
            "direction": {
                "type": "STRING",
                "description": "up | down | left | right"
            },
            "amount": {
                "type": "INTEGER",
                "description": "Scroll amount (default: 3)"
            },
            "seconds": {
                "type": "NUMBER",
                "description": "Seconds to wait"
            },
            "title": {
                "type": "STRING",
                "description": "Window title for focus_window"
            },
            "description": {
                "type": "STRING",
                "description": "Element description for screen_find/screen_click"
            },
            "type": {
                "type": "STRING",
                "description": "Data type for random_data"
            },
            "field": {
                "type": "STRING",
                "description": "Field for user_data: name|email|city"
            },
            "clear_first": {
                "type": "BOOLEAN",
                "description": "Clear field before typing (default: true)"
            },
            "path": {
                "type": "STRING",
                "description": "Save path for screenshot"
            }
        },
        "required": [
            "action"
        ]
    },
    "handler": computer_control,
}
