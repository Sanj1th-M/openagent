"""Phase 5 end-to-end tests for wake-to-conversation, recovery, and resource cleanup."""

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
    """Minimal thread-safe UI stub for headless JarvisLive E2E tests."""

    def __init__(self) -> None:
        self.muted = False
        self.current_file: str | None = None
        self.logs: list[str] = []
        self.states: list[str] = []
        self.refresh_calls = 0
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

    def write_log(self, text: str) -> None:
        self.logs.append(text)

    def set_state(self, state: str) -> None:
        self.states.append(state)

    def set_screen_sharing(self, _active: bool) -> None:
        pass

    def refresh_wake_buttons(self) -> None:
        self.refresh_calls += 1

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
    """Fake sounddevice.InputStream tracking open/close balance and callback invocation."""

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
    """Minimal fake Gemini Live session recording realtime audio payloads."""

    def __init__(self) -> None:
        self.sent: list[Any] = []
        self.sent_event = asyncio.Event()

    async def send_realtime_input(self, **kwargs: Any) -> None:
        self.sent.append(kwargs)
        self.sent_event.set()

    async def send_client_content(self, **_kwargs: Any) -> None:
        return None


class _FakeWakeModel:
    """Fake openwakeword model that triggers on frame[0] == 777."""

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


def _make_jarvis(
    ui: _HeadlessUI | None = None,
    *,
    wake_enabled: bool = True,
    ptt_enabled: bool = False,
) -> app_main.JarvisLive:
    ui_obj = ui or _HeadlessUI()
    with (
        patch.object(app_main, "get_wake_word_enabled", return_value=wake_enabled),
        patch.object(app_main, "get_push_to_talk_enabled", return_value=ptt_enabled),
    ):
        jarvis = app_main.JarvisLive(ui_obj)  # type: ignore[arg-type]
    jarvis._conn_backoff = 0.05
    return jarvis


async def _fast_backoff(jarvis: app_main.JarvisLive, _delay: float) -> bool:
    if jarvis._shutdown_requested or (
        jarvis._shutdown_event is not None and jarvis._shutdown_event.is_set()
    ):
        return True
    await asyncio.sleep(0.02)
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


