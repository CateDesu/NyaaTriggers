from contextlib import ExitStack
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from nyaatriggers import triggernometry_bridge
from nyaatriggers.capture_replay import ReplayCombatants
from nyaatriggers.triggernometry_editor import PackDocument
from nyaatriggers.triggevent_bridge import TriggeventBridge, _ByteQueue
from nyaatriggers.triggevent_recovery import TriggeventRecovery
from nyaatriggers.ws_client import WSClient


APP = QApplication.instance() or QApplication([])
ANCHOR = json.dumps({"type": "LogLine", "rawLine":
                     "20|2026-09-26T01:00:00-05:00|40000001|Boss|1234|Cast|"})


class RecoveryDisconnectTests(unittest.TestCase):
    def setUp(self):
        self.bridge = TriggeventBridge()
        self.bridge._active = True
        self.bridge._gen = self.bridge._recovery_gen = self.bridge._catchup_gen = 1
        self.ws = WSClient()
        self.recovery = TriggeventRecovery(self.bridge, self.ws, lambda: None)
        self.recovery._on_status(True, "Starting", 1)
        self.addCleanup(self.recovery._progress_timer.stop)
        self.addCleanup(self.recovery._retry_timer.stop)
        self.addCleanup(self.ws.disconnect_from)
        quiet = patch("nyaatriggers.triggevent_recovery._log")
        quiet.start()
        self.addCleanup(quiet.stop)

    def disconnect(self):
        self.ws._on_disconnected()
        self.assertFalse(self.bridge.is_active())
        self.bridge._wq.get_nowait()

    def test_late_checkpoint_cannot_resume_a_disconnected_feed(self):
        self.recovery._finish(1, None, "")
        self.bridge._wq.get_nowait()
        self.disconnect()
        self.bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=1)
        self.assertTrue(self.bridge._wq.empty())
        self.assertFalse(self.recovery._progress_timer.isActive())
        self.assertFalse(self.recovery._live)
        with patch.object(self.bridge, "start") as start, patch.object(self.bridge, "stop") as stop:
            self.ws.status_changed.emit(True, "Connected")
            start.assert_called_once()
            stop.assert_not_called()

    def test_ready_callback_does_not_start_recovery_after_feed_loss(self):
        self.disconnect()
        with patch.object(self.bridge, "recover") as recover:
            self.recovery._on_ready(1)
            self.recovery._try_start(True)
            recover.assert_not_called()
        self.assertFalse(self.recovery._progress_timer.isActive())

    def test_late_finish_acknowledgement_keeps_the_feed_paused(self):
        self.recovery._finish(1, None, "")
        self.bridge._wq.get_nowait()
        self.bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=1)
        self.bridge._wq.get_nowait()
        self.assertTrue(self.recovery._ending)
        self.disconnect()
        self.bridge._dispatch({"t": "recovered", "checkpoint": 2}, gen=1)
        self.assertFalse(self.recovery._live)
        self.assertFalse(self.recovery._progress_timer.isActive())


