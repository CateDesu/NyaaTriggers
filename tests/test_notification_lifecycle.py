from contextlib import ExitStack
import io
from pathlib import Path
from queue import Queue
import subprocess
import tempfile
import threading
from types import MethodType, SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from nyaatriggers import tts
from nyaatriggers.ui.voice_tab import VoiceTabMixin


class Playback:
    def __init__(self, finished=False):
        self.started = threading.Event()
        self.finished = threading.Event()
        self.returncode = None
        self.stderr = io.BytesIO()
        if finished:
            self.finish()

    def finish(self, code=0):
        self.returncode = code
        self.finished.set()

    def poll(self):
        return self.returncode

    def communicate(self, timeout=None):
        self.started.set()
        self.wait(timeout)
        return None, b""

    def wait(self, timeout=None):
        if not self.finished.wait(timeout):
            raise subprocess.TimeoutExpired("aplay", timeout)
        return self.returncode

    def terminate(self):
        self.finish(-15)

    def kill(self):
        self.finish(-9)


class NotificationLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.directory = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.sound = self.directory / "sound.wav"
        self.sound.write_bytes(b"sound")
        for name, value in {
                "_master_volume": 1.0, "_speech_suspended": False,
                "_generation": 0, "_notification_epoch": 0, "_current_proc": None,
                "_notification_procs": set(), "_notification_slots": threading.BoundedSemaphore(4),
                "_queue": Queue()}.items():
            self.stack.enter_context(patch.object(tts, name, value))
        self.playback = Playback()
        self.launch = self.stack.enter_context(patch.object(
            tts.subprocess, "Popen", return_value=self.playback))
        self.stack.enter_context(patch.object(tts.platform, "system", return_value="Linux"))
        self.stack.enter_context(patch.object(tts, "_wav_seconds", return_value=1))
        self.log = self.stack.enter_context(patch.object(tts, "log_drop"))
        self.workers = []
        self.addCleanup(self.finish_workers)

    def finish_workers(self):
        self.playback.finish()
        for worker in self.workers:
            worker.join(2)
            self.assertFalse(worker.is_alive())

    def start_notification(self, volume=1.0):
        self.assertTrue(tts._notification_slots.acquire(blocking=False))
        worker = threading.Thread(target=tts._notification_worker, args=(str(self.sound), volume))
        self.workers.append(worker)
        worker.start()
        return worker

    def test_mute_stops_active_notification_and_releases_its_slot(self):
        worker = self.start_notification()
        self.assertTrue(self.playback.started.wait(1))
        tts.set_master_volume(0)
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(tts._notification_procs, set())
        self.assertEqual(tts._notification_slots._value, 4)
        self.log.assert_not_called()

    def test_speech_interrupt_preserves_overlapping_notification(self):
        self.start_notification()
        self.assertTrue(self.playback.started.wait(1))
        tts.interrupt()
        self.assertFalse(self.playback.finished.is_set())

    def test_sound_preparation_before_mute_cannot_play_after_unmute(self):
        copying, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        copied = self.directory / "copy.wav"
        copied.write_bytes(b"copy")

        def copy(path):
            copying.set()
            self.assertTrue(release.wait(2))
            return str(copied)

        with patch.object(tts, "_copy_sound_to_tmp", side_effect=copy), \
                patch.object(tts, "_apply_volume", return_value=True):
            worker = self.start_notification(.5)
            self.assertTrue(copying.wait(1))
            tts.set_master_volume(0)
            tts.set_master_volume(1)
            release.set()
            worker.join(1)
        self.assertFalse(worker.is_alive())
        self.launch.assert_not_called()
        self.assertFalse(copied.exists())
        self.assertEqual(tts._notification_slots._value, 4)

    def test_fresh_notification_after_resume_plays_normally(self):
        self.playback.finish()
        tts.suspend()
        tts.resume()
        worker = self.start_notification()
        worker.join(1)
        self.launch.assert_called_once()
        self.assertEqual(tts._notification_slots._value, 4)

    def test_failed_notification_worker_preserves_the_visual_alert_and_releases_slot(self):
        visual = Mock()
        host = SimpleNamespace(_settings={"overlay_sound_enabled": True},
                               _alert_sound_path=lambda: str(self.sound),
                               _alert_sound_amp=lambda: 1.0,
                               _plugin_link=SimpleNamespace(send_alert=visual))
        host._maybe_play_alert_sound = MethodType(VoiceTabMixin._maybe_play_alert_sound, host)
        with patch.object(tts.threading.Thread, "start", side_effect=RuntimeError("No worker available")):
            VoiceTabMixin._emit_alert(host, "Stack", "alarm")
        visual.assert_called_once_with("Stack", "alarm")
        self.launch.assert_not_called()
        self.assertEqual(tts._notification_slots._value, 4)
        self.assertTrue(any(call.args[0] == "tts-notify" and "No worker available" in call.args[1]
                            for call in self.log.call_args_list))
        self.playback.finish()
        worker = self.start_notification()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.launch.assert_called_once()
        self.assertEqual(tts._notification_slots._value, 4)


if __name__ == "__main__":
    unittest.main()
