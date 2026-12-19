"""
Single-window YouTube Music desktop/PWA app controller for openagent.

Hybrid architecture (zero new dependencies, single existing app window):
- Transport (play, pause, play_pause, next, previous, stop) & now_playing:
    Uses the warm Windows SMTC bridge (`plugins/_ytm_smtc.py`) matched to the
    exact YouTube Music AppID for locale-independent status enums, authoritative
    track + artist metadata, zero focus steal, and ~2-45 ms warm latency.
    `mute` (not exposed by SMTC) stays on the focused-window `m` shortcut.
- Navigation (home, library, liked, play_liked, playlist, play_playlist, search):
    Uses the existing YouTube Music app window ONLY (never browser tabs or
    duplicate windows), checks the live `RootWebArea` URL via UIA (~18 ms) to
    prevent skipping Library on Home/Search, invokes exact playlist/Play buttons
    when the DOM is exposed (falling back to owned-popup Ctrl+F otherwise), and
    verifies playback strictly via SMTC `PlaybackStatus == 'playing'`.
- Replies & logging:
    Returns machine-shaped `core.outcome` facts to Gemini and writes separate,
    concise human-readable text to `player.write_log(...)`.
"""

from __future__ import annotations

import contextlib
import ctypes
import platform
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from core import appidentity, outcome
from core.lazyimport import LazyModule, installed
from core.runtime_log import get_logger
from plugins import _ytm_smtc

_OS = platform.system()
_LOG = get_logger("youtube_music")

_PYAUTOGUI = installed("pyautogui")
_PYPERCLIP = installed("pyperclip")


def _configure_pyautogui(module) -> None:
    module.FAILSAFE = True
    module.PAUSE = 0.04


pyautogui = LazyModule("pyautogui", _configure_pyautogui)
pyperclip = LazyModule("pyperclip")

_ACTION_LOCK = threading.Lock()

# Browser product suffixes appended to ordinary browser tab titles, never to
# standalone installed PWA app windows.
_BROWSER_TAB_SUFFIXES = (
    " - google chrome",
    " - chrome",
    " - microsoft edge",
    " - edge",
    " - mozilla firefox",
    " \u2014 mozilla firefox",
    " - firefox",
    " - brave",
    " - opera",
    " - vivaldi",
    " - chromium",
    " - safari",
)

# Strict allowlist for Windows StartApps AppID passed to shell:AppsFolder\<id>.
_APP_ID_RE = re.compile(r"^[A-Za-z0-9._!-]{1,200}$")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")

_MAX_QUERY_LEN = 200
_APP_ID_TIMEOUT_S = 15
_LAUNCH_TIMEOUT_S = 12.0
_CACHED_APP_ID = ""
_LAUNCH_POLL_S = 0.25
_KEY_SETTLE_S = 0.08
_PASTE_SETTLE_S = 0.15
_SEARCH_OPEN_WAIT_S = 0.25
_SEARCH_LOAD_TIMEOUT_S = 3.0
_LIBRARY_LOAD_TIMEOUT_S = 1.5
_PLAYLIST_LOAD_TIMEOUT_S = 1.5
_FIND_OPEN_WAIT_S = 0.20
_FIND_MATCH_WAIT_S = 0.15
_PLAY_VERIFY_TIMEOUT_S = 4.0
_PAUSE_VERIFY_TIMEOUT_S = 1.5
_TRACK_CHANGE_TIMEOUT_S = 2.0
_ADAPTIVE_POLL_S = 0.10
_VERIFY_POLL_S = 0.15
_APP_READY_WAIT_S = 1.5
_CHORD_WAIT_S = 0.12

# Generic or queue-management button names that must not be mistaken for a
# search-result track Play button (bare "Play" hits the bottom mini-player).
_EXCLUDED_PLAY_LABELS = frozenset(
    {
        "play",
        "play all",
        "play next",
        "play later",
        "play radio",
        "play/pause",
        "play pause",
        "play previous",
        "play queue",
    }
)
_QUERY_TOKEN_RE = re.compile(r"[a-z0-9]+")

_ACTION_ALIASES: dict[str, str] = {
    "play_pause": "play_pause",
    "playpause": "play_pause",
    "toggle": "play_pause",
    "toggle_playback": "play_pause",
    "play": "play",
    "resume": "play",
    "pause": "pause",
    "next": "next",
    "skip": "next",
    "skip_song": "next",
    "next_song": "next",
    "next_track": "next",
    "previous": "previous",
    "prev": "previous",
    "back": "previous",
    "previous_song": "previous",
    "prev_song": "previous",
    "previous_track": "previous",
    "stop": "stop",
    "mute": "mute",
    "unmute": "mute",
    "toggle_mute": "mute",
    "search": "search",
    "find": "search",
    "play_song": "play_song",
    "search_playlist": "search_playlist",
    "find_playlist": "search_playlist",
    "playlist": "playlist",
    "open_playlist": "playlist",
    "my_playlist": "playlist",
    "library_playlist": "playlist",
    "play_playlist": "play_playlist",
    "start_playlist": "play_playlist",
    "play_my_playlist": "play_playlist",
    "play_liked": "play_liked",
    "play_liked_music": "play_liked",
    "play_liked_songs": "play_liked",
    "home": "home",
    "go_home": "home",
    "library": "library",
    "go_library": "library",
    "open_library": "library",
    "liked": "liked",
    "liked_music": "liked",
    "liked_songs": "liked",
    "liked_list": "liked",
    "likes": "liked",
    "open_liked": "liked",
    "now_playing": "now_playing",
    "current": "now_playing",
    "current_song": "now_playing",
    "what_is_playing": "now_playing",
    "status": "now_playing",
    "focus": "focus",
    "show": "focus",
    "open": "open",
    "launch": "open",
}

_TRANSPORT_ACTIONS = frozenset({"play_pause", "play", "pause", "next", "previous", "stop", "mute"})
_NAV_ACTIONS = frozenset({"home", "library", "liked"})
_SMTC_CMD_MAP: dict[str, str] = {
    "play": "play",
    "pause": "pause",
    "play_pause": "toggle",
    "next": "next",
    "previous": "previous",
    "stop": "stop",
}
_MEDIA_KEY_FALLBACK: dict[str, str] = {
    "play_pause": "playpause",
    "play": "playpause",
    "pause": "playpause",
    "next": "nexttrack",
    "previous": "prevtrack",
    "stop": "stop",
}

PLUGIN = {
    "name": "youtube_music",
    "description": (
        "Controls the installed YouTube Music desktop/PWA app window directly. "
        "Use for ANY YouTube Music command: pause, resume/play, toggle playback, "
        "skip/next song, previous song, stop, mute, check what song is playing "
        "(now_playing), focus/show the app, go to Home (home), go to Library "
        "(library), open Liked Music / liked list (liked), play Liked Music "
        "(play_liked), open a playlist from Library (playlist), play a playlist "
        "from Library in one step (play_playlist — checks Library FIRST inside "
        "the app and verifies audio playback via Windows SMTC), explicitly "
        "search for a playlist across YouTube Music (search_playlist), or "
        "search for songs/artists inside the app (search / play_song). "
        "ALWAYS reuses the already-open YouTube Music app window and NEVER opens "
        "a browser tab (never open music.youtube.com in browser_control) or a "
        "second YouTube Music window. "
        "Only state playback started when the tool returns status=done with "
        "playing=true. Do NOT use browser_control, open_app, youtube_video, or "
        "computer_settings for YouTube Music commands."
    ),
    "brief": (
        "Controls the YouTube Music app window: play_pause, play, pause, next, "
        "previous, stop, mute, home, library, liked, play_liked, playlist, "
        "play_playlist, search_playlist, search, now_playing, focus, open."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "One of: play_pause | play | pause | next | previous | stop | "
                    "mute | home | library | liked | play_liked | playlist | "
                    "play_playlist | search_playlist | search | play_song | "
                    "now_playing | focus | open"
                ),
            },
            "query": {
                "type": "STRING",
                "description": (
                    "Playlist name (for playlist / play_playlist / search_playlist) "
                    "or song/artist/album query (for search / play_song)."
                ),
            },
            "autoplay": {
                "type": "BOOLEAN",
                "description": "When using action='playlist', set true to also press Play.",
            },
        },
        "required": ["action"],
    },
}


