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

# Standalone host process names allowed when UIA URL is temporarily unreadable.
_YTM_HOST_PROCESS_NAMES = frozenset(
    {
        "msedge.exe",
        "chrome.exe",
        "brave.exe",
        "vivaldi.exe",
        "opera.exe",
        "chromium.exe",
        "msedge_proxy.exe",
        "youtube music.exe",
        "applicationframehost.exe",
    }
)
_TEXT_CLIPBOARD_FORMATS = frozenset(
    {1, 7, 13, 16}
)  # CF_TEXT, CF_OEMTEXT, CF_UNICODETEXT, CF_LOCALE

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
_NAV_LOAD_TIMEOUT_S = 1.5
_LIBRARY_LOAD_TIMEOUT_S = 3.0
_PLAYLIST_LOAD_TIMEOUT_S = 3.5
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
_UNICODE_TOKEN_RE = re.compile(r"[^\W_]+")


_PLAYLIST_PREFIX_RE = re.compile(r"^(?:my|the)\s+", re.IGNORECASE)
_PLAYLIST_SUFFIX_RE = re.compile(r"\s+(?:playlist|list)$", re.IGNORECASE)


def _normalize_playlist_label(label: str) -> str:
    """Fold a playlist title/query while ignoring decorative symbols and emoji."""
    return " ".join(_UNICODE_TOKEN_RE.findall((label or "").casefold()))


def _compact_playlist_key(label: str) -> str:
    """Fold a playlist title/query without spaces/hyphens/symbols ('K-Pop' == 'KPOP')."""
    return "".join(_UNICODE_TOKEN_RE.findall((label or "").casefold()))


def _strip_playlist_wrapper_words(query: str) -> str:
    """Drop wrapper words like leading 'my'/'the' and trailing 'playlist'/'list'."""
    cleaned = query.strip()
    if not cleaned:
        return ""
    candidate = _PLAYLIST_PREFIX_RE.sub("", cleaned).strip()
    candidate = _PLAYLIST_SUFFIX_RE.sub("", candidate).strip()
    return candidate or cleaned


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

