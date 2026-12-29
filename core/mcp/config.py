"""Validation, presets, env-var expansion, and SSRF checks for MCP servers."""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from core import runtime_log

_SERVER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_ENV_REF_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_SENSITIVE_QUERY_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "key",
        "token",
        "access_token",
        "auth",
        "auth_token",
        "bearer",
        "secret",
        "client_secret",
        "password",
        "passwd",
    }
)
_VALID_TRANSPORTS = frozenset({"stdio", "streamable_http", "sse"})
_VALID_MODES = frozenset({"direct", "lazy"})
_VALID_CONFIRM_MODES = frozenset({"destructive", "write", "all", "explicit"})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

DEFAULT_TIMEOUT_S = 20.0
MIN_TIMEOUT_S = 2.0
MAX_TIMEOUT_S = 120.0
DEFAULT_CONNECT_TIMEOUT_S = 25.0
MIN_CONNECT_TIMEOUT_S = 2.0
MAX_CONNECT_TIMEOUT_S = 60.0

# Conservative fallback matching mcp.client.stdio.DEFAULT_INHERITED_ENV_VARS so
# secret keys like GEMINI_API_KEY / OPENAI_API_KEY never leak to child servers.
_FALLBACK_INHERITED_ENV_VARS: tuple[str, ...] = (
    "APPDATA",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "LANG",
    "LC_ALL",
    "LOCALAPPDATA",
    "PATH",
    "PATHEXT",
    "PROCESSOR_ARCHITECTURE",
    "SHELL",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "USER",
    "USERNAME",
    "USERPROFILE",
)

# Verified preset defaults (all disabled until the user explicitly enables them).
MCP_SERVER_PRESETS: dict[str, dict[str, Any]] = {
    "chrome-devtools": {
        "preset": "chrome-devtools",
        "enabled": False,
        "transport": "stdio",
        "command": "npx",
        "args": ["-y", "chrome-devtools-mcp@1.17.0", "--autoConnect"],
        "mode": "direct",
        "confirm_mode": "destructive",
        "require_confirm": ["evaluate_script"],
        "enabled_tools": [],
        "disabled_tools": [],
        "timeout_s": 20.0,
        "connect_timeout_s": 30.0,
    },
    "github": {
        "preset": "github",
        "enabled": False,
        "transport": "streamable_http",
        "url": "https://api.githubcopilot.com/mcp/",
        "headers": {"Authorization": "Bearer ${GITHUB_MCP_TOKEN}"},
        "mode": "lazy",
        "confirm_mode": "write",
        "require_confirm": [],
        "enabled_tools": [],
        "disabled_tools": [],
        "timeout_s": 30.0,
        "connect_timeout_s": 25.0,
        "allow_insecure_http": False,
        "allow_private_network": False,
    },
}

ResolverFn = Callable[[str, int], list[str]]


class MCPConfigError(ValueError):
    """Raised when an MCP server configuration is invalid or unsafe."""


@dataclass(frozen=True)
class ServerConfig:
    server_id: str
    preset: str = ""
    enabled: bool = False
    transport: str = "stdio"
    mode: str = "direct"
    confirm_mode: str = "destructive"
    require_confirm: frozenset[str] = field(default_factory=frozenset)
    enabled_tools: frozenset[str] = field(default_factory=frozenset)
    disabled_tools: frozenset[str] = field(default_factory=frozenset)
    timeout_s: float = DEFAULT_TIMEOUT_S
    connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S
    command: str = ""
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict, repr=False)
    cwd: str | None = None
    url: str = ""
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    allow_insecure_http: bool = False
    allow_private_network: bool = False

    @property
    def is_chrome_devtools(self) -> bool:
        return self.server_id == "chrome-devtools" or self.preset == "chrome-devtools"


def get_preset(name: str) -> dict[str, Any] | None:
    """Return a deep-enough copy of a named MCP server preset, or None."""
    base = MCP_SERVER_PRESETS.get(str(name or "").strip().lower())
    if base is None:
        return None
    out: dict[str, Any] = {}
    for k, v in base.items():
        if isinstance(v, list):
            out[k] = list(v)
        elif isinstance(v, dict):
            out[k] = dict(v)
        else:
            out[k] = v
    return out


