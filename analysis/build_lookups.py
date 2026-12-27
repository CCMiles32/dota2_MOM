"""Parse official Valve Dark Carnival VPK/VData files into clean JSON & Parquet lookup tables.

Produces:
  - data/mom_items.json       & data/mom_items.parquet      (all standard + 12000+ MoM items, augments, souvenirs, recipes, costs, components)
  - data/mom_modifiers.json   & data/mom_modifiers.parquet  (all Cog-board blessings, Eldritch curses, Arcana cards, Elite affixes)
  - data/mom_rarities.json                                  (item rarity ID -> name & affix level bounds)
  - data/mom_shop_rules.json                                (Valve's exact shop weights, discounts, affix chances, and hero item/antique/souvenir pools)
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

VPK_DIR = Path("data/vpk")
DATA_DIR = Path("data")


# --- Minimal robust Valve KeyValues (KV1) & KV3 parsers ---


def strip_comments(text: str) -> str:
    """Remove // line comments and /* */ block comments outside double-quoted strings."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
        else:
            if ch == '"':
                in_str = True
                out.append(ch)
                i += 1
            elif ch == "/" and i + 1 < n and text[i + 1] == "/":
                while i < n and text[i] != "\n":
                    i += 1
            elif ch == "/" and i + 1 < n and text[i + 1] == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    i += 1
                i += 2
            elif ch == "<" and text[i : i + 4] == "<!--":
                end = text.find("-->", i + 4)
                i = end + 3 if end != -1 else n
            else:
                out.append(ch)
                i += 1
    return "".join(out)


def parse_kv1_flat_pairs(path: Path) -> dict[str, str]:
    """Parse quoted "key" "value" leaf pairs (great for localization & npc_ability_ids files)."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    clean = strip_comments(raw)
    pairs: dict[str, str] = {}
    for m in re.finditer(r'"((?:[^"\\]|\\.)*)"\s+"((?:[^"\\]|\\.)*)"', clean):
        pairs[m.group(1)] = m.group(2)
    return pairs


def parse_kv1_blocks(path: Path) -> dict[str, dict[str, Any]]:
    """Parse top-level item/ability blocks inside a Valve DOTAAbilities/DOTAAbilityIDs KV1 file."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    clean = strip_comments(raw)

    # Tokenize: {, }, or quoted string / bareword
    tok_re = re.compile(r'\{|\}|"((?:[^"\\]|\\.)*)"|([^\s\{\}"]+)')
    tokens: list[str] = []
    for m in tok_re.finditer(clean):
        if m.group(1) is not None:
            tokens.append(m.group(1))
        elif m.group(2) is not None:
            tokens.append(m.group(2))
        else:
            tokens.append(m.group(0))

    idx = 0
    n = len(tokens)

    def parse_obj() -> dict[str, Any]:
        nonlocal idx
        obj: dict[str, Any] = {}
        while idx < n:
            t = tokens[idx]
            if t == "}":
                idx += 1
                return obj
            if t == "{":
                idx += 1
                parse_obj()
                continue
            key = t
            idx += 1
            if idx >= n:
                break
            nxt = tokens[idx]
            if nxt == "{":
                idx += 1
                val = parse_obj()
                obj[key] = val
            elif nxt == "}":
                break
            else:
                idx += 1
                obj[key] = nxt
        return obj

    # Skip #base directives and find root block
    root: dict[str, Any] = {}
    while idx < n:
        if tokens[idx] == "#base":
            idx += 2
            continue
        k = tokens[idx]
        idx += 1
        if idx < n and tokens[idx] == "{":
            idx += 1
            root[k] = parse_obj()
    return root


