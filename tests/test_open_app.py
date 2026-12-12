"""Tests for desktop-first app routing, Windows taskbar search launch, and foreground focus."""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from actions import open_app, web_search
from core import action_loader, appidentity
from providers import schema


def _read_tool_description(rel_path: str) -> str:
    """Extract TOOL['description'] via AST so optional runtime deps (e.g. playwright) aren't needed."""
    src = (Path(__file__).resolve().parent.parent / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "TOOL" for t in node.targets
        ):
            if isinstance(node.value, ast.Dict):
                for key, val in zip(node.value.keys, node.value.values):
                    if isinstance(key, ast.Constant) and key.value == "description":
                        return str(ast.literal_eval(val))
    raise AssertionError(f"TOOL['description'] not found in {rel_path}")


def test_tool_descriptions_prioritize_open_app_over_browser_and_web_search() -> None:
    open_desc = str(open_app.TOOL["description"])
    browser_desc = _read_tool_description("actions/browser_control.py")
    search_desc = str(web_search.TOOL["description"])
    brief = str(open_app.TOOL.get("brief") or "")

    assert "open YouTube Music" in open_desc
    assert "'open YouTube', 'search the web' are all browser_control" not in open_desc
    assert open_app.TOOL.get("tier") == "core"
    assert brief
    assert "call open_app first" in browser_desc
    assert "Never use this to open applications" in search_desc

    stripped = action_loader.strip_meta([open_app.TOOL])
    assert "tier" not in stripped[0]
    assert "brief" not in stripped[0]

    compacted = schema.compact(open_app.TOOL)
    assert compacted["description"] == brief.strip()


def test_launch_windows_uses_desktop_search_for_non_path_apps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(open_app.shutil, "which", lambda _name: None)

    searched: list[str] = []

    def fake_desktop_search(name: str) -> bool:
        searched.append(name)
        return True

    monkeypatch.setattr(open_app, "_desktop_search", fake_desktop_search)

    assert open_app._launch_windows("YouTube Music") is True
    assert searched == ["YouTube Music"]


def test_browser_tab_title_does_not_block_desktop_app_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(open_app, "_SYSTEM", "Windows")
    browser_match = appidentity.Match(
        pid=1234,
        name="chrome.exe",
        score=25,
        is_self=False,
        titles=["YouTube - Google Chrome"],
    )
    monkeypatch.setattr(appidentity, "running", lambda *_a, **_kw: [browser_match])
    monkeypatch.setattr(appidentity, "snapshot", lambda: {1234})

    thread_started = MagicMock()
    monkeypatch.setattr(open_app.threading, "Thread", lambda **_kw: thread_started)

    res = open_app.open_app({"app_name": "YouTube"})
    assert res.startswith("status=started ")
    thread_started.start.assert_called_once()


def test_launch_and_verify_focuses_launched_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(open_app, "_SYSTEM", "Windows")
    monkeypatch.setitem(open_app._LAUNCHERS, "Windows", lambda _name: True)

    launched = appidentity.Match(pid=5678, name="YouTube.exe", score=100, is_self=False)
    monkeypatch.setattr(appidentity, "wait_for_launch", lambda *_a, **_kw: launched)

    focused: list[appidentity.Match] = []

    def fake_focus(m: appidentity.Match) -> bool:
        focused.append(m)
        return True

    monkeypatch.setattr(appidentity, "focus", fake_focus)

    open_app._launch_and_verify(None, "YouTube", "YouTube", {1})
    assert focused == [launched]
