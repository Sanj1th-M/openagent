from __future__ import annotations

import os
import shlex
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from core import runtime_log


def _make_venv(root: Path, *, windows: bool = True, with_pythonw: bool = True) -> dict[str, Path]:
    if windows:
        scripts = root / ".venv" / "Scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        py = scripts / "python.exe"
        py.write_text("", encoding="utf-8")
        out = {"python": py}
        if with_pythonw:
            pyw = scripts / "pythonw.exe"
            pyw.write_text("", encoding="utf-8")
            out["pythonw"] = pyw
        return out
    bin_dir = root / ".venv" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    py = bin_dir / "python"
    py.write_text("", encoding="utf-8")
    return {"python": py}


def test_resolve_project_python_prefers_project_venv_over_system_and_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_log.platform, "system", lambda: "Windows")
    project_dir = tmp_path / "OpenAgent With Spaces"
    other_cwd = tmp_path / "Unrelated Working Dir"
    other_cwd.mkdir(parents=True)
    exes = _make_venv(project_dir, windows=True, with_pythonw=True)
    monkeypatch.chdir(other_cwd)

    system_py = str(tmp_path / "System Python" / "python.exe")
    assert runtime_log.resolve_project_python(
        windowless=False, project_root=project_dir, executable=system_py
    ) == str(exes["python"])
    assert runtime_log.resolve_project_python(
        windowless=True, project_root=project_dir, executable=system_py
    ) == str(exes["pythonw"])


def test_find_project_venv_python_uses_only_current_platform_layout(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "mixed checkout"
    windows = _make_venv(project_dir, windows=True, with_pythonw=True)
    linux = project_dir / ".venv" / "bin" / "python"
    linux.parent.mkdir(parents=True)
    linux.write_text("", encoding="utf-8")

    with patch.object(runtime_log.platform, "system", return_value="Linux"):
        assert runtime_log.find_project_venv_python(project_dir) == linux
        assert runtime_log.find_project_venv_python(project_dir, windowless=True) == linux

    with patch.object(runtime_log.platform, "system", return_value="Windows"):
        assert runtime_log.find_project_venv_python(project_dir) == windows["python"]
        assert (
            runtime_log.find_project_venv_python(project_dir, windowless=True) == windows["pythonw"]
        )


def test_resolve_project_python_switches_pythonw_and_python_when_inside_venv(
    tmp_path: Path,
) -> None:
    project_dir = tmp_path / "Mark LVII"
    exes = _make_venv(project_dir, windows=True, with_pythonw=True)

    assert runtime_log.resolve_project_python(
        windowless=False, project_root=project_dir, executable=str(exes["pythonw"])
    ) == str(exes["python"])
    assert runtime_log.resolve_project_python(
        windowless=True, project_root=project_dir, executable=str(exes["python"])
    ) == str(exes["pythonw"])


def test_check_python_environment_rejects_substring_and_foreign_venv_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_log.platform, "system", lambda: "Windows")
    project_dir = tmp_path / "project"
    exes = _make_venv(project_dir, windows=True, with_pythonw=False)

    # Path contains "venv" as a substring inside a folder name ("sevenventures"), not a venv.
    tricky_sys = str(tmp_path / "sevenventures" / "python.exe")
    diag_tricky = runtime_log.check_python_environment(
        wake_enabled=False, project_root=project_dir, executable=tricky_sys
    )
    assert diag_tricky["in_venv"] is False
    assert diag_tricky["warning"] is not None
    assert str(exes["python"]) in diag_tricky["warning"]

    # Foreign venv should also be flagged when the project's own .venv exists.
    foreign_venv = str(tmp_path / "other_project" / ".venv" / "Scripts" / "python.exe")
    diag_foreign = runtime_log.check_python_environment(
        wake_enabled=False, project_root=project_dir, executable=foreign_venv
    )
    assert diag_foreign["in_venv"] is False
    assert diag_foreign["warning"] is not None
    assert str(exes["python"]) in diag_foreign["warning"]


