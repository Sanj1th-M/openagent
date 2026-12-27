"""Thread-safe standby state and stop-phrase matcher for Antigravity native mic control.

Tracks an active Antigravity ``Record voice memo`` (``Ctrl+M``) session so that:
- ``main.py`` suppresses speaker output and blocks unrelated tool calls while the
  user dictates directly into Antigravity.
- A deterministic, ReDoS-safe matcher catches ``"that's all <assistant>"`` (and
  variants) on ``sc.input_transcription`` while requiring the assistant's name so
  normal prose spoken to Antigravity never false-triggers.
- An atomic ``claim_finish()`` prevents simultaneous LLM + transcript triggers from
  double-toggling ``Ctrl+M``.
- Transcript text and prompts are never logged.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Literal

from core import voice_confirm
from plugins._antigravity_prompt import PromptMode

MAX_RECORDING_S = 300.0
_TAIL_WORDS = 10
_TAIL_CHARS = 220

# Disjoint linear-time regexes (no nested quantifiers; ReDoS-safe / CWE-1333).
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_EDGE_PUNCT = ' .,!?;:"`()[]{}…-–—/\\|~'
_APOSTROPHE_TRANS = str.maketrans(
    {
        "\u2018": "'",  # left single curly quote
        "\u2019": "'",  # right single curly quote
        "\u201a": "'",  # single low-9 quote
        "\u201b": "'",  # single high-reversed-9 quote
        "\u02bc": "'",  # modifier letter apostrophe
        "\u2032": "'",  # prime
        "`": "'",
    }
)
_TOKEN_RE = re.compile(r"[^\s]+")

_ELONGATION_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\by[ea]+h+\b"), "yeah"),
    (re.compile(r"\by+e+s+\b"), "yes"),
    (re.compile(r"\by+a+\b"), "yeah"),
    (re.compile(r"\bo+k+a*y*\b"), "ok"),
    (re.compile(r"\ba+l{2,}\b"), "all"),
    (re.compile(r"\bi+t+\b"), "it"),
    (re.compile(r"\bd+o+n+e+\b"), "done"),
    (re.compile(r"\bf+i+n+i+s+h+e+d+\b"), "finished"),
    (re.compile(r"\bt+h+a+t+s+\b"), "that's"),
    (re.compile(r"\bi+t+s+\b"), "it's"),
    (re.compile(r"\bj+a+r+v+i+s+\b"), "jarvis"),
)

# Common non-Latin transliterations for default assistant name "Jarvis".
_NAME_ALIASES: dict[str, tuple[tuple[str, ...], ...]] = {
    "jarvis": (("jarvis",), ("ജാർവിസ്",), ("ജാര്വിസ്",)),
}

_SUBMIT_TIMEOUT_S = 45.0
_EXPIRY_RETRY_COOLDOWN_S = 5.0
_SUBMIT_YES_PHRASES: frozenset[str] = frozenset(
    {
        "yes",
        "yeah",
        "yep",
        "yup",
        "send",
        "send it",
        "yes send",
        "yes send it",
        "yeah send it",
        "ok send",
        "ok send it",
        "okay send",
        "okay send it",
        "submit",
        "submit it",
        "yes submit",
        "yes submit it",
        "confirm",
        "go ahead",
        "do it",
        "അതെ",
        "അയക്കൂ",
        "അയക്ക്",
        "അയച്ചോളൂ",
        "സെൻഡ്",
    }
)
_PROJECT_CREATE_YES_PHRASES: frozenset[str] = frozenset(
    {
        "yes",
        "yeah",
        "yep",
        "yup",
        "ok",
        "okay",
        "confirm",
        "go ahead",
        "do it",
        "create",
        "create it",
        "create one",
        "create a new one",
        "yes create",
        "yes create it",
        "yes create a new one",
        "yeah create it",
        "yeah create a new one",
        "yeah you can create a new one",
        "yes you can create a new one",
        "you can create a new one",
        "you can create one",
        "please create it",
        "please create a new one",
        "make a new one",
        "അതെ",
        "ഉണ്ടാക്കൂ",
        "ഉണ്ടാക്ക്",
        "ചെയ്യൂ",
    }
)
_PROJECT_CREATE_NO_SUBSTRINGS: tuple[str, ...] = (
    "don't create",
    "dont create",
    "do not create",
    "no thanks",
    "never mind",
    "nevermind",
    "cancel",
)
_SUBMIT_NO_PHRASES: frozenset[str] = frozenset(
    {
        "no",
        "nope",
        "no wait",
        "wait",
        "hold on",
        "don't send",
        "dont send",
        "do not send",
        "cancel",
        "cancel it",
        "stop",
        "never mind",
        "nevermind",
        "no thanks",
        "വേണ്ട",
        "അയക്കണ്ട",
        "അയയ്ക്കണ്ട",
        "നിർത്തൂ",
        "റദ്ദാക്കൂ",
    }
)

_TRAILING_FILLERS = frozenset({"ok", "okay", "please", "thanks", "thank you", "now"})
_LEADING_FILLERS = ("yeah", "yes", "ok", "okay")


@dataclass(frozen=True)
class VoiceSession:
    generation: int
    target: Literal["app", "ide"]
    hwnd: int
    exe: str
    mode: PromptMode
    assistant_name: str
    started_at: float
    max_duration_s: float = MAX_RECORDING_S
    finishing: bool = False
    mic_stopped: bool = False
    finish_cancelled: bool = False
    expiry_cleanup_started: bool = False
    expiry_retry_at: float = 0.0


@dataclass(frozen=True)
class PendingSubmit:
    generation: int
    target: Literal["app", "ide"]
    expires_at: float


@dataclass(frozen=True)
class PendingProjectCreate:
    generation: int
    target: Literal["app", "ide"]
    project_name: str
    parent_dir: str = ""
    expires_at: float = 0.0


_lock = threading.RLock()
_finish_effect_lock = threading.RLock()
_active: VoiceSession | None = None
_gen_seq = 0
_tail_text = ""
_expiry_cleanup_cb: Callable[[int], None] | None = None


def set_expiry_cleanup_handler(handler: Callable[[int], None] | None) -> None:
    """Register a non-blocking callback that stops an expired session's native mic."""
    global _expiry_cleanup_cb
    with _lock:
        _expiry_cleanup_cb = handler