class RecoveryOverflowStateTests(unittest.TestCase):
    def test_restarted_engine_keeps_the_frame_that_caused_overflow(self):
        cases = [
            ({"type": "PartyChanged", "party": [{"id": "10000001", "job": 24}]},
             {"type": "PartyChanged", "party": [{"id": "10000002", "job": 21}]}),
            ({"type": "ChangeZone", "zoneID": 100, "zoneName": "Old"},
             {"type": "ChangeZone", "zoneID": 200, "zoneName": "New"}),
            ({"type": "InCombat", "inACTCombat": True, "inGameCombat": True},
             {"type": "InCombat", "inACTCombat": False, "inGameCombat": False}),
            ({"type": "PartyChanged", "party": []}, json.loads(ANCHOR)),
        ]
        for stage in ("live", "ending", "buffered"):
            for previous, current in cases:
                with self.subTest(stage=stage, kind=current["type"]), ExitStack() as stack:
                    bridge = TriggeventBridge()
                    bridge._active = True
                    bridge._gen = bridge._recovery_gen = 1
                    ws = WSClient()
                    ws._on_message(json.dumps(previous))
                    recovery = TriggeventRecovery(bridge, ws, lambda: None)
                    recovery._on_status(True, "Starting", 1)
                    stack.callback(recovery._progress_timer.stop)
                    stack.enter_context(patch("nyaatriggers.triggevent_recovery._log"))
                    stack.enter_context(patch("nyaatriggers.triggevent_bridge._log"))
                    stack.enter_context(patch("nyaatriggers.triggevent_bridge.log_drop"))

                    def start():
                        bridge._active = True
                        bridge._gen += 1
                        bridge._recovery_gen = bridge._gen
                        bridge._wq = _ByteQueue(maxsize=100)
                        bridge.status.emit(True, "Starting", bridge._gen)

                    stack.enter_context(patch.object(bridge, "start", side_effect=start))
                    message = json.dumps(current)
                    if stage == "buffered":
                        pending = json.dumps({"type": "Other", "value": "old"})
                        stack.enter_context(patch("nyaatriggers.triggevent_recovery._MAX_PENDING_BYTES",
                                                  max(sys.getsizeof(pending), sys.getsizeof(message))))
                        recovery.feed(pending)
                    else:
                        recovery._live = stage == "live"
                        recovery._ending = stage == "ending"
                        bridge._wq = _ByteQueue(maxsize=1)
                        bridge._wq.put_nowait('{"type":"Old"}')
                    ws._on_message(message)
                    self.assertGreater(bridge.generation(), 1)
                    following = {"type": "LogLine", "rawLine":
                                 "20|2026-09-26T01:00:01-05:00|40000001|Boss|5678|Next|"}
                    if stage != "buffered":
                        recovery.feed(json.dumps(following))
                    recovery._on_ready(bridge.generation())
                    recovery._try_start(True)
                    batch = [json.loads(raw) for raw in bridge._wq.get_nowait().splitlines()]
                    states = [item for item in batch
                              if item.get("type") == current["type"] and item != following]
                    self.assertEqual(states[-1], current)
                    self.assertEqual(states.count(current), 1)
                    if stage != "buffered":
                        self.assertEqual(batch.count(following), 1)
                        self.assertLess(batch.index(current), batch.index(following))

    def test_live_handoff_queues_events_once_and_keeps_them_until_acknowledged(self):
        for stage in ("live", "ending"):
            with self.subTest(stage=stage):
                bridge = TriggeventBridge()
                bridge._active = True
                bridge._gen = bridge._recovery_gen = bridge._catchup_gen = 1
                recovery = TriggeventRecovery(bridge, WSClient(), lambda: None)
                recovery._on_status(True, "Starting", 1)
                recovery._finish(1, None, "")
                bridge._wq.get_nowait()
                bridge._dispatch({"t": "recovery_checkpoint", "checkpoint": 1}, gen=1)
                bridge._wq.get_nowait()
                acknowledged = {"t": "recovered", "checkpoint": 2}
                if stage == "live":
                    bridge._dispatch(acknowledged, gen=1)
                second = ANCHOR.replace("1234|Cast", "5678|Next")
                recovery.feed(ANCHOR)
                recovery.feed(second)
                self.assertEqual(bridge._wq.get_nowait(), ANCHOR)
                self.assertEqual(bridge._wq.get_nowait(), second)
                if stage == "ending":
                    bridge._dispatch({"t": "recovered", "checkpoint": 1}, gen=1)
                    self.assertFalse(recovery._live)
                    self.assertEqual(recovery._pending, [ANCHOR, second])
                    bridge._dispatch(acknowledged, gen=1)
                self.assertTrue(recovery._live)
                self.assertTrue(bridge._wq.empty())
                self.assertEqual(recovery._pending, [])


class RecoveryConnectionLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.bridge = TriggeventBridge()
        self.bridge._active = True
        self.bridge._gen = self.bridge._recovery_gen = self.bridge._history_gen = 1
        self.ws = WSClient()
        self.recovery = TriggeventRecovery(self.bridge, self.ws, lambda: "/logs")
        self.recovery._on_status(True, "Starting", 1)
        self.addCleanup(self.recovery._progress_timer.stop)
        self.addCleanup(self.recovery._retry_timer.stop)
        self.starts = []

        def start():
            if self.bridge.is_active():
                return
            self.bridge._active = True
            self.bridge._gen += 1
            self.bridge._recovery_gen = self.bridge._history_gen = self.bridge._gen
            self.bridge._wq = _ByteQueue(maxsize=100)
            self.starts.append(self.bridge._gen)
            self.bridge.status.emit(True, "Starting", self.bridge._gen)

        patched = patch.object(self.bridge, "start", side_effect=start)
        patched.start()
        self.addCleanup(patched.stop)
        quiet = patch("nyaatriggers.triggevent_recovery._log")
        quiet.start()
        self.addCleanup(quiet.stop)

    def test_repeated_disconnects_retire_once_and_reconnect_starts_once(self):
        generation = self.bridge.generation()
        for _ in range(3):
            self.ws.status_changed.emit(False, "Disconnected")
        self.assertFalse(self.bridge.is_active())
        self.assertEqual(self.bridge.generation(), generation + 1)
        self.recovery._on_ready(generation)
        self.recovery._on_status(True, "Ready", generation)
        self.recovery._try_start(True)
        self.assertFalse(self.recovery._progress_timer.isActive())
        self.assertFalse(self.recovery._ready)
        self.assertEqual(self.starts, [])
        self.ws.status_changed.emit(True, "Connected")
        self.assertEqual(len(self.starts), 1)
        self.assertTrue(self.bridge.is_active())

    def test_exited_engine_restarts_once_on_next_connection_and_ignores_late_ready(self):
        self.recovery._ready = self.recovery._loading = self.recovery._live = True
        self.recovery._progress_timer.start()
        self.bridge._active = False
        self.bridge.status.emit(False, "Sidecar exited", self.bridge.generation())
        self.assertFalse(self.recovery._ready)
        self.assertFalse(self.recovery._loading)
        self.assertFalse(self.recovery._live)
        self.assertFalse(self.recovery._progress_timer.isActive())
        self.recovery._on_ready(self.bridge.generation())
        self.recovery._try_start(True)
        self.assertFalse(self.recovery._ready)
        self.assertEqual(self.starts, [])
        self.ws.status_changed.emit(False, "Disconnected")
        self.ws.status_changed.emit(True, "Connected")
        self.ws.status_changed.emit(True, "Connected")
        self.assertEqual(len(self.starts), 1)
        self.assertTrue(self.bridge.is_active())

    def test_offline_callout_toggles_preserve_the_independent_engine_and_one_reconnect(self):
        from nyaatriggers.ui.engines import EnginesMixin

        bridge = self.bridge

        class Host(EnginesMixin):
            _triggevent = bridge
            _triggevent_mode = False

            def _ensure_triggevent_bridge(self):
                return bridge

            def _update_automark_status_label(self):
                pass

            def _sync_custom_triggevent(self):
                pass

        self.ws.status_changed.emit(False, "Disconnected")
        host = Host()
        with patch.object(TriggeventBridge, "is_available", return_value=True):
            for enabled in (False, True, False):
                host._set_triggevent_enabled(enabled)
                self.assertEqual(host._triggevent_mode, enabled)
                self.assertTrue(self.bridge.is_active())
        self.assertEqual(len(self.starts), 1)
        self.recovery._on_ready(self.bridge.generation())
        self.recovery._try_start(True)
        self.assertFalse(self.recovery._live)
        self.assertTrue(self.bridge._wq.empty())
        self.ws.status_changed.emit(True, "Connected")
        self.assertEqual(len(self.starts), 2)
        self.assertFalse(host._triggevent_mode)


class NativeRecoveryExitTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix" and shutil.which("java") and shutil.which("xvfb-run")
                         and TriggeventBridge.is_available(), "Requires the Triggevent jar, Java and Xvfb")
    def test_feed_reconnect_restores_an_exited_native_engine_once(self):
        self.check_native_exit_recovery(reconnect=True)

    @unittest.skipUnless(os.name == "posix" and shutil.which("java") and shutil.which("xvfb-run")
                         and TriggeventBridge.is_available(), "Requires the Triggevent jar, Java and Xvfb")
    def test_healthy_feed_restores_an_exited_native_engine_and_repeated_speech(self):
        self.check_native_exit_recovery(reconnect=False)

    def check_native_exit_recovery(self, *, reconnect):
        from PyQt6.QtNetwork import QHostAddress
        from PyQt6.QtWebSockets import QWebSocketServer

        with ExitStack() as stack:
            home = stack.enter_context(tempfile.TemporaryDirectory(prefix="nyaa engine home "))
            stack.enter_context(patch.dict(os.environ, {
                "JAVA_TOOL_OPTIONS": f'-Duser.home="{home}"', "NYAA_AUTOMARK": "0"}))
            stack.enter_context(patch("nyaatriggers.diagnostics._LOG_FILE", Path(home) / "diagnostics.log"))
            stack.enter_context(patch("nyaatriggers.triggevent_bridge._log"))
            stack.enter_context(patch("nyaatriggers.triggevent_recovery._log"))
            bridge, ws = TriggeventBridge(), WSClient()
            recovery = TriggeventRecovery(bridge, ws, lambda: None)
            stack.callback(recovery._progress_timer.stop)
            stack.callback(recovery._retry_timer.stop)
            stack.callback(lambda: bridge.stop(wait=True))
            stack.callback(ws.disconnect_from)
            server = QWebSocketServer("recovery", QWebSocketServer.SslMode.NonSecureMode)
            self.assertTrue(server.listen(QHostAddress("127.0.0.1"), 0))
            stack.callback(server.close)
            peers, callouts, speech = [], [], []
            bridge.callout.connect(lambda *args: callouts.append(args))
            bridge.tts.connect(lambda *args: speech.append(args))

            def accept():
                peer = server.nextPendingConnection()
                peers.append(peer)

                def receive(raw):
                    if json.loads(raw).get("call") == "subscribe":
                        for frame in (
                                {"type": "ChangeZone", "zoneID": 0x553, "zoneName": "Raid"},
                                {"type": "ChangePrimaryPlayer", "charID": 0x10000001},
                                {"type": "LogLine", "rawLine": "00|"
                                 + datetime.now().astimezone().isoformat() + "|0038|Player|Anchor|0"}):
                            peer.sendTextMessage(json.dumps(frame))

                peer.textMessageReceived.connect(receive)

            def wait(predicate):
                deadline = time.monotonic() + 15
                while not predicate() and time.monotonic() < deadline:
                    QTest.qWait(10)
                self.assertTrue(predicate(), callouts)

            server.newConnection.connect(accept)
            url = f"ws://127.0.0.1:{server.serverPort()}/ws"
            bridge.start()
            ws.connect_to(url)
            wait(lambda: recovery._live)
            generation = bridge.generation()
            os.killpg(bridge._proc.pid, 9)
            wait(lambda: not bridge.is_active() and not recovery._ready)
            QTest.qWait(100)
            self.assertEqual(bridge.generation(), generation)
            if reconnect:
                ws.disconnect_from()
                ws.connect_to(url)
            wait(lambda: bridge.is_active() and recovery._live)
            self.assertEqual(bridge.generation(), generation + 1)
            self.assertEqual(len(peers), 2 if reconnect else 1)
            ws.status_changed.emit(True, "Connected")
            self.assertEqual(bridge.generation(), generation + 1)
            count = 1 if reconnect else 2
            for _ in range(count):
                line = ("20|" + datetime.now().astimezone().isoformat()
                        + "|40000001|Boss|C622|Light of Judgment|10000001|Player|5|100|100|0|0|0")
                peers[-1].sendTextMessage(json.dumps({"type": "LogLine", "rawLine": line}))
            wait(lambda: len(callouts) == count and len(speech) == count)
            QTest.qWait(100)
            self.assertEqual(len(callouts), count)
            self.assertEqual(len(speech), count)
            self.assertTrue(all(row[0] == speech[0][0] and row[1] == generation + 1 for row in speech))
            for peer in peers:
                peer.abort()