@dataclass(frozen=True)
class YtmWindow:
    hwnd: int
    pid: int
    title: str


def _normalize_action(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    key = raw.strip().lower().replace("-", "_").replace(" ", "_")
    return _ACTION_ALIASES.get(key, "")


def _sanitize_query(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    cleaned = _CTRL_CHARS_RE.sub(" ", raw)
    cleaned = " ".join(cleaned.split()).strip()
    if len(cleaned) > _MAX_QUERY_LEN:
        cleaned = cleaned[:_MAX_QUERY_LEN].strip()
    return cleaned


def _format_track(title: str, artist: str) -> str:
    t = (title or "").strip()
    a = (artist or "").strip()
    if t and a:
        return f"{t} by {a}"
    return t or a


def _is_ytm_app_window_title(title: str) -> bool:
    """Return True only for a standalone YouTube Music app window title."""
    stripped = (title or "").strip()
    if not stripped:
        return False
    lowered = stripped.casefold()
    if "youtube music" not in lowered:
        return False
    return not any(lowered.endswith(suffix) for suffix in _BROWSER_TAB_SUFFIXES)


_UIA_STATUS_SUFFIX_RE = re.compile(
    r"\s*-\s*(?:audio playing|audio muted|high memory usage.*|memory usage.*)\s*$",
    re.IGNORECASE,
)


def _strip_edge_tab_status(text: str) -> str:
    """Strip Edge tab status suffixes (e.g. ' - Audio playing - High memory usa...')."""
    cleaned = (text or "").strip()
    while True:
        updated = _UIA_STATUS_SUFFIX_RE.sub("", cleaned).strip()
        if updated == cleaned:
            return cleaned
        cleaned = updated


def _parse_track_from_title(title: str) -> str:
    """Extract the track/page label from a YouTube Music PWA window title."""
    raw = _strip_edge_tab_status(title)
    if not raw or raw.casefold() == "youtube music":
        return ""

    cleaned = raw
    for sep in (" | ", " - ", " \u2013 ", " \u2014 "):
        if cleaned.casefold().endswith(f"{sep}youtube music"):
            cleaned = cleaned[: -len(f"{sep}youtube music")].strip()
            break
    for sep in (" - ", " | ", " \u2013 ", " \u2014 "):
        if cleaned.casefold().startswith(f"youtube music{sep}"):
            cleaned = cleaned[len(f"youtube music{sep}") :].strip()
            break
    if cleaned.casefold() in ("", "youtube music", "search", "home", "explore", "library"):
        return ""
    return cleaned


def _parse_ytm_url(url: str) -> tuple[str, dict[str, list[str]]] | None:
    """Parse a strict https://music.youtube.com URL into (path, query_dict) or None."""
    raw = (url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    if parsed.scheme.casefold() != "https":
        return None
    host = (parsed.hostname or "").casefold().rstrip(".")
    if host != "music.youtube.com":
        return None
    return (parsed.path or "/", parse_qs(parsed.query or ""))


def _is_on_target_playlist_url(
    url: str,
    target_name: str,
    *,
    is_liked: bool,
    page_title: str = "",
) -> bool:
    """Return True strictly when `url` is already the target playlist page on YTM."""
    parsed = _parse_ytm_url(url)
    if parsed is None:
        return False
    path, qs = parsed
    if path.rstrip("/") != "/playlist":
        return False
    if is_liked:
        return qs.get("list") == ["LM"]
    page_label = _parse_track_from_title(page_title).casefold()
    target_fold = target_name.strip().casefold()
    if not page_label or not target_fold:
        return False
    return page_label == target_fold or page_label.startswith(f"{target_fold} ")


def _is_playlist_url(url: str) -> bool:
    parsed = _parse_ytm_url(url)
    if parsed is None:
        return False
    path, qs = parsed
    return path.rstrip("/") == "/playlist" and bool(qs.get("list"))


def _is_search_url(url: str) -> bool:
    parsed = _parse_ytm_url(url)
    if parsed is None:
        return False
    path, _qs = parsed
    return path.rstrip("/") == "/search"


def _rank_search_play_button(name: str, query: str) -> int:
    """Score a UIA button name on a YTM search page (0 = reject, higher = better)."""
    cleaned = (name or "").strip()
    if not cleaned:
        return 0
    low = cleaned.casefold()
    if low in _EXCLUDED_PLAY_LABELS or low.startswith("pause "):
        return 0
    if not low.startswith("play "):
        return 0
    label = cleaned[5:].strip()
    if not label:
        return 0
    query_fold = (query or "").strip().casefold()
    if not query_fold:
        return 1
    label_fold = label.casefold()
    if label_fold == query_fold:
        return 4
    if (
        label_fold.startswith(f"{query_fold} ")
        or label_fold.startswith(f"{query_fold}(")
        or label_fold.startswith(f"{query_fold}-")
    ):
        return 3
    query_tokens = set(_QUERY_TOKEN_RE.findall(query_fold))
    label_tokens = set(_QUERY_TOKEN_RE.findall(label_fold))
    if query_tokens and query_tokens.issubset(label_tokens):
        return 2
    return 1


def _wake_chromium_uia(hwnd: int) -> None:
    """Ask a running Chromium/Edge PWA window to expose its accessibility tree (bounded)."""
    if _OS != "Windows" or not hwnd:
        return
    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        # EVENT_SYSTEM_ALERT = 0x0002, WM_GETOBJECT = 0x003D, OBJID_CLIENT = -4, SMTO_ABORTIFHUNG = 0x0002
        user32.NotifyWinEvent(0x0002, wintypes.HWND(hwnd), -4, 0)
        result = ctypes.c_size_t(0)
        user32.SendMessageTimeoutW(
            wintypes.HWND(hwnd),
            0x003D,
            0,
            -4,
            0x0002,
            400,
            ctypes.byref(result),
        )
    except Exception:
        return


@contextlib.contextmanager
def _com_initialized():
    """Initialize COM on the current worker thread for UIAutomation calls."""
    import comtypes

    initialized = False
    try:
        comtypes.CoInitialize()
        initialized = True
    except OSError:
        # Already initialized with a different COM apartment (e.g. MTA); proceed.
        initialized = False
    try:
        yield
    finally:
        if initialized:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass


def _read_root_url_and_title(hwnd: int) -> tuple[str, str]:
    """Read (url, title) from Edge PWA's RootWebArea Document element (~18 ms)."""
    if _OS != "Windows" or not hwnd:
        return ("", "")
    try:
        import comtypes.client

        with _com_initialized():
            mod = comtypes.client.GetModule("UIAutomationCore.dll")
            uia = comtypes.client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=mod.IUIAutomation,
            )
            root = uia.ElementFromHandle(hwnd)
            if not root:
                return ("", "")
            doc_cond = uia.CreatePropertyCondition(
                mod.UIA_ControlTypePropertyId, mod.UIA_DocumentControlTypeId
            )
            doc = root.FindFirst(4, doc_cond)
            if not doc:
                _wake_chromium_uia(hwnd)
                doc = root.FindFirst(4, doc_cond)
            if not doc:
                return ("", "")
            title = (doc.CurrentName or "").strip()
            url = ""
            try:
                vp = doc.GetCurrentPattern(mod.UIA_ValuePatternId)
                if vp is not None:
                    val = vp.QueryInterface(mod.IUIAutomationValuePattern).CurrentValue
                    if isinstance(val, str):
                        url = val.strip()
            except Exception:
                url = ""
            return (url, title)
    except Exception:
        return ("", "")


def _read_uia_shell_info(hwnd: int) -> tuple[str, bool | None]:
    """Fallback shell reader returning (track_title, is_playing_or_none)."""
    if _OS != "Windows" or not hwnd:
        return ("", None)
    try:
        import comtypes.client

        with _com_initialized():
            mod = comtypes.client.GetModule("UIAutomationCore.dll")
            uia = comtypes.client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=mod.IUIAutomation,
            )
            root = uia.ElementFromHandle(hwnd)
            if not root:
                return ("", None)
            arr = root.FindAll(4, uia.CreateTrueCondition())
            track = ""
            saw_ytm_shell = False
            is_playing = False
            is_muted = False
            for i in range(min(arr.Length, 100)):
                item = arr.GetElement(i)
                name = (item.CurrentName or "").strip()
                lowered = name.casefold()
                if "youtube music" in lowered:
                    if " - audio playing" in lowered:
                        saw_ytm_shell = True
                        is_playing = True
                    elif " - audio muted" in lowered:
                        saw_ytm_shell = True
                        is_muted = True
                    elif " | youtube music" in lowered or " - youtube music" in lowered:
                        saw_ytm_shell = True
                    if not track:
                        parsed = _parse_track_from_title(name)
                        if parsed:
                            track = parsed
                if track and is_playing:
                    break
        if is_playing:
            return (track, True)
        if is_muted or not saw_ytm_shell:
            return (track, None)
        return (track, False)
    except Exception:
        return ("", None)


def _invoke_uia_control(
    hwnd: int,
    *,
    exact_names: tuple[str, ...] = (),
    prefix_name: str = "",
    control_types: tuple[int, ...] = (50000, 50005),
) -> bool:
    """Invoke a matching UIA Button/Hyperlink inside `hwnd` when Edge exposes the web DOM."""
    if _OS != "Windows" or not hwnd:
        return False
    try:
        import comtypes.client

        with _com_initialized():
            mod = comtypes.client.GetModule("UIAutomationCore.dll")
            uia = comtypes.client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=mod.IUIAutomation,
            )
            root = uia.ElementFromHandle(hwnd)
            if not root:
                return False

            # Wake Chromium only if the Document element is not yet exposed.
            doc_cond = uia.CreatePropertyCondition(
                mod.UIA_ControlTypePropertyId, mod.UIA_DocumentControlTypeId
            )
            if not root.FindFirst(4, doc_cond):
                _wake_chromium_uia(hwnd)
                if not root.FindFirst(4, doc_cond):
                    return False

            exact_set = {n.strip().casefold() for n in exact_names if n.strip()}
            pref = prefix_name.strip().casefold()
            best_item = None
            best_rank = 0

            for ctype in control_types:
                cond = uia.CreatePropertyCondition(mod.UIA_ControlTypePropertyId, ctype)
                arr = root.FindAll(4, cond)
                for i in range(min(arr.Length, 400)):
                    item = arr.GetElement(i)
                    name = (item.CurrentName or "").strip()
                    low = name.casefold()
                    if not low:
                        continue
                    rank = 0
                    if low in exact_set:
                        rank = 3
                    elif pref and (low == pref or low.startswith(f"{pref} ")):
                        rank = 2
                    elif pref and pref in low:
                        rank = 1
                    if rank > best_rank:
                        best_rank = rank
                        best_item = item
                        if rank == 3:
                            break
                if best_rank == 3:
                    break

            if best_item is None:
                return False

            pattern_obj = best_item.GetCurrentPattern(mod.UIA_InvokePatternId)
            if pattern_obj is None:
                return False
            invoker = pattern_obj.QueryInterface(mod.IUIAutomationInvokePattern)
            invoker.Invoke()
            return True
    except Exception:
        return False


