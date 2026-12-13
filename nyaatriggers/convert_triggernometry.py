#!/usr/bin/env python3
"""Convert static Triggernometry XML callouts with finite hex IDs from pipe or colon logs."""

import collections
import json
import os
import re
import sys
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Iterator
from pathlib import Path

from defusedxml.ElementTree import DefusedXMLParser

from nyaatriggers.paths import bundle_root


HOME = Path.home()

SOURCE_DIRS = [
    HOME / 'Aho-Triggers/Triggernometry',
    HOME / 'FFXIV-Triggernometry-TriggerCollection',
    HOME / 'Triggernometry-Triggers/Repositories',
    HOME / 'ffxiv-triggers/xml',
    HOME / 'xiv_triggernometry',          # lexxiesia, M1-M12 and FRU in cactbot colon format
    HOME / 'TriggernometryArchive/dist',  # decorwdyun mirror, S7 Arcadion, U7 FRU, Ex7
    HOME / 'Downloads',                   # loose XMLs pulled from the Discord sharing channel
]

EXISTING_JSON = bundle_root() / 'assets' / 'triggers.json'

# A shared namespace keeps IDs stable across imports.
_ID_NS = uuid.UUID('c6a2b8e4-9d31-4f75-a0b8-5e2c7d94f1a6')

HEX = set('0123456789ABCDEF')



ULTIMATE_MAP = {
    'The Epic of Alexander':        'TEA',
    'The Unending Coil of Bahamut': 'UCoB',
    "The Weapon's Refrain":         'UwU',
    "Dragonsong's Reprise":         'DSR',
    "Dragonson's Reprise":          'DSR',
    'Top Triggers':                 'TOP',
    'Ffxiv Ultimate Top':           'TOP',
}

RAID_ABBREV = {
    'Gordias - The Fist Of The Father':    'A1',
    'Gordias - The Cuff Of The Father':    'A2',
    'Gordias - The Arm Of The Father':     'A3',
    'Gordias - The Burden Of The Father':  'A4',
    'Midas - The Fist Of The Son':         'A5',
    'Midas - The Cuff Of The Son':         'A6',
    'Midas - The Arm Of The Son':          'A7',
    'Midas - The Burden Of The Son':       'A8',
    'Alexander - The Eyes Of The Creator': 'A9',
    'Alexander - The Breath Of The Creator':'A10',
    'Alexander - The Heart Of The Creator':'A11',
    'Alexander - The Soul Of The Creator': 'A12',
    'Deltascape V1.0':   'O1', 'Deltascape V2.0':   'O2',
    'Deltascape V3.0':   'O3', 'Deltascape V4.0':   'O4',
    'Sigmascape V1.0':   'O5', 'Sigmascape V2.0':   'O6',
    'Sigmascape V3.0':   'O7', 'Sigmascape V4.0':   'O8',
    'Alphascape V1.0':   'O9', 'Alphascape V2.0':   'O10',
    'Alphascape V3.0':   'O11','Alphascape V4.0':   'O12',
    "Eden's Gate: Resurrection":  'E1', "Eden's Gate: Descent":     'E2',
    "Eden's Gate: Inundation":    'E3', "Eden's Gate: Sepulture":   'E4',
    "Eden's Verse: Fulmination":  'E5', "Eden's Verse: Furor":      'E6',
    "Eden's Verse: Iconociasm":   'E7', "Eden's Verse: Refulgence": 'E8',
    "Eden's Promise: Umbra":      'E9', "Eden's Promise: Litany":   'E10',
    "Eden's Promise: Anamorphosis":'E11',"Eden's Promise: Eternity":'E12',
    # Aho-Triggers uses "Asphodeols" for Asphodelos and later circles.
    'Asphodelos: The First Circle':   'P1', 'Asphodeols: The First Circle':   'P1',
    'Asphodelos: The Second Circle':  'P2', 'Asphodeols: The Second Circle':  'P2',
    'Asphodelos: The Third Circle':   'P3', 'Asphodeols: The Third Circle':   'P3',
    'Asphodelos: The Fourth Circle':  'P4', 'Asphodeols: The Fourth Circle':  'P4',
    'Abyssos: The Fifth Circle':   'P5', 'Asphodeols: The Fifth Circle':   'P5',
    'Abyssos: The Sixth Circle':   'P6', 'Asphodeols: The Sixth Circle':   'P6',
    'Abyssos: The Seventh Circle': 'P7', 'Asphodeols: The Seventh Circle': 'P7',
    'Abyssos: The Eighth Circle':  'P8', 'Asphodeols: The Eighth Circle':  'P8',
    'Anabaseios: The Ninth Circle':   'P9',  'Asphodeols: The Ninth Circle':   'P9',
    'Anabaseios: The Tenth Circle':   'P10', 'Asphodeols: The Tenth Circle':   'P10',
    'Anabaseios: The Eleventh Circle':'P11', 'Asphodeols: The Eleventh Circle':'P11',
    'Anabaseios: The Twelfth Circle': 'P12', 'Asphodeols: The Twelfth Circle': 'P12',
    'AAC Light-heavyweight M1': 'M1', 'AAC Light-heavyweight M2': 'M2',
    'AAC Light-heavyweight M3': 'M3', 'AAC Light-heavyweight M4': 'M4',
    'AAC Cruiserweight M1':     'M5', 'AAC Cruiserweight M2':     'M6',
    'AAC Cruiserweight M3':     'M7', 'AAC Cruiserweight M4':     'M8',
}

