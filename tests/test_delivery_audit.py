import os
import queue
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import QObject, QTimer
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QMessageBox

APP = QApplication.instance() or QApplication(["delivery-tests"])

from nyaatriggers.triggevent_bridge import TriggeventBridge
from nyaatriggers.ui.engines import EnginesMixin
from nyaatriggers.ui.voice_tab import VoiceTabMixin
from nyaatriggers import app_common as ac
from nyaatriggers import tts
from nyaatriggers.trigger_engine import Trigger
from tests import test_session_ui as session_ui


_ACTUAL_WARNING = QMessageBox.warning


class PersonalStatusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        session_ui.SessionUiTests.setUpClass()

    def setUp(self):
        session_ui.SessionUiTests.setUp(self)
        self.window._on_status_changed(True, "Connected")
        self.window._on_ws_zone_changed(1, "Duty")
        self.window._on_ws_primary_player(0x10000001, "Same Name")
        self.window._local_enabled = True

    def status(self, scope, actor, kind="26"):
        fields = [kind, "ts", "ABC", "Status", "30", "40000001", "Boss",
                  "10000001", "Same Name", "01"]
        fields[7 if scope == "self" else 5] = actor
        fields[8 if scope == "self" else 6] = "Same Name"
        self.window._on_log_line("|".join(fields))

    def test_same_name_actor_cannot_fire_or_consume_personal_cooldown(self):
        for scope in ("self", "by_me"):
            for kind in ("26", "30"):
                with self.subTest(scope=scope, kind=kind):
                    trigger = Trigger(log_type=kind, ability_id="ABC", status_scope=scope,
                                      cooldown_s=10, tts_text="Personal warning")
                    self.window._triggers = [trigger]
                    with patch.object(self.window, "_fire") as fire:
                        self.status(scope, "10000002", kind)
                        self.assertFalse(fire.called)
                        self.assertFalse(trigger._last_fired)
                        self.status(scope, "10000001", kind)
                        self.assertEqual(fire.call_count, 1)
                        self.status(scope, "10000001", kind)
                        self.assertEqual(fire.call_count, 1)

    def test_same_name_actor_cannot_arm_or_cancel_personal_expiry(self):
        for scope in ("self", "by_me"):
            with self.subTest(scope=scope):
                self.window._clear_status_timers()
                trigger = Trigger(log_type="26|30", ability_id="ABC", status_scope=scope,
                                  expiry_warn_s=5, tts_text="Refresh")
                self.window._triggers = [trigger]
                self.status(scope, "10000002")
                self.assertFalse(self.window._status_timers)
                self.status(scope, "10000001")
                runner, = self.window._status_timers
                self.status(scope, "10000002", "30")
                self.assertEqual(self.window._status_timers, [runner])
                self.status(scope, "10000001", "30")
                self.assertFalse(self.window._status_timers)

    def test_identity_is_authoritative_and_unknown_identity_keeps_name_fallback(self):
        fields = ["26", "ts", "ABC", "Status", "30", "40000001", "Boss",
                  "100000AB", "Current Name", "01"]
        for name in ("", "Saved Name"):
            with self.subTest(name=name):
                trigger = Trigger(log_type="26", cooldown_s=0)
                self.assertIsNotNone(trigger.matches(fields, me=name, me_id="100000ab"))
        for unknown in ("", "0", "E0000000", "invalid"):
            with self.subTest(unknown=unknown):
                trigger = Trigger(log_type="26", cooldown_s=0)
                self.assertIsNotNone(trigger.matches(fields, me="current name", me_id=unknown))
                self.assertIsNone(trigger.matches(fields, me="Other Name", me_id=unknown))
        for actor in ("", "invalid", "100000AC"):
            with self.subTest(actor=actor):
                fields[7] = actor
                trigger = Trigger(log_type="26", cooldown_s=0)
                self.assertIsNone(trigger.matches(fields, me="Current Name", me_id="100000AB"))
                trigger.status_scope = "any"
                self.assertIsNotNone(trigger.matches(fields, me="Current Name", me_id="100000AB"))

    def test_reconnect_and_raw_identity_replace_the_personal_target(self):
        trigger = Trigger(log_type="26", ability_id="ABC", cooldown_s=0,
                          expiry_warn_s=5, tts_text="Refresh")
        self.window._triggers = [trigger]
        self.status("self", "10000001")
        self.assertEqual(len(self.window._status_timers), 1)
        self.window._on_status_changed(False, "Disconnected")
        self.assertFalse(self.window._status_timers)
        self.window._on_status_changed(True, "Connected")
        self.window._on_ws_zone_changed(1, "Duty")
        self.window._on_log_line("02|ts|10000002|Same Name")
        self.status("self", "10000001")
        self.assertFalse(self.window._status_timers)
        self.status("self", "10000002")
        self.assertEqual(len(self.window._status_timers), 1)


class LocalTimelineToggleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        session_ui.SessionUiTests.setUpClass()

    def setUp(self):
        session_ui.SessionUiTests.setUp(self)

    def test_local_timeline_already_deferred_cannot_speak_inside_save_failure(self):
        window = self.window
        window._local_enabled = True
        window._global_local_on_flag = True
        window._triggers_enabled = True
        window._timeline_from_cactbot = False
        settings = ac._SETTINGS_FILE
        settings.unlink(missing_ok=True)
        settings.mkdir()
        timer = QTimer()
        observed = []
        try:
            with patch("nyaatriggers.main_window.speak") as speech:
                window._on_timeline_tts("Deferred timeline warning")
                self.assertTrue(window._pending_guests)

                def inspect_warning():
                    dialog = QApplication.activeModalWidget()
                    if isinstance(dialog, QMessageBox):
                        observed.append(speech.call_count)
                        timer.stop()
                        dialog.accept()

                timer.timeout.connect(inspect_warning)
                with patch.object(ac.QMessageBox, "warning", _ACTUAL_WARNING):
                    timer.start(350)
                    window._toggle_global_local()
                self.assertEqual(observed, [0])
                self.assertFalse(window._pending_guests)
                window._toggle_global_local()
                window._on_timeline_tts("Fresh timeline warning")
                QTest.qWait(300)
                speech.assert_called_once()
                self.assertEqual(speech.call_args.args[0], "Fresh timeline warning")
        finally:
            timer.stop()
            settings.rmdir()


class WholeModeSpeechTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        session_ui.SessionUiTests.setUpClass()

    def setUp(self):
        session_ui.SessionUiTests.setUp(self)

    def test_mode_switch_stops_active_and_queued_speech_but_noop_preserves_them(self):
        from nyaatriggers.ui import triggers_tab
        for previous, enabled in ((True, False), (False, True), (True, True)):
            with self.subTest(previous=previous, enabled=enabled):
                self.window._triggers_enabled = previous
                proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
                pending = queue.Queue()
                try:
                    with patch.object(tts, "_current_proc", proc), \
                            patch.object(tts, "_interrupted_proc", None), \
                            patch.object(tts, "_queue", pending), \
                            patch.object(tts, "_master_volume", 1.0), \
                            patch.object(tts, "_speech_suspended", False), \
                            patch.object(triggers_tab.TriggeventBridge, "is_available", return_value=False), \
                            patch.object(triggers_tab.TriggernometryBridge, "is_available", return_value=False):
                        tts._enqueue(("tts", "Previous mode speech", 1.0, 1.0, None))
                        self.window._set_triggers_enabled(enabled)
                        if previous == enabled:
                            self.assertIsNone(proc.poll())
                            self.assertEqual(pending.get_nowait()[1], "Previous mode speech")
                        else:
                            self.assertTrue(pending.empty())
                            proc.wait(timeout=2)
                            tts._enqueue(("tts", "Fresh mode speech", 1.0, 1.0, None))
                            self.assertEqual(pending.get_nowait()[1], "Fresh mode speech")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=2)

    def test_feed_loss_clears_local_queue_and_preserves_independent_cactbot_speech(self):
        for cactbot in (False, True):
            with self.subTest(cactbot=cactbot):
                self.window._cactbot_mode = cactbot
                pending = queue.Queue()
                with patch.object(tts, "_queue", pending), \
                        patch.object(tts, "_master_volume", 1.0), \
                        patch.object(tts, "_speech_suspended", False):
                    tts._enqueue(("tts", "Accepted speech", 1.0, 1.0, None))
                    self.window._on_status_changed(False, "Disconnected")
                    self.assertEqual(pending.empty(), not cactbot)
                    if cactbot:
                        self.assertEqual(pending.get_nowait()[1], "Accepted speech")

    def test_encounter_boundaries_retire_accepted_local_speech(self):
        for boundary in ("raw zone", "changed zone", "wipe"):
            with self.subTest(boundary=boundary):
                self.window._cactbot_mode = False
                self.window._current_zone = "Arena"
                self.window._current_zone_id = 1
                self.window._awaiting_zone_metadata = False
                pending = queue.Queue()
                proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
                try:
                    with patch.object(tts, "_queue", pending), \
                            patch.object(tts, "_current_proc", proc), \
                            patch.object(tts, "_interrupted_proc", None), \
                            patch.object(tts, "_master_volume", 1.0), \
                            patch.object(tts, "_speech_suspended", False):
                        tts._enqueue(("tts", "Previous pull speech", 1.0, 1.0, None))
                        if boundary == "raw zone":
                            self.window._on_log_line("01|ts|1|Arena|")
                        elif boundary == "changed zone":
                            self.window._on_ws_zone_changed(2, "New arena")
                        else:
                            self.window._on_log_line("33|ts|80000000|4000000F|0|")
                        self.assertTrue(pending.empty())
                        proc.wait(timeout=2)
                        tts._enqueue(("tts", "Fresh pull speech", 1.0, 1.0, None))
                        self.assertEqual(pending.get_nowait()[1], "Fresh pull speech")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=2)

    def test_main_feed_boundaries_preserve_independent_cactbot_speech(self):
        self.window._cactbot_mode = True
        pending = queue.Queue()
        with patch.object(tts, "_queue", pending), \
                patch.object(tts, "_master_volume", 1.0), \
                patch.object(tts, "_speech_suspended", False):
            tts._enqueue(("tts", "Independent reader speech", 1.0, 1.0, None))
            self.window._on_log_line("01|ts|1|Arena|")
            self.window._on_log_line("33|ts|80000000|4000000F|0|")
            self.assertEqual(pending.get_nowait()[1], "Independent reader speech")


