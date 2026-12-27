"""Security and permission-gate tests for actions/file_controller.py and core/file_confirm.py."""

from __future__ import annotations

import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from actions import file_controller as fc
from core import file_confirm


@pytest.fixture(autouse=True)
def _isolate_file_confirm() -> Iterator[None]:
    file_confirm.clear_pending()
    yield
    file_confirm.clear_pending()


def _patch_safe_root(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    monkeypatch.setattr(fc, "_SAFE_ROOTS", [root])
    monkeypatch.setattr(fc.Path, "home", classmethod(lambda _cls: root))


def test_mutating_actions_refuse_missing_path_instead_of_desktop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = tmp_path / "PROJECT"
    proj.mkdir()
    _patch_safe_root(monkeypatch, tmp_path)

    for action in ("create_folder", "create_file", "write", "delete", "move", "copy", "rename"):
        res = fc.file_controller({"action": action, "name": "demo"})
        assert res.startswith("status=ask "), f"Expected ask for {action}, got: {res}"
        assert "desktop" in res.lower()
        assert "antigravity" in res.lower()
        if action == "create_folder":
            assert str(proj.resolve()) in res
        assert not file_confirm.is_pending()


def test_create_folder_requires_voice_permission_and_never_touches_disk_until_confirmed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_safe_root(monkeypatch, tmp_path)
    target = tmp_path / "projects" / "alpha"

    res = fc.file_controller({"action": "create_folder", "path": str(target)})
    assert res.startswith("status=ask ")
    assert str(target.resolve()) in res
    assert not target.exists()
    assert file_confirm.is_pending()

    # Negation cancels cleanly without touching disk.
    verdict, _gen = file_confirm.evaluate_chunk("no, cancel it")
    assert verdict == "cancel"
    file_confirm.clear_pending()
    assert not target.exists()

    # Re-arm and confirm executes exact approved operation.
    res2 = fc.file_controller({"action": "create_folder", "path": str(target)})
    assert res2.startswith("status=ask ")
    verdict2, gen2 = file_confirm.evaluate_chunk("yeahh go ahead")
    assert verdict2 == "confirm"

    # Wrong generation fails closed.
    assert file_confirm.claim_pending(expected_gen=gen2 + 1) is None
    assert file_confirm.is_pending()

    pending = file_confirm.claim_pending(expected_gen=gen2)
    assert pending is not None
    exec_msg = fc._run_confirmed_file_op(pending)
    assert exec_msg.startswith("Folder created:")
    assert target.is_dir()


def test_create_write_and_delete_all_gated_and_safe_path_enforced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    _patch_safe_root(monkeypatch, home)

    # Outside safe root fails closed before arming confirmation.
    denied = fc.file_controller({"action": "create_file", "path": str(outside / "evil.txt")})
    assert denied.startswith("Access denied:")
    assert not file_confirm.is_pending()

    # create_file gated
    f_path = home / "note.txt"
    r_create = fc.file_controller(
        {"action": "create_file", "path": str(f_path), "content": "hello"}
    )
    assert r_create.startswith("status=ask ")
    assert not f_path.exists()
    p = file_confirm.claim_pending()
    assert p is not None
    assert fc._run_confirmed_file_op(p).startswith("File created:")
    assert f_path.read_text(encoding="utf-8") == "hello"

    # write (edit) gated
    r_write = fc.file_controller(
        {"action": "write", "path": str(f_path), "content": " world", "append": True}
    )
    assert r_write.startswith("status=ask ")
    assert f_path.read_text(encoding="utf-8") == "hello"
    p_write = file_confirm.claim_pending()
    assert p_write is not None
    assert "Appended to:" in fc._run_confirmed_file_op(p_write)
    assert f_path.read_text(encoding="utf-8") == "hello world"

    # delete on protected dir fails closed before arming
    desktop = home / "Desktop"
    desktop.mkdir()
    r_prot = fc.file_controller({"action": "delete", "path": str(desktop)})
    assert r_prot.startswith("Protected directory")
    assert not file_confirm.is_pending()

    # delete on normal file arms confirmation
    r_del = fc.file_controller({"action": "delete", "path": str(f_path)})
    assert r_del.startswith("status=ask ")
    assert f_path.exists()


def test_file_confirm_expiry_and_reply_matching(tmp_path: Path) -> None:
    assert file_confirm.match_yes_no_reply("yes") == "confirm"
    assert file_confirm.match_yes_no_reply("okay do it") == "confirm"
    assert file_confirm.match_yes_no_reply("yeahh go ahead") == "confirm"
    assert file_confirm.match_yes_no_reply("അതെ") == "confirm"
    assert file_confirm.match_yes_no_reply("no") == "cancel"
    assert file_confirm.match_yes_no_reply("don't do it") == "cancel"
    assert file_confirm.match_yes_no_reply("stop") == "cancel"
    assert file_confirm.match_yes_no_reply("this is a much longer unrelated sentence") == "none"

    pending = file_confirm.arm_pending("create_folder", str(tmp_path / "demo"), timeout_s=5.0)
    assert pending is not None
    # Simulate expiry.
    from core import voice_confirm

    voice_confirm.arm(
        file_confirm.PendingFileOp(
            generation=pending.generation,
            action=pending.action,
            resolved_path=pending.resolved_path,
            expires_at=time.monotonic() - 1.0,
        )
    )
    assert not file_confirm.is_pending()
    assert file_confirm.claim_pending() is None


def test_new_file_operation_cannot_replace_existing_confirmation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_safe_root(monkeypatch, tmp_path)
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"

    first_result = fc.file_controller({"action": "create_file", "path": str(first)})
    assert first_result.startswith("status=ask ")
    verdict, generation = file_confirm.evaluate_chunk("yes")
    assert verdict == "confirm"

    second_result = fc.file_controller({"action": "create_file", "path": str(second)})
    assert "already awaiting permission" in second_result
    still_pending = file_confirm.claim_pending(expected_gen=generation)
    assert still_pending is not None
    assert still_pending.resolved_path == str(first.resolve())
    assert not first.exists()
    assert not second.exists()


def test_confirmed_file_op_refuses_target_replaced_after_arming(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_safe_root(monkeypatch, tmp_path)

    # 1. Existing file modified/replaced between ask and confirmation.
    target = tmp_path / "important.txt"
    target.write_text("original", encoding="utf-8")
    res_write = fc.file_controller(
        {"action": "write", "path": str(target), "content": "overwritten", "append": False}
    )
    assert res_write.startswith("status=ask ")
    pending_write = file_confirm.claim_pending()
    assert pending_write is not None
    target.write_text("updated-by-another-process", encoding="utf-8")
    out_write = fc._run_confirmed_file_op(pending_write)
    assert out_write.startswith("Aborted:")
    assert target.read_text(encoding="utf-8") == "updated-by-another-process"

    # 2. Existing file replaced with a different inode before delete.
    res_del = fc.file_controller({"action": "delete", "path": str(target)})
    assert res_del.startswith("status=ask ")
    pending_del = file_confirm.claim_pending()
    assert pending_del is not None
    replacement = tmp_path / "replacement.tmp"
    replacement.write_text("new-object", encoding="utf-8")
    replacement.replace(target)
    out_del = fc._run_confirmed_file_op(pending_del)
    assert out_del.startswith("Aborted:")
    assert target.read_text(encoding="utf-8") == "new-object"

    # 3. Missing path created before confirmed create_file.
    new_file = tmp_path / "fresh.txt"
    res_create = fc.file_controller(
        {"action": "create_file", "path": str(new_file), "content": "mine"}
    )
    assert res_create.startswith("status=ask ")
    pending_create = file_confirm.claim_pending()
    assert pending_create is not None
    new_file.write_text("planted", encoding="utf-8")
    out_create = fc._run_confirmed_file_op(pending_create)
    assert out_create.startswith("Aborted:")
    assert new_file.read_text(encoding="utf-8") == "planted"


def test_confirmed_file_op_refuses_symlink_planted_after_arming(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_safe_root(monkeypatch, tmp_path)
    real = tmp_path / "real.txt"
    real.write_text("keep", encoding="utf-8")
    link = tmp_path / "link.txt"

    res = fc.file_controller({"action": "create_file", "path": str(link), "content": "bad"})
    assert res.startswith("status=ask ")
    pending = file_confirm.claim_pending()
    assert pending is not None

    try:
        link.symlink_to(real)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation unavailable on this OS/privilege level")

    out = fc._run_confirmed_file_op(pending)
    assert out.startswith("Refused:")
    assert real.read_text(encoding="utf-8") == "keep"
