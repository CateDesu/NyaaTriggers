from contextlib import ExitStack
import json
import sys
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtWidgets import QApplication
from PyQt6.QtTest import QTest
from nyaatriggers.triggevent_bridge import TriggeventBridge, _ByteQueue
from nyaatriggers.triggevent_recovery import TriggeventRecovery
from nyaatriggers.ws_client import WSClient

_app = QApplication.instance() or QApplication([])


def log(kind, fields, second=0):
    return f"{kind:02}|2026-09-15T21:00:{second:02}.0000000-05:00|{fields}|0"


def frame(line):
    return json.dumps({"type": "LogLine", "rawLine": line})


class RecoveryTests(unittest.TestCase):
    def test_player_alias_is_canonical_in_seed_catchup_and_live_feed(self):
        bridge, ws = TriggeventBridge(), WSClient()
        bridge._active = True
        bridge._gen = bridge._recovery_gen = bridge._history_gen = bridge._catchup_gen = 1
        capture, players = [], []
        ws.raw_message.connect(capture.append)
        ws.primary_player.connect(lambda ident, name: players.append((ident, name)))
        aliases = [
            {"type": "ChangePrimaryPlayer", "charId": "268435457", "charName": "Player"},
            {"type": "changeprimaryplayer", "charID": "268435457", "charname": "Player"},
            {"type": "ChangePrimaryPlayer", "charID": 0x10000001, "charname": "Player"},
        ]
        normalized = [{**player, "type": "ChangePrimaryPlayer", "charID": 0x10000001,
                       "charName": "Player"} for player in aliases]
        first, second, third = map(json.dumps, aliases)
        zone = json.dumps({"type": "ChangeZone", "zoneID": 0x553, "zoneName": "Zone"})
        anchor = frame(log(0, "0038|Player|Anchor"))
        ws._on_message(first)
        ws._on_message(zone)
        recovery = TriggeventRecovery(bridge, ws, lambda: "/logs")
        self.addCleanup(recovery.set_suspended, True)
        bridge.status.emit(True, "Starting", 1)
        ws._on_message(anchor)
        bridge.ready.emit(1)

        batch = [json.loads(row) for row in bridge._wq.get_nowait().splitlines()]
        self.assertEqual(batch[0]["history"]["player"], 0x10000001)
        self.assertEqual(batch[0]["state"], [normalized[0], json.loads(zone)])
        ws._on_message(second)
        ws._on_message(second)
        bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": True}, gen=1)
        self.assertTrue(bridge._wq.empty())
        bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=1)
        batch = [json.loads(row) for row in bridge._wq.get_nowait().splitlines()]
        self.assertEqual(batch, [normalized[1], normalized[1],
                                 {"nyaa_cmd": "recover_checkpoint", "checkpoint": 2}])
        bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 2}, gen=1)
        bridge._wq.get_nowait()
        bridge._dispatch({"t": "recovered", "checkpoint": 3.0}, gen=1)
        self.assertFalse(recovery._live)
        bridge._dispatch({"t": "recovered", "checkpoint": 3}, gen=1)
        ws._on_message(third)
        self.assertEqual(json.loads(bridge._wq.get_nowait()), normalized[2])
        self.assertEqual(capture, [first, zone, anchor, second, second, third])
        self.assertEqual(ws.state_snapshot()[0], third)
        self.assertEqual(players, [(0x10000001, "Player")] * 4)

    def test_command_envelope_cannot_seed_ws_or_engine_state(self):
        ws = WSClient()
        capture, frames, player = [], [], []
        ws.raw_message.connect(capture.append)
        ws.engine_message.connect(frames.append)
        ws.primary_player.connect(lambda ident, name: player.append(ident))
        valid = json.dumps({"type": "ChangePrimaryPlayer", "charID": 0x10000001, "charName": "Player"})
        reserved = json.dumps({"type": "ChangePrimaryPlayer", "charID": 0x10000002,
                               "charName": "Other", "nyaa_cmd": "untrusted"})
        ws._on_message(valid)
        ws._on_message(reserved)
        self.assertEqual(capture, [valid, reserved])
        self.assertEqual(frames, [valid])
        self.assertEqual(player, [0x10000001])
        self.assertEqual(ws.state_snapshot(), (valid,))

    def test_legacy_engine_exit_during_seed_preserves_buffered_input(self):
        bridge, ws = TriggeventBridge(), WSClient()
        bridge._active = True
        bridge._gen = 1
        recovery = TriggeventRecovery(bridge, ws, lambda: None)
        self.addCleanup(recovery.set_suspended, True)
        ws.status_changed.emit(True, "Connected")
        bridge.status.emit(True, "Starting", 1)
        pending = frame(log(0, "0038|Player|Repeat"))
        ws._on_message(pending)
        ws._on_message(pending)

        def disconnect(raw):
            bridge._active = False
            return False

        with patch.object(bridge, "feed", side_effect=disconnect) as feed:
            bridge.ready.emit(1)
        feed.assert_called_once_with(pending)
        self.assertFalse(recovery._live)
        self.assertEqual(recovery._pending, [pending, pending])
        bridge.status.emit(False, "Sidecar exited", 1)
        bridge._active = True
        bridge._gen = 2
        bridge.status.emit(True, "Starting", 2)
        bridge.ready.emit(2)
        self.assertTrue(recovery._live)
        self.assertEqual([bridge._wq.get_nowait(), bridge._wq.get_nowait()], [pending, pending])

    def test_history_falls_back_when_a_zone_change_follows_a_buffered_roster(self):
        bridge, ws = TriggeventBridge(), WSClient()
        bridge._active = True
        bridge._gen = bridge._recovery_gen = bridge._history_gen = bridge._catchup_gen = 1
        recovery = TriggeventRecovery(bridge, ws, lambda: "/logs")
        self.addCleanup(recovery.set_suspended, True)
        ws.status_changed.emit(True, "Connected")
        bridge.status.emit(True, "Starting", 1)
        roster = {"rseq": "allCombatants", "combatants": [{"ID": 0x40000001, "Name": "Zone A mob"}]}
        events = [
            {"type": "ChangePrimaryPlayer", "charID": 0x10000001, "charName": "Player"},
            {"type": "ChangeZone", "zoneID": 0x553, "zoneName": "Zone A"},
            roster,
            {"type": "InCombat", "inACTCombat": True, "inGameCombat": True},
            {"type": "InCombat", "inACTCombat": False, "inGameCombat": False},
            {"type": "ChangeZone", "zoneID": 0x554, "zoneName": "Zone B"},
            json.loads(frame(log(0, "0038|Player|Anchor"))),
        ]
        for event in events:
            wire = {**roster, "rseq": ws._combatant_tag(roster["rseq"])} if event is roster else event
            ws._on_message(json.dumps(wire))

        bridge.ready.emit(1)
        batch = [json.loads(row) for row in bridge._wq.get_nowait().splitlines()]
        self.assertEqual(batch[0]["nyaa_cmd"], "recover_begin")
        self.assertEqual(batch[1:-1], events)
        self.assertEqual(batch[-1], {"nyaa_cmd": "recover_checkpoint", "checkpoint": 1})

    def test_repeated_act_lines_reach_recovery_and_the_live_engine(self):
        bridge = TriggeventBridge()
        bridge._active = True
        bridge._gen = bridge._recovery_gen = bridge._history_gen = bridge._catchup_gen = 1
        ws = WSClient()
        recovery = TriggeventRecovery(bridge, ws, lambda: "/logs")
        self.addCleanup(recovery.set_suspended, True)
        captured, local = [], []
        ws.raw_message.connect(captured.append)
        ws.log_line.connect(local.append)
        bridge.status.emit(True, "Starting", 1)
        ws._on_message(json.dumps({"type": "ChangeZone", "zoneID": 0x553}))
        ws._on_message(json.dumps({"type": "ChangePrimaryPlayer", "charID": 0x10000001}))

        raw = "00|2026-11-25T12:00:00.0000000-06:00|0038|Player|Speaker test|"
        event = {"type": "LogLine", "rawLine": raw}
        formats = [
            raw,
            frame(raw),
            json.dumps({"type": "LogLine", "raw_line": raw}),
            json.dumps({"type": "logline", "line": raw.split("|")}),
            json.dumps({"type": "broadcast", "msgtype": "LogLine", "msg": raw}),
        ] * 2
        for message in formats:
            ws._on_message(message)
        bridge.ready.emit(1)
        batch = [json.loads(row) for row in bridge._wq.get_nowait().splitlines()]
        self.assertEqual(batch[0]["history"]["anchor"], raw)
        self.assertEqual(batch[1:-1], [event] * len(formats))
        self.assertEqual(batch[-1], {"nyaa_cmd": "recover_checkpoint", "checkpoint": 1})
        bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=1)
        self.assertEqual(json.loads(bridge._wq.get_nowait()), {"nyaa_cmd": "recover_end", "checkpoint": 2})
        self.assertFalse(recovery._live)
        bridge._dispatch({"t": "recovered", "checkpoint": 2}, gen=1)
        self.assertTrue(recovery._live)

        for message in formats:
            ws._on_message(message)
        self.assertEqual([json.loads(bridge._wq.get_nowait()) for _ in formats], [event] * len(formats))
        self.assertTrue(bridge._wq.empty())
        self.assertEqual(captured[2:], formats * 2)
        self.assertEqual(local, [raw] * (2 * len(formats)))

    def test_queue_overflow_restarts_without_evicting_the_handoff(self):
        for pressure in ("count", "bytes", "command"):
            with self.subTest(pressure=pressure):
                bridge = TriggeventBridge()
                bridge._active = True
                bridge._gen = bridge._recovery_gen = bridge._catchup_gen = 1
                if pressure == "bytes":
                    bridge._wq = _ByteQueue(10000, maxbytes=300)
                recovery = TriggeventRecovery(bridge, WSClient(), lambda: None)
                recovery._on_status(True, "Starting", 1)
                recovery._finish(1, None, "")
                bridge._wq.get_nowait()
                bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=1)
                self.assertTrue(recovery._ending)
                with patch.object(bridge, "start") as start, patch.object(bridge, "stop") as stop:
                    for _ in range(10001):
                        if pressure == "command":
                            bridge._send_command({"nyaa_cmd": "set_automark", "enable": False})
                        else:
                            recovery.feed(frame(log(0, "0038|Player|Pressure")))
                    self.assertEqual(json.loads(bridge._wq.get_nowait())["nyaa_cmd"], "recover_end")
                    start.assert_called_once()
                    stop.assert_called_once()

    def test_missing_acknowledgement_restarts_and_stale_timeout_cannot_restart(self):
        bridge = TriggeventBridge()
        bridge._active = True
        bridge._gen = bridge._recovery_gen = bridge._catchup_gen = 1
        recovery = TriggeventRecovery(bridge, WSClient(), lambda: None)
        recovery._on_status(True, "Starting", 1)
        recovery._progress_timer.setInterval(20)
        with patch.object(bridge, "start") as start, patch.object(bridge, "stop") as stop:
            recovery._finish(1, None, "")
            QTest.qWait(60)
            start.assert_called_once()
            stop.assert_called_once()
            bridge._gen = 2
            recovery._restart(1)
            recovery._recovery_timed_out()
            start.assert_called_once()
            bridge._active = False
            recovery._on_status(False, "Off", 2)
            self.assertFalse(recovery._progress_timer.isActive())

    def test_final_acknowledgement_cancels_timeout(self):
        bridge = TriggeventBridge()
        bridge._active = True
        bridge._gen = bridge._recovery_gen = bridge._catchup_gen = 1
        recovery = TriggeventRecovery(bridge, WSClient(), lambda: None)
        recovery._on_status(True, "Starting", 1)
        recovery._progress_timer.setInterval(20)
        with patch.object(bridge, "start") as start:
            recovery._finish(1, None, "")
            bridge._wq.get_nowait()
            bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=1)
            bridge._dispatch({"t": "recovered", "checkpoint": 2}, gen=1)
            QTest.qWait(60)
            start.assert_not_called()
            self.assertTrue(recovery._live)
            self.assertFalse(recovery._progress_timer.isActive())

    def test_slow_restore_drains_new_input_before_acknowledged_live_handoff(self):
        bridge = TriggeventBridge()
        bridge._active = True
        bridge._gen = bridge._recovery_gen = bridge._history_gen = bridge._catchup_gen = 1
        ws = WSClient()
        recovery = TriggeventRecovery(bridge, ws, lambda: "/logs")
        recovery._on_status(True, "Starting", 1)
        anchor = frame(log(0, "0038|Player|Anchor"))
        recovery.feed(anchor)
        recovery._finish(1, {"folder": "/logs"}, "")
        initial = [json.loads(line) for line in bridge._wq.get_nowait().splitlines()]
        self.assertEqual(initial[-1], {"nyaa_cmd": "recover_checkpoint", "checkpoint": 1})
        self.assertFalse(recovery._live)
        during_restore = frame(log(0, "0038|Player|During restore", 1))
        recovery.feed(during_restore)
        self.assertTrue(bridge._wq.empty())
        bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=1)
        batch = [json.loads(line) for line in bridge._wq.get_nowait().splitlines()]
        self.assertEqual(batch, [json.loads(during_restore), {"nyaa_cmd": "recover_checkpoint", "checkpoint": 2}])
        bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=1)
        self.assertTrue(bridge._wq.empty())
        bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 2}, gen=1)
        self.assertEqual(json.loads(bridge._wq.get_nowait()), {"nyaa_cmd": "recover_end", "checkpoint": 3})
        self.assertFalse(recovery._live)
        final_race = frame(log(0, "0038|Player|During acknowledgement", 2))
        recovery.feed(final_race)
        self.assertEqual(bridge._wq.get_nowait(), final_race)
        with patch("nyaatriggers.triggevent_recovery._log") as report:
            bridge._dispatch({"t": "recovered", "checkpoint": 3, "status": "degraded", "skipped": 1}, gen=1)
            self.assertTrue(recovery._live)
            self.assertIn("degraded, skipped 1", report.call_args.args[0])

    def test_catchup_queue_retry_preserves_order_and_rejects_stale_acknowledgements(self):
        bridge = TriggeventBridge()
        bridge._active = True
        bridge._gen = bridge._recovery_gen = bridge._catchup_gen = 2
        ws = WSClient()
        recovery = TriggeventRecovery(bridge, ws, lambda: None)
        recovery._on_status(True, "Starting", 2)
        recovery._finish(2, None, "")
        bridge._wq.get_nowait()
        first, second = frame(log(0, "0038|Player|First")), frame(log(0, "0038|Player|Second", 1))
        recovery.feed(first)
        with patch.object(bridge, "catch_up", side_effect=[False, True, True]) as catch_up:
            bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=1)
            catch_up.assert_not_called()
            bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=2)
            recovery.feed(second)
            QTest.qWait(150)
            self.assertEqual(catch_up.call_args.args, ([first, second], 2))
            self.assertFalse(recovery._live)
            self.assertEqual(recovery._pending, [first, second])
            bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 2}, gen=2)
            self.assertEqual(recovery._pending, [])

    def test_buffer_overflow_restarts_only_an_active_engine(self):
        bridge = TriggeventBridge()
        ws = WSClient()
        recovery = TriggeventRecovery(bridge, ws, lambda: None)
        with patch("nyaatriggers.triggevent_recovery._MAX_PENDING_BYTES", 1), \
                patch.object(bridge, "start") as start, patch.object(bridge, "stop") as stop:
            recovery.feed(frame(log(0, "0038|Player|Inactive")))
            start.assert_not_called()
            bridge._active = True
            recovery.feed(frame(log(0, "0038|Player|Active")))
            start.assert_called_once()
            stop.assert_called_once()
            self.assertFalse(recovery._live)
            self.assertEqual(recovery._pending, [])

    def test_engine_history_request_then_buffer_then_live_without_command_injection(self):
        bridge = TriggeventBridge()
        bridge._active = True
        bridge._gen = 1
        bridge._recovery_gen = bridge._history_gen = 1
        ws = WSClient()
        recovery = TriggeventRecovery(bridge, ws, lambda: None)
        recovery._on_status(True, "Starting", 1)
        state = {"type": "ChangeZone", "zoneID": 0x553, "zoneName": "Raid"}
        ws._on_message(json.dumps(state))
        live = frame(log(20, "40000001|Boss|1234", 15))
        recovery.feed(live)
        recovery.feed('{"nyaa_cmd":"set_automark","enable":true}')
        history = {"folder": "/logs", "anchor": log(20, "40000001|Boss|1234", 15), "zone": 0x553, "player": 0x10000001}
        recovery._finish(1, history, "")
        batch = [json.loads(line) for line in bridge._wq.get_nowait().splitlines()]
        self.assertEqual(batch[0]["nyaa_cmd"], "recover_log")
        self.assertEqual(batch[0]["history"], history)
        self.assertEqual(batch[0]["state"], [state])
        self.assertEqual(batch[-2], json.loads(live))
        self.assertEqual(batch[-1]["nyaa_cmd"], "recover_end")
        self.assertEqual(sum("nyaa_cmd" in item for item in batch), 2)
        recovery.feed(live)
        self.assertEqual(bridge._wq.get_nowait(), live)

    def test_old_generation_cannot_finish_or_start_recovery(self):
        bridge = TriggeventBridge()
        bridge._active = True
        bridge._gen = 3
        ws = WSClient()
        recovery = TriggeventRecovery(bridge, ws, lambda: None)
        recovery._on_status(True, "Starting", 3)
        recovery._on_status(True, "Ready", 1)
        recovery._on_ready(1)
        recovery._finish(1, None, "")
        self.assertEqual(recovery._generation, 3)
        self.assertFalse(recovery._ready)
        self.assertTrue(bridge._wq.empty())

    def test_engine_receives_log_location_and_the_first_buffered_event(self):
        anchor = log(20, "40000001|Boss|1234", 15)
        with tempfile.TemporaryDirectory() as temp:
            lines = [log(1, "553|Raid"), log(3, "10000001|Player"),
                     log(33, "800375AB|40000010|0|0|0|0", 10), anchor]
            (Path(temp) / "Network_test.log").write_text("\n".join(lines) + "\n")
            bridge = TriggeventBridge()
            bridge._active = True
            bridge._gen = bridge._recovery_gen = bridge._history_gen = 1
            ws = WSClient()
            recovery = TriggeventRecovery(bridge, ws, lambda: Path(temp))
            recovery._on_status(True, "Starting", 1)
            ws._on_message(json.dumps({"type": "ChangeZone", "zoneID": 0x553}))
            ws._on_message(json.dumps({"type": "ChangePrimaryPlayer", "charID": 0x10000001}))
            ws._on_message(frame(anchor))
            recovery._on_ready(1)
            for _ in range(100):
                if recovery._live:
                    break
                QTest.qWait(10)
            self.assertTrue(recovery._live)
            batch = [json.loads(raw) for raw in bridge._wq.get_nowait().splitlines()]
            self.assertEqual(sum(item.get("rawLine") == anchor for item in batch), 1)
            self.assertEqual(batch[0]["history"], {"folder": temp, "anchor": anchor,
                                                  "zone": 0x553, "player": 0x10000001})
            self.assertFalse(any("40000010" in item.get("rawLine", "") for item in batch))

    def test_invalid_world_state_falls_back_without_reading_history(self):
        bridge = TriggeventBridge()
        bridge._active = True
        bridge._gen = bridge._recovery_gen = bridge._history_gen = 1
        ws = WSClient()
        recovery = TriggeventRecovery(bridge, ws, lambda: "/logs")
        recovery._on_status(True, "Starting", 1)
        ws._on_message('{"type":"ChangeZone","zoneID":"invalid"}')
        ws._on_message('{"type":"ChangePrimaryPlayer","charID":268435457}')
        ws._on_message(frame(log(20, "40000001|Boss|1234", 15)))
        recovery._on_ready(1)
        batch = [json.loads(raw) for raw in bridge._wq.get_nowait().splitlines()]
        self.assertEqual(batch[0]["nyaa_cmd"], "recover_begin")
        self.assertTrue(recovery._live)

    def test_reconnect_restarts_only_an_active_engine(self):
        bridge = TriggeventBridge()
        bridge._active = True
        ws = WSClient()
        recovery = TriggeventRecovery(bridge, ws, lambda: None)
        with patch.object(bridge, "start") as start, patch.object(bridge, "stop", wraps=bridge.stop) as stop:
            recovery._connection(True, "Connected")
            start.assert_not_called()
            recovery._connection(False, "Disconnected")
            self.assertFalse(bridge.is_active())
            recovery._connection(True, "Connected")
            start.assert_called_once()
            stop.assert_called_once()


