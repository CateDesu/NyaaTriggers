from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from tests.test_callout_review_fixes import Host
from nyaatriggers import app_common as ac
from nyaatriggers.main_window import MainWindow
from nyaatriggers.sequential import SequentialRunner
from nyaatriggers.status_timer import StatusTimerRunner
from nyaatriggers.timeline_engine import TimelineEngine
from nyaatriggers.timeline_parser import parse
from nyaatriggers.trigger_dialog import TriggerDialog
from nyaatriggers.trigger_engine import Trigger
from nyaatriggers.ui.automarkers_tab import AutomarkersTabMixin
from nyaatriggers.ui.connection import ConnectionMixin


class CalloutBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.host = Host([1000.0])
        self.host._fire = Mock()
        self.host._norm_hex = AutomarkersTabMixin._norm_hex
        self.host._automark_pairs.tracked = frozenset()
        self.host._umad_chain_line = lambda fields: None
        self.host._umad_gaze_line = lambda fields: None
        self.addCleanup(self.host._clear_status_timers)
        self.addCleanup(self.host._clear_seq_runners)

    def gain(self, duration="30", count="1", target="10000001"):
        fields = ["26", "ts", "ABC", "Status", duration,
                  "40000001", "Boss", target, "Player", count]
        self.host._dispatch_log_line(fields, "|".join(fields))

    def status_trigger(self, **kwargs):
        trigger = Trigger(log_type="26", ability_id="ABC", expiry_warn_s=5,
                          cooldown_s=0, **kwargs)
        self.host._triggers = [trigger]
        return trigger

    def test_disabled_status_warning_stays_cancelled_after_reenable(self):
        trigger = self.status_trigger()
        self.gain()
        runner, = self.host._status_timers
        self.host._set_trigger_enabled(trigger, False)
        self.host._set_trigger_enabled(trigger, True)
        self.assertFalse(self.host._status_timers)
        runner._fire()
        self.host._fire.assert_not_called()

    def test_filtered_status_refresh_cancels_the_previous_warning(self):
        for limits, duration, count in (({"duration_max": 40}, "60", "1"),
                                        ({"count_max": 1}, "30", "2"),
                                        ({}, "unknown", "1")):
            with self.subTest(limits=limits, duration=duration, count=count):
                self.host._clear_status_timers()
                self.status_trigger(**limits)
                self.gain()
                self.assertEqual(len(self.host._status_timers), 1)
                self.gain(duration, count)
                self.assertFalse(self.host._status_timers)
                self.host._fire.assert_not_called()

    def test_other_targets_do_not_cancel_a_status_warning(self):
        self.status_trigger(duration_max=40)
        self.gain()
        runner, = self.host._status_timers
        self.gain("60", target="10000002")
        self.assertEqual(self.host._status_timers, [runner])

    def test_reentering_the_same_zone_cancels_old_callouts(self):
        self.host.prepare_zone()
        self.status_trigger()
        self.gain()
        self.host._triggers.append(Trigger(ability_id="1234", delay_s=10))
        self.host.dispatch("1234", kind="20")
        self.assertEqual(len(self.host._seq_runners), 1)
        self.host.raw_zone("Old Arena", "64")
        self.assertFalse(self.host._status_timers)
        self.assertFalse(self.host._seq_runners)

    def test_repeated_zone_metadata_keeps_current_warnings(self):
        self.host.prepare_zone()
        self.status_trigger()
        self.gain()
        runner, = self.host._status_timers
        self.host._apply_zone("Old Arena", 100)
        self.assertEqual(self.host._status_timers, [runner])

    def test_primary_player_metadata_replaces_the_automarker_identity(self):
        host = SimpleNamespace(_me_id="10000001", _me_name="Player", _dps_meter=Mock())
        ConnectionMixin._on_ws_primary_player(host, 0x10000002, "Player")
        self.assertTrue(AutomarkersTabMixin._is_me_actor(host, "10000002", "Player"))
        self.assertFalse(AutomarkersTabMixin._is_me_actor(host, "10000001", "Player"))

    def test_local_controls_stop_local_timelines_and_preserve_cactbot_timelines(self):
        for cactbot in (False, True):
            for action in ("_toggle_global_local", "_reset_all_to_default", "_set_local_enabled"):
                with self.subTest(cactbot=cactbot, action=action):
                    host = self.host
                    host._cactbot_mode = cactbot
                    host._global_local_on_flag = True
                    host._official_ids = set()
                    host._engine_inventory = []
                    host._src_collapsed = {}
                    host._refresh_table = lambda: None
                    host._update_fight_controls = lambda: None
                    host._timeline = TimelineEngine(host)
                    host._timeline.load(parse('30 "Raidwide"'))
                    host._timeline.start()
                    self.addCleanup(host._timeline.reset)
                    host.frames.clear()
                    if action == "_set_local_enabled":
                        host._set_local_enabled(False)
                    else:
                        getattr(host, action)()
                    self.assertEqual(host._timeline.is_active(), cactbot)
                    if cactbot:
                        self.assertTrue(all(frame["c"] != "clear" for frame in host.frames))
                    else:
                        self.assertEqual(host.frames[-1]["c"], "clear")

    def test_status_warning_waits_for_its_deadline_and_fires_once(self):
        now = [100.0]
        done = Mock()
        with patch("time.monotonic", side_effect=lambda: now[0]):
            runner = StatusTimerRunner(Trigger(), {}, "A", "B", "C", 10000, done)
            self.addCleanup(runner.cancel)
            now[0] = 109.9
            runner._fire()
            done.assert_not_called()
            now[0] = 110.0
            runner._fire()
            runner._fire()
            done.assert_called_once()

    def test_early_sequence_timeout_still_allows_a_followup_before_the_deadline(self):
        now = [100.0]
        done, expired = Mock(), Mock()
        trigger = Trigger(sequence=[{"log_type": "21", "ability_id": "ABCD", "timeout_s": 10}])
        with patch("time.monotonic", side_effect=lambda: now[0]):
            runner = SequentialRunner(trigger, {}, done, expired)
            self.addCleanup(runner.cancel)
            now[0] = 109.9
            runner._expire()
            expired.assert_not_called()
            now[0] = 109.99
            self.assertTrue(runner.try_advance(["21", "ts", "40000001", "Boss", "ABCD"]))
            done.assert_called_once()
            waiting = SequentialRunner(trigger, {}, done, expired)
            self.addCleanup(waiting.cancel)
            now[0] += 10
            waiting._expire()
            expired.assert_called_once_with(waiting)

    def guest_host(self):
        host = self.host
        del host._clear_callout_dedup
        host._triggers_enabled = True
        host._localize_text = lambda text: text
        host._pending_guests = {}
        host._callout_claimed = {}
        host._guest_claims = {}
        host._flush_guest = MainWindow._flush_guest.__get__(host)
        host._flush_guest_deferred = MainWindow._flush_guest_deferred.__get__(host)
        self.addCleanup(host._clear_callout_dedup)
        return host

    def test_guest_callouts_do_not_survive_empty_wipes_or_zone_boundaries(self):
        from PyQt6.QtTest import QTest

        host = self.guest_host()
        host._status_lbl = Mock()
        host._conn_btn = Mock()
        for boundary in ("zone", "same_zone", "wipe", "disconnect", "metadata"):
            with self.subTest(boundary=boundary), patch("nyaatriggers.main_window.speak") as speak:
                host.prepare_zone()
                host._clear_callout_dedup()
                host._emit_guest_callout("Move away")
                self.assertTrue(host._pending_guests)
                if boundary == "zone":
                    host.raw_zone()
                elif boundary == "same_zone":
                    host.raw_zone("Old Arena", "64")
                elif boundary == "wipe":
                    host.wipe()
                elif boundary == "disconnect":
                    host._on_status_changed(False, "Disconnected")
                else:
                    host._apply_zone("Old Arena", 100)
                QTest.qWait(ac._GUEST_CALLOUT_DEFER_MS + 60)
                self.assertEqual(speak.call_count, int(boundary == "metadata"))


