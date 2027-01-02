"""Thread-isolated multi-server MCP client manager for OpenAgent."""

from __future__ import annotations

import asyncio
import atexit
import json
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any

from core import confirm, outcome, runtime_log
from core.mcp.config import (
    ServerConfig,
    build_stdio_env,
    load_server_configs,
    parse_server_config,
    validate_remote_url,
)
from core.mcp.schema import (
    QUIET_CHROME_MCP_TOOLS,
    annotations_to_dict,
    build_declaration,
    compute_schema_digest,
    make_tool_name,
)
from memory import config_manager

_LOG = runtime_log.get_logger("mcp")

_META_TOOLS = frozenset({"mcp_list_tools", "mcp_call_tool", "mcp_servers"})
_MAX_PAGES = 10
_MAX_TOOLS_PER_SERVER = 250
_BACKOFF_STEPS_S = (2.0, 5.0, 15.0, 60.0)
_MAX_CONFIRM_DETAIL_CHARS = 300
_REF_PREFIX_RE = re.compile(r"^\s*\[?\s*ref\s*=\s*(e\d+)\s*\]?\s*$", re.IGNORECASE)
_PW_REF_TOOLS = frozenset(
    {
        "browser_click",
        "browser_hover",
        "browser_drag",
        "browser_fill_form",
        "browser_type",
        "browser_select_option",
    }
)