_RAID_ABBREV_FULL = {**RAID_ABBREV, 'FRU': 'FRU', 'TOP': 'TOP'}

JOB_MAP = {
    '1 - WHM': 'WHM', '2 - SCH': 'SCH', '3 - AST': 'AST', '4 - SGE': 'SGE',
    '1 - BLM': 'BLM', '2 - SMN': 'SMN', '3 - RDM': 'RDM', '4 - PCT': 'PCT',
    '1 - MNK':  'MNK', '2 - DRG': 'DRG', '3 - NIN': 'NIN', '4 - SAM': 'SAM',
    '5 - RPR': 'RPR', '6 - VPR': 'VPR',
    '1 - BRD': 'BRD', '2 - MCH': 'MCH', '3 - DNC': 'DNC',
    '1 - PLD': 'PLD', '2 - WAR': 'WAR', '3 - DRK': 'DRK', '4 - GNB': 'GNB',
    '00 - Role Actions': 'Role', '99 - BLU': 'BLU',
}


def _strip_num_prefix(s: str) -> str:
    return re.sub(r'^(?:\d[\d.]* ?[-–:] ?[ \t]*)++', '', s.strip()).strip()


_ATTRIBUTION_RE = re.compile(
    r'[\(\[]?\b(?:originally made by|made by|credit|from|by)\s+[^\s\)\]]',
    re.I,
)


def _strip_attribution(s: str) -> str:
    # Trailing credits must not change names such as Made By Heaven.
    text = s.rstrip()
    if not text:
        return ''
    # An attribution suffix cannot cross an earlier closing bracket.
    last_close = max(text.rfind(')', 0, len(text) - 1),
                     text.rfind(']', 0, len(text) - 1))
    tail = text[last_close + 1:]
    match = _ATTRIBUTION_RE.search(tail)
    if not match:
        return text.strip()
    out = text[:last_close + 1 + match.start()].strip()
    return out or text.strip()


def _normalize_fight_name(name: str) -> str:
    m = re.match(r'^([pm])(\d+)(s|n)?$', name.lower())
    if m:
        prefix = m.group(1).upper()
        num    = m.group(2)
        suffix = (m.group(3) or '').upper()
        return f'{prefix}{num}{suffix}'
    return name


_KNOWN_CATS = {'sharing channel', 'ffxiv battle jobs', 'eureka-like', 'eureka', 'hunts',
               'pull', 'trials', 'raids', 'dungeons', 'duty_partyfinder',
               'ultimate', 'alliance', 'unreal', 'criterion', 'field operations',
               'variant & criterion'}


def _word(pattern: str, text: str):
    # Use alphanumeric boundaries so underscores also separate category words.
    return re.search(r'(?<![A-Za-z0-9])' + pattern + r'(?![A-Za-z0-9])', text)


