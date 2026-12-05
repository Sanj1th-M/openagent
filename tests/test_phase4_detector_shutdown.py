"""Phase 4.2 regression tests for detector lifecycle, shutdown races, and audio cleanup."""

from __future__ import annotations

import asyncio
import builtins
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import core.hotkey as hotkey_mod  # noqa: E402
import core.wake_word as wake_word  # noqa: E402
import main as app_main  # noqa: E402
from core import audio_devices, runtime_log  # noqa: E402
from core.echo import EchoGuard  # noqa: E402
from core.routines.engine import RoutineEngine  # noqa: E402
from core.viseme import VisemeStream  # noqa: E402
from core.wake_word import WakeWordDetector  # noqa: E402
from dashboard.server import DashboardServer  # noqa: E402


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


class _HeadlessUI:
    """Minimal thread-safe UI stub for headless JarvisLive tests."""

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


def _make_jarvis(
    ui: _HeadlessUI | None = None,
    *,
    wake_enabled: bool = False,
    ptt_enabled: bool = False,
) -> app_main.JarvisLive:
    ui_obj = ui or _HeadlessUI()
    with (
        patch.object(app_main, "get_wake_word_enabled", return_value=wake_enabled),
        patch.object(app_main, "get_push_to_talk_enabled", return_value=ptt_enabled),
    ):
        return app_main.JarvisLive(ui_obj)  # type: ignore[arg-type]


def _make_play_host(audio_log: runtime_log.ComponentLogger) -> Any:
    return SimpleNamespace(
        ui=_HeadlessUI(),
        _audio_log=audio_log,
        audio_in_queue=asyncio.Queue(),
        _turn_done_event=asyncio.Event(),
        _out_latency=0.1,
        _play_cursor=0.0,
        _out_level=0.0,
        _visemes=VisemeStream(),
        _echo=EchoGuard(),
        set_speaking=lambda _val: None,
        _await_executor_future=app_main.JarvisLive._await_executor_future,
    )


def _read_all_logs(log_dir: Path) -> str:
    parts: list[str] = []
    for p in sorted(log_dir.glob("openagent.log*")):
        parts.append(p.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


def test_wake_detector_start_stop_race_and_concurrent_starts() -> None:
    # 1) stop() called while Model(...) construction is in flight aborts start() cleanly.
    model_entered = threading.Event()
    allow_model = threading.Event()
    model_builds = {"n": 0}

    class _GatedModel:
        def __init__(self, **_kw: object) -> None:
            model_builds["n"] += 1
            model_entered.set()
            allow_model.wait(timeout=3.0)

        def predict(self, _frame: Any) -> dict[str, float]:
            return {"hey_jarvis": 0.01}

        def reset(self) -> None:
            pass

    fake_oww = SimpleNamespace(Model=_GatedModel)
    with patch.dict(
        sys.modules, {"openwakeword": SimpleNamespace(), "openwakeword.model": fake_oww}
    ):
        det = WakeWordDetector(on_detect=lambda: None, logger=lambda _m: None)
        start_results: list[bool] = []
        t_start = threading.Thread(target=lambda: start_results.append(det.start()))
        t_start.start()
        assert model_entered.wait(timeout=2.0) is True

        # stop() races while Model(...) is still constructing.
        det.stop()
        allow_model.set()
        t_start.join(timeout=2.0)

        assert start_results == [False]
        assert det.ready is False
        assert det._running is False
        assert det._thread is None
        assert det._model is None

        # 2) Concurrent start() calls serialize cleanly and build Model once.
        model_builds["n"] = 0
        model_entered.clear()
        allow_model.clear()
        det2 = WakeWordDetector(on_detect=lambda: None, logger=lambda _m: None)
        res_pair: list[bool] = []
        t1 = threading.Thread(target=lambda: res_pair.append(det2.start()))
        t1.start()
        assert model_entered.wait(timeout=2.0) is True
        t2 = threading.Thread(target=lambda: res_pair.append(det2.start()))
        t2.start()
        time.sleep(0.05)
        allow_model.set()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)

        try:
            assert res_pair == [True, True]
            assert model_builds["n"] == 1
            assert det2.ready is True
            assert det2._thread is not None and det2._thread.is_alive()
        finally:
            det2.stop()
        assert det2._thread is None
        assert det2.ready is False


