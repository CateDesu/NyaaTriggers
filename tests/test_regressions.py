import json
import os
import queue
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nyaatriggers import drop_log
from nyaatriggers import main_window as mw
from nyaatriggers import trigger_engine as te
from nyaatriggers.timeline_parser import _strip_comment, parse
from nyaatriggers.trigger_engine import (
    Trigger, _HAVE_REGEX, _id_set, _looks_catastrophic,
    _safe_search, _safe_sub, compile_user_regex,
)
from nyaatriggers.triggernometry_bridge import TriggernometryBridge
from nyaatriggers.triggevent_bridge import TriggeventBridge
from nyaatriggers.umad_chains import ACCRETION, CRUST, ORDER_IDS, STALE_S, BlackHoleChains


def check(name, cond):
    if not cond:
        raise AssertionError(name)


def test_user_regex_guard():
    check("(a+)+ rejected", compile_user_regex("(a+)+$") is None)
    check("(\\w*)* rejected", compile_user_regex(r"(\w*)*!") is None)
    check("oversized pattern rejected", compile_user_regex("a" * 600) is None)
    check("plain regex compiles", compile_user_regex("Limit Break", 0) is not None)
    check("same pattern returns the cached object",
          compile_user_regex("Limit Break", 0) is compile_user_regex("Limit Break", 0))
    check("invalid regex returns None, not raises", compile_user_regex("(") is None)
    for pattern in (r"(?:a(?:b+)c)+", r"((a)+b)+", r"(a|b(c+)+)+", r"(?:x(?:y*)z){2,}",
                    r"(?:[^|]*\|){5}", r"(x+)+$"):
        check(f"reject {pattern}", compile_user_regex(pattern) is None)
    for pattern in (r"(?:[^|]*\|)9CFF", r"[^|]*\|[^|]*\|9CFF", r"(a|b)+", r"(\d+) stacks", r"[(+)]+"):
        check(f"allow {pattern}", compile_user_regex(pattern) is not None)
    check("escaped closing parenthesis", not _looks_catastrophic(r"x\)a+y+z"))


def test_safe_wrappers():
    check("bad backref sub leaves text unchanged",
          _safe_sub(compile_user_regex(r"(abc)"), r"\2", "abc") == "abc")
    check("normal sub still replaces",
          _safe_sub(compile_user_regex(r"abc"), "x", "abc") == "x")
    if _HAVE_REGEX:
        _t0 = time.monotonic()
        _m = _safe_search(compile_user_regex(r"(a|aa)+$"), "a" * 30 + "b")
        check("catastrophic pattern times out as no-match",
              _m is None and time.monotonic() - _t0 < 4.0)
        check("timeout guard does not break normal matches",
              _safe_search(compile_user_regex(r"(a|aa)+$"), "aaaa") is not None)

    _stdlib_rx = re.compile(r"abc")
    check("stdlib pattern search works via wrapper",
          _safe_search(_stdlib_rx, "xxabcxx") is not None)
    check("stdlib pattern sub works via wrapper",
          _safe_sub(_stdlib_rx, "y", "abc") == "y")
    check("stdlib pattern bad backref leaves text unchanged",
          _safe_sub(_stdlib_rx, r"\2", "abc") == "abc")


def test_literal_ability_ids():
    check("id set splits and uppercases", _id_set("a55d | A55E") == {"A55D", "A55E"})
    t = Trigger(log_type="21", ability_id="A55D|A55E", tts_text="x", cooldown_s=0.0)
    line = ["21", "ts", "40001234", "Boss", "a55e", "Some Ability", "10001111", "Player"]
    check("pipe id matches case-insensitively", t.matches(line) is not None)
    evil = Trigger(log_type="21", ability_id="(a+)+$", tts_text="x", cooldown_s=0.0)
    check("regex chars in ability_id match literally (never as a pattern)",
          evil.matches(line) is None)


