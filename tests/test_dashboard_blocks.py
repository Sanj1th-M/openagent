from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.routines.engine import RoutineEngine
from core.tasks.engine import TaskEngine
from core.tasks.store import new_id
from gui.metrics import _SysMetrics


def _make_bare_metrics() -> _SysMetrics:
    """Create a _SysMetrics instance without starting its background thread."""
    m = _SysMetrics.__new__(_SysMetrics)
    m.cpu = 0.0
    m.mem = 0.0
    m.net = 0.0
    m.gpu = -1.0
    m.tmp = -1.0
    m.uptime = -1.0
    m.procs = -1
    m._lock = threading.Lock()
    m._last_net = SimpleNamespace(bytes_sent=1000, bytes_recv=2000)
    m._last_net_t = time.time() - 2.0
    m._running = False
    m._slow_tick = 0
    m._pynvml = None
    m._pynvml_h = None
    m._pynvml_ok = False
    m._nv_unix = None
    m._wmi_conn = None
    m._wmi_ok = False
    return m


def test_metrics_handles_none_net_io_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    m = _make_bare_metrics()
    monkeypatch.setattr("gui.metrics.psutil.cpu_percent", lambda interval=None: 23.5)
    monkeypatch.setattr("gui.metrics.psutil.virtual_memory", lambda: SimpleNamespace(percent=55.0))
    monkeypatch.setattr("gui.metrics.psutil.net_io_counters", lambda: None)
    monkeypatch.setattr("gui.metrics.psutil.boot_time", lambda: time.time() - 3660.0)
    monkeypatch.setattr("gui.metrics.psutil.pids", lambda: [1, 2, 3])
    monkeypatch.setattr(m, "_get_gpu", lambda: -1.0)
    monkeypatch.setattr(m, "_get_temp", lambda: -1.0)

    m._update()
    snap = m.snapshot()
    assert snap["net"] == 0.0
    assert snap["cpu"] == 23.5
    assert snap["mem"] == 55.0
    assert snap["procs"] == 3
    assert snap["uptime"] >= 3600.0


def test_metrics_clamps_network_counter_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    m = _make_bare_metrics()
    m._last_net = SimpleNamespace(bytes_sent=500_000, bytes_recv=800_000)
    monkeypatch.setattr("gui.metrics.psutil.cpu_percent", lambda interval=None: 10.0)
    monkeypatch.setattr("gui.metrics.psutil.virtual_memory", lambda: SimpleNamespace(percent=40.0))
    monkeypatch.setattr(
        "gui.metrics.psutil.net_io_counters",
        lambda: SimpleNamespace(bytes_sent=100, bytes_recv=200),
    )
    monkeypatch.setattr("gui.metrics.psutil.boot_time", lambda: time.time() - 120.0)
    monkeypatch.setattr("gui.metrics.psutil.pids", lambda: [1])
    monkeypatch.setattr(m, "_get_gpu", lambda: -1.0)
    monkeypatch.setattr(m, "_get_temp", lambda: -1.0)

    m._update()
    assert m.snapshot()["net"] == 0.0


def test_metrics_handles_proc_and_uptime_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    m = _make_bare_metrics()
    monkeypatch.setattr("gui.metrics.psutil.cpu_percent", lambda interval=None: 12.0)
    monkeypatch.setattr("gui.metrics.psutil.virtual_memory", lambda: SimpleNamespace(percent=30.0))
    monkeypatch.setattr("gui.metrics.psutil.net_io_counters", lambda: None)

    def _boom() -> float:
        raise OSError("unavailable")

    monkeypatch.setattr("gui.metrics.psutil.boot_time", _boom)
    monkeypatch.setattr("gui.metrics.psutil.pids", _boom)
    monkeypatch.setattr(m, "_get_gpu", lambda: -1.0)
    monkeypatch.setattr(m, "_get_temp", lambda: -1.0)

    m._update()
    snap = m.snapshot()
    assert snap["uptime"] == -1.0
    assert snap["procs"] == -1
    assert snap["gpu"] == -1.0
    assert snap["tmp"] == -1.0


