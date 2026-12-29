# API Reference & Interfaces

This document provides technical documentation of the internal APIs, provider interfaces, plugin architectures, and dashboard HTTP/WebSocket endpoints in **openagent**.

---

## 1. Provider Interfaces (`providers/base.py`)

All pluggable AI providers adhere to protocols and declarations in `providers/base.py`.

### Provider Declaration Schema
Every provider module declares a `PROVIDER` metadata dictionary and an `available()` function:

```python
from importlib.util import find_spec

PROVIDER = {
    "id": "openai_compat",              # Unique, stable, stored in config
    "kind": "llm",                       # Options: "llm" | "stt" | "tts" | "engine"
    "label": "OpenAI-compatible",        # Display label for GUI settings
    "hint": "Ollama · LM Studio · Groq · DeepSeek · OpenRouter · vLLM",
    "requires": ("httpx",),              # Dependencies checked via find_spec
    "install": "httpx",                  # Package installed by one-click button
    "needs": (
        Field("base_url", "Base URL", default="http://localhost:11434/v1"),
        Field("model", "Model"),
        Field("api_key", "API key", kind="secret", required=False),
    ),
    "caps": {"tools": True, "tool_format": "openai", "max_tools": 12},
    "factory": _make,                    # Called once, lazily, on first use
}

def available() -> bool:
    """True when this provider can be built.
    
    The registry does not inspect PROVIDER['requires'] automatically; it calls
    available() (defaulting to True if omitted). Using find_spec verifies
    dependencies without incurring heavy import latency or startup crashes.
    """
    return all(find_spec(pkg) is not None for pkg in PROVIDER["requires"])
```

### Core Provider Protocols

#### 1. `LLM` (`providers/base.py`)
```python
class LLM(Protocol):
    """Text in, text out, with tools."""
    caps: dict

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        *,
        stream: bool = True,
    ) -> AsyncIterator[dict]:
        """Yields {"text": str} and/or {"tool_calls": [FunctionCall, ...]}."""
        ...
```

#### 2. `STT` (`providers/base.py`)
```python
class STT(Protocol):
    """Audio in, text out."""
    caps: dict

    async def transcribe(
        self,
        pcm: bytes,
        sample_rate: int = 16000,
        language: str = "",
    ) -> str:
        """Transcribe raw PCM audio to text."""
        ...
```

#### 3. `TTS` (`providers/base.py`)
```python
class TTS(Protocol):
    """Text in, 24 kHz mono PCM out."""
    caps: dict

    async def speak(
        self,
        text: str,
        voice: str = "",
    ) -> AsyncIterator[bytes]:
        """Synthesize text into chunks of 24 kHz mono PCM audio."""
        ...
```

---

## 2. Plugin & Action System

### Plugin Specification (`plugins/<plugin_name>.py`)
Plugins are single-file extensions dropped into `plugins/`. They are loaded dynamically without modifying application configuration:

```python
PLUGIN = {
    "name": "example_tool",
    "description": "Performs a specific task and returns a brief spoken summary.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "query": {
                "type": "STRING",
                "description": "Input parameter for the operation"
            }
        },
        "required": ["query"]
    }
}

def run(parameters: dict, player=None, session_memory=None) -> str:
    """Execute plugin work on a worker thread.

    Args:
        parameters: Parsed argument dictionary from the LLM.
        player: JarvisUI instance providing thread-safe GUI calls.
        session_memory: Dict containing per-session scratch memory.

    Returns:
        A short plain-text sentence that the assistant speaks aloud.
    """
    query = parameters.get("query", "")
    if player:
        player.write_log(f"Running example tool for: {query}")
    return f"Completed execution for {query}."
```

### Thread-Safe UI Bridge (`player` / `JarvisUI`)
Worker threads and plugins **must never create or modify Qt widgets directly**. Instead, invoke thread-safe methods on `player`:

| Method Signature | UI Effect |
|---|---|
| `player.write_log(text: str)` | Appends a timestamped line to the HUD log panel. |
| `player.show_content(title: str, text: str)` | Displays formatted text or report in the lower content panel. |
| `player.show_quiz(topic: str, questions: list[dict], grade=None)` | Renders an interactive quiz dialog on the Qt main thread. |
| `player.show_review(title: str, summary: str, findings: list)` | Displays a structured review view. |
| `player.show_video(source: str, title: str = "")` | Plays a video file or stream in the HUD media viewport. |

