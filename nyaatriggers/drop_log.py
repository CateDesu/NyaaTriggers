"""Record dropped callouts and crashes, throttling repeated reports per site."""

from __future__ import annotations

import faulthandler
import os
import stat
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from nyaatriggers.paths import data_root, open_private_file
from nyaatriggers.diagnostics import record_drop

_LOG_FILE = data_root() / "nyaatriggers.log"

_lock = threading.Lock()
_last: dict[str, float] = {}

_MAX_BYTES = 1 << 20
_native_crash_file = None


def should_rotate(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink <= 1 and info.st_size > _MAX_BYTES


def rotate_one_generation(path: Path) -> None:
    """Rotate to path.1, replacing the retained generation and preserving file permissions.
    """
    try:
        path.replace(path.with_name(path.name + ".1"))
    except OSError:
        # Keep appending if rotation fails or another process rotated first.
        pass


def _tighten_log_permissions(path: Path) -> None:
    if not hasattr(os, "fchmod"):
        return
    for existing in (path, path.with_name(path.name + ".1")):
        fd = None
        try:
            fd = open_private_file(existing, os.O_RDONLY)
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


def open_private_log(path: Path):
    """Open a private log and tighten any existing retained generation."""
    log = open(path, "a", encoding="utf-8", errors="replace", opener=open_private_file)
    _tighten_log_permissions(path)
    return log


def enable_native_crash_log() -> bool:
    """Keep a file open for fatal errors that bypass Python exception handlers."""
    global _native_crash_file
    if _native_crash_file is not None:
        return True
    path = data_root() / "nyaatriggers.crash.log"
    log = None
    try:
        # Rotate only before registering the file descriptor with faulthandler.
        if should_rotate(path):
            rotate_one_generation(path)
        log = open_private_log(path)
        log.write(f"\nSTART {datetime.now():%Y-%m-%d %H:%M:%S}\n"
                  f"Python {sys.version}\nExecutable {sys.executable}\n")
        log.flush()
        faulthandler.enable(file=log, all_threads=True)
    except (OSError, RuntimeError) as exc:
        if log is not None:
            try:
                log.close()
            except OSError:
                # Closing a buffered stream can retry the failed write.
                pass
        log_drop("crash-log", f"could not enable native crash logging: {exc}")
        return False
    # Retain the handle for the whole process, including interpreter shutdown.
    _native_crash_file = log
    return True


# Creation mode does not tighten permissions on existing files.
_perms_tightened = False


def log_drop(site: str, detail: str, throttle_s: float = 1.0) -> None:
    """Append a DROP entry with throttling per site. A zero interval records every event.
    """
    global _perms_tightened
    now = time.monotonic()
    with _lock:
        if now - _last.get(site, -10.0) < throttle_s:
            return
        _last[site] = now
        record_drop(site, detail)
        try:
            rotated = False
            if should_rotate(_LOG_FILE):
                rotate_one_generation(_LOG_FILE)
                rotated = True
            with open(_LOG_FILE, "a", encoding="utf-8", errors="replace",
                      opener=open_private_file) as f:
                f.write(f"DROP {datetime.now():%Y-%m-%d %H:%M:%S} [{site}] {detail}\n")
            if not _perms_tightened or rotated:
                _tighten_log_permissions(_LOG_FILE)
                _perms_tightened = True
        except OSError:
            pass


def log_crash(text: str) -> None:
    """Append crash details under the drop log lock so rotation cannot split the write.
    """
    global _perms_tightened
    with _lock:
        try:
            rotated = False
            if should_rotate(_LOG_FILE):
                rotate_one_generation(_LOG_FILE)
                rotated = True
            with open(_LOG_FILE, "a", encoding="utf-8", errors="replace",
                      opener=open_private_file) as f:
                f.write(text)
            if not _perms_tightened or rotated:
                _tighten_log_permissions(_LOG_FILE)
                _perms_tightened = True
        except OSError:
            pass
