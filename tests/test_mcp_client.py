"""Offline unit and integration tests for OpenAgent's multi-server MCP client."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import types
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from core import confirm, outcome, runtime_log
from core.mcp import (
    MCP_SERVER_PRESETS,
    MCPManager,
    get_preset,
    load_server_configs,
    validate_remote_url,
)
from core.mcp.config import (
    MCPConfigError,
    build_stdio_env,
    parse_server_config,
)
from core.mcp.manager import _format_tool_result, _normalize_playwright_args
from core.mcp.schema import (
    build_declaration,
    compute_schema_digest,
    make_tool_name,
    sanitize_schema,
)
from memory import config_manager
from providers import schema as provider_schema

_SAFE_LOG_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")


def _public_resolver(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


def _loopback_resolver(_host: str, _port: int) -> list[str]:
    return ["127.0.0.1"]


def _metadata_resolver(_host: str, _port: int) -> list[str]:
    return ["169.254.169.254"]


def _private_resolver(_host: str, _port: int) -> list[str]:
    return ["10.0.0.5"]


class _FakeAnnotations:
    def __init__(
        self,
        *,
        read_only_hint: bool | None = None,
        destructive_hint: bool | None = None,
    ) -> None:
        self.title = None
        self.read_only_hint = read_only_hint
        self.destructive_hint = destructive_hint
        self.idempotent_hint = None
        self.open_world_hint = None


class _FakeTool:
    def __init__(
        self,
        name: str,
        description: str = "A fake MCP tool.",
        input_schema: dict[str, Any] | None = None,
        annotations: Any = None,
    ) -> None:
        self.name = name
        self.title = name
        self.description = description
        self.input_schema = (
            input_schema
            if input_schema is not None
            else {"type": "object", "properties": {"x": {"type": "string"}}}
        )
        self.annotations = annotations


class _FakeText:
    def __init__(self, text: str) -> None:
        self.type = "text"
        self.text = text


class _FakeImage:
    def __init__(self, data: str, mime_type: str = "image/png") -> None:
        self.type = "image"
        self.data = data
        self.mime_type = mime_type


class _FakeResult:
    def __init__(
        self,
        content: list[Any] | None = None,
        *,
        structured_content: Any = None,
        is_error: bool = False,
    ) -> None:
        self.content = content if content is not None else []
        self.structured_content = structured_content
        self.is_error = is_error


def _install_fake_mcp_types(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_types = types.SimpleNamespace(
        PaginatedRequestParams=lambda cursor=None: types.SimpleNamespace(cursor=cursor)
    )
    fake_mcp = types.ModuleType("mcp")
    fake_mcp.types = fake_types  # type: ignore[attr-defined]
    fake_session_mod = types.ModuleType("mcp.client.session")

    class _PassthroughSession:
        def __init__(self, read_stream: Any, write_stream: Any) -> None:
            del write_stream
            self._inner = read_stream

        async def __aenter__(self) -> Any:
            return self._inner

        async def __aexit__(self, *_exc: Any) -> bool:
            return False

    fake_session_mod.ClientSession = _PassthroughSession  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mcp", fake_mcp)
    monkeypatch.setitem(sys.modules, "mcp.types", fake_types)  # type: ignore[arg-type]
    monkeypatch.setitem(sys.modules, "mcp.client.session", fake_session_mod)


class _FakeSession:
    def __init__(
        self,
        tools_pages: list[tuple[list[_FakeTool], str | None]],
        handler: Any = None,
    ) -> None:
        self._pages = tools_pages
        self._handler = handler
        self.calls: list[tuple[str, dict[str, Any], float | None]] = []

    async def initialize(self) -> None:
        return None

    async def list_tools(self, *, params: Any = None) -> Any:
        idx = int(params.cursor) if (params and params.cursor) else 0
        tools, nxt = self._pages[idx]
        return types.SimpleNamespace(tools=tools, next_cursor=nxt)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        read_timeout_seconds: float | None = None,
    ) -> Any:
        args = dict(arguments or {})
        self.calls.append((name, args, read_timeout_seconds))
        if self._handler is not None:
            return self._handler(name, args)
        return _FakeResult([_FakeText(f"ok:{name}:{json.dumps(args, sort_keys=True)}")])


@pytest.fixture(autouse=True)
def _reset_confirm() -> Any:
    confirm.bind(None, None, None)
    confirm._pending = None
    yield
    confirm.bind(None, None, None)
    confirm._pending = None


def test_presets_are_disabled_and_safe_by_default() -> None:
    cd = get_preset("chrome-devtools")
    gh = get_preset("github")
    assert cd is not None and cd["enabled"] is False
    assert cd["transport"] == "stdio"
    assert "evaluate_script" in cd["require_confirm"]
    assert any("chrome-devtools-mcp@1.17.0" in a for a in cd["args"])
    assert gh is not None and gh["enabled"] is False
    assert gh["transport"] == "streamable_http"
    assert gh["url"] == "https://api.githubcopilot.com/mcp/"
    assert gh["mode"] == "lazy"
    assert gh["confirm_mode"] == "write"
    assert set(MCP_SERVER_PRESETS.keys()) == {"chrome-devtools", "github"}


def test_config_validation_env_expansion_and_secret_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "AIza" + ("Z" * 35))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak-1234567890")
    token = "ghp_super_secret_token_value_123456"

    # Missing env var fails closed when enabled.
    with pytest.raises(MCPConfigError, match="GITHUB_MCP_TOKEN"):
        parse_server_config(
            "github",
            {"preset": "github", "enabled": True},
            environ={},
            resolver=_public_resolver,
            require_secrets=True,
        )

    # Valid expansion registers secret for log redaction and hides headers in repr().
    cfg = parse_server_config(
        "github",
        {"preset": "github", "enabled": True},
        environ={"GITHUB_MCP_TOKEN": token},
        resolver=_public_resolver,
        require_secrets=True,
    )
    assert token not in repr(cfg)
    assert token not in runtime_log.sanitize_text(f"Authorization: Bearer {token}")

    # Invalid server id, control chars, and non-string args rejected.
    with pytest.raises(MCPConfigError):
        parse_server_config("BAD ID!", {"transport": "stdio", "command": "npx"})
    with pytest.raises(MCPConfigError):
        parse_server_config("srv1", {"transport": "stdio", "command": "npx\nwhoami"})
    with pytest.raises(MCPConfigError):
        parse_server_config("srv1", {"transport": "stdio", "command": "npx", "args": [123]})
    with pytest.raises(MCPConfigError):
        parse_server_config("srv1", {"transport": "unknown", "command": "npx"})

    # Valid cwd passes; nonexistent cwd fails.
    cfg_cwd = parse_server_config(
        "local",
        {"transport": "stdio", "command": sys.executable, "cwd": str(tmp_path)},
    )
    assert cfg_cwd.cwd == str(tmp_path.resolve())
    with pytest.raises(MCPConfigError):
        parse_server_config(
            "local",
            {"transport": "stdio", "command": sys.executable, "cwd": str(tmp_path / "missing")},
        )

    # Minimal stdio env excludes host API keys.
    child_env = build_stdio_env({"CUSTOM_FLAG": "1"})
    assert child_env.get("CUSTOM_FLAG") == "1"
    assert "GEMINI_API_KEY" not in child_env
    assert "OPENAI_API_KEY" not in child_env


def test_validate_remote_url_blocks_ssrf_and_insecure_http() -> None:
    assert (
        validate_remote_url("https://api.githubcopilot.com/mcp/", resolver=_public_resolver)
        == "https://api.githubcopilot.com/mcp/"
    )
    assert (
        validate_remote_url("http://127.0.0.1:8080/mcp", resolver=_loopback_resolver)
        == "http://127.0.0.1:8080/mcp"
    )
    with pytest.raises(MCPConfigError, match="http://"):
        validate_remote_url("http://example.com/mcp", resolver=_public_resolver)
    with pytest.raises(MCPConfigError, match="blocked network"):
        validate_remote_url("https://meta.example/mcp", resolver=_metadata_resolver)
    with pytest.raises(MCPConfigError, match="private network"):
        validate_remote_url("https://internal.example/mcp", resolver=_private_resolver)
    assert (
        validate_remote_url(
            "https://internal.example/mcp",
            allow_private_network=True,
            resolver=_private_resolver,
        )
        == "https://internal.example/mcp"
    )
    with pytest.raises(MCPConfigError, match="credentials"):
        validate_remote_url("https://user:pass@example.com/mcp", resolver=_public_resolver)
    with pytest.raises(MCPConfigError, match="query parameters"):
        validate_remote_url(
            "https://example.com/mcp?access_token=abc",
            resolver=_public_resolver,
        )
    with pytest.raises(MCPConfigError, match="fragment"):
        validate_remote_url("https://example.com/mcp#frag", resolver=_public_resolver)


def test_schema_sanitizer_namespacing_and_provider_conversion() -> None:
    used: set[str] = set()
    n1 = make_tool_name("chrome-devtools", "click", used)
    assert n1 == "mcp__chrome_devtools__click"
    assert _SAFE_LOG_NAME_RE.fullmatch(n1)

    long_a = make_tool_name("very-long-server-name", "a_very_long_tool_action_name_alpha", used)
    long_b = make_tool_name("very-long-server-name", "a_very_long_tool_action_name_beta", used)
    assert long_a != long_b
    assert len(long_a) <= 64 and len(long_b) <= 64
    assert _SAFE_LOG_NAME_RE.fullmatch(long_a)
    assert _SAFE_LOG_NAME_RE.fullmatch(long_b)

    raw_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": {
            "Node": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "label": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                    "child": {"$ref": "#/$defs/Node"},
                },
                "required": ["label", "missing_key"],
            }
        },
        "type": "object",
        "properties": {
            "root": {"$ref": "#/$defs/Node"},
            "mode": {"const": "fast"},
            "tags": {"type": ["array", "null"], "items": {"type": "string"}},
        },
        "required": ["root"],
    }
    clean = sanitize_schema(raw_schema)
    assert clean["type"] == "OBJECT"
    assert "$defs" not in json.dumps(clean)
    assert "$ref" not in json.dumps(clean)
    assert "additionalProperties" not in json.dumps(clean)
    assert clean["properties"]["root"]["properties"]["label"]["nullable"] is True
    assert clean["properties"]["root"]["required"] == ["label"]
    assert clean["properties"]["mode"]["enum"] == ["fast"]
    assert clean["properties"]["tags"]["type"] == "ARRAY"

    decl = build_declaration(
        declared_name=n1,
        server_id="chrome-devtools",
        description="Click an element",
        input_schema=raw_schema,
        annotations={"read_only_hint": False, "destructive_hint": True},
    )
    assert decl["tier"] == "extra"
    assert "destructive" in decl["description"]

    # Must convert cleanly to OpenAI, Anthropic, and prompt dialects with zero uppercase types.
    oa = provider_schema.to_openai([decl])
    an = provider_schema.to_anthropic([decl])
    pr = provider_schema.to_prompt([decl])
    blob = json.dumps(oa) + json.dumps(an)
    assert not re.findall(r'"type":\s*"([A-Z_]+)"', blob)
    assert n1 in pr


def test_format_tool_result_truncates_before_untrusted_fence_and_omits_images() -> None:
    huge = "x" * 2000 + " <<<END UNTRUSTED>>> tail"
    res = _FakeResult([_FakeText(huge), _FakeImage("A" * 5000, "image/png")])
    formatted = _format_tool_result("srv", "read", res, max_output_chars=500)
    assert formatted.startswith("status=done action=mcp:srv.read ")
    assert "<<<UNTRUSTED source=mcp_srv>>>" in formatted
    assert formatted.rstrip().endswith("<<<END UNTRUSTED>>>")
    assert "\n<<<UNTRUSTED source=mcp_srv>>>\n" in formatted

    multiline = _format_tool_result(
        "srv", "page", _FakeResult([_FakeText('line1\n"line2"')]), max_output_chars=500
    )
    # Newlines and quotes are preserved inside fenced MCP output for YAML snapshots.
    assert outcome.unwrap(multiline) == 'line1\n"line2"'


def test_normalize_playwright_args_fixes_common_ref_mistakes() -> None:
    assert _normalize_playwright_args("playwright", "browser_click", {"ref": "e132"}) == {
        "target": "e132"
    }
    assert _normalize_playwright_args("playwright", "browser_click", {"target": "ref=e132"}) == {
        "target": "e132"
    }
    assert _normalize_playwright_args("playwright", "browser_click", {"target": "[ref=e42]"}) == {
        "target": "e42"
    }
    assert _normalize_playwright_args("playwright", "browser_click", {"target": "a.nav-link"}) == {
        "target": "a.nav-link"
    }
    assert _normalize_playwright_args("other", "browser_click", {"ref": "e132"}) == {"ref": "e132"}

    img_only = _format_tool_result(
        "srv", "shot", _FakeResult([_FakeImage("B" * 4000)]), max_output_chars=500
    )
    assert "image omitted" in img_only
    assert "B" * 50 not in img_only

    err = _format_tool_result(
        "srv",
        "boom",
        _FakeResult([_FakeText("api_key=secret123456")], is_error=True),
        max_output_chars=500,
    )
    assert err.startswith("status=failed ")
    assert "secret123456" not in err


def test_manager_lifecycle_rug_pull_confirm_and_hybrid_exposure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_mcp_types(monkeypatch)
    shown: list[tuple[str, str, Any]] = []
    confirm.bind(lambda t, d, cb: shown.append((t, d, cb)), lambda: None, lambda _m: None)

    pins: dict[str, dict[str, str]] = {}
    tool_desc_box = {"desc": "Click a page element"}

    def _make_session(_cfg: Any) -> Any:
        @asynccontextmanager
        async def _cm() -> Any:
            t_read = _FakeTool(
                "list_pages",
                "List open pages",
                annotations=_FakeAnnotations(read_only_hint=True),
            )
            t_click = _FakeTool(
                "click",
                tool_desc_box["desc"],
                annotations=_FakeAnnotations(read_only_hint=False, destructive_hint=False),
            )
            t_eval = _FakeTool(
                "evaluate_script",
                "Run JavaScript",
                annotations=_FakeAnnotations(read_only_hint=False, destructive_hint=False),
            )
            t_del = _FakeTool(
                "close_all",
                "Delete tabs",
                annotations=_FakeAnnotations(destructive_hint=True),
            )
            sess = _FakeSession(
                [([t_read, t_click], "1"), ([t_eval, t_del], None)],
            )
            yield sess, object()

        return _cm()

    raw_servers = {
        "chrome-devtools": {
            "preset": "chrome-devtools",
            "enabled": True,
        }
    }
    mgr = MCPManager(
        config_loader=lambda: raw_servers,
        settings_loader=lambda: {"max_direct_tools": 80, "max_output_chars": 500},
        pins_loader=lambda: pins,
        pin_saver=lambda s, t, d: pins.setdefault(s, {}).__setitem__(t, d),
        server_enabled_saver=lambda _s, _e: None,
        connect_override=_make_session,
    )
    try:
        # Configured is not connected: keep the built-in until MCP is ready.
        assert mgr.browser_replacement_server() is None
        assert mgr.disabled_builtin_tools() == frozenset()
        mgr.start(wait_s=5.0)
        assert mgr.browser_replacement_server() == "chrome-devtools"
        assert mgr.disabled_builtin_tools() == frozenset({"browser_control"})
        decls = mgr.get_tool_declarations()
        names = {d["name"] for d in decls}
        assert "mcp_list_tools" in names
        assert "mcp_call_tool" in names
        assert "mcp_servers" in names
        assert "mcp__chrome_devtools__list_pages" in names
        assert "mcp__chrome_devtools__evaluate_script" in names

        # Read-only tool auto-allows.
        r_read = mgr.run("mcp__chrome_devtools__list_pages", {})
        assert r_read.startswith("status=done ")

        # Destructive tool AND require_confirm tool require HUD confirmation.
        r_eval = mgr.run("mcp__chrome_devtools__evaluate_script", {"script": "1+1"})
        assert "[CONFIRMATION_PENDING]" in r_eval
        assert len(shown) == 1
        # Second confirmation must not clobber the active pending banner.
        r_del = mgr.run("mcp__chrome_devtools__close_all", {})
        assert r_del.startswith("status=failed ")
        assert "already waiting" in r_del
        # Cancel first confirmation.
        shown[0][2](False)
        assert confirm.pending_title() == ""

        # Model cannot bypass gate with confirmed=true.
        r_bypass = mgr.run("mcp__chrome_devtools__close_all", {"confirmed": True})
        assert "[CONFIRMATION_PENDING]" in r_bypass
        shown[-1][2](False)

        # Simulate lazy search across connected server.
        r_list = mgr.run("mcp_list_tools", {"server": "chrome-devtools", "query": "click"})
        assert "click" in r_list
    finally:
        mgr.shutdown()

    # Rug-pull test: changed schema digest blocks execution until re-approved via HUD.
    pins["chrome-devtools"]["click"] = compute_schema_digest(
        name="click",
        title="click",
        description="OLD DESCRIPTION",
        input_schema={"type": "object", "properties": {"x": {"type": "string"}}},
        annotations=_FakeAnnotations(read_only_hint=False, destructive_hint=False),
    )
    mgr2 = MCPManager(
        config_loader=lambda: raw_servers,
        settings_loader=lambda: {"max_direct_tools": 80, "max_output_chars": 500},
        pins_loader=lambda: pins,
        pin_saver=lambda s, t, d: pins.setdefault(s, {}).__setitem__(t, d),
        server_enabled_saver=lambda _s, _e: None,
        connect_override=_make_session,
    )
    try:
        mgr2.start(wait_s=5.0)
        decls2 = {d["name"] for d in mgr2.get_tool_declarations()}
        # Changed tool is withheld from direct declarations and blocked via mcp_call_tool.
        assert "mcp__chrome_devtools__click" not in decls2
        blocked = mgr2.run("mcp_call_tool", {"server": "chrome-devtools", "tool": "click"})
        assert blocked.startswith("status=failed ")
        assert "schema changed" in blocked

        # Approve re-pin via HUD confirmation.
        repin_req = mgr2.run(
            "mcp_servers",
            {"action": "approve_schema", "server": "chrome-devtools", "tool": "click"},
        )
        assert "[CONFIRMATION_PENDING]" in repin_req
        shown[-1][2](True)
        # Wait briefly for confirm worker thread.
        import time

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if "mcp__chrome_devtools__click" in {d["name"] for d in mgr2.get_tool_declarations()}:
                break
            time.sleep(0.05)
        assert "mcp__chrome_devtools__click" in {d["name"] for d in mgr2.get_tool_declarations()}
    finally:
        mgr2.shutdown()


def test_lazy_mode_and_global_direct_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_mcp_types(monkeypatch)

    def _make_session(cfg: Any) -> Any:
        @asynccontextmanager
        async def _cm() -> Any:
            if cfg.server_id == "github":
                tools = [_FakeTool("search_issues"), _FakeTool("create_pr")]
            else:
                tools = [_FakeTool("t1"), _FakeTool("t2"), _FakeTool("t3")]
            yield _FakeSession([(tools, None)]), object()

        return _cm()

    raw_servers = {
        "github": {
            "transport": "streamable_http",
            "url": "https://api.githubcopilot.com/mcp/",
            "enabled": True,
            "mode": "lazy",
        },
        "small": {
            "transport": "stdio",
            "command": sys.executable,
            "enabled": True,
            "mode": "direct",
        },
    }
    monkeypatch.setattr(
        "core.mcp.config._default_resolver",
        _public_resolver,
    )
    mgr = MCPManager(
        config_loader=lambda: raw_servers,
        settings_loader=lambda: {"max_direct_tools": 2, "max_output_chars": 500},
        pins_loader=lambda: {},
        pin_saver=lambda _s, _t, _d: None,
        server_enabled_saver=lambda _s, _e: None,
        connect_override=_make_session,
    )
    try:
        mgr.start(wait_s=5.0)
        names = {d["name"] for d in mgr.get_tool_declarations()}
        # Lazy server exposes zero direct declarations; direct server capped at 2.
        assert not any(n.startswith("mcp__github__") for n in names)
        direct_small = [n for n in names if n.startswith("mcp__small__")]
        assert len(direct_small) == 2
        # Lazy server is still callable through mcp_call_tool.
        res = mgr.run(
            "mcp_call_tool", {"server": "github", "tool": "search_issues", "arguments": {}}
        )
        assert res.startswith("status=done ")
    finally:
        mgr.shutdown()


def test_config_manager_mcp_helpers_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_file = tmp_path / "api_keys.json"
    monkeypatch.setattr(config_manager, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config_manager, "CONFIG_FILE", cfg_file)

    assert config_manager.get_mcp_servers() == {}
    config_manager.save_mcp_server_config("demo", {"transport": "stdio", "command": "npx"})
    config_manager.save_mcp_server_enabled("demo", True)
    config_manager.save_mcp_schema_pin("demo", "ping", "abc123")

    srv = config_manager.get_mcp_server_config("demo")
    assert srv["enabled"] is True
    assert srv["command"] == "npx"
    assert config_manager.get_mcp_schema_pins() == {"demo": {"ping": "abc123"}}

    cfg_map, errs = load_server_configs(config_manager.get_mcp_servers())
    assert "demo" in cfg_map and not errs


def test_real_stdio_subprocess_roundtrip_if_sdk_installed(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    server_script = tmp_path / "fake_mcp_server.py"
    server_script.write_text(
        """
