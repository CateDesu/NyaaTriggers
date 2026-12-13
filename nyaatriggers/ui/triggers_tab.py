from pathlib import Path
from copy import deepcopy
import json
import os
import shutil
import threading
import time
import urllib.request
import uuid

from PyQt6.QtCore import Qt, QSize, QTimer
from PyQt6.QtGui import QBrush, QColor
from PyQt6.QtWidgets import (
    QDialog, QInputDialog, QMenu, QTableWidgetItem, QTreeWidgetItem, QTreeWidgetItemIterator,
)

from nyaatriggers.trigger_engine import Trigger, _as_bool
from nyaatriggers.trigger_profiles import merge_local_choices
from nyaatriggers.trigger_dialog import TriggerDialog
from nyaatriggers.tts import set_readings, interrupt as tts_interrupt
from nyaatriggers.locale_util import _, active_locale
from nyaatriggers.game_locale import fight_label
from nyaatriggers.triggevent_bridge import TriggeventBridge
try:
    from nyaatriggers.triggernometry_bridge import TriggernometryBridge
except Exception:  # noqa: BLE001
    TriggernometryBridge = None  # type: ignore
from nyaatriggers import fight_catalog
from nyaatriggers import updater
from nyaatriggers import triggevent_custom

from nyaatriggers import app_common as ac
from nyaatriggers.app_common import (
    _CALLOUTS_JA_MAX_BYTES, _CALLOUT_CLAIM_S, _C_EN, _C_NAME, _C_TTS, _C_TEXT, _FIGHT_ROLE, _FIGHT_TREE, _GENERAL_TAB, _GUEST_CALLOUT_DEFER_MS, _GUEST_SEVERITY_RANK, _ITEM_ID_ROLE, _ITEM_TYPE_ROLE, _SEARCH_ROLE, _SECTION_ROLE, _TREE_FIGHTS, _VERSION, _as_strset, _atomic_write_bytes, _atomic_write_json, _compile_phrase_patterns, _next_bad_name, _repo_download_version, _watched_trigger_files,
)


def _read_local_triggers():
    data = json.loads(ac.TRIGGERS_LOCAL_FILE.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or not isinstance(data.get("triggers", []), list)
            or not all(isinstance(row, dict) for row in data.get("triggers", []))):
        raise ValueError("Invalid local trigger file")
    return data