def path_to_fight(path: str) -> str:
    parts = [p.strip() for p in path.split('/') if p.strip()]

    while len(parts) > 1 and parts[0].lower() not in _KNOWN_CATS \
            and 'misc' not in parts[0].lower() and 'positional' not in parts[0].lower() \
            and not parts[0].startswith('FFXIV Battle Jobs') \
            and any(p.lower() in _KNOWN_CATS for p in parts[1:]):
        parts = parts[1:]

    top = parts[0] if parts else ''

    if top.lower() == 'sharing channel' and len(parts) > 1:
        category = parts[1].lower()
        rest = '/'.join(parts[2:])

        if 'ultimate' in category:
            for key, abbrev in ULTIMATE_MAP.items():
                if key.lower() in path.lower():
                    return abbrev
            if 'fru' in path.lower() or 'futures rewritten' in path.lower():
                return 'FRU'
            # Match whole tags so STOP and DESKTOP cannot match TOP.
            if re.search(r'\bTOP\b', rest) or re.search(r'\bOmega Protocol\b', rest):
                return 'TOP'

        elif 'savage' in category:
            for p in parts[2:]:
                n = _normalize_fight_name(_strip_attribution(_strip_num_prefix(p)))
                if re.match(r'^[PM]\d+[SN]?$', n):
                    return n if n[-1] in ('S','N') else n + 'S'
            for p in parts[2:]:
                clean = _strip_num_prefix(p)
                for key, abbrev in RAID_ABBREV.items():
                    if key.lower() in clean.lower():
                        return abbrev + 'S'

        elif 'trial' in category:
            # Sharing Channel adds one level before the fight name.
            for p in parts[3:]:
                name = _strip_num_prefix(p)
                name = _strip_attribution(name)
                name = re.sub(r'(?:(?<!\s)\s++)?\([^()]*\)', '', name).strip()
                if name and name.lower() not in ('ex', 'savage', 'hard', 'network triggers',
                                                 'extreme', 'attempt at complex mechanics',
                                                 'weaponcounter'):
                    return name

        elif _word(r'disciples?', category) or _word(r'war', category):
            for p in reversed(parts):
                m = re.search(r'\b(WHM|SCH|AST|SGE|BLM|SMN|RDM|PCT|MNK|DRG|NIN|SAM|RPR|VPR|BRD|MCH|DNC|PLD|WAR|DRK|GNB|BLU)\b', p)
                if m:
                    return m.group(1)
            if 'hunt' in path.lower():
                return 'Hunts'
            return 'Job'

        elif 'variant' in category or 'criterion' in category:
            for p in reversed(parts[2:]):
                name = _strip_attribution(_strip_num_prefix(p))
                name = re.sub(r'(?:(?<!\s)\s++)?[\(\[][^\(\[\)\]]*[\)\]]', '', name).strip()
                if name and name.lower() not in ('unsorted', 'variant & criterion'):
                    return name

        else:
            for p in parts[2:]:
                name = _strip_attribution(p)
                name = re.sub(r'(?:(?<!\s)\s++)?[\(\[][^\(\[\)\]]*[\)\]]', '', name).strip()
                n = _normalize_fight_name(_strip_num_prefix(name))
                if re.match(r'^[PM]\d+[SN]?$', n):
                    return n if n[-1] in ('S','N') else n + 'S'
                for key, abbrev in _RAID_ABBREV_FULL.items():
                    if re.search(r'\b' + re.escape(key) + r'\b', name, re.I):
                        return abbrev
            for p in reversed(parts[2:]):
                name = _strip_attribution(_strip_num_prefix(p))
                name = re.sub(r'(?:(?<!\s)\s++)?[\(\[][^\(\[\)\]]*[\)\]]', '', name).strip()
                if name:
                    return name
        return ''

    if top.startswith('FFXIV Battle Jobs'):
        for p in reversed(parts):
            if p in JOB_MAP:
                return JOB_MAP[p]
            m = re.match(r'\d+ - ([A-Z]{2,3})$', p)
            if m:
                return m.group(1)
        return 'Job'

    if 'Misc' in top or 'Positional' in path:
        return 'Misc'

    if top == 'Eureka-Like':
        if _word(r'BA', path) or _word(r'Baldesion', path):
            return 'BA'
        if 'Delubrum' in path:
            return 'Delubrum Reginae'
        if 'Bozja' in path or 'Bozjan' in path:
            return 'Bozja'
        for p in parts[1:]:
            clean = _strip_num_prefix(p)
            if clean and clean not in ('Eureka-Like', 'Eureka', 'Eureka Callouts'):
                return clean
        return 'Eureka'

    if top == 'Eureka' or ('Eureka' in path and 'Anemos' in path):
        if 'Anemos' in path:
            return 'Anemos'
        if 'Pagos' in path:
            return 'Pagos'
        if 'Pyros' in path:
            return 'Pyros'
        if 'Hydatos' in path:
            return 'Hydatos'
        return 'Eureka'
    if 'Pagos' in path:
        return 'Pagos'

    if top == 'Hunts' or re.search(r'\bHunts\b', path):
        for p in parts:
            m = re.search(r'(\d+\.\d+)', p)
            if m:
                return f'Hunts {m.group(1)}'
        return 'Hunts'

    if _word(r'Duty_PartyFinder', path) or _word(r'Party', path):
        return 'Party Finder'

    if top == 'Pull':
        return 'Pull'

    if top == 'Trials':
        for p in parts[2:]:
            name = _strip_num_prefix(p)
            name = _strip_attribution(name)
            name = re.sub(r'(?:(?<!\s)\s++)?\([^()]*\)', '', name).strip()
            if name and name.lower() not in ('ex', 'savage', 'hard', 'network triggers',
                                              'extreme', 'attempt at complex mechanics',
                                              'weaponcounter'):
                return name
        return 'Trial'

    if top == 'Dungeons':
        if 'Deep Dungeons' in path:
            if 'Eureka Orthos' in path:
                return 'Eureka Orthos'
            return 'Deep Dungeon'
        if 'BLU' in path or 'Masked Carnival' in path:
            return 'BLU Masked Carnival'
        for p in reversed(parts):
            name = _strip_num_prefix(p)
            if name and not re.match(r'^\d+\.\d+', name) and \
               name not in ('Dungeons', '! - TTS Callouts', '# - Settings'):
                return name
        return 'Dungeon'

    if top == 'Ultimate':
        low = path.lower()
        if 'futures rewritten' in low or 'fru' in low:
            return 'FRU'
        for key, abbrev in ULTIMATE_MAP.items():
            if key.lower() in low:
                return abbrev
        if 'omega protocol' in low:
            return 'TOP'
        for p in parts[2:]:
            name = _strip_num_prefix(p)
            if name and 'network' not in name.lower():
                return re.sub(r'(?:(?<!\s)\s++)?\(Ultimate\)', '', name).strip()
        return ''

    if top == 'Alliance':
        for p in parts[2:]:
            name = re.sub(r'(?:(?<!\s)\s++)?[\(\[][^\(\[\)\]]*[\)\]]', '', _strip_num_prefix(p)).strip()
            if name:
                return name
        return ''

    if top == 'Field Operations':
        low = path.lower()
        if 'delubrum' in low:
            return 'Delubrum Reginae'
        if 'bozjan southern front' in low:
            return 'Bozja'
        for zone in ('Zadnor', 'Anemos', 'Pagos', 'Pyros', 'Hydatos'):
            if zone.lower() in low:
                return zone
        if 'occult' in low or 'forked tower' in low or 'crescent' in low:
            return 'Occult Crescent'
        for p in parts[2:]:
            name = _strip_num_prefix(p)
            if name:
                return name
        return ''

    if top == 'Unreal':
        _roles = {'trackers', 'weapon trackers', 'tanks', 'healers', 'ranged', 'melee', 'caster'}
        for p in parts[1:]:
            name = re.sub(r'(?:(?<!\s)\s++)?[\(\[][^\(\[\)\]]*[\)\]]', '', _strip_num_prefix(p)).strip()
            if name and name.lower() not in _roles:
                return f'{name} (Unreal)'
        return ''

    if top == 'Criterion':
        for p in parts[1:]:
            name = re.sub(r'(?:(?<!\s)\s++)?[\(\[][^\(\[\)\]]*[\)\]]', '', _strip_num_prefix(p)).strip()
            if name and name.lower() not in ('trash mobs', 'trackers'):
                return name
        return ''

    if top == 'Raids':
        if any('Ultimate' in p or 'Ultimates' in p for p in parts):
            for p in parts:
                for key, abbrev in ULTIMATE_MAP.items():
                    if key.lower() in p.lower():
                        return abbrev
            for p in parts:
                if 'Ultimate' in p:
                    name = _strip_num_prefix(p)
                    return re.sub(r'(?:(?<!\s)\s++)?\(Ultimate\)', '', name).strip()

        # Default eligible raid tiers to Savage unless normal or story is specified.
        is_savage = any(p.lower() == 'savage' or p.lower().endswith('(savage)') for p in parts)
        is_normal = any(p.lower() in ('normal', 'story') or p.lower().endswith('(normal)') for p in parts)

        for p in parts:
            clean = _strip_num_prefix(p)
            clean_nosav = re.sub(r'(?:(?<!\s)\s++)?\((?:savage|normal)\)', '', clean, flags=re.I).strip()
            for key, abbrev in RAID_ABBREV.items():
                if key.lower() in clean_nosav.lower():
                    return abbrev + ('N' if (is_normal and not is_savage) else 'S')

        skip = {'savage', 'normal', '! - tts callouts', '# - settings',
                'raids', '8-man raids', 'alliance raids', 'ultimates'}
        for p in reversed(parts):
            if p.lower() in skip:
                continue
            name = _strip_num_prefix(p)
            name = _strip_attribution(name)
            name = re.sub(r'(?:(?<!\s)\s++)?[\(\[][^\(\[\)\]]*[\)\]]', '', name).strip()
            if name:
                return name

    for p in parts:
        n = _normalize_fight_name(p)
        if re.match(r'^[PM]\d+[NS]$', n):
            return n
        if re.match(r'^[PM]\d+$', n):
            return n + 'S'

    return ''



