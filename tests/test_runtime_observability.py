"""Unit tests for Phase 1 runtime observability and environment guardrails."""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from core import runtime_log
from core.wake_word import WakeWordDetector


@pytest.fixture(autouse=True)
def _isolate_runtime_logging(tmp_path: Path):
    """Ensure every test uses an isolated log directory and tears down cleanly."""
    log_dir = tmp_path / "logs"
    runtime_log.init_logging(log_dir=log_dir, max_bytes=32_768, backup_count=2, force=True)
    yield log_dir
    runtime_log.shutdown_logging()


def _read_all_logs(log_dir: Path) -> str:
    parts: list[str] = []
    for p in sorted(log_dir.glob("openagent.log*")):
        parts.append(p.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


def test_log_directory_initialization_and_fallback(tmp_path: Path, monkeypatch) -> None:
    custom = tmp_path / "custom_logs"
    path = runtime_log.init_logging(log_dir=custom, force=True)
    assert path == custom / "openagent.log"
    assert path is not None and path.parent.is_dir()

    # If the preferred override path cannot be created, get_log_dir falls back safely.
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    monkeypatch.delenv("OPENAGENT_LOG_DIR", raising=False)
    fallback = runtime_log.get_log_dir(override=blocker)
    assert fallback != blocker
    assert fallback.is_dir()


def test_log_rotation_bounds_size_and_creates_backups(tmp_path: Path) -> None:
    rot_dir = tmp_path / "rot"
    log_path = runtime_log.init_logging(log_dir=rot_dir, max_bytes=1024, backup_count=3, force=True)
    assert log_path is not None

    log = runtime_log.get_logger("rotation_test")
    for idx in range(120):
        log.info(f"event={idx:03d} payload=" + ("x" * 60))
    runtime_log.shutdown_logging()

    files = sorted(rot_dir.glob("openagent.log*"))
    assert len(files) >= 2
    assert len(files) <= 4  # openagent.log + at most 3 backups
    assert (rot_dir / "openagent.log.1").exists()


def test_concurrent_logging_from_multiple_threads(tmp_path: Path) -> None:
    conc_dir = tmp_path / "concurrent"
    runtime_log.init_logging(log_dir=conc_dir, max_bytes=128_000, backup_count=2, force=True)
    errors: list[BaseException] = []

    def worker(tid: int) -> None:
        try:
            log = runtime_log.get_logger(f"worker_{tid}")
            for step in range(40):
                log.info(f"tid={tid} step={step}")
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    runtime_log.shutdown_logging()
    assert not errors
    contents = _read_all_logs(conc_dir)
    for i in range(8):
        assert f"[worker_{i}]" in contents


def test_secret_redaction_and_safe_exception_formatting(tmp_path: Path, monkeypatch) -> None:
    red_dir = tmp_path / "redact"
    runtime_log.init_logging(log_dir=red_dir, force=True)
    aiza_sample = "AIzaSy" + ("A1b2C3d4" * 4)
    sk_sample = "sk-proj-" + ("Z9y8X7w6" * 4)
    registered_sample = "custom-registered-val-123456"
    monkeypatch.setenv("GEMINI_API_KEY", aiza_sample)
    runtime_log.register_secret(registered_sample)

    log = runtime_log.get_logger("security_test")
    log.error(
        f"GET https://example.test/v1?key={aiza_sample} "
        f"Authorization: Bearer tok_abcdefgh123456 "
        f"api_key='{sk_sample}' password=my-pass-99 "
        f"custom={registered_sample}"
    )
    # Generic unregistered credentials including spaces, escaped quotes, and nested JSON
    log.error(
        '{"token":"unregistered token value"} '
        'password="correct horse battery" '
        "secret='another phrase with spaces'"
    )
    log.error(
        '{"nested": {"authorization": "raw-auth-secret-77", '
        '"refresh_token": "rt-nested-88", "x-api-key": "xak-99", '
        '"token": "esc\\"val\\"end"}}'
    )
    # Non-sensitive diagnostics must remain intact
    log.info("wake_mode=enabled model=models/gemini-3.1-flash-live-preview threshold=0.500")
    # Direct logger path must also redact via _RedactingFilter
    logging.getLogger("openagent.runtime").info(
        '{"client_secret": "direct-handler-secret"}',
        extra={"component": "direct"},
    )
    log.exception_safe(
        "Auth failure",
        RuntimeError(f"rejected key={aiza_sample} token={sk_sample}"),
    )
    runtime_log.shutdown_logging()

    contents = _read_all_logs(red_dir)
    assert aiza_sample not in contents
    assert sk_sample not in contents
    assert registered_sample not in contents
    assert "my-pass-99" not in contents
    assert "tok_abcdefgh123456" not in contents
    assert "unregistered token value" not in contents
    assert "correct horse battery" not in contents
    assert "another phrase with spaces" not in contents
    assert "raw-auth-secret-77" not in contents
    assert "rt-nested-88" not in contents
    assert "xak-99" not in contents
    assert '"token": "[REDACTED]"}}' in contents
    assert "direct-handler-secret" not in contents
    assert "wake_mode=enabled" in contents
    assert "threshold=0.500" in contents
    assert "[REDACTED" in contents


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (r'password="dummy secret\"', 'password="[REDACTED]"'),
        (r"secret='dummy secret\' suffix", "secret='[REDACTED]'"),
        (
            r'password="dummy\" token="secret2" state=ok',
            'password="[REDACTED]" token="[REDACTED]" state=ok',
        ),
        (
            r"password='dummy\' token='secret2' state=ok",
            "password='[REDACTED]' token='[REDACTED]' state=ok",
        ),
        (
            r'password="prefix\" token=middle\"sensitive-tail" state=ok',
            'password="[REDACTED]" state=ok',
        ),
        ('token="dummy secret' + "\\", 'token="[REDACTED]"'),
        ("token='dummy secret\\\r\nstate=ok", "token='[REDACTED]'  | state=ok"),
        ('token="dummy secret\nstate=ok', 'token="[REDACTED]" | state=ok'),
        (r'token="dummy secret\\" state=ok', 'token="[REDACTED]" state=ok'),
        (r"secret='dummy \'quoted\' secret' state=ok", "secret='[REDACTED]' state=ok"),
        ("""secret='dummy token="text' state=ok""", "secret='[REDACTED]' state=ok"),
        (
            r'token="https://example.test/?key=dummy\"suffix" state=ok',
            'token="[REDACTED]" state=ok',
        ),
        (r'password="head\"private-tail', 'password="[REDACTED]"'),
        (r'password="head\" secret_tail', 'password="[REDACTED]"'),
        (r"password='head\'private-tail", "password='[REDACTED]'"),
        (
            r"""password='head\' token="middle" private-tail' state=ok""",
            "password='[REDACTED]' state=ok",
        ),
        (
            r"""password="head\" token='middle' private-tail" state=ok""",
            'password="[REDACTED]" state=ok',
        ),
        ("client_secret=sample-value", "client_secret=[REDACTED]"),
        ("client_secret=[REDACTED]secret-tail", "client_secret=[REDACTED]"),
    ],
)
def test_quoted_credential_redaction(message: str, expected: str) -> None:
    sanitized = runtime_log.sanitize_text(message)
    assert sanitized == expected
    assert runtime_log.sanitize_text(sanitized) == expected
    if "private-tail" in message:
        assert "private-tail" not in sanitized
    if "secret-tail" in message:
        assert "secret-tail" not in sanitized


