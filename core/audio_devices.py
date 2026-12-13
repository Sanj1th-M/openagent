"""
core/audio_devices.py — pick which microphone and which speakers JARVIS uses.

WHY
    Both audio streams in main.py were opened without a `device=` argument, so
    they always took whatever the operating system called "default". On a laptop
    with a built-in mic, a webcam mic and a headset that is a coin toss — and on
    Windows the default *moves on its own* the moment you plug a headset in.
    "JARVIS can't hear me" almost always means "JARVIS is listening to the
    monitor's microphone".

WHY NAMES, NOT INDICES
    sounddevice identifies devices by integer index, and those indices shift
    whenever a device appears or disappears. Storing index 3 means that after
    unplugging a USB interface the saved setting silently points at something
    else. We store the device *name* and resolve it to an index at open time.

WHY THIS IS CACHED
    `sd.query_devices()` talks to the host audio API and can take a few hundred
    milliseconds on a Windows machine with many endpoints. Mark LV learned this
    lesson the expensive way — a 2.1-second `openwakeword` import on the Qt
    thread made the settings drawer look like it was broken. So the list is
    fetched once on a background thread at startup and served from cache.
"""

from __future__ import annotations

import atexit
import inspect
import sys
import threading
import time
from typing import Any, Callable, Optional

from core import runtime_log

_alog = runtime_log.get_logger("audio_devices")

# The label shown for "let the OS decide", and the value stored in config for
# it. Empty string, so an untouched install and a deliberately-default install
# are the same thing — nothing changes for anyone who never opens the picker.
DEFAULT_LABEL = "System default"
DEFAULT_VALUE = ""

_cache: dict[str, list[str]] | None = None
# Last input list that was actually opened and verified. A query made while
# capture is active must never replace this with endpoints that were not tested.
_verified_input_cache: list[str] | None = None
_input_cache_provisional: bool = False
_query_unverified_input: bool = False
_last_query_input_provisional: bool = False
_cache_lock = threading.Lock()
_query_lock = threading.RLock()
_output_lock = threading.RLock()
_prefetch_input_event: threading.Event | None = None
_last_prefetch_completed: threading.Event | None = None
_input_active_probe_check: Callable[[], bool] | None = None
_manual_input_test_count = 0
_manual_test_lock = threading.Lock()
_manual_input_test_finished = threading.Event()
_manual_input_test_finished.set()


class _InputProbeDeferred:
    """Marker returned when a manual microphone test temporarily owns input."""


INPUT_PROBE_DEFERRED = _InputProbeDeferred()


def wait_for_manual_input_test(timeout: float | None = None) -> bool:
    """Wait until manual microphone tests release input, without holding probe locks."""
    return _manual_input_test_finished.wait(timeout)


def _manual_input_test_active() -> bool:
    with _manual_test_lock:
        return _manual_input_test_count > 0


_unreleased_stream_count = 0
_active_probe_streams = 0
_unreleased_lock = threading.Lock()


def set_input_active_probe_check(check: Callable[[], bool] | None) -> None:
    """Register a callback reporting whether live input capture is open/opening."""
    global _input_active_probe_check
    _input_active_probe_check = check


def input_probe_guard() -> threading.RLock:
    """Return the re-entrant lock serializing input stream probes and opens."""
    return _query_lock


def output_probe_guard() -> threading.RLock:
    """Return the re-entrant lock serializing output stream probes and opens."""
    return _output_lock


def mark_unreleased_stream() -> None:
    """Record that a PortAudio driver call outlived shutdown and was not closed."""
    global _unreleased_stream_count
    with _unreleased_lock:
        _unreleased_stream_count += 1


def has_unreleased_streams() -> bool:
    """True when shutdown left a hung PortAudio driver call owning a stream."""
    with _unreleased_lock:
        return _unreleased_stream_count > 0


def release_unreleased_stream() -> None:
    """Release one previously recorded in-flight stream after cleanup succeeds."""
    global _unreleased_stream_count
    with _unreleased_lock:
        _unreleased_stream_count = max(0, _unreleased_stream_count - 1)


def mark_active_probe_stream() -> None:
    """Record that an audio device probe or manual test stream is currently open."""
    global _active_probe_streams
    with _unreleased_lock:
        _active_probe_streams += 1


def release_active_probe_stream() -> None:
    """Release one previously recorded active probe or test stream."""
    global _active_probe_streams
    with _unreleased_lock:
        _active_probe_streams = max(0, _active_probe_streams - 1)


def has_active_probe_streams() -> bool:
    """True while any device probe or manual test stream is open."""
    with _unreleased_lock:
        return _active_probe_streams > 0