def _split_top(s: str, sep: str) -> list[str]:
    """Split s on `sep` chars that sit at paren/bracket depth 0."""
    out, depth, cur = [], 0, ''
    for c in s:
        if c in '([':
            depth += 1
        elif c in ')]':
            depth = max(0, depth - 1)
        if c == sep and depth == 0:
            out.append(cur); cur = ''
        else:
            cur += c
    out.append(cur)
    return out


def _expand_class(body: str) -> list[str] | None:
    """Expand hex IDs matched by a character class, or return None."""
    if body.startswith('^'):
        return None
    chars, i = set(), 0
    while i < len(body):
        if i + 2 < len(body) and body[i + 1] == '-':
            lo, hi = body[i], body[i + 2]
            if lo.upper() not in HEX or hi.upper() not in HEX or lo > hi:
                return None
            for value in range(ord(lo), ord(hi) + 1):
                char = chr(value).upper()
                if char in HEX:
                    chars.add(char)
            i += 3
            continue
        c = body[i].upper()
        if c not in HEX:
            return None
        chars.add(c)
        i += 1
    return sorted(chars)


def expand_id_expr(expr: str, cap: int = 32, level: int = 0, *, exact: bool = False) -> list[str] | None:
    """Expand finite hex alternatives. Exact mode refuses unsupported IDs instead of filtering."""
    if exact and any(char.isspace() for char in expr):
        return None
    expr = expr.strip()
    if not expr or level > 20:
        return None

    def _finish(ids: Iterable[str]) -> list[str] | None:
        if level > 0 or exact:
            out = sorted(set(ids))
            if level == 0 and any(not 1 <= len(value) <= 8 for value in out):
                return None
        else:
            out = sorted({r for r in ids if 3 <= len(r) <= 6 and all(ch in HEX for ch in r)})
        return out or None
    # Limit group stripping because each pass scans the full expression.
    for _ in range(64):
        m = re.match(r"^\((?:\?P?<[^>]+>|\?:|\?'[^']+')?(.*)\)$", expr, re.S)
        if not m:
            break
        inner = m.group(1)
        depth, outermost = 0, True
        for c in inner:
            if c == '(':
                depth += 1
            elif c == ')':
                depth -= 1
                if depth < 0:
                    outermost = False; break
        if not outermost or depth != 0:
            break
        expr = inner.strip()
    else:
        return None
    alts = _split_top(expr, '|')
    if len(alts) > 1:
        out: set[str] = set()
        for a in alts:
            r = expand_id_expr(a, cap, level + 1, exact=exact)
            if r is None:
                return None
            out.update(r)
            if len(out) > cap:
                return None
        return _finish(out)
    results = ['']
    i = 0
    while i < len(expr):
        c = expr[i]
        if c == '(':
            depth, j = 0, i
            while j < len(expr):
                if expr[j] == '(':
                    depth += 1
                elif expr[j] == ')':
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if j >= len(expr):
                return None
            sub = expand_id_expr(expr[i:j + 1], cap, level + 1, exact=exact)
            if sub is None:
                return None
            results = [p + s for p in results for s in sub]
            i = j + 1
        elif c == '[':
            j = i + 1
            while j < len(expr) and expr[j] != ']':
                j += 2 if expr[j] == '\\' else 1
            if j >= len(expr):
                return None
            sub = _expand_class(expr[i + 1:j])
            if sub is None:
                return None
            results = [p + s for p in results for s in sub]
            i = j + 1
        elif c.upper() in HEX:
            results = [p + c.upper() for p in results]
            i += 1
        else:
            return None
        if len(results) > cap:
            return None
    return _finish(results)