def test_logging_failures_never_crash_application(tmp_path: Path, monkeypatch) -> None:
    fail_dir = tmp_path / "fail_emit"
    runtime_log.init_logging(log_dir=fail_dir, force=True)
    handler = runtime_log._ACTIVE_HANDLER
    assert handler is not None

    with patch.object(handler, "emit", side_effect=OSError("disk full")):
        log = runtime_log.get_logger("resilience")
        log.info("must not raise")
        log.error("also must not raise")
        rl = runtime_log.RateLimitedLogger(log, interval_s=0.0)
        rl.record("k", logging.WARNING, lambda sup, meta: f"sup={sup}")

    # Handler initialization failure must still return cleanly without raising.
    with patch.object(
        runtime_log, "_SafeRotatingFileHandler", side_effect=PermissionError("denied")
    ):
        res = runtime_log.init_logging(log_dir=tmp_path / "blocked", force=True)
        assert res is None
        runtime_log.get_logger("null_fallback").warning("safe on NullHandler")

    # Pre-existing symlinked probe must cause _probe_writable_dir to reject candidate.
    trap_dir = tmp_path / "trap_logs"
    trap_dir.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    probe = trap_dir / ".write_probe"
    try:
        probe.symlink_to(outside)
    except (OSError, NotImplementedError):
        return
    assert runtime_log.get_log_dir(override=trap_dir) != trap_dir
    assert outside.read_text(encoding="utf-8") == "keep"