### Multi-Server MCP Client (`core/mcp/`)
OpenAgent integrates multiple external MCP servers (`stdio`, Streamable HTTP, and explicit legacy SSE) through `MCPManager` (`core/mcp/manager.py`), lazy-instantiated in `main.py` only when `config/api_keys.json` contains `mcp_servers`. Declarations feed both Gemini Live and `providers/engine_pipeline.py` (converted by `providers/schema.py` to OpenAI, Anthropic, and prompt dialects).

- **Direct namespaced tools**: Connected enabled servers in `mode="direct"` expose tools as `mcp__<server>__<tool>` (sanitized to `^[a-zA-Z_][a-zA-Z0-9_]{0,63}$` with collision-safe SHA-256 suffix truncation), up to `mcp_settings.max_direct_tools` (default `80`).
- **Meta-tools** (registered whenever at least one server is configured):
  - `mcp_list_tools(server="", query="", limit=20)` — searches tools across connected direct and lazy servers (capped at `1–50`).
  - `mcp_call_tool(server, tool, arguments={})` — invokes any enabled tool through the same schema-pin, confirmation, timeout, and untrusted-output pipeline.
  - `mcp_servers(action, server="", tool="")` — `status`, `reconnect`, `disable`, `enable` (HUD-confirmed via `core/confirm.py`), and `approve_schema` (HUD-confirmed re-pin after a schema change).
- **Presets (`MCP_SERVER_PRESETS`, disabled by default)**:
  - `chrome-devtools`: `stdio` (`npx -y chrome-devtools-mcp@1.17.0 --autoConnect`), `mode="direct"`, `confirm_mode="destructive"`, `require_confirm=["evaluate_script"]`. While enabled, `disabled_builtin_tools()` automatically hides and blocks `actions/browser_control.py` so the two tools do not collide on Chrome. Note: CDP-based tools interact with web pages and tabs, not native Chrome UI such as the Bookmarks Bar.
  - `github`: `streamable_http` (`https://api.githubcopilot.com/mcp/` with `Authorization: Bearer ${GITHUB_MCP_TOKEN}`), `mode="lazy"`, `confirm_mode="write"`. Any other Streamable HTTP server (including Composio Tool Router endpoints) can be configured directly in `mcp_servers`.

### Built-in Browser Control Action (`actions/browser_control.py`)
Auto-discovered by `core/action_loader.py` (pure-literal `TOOL` metadata for AST lazy discovery; `browser_control` is `tier="core"`, `behavior="NON_BLOCKING"`, `scheduling="WHEN_IDLE"`). It wraps the optional official `browser-use==1.0.12` library (`Agent`, `Browser`, `ChatGoogle`):

- **Parameters**: `action` (`"run"` default | `"stop"` | `"close"` | `"status"`), `task` (required when `action="run"`), `browser` (optional, default `"chrome"`; supported: `chrome`, `chromium`, `edge`, `brave`, `opera`, `vivaldi`), `url` (optional `http`/`https` URL without embedded credentials), `max_steps` (`1–60`, default `25`), `timeout` (`15–600` seconds, default `180`).
- **Browser targeting**: Hybrid mode attaches to open Google Chrome via `Browser("chrome", keep_alive=True)` when Chrome remote debugging is live; otherwise launches a visible managed window (`headless=False`, `keep_alive=True`) using a dedicated OpenAgent profile directory (`%LOCALAPPDATA%\OpenAgent\browser-profiles\<browser>` on Windows, `~/Library/Application Support/OpenAgent/browser-profiles/<browser>` on macOS, or `$XDG_DATA_HOME/openagent/browser-profiles/<browser>` / `~/.local/share/openagent/browser-profiles/<browser>` on Linux). Non-Chromium browsers (e.g., Firefox, Safari) return `status=failed` because `browser-use` 1.0 uses CDP only.
- **Lifecycle & UI bridge**: Runs on one dedicated background event-loop thread (`ProactorEventLoop` on Windows), passes `reasoning="low"` to avoid excessive default `medium` thinking overhead, uses a zero-LLM direct CDP fast-path (`_run_fast_command`) for unambiguous single-step commands (`scroll down`/`up`/`top`/`bottom`, `back`, `forward`, `reload`), auto-cancels a still-running task when a new browser command arrives, uses `mode="ultrafast"` (`bu` accessibility-tree helpers) for managed windows with a dedicated daemon and `mode="default"` when attached to the user's open Chrome, skips `browser-use`'s cloud-oriented `provider_preflight()` check on free local launches, logs compact completion metrics (`status`, `duration_s`, `steps`, `mode`, `reused_agent`) to `openagent.log`, and reuses the warm `Agent`/REPL worker across follow-up completed tasks on the same session while clearing prior conversation/checkpoint state (discarding and closing the cached `Agent` on model/key rotation, errors, timeouts, `max_steps`, or cancellation). Streams sanitized step lines to `player.write_log(...)`, displays unwrapped sanitized results via `player.show_content(...)`, and announces completion via `player.request_say(...)` with `outcome.untrusted("web", ...)` fencing. `action="close"` closes the cached `Agent`/REPL and stops managed windows via `browser.stop()` while detaching from an attached user Chrome without closing it.