def test_trigger_scope_cooldown_and_count_limits():
    check("unknown status_scope narrows to self",
          Trigger.from_dict({"status_scope": "byme"}).status_scope == "self")
    check("valid status_scope kept",
          Trigger.from_dict({"status_scope": "by_me"}).status_scope == "by_me")
    check("negative cooldown clamped to 0",
          Trigger.from_dict({"cooldown_s": -5}).cooldown_s == 0.0)
    for key in ("count_min", "count_max"):
        for value in ("inf", "-inf", float("inf"), float("nan")):
            check(f"invalid {key}: {value}", getattr(Trigger.from_dict({key: value}), key) == 0)
    check("decimal count", Trigger.from_dict({"count_min": "5.0"}).count_min == 5)
    check("integer count", Trigger.from_dict({"count_min": 3}).count_min == 3)


def test_cooldown_at_clock_zero():
    trigger = Trigger(log_type="21", ability_id="BEEF", cooldown_s=120.0)
    line = ["21", "ts", "40001234", "Boss", "BEEF", "Ability", "10001111", "Player"]
    with patch("time.monotonic", return_value=0.0) as clock:
        check("first match is allowed at clock zero", trigger.matches(line) is not None)
        clock.return_value = 119.0
        check("a match at clock zero starts its cooldown", trigger.matches(line) is None)
        other_source = line.copy()
        other_source[2] = "40005678"
        check("a new source has no cooldown", trigger.matches(other_source) is not None)
        clock.return_value = 120.0
        check("the original source matches when its cooldown ends",
              trigger.matches(line) is not None)
        clock.return_value = 241.0
        trigger._last_fired.update({f"4000{i:04X}": 0.0 for i in range(300)})
        trigger.matches(line)
        check("expired cooldown entries pruned on write", trigger._last_fired == {"40001234": 241.0})


def test_cooldown_key_uppercased():
    t3 = Trigger(log_type="26", tts_text="x", cooldown_s=5.0)
    line = ["26", "ts", "8d1", "Vulnerability Up", "60.0",
            "4000abcd", "Boss", "10001111", "Player"]
    check("lower-case effect id fires", t3.matches(line, me="Player") is not None)
    check("status cooldown keyed by the upper-case caster ID",
          "4000ABCD" in t3._last_fired and "8D1" not in t3._last_fired)
    check("same effect suppressed inside the cooldown",
          t3.matches(line, me="Player") is None)
    other_caster = line.copy()
    other_caster[5] = "4000DCBA"
    check("another caster can call the same effect",
          t3.matches(other_caster, me="Player") is not None)


def test_trigger_field_types():
    step = {"log_type": "21"}
    for value in (42, True, "soon", step):
        check(f"skip invalid sequence {value}", Trigger.from_dict({"sequence": value}).sequence == [])
    check("keep valid steps", Trigger.from_dict({"sequence": [step, "x", 7]}).sequence == [step])
    for key, value, expected in (
        ("ability_id", 123, "123"), ("ability_id", ["A55D"], ""), ("ability_id", 0, ""),
        ("ability_regex", 4.5, "4.5"), ("tts_text", 42, "42"), ("zone_regex", {"x": 1}, ""),
        ("fight", 9, "9"), ("sound_file", ["a.wav"], ""), ("name", 7, "7"),
        ("name", ["x"], "Unnamed"), ("id", 5, "5"), ("log_type", 26, "26"),
    ):
        check(f"load {key} from {value!r}", getattr(Trigger.from_dict({key: value}), key) == expected)
    check("replace unhashable id", isinstance(Trigger.from_dict({"id": ["x"]}).id, str))
    trigger = Trigger.from_dict({"log_type": "21", "ability_id": 123, "cooldown_s": 0})
    line = ["21", "ts", "40001234", "Boss", "123", "Ability", "10001111", "P"]
    check("numeric ability ID matches literally", trigger.matches(line) is not None)


