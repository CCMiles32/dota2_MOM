"""Confounder-Adjusted, Round-Conditioned Win Probability Added (WPA) Engine for Midway of Madness.

Methodology:
  1. Stage 1 — Match-Grouped Out-of-Fold Pre-Shop Baseline Win Probability Model p0(X):
     Uses `wpa_core.fit_and_score_baseline` with categorical difficulty buckets (1..10, 11-12,
     13-15, 16-20, 21+), categorical round indicators (2..15), teammate hero composition,
     team lives, cumulative prior deaths, boss/room indicators, build_num control, and explicit
     missingness indicators for rank_tier/party_size. Strictly excludes R1 zero-NW, R5/R10
     minigames, and R15/R16 no-shop transitions from shop baseline fitting.
  2. Stage 2 — Positivity-Filtered, Overlap-Weighted, Cluster-Robust Empirical-Bayes WPA:
     Executed inside chunked DuckDB SQL so even 66M+ shop offers run in ~20s with <3 GB RAM:
     - Computes exact remaining gold cost after crediting already-owned components (`prev_inv_json`)
       and applies Valve's exact enchantment scroll costs (500/1000/1600/2400g * discount).
     - Enforces positivity (`remaining_cost <= offer_gold_start`) by default (`--include-unaffordable`
       to disable) and applies overlap-weighted propensity adjustment conditioning on offer cost,
       cost/gold ratio, choice-set size, round, and difficulty (`--no-propensity-adjust` to disable).
     - Computes exact match-clustered sandwich standard errors (plus account-cluster sensitivity check)
       and DerSimonian-Laird Method-of-Moments Empirical-Bayes shrinkage (`--shrink-k` to override).
     - Computes deduplicated, item-adjusted Augment WPA (`WPA(item + affix) - WPA(item)`), and
       filters AFK non-picks on forced-pick Event NPCs (full parity with `export_dashboard_data.py`).

Outputs (written to --out-dir, default output/wpa/):
  - baseline_model.json
  - shop_wpa_global.csv        / .parquet
  - shop_wpa_by_act.csv        / .parquet
  - shop_wpa_by_round.csv      / .parquet
  - shop_wpa_by_hero_act.csv   / .parquet
  - augment_wpa.csv            / .parquet
  - souvenir_npc_wpa.csv       / .parquet
  - meta_decisions_wpa.csv
  - context_wpa.csv            / .parquet   (WPA of an offer given something the player already owns)
  - context_wpa.json                         (compact copy published next to the dashboard)

Context WPA ("given what you own"):
  The same Stage-2 estimator, grouped additionally by one thing the player held going into the
  shop: an item in the previous round's inventory, an augment socketed on one of those items, or a
  souvenir picked or bought in an earlier round. Each (hero, offer, owned thing) cell is shrunk
  toward that hero's overall WPA for the offer, so thin cells stay close to the general number.
  `lift_pct` is the shrunk difference from the hero's overall WPA. Pass --no-context to skip it.

Usage:
  python3 analysis/shop_wpa.py --data-dir output
"""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from wpa_core import (
    FORCED_PICK_NPCS,
    REPO_ROOT,
    aggregate_wpa_clustered,
    aggregate_wpa_from_stats,
    build_baseline_features,
    build_item_component_credit_df,
    build_prs_sql,
    compute_auc,
    fit_and_score_baseline,
    fit_l2_logistic,
    fit_shop_propensity_model,
    load_scroll_costs,
    parse_inventory_item_names,
    run_duckdb_csv,
    safe_matmul,
    score_shop_propensity_sql,
    scroll_cost_sql_expr,
    sigmoid,
    sql_esc_path,
    write_table_csv_and_parquet,
)

__all__ = [
    "REPO_ROOT",
    "FORCED_PICK_NPCS",
    "aggregate_wpa",
    "build_baseline_features",
    "build_prs_sql",
    "compute_auc",
    "fit_and_score_baseline",
    "fit_l2_logistic",
    "run_duckdb_csv",
    "safe_matmul",
    "sigmoid",
    "write_table_csv_and_parquet",
]

CLUSTER_SUM_COLS: dict[str, str] = {
    "_n_cl": "sum",
    "_n": "sum",
    "_nb": "sum",
    "_np": "sum",
    "_w_b": "sum",
    "_w_p": "sum",
    "_wb": "sum",
    "_wp": "sum",
    "_rb": "sum",
    "_rp": "sum",
    "_wb2": "sum",
    "_wp2": "sum",
    "_rb2": "sum",
    "_rp2": "sum",
    "_rb_wb": "sum",
    "_rp_wp": "sum",
    "_rb_rp": "sum",
    "_rb_wp": "sum",
    "_rp_wb": "sum",
    "_wb_wp": "sum",
}

CLUSTER_SQL_SELECT = """
    count(*)::DOUBLE AS _n_cl,
    sum(m_n)::DOUBLE AS _n,
    sum(m_nb)::DOUBLE AS _nb,
    sum(m_np)::DOUBLE AS _np,
    sum(m_w_b)::DOUBLE AS _w_b,
    sum(m_w_p)::DOUBLE AS _w_p,
    sum(m_wb)::DOUBLE AS _wb,
    sum(m_wp)::DOUBLE AS _wp,
    sum(m_rb)::DOUBLE AS _rb,
    sum(m_rp)::DOUBLE AS _rp,
    sum(m_w_b * m_w_b)::DOUBLE AS _wb2,
    sum(m_w_p * m_w_p)::DOUBLE AS _wp2,
    sum(m_rb * m_rb)::DOUBLE AS _rb2,
    sum(m_rp * m_rp)::DOUBLE AS _rp2,
    sum(m_rb * m_w_b)::DOUBLE AS _rb_wb,
    sum(m_rp * m_w_p)::DOUBLE AS _rp_wp,
    sum(m_rb * m_rp)::DOUBLE AS _rb_rp,
    sum(m_rb * m_w_p)::DOUBLE AS _rb_wp,
    sum(m_rp * m_w_b)::DOUBLE AS _rp_wb,
    sum(m_w_b * m_w_p)::DOUBLE AS _wb_wp
"""


