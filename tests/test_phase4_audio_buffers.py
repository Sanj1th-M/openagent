from __future__ import annotations

import threading
from typing import Any

import numpy as np
import pytest

from core import tts


def _make_kokoro_with_pipeline(pipeline_fn: Any) -> tts.KokoroTTSEngine:
    engine = tts.KokoroTTSEngine.__new__(tts.KokoroTTSEngine)
    engine.voice = "af_heart"
    engine.speed = 1.0
    engine._lock = threading.Lock()
    setattr(engine, "_pipeline", pipeline_fn)
    return engine


def test_kokoro_speak_normal_completion_and_repeated_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    played: list[tuple[np.ndarray, int]] = []
    threads_started: list[threading.Thread] = []
    real_thread = threading.Thread

    def _tracking_thread(*args: Any, **kwargs: Any) -> threading.Thread:
        t = real_thread(*args, **kwargs)
        threads_started.append(t)
        return t

    monkeypatch.setattr(tts.threading, "Thread", _tracking_thread)
    monkeypatch.setattr(
        tts,
        "_play_np",
        lambda arr, sr, stop_event=None: played.append((arr.copy(), sr)),
    )

    def _pipeline(text: str, voice: str = "", speed: float = 1.0):
        for val in (0.1, 0.2, 0.3):
            yield ("g", "p", np.full(480, val, dtype=np.float32))

    engine = _make_kokoro_with_pipeline(_pipeline)
    engine.speak("first sentence")
    engine.speak("second sentence")

    assert len(played) == 6
    assert all(sr == 24000 for _, sr in played)
    assert len(threads_started) == 2
    assert all(not t.is_alive() for t in threads_started)


def test_kokoro_speak_playback_exception_unblocks_full_queue_producer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_chunk_playing = threading.Event()
    producer_filled_queue = threading.Event()
    producer_exited = threading.Event()
    threads_started: list[threading.Thread] = []
    real_thread = threading.Thread

    def _tracking_thread(*args: Any, **kwargs: Any) -> threading.Thread:
        t = real_thread(*args, **kwargs)
        threads_started.append(t)
        return t

    monkeypatch.setattr(tts.threading, "Thread", _tracking_thread)

    def _failing_play(arr: np.ndarray, sr: int, stop_event: Any = None) -> None:
        first_chunk_playing.set()
        assert producer_filled_queue.wait(timeout=2.0), "producer did not fill queue"
        raise RuntimeError("simulated audio device failure")

    monkeypatch.setattr(tts, "_play_np", _failing_play)

    def _pipeline(text: str, voice: str = "", speed: float = 1.0):
        try:
            # 1st item consumed by player, next 4 fill maxsize=4 queue, 6th blocks on put().
            for i in range(10):
                if i == 5:
                    producer_filled_queue.set()
                yield ("g", "p", np.full(480, 0.25, dtype=np.float32))
        finally:
            producer_exited.set()

    engine = _make_kokoro_with_pipeline(_pipeline)

    with pytest.raises(RuntimeError, match="simulated audio device failure"):
        engine.speak("hello world")

    assert first_chunk_playing.is_set()
    assert producer_exited.wait(timeout=2.0) is True
    assert len(threads_started) == 1
    assert not threads_started[0].is_alive()

    # Subsequent call still works cleanly after playback failure.
    recovered: list[int] = []
    monkeypatch.setattr(
        tts,
        "_play_np",
        lambda arr, sr, stop_event=None: recovered.append(arr.size),
    )

    def _ok_pipeline(text: str, voice: str = "", speed: float = 1.0):
        yield ("g", "p", np.full(480, 0.25, dtype=np.float32))

    setattr(engine, "_pipeline", _ok_pipeline)
    engine.speak("recovered")
    assert recovered == [480]


def test_kokoro_speak_synthesis_exception_propagates_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tts, "_play_np", lambda arr, sr, stop_event=None: None)

    def _broken_pipeline(text: str, voice: str = "", speed: float = 1.0):
        yield ("g", "p", np.full(480, 0.25, dtype=np.float32))
        raise ValueError("synthesis crashed")

    engine = _make_kokoro_with_pipeline(_broken_pipeline)

    with pytest.raises(ValueError, match="synthesis crashed"):
        engine.speak("boom")


def test_audio_in_queue_capacity_and_drop_oldest_overflow() -> None:
    import asyncio
    from types import SimpleNamespace

    import main as app_main

    assert app_main.AUDIO_IN_QUEUE_MAXSIZE == 600

    logged: list[tuple[str, int, int]] = []

    class _RateLog:
        def record(self, key: str, level: int, msg_fn: Any, **meta: Any) -> None:
            logged.append((key, level, int(meta.get("total", 0))))

    host: Any = SimpleNamespace(
        audio_in_queue=asyncio.Queue(maxsize=app_main.AUDIO_IN_QUEUE_MAXSIZE),
        _audio_in_queue_drops=0,
        _audio_rate_log=_RateLog(),
    )

    # Fill to capacity (600 x 2400-byte slices = 30 s) without drops.
    for i in range(app_main.AUDIO_IN_QUEUE_MAXSIZE):
        app_main.JarvisLive._enqueue_audio_in(host, f"c-{i:04d}".encode())

    assert host.audio_in_queue.qsize() == app_main.AUDIO_IN_QUEUE_MAXSIZE
    assert host._audio_in_queue_drops == 0

    # Overflow by 3 slices: oldest 3 (c-0000..c-0002) evicted, newest retained in FIFO order.
    for i in range(app_main.AUDIO_IN_QUEUE_MAXSIZE, app_main.AUDIO_IN_QUEUE_MAXSIZE + 3):
        app_main.JarvisLive._enqueue_audio_in(host, f"c-{i:04d}".encode())

    assert host.audio_in_queue.qsize() == app_main.AUDIO_IN_QUEUE_MAXSIZE
    assert host._audio_in_queue_drops == 3
    assert len(logged) == 3 and logged[-1][0] == "audio_in_queue_full"
    assert host.audio_in_queue.get_nowait() == b"c-0003"