PLUGIN = {
    "name": "youtube_music",
    "description": (
        "Controls the installed YouTube Music desktop/PWA app window directly. "
        "Use for ANY YouTube Music command: pause, resume/play, toggle playback, "
        "skip/next song, previous song, stop, mute, check what song is playing "
        "(now_playing), focus/show the app, go to Home (home), go to Library "
        "(library), open Liked Music / liked list without playing (liked), play Liked Music "
        "(play_liked — opens Liked Music AND clicks Play; always use this when "
        "the user says 'play my liked music/songs'), open a playlist from Library "
        "without playing (playlist), play a playlist from Library in one step "
        "(play_playlist — always use this when the user says 'play <playlist>'; "
        "checks Library FIRST inside the app, clicks Play, and verifies audio "
        "playback via Windows SMTC), explicitly "
        "search for a playlist across YouTube Music (search_playlist), or "
        "search for songs/artists inside the app (search / play_song). "
        "ALWAYS reuses the already-open YouTube Music app window and NEVER opens "
        "a browser tab or a second YouTube Music window. "
        "Only state playback started when the tool returns status=done with "
        "playing=true. Do NOT use open_app, youtube_video, or "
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


def _media_outcome(
    status_line: str,
    *,
    track: str = "",
    artist: str = "",
) -> str:
    """Keep `status=` first and wrap externally authored track/artist metadata as untrusted."""
    t = (track or "").strip()
    a = (artist or "").strip()
    if not t and not a:
        return status_line
    parts: list[str] = []
    if t:
        parts.append(f"track={outcome._render(t)}")
    if a:
        parts.append(f"artist={outcome._render(a)}")
    return f"{status_line}\n{outcome.untrusted('youtube_music', ' '.join(parts))}"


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
    if any(lowered.endswith(suffix) for suffix in _BROWSER_TAB_SUFFIXES):
        return False
    if lowered == "youtube music":
        return True
    seps = (" | ", " - ", " \u2013 ", " \u2014 ")
    if any(lowered.endswith(f"{sep}youtube music") for sep in seps):
        return True
    return any(lowered.startswith(f"youtube music{sep}") for sep in seps)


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
    if path.rstrip("/") != "/playlist" or not qs.get("list"):
        return False
    if is_liked:
        return qs.get("list") == ["LM"]
    page_label = _parse_track_from_title(page_title).casefold()
    target_fold = target_name.strip().casefold()
    if not page_label or not target_fold:
        return False
    if page_label == target_fold:
        return True
    if page_label.startswith(f"{target_fold} "):
        suffix = page_label[len(target_fold) :]
        if not any(ch.isalnum() for ch in suffix):
            return True
    norm_page = _normalize_playlist_label(page_label)
    norm_target = _normalize_playlist_label(target_fold)
    if norm_target and norm_page == norm_target:
        return True
    compact_page = _compact_playlist_key(page_label)
    compact_target = _compact_playlist_key(target_fold)
    return bool(compact_target) and compact_page == compact_target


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


def _is_search_url_for_query(url: str, query: str) -> bool:
    """Return True when `url` is https://music.youtube.com/search matching `query`."""
    parsed = _parse_ytm_url(url)
    if parsed is None:
        return False
    path, qs = parsed
    if path.rstrip("/") != "/search":
        return False
    target = " ".join((query or "").split()).casefold()
    if not target:
        return False
    return any(" ".join((val or "").split()).casefold() == target for val in qs.get("q", []))


def _is_nav_destination_url(url: str, action: str) -> bool:
    """Return True when `url` confirms the requested Home or Library destination."""
    parsed = _parse_ytm_url(url)
    if parsed is None:
        return False
    path = parsed[0].rstrip("/") or "/"
    if action == "home":
        return path == "/"
    if action == "library":
        return path == "/library" or path.startswith("/library/")
    return False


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
            doc = root.FindFirst(4, doc_cond)
            if not doc:
                _wake_chromium_uia(hwnd)
                doc = root.FindFirst(4, doc_cond)
                if not doc:
                    return False

            # Search inside the page Document first (top-down hits header controls
            # before the bottom player bar and avoids Edge browser chrome buttons).
            scope = doc

            exact_set = {n.strip().casefold() for n in exact_names if n.strip()}
            exact_compact = {ck for n in exact_names if (ck := _compact_playlist_key(n))}
            pref = prefix_name.strip().casefold()
            best_item = None
            best_rank = 0

            for ctype in control_types:
                cond = uia.CreatePropertyCondition(mod.UIA_ControlTypePropertyId, ctype)
                arr = scope.FindAll(4, cond)
                for i in range(min(arr.Length, 800)):
                    item = arr.GetElement(i)
                    name = (item.CurrentName or "").strip()
                    low = name.casefold()
                    if not low:
                        continue
                    rank = 0
                    if low in exact_set or (
                        exact_compact and _compact_playlist_key(name) in exact_compact
                    ):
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
            if pattern_obj is not None:
                invoker = pattern_obj.QueryInterface(mod.IUIAutomationInvokePattern)
                invoker.Invoke()
                return True
            # Fallback for Chromium custom buttons exposing LegacyIAccessible only.
            legacy_id = getattr(mod, "UIA_LegacyIAccessiblePatternId", 10018)
            legacy_obj = best_item.GetCurrentPattern(legacy_id)
            if legacy_obj is not None:
                legacy = legacy_obj.QueryInterface(mod.IUIAutomationLegacyIAccessiblePattern)
                legacy.DoDefaultAction()
                return True
            return False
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


def _wait_for_target_playlist_url(
    hwnd: int,
    target_name: str,
    *,
    is_liked: bool,
    timeout_s: float = _PLAYLIST_LOAD_TIMEOUT_S,
) -> tuple[str, str]:
    """Poll `RootWebArea` until URL/title matches the requested playlist or timeout."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    url, title = _read_root_url_and_title(hwnd)
    while (
        not _is_on_target_playlist_url(url, target_name, is_liked=is_liked, page_title=title)
        and time.monotonic() < deadline
    ):
        time.sleep(_ADAPTIVE_POLL_S)
        url, title = _read_root_url_and_title(hwnd)
    return (url, title)


def _wait_for_nav_url(
    hwnd: int,
    action: str,
    timeout_s: float = _NAV_LOAD_TIMEOUT_S,
) -> tuple[str, str]:
    """Poll `RootWebArea` until URL matches Home or Library destination or timeout."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    url, title = _read_root_url_and_title(hwnd)
    while not _is_nav_destination_url(url, action) and time.monotonic() < deadline:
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


def _window_process_name(pid: int) -> str:
    """Return lowercased executable basename for `pid` on Windows, or ''."""
    if _OS != "Windows" or pid <= 0:
        return ""
    try:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        process_query_limited = 0x1000
        handle = kernel32.OpenProcess(process_query_limited, False, int(pid))
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return ""
            path = buf.value
            return path.rsplit("\\", 1)[-1].rsplit("/", 1)[-1].casefold()
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return ""


def _is_verified_ytm_window(hwnd: int, pid: int, title: str) -> bool:
    """Verify a candidate window is the YouTube Music PWA (not an unrelated editor)."""
    if not _is_ytm_app_window_title(title):
        return False
    url, _doc_title = _read_root_url_and_title(hwnd)
    if url:
        return _parse_ytm_url(url) is not None
    proc_name = _window_process_name(pid)
    return proc_name in _YTM_HOST_PROCESS_NAMES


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
            if not _is_verified_ytm_window(int(hwnd), pid, title):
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
    if action in ("play_pause", "play", "pause"):
        pyautogui.press(";")
    elif action == "next":
        pyautogui.hotkey("shift", "n")
    elif action == "previous":
        pyautogui.hotkey("shift", "p")
    elif action == "mute":
        pyautogui.press("m")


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
            _media_outcome(
                outcome.done(
                    "youtube_music",
                    command="play",
                    playing=True,
                    already_playing=True,
                ),
                track=before.title,
                artist=before.artist,
            ),
        )

    if action == "pause" and before.status in ("paused", "stopped"):
        return (
            "YouTube Music is already paused.",
            outcome.done("youtube_music", command=action, playing=False, already_paused=True),
        )

    if action == "stop" and before.status == "stopped":
        return (
            "YouTube Music is already stopped.",
            outcome.done("youtube_music", command="stop", playing=False, already_stopped=True),
        )

    res = _ytm_smtc.send_command(app_id, cmd)
    if res is None or not res.found:
        return None
    if res.dispatched and not res.ok:
        return (
            f"Sent {action.replace('_', ' ')} to YouTube Music, but the reply was lost; did not retry.",
            outcome.unverified(
                "youtube_music",
                "command was dispatched but media session reply was lost",
                command=action,
            ),
        )
    if not res.ok:
        return (
            f"YouTube Music did not accept the {action.replace('_', ' ')} command.",
            outcome.unverified(
                "youtube_music",
                "command was rejected by media session",
                command=action,
            ),
        )

    if action == "play":
        after = _poll_smtc_status(app_id, expect=("playing",), timeout_s=_PLAY_VERIFY_TIMEOUT_S)
        if after is not None and after.status == "playing":
            label = _format_track(after.title, after.artist)
            ui = f"Playing '{label}'." if label else "Playback resumed in YouTube Music."
            return (
                ui,
                _media_outcome(
                    outcome.done(
                        "youtube_music",
                        command="play",
                        playing=True,
                    ),
                    track=after.title,
                    artist=after.artist,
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

    if action == "stop":
        after = _poll_smtc_status(app_id, expect=("stopped",), timeout_s=_PAUSE_VERIFY_TIMEOUT_S)
        if after is not None and after.status == "stopped":
            return (
                "Stopped YouTube Music.",
                outcome.done("youtube_music", command="stop", playing=False),
            )
        reason = (
            "playback paused; stop not confirmed"
            if after is not None and after.status == "paused"
            else "stop not confirmed"
        )
        return (
            f"Sent stop to YouTube Music ({reason}).",
            outcome.unverified("youtube_music", reason, command="stop"),
        )

    if action == "pause":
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
                _media_outcome(
                    outcome.done(
                        "youtube_music",
                        command="play_pause",
                        playing=playing_now,
                    ),
                    track=after.title,
                    artist=after.artist,
                ),
            )
        return (
            "Toggled playback in YouTube Music.",
            outcome.unverified(
                "youtube_music", "playback toggle not confirmed", command="play_pause"
            ),
        )

    # next / previous — require a known baseline title before confirming a change.
    verb = "next" if action == "next" else "previous"
    before_title = (before.title or "").strip()
    if not before_title:
        return (
            f"Sent {verb} track to YouTube Music.",
            outcome.unverified(
                "youtube_music",
                "baseline track unavailable; track change not confirmed",
                command=action,
            ),
        )
    after = _poll_smtc_track_change(app_id, before_title, timeout_s=_TRACK_CHANGE_TIMEOUT_S)
    after_title = (after.title or "").strip() if after is not None else ""
    if after_title and after_title.casefold() != before_title.casefold():
        label = _format_track(after_title, after.artist if after is not None else "")
        action_verb = "Skipped to" if action == "next" else "Went back to"
        return (
            f"{action_verb} '{label}'.",
            _media_outcome(
                outcome.done(
                    "youtube_music",
                    command=action,
                    playing=(after is not None and after.status == "playing"),
                ),
                track=after_title,
                artist=after.artist if after is not None else "",
            ),
        )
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

    if action == "stop":
        return (
            "Cannot stop YouTube Music without an active media session.",
            outcome.unverified(
                "youtube_music",
                "stop shortcut unavailable without active media session",
                command="stop",
            ),
        )

    if not _PYAUTOGUI:
        return (
            "Cannot control YouTube Music playback because pyautogui is not installed.",
            outcome.failed("youtube_music", "pyautogui is not installed", command=action),
        )

    track_before, state_before = _read_uia_shell_info(win.hwnd)
    if action == "play":
        if state_before is True:
            ui = (
                f"Already playing '{track_before}'."
                if track_before
                else "YouTube Music is already playing."
            )
            return (
                ui,
                _media_outcome(
                    outcome.done(
                        "youtube_music",
                        command="play",
                        playing=True,
                        already_playing=True,
                    ),
                    track=track_before,
                ),
            )
        if state_before is None:
            return (
                "Cannot confirm YouTube Music playback state; skipped toggling play.",
                outcome.unverified(
                    "youtube_music",
                    "cannot confirm current playback state; skipped toggle",
                    command="play",
                    playing=False,
                ),
            )
    if action == "pause":
        if state_before is False:
            return (
                "YouTube Music is not currently playing.",
                outcome.done("youtube_music", command=action, playing=False, already_paused=True),
            )
        if state_before is None:
            return (
                "Cannot confirm YouTube Music playback state; skipped toggling pause.",
                outcome.unverified(
                    "youtube_music",
                    "cannot confirm current playback state; skipped toggle",
                    command="pause",
                ),
            )

    prev_hwnd = _get_foreground_hwnd()
    moved_focus = False
    if _is_foreground(win.hwnd):
        focused = True
    else:
        focused = _focus_hwnd(win.hwnd)
        moved_focus = focused
    if not focused:
        return (
            "Could not focus the YouTube Music window.",
            outcome.failed("youtube_music", "could not focus YouTube Music window", command=action),
        )

    time.sleep(_KEY_SETTLE_S)
    if not _is_foreground(win.hwnd):
        return (
            "YouTube Music lost focus before sending the playback command.",
            outcome.failed("youtube_music", "window lost focus", command=action),
        )

    try:
        pyautogui.press("escape")
        time.sleep(_KEY_SETTLE_S)
        if not _is_foreground(win.hwnd):
            return (
                "YouTube Music lost focus before sending the playback command.",
                outcome.failed("youtube_music", "window lost focus", command=action),
            )
        if action in ("play_pause", "play", "pause"):
            pyautogui.press(";")
        elif action == "next":
            pyautogui.hotkey("shift", "n")
        elif action == "previous":
            pyautogui.hotkey("shift", "p")
        elif action == "mute":
            pyautogui.press("m")
        time.sleep(_KEY_SETTLE_S)
    finally:
        if moved_focus and prev_hwnd and prev_hwnd != win.hwnd and _is_foreground(win.hwnd):
            _focus_hwnd(prev_hwnd)

    if action == "play":
        track_after, state_after = _poll_playback_state(
            win.hwnd, expect_playing=True, timeout_s=_PLAY_VERIFY_TIMEOUT_S
        )
        if state_after is True:
            ui = (
                f"Playing '{track_after}'." if track_after else "Playback resumed in YouTube Music."
            )
            return (
                ui,
                _media_outcome(
                    outcome.done(
                        "youtube_music",
                        command="play",
                        playing=True,
                    ),
                    track=track_after,
                ),
            )
        return (
            "Sent play to YouTube Music, but audio is not playing yet.",
            outcome.unverified(
                "youtube_music", "audio did not start", command="play", playing=False
            ),
        )

    if action == "pause":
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
        before_norm = (track_before or "").strip()
        if not before_norm:
            return (
                f"Sent {action} track to YouTube Music.",
                outcome.unverified(
                    "youtube_music",
                    "baseline track unavailable; track change not confirmed",
                    command=action,
                ),
            )
        track_after = _poll_track_change(win.hwnd, before_norm)
        if track_after and track_after.strip().casefold() != before_norm.casefold():
            verb = "Skipped to" if action == "next" else "Went back to"
            return (
                f"{verb} '{track_after}'.",
                _media_outcome(
                    outcome.done("youtube_music", command=action),
                    track=track_after,
                ),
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
        outcome.unverified("youtube_music", "playback toggle not confirmed", command="play_pause"),
    )


def _clipboard_has_non_text_windows() -> bool:
    """Return True if the Windows clipboard holds any non-text format or cannot be opened."""
    if _OS != "Windows":
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        if not user32.OpenClipboard(0):
            return True
        try:
            fmt = 0
            while True:
                fmt = user32.EnumClipboardFormats(fmt)
                if not fmt:
                    return False
                if int(fmt) not in _TEXT_CLIPBOARD_FORMATS:
                    return True
        finally:
            user32.CloseClipboard()
    except Exception:
        return True


def _type_unicode_windows(text: str) -> bool:
    """Type Unicode text via Win32 SendInput KEYEVENTF_UNICODE without touching clipboard."""
    if _OS != "Windows" or not text:
        return False
    try:
        from ctypes import wintypes

        class _MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", wintypes.LONG),
                ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class _KEYBDINPUT(ctypes.Structure):
            _fields_ = [
                ("wVk", wintypes.WORD),
                ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class _HARDWAREINPUT(ctypes.Structure):
            _fields_ = [
                ("uMsg", wintypes.DWORD),
                ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD),
            ]

        class _INPUT_UNION(ctypes.Union):
            _fields_ = [
                ("mi", _MOUSEINPUT),
                ("ki", _KEYBDINPUT),
                ("hi", _HARDWAREINPUT),
            ]

        class _INPUT(ctypes.Structure):
            _fields_ = [
                ("type", wintypes.DWORD),
                ("union", _INPUT_UNION),
            ]

        input_keyboard = 1
        keyeventf_keyup = 0x0002
        keyeventf_unicode = 0x0004
        raw = text.encode("utf-16-le")
        code_units = [int.from_bytes(raw[i : i + 2], "little") for i in range(0, len(raw), 2)]
        arr = (_INPUT * (len(code_units) * 2))()
        for idx, unit in enumerate(code_units):
            down = arr[idx * 2]
            down.type = input_keyboard
            down.union.ki = _KEYBDINPUT(0, unit, keyeventf_unicode, 0, 0)
            up = arr[idx * 2 + 1]
            up.type = input_keyboard
            up.union.ki = _KEYBDINPUT(0, unit, keyeventf_unicode | keyeventf_keyup, 0, 0)

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        sent = user32.SendInput(len(arr), arr, ctypes.sizeof(_INPUT))
        return int(sent) == len(arr)
    except Exception:
        return False


def _save_clipboard() -> tuple[bool, str]:
    if not _PYPERCLIP:
        return (False, "")
    if _clipboard_has_non_text_windows():
        return (False, "")
    try:
        value = pyperclip.paste()
        if isinstance(value, str):
            return (True, value)
    except Exception:
        pass
    return (False, "")


def _restore_clipboard(saved: bool, text: str, *, written: str = "") -> None:
    if not saved or not _PYPERCLIP or not written:
        return
    try:
        current = pyperclip.paste()
        if current == written:
            pyperclip.copy(text)
    except Exception:
        pass


def _paste_text(text: str, *, allow_clipboard: bool = True) -> None:
    if allow_clipboard and _PYPERCLIP:
        pyperclip.copy(text)
        pyautogui.hotkey("ctrl", "v")
        time.sleep(_PASTE_SETTLE_S)
    elif _type_unicode_windows(text):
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
    *,
    prev_status: str = "",
    prev_title: str = "",
    prev_playing: bool | None = None,
    prev_uia_track: str = "",
) -> tuple[str, str]:
    """Verify playback strictly via SMTC (preferred) or UIA shell fallback."""
    if app_id and _ytm_smtc.available():
        need_track_change = prev_status == "playing" and bool(prev_title.strip())
        if need_track_change:
            st = _poll_smtc_for_search(
                app_id,
                need_track_change=True,
                prev_title=prev_title,
                timeout_s=_PLAY_VERIFY_TIMEOUT_S,
            )
        else:
            st = _poll_smtc_status(app_id, expect=("playing",), timeout_s=_PLAY_VERIFY_TIMEOUT_S)
        if st is not None and st.found:
            cur_fold = (st.title or "").strip().casefold()
            prev_fold = prev_title.strip().casefold()
            switched = (not need_track_change) or (bool(cur_fold) and cur_fold != prev_fold)
            if st.status == "playing" and switched:
                label = _format_track(st.title, st.artist)
                ui = (
                    f"Playing '{label}' from {target_name}."
                    if label
                    else f"Playing {target_name} in YouTube Music."
                )
                return (
                    ui,
                    _media_outcome(
                        outcome.done(
                            "youtube_music",
                            command="play_playlist",
                            playlist=target_name,
                            playing=True,
                        ),
                        track=st.title,
                        artist=st.artist,
                    ),
                )
            if st.status == "changing":
                reason = "track is still buffering"
            elif need_track_change and st.status == "playing":
                reason = "clicked play but track did not switch to requested playlist"
            else:
                reason = "playlist opened but audio did not start"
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

    need_uia_change = prev_playing is True and bool(prev_uia_track.strip())
    prev_uia_fold = prev_uia_track.strip().casefold()
    if need_uia_change:
        deadline = time.monotonic() + _PLAY_VERIFY_TIMEOUT_S
        track_after, state_after = _read_uia_shell_info(win.hwnd)
        while time.monotonic() < deadline:
            cur_fold = (track_after or "").strip().casefold()
            if state_after is True and cur_fold and cur_fold != prev_uia_fold:
                break
            time.sleep(_VERIFY_POLL_S)
            track_after, state_after = _read_uia_shell_info(win.hwnd)
    else:
        track_after, state_after = _poll_playback_state(
            win.hwnd, expect_playing=True, timeout_s=_PLAY_VERIFY_TIMEOUT_S
        )
    cur_fold = (track_after or "").strip().casefold()
    switched = (not need_uia_change) or (bool(cur_fold) and cur_fold != prev_uia_fold)
    if state_after is True and switched:
        ui = (
            f"Playing '{track_after}' from {target_name}."
            if track_after
            else f"Playing {target_name} in YouTube Music."
        )
        return (
            ui,
            _media_outcome(
                outcome.done(
                    "youtube_music",
                    command="play_playlist",
                    playlist=target_name,
                    playing=True,
                ),
                track=track_after,
            ),
        )
    reason = (
        "clicked play but track did not switch to requested playlist"
        if need_uia_change and state_after is True
        else "playlist opened but audio did not start"
    )
    return (
        f"Opened '{target_name}', but playback did not start.",
        outcome.unverified(
            "youtube_music",
            reason,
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

    # Fast URL check (~18 ms): only skip Library nav when strictly on the target /playlist?list=... page.
    current_url, current_title = _read_root_url_and_title(win.hwnd)
    already_on_target = _is_on_target_playlist_url(
        current_url, target_name, is_liked=is_liked, page_title=current_title
    )

    opened_playlist = already_on_target
    matched_title = current_title if already_on_target else ""
    if not already_on_target:
        # Escape blurs any focused search input so 'g' 'l' isn't typed as text.
        if not _is_foreground(win.hwnd):
            return (
                "YouTube Music lost focus before opening Library.",
                outcome.failed("youtube_music", "window lost focus"),
            )
        pyautogui.press("escape")
        time.sleep(_KEY_SETTLE_S)
        if not _is_foreground(win.hwnd):
            return (
                "YouTube Music lost focus before opening Library.",
                outcome.failed("youtube_music", "window lost focus"),
            )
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
        if not opened_via_uia:
            # Recheck focus after UIA wait before sending Ctrl+F.
            if not _is_foreground(win.hwnd):
                return (
                    "YouTube Music lost focus before looking up the playlist in Library.",
                    outcome.failed("youtube_music", "window lost focus before find"),
                )
            # Fallback: in-app Find (Ctrl+F). Edge hosts the Find bar in an owned popup HWND.
            saved, saved_text = _save_clipboard()
            wrote_clipboard = False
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
                _paste_text(target_name, allow_clipboard=saved)
                wrote_clipboard = saved
                if not _is_foreground(win.hwnd, allow_owned_popup=True):
                    return (
                        "YouTube Music lost focus before submitting the find query.",
                        outcome.failed("youtube_music", "window lost focus during find"),
                    )
                pyautogui.press("enter")
                time.sleep(_FIND_MATCH_WAIT_S)
                if not _is_foreground(win.hwnd, allow_owned_popup=True):
                    return (
                        "YouTube Music lost focus before closing Find.",
                        outcome.failed("youtube_music", "window lost focus during find"),
                    )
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
                _restore_clipboard(
                    saved, saved_text, written=target_name if wrote_clipboard else ""
                )

        nav_url_timeout = 6.0 if launched else _PLAYLIST_LOAD_TIMEOUT_S
        new_url, new_title = _wait_for_target_playlist_url(
            win.hwnd,
            target_name,
            is_liked=is_liked,
            timeout_s=nav_url_timeout,
        )
        if _is_on_target_playlist_url(
            new_url, target_name, is_liked=is_liked, page_title=new_title
        ):
            opened_playlist = True
            matched_title = new_title

    if autoplay:
        app_id = _discover_ytm_app_id() if _ytm_smtc.available() else ""
        prev_status = ""
        prev_title = ""
        prev_playing: bool | None = None
        prev_uia_track = ""
        if app_id and _ytm_smtc.available():
            prev_state = _ytm_smtc.get_state(app_id)
            if prev_state is not None and prev_state.found:
                prev_status = prev_state.status
                prev_title = prev_state.title
        else:
            prev_uia_track, prev_playing = _read_uia_shell_info(win.hwnd)

        # Even if RootWebArea URL lagged behind the transition, a uniquely named
        # button like "Play Liked Music" is only safe to invoke when matched exactly.
        if not opened_playlist:
            clicked_play = _wait_and_invoke_uia_control(
                win.hwnd,
                exact_names=(f"Play {target_name}",),
                control_types=(50000,),  # Button only
                timeout_s=2.5 if launched else 1.5,
            )
            if clicked_play:
                _LOG.info(
                    f"youtube_music play_playlist clicked exact '{f'Play {target_name}'}' "
                    f"despite delayed URL (target={target_name!r}, is_liked={is_liked})"
                )
                return _verify_playlist_playback(
                    win,
                    app_id,
                    target_name,
                    prev_status=prev_status,
                    prev_title=prev_title,
                    prev_playing=prev_playing,
                    prev_uia_track=prev_uia_track,
                )
            _LOG.warning(
                f"youtube_music play_playlist unverified: playlist URL not confirmed "
                f"(target={target_name!r}, is_liked={is_liked}, already_on_target={already_on_target})"
            )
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

        # Include the matched live playlist title (e.g. "Play #trippy (^_^♪)")
        # when it differs from the spoken query due to decorative symbols/emoji.
        matched_label = "" if is_liked else _parse_track_from_title(matched_title)
        exact_play_candidates = [f"Play {target_name}"]
        if matched_label:
            exact_play_candidates.append(f"Play {matched_label}")
        exact_play_candidates.append("Play all")
        exact_play_names = tuple(dict.fromkeys(exact_play_candidates))

        # Prefer playlist-specific Play buttons before bare "Play" so a mini-player
        # button is never clicked ahead of "Play Liked Music" / "Play all".
        clicked_play = _wait_and_invoke_uia_control(
            win.hwnd,
            exact_names=exact_play_names,
            prefix_name=f"Play {target_name}",
            control_types=(50000,),  # Button only
            timeout_s=_PLAYLIST_LOAD_TIMEOUT_S,
        )
        if not clicked_play:
            clicked_play = _wait_and_invoke_uia_control(
                win.hwnd,
                exact_names=("Play",),
                control_types=(50000,),  # Button only
                timeout_s=1.0,
            )
        if clicked_play:
            _LOG.info(
                f"youtube_music play_playlist clicked Play "
                f"(target={target_name!r}, is_liked={is_liked}, already_on_target={already_on_target})"
            )
            return _verify_playlist_playback(
                win,
                app_id,
                target_name,
                prev_status=prev_status,
                prev_title=prev_title,
                prev_playing=prev_playing,
                prev_uia_track=prev_uia_track,
            )
        _LOG.warning(
            f"youtube_music play_playlist unverified: play button not found "
            f"(target={target_name!r}, is_liked={is_liked}, already_on_target={already_on_target})"
        )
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
    if not _is_foreground(win.hwnd):
        return (
            "YouTube Music lost focus before navigating.",
            outcome.failed("youtube_music", "window lost focus"),
        )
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
    nav_url, _nav_title = _wait_for_nav_url(win.hwnd, action, timeout_s=_NAV_LOAD_TIMEOUT_S)
    if _is_nav_destination_url(nav_url, action):
        prefix = "Opened YouTube Music and went to" if launched else "Navigated to"
        return (
            f"{prefix} {dest}.",
            outcome.done("youtube_music", command=action, destination=dest),
        )
    return (
        f"Sent navigation shortcut for {dest} in YouTube Music.",
        outcome.unverified(
            "youtube_music",
            "navigation destination could not be confirmed",
            command=action,
            destination=dest,
        ),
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
                    _media_outcome(
                        outcome.done(
                            "youtube_music",
                            command="play_song",
                            query=query,
                            playing=True,
                        ),
                        track=st.title,
                        artist=st.artist,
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
            _media_outcome(
                outcome.done(
                    "youtube_music",
                    command="play_song",
                    query=query,
                    playing=True,
                ),
                track=track_after,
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
    wrote_clipboard = False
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
        _paste_text(query, allow_clipboard=saved)
        wrote_clipboard = saved
        if not _is_foreground(win.hwnd):
            return (
                "YouTube Music lost focus before submitting the search query.",
                outcome.failed("youtube_music", "window lost focus"),
            )
        pyautogui.press("enter")
        time.sleep(_KEY_SETTLE_S)
    finally:
        _restore_clipboard(saved, saved_text, written=query if wrote_clipboard else "")

    prefix = "Opened YouTube Music and searched" if launched else "Searched"
    search_url, _search_title = _wait_for_search_url(win.hwnd, timeout_s=_SEARCH_LOAD_TIMEOUT_S)
    search_confirmed = _is_search_url_for_query(search_url, query)

    if playlist_search:
        if search_confirmed:
            return (
                f"{prefix} for playlist '{query}' in YouTube Music.",
                outcome.done("youtube_music", command="search_playlist", query=query),
            )
        return (
            f"Submitted playlist search for '{query}' in YouTube Music.",
            outcome.unverified(
                "youtube_music",
                "search query submission could not be confirmed",
                command="search_playlist",
                query=query,
            ),
        )
    if for_play:
        if not search_confirmed:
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
    if search_confirmed:
        return (
            f"{prefix} for '{query}' in YouTube Music.",
            outcome.done("youtube_music", command="search", query=query),
        )
    return (
        f"Submitted search for '{query}' in YouTube Music.",
        outcome.unverified(
            "youtube_music",
            "search query submission could not be confirmed",
            command="search",
            query=query,
        ),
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
                    _media_outcome(
                        outcome.done(
                            "youtube_music",
                            command="now_playing",
                            playing=playing,
                            playback_status=st.status,
                        ),
                        track=st.title,
                        artist=st.artist,
                    ),
                )

    track = _parse_track_from_title(win.title) or _read_track_from_uia(win.hwnd)
    if track:
        return (
            f"Currently showing '{track}' in YouTube Music.",
            _media_outcome(outcome.done("youtube_music", command="now_playing"), track=track),
        )
    return (
        "YouTube Music is open, but no track is currently shown.",
        outcome.done("youtube_music", command="now_playing", playing=False),
    )


def _dispatch_cold_launch(player, action: str, work) -> str:
    """Run a cold YouTube Music launch + action on a background thread when player is attached."""

    def _worker() -> None:
        try:
            with _ACTION_LOCK:
                ui, model = work()
            _finish(player, ui, model)
        except Exception as exc:
            _LOG.warning(f"youtube_music background failed: {type(exc).__name__}")
            _finish(
                player,
                "YouTube Music could not complete the request.",
                outcome.failed("youtube_music", type(exc).__name__, command=action),
            )

    started_msg = _finish(
        player,
        "Opening YouTube Music in the background.",
        outcome.started("youtube_music", command=action, launching=True),
    )
    threading.Thread(
        target=_worker,
        daemon=True,
        name=f"ytm-{action}",
    ).start()
    return started_msg


def _open_action_body() -> tuple[str, str]:
    launched = _launch_ytm_app()
    if launched is not None:
        return (
            "Opened the YouTube Music app.",
            outcome.done("youtube_music", command="open"),
        )
    return (
        "Could not find or launch the installed YouTube Music app.",
        outcome.failed("youtube_music", "app launch failed", command="open"),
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
            if player is not None:
                return _dispatch_cold_launch(player, "open", _open_action_body)
            ui, model = _open_action_body()
            return _finish(player, ui, model)

        if action in _TRANSPORT_ACTIONS:
            with _ACTION_LOCK:
                ui, model = _run_transport(action)
            return _finish(player, ui, model)

        if action in _NAV_ACTIONS:
            if player is not None and _find_ytm_window() is None:
                return _dispatch_cold_launch(player, action, lambda a=action: _run_nav(a))
            with _ACTION_LOCK:
                ui, model = _run_nav(action)
            return _finish(player, ui, model)

        if action == "play_liked":
            if player is not None and _find_ytm_window() is None:
                return _dispatch_cold_launch(
                    player,
                    action,
                    lambda: _open_library_item_in_app("Liked Music", is_liked=True, autoplay=True),
                )
            with _ACTION_LOCK:
                ui, model = _open_library_item_in_app("Liked Music", is_liked=True, autoplay=True)
            return _finish(player, ui, model)

        if action in ("playlist", "play_playlist"):
            query = _strip_playlist_wrapper_words(_sanitize_query(params.get("query")))
            if not query:
                return _finish(
                    player,
                    "Tell me which playlist name to look for in your Library.",
                    outcome.failed("youtube_music", "missing playlist query"),
                )
            autoplay = action == "play_playlist" or bool(params.get("autoplay", False))
            if query.casefold() in ("liked", "liked music", "liked songs", "liked list", "likes"):
                if player is not None and _find_ytm_window() is None:
                    return _dispatch_cold_launch(
                        player,
                        action,
                        lambda ap=autoplay: _open_library_item_in_app(
                            "Liked Music", is_liked=True, autoplay=ap
                        ),
                    )
                with _ACTION_LOCK:
                    ui, model = _open_library_item_in_app(
                        "Liked Music", is_liked=True, autoplay=autoplay
                    )
                return _finish(player, ui, model)
            if player is not None and _find_ytm_window() is None:
                return _dispatch_cold_launch(
                    player,
                    action,
                    lambda q=query, ap=autoplay: _open_library_item_in_app(q, autoplay=ap),
                )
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
            if player is not None and _find_ytm_window() is None:
                return _dispatch_cold_launch(
                    player,
                    action,
                    lambda q=query, fp=(action == "play_song"), ps=(action == "search_playlist"): (
                        _run_search(q, for_play=fp, playlist_search=ps)
                    ),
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