def _clamp_float(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if num != num:  # NaN guard
        return default
    return max(lo, min(hi, num))


def _check_no_control_chars(value: str, label: str) -> str:
    if _CONTROL_CHAR_RE.search(value):
        raise MCPConfigError(f"{label} contains invalid control characters.")
    return value


def _str_set(value: Any, label: str) -> frozenset[str]:
    if value is None:
        return frozenset()
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise MCPConfigError(f"{label} must be a list of strings.")
    out: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            raise MCPConfigError(f"{label} entries must be strings.")
        cleaned = _check_no_control_chars(item.strip(), label)
        if cleaned:
            out.add(cleaned)
    return frozenset(out)


def _expand_env_refs(
    value: str,
    *,
    label: str,
    environ: Mapping[str, str],
) -> str:
    """Expand `${VAR}` references strictly; fail closed if any variable is unset."""
    _check_no_control_chars(value, label)

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        resolved = environ.get(var_name)
        if not resolved:
            raise MCPConfigError(f"Missing required environment variable '{var_name}' for {label}.")
        if _CONTROL_CHAR_RE.search(resolved):
            raise MCPConfigError(f"Environment variable '{var_name}' contains control characters.")
        runtime_log.register_secret(resolved)
        return resolved

    return _ENV_REF_RE.sub(_replace, value)


def _register_header_secret(value: str) -> None:
    stripped = value.strip()
    low = stripped.lower()
    if low.startswith("bearer "):
        token = stripped[7:].strip()
        runtime_log.register_secret(token)
    elif low.startswith("basic "):
        token = stripped[6:].strip()
        runtime_log.register_secret(token)
    runtime_log.register_secret(stripped)


def _default_resolver(hostname: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            ips.append(str(sockaddr[0]))
    return ips


def validate_remote_url(
    url: str,
    *,
    allow_insecure_http: bool = False,
    allow_private_network: bool = False,
    resolver: ResolverFn | None = None,
) -> str:
    """Validate an MCP HTTP/SSE URL against scheme, credential, and SSRF rules."""
    cleaned = _check_no_control_chars(str(url or "").strip(), "url")
    if not cleaned:
        raise MCPConfigError("Remote MCP server URL is required.")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise MCPConfigError("Remote MCP server URL must use https:// or http://.")
    if parsed.username or parsed.password:
        raise MCPConfigError("Remote MCP server URL must not contain embedded credentials.")
    if parsed.fragment:
        raise MCPConfigError("Remote MCP server URL must not contain a URL fragment.")
    hostname = (parsed.hostname or "").strip().lower()
    if not hostname:
        raise MCPConfigError("Remote MCP server URL must include a hostname.")
    for q_key, _q_val in parse_qsl(parsed.query, keep_blank_values=True):
        if q_key.strip().lower() in _SENSITIVE_QUERY_KEYS:
            raise MCPConfigError(
                "Remote MCP server URL must not place credentials in query parameters."
            )

    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise MCPConfigError("Remote MCP server URL has an invalid port.") from exc

    is_loopback_name = hostname in _LOOPBACK_HOSTS
    if scheme == "http" and not is_loopback_name and not allow_insecure_http:
        raise MCPConfigError(
            "Plain http:// is only allowed for loopback hosts unless allow_insecure_http is true."
        )

    resolve_fn = resolver or _default_resolver
    try:
        raw_ips = resolve_fn(hostname, port)
    except OSError as exc:
        raise MCPConfigError("Remote MCP server hostname could not be resolved.") from exc
    if not raw_ips:
        raise MCPConfigError("Remote MCP server hostname resolved to no addresses.")

    for raw_ip in raw_ips:
        try:
            ip = ipaddress.ip_address(raw_ip.split("%", 1)[0])
        except ValueError as exc:
            raise MCPConfigError("Remote MCP server resolved to an invalid IP address.") from exc
        if ip.is_loopback:
            continue
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise MCPConfigError("Remote MCP server URL resolves to a blocked network address.")
        if ip.is_private and not allow_private_network:
            raise MCPConfigError(
                "Remote MCP server URL resolves to a private network address; "
                "set allow_private_network=true if intended."
            )
        if not ip.is_global and not (ip.is_private and allow_private_network):
            raise MCPConfigError("Remote MCP server URL resolves to a non-global address.")

    return cleaned


def inherited_env_names() -> tuple[str, ...]:
    """Return safe baseline env var names using the SDK constant when available."""
    try:
        from mcp.client import stdio as _mcp_stdio

        names = getattr(_mcp_stdio, "DEFAULT_INHERITED_ENV_VARS", None)
        if names:
            return tuple(str(n) for n in names)
    except Exception:
        pass
    return _FALLBACK_INHERITED_ENV_VARS


def build_stdio_env(
    extra_env: Mapping[str, str],
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Construct a minimal child env containing only safe OS vars + explicit config env."""
    src = os.environ if environ is None else environ
    out: dict[str, str] = {}
    for var in inherited_env_names():
        val = src.get(var)
        if val is not None:
            out[var] = val
    for k, v in extra_env.items():
        out[k] = v
    return out


def parse_server_config(
    server_id: str,
    raw: Mapping[str, Any],
    *,
    environ: Mapping[str, str] | None = None,
    resolver: ResolverFn | None = None,
    require_secrets: bool = True,
) -> ServerConfig:
    """Validate and normalize one server config dict (merging its preset if set)."""
    sid = str(server_id or "").strip().lower()
    if not _SERVER_ID_RE.fullmatch(sid):
        raise MCPConfigError("Server id must match ^[a-z0-9][a-z0-9_-]{0,23}$.")
    if not isinstance(raw, Mapping):
        raise MCPConfigError(f"Configuration for MCP server '{sid}' must be an object.")

    preset_name = str(raw.get("preset") or "").strip().lower()
    merged: dict[str, Any] = {}
    if preset_name:
        preset = get_preset(preset_name)
        if preset is None:
            raise MCPConfigError(f"Unknown MCP server preset '{preset_name}'.")
        merged.update(preset)
    merged.update(dict(raw))

    enabled = bool(merged.get("enabled", False))
    transport = str(merged.get("transport") or "stdio").strip().lower()
    if transport not in _VALID_TRANSPORTS:
        raise MCPConfigError(f"Unsupported MCP transport '{transport}' for server '{sid}'.")

    mode = str(merged.get("mode") or "direct").strip().lower()
    if mode not in _VALID_MODES:
        raise MCPConfigError(f"Unsupported MCP mode '{mode}' for server '{sid}'.")

    confirm_mode = str(merged.get("confirm_mode") or "destructive").strip().lower()
    if confirm_mode not in _VALID_CONFIRM_MODES:
        raise MCPConfigError(f"Unsupported confirm_mode '{confirm_mode}' for server '{sid}'.")

    require_confirm = _str_set(merged.get("require_confirm"), "require_confirm")
    enabled_tools = _str_set(merged.get("enabled_tools"), "enabled_tools")
    disabled_tools = _str_set(merged.get("disabled_tools"), "disabled_tools")
    timeout_s = _clamp_float(
        merged.get("timeout_s"), DEFAULT_TIMEOUT_S, MIN_TIMEOUT_S, MAX_TIMEOUT_S
    )
    connect_timeout_s = _clamp_float(
        merged.get("connect_timeout_s"),
        DEFAULT_CONNECT_TIMEOUT_S,
        MIN_CONNECT_TIMEOUT_S,
        MAX_CONNECT_TIMEOUT_S,
    )
    allow_insecure_http = bool(merged.get("allow_insecure_http", False))
    allow_private_network = bool(merged.get("allow_private_network", False))
    env_map = os.environ if environ is None else environ

    command = ""
    args: tuple[str, ...] = ()
    env_out: dict[str, str] = {}
    cwd_out: str | None = None
    url_out = ""
    headers_out: dict[str, str] = {}

    if transport == "stdio":
        raw_cmd = merged.get("command")
        if not isinstance(raw_cmd, str) or not raw_cmd.strip():
            raise MCPConfigError(f"MCP server '{sid}' requires a non-empty stdio command.")
        command = _check_no_control_chars(raw_cmd.strip(), "command")

        raw_args = merged.get("args", [])
        if not isinstance(raw_args, (list, tuple)):
            raise MCPConfigError(f"MCP server '{sid}' args must be a list of strings.")
        parsed_args: list[str] = []
        for item in raw_args:
            if not isinstance(item, str):
                raise MCPConfigError(f"MCP server '{sid}' args entries must be strings.")
            parsed_args.append(_check_no_control_chars(item, "args"))
        args = tuple(parsed_args)

        raw_env = merged.get("env")
        if raw_env is not None:
            if not isinstance(raw_env, Mapping):
                raise MCPConfigError(f"MCP server '{sid}' env must be an object.")
            for k, v in raw_env.items():
                if not isinstance(k, str) or not _ENV_KEY_RE.fullmatch(k):
                    raise MCPConfigError(f"Invalid env variable name for MCP server '{sid}'.")
                if not isinstance(v, str):
                    raise MCPConfigError(f"Env value for '{k}' on server '{sid}' must be a string.")
                if require_secrets:
                    expanded = _expand_env_refs(v, label=f"{sid}.env.{k}", environ=env_map)
                else:
                    expanded = _check_no_control_chars(v, f"{sid}.env.{k}")
                env_out[k] = expanded

        raw_cwd = merged.get("cwd")
        if raw_cwd is not None and str(raw_cwd).strip():
            if not isinstance(raw_cwd, str):
                raise MCPConfigError(f"MCP server '{sid}' cwd must be a string.")
            cwd_str = _check_no_control_chars(raw_cwd.strip(), "cwd")
            cwd_path = Path(cwd_str)
            if cwd_path.is_symlink():
                raise MCPConfigError(f"MCP server '{sid}' cwd must not be a symlink.")
            resolved_cwd = cwd_path.resolve()
            if not resolved_cwd.is_dir():
                raise MCPConfigError(f"MCP server '{sid}' cwd directory does not exist.")
            cwd_out = str(resolved_cwd)
    else:
        raw_url = str(merged.get("url") or "").strip()
        if require_secrets or enabled:
            url_out = validate_remote_url(
                raw_url,
                allow_insecure_http=allow_insecure_http,
                allow_private_network=allow_private_network,
                resolver=resolver,
            )
        else:
            url_out = _check_no_control_chars(raw_url, "url")

        raw_headers = merged.get("headers")
        if raw_headers is not None:
            if not isinstance(raw_headers, Mapping):
                raise MCPConfigError(f"MCP server '{sid}' headers must be an object.")
            for k, v in raw_headers.items():
                if not isinstance(k, str) or not k.strip():
                    raise MCPConfigError(f"Invalid header name for MCP server '{sid}'.")
                hk = _check_no_control_chars(k.strip(), "header name")
                if not isinstance(v, str):
                    raise MCPConfigError(
                        f"Header value for '{hk}' on server '{sid}' must be a string."
                    )
                if require_secrets:
                    hv = _expand_env_refs(v, label=f"{sid}.headers.{hk}", environ=env_map)
                    _register_header_secret(hv)
                else:
                    hv = _check_no_control_chars(v, f"{sid}.headers.{hk}")
                headers_out[hk] = hv

    return ServerConfig(
        server_id=sid,
        preset=preset_name,
        enabled=enabled,
        transport=transport,
        mode=mode,
        confirm_mode=confirm_mode,
        require_confirm=require_confirm,
        enabled_tools=enabled_tools,
        disabled_tools=disabled_tools,
        timeout_s=timeout_s,
        connect_timeout_s=connect_timeout_s,
        command=command,
        args=args,
        env=env_out,
        cwd=cwd_out,
        url=url_out,
        headers=headers_out,
        allow_insecure_http=allow_insecure_http,
        allow_private_network=allow_private_network,
    )


def load_server_configs(
    raw_servers: Mapping[str, Any],
    *,
    environ: Mapping[str, str] | None = None,
    resolver: ResolverFn | None = None,
) -> tuple[dict[str, ServerConfig], dict[str, str]]:
    """Parse all configured MCP servers; returns (valid_configs, errors_by_id)."""
    configs: dict[str, ServerConfig] = {}
    errors: dict[str, str] = {}
    for sid, raw in raw_servers.items():
        if not isinstance(sid, str):
            continue
        enabled = isinstance(raw, Mapping) and bool(raw.get("enabled", False))
        try:
            cfg = parse_server_config(
                sid,
                raw,
                environ=environ,
                resolver=resolver,
                require_secrets=enabled,
            )
            configs[cfg.server_id] = cfg
        except MCPConfigError as exc:
            safe_id = sid.strip().lower()[:24] or "invalid"
            errors[safe_id] = runtime_log.sanitize_text(str(exc), max_len=240)
    return configs, errors