class CombatantSnapshotTests(unittest.TestCase):
    def test_replay_keeps_the_current_roster_only_until_a_new_zone_boundary(self):
        ws = WSClient()
        zone = "01|2026-09-26T01:00:00Z|553|Dancing Mad (Ultimate)|"
        ws._on_message(zone)
        full = ws._combatant_tag("allCombatants")
        partial = ws._combatant_tag("specificCombatants")
        boss = {"ID": 0x40000001, "CurrentHP": 100}
        ws._on_message(json.dumps({"rseq": partial, "combatants": [boss]}))
        replay = ReplayCombatants()
        seed = replay.normalize_line(ws.capture_context()[0].seed())
        self.assertEqual(json.loads(seed)["combatants"], [boss])
        late = json.dumps({"rseq": full, "combatants": [{**boss, "CurrentHP": 200}]})
        self.assertEqual(json.loads(replay.normalize_line(late))["combatants"], [boss])
        ws._on_message(zone)
        self.assertEqual(json.loads(ws.capture_context()[0].seed())["combatants"], [boss])
        ws._on_message(zone.replace("01:00:00", "01:01:00"))
        self.assertIsNone(replay.normalize_line(ws.capture_context()[0].seed()))
        self.assertIsNone(replay.normalize_line(late))

    def test_specific_replies_preserve_full_snapshots_and_reach_raw_consumers(self):
        ws = WSClient()
        snapshots, raw = [], []
        ws.combatants.connect(snapshots.append)
        ws.raw_message.connect(raw.append)
        player = {"ID": 0x10000001, "Name": "Player", "CurrentHP": 50000}
        boss = {"ID": 0x40000001, "Name": "Boss", "CurrentHP": 1000000}
        full = json.dumps({"rseq": "allCombatants", "combatants": [player, boss]})
        partial = json.dumps({"rseq": "specificCombatants", "combatants": [boss]})
        ws._on_message(full)
        ws._on_message(partial)
        self.assertEqual(raw, [full, partial])
        self.assertEqual([c["id"] for c in snapshots[-1]["list"]],
                         [player["ID"], boss["ID"]])
        ws._on_message(json.dumps({"rseq": "specificCombatants", "combatants": []}))
        self.assertEqual([c["id"] for c in snapshots[-1]["list"]],
                         [player["ID"], boss["ID"]])
        ws._on_message(json.dumps({"rseq": "allCombatants", "combatants": [player]}))
        self.assertEqual([c["id"] for c in snapshots[-1]["list"]], [player["ID"]])
        ws._on_message(json.dumps({"type": "combatants", "combatants": []}))
        self.assertEqual(snapshots[-1]["list"], [])

    @unittest.skipUnless(os.name == "posix" and shutil.which("mono") and shutil.which("xvfb-run")
                         and triggernometry_bridge._find_exe(), "Requires the Triggernometry host, Mono and Xvfb")
    def test_specific_boss_reply_does_not_erase_triggernometry_player_hp(self):
        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            packs, runtime = root / "packs", root / "runtime"
            packs.mkdir()
            runtime.mkdir()
            document = PackDocument(packs / "player.xml")
            trigger = document.add_trigger()
            trigger.set("RegularExpression", r"PROBE (?<label>\w+)")
            ET.SubElement(trigger.find("Actions"), "Action", OrderNumber="1", ActionType="UseTTS",
                          Asynchronous="False", UseTTSTextExpression="${label} hp ${_me.currenthp}")
            document.save()
            stack.enter_context(patch.object(triggernometry_bridge, "_rundata_dir", return_value=runtime))
            stack.enter_context(patch.object(triggernometry_bridge, "_packs_dir", return_value=packs))
            stack.enter_context(patch.object(triggernometry_bridge, "_make_bundled_mono_executable"))
            stack.enter_context(patch.object(triggernometry_bridge, "_log"))
            bridge = triggernometry_bridge.TriggernometryBridge()
            ws = WSClient()
            ws.combatants.connect(bridge.feed_combatants)
            ws.log_line.connect(bridge.feed_log)
            inventory, speech = [], []
            bridge.inventory.connect(lambda *args: inventory.append(args))
            bridge.tts.connect(lambda text, _generation: speech.append(text))
            stack.callback(lambda: bridge.stop(wait=True))
            bridge.start()

            def wait(predicate):
                end = time.monotonic() + 10
                while not predicate() and time.monotonic() < end:
                    QTest.qWait(10)
                self.assertTrue(predicate(), speech)

            def probe(label):
                ws._on_message(json.dumps({"type": "LogLine", "rawLine":
                    f"00|2026-09-26T01:00:00-05:00|0038|Tester|PROBE {label}|checksum"}))
                wait(lambda: any(text.startswith(label + " hp") for text in speech))

            wait(lambda: bool(inventory))
            ws._on_message(json.dumps({"type": "ChangePrimaryPlayer", "charID": 0x10000001}))
            ws._on_message(json.dumps({"rseq": "allCombatants", "combatants": [
                {"ID": 0x10000001, "Name": "Player", "CurrentHP": 50000},
                {"ID": 0x40000001, "Name": "Boss", "CurrentHP": 1000000}]}))
            probe("before")
            self.assertEqual(speech[-1], "before hp 50000")
            ws._on_message(json.dumps({"rseq": "specificCombatants", "combatants": [
                {"ID": 0x40000001, "Name": "Boss", "CurrentHP": 900000}]}))
            probe("after")
            self.assertEqual(speech[-1], "after hp 50000")


