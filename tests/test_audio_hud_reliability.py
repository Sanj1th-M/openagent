"""Regression tests for HUD CPU throttling, avatar rendering, mic buffer headroom, and safe tool logs."""

from __future__ import annotations

import pytest

import main as app_main


def test_mic_supervisor_uses_larger_blocksize_for_overflow_headroom() -> None:
    assert app_main.CHUNK_SIZE == 1024
    assert app_main.MIC_BLOCKSIZE == 2048

    jarvis = object.__new__(app_main.JarvisLive)
    sup = jarvis._build_mic_supervisor(target=jarvis)
    assert sup._blocksize == 2048
    assert sup._sample_rate == app_main.SEND_SAMPLE_RATE


def test_safe_tool_log_helpers_redact_unexpected_names_and_values() -> None:
    safe_name = app_main.JarvisLive._safe_tool_log_name
    status_of = app_main.JarvisLive._tool_outcome_status

    assert safe_name("youtube_music") == "youtube_music"
    assert safe_name("browser_control") == "browser_control"
    assert safe_name("bad name; sk-secret") == "invalid_tool"
    assert safe_name("a" * 80) == "invalid_tool"
    assert safe_name(None) == "invalid_tool"

    assert status_of("status=failed reason=secret-token") == "failed"
    assert status_of("Tool 'gmail_send' failed: api_key=abc") == "failed"
    assert status_of("status=unverified url=https://example.com") == "unverified"
    assert status_of("status=started app=Spotify") == "started"
    assert status_of("Unknown tool: foo") == "unknown"
    assert status_of("Sent pause to YouTube Music. secret=123") == "ok"


def test_hud_canvas_repaint_rates_do_not_spike_during_user_speech(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PyQt6.QtWidgets import QApplication

    from gui import hud

    app = QApplication.instance() or QApplication([])
    assert app is not None
    canvas = hud.HudCanvas("face.png")
    try:
        canvas._tmr.stop()
        monkeypatch.setattr(canvas, "_on_screen", lambda: True)

        def count_updates(state: str, *, speaking: bool, amp: float) -> int:
            canvas.state = state
            canvas.speaking = speaking
            canvas._paint_tick = 0
            canvas._blink_tick = 0
            count = 0

            def _record() -> None:
                nonlocal count
                count += 1

            monkeypatch.setattr(canvas, "update", _record)
            for _ in range(60):
                canvas._live_amp = amp
                canvas._step()
            return count

        init_n = count_updates("INITIALISING", speaking=False, amp=0.0)
        idle_n = count_updates("LISTENING", speaking=False, amp=0.0)
        listen_mic_n = count_updates("LISTENING", speaking=False, amp=0.35)
        speak_n = count_updates("SPEAKING", speaking=True, amp=0.35)

        assert init_n == 4
        assert idle_n <= 12
        assert listen_mic_n <= 14
        assert listen_mic_n < speak_n
        assert speak_n <= 22
    finally:
        canvas._tmr.stop()
        canvas.deleteLater()


def test_avatar_paint_surface_renders_visible_pixels_with_reused_polygon() -> None:
    from PyQt6.QtGui import QColor, QImage, QPainter
    from PyQt6.QtWidgets import QApplication

    from core.avatar import HoloAvatar

    app = QApplication.instance() or QApplication([])
    assert app is not None
    av = HoloAvatar()
    bg = QColor("#050911")
    bg_rgb = bg.rgb()

    for shaded in (True, False):
        av.shaded = shaded
        img = QImage(320, 320, QImage.Format.Format_RGB32)
        img.fill(bg)
        p = QPainter(img)
        av.step(0.05, 0.2, speaking=True, state="SPEAKING")
        av.paint(p, 160.0, 160.0, 90.0, QColor("#00e5ff"), QColor("#00ff88"), bg)
        p.end()

        lit_pixels = 0
        for y in range(60, 260, 10):
            for x in range(80, 240, 10):
                if img.pixel(x, y) != bg_rgb:
                    lit_pixels += 1
        assert lit_pixels > 20, f"expected visible avatar pixels (shaded={shaded})"
