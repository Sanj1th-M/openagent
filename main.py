from __future__ import annotations

import platform as _platform
import subprocess as _subprocess

# ── Nuclear: force CREATE_NO_WINDOW on EVERY subprocess call on Windows ───────
# This patches Popen itself, so no per-file flag is needed anywhere.
if _platform.system() == "Windows":
    _OrigPopen = _subprocess.Popen

    class _Popen(_OrigPopen):
        def __init__(self, args, **kw):
            kw["creationflags"] = kw.get("creationflags", 0) | _subprocess.CREATE_NO_WINDOW
            kw.pop("startupinfo", None)   # drop any stale/shared STARTUPINFO
            super().__init__(args, **                       kw)

    _subprocess.Popen = _Popen


# ── Console must survive non-UTF-8 code pages ────────────────────────────────
# Every status line in this file carries an emoji, and on a legacy Windows
# console the active code page is the system one — cp1254 in Turkey, cp1251 in
# Russia, cp932 in Japan. Printing an emoji there raises UnicodeEncodeError, and
# because most of these prints sit inside the receive loop it takes the session
# down on startup. Reconfiguring to UTF-8 with a replacement fallback costs
# nothing and makes the app launch the same way in every locale.
import sys as _sys
from pathlib import Path as _Path
from core import runtime_log as _runtime_log

for _stream in ("stdout", "stderr"):
    try:
        _s = getattr(_sys, _stream, None)
        if _s is not None and hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass          # pythonw / redirected pipes / anything exotic — never fatal


# ── Select the project interpreter before importing application dependencies ──
def _ensure_project_python(
    argv: list[str] | None = None,
    *,
    project_root: _Path | None = None,
    executable: str | None = None,
) -> int | None:
    """Ensure `main.py` runs inside the project's `.venv` when present.

    Returns ``None`` when the current process should continue directly (already
    in the project `.venv`, frozen build, no `.venv` exists, or explicitly
    skipped). Otherwise spawns the `.venv` interpreter, waits for it to exit,
    and returns its exit code without silently falling back to system Python.
    """
    import os as _os

    if getattr(_sys, "frozen", False):
        return None
    if _os.environ.get("OPENAGENT_SKIP_VENV_REEXEC") == "1":
        return None
    if _os.environ.get("OPENAGENT_VENV_REEXEC") == "1":
        return None

    root = _runtime_log.get_project_root(project_root)
    exe = executable or _sys.executable
    if _runtime_log.is_interpreter_in_project_venv(exe, root):
        return None

    windowless = _Path(exe).name.lower() == "pythonw.exe"
    venv_py = _runtime_log.find_project_venv_python(root, windowless=windowless)
    if venv_py is None:
        return None

    cmd = [
        str(venv_py),
        str(_Path(__file__).resolve()),
        *(argv if argv is not None else _sys.argv[1:]),
    ]
    env = dict(_os.environ)
    env["OPENAGENT_VENV_REEXEC"] = "1"
    env["VIRTUAL_ENV"] = str(venv_py.parent.parent)
    popen_cls = globals().get("_OrigPopen", _subprocess.Popen)
    try:
        proc = popen_cls(cmd, env=env)
        return int(proc.wait())
    except OSError as exc:
        print(
            f"[openagent] Failed to launch project virtualenv interpreter '{venv_py}': {exc}",
            file=_sys.stderr,
        )
        return 1

if __name__ == "__main__":
    _reexec_rc = _ensure_project_python()
    if _reexec_rc is not None:
        raise SystemExit(_reexec_rc)

# ── HTTPS trusts the system's roots AND certifi's ────────────────────────────
# A Windows store that never fetched a root failed every urllib call to that
# site with an "SSL problem" (CERTIFICATE_VERIFY_FAILED). core/tls.py.
# Deferred out of top-level import so the GUI window appears immediately.
_tls_installed = False
_tls_lock = None


def _ensure_tls() -> None:
    global _tls_installed, _tls_lock
    if _tls_installed:
        return
    if _tls_lock is None:
        _tls_lock = _lazy_dep_locks["tls"]
    with _tls_lock:
        if _tls_installed:
            return
        try:
            from core import tls as _tls
            _tls.install()
        except Exception as _e:
            print(f"[tls] not installed: {type(_e).__name__}")
        _tls_installed = True

# ─────────────────────────────────────────────────────────────────────────────

import asyncio
from collections import deque
import hashlib
import logging
import re
import threading
import time
import json
import sys
import traceback
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np
    import sounddevice as sd
    from google import genai
    from google.genai import types

_lazy_import_lock = threading.RLock()
_lazy_dep_locks = {
    "sd": threading.RLock(),
    "np": threading.RLock(),
    "genai": threading.RLock(),
    "tls": threading.RLock(),
}


def _load_lazy_dep(name: str):
    if name in globals():
        return globals()[name]
    lock_key = "genai" if name in ("genai", "types") else name
    lock = _lazy_dep_locks.get(lock_key, _lazy_import_lock)
    with lock:
        if name in globals():
            return globals()[name]
        if name == "sd":
            try:
                import sounddevice as _sd_mod
                globals()["sd"] = _sd_mod
            except Exception:
                globals()["sd"] = None
        elif name == "np":
            import numpy as _np_mod
            globals()["np"] = _np_mod
        elif name in ("genai", "types"):
            if not _tls_installed:
                threading.Thread(target=_ensure_tls, daemon=True, name="startup-tls").start()
            try:
                from google import genai as _genai_mod
                from google.genai import types as _types_mod
                globals()["genai"] = _genai_mod
                globals()["types"] = _types_mod
            except Exception:
                globals()["genai"] = None
                globals()["types"] = None
        else:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        return globals()[name]


def _np():
    return globals()["np"] if "np" in globals() else _load_lazy_dep("np")


def _sd():
    return globals()["sd"] if "sd" in globals() else _load_lazy_dep("sd")


def _genai():
    return globals()["genai"] if "genai" in globals() else _load_lazy_dep("genai")


def _types():
    return globals()["types"] if "types" in globals() else _load_lazy_dep("types")


def __getattr__(name: str):
    if name in ("sd", "np", "genai", "types"):
        return _load_lazy_dep(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
from ui import JarvisUI
from memory.memory_manager import (
    load_memory, update_memory, format_memory_for_prompt,
    save_session_summary, pop_last_session,
    search_memory, set_trim_notifier,
)

# The file-backed tools (open_app, web_search, browser_control, …) are no longer
# imported or declared here — they self-describe via a TOOL dict in their own
# actions/*.py file and are auto-discovered by core.action_loader at startup.
# Only tools that are tied to live-session state stay inline in this file
# (screen_process, close_camera, save_memory, manage_monitor, shutdown_jarvis,
# system_status).
from core import outcome
from core.action_loader import strip_meta
from actions.screen_processor  import _capture_camera, _capture_screen
from actions.system_monitor    import SystemMonitor, get_system_status
from actions.proactive         import ProactiveEngine
from actions.background_monitor import (
    add_monitor, remove_monitor, list_monitors, check_all as monitor_check_all,
)
from actions.web_search        import _news as _fetch_news_sync
from memory.config_manager     import (
    get_brief_enabled, get_media_resolution, get_proactive_audio_enabled,
    get_push_to_talk_enabled, get_thinking_enabled, get_turn_tuning, get_voice,
    get_wake_word_enabled, save_wake_word_enabled,    get_input_device, get_output_device,
)
from core                     import gemini as _gemini
from core.plugin_loader        import discover_plugins
from core                      import undo as undo_stack
from core                      import confirm as confirm_gate
from core                      import file_confirm as _file_confirm
from plugins                   import _antigravity_voice as _ag_voice
from core                      import audio_devices
from core                      import runtime_log
from core.action_loader        import discover_actions
from core.echo                 import EchoGuard
from core.mic_supervisor       import MicrophoneSupervisor
from core.viseme               import VisemeStream
from core.wake_word            import (
    WakeWordDetector, is_installed as wake_is_installed,
    is_ready as wake_is_ready, install_and_download as wake_install,
)

# How long the assistant stays awake with no user speech before it auto-sleeps
# again (wake-word mode only).
WAKE_SLEEP_TIMEOUT = 120.0   # seconds (2 minutes)

def get_base_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent

BASE_DIR        = get_base_dir()
API_CONFIG_PATH = BASE_DIR / "config" / "api_keys.json"
PROMPT_PATH     = BASE_DIR / "core" / "prompt.txt"
# The conversation's model. A NAME, not a decision: the ladder lives in
# core/gemini.py and this is only whichever rung is currently in use, kept here
# as a module attribute because plugins read it (chat_takeover asks main for it
# so that upgrading the assistant upgrades the plugin too).
#
# It is reassigned on every connect, so a model that runs out of quota is
# stepped over and the assistant keeps talking instead of failing to start.
LIVE_MODEL          = "models/gemini-3.1-flash-live-preview"
CHANNELS            = 1
SEND_SAMPLE_RATE    = 16000 
RECEIVE_SAMPLE_RATE = 24000
CHUNK_SIZE          = 1024
# 2048 samples @ 16 kHz mono int16 = 128 ms (4096 B) per callback — 2x buffer
# headroom over 64 ms on Windows MME/DirectSound to prevent input overflows
# during GC or UI spikes, while keeping speaker output latency at CHUNK_SIZE.
MIC_BLOCKSIZE       = 2048
# 600 × 2400 B (50 ms at 24 kHz 16-bit mono PCM) = 30 s max (~1.37 MiB)
AUDIO_IN_QUEUE_MAXSIZE = 600
# Up to 200 queued mic frames (capped further by OUT_QUEUE_MAX_BYTES = 30 s).
# At MIC_BLOCKSIZE=2048 (4096 B, 128 ms), 200 frames = 25.6 s max (~800 KiB).
OUT_QUEUE_MAXSIZE = 200
# Both dashboard browser capture paths emit 16 kHz mono PCM16: AudioWorklet
# batches 1,024 samples (2,048 B), while the ScriptProcessor fallback emits
# 4,096 samples (8,192 B).  Bound each frame to that largest valid client
# frame and the queue to 30 seconds (960,000 B) regardless of frame count.
RELAY_AUDIO_FRAME_MAX_BYTES = 8_192
OUT_QUEUE_MAX_BYTES = int(SEND_SAMPLE_RATE * 30.0) * 2 * CHANNELS

# RMS below which 16-bit PCM is treated as room silence; above _LEVEL_FULL it
# reads as a full-height waveform. Tuned so ordinary speech lands mid-range and
# the bars still move for a quiet talker — language- and device-independent.
_LEVEL_FLOOR = 60.0
_LEVEL_FULL  = 2600.0


def _pcm_level(samples) -> float:
    """Map a block of int16 PCM samples to a 0.0–1.0 loudness level for the HUD
    waveform. Returns 0.0 on empty/invalid input so it can never raise."""
    try:
        np_mod = _np()
        x = np_mod.asarray(samples, dtype=np_mod.float32)
        if x.size == 0:
            return 0.0
        rms = float(np_mod.sqrt(np_mod.mean(x * x)))
    except Exception:
        return 0.0
    if rms <= _LEVEL_FLOOR:
        return 0.0
    return min(1.0, (rms - _LEVEL_FLOOR) / (_LEVEL_FULL - _LEVEL_FLOOR))


# ── Viseme extraction ─────────────────────────────────────────────────────────
# The avatar's mouth used to be driven by one RMS value per ~200 ms write batch,
# which is five updates a second averaged over a fifth of a second — it could
# only ever flap. These read the *shape* of each 20 ms slice straight from the
# spectrum of the audio being played, so no transcript, no forced alignment and
# no language assumption: it works the same for Turkish and English.
#
# Two numbers come out. Openness tracks the first formant — F1 climbs as the jaw
# drops, so /a/ reads open and /i/ or /u/ read closed. Width tracks the second —
# F2 is high for spread vowels (/i/, /e/) and low for rounded ones (/u/, /o/).
# Extra time beyond the device's reported output latency before the microphone
# is trusted again: covers room decay and the speaker's own settling.
_TAIL_MARGIN = 0.25

# How long a sent turn may go unanswered before the session is presumed dead.
#
# A Live session can go half-dead: the server stops answering but the socket is
# never closed, so send_client_content() still succeeds — it is a write into a
# buffer — and `session.receive()` simply awaits forever. Nothing raises. The
# user's message reaches the activity log, the HUD stays on LISTENING, the
# terminal prints nothing, and the assistant is gone until it is restarted.
# That was the single worst failure this app could have, because it looked
# exactly like the model choosing not to reply.
#
# The threshold is turn-scoped rather than idle-scoped, and measured rather than
# guessed. An idle session receives NOTHING: watched for 150 s after a reply,
# not one frame arrived unprompted, so "silence" cannot mean "dead". But an
# ANSWERED turn is fast — first audio at 1.2 s, turn_complete at 3.6 s. Thirty
# seconds is twenty-five times the measured first response, which leaves room
# for a slow tool call (those send their own traffic, which clears the deadline)
# while turning an unbounded hang into a blip.
_STALL_LIMIT = 30.0
_SCREEN_SHARE_INTERVAL = 1.0
_SCREEN_SHARE_MAX_ERRORS = 3

_VIS_WIN = 1024        # ~43 ms analysis window at 24 kHz: enough for formants
_VIS_HOP = 480         # 20 ms between frames, i.e. 50 shapes a second

# Delay from handing the first bytes of a reply to an already-running output
# stream to hearing them: one callback period, plus whatever the DAC adds.
_FIRST_SOUND = CHUNK_SIZE / RECEIVE_SAMPLE_RATE      # ~43 ms
# How far past the device's own buffer the mouth's timeline may drift before it
# is re-anchored. The buffer is the hard limit on how much audio can be queued
# ahead, so anything beyond it plus a margin for clock error is impossible.
_CURSOR_SLACK = 0.15

# Erring early is the safe direction. A viewer tolerates a mouth that moves
# slightly before the sound far better than one that moves after it — the
# broadcast limits are about 45 ms of lag against 125 ms of lead — so where
# this is uncertain it is biased to lead.


def _pcm_visemes(samples, sr: int = 24000):
    """Slice a PCM block into (level, openness, width) frames, one per 20 ms.

    Returns [] on anything unexpected — the mouth falls back to loudness-only
    articulation rather than the caller having to handle an error.
    """
    try:
        np_mod = _np()
        x = np_mod.asarray(samples, dtype=np_mod.float32)
        if x.size < _VIS_WIN:
            return []
        win = np_mod.hanning(_VIS_WIN).astype(np_mod.float32)
        freqs = np_mod.fft.rfftfreq(_VIS_WIN, 1.0 / sr)
        b_f1_lo = (freqs >= 150) & (freqs < 450)     # F1 of close vowels
        b_f1_hi = (freqs >= 450) & (freqs < 1100)    # F1 of open vowels
        b_f2_bk = (freqs >= 600) & (freqs < 1300)    # F2 of rounded vowels
        b_f2_fr = (freqs >= 1700) & (freqs < 3200)   # F2 of spread vowels
        b_hiss = (freqs >= 3800) & (freqs < 8000)    # fricatives

        # One frame per hop across the *whole* block. Stepping only while a full
        # window fits stopped 1024 - 480 samples short of the end, so a 200 ms
        # batch yielded 160 ms of schedule: the mouth ran out of frames before
        # the audio ran out of sound, and each batch no longer lined up with the
        # end of the one before it. Losing 20 % of every batch is most of why
        # the mouth did not track the words.
        out = []
        for start in range(0, x.size, _VIS_HOP):
            # The level gates closures, so it is measured over exactly this
            # 20 ms and never looks ahead. The spectrum needs a longer window
            # to resolve formants and may be short-filled at the very end.
            level = _pcm_level(x[start:start + _VIS_HOP])
            seg = x[start:start + _VIS_WIN]
            if seg.size < _VIS_WIN:
                seg = np_mod.concatenate([seg, np_mod.zeros(_VIS_WIN - seg.size,
                                                    dtype=np_mod.float32)])
            if level <= 0.0:
                out.append((0.0, 0.0, 0.0))
                continue
            mag = np_mod.abs(np_mod.fft.rfft((seg - seg.mean()) * win))
            f1l, f1h = float(mag[b_f1_lo].sum()), float(mag[b_f1_hi].sum())
            f2b, f2f = float(mag[b_f2_bk].sum()), float(mag[b_f2_fr].sum())
            hiss = float(mag[b_hiss].sum())

            openness = f1h / (f1l + f1h + 1e-6)
            width = (f2f - f2b) / (f2f + f2b + 1e-6)
            # A wide-open jaw physically cannot purse, so openness damps width.
            # /a/ has a low enough F2 to read as "rounded" on the bands alone;
            # letting openness suppress the width term is what keeps an open
            # vowel from pursing.
            width *= (1.0 - openness) ** 0.8
            # Fricatives are formed with a nearly closed mouth.
            h = hiss / (f1l + f1h + f2b + f2f + hiss + 1e-6)
            openness *= 1.0 - 0.65 * min(1.0, h * 2.5)
            out.append((level,
                        float(min(1.0, max(0.0, openness))),
                        float(min(1.0, max(-1.0, width)))))
        return out
    except Exception:
        return []


def _describe_tools(declarations) -> str:
    """One line per capability, straight from the live tool declarations.

    Derived rather than written down: the action and plugin registries are
    discovered at startup, so whatever the user has installed is what the model
    is told it can do. Adding a plugin extends this by itself, and removing one
    stops the model from claiming an ability it no longer has.
    """
    lines = []
    for d in declarations or ():
        try:
            name = d.get("name") if isinstance(d, dict) else getattr(d, "name", None)
            desc = (d.get("description") if isinstance(d, dict)
                    else getattr(d, "description", "")) or ""
        except Exception:
            continue
        if not name:
            continue
        desc = " ".join(str(desc).split())
        lines.append(f"- {name}: {desc[:150]}" if desc else f"- {name}")
    return "\n".join(lines)


def _describe_limits(has_vision: bool, has_mic: bool) -> str:
    """The other half of self-knowledge: what is out of reach, and why.

    Derived from how the program is actually built, not from a list of refusals.
    A model that knows its boundaries stops improvising around them, and stating
    them as architecture rather than as rules keeps the answer honest in any
    language.
    """
    out = [
        "- Anything not listed above is outside your reach. Say so in one clause "
        "and offer the nearest thing you can actually do — never mime an action "
        "you cannot take, and never report a result you did not get.",
        "- You act on this machine only. You cannot reach the user's other "
        "devices, accounts or hardware except through the tools listed above.",
        "- You remember what is in the memory block and what has been said this "
        "session. Anything else you were told before is gone unless it was saved.",
    ]
    # What the PLATFORM forbids, before what the build lacks.
    #
    # On Wayland, and on a macOS without Accessibility, the keyboard, mouse and
    # screen are simply not available to any program — and the APIs report
    # success anyway. A model that does not know this reports clicks that never
    # happened, which is how "it does not work properly on Linux" was described
    # for a long time without anybody being able to name the failing part.
    try:
        from core import platform_support
        out.extend(platform_support.describe_for_model(platform_support.detect()))
    except Exception as _e:
        print(f"[Limits] platform capabilities unavailable: {_e}")

    if has_vision:
        out.append(
            "- Your sight is not continuous by default. Unless the user has "
            "explicitly enabled live screen sharing, you see nothing until you "
            "call a vision tool, and then only that single frame at that "
            "moment — you cannot watch, monitor or notice something changing "
            "on screen.")
    else:
        out.append("- You have no sight at all in this build.")
    if has_mic:
        out.append(
            "- You hear nothing while the microphone is muted, and you cannot "
            "unmute it yourself.")
    return "\n".join(out)


def _render_prompt(template: str, values: dict) -> str:
    """Fill {tokens} in the prompt template.

    A plain replace rather than str.format: the file is meant to be edited by
    hand, and a stray brace in someone's own wording must never take the app
    down at startup.
    """
    out = template or ""
    for key, val in values.items():
        out = out.replace("{" + key + "}", str(val))
    return out


def _get_api_key() -> str:
    with open(API_CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)["gemini_api_key"]


def _gemini_usable() -> bool:
    """A Gemini key is stored, and the user has not chosen to run without Gemini."""
    try:
        from memory.config_manager import load_api_keys
        cfg = load_api_keys()
    except Exception:
        return False
    return bool(str(cfg.get("gemini_api_key") or "").strip()) and not cfg.get("local_only")


def _load_system_prompt() -> str:
    try:
        return PROMPT_PATH.read_text(encoding="utf-8")
    except Exception:
        return (
            "You are {assistant_name}, a voice AI assistant. "
            "Be concise, direct, and always use the provided tools to complete tasks. "
            "Never simulate or guess results — always call the appropriate tool."
        )

_CTRL_RE = re.compile(r"<ctrl\d+>", re.IGNORECASE)

# Transcript chunks shorter than this may legitimately repeat ("evet, evet"),
# so only longer ones are treated as duplicates.
_REPEAT_MIN = 12


def _is_repeat_chunk(txt: str, buf: list) -> bool:
    """True if this transcript chunk has already been seen this turn.

    Guards against the API re-sending the tail of a response across the several
    turn_completes a tool-using turn produces.
    """
    if len(txt) < _REPEAT_MIN:
        return bool(buf) and txt == buf[-1]
    joined = " ".join(buf)
    return txt in joined

def _clean_transcript(text: str) -> str:    
    text = _CTRL_RE.sub("", text)
    text = re.sub(r"[\x00-\x08\x0b-\x1f]", "", text)
    return text.strip()

TOOL_DECLARATIONS = [
    # ── Inline tools ─────────────────────────────────────────────────────────
    # These stay here (rather than in an actions/*.py TOOL dict) because their
    # handling is woven into live-session state — vision capture/injection,
    # camera stream, memory writes, the monitor engine, and shutdown. All other
    # tools live in their own action file and are auto-discovered by
    # core.action_loader (see JarvisLive.__init__).
    {
        "name": "system_status",
        "description": (
            "Returns real-time system metrics: CPU usage, RAM, GPU load, CPU temperature, "
            "uptime, and process count. Use when the user asks about computer performance, "
            "temperature, memory, or resource usage."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {},
        }
    },
    {
        "name": "screen_process",
        "description": (
            "Captures the screen or webcam image and lets you analyze it. "
            "MUST be called when user asks what is on screen, what you see, "
            "look at camera, analyze my screen, etc. "
            "You have NO visual ability without this tool. "
            "After the image is captured it is sent directly to you — describe what you see and answer the user's question. "
            "When using camera: the live view stays open until user says close it or calls close_camera."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "angle": {"type": "STRING", "description": "'screen' to capture display, 'camera' for webcam. Default: 'screen'"},
                "text":  {"type": "STRING", "description": "The question or instruction about the captured image"}
            },
            "required": ["text"]
        }
    },
    {
        "name": "close_camera",
        "description": (
            "Closes the live camera view shown on screen. "
            "Call when the user says (in ANY language): close camera, stop camera, "
            "turn off camera, that's creepy, etc."
        ),
        "parameters": {"type": "OBJECT", "properties": {}, "required": []}
    },
    {
        "name": "screen_share",
        "description": (
            "Starts, stops, or checks continuous real-time desktop screen sharing in Gemini Live. "
            "ONLY call with action='start' when the user EXPLICITLY asks to share their screen "
            "live or continuously. NEVER enable screen sharing on your own. "
            "Call with action='stop' when the user asks to stop sharing their screen. "
            "For a one-time screenshot question when live sharing is off, use screen_process instead."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": "start | stop | status",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "manage_monitor",
        "description": (
            "Add, remove, or list background monitoring topics. "
            "The assistant checks these topics once a day and alerts the user when there is a new development. "
            "Use 'add' when the user says 'monitor X', 'track X', 'follow X'. "
            "Use 'remove' when the user says 'stop monitoring X'. "
            "Use 'list' when the user asks what is being monitored. "
            "Do NOT add crypto, financial, or trading topics."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type":        "STRING",
                    "description": "add | remove | list",
                },
                "topic": {
                    "type":        "STRING",
                    "description": "Topic to monitor or stop monitoring (e.g. 'space exploration', 'AI news')",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "shutdown_jarvis",
        "description": (
            "Shuts down the assistant completely. "
            "Call this when the user expresses intent to end the conversation, "
            "close the assistant, say goodbye, or stop the assistant. "
            "The user can say this in ANY language."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {},
        }
    },
    {
        "name": "save_memory",
        "description": (
            "Save an important personal fact about the user to long-term memory. "
            "Call this silently whenever the user reveals something worth remembering: "
            "name, age, city, job, preferences, hobbies, relationships, projects, or future plans. "
            "Do NOT call for: weather, reminders, searches, or one-time commands. "
            "Do NOT announce that you are saving — just call it silently. "
            "Values must be in English regardless of the conversation language."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "category": {
                    "type": "STRING",
                    "description": (
                        "identity — name, age, birthday, city, job, language, nationality | "
                        "preferences — favorite food/color/music/film/game/sport, hobbies | "
                        "projects — active projects, goals, things being built | "
                        "relationships — friends, family, partner, colleagues | "
                        "wishes — future plans, things to buy, travel dreams | "
                        "notes — habits, schedule, anything else worth remembering"
                    )
                },
                "key":   {"type": "STRING", "description": "Short snake_case key (e.g. name, favorite_food, sister_name)"},
                "value": {"type": "STRING", "description": "Concise value in English (e.g. Fatih, pizza, older sister)"},
            },
            "required": ["category", "key", "value"]
        }
    },
    {
        "name": "recall_memory",
        "description": (
            "Look up a fact you have stored about the user but which is NOT in "
            "the memory block of your system prompt. "
            "The prompt lists the keys it did not have room for under "
            "'[ALSO REMEMBERED]' — if the user asks about anything named there, "
            "call this FIRST. "
            "Also call it before saying you do not know something personal, and "
            "when the user asks what you remember about them (leave query empty "
            "for everything). "
            "This is a local file search: it is instant and costs nothing."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "query": {
                    "type": "STRING",
                    "description": (
                        "Keyword to search for — a name, a topic, a category "
                        "(e.g. 'ayse', 'coffee', 'projects'). "
                        "Leave empty to list everything stored."
                    ),
                },
            },
            "required": [],
        },
    },
    {
        "name": "undo",
        "description": (
            "Reverse the last change YOU made to this computer — a file you "
            "moved, renamed, created or wrote, or a setting you changed such as "
            "volume, brightness, dark mode or WiFi. "
            "Call this whenever the user says undo, revert, take it back, put it "
            "back, cancel that, or tells you that you did the wrong thing, in ANY "
            "language. "
            "Use action='list' when they ask what can be undone. "
            "This only covers your own actions — it is not the Ctrl+Z of whatever "
            "application is on screen (that is computer_settings with action 'undo')."
        ),
        "parameters": {
            "type": "OBJECT",
            "properties": {
                "action": {
                    "type": "STRING",
                    "description": "undo (default) — reverse the last change | list — show what can be undone",
                },
            },
            "required": [],
        },
    },
]

class _ReconnectSignal(Exception):
    """Raised inside the session TaskGroup to force a clean, voluntary reconnect
    (e.g. the user picked a new voice — the voice is fixed at connect time, so
    the session must be rebuilt).

    Carries `keep_context`: True for an ordinary rebuild, where the stored
    resumption handle is replayed and the conversation continues; False when the
    new session must genuinely start clean (see the voice-change note in
    _on_voice_change)."""

    def __init__(self, keep_context: bool = True):
        super().__init__()
        self.keep_context = keep_context


