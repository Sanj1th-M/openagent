"""Hybrid Antigravity App (default) and Antigravity IDE (explicit) controller plugin.

Controls tasks inside Antigravity using:
1. Exact canonical executable resolution (never collides App vs IDE or hits PATH `.CMD`).
2. Bounded Windows UIA control invocation when exposed (opt-in
   `--force-renderer-accessibility` or Settings > Appearance > Screen reader mode).
3. Official verified Windows keyboard shortcuts from antigravity.google/docs/cheatsheet.md
   paired with clipboard-preserving paste and in-memory window-scoped vision verification.
4. Safe Git branch inspection/switching (`shell=False`, `--` separator, dirty check).
5. Unforgeable `core.confirm` HUD confirmation for submitting prompts, dirty or
   unverified Git branch switches, less-restricted/remote environments, conversation
   forks, terminal commands, and accessibility relaunches.

No private API calls, CSRF token scraping, or undocumented local port probing.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

from core import appidentity, confirm, outcome
from core.lazyimport import LazyModule, installed
from core.runtime_log import get_logger
from plugins import _antigravity_core as core
from plugins import _antigravity_git as ag_git
from plugins import _antigravity_prompt as ag_prompt
from plugins import _antigravity_vision as ag_vision
from plugins import _antigravity_voice as ag_voice

_LOG = get_logger("antigravity")
_PYAUTOGUI = installed("pyautogui")
pyautogui = LazyModule("pyautogui")

_VALID_ACTIONS = frozenset(
    {
        "open",
        "status",
        "new_conversation",
        "go_back",
        "go_forward",
        "switch_conversation",
        "switch_project",
        "create_project",
        "switch_git_branch",
        "fork_conversation",
        "switch_environment",
        "start_voice_prompt",
        "finish_voice_prompt",
        "cancel_voice_prompt",
        "draft_prompt",
        "submit_prompt",
        "set_model",
        "set_thinking_effort",
        "open_terminal",
        "verify_project_path",
        "run_terminal_command",
        "launch_with_accessibility",
    }
)

_SAFE_ENVIRONMENTS = frozenset({"local", "worktree", "new worktree", "sandbox"})
_EFFORT_ALIASES: dict[str, str] = {
    "none": "none",
    "low": "low",
    "med": "medium",
    "medium": "medium",
    "high": "high",
    "extra": "xhigh",
    "extra high": "xhigh",
    "xhigh": "xhigh",
    "max": "max",
}

_EFFORT_UI_LABELS: dict[str, tuple[str, ...]] = {
    "none": ("none",),
    "low": ("low",),
    "medium": ("medium",),
    "high": ("high",),
    "xhigh": ("extra high", "xhigh", "extra"),
    "max": ("max",),
}


def _effort_matches_label(effort: str, folded_label: str) -> bool:
    candidates = _EFFORT_UI_LABELS.get(effort, (effort,))
    return any(appidentity.fold(c) in folded_label for c in candidates)


def _effort_search_names(effort: str) -> tuple[str, ...]:
    return _EFFORT_UI_LABELS.get(effort, (effort,))


_MAX_LABEL_LEN = 200
_MAX_CMD_LEN = 1000
_MAX_GOAL_LEN = 4000
_UI_WAIT_S = 0.35
_VOICE_SETTLE_S = 0.9
_VOICE_POLL_INTERVAL_S = 0.5
_VOICE_POLL_MAX_EXTRA_S = 2.5
_VOICE_CLIPBOARD_RETRY_S = 1.2

PLUGIN = {
    "name": "antigravity",
    "tier": "core",
    "brief": (
        "Opens and controls Antigravity App (default) or Antigravity IDE (explicit): "
        "new/previous/switch conversation, go back/forward, project/folder picker & new project "
        "(asks before creating, never Desktop), git branch/environment switching, detailed prompt "
        "drafting (never auto-sends), model/thinking effort, and terminal."
    ),
    "description": (
        "Opens and controls tasks inside the Google Antigravity desktop app "
        "(target='app', default) or Antigravity IDE (target='ide' when the user "
        "explicitly says 'Antigravity IDE'). NEVER use browser_control for Antigravity, "
        "NEVER use computer_control/screen_process to guess clicks inside Antigravity, "
        "and NEVER use file_controller for Antigravity project/folder selection or creation. "
        "Actions: open, status (INSTANT — use for 'what is the current project?', 'which "
        "project/model is open?', NEVER opens the terminal!), new_conversation, go_back (return to previous/running "
        "session), go_forward, switch_conversation (open Search Conversations / jump to "
        "a conversation by name), switch_project (use for 'change/switch/open/show project "
        "or folder in Antigravity': clicks the current folder name pill above the message box "
        "and KEEPS the 'Search Projects' menu OPEN so the user can see all folders! Omit "
        "'project' when the user didn't name one so Jarvis opens the menu and lists the "
        "available folders; exact match selects it; ambiguous matches keep menu open and ask; "
        "missing project keeps menu open and asks 'can I create a new one for you?' inside "
        "PROJECT without touching Desktop), create_project (asks voice permission before opening "
        "Antigravity's 'Create Project' modal on 'This Computer' and clicking '+ Add Folder'; "
        "asks for project name if not given; never creates folders on Desktop), switch_git_branch "
        "(default for 'change branch'; pass repo_path when known), fork_conversation "
        "(conversation /fork, confirmation-gated), switch_environment (Antigravity "
        "execution environment like local/worktree/sandbox/devcontainer/ssh), "
        "start_voice_prompt (RECOMMENDED when the user says 'enter a prompt' or wants "
        "to speak a prompt: focuses Antigravity's composer and clicks its native "
        "'Record voice memo' / 'Record Audio' button [Ctrl+M]; Jarvis then stays "
        "completely silent while Antigravity transcribes directly; Python detects "
        "'that's all <assistant>' automatically — do NOT call finish_voice_prompt "
        "yourself while recording is active), "
        "finish_voice_prompt (manual fallback only; stops Antigravity's mic, strips "
        "the stop phrase if present, and keeps the user's spoken prompt as-is "
        "WITHOUT rewriting it or sending), "
        "cancel_voice_prompt (stops Antigravity's mic without modifying the composer), "
        "draft_prompt (only when the user already gave the complete prompt text in the "
        "same utterance; pastes as a DRAFT without sending), "
        "submit_prompt (asks the user out loud by voice — never presses Enter until "
        "the user verbally confirms 'yes' / 'send it'!), set_model, set_thinking_effort, "
        "open_terminal, verify_project_path (use when the user asks for the full filesystem "
        "PATH of the current project OR ANY named project in Antigravity, e.g. 'what is the "
        "path of openagent?' or 'where is project_jarvis?': resolves instantly via safe local "
        "lookup inside ~/PROJECT, configured search_roots, and ~/ without opening the terminal; "
        "pass verify_in_terminal=true ONLY when the user explicitly asks to confirm/check the "
        "active project's path in Antigravity's terminal; NEVER guess paths with code_helper "
        "or file_controller), "
        "run_terminal_command (always HUD-confirmed), "
        "launch_with_accessibility (opt-in HUD-confirmed relaunch for UIA controls). "
        "Prompt drafting never sends Enter; risky actions require HUD confirmation."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "One of: open, status, new_conversation, go_back, go_forward, "
                    "switch_conversation, switch_project, create_project, "
                    "switch_git_branch, fork_conversation, switch_environment, "
                    "start_voice_prompt, finish_voice_prompt, cancel_voice_prompt, "
                    "draft_prompt, submit_prompt, set_model, set_thinking_effort, "
                    "open_terminal, verify_project_path, run_terminal_command, launch_with_accessibility."
                ),
            },
            "conversation": {
                "type": "STRING",
                "description": "Conversation title or search query for switch_conversation (optional).",
            },
            "target": {
                "type": "STRING",
                "description": "'app' for Antigravity App (default) or 'ide' for Antigravity IDE.",
            },
            "project": {
                "type": "STRING",
                "description": (
                    "Project/folder name for switch_project or create_project. Omit to list "
                    "Antigravity's live projects and ask the user."
                ),
            },
            "parent_dir": {
                "type": "STRING",
                "description": (
                    "Parent directory for create_project (optional; defaults to the user's "
                    "PROJECT folder such as C:\\Users\\Sanjith\\PROJECT — NEVER Desktop)."
                ),
            },
            "verify_in_terminal": {
                "type": "BOOLEAN",
                "description": (
                    "For verify_project_path: false (default) uses instant local lookup; set true "
                    "only when the user explicitly asks to confirm the active project inside Antigravity's terminal."
                ),
            },
            "repo_path": {
                "type": "STRING",
                "description": "Local Git repository folder path for switch_git_branch (optional).",
            },
            "branch": {"type": "STRING", "description": "Target Git branch name."},
            "environment": {
                "type": "STRING",
                "description": "Antigravity execution environment (e.g. local, worktree, sandbox, ssh).",
            },
            "model": {
                "type": "STRING",
                "description": (
                    "Model name for set_model. Omit when the user just says 'change the model' "
                    "without naming one so Antigravity can list the currently available models and ask."
                ),
            },
            "thinking_effort": {
                "type": "STRING",
                "description": "Thinking effort level: none, low, medium, high, xhigh, or max.",
            },
            "prompt_goal": {
                "type": "STRING",
                "description": "User's spoken goal to structure and draft into Antigravity's message box.",
            },
            "prompt_mode": {
                "type": "STRING",
                "description": (
                    "'detailed' (default, 10-year senior prompt/software engineer "
                    "structure without inventing details) or 'verbatim' (exact text)."
                ),
            },
            "command": {
                "type": "STRING",
                "description": "Terminal command for run_terminal_command (always HUD-confirmed).",
            },
        },
        "required": ["action"],
    },
}


def _log_ui(player: Any, message: str) -> None:
    if player is None:
        return
    try:
        player.write_log(message)
    except Exception:
        pass


def _say(player: Any, instruction: str) -> None:
    if player is None or not hasattr(player, "request_say"):
        return
    try:
        player.request_say(instruction)
    except Exception:
        pass


def _show_content(player: Any, title: str, text: str) -> None:
    if player is None or not hasattr(player, "show_content"):
        return
    try:
        player.show_content(title, text)
    except Exception:
        pass


def _finish_async(player: Any, result: str, user_note: str) -> None:
    _log_ui(player, f"Antigravity: {user_note}")
    _say(player, f"Antigravity task result: {result}")


def _spawn_worker(player: Any, name: str, fn) -> str:
    def _runner() -> None:
        try:
            result, note = fn()
            _finish_async(player, result, note)
        except Exception as exc:
            _LOG.warning(f"Async action failed (action={name}, err={type(exc).__name__})")
            res = outcome.failed("antigravity", "an unexpected error occurred", op=name)
            _finish_async(player, res, f"{name} failed.")

    threading.Thread(target=_runner, daemon=True, name=f"antigravity-{name}").start()
    return outcome.started("antigravity", op=name)


def _normalize_effort(raw: Any) -> str | None:
    key = " ".join(str(raw or "").strip().lower().split())
    return _EFFORT_ALIASES.get(key)


def _clean_short(raw: Any, max_len: int = _MAX_LABEL_LEN) -> str:
    return core.sanitize_text_input(str(raw or ""), single_line=True, max_len=max_len)


def _vision_click_in_window(
    win: core.AntigravityWindow,
    target_desc: str,
    *,
    allow_owned_popup: bool = False,
    must_contain: str = "",
    forbidden_labels: tuple[str, ...] = (),
) -> tuple[bool, str]:
    if not ag_vision.available() or not _PYAUTOGUI:
        return (False, "vision_unavailable")
    if not core.verify_foreground_target(win.hwnd, win.exe, allow_owned_popup=allow_owned_popup):
        return (False, "focus_lost")
    cap = ag_vision.capture_window_png(
        win.rect,
        hwnd=win.hwnd,
        exe=win.exe,
        allow_owned_popup=allow_owned_popup,
    )
    if cap is None:
        return (False, "capture_failed")
    png, scale = cap
    live_rect = core._window_rect(win.hwnd)
    target_rect = live_rect if live_rect[2] >= 80 and live_rect[3] >= 80 else win.rect
    hit = ag_vision.locate_control(
        target_rect,
        png,
        scale,
        target_desc,
        must_contain=must_contain,
        forbidden_labels=forbidden_labels,
    )
    if not hit.found:
        return (False, hit.reason or "not_found")
    if not core.verify_foreground_target(win.hwnd, win.exe, allow_owned_popup=allow_owned_popup):
        return (False, "focus_lost")
    try:
        pyautogui.click(hit.x, hit.y)
        time.sleep(_UI_WAIT_S)
        return (True, "vision_clicked")
    except Exception as exc:
        return (False, type(exc).__name__)


def _vision_verify_condition(
    win: core.AntigravityWindow,
    condition: str,
) -> tuple[bool, str]:
    if not ag_vision.available():
        return (False, "")
    cap = ag_vision.capture_window_png(win.rect, hwnd=win.hwnd, exe=win.exe)
    if cap is None:
        return (False, "")
    res = ag_vision.verify_state(cap[0], condition)
    return (res.verified, res.observed)


def _gate_with_confirm(
    key: str,
    title: str,
    detail: str,
    callback,
    player: Any,
) -> str:
    if confirm.pending_title():
        return outcome.ask(
            "antigravity",
            "Another confirmation is already waiting on the HUD. Resolve it first.",
            op=key,
        )

    def _wrapped() -> str:
        try:
            res, note = callback()
            _log_ui(player, f"Antigravity: {note}")
            return note if res.startswith("status=done") else res
        except Exception as exc:
            _LOG.warning(f"Confirmed action failed (op={key}, err={type(exc).__name__})")
            return f"Failed ({type(exc).__name__})."

    return confirm.request(key, title, detail, _wrapped)


def _run_open(target: core.TargetApp) -> tuple[str, str]:
    win, launched_new = core.ensure_window(target)
    if win is None:
        label = "Antigravity App" if target == "app" else "Antigravity IDE"
        return (
            outcome.failed(
                "antigravity",
                f"{label} could not be launched or verified on screen",
                op="open",
                target=target,
                browser_fallback=False,
            ),
            f"{label} could not be opened.",
        )
    focused = core.focus_and_verify(win)
    label = "Antigravity App" if target == "app" else "Antigravity IDE"
    if not focused:
        return (
            outcome.unverified(
                "antigravity",
                f"{label} is running, but foreground focus could not be confirmed",
                op="open",
                target=target,
                launched_new=launched_new,
            ),
            f"{label} is running, focus unconfirmed.",
        )
    snap = core.probe_uia_mode(win.hwnd, wake=True)
    return (
        outcome.done(
            "antigravity",
            op="open",
            target=target,
            launched_new=launched_new,
            driver_mode=snap.mode,
            ancestor=win.is_ancestor,
            verified=True,
        ),
        f"{label} is open ({snap.mode}).",
    )


def _run_new_conversation(target: core.TargetApp) -> tuple[str, str]:
    with core.action_lock() as locked:
        if not locked:
            return (
                outcome.failed("antigravity", "another Antigravity action is running", op="new_conversation"),
                "Busy with another Antigravity action.",
            )
        win, _ = core.ensure_window(target)
        if win is None or not core.focus_and_verify(win):
            return (
                outcome.failed("antigravity", "Antigravity window could not be focused", op="new_conversation"),
                "Could not focus Antigravity.",
            )
        snap = core.probe_uia_mode(win.hwnd, wake=True)
        before_digest = ""
        if ag_vision.available():
            before_cap = ag_vision.capture_window_png(win.rect, hwnd=win.hwnd, exe=win.exe)
            before_digest = ag_vision.image_digest(before_cap[0]) if before_cap else ""

        triggered = False
        mode_used = snap.mode
        if snap.mode == "uia":
            triggered = core.invoke_uia_control(
                win.hwnd,
                win.exe,
                names=("new conversation", "new chat"),
                roles=("Hyperlink", "Button", "MenuItem"),
                exact=True,
                exclude_substrings=("in project",),
            )
        if not triggered:
            chord = core.get_shortcut("new_conversation", target)
            if chord:
                triggered = core.send_chord(win.hwnd, win.exe, chord)
                mode_used = "shortcut"
        _LOG.info(f"new_conversation triggered={triggered} mode={mode_used}")
        if not triggered:
            return (
                outcome.failed("antigravity", "new conversation shortcut could not be sent", op="new_conversation"),
                "Could not trigger new conversation.",
            )

        time.sleep(_UI_WAIT_S)
        after_digest = ""
        if ag_vision.available():
            after_cap = ag_vision.capture_window_png(win.rect, hwnd=win.hwnd, exe=win.exe)
            after_digest = ag_vision.image_digest(after_cap[0]) if after_cap else ""

        if before_digest and after_digest and before_digest != after_digest:
            return (
                outcome.done("antigravity", op="new_conversation", target=target, mode=mode_used, verified=True),
                "Started a new conversation.",
            )
        return (
            outcome.unverified(
                "antigravity",
                "sent new conversation command, but could not visually confirm the reset",
                op="new_conversation",
                target=target,
                mode=mode_used,
            ),
            "New conversation requested (unverified).",
        )


def _run_history_nav(target: core.TargetApp, *, direction: str) -> tuple[str, str]:
    op = "go_back" if direction == "back" else "go_forward"
    button_name = "Go Back" if direction == "back" else "Go Forward"
    shortcut_key = "go_back" if direction == "back" else "go_forward"
    with core.action_lock() as locked:
        if not locked:
            return (
                outcome.failed("antigravity", "another Antigravity action is running", op=op),
                f"Busy; could not run {op}.",
            )
        win, _ = core.ensure_window(target)
        if win is None or not core.focus_and_verify(win):
            return (
                outcome.failed("antigravity", "Antigravity window could not be focused", op=op),
                "Could not focus Antigravity.",
            )
        snap = core.probe_uia_mode(win.hwnd, wake=True)
        before_conv = (
            core.read_active_conversation_label(win.hwnd, win.exe) if snap.mode == "uia" else ""
        )
        triggered = False
        mode_used = snap.mode
        if snap.mode == "uia":
            triggered = core.invoke_uia_control(
                win.hwnd,
                win.exe,
                names=(button_name,),
                roles=("Button",),
                exact=True,
            )
        if not triggered:
            chord = core.get_shortcut(shortcut_key, target)
            if chord:
                triggered = core.send_chord(win.hwnd, win.exe, chord)
                mode_used = "shortcut"
        if not triggered:
            return (
                outcome.failed("antigravity", f"{op} could not be triggered", op=op),
                f"Could not trigger {op}.",
            )
        time.sleep(_UI_WAIT_S)
        after_conv = (
            core.read_active_conversation_label(win.hwnd, win.exe) if snap.mode == "uia" else ""
        )
        if after_conv and after_conv != before_conv:
            return (
                outcome.done(
                    "antigravity",
                    op=op,
                    target=target,
                    mode=mode_used,
                    conversation=outcome.untrusted("antigravity_conversation", after_conv),
                    verified=True,
                ),
                f"Navigated {direction} to {after_conv}.",
            )
        return (
            outcome.unverified(
                "antigravity",
                f"pressed {button_name}, but the active conversation title did not change",
                op=op,
                target=target,
                mode=mode_used,
                conversation=(
                    outcome.untrusted("antigravity_conversation", after_conv)
                    if after_conv
                    else None
                ),
            ),
            f"Pressed {button_name} (active conversation unchanged or unverified).",
        )


def _run_switch_conversation(target: core.TargetApp, query: str) -> tuple[str, str]:
    with core.action_lock() as locked:
        if not locked:
            return (
                outcome.failed(
                    "antigravity",
                    "another Antigravity action is running",
                    op="switch_conversation",
                ),
                "Busy with another Antigravity action.",
            )
        win, _ = core.ensure_window(target)
        if win is None or not core.focus_and_verify(win):
            return (
                outcome.failed(
                    "antigravity", "Antigravity window could not be focused", op="switch_conversation"
                ),
                "Could not focus Antigravity.",
            )
        snap = core.probe_uia_mode(win.hwnd, wake=True)
        before_conv = (
            core.read_active_conversation_label(win.hwnd, win.exe) if snap.mode == "uia" else ""
        )
        opened = False
        if snap.mode == "uia":
            opened = core.invoke_uia_control(
                win.hwnd,
                win.exe,
                names=("search conversations",),
                roles=("Button",),
                exact=True,
            )
        if not opened:
            chord = core.get_shortcut("search_conversations", target)
            if chord:
                opened = core.send_chord(win.hwnd, win.exe, chord)
        if not opened:
            return (
                outcome.failed(
                    "antigravity",
                    "could not open Search Conversations",
                    op="switch_conversation",
                ),
                "Could not open conversation switcher.",
            )
        time.sleep(_UI_WAIT_S)
        if not query:
            return (
                outcome.done(
                    "antigravity",
                    op="switch_conversation",
                    target=target,
                    opened=True,
                    verified=True,
                ),
                "Opened Search Conversations.",
            )

        pasted, method = core.paste_text_safely(
            win.hwnd, win.exe, query, single_line=True, allow_owned_popup=True
        )
        if not pasted:
            return (
                outcome.failed(
                    "antigravity",
                    f"could not filter conversations ({method})",
                    op="switch_conversation",
                ),
                "Could not type conversation search.",
            )
        time.sleep(_UI_WAIT_S)
        if snap.mode == "uia" and core.invoke_uia_control(
            win.hwnd,
            win.exe,
            names=(query,),
            roles=("MenuItem", "ListItem", "Button"),
            menu_only=True,
            prefer_menu=True,
        ):
            time.sleep(_UI_WAIT_S)
            after_conv = core.read_active_conversation_label(win.hwnd, win.exe)
            if after_conv and after_conv != before_conv:
                return (
                    outcome.done(
                        "antigravity",
                        op="switch_conversation",
                        target=target,
                        mode="uia",
                        conversation=outcome.untrusted("antigravity_conversation", after_conv),
                        verified=True,
                    ),
                    f"Switched conversation to {after_conv}.",
                )
        return (
            outcome.unverified(
                "antigravity",
                f"opened Search Conversations and filtered by '{query}', but stopped before "
                "pressing Enter because the target row could not be verified",
                op="switch_conversation",
                target=target,
            ),
            f"Filtered conversations for '{query}'; select the session to switch.",
        )


def _run_open_terminal(target: core.TargetApp) -> tuple[str, str]:
    with core.action_lock() as locked:
        if not locked:
            return (
                outcome.failed("antigravity", "another Antigravity action is running", op="open_terminal"),
                "Busy with another Antigravity action.",
            )
        win, _ = core.ensure_window(target)
        if win is None or not core.focus_and_verify(win):
            return (
                outcome.failed("antigravity", "Antigravity window could not be focused", op="open_terminal"),
                "Could not focus Antigravity.",
            )
        snap = core.probe_uia_mode(win.hwnd, wake=True)
        triggered = False
        mode_used = snap.mode
        if snap.mode == "uia":
            triggered = core.invoke_uia_control(
                win.hwnd,
                win.exe,
                names=("terminal", "toggle terminal", "show terminal"),
                roles=("Button", "TabItem", "MenuItem"),
            )
        if not triggered:
            chord = core.get_shortcut("toggle_terminal", target)
            if chord:
                triggered = core.send_chord(win.hwnd, win.exe, chord)
                mode_used = "shortcut"
        if not triggered:
            return (
                outcome.failed("antigravity", "terminal toggle shortcut could not be sent", op="open_terminal"),
                "Could not toggle terminal.",
            )
        time.sleep(_UI_WAIT_S)
        verified, observed = _vision_verify_condition(
            win, "An integrated terminal pane or shell prompt is visibly open inside the window."
        )
        if verified:
            return (
                outcome.done(
                    "antigravity",
                    op="open_terminal",
                    target=target,
                    mode=mode_used,
                    observed=observed,
                    verified=True,
                ),
                "Integrated terminal is open.",
            )
        return (
            outcome.unverified(
                "antigravity",
                "toggled terminal shortcut (check Software Engineering layout if hidden)",
                op="open_terminal",
                target=target,
                mode=mode_used,
            ),
            "Terminal toggled (unverified).",
        )


def _project_name_matches(observed_name: str, expected_name: str, window_title: str) -> tuple[bool | None, str]:
    """Check whether the terminal's leaf project name matches ``expected_name`` or window title."""
    obs_fold = appidentity.fold(observed_name)
    if not obs_fold:
        return (None, "")
    if expected_name:
        exp_fold = appidentity.fold(expected_name)
        return (obs_fold == exp_fold, expected_name)
    title_fold = appidentity.fold(window_title)
    if title_fold and obs_fold in title_fold:
        return (True, observed_name)
    return (None, "")