def test_timeline_quotes_comments_and_braces():
    check("# outside quotes stripped", _strip_comment('12.3 "label" # c') == '12.3 "label" ')
    check("# inside quotes kept", _strip_comment('12.3 "a # b"') == '12.3 "a # b"')
    check("escaped quote doesn't flip string state",
          _strip_comment('12.3 "say \\"hi\\"" # c') == '12.3 "say \\"hi\\"" ')
    check("# inside single-quoted value kept",
          _strip_comment("1.0 \"x\" Ability { id: 'a#b' }") == "1.0 \"x\" Ability { id: 'a#b' }")
    check("double quote inside single-quoted value keeps string state",
          _strip_comment("1.0 \"x\" Ability { id: 'a\"b' } # c") == "1.0 \"x\" Ability { id: 'a\"b' } ")
    e = parse("1.0 \"x\" Ability { id: 'a#b' }")[0]
    check("# inside single-quoted field survives parse", e.event_fields.get("id") == "a#b")
    e = parse('1.0 "x" StartsUsing { id: "AB}C", source: "Kefka" }')[0]
    check("} inside quoted value stays in the field block",
          e.event_fields == {"id": "AB}C", "source": "Kefka"})
    e = parse('1.0 "x" StartsUsing { id: ["66[01]F", "6620"], source: "Kefka" }')[0]
    check("] inside quoted array item keeps the id key",
          e.event_fields == {"id": "(?:66[01]F|6620)", "source": "Kefka"})


def test_timeline_nonfinite_dropped():
    huge = "9" * 400
    check("400-digit time yields no entry", parse(f'{huge} "x"') == [])
    check("finite entries around an overflowing one survive",
          [e.time for e in parse(f'1.0 "a"\n{huge} "b"\n2.0 "c"')] == [1.0, 2.0])
    check("overflowing window drops the entry",
          parse(f'1.0 "x" window {huge}') == [])
    check("overflowing jump target drops the entry",
          parse(f'1.0 "x" jump {huge}') == [])
    from nyaatriggers import plugin_link
    check("timeline_frame drops non-finite times",
          plugin_link.timeline_frame([(float("inf"), "x"), (float("nan"), "y"),
                                      (1.0, "z")])
          == {"c": "timeline", "v": [[1.0, "z", "mechanic"]]})


def test_chain_loss_staleness():
    roles = {"A1": "dps", "A2": "dps", "A3": "dps", "B1": "dps", "H1": "support"}

    def _seed(engine, t):
        """Seed both Accretion players before role queues can start."""
        acts = []
        order = list(ORDER_IDS)
        for i, actor in enumerate(("A1", "A2", "A3")):
            acts += engine.on_gain(CRUST, actor, t)
            acts += engine.on_gain(order[i], actor, t)
        for i, actor in enumerate(("B1", "H1")):
            acts += engine.on_gain(CRUST, actor, t)
            acts += engine.on_gain(ACCRETION, actor, t)
            acts += engine.on_gain(order[i], actor, t)
        acts += engine.flush(t + 1)
        return acts

    t = 100.0
    eng = BlackHoleChains(role_of=lambda a: roles.get(a))
    check("chain queue started (sign placed)",
          any(a[0] == "mark" for a in _seed(eng, t)))
    stale_actions = eng.on_loss(CRUST, "A1", t + 1 + STALE_S + 5)
    check("stale Crust loss clears the held signs",
          stale_actions == [("clear", "A1"), ("clear", "B1")])
    check("stale Crust loss resets the instance", not eng._players)
    eng2 = BlackHoleChains(role_of=lambda a: roles.get(a))
    _seed(eng2, t)
    walked = eng2.on_loss(CRUST, "A1", t + 2)
    check("timely Crust loss still walks the sign",
          any(a[0] == "mark" and a[1] == "A2" for a in walked))