def _dispatch_expiry_cleanup(expired_gen: int | None) -> None:
    if expired_gen is None:
        return
    with _lock:
        cb = _expiry_cleanup_cb
    if cb is not None:
        cb(expired_gen)


def _normalize_word(word: str) -> str:
    low = str(word or "").strip().lower().strip(_EDGE_PUNCT).translate(_APOSTROPHE_TRANS).strip("'")
    if not low:
        return ""
    for pat, repl in _ELONGATION_RULES:
        low = pat.sub(repl, low)
    return low


def _assistant_token_variants(assistant_name: str) -> tuple[tuple[str, ...], ...]:
    toks = [_normalize_word(m.group(0)) for m in _TOKEN_RE.finditer(assistant_name or "Jarvis")]
    cleaned = tuple(t for t in toks if t) or ("jarvis",)
    if len(cleaned) == 1 and cleaned[0] in _NAME_ALIASES:
        return _NAME_ALIASES[cleaned[0]]
    raw_low = str(assistant_name or "").strip().lower()
    if raw_low in _NAME_ALIASES:
        return _NAME_ALIASES[raw_low]
    return (cleaned, ("ജാർവിസ്",)) if cleaned == ("jarvis",) else (cleaned,)


def _tokenize_with_spans(text: str) -> list[tuple[str, int, int]]:
    out: list[tuple[str, int, int]] = []
    for m in _TOKEN_RE.finditer(text):
        norm = _normalize_word(m.group(0))
        if norm:
            out.append((norm, m.start(), m.end()))
    return out


def _trim_trailing_fillers(tokens: list[tuple[str, int, int]]) -> list[tuple[str, int, int]]:
    end = len(tokens)
    while end > 0 and tokens[end - 1][0] in _TRAILING_FILLERS:
        end -= 1
    return tokens[:end]


