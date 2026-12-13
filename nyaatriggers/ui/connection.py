from pathlib import Path
import json
import os
import re

from PyQt6.QtCore import QTimer, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QApplication

from nyaatriggers.locale_util import _
from nyaatriggers.plugin_link import DEFAULT_PORT, parse_port

from nyaatriggers import app_common as ac


class ConnectionMixin:
    def _on_auto_connect_changed(self, state: int) -> None:
        self._settings["auto_connect"] = bool(state)
        self._save_settings()

    def _on_record_pulls_changed(self, state: int) -> None:
        self._settings["triggevent_record_pulls"] = bool(state)
        self._pull_capture.set_recording(bool(state))
        self._save_settings()

    def _push_plugin_tick(self) -> None:
        """Stop paths clear the plugin clock so it cannot continue a dead pull."""
        if self._timeline.is_active():
            self._plugin_link.send_tick(self._timeline.current_time())

    def _on_plugin_link_status(self, report: tuple[bool, str]) -> None:
        if report is not self._plugin_link.last_status():
            return
        connected, msg = report
        self._update_plugin_link_status_label(connected, msg)
        if connected:
            self._push_timeline_to_plugin(reconnect=True)

    def _on_plugin_port_changed(self) -> None:
        if (getattr(self, "_exit_teardown_started", False)
                or getattr(self, "_windows_handoff_committed", False)
                or getattr(self, "_triggevent_stopping", False)):
            return
        edit = getattr(self, "_plugin_port_edit", None)
        if edit is None:
            return
        raw = (edit.text() or "").strip()
        port = parse_port(raw) if raw else DEFAULT_PORT
        if port is None:
            saved = parse_port(self._settings.get("plugin_port"))
            edit.setText(str(saved if saved is not None else DEFAULT_PORT))
            edit.setToolTip(_("Invalid port - must be 1024 to 65535"))
            return
        edit.setToolTip("")
        saved = parse_port(self._settings.get("plugin_port"))
        if port == (saved if saved is not None else DEFAULT_PORT):
            return
        if str(port) != raw:
            edit.setText(str(port))
        self._settings["plugin_port"] = port
        self._plugin_link.set_port(port)
        self._save_settings()

    @staticmethod
    def _find_iinact_log_dir() -> "Path | None":
        """Resolve the IINACT log folder, mapping Windows paths into Wine on Linux."""
        if os.name == "nt":
            cfg = (Path(os.environ.get("APPDATA", "")) / "XIVLauncher"
                   / "pluginConfigs" / "IINACT.json")
        else:
            cfg = Path.home() / ".xlcore" / "pluginConfigs" / "IINACT.json"
        try:
            conf = json.loads(cfg.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            conf = {}
        raw = conf.get("LogFilePath") if isinstance(conf, dict) else None
        if isinstance(raw, str) and raw.strip():
            if os.name == "nt":
                direct = Path(raw.strip())
                if direct.is_dir():
                    return direct
            m = re.match(r"^([a-z]):[\\/](.+)$", raw.strip(), re.IGNORECASE)
            if m and os.name != "nt":
                drive = m.group(1).lower()
                rest = m.group(2).replace("\\", "/").strip("/")
                prefix = Path.home() / ".xlcore" / "wineprefix"
                if rest:
                    mapped = prefix / "dosdevices" / f"{drive}:" / rest
                    if mapped.is_dir():
                        return mapped
                # Lowercase only the Wine user directory, preserving later path components.
                first, _, tail = rest.partition("/")
                rest = first.lower() + ("/" + tail if tail else "")
                if drive == "c" and rest:
                    mapped = prefix / "drive_c" / rest
                    if mapped.is_dir():
                        return mapped
        default = Path.home() / "Documents" / "IINACT"
        if default.is_dir():
            return default
        if os.name != "nt":
            for cand in sorted((Path.home() / ".xlcore" / "wineprefix"
                                / "drive_c" / "users").glob(
                                    "*/Documents/IINACT")):
                if cand.is_dir():
                    return cand
        return None

    def _open_iinact_logs(self) -> None:
        path = self._find_iinact_log_dir()
        if path is None:
            ac.QMessageBox.information(
                self, _("IINACT Logs"),
                _("Could not find an IINACT log folder. Is IINACT installed?"))
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _on_ws_party_jobs(self, jobs: dict) -> None:
        note_job = getattr(getattr(self, "_dps_meter", None), "note_job", None)
        for k, v in jobs.items():
            if not v:
                continue
            try:
                aid, job = int(k), int(v)
            except (TypeError, ValueError):
                continue
            self._note_actor_job(aid, job)
            if note_job is not None:
                note_job(aid, job)
        self._rearm_umad_chain_flush()

    def _on_ws_primary_player(self, _char_id: int, name: str) -> None:
        """Apply known player metadata without replacing the name with an empty value."""
        self._me_id = f"{_char_id:08X}" if 0x10000000 <= _char_id < 0x11000000 else ""
        name = name.strip()
        if name and name != self._me_name:
            self._set_me_name(name)
        set_me = getattr(getattr(self, "_dps_meter", None), "set_me", None)
        if set_me is not None:
            set_me(_char_id)

    def _on_ws_combatants_jobs(self, payload: dict) -> None:
        """Backfill jobs from combatant snapshots after midfight restarts."""
        if not self._umad_chain_enabled:
            return
        for c in (payload or {}).get("list") or []:
            if not isinstance(c, dict):
                continue
            try:
                cid, job = int(c.get("id") or 0), int(c.get("job") or 0)
            except (TypeError, ValueError):
                continue
            if job and cid >= 0x10000000:
                self._note_actor_job(cid, job)
        self._rearm_umad_chain_flush()

    def _quit_for_windows_handoff(self) -> None:
        if getattr(self, "_quitting_for_handoff", False):
            return
        if getattr(self, "_exit_warning_open", False):
            self._cancel_handoff_for_saves()
            return
        step = self._teardown_step
        self._quitting_for_handoff = True
        helper_exited = False
        try:
            helper_exited = bool(self._finish_windows_handoff(step))
        finally:
            if not getattr(self, "_windows_handoff_committed", False):
                self._quitting_for_handoff = False
                self._clear_pending_exit_retry()
                if getattr(self, "_exit_teardown_started", False):
                    step("handoff restore", lambda: self._restore_after_aborted_exit())
                elif getattr(self, "_triggevent_stopping", False):
                    step("handoff resume", lambda: self._suspend_speech_and_recovery(False))
                    step("triggernometry restore", lambda: self._restore_triggernometry_after_abort())
                    step("committed settings reapply", lambda: self._reapply_committed_settings())
                if getattr(self, "_prog_tab", None) is not None:
                    step("prog tab refresh", lambda: self._prog_tab.refresh())
                self._cancel_handoff_for_saves(helper_exited=helper_exited)

    def _finish_windows_handoff(self, step) -> bool:
        from nyaatriggers import updater
        self._clear_pending_exit_retry()
        if updater.windows_handoff_exited():
            return True
        if not self._exit_saves_ready(timeout=0.1):
            return False
        if updater.windows_handoff_exited():
            return True
        # A settings warning can pump feed and engine callbacks during handoff.
        self._suspend_speech_and_recovery(True)
        app = QApplication.instance()
        if app is not None:
            app.processEvents()
        step("clear status timers", lambda: self._clear_status_timers())
        step("clear seq runners", lambda: self._clear_seq_runners())
        step("settings save flush", lambda: self._flush_pending_settings_save())
        if updater.windows_handoff_exited():
            return True
        step("meter encounter finalize",
             lambda: self._finalize_live_encounter(timeout=0.0, close_activity=False))
        step("ws disconnect", lambda: self._ws.disconnect_from())
        # Finalizing or disconnecting can start a final save. Keep the window usable on cancellation.
        if not self._exit_saves_ready(finalize=True, timeout=0.5):
            return False
        if updater.windows_handoff_exited():
            return True
        self._stop_background_timers(already_suspended=True)
        step("pull capture finalize", lambda: self._pull_capture.close())
        # Wait for sidecars to release runtime files before the Windows handoff.
        step("cactbot reader stop", lambda: self._stop_cactbot_reader())
        step("triggevent stop", lambda: self._stop_sidecar("_triggevent", wait=True))
        step("triggernometry stop", lambda: self._stop_sidecar("_triggernometry", wait=True))
        step("telesto stop", lambda: self._stop_sidecar("_telesto_client"))
        step("plugin link stop", lambda: self._stop_sidecar("_plugin_link"))
        if not self._exit_saves_ready(finalize=True, timeout=0.5):
            return False
        if updater.windows_handoff_exited():
            return True
        self._clear_pending_exit_retry()
        if getattr(self, "_prog_sessions", None) is not None:
            step("prog sessions close", lambda: self._prog_sessions.close())
        step("mute timer stop", lambda: self._mute_timer.stop())
        QTimer.singleShot(300, app.quit if app is not None else (lambda: None))
        self._windows_handoff_committed = True
        return False

    def _cancel_handoff_for_saves(self, *, helper_exited: bool = False) -> None:
        from nyaatriggers import updater
        self._clear_pending_exit_retry()
        cancelled = updater.cancel_windows_handoff()
        if self._pending_release is not None:
            self._on_update_available(self._pending_release)
        else:
            for name in ("_upd_install_btn", "_upd_notes_btn", "_upd_dismiss_btn", "_update_banner"):
                widget = getattr(self, name, None)
                if widget is not None:
                    widget.setVisible(True)
        if helper_exited:
            self._upd_msg.setText(_("The update helper exited before NyaaTriggers closed. Try installing again."))
        elif cancelled:
            self._upd_msg.setText(_("Update cancelled while DPS saves finish. Try installing again after saving."))
        else:
            self._upd_msg.setText(_("DPS saves are pending and the updater could not be stopped. Keep NyaaTriggers open and try again."))

    def _toggle_connection(self) -> None:
        if getattr(self, "_quitting_for_handoff", False):
            return
        if not self._connected:
            url = self._url_edit.text().strip()
            self._settings["ws_url"] = url
            restored = False
            if not getattr(self, "_callout_source_restored", True) and not self._cactbot_mode:
                restore = getattr(self, "_restore_callout_source", None)
                if restore is not None:
                    restore(save=False)
                    restored = True
            self._ws.connect_to(url)
            if self._cactbot_mode and not restored:
                self._set_cactbot_enabled(True, save=False)
                if not self._cactbot_mode:
                    self._set_triggers_enabled(True)
                    return
            self._save_settings()
        else:
            self._ws.disconnect_from()
