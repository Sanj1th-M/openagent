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


@pytest.fixture(autouse=True)
def _isolate_desktop_engines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate background task and routine engines from repo files and worker threads."""
    from core.routines import desktop as routines_desktop
    from core.tasks import desktop as tasks_desktop

    monkeypatch.setattr(tasks_desktop, "tasks_dir", lambda: tmp_path / "tasks")
    monkeypatch.setattr(tasks_desktop, "reports_dir", lambda: tmp_path / "reports")
    monkeypatch.setattr(tasks_desktop, "agents_dir", lambda: tmp_path / "agents")
    monkeypatch.setattr(tasks_desktop, "_engine", None)
    monkeypatch.setattr(tasks_desktop, "_player", None)
    monkeypatch.setattr(tasks_desktop, "attach", lambda _ui: None)

    monkeypatch.setattr(routines_desktop, "routines_path", lambda: tmp_path / "routines.json")
    monkeypatch.setattr(routines_desktop, "_engine", None)
    monkeypatch.setattr(routines_desktop, "attach", lambda _host, log=print: None)

    audio_devices.set_input_active_probe_check(None)
    yield
    audio_devices.set_input_active_probe_check(None)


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
            if len(streams) == 1 and streams[0].entered and sup.state == MicState.ACTIVE:
                break
            await asyncio.sleep(0.01)
        assert len(streams) == 1
        streams[0].push_frame()
        streams[0].active = False

        for _ in range(60):
            if len(streams) >= 2 and streams[1].entered and sup.state == MicState.ACTIVE:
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
        for _ in range(100):
            if len(streams) >= 3:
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

    class _WakeFakeModel:
        def __init__(self, **_kw) -> None:
            pass

        def predict(self, _frame) -> dict[str, float]:
            return {"hey_jarvis": 0.95}

        def reset(self) -> None:
            pass

    fake_sd = SimpleNamespace(
        InputStream=lambda **kw: _TrackedFakeStream(
            streams, callback=kw["callback"], device=kw.get("device")
        )
    )
    fake_oww = SimpleNamespace(Model=_WakeFakeModel)

    async def scenario() -> None:
        session_ready = asyncio.Event()
        allow_connect = asyncio.Event()
        jarvis2 = _make_live_jarvis(_HeadlessUI(), wake_enabled=True)
        jarvis2._conn_backoff = 0.02

        class _FakeSessionCtx:
            async def __aenter__(self):
                await allow_connect.wait()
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
            patch.object(
                jarvis2,
                "_wait_backoff_or_shutdown",
                side_effect=_fast_backoff_fn(jarvis2),
            ),
            patch.object(jarvis2, "_play_audio", side_effect=_idle_loop),
            patch.object(jarvis2, "_receive_audio", side_effect=_idle_loop),
            patch.object(jarvis2, "_run_system_monitor", side_effect=_idle_loop),
            patch.object(jarvis2, "_run_background_monitor", side_effect=_idle_loop),
            patch.object(jarvis2, "_run_proactive_mode", side_effect=_idle_loop),
        ):
            run_task = asyncio.create_task(jarvis2.run())
            for _ in range(50):
                if len(streams) == 1 and streams[0].entered and connect_attempt["n"] >= 1:
                    break
                await asyncio.sleep(0.01)

            # Wake deterministically before any Gemini session or out_queue attaches.
            assert jarvis2.session is None
            assert jarvis2.out_queue is None
            streams[0].push_frame(value=777)
            for _ in range(50):
                if jarvis2._awake:
                    break
                await asyncio.sleep(0.02)
            assert jarvis2._awake is True
            assert jarvis2.session is None
            assert jarvis2.out_queue is None

            allow_connect.set()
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


def test_echo_guard_reset_epoch_prevents_note_output_resurrection() -> None:
    guard = EchoGuard()
    pcm = (np.sin(np.linspace(0.0, 24.0, 1024)) * 4000).astype(np.int16)

    guard.note_output(pcm, 16000, 0.4, when=100.0)
    assert guard.has_history is True

    guard.reset()
    assert guard.has_history is False
    assert guard._hist == ()

    # Stale epoch tuple cannot become visible to audio-thread readers after reset().
    stale_seq = guard._reset_seq - 1
    guard._hist_state = (stale_seq, guard._hist_state[1])
    assert guard.has_history is False
    assert guard._hist == ()

    # New output after reset() binds to the current reset epoch.
    guard.note_output(pcm, 16000, 0.4, when=101.0)
    assert guard.has_history is True

    stop_ev = threading.Event()
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            t = 102.0
            while not stop_ev.is_set():
                guard.note_output(pcm, 16000, 0.3, when=t)
                t += 0.02
        except BaseException as exc:  # pragma: no cover - assertion guard
            errors.append(exc)

    def reader() -> None:
        try:
            while not stop_ev.is_set():
                _ = guard.is_user_speech(pcm, 16000, 0.3, when=103.0)
                guard.reset()
        except BaseException as exc:  # pragma: no cover - assertion guard
            errors.append(exc)

    t_w = threading.Thread(target=writer)
    t_r = threading.Thread(target=reader)
    t_w.start()
    t_r.start()
    time.sleep(0.1)
    stop_ev.set()
    t_w.join(timeout=2.0)
    t_r.join(timeout=2.0)
    assert not errors


def test_audio_devices_does_not_cache_unverified_inputs_during_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_devices, "_probe_results", {})
    monkeypatch.setattr(audio_devices, "_cache", None)
    monkeypatch.setattr(audio_devices, "_verified_input_cache", ["Built-in Mic"])
    monkeypatch.setattr(audio_devices, "_input_cache_provisional", False)
    capture_busy = {"active": True}
    input_probe_calls = {"n": 0}
    query_devices_called = threading.Event()

    class _ProbeStream:
        def __init__(self, **_kwargs) -> None:
            input_probe_calls["n"] += 1
            if capture_busy["active"]:
                raise AssertionError("InputStream probe must not run while capture is busy")
            self._cb = _kwargs.get("callback")

        def start(self) -> None:
            if self._cb is not None:
                self._cb(None, 8000, None, None)

        def stop(self) -> None:
            pass

        def close(self) -> None:
            pass

    def fake_query_devices():
        query_devices_called.set()
        return [{"name": "USB Headset", "hostapi": 0, "max_input_channels": 1}]

    fake_sd = SimpleNamespace(
        InputStream=lambda **kw: _ProbeStream(**kw),
        query_devices=fake_query_devices,
        query_hostapis=lambda: [{"name": "Windows WASAPI"}],
    )
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)
    monkeypatch.setattr(audio_devices, "_PROBE_SECONDS", {"output": 0.01, "input": 0.01})
    audio_devices.set_input_active_probe_check(lambda: capture_busy["active"])

    # A skipped transport check is unverified, never a successful result.
    assert audio_devices._transport_works(0, "input", ("wasapi", "input")) is False
    assert input_probe_calls["n"] == 0
    assert ("wasapi", "input") not in audio_devices._probe_results

    # A background refresh while capture is active may enumerate endpoints, but
    # it must not publish the untested USB endpoint as usable or overwrite the
    # last verified choices.
    audio_devices.prefetch()
    assert query_devices_called.wait(timeout=2.0) is True
    for _ in range(100):
        if audio_devices._input_cache_provisional:
            break
        time.sleep(0.01)
    assert audio_devices._input_cache_provisional is True
    assert input_probe_calls["n"] == 0
    assert audio_devices.list_devices("input") == ["Built-in Mic"]

    # resolve() is serialized with capture/probe ownership and cannot select an
    # unverified endpoint while the existing capture is busy.
    query_devices_called.clear()
    resolved_holder: list[Any] = []
    real_guard = audio_devices.input_probe_guard()
    worker_waiting_on_guard = threading.Event()
    main_tid = threading.get_ident()

    class _TrackingGuard:
        def __enter__(self) -> None:
            if threading.get_ident() != main_tid:
                worker_waiting_on_guard.set()
            real_guard.acquire()

        def __exit__(self, *_a: Any) -> None:
            real_guard.release()

    monkeypatch.setattr(audio_devices, "_query_lock", _TrackingGuard())
    with real_guard:
        t_res = threading.Thread(
            target=lambda: resolved_holder.append(audio_devices.resolve("USB Headset", "input"))
        )
        t_res.start()
        assert worker_waiting_on_guard.wait(timeout=2.0) is True
        assert not query_devices_called.is_set()
    assert query_devices_called.wait(timeout=2.0) is True
    t_res.join(timeout=2.0)
    assert resolved_holder == [None]
    assert input_probe_calls["n"] == 0

    # Once capture is idle, refresh and validate the candidate under the same
    # probe guard the capture owner uses before opening its own stream.
    monkeypatch.setattr(audio_devices, "_query_lock", real_guard)
    capture_busy["active"] = False
    verified_list = audio_devices.list_devices("input")
    assert verified_list == ["USB Headset"]
    assert input_probe_calls["n"] >= 1
    assert audio_devices._input_cache_provisional is False
    with audio_devices.input_probe_guard():
        assert audio_devices.resolve("USB Headset", "input") == 0
    assert audio_devices.resolve("", "input") is None


def test_wake_detector_rejects_restart_while_worker_alive_and_discards_stale_worker() -> None:
    entered_predict = threading.Event()
    allow_exit = threading.Event()
    detections: list[int] = []

    class _SlowWakeModel:
        def __init__(self, **_kw) -> None:
            pass

        def predict(self, _frame) -> dict[str, float]:
            entered_predict.set()
            allow_exit.wait(timeout=5.0)
            return {"hey_jarvis": 0.99}

        def reset(self) -> None:
            pass

    fake_oww = SimpleNamespace(Model=_SlowWakeModel)
    with patch.dict(
        sys.modules, {"openwakeword": SimpleNamespace(), "openwakeword.model": fake_oww}
    ):
        det = WakeWordDetector(on_detect=lambda: detections.append(1))
        assert det.start() is True
        worker_before = det._thread
        det.feed(np.full((1024, 1), 500, dtype=np.int16))
        assert entered_predict.wait(timeout=2.0)

        # Worker is blocked inside predict() past stop()'s 2.0s join timeout.
        det.stop()
        assert det.ready is False
        assert worker_before is not None and worker_before.is_alive()

        # Starting a new worker while old worker is still alive must be rejected cleanly.
        assert det.start() is False
        assert det._thread is worker_before

        # Unblocking the stale worker must discard its pending wake detection cleanly.
        allow_exit.set()
        worker_before.join(timeout=2.0)
        assert detections == []

        assert det.start() is True
        det.stop()


def test_mic_supervisor_rejects_concurrent_run_and_latched_thresholds_and_default_fallback() -> (
    None
):
    # 1) Reject concurrent run(), latch status/callback thresholds before healthy frames,
    #    and fall back to system default after runtime failure on a custom device.
    streams: list[_TrackedFakeStream] = []
    fail_first_frame = {"enabled": True}

    def on_frame(_indata: Any, _loop: asyncio.AbstractEventLoop | None) -> None:
        if len(streams) == 1 and fail_first_frame["enabled"]:
            fail_first_frame["enabled"] = False
            raise ValueError("transient frame error")

    def make_stream(**kwargs):
        return _TrackedFakeStream(streams, callback=kwargs["callback"], device=kwargs.get("device"))

    sup = MicrophoneSupervisor(
        sample_rate=16000,
        channels=1,
        blocksize=1024,
        sd_getter=lambda: SimpleNamespace(InputStream=make_stream),
        input_device_getter=lambda: "USB Mic",
        device_resolver=lambda name, _k: 9 if name == "USB Mic" else None,
        on_frame=on_frame,
        poll_interval_s=0.02,
        retry_initial_s=0.02,
        retry_max_s=0.05,
        callback_stall_timeout_s=0.0,
        callback_error_threshold=1,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run())
        for _ in range(50):
            if len(streams) == 1 and streams[0].entered:
                break
            await asyncio.sleep(0.01)

        with pytest.raises(RuntimeError, match="already running"):
            await sup.run()

        assert streams[0].device == 9
        # One error frame followed immediately by a healthy frame before supervisor poll runs.
        streams[0].push_frame()
        streams[0].push_frame()

        for _ in range(60):
            if len(streams) >= 2 and streams[1].entered:
                break
            await asyncio.sleep(0.01)

        assert len(streams) == 2
        assert streams[0].close_count == 1
        # Custom device runtime failure triggers fallback to system default (None) on next open.
        assert streams[1].device is None

        await sup.stop(timeout=1.0)
        await task

    asyncio.run(scenario())
    assert all(s.close_count == 1 for s in streams)


def test_mic_supervisor_slow_enter_opened_at_aligned_with_publication() -> None:
    streams: list[_TrackedFakeStream] = []

    class _SlowEnterStream(_TrackedFakeStream):
        def __enter__(self):
            time.sleep(0.25)
            return super().__enter__()

    sup = MicrophoneSupervisor(
        sample_rate=16000,
        channels=1,
        blocksize=1024,
        sd_getter=lambda: SimpleNamespace(
            InputStream=lambda **kw: _SlowEnterStream(
                streams, callback=kw["callback"], device=kw.get("device")
            )
        ),
        input_device_getter=lambda: "",
        device_resolver=lambda _n, _k: None,
        on_frame=lambda _indata, _loop: None,
        poll_interval_s=0.02,
        retry_initial_s=0.02,
        retry_max_s=0.05,
        callback_stall_timeout_s=0.12,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run())
        for _ in range(60):
            if len(streams) == 1 and streams[0].entered:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.06)
        assert len(streams) == 1
        assert sup.state == MicState.ACTIVE
        await sup.stop(timeout=1.0)
        await task

    asyncio.run(scenario())
    assert all(s.close_count == 1 for s in streams)


def test_main_stale_queue_wake_ui_ordering_and_nonblocking_ui_toggle() -> None:
    ui = _HeadlessUI()
    jarvis = _make_live_jarvis(ui, wake_enabled=False)

    # 1) Stale frame scheduled for q1 is dropped after out_queue switches to q2 or None.
    async def check_queues() -> None:
        q1: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=4)
        q2: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=4)
        jarvis._awake = True
        jarvis.out_queue = q1
        deferred: list[tuple[Any, tuple[Any, ...]]] = []
        defer_loop = SimpleNamespace(
            is_closed=lambda: False,
            call_soon_threadsafe=lambda fn, *args: deferred.append((fn, args)),
        )
        frame = np.full((1024, 1), 120, dtype=np.int16)
        app_main.JarvisLive._handle_mic_frame(jarvis, frame, defer_loop)  # type: ignore[arg-type]
        assert len(deferred) == 1
        jarvis.out_queue = q2
        for fn, args in deferred:
            fn(*args)
        assert q1.empty()
        assert q2.empty()

    asyncio.run(check_queues())

    # 2) Superseded wake sequence cannot publish stale SLEEPING UI over newer LISTENING UI.
    jarvis._wake_enabled = True
    jarvis._awake = True
    jarvis.sleep(reason="quiet")
    stale_seq = jarvis._wake_seq
    jarvis.wake(reason="wake word")
    assert ui.states[-1] == "LISTENING"
    assert jarvis._publish_wake_ui(stale_seq, False, "SLEEPING", "SYS: stale sleep") is False
    assert ui.states[-1] == "LISTENING"
    assert "SYS: stale sleep" not in ui.logs

    # set_speaking(False) while asleep in wake mode preserves SLEEPING state.
    jarvis.sleep(reason="idle")
    jarvis.set_speaking(False)
    assert ui.states[-1] == "SLEEPING"

    # 3) _ui_wake_toggle(True) does not block Qt thread while wake detector initializes.
    gate = threading.Event()
    ui2 = _HeadlessUI()
    jarvis2 = _make_live_jarvis(ui2, wake_enabled=False)
    slow_det = SimpleNamespace(
        ready=False,
        start=lambda: (gate.wait(timeout=2.0), True)[1],
        stop=lambda: None,
        reset=lambda: None,
    )
    jarvis2._wake_detector = slow_det  # type: ignore[assignment]
    with (
        patch.object(app_main, "wake_is_ready", return_value=True),
        patch.object(app_main, "save_wake_word_enabled"),
    ):
        t0 = time.monotonic()
        token = jarvis2._ui_wake_toggle(True)
        elapsed = time.monotonic() - t0
        assert token == "enabled"
        assert elapsed < 0.15

        # Turning wake back off before slow start completes keeps assistant awake.
        off_token = jarvis2._ui_wake_toggle(False)
        assert off_token == "disabled"
        gate.set()
        if jarvis2._wake_init_thread is not None:
            jarvis2._wake_init_thread.join(timeout=2.0)
        assert jarvis2._awake is True
        assert "SLEEPING" not in ui2.states

        # Letting slow start finish off-thread transitions to SLEEPING automatically.
        gate2 = threading.Event()
        ui3 = _HeadlessUI()
        jarvis3 = _make_live_jarvis(ui3, wake_enabled=False)
        slow_det3 = SimpleNamespace(
            ready=False,
            start=lambda: (gate2.wait(timeout=2.0), True)[1],
            stop=lambda: None,
            reset=lambda: None,
        )
        jarvis3._wake_detector = slow_det3  # type: ignore[assignment]
        t0 = time.monotonic()
        assert jarvis3._ui_wake_toggle(True) == "enabled"
        assert (time.monotonic() - t0) < 0.15
        gate2.set()
        if jarvis3._wake_init_thread is not None:
            jarvis3._wake_init_thread.join(timeout=2.0)
        assert jarvis3._awake is False
        assert ui3.states[-1] == "SLEEPING"


def test_main_summary_task_and_voice_shutdown_handoff() -> None:
    # 1) _summary_task survives _cleanup_runtime_tasks cancellation and is awaited by _wrap_up().
    ui = _HeadlessUI()
    jarvis = _make_live_jarvis(ui, wake_enabled=False)

    async def summary_scenario() -> None:
        jarvis._shutdown_event = asyncio.Event()
        orig_started = asyncio.Event()
        summary_gate = asyncio.Event()
        orig_done = {"ok": False}

        async def orig_summary() -> None:
            orig_started.set()
            await summary_gate.wait()
            orig_done["ok"] = True

        async def fallback_summary() -> None:
            if not orig_done["ok"]:
                raise AssertionError(
                    "Fallback _save_session_summary called before original summary task finished"
                )

        with patch.object(jarvis, "_save_session_summary", side_effect=fallback_summary):
            t = jarvis._track_summary_task(asyncio.create_task(orig_summary()))
            assert t not in jarvis._bg_tasks
            await orig_started.wait()
            await jarvis._cleanup_runtime_tasks()
            assert not t.cancelled()

            wrap_task = asyncio.create_task(jarvis._wrap_up())
            await asyncio.sleep(0.02)
            assert not wrap_task.done()
            assert orig_done["ok"] is False
            summary_gate.set()
            await asyncio.wait_for(wrap_task, timeout=2.0)
            assert orig_done["ok"] is True

    asyncio.run(summary_scenario())

    # 2) run()'s finally waits for _shutdown_owner_task and drains late goodbye summaries.
    streams: list[_TrackedFakeStream] = []
    fake_sd = SimpleNamespace(
        InputStream=lambda **kw: _TrackedFakeStream(
            streams, callback=kw["callback"], device=kw.get("device")
        )
    )

    async def voice_shutdown_scenario() -> None:
        ui2 = _HeadlessUI()
        jarvis2 = _make_live_jarvis(ui2, wake_enabled=False)
        saved_batches: list[list[str]] = []
        exit_codes: list[int] = []
        exit_snapshots: list[tuple[int, list[list[str]]]] = []

        def fake_exit(code: int) -> None:
            exit_codes.append(code)
            exit_snapshots.append((code, [list(b) for b in saved_batches]))

        class _ShutdownSession(_FakeGeminiSession):
            async def send_client_content(self, **kwargs) -> None:
                await super().send_client_content(**kwargs)
                await asyncio.sleep(0.05)
                jarvis2._session_log.extend(["User: bye", "Jarvis: goodbye", "User: see you"])
                if jarvis2._turn_done_event is not None:
                    jarvis2._turn_done_event.set()

        class _FakeSessionCtx:
            async def __aenter__(self):
                return _ShutdownSession()

            async def __aexit__(self, *_a):
                return False

        async def fake_save_session_summary() -> None:
            if len(jarvis2._session_log) < 3:
                return
            batch = list(jarvis2._session_log)
            jarvis2._session_log = []
            await asyncio.sleep(0.08)
            saved_batches.append(batch)

        with (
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
            patch.object(
                jarvis2, "_open_session", side_effect=lambda *_a, **_kw: _FakeSessionCtx()
            ),
            patch.object(jarvis2, "_play_audio", side_effect=_idle_loop),
            patch.object(jarvis2, "_receive_audio", side_effect=_idle_loop),
            patch.object(jarvis2, "_run_system_monitor", side_effect=_idle_loop),
            patch.object(jarvis2, "_run_background_monitor", side_effect=_idle_loop),
            patch.object(jarvis2, "_run_proactive_mode", side_effect=_idle_loop),
            patch.object(jarvis2, "_save_session_summary", side_effect=fake_save_session_summary),
            patch.object(app_main, "_exit_process", side_effect=fake_exit),
        ):
            run_task = asyncio.create_task(jarvis2.run())
            for _ in range(50):
                if jarvis2.session is not None and len(streams) == 1:
                    break
                await asyncio.sleep(0.01)

            resp = await jarvis2._execute_tool(
                SimpleNamespace(name="shutdown_jarvis", args={}, id="fc1")
            )
            assert resp.name == "shutdown_jarvis"
            await asyncio.wait_for(run_task, timeout=4.0)

        assert saved_batches == [["User: bye", "Jarvis: goodbye", "User: see you"]]
        assert exit_codes == [0]
        assert exit_snapshots == [(0, [["User: bye", "Jarvis: goodbye", "User: see you"]])]

    asyncio.run(voice_shutdown_scenario())
    assert all(s.close_count == 1 for s in streams)

    # 3) _shutdown_async() awaits any late _summary_task created when run_task tears down.
    async def window_shutdown_late_summary() -> None:
        jarvis3 = _make_live_jarvis(_HeadlessUI(), wake_enabled=False)
        jarvis3._shutdown_event = asyncio.Event()
        late_done = {"ok": False}
        late_tasks: list[asyncio.Task[None]] = []
        save_calls = {"count": 0}

        async def fake_late_save() -> None:
            save_calls["count"] += 1
            # _shutdown_async() performs the initial _wrap_up() save first.
            # Only the summary created during run-task cancellation is the
            # late task whose completion this regression test must verify.
            if save_calls["count"] == 1:
                return
            current = asyncio.current_task()
            assert current is not None
            late_tasks.append(current)
            await asyncio.sleep(0.06)
            late_done["ok"] = True

        async def fake_run() -> None:
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                jarvis3._track_summary_task(asyncio.create_task(fake_late_save()))
                raise

        with patch.object(jarvis3, "_save_session_summary", side_effect=fake_late_save):
            jarvis3._run_task = asyncio.create_task(fake_run())
            await asyncio.sleep(0.01)
            await asyncio.wait_for(jarvis3._shutdown_async(timeout=5.0), timeout=2.0)
            assert late_tasks, "session teardown did not create a late summary task"
            assert late_tasks[0].done(), "shutdown returned before the late summary completed"
            assert late_done["ok"] is True

    asyncio.run(window_shutdown_late_summary())


def test_mic_supervisor_closing_busy_and_raising_active_recovers_and_sleep_token() -> None:
    # 1) Raising stream.active after __enter__ recovers via health check; closing holds busy.
    streams: list[Any] = []
    closing_entered = threading.Event()
    closing_release = threading.Event()

    class _RaisingActiveStream(_TrackedFakeStream):
        @property
        def active(self) -> bool:
            if len(streams) == 1:
                raise RuntimeError("transient driver active property fault")
            return True

        @active.setter
        def active(self, _value: bool) -> None:
            pass

        def __exit__(self, *_a):
            if len(streams) == 1:
                closing_entered.set()
                closing_release.wait(timeout=2.0)
            return super().__exit__(*_a)

    sup = MicrophoneSupervisor(
        sample_rate=16000,
        channels=1,
        blocksize=1024,
        sd_getter=lambda: SimpleNamespace(
            InputStream=lambda **kw: _RaisingActiveStream(
                streams, callback=kw["callback"], device=kw.get("device")
            )
        ),
        input_device_getter=lambda: "",
        device_resolver=lambda _n, _k: None,
        on_frame=lambda _indata, _loop: None,
        poll_interval_s=0.02,
        retry_initial_s=0.02,
        retry_max_s=0.05,
        callback_stall_timeout_s=0.0,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run())
        assert await asyncio.to_thread(closing_entered.wait, 2.0) is True
        assert sup.is_capture_busy() is True
        closing_release.set()

        for _ in range(60):
            if len(streams) >= 2 and streams[1].entered and sup.state == MicState.ACTIVE:
                break
            await asyncio.sleep(0.01)
        assert len(streams) >= 2
        await sup.stop(timeout=1.0)
        await task

    asyncio.run(scenario())
    assert all(s.close_count == 1 for s in streams)

    # 2) sleep() ignores stale toggle tokens under _wake_lock.
    ui = _HeadlessUI()
    jarvis = _make_live_jarvis(ui, wake_enabled=True)
    jarvis._awake = True
    jarvis._wake_toggle_token = 5
    jarvis.sleep(reason="stale", token=4)
    assert jarvis._awake is True

    jarvis._wake_enabled = False
    jarvis.sleep(reason="disabled", token=5)
    assert jarvis._awake is True


def test_mainwindow_versioned_state_ignores_out_of_order_signals() -> None:
    from gui.window import MainWindow

    chip_states: list[str] = []
    emitted: list[tuple[str, int]] = []
    fake_win = SimpleNamespace(
        _state_seq_lock=threading.Lock(),
        _state_pub_seq=0,
        _state_applied_seq=0,
        _state_seq_sig=SimpleNamespace(emit=lambda s, seq: emitted.append((s, seq))),
        hud=SimpleNamespace(state="INIT", speaking=False),
        _state_chip=SimpleNamespace(states=chip_states, set_state=chip_states.append),
    )
    fake_win._apply_state_versioned = (  # type: ignore[attr-defined]
        lambda state, seq: MainWindow._apply_state_versioned(fake_win, state, seq)  # type: ignore[arg-type]
    )
    MainWindow.emit_state(fake_win, "SLEEPING")  # type: ignore[arg-type]
    MainWindow.emit_state(fake_win, "LISTENING")  # type: ignore[arg-type]
    assert emitted == [("SLEEPING", 1), ("LISTENING", 2)]

    # Simulate newer Qt-thread signal arriving before older queued worker signal.
    MainWindow._apply_state_versioned(fake_win, *emitted[1])  # type: ignore[arg-type]
    MainWindow._apply_state_versioned(fake_win, *emitted[0])  # type: ignore[arg-type]
    assert fake_win.hud.state == "LISTENING"
    assert chip_states == ["LISTENING"]

    # Direct _apply_state("MUTED") advances the monotonic sequence as well.
    MainWindow._apply_state(fake_win, "MUTED")  # type: ignore[arg-type]
    MainWindow._apply_state_versioned(fake_win, "LISTENING", 2)  # type: ignore[arg-type]
    assert fake_win.hud.state == "MUTED"
    assert chip_states == ["LISTENING", "MUTED"]


def test_mic_supervisor_cancelled_slow_open_retains_ownership_until_driver_finishes() -> None:
    """Shutdown must not report STOPPED while a cancelled open still owns the driver."""
    streams: list[_TrackedFakeStream] = []
    open_entered = threading.Event()
    open_release = threading.Event()

    class _BlockedEnterStream(_TrackedFakeStream):
        def __enter__(self):
            open_entered.set()
            open_release.wait()
            return super().__enter__()

    def make_stream(**kwargs):
        return _BlockedEnterStream(
            streams, callback=kwargs["callback"], device=kwargs.get("device")
        )

    sup = MicrophoneSupervisor(
        sample_rate=16000,
        channels=1,
        blocksize=1024,
        sd_getter=lambda: SimpleNamespace(InputStream=make_stream),
        input_device_getter=lambda: "",
        device_resolver=lambda _name, _kind: None,
        on_frame=lambda _indata, _loop: None,
        poll_interval_s=0.02,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run())
        try:
            # Keep the release in finally even when readiness fails, otherwise
            # asyncio.run() can hang while its executor waits for this worker.
            assert await asyncio.to_thread(open_entered.wait, 2.0) is True
            done_event = sup._done_event
            assert done_event is not None

            task.cancel()
            # Exceed the former three-second drain timeout while the driver
            # remains blocked. Shutdown must continue waiting for ownership.
            await asyncio.sleep(3.2)
            assert not task.done()
            assert sup.state != MicState.STOPPED
            assert not done_event.is_set()
        finally:
            open_release.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10.0)

        assert sup.state == MicState.STOPPED
        assert done_event.is_set()

    asyncio.run(scenario())
    assert len(streams) == 1
    assert streams[0].close_count == 1
    assert streams[0].closed is True


def test_mic_supervisor_cancelled_slow_close_waits_for_driver_release() -> None:
    """A cancelled close remains owned until the driver has released the stream."""
    streams: list[_TrackedFakeStream] = []
    close_entered = threading.Event()
    close_release = threading.Event()

    class _BlockedCloseStream(_TrackedFakeStream):
        def __exit__(self, *_args):
            close_entered.set()
            close_release.wait()
            return super().__exit__(*_args)

    def make_stream(**kwargs):
        return _BlockedCloseStream(
            streams, callback=kwargs["callback"], device=kwargs.get("device")
        )

    sup = MicrophoneSupervisor(
        sample_rate=16000,
        channels=1,
        blocksize=1024,
        sd_getter=lambda: SimpleNamespace(InputStream=make_stream),
        input_device_getter=lambda: "",
        device_resolver=lambda _name, _kind: None,
        on_frame=lambda _indata, _loop: None,
        poll_interval_s=0.02,
    )

    async def scenario() -> None:
        task = asyncio.create_task(sup.run())
        try:
            for _ in range(100):
                if streams and streams[0].entered:
                    break
                await asyncio.sleep(0.01)
            assert streams and streams[0].entered

            done_event = sup._done_event
            assert done_event is not None
            sup.request_stop()
            assert await asyncio.to_thread(close_entered.wait, 2.0) is True
            task.cancel()

            await asyncio.sleep(3.2)
            assert not task.done()
            assert sup.state != MicState.STOPPED
            assert not done_event.is_set()
        finally:
            close_release.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10.0)

        assert sup.state == MicState.STOPPED
        assert done_event.is_set()

    asyncio.run(scenario())
    assert len(streams) == 1
    assert streams[0].close_count == 1
    assert streams[0].closed is True
