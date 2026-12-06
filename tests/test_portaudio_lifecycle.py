from __future__ import annotations

import asyncio
import atexit
import os
import sys
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest

import main as app_main
from core import audio_devices, runtime_log, tts
from core.echo import EchoGuard
from core.mic_supervisor import MicrophoneSupervisor
from core.viseme import VisemeStream


class _FakeSpeakerUI:
    def __init__(self) -> None:
        self.logs: list[str] = []

    def write_log(self, msg: str) -> None:
        self.logs.append(msg)

    def push_visemes(self, *_args: Any) -> None:
        pass

    def set_audio_level(self, _lvl: float) -> None:
        pass


def _make_play_host(audio_log: runtime_log.ComponentLogger) -> Any:
    return SimpleNamespace(
        ui=_FakeSpeakerUI(),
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


def test_play_audio_waits_for_inflight_write_before_close_on_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_devices, "_unreleased_stream_count", 0)

    write_entered = threading.Event()
    allow_write_exit = threading.Event()
    events: list[str] = []
    write_active = {"flag": False}
    closed_during_write = {"flag": False}

    class _TrackedOutStream:
        latency = 0.05

        def start(self) -> None:
            events.append("start")

        def write(self, _data: bytes) -> None:
            write_active["flag"] = True
            write_entered.set()
            allow_write_exit.wait(timeout=3.0)
            write_active["flag"] = False
            events.append("write_done")

        def stop(self) -> None:
            if write_active["flag"]:
                closed_during_write["flag"] = True
            events.append("stop")

        def close(self) -> None:
            if write_active["flag"]:
                closed_during_write["flag"] = True
            events.append("close")

    fake_sd = SimpleNamespace(RawOutputStream=lambda **_kw: _TrackedOutStream())
    host = _make_play_host(runtime_log.get_logger("audio"))

    async def scenario() -> None:
        await host.audio_in_queue.put(b"\x01\x00" * 64)
        task = asyncio.create_task(app_main.JarvisLive._play_audio(host))
        assert await asyncio.to_thread(write_entered.wait, 2.0) is True
        # PortAudio ownership must be recorded before shutdown can inspect it.
        assert audio_devices.has_unreleased_streams() is True
        task.cancel()
        await asyncio.sleep(0.05)
        # Must NOT have stopped or closed while stream.write() is still running.
        assert "stop" not in events
        assert "close" not in events
        allow_write_exit.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    with (
        patch.object(app_main, "sd", fake_sd),
        patch.object(app_main, "get_output_device", return_value=""),
        patch.object(app_main.audio_devices, "resolve", return_value=None),
    ):
        asyncio.run(scenario())

    assert closed_during_write["flag"] is False
    assert events == ["start", "write_done", "stop", "close"]
    assert audio_devices.has_unreleased_streams() is False


def test_play_audio_custom_fallback_and_start_failure_closes_leaked_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_devices, "_unreleased_stream_count", 0)

    opened_devices: list[Any] = []
    closed_devices: list[Any] = []
    default_started = threading.Event()

    class _StreamForDevice:
        def __init__(self, device: Any) -> None:
            self.device = device
            self.latency = 0.04
            opened_devices.append(device)

        def start(self) -> None:
            if self.device == 7:
                raise OSError("custom speaker failed on start")
            default_started.set()

        def write(self, _data: bytes) -> None:
            pass

        def stop(self) -> None:
            pass

        def close(self) -> None:
            closed_devices.append(self.device)

    fake_sd = SimpleNamespace(RawOutputStream=lambda **kw: _StreamForDevice(kw.get("device")))
    host = _make_play_host(runtime_log.get_logger("audio"))

    async def scenario() -> None:
        task = asyncio.create_task(app_main.JarvisLive._play_audio(host))
        assert await asyncio.to_thread(default_started.wait, 2.0) is True
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    with (
        patch.object(app_main, "sd", fake_sd),
        patch.object(app_main, "get_output_device", return_value="USB Speaker"),
        patch.object(app_main.audio_devices, "resolve", return_value=7),
    ):
        asyncio.run(scenario())

    # Custom device (7) failed in start() -> immediately closed; fallback (None) opened and closed.
    assert opened_devices == [7, None]
    assert closed_devices == [7, None]


