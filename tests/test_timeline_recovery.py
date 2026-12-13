from itertools import product
from pathlib import Path
import unittest
from unittest.mock import patch

from PyQt6.QtCore import QCoreApplication

from nyaatriggers.timeline_engine import TimelineEngine
from nyaatriggers.timeline_parser import parse


APP = QCoreApplication.instance() or QCoreApplication([])
COMBAT = ["260", "", "1", "1"]
CAST = ["20", "", "40000001", "Boss", "ABCD", "Cast"]


class TimelineRecoveryTests(unittest.TestCase):
    def test_backward_sync_rearms_local_speech_outside_its_window(self):
        engine = TimelineEngine()
        engine.load(parse('10 "Loop cue" StartsUsing { id: "ABCD" } window 1,1 jump 2'))
        self.addCleanup(engine.reset)
        spoken = []
        engine.tts.connect(spoken.append)
        with patch("time.monotonic", return_value=1000.0) as now:
            engine.process_line(COMBAT)
            for cast_at in (1009.5, 1017.0, 1024.5):
                now.return_value = cast_at
                engine.process_line(CAST)
                engine.process_line(CAST)
                self.assertEqual(engine.current_time(), 2)
        self.assertEqual(spoken, ["Loop cue"] * 3)

    def test_backward_sync_with_wide_window_rearms_each_loop_and_skips_immediate_duplicates(self):
        for kind in ("jump", "forcejump"):
            with self.subTest(kind=kind):
                engine = TimelineEngine()
                engine.load(parse(f'2 "Warning"\n4 "Loop" Ability {{ id: "ABCD" }} window 10,10 {kind} 1'))
                self.addCleanup(engine.reset)
                spoken = []
                engine.tts.connect(spoken.append)
                now = [1000.0]
                line = ["21", "ts", "40000001", "Boss", "ABCD", "Loop"]
                with patch("time.monotonic", side_effect=lambda: now[0]):
                    engine.start()
                    for loop in range(3):
                        now[0] += 3.8 if loop == 0 else 2.8
                        engine.process_line(line)
                        engine.process_line(line)
                        self.assertEqual(engine.current_time(), 1.0)
                self.assertEqual(spoken, ["Loop"] * 3)

    def test_forward_jump_skips_anchor_cue_at_target_timestamp(self):
        engine = TimelineEngine()
        schedule = Path(__file__).resolve().parents[1] / "timelines" / "mount_rokkon.cactbot.txt"
        engine.load(parse(schedule.read_text(encoding="utf-8")))
        self.addCleanup(engine.reset)
        spoken = []
        engine.tts.connect(spoken.append)
        now = [1000.0]
        with patch("time.monotonic", side_effect=lambda: now[0]):
            engine.start()
            engine._snap(7239.0)
            spoken.clear()
            for _ in range(40):
                now[0] += 0.05
                engine._tick()
        self.assertEqual(spoken, ["Enkyo"])

    def test_refresh_between_vanguard_ticks_preserves_the_armed_forcejump(self):
        engine = TimelineEngine()
        schedule = Path(__file__).resolve().parents[1] / "timelines" / "vanguard.cactbot.txt"
        source = schedule.read_text(encoding="utf-8")
        engine.load(parse(source))
        self.addCleanup(engine.reset)
        with patch("time.monotonic", return_value=1000.0) as now:
            engine.start()
            now.return_value = 2158.88
            engine._tick()
            now.return_value = 2158.92
            engine.load(parse(source), preserve_time=True)
            engine._tick()
            self.assertAlmostEqual(engine.current_time(), 1085)

    def test_refresh_skips_a_new_past_forcejump(self):
        engine = TimelineEngine()
        source = '5 "Existing cue"\n10 "Next cue"'
        engine.load(parse(source))
        self.addCleanup(engine.reset)
        with patch("time.monotonic", return_value=1000.0) as now:
            engine.start()
            now.return_value = 1006.0
            engine._tick()
            engine.load(parse('4 "--new--" forcejump 0\n' + source), preserve_time=True)
            engine._tick()
            self.assertEqual(engine.current_time(), 6)

    def test_refresh_preserves_duplicate_suppression_for_the_current_loop(self):
        hit = ["22", "ts", "40000001", "Boss", "ABCD", "Loop"]
        for kind in ("jump", "forcejump"):
            with self.subTest(kind=kind):
                engine = TimelineEngine()
                source = f'4 "Loop" Ability {{ id: "ABCD" }} window 10,10 {kind} 1'
                engine.load(parse(source))
                self.addCleanup(engine.reset)
                spoken = []
                engine.tts.connect(spoken.append)
                with patch("time.monotonic", return_value=1000.0) as now:
                    engine.start()
                    now.return_value = 1004.0
                    if kind == "forcejump":
                        engine._tick()
                    else:
                        engine.process_line(hit)
                    self.assertEqual(spoken, ["Loop"])

                    now.return_value = 1004.1
                    engine.load(parse('0 "--new--"\n' + source), preserve_time=True)
                    engine.process_line(hit)
                    self.assertEqual(spoken, ["Loop"])
                    self.assertAlmostEqual(engine.current_time(), 1.1)

                    now.return_value = 1007.0
                    engine.process_line(hit)
                    self.assertEqual(spoken, ["Loop", "Loop"])
                    self.assertEqual(engine.current_time(), 1)

    def test_early_backward_sync_before_target_rearms_loop_and_blocks_interleaved_and_late_duplicates(self):
        # Early match while old_t < target < entry.time must still rearm Loop 2.
        for kind in ("jump", "forcejump"):
            with self.subTest(case="early_before_target", kind=kind):
                engine = TimelineEngine()
                engine.load(parse(f'2 "Warning"\n4 "Loop" Ability {{ id: "ABCD" }} window 10,10 {kind} 1'))
                self.addCleanup(engine.reset)
                spoken = []
                engine.tts.connect(spoken.append)
                now = [1000.0]
                line = ["21", "ts", "40000001", "Boss", "ABCD", "Loop"]
                with patch("time.monotonic", side_effect=lambda: now[0]):
                    engine.start()
                    now[0] += 0.5
                    engine.process_line(line)
                    now[0] += 2.8
                    engine.process_line(line)
                    now[0] += 2.8
                    engine.process_line(line)
                self.assertEqual(spoken, ["Loop"] * 3)

        # Interleaved non-backward sync within 0.5s must not allow duplicate AoE hits to repeat.
        engine = TimelineEngine()
        engine.load(parse('1 "--debuff--" GainsEffect { effectId: "123" }\n'
                          '4 "Loop" Ability { id: "ABCD" } window 10,10 jump 1'))
        self.addCleanup(engine.reset)
        spoken = []
        engine.tts.connect(spoken.append)
        now = [1000.0]
        hit = ["22", "ts", "40000001", "Boss", "ABCD", "Loop"]
        debuff = ["26", "ts", "123", "Bleed", "15", "40000001", "Boss", "10000001", "Player"]
        with patch("time.monotonic", side_effect=lambda: now[0]):
            engine.start()
            now[0] = 1003.8
            for _ in range(4):
                now[0] += 0.001
                engine.process_line(hit)
                engine.process_line(debuff)
        self.assertEqual(spoken, ["Loop"])

        # Timed backward forcejump suppresses a slightly late sync line from the same cast.
        engine = TimelineEngine()
        engine.load(parse('2 "Warning"\n4 "Loop" Ability { id: "ABCD" } window 10,10 forcejump 1'))
        self.addCleanup(engine.reset)
        spoken = []
        engine.tts.connect(spoken.append)
        now = [1000.0]
        with patch("time.monotonic", side_effect=lambda: now[0]):
            engine.start()
            now[0] = 1002.0
            engine._tick()
            now[0] = 1004.0
            engine._tick()
            now[0] = 1004.1
            engine.process_line(["21", "ts", "40000001", "Boss", "ABCD", "Loop"])
        self.assertEqual(spoken, ["Warning", "Loop"])

    def test_midpull_sync_skips_past_cues_and_speaks_the_next_instruction(self):
        engine = TimelineEngine()
        engine.load(parse('1 "Missed cue"\n100 "--sync--" StartsUsing { id: "ABCD" } '
                          'window 1000,1000\n105 "Next mechanic"'))
        self.addCleanup(engine.reset)
        spoken = []
        engine.tts.connect(spoken.append)
        now = [1000.0]
        with patch("time.monotonic", side_effect=lambda: now[0]):
            engine.process_line(CAST)
            self.assertAlmostEqual(engine.current_time(), 100)
            self.assertEqual(spoken, [])
            now[0] += 5.1
            engine._tick()
            self.assertEqual(spoken, ["Next mechanic"])

    def test_recovery_matches_uninterrupted_clocks_and_future_calls(self):
        schedules = (
            '0 "First"\n3 "Second"\n8 "Third"',
            '1 "Cue"\n2 "--loop--" forcejump 0',
            '1 "Once"\n3 "Again"\n4 "--loop--" forcejump 2',
            '1 "First"\n2 "--skip--" forcejump 10\n11 "Next"',
            '1 "First"\n30 "--sync--" StartsUsing { id: "ABCD" } window 60,60\n35 "Next"',
            '1 "First"\n3 "--stop--" StartsUsing { id: "ABCD" } jump 0\n8 "Later"',
        )
        for schedule, stop, cast_at in product(schedules, range(1, 25), (None, 2, 5)):
            with self.subTest(schedule=schedule, stop=stop, cast_at=cast_at):
                now = [1000.0]
                reference, recovered = TimelineEngine(), TimelineEngine()
                reference.load(parse(schedule))
                recovered.load(parse(schedule))
                old_calls, new_calls = [], []
                reference.tts.connect(old_calls.append)
                recovered.tts.connect(new_calls.append)
                events = [(1000.0, COMBAT)]
                with patch("time.monotonic", side_effect=lambda: now[0]):
                    reference.process_line(COMBAT)
                    for step in range(1, stop * 2 + 2):
                        now[0] = 1000 + step / 2
                        reference._tick()
                        if step / 2 == cast_at:
                            reference.process_line(CAST)
                            events.append((now[0], CAST))
                    recovered.resume(events)
                    self.assertEqual(new_calls, [])
                    self.assertEqual(recovered.is_active(), reference.is_active())
                    self.assertAlmostEqual(recovered.current_time(), reference.current_time())
                    old_calls.clear()
                    for _ in range(12):
                        now[0] += 0.5
                        reference._tick()
                        recovered._tick()
                    self.assertEqual(new_calls, old_calls)
                reference.reset()
                recovered.reset()

    def test_long_pause_skips_repeated_loops_without_replaying_each_one(self):
        engine = TimelineEngine()
        engine.load(parse('1 "Cue"\n2 "--loop--" forcejump 0'))
        self.addCleanup(engine.reset)
        with patch("time.monotonic", return_value=1000000.5), \
                patch.object(engine, "_tick", wraps=engine._tick) as tick:
            engine.resume([(1000, COMBAT)])
            self.assertEqual(engine.current_time(), 0.5)
            self.assertLess(tick.call_count, 10)

    def test_fractional_jumps_preserve_elapsed_recovery_time(self):
        for jump, expected, cue in ((0, 0.6, 1), (1.1, 1.5, 1.9), (10, 15.2, 16)):
            with self.subTest(jump=jump):
                engine = TimelineEngine()
                engine.load(parse(f'{cue} "Cue"\n2.3 "--jump--" forcejump {jump}'))
                self.addCleanup(engine.reset)
                spoken = []
                engine.tts.connect(spoken.append)
                now = [1007.5]
                with patch("time.monotonic", side_effect=lambda: now[0]):
                    engine.resume([(1000, COMBAT)])
                    self.assertAlmostEqual(engine.current_time(), expected)
                    self.assertEqual(spoken, [])
                    now[0] += cue - expected + 0.01
                    engine._tick()
                    engine._tick()
                    self.assertEqual(spoken, ["Cue"])

    def test_fractional_recovery_finishes_at_a_loop_boundary(self):
        engine = TimelineEngine()
        engine.load(parse('2.3 "--jump--" forcejump 1.1'))
        self.addCleanup(engine.reset)
        tick = engine._tick
        calls = []

        def bounded_tick():
            calls.append(None)
            self.assertLess(len(calls), 20)
            tick()

        with patch("time.monotonic", return_value=1003.5), \
                patch.object(engine, "_tick", side_effect=bounded_tick):
            engine.resume([(1000, COMBAT)])
            self.assertAlmostEqual(engine.current_time(), 1.1)

    def test_fractional_loops_keep_time_after_a_large_skip(self):
        for jump, elapsed, expected in ((0, 1000000.5, 1.9), (1.1, 1000.5, 2.1)):
            with self.subTest(jump=jump):
                engine = TimelineEngine()
                engine.load(parse(f'2.3 "--jump--" forcejump {jump}'))
                self.addCleanup(engine.reset)
                with patch("time.monotonic", return_value=1000 + elapsed), \
                        patch.object(engine, "_tick", wraps=engine._tick) as tick:
                    engine.resume([(1000, COMBAT)])
                    self.assertAlmostEqual(engine.current_time(), expected, places=6)
                    self.assertLess(tick.call_count, 20)

    def test_umad_recovery_keeps_elapsed_time_after_the_phase_jump(self):
        engine = TimelineEngine()
        schedule = Path(__file__).resolve().parents[1] / "timelines" / "UMAD.txt"
        engine.load(parse(schedule.read_text()))
        self.addCleanup(engine.reset)
        with patch("time.monotonic", return_value=1390.1):
            engine.resume([(1000.1, COMBAT)])
            self.assertAlmostEqual(engine.current_time(), 500.8)

    def test_umad_phase_cast_sync_accepts_english_and_japanese_kefka(self):
        timelines = Path(__file__).resolve().parents[1] / "timelines"
        cases = (("Kefka", "40000001", 497), ("ケフカ", "40000001", 497),
                 ("Other Boss", "40000001", 370), ("ケフカ", "10000001", 370))
        for filename, (source, actor_id, expected) in product(("UMAD.txt", "dancing_mad.cactbot.txt"), cases):
            with self.subTest(filename=filename, source=source, actor_id=actor_id):
                engine = TimelineEngine()
                engine.load(parse((timelines / filename).read_text(encoding="utf-8")))
                self.addCleanup(engine.reset)
                with patch("time.monotonic", return_value=1000.0) as now:
                    engine.process_line(COMBAT)
                    now.return_value = 1370.0
                    engine.process_line(["20", "ts", actor_id, source, "C3F7", "Aero III Assault"])
                    self.assertEqual(engine.current_time(), expected)

    def test_localized_actor_alias_keeps_explicit_source_regex(self):
        engine = TimelineEngine()
        engine.load(parse('5 "--sync--" StartsUsing { id: "C3F7", source: "^Kefka$" } jump 10'))
        self.addCleanup(engine.reset)
        with patch("time.monotonic", return_value=1000.0) as now:
            engine.process_line(COMBAT)
            now.return_value = 1005.0
            engine.process_line(["20", "ts", "40000001", "ケフカ", "C3F7", ""])
            self.assertEqual(engine.current_time(), 5)
            engine.process_line(["20", "ts", "40000001", "Kefka", "C3F7", ""])
            self.assertEqual(engine.current_time(), 10)

    def test_recovery_keeps_existing_signal_blocking(self):
        engine = TimelineEngine()
        engine.load(parse('1 "Cue"'))
        self.addCleanup(engine.reset)
        engine.blockSignals(True)
        with patch("time.monotonic", return_value=1002):
            engine.resume([(1000, COMBAT)])
        self.assertTrue(engine.signalsBlocked())
        self.assertIsNone(engine._replay_now)

    def test_actor_control_data_and_added_combatant_metadata_syncs(self):
        engine = TimelineEngine()
        schedule = (
            '0.0 "--sync--" ActorControl { command: "80000027", data0: "15", data1: "02", data2: "330A" } window 10,10 jump 3000.5\n'
            '0.0 "--sync--" AddedCombatant { npcNameId: "14380", name: "Lindschrat", job: "00", level: "64", ownerId: "0{4}", worldId: "00" } window 10,10 jump 3000.5\n'
            '3000.5 "Phase 2"\n'
        )
        engine.load(parse(schedule))
        self.addCleanup(engine.reset)
        engine.process_line(COMBAT)
        engine.process_line(["33", "2026-01-01T00:00:00Z", "800375D2", "80000027", "15", "02", "330A", "00"])
        self.assertGreaterEqual(engine.current_time(), 3000.5)

        engine.reset()
        from nyaatriggers.ui.instance_tab import InstanceTabMixin
        qhost = InstanceTabMixin()
        qhost._awaiting_zone_metadata = True
        qhost._timeline_reset_on_combat_end = False
        qhost._pending_timeline_events = []
        with patch("time.monotonic", side_effect=[1000.0, 1000.5, 1001.0, 1001.0]):
            qhost._queue_timeline_event(COMBAT)
            qhost._queue_timeline_event(
                ["03", "2026-01-01T00:00:01Z", "40000010", "Lindschrat", "00", "64", "0000", "00", "", "14380", "19000"]
            )
            engine.resume(qhost._pending_timeline_events)
            self.assertGreaterEqual(engine.current_time(), 3000.5)

    def test_jump_zero_sync_clears_plugin_timeline_clock(self):
        from collections import deque
        from nyaatriggers.ui.connection import ConnectionMixin
        from nyaatriggers.ui.instance_tab import InstanceTabMixin
        from nyaatriggers.ui.timeline_tab import TimelineTabMixin

        class FakePlugin:
            def __init__(self):
                self.calls = []
            def send_timeline(self, entries):
                self.calls.append(("timeline", len(entries)))
            def send_tick(self, t):
                self.calls.append(("tick", t))
            def send_clear(self, keep_dps=False):
                self.calls.append(("clear", keep_dps))

        class Harness(InstanceTabMixin, ConnectionMixin, TimelineTabMixin):
            def __init__(self):
                self._timeline = TimelineEngine()
                self._plugin_link = FakePlugin()
                self._cactbot_mode = True
                self._local_enabled = False
                self._global_local_on_flag = True
                self._awaiting_zone_metadata = False
                self._timeline_reset_on_combat_end = False
                self._timeline_from_cactbot = True
                self._pending_timeline_events = []
                self._in_game_combat = False
                self._raw_capture = deque(maxlen=100)
                self._triggers = []
                self._seq_runners = []
                self._status_timers = []
                self._automark_rules = []
                self._settings = {}
                self._match_zone = ""
                self._current_zone = ""
                self._current_zone_id = 0
                self._me_name = ""
                self._me_id = ""
                self._dps_meter = type("M", (), {"process": lambda *a, **k: None, "set_in_combat": lambda *a, **k: None})()
            def _append_ability_line(self, fields): pass
            def _cancel_status_timers_for_status(self, fields): pass

        h = Harness()
        self.addCleanup(h._timeline.reset)
        h._timeline.load(parse(
            '0.0 "--Reset--" SystemLogMessage { id: "7DE" } window 0,100000 jump 0\n'
            '10.0 "Boss Hit"\n'
        ))
        h._on_in_combat(True, True)
        self.assertTrue(h._timeline.is_active())
        h._plugin_link.calls.clear()
        h._on_log_line("41|2026-01-01T00:01:00Z|0|7DE|0|0|0")
        self.assertFalse(h._timeline.is_active())
        self.assertEqual(h._plugin_link.calls, [("clear", True), ("timeline", 1)])

        # Reloading a timeline mid-pull via _load_timeline_for_zone must also clear the plugin clock.
        h._on_in_combat(True, True)
        self.assertTrue(h._timeline.is_active())
        h._plugin_link.calls.clear()
        h._cactbot_zone_entry = lambda: None
        h._load_timeline_for_zone("")
        self.assertFalse(h._timeline.is_active())
        self.assertEqual(h._plugin_link.calls, [("clear", True), ("timeline", 0)])


if __name__ == "__main__":
    unittest.main()
