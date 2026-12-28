"""
core/screen_redact.py — best-effort screenshot redaction for sensitive windows.

Masks the assistant's own windows (`screenview.own_window_rects()`) and visible
password-manager windows (z-order aware, subtracting opaque occluders above
them) before screenshots are sent to Gemini vision or saved for inspection.

Design rules:
  • Pure Python using existing dependencies (stdlib + Pillow/psutil if present).
  • Never crashes: any window-enumeration or attribute error falls back cleanly
    to `screenview.own_window_rects()` (and finally `[]`).
  • Does not mutate the caller's PIL Image in place.
"""

from __future__ import annotations

import math
import platform
from typing import Any, Iterable, Optional

from core import runtime_log, screenview
from core.appidentity import fold

Rect = tuple[int, int, int, int]  # (left, top, width, height) in logical/mouse units
WindowInfo = tuple[int, str, str, Rect, bool]  # (pid, process_name, title, rect, is_opaque)

_OS = {"Windows": "windows", "Darwin": "mac"}.get(platform.system(), "linux")
_LOG = runtime_log.get_logger("screen_redact")

_REDACT_COLOR: tuple[int, int, int] = (0, 0, 0)
_MAX_VISIBLE_RECTS = 256

# Executable stems (folded via appidentity.fold) belonging to known password managers
# and OS credential prompts.
_PASSWORD_MANAGER_EXES = frozenset(
    {
        "1password",
        "1passwordbrowsersupport",
        "agilebits",
        "bitwarden",
        "keepass",
        "keepassxc",
        "keepass2",
        "dashlane",
        "lastpass",
        "nordpass",
        "protonpass",
        "enpass",
        "roboform",
        "keeper",
        "keeperpasswordmanager",
        "keychainaccess",
        "seahorse",
        "gnomekeyringprompt",
        "kwalletmanager",
        "kwalletmanager5",
        "credentialuibroker",
    }
)

# Distinct folded prefixes for versioned/packaged desktop binaries (e.g. 1password7,
# bitwardendesktop). Kept specific to avoid matching unrelated tools.
_PASSWORD_MANAGER_PREFIXES = (
    "1password",
    "bitwarden",
    "keepass",
    "dashlane",
    "lastpass",
    "nordpass",
    "protonpass",
    "keeperpasswordmanager",
    "kwalletmanager",
    "gnomekeyringprompt",
    "credentialuibroker",
)

# Unambiguous product/prompt names checked against folded window titles to catch
# browser vault popups and UWP credential hosts (e.g. ApplicationFrameHost).
_PASSWORD_MANAGER_TITLE_MARKERS = (
    "1password",
    "bitwarden",
    "keepass",
    "dashlane",
    "lastpass",
    "nordpass",
    "protonpass",
    "enpass",
    "roboform",
    "keeperpasswordmanager",
    "windowssecurity",
)


def is_password_manager_window(process_name: str, title: str = "") -> bool:
    """Return True if a window appears to belong to a password manager or credential prompt."""
    stem = fold(str(process_name or "").rsplit(".", 1)[0])
    if stem:
        if stem in _PASSWORD_MANAGER_EXES:
            return True
        if any(stem.startswith(prefix) for prefix in _PASSWORD_MANAGER_PREFIXES):
            return True
    folded_title = fold(title)
    if folded_title:
        if any(marker in folded_title for marker in _PASSWORD_MANAGER_TITLE_MARKERS):
            return True
    return False


def _subtract_rect(target: Rect, cutter: Rect) -> list[Rect]:
    """Return the non-overlapping visible strips of `target` not covered by `cutter`."""
    tl, tt, tw, th = target
    cl, ct, cw, ch = cutter
    if tw <= 0 or th <= 0:
        return []
    if cw <= 0 or ch <= 0:
        return [target]

    tr, tb = tl + tw, tt + th
    cr, cb = cl + cw, ct + ch

    il = max(tl, cl)
    it = max(tt, ct)
    ir = min(tr, cr)
    ib = min(tb, cb)
    if ir <= il or ib <= it:
        return [target]

    strips: list[Rect] = []
    if it > tt:
        strips.append((tl, tt, tw, it - tt))
    if ib < tb:
        strips.append((tl, ib, tw, tb - ib))
    if il > tl:
        strips.append((tl, it, il - tl, ib - it))
    if ir < tr:
        strips.append((ir, it, tr - ir, ib - it))
    return strips


