"""Phase 4.1 regression tests for wake/sleep state, PTT lifecycle, sleep watch, and UI sync."""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import core.hotkey as hotkey_mod  # noqa: E402
import main as app_main  # noqa: E402
from core import runtime_log  # noqa: E402
from core.wake_word import WakeWordDetector  # noqa: E402
from dashboard.server import DashboardServer  # noqa: E402
from providers.engine_pipeline import PipelineEngine  # noqa: E402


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


class _HeadlessUI:
    """Minimal thread-safe UI stub for headless JarvisLive tests."""

    def __init__(self) -> None:
        self.muted = False
        self.current_file: str | None = None
        self.logs: list[str] = []
        self.states: list[str] = []
        self.refresh_calls = 0
        self.ptt_shortcut_calls: list[bool] = []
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

    def set_ptt_shortcut(self, needed: bool) -> None:
        self.ptt_shortcut_calls.append(bool(needed))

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


def test_concurrent_wake_sleep_manual_and_toggle_preserve_invariants() -> None:
    ui = _HeadlessUI()
    jarvis = _make_jarvis(ui, wake_enabled=True)
    jarvis._wake_detector = SimpleNamespace(ready=True, reset=lambda: None, stop=lambda: None)  # type: ignore[assignment]

    errors: list[BaseException] = []
    saved_values: list[bool] = []
    barrier = threading.Barrier(4)

    def _save_enabled(val: bool) -> None:
        saved_values.append(bool(val))

    with (
        patch.object(app_main, "wake_is_ready", return_value=True),
        patch.object(app_main, "save_wake_word_enabled", side_effect=_save_enabled),
    ):

        def _worker_wake() -> None:
            try:
                barrier.wait(timeout=2.0)
                for i in range(40):
                    jarvis.wake(reason=f"w{i}")
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def _worker_sleep() -> None:
            try:
                barrier.wait(timeout=2.0)
                for i in range(40):
                    jarvis.sleep(reason=f"s{i}")
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def _worker_manual() -> None:
            try:
                barrier.wait(timeout=2.0)
                for _ in range(40):
                    jarvis._ui_wake_manual()
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def _worker_toggle() -> None:
            try:
                barrier.wait(timeout=2.0)
                for i in range(40):
                    jarvis._ui_wake_toggle(i % 2 == 0)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [
            threading.Thread(target=_worker_wake),
            threading.Thread(target=_worker_sleep),
            threading.Thread(target=_worker_manual),
            threading.Thread(target=_worker_toggle),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        assert not errors
        # Settle to a deterministic disabled and then enabled state.
        assert jarvis._ui_wake_toggle(False) == "disabled"
        enabled, awake, seq = jarvis._wake_snapshot()
        assert enabled is False
        assert awake is True
        assert seq > 0
        assert ui.states[-1] == "LISTENING"
        assert saved_values[-1] is False

        assert jarvis._ui_wake_toggle(True) == "enabled"
        enabled2, awake2, _ = jarvis._wake_snapshot()
        assert enabled2 is True
        assert awake2 is False
        assert ui.states[-1] == "SLEEPING"
        assert saved_values[-1] is True


def test_sleep_guards_token_and_save_permission_error() -> None:
    ui = _HeadlessUI()
    jarvis = _make_jarvis(ui, wake_enabled=False)
    jarvis._awake = True

    # token=None must STILL refuse to sleep when wake word is disabled.
    assert jarvis.sleep(reason="timeout", token=None) is False
    assert jarvis._awake is True
    assert "SLEEPING" not in ui.states

    # already_ready toggle passes its token to sleep(); stale tokens are rejected.
    jarvis._wake_detector = SimpleNamespace(ready=True, reset=lambda: None, stop=lambda: None)  # type: ignore[assignment]
    with (
        patch.object(app_main, "wake_is_ready", return_value=True),
        patch.object(
            app_main, "save_wake_word_enabled", side_effect=PermissionError("read-only config")
        ),
    ):
        res_on = jarvis._ui_wake_toggle(True)
        assert res_on == "enabled"
        assert jarvis._wake_enabled is True
        assert jarvis._awake is False
        assert ui.states[-1] == "SLEEPING"
        assert any("read-only" in line.lower() for line in ui.logs)

        current_token = jarvis._wake_toggle_token
        jarvis.wake(reason="test")
        assert jarvis.sleep(reason="stale", token=current_token - 1) is False
        assert jarvis._awake is True
        assert jarvis.sleep(reason="current", token=current_token) is True
        assert jarvis._awake is False

        res_off = jarvis._ui_wake_toggle(False)
        assert res_off == "disabled"
        assert jarvis._wake_enabled is False
        assert jarvis._awake is True
        assert ui.states[-1] == "LISTENING"


def test_wake_detector_reset_gen_suppresses_stale_prediction() -> None:
    entered_predict = threading.Event()
    allow_predict = threading.Event()
    detections: list[int] = []
    call_idx = {"n": 0}
    resets = {"n": 0}

    class _FakeModel:
        def __init__(self, **_kw: object) -> None:
            pass

        def predict(self, _frame: Any) -> dict[str, float]:
            call_idx["n"] += 1
            if call_idx["n"] == 1:
                entered_predict.set()
                allow_predict.wait(timeout=3.0)
                return {"hey_jarvis": 0.99}
            return {"hey_jarvis": 0.01}

        def reset(self) -> None:
            resets["n"] += 1

    fake_oww = SimpleNamespace(Model=_FakeModel)
    with patch.dict(
        sys.modules, {"openwakeword": SimpleNamespace(), "openwakeword.model": fake_oww}
    ):
        det = WakeWordDetector(
            on_detect=lambda: detections.append(1),
            logger=lambda _m: None,
            notify=lambda _m: None,
        )
        assert det.start() is True
        try:
            det.feed(np.full(1024, 500, dtype=np.int16))
            assert entered_predict.wait(timeout=2.0)

            # Sleep calls reset() while stale audio is mid-predict().
            det.reset()
            gen_after_reset = det._reset_gen
            allow_predict.set()

            # Worker must discard the stale positive detection and stay alive.
            det.feed(np.zeros(1024, dtype=np.int16))
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and call_idx["n"] < 2:
                time.sleep(0.01)

            assert call_idx["n"] >= 2
            assert detections == []
            assert resets["n"] >= 1
            assert det.ready is True
            assert det._reset_gen == gen_after_reset
        finally:
            det.stop()


def test_push_to_talk_start_stop_poll_race_no_stale_or_duplicate_callbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[bool] = []
    key_down = {"active": True}
    poll_entered = threading.Event()

    def _fake_get_async_key_state(_vk: int) -> int:
        poll_entered.set()
        return 0x8000 if key_down["active"] else 0

    fake_ctypes = SimpleNamespace(
        windll=SimpleNamespace(user32=SimpleNamespace(GetAsyncKeyState=_fake_get_async_key_state))
    )
    monkeypatch.setattr(hotkey_mod, "_OS", "Windows")
    monkeypatch.setattr(hotkey_mod, "_DEBOUNCE_S", 0.01)
    monkeypatch.setattr(hotkey_mod, "_POLL_HZ", 100.0)
    monkeypatch.setitem(sys.modules, "ctypes", fake_ctypes)

    ptt = hotkey_mod.PushToTalk(events.append)
    # set_held deduplicates identical states.
    ptt.set_held(True)
    ptt.set_held(True)
    ptt.set_held(False)
    ptt.set_held(False)
    assert events == [True, False]
    events.clear()

    # Repeated start()/stop() while key is held emits clean True -> False without duplicates.
    for _ in range(4):
        poll_entered.clear()
        key_down["active"] = True
        assert ptt.start() == "global"
        assert poll_entered.wait(timeout=2.0)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and not ptt.held:
            time.sleep(0.005)
        assert ptt.held is True
        ptt.stop()
        assert ptt.held is False
        assert ptt.scope == "window"

    # Wait briefly to verify no stale poll thread emits after stop().
    time.sleep(0.05)
    assert events == [True, False] * 4

    # Stale _set_held / _finish_poll with superseded generation are ignored.
    ptt._held = True
    assert ptt._set_held(False, expected_gen=ptt._gen - 1) is False
    assert ptt.held is True
    ptt._finish_poll(ptt._gen - 1)
    assert ptt.held is True
    ptt._held = False


def test_jarvis_live_ptt_wake_ui_auto_turn_and_release_flush_order() -> None:
    ui = _HeadlessUI()
    jarvis = _make_jarvis(ui, wake_enabled=True, ptt_enabled=False)

    async def scenario() -> None:
        jarvis._loop = asyncio.get_running_loop()
        call_order: list[str] = []

        class _FakeSTT:
            async def transcribe(self, _pcm: bytes, _sr: int) -> str:
                return ""

        class _FakeLLM:
            pass

        engine = PipelineEngine(_FakeLLM(), _FakeSTT(), None, config=None, log=lambda _m: None)
        orig_send = engine.send_realtime_input
        orig_flush = engine.flush_microphone

        async def _tracked_send(*, audio: Any) -> None:
            call_order.append("send_audio")
            await orig_send(audio=audio)

        async def _tracked_flush(sample_rate: int = 16000) -> str:
            call_order.append("flush_microphone")
            return await orig_flush(sample_rate)

        engine.send_realtime_input = _tracked_send  # type: ignore[method-assign]
        engine.flush_microphone = _tracked_flush  # type: ignore[method-assign]

        jarvis.session = engine
        setattr(jarvis, "_engine", engine)
        jarvis.out_queue = asyncio.Queue(maxsize=10)
        jarvis._realtime_send_lock = asyncio.Lock()

        with patch("core.hotkey.PushToTalk.start", return_value="window"):
            scope = jarvis.set_push_to_talk(True)
        assert scope == "window"
        await asyncio.sleep(0.02)
        assert engine.auto_turn is False

        # _on_ptt(True) wakes assistant via wake(), bumping _wake_seq and publishing LISTENING.
        seq_before = jarvis._wake_seq
        jarvis._on_ptt(True)
        assert jarvis._awake is True
        assert jarvis._wake_seq > seq_before
        assert ui.states[-1] == "LISTENING"

        # Queue tail PCM, then release PTT: queued audio must drain BEFORE flush_microphone().
        jarvis.out_queue.put_nowait({"data": b"\x01\x00" * 32, "mime_type": "audio/pcm"})
        jarvis._on_ptt(False)
        await asyncio.sleep(0.05)
        assert call_order == ["send_audio", "flush_microphone"]

        # _on_ptt(False) must not clobber SPEAKING or MUTED.
        jarvis.set_speaking(True)
        assert ui.states[-1] == "SPEAKING"
        jarvis._on_ptt(False)
        assert ui.states[-1] == "SPEAKING"

        ui.muted = True
        ui_count = len(ui.states)
        jarvis._on_ptt(False)
        assert len(ui.states) == ui_count

        # Disabling PTT updates engine.auto_turn back to True and ignores stale callbacks.
        ui.muted = False
        jarvis.set_speaking(False)
        jarvis.set_push_to_talk(False)
        await asyncio.sleep(0.02)
        assert engine.auto_turn is True

        jarvis._on_ptt(True)
        assert jarvis._ptt_held is False

        jarvis._ptt_enabled = True
        jarvis._shutdown_requested = True
        jarvis._on_ptt(True)
        assert jarvis._ptt_held is False

        await engine.close()

    asyncio.run(scenario())


def test_ptt_release_rejects_callback_scheduled_before_release() -> None:
    """A callback captured in a completed PTT turn must not reach the next turn."""
    ui = _HeadlessUI()
    jarvis = _make_jarvis(ui, wake_enabled=False, ptt_enabled=False)

    class _QueuedLoop:
        def __init__(self) -> None:
            self.callbacks: list[tuple[Any, tuple[Any, ...]]] = []

        def is_closed(self) -> bool:
            return False

        def call_soon_threadsafe(self, callback: Any, *args: Any) -> None:
            self.callbacks.append((callback, args))

        def run_next(self) -> None:
            callback, args = self.callbacks.pop(0)
            callback(*args)

    class _Engine:
        def __init__(self) -> None:
            self.received: list[bytes] = []
            self.flushes: list[list[bytes]] = []
            self.flush_done = asyncio.Event()

        async def send_realtime_input(self, *, audio: Any) -> None:
            self.received.append(bytes(getattr(audio, "data", b"")))

        async def flush_microphone(self, _sample_rate: int) -> str:
            self.flushes.append(list(self.received))
            self.received.clear()
            self.flush_done.set()
            return ""

    async def scenario() -> None:
        jarvis._loop = asyncio.get_running_loop()
        jarvis.out_queue = asyncio.Queue(maxsize=10)
        jarvis._realtime_send_lock = asyncio.Lock()
        engine = _Engine()
        jarvis.session = engine
        jarvis._engine = engine  # type: ignore[assignment]
        callback_loop = _QueuedLoop()

        with patch("core.hotkey.PushToTalk.start", return_value="window"):
            jarvis.set_push_to_talk(True)
        jarvis._on_ptt(True)

        # The PortAudio callback has accepted this frame but has not delivered it
        # to the voice loop when the key is released.
        app_main.JarvisLive._handle_mic_frame(
            jarvis,
            np.array([101, 102], dtype=np.int16),
            callback_loop,  # type: ignore[arg-type]
        )
        assert len(callback_loop.callbacks) == 1

        jarvis._on_ptt(False)
        await asyncio.wait_for(engine.flush_done.wait(), timeout=1.0)
        engine.flush_done.clear()
        assert engine.flushes == [[]]

        # Delivering the old callback after release must not put it into the next turn.
        callback_loop.run_next()
        jarvis._on_ptt(True)
        # Interrupt is another boundary: a callback accepted before it must not
        # refill the queue after its loop-side drain.
        app_main.JarvisLive._handle_mic_frame(
            jarvis,
            np.array([151, 152], dtype=np.int16),
            callback_loop,  # type: ignore[arg-type]
        )
        jarvis.interrupt()
        callback_loop.run_next()
        assert jarvis.out_queue.empty()

        # The interruption opens an echo-tail guard; clear it here so this test
        # isolates PTT generation acceptance rather than echo classification.
        jarvis._tail_until = 0.0
        app_main.JarvisLive._handle_mic_frame(
            jarvis,
            np.array([201, 202], dtype=np.int16),
            callback_loop,  # type: ignore[arg-type]
        )
        callback_loop.run_next()
        jarvis._on_ptt(False)
        await asyncio.wait_for(engine.flush_done.wait(), timeout=1.0)

        assert engine.flushes == [[], [np.array([201, 202], dtype=np.int16).tobytes()]]

        # Shutdown invalidates the active capture generation before stopping PTT.
        jarvis._on_ptt(True)
        app_main.JarvisLive._handle_mic_frame(
            jarvis,
            np.array([251, 252], dtype=np.int16),
            callback_loop,  # type: ignore[arg-type]
        )
        jarvis._stop_wake_and_ptt()
        callback_loop.run_next()
        assert jarvis.out_queue.empty()

    asyncio.run(scenario())


def test_sleep_watch_and_require_idle_guards() -> None:
    ui = _HeadlessUI()
    jarvis = _make_jarvis(ui, wake_enabled=True)
    jarvis._wake_detector = SimpleNamespace(ready=True, reset=lambda: None, stop=lambda: None)  # type: ignore[assignment]
    jarvis._wake_sleep_timeout = 10.0

    # 1) Direct require_idle_s atomic guards on sleep().
    jarvis._awake = True
    jarvis.session = object()
    jarvis._last_user_speech = time.monotonic() - 20.0

    jarvis._ptt_held = True
    assert jarvis.sleep(reason="idle", require_idle_s=10.0) is False
    jarvis._ptt_held = False

    jarvis._is_speaking = True
    assert jarvis.sleep(reason="idle", require_idle_s=10.0) is False
    jarvis._is_speaking = False

    jarvis._active_tool_calls = 1
    assert jarvis.sleep(reason="idle", require_idle_s=10.0) is False
    jarvis._active_tool_calls = 0

    sess = jarvis.session
    jarvis.session = None
    assert jarvis.sleep(reason="idle", require_idle_s=10.0) is False
    jarvis.session = sess

    # Text command / speech activity resets _last_user_speech and blocks idle sleep.
    async def check_text_and_watch() -> None:
        jarvis._loop = asyncio.get_running_loop()
        sent_turns: list[Any] = []

        class _FakeSession:
            async def send_client_content(self, **kwargs: Any) -> None:
                sent_turns.append(kwargs)

        jarvis.session = _FakeSession()
        jarvis._on_text_command("hello jarvis")
        await asyncio.sleep(0.02)
        assert len(sent_turns) == 1
        assert jarvis.sleep(reason="idle", require_idle_s=10.0) is False

        # Now run _run_sleep_watch() with fast sleep ticks and verify guards + auto-sleep.
        jarvis._shutdown_event = asyncio.Event()
        jarvis._wake_sleep_timeout = 0.06
        jarvis._last_user_speech = time.monotonic() - 1.0
        jarvis._ptt_held = True

        real_sleep = asyncio.sleep

        async def _fast_sleep(_sec: float) -> None:
            # Sleep >15.6ms so Windows GetTickCount64 / asyncio clock advances every tick.
            await real_sleep(0.025)

        with patch.object(app_main.asyncio, "sleep", side_effect=_fast_sleep):
            watch_task = asyncio.create_task(jarvis._run_sleep_watch())
            await real_sleep(0.08)
            assert jarvis._awake is True  # _ptt_held kept assistant awake

            # Release PTT and test fresh speech activity via PipelineEngine callback.
            jarvis._ptt_held = False

            class _FakeSTT:
                async def transcribe(self, _pcm: bytes, _sr: int) -> str:
                    return ""

            class _FakeLLM:
                pass

            engine = PipelineEngine(_FakeLLM(), _FakeSTT(), None, config=None, log=lambda _m: None)
            engine.on_speech_activity = jarvis._note_user_speech
            engine._notify_speech_activity()
            assert jarvis._awake is True

            for _ in range(30):
                if not jarvis._awake:
                    break
                await real_sleep(0.025)
            assert jarvis._awake is False
            assert ui.states[-1] == "SLEEPING"
            jarvis._shutdown_event.set()
            await asyncio.wait_for(watch_task, timeout=2.0)
            await engine.close()

    asyncio.run(check_text_and_watch())


def test_mainwindow_ui_sync_mute_projection_wake_buttons_and_ptt_shortcut() -> None:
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
    try:
        # 1) _wake_state() fallback before JarvisLive binds wake_get_state: awake == (not enabled).
        with (
            patch("core.wake_word.is_ready", return_value=True),
            patch("memory.config_manager.get_wake_word_enabled", return_value=True),
        ):
            st_on = win._wake_state()
        assert st_on == {"ready": True, "enabled": True, "awake": False}

        with (
            patch("core.wake_word.is_ready", return_value=True),
            patch("memory.config_manager.get_wake_word_enabled", return_value=False),
        ):
            st_off = win._wake_state()
        assert st_off == {"ready": True, "enabled": False, "awake": True}

        # 2) _backend_state + _muted projection across worker-thread mute & unmute.
        jarvis_ui.set_state("SLEEPING")
        app.processEvents()
        assert win.hud.state == "SLEEPING"
        assert win._state_chip._state == "SLEEPING"

        t = threading.Thread(target=lambda: setattr(jarvis_ui, "muted", True))
        t.start()
        t.join(timeout=2.0)
        app.processEvents()
        assert jarvis_ui.muted is True
        assert win.hud.state == "MUTED"
        assert win._state_chip._state == "MUTED"

        # Backend transitions while muted stay masked as MUTED, then restore on unmute.
        jarvis_ui.set_state("SPEAKING")
        app.processEvents()
        assert win.hud.state == "MUTED"
        assert win.hud.speaking is False
        assert win._state_chip._state == "MUTED"

        jarvis_ui.muted = False
        app.processEvents()
        assert win.hud.state == "SPEAKING"
        assert win.hud.speaking is True
        assert win._state_chip._state == "SPEAKING"

        jarvis_ui.set_state("SLEEPING")
        app.processEvents()
        jarvis_ui.muted = True
        app.processEvents()
        assert win._state_chip._state == "MUTED"
        jarvis_ui.muted = False
        app.processEvents()
        assert win.hud.state == "SLEEPING"
        assert win._state_chip._state == "SLEEPING"

        # 3) refresh_wake_buttons() from worker thread updates _wake_sleep_btn.
        live_state = {"ready": True, "enabled": True, "awake": False}
        jarvis_ui.wake_get_state = lambda: dict(live_state)
        t_ref = threading.Thread(target=jarvis_ui.refresh_wake_buttons)
        t_ref.start()
        t_ref.join(timeout=2.0)
        app.processEvents()
        assert "WAKE NOW" in win._wake_sleep_btn.text()

        live_state["awake"] = True
        jarvis_ui.refresh_wake_buttons()
        app.processEvents()
        assert "SLEEP NOW" in win._wake_sleep_btn.text()

        # 4) _apply_ptt_shortcut() deduplicates auto-repeat press and cleans up timer/shortcut.
        holds: list[bool] = []
        jarvis_ui.ptt_hold = holds.append

        # Turning off when no shortcut exists must not emit spurious False.
        jarvis_ui.set_ptt_shortcut(False)
        app.processEvents()
        assert holds == []

        jarvis_ui.set_ptt_shortcut(True)
        app.processEvents()
        assert win._ptt_sc is not None
        assert win._ptt_release is not None
        assert win._ptt_release.interval() == 650

        win._ptt_sc.activated.emit()
        win._ptt_sc.activated.emit()
        app.processEvents()
        assert holds == [True]

        jarvis_ui.set_ptt_shortcut(False)
        app.processEvents()
        assert holds == [True, False]
        assert win._ptt_sc is None
        assert win._ptt_release is None
    finally:
        win.close()


def test_dashboard_wake_callback_wiring() -> None:
    server = DashboardServer()
    server._tokens["tok-wake"] = time.time()
    woke_reasons: list[str] = []

    ui = _HeadlessUI()
    jarvis = _make_jarvis(ui, wake_enabled=True)
    jarvis._awake = False

    def _wake_cb() -> None:
        if jarvis.wake(reason="remote dashboard", require_enabled=True):
            woke_reasons.append("remote dashboard")
        jarvis._note_user_speech()

    server.set_wake_callback(_wake_cb)

    async def _send_requests() -> None:
        transport = httpx.ASGITransport(app=server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            unauth = await client.post("/api/wake")
            assert unauth.status_code == 401
            assert jarvis._awake is False

            ok = await client.post("/api/wake", headers={"Authorization": "Bearer tok-wake"})
            assert ok.status_code == 200
            assert ok.json() == {"ok": True}

    asyncio.run(_send_requests())
    assert woke_reasons == ["remote dashboard"]
    assert jarvis._awake is True
    assert ui.states[-1] == "LISTENING"

    # Also verify JarvisLive.run() binds DashboardServer.set_wake_callback.
    bound_callbacks: list[Any] = []

    class _FakeDash:
        def set_connect_callback(self, _cb: Any) -> None:
            pass

        def set_wake_callback(self, cb: Any) -> None:
            bound_callbacks.append(cb)

        async def serve(self) -> None:
            while True:
                await asyncio.sleep(0.1)

        async def broadcast(self, _msg: Any) -> None:
            pass

    async def _idle() -> None:
        while True:
            await asyncio.sleep(0.1)

    jarvis2 = _make_jarvis(_HeadlessUI(), wake_enabled=True)
    jarvis2._awake = False

    async def _run_brief() -> None:
        with (
            patch("dashboard.server.DashboardServer", return_value=_FakeDash()),
            patch.object(app_main.audio_devices, "configure"),
            patch.object(
                app_main.audio_devices,
                "prefetch",
                return_value=SimpleNamespace(is_set=lambda: True),
            ),
            patch.object(jarvis2, "_ensure_wake_detector", return_value=True),
            patch.object(jarvis2, "_listen_audio", side_effect=_idle),
            patch.object(jarvis2, "_run_sleep_watch", side_effect=_idle),
            patch.object(jarvis2, "_resolve_engine_caps", return_value=None),
            patch.object(app_main, "_gemini_usable", return_value=False),
            patch.object(jarvis2, "_wait_backoff_or_shutdown", return_value=True),
        ):
            await jarvis2.run()

    asyncio.run(_run_brief())
    assert len(bound_callbacks) == 1
    bound_callbacks[0]()
    assert jarvis2._awake is True


def test_ptt_release_preserves_inflight_frame_and_isolates_next_press() -> None:
    """Release keeps already-captured frames for that turn without draining the next press."""
    ui = _HeadlessUI()
    jarvis = _make_jarvis(ui, wake_enabled=False, ptt_enabled=False)

    class _Engine:
        def __init__(self) -> None:
            self.received: list[bytes] = []
            self.flushes: list[list[bytes]] = []
            self.flush_count = 0
            self.flush_done = asyncio.Event()

        async def send_realtime_input(self, *, audio: Any) -> None:
            self.received.append(bytes(getattr(audio, "data", b"")))

        async def flush_microphone(self, _sample_rate: int) -> str:
            self.flushes.append(list(self.received))
            self.received.clear()
            self.flush_count += 1
            if self.flush_count >= 2:
                self.flush_done.set()
            return ""

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        jarvis._loop = loop
        jarvis.out_queue = asyncio.Queue(maxsize=10)
        jarvis._realtime_send_lock = asyncio.Lock()
        engine = _Engine()
        jarvis.session = engine
        jarvis._engine = engine  # type: ignore[assignment]

        with patch("core.hotkey.PushToTalk.start", return_value="window"):
            jarvis.set_push_to_talk(True)

        # Turn 1: frame scheduled on the real loop before release must be preserved.
        jarvis._on_ptt(True)
        jarvis._tail_until = 0.0
        frame1 = np.array([11, 12], dtype=np.int16)
        app_main.JarvisLive._handle_mic_frame(jarvis, frame1, loop)
        jarvis._on_ptt(False)

        # Turn 2 begins before Turn 1's _flush_ptt_turn coroutine runs.
        jarvis._on_ptt(True)
        frame2 = np.array([21, 22], dtype=np.int16)
        app_main.JarvisLive._handle_mic_frame(jarvis, frame2, loop)
        jarvis._on_ptt(False)

        await asyncio.wait_for(engine.flush_done.wait(), timeout=2.0)
        assert engine.flushes == [[frame1.tobytes()], [frame2.tobytes()]]

    asyncio.run(scenario())


def test_ptt_ignores_retired_watcher_callback() -> None:
    """An exiting retired PushToTalk watcher must not release a newer watcher hold."""
    ui = _HeadlessUI()
    jarvis = _make_jarvis(ui, wake_enabled=False, ptt_enabled=False)
    callbacks: list[Any] = []

    class _FakePTT:
        label = "Ctrl+Space"

        def __init__(self, on_change: Any) -> None:
            callbacks.append(on_change)

        def start(self) -> str:
            return "global"

        def stop(self) -> None:
            pass

    with patch("core.hotkey.PushToTalk", _FakePTT):
        jarvis.set_push_to_talk(True)
        jarvis.set_push_to_talk(False)
        jarvis.set_push_to_talk(True)

    assert len(callbacks) == 2
    old_cb, new_cb = callbacks
    new_cb(True)
    assert jarvis._ptt_held is True
    old_cb(False)
    assert jarvis._ptt_held is True
    new_cb(False)
    assert jarvis._ptt_held is False


def test_routine_engine_shutdown_does_not_block_on_save_lock(tmp_path: Path) -> None:
    """RoutineEngine.shutdown() must not block on _lock held during disk _save()."""
    from core.routines.engine import RoutineEngine

    eng = RoutineEngine(tmp_path / "routines.json", host=None, autostart=False)
    eng.start()
    entered = threading.Event()
    release = threading.Event()

    def _hold_lock() -> None:
        with eng._lock:
            entered.set()
            release.wait(timeout=2.0)

    holder = threading.Thread(target=_hold_lock, daemon=True)
    holder.start()
    assert entered.wait(timeout=1.0) is True
    try:
        t0 = time.monotonic()
        eng.shutdown(wait=0.05)
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5
    finally:
        release.set()
        holder.join(timeout=1.0)


def test_wake_detector_discards_pre_reset_frame_and_triggers_on_error() -> None:
    """Frames captured before reset() are discarded, and error limit invokes on_error."""
    predictions: list[int] = []
    detections: list[int] = []
    error_fired = threading.Event()
    gate_entered = threading.Event()
    release_gate = threading.Event()

    class _Model:
        def predict(self, frame: Any) -> dict[str, float]:
            val = int(frame[0])
            if val == 0:
                gate_entered.set()
                release_gate.wait(timeout=3.0)
                return {"hey_jarvis": 0.0}
            predictions.append(val)
            if val < 0:
                raise RuntimeError("boom")
            return {"hey_jarvis": 0.99}

        def reset(self) -> None:
            pass

    fake_oww = SimpleNamespace(Model=lambda **_kw: _Model())
    with patch.dict(
        sys.modules, {"openwakeword": SimpleNamespace(), "openwakeword.model": fake_oww}
    ):
        det = WakeWordDetector(
            on_detect=lambda: detections.append(1),
            on_error=error_fired.set,
        )
        assert det.start() is True
        try:
            # Hold the worker inside predict(0) so 777 is guaranteed in the queue when reset() runs.
            det.feed(np.array([0], dtype=np.int16))
            assert gate_entered.wait(timeout=2.0) is True
            det.feed(np.array([777], dtype=np.int16))
            det.reset()
            release_gate.set()
            # Trigger the inference error limit.
            for _ in range(10):
                det.feed(np.array([-1], dtype=np.int16))
            assert error_fired.wait(timeout=3.0) is True
            assert detections == []
            assert 777 not in predictions
        finally:
            release_gate.set()
            det.stop()


def test_ptt_send_realtime_does_not_mix_two_turns_before_first_flush() -> None:
    """Running _send_realtime() concurrently must not mix Turn 1 and Turn 2 before flush."""
    ui = _HeadlessUI()
    jarvis = _make_jarvis(ui, wake_enabled=False, ptt_enabled=False)

    class _Engine:
        def __init__(self) -> None:
            self.received: list[bytes] = []
            self.flushes: list[list[bytes]] = []
            self.flush_count = 0
            self.flush_done = asyncio.Event()

        async def send_realtime_input(self, *, audio: Any) -> None:
            self.received.append(bytes(getattr(audio, "data", b"")))

        async def flush_microphone(self, _sample_rate: int) -> str:
            self.flushes.append(list(self.received))
            self.received.clear()
            self.flush_count += 1
            if self.flush_count >= 2:
                self.flush_done.set()
            return ""

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        jarvis._loop = loop
        jarvis.out_queue = asyncio.Queue(maxsize=10)
        jarvis._realtime_send_lock = asyncio.Lock()
        engine = _Engine()
        jarvis.session = engine
        jarvis._engine = engine  # type: ignore[assignment]

        sender = asyncio.create_task(jarvis._send_realtime())
        try:
            with patch("core.hotkey.PushToTalk.start", return_value="window"):
                jarvis.set_push_to_talk(True)

            jarvis._on_ptt(True)
            jarvis._tail_until = 0.0
            frame1 = np.array([31, 32], dtype=np.int16)
            app_main.JarvisLive._handle_mic_frame(jarvis, frame1, loop)
            jarvis._on_ptt(False)

            jarvis._on_ptt(True)
            frame2 = np.array([41, 42], dtype=np.int16)
            app_main.JarvisLive._handle_mic_frame(jarvis, frame2, loop)
            # Let _send_realtime() process queued items before Turn 1 flush finishes.
            await asyncio.sleep(0.05)
            jarvis._on_ptt(False)

            await asyncio.wait_for(engine.flush_done.wait(), timeout=2.0)
            assert engine.flushes == [[frame1.tobytes()], [frame2.tobytes()]]
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)

    asyncio.run(scenario())


def test_dashboard_phone_audio_disconnect_only_drains_own_frames() -> None:
    """Disconnecting one phone-audio socket must not discard another phone's frames."""
    srv = DashboardServer()
    owner_a = object()
    owner_b = object()
    assert srv.enqueue_phone_audio(b"\x01\x00", owner=owner_a) is True
    assert srv.enqueue_phone_audio(b"\x02\x00", owner=owner_b) is True

    assert srv.drain_phone_audio(owner=owner_a) == 1
    assert srv._phone_audio_bytes == 2

    async def _pop() -> dict[str, Any]:
        return await srv.get_phone_audio()

    item = asyncio.run(_pop())
    assert item == {"data": b"\x02\x00", "mime_type": "audio/pcm"}
    assert srv._phone_audio_bytes == 0