def _build_phrases(
    name: tuple[str, ...],
    cores: tuple[tuple[str, ...], ...],
) -> list[tuple[str, ...]]:
    """Build both ``<core> <name>`` and ``<name> <core>`` patterns (longest first)."""
    patterns: list[tuple[str, ...]] = []
    for core in cores:
        patterns.append(core + name)
        patterns.append(name + core)
        for lead in _LEADING_FILLERS:
            patterns.append((lead,) + core + name)
            patterns.append(name + (lead,) + core)
    # Longest first so "yeah that's all jarvis" strips "yeah" too.
    unique = set(patterns)
    return sorted(unique, key=len, reverse=True)


_STOP_CORES: tuple[tuple[str, ...], ...] = (
    ("that's", "all"),
    ("that", "is", "all"),
    ("that's", "it"),
    ("that", "is", "it"),
    ("it's", "finished"),
    ("it", "is", "finished"),
    ("i'm", "finished"),
    ("i", "am", "finished"),
    ("stop", "recording"),
    ("prompt", "finished"),
    ("finished",),
    ("done",),
)

_CANCEL_CORES: tuple[tuple[str, ...], ...] = (
    ("cancel", "prompt"),
    ("cancel", "recording"),
    ("abort", "prompt"),
    ("never", "mind", "cancel"),
)


def _match_suffix(
    text: str,
    assistant_name: str,
    cores: tuple[tuple[str, ...], ...],
) -> tuple[bool, str]:
    """Match an end-anchored command phrase requiring ``assistant_name``."""
    raw = _CTRL_RE.sub("", str(text or "")).strip()
    if not raw:
        return (False, "")

    tail_slice = raw[-_TAIL_CHARS:]
    tail_offset = len(raw) - len(tail_slice)
    tokens = _tokenize_with_spans(tail_slice)
    if len(tokens) > _TAIL_WORDS:
        tokens = tokens[-_TAIL_WORDS:]
    trimmed = _trim_trailing_fillers(tokens)
    norm_words = [t[0] for t in trimmed]
    name_variants = _assistant_token_variants(assistant_name)

    all_phrases: list[tuple[str, ...]] = []
    for variant in name_variants:
        all_phrases.extend(_build_phrases(variant, cores))
    ordered = sorted(set(all_phrases), key=len, reverse=True)

    for phrase in ordered:
        n = len(phrase)
        if len(norm_words) >= n and tuple(norm_words[-n:]) == phrase:
            cut_pos = tail_offset + trimmed[-n][1]
            stripped = raw[:cut_pos].rstrip(" ,.;:-\n\t")
            return (True, stripped)
    return (False, raw)


def match_voice_command(
    text: str,
    assistant_name: str = "Jarvis",
) -> Literal["none", "finish", "cancel"]:
    """Classify whether the tail of ``text`` ends with a stop or cancel phrase."""
    if _match_suffix(text, assistant_name, _CANCEL_CORES)[0]:
        return "cancel"
    if _match_suffix(text, assistant_name, _STOP_CORES)[0]:
        return "finish"
    return "none"


def strip_trailing_stop_phrase(text: str, assistant_name: str = "Jarvis") -> str:
    """Remove trailing ``"that's all <assistant>"`` artifacts typed by Antigravity."""
    cleaned = _CTRL_RE.sub("", str(text or "")).strip()
    matched, stripped = _match_suffix(cleaned, assistant_name, _STOP_CORES)
    return stripped if matched else cleaned


def _check_expiry_locked() -> tuple[VoiceSession | None, int | None]:
    """Return ``(active_session, expired_gen_to_clean)`` without dropping ownership.

    An expired recording keeps ``_active`` populated until its native mic is
    confirmed stopped (or cleanup surfaces a recoverable failure), preventing
    silent unmuting while Antigravity's microphone is still live.
    """
    global _active
    if _active is None:
        return (None, None)
    now = time.monotonic()
    if (now - _active.started_at) > _active.max_duration_s:
        if (
            not _active.finishing
            and not _active.expiry_cleanup_started
            and now >= _active.expiry_retry_at
        ):
            if _expiry_cleanup_cb is not None:
                _active = replace(_active, expiry_cleanup_started=True)
                return (_active, _active.generation)
        return (_active, None)
    return (_active, None)


