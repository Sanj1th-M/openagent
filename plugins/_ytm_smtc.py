"""Warm, zero-dependency Windows SMTC bridge for the YouTube Music PWA.

Helper module (leading underscore) — automatically skipped by core.plugin_loader.
Starts a single lazy PowerShell WinRT worker on first use (never at import time)
and communicates via strict single-line JSON over stdin/stdout so transport
controls and track/state reads run in the background with zero focus steal,
locale-independent PlaybackStatus enums, and ~2-45 ms warm latency.
"""

from __future__ import annotations

import atexit
import base64
import json
import platform
import queue
import re
import subprocess
import threading
from dataclasses import dataclass

from core.runtime_log import get_logger, sanitize_text

_OS = platform.system()
_LOG = get_logger("ytm_smtc")

_ALLOWED_CMDS = frozenset(
    {"state", "play", "pause", "toggle", "next", "previous", "stop", "ping", "quit"}
)
_IDEMPOTENT_CMDS = frozenset({"state", "ping"})
_APP_ID_RE = re.compile(r"^[A-Za-z0-9._!-]{1,200}$")
_VALID_STATUSES = frozenset(
    {"closed", "opened", "changing", "stopped", "playing", "paused", "unknown"}
)
_MAX_FIELD_LEN = 300
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_DEFAULT_TIMEOUT_S = 2.5
_FIRST_CALL_TIMEOUT_S = 6.0

