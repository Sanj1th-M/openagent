"""One pending owner for deterministic spoken confirmations."""

from __future__ import annotations

import threading
import time
from typing import Protocol, TypeVar


class Request(Protocol):
    @property
    def generation(self) -> int: ...

    @property
    def expires_at(self) -> float: ...


_T = TypeVar("_T", bound=Request)
lock = threading.RLock()
_pending: Request | None = None
_generation = 0


def next_generation() -> int:
    global _generation
    with lock:
        _generation += 1
        return _generation


def arm(request: Request) -> None:
    global _pending
    with lock:
        _pending = request


def clear() -> None:
    global _pending
    with lock:
        _pending = None


def active() -> Request | None:
    global _pending
    with lock:
        if _pending is not None and time.monotonic() > _pending.expires_at:
            _pending = None
        return _pending


def claim(kind: type[_T], expected_gen: int | None = None) -> _T | None:
    global _pending
    with lock:
        request = active()
        if not isinstance(request, kind):
            return None
        if expected_gen is not None and request.generation != expected_gen:
            return None
        _pending = None
        return request


class Utterance:
    """Collect a bounded reply, bound to the request present at its start."""

    def __init__(self) -> None:
        self._request: Request | None = None
        self._started = False
        self._text = ""
        self._overflow = False

    def feed(self, text: str, *, finished: bool, enabled: bool) -> tuple[Request | None, str]:
        if not self._started:
            self._request = active() if enabled else None
            self._started = True
        if not enabled:
            self._request = None
        if self._request is not None and text:
            if len(self._text) + len(text) + 1 > 512:
                self._overflow = True
            elif not self._overflow:
                self._text = f"{self._text} {text}".strip()
        if not finished:
            return None, ""
        request, reply = self._request, self._text
        if self._overflow or request is not active():
            request = None
        self.__init__()
        return request, reply