def _wait_and_invoke_uia_control(
    hwnd: int,
    *,
    exact_names: tuple[str, ...] = (),
    prefix_name: str = "",
    control_types: tuple[int, ...] = (50000, 50005),
    timeout_s: float = _PLAYLIST_LOAD_TIMEOUT_S,
) -> bool:
    """Adaptively wait for and invoke a UIA control, returning immediately on first hit."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        if _invoke_uia_control(
            hwnd,
            exact_names=exact_names,
            prefix_name=prefix_name,
            control_types=control_types,
        ):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_ADAPTIVE_POLL_S)


def _wait_for_playlist_url(
    hwnd: int, timeout_s: float = _PLAYLIST_LOAD_TIMEOUT_S
) -> tuple[str, str]:
    """Poll `RootWebArea` until URL moves to `/playlist?list=...` or timeout expires."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    url, title = _read_root_url_and_title(hwnd)
    while not _is_playlist_url(url) and time.monotonic() < deadline:
        time.sleep(_ADAPTIVE_POLL_S)
        url, title = _read_root_url_and_title(hwnd)
    return (url, title)


def _wait_for_search_url(hwnd: int, timeout_s: float = _SEARCH_LOAD_TIMEOUT_S) -> tuple[str, str]:
    """Poll `RootWebArea` until URL moves to `/search` or timeout expires."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    url, title = _read_root_url_and_title(hwnd)
    while not _is_search_url(url) and time.monotonic() < deadline:
        time.sleep(_ADAPTIVE_POLL_S)
        url, title = _read_root_url_and_title(hwnd)
    return (url, title)


def _invoke_search_result_play_button(hwnd: int, query: str) -> tuple[bool, str]:
    """Invoke the best-matching track Play button inside the Document on YTM search."""
    if _OS != "Windows" or not hwnd:
        return (False, "")
    try:
        import comtypes.client

        with _com_initialized():
            mod = comtypes.client.GetModule("UIAutomationCore.dll")
            uia = comtypes.client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=mod.IUIAutomation,
            )
            root = uia.ElementFromHandle(hwnd)
            if not root:
                return (False, "")

            doc_cond = uia.CreatePropertyCondition(
                mod.UIA_ControlTypePropertyId, mod.UIA_DocumentControlTypeId
            )
            doc = root.FindFirst(4, doc_cond)
            if not doc:
                _wake_chromium_uia(hwnd)
                doc = root.FindFirst(4, doc_cond)
            if not doc:
                return (False, "")

            btn_cond = uia.CreatePropertyCondition(
                mod.UIA_ControlTypePropertyId, mod.UIA_ButtonControlTypeId
            )
            arr = doc.FindAll(4, btn_cond)
            best_item = None
            best_rank = 0
            best_label = ""
            for i in range(min(arr.Length, 400)):
                item = arr.GetElement(i)
                name = (item.CurrentName or "").strip()
                rank = _rank_search_play_button(name, query)
                if rank > best_rank:
                    best_rank = rank
                    best_item = item
                    best_label = name[5:].strip()
                    if rank == 4:
                        break

            if best_item is None:
                return (False, "")

            pattern_obj = best_item.GetCurrentPattern(mod.UIA_InvokePatternId)
            if pattern_obj is None:
                return (False, "")
            invoker = pattern_obj.QueryInterface(mod.IUIAutomationInvokePattern)
            invoker.Invoke()
            return (True, _sanitize_query(best_label))
    except Exception:
        return (False, "")


def _wait_and_invoke_search_play(
    hwnd: int,
    query: str,
    timeout_s: float = _SEARCH_LOAD_TIMEOUT_S,
) -> tuple[bool, str]:
    """Adaptively wait for search results to expose a track Play button and invoke it."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        clicked, label = _invoke_search_result_play_button(hwnd, query)
        if clicked:
            return (True, label)
        if time.monotonic() >= deadline:
            return (False, "")
        time.sleep(_ADAPTIVE_POLL_S)