def test_wake_detector_repeated_cycles_and_reentrant_stop() -> None:
    detections: list[int] = []
    det_event = threading.Event()
    reentrant_stop_mode = {"enabled": False}

    class _DetectModel:
        def __init__(self, **_kw: object) -> None:
            pass

        def predict(self, frame: Any) -> dict[str, float]:
            val = int(frame[0]) if len(frame) else 0
            return {"hey_jarvis": 0.95 if val == 555 else 0.01}

        def reset(self) -> None:
            pass

    def _on_detect() -> None:
        detections.append(1)
        det_event.set()
        if reentrant_stop_mode["enabled"]:
            det.stop()

    fake_oww = SimpleNamespace(Model=_DetectModel)
    with patch.dict(
        sys.modules, {"openwakeword": SimpleNamespace(), "openwakeword.model": fake_oww}
    ):
        det = WakeWordDetector(on_detect=_on_detect, logger=lambda _m: None)
        # stop() before start() is a safe no-op.
        det.stop()
        assert det.ready is False
        assert det._thread is None

        # 6 rapid start -> feed -> detect -> stop cycles.
        wake_frame = np.full(1024, 555, dtype=np.int16)
        for cycle in range(6):
            det_event.clear()
            assert det.start() is True
            assert det.ready is True
            det.feed(wake_frame)
            assert det_event.wait(timeout=2.0) is True
            det.stop()
            assert det.ready is False
            assert det._running is False
            assert det._thread is None
            assert det._model is None
            assert det._queue.empty() is True
            assert len(detections) == cycle + 1

        # Double stop() is strictly idempotent.
        det.stop()
        det.stop()
        assert det.ready is False

        # Re-entrant stop() inside on_detect() does not deadlock on self-join.
        det_event.clear()
        reentrant_stop_mode["enabled"] = True
        assert det.start() is True
        worker = det._thread
        assert worker is not None
        det.feed(wake_frame)
        assert det_event.wait(timeout=2.0) is True
        worker.join(timeout=2.0)
        assert not worker.is_alive()
        assert det.ready is False
        assert det._running is False
        assert det._thread is None
        assert det._model is None


