from functools import lru_cache
import json

from nyaatriggers.locale_util import active_locale
from nyaatriggers.paths import bundle_root


@lru_cache(maxsize=1)
def _catalog():
    try:
        data = json.loads((bundle_root() / "assets" / "game_data_ja.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def game_text(text, section="names", *, locale=None):
    if locale is None:
        locale = active_locale()
    if locale != "ja":
        return text
    values = _catalog().get(section, {})
    value = values.get(text) if isinstance(values, dict) else None
    return value if isinstance(value, str) and value else text


@lru_cache(maxsize=4)
def zone_names(path=None):
    if path is None:
        path = bundle_root() / "assets" / "zone_names.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {key: name for key, name in data.items() if isinstance(name, str)}
    except (OSError, ValueError, AttributeError, RecursionError):
        return {}


def _is_zone_alias(name, canonical):
    return bool(canonical) and name in (canonical, game_text(canonical, locale="ja"))


def unique_zone_name(zones, *aliases):
    """Return the canonical name when the aliases match a single zone."""
    matches = [known for known in zones.values()
               if any(_is_zone_alias(alias, known) for alias in aliases)]
    return matches[0] if len(matches) == 1 else ""


def resolve_zone_metadata(previous_id, previous_name, zone_id, name, zones):
    """Resolve partial typed metadata against the current duty."""
    canonical = zones.get(str(zone_id or previous_id), "")
    if not name:
        name = zones.get(str(zone_id), "")
        if zone_id == previous_id:
            name = previous_name or name
        elif not previous_id and previous_name:
            if (not name or _is_zone_alias(previous_name, name)
                    or not any(_is_zone_alias(previous_name, known) for known in zones.values())):
                name = previous_name
    elif not zone_id and previous_id:
        if name == previous_name or _is_zone_alias(name, canonical):
            zone_id = previous_id
            if name == canonical and _is_zone_alias(previous_name, canonical):
                name = previous_name
    elif not previous_id and previous_name and name != previous_name:
        if not zone_id:
            canonical = unique_zone_name(zones, name, previous_name)
        if _is_zone_alias(name, canonical) and _is_zone_alias(previous_name, canonical):
            name = previous_name
    return zone_id, name


def zone_identity_changed(previous_id, previous_name, zone_id, name):
    if zone_id and previous_id:
        return zone_id != previous_id
    return bool(name and previous_name and name != previous_name)


def fight_label(fight):
    translated = game_text(fight, "fights")
    if translated == fight:
        translated = game_text(fight)
    return f"{translated} [{fight}]" if translated != fight else fight


def localized_metadata(sheet, ident, metadata):
    if active_locale() != "ja":
        return metadata
    rows = _catalog().get(sheet, {})
    row = rows.get(str(ident), {}) if isinstance(rows, dict) else {}
    if not isinstance(row, dict):
        return metadata
    fields = {key: value for key, value in row.items()
              if key in ("name", "description") and isinstance(value, str) and value}
    return {**metadata, **fields}