def test_triggernometry_disabled_replay():
    br = TriggernometryBridge()
    br.set_disabled({"guid#0", "guid#1"})
    check("disabled set cached while sidecar is down",
          br._disabled == frozenset({"guid#0", "guid#1"}))
    br._wq = queue.Queue(maxsize=100)
    br._active = True
    br._send_command({"t": "set_disabled", "ids": sorted(br._disabled)})
    replayed = json.loads(br._wq.get_nowait())
    check("start-path replay carries the cached ids",
          replayed == {"t": "set_disabled", "ids": ["guid#0", "guid#1"]})
    br._active = False


def test_triggevent_seen_reset():
    tv = TriggeventBridge()
    tv._record_seen("Spread!")
    check("phrase recorded", tv.seen_phrases() == ["Spread!"])
    tv._active = True
    tv.stop()
    check("stop() clears seen phrases", tv.seen_phrases() == [])


def test_trigger_boolean_settings():
    defaults = Trigger.from_dict({})
    check("default flags", defaults.enabled and not defaults.interrupt)
    for expected, values in (
        (True, (True, 1, 2, "true", "1", "yes")),
        (False, (False, 0, 0.0, "false", "FALSE", " False ", "0", "no", "off", "")),
    ):
        for value in values:
            trigger = Trigger.from_dict({"enabled": value, "interrupt": value})
            check(f"enabled from {value!r}", trigger.enabled is expected)
            check(f"interrupt from {value!r}", trigger.interrupt is expected)
    for value in (None, [1], {}):
        trigger = Trigger.from_dict({"enabled": value, "interrupt": value})
        check(f"default flags for {value!r}", trigger.enabled and not trigger.interrupt)


def test_compile_user_regex_refuses_without_regex_module():
    orig = te._HAVE_REGEX
    try:
        te._HAVE_REGEX = False
        te.compile_user_regex.cache_clear()
        check("no regex engine: plain pattern refused",
              te.compile_user_regex("Limit Break") is None)
        check("no regex engine: invalid pattern still None",
              te.compile_user_regex("(") is None)
    finally:
        te._HAVE_REGEX = orig
        te.compile_user_regex.cache_clear()
    check("regex engine restored: plain pattern compiles",
          te.compile_user_regex("Limit Break") is not None)


class _Stub:
    _trigger_zone_matches = mw.MainWindow._trigger_zone_matches

    def __init__(self, triggers):
        self._dps_meter = type("M", (), {"process": lambda s, f, r: None})()
        self._pet_ids = set()
        self._me_name = ""
        self._automark_rules = []
        self._settings = {}
        self._local_enabled = True
        self.timeline_calls = 0
        self._timeline = type("T", (), {
            "has_schedule": lambda s: True,
            "process_line": lambda s, f: setattr(self, "timeline_calls", self.timeline_calls + 1)})()
        self._seq_runners = []
        self._triggers = triggers
        self._zone_aliases = []
        self.fired = []
        self.appended = 0

    def _fire(self, t, m):
        self.fired.append(t.name)

    def _append_ability_line(self, fields):
        self.appended += 1


_FIELDS = "21|2025-01-01T00:00:00|40000001|Boss|9CFF|Some Ability|10000001|Me|".split("|")


def test_dispatch_budget_breaks_but_tail_runs():
    triggers = [Trigger(name=f"t{i}", log_type="21") for i in range(3)]
    w = _Stub(triggers)
    real_monotonic = time.monotonic
    vals = iter([0.0] + [100.0] * 8)
    mw.time.monotonic = lambda: next(vals, 100.0)
    try:
        mw.MainWindow._dispatch_log_line(w, _FIELDS, "|".join(_FIELDS))
    finally:
        mw.time.monotonic = real_monotonic
    check("over budget: no trigger fired", w.fired == [])
    check("over budget: line tail still ran", w.appended == 1)
    check("over budget: timeline still fed", w.timeline_calls == 1)


def test_dispatch_within_budget_matches_normally():
    t1 = Trigger(name="hit", log_type="21", cooldown_s=0.0)
    t2 = Trigger(name="miss", log_type="20")
    w = _Stub([t1, t2])
    mw.MainWindow._dispatch_log_line(w, _FIELDS, "|".join(_FIELDS))
    check("within budget: matching trigger fired", w.fired == ["hit"])
    check("within budget: line tail ran", w.appended == 1)


