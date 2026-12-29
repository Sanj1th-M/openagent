"""
JARVIS action — open an application, and know whether it actually opened.

WHAT WAS WRONG WITH THIS FILE
    It answered "Opened Spotify." whenever its launcher returned True, and on
    Windows the launcher returned True immediately after

        subprocess.Popen(app_name, shell=True)

    which succeeds because a SHELL started — not because an application did. A
    misspelling, an app that was never installed, an installer that moved:
    every one of them produced "Opened Spotify.", said out loud, while nothing
    appeared on screen.

    The same line was also a command injection. `shutil.which(name.split(".")[0])`
    passed "notepad.exe & whoami" because `which("notepad")` succeeds, and the
    whole string then went to a shell unquoted. Verified before it was changed.

WHAT IT DOES NOW
    * No shell, anywhere. Executables are resolved to a path and started as an
      argument vector; URI schemes go through the OS handler.
    * It watches the process table for a NEW process answering to the name, and
      only says `done` when one appears. When none does, it says `unverified`
      and the assistant tells the user it could not confirm — which is true,
      and is something they can act on.
    * It answers in milliseconds and verifies behind that, so asking to open
      something no longer costs the conversation one to four seconds.

WHY IT IS NOT A LIST OF APPLICATIONS
    Nothing here knows in advance what exists. Verification asks the running
    machine what appeared; matching compares against whatever is running. The
    alias map in core/appidentity.py covers the handful of names that differ
    BETWEEN OPERATING SYSTEMS and restricts nothing — every other name falls
    through untouched, which is what makes software nobody here has heard of
    work exactly as well as the software we have.
"""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from core import appidentity, outcome, runtime_log
from core.lazyimport import LazyModule, installed

_LOG = runtime_log.get_logger("open_app")

_PYAUTOGUI = installed("pyautogui")
pyautogui = LazyModule("pyautogui")

_SYSTEM = platform.system()          # "Windows" | "Darwin" | "Linux"

# How long to keep watching for the application to appear. Chosen from the two
# ends of the range rather than the middle: a text editor is up in a fraction
# of a second, a game launcher can take ten, and a limit that suits the first
# reports the second as broken.
_LAUNCH_TIMEOUT = 12.0

# Nothing here is a keyword list. The Start-Menu / Spotlight fallback types the
# name and presses Enter, which is what a person does, and works in every
# language the desktop is running in.
_SEARCH_SETTLE = 0.8


# ─────────────────────────────────────────────────────────────────────────────
#  Per-OS launching — no shell on any path
# ─────────────────────────────────────────────────────────────────────────────
def _desktop_search(app_name: str) -> bool:
    """Type the name into the desktop's own search and press Enter.

    The last resort, and the only one that reaches Store apps, shortcuts and
    anything else with no executable on PATH. It is also the one that cannot be
    verified from its own return value — which is fine, because nothing here is
    trusted on its own any more; the process table decides.
    """
    if not _PYAUTOGUI:
        return False
    try:
        if _SYSTEM == "Darwin":
            pyautogui.hotkey("command", "space")
        else:
            pyautogui.press("win")
        time.sleep(_SEARCH_SETTLE)
        pyautogui.write(app_name, interval=0.05)
        time.sleep(_SEARCH_SETTLE)
        pyautogui.press("enter")
        return True
    except Exception as exc:
        print(f"[open_app] desktop search failed: {exc}")
        return False


_WINDOWS_APP_NAME_RE = re.compile(r"^[A-Za-z0-9._ -]{1,120}$")
_SHIM_EXTS = frozenset({".cmd", ".bat"})
_CHROMIUM_MAXIMIZE_STEMS = frozenset(
    {"chrome", "msedge", "brave", "opera", "vivaldi", "chromium"}
)


def _exe_launch_args(exe_path: str) -> list[str]:
    """Return argv for launching an executable (maximizing Chromium browsers)."""
    stem = appidentity.fold(os.path.splitext(os.path.basename(exe_path))[0])
    if stem in _CHROMIUM_MAXIMIZE_STEMS:
        return [exe_path, "--start-maximized"]
    return [exe_path]


