"""Phase 5 bounded, deterministic long-running reliability and leak-detection tests."""

from __future__ import annotations

import asyncio
import gc
import os
import sys
import threading
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import main as app_main  # noqa: E402
from core import audio_devices, runtime_log  # noqa: E402
from core.mic_supervisor import MicrophoneSupervisor  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_runtime_logging(tmp_path: Path):
    """Isolate runtime logging per test and flush/close on teardown."""
    log_dir = tmp_path / "logs"
    runtime_log.init_logging(log_dir=log_dir, max_bytes=128_000, backup_count=2, force=True)
    yield log_dir
    runtime_log.shutdown_logging()


@pytest.fixture(autouse=True)
def _isolate_desktop_engines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Prevent tests from touching real user config/tasks/routines files or background threads."""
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


class _HeadlessUI:
    """Minimal thread-safe UI stub for headless reliability tests."""

    def __init__(self) -> None:
        self.muted = False
        self.current_file: str | None = None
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

    def write_log(self, _text: str) -> None:
        pass

    def set_state(self, _state: str) -> None:
        pass

    def set_screen_sharing(self, _active: bool) -> None:
        pass

    def refresh_wake_buttons(self) -> None:
        pass

    def push_visemes(self, *_args: Any) -> None:
        pass

    def set_audio_level(self, _lvl: float) -> None:
        pass

    def show_confirm(self, _title: str, _detail: str) -> None:
        pass

    def hide_confirm(self) -> None:
        pass

    def prompt_reconfig(self) -> None:
        pass


class _TrackedFakeStream:
    """Fake sounddevice.InputStream tracking open/close balance."""

    def __init__(self, registry: list[_TrackedFakeStream], *, callback, device=None) -> None:
        self.registry = registry
        self.callback = callback
        self.device = device
        self.active = False
        self.entered = False
        self.exited = False
        self.closed = False
        self.registry.append(self)

    def __enter__(self) -> _TrackedFakeStream:
        self.entered = True
        self.active = True
        return self

    def __exit__(self, *_args: Any) -> None:
        self.active = False
        self.exited = True
        self.closed = True

    def close(self) -> None:
        self.active = False
        self.closed = True

    def push_pcm(self, sample_value: int, frames: int = 512) -> None:
        pcm = np.full((frames, 1), sample_value, dtype=np.int16)
        self.callback(pcm, frames, None, None)


class _FakeGeminiSession:
    def __init__(self) -> None:
        self.sent_count = 0

    async def send_realtime_input(self, **_kwargs: Any) -> None:
        self.sent_count += 1

    async def send_client_content(self, **_kwargs: Any) -> None:
        return None


class _FakeWakeModel:
    def __init__(self, **_kw: Any) -> None:
        self.reset_calls = 0

    def predict(self, frame: np.ndarray) -> dict[str, float]:
        val = int(frame[0]) if len(frame) else 0
        return {"hey_jarvis": 0.95 if val == 777 else 0.01}

    def reset(self) -> None:
        self.reset_calls += 1


async def _idle_loop() -> None:
    while True:
        await asyncio.sleep(0.05)


async def _fast_backoff(jarvis: app_main.JarvisLive, _delay: float) -> bool:
    """Sleep briefly and return True iff shutdown was requested."""
    if jarvis._shutdown_requested or (
        jarvis._shutdown_event is not None and jarvis._shutdown_event.is_set()
    ):
        return True
    await asyncio.sleep(0.005)
    return bool(
        jarvis._shutdown_requested
        or (jarvis._shutdown_event is not None and jarvis._shutdown_event.is_set())
    )


async def _finish_and_await(jarvis: app_main.JarvisLive, run_task: asyncio.Task[Any]) -> None:
    jarvis.finish(timeout=3.0)
    try:
        await asyncio.wait_for(run_task, timeout=3.0)
    except asyncio.CancelledError:
        pass
    shutdown_task = getattr(jarvis, "_shutdown_task", None)
    if shutdown_task is not None and not shutdown_task.done():
        try:
            await asyncio.wait_for(shutdown_task, timeout=3.0)
        except asyncio.CancelledError:
            pass


async def _wait_until(predicate, *, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Timed out waiting for condition")


def _make_jarvis(*, wake_enabled: bool = False) -> app_main.JarvisLive:
    ui = _HeadlessUI()
    with (
        patch.object(app_main, "get_wake_word_enabled", return_value=wake_enabled),
        patch.object(app_main, "get_push_to_talk_enabled", return_value=False),
    ):
        jarvis = app_main.JarvisLive(ui)  # type: ignore[arg-type]
    jarvis._conn_backoff = 0.02
    return jarvis


def test_reliability_extended_runtime_stability() -> None:
    """Bounded soak: 250 audio frames + rate-limited logging + echo updates stay healthy."""
    streams: list[_TrackedFakeStream] = []
    sessions: list[_FakeGeminiSession] = []

    class _SessionCtx:
        async def __aenter__(self) -> _FakeGeminiSession:
            sess = _FakeGeminiSession()
            sessions.append(sess)
            return sess

        async def __aexit__(self, *_args: Any) -> bool:
            return False

    fake_sd = SimpleNamespace(
        InputStream=lambda **kw: _TrackedFakeStream(
            streams, callback=kw["callback"], device=kw.get("device")
        )
    )

    async def scenario() -> None:
        jarvis = _make_jarvis(wake_enabled=False)

        async def _fast_backoff_fn(delay: float) -> bool:
            return await _fast_backoff(jarvis, delay)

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
            patch.object(jarvis, "_open_session", side_effect=[_SessionCtx()]),
            patch.object(jarvis, "_play_audio", side_effect=_idle_loop),
            patch.object(jarvis, "_receive_audio", side_effect=_idle_loop),
            patch.object(jarvis, "_run_system_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_background_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_proactive_mode", side_effect=_idle_loop),
        ):
            run_task = asyncio.create_task(jarvis.run())
            await _wait_until(
                lambda: len(streams) == 1 and streams[0].active and len(sessions) == 1
            )

            for i in range(250):
                streams[0].push_pcm(650 if i % 2 == 0 else 0, frames=512)
                if i % 25 == 0:
                    await asyncio.sleep(0.005)

            await _wait_until(lambda: sessions[0].sent_count >= 50)
            await _finish_and_await(jarvis, run_task)

    asyncio.run(scenario())
    assert len(streams) == 1
    assert streams[0].exited and streams[0].closed


def test_reliability_memory_growth_detection() -> None:
    """Repeated create/run/shutdown cycles exhibit bounded memory growth (< 5 MiB)."""
    streams: list[_TrackedFakeStream] = []

    class _SessionCtx:
        async def __aenter__(self) -> _FakeGeminiSession:
            return _FakeGeminiSession()

        async def __aexit__(self, *_args: Any) -> bool:
            return False

    fake_sd = SimpleNamespace(
        InputStream=lambda **kw: _TrackedFakeStream(
            streams, callback=kw["callback"], device=kw.get("device")
        )
    )

    async def run_one_cycle() -> None:
        jarvis = _make_jarvis(wake_enabled=False)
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
            patch.object(jarvis, "_open_session", side_effect=[_SessionCtx()]),
            patch.object(jarvis, "_play_audio", side_effect=_idle_loop),
            patch.object(jarvis, "_receive_audio", side_effect=_idle_loop),
            patch.object(jarvis, "_run_system_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_background_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_proactive_mode", side_effect=_idle_loop),
        ):
            run_task = asyncio.create_task(jarvis.run())
            await _wait_until(lambda: len(streams) > 0 and streams[-1].active)
            await _finish_and_await(jarvis, run_task)
            assert all(s.closed for s in streams)
            streams.clear()

    async def scenario() -> int:
        tracemalloc.start()
        try:
            # Warmup cycles before baseline snapshot
            for _ in range(3):
                await run_one_cycle()
            gc.collect()
            baseline_cur, _ = tracemalloc.get_traced_memory()

            for _ in range(12):
                await run_one_cycle()
            gc.collect()
            final_cur, _ = tracemalloc.get_traced_memory()
            return final_cur - baseline_cur
        finally:
            tracemalloc.stop()

    growth_bytes = asyncio.run(scenario())
    assert growth_bytes < 5 * 1024 * 1024, f"Unexpected memory growth: {growth_bytes} bytes"


def test_reliability_thread_and_task_leak_detection() -> None:
    """10 full start/stop cycles leave zero leaked threads or pending asyncio tasks."""
    baseline_threads = {t.ident for t in threading.enumerate()}
    streams: list[_TrackedFakeStream] = []

    class _SessionCtx:
        async def __aenter__(self) -> _FakeGeminiSession:
            return _FakeGeminiSession()

        async def __aexit__(self, *_args: Any) -> bool:
            return False

    fake_sd = SimpleNamespace(
        InputStream=lambda **kw: _TrackedFakeStream(
            streams, callback=kw["callback"], device=kw.get("device")
        )
    )
    fake_oww = SimpleNamespace(Model=_FakeWakeModel)

    async def scenario() -> None:
        for _ in range(10):
            jarvis = _make_jarvis(wake_enabled=True)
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
                patch.object(jarvis, "_open_session", side_effect=[_SessionCtx()]),
                patch.object(jarvis, "_play_audio", side_effect=_idle_loop),
                patch.object(jarvis, "_receive_audio", side_effect=_idle_loop),
                patch.object(jarvis, "_run_system_monitor", side_effect=_idle_loop),
                patch.object(jarvis, "_run_background_monitor", side_effect=_idle_loop),
                patch.object(jarvis, "_run_proactive_mode", side_effect=_idle_loop),
            ):
                run_task = asyncio.create_task(jarvis.run())
                await _wait_until(lambda: len(streams) > 0 and streams[-1].active)
                await _finish_and_await(jarvis, run_task)

            current = asyncio.current_task()
            dangling = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
            assert dangling == []

    asyncio.run(scenario())

    leaked_threads = [
        t for t in threading.enumerate() if t.ident not in baseline_threads and t.is_alive()
    ]
    assert leaked_threads == []
    assert all(s.exited and s.closed for s in streams)


def test_reliability_audio_resource_cleanup() -> None:
    """20 MicrophoneSupervisor cycles with transient errors leak zero streams."""
    streams: list[_TrackedFakeStream] = []
    attempts = {"n": 0}

    def _open_stream(**kw: Any) -> _TrackedFakeStream:
        attempts["n"] += 1
        if attempts["n"] % 7 == 0:
            raise OSError("transient device busy")
        return _TrackedFakeStream(streams, callback=kw["callback"], device=kw.get("device"))

    fake_sd = SimpleNamespace(InputStream=_open_stream)

    async def scenario() -> None:
        for _ in range(20):
            frames_seen = 0

            def _on_frame(_pcm: Any, _loop: Any) -> None:
                nonlocal frames_seen
                frames_seen += 1

            sup = MicrophoneSupervisor(
                sample_rate=16000,
                channels=1,
                blocksize=1024,
                sd_getter=lambda: fake_sd,
                input_device_getter=lambda: "",
                device_resolver=lambda _raw, _kind: None,
                on_frame=_on_frame,
                poll_interval_s=0.01,
                retry_initial_s=0.01,
                retry_max_s=0.02,
            )
            task = asyncio.create_task(sup.run())
            await _wait_until(lambda: len(streams) > 0 and streams[-1].active)
            streams[-1].push_pcm(500, frames=512)
            assert frames_seen >= 1
            stopped = await sup.stop(timeout=2.0)
            assert stopped is True
            await asyncio.wait_for(task, timeout=2.0)
            assert not sup.is_capture_busy()

    asyncio.run(scenario())
    assert len(streams) >= 18
    assert all(s.exited and s.closed for s in streams)


def test_reliability_repeated_wake_sleep_cycles() -> None:
    """50 deterministic wake/sleep cycles preserve sequence monotonicity and reset detector."""
    jarvis = _make_jarvis(wake_enabled=True)
    model = _FakeWakeModel()
    detector_stub = SimpleNamespace(reset=model.reset)
    jarvis._wake_detector = detector_stub  # type: ignore[assignment]

    prev_seq = jarvis._wake_seq
    prev_ptt_gen = jarvis._ptt_generation

    for idx in range(50):
        assert jarvis.wake(f"cycle-{idx}") is True
        assert jarvis._awake is True
        assert jarvis._wake_seq > prev_seq
        prev_seq = jarvis._wake_seq

        assert jarvis.sleep(f"timeout-{idx}") is True
        assert jarvis._awake is False
        assert jarvis._wake_seq > prev_seq
        assert jarvis._ptt_generation > prev_ptt_gen
        prev_seq = jarvis._wake_seq
        prev_ptt_gen = jarvis._ptt_generation

    assert model.reset_calls == 50


def test_reliability_repeated_voice_session_creation_and_termination() -> None:
    """15 sequential Gemini session drops/reconnects keep single mic stream and clean up."""
    streams: list[_TrackedFakeStream] = []
    sessions_created = {"n": 0}
    target_sessions = 15
    done_event = asyncio.Event()

    class _SessionCtx:
        async def __aenter__(self) -> _FakeGeminiSession:
            sessions_created["n"] += 1
            if sessions_created["n"] >= target_sessions:
                done_event.set()
            return _FakeGeminiSession()

        async def __aexit__(self, *_args: Any) -> bool:
            return False

    async def _short_recv() -> None:
        if sessions_created["n"] < target_sessions:
            await asyncio.sleep(0.005)
            raise OSError("session drop")
        await _idle_loop()

    fake_sd = SimpleNamespace(
        InputStream=lambda **kw: _TrackedFakeStream(
            streams, callback=kw["callback"], device=kw.get("device")
        )
    )

    async def scenario() -> None:
        jarvis = _make_jarvis(wake_enabled=False)

        async def _fast_backoff_fn(delay: float) -> bool:
            return await _fast_backoff(jarvis, delay)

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
                side_effect=[_SessionCtx() for _ in range(target_sessions + 1)],
            ),
            patch.object(jarvis, "_play_audio", side_effect=_idle_loop),
            patch.object(jarvis, "_receive_audio", side_effect=_short_recv),
            patch.object(jarvis, "_run_system_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_background_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_proactive_mode", side_effect=_idle_loop),
            patch.object(
                jarvis,
                "_wait_backoff_or_shutdown",
                side_effect=_fast_backoff_fn,
            ),
        ):
            run_task = asyncio.create_task(jarvis.run())
            await asyncio.wait_for(done_event.wait(), timeout=5.0)
            await _finish_and_await(jarvis, run_task)

    asyncio.run(scenario())
    assert sessions_created["n"] == target_sessions
    assert len(streams) == 1
    assert streams[0].exited and streams[0].closed
