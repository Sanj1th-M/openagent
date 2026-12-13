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


def test_audio_devices_prefetch_signals_input_ready_before_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from core import audio_devices

    output_gate = threading.Event()
    output_started = threading.Event()

    def fake_query_kinds(kinds: tuple[str, ...]) -> dict[str, list[str]]:
        if kinds == ("input",):
            return {"input": ["Built-in Mic"], "output": []}
        if kinds == ("output",):
            output_started.set()
            output_gate.wait(timeout=2.0)
            return {"input": [], "output": ["Built-in Speakers"]}
        return {"input": [], "output": []}

    monkeypatch.setattr(audio_devices, "_query_kinds", fake_query_kinds)
    monkeypatch.setattr(audio_devices, "_query", audio_devices._DEFAULT_QUERY)
    monkeypatch.setattr(audio_devices, "_input_capture_active", lambda: False)

    completed = audio_devices.prefetch()
    try:
        input_ready = audio_devices.get_input_ready_event()
        assert input_ready is not None
        assert input_ready.wait(timeout=1.5) is True
        assert output_started.wait(timeout=1.5) is True
        # Input is already ready even while output probing is still blocked.
        assert not completed.is_set()
    finally:
        output_gate.set()
        assert completed.wait(timeout=2.0) is True


def test_sys_metrics_skips_gpu_probe_on_first_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gui import metrics

    m = metrics._SysMetrics.__new__(metrics._SysMetrics)
    m.cpu = 0.0
    m.mem = 0.0
    m.net = 0.0
    m.gpu = -1.0
    m.tmp = -1.0
    m.uptime = -1.0
    m.procs = -1
    m._lock = metrics.threading.Lock()
    m._last_net = None
    m._last_net_t = 0.0
    m._slow_tick = 0

    gpu_calls = 0

    def fake_gpu() -> float:
        nonlocal gpu_calls
        gpu_calls += 1
        return 42.0

    monkeypatch.setattr(m, "_get_gpu", fake_gpu)
    monkeypatch.setattr(m, "_get_temp", lambda: -1.0)

    # First tick must skip GPU/temp probing so window startup is uncontested.
    m._update()
    assert gpu_calls == 0

    # Second tick performs the slow probe.
    m._update()
    assert gpu_calls == 1
    assert m.gpu == 42.0


def test_discover_actions_lazy_ast_loads_module_only_on_run(tmp_path: Path) -> None:
    from core.action_loader import discover_actions

    action_file = tmp_path / "sample_lazy_action.py"
    action_file.write_text(
        '"""Test lazy action."""\n'
        "raise_flag = False\n"
        "def run_sample(parameters: dict) -> str:\n"
        "    return f\"ran:{parameters.get('x', '')}\"\n"
        "TOOL = {\n"
        '    "name": "sample_lazy_action",\n'
        '    "description": "Sample lazy action.",\n'
        '    "parameters": {"type": "OBJECT", "properties": {"x": {"type": "STRING"}}},\n'
        '    "handler": run_sample,\n'
        "}\n",
        encoding="utf-8",
    )

    mod_name = "actions.sample_lazy_action"
    sys.modules.pop(mod_name, None)
    try:
        reg = discover_actions(actions_dir=tmp_path, logger=lambda _m: None)
        assert reg.has("sample_lazy_action")
        assert mod_name not in sys.modules
        decls = reg.get_tool_declarations()
        assert len(decls) == 1
        assert decls[0]["name"] == "sample_lazy_action"

        res = reg.run("sample_lazy_action", {"x": "ok"})
        assert res == "ran:ok"
        assert mod_name in sys.modules
    finally:
        sys.modules.pop(mod_name, None)


