"""
Local wake-word detection for JARVIS ("Hey Jarvis").

Design goals:
  • ZERO cost when the feature is off — openwakeword is imported ONLY inside
    start()/install helpers, never at module load. If the user never enables
    wake word, none of this touches the app.
  • ZERO latency on the audio path — the microphone callback only ever does a
    cheap, non-blocking queue push (feed()); the actual model inference runs in
    this module's own background thread, so the real-time audio thread and the
    Gemini stream are never slowed.
  • Fully local & offline — audio fed here never leaves the machine; there is no
    network call except the one-time model download the user triggers from the UI.

openwakeword ships small ONNX models (a few MB each) and runs comfortably on a
CPU. The pretrained wake phrase used here is "Hey Jarvis".
"""
from __future__ import annotations

import importlib.util
import logging
import os
import queue
import subprocess
import threading
from pathlib import Path
from typing import Callable

from core import runtime_log

# Pretrained openwakeword model that listens for "Hey Jarvis".
WAKE_MODEL = "hey_jarvis"
# Score in [0,1]; above this counts as a detection. Tunable per environment.
DEFAULT_THRESHOLD = 0.3
# Mic frames arrive at 16 kHz int16; this is just the detector's input rate.
SAMPLE_RATE = 16000
# Environment variable for overriding the wake-word model directory.
MODELS_DIR_ENV = "OPENAGENT_WAKEWORD_MODELS_DIR"
_REQUIRED_FEATURE_MODELS = ("melspectrogram.onnx", "embedding_model.onnx")
_MAX_CONSECUTIVE_INFERENCE_ERRORS = 10


def _safe_nonempty_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _candidate_model_dirs(
    models_dir: str | Path | None = None,
    *,
    project_root: Path | None = None,
) -> tuple[list[Path], bool]:
    """Return `(candidate_dirs, explicit)` for wake-word model discovery.

    When `models_dir` or `OPENAGENT_WAKEWORD_MODELS_DIR` is explicitly supplied,
    discovery is restricted to that configured directory so missing files fail
    loudly instead of silently falling back to an unintended model set.
    """
    if models_dir is not None and str(models_dir).strip():
        return [Path(models_dir).expanduser()], True

    env_dir = os.environ.get(MODELS_DIR_ENV, "").strip()
    if env_dir:
        return [Path(env_dir).expanduser()], True

    dirs: list[Path] = []
    try:
        import sys

        oww_mod = sys.modules.get("openwakeword")
        pkg_file = getattr(oww_mod, "__file__", None) if oww_mod is not None else None
        if pkg_file:
            dirs.append(Path(pkg_file).resolve().parent / "resources" / "models")
        else:
            spec = importlib.util.find_spec("openwakeword")
            origin = getattr(spec, "origin", None) if spec is not None else None
            if origin and origin != "namespace":
                dirs.append(Path(origin).resolve().parent / "resources" / "models")
            elif spec is not None and getattr(spec, "submodule_search_locations", None):
                for loc in spec.submodule_search_locations:
                    dirs.append(Path(loc).resolve() / "resources" / "models")
    except Exception:
        pass

    root = runtime_log.get_project_root(project_root)
    dirs.append(root / ".models" / "openwakeword")
    dirs.append(root / ".models" / "openwakeword" / "v0.5.1")

    unique: list[Path] = []
    seen: set[str] = set()
    for d in dirs:
        key = os.path.normcase(os.path.abspath(str(d)))
        if key not in seen:
            seen.add(key)
            unique.append(d)
    return unique, False


