from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtWidgets import QApplication, QDialog

from nyaatriggers import triggevent_custom as custom
from nyaatriggers.triggevent_bridge import TriggeventBridge
from nyaatriggers.triggevent_dialog import TriggeventDialog
from nyaatriggers.ui.custom_triggevent import CustomTriggeventMixin

APP = QApplication.instance() or QApplication([])


def example():
    data = custom.new_trigger("Example fight", 123)
    data["name"] = "Debuff direction"
    data["start"]["ids"] = "A123 | A124"
    data["steps"] = [
        {"kind": "wait", "event": "cast", "ids": "B123", "target": "any"},
        {"kind": "callout", "condition": "start_id", "ids": "A123",
         "text": "{start.target}, go left", "otherwise": "{start.target}, go right"},
    ]
    return data


def validation_cases():
    cases = []

    def add(label, valid, change):
        row = example()
        change(row)
        cases.append({"label": label, "valid": valid, "definition": row})

    for char in (" ", "\t", "\n", "\x1c", "\x85", "\u00a0", "\u2007", "\u202f", "\u3000"):
        add(f"ID spacing U+{ord(char):04X}", True,
            lambda row, char=char: row["start"].update(ids=f"A123{char}|{char}A124"))
    for length, valid in ((100, True), (101, False)):
        add(f"Emoji name length {length}", valid, lambda row, length=length: row.update(name="🐈" * length))
    for length, valid in ((1000, True), (1001, False)):
        add(f"Emoji speech length {length}", valid,
            lambda row, length=length: row["steps"][1].update(text="🐈" * length))
        add(f"Emoji display length {length}", valid,
            lambda row, length=length: row.update(display_text="🐈" * length))
    for label, display, valid in (("Known display tokens", "{start.target}, watch {source}", True),
                                  ("Empty display", "", True),
                                  ("Unknown display token", "Dodge {boss}", False),
                                  ("Unclosed display token", "Dodge {target", False),
                                  ("Null display", None, False),
                                  ("Nontext display", 123, False)):
        add(label, valid, lambda row, display=display: row.update(display_text=display))
    for value in (None, {}, [], 123, "x" * 513):
        add(f"Unused IDs {type(value).__name__}", False,
            lambda row, value=value: row["steps"][1].update(condition="always", ids=value))
    for timeout, valid in ((4.2, False), (4.3, True)):
        add(f"Delay total with timeout {timeout}", valid,
            lambda row, timeout=timeout: row.update(timeout_s=timeout, steps=[
                {"kind": "delay", "seconds": 0.1}, {"kind": "delay", "seconds": 4.1}, row["steps"][1],
            ]))
    return cases


class Host(CustomTriggeventMixin, SimpleNamespace):
    pass