def test_audio_in_queue_concurrent_producer_consumer_and_shutdown_drain() -> None:
    import asyncio
    from types import SimpleNamespace

    import main as app_main

    async def _run() -> None:
        host: Any = SimpleNamespace(
            audio_in_queue=asyncio.Queue(maxsize=4),
            _audio_in_queue_drops=0,
            _audio_rate_log=None,
        )
        received: list[bytes] = []
        consumer_done = asyncio.Event()

        async def _producer() -> None:
            i = 0
            while i < 20 or not consumer_done.is_set():
                app_main.JarvisLive._enqueue_audio_in(host, f"p-{i}".encode())
                i += 1
                await asyncio.sleep(0)

        async def _consumer() -> None:
            try:
                for _ in range(10):
                    item = await asyncio.wait_for(host.audio_in_queue.get(), timeout=1.0)
                    received.append(item)
                    await asyncio.sleep(0)
            finally:
                consumer_done.set()

        await asyncio.gather(_producer(), _consumer())
        assert host.audio_in_queue.qsize() <= 4
        assert len(received) == 10

        # Shutdown drain clears pending items and leaves subsequent enqueues safe.
        app_main.JarvisLive._drain_audio_in_queue(host)
        assert host.audio_in_queue is None
        app_main.JarvisLive._enqueue_audio_in(host, b"after-shutdown")

    asyncio.run(_run())


def test_interrupt_cross_thread_and_same_thread_dispatch_and_shutdown_safety() -> None:
    import asyncio
    from types import SimpleNamespace

    import main as app_main

    loop_ready = threading.Event()
    loop_holder: list[asyncio.AbstractEventLoop] = []
    stop_loop_evt: list[asyncio.Event] = []

    def _run_loop() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop_holder.append(loop)
        ev = asyncio.Event()
        stop_loop_evt.append(ev)
        loop_ready.set()
        loop.run_until_complete(ev.wait())
        loop.close()

    loop_thread = threading.Thread(target=_run_loop, daemon=True)
    loop_thread.start()
    assert loop_ready.wait(timeout=2.0) is True
    loop = loop_holder[0]
    loop_tid = loop_thread.ident

    reset_threads: list[int | None] = []
    engine_interrupt_threads: list[int | None] = []
    logs: list[str] = []
    speaking_calls: list[bool] = []

    class _TrackedQueue(asyncio.Queue[bytes]):
        def __init__(self) -> None:
            super().__init__(maxsize=10)
            self.get_threads: list[int | None] = []

        def get_nowait(self) -> bytes:
            self.get_threads.append(threading.get_ident())
            return super().get_nowait()

    class _TrackedEvent(asyncio.Event):
        def __init__(self) -> None:
            super().__init__()
            self.clear_threads: list[int | None] = []

        def clear(self) -> None:
            self.clear_threads.append(threading.get_ident())
            super().clear()

    class _Visemes:
        def reset(self) -> None:
            reset_threads.append(threading.get_ident())

    class _Engine:
        def interrupt(self) -> None:
            engine_interrupt_threads.append(threading.get_ident())

    host: Any = SimpleNamespace(
        _loop=loop,
        _interrupted=False,
        audio_in_queue=None,
        _visemes=_Visemes(),
        _play_cursor=42.0,
        _turn_done_event=None,
        _engine=_Engine(),
        _ptt_lock=threading.Lock(),
        ui=SimpleNamespace(write_log=lambda msg: logs.append(msg)),
        set_speaking=lambda val: speaking_calls.append(val),
    )
    host._lock_ctx = lambda name: getattr(host, name)
    host._advance_ptt_generation_locked = lambda: None

    async def _init_on_loop() -> tuple[_TrackedQueue, _TrackedEvent]:
        q = _TrackedQueue()
        q.put_nowait(b"chunk-1")
        q.put_nowait(b"chunk-2")
        ev = _TrackedEvent()
        ev.set()
        return q, ev

    q, ev = asyncio.run_coroutine_threadsafe(_init_on_loop(), loop).result(timeout=2.0)
    host.audio_in_queue = q
    host._turn_done_event = ev

    # 1) Cross-thread call (from pytest main thread != loop_tid) dispatches onto loop_tid.
    app_main.JarvisLive.interrupt(host)
    assert host._interrupted is True
    assert speaking_calls[-1] is False

    # Sync barrier on loop guarantees scheduled call_soon_threadsafe callback has run.
    asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop).result(timeout=2.0)

    assert q.empty()
    assert host.audio_in_queue is q  # kept attached for future turns
    assert q.get_threads and all(tid == loop_tid for tid in q.get_threads)
    assert ev.is_set() is False
    assert ev.clear_threads == [loop_tid]
    assert reset_threads == [loop_tid]
    assert engine_interrupt_threads == [loop_tid]
    assert host._play_cursor == 0.0

    # 2) Repeated interrupt when queue is already empty works cleanly.
    app_main.JarvisLive.interrupt(host)
    asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop).result(timeout=2.0)
    assert q.empty()
    assert engine_interrupt_threads == [loop_tid, loop_tid]

    # 3) Same-thread call directly on loop executes synchronously on loop_tid.
    async def _same_thread_interrupt() -> None:
        q.put_nowait(b"chunk-3")
        ev.set()
        host._play_cursor = 9.5
        app_main.JarvisLive.interrupt(host)
        assert q.empty()
        assert ev.is_set() is False
        assert host._play_cursor == 0.0

    asyncio.run_coroutine_threadsafe(_same_thread_interrupt(), loop).result(timeout=2.0)
    assert all(tid == loop_tid for tid in q.get_threads)
    assert all(tid == loop_tid for tid in ev.clear_threads)
    assert all(tid == loop_tid for tid in reset_threads)
    assert engine_interrupt_threads == [loop_tid, loop_tid, loop_tid]

    # 4) Interrupt during teardown (audio_in_queue drained to None) and after loop close.
    async def _teardown_on_loop() -> None:
        app_main.JarvisLive._drain_audio_in_queue(host)

    asyncio.run_coroutine_threadsafe(_teardown_on_loop(), loop).result(timeout=2.0)
    app_main.JarvisLive.interrupt(host)
    asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop).result(timeout=2.0)
    assert len(engine_interrupt_threads) == 4
    assert all(tid == loop_tid for tid in engine_interrupt_threads)

    loop.call_soon_threadsafe(stop_loop_evt[0].set)
    loop_thread.join(timeout=2.0)
    assert loop.is_closed()

    # Post-shutdown interrupt on closed loop must not raise or run engine.interrupt off-loop.
    app_main.JarvisLive.interrupt(host)
    assert len(engine_interrupt_threads) == 4