def _inspect_model_dir(directory: Path) -> tuple[dict[str, Path], list[str]]:
    """Inspect *directory* for the required ONNX wake-word and feature models."""
    if not _safe_is_dir(directory):
        return {}, [f"directory not found: {directory}"]

    found: dict[str, Path] = {}
    missing: list[str] = []

    wake_matches = sorted(
        (p for p in directory.glob(f"{WAKE_MODEL}*.onnx") if _safe_nonempty_file(p)),
        key=lambda p: p.name,
    )
    if wake_matches:
        found["wake"] = wake_matches[0]
    else:
        missing.append(f"{WAKE_MODEL}*.onnx")

    melspec = directory / "melspectrogram.onnx"
    if _safe_nonempty_file(melspec):
        found["melspectrogram"] = melspec
    else:
        missing.append("melspectrogram.onnx")

    embedding = directory / "embedding_model.onnx"
    if _safe_nonempty_file(embedding):
        found["embedding"] = embedding
    else:
        missing.append("embedding_model.onnx")

    return found, missing


def resolve_model_paths(
    models_dir: str | Path | None = None,
    *,
    project_root: Path | None = None,
) -> dict[str, Path]:
    """Locate and validate all required ONNX wake-word model files on disk.

    Raises `FileNotFoundError` with an actionable message if the directory or
    any required `.onnx` file (`hey_jarvis*.onnx`, `melspectrogram.onnx`,
    `embedding_model.onnx`) is missing or empty.
    """
    candidates, explicit = _candidate_model_dirs(models_dir, project_root=project_root)
    if not candidates:
        raise FileNotFoundError(
            "No wake-word model directory could be resolved (openwakeword package path unavailable)."
        )

    errors: list[str] = []
    for cand in candidates:
        found, missing = _inspect_model_dir(cand)
        if not missing:
            return {
                "models_dir": cand,
                "wake": found["wake"],
                "melspectrogram": found["melspectrogram"],
                "embedding": found["embedding"],
            }
        errors.append(f"{cand} (missing: {', '.join(missing)})")
        if explicit:
            break

    raise FileNotFoundError(
        f"Required ONNX wake-word models for '{WAKE_MODEL}' are unavailable. "
        f"Checked: {'; '.join(errors)}. "
        "Launch with the project `.venv` or download models via Wake Word settings."
    )


def get_model_status(
    models_dir: str | Path | None = None,
    *,
    project_root: Path | None = None,
) -> dict[str, object]:
    """Return a diagnostic snapshot of wake-word package and model availability."""
    installed = is_installed()
    try:
        has_ort = importlib.util.find_spec("onnxruntime") is not None
    except Exception:
        has_ort = False

    if not installed:
        return {
            "installed": False,
            "onnxruntime": has_ort,
            "ready": False,
            "models_dir": None,
            "files": {},
            "error": "openwakeword package is not installed in this Python environment.",
        }

    try:
        resolved = resolve_model_paths(models_dir=models_dir, project_root=project_root)
        return {
            "installed": True,
            "onnxruntime": has_ort,
            "ready": has_ort,
            "models_dir": str(resolved["models_dir"]),
            "files": {
                "wake": str(resolved["wake"]),
                "melspectrogram": str(resolved["melspectrogram"]),
                "embedding": str(resolved["embedding"]),
            },
            "error": None if has_ort else "onnxruntime package is not installed.",
        }
    except FileNotFoundError as exc:
        return {
            "installed": True,
            "onnxruntime": has_ort,
            "ready": False,
            "models_dir": None,
            "files": {},
            "error": str(exc),
        }


def is_installed() -> bool:
    """True if the openwakeword package is importable (no model check)."""
    try:
        return importlib.util.find_spec("openwakeword") is not None
    except Exception:
        return False


def is_ready(models_dir: str | Path | None = None) -> bool:
    """True if openwakeword, onnxruntime, and all required ONNX models exist on disk.

    This is a cheap, DETERMINISTIC file-existence check. It deliberately does NOT
    construct a Model to probe readiness — doing that is slow and, worse, can clash
    with the detector's own Model when it's already running, which intermittently
    returned False and made the UI flicker to 'not downloaded'. Never raises.
    """
    if not is_installed():
        return False
    try:
        if importlib.util.find_spec("onnxruntime") is None:
            return False
        resolve_model_paths(models_dir=models_dir)
        return True
    except Exception:
        return False