def _is_browser_app(spoken: str, launcher_name: str = "") -> bool:
    """True when the requested application is a web browser."""
    for raw in (spoken, launcher_name):
        stem = appidentity.fold(os.path.splitext(os.path.basename(raw or ""))[0])
        if stem in _BROWSER_STEMS or stem in {"googlechrome", "microsoftedge", "chromium"}:
            return True
    return False


def _safe_local_programs_root() -> Path | None:
    """Return the resolved per-user Programs directory on Windows, or None."""
    raw = os.environ.get("LOCALAPPDATA", "").strip()
    if not raw:
        return None
    try:
        root = Path(raw).resolve() / "Programs"
        if root.is_symlink() or not root.is_dir():
            return None
        return root.resolve()
    except OSError:
        return None


def _resolve_windows_installed_exe(app_name: str) -> str | None:
    """Resolve an installed GUI `.exe` under `%LOCALAPPDATA%\\Programs`.

    Fixes multi-product installs where a CLI `.CMD` shim on PATH shadows a
    desktop app (e.g. `Antigravity IDE\\bin\\antigravity.CMD` shadowing
    `Programs\\Antigravity\\Antigravity.exe`) and disambiguates apps sharing
    the same filename (`Programs\\Antigravity\\Antigravity.exe` vs
    `Programs\\Antigravity IDE\\Antigravity.exe`).
    """
    raw = (app_name or "").strip()
    if not raw or not _WINDOWS_APP_NAME_RE.match(raw):
        return None
    root = _safe_local_programs_root()
    if root is None:
        return None

    target_fold = appidentity.fold(raw)
    if not target_fold:
        return None

    try:
        entries = list(root.iterdir())
    except OSError:
        return None

    matched_dir: Path | None = None
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        if appidentity.fold(entry.name) == target_fold:
            matched_dir = entry
            break
    if matched_dir is None:
        return None

    try:
        resolved_dir = matched_dir.resolve()
        resolved_dir.relative_to(root)
    except (OSError, ValueError):
        return None

    preferred_stems = {target_fold}
    if target_fold.endswith("ide"):
        preferred_stems.add(target_fold[:-3])

    best: Path | None = None
    try:
        children = list(resolved_dir.iterdir())
    except OSError:
        return None

    for child in children:
        if child.is_symlink() or not child.is_file():
            continue
        if child.suffix.lower() != ".exe":
            continue
        stem_fold = appidentity.fold(child.stem)
        if stem_fold.startswith("uninstall"):
            continue
        try:
            resolved_exe = child.resolve()
            resolved_exe.relative_to(resolved_dir)
        except (OSError, ValueError):
            continue
        if stem_fold == target_fold:
            return str(resolved_exe)
        if stem_fold in preferred_stems and best is None:
            best = resolved_exe
    return str(best) if best is not None else None


def _matches_expected_exe(candidate: appidentity.Match, expected_exe: str) -> bool:
    """True when `candidate` runs from `expected_exe` (or exe path is unreadable)."""
    if not expected_exe:
        return True
    if not candidate.exe:
        return False
    return os.path.normcase(os.path.normpath(candidate.exe)) == os.path.normcase(
        os.path.normpath(expected_exe)
    )


