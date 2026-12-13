from copy import copy, deepcopy
from collections import Counter
from pathlib import Path
import json
import os
import re
import subprocess
import threading
import uuid
import xml.etree.ElementTree as ET

from nyaatriggers.convert_triggernometry import MAX_XML_BYTES, parse_pack_xml
from nyaatriggers.locale_util import _
from nyaatriggers.paths import open_private_file


_SCRIPT_GUID_RE = re.compile(r"(?i)(?<![0-9a-f])(?:[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}|[0-9a-f]{32})(?![0-9a-f])")
_IDENTITY_FILE = ".nyaatriggers-identities.json"
_IDENTITY_LOCK = threading.RLock()


class _IdentityHistoryError(ValueError):
    pass


def normalized_id(value):
    try:
        return str(uuid.UUID(value))
    except (AttributeError, TypeError, ValueError):
        return ""


def pack_backup_path(path):
    path = Path(path)
    backup = path.with_suffix(".xml.bak")
    return path.with_suffix(".bak") if len(os.fsencode(backup.name)) > 255 else backup


def matching_import(packs, source, raw):
    def identity(content):
        root = parse_xml(content)
        folder = root.find("ExportedFolder")
        if folder is None:
            raise ValueError(_("The file is not a Triggernometry folder export"))
        return normalized_id(folder.get("Id")), folder.get("Name")

    folder_id, folder_name = identity(raw)
    matches = []
    for path in sorted(Path(packs).iterdir()):
        if not path.is_file() or path.suffix.lower() != ".xml":
            continue
        try:
            with path.open("rb") as stream:
                previous = stream.read(MAX_XML_BYTES + 1)
            other_id, other_name = identity(previous)
        except (OSError, ValueError, RecursionError):
            continue
        if (path.resolve() == Path(source).resolve() or previous == raw
                or (folder_id and folder_id == other_id)):
            matches.append((path, previous))
        elif not folder_id and not other_id and folder_name == other_name:
            # An unchanged export may acquire trigger IDs when first imported.
            try:
                if prepare_import(raw, previous=previous) == previous:
                    matches.append((path, previous))
            except (ValueError, RecursionError):
                continue
    if len(matches) > 1:
        conflicts = [path for path, _raw in matches]
        raise ValueError(_(
            "Multiple imported copies match this export:\n{paths}\n\n"
            "Choose one pack to replace before importing this version.").format(
                paths="\n".join(str(path) for path in conflicts)))
    return matches[0] if matches else None


def parse_xml(raw, tag="TriggernometryExport", *, snapshot_format=None):
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if snapshot_format is not None:
        # A literal quote in an imported name takes six bytes as &quot; in a snapshot.
        if len(raw) > 6 * MAX_XML_BYTES:
            raise ValueError("Invalid identity history")
    elif len(raw) > MAX_XML_BYTES:
        raise ValueError(_("The XML file exceeds the 16 MiB import limit"))
    scan = raw.replace(b"\x00", b"")
    if b"<!DOCTYPE" in scan or b"<!ENTITY" in scan:
        raise ValueError(_("DOCTYPE and ENTITY declarations are not supported"))
    try:
        root = parse_pack_xml(raw, keep_comments=True)
    except (ET.ParseError, LookupError) as exc:
        raise ValueError(str(exc)) from exc
    if root.tag != tag:
        raise ValueError(_("Unexpected XML element: {tag}").format(tag=root.tag))
    pending = [(root, 0)]
    count = 0
    # Old snapshots added two empty containers to every folder.
    max_elements, max_depth = (150000, 65) if snapshot_format == "legacy" else (50000, 64)
    while pending:
        element, depth = pending.pop()
        count += 1
        if depth > max_depth or count > max_elements:
            raise ValueError(_("This XML is too deeply nested or contains too many elements"))
        pending.extend((child, depth + 1) for child in element)
    return root


def xml_bytes(root):
    raw = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    parse_xml(raw, root.tag)
    return raw


def _trigger_locations(root):
    entries = []

    def walk(folder, ancestry, location):
        ancestry = (*ancestry, folder)
        triggers = folder.findall("Triggers/Trigger")
        sources = [normalized_id(trigger.get("NyaaSourceId")) or normalized_id(trigger.get("Id"))
                   for trigger in triggers]
        counts = Counter(sources)
        occurrences = {}
        for trigger, source in zip(triggers, sources):
            key = source, trigger.get("Name", "") if counts[source] > 1 else ""
            occurrence = occurrences.get(key, 0)
            occurrences[key] = occurrence + 1
            entries.append((trigger, ancestry, (location, *key, occurrence)))
        folders = folder.findall("Folders/Folder")
        ids = [normalized_id(child.get("Id")) for child in folders]
        counts = Counter(ids)
        occurrences = {}
        for child, ident in zip(folders, ids):
            key = (ident, child.get("Name", "") if not ident or counts[ident] > 1 else "")
            occurrence = occurrences.get(key, 0)
            occurrences[key] = occurrence + 1
            walk(child, ancestry, (*location, (*key, occurrence)))

    for folder in root.findall("ExportedFolder"):
        walk(folder, (), ())
    return entries


