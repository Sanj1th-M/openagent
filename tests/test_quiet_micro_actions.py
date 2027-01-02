"""Tests for tiered silent micro-actions across Gemini Live, MCP, and pipeline engines."""

from __future__ import annotations

import asyncio
import types
from pathlib import Path
from typing import Any

import pytest

from actions import computer_settings
from core import outcome
from core.mcp import MCPManager
from core.mcp.schema import QUIET_CHROME_MCP_TOOLS, build_declaration
from memory import config_manager
from providers import schema as provider_schema
from providers.engine_pipeline import PipelineEngine


class _FakeActionRegistry:
    def __init__(self, result: str) -> None:
        self._result = result

    def has(self, name: str) -> bool:
        return name == "computer_settings"

    def run(self, _name: str, _args: dict[str, Any], _ctx: dict[str, Any]) -> str:
        return self._result

    def scheduling(self, _name: str) -> str | None:
        return None


class _FakePluginRegistry:
    def has(self, _name: str) -> bool:
        return False

    def scheduling(self, _name: str) -> str | None:
        return None


class _FakeMCPForMain:
    def __init__(self, result: str, quiet: bool = True) -> None:
        self._result = result
        self._quiet = quiet

    def disabled_builtin_tools(self) -> frozenset[str]:
        return frozenset()

    def has(self, name: str) -> bool:
        return name.startswith("mcp__") or name == "mcp_call_tool"

    def is_quiet_tool(self, name: str, args: dict[str, Any] | None = None) -> bool:
        del name, args
        return self._quiet

    def run(self, _name: str, _args: dict[str, Any], *, player: Any = None) -> str:
        del player
        return self._result


def _make_stub_live(
    *,
    action_result: str = "",
    mcp_mgr: Any = None,
) -> Any:
    import main as main_mod

    live: Any = object.__new__(main_mod.JarvisLive)
    live._action_registry = _FakeActionRegistry(action_result)
    live._plugin_registry = _FakePluginRegistry()
    live._mcp_manager = mcp_mgr
    live.ui = types.SimpleNamespace(current_file=None)
    live.speak = lambda *_a, **_k: None
    live.speak_error = lambda *_a, **_k: None
    return live


def test_config_manager_quiet_micro_actions_default_and_toggle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config_manager, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config_manager, "CONFIG_FILE", tmp_path / "api_keys.json")

    assert config_manager.get_quiet_micro_actions() is True
    config_manager.save_quiet_micro_actions(False)
    assert config_manager.get_quiet_micro_actions() is False
    config_manager.save_quiet_micro_actions(True)
    assert config_manager.get_quiet_micro_actions() is True


def test_tool_declarations_mark_quiet_tools_non_blocking_and_strip_for_other_dialects() -> None:
    assert computer_settings.TOOL.get("behavior") == "NON_BLOCKING"

    decl_click = build_declaration(
        declared_name="mcp__chrome_devtools__click",
        server_id="chrome-devtools",
        description="Click element",
        input_schema={"type": "object", "properties": {"uid": {"type": "string"}}},
        annotations={},
        behavior="NON_BLOCKING",
    )
    assert decl_click["behavior"] == "NON_BLOCKING"
    oa = provider_schema.to_openai([decl_click])
    assert "behavior" not in oa[0]["function"]


def test_is_silent_micro_action_tiered_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("main.get_quiet_micro_actions", lambda: True)
    live = _make_stub_live()

    # Quiet repeatable computer_settings actions stay silent on verified success.
    for act in ("scroll_down", "scroll_up", "volume_up", "mute", "media_next", "press_key"):
        res = outcome.done("computer_settings", wanted=act)
        assert live._is_silent_micro_action("computer_settings", {"action": act}, res) is True

    # Larger state changes and confirmations always speak.
    for act in ("close_window", "new_tab", "close_tab", "screenshot", "shutdown", "restart"):
        res = outcome.done("computer_settings", wanted=act)
        assert live._is_silent_micro_action("computer_settings", {"action": act}, res) is False

    # Failures, unverified outcomes, doubts, and confirmation banners always speak.
    assert (
        live._is_silent_micro_action(
            "computer_settings",
            {"action": "scroll_down"},
            outcome.failed("computer_settings", "boom", wanted="scroll_down"),
        )
        is False
    )
    assert (
        live._is_silent_micro_action(
            "computer_settings",
            {"action": "volume_up"},
            outcome.unverified("computer_settings", "unchanged", wanted="volume_up"),
        )
        is False
    )
    assert (
        live._is_silent_micro_action(
            "computer_settings",
            {"action": "brightness_set"},
            outcome.ask("computer_settings", "what level?", wanted="brightness_set"),
        )
        is False
    )
    assert (
        live._is_silent_micro_action(
            "computer_settings",
            {"action": "scroll_down"},
            "[CONFIRMATION_PENDING] confirm please",
        )
        is False
    )

    # Disabling quiet_micro_actions forces spoken replies again.
    monkeypatch.setattr("main.get_quiet_micro_actions", lambda: False)
    assert (
        live._is_silent_micro_action(
            "computer_settings",
            {"action": "scroll_down"},
            outcome.done("computer_settings", wanted="scroll_down"),
        )
        is False
    )