def _normalize_repeats(rx: str) -> str:
    """Expand compact field repeats, (?:[^|]*\\|){3} becomes [^|]*\\|[^|]*\\|[^|]*\\|."""
    def rep(m):
        inner = m.group(1)
        try:
            n = int(m.group(2))
        except ValueError:
            # Leave excessive repeat counts literal, including values too long to parse.
            return m.group(0)
        return inner * n if n <= 10 else m.group(0)
    return re.sub(r'\(\?:([^()]*?(?:\\\||:))\)\{(\d+)\}', rep, rx)


def _fields_pipe(body: str) -> list[str]:
    out, depth, cur, i = [], 0, '', 0
    while i < len(body):
        c = body[i]
        if depth == 0 and body[i:i + 2] == r'\|':
            out.append(cur); cur = ''; i += 2; continue
        if c in '([':
            depth += 1
        elif c in ')]':
            depth = max(0, depth - 1)
        cur += c; i += 1
    out.append(cur)
    return out


def _fields_colon(body: str) -> list[str]:
    out, depth, cur = [], 0, ''
    for c in body:
        if c in '([':
            depth += 1
        elif c in ')]':
            depth = max(0, depth - 1)
        if c == ':' and depth == 0:
            out.append(cur); cur = ''
        else:
            cur += c
    out.append(cur)
    return out


PIPE_CAST = {'20', '21', '22', '23'}    # ability id at field index 3, after time, srcId, srcName
PIPE_STATUS = {'26', '30'}              # effect id at field index 1, after time
# Preserve both log types 21 and 22 for ability alternatives.
COLON_TYPES = {'14': ('20', 2), '15': ('21', 2), '16': ('22', 2),
               '1A': ('26', 0), '1E': ('30', 0), '1[56]': ('21|22', 2)}