def test_interrupt_stopped_not_closed_loop_executes_on_resume() -> None:
    import asyncio
    from types import SimpleNamespace

    import main as app_main

    phase_one_done = threading.Event()
    resume_evt = threading.Event()
    loop_holder: list[asyncio.AbstractEventLoop] = []
    engine_threads: list[int | None] = []
    reset_threads: list[int | None] = []

    class _Visemes:
        def reset(self) -> None:
            reset_threads.append(threading.get_ident())

    class _Engine:
        def interrupt(self) -> None:
            engine_threads.append(threading.get_ident())

    def _loop_worker() -> None:
        loop = asyncio.new_event_loop()
        loop_holder.append(loop)
        loop.run_until_complete(asyncio.sleep(0))
        # Loop is now stopped but NOT closed.
        phase_one_done.set()
        assert resume_evt.wait(timeout=2.0) is True
        loop.run_until_complete(asyncio.sleep(0))
        loop.close()

    t = threading.Thread(target=_loop_worker, daemon=True)
    t.start()
    assert phase_one_done.wait(timeout=2.0) is True
    worker_tid = t.ident
    loop = loop_holder[0]
    assert not loop.is_running()
    assert not loop.is_closed()

    q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=4)
    q.put_nowait(b"pending")
    ev = asyncio.Event()
    ev.set()
    host: Any = SimpleNamespace(
        _loop=loop,
        _interrupted=False,
        audio_in_queue=q,
        _visemes=_Visemes(),
        _play_cursor=5.0,
        _turn_done_event=ev,
        _engine=_Engine(),
        _ptt_lock=threading.Lock(),
        ui=SimpleNamespace(write_log=lambda _msg: None),
        set_speaking=lambda _val: None,
    )
    host._lock_ctx = lambda name: getattr(host, name)
    host._advance_ptt_generation_locked = lambda: None

    # Scheduling on stopped-but-not-closed loop succeeds without running callback yet.
    app_main.JarvisLive.interrupt(host)
    assert host._interrupted is True
    assert engine_threads == []
    assert reset_threads == []
    assert q.qsize() == 1

    # Resuming the loop executes the queued callback on worker_tid.
    resume_evt.set()
    t.join(timeout=2.0)
    assert loop.is_closed()
    assert engine_threads == [worker_tid]
    assert reset_threads == [worker_tid]
    assert q.empty()
    assert ev.is_set() is False
    assert host._play_cursor == 0.0


# ── Goal 3: PTT Microphone Buffer Limit ──────────────────────────────────────


def test_pipeline_ptt_mic_buffer_limit_calculation_and_normal_recording() -> None:
    import asyncio
    import struct

    from providers import audio as prov_audio
    from providers.engine_pipeline import MAX_MIC_BYTES, MAX_MIC_SECONDS, PipelineEngine

    assert MAX_MIC_SECONDS == 120.0
    expected_bytes = (
        int(prov_audio.MIC_RATE * MAX_MIC_SECONDS) * prov_audio.SAMPLE_WIDTH * prov_audio.CHANNELS
    )
    assert MAX_MIC_BYTES == expected_bytes == 3_840_000

    transcribed: list[bytes] = []

    class _FakeLLM:
        caps = {"tools": False, "tool_format": None}

        async def chat(self, _messages: Any, _tools: Any = None, **_kw: Any):
            yield {"text": "ok"}

    class _FakeSTT:
        async def transcribe(self, pcm: bytes, _sr: int = 16000) -> str:
            transcribed.append(pcm)
            return "hello jarvis"

    async def _run() -> None:
        eng = PipelineEngine(_FakeLLM(), stt=_FakeSTT(), log=lambda _m: None)
        assert eng.auto_turn is False

        # Send 1,875 x 2048-byte (64 ms) frames = exact 120 s capacity with zero drops.
        chunk_count = MAX_MIC_BYTES // 2048
        assert chunk_count == 1875
        for idx in range(chunk_count):
            sample = struct.pack("<h", (idx % 30000) + 1) * 1024
            await eng.send_realtime_input(audio={"data": sample, "mime_type": "audio/pcm"})

        assert eng._mic_bytes == MAX_MIC_BYTES
        assert len(eng._mic) == chunk_count
        assert eng._mic_overflow_drops == 0

        text = await eng.flush_microphone(16000)
        assert text == "hello jarvis"
        assert len(transcribed) == 1
        assert len(transcribed[0]) == MAX_MIC_BYTES
        assert eng._mic == []
        assert eng._mic_bytes == 0
        await eng.close()

    asyncio.run(_run())


