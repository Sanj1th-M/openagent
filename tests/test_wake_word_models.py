from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from core import wake_word


def _populate_onnx_models(directory: Path, *, include_wake: bool = True) -> dict[str, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    files: dict[str, Path] = {}
    if include_wake:
        wake_p = directory / "hey_jarvis_v0.1.onnx"
        wake_p.write_bytes(b"fake-onnx-wake")
        files["wake"] = wake_p
    mel_p = directory / "melspectrogram.onnx"
    mel_p.write_bytes(b"fake-onnx-mel")
    files["melspectrogram"] = mel_p
    emb_p = directory / "embedding_model.onnx"
    emb_p.write_bytes(b"fake-onnx-emb")
    files["embedding"] = emb_p
    return files


def test_resolve_model_paths_from_package_and_different_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg_dir = tmp_path / "site-packages" / "openwakeword"
    models_dir = pkg_dir / "resources" / "models"
    expected = _populate_onnx_models(models_dir)
    pkg_init = pkg_dir / "__init__.py"
    pkg_init.write_text("", encoding="utf-8")

    unrelated_cwd = tmp_path / "some other cwd"
    unrelated_cwd.mkdir()
    monkeypatch.chdir(unrelated_cwd)
    monkeypatch.delenv(wake_word.MODELS_DIR_ENV, raising=False)

    fake_oww = SimpleNamespace(__file__=str(pkg_init))
    with patch.dict(sys.modules, {"openwakeword": fake_oww}):
        resolved = wake_word.resolve_model_paths(project_root=tmp_path / "proj")
    assert resolved["models_dir"] == models_dir
    assert resolved["wake"] == expected["wake"]
    assert resolved["melspectrogram"] == expected["melspectrogram"]
    assert resolved["embedding"] == expected["embedding"]


def test_resolve_model_paths_falls_back_to_project_models_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg_dir = tmp_path / "site-packages" / "openwakeword"
    pkg_dir.mkdir(parents=True)
    pkg_init = pkg_dir / "__init__.py"
    pkg_init.write_text("", encoding="utf-8")

    project_root = tmp_path / "project"
    proj_models = project_root / ".models" / "openwakeword"
    expected = _populate_onnx_models(proj_models)

    monkeypatch.delenv(wake_word.MODELS_DIR_ENV, raising=False)
    fake_oww = SimpleNamespace(__file__=str(pkg_init))
    with patch.dict(sys.modules, {"openwakeword": fake_oww}):
        resolved = wake_word.resolve_model_paths(project_root=project_root)
    assert resolved["models_dir"] == proj_models
    assert resolved["wake"] == expected["wake"]


def test_is_ready_rejects_tflite_only_empty_files_and_missing_onnxruntime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg_dir = tmp_path / "site-packages" / "openwakeword"
    models_dir = pkg_dir / "resources" / "models"
    models_dir.mkdir(parents=True)
    pkg_init = pkg_dir / "__init__.py"
    pkg_init.write_text("", encoding="utf-8")

    # 1. tflite-only models must NOT report ready because WakeWordDetector uses onnx.
    (models_dir / "hey_jarvis_v0.1.tflite").write_bytes(b"tflite")
    (models_dir / "melspectrogram.tflite").write_bytes(b"tflite")
    (models_dir / "embedding_model.tflite").write_bytes(b"tflite")

    monkeypatch.setenv(wake_word.MODELS_DIR_ENV, str(models_dir))
    fake_oww = SimpleNamespace(__file__=str(pkg_init))
    real_find_spec = importlib.util.find_spec

    def _fake_find_spec(name: str, package: str | None = None) -> object:
        if name in ("openwakeword", "onnxruntime"):
            return object()
        return real_find_spec(name, package)

    with (
        patch.dict(sys.modules, {"openwakeword": fake_oww}),
        patch.object(wake_word.importlib.util, "find_spec", side_effect=_fake_find_spec),
    ):
        assert wake_word.is_ready() is False

        # 2. Zero-byte ONNX files must also fail validation.
        (models_dir / "hey_jarvis_v0.1.onnx").write_bytes(b"")
        (models_dir / "melspectrogram.onnx").write_bytes(b"ok")
        (models_dir / "embedding_model.onnx").write_bytes(b"ok")
        assert wake_word.is_ready() is False

        # 3. Non-empty ONNX files -> ready.
        (models_dir / "hey_jarvis_v0.1.onnx").write_bytes(b"onnx-ok")
        assert wake_word.is_ready() is True

    # 4. Missing onnxruntime -> not ready even when files exist.
    def _no_ort_find_spec(name: str, package: str | None = None) -> object:
        if name == "openwakeword":
            return object()
        if name == "onnxruntime":
            return None
        return real_find_spec(name, package)

    with (
        patch.dict(sys.modules, {"openwakeword": fake_oww}),
        patch.object(wake_word.importlib.util, "find_spec", side_effect=_no_ort_find_spec),
    ):
        assert wake_word.is_ready() is False
        status = wake_word.get_model_status()
        assert status["ready"] is False
        assert status["onnxruntime"] is False


def test_invalid_explicit_models_dir_does_not_silently_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Even if a valid directory exists at package path, an invalid explicit dir must fail loudly.
    pkg_dir = tmp_path / "pkg" / "openwakeword"
    _populate_onnx_models(pkg_dir / "resources" / "models")
    pkg_init = pkg_dir / "__init__.py"
    pkg_init.write_text("", encoding="utf-8")

    bad_dir = tmp_path / "missing-models-dir"
    monkeypatch.setenv(wake_word.MODELS_DIR_ENV, str(bad_dir))
    with patch.dict(sys.modules, {"openwakeword": SimpleNamespace(__file__=str(pkg_init))}):
        with pytest.raises(FileNotFoundError) as exc_info:
            wake_word.resolve_model_paths()
        assert str(bad_dir) in str(exc_info.value)


def test_detector_start_handles_missing_and_corrupt_models_and_skips_redundant_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_dir = tmp_path / "broken_models"
    bad_dir.mkdir()
    logs: list[str] = []
    notices: list[str] = []

    class _NeverCalledModel:
        def __init__(self, **_kw: object) -> None:
            raise AssertionError("Model should not be constructed when files are missing")

    fake_oww = SimpleNamespace(__file__=str(tmp_path / "oww" / "__init__.py"))
    fake_mod = SimpleNamespace(Model=_NeverCalledModel)
    with patch.dict(sys.modules, {"openwakeword": fake_oww, "openwakeword.model": fake_mod}):
        det = wake_word.WakeWordDetector(
            on_detect=lambda: None,
            logger=logs.append,
            notify=notices.append,
            models_dir=bad_dir,
        )
        assert det.start() is False
        assert det.ready is False
    assert any("could not load model" in m.lower() for m in logs)
    assert notices

    # Valid model directory on disk, but Model(...) raises during ONNX load.
    good_dir = tmp_path / "good_models"
    _populate_onnx_models(good_dir)
    seen_kwargs: list[dict[str, object]] = []

    class _FailingLoadModel:
        def __init__(self, **kw: object) -> None:
            seen_kwargs.append(kw)
            raise RuntimeError("corrupt onnx protobuf")

    with patch.dict(
        sys.modules,
        {"openwakeword": fake_oww, "openwakeword.model": SimpleNamespace(Model=_FailingLoadModel)},
    ):
        det2 = wake_word.WakeWordDetector(
            on_detect=lambda: None,
            logger=logs.append,
            notify=notices.append,
            models_dir=good_dir,
        )
        assert det2.start() is False
        assert det2.ready is False
    assert len(seen_kwargs) == 1
    assert seen_kwargs[0]["inference_framework"] == "onnx"
    assert seen_kwargs[0]["melspec_model_path"] == str(good_dir / "melspectrogram.onnx")
    assert seen_kwargs[0]["embedding_model_path"] == str(good_dir / "embedding_model.onnx")

    # install_and_download does not re-download when already ready.
    monkeypatch.setattr(wake_word, "is_ready", lambda: True)
    dl_calls: list[object] = []
    fake_utils = SimpleNamespace(download_models=lambda *a: dl_calls.append(a))
    with patch.dict(sys.modules, {"openwakeword.utils": fake_utils}):
        ok, msg = wake_word.install_and_download(logger=logs.append)
    assert ok is True
    assert "ready" in msg.lower()
    assert dl_calls == []


def test_real_installed_wake_word_model_locates_and_loads_from_any_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not wake_word.is_ready():
        pytest.skip("openwakeword / onnxruntime / models not installed in this environment")

    monkeypatch.chdir(tmp_path)
    resolved = wake_word.resolve_model_paths()
    assert resolved["wake"].is_file() and resolved["wake"].stat().st_size > 0
    assert resolved["melspectrogram"].is_file() and resolved["melspectrogram"].stat().st_size > 0
    assert resolved["embedding"].is_file() and resolved["embedding"].stat().st_size > 0

    det = wake_word.WakeWordDetector(on_detect=lambda: None, logger=lambda _m: None)
    assert det.start() is True
    try:
        assert det.ready is True
        det.feed(np.zeros(1280, dtype=np.int16))
        time.sleep(0.1)
    finally:
        det.stop()
    assert det.ready is False