def visible_sensitive_rects(windows_front_to_back: Iterable[WindowInfo]) -> list[Rect]:
    """Compute visible (unoccluded) rects for own and password-manager windows.

    `windows_front_to_back` must be ordered from topmost (front) to bottommost (back).
    Opaque windows above a sensitive window carve out the covered area so a benign
    foreground window is not blacked out, while non-opaque/layered overlays never
    hide a sensitive window beneath them.
    """
    occluders: list[Rect] = []
    out: list[Rect] = []

    for pid, process_name, title, rect, is_opaque in windows_front_to_back:
        rl, rt, rw, rh = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        if rw <= 0 or rh <= 0:
            continue
        cur: Rect = (rl, rt, rw, rh)

        is_sensitive = (
            bool(pid) and screenview.is_own_pid(int(pid))
        ) or is_password_manager_window(process_name, title)
        if is_sensitive:
            remaining = [cur]
            for occ in occluders:
                next_remaining: list[Rect] = []
                for piece in remaining:
                    next_remaining.extend(_subtract_rect(piece, occ))
                    if len(next_remaining) >= _MAX_VISIBLE_RECTS:
                        break
                remaining = next_remaining
                if not remaining:
                    break
            for piece in remaining:
                out.append(piece)
                if len(out) >= _MAX_VISIBLE_RECTS:
                    return out

        if is_opaque:
            occluders.append(cur)

    return out


def map_rect_to_image(
    rect: Rect,
    monitor: dict[str, Any],
    px_per_unit: float,
    img_size: tuple[int, int],
) -> Optional[tuple[int, int, int, int]]:
    """Map a logical/mouse `(l, t, w, h)` rect to a clipped half-open pixel box `(x1, y1, x2, y2)`."""
    img_w, img_h = int(img_size[0]), int(img_size[1])
    if img_w <= 0 or img_h <= 0:
        return None
    rl, rt, rw, rh = (float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3]))
    if rw <= 0 or rh <= 0:
        return None

    scale = float(px_per_unit) if px_per_unit and px_per_unit > 0 else 1.0
    ml = float(monitor.get("left", 0) or 0)
    mt = float(monitor.get("top", 0) or 0)

    # floor on min edge, ceil on max edge so fractional DPI never leaves a 1-px sliver.
    x1 = max(0, min(img_w, math.floor((rl - ml) * scale)))
    y1 = max(0, min(img_h, math.floor((rt - mt) * scale)))
    x2 = max(0, min(img_w, math.ceil((rl + rw - ml) * scale)))
    y2 = max(0, min(img_h, math.ceil((rt + rh - mt) * scale)))
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2, y2


def _process_name_cached(pid: int, cache: dict[int, str]) -> str:
    if pid <= 0:
        return ""
    if pid not in cache:
        try:
            import psutil

            cache[pid] = str(psutil.Process(pid).name() or "")
        except Exception:
            cache[pid] = ""
    return cache[pid]


def _enumerate_windows_windows() -> Optional[list[WindowInfo]]:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wintypes.LONG

    dwmapi: Any = None
    try:
        dwmapi = ctypes.WinDLL("dwmapi")
        dwmapi.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
    except Exception:
        dwmapi = None

    gwl_exstyle = -20
    ws_ex_layered = 0x00080000
    ws_ex_transparent = 0x00000020
    dwmwa_cloaked = 14

    scale = screenview.scale_factor()
    if not scale or scale <= 0:
        scale = 1.0

    found: list[WindowInfo] = []
    names: dict[int, str] = {}
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _visit(hwnd: int, _param: int) -> bool:
        try:
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return True
            if dwmapi is not None:
                cloaked = wintypes.DWORD(0)
                hr = dwmapi.DwmGetWindowAttribute(
                    hwnd,
                    dwmwa_cloaked,
                    ctypes.byref(cloaked),
                    ctypes.sizeof(cloaked),
                )
                if hr == 0 and cloaked.value != 0:
                    return True
            rect = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return True
            w = rect.right - rect.left
            h = rect.bottom - rect.top
            if w <= 0 or h <= 0:
                return True

            pid_val = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
            pid = int(pid_val.value)
            proc_name = _process_name_cached(pid, names)

            title = ""
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value or ""

            ex_style = int(user32.GetWindowLongW(hwnd, gwl_exstyle))
            is_opaque = not bool(ex_style & (ws_ex_layered | ws_ex_transparent))

            logical_rect: Rect = (
                int(round(rect.left * scale)),
                int(round(rect.top * scale)),
                int(round(w * scale)),
                int(round(h * scale)),
            )
            found.append((pid, proc_name, title, logical_rect, is_opaque))
        except Exception:
            pass
        return True

    user32.EnumWindows(callback_type(_visit), 0)
    return found