def test_pipeline_ptt_mic_overflow_drop_oldest_and_oversized_chunk() -> None:
    import asyncio

    from providers.engine_pipeline import PipelineEngine

    logs: list[str] = []
    transcribed: list[bytes] = []

    class _FakeLLM:
        caps = {"tools": False, "tool_format": None}

        async def chat(self, _messages: Any, _tools: Any = None, **_kw: Any):
            yield {"text": "ok"}

    class _FakeSTT:
        async def transcribe(self, pcm: bytes, _sr: int = 16000) -> str:
            transcribed.append(pcm)
            return "recent speech"

    async def _run() -> None:
        with pytest.raises(ValueError, match="max_mic_bytes"):
            PipelineEngine(_FakeLLM(), stt=_FakeSTT(), max_mic_bytes=1)

        eng = PipelineEngine(
            _FakeLLM(),
            stt=_FakeSTT(),
            log=logs.append,
            max_mic_bytes=10,
        )
        assert eng.auto_turn is False

        # Send 4-byte tagged frames: c0, c1, c2 -> c0 (4B) evicted, c1+c2 (8B <= 10B) kept.
        c0 = b"AAAA"
        c1 = b"BBBB"
        c2 = b"CCCC"
        c3 = b"DDDD"
        await eng.send_realtime_input(audio=c0)
        await eng.send_realtime_input(audio=c1)
        assert eng._mic_bytes == 8
        await eng.send_realtime_input(audio=c2)
        assert eng._mic_bytes == 8
        assert eng._mic == [c1, c2]
        assert eng._mic_overflow_drops == 1
        assert eng._mic_overflow_bytes == 4

        # Rate-limited logging: second overflow within interval should not spam log.
        await eng.send_realtime_input(audio=c3)
        assert eng._mic_bytes == 8
        assert eng._mic == [c2, c3]
        assert eng._mic_overflow_drops == 2
        assert len(logs) == 1
        assert "AAAA" not in logs[0] and "BBBB" not in logs[0]

        # Single chunk larger than max_mic_bytes retains trailing sample-aligned bytes.
        oversized = b"0123456789ABCDEF"
        await eng.send_realtime_input(audio=oversized)
        assert eng._mic_bytes == 10
        assert eng._mic == [b"6789ABCDEF"]

        text = await eng.flush_microphone(16000)
        assert text == "recent speech"
        assert transcribed == [b"6789ABCDEF"]
        assert eng._mic == []
        assert eng._mic_bytes == 0
        await eng.close()

    asyncio.run(_run())


def test_pipeline_ptt_mic_cleanup_on_interrupt_cancel_error_and_repeated_turns() -> None:
    import asyncio

    from providers.engine_pipeline import PipelineEngine

    class _FakeLLM:
        caps = {"tools": False, "tool_format": None}

        async def chat(self, _messages: Any, _tools: Any = None, **_kw: Any):
            await asyncio.sleep(5.0)
            yield {"text": "never"}

    stt_mode = {"mode": "ok"}
    stt_entered = asyncio.Event()
    stt_release = asyncio.Event()
    transcribed: list[bytes] = []

    class _FakeSTT:
        async def transcribe(self, pcm: bytes, _sr: int = 16000) -> str:
            transcribed.append(pcm)
            if stt_mode["mode"] == "error":
                raise RuntimeError("stt down")
            if stt_mode["mode"] == "block":
                stt_entered.set()
                await stt_release.wait()
            return "turn text"

    async def _run() -> None:
        eng = PipelineEngine(_FakeLLM(), stt=_FakeSTT(), log=lambda _m: None)
        assert eng.auto_turn is False

        # 1) Interruption clears buffered mic audio and cancels active generation.
        await eng.send_client_content(turns={"role": "user", "parts": [{"text": "hi"}]})
        await asyncio.sleep(0)
        assert eng._gen is not None and not eng._gen.done()
        await eng.send_realtime_input(audio=b"stale-before-interrupt")
        assert eng._mic_bytes == len(b"stale-before-interrupt")

        eng.interrupt()
        await asyncio.sleep(0)
        assert eng._mic == []
        assert eng._mic_bytes == 0
        assert eng._gen.done()

        # 2) STT failure still leaves buffer empty so next turn is clean.
        stt_mode["mode"] = "error"
        await eng.send_realtime_input(audio=b"bad-turn-pcm")
        assert await eng.flush_microphone(16000) == ""
        assert eng._mic == []
        assert eng._mic_bytes == 0

        # 3) Cancellation during flush_microphone leaves buffer empty.
        stt_mode["mode"] = "block"
        await eng.send_realtime_input(audio=b"cancelled-turn-pcm")
        flush_task = asyncio.create_task(eng.flush_microphone(16000))
        await asyncio.wait_for(stt_entered.wait(), timeout=2.0)
        assert eng._mic == []
        assert eng._mic_bytes == 0
        flush_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await flush_task
        assert eng._mic == []
        assert eng._mic_bytes == 0

        # 4) Repeated PTT sessions have zero stale-audio leakage.
        stt_mode["mode"] = "ok"
        transcribed.clear()
        for label in (b"turn-one", b"turn-two"):
            await eng.send_realtime_input(audio=label)
            assert await eng.flush_microphone(16000) == "turn text"
            assert eng._mic == []
            assert eng._mic_bytes == 0
        assert transcribed == [b"turn-one", b"turn-two"]

        # 5) close() clears buffered audio and rejects subsequent inputs.
        await eng.send_realtime_input(audio=b"unflushed-before-close")
        assert eng._mic_bytes > 0
        await eng.close()
        assert eng._mic == []
        assert eng._mic_bytes == 0
        await eng.send_realtime_input(audio=b"after-close")
        assert eng._mic == []
        assert eng._mic_bytes == 0
        assert await eng.flush_microphone(16000) == ""

    asyncio.run(_run())