def aggregate_wpa(
    df: pd.DataFrame,
    group_cols: list[str],
    flag_col: str = "bought",
    prior_map: dict[tuple[Any, ...], float] | None = None,
    prior_key_cols: list[str] | None = None,
    shrink_k: float | None = None,
    min_offers: int = 1,
    cluster_col: str = "match_id",
    propensity_col: str | None = None,
    resid_col: str = "win_resid",
) -> pd.DataFrame:
    """Backward-compatible wrapper returning the cluster-robust EB WPA DataFrame."""
    out, _ = aggregate_wpa_clustered(
        df=df,
        group_cols=group_cols,
        flag_col=flag_col,
        prior_map=prior_map,
        prior_key_cols=prior_key_cols,
        shrink_k=shrink_k,
        min_offers=min_offers,
        cluster_col=cluster_col,
        propensity_col=propensity_col,
        resid_col=resid_col,
    )
    return out


def _collapse(parts: list[pd.DataFrame], group_cols: list[str], extra_sums: dict[str, str] | None = None) -> pd.DataFrame:
    if not parts:
        return pd.DataFrame()
    df = pd.concat(parts, ignore_index=True)
    if df.empty or len(parts) == 1:
        return df
    spec = {**CLUSTER_SUM_COLS, **(extra_sums or {})}
    spec = {k: v for k, v in spec.items() if k in df.columns}
    return df.groupby(group_cols, dropna=False, sort=False, as_index=False).agg(spec)


def _adjust_aug_stats_for_item(
    aug_stats: pd.DataFrame,
    item_wpa_map: dict[tuple[str, str], float],
    item_buyrate_map: dict[tuple[str, str], float],
) -> pd.DataFrame:
    if aug_stats.empty or "item_key" not in aug_stats.columns:
        return aug_stats
    df = aug_stats.copy()
    keys = list(zip(df["offer_kind"].astype(str).tolist(), df["item_key"].astype(str).tolist()))
    delta = np.array([item_wpa_map.get(k, 0.0) for k in keys], dtype=np.float64)
    p_bar = np.array([item_buyrate_map.get(k, 0.5) for k in keys], dtype=np.float64)
    cb = (1.0 - p_bar) * delta
    cp = -p_bar * delta

    wb = df["_w_b"].to_numpy(dtype=np.float64)
    wp = df["_w_p"].to_numpy(dtype=np.float64)
    rb = df["_rb"].to_numpy(dtype=np.float64)
    rp = df["_rp"].to_numpy(dtype=np.float64)
    df["_rb"] = rb - cb * wb
    df["_rp"] = rp - cp * wp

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
    return df.groupby(["affix_id", "affix_key", "affix_display_name"], dropna=False, sort=False, as_index=False)[sum_cols].sum()


def parse_inventory_augment_names(inv_json: str | None) -> list[str]:
    """Internal names of the augments socketed on the items in an inventory_after_offer_json value."""
    if not inv_json or not isinstance(inv_json, str) or len(inv_json) < 3:
        return []
    try:
        arr = json.loads(inv_json)
    except Exception:
        return []
    out: list[str] = []
    for entry in arr if isinstance(arr, list) else []:
        if isinstance(entry, dict):
            for aug in entry.get("augments") or []:
                nm = aug.get("augment_name") if isinstance(aug, dict) else None
                if isinstance(nm, str) and nm:
                    out.append(nm)
    return out


def build_owned_souvenirs(batches: list[Path], mom_items_esc: str, out_path: Path) -> bool:
    """Write (match_id, slot, from_round, souv_key): a souvenir counts as owned in rounds after `from_round`.

    Souvenirs come from the event NPC picks (the free door prize and the post-boss dealer) and from
    limited time offers bought in the shop. "After" keeps a souvenir taken late in a round from being
    counted as owned during that same round's shop.
    """
    import duckdb  # type: ignore[import-not-found]

    npc = [b / "event_npc_offers.parquet" for b in batches if (b / "event_npc_offers.parquet").exists()]
    shop = [b / "shop_offers.parquet" for b in batches if (b / "shop_offers.parquet").exists()]
    parts: list[str] = []
    if npc:
        nlist = ", ".join(f"'{sql_esc_path(fp)}'" for fp in npc)
        parts.append(
            f"""SELECT e.match_id, e.slot, e.round_number AS from_round, mi.internal_name AS souv_key
                FROM read_parquet([{nlist}], union_by_name=true) e
                JOIN read_parquet('{mom_items_esc}') mi ON e.ability_id = mi.item_id
                WHERE e.picked AND NOT e.is_dismiss AND mi.category = 'souvenir'"""
        )
    if shop:
        slist = ", ".join(f"'{sql_esc_path(fp)}'" for fp in shop)
        parts.append(
            f"""SELECT s.match_id, s.slot, s.round_number AS from_round, mi.internal_name AS souv_key
                FROM read_parquet([{slist}], union_by_name=true) s
                JOIN read_parquet('{mom_items_esc}') mi ON s.item_id = mi.item_id
                WHERE s.bought AND mi.category = 'souvenir'"""
        )
    if not parts:
        return False
    con = duckdb.connect(":memory:")
    con.execute(
        f"""COPY (
                SELECT match_id, slot, souv_key, min(from_round) AS from_round
                FROM ({' UNION ALL '.join(parts)}) GROUP BY 1, 2, 3
            ) TO '{sql_esc_path(out_path)}' (FORMAT PARQUET, COMPRESSION ZSTD);"""
    )
    con.close()
    return True