### Built-in Antigravity Plugin (`plugins/antigravity.py`)
On Windows, the `antigravity` plugin controls the **Antigravity App** (`target="app"`, default) or **Antigravity IDE** (`target="ide"`, explicit) using canonical executable-path matching, bounded UIA invocation when exposed, verified keyboard shortcuts, clipboard-preserving paste, in-memory window-scoped vision verification, and `shell=False` Git helpers (`plugins/_antigravity_git.py`).

- **Supported `action` values**: `open`, `status` (instant local UIA read including `current_project`, `current_project_path` when uniquely resolved, and `current_model` — never opens the terminal), `new_conversation`, `go_back`, `go_forward`, `switch_conversation`, `switch_project` (opens the composer-bar project pill right above `Message input` — never sidebar `Project options` — and keeps Antigravity's live `Search Projects` menu OPEN so the user can see folders; exact match selects it, partial/ambiguous matches keep it open and ask which one, missing project keeps it open and asks to create a new one inside `PROJECT` or another folder without touching Desktop, omitted name keeps it open, lists live projects, and asks), `create_project` (voice-confirmed; accepts optional `project` and `parent_dir`, defaults to `plugin_config["antigravity"]["default_project_dir"]` or `~/PROJECT` while rejecting Desktop, opens Antigravity's `Create Project` modal on `This Computer`, clicks `+ Add Folder`, and selects the folder in the `Open workspace` dialog), `switch_git_branch` (default for branch switching; accepts optional `repo_path`), `fork_conversation`, `switch_environment`, `start_voice_prompt` (clicks Antigravity's native `Record voice memo` / `Record Audio` [`Ctrl+M`] button while Jarvis stays in silent standby via `plugins/_antigravity_voice.py`), `finish_voice_prompt` (stops recording, strips trailing `"that's all <assistant>"` if present, and keeps the user's spoken prompt as-is without rewriting via Gemini or sending), `cancel_voice_prompt`, `draft_prompt` (`prompt_mode`: `"detailed"` or `"verbatim"`), `submit_prompt`, `set_model`, `set_thinking_effort`, `open_terminal`, `verify_project_path` (2-tier resolver for the active project or any named project: Tier 1 runs BFS symlink-safe lookup in `~/PROJECT`, optional `plugin_config.antigravity.search_roots`, and bounded depth-2 `Path.home()` dirs in milliseconds with `confirmed_in_antigravity=false`; pass `verify_in_terminal=true` to force Tier 2 Antigravity terminal + `gemini.FAST_REST` proof), `run_terminal_command`, and `launch_with_accessibility`.
- **Voice standby, draft-only & confirmation gates**: While `start_voice_prompt` is active, `main.py` suppresses speaker output and blocks **all** LLM-initiated tool calls (including `finish_voice_prompt` / `cancel_voice_prompt`) so pauses never cut off recording early; only Python's deterministic transcript matcher stops recording on `"that's all <assistant>"` / `"cancel prompt <assistant>"` variants (including Malayalam transliteration for default `"Jarvis"`). `draft_prompt` mirrors the composed prompt to `player.show_content(...)` and pastes it without pressing Enter; `finish_voice_prompt` mirrors the spoken prompt to `player.show_content(...)`, strips a trailing stop phrase only if present (leaving the composer untouched otherwise), and never rewrites it or presses Enter. `submit_prompt` and `create_project` use **voice-only confirmation gates** (asks out loud with no modal popup; executes only after Python verifies a spoken yes reply within 45s). `switch_git_branch` (both clean and dirty explicit `repo_path` plus missing `repo_path`, with `core.hooksPath` and `core.fsmonitor` disabled during Git calls), `fork_conversation`, less-restricted/remote/unknown `switch_environment`, `run_terminal_command`, and `launch_with_accessibility` require human approval through `core/confirm.py`.
- **File safety gate (`actions/file_controller.py`, `core/file_confirm.py`)**: Mutating actions (`create_folder`, `create_file`, `write`, `delete`, `move`, `copy`, `rename`) require an explicit `path` and never default to Desktop (missing `create_folder` paths suggest `~/PROJECT` when present); `create_folder`, `create_file`, `write`, and `delete` also require a Python-verified spoken yes/no permission reply before executing and bind an `os.lstat` target identity snapshot (rejecting symlinks and changed/replaced objects before mutating).
- **Cross-platform behavior**: On non-Windows systems, `run()` returns `status=failed` cleanly without raising or requiring Windows-only imports.

---

## 3. Remote Dashboard API (`dashboard/server.py`)

The dashboard listens on port **8000** by default. When `dashboard_https` is set to `true` and certificate setup succeeds, it serves HTTPS on port **8001**. A GET request to port 8000 is redirected to `https://<server_lan_ip>:8001` using the server's detected LAN IP rather than the request host. Consequently, local clients should connect directly to `https://localhost:8001`, tunnel clients should route traffic through their public tunnel endpoint forwarding to local port 8001, and API clients (including login POST requests) should target port 8001 (or the tunnel URL) directly instead of hitting the port 8000 GET redirector. If HTTPS is disabled (the default) or certificate setup fails, the dashboard serves plain HTTP on port **8000**.

### Authentication and transport

- The desktop **Remote Control** UI generates a short-lived pairing PIN. A fresh `DashboardServer` has no pending PIN until that UI action creates one.
- `POST /login` exchanges the PIN for a bearer session token.
- Authenticated HTTP endpoints require `Authorization: Bearer <session_token>`, except where an endpoint explicitly uses a device-token or query-token mechanism.
- The browser derives an AES-256-GCM command key with PBKDF2 when Web Crypto is available. If key derivation or encryption is unavailable, the browser sends the command as a `text` field instead. HTTPS protects either request in transit only when the server is actually serving HTTPS. Plain HTTP does not provide TLS protection.
- Dashboard responses sent with `send_json` rely on HTTPS transport when HTTPS is active; they are not wrapped in the command AES-GCM payload format.

### Pages and pairing

| Method | Path | Behavior |
|---|---|---|
| `GET` | `/` | Returns the dashboard application HTML. The page handles login state in the browser. |
| `GET` | `/login` | Returns the login page. |
| `POST` | `/login` | Accepts `{"pin": "A3K9M2P4"}`; a valid, unexpired PIN returns `{"ok": true, "token": "<session_token>"}`. Invalid or expired PINs return an authentication error. |
| `GET` | `/auto-login?key=<pin>` | QR-code login flow using the same short-lived pending PIN. |

### API endpoints

The following endpoints use the indicated authentication mechanism.

| Method | Path | Authentication | Request | Success response / behavior |
|---|---|---|---|---|
| `POST` | `/api/command` | Bearer session token | JSON with `{"text": "…"}` or `{"enc": "<base64 AES-GCM payload>"}` | Queues the command and returns `{"ok": true}`. |
| `POST` | `/api/wake` | Bearer session token | No body required | Wakes the assistant and returns `{"ok": true}`. |
| `POST` | `/api/device-login` | Previously issued device token in JSON | `{"device_token": "…"}` | Reissues a session token and session key for a device token known to the running server. |
| `POST` | `/api/revoke-devices` | Bearer session token | No body required | Revokes remembered device sessions and returns counts. |
| `GET` | `/api/files` | Bearer session token | No body required | Returns the files currently in the dashboard upload directory. |
| `POST` | `/api/upload` | Bearer session token | `multipart/form-data` with a `file` field | Stores an upload (maximum 500 MB) and returns `{"ok": true, "name": "…", "size": 123}`. Requires `python-multipart`; otherwise the endpoint returns HTTP 503. |

### File download

- `GET /uploads/{filename}?token=<session_token>` downloads a file from the upload directory. This route uses the `token` query parameter because a browser download link cannot attach a custom Authorization header.

### WebSockets

- `WebSocket /ws?token=<session_token>` is the registered dashboard event socket. The `token` query parameter must contain a valid session token; otherwise the server closes the connection.
- `WebSocket /ws/phone-audio?token=<session_token>` is the authenticated phone-audio input socket.