def script_trigger_references(root, trigger_ids):
    ids = {ident for value in trigger_ids if (ident := normalized_id(value))}
    if not ids:
        return
    for _path, trigger, _parent in trigger_entries(root):
        for action in trigger.iter("Action"):
            if action.get("ActionType") != "ExecuteScript":
                continue
            for match in _SCRIPT_GUID_RE.finditer(action.get("ExecScriptExpression", "")):
                ident = normalized_id(match.group())
                if ident in ids:
                    yield trigger, ident


def _normalize_trigger_ids(root, occupied_ids=(), previous=None, preferred_ids=None):
    folder = root.find("ExportedFolder")
    if folder is None:
        return False
    occupied = {ident for value in occupied_ids if (ident := normalized_id(value))}
    entries = _trigger_locations(root)
    groups = {}
    for trigger, ancestry, location in entries:
        ident = normalized_id(trigger.get("Id"))
        if ident:
            groups.setdefault(ident, []).append((trigger, ancestry, location))
    prior = {}
    prior_names = {}
    prior_sources = {}
    source_counts = Counter(location[1] for _trigger, _ancestry, location in entries)
    if previous is not None:
        if isinstance(previous, (bytes, str)):
            try:
                previous = parse_xml(prepare_import(previous, occupied_ids=occupied))
            except ValueError:
                previous = parse_xml(previous)
        for trigger, _ancestry, location in _trigger_locations(previous):
            prior_id = normalized_id(trigger.get("Id"))
            if not prior_id:
                continue
            prior[location] = prior_id
            key = location[0], location[1], trigger.get("Name", "")
            prior_names.setdefault(key, []).append(prior_id)
            prior_sources.setdefault(location[1], []).append(prior_id)
    namespace = uuid.uuid5(uuid.NAMESPACE_URL, "NyaaTriggers Triggernometry identities")
    pack_id = normalized_id(folder.get("Id")) or folder.get("Name", "")
    reserved = occupied | set(groups) | set(prior.values())
    assigned = set()
    replacements = {}
    preferred_ids = preferred_ids or {}
    for trigger, _ancestry, location in entries:
        ident = normalized_id(trigger.get("Id"))
        if not ident:
            continue
        if trigger in preferred_ids:
            replacement = preferred_ids[trigger]
        else:
            replacement = prior.get(location)
            if replacement is None:
                candidates = prior_names.get((location[0], location[1], trigger.get("Name", "")), [])
                if len(candidates) == 1:
                    replacement = candidates[0]
            if replacement is None and source_counts[location[1]] == 1:
                candidates = prior_sources.get(location[1], [])
                if len(candidates) == 1:
                    replacement = candidates[0]
        if (replacement in occupied or replacement in assigned
                or replacement != ident and replacement in groups):
            replacement = None
        if replacement is None and len(groups[ident]) == 1 and ident not in occupied and ident not in assigned:
            replacement = ident
        if replacement is None:
            attempt = 0
            while True:
                replacement = str(uuid.uuid5(namespace, repr((pack_id, location, attempt))))
                if replacement not in reserved and replacement not in assigned:
                    break
                attempt += 1
        if replacement != ident:
            replacements[trigger] = replacement
        assigned.add(replacement)
    # References use the nearest containing folder with one matching target.
    references = []
    changed_ids = {ident for ident, targets in groups.items() if any(target[0] in replacements for target in targets)}
    for trigger, ident in script_trigger_references(root, changed_ids):
        raise ValueError(_("Script in {name} contains trigger ID {id}, which must change. Update the script before importing.")
                         .format(name=trigger.get("Name", ""), id=ident))
    for trigger, ancestry, _location in entries:
        for action in trigger.iter("Action"):
            if action.get("ActionType") != "Trigger" or action.get("TriggerOp") == "CancelAllTrigger":
                continue
            ident = normalized_id(action.get("TriggerId"))
            if ident not in changed_ids:
                continue
            targets = groups[ident]
            for scope in reversed(ancestry):
                local = [target for target in targets if scope in target[1]]
                if local:
                    targets = local
                    break
            if len(targets) != 1:
                raise ValueError(_("The trigger reference {id} is ambiguous in {name}. Choose a unique target before importing.")
                                 .format(id=action.get("TriggerId"), name=trigger.get("Name", "")))
            target = targets[0][0]
            references.append((action, replacements.get(target, target.get("Id"))))
    for trigger, ident in replacements.items():
        trigger.set("NyaaSourceId", normalized_id(trigger.get("NyaaSourceId")) or normalized_id(trigger.get("Id")))
        trigger.set("Id", ident)
    for action, ident in references:
        action.set("TriggerId", ident)
    return bool(replacements)


def _generated_import_id(namespace, key, index, alternate=False):
    if alternate:
        key += ":copies"
    return str(uuid.uuid5(namespace, key + ":" + str(index)))


def _import_id_keys(folder, path, trigger):
    content = ET.tostring(trigger, encoding="unicode")
    exact = repr((folder.get("Id", ""), path, content))
    if trigger.tail:
        body = copy(trigger)
        body.tail = None
        content = ET.tostring(body, encoding="unicode")
    return exact, (path, content)