def _fast_resolve_project_path_outcome(
    target: core.TargetApp,
    project_name: str,
    *,
    is_explicit_query: bool,
) -> tuple[str, str] | None:
    """Tier 1 instant local filesystem resolution (zero terminal, zero vision).

    Returns ``(outcome_str, note)`` when answered definitively or ambiguously
    for a named project; returns ``None`` when Tier 2 (terminal) should run.
    """
    if not project_name:
        return None
    matches = core.resolve_project_paths_locally(project_name)
    _LOG.info(
        f"verify_project_path local_lookup has_name=True match_count={len(matches)} "
        f"explicit={is_explicit_query}"
    )
    if len(matches) == 1:
        resolved = matches[0]
        hint = (
            " (resolved locally; not confirmed inside Antigravity — say 'verify in terminal' to confirm)."
            if not is_explicit_query
            else " (resolved locally from folder name)."
        )
        return (
            outcome.done(
                "antigravity",
                op="verify_project_path",
                target=target,
                source="local_fs",
                confirmed_in_antigravity=False,
                project=outcome.untrusted("antigravity_project", project_name),
                project_path=resolved,
                terminal_path=resolved,
                verified=True,
            ),
            f"Project '{project_name}' is at '{resolved}'{hint}",
        )
    if len(matches) > 1 and is_explicit_query:
        listing = "; ".join(matches[:6])
        return (
            outcome.ask(
                "antigravity",
                f"Found {len(matches)} folders matching '{project_name}': {listing}. "
                "Ask the user which one they mean.",
                op="verify_project_path",
                target=target,
                source="local_fs",
                project=outcome.untrusted("antigravity_project", project_name),
                matching_paths=outcome.untrusted("antigravity_paths", listing),
            ),
            f"Multiple folders match '{project_name}'; asking which one.",
        )
    if not matches and is_explicit_query:
        return (
            outcome.unverified(
                "antigravity",
                f"could not find a folder named '{project_name}' inside your home/PROJECT directories",
                op="verify_project_path",
                target=target,
                source="local_fs",
                project=outcome.untrusted("antigravity_project", project_name),
            ),
            f"Could not find '{project_name}' inside your home or PROJECT folder.",
        )
    return None