def test_is_interpreter_in_project_venv_handles_posix_symlinked_python(tmp_path: Path) -> None:
    project_dir = tmp_path / "posix proj"
    bin_dir = project_dir / ".venv" / "bin"
    bin_dir.mkdir(parents=True)
    real_sys = tmp_path / "usr" / "bin" / "python3.12"
    real_sys.parent.mkdir(parents=True)
    real_sys.write_text("", encoding="utf-8")
    venv_link = bin_dir / "python"
    try:
        venv_link.symlink_to(real_sys)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks require elevated privileges on this OS configuration")

    assert runtime_log.is_interpreter_in_project_venv(str(venv_link), project_dir) is True
    assert runtime_log.resolve_project_python(
        windowless=False, project_root=project_dir, executable=str(venv_link)
    ) == str(venv_link)


def test_main_ensure_project_python_reexecs_into_venv_without_silent_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import main as app_main

    monkeypatch.setattr(runtime_log.platform, "system", lambda: "Windows")
    project_dir = tmp_path / "openagent app"
    exes = _make_venv(project_dir, windows=True, with_pythonw=True)
    system_py = str(tmp_path / "System312" / "python.exe")

    monkeypatch.delenv("OPENAGENT_VENV_REEXEC", raising=False)
    monkeypatch.delenv("OPENAGENT_SKIP_VENV_REEXEC", raising=False)

    launched: dict[str, object] = {}

    class _FakeProc:
        def __init__(self, cmd: list[str], env: dict[str, str] | None = None) -> None:
            launched["cmd"] = cmd
            launched["env"] = env

        def wait(self) -> int:
            return 0

    with patch.object(app_main, "_OrigPopen", _FakeProc, create=True):
        rc = app_main._ensure_project_python(
            ["--flag", "val with space"],
            project_root=project_dir,
            executable=system_py,
        )
    assert rc == 0
    assert launched["cmd"] == [
        str(exes["python"]),
        str(Path(app_main.__file__).resolve()),
        "--flag",
        "val with space",
    ]
    env = launched["env"]
    assert isinstance(env, dict)
    assert env["OPENAGENT_VENV_REEXEC"] == "1"
    assert env["VIRTUAL_ENV"] == str(project_dir / ".venv")

    # If launching the .venv interpreter fails, it must fail explicitly rather than falling back.
    class _FailingProc:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise OSError("missing binary")

    with patch.object(app_main, "_OrigPopen", _FailingProc, create=True):
        rc_fail = app_main._ensure_project_python(
            [], project_root=project_dir, executable=system_py
        )
    assert rc_fail == 1

    # Already inside .venv -> no re-exec.
    assert (
        app_main._ensure_project_python(
            [], project_root=project_dir, executable=str(exes["python"])
        )
        is None
    )

    # Loop guard -> no re-exec.
    monkeypatch.setenv("OPENAGENT_VENV_REEXEC", "1")
    assert (
        app_main._ensure_project_python([], project_root=project_dir, executable=system_py) is None
    )


def test_file_processor_and_code_helper_use_resolved_project_python(tmp_path: Path) -> None:
    from actions import code_helper, file_processor

    script = tmp_path / "dir with spaces" / "hello script.py"
    script.parent.mkdir(parents=True)
    script.write_text("print('ok')\n", encoding="utf-8")

    expected_py = str(tmp_path / "proj dir" / ".venv" / "Scripts" / "python.exe")
    seen_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    with (
        patch.object(
            file_processor.runtime_log, "resolve_project_python", return_value=expected_py
        ),
        patch.object(file_processor.subprocess, "run", side_effect=_fake_run),
    ):
        out = file_processor._process_code(script, "run", {})
    assert "ok" in out
    assert seen_cmds[-1] == [expected_py, str(script)]

    with (
        patch.object(code_helper.runtime_log, "resolve_project_python", return_value=expected_py),
        patch.object(code_helper.subprocess, "run", side_effect=_fake_run),
    ):
        out2 = code_helper._run_file(script, ["--arg", "one two"], timeout=10)
    assert "ok" in out2
    assert seen_cmds[-1] == [expected_py, str(script), "--arg", "one two"]