def install_and_download(logger: Callable[[str], None] = print,
                         notify: Callable[[str], None] | None = None) -> tuple[bool, str]:
    """
    One-click setup for the UI button: pip-install openwakeword if missing, then
    download the wake model. Returns (ok, message). Never raises — every failure
    is reported through the returned message and the logger.
    """
    _tell = notify or (lambda _msg: None)
    try:
        if is_ready():
            logger("Wake word: models already installed and ready.")
            return True, "Wake word installed and ready."
        if not is_installed():
            logger("Wake word: installing openwakeword (one-time)…")
            _tell("Wake word: installing openwakeword (one-time)…")
            r = subprocess.run(
                [runtime_log.resolve_project_python(windowless=False), "-m", "pip", "install", "openwakeword"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            if r.returncode != 0:
                tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or [""]
                return False, f"pip install failed: {tail[0][:160]}"
        # Download the pretrained melspectrogram/embedding + wake models.
        logger("Wake word: downloading models…")
        _tell("Wake word: downloading models…")
        try:
            import openwakeword.utils as _u
            try:
                _u.download_models([WAKE_MODEL])
            except TypeError:
                _u.download_models()   # older signature downloads the default set
        except Exception as e:
            return False, f"model download failed: {e}"

        status = get_model_status()
        if not status["ready"]:
            err = status.get("error") or "the wake model could not be loaded."
            return False, f"installed, but {err}"
        logger("Wake word: ready.")
        return True, "Wake word installed and ready."
    except Exception as e:
        return False, f"setup error: {e}"


class WakeWordDetector:
    """
    Runs the wake model in a dedicated thread. The mic thread calls feed() with
    raw int16 frames; detections invoke on_detect() (called from this thread —
    the callback must marshal to whatever loop/UI it needs).
    """

    def __init__(self, on_detect: Callable[[], None],
                 threshold: float = DEFAULT_THRESHOLD,
                 logger: Callable[[str], None] = print,
                 notify: Callable[[str], None] | None = None,
                 models_dir: str | Path | None = None,
                 on_error: Callable[[], None] | None = None,
                 on_healthy: Callable[[], None] | None = None):
        self._on_detect = on_detect
        self._on_error = on_error
        self._on_healthy = on_healthy
        self._threshold = threshold
        self._logger    = logger
        # See PluginRegistry: `logger` is the console and gets everything,
        # `notify` is the activity log and gets only what the user must act on.
        self._notify    = notify or (lambda _msg: None)
        self._models_dir = models_dir
        self._queue: queue.Queue = queue.Queue(maxsize=50)
        self._thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._diag_lock = threading.Lock()
        self._worker_gen = 0
        self._stop_gen = 0
        self._reset_gen = 0
        self._running = False
        self._model = None
        self._ready = False
        self._reset_pending = False
        self._log = runtime_log.get_logger("wake_word")
        self._rate_log = runtime_log.RateLimitedLogger(self._log, interval_s=5.0)
        self._dropped_frames = 0
        self._feed_errors = 0
        self._logged_drops = 0
        self._logged_feed_errors = 0
        self._log.info(f"Detector initialized (model={WAKE_MODEL}, threshold={self._threshold:.3f})")

    def start(self) -> bool:
        """Load the model and spawn the inference thread. Returns True on success.
        Safe to call again — a no-op if already running. Never raises."""
        with self._state_lock:
            enter_stop_gen = self._stop_gen

        with self._start_lock:
            with self._state_lock:
                if self._stop_gen != enter_stop_gen:
                    self._log.debug("start() aborted before model load because stop() ran")
                    return False
                if self._running and self._thread is not None and self._thread.is_alive():
                    self._log.debug("start() called while detector already running")
                    return True
                prev = self._thread
                if prev is not None and prev.is_alive():
                    self._log.warning(
                        "Cannot start wake-word detector while previous worker is still exiting"
                    )
                    return False

            self._log.info(f"Starting wake-word detector (model={WAKE_MODEL})")
            try:
                import sys as _sys
                import types as _types

                _cvm_key = "openwakeword.custom_verifier_model"
                _cvm_stub = None
                if "openwakeword" not in _sys.modules and _cvm_key not in _sys.modules:
                    _cvm_stub = _types.ModuleType(_cvm_key)
                    setattr(_cvm_stub, "train_custom_verifier", None)
                    _sys.modules[_cvm_key] = _cvm_stub
                try:
                    import openwakeword
                    from openwakeword.model import Model
                finally:
                    if _cvm_stub is not None and _sys.modules.get(_cvm_key) is _cvm_stub:
                        _sys.modules.pop(_cvm_key, None)

                explicit_dir = (
                    self._models_dir is not None
                    or bool(os.environ.get(MODELS_DIR_ENV, "").strip())
                )
                has_pkg_file = bool(getattr(openwakeword, "__file__", None))
                if explicit_dir or has_pkg_file:
                    resolved = resolve_model_paths(models_dir=self._models_dir)
                    self._log.info(
                        f"Loading wake-word ONNX models from '{resolved['models_dir']}'"
                    )
                    model = Model(
                        wakeword_models=[str(resolved["wake"])],
                        inference_framework="onnx",
                        melspec_model_path=str(resolved["melspectrogram"]),
                        embedding_model_path=str(resolved["embedding"]),
                    )
                else:
                    model = Model(wakeword_models=[WAKE_MODEL], inference_framework="onnx")
            except Exception as e:
                err_msg = runtime_log.format_exception(e)
                self._logger(f"Wake word: could not load model — {err_msg}")
                self._notify("Wake word unavailable — use the WAKE NOW button.")
                self._log.exception_safe("Wake-word model load failed", e)
                return False

            with self._state_lock:
                if self._stop_gen != enter_stop_gen:
                    self._log.info("start() aborted after model load because stop() ran")
                    model = None
                    return False
                if self._running and self._thread is not None and self._thread.is_alive():
                    model = None
                    return True
                prev = self._thread
                if prev is not None and prev.is_alive():
                    self._log.warning(
                        "Cannot start wake-word detector while previous worker is still exiting"
                    )
                    model = None
                    return False
                self._drain()
                self._reset_pending = False
                self._reset_gen += 1
                self._worker_gen += 1
                worker_gen = self._worker_gen
                self._model = model
                self._running = True
                self._ready = True
                thread = threading.Thread(
                    target=self._loop, args=(worker_gen,), daemon=True, name="WakeWordThread"
                )
                self._thread = thread
                try:
                    thread.start()
                except Exception as e:
                    self._running = False
                    self._ready = False
                    self._model = None
                    if self._thread is thread:
                        self._thread = None
                    err_msg = runtime_log.format_exception(e)
                    self._logger(f"Wake word: could not start thread — {err_msg}")
                    self._notify("Wake word unavailable — use the WAKE NOW button.")
                    self._log.exception_safe("Wake-word thread start failed", e)
                    return False

        self._logger("Wake word: listening for 'Hey Jarvis'.")
        self._log.info(
            f"Detector started (model={WAKE_MODEL}, threshold={self._threshold:.3f}, "
            f"thread={thread.name})"
        )
        return True

    def stop(self) -> None:
        with self._state_lock:
            thread = self._thread
            alive = bool(thread and thread.is_alive())
            self._stop_gen += 1
            self._worker_gen += 1
            self._running = False
            self._ready = False
        self._log.info(
            f"Stopping wake-word detector (thread_alive={alive}, "
            f"dropped_frames={self._dropped_frames}, feed_errors={self._feed_errors})"
        )
        # Drain queued audio before pushing the sentinel so a full queue never
        # prevents the worker from waking and exiting promptly. Retry if feed()
        # slipped a frame in while transitioning _running -> False.
        for _ in range(3):
            self._drain()
            try:
                self._queue.put_nowait(None)
                break
            except queue.Full:
                continue
            except Exception:
                break
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=2.0)
        with self._state_lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
                self._model = None
        self._flush_feed_diagnostics()

    @property
    def ready(self) -> bool:
        with self._state_lock:
            return self._ready

    def reset(self) -> None:
        """Forget what was heard so far — call it when the assistant goes to sleep.
        Done on the detector's own thread, which is the only one that touches
        the model."""
        with self._state_lock:
            self._reset_gen += 1
            self._reset_pending = True
            if self._running:
                self._drain()

    def _reset_model(self, model=None) -> None:
        # The model keeps its recent audio features and scores. Left alone, one
        # "Hey Jarvis" fired a dozen times in a row (measured: 12), and audio
        # from before the assistant woke was still in there when it went back
        # to sleep — so it could wake again on words said minutes earlier.
        try:
            if model is None:
                with self._state_lock:
                    model = self._model
            if model is not None:
                model.reset()
        except Exception:
            pass

    def _flush_feed_diagnostics(self) -> None:
        """Emit aggregated feed() drop/error counters off the real-time audio callback."""
        with self._diag_lock:
            dropped = self._dropped_frames
            if dropped > self._logged_drops:
                self._logged_drops = dropped
                self._rate_log.record(
                    "queue_full",
                    logging.WARNING,
                    lambda sup, meta: (
                        f"Wake queue overflow: dropped_total={int(meta.get('total', 0))} "
                        f"(suppressed={sup})"
                    ),
                    total=dropped,
                )
            errs = self._feed_errors
            if errs > self._logged_feed_errors:
                self._logged_feed_errors = errs
                self._rate_log.record(
                    "feed_error",
                    logging.ERROR,
                    lambda sup, meta: (
                        f"Wake feed errors: total={int(meta.get('total', 0))} (suppressed={sup})"
                    ),
                    total=errs,
                )

    def feed(self, frame_int16) -> None:
        """Called from the mic callback (real-time thread). Must stay cheap and
        never block — the frame is copied and dropped if the queue is backed up."""
        if not self._running:
            return
        try:
            # frame_int16 is a numpy int16 array (possibly 2-D mono) — flatten to 1-D
            data = frame_int16[:, 0].copy() if getattr(frame_int16, "ndim", 1) > 1 else frame_int16.copy()
            reset_gen = self._reset_gen
            self._queue.put_nowait((reset_gen, data))
        except queue.Full:
            self._dropped_frames += 1
        except Exception:
            self._feed_errors += 1

    def _loop(self, worker_gen: int = 0) -> None:
        consecutive_errors = 0
        notify_error = False
        healthy_notified = False
        try:
            import numpy as np

            while self._running and self._worker_gen == worker_gen:
                try:
                    item = self._queue.get()
                    self._flush_feed_diagnostics()
                    if isinstance(item, tuple) and len(item) == 2:
                        frame_reset_gen, frame = item
                    else:
                        frame_reset_gen, frame = None, item
                    with self._state_lock:
                        model = self._model
                        worker_alive = (
                            self._running
                            and self._worker_gen == worker_gen
                            and model is not None
                        )
                        should_reset = self._reset_pending
                        self._reset_pending = False
                        reset_gen = self._reset_gen
                    if frame is None or not worker_alive:
                        break
                    if should_reset:
                        self._reset_model(model)
                    if frame_reset_gen is not None and frame_reset_gen != reset_gen:
                        continue
                    scores = model.predict(np.asarray(frame, dtype=np.int16))
                    consecutive_errors = 0
                    if not healthy_notified:
                        healthy_notified = True
                        if self._on_healthy is not None:
                            try:
                                self._on_healthy()
                            except Exception:
                                pass
                    score = 0.0
                    if isinstance(scores, dict):
                        # match the jarvis model regardless of exact key suffix
                        for k, v in scores.items():
                            if "jarvis" in k.lower():
                                score = max(score, float(v))
                        if score == 0.0 and scores:
                            score = max(float(v) for v in scores.values())
                    if score >= self._threshold:
                        with self._state_lock:
                            worker_alive = (
                                self._running
                                and self._worker_gen == worker_gen
                                and self._thread is threading.current_thread()
                            )
                            reset_current = self._reset_gen == reset_gen
                            if worker_alive and not reset_current:
                                self._reset_pending = False
                        if not worker_alive:
                            break
                        if not reset_current:
                            self._reset_model(model)
                            continue
                        self._log.info(
                            f"Wake word detected (model={WAKE_MODEL}, score={score:.4f}, "
                            f"threshold={self._threshold:.3f})"
                        )
                        # drain any backlog and clear the model, so one utterance is one wake
                        self._drain()
                        self._reset_model(model)
                        # stop(), replacement worker, or reset() may run while
                        # inference cleanup is running. Revalidate at dispatch
                        # time so a stale result cannot wake Jarvis.
                        with self._state_lock:
                            worker_alive = (
                                self._running
                                and self._worker_gen == worker_gen
                                and self._thread is threading.current_thread()
                            )
                            reset_current = self._reset_gen == reset_gen
                            if worker_alive and not reset_current:
                                self._reset_pending = False
                        if not worker_alive:
                            break
                        if not reset_current:
                            self._reset_model(model)
                            continue
                        try:
                            self._on_detect()
                        except Exception as e:
                            err_msg = runtime_log.format_exception(e)
                            self._logger(f"Wake word: on_detect error — {err_msg}")
                            self._log.exception_safe("Wake on_detect callback error", e)
                    elif score >= 0.15:
                        self._rate_log.record(
                            "threshold_reject",
                            logging.INFO,
                            lambda sup, meta: (
                                "Wake score below threshold: "
                                f"max_score={float(meta.get('max_score', 0.0)):.4f} "
                                f"threshold={self._threshold:.3f} (suppressed={sup})"
                            ),
                            max_score=score,
                        )
                except Exception as e:
                    consecutive_errors += 1
                    err_msg = runtime_log.format_exception(e)
                    if consecutive_errors == 1:
                        self._logger(f"Wake word: inference error — {err_msg}")
                    self._rate_log.record(
                        "inference_error",
                        logging.ERROR,
                        lambda sup, meta: (
                            f"Wake inference error: {meta.get('err', 'unknown')} (suppressed={sup})"
                        ),
                        err=err_msg,
                    )
                    if consecutive_errors >= _MAX_CONSECUTIVE_INFERENCE_ERRORS:
                        self._logger(
                            "Wake word: stopped after repeated inference errors — "
                            "use the WAKE NOW button."
                        )
                        self._notify(
                            "Wake word stopped after repeated errors — use the WAKE NOW button."
                        )
                        self._log.error(
                            "Detector stopping after "
                            f"{consecutive_errors} consecutive inference errors"
                        )
                        with self._state_lock:
                            if self._worker_gen == worker_gen:
                                self._running = False
                                self._ready = False
                        notify_error = True
                        break
        except Exception as e:
            err_msg = runtime_log.format_exception(e)
            self._logger(f"Wake word: loop failed — {err_msg}")
            self._notify("Wake word unavailable — use the WAKE NOW button.")
            self._log.exception_safe("Wake-word loop failed", e)
            notify_error = True
        finally:
            try:
                self._flush_feed_diagnostics()
            except Exception:
                pass
            with self._state_lock:
                is_owner = self._worker_gen == worker_gen
                is_current_thread = self._thread is threading.current_thread()
                was_running = bool(self._running and is_owner)
                if is_owner or is_current_thread:
                    self._running = False
                    self._ready = False
                    self._model = None
                    if is_current_thread:
                        self._thread = None
                    self._drain()
            if was_running:
                self._log.error("Detector thread exited unexpectedly while _running=True")
            else:
                self._log.info("Detector thread exited cleanly")
            if notify_error and is_owner and self._on_error is not None:
                try:
                    self._on_error()
                except Exception as e:
                    self._log.exception_safe("Wake on_error callback error", e)

    def _drain(self) -> None:
        try:
            while True:
                self._queue.get_nowait()
        except Exception:
            pass