def write_context_tables(
    args: argparse.Namespace,
    eb_diag: dict[str, Any],
    global_prior: dict[tuple[Any, ...], float],
    shop_hero_parts: list[pd.DataFrame],
    ctx_hero_parts: list[pd.DataFrame],
    ctx_all_parts: list[pd.DataFrame],
    n_matches: int,
) -> None:
    """Finalize, filter and write the context WPA tables (see the module docstring)."""
    item_cols = ["offer_kind", "item_id", "item_key", "display_name"]
    hero_cols = ["hero_name", *item_cols]
    hero_stats = _collapse(shop_hero_parts, hero_cols, {"_cost": "sum"})
    wpa_hero, eb_diag["by_hero"] = aggregate_wpa_from_stats(
        hero_stats, hero_cols, prior_map=global_prior, prior_key_cols=["offer_kind", "item_key"], shrink_k=args.shrink_k
    )
    hero_prior = {(r["hero_name"], r["offer_kind"], r["item_key"]): r["wpa_eb_pct"] / 100.0 for _, r in wpa_hero.iterrows()}

    ctx_cols = [*hero_cols, "ctx_kind", "ctx_key"]
    wpa_ctx, eb_diag["context_by_hero"] = aggregate_wpa_from_stats(
        _collapse(ctx_hero_parts, ctx_cols, {"_cost": "sum"}),
        ctx_cols,
        prior_map=hero_prior,
        prior_key_cols=["hero_name", "offer_kind", "item_key"],
        shrink_k=args.shrink_k,
        min_offers=args.ctx_min_offers,
    )
    all_cols = [*item_cols, "ctx_kind", "ctx_key"]
    wpa_all, eb_diag["context_all_heroes"] = aggregate_wpa_from_stats(
        _collapse(ctx_all_parts, all_cols, {"_cost": "sum"}),
        all_cols,
        prior_map=global_prior,
        prior_key_cols=["offer_kind", "item_key"],
        shrink_k=args.shrink_k,
        min_offers=args.ctx_min_offers,
    )
    frames: list[pd.DataFrame] = []
    if not wpa_ctx.empty:
        wpa_ctx["base_wpa_pct"] = [
            round(100.0 * hero_prior.get((h, k, i), 0.0), 2)
            for h, k, i in zip(wpa_ctx["hero_name"], wpa_ctx["offer_kind"], wpa_ctx["item_key"])
        ]
        frames.append(wpa_ctx)
    if not wpa_all.empty:
        wpa_all.insert(0, "hero_name", "*")
        wpa_all["base_wpa_pct"] = [
            round(100.0 * global_prior.get((k, i), 0.0), 2) for k, i in zip(wpa_all["offer_kind"], wpa_all["item_key"])
        ]
        frames.append(wpa_all)
    if not frames:
        return
    out = pd.concat(frames, ignore_index=True)
    out = out[(out["bought"] >= args.ctx_min_side) & (out["passed"] >= args.ctx_min_side)].copy()
    out["lift_pct"] = (out["wpa_eb_pct"] - out["base_wpa_pct"]).round(2)
    keep = [
        "hero_name", "offer_kind", "item_key", "display_name", "ctx_kind", "ctx_key",
        "offers", "bought", "passed", "n_clusters", "wpa_raw_pct", "wpa_eb_pct", "base_wpa_pct", "lift_pct", "se_pct", "post_se_pct",
    ]
    out = out[[c for c in keep if c in out.columns]].sort_values(["hero_name", "item_key", "ctx_kind", "ctx_key"]).reset_index(drop=True)
    write_table_csv_and_parquet(out, args.out_dir, "context_wpa")

    # Compact copy for the overlay: names in one table, rows grouped by hero.
    names: dict[str, int] = {}

    def nid(v: str) -> int:
        return names.setdefault(v, len(names))

    kinds = ["shop_item_header", "shop_item_component", "limited_time_offer", "enchantment_scroll", "recipe"]
    ctx_kinds = ["item", "augment", "souvenir"]
    rows: dict[str, list[list[Any]]] = {}
    for r in out.itertuples(index=False):
        if r.offer_kind not in kinds or r.ctx_kind not in ctx_kinds or abs(float(r.lift_pct)) < args.ctx_min_lift:
            continue
        se = None if pd.isna(r.post_se_pct) else float(r.post_se_pct)
        rows.setdefault(r.hero_name, []).append(
            [kinds.index(r.offer_kind), nid(r.item_key), ctx_kinds.index(r.ctx_kind), nid(r.ctx_key), int(r.offers), int(r.bought), float(r.lift_pct), se]
        )
    payload = {
        "version": 1,
        "matches": n_matches,
        "min_offers": args.ctx_min_offers,
        "min_side": args.ctx_min_side,
        "min_lift": args.ctx_min_lift,
        "offer_kinds": kinds,
        "ctx_kinds": ctx_kinds,
        "columns": ["offer_kind", "item", "ctx_kind", "ctx", "offers", "bought", "lift_pct", "post_se_pct"],
        "names": list(names),
        "rows": rows,
    }
    (args.out_dir / "context_wpa.json").write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"Context WPA: {len(out)} cells ({sum(len(v) for v in rows.values())} published) -> {args.out_dir / 'context_wpa.json'}", flush=True)