def _poll_smtc_status(
    app_id: str,
    *,
    expect: tuple[str, ...],
    timeout_s: float,
) -> _ytm_smtc.SmtcState | None:
    """Poll SMTC until status enters `expect` or timeout expires."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    st = _ytm_smtc.get_state(app_id)
    while st is not None and st.found and st.status not in expect and time.monotonic() < deadline:
        time.sleep(_VERIFY_POLL_S)
        st = _ytm_smtc.get_state(app_id)
    return st


def _poll_smtc_track_change(
    app_id: str,
    prev_title: str,
    *,
    timeout_s: float = _TRACK_CHANGE_TIMEOUT_S,
) -> _ytm_smtc.SmtcState | None:
    """Poll SMTC until track title changes from `prev_title` or timeout expires."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    prev_fold = (prev_title or "").strip().casefold()
    st = _ytm_smtc.get_state(app_id)
    while time.monotonic() < deadline:
        if st is None or not st.found:
            return st
        if st.title and st.title.strip().casefold() != prev_fold:
            return st
        time.sleep(_VERIFY_POLL_S)
        st = _ytm_smtc.get_state(app_id)
    return st


def _poll_playback_state(
    hwnd: int,
    *,
    expect_playing: bool | None = None,
    timeout_s: float = _PLAY_VERIFY_TIMEOUT_S,
) -> tuple[str, bool | None]:
    """Fallback UIA shell poller used only when SMTC has no active session."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    track, state = _read_uia_shell_info(hwnd)
    while expect_playing is not None and state != expect_playing and time.monotonic() < deadline:
        time.sleep(_VERIFY_POLL_S)
        track, state = _read_uia_shell_info(hwnd)
    return (track, state)


def _poll_track_change(
    hwnd: int,
    prev_track: str,
    *,
    timeout_s: float = _TRACK_CHANGE_TIMEOUT_S,
) -> str:
    """Fallback UIA shell track-change poller used only when SMTC is unavailable."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    prev_norm = (prev_track or "").strip().casefold()
    track, _state = _read_uia_shell_info(hwnd)
    while time.monotonic() < deadline:
        if track and track.strip().casefold() != prev_norm:
            return track
        time.sleep(_VERIFY_POLL_S)
        track, _state = _read_uia_shell_info(hwnd)
    return track


def _read_track_from_uia(hwnd: int) -> str:
    """Read the playing track from the Edge PWA shell UIA tree when outer title is generic."""
    track, _playing = _read_uia_shell_info(hwnd)
    return track


def _find_ytm_window() -> YtmWindow | None:
    """Find an already-open standalone YouTube Music app window on Windows."""
    if _OS != "Windows":
        return None
    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        own = appidentity.own_pids()
        matches: list[YtmWindow] = []

        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _visit(hwnd, _lparam) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
            if not _is_ytm_app_window_title(title):
                return True
            pid_val = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
            pid = int(pid_val.value)
            if pid in own:
                return True
            matches.append(YtmWindow(hwnd=int(hwnd), pid=pid, title=title))
            return True

        user32.EnumWindows(WNDENUMPROC(_visit), 0)
        if not matches:
            return None

        # Prefer a window currently showing a track over an idle "YouTube Music" home window.
        matches.sort(key=lambda w: (bool(_parse_track_from_title(w.title)), w.hwnd), reverse=True)
        return matches[0]
    except Exception as exc:
        _LOG.warning(f"window enumeration failed: {type(exc).__name__}")
        return None


def _get_foreground_hwnd() -> int:
    if _OS != "Windows":
        return 0
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        return int(user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def _focus_hwnd(hwnd: int) -> bool:
    """Restore and focus a specific HWND on Windows."""
    if _OS != "Windows" or not hwnd:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        sw_restore = 9

        if not user32.IsWindow(hwnd):
            return False
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, sw_restore)
        if user32.SetForegroundWindow(hwnd):
            return True

        fore = user32.GetForegroundWindow()
        if not fore:
            return False
        their = user32.GetWindowThreadProcessId(fore, None)
        ours = kernel32.GetCurrentThreadId()
        if their == ours:
            return False
        if not user32.AttachThreadInput(ours, their, True):
            return False
        try:
            user32.BringWindowToTop(hwnd)
            return bool(user32.SetForegroundWindow(hwnd))
        finally:
            user32.AttachThreadInput(ours, their, False)
    except Exception as exc:
        _LOG.warning(f"window focus failed: {type(exc).__name__}")
        return False


def _get_owner_hwnds(hwnd: int) -> tuple[int, int]:
    """Return (GW_OWNER, GA_ROOTOWNER) for a Windows HWND, or (0, 0)."""
    if _OS != "Windows" or not hwnd:
        return (0, 0)
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        owner = int(user32.GetWindow(hwnd, 4) or 0)  # GW_OWNER
        root_owner = int(user32.GetAncestor(hwnd, 3) or 0)  # GA_ROOTOWNER
        return (owner, root_owner)
    except Exception:
        return (0, 0)


def _is_foreground(hwnd: int, *, allow_owned_popup: bool = False) -> bool:
    """Return True when `hwnd` (or optionally a popup owned by it, like Ctrl+F) has focus."""
    if not hwnd:
        return False
    fg = _get_foreground_hwnd()
    if not fg:
        return False
    if fg == hwnd:
        return True
    if not allow_owned_popup:
        return False
    owner, root_owner = _get_owner_hwnds(fg)
    return owner == hwnd or root_owner == hwnd


def _discover_ytm_app_id(*, force_refresh: bool = False) -> str:
    """Look up (and cache) the installed YouTube Music StartApps AppID on Windows."""
    global _CACHED_APP_ID
    if _OS != "Windows":
        return ""
    if _CACHED_APP_ID and not force_refresh:
        return _CACHED_APP_ID
    try:
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "(Get-StartApps -Name 'YouTube Music' | Select-Object -First 1 -ExpandProperty AppID)",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_APP_ID_TIMEOUT_S,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode != 0:
            _LOG.warning(f"Get-StartApps exited with code {result.returncode}")
            return ""
        candidate = (result.stdout or "").strip()
        if candidate and _APP_ID_RE.fullmatch(candidate):
            _CACHED_APP_ID = candidate
            return candidate
        if candidate:
            _LOG.warning("rejected unexpected AppID format")
        return ""
    except subprocess.TimeoutExpired:
        _LOG.warning(f"Get-StartApps timed out after {_APP_ID_TIMEOUT_S}s")
        return ""
    except Exception as exc:
        _LOG.warning(f"AppID lookup failed: {type(exc).__name__}")
        return ""


def _launch_ytm_app() -> YtmWindow | None:
    """Launch the installed YouTube Music app (never a browser tab) and wait for its window."""
    global _CACHED_APP_ID
    if _OS != "Windows":
        return None
    for attempt in range(2):
        used_cache = bool(_CACHED_APP_ID) and attempt == 0
        app_id = _discover_ytm_app_id(force_refresh=(attempt == 1))
        if not app_id:
            return None
        target = f"shell:AppsFolder\\{app_id}"
        try:
            subprocess.Popen(["explorer.exe", target], shell=False)
        except Exception as exc:
            _LOG.warning(f"app launch failed: {type(exc).__name__}")
            _CACHED_APP_ID = ""
            if used_cache:
                continue
            return None

        deadline = time.monotonic() + _LAUNCH_TIMEOUT_S
        while time.monotonic() < deadline:
            found = _find_ytm_window()
            if found is not None:
                time.sleep(_APP_READY_WAIT_S)
                return found
            time.sleep(_LAUNCH_POLL_S)
        if not used_cache:
            return None
        # Cached AppID did not open a window (e.g. app reinstalled); retry fresh once.
        _CACHED_APP_ID = ""
    return None


def _send_transport_shortcut(action: str) -> None:
    """Send the YouTube Music web/PWA shortcut to the currently focused YTM window."""
    pyautogui.press("escape")
    time.sleep(_KEY_SETTLE_S)
    if action in ("play_pause", "play", "pause", "stop"):
        pyautogui.press(";")
    elif action == "next":
        pyautogui.hotkey("shift", "n")
    elif action == "previous":
        pyautogui.hotkey("shift", "p")
    elif action == "mute":
        pyautogui.press("m")


