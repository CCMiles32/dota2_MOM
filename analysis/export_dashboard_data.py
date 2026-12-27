"""Export difficulty-filtered, pre-aggregated analytics JSON for the Midway of Madness dashboard.

Computes slices for:
  - "all"  : All difficulties combined
  - "1", "2", "3", ... : Every individual difficulty with >= 5 matches (e.g. 1..12)
  - "13+"  : High endless ascension difficulties combined (if any exist with <5 matches each)
  - "5+"   : All matches with difficulty >= 5

Every slice powers BOTH Page 1 (Stage & Meta Analytics) and Page 2 (Hero & Round Explorer),
using vectorized NumPy/Pandas Empirical-Bayes hierarchical WPA so all slices export in ~20-40s.

Usage:
  python3 analysis/export_dashboard_data.py --data-dir output --out output/dashboard_data.json
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from blessing_wpa import (
    NUM_TRACKS,
    compact_slice_blessings,
    compact_tree_for_dashboard,
    decode_player_blessings,
    fit_blessing_wpa_model,
    load_blessing_tree,
)
from build_lookups import parse_kv1_flat_pairs
from fetch_icons import parse_vpk_affix_targets
from item_catalog import build_item_catalog
from wpa_core import (
    FORCED_PICK_NPCS,
    REPO_ROOT,
    aggregate_wpa_from_stats as _core_aggregate_wpa_from_stats,
    build_item_component_credit_df,
    build_prs_sql,
    fit_and_score_baseline,
    load_scroll_costs,
    parse_inventory_item_names,
    scroll_cost_sql_expr,
    sql_esc_path as _sql_esc_path,
)


# Official Valve Funhouse NPC display names, roles, and optional-objective rescue tags
NPC_META: dict[str, tuple[str, str, bool]] = {
    "DoorPrize": ("Crumpy (Door Prize)", "R1 Free Starting Souvenir", False),
    "SouvenirDealer": ("Crumpy (Souvenirs)", "Post-Boss Souvenir or Souvenir Augment", False),
    "OgreMagi": ("Fortuna", "Gold Gamble (100–1000g) vs. Safe 300g", True),
    "EggKeeper": ("Eggmund", "Fragile Egg Quest (+500g / +1000g Party Gold)", False),
    "LifeBroker": ("Asmodeal", "Trade 1 Max Life (Gold / Bargain / Unwavering)", False),
    "Tonko": ("Keeno", "CDR vs. AoE Augment or Gold", True),
    "Tubby": ("Tubby", "Grow (+HP/-MS) vs. Shrink (+MS/-HP) or Gold", True),
    "Zappy": ("Zappy", "Spell Amp vs. Magic Resist Augment or Gold", True),
    "Bashy": ("Bashy", "Glass Cannon Augment or Gold", True),
    "Splashy": ("Splashy", "Attribute Swap Augment (+Str/Agi/Int) or Gold", True),
    "ScrollDealer": ("Pogo", "Augment Upgrader, Cleansers, or Random Augment", True),
    "Doozy": ("Doozy", "Augment Amplifier (1000g) / +1 Charge (2000g)", False),
    "Ditto": ("Ditto", "Duplicate an Item Augment (1600g)", False),
    "AugmentSmith": ("Shifty", "Fill Empty Augment Slots (1200g, 2 Stages)", False),
    "AugmentTuner": ("Smitty", "Retune All Augments on an Item (1200g)", False),
    "Scrappy": ("Recycleseus", "Scrap Item to Extract All Augments (Free)", False),
    "Rubick": ("Rubick", "Aghanim's Tome (500g) / Scroll (250g) / Trade Item", False),
}


def load_ability_loc() -> dict[str, str]:
    """Load official Valve Dark Carnival & Dota ability display names from local VPK localization files."""
    loc_out: dict[str, str] = {}
    vpk_dir = REPO_ROOT / "data" / "vpk"
    for fname in ("addon_english.txt", "dark_carnival_game_mode_english.txt"):
        p = vpk_dir / fname
        if not p.exists():
            continue
        for k, v in parse_kv1_flat_pairs(p).items():
            kl = k.lower()
            if not kl.startswith("dota_tooltip_ability_"):
                continue
            ab_key = k[len("DOTA_Tooltip_Ability_") :]
            if any(
                ab_key.lower().endswith(sfx)
                for sfx in ("_description", "_lore", "_note0", "_note1", "_note2", "_shard_description", "_scepter_description")
            ):
                continue
            if v.strip() and "<" not in v and "%" not in v:
                loc_out.setdefault(ab_key.lower(), v.strip())
    return loc_out


def nice_hero_name(raw: str) -> str:
    if not raw:
        return "Unknown"
    s = raw.replace("npc_dota_hero_", "")
    overrides = {
        "windrunner": "Windranger",
        "shredder": "Timbersaw",
        "rattletrap": "Clockwerk",
        "nevermore": "Shadow Fiend",
        "zuus": "Zeus",
        "wisp": "Io",
        "centaur": "Centaur Warrunner",
        "magnataur": "Magnus",
        "treant": "Treant Protector",
        "furion": "Nature's Prophet",
        "obsidian_destroyer": "Outworld Destroyer",
        "doom_bringer": "Doom",
        "skeleton_king": "Wraith King",
        "necrolyte": "Necrophos",
        "queenofpain": "Queen of Pain",
        "antimage": "Anti-Mage",
        "abyssal_underlord": "Underlord",
        "life_stealer": "Lifestealer",
        "vengefulspirit": "Vengeful Spirit",
    }
    return overrides.get(s, s.replace("_", " ").title())


def nice_room_name(raw: str) -> str:
    return raw.replace("_", " ").title() if raw else "Unknown"


NOISE_ABILITIES = {
    "special_bonus_attributes",
    "generic_hidden",
    "ability_capture",
    "twin_gate_portal_warp",
    "portal_warp",
    "plus_high_five",
    "plus_guild_banner",
}


def is_noise_ability(name: str) -> bool:
    if not name or name in NOISE_ABILITIES:
        return True
    if name.startswith(("special_bonus_", "ability_dark_carnival_", "seasonal_", "high_five")):
        return True
    if name.endswith(("_release", "_cancel", "_stop", "_stop_dc", "_end", "_return", "_return_dc", "_sub", "_sub_dc")):
        return True
    return False


def nice_ability_name(
    key: str,
    hero_key: str,
    name_by_internal: dict[str, str],
    ability_loc: dict[str, str] | None = None,
) -> str:
    if key == "auto_attack":
        return "Auto Attack"
    if ability_loc:
        kl = key.lower()
        for cand in (kl, re.sub(r"_dc$", "", kl), kl.replace("_dc_", "_")):
            if cand in ability_loc:
                return ability_loc[cand]
    if key.startswith("item_") and key in name_by_internal:
        return name_by_internal[key]
    short_hero = hero_key.replace("npc_dota_hero_", "")
    s = key
    for pref in (f"{short_hero}_dc_", f"{short_hero}_", "dark_carnival_", "item_dark_carnival_relic_", "item_"):
        if s.startswith(pref):
            s = s[len(pref):]
            break
    if s.endswith("_dc"):
        s = s[:-3]
    return s.replace("_", " ").title()


def clean_num(v: Any, digits: int = 2) -> Any:
    if v is None or pd.isna(v):
        return None
    if isinstance(v, (float, np.floating)):
        if math.isnan(v) or math.isinf(v):
            return None
        return round(float(v), digits)
    if isinstance(v, (int, np.integer)):
        return int(v)
    return v


def _json_default(obj: Any) -> Any:
    try:
        if pd.isna(obj):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.floating):
        return None if (math.isnan(obj) or math.isinf(obj)) else float(obj)
    if isinstance(obj, np.bool_):
        return bool(obj)
    raise TypeError(f"Object of type {obj.__class__.__name__} is not JSON serializable")


def aggregate_wpa_from_stats(
    df: pd.DataFrame,
    group_cols: list[str],
    prior_map: dict[tuple[Any, ...], float] | None = None,
    prior_key_cols: list[str] | None = None,
    shrink_k: float | None = None,
    min_offers: int = 1,
    has_cost: bool = False,
    has_reward: bool = False,
) -> pd.DataFrame:
    """Thin wrapper over `wpa_core.aggregate_wpa_from_stats` (match-clustered SEs + DL-EB)."""
    out, _ = _core_aggregate_wpa_from_stats(
        df=df,
        group_cols=group_cols,
        prior_map=prior_map,
        prior_key_cols=prior_key_cols,
        shrink_k=shrink_k,
        min_offers=min_offers,
        has_cost=has_cost,
        has_reward=has_reward,
    )
    return out


def adjust_aug_stats_for_carrying_item(
    aug_stats_df: pd.DataFrame,
    item_wpa_map: dict[tuple[str, str], float],
    item_buyrate_map: dict[tuple[str, str], float],
) -> pd.DataFrame:
    """Subtract carrying-item baseline WPA from augment sufficient statistics before collapsing over items.

    Exact algebraic residual shift:
      m_rb_new = m_rb - c_b * m_nb,   c_b = (1 - p_bar) * delta_item
      m_rp_new = m_rp - c_p * m_np,   c_p = -p_bar * delta_item
    Updating all cluster quadratic sums preserves exact match-clustered sandwich SEs.
    """
    if aug_stats_df.empty or "item_key" not in aug_stats_df.columns:
        return aug_stats_df
    df = aug_stats_df.copy()
    keys = list(zip(df["offer_kind"].astype(str).tolist(), df["item_key"].astype(str).tolist()))
    delta = np.array([item_wpa_map.get(k, 0.0) for k in keys], dtype=np.float64)
    p_bar = np.array([item_buyrate_map.get(k, 0.5) for k in keys], dtype=np.float64)
    cb = (1.0 - p_bar) * delta
    cp = -p_bar * delta

    nb = df["_nb"].to_numpy(dtype=np.float64)
    np_ = df["_np"].to_numpy(dtype=np.float64)
    rb = df["_rb"].to_numpy(dtype=np.float64)
    rp = df["_rp"].to_numpy(dtype=np.float64)
    df["_rb"] = rb - cb * nb
    df["_rp"] = rp - cp * np_

    if "_rb2" in df.columns:
        wb2 = df["_wb2"].to_numpy(dtype=np.float64)
        wp2 = df["_wp2"].to_numpy(dtype=np.float64)
        rb2 = df["_rb2"].to_numpy(dtype=np.float64)
        rp2 = df["_rp2"].to_numpy(dtype=np.float64)
        rb_wb = df["_rb_wb"].to_numpy(dtype=np.float64)
        rp_wp = df["_rp_wp"].to_numpy(dtype=np.float64)
        rb_rp = df["_rb_rp"].to_numpy(dtype=np.float64)
        rb_wp = df["_rb_wp"].to_numpy(dtype=np.float64)
        rp_wb = df["_rp_wb"].to_numpy(dtype=np.float64)
        wb_wp = df["_wb_wp"].to_numpy(dtype=np.float64)

        df["_rb2"] = rb2 - 2.0 * cb * rb_wb + (cb ** 2) * wb2
        df["_rp2"] = rp2 - 2.0 * cp * rp_wp + (cp ** 2) * wp2
        df["_rb_wb"] = rb_wb - cb * wb2
        df["_rp_wp"] = rp_wp - cp * wp2
        df["_rb_rp"] = rb_rp - cp * rb_wp - cb * rp_wb + cb * cp * wb_wp
        df["_rb_wp"] = rb_wp - cb * wb_wp
        df["_rp_wb"] = rp_wb - cp * wb_wp

    sum_cols = [c for c in df.columns if c.startswith("_")]
    return df.groupby(["difficulty", "hero_name", "affix_key", "affix_display_name"], dropna=False, sort=False, as_index=False)[sum_cols].sum()


def build_slice_bundle(
    slice_key: str,
    matches_sub: pd.DataFrame,
    players_sub: pd.DataFrame,
    rounds_sub: pd.DataFrame,
    meta_stats_sub: pd.DataFrame,
    cv_stats_sub: pd.DataFrame,
    shop_stats_sub: pd.DataFrame,
    aug_stats_sub: pd.DataFrame,
    npc_stats_sub: pd.DataFrame,
    npc_enc_stats_sub: pd.DataFrame,
    rdp_stage_sub: pd.DataFrame,
    rdp_ab_sub: pd.DataFrame,
    rdp_timing_sub: pd.DataFrame,
    rdp_hero_ab_sub: pd.DataFrame,
    deaths_match_sub: pd.DataFrame,
    deaths_room_sub: pd.DataFrame,
    deaths_room_ab_sub: pd.DataFrame,
    deaths_rnd_sub: pd.DataFrame,
    deaths_hero_sub: pd.DataFrame,
    hr_dmg_hero_sub: pd.DataFrame,
    hr_dmg_room_sub: pd.DataFrame,
    ab_casts_sub: pd.DataFrame,
    ab_heals_sub: pd.DataFrame,
    ab_lvls_sub: pd.DataFrame,
    first_max_sub: pd.DataFrame,
    phase_sub: pd.DataFrame,
    spread_sub: pd.DataFrame,
    global_shop_prior: dict[tuple[Any, ...], float],
    global_aug_prior: dict[tuple[Any, ...], float],
    global_npc_prior: dict[tuple[Any, ...], float],
    room_is_boss: dict[str, bool],
    name_by_internal: dict[str, str],
    ability_loc: dict[str, str],
    shrink_k: float | None = None,
) -> dict[str, Any]:
    n_matches = len(matches_sub)
    is_small = n_matches < 100
    is_tiny = n_matches < 30

    min_stage_games = 1 if is_tiny else (2 if is_small else 5)
    min_hero_games = 1 if is_tiny else (2 if is_small else 5)
    min_shop_all = 1 if is_tiny else (2 if is_small else 4)
    min_shop_act = 1 if is_tiny else (2 if is_small else 3)
    min_shop_rnd = 1 if is_small else 2

    # 1. KPIs
    kpis = {
        "matches": int(n_matches),
        "win_rate_pct": clean_num(100.0 * matches_sub["radiant_win"].mean(), 1) if n_matches else 0.0,
        "avg_max_round": clean_num(matches_sub["max_round"].mean(), 1) if n_matches else 0.0,
        "shop_offers": int(shop_stats_sub["_n"].sum()) if not shop_stats_sub.empty else 0,
        "npc_offers": int(npc_stats_sub["_n"].sum()) if not npc_stats_sub.empty else 0,
        "unique_heroes": int(players_sub["hero_name"].nunique()),
        "aghanim_runs": int((matches_sub["final_room"] == "aghanim_arena").sum()),
    }

    # Precompute room-level & round-level death aggregates (real hero deaths only)
    room_games_map: dict[str, int] = {}
    room_rounds_map: dict[str, list[int]] = {}
    if not rounds_sub.empty:
        rg = rounds_sub.groupby("room_name")["match_id"].nunique()
        room_games_map = {str(k): int(v) for k, v in rg.items()}
        rr_cnt = rounds_sub.groupby(["room_name", "round_number"], as_index=False)["match_id"].nunique()
        for rm, grp in rr_cnt.groupby("room_name"):
            rm_tot = max(1, int(grp["match_id"].sum()))
            # Keep rounds representing >= 3% of that room's appearances
            kept = sorted(int(r["round_number"]) for _, r in grp.iterrows() if r["match_id"] >= max(1, rm_tot * 0.03))
            room_rounds_map[str(rm)] = kept

    room_death_stats: dict[str, tuple[int, int, int, float]] = {}
    room_ab_kills: dict[tuple[str, str, str], int] = {}
    room_sec_deaths: dict[tuple[str, int], tuple[int, int]] = {}
    if not deaths_room_sub.empty:
        dsub = deaths_room_sub.copy()
        dsub["dc"] = np.where(dsub["game_state"] == 2, dsub["deaths"], 0)
        dsub["dr"] = np.where(dsub["game_state"] == 4, dsub["deaths"], 0)
        rd_agg = dsub.groupby("room_name", as_index=False).agg(
            deaths=("deaths", "sum"), dc=("dc", "sum"), dr=("dr", "sum"), sum_sec=("sum_sec", "sum")
        )
        for _, r in rd_agg.iterrows():
            room_death_stats[str(r["room_name"])] = (int(r["deaths"]), int(r["dc"]), int(r["dr"]), float(r["sum_sec"]))
        sec_agg = dsub[dsub["sec_bucket_30s"] <= 330].groupby(["room_name", "sec_bucket_30s"], as_index=False).agg(
            deaths=("deaths", "sum"), dr=("dr", "sum")
        )
        for _, r in sec_agg.iterrows():
            room_sec_deaths[(str(r["room_name"]), int(r["sec_bucket_30s"]))] = (int(r["deaths"]), int(r["dr"]))
    if not deaths_room_ab_sub.empty:
        abk = deaths_room_ab_sub.groupby(["room_name", "attacker", "inflictor"], as_index=False)["deaths"].sum()
        for _, r in abk.iterrows():
            room_ab_kills[(str(r["room_name"]), str(r["attacker"]), str(r["inflictor"]))] = int(r["deaths"])

    # 2. Stage incoming damage & death profiles (tied to rounds!)
    stages_out: list[dict[str, Any]] = []
    abilities_by_room: dict[str, list[dict[str, Any]]] = {}
    timing_by_room: dict[str, list[dict[str, Any]]] = {}

    if not rdp_stage_sub.empty:
        stg = (
            rdp_stage_sub.groupby("room_name", as_index=False)
            .agg(
                games=("games", "sum"),
                total_dmg=("total_dmg", "sum"),
                dmg_phys=("dmg_phys", "sum"),
                dmg_mag=("dmg_mag", "sum"),
                dmg_pure=("dmg_pure", "sum"),
                hits=("hits", "sum"),
                max_hit=("max_hit", "max"),
                lt50=("lt50", "sum"),
                m250=("m250", "sum"),
                b750=("b750", "sum"),
                nuke=("nuke", "sum"),
            )
        )
        stg = stg[stg["games"] >= min_stage_games].copy()
        stg["dmg_pg"] = (stg["total_dmg"] / stg["games"]).round(0).astype(int)
        stg = stg.sort_values("dmg_pg", ascending=False)

        for _, r in stg.head(36).iterrows():
            td = max(1, int(r["total_dmg"]))
            rm = str(r["room_name"])
            rm_g = max(int(r["games"]), room_games_map.get(rm, int(r["games"])))
            d_tot, d_c, d_r, d_s = room_death_stats.get(rm, (0, 0, 0, 0.0))
            stages_out.append(
                {
                    "room": rm,
                    "label": nice_room_name(rm),
                    "boss": bool(room_is_boss.get(rm, False)),
                    "games": int(rm_g),
                    "dmg_pg": int(round(int(r["total_dmg"]) / max(1, rm_g))),
                    "d_pg": round(d_tot / max(1, rm_g), 2),
                    "dc_pg": round(d_c / max(1, rm_g), 2),
                    "dr_pg": round(d_r / max(1, rm_g), 2),
                    "d_sec": round(d_s / d_tot, 1) if d_tot > 0 else None,
                    "rnds": room_rounds_map.get(rm, []),
                    "phys": round(100.0 * r["dmg_phys"] / td, 1),
                    "magic": round(100.0 * r["dmg_mag"] / td, 1),
                    "pure": round(100.0 * r["dmg_pure"] / td, 1),
                    "mean": round(td / max(1, int(r["hits"])), 1),
                    "max": int(r["max_hit"]),
                    "lt50": int(r["lt50"]),
                    "m250": int(r["m250"]),
                    "b750": int(r["b750"]),
                    "nuke": int(r["nuke"]),
                }
            )

        # Top abilities & 30s timing curves (with death timing!) for ALL active rooms
        featured_rooms = {s["room"] for s in stages_out} | {
            "cogliacci_arena",
            "aghanim_arena",
            "holdout_bridges",
            "lich_arena",
            "pugna_arena",
            "morphling_arena",
            "tidehunter_arena",
            "lifestealer_arena",
            "hollow",
        }
        if not rdp_ab_sub.empty:
            ab_inc = rdp_ab_sub[rdp_ab_sub["room_name"].isin(featured_rooms)]
            if not ab_inc.empty:
                ab_agg = (
                    ab_inc.groupby(["room_name", "attacker", "inflictor", "damage_type"], as_index=False)
                    .agg(
                        hits=("hits", "sum"),
                        dmg=("dmg", "sum"),
                        max=("max", "max"),
                        lt50=("lt50", "sum"),
                        m250=("m250", "sum"),
                        b750=("b750", "sum"),
                        nuke=("nuke", "sum"),
                    )
                    .sort_values(["room_name", "dmg"], ascending=[True, False])
                )
                for rm, g in ab_agg.groupby("room_name"):
                    rm_s = str(rm)
                    abilities_by_room[rm_s] = [
                        {
                            "attacker": str(r["attacker"]),
                            "inflictor": str(r["inflictor"]),
                            "dtype": str(r["damage_type"]),
                            "hits": int(r["hits"]),
                            "dmg": int(r["dmg"]),
                            "mean": round(r["dmg"] / max(1, r["hits"]), 1),
                            "max": int(r["max"]),
                            "lt50": int(r["lt50"]),
                            "m250": int(r["m250"]),
                            "b750": int(r["b750"]),
                            "nuke": int(r["nuke"]),
                            "kills": room_ab_kills.get((rm_s, str(r["attacker"]), str(r["inflictor"])), 0),
                        }
                        for _, r in g.head(6).iterrows()
                    ]

        if not rdp_timing_sub.empty:
            tm_sub = rdp_timing_sub[rdp_timing_sub["room_name"].isin(featured_rooms)]
            if not tm_sub.empty:
                tm_agg = (
                    tm_sub.groupby(["room_name", "sec_bucket_30s"], as_index=False)
                    .agg(taken=("taken", "sum"), dealt=("dealt", "sum"), games=("games", "sum"))
                    .sort_values(["room_name", "sec_bucket_30s"])
                )
                for rm, g in tm_agg.groupby("room_name"):
                    rm_s = str(rm)
                    rm_tot_g = max(1, room_games_map.get(rm_s, int(g["games"].max())))
                    g2 = g[g["games"] >= max(1, min_stage_games // 2)]
                    timing_by_room[rm_s] = [
                        {
                            "s": int(r["sec_bucket_30s"]),
                            "taken": int(round(r["taken"] / max(1, r["games"]))),
                            "dealt": int(round(r["dealt"] / max(1, r["games"]))),
                            "d100": round(100.0 * room_sec_deaths.get((rm_s, int(r["sec_bucket_30s"])), (0, 0))[0] / rm_tot_g, 1),
                            "dr100": round(100.0 * room_sec_deaths.get((rm_s, int(r["sec_bucket_30s"])), (0, 0))[1] / rm_tot_g, 1),
                        }
                        for _, r in g2.iterrows()
                    ]

    # 2b. Round-by-Round Avg Damage & Hero Deaths (R1-R16, tied directly to each room!)
    rounds_out: list[dict[str, Any]] = []
    if not rounds_sub.empty:
        rnd_games = rounds_sub.groupby("round_number", as_index=False).agg(
            g=("match_id", "nunique"),
            boss=("is_boss_round", "max"),
            mini=("is_minigame_round", "max"),
        ).sort_values("round_number")
        # Team damage per round
        rnd_dmg_map: dict[int, tuple[int, int]] = {}
        if not hr_dmg_hero_sub.empty:
            rdm = hr_dmg_hero_sub.groupby("round_number", as_index=False).agg(taken=("taken", "sum"), dealt=("dealt", "sum"))
            for _, r in rdm.iterrows():
                rnd_dmg_map[int(r["round_number"])] = (int(r["taken"]), int(r["dealt"]))
        # Deaths per round + 30s death buckets per round + per-(round, room) deaths
        rnd_d_map: dict[int, tuple[int, int, int, float]] = {}
        rnd_tb_map: dict[int, list[list[Any]]] = {}
        rnd_rm_d_map: dict[tuple[int, str], int] = {}
        if not deaths_rnd_sub.empty:
            ds2 = deaths_rnd_sub.copy()
            ds2["dc"] = np.where(ds2["game_state"] == 2, ds2["deaths"], 0)
            ds2["dr"] = np.where(ds2["game_state"] == 4, ds2["deaths"], 0)
            r_da = ds2.groupby("round_number", as_index=False).agg(
                d=("deaths", "sum"), dc=("dc", "sum"), dr=("dr", "sum"), s=("sum_sec", "sum")
            )
            for _, r in r_da.iterrows():
                rnd_d_map[int(r["round_number"])] = (int(r["d"]), int(r["dc"]), int(r["dr"]), float(r["s"]))
            r_tb = ds2[ds2["sec_bucket_30s"] <= 330].groupby(["round_number", "sec_bucket_30s"], as_index=False).agg(
                d=("deaths", "sum"), dr=("dr", "sum")
            ).sort_values(["round_number", "sec_bucket_30s"])
            for rn, g in r_tb.groupby("round_number"):
                rnd_tb_map[int(rn)] = [[int(x["sec_bucket_30s"]), int(x["d"]), int(x["dr"])] for _, x in g.iterrows()]
            r_rmd = ds2.groupby(["round_number", "room_name"], as_index=False)["deaths"].sum()
            for _, r in r_rmd.iterrows():
                rnd_rm_d_map[(int(r["round_number"]), str(r["room_name"]))] = int(r["deaths"])
        # Per-(round, room) damage taken
        rnd_rm_taken_map: dict[tuple[int, str], int] = {}
        if not hr_dmg_room_sub.empty:
            rrt = hr_dmg_room_sub.groupby(["round_number", "room_name"], as_index=False)["taken"].sum()
            for _, r in rrt.iterrows():
                rnd_rm_taken_map[(int(r["round_number"]), str(r["room_name"]))] = int(r["taken"])

        rr_games = rounds_sub.groupby(["round_number", "room_name"], as_index=False)["match_id"].nunique()
        rr_by_rnd = {int(k): g.sort_values("match_id", ascending=False) for k, g in rr_games.groupby("round_number")}

        for _, r in rnd_games.iterrows():
            rn = int(r["round_number"])
            if rn < 1 or rn > 16:
                continue
            g_cnt = max(1, int(r["g"]))
            t_tot, dl_tot = rnd_dmg_map.get(rn, (0, 0))
            d_tot, dc_tot, dr_tot, d_sec = rnd_d_map.get(rn, (0, 0, 0, 0.0))
            rm_list = []
            if rn in rr_by_rnd:
                for _, rr in rr_by_rnd[rn].head(10).iterrows():
                    rm_k = str(rr["room_name"])
                    rm_g = max(1, int(rr["match_id"]))
                    rm_d = rnd_rm_d_map.get((rn, rm_k), 0)
                    rm_tk = rnd_rm_taken_map.get((rn, rm_k), 0)
                    rm_list.append([rm_k, rm_g, round(rm_d / rm_g, 2), int(round(rm_tk / rm_g))])
            tb_pts = [
                [sec, round(100.0 * dt / g_cnt, 1), round(100.0 * drt / g_cnt, 1)]
                for sec, dt, drt in rnd_tb_map.get(rn, [])
            ]
            rounds_out.append(
                {
                    "r": rn,
                    "g": g_cnt,
                    "boss": 1 if bool(r["boss"]) else 0,
                    "mini": 1 if bool(r["mini"]) else 0,
                    "taken": int(round(t_tot / g_cnt)),
                    "dealt": int(round(dl_tot / g_cnt)),
                    "d_pg": round(d_tot / g_cnt, 2),
                    "dc_pg": round(dc_tot / g_cnt, 2),
                    "dr_pg": round(dr_tot / g_cnt, 2),
                    "d_sec": round(d_sec / d_tot, 1) if d_tot > 0 else None,
                    "rooms": rm_list,
                    "tb": tb_pts,
                }
            )

    # 2c. Relationship Between Deaths & Run Success (unconfounded checkpoints + deaths/round + Win vs Loss pace)
    death_success: dict[str, Any] = {"stats": {}, "views": {}, "pace": []}
    if not matches_sub.empty:
        md_df = matches_sub[["match_id", "radiant_win", "max_round"]].copy()
        md_df["max_round"] = md_df["max_round"].clip(lower=1)
        if not deaths_match_sub.empty:
            md_df = md_df.merge(
                deaths_match_sub[["match_id", "tot_d", "d_r4", "d_r9", "d_r13", "d_rosh13"]],
                on="match_id",
                how="left",
            )
        for col in ("tot_d", "d_r4", "d_r9", "d_r13", "d_rosh13"):
            if col not in md_df.columns:
                md_df[col] = 0
            md_df[col] = md_df[col].fillna(0)
        md_df["dpr"] = md_df["tot_d"] / md_df["max_round"]

        def bucket_wr(df_in: pd.DataFrame, col: str, edges: list[tuple[str, float, float]]) -> list[list[Any]]:
            out_b = []
            for lbl, lo, hi in edges:
                sub = df_in[(df_in[col] >= lo) & (df_in[col] < hi)]
                if len(sub) > 0:
                    out_b.append([
                        lbl,
                        int(len(sub)),
                        round(100.0 * float(sub["radiant_win"].mean()), 1),
                        round(float(sub["max_round"].mean()), 1),
                    ])
            return out_b

        def lin_slope_pct(df_in: pd.DataFrame, col: str) -> float | None:
            if len(df_in) < 10:
                return None
            x = df_in[col].to_numpy(dtype=np.float64)
            y = df_in["radiant_win"].to_numpy(dtype=np.float64) * 100.0
            vx = np.var(x)
            if vx <= 1e-9:
                return None
            return round(float(np.cov(x, y, ddof=0)[0, 1] / vx), 2)

        def pearson_r(df_in: pd.DataFrame, col: str) -> float | None:
            if len(df_in) < 10:
                return None
            x = df_in[col].to_numpy(dtype=np.float64)
            y = df_in["radiant_win"].to_numpy(dtype=np.float64)
            sx, sy = np.std(x), np.std(y)
            if sx <= 1e-9 or sy <= 1e-9:
                return None
            return round(float(np.corrcoef(x, y)[0, 1]), 2)

        wins_m = md_df[md_df["radiant_win"] == 1]
        loss_m = md_df[md_df["radiant_win"] == 0]
        r4_m = md_df[md_df["max_round"] >= 4]
        r9_m = md_df[md_df["max_round"] >= 9]
        r13_m = md_df[md_df["max_round"] >= 13]

        death_success["stats"] = {
            "win_dpr": round(float(wins_m["dpr"].mean()), 2) if len(wins_m) else None,
            "loss_dpr": round(float(loss_m["dpr"].mean()), 2) if len(loss_m) else None,
            "win_tot": round(float(wins_m["tot_d"].mean()), 1) if len(wins_m) else None,
            "loss_tot": round(float(loss_m["tot_d"].mean()), 1) if len(loss_m) else None,
            "corr_dpr": pearson_r(md_df, "dpr"),
            "slope_r4": lin_slope_pct(r4_m, "d_r4"),
            "slope_r9": lin_slope_pct(r9_m, "d_r9"),
            "slope_r13": lin_slope_pct(r13_m, "d_r13"),
        }
        death_success["views"] = {
            "dpr": bucket_wr(md_df, "dpr", [("< 1.0", 0, 1.0), ("1.0–1.5", 1.0, 1.5), ("1.5–2.0", 1.5, 2.0), ("2.0–2.5", 2.0, 2.5), ("2.5–3.5", 2.5, 3.5), ("3.5+", 3.5, 1e9)]),
            "r4": bucket_wr(r4_m, "d_r4", [("0–2", 0, 3), ("3–5", 3, 6), ("6–8", 6, 9), ("9–12", 9, 13), ("13+", 13, 1e9)]),
            "r9": bucket_wr(r9_m, "d_r9", [("0–8", 0, 9), ("9–15", 9, 16), ("16–22", 16, 23), ("23–30", 23, 31), ("31+", 31, 1e9)]),
            "r13": bucket_wr(r13_m, "d_r13", [("0–15", 0, 16), ("16–25", 16, 26), ("26–35", 26, 36), ("36–50", 36, 51), ("51+", 51, 1e9)]),
            "rosh": bucket_wr(r13_m, "d_rosh13", [("0–2", 0, 3), ("3–5", 3, 6), ("6–8", 6, 9), ("9–12", 9, 13), ("13+", 13, 1e9)]),
        }

        # Win vs Loss Death Pace by Round (R1-R15): [r, win_d_pg, loss_d_pg, win_cum, loss_cum]
        if not rounds_sub.empty:
            rm_win = rounds_sub[["match_id", "round_number"]].drop_duplicates().merge(
                matches_sub[["match_id", "radiant_win"]], on="match_id", how="inner"
            )
            g_rw = rm_win.groupby(["round_number", "radiant_win"])["match_id"].nunique().to_dict()
            d_rw: dict[tuple[int, int], int] = {}
            if not deaths_rnd_sub.empty:
                d_rw = deaths_rnd_sub.groupby(["round_number", "radiant_win"])["deaths"].sum().to_dict()
            w_cum, l_cum = 0.0, 0.0
            pace_rows = []
            for rn in range(1, 16):
                wg = int(g_rw.get((rn, 1), 0))
                lg = int(g_rw.get((rn, 0), 0))
                if wg == 0 and lg == 0:
                    continue
                wd = round(float(d_rw.get((rn, 1), 0)) / wg, 2) if wg > 0 else None
                ld = round(float(d_rw.get((rn, 0), 0)) / lg, 2) if lg > 0 else None
                if wd is not None:
                    w_cum += wd
                if ld is not None:
                    l_cum += ld
                pace_rows.append([
                    rn,
                    wd,
                    ld,
                    round(w_cum, 1) if wd is not None else None,
                    round(l_cum, 1) if ld is not None else None,
                ])
            death_success["pace"] = pace_rows

    # 3. Phase combat (Active Combat vs Roshan Chase)
    pc_out: list[dict[str, Any]] = []
    if not phase_sub.empty:
        pg = phase_sub.groupby("game_state", as_index=False).agg(
            deaths=("hero_deaths", "sum"), creeps=("creeps_killed", "sum"), dmg=("dmg_taken", "sum")
        )
        for _, r in pg.sort_values("game_state").iterrows():
            pc_out.append(
                {
                    "phase": "Active Combat" if int(r["game_state"]) == 2 else "Roshan Chase",
                    "deaths": int(r["deaths"]),
                    "creeps": int(r["creeps"]),
                    "dmg": int(r["dmg"]),
                }
            )

    # 4. Team spread (Wins vs Losses)
    sp_out: list[dict[str, Any]] = []
    if not spread_sub.empty:
        spg = (
            spread_sub.groupby(["room_name", "game_state"], as_index=False)
            .agg(
                games=("games", "sum"),
                win_cnt=("win_cnt", "sum"),
                win_sum=("win_sum", "sum"),
                loss_cnt=("loss_cnt", "sum"),
                loss_sum=("loss_sum", "sum"),
            )
        )
        spg = spg[(spg["games"] >= min_stage_games) & (spg["win_cnt"] > 0) & (spg["loss_cnt"] > 0)].copy()
        if not spg.empty:
            spg["win"] = spg["win_sum"] / spg["win_cnt"]
            spg["loss"] = spg["loss_sum"] / spg["loss_cnt"]
            spg = spg.sort_values("loss", ascending=False)
            for _, r in spg.head(12).iterrows():
                sp_out.append(
                    {
                        "room": str(r["room_name"]),
                        "label": nice_room_name(str(r["room_name"])),
                        "phase": "Active Combat" if int(r["game_state"]) == 2 else "Roshan Chase",
                        "win": int(round(r["win"])),
                        "loss": int(round(r["loss"])),
                        "games": int(r["games"]),
                    }
                )

    # 5. Meta Decisions by Act
    meta_out: list[dict[str, Any]] = []
    if not meta_stats_sub.empty:
        for dec_col, label in [("rerolled", "Reroll Shop"), ("pinned_any_in_offer", "Pin Card"), ("life_bought", "Buy Extra Life")]:
            m_dec = meta_stats_sub[meta_stats_sub["decision"] == dec_col]
            if m_dec.empty:
                continue
            sub = aggregate_wpa_from_stats(m_dec, ["act"], shrink_k=shrink_k if shrink_k is not None else 25.0)
            for _, r in sub.iterrows():
                meta_out.append(
                    {
                        "decision": label,
                        "act": int(r["act"]),
                        "offers": int(r["offers"]),
                        "picked": int(r["bought"]),
                        "rate_pct": clean_num(r["buy_rate_pct"], 1),
                        "wpa_pct": clean_num(r["wpa_eb_pct"], 2),
                        "se": clean_num(r["post_se_pct"], 2) if "post_se_pct" in r else None,
                    }
                )

    # 6. Slice-level Shop & Souvenir WPA (shrunk toward global priors when N is small!)
    wpa_slice_global = aggregate_wpa_from_stats(
        shop_stats_sub,
        ["offer_kind", "item_key", "display_name", "item_category"],
        prior_map=global_shop_prior if slice_key != "all" else None,
        prior_key_cols=["offer_kind", "item_key"] if slice_key != "all" else None,
        shrink_k=shrink_k,
        min_offers=min_shop_all,
        has_cost=True,
    )
    slice_global_prior = (
        {(r["offer_kind"], r["item_key"]): r["wpa_eb_pct"] / 100.0 for _, r in wpa_slice_global.iterrows()}
        if not wpa_slice_global.empty
        else global_shop_prior
    )

    wpa_hero_all = aggregate_wpa_from_stats(
        shop_stats_sub,
        ["hero_name", "offer_kind", "item_key", "display_name", "item_category"],
        prior_map=slice_global_prior,
        prior_key_cols=["offer_kind", "item_key"],
        shrink_k=shrink_k,
        min_offers=min_shop_all,
        has_cost=True,
    )
    hero_all_prior = (
        {(r["hero_name"], r["offer_kind"], r["item_key"]): r["wpa_eb_pct"] / 100.0 for _, r in wpa_hero_all.iterrows()}
        if not wpa_hero_all.empty
        else {}
    )

    wpa_hero_act = aggregate_wpa_from_stats(
        shop_stats_sub,
        ["hero_name", "act", "offer_kind", "item_key", "display_name", "item_category"],
        prior_map=hero_all_prior,
        prior_key_cols=["hero_name", "offer_kind", "item_key"],
        shrink_k=shrink_k,
        min_offers=min_shop_act,
        has_cost=True,
    )
    hero_act_prior = (
        {(r["hero_name"], r["act"], r["offer_kind"], r["item_key"]): r["wpa_eb_pct"] / 100.0 for _, r in wpa_hero_act.iterrows()}
        if not wpa_hero_act.empty
        else {}
    )

    wpa_hero_rnd = aggregate_wpa_from_stats(
        shop_stats_sub,
        ["hero_name", "round_number", "act", "offer_kind", "item_key", "display_name", "item_category"],
        prior_map=hero_act_prior,
        prior_key_cols=["hero_name", "act", "offer_kind", "item_key"],
        shrink_k=shrink_k,
        min_offers=min_shop_rnd,
        has_cost=True,
    )

    # Item-Adjusted Augments & Event NPCs (DerSimonian-Laird EB + match-clustered SEs)
    aug_hero = aggregate_wpa_from_stats(
        aug_stats_sub,
        ["hero_name", "affix_key", "affix_display_name"],
        prior_map=global_aug_prior,
        prior_key_cols=["affix_key"],
        shrink_k=shrink_k,
        min_offers=min_shop_act,
    )

    npc_slice_global = aggregate_wpa_from_stats(
        npc_stats_sub,
        ["npc_type", "choice_key", "choice_label"],
        prior_map=global_npc_prior if slice_key != "all" else None,
        prior_key_cols=["npc_type", "choice_key"] if slice_key != "all" else None,
        shrink_k=shrink_k,
        min_offers=min_shop_all,
        has_cost=True,
        has_reward=True,
    )
    npc_slice_prior = (
        {(r["npc_type"], r["choice_key"]): r["wpa_eb_pct"] / 100.0 for _, r in npc_slice_global.iterrows()}
        if not npc_slice_global.empty
        else global_npc_prior
    )
    npc_hero = aggregate_wpa_from_stats(
        npc_stats_sub,
        ["hero_name", "npc_type", "choice_key", "choice_label"],
        prior_map=npc_slice_prior,
        prior_key_cols=["npc_type", "choice_key"],
        shrink_k=shrink_k,
        min_offers=1,
        has_cost=True,
        has_reward=True,
    )

    def pack_shop_list(df: pd.DataFrame, lim: int | None = None) -> list[dict[str, Any]]:
        if df.empty:
            return []
        src = df if lim is None else df.head(lim)
        return [
            {
                "n": str(r["display_name"]),
                "o": int(r["offers"]),
                "br": clean_num(r["buy_rate_pct"], 1),
                "wr": clean_num(r["win_rate_bought_pct"], 1),
                "wd": clean_num(r["win_diff_pct"], 1),
                "wpa": clean_num(r["wpa_eb_pct"], 2),
                "se": clean_num(r["post_se_pct"], 2) if "post_se_pct" in r else None,
                "lcb": clean_num(r["lcb_pct"], 2) if "lcb_pct" in r else None,
                "cost": int(r["avg_cost"]) if pd.notna(r["avg_cost"]) else 0,
                "w1k": clean_num(r["wpa_per_1k_gold"], 2),
            }
            for _, r in src.iterrows()
        ]

    # Pre-group hero tables once (O(N) instead of O(H*N))
    h_all_map = {k: g for k, g in wpa_hero_all.groupby("hero_name")} if not wpa_hero_all.empty else {}
    h_act_map = {k: g for k, g in wpa_hero_act.groupby("hero_name")} if not wpa_hero_act.empty else {}
    h_rnd_map = {k: g for k, g in wpa_hero_rnd.groupby("hero_name")} if not wpa_hero_rnd.empty else {}
    h_aug_map = {k: g for k, g in aug_hero.groupby("hero_name")} if not aug_hero.empty else {}
    h_npc_map = {k: g for k, g in npc_hero.groupby("hero_name")} if not npc_hero.empty else {}

    # Hero Ability Tracking: merge hero outgoing damage + ability casts + skill levels
    h_ab_dmg_map: dict[str, pd.DataFrame] = {}
    if not rdp_hero_ab_sub.empty:
        h_dmg_agg = (
            rdp_hero_ab_sub.groupby(["attacker", "inflictor", "damage_type"], as_index=False)
            .agg(dmg=("dmg", "sum"), hits=("hits", "sum"), max_hit=("max_hit", "max"))
            .sort_values(["attacker", "dmg"], ascending=[True, False])
        )
        # Collapse multiple damage types on same (attacker, inflictor) by keeping dominant dtype
        h_dmg_tot = (
            h_dmg_agg.groupby(["attacker", "inflictor"], as_index=False)
            .agg(dmg=("dmg", "sum"), hits=("hits", "sum"), max_hit=("max_hit", "max"), dtype=("damage_type", "first"))
            .sort_values(["attacker", "dmg"], ascending=[True, False])
        )
        h_ab_dmg_map = {str(k): g for k, g in h_dmg_tot.groupby("attacker")}

    h_ab_cast_map: dict[str, dict[str, int]] = {}
    if not ab_casts_sub.empty:
        cg = ab_casts_sub.groupby(["attacker", "inflictor"], as_index=False)["casts"].sum()
        for _, r in cg.iterrows():
            h_ab_cast_map.setdefault(str(r["attacker"]), {})[str(r["inflictor"])] = int(r["casts"])

    h_ab_heal_map: dict[str, dict[str, int]] = {}
    if not ab_heals_sub.empty:
        hg = ab_heals_sub.groupby(["attacker", "inflictor"], as_index=False)["heal"].sum()
        for _, r in hg.iterrows():
            h_ab_heal_map.setdefault(str(r["attacker"]), {})[str(r["inflictor"])] = int(r["heal"])

    h_ab_lvl_map: dict[str, dict[str, tuple[float | None, float | None, int]]] = {}
    if not ab_lvls_sub.empty:
        lg = ab_lvls_sub.groupby(["hero_name", "ability_name"], as_index=False).agg(
            games=("games", "sum"),
            sum_lvl=("sum_lvl", "sum"),
            cnt_r4=("cnt_r4", "sum"),
            sum_r4=("sum_r4", "sum"),
        )
        for _, r in lg.iterrows():
            abn = str(r["ability_name"])
            if is_noise_ability(abn):
                continue
            g_cnt = int(r["games"])
            c_r4 = int(r["cnt_r4"])
            avg_lvl = float(r["sum_lvl"]) / g_cnt if g_cnt > 0 else np.nan
            avg_r4 = float(r["sum_r4"]) / c_r4 if c_r4 > 0 else np.nan
            h_ab_lvl_map.setdefault(str(r["hero_name"]), {})[abn] = (
                clean_num(avg_lvl, 2),
                clean_num(avg_r4, 1),
                g_cnt,
            )

    # First-Max Skill Order WPA per hero (which core ability reached Level 4 first)
    h_fm_map: dict[str, list[dict[str, Any]]] = {}
    if not first_max_sub.empty:
        # One-vs-rest within each hero across players who maxed at least one core ability
        fm_hero_totals = first_max_sub.groupby("hero_name")["match_id"].count().to_dict()
        for hk_fm, grp_fm in first_max_sub.groupby("hero_name"):
            hk_s = str(hk_fm)
            tot_n = int(fm_hero_totals.get(hk_fm, 0))
            if tot_n < max(3, min_hero_games):
                continue
            ab_counts = grp_fm["ability_name"].value_counts()
            fm_rows: list[dict[str, Any]] = []
            res_all = grp_fm["win_resid"].to_numpy(dtype=np.float64)
            for ab_n, cnt in ab_counts.items():
                cnt_i = int(cnt)
                if cnt_i < max(2, int(tot_n * 0.02)):
                    continue
                mask_ab = (grp_fm["ability_name"] == ab_n).to_numpy()
                n_other = tot_n - cnt_i
                if n_other > 0:
                    wpa_raw = float(res_all[mask_ab].mean() - res_all[~mask_ab].mean())
                    n_eff = (cnt_i * n_other) / tot_n
                else:
                    wpa_raw = float(res_all[mask_ab].mean())
                    n_eff = 0.5 * cnt_i
                wpa_eb = (n_eff / (n_eff + 15.0)) * wpa_raw
                fm_rows.append(
                    {
                        "k": str(ab_n),
                        "n": nice_ability_name(str(ab_n), hk_s, name_by_internal, ability_loc),
                        "o": cnt_i,
                        "pr": round(100.0 * cnt_i / tot_n, 1),
                        "wpa": round(100.0 * wpa_eb, 2),
                    }
                )
            fm_rows.sort(key=lambda x: (-x["wpa"], -x["o"]))
            if fm_rows:
                h_fm_map[hk_s] = fm_rows[:6]

    # Interactive NPCs Global Summary (all 17 NPCs: encounters, take%, use-vs-skip WPA & raw WR diff, top options)
    npc_use_wpa_map: dict[str, tuple[int, float, float | None, float | None, int, int, int]] = {}
    if not npc_enc_stats_sub.empty:
        enc_agg = npc_enc_stats_sub.groupby("npc_type", as_index=False).agg(
            enc=("_n", "sum"),
            picked=("_nb", "sum"),
            min_r=("min_r", "min"),
            max_r=("max_r", "max"),
            opt_obj=("opt_obj", "max"),
        )
        enc_wpa = aggregate_wpa_from_stats(npc_enc_stats_sub, ["npc_type"], shrink_k=shrink_k)
        ew_lookup = (
            {
                str(r["npc_type"]): (clean_num(r["wpa_eb_pct"], 2), clean_num(r["win_diff_pct"], 1))
                for _, r in enc_wpa.iterrows()
            }
            if not enc_wpa.empty
            else {}
        )
        for _, r in enc_agg.iterrows():
            nt = str(r["npc_type"])
            u_wpa, u_wd = ew_lookup.get(nt, (None, None))
            enc_n = int(r["enc"])
            take_frac = float(r["picked"]) / enc_n if enc_n > 0 else 0.0
            npc_use_wpa_map[nt] = (
                enc_n,
                clean_num(100.0 * take_frac, 1),
                u_wpa,
                u_wd,
                int(r["min_r"]),
                int(r["max_r"]),
                int(r["opt_obj"] or 0),
            )

    # Per-Hero Interactive NPC Encounter Summary (encounters, take%, use-vs-skip WPA & raw WR diff)
    h_npc_enc_map: dict[str, list[dict[str, Any]]] = {}
    if not npc_enc_stats_sub.empty:
        h_enc_agg = npc_enc_stats_sub.groupby(["hero_name", "npc_type"], as_index=False).agg(
            enc=("_n", "sum"),
            picked=("_nb", "sum"),
        )
        slice_use_prior = {
            (nt,): (vals[2] / 100.0)
            for nt, vals in npc_use_wpa_map.items()
            if vals[2] is not None
        }
        h_enc_wpa = aggregate_wpa_from_stats(
            npc_enc_stats_sub,
            ["hero_name", "npc_type"],
            prior_map=slice_use_prior,
            prior_key_cols=["npc_type"],
            shrink_k=shrink_k,
            min_offers=1,
        )
        h_ew_lookup = (
            {
                (str(r["hero_name"]), str(r["npc_type"])): (
                    clean_num(r["wpa_eb_pct"], 2),
                    clean_num(r["win_diff_pct"], 1),
                )
                for _, r in h_enc_wpa.iterrows()
            }
            if not h_enc_wpa.empty
            else {}
        )
        for hk_e, grp_e in h_enc_agg.sort_values("enc", ascending=False).groupby("hero_name"):
            rows_ne: list[dict[str, Any]] = []
            for _, r in grp_e.iterrows():
                nt_e = str(r["npc_type"])
                u_wpa, u_wd = h_ew_lookup.get((str(hk_e), nt_e), (None, None))
                enc_n = int(r["enc"])
                take_frac = float(r["picked"]) / enc_n if enc_n > 0 else 0.0
                rows_ne.append(
                    {
                        "npc": nt_e,
                        "enc": enc_n,
                        "take": clean_num(100.0 * take_frac, 1),
                        "use_wpa": u_wpa,
                        "use_wd": u_wd,
                    }
                )
            h_npc_enc_map[str(hk_e)] = rows_ne

    npc_summary_out: list[dict[str, Any]] = []
    if not npc_slice_global.empty:
        npc_opts_by_type = {str(k): g for k, g in npc_slice_global.groupby("npc_type")}
        for nt, (enc, take_pct, use_wpa, use_wd, min_r, max_r, opt_obj) in sorted(npc_use_wpa_map.items(), key=lambda kv: -kv[1][0]):
            g_opts = npc_opts_by_type.get(nt, pd.DataFrame())
            if nt == "Splashy":
                opt_lim = 15
            elif nt in ("DoorPrize", "SouvenirDealer"):
                opt_lim = 14
            else:
                opt_lim = 8

            # For SouvenirDealer (Crumpy), always surface Legendary & Rare Souvenir Augments (55%+ pick rate!)
            if nt == "SouvenirDealer" and not g_opts.empty:
                pinned = g_opts[g_opts["choice_key"].isin(["souvenir_augment_legendary", "souvenir_augment_rare"])]
                rest = g_opts[~g_opts["choice_key"].isin(["souvenir_augment_legendary", "souvenir_augment_rare"])]
                sel_opts = pd.concat([pinned, rest.head(max(1, opt_lim - len(pinned)))], ignore_index=True)
            else:
                sel_opts = g_opts.head(opt_lim)

            opts_list = [
                {
                    "n": str(r["choice_label"]),
                    "o": int(r["offers"]),
                    "b": int(r["bought"]),
                    "pr": clean_num(r["buy_rate_pct"], 1),
                    "wr": clean_num(r["win_rate_bought_pct"], 1),
                    "wd": clean_num(r["win_diff_pct"], 1),
                    "wpa": clean_num(r["wpa_eb_pct"], 2),
                    "cost": int(r["avg_cost"]) if pd.notna(r["avg_cost"]) else 0,
                    "rew": int(r["avg_reward"]) if "avg_reward" in r and pd.notna(r["avg_reward"]) else 0,
                }
                for _, r in sel_opts.iterrows()
            ]
            disp_lbl, role_txt, meta_opt_obj = NPC_META.get(nt, (nt, "Interactive Event NPC", bool(opt_obj)))
            npc_summary_out.append(
                {
                    "npc": nt,
                    "label": disp_lbl,
                    "role": role_txt,
                    "opt_obj": 1 if (opt_obj or meta_opt_obj) else 0,
                    "enc": enc,
                    "take": take_pct,
                    "use_wpa": use_wpa,
                    "use_wd": use_wd,
                    "min_r": min_r,
                    "max_r": max_r,
                    "opts": opts_list,
                }
            )

    # Hero summary + power curves in this slice
    p_m = players_sub.merge(matches_sub[["match_id", "radiant_win", "max_round"]], on="match_id", how="inner")
    h_sum = (
        p_m.groupby("hero_name", as_index=False)
        .agg(
            games=("match_id", "count"),
            wr=("radiant_win", "mean"),
            max_r=("max_round", "mean"),
            lvl=("final_level", "mean"),
            cogs=("cog_upgrade_count", "mean"),
        )
    )
    h_sum = h_sum[h_sum["games"] >= min_hero_games].sort_values("games", ascending=False)

    # Power curves (from pre-aggregated additive stats)
    h_cv_map: dict[str, pd.DataFrame] = {}
    if not cv_stats_sub.empty:
        cv_agg = (
            cv_stats_sub.groupby(["hero_name", "round_number"], as_index=False)
            .agg(
                w_nw_cnt=("w_nw_cnt", "sum"),
                w_nw_sum=("w_nw_sum", "sum"),
                l_nw_cnt=("l_nw_cnt", "sum"),
                l_nw_sum=("l_nw_sum", "sum"),
                w_hp_cnt=("w_hp_cnt", "sum"),
                w_hp_sum=("w_hp_sum", "sum"),
                l_hp_cnt=("l_hp_cnt", "sum"),
                l_hp_sum=("l_hp_sum", "sum"),
            )
            .sort_values(["hero_name", "round_number"])
        )
        with np.errstate(divide="ignore", invalid="ignore"):
            cv_agg["w_nw"] = np.where(cv_agg["w_nw_cnt"] > 0, cv_agg["w_nw_sum"] / cv_agg["w_nw_cnt"], np.nan)
            cv_agg["l_nw"] = np.where(cv_agg["l_nw_cnt"] > 0, cv_agg["l_nw_sum"] / cv_agg["l_nw_cnt"], np.nan)
            cv_agg["w_hp"] = np.where(cv_agg["w_hp_cnt"] > 0, cv_agg["w_hp_sum"] / cv_agg["w_hp_cnt"], np.nan)
            cv_agg["l_hp"] = np.where(cv_agg["l_hp_cnt"] > 0, cv_agg["l_hp_sum"] / cv_agg["l_hp_cnt"], np.nan)
        h_cv_map = {k: g for k, g in cv_agg.groupby("hero_name")}

    # Per-Hero x Round Deaths & Avg Damage (exact denominator = games where that hero reached Round r!)
    hero_total_deaths_map: dict[str, int] = {}
    hero_wl_deaths_map: dict[str, tuple[float | None, float | None]] = {}
    hero_rnd_wl_d_map: dict[tuple[str, int], tuple[float | None, float | None]] = {}
    hero_rnd_rows_map: dict[str, list[list[Any]]] = {}
    if not players_sub.empty and not rounds_sub.empty:
        p_win = players_sub[["match_id", "hero_name"]].merge(
            matches_sub[["match_id", "radiant_win"]], on="match_id", how="inner"
        )
        p_wl_g = p_win.groupby(["hero_name", "radiant_win"])["match_id"].nunique().to_dict()
        hr_wl_app = p_win.merge(rounds_sub[["match_id", "round_number"]].drop_duplicates(), on="match_id", how="inner")
        hr_wl_g = hr_wl_app.groupby(["hero_name", "round_number", "radiant_win"])["match_id"].nunique().to_dict()

        hr_app = (
            players_sub[["match_id", "hero_name"]]
            .merge(rounds_sub[["match_id", "round_number"]], on="match_id", how="inner")
            .groupby(["hero_name", "round_number"], as_index=False)["match_id"]
            .nunique()
            .rename(columns={"match_id": "g"})
        )
        if not deaths_hero_sub.empty:
            ds_h = deaths_hero_sub.copy()
            ds_h["dc"] = np.where(ds_h["game_state"] == 2, ds_h["deaths"], 0)
            ds_h["dr"] = np.where(ds_h["game_state"] == 4, ds_h["deaths"], 0)
            ht = ds_h.groupby("hero_name")["deaths"].sum()
            hero_total_deaths_map = {str(k): int(v) for k, v in ht.items()}

            # Hero deaths split by Winning vs Losing runs (total & per round)
            h_wl_d = ds_h.groupby(["hero_name", "radiant_win"])["deaths"].sum().to_dict()
            hr_wl_d = ds_h.groupby(["hero_name", "round_number", "radiant_win"])["deaths"].sum().to_dict()
            for hk in players_sub["hero_name"].dropna().unique():
                hk_s = str(hk)
                wg = int(p_wl_g.get((hk_s, 1), 0))
                lg = int(p_wl_g.get((hk_s, 0), 0))
                hero_wl_deaths_map[hk_s] = (
                    round(float(h_wl_d.get((hk_s, 1), 0)) / wg, 2) if wg > 0 else None,
                    round(float(h_wl_d.get((hk_s, 0), 0)) / lg, 2) if lg > 0 else None,
                )
                for rn in range(1, 16):
                    rwg = int(hr_wl_g.get((hk_s, rn, 1), 0))
                    rlg = int(hr_wl_g.get((hk_s, rn, 0), 0))
                    if rwg > 0 or rlg > 0:
                        hero_rnd_wl_d_map[(hk_s, rn)] = (
                            round(float(hr_wl_d.get((hk_s, rn, 1), 0)) / rwg, 2) if rwg > 0 else None,
                            round(float(hr_wl_d.get((hk_s, rn, 0), 0)) / rlg, 2) if rlg > 0 else None,
                        )

            hd_r = ds_h.groupby(["hero_name", "round_number"], as_index=False).agg(
                d=("deaths", "sum"), dc=("dc", "sum"), dr=("dr", "sum"), s=("sum_sec", "sum")
            )
            hr_app = hr_app.merge(hd_r, on=["hero_name", "round_number"], how="left")
        else:
            hr_app["d"] = 0
            hr_app["dc"] = 0
            hr_app["dr"] = 0
            hr_app["s"] = 0.0
        if not hr_dmg_hero_sub.empty:
            hd_dm = hr_dmg_hero_sub.groupby(["hero_name", "round_number"], as_index=False).agg(
                taken=("taken", "sum"), dealt=("dealt", "sum")
            )
            hr_app = hr_app.merge(hd_dm, on=["hero_name", "round_number"], how="left")
        else:
            hr_app["taken"] = 0
            hr_app["dealt"] = 0

        for col in ("d", "dc", "dr", "s", "taken", "dealt"):
            hr_app[col] = hr_app[col].fillna(0)

        for hk, grp in hr_app[hr_app["round_number"].between(1, 16)].sort_values("round_number").groupby("hero_name"):
            rows_r = []
            for _, rr in grp.iterrows():
                g_c = max(1, int(rr["g"]))
                d_c = float(rr["d"])
                rows_r.append(
                    [
                        int(rr["round_number"]),
                        g_c,
                        round(d_c / g_c, 2),
                        round(float(rr["dc"]) / g_c, 2),
                        round(float(rr["dr"]) / g_c, 2),
                        round(float(rr["s"]) / d_c, 1) if d_c > 0 else None,
                        int(round(float(rr["taken"]) / g_c)),
                        int(round(float(rr["dealt"]) / g_c)),
                    ]
                )
            hero_rnd_rows_map[str(hk)] = rows_r

    # Generous limits so hero item lists are complete, scrollable & searchable while keeping 31-slice HTML snappy
    is_core_slice = slice_key in ("all", "5+", "5")
    lim_all_c = None
    lim_all_s = 150 if is_core_slice else 80
    lim_all_l = 150 if is_core_slice else 80
    lim_all_p = None
    lim_act_c = None
    lim_act_s = 60 if is_core_slice else 35
    lim_act_l = 60 if is_core_slice else 35
    lim_act_p = None
    lim_rnd_c = 35 if is_core_slice else 20
    lim_rnd_s = 25 if is_core_slice else 14
    lim_rnd_l = 25 if is_core_slice else 14
    lim_rnd_p = 25 if is_core_slice else 15

    heroes_list: list[dict[str, Any]] = []
    hero_details: dict[str, dict[str, Any]] = {}

    for _, hr in h_sum.iterrows():
        hkey = str(hr["hero_name"])
        h_npc = h_npc_map.get(hkey, pd.DataFrame())
        dp = (
            h_npc[(h_npc["npc_type"] == "DoorPrize") & (h_npc["offers"] >= min_shop_rnd)]
            if not h_npc.empty
            else pd.DataFrame()
        )
        sd = (
            h_npc[(h_npc["npc_type"] == "SouvenirDealer") & (h_npc["offers"] >= min_shop_rnd)]
            if not h_npc.empty
            else pd.DataFrame()
        )
        ev = h_npc[~h_npc["npc_type"].isin(["DoorPrize", "SouvenirDealer"])] if not h_npc.empty else pd.DataFrame()

        top_souv = str(dp.iloc[0]["choice_label"]) if not dp.empty else "-"
        top_souv_wpa = clean_num(dp.iloc[0]["wpa_eb_pct"], 1) if not dp.empty else None

        h_games_cnt = max(1, int(hr["games"]))
        h_wd, h_ld = hero_wl_deaths_map.get(hkey, (None, None))
        heroes_list.append(
            {
                "key": hkey,
                "name": nice_hero_name(hkey),
                "games": int(hr["games"]),
                "wr": clean_num(100.0 * hr["wr"], 1),
                "max_r": clean_num(hr["max_r"], 1),
                "lvl": clean_num(hr["lvl"], 1),
                "cogs": clean_num(hr["cogs"], 1),
                "d_pg": round(hero_total_deaths_map.get(hkey, 0) / h_games_cnt, 2),
                "w_d": h_wd,
                "l_d": h_ld,
                "top_souvenir": top_souv,
                "top_souvenir_wpa": top_souv_wpa,
            }
        )

        def split_k(
            df: pd.DataFrame,
            lc: int | None,
            ls: int | None,
            ll: int | None,
            lp: int | None,
        ) -> dict[str, list[dict[str, Any]]]:
            if df.empty:
                return {"cards": [], "scrolls": [], "ltos": [], "components": []}
            return {
                "cards": pack_shop_list(df[df["offer_kind"] == "shop_item_header"], lc),
                "scrolls": pack_shop_list(df[df["offer_kind"] == "enchantment_scroll"], ls),
                "ltos": pack_shop_list(df[df["offer_kind"] == "limited_time_offer"], ll),
                "components": pack_shop_list(df[df["offer_kind"] == "shop_item_component"], lp),
            }

        ha = h_all_map.get(hkey, pd.DataFrame())
        hact = h_act_map.get(hkey, pd.DataFrame())
        hrnd = h_rnd_map.get(hkey, pd.DataFrame())

        scopes: dict[str, dict[str, list[dict[str, Any]]]] = {
            "all": split_k(ha, lim_all_c, lim_all_s, lim_all_l, lim_all_p)
        }
        if not hact.empty:
            for a in (1, 2, 3):
                sub_a = hact[hact["act"] == a]
                if not sub_a.empty:
                    scopes[f"act{a}"] = split_k(sub_a, lim_act_c, lim_act_s, lim_act_l, lim_act_p)
        if not hrnd.empty:
            for rn, sub_r in hrnd.groupby("round_number"):
                rn_i = int(rn)
                if 2 <= rn_i <= 14:
                    scopes[f"r{rn_i}"] = split_k(sub_r, lim_rnd_c, lim_rnd_s, lim_rnd_l, lim_rnd_p)

        h_aug = h_aug_map.get(hkey, pd.DataFrame())
        h_cv = h_cv_map.get(hkey, pd.DataFrame())

        # Per-hero tracked abilities (damage dealt + healing + casts + skill levels)
        h_games = max(1, int(hr["games"]))
        dmg_df = h_ab_dmg_map.get(hkey, pd.DataFrame())
        casts_dict = h_ab_cast_map.get(hkey, {})
        heals_dict = h_ab_heal_map.get(hkey, {})
        lvls_dict = h_ab_lvl_map.get(hkey, {})
        tot_hero_dmg = max(1, int(dmg_df["dmg"].sum())) if not dmg_df.empty else 1

        ab_rows_map: dict[str, dict[str, Any]] = {}
        if not dmg_df.empty:
            for _, dr in dmg_df.iterrows():
                inf = str(dr["inflictor"])
                if is_noise_ability(inf):
                    continue
                lvl_info = lvls_dict.get(inf)
                if not lvl_info and inf.endswith("_dc"):
                    lvl_info = lvls_dict.get(inf[:-3])
                elif not lvl_info:
                    lvl_info = lvls_dict.get(f"{inf}_dc")
                short_h = hkey.replace("npc_dota_hero_", "")
                is_kit = 1 if (lvl_info is not None or inf.startswith(f"{short_h}_")) else 0
                heal_val = heals_dict.get(inf, 0)
                if heal_val == 0:
                    alt_h = inf[:-3] if inf.endswith("_dc") else f"{inf}_dc"
                    heal_val = heals_dict.get(alt_h, 0)
                ab_rows_map[inf] = {
                    "k": inf,
                    "n": nice_ability_name(inf, hkey, name_by_internal, ability_loc),
                    "dt": str(dr["dtype"]),
                    "dmg_pg": int(round(dr["dmg"] / h_games)),
                    "share": round(100.0 * dr["dmg"] / tot_hero_dmg, 1),
                    "heal_pg": int(round(heal_val / h_games)),
                    "casts_pg": round(casts_dict.get(inf, 0) / h_games, 1),
                    "mean": round(dr["dmg"] / max(1, dr["hits"]), 1),
                    "max": int(dr["max_hit"]),
                    "lvl": lvl_info[0] if lvl_info else None,
                    "r4": lvl_info[1] if lvl_info else None,
                    "kit": is_kit,
                }
        # Also include utility / healing / passive hero kit abilities that deal 0 damage (e.g. Shallow Grave, Press the Attack, Fight Song, Shadow Wave heal)
        for abn, (avg_lvl, avg_r4, ab_g) in lvls_dict.items():
            if abn in ab_rows_map or ab_g < max(1, int(h_games * 0.12)):
                continue
            # Avoid duplicate if non-_dc or _dc variant already in damage map
            alt = abn[:-3] if abn.endswith("_dc") else f"{abn}_dc"
            if alt in ab_rows_map:
                if ab_rows_map[alt]["lvl"] is None:
                    ab_rows_map[alt]["lvl"] = avg_lvl
                    ab_rows_map[alt]["r4"] = avg_r4
                    ab_rows_map[alt]["kit"] = 1
                if ab_rows_map[alt]["heal_pg"] == 0 and heals_dict.get(abn, 0) > 0:
                    ab_rows_map[alt]["heal_pg"] = int(round(heals_dict[abn] / h_games))
                continue
            heal_val = heals_dict.get(abn, 0)
            ab_rows_map[abn] = {
                "k": abn,
                "n": nice_ability_name(abn, hkey, name_by_internal, ability_loc),
                "dt": "utility",
                "dmg_pg": 0,
                "share": 0.0,
                "heal_pg": int(round(heal_val / h_games)),
                "casts_pg": round(casts_dict.get(abn, 0) / h_games, 1),
                "mean": 0.0,
                "max": 0,
                "lvl": avg_lvl,
                "r4": avg_r4,
                "kit": 1,
            }
        # Keep ALL hero kit abilities (never drop Invoker/Kez spells!) + auto_attack + top 4 relic/item damage or heal sources
        ab_list = sorted(
            ab_rows_map.values(),
            key=lambda x: (0 if x["kit"] else 1, -x["dmg_pg"], -x["heal_pg"], -x["casts_pg"]),
        )
        kit_ab = [x for x in ab_list if x["kit"] or x["k"] == "auto_attack"]
        extra_ab = [x for x in ab_list if not x["kit"] and x["k"] != "auto_attack"][:4]
        hero_ab_out = sorted(
            kit_ab + extra_ab,
            key=lambda x: (-x["dmg_pg"], -x["heal_pg"], -x["casts_pg"], -(x["lvl"] or 0)),
        )

        # Include ALL offered options for every non-souvenir Event NPC on Page 2 (never truncate alternatives!)
        ev_rows_out: list[dict[str, Any]] = []
        if not ev.empty:
            for _, r in ev.iterrows():
                ev_rows_out.append(
                    {
                        "npc": str(r["npc_type"]),
                        "n": str(r["choice_label"]),
                        "o": int(r["offers"]),
                        "b": int(r["bought"]),
                        "pr": clean_num(r["buy_rate_pct"], 1),
                        "wr": clean_num(r["win_rate_bought_pct"], 1),
                        "wd": clean_num(r["win_diff_pct"], 1),
                        "wpa": clean_num(r["wpa_eb_pct"], 2),
                        "cost": int(r["avg_cost"]) if pd.notna(r["avg_cost"]) else 0,
                        "rew": int(r["avg_reward"]) if "avg_reward" in r and pd.notna(r["avg_reward"]) else 0,
                    }
                )
            ev_rows_out.sort(key=lambda x: -x["wpa"])

        # Export ALL souvenirs for this hero (searchable & scrollable; includes Legendary & Rare Souvenir Augments)
        sd_sel = sd.sort_values("wpa_eb_pct", ascending=False) if not sd.empty else sd

        # Full simulator hero-level shop card WPA lookup: item_display_name -> [wpa_all, wpa_a1, wpa_a2, wpa_a3]
        sw_hero: dict[str, list[float | None]] = {}
        if not ha.empty:
            ha_cards = ha[ha["offer_kind"] == "shop_item_header"]
            for _, sr in ha_cards.iterrows():
                sw_hero[str(sr["display_name"])] = [clean_num(sr["wpa_eb_pct"], 2), None, None, None]
        if not hact.empty:
            hact_cards = hact[hact["offer_kind"] == "shop_item_header"]
            for _, sr in hact_cards.iterrows():
                dn = str(sr["display_name"])
                act_i = int(sr["act"])
                if 1 <= act_i <= 3:
                    arr = sw_hero.setdefault(dn, [None, None, None, None])
                    arr[act_i] = clean_num(sr["wpa_eb_pct"], 2)

        # Per-hero Souvenir WPA map (for LTO souvenir evaluation in Shop Decision Simulator)
        ssw_hero: dict[str, float] = {}
        for sdf in (sd, dp):
            if not sdf.empty:
                for _, sr in sdf.iterrows():
                    ssw_hero[str(sr["choice_label"])] = clean_num(sr["wpa_eb_pct"], 2)

        ag_lim = 120 if is_core_slice else 60
        hero_details[hkey] = {
            "dp": [
                {
                    "n": str(r["choice_label"]),
                    "o": int(r["offers"]),
                    "b": int(r["bought"]),
                    "pr": clean_num(r["buy_rate_pct"], 1),
                    "wr": clean_num(r["win_rate_bought_pct"], 1),
                    "wd": clean_num(r["win_diff_pct"], 1),
                    "wpa": clean_num(r["wpa_eb_pct"], 2),
                }
                for _, r in dp.iterrows()
            ],
            "sd": [
                {
                    "n": str(r["choice_label"]),
                    "o": int(r["offers"]),
                    "b": int(r["bought"]),
                    "pr": clean_num(r["buy_rate_pct"], 1),
                    "wr": clean_num(r["win_rate_bought_pct"], 1),
                    "wd": clean_num(r["win_diff_pct"], 1),
                    "wpa": clean_num(r["wpa_eb_pct"], 2),
                }
                for _, r in sd_sel.iterrows()
            ],
            "ev": ev_rows_out,
            "ne": h_npc_enc_map.get(hkey, []),
            "ag": [
                {
                    "n": str(r["affix_display_name"] if pd.notna(r["affix_display_name"]) else r["affix_key"]),
                    "o": int(r["offers"]),
                    "br": clean_num(r["buy_rate_pct"], 1),
                    "wr": clean_num(r["win_rate_bought_pct"], 1),
                    "wd": clean_num(r["win_diff_pct"], 1),
                    "wpa": clean_num(r["wpa_eb_pct"], 2),
                }
                for _, r in h_aug.head(ag_lim).iterrows()
            ],
            "ab": hero_ab_out,
            "fm": h_fm_map.get(hkey, []),
            "sw": sw_hero,
            "ssw": ssw_hero,
            "sc": scopes,
            "rd": hero_rnd_rows_map.get(hkey, []),
            "cv": [
                [
                    int(r["round_number"]),
                    clean_num(r["w_nw"], 0),
                    clean_num(r["l_nw"], 0),
                    clean_num(r["w_hp"], 0),
                    clean_num(r["l_hp"], 0),
                    hero_rnd_wl_d_map.get((hkey, int(r["round_number"])), (None, None))[0],
                    hero_rnd_wl_d_map.get((hkey, int(r["round_number"])), (None, None))[1],
                ]
                for _, r in h_cv.iterrows()
            ],
        }

    # Global cards & souvenirs for this difficulty slice
    cards_s = wpa_slice_global[wpa_slice_global["offer_kind"] == "shop_item_header"] if not wpa_slice_global.empty else pd.DataFrame()
    min_trap_offers = max(3, int(n_matches * 0.02))
    traps_s = cards_s[cards_s["offers"] >= min_trap_offers].sort_values("wpa_eb_pct", ascending=True) if not cards_s.empty else pd.DataFrame()
    dp_global_s = npc_slice_global[npc_slice_global["npc_type"] == "DoorPrize"] if not npc_slice_global.empty else pd.DataFrame()

    # Slice-level global WPA maps for Shop Decision Simulator fallback
    sw_global: dict[str, dict[str, float]] = {"cards": {}, "scrolls": {}, "ltos": {}, "comps": {}, "souvs": {}}
    if not wpa_slice_global.empty:
        kind_map = {
            "shop_item_header": "cards",
            "enchantment_scroll": "scrolls",
            "limited_time_offer": "ltos",
            "shop_item_component": "comps",
        }
        for ok, tk in kind_map.items():
            sub_k = wpa_slice_global[wpa_slice_global["offer_kind"] == ok]
            if not sub_k.empty:
                lim_g = 220 if tk == "cards" else (240 if tk == "scrolls" else 140)
                sw_global[tk] = {
                    str(r["display_name"]): clean_num(r["wpa_eb_pct"], 2)
                    for _, r in sub_k.sort_values("offers", ascending=False).head(lim_g).iterrows()
                }
    if not npc_slice_global.empty:
        souv_g = npc_slice_global[npc_slice_global["npc_type"].isin(["SouvenirDealer", "DoorPrize"])]
        for _, sr in souv_g.sort_values("offers", ascending=True).iterrows():
            sw_global["souvs"][str(sr["choice_label"])] = clean_num(sr["wpa_eb_pct"], 2)

    return {
        "kpis": kpis,
        "rnds": rounds_out,
        "ds": death_success,
        "stages": stages_out,
        "sa": abilities_by_room,
        "st": timing_by_room,
        "pc": pc_out,
        "sp": sp_out,
        "md": meta_out,
        "npcs": npc_summary_out,
        "sw_g": sw_global,
        "gtc": pack_shop_list(cards_s, 12),
        "gbc": pack_shop_list(traps_s, 8),
        "gts": [
            {"n": str(r["choice_label"]), "o": int(r["offers"]), "pr": clean_num(r["buy_rate_pct"], 1), "wpa": clean_num(r["wpa_eb_pct"], 2)}
            for _, r in dp_global_s.head(12).iterrows()
        ],
        "heroes": heroes_list,
        "hd": hero_details,
    }


def _register_chunk_views(
    con: Any,
    chunk_dirs: list[Path],
    table_names: Sequence[str],
    mom_items: str,
    mom_mods: str,
    prs_resid_path: Path | None = None,
) -> set[str]:
    registered: set[str] = set()
    for t in table_names:
        fps = [b / f"{t}.parquet" for b in chunk_dirs if (b / f"{t}.parquet").exists()]
        if fps:
            plist = ", ".join(f"'{_sql_esc_path(fp)}'" for fp in fps)
            con.execute(f"CREATE VIEW {t} AS SELECT * FROM read_parquet([{plist}], union_by_name=true);")
            registered.add(t)
    con.execute(f"CREATE VIEW mom_items AS SELECT * FROM read_parquet('{mom_items}');")
    con.execute(f"CREATE VIEW mom_modifiers AS SELECT * FROM read_parquet('{mom_mods}');")
    if prs_resid_path is not None and prs_resid_path.exists():
        con.execute(f"CREATE VIEW prs_resid AS SELECT * FROM read_parquet('{_sql_esc_path(prs_resid_path)}');")
        registered.add("prs_resid")
    return registered


def _collapse_chunks(
    parts: list[pd.DataFrame],
    group_cols: list[str],
    agg_spec: dict[str, str],
) -> pd.DataFrame:
    if not parts:
        return pd.DataFrame()
    df = pd.concat(parts, ignore_index=True)
    if df.empty or len(parts) == 1:
        return df
    return df.groupby(group_cols, dropna=False, sort=False, as_index=False).agg(agg_spec)


def load_stage1_tables(
    data_dir: Path,
    duckdb_tmp_dir: Path,
    batch_chunk_size: int = 15,
    build_num: int | None = None,
) -> dict[str, pd.DataFrame]:
    """Load lightweight Stage-1 tables (matches, players, rounds, prs, totals) in DuckDB batch chunks."""
    import duckdb  # type: ignore[import-not-found]

    batches = sorted(b for b in (data_dir / "parquet").glob("batch_*") if (b / "matches.parquet").exists())
    if not batches:
        raise SystemExit(f"No Parquet batches found under {data_dir / 'parquet'}")

    mom_items = _sql_esc_path(REPO_ROOT / "data" / "mom_items.parquet")
    mom_mods = _sql_esc_path(REPO_ROOT / "data" / "mom_modifiers.parquet")
    stage1_tables = [
        "matches",
        "players",
        "rounds",
        "player_round_states",
        "opendota_players",
        "shop_offers",
        "combat_events",
        "hero_positions",
    ]
    bf_m = f" AND build_num = {int(build_num)}" if build_num is not None else ""
    bf_m_alias = f" AND m.build_num = {int(build_num)}" if build_num is not None else ""
    bf_p_join = f"JOIN matches m USING (match_id) WHERE hero_name IS NOT NULL AND hero_name <> ''{bf_m_alias}" if build_num is not None else "WHERE hero_name IS NOT NULL AND hero_name <> ''"

    queries_s1 = {
        "matches_df": f"""
            SELECT match_id, difficulty, build_num, CASE WHEN radiant_win THEN 1 ELSE 0 END AS radiant_win,
                   max_round, final_room, duration_sec
            FROM matches
            WHERE difficulty IS NOT NULL{bf_m}
        """,
        "players_df": f"""
            SELECT p.match_id, p.slot, p.account_id, p.hero_name, p.final_level, p.cog_upgrade_count,
                   p.event_level, p.hero_badge_xp, p.cog_upgrades_json
            FROM players p
            {bf_p_join}
        """,
        "room_boss_df": """
            SELECT room_name, max(CASE WHEN is_boss_round THEN 1 ELSE 0 END) AS is_boss
            FROM rounds WHERE room_name IS NOT NULL GROUP BY room_name
        """,
        "rounds_df": f"""
            SELECT
                r.match_id,
                m.difficulty,
                r.round_number,
                r.room_name,
                coalesce(r.is_boss_round, false) AS is_boss_round,
                coalesce(r.is_minigame_round, false) AS is_minigame_round
            FROM rounds r
            JOIN matches m USING (match_id)
            WHERE r.round_number >= 1 AND r.room_name IS NOT NULL AND r.room_name <> '' AND m.difficulty IS NOT NULL{bf_m_alias}
        """,
    }

    accum: dict[str, list[pd.DataFrame]] = {k: [] for k in queries_s1}
    accum["prs_df"] = []
    totals_sum = {"raw_shop_offers": 0, "combat_events": 0, "hero_positions": 0}
    tmp_esc = _sql_esc_path(duckdb_tmp_dir)
    t_start = time.perf_counter()

    chunks = [batches[i : i + batch_chunk_size] for i in range(0, len(batches), batch_chunk_size)]
    for c_idx, chunk in enumerate(chunks, 1):
        con = duckdb.connect(":memory:")
        con.execute("SET memory_limit = '10GB';")
        con.execute(f"SET temp_directory = '{tmp_esc}';")
        con.execute("SET preserve_insertion_order = false;")
        reg = _register_chunk_views(con, chunk, stage1_tables, mom_items, mom_mods)

        for tbl, key in (("shop_offers", "raw_shop_offers"), ("combat_events", "combat_events"), ("hero_positions", "hero_positions")):
            if tbl in reg:
                totals_sum[key] += int(con.execute(f"SELECT count(*) FROM {tbl}").fetchone()[0] or 0)

        for qname, qsql in queries_s1.items():
            df_part = con.execute(qsql).df()
            if not df_part.empty:
                accum[qname].append(df_part)

        prs_cols = {
            str(r[0])
            for r in con.execute("SELECT column_name FROM (DESCRIBE player_round_states)").fetchall()
        }
        prs_sql = build_prs_sql(
            use_od=("opendota_players" in reg),
            use_shop_offers=("shop_offers" in reg),
            has_locked_mask_start=("locked_mask_start" in prs_cols),
            include_cv_cols=True,
            include_extra_buy_cols=False,
            include_prev_inv=True,
            build_num=build_num,
        )
        prs_part = con.execute(prs_sql).df()
        if not prs_part.empty:
            accum["prs_df"].append(prs_part)

        con.close()

    print(f"    Stage-1 loaded {len(batches)} batches in {len(chunks)} chunk(s) ({time.perf_counter() - t_start:.1f}s)", flush=True)
    out: dict[str, pd.DataFrame] = {}
    for k, parts in accum.items():
        out[k] = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    out["room_boss_df"] = (
        out["room_boss_df"].groupby("room_name", as_index=False)["is_boss"].max()
        if not out["room_boss_df"].empty
        else pd.DataFrame(columns=["room_name", "is_boss"])
    )
    out["totals_df"] = pd.DataFrame([totals_sum])
    return out


def load_stage2_duckdb_stats(
    data_dir: Path,
    prs_resid_path: Path,
    duckdb_tmp_dir: Path,
    batch_chunk_size: int = 15,
    enforce_affordable: bool = True,
) -> dict[str, pd.DataFrame]:
    """Compute compact difficulty-level additive match-clustered sufficient stats inside DuckDB.

    Keeps peak RAM < 5 GB even at 50k-100k+ matches while producing mathematically exact
    match-clustered sandwich SEs, DerSimonian-Laird EB WPA, component-credited remaining cost
    positivity filtering, item-adjusted augment WPA, and Valve exact scroll costs.
    """
    import duckdb  # type: ignore[import-not-found]

    batches = sorted(b for b in (data_dir / "parquet").glob("batch_*") if (b / "matches.parquet").exists())
    mom_items = _sql_esc_path(REPO_ROOT / "data" / "mom_items.parquet")
    mom_mods = _sql_esc_path(REPO_ROOT / "data" / "mom_modifiers.parquet")
    tmp_esc = _sql_esc_path(duckdb_tmp_dir)
    forced_npcs_sql = ", ".join(f"'{n}'" for n in sorted(FORCED_PICK_NPCS))
    scroll_costs = load_scroll_costs(REPO_ROOT)
    scroll_sql = scroll_cost_sql_expr("s.affix_level", scroll_costs)
    comp_credits_df = build_item_component_credit_df(REPO_ROOT)
    aff_where = "WHERE remaining_cost <= 0 OR coalesce(offer_gold_start, 0) >= remaining_cost" if enforce_affordable else ""

    stage2_tables = [
        "matches",
        "rounds",
        "player_round_states",
        "shop_offers",
        "event_npc_offers",
        "hero_positions",
        "combat_events",
        "round_damage_profiles",
    ]

    # Reusable per-chunk clean shop offers table with exact remaining cost (owned component credit + scroll prices)
    chunk_shop_clean_sql = f"""
        CREATE OR REPLACE TEMP TABLE chunk_shop_clean AS
        WITH raw_s AS (
            SELECT
                s.match_id,
                s.round_number,
                s.slot,
                s.offer_kind,
                s.item_id,
                coalesce(mi.internal_name, s.item_name, 'id_' || s.item_id::VARCHAR) AS item_key,
                coalesce(mi.display_name, s.item_name, 'ID ' || s.item_id::VARCHAR) AS display_name,
                coalesce(mi.category, 'unknown') AS item_category,
                CASE WHEN s.offer_kind = 'enchantment_scroll' THEN {scroll_sql} ELSE coalesce(mi.cost, 0) END AS base_cost,
                coalesce(s.price_discount, 0.0) AS price_discount,
                s.affix_id,
                coalesce(ma.internal_name, CASE WHEN s.affix_id > 0 THEN 'affix_' || s.affix_id::VARCHAR ELSE NULL END) AS affix_key,
                coalesce(ma.display_name, ma.internal_name, CASE WHEN s.affix_id > 0 THEN 'Affix ' || s.affix_id::VARCHAR ELSE NULL END) AS affix_display_name,
                CASE WHEN s.bought THEN 1 ELSE 0 END AS bought,
                pr.difficulty,
                pr.hero_name,
                pr.act,
                pr.radiant_win,
                pr.win_resid,
                pr.offer_gold_start,
                pr.prev_inv_items
            FROM shop_offers s
            INNER JOIN prs_resid pr
              ON s.match_id = pr.match_id AND s.round_number = pr.round_number AND s.slot = pr.slot
            LEFT JOIN mom_items mi ON s.item_id = mi.item_id
            LEFT JOIN mom_items ma ON s.affix_id = ma.item_id
        ),
        comp_cred AS (
            SELECT
                r.match_id,
                r.round_number,
                r.slot,
                r.item_id,
                sum(least(len(list_filter(r.prev_inv_items, lambda x: x = ic.comp_name)), ic.req_qty) * ic.comp_cost)::DOUBLE AS credit
            FROM (
                SELECT DISTINCT match_id, round_number, slot, item_id, prev_inv_items
                FROM raw_s
                WHERE offer_kind IN ('shop_item_header', 'limited_time_offer')
                  AND prev_inv_items IS NOT NULL AND len(prev_inv_items) > 0
            ) r
            JOIN item_comp_credits ic ON r.item_id = ic.item_id
            GROUP BY 1, 2, 3, 4
        ),
        priced AS (
            SELECT
                r.match_id,
                r.round_number,
                r.slot,
                r.offer_kind,
                r.item_key,
                r.display_name,
                r.item_category,
                r.affix_id,
                r.affix_key,
                r.affix_display_name,
                r.bought,
                r.difficulty,
                r.hero_name,
                r.act,
                r.radiant_win,
                r.win_resid,
                r.offer_gold_start,
                round(
                    greatest(0.0, r.base_cost - coalesce(cc.credit, 0.0))
                    * (1.0 - r.price_discount / 100.0),
                    0
                )::DOUBLE AS remaining_cost
            FROM raw_s r
            LEFT JOIN comp_cred cc
              ON r.match_id = cc.match_id AND r.round_number = cc.round_number
             AND r.slot = cc.slot AND r.item_id = cc.item_id
        )
        SELECT * FROM priced
        {aff_where}
    """

    # Exact additive match-clustered sandwich variance SQL block (reused across shop, aug, npc, npc_enc)
    cluster_agg_select = """
            count(*)::DOUBLE AS _n_cl,
            sum(m_n)::DOUBLE AS _n,
            sum(m_nb)::DOUBLE AS _nb,
            sum(m_np)::DOUBLE AS _np,
            sum(m_wb)::DOUBLE AS _wb,
            sum(m_wp)::DOUBLE AS _wp,
            sum(m_rb)::DOUBLE AS _rb,
            sum(m_rp)::DOUBLE AS _rp,
            sum(m_nb * m_nb)::DOUBLE AS _wb2,
            sum(m_np * m_np)::DOUBLE AS _wp2,
            sum(m_rb * m_rb)::DOUBLE AS _rb2,
            sum(m_rp * m_rp)::DOUBLE AS _rp2,
            sum(m_rb * m_nb)::DOUBLE AS _rb_wb,
            sum(m_rp * m_np)::DOUBLE AS _rp_wp,
            sum(m_rb * m_rp)::DOUBLE AS _rb_rp,
            sum(m_rb * m_np)::DOUBLE AS _rb_wp,
            sum(m_rp * m_nb)::DOUBLE AS _rp_wb,
            sum(m_nb * m_np)::DOUBLE AS _wb_wp
    """

    shop_stats_sql = f"""
        WITH sv AS (
            SELECT
                match_id,
                difficulty,
                hero_name,
                round_number,
                act,
                slot,
                offer_kind,
                item_key,
                display_name,
                item_category,
                max(bought)::INT AS bought,
                min(remaining_cost)::DOUBLE AS remaining_cost,
                first(radiant_win) AS radiant_win,
                first(win_resid) AS win_resid
            FROM chunk_shop_clean
            GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10
        ),
        by_match AS (
            SELECT
                match_id,
                difficulty,
                hero_name,
                round_number,
                act,
                offer_kind,
                item_key,
                display_name,
                item_category,
                count(*)::DOUBLE AS m_n,
                sum(bought)::DOUBLE AS m_nb,
                sum(1 - bought)::DOUBLE AS m_np,
                sum(CASE WHEN bought = 1 THEN radiant_win ELSE 0 END)::DOUBLE AS m_wb,
                sum(CASE WHEN bought = 0 THEN radiant_win ELSE 0 END)::DOUBLE AS m_wp,
                sum(CASE WHEN bought = 1 THEN win_resid ELSE 0.0 END)::DOUBLE AS m_rb,
                sum(CASE WHEN bought = 0 THEN win_resid ELSE 0.0 END)::DOUBLE AS m_rp,
                sum(coalesce(remaining_cost, 0.0))::DOUBLE AS m_cost
            FROM sv
            GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9
        )
        SELECT
            difficulty,
            hero_name,
            round_number,
            act,
            offer_kind,
            item_key,
            display_name,
            item_category,
            {cluster_agg_select},
            sum(m_cost)::DOUBLE AS _cost
        FROM by_match
        GROUP BY 1, 2, 3, 4, 5, 6, 7, 8
    """

    aug_stats_sql = f"""
        WITH aug AS (
            SELECT
                match_id,
                difficulty,
                hero_name,
                round_number,
                slot,
                offer_kind,
                item_key,
                affix_key,
                affix_display_name,
                max(bought)::INT AS bought,
                first(radiant_win) AS radiant_win,
                first(win_resid) AS win_resid
            FROM chunk_shop_clean
            WHERE affix_id > 0
            GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9
        ),
        by_match AS (
            SELECT
                match_id,
                difficulty,
                hero_name,
                offer_kind,
                item_key,
                affix_key,
                affix_display_name,
                count(*)::DOUBLE AS m_n,
                sum(bought)::DOUBLE AS m_nb,
                sum(1 - bought)::DOUBLE AS m_np,
                sum(CASE WHEN bought = 1 THEN radiant_win ELSE 0 END)::DOUBLE AS m_wb,
                sum(CASE WHEN bought = 0 THEN radiant_win ELSE 0 END)::DOUBLE AS m_wp,
                sum(CASE WHEN bought = 1 THEN win_resid ELSE 0.0 END)::DOUBLE AS m_rb,
                sum(CASE WHEN bought = 0 THEN win_resid ELSE 0.0 END)::DOUBLE AS m_rp
            FROM aug
            GROUP BY 1, 2, 3, 4, 5, 6, 7
        )
        SELECT
            difficulty,
            hero_name,
            offer_kind,
            item_key,
            affix_key,
            affix_display_name,
            {cluster_agg_select}
        FROM by_match
        GROUP BY 1, 2, 3, 4, 5, 6
    """

    npc_stats_sql = f"""
        WITH enc_flags AS (
            SELECT
                match_id,
                round_number,
                slot,
                npc_handle,
                npc_type,
                max(CASE WHEN NOT is_dismiss AND picked THEN 1 ELSE 0 END)::INT AS enc_took_any
            FROM event_npc_offers
            GROUP BY 1, 2, 3, 4, 5
        ),
        opts AS (
            SELECT
                e.match_id,
                e.round_number,
                e.slot,
                e.npc_type,
                CASE
                    WHEN e.npc_type = 'EggKeeper' AND e.option_name = 'turn_in_egg' AND e.gold_reward >= 1000 THEN 'turn_in_egg_1000'
                    WHEN e.npc_type = 'EggKeeper' AND e.option_name = 'turn_in_egg' THEN 'turn_in_egg_500'
                    WHEN e.npc_type = 'EggKeeper' THEN e.option_name
                    WHEN e.npc_type = 'AugmentSmith' THEN e.option_name
                    WHEN e.npc_type = 'SouvenirDealer' AND e.option_name = 'souvenir_augment' AND e.option_desc LIKE '%_rare' THEN 'souvenir_augment_rare'
                    WHEN e.npc_type = 'SouvenirDealer' AND e.option_name = 'souvenir_augment' THEN 'souvenir_augment_legendary'
                    WHEN e.npc_type = 'Rubick' AND e.option_name = 'give_item' THEN 'give_item'
                    WHEN e.option_name = 'gold' THEN 'gold'
                    ELSE coalesce(mi.internal_name, e.option_name, e.option_desc)
                END AS choice_key,
                CASE
                    WHEN e.npc_type = 'EggKeeper' AND e.option_name = 'take_egg' THEN 'Take the Egg (+500g Quest)'
                    WHEN e.npc_type = 'EggKeeper' AND e.option_name = 'double_or_nothing' THEN 'Double or Nothing (+1000g)'
                    WHEN e.npc_type = 'EggKeeper' AND e.option_name = 'turn_in_egg' AND e.gold_reward >= 1000 THEN 'Turn In Egg (+1000g DoN)'
                    WHEN e.npc_type = 'EggKeeper' AND e.option_name = 'turn_in_egg' THEN 'Turn In Egg (+500g)'
                    WHEN e.npc_type = 'AugmentSmith' AND e.option_name = 'fill' THEN 'Fill Augment Slots'
                    WHEN e.npc_type = 'AugmentSmith' AND e.option_name = 'collect' THEN 'Collect Augmented Item'
                    WHEN e.npc_type = 'SouvenirDealer' AND e.option_name = 'souvenir_augment' AND e.option_desc LIKE '%_rare' THEN 'Rare Souvenir Augment'
                    WHEN e.npc_type = 'SouvenirDealer' AND e.option_name = 'souvenir_augment' THEN 'Legendary Souvenir Augment'
                    WHEN e.npc_type = 'OgreMagi' AND e.option_name = 'random_gold' THEN 'Gamble Gold (100–1000g)'
                    WHEN e.npc_type = 'OgreMagi' AND e.option_name = 'gain' THEN 'Safe Gold (+300g)'
                    WHEN e.npc_type = 'LifeBroker' AND e.option_name = 'trade_gold' THEN 'Trade Life for Gold (+800g)'
                    WHEN e.npc_type = 'LifeBroker' AND e.option_name = 'trade_shop_discount' THEN 'Hexed Bargain (-10% Shop)'
                    WHEN e.npc_type = 'ScrollDealer' AND e.option_name = 'buy_cleanse_tool' THEN '2 Augment Cleansers'
                    WHEN e.npc_type = 'ScrollDealer' AND e.option_name = 'random_affix' THEN 'Random Augment'
                    WHEN e.npc_type = 'Doozy' AND e.option_name = 'item_extra_charge' THEN '+1 Item Charge'
                    WHEN e.npc_type = 'Ditto' AND e.option_name = 'duplicate' THEN 'Duplicate Augment'
                    WHEN e.npc_type = 'AugmentTuner' AND e.option_name = 'reroll' THEN 'Tune Augments'
                    WHEN e.npc_type = 'Scrappy' AND e.option_name = 'scrap' THEN 'Scrap Item (Extract Augments)'
                    WHEN e.npc_type = 'Rubick' AND e.option_name = 'give_item' THEN 'Trade Item to Rubick'
                    WHEN e.option_name = 'gold' THEN 'Take Gold (+250–750g)'
                    ELSE coalesce(
                        mi.display_name,
                        CASE WHEN e.option_name <> '' THEN replace(e.option_name, '_', ' ')
                             ELSE replace(replace(e.option_desc, '#DOTA_Tooltip_Ability_item_dark_carnival_relic_', ''), '_', ' ') END
                    )
                END AS choice_label,
                coalesce(e.gold_cost, 0.0)::DOUBLE AS effective_cost,
                coalesce(e.gold_reward, 0.0)::DOUBLE AS gold_reward,
                CASE WHEN e.picked THEN 1 ELSE 0 END AS bought
            FROM event_npc_offers e
            JOIN enc_flags ef
              ON e.match_id = ef.match_id
             AND e.round_number = ef.round_number
             AND e.slot = ef.slot
             AND e.npc_handle = ef.npc_handle
             AND e.npc_type = ef.npc_type
            LEFT JOIN mom_items mi ON e.ability_id = mi.item_id
            WHERE NOT e.is_dismiss
              AND NOT (e.npc_type IN ({forced_npcs_sql}) AND ef.enc_took_any = 0)
        ),
        by_match AS (
            SELECT
                o.match_id,
                pr.difficulty,
                pr.hero_name,
                o.npc_type,
                o.choice_key,
                o.choice_label,
                count(*)::DOUBLE AS m_n,
                sum(o.bought)::DOUBLE AS m_nb,
                sum(1 - o.bought)::DOUBLE AS m_np,
                sum(CASE WHEN o.bought = 1 THEN pr.radiant_win ELSE 0 END)::DOUBLE AS m_wb,
                sum(CASE WHEN o.bought = 0 THEN pr.radiant_win ELSE 0 END)::DOUBLE AS m_wp,
                sum(CASE WHEN o.bought = 1 THEN pr.win_resid ELSE 0.0 END)::DOUBLE AS m_rb,
                sum(CASE WHEN o.bought = 0 THEN pr.win_resid ELSE 0.0 END)::DOUBLE AS m_rp,
                sum(o.effective_cost)::DOUBLE AS m_cost,
                sum(o.gold_reward)::DOUBLE AS m_reward
            FROM opts o
            INNER JOIN prs_resid pr
              ON o.match_id = pr.match_id AND o.round_number = pr.round_number AND o.slot = pr.slot
            GROUP BY 1, 2, 3, 4, 5, 6
        )
        SELECT
            difficulty,
            hero_name,
            npc_type,
            choice_key,
            choice_label,
            {cluster_agg_select},
            sum(m_cost)::DOUBLE AS _cost,
            sum(m_reward)::DOUBLE AS _reward
        FROM by_match
        GROUP BY 1, 2, 3, 4, 5
    """

    npc_enc_stats_sql = f"""
        WITH enc AS (
            SELECT
                e.match_id,
                e.round_number,
                e.slot,
                e.npc_type,
                max(CASE WHEN e.is_optional_objective_reward THEN 1 ELSE 0 END)::INT AS is_opt_obj,
                max(CASE WHEN NOT e.is_dismiss AND e.picked THEN 1 ELSE 0 END)::INT AS took_any
            FROM event_npc_offers e
            WHERE NOT (e.npc_type = 'AugmentSmith' AND e.option_name = 'collect')
            GROUP BY 1, 2, 3, 4
            HAVING count(*) FILTER (WHERE NOT e.is_dismiss) > 0
        ),
        by_match AS (
            SELECT
                enc.match_id,
                pr.difficulty,
                pr.hero_name,
                enc.npc_type,
                count(*)::DOUBLE AS m_n,
                sum(enc.took_any)::DOUBLE AS m_nb,
                sum(1 - enc.took_any)::DOUBLE AS m_np,
                sum(CASE WHEN enc.took_any = 1 THEN pr.radiant_win ELSE 0 END)::DOUBLE AS m_wb,
                sum(CASE WHEN enc.took_any = 0 THEN pr.radiant_win ELSE 0 END)::DOUBLE AS m_wp,
                sum(CASE WHEN enc.took_any = 1 THEN pr.win_resid ELSE 0.0 END)::DOUBLE AS m_rb,
                sum(CASE WHEN enc.took_any = 0 THEN pr.win_resid ELSE 0.0 END)::DOUBLE AS m_rp,
                min(enc.round_number)::INT AS min_r,
                max(enc.round_number)::INT AS max_r,
                max(enc.is_opt_obj)::INT AS opt_obj
            FROM enc
            INNER JOIN prs_resid pr
              ON enc.match_id = pr.match_id AND enc.round_number = pr.round_number AND enc.slot = pr.slot
            GROUP BY 1, 2, 3, 4
        )
        SELECT
            difficulty,
            hero_name,
            npc_type,
            {cluster_agg_select},
            min(min_r)::INT AS min_r,
            max(max_r)::INT AS max_r,
            max(opt_obj)::INT AS opt_obj
        FROM by_match
        GROUP BY 1, 2, 3
    """

    rdp_stage_sql = """
        SELECT
            m.difficulty,
            rdp.room_name,
            count(DISTINCT rdp.match_id)::BIGINT AS games,
            sum(rdp.total_dmg)::BIGINT AS total_dmg,
            sum(CASE WHEN rdp.damage_type = 'physical' THEN rdp.total_dmg ELSE 0 END)::BIGINT AS dmg_phys,
            sum(CASE WHEN rdp.damage_type = 'magical' THEN rdp.total_dmg ELSE 0 END)::BIGINT AS dmg_mag,
            sum(CASE WHEN rdp.damage_type = 'pure' THEN rdp.total_dmg ELSE 0 END)::BIGINT AS dmg_pure,
            sum(rdp.hits)::BIGINT AS hits,
            max(rdp.max_hit)::INT AS max_hit,
            sum(rdp.hits_lt50)::BIGINT AS lt50,
            sum(rdp.hits_50_250)::BIGINT AS m250,
            sum(rdp.hits_250_750)::BIGINT AS b750,
            sum(rdp.hits_ge750)::BIGINT AS nuke
        FROM round_damage_profiles rdp
        JOIN matches m USING (match_id)
        WHERE rdp.round_number >= 1 AND rdp.room_name IS NOT NULL AND rdp.room_name <> ''
          AND rdp.target_is_hero = true AND rdp.attacker_is_hero = false
        GROUP BY 1, 2
    """

    rdp_ab_sql = """
        SELECT
            m.difficulty,
            rdp.room_name,
            rdp.attacker,
            rdp.inflictor,
            rdp.damage_type,
            sum(rdp.hits)::BIGINT AS hits,
            sum(rdp.total_dmg)::BIGINT AS dmg,
            max(rdp.max_hit)::INT AS max,
            sum(rdp.hits_lt50)::BIGINT AS lt50,
            sum(rdp.hits_50_250)::BIGINT AS m250,
            sum(rdp.hits_250_750)::BIGINT AS b750,
            sum(rdp.hits_ge750)::BIGINT AS nuke
        FROM round_damage_profiles rdp
        JOIN matches m USING (match_id)
        WHERE rdp.round_number >= 1 AND rdp.room_name IS NOT NULL AND rdp.room_name <> ''
          AND rdp.target_is_hero = true AND rdp.attacker_is_hero = false
        GROUP BY 1, 2, 3, 4, 5
    """

    rdp_timing_sql = """
        SELECT
            m.difficulty,
            rdp.room_name,
            rdp.sec_bucket_30s,
            sum(CASE WHEN rdp.target_is_hero AND NOT rdp.attacker_is_hero THEN rdp.total_dmg ELSE 0 END)::BIGINT AS taken,
            sum(CASE WHEN rdp.attacker_is_hero AND NOT rdp.target_is_hero THEN rdp.total_dmg ELSE 0 END)::BIGINT AS dealt,
            count(DISTINCT rdp.match_id)::BIGINT AS games
        FROM round_damage_profiles rdp
        JOIN matches m USING (match_id)
        WHERE rdp.round_number >= 1 AND rdp.room_name IS NOT NULL AND rdp.room_name <> ''
          AND rdp.sec_bucket_30s <= 330
        GROUP BY 1, 2, 3
    """

    rdp_hero_ab_sql = """
        SELECT
            m.difficulty,
            rdp.attacker,
            rdp.inflictor,
            rdp.damage_type,
            sum(rdp.total_dmg)::BIGINT AS dmg,
            sum(rdp.hits)::BIGINT AS hits,
            max(rdp.max_hit)::INT AS max_hit
        FROM round_damage_profiles rdp
        JOIN matches m USING (match_id)
        WHERE rdp.round_number >= 1 AND rdp.room_name IS NOT NULL AND rdp.room_name <> ''
          AND rdp.attacker_is_hero = true AND rdp.target_is_hero = false
        GROUP BY 1, 2, 3, 4
    """

    chunk_deaths_sql = """
        CREATE TEMP TABLE _chunk_deaths AS
        SELECT
            c.match_id,
            m.difficulty,
            CASE WHEN m.radiant_win THEN 1 ELSE 0 END AS radiant_win,
            c.round_number,
            c.room_name,
            c.game_state,
            CAST(floor(greatest(0.0, coalesce(c.time_in_round_sec, 0.0)) / 30.0) * 30 AS INT) AS sec_bucket_30s,
            c.target AS hero_name,
            c.attacker,
            c.inflictor,
            count(*)::INT AS deaths,
            round(sum(coalesce(c.time_in_round_sec, 0.0)), 1)::DOUBLE AS sum_sec
        FROM combat_events c
        JOIN matches m USING (match_id)
        WHERE c.event_type = 'death'
          AND c.target_is_hero = true
          AND NOT coalesce(c.target_is_illusion, false)
          AND c.round_number >= 1
          AND m.difficulty IS NOT NULL
        GROUP BY ALL
    """

    deaths_match_sql = """
        SELECT
            match_id,
            difficulty,
            sum(deaths)::INT AS tot_d,
            sum(CASE WHEN round_number <= 4 THEN deaths ELSE 0 END)::INT AS d_r4,
            sum(CASE WHEN round_number <= 9 THEN deaths ELSE 0 END)::INT AS d_r9,
            sum(CASE WHEN round_number <= 13 THEN deaths ELSE 0 END)::INT AS d_r13,
            sum(CASE WHEN game_state = 4 AND round_number <= 13 THEN deaths ELSE 0 END)::INT AS d_rosh13
        FROM _chunk_deaths
        GROUP BY 1, 2
    """

    deaths_room_sql = """
        SELECT difficulty, room_name, game_state, sec_bucket_30s,
               sum(deaths)::BIGINT AS deaths, sum(sum_sec)::DOUBLE AS sum_sec
        FROM _chunk_deaths
        GROUP BY 1, 2, 3, 4
    """

    deaths_room_ab_sql = """
        SELECT difficulty, room_name, attacker, inflictor, sum(deaths)::BIGINT AS deaths
        FROM _chunk_deaths
        GROUP BY 1, 2, 3, 4
    """

    deaths_rnd_sql = """
        SELECT difficulty, round_number, room_name, game_state, sec_bucket_30s, radiant_win,
               sum(deaths)::BIGINT AS deaths, sum(sum_sec)::DOUBLE AS sum_sec
        FROM _chunk_deaths
        GROUP BY 1, 2, 3, 4, 5, 6
    """

    deaths_hero_sql = """
        SELECT difficulty, hero_name, round_number, radiant_win, game_state,
               sum(deaths)::BIGINT AS deaths, sum(sum_sec)::DOUBLE AS sum_sec
        FROM _chunk_deaths
        GROUP BY 1, 2, 3, 4, 5
    """

    hr_dmg_hero_sql = """
        WITH dmg_taken AS (
            SELECT m.difficulty, c.round_number, c.target AS hero_name, sum(c.value)::BIGINT AS taken
            FROM combat_events c JOIN matches m USING (match_id)
            WHERE c.event_type = 'damage' AND c.target_is_hero AND NOT c.attacker_is_hero
              AND NOT coalesce(c.target_is_illusion, false) AND c.round_number >= 1 AND m.difficulty IS NOT NULL
            GROUP BY 1, 2, 3
        ),
        dmg_dealt AS (
            SELECT m.difficulty, c.round_number, c.attacker AS hero_name, sum(c.value)::BIGINT AS dealt
            FROM combat_events c JOIN matches m USING (match_id)
            WHERE c.event_type = 'damage' AND c.attacker_is_hero AND NOT c.target_is_hero
              AND c.round_number >= 1 AND m.difficulty IS NOT NULL
            GROUP BY 1, 2, 3
        )
        SELECT
            coalesce(t.difficulty, d.difficulty) AS difficulty,
            coalesce(t.round_number, d.round_number) AS round_number,
            coalesce(t.hero_name, d.hero_name) AS hero_name,
            coalesce(t.taken, 0)::BIGINT AS taken,
            coalesce(d.dealt, 0)::BIGINT AS dealt
        FROM dmg_taken t
        FULL OUTER JOIN dmg_dealt d
          ON t.difficulty = d.difficulty AND t.round_number = d.round_number AND t.hero_name = d.hero_name
    """

    hr_dmg_room_sql = """
        WITH mr_taken AS (
            SELECT c.match_id, m.difficulty, c.round_number, sum(c.value)::BIGINT AS taken
            FROM combat_events c JOIN matches m USING (match_id)
            WHERE c.event_type = 'damage' AND c.target_is_hero AND NOT c.attacker_is_hero
              AND NOT coalesce(c.target_is_illusion, false) AND c.round_number >= 1 AND m.difficulty IS NOT NULL
            GROUP BY 1, 2, 3
        )
        SELECT
            mt.difficulty,
            mt.round_number,
            r.room_name,
            sum(mt.taken)::BIGINT AS taken
        FROM mr_taken mt
        INNER JOIN rounds r
          ON mt.match_id = r.match_id AND mt.round_number = r.round_number
        WHERE r.round_number >= 1 AND r.room_name IS NOT NULL AND r.room_name <> ''
        GROUP BY 1, 2, 3
    """

    ab_casts_sql = """
        SELECT m.difficulty, c.attacker, c.inflictor, count(*)::BIGINT AS casts
        FROM combat_events c JOIN matches m USING (match_id)
        WHERE c.event_type = 'ability'
          AND c.attacker_is_hero = true
          AND c.inflictor IS NOT NULL AND c.inflictor <> ''
          AND m.difficulty IS NOT NULL
        GROUP BY 1, 2, 3
    """

    ab_heals_sql = """
        SELECT m.difficulty, c.attacker, c.inflictor, sum(c.value)::BIGINT AS heal
        FROM combat_events c JOIN matches m USING (match_id)
        WHERE c.event_type = 'heal'
          AND c.attacker_is_hero = true
          AND c.inflictor IS NOT NULL AND c.inflictor <> ''
          AND m.difficulty IS NOT NULL
        GROUP BY 1, 2, 3
    """

    chunk_ab_lvls_sql = """
        CREATE TEMP TABLE _chunk_ab_lvls AS
        SELECT
            t.match_id,
            m.difficulty,
            t.slot,
            t.hero_name,
            t.ab.name AS ability_name,
            max(t.ab.level)::INT AS max_lvl,
            min(CASE WHEN t.ab.level >= 3 THEN t.round_number END)::INT AS first_r_lvl3,
            min(CASE WHEN t.ab.level >= 4 THEN t.round_number END)::INT AS first_r_lvl4
        FROM (
            SELECT match_id, slot, hero_name, round_number,
                   unnest(from_json(abilities_after_offer_json, '[{"name":"VARCHAR","level":"INT"}]')) AS ab
            FROM player_round_states
            WHERE abilities_after_offer_json IS NOT NULL AND abilities_after_offer_json LIKE '[%'
        ) t
        JOIN matches m USING (match_id)
        WHERE m.difficulty IS NOT NULL AND t.ab.level > 0
        GROUP BY 1, 2, 3, 4, 5
    """

    ab_lvls_agg_sql = """
        SELECT
            difficulty,
            hero_name,
            ability_name,
            count(*)::BIGINT AS games,
            sum(max_lvl)::DOUBLE AS sum_lvl,
            count(first_r_lvl4)::BIGINT AS cnt_r4,
            sum(coalesce(first_r_lvl4, 0))::DOUBLE AS sum_r4
        FROM _chunk_ab_lvls
        GROUP BY 1, 2, 3
    """

    first_max_cand_sql = """
        SELECT match_id, difficulty, slot, hero_name, ability_name, max_lvl, first_r_lvl3, first_r_lvl4
        FROM _chunk_ab_lvls
        WHERE first_r_lvl4 IS NOT NULL
    """

    phase_sql = """
        SELECT
            m.difficulty,
            c.game_state,
            sum(CASE WHEN c.event_type = 'death' AND c.target_is_hero AND NOT coalesce(c.target_is_illusion, false) THEN 1 ELSE 0 END)::BIGINT AS hero_deaths,
            sum(CASE WHEN c.event_type = 'death' AND NOT c.target_is_hero AND c.attacker_is_hero THEN 1 ELSE 0 END)::BIGINT AS creeps_killed,
            sum(CASE WHEN c.event_type = 'damage' AND c.target_is_hero AND NOT c.attacker_is_hero THEN c.value ELSE 0 END)::BIGINT AS dmg_taken
        FROM combat_events c
        JOIN matches m USING (match_id)
        WHERE c.round_number >= 1 AND c.game_state IN (2, 4)
        GROUP BY 1, 2
    """

    spread_sql = """
        WITH per_tick AS (
            SELECT
                a.match_id,
                a.round_number,
                a.room_name,
                a.game_state,
                a.tick,
                avg(sqrt(pow(a.x - b.x, 2) + pow(a.y - b.y, 2))) AS avg_dist
            FROM hero_positions a
            JOIN hero_positions b
              ON a.match_id = b.match_id
             AND a.round_number = b.round_number
             AND a.tick = b.tick
             AND a.slot >= 0 AND b.slot > a.slot
             AND a.alive AND b.alive
            WHERE a.game_state IN (2, 4) AND a.room_name IS NOT NULL AND a.room_name <> ''
            GROUP BY 1, 2, 3, 4, 5
        ),
        per_match AS (
            SELECT
                pt.match_id,
                m.difficulty,
                CASE WHEN m.radiant_win THEN 1 ELSE 0 END AS radiant_win,
                pt.room_name,
                pt.game_state,
                avg(pt.avg_dist) AS avg_dist
            FROM per_tick pt
            JOIN matches m USING (match_id)
            GROUP BY 1, 2, 3, 4, 5
        )
        SELECT
            difficulty,
            room_name,
            game_state,
            count(DISTINCT match_id)::BIGINT AS games,
            sum(CASE WHEN radiant_win = 1 THEN 1 ELSE 0 END)::BIGINT AS win_cnt,
            sum(CASE WHEN radiant_win = 1 THEN avg_dist ELSE 0.0 END)::DOUBLE AS win_sum,
            sum(CASE WHEN radiant_win = 0 THEN 1 ELSE 0 END)::BIGINT AS loss_cnt,
            sum(CASE WHEN radiant_win = 0 THEN avg_dist ELSE 0.0 END)::DOUBLE AS loss_sum
        FROM per_match
        GROUP BY 1, 2, 3
    """

    keys = [
        "shop_stats_df",
        "aug_stats_df",
        "npc_stats_df",
        "npc_enc_stats_df",
        "rdp_stage_df",
        "rdp_ab_df",
        "rdp_timing_df",
        "rdp_hero_ab_df",
        "deaths_match_df",
        "deaths_room_df",
        "deaths_room_ab_df",
        "deaths_rnd_df",
        "deaths_hero_df",
        "hr_dmg_hero_df",
        "hr_dmg_room_df",
        "ab_casts_df",
        "ab_heals_df",
        "ab_lvls_df",
        "first_max_raw_df",
        "phase_df",
        "spread_df",
    ]
    accum: dict[str, list[pd.DataFrame]] = {k: [] for k in keys}
    chunks = [batches[i : i + batch_chunk_size] for i in range(0, len(batches), batch_chunk_size)]
    t_start = time.perf_counter()

    for c_idx, chunk in enumerate(chunks, 1):
        con = duckdb.connect(":memory:")
        con.execute("SET memory_limit = '10GB';")
        con.execute(f"SET temp_directory = '{tmp_esc}';")
        con.execute("SET preserve_insertion_order = false;")
        reg = _register_chunk_views(con, chunk, stage2_tables, mom_items, mom_mods, prs_resid_path=prs_resid_path)
        con.register("item_comp_credits", comp_credits_df)

        def _run_append(k: str, sql: str) -> None:
            df_p = con.execute(sql).df()
            if not df_p.empty:
                accum[k].append(df_p)

        if "shop_offers" in reg:
            con.execute(chunk_shop_clean_sql)
            _run_append("shop_stats_df", shop_stats_sql)
            _run_append("aug_stats_df", aug_stats_sql)
        if "event_npc_offers" in reg:
            _run_append("npc_stats_df", npc_stats_sql)
            _run_append("npc_enc_stats_df", npc_enc_stats_sql)
        if "round_damage_profiles" in reg:
            _run_append("rdp_stage_df", rdp_stage_sql)
            _run_append("rdp_ab_df", rdp_ab_sql)
            _run_append("rdp_timing_df", rdp_timing_sql)
            _run_append("rdp_hero_ab_df", rdp_hero_ab_sql)
        if "combat_events" in reg:
            con.execute(chunk_deaths_sql)
            _run_append("deaths_match_df", deaths_match_sql)
            _run_append("deaths_room_df", deaths_room_sql)
            _run_append("deaths_room_ab_df", deaths_room_ab_sql)
            _run_append("deaths_rnd_df", deaths_rnd_sql)
            _run_append("deaths_hero_df", deaths_hero_sql)
            _run_append("hr_dmg_hero_df", hr_dmg_hero_sql)
            _run_append("hr_dmg_room_df", hr_dmg_room_sql)
            _run_append("ab_casts_df", ab_casts_sql)
            _run_append("ab_heals_df", ab_heals_sql)
            _run_append("phase_df", phase_sql)
        if "player_round_states" in reg:
            con.execute(chunk_ab_lvls_sql)
            _run_append("ab_lvls_df", ab_lvls_agg_sql)
            fm_cand = con.execute(first_max_cand_sql).df()
            if not fm_cand.empty:
                fm_cand = fm_cand[~fm_cand["ability_name"].astype(str).map(is_noise_ability)].copy()
                if not fm_cand.empty:
                    fm_cand["r3_sort"] = fm_cand["first_r_lvl3"].fillna(99)
                    fm_cand = fm_cand.sort_values(
                        ["match_id", "slot", "first_r_lvl4", "r3_sort", "max_lvl", "ability_name"],
                        ascending=[True, True, True, True, False, True],
                    )
                    accum["first_max_raw_df"].append(
                        fm_cand.drop_duplicates(subset=["match_id", "slot"], keep="first")[
                            ["match_id", "difficulty", "slot", "hero_name", "ability_name"]
                        ]
                    )
        if "hero_positions" in reg:
            _run_append("spread_df", spread_sql)

        con.close()
        print(
            f"    Stage-2 aggregated chunk {c_idx}/{len(chunks)} ({min(c_idx * batch_chunk_size, len(batches))}/{len(batches)} batches, {time.perf_counter() - t_start:.1f}s)...",
            flush=True,
        )

    wpa_sums = {
        "_n_cl": "sum", "_n": "sum", "_nb": "sum", "_np": "sum", "_wb": "sum", "_wp": "sum",
        "_rb": "sum", "_rp": "sum", "_wb2": "sum", "_wp2": "sum", "_rb2": "sum", "_rp2": "sum",
        "_rb_wb": "sum", "_rp_wp": "sum", "_rb_rp": "sum", "_rb_wp": "sum", "_rp_wb": "sum", "_wb_wp": "sum",
    }
    out: dict[str, pd.DataFrame] = {
        "shop_stats_df": _collapse_chunks(
            accum["shop_stats_df"],
            ["difficulty", "hero_name", "round_number", "act", "offer_kind", "item_key", "display_name", "item_category"],
            {**wpa_sums, "_cost": "sum"},
        ),
        "aug_stats_df": _collapse_chunks(
            accum["aug_stats_df"],
            ["difficulty", "hero_name", "offer_kind", "item_key", "affix_key", "affix_display_name"],
            wpa_sums,
        ),
        "npc_stats_df": _collapse_chunks(
            accum["npc_stats_df"],
            ["difficulty", "hero_name", "npc_type", "choice_key", "choice_label"],
            {**wpa_sums, "_cost": "sum", "_reward": "sum"},
        ),
        "npc_enc_stats_df": _collapse_chunks(
            accum["npc_enc_stats_df"],
            ["difficulty", "hero_name", "npc_type"],
            {**wpa_sums, "min_r": "min", "max_r": "max", "opt_obj": "max"},
        ),
        "rdp_stage_df": _collapse_chunks(
            accum["rdp_stage_df"],
            ["difficulty", "room_name"],
            {
                "games": "sum",
                "total_dmg": "sum",
                "dmg_phys": "sum",
                "dmg_mag": "sum",
                "dmg_pure": "sum",
                "hits": "sum",
                "max_hit": "max",
                "lt50": "sum",
                "m250": "sum",
                "b750": "sum",
                "nuke": "sum",
            },
        ),
        "rdp_ab_df": _collapse_chunks(
            accum["rdp_ab_df"],
            ["difficulty", "room_name", "attacker", "inflictor", "damage_type"],
            {"hits": "sum", "dmg": "sum", "max": "max", "lt50": "sum", "m250": "sum", "b750": "sum", "nuke": "sum"},
        ),
        "rdp_timing_df": _collapse_chunks(
            accum["rdp_timing_df"],
            ["difficulty", "room_name", "sec_bucket_30s"],
            {"taken": "sum", "dealt": "sum", "games": "sum"},
        ),
        "rdp_hero_ab_df": _collapse_chunks(
            accum["rdp_hero_ab_df"],
            ["difficulty", "attacker", "inflictor", "damage_type"],
            {"dmg": "sum", "hits": "sum", "max_hit": "max"},
        ),
        "deaths_match_df": pd.concat(accum["deaths_match_df"], ignore_index=True) if accum["deaths_match_df"] else pd.DataFrame(),
        "deaths_room_df": _collapse_chunks(
            accum["deaths_room_df"],
            ["difficulty", "room_name", "game_state", "sec_bucket_30s"],
            {"deaths": "sum", "sum_sec": "sum"},
        ),
        "deaths_room_ab_df": _collapse_chunks(
            accum["deaths_room_ab_df"],
            ["difficulty", "room_name", "attacker", "inflictor"],
            {"deaths": "sum"},
        ),
        "deaths_rnd_df": _collapse_chunks(
            accum["deaths_rnd_df"],
            ["difficulty", "round_number", "room_name", "game_state", "sec_bucket_30s", "radiant_win"],
            {"deaths": "sum", "sum_sec": "sum"},
        ),
        "deaths_hero_df": _collapse_chunks(
            accum["deaths_hero_df"],
            ["difficulty", "hero_name", "round_number", "radiant_win", "game_state"],
            {"deaths": "sum", "sum_sec": "sum"},
        ),
        "hr_dmg_hero_df": _collapse_chunks(
            accum["hr_dmg_hero_df"],
            ["difficulty", "round_number", "hero_name"],
            {"taken": "sum", "dealt": "sum"},
        ),
        "hr_dmg_room_df": _collapse_chunks(
            accum["hr_dmg_room_df"],
            ["difficulty", "round_number", "room_name"],
            {"taken": "sum"},
        ),
        "ab_casts_df": _collapse_chunks(
            accum["ab_casts_df"],
            ["difficulty", "attacker", "inflictor"],
            {"casts": "sum"},
        ),
        "ab_heals_df": _collapse_chunks(
            accum["ab_heals_df"],
            ["difficulty", "attacker", "inflictor"],
            {"heal": "sum"},
        ),
        "ab_lvls_df": _collapse_chunks(
            accum["ab_lvls_df"],
            ["difficulty", "hero_name", "ability_name"],
            {"games": "sum", "sum_lvl": "sum", "cnt_r4": "sum", "sum_r4": "sum"},
        ),
        "first_max_raw_df": pd.concat(accum["first_max_raw_df"], ignore_index=True) if accum["first_max_raw_df"] else pd.DataFrame(),
        "phase_df": _collapse_chunks(
            accum["phase_df"],
            ["difficulty", "game_state"],
            {"hero_deaths": "sum", "creeps_killed": "sum", "dmg_taken": "sum"},
        ),
        "spread_df": _collapse_chunks(
            accum["spread_df"],
            ["difficulty", "room_name", "game_state"],
            {"games": "sum", "win_cnt": "sum", "win_sum": "sum", "loss_cnt": "sum", "loss_sum": "sum"},
        ),
    }
    return out


def _build_meta_and_cv_stats(prs_df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Pre-aggregate match-clustered meta-decision WPA stats & power-curve stats from prs_df."""
    meta_parts: list[pd.DataFrame] = []
    meta_prs = prs_df[
        prs_df["has_shop_offer"].fillna(False).astype(bool)
        & (~prs_df["is_minigame_round"].fillna(False).astype(bool))
        & prs_df["win_resid"].notna()
    ]
    if not meta_prs.empty:
        win = meta_prs["radiant_win"].to_numpy(dtype=np.float64)
        res = meta_prs["win_resid"].to_numpy(dtype=np.float64)
        base_cols = meta_prs[["match_id", "difficulty", "act"]].copy()
        flag_arrays = {
            "rerolled": (meta_prs["rerolls_in_offer"].fillna(0).to_numpy() > 0).astype(np.float64),
            "pinned_any_in_offer": meta_prs["pinned_any_in_offer"].fillna(False).astype(bool).to_numpy(dtype=np.float64),
            "life_bought": meta_prs["life_bought"].fillna(False).astype(bool).to_numpy(dtype=np.float64),
        }
        for dec_col, b in flag_arrays.items():
            p = 1.0 - b
            w = base_cols.copy()
            w["_n"] = 1.0
            w["_nb"] = b
            w["_np"] = p
            w["_wb"] = win * b
            w["_wp"] = win * p
            w["_rb"] = res * b
            w["_rp"] = res * p
            mg = w.groupby(["match_id", "difficulty", "act"], dropna=False, sort=False, as_index=False).sum()
            mg["_n_cl"] = 1.0
            mg["_wb2"] = mg["_nb"] ** 2
            mg["_wp2"] = mg["_np"] ** 2
            mg["_rb2"] = mg["_rb"] ** 2
            mg["_rp2"] = mg["_rp"] ** 2
            mg["_rb_wb"] = mg["_rb"] * mg["_nb"]
            mg["_rp_wp"] = mg["_rp"] * mg["_np"]
            mg["_rb_rp"] = mg["_rb"] * mg["_rp"]
            mg["_rb_wp"] = mg["_rb"] * mg["_np"]
            mg["_rp_wb"] = mg["_rp"] * mg["_nb"]
            mg["_wb_wp"] = mg["_nb"] * mg["_np"]
            sum_c = [c for c in mg.columns if c.startswith("_")]
            g = mg.groupby(["difficulty", "act"], dropna=False, sort=False, as_index=False)[sum_c].sum()
            g["decision"] = dec_col
            meta_parts.append(g)
    meta_stats_df = pd.concat(meta_parts, ignore_index=True) if meta_parts else pd.DataFrame()

    cv_prs = prs_df[prs_df["round_number"].between(1, 15)]
    if not cv_prs.empty:
        win_mask = cv_prs["radiant_win"].to_numpy() == 1
        loss_mask = cv_prs["radiant_win"].to_numpy() == 0
        nw = cv_prs["offer_nw_end"].to_numpy(dtype=np.float64)
        hp = cv_prs["max_hp_start"].to_numpy(dtype=np.float64)
        nw_ok = ~np.isnan(nw)
        hp_ok = ~np.isnan(hp)
        cv_w = cv_prs[["difficulty", "hero_name", "round_number"]].copy()
        cv_w["w_nw_cnt"] = (win_mask & nw_ok).astype(np.int64)
        cv_w["w_nw_sum"] = np.where(win_mask & nw_ok, nw, 0.0)
        cv_w["l_nw_cnt"] = (loss_mask & nw_ok).astype(np.int64)
        cv_w["l_nw_sum"] = np.where(loss_mask & nw_ok, nw, 0.0)
        cv_w["w_hp_cnt"] = (win_mask & hp_ok).astype(np.int64)
        cv_w["w_hp_sum"] = np.where(win_mask & hp_ok, hp, 0.0)
        cv_w["l_hp_cnt"] = (loss_mask & hp_ok).astype(np.int64)
        cv_w["l_hp_sum"] = np.where(loss_mask & hp_ok, hp, 0.0)
        cv_stats_df = cv_w.groupby(["difficulty", "hero_name", "round_number"], dropna=False, sort=False, as_index=False).sum()
    else:
        cv_stats_df = pd.DataFrame()

    return meta_stats_df, cv_stats_df


