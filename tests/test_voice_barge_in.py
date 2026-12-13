from __future__ import annotations

import asyncio
import threading
from collections import deque
from types import SimpleNamespace
from typing import Any

import numpy as np
from google.genai import types

import main as app_main
from core.echo import EchoGuard


def _tone(freq_hz: float, sr: int, samples: int, amp: float = 12000.0) -> np.ndarray:
    t = np.arange(samples, dtype=np.float32) / float(sr)
    return (amp * np.sin(2.0 * np.pi * freq_hz * t)).astype(np.int16)


def _warm_echo_guard(guard: EchoGuard, echo_out: np.ndarray, echo_in: np.ndarray) -> None:
    for _ in range(18):
        guard.note_output(echo_out, 24000, 0.35)
        assert guard.is_user_speech(echo_in, 16000, 0.25) is False


class _ImmediateLoop:
    def is_closed(self) -> bool:
        return False

    def call_soon_threadsafe(self, fn: Any, *args: Any) -> None:
        fn(*args)


def _make_barge_host(guard: EchoGuard | None = None, out_level: float = 0.4) -> Any:
    interrupt_calls: list[bool] = []
    host: Any = SimpleNamespace(
        _wake_enabled=False,
        _awake=True,
        _wake_detector=None,
        _ptt_capture_state=(False, False, 0),
        _ptt_enabled=False,
        _ptt_held=False,
        ui=SimpleNamespace(muted=False, set_audio_level=lambda _lvl: None),
        _phone_active=False,
        _is_speaking=True,
        _speaking_lock=threading.Lock(),
        _tail_until=0.0,
        _out_level=out_level,
        _echo=guard if guard is not None else EchoGuard(),
        _barge_in_buf=deque(maxlen=3),
        _barge_in_hits=0,
        _barge_in_pending=False,
        out_queue=asyncio.Queue(maxsize=app_main.OUT_QUEUE_MAXSIZE),
        _out_queue_drops=0,
        _out_queue_dropped_bytes=0,
        _out_queue_rejected=0,
        _out_queue_bytes=0,
        _audio_rate_log=None,
        _interrupt_calls=interrupt_calls,
    )
    host._lock_ctx = lambda name: getattr(host, name)
    host._audio_payload_bytes = app_main.JarvisLive._audio_payload_bytes
    host._is_asleep = lambda: False
    host._tail_active = lambda: False

    def _interrupt() -> None:
        interrupt_calls.append(True)
        host._is_speaking = False
        host._tail_until = 999999999.0

    host.interrupt = _interrupt
    host._enqueue_realtime_audio = lambda payload: app_main.JarvisLive._enqueue_realtime_audio(
        host, payload
    )
    return host


def test_voice_interrupt_ignores_speaker_echo_and_triggers_on_user_speech() -> None:
    guard = EchoGuard()
    echo_out = _tone(440.0, 24000, 1536, amp=12000.0)
    echo_mic = _tone(440.0, 16000, 1024, amp=3500.0)  # quiet speaker echo
    user_mic = _tone(1450.0, 16000, 1024, amp=12000.0)
    _warm_echo_guard(guard, echo_out, echo_mic)

    host = _make_barge_host(guard, out_level=0.35)
    loop = _ImmediateLoop()

    # Speaker echo while speaking must not trigger interrupt() or enqueue audio.
    for _ in range(6):
        guard.note_output(echo_out, 24000, 0.35)
        app_main.JarvisLive._handle_mic_frame(host, echo_mic, loop)  # type: ignore[arg-type]
    assert host._interrupt_calls == []
    assert host._is_speaking is True
    assert host.out_queue.empty() is True

    # 2 consecutive frames of user speech trigger interrupt() and flush pre-roll frames.
    guard.note_output(echo_out, 24000, 0.35)
    app_main.JarvisLive._handle_mic_frame(host, user_mic, loop)  # type: ignore[arg-type]
    assert host._interrupt_calls == []

    guard.note_output(echo_out, 24000, 0.35)
    app_main.JarvisLive._handle_mic_frame(host, user_mic, loop)  # type: ignore[arg-type]
    assert host._interrupt_calls == [True]
    assert host._is_speaking is False
    assert host._tail_until == 0.0
    assert host.out_queue.qsize() >= 2


