"""Bounded diagnostic combatant checkpoints, separate from live recovery seeds."""

from collections import OrderedDict
from copy import copy
import json

from nyaatriggers.combatant_responses import (
    CombatantResponses, _actor_id, engine_frame, extract_raw, _zone_boundary, triggevent_player_frame,
    _MAX_PARTIAL_ROWS, _MAX_PARTIAL_BYTES,
)
from nyaatriggers.game_locale import resolve_zone_metadata, zone_identity_changed, zone_names

_MAX_ACTORS = 4096
_MAX_ACTOR_BYTES = 8 << 20
_CONTEXT_TYPE = "NyaaCaptureContext"
_RESPONSE_FLOOR_TYPE = "NyaaCaptureResponseFloor"


def _typed_zone_id(data):
    value = data.get("zoneID")
    if value is None:
        value = data.get("zoneId")
    if not (type(value) is int or isinstance(value, str)):
        return None
    try:
        ident = int(value)
    except ValueError:
        return None
    return ident if 0 <= ident <= 0xFFFFFFFF else None


class CaptureContext:
    def __init__(self, responses=None):
        self.responses = responses if responses is not None else CombatantResponses()
        self._actors = OrderedDict()
        self._bytes = 0
        self._has_roster = False
        self._zone_id = 0
        self._zone_name = ""
        self._last_raw_zone = None

    def copy(self):
        # Rows are read-only. Each checkpoint advances its own indexes.
        checkpoint = copy(self)
        checkpoint._actors = self._actors.copy()
        checkpoint.responses = copy(self.responses)
        checkpoint.responses._partials = self.responses._partials.copy()
        return checkpoint

    def clear(self):
        self._actors.clear()
        self._bytes = 0
        self._has_roster = False

    def reset(self):
        self.clear()
        self._zone_id = 0
        self._zone_name = ""
        self._last_raw_zone = None

    def observe(self, accepted, raw="", sequence=0):
        """Track accepted rows and report a repeated raw zone boundary."""
        repeated_zone = False
        if raw.startswith("01|"):
            boundary = _zone_boundary(raw)
            if boundary is not None:
                repeated_zone = raw == self._last_raw_zone
                if not repeated_zone:
                    self._observe_zone(boundary[1], boundary[2], raw_zone=True)
                    self._last_raw_zone = raw
        elif raw.startswith("04|"):
            fields = raw.split("|", 4)
            try:
                ident = int(fields[2], 16)
            except (IndexError, ValueError):
                pass
            else:
                previous = self._actors.pop(ident, None)
                if previous is not None:
                    self._bytes -= previous[1]
        if accepted is None:
            return repeated_zone
        if str(accepted.get("type", "")).lower() == "changezone":
            self._observe_zone(_typed_zone_id(accepted) or 0,
                               str(accepted.get("zoneName") or ""), sequence=sequence)
            return repeated_zone
        rows = accepted.get("combatants")
        kind = accepted.get("rseq")
        if not isinstance(rows, list) or kind not in ("allCombatants", "specificCombatants"):
            return repeated_zone
        if kind == "allCombatants":
            self.clear()
        self._has_roster = True
        for row in rows:
            ident = _actor_id(row)
            if ident is None:
                continue
            previous = self._actors.pop(ident, None)
            if previous is not None:
                self._bytes -= previous[1]
            size = len(json.dumps(row))
            self._actors[ident] = (row, size)
            self._bytes += size
        while len(self._actors) > _MAX_ACTORS or self._bytes > _MAX_ACTOR_BYTES:
            _ident, (_row, size) = self._actors.popitem(last=False)
            self._bytes -= size
        return repeated_zone

    def _observe_zone(self, zone, name, *, raw_zone=False, sequence=0):
        resolved_id, resolved_name = resolve_zone_metadata(
            self._zone_id, self._zone_name, zone, name, zone_names())
        changed = zone_identity_changed(self._zone_id, self._zone_name, resolved_id, resolved_name)
        if not raw_zone:
            zone, name = resolved_id, resolved_name
        # A new raw boundary can re-enter the same duty with a different roster.
        if raw_zone and (self._last_raw_zone is not None or not (self._zone_id or self._zone_name)):
            changed = True
        if changed:
            self.clear()
            # The old and new requests can share a token until the raw zone arrives.
            if not raw_zone:
                self._last_raw_zone = None
                self.responses.retire_through(sequence)
        if changed or zone:
            self._zone_id = zone
        if changed or name:
            self._zone_name = name

    def zone_frame(self, message, data):
        """Supply the resolved zone fields required by Triggevent."""
        zone_id = _typed_zone_id(data)
        if ("nyaa_cmd" in data or zone_id is None and (
                data.get("zoneID") is not None or data.get("zoneId") is not None
                or not data.get("zoneName"))):
            return message
        if (data.get("type") == "ChangeZone" and type(data.get("zoneID")) is int
                and data["zoneID"] == self._zone_id and data.get("zoneName") == self._zone_name):
            return message
        return json.dumps({**data, "type": "ChangeZone", "zoneID": self._zone_id,
                           "zoneName": self._zone_name}, ensure_ascii=False)

    def advance(self, line, sequence):
        """Advance the single checkpoint when a pre-pull raw frame is evicted."""
        try:
            data = json.loads(line)
        except (ValueError, RecursionError):
            raw = line.strip()
            self.responses.observe_raw(raw, sequence)
            self.observe(None, raw)
            return
        if isinstance(data, dict) and "nyaa_cmd" not in data:
            self.observe(self.responses.accept(data, sequence), extract_raw(data), sequence)

    def seed(self):
        responses = self.responses
        if not (self._has_roster or responses._full_sequence or responses._floor
                or responses._partials or responses.zone_token is not None):
            return None
        return json.dumps({
            "type": _CONTEXT_TYPE, "version": 1,
            "full_sequence": responses._full_sequence, "floor": responses._floor,
            "zone": responses.zone_token, "last_raw_zone": self._last_raw_zone,
            "partials": [[ident, version, row]
                         for ident, (version, row, _size) in responses._partials.items()],
            "has_roster": self._has_roster,
            "combatants": [row for row, _size in self._actors.values()],
        })

    def response_floor(self):
        floor = self.responses._floor
        if floor:
            return json.dumps({"type": _RESPONSE_FLOOR_TYPE, "version": 1, "floor": floor})