def disable_portaudio_atexit_if_unreleased() -> bool:
    """Skip sounddevice's Pa_Terminate atexit hook if a stream is still hung.

    Calling Pa_Terminate while a wedged driver thread still holds an active
    PaStream can trigger a native access violation on Windows. On clean
    shutdowns (no unreleased or active probe streams), PortAudio terminates normally.
    """
    # Take one atomic snapshot: the two counters share this lock, so
    # separate helper calls could observe values from different moments.
    with _unreleased_lock:
        has_unreleased = _unreleased_stream_count > 0
        has_active_probe = _active_probe_streams > 0
    if not has_unreleased and not has_active_probe:
        return False
    sd_mod = sys.modules.get("sounddevice")
    handler = getattr(sd_mod, "_exit_handler", None) if sd_mod is not None else None
    if callable(handler):
        try:
            atexit.unregister(handler)
            _alog.warning(
                "Skipping PortAudio termination at exit because a native stream "
                "is still active or did not release before shutdown"
            )
            return True
        except Exception:
            pass
    return False


def _accepts_ignore_errors(fn: Any) -> bool:
    """Return True if *fn* accepts an ``ignore_errors`` keyword argument."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "ignore_errors" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def close_stream_safely(stream: Any, used_context_manager: bool = False) -> bool:
    """Best-effort stream cleanup; return whether every teardown step succeeded."""
    if stream is None:
        return True
    stop_fn = getattr(stream, "stop", None)
    close_fn = getattr(stream, "close", None)
    # sounddevice 0.5.x Stream.__exit__/stop/close default to ignore_errors=True,
    # which silently swallows native Pa_StopStream/Pa_CloseStream failures.
    explicit_error_teardown = (
        (callable(stop_fn) and _accepts_ignore_errors(stop_fn))
        or (callable(close_fn) and _accepts_ignore_errors(close_fn))
    )
    if used_context_manager and hasattr(stream, "__exit__") and not explicit_error_teardown:
        try:
            stream.__exit__(None, None, None)
            return True
        except Exception:
            # Still attempt stop/close below; the context-manager teardown failed.
            succeeded = False
    else:
        succeeded = True
    for fn in (stop_fn, close_fn):
        if callable(fn):
            try:
                if _accepts_ignore_errors(fn):
                    fn(ignore_errors=False)
                else:
                    fn()
            except Exception:
                succeeded = False
    return succeeded


def _close_and_track(stream: Any, used_context_manager: bool = False) -> bool:
    """Close *stream* and record an unreleased stream if teardown fails."""
    ok = close_stream_safely(stream, used_context_manager=used_context_manager)
    if not ok:
        mark_unreleased_stream()
    return ok


def _input_capture_active() -> bool:
    with _manual_test_lock:
        if _manual_input_test_count > 0:
            return True
    cb = _input_active_probe_check
    if cb is None:
        return False
    try:
        return bool(cb())
    except Exception:
        return False

# Which host API each direction settled on, so resolve() opens the same endpoint
# the picker listed. Filled in by _query().
_chosen_api: dict = {"input": None, "output": None}


# ── Why the raw list is unusable, and what is filtered out ───────────────────
#
# `sd.query_devices()` returns one entry per (device × host API), not one per
# device. Measured on a normal Windows machine: 41 entries for what the Windows
# sound settings show as 4 microphones and 4 speakers. The same Realtek
# microphone appears four times — once each under MME, DirectSound, WASAPI and
# WDM-KS — and none of the four is labelled to say which is which.
#
# Handing that to a person is not a choice, it is a quiz. So the list is reduced
# the way the operating system's own settings panel does it:
#
#   1. ONE host API per direction — chosen by measurement, not by reasoning.
#      See the preference note below.
#   2. No pseudo-devices. "Microsoft Sound Mapper", "Primary Sound Driver",
#      ALSA's "default"/"sysdefault"/"dmix" are aliases for "whatever the OS
#      picks" — which is precisely the "System default" entry already at the top
#      of the list. Offering them again as if they were hardware is noise.
#   3. No zero-channel or unnamed entries (WASAPI reports one of each).
#   4. Deduplicated by name.
#
# Nothing is hidden that a person could actually want: the same hardware is
# still there, listed once, under the name their operating system uses for it.

# ── Preference order, which is only a starting point ─────────────────────────
#
# Two earlier versions of this file were wrong in the same way: they decided
# which host API to use by reasoning about it instead of measuring it.
#
#   v1 ranked APIs by how clean their device names were and picked WASAPI.
#      WASAPI in shared mode does not resample — the hardware runs at 48 kHz,
#      this app streams 16 kHz in and 24 kHz out, and every open failed with
#      "Invalid sample rate". The picker looked right and did nothing.
#
#   v2 added a rate check and picked DirectSound, which passes that check on
#      both sides. PortAudio's DirectSound *output* is a silent sink: the
#      stream opens, every write returns success in ~0 ms, and nothing is ever
#      heard. Same failure, one layer deeper.
#
# So this list is a preference, not a promise. Which API actually gets used is
# decided below by _usable() (open it for real) and _transport_works() (does
# audio actually move), per direction. On this platform that lands on
# DirectSound for the microphone and MME for the speakers — a split that no
# amount of reasoning would have produced.
_PREFERRED_APIS = {
    "Windows": ("directsound", "mme", "wasapi"),
    # macOS has only Core Audio, so there is nothing to disambiguate.
    "Darwin":  ("core audio",),
    # PulseAudio/PipeWire present one clean endpoint per device; raw ALSA
    # presents dozens of routing permutations of the same card.
    "Linux":   ("pulse", "pipewire", "jack", "alsa"),
}

# ── "It opens" is not "it works" ─────────────────────────────────────────────
#
# Opening a stream successfully proves nothing. Measured, writing 2.0 s of audio:
#
#     device=None (MME)                    2.02 s   consumed in real time
#     DirectSound, any output device       0.00 s   swallowed instantly
#
# No flag or capability field reports this. The only thing that separates a real
# sink from a fake one is whether it consumes audio at the rate audio is
# consumed at — so that is what gets measured, once per host API per direction,
# on the background thread at startup, using silence.
#
# Each direction is probed **the way main.py actually uses it**. That is not a
# detail: DirectSound input passes a callback stream and fails a blocking read,
# so an earlier version of this probe rejected a microphone that works perfectly
# in the app. Probe the mode you ship, not the mode that is easier to write.
_PROBE_SECONDS = {"output": 0.6, "input": 0.35}

# Cache: {(api_name_or_None, kind): bool}
_probe_results: dict = {}


def _transport_works(idx: int, kind: str, api_key) -> bool:
    """Does this host API actually move audio, or only pretend to?

    Probed once per API per direction and cached. Output writes silence, so the
    probe is inaudible; input reads and discards."""
    if kind == "input" and _input_capture_active():
        # A skipped probe is unknown, not success. The active capture owner
        # validates its selected device when it opens the stream under the
        # shared probe guard.
        global _query_unverified_input
        _query_unverified_input = True
        return False
    if api_key in _probe_results:
        return _probe_results[api_key]

    ok = False
    st = None
    probe_marked = False
    try:
        import sounddevice as sd
        rate = _RATES.get(kind, 16000)
        secs = _PROBE_SECONDS.get(kind, 0.5)

        # Each direction is probed the way main.py actually uses it. That is not
        # a detail: DirectSound input passes a callback stream and fails a
        # blocking read, so probing the wrong mode rejected a microphone that
        # works perfectly in the app.
        if kind == "output":
            # main.py writes with stream.write() — a real sink is rate-limited
            # by the hardware clock, a fake one swallows the buffer instantly.
            with _output_lock:
                mark_active_probe_stream()
                probe_marked = True
                try:
                    st = sd.RawOutputStream(
                        samplerate=rate,
                        channels=1,
                        dtype="int16",
                        blocksize=1024,
                        device=idx,
                    )
                    st.start()
                    t0 = time.monotonic()
                    st.write(bytes(int(rate * secs) * 2))   # silence — inaudible
                    elapsed = time.monotonic() - t0
                finally:
                    teardown_ok = _close_and_track(st) if st is not None else True
                    st = None
                    release_active_probe_stream()
                    probe_marked = False
            ok = teardown_ok and elapsed > secs * 0.5
            if not ok:
                msg = (f"output: host API reports success but moves no "
                       f"audio ({elapsed*1000:.0f} ms for {secs*1000:.0f} ms) — skipping it")
                print(f"[Audio] {msg}")
                _alog.warning(msg)
        else:
            # main.py reads through a callback — count what arrives.
            frames = [0]

            def _cb(indata, n, *_a):
                frames[0] += n

            mark_active_probe_stream()
            probe_marked = True
            st = sd.InputStream(samplerate=rate, channels=1, dtype="int16",
                                blocksize=1024, device=idx, callback=_cb)
            st.start()
            time.sleep(secs)
            teardown_ok = _close_and_track(st)
            st = None
            release_active_probe_stream()
            probe_marked = False
            ok = teardown_ok and frames[0] > rate * secs * 0.3
            if not ok:
                msg = (f"input: host API delivered {frames[0]} frames in "
                       f"{secs*1000:.0f} ms — skipping it")
                print(f"[Audio] {msg}")
                _alog.warning(msg)
    except Exception as e:
        print(f"[Audio] {kind} transport probe failed: {e}")
        _alog.exception_safe(f"{kind} transport probe failed", e)
        ok = False
    finally:
        if st is not None:
            if kind == "output":
                with _output_lock:
                    _close_and_track(st)
            else:
                _close_and_track(st)
        if probe_marked:
            release_active_probe_stream()

    _probe_results[api_key] = ok
    return ok


def _display_name(name: str, devices) -> str:
    """MME truncates device names to 31 characters, so the API that actually
    carries the audio may not be the one that can spell. If another host API
    knows a longer name that starts with this one, show that instead — the user
    reads 'Realtek HD Audio 2nd output (Realtek(R) Audio)' while the stream runs
    on the endpoint called 'Realtek HD Audio 2nd output (Re'."""
    if len(name) < 30:
        return name
    best = name
    for dev in devices:
        other = (dev.get("name") or "").strip()
        if len(other) > len(best) and other.startswith(name):
            best = other
    return best

# The rates the app opens its streams at. Defaults match main.py; main.py calls
# configure() at startup with its own constants so the two can never drift apart
# and silently reintroduce the bug above.
_RATES = {"input": 16000, "output": 24000}
_RATES_CONFIGURED = False


def configure(input_rate: int, output_rate: int) -> None:
    """Tell this module the sample rates the audio streams will use, so the
    picker can rule out devices that cannot be opened at them.

    Drops any cached list only when the rates actually change."""
    global _cache, _verified_input_cache, _input_cache_provisional, _RATES_CONFIGURED
    new_in = int(input_rate)
    new_out = int(output_rate)
    if _RATES_CONFIGURED and _RATES["input"] == new_in and _RATES["output"] == new_out:
        return
    _RATES["input"] = new_in
    _RATES["output"] = new_out
    _RATES_CONFIGURED = True
    with _cache_lock:
        _cache = None
        _verified_input_cache = None
        _input_cache_provisional = False


def _usable(idx: int, kind: str) -> bool | None:
    """Can this device actually be opened at the rate we need?

    Deliberately opens a real stream rather than asking
    `check_output_settings`, because that function lies: it passed for an MME
    endpoint that then failed to open with "The specified format is not
    supported or cannot be translated" [MME error 32]. Opening and immediately
    closing costs milliseconds and is the only answer that holds."""
    if kind == "input" and _manual_input_test_active():
        # A manual test temporarily owns the input endpoint. This is not a
        # device failure: callers must defer opening and retry after the test.
        global _query_unverified_input
        _query_unverified_input = True
        return None
    if kind == "input" and _input_capture_active():
        # Do not turn a skipped live-capture probe into a usable-device result.
        # The capture owner performs the real open under input_probe_guard().
        _query_unverified_input = True
        return False
    st = None
    probe_marked = False
    try:
        import sounddevice as sd
        rate = _RATES.get(kind, 16000)
        if kind == "input":
            mark_active_probe_stream()
            probe_marked = True
            st = sd.InputStream(samplerate=rate, channels=1, dtype="int16",
                                blocksize=1024, device=idx,
                                callback=lambda *_a: None)
            st.start()
        else:
            with _output_lock:
                mark_active_probe_stream()
                probe_marked = True
                try:
                    st = sd.RawOutputStream(
                        samplerate=rate,
                        channels=1,
                        dtype="int16",
                        blocksize=1024,
                        device=idx,
                    )
                    st.start()
                finally:
                    if st is not None:
                        _close_and_track(st)
                        st = None
                    release_active_probe_stream()
                    probe_marked = False
        return True
    except Exception:
        return False
    finally:
        if st is not None:
            if kind == "output":
                with _output_lock:
                    _close_and_track(st)
            else:
                _close_and_track(st)
        if probe_marked:
            release_active_probe_stream()

# Aliases for "the default device" and internal routing endpoints. Matched
# case-insensitively as substrings against the device name.
_PSEUDO_DEVICES = (
    "sound mapper",        # Windows MME
    "primary sound",       # Windows DirectSound ("Primary Sound Capture Driver")
    "sysdefault",          # ALSA
    "default",             # ALSA / PulseAudio alias
    "dmix", "dsnoop",      # ALSA software mixing plugins
    "surround",            # ALSA channel-layout permutations of one card
    "samplerate", "speexrate", "upmix", "vdownmix", "null",
)


def _is_pseudo(name: str) -> bool:
    low = name.lower()
    return any(tok in low for tok in _PSEUDO_DEVICES)


def _query_kinds(kinds: tuple[str, ...]) -> dict[str, list[str]]:
    """Return {'input': [names...], 'output': [names...]} for the requested *kinds*. Never raises."""
    global _last_query_input_provisional, _query_unverified_input
    out: dict[str, list[str]] = {"input": [], "output": []}
    input_provisional = False
    try:
        import platform
        import sounddevice as sd

        devices = list(sd.query_devices())
        try:
            apis = [a.get("name", "") for a in sd.query_hostapis()]
        except Exception:
            apis = []

        preferred = _PREFERRED_APIS.get(platform.system(), ())

        def _collect(api_filter, kind) -> list[tuple[int, str]]:
            """(index, name) for named, non-pseudo devices on one side that can
            be opened at the rate that side runs at."""
            chan = "max_input_channels" if kind == "input" else "max_output_channels"
            found, seen = [], set()
            for idx, dev in enumerate(devices):
                name = (dev.get("name") or "").strip()
                if not name or _is_pseudo(name) or name in seen:
                    continue
                if dev.get(chan, 0) <= 0:
                    continue
                if api_filter is not None:
                    api = apis[dev["hostapi"]].lower() if dev.get("hostapi", -1) < len(apis) else ""
                    if api_filter not in api:
                        continue
                if not _usable(idx, kind):
                    continue
                seen.add(name)
                found.append((idx, name))
            return found

        # Each direction picks its own host API. They are genuinely different
        # problems — on Windows the microphone works on DirectSound while the
        # speakers only work on MME — and a single global choice cannot be right
        # for both.
        from contextlib import nullcontext

        with (_query_lock if "input" in kinds else nullcontext()):
            for kind in kinds:
                if kind == "input":
                    _query_unverified_input = False
                for api_filter in list(preferred) + [None]:
                    found = _collect(api_filter, kind)
                    if not found:
                        continue
                    # One probe per API per direction, cached, on this thread.
                    if not _transport_works(found[0][0], kind, (api_filter, kind)):
                        continue
                    _chosen_api[kind] = api_filter
                    out[kind] = [_display_name(n, devices) for _i, n in found]
                    break
                if kind == "input":
                    input_provisional = bool(_query_unverified_input)
                    _last_query_input_provisional = input_provisional
                if out[kind]:
                    msg = (f"{kind}: using {_chosen_api[kind] or 'any host API'} "
                           f"({len(out[kind])} devices)")
                    print(f"[Audio] {msg}")
                    _alog.info(msg)
        return out

    except Exception as e:
        print(f"[Audio] Device enumeration failed: {e}")
        _alog.exception_safe("Device enumeration failed", e)
    if "input" in kinds:
        _last_query_input_provisional = input_provisional
    return out


def _query() -> dict[str, list[str]]:
    """Return {'input': [names...], 'output': [names...]}. Never raises.

    Only real, selectable devices — see the note above."""
    return _query_kinds(("input", "output"))


_DEFAULT_QUERY = _query


def get_input_ready_event() -> threading.Event | None:
    """Return the Event set as soon as input device enumeration finishes."""
    with _cache_lock:
        return _prefetch_input_event


def prefetch() -> threading.Event:
    """Warm the cache off-thread and return an event set when enumeration ends.

    Input enumeration runs first and signals `get_input_ready_event()` before
    releasing `_query_lock`, so microphone startup does not wait for output
    device probing.
    """
    global _prefetch_input_event, _last_prefetch_completed
    completed = threading.Event()
    input_ready = threading.Event()
    with _cache_lock:
        _prefetch_input_event = input_ready
        _last_prefetch_completed = completed

    def _work():
        global _cache, _verified_input_cache, _input_cache_provisional, _last_query_input_provisional
        result: dict[str, list[str]] = {"input": [], "output": []}
        try:
            if _query is _DEFAULT_QUERY:
                in_result: dict[str, list[str]] = {"input": [], "output": []}
                try:
                    with _query_lock:
                        _last_query_input_provisional = False
                        in_result = _query_kinds(("input",))
                        input_provisional = _last_query_input_provisional
                        with _cache_lock:
                            _input_cache_provisional = input_provisional
                            if not input_provisional and not _input_capture_active():
                                _verified_input_cache = list(in_result.get("input", []))
                finally:
                    input_ready.set()

                out_result = _query_kinds(("output",))
                result = {
                    "input": list(in_result.get("input", [])),
                    "output": list(out_result.get("output", [])),
                }
                with _cache_lock:
                    _cache = result
            else:
                with _query_lock:
                    _last_query_input_provisional = False
                    result = _query()
                    input_provisional = _last_query_input_provisional
                    with _cache_lock:
                        _cache = result
                        _input_cache_provisional = input_provisional
                        if not input_provisional and not _input_capture_active():
                            _verified_input_cache = list(result.get("input", []))
                input_ready.set()
            print(f"[Audio] {len(result['input'])} input / "
                  f"{len(result['output'])} output devices found")
        finally:
            input_ready.set()
            completed.set()

    threading.Thread(target=_work, daemon=True, name="audio-devices").start()
    return completed


def list_devices(kind: str, refresh: bool = False) -> list[str]:
    """Device names for 'input' or 'output'. Falls back to a synchronous query
    if the prefetch has not landed yet — correctness over the cache."""
    global _cache, _verified_input_cache, _input_cache_provisional, _last_query_input_provisional
    capture_busy = kind == "input" and _input_capture_active()
    if capture_busy:
        # Keep showing the last genuinely verified choices while the stream is
        # live. Never expose endpoints from a query whose input probes were skipped.
        with _cache_lock:
            return list(_verified_input_cache or [])
    with _cache_lock:
        cached = None if refresh else _cache
        if cached is not None and kind == "input" and _input_cache_provisional and not capture_busy:
            cached = None
        if (
            cached is None
            and kind == "input"
            and not refresh
            and not _input_cache_provisional
            and _verified_input_cache is not None
            and _prefetch_input_event is not None
            and _prefetch_input_event.is_set()
            and _last_prefetch_completed is not None
            and not _last_prefetch_completed.is_set()
        ):
            return list(_verified_input_cache)
    if cached is None:
        with _query_lock:
            capture_busy = kind == "input" and _input_capture_active()
            with _cache_lock:
                cached = None if refresh else _cache
                if cached is not None and kind == "input" and _input_cache_provisional and not capture_busy:
                    cached = None
            if cached is None:
                _last_query_input_provisional = False
                cached = _query()
                input_provisional = _last_query_input_provisional
                with _cache_lock:
                    _cache = cached
                    _input_cache_provisional = input_provisional
                    if not input_provisional and not _input_capture_active():
                        _verified_input_cache = list(cached.get("input", []))
    return list(cached.get(kind, []))


def resolve(name: str, kind: str):
    """Turn a saved device name into something sounddevice accepts.

    Returns None for "system default" — which is also what we return when the
    saved device is gone, because a missing headset must degrade to the built-in
    speakers, not to a crash on startup.

    Candidates are walked in the same host-API order the picker used, so a name
    the user chose from the WASAPI list resolves to the WASAPI endpoint. Without
    that ordering a full name would fall through to MME's truncated copy of the
    same device — which happens to work, but means the setting quietly refers to
    a different endpoint than the one on screen."""
    wanted = (name or "").strip()
    # Resolution may populate the device cache and probe output devices.
    # Keep the global lock order consistent with enumeration: query first,
    # then acquire _output_lock only inside the output stream operations.
    with _query_lock:
        return _resolve_unlocked(wanted, kind)


def _resolve_unlocked(wanted: str, kind: str):
    if not wanted or wanted == DEFAULT_LABEL:
        if kind == "input" and _manual_input_test_active():
            return INPUT_PROBE_DEFERRED
        return None

    try:
        import platform
        import sounddevice as sd

        devices = list(sd.query_devices())
        try:
            apis = [a.get("name", "") for a in sd.query_hostapis()]
        except Exception:
            apis = []

        want_in  = (kind == "input")
        chan_key = "max_input_channels" if want_in else "max_output_channels"

        def _candidates(api_filter):
            for idx, dev in enumerate(devices):
                if dev.get(chan_key, 0) <= 0:
                    continue
                if api_filter is not None:
                    api = apis[dev["hostapi"]].lower() if dev.get("hostapi", -1) < len(apis) else ""
                    if api_filter not in api:
                        continue
                yield idx, (dev.get("name") or "").strip()

        input_probe_deferred = False

        # The API the picker settled on for this direction comes first — the
        # endpoint that was listed must be the endpoint that gets opened, or the
        # setting means something different from what it says. list_devices()
        # populates it; calling it here is a no-op once the cache is warm.
        list_devices(kind)
        chosen = _chosen_api.get(kind)
        orders = ([chosen] if chosen is not None else []) \
            + [a for a in _PREFERRED_APIS.get(platform.system(), ()) if a != chosen] \
            + [None]

        # A candidate only counts if it can be opened at the rate this side runs
        # at. The prefix match matters because the API that carries the audio is
        # not always the one that can spell: MME truncates names to 31 characters
        # while DirectSound and WASAPI do not, so the name shown in the picker
        # can be longer than the name of the endpoint it actually opens.
        for api_filter in orders:
            partial = None
            for idx, dev_name in _candidates(api_filter):
                if dev_name == wanted:
                    usable = _usable(idx, kind)
                    if usable is None:
                        input_probe_deferred = True
                    elif usable:
                        return idx
                    continue
                if partial is None and (dev_name.startswith(wanted[:24])
                                        or wanted.startswith(dev_name[:24])):
                    usable = _usable(idx, kind)
                    if usable is None:
                        input_probe_deferred = True
                    elif usable:
                        partial = idx
            if partial is not None:
                return partial
        if input_probe_deferred:
            return INPUT_PROBE_DEFERRED

        print(f"[Audio] Saved {kind} device '{wanted}' cannot be opened at "
              f"{_RATES.get(kind)} Hz on any host API — using system default")
        _alog.warning(
            f"Saved custom {kind} device cannot be opened at {_RATES.get(kind)} Hz — using system default"
        )
        return None
    except Exception as e:
        print(f"[Audio] resolve({kind}) failed: {e} — using system default")
        _alog.exception_safe(f"resolve({kind}) failed", e)
        return None


# ─────────────────────────────────────────────────────────────────────────────
#  The one question automation cannot answer: is it hearing YOU?
# ─────────────────────────────────────────────────────────────────────────────
#
# Everything above decides whether a device can be OPENED and whether it moves
# audio, and it does that with silence so it can run at startup without anyone
# noticing. That is not the same question as "is my microphone picking up my
# voice", and it never will be: a muted mic, a level slider at zero, a headset
# boom pointing at the ceiling and a privacy shutter all pass every automated
# probe in this file and deliver nothing but a flat line.
#
# Only a person can answer that, by speaking. These two functions are what a
# TEST button in the settings panel calls — measure what actually arrives, and
# play something the user can confirm they heard.
#
# This began life as `ses_testi.py`, a loose script in the project root that
# nobody would ever find. It is here because the moment somebody needs it is
# the moment they have opened AUDIO DEVICES wondering why JARVIS cannot hear
# them.

# Below this peak, nothing usable arrived; below the second, speech is present
# but so quiet that recognition will struggle. Both are int16 sample values,
# taken from the levels a normal speaking voice produces at arm's length.
_SILENT_PEAK = 100
_QUIET_PEAK = 1500


def measure_input(name: str, seconds: float = 3.0, on_level=None) -> dict:
    """Record from one microphone and report what actually arrived.

    -> {"ok", "peak", "level", "verdict"} — `level` is 0.0-1.0 for a meter,
    `verdict` a short English sentence for the panel. Never raises: a device
    that cannot be opened is a result, not an exception, because the user is
    standing in front of the panel waiting for an answer either way.

    `on_level(0.0-1.0)` is called as the audio arrives, roughly twenty times a
    second, so the caller can move a meter WHILE the user is speaking.

    THE METER IS NOT DECORATION.
        The first version recorded for three seconds and then printed a
        verdict. Reported as "I saw no sign of anything, no level, no
        movement" — which is exactly right: three seconds of a static label
        reading "Speak now" is indistinguishable from a test that has hung.
        A person needs to see the thing respond to their voice to believe it
        is listening, and that is the entire point of the button.
    """
    global _manual_input_test_count
    idx = resolve(name, "input")
    while idx is INPUT_PROBE_DEFERRED:
        # Another manual test owns input. Wait outside _query_lock, then resolve
        # again so the test button never passes the deferred marker to sounddevice.
        wait_for_manual_input_test()
        idx = resolve(name, "input")
    peak_seen = [0]
    stream = None
    used_ctx = False
    with _manual_test_lock:
        _manual_input_test_count += 1
        if _manual_input_test_count == 1:
            _manual_input_test_finished.clear()
    probe_marked = False
    try:
        import numpy as np
        import sounddevice as sd

        rate = _RATES.get("input", 16000)

        def _cb(indata, _frames, _t, _status):
            block = int(np.abs(np.frombuffer(indata, dtype="int16")).max()) if len(indata) else 0
            if block > peak_seen[0]:
                peak_seen[0] = block
            if on_level is not None:
                try:
                    on_level(min(1.0, block / 12000.0))
                except Exception:
                    pass

        with _query_lock:
            mark_active_probe_stream()
            probe_marked = True
            stream = sd.RawInputStream(samplerate=rate, channels=1, dtype="int16",
                                       blocksize=int(rate / 20), device=idx,
                                       callback=_cb)
            if hasattr(stream, "__enter__"):
                entered = stream.__enter__()
                if entered is not None:
                    stream = entered
                used_ctx = True
            elif hasattr(stream, "start"):
                stream.start()
        time.sleep(max(0.5, float(seconds)))
        peak = peak_seen[0]
    except Exception as e:
        return {"ok": False, "peak": 0, "level": 0.0,
                "verdict": f"This microphone could not be opened: {e}"}
    finally:
        try:
            if stream is not None:
                with _query_lock:
                    _close_and_track(stream, used_context_manager=used_ctx)
        finally:
            if probe_marked:
                release_active_probe_stream()
            with _manual_test_lock:
                _manual_input_test_count = max(0, _manual_input_test_count - 1)
                if _manual_input_test_count == 0:
                    _manual_input_test_finished.set()

    if peak < _SILENT_PEAK:
        verdict = ("Nothing arrived. The microphone is muted, its level is at "
                   "zero, or this is not the device you are speaking into.")
    elif peak < _QUIET_PEAK:
        verdict = ("Very quiet. Speech recognition will struggle — raise the "
                   "input level in the system sound settings.")
    else:
        verdict = "Working. Your voice is coming through clearly."

    return {"ok": peak >= _QUIET_PEAK, "peak": peak,
            "level": min(1.0, peak / 12000.0), "verdict": verdict}


def play_tone(name: str, seconds: float = 0.6) -> dict:
    """Play a short tone through one output so the user can confirm they hear it.

    -> {"ok", "verdict"}. There is no way to check this from software — the
    silent-sink probe above proves audio was CONSUMED, not that a speaker made
    a sound — so the answer comes from the person, and this only makes the
    sound for them to answer about.
    """
    idx = resolve(name, "output")
    stream = None
    try:
        import numpy as np
        import sounddevice as sd

        rate = _RATES.get("output", 24000)
        t = np.linspace(0, seconds, int(rate * seconds), endpoint=False)
        # 660 Hz, well inside every speaker's range and unmistakable against
        # room noise. Quiet enough not to startle somebody wearing headphones.
        tone = (np.sin(2 * np.pi * 660 * t) * 6000).astype(np.int16)
        with _output_lock:
            mark_active_probe_stream()
            try:
                stream = sd.RawOutputStream(
                    samplerate=rate,
                    channels=1,
                    dtype="int16",
                    blocksize=1024,
                    device=idx,
                )
                stream.start()
                stream.write(tone.tobytes())
            finally:
                _close_and_track(stream)
                stream = None
                release_active_probe_stream()
    except Exception as e:
        return {"ok": False, "verdict": f"This output could not be played: {e}"}
    return {"ok": True, "verdict": "Tone played. Did you hear it?"}


# ─────────────────────────────────────────────────────────────────────────────
#  Output volume, so the panel can set it where the device is chosen
# ─────────────────────────────────────────────────────────────────────────────
#
# Choosing "Realtek(R) Audio" in this panel and then finding it far too quiet
# means going to the system sound settings, finding the same endpoint again and
# moving a slider there — reported as exactly that annoyance. The volume
# belongs beside the device it applies to.
#
# These delegate to actions/computer_settings, which already owns the
# per-platform volume plumbing and had a real bug in it (see
# _win_endpoint_volume there). One implementation, not two.

def _endpoint_for(name: str):
    """The Windows volume interface for ONE named output, or None.

    WHY THIS IS NOT JUST THE DEFAULT DEVICE
        The first version set the system's default endpoint, so moving the
        slider in this panel changed the volume of whichever output Windows
        happened to consider default — not the one chosen two lines above it.

        That is wrong in a way that matters to how people actually use this:
        somebody puts the assistant on their speakers and keeps everything else
        in their headphones, and a slider labelled with one device silently
        moving the other is worse than having no slider.

        It also explains a complaint that looked separate. The selected output
        here was sitting at 10% while the default endpoint was at 100% — so the
        assistant was almost inaudible, and the slider "fixed" it by turning up
        something the user could not hear either.

    Matching is by the name Windows itself reports, which is the same string
    sounddevice lists, folded so case and punctuation cannot separate them.
    """
    if _platform_is() != "Windows" or not name:
        return None
    try:
        from pycaw.pycaw import AudioUtilities
        wanted = _fold(name)
        if not wanted:
            return None

        # Collect first, decide after. An earlier version returned the first
        # candidate that matched on a PREFIX, which meant a loosely-similar
        # name could win over the exact one simply by coming first in the
        # enumeration — and the slider then moved a device the user had not
        # chosen. Exact wins, always; the prefix pass exists only because MME
        # truncates long names to 31 characters.
        exact, partial = None, None
        for dev in AudioUtilities.GetAllDevices():
            # ONLY ACTIVE ENDPOINTS, AND THIS IS NOT A TIDINESS FILTER.
            #
            # Windows keeps a record of hardware that is no longer here, and it
            # keeps the SAME FRIENDLY NAME. Measured on this machine, two
            # devices answered to "Hoparlör (Realtek(R) Audio)": one
            # NotPresent sitting at 100%, and the real one, Active, at 10%.
            # Matching by name alone returned whichever came first — so the
            # panel read 100% for a speaker that was actually at 10%, and
            # setting it moved a device that does not exist.
            try:
                if str(getattr(dev, "state", "")) != "AudioDeviceState.Active":
                    continue
            except Exception:
                continue
            try:
                # Reading this property activates a COM interface and raises
                # for devices that are unplugged or disabled — normal, and not
                # worth a line in the log for each one.
                endpoint = dev.EndpointVolume
            except Exception:
                continue
            if endpoint is None:
                continue
            try:
                friendly = _fold(getattr(dev, "FriendlyName", "") or "")
            except Exception:
                continue
            if not friendly:
                continue
            if friendly == wanted:
                exact = endpoint
                break
            if partial is None and (friendly.startswith(wanted[:24])
                                    or wanted.startswith(friendly[:24])):
                partial = endpoint
        return exact or partial
    except Exception as e:
        print(f"[Audio] per-device volume unavailable: {e}")
    return None


def _platform_is() -> str:
    import platform
    return platform.system()


def _fold(text: str) -> str:
    """Same reduction core/appidentity uses for application names — imported
    lazily so this module keeps working if that one is ever absent."""
    try:
        from core.appidentity import fold
        return fold(text)
    except Exception:
        return "".join(c for c in str(text or "").lower() if c.isalnum())


def get_output_volume(name: str = "") -> Optional[int]:
    """Volume 0-100 of ONE output, or of the system default when unnamed.

    None where the platform will not report it — macOS and Linux have no
    per-device volume through this plumbing, so a name there falls back to the
    master level rather than silently answering about the wrong device.
    """
    endpoint = _endpoint_for(name)
    if endpoint is not None:
        try:
            return max(0, min(100, round(
                endpoint.GetMasterVolumeLevelScalar() * 100)))
        except Exception as e:
            print(f"[Audio] could not read '{name}' volume: {e}")
    try:
        from actions.computer_settings import volume_get
        return volume_get()
    except Exception as e:
        print(f"[Audio] could not read the output volume: {e}")
        return None


def set_output_volume(percent: int, name: str = "") -> bool:
    """Set ONE output's volume 0-100. -> did it take.

    Falls back to the system master only when the named device cannot be
    reached, and says so, because silently moving a different device's volume
    is the bug this function exists to fix.
    """
    percent = max(0, min(100, int(percent)))
    endpoint = _endpoint_for(name)
    if endpoint is not None:
        try:
            endpoint.SetMasterVolumeLevelScalar(percent / 100.0, None)
            return True
        except Exception as e:
            print(f"[Audio] could not set '{name}' volume: {e}")
    if name:
        print(f"[Audio] '{name}' has no separate volume control here — "
              f"setting the system level instead.")
    try:
        from actions.computer_settings import volume_set, volume_get
        volume_set(percent)
        now = volume_get()
        return now is None or abs(now - percent) <= 3
    except Exception as e:
        print(f"[Audio] could not set the output volume: {e}")
        return False