def test_take_prewarmed_client_is_one_shot_and_verifies_key_and_version() -> None:
    import main as app_main

    jarvis = app_main.JarvisLive.__new__(app_main.JarvisLive)
    sentinel = object()
    jarvis._prewarmed_client_holder = {"genai_client": ("k1", "v1alpha", sentinel)}

    # Mismatched version or key returns None without consuming? Wait: pop consumes,
    # so test mismatch with separate holder first, then exact match one-shot.
    jarvis2 = app_main.JarvisLive.__new__(app_main.JarvisLive)
    jarvis2._prewarmed_client_holder = {"genai_client": ("k1", "v1alpha", sentinel)}
    assert jarvis2._take_prewarmed_client("k1", "v1beta") is None

    assert jarvis._take_prewarmed_client("k1", "v1alpha") is sentinel
    # Second call (reconnect) must return None so a fresh Client is constructed.
    assert jarvis._take_prewarmed_client("k1", "v1alpha") is None


def test_hud_canvas_throttles_mesh_stepping_while_initialising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PyQt6.QtWidgets import QApplication

    from gui import hud

    app = QApplication.instance() or QApplication([])
    assert app is not None
    canvas = hud.HudCanvas("face.png")
    try:
        canvas._tmr.stop()
        canvas.state = "INITIALISING"
        canvas._paint_tick = 0
        step_calls = 0

        class _FakeAvatar:
            def step(self, *_a: Any, **_kw: Any) -> None:
                nonlocal step_calls
                step_calls += 1

        monkeypatch.setattr(canvas, "_avatar", _FakeAvatar())
        canvas.hud_style = "face"
        monkeypatch.setattr(canvas, "_on_screen", lambda: False)

        for _ in range(15):
            canvas._step()
        # Only 1 of 15 ticks steps the 3D mesh while INITIALISING (~4 Hz).
        assert step_calls == 1

        canvas.state = "LISTENING"
        canvas._step()
        assert step_calls == 2
    finally:
        canvas.close()


def test_pre_connect_audio_buffers_speech_and_skips_silence() -> None:
    import asyncio
    from collections import deque

    import numpy as np

    import main as app_main

    jarvis = app_main.JarvisLive.__new__(app_main.JarvisLive)
    jarvis._wake_enabled = False
    jarvis._awake = True
    jarvis._wake_seq = 1
    jarvis._is_speaking = False
    jarvis._tail_until = 0.0
    jarvis._echo = cast(Any, SimpleNamespace(has_history=False, reset=lambda: None))
    jarvis._ptt_capture_state = (False, False, 0)
    jarvis._phone_active = False
    jarvis._shutdown_requested = False
    jarvis._pre_connect_audio = deque(maxlen=40)
    jarvis.out_queue = None
    jarvis._out_queue_bytes = 0
    jarvis._out_queue_rejected = 0
    jarvis._out_queue_drops = 0
    jarvis._out_queue_dropped_bytes = 0
    jarvis.ui = cast(Any, SimpleNamespace(muted=False, set_audio_level=lambda _v: None))

    loop = SimpleNamespace(is_closed=lambda: False)

    # 1) Room silence alone is buffered but NOT flushed to out_queue.
    silent = np.zeros(1024, dtype=np.int16)
    app_main.JarvisLive._handle_mic_frame(jarvis, silent, loop)  # type: ignore[arg-type]
    assert len(jarvis._pre_connect_audio) == 1

    async def _check_silence_and_speech() -> None:
        jarvis.out_queue = asyncio.Queue(maxsize=200)
        assert jarvis._flush_pre_connect_audio() == 0
        assert jarvis.out_queue.empty()

        # 2) Active speech during CONNECTING IS flushed once out_queue opens.
        jarvis.out_queue = None
        jarvis._pre_connect_audio.clear()
        app_main.JarvisLive._handle_mic_frame(jarvis, silent, loop)  # type: ignore[arg-type]
        loud = np.full(1024, 1500, dtype=np.int16)
        app_main.JarvisLive._handle_mic_frame(jarvis, loud, loop)  # type: ignore[arg-type]
        assert len(jarvis._pre_connect_audio) == 2

        jarvis.out_queue = asyncio.Queue(maxsize=200)
        assert jarvis._flush_pre_connect_audio() == 2
        assert jarvis.out_queue.qsize() == 2

        # 3) Buffered speech is discarded if the user mutes before connect.
        jarvis.out_queue = None
        jarvis._pre_connect_audio.clear()
        jarvis._pre_connect_audio.append((loud.tobytes(), 0.5))
        jarvis.ui.muted = True
        jarvis.out_queue = asyncio.Queue(maxsize=200)
        assert jarvis._flush_pre_connect_audio() == 0
        assert jarvis.out_queue.empty()
        jarvis.ui.muted = False

        # 4) Asleep wake-word mode never flushes buffered audio.
        jarvis.out_queue = None
        jarvis._wake_enabled = True
        jarvis._awake = False
        jarvis._pre_connect_audio.append((loud.tobytes(), 0.5))
        jarvis.out_queue = asyncio.Queue(maxsize=200)
        assert jarvis._flush_pre_connect_audio() == 0
        assert jarvis.out_queue.empty()

    asyncio.run(_check_silence_and_speech())