class TriggernometryOverflowTests(unittest.TestCase):

    @unittest.skipUnless(os.name == "posix" and shutil.which("mono") and shutil.which("xvfb-run")
                         and triggernometry_bridge._find_exe(), "Requires the Triggernometry host, Mono and Xvfb")
    def test_real_host_overflow_restores_disabled_calls_edits_and_combat_state(self):
        from tests.test_triggernometry_connection import Host

        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            packs, runtime = root / "packs", root / "runtime"
            packs.mkdir()
            runtime.mkdir()
            document = PackDocument(packs / "overflow.xml")
            for name, pattern, text in (("Disabled", "DISABLED", "disabled call"),
                                        ("Control", r"CONTROL (?<label>\w+)", "original ${label}")):
                trigger = document.add_trigger()
                trigger.set("Name", name)
                trigger.set("RegularExpression", pattern)
                ET.SubElement(trigger.find("Actions"), "Action", OrderNumber="1", ActionType="UseTTS",
                              Asynchronous="False", UseTTSTextExpression=text)
            document.save()
            stack.enter_context(patch.object(triggernometry_bridge, "_rundata_dir", return_value=runtime))
            stack.enter_context(patch.object(triggernometry_bridge, "_packs_dir", return_value=packs))
            stack.enter_context(patch.object(triggernometry_bridge, "_make_bundled_mono_executable"))
            stack.enter_context(patch.object(triggernometry_bridge, "_log"))
            stack.enter_context(patch.object(triggernometry_bridge, "log_drop"))
            host = Host()
            host._connected = True
            edits, definitions, speech = {}, [], []
            host._callout_edits_for = lambda _source: edits

            def inventory(payload, generation):
                definitions[:] = json.loads(payload)
                control = next(item for item in definitions if item["name"] == "Control")
                edits[control["id"]] = "edited ${label} ${_incombat}"
                host._replay_triggernometry_callout_edits()
                host.inventory.append(generation)

            host._on_triggernometry_inventory = inventory
            stack.enter_context(patch("nyaatriggers.ui.engines.speak",
                                      side_effect=lambda text, **_kwargs: speech.append(text)))
            host._ws._on_message('{"type":"InCombat","inACTCombat":true,"inGameCombat":true}')
            host._set_triggernometry_enabled(True)
            bridge = host._triggernometry
            stack.callback(lambda: bridge.stop(wait=True))

            def wait(predicate):
                end = time.monotonic() + 10
                while not predicate() and time.monotonic() < end:
                    QTest.qWait(10)
                self.assertTrue(predicate(), speech)

            def line(text):
                host._ws._on_message(json.dumps({"type": "LogLine", "rawLine":
                    f"00|2026-09-26T01:00:00-05:00|0038|Tester|{text}|checksum"}))

            wait(lambda: bool(host.inventory))
            line("CONTROL before")
            line("DISABLED")
            wait(lambda: "edited before 1" in speech and "disabled call" in speech)
            generation = bridge.generation()
            disabled = next(item["id"] for item in definitions if item["name"] == "Disabled")
            host._triggernometry_disabled = {disabled}
            bridge._wq._maxbytes = 1
            bridge.set_disabled([disabled])
            self.assertEqual(bridge.generation(), generation)
            wait(lambda: len(host.inventory) == 2)
            self.assertGreater(bridge.generation(), generation)
            self.assertTrue(bridge.is_active())
            line("DISABLED")
            line("CONTROL after")
            wait(lambda: "edited after 1" in speech)
            QTest.qWait(100)
            self.assertEqual(speech.count("disabled call"), 1)
            self.assertIn(disabled, bridge._disabled)


class TriggernometryZoneTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix" and shutil.which("mono") and shutil.which("xvfb-run")
                         and triggernometry_bridge._find_exe(), "Requires the Triggernometry host, Mono and Xvfb")
    def test_reconnect_waits_for_current_zone_and_known_id_only_restarts_restore_it(self):
        from tests.test_triggernometry_connection import Host

        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            packs, runtime = root / "packs", root / "runtime"
            packs.mkdir()
            runtime.mkdir()
            document = PackDocument(packs / "zones.xml")
            probe = document.add_trigger()
            probe.set("Name", "Zone probe")
            probe.set("RegularExpression", r"PROBE (?<label>\w+)")
            ET.SubElement(probe.find("Actions"), "Action", OrderNumber="1", ActionType="UseTTS",
                          Asynchronous="False", UseTTSTextExpression="${label} zone ${_ffxivzoneid}")
            old_document = PackDocument(packs / "old-zone.xml")
            old_document.root.find("ExportedFolder").attrib.update(
                FFXIVZoneFilterEnabled="True", FfxivZoneFilterRegularExpression="^1363$")
            old = old_document.add_trigger()
            old.attrib.update(Name="Old duty", RegularExpression="OLD DUTY")
            ET.SubElement(old.find("Actions"), "Action", OrderNumber="1", ActionType="UseTTS",
                          Asynchronous="False", UseTTSTextExpression="Old duty callout")
            document.save()
            old_document.save()
            stack.enter_context(patch.object(triggernometry_bridge, "_rundata_dir", return_value=runtime))
            stack.enter_context(patch.object(triggernometry_bridge, "_packs_dir", return_value=packs))
            stack.enter_context(patch.object(triggernometry_bridge, "_make_bundled_mono_executable"))
            stack.enter_context(patch.object(triggernometry_bridge, "_log"))
            host = Host()
            speech = []
            stack.enter_context(patch("nyaatriggers.ui.engines.speak",
                                      side_effect=lambda text, **_kwargs: speech.append(text)))
            host._current_zone = "Dancing Mad"
            host._current_zone_id = 1363
            host._awaiting_zone_metadata = False
            host._mute_until_zone = False
            host._refresh_zone_column = lambda: None
            host._redetect_zone_fight = lambda: None
            host._ws.zone_changed.connect(host._on_ws_zone_changed)
            host._ws.status_changed.emit(True, "Connected")
            host._set_triggernometry_enabled(True)
            bridge = host._triggernometry
            stack.callback(lambda: bridge.stop(wait=True))

            def wait(predicate):
                end = time.monotonic() + 10
                while not predicate() and time.monotonic() < end:
                    QTest.qWait(10)
                self.assertTrue(predicate(), speech)

            def line(text):
                host._ws._on_message(json.dumps({"type": "LogLine", "rawLine":
                    f"00|2026-09-26T01:00:00-05:00|0038|Tester|{text}|checksum"}))

            def probe_zone(label, zone):
                line("PROBE " + label)
                wait(lambda: any(text.startswith(label + " zone ") for text in speech))
                self.assertIn(f"{label} zone {zone}", speech)

            wait(lambda: len(host.inventory) == 1)
            probe_zone("known", 1363)
            for data, label in (({"zoneID": 1363, "zoneName": "絶妖星乱舞"}, "numbered"),
                                ({"zoneName": "Dancing Mad (Ultimate)"}, "alias")):
                host._ws._on_message(json.dumps({"type": "ChangeZone", **data}))
                self.assertEqual(host._current_zone_id, 1363)
                probe_zone(label, 1363)
            host._ws._on_disconnected()
            self.assertTrue(host._awaiting_zone_metadata)
            self.assertEqual(host._ws.state_snapshot(), ())
            host._ws.status_changed.emit(True, "Connected")
            wait(lambda: len(host.inventory) == 2)
            line("OLD DUTY")
            probe_zone("unknown", 0)
            self.assertNotIn("Old duty callout", speech)
            host._ws._on_message('{"type":"ChangeZone","zoneID":200}')
            probe_zone("confirmed", 200)
            self.assertEqual(host._current_zone, "")
            self.assertEqual(host._current_zone_id, 200)
            self.assertFalse(host._awaiting_zone_metadata)
            host._set_triggernometry_enabled(False)
            host._set_triggernometry_enabled(True)
            wait(lambda: len(host.inventory) == 3)
            probe_zone("idonly", 200)


class TriggernometryStartupTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix" and shutil.which("mono") and shutil.which("xvfb-run")
                         and triggernometry_bridge._find_exe(), "Requires the Triggernometry host, Mono and Xvfb")
    def test_saved_text_and_empty_edits_apply_before_first_startup_and_reconnect_events(self):
        from tests.test_triggernometry_connection import Host

        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            packs, runtime = root / "packs", root / "runtime"
            packs.mkdir()
            runtime.mkdir()
            document = PackDocument(packs / "startup.xml")
            edits, disabled = {}, set()
            for pattern, original, edited in ((r"PROBE (?<label>\w+)", "original ${label}", "edited ${label}"),
                                              ("MUTED", "unwanted call", ""),
                                              ("DISABLED", "disabled original", "disabled edit")):
                trigger = document.add_trigger()
                trigger.set("RegularExpression", pattern)
                ET.SubElement(trigger.find("Actions"), "Action", OrderNumber="1", ActionType="UseTTS",
                              Asynchronous="False", UseTTSTextExpression=original)
                callout_id = trigger.get("Id") + "#0"
                edits[callout_id] = edited
                if pattern.startswith("PROBE"):
                    ET.SubElement(trigger.find("Actions"), "Action", OrderNumber="2",
                                  ActionType="Placeholder", Asynchronous="False", ExecutionDelayExpression="600")
                    ET.SubElement(trigger.find("Actions"), "Action", OrderNumber="3", ActionType="UseTTS",
                                  Asynchronous="False", UseTTSTextExpression="late ${label}")
                elif pattern == "DISABLED":
                    disabled.add(callout_id)
            document.save()
            stack.enter_context(patch.object(triggernometry_bridge, "_rundata_dir", return_value=runtime))
            stack.enter_context(patch.object(triggernometry_bridge, "_packs_dir", return_value=packs))
            stack.enter_context(patch.object(triggernometry_bridge, "_make_bundled_mono_executable"))
            stack.enter_context(patch.object(triggernometry_bridge, "_log"))
            host = Host()
            host._connected = True
            host._triggernometry_disabled = disabled
            host._callout_edits_for = lambda _source: edits
            host._on_triggernometry_inventory = lambda *_args: host._replay_triggernometry_callout_edits()
            bridge = host._ensure_triggernometry_bridge()
            stack.callback(lambda: bridge.stop(wait=True))
            received = threading.Event()
            native, delivered = [], []

            def from_reader(text, _generation):
                native.append(text)
                if text.endswith(("first", "reconnect")):
                    received.set()

            bridge.tts.connect(from_reader, Qt.ConnectionType.DirectConnection)
            stack.enter_context(patch("nyaatriggers.ui.engines.speak",
                                      side_effect=lambda text, **_kwargs: delivered.append(text)))
            host._set_triggernometry_enabled(True)
            for label in ("first", "reconnect"):
                received.clear()
                for text in ("MUTED", "DISABLED", "PROBE " + label):
                    host._ws._on_message(json.dumps({"type": "LogLine", "rawLine":
                        f"00|2026-09-26T01:00:00-05:00|0038|Tester|{text}|checksum"}))
                self.assertTrue(received.wait(10), native)
                self.assertEqual(native[-1], "edited " + label)
                self.assertNotIn("unwanted call", native)
                self.assertFalse(any(text.startswith("disabled") for text in native))
                QTest.qWait(100)
                self.assertEqual(delivered[-1], "edited " + label)
                generation = bridge.generation()
                host._set_triggernometry_enabled(True)
                self.assertEqual(bridge.generation(), generation)
                end = time.monotonic() + 3
                while "late " + label not in delivered and time.monotonic() < end:
                    QTest.qWait(10)
                self.assertEqual(delivered.count("late " + label), 1)
                if label == "first":
                    host._ws._on_disconnected()
                    host._ws.status_changed.emit(True, "Connected")
            self.assertEqual(delivered, ["edited first", "late first", "edited reconnect", "late reconnect"])