def test_unsafe_temp_directory_and_permission_failures(tmp_path: Path, monkeypatch) -> None:
    import stat as _stat

    # 1) Symlinked candidate directory is rejected
    sym_dir = tmp_path / "sym_dir"
    with patch.object(Path, "is_symlink", return_value=True):
        assert runtime_log._probe_writable_dir(sym_dir, private_mode=True) is False

    # 2) Pre-existing directory owned by another user (POSIX uid mismatch) is rejected
    other_owned = tmp_path / "other_owned"
    other_owned.mkdir()
    fake_stat = SimpleNamespace(st_mode=_stat.S_IFDIR | 0o777, st_uid=0)
    with (
        patch.object(runtime_log.os, "lstat", return_value=fake_stat),
        patch.object(runtime_log.os, "getuid", return_value=1000, create=True),
    ):
        assert runtime_log._is_safe_owned_dir(other_owned) is False

    # 3) Directory creation failure + mkdtemp permission error -> init_logging fails safely (NullHandler)
    monkeypatch.delenv("OPENAGENT_LOG_DIR", raising=False)
    with (
        patch.object(runtime_log, "_probe_writable_dir", side_effect=OSError("mkdir failed")),
        patch.object(runtime_log.tempfile, "mkdtemp", side_effect=PermissionError("no tmp")),
    ):
        res = runtime_log.init_logging(log_dir=tmp_path / "unreachable", force=True)
        assert res is None
        runtime_log.get_logger("safe_null").error("should not crash without log dir")

    # 4) Verify _SafeRotatingFileHandler._open sets O_NOFOLLOW when present and rejects symlinks
    handler = runtime_log._SafeRotatingFileHandler(
        tmp_path / "rot_open.log", maxBytes=1024, backupCount=1, delay=True
    )
    with patch.object(Path, "is_symlink", return_value=True):
        with pytest.raises(PermissionError):
            handler._open()
    with (
        patch.object(runtime_log.os, "O_NOFOLLOW", 0x20000, create=True),
        patch.object(runtime_log.os, "open", side_effect=OSError("ELOOP")) as mock_open,
    ):
        with pytest.raises(OSError):
            handler._open()
        assert mock_open.call_args[0][1] & 0x20000

    # 5) Real symlinked openagent.log file is rejected when OS permits symlinks
    log_file_dir = tmp_path / "sym_file_dir"
    log_file_dir.mkdir()
    target = tmp_path / "target.txt"
    target.write_text("intact", encoding="utf-8")
    try:
        (log_file_dir / "openagent.log").symlink_to(target)
    except (OSError, NotImplementedError):
        return
    assert runtime_log.init_logging(log_dir=log_file_dir, force=True) is None
    assert target.read_text(encoding="utf-8") == "intact"