def _unique_scoped_triggers(folder, scope=(), *, content_keys=None):
    triggers = folder.findall("Triggers/Trigger")
    keys = [trigger.get("Name") if content_keys is None else content_keys.get(trigger) for trigger in triggers]
    counts = Counter(keys)
    for trigger, key in zip(triggers, keys):
        if key and counts[key] == 1:
            yield (*scope, key), trigger
    children = folder.findall("Folders/Folder")
    keys = [(ident, "") if (ident := normalized_id(child.get("Id"))) else ("", child.get("Name", ""))
            for child in children]
    counts = Counter(keys)
    for child, key in zip(children, keys):
        if any(key) and counts[key] == 1:
            yield from _unique_scoped_triggers(child, (*scope, key), content_keys=content_keys)


def _scoped_import_keys(root, contents):
    pack_id = normalized_id(root.find("ExportedFolder").get("Id"))
    return {trigger: repr(("scope", pack_id, location[0], contents[trigger]))
            for trigger, _ancestry, location in _trigger_locations(root) if trigger in contents}


def _available_import_id(namespace, key, index, candidates, available):
    for candidate in candidates:
        if available(candidate):
            return candidate
    attempt = 0
    while True:
        candidate = _generated_import_id(namespace, f"{key}:collision:{attempt}", index)
        if available(candidate):
            return candidate
        attempt += 1


def _history_import_ids(root, previous, generated, namespace, explicit_ids, keys, group_ids):
    folder = root.find("ExportedFolder")
    old_folder = previous.find("ExportedFolder")
    pack_id = normalized_id(folder.get("Id"))
    same_pack = (old_folder is not None and pack_id == normalized_id(old_folder.get("Id"))
                 and (pack_id or folder.get("Name") == old_folder.get("Name")))
    old_rows = _trigger_locations(previous)
    blocked = explicit_ids | {normalized_id(trigger.get("Id")) for trigger, _, _ in old_rows}
    legacy_rows = [(t, location) for t, _, location in old_rows if "generatedGroup" not in t.attrib]
    scopes = {trigger: (location[0], trigger.get("Name", ""))
              for trigger, _, location in _trigger_locations(root)}
    legacy_groups = {}
    if same_pack and legacy_rows:
        # Old snapshots retain only names and source IDs. Account for every same-name row.
        old_scopes = {}
        for trigger, location in legacy_rows:
            old_scopes.setdefault(location[1], set()).add((location[0], trigger.get("Name", "")))
        def match_sources(key, scoped_groups, count):
            index = 0
            while True:
                found = False
                for alternate in (False, True):
                    source = _generated_import_id(namespace, key, index, alternate)
                    for scope in old_scopes.get(source, ()):
                        found = True
                        if scope in scoped_groups:
                            legacy_groups[scope, source] = scoped_groups[scope]
                index += 1
                if index > count and not found:
                    break

        for (key, _content), group in generated.items():
            match_sources(key, {scopes[t]: group_ids[t] for t in group}, len(group))
        counts = Counter(keys.values())
        for key, trigger in {key: t for t, key in keys.items()}.items():
            match_sources(key, {scopes[trigger]: group_ids[trigger]}, counts[key])

    previous_groups, unknown_scopes = {}, set()
    if same_pack:
        for trigger, _parent, location in old_rows:
            scope = location[0], trigger.get("Name", "")
            source = location[1]
            ident = normalized_id(trigger.get("Id"))
            group_id = trigger.get("generatedGroup")
            if group_id is None:
                group_id = legacy_groups.get((scope, source))
                if group_id is None and ident not in explicit_ids:
                    unknown_scopes.add(scope)
            if group_id:
                previous_groups.setdefault(group_id, []).append((ident, source))
    choices, proposals = {}, {}
    counts = Counter(group_ids.values())
    indices = Counter()
    for trigger, scoped_key in keys.items():
        group_id = group_ids[trigger]
        index = indices[group_id]
        indices[group_id] += 1
        old = previous_groups.get(group_id, ())
        if scopes[trigger] not in unknown_scopes and len(old) == counts[group_id]:
            ident, source = old[index]
            if ident not in explicit_ids and source not in explicit_ids:
                choices[trigger], proposals[trigger] = ident, source
                continue
        candidates = [_generated_import_id(namespace, scoped_key, index, alternate) for alternate in (False, True)]
        choices[trigger] = None
        proposals[trigger] = _available_import_id(namespace, scoped_key, index, candidates,
                                                  lambda ident: ident not in blocked)
    return choices, proposals


def _installed_import_rows(root):
    folder = root.find("ExportedFolder")
    paths, bodies, contents, groups = {}, {}, {}, {}
    for path, trigger, _parent in trigger_entries(root):
        body = copy(trigger)
        body.attrib = {key: value for key, value in trigger.attrib.items() if key not in {"Id", "NyaaSourceId"}}
        paths[trigger] = path
        bodies[trigger] = body
        key, (_path, content) = _import_id_keys(folder, path, body)
        groups.setdefault(key, []).append(trigger)
        contents[trigger] = content
    return paths, bodies, contents, groups