def _run_verify_project_path(
    target: core.TargetApp,
    expected_project: str = "",
    *,
    verify_in_terminal: bool = False,
) -> tuple[str, str]:
    """2-tier project path resolver:
    1. Instant local safe lookup (~/PROJECT + search_roots + bounded ~/ BFS) —
       zero terminal, zero vision (skipped when ``verify_in_terminal=True``).
    2. Terminal + FAST_REST vision fallback when ``verify_in_terminal=True`` or
       when checking the active project and Tier 1 cannot uniquely resolve it.
    """
    if expected_project and not verify_in_terminal:
        wins = core.find_windows(target)
        active_name = core.read_current_project_label(wins[0].hwnd, wins[0].exe) if wins else ""
        is_active = bool(
            active_name and appidentity.fold(active_name) == appidentity.fold(expected_project)
        )
        fast = _fast_resolve_project_path_outcome(
            target, expected_project, is_explicit_query=not is_active
        )
        if fast is not None:
            return fast

    with core.action_lock() as locked:
        if not locked:
            return (
                outcome.failed(
                    "antigravity",
                    "another Antigravity action is running",
                    op="verify_project_path",
                ),
                "Busy with another Antigravity action.",
            )
        win, _ = core.ensure_window(target)
        if win is None or not core.focus_and_verify(win):
            return (
                outcome.failed(
                    "antigravity",
                    "Antigravity window could not be focused",
                    op="verify_project_path",
                ),
                "Could not focus Antigravity.",
            )

        # 1) Fast local UIA read for project name + instant Tier 1 lookup (zero terminal!).
        snap = core.probe_uia_mode(win.hwnd, wake=True)
        local_project = expected_project or (
            core.read_current_project_label(win.hwnd, win.exe) if snap.mode == "uia" else ""
        )
        if local_project and not expected_project and not verify_in_terminal:
            fast_active = _fast_resolve_project_path_outcome(
                target, local_project, is_explicit_query=False
            )
            if fast_active is not None:
                return fast_active

        already_open = snap.mode == "uia" and core.has_open_terminal_uia(win.hwnd, win.exe)
        toggled = False
        toggle_method = "already_open" if already_open else "none"

        if not already_open:
            if snap.mode == "uia":
                toggled = core.invoke_uia_control(
                    win.hwnd,
                    win.exe,
                    names=("terminal", "toggle terminal", "show terminal"),
                    roles=("Button", "TabItem", "MenuItem"),
                    exact=True,
                )
                if toggled:
                    toggle_method = "uia"
            if not toggled:
                chord = core.get_shortcut("toggle_terminal", target)
                if chord:
                    if not core.verify_foreground_target(win.hwnd, win.exe):
                        core.focus_and_verify(win)
                    toggled = core.send_chord(win.hwnd, win.exe, chord)
                    if toggled:
                        toggle_method = f"shortcut:{chord}"

        if not ag_vision.available():
            _LOG.warning(f"verify_project_path vision unavailable (method={toggle_method})")
            return (
                outcome.failed(
                    "antigravity",
                    "terminal opened, but screen vision is unavailable to read the path",
                    op="verify_project_path",
                    target=target,
                ),
                "Screen vision is unavailable to read the terminal path.",
            )

        # 2) Look at the terminal screenshot with FAST_REST vision (low latency).
        term_res = ag_vision.TerminalPathResult(False)
        waits = (0.05,) if already_open else (0.65, 0.85)
        for wait_s in waits:
            if wait_s > 0:
                time.sleep(wait_s)
            cap = ag_vision.capture_window_png(win.rect, hwnd=win.hwnd, exe=win.exe)
            if cap is None:
                continue
            term_res = ag_vision.read_terminal_path(cap[0])
            if term_res.path:
                break

        _LOG.info(
            f"verify_project_path method={toggle_method} already_open={already_open} "
            f"toggled={toggled} term_open={term_res.terminal_open} has_path={bool(term_res.path)}"
        )

        # 3) Verify leaf project name against visible project name and report exact path.
        if term_res.path:
            leaf = term_res.project_name or Path(term_res.path).name
            matched, ref_name = _project_name_matches(leaf, local_project, win.title)
            fenced_path = outcome.untrusted("antigravity_terminal", term_res.path)
            fenced_name = outcome.untrusted("antigravity_project", leaf)
            if matched is False:
                return (
                    outcome.unverified(
                        "antigravity",
                        f"terminal shows project '{leaf}' at '{term_res.path}', which does NOT match '{ref_name}'",
                        op="verify_project_path",
                        target=target,
                        terminal_path=fenced_path,
                        project=fenced_name,
                        project_match=False,
                    ),
                    f"Terminal shows '{leaf}' at '{term_res.path}', which does not match '{ref_name}'.",
                )
            return (
                outcome.done(
                    "antigravity",
                    op="verify_project_path",
                    target=target,
                    terminal_path=fenced_path,
                    project=fenced_name,
                    project_match=matched if matched is not None else True,
                    verified=True,
                ),
                f"Current project '{leaf}' is at '{term_res.path}'.",
            )

        return (
            outcome.unverified(
                "antigravity",
                "opened Antigravity's terminal, but could not read a visible working directory path",
                op="verify_project_path",
                target=target,
                terminal_open=term_res.terminal_open,
            ),
            "Opened terminal, but could not read the current project path.",
        )


def _get_assistant_name() -> str:
    try:
        from memory.config_manager import load_api_keys

        name = str(load_api_keys().get("assistant_name") or "Jarvis").strip()
        return name or "Jarvis"
    except Exception:
        return "Jarvis"


def _run_start_voice_prompt(
    target: core.TargetApp,
    prompt_mode: str,
    player: Any,
) -> tuple[str, str]:
    with core.action_lock() as locked:
        if not locked:
            return (
                outcome.failed(
                    "antigravity",
                    "another Antigravity action is running",
                    op="start_voice_prompt",
                ),
                "Busy with another Antigravity action.",
            )
        win, _ = core.ensure_window(target)
        if win is None or not core.focus_and_verify(win):
            return (
                outcome.failed(
                    "antigravity",
                    "Antigravity window could not be focused",
                    op="start_voice_prompt",
                ),
                "Could not focus Antigravity.",
            )

        snap = core.probe_uia_mode(win.hwnd, wake=True)
        focused_box = False
        if snap.mode == "uia":
            focused_box = core.invoke_uia_control(
                win.hwnd,
                win.exe,
                names=("message input", "message", "ask anything", "prompt", "composer"),
                roles=("ComboBox", "Edit"),
                prefer_focus=True,
            )
        if not focused_box:
            chord = core.get_shortcut("focus_composer", target)
            if chord:
                core.send_chord(win.hwnd, win.exe, chord)

        asst_name = _get_assistant_name()
        mode: ag_prompt.PromptMode = "verbatim"
        toggled, method = core.toggle_record_audio(
            win.hwnd, win.exe, target, expect_recording=False
        )
        if not toggled:
            return (
                outcome.failed(
                    "antigravity",
                    f"could not start Antigravity Record voice memo ({method})",
                    op="start_voice_prompt",
                    target=target,
                ),
                f"Could not start Antigravity mic ({method}).",
            )

        sess = ag_voice.begin(target, win.hwnd, win.exe, mode=mode, assistant_name=asst_name)
        if sess is None:
            return (
                outcome.ask(
                    "antigravity",
                    f"Antigravity voice recording is already active. Say \"that's all {asst_name}\" when finished.",
                    op="start_voice_prompt",
                    target=target,
                ),
                "Antigravity mic is already active.",
            )

        note = (
            f"Record voice memo ON ({method}) — speak freely, "
            f"then say \"that's all {asst_name}\"."
        )
        _log_ui(player, f"Antigravity: {note}")
        return (
            outcome.done(
                "antigravity",
                op="start_voice_prompt",
                target=target,
                mode=mode,
                toggle_method=method,
                voice_gen=sess.generation,
                silent=True,
                verified=True,
            ),
            note,
        )


def _run_finish_voice_prompt(
    player: Any,
    *,
    expected_gen: int | None = None,
    offer_submit: bool = False,
) -> tuple[str, str]:
    sess = ag_voice.claim_finish(expected_gen=expected_gen)
    if sess is None:
        return (
            outcome.done(
                "antigravity",
                op="finish_voice_prompt",
                already_finished=True,
                verified=True,
            ),
            "Voice recording was already stopped.",
        )

    cancelled_result = (
        outcome.done("antigravity", op="finish_voice_prompt", already_finished=True),
        "Antigravity voice prompt finish was cancelled.",
    )

    # Keep standby active until the original native microphone is confirmed stopped.
    mic_stopped = False
    try:
        with core.action_lock() as locked:
            if not locked:
                return (
                    outcome.failed(
                        "antigravity",
                        "another Antigravity action is running",
                        op="finish_voice_prompt",
                    ),
                    "Busy with another Antigravity action.",
                )
            wins = core.find_windows(sess.target)
            # Recording ownership is bound to the window that started it. Never
            # redirect a stop/read/paste operation to another Antigravity window.
            win = next(
                (
                    candidate
                    for candidate in wins
                    if candidate.hwnd == sess.hwnd
                    and core.norm_exe(candidate.exe) == core.norm_exe(sess.exe)
                ),
                None,
            )
            if win is None or not core.focus_and_verify(win):
                return (
                    outcome.failed(
                        "antigravity",
                        "Original Antigravity recording window is no longer available or could not be focused",
                        op="finish_voice_prompt",
                        target=sess.target,
                    ),
                    "Could not safely focus the original Antigravity recording window.",
                )
            toggled, toggle_method = core.toggle_record_audio(
                win.hwnd, win.exe, sess.target, expect_recording=True
            )
            _LOG.info(
                f"Antigravity Record voice memo stop attempt "
                f"(ok={toggled}, method={toggle_method})"
            )
            if not toggled:
                _LOG.warning(f"Antigravity Record voice memo stop failed ({toggle_method})")
                return (
                    outcome.failed(
                        "antigravity",
                        f"could not stop Antigravity Record voice memo ({toggle_method})",
                        op="finish_voice_prompt",
                        target=sess.target,
                    ),
                    f"Could not stop Antigravity recording ({toggle_method}); standby remains active.",
                )
            mic_stopped = True
            if not ag_voice.mark_mic_stopped(sess.generation):
                return cancelled_result

            if _VOICE_SETTLE_S > 0:
                time.sleep(_VOICE_SETTLE_S)

            ok_read, raw_text, read_method = core.read_composer_text_safely(
                win.hwnd, win.exe, sess.target
            )
            cleaned_raw = (
                ag_voice.strip_trailing_stop_phrase(raw_text, sess.assistant_name)
                if ok_read
                else ""
            )
            needs_replace = bool(ok_read and cleaned_raw and cleaned_raw != raw_text.strip())
            attempts = 1

            # Antigravity may finish transcribing the trailing "that's all <assistant>"
            # phrase slightly after Stop is clicked. Poll briefly while waiting for it
            # to appear (non-destructive UIA polls every 0.5s; at most one extra retry
            # when falling back to clipboard copy).
            def _still_owns_finish() -> bool:
                cur = ag_voice.active_session()
                return (
                    cur is not None
                    and cur.generation == sess.generation
                    and not cur.finish_cancelled
                )

            if _VOICE_SETTLE_S > 0 and not needs_replace:
                if read_method == "uia_value":
                    poll_deadline = time.monotonic() + _VOICE_POLL_MAX_EXTRA_S
                    while not needs_replace and time.monotonic() < poll_deadline:
                        if not _still_owns_finish():
                            return cancelled_result
                        time.sleep(_VOICE_POLL_INTERVAL_S)
                        attempts += 1
                        r_ok, r_text, r_method = core.read_composer_text_safely(
                            win.hwnd, win.exe, sess.target
                        )
                        if not r_ok:
                            break
                        ok_read, raw_text, read_method = r_ok, r_text, r_method
                        cleaned_raw = ag_voice.strip_trailing_stop_phrase(
                            raw_text, sess.assistant_name
                        )
                        needs_replace = bool(cleaned_raw and cleaned_raw != raw_text.strip())
                        if read_method != "uia_value":
                            break
                elif (
                    ok_read
                    and read_method in ("clipboard", "clipboard_empty")
                    and _still_owns_finish()
                ):
                    time.sleep(_VOICE_CLIPBOARD_RETRY_S)
                    attempts += 1
                    r_ok, r_text, r_method = core.read_composer_text_safely(
                        win.hwnd, win.exe, sess.target
                    )
                    if r_ok:
                        ok_read, raw_text, read_method = r_ok, r_text, r_method
                        cleaned_raw = ag_voice.strip_trailing_stop_phrase(
                            raw_text, sess.assistant_name
                        )
                        needs_replace = bool(cleaned_raw and cleaned_raw != raw_text.strip())

            _LOG.info(
                f"finish_voice_prompt read (ok={ok_read}, method={read_method}, "
                f"attempts={attempts}, words={len(cleaned_raw.split())}, "
                f"stop_stripped={needs_replace})"
            )
            if not ok_read:
                return (
                    outcome.failed(
                        "antigravity",
                        f"could not read composer text safely ({read_method})",
                        op="finish_voice_prompt",
                        target=sess.target,
                    ),
                    f"Could not read text from Antigravity ({read_method}).",
                )

            if not cleaned_raw:
                return (
                    outcome.failed(
                        "antigravity",
                        "no spoken prompt text was found in the Antigravity composer",
                        op="finish_voice_prompt",
                        target=sess.target,
                    ),
                    "No prompt text was captured in Antigravity.",
                )

            with ag_voice.finish_paste(sess.generation) as allowed:
                if not allowed:
                    return cancelled_result
                _show_content(player, "Antigravity Prompt", cleaned_raw)
                if needs_replace:
                    pasted, paste_method = core.replace_composer_text_safely(
                        win.hwnd, win.exe, cleaned_raw, sess.target
                    )
                    _LOG.info(
                        f"finish_voice_prompt strip_replace (ok={pasted}, method={paste_method})"
                    )
                else:
                    pasted, paste_method = True, "unchanged"
            if not pasted:
                return (
                    outcome.unverified(
                        "antigravity",
                        f"spoken prompt is shown in the Jarvis HUD, but removing the stop phrase from the composer stopped ({paste_method})",
                        op="finish_voice_prompt",
                        target=sess.target,
                        paste_succeeded=False,
                        sent=False,
                    ),
                    f"Prompt ready in HUD; removing stop phrase failed ({paste_method}).",
                )

            if offer_submit:
                if not ag_voice.arm_finished_submit(sess):
                    return cancelled_result
                label = "Antigravity IDE" if sess.target == "ide" else "Antigravity App"
                _say(
                    player,
                    f"Tell the user in one short sentence that their spoken prompt is ready in {label}, and ask whether they want you to send it now.",
                )

            return (
                outcome.done(
                    "antigravity",
                    op="finish_voice_prompt",
                    target=sess.target,
                    mode="verbatim",
                    read_method=read_method,
                    toggle_method=toggle_method,
                    paste_method=paste_method,
                    stop_phrase_stripped=needs_replace,
                    sent=False,
                    verified=True,
                ),
                (
                    "Removed stop phrase and kept spoken prompt in Antigravity (not sent)."
                    if needs_replace
                    else "Kept spoken prompt in Antigravity as-is (not sent)."
                ),
            )
    finally:
        if mic_stopped:
            ag_voice.release_session(expected_gen=sess.generation)
        else:
            ag_voice.restore_finishing_session(sess.generation)


