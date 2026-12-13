from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PyQt6.QtCore import QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication
from nyaatriggers.triggevent_bridge import TriggeventBridge, _ByteQueue
from nyaatriggers.triggevent_recovery import TriggeventRecovery
from nyaatriggers.ws_client import WSClient


def slow_history():
    app = QApplication.instance() or QApplication([])
    diagnostics, progress = [], []
    with tempfile.TemporaryDirectory(prefix="nyaa-protocol-test-") as temp:
        stamp = datetime.now(timezone.utc) - timedelta(seconds=30)
        anchor = f"00|{(stamp + timedelta(seconds=3)).isoformat()}|0038|Player|Anchor|0"
        history = [
            f"01|{stamp.isoformat()}|553|Raid|0",
            f"03|{stamp.isoformat()}|10000001|Player|15|64|0|0|World|0|0|10000|10000|10000|10000|0|0|100|100|0|0|0",
            "00|invalid|0038|Player|Damaged line|0",
            f"20|{(stamp + timedelta(seconds=1)).isoformat()}|40000001|Boss|NOT_HEX|Bad cast|10000001|Player|3|100|100|0|0|0",
            f"00|{(stamp + timedelta(seconds=2)).isoformat()}|0038|Player|Later valid line|0",
        ]
        path = Path(temp) / "Network_test.log"
        path.write_text("\n".join(history) + "\n")
        bridge = TriggeventBridge()
        ws = WSClient()
        recovery = TriggeventRecovery(bridge, ws, lambda: temp)
        bridge.recovery_progress.connect(lambda message, generation: progress.append(message))
        backlog = json.dumps({"type": "LogLine", "rawLine":
                             f"00|{(stamp + timedelta(seconds=4)).isoformat()}|0038|Player|During restore|0"})
        damaged_backlog = json.dumps({"type": "LogLine", "rawLine":
                                     f"20|{(stamp + timedelta(seconds=4)).isoformat()}|40000001|Boss|NOT_HEX|Bad cast|10000001|Player|3|100|100|0|0|0"})

        def while_loading(generation):
            recovery.feed(backlog)
            recovery.feed(damaged_backlog)
            assert not recovery._live
            QTimer.singleShot(750, lambda: path.write_text("\n".join(history + [anchor]) + "\n"))

        bridge.ready.connect(while_loading)
        with patch.dict(os.environ, {"NYAA_AUTOMARK": "0"}), \
                patch("nyaatriggers.triggevent_bridge._log", side_effect=diagnostics.append), \
                patch("nyaatriggers.triggevent_recovery._log", side_effect=diagnostics.append), \
                patch.object(bridge, "catch_up", wraps=bridge.catch_up) as catch_up:
            try:
                bridge.start()
                ws._on_message(json.dumps({"type": "ChangeZone", "zoneID": 0x553, "zoneName": "Raid"}))
                ws._on_message(json.dumps({"type": "ChangePrimaryPlayer", "charID": 0x10000001, "charName": "Player"}))
                ws._on_message(anchor)
                for _ in range(1200):
                    if recovery._live:
                        break
                    QTest.qWait(25)
                assert recovery._live, "Recovery did not acknowledge the live handoff"
                assert any(backlog in call.args[0] for call in catch_up.call_args_list), "Input bypassed catch-up"
                assert [message["t"] for message in progress] == ["recovery_checkpoint", "recovery_checkpoint", "recovered"], progress
                assert [message["checkpoint"] for message in progress] == [1, 2, 3], progress
                assert progress[-1]["status"] == "degraded", progress
                assert [message["skipped"] for message in progress] == [2, 3, 3], progress
                assert any("restored 4 historical events, skipped 2" in line for line in diagnostics), diagnostics
                assert not any("command error:" in line or "feed error:" in line for line in diagnostics), diagnostics
            except BaseException:
                print("\n".join(diagnostics))
                raise
            finally:
                bridge.stop(wait=True)
    print("PASS real bridge catch-up during slow history loading and degraded history acknowledgement")