def test_play_audio_cancels_slow_open_and_marks_hung_write_without_closing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_devices, "_unreleased_stream_count", 0)

    # 1. Slow open cancelled before RawOutputStream returns -> closes once open finishes.
    open_entered = threading.Event()
    allow_open = threading.Event()
    closed_slow: list[str] = []

    class _SlowOpenStream:
        latency = 0.05

        def __init__(self) -> None:
            open_entered.set()
            allow_open.wait(timeout=2.0)

        def start(self) -> None:
            pass

        def stop(self) -> None:
            closed_slow.append("stop")

        def close(self) -> None:
            closed_slow.append("close")

    host1 = _make_play_host(runtime_log.get_logger("audio"))
    with (
        patch.object(
            app_main, "sd", SimpleNamespace(RawOutputStream=lambda **_k: _SlowOpenStream())
        ),
        patch.object(app_main, "get_output_device", return_value=""),
        patch.object(app_main.audio_devices, "resolve", return_value=None),
    ):

        async def scenario_slow_open() -> None:
            t = asyncio.create_task(app_main.JarvisLive._play_audio(host1))
            assert await asyncio.to_thread(open_entered.wait, 2.0) is True
            t.cancel()
            await asyncio.sleep(0.03)
            allow_open.set()
            with pytest.raises(asyncio.CancelledError):
                await t

        asyncio.run(scenario_slow_open())
    assert closed_slow == ["stop", "close"]

    # 2. Hung write exceeding drain timeout -> never calls close() while write is active.
    hung_entered = threading.Event()
    release_hung = threading.Event()
    hung_closed_event = threading.Event()
    hung_closed = {"count": 0}

    class _HungWriteStream:
        latency = 0.05

        def start(self) -> None:
            pass

        def write(self, _data: bytes) -> None:
            hung_entered.set()
            release_hung.wait(timeout=2.0)

        def stop(self) -> None:
            hung_closed["count"] += 1

        def close(self) -> None:
            hung_closed["count"] += 1
            hung_closed_event.set()

    host2 = _make_play_host(runtime_log.get_logger("audio"))

    async def fast_await(fut: asyncio.Future[Any], timeout: float = 0.05) -> bool:
        return await app_main.JarvisLive._await_executor_future(fut, timeout=0.05)

    host2._await_executor_future = fast_await

    with (
        patch.object(
            app_main, "sd", SimpleNamespace(RawOutputStream=lambda **_k: _HungWriteStream())
        ),
        patch.object(app_main, "get_output_device", return_value=""),
        patch.object(app_main.audio_devices, "resolve", return_value=None),
    ):

        async def scenario_hung_write() -> None:
            try:
                await host2.audio_in_queue.put(b"\x01\x00" * 32)
                t = asyncio.create_task(app_main.JarvisLive._play_audio(host2))
                assert await asyncio.to_thread(hung_entered.wait, 2.0) is True
                t.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await t
                assert hung_entered.is_set() and not release_hung.is_set()
                assert audio_devices.has_unreleased_streams() is True
                assert hung_closed["count"] == 0
                release_hung.set()
                assert await asyncio.to_thread(hung_closed_event.wait, 2.0) is True
                loop = asyncio.get_running_loop()
                cleanup_deadline = loop.time() + 2.0
                while audio_devices.has_unreleased_streams() and loop.time() < cleanup_deadline:
                    await asyncio.sleep(0.01)
                assert audio_devices.has_unreleased_streams() is False
            finally:
                release_hung.set()

        asyncio.run(scenario_hung_write())

    assert hung_closed["count"] == 2
    assert audio_devices.has_unreleased_streams() is False
    monkeypatch.setattr(audio_devices, "_unreleased_stream_count", 0)