_ACT_TYPES = {'20': 'StartsCasting', '21': 'ActionEffect', '22': 'AOEActionEffect',
              '26': 'StatusAdd', '30': 'StatusRemove'}


def _simple_field_limit(log_type: str, separator: str) -> int:
    """Local ID matching cannot preserve required columns beyond the actor prefix."""
    kinds = log_type.split('|')
    status = kinds[0] in PIPE_STATUS
    if separator == '|':
        if '23' in kinds:
            return 7
        return 9 if status else 8
    return 8 if status else 7


def extract_ids(regex: str, *, simple_only: bool = False) -> list[tuple[str, str]]:
    """Return the log_type and ability_id pairs the regex pins to literal hex ids, empty list if none."""
    if not regex:
        return []
    # XML attributes are already unescaped. A second pass would alter literal entities.
    rx = _normalize_repeats(regex)
    if simple_only:
        for group in re.finditer(r"\(\?(P?<([^>]+)>|'([^']+)')", rx):
            name = group[2] or group[3]
            if group[1].startswith('P') or re.fullmatch(r'\w+', name) is None:
                return []

    def supported_fields(fields, id_index, separator, log_type):
        if not simple_only:
            return True
        if (len(fields) <= id_index + 1 or len(fields) > _simple_field_limit(log_type, separator)
                or len(_split_top(fields[id_index], '|')) != 1):
            return False
        expression = re.sub(r"\(\?(?:<\w+>|'\w+')", '(', fields[id_index])
        if expression != expression.upper():
            return False
        wildcard = '[^' + separator + ']*'
        for index, field in enumerate(fields):
            if index == id_index:
                continue
            final = index == len(fields) - 1
            anchored = final and field.endswith('$')
            if final:
                if field == '':
                    continue
                field = field.removesuffix('$')
            for _ in range(20):
                group = re.fullmatch(r"\((?:\?<\w+>|\?:|\?'\w+')?(.+)\)", field)
                if group is None:
                    break
                field = group[1]
            if field != wildcard and not (final and field == '.*'):
                return False
            if anchored and field != '.*':
                return False
        return True

    m = re.match(r'^\^(\d+)\\\|(.*)$', rx, re.S)
    if m:
        lt, body = m.group(1), m.group(2)
        fields = _fields_pipe(body)
        if lt in PIPE_CAST and len(fields) > 3 and supported_fields(fields, 3, '|', lt):
            ids = expand_id_expr(fields[3], exact=simple_only)
            return [(lt, i) for i in ids] if ids else []
        if lt in PIPE_STATUS and len(fields) > 1 and supported_fields(fields, 1, '|', lt):
            ids = expand_id_expr(fields[1], exact=simple_only)
            return [(lt, i) for i in ids] if ids else []
        return []

    # Colon syntax can include a skip group or an ACT type name before the hex type.
    m = re.match(r'^(?:\\A|\^)(?:\.\{(?P<low>\d+)(?:,(?P<high>\d+))?\})?'
                 r'(?P<name>\(\?:\[\^:\]\*\)|\S+ )?(?P<type>1[456AE]|1\[56\]):(?P<body>.*)$', rx, re.S)
    if m and m['type'] in COLON_TYPES:
        lt, idx = COLON_TYPES[m['type']]
        if simple_only:
            name = m['name'] or ''
            if name not in {'', r'\S+ ', r'(?:[^:]*)', '.* ', '.+ ',
                            *(value + ' ' for value in _ACT_TYPES.values())}:
                return []
            try:
                low = int(m['low'] or '0')
                high = int(m['high'] or m['low'] or '0')
            except ValueError:
                return []
            kinds = []
            for kind in lt.split('|'):
                header = f'[12:00:00.123] {_ACT_TYPES[kind]} '
                if any(low <= offset <= high and re.fullmatch(name, header[offset:])
                       for offset in range(len(header) + 1)):
                    kinds.append(kind)
            lt = '|'.join(kinds)
            if not lt:
                return []
        fields = _fields_colon(m['body'])
        if len(fields) > idx and supported_fields(fields, idx, ':', lt):
            ids = expand_id_expr(fields[idx], exact=simple_only)
            return [(lt, i) for i in ids] if ids else []
    return []



def walk_xml(elem: ET.Element, path: str = '', depth: int = 0) -> Iterator[tuple[str, ET.Element]]:
    if depth > 128:
        return
    if any(elem.get(key, '').strip().lower() == 'true' for key in (
            'ZoneFilterEnabled', 'FFXIVZoneFilterEnabled', 'FFXIVJobFilterEnabled', 'EventFilterEnabled')):
        return
    name = elem.attrib.get('Name', '')
    fullpath = (path + '/' + name).strip('/') if name else path
    for child in elem:
        if child.tag == 'Trigger':
            yield fullpath, child
        else:
            yield from walk_xml(child, fullpath, depth + 1)


