"""Regression coverage for routing and invalidating spoken confirmations."""

from unittest.mock import MagicMock

import pytest

from core import file_confirm, voice_confirm
from plugins import _antigravity_core as ag_core
from plugins import _antigravity_prompt as ag_prompt
from plugins import _antigravity_voice as ag_voice
from plugins import antigravity
from providers.base import Msg


@pytest.fixture(autouse=True)
def _clean_voice_state():
    voice_confirm.clear()
    ag_voice.cancel()
    yield
    voice_confirm.clear()
    ag_voice.cancel()


def test_latest_request_owns_confirmation_and_cannot_inherit_partial_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from actions import file_controller
    from main import JarvisLive

    submit_action = MagicMock()
    project_action = MagicMock()
    file_action = MagicMock()
    monkeypatch.setattr(antigravity, "execute_confirmed_submit_async", submit_action)
    monkeypatch.setattr(antigravity, "execute_confirmed_project_create_async", project_action)
    monkeypatch.setattr(file_controller, "execute_confirmed_file_op_async", file_action)
    host = JarvisLive.__new__(JarvisLive)
    host.ui = MagicMock()

    submit = ag_voice.arm_pending_submit("app")
    utterance = voice_confirm.Utterance()
    assert utterance.feed("yes", finished=False, enabled=True) == (None, "")

    project = ag_voice.arm_pending_project_create("app", project_name="demo")
    assert ag_voice.claim_pending_submit(submit.generation) is None
    assert utterance.feed("", finished=True, enabled=True)[0] is None
    request, reply = utterance.feed("yes", finished=True, enabled=True)
    assert request is project
    JarvisLive._handle_voice_confirmation(host, request, reply)
    project_action.assert_called_once_with(host.ui, expected_gen=project.generation)
    submit_action.assert_not_called()
    file_action.assert_not_called()

    file = file_confirm.arm_pending("delete", "demo.txt")
    assert file is not None
    assert ag_voice.claim_pending_project_create(project.generation) is None
    assert utterance.feed("yes", finished=False, enabled=True) == (None, "")
    assert utterance.feed("don't delete it", finished=False, enabled=True) == (None, "")
    request, reply = utterance.feed("", finished=True, enabled=True)
    assert request is file
    JarvisLive._handle_voice_confirmation(host, request, reply)
    file_action.assert_not_called()

    content = Msg.heard("yes").server_content
    assert content is not None and content.input_transcription is not None
    transcription = content.input_transcription
    assert utterance.feed(transcription.text, finished=transcription.finished, enabled=True) == (
        file,
        "yes",
    )
    JarvisLive._handle_voice_confirmation(host, file, "yes")
    file_action.assert_called_once_with(host.ui, expected_gen=file.generation)
    assert file_confirm.claim_pending(file.generation) is file