def _normalize_playwright_args(
    server_id: str,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Normalize common LLM ref mistakes (`ref` key or `ref=e132` prefix) for Playwright."""
    if server_id != "playwright" or tool_name not in _PW_REF_TOOLS:
        return arguments
    out = dict(arguments)
    if not out.get("target") and isinstance(out.get("ref"), str) and out["ref"].strip():
        out["target"] = out.pop("ref").strip()
    target = out.get("target")
    if isinstance(target, str):
        m = _REF_PREFIX_RE.fullmatch(target)
        if m:
            out["target"] = m.group(1)
    return out


def _sanitize_multiline_text(text: str, *, max_len: int) -> str:
    """Redact secrets line-by-line while preserving newlines for YAML snapshots."""
    clipped = text[:max_len]
    if len(text) > max_len:
        clipped += "\n...[truncated]"
    lines = clipped.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(runtime_log.sanitize_text(line, max_len=max_len) for line in lines)


def is_sdk_available() -> bool:
    """Return True if the `mcp` client SDK can be imported."""
    try:
        import mcp  # noqa: F401
        import mcp.client.stdio  # noqa: F401
        import mcp.client.streamable_http  # noqa: F401

        return True
    except Exception:
        return False


class _RedactingStderrPipe:
    """Real OS pipe forwarding MCP subprocess stderr through secret redaction."""

    def __init__(self, server_id: str) -> None:
        self._server_id = server_id
        self._closed = False
        self._lock = threading.Lock()
        self.writer: Any = None
        self._reader_thread: threading.Thread | None = None
        r_fd, w_fd = os.pipe()
        try:
            self.writer = os.fdopen(w_fd, "w", encoding="utf-8", errors="replace", buffering=1)
        except Exception:
            os.close(r_fd)
            os.close(w_fd)
            raise
        try:
            reader = os.fdopen(r_fd, "r", encoding="utf-8", errors="replace")
        except Exception:
            self.close()
            os.close(r_fd)
            raise

        def _drain() -> None:
            try:
                with reader:
                    for raw_line in reader:
                        line = runtime_log.sanitize_text(raw_line.rstrip("\r\n"), max_len=400)
                        if line:
                            _LOG.debug(f"mcp[{self._server_id}:stderr] {line}")
            except Exception:
                pass

        self._reader_thread = threading.Thread(
            target=_drain,
            daemon=True,
            name=f"mcp-stderr-{server_id}",
        )
        self._reader_thread.start()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            writer = self.writer
            self.writer = None
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass
        if self._reader_thread is not None:
            self._reader_thread.join(timeout=0.5)


@dataclass
class _ToolEntry:
    server_id: str
    original_name: str
    declared_name: str
    title: str
    description: str
    input_schema: dict[str, Any]
    annotations: dict[str, Any]
    digest: str
    declaration: dict[str, Any]
    schema_changed: bool = False
    exposed_direct: bool = False


@dataclass
class _ServerState:
    config: ServerConfig
    session: Any = None
    connected: bool = False
    status: str = "idle"
    last_error: str = ""
    tools: dict[str, _ToolEntry] = field(default_factory=dict)
    reconnect_attempts: int = 0
    stop_event: asyncio.Event | None = None
    task: asyncio.Task[Any] | None = None
    call_lock: asyncio.Lock | None = None


def _meta_tool_declarations() -> list[dict[str, Any]]:
    return [
        {
            "name": "mcp_list_tools",
            "description": (
                "Search and list tools exposed by connected MCP servers (especially lazy servers "
                "such as GitHub MCP). Use before mcp_call_tool when a tool is not directly declared."
            ),
            "brief": "List/search connected MCP server tools.",
            "tier": "extra",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "server": {
                        "type": "STRING",
                        "description": "Optional MCP server id filter (e.g. 'github').",
                    },
                    "query": {
                        "type": "STRING",
                        "description": "Optional keyword filter matching tool name or description.",
                    },
                    "limit": {
                        "type": "INTEGER",
                        "description": "Maximum results to return (1-50, default 20).",
                    },
                },
            },
        },
        {
            "name": "mcp_call_tool",
            "description": (
                "Invoke any enabled tool on a connected MCP server by server id and tool name. "
                "Subject to the same schema-pinning, HUD confirmation, and untrusted output guards "
                "as direct MCP tools."
            ),
            "brief": "Call an MCP server tool by server id and name.",
            "tier": "extra",
            "behavior": "NON_BLOCKING",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "server": {
                        "type": "STRING",
                        "description": "Configured MCP server id.",
                    },
                    "tool": {
                        "type": "STRING",
                        "description": "Exact MCP tool name on that server.",
                    },
                    "arguments": {
                        "type": "OBJECT",
                        "description": "Tool arguments object matching the tool schema.",
                        "properties": {},
                    },
                },
                "required": ["server", "tool"],
            },
        },
        {
            "name": "mcp_servers",
            "description": (
                "Inspect or manage configured MCP servers. Actions: 'status' (list servers, "
                "connection state, tool counts, and schema-change alerts), 'reconnect', "
                "'enable' (HUD-confirmed), 'disable', and 'approve_schema' (HUD-confirmed "
                "re-pin after a tool schema changed)."
            ),
            "brief": "Inspect or manage MCP servers.",
            "tier": "extra",
            "parameters": {
                "type": "OBJECT",
                "properties": {
                    "action": {
                        "type": "STRING",
                        "description": "One of: status, reconnect, enable, disable, approve_schema.",
                    },
                    "server": {
                        "type": "STRING",
                        "description": "MCP server id (required except for 'status').",
                    },
                    "tool": {
                        "type": "STRING",
                        "description": "Tool name (required for 'approve_schema').",
                    },
                },
                "required": ["action"],
            },
        },
    ]


def _format_tool_result(
    server_id: str,
    tool_name: str,
    result: Any,
    *,
    max_output_chars: int,
) -> str:
    """Convert mcp.types.CallToolResult into fenced untrusted data or outcome.failed."""
    is_error = bool(getattr(result, "is_error", False))
    parts: list[str] = []
    content = getattr(result, "content", None) or []
    for item in content:
        ctype = getattr(item, "type", None)
        if ctype == "text":
            txt = getattr(item, "text", "")
            if txt:
                parts.append(str(txt))
        elif ctype == "image":
            mime = runtime_log.sanitize_text(getattr(item, "mime_type", "image/*"), max_len=64)
            data_len = len(str(getattr(item, "data", "") or ""))
            parts.append(f"[image omitted: mime={mime} encoded_chars={data_len}]")
        elif ctype == "audio":
            mime = runtime_log.sanitize_text(getattr(item, "mime_type", "audio/*"), max_len=64)
            parts.append(f"[audio omitted: mime={mime}]")
        elif ctype == "resource_link":
            uri = runtime_log.sanitize_text(getattr(item, "uri", ""), max_len=240)
            label = runtime_log.sanitize_text(
                getattr(item, "title", None) or getattr(item, "name", "") or "resource",
                max_len=120,
            )
            parts.append(f"[resource: {label} ({uri})]")
        elif ctype == "resource":
            res = getattr(item, "resource", None)
            uri = runtime_log.sanitize_text(getattr(res, "uri", ""), max_len=240)
            res_text = getattr(res, "text", None)
            if isinstance(res_text, str) and res_text:
                parts.append(f"[embedded {uri}] {res_text}")
            else:
                parts.append(f"[embedded resource omitted: {uri}]")
        elif isinstance(item, dict) and item.get("text"):
            parts.append(str(item["text"]))

    if not parts:
        structured = getattr(result, "structured_content", None)
        if structured is not None:
            try:
                parts.append(json.dumps(structured, ensure_ascii=True, separators=(",", ":")))
            except Exception:
                parts.append(str(structured))

    raw_text = "\n".join(parts).strip()
    if is_error:
        safe_err = runtime_log.sanitize_text(
            raw_text or "MCP server returned an error.", max_len=400
        )
        return outcome.failed(
            f"mcp:{server_id}.{tool_name}",
            outcome.untrusted(f"mcp_{server_id}", safe_err),
        )

    if not raw_text:
        return outcome.done(f"mcp:{server_id}.{tool_name}", server=server_id, tool=tool_name)

    # Sanitize and truncate BEFORE untrusted() so the closing fence is never clipped.
    # Preserve newlines so YAML accessibility snapshots remain readable for ref parsing.
    scrubbed = _sanitize_multiline_text(raw_text, max_len=max_output_chars)
    fenced = outcome.untrusted(f"mcp_{server_id}", scrubbed)
    header = outcome.done(f"mcp:{server_id}.{tool_name}", server=server_id, tool=tool_name)
    return f"{header}\n{fenced}"


class MCPManager:
    """Manages multiple MCP server sessions on a dedicated background event loop."""

    def __init__(
        self,
        *,
        logger: Callable[[str], None] | None = None,
        notify: Callable[[str], None] | None = None,
        rlog: Any | None = None,
        config_loader: Callable[[], Mapping[str, Any]] | None = None,
        settings_loader: Callable[[], Mapping[str, Any]] | None = None,
        pins_loader: Callable[[], Mapping[str, Any]] | None = None,
        pin_saver: Callable[[str, str, str], None] | None = None,
        server_enabled_saver: Callable[[str, bool], None] | None = None,
        connect_override: Any | None = None,
    ) -> None:
        self._logger = logger or (lambda msg: print(f"[MCP] {msg}"))
        self._notify = notify or (lambda _msg: None)
        self._rlog = rlog or _LOG
        self._config_loader = config_loader or config_manager.get_mcp_servers
        self._settings_loader = settings_loader or config_manager.get_mcp_settings
        self._pins_loader = pins_loader or config_manager.get_mcp_schema_pins
        self._pin_saver = pin_saver or config_manager.save_mcp_schema_pin
        self._server_enabled_saver = server_enabled_saver or config_manager.save_mcp_server_enabled
        # Optional injectable async context manager factory for offline unit tests.
        self._connect_override = connect_override

        self._lock = threading.RLock()
        self._loop_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._loop_ready = threading.Event()
        self._shutdown_requested = False

        self._configs: dict[str, ServerConfig] = {}
        self._config_errors: dict[str, str] = {}
        self._states: dict[str, _ServerState] = {}
        self._direct_map: dict[str, tuple[str, str]] = {}
        self._max_direct_tools = config_manager.DEFAULT_MCP_MAX_DIRECT_TOOLS
        self._max_output_chars = config_manager.DEFAULT_MCP_MAX_OUTPUT_CHARS
        self._reload_config_locked()
        atexit.register(self.shutdown)

    # ── Config & introspection ──────────────────────────────────────────────
    def _reload_config_locked(self) -> None:
        settings = dict(self._settings_loader() or {})
        self._max_direct_tools = int(
            settings.get("max_direct_tools", config_manager.DEFAULT_MCP_MAX_DIRECT_TOOLS)
        )
        self._max_output_chars = int(
            settings.get("max_output_chars", config_manager.DEFAULT_MCP_MAX_OUTPUT_CHARS)
        )
        raw_servers = self._config_loader() or {}
        configs, errors = load_server_configs(raw_servers)
        self._configs = configs
        self._config_errors = errors
        for sid, msg in errors.items():
            self._rlog.warning(f"Invalid MCP server config (server={sid}): {msg}")

    def reload_config(self) -> None:
        with self._lock:
            self._reload_config_locked()

    def browser_replacement_server(self) -> str | None:
        """Return a connected browser MCP server that can replace browser_control."""
        with self._lock:
            for server_id in sorted(self._states):
                state = self._states[server_id]
                if (
                    state.connected
                    and state.config.enabled
                    and (state.config.is_chrome_devtools or server_id == "playwright")
                ):
                    return server_id
        return None

    def disabled_builtin_tools(self) -> frozenset[str]:
        """Hide browser_control only while a browser MCP replacement is connected.

        Session declarations are built once. If a replacement connects after that
        snapshot, browser_control remains available for this session; the MCP
        declarations become available when the session rebuilds its tool catalog.
        """
        return frozenset({"browser_control"}) if self.browser_replacement_server() else frozenset()

    def has_configured_servers(self) -> bool:
        with self._lock:
            return bool(self._configs or self._config_errors)

    def _rebuild_direct_map_locked(self) -> None:
        used: set[str] = set()
        new_map: dict[str, tuple[str, str]] = {}
        budget = max(0, self._max_direct_tools)
        for sid in sorted(self._states.keys()):
            state = self._states[sid]
            if not state.config.enabled or state.config.mode != "direct":
                for entry in state.tools.values():
                    entry.exposed_direct = False
                continue
            for tname in sorted(state.tools.keys()):
                entry = state.tools[tname]
                if entry.schema_changed or len(new_map) >= budget:
                    entry.exposed_direct = False
                    continue
                declared = make_tool_name(sid, tname, used)
                entry.declared_name = declared
                behavior = (
                    "NON_BLOCKING"
                    if (state.config.is_chrome_devtools or sid == "playwright")
                    and tname in QUIET_CHROME_MCP_TOOLS
                    else None
                )
                entry.declaration = build_declaration(
                    declared_name=declared,
                    server_id=sid,
                    description=entry.description,
                    input_schema=entry.input_schema,
                    annotations=entry.annotations,
                    behavior=behavior,
                )
                entry.exposed_direct = True
                new_map[declared] = (sid, tname)
        self._direct_map = new_map

    def get_tool_declarations(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self._configs and not self._config_errors:
                return []
            self._rebuild_direct_map_locked()
            decls = list(_meta_tool_declarations())
            for declared_name, (sid, tname) in self._direct_map.items():
                state = self._states.get(sid)
                entry = state.tools.get(tname) if state else None
                if entry and entry.exposed_direct and entry.declared_name == declared_name:
                    decls.append(entry.declaration)
            return decls

    def has(self, name: str) -> bool:
        if name in _META_TOOLS:
            return self.has_configured_servers()
        with self._lock:
            return name in self._direct_map

    def is_quiet_tool(self, name: str, args: Mapping[str, Any] | None = None) -> bool:
        """Return True for repeatable browser MCP micro-actions that stay silent on success."""
        if name == "mcp_call_tool":
            raw = args or {}
            sid = str(raw.get("server") or "").strip().lower()
            tname = str(raw.get("tool") or "").strip()
        else:
            with self._lock:
                target = self._direct_map.get(name)
            if target is None:
                return False
            sid, tname = target
        with self._lock:
            cfg = self._configs.get(sid)
        if cfg is None or not (cfg.is_chrome_devtools or cfg.server_id == "playwright"):
            return False
        return tname in QUIET_CHROME_MCP_TOOLS

    # ── Background event loop ───────────────────────────────────────────────
    def _ensure_loop(self) -> asyncio.AbstractEventLoop | None:
        with self._loop_lock:
            if self._shutdown_requested:
                return None
            if self._loop is not None and self._loop.is_running():
                return self._loop
            self._loop_ready.clear()

            def _runner() -> None:
                if sys.platform == "win32":
                    loop: asyncio.AbstractEventLoop = asyncio.ProactorEventLoop()
                else:
                    loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self._loop = loop
                self._loop_ready.set()
                try:
                    loop.run_forever()
                finally:
                    try:
                        pending = asyncio.all_tasks(loop)
                        for task in pending:
                            task.cancel()
                        if pending:
                            loop.run_until_complete(
                                asyncio.gather(*pending, return_exceptions=True)
                            )
                        loop.run_until_complete(loop.shutdown_asyncgens())
                    except Exception:
                        pass
                    loop.close()
                    self._loop = None

            self._thread = threading.Thread(
                target=_runner,
                daemon=True,
                name="mcp-client-loop",
            )
            self._thread.start()
        if not self._loop_ready.wait(timeout=5.0):
            self._rlog.warning("MCP background event loop failed to start in time")
            return None
        return self._loop

    def start(self, *, wait_s: float = 0.0) -> None:
        """Start background sessions for all enabled MCP servers (no-op if none)."""
        with self._lock:
            self._shutdown_requested = False
            enabled = [cfg for cfg in self._configs.values() if cfg.enabled]
        if not enabled:
            return
        if self._connect_override is None and not is_sdk_available():
            msg = "MCP servers are enabled, but the 'mcp' package is not installed."
            self._logger(msg)
            self._notify(msg)
            return
        loop = self._ensure_loop()
        if loop is None:
            return
        for cfg in enabled:
            self._schedule_server(cfg, loop)
        if wait_s > 0:
            self.wait_until_ready(wait_s)

    def wait_until_ready(self, timeout_s: float = 8.0) -> None:
        """Wait briefly for enabled servers to finish initial connect/list_tools."""
        with self._lock:
            enabled_ids = [cfg.server_id for cfg in self._configs.values() if cfg.enabled]
        if not enabled_ids:
            return
        deadline = time.monotonic() + max(0.0, timeout_s)
        while time.monotonic() < deadline:
            with self._lock:
                if all(
                    (st := self._states.get(sid)) is not None
                    and st.status in ("connected", "failed", "disabled", "stopped")
                    for sid in enabled_ids
                ):
                    return
            time.sleep(0.05)

    def _schedule_server(self, cfg: ServerConfig, loop: asyncio.AbstractEventLoop) -> None:
        with self._lock:
            existing = self._states.get(cfg.server_id)
            if existing is not None and existing.task is not None and not existing.task.done():
                existing.config = cfg
                return
            state = _ServerState(config=cfg)
            self._states[cfg.server_id] = state

        async def _launch() -> None:
            state.stop_event = asyncio.Event()
            state.call_lock = asyncio.Lock()
            state.task = asyncio.create_task(
                self._supervise_server(state),
                name=f"mcp-server-{cfg.server_id}",
            )

        asyncio.run_coroutine_threadsafe(_launch(), loop)

    def shutdown(self, timeout: float = 5.0) -> None:
        """Gracefully stop every MCP server session and the background event loop."""
        with self._lock:
            self._shutdown_requested = True
            states = list(self._states.values())
            self._direct_map.clear()

        loop = self._loop
        if loop is not None and loop.is_running():

            async def _stop_all() -> None:
                tasks: list[asyncio.Task[Any]] = []
                for st in states:
                    if st.stop_event is not None:
                        st.stop_event.set()
                    if st.task is not None and not st.task.done():
                        tasks.append(st.task)
                if tasks:
                    await asyncio.wait_for(
                        asyncio.gather(*tasks, return_exceptions=True),
                        timeout=max(1.0, timeout - 0.5),
                    )

            try:
                asyncio.run_coroutine_threadsafe(_stop_all(), loop).result(timeout=timeout)
            except Exception as exc:
                self._rlog.exception_safe("MCP shutdown timed out", exc, level=logging.WARNING)
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    # ── Server supervision & transports ─────────────────────────────────────
    async def _supervise_server(self, state: _ServerState) -> None:
        stop_ev = state.stop_event
        assert stop_ev is not None
        while not stop_ev.is_set() and not self._shutdown_requested:
            cfg = state.config
            if not cfg.enabled:
                state.status = "disabled"
                return
            state.status = "connecting"
            try:
                await self._run_single_session(state, stop_ev)
                state.reconnect_attempts = 0
            except asyncio.CancelledError:
                break
            except Exception as exc:
                safe_err = runtime_log.sanitize_text(str(exc), max_len=240)
                state.connected = False
                state.session = None
                state.status = "failed"
                state.last_error = safe_err
                self._rlog.warning(
                    f"MCP server disconnected (server={cfg.server_id}, error={safe_err})"
                )
            if stop_ev.is_set() or self._shutdown_requested:
                break
            delay = _BACKOFF_STEPS_S[min(state.reconnect_attempts, len(_BACKOFF_STEPS_S) - 1)]
            state.reconnect_attempts += 1
            if state.reconnect_attempts > len(_BACKOFF_STEPS_S):
                # Stop infinite churn after the backoff ladder; user/tool can reconnect.
                self._logger(f"Server '{cfg.server_id}' paused after repeated failures.")
                break
            try:
                await asyncio.wait_for(stop_ev.wait(), timeout=delay)
            except asyncio.TimeoutError:
                continue
        state.connected = False
        state.session = None
        if state.status != "disabled":
            state.status = "stopped"

    async def _open_transport(
        self,
        cfg: ServerConfig,
        stack: AsyncExitStack,
    ) -> tuple[Any, Any]:
        if self._connect_override is not None:
            return await stack.enter_async_context(self._connect_override(cfg))

        if cfg.transport == "stdio":
            from mcp.client.stdio import StdioServerParameters, stdio_client

            stderr_pipe: _RedactingStderrPipe | None = None
            errlog: Any = sys.stderr
            try:
                stderr_pipe = _RedactingStderrPipe(cfg.server_id)
                errlog = stderr_pipe.writer
                stack.callback(stderr_pipe.close)
            except Exception:
                errlog = sys.stderr

            params = StdioServerParameters(
                command=cfg.command,
                args=list(cfg.args),
                env=build_stdio_env(cfg.env),
                cwd=cfg.cwd,
            )
            return await stack.enter_async_context(stdio_client(params, errlog=errlog))

        import httpx2

        # Re-validate URL right before opening the socket to tighten SSRF window.
        validated_url = validate_remote_url(
            cfg.url,
            allow_insecure_http=cfg.allow_insecure_http,
            allow_private_network=cfg.allow_private_network,
        )
        timeout = httpx2.Timeout(
            cfg.timeout_s,
            connect=cfg.connect_timeout_s,
            read=max(cfg.timeout_s, 60.0),
        )

        if cfg.transport == "streamable_http":
            from mcp.client.streamable_http import streamable_http_client

            http_client = await stack.enter_async_context(
                httpx2.AsyncClient(
                    headers=dict(cfg.headers),
                    timeout=timeout,
                    follow_redirects=False,
                    verify=True,
                )
            )
            streams = await stack.enter_async_context(
                streamable_http_client(validated_url, http_client=http_client)
            )
            return streams[0], streams[1]

        from mcp.client.sse import sse_client

        def _sse_http_factory(
            headers: dict[str, str] | None = None,
            timeout: httpx2.Timeout | None = None,
            auth: httpx2.Auth | None = None,
        ) -> httpx2.AsyncClient:
            return httpx2.AsyncClient(
                headers=headers,
                timeout=timeout,
                auth=auth,
                follow_redirects=False,
                verify=True,
            )

        return await stack.enter_async_context(
            sse_client(
                validated_url,
                headers=dict(cfg.headers),
                timeout=cfg.connect_timeout_s,
                sse_read_timeout=300.0,
                httpx_client_factory=_sse_http_factory,
            )
        )

    async def _run_single_session(self, state: _ServerState, stop_ev: asyncio.Event) -> None:
        cfg = state.config
        async with AsyncExitStack() as stack:
            read_stream, write_stream = await asyncio.wait_for(
                self._open_transport(cfg, stack),
                timeout=cfg.connect_timeout_s,
            )
            from mcp.client.session import ClientSession

            session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
            await asyncio.wait_for(session.initialize(), timeout=cfg.connect_timeout_s)
            tools = await asyncio.wait_for(
                self._fetch_all_tools(session, cfg),
                timeout=cfg.connect_timeout_s,
            )
            self._apply_discovered_tools(state, tools)
            state.session = session
            state.connected = True
            state.status = "connected"
            state.last_error = ""
            state.reconnect_attempts = 0
            self._rlog.info(
                f"MCP server connected (server={cfg.server_id}, tools={len(state.tools)}, "
                f"mode={cfg.mode})"
            )

            async def _wait_for_transport_close() -> None:
                # MCP SDK 2.x owns the receive loop in its dispatcher. Its
                # closed flag is set on EOF, including a clean stdio exit.
                dispatcher = getattr(session, "_dispatcher", None)
                while not bool(getattr(dispatcher, "_closed", False)):
                    await asyncio.sleep(0.1)

            stop_task = asyncio.create_task(stop_ev.wait())
            close_task = asyncio.create_task(_wait_for_transport_close())
            try:
                done, _ = await asyncio.wait(
                    (stop_task, close_task),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if close_task in done and not stop_ev.is_set():
                    raise ConnectionError("MCP transport closed")
            finally:
                for task in (stop_task, close_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(stop_task, close_task, return_exceptions=True)

    async def _fetch_all_tools(self, session: Any, cfg: ServerConfig) -> list[Any]:
        from mcp import types as mcp_types

        collected: list[Any] = []
        cursor: str | None = None
        for _ in range(_MAX_PAGES):
            params = mcp_types.PaginatedRequestParams(cursor=cursor) if cursor else None
            res = await session.list_tools(params=params) if params else await session.list_tools()
            batch = list(getattr(res, "tools", None) or [])
            collected.extend(batch)
            if len(collected) >= _MAX_TOOLS_PER_SERVER:
                collected = collected[:_MAX_TOOLS_PER_SERVER]
                break
            next_cursor = getattr(res, "next_cursor", None)
            if not next_cursor or next_cursor == cursor:
                break
            cursor = str(next_cursor)
        del cfg
        return collected

    def _apply_discovered_tools(self, state: _ServerState, raw_tools: list[Any]) -> None:
        cfg = state.config
        pins_all = self._pins_loader() or {}
        server_pins = dict(pins_all.get(cfg.server_id) or {})
        entries: dict[str, _ToolEntry] = {}
        changed_count = 0

        for tool in raw_tools:
            tname = str(getattr(tool, "name", "") or "").strip()
            if not tname:
                continue
            if cfg.enabled_tools and tname not in cfg.enabled_tools:
                continue
            if tname in cfg.disabled_tools:
                continue
            title = str(getattr(tool, "title", None) or "")
            desc = str(getattr(tool, "description", None) or "")
            input_schema = getattr(tool, "input_schema", None)
            if not isinstance(input_schema, dict):
                input_schema = {}
            ann_dict = annotations_to_dict(getattr(tool, "annotations", None))
            digest = compute_schema_digest(
                name=tname,
                title=title,
                description=desc,
                input_schema=input_schema,
                annotations=ann_dict,
            )
            pinned = server_pins.get(tname)
            schema_changed = False
            if pinned is None:
                try:
                    self._pin_saver(cfg.server_id, tname, digest)
                except Exception as exc:
                    self._rlog.exception_safe(
                        f"Failed to persist schema pin ({cfg.server_id}.{tname})",
                        exc,
                        level=logging.WARNING,
                    )
            elif pinned != digest:
                schema_changed = True
                changed_count += 1

            entries[tname] = _ToolEntry(
                server_id=cfg.server_id,
                original_name=tname,
                declared_name="",
                title=title,
                description=desc,
                input_schema=input_schema,
                annotations=ann_dict,
                digest=digest,
                declaration={},
                schema_changed=schema_changed,
            )

        with self._lock:
            state.tools = entries
            self._rebuild_direct_map_locked()

        if changed_count:
            notice = (
                f"MCP server '{cfg.server_id}' changed schema for {changed_count} tool(s); "
                "blocked until re-approved via mcp_servers(action='approve_schema')."
            )
            self._logger(notice)
            self._notify(notice)

    # ── Execution & confirmation policy ─────────────────────────────────────
    def _needs_confirmation(self, cfg: ServerConfig, entry: _ToolEntry) -> bool:
        if cfg.confirm_mode == "all":
            return True
        if entry.original_name in cfg.require_confirm:
            return True
        if cfg.confirm_mode == "explicit":
            return False
        if cfg.confirm_mode == "write":
            return entry.annotations.get("read_only_hint") is not True
        # Default: "destructive"
        return entry.annotations.get("destructive_hint") is True

    def run(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        player: Any = None,
    ) -> str:
        del player
        args = dict(arguments or {})
        if name == "mcp_list_tools":
            return self._handle_list_tools(args)
        if name == "mcp_call_tool":
            srv = str(args.get("server") or "").strip().lower()
            tname = str(args.get("tool") or "").strip()
            call_args = args.get("arguments")
            if not isinstance(call_args, Mapping):
                call_args = {}
            return self._call_server_tool(srv, tname, dict(call_args))
        if name == "mcp_servers":
            return self._handle_servers_admin(args)

        with self._lock:
            target = self._direct_map.get(name)
        if target is None:
            return outcome.failed(name, f"unknown MCP tool '{name}'")
        return self._call_server_tool(target[0], target[1], args)

    def _call_server_tool(self, server_id: str, tool_name: str, arguments: dict[str, Any]) -> str:
        action_key = f"mcp:{server_id}.{tool_name}"
        if not server_id or not tool_name:
            return outcome.failed("mcp_call_tool", "server and tool are required")

        with self._lock:
            state = self._states.get(server_id)
            cfg = self._configs.get(server_id)
            entry = state.tools.get(tool_name) if state else None
        if cfg is None:
            return outcome.failed(action_key, f"MCP server '{server_id}' is not configured")
        if not cfg.enabled:
            return outcome.failed(action_key, f"MCP server '{server_id}' is disabled")
        if state is None or not state.connected or state.session is None:
            return outcome.failed(
                action_key,
                f"MCP server '{server_id}' is not connected ({state.status if state else 'stopped'})",
            )
        if entry is None:
            return outcome.failed(action_key, f"tool '{tool_name}' is not enabled on '{server_id}'")
        if entry.schema_changed:
            return outcome.failed(
                action_key,
                "tool schema changed since it was pinned; call "
                "mcp_servers(action='approve_schema') to review and re-approve it",
            )

        arguments = _normalize_playwright_args(server_id, tool_name, arguments)
        if self._needs_confirmation(cfg, entry):
            if confirm.pending_title():
                return outcome.failed(
                    action_key,
                    "another confirmation is already waiting on the HUD; resolve it first",
                )
            try:
                raw_summary = json.dumps(arguments, sort_keys=True, ensure_ascii=True)
            except Exception:
                raw_summary = str(arguments)
            safe_args = runtime_log.sanitize_text(raw_summary, max_len=_MAX_CONFIRM_DETAIL_CHARS)
            return confirm.request(
                key=f"mcp-{server_id}-{tool_name}"[:48],
                title=f"MCP: {server_id}.{tool_name}",
                detail=f"Server: {server_id}\nTool: {tool_name}\nArgs: {safe_args}",
                run=lambda: self._execute_tool_now(server_id, tool_name, arguments),
            )
        return self._execute_tool_now(server_id, tool_name, arguments)

    def _execute_tool_now(self, server_id: str, tool_name: str, arguments: dict[str, Any]) -> str:
        action_key = f"mcp:{server_id}.{tool_name}"
        with self._lock:
            state = self._states.get(server_id)
            cfg = self._configs.get(server_id)
            entry = state.tools.get(tool_name) if state else None
            max_out = self._max_output_chars
        if (
            state is None
            or cfg is None
            or entry is None
            or not state.connected
            or state.session is None
        ):
            return outcome.failed(action_key, f"MCP server '{server_id}' is not connected")
        if entry.schema_changed:
            return outcome.failed(action_key, "tool schema changed since approval")
        loop = self._loop
        if loop is None or not loop.is_running():
            return outcome.failed(action_key, "MCP runtime loop is not running")

        deadline = time.monotonic() + cfg.timeout_s + 5.0

        async def _invoke() -> Any:
            lock = state.call_lock
            if lock is None:
                if time.monotonic() >= deadline:
                    raise asyncio.TimeoutError("MCP tool call expired before execution")
                return await state.session.call_tool(
                    tool_name,
                    arguments,
                    read_timeout_seconds=cfg.timeout_s,
                )
            async with lock:
                # The caller may have timed out while this invocation waited
                # behind another call. Never start a stale side effect.
                if time.monotonic() >= deadline:
                    raise asyncio.TimeoutError("MCP tool call expired while queued")
                return await state.session.call_tool(
                    tool_name,
                    arguments,
                    read_timeout_seconds=cfg.timeout_s,
                )

        fut = asyncio.run_coroutine_threadsafe(_invoke(), loop)
        try:
            res = fut.result(timeout=cfg.timeout_s + 5.0)
        except TimeoutError as exc:
            fut.cancel()
            safe_err = runtime_log.sanitize_text(str(exc) or type(exc).__name__, max_len=240)
            self._rlog.warning(
                f"MCP tool call failed (server={server_id}, tool={tool_name}, error={safe_err})"
            )
            return outcome.failed(action_key, safe_err)
        except Exception as exc:
            safe_err = runtime_log.sanitize_text(str(exc) or type(exc).__name__, max_len=240)
            self._rlog.warning(
                f"MCP tool call failed (server={server_id}, tool={tool_name}, error={safe_err})"
            )
            return outcome.failed(action_key, safe_err)

        formatted = _format_tool_result(server_id, tool_name, res, max_output_chars=max_out)
        if bool(getattr(res, "is_error", False)):
            arg_keys = ",".join(sorted(str(k) for k in arguments.keys()))[:80]
            err_preview = runtime_log.sanitize_text(formatted, max_len=240)
            self._rlog.warning(
                f"MCP tool returned error (server={server_id}, tool={tool_name}, "
                f"arg_keys=[{arg_keys}], detail={err_preview})"
            )
        return formatted

    def _handle_list_tools(self, args: dict[str, Any]) -> str:
        srv_filter = str(args.get("server") or "").strip().lower()
        query = str(args.get("query") or "").strip().lower()
        try:
            limit = max(1, min(50, int(args.get("limit", 20))))
        except (TypeError, ValueError):
            limit = 20

        items: list[dict[str, Any]] = []
        with self._lock:
            for sid in sorted(self._states.keys()):
                if srv_filter and sid != srv_filter:
                    continue
                st = self._states[sid]
                if not st.connected:
                    continue
                for tname in sorted(st.tools.keys()):
                    entry = st.tools[tname]
                    haystack = f"{tname} {entry.description}".lower()
                    if query and query not in haystack:
                        continue
                    props = list(((entry.input_schema or {}).get("properties") or {}).keys())[:12]
                    items.append(
                        {
                            "server": sid,
                            "tool": tname,
                            "direct": entry.exposed_direct,
                            "read_only": entry.annotations.get("read_only_hint") is True,
                            "destructive": entry.annotations.get("destructive_hint") is True,
                            "schema_changed": entry.schema_changed,
                            "params": props,
                            "desc": " ".join(entry.description.split())[:140],
                        }
                    )
                    if len(items) >= limit:
                        break
                if len(items) >= limit:
                    break
        if not items:
            return outcome.done("mcp_list_tools", count=0, tools="[]")
        payload = json.dumps(items, ensure_ascii=True, separators=(",", ":"))
        scrubbed = runtime_log.sanitize_text(payload, max_len=self._max_output_chars)
        return f"{outcome.done('mcp_list_tools', count=len(items))}\n{outcome.untrusted('mcp_catalog', scrubbed)}"

    def _handle_servers_admin(self, args: dict[str, Any]) -> str:
        action = str(args.get("action") or "").strip().lower()
        sid = str(args.get("server") or "").strip().lower()
        tool_name = str(args.get("tool") or "").strip()

        if action == "status":
            rows: list[dict[str, Any]] = []
            with self._lock:
                all_ids = sorted(set(self._configs.keys()) | set(self._config_errors.keys()))
                for cid in all_ids:
                    if cid in self._config_errors:
                        rows.append(
                            {
                                "server": cid,
                                "enabled": False,
                                "status": "config_error",
                                "error": self._config_errors[cid],
                            }
                        )
                        continue
                    cfg = self._configs[cid]
                    st = self._states.get(cid)
                    changed = sum(1 for e in st.tools.values() if e.schema_changed) if st else 0
                    rows.append(
                        {
                            "server": cid,
                            "preset": cfg.preset or None,
                            "transport": cfg.transport,
                            "mode": cfg.mode,
                            "enabled": cfg.enabled,
                            "status": st.status
                            if st
                            else ("pending" if cfg.enabled else "disabled"),
                            "tools": len(st.tools) if st else 0,
                            "schema_changed": changed,
                            "error": st.last_error if st and st.last_error else None,
                        }
                    )
            return outcome.done(
                "mcp_servers",
                op="status",
                servers=json.dumps(rows, ensure_ascii=True, separators=(",", ":")),
            )

        if not sid:
            return outcome.failed("mcp_servers", "server id is required")

        if action == "reconnect":
            raw_servers = self._config_loader() or {}
            raw = raw_servers.get(sid)
            if not isinstance(raw, Mapping):
                return outcome.failed("mcp_servers", f"MCP server '{sid}' is not configured")
            try:
                cfg = parse_server_config(sid, raw, require_secrets=bool(raw.get("enabled", False)))
            except Exception as exc:
                return outcome.failed(
                    "mcp_servers", runtime_log.sanitize_text(str(exc), max_len=240)
                )
            with self._lock:
                self._configs[sid] = cfg
                self._config_errors.pop(sid, None)
                st = self._states.get(sid)
            if not cfg.enabled:
                return outcome.failed("mcp_servers", f"MCP server '{sid}' is disabled")
            loop = self._ensure_loop()
            if loop is None:
                return outcome.failed("mcp_servers", "MCP runtime loop is not available")
            if st is not None and st.stop_event is not None:
                loop.call_soon_threadsafe(st.stop_event.set)
                with self._lock:
                    self._states.pop(sid, None)
            self._schedule_server(cfg, loop)
            return outcome.started("mcp_servers", op="reconnect", server=sid)

        if action == "disable":
            self._server_enabled_saver(sid, False)
            with self._lock:
                st = self._states.get(sid)
                if sid in self._configs:
                    self.reload_config()
                self._rebuild_direct_map_locked()
            if st is not None and st.stop_event is not None and self._loop is not None:
                try:
                    self._loop.call_soon_threadsafe(st.stop_event.set)
                except RuntimeError:
                    pass
            return outcome.done("mcp_servers", op="disable", server=sid)

        if action == "enable":
            if confirm.pending_title():
                return outcome.failed(
                    "mcp_servers",
                    "another confirmation is already waiting on the HUD; resolve it first",
                )
            return confirm.request(
                key=f"mcp-enable-{sid}"[:48],
                title=f"Enable MCP server: {sid}",
                detail=f"Allow OpenAgent to connect to configured MCP server '{sid}'?",
                run=lambda: self._confirm_enable(sid),
            )

        if action == "approve_schema":
            if not tool_name:
                return outcome.failed("mcp_servers", "tool name is required for approve_schema")
            with self._lock:
                st = self._states.get(sid)
                entry = st.tools.get(tool_name) if st else None
            if entry is None:
                return outcome.failed("mcp_servers", f"tool '{tool_name}' not found on '{sid}'")
            if not entry.schema_changed:
                return outcome.done("mcp_servers", op="approve_schema", server=sid, tool=tool_name)
            if confirm.pending_title():
                return outcome.failed(
                    "mcp_servers",
                    "another confirmation is already waiting on the HUD; resolve it first",
                )
            safe_desc = runtime_log.sanitize_text(entry.description, max_len=180)
            return confirm.request(
                key=f"mcp-pin-{sid}-{tool_name}"[:48],
                title=f"Re-approve MCP tool: {sid}.{tool_name}",
                detail=(
                    f"Schema changed.\nNew digest: {entry.digest[:16]}...\nDescription: {safe_desc}"
                ),
                run=lambda: self._confirm_repin(sid, tool_name, entry.digest),
            )

        return outcome.failed(
            "mcp_servers",
            f"unsupported action '{action}' (expected status, reconnect, enable, disable, approve_schema)",
        )

    def _confirm_enable(self, sid: str) -> str:
        self._server_enabled_saver(sid, True)
        self.reload_config()
        with self._lock:
            cfg = self._configs.get(sid)
        if cfg is None:
            return outcome.failed("mcp_servers", f"MCP server '{sid}' config is invalid")
        self.start()
        return outcome.done("mcp_servers", op="enable", server=sid)

    def _confirm_repin(self, sid: str, tool_name: str, digest: str) -> str:
        self._pin_saver(sid, tool_name, digest)
        with self._lock:
            st = self._states.get(sid)
            entry = st.tools.get(tool_name) if st else None
            if entry is not None and entry.digest == digest:
                entry.schema_changed = False
            self._rebuild_direct_map_locked()
        return outcome.done("mcp_servers", op="approve_schema", server=sid, tool=tool_name)
