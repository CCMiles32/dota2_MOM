"""Build the complete Midway of Madness item, cost, stat, and crafting-tree catalog from Valve VPK data.

Covers 100% of Midway of Madness items:
  - All 25 Antiques (with full multi-level, multi-variant recipes & LTO upgrade shortcuts)
  - All Hero Core Pool items
  - All Limited-Time Offer (LTO) items & Socket Tools
  - All Intermediate craftable items (Vambrace, Enchanted Quiver, Keen Optic, Quickening Charm,
    Fairy's Trinket, Broom Handle, Vampire Fangs, Pelt of the Old Wolf, Dagon 1–5, Necronomicon 1–3, etc.)
  - All Base shop components

Single source of truth imported by `export_dashboard_data.py`, `build_dashboard.py`, and `fetch_icons.py`.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from build_lookups import parse_kv1_blocks, parse_kv1_flat_pairs

REPO_ROOT = Path(__file__).resolve().parent.parent

# Canonicalize Valve's dual Dark Carnival / base internal names that represent the same shop item
CANONICAL_ITEM_ALIAS: dict[str, str] = {
    "item_boots_of_bearing": "item_dc_boots_of_bearing",
    "item_tranquil_boots": "item_dc_tranquil_boots",
}

# Official Dota 2 display names for standard items not re-localized in addon_english.txt
OFFICIAL_ITEM_NAMES: dict[str, str] = {
    "item_aether_lens": "Aether Lens",
    "item_aghanims_shard": "Aghanim's Shard",
    "item_ancient_janggo": "Drum of Endurance",
    "item_arcane_blink": "Arcane Blink",
    "item_arcane_boots": "Arcane Boots",
    "item_armlet": "Armlet of Mordiggian",
    "item_assault": "Assault Cuirass",
    "item_belt_of_strength": "Belt of Strength",
    "item_berserkers_sabatons": "Berserker's Sabatons",
    "item_bfury": "Battle Fury",
    "item_black_king_bar": "Black King Bar",
    "item_blade_of_alacrity": "Blade of Alacrity",
    "item_blades_of_attack": "Blades of Attack",
    "item_blight_stone": "Blight Stone",
    "item_blink": "Blink Dagger",
    "item_blitz_knuckles": "Blitz Knuckles",
    "item_bloodstone": "Bloodstone",
    "item_bloodthorn": "Bloodthorn",
    "item_boots": "Boots of Speed",
    "item_boots_of_bearing": "Boots of Bearing",
    "item_boots_of_elves": "Band of Elvenskin",
    "item_bracer": "Bracer",
    "item_broadsword": "Broadsword",
    "item_broom_handle": "Broom Handle",
    "item_buckler": "Buckler",
    "item_butterfly": "Butterfly",
    "item_caduceus": "Caduceus",
    "item_chainmail": "Chainmail",
    "item_chasm_stone": "Chasm Stone",
    "item_circlet": "Circlet",
    "item_claymore": "Claymore",
    "item_cloak": "Cloak",
    "item_consecrated_wraps": "Consecrated Wraps",
    "item_crellas_crozier": "Crella's Crozier",
    "item_crimson_guard": "Crimson Guard",
    "item_crown": "Crown",
    "item_cyclone": "Eul's Scepter of Divinity",
    "item_dagon": "Dagon (Lvl 1)",
    "item_dagon_2": "Dagon (Lvl 2)",
    "item_dagon_3": "Dagon (Lvl 3)",
    "item_dagon_4": "Dagon (Lvl 4)",
    "item_dagon_5": "Dagon (Lvl 5)",
    "item_dc_boots_of_bearing": "Boots of Bearing",
    "item_dc_tranquil_boots": "Tranquil Boots",
    "item_demon_edge": "Demon Edge",
    "item_desolator": "Desolator",
    "item_devastator": "Parasma",
    "item_diadem": "Diadem",
    "item_dragon_lance": "Dragon Lance",
    "item_eagle": "Eaglesong",
    "item_echo_sabre": "Echo Sabre",
    "item_energy_booster": "Energy Booster",
    "item_ethereal_blade": "Ethereal Blade",
    "item_falcon_blade": "Falcon Blade",
    "item_fluffy_hat": "Fluffy Hat",
    "item_force_staff": "Force Staff",
    "item_gauntlets": "Gauntlets of Strength",
    "item_ghost": "Ghost Scepter",
    "item_glimmer_cape": "Glimmer Cape",
    "item_gloves": "Gloves of Haste",
    "item_greater_crit": "Daedalus",
    "item_guardian_greaves": "Guardian Greaves",
    "item_gungir": "Gleipnir",
    "item_harpoon": "Harpoon",
    "item_headdress": "Headdress",
    "item_helm_of_iron_will": "Helm of Iron Will",
    "item_hurricane_pike": "Hurricane Pike",
    "item_hydras_breath": "Hydra's Breath",
    "item_hyperstone": "Hyperstone",
    "item_kaya": "Kaya",
    "item_kaya_and_sange": "Kaya and Sange",
    "item_lesser_crit": "Crystalys",
    "item_lifesteal": "Morbid Mask",
    "item_maelstrom": "Maelstrom",
    "item_mage_slayer": "Mage Slayer",
    "item_manta": "Manta Style",
    "item_mantle": "Mantle of Intelligence",
    "item_mask_of_madness": "Mask of Madness",
    "item_mekansm": "Mekansm",
    "item_meteor_hammer": "Meteor Hammer",
    "item_mithril_hammer": "Mithril Hammer",
    "item_mjollnir": "Mjollnir",
    "item_monkey_king_bar": "Monkey King Bar",
    "item_moon_shard": "Moon Shard",
    "item_mystic_staff": "Mystic Staff",
    "item_necronomicon": "Necronomicon (Lvl 1)",
    "item_necronomicon_2": "Necronomicon (Lvl 2)",
    "item_necronomicon_3": "Necronomicon (Lvl 3)",
    "item_necronomicon_4": "Book of the Dead",
    "item_null_talisman": "Null Talisman",
    "item_oblivion_staff": "Oblivion Staff",
    "item_octarine_core": "Octarine Core",
    "item_ogre_axe": "Ogre Axe",
    "item_orb_of_frost": "Orb of Frost",
    "item_orb_of_venom": "Orb of Venom",
    "item_orchid": "Orchid Malevolence",
    "item_overwhelming_blink": "Overwhelming Blink",
    "item_pavise": "Pavise",
    "item_pelt_of_the_old_wolf": "Pelt of the Old Wolf",
    "item_pers": "Perseverance",
    "item_phase_boots": "Phase Boots",
    "item_phylactery": "Phylactery",
    "item_pipe": "Pipe of Insight",
    "item_platemail": "Platemail",
    "item_point_booster": "Point Booster",
    "item_power_treads": "Power Treads",
    "item_quarterstaff": "Quarterstaff",
    "item_quelling_blade": "Quelling Blade",
    "item_radiance": "Radiance",
    "item_reaver": "Reaver",
    "item_refresher": "Refresher Orb",
    "item_relic": "Sacred Relic",
    "item_ring_of_basilius": "Ring of Basilius",
    "item_ring_of_health": "Ring of Health",
    "item_ring_of_protection": "Ring of Protection",
    "item_ring_of_regen": "Ring of Regen",
    "item_ring_of_tarrasque": "Ring of Tarrasque",
    "item_ristuls_devotion": "Ristul's Devotion",
    "item_robe": "Robe of the Magi",
    "item_rod_of_atos": "Rod of Atos",
    "item_sange": "Sange",
    "item_sange_and_yasha": "Sange and Yasha",
    "item_satanic": "Satanic",
    "item_shadow_amulet": "Shadow Amulet",
    "item_shawl": "Shawl",
    "item_shivas_guard": "Shiva's Guard",
    "item_skadi": "Eye of Skadi",
    "item_slippers": "Slippers of Agility",
    "item_sobi_mask": "Sage's Mask",
    "item_solar_crest": "Solar Crest",
    "item_soul_booster": "Soul Booster",
    "item_soul_ring": "Soul Ring",
    "item_specialists_array": "Specialist's Array",
    "item_splintmail": "Splintmail",
    "item_staff_of_wizardry": "Staff of Wizardry",
    "item_starforge": "Starforge",
    "item_swift_blink": "Swift Blink",
    "item_talisman_of_evasion": "Talisman of Evasion",
    "item_tiara_of_selemene": "Tiara of Selemene",
    "item_tranquil_boots": "Tranquil Boots",
    "item_ultimate_orb": "Ultimate Orb",
    "item_ultimate_scepter": "Aghanim's Scepter",
    "item_vampire_fangs": "Vampire Fangs",
    "item_vanguard": "Vanguard",
    "item_veil_of_discord": "Veil of Discord",
    "item_vitality_booster": "Vitality Booster",
    "item_vladmir": "Vladmir's Offering",
    "item_void_stone": "Void Stone",
    "item_voodoo_mask": "Voodoo Mask",
    "item_wind_lace": "Wind Lace",
    "item_wind_waker": "Wind Waker",
    "item_witch_blade": "Witch Blade",
    "item_wizard_hat": "Wizard Hat",
    "item_wraith_band": "Wraith Band",
    "item_yasha": "Yasha",
    "item_yasha_and_kaya": "Yasha and Kaya",
}

# Common player abbreviations for instant search
SEARCH_ALIASES: dict[str, str] = {
    "item_black_king_bar": "bkb",
    "item_bfury": "bfury bf",
    "item_assault": "ac",
    "item_sange_and_yasha": "sny s&y",
    "item_kaya_and_sange": "kns k&s",
    "item_yasha_and_kaya": "ynk y&k",
    "item_mask_of_madness": "mom",
    "item_ultimate_scepter": "aghs scepter",
    "item_aghanims_shard": "shard",
    "item_necronomicon_4": "botd necro 4",
    "item_necronomicon": "necro 1",
    "item_necronomicon_2": "necro 2",
    "item_necronomicon_3": "necro 3",
    "item_monkey_king_bar": "mkb",
    "item_guardian_greaves": "greaves gg boots",
    "item_power_treads": "pt treads",
    "item_greater_crit": "crit daedalus",
    "item_lesser_crit": "crit crystalys",
    "item_ethereal_blade": "eblade",
    "item_cyclone": "euls cyclone",
    "item_pers": "pers",
    "item_dc_boots_of_bearing": "bob drums boots",
    "item_dc_arcanists_armor": "arcanist",
    "item_dc_vindicators_axe": "vindicator",
    "item_dc_princes_knife": "prince",
    "item_dc_devils_will": "devil dagon 6",
    "item_dc_giants_ring": "giant",
    "item_watchers_gaze": "watcher deso",
    "item_treads_of_ermacor": "ermacor treads",
    "item_slippers_of_the_abyss": "abyss phase",
}

# Valve localization $variable expansions for item stat headers
DOLLAR_STAT_LABELS: dict[str, str] = {
    "$str": "Strength",
    "$agi": "Agility",
    "$int": "Intelligence",
    "$all": "All Attributes",
    "$selected_attrib": "Selected Attribute",
    "$damage": "Attack Damage",
    "$armor": "Armor",
    "$health": "Health",
    "$mana": "Mana",
    "$hp_regen": "Health Regen",
    "$mana_regen": "Mana Regen",
    "$spell_resist": "Magic Resistance",
    "$evasion": "Evasion",
    "$attack": "Attack Speed",
    "$move_speed": "Move Speed",
    "$cast_range": "Cast Range",
    "$attack_range": "Attack Range",
    "$attack_range_melee": "Attack Range (Melee)",
    "$aoe_bonus": "AoE Radius",
    "$cooldown_reduction": "Cooldown Reduction",
    "$lifesteal": "Lifesteal",
    "$spell_lifesteal": "Spell Lifesteal",
    "$restoration_amp": "HP Regen / Lifesteal Amp",
    "$debuff_amp": "Debuff Amp",
    "$manacost_reduction": "Mana Cost Reduction",
    "$status_resist": "Status Resistance",
    "$projectile_speed": "Projectile Speed",
    "$spell_amp": "Spell Amplification",
}

# Ordered fallback AbilityValues -> (label, is_percent) for standard Dota items lacking custom stat loc
FALLBACK_STAT_SPECS: list[tuple[str, str, bool]] = [
    ("bonus_all_stats", "All Attributes", False),
    ("bonus_strength", "Strength", False),
    ("bonus_str", "Strength", False),
    ("bonus_agility", "Agility", False),
    ("bonus_agi", "Agility", False),
    ("bonus_intellect", "Intelligence", False),
    ("bonus_int", "Intelligence", False),
    ("bonus_damage", "Attack Damage", False),
    ("bonus_attack_damage", "Attack Damage", False),
    ("damage", "Attack Damage", False),
    ("bonus_damage_melee", "Damage (Melee)", False),
    ("bonus_damage_range", "Damage (Ranged)", False),
    ("bonus_attack_speed", "Attack Speed", False),
    ("attack_speed", "Attack Speed", False),
    ("bonus_armor", "Armor", False),
    ("armor", "Armor", False),
    ("bonus_health", "Health", False),
    ("bonus_hp", "Health", False),
    ("bonus_mana", "Mana", False),
    ("bonus_health_regen", "Health Regen", False),
    ("hp_regen", "Health Regen", False),
    ("health_regen", "Health Regen", False),
    ("bonus_regen", "Health Regen", False),
    ("bonus_mana_regen", "Mana Regen", False),
    ("mana_regen", "Mana Regen", False),
    ("bonus_magical_armor", "Magic Resistance", True),
    ("bonus_spell_resist", "Magic Resistance", True),
    ("magic_resistance", "Magic Resistance", True),
    ("bonus_evasion", "Evasion", True),
    ("evasion", "Evasion", True),
    ("bonus_movement_speed", "Move Speed", False),
    ("bonus_move_speed", "Move Speed", False),
    ("movement_speed", "Move Speed", False),
    ("movement_speed_percent_bonus", "Move Speed", True),
    ("bonus_movement_speed_pct", "Move Speed", True),
    ("spell_amp", "Spell Amp", True),
    ("bonus_spell_amp", "Spell Amp", True),
    ("bonus_cooldown", "Cooldown Reduction", True),
    ("lifesteal_percent", "Lifesteal", True),
    ("attack_lifesteal", "Lifesteal", True),
    ("spell_lifesteal", "Spell Lifesteal", True),
    ("hero_lifesteal", "Spell Lifesteal", True),
    ("status_resistance", "Status Resistance", True),
    ("slow_resistance", "Slow Resistance", True),
    ("hp_regen_amp", "HP Regen Amp", True),
    ("mana_regen_multiplier", "Mana Regen Amp", True),
    ("cast_range_bonus", "Cast Range", False),
    ("self_cast_range", "Cast Range", False),
    ("attack_range_bonus", "Attack Range", False),
    ("base_attack_range", "Attack Range", False),
    ("melee_attack_range", "Melee Attack Range", False),
    ("aoe_bonus", "AoE Bonus", False),
    ("bonus_aoe", "AoE Bonus", False),
    ("debuff_amp", "Debuff Amp", True),
    ("cast_speed_pct", "Cast Speed", True),
]


def _canon(ik: str) -> str:
    return CANONICAL_ITEM_ALIAS.get(ik, ik)


def _extract_av_str(val: Any) -> str:
    if isinstance(val, dict):
        val = val.get("value", "")
    s = str(val or "").strip()
    # For multi-level space-separated values (e.g. Dagon "400 500 600 700 800"), take first or keep slash-formatted
    parts = s.split()
    if not parts:
        return ""
    if len(parts) == 1:
        # Strip trailing .000000
        if re.fullmatch(r"-?\d+\.\d+", parts[0]):
            f = float(parts[0])
            return str(int(f)) if f.is_integer() else f"{f:g}"
        return parts[0]
    return "/".join(parts)


def _extract_av_num(val: Any) -> float | None:
    s = _extract_av_str(val)
    if not s or "/" in s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _format_stat_pills(ik: str, blk: dict[str, Any], loc: dict[str, str]) -> list[str]:
    av = blk.get("AbilityValues")
    if not isinstance(av, dict) or not av:
        return []

    pills: list[str] = []
    seen_labels: set[str] = set()

    # 1. Prefer official Valve stat loc strings for custom/overridden items
    pfx = f"dota_tooltip_ability_{ik.lower()}_"
    loc_lower = {k.lower(): v for k, v in loc.items() if k.lower().startswith(pfx)}
    used_fields: set[str] = set()

    for field, raw_val in av.items():
        lk = pfx + field.lower()
        if lk not in loc_lower:
            continue
        tmpl = loc_lower[lk].strip()
        if not tmpl or tmpl.endswith(":"):
            continue
        num = _extract_av_num(raw_val)
        vstr = _extract_av_str(raw_val)
        if not vstr or (num is not None and abs(num) < 1e-9):
            continue
        is_pct = tmpl.startswith("%")
        t = tmpl.lstrip("%").strip()
        sign = "+" if t.startswith("+") else ""
        t = t.lstrip("+").strip()
        for dk, dv in DOLLAR_STAT_LABELS.items():
            if t == dk:
                t = dv
                break
        if t.startswith("$"):
            t = t[1:].replace("_", " ").title()
        val_disp = f"{sign}{vstr}{'%' if is_pct else ''}"
        pill = f"{val_disp} {t}".strip()
        if pill not in seen_labels:
            pills.append(pill)
            seen_labels.add(pill)
            used_fields.add(field)

    # 2. If no custom loc stats found (e.g. standard Dota base/core items), use clean AbilityValues mapping
    if not pills:
        for field, lbl, is_pct in FALLBACK_STAT_SPECS:
            if field not in av or field in used_fields:
                continue
            # Avoid picking Dagon/nuke damage as "Attack Damage" when item is a spell nuke item
            if field == "damage" and ik in ("item_dagon", "item_dagon_2", "item_dagon_3", "item_dagon_4", "item_dagon_5", "item_dc_devils_will"):
                continue
            if field == "movement_speed" and ik in ("item_dc_minotaur_horn",):
                continue
            raw_val = av[field]
            num = _extract_av_num(raw_val)
            vstr = _extract_av_str(raw_val)
            if not vstr or (num is not None and abs(num) < 1e-9):
                continue
            # Skip multi-value Dagon level arrays unless single level
            if "/" in vstr:
                continue
            if num is not None and num < 0:
                continue
            if lbl in seen_labels:
                continue
            pills.append(f"+{vstr}{'%' if is_pct else ''} {lbl}")
            seen_labels.add(lbl)
            if len(pills) >= 7:
                break

    return pills[:8]


def _format_description(ik: str, blk: dict[str, Any], loc: dict[str, str]) -> list[dict[str, str]]:
    """Return structured active/passive sections [{title, text}] from Valve localization + AbilityValues."""
    raw_desc = (
        loc.get(f"DOTA_Tooltip_ability_{ik}_Description")
        or loc.get(f"DOTA_Tooltip_Ability_{ik}_Description")
        or ""
    ).strip()
    if not raw_desc:
        return []

    av = blk.get("AbilityValues") if isinstance(blk.get("AbilityValues"), dict) else {}
    av_flat = {str(k).lower(): _extract_av_str(v) for k, v in av.items()}

    # Add top-level Ability* scalar properties (cooldown, charges, restore time, cast range, mana cost)
    for fk, fv in blk.items():
        if isinstance(fv, (str, int, float)) and fk.startswith("Ability"):
            kl = fk.lower()
            if kl not in av_flat:
                av_flat[kl] = _extract_av_str(fv)

    # Replace %% -> literal %, and %var% -> AbilityValues value
    txt = raw_desc.replace("\\n", "\n")
    txt = re.sub(r"<br\s*/?>", "\n", txt, flags=re.I)

    def _sub_var(m: re.Match[str]) -> str:
        key = m.group(1).lower()
        if key in av_flat and av_flat[key]:
            return av_flat[key]
        if key == "active_damage":
            return "bonus"
        return key.replace("_", " ")

    # First replace %identifier% (word chars), then collapse %% -> %
    txt = re.sub(r"%([a-zA-Z_][a-zA-Z0-9_]*)%", _sub_var, txt)
    txt = txt.replace("%%", "%")
    # Strip <font ...>...</font> and other inline HTML except <h1>...</h1>
    txt = re.sub(r"</?(?!h1\b)[a-zA-Z][^>]*>", "", txt)

    sections: list[dict[str, str]] = []
    # Split by <h1>Title</h1> blocks
    parts = re.split(r"<h1>(.*?)</h1>", txt, flags=re.I | re.S)
    if len(parts) == 1:
        cleaned = re.sub(r"\s+", " ", parts[0]).strip()
        if cleaned:
            sections.append({"title": "", "text": cleaned})
    else:
        lead = re.sub(r"\s+", " ", parts[0]).strip()
        if lead:
            sections.append({"title": "", "text": lead})
        for i in range(1, len(parts), 2):
            title = re.sub(r"\s+", " ", parts[i]).strip().rstrip(":")
            body = re.sub(r"\n{2,}", "\n", parts[i + 1] if i + 1 < len(parts) else "")
            body = re.sub(r"[ \t]+", " ", body).strip()
            if title or body:
                sections.append({"title": title, "text": body})

    return sections


def build_item_catalog(repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    """Parse VPK files + mom_items.json + mom_shop_rules.json into the complete item & antique catalog."""
    vpk_dir = repo_root / "data" / "vpk"
    data_dir = repo_root / "data"

    rules = json.loads((data_dir / "mom_shop_rules.json").read_text(encoding="utf-8"))
    mom_items_raw = json.loads((data_dir / "mom_items.json").read_text(encoding="utf-8"))
    mom_by_int = {v["internal_name"]: v for v in mom_items_raw.values()}

    loc: dict[str, str] = {}
    for fn in ("addon_english.txt", "dark_carnival_game_mode_english.txt", "dark_carnival_item_rarity_english.txt"):
        p = vpk_dir / fn
        if p.exists():
            loc.update(parse_kv1_flat_pairs(p))

    base_blocks = parse_kv1_blocks(vpk_dir / "items.txt").get("DOTAAbilities", {}) if (vpk_dir / "items.txt").exists() else {}
    cust_blocks = parse_kv1_blocks(vpk_dir / "npc_items_custom.txt").get("DOTAAbilities", {}) if (vpk_dir / "npc_items_custom.txt").exists() else {}

    merged: dict[str, dict[str, Any]] = {}
    for src_tag, blks in (("base", base_blocks), ("custom", cust_blocks)):
        for k, v in blks.items():
            if not isinstance(v, dict):
                continue
            if k not in merged:
                merged[k] = dict(v)
                merged[k]["_src"] = src_tag
            else:
                prev_av = merged[k].get("AbilityValues")
                new_av = v.get("AbilityValues")
                merged[k].update(v)
                if isinstance(prev_av, dict) and isinstance(new_av, dict):
                    comb_av = dict(prev_av)
                    for fk, fv in new_av.items():
                        # Deep-merge dict AbilityValues so modifier flags never erase numeric values
                        if isinstance(fv, dict) and "value" not in fv:
                            old_v = comb_av.get(fk)
                            if isinstance(old_v, dict):
                                comb_av[fk] = {**old_v, **fv}
                            elif old_v is not None:
                                comb_av[fk] = {"value": old_v, **fv}
                            else:
                                comb_av[fk] = fv
                        else:
                            comb_av[fk] = fv
                    merged[k]["AbilityValues"] = comb_av
                if src_tag == "custom":
                    merged[k]["_src"] = "custom"

    # Parse active recipes (skip recipes explicitly marked IsObsolete=1 in npc_items_custom.txt,
    # such as buckler/basilius/headdress; keep base-obsolete necronomicon 1-3 used by Book of the Dead).
    recipe_info: dict[str, tuple[int, list[list[str]]]] = {}
    for rk, rv in merged.items():
        if str(rv.get("ItemRecipe", "0")) != "1":
            continue
        if str(cust_blocks.get(rk, {}).get("IsObsolete", "0")) == "1":
            continue
        res = rv.get("ItemResult")
        if not isinstance(res, str) or not res:
            continue
        res_c = _canon(res)
        # Prefer custom-defined recipe if duplicate
        if res_c in recipe_info and rk not in cust_blocks:
            continue
        try:
            base_rec_cost = int(float(str(rv.get("ItemCost", "0")).split()[0]))
        except ValueError:
            base_rec_cost = 0
        reqs = rv.get("ItemRequirements")
        variants: list[list[str]] = []
        extra_rec_cost = 0
        if isinstance(reqs, dict):
            for req_str in reqs.values():
                if not isinstance(req_str, str):
                    continue
                comps: list[str] = []
                var_extra = 0
                for tok in req_str.split(";"):
                    c = tok.strip().rstrip("*")
                    if not c:
                        continue
                    if c.startswith("item_recipe_"):
                        try:
                            var_extra += int(float(str(merged.get(c, {}).get("ItemCost", "0")).split()[0]))
                        except ValueError:
                            pass
                    else:
                        comps.append(_canon(c))
                if comps and comps not in variants:
                    variants.append(comps)
                    if extra_rec_cost == 0 and var_extra > 0:
                        extra_rec_cost = var_extra
        if variants:
            recipe_info[res_c] = (base_rec_cost + extra_rec_cost, variants)

    # Collect hero pools, antiques, LTOs, LTO upgrades, and socket tools
    core_heroes: dict[str, list[str]] = {}
    antique_heroes: dict[str, list[str]] = {}
    for hk, pool in sorted(rules.get("hero_pools", {}).items()):
        for ik in pool.get("items", []):
            core_heroes.setdefault(_canon(ik), []).append(hk)
        for ik in pool.get("antiques", []):
            antique_heroes.setdefault(_canon(ik), []).append(hk)

    lto_shared_set = {
        _canon(ik)
        for ik in (
            (rules.get("limited_time_offer_items") or [])
            + (rules.get("limited_time_offer_upgraders") or [])
            + (rules.get("limited_time_offer_cleansers") or [])
        )
    }
    lto_upgrade_from: dict[str, list[dict[str, Any]]] = {}
    lto_upgrade_targets: set[str] = set()
    for base_ik, cfg in (rules.get("limited_time_offer_upgrades") or {}).items():
        base_c = _canon(base_ik)
        by_target: dict[str, list[str]] = {}
        for hk, upg_ik in sorted((cfg.get("m_mapHeroToUpgrade") or {}).items()):
            upg_c = _canon(upg_ik)
            by_target.setdefault(upg_c, []).append(hk)
            lto_upgrade_targets.add(upg_c)
        for upg_c, hlist in by_target.items():
            lto_upgrade_from.setdefault(upg_c, []).append({"base": base_c, "heroes": hlist})

    socket_tools = {k for k in cust_blocks if "socket_tool" in k}
    antiques_set = set(antique_heroes.keys())
    core_set = set(core_heroes.keys())

    # Full closure of all items + recursive components across ALL recipe variants
    seeds = core_set | antiques_set | lto_shared_set | lto_upgrade_targets | socket_tools
    closure: set[str] = set(seeds)
    queue = list(seeds)
    while queue:
        cur = queue.pop()
        if cur in recipe_info:
            _, variants = recipe_info[cur]
            for v_comps in variants:
                for c in v_comps:
                    if c not in closure:
                        closure.add(c)
                        queue.append(c)

    # Compute exact Source 2 recursive gold costs (sum of components + recipe cost)
    cost_cache: dict[str, int] = {}

    def exact_cost(ik: str, depth: int = 0) -> int:
        if ik in cost_cache:
            return cost_cache[ik]
        if depth > 8:
            return 0
        if ik in recipe_info:
            rc, variants = recipe_info[ik]
            tot = rc + sum(exact_cost(c, depth + 1) for c in variants[0])
            cost_cache[ik] = tot
            return tot
        ic = merged.get(ik, {}).get("ItemCost")
        if ic is not None:
            try:
                val = int(float(str(ic).split()[0]))
                cost_cache[ik] = val
                return val
            except ValueError:
                pass
        val = int(mom_by_int.get(ik, {}).get("cost") or 0)
        cost_cache[ik] = val
        return val

    for ik in closure:
        exact_cost(ik)

    # Reverse builds-into graph (across ALL recipe variants)
    builds_into: dict[str, set[str]] = {ik: set() for ik in closure}
    for parent_ik in closure:
        if parent_ik in recipe_info:
            _, variants = recipe_info[parent_ik]
            for v_comps in variants:
                for c in v_comps:
                    if c in builds_into:
                        builds_into[c].add(parent_ik)

    # Transitive reachable Antiques from any component/intermediate item
    def reachable_antiques(start_ik: str) -> list[str]:
        found: set[str] = set()
        seen: set[str] = {start_ik}
        stack = list(builds_into.get(start_ik, ()))
        while stack:
            nxt = stack.pop()
            if nxt in seen:
                continue
            seen.add(nxt)
            if nxt in antiques_set:
                found.add(nxt)
            stack.extend(builds_into.get(nxt, ()))
        return sorted(found)

    # Reverse canonical alias map for collecting all raw mom_items display names
    aliases_for: dict[str, list[str]] = {}
    for orig, canon_k in CANONICAL_ITEM_ALIAS.items():
        aliases_for.setdefault(canon_k, []).append(orig)

    def pretty_name(ik: str) -> str:
        if ik in OFFICIAL_ITEM_NAMES:
            return OFFICIAL_ITEM_NAMES[ik]
        for cand in (f"DOTA_Tooltip_ability_{ik}", f"DOTA_Tooltip_Ability_{ik}"):
            if cand in loc and loc[cand].strip():
                return loc[cand].strip()
        if ik in mom_by_int and mom_by_int[ik].get("display_name"):
            return str(mom_by_int[ik]["display_name"])
        return ik.replace("item_dc_", "").replace("item_", "").replace("_", " ").title()

    items_out: dict[str, dict[str, Any]] = {}
    for ik in sorted(closure):
        blk = merged.get(ik, {})
        rc, variants = recipe_info.get(ik, (0, []))
        cost = cost_cache[ik]
        disc_cost = int(round(cost * 0.8)) if cost > 0 else 0
        is_ant = ik in antiques_set
        is_core = ik in core_set
        is_lto = ik in lto_shared_set
        is_tool = ik in socket_tools
        is_custom = ik.startswith(("item_dc_", "item_dark_carnival_")) or ik in (
            "item_treads_of_ermacor",
            "item_slippers_of_the_abyss",
            "item_wand_of_the_brine",
            "item_watchers_gaze",
            "item_necronomicon_4",
            "item_berserkers_sabatons",
            "item_caduceus",
            "item_crellas_crozier",
            "item_hydras_breath",
            "item_ristuls_devotion",
            "item_starforge",
            "item_pelt_of_the_old_wolf",
            "item_vampire_fangs",
            "item_broom_handle",
        )

        if is_ant:
            role = "antique"
        elif is_core:
            role = "core"
        elif is_lto or is_tool:
            role = "lto"
        elif variants:
            role = "intermediate"
        else:
            role = "base"

        raw_names: list[str] = []
        for cand_ik in [ik] + aliases_for.get(ik, []):
            dn = mom_by_int.get(cand_ik, {}).get("display_name")
            if dn and dn not in raw_names:
                raw_names.append(str(dn))
        pname = pretty_name(ik)
        if not raw_names:
            raw_names.append(pname)

        h_list = sorted(set(antique_heroes.get(ik, []) + core_heroes.get(ik, [])))
        cd_raw = _extract_av_str(blk.get("AbilityCooldown"))
        mc_raw = _extract_av_str(blk.get("AbilityManaCost"))

        items_out[ik] = {
            "k": ik,
            "name": pname,
            "raw": raw_names,
            "alias": SEARCH_ALIASES.get(ik, ""),
            "role": role,
            "cost": cost,
            "disc": disc_cost,
            "rc": rc,
            "rec": variants,
            "into": sorted(builds_into.get(ik, ())),
            "ants": reachable_antiques(ik),
            "ant": 1 if is_ant else 0,
            "core": 1 if is_core else 0,
            "lto": 1 if is_lto else 0,
            "tool": 1 if is_tool else 0,
            "cust": 1 if is_custom else 0,
            "heroes": h_list,
            "lto_upg": lto_upgrade_from.get(ik, []),
            "stats": _format_stat_pills(ik, blk, loc),
            "desc": _format_description(ik, blk, loc),
            "cd": cd_raw if cd_raw and cd_raw != "0" else "",
            "mc": mc_raw if mc_raw and mc_raw != "0" else "",
        }

    sp = rules.get("shop_params", {})
    upg_m = float(sp.get("m_flShopUpgradeItemWeightMultiplier", 12.0))
    ant_eff = float(sp.get("m_flAntiqueUpgradeItemWeightEffectiveness", 0.75))
    scroll_costs = rules.get("enchantment_scroll_costs") or {"1": 500, "2": 1000, "3": 1600, "4": 2400}

    return {
        "items": items_out,
        "rules": {
            "ant_mult": float(sp.get("m_flAntiqueWeightMultiplier", 0.1)),
            "upg_mult": upg_m,
            "ant_upg_mult": round(upg_m * ant_eff, 2),
            "comp_rec_mult": float(sp.get("m_flExcludedInCraftablesCompletableRecipeWeightMultiplier", 8.0)),
            "disc_pct": int(round(float(sp.get("m_flPriceDiscount", 20)))),
            "scroll_costs": {str(k): int(v) for k, v in scroll_costs.items()},
            "affix_costs": [int(x) for x in (sp.get("m_vecDefaultAffixGoldCosts") or [250, 500, 800, 1200])],
            "life_price": int(sp.get("m_nLifePrice", 500)),
            "life_inc": int(sp.get("m_nLifePriceIncreasePerAscension", 100)),
            "life_max": int(sp.get("m_nLifeMaxPrice", 800)),
            "tome_start": int(sp.get("m_nTomeStartingCost", 500)),
            "tome_inc": int(sp.get("m_nTomeEscalatingCost", 500)),
        },
    }


if __name__ == "__main__":
    cat = build_item_catalog()
    its = cat["items"]
    by_role: dict[str, int] = {}
    for v in its.values():
        by_role[v["role"]] = by_role.get(v["role"], 0) + 1
    print(f"Built item catalog: {len(its)} items -> {by_role}")
    ants = [v for v in its.values() if v["ant"]]
    print(f"\nAntiques ({len(ants)}):")
    for a in sorted(ants, key=lambda x: x["name"]):
        rec_str = " OR ".join(" + ".join(its[c]["name"] for c in var) for var in a["rec"])
        rc_str = f" + {a['rc']}g recipe" if a["rc"] else ""
        print(f"  {a['name']:24s} | {a['cost']:5d}g (-20%: {a['disc']:4d}g) | {len(a['heroes']):2d}h | {rec_str}{rc_str}")
        if a["stats"]:
            print(f"      stats: {', '.join(a['stats'][:5])}")
        if a["desc"]:
            print(f"      desc:  {a['desc'][0]['title']}: {a['desc'][0]['text'][:100]}")