def _remember_renamed_import_ids(root, original):
    previous = parse_xml(original)
    folder = root.find("ExportedFolder")
    old_folder = previous.find("ExportedFolder")
    pack_id = normalized_id(folder.get("Id"))
    if old_folder is None or not pack_id or pack_id != normalized_id(old_folder.get("Id")):
        return
    old_paths, _, old_contents, old_groups = _installed_import_rows(previous)
    paths, _, contents, _ = _installed_import_rows(root)
    old_scopes = dict(_unique_scoped_triggers(old_folder, content_keys=old_contents))
    pairs = {trigger: old
             for scope, trigger in _unique_scoped_triggers(folder, content_keys=contents)
             if all(ident for ident, _name in scope[:-1]) and (old := old_scopes.get(scope)) is not None
             and normalized_id(trigger.get("Id")) == normalized_id(old.get("Id"))}
    if not any(paths[trigger] != old_paths[old] for trigger, old in pairs.items()):
        return
    namespace = uuid.uuid5(uuid.NAMESPACE_URL, "NyaaTriggers Triggernometry import")
    legacy = set()
    for key, group in old_groups.items():
        candidates = {_generated_import_id(namespace, key, index, alternate)
                      for index in range(len(group)) for alternate in (False, True)}
        for trigger in group:
            source = normalized_id(trigger.get("NyaaSourceId")) or normalized_id(trigger.get("Id"))
            if source in candidates:
                legacy.add(trigger)
    scoped_keys = _scoped_import_keys(root, contents)
    # Keep the installed ID and record a source that survives folder renames.
    for trigger, old in pairs.items():
        if old in legacy:
            trigger.set("NyaaSourceId", _generated_import_id(namespace, scoped_keys[trigger], 0))


def _idless_replacements(root, previous, generated, namespace, explicit_ids):
    folder = root.find("ExportedFolder")
    old_folder = previous.find("ExportedFolder")
    folder_id = normalized_id(folder.get("Id"))
    if old_folder is None or not folder_id or folder_id != normalized_id(old_folder.get("Id")):
        return {}, {}
    _, bodies, old_contents, old_groups = _installed_import_rows(previous)

    new_contents = {trigger: body for (_key, (_path, body)), group in generated.items() for trigger in group}
    incoming_keys = {trigger: key for (key, _content), group in generated.items() for trigger in group}
    incoming_sources = {_generated_import_id(namespace, key, index, alternate): (key, alternate)
                        for (key, _content), group in generated.items()
                        for index in range(len(group)) for alternate in (False, True)}
    incoming_exact = dict(_unique_scoped_triggers(folder, content_keys=new_contents))
    # A local folder rename can hide the legacy seed while the upstream path still proves it.
    upstream_keys = {trigger: incoming_keys[incoming_exact[scope]]
                     for scope, trigger in _unique_scoped_triggers(old_folder, content_keys=old_contents)
                     if scope in incoming_exact and all(ident for ident, _name in scope[:-1])}

    # Recognize installed IDs from both the old display paths and the folder scopes.
    old_keys = _scoped_import_keys(previous, old_contents)
    old_sizes = Counter(old_keys.values())
    scoped_sources = {_generated_import_id(namespace, key, index, alternate): (key, alternate)
                      for key, size in old_sizes.items() for index in range(size) for alternate in (False, True)}
    old_generated = {}
    old_counts = Counter()
    old_alternates = set()
    old_scoped = {}
    previous_ids = set()
    for key, group in old_groups.items():
        primary = {_generated_import_id(namespace, key, index) for index in range(len(group))}
        alternate = {_generated_import_id(namespace, key, index, alternate=True) for index in range(len(group))}
        for trigger in group:
            scoped_key = old_keys[trigger]
            ident = normalized_id(trigger.get("Id"))
            if not ident:
                continue
            previous_ids.add(ident)
            source = normalized_id(trigger.get("NyaaSourceId")) or ident
            scoped = scoped_sources.get(source)
            upstream = incoming_sources.get(source)
            upstream_match = upstream and upstream[0] == upstream_keys.get(trigger)
            if source in primary or source in alternate or (scoped and scoped[0] == scoped_key) or upstream_match:
                old_generated[trigger] = ident
                old_counts[scoped_key] += 1
                if source in alternate or (upstream_match and upstream[1]):
                    old_alternates.add(scoped_key)
                if scoped:
                    old_scoped[scoped_key] = scoped[1]

    new_keys = _scoped_import_keys(root, new_contents)
    new_counts = Counter(new_keys.values())
    changed_keys = {key for key, count in new_counts.items() if old_counts[key] and old_counts[key] != count}
    stable_copies = {key for key, count in new_counts.items() if count > 1 and count == old_counts[key] == old_sizes[key]}

    def exact_contents(contents, keys):
        occurrences = Counter()
        exact = {}
        for trigger, key in keys.items():
            exact[trigger] = contents[trigger], occurrences[key] if key in stable_copies else 0
            occurrences[key] += 1
        return exact

    old_exact = dict(_unique_scoped_triggers(old_folder, content_keys=exact_contents(old_contents, old_keys)))
    exact_matches = {trigger: old
                     for scope, trigger in _unique_scoped_triggers(
                         folder, content_keys=exact_contents(new_contents, new_keys))
                     if (old := old_exact.get(scope)) in old_generated}
    matches = {trigger: old_generated[old] for trigger, old in exact_matches.items()}
    old_triggers = dict(_unique_scoped_triggers(old_folder))
    for scope, trigger in _unique_scoped_triggers(folder):
        old = old_triggers.get(scope)
        if trigger in matches or trigger.get("Id") is not None or old not in old_generated:
            continue
        before = bodies[old]
        after = copy(trigger)
        after.attrib = {key: value for key, value in trigger.attrib.items() if key != "RegularExpression"}
        before.attrib.pop("RegularExpression", None)
        before.tail = after.tail = None
        if ET.tostring(before) == ET.tostring(after):
            matches[trigger] = old_generated[old]
    proposals = {}
    blocked = explicit_ids | previous_ids
    occurrences = Counter()
    indices = {}
    for trigger, key in new_keys.items():
        indices[trigger] = occurrences[key]
        occurrences[key] += 1
    for (key, _content), group in generated.items():
        for index, trigger in enumerate(group):
            scoped_key = new_keys[trigger]
            scoped_index = indices[trigger]
            preferred = matches.get(trigger)

            def available(ident, preferred=preferred):
                return ident not in explicit_ids and (ident == preferred or ident not in blocked)

            legacy_alternate = scoped_key in old_alternates
            legacy_ids = [_generated_import_id(namespace, key, index, use_alternate)
                          for use_alternate in (legacy_alternate, not legacy_alternate)]
            alternate = old_scoped.get(scoped_key, False)
            if scoped_key in changed_keys and scoped_key in old_scoped:
                alternate = not alternate
            scoped_id = _generated_import_id(namespace, scoped_key, scoped_index, alternate)
            other_scoped_id = _generated_import_id(namespace, scoped_key, scoped_index, not alternate)
            old = exact_matches.get(trigger)
            source = (normalized_id(old.get("NyaaSourceId")) or preferred) if old is not None else None
            scoped_ids = [scoped_id, other_scoped_id]
            candidates = (scoped_ids + legacy_ids if scoped_key in old_scoped or scoped_key in changed_keys
                          else legacy_ids[:1] + scoped_ids + legacy_ids[1:])
            if source in candidates:
                candidates.remove(source)
                candidates.insert(0, source)
            proposals[trigger] = _available_import_id(namespace, scoped_key, scoped_index, candidates, available)
    # Generated rows may reuse an installed ID only through a verified match.
    return {trigger: matches.get(trigger) for trigger in proposals}, proposals