def test_execute_tool_body_sets_silent_and_when_idle_scheduling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("main.get_quiet_micro_actions", lambda: True)
    monkeypatch.setattr("main._ag_voice.is_active", lambda: False)

    fc = types.SimpleNamespace(id="c1", name="computer_settings", args={"action": "scroll_down"})
    live_quiet = _make_stub_live(
        action_result=outcome.done("computer_settings", wanted="scroll_down", notches=5)
    )
    fr_quiet, status_quiet = asyncio.run(
        live_quiet._execute_tool_body(fc, "computer_settings", {"action": "scroll_down"})
    )
    assert status_quiet == "ok"
    assert str(fr_quiet.scheduling).endswith("SILENT")
    assert fr_quiet.response is not None and fr_quiet.response.get("silent") is True

    # Failure on the same micro-action must NOT be silent.
    live_fail = _make_stub_live(
        action_result=outcome.failed("computer_settings", "focus lost", wanted="scroll_down")
    )
    fr_fail, status_fail = asyncio.run(
        live_fail._execute_tool_body(fc, "computer_settings", {"action": "scroll_down"})
    )
    assert status_fail == "failed"
    assert str(fr_fail.scheduling).endswith("WHEN_IDLE")
    assert fr_fail.response is not None and fr_fail.response.get("silent") is not True

    # Quiet chrome-devtools MCP success is silent; non-quiet MCP stays normal.
    fc_mcp = types.SimpleNamespace(id="c2", name="mcp__chrome_devtools__click", args={"uid": "1"})
    live_mcp_quiet = _make_stub_live(
        mcp_mgr=_FakeMCPForMain(
            outcome.done("mcp:chrome-devtools.click", server="chrome-devtools", tool="click"),
            quiet=True,
        )
    )
    fr_mcp, _ = asyncio.run(live_mcp_quiet._execute_tool_body(fc_mcp, fc_mcp.name, fc_mcp.args))
    assert str(fr_mcp.scheduling).endswith("SILENT")
    assert fr_mcp.response is not None and fr_mcp.response.get("silent") is True

    fc_nav = types.SimpleNamespace(id="c3", name="mcp__chrome_devtools__navigate_page", args={})
    live_mcp_loud = _make_stub_live(
        mcp_mgr=_FakeMCPForMain(
            outcome.done(
                "mcp:chrome-devtools.navigate_page",
                server="chrome-devtools",
                tool="navigate_page",
            ),
            quiet=False,
        )
    )
    fr_nav, _ = asyncio.run(live_mcp_loud._execute_tool_body(fc_nav, fc_nav.name, fc_nav.args))
    assert fr_nav.response is not None and fr_nav.response.get("silent") is not True


def test_mcp_manager_is_quiet_tool_supports_direct_and_meta_calls() -> None:
    mgr = MCPManager(
        config_loader=lambda: {
            "my-chrome": {"preset": "chrome-devtools", "enabled": True},
            "github": {"preset": "github", "enabled": False},
        },
        settings_loader=lambda: {"max_direct_tools": 80, "max_output_chars": 1000},
        pins_loader=lambda: {},
        pin_saver=lambda _s, _t, _d: None,
        server_enabled_saver=lambda _s, _e: None,
    )
    try:
        assert "click" in QUIET_CHROME_MCP_TOOLS
        assert mgr.is_quiet_tool("mcp_call_tool", {"server": "my-chrome", "tool": "click"}) is True
        assert (
            mgr.is_quiet_tool("mcp_call_tool", {"server": "my-chrome", "tool": "navigate_page"})
            is False
        )
        assert mgr.is_quiet_tool("mcp_call_tool", {"server": "github", "tool": "click"}) is False
    finally:
        mgr.shutdown()


def test_engine_pipeline_continues_after_silent_micro_action() -> None:
    gen_calls = 0

    def _make_session() -> Any:
        nonlocal gen_calls
        s: Any = object.__new__(PipelineEngine)
        s._closed = False
        s._timing = {}
        s._awaiting = {"1": "computer_settings"}
        s._pending_sigs = {}
        s._done_calls = {}
        s._history = []

        def _fake_gen() -> None:
            nonlocal gen_calls
            gen_calls += 1

        s._start_generation = _fake_gen
        s._tick = lambda *_a, **_k: None
        return s

    s1 = _make_session()
    fr_silent = types.SimpleNamespace(
        id="1", name="computer_settings", response={"result": "status=done", "silent": True}
    )
    asyncio.run(s1.send_tool_response(function_responses=[fr_silent]))
    # Silence suppresses speech, not the next model generation.
    assert gen_calls == 1

    s2 = _make_session()
    s2._awaiting = {"1": "computer_settings", "2": "open_app"}
    fr_loud = types.SimpleNamespace(
        id="2", name="open_app", response={"result": "status=done app=Chrome"}
    )
    asyncio.run(s2.send_tool_response(function_responses=[fr_silent, fr_loud]))
    assert gen_calls == 2