def _read_official_triggers(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise ValueError("not a trigger list")
    return data


class TriggersTabMixin:
    def _load_retired_ids(self, *, use_download: bool | None = None) -> set[str]:
        replacements = {}
        if use_download is None:
            use_download = _repo_download_version() == _VERSION
        try:
            if use_download and ac._REPO_RETIRED_FILE != ac.RETIRED_FILE:
                try:
                    text = ac._REPO_RETIRED_FILE.read_text(encoding="utf-8")
                except FileNotFoundError:
                    text = ac.RETIRED_FILE.read_text(encoding="utf-8")
            else:
                text = ac.RETIRED_FILE.read_text(encoding="utf-8")
            raw = json.loads(text)
        except (FileNotFoundError, ValueError, RecursionError):
            raw = []
        rows = raw.get("retired", []) if isinstance(raw, dict) else raw
        if not isinstance(rows, list):
            rows = []
        out: set[str] = set()
        for row in rows:
            if isinstance(row, str):
                out.add(row)
            elif isinstance(row, dict) and isinstance(row.get("id"), str):
                out.add(row["id"])
                targets = row.get("replaced_by")
                if isinstance(targets, list) and all(isinstance(t, str) for t in targets):
                    replacements[row["id"]] = targets
        self._trigger_replacements = {
            ident: [t for t in targets if t not in out]
            for ident, targets in replacements.items()
        }
        return out

    def _load_triggers(self, *, read_snapshot=None) -> None:
        if getattr(self, "_local_conflict_dialog", False):
            return
        if getattr(self, "_trig_dl_in_flight", {}):
            self._triggers_mtime = ()
            return
        cached = read_snapshot[1] if read_snapshot is not None else {}
        official: list[Trigger] = []
        retry_read = False
        _override = ac._REPO_TRIGGERS_FILE
        try:
            version = _repo_download_version()
        except OSError as exc:
            self._triggers_mtime = ()
            if hasattr(self, "_local_trigger_baseline"):
                return
            ac.log_drop("triggers", f"Download version unreadable: {exc!r}")
            version = None
            retry_read = True
        if not retry_read and version != _VERSION:
            for _p in (ac._REPO_TRIGGERS_FILE, ac._REPO_RETIRED_FILE, ac._REPO_TRIGGERS_VERSION):
                try:
                    _p.unlink(missing_ok=True)
                except OSError:
                    pass
        _trig_src = (_override if (_override != ac.TRIGGERS_FILE
                                   and version == _VERSION)
                     else ac.TRIGGERS_FILE)
        stamp = self._trigger_files_stamp()
        if read_snapshot is not None:
            stamp = tuple(read_snapshot[0][index] if path in cached else stamp[index]
                          for index, path in enumerate(_watched_trigger_files()))
        for _src in dict.fromkeys((_trig_src, ac.TRIGGERS_FILE)):
            try:
                if _src in cached:
                    data = cached[_src]
                    if data is None:
                        continue
                else:
                    data = _read_official_triggers(_src)
                official = [Trigger.from_dict(d) for d in data]
            except FileNotFoundError:
                continue
            except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
                if (isinstance(exc, OSError) and _src == ac.TRIGGERS_FILE
                        and hasattr(self, "_local_trigger_baseline")):
                    self._triggers_mtime = ()
                    return
                retry_read = True
                ac.log_drop("triggers", f"{_src.name} unreadable: {exc!r}")
                continue
            break
        # Read once so external writes cannot mix versions.
        raw = cached.get(ac.TRIGGERS_LOCAL_FILE)
        local_error = False
        if ac.TRIGGERS_LOCAL_FILE not in cached:
            try:
                raw = _read_local_triggers()
            except FileNotFoundError:
                pass
            except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
                if isinstance(exc, OSError) and hasattr(self, "_local_trigger_baseline"):
                    self._triggers_mtime = ()
                    return
                local_error = True
        try:
            retired = self._load_retired_ids(use_download=version == _VERSION)
        except OSError as exc:
            self._triggers_mtime = ()
            if hasattr(self, "_local_trigger_baseline"):
                return
            ac.log_drop("triggers", f"Retirements unreadable: {exc!r}")
            retry_read = True
            try:
                retired = self._load_retired_ids(use_download=False)
            except OSError:
                retired = set()
                self._trigger_replacements = {}
        self._local_conflict_warned = False
        self._local_corrupt = False
        if local_error:
            self._handle_local_corrupt()
        self._retired_ids = retired
        # A stale download may still contain retired IDs.
        official = [t for t in official if t.id not in self._retired_ids]
        self._official_ids      = {t.id for t in official}
        # Local edits must not mutate the save baseline.
        self._official_triggers = {t.id: Trigger.from_dict(t.to_dict()) for t in official}
        local_triggers: list[Trigger] = []
        enabled_overrides: dict[str, bool] = {}
        self._deleted_ids = set()
        self._local_trigger_baseline = deepcopy(raw)
        if isinstance(raw, dict):
            trigs = raw.get("triggers")
            if not isinstance(trigs, list):
                trigs = []
            for d in trigs:
                if not isinstance(d, dict):
                    continue
                # from_dict would invent missing content in slim enabled overrides.
                if d.get("id") and set(d.keys()) <= {"id", "enabled"}:
                    enabled_overrides[str(d["id"])] = _as_bool(d.get("enabled"), True)
                else:
                    local_triggers.append(Trigger.from_dict(d))
            self._deleted_ids = {x for x in _as_strset(raw.get("deleted"))
                                 if isinstance(x, str)}
        choices = {ident: {"enabled": enabled} for ident, enabled in enabled_overrides.items()}
        for trigger in local_triggers:
            choice = {"enabled": trigger.enabled, "text": trigger.tts_text}
            off = self._official_triggers.get(trigger.id)
            if off is not None:
                td, od = trigger.to_dict(), off.to_dict()
                td.pop("enabled", None)
                od.pop("enabled", None)
                # Treat unchanged full copies as toggle records.
                if td == od:
                    choice.pop("text")
            choices[trigger.id] = choice
        choices = merge_local_choices(choices, self._trigger_replacements)
        enabled_overrides = {ident: choice["enabled"] for ident, choice in choices.items()}
        for trigger in local_triggers:
            if trigger.id in choices:
                trigger.enabled = choices[trigger.id]["enabled"]
                if "text" in choices[trigger.id]:
                    trigger.tts_text = choices[trigger.id]["text"]
        local_triggers = [t for t in local_triggers if t.id not in self._retired_ids]
        self._deleted_ids -= self._retired_ids
        self._local_ids = {t.id for t in local_triggers} | (
            set(enabled_overrides) & {t.id for t in official})

        local_by_id = {t.id: t for t in local_triggers}
        merged: list[Trigger] = []
        for t in official:
            if t.id in self._deleted_ids:
                continue
            loc = local_by_id.get(t.id)
            if loc is not None:
                # Collapse unchanged legacy copies into toggles, preserving user edits.
                ld, od = loc.to_dict(), t.to_dict()
                ld.pop("enabled", None)
                od.pop("enabled", None)
                if ld == od:
                    t.enabled = loc.enabled
                    merged.append(t)
                else:
                    merged.append(loc)
                continue
            if t.id in enabled_overrides:
                t.enabled = enabled_overrides[t.id]
                if "text" in choices[t.id]:
                    t.tts_text = choices[t.id]["text"]
            merged.append(t)
        for t in local_triggers:
            if t.id not in self._official_ids:
                merged.append(t)
        # Reuse unchanged triggers for timers and cooldowns. Replace edited ones to invalidate old work.
        prev = {t.id: t for t in getattr(self, "_triggers", [])}
        for i, t in enumerate(merged):
            old = prev.get(t.id)
            if old is not None and old.to_dict() == t.to_dict():
                merged[i] = old
        new_by_id = {t.id: t for t in merged}
        self._cancel_local_speech(
            ident for ident in list(getattr(self, "_local_speech_tokens", ()))
            if new_by_id.get(ident) is not prev.get(ident)
        )
        self._triggers = merged

        self._folders = []
        if isinstance(raw, dict):
            folders = raw.get("folders", [])
            if isinstance(folders, list):
                self._folders = [fo for fo in folders
                                 if isinstance(fo, dict)
                                 and isinstance(fo.get("id"), str)
                                 and isinstance(fo.get("name"), str)]

        # Changes during reads must remain pending for the next poll.
        self._triggers_mtime = () if retry_read else stamp
        self._refresh_table()

    def _handle_local_corrupt(self) -> None:
        """Preserve unreadable local files and block saves until a successful reload."""
        self._local_corrupt = True
        where = ""
        try:
            backup = _next_bad_name(ac.TRIGGERS_LOCAL_FILE)
            shutil.copy2(ac.TRIGGERS_LOCAL_FILE, backup)
            where = "\n\n" + _("A copy was kept at:\n{path}").format(path=backup)
        except OSError:
            pass
        ac.persistence_warning(
            self, _("Triggers Unreadable"),
            _("Your local triggers file could not be read. Edits are paused "
              "until the file is fixed or removed.") + where)

    def _local_trigger_payload(self, triggers=None, local_ids=None, deleted_ids=None) -> dict:
        triggers = self._triggers if triggers is None else triggers
        local_ids = self._local_ids if local_ids is None else local_ids
        deleted_ids = self._deleted_ids if deleted_ids is None else deleted_ids
        records = []
        for trigger in triggers:
            if trigger.id not in local_ids:
                continue
            original = self._official_triggers.get(trigger.id)
            if original is not None:
                current, previous = trigger.to_dict(), original.to_dict()
                current.pop("enabled", None)
                previous.pop("enabled", None)
                if current == previous:
                    if trigger.enabled != original.enabled:
                        records.append({"id": trigger.id, "enabled": trigger.enabled})
                    continue
            records.append(trigger.to_dict())
        return {"triggers": records, "deleted": sorted(deleted_ids), "folders": self._folders}

    def _save_triggers(self) -> bool:
        if getattr(self, "_local_corrupt", False):
            # Only a successful reload clears the save block.
            return False
        # An external editor may have corrupted the file since the last poll.
        try:
            current_local = _read_local_triggers()
        except FileNotFoundError:
            current_local = None
        except (OSError, ValueError, RecursionError):
            self._handle_local_corrupt()
            return False
        if current_local != getattr(self, "_local_trigger_baseline", current_local):
            self._triggers_mtime = ()
            if not getattr(self, "_local_conflict_warned", False):
                self._local_conflict_warned = True
                ac.persistence_warning(self, _("Triggers Changed"), _(
                    "Your local triggers changed outside the program. "
                    "Wait for them to reload, then retry your edit."), conflict=True)
            return False
        try:
            data = self._local_trigger_payload()
            _atomic_write_json(ac.TRIGGERS_LOCAL_FILE, data, indent=2)
            self._local_trigger_baseline = deepcopy(data)
            # Acknowledge only this local write so other changed files still reload.
            previous = getattr(self, "_triggers_mtime", ())
            current = self._trigger_files_stamp()
            if len(previous) == len(current):
                self._triggers_mtime = tuple(
                    current[i] if path == ac.TRIGGERS_LOCAL_FILE else previous[i]
                    for i, path in enumerate(_watched_trigger_files()))
        except (OSError, TypeError, ValueError) as exc:
            self._warn_save_failed(_("triggers"), exc)
            return False
        return True

    @staticmethod
    def _tree_item_path(item) -> tuple:
        """Use arrowless paths to distinguish repeated expansion names."""
        parts = []
        node = item
        while node is not None:
            parts.append(node.text(0).lstrip("▶▼ "))
            node = node.parent()
        return tuple(reversed(parts))

    def _refresh_tree(self) -> None:
        cur = self._tree.currentItem()
        cur_fight     = cur.data(0, Qt.ItemDataRole.UserRole) if cur else ""
        cur_item_type = cur.data(0, _ITEM_TYPE_ROLE) if cur else None

        expanded: set[tuple] = set()
        it = QTreeWidgetItemIterator(self._tree)
        while it.value():
            item = it.value()
            if item.isExpanded():
                expanded.add(self._tree_item_path(item))
            it += 1

        self._tree.setUpdatesEnabled(False)
        self._tree.blockSignals(True)
        self._tree.clear()

        gen = QTreeWidgetItem([_(_GENERAL_TAB)])
        gen.setData(0, Qt.ItemDataRole.UserRole, "")
        bold = gen.font(0); bold.setBold(True); gen.setFont(0, bold)
        self._tree.addTopLevelItem(gen)

        for cat, exps in _FIGHT_TREE:
            ci = QTreeWidgetItem([f"▶ {_(cat)}"])
            ci.setData(0, Qt.ItemDataRole.UserRole, None)
            ci.setFlags(Qt.ItemFlag.ItemIsEnabled)
            f = ci.font(0); f.setBold(True); ci.setFont(0, f)
            ci.setSizeHint(0, QSize(0, 28))
            self._tree.addTopLevelItem(ci)

            for exp, fights in exps:
                ei = QTreeWidgetItem([f"▶ {_(exp)}"])
                ei.setData(0, Qt.ItemDataRole.UserRole, None)
                ei.setFlags(Qt.ItemFlag.ItemIsEnabled)
                f = ei.font(0); f.setItalic(True); ei.setFont(0, f)
                ei.setSizeHint(0, QSize(0, 26))
                ci.addChild(ei)

                for fight in fights:
                    fi = QTreeWidgetItem([fight_label(fight)])
                    fi.setData(0, Qt.ItemDataRole.UserRole, fight)
                    fi.setSizeHint(0, QSize(0, 22))
                    ei.addChild(fi)

        self._build_tbd_tree_section()

        self._build_custom_tree_section()

        self._tree.setAnimated(False)
        it = QTreeWidgetItemIterator(self._tree)
        while it.value():
            item = it.value()
            if self._tree_item_path(item) in expanded:
                item.setExpanded(True)
                txt = item.text(0)
                if txt.startswith("▶ "):
                    item.setText(0, "▼ " + txt[2:])
            it += 1
        self._tree.setAnimated(True)

        self._tree.blockSignals(False)
        if not self._restore_tree_selection(cur_fight, cur_item_type):
            self._tree.setCurrentItem(gen)
        self._tree.setUpdatesEnabled(True)

    def _restore_tree_selection(self, fight: str | None, item_type: str | None = None) -> bool:
        if fight is None:
            return False
        it = QTreeWidgetItemIterator(self._tree)
        while it.value():
            item = it.value()
            if item.data(0, Qt.ItemDataRole.UserRole) == fight:
                if item_type is None or item.data(0, _ITEM_TYPE_ROLE) == item_type:
                    self._tree.setCurrentItem(item)
                    return True
            it += 1
        return False

    def _build_tbd_tree_section(self) -> None:
        tbd: dict[str, int] = {}
        for t in self._triggers:
            f = t.fight or ""
            if not f or f in _TREE_FIGHTS:
                continue
            is_official     = t.id in self._official_ids
            is_zoned_custom = (t.id in self._local_ids
                               and t.id not in self._official_ids
                               and bool(t.zone_regex.strip()))
            if is_official or is_zoned_custom:
                tbd[f] = tbd.get(f, 0) + 1
        for row in getattr(self, "_custom_triggevent", []):
            fight = row["fight"]
            if fight and fight not in _TREE_FIGHTS:
                tbd[fight] = tbd.get(fight, 0) + 1
        for row in self._engine_inventory:
            if row.get("source") == "triggernometry":
                fight = self._engine_fight_tag(row)
                if fight and fight not in _TREE_FIGHTS:
                    tbd[fight] = tbd.get(fight, 0) + 1
        if not tbd:
            return
        th = QTreeWidgetItem([f"▶ {_('TBD')}"])
        th.setData(0, Qt.ItemDataRole.UserRole, None)
        th.setFlags(Qt.ItemFlag.ItemIsEnabled)
        f0 = th.font(0); f0.setBold(True); th.setFont(0, f0)
        th.setSizeHint(0, QSize(0, 28))
        self._tree.addTopLevelItem(th)
        for fight in sorted(tbd):
            fi = QTreeWidgetItem([f"{fight_label(fight)}  ({tbd[fight]})"])
            fi.setData(0, Qt.ItemDataRole.UserRole, fight)
            fi.setSizeHint(0, QSize(0, 22))
            th.addChild(fi)

    def _build_custom_tree_section(self) -> None:
        custom = [t for t in self._triggers
                  if t.id in self._local_ids and t.id not in self._official_ids
                  and (not t.zone_regex.strip() or not t.fight)
                  and (t.zone_regex.strip() or t.fight not in _TREE_FIGHTS)]

        sep = QTreeWidgetItem([""])
        sep.setFlags(Qt.ItemFlag.NoItemFlags)
        sep.setSizeHint(0, QSize(0, 14))
        sep.setData(0, _ITEM_TYPE_ROLE, "sep")
        self._tree.addTopLevelItem(sep)

        ci = QTreeWidgetItem([f"▶ {_('Unsorted')}"])
        ci.setData(0, Qt.ItemDataRole.UserRole, None)
        ci.setData(0, _ITEM_TYPE_ROLE, "custom_hdr")
        ci.setFlags(Qt.ItemFlag.ItemIsEnabled)
        f = ci.font(0); f.setBold(True); ci.setFont(0, f)
        ci.setSizeHint(0, QSize(0, 28))
        self._tree.addTopLevelItem(ci)

        folder_names = {fo["name"] for fo in self._folders}
        grouped: dict[str, list] = {}
        for t in custom:
            key = t.fight
            if not key or key not in folder_names:
                grouped.setdefault(key, [])
        if any(not row["fight"] for row in getattr(self, "_custom_triggevent", [])):
            grouped.setdefault("", [])
        if any(row.get("source") == "triggernometry" and not self._engine_fight_tag(row)
               for row in self._engine_inventory):
            grouped.setdefault("", [])

        for fight_key in sorted(grouped):
            fi = QTreeWidgetItem([fight_key or _(_GENERAL_TAB)])
            fi.setData(0, Qt.ItemDataRole.UserRole, fight_key)
            fi.setData(0, _ITEM_TYPE_ROLE, "custom_group")
            # Inline name edits would be lost on refresh.
            fi.setFlags(fi.flags() & ~Qt.ItemFlag.ItemIsEditable)
            fi.setSizeHint(0, QSize(0, 22))
            ci.addChild(fi)

        for fo in self._folders:
            if fo.get("parent_id") is None:
                self._add_folder_node(fo, ci)

    def _add_folder_node(self, folder: dict, parent: QTreeWidgetItem,
                         visited: "set[str] | None" = None) -> None:
        if visited is None:
            visited = set()
        children = {}
        for child in self._folders:
            if isinstance(child.get("parent_id"), str):
                children.setdefault(child["parent_id"], []).append(child)
        pending = [(folder, parent)]
        while pending:
            folder, parent = pending.pop()
            if folder["id"] in visited:
                continue
            visited.add(folder["id"])
            fi = QTreeWidgetItem([f"▶ {folder['name']}"])
            fi.setData(0, Qt.ItemDataRole.UserRole, folder["name"])
            fi.setData(0, _ITEM_TYPE_ROLE, "folder")
            fi.setData(0, _ITEM_ID_ROLE, folder["id"])
            fi.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            fi.setSizeHint(0, QSize(0, 22))
            parent.addChild(fi)
            pending.extend((child, fi) for child in reversed(children.get(folder["id"], [])))

    def _on_tree_context_menu(self, pos) -> None:
        item = self._tree.itemAt(pos)
        item_type = item.data(0, _ITEM_TYPE_ROLE) if item else None

        menu = QMenu(self._tree)

        if item_type == "custom_hdr":
            new_folder = menu.addAction(_("New Folder"))
            new_fight  = menu.addAction(_("New folder for a fight..."))
            chosen = menu.exec(self._tree.viewport().mapToGlobal(pos))
            if chosen is new_folder:
                self._create_folder(parent_id=None)
            elif chosen is new_fight:
                self._create_fight_folder()

        elif item_type == "folder":
            folder_id = item.data(0, _ITEM_ID_ROLE)
            new_sub   = menu.addAction(_("New Subfolder"))
            menu.addSeparator()
            rename    = menu.addAction(_("Rename"))
            delete    = menu.addAction(_("Delete Folder"))
            chosen = menu.exec(self._tree.viewport().mapToGlobal(pos))
            if chosen is new_sub:
                self._create_folder(parent_id=folder_id)
            elif chosen is rename:
                self._rename_folder(folder_id)
            elif chosen is delete:
                self._delete_folder(folder_id)

        elif item_type == "custom_group":
            new_sub   = menu.addAction(_("New Subfolder in Unsorted"))
            new_fight = menu.addAction(_("New folder for a fight..."))
            chosen = menu.exec(self._tree.viewport().mapToGlobal(pos))
            if chosen is new_sub:
                self._create_folder(parent_id=None)
            elif chosen is new_fight:
                self._create_fight_folder()

        else:
            new_folder = menu.addAction(_("New Unsorted Folder"))
            new_fight  = menu.addAction(_("New folder for a fight..."))
            chosen = menu.exec(self._tree.viewport().mapToGlobal(pos))
            if chosen is new_folder:
                self._create_folder(parent_id=None)
            elif chosen is new_fight:
                self._create_fight_folder()

    def _create_folder(self, parent_id: str | None) -> None:
        name, ok = QInputDialog.getText(self, _("New Folder"), _("Folder name:"))
        if not ok or not name.strip():
            return
        name = name.strip()
        # Folder membership uses names, so duplicate names would share members.
        if any(f["name"] == name for f in self._folders):
            ac.QMessageBox.information(
                self, _("New Folder"),
                _("A folder named '{name}' already exists.").format(name=name))
            return
        if parent_id is not None and not any(f["id"] == parent_id for f in self._folders):
            parent_id = None
        self._folders.append({"id": str(uuid.uuid4()), "name": name, "parent_id": parent_id})
        self._save_triggers()
        self._refresh_tree()

    def _create_fight_folder(self) -> None:
        folder = self._pick_fight_folder()
        if not folder:
            return
        if any(f["name"] == folder for f in self._folders):
            ac.QMessageBox.information(
                self, _("New Folder"),
                _("A folder named '{name}' already exists.").format(name=folder))
            return
        self._folders.append({"id": str(uuid.uuid4()), "name": folder, "parent_id": None})
        self._save_triggers()
        self._refresh_tree()

    def _rename_folder(self, folder_id: str) -> None:
        folder = next((f for f in self._folders if f["id"] == folder_id), None)
        if folder is None:
            return
        name, ok = QInputDialog.getText(self, _("Rename Folder"), _("New name:"), text=folder["name"])
        if not ok or not name.strip():
            return
        name = name.strip()
        # A file reload can replace folders while the dialog is open.
        folder = next((f for f in self._folders if f["id"] == folder_id), None)
        if folder is None:
            return
        # Renaming to an existing folder would merge membership.
        if name != folder["name"] and any(f["name"] == name for f in self._folders):
            ac.QMessageBox.information(
                self, _("Rename Folder"),
                _("A folder named '{name}' already exists.").format(name=name))
            return
        old_name = folder["name"]
        folder["name"] = name
        for t in self._triggers:
            if t.fight == old_name and t.id in self._local_ids \
                    and t.id not in self._official_ids:
                t.fight = folder["name"]
        self._save_triggers()
        self._refresh_tree()
        self._refresh_table()

    def _delete_folder(self, folder_id: str) -> None:
        folder = next((f for f in self._folders if f["id"] == folder_id), None)
        if folder is None:
            return
        def _members():
            children = {}
            for child in self._folders:
                if isinstance(child.get("parent_id"), str):
                    children.setdefault(child["parent_id"], []).append(child["id"])
            to_remove = set()
            pending = [folder_id]
            while pending:
                fid = pending.pop()
                if fid in to_remove:
                    continue
                to_remove.add(fid)
                pending.extend(children.get(fid, []))
            names = {f["name"] for f in self._folders if f["id"] in to_remove}
            victims = [t for t in self._triggers if t.fight in names
                       and t.id in self._local_ids and t.id not in self._official_ids]
            return to_remove, victims
        to_remove, victims = _members()
        n = len(victims)
        answer = ac.QMessageBox.question(
            self, _("Delete Folder"),
            (_('Delete "{name}" and all its subfolders?\nThis will also delete {count} trigger(s) inside.')
             .format(name=folder["name"], count=n))
            if n else
            (_('Delete "{name}" and all its subfolders?\nThere are no triggers inside.')
             .format(name=folder["name"])),
        )
        if answer != ac.QMessageBox.StandardButton.Yes:
            return
        if not any(f["id"] == folder_id for f in self._folders):
            return
        # Respect moves and reloads made while confirmation was open.
        to_remove, victims = _members()
        victim_ids = {t.id for t in victims}
        self._cancel_local_speech(victim_ids)
        self._folders = [f for f in self._folders if f["id"] not in to_remove]
        self._triggers = [t for t in self._triggers if t.id not in victim_ids]
        self._local_ids -= victim_ids
        self._save_triggers()
        self._refresh_tree()
        self._refresh_table()

    def _on_tree_item_clicked(self, item: QTreeWidgetItem, _col: int) -> None:
        if not (item.flags() & Qt.ItemFlag.ItemIsSelectable):
            expanding = not item.isExpanded()
            item.setExpanded(expanding)
            self._set_tree_arrow(item, expanding)
            if not expanding:
                self._collapse_tree_descendants(item)

    @staticmethod
    def _set_tree_arrow(item: QTreeWidgetItem, expanded: bool) -> None:
        text = item.text(0)
        if expanded and text.startswith("▶ "):
            item.setText(0, "▼ " + text[2:])
        elif not expanded and text.startswith("▼ "):
            item.setText(0, "▶ " + text[2:])

    def _collapse_tree_descendants(self, item: QTreeWidgetItem) -> None:
        pending = [item.child(i) for i in range(item.childCount())]
        while pending:
            child = pending.pop()
            child.setExpanded(False)
            self._set_tree_arrow(child, False)
            pending.extend(child.child(i) for i in range(child.childCount()))

    def _apply_tab_filter(self, item: QTreeWidgetItem | None = None) -> None:
        if item is None:
            item = self._tree.currentItem()
        fight      = item.data(0, Qt.ItemDataRole.UserRole) if item else ""
        item_type  = item.data(0, _ITEM_TYPE_ROLE) if item else None
        local_only = item_type in ("folder", "custom_group")
        query = self._search_edit.text().strip().lower()
        trigger_map = {t.id: t for t in self._triggers} if query else {}
        unsorted_engine_ids = {"triggevent:" + row["id"] for row in getattr(self, "_custom_triggevent", [])
                               if not row["fight"]}
        unsorted_engine_ids.update("triggernometry:" + row["id"] for row in self._engine_inventory
                                   if row.get("source") == "triggernometry" and not self._engine_fight_tag(row))
        matches = 0
        header_rows: list[tuple[int, str]] = []
        fight_sections = fight is not None and not local_only
        section_has = {"general": False, "dot": False, "local": False,
                       "engine": fight_sections, "triggernometry": fight_sections}
        self._table.setUpdatesEnabled(False)
        for row in range(self._table.rowCount()):
            en  = self._table.item(row, _C_EN)
            tid = en.data(Qt.ItemDataRole.UserRole) if en else None
            if isinstance(tid, str) and tid.startswith("__hdr__:"):
                header_rows.append((row, tid.split(":", 1)[1]))
                continue
            fv = (en.data(_FIGHT_ROLE) or "") if en else ""
            section = en.data(_SECTION_ROLE) if en else None
            if section not in section_has:
                section = "engine" if self._is_engine_key(tid) else "local"
            if query:
                name    = self._table.item(row, _C_NAME).text() if self._table.item(row, _C_NAME) else ""
                metadata = (en.data(_SEARCH_ROLE) or "") if en else ""
                tts     = self._table.item(row, _C_TTS).text()  if self._table.item(row, _C_TTS)  else ""
                display = self._table.item(row, _C_TEXT).text() if self._table.item(row, _C_TEXT) else ""
                hidden = not any(query in c.lower() for c in (name, fight_label(fv), metadata, tts, display))
                if hidden:
                    t = trigger_map.get(tid)
                    if t is not None:
                        hidden = not any(query in c.lower() for c in (t.name, t.tts_text))
                if not hidden:
                    matches += 1
            else:
                hidden = fv != (fight or "")
                if not hidden and local_only:
                    hidden = (tid not in self._local_ids or tid in self._official_ids) and tid not in unsorted_engine_ids
                elif not hidden and not local_only and fight == "":
                    hidden = (tid in self._local_ids and tid not in self._official_ids) or tid in unsorted_engine_ids
            if not hidden:
                section_has[section] = True
                if not query and self._src_collapsed.get(section):
                    hidden = True
            self._table.setRowHidden(row, hidden)
        for row, key in header_rows:
            show = (not query) and section_has.get(key, False)
            self._table.setRowHidden(row, not show)
            if show:
                self._set_group_header_arrow(row, key)
        self._table.setUpdatesEnabled(True)
        if query:
            self._search_count_lbl.setText(_("{matches} of {total}").format(
                matches=matches, total=self._table.rowCount() - len(header_rows)))
        else:
            self._search_count_lbl.setText("")

    def _refresh_table(self) -> None:
        if hasattr(self, "_custom_triggevent"):
            self._merge_custom_triggevent_inventory()
        prev = self._table.blockSignals(True)
        self._table.setUpdatesEnabled(False)
        try:
            self._table.setRowCount(0)
            generals = [t for t in self._triggers if not (t.fight or "") and not self._is_dot(t)]
            dots     = [t for t in self._triggers if not (t.fight or "") and self._is_dot(t)]
            others   = [t for t in self._triggers if (t.fight or "")]
            self._append_group_header("general", _("General"))
            for t in generals:
                self._append_row(t)
            self._append_group_header("dot", _("DoT"))
            for t in dots:
                self._append_row(t)
            self._append_group_header("local", _("Local"))
            for t in others:
                self._append_row(t)
            eng = sorted(self._engine_inventory,
                         key=lambda e: (self._engine_fight_tag(e) or "~",
                                        e.get("source") or "", (e.get("name") or "").lower()))
            self._append_group_header("engine", _("Triggevent"))
            for e in eng:
                if e.get("source") != "triggernometry":
                    self._append_engine_row(e)
            self._append_group_header("triggernometry", _("Triggernometry"))
            for e in eng:
                if e.get("source") == "triggernometry":
                    self._append_engine_row(e)
        finally:
            self._table.setUpdatesEnabled(True)
            self._table.blockSignals(prev)
        self._refresh_tree()

    def _append_row(self, t: Trigger) -> None:
        prev = self._table.blockSignals(True)
        row = self._table.rowCount()
        self._table.insertRow(row)

        cb = QTableWidgetItem()
        cb.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsSelectable)
        cb.setCheckState(Qt.CheckState.Checked if t.enabled else Qt.CheckState.Unchecked)
        cb.setData(Qt.ItemDataRole.UserRole, t.id)
        cb.setData(_FIGHT_ROLE, t.fight)
        cb.setData(_SEARCH_ROLE, f"{t.log_type} {t.ability_id or t.ability_regex}")
        if not (t.fight or ""):
            cb.setData(_SECTION_ROLE, "dot" if self._is_dot(t) else "general")
        else:
            cb.setData(_SECTION_ROLE, "local")
        self._table.setItem(row, _C_EN, cb)

        def _ro(text: str) -> QTableWidgetItem:
            item = QTableWidgetItem(text)
            item.setToolTip(text)
            item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            return item

        self._table.setItem(row, _C_NAME,  _ro(self._localized_name(t)))
        self._table.setItem(row, _C_TTS,   _ro(self._localized_callout(t)))
        display = _ro(self._trigger_display_text(t.id, trigger=t))
        self._table.setItem(row, _C_TEXT, display)

        self._table.blockSignals(prev)

    def _save_trigger_column_widths(self, column, _old, _new) -> None:
        if column in (_C_NAME, _C_TTS):
            self._settings["trigger_column_widths"] = [
                self._table.columnWidth(col) for col in (_C_NAME, _C_TTS)]
            self._save_settings_debounced()

    def _on_trigger_double_clicked(self, index) -> None:
        key = self._table.item(index.row(), _C_EN).data(Qt.ItemDataRole.UserRole)
        if not key or key.startswith("__hdr__:"):
            return
        if index.column() == _C_TEXT:
            self._edit_display_text(key)
        else:
            self._edit_trigger()

    def _trigger_display_text(self, key: str, trigger: Trigger | None = None,
                              inventory: dict | None = None) -> str:
        edits = getattr(self, "_trigger_display_edits", {})
        if key in edits:
            return self._localize_text(edits[key])
        if self._is_engine_key(key):
            return self._localize_text(self._engine_default_display_text(key, inventory))
        if trigger is None:
            trigger = next((t for t in self._triggers if t.id == key), None)
        return self._localized_callout(trigger) if trigger is not None else ""

    def _callout_edit_state(self, key: str):
        definition = self._custom_triggevent_for_key(key)
        if definition is None:
            if self._is_engine_key(key):
                definition = self._engine_entry_for_key(key)
            else:
                definition = next((trigger.to_dict() for trigger in self._triggers
                                   if trigger.id == key), None)
        return deepcopy(definition)

    def _edit_display_text(self, key: str) -> None:
        if key.startswith("cactbot:"):
            return
        original = self._callout_edit_state(key)
        initial = self._trigger_display_edits.get(key, self._trigger_display_text(key))
        text, accepted = QInputDialog.getMultiLineText(
            self, _("Edit overlay text"),
            _("Text shown by the overlay plugin. Existing tokens still work. Leave blank to restore the default."),
            initial)
        if accepted:
            if (original != self._callout_edit_state(key)
                    or initial != self._trigger_display_edits.get(key, self._trigger_display_text(key))):
                ac.QMessageBox.warning(self, _("Edit overlay text"), _(
                    "This callout changed outside the editor. Reopen it before saving."))
                return
            self._set_display_text(key, text)

    def _set_display_text(self, key: str, text: str) -> None:
        custom = self._custom_triggevent_for_key(key)
        if text.strip() and custom is not None:
            try:
                triggevent_custom.validate_trigger({**custom, "display_text": text})
            except ValueError as exc:
                ac.QMessageBox.warning(self, _("Edit overlay text"), str(exc))
                return
        if text.strip():
            self._trigger_display_edits[key] = text
        else:
            self._trigger_display_edits.pop(key, None)
        self._settings["trigger_display_edits"] = self._trigger_display_edits
        self._save_settings()
        if self._is_engine_key(key):
            src, tid = key.split(":", 1)
            if self._custom_triggevent_for_key(key) is not None:
                self._sync_custom_triggevent()
            else:
                self._apply_engine_display_text(src, tid)
        self._refresh_table()

    def _selected_trigger(self) -> tuple[Trigger | None, int]:
        items = self._table.selectedItems()
        if not items:
            return None, -1
        row = items[0].row()
        trigger_id = self._table.item(row, _C_EN).data(Qt.ItemDataRole.UserRole)
        for i, t in enumerate(self._triggers):
            if t.id == trigger_id:
                return t, i
        return None, -1

    def _add_trigger(self) -> None:
        dlg = TriggerDialog(parent=self, current_zone=self._match_zone,
                            fight_picker=self._pick_fight_folder,
                            current_fight=self._current_fight_tag)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._commit_new_trigger(dlg.get_trigger())
        # Delete the dialog after use because its window parent remains alive.
        dlg.deleteLater()

    @staticmethod
    def _matcher_key(t: Trigger) -> tuple[str, str]:
        """Return the normalized matcher, preferring an ID filter over regex."""
        if t.ability_id:
            return ("id", t.ability_id.casefold())
        return ("regex", t.ability_regex.casefold())

    @staticmethod
    def _pipe_parts(value: str) -> set[str]:
        return {p.strip().upper() for p in str(value).split("|") if p.strip()}

    def _is_duplicate(self, t: Trigger) -> Trigger | None:
        """Compare fight and matcher case-insensitively, including alternatives."""
        key = self._matcher_key(t)
        if not key[1]:
            return None
        fight = t.fight.casefold()
        t_types = self._pipe_parts(t.log_type)
        t_ids = self._pipe_parts(t.ability_id)
        for other in self._triggers:
            if not (self._pipe_parts(other.log_type) & t_types):
                continue
            if other.fight.casefold() != fight:
                continue
            other_key = self._matcher_key(other)
            if other_key[0] != key[0]:
                continue
            if key[0] == "id":
                if self._pipe_parts(other.ability_id) & t_ids:
                    return other
            elif other_key[1] == key[1]:
                return other
        return None

    def _commit_new_trigger(self, t: Trigger) -> bool:
        """Return False if cancelled or redirected to an existing trigger."""
        existing = self._is_duplicate(t)
        if existing is not None:
            box = ac.QMessageBox(self)
            box.setIcon(ac.QMessageBox.Icon.Question)
            box.setWindowTitle(_("Duplicate Trigger"))
            box.setText(
                _('A trigger named "{name}" already covers this fight, '
                  'log type, and matcher.').format(name=existing.name))
            box.setInformativeText(_("Edit the existing one, add this anyway, or cancel?"))
            edit_btn = box.addButton(_("Edit existing"), ac.QMessageBox.ButtonRole.AcceptRole)
            add_btn = box.addButton(_("Add anyway"), ac.QMessageBox.ButtonRole.ActionRole)
            box.addButton(ac.QMessageBox.StandardButton.Cancel)
            box.setDefaultButton(edit_btn)
            box.exec()
            clicked = box.clickedButton()
            if clicked is edit_btn:
                self._open_trigger_for_edit(existing)
                return False
            if clicked is not add_btn:
                return False
        self._triggers.append(t)
        self._local_ids.add(t.id)
        self._refresh_table()
        self._save_triggers()
        return True

    def _open_trigger_for_edit(self, existing: Trigger) -> None:
        idx = next((i for i, x in enumerate(self._triggers) if x.id == existing.id), -1)
        if idx < 0:
            return
        original = deepcopy(existing.to_dict())
        dlg = TriggerDialog(trigger=existing, parent=self, current_zone=self._match_zone,
                            fight_picker=self._pick_fight_folder)
        accepted = dlg.exec() == QDialog.DialogCode.Accepted
        dlg.deleteLater()
        if accepted:
            updated = dlg.get_trigger(existing_id=existing.id)
            # Modal dialogs can reload the trigger list. Resolve by ID.
            idx = next((i for i, x in enumerate(self._triggers) if x.id == existing.id), -1)
            if idx < 0:
                return
            if self._triggers[idx].to_dict() != original:
                ac.QMessageBox.warning(self, _("Edit Trigger"), _(
                    "This callout changed outside the editor. Reopen it before saving."))
                return
            if updated.to_dict() != original:
                self._cancel_local_speech((updated.id,))
            self._triggers[idx] = updated
            self._local_ids.add(updated.id)
            self._refresh_table()
            self._save_triggers()

    def _edit_trigger(self) -> None:
        key = self._selected_row_key()
        if self._is_engine_key(key):
            self._edit_engine_row(key)
            return
        t, _idx = self._selected_trigger()
        if t is None:
            return
        original = deepcopy(t.to_dict())
        dlg = TriggerDialog(trigger=t, parent=self, current_zone=self._match_zone,
                            fight_picker=self._pick_fight_folder)
        accepted = dlg.exec() == QDialog.DialogCode.Accepted
        dlg.deleteLater()
        if accepted:
            updated = dlg.get_trigger(existing_id=t.id)
            idx = next((i for i, x in enumerate(self._triggers) if x.id == t.id), -1)
            if idx < 0:
                return
            if self._triggers[idx].to_dict() != original:
                ac.QMessageBox.warning(self, _("Edit Trigger"), _(
                    "This callout changed outside the editor. Reopen it before saving."))
                return
            if updated.to_dict() != original:
                self._cancel_local_speech((updated.id,))
            self._triggers[idx] = updated
            self._local_ids.add(updated.id)
            self._refresh_table()
            self._save_triggers()

    def _duplicate_trigger(self) -> None:
        if hasattr(self, "_custom_triggevent"):
            custom = self._custom_triggevent_for_key(self._selected_row_key())
            if custom is not None:
                self._edit_custom_triggevent(custom, duplicate=True)
                return
        t, _unused = self._selected_trigger()
        if t is None:
            return
        d = t.to_dict()
        d["id"] = str(uuid.uuid4())
        d["name"] = t.name + _(" (copy)")
        dup = Trigger.from_dict(d)
        self._triggers.append(dup)
        self._local_ids.add(dup.id)
        self._refresh_table()
        self._save_triggers()

    def _delete_trigger(self) -> None:
        if hasattr(self, "_custom_triggevent"):
            custom = self._custom_triggevent_for_key(self._selected_row_key())
            if custom is not None:
                self._delete_custom_triggevent(custom)
                return
        t, _idx = self._selected_trigger()
        if t is None:
            return
        if ac.QMessageBox.question(
            self, _("Delete Trigger"), _('Delete "{name}"?').format(name=self._localized_name(t))
        ) == ac.QMessageBox.StandardButton.Yes:
            idx = next((i for i, x in enumerate(self._triggers) if x.id == t.id), -1)
            if idx < 0:
                return
            if t.id in self._official_ids:
                self._deleted_ids.add(t.id)
            self._cancel_local_speech((t.id,))
            self._local_ids.discard(t.id)
            self._triggers.pop(idx)
            self._refresh_table()
            self._save_triggers()

    def _test_trigger(self) -> None:
        key = self._selected_row_key()
        if self._is_engine_key(key):
            self._test_engine_callout(key)
            return
        t, _unused = self._selected_trigger()
        if t is None:
            return
        self._fire(t)

    def _on_table_context_menu(self, pos) -> None:
        key = self._selected_row_key()
        if self._is_engine_key(key):
            self._engine_row_context_menu(key, self._table.viewport().mapToGlobal(pos))
            return
        t, idx = self._selected_trigger()
        if t is None:
            return

        menu = QMenu(self._table)
        self._add_engine_move_menu(menu, t.id)

        edit_action   = menu.addAction(_("Edit"))
        dup_action    = menu.addAction(_("Duplicate"))
        test_action   = menu.addAction(_("Test Fire"))
        menu.addSeparator()
        toggle_action = menu.addAction(_("Disable") if t.enabled else _("Enable"))
        menu.addSeparator()
        delete_action = menu.addAction(_("Delete"))

        reset_action = None
        if t.id in self._local_ids and t.id in self._official_ids:
            menu.addSeparator()
            reset_action = menu.addAction(_("Reset to Default"))

        folder_actions: list = []
        if t.id in self._local_ids and t.id not in self._official_ids and self._folders:
            menu.addSeparator()
            folder_menu = menu.addMenu(_("Move to Folder"))
            for fo in self._folders:
                a = folder_menu.addAction(fo["name"])
                a.setData(fo["name"])
                folder_actions.append(a)
            if any(t.fight == fo["name"] for fo in self._folders):
                folder_menu.addSeparator()
                rm = folder_menu.addAction(_("Remove from Folder"))
                rm.setData("")
                folder_actions.append(rm)

        chosen = menu.exec(self._table.viewport().mapToGlobal(pos))

        if chosen is edit_action:
            self._edit_trigger()
        elif chosen is dup_action:
            self._duplicate_trigger()
        elif chosen is test_action:
            self._test_trigger()
        elif chosen is toggle_action:
            live = next((x for x in self._triggers if x.id == t.id), None)
            if live is None:
                return
            self._set_trigger_enabled(live, not live.enabled)
            self._local_ids.add(live.id)
            self._refresh_table()
            self._save_triggers()
        elif chosen is delete_action:
            self._delete_trigger()
        elif reset_action and chosen is reset_action:
            self._reset_trigger(t, idx)
        elif chosen in folder_actions:
            live = next((x for x in self._triggers if x.id == t.id), None)
            if live is None:
                return
            live.fight = chosen.data()
            self._refresh_table()
            self._save_triggers()

    def _reset_trigger(self, t: Trigger, idx: int) -> None:
        original = self._official_triggers.get(t.id)
        if original is None:
            return
        idx = next((i for i, x in enumerate(self._triggers) if x.id == t.id), -1)
        if idx < 0:
            return
        if self._triggers[idx].to_dict() != original.to_dict():
            self._cancel_local_speech((t.id,))
        self._triggers[idx] = Trigger.from_dict(original.to_dict())
        self._local_ids.discard(t.id)
        self._refresh_table()
        self._save_triggers()

    def _reset_all_to_default(self) -> None:
        changed = False
        for t in self._triggers:
            if t.enabled:
                self._set_trigger_enabled(t, False)
                if t.id in self._official_ids:
                    self._local_ids.add(t.id)
                changed = True
        # Engine rows store disabled IDs separately from local triggers.
        engine_srcs = set()
        for e in getattr(self, "_engine_inventory", []):
            src, tid = e.get("source"), e.get("id")
            if src and tid:
                dset = self._engine_disabled.setdefault(src, set())
                if tid not in dset:
                    dset.add(tid)
                    engine_srcs.add(src)
        self._global_local_on_flag = False
        self._global_tv_on_flag = False
        self._global_tn_on_flag = False
        self._settings["global_local_on"] = False
        self._settings["global_tv_on"] = False
        self._settings["global_tn_on"] = False
        self._cancel_timeline_speech()
        if not getattr(self, "_cactbot_mode", False):
            self._pending_timeline_events = []
            self._timeline.reset()
        self._push_timeline_to_plugin()
        for src in engine_srcs:
            self._apply_engine_disabled(src)
        for src in engine_srcs:
            self._persist_engine_disabled(src)
        if changed:
            self._save_triggers()
        self._save_settings()
        self._refresh_table()
        self._update_fight_controls()

    def _callout_dedup_key(self, text: str) -> str:
        return " ".join(str(text).casefold().split())

    def _claim_callout(self, text: str) -> None:
        """Reserve local text before emitting speech or alerts."""
        key = self._callout_dedup_key(text)
        now = time.monotonic()
        self._callout_claimed[key] = now + _CALLOUT_CLAIM_S
        self._guest_claims.pop(key, None)
        pending = self._pending_guests.pop(key, None)
        if pending is not None:
            timer, _sev, _timeline_only = pending
            timer.stop()
            timer.deleteLater()
        if len(self._callout_claimed) > 64:
            for k in [k for k, v in self._callout_claimed.items() if v <= now]:
                del self._callout_claimed[k]
                self._guest_claims.pop(k, None)

    def _emit_guest_callout(self, text: str, severity: str = "info", *, timeline: bool = False) -> None:
        """Local calls take precedence. Matching guests share their highest severity."""
        if not text or getattr(self, "_triggevent_stopping", False):
            return
        loc = self._localize_text(text)
        key = self._callout_dedup_key(loc)
        now = time.monotonic()
        if self._callout_claimed.get(key, 0.0) > now:
            claim = self._guest_claims.get(key)
            if claim is None:
                return
            prev, token = claim
            if token is not None and not timeline:
                # A matching guest shares the queued cue even if Local turns off.
                self._timeline_speech_tokens.discard(token)
                token = None
            stronger = _GUEST_SEVERITY_RANK.get(severity, 0) > _GUEST_SEVERITY_RANK.get(prev, 0)
            self._guest_claims[key] = (severity if stronger else prev, token)
            if stronger:
                self._emit_alert(loc, severity)
            return
        pending = self._pending_guests.get(key)
        if pending is not None:
            timer, prev, timeline_only = pending
            if _GUEST_SEVERITY_RANK.get(severity, 0) <= _GUEST_SEVERITY_RANK.get(prev, 0):
                severity = prev
            self._pending_guests[key] = (timer, severity, timeline_only and timeline)
            return
        if not self._triggers_enabled:
            self._flush_guest(loc, severity, key, timeline)
            return
        # Defer guests for local claims and read severity at firing to include upgrades.
        timer = QTimer(self)
        timer.setSingleShot(True)
        timer.timeout.connect(
            lambda _loc=loc, _key=key, _t=timer:
                self._flush_guest_deferred(_loc, _key, _t))
        self._pending_guests[key] = (timer, severity, timeline)
        timer.start(_GUEST_CALLOUT_DEFER_MS)

    def _cancel_timeline_speech(self) -> None:
        tokens = getattr(self, "_timeline_speech_tokens", None)
        if tokens is not None:
            for token in list(tokens):
                token.cancel()
            tokens.clear()
        pending = getattr(self, "_pending_guests", {})
        for key, (timer, _severity, timeline_only) in list(pending.items()):
            if timeline_only:
                del pending[key]
                timer.stop()
                timer.deleteLater()
        claims = getattr(self, "_callout_claimed", {})
        guests = getattr(self, "_guest_claims", {})
        for key in list(claims):
            guest = guests.get(key)
            if guest is None or guest[1] is not None:
                del claims[key]
                guests.pop(key, None)

    def _clear_callout_dedup(self) -> None:
        for timer, _sev, _timeline_only in list(self._pending_guests.values()):
            try:
                timer.stop()
                timer.deleteLater()
            except Exception:  # noqa: BLE001
                pass
        self._pending_guests.clear()
        self._callout_claimed.clear()
        self._guest_claims.clear()

    def _load_callout_defaults(self) -> dict:
        if not ac.CALLOUT_DEFAULTS_FILE.exists():
            return {}
        try:
            raw = json.loads(ac.CALLOUT_DEFAULTS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return {}
        if not isinstance(raw, dict):
            return {}
        out: dict = {}
        for src in ("triggevent", "triggernometry"):
            rows = raw.get(src)
            if isinstance(rows, dict):
                out[src] = {k: v for k, v in rows.items() if isinstance(v, str)}
        return out

    def _callout_edit_dict(self, src: str) -> "dict | None":
        if src == "triggevent":
            return self._triggevent_callout_edits
        if src == "triggernometry":
            return self._triggernometry_callout_edits
        return None

    def _callout_edits_for(self, src: str) -> "dict | None":
        """Merge defaults and edits for reading. Write through _apply_callout_edit."""
        user = self._callout_edit_dict(src)
        if user is None:
            return None
        return {**self._shipped_callout_defaults.get(src, {}), **user}

    def _apply_callout_edit(self, src: str, tid: str, text: str) -> None:
        if src == "triggevent":
            self._set_triggevent_callout_edit(tid, text)
        elif src == "triggernometry":
            self._set_triggernometry_callout_edit(tid, text)

    def _reset_callout_edit(self, src: str, tid: str) -> None:
        if src == "triggevent":
            self._reset_triggevent_callout_edit(tid)
        elif src == "triggernometry":
            self._reset_triggernometry_callout_edit(tid)

    def _load_cached_callouts_ja(self) -> None:
        """Prefer newer translations, then larger maps. Replace snapshots atomically."""
        best_key, parsed = None, {}
        fields = ("callouts", "phrases", "readings", "names", "names_text")
        _clean = lambda m: {k: v for k, v in (m if isinstance(m, dict) else {}).items()
                            if isinstance(k, str) and isinstance(v, str) and v}
        for src in (ac._CALLOUTS_JA_CACHE, ac._CALLOUTS_JA_BUNDLE):
            try:
                cand = json.loads(src.read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError):
                continue
            if not (isinstance(cand, dict) and isinstance(cand.get("callouts"), dict)):
                continue
            maps = {field: _clean(cand.get(field)) for field in fields}
            size = sum(map(len, maps.values()))
            if not size:
                continue
            try:
                key = (updater.parse_version(str(cand.get("app_version") or "0")),
                       len(maps["callouts"]), size)
            except ValueError:
                continue
            if best_key is None or key > best_key:
                best_key, parsed = key, maps
        self._callouts_ja = parsed.get("callouts", {})
        self._callouts_phrases_ja = parsed.get("phrases", {})
        self._callouts_readings = parsed.get("readings", {})
        self._callouts_names_ja = parsed.get("names", {})
        self._callouts_names_text_ja = parsed.get("names_text", {})
        self._callouts_phrases_ja_patterns = _compile_phrase_patterns(self._callouts_phrases_ja)
        self._callouts_reading_patterns = _compile_phrase_patterns(
            self._callouts_readings, minimum_literal=1, restrict_choices=False)
        set_readings(self._callouts_readings)

    def _refresh_callouts_ja_async(self) -> None:
        """Retain translations on refresh failure and signal completion."""
        ref = "main"
        url = f"https://raw.githubusercontent.com/{updater.REPO}/{ref}/assets/callouts_ja.json"

        def _fetch() -> None:
            changed = False
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "NyaaTriggers"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    raw = resp.read(_CALLOUTS_JA_MAX_BYTES + 1)
                if len(raw) > _CALLOUTS_JA_MAX_BYTES:
                    raise ValueError("callouts overlay too large")
                data = json.loads(raw)
                if not (isinstance(data, dict) and isinstance(data.get("callouts"), dict)):
                    raise ValueError("unexpected overlay format")
                _atomic_write_json(ac._CALLOUTS_JA_CACHE, data, indent=2)
                changed = True
            except Exception:
                changed = False
            self._callouts_ja_signal.emit(changed)

        threading.Thread(target=_fetch, daemon=True).start()

    def _on_callouts_ja_refreshed(self, changed: bool) -> None:
        if changed:
            fields = ("_callouts_ja", "_callouts_phrases_ja", "_callouts_names_ja", "_callouts_names_text_ja")
            previous = tuple(getattr(self, field, {}) for field in fields)
            self._load_cached_callouts_ja()
            if (previous != tuple(getattr(self, field, {}) for field in fields)
                    and self._settings.get("callouts_localized", active_locale() == "ja")):
                self._refresh_table()
                self._apply_tab_filter()

    def _selected_row_key(self):
        items = self._table.selectedItems()
        if not items:
            return None
        cb = self._table.item(items[0].row(), _C_EN)
        return cb.data(Qt.ItemDataRole.UserRole) if cb else None

    def _fight_local_triggers(self, fight: str) -> list:
        out = [t for t in self._triggers if (t.fight or "") == fight]
        if fight == "":
            out = [t for t in out
                   if not (t.id in self._local_ids and t.id not in self._official_ids)]
        return out

    def _fight_tv_ids(self, fight: str) -> list:
        unsorted_ids = {row["id"] for row in getattr(self, "_custom_triggevent", [])
                        if not row["fight"]}
        return [e["id"] for e in self._engine_inventory
                if e.get("source") == "triggevent" and e.get("id")
                and self._engine_fight_tag(e) == fight and e["id"] not in unsorted_ids]

    def _fight_tn_ids(self, fight: str) -> list:
        if not fight:
            return []
        return [e["id"] for e in self._engine_inventory
                if e.get("source") == "triggernometry" and e.get("id")
                and self._engine_fight_tag(e) == fight]

    def _group_trigger_states(self, section: str, fight: str | None = None) -> list[bool]:
        if section == "local":
            triggers = self._triggers if fight is None else self._fight_local_triggers(fight)
            return [t.enabled for t in triggers]
        source = {"engine": "triggevent", "triggernometry": "triggernometry"}.get(section)
        if source is None:
            return []
        if fight is None:
            identifiers = [e["id"] for e in self._engine_inventory
                           if e.get("source") == source and e.get("id")]
        else:
            identifiers = self._fight_tv_ids(fight) if source == "triggevent" else self._fight_tn_ids(fight)
        disabled = self._engine_disabled.get(source, set())
        return [ident not in disabled for ident in identifiers]

    def _cancel_local_speech(self, ids=None) -> None:
        tokens = getattr(self, "_local_speech_tokens", None)
        if not tokens:
            return
        targets = list(tokens) if ids is None else list(ids)
        for ident in targets:
            token = tokens.pop(ident, None)
            if token is not None:
                token.cancel()

    def _set_trigger_enabled(self, trigger: Trigger, enabled: bool) -> None:
        trigger.enabled = enabled
        if not enabled:
            self._cancel_local_speech((trigger.id,))
            for runner in list(getattr(self, "_status_timers", ())):
                if runner.trigger is trigger:
                    self._drop_status_timer(runner)
            for runner in list(getattr(self, "_seq_runners", ())):
                if runner.trigger is trigger:
                    self._drop_seq_runner(runner)

    def _set_fight_local(self, fight: str, enabled: bool) -> None:
        changed = False
        for t in self._fight_local_triggers(fight):
            if t.enabled != enabled:
                self._set_trigger_enabled(t, enabled)
                self._local_ids.add(t.id)
                changed = True
        if changed:
            self._save_triggers()

    def _set_sections_collapsed(self, collapsed: bool, *keys: str) -> None:
        for k in keys:
            self._src_collapsed[k] = collapsed

    def _set_fight_tv(self, fight: str, enabled: bool) -> None:
        dset = self._engine_disabled.setdefault("triggevent", set())
        for tid in self._fight_tv_ids(fight):
            if enabled:
                dset.discard(tid)
            else:
                dset.add(tid)
        self._apply_engine_disabled("triggevent")
        self._persist_engine_disabled("triggevent")

    def _all_tv_ids(self) -> list:
        return [e["id"] for e in getattr(self, "_engine_inventory", [])
                if e.get("source") == "triggevent" and e.get("id")]

    def _set_fight_tn(self, fight: str, enabled: bool) -> None:
        disabled = self._engine_disabled.setdefault("triggernometry", set())
        for ident in self._fight_tn_ids(fight):
            if enabled:
                disabled.discard(ident)
            else:
                disabled.add(ident)
        self._apply_engine_disabled("triggernometry")
        self._persist_engine_disabled("triggernometry")

    def _toggle_global_tn(self) -> None:
        enable = not self._global_tn_on_flag
        self._global_tn_on_flag = enable
        self._settings["global_tn_on"] = enable
        disabled = self._engine_disabled.setdefault("triggernometry", set())
        identifiers = [e["id"] for e in self._engine_inventory
                       if e.get("source") == "triggernometry" and e.get("id")]
        if enable:
            disabled.difference_update(identifiers)
        else:
            disabled.update(identifiers)
        self._apply_engine_disabled("triggernometry")
        self._persist_engine_disabled("triggernometry")
        self._set_sections_collapsed(not enable, "triggernometry")
        self._refresh_table()
        self._update_fight_controls()

    def _toggle_global_tv(self) -> None:
        # Individual edits must not change the next global toggle direction.
        enable = not self._global_tv_on_flag
        self._global_tv_on_flag = enable
        self._settings["global_tv_on"] = enable
        dset = self._engine_disabled.setdefault("triggevent", set())
        if enable:
            for i in self._all_tv_ids():
                dset.discard(i)
        else:
            dset.update(self._all_tv_ids())
        self._apply_engine_disabled("triggevent")
        self._persist_engine_disabled("triggevent")
        self._set_sections_collapsed(not enable, "engine")
        self._refresh_table()
        self._update_fight_controls()

    def _toggle_global_local(self) -> None:
        enable = not self._global_local_on_flag
        self._global_local_on_flag = enable
        self._settings["global_local_on"] = enable
        for t in self._triggers:
            if t.enabled != enable:
                self._set_trigger_enabled(t, enable)
                self._local_ids.add(t.id)
        if enable:
            self._push_timeline_to_plugin()
        else:
            self._cancel_timeline_speech()
            # Stop local timelines while preserving active cactbot bars.
            if not getattr(self, "_cactbot_mode", False):
                self._pending_timeline_events = []
                self._timeline.reset()
            self._push_timeline_to_plugin()
        self._save_triggers()
        self._save_settings()
        self._set_sections_collapsed(not enable, "general", "dot", "local")
        self._refresh_table()
        self._update_fight_controls()

    def _on_fight_local_only_toggled(self, checked: bool) -> None:
        f = self._fight_cur
        self._set_fight_local(f, checked)
        self._set_sections_collapsed(not checked, *(("general", "dot") if f == "" else ("local",)))
        self._refresh_table()
        self._update_fight_controls()

    def _on_fight_tv_only_toggled(self, checked: bool) -> None:
        self._set_fight_tv(self._fight_cur, checked)
        self._set_sections_collapsed(not checked, "engine")
        self._refresh_table()
        self._update_fight_controls()

    def _on_fight_tn_only_toggled(self, checked: bool) -> None:
        self._set_fight_tn(self._fight_cur, checked)
        self._set_sections_collapsed(not checked, "triggernometry")
        self._refresh_table()
        self._update_fight_controls()

    def _append_group_header(self, key: str, label: str) -> None:
        row = self._table.rowCount()
        self._table.insertRow(row)
        bg = QBrush(QColor("#101013"))
        for col in range(self._table.columnCount()):
            cell = QTableWidgetItem("")
            cell.setFlags(Qt.ItemFlag.ItemIsEnabled)
            cell.setBackground(bg)
            self._table.setItem(row, col, cell)
        self._table.item(row, _C_EN).setData(Qt.ItemDataRole.UserRole, f"__hdr__:{key}")
        name = self._table.item(row, _C_NAME)
        arrow = "▶" if self._src_collapsed.get(key) else "▼"
        name.setText(f"{arrow}  {label}")
        fnt = name.font(); fnt.setBold(True); name.setFont(fnt)
        name.setForeground(QBrush(QColor("#ff8399")))

    def _set_group_header_arrow(self, row: int, key: str) -> None:
        name = self._table.item(row, _C_NAME)
        if name is None:
            return
        arrow = "▶" if self._src_collapsed.get(key) else "▼"
        name.setText(f"{arrow}  {name.text().lstrip(chr(0x25b6) + chr(0x25bc) + ' ')}")

    def _on_table_cell_clicked(self, row: int, _col: int) -> None:
        en = self._table.item(row, _C_EN)
        tid = en.data(Qt.ItemDataRole.UserRole) if en else None
        if isinstance(tid, str) and tid.startswith("__hdr__:"):
            key = tid.split(":", 1)[1]
            self._src_collapsed[key] = not self._src_collapsed.get(key, False)
            self._apply_tab_filter()

    def _set_local_enabled(self, enabled: bool, *, save: bool = True) -> None:
        self._local_enabled = bool(enabled)
        # Expiry timers run independently of log matching and need explicit cancellation.
        if not self._local_enabled:
            self._cancel_local_speech()
            self._cancel_timeline_speech()
            self._clear_status_timers()
            self._clear_seq_runners()
            if not getattr(self, "_cactbot_mode", False):
                self._pending_timeline_events = []
                self._timeline.reset()
            self._push_timeline_to_plugin()
        else:
            self._push_timeline_to_plugin()
        self._settings["local_enabled"] = self._local_enabled
        if save:
            self._save_settings()

    def _set_triggers_enabled(self, enabled: bool, *, save: bool = True) -> None:
        """Switch editable callouts without stopping Triggevent automarkers."""
        self._callout_source_restored = True
        if self._triggers_enabled != bool(enabled):
            tts_interrupt()
        self._triggers_enabled = bool(enabled)
        if enabled:
            self._set_cactbot_enabled(False, save=False)
        self._set_local_enabled(enabled, save=False)
        if TriggeventBridge.is_available():
            self._set_triggevent_enabled(enabled)
        # Run imported Triggernometry packs alongside Local under this switch.
        if TriggernometryBridge is not None and TriggernometryBridge.is_available():
            self._set_triggernometry_enabled(enabled)
        if save:
            self._save_settings()

    def _on_callouts_localized_changed(self, state: int) -> None:
        self._settings["callouts_localized"] = bool(state)
        self._save_settings()
        self._refresh_table()
        self._apply_tab_filter()

    def _restore_triggers_from_repo(self) -> None:
        self._download_repo_triggers(self._restore_trig_btn, _("Restore from Repo"))

    def _export_triggers(self) -> None:
        if not ac.TRIGGERS_LOCAL_FILE.exists():
            ac.QMessageBox.information(self, _("Export Triggers"), _("No local triggers to export."))
            return
        dlg = ac.QFileDialog(self, _("Export Triggers"), "triggers_export.json",
                          _("JSON files (*.json)"))
        dlg.setAcceptMode(ac.QFileDialog.AcceptMode.AcceptSave)
        # Set a default suffix because Qt does not infer one from the name filter.
        dlg.setDefaultSuffix("json")
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.selectedFiles():
            return
        path = dlg.selectedFiles()[0]
        try:
            dest = Path(path)
            ac._atomic_write_bytes(dest, ac.TRIGGERS_LOCAL_FILE.read_bytes())
        except OSError as exc:
            ac.QMessageBox.critical(self, _("Export Failed"),
                                 _("Could not write file:\n{error}").format(error=exc))
            return
        ac.QMessageBox.information(self, _("Export Triggers"), _("Exported to:\n{path}").format(path=path))

    def _import_triggers(self) -> None:
        path, _unused = ac.QFileDialog.getOpenFileName(
            self, _("Import Triggers"), "", _("JSON files (*.json)")
        )
        if not path:
            return
        try:
            imported = Path(path).read_bytes()
            data = json.loads(imported.decode("utf-8"))
            if not isinstance(data, dict) or "triggers" not in data:
                raise ValueError(_("File is missing a 'triggers' key - not a NyaaTriggers export"))
            trigs = data["triggers"]
            if not isinstance(trigs, list) or not all(isinstance(t, dict) for t in trigs):
                raise ValueError(_("File's 'triggers' is not a list of triggers - not a NyaaTriggers export"))
        except Exception as exc:
            ac.QMessageBox.critical(self, _("Import Failed"), str(exc))
            return
        answer = ac.QMessageBox.question(
            self, _("Import Triggers"),
            _("This will replace your current local triggers and folders.\n\nAre you sure?"),
        )
        if answer != ac.QMessageBox.StandardButton.Yes:
            return
        try:
            backup = None
            try:
                previous = ac.TRIGGERS_LOCAL_FILE.read_bytes()
            except FileNotFoundError:
                pass
            else:
                backup = ac.TRIGGERS_LOCAL_FILE.with_name(ac.TRIGGERS_LOCAL_FILE.name + ".bak")
                _atomic_write_bytes(backup, previous)
            _atomic_write_bytes(ac.TRIGGERS_LOCAL_FILE, imported)
        except OSError as exc:
            ac.QMessageBox.critical(self, _("Import Failed"),
                                 _("Could not write file:\n{error}").format(error=exc))
            return
        self._load_triggers()
        msg = _("Triggers imported and reloaded.")
        if backup is not None:
            msg += "\n\n" + _("Your previous triggers were backed up to:\n{path}").format(path=backup)
        ac.QMessageBox.information(self, _("Import Triggers"), msg)

    def _create_trigger_from_prefill(self, pre: Trigger) -> None:
        dlg = TriggerDialog(trigger=pre, parent=self, current_zone=self._match_zone,
                            fight_picker=self._pick_fight_folder)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._commit_new_trigger(dlg.get_trigger())
        dlg.deleteLater()

    def _trigger_files_stamp(self) -> tuple:
        stamp = []
        for p in _watched_trigger_files():
            try:
                st = p.stat()
                stamp.append((st.st_mtime_ns, st.st_size))
            except OSError:
                stamp.append(None)
        return tuple(stamp)

    def _maybe_reload_triggers(self) -> None:
        stamp = self._trigger_files_stamp()
        # Keep checking blocked files even when size and timestamp are unchanged.
        if stamp == self._triggers_mtime and not getattr(self, "_local_corrupt", False):
            return
        # Reuse validated reads so interleaved writes cannot erase live work.
        contents = {}
        for p in (ac.TRIGGERS_FILE, ac.TRIGGERS_LOCAL_FILE):
            try:
                p.stat()
                if p == ac.TRIGGERS_LOCAL_FILE:
                    contents[p] = _read_local_triggers()
                else:
                    contents[p] = _read_official_triggers(p)
            except FileNotFoundError:
                contents[p] = None
            except (OSError, ValueError, RecursionError):
                self._triggers_mtime = ()
                return
        self._load_triggers(read_snapshot=(stamp, contents))

    def _localized_callout(self, t: Trigger) -> str:
        """Try the ID for unchanged official text, then look up the exact phrase for any trigger."""
        if not self._settings.get("callouts_localized", active_locale() == "ja"):
            return t.tts_text
        official = getattr(self, "_official_triggers", {}).get(t.id)
        if official is not None and official.tts_text == t.tts_text:
            translated = self._callouts_ja.get(t.id)
            if translated:
                return translated
        return self._callouts_phrases_ja.get(t.tts_text) or t.tts_text

    def _pick_fight_folder(self) -> str | None:
        """Return a folder, an empty string for uncategorised, or None on cancellation."""
        known = {t.fight for t in self._triggers if t.fight}
        catalog = fight_catalog.load_catalog(
            _FIGHT_TREE, known, ac._DATA_DIR / "fight_catalog.json")
        fight_catalog.refresh_from_cactbot_async(ac._DATA_DIR / "fight_catalog.json")
        dlg = fight_catalog.FightPickerDialog(catalog, self)
        accepted = dlg.exec() == QDialog.DialogCode.Accepted
        folder = dlg.selected_folder() if accepted else None
        dlg.deleteLater()
        return folder