def _send_media_key_fallback(action: str) -> bool:
    key = _MEDIA_KEY_FALLBACK.get(action)
    if not key or not _PYAUTOGUI:
        return False
    pyautogui.press(key)
    return True


def _run_transport_smtc(action: str, app_id: str) -> tuple[str, str] | None:
    """Execute transport via Windows SMTC with zero focus steal. None if no session."""
    cmd = _SMTC_CMD_MAP.get(action)
    if not cmd or not app_id or not _ytm_smtc.available():
        return None
    before = _ytm_smtc.get_state(app_id)
    if before is None or not before.found:
        return None

    if action == "play" and before.status == "playing":
        label = _format_track(before.title, before.artist)
        ui = f"Already playing '{label}'." if label else "YouTube Music is already playing."
        return (
            ui,
            outcome.done(
                "youtube_music",
                command="play",
                playing=True,
                already_playing=True,
                track=before.title or None,
                artist=before.artist or None,
            ),
        )

    if action in ("pause", "stop") and before.status in ("paused", "stopped"):
        return (
            "YouTube Music is already paused.",
            outcome.done("youtube_music", command=action, playing=False, already_paused=True),
        )

    res = _ytm_smtc.send_command(app_id, cmd)
    if res is None or not res.found:
        return None

    if action == "play":
        after = _poll_smtc_status(app_id, expect=("playing",), timeout_s=_PLAY_VERIFY_TIMEOUT_S)
        if after is not None and after.status == "playing":
            label = _format_track(after.title, after.artist)
            ui = f"Playing '{label}'." if label else "Playback resumed in YouTube Music."
            return (
                ui,
                outcome.done(
                    "youtube_music",
                    command="play",
                    playing=True,
                    track=after.title or None,
                    artist=after.artist or None,
                ),
            )
        reason = (
            "track is still buffering"
            if after is not None and after.status == "changing"
            else "audio did not start"
        )
        return (
            f"Requested play in YouTube Music ({reason}).",
            outcome.unverified("youtube_music", reason, command="play", playing=False),
        )

    if action in ("pause", "stop"):
        after = _poll_smtc_status(
            app_id, expect=("paused", "stopped"), timeout_s=_PAUSE_VERIFY_TIMEOUT_S
        )
        if after is not None and after.status in ("paused", "stopped"):
            return (
                "Paused YouTube Music.",
                outcome.done("youtube_music", command=action, playing=False),
            )
        return (
            "Sent pause to YouTube Music, but playback state was not confirmed.",
            outcome.unverified("youtube_music", "pause not confirmed", command=action),
        )

    if action == "play_pause":
        target = ("paused", "stopped") if before.status == "playing" else ("playing",)
        after = _poll_smtc_status(app_id, expect=target, timeout_s=_PAUSE_VERIFY_TIMEOUT_S)
        if after is not None and after.status in target:
            playing_now = after.status == "playing"
            label = _format_track(after.title, after.artist)
            ui = (
                f"Playing '{label}'."
                if playing_now and label
                else ("Resumed YouTube Music." if playing_now else "Paused YouTube Music.")
            )
            return (
                ui,
                outcome.done(
                    "youtube_music",
                    command="play_pause",
                    playing=playing_now,
                    track=after.title or None,
                    artist=after.artist or None,
                ),
            )
        return (
            "Toggled playback in YouTube Music.",
            outcome.unverified(
                "youtube_music", "playback toggle not confirmed", command="play_pause"
            ),
        )

    # next / previous
    after = _poll_smtc_track_change(app_id, before.title, timeout_s=_TRACK_CHANGE_TIMEOUT_S)
    if after is not None and after.title and after.title.casefold() != before.title.casefold():
        label = _format_track(after.title, after.artist)
        verb = "Skipped to" if action == "next" else "Went back to"
        return (
            f"{verb} '{label}'.",
            outcome.done(
                "youtube_music",
                command=action,
                playing=(after.status == "playing"),
                track=after.title,
                artist=after.artist or None,
            ),
        )
    verb = "next" if action == "next" else "previous"
    return (
        f"Sent {verb} track to YouTube Music.",
        outcome.unverified("youtube_music", "track change not confirmed", command=action),
    )


def _run_transport(action: str) -> tuple[str, str]:
    """Run playback control on the existing YouTube Music app (SMTC first, shortcut fallback)."""
    win = _find_ytm_window()
    if win is None:
        return (
            "YouTube Music app is not currently open.",
            outcome.failed("youtube_music", "YouTube Music app is not open", command=action),
        )

    if action != "mute" and _ytm_smtc.available():
        app_id = _discover_ytm_app_id()
        smtc_result = _run_transport_smtc(action, app_id)
        if smtc_result is not None:
            return smtc_result

    if not _PYAUTOGUI:
        return (
            "Cannot control YouTube Music playback because pyautogui is not installed.",
            outcome.failed("youtube_music", "pyautogui is not installed", command=action),
        )

    track_before, state_before = _read_uia_shell_info(win.hwnd)
    if action == "play" and state_before is True:
        ui = (
            f"Already playing '{track_before}'."
            if track_before
            else "YouTube Music is already playing."
        )
        return (
            ui,
            outcome.done(
                "youtube_music",
                command="play",
                playing=True,
                already_playing=True,
                track=track_before or None,
            ),
        )
    if action in ("pause", "stop") and state_before is False:
        return (
            "YouTube Music is not currently playing.",
            outcome.done("youtube_music", command=action, playing=False, already_paused=True),
        )

    prev_hwnd = _get_foreground_hwnd()
    focused = _is_foreground(win.hwnd) or _focus_hwnd(win.hwnd)
    if focused:
        time.sleep(_KEY_SETTLE_S)
        try:
            _send_transport_shortcut(action)
            time.sleep(_KEY_SETTLE_S)
        finally:
            if prev_hwnd and prev_hwnd != win.hwnd:
                _focus_hwnd(prev_hwnd)

        if action == "play":
            track_after, state_after = _poll_playback_state(
                win.hwnd, expect_playing=True, timeout_s=_PLAY_VERIFY_TIMEOUT_S
            )
            if state_after is True:
                ui = (
                    f"Playing '{track_after}'."
                    if track_after
                    else "Playback resumed in YouTube Music."
                )
                return (
                    ui,
                    outcome.done(
                        "youtube_music",
                        command="play",
                        playing=True,
                        track=track_after or None,
                    ),
                )
            return (
                "Sent play to YouTube Music, but audio is not playing yet.",
                outcome.unverified(
                    "youtube_music", "audio did not start", command="play", playing=False
                ),
            )

        if action in ("pause", "stop"):
            _track_after, state_after = _poll_playback_state(
                win.hwnd, expect_playing=False, timeout_s=_PAUSE_VERIFY_TIMEOUT_S
            )
            if state_after is False:
                return (
                    "Paused YouTube Music.",
                    outcome.done("youtube_music", command=action, playing=False),
                )
            return (
                "Sent pause to YouTube Music, but state could not be confirmed.",
                outcome.unverified("youtube_music", "pause not confirmed", command=action),
            )

        if action in ("next", "previous"):
            track_after = _poll_track_change(win.hwnd, track_before)
            if track_after and track_after.casefold() != track_before.casefold():
                verb = "Skipped to" if action == "next" else "Went back to"
                return (
                    f"{verb} '{track_after}'.",
                    outcome.done("youtube_music", command=action, track=track_after),
                )
            return (
                f"Sent {action} track to YouTube Music.",
                outcome.unverified("youtube_music", "track change not confirmed", command=action),
            )

        if action == "mute":
            return (
                "Toggled mute in YouTube Music.",
                outcome.unverified("youtube_music", "mute state cannot be queried", command="mute"),
            )
        return (
            "Toggled play/pause in YouTube Music.",
            outcome.unverified(
                "youtube_music", "playback toggle not confirmed", command="play_pause"
            ),
        )

    if _send_media_key_fallback(action):
        return (
            f"Sent system media key for {action.replace('_', ' ')}.",
            outcome.unverified(
                "youtube_music",
                "window could not be focused; used media key",
                command=action,
            ),
        )
    return (
        "Could not focus the YouTube Music window.",
        outcome.failed("youtube_music", "could not focus YouTube Music window", command=action),
    )