def _read_all_logs(log_dir: Path) -> str:
    parts: list[str] = []
    for p in sorted(log_dir.glob("openagent.log*")):
        parts.append(p.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


async def _wait_until(predicate, *, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Timed out waiting for condition")


def test_e2e_wake_word_to_conversation_and_sleep_lifecycle(tmp_path: Path) -> None:
    """Full lifecycle: SLEEPING -> wake word -> AWAKE -> audio sent -> sleep -> shutdown."""
    ui = _HeadlessUI()
    jarvis = _make_jarvis(ui, wake_enabled=True)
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
    fake_oww = SimpleNamespace(Model=_FakeWakeModel)

    async def scenario() -> None:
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
            patch.object(jarvis, "_open_session", side_effect=[_SessionCtx()]),
            patch.object(jarvis, "_play_audio", side_effect=_idle_loop),
            patch.object(jarvis, "_receive_audio", side_effect=_idle_loop),
            patch.object(jarvis, "_run_system_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_background_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_proactive_mode", side_effect=_idle_loop),
        ):
            run_task = asyncio.create_task(jarvis.run())
            await _wait_until(
                lambda: (
                    len(streams) == 1
                    and streams[0].active
                    and len(sessions) == 1
                    and jarvis._wake_detector is not None
                )
            )

            assert not jarvis._awake
            # Trigger wake word via real microphone callback path
            streams[0].push_pcm(0, frames=1280)
            streams[0].push_pcm(777, frames=1280)
            await _wait_until(lambda: jarvis._awake)

            # Send speech audio while awake and verify it reaches the Gemini session
            streams[0].push_pcm(700, frames=512)
            await asyncio.wait_for(sessions[0].sent_event.wait(), timeout=2.0)
            assert len(sessions[0].sent) >= 1

            # Transition back to sleep
            assert jarvis.sleep("timeout") is True
            assert not jarvis._awake

            await _finish_and_await(jarvis, run_task)

    asyncio.run(scenario())

    assert all(s.exited and s.closed for s in streams)
    logs = _read_all_logs(tmp_path / "logs")
    assert "State transition: SLEEPING -> AWAKE" in logs
    assert "State transition: AWAKE -> SLEEPING" in logs
    assert "JarvisLive shutdown requested" in logs


def test_e2e_repeated_start_stop_cycles() -> None:
    """Repeated JarvisLive start/stop cycles leak zero streams, detectors, or queues."""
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
        for cycle in range(3):
            ui = _HeadlessUI()
            jarvis = _make_jarvis(ui, wake_enabled=True)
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
                await _wait_until(lambda c=cycle: len(streams) == c + 1 and streams[c].active)
                await _finish_and_await(jarvis, run_task)

                assert jarvis._wake_detector is None or not jarvis._wake_detector._running
                assert jarvis._mic_task is None
                assert jarvis.out_queue is None or jarvis.out_queue.empty()
                assert jarvis.audio_in_queue is None or jarvis.audio_in_queue.empty()

    asyncio.run(scenario())

    assert len(streams) == 3
    assert all(s.exited and s.closed for s in streams)


def test_e2e_mic_disconnect_and_reconnect_recovery(tmp_path: Path) -> None:
    """Microphone failure/disconnect triggers backoff & recovery without killing Gemini session."""
    ui = _HeadlessUI()
    jarvis = _make_jarvis(ui, wake_enabled=False)
    streams: list[_TrackedFakeStream] = []
    sessions: list[_FakeGeminiSession] = []
    open_attempts = {"n": 0}

    class _SessionCtx:
        async def __aenter__(self) -> _FakeGeminiSession:
            sess = _FakeGeminiSession()
            sessions.append(sess)
            return sess

        async def __aexit__(self, *_args: Any) -> bool:
            return False

    def _flaky_input_stream(**kw: Any) -> _TrackedFakeStream:
        open_attempts["n"] += 1
        if open_attempts["n"] == 2:
            raise OSError("microphone unplugged")
        return _TrackedFakeStream(streams, callback=kw["callback"], device=kw.get("device"))

    fake_sd = SimpleNamespace(InputStream=_flaky_input_stream)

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
            if jarvis._mic_supervisor is not None:
                jarvis._mic_supervisor._poll_interval_s = 0.02
                jarvis._mic_supervisor._retry_initial_s = 0.02
                jarvis._mic_supervisor._retry_max_s = 0.05

            # Simulate stream going inactive (disconnect) -> supervisor closes stream #1,
            # fails once on #2, then recovers on #3.
            streams[0].active = False
            await _wait_until(lambda: len(streams) == 2 and streams[1].active, timeout=6.0)

            # Session remained intact across mic disconnect/reconnect
            assert len(sessions) == 1

            await _finish_and_await(jarvis, run_task)

    asyncio.run(scenario())

    assert open_attempts["n"] >= 3
    assert all(s.exited and s.closed for s in streams)
    logs = _read_all_logs(tmp_path / "logs")
    assert "microphone unplugged" in logs


def test_e2e_sleep_and_wake_recovery_with_ptt_isolation() -> None:
    """Sleep resets detector & PTT generation; subsequent wake recovers conversation cleanly."""
    ui = _HeadlessUI()
    jarvis = _make_jarvis(ui, wake_enabled=True, ptt_enabled=False)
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
    fake_oww = SimpleNamespace(Model=_FakeWakeModel)

    async def scenario() -> None:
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

            assert jarvis.wake("manual test") is True
            gen_before = jarvis._ptt_generation
            assert jarvis.sleep("timeout") is True
            assert jarvis._ptt_generation > gen_before
            assert jarvis._ptt_valid_min_gen == jarvis._ptt_generation
            assert not jarvis._awake
            assert jarvis._wake_detector is not None
            assert jarvis._wake_detector._reset_gen >= 1

            # Wake again via wake word and verify recovery
            streams[0].push_pcm(0, frames=1280)
            streams[0].push_pcm(777, frames=1280)
            await _wait_until(lambda: jarvis._awake)
            streams[0].push_pcm(700, frames=512)
            await asyncio.wait_for(sessions[0].sent_event.wait(), timeout=2.0)

            await _finish_and_await(jarvis, run_task)

    asyncio.run(scenario())
    assert all(s.exited and s.closed for s in streams)


def test_e2e_unexpected_shutdown_and_recovery() -> None:
    """Unexpected session failure and forced finish() clean up and allow fresh restart."""
    streams: list[_TrackedFakeStream] = []

    class _SessionCtx:
        async def __aenter__(self) -> _FakeGeminiSession:
            return _FakeGeminiSession()

        async def __aexit__(self, *_args: Any) -> bool:
            return False

    async def _crashing_recv() -> None:
        await asyncio.sleep(0.03)
        raise RuntimeError("unexpected transport crash")

    fake_sd = SimpleNamespace(
        InputStream=lambda **kw: _TrackedFakeStream(
            streams, callback=kw["callback"], device=kw.get("device")
        )
    )

    async def scenario() -> None:
        # Run 1: crashes mid-session, enters recovery backoff, then finish() is called
        jarvis1 = _make_jarvis(_HeadlessUI(), wake_enabled=False)
        backoff_entered = asyncio.Event()

        async def _fast_backoff_fn(delay: float) -> bool:
            backoff_entered.set()
            return await _fast_backoff(jarvis1, delay)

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
            patch.object(jarvis1, "_resolve_engine_caps", return_value=None),
            patch.object(jarvis1, "_build_config", return_value=MagicMock()),
            patch.object(jarvis1, "_open_session", side_effect=[_SessionCtx(), _SessionCtx()]),
            patch.object(jarvis1, "_play_audio", side_effect=_idle_loop),
            patch.object(jarvis1, "_receive_audio", side_effect=_crashing_recv),
            patch.object(jarvis1, "_run_system_monitor", side_effect=_idle_loop),
            patch.object(jarvis1, "_run_background_monitor", side_effect=_idle_loop),
            patch.object(jarvis1, "_run_proactive_mode", side_effect=_idle_loop),
            patch.object(
                jarvis1,
                "_wait_backoff_or_shutdown",
                side_effect=_fast_backoff_fn,
            ),
        ):
            run1 = asyncio.create_task(jarvis1.run())
            await _wait_until(lambda: len(streams) >= 1 and streams[0].active)
            await asyncio.wait_for(backoff_entered.wait(), timeout=3.0)
            await _finish_and_await(jarvis1, run1)

        # Run 2: fresh instance recovers cleanly after prior unexpected shutdown
        jarvis2 = _make_jarvis(_HeadlessUI(), wake_enabled=False)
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
            patch.object(jarvis2, "_resolve_engine_caps", return_value=None),
            patch.object(jarvis2, "_build_config", return_value=MagicMock()),
            patch.object(jarvis2, "_open_session", side_effect=[_SessionCtx()]),
            patch.object(jarvis2, "_play_audio", side_effect=_idle_loop),
            patch.object(jarvis2, "_receive_audio", side_effect=_idle_loop),
            patch.object(jarvis2, "_run_system_monitor", side_effect=_idle_loop),
            patch.object(jarvis2, "_run_background_monitor", side_effect=_idle_loop),
            patch.object(jarvis2, "_run_proactive_mode", side_effect=_idle_loop),
        ):
            run2 = asyncio.create_task(jarvis2.run())
            await _wait_until(lambda: len(streams) >= 2 and streams[-1].active)
            await _finish_and_await(jarvis2, run2)

    asyncio.run(scenario())
    assert all(s.exited and s.closed for s in streams)