class DeliveryHost(QObject, EnginesMixin, VoiceTabMixin):
    def __init__(self):
        super().__init__()
        self._triggevent = TriggeventBridge(self)
        self._triggevent._active = True
        self._triggevent._gen = 7
        self._triggevent_mode = True
        self._connected = True
        self.alerts = []
        self.speech = []
        self._triggevent.callout.connect(self._on_triggevent_callout)
        self._triggevent.tts.connect(self._on_triggevent_tts)

    def _localize_text(self, text):
        return text

    def _emit_alert(self, text, severity):
        self.alerts.append((text, severity))

    def _triggevent_speak(self, text):
        self.speech.append(text)

    def queue_callout(self, text, generation=7):
        worker = threading.Thread(target=lambda: self._triggevent._dispatch(
            {"t": "callout", "text": text, "tts": text, "severity": "alert"},
            gen=generation))
        worker.start()
        worker.join(timeout=2)
        self.assert_thread_stopped(worker)

    @staticmethod
    def assert_thread_stopped(worker):
        if worker.is_alive():
            raise AssertionError("Callout delivery worker did not stop")


class CalloutDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.host = DeliveryHost()

    def test_feed_loss_drops_callouts_already_queued_from_the_reader(self):
        self.host.queue_callout("Old pull")
        self.assertEqual(self.host.alerts, [])
        self.assertEqual(self.host.speech, [])
        self.host._connected = False
        APP.processEvents()
        self.assertEqual(self.host.alerts, [])
        self.assertEqual(self.host.speech, [])
        self.host._connected = True
        self.host.queue_callout("Live pull")
        APP.processEvents()
        self.assertEqual(self.host.alerts, [("Live pull", "alert")])
        self.assertEqual(self.host.speech, ["Live pull"])

    def test_reconnect_still_rejects_the_previous_engine_generation(self):
        self.host.queue_callout("Old engine")
        self.host._triggevent._gen = 8
        APP.processEvents()
        self.assertEqual(self.host.alerts, [])
        self.assertEqual(self.host.speech, [])
        self.host.queue_callout("Current engine", generation=8)
        APP.processEvents()
        self.assertEqual(self.host.alerts, [("Current engine", "alert")])
        self.assertEqual(self.host.speech, ["Current engine"])

    def test_disabling_callouts_drops_both_queued_outputs(self):
        self.host.queue_callout("Disabled")
        self.host._triggevent_mode = False
        APP.processEvents()
        self.assertEqual(self.host.alerts, [])
        self.assertEqual(self.host.speech, [])


if __name__ == "__main__":
    unittest.main()