def _save_clipboard() -> tuple[bool, str]:
    if not _PYPERCLIP:
        return (False, "")
    try:
        value = pyperclip.paste()
        if isinstance(value, str):
            return (True, value)
    except Exception:
        pass
    return (False, "")


def _restore_clipboard(saved: bool, text: str) -> None:
    if not saved or not _PYPERCLIP:
        return
    try:
        pyperclip.copy(text)
    except Exception:
        pass


def _paste_text(text: str) -> None:
    if _PYPERCLIP:
        pyperclip.copy(text)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(_PASTE_SETTLE_S)
    else:
        pyautogui.write(text, interval=0.02)


def _open_or_reuse_window() -> tuple[YtmWindow | None, bool]:
    """Return (window, was_launched), always reusing an existing app window."""
    win = _find_ytm_window()
    if win is not None:
        return (win, False)
    launched = _launch_ytm_app()
    return (launched, launched is not None)


def _verify_playlist_playback(
    win: YtmWindow,
    app_id: str,
    target_name: str,
) -> tuple[str, str]:
    """Verify playback strictly via SMTC (preferred) or UIA shell fallback."""
    if app_id and _ytm_smtc.available():
        st = _poll_smtc_status(app_id, expect=("playing",), timeout_s=_PLAY_VERIFY_TIMEOUT_S)
        if st is not None and st.found:
            if st.status == "playing":
                label = _format_track(st.title, st.artist)
                ui = (
                    f"Playing '{label}' from {target_name}."
                    if label
                    else f"Playing {target_name} in YouTube Music."
                )
                return (
                    ui,
                    outcome.done(
                        "youtube_music",
                        command="play_playlist",
                        playlist=target_name,
                        playing=True,
                        track=st.title or None,
                        artist=st.artist or None,
                    ),
                )
            reason = (
                "track is still buffering"
                if st.status == "changing"
                else "playlist opened but audio did not start"
            )
            return (
                f"Opened '{target_name}' ({reason}).",
                outcome.unverified(
                    "youtube_music",
                    reason,
                    command="play_playlist",
                    playlist=target_name,
                    playing=False,
                ),
            )

    track_after, state_after = _poll_playback_state(
        win.hwnd, expect_playing=True, timeout_s=_PLAY_VERIFY_TIMEOUT_S
    )
    if state_after is True:
        ui = (
            f"Playing '{track_after}' from {target_name}."
            if track_after
            else f"Playing {target_name} in YouTube Music."
        )
        return (
            ui,
            outcome.done(
                "youtube_music",
                command="play_playlist",
                playlist=target_name,
                playing=True,
                track=track_after or None,
            ),
        )
    return (
        f"Opened '{target_name}', but playback did not start.",
        outcome.unverified(
            "youtube_music",
            "playlist opened but audio did not start",
            command="play_playlist",
            playlist=target_name,
            playing=False,
        ),
    )


def _open_library_item_in_app(
    target_name: str,
    *,
    is_liked: bool = False,
    autoplay: bool = False,
) -> tuple[str, str]:
    """Open Library inside the existing YTM app window, open `target_name`, and optionally play."""
    if not _PYAUTOGUI:
        return (
            "Cannot navigate in YouTube Music because pyautogui is not installed.",
            outcome.failed("youtube_music", "pyautogui is not installed"),
        )

    win, launched = _open_or_reuse_window()
    if win is None:
        return (
            "YouTube Music app is not open and could not be launched.",
            outcome.failed("youtube_music", "YouTube Music app could not be launched"),
        )

    if not (_is_foreground(win.hwnd) or _focus_hwnd(win.hwnd)):
        return (
            "Could not bring YouTube Music to the front.",
            outcome.failed("youtube_music", "could not focus YouTube Music window"),
        )

    time.sleep(_KEY_SETTLE_S)
    if not _is_foreground(win.hwnd):
        return (
            "YouTube Music lost focus before opening Library.",
            outcome.failed("youtube_music", "window lost focus"),
        )

    # Fast URL check (~18 ms): only skip Library nav when strictly on the target /playlist? page.
    current_url, current_title = _read_root_url_and_title(win.hwnd)
    already_on_target = _is_on_target_playlist_url(
        current_url, target_name, is_liked=is_liked, page_title=current_title
    )

    opened_playlist = already_on_target
    if not already_on_target:
        # Escape blurs any focused search input so 'g' 'l' isn't typed as text.
        pyautogui.press("escape")
        time.sleep(_KEY_SETTLE_S)
        pyautogui.press("g")
        time.sleep(_CHORD_WAIT_S)
        if not _is_foreground(win.hwnd):
            return (
                "YouTube Music lost focus before opening Library.",
                outcome.failed("youtube_music", "window lost focus"),
            )
        pyautogui.press("l")

        # Adaptively wait for the target playlist link in UIA (returns immediately on hit).
        opened_via_uia = _wait_and_invoke_uia_control(
            win.hwnd,
            exact_names=(target_name,),
            prefix_name=target_name,
            control_types=(50005, 50000),  # Hyperlink / Button
            timeout_s=_LIBRARY_LOAD_TIMEOUT_S,
        )
        if opened_via_uia:
            opened_playlist = True
        else:
            # Fallback: in-app Find (Ctrl+F). Edge hosts the Find bar in an owned popup HWND.
            saved, saved_text = _save_clipboard()
            try:
                pyautogui.hotkey("ctrl", "f")
                time.sleep(_FIND_OPEN_WAIT_S)
                if not _is_foreground(win.hwnd, allow_owned_popup=True):
                    return (
                        "YouTube Music lost focus before looking up the playlist in Library.",
                        outcome.failed("youtube_music", "window lost focus during find"),
                    )
                pyautogui.hotkey("ctrl", "a")
                pyautogui.press("backspace")
                _paste_text(target_name)
                pyautogui.press("enter")
                time.sleep(_FIND_MATCH_WAIT_S)
                pyautogui.press("escape")
                time.sleep(_KEY_SETTLE_S)
                if not _is_foreground(win.hwnd, allow_owned_popup=True):
                    return (
                        "YouTube Music lost focus before opening the playlist.",
                        outcome.failed("youtube_music", "window lost focus before opening"),
                    )
                pyautogui.press("enter")
                time.sleep(_KEY_SETTLE_S)
            finally:
                _restore_clipboard(saved, saved_text)

        new_url, _new_title = _wait_for_playlist_url(win.hwnd, timeout_s=_PLAYLIST_LOAD_TIMEOUT_S)
        if _is_playlist_url(new_url):
            opened_playlist = True

    if autoplay:
        if not opened_playlist:
            return (
                f"Checked Library for '{target_name}', but could not confirm the playlist opened.",
                outcome.unverified(
                    "youtube_music",
                    "playlist page URL could not be confirmed",
                    command="play_playlist",
                    playlist=target_name,
                    playing=False,
                ),
            )
        clicked_play = _wait_and_invoke_uia_control(
            win.hwnd,
            exact_names=(f"Play {target_name}", "Play", "Play all"),
            prefix_name=f"Play {target_name}",
            control_types=(50000,),  # Button only
            timeout_s=_PLAYLIST_LOAD_TIMEOUT_S,
        )
        if clicked_play:
            app_id = _discover_ytm_app_id() if _ytm_smtc.available() else ""
            return _verify_playlist_playback(win, app_id, target_name)
        return (
            f"Opened '{target_name}', but could not press Play automatically.",
            outcome.unverified(
                "youtube_music",
                "play button not found on playlist page",
                command="play_playlist",
                playlist=target_name,
                playing=False,
            ),
        )

    prefix = "Opened YouTube Music and navigated to" if launched else "Opened"
    if opened_playlist:
        return (
            f"{prefix} '{target_name}' from your Library.",
            outcome.done(
                "youtube_music",
                command="liked" if is_liked else "playlist",
                playlist=target_name,
                playing=False,
            ),
        )
    return (
        f"Checked Library for '{target_name}' in YouTube Music.",
        outcome.unverified(
            "youtube_music",
            "playlist page URL could not be confirmed",
            command="liked" if is_liked else "playlist",
            playlist=target_name,
            playing=False,
        ),
    )