def _run_cancel_voice_prompt(
    *,
    expected_gen: int | None = None,
) -> tuple[str, str]:
    sess = ag_voice.claim_cancel(expected_gen=expected_gen)
    if sess is False:
        return (
            outcome.failed(
                "antigravity",
                "microphone shutdown is still in progress",
                op="cancel_voice_prompt",
            ),
            "Antigravity microphone shutdown is still in progress.",
        )
    if sess is None:
        return (
            outcome.done(
                "antigravity",
                op="cancel_voice_prompt",
                already_stopped=True,
                verified=True,
            ),
            "No active Antigravity recording.",
        )
    with core.action_lock() as locked:
        if locked:
            wins = core.find_windows(sess.target)
            win = next(
                (
                    candidate
                    for candidate in wins
                    if candidate.hwnd == sess.hwnd
                    and core.norm_exe(candidate.exe) == core.norm_exe(sess.exe)
                ),
                None,
            )
            if win is not None and core.focus_and_verify(win):
                stopped, method = core.toggle_record_audio(
                    sess.hwnd, sess.exe, sess.target, expect_recording=True
                )
                if not stopped:
                    ag_voice.restore_finishing_session(sess.generation)
                    return (
                        outcome.failed(
                            "antigravity",
                            f"could not stop the original recording window ({method})",
                            op="cancel_voice_prompt",
                        ),
                        f"Could not stop Antigravity recording ({method}); standby remains active.",
                    )
                ag_voice.release_session(expected_gen=sess.generation)
            else:
                ag_voice.restore_finishing_session(sess.generation)
                return (
                    outcome.failed(
                        "antigravity",
                        "original Antigravity recording window is unavailable",
                        op="cancel_voice_prompt",
                    ),
                    "Could not find the original Antigravity recording window; standby remains active.",
                )
        else:
            ag_voice.restore_finishing_session(sess.generation)
            return (
                outcome.failed(
                    "antigravity",
                    "another Antigravity action is running",
                    op="cancel_voice_prompt",
                ),
                "Busy with another Antigravity action; standby remains active.",
            )
    return (
        outcome.done(
            "antigravity",
            op="cancel_voice_prompt",
            target=sess.target,
            verified=True,
        ),
        "Stopped Antigravity recording without changing your prompt.",
    )


def stop_voice_prompt_for_lifecycle() -> bool:
    """Synchronously stop an active native recording before sleep or shutdown."""
    try:
        result, note = _run_cancel_voice_prompt()
        _LOG.info(f"Antigravity lifecycle mic cleanup: {note}")
        return "failed" not in result
    except Exception as exc:
        _LOG.warning(f"Antigravity lifecycle mic cleanup failed ({type(exc).__name__})")
        return False


def _schedule_expired_voice_cleanup(expected_gen: int) -> None:
    """Stop an expired native recording asynchronously scoped to ``expected_gen``."""

    def _runner() -> None:
        try:
            result, note = _run_cancel_voice_prompt(expected_gen=expected_gen)
            if "failed" in result:
                _LOG.warning(f"Antigravity expired mic cleanup failed: {note}")
            else:
                _LOG.info(f"Antigravity expired mic cleanup: {note}")
        except Exception as exc:
            _LOG.warning(f"Antigravity expired mic cleanup error ({type(exc).__name__})")

    threading.Thread(
        target=_runner,
        daemon=True,
        name=f"antigravity-voice-expiry-{expected_gen}",
    ).start()


ag_voice.set_expiry_cleanup_handler(_schedule_expired_voice_cleanup)

def execute_confirmed_submit_async(
    player: Any = None,
    *,
    expected_gen: int | None = None,
) -> str:
    """Press send ONLY after Python verified a spoken confirmation from the user."""
    pending = ag_voice.claim_pending_submit(expected_gen=expected_gen)
    if pending is None:
        return outcome.done(
            "antigravity",
            op="submit_prompt",
            already_resolved=True,
            verified=True,
        )

    def _runner() -> None:
        try:
            res, note = _run_submit_prompt_confirmed(pending.target)
            _log_ui(player, f"Antigravity: {note}")
            if "failed" in res:
                _say(player, f"Tell the user briefly: {note}")
            else:
                _say(
                    player,
                    "Tell the user in one short sentence that the prompt has been sent to Antigravity.",
                )
        except Exception as exc:
            _LOG.warning(f"Confirmed submit failed (err={type(exc).__name__})")
            _log_ui(player, "Antigravity: submit failed.")
            _say(player, "Tell the user briefly that submitting the prompt failed.")

    threading.Thread(target=_runner, daemon=True, name="antigravity-voice-submit").start()
    return outcome.started("antigravity", op="submit_prompt")


def finish_voice_prompt_async(player: Any = None, *, expected_gen: int | None = None) -> str:
    """Thread-safe entrypoint for stopping recording and keeping the spoken prompt as-is."""

    def _runner() -> None:
        try:
            res, note = _run_finish_voice_prompt(
                player, expected_gen=expected_gen, offer_submit=True
            )
            _log_ui(player, f"Antigravity: {note}")
            # Successful finishes already asked for permission while still owned.
            if "already_finished=true" not in res and not res.startswith("status=done"):
                _say(player, f"Tell the user briefly: {note}")
        except Exception as exc:
            _LOG.warning(f"finish_voice_prompt failed (err={type(exc).__name__})")
            _log_ui(player, "Antigravity: finish_voice_prompt failed.")
            _say(
                player,
                "Tell the user briefly that finishing the Antigravity voice prompt failed.",
            )

    threading.Thread(target=_runner, daemon=True, name="antigravity-voice-finish").start()
    return outcome.started("antigravity", op="finish_voice_prompt")


def cancel_voice_prompt_async(player: Any = None, *, expected_gen: int | None = None) -> str:
    """Thread-safe entrypoint for cancelling an active Antigravity recording."""

    def _runner() -> None:
        try:
            _res, note = _run_cancel_voice_prompt(expected_gen=expected_gen)
            _log_ui(player, f"Antigravity: {note}")
            _say(player, "Tell the user briefly that Antigravity voice recording was stopped.")
        except Exception as exc:
            _LOG.warning(f"cancel_voice_prompt failed (err={type(exc).__name__})")
            _log_ui(player, "Antigravity: cancel_voice_prompt failed.")

    threading.Thread(target=_runner, daemon=True, name="antigravity-voice-cancel").start()
    return outcome.started("antigravity", op="cancel_voice_prompt")


def _run_draft_prompt(
    target: core.TargetApp,
    prompt_goal: str,
    prompt_mode: str,
    player: Any,
) -> tuple[str, str]:
    with core.action_lock() as locked:
        if not locked:
            return (
                outcome.failed("antigravity", "another Antigravity action is running", op="draft_prompt"),
                "Busy with another Antigravity action.",
            )
        draft = ag_prompt.build_prompt_draft(prompt_goal, mode=prompt_mode)
        if not draft.text:
            return (
                outcome.failed("antigravity", "no prompt text was provided", op="draft_prompt"),
                "No prompt goal provided.",
            )

        _show_content(player, "Antigravity Prompt Draft", draft.text)

        win, _ = core.ensure_window(target)
        if win is None or not core.focus_and_verify(win):
            return (
                outcome.unverified(
                    "antigravity",
                    "prompt draft is shown in the Jarvis HUD, but Antigravity could not be focused to paste it",
                    op="draft_prompt",
                    target=target,
                    used_fallback=draft.used_fallback,
                    sent=False,
                ),
                "Draft ready in HUD; Antigravity could not be focused.",
            )

        snap = core.probe_uia_mode(win.hwnd, wake=True)
        focused_box = False
        if snap.mode == "uia":
            focused_box = core.invoke_uia_control(
                win.hwnd,
                win.exe,
                names=("message input", "message", "ask anything", "prompt", "composer"),
                roles=("ComboBox", "Edit"),
                prefer_focus=True,
            )
        if not focused_box:
            chord = core.get_shortcut("focus_composer", target)
            if chord:
                focused_box = core.send_chord(win.hwnd, win.exe, chord)
        if not focused_box:
            ok_click, _ = _vision_click_in_window(
                win, "the main chat prompt message input text box at the bottom"
            )
            focused_box = ok_click

        if not focused_box:
            return (
                outcome.unverified(
                    "antigravity",
                    "draft shown in Jarvis HUD, but the Antigravity composer box could not be focused",
                    op="draft_prompt",
                    target=target,
                    used_fallback=draft.used_fallback,
                    sent=False,
                ),
                "Draft ready in HUD; composer focus failed.",
            )

        pasted, method = core.paste_text_safely(
            win.hwnd,
            win.exe,
            draft.text,
            single_line=False,
            allow_owned_popup=False,
        )
        if not pasted:
            return (
                outcome.unverified(
                    "antigravity",
                    f"draft shown in Jarvis HUD, but pasting stopped ({method})",
                    op="draft_prompt",
                    target=target,
                    used_fallback=draft.used_fallback,
                    sent=False,
                ),
                f"Draft ready in HUD; paste failed ({method}).",
            )

        verified, _ = _vision_verify_condition(
            win,
            "Draft text is currently visible inside the message composer box and has NOT been submitted.",
        )
        if verified:
            return (
                outcome.done(
                    "antigravity",
                    op="draft_prompt",
                    target=target,
                    mode=draft.mode,
                    paste_method=method,
                    used_fallback=draft.used_fallback,
                    sent=False,
                    verified=True,
                ),
                "Draft typed into Antigravity (not sent).",
            )
        return (
            outcome.unverified(
                "antigravity",
                "draft was pasted into Antigravity without pressing Enter and mirrored in HUD, but visual confirmation was unavailable",
                op="draft_prompt",
                target=target,
                mode=draft.mode,
                paste_method=method,
                used_fallback=draft.used_fallback,
                sent=False,
            ),
            "Draft pasted (not sent; visual confirmation unavailable).",
        )


