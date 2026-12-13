import math
import re
import time
from functools import lru_cache

from PyQt6.QtCore import Qt, pyqtSlot
from PyQt6.QtGui import QBrush, QColor, QTextCharFormat, QTextCursor
from PyQt6.QtWidgets import QMenu

from nyaatriggers.trigger_engine import Trigger, compile_user_regex, cooldown_source_id, _safe_search
from nyaatriggers.game_locale import game_text, localized_metadata, unique_zone_name
from nyaatriggers.locale_util import _
from nyaatriggers.sequential import SequentialRunner
from nyaatriggers.status_timer import StatusTimerRunner
from nyaatriggers.tts import interrupt as tts_interrupt
from nyaatriggers.telesto_client import _actor_int
from nyaatriggers.dps_meter import METER_LOG_TYPES
from nyaatriggers.timeline_engine import SYNC_LOG_TYPES, SYNC_MAX_FIELD_COUNT, TimelineEngine

from nyaatriggers import app_common as ac
from nyaatriggers.app_common import (
    _ABILITY_TYPES, _AbilityData, _DISPATCH_BUDGET_S, _bare_fight_tag, _hex_id, _prefill_name_tts, canonical_zone_name,
)


def _zone_display_name(raw: str, canonical: str) -> str:
    name = game_text(canonical)
    return name if name != canonical else game_text(raw)


def _matches_ability_filter(entry: dict, text: str) -> bool:
    return not text or text in entry["line"].lower() or text in entry["ability_name"].lower()


@lru_cache(maxsize=4096)
def _zone_pattern_matches(pattern: str, aliases: tuple[str, ...]) -> bool:
    rx = compile_user_regex(pattern, re.IGNORECASE)
    return rx is not None and any(_safe_search(rx, zone) for zone in aliases if zone)


