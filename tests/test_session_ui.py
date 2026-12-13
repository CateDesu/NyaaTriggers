import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from contextlib import ExitStack
from itertools import permutations, product
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from PyQt6.QtWidgets import QApplication

from nyaatriggers import app_common as ac
from nyaatriggers import main_window as mw
from nyaatriggers import theme
from tests.test_session_features import ability, PLAYER, Clock
from nyaatriggers.trigger_engine import Trigger
from nyaatriggers.record_store import write_record
from nyaatriggers.trigger_profiles import DEFAULT_PROFILE_ID, capture_profile
from nyaatriggers.ui.settings_tab import SettingsTabMixin
from nyaatriggers.ui.prog_tab import PHASE_COLUMN


def close_window(window):
    # Retry timers are suppressed. Closing an active encounter can start one final save.
    for _ in range(2):
        if not window._wait_for_dps_writes(timeout=5):
            raise AssertionError("DPS writer still running during fixture cleanup")
        if window.close():
            return
    raise AssertionError("Fixture window did not close after saving")


def own_window(case, window, dispose=None):
    close_sessions = window._prog_sessions.close

    def close_owned_window():
        try:
            close_window(window)
        finally:
            close_sessions()
        if dispose is not None:
            dispose(window)

    case._fixture_windows.callback(close_owned_window)


class SessionUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        if cls.app.styleSheet() != theme.STYLESHEET:
            cls.app.setStyleSheet(theme.STYLESHEET)

    def setUp(self, *, root=None, auto_connect=False):
        self.single_shot = mw.QTimer.singleShot
        self.stack = ExitStack()
        self.temp = Path(tempfile.mkdtemp() if root is None else root)
        self._fixture_windows = ExitStack()

        def close_fixture():
            with self.stack:
                self._fixture_windows.close()
            if root is None:
                shutil.rmtree(self.temp)

        self.addCleanup(close_fixture)
        self.stack.enter_context(patch("nyaatriggers.tts._speech_suspended", False))
        self.stack.enter_context(patch.object(mw, "_DATA_DIR", self.temp))
        self.stack.enter_context(patch("nyaatriggers.drop_log._LOG_FILE", self.temp / "nyaatriggers.log"))
        self.stack.enter_context(patch("nyaatriggers.diagnostics._LOG_FILE", self.temp / "diagnostics.log"))
        for engine in ("triggevent", "triggernometry"):
            self.stack.enter_context(patch(f"nyaatriggers.{engine}_bridge._log_path",
                                          return_value=self.temp / f"{engine}.log"))
        for key, value in {"_DATA_DIR": self.temp, "_SETTINGS_FILE": self.temp / "settings.json",
                           "_USER_SOUNDS_DIR": self.temp / "sounds",
                           "_USER_VOICES_DIR": self.temp / "voices",
                           "_TRIGGEVENT_INVENTORY_CACHE": self.temp / "triggevent_inventory.json",
                           "_TRIGGEVENT_AUTOMARK_INVENTORY_CACHE": self.temp / "triggevent_automarkers.json",
                           "_TRIGGERNOMETRY_INVENTORY_CACHE": self.temp / "triggernometry_inventory.json",
                           "_CALLOUTS_JA_CACHE": self.temp / "callouts_ja.cache.json",
                           "TRIGGERS_LOCAL_FILE": self.temp / "triggers.local.json"}.items():
            self.stack.enter_context(patch.object(ac, key, value))
        packs = self.temp / "triggernometry-packs"
        packs.mkdir()
        self.stack.enter_context(patch("nyaatriggers.ui.engines._tn_packs_dir", return_value=packs))
        def settings(window):
            window._settings.update(tts_engine="system", auto_connect=auto_connect, auto_check_updates=False,
                                    local_enabled=False, ui_language="en")
        self.stack.enter_context(patch.object(mw.MainWindow, "_load_settings", settings))
        for method in ("_load_triggers", "_load_timeline_for_zone", "_refresh_telesto_party"):
            self.stack.enter_context(patch.object(mw.MainWindow, method))
        self.stack.enter_context(patch.object(mw.MainWindow, "_scan_voices", return_value=[]))
        for target in ((mw.PluginLink, "start"), (mw.QTimer, "singleShot"),
                       (mw, "kokoro_ready"), (mw, "_ensure_worker"), (ac.QMessageBox, "warning")):
            self.stack.enter_context(patch.object(*target))
        self.stack.enter_context(patch("nyaatriggers.ui.recap_widgets.RecapIcons._pump"))
        self.window = mw.MainWindow()
        own_window(self, self.window)
        self.clock = Clock()
        self.window._dps_meter._clock = self.clock
        self.window._prog_sessions.clock = self.clock
        self.window._death_recap.clock = self.clock

    def doCleanups(self):
        success = super().doCleanups()
        if not success and self._outcome is None:
            raise AssertionError(f"Borrowed Session UI fixture cleanup failed: {self.temp}")
        return success

    def connect(self):
        window = self.window
        window._on_status_changed(True, "Connected")
        window._on_ws_zone_changed(1, "Test duty")
        window._on_ws_primary_player(int(PLAYER, 16), "Player")
        window._on_in_combat(False, False)
        window._prog_tab.tick()

    def line(self, fields):
        self.window._on_log_line("|".join(fields))

    def start_session(self):
        window = self.window
        tab = window._prog_tab
        tab.session = tab.sessions.start(
            window._current_zone, window._current_zone_id, window._current_zone,
            window._in_game_combat or window._dps_meter.current is not None)
        tab.refresh()
        return tab.session

    def test_matching_cast_speaks_and_displays_once_until_wipe(self):
        self.connect()
        window = self.window
        window._local_enabled = True
        trigger = Trigger(ability_id="CAFE", zone_regex="^Test duty$", cooldown_s=60,
                          tts_text="{target}, dodge {source}")
        window._triggers = [trigger]
        feed = window._ws.log_line
        cast = f"20|ts|40000001|Boss|CAFE|Cast|{PLAYER}|Player"
        with patch.object(mw, "speak") as speak, patch.object(window, "_emit_alert") as alert:
            feed.emit(cast.replace("CAFE", "DEAD"))
            trigger.enabled = False
            feed.emit(cast)
            trigger.enabled = True
            speak.assert_not_called()
            alert.assert_not_called()

            feed.emit(cast)
            feed.emit(cast)
            speak.assert_called_once()
            self.assertEqual(speak.call_args.args, ("Player, dodge Boss",))
            alert.assert_called_once_with("Player, dodge Boss", "info")

            feed.emit("33|ts|00000000|4000000F")
            feed.emit(cast.replace("|Player", "|Healer"))
            self.assertEqual([call.args[0] for call in speak.call_args_list],
                             ["Player, dodge Boss", "Healer, dodge Boss"])
            self.assertEqual([call.args for call in alert.call_args_list],
                             [("Player, dodge Boss", "info"), ("Healer, dodge Boss", "info")])

    def test_first_zone_id_resolves_a_known_name_without_another_event(self):
        window = self.window
        window._on_status_changed(True, "Connected")
        window._on_ws_zone_changed(1226, "")
        self.assertEqual(window._current_zone, "AAC Light-heavyweight M1 (Savage)")
        self.assertIn("AAC Light-heavyweight M1", window._zone_lbl.text())
        self.assertEqual(window._dps_meter._zone, window._current_zone)

    def test_nameless_zone_change_drops_the_previous_name_only_duty(self):
        window = self.window
        window._on_status_changed(True, "Connected")
        old = Trigger(zone_regex=r"^Everkeep \(Extreme\)$")
        new = Trigger(zone_regex=r"^Dancing Mad \(Ultimate\)$")
        window._ws._on_message(json.dumps({"type": "ChangeZone", "zoneID": 0,
                                          "zoneName": "Everkeep (Extreme)"}))
        self.assertTrue(window._trigger_zone_matches(old))
        self.assertFalse(window._trigger_zone_matches(new))
        window._ws._on_message(json.dumps({"type": "ChangeZone", "zoneID": 1363}))
        self.assertFalse(window._trigger_zone_matches(old))
        self.assertTrue(window._trigger_zone_matches(new))
        self.assertEqual(window._zone_aliases, ("Dancing Mad (Ultimate)",))

    def test_exact_raw_zone_repeat_keeps_live_pull_and_dispatch_state(self):
        window = self.window
        ws = window._ws
        capture = window._pull_capture
        capture._log_dir = self.temp / "captures"
        capture.set_recording(True)
        engine = []
        ws.engine_message.connect(engine.append)

        def send(raw):
            frame = json.dumps({"type": "LogLine", "rawLine": raw})
            ws._on_message(frame)
            return frame

        ws.status_changed.emit(True, "Connected")
        zone = "01|2026-11-25T00:00:00Z|1|Test duty|checksum"
        zone_frame = send(zone)
        ws.in_combat.emit(False, False)
        session = self.start_session()
        ws.in_combat.emit(True, True)
        send("|".join(ability()))
        path = capture._path
        meter = window._dps_meter
        pull_id = meter.full_snapshot()["Encounter"]["pull_id"]
        outstanding = ws._combatant_tag("allCombatants")
        stale = json.dumps({"rseq": outstanding, "combatants": [{"ID": int(PLAYER, 16)}]})
        self.clock.value += 3
        before = len(engine)
        with patch.object(window._plugin_link, "send_clear") as clear:
            send(zone)
            ws._on_message(stale)
            clear.assert_not_called()

        self.assertEqual(engine[before:], [zone_frame])
        self.assertIs(window._prog_sessions.current, session)
        self.assertEqual(capture._path, path)
        self.assertFalse(path.with_suffix(".meta.json").exists())
        send("|".join(ability(pairs=[("03", "7D00000")])))
        send(f"25|ts|{PLAYER}|Target")
        snapshot = meter.full_snapshot()
        self.assertEqual(snapshot["Encounter"]["pull_id"], pull_id)
        self.assertEqual(snapshot["Combatant"]["Target"]["damagetaken"], 3000)
        death = window._death_recap.deaths[0]
        self.assertEqual([event["amount"] for event in death["events"]], [1000, 2000])

        send(zone.replace("00:00:00", "00:00:04"))
        self.assertIsNone(window._prog_sessions.current)
        self.assertIsNone(meter.current)
        self.assertEqual(meter._last_final["Encounter"]["end_reason"], "duty-left")
        self.assertEqual(json.loads(path.with_suffix(".meta.json").read_text())["outcome"], "reset")
        lines = path.read_text().splitlines()
        index = lines.index(stale)
        self.assertEqual(json.loads(lines[index - 1])["type"], "NyaaCaptureResponseFloor")
        self.assertEqual(lines[index - 2], zone_frame)

    def test_reconnect_metadata_orders_preserve_new_work_through_real_signals(self):
        window = self.window
        window._local_enabled = True
        window._triggers = [Trigger(log_type="21", ability_id="A1", delay_s=60)]
        window._pull_capture._log_dir = self.temp / "captures"
        window._pull_capture.set_recording(True)
        for order in permutations(("player", "zone", "ability")):
            with self.subTest(order=order):
                window._ws.status_changed.emit(False, "Disconnected")
                window._ws.status_changed.emit(True, "Connected")
                window._ws.in_combat.emit(True, True)
                messages = {
                    "player": {"type": "ChangePrimaryPlayer", "charID": int(PLAYER, 16),
                               "charName": "Player"},
                    "zone": {"type": "ChangeZone", "zoneID": 1226, "zoneName": "Arena"},
                    "ability": {"type": "LogLine", "rawLine": "|".join(ability())},
                }
                for kind in order:
                    window._ws._on_message(json.dumps(messages[kind]))
                self.assertEqual(window._dps_meter._me_id, int(PLAYER, 16))
                self.assertIsNotNone(window._dps_meter.current)
                self.assertEqual(len(window._seq_runners), 1)
                self.assertTrue(window._pull_capture._in_pull)
                window._ws._on_message(json.dumps({"type": "LogLine", "rawLine": "01|ts|4CA|Arena|"}))
                self.assertIsNone(window._dps_meter.current)
                self.assertFalse(window._seq_runners)
                self.assertFalse(window._pull_capture._in_pull)

    def test_feed_loss_drops_old_actor_state_before_fresh_metadata_arrives(self):
        self.connect()
        window = self.window
        old_actor = int(PLAYER, 16) + 1
        fresh_actor = int(PLAYER, 16) + 2
        window._actor_jobs[old_actor] = 19
        window._umad_actor_names[old_actor] = "Old player"
        window._automark_pending.append((f"{old_actor:08X}", "attack1", "Old player", 0.0, "ABC", "", {}))
        window._ws.status_changed.emit(False, "Disconnected")
        window._ws.status_changed.emit(True, "Connected")
        window._on_ws_party_jobs({fresh_actor: 21})
        fresh_mark = (f"{fresh_actor:08X}", "attack2", "New player", 0.0, "DEF", "", {})
        window._automark_pending.append(fresh_mark)
        window._ws.zone_changed.emit(2, "New duty")
        with self.subTest(state="jobs"):
            self.assertNotIn(old_actor, window._actor_jobs)
        with self.subTest(state="names"):
            self.assertNotIn(old_actor, window._umad_actor_names)
        with self.subTest(state="pending marks"):
            self.assertEqual(window._automark_pending, [fresh_mark])
        self.assertEqual(window._actor_jobs[fresh_actor], 21)

    def test_reconnect_discards_old_cooldowns_and_keeps_fresh_ones(self):
        self.connect()
        window = self.window
        window._local_enabled = True
        window._triggers = [Trigger(ability_id="ABCD", cooldown_s=60)]
        cast = ["20", "ts", "40000001", "Boss", "ABCD", "Cast", PLAYER, "Player"]
        with patch.object(window, "_fire") as fire:
            self.line(cast)
            self.assertEqual(fire.call_count, 1)
            self.assertIsNone(window._dps_meter.current)
            window._ws.status_changed.emit(False, "Disconnected")
            window._ws.status_changed.emit(True, "Connected")
            self.line(cast)
            self.assertEqual(fire.call_count, 2)
            window._ws.zone_changed.emit(2, "New duty")
            self.line(cast)
            self.assertEqual(fire.call_count, 2)

    def test_automarkers_allow_fresh_duty_before_reconnect_metadata(self):
        self.connect()
        window = self.window
        window._settings["telesto_enabled"] = True
        window._triggers = [Trigger(fight="Old fight", zone_regex="Test duty")]
        window._redetect_zone_fight()
        window._automark_rules = [{"status": "ABC", "marker": "attack1", "fight": "New fight"}]
        window._ws._on_disconnected()
        window._ws.status_changed.emit(True, "Connected")
        window._redetect_zone_fight()
        with patch.object(window, "_mark_player", return_value=True) as mark:
            self.line(["26", "ts", "ABC", "Status", "30", "40000001", "Boss", PLAYER, "Player"])
            mark.assert_called_once()

    def test_queued_automarkers_respect_the_confirmed_duty(self):
        self.connect()
        window = self.window
        window._settings["telesto_enabled"] = True
        window._triggers = [Trigger(fight="Old", zone_regex="Test duty"),
                            Trigger(fight="New", zone_regex="New duty")]
        window._automark_rules = [{"status": "ABC", "marker": marker, "fight": fight}
                                 for fight, marker in (("Old", "attack1"), ("New", "attack2"), ("", "attack3"))]
        window._ws._on_disconnected()
        window._ws.status_changed.emit(True, "Connected")
        with patch.object(window, "_mark_player", return_value=False):
            self.line(["26", "ts", "ABC", "Status", "30", "40000001", "Boss", PLAYER, "Player"])
        self.assertEqual(len(window._automark_pending), 3)
        window._ws.zone_changed.emit(2, "New duty")
        with patch.object(window, "_mark_player", return_value=True) as mark:
            window._retry_automark_pending()
            self.assertEqual([call.args[1] for call in mark.call_args_list], ["attack2", "attack3"])
        self.assertFalse(window._automark_pending)

    def test_queued_rules_keep_matching_marks_and_cancel_lost_statuses(self):
        self.connect()
        window = self.window
        window._settings["telesto_enabled"] = True
        window._triggers = [Trigger(fight="Old", zone_regex="Test duty"),
                            Trigger(fight="New", zone_regex="New duty")]
        status = ["26", "ts", "ABC", "Status", "30", "40000001", "Boss", PLAYER, "Player"]
        for metadata, shared_marker, lost in product((None, (1, "Test duty"), (2, "New duty")),
                                                     (False, True), (False, True)):
            with self.subTest(metadata=metadata, shared_marker=shared_marker, lost=lost):
                window._automark_rules = [{"status": "ABC", "marker": "attack1" if shared_marker else marker,
                                          "fight": fight}
                                         for fight, marker in (("Old", "attack1"), ("New", "attack2"), ("", "attack3"))]
                window._ws._on_disconnected()
                window._ws.status_changed.emit(True, "Connected")
                with patch.object(window, "_mark_player", return_value=False):
                    self.line(status)
                    self.assertEqual(len(window._automark_pending), 3)
                    window._retry_automark_pending()
                    self.assertEqual(len(window._automark_pending), 3)
                if metadata is not None:
                    window._ws.zone_changed.emit(*metadata)
                if lost:
                    self.line(["30", *status[1:]])
                expected = (["attack1", "attack3"] if metadata == (1, "Test duty") else
                            ["attack2", "attack3"] if metadata == (2, "New duty") else
                            ["attack1", "attack2", "attack3"])
                if shared_marker:
                    expected = ["attack1"]
                if lost:
                    expected = []
                with patch.object(window, "_mark_player", return_value=True) as mark:
                    window._retry_automark_pending()
                    self.assertEqual([call.args[1] for call in mark.call_args_list], expected)
                self.assertFalse(window._automark_pending)

    def test_reconnect_cannot_restart_the_previous_duty_timeline(self):
        from nyaatriggers.timeline_parser import parse
        self.connect()
        window = self.window
        window._local_enabled = True
        window._timeline.load(parse('1 "Old duty call"'))
        window._on_in_combat(True, True)
        self.assertTrue(window._timeline.is_active())
        window._ws._on_disconnected()
        window._ws.status_changed.emit(True, "Connected")
        window._ws._on_message(json.dumps({"type": "InCombat", "inACTCombat": True, "inGameCombat": True}))
        with patch.object(window, "_emit_guest_callout") as callout:
            with patch("time.monotonic", return_value=window._timeline._t0 + 2):
                window._timeline._tick()
            callout.assert_not_called()

    def test_failed_update_restart_preserves_the_mute_deadline(self):
        window = self.window
        window._mute_for_minutes(5)
        timer = window._mute_timer
        timer_id = timer.timerId()
        remaining = timer.remainingTime()
        with patch("nyaatriggers.updater.relaunch", side_effect=OSError("restart failed")) as relaunch:
            window._restart_for_update()
        relaunch.assert_called_once()
        self.assertTrue(window._mute_btn.isChecked())
        self.assertEqual(timer.timerId(), timer_id)
        self.assertGreater(timer.remainingTime(), 0)
        self.assertLessEqual(timer.remainingTime(), remaining)
        timer.timeout.emit()
        self.assertFalse(window._mute_btn.isChecked())

    def test_close_retries_the_final_save_without_stopping_services_twice(self):
        window = self.window
        with patch.object(window, "_finalize_live_encounter", return_value=False) as finalize, \
                patch.object(window._ws, "disconnect_from", wraps=window._ws.disconnect_from) as disconnect:
            self.assertFalse(window.close())
            self.assertIsNotNone(window._pending_exit_retry)
            finalize.return_value = True
            self.assertTrue(window.close())
            self.assertIsNone(window._pending_exit_retry)
            disconnect.assert_called_once()

    def test_only_a_new_duty_ends_a_zone_mute_after_reconnect(self):
        self.connect()
        window = self.window
        with patch("nyaatriggers.ui.voice_tab.set_master_volume"):
            window._mute_until_next_zone()
            window._ws._on_disconnected()
            window._ws.zone_changed.emit(1, "Localized duty")
            self.assertTrue(window._mute_btn.isChecked())
            window._ws._on_disconnected()
            window._ws.zone_changed.emit(2, "New duty")
            self.assertFalse(window._mute_btn.isChecked())
            self.assertFalse(window._mute_until_zone)
            for mode in ("manual", "timer"):
                with self.subTest(mode=mode):
                    window._mute_btn.setChecked(False)
                    if mode == "timer":
                        window._mute_for_minutes(5)
                    else:
                        window._mute_btn.setChecked(True)
                    window._ws._on_disconnected()
                    window._ws.zone_changed.emit(window._current_zone_id + 1, "Other duty")
                    self.assertTrue(window._mute_btn.isChecked())

    def test_loading_a_timeline_with_pending_history_keeps_the_current_combat_cue(self):
        from nyaatriggers.ui.timeline_tab import TimelineTabMixin
        self.connect()
        window = self.window
        window._local_enabled = True
        window._triggers = [Trigger(fight="Late", zone_regex="Test duty")]
        window._load_timeline_for_zone = TimelineTabMixin._load_timeline_for_zone.__get__(window)
        with patch.object(ac, "TIMELINES_DIR", self.temp), \
                patch.object(ac, "_BUNDLE_TIMELINES_DIR", self.temp), \
                patch("time.monotonic", side_effect=self.clock), \
                patch.object(window, "_emit_guest_callout") as callout:
            self.clock.value = 1000
            self.line(["20", "ts", "40000001", "Boss", "ABCD", "Cast"])
            self.assertTrue(window._pending_timeline_events)
            (self.temp / "Late.txt").write_text('5 "Combat sync" InCombat { inGameCombat: "1" } window 10\n8 "Next cue"')
            self.clock.value = 1001
            window._ws.in_combat.emit(True, True)
            callout.assert_called_once_with("Combat sync", "info", timeline=True)
            self.assertEqual(window._timeline.current_time(), 5)
            self.assertFalse(window._pending_timeline_events)
            window._ws.in_combat.emit(True, True)
            callout.assert_called_once_with("Combat sync", "info", timeline=True)
            self.clock.value = 1004.1
            window._timeline._tick()
            self.assertEqual([call.args[0] for call in callout.call_args_list], ["Combat sync", "Next cue"])

    def test_timeline_loaded_at_combat_start_keeps_the_current_callout(self):
        from nyaatriggers.ui.timeline_tab import TimelineTabMixin
        self.connect()
        window = self.window
        window._local_enabled = True
        window._load_timeline_for_zone = TimelineTabMixin._load_timeline_for_zone.__get__(window)
        window._triggers = [Trigger(fight="Ready", zone_regex="Test duty")]
        (self.temp / "Ready.txt").write_text('0 "Pull started" InCombat { inGameCombat: "1" } jump 30\n35 "Next cue"')
        with patch.object(ac, "TIMELINES_DIR", self.temp), \
                patch.object(ac, "_BUNDLE_TIMELINES_DIR", self.temp), \
                patch.object(window, "_emit_guest_callout") as callout:
            window._on_in_combat(True, True)
            callout.assert_called_once_with("Pull started", "info", timeline=True)

    def test_reconnect_uses_name_fallback_until_fresh_player_identity(self):
        self.connect()
        window = self.window
        window._ws.status_changed.emit(False, "Disconnected")
        window._ws.status_changed.emit(True, "Connected")
        new_player = int(PLAYER, 16) + 1
        with patch.object(window._telesto_client, "mark_self", return_value=True) as mark_self, \
                patch.object(window._telesto_client, "mark_actor", return_value=False) as mark_actor:
            delivery = window._mark_player(f"{new_player:08X}", "attack1", "Player")
            self.assertTrue(delivery)
            mark_self.assert_called_once_with("attack1", delivery=delivery)
            mark_actor.assert_not_called()
            window._ws.primary_player.emit(new_player, "Player")
            self.assertFalse(window._is_me_actor(PLAYER, "Player"))

    def test_reconnect_does_not_filter_new_callouts_using_the_previous_zone(self):
        self.connect()
        window = self.window
        window._local_enabled = True
        window._triggers = [Trigger(ability_id="ABCD", zone_regex="New duty", delay_s=60)]
        window._ws.status_changed.emit(False, "Disconnected")
        window._ws.status_changed.emit(True, "Connected")
        self.line(["20", "ts", "40000001", "Boss", "ABCD", "Cast", PLAYER, "Player"])
        self.assertEqual(len(window._seq_runners), 1)
        runner, = window._seq_runners
        window._ws.zone_changed.emit(2, "New duty")
        self.assertEqual(window._seq_runners, [runner])
        window._triggers.append(Trigger(ability_id="DCBA", zone_regex="Test duty", delay_s=60))
        self.line(["20", "ts", "40000001", "Boss", "DCBA", "Cast", PLAYER, "Player"])
        self.assertEqual(window._seq_runners, [runner])

    def test_pending_callouts_respect_the_zone_once_it_is_known(self):
        self.connect()
        window = self.window
        window._local_enabled = True
        zones = ("Test duty", "New duty", "Light-heavyweight M1", "")
        for kind, metadata in product(("delay", "sequence", "status"),
                                      (None, (2, "New duty"), (1226, "Localized duty"))):
            with self.subTest(kind=kind, metadata=metadata):
                window._ws.status_changed.emit(False, "Disconnected")
                window._ws.status_changed.emit(True, "Connected")
                if kind == "status":
                    settings = {"log_type": "26", "ability_id": "ABC", "expiry_warn_s": 5}
                    fields = ["26", "ts", "ABC", "Status", "30", "40000001", "Boss", PLAYER, "Player"]
                else:
                    settings = {"ability_id": "ABCD", "delay_s": 2}
                    fields = ["20", "ts", "40000001", "Boss", "ABCD", "Cast", PLAYER, "Player"]
                    if kind == "sequence":
                        settings.update(delay_s=0, sequence=[{"log_type": "20", "ability_id": "DCBA"}])
                window._triggers = [Trigger(zone_regex=zone, cooldown_s=0, **settings)
                                    for zone in zones]
                with patch("time.monotonic", side_effect=self.clock), patch.object(window, "_fire") as fire:
                    self.line(fields)
                    self.assertEqual(len(window._seq_runners) + len(window._status_timers), len(zones))
                    if metadata is not None:
                        window._ws.zone_changed.emit(*metadata)
                    if kind == "sequence":
                        self.line(["20", "ts", "40000001", "Boss", "DCBA", "Next", PLAYER, "Player"])
                    else:
                        self.clock.value += 31
                        for runner in list(window._seq_runners):
                            runner._expire()
                        for runner in list(window._status_timers):
                            runner._fire()
                    expected = zones if metadata is None else (
                        ("New duty", "") if metadata[0] == 2 else ("Light-heavyweight M1", ""))
                    self.assertEqual([call.args[0].zone_regex for call in fire.call_args_list], list(expected))
                    self.assertFalse(window._seq_runners)
                    self.assertFalse(window._status_timers)

    def test_umad_phase_confirmations_work_with_callouts_disabled(self):
        self.connect()
        self.window._on_ws_zone_changed(1363, "UMAD")
        self.window._on_ws_primary_player(int(PLAYER, 16), "Player")
        tab = self.window._prog_tab
        self.start_session()
        self.window._on_in_combat(True, True)
        self.line(ability())
        for ability_id in ("C403", "C24C", "C3F7", "C2DC", "C24A"):
            self.line(["20", "ts", "40000001", "Boss", ability_id, "Action"])
            self.clock.value += 10
        tab.tick()
        self.assertEqual(tab.table.item(0, PHASE_COLUMN).text(), "P4")
        self.assertEqual(tab.phase_table.rowCount(), 5)
        self.assertEqual(tab.phase_table.item(4, 2).text(), "No confirmation")
        self.window._on_in_combat(False, False)
        self.clock.value += 3.5
        self.line(["33", "ts", "80000001", "4000000F"])
        tab.tick()
        self.assertEqual(self.window._prog_sessions.current["pulls"][0]["ending"], "wipe")

    def test_apply_profile_saves_choices_and_keeps_master_mode(self):
        window = self.window
        trigger = Trigger(id="local", enabled=True, tts_text="Stack")
        window._triggers = [trigger]
        window._local_ids.add(trigger.id)
        profile = capture_profile(window, "Tank")
        window._profiles = [profile]
        window._refresh_profiles(profile["id"])
        trigger.enabled = False
        trigger.tts_text = "Spread"
        window._profile_apply.click()
        self.assertTrue(trigger.enabled)
        self.assertEqual(trigger.tts_text, "Stack")
        self.assertFalse(window._cactbot_mode)
        stored = json.loads(ac.TRIGGERS_LOCAL_FILE.read_text())["triggers"][0]
        self.assertEqual(stored["tts_text"], "Stack")
        self.assertIn("Applied profile", window._profile_status.text())
        window._in_game_combat = True
        trigger.tts_text = "During combat"
        window._profile_apply.click()
        self.assertEqual(trigger.tts_text, "During combat")

    def saved_profile(self):
        window = self.window
        trigger = Trigger(id="local", enabled=False, tts_text="Normal setup")
        window._triggers = [trigger]
        window._local_ids.add(trigger.id)
        profile = capture_profile(window, "Tank")
        profile["local"][trigger.id].update(enabled=True, text="Tank setup")
        write_record(window._profiles_dir, profile)
        window._profiles.append(profile)
        window._refresh_profiles()
        return trigger, profile

    def restart_profile_window(self):
        close_window(self.window)

        def load_triggers(window):
            rows = json.loads(ac.TRIGGERS_LOCAL_FILE.read_text())["triggers"]
            window._triggers = [Trigger.from_dict(row) for row in rows]
            window._local_ids = {trigger.id for trigger in window._triggers}

        with patch.object(mw.MainWindow, "_load_settings", SettingsTabMixin._load_settings), \
                patch.object(mw.MainWindow, "_load_triggers", load_triggers):
            window = mw.MainWindow()
        own_window(self, window)
        return window

    def test_named_profile_and_default_survive_restart(self):
        _trigger, profile = self.saved_profile()
        self.window._refresh_profiles(profile["id"])
        self.window._profile_apply.click()
        window = self.restart_profile_window()
        self.assertEqual(window._profile_picker.currentData(), profile["id"])
        self.assertEqual(window._triggers[0].tts_text, "Tank setup")
        window._refresh_profiles(DEFAULT_PROFILE_ID)
        window._profile_apply.click()
        self.assertEqual(window._triggers[0].tts_text, "Normal setup")
        self.assertFalse(window._triggers[0].enabled)
        self.assertEqual(json.loads(ac._SETTINGS_FILE.read_text())["active_trigger_profile"], DEFAULT_PROFILE_ID)


if __name__ == "__main__":
    unittest.main()