def _launch_windows(app_name: str, *, preferred_exe: str | None = None) -> bool:
    """-> was a launch REQUESTED successfully. Never 'did it open'.

    Four routes, none of them a shell:
      1. an exact installed GUI `.exe` under `%LOCALAPPDATA%\\Programs`.
      2. an executable on PATH (preferring real `.exe` over `.CMD`/`.BAT` shims).
      3. a URI scheme such as `ms-settings:` via os.startfile.
      4. the Windows taskbar / Start Menu search bar (_desktop_search).
    """
    exe = preferred_exe or _resolve_windows_installed_exe(app_name)
    if exe:
        try:
            # Redirect all three std streams to DEVNULL so GUI apps launched
            # from pythonw.exe do not receive a pre-broken stdout/stderr pipe.
            subprocess.Popen(
                _exe_launch_args(exe),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
            return True
        except Exception as exc:
            _LOG.warning(f"Installed exe launch failed ({type(exc).__name__})")

    resolved = shutil.which(app_name)
    if resolved:
        ext = os.path.splitext(resolved)[1].lower()
        if ext in _SHIM_EXTS:
            # Avoid running a CLI shim when a GUI binary wasn't checked via alias.
            _LOG.info("Skipping CLI shim on PATH in favor of desktop lookup")
            resolved = None
    if resolved:
        try:
            # Redirect all three std streams to DEVNULL so GUI apps launched
            # from pythonw.exe do not receive a pre-broken stdout/stderr pipe.
            subprocess.Popen(
                _exe_launch_args(resolved),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
            return True
        except Exception as exc:
            _LOG.warning(f"PATH launch failed ({type(exc).__name__})")

    scheme, _, rest = app_name.partition(":")
    if rest and scheme and scheme.isalnum() and len(scheme) > 1:
        try:
            os.startfile(app_name)  # noqa: S606 — no shell involved
            return True
        except Exception as exc:
            _LOG.warning(f"URI launch failed ({type(exc).__name__})")

    return _desktop_search(app_name)


def _launch_macos(app_name: str) -> bool:
    for candidate in (app_name, f"{app_name}.app"):
        try:
            result = subprocess.run(
                ["open", "-a", candidate], capture_output=True, timeout=8
            )
            if result.returncode == 0:
                return True
        except Exception:
            pass

    binary = shutil.which(app_name) or shutil.which(app_name.lower())
    if binary:
        try:
            subprocess.Popen(
                [binary], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            return True
        except Exception:
            pass

    return _desktop_search(app_name)


_LINUX_TERMINALS = [
    "x-terminal-emulator", "gnome-terminal", "konsole", "xfce4-terminal",
    "xterm", "lxterminal", "mate-terminal", "tilix", "alacritty", "kitty",
]


def _launch_linux(app_name: str) -> bool:
    # "terminal" means whichever one this distribution actually ships.
    if app_name in ("x-terminal-emulator", "gnome-terminal", "terminal"):
        for term in _LINUX_TERMINALS:
            path = shutil.which(term)
            if not path:
                continue
            try:
                subprocess.Popen(
                    [path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
                return True
            except Exception:
                continue

    binary = (
        shutil.which(app_name)
        or shutil.which(app_name.lower())
        or shutil.which(app_name.lower().replace(" ", "-"))
        or shutil.which(app_name.lower().replace(" ", "_"))
    )
    if binary:
        try:
            subprocess.Popen(
                [binary], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            return True
        except Exception:
            pass

    for name in (
        app_name.lower(),
        app_name.lower().replace(" ", "-"),
        app_name.lower().replace(" ", ""),
    ):
        try:
            result = subprocess.run(
                ["gtk-launch", name], capture_output=True, timeout=5
            )
            if result.returncode == 0:
                return True
        except FileNotFoundError:
            break
        except Exception:
            pass

    try:
        result = subprocess.run(
            ["xdg-open", app_name], capture_output=True, timeout=5
        )
        if result.returncode == 0:
            return True
    except Exception:
        pass

    return _desktop_search(app_name)


_LAUNCHERS = {
    "Windows": _launch_windows,
    "Darwin": _launch_macos,
    "Linux": _launch_linux,
}


# ─────────────────────────────────────────────────────────────────────────────
#  HUD helpers — no-ops without a player, exactly as the whatsapp plugins do
# ─────────────────────────────────────────────────────────────────────────────
def _get_asst_name(player=None) -> str:
    if player and hasattr(player, "assistant_name"):
        try:
            return player.assistant_name()
        except Exception:
            pass
    try:
        from memory.config_manager import get_assistant_name
        return get_assistant_name()
    except Exception:
        return "Jarvis"


def _log(player, message: str) -> None:
    if player:
        try:
            player.write_log(message)
        except Exception:
            pass


def _say(player, instruction: str) -> None:
    if player and hasattr(player, "request_say"):
        try:
            player.request_say(instruction)
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
#  Launch + verify, off the conversation's thread
# ─────────────────────────────────────────────────────────────────────────────
_BROWSER_STEMS = frozenset({"chrome", "msedge", "firefox", "brave", "opera", "vivaldi", "safari"})

# Ordinary browser tab windows append the browser's product suffix to the
# window title (e.g. "YouTube - Google Chrome", "YouTube - Microsoft Edge").
# Installed standalone web-app (PWA) windows omit that suffix and expose only
# the app/page title, which is the signal that distinguishes them from tabs.
_BROWSER_TAB_SUFFIXES = (
    " - google chrome",
    " - chrome",
    " - microsoft edge",
    " - edge",
    " - mozilla firefox",
    " \u2014 mozilla firefox",
    " - firefox",
    " - brave",
    " - opera",
    " - vivaldi",
    " - chromium",
    " - safari",
)


def _focus_launched(
    match: appidentity.Match,
    spoken: str,
    before: set[int],
    timeout: float = 1.5,
    expected_exe: str = "",
    maximize: bool = False,
) -> bool:
    """Focus the launch candidate, refreshing matches as GUI processes appear."""
    deadline = time.monotonic() + timeout
    while True:
        candidates = [match]
        candidates.extend(
            candidate
            for candidate in appidentity.running(spoken, include_self=True)
            if candidate.pid != match.pid
            and appidentity.is_launch_candidate(
                candidate,
                before,
                accept=lambda item: (
                    not _is_browser_tab_false_positive(spoken, item)
                    and _matches_expected_exe(item, expected_exe)
                ),
            )
        )
        for candidate in candidates:
            focused = (
                appidentity.focus(candidate, maximize=True)
                if maximize
                else appidentity.focus(candidate)
            )
            if focused:
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.15)


def _launch_and_verify(
    player,
    spoken: str,
    launcher_name: str,
    before: set[int],
    expected_exe: str = "",
) -> None:
    """Verify launch and bring the opened window to the foreground.

    Silence means it worked: the window is on the user's screen and a second
    announcement over the top of it is noise — the same reasoning
    whatsapp_call.py applies to a phone that is already ringing.
    """
    try:
        launcher = _LAUNCHERS[_SYSTEM]
        if _SYSTEM == "Windows" and expected_exe:
            requested = _launch_windows(launcher_name, preferred_exe=expected_exe)
        else:
            requested = launcher(launcher_name)
        if not requested and launcher_name.lower() != spoken.lower():
            if _SYSTEM == "Windows" and expected_exe:
                requested = _launch_windows(spoken, preferred_exe=expected_exe)
            else:
                requested = launcher(spoken)

        appeared = appidentity.wait_for_launch(
            launcher_name if expected_exe else spoken,
            before,
            timeout=_LAUNCH_TIMEOUT,
            accept=lambda candidate: (
                not _is_browser_tab_false_positive(spoken, candidate)
                and _matches_expected_exe(candidate, expected_exe)
            ),
        )
        if appeared is not None:
            is_browser = _is_browser_app(spoken, launcher_name)
            focus_kw = {"maximize": True} if is_browser else {}
            if _focus_launched(
                appeared,
                launcher_name if expected_exe else spoken,
                before,
                expected_exe=expected_exe,
                **focus_kw,
            ):
                _log(player, f"{_get_asst_name(player)}: {appeared.label} is open.")
                return
            trouble = (
                f"{spoken} started ({appeared.label}), but its foreground "
                f"window could not be confirmed"
            )
            _log(player, f"{_get_asst_name(player)}: {trouble}")
            _say(
                player,
                "Tell the user, in one short sentence in their own "
                f"language: {trouble}",
            )
            return

        if not requested:
            trouble = (f"{spoken} could not be started - nothing on this system "
                       f"answers to that name, so it may not be installed")
        else:
            trouble = (f"{spoken} was asked to start but no new application "
                       f"appeared within {int(_LAUNCH_TIMEOUT)} seconds, so it "
                       f"is NOT confirmed open - it may be slow to load, or not "
                       f"installed under that name")

        allow_browser_fallback = not bool(expected_exe)
        failure_result = outcome.failed(
            "open_app",
            trouble,
            app=spoken,
            desktop_app_found=bool(expected_exe),
            browser_fallback=allow_browser_fallback,
        )
        _log(player, f"{_get_asst_name(player)}: {trouble}")
        if allow_browser_fallback:
            _say(
                player,
                f"Desktop app launch result: {failure_result}. "
                f"Tell the user in one short sentence in their own "
                f"language: {trouble}",
            )
        else:
            _say(
                player,
                f"Desktop app launch result: {failure_result}. "
                f"Do NOT search the web for this installed "
                f"desktop application. Tell the user in one short sentence in their "
                f"own language: {trouble}",
            )
    except Exception as exc:
        _LOG.warning(f"Launch verification failed ({type(exc).__name__})")
        _say(player, "Tell the user, in one short sentence in their own "
                     f"language: opening {spoken} failed.")


def _is_standalone_web_app_window(spoken: str, titles: list[str]) -> bool:
    """True when a browser process owns a window titled like a standalone web app.

    Signal: ordinary browser tabs include the browser product suffix in the
    window title (e.g. "YouTube - Google Chrome"); installed web-app (PWA)
    windows omit the browser suffix and show only the app/page title.
    """
    queries = appidentity.spelling_variants(spoken)
    if not queries:
        return False
    for title in titles:
        folded_title = appidentity.fold(title)
        if not any(q in folded_title for q in queries):
            continue
        lowered_title = title.casefold()
        if not any(lowered_title.endswith(suffix) for suffix in _BROWSER_TAB_SUFFIXES):
            return True
    return False


def _is_browser_tab_false_positive(spoken: str, match: appidentity.Match) -> bool:
    """True when a browser process matched only via a tab title for a non-browser app."""
    spoken_fold = appidentity.fold(spoken)
    if spoken_fold in _BROWSER_STEMS:
        return False
    proc_stem = appidentity.fold(os.path.splitext(match.name or "")[0])
    if proc_stem not in _BROWSER_STEMS or match.score >= 30:
        return False
    return not _is_standalone_web_app_window(spoken, match.titles)


# ─────────────────────────────────────────────────────────────────────────────
#  Entry point
# ─────────────────────────────────────────────────────────────────────────────
def open_app(parameters=None, response=None, player=None,
             session_memory=None) -> str:
    spoken = ((parameters or {}).get("app_name") or "").strip()
    if not spoken:
        return outcome.failed("open_app", "no application name was given")

    if _SYSTEM not in _LAUNCHERS:
        return outcome.failed(
            "open_app", f"this operating system ({_SYSTEM}) is not supported",
            app=spoken,
        )

    launcher_name = appidentity.launcher_name(spoken)
    launcher_stem = appidentity.fold(os.path.splitext(launcher_name)[0])
    spoken_stem = appidentity.fold(spoken)
    if (
        _SYSTEM == "Linux"
        and launcher_stem in _BROWSER_STEMS
        and spoken_stem not in _BROWSER_STEMS
    ):
        # Do not let a Linux browser-fallback alias (e.g. "firefox" for
        # "Instagram") mask a real running or installed desktop app.
        launcher_name = spoken

    # Already open? Then there is nothing to launch and nothing to wait for,
    # and saying so is more useful than a second copy. This is also the one
    # branch that can answer `done` immediately, because the evidence is
    # already in hand rather than somewhere in the next ten seconds.
    #
    # include_self, unlike the close path, and for the opposite reason. There
    # the assistant's own processes must never be a TARGET; here the question
    # is only "is this already running", and it is already running whether the
    # process belongs to us or not. Without this, asking to open the very
    # application the assistant lives inside reports `started` and goes off to
    # launch a second copy of it — seen exactly that way, against a packaged
    # build whose siblings the close guard had just learnt to protect.
    expected_exe = ""
    if _SYSTEM == "Windows":
        expected_exe = (
            _resolve_windows_installed_exe(launcher_name)
            or _resolve_windows_installed_exe(spoken)
            or ""
        )

    lookup_name = launcher_name if expected_exe else spoken
    existing = [
        m for m in appidentity.running(lookup_name, include_self=True)
        if not _is_browser_tab_false_positive(spoken, m)
        and _matches_expected_exe(m, expected_exe)
    ]
    if existing:
        best = existing[0]
        # ALREADY RUNNING IS NOT ALREADY DONE.
        #
        # This branch used to report "it was already open" and stop. That is
        # true and useless: an application running behind three other windows
        # is not on the user's screen, nothing changed when they asked, and
        # from where they are sitting the assistant did not open anything.
        # Reported as a bug in exactly those words — "it does not even open
        # applications" — with WhatsApp and Edge both running in the tray.
        #
        # Clicking a taskbar icon for a running app raises its window. So does
        # this. When there is no window to raise — a background service, or an
        # app that has gone to the tray — focus() says so and the launcher runs
        # below, which is what brings a tray app back.
        # Try every candidate, not just the best-scoring one.
        #
        # A modern application is many processes and only one of them owns the
        # window. Ranking puts the exact name match first, and on Windows that
        # is routinely a background service: measured here, `WhatsApp` and
        # `msedge` both scored 100 on processes with no window at all, so
        # focusing "the best match" focused nothing and the branch gave up.
        #
        # Store apps are the harder half of the same thing — their window
        # belongs to ApplicationFrameHost, not to the app's own process — which
        # is why failing all of these falls through to the launcher rather than
        # reporting failure. Typing the name into the Start Menu raises a
        # running Store app, and that is the path that ends up serving them.
        for candidate in existing[:8]:
            target = candidate
            if len(candidate.titles) > 1:
                queries = appidentity.spelling_variants(spoken)
                preferred = [
                    t
                    for t in candidate.titles
                    if any(q in appidentity.fold(t) for q in queries)
                    and not any(t.casefold().endswith(s) for s in _BROWSER_TAB_SUFFIXES)
                ]
                if preferred:
                    target = appidentity.Match(
                        pid=candidate.pid,
                        name=candidate.name,
                        score=candidate.score,
                        is_self=candidate.is_self,
                        titles=preferred,
                        prefer_titles=True,
                        exe=candidate.exe,
                    )
            is_browser = _is_browser_app(spoken, launcher_name)
            focused = (
                appidentity.focus(target, maximize=True)
                if is_browser
                else appidentity.focus(target)
            )
            if focused:
                _log(player, f"{_get_asst_name(player)}: {candidate.label} brought to the front.")
                return outcome.done(
                    "open_app", app=spoken, matched=candidate.label,
                    already_running=True, focused=True, verified=True,
                )
        print(f"[open_app] {best.label} is running but no window could be "
              f"raised — launching it instead, which is what brings back an "
              f"app that is only in the tray.")

    before = appidentity.snapshot()
    _log(player, f"{_get_asst_name(player)}: Opening {spoken}…")

    thread_args: tuple = (
        (player, spoken, launcher_name, before, expected_exe)
        if expected_exe
        else (player, spoken, launcher_name, before)
    )
    threading.Thread(
        target=_launch_and_verify,
        args=thread_args,
        daemon=True, name=f"open-app-{spoken[:20]}",
    ).start()

    # Facts, not a sentence. Handing the model a finished English sentence is
    # an invitation to repeat it verbatim — whatsapp_call.py has the receipt:
    # a request made in Turkish came back in English, padded with an offer
    # nobody had made. The model writes the sentence, in the user's language.
    return outcome.started("open_app", app=spoken)


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "open_app",
    "description": (
        "Opens an application on this computer. Use whenever the user asks to "
        "open, launch or start any app or program. Put the application's name "
        "in 'app_name' exactly as the user said it. "
        "This tool answers immediately and confirms the launch in the "
        "background: on status=started say only that it is opening, never that "
        "it is open. If it does not appear, you will be told separately with a "
        "desktop-launch failure result (desktop_app_found=false); relay the "
        "failure plainly rather than claiming success. Never say you opened "
        "something without calling this tool. "
        "On Windows, use the youtube_music tool (not open_app) to open "
        "or control YouTube Music so it stays in the standalone desktop app. "
        "For Antigravity ('open Antigravity', 'open Antigravity IDE') use "
        "open_app or the antigravity plugin. "
        "For other named apps or services ('open YouTube', 'open Spotify', "
        "'open Instagram'), call this tool FIRST to search for and open the "
        "installed desktop app in the foreground."
    ),
    "brief": (
        "Opens an installed desktop application in the foreground by name "
        "(e.g., YouTube, Spotify; on Windows use youtube_music for YouTube Music)."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "app_name": {
                "type": "STRING",
                "description": (
                    "The application's REAL name, not the user's shorthand. "
                    "Expand abbreviations and nicknames before passing them: "
                    "'wp' or 'whats' is 'WhatsApp', 'ig' is 'Instagram', 'vs "
                    "code' is 'Visual Studio Code'. A two-letter fragment "
                    "matches the wrong program - 'wp' finds WPS Office. Any "
                    "application on the machine works; there is no fixed list."
                ),
            }
        },
        "required": ["app_name"],
    },
    "handler": open_app,
}