def _run_submit_prompt_confirmed(target: core.TargetApp) -> tuple[str, str]:
    with core.action_lock() as locked:
        if not locked:
            return (
                outcome.failed("antigravity", "another Antigravity action is running", op="submit_prompt"),
                "Busy with another Antigravity action.",
            )
        wins = core.find_windows(target)
        if not wins or not core.focus_and_verify(wins[0]):
            return (
                outcome.failed("antigravity", "Antigravity window is not open or could not be focused", op="submit_prompt"),
                "Could not focus Antigravity to submit.",
            )
        win = wins[0]
        send_chord = core.get_shortcut("send_message", target) or "enter"
        sent = core.send_chord(win.hwnd, win.exe, send_chord)
        if not sent:
            return (
                outcome.failed("antigravity", "submit keystroke aborted due to focus loss or input error", op="submit_prompt"),
                "Submit aborted.",
            )
        return (
            outcome.unverified(
                "antigravity",
                "submit shortcut sent after confirmation; verify the response started in Antigravity",
                op="submit_prompt",
                target=target,
            ),
            "Submitted prompt after confirmation.",
        )


def _run_switch_project(target: core.TargetApp, project: str) -> tuple[str, str]:
    with core.action_lock() as locked:
        if not locked:
            return (
                outcome.failed(
                    "antigravity", "another Antigravity action is running", op="switch_project"
                ),
                "Busy with another Antigravity action.",
            )
        win, _ = core.ensure_window(target)
        if win is None or not core.focus_and_verify(win):
            return (
                outcome.failed(
                    "antigravity", "Antigravity window could not be focused", op="switch_project"
                ),
                "Could not focus Antigravity.",
            )

        snap = core.probe_uia_mode(win.hwnd, wake=True)
        opened, open_method = core.open_project_picker(
            win.hwnd, win.exe, target, use_uia=(snap.mode == "uia")
        )
        if not opened and open_method in ("not_on_new_conversation", "composer_not_found"):
            # The composer-bar project pill only appears on the New Conversation screen.
            new_chord = core.get_shortcut("new_conversation", target)
            if new_chord and core.send_chord(win.hwnd, win.exe, new_chord):
                opened, open_method = core.wait_for_composer_project_picker(
                    win.hwnd, win.exe, timeout_s=1.8
                )
        if not opened:
            _LOG.warning(f"switch_project could not open picker (method={open_method})")
            return (
                outcome.failed(
                    "antigravity",
                    f"composer-bar project picker could not be opened ({open_method}); "
                    "do NOT use computer_control or click sidebar options",
                    op="switch_project",
                ),
                "Could not open Antigravity's project picker above the message box.",
            )
        time.sleep(_UI_WAIT_S)

        if snap.mode == "uia":
            projects = core.list_available_projects(win.hwnd, win.exe)
            _LOG.info(
                f"switch_project picker open (method={open_method}, "
                f"has_query={bool(project)}, projects_count={len(projects)})"
            )
            if not project:
                # KEEP the dropdown OPEN so the user can visually browse folders and choose.
                if projects:
                    listing = "; ".join(projects)
                    return (
                        outcome.ask(
                            "antigravity",
                            f"Opened Antigravity's Projects dropdown (kept OPEN on screen so the user can see it). "
                            f"Available projects: {listing}. Read them briefly and ask which project folder to "
                            "select, or whether they want to create a new one.",
                            op="switch_project",
                            target=target,
                            picker_open=True,
                            available_projects=outcome.untrusted("antigravity_projects", listing),
                        ),
                        f"Opened projects dropdown ({len(projects)} project(s)).",
                    )
                return (
                    outcome.ask(
                        "antigravity",
                        "Opened Antigravity's Projects dropdown (kept OPEN on screen), but couldn't read the list names. Ask the user which project folder to select or whether to create a new one.",
                        op="switch_project",
                        target=target,
                        picker_open=True,
                    ),
                    "Opened projects dropdown (list names unreadable).",
                )

            if projects:
                exact_match, partials = core.find_project_matches(projects, project)
                if exact_match:
                    clicked = core.invoke_uia_control(
                        win.hwnd,
                        win.exe,
                        names=(exact_match,),
                        roles=("MenuItem", "ListItem", "Button"),
                        exact=True,
                        exclude_substrings=core.PROJECT_ACTION_MARKERS,
                        menu_only=True,
                        prefer_menu=True,
                    )
                    if clicked:
                        _LOG.info("switch_project selected exact match")
                        return (
                            outcome.done(
                                "antigravity",
                                op="switch_project",
                                target=target,
                                mode="uia",
                                project=outcome.untrusted("antigravity_project", exact_match),
                                verified=True,
                            ),
                            f"Switched Antigravity project to {exact_match}.",
                        )
                    return (
                        outcome.failed(
                            "antigravity",
                            f"found '{exact_match}' in Antigravity's open project list, but could not click it safely (menu kept open)",
                            op="switch_project",
                            target=target,
                        ),
                        f"Could not select {exact_match}.",
                    )

                if partials:
                    # KEEP dropdown open so the user can see matching options clearly.
                    listing = "; ".join(partials)
                    return (
                        outcome.ask(
                            "antigravity",
                            f"I didn't find an exact match for '{project}' in the open Projects dropdown (kept OPEN). "
                            f"Similar projects: {listing}. Ask the user which one to select.",
                            op="switch_project",
                            target=target,
                            picker_open=True,
                            matching_projects=outcome.untrusted("antigravity_projects", listing),
                        ),
                        f"Found {len(partials)} matching project(s); asking user which one.",
                    )

                # Zero matches -> KEEP dropdown open so user sees existing projects + New Project.
                default_dir = core.default_projects_dir()
                default_str = str(default_dir) if default_dir is not None else ""
                pending = ag_voice.arm_pending_project_create(
                    target, project_name=project, parent_dir=default_str
                )
                where_hint = (
                    f"inside '{default_str}' (or ask if they prefer another folder)"
                    if default_str
                    else "and ask where they want it saved"
                )
                return (
                    outcome.ask(
                        "antigravity",
                        f"'{project}' is not in Antigravity's open Projects dropdown (kept OPEN). Ask the user out loud: "
                        f"\"I couldn't find '{project}' in Antigravity's projects — can I create a new "
                        f"project folder for you {where_hint}?\" Do NOT create any folder on the Desktop "
                        "or call file_controller; Python will create and open it only when the user says yes.",
                        op="switch_project",
                        target=target,
                        picker_open=True,
                        requested_project=outcome.untrusted("antigravity_project", project),
                        default_parent=default_str or None,
                        project_create_gen=pending.generation,
                    ),
                    f"'{project}' not found; kept menu open and asked before creating.",
                )

            # UIA active but menu items unreadable -> keep open so user can still see/pick.
            return (
                outcome.ask(
                    "antigravity",
                    f"Opened Antigravity's Projects dropdown (kept OPEN), but couldn't read the live list to verify '{project}'. Ask the user which folder they see or whether to create a new project.",
                    op="switch_project",
                    target=target,
                    picker_open=True,
                ),
                "Could not verify projects list via UIA (menu kept open).",
            )

        if not project:
            return (
                outcome.ask(
                    "antigravity",
                    "I opened Antigravity's project picker. Which project folder would you like to select?",
                    op="switch_project",
                    target=target,
                ),
                "Opened Antigravity project picker.",
            )

        pasted, method = core.paste_text_safely(
            win.hwnd, win.exe, project, single_line=True, allow_owned_popup=True
        )
        if not pasted:
            return (
                outcome.failed(
                    "antigravity",
                    f"could not filter project switcher ({method})",
                    op="switch_project",
                ),
                "Could not type project filter.",
            )
        time.sleep(_UI_WAIT_S)
        clicked, reason = _vision_click_in_window(
            win,
            f"the exact matching project list item named '{project}' in the open Search Projects menu (never click 'New Project' or 'No Project')",
            allow_owned_popup=True,
            must_contain=project,
            forbidden_labels=("new project", "no project", "search projects"),
        )
        if clicked:
            return (
                outcome.done(
                    "antigravity", op="switch_project", target=target, mode="vision", verified=True
                ),
                f"Selected project {project}.",
            )
        return (
            outcome.unverified(
                "antigravity",
                f"opened project switcher and typed '{project}', but stopped before pressing Enter because selection could not be verified ({reason}); do NOT create any folder on the Desktop",
                op="switch_project",
                target=target,
            ),
            f"Filtered project switcher for {project}; confirm manually or ask to create a new project.",
        )


def _run_open_create_project_modal(
    target: core.TargetApp,
    project_name: str = "",
    parent_dir: str = "",
) -> tuple[str, str]:
    """Create the approved folder (if name + parent given), open ``Create Project``
    on ``This Computer``, click ``+ Add Folder``, and fill ``Open workspace``.

    MUST only run after Python verified the user's spoken confirmation.
    Never clicks ``Remote``, never clicks sidebar ``Project options``, and never
    creates any folder on the Desktop without explicit user permission.
    """
    created_path: Path | None = None
    safe_name = ""
    if project_name:
        validated_name, name_err = core.validate_project_folder_name(project_name)
        if validated_name is None:
            return (
                outcome.failed("antigravity", name_err, op="create_project"),
                name_err,
            )
        safe_name = validated_name
        resolved_parent: Path | None = None
        if parent_dir:
            resolved_parent, parent_err = core.validate_parent_dir(parent_dir)
            if resolved_parent is None:
                return (
                    outcome.failed("antigravity", parent_err, op="create_project"),
                    parent_err,
                )
        else:
            resolved_parent = core.default_projects_dir()

        if resolved_parent is not None:
            candidate = resolved_parent / safe_name
            try:
                if candidate.is_symlink():
                    return (
                        outcome.failed(
                            "antigravity",
                            "Refused symlink project destination.",
                            op="create_project",
                        ),
                        "Refused symlink destination.",
                    )
                resolved_dest = candidate.resolve()
                resolved_dest.relative_to(resolved_parent.resolve())
                resolved_dest.mkdir(parents=False, exist_ok=True)
                created_path = resolved_dest
            except (OSError, ValueError):
                return (
                    outcome.failed(
                        "antigravity",
                        "Could not create the approved project folder.",
                        op="create_project",
                    ),
                    "Could not create project folder.",
                )

    with core.action_lock() as locked:
        if not locked:
            return (
                outcome.failed(
                    "antigravity", "another Antigravity action is running", op="create_project"
                ),
                "Busy with another Antigravity action.",
            )
        win, _ = core.ensure_window(target)
        if win is None or not core.focus_and_verify(win):
            return (
                outcome.failed(
                    "antigravity", "Antigravity window could not be focused", op="create_project"
                ),
                "Could not focus Antigravity.",
            )

        snap = core.probe_uia_mode(win.hwnd, wake=True)
        opened, open_method = core.open_project_picker(
            win.hwnd, win.exe, target, use_uia=(snap.mode == "uia")
        )
        if not opened and open_method in ("not_on_new_conversation", "composer_not_found"):
            new_chord = core.get_shortcut("new_conversation", target)
            if new_chord and core.send_chord(win.hwnd, win.exe, new_chord):
                opened, open_method = core.wait_for_composer_project_picker(
                    win.hwnd, win.exe, timeout_s=1.8
                )
        if not opened:
            return (
                outcome.failed(
                    "antigravity",
                    f"could not open Antigravity's composer-bar project picker ({open_method})",
                    op="create_project",
                ),
                "Could not open Antigravity's project picker above the message box.",
            )
        time.sleep(_UI_WAIT_S)

        clicked_new = False
        if snap.mode == "uia":
            clicked_new = core.invoke_uia_control(
                win.hwnd,
                win.exe,
                names=("new project",),
                roles=("MenuItem", "Button", "ListItem"),
                exact=True,
                menu_only=True,
                prefer_menu=True,
            )
        if not clicked_new:
            clicked_new, _ = _vision_click_in_window(
                win,
                "the 'New Project' button at the bottom of the open Search Projects menu",
                allow_owned_popup=True,
                must_contain="new project",
                forbidden_labels=("no project", "remote"),
            )
        if not clicked_new:
            return (
                outcome.failed(
                    "antigravity",
                    "could not click 'New Project' inside Antigravity's project menu",
                    op="create_project",
                ),
                "Could not open Create Project in Antigravity.",
            )

        time.sleep(_UI_WAIT_S)
        # Keep 'This Computer' selected (never click 'Remote').
        if snap.mode == "uia":
            core.invoke_uia_control(
                win.hwnd,
                win.exe,
                names=("this computer",),
                roles=("TabItem", "RadioButton", "Button"),
                exact=True,
                exclude_substrings=("remote",),
            )
            time.sleep(0.15)
            clicked_add = core.invoke_uia_control(
                win.hwnd,
                win.exe,
                names=("add folder", "+ add folder"),
                roles=("Button",),
                exclude_substrings=("remote", "skip"),
            )
        else:
            clicked_add = False

        if not clicked_add:
            clicked_add, _ = _vision_click_in_window(
                win,
                "the '+ Add Folder' button inside the Create Project modal (never click 'Remote' or 'Skip')",
                allow_owned_popup=True,
                must_contain="add folder",
                forbidden_labels=("remote", "skip"),
            )

        if clicked_add and created_path is not None:
            dlg_ok, dlg_reason = core.select_folder_in_open_workspace_dialog(
                str(created_path), win.hwnd, win.exe
            )
            if dlg_ok:
                return (
                    outcome.done(
                        "antigravity",
                        op="create_project",
                        target=target,
                        project=outcome.untrusted("antigravity_project", safe_name),
                        folder_path=str(created_path),
                        modal_opened=True,
                        add_folder_clicked=True,
                        workspace_selected=True,
                        verified=True,
                    ),
                    f"Created '{created_path}' and selected it in Antigravity.",
                )
            return (
                outcome.unverified(
                    "antigravity",
                    f"created '{created_path}' and opened Add Folder, but could not auto-confirm "
                    f"the Open workspace dialog ({dlg_reason})",
                    op="create_project",
                    target=target,
                    folder_path=str(created_path),
                    modal_opened=True,
                    add_folder_clicked=True,
                    workspace_selected=False,
                ),
                f"Created '{created_path}'; pick it in the Open workspace dialog.",
            )

        safe_label = _clean_short(project_name, 120)
        if clicked_add:
            if safe_label:
                return (
                    outcome.done(
                        "antigravity",
                        op="create_project",
                        target=target,
                        project=outcome.untrusted("antigravity_project", safe_label),
                        modal_opened=True,
                        add_folder_clicked=True,
                        verified=True,
                    ),
                    f"Opened Create Project (This Computer) and clicked Add Folder for '{safe_label}'.",
                )
            return (
                outcome.done(
                    "antigravity",
                    op="create_project",
                    target=target,
                    modal_opened=True,
                    add_folder_clicked=True,
                    needs_name=True,
                    verified=True,
                ),
                "Opened Create Project (This Computer) and clicked Add Folder.",
            )

        return (
            outcome.unverified(
                "antigravity",
                "opened Antigravity's Create Project modal on This Computer, but could not click '+ Add Folder' automatically",
                op="create_project",
                target=target,
                modal_opened=True,
                add_folder_clicked=False,
            ),
            "Opened Create Project modal; click '+ Add Folder' to choose the parent folder.",
        )


