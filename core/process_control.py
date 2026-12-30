"""Thread-safe cancellable subprocess runner for EPA binaries (AERMAP / AERMET).

Uses file-redirected stdout/stderr (never unread OS pipes) and registers active
``subprocess.Popen`` handles so Cancel, DockWidget close, and plugin unload
immediately terminate running ``aermap.exe`` / ``aermet.exe`` processes.

Pure Python module: DO NOT IMPORT ``qgis.core`` or ``PyQt``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
import threading
import time
from typing import Dict, List, Optional, Sequence, Union


_LOCK = threading.Lock()
_ACTIVE: Dict[int, tuple[str, subprocess.Popen]] = {}


def _terminate_proc(proc: subprocess.Popen, grace_seconds: float = 2.0) -> None:
    """Terminate a subprocess cleanly, escalating to kill() if it does not exit."""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        return
    deadline = time.monotonic() + grace_seconds
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except (subprocess.TimeoutExpired, OSError):
            pass


def cancel_process_group(group: str) -> int:
    """Terminate all active processes registered under ``group``. Returns count signalled."""
    with _LOCK:
        targets = [proc for grp, proc in _ACTIVE.values() if grp == group]
    for proc in targets:
        _terminate_proc(proc)
    return len(targets)


def cancel_all_processes() -> int:
    """Terminate every active AERMAP/AERMET subprocess managed by this plugin."""
    with _LOCK:
        targets = [proc for _grp, proc in _ACTIVE.values()]
    for proc in targets:
        _terminate_proc(proc)
    return len(targets)


@dataclass
class CancellableRunOutcome:
    """Low-level outcome of a cancellable subprocess execution."""

    return_code: Optional[int]
    runtime_seconds: float
    timed_out: bool = False
    cancelled: bool = False
    launch_error: Optional[str] = None


def run_cancellable_process(
    cmd: Sequence[str],
    *,
    cwd: Union[str, Path],
    stdout_path: Union[str, Path],
    stderr_path: Union[str, Path],
    group: str,
    timeout: float = 3600.0,
    cancel_event: Optional[threading.Event] = None,
    poll_interval: float = 0.05,
) -> CancellableRunOutcome:
    """Run ``cmd`` with file-redirected streams, timeout, and live cancellation."""
    if cancel_event is not None and cancel_event.is_set():
        return CancellableRunOutcome(return_code=None, runtime_seconds=0.0, cancelled=True)

    work = Path(cwd)
    work.mkdir(parents=True, exist_ok=True)
    out_p = Path(stdout_path)
    err_p = Path(stderr_path)
    start = time.monotonic()

    with out_p.open("w", encoding="utf-8", errors="replace") as out_fh, \
            err_p.open("w", encoding="utf-8", errors="replace") as err_fh:
        try:
            proc = subprocess.Popen(
                list(cmd),
                cwd=str(work),
                stdout=out_fh,
                stderr=err_fh,
                stdin=subprocess.DEVNULL,
                text=True,
            )
        except Exception as exc:
            return CancellableRunOutcome(
                return_code=None,
                runtime_seconds=time.monotonic() - start,
                launch_error=str(exc),
            )

        with _LOCK:
            _ACTIVE[proc.pid] = (group, proc)

        cancelled = False
        timed_out = False
        try:
            while proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    _terminate_proc(proc)
                    break
                if (time.monotonic() - start) >= timeout:
                    timed_out = True
                    _terminate_proc(proc)
                    break
                time.sleep(poll_interval)
            rc = proc.poll()
        finally:
            with _LOCK:
                _ACTIVE.pop(proc.pid, None)

    return CancellableRunOutcome(
        return_code=rc,
        runtime_seconds=time.monotonic() - start,
        timed_out=timed_out,
        cancelled=cancelled,
    )
