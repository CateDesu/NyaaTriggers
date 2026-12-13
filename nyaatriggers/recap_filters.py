# Keep mixed defensive buffs and unknown encounter statuses visible.
OFFENSIVE_STATUSES = {
    'Acceleration': (1238,),
    'Aetherhues': (3675, 4100),
    'Aetherhues II': (3676, 4101),
    'Arcane Circle': (2599,),
    'Barrage': (128, 1407),
    'Battle High': (653,),
    'Battle Litany': (786, 1414),
    'Battle Voice': (141,),
    'Berserk': (86, 3257),
    'Brotherhood': (1185, 2174),
    'Bunshin': (1954, 2010),
    'Circle of Sacrifice': (2600,),
    'Dance of the Dawn Ready': (3869,),
    'Delirium': (3836,),
    'Devilment': (1825,),
    'Divination': (1878,),
    'Embolden': (1239, 1297),
    'Enhanced Cross Reaping': (2591,),
    'Enhanced Gallows': (2589,),
    'Enhanced Gibbet': (2588, 2855),
    'Enhanced Void Reaping': (2590, 2857),
    'Enochian': (868,),
    'Enshrouded': (2593, 2863),
    'Esprit': (1847, 1848, 2025, 2051),
    'Fight or Flight': (76,),
    'Finishing Move Ready': (3868,),
    'Firestarter': (165,),
    'Flanksbane Venom': (3646,),
    'Flankstung Venom': (3645,),
    'Flourishing Finish': (2698,),
    'Flourishing Flow': (3018,),
    'Flourishing Symmetry': (3017,),
    'Fourfold Fan Dance': (2699,),
    'Fugetsu': (1298,),
    'Fuka': (1299,),
    'Hammer Time': (3680,),
    "Hawk's Eye": (123, 3861),
    'Higi': (3850,),
    'Hindsbane Venom': (3648,),
    'Hindstung Venom': (3647,),
    "Hunter's Instinct": (3668, 4120),
    'Huton': (500, 3616),
    'Immortal Sacrifice': (2592, 3204),
    'Inner Release': (1177,),
    'Inspiration': (3689,),
    'Kassatsu': (497,),
    'Lance Charge': (1864, 3258),
    'Last Dance Ready': (3867,),
    'Left Eye': (1184, 1454),
    'Ley Lines': (737,),
    'Manafication': (1971,),
    'Meat and Mead': (360,),
    'Meditative Brotherhood': (1182, 2173),
    'Meikyo Shisui': (1233,),
    'Monochrome Tones': (3691,),
    'Mudra': (496,),
    'No Mercy': (1831,),
    'Ogi Namikiri Ready': (2959,),
    'Perfect Balance': (110,),
    'Phantom Kamaitachi Ready': (2723,),
    'Power Surge': (120, 2720),
    'Proper Care': (362,),
    'Radiant Finale': (2722, 2964),
    'Raging Strikes': (125,),
    'Rainbow Bright': (3679,),
    'Reawakened': (3670, 4094),
    'Requiescat': (1368, 1369),
    'Riddle of Fire': (1181, 1413),
    'Riddle of Wind': (1244, 1364, 2687),
    'Right Eye': (1183, 1453, 1910),
    'Searing Light': (2703,),
    'Silken Flow': (2694,),
    'Silken Symmetry': (2693,),
    'Soul Reaver': (2587, 2854),
    'Soulsow': (2594, 2750),
    'Standard Finish': (1821, 2024, 2105, 2113),
    'Standard Step': (1818, 2023),
    'Starry Muse': (3685,),
    "Storm's Eye": (90,),
    'Straight Shot Ready': (122,),
    'Subtractive Palette': (3674, 4102),
    'Suiton': (507, 2839),
    'Surging Tempest': (2677,),
    'Swiftscaled': (3669, 4121),
    'Technical Finish': (1822, 2050),
    'Technical Step': (1819, 2049),
    'Ten Chi Jin': (1186,),
    'Tendo': (3856,),
    'The Arrow': (831, 1884, 3402),
    'The Balance': (829, 1338, 1882, 3887),
    'The Heat of Battle': (365,),
    'The Spear': (832, 1885, 3889),
    'Threefold Fan Dance': (1820,),
    'Thundercloud': (164, 1365),
    'Thunderhead': (3870,),
    'Triplecast': (1211,),
    'Tsubame-gaeshi Ready': (3852,),
}

DEFAULT_HIDDEN_STATUSES = frozenset(str(ident) for ids in OFFENSIVE_STATUSES.values() for ident in ids)

TARGETED_DEFENSES = {
    'Intervention': (1174, 2020, 2675, 2676),
    'Covered': (81, 1301, 2413, 4352),
    'Blackest Night': (1178, 1308),
    'Oblation': (2682,),
    'Nascent Glint': (1858, 2062, 2679, 2680, 3031),
    'Heart of Stone': (1840,),
    'Heart of Corundum': (2683, 2684, 2685, 4295, 4296),
    'Aquaveil': (2708, 3086),
    'Divine Benison': (1218, 1404),
    'Galvanize': (297, 1331, 1918, 3087, 3088),
    'Eukrasian Diagnosis': (2607, 2608, 2865, 3109),
    'Haima': (2612, 2642, 2869, 2870),
    'Taurochole': (2619,),
    'Intersection': (1889, 4040),
    'Exaltation': (2717,),
    'Protraction': (2710,),
    'The Bole': (830, 1339, 3890),
    'The Spire': (3892,),
}

TARGETED_MITIGATION_STATUSES = frozenset(str(ident) for ids in TARGETED_DEFENSES.values() for ident in ids)


def hidden_statuses(settings):
    saved = settings.get("recap_hidden_statuses")
    if isinstance(saved, list):
        return {key for key in saved if isinstance(key, str)}
    return set(DEFAULT_HIDDEN_STATUSES)


def status_key(status):
    return str(status["id"]) if status.get("id") else "name:" + status["name"]


def is_placeholder_status_name(name):
    return not name or name.startswith(("Status ", "Unknown_", "_rsv_"))


def collect_recap_statuses(known, death, *, by_id=False):
    def remember(ident, name):
        if by_id and (type(ident) is not int or not 0 < ident <= 65535):
            return
        status = {"id": ident, "name": name}
        key = status_key(status)
        previous = known.get(key)
        if (previous is None or not previous["name"]
                or (is_placeholder_status_name(previous["name"]) and not is_placeholder_status_name(name))):
            known[key] = status

    for status in death["statuses"]:
        remember(status.get("id"), status["name"])
    for event in death["events"]:
        for key in ("statuses", "source_statuses"):
            for status in event.get(key, []):
                remember(status.get("id"), status["name"])
        ident = event.get("status_id")
        if type(ident) is int and ident > 0:
            name = f"Status {ident:X}" if event["kind"] in ("dot", "hot") else event["name"]
            remember(ident, name)