def test_audio_devices_probe_measure_and_tone_never_leak_streams(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_devices, "_probe_results", {})
    closed_calls: list[str] = []

    class _FailingWriteStream:
        def start(self) -> None:
            pass

        def write(self, _buf: bytes) -> None:
            raise OSError("device disconnected during write")

        def stop(self) -> None:
            closed_calls.append("stop")
            raise OSError("stop failed after unplug")

        def close(self) -> None:
            closed_calls.append("close")

    fake_sd = SimpleNamespace(
        RawOutputStream=lambda **_kw: _FailingWriteStream(),
        InputStream=lambda **_kw: _FailingWriteStream(),
        RawInputStream=lambda **_kw: _FailingWriteStream(),
    )
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)

    assert audio_devices._transport_works(0, "output", ("mme", "output")) is False
    assert closed_calls == ["stop", "close"]

    # _usable closes cleanly even when stop() raises after start() succeeds.
    closed_calls.clear()
    assert audio_devices._usable(0, "output") is True
    assert closed_calls == ["stop", "close"]

    # _usable also closes when start() itself raises.
    class _FailingStartStream(_FailingWriteStream):
        def start(self) -> None:
            raise OSError("start failed")

    closed_calls.clear()
    monkeypatch.setitem(
        sys.modules,
        "sounddevice",
        SimpleNamespace(RawOutputStream=lambda **_kw: _FailingStartStream()),
    )
    assert audio_devices._usable(0, "output") is False
    assert closed_calls == ["stop", "close"]

    # play_tone opens a dedicated RawOutputStream and still closes on write failure.
    closed_calls.clear()
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)
    with patch.object(audio_devices, "resolve", return_value=0):
        res_tone = audio_devices.play_tone("Speaker", seconds=0.05)
    assert res_tone["ok"] is False
    assert closed_calls == ["stop", "close"]

    # measure_input prevents concurrent input probes while running and closes on exit.
    captured_busy: list[bool] = []
    closed_in: list[str] = []

    class _InputTestStream:
        def __init__(self, **_kw: Any) -> None:
            pass

        def __enter__(self) -> _InputTestStream:
            captured_busy.append(audio_devices._input_capture_active())
            return self

        def __exit__(self, *_a: Any) -> None:
            closed_in.append("exit")
            raise OSError("unplugged during test")

        def stop(self) -> None:
            closed_in.append("stop")

        def close(self) -> None:
            closed_in.append("close")

    monkeypatch.setitem(
        sys.modules,
        "sounddevice",
        SimpleNamespace(RawInputStream=lambda **kw: _InputTestStream(**kw)),
    )
    with patch.object(audio_devices, "resolve", return_value=0):
        res_mic = audio_devices.measure_input("Mic", seconds=0.05)
    assert res_mic["ok"] is False
    assert captured_busy == [True]
    assert audio_devices._input_capture_active() is False
    assert closed_in == ["exit", "stop", "close"]


def test_disable_portaudio_atexit_only_when_unreleased(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audio_devices, "_unreleased_stream_count", 0)
    called: list[int] = []

    def _fake_exit_handler() -> None:
        called.append(1)

    fake_sd = SimpleNamespace(_exit_handler=_fake_exit_handler)
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)
    atexit.register(_fake_exit_handler)
    try:
        with patch.object(atexit, "unregister", wraps=atexit.unregister) as unregister:
            assert audio_devices.disable_portaudio_atexit_if_unreleased() is False
            unregister.assert_not_called()
            audio_devices.mark_unreleased_stream()
            assert audio_devices.disable_portaudio_atexit_if_unreleased() is True
            unregister.assert_called_once_with(_fake_exit_handler)
    finally:
        atexit.unregister(_fake_exit_handler)
        monkeypatch.setattr(audio_devices, "_unreleased_stream_count", 0)
    assert called == []


def test_tts_player_uses_dedicated_stream_and_survives_missing_sounddevice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Missing sounddevice: stop() is safe and speak() logs error without crashing.
    monkeypatch.setattr(tts, "sd", None)
    with pytest.raises(RuntimeError, match="sounddevice"):
        tts._play_np(np.zeros(100, dtype=np.float32), 24000)

    class _DummyEngine:
        def speak(self, _text: str) -> None:
            tts._play_np(np.zeros(8000, dtype=np.float32), 24000)

    player = tts.TTSPlayer(_DummyEngine())
    player.stop()  # must not raise when sd is None
    player.speak("hello")  # catches RuntimeError cleanly

    # 2. Dedicated OutputStream stops cleanly when player.stop() is called mid-playback.
    stream_events: list[str] = []
    wrote_once = threading.Event()
    release_write = threading.Event()

    class _FakeTTSOutStream:
        def start(self) -> None:
            stream_events.append("start")

        def write(self, _chunk: np.ndarray) -> None:
            stream_events.append("write")
            wrote_once.set()
            release_write.wait(timeout=2.0)

        def stop(self) -> None:
            stream_events.append("stop")

        def close(self) -> None:
            stream_events.append("close")

    monkeypatch.setattr(tts, "sd", SimpleNamespace(OutputStream=lambda **_kw: _FakeTTSOutStream()))
    done_ev = threading.Event()
    t = threading.Thread(target=lambda: player.speak("long text", on_done=done_ev.set), daemon=True)
    t.start()
    assert wrote_once.wait(timeout=2.0) is True
    try:
        player.stop()
    finally:
        release_write.set()
    assert done_ev.wait(timeout=2.0) is True
    t.join(timeout=2.0)
    assert stream_events.count("write") == 1
    assert stream_events[0] == "start"
    assert stream_events[-2:] == ["stop", "close"]