class ReplayCombatants(CombatantResponses):
    """Consume new diagnostic context without changing older capture handling."""

    def __init__(self):
        super().__init__()
        self._zones = CaptureContext()

    def engine_frame(self, message):
        try:
            data = json.loads(message)
        except (ValueError, RecursionError):
            data = None
        raw = extract_raw(data) if isinstance(data, dict) else message.strip()
        if isinstance(data, dict) and str(data.get("type", "")).lower() == "changezone":
            self._zones.observe(data)
            return self._zones.zone_frame(message, data)
        if isinstance(data, dict):
            player = triggevent_player_frame(data)
            if player is not data:
                return json.dumps(player)
        if raw.startswith("01|"):
            self._zones.observe(None, raw)
        return engine_frame(message, data, raw=raw)

    def normalize_line(self, raw):
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict) and "nyaa_cmd" in data:
            return None
        if (isinstance(data, dict) and data.get("type") == _RESPONSE_FLOOR_TYPE
                and type(data.get("version")) is int and data.get("version") == 1):
            floor = data.get("floor")
            if type(floor) is int:
                self.retire_through(floor)
            return None
        if not (isinstance(data, dict) and data.get("type") == _CONTEXT_TYPE
                and type(data.get("version")) is int and data.get("version") == 1):
            return super().normalize_line(raw)
        try:
            full, floor = data["full_sequence"], data["floor"]
            zone, partials, rows = data["zone"], data["partials"], data["combatants"]
            last_raw_zone = data.get("last_raw_zone")
            if (last_raw_zone is not None
                    and (not isinstance(last_raw_zone, str) or _zone_boundary(last_raw_zone) is None)):
                return raw
            if (any(type(value) is not int or value < 0 for value in (full, floor))
                    or not (zone is None or isinstance(zone, str) and len(zone) <= 256)
                    or type(data["has_roster"]) is not bool
                    or not isinstance(partials, list) or len(partials) > _MAX_PARTIAL_ROWS
                    or not isinstance(rows, list) or len(rows) > _MAX_ACTORS
                    or any(_actor_id(row) is None for row in rows)
                    or sum(len(json.dumps(row)) for row in rows) > _MAX_ACTOR_BYTES):
                return raw
            restored = CombatantResponses()
            restored.reset(full)
            restored._floor = floor
            restored.zone_token = zone
            for ident, version, row in partials:
                if (type(ident) is not int or ident in restored._partials
                        or _actor_id(row) != ident
                        or type(version) is not int or version <= max(full, floor)):
                    return raw
                size = len(json.dumps(row))
                restored._partials[ident] = (version, row, size)
                restored._bytes += size
            if restored._bytes > _MAX_PARTIAL_BYTES:
                return raw
        except (KeyError, TypeError, ValueError):
            return raw
        self.__dict__.update(restored.__dict__)
        # The previous raw boundary can predate recording or the pre-pull buffer.
        self._zones._last_raw_zone = last_raw_zone
        if data["has_roster"]:
            return json.dumps({"rseq": "allCombatants", "combatants": data["combatants"]})
        return None
