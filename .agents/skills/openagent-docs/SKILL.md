---
name: openagent-docs
description: >-
  Use this skill before committing changes in the openagent repository whenever
  features, APIs, configuration, security controls, architecture, installation,
  or testing workflows have changed. Discovers and inspects existing
  documentation files first, identifies which docs actually need updates for
  major or necessary changes (skipping trivial edits), updates only those
  files accurately from source code, and verifies accuracy before commit.
---

# openagent Documentation Sync Skill

Use this skill **before committing** in `openagent` (`Sanj1th-M/openagent`) so
documentation stays accurate for major changes and user-facing features without
churning docs for every minor internal edit.

It complements [`.agents/skills/openagent-engineering/SKILL.md`](../openagent-engineering/SKILL.md)
and [`.agents/skills/github-pr-workflow/SKILL.md`](../github-pr-workflow/SKILL.md).

## Mandatory Pre-Commit Sequence

Follow these steps in order—never edit docs blindly before discovering them:

1. **Inspect Current Changes**
2. **Decide What Is Doc-Worthy (Major / Necessary Only)**
3. **Discover & Inspect Existing Documentation Files**
4. **Update Only Necessary Docs (Grounded in Source Code)**
5. **Verify Accuracy, Links & Diff**
6. **Report Before Commit**

---

## Step 1: Inspect Current Changes

Inspect all pending changes (unstaged, staged, and branch commits if applicable)
so you document what actually changed—not what you assume changed:

```bash
git status --short
git diff --stat
git diff
git diff --cached --stat
git diff --cached
```

If changes are already committed on the feature branch, also inspect:

```bash
git diff --stat main...HEAD
git log --oneline main..HEAD
```

Group the changes by surface (e.g., new plugin/action, UI/bridge change, config
key, provider interface, dashboard endpoint, security gate, dependency/CI change,
internal refactor).

---

## Step 2: Decide What Is Doc-Worthy

Apply a strict signal-to-noise filter. **Do not** update docs for every single
small tweak.

### Update docs when changes include:
- A **new or removed feature**, action, plugin, or major user-facing capability
- Changes to **public APIs / contracts** (`providers/base.py`, `plugins/`,
  `JarvisUI` / `player` methods, `dashboard/server.py` routes or WebSockets)
- Changes to **configuration schema, defaults, or environment variables**
  (`memory/config_manager.py`, `config/api_keys.json` keys)
- **Installation, OS support, dependency, or packaging changes** (`setup.py`,
  `pyproject.toml`, `requirements.txt`)
- **Security controls or behavior changes** (`core/confirm.py`,
  `core/appidentity.py`, auth, TLS, redaction, path containment, prompt fencing)
- **Architecture, threading, or voice pipeline changes** (new background loops,
  provider flow changes, signal bridges)
- **Testing, linting, or CI/CD command changes** (`.github/workflows/*.yml`)
- **Notable user-visible releases or behavioral changes** worth recording in
  `CHANGELOG.md`

### Skip doc updates when changes are:
- Internal refactors with identical external behavior
- Formatting, typo fixes in code comments, or pure lint cleanups
- Minor internal bug fixes that do not alter documented behavior, setup, APIs,
  or security guarantees
- Test-only additions that do not change how tests are run or configured

If **no** change is doc-worthy, stop after reporting that no documentation
updates are needed.

---

## Step 3: Discover & Inspect Existing Documentation Files

**Always list and inspect the existing docs first**—never assume a file or
section exists, and never create a duplicate doc when an existing file owns the
topic.

```bash
git ls-files '*.md' 'docs/*'
```

Read the relevant sections of every candidate document before deciding whether
to edit it. Use this grounded impact map for `openagent` (verify current file
contents before editing, as docs evolve):