def prepare_import(raw, *, occupied_ids=(), previous=None, snapshot_groups=None):
    root = parse_xml(raw)
    if len(root.findall("ExportedFolder")) != 1:
        raise ValueError(_("The file must contain one Triggernometry folder export"))
    folder = root.find("ExportedFolder")
    namespace = uuid.uuid5(uuid.NAMESPACE_URL, "NyaaTriggers Triggernometry import")
    generated = {}
    explicit_ids = set()
    for path, trigger, _parent in trigger_entries(root):
        if trigger.get("Id") is not None:
            ident = normalized_id(trigger.get("Id"))
            if not ident:
                raise ValueError(_("Every trigger needs a valid ID"))
            explicit_ids.add(ident)
            continue
        keys = _import_id_keys(folder, path, trigger)
        generated.setdefault(keys, []).append(trigger)
    preferred_ids, proposals = {}, {}
    group_ids = {}
    if generated and (snapshot_groups is not None or isinstance(previous, ET.Element)):
        contents = {trigger: body for (_key, (_path, body)), group in generated.items() for trigger in group}
        keys = _scoped_import_keys(root, contents)
        groups = {key: _generated_import_id(namespace, key, 0) for key in set(keys.values())}
        group_ids = {trigger: groups[key] for trigger, key in keys.items()}
    if generated:
        if isinstance(previous, (bytes, str)):
            preferred_ids, proposals = _idless_replacements(root, parse_xml(previous), generated, namespace,
                                                          explicit_ids)
        elif previous is not None:
            preferred_ids, proposals = _history_import_ids(root, previous, generated, namespace, explicit_ids,
                                                          keys, group_ids)
    if not proposals:
        for (key, _content), group in generated.items():
            ids = [_generated_import_id(namespace, key, index) for index in range(len(group))]
            if explicit_ids.intersection(ids):
                ids = [_generated_import_id(namespace, key, index, alternate=True) for index in range(len(group))]
            proposals.update(zip(group, ids))
    for trigger, ident in proposals.items():
        trigger.set("Id", ident)
    changed = _normalize_trigger_ids(root, occupied_ids, previous, preferred_ids) or generated
    if snapshot_groups is not None:
        snapshot_groups.update((trigger.get("Id"), group_id) for trigger, group_id in group_ids.items())
        if isinstance(previous, ET.Element):
            _preserve_snapshot_groups(root, previous, snapshot_groups, namespace)
    return xml_bytes(root) if changed else raw


