import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from queue import Queue
from unittest.mock import patch

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QDialog

from nyaatriggers import tts
from nyaatriggers.telesto_client import TelestoClient
from nyaatriggers.triggevent_bridge import TriggeventBridge
from nyaatriggers.triggernometry_bridge import TriggernometryBridge
from nyaatriggers.trigger_engine import Trigger
from nyaatriggers.trigger_profiles import capture_profile
from nyaatriggers.ui.triggers_tab import TriggersTabMixin
from tests import test_session_ui as fixture


class LocalSpeechTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SessionUiTests.setUpClass()

    def test_profile_validity_at_queue_and_synthesis_boundaries(self):
        for boundary in ('queued', 'synthesizing'):
            for mode in ('changed', 'unchanged', 'failed', 'save-only', 'display-only', 'reenabled'):
                with self.subTest(boundary=boundary, mode=mode):
                    self.check_profile(boundary, mode)

    def check_profile(self, boundary, mode):
        case = fixture.SessionUiTests()
        with patch.object(TelestoClient, 'start'), \
                patch.object(TriggeventBridge, 'is_available', return_value=False), \
                patch.object(TriggernometryBridge, 'is_available', return_value=False):
            case.setUp()
        w = case.window
        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        synth_done = threading.Event()
        synth_done.set()
        heard = []
        synthesized = []

        class Voice:
            def synthesize_wav(self, text, stream, **kwargs):
                synthesized.append(text)
                waited = boundary == 'synthesizing' and len(synthesized) == 1
                if waited:
                    synth_done.clear()
                    entered.set()
                try:
                    if waited:
                        assert release.wait(10)
                    stream.setnchannels(1)
                    stream.setsampwidth(2)
                    stream.setframerate(22050)
                    stream.writeframes(b'\x00\x00' * 10)
                finally:
                    if waited:
                        synth_done.set()

        def play(*args):
            heard.append(getattr(tts._speech_context, 'validity', None))

        real_pipeline = tts._pipeline

        def pipeline(text, *args):
            if text == 'BARRIER':
                entered.set()
                assert release.wait(10)
            elif text == 'STOP':
                done.set()
                raise SystemExit
            else:
                real_pipeline(text, *args)

        local_queue = Queue()
        try:
            case.connect()
            affected = Trigger(id='affected', enabled=True, ability_id='FACE', tts_text='SAME_TEXT')
            unrelated = Trigger(id='unrelated', enabled=True, ability_id='FADE', tts_text='SAME_TEXT')
            w._triggers = [affected, unrelated]
            w._local_ids.update(t.id for t in w._triggers)
            profile = capture_profile(w, 'Selective')
            capture_original = capture_profile(w, "Original")
            if mode in ('changed', 'failed', 'save-only', 'reenabled'):
                profile['local'][affected.id].update(enabled=False, text='NEW_TEXT')
            w._profiles.append(profile)
            with patch.object(tts, '_queue', local_queue), patch.object(tts, '_engine', 'piper'), \
                    patch.object(tts, '_pipeline', side_effect=pipeline), \
                    patch.object(tts, '_load_piper', return_value=Voice()), \
                    patch.object(tts, '_play_wav', side_effect=play), \
                    patch.object(tts, '_ensure_worker'):
                worker = threading.Thread(target=tts._worker_loop, daemon=True)
                worker.start()
                try:
                    if boundary == 'queued':
                        tts.speak('BARRIER')
                        self.assertTrue(entered.wait(5))
                    w._local_enabled = True
                    w._on_in_combat(True, True)
                    for ability in ('FACE', 'FADE'):
                        case.line(['20', 'ts', '40000010', 'Boss', ability, 'Cast', '10000001', 'Player'])
                    first_token = w._local_speech_tokens[affected.id]
                    unrelated_token = w._local_speech_tokens[unrelated.id]
                    self.assertIsNot(first_token, unrelated_token)
                    if boundary == 'synthesizing':
                        self.assertTrue(entered.wait(5))
                    w._on_in_combat(False, False)
                    reenabled_token = None
                    if mode == 'failed':
                        with patch('nyaatriggers.ui.profiles.write_record', side_effect=OSError('fixture failure')):
                            self.assertFalse(w._activate_profile(profile))
                    elif mode == 'save-only':
                        with patch('nyaatriggers.ui.profiles.QInputDialog.getText', return_value=('Saved only', True)):
                            w._save_new_profile()
                    else:
                        if mode == 'display-only':
                            w._trigger_display_edits['affected'] = 'Display only'
                        self.assertTrue(w._activate_profile(profile))
                        if mode == 'reenabled':
                            self.assertTrue(w._activate_profile(capture_original))
                            w._fire(affected)
                            reenabled_token = w._local_speech_tokens[affected.id]
                            self.assertIsNot(reenabled_token, first_token)
                    tts.speak('STOP')
                    release.set()
                    self.assertTrue(done.wait(5))
                    if mode == 'changed':
                        self.assertEqual(heard, [unrelated_token])
                    elif mode == 'reenabled':
                        self.assertTrue(first_token.cancelled.is_set())
                        self.assertEqual(heard, [unrelated_token, reenabled_token])
                    else:
                        self.assertEqual(heard, [first_token, unrelated_token])
                finally:
                    release.set()
                    if worker.is_alive():
                        local_queue.put(('tts', 'STOP', 1.0, 1.0, None))
                    worker.join(5)
                    self.assertFalse(worker.is_alive())
                    self.assertTrue(synth_done.wait(5))
        finally:
            case.doCleanups()

    def test_token_cancel_terminates_owned_system_and_playback_subprocesses_only(self):
        script = (
            "import sys, time\n"
            "from pathlib import Path\n"
            "Path(sys.argv[1]).touch()\n"
            "time.sleep(30)\n"
        )
        for backend in ('system-arg', 'system-stdin', 'aplay'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                ready = Path(folder) / 'ready'
                wav = Path(folder) / 'sample.wav'
                wav.write_bytes(b'RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00'
                                b'\x01\x00\x01\x00\x44\xac\x00\x00\x88\x58\x01\x00'
                                b'\x02\x00\x10\x00data\x00\x00\x00\x00')
                owner = tts.SpeechToken()
                other = tts.SpeechToken()
                attempts = []
                results = []

                def run_target():
                    tts._speech_context.validity = owner
                    tts._speech_context.deadline = None
                    try:
                        if backend == 'aplay':
                            with patch.object(tts.platform, 'system', return_value='Linux'):
                                tts._play_wav(str(wav), gen=tts._generation)
                            results.append(True)
                        else:
                            results.append(tts._run_speak_proc(
                                [sys.executable, '-c', script, str(ready)],
                                'callout', stdin_text=(backend == 'system-stdin'),
                                gen=tts._generation))
                    finally:
                        tts._speech_context.validity = None

                def fake_aplay(path):
                    for dev in ('pulse', 'default'):
                        attempts.append(dev)
                        yield dev, [sys.executable, '-c', script, str(ready), path]

                worker = threading.Thread(target=run_target, daemon=True)
                try:
                    with patch.object(tts, '_aplay_commands', side_effect=fake_aplay):
                        worker.start()
                        deadline = time.monotonic() + 5
                        while not ready.exists() and time.monotonic() < deadline:
                            time.sleep(0.01)
                        self.assertTrue(ready.exists())
                        with tts._proc_lock:
                            proc = tts._current_proc
                        self.assertIsNotNone(proc)
                        other.cancel()
                        self.assertIsNone(proc.poll(), 'unrelated token must not kill active speech')
                        owner.cancel()
                        worker.join(2)
                        self.assertFalse(worker.is_alive(), 'owner cancellation did not stop playback promptly')
                        self.assertIsNotNone(proc.poll())
                        self.assertEqual(results, [True])
                        if backend == 'aplay':
                            self.assertEqual(attempts, ['pulse'],
                                             'token cancel must not trigger fallback playback')
                finally:
                    tts.interrupt(wait=True)
                    worker.join(5)

    def test_sound_file_validity_and_direct_trigger_mutations_cancel_tokens(self):
        case = fixture.SessionUiTests()
        with patch.object(TelestoClient, 'start'), \
                patch.object(TriggeventBridge, 'is_available', return_value=False), \
                patch.object(TriggernometryBridge, 'is_available', return_value=False):
            case.setUp()
        self.addCleanup(case.doCleanups)
        w = case.window
        case.connect()
        w._local_enabled = True

        # 1. Sound-only and paired TTS+sound triggers share SpeechToken validity.
        sound_trig = Trigger(id='snd', enabled=True, tts_text='', sound_file='ding.wav')
        keep_trig = Trigger(id='keep', enabled=True, tts_text='Stay', sound_file='keep.wav')
        w._triggers = [sound_trig, keep_trig]
        w._official_triggers = {'snd': Trigger.from_dict(sound_trig.to_dict())}
        w._official_ids = {'snd'}
        w._local_ids = {'snd', 'keep'}

        local_queue = Queue()
        with patch.object(tts, '_queue', local_queue), patch.object(tts, '_ensure_worker'):
            w._fire(sound_trig)
            w._fire(keep_trig)
            items = []
            while not local_queue.empty():
                items.append(local_queue.get_nowait())
            self.assertEqual([item[0] for item in items], ['wav', 'tts', 'wav'])
            snd_token = items[0].validity
            keep_token = items[1].validity
            self.assertIsInstance(snd_token, tts.SpeechToken)
            self.assertIs(items[2].validity, keep_token)
            self.assertIsNot(snd_token, keep_token)

            w._set_trigger_enabled(sound_trig, False)
            self.assertTrue(snd_token.cancelled.is_set())
            self.assertFalse(keep_token.cancelled.is_set())
            disabled_profile = capture_profile(w, 'AlsoDisabled')
            w._profiles.append(disabled_profile)
            self.assertTrue(w._activate_profile(disabled_profile))
            self.assertFalse(keep_token.cancelled.is_set())

        for mutation in ('edit-changed', 'edit-unchanged', 'selected-edit', 'reload',
                         'reset', 'delete', 'folder-delete', 'local-off'):
            with self.subTest(mutation=mutation):
                t1 = Trigger(id='t1', name='One', fight='FolderA', enabled=True, tts_text='Old')
                t2 = Trigger(id='t2', name='Two', fight='', enabled=True, tts_text='Keep')
                w._folders = [{'id': 'f1', 'name': 'FolderA', 'parent_id': None}]
                w._triggers = [t1, t2]
                w._official_triggers = {'t1': Trigger(id='t1', name='One', fight='FolderA',
                                                      enabled=True, tts_text='Official')}
                w._official_ids = {'t1'} if mutation == 'reset' else set()
                w._local_ids = {'t1', 't2'}
                w._refresh_table()
                with patch.object(tts, '_queue', Queue()), patch.object(tts, '_ensure_worker'):
                    w._fire(t1)
                    w._fire(t2)
                tok1 = w._local_speech_tokens['t1']
                tok2 = w._local_speech_tokens['t2']
                if mutation.startswith('edit-') or mutation == 'selected-edit':
                    edited = Trigger.from_dict({
                        **t1.to_dict(),
                        'tts_text': 'Old' if mutation == 'edit-unchanged' else 'Edited',
                    })
                    with patch('nyaatriggers.ui.triggers_tab.TriggerDialog') as dlg_cls:
                        dlg = dlg_cls.return_value
                        dlg.exec.return_value = QDialog.DialogCode.Accepted
                        dlg.get_trigger.return_value = edited
                        if mutation == 'selected-edit':
                            w._search_edit.setText(t1.name)
                            w._apply_tab_filter()
                            row = next(row for row in range(w._table.rowCount())
                                       if w._table.item(row, 0).data(Qt.ItemDataRole.UserRole) == t1.id)
                            w._table.selectRow(row)
                            self.assertEqual(w._selected_row_key(), t1.id)
                            w._edit_trigger()
                            w._search_edit.clear()
                            self.assertEqual(w._triggers[0].tts_text, 'Edited')
                        else:
                            w._open_trigger_for_edit(t1)
                elif mutation == 'reload':
                    ac = fixture.ac
                    edited = {**t1.to_dict(), 'tts_text': 'New'}
                    ac.TRIGGERS_LOCAL_FILE.write_text(json.dumps({'triggers': [edited, t2.to_dict()]}))
                    with patch.multiple(ac, TRIGGERS_FILE=case.temp / 'official.json',
                                        _REPO_TRIGGERS_FILE=case.temp / 'repo.json',
                                        _REPO_RETIRED_FILE=case.temp / 'retired.json',
                                        _REPO_TRIGGERS_VERSION=case.temp / 'repo.version'):
                        TriggersTabMixin._load_triggers(w)
                    self.assertEqual(w._triggers[0].tts_text, 'New')
                    self.assertIs(w._triggers[1], t2)
                elif mutation == 'reset':
                    w._reset_trigger(t1, 0)
                elif mutation == 'delete':
                    with patch.object(w, '_selected_row_key', return_value='t1'), \
                            patch.object(w, '_selected_trigger', return_value=(t1, 0)), \
                            patch('nyaatriggers.app_common.QMessageBox.question',
                                  return_value=fixture.ac.QMessageBox.StandardButton.Yes):
                        w._delete_trigger()
                elif mutation == 'folder-delete':
                    with patch('nyaatriggers.app_common.QMessageBox.question',
                               return_value=fixture.ac.QMessageBox.StandardButton.Yes):
                        w._delete_folder('f1')
                elif mutation == 'local-off':
                    w._set_local_enabled(False)

                if mutation == 'edit-unchanged':
                    self.assertFalse(tok1.cancelled.is_set())
                    self.assertFalse(tok2.cancelled.is_set())
                elif mutation == 'local-off':
                    self.assertTrue(tok1.cancelled.is_set())
                    self.assertTrue(tok2.cancelled.is_set())
                else:
                    self.assertTrue(tok1.cancelled.is_set())
                    self.assertFalse(tok2.cancelled.is_set())


if __name__ == '__main__':
    unittest.main()