def execute_confirmed_project_create_async(
    player: Any = None,
    *,
    expected_gen: int | None = None,
) -> str:
    """Create approved folder (if specified) and open ``Create Project`` -> ``+ Add Folder``."""
    pending = ag_voice.claim_pending_project_create(expected_gen=expected_gen)
    if pending is None:
        return outcome.done(
            "antigravity",
            op="create_project",
            already_resolved=True,
            verified=True,
        )

    def _runner() -> None:
        try:
            res, note = _run_open_create_project_modal(
                pending.target, pending.project_name, pending.parent_dir
            )
            _log_ui(player, f"Antigravity: {note}")
            if "failed" in res:
                _say(player, f"Tell the user briefly: {note}")
            elif "workspace_selected=true" in res:
                _say(
                    player,
                    f"Tell the user briefly that '{pending.project_name}' was created and selected in Antigravity.",
                )
            elif "needs_name=true" in res:
                _say(
                    player,
                    "Tell the user briefly that Create Project is open on This Computer with the folder picker ready, and ask what name they want for the new project folder and whether to put it in their PROJECT folder.",
                )
            else:
                _say(player, f"Tell the user briefly: {note}")
        except Exception as exc:
            _LOG.warning(f"Confirmed project create failed (err={type(exc).__name__})")
            _log_ui(player, "Antigravity: create_project failed.")
            _say(
                player,
                "Tell the user briefly that opening Create Project in Antigravity failed.",
            )

    threading.Thread(target=_runner, daemon=True, name="antigravity-project-create").start()
    return outcome.started("antigravity", op="create_project")


def _confirm_clean_git_switch(repo_path: str, branch: str) -> tuple[str, str]:
    ok, msg = ag_git.switch_branch(repo_path, branch, allow_dirty_confirmed=False)
    if ok:
        return (outcome.done("antigravity", op="switch_git_branch", branch=branch, verified=True), msg)
    return (outcome.failed("antigravity", msg, op="switch_git_branch"), msg)


def _confirm_dirty_git_switch(repo_path: str, branch: str) -> tuple[str, str]:
    ok, msg = ag_git.switch_branch(repo_path, branch, allow_dirty_confirmed=True)
    if ok:
        return (outcome.done("antigravity", op="switch_git_branch", branch=branch, verified=True), msg)
    return (outcome.failed("antigravity", msg, op="switch_git_branch"), msg)


def _confirm_a11y_relaunch(target: core.TargetApp) -> tuple[str, str]:
    ok, msg = core.relaunch_with_accessibility(target)
    if ok:
        return (
            outcome.done("antigravity", op="launch_with_accessibility", target=target, verified=True),
            msg,
        )
    return (
        outcome.failed("antigravity", msg, op="launch_with_accessibility", target=target),
        msg,
    )


def _strip_effort_suffix(model_label: str) -> str:
    """Strip trailing effort words from a live model label (e.g. 'Gemini Helium Medium' -> 'Gemini Helium')."""
    text = " ".join(str(model_label or "").strip().split())
    if not text:
        return ""
    lower = text.lower()
    for suffix in ("extra high", "xhigh", "medium", "high", "low", "max", "none"):
        token = f" {suffix}"
        if lower.endswith(token):
            return text[: -len(token)].strip()
    return text


def _primary_matches_label(op: str, display_label: str, folded_label: str) -> bool:
    if not folded_label:
        return False
    if op == "set_thinking_effort":
        return _effort_matches_label(display_label, folded_label)
    return appidentity.fold(display_label) in folded_label


def _ask_which_model(target: core.TargetApp) -> str:
    """Read live selectable models from Antigravity and return an ask outcome."""
    wins = core.find_windows(target)
    if not wins:
        return outcome.ask(
            "antigravity",
            "Which model would you like to switch to? Open Antigravity first if you want me to read the available list.",
            op="set_model",
            target=target,
        )

    win = wins[0]
    snap = core.probe_uia_mode(win.hwnd, wake=True)
    if snap.mode != "uia":
        return outcome.ask(
            "antigravity",
            "Which model would you like to switch to? I could not read the live model list without UIA.",
            op="set_model",
            target=target,
        )

    current = core.read_current_model_label(win.hwnd, win.exe)
    models: list[str] = []
    with core.action_lock() as locked:
        if locked and core.focus_and_verify(win):
            was_open = core.has_open_menu(
                win.hwnd, win.exe, name_prefix=core.MODEL_BUTTON_PREFIX
            )
            opened = was_open or core.invoke_uia_control(
                win.hwnd,
                win.exe,
                names=(core.MODEL_BUTTON_PREFIX, "select model"),
                roles=("Button", "ComboBox", "MenuItem"),
                exclude_substrings=core.PAID_OR_UPGRADE_MARKERS,
            )
            if opened:
                if not was_open:
                    deadline = time.monotonic() + 1.0
                    while time.monotonic() < deadline:
                        if core.has_open_menu(
                            win.hwnd, win.exe, name_prefix=core.MODEL_BUTTON_PREFIX
                        ):
                            break
                        time.sleep(0.12)
                models = core.list_available_models(win.hwnd, win.exe)
                if not was_open:
                    core.send_chord(win.hwnd, win.exe, "esc", allow_owned_popup=True)

    if models:
        listing = "; ".join(models)
        prompt = f"Which model would you like to switch to? Available right now: {listing}."
        return outcome.ask(
            "antigravity",
            prompt,
            op="set_model",
            target=target,
            current_model=(
                outcome.untrusted("antigravity_model", current) if current else None
            ),
            available_models=outcome.untrusted("antigravity_models", listing),
        )

    return outcome.ask(
        "antigravity",
        "Which model would you like to switch to? I could not read the live available model list.",
        op="set_model",
        target=target,
        current_model=(
            outcome.untrusted("antigravity_model", current) if current else None
        ),
    )