def test_pipeline_auto_turn_vad_behavior_preserved() -> None:
    import asyncio
    import struct

    from providers.engine_pipeline import PipelineEngine

    transcribed: list[bytes] = []

    class _FakeLLM:
        caps = {"tools": False, "tool_format": None}

        async def chat(self, _messages: Any, _tools: Any = None, **_kw: Any):
            yield {"text": "done"}

    class _FakeSTT:
        async def transcribe(self, pcm: bytes, _sr: int = 16000) -> str:
            transcribed.append(pcm)
            return "auto turn"

    async def _run() -> None:
        eng = PipelineEngine(_FakeLLM(), stt=_FakeSTT(), log=lambda _m: None)
        eng.set_auto_turn(True)

        # 50 ms chunks at 16 kHz = 800 samples = 1600 bytes per frame.
        quiet = b"\x00\x00" * 800
        loud = struct.pack("<h", 6000) * 800

        # Pre-speech silence stays trimmed to <= 0.3 s (~9,600 bytes).
        for _ in range(20):
            await eng.send_realtime_input(audio=quiet)
        assert eng._vad_started is False
        assert eng._mic_bytes <= 11200

        # 300 ms loud speech starts VAD, then 700 ms (14 x 50 ms) silence triggers auto-flush.
        for _ in range(6):
            await eng.send_realtime_input(audio=loud)
        assert eng._vad_started is True
        for _ in range(14):
            await eng.send_realtime_input(audio=quiet)

        assert len(transcribed) == 1
        assert eng._mic == []
        assert eng._mic_bytes == 0
        assert eng._vad_started is False
        await eng.close()

    asyncio.run(_run())


# ── Goal 4: Audio Relay Overflow Policy ──────────────────────────────────────