class RecoveryRetryTests(unittest.TestCase):
    def setUp(self):
        self.bridge, self.ws = TriggeventBridge(), WSClient()
        self.seed = [
            {"type": "ChangePrimaryPlayer", "charID": 0x10000001},
            {"type": "ChangeZone", "zoneID": 0x553, "zoneName": "Dancing Mad (Ultimate)"},
            {"type": "InCombat", "inACTCombat": False, "inGameCombat": False},
        ]
        for message in self.seed:
            self.ws._on_message(json.dumps(message))
        self.recovery = TriggeventRecovery(self.bridge, self.ws, lambda: None)
        self.addCleanup(self.recovery._progress_timer.stop)
        self.addCleanup(self.recovery._retry_timer.stop)
        self.addCleanup(self.ws.disconnect_from)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch("nyaatriggers.triggevent_recovery._log"))
        self.starts = []
        self.stack.enter_context(patch.object(self.bridge, "start", side_effect=self.boot))
        self.boot()
        self.ws.status_changed.emit(True, "Connected")
        self.finish_restore()

    def boot(self):
        # Negotiate simulated capabilities without a local Java or jar requirement.
        self.bridge._active = True
        self.bridge._gen += 1
        generation = self.bridge._gen
        self.bridge._recovery_gen = self.bridge._catchup_gen = generation
        self.bridge._wq = _ByteQueue(100)
        self.starts.append(generation)
        self.bridge.status.emit(True, "Starting", generation)

    def queued(self):
        rows = []
        while not self.bridge._wq.empty():
            rows.extend(json.loads(raw) for raw in self.bridge._wq.get_nowait().splitlines())
        return rows

    def finish_restore(self):
        self.ws._on_message(frame(log(0, "0038|Player|Anchor")))
        self.bridge.ready.emit(self.bridge.generation())
        self.queued()
        self.bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=self.bridge.generation())
        self.queued()
        self.bridge._dispatch({"t": "recovered", "checkpoint": 2}, gen=self.bridge.generation())
        self.assertTrue(self.recovery._live)

    def exit(self, message="Sidecar exited"):
        self.bridge._active = False
        self.bridge.status.emit(False, message, self.bridge.generation())

    def retry(self):
        self.recovery._retry_timer.stop()
        self.recovery._retry_engine()

    def test_healthy_feed_retry_preserves_state_and_repeated_buffered_transitions(self):
        self.exit()
        self.assertTrue(self.recovery._retry_timer.isActive())
        self.assertEqual(self.recovery._retry_timer.interval(), 1000)
        line = json.loads(frame(log(0, "0038|Player|Repeated")))
        transitions = [{**self.seed[-1], "inGameCombat": True}, line, line, self.seed[-1]]
        for message in transitions:
            self.ws._on_message(json.dumps(message))
        self.retry()
        self.assertEqual(self.starts, [1, 2])
        self.assertEqual([json.loads(raw) for raw in self.recovery._pending], transitions)
        self.bridge.ready.emit(2)
        rows = self.queued()
        self.assertEqual(rows[0]["nyaa_cmd"], "recover_begin")
        self.assertEqual(rows[1:-1], [*self.seed, *transitions])
        self.assertEqual(rows[-1], {"nyaa_cmd": "recover_checkpoint", "checkpoint": 1})
        self.bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=2)
        self.assertEqual(self.queued(), [{"nyaa_cmd": "recover_end", "checkpoint": 2}])
        self.assertFalse(self.recovery._live)
        self.bridge._dispatch({"t": "recovered", "checkpoint": 2}, gen=1)
        self.assertFalse(self.recovery._live)
        self.bridge._dispatch({"t": "recovered", "checkpoint": 2}, gen=2)
        self.assertTrue(self.recovery._live)
        self.assertEqual(self.recovery._retry_delay_ms, 1000)
        self.ws._on_message(json.dumps(line))
        self.assertEqual(self.queued(), [line])

    def test_retry_keeps_the_seed_until_acknowledgement(self):
        self.exit()
        zone_b = {"type": "ChangeZone", "zoneID": 0x600, "zoneName": "Zone B"}
        self.ws._on_message(json.dumps(zone_b))
        self.ws._on_message(frame(log(0, "0038|Player|Pull")))
        self.retry()
        self.bridge.ready.emit(self.bridge.generation())
        gen2_rows = self.queued()
        self.assertEqual([r["zoneID"] for r in gen2_rows if r.get("type") == "ChangeZone"],
                         [0x553, 0x600])
        # Retry from the original seed and replay the unacknowledged zone change.
        self.exit()
        self.retry()
        self.bridge.ready.emit(self.bridge.generation())
        self.recovery._try_start(allow_empty=True)
        gen3_rows = self.queued()
        self.assertEqual([r["zoneID"] for r in gen3_rows if r.get("type") == "ChangeZone"],
                         [0x553, 0x600])
        # A zone change forwarded while ending must also survive a progress timeout.
        self.bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=self.bridge.generation())
        self.queued()
        zone_c = {"type": "ChangeZone", "zoneID": 0x700, "zoneName": "Zone C"}
        self.ws._on_message(json.dumps(zone_c))
        self.recovery._recovery_timed_out()
        self.bridge.ready.emit(self.bridge.generation())
        self.recovery._try_start(allow_empty=True)
        gen4_rows = self.queued()
        self.assertEqual([r["zoneID"] for r in gen4_rows if r.get("type") == "ChangeZone"],
                         [0x600, 0x700])

    def test_catchup_and_ending_timeout_replay_repeated_frames_with_new_input(self):
        for ending in (False, True):
            with self.subTest(ending=ending):
                self.exit()
                self.retry()
                generation = self.bridge.generation()
                self.bridge.ready.emit(generation)
                self.recovery._try_start(allow_empty=True)
                self.queued()
                repeat = frame(log(0, "0038|Player|Repeated"))
                zone = json.dumps({**self.seed[1], "zoneID": 0x600})
                batch = [zone, repeat, repeat]
                if not ending:
                    for raw in batch:
                        self.ws._on_message(raw)
                self.bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=generation)
                self.queued()
                if ending:
                    for raw in batch:
                        self.ws._on_message(raw)
                    self.assertEqual(self.queued(), list(map(json.loads, batch)))
                suffix = frame(log(0, "0038|Player|Suffix", 1))
                self.ws._on_message(suffix)
                self.recovery._recovery_timed_out()
                generation = self.bridge.generation()
                self.bridge.ready.emit(generation)
                rows = self.queued()
                self.assertEqual(rows[1:-1], [*self.seed, *map(json.loads, [*batch, suffix])])
                self.bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=generation)
                self.queued()
                self.bridge._dispatch({"t": "recovered", "checkpoint": 2}, gen=generation)
                self.assertTrue(self.recovery._live)
                self.ws._on_message(json.dumps(self.seed[1]))

    def test_suspended_progress_acknowledgements_replay_on_resume(self):
        for phase in ("checkpoint", "recovered"):
            with self.subTest(phase=phase):
                self.exit()
                self.ws._on_message(frame(log(0, "0038|Player|Anchor")))
                self.retry()
                gen = self.bridge.generation()
                self.bridge.ready.emit(gen)
                self.queued()
                if phase == "recovered":
                    self.bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=gen)
                    self.queued()
                self.recovery.set_suspended(True)
                if phase == "checkpoint":
                    self.bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=gen)
                    self.assertEqual(self.queued(), [])
                else:
                    self.bridge._dispatch({"t": "recovered", "checkpoint": 2}, gen=gen)
                    self.assertFalse(self.recovery._live)
                self.recovery.set_suspended(False)
                if phase == "checkpoint":
                    self.assertEqual(self.queued(), [{"nyaa_cmd": "recover_end", "checkpoint": 2}])
                else:
                    self.assertTrue(self.recovery._live)

    def test_reader_exit_before_status_delivery_preserves_ordered_transitions(self):
        self.assert_reader_exit_preserves_transitions()

    def test_reader_exit_during_handoff_preserves_ordered_transitions(self):
        self.recovery._live = False
        self.recovery._ending = self.recovery._loading = True
        self.assert_reader_exit_preserves_transitions()

    def test_rejected_protocol_frames_do_not_interrupt_live_delivery(self):
        for raw in ("", "invalid", "[]", '{"nyaa_cmd":"set_automark","enable":true}'):
            self.recovery.feed(raw)
        self.assertTrue(self.recovery._live)
        self.assertEqual(self.recovery._pending, [])
        self.assertEqual(self.queued(), [])
        raw = frame(log(0, "0038|Player|Next callout"))
        self.recovery.feed(raw)
        self.assertEqual(self.queued(), [json.loads(raw)])

    def assert_reader_exit_preserves_transitions(self):
        self.bridge._active = False
        line = json.loads(frame(log(0, "0038|Player|Repeated")))
        transitions = [{**self.seed[-1], "inGameCombat": True}, line, line, self.seed[-1]]
        for message in transitions:
            self.ws._on_message(json.dumps(message))
        old_generation = self.bridge.generation()
        self.bridge.status.emit(False, "Sidecar exited", old_generation)
        self.assertEqual([json.loads(raw) for raw in self.recovery._pending], transitions)
        self.retry()
        self.bridge.ready.emit(2)
        self.assertEqual(self.queued()[1:-1], [*self.seed, *transitions])

    def test_startup_failures_back_off_without_feed_driven_or_duplicate_retries(self):
        self.exit("Failed to launch sidecar")
        delays = [self.recovery._retry_timer.interval()]

        def fail():
            self.bridge.status.emit(False, "Failed to launch sidecar", self.bridge.generation())

        with patch.object(self.bridge, "start", side_effect=fail) as start:
            for _ in range(7):
                self.ws._on_message(frame(log(0, "0038|Player|Still connected")))
                self.bridge.status.emit(False, "Failed to launch sidecar", self.bridge.generation())
                self.assertEqual(self.recovery._retry_timer.interval(), delays[-1])
                self.retry()
                self.assertTrue(self.recovery._retry_timer.isActive())
                delays.append(self.recovery._retry_timer.interval())
            self.assertEqual(start.call_count, 7)
        self.assertEqual(delays, [1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000])
        self.retry()
        self.assertTrue(self.bridge.is_active())
        self.finish_restore()
        self.exit()
        self.assertEqual(self.recovery._retry_timer.interval(), 1000)

    def test_manual_stop_retires_a_failed_generation_and_cancels_retry(self):
        self.exit()
        failed_generation = self.bridge.generation()
        self.bridge._speech_cancel_pending = {"call": 1}
        self.bridge._speech_cancel_all_pending = 2
        self.bridge.stop()
        self.assertEqual(self.bridge.generation(), failed_generation + 1)
        self.assertFalse(self.recovery._retry_timer.isActive())
        self.assertFalse(self.recovery._restart_on_connect)
        self.assertEqual(self.bridge._speech_cancel_pending, {})
        self.assertIsNone(self.bridge._speech_cancel_all_pending)
        self.bridge.status.emit(False, "Sidecar exited", failed_generation)
        self.bridge.ready.emit(failed_generation)
        self.retry()
        self.assertEqual(self.starts, [1])
        self.assertFalse(self.bridge.is_active())

    def test_feed_loss_cancels_retry_and_reconnect_starts_only_one_replacement(self):
        self.exit()
        self.ws.status_changed.emit(False, "Disconnected")
        self.assertFalse(self.recovery._retry_timer.isActive())
        self.retry()
        self.assertEqual(self.starts, [1])
        self.ws.status_changed.emit(True, "Connected")
        self.ws.status_changed.emit(True, "Connected")
        self.retry()
        self.assertEqual(self.starts, [1, 2])
        self.assertTrue(self.bridge.is_active())

    def test_manual_start_cancels_retry_and_old_status_cannot_retire_replacement(self):
        self.exit()
        old_generation = self.bridge.generation()
        line = frame(log(0, "0038|Player|Repeated"))
        frames = [json.dumps({**self.seed[-1], "inGameCombat": True}), line, line]
        for raw in frames:
            self.ws._on_message(raw)
        self.bridge.start()
        self.bridge.status.emit(False, "Sidecar exited", old_generation)
        self.retry()
        self.assertEqual(self.starts, [1, 2])
        self.assertFalse(self.recovery._retry_timer.isActive())
        self.assertTrue(self.bridge.is_active())
        self.bridge.ready.emit(self.bridge.generation())
        self.assertEqual(self.queued()[1:-1], self.seed + [json.loads(raw) for raw in frames])

    def test_boot_stall_uses_progress_timeout_and_readiness_cancels_it(self):
        self.exit()
        self.retry()
        stalled_generation = self.bridge.generation()
        self.assertFalse(self.recovery._ready)
        self.assertTrue(self.recovery._progress_timer.isActive())
        self.recovery._recovery_timed_out()
        self.assertEqual(self.starts, [1, 2, 4])
        self.assertTrue(self.recovery._progress_timer.isActive())
        self.bridge.ready.emit(stalled_generation)
        self.assertFalse(self.recovery._ready)
        self.bridge.ready.emit(self.bridge.generation())
        self.assertTrue(self.recovery._ready)
        self.assertFalse(self.recovery._loading)
        self.assertFalse(self.recovery._progress_timer.isActive())
        self.recovery._recovery_timed_out()
        self.assertEqual(self.starts, [1, 2, 4])

    def test_boot_and_recovery_timeouts_preserve_unacknowledged_frames_in_order(self):
        for phase in ("boot", "recovery", "queue wait"):
            with self.subTest(phase=phase):
                self.exit()
                self.retry()
                submitted = []
                if phase != "boot":
                    repeated = frame(log(0, "0038|Player|Submitted"))
                    self.ws._on_message(repeated)
                    self.ws._on_message(repeated)
                    submitted = [json.loads(repeated)] * 2
                    if phase == "queue wait":
                        self.bridge._wq = _ByteQueue(1)
                        self.bridge._wq.put_nowait("{}")
                    self.bridge.ready.emit(self.bridge.generation())
                    if phase == "queue wait":
                        self.assertTrue(self.recovery._queue_retry_timer.isActive())
                    self.queued()
                line = json.loads(frame(log(0, "0038|Player|Repeated")))
                transitions = [{**self.seed[-1], "inGameCombat": True}, line, line, self.seed[-1]]
                for message in transitions:
                    self.ws._on_message(json.dumps(message))
                old_generation = self.bridge.generation()
                self.recovery._recovery_timed_out()
                generation = self.bridge.generation()
                self.assertEqual(generation, old_generation + 2)
                self.assertEqual([json.loads(raw) for raw in self.recovery._pending], [*submitted, *transitions])
                self.bridge.ready.emit(generation)
                self.assertEqual(self.queued()[1:-1], [*self.seed, *submitted, *transitions])
                self.bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=generation)
                self.queued()
                self.bridge._dispatch({"t": "recovered", "checkpoint": 2}, gen=generation)
                self.assertTrue(self.recovery._live)

    def test_crash_during_history_reuses_the_original_anchor_and_buffered_frames(self):
        self.exit()
        submitted = frame(log(0, "0038|Player|Submitted"))
        undelivered = frame(log(0, "0038|Player|Undelivered", 1))
        self.ws._on_message(submitted)
        self.retry()
        self.recovery.log_folder = lambda: "/logs"
        self.bridge._history_gen = 2
        self.bridge.ready.emit(2)
        first = self.queued()
        self.assertEqual(first[0]["nyaa_cmd"], "recover_log")
        self.assertEqual(first[1:-1], [json.loads(submitted)])
        self.ws._on_message(undelivered)
        self.ws._on_message(undelivered)
        self.exit()
        self.retry()
        self.bridge._history_gen = 3
        self.bridge.ready.emit(3)
        second = self.queued()
        self.assertEqual(second[0]["nyaa_cmd"], "recover_log")
        self.assertEqual(second[0]["history"], first[0]["history"])
        self.assertEqual(second[0]["state"], first[0]["state"])
        self.assertEqual(second[1:-1], [json.loads(submitted), json.loads(undelivered), json.loads(undelivered)])
        self.bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=2)
        self.assertEqual(self.queued(), [])
        self.assertFalse(self.recovery._live)
        self.bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=3)
        self.assertEqual(self.recovery._pending, [])
        self.assertEqual(self.queued(), [{"nyaa_cmd": "recover_end", "checkpoint": 2}])
        self.bridge._dispatch({"t": "recovered", "checkpoint": 2}, gen=3)
        self.assertTrue(self.recovery._live)

    def test_history_restore_seeds_pre_anchor_state_and_handles_post_anchor_zone(self):
        self.exit()
        self.ws._on_message(frame(log(0, "0038|Player|ZoneA")))
        self.ws._on_message(json.dumps({"type": "ChangeZone", "zoneID": 0x600, "zoneName": "Zone B"}))
        self.ws._on_message(frame(log(0, "0038|Player|ZoneB", 1)))
        self.retry()
        self.recovery.log_folder = lambda: "/logs"
        self.bridge._history_gen = self.bridge.generation()
        self.bridge.ready.emit(self.bridge.generation())
        rows = self.queued()
        self.assertEqual(rows[0]["nyaa_cmd"], "recover_log")
        self.assertEqual(rows[0]["history"]["zone"], 0x553)
        self.assertEqual([s["zoneID"] for s in rows[0]["state"] if s.get("type") == "ChangeZone"], [0x553])

        ws_late = WSClient()
        ws_late._on_message(json.dumps({"type": "ChangePrimaryPlayer", "charID": 0x10000001}))
        b_late = TriggeventBridge()
        b_late._active = True
        b_late._gen = b_late._recovery_gen = b_late._history_gen = 1
        rec_late = TriggeventRecovery(b_late, ws_late, lambda: "/logs")
        self.addCleanup(rec_late._progress_timer.stop)
        b_late.status.emit(True, "Starting", 1)
        early = frame(log(0, "0038|Player|Early"))
        late = {"type": "ChangeZone", "zoneID": 0x600, "zoneName": "Zone B"}
        ws_late._on_message(early)
        ws_late._on_message(json.dumps(late))
        b_late.ready.emit(1)
        self.assertTrue(rec_late._loading)
        late_rows = [json.loads(line) for line in b_late._wq.get_nowait().splitlines()]
        self.assertEqual(late_rows[0]["nyaa_cmd"], "recover_begin")
        self.assertEqual(late_rows[1:], [
            self.seed[0], json.loads(early), late, {"nyaa_cmd": "recover_end", "checkpoint": None},
        ])

    def test_world_boundary_anchor_cannot_restore_the_previous_world(self):
        for boundary in (log(1, "600|Zone B"), log(2, "10000002|Another Player")):
            with self.subTest(boundary=boundary):
                self.exit()
                self.ws._on_message(boundary)
                self.retry()
                generation = self.bridge.generation()
                self.recovery.log_folder = lambda: "/logs"
                self.bridge._history_gen = generation
                self.bridge.ready.emit(generation)
                rows = self.queued()
                self.assertEqual(rows[0]["nyaa_cmd"], "recover_begin")
                self.assertEqual(rows[1:-1], [*self.seed, json.loads(frame(boundary))])
                self.bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=generation)
                self.queued()
                self.bridge._dispatch({"t": "recovered", "checkpoint": 2}, gen=generation)
                for message in self.seed:
                    self.ws._on_message(json.dumps(message))
                self.queued()

    def test_history_restore_keeps_pre_anchor_combatants_after_the_state_seed(self):
        self.exit()
        zone_a = {"type": "ChangeZone", "zoneID": 0x554, "zoneName": "Zone A"}
        zone_b = {"type": "ChangeZone", "zoneID": 0x600, "zoneName": "Zone B"}
        combat_start = {**self.seed[-1], "inACTCombat": True, "inGameCombat": True}
        transitions = [zone_a, combat_start, self.seed[-1], zone_b, zone_b]
        for event in transitions:
            self.ws._on_message(json.dumps(event))
        snapshots = [
            {"rseq": "allCombatants", "combatants": [{"ID": 0x10000001, "CurrentHP": 100}]},
            {"rseq": "specificCombatants", "combatants": [{"ID": 0x10000001, "CurrentHP": 200}]},
            {"rseq": "specificCombatants", "combatants": [{"ID": 0x10000001, "CurrentHP": 200}]},
        ]
        for snapshot in snapshots:
            self.ws._on_message(json.dumps({**snapshot, "rseq": self.ws._combatant_tag(snapshot["rseq"])}))
        anchor = frame(log(0, "0038|Player|Anchor"))
        self.ws._on_message(anchor)
        later_zone = {"type": "ChangeZone", "zoneID": 0x700, "zoneName": "Zone C"}
        self.ws._on_message(json.dumps(later_zone))
        self.retry()
        self.recovery.log_folder = lambda: "/logs"
        self.bridge._history_gen = self.bridge.generation()
        self.bridge.ready.emit(self.bridge.generation())
        rows = self.queued()
        self.assertEqual(rows[0]["nyaa_cmd"], "recover_log")
        self.assertEqual(rows[0]["history"]["zone"], 0x600)
        self.assertEqual(rows[0]["state"], [*self.seed, *transitions])
        self.assertEqual(rows[1:-1], [*snapshots, json.loads(anchor), later_zone])

    def test_suspended_overflow_keeps_frames_buffered_after_the_drop(self):
        self.exit()
        self.ws._on_message(frame(log(0, "0038|Player|Anchor")))
        self.retry()
        self.bridge.ready.emit(self.bridge.generation())
        self.queued()
        self.recovery.set_suspended(True)
        dropped = frame(log(0, "0038|Player|Dropped old buffer", 1))
        kept = frame(log(0, "0038|Player|Kept after overflow", 2))
        limit = max(sys.getsizeof(dropped), sys.getsizeof(kept))
        with patch("nyaatriggers.triggevent_recovery._MAX_PENDING_BYTES", limit):
            self.ws._on_message(dropped)
            self.ws._on_message(kept)
        self.recovery.set_suspended(False)
        self.bridge.ready.emit(self.bridge.generation())
        self.assertEqual(self.queued()[1:-1], [*self.seed, json.loads(kept)])

    def test_suspended_feed_queue_overflow_keeps_the_failed_transition_in_order(self):
        zone_before = {**self.seed[1], "zoneID": 0x600}
        self.ws._on_message(json.dumps(zone_before))
        self.bridge._wq = _ByteQueue(1)
        self.bridge._wq.put_nowait(frame(log(0, "0038|Player|Blocked queue")))
        self.recovery.set_suspended(True)
        failed_zone = {**self.seed[1], "zoneID": 0x700}
        anchor = frame(log(0, "0038|Player|After failure"))
        self.ws._on_message(json.dumps(failed_zone))
        self.ws._on_message(anchor)
        self.recovery.set_suspended(False)
        self.bridge.ready.emit(self.bridge.generation())
        self.assertEqual(self.queued()[1:-1], [
            self.seed[0], zone_before, self.seed[2], failed_zone, json.loads(anchor),
        ])


if __name__ == "__main__":
    unittest.main()
