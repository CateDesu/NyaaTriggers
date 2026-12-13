from datetime import datetime, timezone
import json
import sys

from PyQt6.QtCore import QObject, QTimer

from nyaatriggers.diagnostics import record
from nyaatriggers.triggevent_bridge import _log
from nyaatriggers.ws_client import _extract_raw

_MAX_PENDING_BYTES = 16 << 20
_PROGRESS_TIMEOUT_MS = 60_000
_RESTART_DELAY_MS = 1000
_MAX_RESTART_DELAY_MS = 30_000
_FALLBACK_REASONS = {
    "This engine build does not support pull recovery": "recovery_unsupported",
    "No local log available for recovery": "no_local_log",
    "This engine build cannot read local pull history": "history_unsupported",
    "Current player or zone is invalid": "invalid_world_state",
    "Live anchor changes player or zone": "world_boundary",
    "Buffered state follows other live input": "interleaved_state",
    "": "state_only",
}


_STATE_KEYS = ("changeprimaryplayer", "changezone", "partychanged", "incombat")


def _raw_log_state(raw):
    fields = raw.split("|", 4)
    if fields[0] == "01" and len(fields) > 3 and len(fields[2]) <= 8:
        try:
            zone_id = int(fields[2], 16)
        except ValueError:
            return None
        if 0 <= zone_id <= 0xFFFFFFFF:
            return ("changezone", json.dumps({
                "type": "ChangeZone", "zoneID": zone_id, "zoneName": fields[3]}))
    elif fields[0] == "02" and len(fields) > 3 and len(fields[2]) <= 8:
        try:
            player_id = int(fields[2], 16)
        except ValueError:
            return None
        if 0x10000000 <= player_id < 0x11000000:
            return ("changeprimaryplayer", json.dumps({
                "type": "ChangePrimaryPlayer", "charID": player_id, "charName": fields[3]}))
    return None


def _state_entry(raw):
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return _raw_log_state(raw.strip())
    if not isinstance(data, dict) or "nyaa_cmd" in data:
        return None
    mtype = str(data.get("type", "")).lower()
    if mtype in _STATE_KEYS:
        return mtype, raw
    line = _extract_raw(data)
    return _raw_log_state(line) if line else None


def _fold_state(initial, frames):
    cache = {}
    for raw in initial:
        entry = _state_entry(raw)
        if entry is not None:
            cache[entry[0]] = entry[1]
    for raw in frames:
        entry = _state_entry(raw)
        if entry is not None:
            cache[entry[0]] = entry[1]
    return tuple(cache[key] for key in _STATE_KEYS if key in cache)


