"""Send loopback WebSocket frames to the companion overlay through one socket worker."""

from __future__ import annotations

from contextlib import contextmanager, ExitStack
import json
import math
import queue
import socket
import threading
import time

try:
    from PyQt6.QtCore import QObject, pyqtSignal
    _HAVE_QT = True
except Exception:  # pragma: no cover
    _HAVE_QT = False

    class QObject:  # Allow tests to import without Qt.
        def __init__(self, *a, **k):
            pass

    def pyqtSignal(*a, **k):  # noqa: N802
        class _Dummy:
            def __init__(self):
                self._slots = []

            def connect(self, fn):
                self._slots.append(fn)

            def emit(self, *args):
                for fn in list(self._slots):
                    try:
                        fn(*args)
                    except Exception:  # Continue emitting after a failing slot.
                        import traceback
                        traceback.print_exc()

        return _Dummy()

try:
    from websockets.sync.client import connect as _ws_connect
    _HAVE_WS = True
except Exception:  # pragma: no cover - websockets is a declared dependency,
    _HAVE_WS = False

from nyaatriggers.drop_log import log_drop
from nyaatriggers.dps_meter import MAX_OVERLAY_ROWS
from nyaatriggers.game_locale import game_text


DEFAULT_PORT = 27080

# Must match BridgeHost.ProtocolVersion in the plugin.
PROTOCOL_VERSION = 1

HELLO_TIMEOUT_S = 5.0

RECONNECT_BASE_S = 5.0
RECONNECT_MAX_S = 60.0

# Probe replies are required even when fight traffic keeps sends busy.
# Keep the existing setting name for callers that tune the interval.
IDLE_PING_S = 15.0
PONG_TIMEOUT_S = 10.0

# Bound blocking sends so an unresponsive peer cannot stall delivery.
SEND_TIMEOUT_S = 10.0

# The latest final DPS frame has one additional reserved slot.
OUTBOX_CAPACITY = 256

# Bound receive draining so continuous replies cannot starve sends or shutdown.
INBOUND_DRAIN_BATCH = 32

_SEVERITIES = ("info", "alert", "alarm")

_STOP = object()


class _QueuedFrame(dict):
    def __init__(self, frame: dict, epoch: int, alert_epoch: int):
        super().__init__(frame)
        self.epoch = epoch
        self.alert_epoch = alert_epoch


def tick_frame(seconds) -> dict:
    try:
        ft = float(seconds)
        if not math.isfinite(ft):
            raise ValueError("non-finite tick seconds")
        return {"c": "tick", "t": round(ft, 2)}
    except (TypeError, ValueError):
        log_drop("plugin-tx", f"tick dropped, bad seconds {seconds!r}")
        return None


def timeline_kind(label) -> str:
    text = str(label).lower()
    if "tankbuster" in text or "tank buster" in text:
        return "tankbuster"
    if "raidwide" in text or "raid wide" in text or "raid-wide" in text:
        return "raidwide"
    return "mechanic"


def timeline_frame(entries) -> dict:
    clean = []
    for entry in entries:
        try:
            t, label = entry
            ft = float(t)
            if not math.isfinite(ft):
                raise ValueError("non-finite timeline time")
            label = str(label)
            clean.append([ft, game_text(label, "timelines"), timeline_kind(label)])
        except (TypeError, ValueError):
            log_drop("plugin-tx", f"timeline entry dropped: {entry!r}")
    return {"c": "timeline", "v": clean}


def alert_frame(text, severity="info") -> dict:
    """Omit ttl so plugin duration settings apply."""
    sev = str(severity)
    return {"c": "alert", "text": str(text),
            "sev": sev if sev in _SEVERITIES else "info"}


def clear_frame(keep_dps=False) -> dict:
    """Clear schedules and alerts, optionally retaining the meter on wipes."""
    return {"c": "clear", "keepDps": bool(keep_dps)}


def ping_frame() -> dict:
    return {"c": "ping"}


