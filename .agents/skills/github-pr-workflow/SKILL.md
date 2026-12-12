---
name: github-pr-workflow
description: >-
  Use this skill whenever modifying, implementing, fixing, or refactoring code
  in the openagent repository. Enforces safe branching off main, local test and
  CI/security verification, git diff/status/log auditing, user-confirmed push
  and Pull Request creation, and post-PR monitoring of GitHub Actions CI/CD,
  CodeQL security scans, and CodeRabbit reviews.
---

# GitHub PR & CI/CD Workflow Skill

Use this skill for **every** code, configuration, or test modification in `openagent` (`Sanj1th-M/openagent`). It pairs with [`.agents/skills/openagent-engineering/SKILL.md`](../openagent-engineering/SKILL.md) to ensure changes never land directly on `main` and always pass local verification, GitHub CI/CD, Security/CodeQL scans, and CodeRabbit review.

## Mandatory End-to-End Sequence

Follow these steps in order—do not skip a gate:

1. **Branch Guard (Never Work/Push on `main`)**
2. **Local Verification & Fix Loop**
3. **Pre-Push Git Audit (`status`, `log`, `diff`)**
4. **User Confirmation Gate**
5. **Commit, Push & Open Pull Request**
6. **Monitor CI/CD, Security/CodeQL & CodeRabbit**

---

## Step 1: Branch Guard

Never commit to or push directly to `main`, and never branch off a stale local `main`.

1. Check the current branch, working tree, and remote:
   ```bash
   git branch --show-current
   git status --short
   git remote -v
   ```
   Verify the remote `openagent` points to `https://github.com/Sanj1th-M/openagent.git`.
2. Fetch `openagent/main` and check whether local `main` is up to date:
   ```bash
   git fetch openagent main
   git rev-list --left-right --count main...openagent/main
   ```
   - The first number is commits local `main` is ahead; the second is commits local `main` is behind `openagent/main`.
   - If local `main` is behind (`0 <N>`) and you are starting new work off `main` with a clean working tree, fast-forward local `main` first:
     ```bash
     git checkout main
     git pull --ff-only openagent main
     ```
   - If local `main` has diverged (`<M> <N>` where both are non-zero) or the working tree has uncommitted changes, stop and ask the user before rebasing, resetting, or branching.
3. If you are on `main` (or detached HEAD), create a descriptive branch off the up-to-date `main` **before** editing or committing:
   - `fix/<short-slug>` — bug fixes (e.g., `fix/mouse-control`)
   - `feat/<short-slug>` — new features (e.g., `feat/phase5-reliability`)
   - `security/<short-slug>` — security/CodeQL remediations
   - `docs/<short-slug>` — documentation updates
   - `test/<short-slug>` — test-only additions
   ```bash
   git checkout -b <type>/<short-slug>
   ```

---

## Step 2: Local Verification & Fix Loop

Before staging or pushing, verify that the change is sound locally:

1. **Run focused tests & changed-file lint/format** first for fast feedback.
2. **Run the repository CI & security checks** (from `.github/workflows/ci.yml` and `.github/workflows/security.yml`):
   - **Lint & Format** (run on changed Python files + CI's exact targets):
     ```bash
     ruff check tests/ setup.py
     ruff format --check tests/ setup.py
     mypy tests/
     ```
   - **Security & Dependency Audit**:
     ```bash
     bandit -ll -r actions core gui memory plugins main.py ui.py setup.py tests
     pip-audit -r requirements.txt
     ```
   - **Test Suite** (set `QT_QPA_PLATFORM=offscreen` and `PYTHONPATH=.`):
     ```bash
     python -m pytest tests/ -v
     ```
     *(On Windows PowerShell: `$env:QT_QPA_PLATFORM="offscreen"; $env:PYTHONPATH="."; python -m pytest tests/ -v`)*
   - **Packaging check** (if `setup.py`, `pyproject.toml`, or package layout changed):
     ```bash
     python -m py_compile setup.py
     ```
3. **Fix & Re-verify**: If any test, lint, type, or security check fails, fix the root cause (never suppress with `# nosec`, `noqa`, or `type: ignore` to hide real issues) and re-run the checks until everything passes. If a tool is missing in the local environment, report it explicitly as **NOT VERIFIED**.

---

## Step 3: Pre-Push Git Audit

Inspect the full repository state before proposing a push:

```bash
git status
git log -n 5 --oneline
git diff
```

Verify:
- Only intended files are modified/untracked.
- No secrets, API keys, `config/api_keys.json`, `config/certs/*`, debug prints, or temporary artifacts are present.
- Changes match the branch scope with no drive-by edits.

---

## Step 4: User Confirmation Gate

**Do not push or open a Pull Request without explicit user confirmation.**

Present a concise summary to the user:
- Target branch name (e.g., `fix/...` -> `main` on `openagent`)
- Summary of verified local checks (passed / not verified)
- Proposed commit message, PR title, and PR description

Ask the user to confirm pushing the branch and opening the Pull Request.

---

## Step 5: Commit, Push & Open Pull Request

Once the user confirms:

1. **Stage & Commit** using conventional commit prefixes matching repo history (`fix(scope): ...`, `feat(scope): ...`, `security(scope): ...`, `docs: ...`, `test(scope): ...`):
   ```bash
   git add <files>
   git commit -m "<type>(<scope>): <concise summary>"
   ```
2. **Push the branch** to `openagent` (never `main`):
   ```bash
   git push -u openagent <branch-name>
   ```
3. **Create the Pull Request** targeting `main` with a clear title and structured description:
   ```bash
   gh pr create --base main --title "<type>(<scope>): <concise title>" --body "$(cat <<'EOF'
   ## Summary
   - <What changed and why>

   ## Root Cause / Design
   - <Verified cause or design summary>

   ## Local Verification
   - <Exact commands run and observed results>

   ## Security & CI Notes
   - <Affected security surfaces, or "No new security surface">
   EOF
   )"
   ```
   *(On Windows PowerShell, use a here-string `@" ... "@` or `--body-file`.)*

---

## Step 6: Monitor CI/CD, Security/CodeQL & CodeRabbit

Opening a PR targeting `main` automatically triggers GitHub Actions (`CI / CD Pipeline`, `Security` including Bandit, `pip-audit`, and `CodeQL`) and CodeRabbit.

1. **Watch & verify PR checks**:
   ```bash
   gh pr checks <pr-number> --watch
   ```
2. **Inspect CodeRabbit review & PR comments**:
   ```bash
   gh pr view <pr-number> --comments
   gh api repos/Sanj1th-M/openagent/pulls/<pr-number>/comments
   ```
   *(If the user asks to view it visually, share the PR URL or open it in the browser.)*
3. **Handle Findings**:
   - **CI / Security / CodeQL failure**: Inspect the failing job logs (`gh run view <run-id> --log-failed`) or CodeQL alert details (`gh api repos/Sanj1th-M/openagent/code-scanning/alerts`), trace the root cause in code, fix locally, and re-run Step 2 & Step 3.
   - **CodeRabbit findings**: Read the full thread, verify whether the finding is valid against the current code, implement the minimal fix and regression test for valid issues (or document evidence if a suggestion is not applicable), and re-run Step 2 & Step 3.
   - Ask the user before pushing follow-up commits to the PR branch, then re-verify checks in Step 6.

4. **Final Report**: Never claim CI, CodeQL, or CodeRabbit passed unless observed in the final PR check/comment output after the last commit. Mark any unrun or inaccessible check **NOT VERIFIED**.