class TriggeventRecovery(QObject):
    def __init__(self, bridge, ws, log_folder, parent=None):
        super().__init__(parent)
        self.bridge = bridge
        self.ws = ws
        self.log_folder = log_folder
        self._generation = 0
        self._pending = []
        self._bytes = 0
        self._submitted = 0
        self._ready = False
        self._loading = False
        self._live = False
        self._ending = False
        self._checkpoint = 0
        self._lost_connection = False
        self._connected = False
        self._restart_on_connect = False
        self._retry_delay_ms = _RESTART_DELAY_MS
        self._retry_generation = -1
        self._preserve_pending = False
        self._retry_after_exit = False
        self._queue_retry = None
        self._deferred_progress = None
        self._deferred_restart = None
        self._suspended = False
        self._last_diagnostic = None
        self._initial_state = ws.state_snapshot()
        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.timeout.connect(self._retry_engine)
        self._queue_retry_timer = QTimer(self)
        self._queue_retry_timer.setSingleShot(True)
        self._queue_retry_timer.setInterval(100)
        self._queue_retry_timer.timeout.connect(self._run_queue_retry)
        self._progress_timer = QTimer(self)
        self._progress_timer.setSingleShot(True)
        self._progress_timer.setInterval(_PROGRESS_TIMEOUT_MS)
        self._progress_timer.timeout.connect(self._recovery_timed_out)
        bridge.ready.connect(self._on_ready)
        bridge.status.connect(self._on_status)
        bridge.recovery_progress.connect(self._on_progress)
        bridge.feed_overflow.connect(self._restart)
        ws.engine_message.connect(self.feed)
        ws.status_changed.connect(self._connection)

    def set_suspended(self, suspended: bool) -> None:
        """Pause recovery before teardown can enter a modal event loop."""
        self._suspended = bool(suspended)
        if suspended:
            self._retry_timer.stop()
            self._queue_retry_timer.stop()
            self._progress_timer.stop()
        elif self._connected and self._restart_on_connect and not self._retry_after_exit:
            self._restart_connected_engine()
        else:
            self._schedule_retry()
            if self._deferred_restart is not None:
                deferred_gen, deferred_reason = self._deferred_restart
                self._deferred_restart = None
                if deferred_gen == self._generation and self.bridge.is_active():
                    self._restart(deferred_gen, deferred_reason)
                    return
            if self.bridge.is_active() and not self._live:
                if self._deferred_progress is not None and self._deferred_progress[0] == self._generation:
                    generation, message = self._deferred_progress
                    self._deferred_progress = None
                    self._on_progress(message, generation)
                    if self._live or not self.bridge.is_active():
                        return
                if self._queue_retry is not None and self._queue_retry[0] == self._generation:
                    self._progress_timer.start()
                    self._run_queue_retry()
                elif self._ready and not self._loading:
                    self._try_start()
                    if not self._loading and not self._live:
                        generation = self._generation
                        QTimer.singleShot(
                            1500,
                            lambda: self._try_start(True) if generation == self._generation else None,
                        )
                elif not self._progress_timer.isActive():
                    self._progress_timer.start()

    def _run_queue_retry(self, generation=None) -> None:
        self._queue_retry_timer.stop()
        if self._suspended:
            return
        pending = self._queue_retry
        target = self._generation if generation is None else generation
        if pending is None or target != self._generation or pending[0] != self._generation:
            return
        self._queue_retry = None
        pending[1]()

    def request_restart_on_connect(self) -> None:
        if not self.bridge.is_active():
            self._restart_on_connect = True
            self._retry_after_exit = False

    def _diagnostic(self, state, reason, generation=None):
        generation = self._generation if generation is None else generation
        key = generation, state, reason
        if key == self._last_diagnostic:
            return
        self._last_diagnostic = key
        record("recovery_state", gen=generation, state=state, reason=reason,
               pending_frames=len(self._pending), pending_bytes=self._bytes,
               checkpoint=self._checkpoint)

    def _on_status(self, active, _message, generation):
        if generation != self.bridge.generation():
            return
        if active and not self.bridge.is_active():
            return
        if not active:
            if self._live and _message != "Off":
                self._initial_state = self.ws.state_snapshot()
            self._diagnostic("stopped", "disconnect" if self._lost_connection else
                             "requested" if _message == "Off" else "engine_exit", generation)
            self._progress_timer.stop()
            self._queue_retry_timer.stop()
            self._queue_retry = None
            self._deferred_progress = None
            self._deferred_restart = None
            self._ready = self._loading = self._live = self._ending = False
            if _message != "Off":
                self._restart_on_connect = True
                self._retry_after_exit = True
                self._schedule_retry()
            elif not self._lost_connection:
                self._restart_on_connect = False
                self._retry_after_exit = False
                self._retry_timer.stop()
            else:
                self._retry_after_exit = False
        if active and generation != self._generation:
            retrying = self._retry_after_exit and self._connected and not self._lost_connection
            self._retry_timer.stop()
            self._queue_retry_timer.stop()
            self._progress_timer.stop()
            self._restart_on_connect = False
            self._retry_after_exit = False
            self._queue_retry = None
            self._deferred_progress = None
            self._deferred_restart = None
            self._generation = generation
            if not self._preserve_pending and not retrying:
                self._pending = []
                self._bytes = 0
                self._initial_state = self.ws.state_snapshot()
            self._ready = self._loading = self._live = False
            self._ending = False
            self._checkpoint = 0
            self._submitted = 0
            self._diagnostic("starting", "engine_start")
            if not self._suspended:
                self._progress_timer.start()

    def _schedule_retry(self):
        if (not self._suspended and self._connected and not self._lost_connection
                and self._restart_on_connect
                and not self.bridge.is_active()):
            self._retry_generation = self.bridge.generation()
            if not self._retry_timer.isActive():
                self._retry_timer.start(self._retry_delay_ms)

    def _retry_engine(self):
        if (self._suspended or not self._connected or self._lost_connection
                or not self._restart_on_connect
                or self._retry_generation != self.bridge.generation() or self.bridge.is_active()):
            return
        self._diagnostic("restart", "engine_exit")
        self._retry_delay_ms = min(self._retry_delay_ms * 2, _MAX_RESTART_DELAY_MS)
        self._start_with_pending()

    def _start_with_pending(self):
        self._preserve_pending = True
        try:
            self.bridge.start()
        finally:
            self._preserve_pending = False

    def _restart(self, generation, reason="feed_overflow"):
        if generation != self._generation or generation != self.bridge.generation():
            return
        if self._suspended:
            if self.bridge.is_active():
                self._deferred_restart = (generation, reason)
            return
        self._deferred_restart = None
        self._progress_timer.stop()
        if self.bridge.is_active():
            self._diagnostic("restart", reason)
            # A full queue leaves its entire batch unacknowledged.
            self._preserve_pending = reason == "buffer_overflow" or not self._live
            try:
                self.bridge.stop()
                self.bridge.start()
            finally:
                self._preserve_pending = False

    def _recovery_timed_out(self):
        if (not self._suspended and (not self._ready or self._loading)
                and not self._live and not self._lost_connection):
            _log("recovery: engine readiness timed out" if not self._ready else
                 "recovery: engine acknowledgement timed out")
            self._restart(self._generation, "progress_timeout")

    def _connection(self, connected, _message):
        was_connected = self._connected
        self._connected = bool(connected)
        self._diagnostic("connected" if connected else "disconnected", "connection")
        if not connected:
            self._lost_connection = True
            self._retry_after_exit = False
            self._queue_retry = None
            self._deferred_progress = None
            self._deferred_restart = None
            self._retry_timer.stop()
            self._queue_retry_timer.stop()
            self._progress_timer.stop()
            if self.bridge.is_active():
                self._restart_on_connect = True
                self.bridge.stop()
        elif not was_connected and (self._lost_connection or self._loading or self._live
                                    or self._restart_on_connect):
            self._retry_timer.stop()
            # Start the new feed's buffer before its first engine launch can fail or be deferred.
            self._initial_state = self.ws.state_snapshot()
            self._pending = []
            self._bytes = 0
            self._lost_connection = False
            self._retry_after_exit = False
            if self.bridge.is_active():
                self.bridge.stop()
                self._restart_on_connect = True
            if self._restart_on_connect and not self._suspended:
                self._restart_connected_engine()

    def _restart_connected_engine(self):
        self._restart_on_connect = False
        self._diagnostic("restart", "reconnect")
        self._start_with_pending()

    def _on_ready(self, generation):
        if (generation != self._generation or generation != self.bridge.generation()
                or not self.bridge.is_active()):
            return
        if not self._ready:
            self._progress_timer.stop()
        self._ready = True
        self._diagnostic("ready", "ready")
        self._try_start()
        QTimer.singleShot(1500, lambda: self._try_start(True) if generation == self._generation else None)

    def feed(self, raw):
        if self._live:
            generation = self._generation
            initial = self.ws.state_snapshot()
            queued = self.bridge.feed(raw)
            if queued is not False and generation == self._generation:
                return
            if generation == self._generation:
                self._initial_state = initial
                self._live = False
        size = sys.getsizeof(raw)
        overflow = self._bytes + size > _MAX_PENDING_BYTES
        if overflow:
            _log("recovery: feed buffer exceeded its limit")
            self._diagnostic("buffer_overflow", "buffer_overflow")
            self._advance_seed(len(self._pending))
            self._ending = False
        if size > _MAX_PENDING_BYTES:
            self._initial_state = _fold_state(self._initial_state, (raw,))
        else:
            self._pending.append(raw)
            self._bytes += size
        if self._ending:
            generation = self._generation
            queued = self.bridge.feed(raw)
            if queued is not False or generation != self._generation:
                return
            self._ending = False
        if (self._generation and not self._restart_on_connect and not self.bridge.is_active()
                and self._generation == self.bridge.generation()):
            # The reader can exit before Qt delivers its status. Keep this feed for a manual retry too.
            self._retry_after_exit = True
        if overflow:
            self._restart(self._generation, "buffer_overflow")
            return
        self._try_start()

    def _advance_seed(self, count):
        # Queued input stays in order until the engine acknowledges its checkpoint.
        acknowledged = self._pending[:count]
        self._initial_state = _fold_state(self._initial_state, acknowledged)
        self._pending = self._pending[count:]
        self._bytes -= sum(map(sys.getsizeof, acknowledged))
        self._submitted = 0

    def _anchor_index_and_line(self):
        for idx, raw in enumerate(self._pending):
            line = self._log_line(raw)
            if line:
                return idx, line
        return len(self._pending), None

    def _try_start(self, allow_empty=False):
        if (self._suspended or not self._ready or self._loading or self._live or self._lost_connection
                or not self.bridge.is_active()):
            return
        if not self.bridge.supports_recovery():
            self._finish(self._generation, None, "This engine build does not support pull recovery")
            return
        anchor_idx, anchor = self._anchor_index_and_line()
        if not anchor and not allow_empty:
            return
        self._loading = True
        generation = self._generation
        folder = self.log_folder()
        if not folder or not anchor:
            self._finish(generation, None, "No local log available for recovery")
            return

        if not self.bridge.supports_local_history():
            self._finish(generation, None, "This engine build cannot read local pull history")
            return
        state = {}
        for raw in _fold_state(self._initial_state, self._pending[:anchor_idx]):
            data = json.loads(raw)
            state[str(data.get("type", "")).lower()] = data
        zone_state = state.get("changezone", {})
        zone = zone_state.get("zoneID")
        if zone is None:
            zone = zone_state.get("zoneId")
        player_state = state.get("changeprimaryplayer", {})
        player = player_state.get("charID")
        if player is None:
            player = player_state.get("charId")
        try:
            if not all(isinstance(value, (int, str)) and not isinstance(value, bool)
                       for value in (zone, player)):
                raise ValueError
            zone, player = int(zone), int(player)
            if not (0 < zone <= 0xFFFFFFFF and 0 <= player <= 0xFFFFFFFF):
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            self._finish(generation, None, "Current player or zone is invalid")
            return
        # The local scan stops before the anchor, so a world change there still selects the old pull.
        boundary = _raw_log_state(anchor)
        if boundary is not None:
            boundary_key, boundary_raw = boundary
            id_key, current_id = ("zoneID", zone) if boundary_key == "changezone" else ("charID", player)
            if json.loads(boundary_raw)[id_key] != current_id:
                self._finish(generation, None, "Live anchor changes player or zone")
                return
        self._finish(generation, {"folder": str(folder), "anchor": anchor,
                                  "zone": zone, "player": player}, "")

    @staticmethod
    def _log_line(raw):
        try:
            data = json.loads(raw)
            return _extract_raw(data) if isinstance(data, dict) else None
        except (ValueError, RecursionError):
            return None

    def _finish(self, generation, history, reason):
        if (self._suspended or generation != self._generation or generation != self.bridge.generation()
                or self._live or self._lost_connection or not self.bridge.is_active()):
            return
        anchor_idx, anchor = self._anchor_index_and_line()
        initial = self._initial_state
        replay_pending = self._pending
        if history:
            # The engine applies the seed before local history, so it must be a contiguous prefix.
            seed_count = 0
            for idx, raw in enumerate(self._pending[:anchor_idx]):
                if _state_entry(raw) is None:
                    continue
                if idx != seed_count:
                    history = None
                    reason = "Buffered state follows other live input"
                    break
                seed_count += 1
            if history:
                initial = (*initial, *self._pending[:seed_count])
                replay_pending = self._pending[seed_count:]
        if not self._progress_timer.isActive():
            self._diagnostic("restoring" if history else "fallback",
                             "history_restore" if history else _FALLBACK_REASONS.get(reason, "unknown"))
            self._progress_timer.start()
        frames = list(initial) + replay_pending
        first_log = anchor or next((line for raw in frames if (line := self._log_line(raw))), None)
        try:
            start = datetime.fromisoformat(first_log.split("|", 2)[1]) if first_log else datetime.now(timezone.utc)
        except (ValueError, IndexError):
            start = datetime.now(timezone.utc)
        if self.bridge.supports_recovery():
            timestamp = start.astimezone(timezone.utc).isoformat()
            checkpoint = 1 if self.bridge.supports_catchup() else None
            if history:
                queued = self.bridge.recover(replay_pending, timestamp, history=history, state=initial,
                                             checkpoint=checkpoint)
            else:
                queued = self.bridge.recover(frames, timestamp, checkpoint=checkpoint)
            if not queued:
                _log("recovery: waiting for space in the engine feed queue")
                self._diagnostic("queue_wait", "queue_full")
                self._loading = True
                self._queue_retry = (generation, lambda: self._finish(generation, history, reason))
                self._queue_retry_timer.start()
                return
            self._queue_retry = None
            self._queue_retry_timer.stop()
            self._checkpoint = checkpoint or 0
        else:
            for raw in frames:
                queued = self.bridge.feed(raw)
                if queued is False or generation != self.bridge.generation():
                    return
        self._loading = True
        self._live = not self.bridge.supports_catchup()
        if self._live:
            self._advance_seed(len(self._pending))
            self._progress_timer.stop()
            self._retry_delay_ms = _RESTART_DELAY_MS
            self._diagnostic("live", "catchup_unsupported")
        else:
            self._submitted = len(self._pending)
        _log("recovery: requested engine history restore" if history else f"recovery: current state only, {reason}")
        self.ws.request_combatants_once()

    def _on_progress(self, message, generation):
        if (generation != self._generation or generation != self.bridge.generation()
                or not self._loading or self._live or self._lost_connection
                or not self.bridge.is_active()
                or type(message.get("checkpoint")) is not int
                or message["checkpoint"] != self._checkpoint):
            return
        if self._suspended:
            self._deferred_progress = (generation, message)
            return
        self._deferred_progress = None
        if message.get("t") == "recovered" and self._ending:
            self._advance_seed(len(self._pending))
            self._progress_timer.stop()
            self._retry_delay_ms = _RESTART_DELAY_MS
            self._live = True
            self._ending = self._loading = False
            self._diagnostic("live", "acknowledged")
            _log(f"recovery: {message.get('status', 'unknown')}, "
                 f"skipped {message.get('skipped', 0)}, {message.get('reason', '')}")
        elif message.get("t") == "recovery_checkpoint" and not self._ending:
            self._advance_seed(self._submitted)
            self._progress_timer.start()
            self._flush_pending(generation, self._checkpoint)

    def _flush_pending(self, generation, acknowledged):
        if (self._suspended or generation != self._generation or generation != self.bridge.generation()
                or acknowledged != self._checkpoint or self._ending or self._live
                or self._lost_connection or not self.bridge.is_active()):
            return
        finish = not self._pending
        checkpoint = self._checkpoint + 1
        if not self.bridge.catch_up(self._pending, checkpoint, finish=finish):
            self._diagnostic("queue_wait", "queue_full")
            self._queue_retry = (generation, lambda: self._flush_pending(generation, acknowledged))
            self._queue_retry_timer.start()
            return
        self._queue_retry = None
        self._queue_retry_timer.stop()
        self._diagnostic("ending" if finish else "catchup", "checkpoint")
        self._submitted = len(self._pending)
        self._checkpoint = checkpoint
        self._ending = finish
        self._progress_timer.start()