# Static PowerShell script — zero user input is interpolated into this code.
_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and
    $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function AwaitOp($WinRtOp, $ResultType, $TimeoutMs = 1500) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtOp))
    if (-not $netTask.Wait($TimeoutMs)) {
        return $null
    }
    return $netTask.Result
}
[Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime] | Out-Null
$mgr = AwaitOp ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager])
if ($null -eq $mgr) {
    [Console]::Error.WriteLine('smtc_manager_unavailable')
    exit 2
}
while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    if ([string]::IsNullOrWhiteSpace($line)) { continue }
    try {
        $req = $line | ConvertFrom-Json
    } catch {
        [Console]::Out.WriteLine('{"found":false,"ok":false,"status":"unknown","error":"bad_json"}')
        [Console]::Out.Flush()
        continue
    }
    $cmd = [string]$req.cmd
    $targetId = [string]$req.app_id
    if ($cmd -eq 'quit') { break }
    if ($cmd -eq 'ping') {
        [Console]::Out.WriteLine('{"found":false,"ok":true,"status":"unknown"}')
        [Console]::Out.Flush()
        continue
    }
    $session = $null
    try {
        $sessions = $mgr.GetSessions()
        foreach ($s in $sessions) {
            $sid = [string]$s.SourceAppUserModelId
            if ($sid.Equals($targetId, [System.StringComparison]::OrdinalIgnoreCase)) {
                $session = $s
                break
            }
        }
    } catch {
        $session = $null
    }
    if ($null -eq $session) {
        [Console]::Out.WriteLine('{"found":false,"ok":false,"status":"closed"}')
        [Console]::Out.Flush()
        continue
    }
    $cmdOk = $true
    try {
        if ($cmd -eq 'play') {
            $cmdOk = [bool](AwaitOp ($session.TryPlayAsync()) ([bool]))
        } elseif ($cmd -eq 'pause') {
            $cmdOk = [bool](AwaitOp ($session.TryPauseAsync()) ([bool]))
        } elseif ($cmd -eq 'toggle') {
            $cmdOk = [bool](AwaitOp ($session.TryTogglePlayPauseAsync()) ([bool]))
        } elseif ($cmd -eq 'next') {
            $cmdOk = [bool](AwaitOp ($session.TrySkipNextAsync()) ([bool]))
        } elseif ($cmd -eq 'previous') {
            $cmdOk = [bool](AwaitOp ($session.TrySkipPreviousAsync()) ([bool]))
        } elseif ($cmd -eq 'stop') {
            $cmdOk = [bool](AwaitOp ($session.TryStopAsync()) ([bool]))
        } elseif ($cmd -ne 'state') {
            $cmdOk = $false
        }
    } catch {
        $cmdOk = $false
    }
    $status = 'unknown'
    $title = ''
    $artist = ''
    $album = ''
    $appId = ''
    try {
        $info = $session.GetPlaybackInfo()
        if ($null -ne $info) {
            $status = ([string]$info.PlaybackStatus).ToLowerInvariant()
        }
    } catch {}
    try {
        $props = AwaitOp ($session.TryGetMediaPropertiesAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties]) 500
        if ($null -ne $props) {
            $title = [string]$props.Title
            $artist = [string]$props.Artist
            $album = [string]$props.AlbumTitle
        }
    } catch {}
    try {
        $appId = [string]$session.SourceAppUserModelId
    } catch {}
    $out = [ordered]@{
        found = $true
        ok = $cmdOk
        status = $status
        title = $title
        artist = $artist
        album = $album
        app_id = $appId
    }
    [Console]::Out.WriteLine(($out | ConvertTo-Json -Compress))
    [Console]::Out.Flush()
}
"""

_PS_SCRIPT_B64 = base64.b64encode(_PS_SCRIPT.encode("utf-16-le")).decode("ascii")


@dataclass(frozen=True)
class SmtcState:
    found: bool
    status: str = "unknown"
    title: str = ""
    artist: str = ""
    album: str = ""
    app_id: str = ""
    ok: bool = False
    dispatched: bool = False


def _clean_field(value: object) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = _CTRL_CHARS_RE.sub(" ", value)
    cleaned = " ".join(cleaned.split()).strip()
    if len(cleaned) > _MAX_FIELD_LEN:
        return cleaned[:_MAX_FIELD_LEN].strip()
    return cleaned


def _parse_response(line: str) -> SmtcState | None:
    try:
        data = json.loads(line)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    raw_status = str(data.get("status") or "unknown").strip().lower()
    status = raw_status if raw_status in _VALID_STATUSES else "unknown"
    return SmtcState(
        found=data.get("found") is True,
        status=status,
        title=_clean_field(data.get("title")),
        artist=_clean_field(data.get("artist")),
        album=_clean_field(data.get("album")),
        app_id=_clean_field(data.get("app_id")),
        ok=data.get("ok") is True,
    )


def _validate_request(app_id: str, cmd: str) -> bool:
    if cmd not in _ALLOWED_CMDS:
        return False
    if cmd in ("ping", "quit"):
        return True
    return isinstance(app_id, str) and bool(_APP_ID_RE.fullmatch(app_id))


class _SmtcWorker:
    """Lazy, thread-safe, auto-restarting persistent PowerShell SMTC worker."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._resp_q: queue.Queue[str | None] = queue.Queue()
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._warmed = False

    def _spawn_locked(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        self._stop_locked(force=True)
        self._resp_q = queue.Queue()
        self._warmed = False
        try:
            proc = subprocess.Popen(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-EncodedCommand",
                    _PS_SCRIPT_B64,
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
                bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as exc:
            _LOG.warning(f"SMTC worker spawn failed: {type(exc).__name__}")
            return False

        self._proc = proc
        resp_q = self._resp_q

        def _read_stdout() -> None:
            stdout = proc.stdout
            if stdout is None:
                resp_q.put(None)
                return
            try:
                for raw in stdout:
                    line = raw.strip()
                    if line:
                        resp_q.put(line)
            except Exception:
                pass
            finally:
                resp_q.put(None)

        def _read_stderr() -> None:
            stderr = proc.stderr
            if stderr is None:
                return
            lines: list[str] = []
            try:
                for raw in stderr:
                    if len(lines) < 5:
                        cleaned = sanitize_text(raw.strip())
                        if cleaned:
                            lines.append(cleaned[:160])
            except Exception:
                pass
            if lines:
                _LOG.warning(f"SMTC worker stderr: {' | '.join(lines)[:240]}")

        self._reader_thread = threading.Thread(
            target=_read_stdout, daemon=True, name="ytm-smtc-stdout"
        )
        self._stderr_thread = threading.Thread(
            target=_read_stderr, daemon=True, name="ytm-smtc-stderr"
        )
        self._reader_thread.start()
        self._stderr_thread.start()
        return True

    def _drain_queue_locked(self) -> None:
        while True:
            try:
                self._resp_q.get_nowait()
            except queue.Empty:
                return

    def _stop_locked(self, *, force: bool = False) -> None:
        proc = self._proc
        self._proc = None
        self._warmed = False
        if proc is None:
            return
        try:
            if not force and proc.poll() is None and proc.stdin is not None:
                proc.stdin.write('{"cmd":"quit","app_id":""}\n')
                proc.stdin.flush()
                proc.wait(timeout=1.5)
        except Exception:
            pass
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=1.0)
        except Exception:
            pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def request(
        self, app_id: str, cmd: str, timeout_s: float = _DEFAULT_TIMEOUT_S
    ) -> SmtcState | None:
        if not _validate_request(app_id, cmd):
            return None
        payload = json.dumps({"cmd": cmd, "app_id": app_id}) + "\n"
        with self._lock:
            for attempt in range(2):
                if not self._spawn_locked():
                    return None
                proc = self._proc
                if proc is None or proc.stdin is None:
                    return None
                self._drain_queue_locked()
                try:
                    proc.stdin.write(payload)
                    proc.stdin.flush()
                except Exception as exc:
                    _LOG.warning(f"SMTC worker write failed: {type(exc).__name__}")
                    self._stop_locked(force=True)
                    if attempt == 0 and cmd in _IDEMPOTENT_CMDS:
                        continue
                    return None

                wait_s = max(timeout_s, _FIRST_CALL_TIMEOUT_S) if not self._warmed else timeout_s
                try:
                    line = self._resp_q.get(timeout=wait_s)
                except queue.Empty:
                    _LOG.warning(f"SMTC worker timed out (cmd={cmd})")
                    self._stop_locked(force=True)
                    if cmd not in _IDEMPOTENT_CMDS:
                        return SmtcState(found=True, ok=False, status="unknown", dispatched=True)
                    return None

                if line is None:
                    self._stop_locked(force=True)
                    if attempt == 0 and cmd in _IDEMPOTENT_CMDS:
                        continue
                    if cmd not in _IDEMPOTENT_CMDS:
                        return SmtcState(found=True, ok=False, status="unknown", dispatched=True)
                    return None

                self._warmed = True
                parsed = _parse_response(line)
                if parsed is None:
                    _LOG.warning("SMTC worker returned invalid JSON")
                    self._stop_locked(force=True)
                    if cmd not in _IDEMPOTENT_CMDS:
                        return SmtcState(found=True, ok=False, status="unknown", dispatched=True)
                    return None
                return parsed
        return None

    def shutdown(self) -> None:
        with self._lock:
            self._stop_locked(force=False)


_WORKER = _SmtcWorker()
atexit.register(_WORKER.shutdown)


def available() -> bool:
    """Return True when the Windows SMTC bridge is supported on this OS."""
    return _OS == "Windows"


def get_state(app_id: str, timeout_s: float = _DEFAULT_TIMEOUT_S) -> SmtcState | None:
    """Query the exact SMTC session for `app_id`, returning None when unavailable."""
    if not available():
        return None
    return _WORKER.request(app_id, "state", timeout_s=timeout_s)


def send_command(
    app_id: str,
    cmd: str,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> SmtcState | None:
    """Send a transport command (`play`, `pause`, `toggle`, `next`, `previous`, `stop`)."""
    if not available() or cmd not in ("play", "pause", "toggle", "next", "previous", "stop"):
        return None
    return _WORKER.request(app_id, cmd, timeout_s=timeout_s)


def shutdown() -> None:
    """Cleanly stop the background SMTC PowerShell worker if it was started."""
    _WORKER.shutdown()