@pytest.mark.filterwarnings(
    "ignore:Exception in thread WakeWordThread:pytest.PytestUnhandledThreadExceptionWarning"
)
def test_wake_detector_loop_early_import_failure_and_predict_circuit_breaker(
    tmp_path: Path,
) -> None:
    logs: list[str] = []
    notices: list[str] = []
    detections: list[int] = []
    fail_mode = {"numpy": True, "predict_errors": 0, "raise_on_detect": False}
    numpy_import_hit = threading.Event()
    real_import = builtins.__import__

    def _guarded_import(
        name: str,
        globals_: Any = None,
        locals_: Any = None,
        fromlist: Any = (),
        level: int = 0,
    ) -> Any:
        if (
            fail_mode["numpy"]
            and name == "numpy"
            and threading.current_thread().name == "WakeWordThread"
        ):
            numpy_import_hit.set()
            raise ImportError("simulated numpy load failure")
        return real_import(name, globals_, locals_, fromlist, level)

    class _FaultyModel:
        def __init__(self, **_kw: object) -> None:
            pass

        def predict(self, frame: Any) -> dict[str, float]:
            if fail_mode["predict_errors"] > 0:
                fail_mode["predict_errors"] -= 1
                raise RuntimeError("corrupt onnx runtime state")
            val = int(frame[0]) if len(frame) else 0
            return {"hey_jarvis": 0.95 if val == 888 else 0.01}

        def reset(self) -> None:
            pass

    def _on_detect() -> None:
        if fail_mode["raise_on_detect"]:
            raise RuntimeError("on_detect callback failure")
        detections.append(1)

    fake_oww = SimpleNamespace(Model=_FaultyModel)
    with (
        patch.dict(
            sys.modules, {"openwakeword": SimpleNamespace(), "openwakeword.model": fake_oww}
        ),
        patch.object(builtins, "__import__", side_effect=_guarded_import),
    ):
        det = WakeWordDetector(
            on_detect=_on_detect,
            logger=logs.append,
            notify=notices.append,
        )
        # 1) Early import numpy failure in _loop must clear _running/_ready/_thread so restart works.
        assert det.start() is True
        assert numpy_import_hit.wait(timeout=2.0) is True
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and (det._thread is not None or det._running):
            time.sleep(0.01)
        assert det._running is False
        assert det.ready is False
        assert det._thread is None
        assert det._model is None

        # 2) Clear numpy failure, restart, survive transient predict + on_detect exceptions.
        fail_mode["numpy"] = False
        fail_mode["predict_errors"] = 3
        fail_mode["raise_on_detect"] = True
        assert det.start() is True
        for _ in range(3):
            det.feed(np.zeros(1024, dtype=np.int16))
        det.feed(np.full(1024, 888, dtype=np.int16))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not any("on_detect error" in m for m in logs):
            time.sleep(0.01)
        assert det.ready is True
        assert any("on_detect error" in m for m in logs)

        # Healthy prediction still fires after transient errors and callback exception.
        fail_mode["raise_on_detect"] = False
        det.feed(np.full(1024, 888, dtype=np.int16))
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not detections:
            time.sleep(0.01)
        assert detections == [1]

        # 3) >= _MAX_CONSECUTIVE_INFERENCE_ERRORS trips circuit breaker and clears state.
        worker2 = det._thread
        assert worker2 is not None
        fail_mode["predict_errors"] = wake_word._MAX_CONSECUTIVE_INFERENCE_ERRORS + 2
        for _ in range(wake_word._MAX_CONSECUTIVE_INFERENCE_ERRORS):
            det.feed(np.zeros(1024, dtype=np.int16))
        worker2.join(timeout=2.0)
        assert not worker2.is_alive()
        assert det._running is False
        assert det.ready is False
        assert det._thread is None
        assert det._model is None
        assert any("stopped after repeated inference errors" in m.lower() for m in logs)
        assert any("stopped after repeated errors" in m.lower() for m in notices)

        # Restartable again after circuit breaker.
        fail_mode["predict_errors"] = 0
        assert det.start() is True
        det.stop()

    runtime_log.shutdown_logging()
    contents = _read_all_logs(tmp_path / "logs")
    assert "Detector thread exited unexpectedly while _running=True" in contents


def test_wake_detector_concurrent_feed_during_stop_never_drops_sentinel() -> None:
    class _FastModel:
        def __init__(self, **_kw: object) -> None:
            pass

        def predict(self, _frame: Any) -> dict[str, float]:
            time.sleep(0.002)
            return {"hey_jarvis": 0.01}

        def reset(self) -> None:
            pass

    fake_oww = SimpleNamespace(Model=_FastModel)
    with patch.dict(
        sys.modules, {"openwakeword": SimpleNamespace(), "openwakeword.model": fake_oww}
    ):
        det = WakeWordDetector(on_detect=lambda: None, logger=lambda _m: None)
        frame = np.zeros(1024, dtype=np.int16)
        for _ in range(4):
            assert det.start() is True
            worker = det._thread
            assert worker is not None
            stop_feeding = threading.Event()
            feeder_started = threading.Event()

            def _hammer_feed() -> None:
                feeder_started.set()
                while not stop_feeding.is_set():
                    det.feed(frame)

            feeder = threading.Thread(target=_hammer_feed, daemon=True)
            feeder.start()
            assert feeder_started.wait(timeout=1.0) is True
            time.sleep(0.02)

            t0 = time.monotonic()
            det.stop()
            elapsed = time.monotonic() - t0
            stop_feeding.set()
            feeder.join(timeout=2.0)

            assert elapsed < 1.5
            assert not worker.is_alive()
            assert det._thread is None
            assert det._running is False
            assert det.ready is False