def _is_reconnect_signal(exc: BaseException) -> bool:
    """True if `exc` is a _ReconnectSignal, or a(n) (Base)ExceptionGroup that
    wraps one — TaskGroup bundles child exceptions into a group."""
    if isinstance(exc, _ReconnectSignal):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return any(_is_reconnect_signal(sub) for sub in exc.exceptions)
    return False


def _keep_context_of(exc: BaseException) -> bool:
    """Read `keep_context` off a reconnect signal, unwrapping the group the
    TaskGroup put it in. Defaults to True: an unexpected shape must not silently
    wipe the conversation."""
    if isinstance(exc, _ReconnectSignal):
        return getattr(exc, "keep_context", True)
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            if _is_reconnect_signal(sub):
                return _keep_context_of(sub)
    return True


def _contains_cancelled(exc: BaseException) -> bool:
    """True if `exc` is CancelledError or a BaseExceptionGroup containing one."""
    if isinstance(exc, asyncio.CancelledError):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return any(_contains_cancelled(sub) for sub in exc.exceptions)
    return False


class JarvisLive:
    def __init__(
        self,
        ui: JarvisUI,
        *,
        prewarmed_actions=None,
        prewarmed_prefetch=None,
        prewarmed_client_holder=None,
    ):
        self._prewarmed_prefetch = prewarmed_prefetch
        self._prewarmed_client_holder = prewarmed_client_holder
        # Platform limits are announced once per run, not once per
        # reconnect: a dropped connection is not news about Wayland.
        self._platform_notes_shown = False
        self.ui             = ui
        self._asst_name     = "Jarvis"   # updated each session from config
        self.session: Any         = None
        self.audio_in_queue       = None
        self.out_queue: asyncio.Queue[dict[str, Any]] | None = None
        self._pre_connect_audio: deque[tuple[bytes, float]] = deque(maxlen=40)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._is_speaking         = False
        self._speaking_lock       = threading.Lock()
        self._active_tool_calls   = 0
        self._connected           = False
        self._phone_active        = False   # True while phone mic is streaming; pauses PC mic
        self._pending_vision       = None    # (img_bytes, mime_type, question, angle) to inject after tool response
        self._vision_cam_active    = False   # True if camera was opened for vision → auto-close after response
        self._vision_close_pending = False   # True after vision injected; next turn_complete closes camera
        self._vision_last_time     = 0.0     # monotonic time of last screen_process call (cooldown guard)
        self._vision_busy          = False   # True while a vision capture/inject cycle is in flight
        self._interrupted          = False   # True while draining audio after user interrupt
        self._screen_sharing       = False   # Explicit opt-in live desktop screen sharing
        self._screen_share_lock    = threading.Lock()
        self._screen_share_task: asyncio.Task | None = None
        self._screen_share_stop: asyncio.Event | None = None
        self._screen_share_gen: int = 0
        self._realtime_send_lock: asyncio.Lock | None = None
        self._last_screen_frame_digest: bytes | None = None
        self._screen_share_interval: float = _SCREEN_SHARE_INTERVAL
        # Which engine is holding the conversation, and what it can do.
        # None means Gemini Live — the default and, unless somebody has gone to
        # the providers settings and chosen otherwise, always the case. Every
        # branch below that reads it treats None as "everything is available",
        # so the Live path is exactly what it was.
        self._engine_caps: dict[str, Any] | None = None
        # Set only when a local pipeline is running, so push-to-talk can tell it
        # the turn is over. Live decides that on the server; nothing does here.
        self._engine               = None
        # Deadline for "we sent a turn and the server has said nothing since".
        # None means nothing is outstanding. Armed by the send sites, cleared by
        # the first frame of ANY response, watched by _watch_stall().
        self._rx_deadline          = None
        # Transcript-driven mouth shapes for the avatar. Fed from the receive
        # loop as words arrive, drained by the playback loop against the audio.
        self._visemes              = VisemeStream()
        self._last_out_logged      = ""      # de-dupes a re-sent transcript tail
        # Push-to-talk
        self._ptt_enabled          = False
        self._ptt_held             = False
        self._ptt                  = None    # core.hotkey.PushToTalk
        self._ptt_lock             = threading.Lock()
        self._ptt_lifecycle_lock   = threading.Lock()
        # The PortAudio callback cannot take `_ptt_lock`: it runs on the audio
        # thread and must not block.  It instead reads this immutable snapshot,
        # then the voice loop verifies its generation before accepting a queued
        # frame.  Replacing the tuple is atomic while Python holds the GIL.
        self._ptt_generation        = 0
        self._ptt_valid_min_gen     = 0
        self._ptt_flushed_turn      = 0
        self._ptt_pending_frames: dict[int, list[dict[str, Any]]] = {}
        self._ptt_capture_state     = (False, False, 0)  # enabled, held, generation
        self._out_level            = 0.0     # level of the audio being played right now
        self._echo                 = EchoGuard()
        self._barge_in_buf: deque[bytes] = deque(maxlen=3)
        self._barge_in_hits        = 0
        self._barge_in_pending     = False
        # `stream.write()` returns when the buffer accepts the audio, not when the
        # speaker has finished with it, so sound is still in the room after the
        # speaking flag drops. Streaming the microphone during that gap is how an
        # assistant ends up answering itself. Measured from the device rather than
        # guessed; see _play_audio.
        self._out_latency          = 0.20    # seconds, replaced with the real value
        self._tail_until           = 0.0     # monotonic time the echo tail expires
        # Wall-clock time at which the audio written next will begin to sound.
        # The mouth is scheduled against this, never against "now": batches are
        # handed to the device far faster than they play, so "now" ran the lips
        # ahead of the words and cut every schedule short. 0 = nothing playing.
        self._play_cursor          = 0.0
        self.ui.on_push_to_talk   = self.set_push_to_talk
        self.ui.ptt_hold          = self._on_ptt
        self.ui.on_text_command   = self._on_text_command
        self.ui.on_remote_clicked = self._make_remote_key
        self.ui.on_interrupt      = self.interrupt
        self.ui.on_voice_change   = self._on_voice_change     # voice picker → rebuild session
        self.ui.on_audio_device_change = self._on_audio_device_change
        self.ui.on_screen_share_toggle = self._ui_screen_share_toggle
        self._reconnect_event: asyncio.Event | None = None
        self._reconnect_keep = True   # False → next rebuild drops the resumption handle

        # ── Session resumption ─────────────────────────────────────────
        # The server issues a resumption handle every few seconds and reissues
        # it as the conversation moves on. Before this, session_resumption was
        # switched ON in the config and the update was never read, so the handle
        # was thrown away and EVERY reconnect — a dropped packet, a voice change,
        # switching microphone — started an empty session. "Unlimited sessions"
        # leaked through exactly this hole.
        #
        # Deliberately in RAM only, never written to disk. Persisting it would
        # make a fresh launch continue yesterday's conversation, which sounds
        # appealing but breaks the session-summary flow: _save_session_summary
        # runs at shutdown and the morning briefing pops it the next day. A
        # conversation that never ends never produces a summary, and the
        # "yesterday we talked about…" line silently disappears.
        self._resume_handle: str | None = None
        self._turn_done_event: asyncio.Event | None = None
        self._dashboard     = None
        self._briefing_sent    = False          # morning briefing fires once per process
        self._sys_monitor      = SystemMonitor()  # persistent cooldown state
        self._proactive        = ProactiveEngine()
        self._last_user_speech = time.monotonic()  # updated on every user utterance
        self._session_log: list[str] = []          # conversation turns for end-of-session summary

        self._enhanced_live = True  # proactive audio; auto-disabled if the server rejects it
        self._tuned_live    = True  # turn-taking / media / thinking knobs; same fallback

        _base_dir = Path(__file__).resolve().parent
        _inline_names = {t["name"] for t in TOOL_DECLARATIONS}

        # File-backed tools: every actions/*.py with a TOOL dict, discovered the
        # same way plugins are. Reserved names = the inline tools above, so an
        # action can never shadow one.
        if prewarmed_actions is not None:
            self._action_registry = prewarmed_actions
        else:
            self._action_registry = discover_actions(
                actions_dir=_base_dir / "actions",
                reserved_names=_inline_names,
                logger=lambda msg: print(f"[Actions] {msg}"),
            )

        # Plugins must not collide with either an inline tool or a discovered action.
        _core_names = _inline_names | self._action_registry.names()
        self._plugin_registry = discover_plugins(
            plugins_dir=_base_dir / "plugins",
            core_tool_names=_core_names,
            # Console gets the full boot transcript; the activity log gets only
            # what the user has to know about. Every plugin loading correctly is
            # the expected case and does not belong in their conversation.
            logger=lambda msg: print(f"[Plugins] {msg}"),
            notify=lambda msg: self.ui.write_log(f"SYS: {msg}"),
        )
        self.ui.get_plugins = self._plugin_registry.list_for_ui
        self.ui.get_plugin_settings = self._plugin_registry.settings_schemas  # ⚙ settings tab
        self.ui.request_say = self.plugin_say   # plugins: mid-task speech channel

        # Tool access for plugins that ORCHESTRATE other tools rather than doing
        # a job themselves — screen_agent is the first, and the reason this
        # exists. A plan that can route "open the browser" to `open_app` instead
        # of hunting for a desktop icon is both faster and far more likely to
        # work, and the only thing standing in the way was that a plugin had no
        # way to reach the registries. They hang on the UI object like every
        # other capability plugins are given: request_say, get_plugins, the
        # wake-word controls.
        #
        # These run on the CALLER's thread, which for a plugin is its own worker
        # rather than the event loop, so a long tool does not stall the
        # conversation. That is the same reason main.py calls the registries
        # through run_in_executor from its own side.
        self.ui.tool_catalog = self._tool_catalog
        self.ui.run_tool     = self._run_tool_for_plugin

        # Background tasks, routines, and environment diagnostics are attached
        # off the critical startup path inside run() ("startup-services") so
        # Gemini Live connection begins immediately after the window appears.
        self._routines = None
        self._services_attached = False
        self._services_task: asyncio.Task | None = None
        self._env_diag: dict[str, Any] = {}

        # ── Wake word ────────────────────────────────────────────────────────
        # _awake gates the mic (see _listen_audio) and the background speakers.
        # It is True whenever wake word is OFF, so default behaviour is unchanged.
        self._wake_enabled     = get_wake_word_enabled()
        self._awake            = not self._wake_enabled
        self._wake_detector: WakeWordDetector | None = None
        self._wake_lock        = threading.Lock()
        self._wake_pub_lock    = threading.Lock()
        self._wake_toggle_lock = threading.Lock()
        self._wake_detector_lock = threading.Lock()
        self._wake_recovery_attempts = 0
        self._wake_recovery_active = False
        self._wake_recovery_owner_token: int | None = None
        self._wake_recovery_pending_token: int | None = None
        self._wake_start_lock  = threading.Lock()
        self._wake_workers_lock = threading.Lock()
        self._wake_seq         = 0
        self._wake_toggle_token = 0
        self._wake_init_thread: threading.Thread | None = None
        self._wake_worker_threads: set[threading.Thread] = set()
        self._wake_sleep_timeout = WAKE_SLEEP_TIMEOUT

        # Persistent runtime diagnostics loggers (never raise on log failures).
        self._rlog = runtime_log.get_logger("jarvis")
        self._audio_log = runtime_log.get_logger("audio")
        self._gemini_log = runtime_log.get_logger("gemini")
        self._audio_rate_log = runtime_log.RateLimitedLogger(self._audio_log, interval_s=5.0)
        self._out_queue_drops = 0
        self._out_queue_dropped_bytes = 0
        self._out_queue_rejected = 0
        self._out_queue_bytes = 0
        self._audio_in_queue_drops = 0
        self._shutdown_requested = False
        self._shutdown_event: asyncio.Event | None = None
        self._session_teardown_event: asyncio.Event | None = None
        self._wrap_up_done_event: asyncio.Event | None = None
        self._shutdown_pending_wrap = False
        self._run_task: asyncio.Task | None = None
        self._mic_task: asyncio.Task | None = None
        self._sleep_watch_task: asyncio.Task | None = None
        self._summary_task: asyncio.Task | None = None
        self._shutdown_owner_task: asyncio.Task | None = None
        self._wrap_up_budget: float = 12.0
        self._bg_tasks: set[asyncio.Task] = set()
        self._mic_supervisor: MicrophoneSupervisor = self._build_mic_supervisor()
        audio_devices.set_input_active_probe_check(self._mic_supervisor.is_capture_busy)
        self._probe_check_registered = True
        wake_mode = "enabled" if self._wake_enabled else "disabled"
        self._rlog.info(
            f"JarvisLive init (python={sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}, "
            f"wake_mode={wake_mode})"
        )

        # Restore the saved push-to-talk preference. Doing it here rather than
        # in __init__ means the hotkey thread only exists once there is a
        # session to talk to.
        if get_push_to_talk_enabled():
            try:
                scope = self.set_push_to_talk(True)
                set_ptt_sc = getattr(self.ui, "set_ptt_shortcut", None)
                if callable(set_ptt_sc):
                    set_ptt_sc(scope != "global")
            except Exception as e:
                print(f"[openagent] ⚠ Push-to-talk unavailable: {e}")
        # UI control surface for the Wake Word settings section.
        self.ui.wake_is_ready    = wake_is_ready          # () -> bool
        self.ui.wake_get_state   = self._wake_state       # () -> dict
        self.ui.on_wake_toggle   = self._ui_wake_toggle   # (enable: bool) -> str
        self.ui.on_wake_manual   = self._ui_wake_manual   # () -> toggle awake/asleep
        self.ui.on_wake_install  = self._ui_wake_install  # () -> (ok, msg)
        self._refresh_wake_ui_buttons()

    # ── Wake word: state machine ─────────────────────────────────────────────

    def _lock_ctx(self, attr: str):
        lock = getattr(self, attr, None)
        return lock if lock is not None else nullcontext()

    def _wake_snapshot(self) -> tuple[bool, bool, int]:
        with JarvisLive._lock_ctx(self, "_wake_lock"):
            return (
                bool(getattr(self, "_wake_enabled", False)),
                bool(getattr(self, "_awake", True)),
                int(getattr(self, "_wake_seq", 0)),
            )

    def _is_asleep(self) -> bool:
        enabled, awake, _ = JarvisLive._wake_snapshot(self)
        return enabled and not awake

    def _note_user_speech(self) -> None:
        with self._lock_ctx("_wake_lock"):
            self._last_user_speech = time.monotonic()

    def _refresh_wake_ui_buttons(self) -> None:
        fn = getattr(self.ui, "refresh_wake_buttons", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def _broadcast_dashboard_status(self) -> None:
        dash = getattr(self, "_dashboard", None)
        loop = getattr(self, "_loop", None)
        if dash is None or loop is None or loop.is_closed():
            return
        state = (
            "active"
            if (getattr(self, "session", None) is not None and not self._is_asleep())
            else "sleeping"
        )
        payload = {"type": "status", "state": state}

        def _schedule() -> None:
            try:
                asyncio.create_task(dash.broadcast(payload))
            except Exception:
                pass

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            _schedule()
        else:
            try:
                loop.call_soon_threadsafe(_schedule)
            except RuntimeError:
                pass

    def _wake_state(self) -> dict:
        # A loaded, running detector is definitively ready; otherwise fall back
        # to the cheap on-disk model-file check (no Model construction).
        enabled, awake, _ = self._wake_snapshot()
        with self._lock_ctx("_wake_detector_lock"):
            det = getattr(self, "_wake_detector", None)
            det_ready = bool(det is not None and det.ready)
        ready = det_ready or wake_is_ready()
        return {"enabled": enabled, "awake": awake, "ready": ready}

    def _get_wake_start_lock(self) -> threading.Lock:
        lock = getattr(self, "_wake_start_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._wake_start_lock = lock
        return lock

    def _get_wake_workers_lock(self) -> threading.Lock:
        lock = getattr(self, "_wake_workers_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._wake_workers_lock = lock
        return lock

    def _track_wake_worker(self, thread: threading.Thread) -> None:
        with self._get_wake_workers_lock():
            workers = getattr(self, "_wake_worker_threads", None)
            if workers is None:
                workers = set()
                self._wake_worker_threads = workers
            workers.add(thread)

    def _untrack_wake_worker(self, thread: threading.Thread) -> None:
        with self._get_wake_workers_lock():
            workers = getattr(self, "_wake_worker_threads", None)
            if workers is not None:
                workers.discard(thread)
            if getattr(self, "_wake_init_thread", None) is thread:
                self._wake_init_thread = None

    def _stop_wake_detector_if_disabled_or_shutdown(
        self, expected_token: int | None = None
    ) -> None:
        start_lock = self._get_wake_start_lock()
        with start_lock:
            with self._lock_ctx("_wake_lock"):
                if not getattr(self, "_shutdown_requested", False):
                    if self._wake_enabled:
                        return
                    if (
                        expected_token is not None
                        and getattr(self, "_wake_toggle_token", 0) != expected_token
                    ):
                        return
            with self._lock_ctx("_wake_detector_lock"):
                det = getattr(self, "_wake_detector", None)
            if det is not None:
                try:
                    det.stop()
                except Exception as e:
                    self._rlog.exception_safe(
                        "Wake detector stop failed", e, level=logging.WARNING
                    )

    def _ensure_wake_detector(self) -> bool:
        """Load the detector once (model loads on first start). Idempotent."""
        if getattr(self, "_shutdown_requested", False):
            return False
        start_lock = self._get_wake_start_lock()
        with start_lock:
            if getattr(self, "_shutdown_requested", False):
                return False
            with self._wake_detector_lock:
                if getattr(self, "_shutdown_requested", False):
                    return False
                if self._wake_detector is None:
                    self._wake_detector = WakeWordDetector(
                        on_detect=self._on_wake_detected,
                        logger=lambda m: print(f"[Wake] {m}"),
                        notify=lambda m: self.ui.write_log(f"SYS: {m}"),
                        on_error=self._on_wake_detector_failed,
                        on_healthy=self._on_wake_detector_healthy,
                    )
                det = self._wake_detector
                if det.ready:
                    return True
            ok = det.start()
            self._rlog.info(f"_ensure_wake_detector start -> {ok}")
            if ok and getattr(self, "_shutdown_requested", False):
                try:
                    det.stop()
                except Exception as e:
                    self._rlog.exception_safe(
                        "Post-shutdown wake detector stop failed",
                        e,
                        level=logging.WARNING,
                    )
                return False
            return ok

    def _on_wake_detected(self) -> None:
        """Called from the detector thread when 'Hey Jarvis' is heard."""
        with self._lock_ctx("_wake_lock"):
            was_awake = bool(self._awake)
        self._rlog.info(
            f"Wake-word activation callback (was_awake={was_awake}, "
            f"thread={threading.current_thread().name})"
        )
        woke = self.wake(reason="wake word", require_enabled=True)
        if woke:
            self._speak_wake_greeting()

    def _speak_wake_greeting(self) -> None:
        """Prompt the active voice session to reply when woken by the wake word."""
        loop = getattr(self, "_loop", None)
        if loop is None or loop.is_closed():
            self._pending_wake_greeting = True
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._speak_wake_greeting_on_loop()
            return
        try:
            loop.call_soon_threadsafe(self._speak_wake_greeting_on_loop)
        except RuntimeError:
            self._pending_wake_greeting = True

    def _speak_wake_greeting_on_loop(self) -> None:
        """Check connection state and send or defer the wake greeting on the voice loop."""
        session = getattr(self, "session", None)
        loop = getattr(self, "_loop", None)
        if session is None or not getattr(self, "_connected", False) or loop is None or loop.is_closed():
            self._pending_wake_greeting = True
            return
        self._pending_wake_greeting = False
        send_fn = getattr(session, "send_client_content", None)
        if send_fn is None:
            return
        try:
            task = loop.create_task(
                send_fn(
                    turns={
                        "role": "user",
                        "parts": [
                            {
                                "text": (
                                    "The user just said the wake word 'Hey Jarvis'. "
                                    "Reply briefly with: 'Hi sir, what can I help you with?'"
                                )
                            }
                        ],
                    },
                    turn_complete=True,
                ),
                name="wake-greeting",
            )

            def _on_done(done_task):
                try:
                    exc = done_task.exception()
                except Exception:
                    return
                if exc is not None:
                    self._rlog.exception_safe(
                        "Wake-word greeting send failed",
                        exc,
                        level=logging.WARNING,
                    )

            task.add_done_callback(_on_done)
        except Exception as e:
            self._rlog.exception_safe(
                "Failed to schedule wake-word greeting",
                e,
                level=logging.WARNING,
            )

    def _on_wake_detector_healthy(self) -> None:
        """Reset wake-recovery retry budget once a detector completes inference."""
        with self._lock_ctx("_wake_lock"):
            self._wake_recovery_attempts = 0

    def _on_wake_detector_failed(self) -> None:
        """Recover at runtime when the wake-word detector hits its error limit."""
        with self._lock_ctx("_wake_lock"):
            if getattr(self, "_shutdown_requested", False) or not getattr(
                self, "_wake_enabled", False
            ):
                return
            token = getattr(self, "_wake_toggle_token", 0)
            if getattr(self, "_wake_recovery_active", False):
                self._wake_recovery_pending_token = token
                return
            self._wake_recovery_active = True
            self._wake_recovery_owner_token = token
            self._wake_recovery_pending_token = None

        def _spawn_recovery(owner_token: int) -> None:
            def _recover() -> None:
                backoffs = (1.0, 2.0, 4.0)
                handoff_token: int | None = None
                try:
                    while True:
                        with self._lock_ctx("_wake_lock"):
                            if (
                                getattr(self, "_shutdown_requested", False)
                                or not self._wake_enabled
                                or getattr(self, "_wake_toggle_token", 0) != owner_token
                            ):
                                return
                            attempt = int(getattr(self, "_wake_recovery_attempts", 0))
                            if attempt >= len(backoffs):
                                break
                            delay = backoffs[attempt]
                            self._wake_recovery_attempts = attempt + 1
                        deadline = time.monotonic() + delay
                        while time.monotonic() < deadline:
                            if getattr(self, "_shutdown_requested", False):
                                return
                            with self._lock_ctx("_wake_lock"):
                                if (
                                    not self._wake_enabled
                                    or getattr(self, "_wake_toggle_token", 0) != owner_token
                                ):
                                    return
                            time.sleep(0.1)
                        with self._lock_ctx("_wake_lock"):
                            if (
                                getattr(self, "_shutdown_requested", False)
                                or not self._wake_enabled
                                or getattr(self, "_wake_toggle_token", 0) != owner_token
                            ):
                                return
                        if self._ensure_wake_detector():
                            self._rlog.info("Wake-word detector recovered after restart")
                            return
                    with self._lock_ctx("_wake_lock"):
                        should_wake = (
                            not getattr(self, "_shutdown_requested", False)
                            and self._wake_enabled
                            and getattr(self, "_wake_toggle_token", 0) == owner_token
                            and not self._awake
                        )
                    if should_wake:
                        self._rlog.warning(
                            "Wake-word recovery exhausted retries; exiting sleep mode"
                        )
                        self.wake(
                            reason="wake word recovery",
                            token=owner_token,
                            require_enabled=True,
                        )
                finally:
                    with self._lock_ctx("_wake_lock"):
                        pending = getattr(self, "_wake_recovery_pending_token", None)
                        current_token = getattr(self, "_wake_toggle_token", 0)
                        if (
                            pending is not None
                            and pending == current_token
                            and self._wake_enabled
                            and not getattr(self, "_shutdown_requested", False)
                        ):
                            self._wake_recovery_pending_token = None
                            self._wake_recovery_owner_token = pending
                            handoff_token = pending
                        else:
                            if pending != current_token:
                                self._wake_recovery_pending_token = None
                            self._wake_recovery_active = False
                            self._wake_recovery_owner_token = None
                    if handoff_token is not None:
                        _spawn_recovery(handoff_token)

            threading.Thread(target=_recover, daemon=True, name="wake-recovery").start()

        _spawn_recovery(token)

    def _is_wake_seq_current(self, seq: int, expected_awake: bool) -> bool:
        with self._lock_ctx("_wake_lock"):
            return self._wake_seq == seq and self._awake == expected_awake

    def _emit_ui_state_respecting_mute(self, state: str) -> None:
        if getattr(self.ui, "muted", False) and not hasattr(self.ui, "_win"):
            return
        self.ui.set_state(state)

    def _publish_wake_ui(
        self,
        seq: int,
        expected_awake: bool,
        state: str | None,
        log_msg: str | None = None,
    ) -> bool:
        """Publish wake/sleep UI updates only if ``seq`` was not superseded."""
        if getattr(self, "_shutdown_requested", False):
            return False
        with self._lock_ctx("_wake_pub_lock"):
            if getattr(self, "_shutdown_requested", False):
                return False
            if not self._is_wake_seq_current(seq, expected_awake):
                return False
            if state is not None:
                self._emit_ui_state_respecting_mute(state)
            if log_msg is not None:
                self.ui.write_log(log_msg)
            return True

    def _sync_ui_state(
        self,
        *,
        expected_seq: int | None = None,
        expected_awake: bool | None = None,
        log_msg: str | None = None,
        force_state: str | None = None,
        on_published: Any = None,
    ) -> bool:
        """Compute and publish authoritative HUD state under strict lock ordering."""
        if getattr(self, "_shutdown_requested", False):
            return False
        with self._lock_ctx("_wake_pub_lock"):
            if getattr(self, "_shutdown_requested", False):
                return False
            with self._lock_ctx("_wake_lock"):
                enabled = bool(getattr(self, "_wake_enabled", False))
                awake = bool(getattr(self, "_awake", True))
                seq = int(getattr(self, "_wake_seq", 0))
                if expected_seq is not None and seq != expected_seq:
                    return False
                if expected_awake is not None and awake != expected_awake:
                    return False
                asleep = enabled and not awake
                with self._lock_ctx("_speaking_lock"):
                    speaking = bool(getattr(self, "_is_speaking", False))
                    active_tools = int(getattr(self, "_active_tool_calls", 0))
            if asleep:
                state = "SLEEPING"
            elif force_state is not None:
                state = force_state
            elif speaking:
                state = "SPEAKING"
            elif active_tools > 0:
                state = "THINKING"
            else:
                state = "LISTENING"
            self._emit_ui_state_respecting_mute(state)
            if log_msg is not None:
                self.ui.write_log(log_msg)
            if callable(on_published):
                on_published()
            return True

    def _on_sleep_loop_cleanup(self, seq: int) -> None:
        """Drain queued playback audio and reset local pipeline mic buffer on sleep."""
        def _do_cleanup() -> None:
            if not self._is_wake_seq_current(seq, False):
                return
            q = getattr(self, "audio_in_queue", None)
            if q is not None:
                while True:
                    try:
                        q.get_nowait()
                    except Exception:
                        break
            self._drain_out_queue(detach=False)
            self._drain_dashboard_phone_audio()
            prebuf = getattr(self, "_pre_connect_audio", None)
            if prebuf is not None:
                prebuf.clear()
            eng = getattr(self, "_engine", None)
            reset_buf = getattr(eng, "reset_input_buffer", None) if eng is not None else None
            if callable(reset_buf):
                try:
                    reset_buf()
                except Exception:
                    pass

        loop = getattr(self, "_loop", None)
        if loop is not None and not loop.is_closed():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                _do_cleanup()
            else:
                try:
                    loop.call_soon_threadsafe(_do_cleanup)
                except RuntimeError:
                    _do_cleanup()
        else:
            _do_cleanup()

    def wake(
        self,
        reason: str = "wake word",
        token: int | None = None,
        *,
        require_enabled: bool = False,
    ) -> bool:
        with self._lock_ctx("_wake_lock"):
            if require_enabled and not self._wake_enabled:
                self._rlog.debug(f"wake() ignored — wake word disabled (reason={reason})")
                return False
            if token is not None and getattr(self, "_wake_toggle_token", 0) != token:
                return False
            if self._awake:
                self._rlog.debug(f"wake() ignored — already awake (reason={reason})")
                return False
            self._awake = True
            self._wake_seq += 1
            seq = self._wake_seq
            self._last_user_speech = time.monotonic()   # start the auto-sleep clock now
        self._rlog.info(f"State transition: SLEEPING -> AWAKE (reason={reason})")
        self._sync_ui_state(
            expected_seq=seq,
            expected_awake=True,
            log_msg=f"SYS: Awake — {reason}.",
        )
        self._refresh_wake_ui_buttons()
        self._broadcast_dashboard_status()
        return True

    def sleep(
        self,
        reason: str = "timeout",
        token: int | None = None,
        *,
        require_idle_s: float | None = None,
    ) -> bool:
        with self._lock_ctx("_wake_lock"):
            if not self._wake_enabled:
                self._rlog.debug(f"sleep() ignored — wake word disabled (reason={reason})")
                return False
            if token is not None and getattr(self, "_wake_toggle_token", 0) != token:
                return False
            if require_idle_s is not None:
                if getattr(self, "_ptt_held", False):
                    return False
                if _ag_voice.is_active():
                    return False
                if getattr(self, "session", None) is None:
                    return False
                with self._lock_ctx("_speaking_lock"):
                    if getattr(self, "_is_speaking", False):
                        return False
                    if getattr(self, "_active_tool_calls", 0) > 0:
                        return False
                if (time.monotonic() - getattr(self, "_last_user_speech", 0.0)) <= require_idle_s:
                    return False
            if not self._awake:
                self._rlog.debug(f"sleep() ignored — already asleep (reason={reason})")
                return False
            self._awake = False
            self._wake_seq += 1
            seq = self._wake_seq
        # Any microphone callback captured before sleep must not be delivered
        # after the microphone path has been drained below.
        with self._lock_ctx("_ptt_lock"):
            self._advance_ptt_generation_locked()
        if self._is_wake_seq_current(seq, False):
            from plugins import antigravity as _ag_plugin
            _ag_plugin.stop_voice_prompt_for_lifecycle()
            _ag_voice.clear_pending_submit()
            _ag_voice.clear_pending_project_create()
            _file_confirm.clear_pending()
            self.stop_screen_sharing(reason="assistant asleep")
        with self._lock_ctx("_wake_detector_lock"):
            detector = getattr(self, "_wake_detector", None)
        if detector is not None and self._is_wake_seq_current(seq, False):
            detector.reset()        # nothing heard before sleeping may wake it again
        self._rlog.info(f"State transition: AWAKE -> SLEEPING (reason={reason})")
        self._on_sleep_loop_cleanup(seq)
        if self._is_wake_seq_current(seq, False):
            self.set_speaking(False, sync_ui=False)
        self._sync_ui_state(
            expected_seq=seq,
            expected_awake=False,
            log_msg=f"SYS: Sleeping — {reason}. Say 'Hey Jarvis' to wake me.",
        )
        self._refresh_wake_ui_buttons()
        self._broadcast_dashboard_status()
        return True

    async def _run_sleep_watch(self) -> None:
        """Auto-sleep after the configured silence window (wake-word mode only)."""
        shutdown_ev = getattr(self, "_shutdown_event", None)
        while True:
            if shutdown_ev is not None and shutdown_ev.is_set():
                return
            await asyncio.sleep(5)
            if shutdown_ev is not None and shutdown_ev.is_set():
                return
            try:
                if getattr(self, "session", None) is None:
                    continue
                if getattr(self, "_ptt_held", False):
                    continue
                with self._lock_ctx("_wake_lock"):
                    if not self._wake_enabled or not self._awake:
                        continue
                    last_speech = self._last_user_speech
                with self._lock_ctx("_wake_detector_lock"):
                    det = getattr(self, "_wake_detector", None)
                    det_ready = bool(det is not None and det.ready)
                if not det_ready:
                    continue
                with self._lock_ctx("_speaking_lock"):
                    if self._is_speaking or getattr(self, "_active_tool_calls", 0) > 0:
                        continue
                if (time.monotonic() - last_speech) > self._wake_sleep_timeout:
                    self.sleep(
                        reason="no speech for 2 minutes",
                        require_idle_s=self._wake_sleep_timeout,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._rlog.exception_safe("Sleep watch error", e, level=logging.WARNING)

    # ── Wake word: UI callbacks (called from the Qt thread) ──────────────────

    def _enable_wake_from_ui_worker(self, token: int) -> None:
        """Start wake-word detector off the Qt thread and sleep if still enabled."""
        current = threading.current_thread()
        try:
            ok = self._ensure_wake_detector()
            if getattr(self, "_shutdown_requested", False):
                if ok:
                    self._stop_wake_detector_if_disabled_or_shutdown(expected_token=None)
                return
            with self._lock_ctx("_wake_lock"):
                still_current = (
                    self._wake_enabled
                    and getattr(self, "_wake_toggle_token", 0) == token
                )
            if not still_current:
                if ok:
                    self._stop_wake_detector_if_disabled_or_shutdown(expected_token=None)
                self._refresh_wake_ui_buttons()
                return
            if not ok:
                self.ui.write_log(
                    "SYS: Wake word is on, but the detector could not start — listening normally."
                )
                self._refresh_wake_ui_buttons()
                return
            self.sleep(reason="wake word enabled", token=token)
        finally:
            self._untrack_wake_worker(current)

    def _disable_wake_from_ui_worker(self, token: int) -> None:
        """Stop wake-word detector off the Qt thread when wake word is disabled."""
        current = threading.current_thread()
        try:
            self._stop_wake_detector_if_disabled_or_shutdown(expected_token=token)
        finally:
            self._untrack_wake_worker(current)

    def _ui_wake_toggle(self, enable: bool) -> str:
        """Enable/disable wake word from the settings UI. Returns a status token:
        'enabled' | 'disabled' | 'need_download'."""
        with self._lock_ctx("_wake_toggle_lock"):
            if getattr(self, "_shutdown_requested", False):
                return "disabled"
            if enable:
                if not wake_is_ready():
                    return "need_download"
                with self._lock_ctx("_wake_lock"):
                    self._wake_enabled = True
                    self._wake_toggle_token = getattr(self, "_wake_toggle_token", 0) + 1
                    token = self._wake_toggle_token
                try:
                    save_wake_word_enabled(True)
                except (OSError, PermissionError) as e:
                    self._rlog.exception_safe(
                        "Failed to save wake-word setting", e, level=logging.WARNING
                    )
                    self.ui.write_log(
                        "SYS: Could not save wake-word setting (config is read-only)."
                    )
                with self._lock_ctx("_wake_detector_lock"):
                    det = self._wake_detector
                    already_ready = bool(det is not None and det.ready)
                if already_ready:
                    self.sleep(reason="wake word enabled", token=token)
                    self._refresh_wake_ui_buttons()
                    return "enabled"
                # Never block the Qt thread while ONNX / openwakeword initializes.
                t = threading.Thread(
                    target=self._enable_wake_from_ui_worker,
                    args=(token,),
                    name="jarvis-wake-init",
                    daemon=True,
                )
                self._track_wake_worker(t)
                with self._get_wake_workers_lock():
                    self._wake_init_thread = t
                try:
                    t.start()
                except Exception:
                    self._untrack_wake_worker(t)
                    raise
                self._refresh_wake_ui_buttons()
                return "enabled"
            else:
                with self._lock_ctx("_wake_lock"):
                    self._wake_enabled = False
                    self._wake_toggle_token = getattr(self, "_wake_toggle_token", 0) + 1
                    token = self._wake_toggle_token
                try:
                    save_wake_word_enabled(False)
                except (OSError, PermissionError) as e:
                    self._rlog.exception_safe(
                        "Failed to save wake-word setting", e, level=logging.WARNING
                    )
                    self.ui.write_log(
                        "SYS: Could not save wake-word setting (config is read-only)."
                    )
                self.wake(reason="wake word disabled")
                self._refresh_wake_ui_buttons()
                with self._lock_ctx("_wake_detector_lock"):
                    has_det = getattr(self, "_wake_detector", None) is not None
                if has_det:
                    t_stop = threading.Thread(
                        target=self._disable_wake_from_ui_worker,
                        args=(token,),
                        name="jarvis-wake-stop",
                        daemon=True,
                    )
                    self._track_wake_worker(t_stop)
                    try:
                        t_stop.start()
                    except Exception:
                        self._untrack_wake_worker(t_stop)
                        raise
                return "disabled"

    def _ui_wake_manual(self) -> None:
        """Manual sleep/wake button in the UI."""
        with self._lock_ctx("_wake_lock"):
            enabled = bool(self._wake_enabled)
            awake = bool(self._awake)
        if not enabled:
            return
        if awake:
            with self._lock_ctx("_wake_detector_lock"):
                det = getattr(self, "_wake_detector", None)
                det_ready = bool(det is not None and det.ready)
            if not det_ready:
                self.ui.write_log(
                    "SYS: Wake word detector is not ready yet — staying awake."
                )
                return
            self.sleep(reason="you tapped sleep")
        else:
            self.wake(reason="you tapped wake", require_enabled=True)

    def _ui_wake_install(self) -> tuple[bool, str]:
        """Download openwakeword + the model (runs in a UI worker thread)."""
        # Triggered by the user pressing the button, so its progress is exactly
        # what they are waiting to see.
        return wake_install(logger=lambda m: print(f"[Wake] {m}"),
                            notify=lambda m: self.ui.write_log(f"SYS: {m}"))

    def _tool_catalog(self) -> list[dict]:
        """Every tool a plugin could route work to: name, description, schema.

        Built from the same two registries the model's own tool list comes
        from, so a planner reading this sees exactly what the assistant can
        actually do — no second list to keep in step, and a plugin dropped in
        tomorrow appears here on the next launch without anybody editing this
        method.

        The budget metadata is left on. It is stripped before anything reaches
        a vendor API, but a planner choosing between tools benefits from the
        short `brief` when a description runs long.
        """
        try:
            return (self._action_registry.get_tool_declarations()
                    + self._plugin_registry.get_tool_declarations())
        except Exception as e:
            print(f"[ToolCatalog] {e}")
            return []

    def _run_tool_for_plugin(self, name: str, parameters: dict) -> str:
        """Run one of the assistant's tools on behalf of an orchestrating plugin.

        WHY THIS IS NOT `_execute_tool`
            That one belongs to the conversation: it feeds results back into the
            Live session, honours per-tool scheduling, and runs inside the
            receive loop. A plugin calling it would be injecting turns into the
            conversation from a worker thread on behalf of a step the user never
            asked about individually.

            This is the plain version: run the tool, hand back what it said, let
            the caller decide what any of it means. The plugin is already
            narrating its own progress.
        """
        # Failures are written in core/outcome's vocabulary, because that is what
        # the caller reads. A plain "Tool 'x' failed" sentence was counted as a
        # tool that RAN by the screen agent, which only recognises status lines.
        from core import outcome
        parameters = parameters or {}
        try:
            if self._action_registry.has(name):
                return self._action_registry.run(name, parameters,
                                                 {"player": self.ui})
            if self._plugin_registry.has(name):
                return self._plugin_registry.run(name, parameters,
                                                 player=self.ui,
                                                 session_memory=None)
        except Exception as e:
            return outcome.failed(name, f"the tool raised an error: {e}")
        return outcome.failed(name, "no tool with this name is available")

    # ── Leaving ─────────────────────────────────────────────────────────────────
    # Closing the window used to end the process on the spot: the thread holding
    # the conversation is a daemon and died with the window, so the session
    # summary — the "last time we talked about…" line the next briefing opens
    # with — was only written when the user said "shut down" out loud. Both ways
    # out now go through here, and every step on the way is bounded.

    def _keep_task(self, task: asyncio.Task) -> asyncio.Task:
        """Hold a reference to a fire-and-forget task: the event loop keeps only
        a weak one, and a task collected mid-run simply never finishes."""
        tasks = self.__dict__.setdefault("_bg_tasks", set())
        tasks.add(task)

        def _on_done(done_task: asyncio.Task) -> None:
            tasks.discard(done_task)
            if done_task.cancelled():
                return
            try:
                exc = done_task.exception()
            except Exception as err:
                self._rlog.exception_safe("Background task status check failed", err)
                return
            if exc is not None:
                self._rlog.exception_safe(
                    f"Background task '{done_task.get_name()}' failed", exc
                )

        task.add_done_callback(_on_done)
        return task

    def _track_summary_task(self, task: asyncio.Task) -> asyncio.Task:
        """Keep a reference to ``_summary_task`` without adding it to ``_bg_tasks``."""
        self._summary_task = task

        def _on_done(done_task: asyncio.Task) -> None:
            if getattr(self, "_summary_task", None) is done_task:
                self._summary_task = None
            if done_task.cancelled():
                return
            try:
                exc = done_task.exception()
            except Exception as err:
                self._rlog.exception_safe("Summary task status check failed", err)
                return
            if exc is not None:
                self._rlog.exception_safe("Session summary task failed", exc)

        task.add_done_callback(_on_done)
        return task

    async def _wrap_up(self) -> None:
        budget = getattr(self, "_wrap_up_budget", 12.0)
        deadline = time.monotonic() + max(0.5, float(budget))
        summary_task = getattr(self, "_summary_task", None)
        if summary_task is not None and not summary_task.done():
            rem = max(0.1, deadline - time.monotonic())
            try:
                await asyncio.wait_for(summary_task, timeout=rem)
            except Exception as e:
                print(f"[JARVIS] session summary not saved on exit: {e!r}")
        rem = deadline - time.monotonic()
        if rem <= 0.05:
            return
        try:
            await asyncio.wait_for(self._save_session_summary(), timeout=rem)
        except Exception as e:
            print(f"[JARVIS] session summary not saved on exit: {e!r}")

    def _drain_audio_in_queue(self) -> None:
        q = getattr(self, "audio_in_queue", None)
        self.audio_in_queue = None
        if q is not None:
            while True:
                try:
                    q.get_nowait()
                except Exception:
                    break
        self._play_cursor = 0.0
        vis = getattr(self, "_visemes", None)
        if vis is not None:
            try:
                vis.reset()
            except Exception:
                pass

    def _drain_out_queue(self, *, detach: bool = True) -> None:
        q = getattr(self, "out_queue", None)
        if detach:
            self.out_queue = None
        pending = getattr(self, "_ptt_pending_frames", None)
        if isinstance(pending, dict):
            pending.clear()
        if q is not None:
            while True:
                try:
                    item = q.get_nowait()
                    self._out_queue_bytes = max(
                        0,
                        getattr(self, "_out_queue_bytes", 0)
                        - JarvisLive._audio_payload_bytes(item),
                    )
                except Exception:
                    break

    def _drain_dashboard_phone_audio(self) -> None:
        dash = getattr(self, "_dashboard", None)
        if dash is None:
            return
        drain_fn = getattr(dash, "drain_phone_audio", None)
        if callable(drain_fn):
            try:
                drain_fn()
            except Exception:
                pass

    def _stop_wake_and_ptt(self) -> None:
        """Stop the wake-word detector thread and push-to-talk watcher cleanly."""
        self._shutdown_requested = True
        with self._get_wake_workers_lock():
            workers = list(getattr(self, "_wake_worker_threads", ()) or ())
            init_t = getattr(self, "_wake_init_thread", None)
            if init_t is not None and init_t not in workers:
                workers.append(init_t)
        current = threading.current_thread()
        deadline = time.monotonic() + 2.5
        for worker in workers:
            if worker is current or not worker.is_alive():
                continue
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            try:
                worker.join(timeout=rem)
            except Exception:
                pass

        start_lock = getattr(self, "_wake_start_lock", None)
        acquired = False
        if start_lock is not None:
            try:
                acquired = bool(start_lock.acquire(timeout=2.0))
            except TypeError:
                acquired = bool(start_lock.acquire())
        try:
            with self._lock_ctx("_wake_detector_lock"):
                det = getattr(self, "_wake_detector", None)
            if det is not None:
                try:
                    det.stop()
                except Exception as e:
                    self._rlog.exception_safe(
                        "Wake detector stop failed", e, level=logging.WARNING
                    )
        finally:
            if acquired and start_lock is not None:
                start_lock.release()

        with self._lock_ctx("_ptt_lifecycle_lock"):
            with self._lock_ctx("_ptt_lock"):
                ptt = getattr(self, "_ptt", None)
                self._ptt_enabled = False
                self._ptt_held = False
                self._advance_ptt_generation_locked()
            if ptt is not None:
                try:
                    try:
                        ptt.stop(notify=False)
                    except TypeError:
                        ptt.stop()
                except Exception as e:
                    self._rlog.exception_safe(
                        "Push-to-talk stop failed", e, level=logging.WARNING
                    )

    async def _cleanup_runtime_tasks(self, skip_task: asyncio.Task | None = None) -> None:
        """Stop independent mic supervision, background tasks, and wake/PTT workers."""
        current = asyncio.current_task()
        sup = getattr(self, "_mic_supervisor", None)
        mic_task = getattr(self, "_mic_task", None)
        sleep_task = getattr(self, "_sleep_watch_task", None)
        summary_task = getattr(self, "_summary_task", None)
        shutdown_owner = getattr(self, "_shutdown_owner_task", None)
        shutdown_task = getattr(self, "_shutdown_task", None)
        bg_tasks = list(getattr(self, "_bg_tasks", ()) or ())
        mic_stopped = True
        try:
            if sup is not None:
                if getattr(sup, "_run_active", False):
                    mic_stopped = await sup.stop(timeout=2.0)
                else:
                    sup.request_stop()

            if mic_task is not None and mic_task is not skip_task and mic_task is not current:
                if mic_stopped:
                    if not mic_task.done():
                        mic_task.cancel()
                    await asyncio.gather(mic_task, return_exceptions=True)
                else:
                    # Native driver work still owns the stream. Do not cancel
                    # and gather the supervisor: its cancellation is deferred
                    # until that driver returns and would make voice shutdown
                    # unbounded. Preserve the task/worker ownership and proceed.
                    audio_devices.mark_unreleased_stream()
                    self._rlog.warning(
                        "Microphone shutdown deadline exceeded; preserving in-flight "
                        "driver ownership and continuing application shutdown"
                    )


            if sleep_task is not None and sleep_task is not skip_task and sleep_task is not current:
                if not sleep_task.done():
                    sleep_task.cancel()
                await asyncio.gather(sleep_task, return_exceptions=True)

            cancel_bg = [
                t
                for t in bg_tasks
                if t is not skip_task
                and t is not current
                and t is not summary_task
                and t is not shutdown_owner
                and t is not shutdown_task
                and not t.done()
            ]
            for t in cancel_bg:
                t.cancel()
            if cancel_bg:
                await asyncio.gather(*cancel_bg, return_exceptions=True)
        finally:
            if mic_task is None or mic_task.done():
                self._mic_task = None
            self._sleep_watch_task = None
            self._drain_audio_in_queue()
            self._drain_out_queue(detach=True)
            self._drain_dashboard_phone_audio()
            if sup is not None and not getattr(sup, "_run_active", False):
                sup.emergency_close()
            if getattr(self, "_probe_check_registered", False) and (
                sup is None or not sup.is_capture_busy()
            ):
                audio_devices.set_input_active_probe_check(None)
                self._probe_check_registered = False
            self._stop_wake_and_ptt()

    async def _shutdown_async(self, timeout: float = 15.0) -> None:
        """Orderly async shutdown triggered from finish()."""
        budget = max(1.0, float(timeout) - 3.0)
        shutdown_deadline = time.monotonic() + budget
        self._wrap_up_budget = budget
        wrap_done = getattr(self, "_wrap_up_done_event", None)
        owner = getattr(self, "_shutdown_owner_task", None)
        if owner is not None and owner is not asyncio.current_task() and not owner.done():
            self._shutdown_pending_wrap = False
            if wrap_done is not None:
                wrap_done.set()
            sup = getattr(self, "_mic_supervisor", None)
            if sup is not None:
                sup.request_stop()
            ev = getattr(self, "_shutdown_event", None)
            if ev is not None:
                ev.set()
            try:
                await asyncio.wait_for(asyncio.shield(owner), timeout=budget)
            except Exception as e:
                print(f"[JARVIS] voice shutdown wait cut short: {e!r}")
            return
        try:
            await self._wrap_up()
        finally:
            self._shutdown_pending_wrap = False
            if wrap_done is not None:
                wrap_done.set()
        ev = getattr(self, "_shutdown_event", None)
        if ev is not None:
            ev.set()
        sup = getattr(self, "_mic_supervisor", None)
        if sup is not None:
            sup.request_stop()
        run_task = getattr(self, "_run_task", None)
        if run_task is not None and not run_task.done():
            run_task.cancel()
            await asyncio.gather(run_task, return_exceptions=True)
        await self._cleanup_runtime_tasks(skip_task=asyncio.current_task())
        late_task = getattr(self, "_summary_task", None)
        if (
            (late_task is not None and not late_task.done())
            or len(getattr(self, "_session_log", ())) >= 3
        ):
            rem_s = shutdown_deadline - time.monotonic()
            if rem_s > 0.05:
                self._wrap_up_budget = rem_s
                await self._wrap_up()

    def _stop_engines(self) -> None:
        """Routines stop firing; a running background task stops after the round
        in flight and stays `running` on disk, which the next launch resumes."""
        try:
            if getattr(self, "_routines", None) is not None:
                self._routines.shutdown()
        except Exception as e:
            print(f"[Routines] shutdown: {e}")
        try:
            from core.tasks import desktop as _tasks_desktop
            eng = _tasks_desktop.engine()
            if eng is not None:
                eng.shutdown(wait=2.0)
        except Exception as e:
            print(f"[Tasks] shutdown: {e}")

    def finish(self, timeout: float = 15.0) -> None:
        """Called on the Qt thread after the window has closed. The window is
        already gone, so this wait is not something anybody sits through."""
        self._rlog.info("JarvisLive shutdown requested")
        self._shutdown_requested = True
        prebuf = getattr(self, "_pre_connect_audio", None)
        if prebuf is not None:
            prebuf.clear()
        self.stop_screen_sharing(reason="shutdown")
        from plugins import antigravity as _ag_plugin
        _ag_plugin.stop_voice_prompt_for_lifecycle()
        _ag_voice.clear_pending_submit()
        _ag_voice.clear_pending_project_create()
        _file_confirm.clear_pending()
        sup = getattr(self, "_mic_supervisor", None)
        if sup is not None:
            sup.request_stop()

        loop = getattr(self, "_loop", None)
        if loop is not None and loop.is_running():
            ev = getattr(self, "_shutdown_event", None)
            self._wrap_up_budget = max(1.0, float(timeout) - 3.0)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                run_task = getattr(self, "_run_task", None)
                if run_task is not None and not run_task.done():
                    self._shutdown_pending_wrap = True
                    self._shutdown_task = loop.create_task(self._shutdown_async(timeout=timeout))
                else:
                    if ev is not None:
                        ev.set()
                    self._keep_task(loop.create_task(self._cleanup_runtime_tasks()))
                    if len(getattr(self, "_session_log", ())) >= 3:
                        self._keep_task(loop.create_task(self._wrap_up()))
            else:
                self._shutdown_pending_wrap = True
                try:
                    asyncio.run_coroutine_threadsafe(
                        self._shutdown_async(timeout=timeout),
                        loop,
                    ).result(timeout)
                except Exception as e:
                    self._shutdown_pending_wrap = False
                    if ev is not None:
                        try:
                            loop.call_soon_threadsafe(ev.set)
                        except RuntimeError:
                            pass
                    wrap_done = getattr(self, "_wrap_up_done_event", None)
                    if wrap_done is not None:
                        try:
                            loop.call_soon_threadsafe(wrap_done.set)
                        except RuntimeError:
                            pass
                    print(f"[JARVIS] wrap-up cut short: {type(e).__name__}")
                    self._rlog.exception_safe("Session wrap-up cut short", e, level=logging.WARNING)
        if sup is not None:
            sup.emergency_close()
            if sup.is_capture_busy() or getattr(sup, "_run_active", False):
                audio_devices.mark_unreleased_stream()
        if getattr(self, "_probe_check_registered", False) and (
            sup is None or not sup.is_capture_busy()
        ):
            audio_devices.set_input_active_probe_check(None)
            self._probe_check_registered = False
        self._stop_wake_and_ptt()
        self._stop_engines()
        self._rlog.info("JarvisLive shutdown complete")

    # ── Routines (core/routines) ─────────────────────────────────────────────────
    # The engine runs on its own thread and asks through these: can something be
    # said now, and how to say it. Everything reaches the session the way a
    # plugin's speech does.

    def _routine_ready(self) -> bool:
        if getattr(self, "_shutdown_requested", False):
            return False
        if not getattr(self, "session", None) or not getattr(self, "_loop", None):
            return False
        if self._is_asleep():
            return False
        with self._lock_ctx("_speaking_lock"):
            if self._is_speaking or getattr(self, "_active_tool_calls", 0) > 0:
                return False
        return True

    def _routine_say(self, text: str) -> None:
        if getattr(self, "_shutdown_requested", False):
            return
        self.plugin_say(
            "[REMINDER — the user asked earlier to be reminded of this now]\n"
            f"{text}\n"
            "Remind them now, briefly, in the language they speak with you. Do not call any tools."
        )

    def _routine_builtin(self, name: str, options: dict) -> None:
        if getattr(self, "_shutdown_requested", False):
            return
        loop = getattr(self, "_loop", None)
        if not loop or not self.session:
            raise RuntimeError("the assistant is not connected")
        if name == "briefing":
            coro = self._send_startup_briefing(options)
        elif name == "checkin":
            coro = self._routine_checkin(options)
        elif name == "news_watch":
            coro = self._routine_news_watch()
        else:
            raise ValueError(f"unknown built-in routine '{name}'")
        asyncio.run_coroutine_threadsafe(coro, loop)

    async def _routine_checkin(self, options: dict) -> None:
        """The proactive check-in, when the routine says the moment has come."""
        if not self.session:
            return
        self._proactive.mark_triggered()
        try:
            memory       = await asyncio.to_thread(load_memory)
            monitors     = await asyncio.to_thread(list_monitors)
            recent_turns = self._session_log[-8:] if self._session_log else []
            prompt = self._proactive.build_prompt(
                memory       = memory,
                monitors     = monitors or None,
                recent_turns = recent_turns or None,
                focuses      = [str(f) for f in (options.get("focuses") or []) if str(f).strip()] or None,
            )
            await self.session.send_client_content(
                turns={"role": "user", "parts": [{"text": prompt}]},
                turn_complete=True,
            )
            print("[JARVIS] Proactive check-in.")
        except Exception as e:
            print(f"[Proactive] ⚠️ {e}")

    async def _routine_news_watch(self) -> None:
        """New headlines on the watched topics, said aloud — one routine run."""
        try:
            alerts = await asyncio.to_thread(monitor_check_all)
            if not alerts:
                return
            memory = load_memory()
            lang_e = memory.get("identity", {}).get("language", {})
            lang   = (lang_e.get("value", "") if isinstance(lang_e, dict) else str(lang_e)).strip() or "English"
            for alert in alerts:
                if not self.session:
                    return
                msg = (
                    f"{alert}\n\n"
                    f"Inform the user about this development naturally in {lang}. "
                    "One brief sentence only."
                )
                await self.session.send_client_content(
                    turns={"role": "user", "parts": [{"text": msg}]},
                    turn_complete=True,
                )
                print("[JARVIS] Monitor alert sent.")
                await asyncio.sleep(6)   # gap between consecutive alerts
        except Exception as e:
            print(f"[Monitor] ⚠️ Background check error: {e}")

    def plugin_say(self, instruction: str) -> None:
        """
        Thread-safe speech channel for plugins: lets a plugin ask JARVIS to
        say something short WHILE its run() is still executing (plugins block
        their executor thread, so they can't speak through the tool response
        until they finish). The instruction is injected into the Live session
        exactly like a proactive check-in; Gemini phrases it naturally in the
        user's language. Silently a no-op when no session is connected.
        """
        loop = getattr(self, "_loop", None)
        if not loop or not self.session:
            return

        async def _say():
            try:
                await self.session.send_client_content(
                    turns={"role": "user", "parts": [{"text": instruction}]},
                    turn_complete=True,
                )
            except Exception as e:
                print(f"[PluginSay] {e}")

        try:
            asyncio.run_coroutine_threadsafe(_say(), loop)
        except Exception as e:
            print(f"[PluginSay] {e}")

    # ── stall watchdog ───────────────────────────────────────────────────────

    def _arm_stall(self) -> None:
        """A user turn has gone out; start the clock if one is not already running.

        Deliberately does NOT push an existing deadline forward. The question is
        "how long since the server last said anything while we were waiting",
        not "how long since the most recent send" — otherwise a burst of sends
        into a dead socket would keep resetting the very timer meant to catch it.
        """
        if self._rx_deadline is None:
            self._rx_deadline = time.monotonic() + _STALL_LIMIT

    def _clear_stall(self) -> None:
        """The server spoke, so the return path is alive."""
        self._rx_deadline = None

    async def _watch_stall(self) -> None:
        """Rebuild the session when a sent turn goes unanswered past the limit.

        The reconnect keeps the resumption handle, so the conversation survives:
        this costs a couple of seconds and a line in the log, where before it
        cost the rest of the session with no indication anything was wrong.
        """
        while True:
            await asyncio.sleep(2)
            deadline = self._rx_deadline
            if deadline is None or time.monotonic() < deadline:
                continue
            self._clear_stall()
            print(f"[JARVIS] ⚠️  No response for {_STALL_LIMIT:.0f}s — "
                  f"the live session is not answering. Rebuilding it.")
            self._gemini_log.warning(
                f"Stall watchdog triggered after {_STALL_LIMIT:.0f}s without server response"
            )
            self.ui.write_log("SYS: The model stopped answering — reconnecting.")
            self.request_reconnect(keep_context=True, reason="no response")
            return          # this session is going away; the new one gets its own watcher

    def request_reconnect(self, keep_context: bool = True, reason: str = ""):
        """Thread-safe: ask the run loop to tear down and rebuild the Live
        session. Called from the Qt thread. No-op until the async loop and
        reconnect event exist.

        `keep_context=False` drops the resumption handle so the new session
        starts empty — only for changes the server cannot apply to a resumed
        session."""
        loop = getattr(self, "_loop", None)
        ev   = self._reconnect_event
        self._reconnect_keep   = keep_context
        self._reconnect_reason = reason
        if loop and ev is not None:
            loop.call_soon_threadsafe(ev.set)

    def _on_voice_change(self):
        """Voice picker applied.

        The voice is baked into the session at connect time, so a rebuild is
        required. It is rebuilt WITHOUT the resumption handle on purpose:
        resuming restores the server's own session state, and the safe reading
        is that it restores the voice with it — which would make the picker
        appear to do nothing. Losing context here is acceptable because changing
        voice is a deliberate, rare act; losing it on a dropped packet was not."""
        self.request_reconnect(keep_context=False, reason="new voice")

    def _on_audio_device_change(self):
        """Microphone, speaker, or engine changed.

        Reload the independent microphone stream in place without creating
        duplicate streams, and rebuild the session so output audio or provider
        settings also take effect cleanly.
        """
        sup = getattr(self, "_mic_supervisor", None)
        if sup is not None:
            sup.request_reload()
        self.request_reconnect(keep_context=True, reason="audio device")

    def _ensure_executor(self):
        """Give the loop a working thread pool before every connect.

        Reported: a reconnect died with "cannot schedule new futures after
        shutdown" while resolving Gemini's address — the loop's default pool
        had been shut down underneath a loop that was still running. Name
        resolution, every tool and every `to_thread` go through that pool, so
        once it is gone the assistant can never connect again and retries the
        same failure forever. Whatever shut it, a fresh pool here turns that
        into one lost attempt instead of a dead session.

        The loop owns a pool of our own rather than asyncio's default, sized so
        a long coding job or a slow tool cannot starve address lookups."""
        from concurrent.futures import ThreadPoolExecutor
        loop = asyncio.get_running_loop()
        ex = getattr(loop, "_default_executor", None)
        dead = ex is not None and (getattr(ex, "_shutdown", False)
                                   or getattr(ex, "_broken", False))
        if ex is None or dead or getattr(loop, "_executor_shutdown_called", False):
            if dead:
                print("[JARVIS] ⚠️  Thread pool was shut down — replacing it")
                self.ui.write_log("SYS: Recovered from a stopped worker pool.")
            # Without this flag reset, asyncio refuses the new pool as well.
            if getattr(loop, "_executor_shutdown_called", False):
                loop._executor_shutdown_called = False
            loop.set_default_executor(
                ThreadPoolExecutor(max_workers=32, thread_name_prefix="jarvis"))

    async def _watch_reconnect(self):
        """Session-scoped task: when a voluntary reconnect is requested, raise a
        signal that unwinds the TaskGroup so the run loop rebuilds the session."""
        assert self._reconnect_event is not None
        await self._reconnect_event.wait()
        self._reconnect_event.clear()
        keep   = self._reconnect_keep
        reason = getattr(self, "_reconnect_reason", "") or "settings"
        self._gemini_log.info(f"Voluntary reconnect triggered (reason={reason}, keep_context={keep})")
        self.ui.write_log(
            f"SYS: Applying {reason} — reconnecting"
            + ("..." if keep else " (starting a fresh conversation)...")
        )
        raise _ReconnectSignal(keep_context=keep)

    def _make_remote_key(self):
        """Called from Qt main thread when user presses Remote Control."""
        if self._dashboard is None:
            self.ui.write_log(
                "SYS: Dashboard unavailable. "
                "Run: pip install fastapi \"uvicorn[standard]\" cryptography"
            )
            return None
        # The firewall is fixed HERE, not at startup: this is the moment the
        # user asked for the phone dashboard, so a Windows admin prompt now has
        # an obvious reason. Once per run, and a no-op when nothing is blocked.
        try:
            from dashboard.server import PORT, SECURE_PORT, fix_network_access
            threading.Thread(target=fix_network_access, args=(PORT, SECURE_PORT),
                             daemon=True, name="dashboard-firewall").start()
        except Exception as e:
            print(f"[Dashboard] Firewall check skipped: {e}")
        key    = self._dashboard.new_key()
        url    = self._dashboard.get_url()
        manual = self._dashboard.get_manual_url()
        # The bind error travels with the URL because the UI has no reference to
        # this object — it only ever sees what this callback returns.
        return (url, key, f"{url}/auto-login?key={key}", manual,
                getattr(self._dashboard, "_bind_error", "") or "")

    def _on_text_command(self, text: str):
        if not self._loop or not self.session:
            return
        # Respect wake-word sleep: a typed command must not be answered while
        # asleep either (the sleep gate is not just for the mic). Wake first with
        # "Hey Jarvis" or the WAKE NOW button.
        if self._is_asleep():
            self.ui.write_log("SYS: I'm asleep — say 'Hey Jarvis' or tap WAKE NOW first.")
            return
        self._note_user_speech()
        asyncio.run_coroutine_threadsafe(
            self.session.send_client_content(
                turns={"role": "user", "parts": [{"text": text}]},
                turn_complete=True
            ),
            self._loop
        )

    def _tail_active(self) -> bool:
        """True while the speakers may still be finishing our last sentence."""
        return time.monotonic() < self._tail_until

    def set_speaking(self, value: bool, *, sync_ui: bool = True):
        with self._lock_ctx("_speaking_lock"):
            self._is_speaking = value
        if value:
            self._tail_until = 0.0
        else:
            # Hold the guard open across the device's own output latency plus a
            # margin for the room. The microphone is NOT muted during it — the
            # guard still lets a genuine reply through, so answering instantly
            # still works. Only our own echo is dropped.
            self._tail_until = time.monotonic() + self._out_latency + _TAIL_MARGIN
        if not value:
            # The echo history is deliberately NOT cleared here: the tail above
            # still needs it to recognise our own voice. It is dropped when the
            # tail expires. What the guard learned about the room always stays.
            self._out_level = 0.0
            self._barge_in_hits = 0
            self._barge_in_pending = False
            barge_buf = getattr(self, "_barge_in_buf", None)
            if barge_buf is not None:
                barge_buf.clear()
        if sync_ui:
            self._sync_ui_state()

    def set_push_to_talk(self, enabled: bool) -> str:
        """Turn hold-to-talk on or off. Returns the scope actually achieved."""
        from core.hotkey import PushToTalk

        enabled = bool(enabled)
        label = ""
        with self._lock_ctx("_ptt_lifecycle_lock"):
            with self._lock_ctx("_ptt_lock"):
                self._ptt_enabled = enabled
                self._ptt_held = False
                self._advance_ptt_generation_locked()
                if not enabled:
                    ptt_obj = self._ptt
                    self._ptt = None
                else:
                    if self._ptt is None:
                        watcher_box: list[Any] = []
                        ptt_obj = PushToTalk(
                            lambda held, box=watcher_box: self._on_ptt(held, source=box[0])
                        )
                        watcher_box.append(ptt_obj)
                        self._ptt = ptt_obj
                    ptt_obj = self._ptt
            if not enabled:
                if ptt_obj is not None:
                    ptt_obj.stop()
                scope = "off"
            else:
                scope = ptt_obj.start()
                label = ptt_obj.label
        eng = getattr(self, "_engine", None)
        loop = getattr(self, "_loop", None)
        if eng is not None and loop is not None and not loop.is_closed():
            set_auto_turn = getattr(eng, "set_auto_turn", None)
            if callable(set_auto_turn):
                try:
                    running = asyncio.get_running_loop()
                except RuntimeError:
                    running = None
                if running is loop:
                    set_auto_turn(not enabled)
                else:
                    try:
                        loop.call_soon_threadsafe(set_auto_turn, not enabled)
                    except RuntimeError:
                        pass
            else:
                eng.auto_turn = not enabled
        if enabled:
            # A window-scoped chord is a real limitation, not a detail — say it once
            # in the log so nobody wonders why it does nothing while another app is
            # focused. Reporting it must never be able to undo the thing it reports.
            try:
                self.ui.write_log(
                    f"SYS: Push-to-talk on — hold {label}"
                    + ("." if scope == "global"
                       else " (works while this window is focused)."))
            except Exception:
                pass
        self._sync_ui_state()
        return scope

    def _advance_ptt_generation_locked(self, *, invalidate_prior: bool = True) -> int:
        """Publish one atomic capture-state snapshot while `_ptt_lock` is held."""
        generation = int(getattr(self, "_ptt_generation", 0)) + 1
        self._ptt_generation = generation
        if invalidate_prior:
            self._ptt_valid_min_gen = generation
        self._ptt_capture_state = (
            bool(getattr(self, "_ptt_enabled", False)),
            bool(getattr(self, "_ptt_held", False)),
            generation,
        )
        return generation

    def _on_ptt(self, held: bool, source: Any = None) -> None:
        """Chord pressed or released — may arrive on the hotkey thread."""
        held = bool(held)
        if getattr(self, "_shutdown_requested", False):
            return
        with self._lock_ctx("_ptt_lock"):
            if (
                getattr(self, "_shutdown_requested", False)
                or not getattr(self, "_ptt_enabled", False)
            ):
                return
            if source is not None and source is not getattr(self, "_ptt", None):
                return
            self._ptt_held = held
            has_flush_target = self._engine is not None and self._loop is not None
            if held or not has_flush_target:
                # A new press starts a new turn without invalidating frames
                # already captured for the prior turn before its flush runs.
                release_turn = self._advance_ptt_generation_locked(
                    invalidate_prior=not has_flush_target
                )
            else:
                # On release, close capture immediately while keeping the turn's
                # generation active so already-captured frames reach _flush_ptt_turn.
                release_turn = int(getattr(self, "_ptt_generation", 0))
                self._ptt_capture_state = (
                    bool(getattr(self, "_ptt_enabled", False)),
                    False,
                    release_turn,
                )
            self._note_user_speech()
        if held:
            if getattr(self, "_shutdown_requested", False):
                return
            # Holding the key is also a way to wake it, so push-to-talk works
            # without having to say the wake word first.
            self.wake(reason="push-to-talk", require_enabled=True)
        # Releasing the key ends the turn. On Live the server works that out from
        # the audio; a local pipeline has no server, so the release IS the
        # signal — which is also why it is the more reliable of the two ways to
        # talk to one. Scheduled onto the loop because this may arrive on the
        # hotkey thread.
        if (
            not held
            and not getattr(self, "_shutdown_requested", False)
            and self._engine is not None
            and self._loop is not None
        ):
            eng = self._engine
            loop = self._loop

            async def _flush_ptt_turn(turn_id: int = release_turn) -> None:
                if getattr(self, "_shutdown_requested", False):
                    return
                self._ptt_flushed_turn = max(
                    int(getattr(self, "_ptt_flushed_turn", 0)),
                    turn_id,
                )
                q = getattr(self, "out_queue", None)
                sess = getattr(self, "session", None)
                if q is not None and sess is eng:
                    pending_map = getattr(self, "_ptt_pending_frames", None)
                    to_send: list[dict[str, Any]] = (
                        pending_map.pop(turn_id, [])
                        if isinstance(pending_map, dict)
                        else []
                    )
                    deferred: list[dict[str, Any]] = []
                    while not q.empty():
                        try:
                            msg = q.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        msg_turn = msg.get("ptt_turn") if isinstance(msg, dict) else None
                        if msg_turn is not None and int(msg_turn) > turn_id:
                            deferred.append(msg)
                        else:
                            to_send.append(msg)
                            self._out_queue_bytes = max(
                                0,
                                getattr(self, "_out_queue_bytes", 0)
                                - self._audio_payload_bytes(msg),
                            )
                    for item in deferred:
                        try:
                            q.put_nowait(item)
                        except asyncio.QueueFull:
                            self._out_queue_bytes = max(
                                0,
                                getattr(self, "_out_queue_bytes", 0)
                                - self._audio_payload_bytes(item),
                            )
                    types_mod = _types()
                    for msg in to_send:
                        payload = (
                            types_mod.Blob(
                                data=msg["data"],
                                mime_type=msg.get("mime_type", "audio/pcm"),
                            )
                            if types_mod is not None
                            else msg
                        )
                        lock = getattr(self, "_realtime_send_lock", None)
                        if lock is not None:
                            async with lock:
                                if self.session is sess:
                                    await sess.send_realtime_input(audio=payload)
                        else:
                            await sess.send_realtime_input(audio=payload)
                await eng.flush_microphone(SEND_SAMPLE_RATE)

            try:
                if not getattr(self, "_shutdown_requested", False):
                    asyncio.run_coroutine_threadsafe(_flush_ptt_turn(), loop)
            except Exception as e:
                print(f"[JARVIS] PTT flush failed: {e}")
        if not getattr(self, "_shutdown_requested", False):
            self._sync_ui_state()

    def interrupt(self, *, cancel_ag_voice: bool = False) -> None:
        """Stop JARVIS mid-speech: drain queued audio and open mic immediately."""
        self._interrupted = True
        if cancel_ag_voice:
            from plugins import antigravity as _ag_plugin
            _ag_plugin.stop_voice_prompt_for_lifecycle()
            _ag_voice.clear_pending_submit()
            _ag_voice.clear_pending_project_create()
            _file_confirm.clear_pending()
        # This marks a capture boundary before the voice-loop drain runs, so a
        # PortAudio callback already scheduled on that loop cannot refill it.
        with self._lock_ctx("_ptt_lock"):
            self._advance_ptt_generation_locked()

        def _interrupt_on_loop() -> None:
            q = getattr(self, "audio_in_queue", None)
            if q is not None:
                drained = 0
                while True:
                    try:
                        q.get_nowait()
                        drained += 1
                    except Exception:
                        break
                if drained:
                    print(f"[JARVIS] ✋ Interrupted — {drained} audio chunks discarded")
            # _visemes and _play_cursor are owned by _receive_audio/_play_audio on self._loop.
            vis = getattr(self, "_visemes", None)
            if vis is not None:
                try:
                    vis.reset()
                except Exception:
                    pass
            self._play_cursor = 0.0     # next batch starts a fresh timeline
            ev = getattr(self, "_turn_done_event", None)
            if ev is not None:
                ev.clear()
            dash = getattr(self, "_dashboard", None)
            if dash is not None and getattr(dash, "has_voice_client", False):
                asyncio.create_task(dash.send_voice_control({"type": "interrupted"}))
            # Draining the queue stops the speakers, but a local engine is still
            # generating the rest of the answer and would keep filling it back up.
            # EnginePipeline.interrupt() cancels self._gen (an asyncio.Task), so it
            # must run on self._loop. Live has nothing to cancel here — the server
            # stops on its own.
            eng = getattr(self, "_engine", None)
            if eng is not None:
                try:
                    eng.interrupt()
                except Exception:
                    pass

        loop = getattr(self, "_loop", None)
        if loop is not None and not loop.is_closed():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                _interrupt_on_loop()
            else:
                try:
                    loop.call_soon_threadsafe(_interrupt_on_loop)
                except RuntimeError:
                    pass

        self.set_speaking(False)
        self.ui.write_log("SYS: Interrupted — listening...")

    def speak(self, text: str):
        if not self._loop or not self.session:
            return
        asyncio.run_coroutine_threadsafe(
            self.session.send_client_content(
                turns={"role": "user", "parts": [{"text": text}]},
                turn_complete=True
            ),
            self._loop
        )

    def speak_error(self, tool_name: str, error: str):
        short = str(error)[:120]
        self.ui.write_log(f"ERR: {tool_name} — {short}")
        self.speak(f"Sir, {tool_name} encountered an error. {short}")

    def _build_config(self) -> types.LiveConnectConfig:
        from datetime import datetime

        # Load customization from config
        try:
            _cfg = json.loads(open(API_CONFIG_PATH, encoding="utf-8").read())
            self._asst_name = (_cfg.get("assistant_name") or "Jarvis").strip() or "Jarvis"
            _user_name = (_cfg.get("user_name") or "").strip()
        except Exception:
            self._asst_name = "Jarvis"
            _user_name = ""

        memory     = load_memory()
        mem_str    = format_memory_for_prompt(memory)
        sys_prompt = _load_system_prompt()

        now      = datetime.now()
        time_str = now.strftime("%A, %B %d, %Y — %I:%M %p")
        time_ctx = (
            f"[CURRENT DATE & TIME]\n"
            f"Right now it is: {time_str}\n"
            f"Use this to calculate exact times for reminders.\n\n"
        )

        # Identity injection — overrides any hardcoded name in prompt.txt
        # Address form is a property of the language being spoken, so it is
        # stated as a principle rather than a two-language lookup — the model
        # already knows the respectful register of whatever language it is in.
        _addr = (f"ADDRESS: Always call the user '{_user_name}'."
                 if _user_name
                 else 'ADDRESS: Address the user with the ordinary respectful form '
                      'for a superior in the language you are currently speaking — '
                      '"sir" in English, its everyday equivalent in any other '
                      'language. Never an archaic or aristocratic form, and never '
                      'the form from a different language than the one you are '
                      'speaking in this sentence.')
        identity_ctx = (
            f"[IDENTITY]\n"
            f"Your name is {self._asst_name}. "
            f"Always refer to yourself as {self._asst_name}.\n"
            f"{_addr}\n\n"
        )

        # Everything the model is told about *itself* is derived here, not
        # written into prompt.txt: the name comes from config, the platform from
        # the host, the capability list from the registries that were just
        # discovered. Rename the assistant, add a plugin or move to another OS
        # and this follows without anyone editing a prompt.
        _all_decls = (TOOL_DECLARATIONS
                      + self._action_registry.get_tool_declarations()
                      + self._plugin_registry.get_tool_declarations())

        # An engine that cannot do something is not offered the tool for it.
        #
        # This is why capabilities are data rather than a pile of conditions: the
        # SAME filtering feeds `_describe_limits` two lines below, through
        # `_names`, so an engine with no eyes ends up with the model being TOLD
        # it cannot see. Without that it would be handed a tool it cannot serve,
        # call it, get nothing back, and describe a screen it never received.
        #
        # `self._engine_caps is None` is Gemini Live and skips all of it, so the
        # declaration list is byte-for-byte what it has always been.
        if self._engine_caps is not None:
            _caps = self._engine_caps
            _blocked = {"screen_share"}
            if not _caps.get("vision"):
                _blocked |= {"screen_process", "close_camera"}
            if not _caps.get("tools"):
                _blocked = {(d.get("name") if isinstance(d, dict)
                             else getattr(d, "name", "")) for d in _all_decls}
            if _blocked:
                _all_decls = [d for d in _all_decls
                              if (d.get("name") if isinstance(d, dict)
                                  else getattr(d, "name", "")) not in _blocked]
                print(f"[JARVIS] {len(_blocked)} tool(s) withheld — "
                      f"this engine cannot serve them")

        _names = {(d.get("name") if isinstance(d, dict) else getattr(d, "name", ""))
                  for d in _all_decls}
        sys_prompt = _render_prompt(sys_prompt, {
            "assistant_name": self._asst_name,
            "platform": f"{_platform.system()} {_platform.release()}".strip(),
            "capabilities": _describe_tools(_all_decls),
            "limits": _describe_limits(
                has_vision="screen_process" in _names,
                has_mic=True,
            ),
        })

        parts = [time_ctx, identity_ctx]
        if mem_str:
            parts.append(mem_str)
        parts.append(sys_prompt)

        types_mod = _types()
        cfg = dict(
            response_modalities=["AUDIO"],
            output_audio_transcription={},
            input_audio_transcription={},
            system_instruction="\n".join(parts),
            # strip_meta drops this project's own `tier` / `brief` keys, which
            # exist for the local-engine tool budget and are not part of the
            # Gemini function-declaration schema — an unknown field there is a
            # validation error, not something the API ignores. A declaration
            # that carries neither comes back as the same object, so what
            # Gemini receives is unchanged from the previous release.
            tools=[{"function_declarations": strip_meta(_all_decls)}],
            # Asks the server to issue session-resumption handles. Enabled but
            # NOT yet used: no handle is captured from the resumption update and
            # none is passed back here, so a reconnect starts a fresh session
            # rather than continuing the old one. Left on because the handles
            # cost nothing and are the prerequisite for doing it properly.
            # Hand back the handle captured from the last session_resumption
            # update. `handle=None` is exactly the old behaviour (ask for
            # handles, start fresh), so the first connect of a run is unchanged.
            session_resumption=types_mod.SessionResumptionConfig(
                handle=self._resume_handle
            ),
            # Sliding-window compression: session never dies from a full context
            # window — JARVIS can stay in one conversation for hours
            context_window_compression=types_mod.ContextWindowCompressionConfig(
                sliding_window=types_mod.SlidingWindow(),
            ),
            speech_config=types_mod.SpeechConfig(
                voice_config=types_mod.VoiceConfig(
                    prebuilt_voice_config=types_mod.PrebuiltVoiceConfig(
                        voice_name=get_voice()
                    )
                )
            ),
        )
        if self._enhanced_live:
            # Proactive audio: JARVIS stays silent when speech isn't addressed
            # to it (background chatter, talking to someone else in the room).
            # (Affective dialog was dropped: gemini-3.1-flash-live does not
            #  support it, and it never reliably detected tone in practice.
            #  To restore it on a 2.5 native-audio model, add back:
            #  cfg["enable_affective_dialog"] = True )
            if get_proactive_audio_enabled():
                cfg["proactivity"] = types_mod.ProactivityConfig(proactive_audio=True)

        if self._tuned_live:
            cfg.update(self._tuning_config())

        return types_mod.LiveConnectConfig(**cfg)

    def _tuning_config(self) -> dict:
        """The optional knobs, kept apart so one bad field can be dropped wholesale.

        Every one of these is a preview-API field. If a future model release
        stops accepting any of them the connection fails at setup, so the run
        loop turns `_tuned_live` off and reconnects on the plain config rather
        than leaving the user with an assistant that will not start.
        """
        types_mod = _types()
        out: dict = {}

        # How long the server waits through a pause before deciding your turn is
        # over. This — not the size of the prompt — is what most of the delay
        # before a reply actually is, and the default has to suit everybody, so
        # it is necessarily cautious.
        turn = get_turn_tuning()
        if turn.get("enabled", True):
            detect = types_mod.AutomaticActivityDetection(
                silence_duration_ms=turn["silence_ms"],
                prefix_padding_ms=turn["prefix_ms"],
            )
            if turn["end_sensitivity"] == "high":
                detect.end_of_speech_sensitivity = types_mod.EndSensitivity.END_SENSITIVITY_HIGH
            elif turn["end_sensitivity"] == "low":
                detect.end_of_speech_sensitivity = types_mod.EndSensitivity.END_SENSITIVITY_LOW
            if turn["start_sensitivity"] == "high":
                detect.start_of_speech_sensitivity = types_mod.StartSensitivity.START_SENSITIVITY_HIGH
            elif turn["start_sensitivity"] == "low":
                detect.start_of_speech_sensitivity = types_mod.StartSensitivity.START_SENSITIVITY_LOW
            out["realtime_input_config"] = types_mod.RealtimeInputConfig(
                automatic_activity_detection=detect,
                activity_handling=types_mod.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS,
            )
        else:
            out["realtime_input_config"] = types_mod.RealtimeInputConfig(
                activity_handling=types_mod.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS,
            )

        # Screenshots and camera frames are tokenised at this resolution and then
        # stay in the session's context. 'medium' keeps on-screen text legible
        # for a fraction of a full-resolution frame.
        res = get_media_resolution()
        if res != "default":
            out["media_resolution"] = {
                "low":    types_mod.MediaResolution.MEDIA_RESOLUTION_LOW,
                "medium": types_mod.MediaResolution.MEDIA_RESOLUTION_MEDIUM,
                "high":   types_mod.MediaResolution.MEDIA_RESOLUTION_HIGH,
            }[res]

        # Thinking is left at the server default deliberately. Forcing the budget
        # to zero was measured on gemini-3.1-flash-live over interleaved trials
        # and did not make the first word arrive sooner — this model does not
        # appear to deliberate on the Live path, so pinning the field only adds a
        # way for a future release to behave differently. Set "thinking_enabled"
        # in config/api_keys.json to true to let it reason instead.
        if get_thinking_enabled():
            out["thinking_config"] = types_mod.ThinkingConfig(thinking_budget=-1)

        return out

    @staticmethod
    def _safe_tool_log_name(name: object) -> str:
        text = str(name or "").strip()
        if re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,63}", text):
            return text
        return "invalid_tool"

    @staticmethod
    def _tool_outcome_status(result: object) -> str:
        text = str(result or "").strip()
        low = text.lower()
        if (
            low.startswith("status=failed")
            or (low.startswith("tool '") and " failed:" in low)
            or (low.startswith("sir, the '") and "' plugin failed:" in low)
        ):
            return "failed"
        if low.startswith("status=unverified"):
            return "unverified"
        if low.startswith("status=started"):
            return "started"
        if low.startswith("unknown tool:"):
            return "unknown"
        return "ok"

    async def _execute_tool(self, fc) -> types.FunctionResponse:
        name = fc.name
        args = dict(fc.args or {})
        safe_name = self._safe_tool_log_name(name)

        print(f"[JARVIS] 🔧 {name}  {args}")
        rlog = getattr(self, "_rlog", None)
        if rlog is not None:
            rlog.info(f"Tool call started (name={safe_name})")
        _t_tool = time.monotonic()
        with self._lock_ctx("_speaking_lock"):
            self._active_tool_calls = getattr(self, "_active_tool_calls", 0) + 1
        self._sync_ui_state()
        status = "failed"
        try:
            response, status = await self._execute_tool_body(fc, name, args)
        except Exception as e:
            status = "failed"
            response = _types().FunctionResponse(
                id=fc.id,
                name=name,
                response={"result": f"Tool '{name}' failed: {e}"},
            )
            traceback.print_exc()
            self.speak_error(name, e)
        finally:
            _elapsed_ms = int((time.monotonic() - _t_tool) * 1000)
            if rlog is not None:
                rlog.info(
                    f"Tool call finished (name={safe_name}, "
                    f"ms={_elapsed_ms}, status={status})"
                )
            with self._lock_ctx("_speaking_lock"):
                self._active_tool_calls = max(0, getattr(self, "_active_tool_calls", 1) - 1)
            self._sync_ui_state()
        return response

    async def _execute_tool_body(
        self, fc, name: str, args: dict[str, Any]
    ) -> tuple[types.FunctionResponse, str]:
        # Hard standby guard while Antigravity's native Record voice memo mic is ON:
        # block ALL LLM-initiated tool calls (including finish_voice_prompt!) so
        # Gemini Live's 550 ms pause detection can NEVER turn off Antigravity's mic
        # early. Only Python's deterministic transcript matcher for "that's all
        # <assistant>" can stop recording.
        if _ag_voice.is_active():
            rlog = getattr(self, "_rlog", None)
            if rlog is not None:
                safe_name = (
                    self._safe_tool_log_name(name)
                    if hasattr(self, "_safe_tool_log_name")
                    else "tool"
                )
                rlog.info(f"Blocked tool call during Antigravity voice standby (name={safe_name})")
            return (
                _types().FunctionResponse(
                    id=fc.id,
                    name=name,
                    response={"result": "silent_standby", "silent": True},
                ),
                "ok",
            )

        if name == "save_memory":
            category = args.get("category", "notes")
            key      = args.get("key", "")
            value    = args.get("value", "")
            if key and value:
                update_memory({category: {key: {"value": value}}})
                print(f"[Memory] 💾 save_memory: {category}/{key} = {value}")
            return (
                _types().FunctionResponse(
                    id=fc.id, name=name,
                    response={"result": "ok", "silent": True}
                ),
                "ok",
            )

        loop   = asyncio.get_event_loop()
        result = "Done."

        try:
            if name == "recall_memory":
                # Local file search: no network, no second model. Kept out of
                # the executor deliberately — it is a dictionary scan over a few
                # hundred short strings, and a thread hop would cost more than
                # the work itself.
                result = search_memory(args.get("query", ""), limit=8)

            elif name == "undo":
                if str(args.get("action", "")).lower().strip() == "list":
                    items = undo_stack.history()
                    result = ("Things I can undo, most recent first:\n"
                              + "\n".join(f"{i+1}. {t}" for i, t in enumerate(items))
                              ) if items else "I have not changed anything I can undo yet."
                else:
                    result = await loop.run_in_executor(None, undo_stack.undo_last)

            elif name == "screen_process":
                import time as _t_mod
                _now = _t_mod.monotonic()
                _cooldown = 4.0  # seconds — covers echo window after speaking ends
                if self._vision_busy or (_now - self._vision_last_time) < _cooldown:
                    _wait = max(0, _cooldown - (_now - self._vision_last_time))
                    print(f"[Vision] ⏳ Cooldown active ({_wait:.1f}s remaining) — ignoring duplicate call")
                    result = "Vision is still processing the previous request. I will not call this again."
                else:
                    self._vision_busy      = True
                    self._vision_last_time = _now
                    angle     = args.get("angle", "screen").lower()
                    user_text = args.get("text", "What do you see?")
                    if angle == "camera":
                        img_b, mime_t = await loop.run_in_executor(None, _capture_camera)
                        self.ui.start_camera_stream()
                        self._vision_cam_active = True
                        print(f"[Vision] 📷 Camera: {len(img_b):,} bytes")
                        _stall = "camera"
                    else:
                        img_b, mime_t = await loop.run_in_executor(None, _capture_screen)
                        print(f"[Vision] 🖥️  Screen: {len(img_b):,} bytes")
                        _stall = "screen"
                    self._pending_vision = (img_b, mime_t, user_text, angle)
                    # The image is attached to this same exchange, so there is
                    # nothing to stall for and nothing to announce. Asking for an
                    # acknowledgement here is what produced two spoken answers —
                    # the model filled that turn by answering the question from
                    # imagination, then answered it again once it could see.
                    result = (
                        f"[VISION_ACTIVE] {_stall.capitalize()} captured and attached to this "
                        f"same exchange. Do not acknowledge and do not answer yet — the image "
                        f"is arriving with this result. Reply once, from what you actually see "
                        f"in it."
                    )

            elif name == "close_camera":
                self.ui.stop_camera_stream()
                result = "Camera closed."

            elif name == "screen_share":
                action = str(args.get("action", "status")).lower().strip()
                if action == "start":
                    _, result = self.start_screen_sharing(source="voice")
                elif action == "stop":
                    stopped = self.stop_screen_sharing(reason="requested by user")
                    result = (
                        "Live screen sharing stopped."
                        if stopped else "Live screen sharing is already off."
                    )
                elif action == "status":
                    result = (
                        "Live screen sharing is currently active."
                        if self._screen_sharing
                        else "Live screen sharing is currently off."
                    )
                else:
                    result = "Specify action: start, stop, or status."

            elif name == "system_status":
                r = await loop.run_in_executor(None, get_system_status)
                result = str(r)

            elif name == "manage_monitor":
                action = args.get("action", "").lower().strip()
                topic  = args.get("topic", "").strip()
                if action == "add" and topic:
                    result = await asyncio.to_thread(add_monitor, topic)
                elif action == "remove" and topic:
                    result = await asyncio.to_thread(remove_monitor, topic)
                elif action == "list":
                    topics = await asyncio.to_thread(list_monitors)
                    result = ("Monitoring: " + ", ".join(topics)) if topics else "No topics are being monitored."
                else:
                    result = "Specify action (add/remove/list) and a topic."

            elif name == "shutdown_jarvis":
                existing_owner = getattr(self, "_shutdown_owner_task", None)
                if existing_owner is None or existing_owner.done():
                    self.ui.write_log("SYS: Shutdown requested.")

                    async def _do_shutdown():
                        # The goodbye is said while the summary is written, and the
                        # process ends once the goodbye has been HEARD — a fixed 1.5 s
                        # from sending used to cut it off mid-word.
                        self._shutdown_owner_task = asyncio.current_task()
                        try:
                            async def _goodbye():
                                if not self.session:
                                    return
                                try:
                                    if self._turn_done_event:
                                        self._turn_done_event.clear()
                                    await self.session.send_client_content(
                                        turns={
                                            "role": "user",
                                            "parts": [{
                                                "text": (
                                                    "Say a brief natural goodbye "
                                                    "to the user."
                                                ),
                                            }],
                                        },
                                        turn_complete=True,
                                    )
                                    if self._turn_done_event:
                                        await asyncio.wait_for(
                                            self._turn_done_event.wait(),
                                            timeout=8.0,
                                        )
                                    deadline = time.monotonic() + 6.0
                                    while time.monotonic() < deadline:
                                        with self._speaking_lock:
                                            if not self._is_speaking:
                                                break
                                        await asyncio.sleep(0.2)
                                    await asyncio.sleep(0.4)
                                except Exception:
                                    await asyncio.sleep(1.5)

                            shutdown_deadline = time.monotonic() + 18.0
                            self._wrap_up_budget = 12.0
                            await asyncio.gather(_goodbye(), self._wrap_up())
                            self._shutdown_requested = True
                            if self._shutdown_event is not None:
                                self._shutdown_event.set()
                            teardown_ev = getattr(self, "_session_teardown_event", None)
                            run_task = getattr(self, "_run_task", None)
                            if (
                                run_task is not None
                                and run_task is not asyncio.current_task()
                                and not run_task.done()
                            ):
                                run_task.cancel()
                            if (
                                teardown_ev is not None
                                and not teardown_ev.is_set()
                                and run_task is not None
                                and not run_task.done()
                            ):
                                rem_td = max(0.2, min(2.0, shutdown_deadline - time.monotonic()))
                                try:
                                    await asyncio.wait_for(teardown_ev.wait(), timeout=rem_td)
                                except Exception:
                                    pass
                            rem_sum = shutdown_deadline - time.monotonic()
                            if (
                                getattr(self, "_summary_task", None) is not None
                                or len(getattr(self, "_session_log", ())) >= 3
                            ) and rem_sum > 0.2:
                                self._wrap_up_budget = min(12.0, rem_sum)
                                await self._wrap_up()
                            await self._cleanup_runtime_tasks(
                                skip_task=asyncio.current_task(),
                            )
                            self._stop_engines()
                            _exit_process(0)
                        finally:
                            if (
                                getattr(self, "_shutdown_owner_task", None)
                                is asyncio.current_task()
                            ):
                                self._shutdown_owner_task = None

                    owner_task = asyncio.create_task(
                        _do_shutdown(),
                        name="voice-shutdown",
                    )
                    self._shutdown_owner_task = owner_task

                    def _on_shutdown_done(done_task: asyncio.Task) -> None:
                        if getattr(self, "_shutdown_owner_task", None) is done_task:
                            self._shutdown_owner_task = None
                        if done_task.cancelled():
                            return
                        try:
                            exc = done_task.exception()
                        except Exception as err:
                            self._rlog.exception_safe(
                                "Voice shutdown status check failed",
                                err,
                            )
                            return
                        if exc is not None:
                            self._rlog.exception_safe("Voice shutdown task failed", exc)

                    owner_task.add_done_callback(_on_shutdown_done)

            elif self._action_registry.has(name):
                # file_processor: fall back to the currently-uploaded file when none is given
                if name == "file_processor" and not args.get("file_path") and self.ui.current_file:
                    args["file_path"] = self.ui.current_file
                # dev_agent: a folder in the upload box is where the work goes.
                #
                # Decided HERE, not left to the model. Told plainly in the tool
                # description, it still answered "create a quiz plugin" with
                # mode='build' — a brand-new project in Desktop/JarvisProjects,
                # nowhere near the folder the user had just handed it. Somebody
                # who loads a folder and asks for something means "in this
                # folder", so every coding request goes there; clearing the
                # upload box (✕) is how to ask for a separate new project.
                if (name == "dev_agent" and not args.get("folder")
                        and self.ui.current_file
                        and Path(self.ui.current_file).is_dir()
                        and str(args.get("mode") or "").lower() != "status"):
                    args["folder"] = self.ui.current_file
                    args["mode"] = "improve"
                _ctx = {"player": self.ui, "speak": self.speak,
                        "response": None, "session_memory": None}
                r = await loop.run_in_executor(None, lambda: self._action_registry.run(name, args, _ctx))
                result = r or "Done."
                # web_search: mirror results to the on-screen content panel
                if (name == "web_search" and r
                        and not r.startswith("No results")
                        and not r.startswith("Search failed")):
                    _mode  = args.get("mode", "search")
                    _query = args.get("query") or ", ".join(args.get("items", []))
                    _label = f"{_mode.upper()} — {_query[:38]}" if _query else _mode.upper()
                    # unwrap: the untrusted markers are for the MODEL. Showing
                    # them to the person who asked for the search is the
                    # machinery leaking into the interface.
                    self.ui.show_content(_label, outcome.unwrap(r))

            else:
                if self._plugin_registry.has(name):
                    r = await loop.run_in_executor(
                        None,
                        lambda: self._plugin_registry.run(name, args, player=self.ui, session_memory=None)
                    )
                    result = r or "Done."
                else:
                    result = f"Unknown tool: {name}"

        except Exception as e:
            result = f"Tool '{name}' failed: {e}"
            traceback.print_exc()
            self.speak_error(name, e)

        _status = self._tool_outcome_status(result)
        print(f"[JARVIS] 📤 {name} → {str(result)[:80]}")

        # A tool that declared itself NON_BLOCKING also says when its answer may
        # re-enter the conversation. Without this the model finishes whatever it
        # was saying and then reads the result out on top of it — which, for
        # something like a phone call already ringing, is exactly the noise the
        # non-blocking call was meant to avoid. Tools that declared nothing get
        # the API default and behave as they always have.
        _sched = (self._action_registry.scheduling(name)
                  or self._plugin_registry.scheduling(name))
        _extra = {"scheduling": _sched} if _sched else {}
        return (
            _types().FunctionResponse(
                id=fc.id, name=name,
                response={"result": result},
                **_extra
            ),
            _status,
        )

    def _set_ui_screen_sharing(self, active: bool) -> None:
        fn = getattr(self.ui, "set_screen_sharing", None)
        if callable(fn):
            try:
                fn(bool(active))
            except Exception:
                pass

    def _ui_screen_share_toggle(self, enable: bool) -> tuple[bool, str]:
        if enable:
            return self.start_screen_sharing(source="ui")
        self.stop_screen_sharing(reason="stopped by user")
        return False, "Live screen sharing stopped."

    def start_screen_sharing(self, source: str = "ui") -> tuple[bool, str]:
        """Explicitly enable continuous live desktop screen sharing."""
        if self._engine_caps is not None:
            msg = "Live screen sharing is only available in Gemini Live mode."
            self._set_ui_screen_sharing(False)
            self.ui.write_log(f"SYS: {msg}")
            return False, msg

        loop = getattr(self, "_loop", None)
        session = self.session
        if session is None or loop is None or not loop.is_running():
            msg = "Cannot start screen sharing while disconnected."
            self._set_ui_screen_sharing(False)
            self.ui.write_log(f"SYS: {msg}")
            return False, msg

        if self._is_asleep():
            msg = "Wake Jarvis first before starting live screen sharing."
            self._set_ui_screen_sharing(False)
            self.ui.write_log(f"SYS: {msg}")
            return False, msg

        try:
            from core import platform_support
            if not platform_support.detect().can_capture_screen:
                msg = "Screen capture is not permitted in this display session."
                self._set_ui_screen_sharing(False)
                self.ui.write_log(f"SYS: {msg}")
                return False, msg
        except Exception:
            pass

        asleep_abort = False
        with self._screen_share_lock:
            if self._is_asleep():
                asleep_abort = True
            elif self._screen_sharing:
                return True, "Live screen sharing is already active."
            else:
                self._screen_sharing = True
                self._screen_share_gen += 1
                gen = self._screen_share_gen
                self._last_screen_frame_digest = None
        if asleep_abort:
            msg = "Wake Jarvis first before starting live screen sharing."
            self._set_ui_screen_sharing(False)
            self.ui.write_log(f"SYS: {msg}")
            return False, msg

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None

        if running is loop:
            self._spawn_screen_share_task(session, gen)
        else:
            loop.call_soon_threadsafe(self._spawn_screen_share_task, session, gen)

        self._set_ui_screen_sharing(True)
        self.ui.write_log("SYS: Live screen sharing started.")
        return True, "Live screen sharing started."

    def stop_screen_sharing(self, reason: str = "") -> bool:
        """Immediately stop live desktop screen sharing and cancel frame sending."""
        with self._screen_share_lock:
            was_active = self._screen_sharing
            self._screen_sharing = False
            self._screen_share_gen += 1
            self._last_screen_frame_digest = None
            task = self._screen_share_task
            stop_ev = self._screen_share_stop
            self._screen_share_task = None
            self._screen_share_stop = None

        loop = getattr(self, "_loop", None)
        if loop is not None and loop.is_running():
            def _cancel():
                if stop_ev is not None:
                    stop_ev.set()
                if task is not None and not task.done():
                    task.cancel()

            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                _cancel()
            else:
                loop.call_soon_threadsafe(_cancel)
        else:
            if stop_ev is not None:
                stop_ev.set()
            if task is not None and not task.done():
                task.cancel()

        self._set_ui_screen_sharing(False)
        if was_active:
            suffix = f" ({reason})" if reason else ""
            self.ui.write_log(f"SYS: Live screen sharing stopped{suffix}.")
        return was_active

    def _spawn_screen_share_task(self, session, gen: int) -> None:
        with self._screen_share_lock:
            if (
                not self._screen_sharing
                or self._screen_share_gen != gen
                or self.session is not session
            ):
                return
            if self._screen_share_stop is not None:
                self._screen_share_stop.set()
            if self._screen_share_task is not None and not self._screen_share_task.done():
                self._screen_share_task.cancel()
            stop_ev = asyncio.Event()
            self._screen_share_stop = stop_ev
            self._screen_share_task = asyncio.create_task(
                self._screen_share_loop(session, gen, stop_ev)
            )

    async def _send_video_frame(
        self, session, img_bytes: bytes, mime_type: str, gen: int
    ) -> bool:
        """Send one captured screen frame if sharing is still active."""
        if not img_bytes or not str(mime_type or "").startswith("image/"):
            return False
        lock = self._realtime_send_lock
        if lock is None:
            lock = asyncio.Lock()
            self._realtime_send_lock = lock
        async with lock:
            with self._screen_share_lock:
                if (
                    not self._screen_sharing
                    or self._screen_share_gen != gen
                    or self.session is not session
                ):
                    return False
            await session.send_realtime_input(
                video=_types().Blob(data=img_bytes, mime_type=mime_type)
            )
            return True

    async def _screen_share_loop(
        self, session, gen: int, stop_event: asyncio.Event
    ) -> None:
        """Capture and stream desktop screenshots at ~1 FPS while sharing is active."""
        loop = asyncio.get_running_loop()
        consecutive_errors = 0
        try:
            while not stop_event.is_set():
                with self._screen_share_lock:
                    active = (
                        self._screen_sharing
                        and self._screen_share_gen == gen
                        and self.session is session
                    )
                if not active:
                    break
                if self._is_asleep():
                    self.stop_screen_sharing(reason="assistant asleep")
                    break

                t0 = time.monotonic()
                try:
                    img_b, mime_t = await loop.run_in_executor(None, _capture_screen)
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    if "mss is not installed" in str(e):
                        print("[ScreenShare] Capture dependency missing: mss")
                        self.stop_screen_sharing(reason="mss unavailable")
                        break
                    consecutive_errors += 1
                    print(
                        f"[ScreenShare] Capture error "
                        f"({consecutive_errors}/{_SCREEN_SHARE_MAX_ERRORS}): "
                        f"{type(e).__name__}"
                    )
                    if consecutive_errors >= _SCREEN_SHARE_MAX_ERRORS:
                        self.stop_screen_sharing(reason="capture failed")
                        break
                else:
                    consecutive_errors = 0
                    if stop_event.is_set():
                        break
                    if self._is_asleep():
                        self.stop_screen_sharing(reason="assistant asleep")
                        break
                    digest = hashlib.blake2b(img_b, digest_size=16).digest()
                    if digest != self._last_screen_frame_digest:
                        try:
                            sent = await self._send_video_frame(
                                session, img_b, mime_t, gen
                            )
                            if sent:
                                self._last_screen_frame_digest = digest
                            else:
                                break
                        except asyncio.CancelledError:
                            break
                        except Exception as e:
                            print(
                                f"[ScreenShare] Send error: {type(e).__name__}"
                            )
                            self.stop_screen_sharing(reason="connection interrupted")
                            break

                elapsed = time.monotonic() - t0
                wait_s = max(0.05, float(self._screen_share_interval) - elapsed)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
                    break
                except asyncio.TimeoutError:
                    continue
        except asyncio.CancelledError:
            pass
        finally:
            with self._screen_share_lock:
                if self._screen_share_gen == gen:
                    self._screen_share_task = None
                    self._screen_share_stop = None

    async def _send_realtime(self):
        while True:
            msg = await self.out_queue.get()
            self._out_queue_bytes = max(
                0,
                getattr(self, "_out_queue_bytes", 0) - self._audio_payload_bytes(msg),
            )
            session = self.session
            if session is None:
                continue
            msg_turn = msg.get("ptt_turn") if isinstance(msg, dict) else None
            if msg_turn is not None:
                # Hold tagged PTT frames per turn so _send_realtime() cannot mix
                # two consecutive presses in the engine buffer before flush.
                pending = getattr(self, "_ptt_pending_frames", None)
                if not isinstance(pending, dict):
                    pending = {}
                    self._ptt_pending_frames = pending
                pending.setdefault(int(msg_turn), []).append(msg)
                continue
            # Gemini 3.x Live rejects the old realtime_input.media_chunks field
            # (what `media=...` maps to) and closes the socket with a 1007. Send
            # mic / phone PCM through the new `audio` field instead. Queue items
            # are {"data": <bytes>, "mime_type": <str>} from _listen_audio and
            # the phone relay.
            blob = _types().Blob(
                data=msg["data"],
                mime_type=msg.get("mime_type", "audio/pcm"),
            )
            lock = self._realtime_send_lock
            if lock is not None:
                async with lock:
                    if self.session is session:
                        await session.send_realtime_input(audio=blob)
            else:
                await session.send_realtime_input(audio=blob)

    @staticmethod
    def _audio_payload_bytes(payload: Any) -> int:
        data = payload.get("data") if isinstance(payload, dict) else None
        return len(data) if isinstance(data, (bytes, bytearray, memoryview)) else 0

    def _enqueue_realtime_audio(self, payload: dict) -> bool:
        """Queue one valid PCM frame, evicting oldest frames within count and byte bounds."""
        q = getattr(self, "out_queue", None)
        if q is None:
            return False
        size = self._audio_payload_bytes(payload)
        if size == 0 or size % 2 or size > RELAY_AUDIO_FRAME_MAX_BYTES:
            self._out_queue_rejected = getattr(self, "_out_queue_rejected", 0) + 1
            return False
        dropped = 0
        dropped_bytes = 0
        while q.qsize() >= OUT_QUEUE_MAXSIZE or (
            getattr(self, "_out_queue_bytes", 0) + size > OUT_QUEUE_MAX_BYTES
        ):
            try:
                evicted = q.get_nowait()
            except asyncio.QueueEmpty:
                break
            evicted_size = self._audio_payload_bytes(evicted)
            self._out_queue_bytes = max(0, getattr(self, "_out_queue_bytes", 0) - evicted_size)
            dropped += 1
            dropped_bytes += evicted_size
        try:
            q.put_nowait(payload)
            self._out_queue_bytes = getattr(self, "_out_queue_bytes", 0) + size
        except asyncio.QueueFull:
            return False
        if not dropped:
            return True
        self._out_queue_drops = getattr(self, "_out_queue_drops", 0) + dropped
        self._out_queue_dropped_bytes = getattr(self, "_out_queue_dropped_bytes", 0) + dropped_bytes
        drops = self._out_queue_drops
        rate_log = getattr(self, "_audio_rate_log", None)
        if rate_log is not None:
            rate_log.record(
                "out_queue_full",
                logging.WARNING,
                lambda sup, meta: (
                    f"Audio out_queue full: dropped_total={int(meta.get('total', 0))} "
                    f"(suppressed={sup})"
                ),
                total=drops,
            )
        return True

    def _enqueue_audio_in(self, chunk: bytes) -> None:
        """Push a 50 ms PCM slice onto audio_in_queue, evicting the oldest if full."""
        q = getattr(self, "audio_in_queue", None)
        if q is None:
            return
        try:
            q.put_nowait(chunk)
            return
        except asyncio.QueueFull:
            pass
        try:
            q.get_nowait()
        except asyncio.QueueEmpty:
            pass
        try:
            q.put_nowait(chunk)
        except asyncio.QueueFull:
            return
        self._audio_in_queue_drops = getattr(self, "_audio_in_queue_drops", 0) + 1
        drops = self._audio_in_queue_drops
        rate_log = getattr(self, "_audio_rate_log", None)
        if rate_log is not None:
            rate_log.record(
                "audio_in_queue_full",
                logging.WARNING,
                lambda sup, meta: (
                    f"Audio audio_in_queue full: dropped_oldest_total={int(meta.get('total', 0))} "
                    f"(suppressed={sup})"
                ),
                total=drops,
            )

    @staticmethod
    def _enqueue_if_current_queue(
        host: Any,
        expected_queue: Any,
        payload: dict,
        enqueue_fn: Any = None,
        expected_ptt_generation: int | None = None,
    ) -> None:
        """Deliver scheduled audio only while ``expected_queue`` remains attached."""
        if expected_queue is None or getattr(host, "out_queue", None) is not expected_queue:
            return
        if expected_ptt_generation is not None:
            state = getattr(host, "_ptt_capture_state", None)
            if not (
                isinstance(state, tuple)
                and len(state) == 3
                and expected_ptt_generation >= int(getattr(host, "_ptt_valid_min_gen", 0))
            ):
                return
            if state[0]:
                # Once _flush_ptt_turn(turn) has submitted this turn to STT, late
                # callbacks from that turn cannot be appended retroactively and must
                # not leak into the next turn.
                if expected_ptt_generation <= int(getattr(host, "_ptt_flushed_turn", 0)):
                    return
                payload = dict(payload)
                payload["ptt_turn"] = expected_ptt_generation
        if enqueue_fn is None:
            enqueue_fn = getattr(host, "_enqueue_realtime_audio", None) or (
                lambda item: JarvisLive._enqueue_realtime_audio(host, item)
            )
        enqueue_fn(payload)

    @staticmethod
    def _trigger_voice_interrupt(
        host: Any,
        frames: list[bytes],
        enqueue_fn: Any = None,
    ) -> None:
        """Invoke the same interrupt() handler as the UI button and flush pre-roll."""
        host._barge_in_pending = False
        ui = getattr(host, "ui", None)
        if getattr(ui, "muted", False):
            return
        is_asleep_fn = getattr(host, "_is_asleep", None)
        if callable(is_asleep_fn) and is_asleep_fn():
            return
        if getattr(host, "_is_speaking", False):
            interrupt_fn = getattr(host, "interrupt", None)
            if callable(interrupt_fn):
                interrupt_fn()
            host._tail_until = 0.0
        if enqueue_fn is None:
            enqueue_fn = getattr(host, "_enqueue_realtime_audio", None) or (
                lambda item: JarvisLive._enqueue_realtime_audio(host, item)
            )
        if getattr(host, "out_queue", None) is None:
            return
        for data in frames:
            enqueue_fn({"data": data, "mime_type": "audio/pcm"})

    @staticmethod
    def _handle_mic_frame(
        host: Any,
        indata: Any,
        loop: asyncio.AbstractEventLoop | None,
        enqueue_fn: Any = None,
    ) -> None:
        """Route one microphone frame from the real-time PortAudio callback.

        Must remain strictly non-blocking: no disk I/O, loggers, or blocking locks.
        """
        # While asleep in wake-word mode, mic audio never leaves the machine;
        # frames are queued to the local WakeWordDetector thread.
        if host._wake_enabled and not host._awake:
            det = host._wake_detector
            if det is not None:
                det.feed(indata)
            return

        # Read a single immutable snapshot rather than two booleans.  The PTT
        # thread replaces it under `_ptt_lock`, while this real-time callback
        # must stay lock-free.  Its generation lets the voice loop reject work
        # queued before a release, disable, or later press.
        ptt_state = getattr(host, "_ptt_capture_state", None)
        if isinstance(ptt_state, tuple) and len(ptt_state) == 3:
            ptt_enabled, ptt_held, ptt_generation = ptt_state
        else:
            ptt_enabled = bool(getattr(host, "_ptt_enabled", False))
            ptt_held = bool(getattr(host, "_ptt_held", False))
            ptt_generation = None
        if ptt_enabled and not ptt_held:
            host._barge_in_hits = 0
            barge_buf = getattr(host, "_barge_in_buf", None)
            if barge_buf is not None:
                barge_buf.clear()
            return

        if host.ui.muted or host._phone_active:
            host._barge_in_hits = 0
            barge_buf = getattr(host, "_barge_in_buf", None)
            if barge_buf is not None:
                barge_buf.clear()
            return

        # Voice-triggered interrupt while JARVIS is speaking: connect speech
        # detection directly to the Interrupt button's `interrupt()` handler.
        if host._is_speaking:
            if loop is None or loop.is_closed():
                return
            if getattr(host, "_barge_in_pending", False):
                try:
                    target_enqueue = (
                        enqueue_fn
                        or getattr(host, "_enqueue_realtime_audio", None)
                        or (lambda item: JarvisLive._enqueue_realtime_audio(host, item))
                    )
                    loop.call_soon_threadsafe(
                        target_enqueue,
                        {"data": indata.tobytes(), "mime_type": "audio/pcm"},
                    )
                except RuntimeError:
                    pass
                return
            if ptt_enabled and ptt_held:
                host._barge_in_pending = True
                try:
                    loop.call_soon_threadsafe(
                        JarvisLive._trigger_voice_interrupt,
                        host,
                        [indata.tobytes()],
                        enqueue_fn,
                    )
                except RuntimeError:
                    host._barge_in_pending = False
                return

            level = _pcm_level(indata)
            barge_buf = getattr(host, "_barge_in_buf", None)
            if barge_buf is not None:
                barge_buf.append(indata.tobytes())
            echo = getattr(host, "_echo", None)
            if echo is not None:
                try:
                    is_speech = bool(echo.is_user_speech(indata, SEND_SAMPLE_RATE, level))
                except Exception:
                    is_speech = False
            else:
                is_speech = level >= 0.35
            if is_speech:
                hits = int(getattr(host, "_barge_in_hits", 0)) + 1
                host._barge_in_hits = hits
                if hits >= 2:
                    frames = list(barge_buf) if barge_buf is not None else [indata.tobytes()]
                    if barge_buf is not None:
                        barge_buf.clear()
                    host._barge_in_hits = 0
                    host._barge_in_pending = True
                    try:
                        loop.call_soon_threadsafe(
                            JarvisLive._trigger_voice_interrupt,
                            host,
                            frames,
                            enqueue_fn,
                        )
                    except RuntimeError:
                        host._barge_in_pending = False
            else:
                host._barge_in_hits = 0
            return

        # Echo tail guard (EchoGuard uses lock-free atomic tuple snapshots).
        echo = host._echo
        if host._tail_active():
            try:
                if not echo.is_user_speech(indata, SEND_SAMPLE_RATE, _pcm_level(indata)):
                    return
                host._tail_until = 0.0
            except Exception:
                return
        else:
            has_hist = getattr(echo, "has_history", None)
            if has_hist is None:
                has_hist = bool(getattr(echo, "_hist", None))
            if has_hist:
                echo.reset()

        # Buffer active speech while connecting (max ~2.5s) when not asleep or in PTT
        # so saying "heyy" right as the app connects is forwarded immediately.
        expected_queue = getattr(host, "out_queue", None)
        if expected_queue is None or loop is None or loop.is_closed():
            if expected_queue is None and loop is not None and not loop.is_closed():
                prebuf = getattr(host, "_pre_connect_audio", None)
                if (
                    prebuf is not None
                    and not ptt_enabled
                    and not getattr(host, "_shutdown_requested", False)
                ):
                    level = _pcm_level(indata)
                    prebuf.append((indata.tobytes(), level))
                    try:
                        host.ui.set_audio_level(level)
                    except Exception:
                        pass
            return

        data = indata.tobytes()
        try:
            loop.call_soon_threadsafe(
                JarvisLive._enqueue_if_current_queue,
                host,
                expected_queue,
                {"data": data, "mime_type": "audio/pcm"},
                enqueue_fn,
                ptt_generation,
            )
        except RuntimeError:
            # Event loop closed concurrently during shutdown.
            return

        try:
            host.ui.set_audio_level(_pcm_level(indata))
        except Exception:
            pass

    def _build_mic_supervisor(self, target: Any = None, **overrides: Any) -> MicrophoneSupervisor:
        host = self if target is None else target
        enqueue_fn = getattr(host, "_enqueue_realtime_audio", None)
        if enqueue_fn is None:

            def enqueue_fn(payload: dict) -> None:
                JarvisLive._enqueue_realtime_audio(host, payload)

        def _on_frame(indata: Any, loop: asyncio.AbstractEventLoop | None) -> None:
            JarvisLive._handle_mic_frame(host, indata, loop, enqueue_fn=enqueue_fn)

        return MicrophoneSupervisor(
            sample_rate=SEND_SAMPLE_RATE,
            channels=CHANNELS,
            blocksize=MIC_BLOCKSIZE,
            sd_getter=lambda: _sd(),
            input_device_getter=lambda: get_input_device(),
            device_resolver=lambda name, kind: audio_devices.resolve(name, kind),
            device_refresher=lambda kind: audio_devices.list_devices(kind, refresh=True),
            device_probe_deferred=lambda value: value is audio_devices.INPUT_PROBE_DEFERRED,
            device_probe_waiter=audio_devices.wait_for_manual_input_test,
            probe_guard_getter=lambda: audio_devices.input_probe_guard(),
            on_frame=_on_frame,
            notify=lambda msg: host.ui.write_log(msg),
            on_unreleased_stream=audio_devices.mark_unreleased_stream,
            audio_log=getattr(host, "_audio_log", None),
            audio_rate_log=getattr(host, "_audio_rate_log", None),
            **overrides,
        )

    def _flush_pre_connect_audio(self) -> int:
        """Forward recently buffered pre-connect speech frames once out_queue opens."""
        prebuf = getattr(self, "_pre_connect_audio", None)
        if prebuf is None:
            return 0
        items: list[tuple[bytes, float]] = []
        while True:
            try:
                items.append(prebuf.popleft())
            except IndexError:
                break
        if not items or self._is_asleep() or getattr(self, "_ptt_enabled", False) or getattr(self.ui, "muted", False):
            return 0
        # Only flush if the user actually spoke (above room noise floor).
        speech_idx = next((i for i, (_b, lv) in enumerate(items) if lv >= 0.04), None)
        if speech_idx is None:
            return 0
        start_idx = max(0, speech_idx - 5)  # ~320 ms lead-in padding
        sent = 0
        for data, _lv in items[start_idx:]:
            if self._enqueue_realtime_audio({"data": data, "mime_type": "audio/pcm"}):
                sent += 1
        return sent

    async def _listen_audio(self):
        print("[JARVIS] 🎤 Mic started")
        sup = getattr(self, "_mic_supervisor", None)
        if sup is None:
            sup = JarvisLive._build_mic_supervisor(self, target=self)
            self._mic_supervisor = sup
        if not getattr(self, "_probe_check_registered", False):
            audio_devices.set_input_active_probe_check(sup.is_capture_busy)
            self._probe_check_registered = True
        await sup.run()

    async def _flush_pending_vision(self) -> bool:
        """Send a captured frame immediately after its tool response.

        The frame is already in hand by the time `screen_process` returns — the
        capture happened inside the tool call. The old flow still made the model
        speak a turn first and only injected the image on that turn's
        turn_complete, which cost a whole extra round trip AND produced two
        spoken answers: one improvised without the picture, then the real one.
        Sending it here means the model has the tool result and the image before
        it generates anything, so the user gets one answer, sooner.
        """
        if not (self._pending_vision and self.session):
            return False

        import base64 as _b64
        img_b, mime_t, question, angle = self._pending_vision
        self._pending_vision = None
        b64 = _b64.b64encode(img_b).decode("ascii")
        print(f"[Vision] 📤 {len(img_b):,} bytes (angle={angle}) → main session")

        # Label the source. Without it the image arrives carrying nothing but
        # the user's own sentence, and a screenshot of this app — which has a
        # face in the middle of it — got read as a photo of the user. What the
        # label *means* is explained once, in the generated [SELF] block.
        src = ("[IMAGE SOURCE: WEBCAM]" if angle == "camera"
               else "[IMAGE SOURCE: SCREEN CAPTURE]")
        await self.session.send_client_content(
            turns={"role": "user", "parts": [
                {"inline_data": {"mime_type": mime_t, "data": b64}},
                {"text": f"{src}\n\n{question}"},
            ]},
            turn_complete=True,
        )

        if self._vision_cam_active:
            # Camera: stay busy until JARVIS has finished speaking the answer,
            # then close the preview.
            self._vision_cam_active    = False
            self._vision_close_pending = True
        else:
            self._vision_busy = False
        return True

    async def _receive_audio(self):
        print("[JARVIS] 👂 Recv started")
        out_buf, in_buf = [], []

        try:
            while True:
                async for response in self.session.receive():
                    # Anything at all from the server proves the return path is
                    # alive, so the stall clock stops here rather than in any of
                    # the branches below — a tool call, a transcript or a bare
                    # keepalive all count.
                    self._clear_stall()

                    # ── Session resumption ───────────────────────────────────
                    # The server sends this periodically. `resumable` goes false
                    # while a turn is mid-flight — replaying a handle from that
                    # moment is what the flag exists to prevent — so only
                    # resumable handles are kept. This is three lines and it is
                    # the entire fix for "every reconnect forgets everything".
                    _sru = getattr(response, "session_resumption_update", None)
                    if _sru is not None:
                        if getattr(_sru, "resumable", False) and getattr(_sru, "new_handle", None):
                            if self._resume_handle is None:
                                print("[JARVIS] 🔗 Session resumption armed")
                            self._resume_handle = _sru.new_handle

                    if response.data:
                        if self._interrupted or _ag_voice.is_active():
                            pass  # discard: interrupted or Antigravity native mic active
                        else:
                            if self._turn_done_event and self._turn_done_event.is_set():
                                self._turn_done_event.clear()
                            # Split into ~50 ms chunks so interrupt() stops audio within 50 ms
                            # (24000 Hz × 2 bytes/sample × 0.05 s = 2400 bytes per slice)
                            _audio_data = response.data
                            _SLICE = 2400
                            sd_mod = _sd()
                            if sd_mod is not None and hasattr(sd_mod, "RawOutputStream"):
                                for _i in range(0, len(_audio_data), _SLICE):
                                    self._enqueue_audio_in(_audio_data[_i : _i + _SLICE])

                    if response.server_content:
                        sc = response.server_content

                        if getattr(sc, "interrupted", False):
                            if not self._interrupted:
                                self.interrupt()
                            # Server-side interruption ends the old turn immediately;
                            # clear _interrupted so the new response audio plays.
                            self._interrupted = False
                            self._tail_until = 0.0
                            out_buf = []
                            self._visemes.reset()

                        if sc.output_transcription and sc.output_transcription.text:
                            txt = _clean_transcript(sc.output_transcription.text)
                            # A turn that involves a tool call passes through
                            # several turn_completes, and the API re-sends the
                            # tail of the transcript across them. Comparing only
                            # against the previous chunk missed that — once
                            # out_buf had been flushed and emptied, the repeat
                            # sailed straight back in, which logged the answer
                            # twice AND made the avatar mouth it twice.
                            if not _ag_voice.is_active() and txt and not _is_repeat_chunk(txt, out_buf):
                                out_buf.append(txt)
                                # Hand the words to the mouth as they arrive, so
                                # the avatar can form the consonants the audio
                                # alone cannot show. Pure string work — it adds
                                # nothing measurable to the response path.
                                self._visemes.feed_text(txt)

                        if sc.input_transcription and sc.input_transcription.text:
                            txt = _clean_transcript(sc.input_transcription.text)
                            if txt:
                                if _ag_voice.is_active():
                                    cmd, v_gen = _ag_voice.feed_transcript_chunk(
                                        txt, getattr(self, "_asst_name", "Jarvis")
                                    )
                                    if cmd == "finish":
                                        rlog = getattr(self, "_rlog", None)
                                        if rlog is not None:
                                            rlog.info(
                                                f"Antigravity voice stop phrase matched (gen={v_gen})"
                                            )
                                        from plugins import antigravity as _ag_plugin

                                        _ag_plugin.finish_voice_prompt_async(
                                            self.ui, expected_gen=v_gen
                                        )
                                    elif cmd == "cancel":
                                        rlog = getattr(self, "_rlog", None)
                                        if rlog is not None:
                                            rlog.info(
                                                f"Antigravity voice cancel phrase matched (gen={v_gen})"
                                            )
                                        from plugins import antigravity as _ag_plugin

                                        _ag_plugin.cancel_voice_prompt_async(
                                            self.ui, expected_gen=v_gen
                                        )
                                    self._note_user_speech()
                                else:
                                    if _ag_voice.is_submit_pending():
                                        verdict, s_gen, _s_target = (
                                            _ag_voice.evaluate_pending_submit_chunk(txt)
                                        )
                                        if verdict == "confirm":
                                            from plugins import antigravity as _ag_plugin

                                            _ag_plugin.execute_confirmed_submit_async(
                                                self.ui, expected_gen=s_gen
                                            )
                                        elif verdict == "cancel":
                                            _ag_voice.clear_pending_submit()
                                            self.ui.write_log(
                                                "Antigravity: submit cancelled by voice."
                                            )
                                    elif _ag_voice.is_project_create_pending():
                                        verdict, p_gen, _p_name = (
                                            _ag_voice.evaluate_pending_project_create_chunk(txt)
                                        )
                                        if verdict == "confirm":
                                            from plugins import antigravity as _ag_plugin

                                            _ag_plugin.execute_confirmed_project_create_async(
                                                self.ui, expected_gen=p_gen
                                            )
                                        elif verdict == "cancel":
                                            _ag_voice.clear_pending_project_create()
                                            self.ui.write_log(
                                                "Antigravity: project creation cancelled by voice."
                                            )
                                    elif _file_confirm.is_pending():
                                        verdict, f_gen = _file_confirm.evaluate_chunk(txt)
                                        if verdict == "confirm":
                                            from actions import file_controller as _fc

                                            _fc.execute_confirmed_file_op_async(
                                                self.ui, expected_gen=f_gen
                                            )
                                        elif verdict == "cancel":
                                            _file_confirm.clear_pending()
                                            self.ui.write_log(
                                                "File: operation cancelled by voice."
                                            )
                                    in_buf.append(txt)
                                    self._note_user_speech()

                        if sc.turn_complete:
                            if self._turn_done_event:
                                self._turn_done_event.set()

                            # If this turn_complete ends an interrupted response, clear the
                            # flag and skip all further processing for that turn.
                            if self._interrupted:
                                self._interrupted = False
                                in_buf  = []
                                out_buf = []
                                self._visemes.reset()
                                continue

                            full_in = " ".join(in_buf).strip()
                            if full_in:
                                self._last_out_logged = ""   # new exchange
                                self.ui.write_log(f"You: {full_in}")
                                self._session_log.append(f"User: {full_in}")
                                if self._dashboard:
                                    asyncio.create_task(self._dashboard.broadcast({
                                        "type": "log", "speaker": "user",
                                        "text": full_in,
                                        "ts": datetime.now().isoformat(),
                                    }))
                            in_buf = []

                            full_out = " ".join(out_buf).strip()
                            # Second line of defence: even if a repeat slips
                            # into a *fresh* buffer after a flush, never log the
                            # same answer (or a tail of it) twice in a row.
                            if full_out and len(full_out) >= _REPEAT_MIN and self._last_out_logged:
                                if full_out in self._last_out_logged:
                                    full_out = ""
                            if full_out:
                                self._last_out_logged = full_out
                                self.ui.write_log(f"{self._asst_name}: {full_out}")
                                self._session_log.append(f"{self._asst_name}: {full_out}")
                                if self._dashboard:
                                    asyncio.create_task(self._dashboard.broadcast({
                                        "type": "log", "speaker": "jarvis",
                                        "text": full_out,
                                        "ts": datetime.now().isoformat(),
                                    }))
                            out_buf = []

                            if getattr(self, "_shutdown_requested", False):
                                continue

                            if self._vision_close_pending:
                                # This turn_complete IS the vision answer — close camera + release busy flag
                                self._vision_close_pending = False
                                self._vision_busy = False
                                async def _cam_close():
                                    await asyncio.sleep(2.0)
                                    self.ui.stop_camera_stream()
                                self._keep_task(asyncio.create_task(_cam_close()))

                    if response.tool_call:
                        fn_responses = []
                        for fc in response.tool_call.function_calls:
                            print(f"[JARVIS] 📞 {fc.name}")
                            fr = await self._execute_tool(fc)
                            fn_responses.append(fr)
                        await self.session.send_tool_response(
                            function_responses=fn_responses
                        )
                        await self._flush_pending_vision()
        except Exception as e:
            print(f"[JARVIS] ❌ Recv: {e}")
            traceback.print_exc()
            raise

    @staticmethod
    async def _await_executor_future(fut: asyncio.Future[Any], timeout: float = 3.0) -> bool:
        """Wait up to *timeout* seconds for an executor future, deferring CancelledError.

        Returns True once the worker thread has returned from the blocking driver
        call (even if it raised), or False if the driver is still blocked past
        *timeout*.
        """
        deadline = time.monotonic() + max(0.05, float(timeout))
        while not fut.done():
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                return fut.done()
            try:
                await asyncio.wait_for(asyncio.shield(fut), timeout=rem)
                return True
            except asyncio.CancelledError:
                continue
            except asyncio.TimeoutError:
                return fut.done()
            except Exception:
                return True
        return True

    async def _play_audio(self):
        print("[JARVIS] 🔊 Play started")

        sd_mod = _sd()
        if sd_mod is None or not hasattr(sd_mod, "RawOutputStream"):
            self._audio_log.warning("sounddevice unavailable; speaker output disabled")
            return

        _spk_name = get_output_device()
        _spk_dev  = await asyncio.to_thread(audio_devices.resolve, _spk_name, "output")
        _spk_source = "custom" if _spk_name else "system-default"
        self._audio_log.info(
            f"Initializing speaker stream (source={_spk_source}, "
            f"resolved={_spk_dev}, rate={RECEIVE_SAMPLE_RATE}, channels={CHANNELS})"
        )
        if _spk_dev is not None:
            print("[JARVIS] 🔊 Output device configured (custom selection)")

        def _open_spk(dev):
            st = sd_mod.RawOutputStream(
                samplerate=RECEIVE_SAMPLE_RATE,
                channels=CHANNELS,
                dtype="int16",
                blocksize=CHUNK_SIZE,
                device=dev,
            )
            try:
                if hasattr(st, "start"):
                    st.start()
            except Exception:
                if not audio_devices.close_stream_safely(st):
                    audio_devices.mark_unreleased_stream()
                raise
            return st

        def _open_with_fallback():
            with audio_devices.output_probe_guard():
                try:
                    return _open_spk(_spk_dev), None
                except Exception as _e:
                    if _spk_dev is None:
                        raise
                    return None, _e

        loop = asyncio.get_running_loop()

        async def _close_stream_bounded(stream):
            """Close a stream on a worker, without blocking the asyncio loop."""
            if stream is None:
                return

            def _close():
                with audio_devices.output_probe_guard():
                    return audio_devices.close_stream_safely(stream)

            finished = threading.Event()

            def _fallback_close():
                try:
                    if not _close():
                        audio_devices.mark_unreleased_stream()
                except Exception as exc:
                    self._audio_log.exception_safe(
                        "Cancelled speaker stream cleanup failed", exc
                    )
                    audio_devices.mark_unreleased_stream()
                finally:
                    finished.set()

            try:
                close_fut = loop.run_in_executor(None, _close)
            except RuntimeError:
                # The default executor may already be shutting down. A daemon
                # worker still keeps a wedged native close off the event loop.
                threading.Thread(
                    target=_fallback_close,
                    name="openagent-audio-close",
                    daemon=True,
                ).start()
                deadline = time.monotonic() + 3.0
                while not finished.is_set() and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                if not finished.is_set():
                    audio_devices.mark_unreleased_stream()
                return

            await_fut = getattr(self, "_await_executor_future", None)
            if callable(await_fut):
                completed = await await_fut(close_fut, timeout=3.0)
            else:
                completed = await JarvisLive._await_executor_future(close_fut, timeout=3.0)
            if completed:
                try:
                    closed = bool(close_fut.result())
                except Exception as exc:
                    self._audio_log.exception_safe("Cancelled speaker stream cleanup failed", exc)
                    closed = False
                if not closed:
                    audio_devices.mark_unreleased_stream()
            else:
                audio_devices.mark_unreleased_stream()

                def _on_late_close(done: asyncio.Future[Any]) -> None:
                    try:
                        if done.result():
                            audio_devices.release_unreleased_stream()
                    except Exception:
                        pass

                close_fut.add_done_callback(_on_late_close)

        def _schedule_stream_close(stream, *, release_unreleased=False):
            """Own a late stream close on a worker, even during executor shutdown."""
            if stream is None:
                return
            finished = threading.Event()

            def _close_late():
                try:
                    with audio_devices.output_probe_guard():
                        closed = audio_devices.close_stream_safely(stream)
                    if release_unreleased and closed:
                        audio_devices.release_unreleased_stream()
                    elif not closed and not release_unreleased:
                        audio_devices.mark_unreleased_stream()
                except Exception as exc:
                    self._audio_log.exception_safe("Late speaker stream cleanup failed", exc)
                    if not release_unreleased:
                        audio_devices.mark_unreleased_stream()
                finally:
                    finished.set()

            try:
                loop.run_in_executor(None, _close_late)
            except RuntimeError:
                threading.Thread(
                    target=_close_late,
                    name="openagent-late-audio-close",
                    daemon=True,
                ).start()

            def _watch_close():
                if not finished.wait(3.0) and not release_unreleased:
                    audio_devices.mark_unreleased_stream()

            threading.Thread(
                target=_watch_close,
                name="openagent-audio-close-watchdog",
                daemon=True,
            ).start()

        def _own_late_open(open_future, extract_stream):
            """Attach cleanup ownership to a stream returned after cancellation."""
            def _on_open_done(done):
                try:
                    late_stream = extract_stream(done.result())
                except BaseException:
                    audio_devices.release_unreleased_stream()
                    return
                if late_stream is not None:
                    _schedule_stream_close(late_stream, release_unreleased=True)
                else:
                    audio_devices.release_unreleased_stream()

            open_future.add_done_callback(_on_open_done)

        open_fut = loop.run_in_executor(None, _open_with_fallback)
        stream = None
        write_fut: asyncio.Future[Any] | None = None
        write_stream_reserved = False

        try:
            stream, open_err = await asyncio.shield(open_fut)
        except asyncio.CancelledError:
            if await self._await_executor_future(open_fut, timeout=3.0):
                try:
                    maybe_stream, _ = open_fut.result()
                    if maybe_stream is not None:
                        await _close_stream_bounded(maybe_stream)
                except Exception:
                    pass
            else:
                audio_devices.mark_unreleased_stream()
                _own_late_open(open_fut, lambda result: result[0])
            raise
        except Exception as _e:
            self._audio_log.exception_safe("Default speaker open failed", _e)
            raise

        if open_err is not None and stream is None:
            # A chosen output that the host API accepts by name but refuses to
            # open (exclusive mode, wrong sample rate, device asleep) must not
            # cost the user their voice. Fall back to the default and say so.
            _e = open_err
            print("[JARVIS] ⚠️  Configured output device failed — using system default")
            self._audio_log.exception_safe(
                "Configured custom speaker failed; falling back to system default", _e,
                level=logging.WARNING,
            )
            self.ui.write_log("SYS: Configured speaker unavailable — using system default.")
            def _open_default():
                with audio_devices.output_probe_guard():
                    return _open_spk(None)

            open_def_fut = loop.run_in_executor(None, _open_default)
            try:
                stream = await asyncio.shield(open_def_fut)
            except asyncio.CancelledError:
                if await self._await_executor_future(open_def_fut, timeout=3.0):
                    try:
                        maybe_stream = open_def_fut.result()
                        if maybe_stream is not None:
                            await _close_stream_bounded(maybe_stream)
                    except Exception:
                        pass
                else:
                    audio_devices.mark_unreleased_stream()
                    _own_late_open(open_def_fut, lambda result: result)
                raise
            except Exception as _e2:
                self._audio_log.exception_safe("Default speaker open failed", _e2)
                raise

        # Ask the device how far behind the speakers actually are, rather than
        # assuming. This is what the echo tail is sized from, so a machine with a
        # large audio buffer gets a correspondingly longer guard — and one with a
        # tiny buffer is not penalised with a delay it does not need.
        try:
            lat = float(getattr(stream, "latency", 0.0) or 0.0)
            if 0.0 < lat < 1.0:
                self._out_latency = lat
            print(f"[JARVIS] 🔊 Output latency {self._out_latency*1000:.0f} ms "
                  f"→ echo tail {(self._out_latency + _TAIL_MARGIN)*1000:.0f} ms")
        except Exception:
            pass

        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        self.audio_in_queue.get(),
                        timeout=0.1
                    )
                except asyncio.TimeoutError:
                    if (
                        self._turn_done_event
                        and self._turn_done_event.is_set()
                        and self.audio_in_queue.empty()
                    ):
                        self.set_speaking(False)
                        self._turn_done_event.clear()
                    continue

                is_asleep_fn = getattr(self, "_is_asleep", None)
                if is_asleep_fn() if callable(is_asleep_fn) else JarvisLive._is_asleep(self):
                    continue

                self.set_speaking(True)

                # Batch all immediately-available chunks into one write to reduce
                # thread-pool round-trips (was one asyncio.to_thread per 50ms slice).
                # Cap at ~200 ms so interrupt() still stops audio within ~200 ms.
                batch = bytearray(chunk)
                while len(batch) < 9600:   # 9600 bytes ≈ 200 ms at 24 kHz / 16-bit mono
                    try:
                        batch.extend(self.audio_in_queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break

                # Drive the HUD waveform and the avatar's mouth from JARVIS's
                # own voice. The batch is up to 200 ms long, so we hand over a
                # *schedule* of 20 ms viseme frames instead of a single averaged
                # level and let the HUD play it out in step with the audio.
                try:
                    np_mod = _np()
                    pcm = np_mod.frombuffer(bytes(batch), dtype=np_mod.int16)
                    hop = _VIS_HOP / RECEIVE_SAMPLE_RATE
                    frames = _pcm_visemes(pcm, sr=RECEIVE_SAMPLE_RATE)
                    # When does this batch become audible? The stream was
                    # started at launch and its callback has been pulling
                    # silence ever since, so the first bytes of a reply reach
                    # the speaker about one callback period later — NOT one
                    # buffer later. `stream.latency` reports the buffer's
                    # capacity, which is how much can be queued ahead, and on
                    # Windows that is commonly 300-500 ms. Anchoring on it put
                    # the entire schedule a buffer late; that is the half second
                    # of lag, and it grew with whatever the device reported.
                    #
                    # After the anchor nothing needs measuring: the device
                    # consumes at exactly realtime, so each batch sounds one
                    # batch-duration after the one before it. The cursor is
                    # re-anchored only when it leaves the range physically
                    # possible — behind `now` means the device drained and this
                    # batch starts a fresh stretch of speech, while further
                    # ahead than the buffer can hold means it has drifted.
                    now = time.time()
                    horizon = self._out_latency + _CURSOR_SLACK
                    if not (now <= self._play_cursor <= now + horizon):
                        self._play_cursor = now + _FIRST_SOUND
                    at = self._play_cursor
                    # Advance by the batch's own duration whether or not it
                    # yielded frames, so a block too short to analyse cannot
                    # shift everything after it out of step with the audio.
                    self._play_cursor += pcm.size / RECEIVE_SAMPLE_RATE
                    if frames:
                        frames = self._visemes.frames(frames, hop)
                        self.ui.push_visemes(frames, hop, at)
                        # Barge-in needs to know what we are playing, not just
                        # how loud: the guard subtracts this from the microphone.
                        self._out_level = max(f[0] for f in frames)
                        self._echo.note_output(pcm, RECEIVE_SAMPLE_RATE,
                                               self._out_level)
                    else:
                        lvl = _pcm_level(pcm)
                        self.ui.set_audio_level(lvl)
                        self._out_level = lvl
                        self._echo.note_output(pcm, RECEIVE_SAMPLE_RATE, lvl)
                except Exception:
                    pass

                payload = bytes(batch)
                dash = getattr(self, "_dashboard", None)
                if dash is not None and getattr(dash, "has_voice_client", False):
                    await dash.send_voice_audio(payload)
                    continue
                try:
                    write_fut = loop.run_in_executor(None, stream.write, payload)
                    if not write_stream_reserved:
                        # Reserve ownership before yielding: shutdown must not
                        # terminate PortAudio while this worker may own a stream.
                        audio_devices.mark_unreleased_stream()
                        write_stream_reserved = True
                except RuntimeError:
                    write_fut = None
                    break   # executor shutting down — exit cleanly
                try:
                    await asyncio.shield(write_fut)
                    write_fut = None
                except asyncio.CancelledError:
                    raise
                except RuntimeError:
                    # Keep the completed future so finalization can verify the
                    # worker has returned before closing its stream.
                    break
        except asyncio.CancelledError:
            self._audio_log.info("Speaker playback task cancelled")
            raise
        except Exception as e:
            print(f"[JARVIS] ❌ Play: {e}")
            self._audio_log.exception_safe("Speaker playback failed", e)
            raise
        finally:
            self.set_speaking(False)
            # Never call Pa_StopStream / Pa_CloseStream while another thread is
            # still inside Pa_WriteStream (causes native 0xC0000005 on Windows).
            safe_to_close = True
            if write_fut is not None and not write_fut.done():
                safe_to_close = await self._await_executor_future(write_fut, timeout=3.0)
                if safe_to_close:
                    try:
                        write_fut.result()
                    except Exception:
                        pass
            if not safe_to_close:
                self._audio_log.warning(
                    "Speaker write did not return before close deadline; "
                    "transferring stream cleanup until the driver write completes"
                )
                if stream is not None and write_fut is not None:
                    late_stream = stream
                    release_reservation = write_stream_reserved
                    write_fut.add_done_callback(
                        lambda _done: _schedule_stream_close(
                            late_stream, release_unreleased=release_reservation
                        )
                    )
                    stream = None
                    write_stream_reserved = False
            elif stream is not None:
                def _close_spk() -> bool:
                    with audio_devices.output_probe_guard():
                        return audio_devices.close_stream_safely(stream)

                try:
                    close_fut = loop.run_in_executor(None, _close_spk)
                    if await self._await_executor_future(close_fut, timeout=3.0):
                        try:
                            closed = bool(close_fut.result())
                        except Exception:
                            closed = False
                        if closed and write_stream_reserved:
                            audio_devices.release_unreleased_stream()
                            write_stream_reserved = False
                        elif not closed:
                            if not write_stream_reserved:
                                audio_devices.mark_unreleased_stream()
                            self._audio_log.warning("Speaker stream cleanup did not complete cleanly")
                    else:
                        self._audio_log.warning("Speaker stream close timed out in driver")
                        if not write_stream_reserved:
                            audio_devices.mark_unreleased_stream()
                        release_reservation = True
                        def _release_after_close(done) -> None:
                            try:
                                if done.result():
                                    if release_reservation:
                                        audio_devices.release_unreleased_stream()
                                elif not release_reservation:
                                    audio_devices.mark_unreleased_stream()
                            except Exception:
                                if not release_reservation:
                                    audio_devices.mark_unreleased_stream()
                        close_fut.add_done_callback(_release_after_close)
                        write_stream_reserved = False
                except RuntimeError:
                    _schedule_stream_close(
                        stream, release_unreleased=write_stream_reserved
                    )
                    write_stream_reserved = False
                self._audio_log.info("Speaker stream close scheduled")

    # ── Morning briefing ────────────────────────────────────────────────────────

    async def _send_startup_briefing(self, options: dict | None = None) -> None:
        """
        Two-phase briefing optimized for speed:
          Phase 1 — instant greeting (no tools) → speech starts in <1s
          Phase 2 — news pre-fetched in a background thread while Phase 1 plays,
                    delivered as ready text (no Gemini tool-call round-trip) and
                    shown on the UI content panel. Waits for turn_complete event
                    instead of a fixed sleep so there is no unnecessary gap.
        """
        memory   = load_memory()
        identity = memory.get("identity", {})

        def _val(k: str) -> str:
            e = identity.get(k, {})
            return (e.get("value", "") if isinstance(e, dict) else str(e)).strip()

        lang = _val("language")
        name = _val("name")
        time_str = datetime.now().strftime("%H:%M")

        # What the briefing covers is the routine's to say (core/routines): the
        # news and its topic, and anything the user added to it. No options is
        # the briefing as it always was.
        options   = options or {}
        want_news = options.get("news", True) is not False
        topic     = str(options.get("news_topic") or "").strip() or "top world news today"
        extra     = str(options.get("extra") or "").strip()

        # Start fetching news immediately — runs in parallel while phase 1 plays
        loop = asyncio.get_event_loop()
        news_future = (loop.run_in_executor(None, _fetch_news_sync, topic)
                       if want_news else None)

        await asyncio.sleep(0.3)
        if not self.session:
            return

        # ── Phase 1: instant greeting ─────────────────────────────────────────
        # The briefing fires before the user has said anything, so the
        # remembered language is the only signal there is. It is a starting
        # point, not a setting: the moment they reply, their language wins.
        lang_clause = (f" Speak this greeting in {lang}, then follow the "
                       f"user's own language from their first reply onward."
                       if lang else "")
        name_clause = f" Address the user as {name}." if name else ""

        # Inject last session context if available — pop removes it so it's never repeated
        last = await asyncio.to_thread(pop_last_session)
        session_clause = ""
        if last:
            try:
                _delta = (datetime.now() - datetime.strptime(last["date"], "%Y-%m-%d")).days
                _when  = "earlier today" if _delta == 0 else ("yesterday" if _delta == 1 else f"{_delta} days ago")
            except Exception:
                _when = "last time"
            session_clause = (
                f" Also briefly and naturally mention that {_when}: {last['summary']}"
            )

        p1 = (
            f"Greet the user warmly, mention it is {time_str}"
            f"{', and say you are fetching the news now' if want_news else ''}.{session_clause} "
            f"Keep it to 2 short sentences max. Do not call any tools.{lang_clause}{name_clause}"
        )

        # Clear the turn-done event so we can wait for Phase 1 to finish
        if self._turn_done_event:
            self._turn_done_event.clear()

        await self.session.send_client_content(
            turns={"role": "user", "parts": [{"text": p1}]},
            turn_complete=True,
        )
        print("[JARVIS] Briefing phase 1 (greeting) sent.")
        if not want_news and not extra:
            return

        # ── Phase 2: fire as soon as Phase 1 audio is done ───────────────────
        async def _deliver_news():
            try:
                lang_str = (f" Speak in {lang} unless the user has since "
                            f"spoken another language, in which case use theirs."
                            if lang else "")

                # Wait for news fetch (already running) and Phase 1 turn-complete
                # in parallel — whichever takes longer determines the wait time
                news_done   = asyncio.wrap_future(news_future) if news_future else None
                turn_waited = False
                if self._turn_done_event:
                    try:
                        await asyncio.wait_for(self._turn_done_event.wait(), timeout=6.0)
                        turn_waited = True
                    except asyncio.TimeoutError:
                        pass

                # Extra buffer: turn_complete fires when Gemini finishes *generating*
                # Phase 1, but audio may still be playing.  Waiting a beat here
                # prevents Phase 2 audio from arriving while Phase 1 is mid-sentence
                # (which sounds like a "repeated first response" to the user).
                if turn_waited:
                    await asyncio.sleep(0.8)
                else:
                    await asyncio.sleep(1.0)

                news_text = ""
                if news_done is not None:
                    try:
                        news_text = await asyncio.wait_for(news_done, timeout=8.0)
                    except Exception as e:
                        self.ui.write_log(f"SYS: News fetch timed out/failed: {e!r}")
                        news_text = ""

                if not self.session:
                    return

                extra_clause = (f"\n\nThen also do this, which the user asked to be part of "
                                f"their briefing: {extra} — you may use tools for it."
                                if extra else "")
                no_tools = "" if extra else " Do not call any tools."

                failed = (not news_text) or news_text.startswith(
                    ("No news found", "Search failed", "Please provide")
                )
                if not want_news:
                    p2 = (f"[BRIEFING] The user asked for this to be part of their briefing: "
                          f"{extra} — do it now, using tools if it needs them.{lang_str}")
                elif not failed:
                    # Show on UI content panel immediately
                    default_topic = topic == "top world news today"
                    self.ui.show_content("NEWS — top world news today" if default_topic else "NEWS",
                                         news_text)

                    p2 = (
                        f"[BRIEFING] Here are today's news headlines ({topic}):\n{news_text}\n\n"
                        "Pick ONE headline, summarise it in one sentence, then say the full list "
                        f"is displayed on screen.{no_tools}{extra_clause}{lang_str}"
                    )
                else:
                    self.ui.write_log(
                        f"SYS: News unavailable — backend returned: {news_text[:120]!r}"
                    )
                    p2 = (
                        "News headlines could not be fetched right now. "
                        f"Let the user know briefly.{extra_clause}{lang_str}"
                    )

                await self.session.send_client_content(
                    turns={"role": "user", "parts": [{"text": p2}]},
                    turn_complete=True,
                )
                print("[JARVIS] Briefing phase 2 (news) sent.")
            except Exception as e:
                print(f"[Briefing] Phase 2 error: {e}")
                print(f"[JARVIS] Briefing phase 2 failed: {e}")
                self.ui.write_log("SYS: Could not fetch the news for the briefing.")

        self._keep_task(asyncio.create_task(_deliver_news()))

    # ── Session memory ──────────────────────────────────────────────────────────

    async def _save_session_summary(self) -> None:
        """Summarise the current session in 1-2 sentences and save to long_term.json."""
        log = self._session_log
        if len(log) < 3:          # need at least one exchange to be worth saving
            return
        self._session_log = []    # reset immediately so the next session starts clean

        memory = load_memory()
        lang_entry = memory.get("identity", {}).get("language", {})
        lang = (lang_entry.get("value", "") if isinstance(lang_entry, dict) else str(lang_entry)).strip()
        lang = lang or "English"

        convo = "\n".join(log[-40:])   # cap at last 40 turns to stay within token budget
        prompt = (
            f"Summarize this conversation in 1-2 sentences in {lang}. "
            "Focus on what the user accomplished or discussed. "
            "Output ONLY the summary text, nothing else:\n\n" + convo
        )
        try:
            from core import gemini
            summary = await asyncio.to_thread(
                gemini.text, prompt, gemini.SMART, None, 30_000,
            )
            if summary:
                save_session_summary(summary, lang)
        except Exception as e:
            print(f"[Memory] ⚠️ Session summary failed: {e}")

    # ── System monitor ──────────────────────────────────────────────────────────

    async def _run_system_monitor(self) -> None:
        """Background task: voice alerts when metrics exceed thresholds."""
        while True:
            await asyncio.sleep(10)
            alert = await asyncio.to_thread(self._sys_monitor.check)
            if not alert or not self.session or self._is_asleep():
                continue
            # Don't interrupt an active conversation
            with self._lock_ctx("_speaking_lock"):
                speaking = self._is_speaking
            with self._lock_ctx("_wake_lock"):
                last_speech = self._last_user_speech
            if speaking or (time.monotonic() - last_speech) < 10:
                continue
            if self._is_asleep():
                continue
            try:
                await self.session.send_client_content(
                    turns={"role": "user", "parts": [{"text": alert}]},
                    turn_complete=True,
                )
            except Exception as e:
                print(f"[Monitor] ⚠️ Could not send alert: {e}")

    # ── Background monitor ──────────────────────────────────────────────────────

    async def _run_background_monitor(self) -> None:
        """Check user-configured topics once per day; speak alerts when new headlines appear."""
        await asyncio.sleep(300)          # wait 5 min after startup before first check
        while True:
            if self.session and not self._is_asleep():
                # Don't interrupt if user spoke recently or JARVIS is mid-sentence
                with self._lock_ctx("_speaking_lock"):
                    speaking = self._is_speaking
                with self._lock_ctx("_wake_lock"):
                    last_speech = self._last_user_speech
                recent_speech = (time.monotonic() - last_speech) < 30
                if not speaking and not recent_speech:
                    try:
                        alerts = await asyncio.to_thread(monitor_check_all)
                        memory = load_memory()
                        lang_e = memory.get("identity", {}).get("language", {})
                        lang   = (lang_e.get("value", "") if isinstance(lang_e, dict) else str(lang_e)).strip() or "English"
                        for alert in alerts:
                            if not self.session or self._is_asleep():
                                break
                            msg = (
                                f"{alert}\n\n"
                                f"Inform the user about this development naturally in {lang}. "
                                "One brief sentence only."
                            )
                            await self.session.send_client_content(
                                turns={"role": "user", "parts": [{"text": msg}]},
                                turn_complete=True,
                            )
                            print("[JARVIS] Monitor alert sent.")
                            await asyncio.sleep(6)   # gap between consecutive alerts
                    except Exception as e:
                        print(f"[Monitor] ⚠️ Background check error: {e}")
            await asyncio.sleep(1800)     # check every 30 minutes

    # ── Proactive mode ──────────────────────────────────────────────────────────

    async def _run_proactive_mode(self) -> None:
        """
        Background task: periodically checks if the user has been silent long enough,
        then hands time + memory context to Gemini so it can decide what (if anything)
        to say proactively. No hardcoded rules — Gemini makes the call.
        """
        while True:
            await asyncio.sleep(60)   # evaluate once per minute

            if not self.session or self._is_asleep():
                continue

            with self._lock_ctx("_speaking_lock"):
                speaking = self._is_speaking
            if speaking:
                continue

            with self._lock_ctx("_wake_lock"):
                last_speech = self._last_user_speech
            if not self._proactive.should_trigger(last_speech):
                continue

            self._proactive.mark_triggered()

            try:
                memory       = await asyncio.to_thread(load_memory)
                monitors     = await asyncio.to_thread(list_monitors)
                if not self.session or self._is_asleep():
                    continue
                recent_turns = self._session_log[-8:] if self._session_log else []
                prompt = self._proactive.build_prompt(
                    memory       = memory,
                    monitors     = monitors or None,
                    recent_turns = recent_turns or None,
                )
                await self.session.send_client_content(
                    turns={"role": "user", "parts": [{"text": prompt}]},
                    turn_complete=True,
                )
                print("[JARVIS] Proactive check-in.")
            except Exception as e:
                print(f"[Proactive] ⚠️ {e}")

    # ── Phone audio relay ────────────────────────────────────────────────────────

    async def _relay_phone_audio(self) -> None:
        """Forward phone mic PCM chunks from dashboard queue into the Gemini Live session."""
        dashboard = self._dashboard
        if dashboard is None:
            return
        while True:
            try:
                chunk = await asyncio.wait_for(dashboard.get_phone_audio(), timeout=1.0)
            except asyncio.TimeoutError:
                # No audio for 1 s → phone mic inactive, give PC mic back
                self._phone_active = False
                continue
            self._phone_active = True   # phone is streaming — silence PC mic
            if not self.ui.muted:
                self._enqueue_realtime_audio(chunk)

    def _on_phone_connected(self) -> None:
        self.ui.write_log("SYS: Phone connected via Remote Dashboard.")
        self.ui.notify_phone_connected()

    # ── dashboard command relay ─────────────────────────────────────────────

    async def _process_dashboard_commands(self) -> None:
        while True:
            try:
                text = await asyncio.wait_for(
                    self._dashboard._command_queue.get(), timeout=0.5
                )
                if not text:
                    continue
                # Wait up to 8s for session to become ready after a wake
                for _ in range(80):
                    if self.session:
                        break
                    await asyncio.sleep(0.1)
                if self.session:
                    # A remote command is deliberate control and the phone user
                    # has no desktop WAKE button — so it wakes JARVIS if asleep.
                    if self._is_asleep():
                        self.wake(reason="remote command", require_enabled=True)
                    self._note_user_speech()
                    await self.session.send_client_content(
                        turns={"role": "user", "parts": [{"text": text}]},
                        turn_complete=True,
                    )
                    self.ui.write_log(f"[Web]: {text}")
                else:
                    print(f"[Dashboard] Dropped command (no session): {text}")
            except asyncio.TimeoutError:
                pass
            except Exception as e:
                print(f"[Dashboard] Command error: {e}")
                await asyncio.sleep(0.5)

    # ── main loop ───────────────────────────────────────────────────────────

    # ── Which engine holds the conversation ──────────────────────────────────
    # Everything in this section is inert on a default install: `_engine_mode()`
    # reads one key out of the config that is already loaded, gets "gemini", and
    # returns before the providers package is imported. Delete the folder and
    # the import below raises ImportError, which is caught and reported as
    # "providers are not installed" — the assistant then runs exactly as it did
    # before any of this existed.
    def _engine_mode(self) -> str:
        try:
            from memory.config_manager import get_provider_mode
            return get_provider_mode()
        except Exception:
            return "gemini"

    def _resolve_engine_caps(self):
        """What the chosen engine can do — or None for Gemini Live.

        Called BEFORE `_build_config()`, because the tool declarations depend on
        the answer. Building the providers here rather than later is deliberate:
        the registry caches them by configuration, so the objects made now are
        the same ones the engine gets a moment later, and a misconfiguration is
        reported while there is still a Gemini session to fall back to.
        """
        if self._engine_mode() != "pipeline":
            return None
        try:
            from memory.config_manager import get_pipeline, get_provider_config
            from providers import registry

            pipe = get_pipeline()
            llm_id = str(pipe.get("llm") or "").strip()
            if not llm_id:
                raise RuntimeError("no language model is chosen")
            missing = registry.missing_fields(llm_id, get_provider_config(llm_id))
            if missing:
                raise RuntimeError(f"{llm_id} needs: {', '.join(missing)}")
            llm = registry.build(llm_id, get_provider_config(llm_id))

            # Ask the model whether it can see, once, and remember the answer.
            #
            # This decides whether `screen_process` is declared at all, so it
            # has to be settled BEFORE the config is built. Leaving it to the
            # panel's TEST button meant that anybody who never pressed it ran a
            # vision model with its eyes switched off — silently, and for every
            # session. Measured once per model, in about a second, then read
            # from the settings for ever after.
            from memory.config_manager import save_provider_config
            ensure = getattr(llm, "ensure_vision_known", None)
            if ensure is not None:
                try:
                    seen = ensure(lambda v, _id=llm_id: save_provider_config(_id, v))
                    self.ui.write_log(
                        f"SYS: {llm_id} "
                        + ("can see images." if seen else "is text only."))
                except Exception as e:
                    print(f"[JARVIS] vision check skipped: {e}")

            caps = dict(getattr(llm, "caps", {}) or {})
            caps["audio_out"] = bool(str(pipe.get("tts") or "").strip())
            return caps
        except Exception as e:
            # A local engine that will not start must never mean no assistant.
            # Falling back to Live is the whole reason the ladder exists, and
            # the reason is said out loud rather than left in a console.
            # Said once per reason, not on every reconnect attempt.
            note = (f"SYS: local engine unavailable ({e}) — using Gemini Live."
                    if _gemini_usable() else f"SYS: local engine unavailable ({e}).")
            if note != getattr(self, "_engine_fail_said", ""):
                self._engine_fail_said = note
                self.ui.write_log(note)
            print(f"[JARVIS] Pipeline engine unavailable: {e}")
            return None

    def _take_prewarmed_client(self, api_key: str, api_ver: str):
        holder = getattr(self, "_prewarmed_client_holder", None)
        if not isinstance(holder, dict):
            return None
        ev = holder.pop("genai_client_ready", None)
        if isinstance(ev, threading.Event) and not ev.is_set():
            ev.wait(timeout=3.0)
        entry = holder.pop("genai_client", None)
        if (
            isinstance(entry, tuple)
            and len(entry) == 3
            and entry[0] == api_key
            and entry[1] == api_ver
        ):
            return entry[2]
        return None

    @asynccontextmanager
    async def _open_session(self, live_model: str, config):
        """The conversation, from whichever engine is configured.

        Both branches yield an object with the same four methods and the same
        event shapes, which is the entire contract — see providers/base.py. The
        Live branch is unchanged from what it has always been, down to the
        client being rebuilt on every reconnect.
        """
        if self._engine_caps is None:
            api_key = _get_api_key()
            runtime_log.register_secret(api_key)
            api_ver = "v1alpha" if self._enhanced_live else "v1beta"
            self._gemini_log.info(
                f"Opening Gemini Live session (model={live_model}, api_version={api_ver}, "
                f"resumed={self._resume_handle is not None})"
            )
            taker = getattr(self, "_take_prewarmed_client", None)
            prewarmed = await asyncio.to_thread(taker, api_key, api_ver) if callable(taker) else None
            client = prewarmed or _genai().Client(
                api_key=api_key,
                http_options={"api_version": api_ver},
            )
            async with client.aio.live.connect(model=live_model,
                                               config=config) as session:
                self._gemini_log.info(f"Gemini Live session established (model={live_model})")
                try:
                    yield session
                finally:
                    self._gemini_log.info(f"Gemini Live session closing (model={live_model})")
            return

        from memory.config_manager import get_pipeline, get_provider_config
        from providers import registry
        from providers.engine_pipeline import PipelineEngine

        pipe = get_pipeline()

        def part(slot):
            pid = str(pipe.get(slot) or "").strip()
            if not pid:
                return None
            # `log` so a provider can say what it is doing — downloading a
            # voice, loading a model — in the activity log rather than only on a
            # console the user may not be watching.
            cfg = dict(get_provider_config(pid))
            cfg["log"] = self.ui.write_log
            return registry.build(pid, cfg)

        engine = PipelineEngine(part("llm"), part("stt"), part("tts"),
                                config=config, log=self.ui.write_log)
        # Without push-to-talk nothing else knows when a sentence ended, so the
        # engine finds it in the audio. With push-to-talk the key release is the
        # signal and the detector stays out of the way.
        with self._lock_ctx("_ptt_lock"):
            engine.auto_turn = not self._ptt_enabled
        engine.on_speech_activity = self._note_user_speech
        self._engine = engine
        try:
            yield engine
        finally:
            self._engine = None
            await engine.close()

    async def _wait_backoff_or_shutdown(self, delay: float) -> bool:
        """Sleep up to `delay` seconds unless shutdown was signalled.

        Returns True if shutdown was signalled during the wait.
        """
        ev = getattr(self, "_shutdown_event", None)
        if ev is None:
            await asyncio.sleep(delay)
            return False
        if ev.is_set():
            return True
        if delay <= 0:
            return False
        try:
            await asyncio.wait_for(ev.wait(), timeout=delay)
            return True
        except asyncio.TimeoutError:
            return ev.is_set()

    def _attach_background_services(self) -> None:
        """Attach tasks, routines, and python/wake diagnostics off the critical startup path."""
        if getattr(self, "_services_attached", False):
            return
        self._services_attached = True
        try:
            from core.tasks import desktop as _tasks_desktop
            _tasks_desktop.attach(self.ui)
        except Exception as e:
            print(f"[Tasks] background tasks unavailable: {e}")
        try:
            from core.routines import desktop as _routines_desktop
            self._routines = _routines_desktop.attach(_routines_desktop.CallbackHost(
                ready=self._routine_ready,
                idle_seconds=lambda: time.monotonic() - self._last_user_speech,
                say=self._routine_say,
                prompt=self.plugin_say,
                builtin=self._routine_builtin,
                log=self.ui.write_log,
            ))
        except Exception as e:
            print(f"[Routines] unavailable, using the fixed schedules: {e}")
        try:
            diag = runtime_log.check_python_environment(
                wake_enabled=bool(getattr(self, "_wake_enabled", False)),
                wake_installed_fn=wake_is_installed,
                wake_ready_fn=wake_is_ready,
                project_root=BASE_DIR,
            )
            self._env_diag = diag
            if diag.get("warning"):
                self._rlog.warning(str(diag["warning"]))
                if getattr(self, "_wake_enabled", False):
                    self.ui.write_log(f"SYS: {diag['warning']}")
        except Exception:
            pass

    async def run(self):
        global LIVE_MODEL
        self._loop = asyncio.get_event_loop()
        self._run_task = asyncio.current_task()
        self._reconnect_event = asyncio.Event()
        self._shutdown_event = asyncio.Event()
        self._wrap_up_done_event = asyncio.Event()
        if getattr(self, "_shutdown_requested", False):
            self._shutdown_event.set()
        else:
            self._shutdown_pending_wrap = False

        # ── Wire the shared core services to the interface ───────────────────
        # The confirmation gate is useless without a way to ask, and a memory
        # trim is invisible without a way to say so. Both are bound once here
        # rather than passed down through every action signature.
        confirm_gate.bind(
            show = self.ui.show_confirm,
            hide = self.ui.hide_confirm,
            log  = self.ui.write_log,
        )
        set_trim_notifier(self.ui.write_log)

        # Tell the device picker the exact rates the streams open at, from the
        # constants that actually open them — so it can never list a device that
        # cannot be opened at them.
        audio_devices.configure(SEND_SAMPLE_RATE, RECEIVE_SAMPLE_RATE)

        # Enumerate audio devices off-thread. The settings drawer must never pay
        # for host-API enumeration on the Qt thread.
        prewarmed_prefetch = getattr(self, "_prewarmed_prefetch", None)
        if prewarmed_prefetch is not None:
            prefetch_done = prewarmed_prefetch
            input_ready = audio_devices.get_input_ready_event() or prefetch_done
        else:
            prefetch_done = audio_devices.prefetch()
            input_ready = (
                audio_devices.get_input_ready_event()
                if prefetch_done is getattr(audio_devices, "_last_prefetch_completed", None)
                else None
            ) or prefetch_done

        wake_enabled_init, _, _ = self._wake_snapshot()

        # Start wake-word detector in parallel with microphone/device readiness
        # so neither blocks the other at startup.
        self._sleep_boot_logged = False
        wake_task: asyncio.Task[bool] | None = None
        if wake_enabled_init:
            wake_task = asyncio.create_task(
                asyncio.to_thread(self._ensure_wake_detector),
                name="wake-detector-init",
            )

        # Independent microphone & sleep supervision: start BEFORE DashboardServer
        # import and wait only for input device readiness (not output probing).
        async def _listen_audio_after_device_probe() -> None:
            deadline = asyncio.get_running_loop().time() + 5.0
            warned = False
            while not input_ready.is_set():
                if self._shutdown_event.is_set():
                    return
                if asyncio.get_running_loop().time() >= deadline and not warned:
                    warned = True
                    self.ui.write_log(
                        "SYS: Audio device detection is taking longer than expected; "
                        "startup will continue and microphone capture will begin "
                        "when device detection finishes."
                    )
                await asyncio.sleep(0.05)
            if not self._shutdown_event.is_set():
                await self._listen_audio()

        self._mic_task = asyncio.create_task(
            _listen_audio_after_device_probe(), name="mic-supervisor"
        )
        self._sleep_watch_task = asyncio.create_task(self._run_sleep_watch(), name="sleep-watch")
        await asyncio.sleep(0)

        wake_ok_init = False
        if wake_task is not None:
            wake_ok_init = await wake_task
            if not wake_ok_init:
                self.ui.write_log(
                    "SYS: Wake word could not start — listening normally instead. "
                    "Turn WAKE WORD off and on in CONTROLS to set it up again.")
                with self._lock_ctx("_wake_lock"):
                    if not self._awake:
                        self._awake = True
                        self._wake_seq += 1
                        self._last_user_speech = time.monotonic()
                self._refresh_wake_ui_buttons()

        if wake_enabled_init and wake_ok_init:
            # Wait briefly for input device probe so the mic opens right as
            # SLEEPING and "Say 'Hey Jarvis'" appear on screen.
            probe_deadline = asyncio.get_running_loop().time() + 5.0
            while not input_ready.is_set() and not self._shutdown_event.is_set():
                if asyncio.get_running_loop().time() >= probe_deadline:
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0)
            if not self._shutdown_event.is_set() and self._sync_ui_state(
                log_msg=f"SYS: {self._asst_name} sleeping — Say 'Hey Jarvis' to wake me."
            ):
                self._sleep_boot_logged = True

        # Defer dashboard & background service attachment until after the first
        # Gemini Live session connects so fastapi/uvicorn/tasks never contend
        # with google.genai on Python's global import lock.
        self._dashboard_ready_event = asyncio.Event()

        async def _start_dashboard() -> None:
            try:
                def _build_dashboard():
                    from dashboard.server import DashboardServer
                    return DashboardServer()

                if "dashboard.server" in sys.modules:
                    dash = _build_dashboard()
                else:
                    dash = await asyncio.to_thread(_build_dashboard)
                if self._shutdown_event.is_set():
                    return
                self._dashboard = dash
                dash.set_connect_callback(self._on_phone_connected)
                dash.set_wake_callback(
                    lambda: (
                        self.wake(reason="remote dashboard", require_enabled=True),
                        self._note_user_speech(),
                    )
                )
                self._keep_task(asyncio.create_task(dash.serve()))
                # Runs for the whole lifetime, not just inside an active session
                self._keep_task(asyncio.create_task(self._process_dashboard_commands()))
            except Exception as e:
                print(f"[Dashboard] Disabled: {e}")
                self._dashboard = None
            finally:
                self._dashboard_ready_event.set()

        async def _relay_phone_audio_after_dashboard() -> None:
            await self._dashboard_ready_event.wait()
            if self._dashboard is not None:
                await self._relay_phone_audio()

        async def _start_fallback_schedules_after_services(tg: asyncio.TaskGroup) -> None:
            services_task = getattr(self, "_services_task", None)
            if services_task is not None:
                try:
                    await asyncio.shield(services_task)
                except Exception:
                    pass
            if self._routines is None:
                tg.create_task(self._run_background_monitor())
                tg.create_task(self._run_proactive_mode())

        self._post_connect_started = False
        if "dashboard.server" in sys.modules:
            self._post_connect_started = True
            self._services_task = self._keep_task(
                asyncio.create_task(
                    asyncio.to_thread(self._attach_background_services),
                    name="startup-services",
                )
            )
            self._keep_task(asyncio.create_task(_start_dashboard(), name="dashboard-startup"))
            await asyncio.sleep(0)

        try:
            while not self._shutdown_event.is_set():
                live_model = LIVE_MODEL
                _resumed_with = False
                try:
                    self._ensure_executor()
                    print("[JARVIS] Connecting...")
                    self._sync_ui_state(force_state="INITIALISING")
                    # Pick the rung to open the conversation on. A model resting
                    # off a quota limit is skipped; the name is published back to
                    # LIVE_MODEL so plugins follow whatever is actually in use.
                    LIVE_MODEL = _gemini.live_model()
                    live_model = LIVE_MODEL
                    print(f"[JARVIS] Live model: {live_model}")
                    enabled_snap, awake_snap, _ = self._wake_snapshot()
                    mode_str = "enabled" if enabled_snap else "disabled"
                    self._gemini_log.info(
                        f"Connecting session (model={live_model}, "
                        f"resumed={self._resume_handle is not None}, "
                        f"awake={awake_snap}, wake_mode={mode_str})"
                    )

                    _resumed_with = self._resume_handle is not None

                    # Decided BEFORE the config is built, because the tool
                    # declarations depend on what the engine can serve. On a default
                    # install this returns None in a few microseconds and nothing
                    # below behaves any differently.
                    self._engine_caps = self._resolve_engine_caps()
                    if self._engine_caps is None and not _gemini_usable():
                        # Nothing can hold the conversation: Gemini has no key (or the
                        # user chose not to use it) and no local engine is set up.
                        # Connecting anyway failed with a bare KeyError every few
                        # seconds and told nobody anything.
                        if not getattr(self, "_no_engine_said", False):
                            self._no_engine_said = True
                            self.ui.write_log(
                                "SYS: No Gemini key and no local engine set up yet — open ⚙ → "
                                "ENGINE & PROVIDERS and choose MY OWN SETUP, or add a Gemini key.")
                        self._sync_ui_state(force_state="SLEEPING")
                        if await self._wait_backoff_or_shutdown(5):
                            break
                        continue
                    self._no_engine_said = False
                    if "genai" not in globals():
                        await asyncio.to_thread(_load_lazy_dep, "genai")
                    config = self._build_config()

                    # The conversation itself. `_open_session` gives back a Gemini
                    # Live session or a local pipeline wearing the same interface —
                    # the Live branch still builds a fresh client on every reconnect
                    # to avoid stale HTTP state, and still asks for v1alpha when
                    # proactive audio is on.
                    async with (
                        self._open_session(live_model, config) as session,
                        asyncio.TaskGroup() as tg,
                    ):
                        # Every user turn arms the stall watchdog. Wrapping the
                        # session once covers all eleven send sites — and every one
                        # added later — where instrumenting them by hand would work
                        # until somebody adds the twelfth and it silently is not
                        # covered. The wrapper is per-session, so it goes away with
                        # the session it belongs to.
                        _orig_send = session.send_client_content

                        async def _send_and_arm(*a, **kw):
                            result = await _orig_send(*a, **kw)
                            self._arm_stall()
                            return result

                        session.send_client_content = _send_and_arm

                        self.session          = session
                        self._connected       = True
                        if getattr(self, "_pending_wake_greeting", False):
                            self._pending_wake_greeting = False
                            self._speak_wake_greeting()
                        self.audio_in_queue   = asyncio.Queue(maxsize=AUDIO_IN_QUEUE_MAXSIZE)
                        self.out_queue        = asyncio.Queue(maxsize=OUT_QUEUE_MAXSIZE)
                        self._out_queue_bytes = 0
                        self._flush_pre_connect_audio()
                        self._turn_done_event = asyncio.Event()
                        self._session_teardown_event = asyncio.Event()
                        self._realtime_send_lock = asyncio.Lock()
                        self._rx_deadline     = None

                        # Reset transient state that must not carry over from a previous session
                        self._pending_vision       = None
                        self._vision_cam_active    = False
                        self._vision_close_pending = False
                        self._vision_busy          = False
                        self._vision_last_time     = 0.0
                        self._interrupted          = False

                        print("[JARVIS] Connected.")
                        self._gemini_log.info(
                            f"Session connected (model={live_model}, resumed={_resumed_with})"
                        )
                        if _resumed_with:
                            # Say it plainly: the difference between "it reconnected"
                            # and "it reconnected and still knows what we were doing"
                            # is the whole point, and it is invisible otherwise.
                            self.ui.write_log("SYS: Reconnected — conversation restored.")

                        # Wake word: if enabled, preserve any wake transition that
                        # already occurred while disconnected; sleep only if still asleep.
                        wake_ok = False
                        enabled_conn, _, _ = self._wake_snapshot()
                        if enabled_conn:
                            # Off the event loop: the first model load takes seconds.
                            wake_ok = await asyncio.to_thread(self._ensure_wake_detector)
                            if not wake_ok:
                                self.ui.write_log(
                                    "SYS: Wake word could not start — listening normally instead. "
                                    "Turn WAKE WORD off and on in CONTROLS to set it up again.")
                        enabled_now, _, _ = self._wake_snapshot()
                        if enabled_now and not enabled_conn and not wake_ok:
                            wake_ok = await asyncio.to_thread(self._ensure_wake_detector)
                            if not wake_ok:
                                self.ui.write_log(
                                    "SYS: Wake word could not start — listening normally instead. "
                                    "Turn WAKE WORD off and on in CONTROLS to set it up again.")
                        with self._lock_ctx("_wake_lock"):
                            if self._wake_enabled and wake_ok and not self._awake:
                                awake_now = False
                            else:
                                if not self._awake:
                                    self._wake_seq += 1
                                    self._last_user_speech = time.monotonic()
                                self._awake = True
                                awake_now = True
                            seq = self._wake_seq
                        def _log_online() -> None:
                            if not awake_now and not getattr(self, "_sleep_boot_logged", False):
                                self.ui.write_log(f"SYS: {self._asst_name} online — sleeping. Say 'Hey Jarvis' to wake me.")
                            else:
                                self._sleep_boot_logged = False
                                self.ui.write_log(f"SYS: {self._asst_name} online.")

                        self._sync_ui_state(
                            expected_seq=seq,
                            expected_awake=awake_now,
                            on_published=_log_online,
                        )
                        self._refresh_wake_ui_buttons()

                        # What this machine will not permit, said once, on screen.
                        #
                        # A Wayland session or a macOS without Accessibility cannot
                        # be typed into, clicked or captured — and the APIs report
                        # success regardless. Telling the user at startup turns
                        # "the assistant is broken" into one sentence they can act
                        # on, and it is said once per session rather than on every
                        # attempt.
                        if not self._platform_notes_shown:
                            self._platform_notes_shown = True
                            try:
                                from core import platform_support
                                for _line in platform_support.describe_for_user(
                                        platform_support.detect()):
                                    self.ui.write_log(_line)
                            except Exception as _e:
                                print(f"[Platform] capability notes unavailable: {_e}")

                        if self._dashboard:
                            await self._dashboard.broadcast({
                                "type": "status",
                                "state": "active" if not self._is_asleep() else "sleeping",
                            })

                        self._reconnect_event.clear()  # ignore requests from before this session
                        tg.create_task(self._watch_reconnect())
                        tg.create_task(self._watch_stall())
                        tg.create_task(self._send_realtime())
                        tg.create_task(self._receive_audio())
                        tg.create_task(self._play_audio())
                        tg.create_task(self._run_system_monitor())
                        # Wait for routine attachment before deciding whether the
                        # legacy fixed schedules are needed.
                        tg.create_task(_start_fallback_schedules_after_services(tg))
                        # Dashboard creation is deferred; wait for it before starting
                        # this session's phone-audio relay.
                        tg.create_task(_relay_phone_audio_after_dashboard())

                        # Bring a local engine's speech model up before anybody
                        # speaks. Measured: without it the FIRST sentence waits 8.9
                        # seconds and every one after it 1.2 — and eight seconds of
                        # nothing is how a working assistant gets reported broken.
                        if self._engine is not None:
                            tg.create_task(self._engine.warmup())

                        # Morning briefing — fires once per process launch (if enabled).
                        # Skipped in wake-word mode: it comes up asleep, and a briefing
                        # would mean talking while "asleep".
                        # With routines it is the "Opening briefing" routine, which
                        # keeps the same rules (first connect only, not asleep).
                        if not getattr(self, "_post_connect_started", False):
                            self._post_connect_started = True
                            self._services_task = self._keep_task(
                                asyncio.create_task(
                                    asyncio.to_thread(self._attach_background_services),
                                    name="startup-services",
                                )
                            )
                            self._keep_task(
                                asyncio.create_task(_start_dashboard(), name="dashboard-startup")
                            )

                        services_task = getattr(self, "_services_task", None)
                        if services_task is not None and not services_task.done():
                            try:
                                await asyncio.wait_for(asyncio.shield(services_task), timeout=2.0)
                            except Exception:
                                pass

                        awake_for_startup = not self._is_asleep()
                        if self._routines is not None:
                            self._routines.session_started(awake_for_startup)
                        elif not self._briefing_sent and get_brief_enabled() and awake_for_startup:
                            self._briefing_sent = True
                            tg.create_task(self._send_startup_briefing())

                except KeyboardInterrupt:
                    raise
                except SystemExit:
                    raise
                except asyncio.CancelledError:
                    if self._shutdown_event.is_set():
                        break
                    raise
                except BaseException as e:
                    if self._shutdown_event.is_set() and _contains_cancelled(e):
                        break
                    # Catches both Exception and BaseExceptionGroup (Python 3.11+
                    # TaskGroup raises BaseExceptionGroup when tasks are cancelled
                    # externally, which `except Exception` would miss, letting the
                    # exception escape the while-loop and causing asyncio.run() to
                    # start shutdown — resulting in "executor after shutdown" errors).
                    # Voluntary reconnect (voice change) — not an error. Rebuild the
                    # session immediately with no backoff and no scary logs.
                    if _is_reconnect_signal(e):
                        print("[JARVIS] Voluntary reconnect requested.")
                        self._gemini_log.info(
                            f"Voluntary reconnect completed (keep_context={_keep_context_of(e)})"
                        )
                        if not _keep_context_of(e):
                            # A deliberate clean slate (voice change) — drop the
                            # handle so the next connect really does start empty.
                            self._resume_handle = None
                        self._conn_backoff = 0
                        continue

                    # A resumption handle the server will not accept — expired, or
                    # belonging to a session it has since dropped. Without this, the
                    # same dead handle would be replayed on every retry and the
                    # assistant would never come back at all: the feature meant to
                    # survive a reconnect would be the thing preventing one. Drop it
                    # once and let the next attempt start clean.
                    if _resumed_with and (
                        "resum" in str(e).lower()
                        or "handle" in str(e).lower()
                        or "INVALID_ARGUMENT" in str(e)
                        or "NOT_FOUND" in str(e)
                    ):
                        print("[JARVIS] 🔗 Resumption handle rejected — starting a fresh session")
                        self._gemini_log.warning("Resumption handle rejected by server — clearing handle")
                        self.ui.write_log("SYS: Could not restore the conversation — starting fresh.")
                        self._resume_handle = None
                        self._conn_backoff = 0
                        continue

                    err_str = str(e)
                    print(f"[JARVIS] Error ({type(e).__name__}): {e}")
                    traceback.print_exc()
                    self._gemini_log.exception_safe(f"Session error (model={live_model})", e)

                    # Out of quota, or this model is not available to this key —
                    # step down the ladder and reconnect straight away. This is the
                    # difference between "JARVIS is quieter today" and "JARVIS does
                    # not start today": one model means one daily limit, and the
                    # limit always arrives mid-conversation.
                    if _gemini.note_live_failure(live_model, err_str):
                        nxt = _gemini.live_model()
                        self._gemini_log.warning(
                            f"Live model quota/unavailable ({live_model} -> {nxt})"
                        )
                        self.ui.write_log(
                            f"SYS: Switching to {nxt.split('/')[-1]} — the previous "
                            f"model is out of quota."
                            if nxt != live_model else
                            "SYS: Every live model is rate-limited — retrying.")
                        self._conn_backoff = 0 if nxt != live_model else 15
                        if nxt == live_model:
                            self._gemini_log.info(f"Rate-limit retry delay: {self._conn_backoff}s")
                            if await self._wait_backoff_or_shutdown(self._conn_backoff):
                                break
                        continue

                    # Turn-taking / media / thinking knobs rejected by the server
                    # (preview API drift) — drop them first, because they are the
                    # newest fields and the cheapest to lose. Proactive audio is
                    # tried again on the next pass if the error persists.
                    if self._tuned_live and (
                        "INVALID_ARGUMENT" in err_str
                        or "Unknown name" in err_str
                        or "unexpected keyword" in err_str
                        or "realtime_input" in err_str.lower()
                        or "media_resolution" in err_str.lower()
                        or "thinking" in err_str.lower()
                    ):
                        self._tuned_live = False
                        print("[JARVIS] Live tuning rejected — reconnecting without it.")
                        continue

                    # Proactive audio rejected by the server (preview API drift) —
                    # drop it and reconnect with the plain config.
                    if self._enhanced_live and (
                        "INVALID_ARGUMENT" in err_str
                        or "proactiv" in err_str.lower()
                        or "Unknown name" in err_str
                        or "unexpected keyword" in err_str
                    ):
                        self._enhanced_live = False
                        self.ui.write_log(
                            "SYS: Proactive audio unavailable — reconnecting without it."
                        )
                        continue

                    # Invalid API key — stop hammering the API, prompt re-configuration
                    if "API key not valid" in err_str or "1007" in err_str:
                        self.ui.write_log("ERR: API key invalid — please re-enter your key.")
                        self._sync_ui_state(force_state="SLEEPING")
                        self.ui.prompt_reconfig()
                        while not self.ui._win._ready and not self._shutdown_event.is_set():
                            await self._wait_backoff_or_shutdown(1)
                        if self._shutdown_event.is_set():
                            break
                        print("[JARVIS] New API key saved — reconnecting...")
                        self._conn_backoff = 3
                        continue

                    # Network / timeout errors — log clearly and back off
                    is_net_err = any(k in err_str for k in (
                        "TimeoutError", "timed out", "getaddrinfo", "CancelledError",
                        "ConnectionRefusedError", "OSError", "Cannot connect",
                    ))
                    if is_net_err:
                        prev = getattr(self, "_conn_backoff", 0) or 0
                        _conn_backoff = 1 if prev < 1 else min(prev * 2, 30)
                        self._conn_backoff = _conn_backoff
                        self.ui.write_log(
                            f"NET: Connection failed — retrying in {_conn_backoff}s. "
                            "(a VPN may be required)"
                        )
                    else:
                        self._conn_backoff = 3
                finally:
                    self.session = None
                    self._connected = False
                    self._phone_active = False
                    self._drain_out_queue(detach=True)
                    self._drain_audio_in_queue()
                    self._drain_dashboard_phone_audio()
                    self._gemini_log.info(f"Session terminated (model={live_model})")
                    self._realtime_send_lock = None
                    self.stop_screen_sharing(reason="session ended")
                    # Only save if there was a real conversation (≥3 turns)
                    if len(self._session_log) >= 3:
                        existing_summary = getattr(self, "_summary_task", None)
                        if existing_summary is None or existing_summary.done():
                            self._track_summary_task(
                                asyncio.create_task(
                                    self._save_session_summary(),
                                    name="session-summary",
                                )
                            )
                    teardown_ev = getattr(self, "_session_teardown_event", None)
                    if teardown_ev is not None:
                        teardown_ev.set()

                if self._shutdown_event.is_set():
                    break

                self.set_speaking(False, sync_ui=False)
                self._sync_ui_state(force_state="SLEEPING")

                if self._dashboard:
                    await self._dashboard.broadcast({"type": "status", "state": "sleeping"})

                delay = getattr(self, "_conn_backoff", 3)
                print(f"[JARVIS] Reconnecting in {delay}s...")
                self._gemini_log.info(f"Reconnecting in {delay}s")
                if await self._wait_backoff_or_shutdown(delay):
                    break
        finally:
            self._run_task = None
            wrap_done = getattr(self, "_wrap_up_done_event", None)
            if (
                getattr(self, "_shutdown_pending_wrap", False)
                and wrap_done is not None
                and not wrap_done.is_set()
            ):
                budget = max(1.0, float(getattr(self, "_wrap_up_budget", 12.0)))
                try:
                    await asyncio.wait_for(wrap_done.wait(), timeout=budget)
                except Exception:
                    pass
            owner = getattr(self, "_shutdown_owner_task", None)
            if owner is not None and owner is not asyncio.current_task() and not owner.done():
                await asyncio.gather(owner, return_exceptions=True)
            else:
                await self._cleanup_runtime_tasks()

_EXIT_LOCK = threading.Lock()
_EXITING = False


def _exit_process(code: int = 0) -> None:
    """End the process on purpose, after the atexit handlers.

    A normal interpreter exit waits on every worker thread still inside a tool —
    a plugin loop, a long download — so the window could close while the process
    stayed behind. The atexit handlers still run first: plugins hand things back
    there (cloud_agent returns Telegram to the server)."""
    global _EXITING
    with _EXIT_LOCK:
        if _EXITING:
            return
        _EXITING = True
    import atexit
    import os as _os
    runtime_log.get_logger("jarvis").info(f"Application exiting (code={code})")
    try:
        audio_devices.disable_portaudio_atexit_if_unreleased()
    except Exception:
        pass
    try:
        atexit._run_exitfuncs()
    except Exception:
        pass
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    runtime_log.shutdown_logging()
    _os._exit(code)


def main():
    import os as _os
    log_path = runtime_log.init_logging()
    rlog = runtime_log.get_logger("jarvis")
    rlog.info(
        f"Application startup (pid={_os.getpid()}, os={_platform.system()}, "
        f"python={sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}, "
        f"exe={sys.executable}, log_file={log_path})"
    )
    prewarm_holder: dict[str, Any] = {}
    genai_client_ready = threading.Event()
    prewarm_holder["genai_client_ready"] = genai_client_ready

    def _prewarm_genai() -> None:
        try:
            g = _load_lazy_dep("genai")
            _load_lazy_dep("types")
            if g is None:
                return
            key = _get_api_key()
            if key:
                runtime_log.register_secret(key)
                prewarm_holder["genai_client"] = (
                    key,
                    "v1alpha",
                    g.Client(api_key=key, http_options={"api_version": "v1alpha"}),
                )
        except Exception:
            pass
        finally:
            genai_client_ready.set()

    def _prewarm_actions() -> None:
        try:
            _inline_names = {t["name"] for t in TOOL_DECLARATIONS}
            prewarm_holder["actions"] = discover_actions(
                actions_dir=BASE_DIR / "actions",
                reserved_names=_inline_names,
                logger=lambda msg: print(f"[Actions] {msg}"),
            )
        except Exception as exc:
            rlog.warning(f"Prewarm action discovery failed: {type(exc).__name__}")

    def _prewarm_audio_deps() -> None:
        _load_lazy_dep("np")
        _load_lazy_dep("sd")

    # Overlap google.genai + Client() loading with Qt window creation, while
    # keeping action discovery, audio probing, and np/sd until after the window
    # is shown so Python's import lock/GIL never stalls Qt window startup.
    prewarm_genai_thread = threading.Thread(
        target=_prewarm_genai, daemon=True, name="startup-prewarm-genai"
    )
    prewarm_genai_thread.start()

    ui = JarvisUI("face.png")

    try:
        audio_devices.configure(SEND_SAMPLE_RATE, RECEIVE_SAMPLE_RATE)
        prewarm_holder["prefetch"] = audio_devices.prefetch()
    except Exception:
        pass

    prewarm_actions_thread = threading.Thread(
        target=_prewarm_actions, daemon=True, name="startup-prewarm-actions"
    )
    prewarm_actions_thread.start()
    threading.Thread(
        target=_prewarm_audio_deps, daemon=True, name="startup-prewarm-audio-deps"
    ).start()
    holder: dict = {}

    def runner():
        ui.wait_for_api_key()
        if getattr(ui, "_is_closing", lambda: False)():
            return
        prewarm_actions_thread.join()
        jarvis = JarvisLive(
            ui,
            prewarmed_actions=prewarm_holder.get("actions"),
            prewarmed_prefetch=prewarm_holder.get("prefetch"),
            prewarmed_client_holder=prewarm_holder,
        )
        holder["jarvis"] = jarvis
        try:
            asyncio.run(jarvis.run())
        except KeyboardInterrupt:
            print("\n🔴 Shutting down...")

    threading.Thread(target=runner, daemon=True).start()
    ui.root.mainloop()

    # The window is closed: write the session summary, stop the engines, go.
    jarvis = holder.get("jarvis")
    if jarvis is not None:
        try:
            jarvis.finish()
        except Exception as e:
            print(f"[JARVIS] finish: {e!r}")
    _exit_process(0)

if __name__ == "__main__":
    main()