class SequenceDeadlineTests(unittest.TestCase):
    def test_late_sequence_followup_cannot_beat_an_overdue_timer(self):
        now = [100.0]
        done, expired = Mock(), Mock()
        trigger = Trigger(sequence=[{"log_type": "21", "ability_id": "ABCD", "timeout_s": 10}])
        with patch("time.monotonic", side_effect=lambda: now[0]):
            runner = SequentialRunner(trigger, {}, done, expired)
            self.addCleanup(runner.cancel)
            now[0] = 110.1
            matched = runner.try_advance(["21", "ts", "40000001", "Boss", "ABCD"])
            self.assertFalse(matched)
            done.assert_not_called()
            expired.assert_called_once_with(runner)

    def test_sequence_followup_at_the_deadline_is_expired(self):
        now = [100.0]
        done, expired = Mock(), Mock()
        trigger = Trigger(sequence=[{"log_type": "21", "timeout_s": 10}])
        with patch("time.monotonic", side_effect=lambda: now[0]):
            runner = SequentialRunner(trigger, {}, done, expired)
            self.addCleanup(runner.cancel)
            now[0] = 110.0
            self.assertFalse(runner.try_advance(["21"]))
        done.assert_not_called()
        expired.assert_called_once_with(runner)

    def test_each_sequence_step_gets_its_own_deadline(self):
        now = [100.0]
        done, expired = Mock(), Mock()
        trigger = Trigger(sequence=[{"log_type": "21", "ability_id": "AAAA", "timeout_s": 10},
                                    {"log_type": "21", "ability_id": "BBBB", "timeout_s": 10}])
        with patch("time.monotonic", side_effect=lambda: now[0]):
            runner = SequentialRunner(trigger, {}, done, expired)
            self.addCleanup(runner.cancel)
            now[0] = 109.9
            self.assertFalse(runner.try_advance(["21", "ts", "40000001", "Boss", "AAAA"]))
            now[0] = 119.8
            self.assertTrue(runner.try_advance(["21", "ts", "40000001", "Boss", "BBBB"]))
        done.assert_called_once()
        expired.assert_not_called()


class TriggerEditorBoundaryTests(unittest.TestCase):
    def test_extended_wire_types_can_be_edited_and_still_match(self):
        from PyQt6.QtWidgets import QDialog

        for kind in ("257", "260", "21|267"):
            with self.subTest(kind=kind):
                trigger = Trigger(log_type=kind, ability_regex="Ready")
                dlg = TriggerDialog(trigger)
                self.addCleanup(dlg.deleteLater)
                with patch("nyaatriggers.trigger_dialog.QMessageBox.warning") as warning:
                    dlg.accept()
                warning.assert_not_called()
                self.assertEqual(dlg.result(), QDialog.DialogCode.Accepted)
                saved = dlg.get_trigger(trigger.id)
                self.assertIsNotNone(saved.matches([kind.split("|")[-1], "ts", "Ready"]))


if __name__ == "__main__":
    unittest.main()