def test_wake_word_score_and_threshold_rejection_logging(tmp_path: Path) -> None:
    log_dir = tmp_path / "wake_scores"
    runtime_log.init_logging(log_dir=log_dir, force=True)

    scores_seq = iter([{"hey_jarvis": 0.42}, {"hey_jarvis": 0.46}, {"hey_jarvis": 0.83}])
    detected = threading.Event()

    class FakeModel:
        def __init__(self, **_kw):
            pass

        def predict(self, _frame):
            return next(scores_seq, {"hey_jarvis": 0.01})

        def reset(self):
            pass

    fake_mod = SimpleNamespace(Model=FakeModel)
    with patch.dict(
        sys.modules, {"openwakeword": SimpleNamespace(), "openwakeword.model": fake_mod}
    ):
        det = WakeWordDetector(
            on_detect=detected.set,
            threshold=0.5,
            logger=lambda _m: None,
            notify=lambda _m: None,
        )
        # Speed up rate limiter for deterministic test of suppressed count + emission.
        det._rate_log = runtime_log.RateLimitedLogger(det._log, interval_s=10.0)
        assert det.start() is True
        frame = np.zeros(1024, dtype=np.int16)
        det.feed(frame)
        det.feed(frame)
        det.feed(frame)
        assert detected.wait(timeout=3.0)
        det.stop()
        if det._thread is not None:
            det._thread.join(timeout=2.0)

    runtime_log.shutdown_logging()
    contents = _read_all_logs(log_dir)
    assert "Wake score below threshold" in contents
    assert "max_score=0.4200" in contents
    assert "Wake word detected" in contents
    assert "score=0.8300" in contents


def test_wake_queue_overflow_and_audio_out_queue_diagnostics(tmp_path: Path) -> None:
    log_dir = tmp_path / "queues"
    runtime_log.init_logging(log_dir=log_dir, force=True)

    # 1) WakeWordDetector queue overflow (feed stays non-blocking; worker flushes logs)
    det = WakeWordDetector(on_detect=lambda: None, logger=lambda _m: None)
    det._running = True
    frame = np.zeros(160, dtype=np.int16)
    for _ in range(55):
        det.feed(frame)
    assert det._dropped_frames == 5
    det._flush_feed_diagnostics()

    # 2) main.JarvisLive._enqueue_realtime_audio saturation
    import main as app_main

    dummy: Any = SimpleNamespace(
        out_queue=asyncio.Queue(maxsize=app_main.OUT_QUEUE_MAXSIZE),
        _out_queue_drops=0,
        _out_queue_dropped_bytes=0,
        _out_queue_rejected=0,
        _out_queue_bytes=0,
        _audio_log=runtime_log.get_logger("audio"),
    )
    dummy._audio_rate_log = runtime_log.RateLimitedLogger(dummy._audio_log, interval_s=5.0)
    dummy._audio_payload_bytes = app_main.JarvisLive._audio_payload_bytes
    for i in range(app_main.OUT_QUEUE_MAXSIZE + 1):
        app_main.JarvisLive._enqueue_realtime_audio(
            dummy, {"data": i.to_bytes(2, "little"), "mime_type": "audio/pcm"}
        )
    assert dummy._out_queue_drops == 1

    runtime_log.shutdown_logging()
    contents = _read_all_logs(log_dir)
    assert "Wake queue overflow: dropped_total=5" in contents
    assert "Audio out_queue full: dropped_total=1" in contents


def test_portaudio_status_diagnostics_in_listen_audio(tmp_path: Path) -> None:
    log_dir = tmp_path / "portaudio"
    runtime_log.init_logging(log_dir=log_dir, force=True)

    import main as app_main

    class FakeStream:
        def __init__(self, callback, **_kw):
            self._cb = callback
            self.active = True

        def __enter__(self):
            status = SimpleNamespace(input_overflow=True, input_underflow=False)
            self._cb(np.zeros((1024, 1), dtype=np.int16), 1024, None, status)
            self.active = False
            return self

        def __exit__(self, *_a):
            return False

    fake_sd = SimpleNamespace(InputStream=FakeStream)
    audio_log = runtime_log.get_logger("audio")
    dummy: Any = SimpleNamespace(
        _wake_enabled=False,
        _awake=True,
        _wake_detector=None,
        _speaking_lock=threading.Lock(),
        _is_speaking=False,
        _tail_active=lambda: False,
        _echo=SimpleNamespace(_hist=[], reset=lambda: None),
        _ptt_enabled=False,
        _ptt_held=False,
        ui=SimpleNamespace(muted=True, write_log=lambda _m: None, set_audio_level=lambda _v: None),
        _phone_active=False,
        out_queue=asyncio.Queue(maxsize=10),
        _out_queue_drops=0,
        _audio_log=audio_log,
        _audio_rate_log=runtime_log.RateLimitedLogger(audio_log, interval_s=5.0),
    )

    async def run_briefly() -> None:
        with (
            patch.object(app_main, "sd", fake_sd),
            patch.object(app_main, "get_input_device", return_value=""),
            patch.object(app_main.audio_devices, "resolve", return_value=None),
        ):
            task = asyncio.create_task(app_main.JarvisLive._listen_audio(dummy))
            await asyncio.sleep(0.25)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(run_briefly())
    runtime_log.shutdown_logging()

    contents = _read_all_logs(log_dir)
    assert "Initializing mic stream" in contents
    assert "PortAudio input status: overflow_total=1" in contents
    assert "Mic stream became inactive" in contents