def test_dashboard_status_identity_and_metrics_render(monkeypatch: pytest.MonkeyPatch) -> None:
    from ui import JarvisUI

    ui = JarvisUI("")
    win = ui._win
    try:
        monkeypatch.setattr("memory.config_manager.get_provider_mode", lambda: "pipeline")
        monkeypatch.setattr("memory.config_manager.get_pipeline", lambda: {"tts": "piper"})
        monkeypatch.setattr(
            "memory.config_manager.get_provider_config",
            lambda pid: {"voice": "en_US-lessac-medium"} if pid == "piper" else {},
        )
        win._refresh_identity_rows()
        assert win._row_engine._value == "LOCAL PIPELINE"
        assert win._row_voice._value == "EN_US-LESSAC-MEDIUM"

        monkeypatch.setattr("memory.config_manager.get_provider_mode", lambda: "gemini")
        monkeypatch.setattr("memory.config_manager.get_voice", lambda: "Puck")
        win._refresh_identity_rows()
        assert win._row_engine._value == "GEMINI LIVE"
        assert win._row_voice._value == "PUCK"

        monkeypatch.setattr(
            "gui.window._metrics.snapshot",
            lambda: {
                "cpu": 42.0,
                "mem": 65.0,
                "net": 0.5,
                "gpu": -1.0,
                "tmp": -1.0,
                "uptime": -1.0,
                "procs": -1,
            },
        )
        win._update_metrics()
        assert win._g_cpu._text == "42%"
        assert win._g_mem._text == "65%"
        assert win._g_gpu._text == "N/A"
        assert win._g_tmp._text == "N/A"
        assert win._row_uptime._value == "--:--"
        assert win._row_proc._value == "--"
        assert win._row_net._value == "512 KB/s"
    finally:
        win.close()
        ui._app.processEvents()


def test_dashboard_tasks_and_routines_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ui import JarvisUI

    ui = JarvisUI("")
    win = ui._win
    try:
        t_eng = TaskEngine(
            tmp_path / "tasks",
            tmp_path / "reports",
            [],
            notify=lambda *a: None,
            max_parallel=1,
            autostart=False,
        )
        monkeypatch.setattr("core.tasks.desktop.engine", lambda: t_eng)

        win._refresh_tasks()
        assert win._tasks_empty.isVisible() is True

        states = ["queued", "scheduled", "running", "waiting_quota", "done", "failed", "cancelled"]
        ids: list[str] = []
        for s in states:
            tid = new_id()
            t_eng.store.create(
                {
                    "id": tid,
                    "title": f"Task {s}",
                    "task": f"Do {s}",
                    "agent": "research",
                    "status": s,
                    "deliver": "silent",
                    "origin": "test",
                    "created_at": time.time(),
                    "not_before": time.time() + 600 if s == "scheduled" else 0,
                    "budget": {"minutes": 10, "rounds": 5},
                    "used": {"seconds": 30, "rounds": 1},
                    "events": [{"kind": "progress", "text": f"ev {s}", "at": time.time()}],
                    "error": "boom" if s == "failed" else "",
                    "result": "ok" if s == "done" else "",
                }
            )
            ids.append(tid)

        win._refresh_tasks()
        assert win._tasks_empty.isVisible() is False
        visible_statuses = [
            task["status"]
            for r in win._task_rows
            if (task := getattr(r, "_task", None)) is not None
        ]
        assert len(visible_statuses) == 6
        assert set(visible_statuses[:4]) == {"queued", "scheduled", "running", "waiting_quota"}

        win._open_task(ids[4])
        win._open_task(ids[5])
        win._open_task("missing-id")

        class DummyHost:
            def ready(self) -> bool:
                return True

            def idle_seconds(self) -> float:
                return 0.0

            def say(self, text: str) -> None:
                pass

            def prompt(self, text: str) -> None:
                pass

            def builtin(self, name: str, options: dict) -> None:
                pass

            def start_task(self, *args: object) -> None:
                pass

            def log(self, text: str) -> None:
                pass

        r_eng = RoutineEngine(tmp_path / "routines.json", DummyHost(), autostart=False)
        r1 = r_eng.add(
            name="Interval check",
            kind="say",
            trigger={
                "type": "time",
                "rule": {"type": "interval", "minutes": 30, "start": "00:00", "end": "23:59"},
            },
            text="hi",
            enabled=True,
        )
        monkeypatch.setattr("core.routines.desktop.engine", lambda: r_eng)

        win._flip_tasks_panel()
        assert win._tasks_stack.currentIndex() == 1
        assert win._panel_switch.text() == "TASKS"
        assert win._routines_empty.isVisible() is False

        win._open_routine(r1["id"])
        win._open_routine("missing-id")
        win._toggle_routine(r1["id"], False)
        r_updated = r_eng.get(r1["id"])
        assert r_updated is not None
        assert r_updated["enabled"] is False

        win._flip_tasks_panel()
        assert win._tasks_stack.currentIndex() == 0
        assert win._panel_switch.text() == "ROUTINES"
    finally:
        win.close()
        ui._app.processEvents()
