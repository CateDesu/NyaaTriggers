from collections import deque
from datetime import datetime
from pathlib import Path
import math
import threading
import time

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import QHBoxLayout, QPushButton, QTableWidgetItem, QLineEdit, QLabel

from nyaatriggers.locale_util import _
from nyaatriggers.dps_meter import DpsMeter
from nyaatriggers import dps_store
from nyaatriggers.fflogs import FflogsClient

from nyaatriggers.time_format import format_time

from nyaatriggers import app_common as ac


class DpsTabMixin:
    def _init_dps(self) -> None:
        # Feed the meter independently of trigger mode.
        self._dps_meter = DpsMeter()
        try:
            self._dps_idle_timeout = int(self._settings.get("dps_idle_timeout", 120))
        except (TypeError, ValueError, OverflowError):
            self._dps_idle_timeout = 120
        if self._dps_idle_timeout not in (15, 30, 60, 120, 180, 240, 300, 600):
            self._dps_idle_timeout = 120
        self._dps_meter.set_idle_timeout(self._dps_idle_timeout)
        self._dps_meter.on_encounter_end = self._on_meter_encounter_end
        self._fflogs_last_title = ""           # Final encounter for FFLogs refresh.
        self._fflogs_request_id = 0
        self._dps_history: list[dict] = []
        self._dps_selected_idx: "int | None" = None
        self._dps_live_active: bool = False
        self._dps_overlay_live = False
        self._dps_write_threads: list[threading.Thread] = []
        self._dps_save_errors: deque[str] = deque(maxlen=3)

    def _dps_dir(self) -> Path:
        return ac._DATA_DIR / "dps_logs"

    def _on_dps_idle_changed(self, _idx: int) -> None:
        secs = self._dps_idle_combo.currentData()
        self._settings["dps_idle_timeout"] = secs
        self._save_settings()
        self._dps_meter.set_idle_timeout(secs)

    def _open_dps_folder(self) -> None:
        folder = self._dps_dir()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            ac.QMessageBox.warning(self, _("Open folder"),
                                  _("Could not open that folder:\n{error}").format(error=exc))
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _dps_tick(self) -> None:
        self._update_live_dps()
        prog_tab = getattr(self, "_prog_tab", None)
        if prog_tab is not None:
            prog_tab.tick()
        if self._plugin_link.is_connected():
            snap = self._dps_meter.snapshot()
            if snap["isActive"]:
                enc = snap["Encounter"]
                self._plugin_link.send_dps(
                    {"t": enc["title"], "d": enc["duration"],
                     "dps": round(enc["encdps"], 1),
                     "id": enc.get("pull_id", ""), "zone": enc.get("CurrentZoneName", ""),
                     "hps": enc.get("enchps", 0), "participants": len(snap["Combatant"]),
                     "hasDamage": enc["has_damage"]},
                    self._dps_meter.overlay_rows(snap, detailed=True), show=True)
                self._dps_overlay_live = True
            elif self._dps_overlay_live:
                self._plugin_link.send_dps(None, [], show=False)
                self._dps_overlay_live = False

    @staticmethod
    def _fmt_dps_num(v, decimals: int = 0) -> str:
        try:
            return f"{float(str(v).replace(',', '')):,.{decimals}f}"
        except (ValueError, TypeError):
            return str(v or "")

    @staticmethod
    def _fmt_dps_pct(v) -> str:
        try:
            return f"{float(str(v).replace(',', '')):.1f}"
        except (ValueError, TypeError):
            return ""

    @staticmethod
    def _fmt_maxhit(value) -> str:
        s = str(value or "")
        if "-" not in s:
            return s
        name, _, amount = s.rpartition("-")
        try:
            return f"{name} {int(amount):,}"
        except ValueError:
            return s

    def _fill_dps_row(self, table, r: int, name: str, job: str,
                      cells: "list[str]", right_from: int = 2) -> None:
        right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        for column, value in enumerate((name, job, *cells)):
            cell = table.item(r, column)
            new = cell is None
            if new:
                cell = QTableWidgetItem(value)
            elif cell.text() != value:
                cell.setText(value)
            alignment = right if column >= 2 and column >= right_from else 0
            if cell.textAlignment() != alignment:
                cell.setTextAlignment(alignment)
            if new:
                table.setItem(r, column, cell)

    def _populate_dps_table(self, table, snap) -> None:
        rows = sorted(snap["Combatant"].values(),
                      key=lambda c: c.get("encdps", 0.0), reverse=True)
        table.setRowCount(len(rows))
        for r, c in enumerate(rows):
            self._fill_dps_row(table, r, str(c.get("name", "")),
                               str(c.get("Job", "")),
                               [self._fmt_dps_num(c.get("encdps", 0.0)),
                                self._fmt_dps_pct(c.get("damage%", 0.0)),
                                self._fmt_dps_num(c.get("enchps", 0.0)),
                                self._fmt_dps_pct(c.get("crithit%", 0.0)),
                                self._fmt_dps_pct(c.get("DirectHitPct", 0.0)),
                                self._fmt_maxhit(c.get("maxhit", "")),
                                str(c.get("deaths", 0))])

    def _refresh_dps_history_list(self) -> None:
        lst = getattr(self, "_dps_history_list", None)
        if lst is None:
            return
        lst.blockSignals(True)
        lst.clear()
        for entry in self._dps_history:
            enc = (entry["snapshot"].get("Encounter") or {})
            lst.addItem(_("{title} ({dur})  party {dps}  {when}").format(
                title=enc.get("title", ""),
                dur=enc.get("duration", ""),
                dps=self._fmt_dps_num(enc.get("encdps", 0.0)),
                when=format_time(entry["when"])))
        if self._dps_selected_idx is not None:
            lst.setCurrentRow(self._dps_selected_idx)
        lst.blockSignals(False)

    def _on_dps_history_click(self, item) -> None:
        row = self._dps_history_list.row(item)
        if 0 <= row < len(self._dps_history):
            self._dps_selected_idx = row
            self._update_live_dps()

    def _on_dps_back_to_live(self) -> None:
        self._dps_selected_idx = None
        self._update_live_dps()

    def _on_meter_encounter_end(self, snapshot: dict) -> None:
        """Retain final encounter values and start any FFLogs lookup."""
        enc = snapshot.get("Encounter") or {}
        self._plugin_link.send_dps(
            {"t": enc["title"], "d": enc["duration"],
             "id": enc.get("pull_id", ""), "zone": enc.get("CurrentZoneName", ""),
             "hps": enc.get("enchps", 0), "participants": len(snapshot["Combatant"]),
             "dps": round(enc["encdps"], 1), "hasDamage": enc["has_damage"]},
            self._dps_meter.overlay_rows(snapshot, detailed=True), show=False)
        self._dps_overlay_live = False
        title = enc.get("title") or ""
        if title:
            self._fflogs_last_title = title
        self._write_dps_snapshot(snapshot)
        if not getattr(self, "_shutting_down_meter", False):
            self._maybe_fetch_fflogs(title)
        self._clear_callout_dedup()
        # Reset cooldowns because status effect IDs remain the same across pulls.
        for t in self._triggers:
            t._last_fired.clear()
        self._dps_history.insert(0, {"snapshot": snapshot,
                                     "when": time.time()})
        del self._dps_history[80:]
        self._dps_selected_idx = None
        self._refresh_dps_history_list()

    def _write_dps_snapshot(self, snapshot: dict) -> None:
        enc = snapshot.get("Encounter") or {}
        title = (enc.get("title") or "").strip() or "Unknown"
        try:
            # Use the recorded start time because this writer runs at encounter end.
            wall = enc.get("wall_start")
            if isinstance(wall, (int, float)) and math.isfinite(wall):
                stamp = datetime.fromtimestamp(wall).strftime("%Y-%m-%d_%H-%M-%S")
            else:
                stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            combatants = []
            for c in (snapshot.get("Combatant") or {}).values():
                if not isinstance(c, dict):
                    continue
                combatants.append({
                    "name": c.get("name", ""),
                    "job": c.get("Job", ""),
                    "dps": round(float(c.get("dps", 0.0)), 1),
                    "hps": round(float(c.get("enchps", 0.0)), 1),
                    "damage_pct": round(float(c.get("damage%", 0.0)), 1),
                    "damage": int(c.get("damage", 0)),
                    "encdps": round(float(c.get("encdps", 0.0)), 1),
                    "crit_pct": round(float(c.get("crithit%", 0.0)), 1),
                    "dh_pct": round(float(c.get("DirectHitPct", 0.0)), 1),
                    "cdh_pct": round(float(c.get("CritDirectHitPct", 0.0)), 1),
                    "maxhit": c.get("maxhit", ""),
                    "deaths": int(c.get("deaths", 0)),
                })
            combatants.sort(key=lambda x: x["encdps"], reverse=True)
            data = {
                "title": title,
                "zone": enc.get("CurrentZoneName", ""),
                "duration": enc.get("duration", ""),
                "encdps": round(float(enc.get("encdps", 0.0)), 1),
                "started": stamp,
                "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "combatants": combatants,
            }
        except (OSError, ValueError, TypeError) as exc:
            self._record_dps_save_error(exc)
            return
        # Track background writers so quitting can wait for pending saves.
        log_dir = str(self._dps_dir())

        def work() -> None:
            try:
                try:
                    dps_store.write_pull(log_dir, data)
                except PermissionError:
                    dps_store.write_pull(log_dir, data)
            except (OSError, ValueError, TypeError) as exc:
                self._record_dps_save_error(exc)

        self._dps_write_threads = [t for t in self._dps_write_threads if t.is_alive()]
        worker = threading.Thread(target=work, daemon=True)
        try:
            worker.start()
        except RuntimeError as exc:
            self._record_dps_save_error(exc)
            return
        self._dps_write_threads.append(worker)

    def _record_dps_save_error(self, error: Exception) -> None:
        self._dps_save_errors.append(str(error) or type(error).__name__)
        ac.log_drop("dps-snapshot", f"write failed: {error!r}")

    def _report_dps_save_errors(self) -> None:
        errors = getattr(self, "_dps_save_errors", None)
        if errors:
            message = _("Could not confirm that all DPS pulls were saved.\n{error}").format(error="\n".join(errors))
            errors.clear()
            ac.exit_warning(self, _("DPS"), message)

    def _fflogs_configured(self) -> bool:
        return bool(self._settings.get("fflogs_client_id")
                    and self._settings.get("fflogs_client_secret")
                    and self._settings.get("fflogs_server"))

    def _fflogs_context(self) -> tuple:
        name = self._settings.get("fflogs_name")
        char = ((name if isinstance(name, str) else "") or self._me_name or "").strip()
        return (char, self._settings.get("fflogs_server"),
                self._settings.get("fflogs_region", "NA"),
                self._settings.get("fflogs_client_id"), self._settings.get("fflogs_client_secret"))

    def _maybe_fetch_fflogs(self, title: str) -> None:
        self._fflogs_request_id = getattr(self, "_fflogs_request_id", 0) + 1
        request_id = self._fflogs_request_id
        lbl = getattr(self, "_fflogs_lbl", None)
        if lbl is None:
            return
        if not title or not self._fflogs_configured():
            lbl.setText(_("FFLogs: no data"))
            return
        self._fflogs_request_context = self._fflogs_context()
        char, server, region, cid, secret = self._fflogs_request_context
        if not char:
            lbl.setText(_("FFLogs: no data"))
            return
        lbl.setText(_("FFLogs: fetching…"))
        # Reuse the client for each credential pair to preserve its token cache.
        creds = (cid, secret)
        if getattr(self, "_fflogs_client_creds", None) != creds:
            self._fflogs_client = FflogsClient(cid, secret)
            self._fflogs_client_creds = creds
        client = self._fflogs_client

        def work() -> None:
            self._fflogs_signal.emit(
                request_id, client.fetch_best(char, server, region, title))

        try:
            threading.Thread(target=work, daemon=True).start()
        except RuntimeError as exc:
            lbl.setText(_("FFLogs: no data"))
            ac.log_drop("fflogs", f"could not start lookup: {exc}")

    def _on_fflogs_refresh(self) -> None:
        title = self._fflogs_last_title
        if not title:
            title = (self._dps_meter.snapshot().get("Encounter") or {}).get("title", "")
        self._maybe_fetch_fflogs(title)

    def _on_fflogs_result(self, request_id, res) -> None:
        if request_id != self._fflogs_request_id:
            return
        lbl = getattr(self, "_fflogs_lbl", None)
        if lbl is None:
            return
        context = getattr(self, "_fflogs_request_context", None)
        if context is not None and context != self._fflogs_context():
            lbl.setText(_("FFLogs: no data"))
            return
        if not isinstance(res, dict):
            lbl.setText(_("FFLogs: no data"))
            return
        amount = res.get("amount")
        percent = res.get("percent")
        has_amount = type(amount) in (int, float) and math.isfinite(amount) and amount > 0
        has_percent = type(percent) in (int, float) and math.isfinite(percent) and 0 <= percent <= 100
        if not has_amount and not has_percent:
            lbl.setText(_("FFLogs: no data"))
            return
        if not has_amount:
            lbl.setText(_("FFLogs best: {percent}%").format(percent=f"{percent:.0f}"))
            return
        best = f"{amount / 1000:.1f}k" if amount >= 1000 else f"{amount:,.0f}"
        text = _("FFLogs best: {best} rDPS").format(best=best)
        if has_percent:
            text += f" ({percent:.0f}%)"
        lbl.setText(text)

    def _build_fflogs_settings(self, layout) -> None:
        self._settings_header(layout, _("FFLogs"))
        row = QHBoxLayout()
        iinact_btn = QPushButton(_("IINACT Logs"))
        iinact_btn.setMaximumWidth(130)
        iinact_btn.clicked.connect(self._open_iinact_logs)
        row.addWidget(iinact_btn)
        iinact_note = QLabel(
            _("Folder with the raw log files an FFLogs uploader takes"))
        iinact_note.setWordWrap(True)
        iinact_note.setStyleSheet("color:#8f8f9a;")
        row.addWidget(iinact_note)
        row.addStretch(1)
        layout.addLayout(row)

        cmp_note = QLabel(
            _("Show your FFLogs best next to the meter after a fight. Needs a "
              "personal API client from your fflogs.com profile page."))
        cmp_note.setWordWrap(True)
        cmp_note.setStyleSheet("color:#8f8f9a;")
        layout.addWidget(cmp_note)

        id_row = QHBoxLayout()
        id_row.addWidget(QLabel(_("Client ID:")))
        cid = self._settings.get("fflogs_client_id")
        self._fflogs_id_edit = QLineEdit(cid if isinstance(cid, str) else "")
        self._fflogs_id_edit.editingFinished.connect(self._on_fflogs_credentials_changed)
        id_row.addWidget(self._fflogs_id_edit, stretch=1)
        id_row.addWidget(QLabel(_("Client secret:")))
        secret = self._settings.get("fflogs_client_secret")
        self._fflogs_secret_edit = QLineEdit(secret if isinstance(secret, str) else "")
        self._fflogs_secret_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._fflogs_secret_edit.editingFinished.connect(self._on_fflogs_credentials_changed)
        id_row.addWidget(self._fflogs_secret_edit, stretch=1)
        layout.addLayout(id_row)

        srv_row = QHBoxLayout()
        srv_row.addWidget(QLabel(_("Server:")))
        server = self._settings.get("fflogs_server")
        self._fflogs_server_edit = QLineEdit(server if isinstance(server, str) else "")
        self._fflogs_server_edit.setPlaceholderText(_("lowercase slug, e.g. tonberry"))
        self._fflogs_server_edit.setMaximumWidth(200)
        self._fflogs_server_edit.editingFinished.connect(self._on_fflogs_credentials_changed)
        srv_row.addWidget(self._fflogs_server_edit)
        srv_row.addWidget(QLabel(_("Region:")))
        region = self._settings.get("fflogs_region")
        self._fflogs_region_edit = QLineEdit(region if isinstance(region, str) else "")
        self._fflogs_region_edit.setPlaceholderText("NA")
        self._fflogs_region_edit.setMaximumWidth(60)
        self._fflogs_region_edit.editingFinished.connect(self._on_fflogs_credentials_changed)
        srv_row.addWidget(self._fflogs_region_edit)
        srv_row.addStretch(1)
        layout.addLayout(srv_row)

    def _on_fflogs_credentials_changed(self) -> None:
        if (getattr(self, "_exit_teardown_started", False)
                or getattr(self, "_windows_handoff_committed", False)
                or getattr(self, "_triggevent_stopping", False)):
            return
        region_raw = self._fflogs_region_edit.text().strip()
        region = region_raw.upper()
        if region != region_raw:
            self._fflogs_region_edit.setText(region)
        vals = {"fflogs_client_id": self._fflogs_id_edit.text().strip(),
                "fflogs_client_secret": self._fflogs_secret_edit.text().strip(),
                "fflogs_server": self._fflogs_server_edit.text().strip(),
                "fflogs_region": region}
        changed = False
        for key, val in vals.items():
            if val:
                if self._settings.get(key) != val:
                    self._settings[key] = val
                    changed = True
            elif key in self._settings:
                del self._settings[key]
                changed = True
        if not changed:
            return
        self._fflogs_request_id = getattr(self, "_fflogs_request_id", 0) + 1
        if getattr(self, "_fflogs_lbl", None) is not None:
            self._fflogs_lbl.clear()
        self._save_settings()
        self._update_fflogs_visibility()

    def _finalize_live_encounter(self, timeout: float = 5.0, *,
                                 finish_activity: bool = True,
                                 close_activity: bool = True) -> bool:
        if finish_activity:
            if close_activity:
                finish_activity_fn = getattr(self, "_finish_activity", None)
                if finish_activity_fn is not None:
                    finish_activity_fn()
            else:
                prog_tab = getattr(self, "_prog_tab", None)
                if prog_tab is not None:
                    prog_tab.flush(retry_pending=False)
                sessions = getattr(self, "_prog_sessions", None)
                if sessions is not None:
                    sessions.end(self._dps_meter.full_snapshot(), "program-closed")
        if self._dps_meter.current is not None:
            self._shutting_down_meter = True
            try:
                self._dps_meter.finalize("program-closed")
            finally:
                self._shutting_down_meter = False
        return self._wait_for_dps_writes(timeout)

    def _wait_for_dps_writes(self, timeout: float = 0.0) -> bool:
        # Use one deadline for all writers to bound quit time.
        deadline = time.monotonic() + timeout
        for worker in self._dps_write_threads:
            worker.join(timeout=max(0.0, deadline - time.monotonic()))
        self._dps_write_threads = [t for t in self._dps_write_threads if t.is_alive()]
        return not self._dps_write_threads