def _enumerate_windows_mac() -> Optional[list[WindowInfo]]:
    import Quartz

    options = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
    info = Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID)
    found: list[WindowInfo] = []
    for entry in info or []:
        try:
            alpha = float(entry.get("kCGWindowAlpha", 1.0))
            if alpha <= 0.01:
                continue
            bounds = entry.get("kCGWindowBounds") or {}
            rect: Rect = (
                int(bounds.get("X", 0)),
                int(bounds.get("Y", 0)),
                int(bounds.get("Width", 0)),
                int(bounds.get("Height", 0)),
            )
            if rect[2] <= 0 or rect[3] <= 0:
                continue
            layer = int(entry.get("kCGWindowLayer", 0))
            pid = int(entry.get("kCGWindowOwnerPID", 0))
            owner = str(entry.get("kCGWindowOwnerName") or "")
            title = str(entry.get("kCGWindowName") or "")
            is_opaque = alpha >= 0.99 and layer == 0
            found.append((pid, owner, title, rect, is_opaque))
        except Exception:
            continue
    return found


def _enumerate_windows_linux() -> Optional[list[WindowInfo]]:
    disp = screenview._x11_display()
    if disp is None:
        return None
    try:
        from Xlib import X

        root = disp.screen().root
        stacking = root.get_full_property(
            disp.intern_atom("_NET_CLIENT_LIST_STACKING"),
            X.AnyPropertyType,
        )
        if stacking is None:
            return None
        name_atom = disp.intern_atom("_NET_WM_NAME")
        found: list[WindowInfo] = []
        names: dict[int, str] = {}
        # _NET_CLIENT_LIST_STACKING is bottom-to-top; reverse for front-to-back.
        for wid in reversed(list(stacking.value)):
            try:
                window = disp.create_resource_object("window", int(wid))
                attrs = window.get_attributes()
                if attrs.map_state != X.IsViewable:
                    continue
                geometry = window.get_geometry()
                origin = window.translate_coords(root, 0, 0)
                rect: Rect = (
                    -int(origin.x),
                    -int(origin.y),
                    int(geometry.width),
                    int(geometry.height),
                )
                if rect[2] <= 0 or rect[3] <= 0:
                    continue
                pid = screenview._x11_pid(disp, window)
                proc_name = _process_name_cached(pid, names)
                title = ""
                prop = window.get_full_property(name_atom, X.AnyPropertyType)
                if prop is not None and prop.value:
                    val = prop.value
                    title = val.decode("utf-8", "replace") if isinstance(val, bytes) else str(val)
                found.append((pid, proc_name, title, rect, True))
            except Exception:
                continue
        return found
    finally:
        disp.close()


def _enumerate_windows_front_to_back() -> Optional[list[WindowInfo]]:
    try:
        if _OS == "windows":
            return _enumerate_windows_windows()
        if _OS == "mac":
            return _enumerate_windows_mac()
        return _enumerate_windows_linux()
    except Exception as exc:
        _LOG.warning(f"window enumeration failed: {runtime_log.format_exception(exc)}")
        return None


def sensitive_rects() -> list[Rect]:
    """Return logical/mouse rects for visible own and password-manager windows. Never raises."""
    windows = _enumerate_windows_front_to_back()
    if windows is not None:
        try:
            return visible_sensitive_rects(windows)
        except Exception as exc:
            _LOG.warning(f"occlusion filter failed: {runtime_log.format_exception(exc)}")
    try:
        return list(screenview.own_window_rects())
    except Exception as exc:
        _LOG.warning(f"own_window_rects fallback failed: {runtime_log.format_exception(exc)}")
        return []


def _fill_for_mode(mode: str, color: tuple[int, int, int]) -> Any:
    if mode == "RGBA":
        return (color[0], color[1], color[2], 255)
    if mode == "LA":
        return (0, 255)
    if mode == "L":
        return 0
    return color


def redact_image(
    img: Any,
    *,
    monitor: dict[str, Any],
    px_per_unit: float = 1.0,
    rects: Optional[list[Rect]] = None,
    color: tuple[int, int, int] = _REDACT_COLOR,
) -> Any:
    """Return a copy of `img` with sensitive window regions filled solid, or `img` unchanged."""
    if not (hasattr(img, "size") and hasattr(img, "copy") and hasattr(img, "paste")):
        return img
    try:
        candidates = rects if rects is not None else sensitive_rects()
        if not candidates:
            return img
        boxes: list[tuple[int, int, int, int]] = []
        for rect in candidates:
            box = map_rect_to_image(rect, monitor, px_per_unit, img.size)
            if box is not None:
                boxes.append(box)
        if not boxes:
            return img
        work = img.copy()
        fill = _fill_for_mode(str(getattr(work, "mode", "RGB")), color)
        for box in boxes:
            work.paste(fill, box)
        return work
    except Exception as exc:
        _LOG.warning(f"image redaction failed: {runtime_log.format_exception(exc)}")
        return img