@pytest.mark.skipif(
    os.environ.get("OPENAGENT_HARDWARE_AUDIO_TESTS") != "1",
    reason="Hardware PortAudio tests only run when OPENAGENT_HARDWARE_AUDIO_TESTS=1",
)
def test_real_windows_portaudio_repeated_open_close_cycles() -> None:
    import sounddevice as sd

    for _ in range(5):
        st_in = sd.InputStream(
            samplerate=16000, channels=1, dtype="int16", blocksize=1024, callback=lambda *_a: None
        )
        st_out = None
        try:
            st_out = sd.RawOutputStream(samplerate=24000, channels=1, dtype="int16", blocksize=1024)
            st_in.start()
            st_out.start()
            st_out.write(b"\x00" * 4800)
        finally:
            audio_devices.close_stream_safely(st_out)
            audio_devices.close_stream_safely(st_in)


def test_manual_input_test_defers_configured_mic_until_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_devices, "_manual_input_test_count", 1)
    monkeypatch.setattr(audio_devices, "_manual_input_test_finished", threading.Event())
    monkeypatch.setattr(audio_devices, "_input_active_probe_check", None)
    monkeypatch.setattr(audio_devices, "_verified_input_cache", ["USB Mic"])
    monkeypatch.setitem(
        sys.modules,
        "sounddevice",
        SimpleNamespace(
            query_devices=lambda: [
                {
                    "name": "USB Mic",
                    "max_input_channels": 1,
                    "max_output_channels": 0,
                    "hostapi": 0,
                }
            ],
            query_hostapis=lambda: [{"name": "ALSA"}],
        ),
    )

    assert audio_devices._usable(0, "input") is None
    assert audio_devices.resolve("USB Mic", "input") is audio_devices.INPUT_PROBE_DEFERRED
    # System-default input is still an input endpoint and must defer as well.
    assert audio_devices.resolve("", "input") is audio_devices.INPUT_PROBE_DEFERRED