def test_dev_agent_uses_project_python_and_preserves_spaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from actions import dev_agent

    monkeypatch.setattr(runtime_log.platform, "system", lambda: "Windows")
    proj = tmp_path / "my app"
    exes = _make_venv(proj, windows=True, with_pythonw=False)
    seen_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="done", stderr="")

    with patch.object(dev_agent.subprocess, "run", side_effect=_fake_run):
        res = dev_agent._run_project('python "script with spaces.py" --name "Alice Bob"', proj)
    assert "done" in res
    assert seen_cmds[0][0] == str(exes["python"])
    assert seen_cmds[0][1:] == ["script with spaces.py", "--name", "Alice Bob"]


def test_reminder_and_game_updater_schedulers_use_resolved_python_with_spaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from actions import game_updater, reminder

    py_console = str(tmp_path / "Program Files" / "Open Agent" / ".venv" / "Scripts" / "python.exe")
    py_windowless = str(
        tmp_path / "Program Files" / "Open Agent" / ".venv" / "Scripts" / "pythonw.exe"
    )

    monkeypatch.setattr(reminder, "_scripts_dir", lambda: tmp_path / "reminders dir")
    (tmp_path / "reminders dir").mkdir(parents=True)
    script_path = tmp_path / "reminders dir" / "task_1.py"
    script_path.write_text("print('hi')\n", encoding="utf-8")

    captured_xml: list[str] = []

    def _fake_schtasks(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "/XML" in cmd:
            xml_file = Path(cmd[cmd.index("/XML") + 1])
            captured_xml.append(xml_file.read_text(encoding="utf-16"))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with (
        patch.object(reminder.runtime_log, "resolve_project_python", return_value=py_windowless),
        patch.object(reminder.subprocess, "run", side_effect=_fake_schtasks),
    ):
        task = reminder._schedule_windows(datetime(2026, 12, 1, 9, 30), "task_1", script_path, "hi")
    assert task == "task_1"
    assert f"<Command>{py_windowless}</Command>" in captured_xml[0]
    assert f'<Arguments>"{script_path}"</Arguments>' in captured_xml[0]

    linux_cmds: list[tuple[list[str], str | None]] = []

    def _fake_linux_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        inp = kwargs.get("input")
        linux_cmds.append((cmd, inp if isinstance(inp, str) else None))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with (
        patch.object(reminder.runtime_log, "resolve_project_python", return_value=py_console),
        patch.object(
            reminder.shutil,
            "which",
            side_effect=lambda name: "/usr/bin/at" if name == "at" else None,
        ),
        patch.object(reminder.subprocess, "run", side_effect=_fake_linux_run),
    ):
        task_at = reminder._schedule_linux(datetime(2026, 12, 1, 9, 30), "task_1", script_path)
    assert task_at == "task_1"
    assert linux_cmds[0][0][0] == "at"
    assert linux_cmds[0][1] is not None
    assert f"{shlex.quote(py_console)} {shlex.quote(str(script_path))}" in linux_cmds[0][1]

    # game_updater Windows schtasks & Linux cron
    gu_cmds: list[tuple[list[str], str | None]] = []

    def _fake_gu_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        inp = kwargs.get("input")
        gu_cmds.append((cmd, inp if isinstance(inp, str) else None))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with (
        patch.object(
            game_updater.runtime_log, "resolve_project_python", return_value=py_windowless
        ),
        patch.object(game_updater.subprocess, "run", side_effect=_fake_gu_run),
    ):
        msg = game_updater._schedule_windows(3, 15)
    assert "scheduled" in msg.lower()
    create_cmd = [c for c, _ in gu_cmds if "/Create" in c][0]
    tr_val = create_cmd[create_cmd.index("/TR") + 1]
    assert tr_val.startswith(f'"{py_windowless}" "')

    gu_cmds.clear()
    with (
        patch.object(game_updater.runtime_log, "resolve_project_python", return_value=py_console),
        patch.object(game_updater.subprocess, "run", side_effect=_fake_gu_run),
    ):
        msg_linux = game_updater._schedule_linux(3, 15)
    assert "cron" in msg_linux.lower()
    cron_input = gu_cmds[-1][1] or ""
    assert shlex.quote(py_console) in cron_input


def test_gui_shortcut_and_autostart_use_resolved_python_and_quote_spaces(tmp_path: Path) -> None:
    pytest.importorskip("PyQt6")
    from gui import window as gui_window

    py_console = str(tmp_path / "Dir With Spaces" / ".venv" / "bin" / "python")
    py_win = str(tmp_path / "Dir With Spaces" / ".venv" / "Scripts" / "pythonw.exe")
    desktop_dir = tmp_path / "Desktop"
    desktop_dir.mkdir()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "openagent.ico").write_bytes(b"ICO")

    captured_lnk: list[tuple[object, ...]] = []
    dummy: Any = SimpleNamespace(
        _assistant_name="Jarvis",
        _get_desktop_dir=lambda: desktop_dir,
        _build_jarvis_icon=lambda _p: False,
        _check_autostart=lambda: False,
        _update_autostart_btn=lambda _enabled: None,
        _log=SimpleNamespace(append_log=lambda _msg: None),
        _create_lnk_windows=lambda *args: captured_lnk.append(args),
    )

    with (
        patch.object(gui_window, "CONFIG_DIR", config_dir),
        patch.object(gui_window.platform, "system", return_value="Windows"),
        patch.object(
            gui_window.runtime_log,
            "resolve_project_python",
            side_effect=lambda windowless=False, **kw: py_win if windowless else py_console,
        ),
    ):
        gui_window.MainWindow._create_desktop_shortcut(dummy)
    assert len(captured_lnk) == 1
    assert captured_lnk[0][1] == py_win

    # Linux .desktop shortcut quotes paths with spaces
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    with (
        patch.object(gui_window, "CONFIG_DIR", config_dir),
        patch.object(gui_window.platform, "system", return_value="Linux"),
        patch.object(gui_window.runtime_log, "resolve_project_python", return_value=py_console),
    ):
        gui_window.MainWindow._create_desktop_shortcut(dummy)
    desktop_entry = (desktop_dir / "openagent.desktop").read_text(encoding="utf-8")
    assert f'Exec="{py_console}" "' in desktop_entry

    # Linux autostart quotes paths with spaces
    with (
        patch.object(gui_window, "_OS", "Linux"),
        patch.object(gui_window.Path, "home", return_value=home_dir),
        patch.object(gui_window.runtime_log, "resolve_project_python", return_value=py_console),
    ):
        gui_window.MainWindow._toggle_autostart(dummy)
    autostart_entry = (home_dir / ".config" / "autostart" / "jarvis.desktop").read_text(
        encoding="utf-8"
    )
    assert f'Exec="{py_console}" "' in autostart_entry

    # Ensure os.environ wasn't mutated unexpectedly
    assert "OPENAGENT_VENV_REEXEC" not in os.environ


def test_dev_agent_command_parser_rejects_blank_input_and_trims_leading_whitespace() -> None:
    from actions import dev_agent

    for command in ("", " ", "\t", '""', "''"):
        assert dev_agent._split_command_args(command) == []

    assert dev_agent._split_command_args('  python main.py --name "Alice Bob"  ') == [
        "python",
        "main.py",
        "--name",
        "Alice Bob",
    ]
