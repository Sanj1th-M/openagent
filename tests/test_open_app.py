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


def test_wait_for_launch_skips_rejected_candidate_and_keeps_polling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = appidentity.Match(
        pid=100,
        name="chrome.exe",
        score=25,
        is_self=False,
        titles=["YouTube - Google Chrome"],
    )
    desktop = appidentity.Match(
        pid=200,
        name="YouTube.exe",
        score=100,
        is_self=False,
    )
    scans = iter([[browser], [browser, desktop]])
    ticks = iter([0.0, 0.1, 0.2, 0.3])
    monkeypatch.setattr(appidentity, "_own_stem", lambda: "")
    monkeypatch.setattr(appidentity, "running", lambda *_a, **_kw: next(scans))
    monkeypatch.setattr(appidentity.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(appidentity.time, "sleep", lambda _delay: None)

    found = appidentity.wait_for_launch(
        "YouTube",
        set(),
        timeout=1.0,
        poll=0.1,
        accept=lambda candidate: candidate.pid != browser.pid,
    )
    assert found == desktop


def test_focus_launched_refreshes_candidates_for_gui_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = appidentity.Match(pid=10, name="spotify.exe", score=100, is_self=False)
    gui = appidentity.Match(pid=11, name="Spotify.exe", score=90, is_self=False)
    scans = iter([[service], [service, gui]])
    ticks = iter([0.0, 0.1, 0.2])
    attempts: list[int] = []
    monkeypatch.setattr(open_app, "_is_browser_tab_false_positive", lambda *_a: False)
    monkeypatch.setattr(appidentity, "_own_stem", lambda: "")
    monkeypatch.setattr(appidentity, "running", lambda *_a, **_kw: next(scans))
    monkeypatch.setattr(open_app.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(open_app.time, "sleep", lambda _delay: None)

    def fake_focus(candidate: appidentity.Match) -> bool:
        attempts.append(candidate.pid)
        return candidate.pid == gui.pid

    monkeypatch.setattr(appidentity, "focus", fake_focus)

    assert open_app._focus_launched(service, "Spotify", set(), timeout=0.5) is True
    assert attempts == [10, 10, 11]


def test_focus_launched_excludes_own_interpreter_helper_but_keeps_self_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = appidentity.Match(pid=10, name="spotify.exe", score=100, is_self=False)
    helper = appidentity.Match(
        pid=11, name="python.exe", score=25, is_self=True, titles=["Spotify"]
    )
    self_app = appidentity.Match(
        pid=12, name="Spotify.exe", score=100, is_self=True, titles=["Spotify"]
    )
    attempts: list[int] = []
    running_kwargs: list[dict[str, object]] = []

    def fake_running(_spoken: str, **kwargs: object) -> list[appidentity.Match]:
        running_kwargs.append(kwargs)
        return [service, helper, self_app]

    monkeypatch.setattr(open_app, "_is_browser_tab_false_positive", lambda *_a: False)
    monkeypatch.setattr(appidentity, "_own_stem", lambda: "python")
    monkeypatch.setattr(appidentity, "running", fake_running)
    monkeypatch.setattr(open_app.time, "sleep", lambda _delay: None)

    def fake_focus(candidate: appidentity.Match) -> bool:
        attempts.append(candidate.pid)
        return candidate.pid == self_app.pid

    monkeypatch.setattr(appidentity, "focus", fake_focus)

    assert open_app._focus_launched(service, "Spotify", set(), timeout=0.2) is True
    assert running_kwargs == [{"include_self": True}]
    assert helper.pid not in attempts
    assert attempts == [10, 12]


def test_launch_and_verify_skips_browser_tab_and_focuses_desktop_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(open_app, "_SYSTEM", "Windows")
    monkeypatch.setitem(open_app._LAUNCHERS, "Windows", lambda _name: True)

    chrome_tab = appidentity.Match(
        pid=100,
        name="chrome.exe",
        score=25,
        is_self=False,
        titles=["YouTube - Google Chrome"],
    )
    desktop = appidentity.Match(
        pid=200,
        name="YouTube.exe",
        score=100,
        is_self=False,
        titles=["YouTube"],
    )
    scan_results = [[chrome_tab], [chrome_tab, desktop]]
    scan_idx = 0

    def fake_running(*_a, **_kw) -> list[appidentity.Match]:
        nonlocal scan_idx
        result = scan_results[min(scan_idx, len(scan_results) - 1)]
        scan_idx += 1
        return result

    tick = 0.0

    def fake_monotonic() -> float:
        nonlocal tick
        tick += 0.1
        return tick

    monkeypatch.setattr(appidentity, "_own_stem", lambda: "")
    monkeypatch.setattr(appidentity, "running", fake_running)
    monkeypatch.setattr(appidentity.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(appidentity.time, "sleep", lambda _delay: None)

    focused: list[int] = []

    def fake_focus(candidate: appidentity.Match) -> bool:
        focused.append(candidate.pid)
        return candidate.pid == desktop.pid

    monkeypatch.setattr(appidentity, "focus", fake_focus)

    player = MagicMock()
    open_app._launch_and_verify(player, "YouTube", "YouTube", {1})
    assert focused == [desktop.pid]
    player.request_say.assert_not_called()


def test_installed_web_app_window_is_accepted_while_ordinary_tab_is_rejected() -> None:
    ordinary_tab = appidentity.Match(
        pid=100,
        name="chrome.exe",
        score=25,
        is_self=False,
        titles=["YouTube - Google Chrome"],
    )
    installed_pwa = appidentity.Match(
        pid=101,
        name="chrome.exe",
        score=25,
        is_self=False,
        titles=["YouTube"],
    )
    edge_pwa = appidentity.Match(
        pid=102,
        name="msedge.exe",
        score=25,
        is_self=False,
        titles=["YouTube Music"],
    )

    assert open_app._is_browser_tab_false_positive("YouTube", ordinary_tab) is True
    assert open_app._is_browser_tab_false_positive("YouTube", installed_pwa) is False
    assert open_app._is_browser_tab_false_positive("YouTube Music", edge_pwa) is False


def test_launch_and_verify_reports_when_focus_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(open_app, "_SYSTEM", "Windows")
    monkeypatch.setitem(open_app._LAUNCHERS, "Windows", lambda _name: True)

    launched = appidentity.Match(pid=5678, name="Spotify.exe", score=100, is_self=False)
    monkeypatch.setattr(appidentity, "wait_for_launch", lambda *_a, **_kw: launched)
    monkeypatch.setattr(open_app, "_focus_launched", lambda *_a, **_kw: False)

    player = MagicMock()
    player.assistant_name.return_value = "Jarvis"
    open_app._launch_and_verify(player, "Spotify", "Spotify", {1})

    player.request_say.assert_called_once()
    spoken_instruction = player.request_say.call_args[0][0]
    assert "foreground window could not be confirmed" in spoken_instruction


def test_launch_and_verify_failure_permits_browser_fallback_for_named_services(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(open_app, "_SYSTEM", "Windows")
    monkeypatch.setitem(open_app._LAUNCHERS, "Windows", lambda _name: False)
    monkeypatch.setattr(appidentity, "wait_for_launch", lambda *_a, **_kw: None)

    player = MagicMock()
    player.assistant_name.return_value = "Jarvis"
    open_app._launch_and_verify(player, "YouTube", "YouTube", {1})

    player.request_say.assert_called_once()
    msg = player.request_say.call_args[0][0]
    assert "status=failed" in msg
    assert "desktop_app_found=false" in msg
    assert "browser_fallback=true" in msg
    assert "browser_control" in msg


def test_linux_browser_fallback_alias_checks_desktop_app_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    desktop_instagram = appidentity.Match(
        pid=42,
        name="instagram",
        score=100,
        is_self=False,
    )
    monkeypatch.setattr(open_app, "_SYSTEM", "Linux")
    monkeypatch.setattr(appidentity, "launcher_name", lambda _spoken: "firefox")
    monkeypatch.setattr(appidentity, "running", lambda *_a, **_kw: [desktop_instagram])
    monkeypatch.setattr(appidentity, "focus", lambda c: c.pid == desktop_instagram.pid)

    result = open_app.open_app({"app_name": "Instagram"})
    assert result.startswith("status=done ")



def test_linux_browser_fallback_alias_does_not_match_running_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    firefox = appidentity.Match(
        pid=41,
        name="firefox",
        score=100,
        is_self=False,
        titles=["Firefox"],
    )
    monkeypatch.setattr(open_app, "_SYSTEM", "Linux")
    monkeypatch.setattr(appidentity, "launcher_name", lambda _spoken: "firefox")
    calls: list[dict[str, object]] = []

    def fake_running(_spoken: str, **kwargs: object) -> list[appidentity.Match]:
        calls.append(kwargs)
        return [firefox] if kwargs.get("include_launcher_alias", True) else []

    monkeypatch.setattr(appidentity, "running", fake_running)
    monkeypatch.setattr(appidentity, "snapshot", lambda: {41})
    captured_args: list[tuple[object, ...]] = []

    class FakeThread:
        def __init__(self, target=None, args=(), **_kw) -> None:
            captured_args.append(args)

        def start(self) -> None:
            pass

    monkeypatch.setattr(open_app.threading, "Thread", FakeThread)

    result = open_app.open_app({"app_name": "Instagram"})
    assert result.startswith("status=started ")
    assert calls == [{"include_self": True, "include_launcher_alias": False}]
    assert captured_args == [(None, "Instagram", "Instagram", {41})]


def test_linux_browser_fallback_alias_attempts_requested_app_launch_not_firefox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(open_app, "_SYSTEM", "Linux")
    monkeypatch.setattr(appidentity, "launcher_name", lambda _spoken: "firefox")
    monkeypatch.setattr(appidentity, "running", lambda *_a, **_kw: [])
    monkeypatch.setattr(appidentity, "snapshot", lambda: set())

    captured_args: list[tuple[object, ...]] = []

    class FakeThread:
        def __init__(self, target=None, args=(), **_kw) -> None:
            captured_args.append(args)

        def start(self) -> None:
            pass

    monkeypatch.setattr(open_app.threading, "Thread", FakeThread)

    result = open_app.open_app({"app_name": "Instagram"})
    assert result.startswith("status=started ")
    assert captured_args == [(None, "Instagram", "Instagram", set())]