def _run_picker_selection(
    target: core.TargetApp,
    *,
    op: str,
    shortcut_key: str,
    uia_names: tuple[str, ...],
    option_desc: str,
    display_label: str,
    secondary_label: str = "",
    secondary_desc: str = "",
    forbidden_labels: tuple[str, ...] = (),
    verify_model_change: bool = False,
    allow_vision_click: bool = True,
) -> tuple[str, str]:
    with core.action_lock() as locked:
        if not locked:
            return (
                outcome.failed("antigravity", "another Antigravity action is running", op=op),
                f"Busy; could not run {op}.",
            )
        win, _ = core.ensure_window(target)
        if win is None or not core.focus_and_verify(win):
            return (
                outcome.failed("antigravity", "Antigravity window could not be focused", op=op),
                "Could not focus Antigravity.",
            )

        snap = core.probe_uia_mode(win.hwnd, wake=True)
        current_before = ""

        if verify_model_change and snap.mode == "uia":
            current_before = core.read_current_model_label(win.hwnd, win.exe)
            cur_fold = appidentity.fold(current_before)
            sec_match = (
                True
                if not secondary_label
                else _effort_matches_label(secondary_label, cur_fold)
            )
            if cur_fold and _primary_matches_label(op, display_label, cur_fold) and sec_match:
                return (
                    outcome.done(
                        "antigravity",
                        op=op,
                        target=target,
                        mode="uia",
                        already_active=True,
                        current_model=outcome.untrusted("antigravity_model", current_before),
                        verified=True,
                    ),
                    f"{display_label} is already active.",
                )

        opened = False
        if snap.mode == "uia":
            # Avoid toggling an already-open model menu closed.
            if verify_model_change and core.has_open_menu(
                win.hwnd, win.exe, name_prefix=core.MODEL_BUTTON_PREFIX
            ):
                opened = True
            else:
                opened = core.invoke_uia_control(
                    win.hwnd,
                    win.exe,
                    names=uia_names,
                    roles=("Button", "ComboBox", "MenuItem"),
                    exclude_substrings=forbidden_labels,
                )
        if not opened:
            chord = core.get_shortcut(shortcut_key, target)
            if chord:
                opened = core.send_chord(win.hwnd, win.exe, chord)
        if not opened:
            _LOG.warning(f"Antigravity picker open failed (op={op}, mode={snap.mode})")
            return (
                outcome.failed("antigravity", f"{op} picker could not be opened", op=op),
                f"Could not open {op} selector.",
            )
        if snap.mode == "uia" and verify_model_change:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if core.has_open_menu(win.hwnd, win.exe, name_prefix=core.MODEL_BUTTON_PREFIX):
                    break
                time.sleep(0.12)
        else:
            time.sleep(_UI_WAIT_S)

        popup_exclusions = (
            (*forbidden_labels, core.MODEL_BUTTON_PREFIX)
            if verify_model_change
            else forbidden_labels
        )

        # Refuse paid-plan/upgrade models deterministically instead of opening a browser.
        if (
            verify_model_change
            and snap.mode == "uia"
            and core.find_paid_plan_match(win.hwnd, win.exe, display_label)
        ):
            _LOG.info(f"Antigravity picker blocked paid-plan item (op={op})")
            core.send_chord(win.hwnd, win.exe, "esc", allow_owned_popup=True)
            return (
                outcome.failed(
                    "antigravity",
                    f"'{display_label}' requires a paid plan and is not included in your current "
                    "plan; nothing was clicked",
                    op=op,
                    target=target,
                ),
                f"{display_label} requires a paid plan, so I did not click it.",
            )

        primary_ok = False
        secondary_handled = False
        mode_used = "uia" if snap.mode == "uia" else "shortcut_vision"
        if snap.mode == "uia":
            # Also match effort aliases when invoked directly via set_thinking_effort.
            target_names = (
                _effort_search_names(display_label)
                if op == "set_thinking_effort"
                else (display_label,)
            )
            if op == "set_thinking_effort":
                # Effort RadioButtons live inside the active model's submenu.
                # Try direct submenu match first; otherwise focus active model row + Right.
                if core.invoke_uia_control(
                    win.hwnd,
                    win.exe,
                    names=target_names,
                    roles=("RadioButton", "MenuItem", "ListItem"),
                    exact=True,
                    exclude_substrings=popup_exclusions,
                    menu_only=True,
                    prefer_menu=True,
                ):
                    primary_ok = True
                    mode_used = "uia"
                else:
                    base_model = _strip_effort_suffix(current_before)
                    if base_model and core.open_menu_item_submenu(
                        win.hwnd,
                        win.exe,
                        (base_model,),
                        exclude_substrings=popup_exclusions,
                    ):
                        if core.invoke_uia_control(
                            win.hwnd,
                            win.exe,
                            names=target_names,
                            roles=("RadioButton", "MenuItem", "ListItem"),
                            exact=True,
                            exclude_substrings=popup_exclusions,
                            menu_only=True,
                            prefer_menu=True,
                        ):
                            primary_ok = True
                            mode_used = "uia"
            elif secondary_label and verify_model_change:
                # For set_model + thinking_effort, expand the target model's submenu
                # with SetFocus + Right so we pick the exact effort RadioButton in one pass.
                sec_names = _effort_search_names(secondary_label)
                if core.open_menu_item_submenu(
                    win.hwnd,
                    win.exe,
                    target_names,
                    exclude_substrings=popup_exclusions,
                ) and core.invoke_uia_control(
                    win.hwnd,
                    win.exe,
                    names=sec_names,
                    roles=("RadioButton", "MenuItem", "ListItem"),
                    exact=True,
                    exclude_substrings=popup_exclusions,
                    menu_only=True,
                    prefer_menu=True,
                ):
                    primary_ok = True
                    secondary_handled = True
                    mode_used = "uia"
            if not primary_ok and op != "set_thinking_effort":
                if core.invoke_uia_control(
                    win.hwnd,
                    win.exe,
                    names=target_names,
                    roles=("MenuItem", "RadioButton", "ListItem", "Button"),
                    exclude_substrings=popup_exclusions,
                    menu_only=verify_model_change,
                    prefer_menu=True,
                ):
                    primary_ok = True
                    mode_used = "uia"
            if not primary_ok:
                # UIA is active for the model selector but target wasn't matched: never guess pixels!
                _LOG.warning(f"Antigravity picker item not matched via UIA (op={op})")
                core.send_chord(win.hwnd, win.exe, "esc", allow_owned_popup=True)
                return (
                    outcome.failed(
                        "antigravity",
                        f"could not find a selectable '{display_label}' entry in the open {op} menu; "
                        "did not click a fallback coordinate to avoid opening the wrong item",
                        op=op,
                        target=target,
                    ),
                    f"Could not match '{display_label}' safely in the {op} menu.",
                )
        elif allow_vision_click:
            clicked, reason = _vision_click_in_window(
                win,
                option_desc,
                allow_owned_popup=True,
                must_contain=display_label,
                forbidden_labels=forbidden_labels,
            )
            if clicked:
                primary_ok = True
                mode_used = "vision"
            else:
                if verify_model_change:
                    core.send_chord(win.hwnd, win.exe, "esc", allow_owned_popup=True)
                return (
                    outcome.unverified(
                        "antigravity",
                        f"opened the {op} selector, but refused to click without a verified match "
                        f"for '{display_label}' ({reason})",
                        op=op,
                        target=target,
                    ),
                    f"Opened {op} selector; select '{display_label}' manually.",
                )
        else:
            core.send_chord(win.hwnd, win.exe, "esc", allow_owned_popup=True)
            return (
                outcome.failed(
                    "antigravity",
                    f"could not find a selectable '{display_label}' entry in the open {op} menu; "
                    "did not click a fallback coordinate to avoid opening the wrong item",
                    op=op,
                    target=target,
                ),
                f"Could not match '{display_label}' safely in the {op} menu.",
            )

        if primary_ok and secondary_label and not secondary_handled:
            time.sleep(_UI_WAIT_S)
            sec_names = _effort_search_names(secondary_label)
            sec_ok = False
            if snap.mode == "uia":
                sec_ok = core.invoke_uia_control(
                    win.hwnd,
                    win.exe,
                    names=sec_names,
                    roles=("MenuItem", "RadioButton", "ListItem", "Button"),
                    exclude_substrings=popup_exclusions,
                    menu_only=verify_model_change,
                    prefer_menu=True,
                )
            if not sec_ok:
                chord = core.get_shortcut(shortcut_key, target)
                if chord:
                    core.send_chord(win.hwnd, win.exe, chord)
                    time.sleep(_UI_WAIT_S)
                if snap.mode == "uia":
                    sec_ok = core.invoke_uia_control(
                        win.hwnd,
                        win.exe,
                        names=sec_names,
                        roles=("MenuItem", "RadioButton", "ListItem", "Button"),
                        exclude_substrings=popup_exclusions,
                        menu_only=verify_model_change,
                        prefer_menu=True,
                    )
                if not sec_ok and allow_vision_click and not verify_model_change:
                    sec_ok, _sec_reason = _vision_click_in_window(
                        win,
                        secondary_desc or f"the thinking effort level '{secondary_label}'",
                        allow_owned_popup=True,
                        must_contain=secondary_label,
                        forbidden_labels=forbidden_labels,
                    )
                if not sec_ok:
                    return (
                        outcome.unverified(
                            "antigravity",
                            f"selected '{display_label}', but could not confirm setting "
                            f"'{secondary_label}'",
                            op=op,
                            target=target,
                            mode=mode_used,
                        ),
                        f"Selected {display_label}; set effort '{secondary_label}' manually.",
                    )

        if verify_model_change:
            current_after = ""
            verify_deadline = time.monotonic() + 1.2
            while True:
                time.sleep(0.2)
                current_after = core.read_current_model_label(win.hwnd, win.exe)
                after_fold = appidentity.fold(current_after)
                sec_after_ok = (
                    True
                    if not secondary_label
                    else _effort_matches_label(secondary_label, after_fold)
                )
                if (
                    current_after
                    and _primary_matches_label(op, display_label, after_fold)
                    and sec_after_ok
                ):
                    return (
                        outcome.done(
                            "antigravity",
                            op=op,
                            target=target,
                            mode=mode_used,
                            current_model=outcome.untrusted("antigravity_model", current_after),
                            verified=True,
                        ),
                        f"Model is now {current_after}.",
                    )
                if time.monotonic() >= verify_deadline:
                    break
            _LOG.warning(f"Antigravity model switch unverified (op={op}, mode={mode_used})")
            return (
                outcome.unverified(
                    "antigravity",
                    "clicked model menu item, but active model label did not confirm the switch",
                    op=op,
                    target=target,
                    mode=mode_used,
                    current_model=outcome.untrusted("antigravity_model", current_after or "unknown"),
                ),
                "Could not confirm the model switch; check Antigravity's model selector.",
            )

        return (
            outcome.done("antigravity", op=op, target=target, mode=mode_used, verified=True),
            f"Updated {op} to {display_label}"
            + (f" ({secondary_label})." if secondary_label else "."),
        )


def _run_ui_branch_switch_confirmed(target: core.TargetApp, branch: str) -> tuple[str, str]:
    with core.action_lock() as locked:
        if not locked:
            return (
                outcome.failed("antigravity", "another Antigravity action is running", op="switch_git_branch"),
                "Busy with another Antigravity action.",
            )
        wins = core.find_windows(target)
        if not wins or not core.focus_and_verify(wins[0]):
            return (
                outcome.failed("antigravity", "Antigravity window could not be focused", op="switch_git_branch"),
                "Could not focus Antigravity.",
            )
        win = wins[0]
        chord = core.get_shortcut("command_palette", target) or "ctrl+shift+p"
        if not core.send_chord(win.hwnd, win.exe, chord):
            return (
                outcome.failed("antigravity", "command palette shortcut aborted", op="switch_git_branch"),
                "Could not open command palette.",
            )
        time.sleep(_UI_WAIT_S)
        pasted, method = core.paste_text_safely(
            win.hwnd, win.exe, "branch", single_line=True, allow_owned_popup=True
        )
        if not pasted:
            return (
                outcome.failed("antigravity", f"could not search branch command ({method})", op="switch_git_branch"),
                "Could not search branch command.",
            )
        return (
            outcome.unverified(
                "antigravity",
                f"opened command palette to 'branch' after confirmation; pick '{branch}' directly "
                "or pass repo_path for deterministic Git switching",
                op="switch_git_branch",
                target=target,
            ),
            f"Opened branch picker for {branch} (manual confirmation needed).",
        )


def _run_fork_confirmed(target: core.TargetApp) -> tuple[str, str]:
    with core.action_lock() as locked:
        if not locked:
            return (
                outcome.failed("antigravity", "another Antigravity action is running", op="fork_conversation"),
                "Busy with another Antigravity action.",
            )
        wins = core.find_windows(target)
        if not wins or not core.focus_and_verify(wins[0]):
            return (
                outcome.failed("antigravity", "Antigravity window could not be focused", op="fork_conversation"),
                "Could not focus Antigravity.",
            )
        win = wins[0]
        chord = core.get_shortcut("command_palette", target) or "ctrl+shift+p"
        if not core.send_chord(win.hwnd, win.exe, chord):
            return (
                outcome.failed("antigravity", "command palette shortcut aborted", op="fork_conversation"),
                "Could not open command palette.",
            )
        time.sleep(_UI_WAIT_S)
        pasted, method = core.paste_text_safely(
            win.hwnd, win.exe, "fork", single_line=True, allow_owned_popup=True
        )
        if not pasted:
            return (
                outcome.failed("antigravity", f"could not search fork command ({method})", op="fork_conversation"),
                "Could not search fork command.",
            )
        clicked, reason = _vision_click_in_window(
            win,
            "a command palette item to fork or branch the current conversation",
            allow_owned_popup=True,
        )
        if clicked:
            return (
                outcome.done("antigravity", op="fork_conversation", target=target, mode="vision", verified=True),
                "Forked conversation.",
            )
        return (
            outcome.unverified(
                "antigravity",
                f"opened command palette filtered to 'fork' ({reason}); select it if available in this version",
                op="fork_conversation",
                target=target,
            ),
            "Filtered command palette to 'fork' (unverified).",
        )


def _run_terminal_command_confirmed(target: core.TargetApp, command: str) -> tuple[str, str]:
    with core.action_lock() as locked:
        if not locked:
            return (
                outcome.failed("antigravity", "another Antigravity action is running", op="run_terminal_command"),
                "Busy with another Antigravity action.",
            )
        wins = core.find_windows(target)
        if not wins or not core.focus_and_verify(wins[0]):
            return (
                outcome.failed("antigravity", "Antigravity window could not be focused", op="run_terminal_command"),
                "Could not focus Antigravity.",
            )
        win = wins[0]
        toggle = core.get_shortcut("toggle_terminal", target)
        if toggle:
            core.send_chord(win.hwnd, win.exe, toggle)
            time.sleep(_UI_WAIT_S)
        pasted, method = core.paste_text_safely(win.hwnd, win.exe, command, single_line=True)
        if not pasted:
            return (
                outcome.failed("antigravity", f"terminal command paste aborted ({method})", op="run_terminal_command"),
                "Terminal command paste aborted.",
            )
        if not core.send_chord(win.hwnd, win.exe, "enter"):
            return (
                outcome.unverified(
                    "antigravity",
                    "command pasted into terminal, but Enter was aborted due to focus drift",
                    op="run_terminal_command",
                    target=target,
                ),
                "Command pasted; Enter aborted.",
            )
        return (
            outcome.unverified(
                "antigravity",
                "terminal command was submitted after confirmation; inspect the terminal output",
                op="run_terminal_command",
                target=target,
            ),
            "Terminal command sent after confirmation.",
        )


