"""
Push-to-talk — hold a key, speak, release.

Why this exists
---------------
Wake-word is hands-free but it is not always what you want: in a meeting, in a
noisy room, or when you simply do not feel like saying a name out loud, a key
you hold is faster and never mishears. It is also the natural way to use the
assistant while another window has focus.

How it works, and what it costs
-------------------------------
Zero new dependencies, best available mechanism per platform:

* **Windows** — `GetAsyncKeyState` polled from one small thread. This is
  deliberately *not* `RegisterHotKey`, which only reports a press: push-to-talk
  needs the release too, and it needs to work while another application has
  focus. Polling two virtual-key codes 30 times a second is a rounding error of
  CPU and needs no message loop.
* **macOS / Linux** — no portable way to read global key state without pulling
  in a new package or asking for accessibility permissions, so the chord is
  bound as an application shortcut instead: it works whenever the assistant's
  window has focus. `scope` reports which of the two you got, so the UI can say
  so honestly rather than pretending.

The class never raises. If the platform hook cannot be installed it simply
reports `scope == "window"` and the Qt shortcut carries it.
"""

from __future__ import annotations

import platform
import threading
import time
from typing import Callable

_OS = platform.system()

# The default chord. Ctrl+Space is free in most desktop environments and is the
# same finger shape on every keyboard layout, which matters for a worldwide app.
DEFAULT_CHORD = ("ctrl", "space")

# Windows virtual-key codes for the names we accept.
_VK = {
    "ctrl": 0x11, "shift": 0x10, "alt": 0x12,
    "space": 0x20, "f8": 0x77, "f9": 0x78, "f10": 0x79,
    "capslock": 0x14, "insert": 0x2D,
}

# Qt key sequence text for the same chord, used by the windowed fallback.
_QT_NAME = {"ctrl": "Ctrl", "shift": "Shift", "alt": "Alt", "space": "Space",
            "f8": "F8", "f9": "F9", "f10": "F10",
            "capslock": "CapsLock", "insert": "Ins"}

_POLL_HZ = 30.0
# A key has to be down this long before we call it speech. It stops a stray
# brush of the chord from opening the microphone.
_DEBOUNCE_S = 0.06


def chord_label(chord=DEFAULT_CHORD) -> str:
    """Human-readable name of the chord, for the UI and the logs."""
    return "+".join(_QT_NAME.get(k, k.title()) for k in chord)


def qt_sequence(chord=DEFAULT_CHORD) -> str:
    """The same chord as a QKeySequence string."""
    return "+".join(_QT_NAME.get(k, k.title()) for k in chord)


class PushToTalk:
    """Calls `on_change(held: bool)` whenever the chord is pressed or released.

    Start it once; it is safe to start and stop repeatedly, and safe to stop a
    detector that never started.
    """

    def __init__(self, on_change: Callable[[bool], None], chord=DEFAULT_CHORD):
        self._on_change = on_change
        self._chord = tuple(chord)
        self._lock = threading.RLock()
        self._lifecycle_lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._held = False
        self._scope = "window"
        self._gen = 0

    # ── state ───────────────────────────────────────────────────────────────

    @property
    def held(self) -> bool:
        with self._lock:
            return self._held

    @property
    def scope(self) -> str:
        """'global' once a system-wide hook is running, else 'window'."""
        with self._lock:
            return self._scope

    @property
    def label(self) -> str:
        return chord_label(self._chord)

    # ── lifecycle ───────────────────────────────────────────────────────────

    def start(self) -> str:
        """Begin watching. Returns the scope actually achieved."""
        with self._lifecycle_lock:
            self.stop()
            with self._lock:
                self._gen += 1
                gen = self._gen
                self._stop.clear()
                self._held = False
                if _OS == "Windows" and self._can_poll():
                    self._scope = "global"
                    t = threading.Thread(
                        target=self._poll_loop,
                        args=(gen,),
                        name="push-to-talk",
                        daemon=True,
                    )
                    self._thread = t
                    t.start()
                else:
                    self._scope = "window"
                return self._scope

    def stop(self, notify: bool = True) -> None:
        notify_release = False
        with self._lifecycle_lock:
            with self._lock:
                self._gen += 1
                self._stop.set()
                t, self._thread = self._thread, None
            if t is not None and t is not threading.current_thread() and t.is_alive():
                t.join(timeout=1.0)
            thread_exited = t is None or not t.is_alive()
            with self._lock:
                self._scope = "window"
                if self._held:
                    self._held = False
                    if notify and thread_exited:
                        notify_release = True
        if notify_release:
            self._notify(False)

    # ── the windowed fallback drives this directly ──────────────────────────

    def set_held(self, held: bool) -> None:
        """Feed a press/release from a Qt shortcut (non-Windows, or no hook)."""
        self._set_held(bool(held))

    # ── internals ───────────────────────────────────────────────────────────

    def _can_poll(self) -> bool:
        try:
            import ctypes
            ctypes.windll.user32.GetAsyncKeyState  # noqa: B018 — presence check
            return all(k in _VK for k in self._chord)
        except Exception:
            return False

    def _notify(self, held: bool) -> None:
        try:
            self._on_change(held)
        except Exception:
            pass          # a listener fault must never kill the watcher

    def _set_held(self, held: bool, *, expected_gen: int | None = None) -> bool:
        with self._lock:
            if expected_gen is not None and (
                self._gen != expected_gen or self._stop.is_set()
            ):
                return False
            if held == self._held:
                return False
            self._held = held
        self._notify(held)
        return True

    def _poll_loop(self, gen: int) -> None:
        try:
            import ctypes

            user32 = ctypes.windll.user32
            codes = [_VK[k] for k in self._chord]
        except Exception:
            self._finish_poll(gen)
            return

        period = 1.0 / _POLL_HZ
        down_since = 0.0

        while True:
            with self._lock:
                if self._stop.is_set() or self._gen != gen:
                    break
            try:
                # The high bit of the return value is "currently down".
                down = all(user32.GetAsyncKeyState(c) & 0x8000 for c in codes)
            except Exception:
                break     # driver or session teardown — fall back to windowed
            now = time.monotonic()
            if down:
                if down_since == 0.0:
                    down_since = now
                elif now - down_since >= _DEBOUNCE_S:
                    self._set_held(True, expected_gen=gen)
            else:
                down_since = 0.0
                self._set_held(False, expected_gen=gen)
            self._stop.wait(period)

        self._finish_poll(gen)

    def _finish_poll(self, gen: int) -> None:
        notify_release = False
        with self._lock:
            if self._gen == gen:
                self._scope = "window"
                if self._held:
                    self._held = False
                    notify_release = True
        if notify_release:
            self._notify(False)
        with self._lock:
            if self._gen == gen and self._thread is threading.current_thread():
                self._thread = None
