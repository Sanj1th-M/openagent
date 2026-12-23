"""Regression tests for Antigravity App vs IDE resolution and desktop launch guards."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from actions import open_app
from core import appidentity


def _make_fake_programs(tmp_path: Path) -> tuple[Path, Path, Path]:
    local_app_data = tmp_path / "Local"
    programs = local_app_data / "Programs"
    app_dir = programs / "Antigravity"
    ide_dir = programs / "Antigravity IDE"
    app_dir.mkdir(parents=True)
    ide_dir.mkdir(parents=True)
    app_exe = app_dir / "Antigravity.exe"
    ide_exe = ide_dir / "Antigravity.exe"
    (app_dir / "Uninstall Antigravity.exe").write_bytes(b"")
    app_exe.write_bytes(b"")
    ide_exe.write_bytes(b"")
    return local_app_data, app_exe, ide_exe


def test_appidentity_aliases_distinguish_antigravity_app_and_ide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(appidentity, "_OS", "Windows")
    assert appidentity.launcher_name("antigravity") == "Antigravity"
    assert appidentity.launcher_name("anti gravity") == "Antigravity"
    assert appidentity.launcher_name("antigravity app") == "Antigravity"
    assert appidentity.launcher_name("antigravity ide") == "Antigravity IDE"


def test_resolve_windows_installed_exe_picks_app_over_ide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_app_data, app_exe, ide_exe = _make_fake_programs(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))

    assert open_app._resolve_windows_installed_exe("Antigravity") == str(app_exe.resolve())
    assert open_app._resolve_windows_installed_exe("antigravity") == str(app_exe.resolve())
    assert open_app._resolve_windows_installed_exe("Antigravity IDE") == str(ide_exe.resolve())
    assert open_app._resolve_windows_installed_exe("../outside") is None


def test_launch_windows_prefers_installed_exe_and_skips_cmd_shim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_app_data, app_exe, _ide_exe = _make_fake_programs(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))

    calls: list[tuple[list[str], dict[str, object]]] = []
    monkeypatch.setattr(
        open_app.subprocess,
        "Popen",
        lambda argv, **kw: calls.append((argv, kw)),
    )
    monkeypatch.setattr(
        open_app.shutil,
        "which",
        lambda _name: r"C:\Users\demo\AppData\Local\Programs\Antigravity IDE\bin\antigravity.CMD",
    )

    assert open_app._launch_windows("Antigravity") is True
    assert len(calls) == 1
    assert calls[0][0] == [str(app_exe.resolve())]
    assert calls[0][1]["stdin"] is open_app.subprocess.DEVNULL
    assert calls[0][1]["stdout"] is open_app.subprocess.DEVNULL
    assert calls[0][1]["stderr"] is open_app.subprocess.DEVNULL


def test_launch_windows_path_exe_redirects_all_stdio_to_devnull(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(open_app, "_resolve_windows_installed_exe", lambda _name: None)
    monkeypatch.setattr(
        open_app.shutil,
        "which",
        lambda _name: r"C:\Tools\demo.exe",
    )
    calls: list[tuple[list[str], dict[str, object]]] = []
    monkeypatch.setattr(
        open_app.subprocess,
        "Popen",
        lambda argv, **kw: calls.append((argv, kw)),
    )

    assert open_app._launch_windows("demo") is True
    assert len(calls) == 1
    assert calls[0][0] == [r"C:\Tools\demo.exe"]
    assert calls[0][1]["stdin"] is open_app.subprocess.DEVNULL
    assert calls[0][1]["stdout"] is open_app.subprocess.DEVNULL
    assert calls[0][1]["stderr"] is open_app.subprocess.DEVNULL


def test_launch_windows_skips_path_cmd_shim_when_no_installed_exe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(open_app, "_resolve_windows_installed_exe", lambda _name: None)
    monkeypatch.setattr(
        open_app.shutil,
        "which",
        lambda _name: r"C:\Users\demo\AppData\Local\Programs\Antigravity IDE\bin\antigravity.CMD",
    )
    popen = MagicMock()
    monkeypatch.setattr(open_app.subprocess, "Popen", popen)
    searched: list[str] = []

    def fake_search(name: str) -> bool:
        searched.append(name)
        return True

    monkeypatch.setattr(open_app, "_desktop_search", fake_search)

    assert open_app._launch_windows("Antigravity") is True
    popen.assert_not_called()
    assert searched == ["Antigravity"]


def test_open_app_focuses_exact_matching_exe_when_app_and_ide_both_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_app_data, app_exe, ide_exe = _make_fake_programs(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setattr(open_app, "_SYSTEM", "Windows")

    ide_match = appidentity.Match(
        pid=100,
        name="Antigravity.exe",
        score=105,
        is_self=False,
        titles=["IDE"],
        exe=str(ide_exe.resolve()),
    )
    app_match = appidentity.Match(
        pid=200,
        name="Antigravity.exe",
        score=105,
        is_self=False,
        titles=["App"],
        exe=str(app_exe.resolve()),
    )
    monkeypatch.setattr(appidentity, "running", lambda *_a, **_kw: [ide_match, app_match])
    focused: list[int] = []

    def fake_focus(match: appidentity.Match) -> bool:
        focused.append(match.pid)
        return True

    monkeypatch.setattr(appidentity, "focus", fake_focus)

    res = open_app.open_app({"app_name": "antigravity"})
    assert res.startswith("status=done ")
    assert focused == [200]


def test_open_app_ide_does_not_focus_running_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_app_data, app_exe, ide_exe = _make_fake_programs(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setattr(open_app, "_SYSTEM", "Windows")
    monkeypatch.setattr(appidentity, "_OS", "Windows")

    app_match = appidentity.Match(
        pid=200,
        name="Antigravity.exe",
        score=105,
        is_self=False,
        titles=["App"],
        exe=str(app_exe.resolve()),
    )
    monkeypatch.setattr(appidentity, "running", lambda *_a, **_kw: [app_match])
    monkeypatch.setattr(appidentity, "snapshot", lambda: {200})

    captured: list[tuple[object, ...]] = []

    class FakeThread:
        def __init__(self, target=None, args=(), **_kw) -> None:
            captured.append(args)

        def start(self) -> None:
            pass

    monkeypatch.setattr(open_app.threading, "Thread", FakeThread)

    res = open_app.open_app({"app_name": "antigravity ide"})
    assert res.startswith("status=started ")
    assert len(captured) == 1
    assert captured[0][2] == "Antigravity IDE"
    assert captured[0][4] == str(ide_exe.resolve())


def test_launch_and_verify_installed_exe_failure_forbids_browser_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(open_app, "_SYSTEM", "Windows")
    monkeypatch.setattr(open_app, "_launch_windows", lambda *_a, **_kw: False)
    monkeypatch.setattr(appidentity, "wait_for_launch", lambda *_a, **_kw: None)

    player = MagicMock()
    player.assistant_name.return_value = "Jarvis"
    open_app._launch_and_verify(
        player,
        "Antigravity",
        "Antigravity",
        {1},
        expected_exe=r"C:\Users\demo\AppData\Local\Programs\Antigravity\Antigravity.exe",
    )

    player.request_say.assert_called_once()
    msg = player.request_say.call_args[0][0]
    assert "status=failed" in msg
    assert "desktop_app_found=true" in msg
    assert "browser_fallback=false" in msg
    assert "Do NOT call browser_control" in msg
