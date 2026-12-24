# Changelog

All notable changes to **openagent** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Package versions follow [PEP 440](https://peps.python.org/pep-0440/); the canonical version `57.0` is declared in `pyproject.toml`.

---

## [Unreleased]

### Added
- Native Antigravity voice-prompt workflow (`start_voice_prompt`, `finish_voice_prompt`, `cancel_voice_prompt` in `plugins/antigravity.py`, `plugins/_antigravity_voice.py`, and `plugins/_antigravity_core.py`): clicks Antigravity's built-in `Record voice memo` / `Record Audio` (`Ctrl+M`) button while Jarvis holds silent standby in `main.py` (speaker audio suppressed + non-finish tool allowlist), stops cleanly on `"that's all <assistant>"` (and variants requiring the assistant name), strips the trailing stop phrase, reads the composer safely (UIA `ValuePattern` or clipboard-preserving `Ctrl+A` / `Ctrl+C`), refines via Gemini as a 10-year senior Prompt & Software Engineer without hallucinating, and pastes back without pressing Enter.
- Hybrid Windows desktop controller plugin (`plugins/antigravity.py` and `_antigravity_*.py` helpers) for Google Antigravity App (default) and Antigravity IDE (explicit), supporting new conversations, project/Git branch/environment switching, AI-structured draft-only prompt composition (`core.gemini`), model/thinking-effort selection, and terminal toggling.

### Fixed
- Replaced premature auto-VAD drafting and custom overlay dictation with Antigravity's native `Record voice memo` (`Ctrl+M`) flow, blocked LLM-initiated `finish_voice_prompt` / `cancel_voice_prompt` during active standby (so only Python's deterministic `"that's all <assistant>"` matcher stops the mic), replaced the `submit_prompt` modal popup with a spoken Python-verified voice confirmation gate, upgraded `plugins/_antigravity_prompt.py` with strict anti-hallucination Principal Engineer instructions and `fallback_raw=True`, and added atomic `claim_finish()` protection against double-toggling `Ctrl+M`.
- Windows desktop app launching (`actions/open_app.py`, `core/appidentity.py`) now resolves installed GUI `.exe` binaries under `%LOCALAPPDATA%\Programs` before `PATH` `.CMD`/`.BAT` shims, disambiguates Antigravity App vs IDE by full executable path, and disables `browser_fallback` when a matching local desktop executable exists.

### Security
- Enforced `core/confirm.py` human-in-the-loop HUD confirmation before switching dirty or unverified Git branches, forking conversations, switching to non-local/non-sandbox environments, running terminal commands, or relaunching with `--force-renderer-accessibility`; `submit_prompt` instead requires a matching Python-verified spoken yes reply before sending.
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