def run(parameters: dict[str, Any] | None, player: Any = None, session_memory: Any = None) -> str:
    """Plugin entrypoint — never raises and always returns a short speakable outcome."""
    del session_memory
    try:
        params = parameters if isinstance(parameters, dict) else {}
        action = str(params.get("action") or "").strip().lower()
        if action not in _VALID_ACTIONS:
            return outcome.failed(
                "antigravity",
                "unsupported or missing action",
                allowed=",".join(sorted(_VALID_ACTIONS)),
            )

        target = core.normalize_target(params.get("target"))
        if target is None:
            return outcome.failed("antigravity", "target must be 'app' or 'ide'", op=action)

        if not core.is_windows():
            return outcome.failed(
                "antigravity",
                "Antigravity desktop control is currently supported on Windows only",
                op=action,
                target=target,
            )

        if action == "status":
            exe = core.resolve_executable(target)
            wins = core.find_windows(target)
            if not wins:
                return outcome.done(
                    "antigravity",
                    op="status",
                    target=target,
                    installed=bool(exe),
                    running=False,
                    verified=True,
                )
            win = wins[0]
            snap = core.probe_uia_mode(win.hwnd, wake=False)
            cur_model = core.read_current_model_label(win.hwnd, win.exe)
            cur_project = (
                core.read_current_project_label(win.hwnd, win.exe) if snap.mode == "uia" else ""
            )
            cur_matches = (
                core.resolve_project_paths_locally(cur_project) if cur_project else []
            )
            cur_path = cur_matches[0] if len(cur_matches) == 1 else ""
            return outcome.done(
                "antigravity",
                op="status",
                target=target,
                installed=bool(exe),
                running=True,
                driver_mode=snap.mode,
                interactable_controls=snap.interactable_count,
                ancestor=win.is_ancestor,
                current_project=(
                    outcome.untrusted("antigravity_project", cur_project) if cur_project else None
                ),
                current_project_path=cur_path or None,
                current_model=(
                    outcome.untrusted("antigravity_model", cur_model) if cur_model else None
                ),
                window_title=outcome.untrusted("antigravity_window", win.title[:160]),
                verified=True,
            )

        if action == "open":
            return _spawn_worker(player, "open", lambda: _run_open(target))

        if action == "new_conversation":
            return _spawn_worker(player, "new_conversation", lambda: _run_new_conversation(target))

        if action == "go_back":
            return _spawn_worker(player, "go_back", lambda: _run_history_nav(target, direction="back"))

        if action == "go_forward":
            return _spawn_worker(
                player, "go_forward", lambda: _run_history_nav(target, direction="forward")
            )

        if action == "switch_conversation":
            query = _clean_short(params.get("conversation"), _MAX_LABEL_LEN)
            return _spawn_worker(
                player, "switch_conversation", lambda: _run_switch_conversation(target, query)
            )

        if action == "open_terminal":
            return _spawn_worker(player, "open_terminal", lambda: _run_open_terminal(target))

        if action == "verify_project_path":
            expected = _clean_short(params.get("project"), _MAX_LABEL_LEN)
            raw_force = params.get("verify_in_terminal", False)
            force_terminal = (
                raw_force
                if isinstance(raw_force, bool)
                else str(raw_force).strip().lower() in ("1", "true", "yes")
            )
            if not force_terminal:
                # Fast synchronous Tier 1 path: answers in milliseconds with NO terminal/async hop!
                lookup_name = expected
                active_name = ""
                wins = core.find_windows(target)
                if wins:
                    active_name = core.read_current_project_label(wins[0].hwnd, wins[0].exe)
                if not lookup_name:
                    lookup_name = active_name
                if lookup_name:
                    is_active = bool(
                        active_name and appidentity.fold(active_name) == appidentity.fold(lookup_name)
                    )
                    fast = _fast_resolve_project_path_outcome(
                        target, lookup_name, is_explicit_query=bool(expected and not is_active)
                    )
                    if fast is not None:
                        res_fast, note_fast = fast
                        _log_ui(player, f"Antigravity: {note_fast}")
                        return res_fast
            return _spawn_worker(
                player,
                "verify_project_path",
                lambda: _run_verify_project_path(
                    target, expected, verify_in_terminal=force_terminal
                ),
            )

        if action == "start_voice_prompt":
            if ag_voice.is_active():
                asst = _get_assistant_name()
                return outcome.ask(
                    "antigravity",
                    f"Antigravity voice recording is already active. Say \"that's all {asst}\" when finished.",
                    op=action,
                    target=target,
                )
            # Run silently so Jarvis never speaks into Antigravity's open mic.
            res, _note = _run_start_voice_prompt(target, "verbatim", player)
            return res

        if action == "finish_voice_prompt":
            return finish_voice_prompt_async(player)

        if action == "cancel_voice_prompt":
            return cancel_voice_prompt_async(player)

        if action == "draft_prompt":
            goal = str(params.get("prompt_goal") or "").strip()
            if not goal:
                return outcome.failed("antigravity", "prompt_goal is required for draft_prompt", op=action)
            if len(goal) > _MAX_GOAL_LEN:
                return outcome.failed("antigravity", "prompt_goal exceeds 4000 characters", op=action)
            mode = ag_prompt.normalize_mode(params.get("prompt_mode"))
            return _spawn_worker(
                player,
                "draft_prompt",
                lambda: _run_draft_prompt(target, goal, mode, player),
            )

        if action == "submit_prompt":
            label = "Antigravity App" if target == "app" else "Antigravity IDE"
            pending = ag_voice.arm_pending_submit(target)
            _log_ui(
                player,
                f"Antigravity: awaiting voice confirmation to submit prompt in {label}.",
            )
            return outcome.ask(
                "antigravity",
                f"Ask the user in one short sentence in their own language whether to send the drafted prompt in {label} now. Do NOT press Enter or call submit_prompt again — Python will send it only when the user clearly says yes/send it.",
                op=action,
                target=target,
                voice_confirm_gen=pending.generation,
            )

        if action == "switch_project":
            project = _clean_short(params.get("project"), _MAX_LABEL_LEN)
            res, note = _run_switch_project(target, project)
            _log_ui(player, f"Antigravity: {note}")
            return res

        if action == "create_project":
            project = _clean_short(params.get("project"), _MAX_LABEL_LEN)
            raw_parent = str(params.get("parent_dir") or "").strip()
            resolved_parent = ""
            if raw_parent:
                p_ok, p_err = core.validate_parent_dir(raw_parent)
                if p_ok is None:
                    return outcome.failed("antigravity", p_err, op=action)
                resolved_parent = str(p_ok)
            else:
                default_dir = core.default_projects_dir()
                resolved_parent = str(default_dir) if default_dir is not None else ""

            if project:
                v_name, n_err = core.validate_project_folder_name(project)
                if v_name is None:
                    return outcome.failed("antigravity", n_err, op=action)
                project = v_name

            pending = ag_voice.arm_pending_project_create(
                target, project_name=project, parent_dir=resolved_parent
            )
            _log_ui(
                player,
                "Antigravity: awaiting voice confirmation to create project.",
            )
            if project and resolved_parent:
                ask_msg = (
                    f"Ask the user out loud: \"Can I create new project folder '{project}' "
                    f"inside '{resolved_parent}' and select it in Antigravity? (Or tell me "
                    "another folder if you prefer.)\" Do NOT call create_project again or "
                    "use file_controller — Python will run it only when they clearly say yes."
                )
            elif project:
                ask_msg = (
                    f"Ask the user out loud where to create '{project}' and whether to open "
                    "Antigravity's Create Project dialog on This Computer. Do NOT default to "
                    "Desktop or use file_controller."
                )
            else:
                where_hint = (
                    f"inside '{resolved_parent}' (default PROJECT folder) or somewhere else"
                    if resolved_parent
                    else "and which parent folder to use"
                )
                ask_msg = (
                    f"Ask the user out loud: \"Can I create a new project in Antigravity? "
                    f"What name would you like for the folder, and should I create it {where_hint}?\" "
                    "Do NOT use file_controller or create anything on the Desktop."
                )
            return outcome.ask(
                "antigravity",
                ask_msg,
                op=action,
                target=target,
                default_parent=resolved_parent or None,
                project_create_gen=pending.generation,
            )

        if action == "switch_git_branch":
            branch = _clean_short(params.get("branch"), 120)
            if not branch or branch.startswith("-"):
                return outcome.failed("antigravity", "a valid Git branch name is required", op=action)
            repo_path = str(params.get("repo_path") or "").strip()
            if repo_path:
                valid, why = ag_git.validate_branch_name(repo_path, branch)
                if not valid:
                    return outcome.failed("antigravity", why, op=action)
                status = ag_git.inspect_repo(repo_path)
                if not status.ok:
                    return outcome.failed("antigravity", status.error, op=action)
                if branch not in status.branches:
                    return outcome.failed(
                        "antigravity",
                        f"local branch '{branch}' was not found",
                        op=action,
                    )
                if status.current_branch == branch:
                    return outcome.done(
                        "antigravity", op=action, branch=branch, already_active=True, verified=True
                    )
                resolved_repo = status.path
                if status.dirty:
                    return _gate_with_confirm(
                        "antigravity_git_switch",
                        f"Switch dirty Git branch to {branch}",
                        f"Repository '{resolved_repo}' has {status.changed_count} uncommitted "
                        f"change(s) on '{status.current_branch or 'HEAD'}'. Switch to '{branch}'?",
                        lambda: _confirm_dirty_git_switch(resolved_repo, branch),
                        player,
                    )
                return _gate_with_confirm(
                    "antigravity_git_switch",
                    f"Switch Git branch to {branch}",
                    f"Switch repository '{resolved_repo}' from "
                    f"'{status.current_branch or 'HEAD'}' to '{branch}'? "
                    "(Working tree is currently clean; hooks and fsmonitor are disabled.)",
                    lambda: _confirm_clean_git_switch(resolved_repo, branch),
                    player,
                )

            # Without repo_path we cannot verify clean working tree -> confirm first.
            return _gate_with_confirm(
                "antigravity_ui_branch",
                f"Switch Git branch in Antigravity to {branch}",
                "No repo_path was provided, so uncommitted changes cannot be checked automatically. "
                f"Open branch picker in Antigravity for '{branch}'?",
                lambda: _run_ui_branch_switch_confirmed(target, branch),
                player,
            )

        if action == "fork_conversation":
            return _gate_with_confirm(
                "antigravity_fork",
                "Fork Antigravity conversation",
                "Open the fork/branch conversation command inside Antigravity?",
                lambda: _run_fork_confirmed(target),
                player,
            )

        if action == "switch_environment":
            env = _clean_short(params.get("environment"), 100)
            if not env:
                return outcome.failed("antigravity", "environment name is required", op=action)

            def _switch_env_runner() -> tuple[str, str]:
                return _run_picker_selection(
                    target,
                    op="switch_environment",
                    shortcut_key="environment_selector",
                    uia_names=("environment", "execution environment", "worktree"),
                    option_desc=(
                        f"the execution environment option matching '{env}' in the open selector menu"
                    ),
                    display_label=env,
                )

            if env.lower() in _SAFE_ENVIRONMENTS:
                return _spawn_worker(player, "switch_environment", _switch_env_runner)
            return _gate_with_confirm(
                "antigravity_env",
                f"Switch Antigravity environment to {env}",
                f"Switching to '{env}' may leave local/sandbox restrictions or connect remotely.",
                _switch_env_runner,
                player,
            )

        if action == "set_model":
            model = _clean_short(params.get("model"), 100)
            if not model:
                return _ask_which_model(target)
            effort_raw = params.get("thinking_effort")
            effort = _normalize_effort(effort_raw) if effort_raw else None
            if effort_raw and effort is None:
                return outcome.failed("antigravity", "unsupported thinking_effort value", op=action)
            desc = f"the model option matching '{model}' in the open model selector"
            effort_desc = (
                f"the thinking effort level '{effort}' in the open model selector"
                if effort
                else ""
            )
            return _spawn_worker(
                player,
                "set_model",
                lambda: _run_picker_selection(
                    target,
                    op="set_model",
                    shortcut_key="model_selector",
                    uia_names=(core.MODEL_BUTTON_PREFIX, "select model"),
                    option_desc=desc,
                    display_label=model,
                    secondary_label=effort or "",
                    secondary_desc=effort_desc,
                    forbidden_labels=core.PAID_OR_UPGRADE_MARKERS,
                    verify_model_change=True,
                ),
            )

        if action == "set_thinking_effort":
            effort = _normalize_effort(params.get("thinking_effort"))
            if effort is None:
                return outcome.failed(
                    "antigravity",
                    "thinking_effort must be one of: none, low, medium, high, xhigh, max",
                    op=action,
                )
            return _spawn_worker(
                player,
                "set_thinking_effort",
                lambda: _run_picker_selection(
                    target,
                    op="set_thinking_effort",
                    shortcut_key="model_selector",
                    uia_names=(core.MODEL_BUTTON_PREFIX, "select model"),
                    option_desc=f"the thinking effort level '{effort}' in the open model selector",
                    display_label=effort,
                    forbidden_labels=core.PAID_OR_UPGRADE_MARKERS,
                    verify_model_change=True,
                ),
            )

        if action == "run_terminal_command":
            cmd = _clean_short(params.get("command"), _MAX_CMD_LEN)
            if not cmd:
                return outcome.failed("antigravity", "command is required", op=action)
            return _gate_with_confirm(
                "antigravity_cmd",
                "Run command in Antigravity terminal",
                f"Command to paste and execute:\n{cmd}",
                lambda: _run_terminal_command_confirmed(target, cmd),
                player,
            )

        if action == "launch_with_accessibility":
            label = "Antigravity App" if target == "app" else "Antigravity IDE"
            return _gate_with_confirm(
                "antigravity_a11y_relaunch",
                f"Relaunch {label} with UIA accessibility",
                f"Politely close {label} (WM_CLOSE, never force-kill) and relaunch with "
                "--force-renderer-accessibility so Jarvis can read real UI buttons and inputs.",
                lambda: _confirm_a11y_relaunch(target),
                player,
            )

        return outcome.failed("antigravity", "unhandled action", op=action)
    except Exception as exc:
        _LOG.warning(f"Antigravity plugin error ({type(exc).__name__})")
        return outcome.failed("antigravity", "unexpected plugin error")