| Change Surface | Primary Docs to Inspect |
|---|---|
| Major feature, overview, key capabilities, quick start, doc index | `README.md` |
| Notable added/changed/fixed/security items for users | `CHANGELOG.md` (Keep a Changelog format; version source is `pyproject.toml`) |
| New/changed provider, plugin/action spec, `JarvisUI` bridge, dashboard HTTP/WS API | `docs/API.md` |
| System design, entry points, voice pipeline, threading, lifecycle, error recovery | `docs/ARCHITECTURE.md` |
| Config schema, keys, defaults, env vars, `config_manager.py` behavior | `docs/CONFIGURATION.md` |
| System requirements, OS/Python support, setup steps, optional providers, audio setup | `docs/INSTALLATION.md` |
| Threat model, confirmation gates, dashboard auth/crypto, redaction, credential handling | `docs/SECURITY.md` |
| Test structure, pytest/ruff/mypy/bandit/pip-audit commands, CI workflows | `docs/TESTING.md` |
| Packaging (`pyproject.toml`, `setup.py`), wheel contents, build/release/rollback | `docs/DEPLOYMENT.md` |
| Coding rules, Qt thread rules, plugin rules, defensive coding conventions | `docs/development/CODING_STANDARDS.md` |
| Versioning, release checklist, tagging/publishing process | `docs/development/RELEASE_PROCESS.md` |
| Contributor setup, branching, commit conventions, PR checklist | `CONTRIBUTING.md` |
| Visual flow changes (provider flow, architecture, voice pipeline) | `docs/diagrams/provider-flow.md`, `docs/diagrams/system-architecture.md`, `docs/diagrams/voice-pipeline.md` |
| Agent rules / tool signatures / repo workflow expectations | `AGENTS.md` |

### Do NOT modify point-in-time reports
Leave historical snapshots untouched unless the user explicitly asks to revise
them:
- `docs/PHASE5_ACCEPTANCE_REPORT.md`
- `security_best_practices_report.md`
- Generated files under `reports/`

---

## Step 4: Update Only Necessary Docs

When editing the selected documentation files:

1. **Ground every claim in current source code**: Verify exact file paths,
   function/method names, parameter names, provider IDs, config keys, CLI
   commands, OS labels (e.g., `"mac"` vs `"darwin"`), and packaging scope
   (e.g., what `pyproject.toml` includes/excludes in the wheel).
2. **Keep edits minimal and surgical**: Update only the sections affected by
   the change. Preserve existing structure, tone, headings, and formatting.
3. **Never document secrets or real credentials**: Use clearly synthetic
   placeholders (e.g., `YOUR_API_KEY`)—never values from `config/api_keys.json`
   or logs.
4. **Preserve branding conventions**: Product name is `openagent`; default
   customizable assistant display name is `Jarvis` (wake word `hey_jarvis`).
5. **Follow `CHANGELOG.md` conventions** when adding entries:
   - Keep a Changelog sections (`Added`, `Changed`, `Fixed`, `Security`, etc.).
   - Write concise, user-facing bullets for major changes only.
   - Check the canonical version in `pyproject.toml` before creating or renaming
     version headers; put new pre-release items under `## [Unreleased]` if a
     new version has not been bumped yet.
6. **Avoid inventing undocumented behavior**: If a detail cannot be confirmed
   from the repo or diff, note it as unverified and ask the user instead of
   guessing.

---

## Step 5: Verify Accuracy, Links & Diff

Before handing back to the user or committing:

1. **Cross-check modified statements** against the actual changed source files
   (exact names, signatures, defaults, flags, and paths).
2. **Verify referenced local file paths / markdown links** in modified docs
   actually exist.
3. **Inspect the documentation diff**:
   ```bash
   git diff -- '*.md' 'docs/*'
   git status --short
   ```
   Confirm:
   - Only necessary docs were edited.
   - No unrelated code, config, or point-in-time report was touched.
   - No secrets, broken headings, or malformed Mermaid/Markdown blocks were
     introduced.
4. **Never claim checks passed** without actually verifying them.

---

## Step 6: Report Before Commit

Provide a concise pre-commit summary:

- **Changes reviewed:** Branch/scope inspected (`git status`, `git diff`, or
  `main...HEAD`).
- **Docs inspected:** Candidate doc files read.
- **Docs updated:** Exact files and a one-line reason per file.
- **Docs skipped (no update needed):** Files checked and left unchanged, with
  brief rationale.
- **Unverified items / open questions:** Any claim or version decision needing
  user confirmation before commit.