class CactbotEndpointTests(unittest.TestCase):
    def setUp(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from PyQt6 import QtCore
        from PyQt6.QtWidgets import QLineEdit
        from nyaatriggers.cactbot_reader import CactbotReader
        from nyaatriggers.ui.connection import ConnectionMixin
        from nyaatriggers.ui.engines import EnginesMixin

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.pages = []

        def page(*_args):
            result = Mock()
            self.pages.append(result)
            return result

        engine = SimpleNamespace(QWebEnginePage=page, QWebEngineProfile=Mock(),
                                 QWebEngineScript=Mock(), QWebEngineSettings=Mock())
        self.stack.enter_context(patch.dict(sys.modules, {
            "PyQt6.QtWebEngineCore": engine,
            "PyQt6.QtWebChannel": SimpleNamespace(QWebChannel=Mock())}))
        file = self.stack.enter_context(patch.object(QtCore, "QFile"))
        file.return_value.readAll.return_value = b""

        class Host(ConnectionMixin, EnginesMixin):
            def _ensure_cactbot_reader(self):
                return self._cactbot_reader

        self.host = host = Host()
        host._connected = False
        host._settings = {}
        host._url_edit = QLineEdit("ws://localhost:10501/ws")
        host._cactbot_mode = False
        host._cactbot_teardown = False
        host._cactbot_disabled = {"muted"}
        host._cactbot_reader = CactbotReader()
        self.addCleanup(host._cactbot_reader.stop)
        host._cactbot_reader.status.connect(host._on_cactbot_status)
        host._ws = Mock()
        host._save_settings = Mock()
        host._set_cactbot_button = Mock()
        host._set_triggers_enabled = Mock()
        host._load_timeline_for_zone = Mock()
        host._match_zone = ""
        host._set_cactbot_enabled(True)

    def test_connect_moves_enabled_reader_and_rejects_old_page_output(self):
        host = self.host
        reader = host._cactbot_reader
        old_bridge = reader._bridge
        speech = []
        reader.tts.connect(speech.append)
        old_bridge.relay.emit("say", '{"text":"Original feed"}')
        host._url_edit.setText("ws://localhost:10502/ws")
        host._toggle_connection()
        self.assertEqual(len(self.pages), 2)
        self.assertEqual(reader.websocket_url(), "ws://localhost:10502/ws")
        self.assertTrue(host._cactbot_mode)
        self.assertEqual(reader._disabled, {"muted"})
        old_bridge.relay.emit("say", '{"text":"Old feed leak"}')
        reader._bridge.relay.emit("say", '{"text":"New feed"}')
        self.assertEqual(speech, ["Original feed", "New feed"])
        host._ws.connect_to.assert_called_once_with("ws://localhost:10502/ws")
        host._set_triggers_enabled.assert_not_called()

    def test_failed_reader_retarget_restores_local_callouts(self):
        host = self.host
        host._url_edit.setText("ws://localhost:10502/ws")
        with patch.object(host._cactbot_reader, "start", side_effect=RuntimeError("load failed")):
            host._toggle_connection()
        self.assertFalse(host._cactbot_mode)
        self.assertFalse(host._cactbot_reader.is_active())
        host._set_triggers_enabled.assert_called_once_with(True)
        host._ws.connect_to.assert_called_once_with("ws://localhost:10502/ws")


if __name__ == "__main__":
    unittest.main()