def test_jarvis_finish_and_toggle_off_stop_wake_init_and_detector() -> None:
    model_entered = threading.Event()
    allow_model = threading.Event()

    class _SlowLoadModel:
        def __init__(self, **_kw: object) -> None:
            model_entered.set()
            allow_model.wait(timeout=3.0)

        def predict(self, _frame: Any) -> dict[str, float]:
            return {"hey_jarvis": 0.01}

        def reset(self) -> None:
            pass

    fake_oww = SimpleNamespace(Model=_SlowLoadModel)
    with (
        patch.dict(
            sys.modules, {"openwakeword": SimpleNamespace(), "openwakeword.model": fake_oww}
        ),
        patch.object(app_main, "wake_is_ready", return_value=True),
        patch.object(app_main, "save_wake_word_enabled"),
    ):
        # 1) finish() while jarvis-wake-init is mid-Model(...) stops worker & detector cleanly.
        jarvis1 = _make_jarvis(_HeadlessUI(), wake_enabled=False)
        assert jarvis1._ui_wake_toggle(True) == "enabled"
        assert model_entered.wait(timeout=2.0) is True

        finish_done = threading.Event()

        def _do_finish() -> None:
            jarvis1.finish(timeout=2.0)
            finish_done.set()

        t_fin = threading.Thread(target=_do_finish)
        t_fin.start()
        time.sleep(0.05)
        allow_model.set()
        assert finish_done.wait(timeout=3.0) is True
        t_fin.join(timeout=2.0)

        assert jarvis1._wake_init_thread is None
        assert not jarvis1._wake_worker_threads
        if jarvis1._wake_detector is not None:
            assert jarvis1._wake_detector.ready is False
            assert jarvis1._wake_detector._thread is None

        # _ui_wake_toggle(True) after _shutdown_requested is rejected without spawning threads.
        assert jarvis1._ui_wake_toggle(True) == "disabled"
        assert jarvis1._wake_init_thread is None

        # 2) _ui_wake_toggle(True) -> (False) while Model(...) loads leaves WakeWordThread stopped.
        model_entered.clear()
        allow_model.clear()
        jarvis2 = _make_jarvis(_HeadlessUI(), wake_enabled=False)
        assert jarvis2._ui_wake_toggle(True) == "enabled"
        assert model_entered.wait(timeout=2.0) is True
        assert jarvis2._ui_wake_toggle(False) == "disabled"
        allow_model.set()

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with jarvis2._get_wake_workers_lock():
                active_workers = [t for t in jarvis2._wake_worker_threads if t.is_alive()]
            if not active_workers and (
                jarvis2._wake_detector is None or jarvis2._wake_detector._thread is None
            ):
                break
            time.sleep(0.01)

        assert jarvis2._wake_enabled is False
        assert jarvis2._awake is True
        assert jarvis2._wake_detector is not None
        assert jarvis2._wake_detector.ready is False
        assert jarvis2._wake_detector._thread is None

        # 3) Steady-state enable -> ready -> _ui_wake_toggle(False) stops WakeWordThread.
        assert jarvis2._ui_wake_toggle(True) == "enabled"
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not jarvis2._wake_detector.ready:
            time.sleep(0.01)
        assert jarvis2._wake_detector.ready is True
        assert jarvis2._ui_wake_toggle(False) == "disabled"
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and (
            jarvis2._wake_detector.ready or jarvis2._wake_detector._thread is not None
        ):
            time.sleep(0.01)
        assert jarvis2._wake_detector.ready is False
        assert jarvis2._wake_detector._thread is None
        jarvis2.finish(timeout=2.0)