def parse_kv3(path: Path) -> dict[str, Any]:
    """Parse Valve KV3 (.vdata) text format into nested Python dicts/lists/primitives."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    clean = strip_comments(raw)

    # Tokenize KV3: {, }, [, ], =, ,, typed strings (panorama:"..."), quoted strings, numbers/idents
    tok_re = re.compile(
        r'\{|\}|\[|\]|=|,|[a-zA-Z_][a-zA-Z0-9_]*:"((?:[^"\\]|\\.)*)"|"((?:[^"\\]|\\.)*)"|([^\s\{\}\[\]=,"]+)'
    )
    tokens: list[tuple[str, str]] = []
    for m in tok_re.finditer(clean):
        if m.group(1) is not None:
            tokens.append(("STR", m.group(1)))
        elif m.group(2) is not None:
            tokens.append(("STR", m.group(2)))
        elif m.group(3) is not None:
            tokens.append(("ATOM", m.group(3)))
        else:
            tokens.append(("SYM", m.group(0)))

    idx = 0
    n = len(tokens)

    def convert_atom(s: str) -> Any:
        if s == "true":
            return True
        if s == "false":
            return False
        if s == "null":
            return None
        try:
            if "." in s or "e" in s.lower():
                return float(s)
            return int(s)
        except ValueError:
            return s

    def parse_val() -> Any:
        nonlocal idx
        kind, val = tokens[idx]
        if kind == "SYM" and val == "{":
            idx += 1
            return parse_dict()
        if kind == "SYM" and val == "[":
            idx += 1
            return parse_list()
        idx += 1
        return val if kind == "STR" else convert_atom(val)

    def parse_list() -> list[Any]:
        nonlocal idx
        arr: list[Any] = []
        while idx < n:
            kind, val = tokens[idx]
            if kind == "SYM" and val == "]":
                idx += 1
                return arr
            if kind == "SYM" and val == ",":
                idx += 1
                continue
            arr.append(parse_val())
        return arr

    def parse_dict() -> dict[str, Any]:
        nonlocal idx
        obj: dict[str, Any] = {}
        while idx < n:
            kind, val = tokens[idx]
            if kind == "SYM" and val == "}":
                idx += 1
                return obj
            if kind == "SYM" and val == ",":
                idx += 1
                continue
            key = val
            idx += 1
            if idx < n and tokens[idx] == ("SYM", "="):
                idx += 1
                obj[key] = parse_val()
        return obj

    if idx < n and tokens[idx] == ("SYM", "{"):
        idx += 1
        return parse_dict()
    return {}


def clean_display_name(internal: str, loc: dict[str, str]) -> str:
    # Distinguish Splashy's 12 attribute-swap augments (Valve tooltips all just say "Plunge" or "Splash")
    m_sp = re.match(
        r"^item_dark_carnival_affix_event_npc_splashy_(plunge|splash)_(str|agi|int)_(str|agi|int)$",
        internal,
    )
    if m_sp:
        kind, gain_a, loss_a = m_sp.groups()
        g_val, l_val = (30, 20) if kind == "plunge" else (10, 5)
        return f"{kind.title()} (+{g_val} {gain_a.title()} / -{l_val} {loss_a.title()})"
    if internal == "item_dark_carnival_affix_kez_raptor_dance_damage":
        return "Raptor Dance Damage"

    candidates = [
        f"DOTA_Tooltip_Ability_{internal}",
        f"DOTA_Tooltip_ability_{internal}",
        f"DOTA_Tooltip_Ability_{internal}_Name",
        internal,
    ]
    for c in candidates:
        if c in loc and loc[c].strip():
            return loc[c].strip()
    # Pretty fallback
    s = internal
    for pfx in (
        "item_dark_carnival_relic_",
        "item_dark_carnival_affix_souvenir_",
        "item_dark_carnival_affix_",
        "item_dark_carnival_",
        "item_dc_",
        "item_recipe_",
        "item_",
    ):
        if s.startswith(pfx):
            s = s[len(pfx) :]
            break
    return s.replace("_", " ").title()


def classify_item(internal: str, source_tag: str, antiques_set: set[str]) -> str:
    if internal in antiques_set:
        return "antique"
    if internal.startswith("item_recipe_"):
        return "recipe"
    if source_tag == "relics" or "relic_" in internal:
        return "souvenir"
    if source_tag == "souvenir_affixes" or "affix_souvenir" in internal:
        return "souvenir_augment"
    if source_tag == "npc_affixes":
        return "npc_augment"
    if source_tag == "affixes" or "affix_" in internal:
        return "augment"
    if "enchantment" in internal or "scroll" in internal:
        return "scroll"
    if "socket_tool" in internal:
        return "socket_tool"
    if source_tag == "custom":
        return "custom_item"
    return "base_item"


def write_parquet_from_json(json_path: Path, parquet_path: Path, order_by: str) -> None:
    sql = (
        f"COPY (SELECT * FROM read_json_auto('{json_path.resolve()}') ORDER BY {order_by}) "
        f"TO '{parquet_path.resolve()}' (FORMAT PARQUET, COMPRESSION ZSTD);"
    )
    try:
        import duckdb  # type: ignore[import-not-found]
        con = duckdb.connect()
        con.execute(sql)
        con.close()
        return
    except ImportError:
        pass
    if shutil.which("duckdb"):
        cmd = ["duckdb", "-light-mode", ":memory:"]
    elif shutil.which("nix"):
        cmd = ["nix", "shell", "nixpkgs#duckdb", "-c", "duckdb", "-light-mode", ":memory:"]
    else:
        raise RuntimeError(
            "DuckDB is required to build Parquet lookup tables. Install the Python package (`pip install duckdb`) or the `duckdb` CLI."
        )
    proc = subprocess.run(cmd, input=sql, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"DuckDB failed writing {parquet_path}")


def main() -> None:
    if not (VPK_DIR / "dark_carnival_game_mode.vdata").exists():
        raise SystemExit(
            f"Valve VPK data files not found in {VPK_DIR}/. "
            "Run `python3 analysis/fetch_vpk_data.py` first."
        )
    # 1. Localization maps (case-preserving + lowercase fallback)
    loc: dict[str, str] = {}
    for fname in ("addon_english.txt", "dark_carnival_game_mode_english.txt", "dark_carnival_item_rarity_english.txt"):
        p = VPK_DIR / fname
        if p.exists():
            loc.update(parse_kv1_flat_pairs(p))
    print(f"Loaded {len(loc)} localization strings.")

    # 2. Parse Shop Rules, Hero Item Pools, and Item Rarities from KV3 .vdata
    gm_vdata = parse_kv3(VPK_DIR / "dark_carnival_game_mode.vdata")
    act2 = gm_vdata.get("dark_carnival_act2", {})
    shop_params = {
        k: v
        for k, v in act2.items()
        if isinstance(v, (int, float, bool, str))
        or (isinstance(v, list) and all(isinstance(x, (int, float, bool, str)) for x in v))
    }
    # Derive exact Valve enchantment scroll costs per affix level (1..4):
    # m_vecDefaultAffixGoldCosts * m_flAffixEnchantmentScrollPriceMultiplier (e.g. [250, 500, 800, 1200] * 2.0)
    raw_affix_costs = act2.get("m_vecDefaultAffixGoldCosts") or [250, 500, 800, 1200]
    scroll_mult = float(act2.get("m_flAffixEnchantmentScrollPriceMultiplier", 2.0))
    enchantment_scroll_costs = {
        str(idx + 1): int(round(float(c) * scroll_mult))
        for idx, c in enumerate(raw_affix_costs)
    }
    lto_items = act2.get("m_LimitedTimeOfferItems", {}).get("m_vecItemNames", [])
    lto_upgraders = act2.get("m_LimitedTimeOfferAugmentUpgraders", {}).get("m_vecItemNames", [])
    lto_cleansers = act2.get("m_LimitedTimeOfferAugmentCleansers", {}).get("m_vecItemNames", [])
    lto_upgrades_map = act2.get("m_mapLimitedTimeOfferUpgrades", {})

    pool_vdata = parse_kv3(VPK_DIR / "dark_carnival_game_mode_item_pool.vdata")
    hero_pools: dict[str, dict[str, list[str]]] = {}
    all_antiques: set[str] = set()
    for key, val in pool_vdata.items():
        if not isinstance(val, dict) or "m_sHeroName" not in val:
            continue
        hname = val["m_sHeroName"]
        antiques = val.get("m_Antiques", {}).get("m_vecItemNames", [])
        all_antiques.update(antiques)
        hero_pools[hname] = {
            "items": val.get("m_Items", {}).get("m_vecItemNames", []),
            "antiques": antiques,
            "souvenirs": val.get("m_Souvenirs", {}).get("m_vecItemNames", []),
            "flex_souvenirs": val.get("m_FlexSouvenirPool", {}).get("m_vecItemNames", []),
        }

    rarity_vdata = parse_kv3(VPK_DIR / "dark_carnival_game_mode_item_rarity.vdata")
    rarities: dict[str, dict[str, Any]] = {}
    for key, val in rarity_vdata.items():
        if isinstance(val, dict) and "m_unItemRarityID" in val:
            rid = int(val["m_unItemRarityID"])
            loc_tok = val.get("m_sLocName", "")
            rarities[str(rid)] = {
                "rarity_id": rid,
                "key": key,
                "name": loc.get(loc_tok, key.replace("_item", "").title()),
                "min_affix_level": val.get("m_nMinAffixLevel", 0),
                "max_affix_level": val.get("m_nMaxAffixLevel", 0),
            }

    shop_rules = {
        "shop_params": shop_params,
        "enchantment_scroll_costs": enchantment_scroll_costs,
        "limited_time_offer_items": lto_items,
        "limited_time_offer_upgraders": lto_upgraders,
        "limited_time_offer_cleansers": lto_cleansers,
        "limited_time_offer_upgrades": lto_upgrades_map,
        "rarities": rarities,
        "hero_pools": hero_pools,
    }
    (DATA_DIR / "mom_shop_rules.json").write_text(json.dumps(shop_rules, indent=2) + "\n", encoding="utf-8")
    (DATA_DIR / "mom_rarities.json").write_text(json.dumps(rarities, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote data/mom_shop_rules.json ({len(hero_pools)} hero pools, {len(all_antiques)} antiques, {len(rarities)} rarities).")

    # 3. Parse all Modifiers (Cog-board upgrades, Eldritch curses, Arcana cards, Elite affixes)
    mod_vdata = parse_kv3(VPK_DIR / "dark_carnival_game_mode_modifiers.vdata")
    modifiers_list: list[dict[str, Any]] = []
    modifiers_by_id: dict[str, dict[str, Any]] = {}
    for key, val in mod_vdata.items():
        if not isinstance(val, dict) or "m_unGameModeModifierID" not in val:
            continue
        mid = int(val["m_unGameModeModifierID"])
        mtype = str(val.get("m_eModifierType", "Unknown")).replace("ModifierType", "")
        title_tok = val.get("m_sTitleLocToken", "")
        disp = loc.get(title_tok) or loc.get(f"DarkCarnival_Modifier_{key}") or key.replace("_", " ").title()
        attrs: dict[str, Any] = {}
        for attr_field in ("m_mapGameModeAttributes", "m_mapModifierFunctions", "m_mapModifierFunctionsPerRarity"):
            if isinstance(val.get(attr_field), dict):
                attrs[attr_field] = val[attr_field]
        rec = {
            "modifier_id": mid,
            "internal_name": key,
            "modifier_type": mtype,
            "display_name": disp,
            "required_ascension": val.get("m_nRequiredAscension", 0),
            "attributes_json": json.dumps(attrs),
        }
        modifiers_list.append(rec)
        modifiers_by_id[str(mid)] = rec

    (DATA_DIR / "mom_modifiers.json").write_text(json.dumps(modifiers_by_id, indent=2) + "\n", encoding="utf-8")
    mod_rows_path = DATA_DIR / "mom_modifiers_rows.json"
    mod_rows_path.write_text(json.dumps(modifiers_list), encoding="utf-8")
    write_parquet_from_json(mod_rows_path, DATA_DIR / "mom_modifiers.parquet", "modifier_id")
    mod_rows_path.unlink(missing_ok=True)
    print(f"Wrote data/mom_modifiers.json & .parquet ({len(modifiers_list)} modifiers).")

    # 4. Build complete Item / Augment / Souvenir / Scroll / Recipe ID + Cost + Component table
    # Start with standard OpenDota item_ids.json (id -> short name without item_ prefix)
    id_to_internal: dict[int, str] = {}
    internal_to_id: dict[str, int] = {}

    std_ids_path = DATA_DIR / "item_ids.json"
    if std_ids_path.exists():
        for k, v in json.loads(std_ids_path.read_text(encoding="utf-8")).items():
            if k.isdigit():
                iid = int(k)
                iname = v if v.startswith("item_") else f"item_{v}"
                id_to_internal[iid] = iname
                internal_to_id[iname] = iid

    # Add ALL official Dark Carnival custom ability & item IDs (12000+)
    for id_file in ("npc_ability_ids_dark_carnival_addon.txt", "npc_ability_ids_custom.txt"):
        p = VPK_DIR / id_file
        if not p.exists():
            continue
        for k, v in parse_kv1_flat_pairs(p).items():
            # Skip KV1 header metadata ("Version" "1") so we never clobber item_id=1 (item_blink)!
            if k.lower() == "version" or not v.isdigit():
                continue
            iid = int(v)
            if iid < 1000 and k in ("Version", "version"):
                continue
            id_to_internal[iid] = k
            internal_to_id[k] = iid

    # Patch-added Kez Raptor Dance Damage augment (present in npc_items_affixes.txt, assigned ID 13375 in live games)
    if 13375 not in id_to_internal:
        id_to_internal[13375] = "item_dark_carnival_affix_kez_raptor_dance_damage"
        internal_to_id["item_dark_carnival_affix_kez_raptor_dance_damage"] = 13375

    # Parse item definitions (costs, components, categories)
    item_meta: dict[str, dict[str, Any]] = {}
    item_files = [
        ("items.txt", "base"),
        ("npc_items_custom.txt", "custom"),
        ("npc_items_relics.txt", "relics"),
        ("npc_items_affixes.txt", "affixes"),
        ("npc_items_souvenir_affixes.txt", "souvenir_affixes"),
        ("npc_items_affixes_event_npcs.txt", "npc_affixes"),
        ("npc_items_levels_override.txt", "override"),
    ]
    for fname, tag in item_files:
        p = VPK_DIR / fname
        if not p.exists():
            continue
        parsed = parse_kv1_blocks(p)
        blocks = parsed.get("DOTAAbilities", {})
        if not isinstance(blocks, dict):
            continue
        for iname, props in blocks.items():
            if not isinstance(props, dict):
                continue
            entry = item_meta.setdefault(
                iname,
                {
                    "source_tag": tag,
                    "cost": 0,
                    "components": [],
                    "is_recipe": False,
                    "recipe_result": None,
                },
            )
            if tag != "override" and entry["source_tag"] == "base":
                entry["source_tag"] = tag
            if "ID" in props and str(props["ID"]).isdigit():
                iid = int(props["ID"])
                id_to_internal[iid] = iname
                internal_to_id[iname] = iid
            if "ItemCost" in props:
                try:
                    entry["cost"] = int(float(str(props["ItemCost"]).split()[0]))
                except ValueError:
                    pass
            if str(props.get("ItemRecipe", "0")) == "1":
                entry["is_recipe"] = True
                if "ItemResult" in props:
                    entry["recipe_result"] = str(props["ItemResult"])
                reqs = props.get("ItemRequirements", {})
                if isinstance(reqs, dict) and reqs:
                    first_req = next(iter(reqs.values()))
                    if isinstance(first_req, str):
                        comps = [c.strip().rstrip("*") for c in first_req.split(";") if c.strip()]
                        entry["components"] = comps

    # Map recipe components & total costs onto finished items (e.g., item_recipe_mjollnir -> item_mjollnir)
    recipe_for_result: dict[str, tuple[str, int, list[str]]] = {}
    for iname, meta in item_meta.items():
        if meta["is_recipe"] and meta["recipe_result"]:
            recipe_for_result[meta["recipe_result"]] = (iname, meta["cost"], meta["components"])

    def compute_total_cost(iname: str, depth: int = 0) -> int:
        if depth > 6:
            return 0
        meta = item_meta.get(iname)
        if meta and meta["cost"] > 0:
            return meta["cost"]
        if iname in recipe_for_result:
            _, rec_cost, comps = recipe_for_result[iname]
            return rec_cost + sum(compute_total_cost(c, depth + 1) for c in comps)
        return 0

    items_list: list[dict[str, Any]] = []
    items_by_id: dict[str, dict[str, Any]] = {}
    for iid in sorted(id_to_internal.keys()):
        iname = id_to_internal[iid]
        meta = item_meta.get(iname, {})
        src_tag = meta.get("source_tag", "custom" if iid >= 12000 else "base")
        cat = classify_item(iname, src_tag, all_antiques)
        comps = meta.get("components", [])
        if not comps and iname in recipe_for_result:
            comps = recipe_for_result[iname][2]
        total_cost = compute_total_cost(iname)
        rec = {
            "item_id": iid,
            "internal_name": iname,
            "display_name": clean_display_name(iname, loc),
            "category": cat,
            "cost": total_cost,
            "is_antique": iname in all_antiques,
            "components_json": json.dumps(comps),
        }
        items_list.append(rec)
        items_by_id[str(iid)] = rec

    validate_lookups(
        loc=loc,
        shop_rules=shop_rules,
        modifiers_list=modifiers_list,
        items_list=items_list,
        items_by_id=items_by_id,
    )

    (DATA_DIR / "mom_items.json").write_text(json.dumps(items_by_id, indent=2) + "\n", encoding="utf-8")
    items_rows_path = DATA_DIR / "mom_items_rows.json"
    items_rows_path.write_text(json.dumps(items_list), encoding="utf-8")
    write_parquet_from_json(items_rows_path, DATA_DIR / "mom_items.parquet", "item_id")
    items_rows_path.unlink(missing_ok=True)
    print(f"Wrote data/mom_items.json & .parquet ({len(items_list)} total IDs).")

    # 5. Export prebuilt 8-track Cog-board blessing tree so blessing_wpa.py & tests run without data/vpk/
    if (VPK_DIR / "blessings.vdata").exists():
        from blessing_wpa import load_blessing_tree, serialize_blessing_tree

        bt = load_blessing_tree(Path(__file__).resolve().parent.parent, prefer_vpk=True)
        if len(bt.get("tracks", [])) != 8 or any(len(t.get("nodes", [])) != 8 for t in bt["tracks"]):
            raise ValueError("VPK validation failed: expected 8 blessing tracks x 8 nodes in blessings.vdata")
        (DATA_DIR / "mom_blessings.json").write_text(
            json.dumps(serialize_blessing_tree(bt), indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"Wrote data/mom_blessings.json ({len(bt['tracks'])} tracks, {sum(len(t['nodes']) for t in bt['tracks'])} nodes).")


def validate_lookups(
    loc: dict[str, str],
    shop_rules: dict[str, Any],
    modifiers_list: list[dict[str, Any]],
    items_list: list[dict[str, Any]],
    items_by_id: dict[str, dict[str, Any]],
) -> None:
    """Fail loudly if Valve VPK KV1/KV3 format changes silently break parsing."""
    if len(loc) < 500:
        raise ValueError(f"VPK validation failed: expected >=500 localization strings, got {len(loc)}")
    hero_pools = shop_rules.get("hero_pools", {})
    if len(hero_pools) < 20:
        raise ValueError(f"VPK validation failed: expected >=20 hero pools, got {len(hero_pools)}")
    for hname, pool in hero_pools.items():
        if not pool.get("items") or not pool.get("souvenirs"):
            raise ValueError(f"VPK validation failed: hero pool {hname} missing items or souvenirs")
    rarities = shop_rules.get("rarities", {})
    if len(rarities) < 4:
        raise ValueError(f"VPK validation failed: expected >=4 rarities, got {len(rarities)}")
    scroll_costs = shop_rules.get("enchantment_scroll_costs", {})
    if not scroll_costs or any(int(v) <= 0 for v in scroll_costs.values()):
        raise ValueError(f"VPK validation failed: invalid enchantment_scroll_costs: {scroll_costs}")
    if len(modifiers_list) < 100:
        raise ValueError(f"VPK validation failed: expected >=100 modifiers, got {len(modifiers_list)}")
    if len(items_list) < 1000:
        raise ValueError(f"VPK validation failed: expected >=1000 items, got {len(items_list)}")
    # Guard against KV1 header "Version" "1" clobbering item_id=1 (item_blink)
    blink = items_by_id.get("1")
    if not blink or blink.get("internal_name") != "item_blink":
        raise ValueError(f"VPK validation failed: item_id=1 corrupted (got {blink})")
    n_priced = sum(1 for r in items_list if r.get("category") in ("base_item", "antique", "custom_item") and r.get("cost", 0) > 0)
    if n_priced < 150:
        raise ValueError(f"VPK validation failed: expected >=150 priced items, got {n_priced}")
    n_affixes = sum(1 for r in items_list if r.get("category") in ("augment", "souvenir_augment", "npc_augment"))
    if n_affixes < 100:
        raise ValueError(f"VPK validation failed: expected >=100 augments, got {n_affixes}")
    n_souvenirs = sum(1 for r in items_list if r.get("category") == "souvenir")
    if n_souvenirs < 20:
        raise ValueError(f"VPK validation failed: expected >=20 souvenirs, got {n_souvenirs}")


if __name__ == "__main__":
    main()