def test_receiver_waits_for_live_transcription_end(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from google.genai import types

    from actions import file_controller
    from main import JarvisLive

    host = JarvisLive.__new__(JarvisLive)
    host.ui = MagicMock()
    monkeypatch.setattr(host, "_clear_stall", MagicMock())
    action = MagicMock()
    monkeypatch.setattr(file_controller, "execute_confirmed_file_op_async", action)
    request = file_confirm.arm_pending("delete", "demo.txt")
    assert request is not None

    def live(text: str, finished: bool) -> types.LiveServerMessage:
        return types.LiveServerMessage(
            server_content=types.LiveServerContent(
                input_transcription=types.Transcription(text=text, finished=finished)
            )
        )

    async def receive():
        yield live("yes", False)
        action.assert_not_called()
        yield live("don't delete it", True)
        action.assert_not_called()
        yield live("yes", False)
        action.assert_not_called()
        yield live("", True)
        action.assert_called_once_with(host.ui, expected_gen=request.generation)
        raise asyncio.CancelledError

    host.session = SimpleNamespace(receive=receive)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(host._receive_audio())


def test_cancel_reports_pending_while_finish_owns_unstopped_mic() -> None:
    session = ag_voice.begin("app", 34, "Antigravity.exe")
    assert session is not None
    claimed = ag_voice.claim_finish(expected_gen=session.generation)
    assert claimed is not None

    assert ag_voice.claim_cancel(expected_gen=session.generation) is False
    assert ag_voice.is_active()

    ag_voice.release_session(expected_gen=session.generation)


@pytest.mark.parametrize("cancel_at", ["refine", "paste"])
def test_lifecycle_cancel_invalidates_finish_effects(monkeypatch, cancel_at: str) -> None:
    win = ag_core.AntigravityWindow(
        target="app",
        pid=12,
        hwnd=34,
        exe="Antigravity.exe",
        title="Demo",
        rect=(0, 0, 100, 100),
    )
    session = ag_voice.begin("app", win.hwnd, win.exe)
    assert session is not None
    player = MagicMock()
    toggle = MagicMock(return_value=(True, "stopped"))
    monkeypatch.setattr(ag_core, "find_windows", lambda _target: [win])
    monkeypatch.setattr(ag_core, "focus_and_verify", lambda _win: True)
    monkeypatch.setattr(ag_core, "toggle_record_audio", toggle)
    monkeypatch.setattr(ag_core, "read_composer_text_safely", lambda *_: (True, "Dictation", "uia"))
    monkeypatch.setattr(antigravity, "_VOICE_SETTLE_S", 0)

    def refine(*_args, **_kwargs):
        if cancel_at == "refine":
            # The native mic is already stopped before refinement begins, so
            # lifecycle cancellation succeeds immediately and invalidates paste/submit.
            assert antigravity.stop_voice_prompt_for_lifecycle()
        return ag_prompt.PromptDraft(text="Draft", mode="detailed", used_fallback=False)

    def paste(*_args):
        assert cancel_at == "paste"
        # The native mic is already stopped before paste begins, so lifecycle
        # cancellation succeeds immediately and prevents arming submit afterward.
        assert antigravity.stop_voice_prompt_for_lifecycle()
        return True, "clipboard"

    paste_mock = MagicMock(side_effect=paste)
    monkeypatch.setattr(ag_prompt, "build_prompt_draft", refine)
    monkeypatch.setattr(ag_core, "replace_composer_text_safely", paste_mock)

    result, _ = antigravity._run_finish_voice_prompt(
        player, expected_gen=session.generation, offer_submit=True
    )

    assert "already_finished=true" in result
    toggle.assert_called_once_with(win.hwnd, win.exe, "app", expect_recording=True)
    assert paste_mock.call_count == (1 if cancel_at == "paste" else 0)
    assert not ag_voice.is_active()
    assert not ag_voice.is_submit_pending()
    player.request_say.assert_not_called()


def test_expired_voice_session_retains_ownership_and_schedules_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduled: list[int] = []
    monkeypatch.setattr(ag_voice, "_expiry_cleanup_cb", scheduled.append)

    session = ag_voice.begin("app", 34, "Antigravity.exe", max_duration_s=10.0)
    assert session is not None
    # Force session past its maximum recording duration without stopping the mic.
    with ag_voice._lock:
        assert ag_voice._active is not None
        ag_voice._active = ag_voice.replace(
            ag_voice._active, started_at=ag_voice.time.monotonic() - 20.0
        )

    # Session stays active (keeping mute & ownership) and schedules cleanup once.
    assert ag_voice.is_active() is True
    assert ag_voice.active_session() is not None
    assert scheduled == [session.generation]
    # Cannot begin a new recording over the still-unstopped mic.
    assert ag_voice.begin("app", 34, "Antigravity.exe") is None

    # Failed cleanup keeps ownership with retry backoff instead of spamming threads.
    claimed = ag_voice.claim_cancel(expected_gen=session.generation)
    assert isinstance(claimed, ag_voice.VoiceSession)
    assert ag_voice.restore_finishing_session(session.generation) is True
    assert ag_voice.is_active() is True
    assert scheduled == [session.generation]

    # Once cooldown passes, cleanup is scheduled again for the same generation.
    with ag_voice._lock:
        assert ag_voice._active is not None
        ag_voice._active = ag_voice.replace(ag_voice._active, expiry_retry_at=0.0)
    assert ag_voice.is_active() is True
    assert scheduled == [session.generation, session.generation]

    # Confirmed stop releases the session.
    assert ag_voice.release_session(expected_gen=session.generation) is not None
    assert ag_voice.is_active() is False