def _preserve_snapshot_groups(root, previous, groups, namespace):
    # Saving in the editor writes generated IDs into the pack.
    prior = {(location[0], normalized_id(t.get("Id"))): t.get("generatedGroup")
             for t, _, location in _trigger_locations(previous) if t.get("generatedGroup") != ""}
    candidates = {}
    for trigger, _parent, location in _trigger_locations(root):
        ident = normalized_id(trigger.get("Id"))
        key = location[0], ident
        if trigger.get("Id") in groups or key not in prior:
            continue
        if prior[key] is None:
            groups[trigger.get("Id")] = None
        else:
            candidates[trigger] = prior[key]
    if candidates:
        _, _, contents, _ = _installed_import_rows(root)
        for trigger, key in _scoped_import_keys(root, {t: contents[t] for t in candidates}).items():
            if _generated_import_id(namespace, key, 0) == candidates[trigger]:
                groups[trigger.get("Id")] = candidates[trigger]


def _identity_snapshot(root, generated_groups=None):
    def copy_folder(folder):
        copied = ET.Element(folder.tag, {name: folder.get(name) for name in ("Id", "Name") if name in folder.attrib})
        found_triggers = folder.findall("Triggers/Trigger")
        if found_triggers:
            triggers = ET.SubElement(copied, "Triggers")
            for trigger in found_triggers:
                row = ET.SubElement(triggers, "Trigger", {name: trigger.get(name) for name in ("Id", "NyaaSourceId", "Name")
                                                        if name in trigger.attrib})
                group = (generated_groups.get(trigger.get("Id"), "") if generated_groups is not None
                         else trigger.get("generatedGroup"))
                if group is not None:
                    row.set("generatedGroup", group)
        found_folders = folder.findall("Folders/Folder")
        if found_folders:
            folders = ET.SubElement(copied, "Folders")
            for child in found_folders:
                folders.append(copy_folder(child))
        return copied

    snapshot = ET.Element("TriggernometryExport")
    snapshot.append(copy_folder(root.find("ExportedFolder")))
    return ET.tostring(snapshot, encoding="unicode")


def _read_identity_snapshot(value):
    compact = False
    try:
        root = parse_xml(value, snapshot_format="compact")
    except ValueError:
        root = parse_xml(value, snapshot_format="legacy")
        compact = True
    if len(root.findall("ExportedFolder")) != 1:
        raise ValueError("Invalid identity history")
    ids = set()
    invalid = {}
    entries = trigger_entries(root)
    for _folder, trigger, parent in entries:
        ident = normalized_id(trigger.get("Id"))
        if not ident:
            invalid.setdefault(parent, set()).add(trigger)
        elif ident in ids:
            raise ValueError("Invalid identity history")
        else:
            ids.add(ident)
    if not compact and not invalid:
        return root, ids, None
    # Only repair known folder layouts. Keep ambiguous history for manual recovery.
    if len(entries) != sum(1 for _ in root.iter("Trigger")):
        raise ValueError("Invalid identity history")
    for parent, removed in invalid.items():
        parent[:] = [child for child in parent if child not in removed]
    repair = _identity_snapshot(root)
    return parse_xml(repair, snapshot_format="compact"), ids, repair


def _read_identity_history(directory):
    path = directory / _IDENTITY_FILE
    try:
        try:
            with open(path, "rb", opener=open_private_file) as stream:
                raw = stream.read()
        except FileNotFoundError:
            return {}, {}, {}
        data = json.loads(raw)
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != 1 or not isinstance(data.get("packs"), dict)):
            raise ValueError("Invalid identity history")
        roots, repairs, occupied = {}, {}, set()
        for name, value in data["packs"].items():
            root, ids, repair = _read_identity_snapshot(value)
            if occupied.intersection(ids):
                raise ValueError("Invalid identity history")
            if repair is not None:
                repairs[name] = repair
            roots[name] = root
            occupied.update(ids)
        return data["packs"], roots, repairs
    except (OSError, ValueError, TypeError, AttributeError, RecursionError) as exc:
        raise _IdentityHistoryError(_("Could not preserve Triggernometry identities in {path}: {error}")
                                    .format(path=path, error=exc)) from exc


