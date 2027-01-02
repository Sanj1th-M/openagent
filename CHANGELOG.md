# Changelog

All notable changes to **openagent** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Package versions follow [PEP 440](https://peps.python.org/pep-0440/); the canonical version `57.0` is declared in `pyproject.toml`.

---

## [Unreleased]

### Added
- Tiered quiet micro-actions (`quiet_micro_actions`, default `true` in `memory/config_manager.py`, enforced via `core/prompt.txt`, `actions/computer_settings.py`, `core/mcp/`, `main.py`, and `providers/engine_pipeline.py`): repeatable micro-actions (scroll, volume/brightness/mute, media keys, tab switching, zoom, keypresses, window snap, and `chrome-devtools` MCP `click`/`hover`/`drag`/`fill`/`fill_form`/`press_key`/`type_text`/`select_page`/`resize_page`) execute silently (`scheduling="SILENT"` + `"silent": true`) on verified `status=done`, while app opens, bigger actions, errors, unverified results, doubts, and confirmations always speak.
- Multi-server MCP client (`core/mcp/`: `config.py`, `schema.py`, `manager.py`) powered by `mcp>=2.0,<3` and `httpx2>=2.10.0,<3`: supports `stdio`, Streamable HTTP, and explicit legacy SSE transports on a dedicated background event-loop thread (`ProactorEventLoop` on Windows), hybrid exposure (direct `mcp__<server>__<tool>` tools within a global cap plus lazy `mcp_list_tools` / `mcp_call_tool` / `mcp_servers` meta-tools), disabled-by-default `chrome-devtools` (`chrome-devtools-mcp@1.17.0` with `--autoConnect`) and `github` (`https://api.githubcopilot.com/mcp/`, lazy mode) presets, Gemini/OpenAI/Anthropic/prompt schema sanitization via `providers/schema.py`, and automatic `browser_control` disabling when the `chrome-devtools` MCP server is enabled.
- Browser control action (`actions/browser_control.py`) powered by the optional official `browser-use==1.0.12` package (`Agent`, `Browser`, `ChatGoogle`): defaults to Google Chrome in hybrid mode (attaches to open Chrome when remote debugging is active, otherwise launches a visible managed window with a persistent per-browser profile), supports installed Chromium-family browsers (`chrome`, `chromium`, `edge`, `brave`, `opera`, `vivaldi`), keeps windows open (`keep_alive=True`) with action highlights and foreground tab visibility, runs `NON_BLOCKING` on a dedicated background event-loop thread with `reasoning="low"`, a zero-LLM direct CDP fast-path for simple commands (`scroll`, `back`, `forward`, `reload`), auto-cancellation when a new browser command supersedes a running task, skipped local `provider_preflight()`, warm `Agent`/REPL reuse across completed tasks (with history reset and invalidation on key/model changes or errors), compact completion logging to `openagent.log`, and live sanitized HUD progress updates, and exposes `run`, `stop`, `close`, and `status` actions.
- Native Antigravity voice-prompt workflow (`start_voice_prompt`, `finish_voice_prompt`, `cancel_voice_prompt` in `plugins/antigravity.py`, `plugins/_antigravity_voice.py`, and `plugins/_antigravity_core.py`): clicks Antigravity's built-in `Record voice memo` / `Record Audio` (`Ctrl+M`) button while Jarvis holds silent standby in `main.py` (speaker audio suppressed + non-finish tool allowlist), stops cleanly on `"that's all <assistant>"` (and variants requiring the assistant name), strips the trailing stop phrase if present, and keeps the user's spoken prompt as-is without sending or rewriting via Gemini.
- Hybrid Windows desktop controller plugin (`plugins/antigravity.py` and `_antigravity_*.py` helpers) for Google Antigravity App (default) and Antigravity IDE (explicit), supporting new conversations, project/Git branch/environment switching, AI-structured draft-only prompt composition (`core.gemini`), model/thinking-effort selection, and terminal toggling.

### Fixed
- Replaced premature auto-VAD drafting and custom overlay dictation with Antigravity's native `Record voice memo` (`Ctrl+M`) flow, blocked LLM-initiated `finish_voice_prompt` / `cancel_voice_prompt` during active standby (so only Python's deterministic `"that's all <assistant>"` matcher stops the mic), made `submit_prompt` send the drafted prompt only after Python verifies a matching spoken affirmative reply, and added atomic `claim_finish()` protection against double-toggling `Ctrl+M`.
- Removed automatic Gemini prompt rewriting from Antigravity's `finish_voice_prompt` workflow so spoken dictation stays verbatim in the composer (stripping only a trailing stop phrase if present, without calling Google Gemini or appending `/grill-me`).
- Windows desktop app launching (`actions/open_app.py`, `core/appidentity.py`) now resolves installed GUI `.exe` binaries under `%LOCALAPPDATA%\Programs` before `PATH` `.CMD`/`.BAT` shims, disambiguates Antigravity App vs IDE by full executable path, and disables `browser_fallback` when a matching local desktop executable exists.