def queue_pressure():
    app = QApplication.instance() or QApplication([])
    bridge = TriggeventBridge()
    ws = WSClient()
    recovery = TriggeventRecovery(bridge, ws, lambda: None)
    diagnostics, calls, overflow_generations = [], [], []
    bridge.callout.connect(lambda text, severity, generation: calls.append((text, generation)))
    bridge.feed_overflow.connect(overflow_generations.append)
    catch_up = bridge.catch_up
    first_generation = None

    def flood():
        frame = json.dumps({"type": "LogLine", "rawLine":
                            f"00|{datetime.now(timezone.utc).isoformat()}|0038|Player|Pressure|0"})
        for _ in range(10000):
            recovery.feed(frame)
        recovery.feed(frame)

    def stall_handoff(frames, checkpoint, *, finish=False):
        nonlocal first_generation
        if finish and first_generation is None:
            first_generation = bridge.generation()
            # Leave the writer waiting on its old queue to reproduce stalled stdin.
            bridge._wq = _ByteQueue(10000)
            queued = catch_up(frames, checkpoint, finish=finish)
            QTimer.singleShot(0, flood)
            return queued
        return catch_up(frames, checkpoint, finish=finish)

    with patch.dict(os.environ, {"NYAA_AUTOMARK": "0"}), \
            patch("nyaatriggers.triggevent_bridge._log", side_effect=diagnostics.append), \
            patch("nyaatriggers.triggevent_recovery._log", side_effect=diagnostics.append), \
            patch.object(bridge, "catch_up", side_effect=stall_handoff):
        try:
            bridge.start()
            ws._on_message(json.dumps({"type": "ChangeZone", "zoneID": 0x553, "zoneName": "Raid"}))
            ws._on_message(json.dumps({"type": "ChangePrimaryPlayer", "charID": 0x10000001, "charName": "Player"}))
            ws._on_message(json.dumps({"type": "LogLine", "rawLine":
                                       f"00|{datetime.now(timezone.utc).isoformat()}|0038|Player|Anchor|0"}))
            for _ in range(1200):
                if recovery._live:
                    break
                QTest.qWait(25)
            assert overflow_generations == [first_generation], overflow_generations
            assert recovery._live and bridge.generation() != first_generation, "Overflow stranded recovery"
            bridge.feed(json.dumps({"type": "LogLine", "rawLine":
                                    f"20|{datetime.now(timezone.utc).isoformat()}|40000001|Boss|C622|Light of Judgment|10000001|Player|5|100|100|0|0|0"}))
            for _ in range(200):
                if calls:
                    break
                QTest.qWait(25)
            assert len(calls) == 1 and calls[0][1] == bridge.generation(), calls
            assert not any("command error:" in line or "feed error:" in line for line in diagnostics), diagnostics
        except BaseException:
            print("\n".join(diagnostics))
            raise
        finally:
            bridge.stop(wait=True)
    print("PASS production queue overflow restarts recovery and delivers the next live callout")


