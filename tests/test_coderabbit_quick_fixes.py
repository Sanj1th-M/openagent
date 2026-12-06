from __future__ import annotations

import threading

from core import audio_devices
from core.mic_supervisor import _close_stream_object
from core.routines.engine import RoutineEngine


class _FakeSoundDeviceStream:
    __module__ = "sounddevice"

    def __init__(self, *, fail_stop: bool = False, fail_close: bool = False) -> None:
        self.fail_stop = fail_stop
        self.fail_close = fail_close
        self.calls: list[tuple[str, bool]] = []

    def __exit__(self, *_args: object) -> None:
        raise AssertionError("sounddevice context-manager cleanup must be bypassed")

    def stop(self, *, ignore_errors: bool = True) -> None:
        self.calls.append(("stop", ignore_errors))
        if self.fail_stop:
            raise OSError("native stop failed")

    def close(self, *, ignore_errors: bool = True) -> None:
        self.calls.append(("close", ignore_errors))
        if self.fail_close:
            raise OSError("native close failed")


def test_audio_probe_reports_native_close_failure(monkeypatch) -> None:
    monkeypatch.setattr(audio_devices, "_unreleased_stream_count", 0)
    stream = _FakeSoundDeviceStream(fail_close=True)

    assert audio_devices._close_and_track(stream, used_context_manager=True) is False
    assert stream.calls == [("stop", False), ("close", False)]
    assert audio_devices.has_unreleased_streams() is True


def test_mic_supervisor_reports_native_stop_and_close_failures() -> None:
    stream = _FakeSoundDeviceStream(fail_stop=True, fail_close=True)

    assert _close_stream_object(stream, used_context_manager=True) is False
    # A stop error must not prevent the explicit close attempt.
    assert stream.calls == [("stop", False), ("close", False)]


def test_routine_shutdown_does_not_wait_for_state_lock(tmp_path) -> None:
    engine = RoutineEngine(tmp_path / "routines.json", host=object(), autostart=False)
    lock_held = threading.Event()
    release_lock = threading.Event()
    shutdown_done = threading.Event()

    def hold_state_lock() -> None:
        with engine._lock:
            lock_held.set()
            release_lock.wait(timeout=2.0)

    holder = threading.Thread(target=hold_state_lock, daemon=True)
    holder.start()
    assert lock_held.wait(timeout=1.0)

    shutdown_thread = threading.Thread(
        target=lambda: (engine.shutdown(wait=0.01), shutdown_done.set()),
        daemon=True,
    )
    shutdown_thread.start()
    try:
        assert shutdown_done.wait(timeout=0.5), (
            "shutdown blocked on the routine-state lock instead of using its lifecycle lock"
        )
    finally:
        release_lock.set()
        holder.join(timeout=1.0)
        shutdown_thread.join(timeout=1.0)