def prepared_packs(paths, *, on_error=None, imported=None):
    paths = sorted(map(Path, paths))
    prepared, occupied = [], set()
    with _IDENTITY_LOCK:
        histories, roots, updated, failures = {}, {}, {}, {}
        for directory in dict.fromkeys(path.parent for path in paths):
            try:
                histories[directory], roots[directory], repairs = _read_identity_history(directory)
                updated[directory] = histories[directory] | repairs
            except (OSError, ValueError, RecursionError) as exc:
                failures[directory] = exc
        inputs, input_roots = {}, {}
        for path in paths:
            try:
                if path.parent in failures:
                    raise failures[path.parent]
                with path.open("rb") as stream:
                    inputs[path] = stream.read(MAX_XML_BYTES + 1)
                input_roots[path] = parse_xml(inputs[path])
            except (OSError, ValueError, RecursionError) as exc:
                if on_error is None:
                    raise
                on_error(path, exc)
        renamed = {}
        for directory, previous in roots.items():
            present = {path.name for path in paths if path.parent == directory}
            incoming = Counter(normalized_id(root.find("ExportedFolder").get("Id"))
                               for path, root in input_roots.items() if path.parent == directory
                               and root.find("ExportedFolder") is not None)
            for path, root in input_roots.items():
                folder = root.find("ExportedFolder")
                ident = normalized_id(folder.get("Id")) if folder is not None else ""
                if path.parent != directory or path.name in previous or not ident or incoming[ident] != 1:
                    continue
                matches = [name for name, old in previous.items() if name not in present
                           and normalized_id(old.find("ExportedFolder").get("Id")) == ident]
                if len(matches) == 1:
                    renamed[path] = matches[0]
        for path, raw in inputs.items():
            if path not in input_roots:
                continue
            try:
                # Missing peers retain their IDs so repairs cannot inherit another pack's controls.
                previous_name = renamed.get(path, path.name)
                reserved = {normalized_id(trigger.get("Id"))
                            for name, root in roots[path.parent].items() if name != previous_name
                            for _folder, trigger, _parent in trigger_entries(root)}
                groups = {}
                raw = prepare_import(raw, occupied_ids=occupied | reserved,
                                     previous=roots[path.parent].get(previous_name), snapshot_groups=groups)
                root = parse_xml(raw)
                # The Import dialog sees the upstream rows before their IDs are written.
                if imported is not None and path == imported[0] and inputs[path] == raw == imported[1]:
                    groups.update(imported[2])
                snapshot = _identity_snapshot(root, groups)
                snapshot_root = parse_xml(snapshot, snapshot_format="compact")
                ids = [normalized_id(trigger.get("Id"))
                       for _folder, trigger, _parent in trigger_entries(snapshot_root)]
                if not all(ids) or len(set(ids)) != len(ids) or (occupied | reserved).intersection(ids):
                    raise ValueError(_("Every trigger needs a valid ID"))
                occupied.update(ids)
                if path in renamed:
                    updated[path.parent].pop(previous_name)
                updated[path.parent][path.name] = snapshot
                prepared.append((path, raw))
            except (OSError, ValueError, RecursionError) as exc:
                if on_error is None:
                    raise
                on_error(path, exc)
        for directory, history in updated.items():
            if history == histories[directory]:
                continue
            try:
                from nyaatriggers.app_common import _atomic_write_bytes
                _atomic_write_bytes(directory / _IDENTITY_FILE,
                                    json.dumps({"version": 1, "packs": history}, ensure_ascii=False).encode("utf-8"))
            except OSError as exc:
                error = _IdentityHistoryError(_("Could not preserve Triggernometry identities in {path}: {error}")
                                             .format(path=directory / _IDENTITY_FILE, error=exc))
                if on_error is None:
                    raise error from exc
                for path in paths:
                    if path.parent == directory:
                        on_error(path, error)
                prepared = [(path, raw) for path, raw in prepared if path.parent != directory]
    return prepared


def pack_import_identities(packs, existing=None):
    packs = Path(packs)
    excluded = existing[0].name if existing is not None else None
    paths = [path for path in packs.iterdir()
             if path.is_file() and path.suffix.lower() == ".xml"]
    errors = []
    prepared = prepared_packs(paths, on_error=lambda _path, exc: errors.append(exc))
    for exc in errors:
        if isinstance(exc, _IdentityHistoryError):
            raise exc
    _history, roots, _repairs = _read_identity_history(packs)
    occupied = {normalized_id(trigger.get("Id"))
                for name, root in roots.items() if name != excluded
                for _folder, trigger, _parent in trigger_entries(root)}
    previous = existing[1] if existing is not None else None
    for path, raw in prepared:
        if path.name == excluded:
            previous = raw
        else:
            occupied.update(normalized_id(trigger.get("Id"))
                            for _folder, trigger, _parent in trigger_entries(parse_xml(raw)))
    return occupied, previous


def occupied_import_ids(packs, existing=None):
    return pack_import_identities(packs, existing)[0]


def new_trigger(name=""):
    trigger = ET.Element("Trigger", Id=str(uuid.uuid4()), Name=name or _("New trigger"),
                         Enabled="true", Source="FFXIVNetwork", Sequential="True", RegularExpression="")
    ET.SubElement(trigger, "Actions")
    return trigger


def trigger_entries(root):
    entries = []

    def walk(folder, path):
        path = (*path, folder.get("Name", ""))
        for triggers in folder.findall("Triggers"):
            entries.extend((" / ".join(path), trigger, triggers) for trigger in triggers if trigger.tag == "Trigger")
        for folders in folder.findall("Folders"):
            for child in folders:
                if child.tag == "Folder":
                    walk(child, path)

    for folder in root.findall("ExportedFolder"):
        walk(folder, ())
    return entries


def validate_pack(root):
    if root.tag != "TriggernometryExport" or len(root.findall("ExportedFolder")) != 1:
        raise ValueError(_("The file must contain one Triggernometry folder export"))
    ids = set()
    for _path, trigger, _parent in trigger_entries(root):
        try:
            ident = str(uuid.UUID(trigger.get("Id", "")))
        except ValueError:
            raise ValueError(_("Every trigger needs a valid ID")) from None
        if ident in ids:
            raise ValueError(_("Duplicate trigger ID: {id}").format(id=ident))
        ids.add(ident)
        if not trigger.get("Name", "").strip():
            raise ValueError(_("Every trigger needs a name"))
        if (trigger.get("IsReadme", "false").strip().lower() != "true"
                and trigger.get("Source", "Log") in ("Log", "FFXIVNetwork")
                and not trigger.get("RegularExpression", "").strip()):
            raise ValueError(_("Enter a regular expression for {name}").format(name=trigger.get("Name")))


