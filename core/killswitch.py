"""
core/killswitch.py — emergency stop, single-agent desktop lock, and optional
Windows listen-only low-level input hook monitor.

Design rules:
  • Never raises on import or on headless / non-Windows platforms.
  • Zero blocking, zero disk I/O, zero logging inside Win32 hook callbacks:
    callbacks update lightweight in-memory state only and always call
    `CallNextHookEx`.
  • Synthetic input tagged with `core.screenact.OUR_TAG` is ignored so the
    agent never triggers on its own injected events.
  • Single-agent advisory lock (`msvcrt.locking` on Windows, `fcntl.flock` on
    POSIX) prevents concurrent runs from fighting over mouse/keyboard input.
"""

from __future__ import annotations

import os
import platform
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

_OS = platform.system()  # "Windows" | "Darwin" | "Linux"

DOUBLE_ESCAPE_WINDOW_S = 1.0

# Win32 constants for listen-only low-level hooks.
_WH_KEYBOARD_LL = 13
_WH_MOUSE_LL = 14
_WM_KEYDOWN = 0x0100
_WM_SYSKEYDOWN = 0x0104
_WM_QUIT = 0x0012
_VK_ESCAPE = 0x1B


def _get_our_tag() -> int:
    """Resolve PR 1's exact `dwExtraInfo` tag constant lazily (avoids import cycle)."""
    from core.screenact import OUR_TAG

    return int(OUR_TAG)


def _default_lock_path() -> Path:
    if _OS == "Windows":
        base = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()) / "OpenAgent"
        return base / "desktop.lock"
    getuid = getattr(os, "getuid", None)
    uid = getuid() if getuid is not None else 0
    base = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir())
    return base / f"openagent-desktop-{uid}.lock"


def _is_safe_parent_dir(path: Path) -> bool:
    """Reject symlinked or foreign-owned lock directories (POSIX)."""
    import stat

    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    getuid = getattr(os, "getuid", None)
    if getuid is not None and st.st_uid != getuid():
        return False
    return True