def test_timeline_duplicate_sync_keeps_companions_fired():
    import time as _t
    from PyQt6.QtWidgets import QApplication
    _app = QApplication.instance() or QApplication([])
    from nyaatriggers.timeline_engine import TimelineEngine

    eng = TimelineEngine()
    eng.load(parse(
        'hideall "--sync--"\n'
        '\n'
        '0.0 "--sync--" InCombat { inGameCombat: "1" } window 0,1\n'
        '50.0 "Stack" Ability { id: "1234" }\n'
        '50.0 "Spread"\n'
        '51.0 "Move"\n'
    ))
    spoken = []
    eng.tts.connect(spoken.append)
    eng.process_line(["260", "", "1", "1"])

    line = ["21", "ts", "40001234", "Kefka", "1234", "Stack", "target1"]
    eng._t0 = _t.monotonic() - 49.95
    eng.process_line(line)
    eng._tick()
    check("first pass speaks both same-time entries", spoken == ["Stack", "Spread"])

    eng._t0 = _t.monotonic() - 50.15
    eng.process_line(line)
    eng._tick()
    check("duplicate sync line does not re-speak the companion",
          spoken == ["Stack", "Spread"])

    eng._t0 = _t.monotonic() - 51.05
    eng._tick()
    check("the later entry still speaks once", spoken == ["Stack", "Spread", "Move"])


def test_ws_replay_state_includes_incombat():
    from PyQt6.QtWidgets import QApplication
    _app = QApplication.instance() or QApplication([])
    from nyaatriggers.ws_client import WSClient

    c = WSClient()
    got = []
    c.raw_message.connect(got.append)
    state = {"type": "InCombat", "inACTCombat": True, "inGameCombat": True}
    c._on_message(json.dumps(state))
    got.clear()
    c.replay_state()
    check("cached incombat state replays",
          [json.loads(message) for message in got] == [state])


class _StatusStub(_Stub):
    def __init__(self, triggers):
        super().__init__(triggers)
        self.cancelled = []

    def _cancel_status_timers_for_status(self, fields):
        self.cancelled.append(fields)

    def _umad_chain_line(self, fields):
        pass

    def _umad_gaze_line(self, fields):
        pass


def test_piped_expiry_warn_swallows_loss_line():
    t = Trigger(name="vuln", log_type="26|30", status_scope="any",
                cooldown_s=0.0, expiry_warn_s=5.0)
    w = _StatusStub([t])
    fields = ("30|2025-01-01T00:00:00|1F4|Vuln Up|30.0|40000001|Boss|"
              "40000002|Boss Add|00|").split("|")
    mw.MainWindow._dispatch_log_line(w, fields, "|".join(fields))
    check("loss line cancelled the armed warning", len(w.cancelled) == 1)
    check("loss line did not speak the expiry warning", w.fired == [])
    check("line tail still ran", w.appended == 1)


def test_mixed_pipe_drops_phantom_ability_id():
    check("00|21 drops the ability id",
          Trigger.from_dict({"log_type": "00|21", "ability_id": "A55B"}).ability_id == "")
    check("plain 00 still drops the ability id",
          Trigger.from_dict({"log_type": "00", "ability_id": "A55B"}).ability_id == "")
    check("21|22 keeps the ability id",
          Trigger.from_dict({"log_type": "21|22", "ability_id": "A55B"}).ability_id == "A55B")
    check("26|30 keeps the effect id",
          Trigger.from_dict({"log_type": "26|30", "ability_id": "1F4"}).ability_id == "1F4")

    t = Trigger.from_dict({"log_type": "00|21", "ability_id": "A55B",
                           "ability_regex": "RareChatPhrase", "cooldown_s": 0})
    check("chat text at field 4 no longer matches the dropped id",
          t.matches("00|ts|pid|name|A55B|chat text".split("|")) is None)
    check("the regex still matches the chat text",
          t.matches("00|ts|pid|name|x|RareChatPhrase here".split("|")) is not None)

    t = Trigger.from_dict({"log_type": "21|22", "ability_id": "A55B",
                           "cooldown_s": 0})
    line = ["21", "ts", "40001234", "Boss", "a55b", "Some Ability",
            "10001111", "Player"]
    check("all-indexed pipe still matches the id at field 4",
          t.matches(line) is not None)


