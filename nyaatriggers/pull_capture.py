"""Capture bounded pull logs for engine replay, including buffered initial state.
All slots run on the GUI thread."""

from __future__ import annotations

import json
import os
import re
import time
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

from PyQt6.QtCore import QObject, pyqtSlot

from nyaatriggers import drop_log
from nyaatriggers.app_common import resolve_zone_metadata, zone_identity_changed
from nyaatriggers.combatant_responses import _zone_boundary

_ABILITY_TYPES = {"20", "21", "22"}
_WIPE_COMMAND = "4000000F"
# Replay needs messages from before the first enemy ability.
_PRE_PULL_SECONDS = 15.0
_PRE_PULL_MAX_MESSAGES = 500
_PRE_PULL_MAX_BYTES = 8 << 20
_MAX_PULL_SECONDS = 45 * 60
_MAX_PULL_BYTES = 64 << 20
_KEEP_CAPTURES = 20


def _owner_only(path, flags):
    return os.open(path, flags, 0o600)


def _sanitize(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._ \-]+", "_", name).strip()
    if not cleaned.strip(". "):
        return "Unknown"
    return cleaned


class PullCapture(QObject):
    def __init__(self, log_dir: Path, parent=None, *, state_snapshot=None, replay_context=None) -> None:
        super().__init__(parent)
        self._log_dir = Path(log_dir)
        self._recording = False
        self._in_pull = False
        self._buffer: "deque[tuple[float, str, tuple[str, ...], int | None]]" = deque()
        self._buffer_bytes = 0
        self._fh = None
        self._path: "Path | None" = None
        self._lines = 0
        self._bytes = 0
        self._started = 0.0
        self._started_wall = ""
        self._fight = ""
        self._zone = ""
        self._zone_id = 0
        self._zone_name = ""
        self._last_raw_zone = ""
        self._awaiting_zone_metadata = False
        self._warned_write = False
        self._state_snapshot = state_snapshot or (lambda: ())
        self._replay_context = replay_context or (lambda: (None, 0))
        self._checkpoint = None
        self.context = lambda: ("", "")

    def set_recording(self, recording: bool) -> None:
        recording = bool(recording)
        if self._recording == recording:
            return
        self._recording = recording
        if recording:
            self._warned_write = False
        else:
            self._checkpoint = None
            self._buffer.clear()
            self._buffer_bytes = 0
            self._finalize("ended")

    @pyqtSlot(str)
    def on_raw_message(self, msg: str) -> None:
        if not self._recording:
            return
        # Keep each raw message on one JSONL line.
        line = msg.replace("\r", " ").replace("\n", " ")
        if self._in_pull:
            self._write(line)
            return
        self._buffer_line(line)

    def _buffer_line(self, line: str, *, already_observed=False) -> None:
        now = time.monotonic()
        context, sequence = self._replay_context()
        if not self._buffer and context is not None:
            self._checkpoint = context.copy()
        self._buffer.append((now, line, self._state_snapshot(), None if already_observed else sequence))
        self._buffer_bytes += len(line.encode("utf-8"))
        cutoff = now - _PRE_PULL_SECONDS
        while self._buffer and (self._buffer[0][0] < cutoff
                                or len(self._buffer) > _PRE_PULL_MAX_MESSAGES
                                or self._buffer_bytes > _PRE_PULL_MAX_BYTES):
            _ts, evicted, _state, sequence = self._buffer.popleft()
            self._buffer_bytes -= len(evicted.encode("utf-8"))
            if self._checkpoint is not None and sequence is not None:
                self._checkpoint.advance(evicted, sequence)

    @pyqtSlot(str)
    def on_log_line(self, raw: str) -> None:
        if not self._recording and not raw.startswith("01|"):
            return
        fields = raw.split("|")
        if fields[0] == "01":
            boundary = _zone_boundary(raw)
            if (raw == self._last_raw_zone
                    and boundary is not None and boundary[1] == self._zone_id != 0):
                if not self._recording:
                    return
                context, _sequence = self._replay_context()
                # The raw frame omits requests that were still outstanding at arrival.
                if context is not None and (floor := context.response_floor()) is not None:
                    if self._in_pull:
                        self._write(floor)
                    else:
                        self._buffer_line(floor, already_observed=True)
                return
            if len(fields) > 3:
                self._last_raw_zone = raw if boundary is not None else ""
                try:
                    self._zone_id = int(fields[2], 16)
                except ValueError:
                    self._zone_id = 0
                self._zone_name = fields[3]
                self._awaiting_zone_metadata = False
            if not self._recording:
                return
            self._finalize("reset")
            self._checkpoint = None
            self._buffer.clear()
            self._buffer_bytes = 0
            # Keep the zone boundary for replay when ChangeZone is unavailable.
            # The live checkpoint already includes this boundary and its response floor.
            self._buffer_line(json.dumps({"type": "LogLine", "rawLine": raw, "line": fields}),
                              already_observed=True)
            return
        if not self._in_pull:
            if (fields[0] in _ABILITY_TYPES and len(fields) > 2
                    and fields[2] and not fields[2].startswith("1")):
                self._begin()
            return
        if (fields[0] == "33" and len(fields) > 3
                and fields[3].upper() == _WIPE_COMMAND):
            self._finalize("wipe")

    @pyqtSlot(bool, bool)
    def on_in_combat(self, act: bool, game: bool) -> None:
        if self._in_pull and not game:
            self._finalize("clear")

    @pyqtSlot(int, str)
    def on_zone_changed(self, zone_id: int, name: str) -> None:
        if not zone_id and not name:
            return
        previous_name = self._zone_name or (self._zone if self._in_pull else "")
        if self._awaiting_zone_metadata:
            previous_name = ""
        zone_id, name = resolve_zone_metadata(self._zone_id, previous_name, zone_id, name)
        changed = zone_identity_changed(self._zone_id, previous_name, zone_id, name)
        self._awaiting_zone_metadata = False
        if changed or name:
            self._zone_name = name
        if changed or zone_id:
            self._zone_id = zone_id
        if not changed:
            if self._in_pull:
                self._fight, self._zone = self.context()
            return
        self._last_raw_zone = ""
        if self._in_pull:
            self._finalize("reset")
        self._checkpoint = None
        self._buffer.clear()
        self._buffer_bytes = 0

    @pyqtSlot(bool, str)
    def on_status_changed(self, connected: bool, _msg: str) -> None:
        """Keep feed loss separate so reconnect events cannot merge pulls or relabel the ending."""
        if not connected:
            self._finalize("feed-lost")
            self._zone_id = 0
            self._zone_name = ""
            self._last_raw_zone = ""
            self._awaiting_zone_metadata = True
            self._checkpoint = None
            self._buffer.clear()
            self._buffer_bytes = 0

    def close(self) -> None:
        self.set_recording(False)

    def _begin(self) -> None:
        self._fight, self._zone = ("", "") if self._awaiting_zone_metadata else self.context()
        folder = self._log_dir / _sanitize(self._fight or self._zone or "Unknown")
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self._warn_write("create the capture folder", e)
            return
        try:
            stamp = datetime.now()
            for existing in folder.glob("*.jsonl"):
                try:
                    previous = datetime.strptime(existing.stem, "%Y-%m-%d_%H-%M-%S-%f")
                except ValueError:
                    continue
                if previous >= stamp:
                    stamp = previous + timedelta(microseconds=1)
            path = folder / f"{stamp.strftime('%Y-%m-%d_%H-%M-%S-%f')}.jsonl"
            fh = open(path, "x", encoding="utf-8", newline="\n", opener=_owner_only)
        except (OSError, OverflowError) as e:
            self._warn_write("open the capture file", e)
            return
        self._fh = fh
        self._path = path
        self._in_pull = True
        self._lines = 0
        self._bytes = 0
        self._started = time.monotonic()
        self._started_wall = datetime.now().isoformat(timespec="seconds")
        state = self._buffer[0][2] if self._buffer else self._state_snapshot()
        for line in state:
            self._write(line.replace("\r", " ").replace("\n", " "))
        if self._checkpoint is not None:
            seed = self._checkpoint.seed()
            if seed is not None:
                self._write(seed)
        for _ts, line, _state, _sequence in self._buffer:
            self._write(line)
        self._checkpoint = None
        self._buffer.clear()
        self._buffer_bytes = 0

    def _write(self, line: str) -> None:
        if self._fh is None:
            return
        try:
            self._fh.write(line + "\n")
            # Flush each message to reduce data lost on a process crash.
            self._fh.flush()
            self._lines += 1
            self._bytes += len(line.encode("utf-8")) + 1
        except OSError as e:
            self._warn_write("write the capture", e)
            self._finalize("ended", write_failed=True)
            return
        if (self._bytes > _MAX_PULL_BYTES
                or time.monotonic() - self._started > _MAX_PULL_SECONDS):
            self._finalize("truncated")

    def _warn_write(self, what: str, err: OSError) -> None:
        if self._warned_write:
            return
        self._warned_write = True
        drop_log.log_drop("pull-capture",
                          f"could not {what}, pulls are not being recorded: {err}",
                          throttle_s=0)

    def _prune(self, folder: Path, keep: Path | None = None) -> None:
        try:
            files = sorted(folder.glob("*.jsonl"))
            retired = [p for p in files if p != keep]
            for p in retired[:max(0, len(files) - _KEEP_CAPTURES)]:
                p.unlink(missing_ok=True)
                p.with_suffix(".meta.json").unlink(missing_ok=True)
        except OSError:
            pass

    def _finalize(self, outcome: str, *, write_failed: bool = False) -> None:
        if not self._in_pull:
            return
        self._in_pull = False
        fh, self._fh = self._fh, None
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        path = self._path
        if path is None:
            return
        if write_failed:
            try:
                if path.stat().st_size == 0:
                    path.unlink()
                    return
            except OSError:
                pass
        meta = {
            "fight": self._fight,
            "zone": self._zone,
            "outcome": outcome,
            "started": self._started_wall,
            "duration_sec": round(time.monotonic() - self._started, 1),
            "lines": self._lines,
        }
        try:
            with open(path.with_suffix(".meta.json"), "w", encoding="utf-8",
                      opener=_owner_only) as fh:
                fh.write(json.dumps(meta, indent=2) + "\n")
        except OSError:
            pass
        if not write_failed:
            self._prune(path.parent, keep=path)