def extract_tts(trigger_elem) -> str | None:
    if trigger_elem.get('Source', 'Log') not in ('Log', 'FFXIVNetwork'):
        return None
    actions = [action for action in trigger_elem.findall('Actions/Action')
               if action.get('Enabled', 'true').strip().lower() != 'false']
    if len(actions) != 1 or actions[0].get('ActionType') != 'UseTTS':
        return None
    action = actions[0]
    for owner in (trigger_elem, action):
        legacy = owner.find('Conditions')
        if legacy is not None and len(legacy):
            return None
        condition = owner.find('Condition')
        if condition is not None and condition.get('Enabled', 'true').strip().lower() != 'false':
            return None
    # The local fallback cannot preserve action ordering, conditions or expressions.
    try:
        if float(action.get('ExecutionDelayExpression') or '0') != 0:
            return None
    except ValueError:
        return None
    text = action.get('UseTTSTextExpression', '').strip()
    return (text if text and '{' not in text and '⏎' not in text
            and not re.search(r'\$\d+', text) and not text.startswith('_') else None)


_SKIP_PATH_RE = re.compile(r'(?i)(?:^|[/ ])(debug|regression|log ?lines?|hello ?world|sandbox|settings)(?:$|[/ ])')

_EXTRA_ZONES = {
    'FRU': 'Futures Rewritten',
}


def _fallback_zone(fight: str, path: str) -> str:
    """Use zone names for field operations, alliance raids and criterion dungeons."""
    if not fight or re.match(r'^[A-Z]{1,3}\d+[NS]?$', fight) or fight.endswith('(Unreal)'):
        return ''
    if 'Field Operations' in path or 'Alliance' in path or 'Criterion' in path:
        return fight
    return ''


def load_zone_map(existing: list[dict]) -> dict[str, str]:
    counts: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for t in existing:
        if not isinstance(t, dict):
            continue
        fight, zone = t.get('fight', ''), t.get('zone_regex', '')
        if not isinstance(fight, str) or not isinstance(zone, str):
            continue
        if fight and zone:
            counts[fight][zone] += 1
    return {fight: c.most_common(1)[0][0] for fight, c in counts.items()}


MAX_XML_BYTES = 16 * 1024 * 1024


def parse_pack_xml(content: bytes, *, keep_comments: bool = False) -> ET.Element:
    parser = DefusedXMLParser(target=ET.TreeBuilder(insert_comments=keep_comments), forbid_dtd=True)
    parser.feed(content)
    return parser.close()


def convert_xml(xml_path: Path, zone_map: dict[str, str], *,
                content: bytes | None = None, strict: bool = False) -> list[dict]:
    try:
        if content is None:
            with xml_path.open("rb") as source:
                content = source.read(MAX_XML_BYTES + 1)
        if len(content) > MAX_XML_BYTES:
            raise ValueError("The XML file exceeds the 16 MiB import limit")
        # Scan the whole file for DTDs. Remove NULs to recognize UTF-16 declarations.
        head = content.replace(b'\x00', b'')
        if b'<!DOCTYPE' in head or b'<!ENTITY' in head:
            raise ValueError("DOCTYPE and ENTITY declarations are not supported")
        root = parse_pack_xml(content)
        if strict and (root.tag != 'TriggernometryExport' or root.find('ExportedFolder') is None):
            raise ValueError("The file is not a Triggernometry folder export")
    except (OSError, ET.ParseError, LookupError, ValueError) as e:
        if strict:
            raise
        print(f"  SKIP (parse error): {xml_path.name}: {e}", file=sys.stderr)
        return []

    results = []
    key_counts: dict[str, int] = {}
    suffixed = 0
    for folder_path, trigger in walk_xml(root):
        if _SKIP_PATH_RE.search(folder_path):
            continue
        regex = trigger.get('RegularExpression', '')
        pipe_syntax = re.match(r'^\^\d+\\\|', regex) is not None
        if pipe_syntax != (trigger.get('Source', 'Log') == 'FFXIVNetwork'):
            continue
        pairs = extract_ids(regex, simple_only=True)
        if not pairs:
            continue

        tts = extract_tts(trigger)
        if not tts:
            continue

        fight = path_to_fight(folder_path)
        zone = (zone_map.get(fight, '') or _EXTRA_ZONES.get(fight, '')
                or _fallback_zone(fight, folder_path))
        base_name = trigger.attrib.get('Name', '') or pairs[0][1]
        multi = len(pairs) > 1
        for log_type, ability_id in pairs:
            # Include the fight in the stable ID because fights can reuse ability IDs.
            key = f'{fight}\n{log_type}\n{ability_id}'
            n = key_counts.get(key, 0)
            key_counts[key] = n + 1
            if n:
                key = f'{key}\n{n}'
                suffixed += 1
            row = {
                'id':            str(uuid.uuid5(_ID_NS, key)),
                'name':          f'{base_name} [{ability_id}]' if multi else base_name,
                'fight':         fight,
                'log_type':      log_type,
                'ability_id':    ability_id,
                'ability_regex': '',
                'zone_regex':    zone,
                'tts_text':      tts,
                'cooldown_s':    5.0,
                'enabled':       False,
            }
            if log_type in ('26', '30'):
                row['status_scope'] = 'any'
            results.append(row)

    if suffixed:
        print(f"  suffixed {suffixed} repeated-key row id(s): {xml_path.name}", file=sys.stderr)

    return results



