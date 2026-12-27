"""Midway of Madness Shop Decision Simulator & Offline Replay Backtester.

Combines:
  1. Valve's exact official shop rules from data/mom_shop_rules.json & data/mom_items.json
     (hero item/antique pools, 12x component-upgrade weight, 0.5x already-seen penalty,
      0.05x skipped-affordable penalty, 0.04x/0.20x unaffordable weights, 20% discounts,
      and exact affix-level enchantment scroll pricing: 500/1000/1600/2400g).
  2. Round- and hero-conditioned Win Probability Added (WPA) tables & empirical marginal
     gold opportunity cost (`gold_wpa_per_100g_by_act`) from output/wpa/.
  3. Apples-to-apples Monte Carlo Reroll EV Simulation using exact sequential weighted
     sampling without replacement:
       - BUY (diminishing-returns multi-item bundle with inventory slot cap, symmetric gold
         opportunity cost, and replacement-card continuation bonus)
       - REROLL (multi-item bundles + sequential free-reroll optimal stopping + empirical
         gold-burn opportunity cost)
       - PIN (opportunity cost of locking a shop column vs. fresh slot value)
       - PASS / SAVE GOLD (baseline 0.0% net EV, preserving liquid gold for next round)
  4. Offline Backtest Mode (`--backtest`) validating simulator alignment against held-out
     historical replays using confounder-adjusted win residuals & match-clustered SEs.

Modes:
  # Recommend best action on a manual shop state:
  python3 analysis/shop_simulator.py \
      --hero legion_commander --round 6 --gold 3400 --reroll-cost 150 \
      --offers black_king_bar,mjollnir,assault --lto pipe

  # Audit a REAL shop visit straight from collected Parquet batches:
  python3 analysis/shop_simulator.py --from-replay 9148881846 --slot 0 --round 6

  # Backtest simulator recommendations on held-out historical replays:
  python3 analysis/shop_simulator.py --backtest --backtest-samples 1000

  # Interactive live-game advisor prompt:
  python3 analysis/shop_simulator.py --interactive
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from wpa_core import (
    DEFAULT_SCROLL_COSTS,
    REPO_ROOT,
    compute_remaining_cost,
    load_item_cost_catalog,
    load_scroll_costs,
    normal_cdf,
    parse_inventory_item_names,
    run_duckdb_csv,
)

DATA_DIR = REPO_ROOT / "data"

# Diminishing marginal weights for buying 1st, 2nd, 3rd, 4th+ items in the same shop
BUNDLE_DIMINISHING_WEIGHTS: tuple[float, ...] = (1.0, 0.72, 0.52, 0.38, 0.28, 0.20)
# Fraction of Act's empirical liquid-gold slope charged symmetrically as conservation hurdle on item spend
BUY_GOLD_HURDLE_FRAC = 0.35
# Max inventory slots for permanent items
MAX_INV_SLOTS = 6


@dataclass
class ShopCardOption:
    offer_kind: str  # shop_item_header, shop_item_component, limited_time_offer, enchantment_scroll, recipe
    item_key: str
    display_name: str
    base_cost: float
    discount_pct: float = 0.0
    effective_cost: float = 0.0
    affix_key: str | None = None
    affix_display: str | None = None
    affix_level: int = 0
    actually_bought: bool | None = None
    actually_locked: bool | None = None
    wpa_pct: float = 0.0
    wpa_source: str = "prior"
    wpa_per_1k: float = 0.0
    affordable: bool = True


@dataclass
class ShopState:
    hero_name: str
    round_number: int
    gold: int
    reroll_cost: int = 100
    free_rerolls: int = 0
    shop_columns: int = 3
    owned_items: list[str] = field(default_factory=list)
    seen_passed_items: list[str] = field(default_factory=list)
    skipped_affordable_items: list[str] = field(default_factory=list)
    item_pool_override: list[str] | None = None
    offers: list[ShopCardOption] = field(default_factory=list)


def sequential_wor_draw(probs: np.ndarray, k: int, rng: np.random.Generator) -> np.ndarray:
    """Exact sequential weighted sampling without replacement (matches Valve's pool draw)."""
    n = len(probs)
    k = min(k, n)
    if k <= 0:
        return np.empty(0, dtype=np.int64)
    w = probs.astype(np.float64, copy=True)
    chosen = np.empty(k, dtype=np.int64)
    total = float(w.sum())
    for step in range(k):
        if total <= 1e-12:
            rem = np.flatnonzero(w >= 0)
            chosen[step] = int(rem[0]) if len(rem) else step
            w[chosen[step]] = -1.0
            continue
        r = float(rng.random()) * total
        acc = 0.0
        pick = n - 1
        for i in range(n):
            wi = w[i]
            if wi <= 0.0:
                continue
            acc += wi
            if acc >= r:
                pick = i
                break
        chosen[step] = pick
        total -= max(0.0, w[pick])
        w[pick] = -1.0
    return chosen


def score_bundle_ev(
    items: list[tuple[float, float, bool]],
    gold_hurdle_per_100g: float,
) -> tuple[float, float]:
    """Evaluate a multi-item purchase bundle with diminishing returns & symmetric gold hurdle.

    Args:
      items: list of `(wpa_pct, cost, consumes_slot)` tuples.
      gold_hurdle_per_100g: empirical gold conservation hurdle (% win prob per 100g spent).

    Returns `(net_ev_pct, total_cost)`.
    """
    if not items:
        return 0.0, 0.0
    # Sort descending by WPA so the primary purchase gets weight 1.0 and additional items get diminishing credit
    ordered = sorted(items, key=lambda x: x[0], reverse=True)
    gross_wpa = 0.0
    total_cost = 0.0
    for idx, (wpa, cost, _) in enumerate(ordered):
        w_mult = BUNDLE_DIMINISHING_WEIGHTS[idx] if idx < len(BUNDLE_DIMINISHING_WEIGHTS) else 0.15
        gross_wpa += w_mult * wpa
        total_cost += cost
    gold_cost_pen = (total_cost / 100.0) * gold_hurdle_per_100g
    return gross_wpa - gold_cost_pen, total_cost


def solve_best_bundle_from_arrays(
    wpas: np.ndarray,
    costs: np.ndarray,
    consumes_slot: np.ndarray,
    gold: float,
    max_new_slots: int,
    gold_hurdle_per_100g: float,
    keys: list[str] | None = None,
) -> tuple[float, float, list[int]]:
    """Exact gold- and slot-constrained optimal bundle over up to 10 candidate items."""
    m = len(wpas)
    if m == 0:
        return 0.0, 0.0, []
    # Restrict to affordable items with positive single-item WPA
    cand_idx = [i for i in range(m) if costs[i] <= gold and wpas[i] > 0.0]
    if not cand_idx:
        return 0.0, 0.0, []
    cand_idx.sort(key=lambda i: float(wpas[i]), reverse=True)
    cand_idx = cand_idx[:10]
    k = len(cand_idx)

    best_ev = 0.0
    best_cost = 0.0
    best_sel: list[int] = []

    for mask in range(1, 1 << k):
        tot_cost = 0.0
        slots_used = 0
        seen_k: set[str] = set()
        valid = True
        picked_items: list[tuple[float, float, bool]] = []
        picked_orig: list[int] = []
        for bit in range(k):
            if not (mask & (1 << bit)):
                continue
            oi = cand_idx[bit]
            if keys is not None:
                ky = keys[oi]
                if ky in seen_k:
                    valid = False
                    break
                seen_k.add(ky)
            c = float(costs[oi])
            tot_cost += c
            if tot_cost > gold + 1e-9:
                valid = False
                break
            sl = bool(consumes_slot[oi])
            if sl:
                slots_used += 1
                if slots_used > max_new_slots:
                    valid = False
                    break
            picked_items.append((float(wpas[oi]), c, sl))
            picked_orig.append(oi)
        if not valid:
            continue
        ev, _ = score_bundle_ev(picked_items, gold_hurdle_per_100g)
        if ev > best_ev + 1e-9:
            best_ev = ev
            best_cost = tot_cost
            best_sel = picked_orig

    return best_ev, best_cost, best_sel


class ShopKnowledgeBase:
    """Loads Valve's official Dark Carnival shop rules + empirical WPA & Stage-1 gold slopes."""

    def __init__(self, wpa_dir: Path = Path("output/wpa")) -> None:
        self.rules = json.loads((DATA_DIR / "mom_shop_rules.json").read_text(encoding="utf-8"))
        self.scroll_costs = load_scroll_costs(REPO_ROOT)
        self.by_internal, self.items_by_id_norm = load_item_cost_catalog(REPO_ROOT)
        raw_items = json.loads((DATA_DIR / "mom_items.json").read_text(encoding="utf-8"))

        self.items_by_id: dict[int, dict[str, Any]] = {int(k): v for k, v in raw_items.items()}
        self.items_by_key: dict[str, dict[str, Any]] = {}
        self.items_by_short: dict[str, dict[str, Any]] = {}
        for rec in self.items_by_id.values():
            key = rec["internal_name"]
            self.items_by_key[key] = rec
            short = key.removeprefix("item_")
            self.items_by_short[short] = rec
            self.items_by_short[rec["display_name"].lower()] = rec

        self.params = self.rules.get("shop_params", {})
        self.hero_pools = self.rules.get("hero_pools", {})

        # Load WPA tables & Stage-1 empirical gold opportunity cost slopes
        self.wpa_round: dict[tuple[int, str, str], float] = {}
        self.wpa_hero_act: dict[tuple[str, int, str, str], float] = {}
        self.wpa_act: dict[tuple[int, str, str], float] = {}
        self.wpa_global: dict[tuple[str, str], float] = {}
        self.wpa_affix: dict[str, float] = {}
        self.meta_pin_wpa: dict[int, float] = {}
        self.meta_reroll_wpa: dict[int, float] = {}
        self.gold_wpa_by_act: dict[int, dict[str, float]] = {
            1: {"gold_only": 0.14, "gold_and_nw": 0.18},
            2: {"gold_only": 0.10, "gold_and_nw": 0.14},
            3: {"gold_only": 0.05, "gold_and_nw": 0.07},
        }

        self._load_wpa(wpa_dir)

    def _load_wpa(self, wpa_dir: Path) -> None:
        def load_csv(name: str) -> pd.DataFrame:
            p = wpa_dir / name
            return pd.read_csv(p) if p.exists() and p.stat().st_size > 0 else pd.DataFrame()

        bm_path = wpa_dir / "baseline_model.json"
        if bm_path.exists():
            try:
                bm = json.loads(bm_path.read_text(encoding="utf-8"))
                raw_slopes = bm.get("gold_wpa_per_100g_by_act")
                if isinstance(raw_slopes, dict):
                    for act_s, vals in raw_slopes.items():
                        if isinstance(vals, dict):
                            self.gold_wpa_by_act[int(act_s)] = {
                                "gold_only": max(0.01, float(vals.get("gold_only", 0.08))),
                                "gold_and_nw": max(0.02, float(vals.get("gold_and_nw", 0.12))),
                            }
            except Exception:
                pass

        df_g = load_csv("shop_wpa_global.csv")
        for _, r in df_g.iterrows():
            self.wpa_global[(str(r["offer_kind"]), str(r["item_key"]))] = float(r["wpa_eb_pct"])

        df_a = load_csv("shop_wpa_by_act.csv")
        for _, r in df_a.iterrows():
            self.wpa_act[(int(r["act"]), str(r["offer_kind"]), str(r["item_key"]))] = float(r["wpa_eb_pct"])

        df_r = load_csv("shop_wpa_by_round.csv")
        for _, r in df_r.iterrows():
            self.wpa_round[(int(r["round_number"]), str(r["offer_kind"]), str(r["item_key"]))] = float(r["wpa_eb_pct"])

        df_ha = load_csv("shop_wpa_by_hero_act.csv")
        for _, r in df_ha.iterrows():
            self.wpa_hero_act[(str(r["hero_name"]), int(r["act"]), str(r["offer_kind"]), str(r["item_key"]))] = float(r["wpa_eb_pct"])

        df_aug = load_csv("augment_wpa.csv")
        for _, r in df_aug.iterrows():
            if pd.notna(r.get("affix_key")):
                self.wpa_affix[str(r["affix_key"])] = float(r["wpa_eb_pct"])

        df_meta = load_csv("meta_decisions_wpa.csv")
        for _, r in df_meta.iterrows():
            if r["decision"] == "pinned_any_in_offer":
                self.meta_pin_wpa[int(r["act"])] = float(r["wpa_eb_pct"])
            elif r["decision"] == "rerolled":
                self.meta_reroll_wpa[int(r["act"])] = float(r["wpa_eb_pct"])

    def normalize_hero(self, hero: str) -> str:
        h = hero.strip().lower().replace(" ", "_")
        if not h.startswith("npc_dota_hero_"):
            h = "npc_dota_hero_" + h
        return h

    def resolve_item(self, name_or_id: str | int) -> dict[str, Any]:
        if isinstance(name_or_id, int) or (isinstance(name_or_id, str) and name_or_id.isdigit()):
            iid = int(name_or_id)
            if iid in self.items_by_id:
                return self.items_by_id[iid]
            return {"item_id": iid, "internal_name": f"id_{iid}", "display_name": f"ID {iid}", "cost": 0, "is_antique": False, "components_json": "[]"}
        s = str(name_or_id).strip().lower()
        for cand in (s, f"item_{s}", s.replace(" ", "_"), f"item_{s.replace(' ', '_')}"):
            if cand in self.items_by_key:
                return self.items_by_key[cand]
            if cand in self.items_by_short:
                return self.items_by_short[cand]
        return {"item_id": -1, "internal_name": s, "display_name": s.replace("_", " ").title(), "cost": 0, "is_antique": False, "components_json": "[]"}

    @staticmethod
    def round_to_act(round_num: int) -> int:
        if round_num <= 4:
            return 1
        if round_num <= 9:
            return 2
        return 3

    def scroll_cost(self, affix_level: int = 2, discount_pct: float = 0.0) -> float:
        base = float(self.scroll_costs.get(int(affix_level or 2), self.scroll_costs.get(2, DEFAULT_SCROLL_COSTS[2])))
        return round(base * max(0.0, 1.0 - float(discount_pct or 0.0) / 100.0))

    def gold_rates_for_act(self, act: int) -> tuple[float, float]:
        """Return `(buy_gold_hurdle_per_100g, reroll_gold_burn_per_100g)` empirically calibrated from Stage-1."""
        rec = self.gold_wpa_by_act.get(act, {"gold_only": 0.08, "gold_and_nw": 0.12})
        buy_hurdle = BUY_GOLD_HURDLE_FRAC * float(rec["gold_only"])
        reroll_burn = float(rec["gold_and_nw"])
        return buy_hurdle, reroll_burn

    def lookup_wpa(
        self,
        hero_name: str,
        round_num: int,
        offer_kind: str,
        item_key: str,
        affix_key: str | None = None,
    ) -> tuple[float, str]:
        """Unified hierarchical WPA lookup (consistent with JS simulator precedence).

        Precedence:
          1. hero × act (exact hero-conditioned Act WPA)
          2. round (round-specific timing WPA) — blended 60/40 with hero×act when both exist
          3. act
          4. global (same kind, then cross-kind header fallback)
        Plus item-adjusted augment WPA (1.0x for scrolls, 0.5x for attached affixes on items).
        """
        act = self.round_to_act(round_num)
        hero = self.normalize_hero(hero_name)

        base_wpa = 0.0
        source = "unseen_prior"
        ha = self.wpa_hero_act.get((hero, act, offer_kind, item_key))
        rd = self.wpa_round.get((round_num, offer_kind, item_key))
        ac = self.wpa_act.get((act, offer_kind, item_key))
        gl = self.wpa_global.get((offer_kind, item_key))

        if ha is not None and rd is not None:
            base_wpa = 0.60 * ha + 0.40 * rd
            source = "hero_act+round"
        elif ha is not None:
            base_wpa = ha
            source = "hero_act"
        elif rd is not None:
            base_wpa = rd
            source = "round"
        elif ac is not None:
            base_wpa = ac
            source = "act"
        elif gl is not None:
            base_wpa = gl
            source = "global"
        else:
            alt = self.wpa_global.get(("shop_item_header", item_key))
            if alt is not None:
                base_wpa = alt
                source = "global_header_fallback"

        if affix_key and affix_key in self.wpa_affix:
            mult = 1.0 if offer_kind == "enchantment_scroll" else 0.5
            base_wpa += mult * self.wpa_affix[affix_key]
            source += "+affix"

        return round(base_wpa, 3), source

    def remaining_cost(
        self,
        item_key: str,
        owned_items: list[str],
        discount_pct: float = 0.0,
        *,
        offer_kind: str = "shop_item_header",
        affix_level: int = 0,
    ) -> float:
        """Compute exact remaining gold cost after recursively crediting owned components & discount."""
        info = self.resolve_item(item_key)
        norm_owned = [self.resolve_item(x)["internal_name"] for x in owned_items]
        return compute_remaining_cost(
            info["internal_name"],
            float(info.get("cost", 0) or 0),
            discount_pct,
            norm_owned,
            self.by_internal,
            offer_kind=offer_kind,
            affix_level=affix_level,
            scroll_costs=self.scroll_costs,
        )

    def is_eligible_for_hero(self, hero_name: str, offer_kind: str, item_key: str) -> bool:
        """Check whether an item/antique/souvenir is eligible in Valve's official hero pool."""
        hero = self.normalize_hero(hero_name)
        pool = self.hero_pools.get(hero)
        if not pool:
            return True
        items_antiques = set(pool.get("items", [])) | set(pool.get("antiques", []))
        souvs = set(pool.get("souvenirs", [])) | set(pool.get("flex_souvenirs", []))
        if offer_kind == "shop_item_header":
            return item_key in items_antiques
        if offer_kind == "limited_time_offer":
            shared_lto = (
                set(self.rules.get("limited_time_offer_items", []))
                | set(self.rules.get("limited_time_offer_upgraders", []))
                | set(self.rules.get("limited_time_offer_cleansers", []))
            )
            for cfg in (self.rules.get("limited_time_offer_upgrades") or {}).values():
                upg = (cfg.get("m_mapHeroToUpgrade") or {}).get(hero)
                if upg:
                    shared_lto.add(upg)
            return item_key in (items_antiques | souvs | shared_lto)
        if offer_kind == "shop_item_component":
            valid_comps: set[str] = set()
            for ik in items_antiques:
                rec = self.items_by_key.get(ik)
                if rec:
                    valid_comps.update(json.loads(rec.get("components_json") or "[]"))
            return item_key in valid_comps
        return True

    def get_weighted_pool(self, state: ShopState, is_reroll: bool, gold_override: int | None = None) -> tuple[list[str], np.ndarray]:
        """Compute Valve's exact weighted item-roll distribution over the hero's shop pool."""
        hero = self.normalize_hero(state.hero_name)
        pool_info = self.hero_pools.get(hero, {})
        if state.item_pool_override:
            candidates = list(dict.fromkeys(state.item_pool_override))
        else:
            candidates = list(dict.fromkeys(pool_info.get("items", []) + pool_info.get("antiques", [])))

        owned_set = {self.resolve_item(x)["internal_name"] for x in state.owned_items}
        seen_set = {self.resolve_item(x)["internal_name"] for x in state.seen_passed_items}
        skipped_aff_set = {self.resolve_item(x)["internal_name"] for x in state.skipped_affordable_items}

        candidates = [c for c in candidates if c not in owned_set]
        if not candidates:
            return [], np.array([], dtype=np.float64)

        upg_mult = float(self.params.get("m_flShopUpgradeItemWeightMultiplier", 12.0))
        antique_mult = float(self.params.get("m_flAntiqueWeightMultiplier", 0.1))
        antique_upg_eff = float(self.params.get("m_flAntiqueUpgradeItemWeightEffectiveness", 0.75))
        not_aff_mult = float(
            self.params.get(
                "m_flNotAffordableRerollWeightMultiplier" if is_reroll else "m_flNotAffordableWeightMultiplier",
                0.2 if is_reroll else 0.04,
            )
        )
        seen_mult = float(self.params.get("m_flAlreadySeenNotBoughtWeightMultiplier", 0.5))
        skip_aff_mult = float(self.params.get("m_flSkippedAffordableItemsWeightMultiplier", 0.05))

        if gold_override is not None:
            gold_after_reroll = max(0, int(gold_override))
        else:
            gold_after_reroll = max(0, state.gold - (0 if (not is_reroll or state.free_rerolls > 0) else state.reroll_cost))
        weights = np.ones(len(candidates), dtype=np.float64)

        for i, item_key in enumerate(candidates):
            info = self.resolve_item(item_key)
            is_antique = bool(info.get("is_antique", False))
            comps = json.loads(info.get("components_json") or "[]")
            has_comp = any(c in owned_set for c in comps)
            eff_cost = self.remaining_cost(item_key, state.owned_items, discount_pct=0.0)

            w = 1.0
            if is_antique:
                w *= antique_mult
            if has_comp:
                w *= (upg_mult * antique_upg_eff) if is_antique else upg_mult
            if eff_cost > gold_after_reroll:
                w *= not_aff_mult
            if item_key in skipped_aff_set:
                w *= skip_aff_mult
            elif item_key in seen_set:
                w *= seen_mult
            weights[i] = max(1e-6, w)

        probs = weights / weights.sum()
        return candidates, probs


def evaluate_shop(
    kb: ShopKnowledgeBase,
    state: ShopState,
    n_mc: int = 2000,
    seed: int = 42,
) -> dict[str, Any]:
    """Score offered shop options, symmetric multi-item bundles, sequential reroll EV, and pinning."""
    act = kb.round_to_act(state.round_number)
    buy_gold_hurdle, reroll_gold_burn = kb.gold_rates_for_act(act)
    owned_set = {kb.resolve_item(x)["internal_name"] for x in state.owned_items}
    free_inv_slots = max(1, MAX_INV_SLOTS - len(state.owned_items))

    # 1. Score all currently offered items with exact remaining cost & Valve scroll pricing
    scored: list[ShopCardOption] = []
    pool_warnings: list[str] = []
    for opt in state.offers:
        info = kb.resolve_item(opt.item_key)
        opt.item_key = info["internal_name"]
        if not opt.display_name:
            opt.display_name = info["display_name"]
        if not state.item_pool_override and not kb.is_eligible_for_hero(state.hero_name, opt.offer_kind, opt.item_key):
            pool_warnings.append(f"{opt.display_name} ({opt.offer_kind}) is not in {state.hero_name}'s Valve shop pool")
        if opt.offer_kind == "enchantment_scroll":
            opt.base_cost = float(kb.scroll_cost(opt.affix_level or 2, discount_pct=0.0))
            if opt.effective_cost <= 0:
                opt.effective_cost = kb.scroll_cost(opt.affix_level or 2, discount_pct=opt.discount_pct)
        else:
            if opt.base_cost <= 0:
                opt.base_cost = float(info.get("cost", 0) or 0)
            if opt.effective_cost <= 0:
                opt.effective_cost = kb.remaining_cost(
                    opt.item_key,
                    state.owned_items,
                    opt.discount_pct,
                    offer_kind=opt.offer_kind,
                    affix_level=opt.affix_level,
                )

        wpa, src = kb.lookup_wpa(state.hero_name, state.round_number, opt.offer_kind, opt.item_key, opt.affix_key)
        opt.wpa_pct = wpa
        opt.wpa_source = src
        opt.affordable = opt.effective_cost <= state.gold
        opt.wpa_per_1k = round(wpa / (opt.effective_cost / 1000.0), 2) if opt.effective_cost > 0 else wpa
        scored.append(opt)

    scored.sort(key=lambda o: (o.affordable, o.wpa_pct), reverse=True)
    affordable_opts = [o for o in scored if o.affordable and o.wpa_pct > 0]

    # 2. Best feasible gold- & slot-constrained bundle with diminishing returns + symmetric gold hurdle
    primary_aff = [o for o in affordable_opts if o.offer_kind != "shop_item_component"]
    top_aff = (primary_aff if primary_aff else affordable_opts)[:10]
    if top_aff:
        arr_wpa = np.array([o.wpa_pct for o in top_aff], dtype=np.float64)
        arr_cost = np.array([o.effective_cost for o in top_aff], dtype=np.float64)
        arr_slot = np.array(
            [
                o.offer_kind in ("shop_item_header", "limited_time_offer")
                and not any(c in owned_set for c in json.loads(kb.resolve_item(o.item_key).get("components_json") or "[]"))
                for o in top_aff
            ],
            dtype=bool,
        )
        arr_keys = [o.item_key for o in top_aff]
        best_bundle_ev, best_bundle_cost, best_idx = solve_best_bundle_from_arrays(
            arr_wpa, arr_cost, arr_slot, float(state.gold), free_inv_slots, buy_gold_hurdle, keys=arr_keys
        )
        best_bundle = [top_aff[i] for i in best_idx]
    else:
        best_bundle_ev = 0.0
        best_bundle_cost = 0.0
        best_bundle = []

    # 3. Apples-to-apples Monte Carlo Reroll EV Simulation (multi-item bundles + sequential free-reroll stopping + exact WOR)
    reroll_gold_cost = 0 if state.free_rerolls > 0 else state.reroll_cost
    can_reroll = state.gold >= reroll_gold_cost
    rng = np.random.default_rng(seed)

    # Replacement-card continuation value when buying a shop_item_header and keeping leftover gold
    replacement_bonus_wpa = 0.0
    bought_headers = [o for o in best_bundle if o.offer_kind == "shop_item_header"]
    gold_left_after_buy = state.gold - int(best_bundle_cost)

    sim_state = ShopState(
        hero_name=state.hero_name,
        round_number=state.round_number,
        gold=state.gold,
        reroll_cost=state.reroll_cost,
        free_rerolls=state.free_rerolls,
        shop_columns=state.shop_columns,
        owned_items=list(state.owned_items),
        seen_passed_items=list(state.seen_passed_items) + [o.item_key for o in scored if o.offer_kind == "shop_item_header"],
        skipped_affordable_items=list(state.skipped_affordable_items)
        + [o.item_key for o in scored if o.offer_kind == "shop_item_header" and o.affordable],
        item_pool_override=state.item_pool_override,
    )

    reroll_ev_wpa = 0.0
    prob_beats_current = 0.0
    top_reroll_targets: list[tuple[str, float, float, float]] = []

    if can_reroll or (bought_headers and gold_left_after_buy >= 500):
        candidates, probs = kb.get_weighted_pool(sim_state, is_reroll=True)
        if len(candidates) > 0:
            cand_wpa = np.array(
                [kb.lookup_wpa(state.hero_name, state.round_number, "shop_item_header", c)[0] for c in candidates],
                dtype=np.float64,
            )
            cand_cost = np.array(
                [kb.remaining_cost(c, state.owned_items, 0.0) for c in candidates],
                dtype=np.float64,
            )
            cand_slot = np.array(
                [
                    not any(cp in owned_set for cp in json.loads(kb.resolve_item(c).get("components_json") or "[]"))
                    for c in candidates
                ],
                dtype=bool,
            )
            disc_pct = float(kb.params.get("m_flPriceDiscount", 20.0))

            # Estimate replacement card bonus on BUY if a card slot opens up with leftover gold
            if bought_headers and gold_left_after_buy >= 500:
                rem_slots_after_buy = max(1, free_inv_slots - len(bought_headers))
                # Expected positive marginal gain of 1 replacement draw with diminishing factor (0.72 * wpa - gold_hurdle)
                aff_rep = (cand_cost <= gold_left_after_buy) & (cand_wpa > 0)
                if np.any(aff_rep) and rem_slots_after_buy > 0:
                    marg_gain = np.maximum(0.0, 0.72 * cand_wpa - (cand_cost / 100.0) * buy_gold_hurdle)
                    replacement_bonus_wpa = float(np.sum(probs[aff_rep] * marg_gain[aff_rep])) * min(2, len(bought_headers)) * 0.5
                    best_bundle_ev += replacement_bonus_wpa

            if can_reroll:
                gold_after = float(state.gold - reroll_gold_cost)
                k_cols = min(state.shop_columns, len(candidates))
                roll_evs = np.zeros(n_mc, dtype=np.float64)
                hit_counts = np.zeros(len(candidates), dtype=np.int64)

                for s in range(n_mc):
                    draw = sequential_wor_draw(probs, k_cols, rng)
                    hit_counts[draw] += 1
                    disc_idx = int(rng.integers(0, k_cols))
                    d_wpas = cand_wpa[draw]
                    d_costs = cand_cost[draw].copy()
                    d_costs[disc_idx] *= 1.0 - disc_pct / 100.0
                    d_slots = cand_slot[draw]
                    ev_s, _, _ = solve_best_bundle_from_arrays(
                        d_wpas, d_costs, d_slots, gold_after, free_inv_slots, buy_gold_hurdle
                    )
                    roll_evs[s] = ev_s

                # Sequential optimal stopping across remaining FREE rerolls (up to 3 chained rolls!)
                # V_1 = E[roll_ev]; V_m = E[max(roll_ev, V_{m-1})]
                n_free_chain = min(max(1, state.free_rerolls), 3) if state.free_rerolls > 0 else 1
                v_cont = float(roll_evs.mean())
                for _ in range(1, n_free_chain):
                    v_cont = float(np.mean(np.maximum(roll_evs, v_cont)))

                gold_burn_pen = (reroll_gold_cost / 100.0) * reroll_gold_burn
                reroll_ev_wpa = v_cont - gold_burn_pen
                prob_beats_current = float(np.mean((roll_evs - gold_burn_pen) > max(best_bundle_ev, 0.01)))

                # Exact empirical without-replacement hit probabilities from MC draws!
                emp_p_hit = hit_counts.astype(np.float64) / float(n_mc)
                for i in np.argsort(-(emp_p_hit * np.maximum(cand_wpa, 0.01)))[:6]:
                    if cand_cost[i] <= gold_after and emp_p_hit[i] > 0:
                        top_reroll_targets.append(
                            (
                                kb.resolve_item(candidates[i])["display_name"],
                                round(100.0 * float(emp_p_hit[i]), 1),
                                round(float(cand_wpa[i]), 2),
                                float(cand_cost[i]),
                            )
                        )

    # 4. Pinning advice (compare best unaffordable item vs empirical clean Act pinning WPA)
    unaffordable_high = [o for o in scored if not o.affordable and o.offer_kind == "shop_item_header" and o.wpa_pct > 0.5]
    pin_penalty = kb.meta_pin_wpa.get(act, -0.5)
    pin_advice = None
    if unaffordable_high:
        top_u = unaffordable_high[0]
        net_pin = top_u.wpa_pct + min(0.0, pin_penalty)
        pin_advice = {
            "item": top_u.display_name,
            "item_wpa_pct": top_u.wpa_pct,
            "shortfall_gold": int(top_u.effective_cost - state.gold),
            "empirical_pin_act_wpa_pct": round(pin_penalty, 2),
            "recommend_pin": net_pin > 1.0 and state.shop_columns >= 4,
        }

    # 5. Overall Recommendation (BUY vs REROLL vs PASS/SAVE on symmetric net EV scale!)
    if best_bundle_ev > max(reroll_ev_wpa, 0.05):
        rec_action = "BUY"
        rec_detail = (
            " + ".join(f"{o.display_name} ({int(o.effective_cost)}g, {o.wpa_pct:+.2f}% WPA)" for o in best_bundle)
            + f" [net EV {best_bundle_ev:+.2f}% after gold hurdle]"
        )
    elif can_reroll and reroll_ev_wpa > max(best_bundle_ev, 0.05):
        rec_action = "FREE REROLL" if reroll_gold_cost == 0 else "REROLL"
        rec_detail = (
            f"Expected net roll EV {reroll_ev_wpa:+.2f}% WPA "
            f"({100*prob_beats_current:.0f}% chance to beat current best, cost {reroll_gold_cost}g)"
        )
    else:
        rec_action = "PASS / SAVE GOLD"
        rec_detail = (
            f"Saving gold beats spending (best buy net EV {best_bundle_ev:+.2f}%, "
            f"reroll net EV {reroll_ev_wpa:+.2f}%; Act {act} gold hurdle {buy_gold_hurdle:.3f}%/100g)."
        )

    return {
        "recommendation": rec_action,
        "detail": rec_detail,
        "pool_warnings": pool_warnings,
        "scored_offers": scored,
        "best_bundle": best_bundle,
        "best_bundle_wpa_pct": round(best_bundle_ev, 2),
        "best_bundle_cost": int(best_bundle_cost),
        "replacement_bonus_wpa_pct": round(replacement_bonus_wpa, 2),
        "buy_gold_hurdle_per_100g_pct": round(buy_gold_hurdle, 4),
        "reroll_gold_burn_per_100g_pct": round(reroll_gold_burn, 4),
        "reroll_gold_cost": reroll_gold_cost,
        "reroll_ev_wpa_pct": round(reroll_ev_wpa, 2),
        "prob_reroll_beats_current_pct": round(100.0 * prob_beats_current, 1),
        "top_reroll_targets": top_reroll_targets,
        "pin_advice": pin_advice,
    }


def print_simulation_report(state: ShopState, res: dict[str, Any]) -> None:
    print("=" * 78)
    print(
        f"MIDWAY OF MADNESS SHOP SIMULATOR | Hero: {state.hero_name} | "
        f"Round {state.round_number} | Gold: {state.gold}g | "
        f"Reroll: {'FREE (' + str(state.free_rerolls) + ')' if state.free_rerolls > 0 else str(state.reroll_cost) + 'g'} | "
        f"Slots: {state.shop_columns}"
    )
    if state.owned_items:
        print(f"Owned items: {', '.join(state.owned_items)}")
    print("=" * 78)
    print(f"\n>>> RECOMMENDATION: {res['recommendation']}")
    print(f"    {res['detail']}\n")
    if res.get("pool_warnings"):
        print("HERO POOL WARNINGS:")
        for w in res["pool_warnings"]:
            print(f"  [!] {w}")
        print()

    print("OFFERED OPTIONS (ranked by Affordability & Expected WPA):")
    print(f"  {'Kind':20s} {'Item':28s} {'Cost':>7s} {'Aff?':>5s} {'WPA%':>7s} {'WPA/1k':>7s} {'Actual':>8s}  Source")
    print("  " + "-" * 96)
    for o in res["scored_offers"]:
        act_str = "-"
        if o.actually_bought is not None:
            act_str = "BOUGHT" if o.actually_bought else ("PINNED" if o.actually_locked else "passed")
        print(
            f"  {o.offer_kind:20s} {o.display_name[:28]:28s} {int(o.effective_cost):6d}g "
            f"{'YES' if o.affordable else 'no':>5s} {o.wpa_pct:+6.2f}% {o.wpa_per_1k:+6.2f}% {act_str:>8s}  {o.wpa_source}"
        )

    print(
        f"\nREROLL MONTE CARLO (exact WOR draws, cost={res['reroll_gold_cost']}g, "
        f"burn={res['reroll_gold_burn_per_100g_pct']:.3f}%/100g, buy_hurdle={res['buy_gold_hurdle_per_100g_pct']:.3f}%/100g):\n"
        f"  Expected Net Reroll EV: {res['reroll_ev_wpa_pct']:+.2f}% WPA | "
        f"Chance to beat current best: {res['prob_reroll_beats_current_pct']:.1f}%"
    )
    if res["top_reroll_targets"]:
        print("  Top affordable targets in your weighted pool (exact WOR hit prob):")
        for name, phit, wpa, cost in res["top_reroll_targets"]:
            print(f"    - {name:28s} | P(roll)={phit:5.1f}% | WPA={wpa:+5.2f}% | cost={int(cost)}g")

    if res["pin_advice"]:
        pa = res["pin_advice"]
        verdict = "PIN" if pa["recommend_pin"] else "DON'T PIN (slot-lock trap)"
        print(
            f"\nPINNING CHECK: {pa['item']} ({pa['item_wpa_pct']:+.2f}% WPA, short {pa['shortfall_gold']}g) -> "
            f"{verdict} (Act empirical pin WPA: {pa['empirical_pin_act_wpa_pct']:+.2f}%)"
        )
    print("=" * 78)


def load_replay_shop_state(data_dir: Path, kb: ShopKnowledgeBase, match_id: int, slot: int, round_num: int) -> ShopState:
    """Load an exact historical pre-shop state from Parquet batches (single query, pre-shop reroll state)."""
    cols_df = run_duckdb_csv(data_dir, "SELECT column_name FROM (DESCRIBE player_round_states)")
    prs_cols = set(cols_df["column_name"].astype(str).tolist())
    has_start_rr = "free_rerolls_start" in prs_cols and "reroll_cost_start" in prs_cols
    start_rr_sql = (
        "prs.free_rerolls_start, prs.reroll_cost_start,"
        if has_start_rr
        else "NULL::INT AS free_rerolls_start, NULL::INT AS reroll_cost_start,"
    )

    prs_sql = f"""
    WITH shop_rolls AS (
        SELECT match_id, round_number, slot, count(DISTINCT roll_number)::INT AS n_rolls
        FROM shop_offers
        WHERE match_id = {int(match_id)} AND slot = {int(slot)}
        GROUP BY 1, 2, 3
    ),
    seq AS (
        SELECT
            prs.round_number,
            prs.hero_name,
            prs.offer_gold_start,
            {start_rr_sql}
            prs.reroll_cost_end,
            prs.free_rerolls_end,
            prs.rerolls_purchased,
            lag(prs.reroll_cost_end) OVER (PARTITION BY prs.match_id, prs.slot ORDER BY prs.round_number) AS prev_reroll_cost_end,
            lag(prs.rerolls_purchased) OVER (PARTITION BY prs.match_id, prs.slot ORDER BY prs.round_number) AS prev_rerolls_purchased,
            greatest(0, coalesce(sr.n_rolls, 0) - 1)::INT AS exact_rerolls_in_offer,
            p.max_shop_columns,
            prs.item_pool_ids_start_json,
            lag(prs.inventory_after_offer_json) OVER (PARTITION BY prs.match_id, prs.slot ORDER BY prs.round_number) AS prev_inv_json
        FROM player_round_states prs
        JOIN players p ON prs.match_id = p.match_id AND prs.slot = p.slot
        LEFT JOIN shop_rolls sr ON prs.match_id = sr.match_id AND prs.round_number = sr.round_number AND prs.slot = sr.slot
        WHERE prs.match_id = {int(match_id)} AND prs.slot = {int(slot)}
    )
    SELECT * FROM seq WHERE round_number = {int(round_num)}
    """
    prs = run_duckdb_csv(data_dir, prs_sql)
    if prs.empty:
        raise SystemExit(f"No shop visit found for match={match_id}, slot={slot}, round={round_num}")
    row = prs.iloc[0]

    owned = parse_inventory_item_names(row["prev_inv_json"] if pd.notna(row["prev_inv_json"]) else None)

    pool_override: list[str] | None = None
    if pd.notna(row["item_pool_ids_start_json"]):
        pool_ids = json.loads(row["item_pool_ids_start_json"])
        if pool_ids:
            pool_override = [kb.resolve_item(int(iid))["internal_name"] for iid in pool_ids]

    # Use exact pre-shop free_rerolls_start / reroll_cost_start when present; otherwise reconstruct pre-shop values
    if pd.notna(row["free_rerolls_start"]):
        pre_free_rr = int(row["free_rerolls_start"])
    else:
        rr_tot = int(row["exact_rerolls_in_offer"] or 0)
        paid_this_rnd = max(0, int(row["rerolls_purchased"] or 0) - int(row["prev_rerolls_purchased"] or 0))
        free_used = max(0, rr_tot - paid_this_rnd)
        pre_free_rr = int(row["free_rerolls_end"] or 0) + free_used

    if pd.notna(row["reroll_cost_start"]):
        pre_rr_cost = int(row["reroll_cost_start"])
    elif pd.notna(row["prev_reroll_cost_end"]) and int(row["prev_reroll_cost_end"]) > 0:
        pre_rr_cost = int(row["prev_reroll_cost_end"])
    else:
        pre_rr_cost = int(row["reroll_cost_end"] or 100)

    offers_sql = f"""
    SELECT
        s.roll_number,
        s.offer_kind,
        s.item_id,
        s.price_discount,
        s.affix_id,
        s.affix_level,
        s.bought,
        s.locked
    FROM shop_offers s
    WHERE s.match_id = {int(match_id)} AND s.slot = {int(slot)} AND s.round_number = {int(round_num)}
    ORDER BY s.roll_number, s.offer_kind, s.card_slot, s.component_index
    """
    odf = run_duckdb_csv(data_dir, offers_sql)
    offers: list[ShopCardOption] = []
    if not odf.empty:
        first_roll = int(odf["roll_number"].min())
        for _, r in odf[odf["roll_number"] == first_roll].iterrows():
            info = kb.resolve_item(int(r["item_id"]))
            aff_key = None
            aff_disp = None
            if int(r["affix_id"]) > 0:
                ai = kb.resolve_item(int(r["affix_id"]))
                aff_key = ai["internal_name"]
                aff_disp = ai["display_name"]
            offers.append(
                ShopCardOption(
                    offer_kind=str(r["offer_kind"]),
                    item_key=info["internal_name"],
                    display_name=info["display_name"],
                    base_cost=float(info.get("cost", 0) or 0),
                    discount_pct=float(r["price_discount"] or 0.0),
                    affix_key=aff_key,
                    affix_display=aff_disp,
                    affix_level=int(r["affix_level"] or 0),
                    actually_bought=bool(r["bought"]),
                    actually_locked=bool(r["locked"]),
                )
            )

    return ShopState(
        hero_name=str(row["hero_name"]),
        round_number=round_num,
        gold=int(row["offer_gold_start"] or 0),
        reroll_cost=pre_rr_cost,
        free_rerolls=pre_free_rr,
        shop_columns=int(row["max_shop_columns"] or 3),
        owned_items=owned,
        item_pool_override=pool_override,
        offers=offers,
    )


def backtest_simulator(
    data_dir: Path,
    kb: ShopKnowledgeBase,
    *,
    n_samples: int = 800,
    n_mc: int = 300,
    seed: int = 42,
) -> dict[str, Any]:
    """Offline held-out replay backtest testing whether simulator-aligned decisions predict winning.

    Samples historical shop visits, evaluates `evaluate_shop` strictly from pre-shop state,
    and compares confounder-adjusted Stage-1 OOF win residuals between aligned vs. misaligned
    player actions (with match-clustered standard errors & two-sided p-value).
    """
    from wpa_core import build_prs_sql, fit_and_score_baseline

    # Pull a clean sample of matches (deterministic hash modulo to keep backtest fast & reproducible)
    has_od = len(list((data_dir / "parquet").glob("batch_*/opendota_players.parquet"))) > 0
    prs_sql = build_prs_sql(use_od=has_od, use_shop_offers=True, include_prev_inv=True)
    prs_df = run_duckdb_csv(data_dir, prs_sql)
    if prs_df.empty:
        raise SystemExit("No player_round_states found for backtest.")

    p0, _ = fit_and_score_baseline(prs_df)
    prs_df["p0_win"] = p0
    prs_df["win_resid"] = prs_df["radiant_win"].to_numpy(dtype=np.float64) - p0

    valid = prs_df[
        prs_df["has_shop_offer"].fillna(False).astype(bool)
        & (~prs_df["is_minigame_round"].fillna(False).astype(bool))
        & prs_df["win_resid"].notna()
    ].copy()
    if valid.empty:
        raise SystemExit("No valid shop visits for backtest.")

    rng = np.random.default_rng(seed)
    sample_n = min(n_samples, len(valid))
    sample_visits = valid.sample(n=sample_n, random_state=seed).reset_index(drop=True)
    m_ids = sorted(int(x) for x in sample_visits["match_id"].unique())
    m_in = ", ".join(str(x) for x in m_ids)

    offers_df = run_duckdb_csv(
        data_dir,
        f"""
        SELECT match_id, round_number, slot, roll_number, offer_kind, item_id,
               price_discount, affix_id, affix_level, bought, locked
        FROM shop_offers
        WHERE match_id IN ({m_in})
        """,
    )
    offer_groups = {
        k: g for k, g in offers_df.groupby(["match_id", "round_number", "slot"], sort=False)
    }

    records: list[dict[str, Any]] = []
    for i, row in sample_visits.iterrows():
        key = (int(row["match_id"]), int(row["round_number"]), int(row["slot"]))
        g = offer_groups.get(key)
        if g is None or g.empty:
            continue
        first_roll = int(g["roll_number"].min())
        first_g = g[g["roll_number"] == first_roll]
        actual_rerolled = int(g["roll_number"].nunique()) > 1
        actual_bought_keys = {
            kb.resolve_item(int(r["item_id"]))["internal_name"]
            for _, r in first_g[first_g["bought"] == True].iterrows()  # noqa: E712
        }
        actual_bought_any = len(actual_bought_keys) > 0

        offers: list[ShopCardOption] = []
        for _, r in first_g.iterrows():
            info = kb.resolve_item(int(r["item_id"]))
            aff_key = kb.resolve_item(int(r["affix_id"]))["internal_name"] if int(r["affix_id"]) > 0 else None
            offers.append(
                ShopCardOption(
                    offer_kind=str(r["offer_kind"]),
                    item_key=info["internal_name"],
                    display_name=info["display_name"],
                    base_cost=float(info.get("cost", 0) or 0),
                    discount_pct=float(r["price_discount"] or 0.0),
                    affix_key=aff_key,
                    affix_level=int(r["affix_level"] or 0),
                )
            )

        owned = parse_inventory_item_names(row["prev_inv_json"] if pd.notna(row.get("prev_inv_json")) else None)
        state = ShopState(
            hero_name=str(row["hero_name"]),
            round_number=int(row["round_number"]),
            gold=int(row["offer_gold_start"] or 0),
            reroll_cost=100,
            free_rerolls=0,
            shop_columns=int(row["max_shop_columns"] or 3),
            owned_items=owned,
            offers=offers,
        )
        res = evaluate_shop(kb, state, n_mc=n_mc, seed=seed + int(i))
        rec = res["recommendation"]
        rec_bundle_keys = {o.item_key for o in res["best_bundle"]}

        if rec == "BUY":
            aligned = len(actual_bought_keys & rec_bundle_keys) > 0
        elif rec in ("REROLL", "FREE REROLL"):
            aligned = actual_rerolled
        else:
            aligned = (not actual_bought_any) and (not actual_rerolled)

        records.append(
            {
                "match_id": int(row["match_id"]),
                "rec": rec,
                "aligned": aligned,
                "radiant_win": float(row["radiant_win"]),
                "win_resid": float(row["win_resid"]),
            }
        )

    bt_df = pd.DataFrame(records)
    if bt_df.empty:
        return {"n_evaluated": 0}

    from wpa_core import aggregate_wpa_clustered

    bt_df["all_grp"] = "overall"
    agg_all, _ = aggregate_wpa_clustered(
        bt_df, ["all_grp"], flag_col="aligned", shrink_k=0.0, cluster_col="match_id"
    )
    agg_rec, _ = aggregate_wpa_clustered(
        bt_df, ["rec"], flag_col="aligned", shrink_k=0.0, cluster_col="match_id"
    )
    r0 = agg_all.iloc[0]
    wpa_diff = float(r0["wpa_raw_pct"]) if pd.notna(r0["wpa_raw_pct"]) else 0.0
    se = float(r0["se_pct"]) if pd.notna(r0["se_pct"]) and float(r0["se_pct"]) > 0 else float("nan")
    z = wpa_diff / se if (not math.isnan(se) and se > 0) else 0.0
    p_val = 2.0 * (1.0 - float(normal_cdf(abs(z))))

    by_rec = []
    for _, rr in agg_rec.iterrows():
        by_rec.append(
            {
                "recommendation": str(rr["rec"]),
                "n": int(rr["offers"]),
                "alignment_pct": float(rr["buy_rate_pct"]),
                "aligned_minus_misaligned_wpa_pp": float(rr["wpa_raw_pct"]) if pd.notna(rr["wpa_raw_pct"]) else None,
                "se_pp": float(rr["se_pct"]) if pd.notna(rr["se_pct"]) else None,
            }
        )
    return {
        "n_evaluated": int(len(bt_df)),
        "n_matches": int(bt_df["match_id"].nunique()),
        "alignment_rate_pct": float(r0["buy_rate_pct"]),
        "aligned_minus_misaligned_wpa_pp": round(wpa_diff, 2),
        "cluster_se_pp": round(se, 2) if not math.isnan(se) else None,
        "z_stat": round(z, 2),
        "p_value": round(p_val, 4),
        "by_recommendation": by_rec,
    }


def run_interactive(kb: ShopKnowledgeBase) -> None:
    print("Midway of Madness Interactive Shop Simulator (type Ctrl+C to quit)\n")
    hero = input("Hero (e.g. legion_commander, muerta, venomancer): ").strip() or "legion_commander"
    rnd = int(input("Upcoming Round (2..14): ").strip() or "6")
    gold = int(input("Current Gold: ").strip() or "3000")
    reroll_cost = int(input("Current Reroll Cost (default 100): ").strip() or "100")
    free_rerolls = int(input("Free Rerolls Remaining (default 0): ").strip() or "0")
    cols = int(input("Shop Columns (3 or 4, default 3): ").strip() or "3")
    owned_raw = input("Owned items/components comma-separated (optional): ").strip()
    offers_raw = input("Shop item cards comma-separated (e.g. black_king_bar,mjollnir,assault): ").strip()
    lto_raw = input("Limited-time offer (optional): ").strip()

    offers: list[ShopCardOption] = []
    for tok in [x.strip() for x in offers_raw.split(",") if x.strip()]:
        info = kb.resolve_item(tok)
        offers.append(ShopCardOption("shop_item_header", info["internal_name"], info["display_name"], float(info.get("cost", 0))))
    if lto_raw:
        info = kb.resolve_item(lto_raw)
        offers.append(ShopCardOption("limited_time_offer", info["internal_name"], info["display_name"], float(info.get("cost", 0)), discount_pct=20.0))

    state = ShopState(
        hero_name=kb.normalize_hero(hero),
        round_number=rnd,
        gold=gold,
        reroll_cost=reroll_cost,
        free_rerolls=free_rerolls,
        shop_columns=cols,
        owned_items=[x.strip() for x in owned_raw.split(",") if x.strip()],
        offers=offers,
    )
    res = evaluate_shop(kb, state)
    print_simulation_report(state, res)


def main() -> None:
    parser = argparse.ArgumentParser(description="Midway of Madness Shop Decision Simulator & Backtester.")
    parser.add_argument("--data-dir", type=Path, default=Path("output"), help="Data root (default: output/).")
    parser.add_argument("--wpa-dir", type=Path, default=Path("output/wpa"), help="Directory with WPA CSVs (default: output/wpa/).")
    parser.add_argument("--interactive", action="store_true", help="Launch interactive shop advisor prompt.")
    parser.add_argument("--backtest", action="store_true", help="Run offline held-out replay backtest of simulator alignment.")
    parser.add_argument("--backtest-samples", type=int, default=800, help="Number of historical shop visits to backtest (default: 800).")
    parser.add_argument("--from-replay", type=int, default=None, help="Audit a real historical shop visit by match_id.")
    parser.add_argument("--slot", type=int, default=0, help="Player slot (0..3) when using --from-replay.")
    parser.add_argument("--hero", type=str, default="legion_commander", help="Hero name for manual simulation.")
    parser.add_argument("--round", type=int, default=6, help="Upcoming round number (2..14).")
    parser.add_argument("--gold", type=int, default=3500, help="Available gold.")
    parser.add_argument("--reroll-cost", type=int, default=120, help="Current reroll gold cost.")
    parser.add_argument("--free-rerolls", type=int, default=0, help="Free rerolls remaining.")
    parser.add_argument("--columns", type=int, default=3, help="Shop columns (3 or 4).")
    parser.add_argument("--owned", type=str, default="", help="Comma-separated owned items/components.")
    parser.add_argument("--offers", type=str, default="black_king_bar,mjollnir,assault", help="Comma-separated shop item cards.")
    parser.add_argument("--lto", type=str, default="", help="Optional limited-time offer item (20%% discount).")
    parser.add_argument("--mc-samples", type=int, default=2000, help="Monte Carlo reroll simulations (default: 2000).")
    args = parser.parse_args()

    kb = ShopKnowledgeBase(wpa_dir=args.wpa_dir)
    if args.interactive:
        run_interactive(kb)
        return
    if args.backtest:
        bt = backtest_simulator(args.data_dir, kb, n_samples=args.backtest_samples)
        print(json.dumps(bt, indent=2))
        return

    if args.from_replay is not None:
        state = load_replay_shop_state(args.data_dir, kb, args.from_replay, args.slot, args.round)
    else:
        offers: list[ShopCardOption] = []
        for idx, tok in enumerate([x.strip() for x in args.offers.split(",") if x.strip()]):
            info = kb.resolve_item(tok)
            offers.append(
                ShopCardOption(
                    offer_kind="shop_item_header",
                    item_key=info["internal_name"],
                    display_name=info["display_name"],
                    base_cost=float(info.get("cost", 0)),
                    discount_pct=20.0 if idx == 0 else 0.0,
                )
            )
        if args.lto:
            info = kb.resolve_item(args.lto)
            offers.append(
                ShopCardOption(
                    offer_kind="limited_time_offer",
                    item_key=info["internal_name"],
                    display_name=info["display_name"],
                    base_cost=float(info.get("cost", 0)),
                    discount_pct=20.0,
                )
            )
        state = ShopState(
            hero_name=kb.normalize_hero(args.hero),
            round_number=args.round,
            gold=args.gold,
            reroll_cost=args.reroll_cost,
            free_rerolls=args.free_rerolls,
            shop_columns=args.columns,
            owned_items=[x.strip() for x in args.owned.split(",") if x.strip()],
            offers=offers,
        )

    res = evaluate_shop(kb, state, n_mc=args.mc_samples)
    print_simulation_report(state, res)


if __name__ == "__main__":
    main()