def test_voice_interrupt_respects_mute_and_ptt_hold() -> None:
    host = _make_barge_host(out_level=0.3)
    loop = _ImmediateLoop()
    loud = _tone(1450.0, 16000, 1024, amp=12000.0)

    host.ui.muted = True
    for _ in range(3):
        app_main.JarvisLive._handle_mic_frame(host, loud, loop)  # type: ignore[arg-type]
    assert host._interrupt_calls == []

    host.ui.muted = False
    host._ptt_capture_state = (True, False, 1)
    for _ in range(3):
        app_main.JarvisLive._handle_mic_frame(host, loud, loop)  # type: ignore[arg-type]
    assert host._interrupt_calls == []

    # PTT held while speaking calls interrupt() immediately.
    host._ptt_capture_state = (True, True, 2)
    app_main.JarvisLive._handle_mic_frame(host, loud, loop)  # type: ignore[arg-type]
    assert host._interrupt_calls == [True]
    assert host._is_speaking is False
    assert host.out_queue.qsize() == 1


def test_receive_audio_handles_server_interrupted_and_allows_next_turn(
    monkeypatch: Any,
) -> None:
    monkeypatch.setattr(app_main, "_sd", lambda: SimpleNamespace(RawOutputStream=object))

    async def _run() -> None:
        interrupt_calls: list[bool] = []
        viseme_resets: list[bool] = []
        enqueued_audio: list[bytes] = []

        class _FakeSession:
            async def receive(self):
                yield SimpleNamespace(
                    session_resumption_update=None,
                    data=None,
                    server_content=SimpleNamespace(
                        output_transcription=None,
                        input_transcription=None,
                        interrupted=True,
                        turn_complete=False,
                    ),
                    tool_call=None,
                )
                yield SimpleNamespace(
                    session_resumption_update=None,
                    data=b"\x01\x02" * 100,
                    server_content=None,
                    tool_call=None,
                )
                await asyncio.sleep(0.05)

        host: Any = SimpleNamespace(
            session=_FakeSession(),
            _interrupted=False,
            _tail_until=100.0,
            _turn_done_event=asyncio.Event(),
            _resume_handle=None,
            _visemes=SimpleNamespace(reset=lambda: viseme_resets.append(True)),
            _clear_stall=lambda: None,
            _clear_pending_vision_on_disconnect=lambda: None,
            _enqueue_audio_in=lambda data: enqueued_audio.append(data),
            _last_out_logged="",
            _session_log=[],
            _dashboard=None,
            ui=SimpleNamespace(write_log=lambda _msg: None),
        )

        def _interrupt() -> None:
            interrupt_calls.append(True)
            host._interrupted = True

        host.interrupt = _interrupt

        recv_task = asyncio.create_task(app_main.JarvisLive._receive_audio(host))
        await asyncio.sleep(0.03)
        recv_task.cancel()
        await asyncio.gather(recv_task, return_exceptions=True)

        assert interrupt_calls == [True]
        assert host._interrupted is False
        assert host._tail_until == 0.0
        assert viseme_resets
        assert len(enqueued_audio) == 1

    asyncio.run(_run())


def test_tuning_config_enables_start_of_activity_interrupts() -> None:
    dummy = SimpleNamespace()
    cfg = app_main.JarvisLive._tuning_config(dummy)  # type: ignore[arg-type]
    ric = cfg["realtime_input_config"]
    assert ric.activity_handling == types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS


def test_dashboard_bidirectional_voice_audio_and_interrupt_control() -> None:
    import time

    from starlette.testclient import TestClient

    from dashboard.server import DashboardServer

    server = DashboardServer()
    assert server.has_voice_client is False
    server._tokens["tok-voice"] = time.time()

    with TestClient(server.app) as client:
        with client.websocket_connect("/ws/phone-audio?token=tok-voice"):
            assert server.has_voice_client is True
        assert server.has_voice_client is False

    async def _run() -> None:
        sent_bytes: list[bytes] = []
        sent_text: list[str] = []

        class _FakeWS:
            async def send_bytes(self, data: bytes) -> None:
                sent_bytes.append(data)

            async def send_text(self, text: str) -> None:
                sent_text.append(text)

        ws_ok = _FakeWS()
        server._voice_clients.add(ws_ok)  # type: ignore[arg-type]
        assert server.has_voice_client is True
        await server.send_voice_audio(b"\x01\x02\x03\x04")
        await server.send_voice_control({"type": "interrupted"})
        assert sent_bytes == [b"\x01\x02\x03\x04"]
        assert sent_text == ['{"type": "interrupted"}']
        server._voice_clients.discard(ws_ok)  # type: ignore[arg-type]

    asyncio.run(_run())