def test_routine_shutdown_ptt_silent_stop_and_post_close_ui_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) RoutineEngine.shutdown(wait=...) bounds mid-tick wait and joins once unblocked.
    say_entered = threading.Event()
    allow_say = threading.Event()
    said: list[str] = []

    class _SlowRoutineHost:
        def ready(self) -> bool:
            return True

        def idle_seconds(self) -> float:
            return 30.0

        def say(self, text: str) -> None:
            say_entered.set()
            allow_say.wait(timeout=3.0)
            said.append(text)

        def log(self, _text: str) -> None:
            pass

    engine = RoutineEngine(
        tmp_path / "routines.json",
        _SlowRoutineHost(),
        tick=5.0,
        log=lambda _m: None,
        autostart=False,
    )
    engine.add("startup-msg", "say", "Good morning", {"type": "startup"})
    engine.session_started(True)
    engine.start()
    assert say_entered.wait(timeout=2.0) is True

    # Bounded shutdown returns promptly if tick is blocked, then joins cleanly once released.
    engine.shutdown(wait=0.05)
    assert engine._thread is not None
    allow_say.set()
    engine.shutdown(wait=2.0)
    assert engine._thread is None
    assert said == ["Good morning"]

    # 2) PushToTalk.stop(notify=False) clears held state without emitting release callback.
    events: list[bool] = []
    fake_ctypes = SimpleNamespace(
        windll=SimpleNamespace(user32=SimpleNamespace(GetAsyncKeyState=lambda _vk: 0x8000))
    )
    monkeypatch.setattr(hotkey_mod, "_OS", "Windows")
    monkeypatch.setattr(hotkey_mod, "_DEBOUNCE_S", 0.01)
    monkeypatch.setattr(hotkey_mod, "_POLL_HZ", 100.0)
    monkeypatch.setitem(sys.modules, "ctypes", fake_ctypes)

    ptt = hotkey_mod.PushToTalk(events.append)
    assert ptt.start() == "global"
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and not ptt.held:
        time.sleep(0.005)
    assert ptt.held is True
    assert events == [True]

    ptt.stop(notify=False)
    assert ptt.held is False
    assert ptt._thread is None
    assert events == [True]

    # 3) MainWindow.closeEvent() sets _closing and JarvisUI drops post-close worker callbacks.
    from PyQt6.QtWidgets import QApplication

    import ui as ui_mod

    app = QApplication.instance() or QApplication(sys.argv)
    face_png = str(Path(__file__).resolve().parent.parent / "config" / "openagent.png")
    with (
        patch("gui.window.MainWindow._check_config", return_value=True),
        patch("gui.window.MainWindow._warm_wake_state", lambda _self: None),
    ):
        jarvis_ui = ui_mod.JarvisUI(face_png)

    win = jarvis_ui._win
    jarvis_ui.set_state("LISTENING")
    app.processEvents()
    initial_state = win.hud.state
    win.close()
    app.processEvents()

    assert win._closing is True
    assert jarvis_ui._is_closing() is True

    worker_errors: list[BaseException] = []

    def _late_worker_calls() -> None:
        try:
            jarvis_ui.set_state("SPEAKING")
            jarvis_ui.write_log("late shutdown log")
            jarvis_ui.muted = True
            jarvis_ui.refresh_wake_buttons()
            jarvis_ui.set_audio_level(0.75)
            jarvis_ui.set_screen_sharing(True)
            jarvis_ui.set_ptt_shortcut(True)
        except BaseException as exc:  # pragma: no cover
            worker_errors.append(exc)

    t_w = threading.Thread(target=_late_worker_calls)
    t_w.start()
    t_w.join(timeout=2.0)
    app.processEvents()
    assert not worker_errors
    assert win.hud.state == initial_state