class InstanceTabMixin:
    def _clear_player(self, actor_id: str, name: str = "", force: bool = False, *, delivery=None) -> bool:
        tc = self._telesto_client
        if tc is None:
            return False
        options = {"delivery": delivery} if delivery is not None else {}
        if (delivery is not None and delivery.target == "<me>") or self._is_me_actor(actor_id, name):
            return tc.clear_self(force=force, **options)
        return tc.clear_actor(actor_id, force=force, **options)

    def _note_actor_job(self, aid: int, job: int) -> None:
        if len(self._actor_jobs) > 1024:
            self._actor_jobs.clear()
        self._actor_jobs[aid] = job

    def _on_ws_zone_changed(self, zone_id: int, zone_name: str) -> None:
        """Apply partial zone metadata and forward the resolved state to Triggernometry."""
        if zone_id or zone_name:
            previous_id = self._current_zone_id
            previous_name = getattr(self, "_current_zone", "")
            if getattr(self, "_awaiting_zone_metadata", False) and (zone_name or zone_id != previous_id):
                previous_id, previous_name = 0, ""
            zone_id, zone_name = ac.resolve_zone_metadata(previous_id, previous_name, zone_id, zone_name)
            self._apply_zone(zone_name, zone_id)
        bridge = getattr(self, "_triggernometry", None)
        if bridge is not None:
            bridge.feed_zone(zone_id, zone_name)

    @pyqtSlot(bool, str)
    def _on_status_changed(self, connected: bool, msg: str) -> None:
        self._connected = connected   # Connection state is independent of translated button text.
        self._status_lbl.setText(f"● {_(msg)}")
        if connected:
            self._status_lbl.setStyleSheet("color:#a6e3a1; font-weight:bold;")
            self._conn_btn.setText(_("Disconnect"))
            self._zone_lbl.setText(self._zone_banner_text())
            # Reconnect must restore the plugin schedule cleared on feed loss.
            self._push_timeline_to_plugin()
            if getattr(self, "_umad_chain_enabled", False):
                self._ws.request_combatants_once()
        else:
            if not getattr(self, "_cactbot_mode", False):
                tts_interrupt()
            self._awaiting_zone_metadata = True
            self._pending_timeline_events = []
            self._in_game_combat = False
            self._current_fight_tag = ""
            self._me_id = ""
            self._status_lbl.setStyleSheet("color:#f38ba8; font-weight:bold;")
            self._conn_btn.setText(_("Connect"))
            self._zone_lbl.setText(self._zone_banner_text())
            # Cancel warnings whose loss or wipe events can no longer arrive.
            self._clear_status_timers()
            self._clear_seq_runners()
            self._clear_callout_dedup()
            # Empty pulls have no meter callback to clear their cooldowns.
            for trigger in getattr(self, "_triggers", ()):
                trigger._last_fired.clear()
            self._clear_actor_state()
            meter = getattr(self, "_dps_meter", None)
            if meter is not None:
                # Reset combat edges so reconnect can start another encounter.
                meter.feed_lost()
            # Finalize before clearing so its last frame cannot restore disconnected DPS.
            self._plugin_link.send_clear()

    def _set_zone_aliases(self, zone: str, zone_id: int) -> None:
        canon = canonical_zone_name(zone_id) if zone_id else unique_zone_name(ac._zone_names(), zone)
        self._match_zone = canon or zone
        self._zone_aliases = tuple(dict.fromkeys(name for name in (zone, canon) if name))

    def _zone_banner_text(self) -> str:
        """Show the localized zone and its English alias when available."""
        if not self._connected:
            return _("◉  No instance")
        if not self._awaiting_zone_metadata and self._current_zone:
            zone = _zone_display_name(self._current_zone, self._match_zone)
            label = f"◉  {zone}"
            if self._match_zone and self._match_zone != zone:
                label += f"   ·   {self._match_zone}"
            return label
        return _("◉  Instance unknown (connected mid-duty) - callouts are not zone-filtered")

    def _zone_matches(self, rx) -> bool:
        return any(_safe_search(rx, z) for z in self._zone_aliases if z)

    def _trigger_zone_matches(self, trigger: Trigger) -> bool:
        if (not trigger.zone_regex or not self._zone_aliases
                or getattr(self, "_awaiting_zone_metadata", False)):
            return True
        return _zone_pattern_matches(trigger.zone_regex, tuple(self._zone_aliases))

    def _apply_zone(self, zone: str, zone_id: int = 0, *, raw_zone: bool = False) -> None:
        """Reset on raw zone boundaries while preserving repeated zone metadata.
        """
        track_zone = getattr(self, "_track_activity_zone", None)
        if track_zone is not None:
            track_zone(zone, zone_id)
        prev_zone_id = self._current_zone_id
        changed = ac.zone_identity_changed(prev_zone_id, self._current_zone, zone_id, zone)
        # Feed loss already cleared old work before this metadata arrived.
        first_metadata = getattr(self, "_awaiting_zone_metadata", False)
        if raw_zone or (changed and not first_metadata):
            self._pending_timeline_events = []
        self._awaiting_zone_metadata = False
        if first_metadata and not raw_zone:
            self._current_zone = ""
            self._current_zone_id = 0
        if zone_id:
            self._current_zone_id = zone_id
        meter = getattr(self, "_dps_meter", None)
        if meter is not None:
            meter.set_zone_metadata(zone, zone_changed=changed and not raw_zone and not first_metadata)
        if raw_zone:
            self._plugin_link.send_clear()
        if not raw_zone and (first_metadata or not changed):
            # Names and IDs can arrive separately or correct earlier metadata.
            updated = bool(zone and zone != self._current_zone)
            if zone:
                self._current_zone = zone
            self._set_zone_aliases(self._current_zone, self._current_zone_id)
            if first_metadata or updated or self._current_zone_id != prev_zone_id:
                self._zone_lbl.setText(self._zone_banner_text())
                self._redetect_zone_fight()
            if first_metadata:
                self._push_timeline_to_plugin()
            if first_metadata and changed and self._mute_until_zone:
                self._mute_btn.setChecked(False)
            if getattr(self, "_pending_timeline_events", None):
                self._resume_timeline_events()
            return
        self._current_zone = zone
        if not zone_id:
            self._current_zone_id = 0
        self._set_zone_aliases(zone, zone_id)
        if not raw_zone:
            self._plugin_link.send_clear()
        if not getattr(self, "_cactbot_mode", False):
            tts_interrupt()
        self._clear_status_timers()
        self._clear_seq_runners()
        self._clear_callout_dedup()
        for trigger in getattr(self, "_triggers", ()):
            trigger._last_fired.clear()
        self._clear_actor_state()
        if self._umad_chain_enabled:
            self._ws.request_combatants_once()
        self._current_fight_tag, _unused = self._fight_tag_for_zone(self._match_zone)
        self._zone_lbl.setText(self._zone_banner_text())
        self._append_zone_to_ability_log(self._current_zone)
        reset = getattr(getattr(self, "_timeline", None), "reset", None)
        if callable(reset):
            reset()
        self._load_timeline_for_zone(self._match_zone)
        self._refresh_telesto_party()
        if self._mute_until_zone:
            self._mute_btn.setChecked(False)

    def _clear_actor_state(self) -> None:
        """Loss events cannot arrive for actors from the previous zone."""
        client = getattr(self, "_telesto_client", None)
        if client is not None:
            client.cancel_pending(clear_party=True)
        self._actor_jobs.clear()
        self._umad_actor_names.clear()
        self._umad_chain_reset()
        if hasattr(self, "_umad_accretion_reset"):
            self._umad_accretion_reset()
        self._umad_gaze_reset()
        if hasattr(self, "_umad_grand_cross_reset"):
            self._umad_grand_cross_reset()
        self._automark_pairs.reset()
        self._automark_pending.clear()
        self._automark_active.clear()
        getattr(self, "_automark_owners", {}).clear()
        getattr(self, "_automark_deliveries", {}).clear()
        getattr(self, "_automark_cleanup", set()).clear()
        self._automark_cooldowns = {}

    @pyqtSlot(bool, bool)
    def _on_in_combat(self, act: bool, game: bool) -> None:
        was = self._in_game_combat
        self._in_game_combat = game
        fields = ["260", "", "1" if act else "0", "1" if game else "0"]
        waiting = getattr(self, "_awaiting_zone_metadata", False)
        if waiting or not game:
            self._queue_timeline_event(fields)
        track_combat = getattr(self, "_track_combat", None)
        if track_combat is not None:
            track_combat(act, game, was_in_game=was)
        try:
            self._dps_meter.set_in_combat(act, game)
        except Exception as exc:  # noqa: BLE001
            ac.log_drop("dps-meter", f"in-combat {exc!r}")
        finish_activity = getattr(self, "_finish_activity_event", None)
        if finish_activity is not None:
            try:
                finish_activity()
            except Exception as exc:
                ac.log_drop("session-tracking", f"{exc!r}")
        # Synthetic combat state starts timelines for targets that never cast.
        if (not getattr(self, "_awaiting_zone_metadata", False)
                and (getattr(self, "_cactbot_mode", False)
                     or (getattr(self, "_local_enabled", True)
                         and getattr(self, "_global_local_on_flag", True)))):
            # Zone resolution may have been delayed until combat start.
            if game and not was and not self._timeline.has_schedule():
                self._load_timeline_for_zone(self._match_zone)
            is_active = getattr(self._timeline, "is_active", None)
            was_active = bool(is_active()) if callable(is_active) else False
            self._timeline.process_line(fields)
            combat_end_reset = was and not game and self._timeline_reset_on_combat_end
            if was_active and not is_active() and not combat_end_reset:
                self._pending_timeline_events = []
                self._plugin_link.send_clear(keep_dps=True)
                self._push_timeline_to_plugin()
            if not waiting and not self._timeline.has_schedule():
                self._queue_timeline_event(fields)
        # Only opted-in timelines reset on combat exit. Intermissions must preserve the clock.
        if was and not game and self._timeline_reset_on_combat_end:
            self._timeline.reset()
            self._plugin_link.send_clear(keep_dps=True)
            self._push_timeline_to_plugin()

        if not game and getattr(self, "_triggernometry_reload_pending", False):
            self._apply_pending_triggernometry_packs()
        elif (was and not game and getattr(self, "_triggernometry_mode", False)
              and not getattr(self, "_triggernometry_retry_stopped", False)
              and self._triggernometry is not None and self._triggernometry.telesto_restart_pending()):
            self._set_triggernometry_enabled(False)
            self._set_triggernometry_enabled(True)

    @pyqtSlot(str)
    def _on_log_line(self, raw: str) -> None:
        fields = raw.split("|")
        # Capture the full feed before filtering, regardless of trigger mode.
        self._raw_capture.append(raw)
        try:
            self._dispatch_log_line(fields, raw)
        except Exception as exc:  # noqa: BLE001
            ac.log_drop("dispatch", f"{exc!r} on {raw[:140]!r}")

    def _dispatch_log_line(self, fields: list[str], raw: str) -> None:
        log_type = fields[0]
        if log_type == "01" and self._dps_meter.is_repeated_raw_zone(raw):
            return
        begin_activity = getattr(self, "_begin_activity_event", None)
        event_time = begin_activity() if begin_activity is not None else None

        if log_type in METER_LOG_TYPES:
            try:
                if event_time is None:
                    self._dps_meter.process(fields, raw)
                else:
                    self._dps_meter.process(fields, raw, now=event_time)
            except Exception as exc:  # noqa: BLE001
                ac.log_drop("dps-meter", f"{exc!r} on {raw[:140]!r}")

        track_activity = getattr(self, "_track_activity_line", None)
        if track_activity is not None:
            try:
                track_activity(fields)
            except Exception as exc:
                ac.log_drop("session-tracking", f"{exc!r}")

        if log_type == "03" and len(fields) > 4 and fields[2][:2] == "10":
            try:
                job = int(fields[4], 16)
            except ValueError:
                job = 0
            aid = _actor_int(fields[2]) if job else None
            if aid is not None:
                self._note_actor_job(aid, job)

        if log_type == "02" and len(fields) > 3:
            self._me_id = fields[2].strip()
            name = fields[3].strip()
            if name and name != self._me_name:
                self._set_me_name(name)

        if fields[0] == "01" and len(fields) > 3:
            self._apply_zone(fields[3], _hex_id(fields[2]), raw_zone=True)

        # Every refresh replaces the duration, even if it no longer matches the trigger.
        if fields[0] in ("26", "30"):
            self._cancel_status_timers_for_status(fields)
        elif (fields[0] == "33" and len(fields) > 3
              and fields[3].upper() == "4000000F"):
            if not getattr(self, "_cactbot_mode", False):
                tts_interrupt()
            self._pending_timeline_events = []
            # ActorControl stores the wipe command at field 3, before data0.
            self._clear_status_timers()
            self._clear_callout_dedup()
            # Empty pulls do not reach the meter's encounter end callback.
            for trigger in self._triggers:
                trigger._last_fired.clear()
            self._plugin_link.send_clear(keep_dps=True)
            self._push_timeline_to_plugin()
            self._clear_seq_runners()
            client = getattr(self, "_telesto_client", None)
            if client is not None:
                client.cancel_pending()
            self._umad_chain_reset(clear_marks=True)
            if hasattr(self, "_umad_accretion_reset"):
                self._umad_accretion_reset(clear_marks=True)
            self._umad_gaze_reset(clear_marks=True)
            if hasattr(self, "_umad_grand_cross_reset"):
                self._umad_grand_cross_reset(clear_marks=True)
            tracked = set()
            for actor, claims in getattr(self, "_automark_deliveries", {}).items():
                for claim in claims:
                    delivery = claim.delivery
                    tracked.add("me" if delivery.target == "<me>" else actor)
                    if delivery.pending or delivery.current:
                        claim.clear_requested = True
                        self._clear_player(actor, delivery=delivery)
            for key in dict.fromkeys([*self._automark_active,
                                      *sorted(getattr(self, "_automark_cleanup", ()))]):
                if key in tracked:
                    continue
                if key == "me":
                    client.clear_self()
                else:
                    self._clear_player(key)
            self._automark_pairs.reset()
            self._automark_pending.clear()
            self._automark_active.clear()
            getattr(self, "_automark_owners", {}).clear()
            getattr(self, "_automark_cleanup", set()).clear()
            getattr(self, "_automark_cooldowns", {}).clear()

        # Keep status state for enabling midfight.
        if fields[0] in ("26", "30") and len(fields) > 8 and fields[7].startswith("10"):
            _eff_n = self._norm_hex(fields[2])
            if _eff_n in self._automark_pairs.tracked:
                if fields[0] == "26":
                    self._automark_pairs.on_gain(_eff_n, fields[7], time.monotonic(), fields[4])
                else:
                    self._automark_pairs.on_loss(_eff_n, fields[7])

        # Callout mode must not gate marker cleanup.
        if (self._automark_rules and fields[0] in ("26", "30")
                and self._settings.get("telesto_enabled")):
            if fields[0] == "26":
                self._match_automark_rules(fields)
            else:
                self._match_automark_unmark(fields)

        # Automarker failures must not skip local triggers.
        if fields[0] in ("26", "30"):
            try:
                self._umad_chain_line(fields)
                if hasattr(self, "_umad_accretion_line"):
                    self._umad_accretion_line(fields)
                self._umad_gaze_line(fields)
                self._umad_grand_cross_line(fields)
            except Exception as exc:  # noqa: BLE001
                ac.log_drop("umad", f"{exc!r} on {raw[:140]!r}")
        elif fields[0] == "20":
            try:
                self._umad_gaze_cast(fields)
            except Exception as exc:  # noqa: BLE001
                ac.log_drop("umad", f"{exc!r} on {raw[:140]!r}")

        if (getattr(self, "_awaiting_zone_metadata", False)
                or getattr(self, "_pending_timeline_events", None)
                or ((getattr(self, "_cactbot_mode", False)
                     or (self._local_enabled and getattr(self, "_global_local_on_flag", True)))
                    and not self._timeline.has_schedule())):
            self._queue_timeline_event(fields)
        is_wipe = (fields[0] == "33" and len(fields) > 3
                   and fields[3].upper() == "4000000F")
        if (not getattr(self, "_awaiting_zone_metadata", False)
                and (getattr(self, "_cactbot_mode", False)
                     or (self._local_enabled
                         and getattr(self, "_global_local_on_flag", True)))):
            is_active = getattr(self._timeline, "is_active", None)
            was_active = bool(is_active()) if callable(is_active) else False
            self._timeline.process_line(fields)
            if was_active and not is_active() and not is_wipe:
                self._pending_timeline_events = []
                self._plugin_link.send_clear(keep_dps=True)
                self._push_timeline_to_plugin()
        if self._local_enabled:
            for runner in list(self._seq_runners):
                runner.try_advance(fields)

            deadline = time.monotonic() + _DISPATCH_BUDGET_S
            for t in self._triggers:
                if not t.enabled or not t.accepts_event(fields):
                    continue
                if time.monotonic() > deadline:
                    ac.log_drop("dispatch-budget",
                             f"trigger loop exceeded {_DISPATCH_BUDGET_S:g}s; "
                             f"remaining triggers skipped on {raw[:140]!r}")
                    break
                if not self._trigger_zone_matches(t):
                    continue

                key = t.cooldown_key(cooldown_source_id(fields))
                if (t.delay_s > 0 and not t.sequence
                        and any(r.trigger is t and r.cooldown_key == key
                                for r in self._seq_runners)):
                    # Ignore pending repeats before matching consumes their cooldown.
                    continue

                m = t.matches(fields, me=self._me_name, me_id=getattr(self, "_me_id", ""))
                if m is None:
                    continue

                if t.sequence or t.delay_s > 0:
                    if t.sequence:
                        for runner in list(self._seq_runners):
                            if runner.trigger is t:
                                self._drop_seq_runner(runner)
                    runner = SequentialRunner(
                        t, m,
                        on_complete=self._on_seq_complete,
                        on_expire=self._on_seq_expire,
                        parent=self,
                        cooldown_key=key,
                        start_fields=fields,
                    )
                    self._seq_runners.append(runner)
                elif t.expiry_warn_s > 0 and fields[0] == "26":
                    # Use the incoming type for status timers when log types have alternatives.
                    self._arm_status_timer(t, m, fields)
                elif t.expiry_warn_s > 0:
                    # Loss lines already cancelled the warning and must not speak it.
                    pass
                else:
                    self._fire(t, m)

        self._append_ability_line(fields)

    @staticmethod
    def _status_keys(fields: list[str]) -> tuple[str, str, str]:
        eff = fields[2].upper() if len(fields) > 2 else ""
        src = fields[5].upper() if len(fields) > 5 else ""
        tgt = fields[7].upper() if len(fields) > 7 else ""
        return eff, src, tgt

    def _drop_status_timer(self, runner: StatusTimerRunner) -> None:
        runner.cancel()
        if runner in self._status_timers:
            self._status_timers.remove(runner)
        runner.deleteLater()

    def _arm_status_timer(self, t: Trigger, captured: dict, fields: list[str]) -> None:
        try:
            duration = float(fields[4]) if len(fields) > 4 else 0.0
        except ValueError:
            return
        eff, src, tgt = self._status_keys(fields)
        key = (t.id, eff, src, tgt)
        # Cancel the old timer even when a refresh needs no new warning.
        for r in list(self._status_timers):
            if r.key == key:
                self._drop_status_timer(r)
        # Invalid or already expiring durations must not speak immediately.
        if not math.isfinite(duration) or duration <= 0 or duration <= t.expiry_warn_s:
            return
        delay_ms = min((duration - t.expiry_warn_s) * 1000.0, float(2**31 - 1))
        runner = StatusTimerRunner(t, captured, eff, src, tgt, delay_ms,
                                   on_complete=self._on_status_timer, parent=self)
        self._status_timers.append(runner)

    def _on_status_timer(self, runner: StatusTimerRunner, captured: dict) -> None:
        t = runner.trigger
        self._drop_status_timer(runner)
        # Recheck mode and identity so stale triggers cannot speak.
        if (not self._local_enabled or not t.enabled
                or not any(x is t for x in self._triggers)
                or not self._trigger_zone_matches(t)):
            return
        # Apply cooldown on firing. Gains bypass it to rearm refreshed timers.
        if t.cooldown_s > 0:
            now = time.monotonic()
            cooldown_key = t.cooldown_key(runner.effect_id)
            last_fired = t._last_fired.get(cooldown_key)
            if last_fired is not None and now - last_fired < t.cooldown_s:
                return
            t._last_fired[cooldown_key] = now
        self._fire(t, captured)

    def _cancel_status_timers_for_status(self, fields: list[str]) -> None:
        eff, src, tgt = self._status_keys(fields)
        for r in list(self._status_timers):
            if r.matches_loss(eff, src, tgt):
                self._drop_status_timer(r)

    def _clear_status_timers(self) -> None:
        for r in list(self._status_timers):
            self._drop_status_timer(r)

    def _ability_line_visible(self, entry: dict) -> bool:
        if entry.get("is_zone"):
            return True
        log_type  = entry["log_type"]
        is_player = entry["is_player"]
        if is_player and not self._cb_players.isChecked():
            return False
        if not is_player and not self._cb_enemies.isChecked():
            return False
        if log_type == "20" and not self._cb_casts.isChecked():
            return False
        if log_type in ("21", "22") and not self._cb_abilities.isChecked():
            return False
        if log_type == "23" and not self._cb_cancels.isChecked():
            return False
        if log_type == "26" and not self._cb_statuses.isChecked():
            return False
        return True

    def _refilter_ability_log(self) -> None:
        ftext = self._ability_filter_edit.text().strip().lower()
        self._ability_log.clear()
        for entry in self._ability_buffer:
            if entry.get("is_zone"):
                self._write_zone_line(entry["line"])
            elif self._ability_line_visible(entry):
                if _matches_ability_filter(entry, ftext):
                    self._write_ability_line(
                        entry["line"], entry["color"],
                        entry["log_type"], entry["ability_name"],
                        entry.get("ability_id", ""),
                        entry.get("source", ""), entry.get("target", ""),
                    )

    def _fight_tag_for_zone(self, zone: str) -> tuple[str, str]:
        """Resolve the fight and zone pattern, escaping unknown zone names."""
        if not zone:
            return "", ""
        aliases = (zone,)
        if zone == getattr(self, "_match_zone", ""):
            aliases = getattr(self, "_zone_aliases", ()) or aliases
        seen: dict[str, str] = {}
        for t in self._triggers:
            if t.fight and t.zone_regex and t.fight not in seen:
                seen[t.fight] = t.zone_regex
        for fight, zrx in seen.items():
            if _zone_pattern_matches(zrx, tuple(aliases)):
                return fight, zrx
        return "", re.escape(zone)

    def _poll_zone_and_triggers(self) -> None:
        self._maybe_reload_triggers()
        self._redetect_zone_fight()

    def _queue_timeline_event(self, fields: list[str]) -> None:
        if fields[0] not in SYNC_LOG_TYPES:
            return
        if (fields[0] == "260" and len(fields) > 3 and fields[3] == "0"
                and (getattr(self, "_awaiting_zone_metadata", False)
                     or getattr(self, "_timeline_reset_on_combat_end", False))):
            self._pending_timeline_events = []
            return
        if not hasattr(self, "_pending_timeline_events"):
            self._pending_timeline_events = []
        pending = self._pending_timeline_events
        if not pending and not TimelineEngine._is_combat_start(fields):
            return
        fields = fields[:SYNC_MAX_FIELD_COUNT]
        if sum(len(value) for value in fields) > 16384:
            return
        if len(pending) >= 1024:
            # Keep the observed start when trimming sync history.
            del pending[1]
        pending.append((time.monotonic(), fields))

    def _redetect_zone_fight(self) -> None:
        if getattr(self, "_awaiting_zone_metadata", False):
            self._current_fight_tag = ""
            return
        # Keep the local fight tag separate from the cactbot timeline cache tag.
        self._current_fight_tag = (self._fight_tag_for_zone(self._match_zone)[0]
                                   if self._match_zone else "")
        fight = self._timeline_fight_tag(self._match_zone)
        if self._cactbot_mode and fight:
            retry = fight == getattr(self, "_cactbot_timeline_retry", "")
            # A late zone ID can select the index tag for an already active local fight.
            promotes_fallback = (self._timeline_fight and fight != self._timeline_fight
                                 and self._timeline_fight == _bare_fight_tag(self._current_fight_tag))
            if retry or (promotes_fallback and self._timeline.is_active()):
                self._load_timeline_for_zone(self._match_zone, preserve_time=True)
                return
        if fight != self._timeline_fight:
            self._load_timeline_for_zone(self._match_zone)

    def _append_zone_to_ability_log(self, zone_name: str) -> None:
        name = _zone_display_name(zone_name, self._match_zone) if zone_name else _("(No zone)")
        line = f"── {name} ──"
        entry: dict = {"is_zone": True, "line": line}
        self._ability_buffer.append(entry)
        self._write_zone_line(line)

    def _write_zone_line(self, line: str) -> None:
        cursor = self._ability_log.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if cursor.position() > 0:
            cursor.insertBlock()
        fmt = QTextCharFormat()
        fmt.setForeground(QBrush(QColor("#cba6f7")))
        cursor.setCharFormat(fmt)
        cursor.insertText(line)
        self._ability_log.setTextCursor(cursor)
        self._ability_log.ensureCursorVisible()

    def _append_ability_line(self, fields: list[str]) -> None:
        if not fields or (fields[0] not in _ABILITY_TYPES and fields[0] != "26"):
            return

        if fields[0] == "26":
            if len(fields) < 9:
                return
            ts        = fields[1][11:19] if len(fields[1]) >= 19 else "??:??:??"
            status_id = fields[2]
            status    = fields[3]
            src       = fields[6]
            tgt       = fields[8]
            is_player = fields[5].startswith("10")
            try:
                dur = "  " + _("({seconds:.1f}s)").format(seconds=float(fields[4]))
            except (ValueError, IndexError):
                dur = ""
            display = localized_metadata("Status", _hex_id(status_id), {"name": status})["name"]
            summary = _("{source}  applies  {status}  to {target}{duration}").format(
                source=src, status=display, target=tgt, duration=dur)
            line = f"{ts}  {summary}  [{status_id}]"
            color = "#a8d8a8" if is_player else "#f4a261"
            entry = {"log_type": "26", "is_player": is_player,
                     "line": line, "color": color, "ability_name": status,
                     "ability_id": status_id, "source": src, "target": tgt}
            self._ability_buffer.append(entry)
            if self._ability_line_visible(entry):
                ftext = self._ability_filter_edit.text().strip().lower()
                if _matches_ability_filter(entry, ftext):
                    self._write_ability_line(line, color, "26", status, status_id, src, tgt)
            return

        if len(fields) < 6:
            return

        log_type   = fields[0]
        is_player  = fields[2].startswith("10")
        ts         = fields[1][11:19] if len(fields[1]) >= 19 else "??:??:??"
        src        = fields[3]
        ability_id = fields[4] if len(fields) > 4 else ""
        ident      = _hex_id(ability_id)
        ability    = ac._display_ability_name(fields[5], ident)
        display    = localized_metadata("Action", ident, {"name": ability})["name"]

        if log_type == "20":
            raw_ct = fields[8] if len(fields) > 8 else ""
            try:
                ct = " " + _("({seconds:.1f}s)").format(seconds=float(raw_ct))
            except (ValueError, IndexError):
                ct = ""
            summary = _("{source}  begins casting  {ability}{duration}").format(
                source=src, ability=display, duration=ct)
        elif log_type in ("21", "22"):
            target = fields[7] if len(fields) > 7 else ""
            aoe = "  " + _("(AOE)") if log_type == "22" else ""
            if target and target != src:
                summary = _("{source}  uses  {ability}  on {target}{aoe}").format(
                    source=src, ability=display, target=target, aoe=aoe)
            else:
                summary = _("{source}  uses  {ability}{aoe}").format(
                    source=src, ability=display, aoe=aoe)
        else:
            summary = _("{source}  cancels  {ability}").format(source=src, ability=display)
        line = f"{ts}  {summary}  [{ability_id}]"

        # Prefill from the ability target on lines 21 and 22.
        target_name = fields[7].strip() if (log_type in ("21", "22") and len(fields) > 7) else ""
        color = "#a8d8a8" if is_player else "#f4a261"
        entry = {"log_type": log_type, "is_player": is_player,
                 "line": line, "color": color, "ability_name": ability, "ability_id": ability_id,
                 "source": src, "target": target_name}

        self._ability_buffer.append(entry)

        if self._ability_line_visible(entry):
            ftext = self._ability_filter_edit.text().strip().lower()
            if _matches_ability_filter(entry, ftext):
                self._write_ability_line(line, color, log_type, ability, ability_id, src, target_name)

    def _on_ability_context_menu(self, pos) -> None:
        cursor = self._ability_log.cursorForPosition(pos)
        block  = cursor.block()
        data   = block.userData()
        if not isinstance(data, _AbilityData):
            return

        sel = self._ability_log.textCursor()
        sel.setPosition(block.position())
        sel.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
        self._ability_log.setTextCursor(sel)

        menu   = QMenu(self._ability_log)
        action = menu.addAction(_("Create Trigger from this"))
        chosen = menu.exec(self._ability_log.viewport().mapToGlobal(pos))

        if chosen is action:
            fight, zone_rx = self._fight_tag_for_zone(self._match_zone)
            name, tts = _prefill_name_tts(data.ability_name, data.source, data.target,
                                          me=self._me_name)
            pre = Trigger(
                log_type=data.log_type,
                ability_id=data.ability_id,
                name=name,
                tts_text=tts,
                fight=fight,
                zone_regex=zone_rx,
            )
            self._create_trigger_from_prefill(pre)