def test_mixed_pipe_drops_expiry_warn():
    check("26|21 drops the expiry warn",
          Trigger.from_dict({"log_type": "26|21", "expiry_warn_s": 5}).expiry_warn_s == 0.0)
    check("26|30 keeps the expiry warn",
          Trigger.from_dict({"log_type": "26|30", "expiry_warn_s": 5}).expiry_warn_s == 5.0)
    check("26 alone keeps the expiry warn",
          Trigger.from_dict({"log_type": "26", "expiry_warn_s": 5}).expiry_warn_s == 5.0)
    check("30 alone still drops the expiry warn",
          Trigger.from_dict({"log_type": "30", "expiry_warn_s": 5}).expiry_warn_s == 0.0)
    check("21 alone still drops the expiry warn",
          Trigger.from_dict({"log_type": "21", "expiry_warn_s": 5}).expiry_warn_s == 0.0)


def test_mixed_pipe_warn_trigger_fires_on_both_halves():
    t = Trigger.from_dict({"name": "mixed", "log_type": "26|21",
                           "ability_id": "1F4", "status_scope": "any",
                           "cooldown_s": 0.0, "expiry_warn_s": 5.0})
    w = _StatusStub([t])
    gain = ("26|2025-01-01T00:00:00|1F4|Vuln Up|30.0|40000001|Boss|"
            "40000002|Boss Add|00|").split("|")
    mw.MainWindow._dispatch_log_line(w, gain, "|".join(gain))
    check("26|21 speaks on the gain line", w.fired == ["mixed"])
    cast = ("21|2025-01-01T00:00:00|40000001|Boss|1F4|Some Ability|"
            "10000001|Me|").split("|")
    mw.MainWindow._dispatch_log_line(w, cast, "|".join(cast))
    check("26|21 speaks on the ability line too",
          w.fired == ["mixed", "mixed"])
    check("line tails still ran", w.appended == 2)


def test_log_type_whitespace_at_load():
    check("padded log type is stripped",
          Trigger.from_dict({"log_type": " 21"}).log_type == "21")
    t = Trigger.from_dict({"log_type": " 21", "ability_id": "A55B",
                           "cooldown_s": 0})
    line = ["21", "ts", "40001234", "Boss", "a55b", "Some Ability",
            "10001111", "Player"]
    check("stripped log type now matches", t.matches(line) is not None)
    check("padded pipe still parses its parts",
          Trigger.from_dict({"log_type": " 21|22 ", "ability_id": "A55B"}).ability_id == "A55B")

    t = Trigger.from_dict({"log_type": " "})
    check("whitespace only log type takes the default at load",
          t.log_type == "20")
    check("the save round trip no longer flips dead to live",
          Trigger.from_dict(t.to_dict()).log_type == "20")


class _DedupWin:
    _pipe_parts = staticmethod(mw.MainWindow._pipe_parts)
    _matcher_key = staticmethod(mw.MainWindow._matcher_key)
    _is_duplicate = mw.MainWindow._is_duplicate

    def __init__(self, triggers):
        self._triggers = triggers