class DesktopLock:
    """Single-agent advisory lock so two automation runs cannot fight over input."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = Path(path) if path is not None else _default_lock_path()
        self._mu = threading.Lock()
        self._fd: Optional[int] = None

    @property
    def path(self) -> Path:
        return self._path

    @property
    def locked(self) -> bool:
        with self._mu:
            return self._fd is not None

    def acquire(self) -> tuple[bool, str]:
        """Try to acquire the desktop lock non-blockingly. Never raises."""
        with self._mu:
            if self._fd is not None:
                return True, ""

            fd: Optional[int] = None
            try:
                parent = self._path.parent
                if parent.is_symlink():
                    return False, "desktop lock directory is a symlink"
                if not parent.exists():
                    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if not _is_safe_parent_dir(parent):
                    return False, "desktop lock directory is unsafe or not owned by user"
                if self._path.is_symlink():
                    return False, "desktop lock file is a symlink"

                flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(str(self._path), flags, 0o600)

                if _OS == "Windows":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    if os.fstat(fd).st_size == 0:
                        os.write(fd, b"0")
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

                self._fd = fd
                return True, ""
            except BlockingIOError:
                if fd is not None:
                    self._safe_close(fd)
                return False, "another automation run holds the desktop lock"
            except PermissionError:
                if fd is not None:
                    self._safe_close(fd)
                return False, "desktop lock permission denied or already locked"
            except OSError as exc:
                if fd is not None:
                    self._safe_close(fd)
                return False, f"desktop lock unavailable ({type(exc).__name__})"
            except Exception as exc:
                if fd is not None:
                    self._safe_close(fd)
                return False, f"desktop lock error ({type(exc).__name__})"

    def release(self) -> None:
        """Release the advisory lock if held. Safe to call multiple times."""
        with self._mu:
            fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if _OS == "Windows":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
        finally:
            self._safe_close(fd)

    @staticmethod
    def _safe_close(fd: int) -> None:
        try:
            os.close(fd)
        except OSError:
            pass

    def __enter__(self) -> "DesktopLock":
        ok, why = self.acquire()
        if not ok:
            raise RuntimeError(why)
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


class KillSwitch:
    """Thread-safe emergency stop triggered by double-Escape or `trigger()`.

    When `start()` is called on Windows, installs listen-only `WH_KEYBOARD_LL`
    and `WH_MOUSE_LL` hooks on a dedicated message-loop thread. Events tagged
    with `core.screenact.OUR_TAG` are ignored.
    """

    def __init__(
        self,
        *,
        window_s: float = DOUBLE_ESCAPE_WINDOW_S,
        on_trigger: Callable[[str], None] | None = None,
    ) -> None:
        self._window_s = max(0.05, float(window_s))
        self._on_trigger = on_trigger
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._stopped = False
        self._reason = ""
        self._last_escape_t: Optional[float] = None
        self._last_user_mouse_t: float = 0.0
        self._user_mouse_events: int = 0
        self._thread: Optional[threading.Thread] = None
        self._hook_thread_id: int = 0
        self._ready = threading.Event()
        self._hooks_active = False
        # Keep ctypes callback objects alive while Windows holds hook pointers.
        self._kb_proc: Any = None
        self._mouse_proc: Any = None

    # ── state ───────────────────────────────────────────────────────────────

    @property
    def stopped(self) -> bool:
        with self._lock:
            return self._stopped

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    @property
    def hooks_active(self) -> bool:
        with self._lock:
            return self._hooks_active

    @property
    def user_mouse_events(self) -> int:
        with self._lock:
            return self._user_mouse_events

    def check(self) -> tuple[bool, str]:
        """Atomically return `(stopped, reason)`."""
        with self._lock:
            return self._stopped, self._reason

    def on_escape(self, t: float | None = None) -> bool:
        """Record an Escape press at timestamp `t`; returns True when stop triggers.

        Safe to call from inside a low-level hook callback: updates only
        in-memory state (no disk I/O, no logging, no user callbacks).
        """
        now = time.monotonic() if t is None else float(t)
        with self._lock:
            prev = self._last_escape_t
            if prev is not None and 0.0 <= (now - prev) <= self._window_s:
                self._last_escape_t = None
                if not self._stopped:
                    self._stopped = True
                    self._reason = "double-escape kill switch triggered"
                return True
            self._last_escape_t = now
            return False

    def _note_user_mouse(self, t: float | None = None) -> None:
        """Lightweight in-memory update for non-injected mouse hook events."""
        now = time.monotonic() if t is None else float(t)
        with self._lock:
            self._last_user_mouse_t = now
            self._user_mouse_events += 1

    def trigger(self, reason: str = "stopped") -> None:
        """Engage the kill switch with `reason` (preserving any earlier reason)."""
        notify: Optional[Callable[[str], None]] = None
        clean_reason = str(reason or "stopped")
        with self._lock:
            if not self._stopped:
                self._stopped = True
                self._reason = clean_reason
                notify = self._on_trigger
            else:
                clean_reason = self._reason
        if notify is not None:
            try:
                notify(clean_reason)
            except Exception:
                pass

    def reset(self) -> None:
        """Clear stopped state and escape debounce timestamp."""
        with self._lock:
            self._stopped = False
            self._reason = ""
            self._last_escape_t = None

    # ── optional Windows listen-only LL hooks ───────────────────────────────

    def start(self, *, require_hooks: bool = False) -> bool:
        """Start the Windows LL hook listener thread. Returns True if hooks installed.

        On non-Windows platforms returns False (and triggers stop when
        `require_hooks=True` to fail closed). Never raises.
        """
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return self.hooks_active

            if _OS != "Windows":
                if require_hooks:
                    self.trigger("low-level hooks requested on unsupported platform")
                return False

            try:
                our_tag = _get_our_tag()
            except Exception:
                if require_hooks:
                    self.trigger("could not resolve input tag constant")
                return False

            self._ready.clear()
            with self._lock:
                self._hooks_active = False
                self._hook_thread_id = 0

            thread = threading.Thread(
                target=self._hook_loop,
                args=(our_tag, require_hooks),
                name="killswitch-hooks",
                daemon=True,
            )
            self._thread = thread
            thread.start()

            if not self._ready.wait(timeout=1.5):
                if require_hooks:
                    self.trigger("low-level hook startup timed out")
                self.stop()
                return False

            active = self.hooks_active
            if not active and require_hooks:
                self.trigger("low-level hook installation failed")
            return active

    def stop(self, timeout_s: float = 2.0) -> None:
        """Post `WM_QUIT` to the hook thread and wait for clean exit."""
        with self._lifecycle_lock:
            thread = self._thread
            with self._lock:
                tid = self._hook_thread_id
            if thread is not None and thread.is_alive() and tid:
                try:
                    import ctypes
                    from ctypes import wintypes

                    user32 = ctypes.WinDLL("user32", use_last_error=True)
                    user32.PostThreadMessageW.argtypes = [
                        wintypes.DWORD,
                        wintypes.UINT,
                        wintypes.WPARAM,
                        wintypes.LPARAM,
                    ]
                    user32.PostThreadMessageW.restype = wintypes.BOOL
                    user32.PostThreadMessageW(tid, _WM_QUIT, 0, 0)
                except Exception:
                    pass
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=max(0.1, float(timeout_s)))
            self._thread = None
            with self._lock:
                self._hooks_active = False
                self._hook_thread_id = 0
            self._kb_proc = None
            self._mouse_proc = None

    def _hook_loop(self, our_tag: int, require_hooks: bool) -> None:
        import ctypes
        from ctypes import wintypes

        ulong_ptr = ctypes.c_size_t
        lresult = ctypes.c_ssize_t

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [
                ("vkCode", wintypes.DWORD),
                ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ulong_ptr),
            ]

        class POINT(ctypes.Structure):
            _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

        class MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [
                ("pt", POINT),
                ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ulong_ptr),
            ]

        class MSG(ctypes.Structure):
            _fields_ = [
                ("hwnd", wintypes.HWND),
                ("message", wintypes.UINT),
                ("wParam", wintypes.WPARAM),
                ("lParam", wintypes.LPARAM),
                ("time", wintypes.DWORD),
                ("pt", POINT),
            ]

        hook_proc_t = ctypes.WINFUNCTYPE(lresult, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        user32.SetWindowsHookExW.argtypes = [
            ctypes.c_int,
            hook_proc_t,
            wintypes.HINSTANCE,
            wintypes.DWORD,
        ]
        user32.SetWindowsHookExW.restype = wintypes.HANDLE
        user32.CallNextHookEx.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        user32.CallNextHookEx.restype = lresult
        user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
        user32.UnhookWindowsHookEx.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [
            ctypes.POINTER(MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.GetMessageW.restype = ctypes.c_int
        user32.PeekMessageW.argtypes = [
            ctypes.POINTER(MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.UINT,
        ]
        user32.PeekMessageW.restype = wintypes.BOOL
        user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
        user32.TranslateMessage.restype = wintypes.BOOL
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
        user32.DispatchMessageW.restype = lresult
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        def _kb_cb(n_code: int, w_param: int, l_param: int) -> int:
            try:
                if n_code >= 0 and w_param in (_WM_KEYDOWN, _WM_SYSKEYDOWN) and l_param:
                    info = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    if int(info.dwExtraInfo) != our_tag and int(info.vkCode) == _VK_ESCAPE:
                        self.on_escape()
            except Exception:
                pass
            return int(user32.CallNextHookEx(None, n_code, w_param, l_param))

        def _mouse_cb(n_code: int, w_param: int, l_param: int) -> int:
            try:
                if n_code >= 0 and l_param:
                    info = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    if int(info.dwExtraInfo) != our_tag:
                        self._note_user_mouse()
            except Exception:
                pass
            return int(user32.CallNextHookEx(None, n_code, w_param, l_param))

        kb_proc = hook_proc_t(_kb_cb)
        mouse_proc = hook_proc_t(_mouse_cb)
        self._kb_proc = kb_proc
        self._mouse_proc = mouse_proc

        kb_hook = None
        mouse_hook = None
        try:
            with self._lock:
                self._hook_thread_id = int(kernel32.GetCurrentThreadId())
            hmod = kernel32.GetModuleHandleW(None)
            kb_hook = user32.SetWindowsHookExW(_WH_KEYBOARD_LL, kb_proc, hmod, 0)
            mouse_hook = user32.SetWindowsHookExW(_WH_MOUSE_LL, mouse_proc, hmod, 0)
            if not kb_hook or not mouse_hook:
                if require_hooks:
                    self.trigger("low-level hook installation failed")
                self._ready.set()
                return

            msg = MSG()
            # Ensure the thread's Win32 message queue exists before signalling ready
            # so an immediate stop() / PostThreadMessageW(WM_QUIT) is never dropped.
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            with self._lock:
                self._hooks_active = True
            self._ready.set()

            while True:
                ret = int(user32.GetMessageW(ctypes.byref(msg), None, 0, 0))
                if ret == -1:
                    self.trigger("hook message loop failed (GetMessageW returned -1)")
                    break
                if ret == 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            if require_hooks:
                self.trigger("low-level hook listener crashed")
            self._ready.set()
        finally:
            if kb_hook:
                try:
                    user32.UnhookWindowsHookEx(kb_hook)
                except Exception:
                    pass
            if mouse_hook:
                try:
                    user32.UnhookWindowsHookEx(mouse_hook)
                except Exception:
                    pass
            with self._lock:
                self._hooks_active = False
                self._hook_thread_id = 0
            self._kb_proc = None
            self._mouse_proc = None


# Process-wide default instance (no threads, hooks, or files touched on import).
DEFAULT_KILLSWITCH = KillSwitch()