def _clear_if_expired_locked() -> VoiceSession | None:
    sess, _ = _check_expiry_locked()
    return sess


def begin(
    target: Literal["app", "ide"],
    hwnd: int,
    exe: str,
    *,
    mode: PromptMode = "detailed",
    assistant_name: str = "Jarvis",
    max_duration_s: float = MAX_RECORDING_S,
) -> VoiceSession | None:
    """Start tracking an active Antigravity native mic recording session."""
    global _active, _gen_seq, _tail_text
    expired_gen: int | None = None
    with _lock:
        active, expired_gen = _check_expiry_locked()
        if active is not None:
            result: VoiceSession | None = None
        else:
            _gen_seq += 1
            sess = VoiceSession(
                generation=_gen_seq,
                target=target,
                hwnd=int(hwnd),
                exe=str(exe),
                mode=mode,
                assistant_name=str(assistant_name or "Jarvis").strip() or "Jarvis",
                started_at=time.monotonic(),
                max_duration_s=max(10.0, min(MAX_RECORDING_S, float(max_duration_s))),
            )
            _active = sess
            _tail_text = ""
            result = sess
    _dispatch_expiry_cleanup(expired_gen)
    return result


def active_session() -> VoiceSession | None:
    with _lock:
        sess, expired_gen = _check_expiry_locked()
    _dispatch_expiry_cleanup(expired_gen)
    return sess


def is_active() -> bool:
    with _lock:
        sess, expired_gen = _check_expiry_locked()
    _dispatch_expiry_cleanup(expired_gen)
    return sess is not None


def claim_finish(expected_gen: int | None = None) -> VoiceSession | None:
    """Atomically mark the active session as ``finishing`` WITHOUT releasing mute.

    Keeping ``is_active() == True`` until the caller finishes toggling
    Antigravity's mic OFF guarantees Jarvis stays completely silent while the
    red recording button is still active (preventing Jarvis's reply from leaking
    into Antigravity's prompt box). Call ``release_session(sess.generation)``
    once the mic has stopped.
    """
    global _active, _tail_text
    expired_gen: int | None = None
    with _lock:
        sess, expired_gen = _check_expiry_locked()
        if sess is None or sess.finishing:
            claimed: VoiceSession | None = None
        elif expected_gen is not None and sess.generation != expected_gen:
            claimed = None
        else:
            finishing_sess = replace(sess, finishing=True)
            _active = finishing_sess
            _tail_text = ""
            claimed = finishing_sess
    _dispatch_expiry_cleanup(expired_gen)
    return claimed


def restore_finishing_session(expected_gen: int) -> bool:
    """Return a claimed session to standby after a failed native-mic stop."""
    global _active
    with _lock:
        sess = _active
        if sess is None or sess.generation != expected_gen or not sess.finishing:
            return False
        _active = replace(
            sess,
            finishing=False,
            finish_cancelled=False,
            expiry_cleanup_started=False,
            expiry_retry_at=time.monotonic() + _EXPIRY_RETRY_COOLDOWN_S,
        )
        return True


def claim_cancel(expected_gen: int | None = None) -> VoiceSession | bool | None:
    """Take over standby, or invalidate a finish worker that owns mic cleanup.

    Return False when microphone shutdown is still pending; None means there
    is no active recording or the microphone has already stopped.
    """
    global _active, _tail_text
    cleanup_pending = False
    with _lock:
        sess = claim_finish(expected_gen)
        if sess is not None:
            return sess
        active = _active
        if active is None or (expected_gen is not None and active.generation != expected_gen):
            return None
        if active.mic_stopped:
            _active = None
            _tail_text = ""
        else:
            _active = replace(active, finish_cancelled=True)
            cleanup_pending = True
    # If paste already started, let that bounded UI operation finish. The
    # invalidation above prevents the worker from arming a submit afterward.
    with _finish_effect_lock:
        return False if cleanup_pending else None