def midpull_startup():
    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory(prefix="nyaa-midpull-startup-") as temp:
        stamp = datetime.now(timezone.utc) - timedelta(seconds=30)
        zone = f"01|{stamp.isoformat()}|553|Raid|0"
        player = (f"03|{stamp.isoformat()}|10000001|Player|15|64|0|0|World|0|0|"
                  "10000|10000|10000|10000|0|0|100|100|0|0|0")
        historical = (f"20|{(stamp + timedelta(seconds=1)).isoformat()}|40000001|Boss|C622|"
                      "Light of Judgment|10000001|Player|5|100|100|0|0|0")
        anchor = f"00|{(stamp + timedelta(seconds=15)).isoformat()}|0038|Player|Mid-pull anchor|0"
        (Path(temp) / "Network_test.log").write_text("\n".join([zone, player, historical, anchor]) + "\n")
        bridge, ws = TriggeventBridge(), WSClient()
        recovery = TriggeventRecovery(bridge, ws, lambda: temp)
        displays, speech, diagnostics, progress = [], [], [], []
        bridge.callout.connect(lambda text, severity, generation: displays.append(text))
        bridge.tts.connect(lambda text, generation: speech.append(text))
        bridge.recovery_progress.connect(lambda message, generation: progress.append(message))
        with patch.dict(os.environ, {"NYAA_AUTOMARK": "0"}), \
                patch("nyaatriggers.triggevent_bridge._log", side_effect=diagnostics.append), \
                patch("nyaatriggers.triggevent_recovery._log", side_effect=diagnostics.append):
            try:
                bridge.start()
                ws._on_message(json.dumps({"type": "ChangeZone", "zoneID": 0x553, "zoneName": "Raid"}))
                ws._on_message(json.dumps({"type": "ChangePrimaryPlayer", "charId": "268435457", "charName": "Player"}))
                ws._on_message(json.dumps({"type": "InCombat", "inACTCombat": True, "inGameCombat": True}))
                ws._on_message(json.dumps({"type": "LogLine", "rawLine": anchor}))
                for _ in range(1200):
                    if recovery._live:
                        break
                    QTest.qWait(25)
                assert recovery._live, "Mid-pull startup did not catch up"
                assert progress[-1]["status"] == "complete", progress
                assert not any("actWsPlayerChange" in line for line in diagnostics), diagnostics
                assert not displays and not speech, (displays, speech)
                current = historical.replace((stamp + timedelta(seconds=1)).isoformat(),
                                             datetime.now(timezone.utc).isoformat())
                ws._on_message(json.dumps({"type": "broadcast", "msgtype": "LogLine", "msg": current}))
                for _ in range(200):
                    if speech:
                        break
                    QTest.qWait(25)
                assert len(speech) == 1, speech
                assert len(displays) == 1, displays
            except BaseException:
                print("\n".join(diagnostics))
                raise
            finally:
                bridge.stop(wait=True)
    print("PASS mid-pull startup skips historical speech and resumes the next live callout")


def live_raw_world_state():
    app = QApplication.instance() or QApplication([])
    bridge, ws = TriggeventBridge(), WSClient()
    recovery = TriggeventRecovery(bridge, ws, lambda: None)
    events, logs, captured = [], [], []
    ws.log_line.connect(logs.append)
    ws.raw_message.connect(captured.append)

    def observe(message, *, gen):
        if message.get("event") == "engine_event":
            events.append(message)
        return message

    with patch.dict(os.environ, {"NYAA_AUTOMARK": "0"}), \
            patch("nyaatriggers.triggevent_bridge.record_engine", side_effect=observe):
        try:
            bridge.start()
            ws._on_message(json.dumps({"type": "ChangeZone", "zoneID": 0x554, "zoneName": "Previous"}))
            ws._on_message(json.dumps({"type": "ChangePrimaryPlayer", "charID": 0x10000001, "charName": "Old"}))
            ws._on_message(f"00|{datetime.now(timezone.utc).isoformat()}|0038|Old|Anchor|0")
            for _ in range(1200):
                if recovery._live:
                    break
                QTest.qWait(25)
            assert recovery._live, "Recovery did not acknowledge the live handoff"

            stamp = datetime.now(timezone.utc).isoformat()
            zone = f"01|{stamp}|553|Raid|0"
            player = f"02|{stamp}|10000002|Player|0"
            cast = (f"20|{stamp}|40000001|Boss|C622|Light of Judgment|10000002|Player|"
                    "5|100|100|0|0|0")
            packets = [json.dumps({"type": "broadcast", "msgtype": "LogLine", "msg": zone}),
                       zone, json.dumps({"type": "LogLine", "raw_line": player}),
                       json.dumps({"type": "logline", "line": player.split("|")}),
                       json.dumps({"type": "LogLine", "rawLine": cast})]
            for packet in packets:
                ws._on_message(packet)
            for _ in range(200):
                if any(event["event_kind"] == "cast" for event in events):
                    break
                QTest.qWait(25)
            assert [event["zone_id"] for event in events if event["event_kind"] == "zone"] == [0x553], events
            assert [event["on_player"] for event in events if event["event_kind"] == "cast"] == [True], events
            assert logs[-5:] == [zone, zone, player, player, cast], logs
            assert captured[-5:] == packets, captured
        finally:
            bridge.stop(wait=True)
    print("PASS raw zones and players update live Triggevent in feed order without changing capture")


if __name__ == "__main__":
    slow_history()
    queue_pressure()
    midpull_startup()
    live_raw_world_state()
