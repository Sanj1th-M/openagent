from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

from core import wake_word
from dashboard.server import DashboardServer


def test_resolve_model_paths_uses_find_spec_without_importing_openwakeword(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg_dir = tmp_path / "site-packages" / "openwakeword"
    models_dir = pkg_dir / "resources" / "models"
    models_dir.mkdir(parents=True)
    pkg_init = pkg_dir / "__init__.py"
    pkg_init.write_text("", encoding="utf-8")
    (models_dir / "hey_jarvis_v0.1.onnx").write_bytes(b"wake")
    (models_dir / "melspectrogram.onnx").write_bytes(b"mel")
    (models_dir / "embedding_model.onnx").write_bytes(b"emb")

    monkeypatch.delenv(wake_word.MODELS_DIR_ENV, raising=False)

    fake_spec = SimpleNamespace(origin=str(pkg_init), submodule_search_locations=None)
    real_find_spec = importlib.util.find_spec

    def _fake_find_spec(name: str, package: str | None = None) -> object:
        if name == "openwakeword":
            return fake_spec
        if name == "onnxruntime":
            return object()
        return real_find_spec(name, package)

    saved_oww = sys.modules.pop("openwakeword", None)
    try:
        with patch.object(wake_word.importlib.util, "find_spec", side_effect=_fake_find_spec):
            assert wake_word.is_ready() is True
            resolved = wake_word.resolve_model_paths(project_root=tmp_path / "proj")
            assert resolved["models_dir"] == models_dir
            assert "openwakeword" not in sys.modules
    finally:
        if saved_oww is not None:
            sys.modules["openwakeword"] = saved_oww


def test_uvicorn_log_kwargs_disables_default_formatter_under_pythonw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    assert DashboardServer._uvicorn_log_kwargs() == {"log_config": None}

    fake_stream = SimpleNamespace(isatty=lambda: False)
    monkeypatch.setattr(sys, "stdout", fake_stream)
    monkeypatch.setattr(sys, "stderr", fake_stream)
    assert DashboardServer._uvicorn_log_kwargs() == {}


def test_main_lazy_dependencies_resolve() -> None:
    import main as app_main

    assert app_main.np is not None
    assert hasattr(app_main.np, "asarray")
    # genai / types / sd may be None in minimal environments, but attribute lookup must not raise
    _ = app_main.sd
    _ = app_main.genai
    _ = app_main.types


def test_sync_ui_state_publishes_sleeping_before_gemini_connects() -> None:
    import main as app_main

    states: list[str] = []
    ui = SimpleNamespace(
        muted=False,
        set_state=lambda s: states.append(s),
        write_log=lambda _m: None,
        set_ptt_shortcut=lambda _v: None,
    )
    jarvis = app_main.JarvisLive.__new__(app_main.JarvisLive)
    jarvis.ui = cast(Any, ui)
    jarvis._shutdown_requested = False
    jarvis._wake_enabled = True
    jarvis._awake = False
    jarvis._wake_seq = 1
    jarvis._is_speaking = False
    jarvis._active_tool_calls = 0

    assert jarvis._sync_ui_state() is True
    assert states == ["SLEEPING"]

    # Even if _connect loop calls _sync_ui_state(force_state="THINKING"),
    # asleep wake-word mode keeps the HUD on SLEEPING.
    assert jarvis._sync_ui_state(force_state="THINKING") is True
    assert states == ["SLEEPING", "SLEEPING"]
