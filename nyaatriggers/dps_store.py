"""Store pulls in JSONL with bounded retention. Keep the active log and retained completed logs."""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path

from nyaatriggers.drop_log import log_drop

MAX_PULLS_PER_LOG = 25
MAX_FIGHTS_PER_LOG = 5
# Keep this many retired logs in addition to the active log.
MAX_LOGS = 5

# Clock changes can break filename order.
_last_written: "Path | None" = None

_write_lock = threading.Lock()

_LOG_NAME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}(?:_[0-9]{3})?\.jsonl")


class AppendOutcomeUnknown(OSError):
    """The append may have reached disk and cannot be retried safely."""


def write_pull(log_dir, data: dict, when: "datetime | None" = None) -> Path:
    """Append a pull. A PermissionError means the append did not start."""
    global _last_written
    with _write_lock:
        when = when or datetime.now()
        log_dir = Path(log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        title = str(data.get("title") or "Unknown")
        path = _last_written
        if path is None or path.parent != log_dir or not path.exists():
            path = _current_log(log_dir)
        if path is not None:
            roll, needs_newline = _inspect_log(path, title)
            if roll:
                path = None
        if path is None:
            path = _new_log(log_dir, when)
            needs_newline = False
        line = json.dumps(data, ensure_ascii=False)
        # Create logs with owner access only, independently of the process umask.
        def _owner_only(path, flags):
            return os.open(path, flags, 0o600)
        append_file = open(path, "a", encoding="utf-8", opener=_owner_only)
        try:
            with append_file as fh:
                # A restored file can replace the active log between pulls.
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
                if needs_newline:
                    fh.write("\n")
                fh.write(line + "\n")
        except OSError as exc:
            raise AppendOutcomeUnknown(str(exc)) from exc
        _last_written = path
        try:
            enforce_retention(log_dir, keep=path)
        except Exception as exc:  # noqa: BLE001
            log_drop("dps-store", f"retention failed: {exc!r}")
        return path


def enforce_retention(log_dir, max_logs: "int | None" = None,
                      keep: "Path | None" = None) -> None:
    """Preserve the active file and keep. Use write activity because the clock may move backward."""
    if max_logs is None:
        max_logs = MAX_LOGS
    files = _log_files(Path(log_dir))
    # Use filename order only when this process has no active file.
    active = _last_written if _last_written in files \
        else (files[-1] if files else None)
    retired = [p for p in files if p != active and p != keep]
    for path in retired[:max(0, len(retired) - max_logs)]:
        try:
            path.unlink()
        except OSError as exc:
            log_drop("dps-store", f"could not delete {path}: {exc}")


def _current_log(log_dir: Path) -> "Path | None":
    files = _log_files(log_dir)
    return files[-1] if files else None


def _log_files(log_dir: Path) -> list[Path]:
    files = []
    for path in log_dir.glob("*.jsonl"):
        if not _LOG_NAME.fullmatch(path.name) or not path.is_file():
            continue
        try:
            datetime.strptime(path.name[:19], "%Y-%m-%d_%H-%M-%S")
        except ValueError:
            continue
        files.append(path)
    return sorted(files)


def _new_log(log_dir: Path, when: datetime) -> Path:
    base = f"{when:%Y-%m-%d_%H-%M-%S}"
    latest = _current_log(log_dir)
    n = 0
    # Keep name order after clock changes and pruning.
    if latest is not None and base <= latest.name[:19]:
        base = latest.name[:19]
        n = int(latest.stem[20:] or "0") + 1
    for _ in range(1000):
        if n >= 1000:
            base = (datetime.strptime(base, "%Y-%m-%d_%H-%M-%S")
                    + timedelta(seconds=1)).strftime("%Y-%m-%d_%H-%M-%S")
            n = 0
        # Zero padding preserves suffix order for rolls within the same second.
        path = log_dir / (f"{base}.jsonl" if n == 0 else f"{base}_{n:03d}.jsonl")
        if not path.exists():
            return path
        n += 1
    raise OSError(f"could not allocate a log name in {log_dir}")


def _title_of(raw: str) -> str:
    try:
        title = json.loads(raw).get("title")
    except (ValueError, AttributeError, RecursionError):
        title = None
    return str(title) if title else "Unknown"


def _inspect_log(path: Path, title: str) -> tuple[bool, bool]:
    """Return whether to roll the log and whether its last line needs a newline."""
    counts: "dict[str, int]" = {}
    try:
        with open(path, "rb") as existing:
            data = existing.read()
    except OSError as exc:
        log_drop("dps-store", f"active log unreadable, starting a new log: {exc}")
        return True, False
    for raw in data.decode("utf-8", errors="replace").splitlines():
        if not raw.strip():
            continue
        t = _title_of(raw)
        counts[t] = counts.get(t, 0) + 1
        if t == title and counts[t] >= MAX_PULLS_PER_LOG:
            return True, False
    full = title not in counts and len(counts) >= MAX_FIGHTS_PER_LOG
    return full, bool(data and not data.endswith(b"\n"))
