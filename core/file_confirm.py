"""Thread-safe voice confirmation gate for mutating file_controller actions.

Keeps ``create_folder``, ``create_file``, ``write``, and ``delete`` fail-closed
until the user explicitly speaks a confirmation reply ("yes", "go ahead", etc.).
Only Python's deterministic transcript matcher in ``main.py`` may claim and
execute a pending operation — never an LLM tool call.

Security invariants:
- Pending state stores exact validated parameters (action + resolved path) so
  confirmation cannot be replayed against a different path or action.
- File contents and sensitive data are never logged.
- Regexes are linear-time / ReDoS-safe (CWE-1333).
"""

from __future__ import annotations

import os
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from core import voice_confirm

_DEFAULT_TIMEOUT_S = 45.0
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_EDGE_PUNCT = " .,!?;:\"'`()[]{}…"
_INNER_PUNCT_RE = re.compile(r"[,;]+")
_WS_RE = re.compile(r"\s+")

_ELONGATION_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\by[ea]+h+\b"), "yeah"),
    (re.compile(r"\by+e+s+\b"), "yes"),
    (re.compile(r"\by+a+\b"), "yeah"),
    (re.compile(r"\bo+k+a*y*\b"), "ok"),
)

_YES_PHRASES: frozenset[str] = frozenset(
    {
        "yes",
        "yeah",
        "yep",
        "yup",
        "yes do it",
        "yeah do it",
        "ok",
        "okay",
        "ok do it",
        "okay do it",
        "create it",
        "yes create it",
        "yeah create it",
        "delete it",
        "yes delete it",
        "edit it",
        "write it",
        "yes write it",
        "confirm",
        "go ahead",
        "yes go ahead",
        "yeah go ahead",
        "ok go ahead",
        "okay go ahead",
        "do it",
        "proceed",
        "yes proceed",
        "yeah proceed",
        "അതെ",
        "ചെയ്യൂ",
        "ചെയ്യ്",
        "സമ്മതിച്ചു",
    }
)

_NO_PHRASES: frozenset[str] = frozenset(
    {
        "no",
        "nope",
        "no wait",
        "wait",
        "hold on",
        "don't",
        "dont",
        "do not",
        "don't do it",
        "cancel",
        "cancel it",
        "no cancel",
        "no cancel it",
        "stop",
        "never mind",
        "nevermind",
        "no thanks",
        "വേണ്ട",
        "ചെയ്യണ്ട",
        "നിർത്തൂ",
        "റദ്ദാക്കൂ",
    }
)

AllowedFileOp = Literal["create_folder", "create_file", "write", "delete"]
# (st_mode, st_dev, st_ino, st_size, st_mtime_ns) captured via os.lstat().
FileIdentity = tuple[int, int, int, int, int]


def snapshot_target(path: Path) -> tuple[bool, FileIdentity | None] | None:
    """Capture an lstat identity snapshot for ``path``.

    Returns ``(False, None)`` if the path does not exist, ``(True, identity)``
    if a non-symlink object exists, or ``None`` if it is a symlink or cannot be
    inspected safely (callers must fail closed on ``None``).
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return (False, None)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        return None
    return (
        True,
        (int(st.st_mode), int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns)),
    )


@dataclass(frozen=True)
class PendingFileOp:
    generation: int
    action: AllowedFileOp
    resolved_path: str
    content: str = ""
    append: bool = False
    expires_at: float = 0.0
    target_existed: bool | None = None
    target_identity: FileIdentity | None = None


def _normalize_reply(text: str) -> str:
    raw = _CTRL_RE.sub("", str(text or "")).strip().lower()
    if not raw:
        return ""
    cleaned = _INNER_PUNCT_RE.sub(" ", raw.strip(_EDGE_PUNCT))
    return _WS_RE.sub(" ", cleaned).strip()


def match_yes_no_reply(text: str) -> Literal["none", "confirm", "cancel"]:
    """Classify a short spoken yes/no confirmation reply."""
    cleaned = _normalize_reply(text)
    if not cleaned or len(cleaned.split()) > 5:
        return "none"
    if cleaned in _NO_PHRASES:
        return "cancel"
    if cleaned in _YES_PHRASES:
        return "confirm"
    norm = cleaned
    for pat, repl in _ELONGATION_RULES:
        norm = pat.sub(repl, norm)
    if norm in _NO_PHRASES:
        return "cancel"
    if norm in _YES_PHRASES:
        return "confirm"
    return "none"


def arm_pending(
    action: AllowedFileOp,
    resolved_path: str,
    *,
    content: str = "",
    append: bool = False,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
    target_existed: bool | None = None,
    target_identity: FileIdentity | None = None,
) -> PendingFileOp | None:
    """Arm a gate only when no unexpired operation is awaiting permission."""
    with voice_confirm.lock:
        if is_pending():
            return None
        pending = PendingFileOp(
            generation=voice_confirm.next_generation(),
            action=action,
            resolved_path=str(resolved_path),
            content=str(content),
            append=bool(append),
            expires_at=time.monotonic() + max(5.0, min(120.0, float(timeout_s))),
            target_existed=target_existed,
            target_identity=target_identity,
        )
        voice_confirm.arm(pending)
        return pending


def is_pending() -> bool:
    return isinstance(voice_confirm.active(), PendingFileOp)


def claim_pending(expected_gen: int | None = None) -> PendingFileOp | None:
    """Atomically take ownership of the active pending operation."""
    return voice_confirm.claim(PendingFileOp, expected_gen)


def clear_pending() -> None:
    claim_pending()


def evaluate_chunk(chunk: str) -> tuple[Literal["none", "confirm", "cancel"], int]:
    """Check a complete reply against an active pending file operation."""
    p = voice_confirm.active()
    if not isinstance(p, PendingFileOp):
        return "none", 0
    return match_yes_no_reply(chunk), p.generation