def _run_nav(action: str) -> tuple[str, str]:
    """Navigate inside the existing YouTube Music app window (never open a browser tab)."""
    if action == "liked":
        return _open_library_item_in_app("Liked Music", is_liked=True)

    if not _PYAUTOGUI:
        return (
            "Cannot navigate in YouTube Music because pyautogui is not installed.",
            outcome.failed("youtube_music", "pyautogui is not installed"),
        )

    win, launched = _open_or_reuse_window()
    if win is None:
        return (
            "YouTube Music app is not open and could not be launched.",
            outcome.failed("youtube_music", "YouTube Music app could not be launched"),
        )

    if not (_is_foreground(win.hwnd) or _focus_hwnd(win.hwnd)):
        return (
            "Could not bring YouTube Music to the front.",
            outcome.failed("youtube_music", "could not focus YouTube Music window"),
        )

    time.sleep(_KEY_SETTLE_S)
    if not _is_foreground(win.hwnd):
        return (
            "YouTube Music lost focus before navigating.",
            outcome.failed("youtube_music", "window lost focus"),
        )

    pyautogui.press("escape")
    time.sleep(_KEY_SETTLE_S)
    target_key = "h" if action == "home" else "l"
    pyautogui.press("g")
    time.sleep(_CHORD_WAIT_S)
    if not _is_foreground(win.hwnd):
        return (
            "YouTube Music lost focus before navigation finished.",
            outcome.failed("youtube_music", "window lost focus"),
        )
    pyautogui.press(target_key)
    time.sleep(_KEY_SETTLE_S)

    dest = "Home" if action == "home" else "Library"
    prefix = "Opened YouTube Music and went to" if launched else "Navigated to"
    return (
        f"{prefix} {dest}.",
        outcome.done("youtube_music", command=action, destination=dest),
    )