def build_difficulty_filter_defs(
    matches_df: pd.DataFrame,
    diff_counts: pd.DataFrame,
    *,
    granular_diffs: bool = False,
    min_diff_games: int = 25,
) -> list[tuple[str, str, Any]]:
    """Build compact, meaningful difficulty tiers (default 10 tiers instead of 39 fragmented endless slices).

    Default tiers: `all`, `1`, `2`, `3`, `4`, `5`, `6-7`, `8-10`, `11+`, `5+`.
    Pass `granular_diffs=True` for per-ascension individual slices (`>= min_diff_games`).
    """
    filter_defs: list[tuple[str, str, Any]] = [("all", "All", None)]
    if granular_diffs:
        indiv_diffs = [int(r["difficulty"]) for _, r in diff_counts.iterrows() if int(r["games"]) >= min_diff_games]
        max_indiv = max(indiv_diffs) if indiv_diffs else 6
        for dval in indiv_diffs:
            filter_defs.append((str(dval), f"Diff {dval}", ("eq", dval)))
        if int((matches_df["difficulty"] > max_indiv).sum()) > 0:
            filter_defs.append((f"{max_indiv + 1}+", f"{max_indiv + 1}+", ("gt", max_indiv)))
        filter_defs.append(("5+", "5+", ("gte", 5)))
        return filter_defs

    for dval in (1, 2, 3, 4, 5):
        if int((matches_df["difficulty"] == dval).sum()) >= 5:
            filter_defs.append((str(dval), f"Diff {dval}", ("eq", dval)))
    if int(matches_df["difficulty"].between(6, 7).sum()) >= 5:
        filter_defs.append(("6-7", "Diff 6–7", ("range", (6, 7))))
    if int(matches_df["difficulty"].between(8, 10).sum()) >= 5:
        filter_defs.append(("8-10", "Diff 8–10", ("range", (8, 10))))
    if int((matches_df["difficulty"] >= 11).sum()) >= 5:
        filter_defs.append(("11+", "Diff 11+", ("gte", 11)))
    if int((matches_df["difficulty"] >= 5).sum()) >= 5:
        filter_defs.append(("5+", "5+", ("gte", 5)))
    return filter_defs


