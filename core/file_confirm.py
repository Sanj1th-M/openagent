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

import re
import threading
import time
from dataclasses import dataclass
from typing import Literal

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


@dataclass(frozen=True)
class PendingFileOp:
    generation: int
    action: AllowedFileOp
    resolved_path: str
    content: str = ""
    append: bool = False
    expires_at: float = 0.0


_lock = threading.Lock()
_pending: PendingFileOp | None = None
_gen_seq = 0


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


def _clear_if_expired_locked() -> PendingFileOp | None:
    global _pending
    if _pending is None:
        return None
    if time.monotonic() > _pending.expires_at:
        _pending = None
        return None
    return _pending


def arm_pending(
    action: AllowedFileOp,
    resolved_path: str,
    *,
    content: str = "",
    append: bool = False,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> PendingFileOp | None:
    """Arm a short-lived voice confirmation gate for one exact file operation.

    Returns ``None`` if another operation is still awaiting confirmation so an
    in-flight prompt cannot be silently swapped out.
    """
    global _pending, _gen_seq
    with _lock:
        if _clear_if_expired_locked() is not None:
            return None
        _gen_seq += 1
        pending = PendingFileOp(
            generation=_gen_seq,
            action=action,
            resolved_path=str(resolved_path),
            content=str(content),
            append=bool(append),
            expires_at=time.monotonic() + max(5.0, min(120.0, float(timeout_s))),
        )
        _pending = pending
        return pending


def is_pending() -> bool:
    with _lock:
        return _clear_if_expired_locked() is not None


def claim_pending(expected_gen: int | None = None) -> PendingFileOp | None:
    """Atomically take ownership of the active pending operation."""
    global _pending
    with _lock:
        p = _clear_if_expired_locked()
        if p is None:
            return None
        if expected_gen is not None and p.generation != expected_gen:
            return None
        _pending = None
        return p


def clear_pending() -> None:
    global _pending
    with _lock:
        _pending = None


def evaluate_chunk(chunk: str) -> tuple[Literal["none", "confirm", "cancel"], int]:
    """Check a live transcript chunk against an active pending file operation."""
    with _lock:
        p = _clear_if_expired_locked()
        if p is None:
            return ("none", 0)
        gen = p.generation
    return (match_yes_no_reply(chunk), gen)