def test_play_audio_write_error_close_timeout_and_executor_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_devices, "_unreleased_stream_count", 0)

    # 1) Runtime stream.write() OSError closes stream, sets speaking False, and releases reservation.
    events1: list[str] = []
    speaking_vals: list[bool] = []

    class _WriteFailStream:
        latency = 0.05

        def start(self) -> None:
            events1.append("start")

        def write(self, _data: bytes) -> None:
            events1.append("write_fail")
            raise OSError("speaker unplugged")

        def stop(self) -> None:
            events1.append("stop")

        def close(self) -> None:
            events1.append("close")

    host1 = _make_play_host(runtime_log.get_logger("audio"))
    host1.set_speaking = speaking_vals.append

    async def scenario_write_err() -> None:
        await host1.audio_in_queue.put(b"\x01\x00" * 32)
        with pytest.raises(OSError, match="speaker unplugged"):
            await app_main.JarvisLive._play_audio(host1)

    with (
        patch.object(
            app_main, "sd", SimpleNamespace(RawOutputStream=lambda **_k: _WriteFailStream())
        ),
        patch.object(app_main, "get_output_device", return_value=""),
        patch.object(app_main.audio_devices, "resolve", return_value=None),
    ):
        asyncio.run(scenario_write_err())

    assert events1 == ["start", "write_fail", "stop", "close"]
    assert speaking_vals[-1] is False
    assert audio_devices.has_unreleased_streams() is False

    # 2) _close_stream_bounded() timeout during cancel marks unreleased, then releases when done.
    open_entered = threading.Event()
    allow_open = threading.Event()
    close_entered = threading.Event()
    allow_close = threading.Event()

    class _SlowCloseOnCancelStream:
        latency = 0.05

        def __init__(self) -> None:
            open_entered.set()
            allow_open.wait(timeout=2.0)

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def close(self) -> None:
            close_entered.set()
            allow_close.wait(timeout=3.0)

    host2 = _make_play_host(runtime_log.get_logger("audio"))
    await_call_idx = {"n": 0}

    async def _bounded_await(fut: asyncio.Future[Any], timeout: float = 3.0) -> bool:
        await_call_idx["n"] += 1
        if await_call_idx["n"] == 1:
            return await app_main.JarvisLive._await_executor_future(fut, timeout=2.0)
        return await app_main.JarvisLive._await_executor_future(fut, timeout=0.05)

    host2._await_executor_future = _bounded_await

    async def scenario_close_timeout() -> None:
        try:
            t = asyncio.create_task(app_main.JarvisLive._play_audio(host2))
            assert await asyncio.to_thread(open_entered.wait, 2.0) is True
            t.cancel()
            await asyncio.sleep(0.02)
            allow_open.set()
            assert await asyncio.to_thread(close_entered.wait, 2.0) is True
            with pytest.raises(asyncio.CancelledError):
                await t
            assert audio_devices.has_unreleased_streams() is True
            allow_close.set()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 2.0
            while audio_devices.has_unreleased_streams() and loop.time() < deadline:
                await asyncio.sleep(0.01)
            assert audio_devices.has_unreleased_streams() is False
        finally:
            allow_open.set()
            allow_close.set()

    with (
        patch.object(
            app_main,
            "sd",
            SimpleNamespace(RawOutputStream=lambda **_k: _SlowCloseOnCancelStream()),
        ),
        patch.object(app_main, "get_output_device", return_value=""),
        patch.object(app_main.audio_devices, "resolve", return_value=None),
    ):
        asyncio.run(scenario_close_timeout())

    # 3) run_in_executor RuntimeError during write/close triggers daemon fallback close cleanly.
    closed_fallback = threading.Event()

    class _FallbackCloseStream:
        latency = 0.05

        def start(self) -> None:
            pass

        def write(self, _data: bytes) -> None:
            pass

        def stop(self) -> None:
            pass

        def close(self) -> None:
            closed_fallback.set()

    host3 = _make_play_host(runtime_log.get_logger("audio"))

    async def scenario_exec_shutdown() -> None:
        await host3.audio_in_queue.put(b"\x01\x00" * 32)
        loop = asyncio.get_running_loop()
        orig_run_in_exec = loop.run_in_executor

        def _failing_exec(executor: Any, func: Any, *args: Any) -> Any:
            fn_name = getattr(func, "__name__", "")
            if fn_name in ("write", "_close_spk", "_close_late"):
                raise RuntimeError("cannot schedule new futures after shutdown")
            return orig_run_in_exec(executor, func, *args)

        with patch.object(loop, "run_in_executor", side_effect=_failing_exec):
            await app_main.JarvisLive._play_audio(host3)
        assert await asyncio.to_thread(closed_fallback.wait, 2.0) is True

    with (
        patch.object(
            app_main, "sd", SimpleNamespace(RawOutputStream=lambda **_k: _FallbackCloseStream())
        ),
        patch.object(app_main, "get_output_device", return_value=""),
        patch.object(app_main.audio_devices, "resolve", return_value=None),
    ):
        asyncio.run(scenario_exec_shutdown())

    assert audio_devices.has_unreleased_streams() is False