def test_fast_voice_response_defaults_on_fresh_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memory import config_manager

    monkeypatch.setattr(config_manager, "load_api_keys", lambda: {})
    assert config_manager.get_proactive_audio_enabled() is False
    turn = config_manager.get_turn_tuning()
    assert turn["enabled"] is True
    assert turn["silence_ms"] == 550
    assert turn["end_sensitivity"] == "high"

    # Proactive audio keeps shorter turn tuning off unless explicitly opted in.
    monkeypatch.setattr(
        config_manager, "load_api_keys", lambda: {"proactive_audio": True}
    )
    assert config_manager.get_turn_tuning()["enabled"] is False

    monkeypatch.setattr(
        config_manager,
        "load_api_keys",
        lambda: {"proactive_audio": True, "turn_tuning": {"enabled": True}},
    )
    assert config_manager.get_turn_tuning()["enabled"] is True

    monkeypatch.setattr(
        config_manager,
        "load_api_keys",
        lambda: {"proactive_audio": False, "turn_tuning": {"enabled": False}},
    )
    assert config_manager.get_turn_tuning()["enabled"] is False


def test_attach_background_services_is_deferred_and_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import main as app_main

    jarvis = app_main.JarvisLive.__new__(app_main.JarvisLive)
    jarvis.ui = cast(Any, SimpleNamespace(write_log=lambda _m: None))
    jarvis._wake_enabled = False
    jarvis._last_user_speech = 0.0
    jarvis._routines = None
    jarvis._services_attached = False
    jarvis._env_diag = {}
    jarvis._rlog = cast(Any, SimpleNamespace(warning=lambda _m: None))

    def _ready() -> bool:
        return True

    def _say(_t: str) -> None:
        return None

    def _builtin(_n: str, _a: Any = None) -> str:
        return ""

    monkeypatch.setattr(jarvis, "_routine_ready", _ready)
    monkeypatch.setattr(jarvis, "_routine_say", _say)
    monkeypatch.setattr(jarvis, "plugin_say", _say)
    monkeypatch.setattr(jarvis, "_routine_builtin", _builtin)

    calls = {"tasks": 0, "routines": 0}
    sentinel_routines = object()

    from core.routines import desktop as routines_desktop
    from core.tasks import desktop as tasks_desktop

    def _fake_tasks_attach(_ui: Any) -> None:
        calls["tasks"] += 1

    def _fake_routines_attach(_host: Any) -> object:
        calls["routines"] += 1
        return sentinel_routines

    monkeypatch.setattr(tasks_desktop, "attach", _fake_tasks_attach)
    monkeypatch.setattr(routines_desktop, "attach", _fake_routines_attach)
    monkeypatch.setattr(
        app_main.runtime_log,
        "check_python_environment",
        lambda **_kw: {"wake_ready": True, "warning": ""},
    )

    jarvis._attach_background_services()
    assert calls == {"tasks": 1, "routines": 1}
    assert jarvis._routines is sentinel_routines
    assert jarvis._services_attached is True

    # Calling a second time is a no-op.
    jarvis._attach_background_services()
    assert calls == {"tasks": 1, "routines": 1}