def test_gemini_lifecycle_logging_without_api_key_leak(tmp_path: Path) -> None:
    log_dir = tmp_path / "gemini_life"
    runtime_log.init_logging(log_dir=log_dir, force=True)

    import main as app_main

    secret_key = "AIzaSy" + ("SecretKey9" * 4)
    fake_session = MagicMock()

    @asynccontextmanager
    async def fake_connect(**_kw):
        yield fake_session

    fake_client = SimpleNamespace(aio=SimpleNamespace(live=SimpleNamespace(connect=fake_connect)))
    gemini_log = runtime_log.get_logger("gemini")
    dummy: Any = SimpleNamespace(
        _engine_caps=None,
        _enhanced_live=False,
        _resume_handle="secret-session-handle-should-not-appear",
        _gemini_log=gemini_log,
        _reconnect_event=asyncio.Event(),
        _reconnect_keep=True,
        _reconnect_reason="audio device",
        _rx_deadline=time.monotonic() - 1.0,
        _clear_stall=lambda: None,
        request_reconnect=lambda **_kw: None,
        ui=SimpleNamespace(write_log=lambda _m: None),
    )

    async def run_lifecycle() -> None:
        with (
            patch.object(app_main, "_get_api_key", return_value=secret_key),
            patch.object(app_main, "genai", SimpleNamespace(Client=lambda **_kw: fake_client)),
        ):
            async with app_main.JarvisLive._open_session(dummy, "models/test-live", {}):
                pass
        await app_main.JarvisLive._watch_stall(dummy)
        dummy._reconnect_event.set()
        with pytest.raises(app_main._ReconnectSignal):
            await app_main.JarvisLive._watch_reconnect(dummy)

    asyncio.run(run_lifecycle())
    runtime_log.shutdown_logging()

    contents = _read_all_logs(log_dir)
    assert secret_key not in contents
    assert "secret-session-handle-should-not-appear" not in contents
    assert "Opening Gemini Live session" in contents
    assert "Gemini Live session established" in contents
    assert "Gemini Live session closing" in contents
    assert "Stall watchdog triggered" in contents
    assert "Voluntary reconnect triggered" in contents


def test_environment_diagnostic_detects_missing_models_outside_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_log.platform, "system", lambda: "Windows")
    venv_py = tmp_path / ".venv" / "Scripts" / "python.exe"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("", encoding="utf-8")

    # System Python with openwakeword installed but models missing -> clear warning
    diag_sys = runtime_log.check_python_environment(
        wake_enabled=True,
        wake_installed_fn=lambda: True,
        wake_ready_fn=lambda: False,
        project_root=tmp_path,
        executable=r"C:\Python312\python.exe",
    )
    assert diag_sys["in_venv"] is False
    assert diag_sys["wake_ready"] is False
    assert diag_sys["warning"] is not None
    assert str(venv_py) in diag_sys["warning"]

    # Project venv with models ready -> no warning
    diag_venv = runtime_log.check_python_environment(
        wake_enabled=True,
        wake_installed_fn=lambda: True,
        wake_ready_fn=lambda: True,
        project_root=tmp_path,
        executable=str(venv_py),
    )
    assert diag_venv["in_venv"] is True
    assert diag_venv["wake_ready"] is True
    assert diag_venv["warning"] is None