def mark_mic_stopped(generation: int) -> bool:
    global _active
    with _lock:
        if _active is None or _active.generation != generation:
            return False
        _active = replace(_active, mic_stopped=True)
        return not _active.finish_cancelled


def _owns_stopped_session_locked(generation: int) -> bool:
    sess = _clear_if_expired_locked()
    return (
        sess is not None and sess.generation == generation
        and sess.mic_stopped and not sess.finish_cancelled
    )


@contextmanager
def finish_paste(generation: int):
    """Admit a bounded composer update while this finish still owns the session."""
    with _finish_effect_lock:
        with _lock:
            allowed = _owns_stopped_session_locked(generation)
        yield allowed


def arm_finished_submit(session: VoiceSession) -> bool:
    """Publish the submit gate and leave standby if this finish is still current."""
    with _lock:
        if not _owns_stopped_session_locked(session.generation):
            return False
        arm_pending_submit(session.target)
        release_session(expected_gen=session.generation)
        return True


def release_session(expected_gen: int | None = None) -> VoiceSession | None:
    """Release the active session (restoring Jarvis speech and tools)."""
    global _active, _tail_text
    with _lock:
        sess = _clear_if_expired_locked()
        if sess is None:
            return None
        if expected_gen is not None and sess.generation != expected_gen:
            return None
        _active = None
        _tail_text = ""
        return sess


def cancel(expected_gen: int | None = None) -> VoiceSession | None:
    """Release tracking only; callers that own native recording must stop it first."""
    with _finish_effect_lock:
        return release_session(expected_gen=expected_gen)


def feed_transcript_chunk(
    chunk: str,
    assistant_name: str = "",
) -> tuple[Literal["none", "finish", "cancel"], int]:
    """Append a bounded transcription chunk and check for finish/cancel commands.

    Returns ``(command, generation)``. Returns ``("none", 0)`` if no session is active.
    """
    global _tail_text
    cleaned = _CTRL_RE.sub("", str(chunk or "")).strip()
    if not cleaned:
        return ("none", 0)
    expired_gen: int | None = None
    with _lock:
        sess, expired_gen = _check_expiry_locked()
        if sess is None or sess.finish_cancelled:
            sess_active = False
        else:
            sess_active = True
            combined = f"{_tail_text} {cleaned}".strip() if _tail_text else cleaned
            words = combined.split()
            if len(words) > _TAIL_WORDS:
                combined = " ".join(words[-_TAIL_WORDS:])
            _tail_text = combined[-_TAIL_CHARS:]
            name = assistant_name.strip() or sess.assistant_name
            gen = sess.generation
            window = _tail_text
            finishing = sess.finishing
    _dispatch_expiry_cleanup(expired_gen)
    if not sess_active:
        return ("none", 0)
    command = match_voice_command(window, name)
    return ("none" if finishing and command == "finish" else command, gen)


def arm_pending_submit(
    target: Literal["app", "ide"],
    *,
    timeout_s: float = _SUBMIT_TIMEOUT_S,
) -> PendingSubmit:
    """Arm a short-lived voice confirmation gate for submitting the drafted prompt."""
    with voice_confirm.lock:
        pending = PendingSubmit(
            generation=voice_confirm.next_generation(),
            target=target,
            expires_at=time.monotonic() + max(5.0, min(120.0, float(timeout_s))),
        )
        voice_confirm.arm(pending)
        return pending


def is_submit_pending() -> bool:
    return isinstance(voice_confirm.active(), PendingSubmit)


def claim_pending_submit(expected_gen: int | None = None) -> PendingSubmit | None:
    return voice_confirm.claim(PendingSubmit, expected_gen)


def clear_pending_submit() -> None:
    claim_pending_submit()