def test_out_queue_capacity_drop_oldest_fifo_and_rate_limited_logs() -> None:
    import asyncio
    import tempfile
    from pathlib import Path
    from types import SimpleNamespace

    import main as app_main
    from core import runtime_log

    assert app_main.OUT_QUEUE_MAXSIZE == 200
    assert app_main.RELAY_AUDIO_FRAME_MAX_BYTES == 8_192
    assert app_main.OUT_QUEUE_MAX_BYTES == 960_000

    with tempfile.TemporaryDirectory() as tmp:
        log_dir = Path(tmp) / "logs"
        runtime_log.init_logging(log_dir=log_dir, force=True)
        try:
            audio_log = runtime_log.get_logger("audio")
            rate_log = runtime_log.RateLimitedLogger(audio_log, interval_s=60.0)
            host: Any = SimpleNamespace(
                out_queue=asyncio.Queue(maxsize=app_main.OUT_QUEUE_MAXSIZE),
                _out_queue_drops=0,
                _out_queue_dropped_bytes=0,
                _out_queue_rejected=0,
                _out_queue_bytes=0,
                _audio_rate_log=rate_log,
            )
            host._audio_payload_bytes = app_main.JarvisLive._audio_payload_bytes

            # Fill to capacity (200) with zero drops.
            for i in range(app_main.OUT_QUEUE_MAXSIZE):
                frame = i.to_bytes(2, "little")
                app_main.JarvisLive._enqueue_realtime_audio(
                    host, {"data": frame, "mime_type": "audio/pcm"}
                )
            assert host.out_queue.qsize() == app_main.OUT_QUEUE_MAXSIZE
            assert host._out_queue_drops == 0

            # Repeated overflow (5 frames): oldest 5 evicted, newest 200 preserved in FIFO order.
            for i in range(app_main.OUT_QUEUE_MAXSIZE, app_main.OUT_QUEUE_MAXSIZE + 5):
                frame = i.to_bytes(2, "little")
                app_main.JarvisLive._enqueue_realtime_audio(
                    host, {"data": frame, "mime_type": "audio/pcm"}
                )
            assert host.out_queue.qsize() == app_main.OUT_QUEUE_MAXSIZE
            assert host._out_queue_drops == 5

            drained = [
                host.out_queue.get_nowait()["data"] for _ in range(app_main.OUT_QUEUE_MAXSIZE)
            ]
            assert drained[0] == (5).to_bytes(2, "little")
            assert drained[-1] == (204).to_bytes(2, "little")
            assert drained == [i.to_bytes(2, "little") for i in range(5, 205)]

            # The 30-second byte budget wins before the item budget and still
            # retains frames in FIFO order.
            host.out_queue = asyncio.Queue(maxsize=app_main.OUT_QUEUE_MAXSIZE)
            host._out_queue_bytes = 0
            for i in range(118):
                frame = i.to_bytes(2, "little") + b"\x00" * 8190
                assert app_main.JarvisLive._enqueue_realtime_audio(
                    host, {"data": frame, "mime_type": "audio/pcm"}
                )
            assert host._out_queue_bytes <= app_main.OUT_QUEUE_MAX_BYTES
            assert host.out_queue.qsize() == 117
            assert host.out_queue.get_nowait()["data"][:2] == (1).to_bytes(2, "little")

            assert (
                app_main.JarvisLive._enqueue_realtime_audio(
                    host, {"data": b"\x00", "mime_type": "audio/pcm"}
                )
                is False
            )
            assert (
                app_main.JarvisLive._enqueue_realtime_audio(
                    host,
                    {"data": b"\x00\x00" * (app_main.RELAY_AUDIO_FRAME_MAX_BYTES // 2 + 1)},
                )
                is False
            )
            assert host._out_queue_rejected == 2
        finally:
            runtime_log.shutdown_logging()

        log_text = "\n".join(
            p.read_text(encoding="utf-8", errors="replace") for p in log_dir.glob("*.log*")
        )
        assert "Audio out_queue full: dropped_total=1" in log_text
        assert "raw pcm" not in log_text.lower()


def test_phone_audio_queue_capacity_drop_oldest_fifo_and_ws_cleanup() -> None:
    import tempfile
    import time
    from pathlib import Path

    from fastapi.testclient import TestClient

    from core import runtime_log
    from dashboard.server import (
        PHONE_AUDIO_FRAME_MAX_BYTES,
        PHONE_AUDIO_QUEUE_MAX_BYTES,
        PHONE_AUDIO_QUEUE_MAXSIZE,
        DashboardServer,
    )

    assert PHONE_AUDIO_QUEUE_MAXSIZE == 200
    assert PHONE_AUDIO_FRAME_MAX_BYTES == 8_192
    assert PHONE_AUDIO_QUEUE_MAX_BYTES == 960_000

    with tempfile.TemporaryDirectory() as tmp:
        log_dir = Path(tmp) / "dash_logs"
        runtime_log.init_logging(log_dir=log_dir, force=True)
        try:
            server = DashboardServer()
            assert server._phone_audio_queue.maxsize == PHONE_AUDIO_QUEUE_MAXSIZE
            assert server.enqueue_phone_audio(b"") is False

            # Fill to 200 without drops, then overflow by 4 -> oldest 4 evicted, FIFO retained.
            for i in range(PHONE_AUDIO_QUEUE_MAXSIZE):
                assert server.enqueue_phone_audio(i.to_bytes(2, "little")) is True
            assert server._phone_audio_drops == 0

            for i in range(PHONE_AUDIO_QUEUE_MAXSIZE, PHONE_AUDIO_QUEUE_MAXSIZE + 4):
                assert server.enqueue_phone_audio(i.to_bytes(2, "little")) is True
            assert server._phone_audio_drops == 4
            assert server._phone_audio_queue.qsize() == PHONE_AUDIO_QUEUE_MAXSIZE

            async def _take_all() -> list[bytes]:
                return [
                    (await server.get_phone_audio())["data"]
                    for _ in range(PHONE_AUDIO_QUEUE_MAXSIZE)
                ]

            import asyncio

            items = asyncio.run(_take_all())
            assert items[0] == (4).to_bytes(2, "little")
            assert items[-1] == (203).to_bytes(2, "little")
            assert items == [i.to_bytes(2, "little") for i in range(4, 204)]

            for i in range(118):
                frame = i.to_bytes(2, "little") + b"\x00" * 8190
                assert server.enqueue_phone_audio(frame) is True
            assert server._phone_audio_bytes <= PHONE_AUDIO_QUEUE_MAX_BYTES
            assert server._phone_audio_queue.qsize() == 117
            first = asyncio.run(server.get_phone_audio())
            assert first["data"][:2] == (1).to_bytes(2, "little")
            assert server._phone_audio_bytes == 116 * PHONE_AUDIO_FRAME_MAX_BYTES

            assert server.enqueue_phone_audio(b"\x00") is False
            assert (
                server.enqueue_phone_audio(b"\x00\x00" * (PHONE_AUDIO_FRAME_MAX_BYTES // 2 + 1))
                is False
            )
            assert server._phone_audio_rejected == 3

            # WebSocket disconnect drains buffered phone audio.
            server._tokens["tok-ws"] = time.time()
            with TestClient(server.app) as client:
                with client.websocket_connect("/ws/phone-audio?token=tok-ws") as ws:
                    ws.send_bytes(b"\x01\x00")
                    ws.send_bytes(b"\x02\x00")
                    ws.send_bytes(b"\x00" * (PHONE_AUDIO_FRAME_MAX_BYTES + 2))
            assert server._phone_audio_queue.empty() is True
            assert server.drain_phone_audio() == 0
            assert server._phone_audio_rejected == 4
        finally:
            runtime_log.shutdown_logging()

        log_text = "\n".join(
            p.read_text(encoding="utf-8", errors="replace") for p in log_dir.glob("*.log*")
        )
        assert "Phone audio queue full: dropped_oldest_total=1" in log_text
        assert "phone_raw" not in log_text.lower()


def test_relay_phone_audio_and_sleep_disconnect_drain_behavior() -> None:
    import asyncio
    import threading
    from types import SimpleNamespace

    import main as app_main
    from dashboard.server import DashboardServer

    async def _run() -> None:
        dash = DashboardServer()
        host: Any = SimpleNamespace(
            _dashboard=dash,
            _phone_active=False,
            _speaking_lock=threading.Lock(),
            _is_speaking=False,
            ui=SimpleNamespace(muted=False),
            out_queue=asyncio.Queue(maxsize=app_main.OUT_QUEUE_MAXSIZE),
            _out_queue_drops=0,
            _out_queue_dropped_bytes=0,
            _out_queue_rejected=0,
            _out_queue_bytes=0,
            _audio_rate_log=None,
            audio_in_queue=asyncio.Queue(maxsize=3),
            _engine=SimpleNamespace(reset_input_buffer=lambda: None),
            _loop=asyncio.get_running_loop(),
            _wake_lock=threading.Lock(),
            _wake_enabled=True,
            _awake=False,
            _wake_seq=1,
            _visemes=SimpleNamespace(reset=lambda: None),
            _play_cursor=0.0,
        )
        host._lock_ctx = lambda name: getattr(host, name)
        host._audio_payload_bytes = app_main.JarvisLive._audio_payload_bytes
        host._is_wake_seq_current = lambda seq, awake: (
            host._wake_seq == seq and host._awake is awake
        )
        host._enqueue_realtime_audio = lambda p: app_main.JarvisLive._enqueue_realtime_audio(
            host, p
        )
        host._drain_out_queue = lambda **kw: app_main.JarvisLive._drain_out_queue(host, **kw)
        host._drain_dashboard_phone_audio = lambda: (
            app_main.JarvisLive._drain_dashboard_phone_audio(host)
        )

        # Fill out_queue with stale mic frames, then relay newer phone frames -> drop-oldest works.
        for i in range(app_main.OUT_QUEUE_MAXSIZE):
            app_main.JarvisLive._enqueue_realtime_audio(
                host, {"data": i.to_bytes(2, "little"), "mime_type": "audio/pcm"}
            )
        dash.enqueue_phone_audio((200).to_bytes(2, "little"))
        dash.enqueue_phone_audio((201).to_bytes(2, "little"))

        relay_task = asyncio.create_task(app_main.JarvisLive._relay_phone_audio(host))
        await asyncio.sleep(0.05)
        assert host._phone_active is True
        assert host._out_queue_drops == 2
        relayed = [host.out_queue.get_nowait()["data"] for _ in range(host.out_queue.qsize())]
        assert relayed == [i.to_bytes(2, "little") for i in range(2, 202)]

        # When out_queue is detached (None), relay does not crash on incoming phone frames.
        app_main.JarvisLive._drain_out_queue(host, detach=True)
        assert host.out_queue is None
        dash.enqueue_phone_audio(b"\x03\x00")
        await asyncio.sleep(0.05)
        assert relay_task.done() is False

        relay_task.cancel()
        await asyncio.gather(relay_task, return_exceptions=True)

        # Sleep cleanup drains out_queue (without detaching) and phone queue.
        host.out_queue = asyncio.Queue(maxsize=3)
        host._out_queue_bytes = 2
        host.out_queue.put_nowait({"data": b"\x04\x00", "mime_type": "audio/pcm"})
        dash.enqueue_phone_audio(b"\x05\x00")
        host.audio_in_queue.put_nowait(b"pre-sleep-tts")
        app_main.JarvisLive._on_sleep_loop_cleanup(host, 1)
        assert host.out_queue is not None
        assert host.out_queue.empty() is True
        assert dash._phone_audio_queue.empty() is True
        assert host.audio_in_queue.empty() is True

    asyncio.run(_run())


# ── Goal 5: EnginePipeline Mixed Event Queue ─────────────────────────────────


def test_mixed_event_queue_bounds_audio_preserves_control_events_and_fifo_order() -> None:
    import asyncio

    from providers import audio as prov_audio
    from providers.base import FunctionCall, Msg, ServerContent, Transcription
    from providers.engine_pipeline import (
        MAX_OUTPUT_AUDIO_BYTES,
        MAX_OUTPUT_AUDIO_QUEUE,
        PipelineEngine,
        _MixedEventQueue,
    )

    assert MAX_OUTPUT_AUDIO_QUEUE == 600
    assert MAX_OUTPUT_AUDIO_BYTES == int(prov_audio.SPEAKER_RATE * 30.0) * 2 == 1_440_000

    with pytest.raises(ValueError, match="max_audio_items"):
        _MixedEventQueue(max_audio_items=0)
    with pytest.raises(ValueError, match="max_audio_bytes"):
        _MixedEventQueue(max_audio_bytes=1)

    logs: list[str] = []

    class _FakeLLM:
        caps = {"tools": False, "tool_format": None}

        async def chat(self, _messages: Any, _tools: Any = None, **_kw: Any):
            yield {"text": "ok"}

    async def _run() -> None:
        eng = PipelineEngine(
            _FakeLLM(),
            log=logs.append,
            max_output_audio_items=3,
            max_output_audio_bytes=1024,
        )
        q = eng._queue

        # Interleave control events with 5 audio frames (cap=3 -> oldest 2 audio frames evicted).
        await q.put(Msg.heard("user-question"))
        await q.put(Msg.said("S1"))
        await q.put(Msg.audio(b"AUD_0"))
        await q.put(Msg.audio(b"AUD_1"))
        await q.put(Msg.audio(b"AUD_2"))
        await q.put(Msg.calls([FunctionCall("c1", "ping", {})]))
        await q.put(Msg.audio(b"AUD_3"))
        await q.put(Msg.said("S2"))
        await q.put(Msg.audio(b"AUD_4"))
        # Mixed audio+control Msg must be treated as control-bearing and never evicted.
        mixed = Msg(
            data=b"MIXED_PCM", server_content=ServerContent(output_transcription=Transcription("M"))
        )
        await q.put(mixed)
        await q.put(Msg.turn_end())

        assert q.audio_count == 3
        assert q.audio_drops == 2
        assert len(logs) == 1
        assert "AUD_" not in logs[0]

        drained: list[Msg] = []
        while not q.empty():
            item = q.get_nowait()
            assert item is not None
            drained.append(item)

        summary: list[tuple[str, Any]] = []
        for m in drained:
            if m.tool_call:
                summary.append(("calls", [c.name for c in m.tool_call.function_calls]))
            elif m.server_content and m.server_content.input_transcription:
                summary.append(("heard", m.server_content.input_transcription.text))
            elif m.server_content and m.server_content.turn_complete:
                summary.append(("turn_end", True))
            elif m.data and m.server_content:
                summary.append(("mixed", m.data))
            elif m.server_content and m.server_content.output_transcription:
                summary.append(("said", m.server_content.output_transcription.text))
            elif m.data:
                summary.append(("audio", m.data))

        assert summary == [
            ("heard", "user-question"),
            ("said", "S1"),
            ("audio", b"AUD_2"),
            ("calls", ["ping"]),
            ("audio", b"AUD_3"),
            ("said", "S2"),
            ("audio", b"AUD_4"),
            ("mixed", b"MIXED_PCM"),
            ("turn_end", True),
        ]

        # Byte-cap enforcement also evicts oldest audio while keeping control events.
        for i in range(4):
            await q.put(Msg.audio(bytes([65 + i]) * 400))  # 400 B each; cap 1024 B -> max 2
        assert q.audio_count == 2
        assert q.audio_bytes == 800
        before = (q.audio_count, q.audio_bytes, q.qsize())
        await q.put(Msg.audio(b"X" * 1026))
        assert (q.audio_count, q.audio_bytes, q.qsize()) == before
        assert q.audio_rejected == 1
        assert q.audio_dropped_bytes >= 1026
        await eng.close()
        assert q.audio_count == 0
        assert q.get_nowait() is None

    asyncio.run(_run())


def test_pipeline_mixed_queue_end_to_end_turn_interrupt_and_waiter_cancel() -> None:
    import asyncio

    from providers.base import FunctionCall, Msg
    from providers.engine_pipeline import PipelineEngine, _MixedEventQueue

    class _FakeLLM:
        caps = {"tools": True, "tool_format": "openai"}

        def __init__(self) -> None:
            self.round = 0

        async def chat(self, _messages: Any, _tools: Any = None, **_kw: Any):
            self.round += 1
            if self.round == 1:
                yield {"text": "Checking. "}
                yield {"tool_calls": [FunctionCall("c1", "check_tool", {})]}
            elif self.round == 2:
                yield {"text": "All done."}
            else:
                await asyncio.sleep(5.0)
                yield {"text": "never"}

    class _FakeTTS:
        async def speak(self, text: str, **_kw: Any):
            for i in range(6):
                yield f"{text[:3]}-{i}".encode()

    async def _run() -> None:
        eng = PipelineEngine(
            _FakeLLM(),
            tts=_FakeTTS(),
            log=lambda _m: None,
            max_output_audio_items=3,
        )

        # Trigger turn; producer emits 6 audio chunks per sentence (cap=3) + calls + turn_end.
        await eng.send_client_content(turns={"role": "user", "parts": [{"text": "go"}]})
        # Let round 1 finish before consuming so audio overflows without blocking producer.
        await asyncio.sleep(0.05)

        seen_said: list[str] = []
        seen_audio: list[bytes] = []
        saw_turn_end = False

        async def _consume() -> None:
            nonlocal saw_turn_end
            async for msg in eng.receive():
                if msg.server_content and msg.server_content.output_transcription:
                    seen_said.append(msg.server_content.output_transcription.text)
                if msg.data:
                    seen_audio.append(msg.data)
                if msg.tool_call:
                    await eng.send_tool_response(
                        function_responses=[
                            type(
                                "FR",
                                (),
                                {"id": "c1", "name": "check_tool", "response": {"result": "ok"}},
                            )()
                        ]
                    )
                if msg.server_content and msg.server_content.turn_complete:
                    saw_turn_end = True
                    return

        await asyncio.wait_for(_consume(), timeout=2.0)
        assert seen_said == ["Checking.", "All done."]
        assert saw_turn_end is True
        # Round 1 kept newest 3 of 6, round 2 yielded 6 -> 9 audio slices max, never deadlocked.
        assert len(seen_audio) <= 9
        assert eng._queue.audio_drops >= 3

        # Interrupt discards queued audio while preserving control events.
        await eng._queue.put(Msg.said("Keep text"))
        await eng._queue.put(Msg.audio(b"stale-audio-1"))
        await eng._queue.put(Msg.audio(b"stale-audio-2"))
        eng.interrupt()
        assert eng._queue.audio_count == 0
        kept = eng._queue.get_nowait()
        assert kept is not None and kept.server_content is not None
        assert kept.server_content.output_transcription is not None
        assert kept.server_content.output_transcription.text == "Keep text"

        # close() delivers None sentinel cleanly even if audio was queued.
        await eng._queue.put(Msg.audio(b"before-close"))
        await eng.close()
        remaining = [m async for m in eng.receive()]
        assert remaining == []

        # Waiter cancellation safety: cancelling one getter does not lose wakeup for next item.
        mq = _MixedEventQueue(max_audio_items=2)
        g1 = asyncio.create_task(mq.get())
        g2 = asyncio.create_task(mq.get())
        await asyncio.sleep(0)
        g1.cancel()
        await mq.put(Msg.turn_end())
        res = await asyncio.wait_for(g2, timeout=1.0)
        assert res is not None and res.server_content is not None
        assert res.server_content.turn_complete is True
        with pytest.raises(asyncio.CancelledError):
            await g1

    asyncio.run(_run())
