import threading
import unittest
from unittest.mock import patch

from PyQt6.QtCore import QThread

from nyaatriggers import record_store
from nyaatriggers.prog_session import ProgSessions
from nyaatriggers.telesto_client import TelestoClient
from nyaatriggers.trigger_engine import Trigger
from nyaatriggers.triggevent_bridge import TriggeventBridge
from nyaatriggers.triggernometry_bridge import TriggernometryBridge
from nyaatriggers.ui import instance_tab
from tests import test_session_ui
from tests.test_session_features import PLAYER, ability


class HotPathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_session_ui.SessionUiTests.setUpClass()

    def setUp(self):
        self.fixture = test_session_ui.SessionUiTests()
        with patch.object(TelestoClient, 'start'), \
                patch.object(TriggeventBridge, 'is_available', return_value=False), \
                patch.object(TriggernometryBridge, 'is_available', return_value=False):
            self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.window = self.fixture.window

    def test_dispatch_rejects_irrelevant_events_before_cached_zone_matching(self):
        window = self.window
        window._local_enabled = window._connected = True
        window._awaiting_zone_metadata = False
        window._zone_aliases = ('Arena',)
        active = Trigger(log_type='20|21', ability_id='CAFE', zone_regex='Arena',
                         tts_text='Out', cooldown_s=0)
        window._triggers = [Trigger(log_type='20', ability_id='CAFE', zone_regex='Other')
                            for _ in range(2000)] + [active]
        instance_tab._zone_pattern_matches.cache_clear()
        fields = ['20', 'ts', '40000001', 'Boss', 'BEEF', 'Cast', PLAYER, 'Player']
        with patch.object(instance_tab, '_safe_search', wraps=instance_tab._safe_search) as search, \
                patch('nyaatriggers.main_window.speak') as speech:
            window._dispatch_log_line(fields, '|'.join(fields))
            search.assert_not_called()
            fields[4] = 'CAFE'
            for _ in range(4):
                window._dispatch_log_line(fields, '|'.join(fields))
            self.assertEqual(search.call_count, 2)
            self.assertEqual(speech.call_count, 4)
            self.assertTrue(all(not t._last_fired for t in window._triggers[:-1]))

        active.zone_regex = 'Other'
        self.assertFalse(window._trigger_zone_matches(active))
        window._zone_aliases = ('Other',)
        self.assertTrue(window._trigger_zone_matches(active))
        window._zone_aliases = ('Arena',)
        window._awaiting_zone_metadata = True
        self.assertTrue(window._trigger_zone_matches(active))
        window._awaiting_zone_metadata = False
        self.assertFalse(window._trigger_zone_matches(active))

    def test_queued_native_callouts_keep_repeated_phrases(self):
        window = self.window
        window._connected = window._triggevent_mode = window._triggernometry_mode = True
        for kind, cls in (('triggevent', TriggeventBridge), ('triggernometry', TriggernometryBridge)):
            with self.subTest(engine=kind):
                bridge = cls(window)
                bridge._active, bridge._gen = True, 1
                setattr(window, '_' + kind, bridge)
                bridge.tts.connect(getattr(window, '_on_' + kind + '_tts'))
                errors = []

                def reader():
                    try:
                        for seq in (1, 2):
                            message = {'t': 'callout', 'id': str(seq), 'seq': seq,
                                       'tts': 'Out', 'tts_only': True}
                            bridge._dispatch(message, gen=1)
                    except Exception as exc:
                        errors.append(exc)

                with patch('nyaatriggers.ui.engines.speak') as speech:
                    worker = threading.Thread(target=reader)
                    worker.start()
                    worker.join(5)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(errors, [])
                    speech.assert_not_called()
                    self.fixture.app.processEvents()
                    self.assertEqual(speech.call_count, 2)
                bridge._active = False

    def test_slow_recap_storage_does_not_block_dispatch_and_close_flushes(self):
        window = self.window
        self.fixture.connect()
        self.fixture.start_session()
        window._on_in_combat(True, True)
        self.fixture.line(ability())
        sessions = window._prog_sessions
        sessions.poll_saves(wait=True)
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        actual = record_store.os.fsync
        threads = []

        def stalled(fd):
            threads.append(QThread.currentThread() == self.fixture.app.thread())
            entered.set()
            if not release.wait(5):
                raise OSError('Test writer was not released')
            actual(fd)

        with patch.object(record_store.os, 'fsync', side_effect=stalled):
            self.fixture.line(['25', 'ts', PLAYER, 'Player'])
            self.assertTrue(entered.wait(5))
            self.assertFalse(release.is_set())
            self.fixture.line(ability())
            self.assertEqual(window._recap_list.count(), 1)
            release.set()
            window.close()
            for worker in window._dps_write_threads:
                worker.join(timeout=5)
                self.assertFalse(worker.is_alive())
            window.close()
        self.assertTrue(threads)
        self.assertFalse(any(threads))
        saved = ProgSessions(self.fixture.temp / 'prog_sessions')
        session = saved.sessions[0]
        pull = session['pulls'][0]
        self.assertEqual(pull['recap_count'], 1)
        recaps, errors = saved.recaps.load(session['id'], pull['id'])
        self.assertEqual(errors, [])
        self.assertEqual(len(recaps), 1)
        self.assertEqual(session['state'], 'ended')


if __name__ == '__main__':
    unittest.main()