def main() -> None:
    out_path = Path(sys.argv[1]) if len(sys.argv) > 1 else EXISTING_JSON

    try:
        existing: list[dict] = json.loads(EXISTING_JSON.read_text(encoding='utf-8'))
    except (OSError, ValueError) as e:
        print(f"  ERROR: cannot read {EXISTING_JSON}: {e}", file=sys.stderr)
        sys.exit(1)
    if not isinstance(existing, list):
        print(f"  ERROR: {EXISTING_JSON} must hold a JSON array of triggers", file=sys.stderr)
        sys.exit(1)
    def _dedup_keys(log_type: str, ability_id: str) -> set[tuple[str, str]]:
        lts = [p.strip() for p in str(log_type).split('|') if p.strip()]
        ids = [p.strip().upper() for p in str(ability_id).split('|') if p.strip()]
        return {(lt, aid) for lt in lts for aid in ids}

    existing_keys: set[tuple] = set()
    for t in existing:
        if not isinstance(t, dict):
            continue
        # Match the runtime's coercion of numeric IDs to strings.
        aid = str(t.get('ability_id', '')).upper()
        lt  = t.get('log_type', '')
        if aid:
            existing_keys |= _dedup_keys(lt, aid)

    zone_map = load_zone_map(existing)

    print(f"Existing triggers: {len(existing)} ({len(existing_keys)} unique ability keys, "
          f"{len(zone_map)} fight->zone mappings)", file=sys.stderr)

    xml_files: list[Path] = []
    for src in SOURCE_DIRS:
        if src.exists():
            xml_files.extend(p for p in src.rglob('*') if p.suffix.lower() == '.xml')
        else:
            print(f"  WARN: source dir not found: {src}", file=sys.stderr)

    xml_files = [
        f for f in xml_files
        if not any(part.startswith('.') for part in f.parts) and 'pom.xml' not in f.name
        and f.stem not in ('Settings', 'examples', 'RDM_Gauge_Example',
                            'BLM_Gauge_Example', 'Auto-Attack_Example',
                            'ffxiv_ahos_debug', 'ffxiv_ahos_experimental_triggers',
                            'Honk', 'Paisley Park')
    ]

    print(f"Processing {len(xml_files)} XML files...", file=sys.stderr)

    new_triggers: list[dict] = []
    seen_keys: set[tuple] = set(existing_keys)
    counts = {'total': 0, 'dup_existing': 0, 'dup_new': 0, 'added': 0}

    for xml_path in sorted(xml_files):
        converted = convert_xml(xml_path, zone_map)
        file_added = 0
        for t in converted:
            counts['total'] += 1
            keys = _dedup_keys(t['log_type'], t['ability_id'])
            if keys & seen_keys:
                if keys & existing_keys:
                    counts['dup_existing'] += 1
                else:
                    counts['dup_new'] += 1
                continue
            seen_keys |= keys
            new_triggers.append(t)
            file_added += 1
            counts['added'] += 1
        if file_added:
            print(f"  +{file_added:3d}  {xml_path.name}", file=sys.stderr)

    merged = existing + new_triggers
    tmp_path = out_path.with_name(out_path.name + '.tmp')
    tmp_path.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding='utf-8')
    os.replace(tmp_path, out_path)

    print("\nDone.", file=sys.stderr)
    print(f"  Scanned:           {counts['total']}", file=sys.stderr)
    print(f"  Dup (existing):    {counts['dup_existing']}", file=sys.stderr)
    print(f"  Dup (within new):  {counts['dup_new']}", file=sys.stderr)
    print(f"  Added:             {counts['added']}", file=sys.stderr)
    print(f"  Total in output:   {len(merged)}", file=sys.stderr)
    print(f"  Written to:        {out_path}", file=sys.stderr)


if __name__ == '__main__':
    main()
