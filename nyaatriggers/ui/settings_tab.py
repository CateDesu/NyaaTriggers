from pathlib import Path
import json
import os
import shutil
import sys

from PyQt6.QtGui import QBrush, QColor, QTextCharFormat, QTextCursor
from PyQt6.QtWidgets import QDialog, QHBoxLayout, QLineEdit, QLabel

from nyaatriggers.trigger_engine import Trigger
from nyaatriggers.locale_util import _, active_locale
from nyaatriggers.plugin_link import DEFAULT_PORT, parse_port
from nyaatriggers.time_format import set_clock_format

from nyaatriggers import app_common as ac
from nyaatriggers.app_common import _AbilityData, _atomic_write_json, _next_bad_name

_MAX_SETTINGS_BYTES = 4 << 20


def _settings_bytes(settings: dict) -> bytes:
    return ac._json_bytes(settings, indent=2, max_bytes=_MAX_SETTINGS_BYTES)


class SettingsTabMixin:
    def _on_clock_format_changed(self):
        value = self._clock_format_combo.currentData()
        self._settings["clock_format"] = value
        set_clock_format(value)
        self._save_settings()
        self._prog_tab.refresh()
        self._update_recap_ages()
        self._refresh_dps_history_list()
        self._update_live_dps()

    def _load_settings(self) -> None:
        self._settings_backup_pending = False
        bad = ""
        try:
            with ac._SETTINGS_FILE.open("rb") as fh:
                data = fh.read(_MAX_SETTINGS_BYTES + 1)
            if len(data) > _MAX_SETTINGS_BYTES:
                raise ValueError("settings file exceeds 4 MiB")
            self._settings = json.loads(data.decode("utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError) as exc:
            self._settings = {}
            bad = str(exc)
        if not isinstance(self._settings, dict):
            self._settings = {}
            bad = bad or "not a settings object"
        if bad:
            # Preserve unreadable settings before defaults can overwrite them.
            try:
                backup = _next_bad_name(ac._SETTINGS_FILE)
                shutil.copy2(ac._SETTINGS_FILE, backup)
            except OSError:
                backup = None
                self._settings_backup_pending = True
            # Apply the saved language before displaying warnings.
            self._settings_load_warning = (bad, backup)
        # Older settings predate the local trigger switch.
        if self._settings and "local_enabled" not in self._settings:
            self._settings["local_enabled"] = True
        if self._settings.get("overlay_sound_file") == "__egg_sound__":
            self._settings["overlay_sound_file"] = "ding.wav"
        # Migrate only the old localhost default. OverlayPlugin does not listen on IPv6.
        if self._settings.get("ws_url") == "ws://localhost:10501/ws":
            self._settings["ws_url"] = "ws://127.0.0.1:10501/ws"
        for key in ("triggers_enabled", "triggevent_enabled", "update_channel"):
            self._settings.pop(key, None)

    def _save_settings(self) -> bool:
        try:
            if getattr(self, "_settings_backup_pending", False):
                try:
                    ac._SETTINGS_FILE.stat()
                except FileNotFoundError:
                    pass
                else:
                    shutil.copy2(ac._SETTINGS_FILE, _next_bad_name(ac._SETTINGS_FILE))
                self._settings_backup_pending = False
            _atomic_write_json(ac._SETTINGS_FILE, self._settings, indent=2, max_bytes=_MAX_SETTINGS_BYTES)
            self._settings_save_failed = False
            return True
        except (OSError, TypeError, ValueError, RecursionError) as exc:
            self._settings_save_failed = True
            self._warn_save_failed(_("settings"), exc)
            return False

    def _save_settings_debounced(self) -> None:
        self._settings_save_timer.start()

    def _warn_save_failed(self, what: str, exc: Exception) -> None:
        print(f"[NyaaTriggers] could not save {what}: {exc}", file=sys.stderr)
        if self._save_warned:
            return
        self._save_warned = True
        ac.persistence_warning(
            self, _("Save Failed"),
            _("Could not save {what}. Changes will be lost when the program closes.\n"
              "{err}\n\nCheck that the folder is writable.").format(what=what, err=str(exc)))

    def _build_plugin_link_settings(self, layout) -> None:
        self._settings_header(layout, _("In-Game Overlay"))
        self._plugin_link_status_lbl = QLabel(_("● Off"))
        self._plugin_link_status_lbl.setStyleSheet("color:#8f8f9a; font-weight:bold;")
        layout.addWidget(self._plugin_link_status_lbl)
        repo_lbl = QLabel(
            '<a href="https://github.com/CateDesu/NyaaTriggers-Overlay">'
            'github.com/CateDesu/NyaaTriggers-Overlay</a>')
        repo_lbl.setOpenExternalLinks(True)
        layout.addWidget(repo_lbl)
        port_row = QHBoxLayout()
        port_row.addWidget(QLabel(_("Port:")))
        saved_port = parse_port(self._settings.get("plugin_port"))
        self._plugin_port_edit = QLineEdit(
            str(saved_port if saved_port is not None else DEFAULT_PORT))
        self._plugin_port_edit.setMaximumWidth(90)
        self._plugin_port_edit.editingFinished.connect(self._on_plugin_port_changed)
        port_row.addWidget(self._plugin_port_edit)
        port_note = QLabel(_("Must match the port in the game plugin"))
        port_note.setWordWrap(True)
        port_note.setStyleSheet("color:#8f8f9a;")
        port_row.addWidget(port_note, stretch=1)
        layout.addLayout(port_row)
        self._update_plugin_link_status_label(*self._plugin_link.last_status())

    def _settings_header(self, layout, title: str) -> None:
        lbl = QLabel(title)
        lbl.setStyleSheet(
            "color:#ff8399; font-weight:bold; font-size:13px; "
            "margin-top:10px; padding-bottom:3px; border-bottom:1px solid #26262e;")
        layout.addWidget(lbl)

    def _set_me_name(self, name: str) -> None:
        name = name.strip()
        self._me_name = name
        self._settings["char_name"] = name
        self._clear_stale_fflogs_result()
        self._save_settings()
        if hasattr(self, "_char_edit") and self._char_edit.text().strip() != name:
            self._char_edit.setText(name)

    def _on_char_name_changed(self) -> None:
        if (getattr(self, "_exit_teardown_started", False)
                or getattr(self, "_windows_handoff_committed", False)
                or getattr(self, "_triggevent_stopping", False)):
            return
        self._set_me_name(self._char_edit.text())

    def _clear_stale_fflogs_result(self) -> None:
        context = getattr(self, "_fflogs_request_context", None)
        if context is not None and context != self._fflogs_context():
            self._fflogs_request_id += 1
            self._fflogs_request_context = None
            if getattr(self, "_fflogs_lbl", None) is not None:
                self._fflogs_lbl.clear()

    def _on_ui_language_changed(self, _idx: int) -> None:
        lang = self._ui_lang_combo.currentData() or "auto"
        if lang == self._settings.get("ui_language", "auto"):
            return
        self._settings["ui_language"] = lang
        if not self._save_settings():
            return
        if getattr(self, "_install_in_flight", False):
            return
        if ac.QMessageBox.question(
                self, _("Restart NyaaTriggers"),
                _("The interface language changed. Restart NyaaTriggers now to apply it?"),
        ) == ac.QMessageBox.StandardButton.Yes:
            self._restart_for_update()

    def _save_raw_log(self) -> None:
        """Export the captured feed, including lines hidden by filters."""
        lines = list(self._raw_capture)
        if not lines:
            ac.QMessageBox.information(
                self, _("Save Log"),
                _("No captured log lines yet - connect and run a pull first."))
            return
        dlg = ac.QFileDialog(self, _("Save Log"), "nyaa_log.txt",
                          _("Text files (*.txt);;All files (*)"))
        dlg.setAcceptMode(ac.QFileDialog.AcceptMode.AcceptSave)
        dlg.setDefaultSuffix("txt")
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.selectedFiles():
            return
        path = dlg.selectedFiles()[0]
        try:
            text = ("\n".join(lines) + "\n").replace("\n", os.linesep)
            ac._atomic_write_bytes(Path(path), text.encode("utf-8"))
        except OSError as exc:
            ac.QMessageBox.critical(self, _("Save Log"), _("Could not write file:\n{error}").format(error=exc))
            return
        message = (_("Saved {count} line to:\n{path}") if len(lines) == 1
                   else _("Saved {count} lines to:\n{path}"))
        ac.QMessageBox.information(
            self, _("Save Log"), message.format(count=len(lines), path=path))

    def _save_diagnostics(self) -> None:
        from nyaatriggers.diagnostics import export_diagnostics

        dlg = ac.QFileDialog(self, _("Save Diagnostics"), "nyaatriggers-diagnostics.jsonl",
                            _("Diagnostic logs (*.jsonl);;All files (*)"))
        dlg.setAcceptMode(ac.QFileDialog.AcceptMode.AcceptSave)
        dlg.setDefaultSuffix("jsonl")
        if dlg.exec() != QDialog.DialogCode.Accepted or not dlg.selectedFiles():
            return
        try:
            settings = dict(self._settings)
            for key, attr in (("triggevent_mode", "_triggevent_mode"),
                              ("triggernometry_mode", "_triggernometry_mode"),
                              ("connected", "_connected")):
                settings[key] = getattr(self, attr, None)
            mute = getattr(self, "_mute_btn", None)
            if mute is not None:
                settings["muted"] = mute.isChecked()
            count = export_diagnostics(Path(dlg.selectedFiles()[0]), settings)
        except (OSError, ValueError) as exc:
            ac.QMessageBox.critical(self, _("Save Diagnostics"),
                                   _("Could not write file:\n{error}").format(error=exc))
            return
        ac.QMessageBox.information(
            self, _("Save Diagnostics"),
            _("Saved {count} diagnostic records. Attach this file to your bug report. "
              "Combat logs, chat, character names, computer names, paths, and credentials are excluded.").format(count=count))

    def _write_ability_line(self, line: str, color: str,
                            log_type: str, ability_name: str, ability_id: str = "",
                            source: str = "", target: str = "") -> None:
        cursor = self._ability_log.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if cursor.position() > 0:
            cursor.insertBlock()
        cursor.block().setUserData(_AbilityData(log_type, ability_name, ability_id, source, target))
        fmt = QTextCharFormat()
        fmt.setForeground(QBrush(QColor(color)))
        cursor.setCharFormat(fmt)
        cursor.insertText(line)
        self._ability_log.setTextCursor(cursor)
        self._ability_log.ensureCursorVisible()

    def _localize_text(self, text: str) -> str:
        """Translate exact text, then tokenized templates, preserving unmatched text."""
        if not text or not self._settings.get("callouts_localized", active_locale() == "ja"):
            return text
        ja = self._callouts_phrases_ja.get(text)
        if ja:
            return ja
        for pat, ja_val in self._callouts_phrases_ja_patterns:
            translated = pat.render(text, ja_val, self._callouts_phrases_ja)
            if translated is not None:
                return translated
        return text

    def _reading_for(self, text: str) -> str:
        """Return the kana reading, or the original text if unknown."""
        reading = self._callouts_readings.get(text)
        if reading:
            return reading
        for pattern, template in getattr(self, "_callouts_reading_patterns", ()):
            reading = pattern.render(text, template, self._callouts_readings)
            if reading is not None:
                return reading
        return text

    def _localized_name(self, t: Trigger) -> str:
        """Translate by trigger ID, then wording, or keep the original name."""
        if not self._settings.get("callouts_localized", active_locale() == "ja"):
            return t.name
        return (self._callouts_names_ja.get(t.id)
                or self._callouts_names_text_ja.get(t.name)
                or t.name)

    def _commit_pending_settings_edits(self) -> bool:
        """Persist validated text/spinbox edits before shutdown without restarting sidecars."""
        settings = getattr(self, "_settings", None)
        if not isinstance(settings, dict):
            return False
        committed_keys = getattr(self, "_committed_teardown_keys", None)
        if not isinstance(committed_keys, set):
            committed_keys = set()
            self._committed_teardown_keys = committed_keys
        changed = False
        char_edit = getattr(self, "_char_edit", None)
        if char_edit is not None:
            name = char_edit.text().strip()
            if name != (settings.get("char_name") or ""):
                self._me_name = name
                settings["char_name"] = name
                committed_keys.add("char_name")
                changed = True
        cactbot_edit = getattr(self, "_cactbot_url_edit", None)
        if cactbot_edit is not None:
            from nyaatriggers.cactbot_reader import DEFAULT_CACTBOT_URL
            url = cactbot_edit.text().strip()
            saved = settings.get("cactbot_url")
            if url != (saved if isinstance(saved, str) else DEFAULT_CACTBOT_URL):
                settings["cactbot_url"] = url
                committed_keys.add("cactbot_url")
                changed = True
        port_edit = getattr(self, "_plugin_port_edit", None)
        if port_edit is not None:
            from nyaatriggers.plugin_link import DEFAULT_PORT, parse_port
            raw = (port_edit.text() or "").strip()
            port = parse_port(raw) if raw else DEFAULT_PORT
            saved = parse_port(settings.get("plugin_port"))
            if port is not None and port != (saved if saved is not None else DEFAULT_PORT):
                settings["plugin_port"] = port
                committed_keys.add("plugin_port")
                changed = True
        ff_id = getattr(self, "_fflogs_id_edit", None)
        ff_secret = getattr(self, "_fflogs_secret_edit", None)
        ff_server = getattr(self, "_fflogs_server_edit", None)
        ff_region = getattr(self, "_fflogs_region_edit", None)
        if all(w is not None for w in (ff_id, ff_secret, ff_server, ff_region)):
            vals = {
                "fflogs_client_id": ff_id.text().strip(),
                "fflogs_client_secret": ff_secret.text().strip(),
                "fflogs_server": ff_server.text().strip(),
                "fflogs_region": ff_region.text().strip().upper(),
            }
            for key, val in vals.items():
                if val:
                    if settings.get(key) != val:
                        settings[key] = val
                        committed_keys.add("fflogs")
                        changed = True
                elif key in settings:
                    del settings[key]
                    committed_keys.add("fflogs")
                    changed = True
        uri_edit = getattr(self, "_automark_uri_edit", None)
        if uri_edit is not None:
            import urllib.parse
            from nyaatriggers.telesto_client import DEFAULT_URI as DEFAULT_TELESTO_URI
            uri = (uri_edit.text() or "").strip() or DEFAULT_TELESTO_URI
            if uri != settings.get("telesto_uri", DEFAULT_TELESTO_URI):
                try:
                    parsed = urllib.parse.urlparse(uri)
                    valid = (parsed.scheme in ("http", "https") and bool(parsed.hostname)
                             and (parsed.port is None or 1 <= parsed.port <= 65535))
                except ValueError:
                    valid = False
                if valid:
                    settings["telesto_uri"] = uri
                    committed_keys.add("telesto_uri")
                    changed = True
        venv_edit = getattr(self, "_venv_edit", None)
        if venv_edit is not None:
            from nyaatriggers.ui import voice_tab
            path = venv_edit.text().strip()
            saved = settings.get("venv_path")
            try:
                expected = saved if isinstance(saved, str) else str(voice_tab.resolve_voice_venv(""))
            except (OSError, RuntimeError, ValueError):
                expected = None
            if path != expected:
                try:
                    voice_tab.resolve_voice_venv(path)
                except (OSError, RuntimeError, ValueError):
                    pass
                else:
                    settings["venv_path"] = path
                    committed_keys.add("venv_path")
                    changed = True
        panel = getattr(self, "_native_automarkers_panel", None)
        pending_fn = getattr(panel, "pending_integer_edits", None)
        if callable(pending_fn):
            current = settings.get("triggevent_automark_settings")
            base = current if isinstance(current, dict) else {}
            try:
                edits = pending_fn(saved=base)
            except TypeError:
                edits = pending_fn()
            if edits:
                if any(key not in base or type(base[key]) is not type(val) or base[key] != val
                       for key, val in edits.items()):
                    updated = dict(base)
                    updated.update(edits)
                    settings["triggevent_automark_settings"] = updated
                    committed_keys.add("native_automarks")
                    changed = True
        return changed

    def _reapply_committed_settings(self) -> None:
        """Apply settings committed during teardown if exit or handoff aborts."""
        keys = getattr(self, "_committed_teardown_keys", None)
        if not keys:
            return
        pending = set(keys)
        keys.clear()
        settings = getattr(self, "_settings", {})
        if "plugin_port" in pending and getattr(self, "_plugin_link", None) is not None:
            from nyaatriggers.plugin_link import DEFAULT_PORT, parse_port
            port = parse_port(settings.get("plugin_port"))
            self._plugin_link.set_port(port if port is not None else DEFAULT_PORT)
        if "telesto_uri" in pending:
            apply_fn = getattr(self, "_apply_automark_state", None)
            if callable(apply_fn):
                apply_fn()
            telesto = getattr(self, "_telesto_client", None)
            if telesto is not None:
                telesto.ping()
        elif "native_automarks" in pending:
            apply_native = getattr(self, "_apply_native_automark_state", None)
            if callable(apply_native):
                apply_native()
        if "native_automarks" in pending:
            panel = getattr(self, "_native_automarkers_panel", None)
            saved_am = settings.get("triggevent_automark_settings")
            if panel is not None and isinstance(saved_am, dict):
                sync = getattr(panel, "sync_committed_values", None)
                if callable(sync):
                    sync(saved_am)
                else:
                    panel._values.update(saved_am)
        if "fflogs" in pending:
            self._fflogs_request_id = getattr(self, "_fflogs_request_id", 0) + 1
            if getattr(self, "_fflogs_lbl", None) is not None:
                self._fflogs_lbl.clear()
            update_fflogs = getattr(self, "_update_fflogs_visibility", None)
            if callable(update_fflogs):
                update_fflogs()
        elif "char_name" in pending:
            self._clear_stale_fflogs_result()
        if "venv_path" in pending:
            from nyaatriggers.ui import voice_tab
            try:
                voice_tab.set_venv_path(settings.get("venv_path", ""))
            except (OSError, RuntimeError, ValueError):
                pass
        if ("cactbot_url" in pending and getattr(self, "_cactbot_mode", False)
                and getattr(self, "_cactbot_reader", None) is not None
                and self._cactbot_reader.is_active()):
            self._stop_cactbot_reader()
            self._set_cactbot_enabled(True, save=False)
            if not self._cactbot_mode:
                self._set_triggers_enabled(True)

    def _flush_pending_settings_save(self) -> None:
        committed = SettingsTabMixin._commit_pending_settings_edits(self)
        if committed or self._settings_save_timer.isActive() or getattr(self, "_settings_save_failed", False):
            self._settings_save_timer.stop()
            self._save_settings()
