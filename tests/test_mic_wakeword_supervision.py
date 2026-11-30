"""Focused unit and regression tests for Phase 2 mic & wake-word supervision."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from google.genai import types as genai_types  # noqa: E402

import main as app_main  # noqa: E402
from core import audio_devices, runtime_log  # noqa: E402
from core.echo import EchoGuard  # noqa: E402
from core.mic_supervisor import MicrophoneSupervisor, MicState  # noqa: E402
from core.wake_word import WakeWordDetector  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_runtime_logging(tmp_path: Path):
    """Ensure every test uses an isolated log directory and tears down cleanly."""
    log_dir = tmp_path / "logs"
    runtime_log.init_logging(log_dir=log_dir, max_bytes=65_536, backup_count=2, force=True)
    yield log_dir
    runtime_log.shutdown_logging()


def _read_all_logs(log_dir: Path) -> str:
    parts: list[str] = []
    for p in sorted(log_dir.glob("openagent.log*")):
        parts.append(p.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


class _TrackedFakeStream:
    """Hardware-free InputStream mock supporting context-manager and callback pumping."""

    def __init__(
        self,
        tracker: list[_TrackedFakeStream],
        *,
        callback: Any,
        device: Any = None,
        enter_error: Exception | None = None,
        initial_active: bool = True,
        emit_on_enter: tuple[np.ndarray, Any] | None = None,
    ) -> None:
        self._tracker = tracker
        self.callback = callback
        self.device = device
        self._enter_error = enter_error
        self.active = initial_active
        self.stopped = False
        self.entered = False
        self.exited = False
        self.closed = False
        self.close_count = 0
        self._tracker.append(self)
        self._emit_on_enter = emit_on_enter

    def __enter__(self):
        if self._enter_error is not None:
            raise self._enter_error
        self.entered = True
        if self._emit_on_enter is not None:
            frame, status = self._emit_on_enter
            self.callback(frame, len(frame), None, status)
        return self

    def __exit__(self, *_a):
        self.exited = True
        self.active = False
        self.stopped = True
        self.closed = True
        self.close_count += 1
        return False

    def stop(self) -> None:
        self.active = False
        self.stopped = True

    def close(self) -> None:
        self.closed = True
        self.close_count += 1

    def push_frame(self, value: int = 100, n: int = 1024, status: Any = None) -> None:
        frame = np.full((n, 1), value, dtype=np.int16)
        self.callback(frame, n, None, status)


def test_echo_guard_concurrent_note_output_and_is_user_speech() -> None:
    guard = EchoGuard()
    errors: list[BaseException] = []
    stop = threading.Event()
    pcm_out = np.full(2400, 800, dtype=np.int16)
    pcm_in = np.full(1024, 900, dtype=np.int16)

    def writer() -> None:
        try:
            for idx in range(80):
                guard.note_output(pcm_out, 24000, 0.5)
                if idx % 20 == 0:
                    guard.reset()
                time.sleep(0.001)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
        finally:
            stop.set()

    def reader() -> None:
        try:
            while not stop.is_set():
                res = guard.is_user_speech(pcm_in, 16000, 0.4)
                assert isinstance(res, bool)
                _ = guard.has_history
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t_w = threading.Thread(target=writer)
    t_r = threading.Thread(target=reader)
    t_w.start()
    t_r.start()
    t_w.join(timeout=5.0)
    t_r.join(timeout=5.0)

    assert not errors
    assert isinstance(guard._hist, tuple)


def test_audio_devices_serializes_concurrent_prefetch_and_list_devices() -> None:
    query_calls = 0
    started = threading.Event()
    release = threading.Event()

    def slow_query() -> dict[str, list[str]]:
        nonlocal query_calls
        query_calls += 1
        started.set()
        release.wait(timeout=2.0)
        return {"input": ["USB Mic"], "output": ["Speakers"]}

    with (
        patch.object(audio_devices, "_cache", None),
        patch.object(audio_devices, "_query", side_effect=slow_query),
    ):
        audio_devices.prefetch()
        assert started.wait(timeout=2.0)

        results: list[list[str]] = []

        def caller() -> None:
            results.append(audio_devices.list_devices("input"))

        t = threading.Thread(target=caller)
        t.start()
        time.sleep(0.05)
        release.set()
        t.join(timeout=2.0)

        assert query_calls == 1
        assert results == [["USB Mic"]]


def test_wake_word_detector_stop_with_full_queue_joins_without_inference_error(
    tmp_path: Path,
) -> None:
    log_dir = tmp_path / "wake_stop"
    runtime_log.init_logging(log_dir=log_dir, force=True)

    predict_entered = threading.Event()
    predict_release = threading.Event()

    class SlowModel:
        def __init__(self, **_kw):
            pass

        def predict(self, _frame):
            predict_entered.set()
            predict_release.wait(timeout=2.0)
            return {"hey_jarvis": 0.01}

        def reset(self):
            pass

    fake_mod = SimpleNamespace(Model=SlowModel)
    with patch.dict(
        sys.modules, {"openwakeword": SimpleNamespace(), "openwakeword.model": fake_mod}
    ):
        det = WakeWordDetector(
            on_detect=lambda: None,
            logger=lambda _m: None,
            notify=lambda _m: None,
        )
        assert det.start() is True
        frame = np.zeros(1024, dtype=np.int16)
        # First frame enters predict(); remaining frames fill the bounded queue.
        for _ in range(55):
            det.feed(frame)
        assert predict_entered.wait(timeout=2.0)

        stop_thread = threading.Thread(target=det.stop)
        stop_thread.start()
        time.sleep(0.05)
        predict_release.set()
        stop_thread.join(timeout=3.0)

        assert det._thread is None
        assert det._model is None
        assert det.ready is False

    runtime_log.shutdown_logging()
    contents = _read_all_logs(log_dir)
    assert "Wake inference error" not in contents
    assert "Detector thread exited cleanly" in contents


def test_mic_supervisor_inactive_stream_recovers_without_leaks(tmp_path: Path) -> None:
    log_dir = tmp_path / "inactive_rec"
    runtime_log.init_logging(log_dir=log_dir, force=True)

    streams: list[_TrackedFakeStream] = []
    frames_seen: list[int] = []
    notices: list[str] = []

    def make_stream(**kwargs):
        return _TrackedFakeStream(streams, callback=kwargs["callback"], device=kwargs.get("device"))

    fake_sd = SimpleNamespace(InputStream=make_stream)
    sup = MicrophoneSupervisor(
        sample_rate=16000,
        channels=1,
        blocksize=1024,
        sd_getter=lambda: fake_sd,
        input_device_getter=lambda: "",
        device_resolver=lambda _name, _kind: None,
        on_frame=lambda indata, _loop: frames_seen.append(len(indata)),
        notify=notices.append,
        poll_interval_s=0.02,
        retry_initial_s=0.02,
        retry_max_s=0.05,
        healthy_reset_s=0.1,
        callback_stall_timeout_s=0.0,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run())
        for _ in range(50):
            if len(streams) == 1 and streams[0].entered:
                break
            await asyncio.sleep(0.01)
        assert len(streams) == 1
        streams[0].push_frame()
        streams[0].active = False

        for _ in range(60):
            if len(streams) >= 2 and streams[1].entered:
                break
            await asyncio.sleep(0.01)
        assert len(streams) == 2
        assert streams[0].exited is True
        assert streams[0].close_count == 1
        streams[1].push_frame()
        assert len(frames_seen) == 2

        await sup.stop()
        await task

    asyncio.run(scenario())
    runtime_log.shutdown_logging()

    assert sup.state == MicState.STOPPED
    assert all(s.close_count == 1 for s in streams)
    contents = _read_all_logs(log_dir)
    assert "Mic stream became inactive" in contents
    assert any("reconnected" in m.lower() for m in notices)


def test_mic_supervisor_portaudio_status_transient_vs_persistent_errors(
    tmp_path: Path,
) -> None:
    log_dir = tmp_path / "pa_status"
    runtime_log.init_logging(log_dir=log_dir, force=True)

    streams: list[_TrackedFakeStream] = []
    secret_device_name = "MyPrivateUSBHeadset-9988"

    def make_stream(**kwargs):
        return _TrackedFakeStream(streams, callback=kwargs["callback"], device=kwargs.get("device"))

    fake_sd = SimpleNamespace(InputStream=make_stream)
    sup = MicrophoneSupervisor(
        sample_rate=16000,
        channels=1,
        blocksize=1024,
        sd_getter=lambda: fake_sd,
        input_device_getter=lambda: secret_device_name,
        device_resolver=lambda _name, _kind: 3,
        on_frame=lambda _indata, _loop: None,
        poll_interval_s=0.02,
        retry_initial_s=0.02,
        retry_max_s=0.05,
        callback_stall_timeout_s=0.0,
        status_error_threshold=3,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run())
        for _ in range(50):
            if len(streams) == 1 and streams[0].entered:
                break
            await asyncio.sleep(0.01)

        # Transient input overflow logs warning but keeps stream 0 alive.
        streams[0].push_frame(status=SimpleNamespace(input_overflow=True, input_underflow=False))
        await asyncio.sleep(0.06)
        assert len(streams) == 1

        # 3 consecutive 'other' PortAudio errors trigger clean recovery.
        err_status = SimpleNamespace(input_overflow=False, input_underflow=False)
        for _ in range(3):
            streams[0].push_frame(status=err_status)

        for _ in range(60):
            if len(streams) >= 2 and streams[1].entered:
                break
            await asyncio.sleep(0.01)

        assert len(streams) == 2
        assert streams[0].exited is True
        await sup.stop()
        await task

    asyncio.run(scenario())
    runtime_log.shutdown_logging()

    contents = _read_all_logs(log_dir)
    assert "PortAudio input status: overflow_total=1" in contents
    assert "Mic stream PortAudio error threshold exceeded" in contents
    assert secret_device_name not in contents


def test_mic_supervisor_callback_stall_detection_and_recovery(tmp_path: Path) -> None:
    log_dir = tmp_path / "stall"
    runtime_log.init_logging(log_dir=log_dir, force=True)

    streams: list[_TrackedFakeStream] = []

    def make_stream(**kwargs):
        return _TrackedFakeStream(streams, callback=kwargs["callback"], device=kwargs.get("device"))

    fake_sd = SimpleNamespace(InputStream=make_stream)
    sup = MicrophoneSupervisor(
        sample_rate=16000,
        channels=1,
        blocksize=1024,
        sd_getter=lambda: fake_sd,
        input_device_getter=lambda: "",
        device_resolver=lambda _name, _kind: None,
        on_frame=lambda _indata, _loop: None,
        poll_interval_s=0.02,
        retry_initial_s=0.02,
        retry_max_s=0.04,
        callback_stall_timeout_s=0.08,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run())
        for _ in range(60):
            if len(streams) >= 2 and streams[1].entered:
                break
            await asyncio.sleep(0.02)
        assert len(streams) >= 2
        assert streams[0].exited is True
        await sup.stop()
        await task

    asyncio.run(scenario())
    runtime_log.shutdown_logging()

    contents = _read_all_logs(log_dir)
    assert "Mic stream stalled" in contents


def test_mic_supervisor_device_unplug_backoff_and_replug_recovery() -> None:
    streams: list[_TrackedFakeStream] = []
    mic_available = {"ok": False}
    refresh_calls = 0

    def refresh(_kind: str) -> list[str]:
        nonlocal refresh_calls
        refresh_calls += 1
        return ["USB Mic"] if mic_available["ok"] else []

    def make_stream(**kwargs):
        if not mic_available["ok"]:
            raise OSError("PortAudioError: Device unavailable")
        return _TrackedFakeStream(streams, callback=kwargs["callback"], device=kwargs.get("device"))

    fake_sd = SimpleNamespace(InputStream=make_stream)
    sup = MicrophoneSupervisor(
        sample_rate=16000,
        channels=1,
        blocksize=1024,
        sd_getter=lambda: fake_sd,
        input_device_getter=lambda: "",
        device_resolver=lambda _name, _kind: None,
        device_refresher=refresh,
        on_frame=lambda _indata, _loop: None,
        poll_interval_s=0.02,
        retry_initial_s=0.02,
        retry_max_s=0.05,
        callback_stall_timeout_s=0.0,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run())
        for _ in range(40):
            if sup.open_attempts >= 2 and sup.state == MicState.RECOVERING:
                break
            await asyncio.sleep(0.02)

        assert sup.state == MicState.RECOVERING
        assert streams == []
        assert refresh_calls >= 1

        mic_available["ok"] = True
        for _ in range(60):
            if len(streams) == 1 and streams[0].entered and sup.state == MicState.ACTIVE:
                break
            await asyncio.sleep(0.02)

        assert len(streams) == 1
        assert sup.state == MicState.ACTIVE
        await sup.stop()
        await task

    asyncio.run(scenario())
    assert streams[0].close_count == 1


def test_mic_supervisor_repeated_enter_failures_leak_zero_streams_and_fast_stop() -> None:
    streams: list[_TrackedFakeStream] = []

    def make_stream(**kwargs):
        return _TrackedFakeStream(
            streams,
            callback=kwargs["callback"],
            device=kwargs.get("device"),
            enter_error=RuntimeError("driver busy"),
        )

    fake_sd = SimpleNamespace(InputStream=make_stream)
    sup = MicrophoneSupervisor(
        sample_rate=16000,
        channels=1,
        blocksize=1024,
        sd_getter=lambda: fake_sd,
        input_device_getter=lambda: "",
        device_resolver=lambda _name, _kind: None,
        on_frame=lambda _indata, _loop: None,
        poll_interval_s=0.02,
        retry_initial_s=0.02,
        retry_max_s=0.05,
        callback_stall_timeout_s=0.0,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run())
        for _ in range(50):
            if sup.open_attempts >= 3:
                break
            await asyncio.sleep(0.02)
        await sup.stop(timeout=1.0)
        await task

    asyncio.run(scenario())
    assert len(streams) >= 3
    assert all(s.close_count == 1 for s in streams)


def test_mic_supervisor_shutdown_during_long_backoff_and_inflight_open() -> None:
    # 1) Immediate wakeup while sleeping in long recovery backoff
    fake_sd_fail = SimpleNamespace(
        InputStream=lambda **_kw: (_ for _ in ()).throw(OSError("no mic"))
    )
    sup1 = MicrophoneSupervisor(
        sample_rate=16000,
        channels=1,
        blocksize=1024,
        sd_getter=lambda: fake_sd_fail,
        input_device_getter=lambda: "",
        device_resolver=lambda _name, _kind: None,
        on_frame=lambda _indata, _loop: None,
        retry_initial_s=10.0,
        retry_max_s=15.0,
    )

    async def run_backoff_shutdown() -> float:
        task = asyncio.create_task(sup1.run())
        for _ in range(40):
            if sup1.state == MicState.RECOVERING:
                break
            await asyncio.sleep(0.01)
        assert sup1.state == MicState.RECOVERING
        t0 = time.monotonic()
        await sup1.stop(timeout=2.0)
        await task
        return time.monotonic() - t0

    elapsed = asyncio.run(run_backoff_shutdown())
    assert elapsed < 1.0
    assert sup1.state == MicState.STOPPED

    # 2) Stop/cancel while _open_stream_sync is mid-flight in asyncio.to_thread
    streams: list[_TrackedFakeStream] = []
    open_entered = threading.Event()
    open_release = threading.Event()

    def slow_stream(**kwargs):
        open_entered.set()
        open_release.wait(timeout=2.0)
        return _TrackedFakeStream(streams, callback=kwargs["callback"], device=kwargs.get("device"))

    sup2 = MicrophoneSupervisor(
        sample_rate=16000,
        channels=1,
        blocksize=1024,
        sd_getter=lambda: SimpleNamespace(InputStream=slow_stream),
        input_device_getter=lambda: "",
        device_resolver=lambda _name, _kind: None,
        on_frame=lambda _indata, _loop: None,
    )

    async def run_inflight_cancel() -> None:
        task = asyncio.create_task(sup2.run())
        await asyncio.to_thread(open_entered.wait, 2.0)
        sup2.request_stop()
        open_release.set()
        await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(run_inflight_cancel())
    assert len(streams) == 1
    assert streams[0].close_count == 1


class _HeadlessUI:
    """Minimal thread-safe JarvisUI stand-in for JarvisLive integration tests."""

    def __init__(self) -> None:
        self.muted = False
        self.current_file: str | None = None
        self.logs: list[str] = []
        self.states: list[str] = []
        self.levels: list[float] = []
        self.screen_sharing_states: list[bool] = []
        self.on_push_to_talk = None
        self.ptt_hold = None
        self.on_text_command = None
        self.on_remote_clicked = None
        self.on_interrupt = None
        self.on_voice_change = None
        self.on_audio_device_change = None
        self.on_screen_share_toggle = None
        self.get_plugins = None
        self.get_plugin_settings = None
        self.tool_catalog = None
        self.run_tool = None
        self.wake_is_ready = None
        self.wake_get_state = None
        self.on_wake_toggle = None
        self.on_wake_manual = None
        self.on_wake_install = None
        self.request_say = None
        self._win = SimpleNamespace(_ready=True)

    def write_log(self, text: str) -> None:
        self.logs.append(text)

    def set_state(self, state: str) -> None:
        self.states.append(state)

    def set_audio_level(self, level: float) -> None:
        self.levels.append(float(level))

    def set_screen_sharing(self, active: bool) -> None:
        self.screen_sharing_states.append(bool(active))

    def show_confirm(self, _title: str, _detail: str) -> None:
        pass

    def hide_confirm(self) -> None:
        pass

    def prompt_reconfig(self) -> None:
        pass


class _FakeGeminiSession:
    def __init__(self) -> None:
        self.audio_calls: list[genai_types.Blob] = []

    async def send_realtime_input(self, **kwargs) -> None:
        audio = kwargs.get("audio")
        if audio is not None:
            self.audio_calls.append(audio)

    async def send_client_content(self, **_kwargs) -> None:
        pass

    async def send_tool_response(self, **_kwargs) -> None:
        pass

    async def receive(self):
        if False:
            yield None


def _make_live_jarvis(
    ui: _HeadlessUI,
    *,
    wake_enabled: bool = False,
    sup_overrides: dict[str, Any] | None = None,
) -> app_main.JarvisLive:
    with (
        patch.object(app_main, "get_wake_word_enabled", return_value=wake_enabled),
        patch.object(app_main, "get_push_to_talk_enabled", return_value=False),
    ):
        jarvis = app_main.JarvisLive(ui)  # type: ignore[arg-type]
    overrides = {
        "poll_interval_s": 0.02,
        "retry_initial_s": 0.02,
        "retry_max_s": 0.05,
        "healthy_reset_s": 0.1,
        "callback_stall_timeout_s": 0.0,
    }
    if sup_overrides:
        overrides.update(sup_overrides)
    jarvis._mic_supervisor = jarvis._build_mic_supervisor(**overrides)
    return jarvis


async def _idle_loop() -> None:
    while True:
        await asyncio.sleep(0.05)


def _fast_backoff_fn(jarvis_obj: app_main.JarvisLive):
    async def _wait(_delay: float) -> bool:
        await asyncio.sleep(0.01)
        return bool(jarvis_obj._shutdown_event and jarvis_obj._shutdown_event.is_set())

    return _wait


def test_jarvis_live_gemini_disconnect_keeps_mic_and_wakeword_active() -> None:
    ui = _HeadlessUI()
    jarvis = _make_live_jarvis(ui, wake_enabled=True)
    jarvis._conn_backoff = 0.25

    streams: list[_TrackedFakeStream] = []
    sessions: list[_FakeGeminiSession] = []
    session1_dropped = asyncio.Event()
    allow_session2 = asyncio.Event()
    session2_ready = asyncio.Event()

    class _WakeFakeModel:
        def __init__(self, **_kw) -> None:
            pass

        def predict(self, frame) -> dict[str, float]:
            val = int(frame[0]) if len(frame) else 0
            return {"hey_jarvis": 0.92 if val == 777 else 0.01}

        def reset(self) -> None:
            pass

    class _FakeSessionCtx:
        def __init__(self, idx: int) -> None:
            self._idx = idx

        async def __aenter__(self):
            if self._idx == 1:
                await allow_session2.wait()
            sess = _FakeGeminiSession()
            sessions.append(sess)
            if self._idx == 1:
                session2_ready.set()
            return sess

        async def __aexit__(self, *_a):
            return False

    recv_idx = {"n": 0}

    async def _fake_recv() -> None:
        idx = recv_idx["n"]
        recv_idx["n"] += 1
        if idx == 0:
            await asyncio.sleep(0.04)
            session1_dropped.set()
            raise OSError("ws closed")
        while True:
            await asyncio.sleep(0.05)

    def make_stream(**kwargs):
        return _TrackedFakeStream(streams, callback=kwargs["callback"], device=kwargs.get("device"))

    fake_sd = SimpleNamespace(InputStream=make_stream)
    fake_oww = SimpleNamespace(Model=_WakeFakeModel)

    async def scenario() -> None:
        with (
            patch.dict(
                sys.modules,
                {"openwakeword": SimpleNamespace(), "openwakeword.model": fake_oww},
            ),
            patch.object(app_main, "sd", fake_sd),
            patch.object(app_main, "get_input_device", return_value=""),
            patch.object(app_main.audio_devices, "resolve", return_value=None),
            patch.object(app_main.audio_devices, "configure"),
            patch.object(app_main.audio_devices, "prefetch"),
            patch.object(app_main, "_gemini_usable", return_value=True),
            patch.object(app_main, "get_brief_enabled", return_value=False),
            patch("dashboard.server.DashboardServer", side_effect=RuntimeError("no dashboard")),
            patch.object(jarvis, "_resolve_engine_caps", return_value=None),
            patch.object(jarvis, "_build_config", return_value=MagicMock()),
            patch.object(
                jarvis,
                "_open_session",
                side_effect=[_FakeSessionCtx(0), _FakeSessionCtx(1)],
            ),
            patch.object(jarvis, "_play_audio", side_effect=_idle_loop),
            patch.object(jarvis, "_receive_audio", side_effect=_fake_recv),
            patch.object(jarvis, "_run_system_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_background_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_proactive_mode", side_effect=_idle_loop),
            patch.object(
                jarvis,
                "_wait_backoff_or_shutdown",
                side_effect=_fast_backoff_fn(jarvis),
            ),
        ):
            run_task = asyncio.create_task(jarvis.run())

            # Wait until session 1 connects and disconnects.
            await asyncio.wait_for(session1_dropped.wait(), timeout=3.0)
            for _ in range(40):
                if jarvis.session is None and jarvis.out_queue is None:
                    break
                await asyncio.sleep(0.01)

            assert len(streams) == 1
            assert streams[0].active is True
            assert streams[0].exited is False
            assert jarvis.session is None
            assert jarvis.out_queue is None
            assert jarvis._awake is False

            # Pump wake-word frames WHILE Gemini is disconnected.
            streams[0].push_frame(value=0)
            streams[0].push_frame(value=777)
            for _ in range(60):
                if jarvis._awake:
                    break
                await asyncio.sleep(0.02)
            assert jarvis._awake is True

            # Allow session 2 to connect; wake state must stay AWAKE and stream intact.
            allow_session2.set()
            await asyncio.wait_for(session2_ready.wait(), timeout=3.0)
            for _ in range(40):
                if jarvis.session is sessions[1] and jarvis.out_queue is not None:
                    break
                await asyncio.sleep(0.01)

            assert len(streams) == 1
            assert jarvis._awake is True

            # Audio pushed after reconnect flows into session 2 (speaking amplitude > echo-tail noise floor).
            streams[0].push_frame(value=600)
            for _ in range(40):
                if sessions[1].audio_calls:
                    break
                await asyncio.sleep(0.01)
            assert len(sessions[1].audio_calls) == 1
            assert sessions[1].audio_calls[0].mime_type == "audio/pcm"

            jarvis.finish()
            await asyncio.wait_for(run_task, timeout=3.0)

    asyncio.run(scenario())
    assert len(streams) == 1
    assert streams[0].close_count == 1
    assert jarvis._wake_detector is not None
    assert jarvis._wake_detector._thread is None


def test_jarvis_live_multiple_reconnects_never_duplicate_mic_stream() -> None:
    ui = _HeadlessUI()
    jarvis = _make_live_jarvis(ui, wake_enabled=False)
    jarvis._conn_backoff = 0.02

    streams: list[_TrackedFakeStream] = []
    max_concurrent_streams = 0
    sessions: list[_FakeGeminiSession] = []
    session3_ready = asyncio.Event()

    class _FakeSessionCtx:
        def __init__(self, idx: int) -> None:
            self._idx = idx

        async def __aenter__(self):
            s = _FakeGeminiSession()
            sessions.append(s)
            if self._idx == 2:
                session3_ready.set()
            return s

        async def __aexit__(self, *_a):
            return False

    recv_idx = {"n": 0}

    async def _fake_recv() -> None:
        idx = recv_idx["n"]
        recv_idx["n"] += 1
        if idx == 0:
            await asyncio.sleep(0.02)
            raise app_main._ReconnectSignal(keep_context=True)
        if idx == 1:
            await asyncio.sleep(0.02)
            raise ConnectionResetError("dropped")
        while True:
            await asyncio.sleep(0.05)

    def make_stream(**kwargs):
        nonlocal max_concurrent_streams
        st = _TrackedFakeStream(streams, callback=kwargs["callback"], device=kwargs.get("device"))
        active_now = sum(1 for item in streams if not item.closed)
        max_concurrent_streams = max(max_concurrent_streams, active_now)
        return st

    fake_sd = SimpleNamespace(InputStream=make_stream)

    async def scenario() -> None:
        with (
            patch.object(app_main, "sd", fake_sd),
            patch.object(app_main, "get_input_device", return_value=""),
            patch.object(app_main.audio_devices, "resolve", return_value=None),
            patch.object(app_main.audio_devices, "configure"),
            patch.object(app_main.audio_devices, "prefetch"),
            patch.object(app_main, "_gemini_usable", return_value=True),
            patch.object(app_main, "get_brief_enabled", return_value=False),
            patch("dashboard.server.DashboardServer", side_effect=RuntimeError("no dashboard")),
            patch.object(jarvis, "_resolve_engine_caps", return_value=None),
            patch.object(jarvis, "_build_config", return_value=MagicMock()),
            patch.object(
                jarvis,
                "_open_session",
                side_effect=[_FakeSessionCtx(0), _FakeSessionCtx(1), _FakeSessionCtx(2)],
            ),
            patch.object(jarvis, "_play_audio", side_effect=_idle_loop),
            patch.object(jarvis, "_receive_audio", side_effect=_fake_recv),
            patch.object(jarvis, "_run_system_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_background_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_proactive_mode", side_effect=_idle_loop),
            patch.object(
                jarvis,
                "_wait_backoff_or_shutdown",
                side_effect=_fast_backoff_fn(jarvis),
            ),
        ):
            run_task = asyncio.create_task(jarvis.run())
            await asyncio.wait_for(session3_ready.wait(), timeout=3.0)
            assert len(sessions) == 3
            assert len(streams) == 1
            assert max_concurrent_streams == 1
            jarvis.finish()
            await asyncio.wait_for(run_task, timeout=3.0)

    asyncio.run(scenario())
    assert len(streams) == 1
    assert streams[0].close_count == 1


def test_jarvis_live_mic_failure_does_not_kill_gemini_session_and_recovers() -> None:
    ui = _HeadlessUI()
    jarvis = _make_live_jarvis(ui, wake_enabled=False)

    streams: list[_TrackedFakeStream] = []
    open_calls = 0
    sessions: list[_FakeGeminiSession] = []
    session_ready = asyncio.Event()

    class _FakeSessionCtx:
        async def __aenter__(self):
            s = _FakeGeminiSession()
            sessions.append(s)
            session_ready.set()
            return s

        async def __aexit__(self, *_a):
            return False

    def make_stream(**kwargs):
        nonlocal open_calls
        open_calls += 1
        if open_calls == 2:
            raise OSError("PortAudioError: device temporarily unplugged")
        return _TrackedFakeStream(streams, callback=kwargs["callback"], device=kwargs.get("device"))

    fake_sd = SimpleNamespace(InputStream=make_stream)

    async def scenario() -> None:
        with (
            patch.object(app_main, "sd", fake_sd),
            patch.object(app_main, "get_input_device", return_value=""),
            patch.object(app_main.audio_devices, "resolve", return_value=None),
            patch.object(app_main.audio_devices, "list_devices", return_value=[]),
            patch.object(app_main.audio_devices, "configure"),
            patch.object(app_main.audio_devices, "prefetch"),
            patch.object(app_main, "_gemini_usable", return_value=True),
            patch.object(app_main, "get_brief_enabled", return_value=False),
            patch("dashboard.server.DashboardServer", side_effect=RuntimeError("no dashboard")),
            patch.object(jarvis, "_resolve_engine_caps", return_value=None),
            patch.object(jarvis, "_build_config", return_value=MagicMock()),
            patch.object(jarvis, "_open_session", return_value=_FakeSessionCtx()),
            patch.object(jarvis, "_play_audio", side_effect=_idle_loop),
            patch.object(jarvis, "_receive_audio", side_effect=_idle_loop),
            patch.object(jarvis, "_run_system_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_background_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_proactive_mode", side_effect=_idle_loop),
        ):
            run_task = asyncio.create_task(jarvis.run())
            await asyncio.wait_for(session_ready.wait(), timeout=3.0)
            for _ in range(40):
                if len(streams) == 1 and streams[0].entered:
                    break
                await asyncio.sleep(0.01)

            # Simulate physical mic disconnect while Gemini session stays open.
            streams[0].active = False
            for _ in range(80):
                if len(streams) == 2 and streams[1].entered:
                    break
                await asyncio.sleep(0.02)

            assert len(sessions) == 1
            assert jarvis.session is sessions[0]
            assert len(streams) == 2
            assert streams[0].close_count == 1

            # Recovered mic delivers audio directly to the unbroken Gemini session.
            streams[1].push_frame(value=250)
            for _ in range(40):
                if sessions[0].audio_calls:
                    break
                await asyncio.sleep(0.01)
            assert len(sessions[0].audio_calls) == 1

            jarvis.finish()
            await asyncio.wait_for(run_task, timeout=3.0)

    asyncio.run(scenario())
    assert all(s.close_count == 1 for s in streams)


def test_jarvis_live_closed_loop_callback_and_early_wake_preserved() -> None:
    ui = _HeadlessUI()
    jarvis = _make_live_jarvis(ui, wake_enabled=True)

    # 1) _handle_mic_frame ignores RuntimeError from a closing event loop cleanly.
    jarvis._awake = True
    jarvis.out_queue = asyncio.Queue(maxsize=4)
    closed_like_loop = SimpleNamespace(
        is_closed=lambda: False,
        call_soon_threadsafe=lambda *_a, **_kw: (_ for _ in ()).throw(
            RuntimeError("Event loop is closed")
        ),
    )
    frame = np.full((1024, 1), 100, dtype=np.int16)
    app_main.JarvisLive._handle_mic_frame(jarvis, frame, closed_like_loop)  # type: ignore[arg-type]

    # 2) Waking before first Gemini connection completes stays awake on connect.
    streams: list[_TrackedFakeStream] = []
    sessions: list[_FakeGeminiSession] = []
    connect_attempt = {"n": 0}
    session_ready = asyncio.Event()

    class _WakeFakeModel:
        def __init__(self, **_kw) -> None:
            pass

        def predict(self, _frame) -> dict[str, float]:
            return {"hey_jarvis": 0.95}

        def reset(self) -> None:
            pass

    class _FakeSessionCtx:
        async def __aenter__(self):
            s = _FakeGeminiSession()
            sessions.append(s)
            session_ready.set()
            return s

        async def __aexit__(self, *_a):
            return False

    def open_session_side_effect(*_a, **_kw):
        connect_attempt["n"] += 1
        if connect_attempt["n"] == 1:
            raise OSError("offline at startup")
        return _FakeSessionCtx()

    fake_sd = SimpleNamespace(
        InputStream=lambda **kw: _TrackedFakeStream(
            streams, callback=kw["callback"], device=kw.get("device")
        )
    )
    fake_oww = SimpleNamespace(Model=_WakeFakeModel)

    async def scenario() -> None:
        jarvis2 = _make_live_jarvis(_HeadlessUI(), wake_enabled=True)
        jarvis2._conn_backoff = 0.2
        with (
            patch.dict(
                sys.modules,
                {"openwakeword": SimpleNamespace(), "openwakeword.model": fake_oww},
            ),
            patch.object(app_main, "sd", fake_sd),
            patch.object(app_main, "get_input_device", return_value=""),
            patch.object(app_main.audio_devices, "resolve", return_value=None),
            patch.object(app_main.audio_devices, "configure"),
            patch.object(app_main.audio_devices, "prefetch"),
            patch.object(app_main, "_gemini_usable", return_value=True),
            patch.object(app_main, "get_brief_enabled", return_value=False),
            patch("dashboard.server.DashboardServer", side_effect=RuntimeError("no dashboard")),
            patch.object(jarvis2, "_resolve_engine_caps", return_value=None),
            patch.object(jarvis2, "_build_config", return_value=MagicMock()),
            patch.object(jarvis2, "_open_session", side_effect=open_session_side_effect),
            patch.object(jarvis2, "_play_audio", side_effect=_idle_loop),
            patch.object(jarvis2, "_receive_audio", side_effect=_idle_loop),
            patch.object(jarvis2, "_run_system_monitor", side_effect=_idle_loop),
            patch.object(jarvis2, "_run_background_monitor", side_effect=_idle_loop),
            patch.object(jarvis2, "_run_proactive_mode", side_effect=_idle_loop),
        ):
            run_task = asyncio.create_task(jarvis2.run())
            for _ in range(50):
                if len(streams) == 1 and streams[0].entered:
                    break
                await asyncio.sleep(0.01)

            # Wake before first session connects.
            streams[0].push_frame(value=777)
            for _ in range(50):
                if jarvis2._awake:
                    break
                await asyncio.sleep(0.02)
            assert jarvis2._awake is True

            await asyncio.wait_for(session_ready.wait(), timeout=3.0)
            for _ in range(30):
                if jarvis2.session is not None:
                    break
                await asyncio.sleep(0.01)
            assert jarvis2._awake is True

            jarvis2.finish()
            await asyncio.wait_for(run_task, timeout=3.0)

    asyncio.run(scenario())
    assert all(s.close_count == 1 for s in streams)


def test_jarvis_live_cross_thread_finish_during_mic_recovery() -> None:
    ui = _HeadlessUI()
    jarvis = _make_live_jarvis(
        ui,
        wake_enabled=True,
        sup_overrides={"retry_initial_s": 10.0, "retry_max_s": 15.0},
    )

    class _WakeFakeModel:
        def __init__(self, **_kw) -> None:
            pass

        def predict(self, _frame) -> dict[str, float]:
            return {"hey_jarvis": 0.01}

        def reset(self) -> None:
            pass

    class _FakeSessionCtx:
        async def __aenter__(self):
            return _FakeGeminiSession()

        async def __aexit__(self, *_a):
            return False

    fake_sd = SimpleNamespace(
        InputStream=lambda **_kw: (_ for _ in ()).throw(OSError("mic missing"))
    )
    fake_oww = SimpleNamespace(Model=_WakeFakeModel)
    runner_done = threading.Event()
    runner_errors: list[BaseException] = []

    def runner() -> None:
        try:
            asyncio.run(jarvis.run())
        except BaseException as exc:  # pragma: no cover
            runner_errors.append(exc)
        finally:
            runner_done.set()

    with (
        patch.dict(
            sys.modules,
            {"openwakeword": SimpleNamespace(), "openwakeword.model": fake_oww},
        ),
        patch.object(app_main, "sd", fake_sd),
        patch.object(app_main, "get_input_device", return_value=""),
        patch.object(app_main.audio_devices, "resolve", return_value=None),
        patch.object(app_main.audio_devices, "list_devices", return_value=[]),
        patch.object(app_main.audio_devices, "configure"),
        patch.object(app_main.audio_devices, "prefetch"),
        patch.object(app_main, "_gemini_usable", return_value=True),
        patch.object(app_main, "get_brief_enabled", return_value=False),
        patch("dashboard.server.DashboardServer", side_effect=RuntimeError("no dashboard")),
        patch.object(jarvis, "_resolve_engine_caps", return_value=None),
        patch.object(jarvis, "_build_config", return_value=MagicMock()),
        patch.object(jarvis, "_open_session", return_value=_FakeSessionCtx()),
        patch.object(jarvis, "_play_audio", side_effect=_idle_loop),
        patch.object(jarvis, "_receive_audio", side_effect=_idle_loop),
        patch.object(jarvis, "_run_system_monitor", side_effect=_idle_loop),
        patch.object(jarvis, "_run_background_monitor", side_effect=_idle_loop),
        patch.object(jarvis, "_run_proactive_mode", side_effect=_idle_loop),
    ):
        t = threading.Thread(target=runner, daemon=True)
        t.start()

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if jarvis._mic_supervisor.state == MicState.RECOVERING and jarvis.session is not None:
                break
            time.sleep(0.02)

        assert jarvis._mic_supervisor.state == MicState.RECOVERING
        t0 = time.monotonic()
        jarvis.finish(timeout=3.0)
        elapsed = time.monotonic() - t0
        assert runner_done.wait(timeout=3.0)

    assert not runner_errors
    assert elapsed < 2.0
    assert jarvis._mic_supervisor.state == MicState.STOPPED
    assert jarvis._wake_detector is not None
    assert jarvis._wake_detector._thread is None


def test_jarvis_live_audio_device_change_reloads_mic_without_leaks_or_name_leak(
    tmp_path: Path,
) -> None:
    log_dir = tmp_path / "device_reload"
    runtime_log.init_logging(log_dir=log_dir, force=True)

    ui = _HeadlessUI()
    jarvis = _make_live_jarvis(ui, wake_enabled=False)
    jarvis._conn_backoff = 0.02
    secret_mic_name = "SecretStudioMic-A1B2"

    streams: list[_TrackedFakeStream] = []
    max_open = 0
    sessions: list[_FakeGeminiSession] = []
    second_session_ready = asyncio.Event()

    class _FakeSessionCtx:
        def __init__(self, idx: int) -> None:
            self._idx = idx

        async def __aenter__(self):
            s = _FakeGeminiSession()
            sessions.append(s)
            if self._idx == 1:
                second_session_ready.set()
            return s

        async def __aexit__(self, *_a):
            return False

    def make_stream(**kwargs):
        nonlocal max_open
        st = _TrackedFakeStream(streams, callback=kwargs["callback"], device=kwargs.get("device"))
        open_now = sum(1 for item in streams if not item.closed)
        max_open = max(max_open, open_now)
        return st

    fake_sd = SimpleNamespace(InputStream=make_stream)
    chosen_dev = {"name": secret_mic_name}

    async def scenario() -> None:
        with (
            patch.object(app_main, "sd", fake_sd),
            patch.object(app_main, "get_input_device", side_effect=lambda: chosen_dev["name"]),
            patch.object(
                app_main.audio_devices,
                "resolve",
                side_effect=lambda name, _kind: 2 if name == secret_mic_name else 5,
            ),
            patch.object(app_main.audio_devices, "list_devices", return_value=[]),
            patch.object(app_main.audio_devices, "configure"),
            patch.object(app_main.audio_devices, "prefetch"),
            patch.object(app_main, "_gemini_usable", return_value=True),
            patch.object(app_main, "get_brief_enabled", return_value=False),
            patch("dashboard.server.DashboardServer", side_effect=RuntimeError("no dashboard")),
            patch.object(jarvis, "_resolve_engine_caps", return_value=None),
            patch.object(jarvis, "_build_config", return_value=MagicMock()),
            patch.object(
                jarvis,
                "_open_session",
                side_effect=[_FakeSessionCtx(0), _FakeSessionCtx(1)],
            ),
            patch.object(jarvis, "_play_audio", side_effect=_idle_loop),
            patch.object(jarvis, "_receive_audio", side_effect=_idle_loop),
            patch.object(jarvis, "_run_system_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_background_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_proactive_mode", side_effect=_idle_loop),
        ):
            run_task = asyncio.create_task(jarvis.run())
            for _ in range(50):
                if len(streams) == 1 and streams[0].entered and jarvis.session is not None:
                    break
                await asyncio.sleep(0.01)

            chosen_dev["name"] = "UpdatedMic"
            jarvis._on_audio_device_change()

            await asyncio.wait_for(second_session_ready.wait(), timeout=3.0)
            for _ in range(50):
                if len(streams) == 2 and streams[1].entered:
                    break
                await asyncio.sleep(0.01)

            assert len(streams) == 2
            assert streams[0].close_count == 1
            assert streams[1].device == 5
            assert max_open == 1

            jarvis.finish()
            await asyncio.wait_for(run_task, timeout=3.0)

    asyncio.run(scenario())
    runtime_log.shutdown_logging()

    assert all(s.close_count == 1 for s in streams)
    contents = _read_all_logs(log_dir)
    assert secret_mic_name not in contents
    assert all(secret_mic_name not in line for line in ui.logs)


def test_mic_supervisor_callback_exception_recovery_and_emergency_close_idempotent(
    tmp_path: Path,
) -> None:
    log_dir = tmp_path / "cb_exc"
    runtime_log.init_logging(log_dir=log_dir, force=True)

    streams: list[_TrackedFakeStream] = []
    fail_frames = {"enabled": True}

    def on_frame(_indata: Any, _loop: asyncio.AbstractEventLoop | None) -> None:
        if fail_frames["enabled"]:
            raise ValueError("transient frame fault")

    def make_stream(**kwargs):
        return _TrackedFakeStream(streams, callback=kwargs["callback"], device=kwargs.get("device"))

    sup = MicrophoneSupervisor(
        sample_rate=16000,
        channels=1,
        blocksize=1024,
        sd_getter=lambda: SimpleNamespace(InputStream=make_stream),
        input_device_getter=lambda: "",
        device_resolver=lambda _n, _k: None,
        on_frame=on_frame,
        poll_interval_s=0.02,
        retry_initial_s=0.02,
        retry_max_s=0.04,
        callback_stall_timeout_s=0.0,
        callback_error_threshold=3,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run())
        for _ in range(50):
            if len(streams) == 1 and streams[0].entered:
                break
            await asyncio.sleep(0.01)

        # emergency_close() must not close a stream concurrently while run() is active.
        sup.emergency_close()
        assert streams[0].close_count == 0

        for _ in range(3):
            streams[0].push_frame()

        fail_frames["enabled"] = False
        for _ in range(60):
            if len(streams) >= 2 and streams[1].entered:
                break
            await asyncio.sleep(0.01)

        assert len(streams) == 2
        assert streams[0].close_count == 1
        await sup.stop()
        await task

    asyncio.run(scenario())
    # Repeated emergency_close() after stop is strictly idempotent.
    sup.emergency_close()
    sup.emergency_close()
    assert all(s.close_count == 1 for s in streams)

    runtime_log.shutdown_logging()
    contents = _read_all_logs(log_dir)
    assert "Mic stream callback error threshold exceeded" in contents