def main() -> None:
    t0 = time.perf_counter()
    parser = argparse.ArgumentParser(description="Compute round-conditioned Shop WPA & Event NPC WPA.")
    parser.add_argument("--data-dir", type=Path, default=Path("output"), help="Data root with views.sql & parquet/ (default: output/).")
    parser.add_argument("--out-dir", type=Path, default=Path("output/wpa"), help="Output directory for WPA tables (default: output/wpa/).")
    parser.add_argument(
        "--shrink-k",
        type=float,
        default=None,
        help="Optional fixed Empirical-Bayes shrinkage k override (default: data-driven DerSimonian-Laird Method of Moments).",
    )
    parser.add_argument(
        "--affordable-only",
        action="store_true",
        help="Enforce positivity (`remaining_cost <= offer_gold_start`); enabled by default unless --include-unaffordable is set.",
    )
    parser.add_argument(
        "--include-unaffordable",
        action="store_true",
        help="Disable default affordability positivity filter (include offers exceeding offer_gold_start).",
    )
    parser.add_argument(
        "--no-propensity-adjust",
        action="store_true",
        help="Disable overlap-weighted propensity adjustment for shop item WPA.",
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
        help="Stage-1 OOF baseline backend (default: auto = lowest OOF Brier between LightGBM and Logistic GAM).",
    )
    parser.add_argument(
        "--batch-chunk-size",
        type=int,
        default=25,
        help="Number of Parquet batches processed per DuckDB streaming chunk (default: 25).",
    )
    parser.add_argument("--no-context", action="store_true", help="Skip the context (given-what-you-own) WPA tables.")
    parser.add_argument(
        "--ctx-min-offers",
        type=int,
        default=40,
        help="Smallest number of offers a (hero, offer, owned thing) cell needs to be written out (default: 40).",
    )
    parser.add_argument(
        "--ctx-min-side",
        type=int,
        default=6,
        help="Smallest number of both bought and passed offers a context cell needs (default: 6).",
    )
    parser.add_argument(
        "--ctx-min-lift",
        type=float,
        default=0.15,
        help="Leave cells whose shrunk lift is smaller than this (in WPA points) out of context_wpa.json (default: 0.15).",
    )
    args = parser.parse_args()
    enforce_affordable = not args.include_unaffordable
    use_propensity = not args.no_propensity_adjust

    batches = sorted(b for b in (args.data_dir / "parquet").glob("batch_*") if (b / "matches.parquet").exists())
    if not batches:
        raise SystemExit(f"No Parquet batches found under {args.data_dir / 'parquet'}")

    has_od = any((b / "opendota_players.parquet").exists() for b in batches)
    has_shop = any((b / "shop_offers.parquet").exists() for b in batches)
    prs_cols_df = run_duckdb_csv(args.data_dir, "SELECT column_name FROM (DESCRIBE player_round_states)")
    has_locked_start = "locked_mask_start" in set(prs_cols_df["column_name"].astype(str).tolist())

    # 1. Load pre-offer / pre-NPC player-round states with all Stage-1 confounders + prior inventory
    prs_sql = build_prs_sql(
        use_od=has_od,
        use_shop_offers=has_shop,
        has_locked_mask_start=has_locked_start,
        include_cv_cols=False,
        include_extra_buy_cols=True,
        include_prev_inv=True,
        build_num=args.build_num,
    )
    prs_df = run_duckdb_csv(args.data_dir, prs_sql)
    if prs_df.empty:
        raise SystemExit("No player_round_states found in dataset.")

    # Decode exact Cog-board upgrade points spent (0..80, excluding R0 Eldritch curses) for Stage-1 baseline
    if "cog_upgrades_json" in prs_df.columns:
        from blessing_wpa import decode_player_blessings, load_blessing_tree

        bt = load_blessing_tree(REPO_ROOT)
        uniq_p = prs_df[["match_id", "slot", "cog_upgrades_json"]].drop_duplicates(["match_id", "slot"]).copy()
        _, _, bpts, _ = decode_player_blessings(uniq_p["cog_upgrades_json"], bt)
        uniq_p["blessing_points_spent"] = bpts
        prs_df = prs_df.merge(uniq_p[["match_id", "slot", "blessing_points_spent"]], on=["match_id", "slot"], how="left")

    p0, baseline_out = fit_and_score_baseline(prs_df, model_backend=args.model_backend)
    prs_df["p0_win"] = p0
    prs_df["win_resid"] = prs_df["radiant_win"].to_numpy(dtype=np.float64) - p0
    print(
        f"Stage-1 OOF Baseline [{baseline_out['model_backend']}]: matches={baseline_out['n_matches']}, "
        f"shop_player_rounds={baseline_out['n_player_rounds']} "
        f"(R1={baseline_out['n_r1_player_rounds']}, excluded_noshop={baseline_out['n_excluded_noshop_rows']}), "
        f"win_rate={100*(baseline_out['win_rate'] or 0):.1f}%, "
        f"OOF AUC={baseline_out['auc']} (R1={baseline_out['r1_auc']}), "
        f"OOF Brier={baseline_out['brier']} (null={baseline_out['null_brier']}, BSS={baseline_out['brier_skill_score']}), "
        f"max_diff_cal_err={baseline_out['max_diff_cal_err_pp']}pp",
        flush=True,
    )

    args.out_dir.mkdir(parents=True, exist_ok=True)
    valid_prs = prs_df[prs_df["win_resid"].notna()].copy()

    # Stage compact prs_resid Parquet (with pre-parsed prev_inv_items) for blazing-fast DuckDB Stage-2 joins
    import duckdb  # type: ignore[import-not-found]

    tmp_dir = Path(tempfile.mkdtemp(prefix="mom_shop_wpa_"))
    try:
        prs_resid_path = tmp_dir / "prs_resid.parquet"
        inv_cache: dict[str, list[str]] = {}

        def _parse_inv(raw_v: Any) -> list[str]:
            if not isinstance(raw_v, str) or len(raw_v) < 3:
                return []
            c = inv_cache.get(raw_v)
            if c is None:
                c = parse_inventory_item_names(raw_v)
                inv_cache[raw_v] = c
            return c

        prs_stage = valid_prs[
            ["match_id", "round_number", "slot", "act", "hero_name", "difficulty", "account_id", "radiant_win", "offer_gold_start", "win_resid"]
        ].copy()
        prs_stage["prev_inv_items"] = [_parse_inv(v) for v in valid_prs["prev_inv_json"].tolist()] if "prev_inv_json" in valid_prs.columns else [[] for _ in range(len(prs_stage))]

        # Augments socketed on the items held going into the shop, for the context tables.
        aug_cache: dict[str, list[str]] = {}

        def _parse_augs(raw_v: Any) -> list[str]:
            if not isinstance(raw_v, str) or len(raw_v) < 3:
                return []
            c = aug_cache.get(raw_v)
            if c is None:
                c = parse_inventory_augment_names(raw_v)
                aug_cache[raw_v] = c
            return c

        prs_stage["prev_inv_augs"] = [_parse_augs(v) for v in valid_prs["prev_inv_json"].tolist()] if "prev_inv_json" in valid_prs.columns else [[] for _ in range(len(prs_stage))]

        con_stage = duckdb.connect(":memory:")
        con_stage.register("prs_mem", prs_stage)
        con_stage.execute(f"COPY prs_mem TO '{sql_esc_path(prs_resid_path)}' (FORMAT PARQUET, COMPRESSION ZSTD);")
        con_stage.close()
        del prs_stage

        mom_items_esc = sql_esc_path(REPO_ROOT / "data" / "mom_items.parquet")
        scroll_costs = load_scroll_costs(REPO_ROOT)
        scroll_sql = scroll_cost_sql_expr("s.affix_level", scroll_costs)
        comp_credits_df = build_item_component_credit_df(REPO_ROOT)
        aff_where = "WHERE remaining_cost <= 0 OR coalesce(offer_gold_start, 0) >= remaining_cost" if enforce_affordable else ""
        forced_sql = ", ".join(f"'{n}'" for n in sorted(FORCED_PICK_NPCS))
        chunks = [batches[i : i + args.batch_chunk_size] for i in range(0, len(batches), args.batch_chunk_size)]
        own_souv_path = tmp_dir / "own_souv.parquet"
        use_ctx = has_shop and not args.no_context
        has_own_souv = use_ctx and build_owned_souvenirs(batches, mom_items_esc, own_souv_path)

        clean_shop_sql = f"""
            CREATE OR REPLACE TEMP TABLE chunk_shop_clean AS
            WITH raw_s AS (
                SELECT
                    s.match_id, s.round_number, s.slot, s.offer_kind, s.item_id,
                    coalesce(mi.internal_name, s.item_name, 'id_' || s.item_id::VARCHAR) AS item_key,
                    coalesce(mi.display_name, s.item_name, 'ID ' || s.item_id::VARCHAR) AS display_name,
                    coalesce(mi.category, 'unknown') AS item_category,
                    CASE WHEN s.offer_kind = 'enchantment_scroll' THEN {scroll_sql} ELSE coalesce(mi.cost, 0) END AS base_cost,
                    coalesce(s.price_discount, 0.0) AS price_discount,
                    s.affix_id,
                    coalesce(ma.internal_name, CASE WHEN s.affix_id > 0 THEN 'affix_' || s.affix_id::VARCHAR ELSE NULL END) AS affix_key,
                    coalesce(ma.display_name, ma.internal_name, CASE WHEN s.affix_id > 0 THEN 'Affix ' || s.affix_id::VARCHAR ELSE NULL END) AS affix_display_name,
                    CASE WHEN s.bought THEN 1 ELSE 0 END AS bought,
                    pr.difficulty, pr.hero_name, pr.act, pr.account_id, pr.radiant_win, pr.win_resid, pr.offer_gold_start, pr.prev_inv_items
                FROM shop_offers s
                INNER JOIN prs_resid pr
                  ON s.match_id = pr.match_id AND s.round_number = pr.round_number AND s.slot = pr.slot
                LEFT JOIN mom_items mi ON s.item_id = mi.item_id
                LEFT JOIN mom_items ma ON s.affix_id = ma.item_id
            ),
            comp_cred AS (
                SELECT
                    r.match_id, r.round_number, r.slot, r.item_id,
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
                    r.match_id, r.round_number, r.slot, r.offer_kind, r.item_id,
                    r.item_key, r.display_name, r.item_category,
                    r.affix_id, r.affix_key, r.affix_display_name,
                    r.bought, r.difficulty, r.hero_name, r.act, r.account_id, r.radiant_win, r.win_resid, r.offer_gold_start,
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

        # 2a. Fit 10-feature offer propensity model on chunk 1 sample (300k visits -> exact to 4 decimals!)
        prop_model: dict[str, Any] = {"constant": 0.5}
        if use_propensity and has_shop:
            con_p = duckdb.connect(":memory:")
            con_p.execute("SET memory_limit = '8GB';")
            con_p.execute(f"CREATE VIEW mom_items AS SELECT * FROM read_parquet('{mom_items_esc}');")
            con_p.execute(f"CREATE VIEW prs_resid AS SELECT * FROM read_parquet('{sql_esc_path(prs_resid_path)}');")
            con_p.register("item_comp_credits", comp_credits_df)
            s_fps = [b / "shop_offers.parquet" for b in chunks[0][:5] if (b / "shop_offers.parquet").exists()]
            if s_fps:
                plist = ", ".join(f"'{sql_esc_path(fp)}'" for fp in s_fps)
                con_p.execute(f"CREATE VIEW shop_offers AS SELECT * FROM read_parquet([{plist}], union_by_name=true);")
                con_p.execute(clean_shop_sql)
                sample_visits = con_p.execute(
                    """
                    WITH sv AS (
                        SELECT match_id, round_number, slot, offer_kind, item_id,
                               max(bought) AS bought, min(remaining_cost) AS remaining_cost,
                               first(offer_gold_start) AS offer_gold_start,
                               first(difficulty) AS difficulty
                        FROM chunk_shop_clean
                        GROUP BY 1, 2, 3, 4, 5
                    ),
                    vc AS (
                        SELECT match_id, round_number, slot, count(*)::DOUBLE AS visit_affordable_count
                        FROM sv GROUP BY 1, 2, 3
                    )
                    SELECT sv.*, vc.visit_affordable_count
                    FROM sv JOIN vc USING (match_id, round_number, slot)
                    USING SAMPLE 300000
                    """
                ).df()
                prop_model = fit_shop_propensity_model(sample_visits)
            con_p.close()

        prop_sql = score_shop_propensity_sql(prop_model) if use_propensity else "0.5::DOUBLE"
        wb_expr = f"(CASE WHEN bought = 1 THEN (1.0 - ({prop_sql})) ELSE 0.0 END)" if use_propensity else "(CASE WHEN bought = 1 THEN 1.0 ELSE 0.0 END)"
        wp_expr = f"(CASE WHEN bought = 0 THEN ({prop_sql}) ELSE 0.0 END)" if use_propensity else "(CASE WHEN bought = 0 THEN 1.0 ELSE 0.0 END)"

        # 2b. Stream chunks through DuckDB to accumulate exact match-clustered (and account-clustered) sufficient stats
        shop_global_parts: list[pd.DataFrame] = []
        shop_acct_parts: list[pd.DataFrame] = []
        shop_act_parts: list[pd.DataFrame] = []
        shop_rnd_parts: list[pd.DataFrame] = []
        shop_ha_parts: list[pd.DataFrame] = []
        aug_parts: list[pd.DataFrame] = []
        npc_parts: list[pd.DataFrame] = []
        shop_hero_parts: list[pd.DataFrame] = []
        ctx_hero_parts: list[pd.DataFrame] = []
        ctx_all_parts: list[pd.DataFrame] = []

        for c_idx, chunk in enumerate(chunks, 1):
            con = duckdb.connect(":memory:")
            con.execute("SET memory_limit = '8GB';")
            con.execute(f"SET temp_directory = '{sql_esc_path(tmp_dir)}';")
            con.execute("SET preserve_insertion_order = false;")
            con.execute(f"CREATE VIEW mom_items AS SELECT * FROM read_parquet('{mom_items_esc}');")
            con.execute(f"CREATE VIEW prs_resid AS SELECT * FROM read_parquet('{sql_esc_path(prs_resid_path)}');")
            con.register("item_comp_credits", comp_credits_df)

            s_fps = [b / "shop_offers.parquet" for b in chunk if (b / "shop_offers.parquet").exists()]
            if s_fps:
                plist = ", ".join(f"'{sql_esc_path(fp)}'" for fp in s_fps)
                con.execute(f"CREATE VIEW shop_offers AS SELECT * FROM read_parquet([{plist}], union_by_name=true);")
                con.execute(clean_shop_sql)
                con.execute(
                    f"""
                    CREATE OR REPLACE TEMP TABLE chunk_sv AS
                    WITH sv0 AS (
                        SELECT
                            match_id, round_number, act, slot, account_id, hero_name, difficulty,
                            offer_kind, item_id, item_key, display_name, item_category,
                            max(bought)::INT AS bought,
                            min(remaining_cost)::DOUBLE AS remaining_cost,
                            first(offer_gold_start) AS offer_gold_start,
                            first(radiant_win) AS radiant_win,
                            first(win_resid) AS win_resid
                        FROM chunk_shop_clean
                        GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12
                    ),
                    vc AS (
                        SELECT match_id, round_number, slot, count(*)::DOUBLE AS visit_affordable_count
                        FROM sv0 GROUP BY 1, 2, 3
                    )
                    SELECT
                        sv0.*,
                        vc.visit_affordable_count,
                        {wb_expr} AS w_b,
                        {wp_expr} AS w_p
                    FROM sv0 JOIN vc USING (match_id, round_number, slot)
                    """
                )

                def _shop_agg(gcols: list[str], cl_expr: str = "match_id", src: str = "chunk_sv") -> pd.DataFrame:
                    g_sql = ", ".join(gcols)
                    return con.execute(
                        f"""
                        WITH by_cl AS (
                            SELECT
                                {cl_expr} AS _cl,
                                {g_sql},
                                count(*)::DOUBLE AS m_n,
                                sum(bought)::DOUBLE AS m_nb,
                                sum(1 - bought)::DOUBLE AS m_np,
                                sum(w_b)::DOUBLE AS m_w_b,
                                sum(w_p)::DOUBLE AS m_w_p,
                                sum(CASE WHEN bought = 1 THEN radiant_win ELSE 0 END)::DOUBLE AS m_wb,
                                sum(CASE WHEN bought = 0 THEN radiant_win ELSE 0 END)::DOUBLE AS m_wp,
                                sum(w_b * win_resid)::DOUBLE AS m_rb,
                                sum(w_p * win_resid)::DOUBLE AS m_rp,
                                sum(remaining_cost)::DOUBLE AS m_cost
                            FROM {src}
                            GROUP BY 1, {g_sql}
                        )
                        SELECT {g_sql}, {CLUSTER_SQL_SELECT}, sum(m_cost)::DOUBLE AS _cost
                        FROM by_cl
                        GROUP BY {g_sql}
                        """
                    ).df()

                shop_global_parts.append(_shop_agg(["offer_kind", "item_id", "item_key", "display_name", "item_category"]))
                shop_acct_parts.append(
                    _shop_agg(["offer_kind", "item_id", "item_key"], cl_expr="coalesce(account_id, -match_id)")
                )
                shop_act_parts.append(_shop_agg(["act", "offer_kind", "item_id", "item_key", "display_name", "item_category"]))
                shop_rnd_parts.append(_shop_agg(["round_number", "act", "offer_kind", "item_id", "item_key", "display_name"]))
                shop_ha_parts.append(_shop_agg(["hero_name", "act", "offer_kind", "item_id", "item_key", "display_name"]))

                if use_ctx:
                    # One row per thing the player held going into this shop visit.
                    souv_sql = (
                        f"""UNION ALL
                            SELECT pr.match_id, pr.round_number, pr.slot, 'souvenir' AS ctx_kind, o.souv_key AS ctx_key
                            FROM prs_resid pr
                            JOIN read_parquet('{sql_esc_path(own_souv_path)}') o
                              ON pr.match_id = o.match_id AND pr.slot = o.slot AND pr.round_number > o.from_round
                            WHERE pr.match_id IN (SELECT match_id FROM chunk_matches)"""
                        if has_own_souv
                        else ""
                    )
                    con.execute("CREATE OR REPLACE TEMP TABLE chunk_matches AS SELECT DISTINCT match_id FROM chunk_sv")
                    con.execute(
                        f"""
                        CREATE OR REPLACE TEMP TABLE chunk_ctx AS
                        SELECT DISTINCT * FROM (
                            SELECT match_id, round_number, slot, 'item' AS ctx_kind, unnest(prev_inv_items) AS ctx_key
                            FROM prs_resid WHERE match_id IN (SELECT match_id FROM chunk_matches)
                            UNION ALL
                            SELECT match_id, round_number, slot, 'augment' AS ctx_kind, unnest(prev_inv_augs) AS ctx_key
                            FROM prs_resid WHERE match_id IN (SELECT match_id FROM chunk_matches)
                            {souv_sql}
                        )
                        """
                    )
                    con.execute(
                        """
                        CREATE OR REPLACE TEMP VIEW chunk_sv_ctx AS
                        SELECT sv.*, c.ctx_kind, c.ctx_key
                        FROM chunk_sv sv
                        JOIN chunk_ctx c USING (match_id, round_number, slot)
                        WHERE c.ctx_key <> sv.item_key
                        """
                    )
                    shop_hero_parts.append(_shop_agg(["hero_name", "offer_kind", "item_id", "item_key", "display_name"]))
                    ctx_hero_parts.append(
                        _shop_agg(["hero_name", "offer_kind", "item_id", "item_key", "display_name", "ctx_kind", "ctx_key"], src="chunk_sv_ctx")
                    )
                    ctx_all_parts.append(
                        _shop_agg(["offer_kind", "item_id", "item_key", "display_name", "ctx_kind", "ctx_key"], src="chunk_sv_ctx")
                    )

                aug_parts.append(
                    con.execute(
                        f"""
                        WITH aug AS (
                            SELECT
                                match_id, round_number, slot, offer_kind, item_key,
                                affix_id, affix_key, affix_display_name,
                                max(bought)::INT AS bought,
                                min(remaining_cost)::DOUBLE AS remaining_cost,
                                first(radiant_win) AS radiant_win,
                                first(win_resid) AS win_resid
                            FROM chunk_shop_clean
                            WHERE affix_id > 0
                            GROUP BY 1, 2, 3, 4, 5, 6, 7, 8
                        ),
                        by_cl AS (
                            SELECT
                                match_id, offer_kind, item_key, affix_id, affix_key, affix_display_name,
                                count(*)::DOUBLE AS m_n,
                                sum(bought)::DOUBLE AS m_nb,
                                sum(1 - bought)::DOUBLE AS m_np,
                                sum(bought)::DOUBLE AS m_w_b,
                                sum(1 - bought)::DOUBLE AS m_w_p,
                                sum(CASE WHEN bought = 1 THEN radiant_win ELSE 0 END)::DOUBLE AS m_wb,
                                sum(CASE WHEN bought = 0 THEN radiant_win ELSE 0 END)::DOUBLE AS m_wp,
                                sum(CASE WHEN bought = 1 THEN win_resid ELSE 0.0 END)::DOUBLE AS m_rb,
                                sum(CASE WHEN bought = 0 THEN win_resid ELSE 0.0 END)::DOUBLE AS m_rp,
                                sum(remaining_cost)::DOUBLE AS m_cost
                            FROM aug
                            GROUP BY 1, 2, 3, 4, 5, 6
                        )
                        SELECT offer_kind, item_key, affix_id, affix_key, affix_display_name,
                               {CLUSTER_SQL_SELECT}, sum(m_cost)::DOUBLE AS _cost
                        FROM by_cl
                        GROUP BY 1, 2, 3, 4, 5
                        """
                    ).df()
                )

            n_fps = [b / "event_npc_offers.parquet" for b in chunk if (b / "event_npc_offers.parquet").exists()]
            if n_fps:
                nlist = ", ".join(f"'{sql_esc_path(fp)}'" for fp in n_fps)
                con.execute(f"CREATE VIEW event_npc_offers AS SELECT * FROM read_parquet([{nlist}], union_by_name=true);")
                npc_parts.append(
                    con.execute(
                        f"""
                        WITH enc_flags AS (
                            SELECT match_id, round_number, slot, npc_handle, npc_type,
                                   max(CASE WHEN NOT is_dismiss AND picked THEN 1 ELSE 0 END)::INT AS enc_took_any
                            FROM event_npc_offers
                            GROUP BY 1, 2, 3, 4, 5
                        ),
                        opts AS (
                            SELECT
                                e.match_id, e.round_number, e.slot, e.npc_type,
                                coalesce(mi.internal_name, e.option_name) AS choice_key,
                                coalesce(
                                    mi.display_name,
                                    CASE WHEN e.option_name <> '' THEN e.option_name
                                         ELSE replace(e.option_desc, '#DOTA_Tooltip_Ability_item_dark_carnival_relic_', '') END
                                ) AS choice_label,
                                coalesce(e.gold_cost, 0.0)::DOUBLE AS cost,
                                coalesce(e.gold_reward, 0.0)::DOUBLE AS reward,
                                CASE WHEN e.picked THEN 1 ELSE 0 END AS bought
                            FROM event_npc_offers e
                            JOIN enc_flags ef
                              ON e.match_id = ef.match_id AND e.round_number = ef.round_number
                             AND e.slot = ef.slot AND e.npc_handle = ef.npc_handle AND e.npc_type = ef.npc_type
                            LEFT JOIN mom_items mi ON e.ability_id = mi.item_id
                            WHERE NOT e.is_dismiss
                              AND (e.npc_type NOT IN ({forced_sql}) OR ef.enc_took_any = 1)
                        ),
                        by_cl AS (
                            SELECT
                                o.match_id, o.npc_type, o.choice_key, o.choice_label,
                                count(*)::DOUBLE AS m_n,
                                sum(o.bought)::DOUBLE AS m_nb,
                                sum(1 - o.bought)::DOUBLE AS m_np,
                                sum(o.bought)::DOUBLE AS m_w_b,
                                sum(1 - o.bought)::DOUBLE AS m_w_p,
                                sum(CASE WHEN o.bought = 1 THEN pr.radiant_win ELSE 0 END)::DOUBLE AS m_wb,
                                sum(CASE WHEN o.bought = 0 THEN pr.radiant_win ELSE 0 END)::DOUBLE AS m_wp,
                                sum(CASE WHEN o.bought = 1 THEN pr.win_resid ELSE 0.0 END)::DOUBLE AS m_rb,
                                sum(CASE WHEN o.bought = 0 THEN pr.win_resid ELSE 0.0 END)::DOUBLE AS m_rp,
                                sum(o.cost)::DOUBLE AS m_cost,
                                sum(o.reward)::DOUBLE AS m_reward
                            FROM opts o
                            INNER JOIN prs_resid pr
                              ON o.match_id = pr.match_id AND o.round_number = pr.round_number AND o.slot = pr.slot
                            GROUP BY 1, 2, 3, 4
                        )
                        SELECT npc_type, choice_key, choice_label, {CLUSTER_SQL_SELECT},
                               sum(m_cost)::DOUBLE AS _cost, sum(m_reward)::DOUBLE AS _reward
                        FROM by_cl
                        GROUP BY 1, 2, 3
                        """
                    ).df()
                )
            con.close()
            print(f"  Chunk {c_idx}/{len(chunks)} aggregated ({time.perf_counter() - t0:.1f}s)...", flush=True)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    # 3. Hierarchical DerSimonian-Laird Empirical-Bayes WPA (Global -> Act -> Round & Hero×Act)
    eb_diag: dict[str, Any] = {}
    g_stats = _collapse(shop_global_parts, ["offer_kind", "item_id", "item_key", "display_name", "item_category"], {"_cost": "sum"})
    wpa_global, eb_diag["global"] = aggregate_wpa_from_stats(
        g_stats, ["offer_kind", "item_id", "item_key", "display_name", "item_category"], shrink_k=args.shrink_k, has_cost=True
    )

    # Account-clustered SE sensitivity ratio on global items
    acct_stats = _collapse(shop_acct_parts, ["offer_kind", "item_id", "item_key"], {"_cost": "sum"})
    if not acct_stats.empty and not wpa_global.empty:
        wpa_acct, _ = aggregate_wpa_from_stats(acct_stats, ["offer_kind", "item_id", "item_key"], shrink_k=args.shrink_k)
        wpa_global = wpa_global.merge(
            wpa_acct[["offer_kind", "item_id", "se_pct"]].rename(columns={"se_pct": "se_acct_pct"}),
            on=["offer_kind", "item_id"],
            how="left",
        )
        v_se = wpa_global["se_pct"].notna() & wpa_global["se_acct_pct"].notna() & (wpa_global["se_pct"] > 0)
        if v_se.any():
            eb_diag["median_acct_to_match_se_ratio"] = round(
                float((wpa_global.loc[v_se, "se_acct_pct"] / wpa_global.loc[v_se, "se_pct"]).median()), 3
            )

    global_prior = {(r["offer_kind"], r["item_key"]): r["wpa_eb_pct"] / 100.0 for _, r in wpa_global.iterrows()}
    item_buyrate_map = {(r["offer_kind"], r["item_key"]): r["buy_rate_pct"] / 100.0 for _, r in wpa_global.iterrows()}

    act_stats = _collapse(shop_act_parts, ["act", "offer_kind", "item_id", "item_key", "display_name", "item_category"], {"_cost": "sum"})
    wpa_by_act, eb_diag["by_act"] = aggregate_wpa_from_stats(
        act_stats,
        ["act", "offer_kind", "item_id", "item_key", "display_name", "item_category"],
        prior_map=global_prior,
        prior_key_cols=["offer_kind", "item_key"],
        shrink_k=args.shrink_k,
        has_cost=True,
    )
    act_prior = {(r["act"], r["offer_kind"], r["item_key"]): r["wpa_eb_pct"] / 100.0 for _, r in wpa_by_act.iterrows()}

    rnd_stats = _collapse(shop_rnd_parts, ["round_number", "act", "offer_kind", "item_id", "item_key", "display_name"], {"_cost": "sum"})
    wpa_by_round, eb_diag["by_round"] = aggregate_wpa_from_stats(
        rnd_stats,
        ["round_number", "act", "offer_kind", "item_id", "item_key", "display_name"],
        prior_map=act_prior,
        prior_key_cols=["act", "offer_kind", "item_key"],
        shrink_k=args.shrink_k,
        has_cost=True,
    )

    ha_stats = _collapse(shop_ha_parts, ["hero_name", "act", "offer_kind", "item_id", "item_key", "display_name"], {"_cost": "sum"})
    wpa_by_hero_act, eb_diag["by_hero_act"] = aggregate_wpa_from_stats(
        ha_stats,
        ["hero_name", "act", "offer_kind", "item_id", "item_key", "display_name"],
        prior_map=act_prior,
        prior_key_cols=["act", "offer_kind", "item_key"],
        shrink_k=args.shrink_k,
        has_cost=True,
    )

    write_table_csv_and_parquet(wpa_global, args.out_dir, "shop_wpa_global")
    write_table_csv_and_parquet(wpa_by_act, args.out_dir, "shop_wpa_by_act")
    write_table_csv_and_parquet(wpa_by_round, args.out_dir, "shop_wpa_by_round")
    write_table_csv_and_parquet(wpa_by_hero_act, args.out_dir, "shop_wpa_by_hero_act")

    # 3b. Context WPA: the same offers, split by one thing the player already owned.
    if ctx_hero_parts:
        write_context_tables(
            args, eb_diag, global_prior, shop_hero_parts, ctx_hero_parts, ctx_all_parts, int(baseline_out.get("n_matches") or 0)
        )

    # 4. Deduplicated, Item-Adjusted Augment WPA
    aug_raw_stats = _collapse(aug_parts, ["offer_kind", "item_key", "affix_id", "affix_key", "affix_display_name"], {"_cost": "sum"})
    aug_adj_stats = _adjust_aug_stats_for_item(aug_raw_stats, global_prior, item_buyrate_map)
    wpa_aug, eb_diag["augments"] = aggregate_wpa_from_stats(
        aug_adj_stats, ["affix_id", "affix_key", "affix_display_name"], shrink_k=args.shrink_k, has_cost=True
    )
    write_table_csv_and_parquet(wpa_aug, args.out_dir, "augment_wpa")

    # 5. Souvenir & Event NPC Choice WPA
    npc_stats = _collapse(npc_parts, ["npc_type", "choice_key", "choice_label"], {"_cost": "sum", "_reward": "sum"})
    wpa_npc, eb_diag["npc"] = aggregate_wpa_from_stats(
        npc_stats, ["npc_type", "choice_key", "choice_label"], shrink_k=args.shrink_k, has_cost=True, has_reward=True
    )
    write_table_csv_and_parquet(wpa_npc, args.out_dir, "souvenir_npc_wpa")

    # 6. Meta-decision WPA by Act on actual shop visits only (excludes R1, R5/R10 minigames, R15/R16 no-shop)
    meta_rows: list[dict[str, Any]] = []
    meta_prs = valid_prs[
        valid_prs["has_shop_offer"].fillna(False).astype(bool)
        & (~valid_prs["is_minigame_round"].fillna(False).astype(bool))
    ].copy()
    meta_prs["rerolled"] = meta_prs["rerolls_in_offer"].fillna(0) > 0
    for dec_col in ("pinned_any_in_offer", "rerolled", "life_bought"):
        sub, _ = aggregate_wpa_clustered(
            meta_prs,
            ["act"],
            flag_col=dec_col,
            shrink_k=args.shrink_k if args.shrink_k is not None else 25.0,
            cluster_col="match_id",
        )
        if not sub.empty:
            sub.insert(0, "decision", dec_col)
            meta_rows.extend(sub.to_dict(orient="records"))
    meta_df = pd.DataFrame(meta_rows)
    if not meta_df.empty:
        meta_df.to_csv(args.out_dir / "meta_decisions_wpa.csv", index=False)

    baseline_out["eb_diagnostics"] = eb_diag
    baseline_out["affordability_enforced"] = enforce_affordable
    baseline_out["propensity_adjusted"] = use_propensity
    (args.out_dir / "baseline_model.json").write_text(json.dumps(baseline_out, indent=2) + "\n", encoding="utf-8")

    print(f"\nSaved WPA tables -> {args.out_dir}/ ({time.perf_counter() - t0:.1f}s)")
    print(f"DerSimonian-Laird EB diagnostics: {eb_diag}")
    if not wpa_global.empty:
        print("\nTop 10 Shop Item Cards by Shrunk WPA (Global, Overlap-Weighted, Match-Clustered SE & 95% LCB):")
        cards = wpa_global[wpa_global["offer_kind"] == "shop_item_header"].head(10)
        cols_show = ["display_name", "offers", "bought", "buy_rate_pct", "wpa_raw_pct", "wpa_eb_pct", "se_pct", "lcb_pct", "avg_cost", "wpa_per_1k_gold"]
        print(cards[cols_show].to_string(index=False))
        scrolls = wpa_global[wpa_global["offer_kind"] == "enchantment_scroll"].head(3)
        if not scrolls.empty:
            print("\nTop 3 Enchantment Scrolls (verifying Valve exact non-zero scroll cost & wpa_per_1k_gold):")
            print(scrolls[cols_show].to_string(index=False))
    if not wpa_npc.empty:
        dp = wpa_npc[wpa_npc["npc_type"] == "DoorPrize"].head(10)
        if not dp.empty:
            print("\nTop 10 R1 DoorPrize Souvenirs by Shrunk WPA:")
            print(dp[["choice_label", "offers", "bought", "buy_rate_pct", "wpa_raw_pct", "wpa_eb_pct", "se_pct", "lcb_pct"]].to_string(index=False))
    if not meta_df.empty:
        print("\nMeta-Decisions WPA by Act (Pinning / Rerolling / Lives):")
        print(meta_df[["decision", "act", "offers", "bought", "buy_rate_pct", "wpa_raw_pct", "wpa_eb_pct", "se_pct"]].to_string(index=False))


if __name__ == "__main__":
    main()