def test_is_duplicate_pipe_overlap():
    def trig(**kw):
        return Trigger(cooldown_s=0, **kw)

    w = _DedupWin([trig(name="old", log_type="21", ability_id="A55D",
                        fight="DSR")])
    check("imported 21|22 collides with an existing plain 21",
          w._is_duplicate(trig(name="new", log_type="21|22",
                               ability_id="A55D", fight="DSR")) is not None)
    check("pipe id overlaps per part",
          w._is_duplicate(trig(name="new", log_type="21",
                               ability_id="a55d|A55E", fight="DSR")) is not None)
    check("the fight tag compares case blindly",
          w._is_duplicate(trig(name="new", log_type="21",
                               ability_id="A55D", fight="dsr")) is not None)

    w_pipe = _DedupWin([trig(name="old", log_type="21|22",
                             ability_id="A55D|A55E", fight="DSR")])
    check("a pinned single id collides with an existing pipe",
          w_pipe._is_duplicate(trig(name="new", log_type="22",
                                    ability_id="A55E", fight="DSR")) is not None)

    check("disjoint log types never collide",
          w._is_duplicate(trig(name="new", log_type="20",
                               ability_id="A55D", fight="DSR")) is None)
    check("a different fight never collides",
          w._is_duplicate(trig(name="new", log_type="21",
                               ability_id="A55D", fight="TOP")) is None)
    check("a different id on the same type does not collide",
          w._is_duplicate(trig(name="new", log_type="21",
                               ability_id="A55E", fight="DSR")) is None)
    check("a matcherless row is never a duplicate",
          w._is_duplicate(trig(name="new", log_type="21",
                               fight="DSR")) is None)
    check("an id row and a regex row never collide",
          w._is_duplicate(trig(name="new", log_type="21",
                               ability_regex="a55d", fight="DSR")) is None)
    w_rx = _DedupWin([trig(name="old", log_type="21",
                           ability_regex="Flare", fight="DSR")])
    check("same regex on the same type collides, case blind",
          w_rx._is_duplicate(trig(name="new", log_type="21|22",
                                  ability_regex="flare", fight="DSR")) is not None)


def test_feed_loss_cancels_pending_local_warnings():
    import types
    from PyQt6.QtWidgets import QApplication
    from nyaatriggers.ui.instance_tab import InstanceTabMixin
    _app = QApplication.instance() or QApplication([])

    class _Lbl:
        def setText(self, _t):
            pass

        def setStyleSheet(self, _s):
            pass

    class _Host:
        _on_status_changed = InstanceTabMixin._on_status_changed

        def __init__(self):
            self._status_lbl = _Lbl()
            self._conn_btn = _Lbl()
            self._zone_lbl = _Lbl()
            self._plugin_link = types.SimpleNamespace(send_clear=lambda: None)
            meter = types.SimpleNamespace()
            meter.calls = []
            meter.feed_lost = lambda: meter.calls.append("feed_lost")
            self._dps_meter = meter
            self.cleared = []

        def _zone_banner_text(self):
            return "z"

        def _clear_status_timers(self):
            self.cleared.append("status")

        def _clear_seq_runners(self):
            self.cleared.append("seq")

        def _clear_callout_dedup(self):
            self.cleared.append("guest")

        def _clear_actor_state(self):
            self.cleared.append("actors")

    host = _Host()
    host._on_status_changed(False, "Disconnected")
    check("feed loss drops pending status warnings", "status" in host.cleared)
    check("feed loss drops in-flight sequences", "seq" in host.cleared)
    check("feed loss drops pending guests", "guest" in host.cleared)
    check("feed loss drops actor state", "actors" in host.cleared)
    check("feed loss closes the meter encounter and combat edge",
          "feed_lost" in host._dps_meter.calls)

    host2 = _Host()
    host2._ws = types.SimpleNamespace(request_combatants_once=lambda: None)
    host2._push_timeline_to_plugin = lambda: None
    host2._umad_chain_enabled = False
    host2._on_status_changed(True, "Connected")
    check("a connect clears nothing",
          host2.cleared == [] and host2._dps_meter.calls == [])


def load_tests(loader, tests, pattern):
    for name, function in sorted(globals().items()):
        if name.startswith("test_") and callable(function):
            tests.addTest(unittest.FunctionTestCase(function))
    return tests


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        drop_log._LOG_FILE = Path(directory) / "nyaatriggers.log"
        unittest.main()