def test_jarvis_cleanup_wedged_mic_probe_wait_and_audio_queue_teardown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_devices, "_unreleased_stream_count", 0)

    # 1) _cleanup_runtime_tasks with wedged MicrophoneSupervisor preserves ownership & drains queues.
    ui = _HeadlessUI()
    jarvis = _make_jarvis(ui, wake_enabled=False)

    async def _never_finish() -> None:
        await asyncio.sleep(30.0)

    async def scenario_cleanup() -> None:
        in_q: asyncio.Queue[bytes] = asyncio.Queue()
        in_q.put_nowait(b"pcm-1")
        in_q.put_nowait(b"pcm-2")
        setattr(jarvis, "audio_in_queue", in_q)
        jarvis._play_cursor = 12.5

        dash = DashboardServer()
        dash._phone_audio_queue.put_nowait({"data": b"phone-1", "mime_type": "audio/pcm"})
        setattr(jarvis, "_dashboard", dash)

        monkeypatch.setattr(jarvis._mic_supervisor, "_run_active", True)
        monkeypatch.setattr(jarvis._mic_supervisor, "_opening_in_progress", True)
        monkeypatch.setattr(
            jarvis._mic_supervisor,
            "stop",
            lambda timeout=2.0: asyncio.sleep(0.0, result=False),
        )
        monkeypatch.setattr(jarvis._mic_supervisor, "request_stop", lambda: None)
        monkeypatch.setattr(jarvis._mic_supervisor, "emergency_close", lambda: None)
        mic_task = asyncio.create_task(_never_finish())
        sleep_task = asyncio.create_task(_never_finish())
        bg_task = jarvis._keep_task(asyncio.create_task(_never_finish()))
        summary_task = jarvis._track_summary_task(asyncio.create_task(_never_finish()))
        shutdown_task = jarvis._keep_task(asyncio.create_task(_never_finish()))
        jarvis._mic_task = mic_task
        jarvis._sleep_watch_task = sleep_task
        jarvis._shutdown_task = shutdown_task

        try:
            await jarvis._cleanup_runtime_tasks()
            assert mic_task.cancelled() is False
            assert jarvis._mic_task is mic_task
            assert sleep_task.cancelled() is True
            assert bg_task.cancelled() is True
            assert summary_task.cancelled() is False
            assert shutdown_task.cancelled() is False
            assert audio_devices.has_unreleased_streams() is True
            assert jarvis._probe_check_registered is True
            assert audio_devices._input_capture_active() is True
            assert jarvis.audio_in_queue is None
            assert jarvis._play_cursor == 0.0
            assert dash._phone_audio_queue.empty() is True
            assert dash.drain_phone_audio() == 0
        finally:
            for t in (mic_task, summary_task, shutdown_task):
                t.cancel()
            await asyncio.gather(mic_task, summary_task, shutdown_task, return_exceptions=True)

    asyncio.run(scenario_cleanup())
    monkeypatch.setattr(audio_devices, "_unreleased_stream_count", 0)
    audio_devices.set_input_active_probe_check(None)

    # 2) _listen_audio_after_device_probe exits promptly on shutdown even while prefetch_done is unset.
    unset_prefetch = threading.Event()
    listen_called = {"n": 0}
    jarvis2 = _make_jarvis(_HeadlessUI(), wake_enabled=False)

    async def _tracked_listen() -> None:
        listen_called["n"] += 1

    async def _fast_backoff(_delay: float) -> bool:
        await asyncio.sleep(0.01)
        return bool(jarvis2._shutdown_event and jarvis2._shutdown_event.is_set())

    async def scenario_prefetch_shutdown() -> None:
        with (
            patch("dashboard.server.DashboardServer", side_effect=RuntimeError("no dashboard")),
            patch.object(app_main.audio_devices, "configure"),
            patch.object(app_main.audio_devices, "prefetch", return_value=unset_prefetch),
            patch.object(jarvis2, "_listen_audio", side_effect=_tracked_listen),
            patch.object(jarvis2, "_resolve_engine_caps", return_value=None),
            patch.object(app_main, "_gemini_usable", return_value=False),
            patch.object(jarvis2, "_wait_backoff_or_shutdown", side_effect=_fast_backoff),
        ):
            run_task = asyncio.create_task(jarvis2.run())
            await asyncio.sleep(0.05)
            jarvis2.finish(timeout=2.0)
            await asyncio.wait_for(run_task, timeout=3.0)
            shut = getattr(jarvis2, "_shutdown_task", None)
            if shut is not None:
                await asyncio.wait_for(shut, timeout=2.0)

    asyncio.run(scenario_prefetch_shutdown())
    assert listen_called["n"] == 0