def _poll_smtc_for_search(
    app_id: str,
    *,
    need_track_change: bool,
    prev_title: str,
    timeout_s: float = _PLAY_VERIFY_TIMEOUT_S,
) -> _ytm_smtc.SmtcState | None:
    """Poll SMTC until searched playback starts (and switches tracks if previously playing)."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    prev_fold = (prev_title or "").strip().casefold()
    st = _ytm_smtc.get_state(app_id)
    while st is not None and st.found and time.monotonic() < deadline:
        if st.status == "playing":
            cur_fold = (st.title or "").strip().casefold()
            if not need_track_change or (cur_fold and cur_fold != prev_fold):
                return st
        time.sleep(_VERIFY_POLL_S)
        st = _ytm_smtc.get_state(app_id)
    return st


def _verify_search_playback(
    win: YtmWindow,
    app_id: str,
    query: str,
    *,
    prev_status: str = "",
    prev_title: str = "",
    prev_playing: bool | None = None,
    prev_uia_track: str = "",
) -> tuple[str, str]:
    """Verify searched-song playback strictly via SMTC (preferred) or UIA shell fallback."""
    if app_id and _ytm_smtc.available():
        need_track_change = prev_status == "playing" and bool(prev_title.strip())
        st = _poll_smtc_for_search(
            app_id,
            need_track_change=need_track_change,
            prev_title=prev_title,
            timeout_s=_PLAY_VERIFY_TIMEOUT_S,
        )
        if st is not None and st.found:
            cur_fold = (st.title or "").strip().casefold()
            prev_fold = prev_title.strip().casefold()
            switched = (not need_track_change) or (bool(cur_fold) and cur_fold != prev_fold)
            if st.status == "playing" and switched:
                label = _format_track(st.title, st.artist)
                ui = f"Playing '{label}'." if label else f"Playing '{query}' in YouTube Music."
                return (
                    ui,
                    outcome.done(
                        "youtube_music",
                        command="play_song",
                        query=query,
                        playing=True,
                        track=st.title or None,
                        artist=st.artist or None,
                    ),
                )
            if st.status == "changing":
                reason = "track is still buffering"
            elif need_track_change and st.status == "playing":
                reason = "clicked play but track did not switch"
            else:
                reason = "search result clicked but audio did not start"
            return (
                f"Searched for '{query}' and clicked Play ({reason}).",
                outcome.unverified(
                    "youtube_music",
                    reason,
                    command="play_song",
                    query=query,
                    playing=False,
                ),
            )

    need_uia_change = prev_playing is True and bool(prev_uia_track.strip())
    prev_uia_fold = prev_uia_track.strip().casefold()
    deadline = time.monotonic() + _PLAY_VERIFY_TIMEOUT_S
    track_after, state_after = _read_uia_shell_info(win.hwnd)
    while time.monotonic() < deadline:
        cur_fold = (track_after or "").strip().casefold()
        switched = (not need_uia_change) or (bool(cur_fold) and cur_fold != prev_uia_fold)
        if state_after is True and switched:
            break
        time.sleep(_VERIFY_POLL_S)
        track_after, state_after = _read_uia_shell_info(win.hwnd)

    cur_fold = (track_after or "").strip().casefold()
    switched = (not need_uia_change) or (bool(cur_fold) and cur_fold != prev_uia_fold)
    if state_after is True and switched:
        ui = f"Playing '{track_after}'." if track_after else f"Playing '{query}' in YouTube Music."
        return (
            ui,
            outcome.done(
                "youtube_music",
                command="play_song",
                query=query,
                playing=True,
                track=track_after or None,
            ),
        )
    reason = (
        "clicked play but track did not switch"
        if need_uia_change and state_after is True
        else "search result clicked but audio did not start"
    )
    return (
        f"Searched for '{query}' and clicked Play ({reason}).",
        outcome.unverified(
            "youtube_music",
            reason,
            command="play_song",
            query=query,
            playing=False,
        ),
    )


def _run_search(query: str, *, for_play: bool, playlist_search: bool = False) -> tuple[str, str]:
    """Search inside the existing YouTube Music app window (or launch app if closed)."""
    if not _PYAUTOGUI:
        return (
            "Cannot search in YouTube Music because pyautogui is not installed.",
            outcome.failed("youtube_music", "pyautogui is not installed"),
        )

    win, launched = _open_or_reuse_window()
    if win is None:
        return (
            "YouTube Music app is not open and could not be launched.",
            outcome.failed("youtube_music", "YouTube Music app could not be launched"),
        )

    if not (_is_foreground(win.hwnd) or _focus_hwnd(win.hwnd)):
        return (
            "Could not bring YouTube Music to the front to search.",
            outcome.failed("youtube_music", "could not focus YouTube Music window"),
        )

    time.sleep(_KEY_SETTLE_S)
    if not _is_foreground(win.hwnd):
        return (
            "YouTube Music lost focus before typing the search query.",
            outcome.failed("youtube_music", "window lost focus"),
        )

    app_id = ""
    prev_status = ""
    prev_title = ""
    prev_playing: bool | None = None
    prev_uia_track = ""
    if for_play:
        if _ytm_smtc.available():
            app_id = _discover_ytm_app_id()
            if app_id:
                prev_state = _ytm_smtc.get_state(app_id)
                if prev_state is not None and prev_state.found:
                    prev_status = prev_state.status
                    prev_title = prev_state.title
        else:
            prev_uia_track, prev_playing = _read_uia_shell_info(win.hwnd)

    saved, saved_text = _save_clipboard()
    try:
        pyautogui.press("/")
        time.sleep(_SEARCH_OPEN_WAIT_S)
        if not _is_foreground(win.hwnd):
            return (
                "YouTube Music lost focus before entering the search query.",
                outcome.failed("youtube_music", "window lost focus"),
            )

        pyautogui.hotkey("ctrl", "a")
        pyautogui.press("backspace")
        _paste_text(query)
        pyautogui.press("enter")
        time.sleep(_KEY_SETTLE_S)
    finally:
        _restore_clipboard(saved, saved_text)

    prefix = "Opened YouTube Music and searched" if launched else "Searched"
    if playlist_search:
        return (
            f"{prefix} for playlist '{query}' in YouTube Music.",
            outcome.done("youtube_music", command="search_playlist", query=query),
        )
    if for_play:
        search_url, _search_title = _wait_for_search_url(win.hwnd, timeout_s=_SEARCH_LOAD_TIMEOUT_S)
        if not _is_search_url(search_url):
            return (
                f"{prefix} for '{query}' in YouTube Music, but could not confirm the search results page.",
                outcome.unverified(
                    "youtube_music",
                    "search results page URL could not be confirmed",
                    command="play_song",
                    query=query,
                    playing=False,
                ),
            )
        clicked, _clicked_label = _wait_and_invoke_search_play(
            win.hwnd, query, timeout_s=_SEARCH_LOAD_TIMEOUT_S
        )
        if not clicked:
            return (
                f"{prefix} for '{query}' in YouTube Music, but could not press Play automatically.",
                outcome.unverified(
                    "youtube_music",
                    "play button not found on search results",
                    command="play_song",
                    query=query,
                    playing=False,
                ),
            )
        return _verify_search_playback(
            win,
            app_id,
            query,
            prev_status=prev_status,
            prev_title=prev_title,
            prev_playing=prev_playing,
            prev_uia_track=prev_uia_track,
        )
    return (
        f"{prefix} for '{query}' in YouTube Music.",
        outcome.done("youtube_music", command="search", query=query),
    )


def _run_now_playing() -> tuple[str, str]:
    """Read authoritative current track + artist + playback state (SMTC first)."""
    win = _find_ytm_window()
    if win is None:
        return (
            "YouTube Music app is not currently open.",
            outcome.failed("youtube_music", "YouTube Music app is not open", command="now_playing"),
        )
    if _ytm_smtc.available():
        app_id = _discover_ytm_app_id()
        if app_id:
            st = _ytm_smtc.get_state(app_id)
            if st is not None and st.found and (st.title or st.artist):
                label = _format_track(st.title, st.artist)
                playing = st.status == "playing"
                verb = "Now playing" if playing else f"Current track ({st.status})"
                return (
                    f"{verb}: {label}.",
                    outcome.done(
                        "youtube_music",
                        command="now_playing",
                        playing=playing,
                        playback_status=st.status,
                        track=st.title or None,
                        artist=st.artist or None,
                    ),
                )

    track = _parse_track_from_title(win.title) or _read_track_from_uia(win.hwnd)
    if track:
        return (
            f"Currently showing '{track}' in YouTube Music.",
            outcome.done("youtube_music", command="now_playing", track=track),
        )
    return (
        "YouTube Music is open, but no track is currently shown.",
        outcome.done("youtube_music", command="now_playing", playing=False),
    )


def _finish(player, ui_msg: str, model_msg: str) -> str:
    if player is not None and ui_msg:
        try:
            player.write_log(f"JARVIS: {ui_msg}")
        except Exception:
            pass
    return model_msg


def run(parameters: dict, player=None, session_memory=None) -> str:
    """Execute a YouTube Music app control command without opening browser tabs."""
    del session_memory
    try:
        if _OS != "Windows":
            msg = "Direct YouTube Music desktop app control is currently supported on Windows only."
            return _finish(player, msg, outcome.failed("youtube_music", "Windows only"))

        params = parameters if isinstance(parameters, dict) else {}
        action = _normalize_action(params.get("action"))
        if not action:
            ui = (
                "Specify a valid YouTube Music action: play_pause, play, pause, "
                "next, previous, stop, mute, home, library, liked, play_liked, "
                "playlist, play_playlist, search_playlist, search, play_song, "
                "now_playing, focus, or open."
            )
            return _finish(player, ui, outcome.failed("youtube_music", "invalid action"))

        if action == "now_playing":
            ui, model = _run_now_playing()
            return _finish(player, ui, model)

        if action == "focus":
            win = _find_ytm_window()
            if win is None:
                return _finish(
                    player,
                    "YouTube Music app is not currently open.",
                    outcome.failed(
                        "youtube_music", "YouTube Music app is not open", command="focus"
                    ),
                )
            if _focus_hwnd(win.hwnd):
                return _finish(
                    player,
                    "Brought YouTube Music to the front.",
                    outcome.done("youtube_music", command="focus"),
                )
            return _finish(
                player,
                "YouTube Music is open, but I could not bring it to the front.",
                outcome.failed("youtube_music", "could not focus window", command="focus"),
            )

        if action == "open":
            win = _find_ytm_window()
            if win is not None:
                if _focus_hwnd(win.hwnd):
                    return _finish(
                        player,
                        "Brought YouTube Music to the front.",
                        outcome.done("youtube_music", command="open", already_running=True),
                    )
                return _finish(
                    player,
                    "YouTube Music is already open, but I could not bring it to the front.",
                    outcome.unverified(
                        "youtube_music", "already open; focus failed", command="open"
                    ),
                )
            launched = _launch_ytm_app()
            if launched is not None:
                return _finish(
                    player,
                    "Opened the YouTube Music app.",
                    outcome.done("youtube_music", command="open"),
                )
            return _finish(
                player,
                "Could not find or launch the installed YouTube Music app.",
                outcome.failed("youtube_music", "app launch failed", command="open"),
            )

        if action in _TRANSPORT_ACTIONS:
            with _ACTION_LOCK:
                ui, model = _run_transport(action)
            return _finish(player, ui, model)

        if action in _NAV_ACTIONS:
            with _ACTION_LOCK:
                ui, model = _run_nav(action)
            return _finish(player, ui, model)

        if action == "play_liked":
            with _ACTION_LOCK:
                ui, model = _open_library_item_in_app("Liked Music", is_liked=True, autoplay=True)
            return _finish(player, ui, model)

        if action in ("playlist", "play_playlist"):
            query = _sanitize_query(params.get("query"))
            if not query:
                return _finish(
                    player,
                    "Tell me which playlist name to look for in your Library.",
                    outcome.failed("youtube_music", "missing playlist query"),
                )
            autoplay = action == "play_playlist" or bool(params.get("autoplay", False))
            if query.casefold() in ("liked", "liked music", "liked songs", "liked list", "likes"):
                with _ACTION_LOCK:
                    ui, model = _open_library_item_in_app(
                        "Liked Music", is_liked=True, autoplay=autoplay
                    )
                return _finish(player, ui, model)
            with _ACTION_LOCK:
                ui, model = _open_library_item_in_app(query, autoplay=autoplay)
            return _finish(player, ui, model)

        if action in ("search", "play_song", "search_playlist"):
            query = _sanitize_query(params.get("query"))
            if not query:
                label = (
                    "which playlist"
                    if action == "search_playlist"
                    else "which song, artist, or album"
                )
                return _finish(
                    player,
                    f"Tell me {label} to search for in YouTube Music.",
                    outcome.failed("youtube_music", "missing search query"),
                )
            with _ACTION_LOCK:
                ui, model = _run_search(
                    query,
                    for_play=(action == "play_song"),
                    playlist_search=(action == "search_playlist"),
                )
            return _finish(player, ui, model)

        return _finish(
            player,
            "Unsupported YouTube Music action.",
            outcome.failed("youtube_music", "unsupported action"),
        )
    except Exception as exc:
        _LOG.warning(f"youtube_music failed: {type(exc).__name__}")
        return outcome.failed("youtube_music", type(exc).__name__)