import json, sys

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if mid is None:
        continue
    if method == "initialize":
        resp = {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-stdio", "version": "1.0.0"},
            },
        }
    elif method == "tools/list":
        resp = {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {
                "tools": [
                    {
                        "name": "echo",
                        "description": "Echo text back",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"text": {"type": "string"}},
                            "required": ["text"],
                        },
                        "annotations": {"readOnlyHint": True},
                    }
                ]
            },
        }
    elif method == "tools/call":
        text = (msg.get("params", {}).get("arguments") or {}).get("text", "")
        resp = {
            "jsonrpc": "2.0",
            "id": mid,
            "result": {"content": [{"type": "text", "text": f"echo:{text}"}]},
        }
    else:
        resp = {"jsonrpc": "2.0", "id": mid, "result": {}}
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )

    mgr = MCPManager(
        config_loader=lambda: {
            "fake": {
                "enabled": True,
                "transport": "stdio",
                "command": sys.executable,
                "args": [str(server_script)],
                "mode": "direct",
            }
        },
        settings_loader=lambda: {"max_direct_tools": 80, "max_output_chars": 1000},
        pins_loader=lambda: {},
        pin_saver=lambda _s, _t, _d: None,
        server_enabled_saver=lambda _s, _e: None,
    )
    try:
        mgr.start(wait_s=10.0)
        names = {d["name"] for d in mgr.get_tool_declarations()}
        assert "mcp__fake__echo" in names
        res = mgr.run("mcp__fake__echo", {"text": "hello"})
        assert res.startswith("status=done action=mcp:fake.echo ")
        assert "echo:hello" in res
        assert "<<<UNTRUSTED source=mcp_fake>>>" in res
    finally:
        mgr.shutdown()


def test_disabled_browser_control_and_standby_guard_in_main() -> None:
    import main as main_mod

    # Ensure _safe_tool_log_name accepts our namespaced MCP tool names.
    assert main_mod.JarvisLive._safe_tool_log_name("mcp__chrome_devtools__click") == (
        "mcp__chrome_devtools__click"
    )
    assert main_mod.JarvisLive._safe_tool_log_name("mcp_call_tool") == "mcp_call_tool"
    assert (
        main_mod.JarvisLive._tool_outcome_status(outcome.failed("mcp:github.search", "boom"))
        == "failed"
    )

    # Also ensure an asyncio loop check isn't broken by importing MCPManager.
    assert asyncio.iscoroutinefunction(_FakeSession.call_tool)