class CustomTriggerTests(unittest.TestCase):

    def test_validation_boundaries_shared_with_the_engine(self):
        for case in validation_cases():
            with self.subTest(case=case["label"]):
                if case["valid"]:
                    custom.validate_trigger(case["definition"])
                    if "display_text" not in case["definition"]:
                        dialog = TriggeventDialog(trigger=case["definition"])
                        self.addCleanup(dialog.deleteLater)
                        self.assertEqual(dialog.get_trigger(), case["definition"])
                else:
                    with self.assertRaises(ValueError):
                        custom.validate_trigger(case["definition"])

    def test_saved_sequence_roundtrip_and_corrupt_file_protection(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "custom.json"
            row = example()
            custom.save_triggers([row], path)
            self.assertEqual(custom.load_triggers(path), [row])
            path.write_text('{"version":2,"triggers":[]}')
            with self.assertRaises(ValueError):
                custom.save_triggers([row], path)
            self.assertEqual(json.loads(path.read_text())["version"], 2)

    def test_reject_unusable_conditions_ids_timeouts_and_steps(self):
        changes = [
            lambda row: row["start"].update(ids="A1|"),
            lambda row: row["start"].update(target="start_target"),
            lambda row: row.update(timeout_s=float("nan")),
            lambda row: row.update(timeout_s=10 ** 400),
            lambda row: row.update(zone_id=-1),
            lambda row: row["steps"][1].update(condition="script"),
            lambda row: row["steps"][1].update(text="{bad}"),
            lambda row: row["steps"][1].update(text="{target"),
            lambda row: row.update(steps=row["steps"][:1]),
            lambda row: row["steps"].insert(0, {"kind": "delay", "seconds": 120}),
        ]
        for change in changes:
            row = example()
            change(row)
            with self.subTest(row=row), self.assertRaises(ValueError):
                custom.validate_trigger(row)

    def test_equal_delay_total_is_rejected_before_saving(self):
        row = example()
        row["timeout_s"] = 4.2
        row["steps"] = [{"kind": "delay", "seconds": value} for value in (0.1, 4.1)] + [row["steps"][1]]
        saved = Mock()
        dialog = TriggeventDialog(trigger=row, save=saved)
        self.addCleanup(dialog.deleteLater)
        with patch("nyaatriggers.triggevent_dialog.QMessageBox.warning") as warning:
            dialog.accept()
        warning.assert_called_once()
        saved.assert_not_called()
        self.assertNotEqual(dialog.result(), QDialog.DialogCode.Accepted)
        dialog.timeout.setValue(4.3)
        dialog.accept()
        saved.assert_called_once()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)

    def test_unconditional_callout_omits_disabled_values_when_saved(self):
        dialog = TriggeventDialog(trigger=example())
        self.addCleanup(dialog.deleteLater)
        step = dialog.steps[1]
        step.otherwise.setText("{invalid}")
        step.condition.setCurrentIndex(step.condition.findData("always"))
        dialog.accept()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.get_trigger()["steps"][1],
                         {"kind": "callout", "condition": "always", "ids": "",
                          "text": "{start.target}, go left", "otherwise": ""})

    def test_saving_preserves_other_definitions_and_detects_external_edit(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(custom, "CUSTOM_FILE", Path(temp) / "custom.json"):
            original, other = example(), example()
            custom.save_triggers([original, other])
            host = Host(_custom_triggevent=[], _src_collapsed={}, _sync_custom_triggevent=Mock(),
                        _refresh_table=Mock(), _show_custom_triggevent_status=Mock())
            edited = deepcopy(original)
            edited["name"] = "Edited"
            host._save_custom_triggevent(edited, original)
            self.assertEqual(custom.load_triggers(), [edited, other])
            with self.assertRaises(ValueError):
                host._save_custom_triggevent(original, original)
            self.assertEqual(custom.load_triggers(), [edited, other])

    def test_inventory_merges_once_and_deleted_rows_do_not_return_from_cache(self):
        row = example()
        host = Host(_custom_triggevent=[row], _engine_inventory=[
            {"source": "triggevent", "id": "built-in"},
            {"source": "triggernometry", "id": "pack"},
            {"source": "triggevent", "id": "nyaa:deleted"}])
        host._merge_custom_triggevent_inventory()
        host._merge_custom_triggevent_inventory()
        self.assertEqual([r["id"] for r in host._engine_inventory], ["built-in", "pack", row["id"]])

    def test_disabled_definitions_and_cactbot_mode_are_not_sent(self):
        enabled, disabled = example(), example()
        bridge = Mock()
        bridge.supports_custom_triggers.return_value = True
        host = Host(_custom_triggevent=[enabled, disabled], _triggevent=bridge,
                    _triggevent_mode=True, _cactbot_mode=False,
                    _engine_disabled={"triggevent": {disabled["id"]}})
        host._sync_custom_triggevent()
        bridge.set_custom_triggers.assert_called_with([enabled])
        host._cactbot_mode = True
        host._sync_custom_triggevent()
        bridge.set_custom_triggers.assert_called_with([])

    def test_bridge_capability_and_stale_acknowledgements(self):
        bridge = TriggeventBridge()
        bridge._gen = 4
        bridge._active = True
        bridge._custom_gen = 3
        self.assertFalse(bridge.supports_custom_triggers())
        bridge._custom_gen = 4
        bridge.set_custom_triggers([example()])
        self.assertEqual(json.loads(bridge._wq.get_nowait())["nyaa_cmd"], "custom_triggers")
        seen = []
        bridge.custom_status.connect(lambda *args: seen.append(args))
        bridge._dispatch({"t": "custom_triggers", "ok": False, "message": "bad"}, gen=3)
        bridge._dispatch({"t": "custom_triggers", "ok": True}, gen=4)
        self.assertEqual(seen, [(True, "", 4)])


if __name__ == "__main__":
    unittest.main()