def test_e2e_audio_thread_and_asyncio_resource_cleanup() -> None:
    """Verify zero leaked threads, asyncio tasks, queues, or audio streams after teardown."""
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
        jarvis = _make_jarvis(_HeadlessUI(), wake_enabled=True)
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
            patch.object(jarvis, "_open_session", side_effect=[_SessionCtx()]),
            patch.object(jarvis, "_play_audio", side_effect=_idle_loop),
            patch.object(jarvis, "_receive_audio", side_effect=_idle_loop),
            patch.object(jarvis, "_run_system_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_background_monitor", side_effect=_idle_loop),
            patch.object(jarvis, "_run_proactive_mode", side_effect=_idle_loop),
        ):
            run_task = asyncio.create_task(jarvis.run())
            await _wait_until(
                lambda: (
                    len(streams) == 1 and streams[0].active and jarvis._wake_detector is not None
                )
            )
            await _finish_and_await(jarvis, run_task)

        current = asyncio.current_task()
        dangling = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
        assert dangling == []
        assert jarvis._bg_tasks == set()
        assert jarvis._mic_task is None
        assert jarvis._sleep_watch_task is None
        assert jarvis._wake_detector is None or not jarvis._wake_detector._running
        assert (
            not isinstance(jarvis._mic_supervisor, MicrophoneSupervisor)
            or not jarvis._mic_supervisor._run_active
        )

    asyncio.run(scenario())

    assert all(s.exited and s.closed for s in streams)
    leaked_threads = [
        t for t in threading.enumerate() if t.ident not in baseline_threads and t.is_alive()
    ]
    assert leaked_threads == []