def dps_frame(enc, rows, show=True) -> dict:
    """Build a DPS frame with optional trailing combat statistics.
hasDamage includes damage taken and survives rounding. enc supplies final values."""
    if not show and enc is None:
        return {"c": "dps", "show": False}
    enc = enc if isinstance(enc, dict) else {}
    try:
        dps = float(enc.get("dps", 0.0) or 0.0)
        if not math.isfinite(dps):
            raise ValueError("non-finite enc dps")
    except (TypeError, ValueError):
        dps = 0.0
    clean_rows = []
    for row in (rows or [])[:MAX_OVERLAY_ROWS]:
        try:
            name, job, encdps, share = row[0], row[1], row[2], row[3]
            hps = row[4] if len(row) > 4 else 0.0
            is_self = bool(row[5]) if len(row) > 5 else False
            deaths = int(row[6]) if len(row) > 6 else 0
            if deaths < 0:
                raise ValueError("negative deaths")
            vals = [float(encdps), float(share), float(hps)]
            if not all(math.isfinite(v) for v in vals):
                raise ValueError("non-finite dps row value")
            clean_rows.append([str(name), str(job), *vals, is_self, deaths])
            if len(row) > 7 and isinstance(row[7], dict):
                details = {}
                for key in ("damage", "healed", "healShare", "crit", "direct", "critDirect",
                            "taken", "healingTaken", "heals", "overheal", "hits"):
                    try:
                        value = float(row[7][key])
                        if math.isfinite(value) and value >= 0:
                            details[key] = value
                    except (KeyError, TypeError, ValueError, OverflowError):
                        pass
                clean_rows[-1].append(details)
        except (TypeError, ValueError, IndexError, OverflowError):
            continue
    encounter = {"t": str(enc.get("t", "")), "d": str(enc.get("d", "")), "dps": dps}
    for key in ("id", "zone"):
        if isinstance(enc.get(key), str):
            encounter[key] = enc[key]
    for key in ("hps", "participants"):
        try:
            value = float(enc[key])
            if math.isfinite(value) and value >= 0:
                encounter[key] = int(value) if key == "participants" else value
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
    if isinstance(enc.get("hasDamage"), bool):
        encounter["hasDamage"] = enc["hasDamage"]
    return {"c": "dps", "show": bool(show), "enc": encounter, "rows": clean_rows}


def parse_port(value) -> "int | None":
    if isinstance(value, bool):
        return None
    try:
        port = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return port if 1024 <= port <= 65535 else None


def plugin_supports_dps(version: str) -> bool:
    """DPS needs version 0.2.0 but shares protocol 1. Treat unknown versions as supported."""
    try:
        parts = [int(piece) for piece in str(version).split(".")]
    except (TypeError, ValueError):
        return True
    return (parts + [0, 0])[:2] >= [0, 2]


class _DpsProtocol:
    """Adapt retained DPS to older overlays for one connection."""

    def __init__(self, native_retention: bool):
        self.native_retention = native_retention
        self.last_dps = None

    @staticmethod
    def _restore(frame):
        frames = [{**frame, "show": True}]
        if not frame["show"]:
            frames.append({"c": "dps", "show": False})
        return frames

    def frames(self, frame):
        if self.native_retention:
            return [frame]
        if frame.get("c") == "dps":
            if "enc" in frame and "rows" in frame:
                last = self.last_dps
                if (last and not last["show"] and last["rows"]
                        and frame["enc"].get("hasDamage") is False):
                    return []
                self.last_dps = frame
                if not frame["show"]:
                    return self._restore(frame)
            elif not frame["show"] and self.last_dps is not None:
                self.last_dps = {**self.last_dps, "show": False}
        elif frame.get("c") == "clear":
            if frame.get("keepDps"):
                if self.last_dps is not None:
                    return [frame, *self._restore(self.last_dps)]
            else:
                self.last_dps = None
                # Older clears leave a cached live frame for bare endings.
                return [dps_frame({}, [], show=True), frame]
        return [frame]