def match_submit_reply(text: str) -> Literal["none", "confirm", "cancel"]:
    """Classify a short spoken yes/no confirmation reply for ``submit_prompt``."""
    raw = _CTRL_RE.sub("", str(text or "")).strip().lower()
    if not raw:
        return "none"
    # Keep Unicode letters (e.g. Malayalam) while stripping edge punctuation.
    cleaned = raw.strip(" .,!?;:\"'`()[]{}…")
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned or len(cleaned.split()) > 5:
        return "none"
    if cleaned in _SUBMIT_NO_PHRASES:
        return "cancel"
    if cleaned in _SUBMIT_YES_PHRASES:
        return "confirm"
    # Normalized elongation check for English tokens (e.g., "yeahh send it").
    norm = " ".join(t for t in (_normalize_word(w) for w in cleaned.split()) if t)
    if norm in _SUBMIT_NO_PHRASES:
        return "cancel"
    if norm in _SUBMIT_YES_PHRASES:
        return "confirm"
    return "none"


def evaluate_pending_submit_chunk(
    chunk: str,
) -> tuple[Literal["none", "confirm", "cancel"], int, Literal["app", "ide"] | None]:
    """Check a live user transcript chunk against an active pending-submit gate."""
    pending = voice_confirm.active()
    if not isinstance(pending, PendingSubmit):
        return "none", 0, None
    return match_submit_reply(chunk), pending.generation, pending.target


def arm_pending_project_create(
    target: Literal["app", "ide"],
    project_name: str = "",
    parent_dir: str = "",
    *,
    timeout_s: float = _SUBMIT_TIMEOUT_S,
) -> PendingProjectCreate:
    """Arm a short-lived voice confirmation gate for Antigravity ``New Project``."""
    safe_name = _CTRL_RE.sub("", str(project_name or "")).strip()[:120]
    safe_parent = _CTRL_RE.sub("", str(parent_dir or "")).strip()[:500]
    with voice_confirm.lock:
        pending = PendingProjectCreate(
            generation=voice_confirm.next_generation(),
            target=target,
            project_name=safe_name,
            parent_dir=safe_parent,
            expires_at=time.monotonic() + max(5.0, min(120.0, float(timeout_s))),
        )
        voice_confirm.arm(pending)
        return pending


def is_project_create_pending() -> bool:
    return isinstance(voice_confirm.active(), PendingProjectCreate)


def claim_pending_project_create(expected_gen: int | None = None) -> PendingProjectCreate | None:
    return voice_confirm.claim(PendingProjectCreate, expected_gen)


def clear_pending_project_create() -> None:
    claim_pending_project_create()


def match_project_create_reply(text: str) -> Literal["none", "confirm", "cancel"]:
    """Classify a short spoken yes/no reply for Antigravity ``New Project``."""
    raw = _CTRL_RE.sub("", str(text or "")).strip().lower()
    if not raw:
        return "none"
    cleaned = re.sub(r"[,;]+", " ", raw.strip(" .,!?;:\"'`()[]{}…"))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or len(cleaned.split()) > 8:
        return "none"
    if cleaned in _SUBMIT_NO_PHRASES or any(
        sub in cleaned for sub in _PROJECT_CREATE_NO_SUBSTRINGS
    ):
        return "cancel"
    if cleaned in _PROJECT_CREATE_YES_PHRASES:
        return "confirm"
    norm = " ".join(t for t in (_normalize_word(w) for w in cleaned.split()) if t)
    if norm in _SUBMIT_NO_PHRASES or any(
        sub in norm for sub in _PROJECT_CREATE_NO_SUBSTRINGS
    ):
        return "cancel"
    if norm in _PROJECT_CREATE_YES_PHRASES:
        return "confirm"
    return "none"


def evaluate_pending_project_create_chunk(
    chunk: str,
) -> tuple[Literal["none", "confirm", "cancel"], int, str]:
    """Check a live user transcript chunk against a pending project-create gate."""
    pending = voice_confirm.active()
    if not isinstance(pending, PendingProjectCreate):
        return "none", 0, ""
    return match_project_create_reply(chunk), pending.generation, pending.project_name
