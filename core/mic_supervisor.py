"""Independent microphone capture supervision and recovery for OpenAgent.

Owns the live sounddevice microphone stream independently of Gemini Live or
pipeline session lifetimes so local wake-word detection continues across
disconnects and reconnects, and microphone outages recover safely with bounded
backoff.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable

from core import runtime_log

_FLAG_INPUT_OVERFLOW = 1 << 0
_FLAG_INPUT_UNDERFLOW = 1 << 1
_FLAG_OUTPUT_OVERFLOW = 1 << 2
_FLAG_OUTPUT_UNDERFLOW = 1 << 3
_FLAG_PRIMING_OUTPUT = 1 << 4
_FLAG_OTHER = 1 << 5


class MicState(str, Enum):
    """Lifecycle states of the supervised microphone stream."""

    STOPPED = "stopped"
    OPENING = "opening"
    ACTIVE = "active"
    DEGRADED = "degraded"
    RECOVERING = "recovering"


@dataclass
class _StreamTelemetry:
    """Callback-local counters updated only by the active stream callback."""

    gen: int
    opened_at: float = field(default_factory=time.monotonic)
    last_callback_at: float = field(default_factory=time.monotonic)
    frames_received: int = 0
    overflow: int = 0
    underflow: int = 0
    other: int = 0
    consecutive_other: int = 0
    status_threshold_tripped: bool = False
    callback_errors: int = 0
    consecutive_callback_errors: int = 0
    callback_threshold_tripped: bool = False
    last_status_mask: int = 0
    resolved_device: Any = None
    closing: bool = False


def _status_to_mask(status: Any) -> int:
    """Convert PortAudio CallbackFlags (or a mock status object) to bitflags."""
    ov = bool(getattr(status, "input_overflow", False))
    uf = bool(getattr(status, "input_underflow", False))
    out_ov = bool(getattr(status, "output_overflow", False))
    out_uf = bool(getattr(status, "output_underflow", False))
    prim = bool(getattr(status, "priming_output", False))
    mask = 0
    if ov:
        mask |= _FLAG_INPUT_OVERFLOW
    if uf:
        mask |= _FLAG_INPUT_UNDERFLOW
    if out_ov:
        mask |= _FLAG_OUTPUT_OVERFLOW
    if out_uf:
        mask |= _FLAG_OUTPUT_UNDERFLOW
    if prim:
        mask |= _FLAG_PRIMING_OUTPUT
    if not ov and not uf:
        mask |= _FLAG_OTHER
    return mask


def _format_status_mask(mask: int) -> str:
    """Render a status bitmask as fixed constant PortAudio flag labels."""
    labels: list[str] = []
    if mask & _FLAG_INPUT_OVERFLOW:
        labels.append("input overflow")
    if mask & _FLAG_INPUT_UNDERFLOW:
        labels.append("input underflow")
    if mask & _FLAG_OUTPUT_OVERFLOW:
        labels.append("output overflow")
    if mask & _FLAG_OUTPUT_UNDERFLOW:
        labels.append("output underflow")
    if mask & _FLAG_PRIMING_OUTPUT:
        labels.append("priming output")
    if mask & _FLAG_OTHER:
        labels.append("other")
    return ", ".join(labels) if labels else "none"


def _close_stream_object(stream: Any, used_context_manager: bool) -> bool:
    """Best-effort teardown that surfaces native sounddevice close failures."""
    if stream is None:
        return True

    # sounddevice's context manager suppresses PortAudio errors by passing
    # ignore_errors=True. Use explicit stop/close calls for native streams.
    is_sounddevice_stream = type(stream).__module__.split(".", 1)[0] == "sounddevice"
    if used_context_manager and hasattr(stream, "__exit__") and not is_sounddevice_stream:
        try:
            stream.__exit__(None, None, None)
            return True
        except Exception:
            succeeded = False
    else:
        succeeded = True

    for method_name in ("stop", "close"):
        fn = getattr(stream, method_name, None)
        if callable(fn):
            try:
                if is_sounddevice_stream:
                    fn(ignore_errors=False)
                else:
                    fn()
            except Exception:
                # Do not skip close when stop reports an error.
                succeeded = False
    return succeeded


class MicrophoneSupervisor:
    """Single-owner supervisor for microphone capture, health monitoring, and recovery.

    The real-time PortAudio callback never acquires blocking locks, performs disk
    I/O, or touches loggers. Stream creation and closure are serialized under
    `_stream_lock` strictly off the callback thread.
    """

    def __init__(
        self,
        *,
        sample_rate: int,
        channels: int,
        blocksize: int,
        sd_getter: Callable[[], Any],
        input_device_getter: Callable[[], str],
        device_resolver: Callable[[str, str], Any],
        device_refresher: Callable[[str], Any] | None = None,
        device_probe_deferred: Callable[[Any], bool] | None = None,
        device_probe_waiter: Callable[[float], bool] | None = None,
        probe_guard_getter: Callable[[], Any] | None = None,
        on_frame: Callable[[Any, asyncio.AbstractEventLoop | None], None],
        notify: Callable[[str], None] | None = None,
        on_unreleased_stream: Callable[[], None] | None = None,
        audio_log: runtime_log.ComponentLogger | None = None,
        audio_rate_log: runtime_log.RateLimitedLogger | None = None,
        poll_interval_s: float = 0.1,
        retry_initial_s: float = 0.5,
        retry_max_s: float = 15.0,
        healthy_reset_s: float = 2.0,
        callback_stall_timeout_s: float = 5.0,
        status_error_threshold: int = 3,
        callback_error_threshold: int = 3,
    ) -> None:
        self._sample_rate = int(sample_rate)
        self._channels = int(channels)
        self._blocksize = int(blocksize)
        self._sd_getter = sd_getter
        self._input_device_getter = input_device_getter
        self._device_resolver = device_resolver
        self._device_refresher = device_refresher
        self._device_probe_deferred = device_probe_deferred or (lambda _value: False)
        self._device_probe_waiter = device_probe_waiter
        self._probe_guard_getter = probe_guard_getter
        self._on_frame = on_frame
        self._notify = notify or (lambda _msg: None)
        self._on_unreleased_stream = on_unreleased_stream
        self._audio_log = audio_log or runtime_log.get_logger("audio")
        self._audio_rate_log = audio_rate_log or runtime_log.RateLimitedLogger(
            self._audio_log, interval_s=5.0
        )

        self._poll_interval_s = max(0.01, float(poll_interval_s))
        self._retry_initial_s = max(0.01, float(retry_initial_s))
        self._retry_max_s = max(self._retry_initial_s, float(retry_max_s))
        self._healthy_reset_s = max(0.0, float(healthy_reset_s))
        self._callback_stall_timeout_s = max(0.0, float(callback_stall_timeout_s))
        self._status_error_threshold = max(1, int(status_error_threshold))
        self._callback_error_threshold = max(1, int(callback_error_threshold))

        self._stream_lock = threading.Lock()
        self._stream: Any = None
        self._stream_uses_ctx = False
        self._telemetry: _StreamTelemetry | None = None
        self._opening_gen = 0
        self._active_gen = 0

        self._state = MicState.STOPPED
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake_event: asyncio.Event | None = None
        self._done_event: asyncio.Event | None = None
        self._run_active = False
        self._stop_requested = False
        self._reload_requested = False
        self._opening_in_progress = False
        self._closing_in_progress = False
        self._worker_idle = threading.Event()
        self._worker_idle.set()
        self._inflight_worker: asyncio.Future[Any] | None = None
        self._failed_custom_device: Any = None
        self._prefer_default_on_retry = False

        # Observable counters for diagnostics and deterministic tests.
        self.open_attempts = 0
        self.recovery_count = 0

    def is_capture_busy(self) -> bool:
        """True while a live capture stream is open, opening, or closing."""
        with self._stream_lock:
            return (
                self._stream is not None or self._opening_in_progress or self._closing_in_progress
            )

    @property
    def state(self) -> MicState:
        return self._state

    @property
    def active(self) -> bool:
        with self._stream_lock:
            stream = self._stream
        if stream is None:
            return False
        try:
            return bool(getattr(stream, "active", True)) and not bool(
                getattr(stream, "stopped", False)
            )
        except Exception:
            return False

    def _wake_supervisor(self) -> None:
        loop = self._loop
        ev = self._wake_event
        if loop is None or ev is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            ev.set()
            return
        try:
            loop.call_soon_threadsafe(ev.set)
        except RuntimeError:
            pass

    def request_stop(self) -> None:
        """Signal the supervisor loop to stop and close its stream cleanly."""
        with self._stream_lock:
            self._stop_requested = True
            self._opening_gen += 1
            if self._telemetry is not None:
                self._telemetry.closing = True
        self._wake_supervisor()

    def request_reload(self) -> None:
        """Request immediate device re-resolution and stream reopen."""
        with self._stream_lock:
            if self._stop_requested:
                return
            self._reload_requested = True
        self._wake_supervisor()

    async def stop(self, timeout: float = 3.0) -> bool:
        """Request shutdown; return False if driver ownership outlives the deadline.

        A timed-out stop never detaches an in-flight worker or claims the stream
        is closed. The caller may abandon waiting and let process shutdown proceed.
        """
        self.request_stop()
        done_ev = self._done_event
        if self._run_active and done_ev is not None:
            try:
                await asyncio.wait_for(done_ev.wait(), timeout=max(0.1, float(timeout)))
            except asyncio.TimeoutError:
                return False
            except asyncio.CancelledError:
                raise
            return done_ev.is_set()
        self.emergency_close()
        return True

    def _mark_unreleased_stream(self) -> None:
        cb = self._on_unreleased_stream
        if cb is None:
            return
        try:
            cb()
        except Exception:
            pass

    def emergency_close(self) -> None:
        """Synchronized, idempotent fallback close used only when run() is inactive."""
        guard_ctx: Any = None
        if self._probe_guard_getter is not None:
            try:
                guard_ctx = self._probe_guard_getter()
            except Exception:
                guard_ctx = None
        with self._stream_lock:
            if (
                self._run_active
                or not self._worker_idle.is_set()
                or self._opening_in_progress
                or self._closing_in_progress
            ):
                return
            self._stop_requested = True
            self._opening_gen += 1
            self._active_gen = 0
            stream = self._stream
            used_ctx = self._stream_uses_ctx
            telemetry = self._telemetry
            self._stream = None
            self._stream_uses_ctx = False
            self._telemetry = None
            if telemetry is not None:
                telemetry.closing = True
            if stream is not None:
                self._closing_in_progress = True
        if stream is not None:
            closed = False
            try:
                if guard_ctx is not None:
                    with guard_ctx:
                        closed = _close_stream_object(stream, used_ctx)
                else:
                    closed = _close_stream_object(stream, used_ctx)
                if closed:
                    self._audio_log.info("Mic stream closed via emergency fallback")
                else:
                    self._mark_unreleased_stream()
                    self._audio_log.warning("Mic stream emergency close did not complete cleanly")
            except Exception as exc:
                self._mark_unreleased_stream()
                self._audio_log.exception_safe("Mic stream emergency close failed", exc)
            finally:
                with self._stream_lock:
                    self._closing_in_progress = False
        self._state = MicState.STOPPED

    def _make_callback(self, telemetry: _StreamTelemetry):
        def callback(indata, frames, _time_info, status) -> None:
            # Lock-free ownership guard: retire stale callbacks without blocking.
            if telemetry.closing or self._active_gen != telemetry.gen:
                return
            telemetry.last_callback_at = time.monotonic()
            telemetry.frames_received += int(frames or 0)
            if status:
                mask = _status_to_mask(status)
                telemetry.last_status_mask = mask
                if mask & _FLAG_INPUT_OVERFLOW:
                    telemetry.overflow += 1
                if mask & _FLAG_INPUT_UNDERFLOW:
                    telemetry.underflow += 1
                if mask & _FLAG_OTHER:
                    telemetry.other += 1
                    telemetry.consecutive_other += 1
                    if telemetry.consecutive_other >= self._status_error_threshold:
                        telemetry.status_threshold_tripped = True
                else:
                    telemetry.consecutive_other = 0
            else:
                telemetry.consecutive_other = 0

            try:
                self._on_frame(indata, self._loop)
            except Exception:
                telemetry.callback_errors += 1
                telemetry.consecutive_callback_errors += 1
                if telemetry.consecutive_callback_errors >= self._callback_error_threshold:
                    telemetry.callback_threshold_tripped = True
            else:
                telemetry.consecutive_callback_errors = 0

        return callback

    def _open_stream_sync(
        self, gen: int, *, refresh_devices: bool, prefer_default: bool = False
    ) -> tuple[bool, _StreamTelemetry | None, str | None]:
        """Resolve input device and open a single InputStream on a worker thread."""
        with self._stream_lock:
            if self._stop_requested or gen != self._opening_gen:
                return False, None, None
            if self._stream is not None or self._closing_in_progress:
                # Defensive guard: never open a second stream while one exists or is closing.
                return False, self._telemetry, None
            self._active_gen = gen
            telemetry = _StreamTelemetry(gen=gen)
            self._telemetry = telemetry

        try:
            sd_mod = self._sd_getter()
            if sd_mod is None or not hasattr(sd_mod, "InputStream"):
                with self._stream_lock:
                    if self._telemetry is telemetry:
                        self._telemetry = None
                        self._active_gen = 0
                return False, None, "sounddevice unavailable"

            guard_ctx: Any = None
            if self._probe_guard_getter is not None:
                try:
                    guard_ctx = self._probe_guard_getter()
                except Exception:
                    guard_ctx = None

            def _resolve_inputs() -> tuple[str, Any]:
                if refresh_devices and self._device_refresher is not None:
                    try:
                        self._device_refresher("input")
                    except Exception as exc:
                        self._audio_log.exception_safe(
                            "Input device refresh failed", exc, level=logging.WARNING
                        )

                name = ""
                try:
                    name = str(self._input_device_getter() or "").strip()
                except Exception as exc:
                    self._audio_log.exception_safe(
                        "Reading configured input device failed", exc, level=logging.WARNING
                    )

                try:
                    dev = self._device_resolver(name, "input")
                except Exception as exc:
                    self._audio_log.exception_safe(
                        "Input device resolution failed; using system default",
                        exc,
                        level=logging.WARNING,
                    )
                    dev = None
                return name, dev

            def _create_and_enter(dev: Any) -> tuple[Any, bool]:
                raw_stream = sd_mod.InputStream(
                    samplerate=self._sample_rate,
                    channels=self._channels,
                    dtype="int16",
                    blocksize=self._blocksize,
                    device=dev,
                    callback=callback,
                )
                try:
                    if hasattr(raw_stream, "__enter__"):
                        entered = raw_stream.__enter__()
                        return (entered if entered is not None else raw_stream), True
                    if hasattr(raw_stream, "start"):
                        raw_stream.start()
                    return raw_stream, False
                except Exception:
                    if not _close_stream_object(raw_stream, used_context_manager=False):
                        self._mark_unreleased_stream()
                    raise

            callback = self._make_callback(telemetry)

            def _resolve_and_open() -> tuple[bool, Any, bool, Any, str | None]:
                mic_name, mic_dev = _resolve_inputs()
                with self._stream_lock:
                    if self._stop_requested or gen != self._opening_gen:
                        return False, None, False, mic_dev, None

                if self._device_probe_deferred(mic_dev):
                    # A manual input test owns the device temporarily. Release
                    # the probe guard and retry when that test signals completion;
                    # this is not a reason to fall back to the system default.
                    return False, None, False, mic_dev, "manual_input_test_active"

                target_dev = mic_dev
                if prefer_default and mic_dev is not None:
                    print(
                        "[JARVIS] ⚠️  Configured input device failed health checks — using system default"
                    )
                    self._audio_log.warning(
                        "Configured custom mic failed health checks; trying system default"
                    )
                    self._notify("SYS: Configured microphone unhealthy — trying system default.")
                    target_dev = None

                mic_source = "custom" if mic_name else "system-default"
                self._audio_log.info(
                    f"Initializing mic stream (source={mic_source}, "
                    f"resolved={target_dev}, rate={self._sample_rate}, channels={self._channels}, "
                    f"blocksize={self._blocksize})"
                )
                if target_dev is not None:
                    print("[JARVIS] 🎤 Custom input device selected")

                stream_obj: Any = None
                used_ctx_flag = False
                chosen_dev = target_dev
                with self._stream_lock:
                    if self._stop_requested or gen != self._opening_gen:
                        return False, None, False, chosen_dev, None
                    self._opening_in_progress = True
                try:
                    try:
                        stream_obj, used_ctx_flag = _create_and_enter(target_dev)
                    except Exception as exc:
                        if target_dev is None or self._stop_requested or gen != self._opening_gen:
                            raise
                        print("[JARVIS] ⚠️  Configured input device failed — using system default")
                        self._audio_log.exception_safe(
                            "Configured custom mic failed; falling back to system default",
                            exc,
                            level=logging.WARNING,
                        )
                        self._notify(
                            "SYS: Configured microphone unavailable — using system default."
                        )
                        chosen_dev = None
                        stream_obj, used_ctx_flag = _create_and_enter(None)
                except Exception as exc:
                    print(f"[JARVIS] ❌ Mic stream error ({type(exc).__name__})")
                    self._audio_log.exception_safe("Mic stream failed", exc)
                    return False, None, False, chosen_dev, type(exc).__name__

                return True, stream_obj, used_ctx_flag, chosen_dev, None

            if guard_ctx is not None:
                with guard_ctx:
                    ok_open, stream, used_ctx, chosen_dev, fail_err = _resolve_and_open()
            else:
                ok_open, stream, used_ctx, chosen_dev, fail_err = _resolve_and_open()

            if not ok_open:
                telemetry.closing = True
                with self._stream_lock:
                    if self._telemetry is telemetry:
                        self._telemetry = None
                        self._active_gen = 0
                return False, None, fail_err

            # Re-check cancellation/shutdown after blocking device open returns.
            with self._stream_lock:
                if self._stop_requested or gen != self._opening_gen:
                    telemetry.closing = True
                    if self._telemetry is telemetry:
                        self._telemetry = None
                        self._active_gen = 0
                    stale_stream = stream
                else:
                    self._stream = stream
                    self._stream_uses_ctx = used_ctx
                    now = time.monotonic()
                    telemetry.opened_at = now
                    telemetry.last_callback_at = now
                    telemetry.resolved_device = chosen_dev
                    stale_stream = None

            if stale_stream is not None:
                if guard_ctx is not None:
                    with guard_ctx:
                        stale_closed = _close_stream_object(stale_stream, used_ctx)
                else:
                    stale_closed = _close_stream_object(stale_stream, used_ctx)
                if not stale_closed:
                    self._mark_unreleased_stream()
                return False, None, None

            print("[JARVIS] 🎤 Mic stream open")
            self._audio_log.info("Mic stream open")
            return True, telemetry, None
        finally:
            with self._stream_lock:
                self._opening_in_progress = False

    def _close_current_stream_sync(self) -> None:
        guard_ctx: Any = None
        if self._probe_guard_getter is not None:
            try:
                guard_ctx = self._probe_guard_getter()
            except Exception:
                guard_ctx = None
        with self._stream_lock:
            stream = self._stream
            used_ctx = self._stream_uses_ctx
            telemetry = self._telemetry
            self._stream = None
            self._stream_uses_ctx = False
            self._telemetry = None
            self._active_gen = 0
            if telemetry is not None:
                telemetry.closing = True
            if stream is not None:
                self._closing_in_progress = True
        if stream is not None:
            closed = False
            try:
                if guard_ctx is not None:
                    with guard_ctx:
                        closed = _close_stream_object(stream, used_ctx)
                else:
                    closed = _close_stream_object(stream, used_ctx)
                if telemetry is not None:
                    self._audio_log.info(
                        f"Mic stream closing (overflow={telemetry.overflow}, "
                        f"underflow={telemetry.underflow}, other={telemetry.other}, "
                        f"callback_errors={telemetry.callback_errors})"
                    )
                else:
                    self._audio_log.info("Mic stream closing")
                if not closed:
                    self._mark_unreleased_stream()
                    self._audio_log.warning("Mic stream cleanup did not complete cleanly")
            except Exception as exc:
                self._mark_unreleased_stream()
                self._audio_log.exception_safe("Mic stream close failed", exc)
            finally:
                with self._stream_lock:
                    self._closing_in_progress = False

    def _inspect_stream_health(
        self, telemetry: _StreamTelemetry, prev: dict[str, int]
    ) -> str | None:
        """Check status counters, active/stopped flags, and callback stalls.

        Returns a short non-sensitive failure reason string when recovery is
        required, or None while the stream remains usable.
        """
        ov = telemetry.overflow
        uf = telemetry.underflow
        ot = telemetry.other
        if ov != prev["ov"] or uf != prev["uf"] or ot != prev["ot"]:
            prev["ov"], prev["uf"], prev["ot"] = ov, uf, ot
            last_label = _format_status_mask(telemetry.last_status_mask)
            self._audio_rate_log.record(
                "portaudio_status",
                logging.WARNING,
                lambda sup, meta: (
                    f"PortAudio input status: overflow_total={int(meta.get('ov', 0))} "
                    f"underflow_total={int(meta.get('uf', 0))} "
                    f"other_total={int(meta.get('ot', 0))} "
                    f"last='{meta.get('last', '')}' (suppressed={sup})"
                ),
                ov=ov,
                uf=uf,
                ot=ot,
                last=last_label,
            )

        if telemetry.status_threshold_tripped or (
            telemetry.consecutive_other >= self._status_error_threshold
        ):
            self._audio_log.error(
                f"Mic stream PortAudio error threshold exceeded "
                f"(consecutive_other={telemetry.consecutive_other})"
            )
            return "portaudio_status_error"

        if telemetry.callback_threshold_tripped or (
            telemetry.consecutive_callback_errors >= self._callback_error_threshold
        ):
            self._audio_log.error(
                f"Mic stream callback error threshold exceeded "
                f"(consecutive_errors={telemetry.consecutive_callback_errors})"
            )
            return "callback_error"

        with self._stream_lock:
            stream = self._stream
        if stream is None:
            return "stream_missing"

        try:
            active = bool(getattr(stream, "active", True))
            stopped = bool(getattr(stream, "stopped", False))
        except Exception as exc:
            self._audio_log.exception_safe("Mic stream state probe failed", exc)
            return "stream_probe_failed"

        if not active or stopped:
            self._audio_log.error("Mic stream became inactive (device disconnected or stopped)")
            return "stream_inactive"

        if self._callback_stall_timeout_s > 0.0:
            silent_for = time.monotonic() - telemetry.last_callback_at
            if silent_for >= self._callback_stall_timeout_s:
                self._audio_log.error(f"Mic stream stalled (no callbacks for {silent_for:.2f}s)")
                return "callback_stalled"

        if ov != prev["logged_degraded_ov"] or uf != prev["logged_degraded_uf"]:
            prev["logged_degraded_ov"] = ov
            prev["logged_degraded_uf"] = uf
            self._state = MicState.DEGRADED
        elif self._state == MicState.DEGRADED:
            self._state = MicState.ACTIVE

        return None

    async def _sleep_or_wake(self, timeout_s: float) -> bool:
        """Sleep up to timeout_s unless woken early by stop or reload.

        Returns True if woken early by an event.
        """
        ev = self._wake_event
        if ev is None:
            await asyncio.sleep(timeout_s)
            return False
        if ev.is_set():
            ev.clear()
            return True
        try:
            await asyncio.wait_for(ev.wait(), timeout=timeout_s)
            ev.clear()
            return True
        except asyncio.TimeoutError:
            return False

    async def _run_in_worker(self, fn: Callable[[], Any]) -> Any:
        """Run a blocking driver call on the executor while retaining ownership."""
        loop = asyncio.get_running_loop()
        self._worker_idle.clear()

        def _wrapped() -> Any:
            try:
                return fn()
            finally:
                should_cleanup = False
                with self._stream_lock:
                    if self._stop_requested and not self._run_active and self._stream is not None:
                        should_cleanup = True
                if should_cleanup:
                    self._close_current_stream_sync()
                self._worker_idle.set()

        try:
            fut = loop.run_in_executor(None, _wrapped)
        except Exception:
            self._worker_idle.set()
            raise
        self._inflight_worker = fut
        try:
            return await asyncio.shield(fut)
        finally:
            if fut.done():
                self._inflight_worker = None

    async def _wait_for_inflight_worker(self) -> bool:
        """Await driver ownership to finish, returning whether cancellation occurred.

        Cancelling the coroutine awaiting an executor future cannot stop the
        synchronous driver call. Defer cancellation until ownership is released,
        then let the shutdown caller re-raise it after cleanup.
        """
        inflight = self._inflight_worker
        if inflight is None:
            return False

        cancellation_pending = False
        while not inflight.done():
            try:
                await asyncio.shield(inflight)
            except asyncio.CancelledError:
                # Keep waiting: the worker owns the driver until it returns.
                cancellation_pending = True
                continue
            except Exception:
                # The future is complete with an exception; ownership is released.
                break

        # Retrieve any worker exception and clear only the completed future we
        # waited for. A newer operation must never be cleared accidentally.
        try:
            inflight.result()
        except Exception:
            pass
        if self._inflight_worker is inflight and inflight.done():
            self._inflight_worker = None
        return cancellation_pending

    async def _drain_inflight_and_close_off_loop(self) -> None:
        """Drain driver work and close the stream before reporting shutdown."""
        cancellation_pending = False
        while True:
            cancellation_pending |= await self._wait_for_inflight_worker()

            # The worker wrapper sets this in its finally block. A completed
            # executor future should imply idle, but retain this guard so that
            # shutdown never reports completion based on a stale future state.
            while not self._worker_idle.is_set():
                wait_fut = asyncio.ensure_future(asyncio.to_thread(self._worker_idle.wait, 0.25))
                failed = False
                while not wait_fut.done():
                    try:
                        await asyncio.shield(wait_fut)
                    except asyncio.CancelledError:
                        cancellation_pending = True
                        continue
                    except Exception:
                        failed = True
                        break
                if failed and not self._worker_idle.is_set():
                    try:
                        await asyncio.sleep(0.05)
                    except asyncio.CancelledError:
                        cancellation_pending = True

            with self._stream_lock:
                has_stream = self._stream is not None
            if not has_stream:
                if cancellation_pending:
                    raise asyncio.CancelledError
                return

            try:
                await self._run_in_worker(self._close_current_stream_sync)
            except asyncio.CancelledError:
                # _run_in_worker has already submitted the close. Keep its
                # future tracked and finish cleanup before propagating cancellation.
                cancellation_pending = True
                continue
            except Exception:
                # Submission can fail if the executor is unavailable. The worker
                # is idle in that case, so retain the existing last-resort close.
                if self._worker_idle.is_set():
                    self._close_current_stream_sync()
                else:
                    continue

    async def run(self) -> None:
        """Supervise microphone capture across disconnects until stopped or cancelled."""
        loop = asyncio.get_running_loop()
        with self._stream_lock:
            if self._run_active:
                raise RuntimeError("MicrophoneSupervisor is already running")
            if self._stop_requested:
                self._done_event = asyncio.Event()
                self._done_event.set()
                return
            self._loop = loop
            self._wake_event = asyncio.Event()
            self._done_event = asyncio.Event()
            self._run_active = True

        retry_attempt = 0
        first_attempt = True
        outage_notified = False
        prefer_default = False

        try:
            while not self._stop_requested:
                with self._stream_lock:
                    reload_now = self._reload_requested
                    self._reload_requested = False
                    if reload_now:
                        retry_attempt = 0
                        prefer_default = False
                    self._opening_gen += 1
                    gen = self._opening_gen

                self._state = MicState.OPENING
                self.open_attempts += 1
                refresh_now = (not first_attempt) or reload_now
                default_now = prefer_default

                def _open_attempt(
                    g: int = gen,
                    r: bool = refresh_now,
                    pd: bool = default_now,
                ) -> tuple[bool, _StreamTelemetry | None, str | None]:
                    return self._open_stream_sync(g, refresh_devices=r, prefer_default=pd)

                opened, telemetry, fail_reason = await self._run_in_worker(_open_attempt)
                first_attempt = False

                if self._stop_requested:
                    break

                if not opened or telemetry is None:
                    prefer_default = False
                    if (
                        fail_reason == "manual_input_test_active"
                        and self._device_probe_waiter is not None
                    ):
                        # Wait in short, cancellable intervals without holding
                        # the input probe lock, then retry the configured device.
                        await asyncio.to_thread(
                            self._device_probe_waiter, self._poll_interval_s
                        )
                        continue
                    self._state = MicState.RECOVERING
                    self.recovery_count += 1
                    if not outage_notified:
                        outage_notified = True
                        if fail_reason == "sounddevice unavailable":
                            self._notify("SYS: Audio capture unavailable in this environment.")
                        else:
                            self._notify("SYS: Microphone unavailable — waiting to reconnect.")
                    delay = min(
                        self._retry_initial_s * (2 ** min(retry_attempt, 16)),
                        self._retry_max_s,
                    )
                    retry_attempt = min(retry_attempt + 1, 16)
                    self._audio_rate_log.record(
                        "mic_recovery_backoff",
                        logging.WARNING,
                        lambda sup, meta: (
                            f"Mic recovery retry scheduled (delay={float(meta.get('delay', 0.0)):.2f}s, "
                            f"attempt={int(meta.get('attempt', 0))}, suppressed={sup})"
                        ),
                        delay=delay,
                        attempt=retry_attempt,
                    )
                    await self._sleep_or_wake(delay)
                    continue

                self._state = MicState.ACTIVE
                if outage_notified:
                    outage_notified = False
                    self._notify("SYS: Microphone reconnected.")

                prev = {
                    "ov": 0,
                    "uf": 0,
                    "ot": 0,
                    "logged_degraded_ov": 0,
                    "logged_degraded_uf": 0,
                }
                failure_reason: str | None = None
                reload_triggered = False

                while not self._stop_requested:
                    if self._reload_requested:
                        reload_triggered = True
                        break

                    failure_reason = self._inspect_stream_health(telemetry, prev)
                    if failure_reason is not None:
                        break

                    if (time.monotonic() - telemetry.opened_at) >= self._healthy_reset_s:
                        retry_attempt = 0

                    await self._sleep_or_wake(self._poll_interval_s)

                await self._run_in_worker(self._close_current_stream_sync)

                if self._stop_requested:
                    break

                if reload_triggered:
                    self._audio_log.info("Reloading microphone stream for updated device settings")
                    retry_attempt = 0
                    prefer_default = False
                    continue

                if failure_reason is not None:
                    # If a custom device opened but failed health checks, try the
                    # system default on the next attempt; otherwise keep custom eligible.
                    prefer_default = telemetry.resolved_device is not None
                    self._state = MicState.RECOVERING
                    self.recovery_count += 1
                    if not outage_notified:
                        outage_notified = True
                        self._notify("SYS: Microphone disconnected — reconnecting.")
                    delay = min(
                        self._retry_initial_s * (2 ** min(retry_attempt, 16)),
                        self._retry_max_s,
                    )
                    retry_attempt = min(retry_attempt + 1, 16)
                    await self._sleep_or_wake(delay)

        except asyncio.CancelledError:
            self._audio_log.info("Mic stream task cancelled")
            raise
        finally:
            with self._stream_lock:
                self._stop_requested = True
                self._opening_gen += 1
            try:
                await self._drain_inflight_and_close_off_loop()
            finally:
                self._state = MicState.STOPPED
                with self._stream_lock:
                    self._run_active = False
                    if self._done_event is not None:
                        self._done_event.set()
                    self._wake_event = None
                    self._loop = None