### Security
- Multi-server MCP client (`core/mcp/`) enforces minimal `stdio` env inheritance (excluding host API keys), `${ENV_VAR}` fail-closed secret expansion registered with `core/runtime_log`, redacting OS-pipe `stderr` logging, SSRF URL validation with `follow_redirects=False` and `verify=True` on `httpx2.AsyncClient`, canonical SHA-256 tool schema rug-pull pinning (blocked until HUD re-approval), annotation-aware `core/confirm.py` gating (`evaluate_script` required by default on `chrome-devtools`), and truncation before `core/outcome.untrusted("mcp_<server>", ...)` fencing.
- Browser control (`actions/browser_control.py`) disables `browser-use` telemetry, update checks, auto-login, and root logger takeover by default, runs with `judge=False`, validates `http`/`https` URLs (rejecting embedded credentials and control chars), guards dedicated profile directories against symlinks, gates irreversible task requests behind `core/confirm.py`, instructs the agent to stop at credentials/payments/sends/deletions/CAPTCHAs, and fences truncated web results with `core/outcome.untrusted("web", ...)`.
- Enforced `core/confirm.py` human-in-the-loop HUD confirmation before switching dirty or unverified Git branches, forking conversations, switching to non-local/non-sandbox environments, running terminal commands, or relaunching with `--force-renderer-accessibility`.
- Added strict foreground-window executable verification, clipboard preservation, `shell=False` Git invocation with `--` option separation, symlink rejection, and `core/outcome.untrusted` fencing for Antigravity window titles and vision outputs.
- Anti-hallucination Antigravity project picker (`switch_project` and voice-confirmed `create_project`): targets the composer-bar project pill right above `Message input` (never sidebar `Project options`), reads the live `Search Projects` menu (keeping it open for browsing, ambiguous, and missing queries), selects only exact matches, asks on ambiguous/omitted names, asks where to create missing projects (defaulting to `~/PROJECT`, never Desktop), and after spoken approval creates the validated folder, opens `Create Project` → `This Computer` → `+ Add Folder`, and selects it in `Open workspace`, plus `verify_project_path` 2-tier resolver: instant BFS symlink-safe local lookup (`~/PROJECT`, optional `search_roots`, and bounded depth-2 `Path.home()`; honestly labeled `confirmed_in_antigravity=false`) for the current project or any named project, plus `verify_in_terminal=true` to force Antigravity terminal + `gemini.FAST_REST` proof (while `status` returns `current_project` and `current_project_path` instantly).
- Hardened `actions/file_controller.py` with `core/file_confirm.py`: mutating actions (`create_folder`, `create_file`, `write`, `delete`, `move`, `copy`, `rename`) require an explicit `path` instead of defaulting to Desktop (missing `create_folder` paths suggest `~/PROJECT` when present), and `create_folder`, `create_file`, `write`, and `delete` require Python-verified spoken permission before touching disk.

---

## [57.0] - 2026-11-23

### Added
- Comprehensive enterprise technical documentation suite:
  - System Architecture guide (`docs/ARCHITECTURE.md`) and Mermaid architecture diagrams (`docs/diagrams/`).
  - Installation manual (`docs/INSTALLATION.md`) and Configuration reference (`docs/CONFIGURATION.md`).
  - Core API and Provider interface documentation (`docs/API.md`).
  - Security architecture and threat model (`docs/SECURITY.md`).
  - Testing suite and CI/CD guide (`docs/TESTING.md`).
  - Packaging and deployment guide (`docs/DEPLOYMENT.md`).
  - Coding standards (`docs/development/CODING_STANDARDS.md`) and Release process (`docs/development/RELEASE_PROCESS.md`).
- Multi-provider architecture supporting Gemini Live, OpenAI-compatible local/remote models, local Whisper STT, and Piper/ElevenLabs/System TTS.
- Autonomous background task execution engine with round checkpoints, time budgets, and disk persistence.
- Remote mobile dashboard with TLS, PBKDF2 key derivation, and AES-256-GCM encrypted command streams.
- Software-rendered 3D holographic wireframe avatar running on PyQt6 and numpy without GPU dependencies.
- Local wake-word detection engine and anti-self-echo circular buffer filtering.

### Changed
- Standardized product branding as **openagent** across package manifests, installer, and documentation.
- Maintained customizable assistant display name (default: "Jarvis") in UI and configuration settings.
- Enforced thread-safe communication bridges (`player` / `JarvisUI`) between worker threads and the Qt main loop.

### Security
- Implemented action confirmation gate (`core/confirm.py`) for destructive system operations.
- Added self-termination shield (`core/appidentity.py`) preventing the assistant from closing its own host process or parent shell.
- Established strict prompt fencing (`<<<UNTRUSTED ...>>>`) for external web data to mitigate indirect prompt injection.
- Automated CI security workflows running Bandit AST scanning, `pip-audit` CVE checks, and GitHub CodeQL static analysis.