def test_mic_supervisor_retries_configured_device_after_manual_test(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deferred = audio_devices.INPUT_PROBE_DEFERRED
    waiter_called = threading.Event()
    release_manual_test = threading.Event()
    opened_devices: list[Any] = []
    opened = threading.Event()

    class _InputStream:
        active = True
        stopped = False

        def __init__(self, **kwargs: Any) -> None:
            self.device = kwargs.get("device")
            opened_devices.append(self.device)

        def start(self) -> None:
            opened.set()

        def stop(self) -> None:
            self.stopped = True

        def close(self) -> None:
            pass

    def _wait_for_test(timeout: float) -> bool:
        waiter_called.set()
        return release_manual_test.wait(timeout)

    def _resolve_device(_name: str, _kind: str) -> Any:
        return 5 if release_manual_test.is_set() else deferred

    supervisor = MicrophoneSupervisor(
        sample_rate=16000,
        channels=1,
        blocksize=1024,
        sd_getter=lambda: SimpleNamespace(InputStream=_InputStream),
        input_device_getter=lambda: "USB Mic",
        device_resolver=_resolve_device,
        device_probe_deferred=lambda value: value is deferred,
        device_probe_waiter=_wait_for_test,
        on_frame=lambda *_args: None,
        poll_interval_s=0.02,
        callback_stall_timeout_s=10.0,
    )

    async def scenario() -> None:
        task = asyncio.create_task(supervisor.run())
        assert await asyncio.to_thread(waiter_called.wait, 2.0) is True
        assert opened_devices == []
        release_manual_test.set()
        assert await asyncio.to_thread(opened.wait, 2.0) is True
        assert opened_devices == [5]
        assert await supervisor.stop(timeout=2.0) is True
        await task

    asyncio.run(scenario())


def test_play_audio_closes_late_custom_and_default_opens_after_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(audio_devices, "_unreleased_stream_count", 0)

    async def _run_late_open(*, custom_fails: bool) -> tuple[list[Any], list[Any]]:
        open_entered = threading.Event()
        release_open = threading.Event()
        closed_devices: list[Any] = []
        opened_devices: list[Any] = []
        late_closed = threading.Event()

        class _LateStream:
            latency = 0.05

            def __init__(self, device: Any) -> None:
                self.device = device
                opened_devices.append(device)
                if (device is None) == custom_fails:
                    open_entered.set()
                    release_open.wait(timeout=3.0)

            def start(self) -> None:
                if self.device == 7 and custom_fails:
                    raise OSError("custom speaker failed")

            def stop(self) -> None:
                pass

            def close(self) -> None:
                closed_devices.append(self.device)
                if (self.device is None) == custom_fails:
                    late_closed.set()

        fake_sd = SimpleNamespace(RawOutputStream=lambda **kw: _LateStream(kw.get("device")))
        host = _make_play_host(runtime_log.get_logger("audio"))

        async def _expired_wait(_fut: asyncio.Future[Any], timeout: float = 3.0) -> bool:
            return False

        host._await_executor_future = _expired_wait

        task = asyncio.create_task(app_main.JarvisLive._play_audio(host))
        with (
            patch.object(app_main, "sd", fake_sd),
            patch.object(app_main, "get_output_device", return_value="USB Speaker"),
            patch.object(app_main.audio_devices, "resolve", return_value=7),
        ):
            # Wait for the custom open or the default fallback open to block.
            assert await asyncio.to_thread(open_entered.wait, 2.0) is True
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            release_open.set()
            assert await asyncio.to_thread(late_closed.wait, 2.0) is True

        return opened_devices, closed_devices

    # The custom path returns (stream, error); the fallback path returns stream.
    custom_opened, custom_closed = asyncio.run(_run_late_open(custom_fails=False))
    assert custom_opened == [7]
    assert custom_closed == [7]

    default_opened, default_closed = asyncio.run(_run_late_open(custom_fails=True))
    assert default_opened == [7, None]
    assert default_closed == [7, None]
    assert audio_devices.has_unreleased_streams() is False


def test_close_stream_safely_reports_sounddevice_errors_with_ignore_errors_false() -> None:
    calls: list[tuple[str, bool]] = []

    class _FakeSoundDeviceStream:
        def __exit__(self, *_args: Any) -> None:
            # Simulates sounddevice 0.5.6 __exit__ calling stop/close(ignore_errors=True).
            calls.append(("exit_ignored", True))

        def stop(self, ignore_errors: bool = True) -> None:
            calls.append(("stop", ignore_errors))
            if not ignore_errors:
                raise RuntimeError("Pa_StopStream failed")

        def close(self, ignore_errors: bool = True) -> None:
            calls.append(("close", ignore_errors))
            if not ignore_errors:
                raise RuntimeError("Pa_CloseStream failed")

    assert (
        audio_devices.close_stream_safely(_FakeSoundDeviceStream(), used_context_manager=True)
        is False
    )
    assert calls == [("stop", False), ("close", False)]
    from core import mic_supervisor

    calls.clear()
    assert mic_supervisor._close_stream_object(_FakeSoundDeviceStream(), True) is False
    assert calls == [("stop", False), ("close", False)]


def test_disable_portaudio_atexit_reads_counters_under_single_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from core import mic_supervisor

    calls: list[tuple[str, bool]] = []

    class _RawStream:
        def stop(self, ignore_errors: bool = True) -> None:
            calls.append(("stop", ignore_errors))

        def close(self, ignore_errors: bool = True) -> None:
            calls.append(("close", ignore_errors))
            if not ignore_errors:
                raise RuntimeError("close error")

    assert mic_supervisor._close_stream_object(_RawStream(), used_context_manager=False) is False
    assert calls == [("stop", False), ("close", False)]

    monkeypatch.setattr(audio_devices, "_unreleased_stream_count", 0)
    monkeypatch.setattr(audio_devices, "_active_probe_streams", 1)
    exit_hook = lambda: None  # noqa: E731
    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(_exit_handler=exit_hook))
    unregistered: list[Any] = []
    monkeypatch.setattr(atexit, "unregister", lambda fn: unregistered.append(fn))
    assert audio_devices.disable_portaudio_atexit_if_unreleased() is True
    assert unregistered == [exit_hook]
    monkeypatch.setattr(audio_devices, "_active_probe_streams", 0)