def validate_native(raw):
    from nyaatriggers.triggernometry_bridge import _find_exe, _find_mono
    from nyaatriggers.proc_env import child_env
    host = _find_exe()
    validator = host.with_name("triggernometry-validate.exe") if host else None
    mono = _find_mono() if os.name != "nt" else None
    if validator is None or not validator.is_file() or (os.name != "nt" and not mono):
        raise ValueError(_("Install the current Triggernometry engine and its runtime before saving packs"))
    command = ([mono] if mono else []) + [str(validator)]
    try:
        result = subprocess.run(command, input=raw, capture_output=True, timeout=10,
                                env=child_env(),
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise ValueError(_("Triggernometry validation timed out. The pack was not saved.")) from None
    if result.returncode or result.stdout.strip() != b"valid":
        error = result.stderr.decode("utf-8", errors="replace")[-4000:]
        raise ValueError(_("Triggernometry rejected this pack: {error}").format(error=error))


class PackDocument:
    def __init__(self, path, raw=None):
        self.path = Path(path)
        self.original = raw
        self._added_ids = set()
        if raw is None:
            self.root = ET.Element("TriggernometryExport", Version="1")
            folder = ET.SubElement(self.root, "ExportedFolder", Id=str(uuid.uuid4()), Name="Unsorted", Enabled="true")
            ET.SubElement(folder, "Triggers")
        else:
            self.root = parse_xml(prepare_import(raw))
            if self.root.find("ExportedFolder") is None:
                raise ValueError(_("The file is not a Triggernometry folder export"))
        self._original_ids = {normalized_id(trigger.get("Id"))
                              for _path, trigger, _parent in trigger_entries(self.root)}

    @classmethod
    def load(cls, path):
        path = Path(path)
        with Path(path).open("rb") as stream:
            raw = stream.read(MAX_XML_BYTES + 1)
        document = cls(path, raw)
        paths = [peer for peer in path.parent.iterdir()
                 if peer.is_file() and peer.suffix.lower() == ".xml"]
        errors = []
        for peer, prepared in prepared_packs(paths, on_error=lambda peer, exc: errors.append((peer, exc))):
            if peer == path:
                document.root = parse_xml(prepared)
                document._original_ids = {normalized_id(trigger.get("Id"))
                                          for _folder, trigger, _parent in trigger_entries(document.root)}
                break
        for peer, exc in errors:
            if peer == path:
                raise exc
        return document

    def add_trigger(self, original=None):
        trigger = deepcopy(original) if original is not None else new_trigger()
        if original is not None:
            old_id = normalized_id(trigger.get("Id"))
            trigger.set("Id", str(uuid.uuid4()))
            trigger.attrib.pop("NyaaSourceId", None)
            trigger.set("Name", trigger.get("Name", "") + _(" (copy)"))
            for action in trigger.iter("Action"):
                if (action.get("ActionType") == "Trigger"
                        and action.get("TriggerOp") != "CancelAllTrigger"
                        and old_id and normalized_id(action.get("TriggerId")) == old_id):
                    action.set("TriggerId", trigger.get("Id"))
        folder = self.root.find("ExportedFolder")
        parent = next((parent for _path, item, parent in trigger_entries(self.root) if item is original), None)
        if parent is None:
            parent = folder.find("Triggers")
        if parent is None:
            parent = ET.SubElement(folder, "Triggers")
        parent.append(trigger)
        self._added_ids.add(trigger.get("Id"))
        return trigger

    def save(self):
        from nyaatriggers.app_common import _atomic_write_bytes
        _normalize_trigger_ids(self.root)
        validate_pack(self.root)
        if self.original is not None:
            _remember_renamed_import_ids(self.root, self.original)
        new_ids = {normalized_id(trigger.get("Id")) for _path, trigger, _parent in trigger_entries(self.root)}
        removed = (self._original_ids | self._added_ids) - new_ids
        for action in self.root.iter("Action"):
            if (action.get("ActionType") == "Trigger"
                    and action.get("TriggerOp") != "CancelAllTrigger"
                    and normalized_id(action.get("TriggerId")) in removed):
                raise ValueError(_("A deleted trigger is still referenced by an action. Update that action before saving."))
        if next(script_trigger_references(self.root, removed), None) is not None:
            raise ValueError(_("A deleted trigger is still referenced by a script. Update that script before saving."))
        raw = xml_bytes(self.root)
        validate_native(raw)
        if self.path.exists():
            with self.path.open("rb") as stream:
                current = stream.read(MAX_XML_BYTES + 1)
        else:
            current = None
        if current != self.original:
            raise ValueError(_("This pack changed outside the editor. Reopen it before saving."))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.original is not None:
            _atomic_write_bytes(pack_backup_path(self.path), self.original)
        _atomic_write_bytes(self.path, raw)
        self.original = raw
        self._original_ids = new_ids
        self._added_ids.clear()
