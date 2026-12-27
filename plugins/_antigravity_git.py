"""Safe Git inspection and branch-switching helper for the Antigravity plugin.

Security invariants:
- No ``shell=True`` anywhere; all git invocations pass explicit argv vectors.
- Strict canonical repository validation rejecting symlinks and non-git directories.
- Strict branch name validation rejecting leading dashes and invalid refs, plus
  ``--`` separator before branch names to eliminate option injection.
- Refuses dirty branch switches unless called with ``allow_dirty_confirmed=True``
  strictly from a ``core/confirm.py`` human-confirmed callback.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from core.runtime_log import get_logger

_LOG = get_logger("antigravity")
_GIT_TIMEOUT_S = 10
_MAX_PATH_LEN = 500
_MAX_BRANCH_LEN = 120
_SAFE_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$")


@dataclass(frozen=True)
class RepoStatus:
    ok: bool
    path: str = ""
    current_branch: str = ""
    dirty: bool = True
    changed_count: int = 0
    branches: list[str] = field(default_factory=list)
    error: str = ""


def _resolve_repo(repo_path: str) -> tuple[Path | None, str]:
    raw = str(repo_path or "").strip()
    if not raw or len(raw) > _MAX_PATH_LEN or "\x00" in raw:
        return (None, "Invalid repository path.")
    try:
        candidate = Path(raw).expanduser()
        if candidate.is_symlink():
            return (None, "Symlink repository paths are refused for safety.")
        resolved = candidate.resolve()
        if not resolved.is_dir():
            return (None, "Repository directory does not exist.")
        git_marker = resolved / ".git"
        if git_marker.is_symlink() or not (git_marker.is_file() or git_marker.is_dir()):
            return (None, "Directory is not a Git repository.")
        return (resolved, "")
    except OSError:
        return (None, "Repository path could not be accessed.")


def _run_git(repo: Path, args: list[str], *, timeout_s: int = _GIT_TIMEOUT_S) -> subprocess.CompletedProcess[str] | None:
    git_bin = shutil.which("git")
    if not git_bin:
        return None
    try:
        # Prevent inherited selectors and repo-configured hooks/fsmonitor/pager
        # from overriding the explicit -C repository or running arbitrary commands.
        env = os.environ.copy()
        env.pop("GIT_DIR", None)
        env.pop("GIT_WORK_TREE", None)
        env.pop("GIT_INDEX_FILE", None)
        safe_cfg = [
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.pager=cat",
        ]
        return subprocess.run(
            [git_bin, "-C", str(repo), *safe_cfg, *args],
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            env=env,
        )
    except Exception as exc:
        _LOG.warning(f"Git invocation failed ({type(exc).__name__})")
        return None


def validate_branch_name(repo_path: str, branch: str) -> tuple[bool, str]:
    """Validate branch name against option injection, allowlist, and ``git check-ref-format``."""
    name = str(branch or "").strip()
    if not name or len(name) > _MAX_BRANCH_LEN:
        return (False, "Branch name is empty or too long.")
    if name.startswith("-") or ".." in name or "//" in name or name.endswith(("/", ".lock")):
        return (False, "Branch name contains disallowed characters or prefix.")
    if not _SAFE_BRANCH_RE.match(name):
        return (False, "Branch name contains unsupported characters.")

    repo, err = _resolve_repo(repo_path)
    if repo is None:
        return (False, err)
    res = _run_git(repo, ["check-ref-format", "--branch", name])
    if res is None:
        return (False, "git is not available.")
    if res.returncode != 0:
        return (False, "Branch name is not a valid Git branch reference.")
    return (True, "")


def inspect_repo(repo_path: str) -> RepoStatus:
    """Read-only inspection of current branch, dirty flag, and local branches."""
    repo, err = _resolve_repo(repo_path)
    if repo is None:
        return RepoStatus(ok=False, error=err)

    status_res = _run_git(repo, ["status", "--porcelain"])
    if status_res is None or status_res.returncode != 0:
        return RepoStatus(ok=False, path=str(repo), error="Could not inspect Git working tree status.")

    changed_lines = [line for line in status_res.stdout.splitlines() if line.strip()]
    dirty = bool(changed_lines)

    head_res = _run_git(repo, ["branch", "--show-current"])
    current = head_res.stdout.strip() if (head_res and head_res.returncode == 0) else ""

    list_res = _run_git(repo, ["branch", "--list", "--format=%(refname:short)"])
    branches = (
        [b.strip() for b in list_res.stdout.splitlines() if b.strip()]
        if (list_res and list_res.returncode == 0)
        else []
    )
    return RepoStatus(
        ok=True,
        path=str(repo),
        current_branch=current,
        dirty=dirty,
        changed_count=len(changed_lines),
        branches=branches,
    )


def switch_branch(
    repo_path: str,
    branch: str,
    *,
    allow_dirty_confirmed: bool = False,
) -> tuple[bool, str]:
    """Switch to an existing local Git branch cleanly.

    Refuses dirty working trees unless ``allow_dirty_confirmed=True`` (which may
    only be passed from a ``core/confirm.py`` human-confirmed callback).
    """
    valid, why = validate_branch_name(repo_path, branch)
    if not valid:
        return (False, why)

    status = inspect_repo(repo_path)
    if not status.ok:
        return (False, status.error)

    name = branch.strip()
    if status.current_branch == name:
        return (True, f"Already on branch '{name}'.")

    if name not in status.branches:
        return (False, f"Local branch '{name}' was not found in this repository.")

    if status.dirty and not allow_dirty_confirmed:
        return (False, "Repository has uncommitted changes; confirmation is required before switching.")

    repo, err = _resolve_repo(repo_path)
    if repo is None:
        return (False, err)

    res = _run_git(repo, ["switch", "--", name], timeout_s=15)
    if res is None:
        return (False, "git is not available.")
    if res.returncode != 0:
        return (False, "git switch failed; resolve local conflicts or changes first.")

    after = inspect_repo(repo_path)
    if after.ok and after.current_branch == name:
        return (True, f"Switched branch to '{name}'.")
    return (False, "Branch switch command ran, but the active branch could not be confirmed.")