def main() -> None:
    t0 = time.perf_counter()
    parser = argparse.ArgumentParser(description="Export difficulty-filtered Midway of Madness dashboard JSON.")
    parser.add_argument("--data-dir", type=Path, default=Path("output"))
    parser.add_argument("--out", type=Path, default=Path("output/dashboard_data.json"))
    parser.add_argument(
        "--shrink-k",
        type=float,
        default=None,
        help="Optional fixed Empirical-Bayes shrinkage k override (default: data-driven DerSimonian-Laird EB).",
    )
    parser.add_argument(
        "--include-unaffordable",
        action="store_true",
        help="Disable default exact remaining-cost affordability positivity filter.",
    )
    parser.add_argument(
        "--build-num",
        type=int,
        default=None,
        help="Optional Dota 2 patch build_num filter so balance patches never mix silently.",
    )
    parser.add_argument(
        "--model-backend",
        choices=("auto", "gam", "lightgbm"),
        default="auto",
        help="Stage-1 OOF baseline backend (default: auto).",
    )
    parser.add_argument(
        "--granular-diffs",
        action="store_true",
        help="Export individual endless ascension slices instead of compact 10-tier buckets.",
    )
    parser.add_argument(
        "--min-diff-games",
        type=int,
        default=25,
        help="Minimum matches per individual difficulty slice when --granular-diffs is enabled (default: 25).",
    )
    parser.add_argument(
        "--split-slices",
        action="store_true",
        help="Write per-slice JSON files under <out_dir>/slices/<key>.json for lazy-loaded static web hosting.",
    )
    parser.add_argument(
        "--batch-chunk-size",
        type=int,
        default=15,
        help="Number of Parquet batches aggregated per DuckDB streaming chunk (default: 15).",
    )
    args = parser.parse_args()
    enforce_affordable = not args.include_unaffordable

    data_dir = args.data_dir

    export_tmp_dir = Path(tempfile.mkdtemp(prefix="mom_export_tmp_"))
    try:
        print("1/6 Loading lightweight Stage-1 tables through DuckDB...", flush=True)
        s1 = load_stage1_tables(
            data_dir=data_dir,
            duckdb_tmp_dir=export_tmp_dir,
            batch_chunk_size=args.batch_chunk_size,
            build_num=args.build_num,
        )
        matches_df = s1["matches_df"]
        players_df = s1["players_df"]
        totals_df = s1["totals_df"]
        room_boss_df = s1["room_boss_df"]
        rounds_df = s1["rounds_df"]
        prs_df = s1["prs_df"]
        room_is_boss = {str(r["room_name"]): bool(r["is_boss"]) for _, r in room_boss_df.iterrows()}

        # Decode exact 8-track Cog-board blessings once for all players (100% lossless against blessings.vdata)
        blessing_tree = load_blessing_tree(REPO_ROOT)
        all_blessing_heroes = sorted(players_df["hero_name"].dropna().astype(str).unique().tolist())
        if not players_df.empty and "cog_upgrades_json" in players_df.columns:
            b_depths, b_tpts, b_tot, b_exact = decode_player_blessings(players_df["cog_upgrades_json"], blessing_tree)
            players_df = players_df.copy()
            for ti in range(NUM_TRACKS):
                players_df[f"_bd{ti}"] = b_depths[:, ti]
                players_df[f"_btp{ti}"] = b_tpts[:, ti]
            players_df["_bpts"] = b_tot
            blessing_exact_pct = round(100.0 * float(b_exact.mean()), 2)
            od_p = prs_df[["match_id", "slot", "party_size", "rank_tier"]].drop_duplicates(["match_id", "slot"])
            players_df = players_df.merge(od_p, on=["match_id", "slot"], how="left")
            prs_df = prs_df.merge(
                players_df[["match_id", "slot", "_bpts"]].rename(columns={"_bpts": "blessing_points_spent"}),
                on=["match_id", "slot"],
                how="left",
            )
        else:
            blessing_exact_pct = 0.0

        print("2/6 Fitting Match-Grouped OOF Stage-1 Baseline & Global Blessing WPA models...", flush=True)
        p0, baseline_summary = fit_and_score_baseline(prs_df, model_backend=args.model_backend)
        prs_df["win_resid"] = prs_df["radiant_win"].to_numpy(dtype=np.float64) - p0
        baseline_auc = clean_num(baseline_summary.get("auc"), 3)
        del p0

        global_blessing_model = fit_blessing_wpa_model(
            matches_df=matches_df,
            players_df=players_df,
            tree=blessing_tree,
            all_heroes=all_blessing_heroes,
            run_cv=True,
        )
        b_cv = global_blessing_model.get("cv") or {}
        print(
            f"    Shop OOF Baseline [{baseline_summary.get('model_backend')}] AUC={baseline_auc} "
            f"(BSS={baseline_summary.get('brier_skill_score')}, max_cal_err={baseline_summary.get('max_diff_cal_err_pp')}pp, "
            f"R1 AUC={baseline_summary.get('r1_auc')}, excluded_noshop={baseline_summary.get('n_excluded_noshop_rows')}) "
            f"across {len(matches_df)} matches | Blessings decoded={blessing_exact_pct}% | "
            f"Upgrade Grouped-CV AUC={b_cv.get('base_auc')}->{b_cv.get('full_auc')}",
            flush=True,
        )

        # Pre-aggregate match-clustered meta-decisions & power curves and stage compact prs_resid Parquet for DuckDB joins
        meta_stats_df, cv_stats_df = _build_meta_and_cv_stats(prs_df)
        valid_prs = prs_df[prs_df["win_resid"].notna()]
        prs_r1 = (
            valid_prs.sort_values("round_number")
            .drop_duplicates(subset=["match_id", "slot"], keep="first")[["match_id", "slot", "radiant_win", "win_resid"]]
            .copy()
        )
        prs_resid_path = export_tmp_dir / "prs_resid.parquet"
        prs_join_cols = valid_prs[
            ["match_id", "round_number", "slot", "act", "hero_name", "difficulty", "radiant_win", "offer_gold_start", "win_resid"]
        ].copy()
        if "prev_inv_json" in valid_prs.columns:
            inv_cache: dict[str, list[str]] = {}

            def _parse_inv(raw_v: Any) -> list[str]:
                if not isinstance(raw_v, str) or len(raw_v) < 3:
                    return []
                c = inv_cache.get(raw_v)
                if c is None:
                    c = parse_inventory_item_names(raw_v)
                    inv_cache[raw_v] = c
                return c

            prs_join_cols["prev_inv_items"] = [_parse_inv(v) for v in valid_prs["prev_inv_json"].tolist()]
        else:
            prs_join_cols["prev_inv_items"] = [[] for _ in range(len(prs_join_cols))]

        import duckdb  # type: ignore[import-not-found]
        con_res = duckdb.connect(":memory:")
        con_res.register("prs_resid_mem", prs_join_cols)
        con_res.execute(f"COPY prs_resid_mem TO '{_sql_esc_path(prs_resid_path)}' (FORMAT PARQUET, COMPRESSION ZSTD);")
        con_res.close()
        del prs_join_cols, valid_prs, prs_df

        print("3-4/6 Aggregating Shop, Augment, NPC, Stage Damage & Combat stats in DuckDB (low-RAM)...", flush=True)
        s2 = load_stage2_duckdb_stats(
            data_dir=data_dir,
            prs_resid_path=prs_resid_path,
            duckdb_tmp_dir=export_tmp_dir,
            batch_chunk_size=args.batch_chunk_size,
            enforce_affordable=enforce_affordable,
        )
    finally:
        shutil.rmtree(export_tmp_dir, ignore_errors=True)

    shop_stats_df = s2["shop_stats_df"]
    aug_stats_df = s2["aug_stats_df"]
    npc_stats_df = s2["npc_stats_df"]
    npc_enc_stats_df = s2["npc_enc_stats_df"]
    rdp_stage_df = s2["rdp_stage_df"]
    rdp_ab_df = s2["rdp_ab_df"]
    rdp_timing_df = s2["rdp_timing_df"]
    rdp_hero_ab_df = s2["rdp_hero_ab_df"]
    deaths_match_df = s2["deaths_match_df"]
    deaths_room_df = s2["deaths_room_df"]
    deaths_room_ab_df = s2["deaths_room_ab_df"]
    deaths_rnd_df = s2["deaths_rnd_df"]
    deaths_hero_df = s2["deaths_hero_df"]
    hr_dmg_hero_df = s2["hr_dmg_hero_df"]
    hr_dmg_room_df = s2["hr_dmg_room_df"]
    ab_casts_df = s2["ab_casts_df"]
    ab_heals_df = s2["ab_heals_df"]
    ab_lvls_df = s2["ab_lvls_df"]
    phase_df = s2["phase_df"]
    spread_df = s2["spread_df"]

    first_max_df = pd.DataFrame()
    if not s2["first_max_raw_df"].empty:
        first_max_df = s2["first_max_raw_df"].merge(prs_r1, on=["match_id", "slot"], how="inner")

    ability_loc = load_ability_loc()
    shop_rules = json.loads((REPO_ROOT / "data" / "mom_shop_rules.json").read_text(encoding="utf-8"))
    mom_items_raw = json.loads((REPO_ROOT / "data" / "mom_items.json").read_text(encoding="utf-8"))
    name_by_internal = {v["internal_name"]: v["display_name"] for v in mom_items_raw.values()}

    # Compute global priors via DerSimonian-Laird Empirical Bayes + match-clustered SEs
    eb_diag: dict[str, Any] = {}
    g_shop, eb_diag["shop_global"] = _core_aggregate_wpa_from_stats(
        shop_stats_df,
        ["offer_kind", "item_key", "display_name", "item_category"],
        shrink_k=args.shrink_k,
        has_cost=True,
    )
    global_shop_prior = {(r["offer_kind"], r["item_key"]): r["wpa_eb_pct"] / 100.0 for _, r in g_shop.iterrows()}
    global_shop_buyrate = {(r["offer_kind"], r["item_key"]): r["buy_rate_pct"] / 100.0 for _, r in g_shop.iterrows()}

    # Subtract carrying-item WPA confounding from augment stats before collapsing across items!
    aug_stats_df = adjust_aug_stats_for_carrying_item(aug_stats_df, global_shop_prior, global_shop_buyrate)
    g_aug, eb_diag["aug_global"] = _core_aggregate_wpa_from_stats(
        aug_stats_df,
        ["affix_key", "affix_display_name"],
        shrink_k=args.shrink_k,
    )
    global_aug_prior = {(r["affix_key"],): r["wpa_eb_pct"] / 100.0 for _, r in g_aug.iterrows()}

    g_npc, eb_diag["npc_global"] = _core_aggregate_wpa_from_stats(
        npc_stats_df,
        ["npc_type", "choice_key", "choice_label"],
        shrink_k=args.shrink_k,
        has_cost=True,
        has_reward=True,
    )
    global_npc_prior = {(r["npc_type"], r["choice_key"]): r["wpa_eb_pct"] / 100.0 for _, r in g_npc.iterrows()}
    print(f"    DerSimonian-Laird EB diagnostics: {eb_diag}", flush=True)

    # 5. Build clean difficulty tiers (default 10 tiers: all, 1..5, 6-7, 8-10, 11+, 5+; --granular-diffs for individual ascensions)
    diff_counts = matches_df.groupby("difficulty", as_index=False).agg(
        games=("match_id", "count"),
        wr=("radiant_win", "mean"),
        max_r=("max_round", "mean"),
        dur=("duration_sec", "mean"),
    ).sort_values("difficulty")

    filter_defs = build_difficulty_filter_defs(
        matches_df,
        diff_counts,
        granular_diffs=args.granular_diffs,
        min_diff_games=args.min_diff_games,
    )

    print(f"5/6 Computing {len(filter_defs)} difficulty slices: {[f[0] for f in filter_defs]} ...", flush=True)
    slices: dict[str, Any] = {}
    diff_filters_meta: list[dict[str, Any]] = []

    for fkey, flabel, pred in filter_defs:
        def mask_df(df: pd.DataFrame) -> pd.DataFrame:
            if pred is None or df.empty:
                return df
            op, val = pred
            if op == "eq":
                return df[df["difficulty"] == val]
            if op == "range":
                lo, hi = val
                return df[(df["difficulty"] >= lo) & (df["difficulty"] <= hi)]
            if op == "gt":
                return df[df["difficulty"] > val]
            return df[df["difficulty"] >= val]

        m_sub = mask_df(matches_df)
        m_ids = set(m_sub["match_id"].tolist())
        p_sub = players_df[players_df["match_id"].isin(m_ids)]

        slices[fkey] = build_slice_bundle(
            slice_key=fkey,
            matches_sub=m_sub,
            players_sub=p_sub,
            rounds_sub=mask_df(rounds_df),
            meta_stats_sub=mask_df(meta_stats_df),
            cv_stats_sub=mask_df(cv_stats_df),
            shop_stats_sub=mask_df(shop_stats_df),
            aug_stats_sub=mask_df(aug_stats_df),
            npc_stats_sub=mask_df(npc_stats_df),
            npc_enc_stats_sub=mask_df(npc_enc_stats_df),
            rdp_stage_sub=mask_df(rdp_stage_df),
            rdp_ab_sub=mask_df(rdp_ab_df),
            rdp_timing_sub=mask_df(rdp_timing_df),
            rdp_hero_ab_sub=mask_df(rdp_hero_ab_df),
            deaths_match_sub=mask_df(deaths_match_df),
            deaths_room_sub=mask_df(deaths_room_df),
            deaths_room_ab_sub=mask_df(deaths_room_ab_df),
            deaths_rnd_sub=mask_df(deaths_rnd_df),
            deaths_hero_sub=mask_df(deaths_hero_df),
            hr_dmg_hero_sub=mask_df(hr_dmg_hero_df),
            hr_dmg_room_sub=mask_df(hr_dmg_room_df),
            ab_casts_sub=mask_df(ab_casts_df),
            ab_heals_sub=mask_df(ab_heals_df),
            ab_lvls_sub=mask_df(ab_lvls_df),
            first_max_sub=mask_df(first_max_df) if not first_max_df.empty else pd.DataFrame(),
            phase_sub=mask_df(phase_df),
            spread_sub=mask_df(spread_df),
            global_shop_prior=global_shop_prior,
            global_aug_prior=global_aug_prior,
            global_npc_prior=global_npc_prior,
            room_is_boss=room_is_boss,
            name_by_internal=name_by_internal,
            ability_loc=ability_loc,
            shrink_k=args.shrink_k,
        )
        # Attach difficulty-conditioned Blessing (Upgrade) WPA model (MAP-shrunk toward global prior)
        if fkey == "all":
            upg_slice = compact_slice_blessings(global_blessing_model)
        elif len(m_sub) >= 40 and global_blessing_model:
            b_slice_model = fit_blessing_wpa_model(
                matches_df=m_sub,
                players_df=p_sub,
                tree=blessing_tree,
                all_heroes=all_blessing_heroes,
                prior_fit=global_blessing_model,
                run_cv=False,
            )
            upg_slice = compact_slice_blessings(b_slice_model) if b_slice_model else compact_slice_blessings(global_blessing_model)
        else:
            upg_slice = compact_slice_blessings(global_blessing_model)
            if upg_slice:
                upg_slice["fallback_global"] = 1
        slices[fkey]["upg"] = upg_slice
        diff_filters_meta.append(
            {
                "key": fkey,
                "label": flabel,
                "games": int(len(m_sub)),
                "wr": clean_num(100.0 * m_sub["radiant_win"].mean(), 1) if len(m_sub) else 0.0,
            }
        )
        print(f"    slice={fkey:5s} | matches={len(m_sub):4d} | heroes={len(slices[fkey]['heroes']):2d} | stages={len(slices[fkey]['stages']):2d}", flush=True)

    print("6/6 Writing final multi-difficulty dashboard JSON bundle...", flush=True)
    vpk_dir = REPO_ROOT / "data" / "vpk"
    affix_to_ab = parse_vpk_affix_targets(vpk_dir / "npc_items_affixes.txt")
    affix_to_sv = parse_vpk_affix_targets(vpk_dir / "npc_items_souvenir_affixes.txt")

    shared_scrolls_int = [
        k for k in affix_to_ab
        if k.startswith(("item_dark_carnival_affix_item_", "item_dark_carnival_affix_support_"))
        and "hoodwink" not in k
    ]
    shared_scrolls_dn = sorted(dict.fromkeys(name_by_internal.get(k, k) for k in shared_scrolls_int))

    lto_shared_int = list(
        dict.fromkeys(
            (shop_rules.get("limited_time_offer_items") or [])
            + (shop_rules.get("limited_time_offer_upgraders") or [])
            + (shop_rules.get("limited_time_offer_cleansers") or [])
        )
    )
    lto_shared_dn = [name_by_internal.get(x, x) for x in lto_shared_int]
    lto_upgrades_by_hero: dict[str, dict[str, str]] = {}
    for base_ik, cfg in (shop_rules.get("limited_time_offer_upgrades") or {}).items():
        base_dn = name_by_internal.get(base_ik, base_ik)
        for hk, upg_ik in (cfg.get("m_mapHeroToUpgrade") or {}).items():
            lto_upgrades_by_hero.setdefault(hk, {})[base_dn] = name_by_internal.get(upg_ik, upg_ik)

    hero_pools = {}
    pool_internal_set: set[str] = set(lto_shared_int) | set(shared_scrolls_int)
    for cfg in (shop_rules.get("limited_time_offer_upgrades") or {}).values():
        pool_internal_set.update((cfg.get("m_mapHeroToUpgrade") or {}).values())

    for hkey, pool_raw in shop_rules.get("hero_pools", {}).items():
        pi_raw = pool_raw.get("items", [])
        pa_raw = pool_raw.get("antiques", [])
        ps_raw = pool_raw.get("souvenirs", [])
        pf_raw = pool_raw.get("flex_souvenirs", [])
        souv_set = set(ps_raw) | set(pf_raw)
        short_h = hkey.replace("npc_dota_hero_", "")

        # Strictly hero-eligible ability scrolls + hero-eligible souvenir scrolls!
        hero_ab_scrolls_int = [
            k for k, ab in affix_to_ab.items()
            if ab.startswith(f"{short_h}_")
            or k.startswith(f"item_dark_carnival_affix_{short_h}_")
            or f"_{short_h}_" in k
        ]
        hero_sv_scrolls_int = [k for k, sv in affix_to_sv.items() if sv in souv_set]

        pool_internal_set.update(pi_raw)
        pool_internal_set.update(pa_raw)
        pool_internal_set.update(ps_raw)
        pool_internal_set.update(pf_raw)
        pool_internal_set.update(hero_ab_scrolls_int)
        pool_internal_set.update(hero_sv_scrolls_int)

        hero_pools[hkey] = {
            "pi": [name_by_internal.get(x, x) for x in pi_raw],
            "pa": [name_by_internal.get(x, x) for x in pa_raw],
            "ps": [name_by_internal.get(x, x) for x in ps_raw],
            "pf": [name_by_internal.get(x, x) for x in pf_raw],
            "psc_ab": sorted(dict.fromkeys(name_by_internal.get(x, x) for x in hero_ab_scrolls_int)),
            "psc_sv": sorted(dict.fromkeys(name_by_internal.get(x, x) for x in hero_sv_scrolls_int)),
        }

    # Build Shop Simulator item catalog (costs, antique/souvenir flag, components for exact remaining_cost & 12x upgrade weight!)
    item_by_internal = {v["internal_name"]: v for v in mom_items_raw.values()}
    sim_catalog: dict[str, list[Any]] = {}
    seen_shop_names = set(shop_stats_df["display_name"].dropna().astype(str).tolist()) if not shop_stats_df.empty else set()
    cat_keys_needed = set(pool_internal_set)
    # Include all components of pool items so users can mark owned components!
    for ik in list(pool_internal_set):
        rec = item_by_internal.get(ik)
        if rec:
            for comp in json.loads(rec.get("components_json") or "[]"):
                cat_keys_needed.add(comp)
    for rec in mom_items_raw.values():
        ik = rec["internal_name"]
        dn = rec["display_name"]
        if ik in cat_keys_needed or dn in seen_shop_names:
            if ik.startswith("item_recipe_"):
                continue
            is_souv = rec.get("category") == "souvenir" or ik.startswith("item_dark_carnival_relic_")
            comps_dn = [name_by_internal.get(c, c) for c in json.loads(rec.get("components_json") or "[]")]
            is_ant = 1 if rec.get("is_antique") else 0
            cost_v = int(rec.get("cost") or 0)
            cat_code = "R" if is_souv else ("A" if is_ant else ("S" if "affix" in ik else ("C" if not comps_dn and cost_v > 0 else "I")))
            # Prefer non-affix / higher cost record if display name collides
            if dn not in sim_catalog or (sim_catalog[dn][0] == 0 and cost_v > 0) or (is_ant and not sim_catalog[dn][1]):
                sim_catalog[dn] = [cost_v, is_ant, comps_dn, cat_code]

    sp_raw = shop_rules.get("shop_params", {})
    scroll_costs = load_scroll_costs(REPO_ROOT)
    sim_meta = {
        "params": {
            "upg_mult": float(sp_raw.get("m_flShopUpgradeItemWeightMultiplier", 12.0)),
            "ant_mult": float(sp_raw.get("m_flAntiqueWeightMultiplier", 0.1)),
            "ant_upg_eff": float(sp_raw.get("m_flAntiqueUpgradeItemWeightEffectiveness", 0.75)),
            "not_aff": float(sp_raw.get("m_flNotAffordableWeightMultiplier", 0.04)),
            "not_aff_rr": float(sp_raw.get("m_flNotAffordableRerollWeightMultiplier", 0.2)),
            "seen_mult": float(sp_raw.get("m_flAlreadySeenNotBoughtWeightMultiplier", 0.5)),
            "skip_aff": float(sp_raw.get("m_flSkippedAffordableItemsWeightMultiplier", 0.05)),
            "disc_pct": float(sp_raw.get("m_flPriceDiscount", 20.0)),
            "lto_souv_chance": float(sp_raw.get("m_flLimitedTimeOfferSouvenirChance", 40.0)),
            "lto_shard_chance": float(sp_raw.get("m_flLimitedTimeOfferShardChance", 20.0)),
            "lto_max_cost_pct": float(sp_raw.get("m_flLimitedTimeOfferMaxCostPercentOfGold", 150.0)),
            "lto_late_r": int(sp_raw.get("m_nLimitedTimeOfferLateRoundStart", 4)),
            "lto_late_min_cost": int(sp_raw.get("m_nLimitedTimeOfferLateRoundMinItemCost", 1200)),
            "scroll_costs": {str(k): int(v) for k, v in scroll_costs.items()},
            "gold_wpa_per_100g_by_act": baseline_summary.get("gold_wpa_per_100g_by_act") or {},
        },
        "lto_shared": lto_shared_dn,
        "lto_upgrades": lto_upgrades_by_hero,
        "shared_scrolls": shared_scrolls_dn,
        "catalog": sim_catalog,
    }

    # Per-hero difficulty breakdown (for hero banner pills)
    p_all_m = players_df.merge(matches_df[["match_id", "difficulty", "radiant_win"]], on="match_id", how="inner")
    hd_df = (
        p_all_m.groupby(["hero_name", "difficulty"], as_index=False)
        .agg(g=("match_id", "count"), wr=("radiant_win", "mean"))
    )
    hero_diffs: dict[str, list[list[Any]]] = {}
    for hk, g in hd_df[hd_df["g"] >= 3].sort_values(["hero_name", "difficulty"]).groupby("hero_name"):
        hero_diffs[str(hk)] = [[int(r["difficulty"]), int(r["g"]), clean_num(100.0 * r["wr"], 1)] for _, r in g.iterrows()]

    bundle = {
        "global_meta": {
            "baseline_auc": baseline_auc,
            "baseline_backend": baseline_summary.get("model_backend"),
            "baseline_bss": baseline_summary.get("brier_skill_score"),
            "max_diff_cal_err_pp": baseline_summary.get("max_diff_cal_err_pp"),
            "baseline_calibration": baseline_summary.get("calibration_by_difficulty"),
            "eb_diagnostics": eb_diag,
            "affordability_enforced": enforce_affordable,
            "build_nums": baseline_summary.get("build_nums"),
            "sampling_note": baseline_summary.get("sampling_note"),
            "blessing_exact_pct": blessing_exact_pct,
            "blessing_cv": b_cv,
            "raw_shop_offers": int(totals_df.iloc[0]["raw_shop_offers"]),
            "combat_events": int(totals_df.iloc[0]["combat_events"]),
            "hero_positions": int(totals_df.iloc[0]["hero_positions"]),
        },
        "blessing_tree": compact_tree_for_dashboard(blessing_tree),
        "diff_filters": diff_filters_meta,
        "difficulties": [
            {
                "d": int(r["difficulty"]),
                "games": int(r["games"]),
                "wr": clean_num(100.0 * r["wr"], 1),
                "max_r": clean_num(r["max_r"], 1),
                "dur": clean_num(r["dur"] / 60.0, 1),
            }
            for _, r in diff_counts.iterrows()
        ],
        "hero_pools": hero_pools,
        "hero_diffs": hero_diffs,
        "sim": sim_meta,
        "item_catalog": build_item_catalog(REPO_ROOT),
        "slices": slices,
    }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.split_slices:
        slices_dir = args.out.parent / "slices"
        slices_dir.mkdir(parents=True, exist_ok=True)
        for skey, sdata in slices.items():
            (slices_dir / f"{skey}.json").write_text(
                json.dumps(sdata, separators=(",", ":"), default=_json_default),
                encoding="utf-8",
            )
        bundle["slices_dir"] = "slices"
        bundle["slices"] = {"all": slices["all"]} if "all" in slices else {}
    args.out.write_text(json.dumps(bundle, separators=(",", ":"), default=_json_default), encoding="utf-8")
    elapsed = time.perf_counter() - t0
    print(f"Done in {elapsed:.1f}s -> {args.out} ({args.out.stat().st_size / 1024:.1f} KB across {len(slices)} difficulty slices)")


if __name__ == "__main__":
    main()