class PluginLink(QObject):
    """Thread-safe client for the companion overlay."""

    # Connected flag and user-facing status. Detailed failures go to the log.
    status_changed = pyqtSignal(bool, str)
    # Carry the report itself so queued consumers can reject superseded reports.
    status_reported = pyqtSignal(object)

    def __init__(self, port: int = DEFAULT_PORT, enabled: bool = True,
                 idle_ping_s: float = IDLE_PING_S, parent=None) -> None:
        super().__init__(parent)
        self._port = int(port)
        self._port_epoch = 0
        self._enabled = bool(enabled)
        self._enabled_epoch = 0
        self._alert_epoch = 0
        self._idle_ping_s = max(0.5, float(idle_ping_s))
        self._queue: "queue.Queue" = queue.Queue(maxsize=OUTBOX_CAPACITY + 1)
        self._thread: "threading.Thread | None" = None
        self._stopping = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.RLock()
        self._connected = False
        self._reported: "tuple | None" = None
        self._plugin_version = ""
        self._final_dps: "dict | None" = None
        self._dps_clear_epoch = 0

    def set_enabled(self, enabled: bool) -> None:
        with self._lock:
            if self._enabled and not enabled:
                self._enabled_epoch += 1
            self._enabled = bool(enabled)
            if not self._enabled:
                self._discard_queued(self._queue)
            self._wake.set()

    def is_enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    def last_status(self) -> tuple:
        with self._lock:
            return self._reported or (False, "Off")

    def plugin_version(self) -> str:
        with self._lock:
            return self._plugin_version

    def set_port(self, port: int) -> None:
        port = int(port)
        with self._lock:
            if self._port != port:
                self._port = port
                self._port_epoch += 1
                self._connected = False
                self._plugin_version = ""
                self._reported = None
                self._wake.set()

    def start(self) -> None:
        with self._lock:
            t = self._thread
            if t and t.is_alive() and not self._stopping.is_set():
                return
            # Replacement workers need separate queues while old workers finish connecting.
            if self._stopping.is_set():
                self._queue = queue.Queue(maxsize=OUTBOX_CAPACITY + 1)
            self._stopping = threading.Event()
            self._wake = threading.Event()
            self._connected = False
            self._plugin_version = ""
            self._reported = None
            self._thread = threading.Thread(
                target=self._run, args=(self._queue, self._stopping, self._wake),
                name="PluginLink", daemon=True)
            self._thread.start()

    def request_stop(self) -> None:
        """Request shutdown without joining so callers can overlap client waits."""
        with self._lock:
            self._stopping.set()
            self._wake.set()
            q = self._queue
        try:
            q.put_nowait(_STOP)
        except queue.Full:
            try:
                q.get_nowait()
                q.put_nowait(_STOP)
            except (queue.Empty, queue.Full):
                pass

    def join_stopped(self, timeout: float = 2.0) -> None:
        with self._lock:
            t = self._thread
        if t and t.is_alive():
            t.join(timeout=timeout)
            if t.is_alive():
                # Retain blocked worker handles for later joins.
                return
        with self._lock:
            if self._thread is t:
                self._thread = None

    def stop(self, join_timeout: float = 2.0) -> None:
        self.request_stop()
        self.join_stopped(join_timeout)

    def send_alert(self, text, severity: str = "info") -> None:
        log_drop("plugin-tx", f"alert[{severity}] {str(text)[:80]!r}", 0)
        self._enqueue(alert_frame(text, severity))

    def send_tick(self, seconds) -> None:
        frame = tick_frame(seconds)
        if frame is None:
            return
        log_drop("plugin-tx-tick", f"tick {frame['t']:.1f}s", 5.0)
        self._enqueue(frame)

    def send_timeline(self, entries) -> None:
        entries = list(entries)
        log_drop("plugin-tx", f"timeline {len(entries)} entries", 0)
        self._enqueue(timeline_frame(entries))

    def send_clear(self, *, keep_dps: bool = False) -> None:
        log_drop("plugin-tx", "clear", 0)
        with self._lock:
            if not keep_dps:
                self._final_dps = None
                self._dps_clear_epoch += 1
            self._alert_epoch += 1
            q = self._queue
            with q.mutex:
                keep = [msg for msg in q.queue
                        if not isinstance(msg, dict) or msg.get("c") != "alert"]
                removed = len(q.queue) - len(keep)
                q.queue.clear()
                q.queue.extend(keep)
                q.unfinished_tasks -= removed
                if not q.unfinished_tasks:
                    q.all_tasks_done.notify_all()
                q.not_full.notify_all()
            self._enqueue(clear_frame(keep_dps=keep_dps))

    def send_dps(self, enc, rows, show: bool = True) -> None:
        log_drop("plugin-tx-dps",
                 f"dps show={bool(show)} rows={len(rows or [])}", 5.0)
        frame = dps_frame(enc, rows, show)
        with self._lock:
            if (enc is not None and not show
                    and not (self._final_dps and self._final_dps["rows"]
                             and frame["enc"].get("hasDamage") is False)):
                self._final_dps = frame
            self._enqueue(frame)

    def _enqueue(self, msg: dict) -> None:
        with self._lock:
            if self._enabled:
                self._queue_frame(self._queue, _QueuedFrame(msg, self._enabled_epoch, self._alert_epoch))

    def _queue_frame(self, q, incoming, *, retry=False) -> None:
        dropped = None
        with q.mutex:
            size = len(q.queue)
            if size >= q.maxsize - 1:
                final = self._final_dps
                reserved = final is not None and (incoming == final or final in q.queue)
                if size >= q.maxsize or not reserved:
                    for index, frame in enumerate(q.queue):
                        if frame is _STOP or frame == final or frame.get("c") == "alert":
                            continue
                        # A wipe clear cannot replace a zone clear.
                        if frame.get("c") == "clear" and (incoming.get("c") != "clear"
                                or incoming.get("keepDps") and not frame.get("keepDps")):
                            continue
                        dropped = frame
                        del q.queue[index]
                        q.unfinished_tasks -= 1
                        break
                    else:
                        dropped = incoming
            if dropped is not incoming:
                if retry:
                    q.queue.appendleft(incoming)
                else:
                    q.queue.append(incoming)
                q.unfinished_tasks += 1
                q.not_empty.notify()
        if dropped is not None:
            log_drop("plugin-drop", f"outbox full, dropped {dropped.get('c', '?')} frame", 5.0)

    def _set_connected(self, connected: bool, stopping=None) -> None:
        with self._lock:
            if stopping is not None and (self._stopping is not stopping
                                        or connected and stopping.is_set()):
                return
            self._connected = connected

    def _report(self, connected: bool, msg: str, stopping=None) -> None:
        state = (connected, msg)
        with self._lock:
            if stopping is not None and (self._stopping is not stopping
                                        or stopping.is_set() and msg != "Off"):
                return
            if self._reported == state:
                return
            self._reported = state
            log_drop("plugin-link", f"{'connected' if connected else 'down'}: {msg}", 0)
            self.status_reported.emit(state)
            self.status_changed.emit(connected, msg)

    @contextmanager
    def _connect(self, port):
        """Validate the greeting. Omit Origin because the plugin rejects browser connections."""
        if not _HAVE_WS:
            raise RuntimeError("the websockets package is not installed "
                               "(source runs: pip install -r requirements.txt)")
        with _ws_connect(
                f"ws://127.0.0.1:{port}/",
                open_timeout=HELLO_TIMEOUT_S,
                close_timeout=1.0,
                ping_interval=None,  # Use protocol pings for liveness.
                proxy=None,
                logger=None) as ws:
            hello = json.loads(ws.recv(timeout=HELLO_TIMEOUT_S))
            if not isinstance(hello, dict) or hello.get("protocol") != PROTOCOL_VERSION:
                raise RuntimeError(
                    "Plugin protocol "
                    f"{hello.get('protocol') if isinstance(hello, dict) else hello!r}, "
                    f"program requires {PROTOCOL_VERSION}")
            yield ws, str(hello.get("plugin") or ""), hello.get("dpsRetention") is True

    @staticmethod
    def _discard_queued(q: "queue.Queue", keep_alerts: bool = False) -> None:
        # Reconnect rebuilds ticks and schedules, but alerts are emitted only once.
        keep = []
        discarded = 0
        while True:
            try:
                msg = q.get_nowait()
            except queue.Empty:
                break
            if keep_alerts and isinstance(msg, dict) and msg.get("c") == "alert":
                keep.append(msg)
            else:
                discarded += 1
        if discarded:
            log_drop("plugin-drop", f"discarded {discarded} queued frames while offline")
        for msg in keep:
            try:
                q.put_nowait(msg)
            except queue.Full:
                log_drop("plugin-drop", "alert re-queue overflowed; callout dropped")

    @staticmethod
    def _drain_inbound(ws, stopping: threading.Event) -> bool:
        pong = False
        for _ in range(INBOUND_DRAIN_BATCH):
            if stopping.is_set():
                break
            try:
                raw = ws.recv(timeout=0)
            except TimeoutError:
                break
            try:
                msg = json.loads(raw)
            except (ValueError, RecursionError):
                continue
            if isinstance(msg, dict) and msg.get("ev") == "pong":
                pong = True
        return pong

    def _retry_alert(self, q: "queue.Queue", msg) -> None:
        if not isinstance(msg, dict) or msg.get("c") != "alert":
            return
        with self._lock:
            if not self._frame_current(msg):
                return
            self._queue_frame(q, msg, retry=True)

    def _frame_current(self, msg) -> bool:
        return (self._enabled
                and getattr(msg, "epoch", self._enabled_epoch) == self._enabled_epoch
                and (not isinstance(msg, dict) or msg.get("c") != "alert"
                     or getattr(msg, "alert_epoch", self._alert_epoch) == self._alert_epoch))

    @staticmethod
    def _kill_socket(ws, done: threading.Event) -> None:
        """Abort stalled sends through the raw socket to avoid the send mutex. Recheck after a grace period."""
        if done.is_set():
            return
        if done.wait(0.1):
            return
        try:
            ws.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _send(self, ws, msg: dict) -> None:
        done = threading.Event()
        killer = threading.Timer(SEND_TIMEOUT_S, self._kill_socket, args=(ws, done))
        killer.daemon = True
        killer.start()
        try:
            ws.send(json.dumps(msg))
        finally:
            done.set()
            killer.cancel()

    @staticmethod
    def _close_quietly(connection) -> None:
        try:
            connection.close()
        except Exception:
            pass

    def _run(self, q: "queue.Queue", stopping: threading.Event,
             wake: threading.Event) -> None:
        connection = ExitStack()
        ws = None
        delay = RECONNECT_BASE_S
        previous_port_epoch = None
        next_ping = 0.0
        pong_deadline = None
        try:
            while not stopping.is_set():
                replay_dps = None
                if not self.is_enabled():
                    if ws is not None:
                        # Closing the connection makes the plugin reset its state.
                        self._close_quietly(connection)
                        ws = None
                        self._set_connected(False, stopping)
                    delay = RECONNECT_BASE_S
                    self._report(False, "Off", stopping)
                    wake.wait(0.5)
                    wake.clear()
                    continue

                if ws is None:
                    with self._lock:
                        if not self._enabled:
                            continue
                        self._discard_queued(q, keep_alerts=True)
                        dialed = self._port
                        port_epoch = self._port_epoch
                        enabled_epoch = self._enabled_epoch
                        wake.clear()
                    if stopping.is_set():
                        break
                    if port_epoch != previous_port_epoch:
                        delay = RECONNECT_BASE_S
                    previous_port_epoch = port_epoch
                    try:
                        ws, plugin_version, native_retention = connection.enter_context(self._connect(dialed))
                    except Exception as exc:  # noqa: BLE001
                        log_drop("plugin-link", f"connect failed: {exc}")
                        with self._lock:
                            if (port_epoch != self._port_epoch or not self._enabled
                                    or enabled_epoch != self._enabled_epoch):
                                delay = RECONNECT_BASE_S
                                continue
                            # Connection refusal usually means the game is unavailable.
                            self._report(False, str(exc) if isinstance(exc, RuntimeError)
                                         else "Waiting for the game plugin", stopping)
                        wake.wait(delay)
                        wake.clear()
                        with self._lock:
                            if (port_epoch != self._port_epoch or not self._enabled
                                    or enabled_epoch != self._enabled_epoch):
                                delay = RECONNECT_BASE_S
                            else:
                                delay = min(delay * 2, RECONNECT_MAX_S)
                        continue
                    with self._lock:
                        if self._stopping is not stopping or stopping.is_set():
                            break
                        current = (port_epoch == self._port_epoch and self._enabled
                                   and enabled_epoch == self._enabled_epoch)
                        if current:
                            self._discard_queued(q, keep_alerts=True)
                            # Restore the final pull before sending new live frames.
                            replay_dps = self._final_dps
                            dps_clear_epoch = self._dps_clear_epoch
                            self._plugin_version = plugin_version
                            self._set_connected(True, stopping)
                            self._report(True, f"Connected (plugin {plugin_version})"
                                               if plugin_version else "Connected", stopping)
                    if not current:
                        self._close_quietly(connection)
                        ws = None
                        delay = RECONNECT_BASE_S
                        continue
                    dps_protocol = _DpsProtocol(native_retention)
                    delay = RECONNECT_BASE_S
                    next_ping = time.monotonic() + self._idle_ping_s
                    pong_deadline = None

                if port_epoch != self._port_epoch or enabled_epoch != self._enabled_epoch:
                    self._close_quietly(connection)
                    ws = None
                    delay = RECONNECT_BASE_S
                    self._set_connected(False, stopping)
                    if self.is_enabled():
                        self._report(False, "Waiting for the game plugin", stopping)
                    continue

                if replay_dps is not None:
                    msg = replay_dps
                else:
                    try:
                        due = pong_deadline if pong_deadline is not None else next_ping
                        msg = q.get(timeout=max(0.0, min(1.0, due - time.monotonic())))
                    except queue.Empty:
                        msg = None
                if stopping.is_set():
                    break
                if msg is _STOP:
                    continue

                try:
                    # Read replies even while fight traffic keeps the outbox busy.
                    pong = self._drain_inbound(ws, stopping)
                    now = time.monotonic()
                    if pong and pong_deadline is not None:
                        pong_deadline = None
                        next_ping = now + self._idle_ping_s
                    if pong_deadline is not None and now >= pong_deadline:
                        raise TimeoutError("game plugin did not answer its ping")
                    # Recheck state after waiting for a frame or draining replies.
                    with self._lock:
                        # New final frames follow the replay in queue order.
                        if replay_dps is not None and dps_clear_epoch != self._dps_clear_epoch:
                            continue
                        if not self._frame_current(msg):
                            continue
                        if port_epoch != self._port_epoch or enabled_epoch != self._enabled_epoch:
                            self._retry_alert(q, msg)
                            continue
                    if msg is not None:
                        for frame in dps_protocol.frames(msg):
                            self._send(ws, frame)
                        msg = None
                    if pong_deadline is None and time.monotonic() >= next_ping:
                        self._send(ws, ping_frame())
                        pong_deadline = time.monotonic() + PONG_TIMEOUT_S
                except Exception as exc:
                    log_drop("plugin-link", f"connection lost: {exc}")
                    # Retry failed alert sends because reconnect does not recreate them.
                    self._retry_alert(q, msg)
                    self._close_quietly(connection)
                    ws = None
                    self._set_connected(False, stopping)
                    self._report(False, "Waiting for the game plugin", stopping)
        finally:
            self._close_quietly(connection)
            # Old workers must not overwrite replacement status.
            if self._stopping is stopping:
                self._set_connected(False, stopping)
                self._report(False, "Off", stopping)
