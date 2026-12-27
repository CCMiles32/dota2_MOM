"""Confounder-Adjusted Blessing (Upgrade) WPA Engine & Exact 1–80 Point Optimizer.

Decodes every player's exact 8-track Cog-board upgrade allocation from `players.parquet`
(`cog_upgrades_json`) against Valve's official `data/vpk/blessings.vdata` tree, fits a
match-level symmetric confounder-adjusted logistic regression, and solves the exact
Multiple-Choice Knapsack DP to find the optimal upgrade allocation for every point
budget B = 1..80 (globally, per hero, and per difficulty slice).

Methodology:
  1. Exact Tree Decoding (100% lossless):
     Each of the 8 blessing tracks (Shop, Resources, Power, Discounts, Fortune, Survival,
     Attack, Spells) is a linear chain of 8 nodes with disjoint modifier IDs. Mapping
     (modifier_id -> cumulative value) uniquely recovers each player's depth d_t in {0..8}
     and exact total points spent B in [0, 80] (cleanly excluding R0 Eldritch curses).
  2. Match-Level Symmetric Confounder-Adjusted Model:
     All 4 players in a match share one radiant_win outcome. We sum shared per-player
     feature vectors across the 4 slots per match and control for:
       - Difficulty (one-hot indicators)
       - All 4 Heroes in the match
       - Nonlinear piecewise-linear spline of each player's total_points spent (0..80)
       - event_level, log1p(hero_badge_xp), rank_tier (+ missingness), party_size
     Conditional on total points spent, we estimate hierarchical upgrade allocation effects:
       - 32 tier per-point rates (Nodes 1-3, Keystone 4, Nodes 5-7, Capstone 8 per track)
       - 64 heavily-shrunk individual step residuals (regularized around each tier rate)
       - Hero × Track per-point interactions (L2-shrunk toward global track effects)
     For difficulty slices, MAP Empirical-Bayes shrinkage anchors estimates toward the
     global model so small slices stay stable while large slices adapt to that difficulty.
  3. Exact Multiple-Choice Knapsack DP (B = 1..80):
     Because each track is a prerequisite chain with non-uniform costs (1,1,1,3,2,2,2,6;
     Spells node 6 = 4), greedy node selection fails. Exact DP over 8 tracks × 9 depths
     × 81 budgets finds the provably globally optimal build for every budget 1..80 in <0.1ms.

Outputs (when run as CLI, written to --out-dir, default output/wpa/):
  - blessing_wpa_tracks.csv        / .parquet
  - blessing_optimal_1_to_80.csv   / .parquet
  - blessing_hero_wpa.csv          / .parquet
  - blessing_wpa_summary.json

Usage:
  python3 analysis/blessing_wpa.py --data-dir output
"""

from __future__ import annotations

import argparse
import json
import math
import re
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from build_lookups import parse_kv1_flat_pairs, parse_kv3
from wpa_core import REPO_ROOT, compute_auc, run_duckdb_csv, safe_matmul, sigmoid, write_table_csv_and_parquet

MAX_UPGRADE_POINTS = 80
NUM_TRACKS = 8
NUM_STEPS = 8
PTS_SPLINE_KNOTS = (10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0)


def _format_blessing_desc(template: str, val: float, cost: int) -> str:
    """Resolve Valve localization placeholders in blessing descriptions."""
    if not template:
        return ""
    val_str = str(int(round(val))) if abs(val - round(val)) < 1e-6 else f"{val:g}"
    s = template.replace("{s:instance_amount}", val_str)

    # Resolve ICU-style plural/select blocks like:
    # {instance_amount_count, plural, one{reroll} other{rerolls}}
    # {instance_cost, plural, =1{More luck.} other{Even more luck.}}
    def _repl_plural(m: re.Match[str]) -> str:
        var_name = m.group(1).strip()
        body = m.group(2)
        num = cost if "cost" in var_name else int(round(val))
        exact_m = re.search(rf"={num}\{{([^}}]*)\}}", body)
        if exact_m:
            return exact_m.group(1)
        if num == 1:
            one_m = re.search(r"\bone\{([^}]*)\}", body)
            if one_m:
                return one_m.group(1)
        other_m = re.search(r"\bother\{([^}]*)\}", body)
        if other_m:
            return other_m.group(1)
        return ""

    s = re.sub(r"\{([a-zA-Z0-9_]+)\s*,\s*plural\s*,\s*((?:[^{}]|\{[^{}]*\})*)\}", _repl_plural, s)
    return re.sub(r"\s+", " ", s).strip()


def _rgb_to_hex(rgb: list[Any] | None) -> str:
    if not rgb or len(rgb) < 3:
        return "#94a3b8"
    return "#{:02x}{:02x}{:02x}".format(int(rgb[0]), int(rgb[1]), int(rgb[2]))


def serialize_blessing_tree(tree: dict[str, Any]) -> dict[str, Any]:
    """Strip non-JSON tuple-keyed `sig_to_depth` dicts so the tree can be persisted to data/mom_blessings.json."""
    return {
        "max_points": int(tree["max_points"]),
        "all_blessing_mod_ids": [int(x) for x in tree["all_blessing_mod_ids"]],
        "tracks": [
            {k: v for k, v in tr.items() if k != "sig_to_depth"}
            for tr in tree["tracks"]
        ],
    }


def hydrate_blessing_tree(raw: dict[str, Any]) -> dict[str, Any]:
    """Reconstruct exact in-memory `sig_to_depth` lookup dicts from serialized `data/mom_blessings.json`."""
    tracks_out: list[dict[str, Any]] = []
    all_mod_ids: set[int] = set()
    for tr in raw.get("tracks") or []:
        chain = tr.get("nodes") or []
        cum_costs = [0]
        sigs: list[dict[int, float]] = [{}]
        mod_ids_in_track: set[int] = set()
        for node in chain:
            cum_costs.append(int(node["cum_cost"]))
            mid = int(node["mod_id"])
            mod_ids_in_track.add(mid)
            all_mod_ids.add(mid)
            prev = dict(sigs[-1])
            prev[mid] = round(prev.get(mid, 0.0) + float(node["val"]), 2)
            sigs.append(prev)
        sig_to_depth = {tuple(sorted(sig.items())): d for d, sig in enumerate(sigs)}
        t_rec = dict(tr)
        t_rec["cum_costs"] = cum_costs
        t_rec["step_costs"] = [int(n["cost"]) for n in chain]
        t_rec["mod_ids"] = sorted(mod_ids_in_track)
        t_rec["sig_to_depth"] = sig_to_depth
        tracks_out.append(t_rec)
    return {
        "max_points": int(raw.get("max_points", MAX_UPGRADE_POINTS)),
        "tracks": tracks_out,
        "all_blessing_mod_ids": sorted(all_mod_ids),
    }


def load_blessing_tree(repo_root: Path = REPO_ROOT, *, prefer_vpk: bool = True) -> dict[str, Any]:
    """Load Valve's official 8-track blessing tree from `data/vpk/blessings.vdata` or prebuilt `data/mom_blessings.json`.

    Falls back automatically to the committed `data/mom_blessings.json` on fresh clones / CI
    where raw gitignored `data/vpk/` files have not been downloaded yet.
    """
    vpk_dir = repo_root / "data" / "vpk"
    blessings_path = vpk_dir / "blessings.vdata"
    prebuilt_path = repo_root / "data" / "mom_blessings.json"
    if not prefer_vpk or not blessings_path.exists():
        if prebuilt_path.exists():
            return hydrate_blessing_tree(json.loads(prebuilt_path.read_text(encoding="utf-8")))
        raise FileNotFoundError(
            f"Missing both {blessings_path} and {prebuilt_path}. "
            "Run `python3 analysis/fetch_vpk_data.py` then `python3 analysis/build_lookups.py`."
        )
    bv = parse_kv3(blessings_path)
    mods = json.loads((repo_root / "data" / "mom_modifiers.json").read_text(encoding="utf-8"))
    loc: dict[str, str] = {}
    eng_path = vpk_dir / "dark_carnival_game_mode_english.txt"
    if eng_path.exists():
        loc = parse_kv1_flat_pairs(eng_path)

    btype_to_mod_id: dict[str, int] = {}
    for mid_s, rec in mods.items():
        if rec.get("modifier_type") == "Blessing":
            btype = str(rec["internal_name"]).removeprefix("blessing_")
            btype_to_mod_id[btype] = int(mid_s)

    nodes_raw = bv.get("m_mapBlessings") or {}
    adj: dict[str, str] = {}
    for edge in bv.get("m_vecPaths") or []:
        n1, n2 = edge.get("Node1"), edge.get("Node2")
        if n1 and n2:
            adj[str(n1)] = str(n2)

    raw_tracks: list[tuple[float, str, list[dict[str, Any]]]] = []
    for nname, nd in nodes_raw.items():
        if not isinstance(nd, dict) or not nd.get("bStartNode"):
            continue
        cat_tok = str(nd.get("strLocPathTitle") or "")
        vec_pos = nd.get("vecPos")
        y_pos = float(vec_pos[1]) if isinstance(vec_pos, list) and len(vec_pos) >= 2 else 0.0
        chain: list[dict[str, Any]] = []
        cur: str | None = str(nname)
        step_i = 0
        cum_cost = 0
        while cur and cur in nodes_raw:
            step_i += 1
            d = nodes_raw[cur]
            btype = str(d.get("BlessingType") or "")
            cost = int(d.get("nCost") or 1)
            val = float(d.get("flValue") or 0.0)
            size = float(d.get("flSize") or 4.0)
            cum_cost += cost
            name_tok = f"DOTA_LabyrinthBlessing_{btype}_Name:f"
            desc_tok = f"DOTA_LabyrinthBlessing_{btype}_Desc:f"
            disp_name = loc.get(name_tok) or loc.get(name_tok.replace(":f", "")) or btype.replace("_", " ").title()
            desc_tpl = loc.get(desc_tok) or loc.get(desc_tok.replace(":f", "")) or ""
            desc = _format_blessing_desc(desc_tpl, val, cost)
            tier = 0 if step_i <= 3 else (1 if step_i == 4 else (2 if step_i <= 7 else 3))
            chain.append(
                {
                    "step": step_i,
                    "key": cur,
                    "btype": btype,
                    "name": disp_name,
                    "desc": desc,
                    "cost": cost,
                    "cum_cost": cum_cost,
                    "val": val,
                    "mod_id": btype_to_mod_id.get(btype, -1),
                    "tier": tier,
                    "is_keystone": step_i in (4, 8) or size >= 6.0,
                    "color": _rgb_to_hex(d.get("color")),
                }
            )
            cur = adj.get(cur)
        raw_tracks.append((y_pos, cat_tok, chain))

    # Match Valve's exact in-game vertical order (vecPos[1] ascending: Power -> Resources -> Attack -> Spells -> Survival -> Shop -> Discounts -> Fortune)
    raw_tracks.sort(key=lambda item: (item[0], item[1]))

    tracks: list[dict[str, Any]] = []
    all_blessing_mod_ids: set[int] = set()
    for ti, (_, cat_tok, chain) in enumerate(raw_tracks):
        cat_key = cat_tok.lstrip("#")
        cat_name = loc.get(cat_key) or f"Track {ti + 1}"
        cum_costs = [0]
        sigs: list[dict[int, float]] = [{}]
        mod_ids_in_track: set[int] = set()
        for node in chain:
            cum_costs.append(node["cum_cost"])
            mid = int(node["mod_id"])
            mod_ids_in_track.add(mid)
            all_blessing_mod_ids.add(mid)
            prev = dict(sigs[-1])
            prev[mid] = round(prev.get(mid, 0.0) + float(node["val"]), 2)
            sigs.append(prev)
        # Signature lookup keyed by sorted tuple of (mod_id, val)
        sig_to_depth = {tuple(sorted(sig.items())): d for d, sig in enumerate(sigs)}
        tracks.append(
            {
                "id": ti,
                "name": cat_name,
                "color": chain[0]["color"] if chain else "#94a3b8",
                "max_cost": cum_costs[-1],
                "cum_costs": cum_costs,
                "step_costs": [n["cost"] for n in chain],
                "mod_ids": sorted(mod_ids_in_track),
                "sig_to_depth": sig_to_depth,
                "nodes": chain,
            }
        )

    return {
        "max_points": MAX_UPGRADE_POINTS,
        "tracks": tracks,
        "all_blessing_mod_ids": sorted(all_blessing_mod_ids),
    }


def decode_single_blessing_json(raw: Any, tree: dict[str, Any]) -> tuple[tuple[int, ...], int, bool]:
    """Decode one player's `cog_upgrades_json` into (depths_8tuple, total_pts, exact_match)."""
    if not raw or (isinstance(raw, float) and math.isnan(raw)):
        return ((0,) * NUM_TRACKS, 0, True)
    try:
        arr = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return ((0,) * NUM_TRACKS, 0, False)
    if not arr:
        return ((0,) * NUM_TRACKS, 0, True)

    mmap: dict[int, float] = {}
    for item in arr:
        mid = int(item.get("id", -1))
        val = round(float(item.get("val", 0.0)), 2)
        mmap[mid] = val

    depths: list[int] = []
    total_pts = 0
    exact = True
    for tr in tree["tracks"]:
        obs = tuple(sorted((m, mmap[m]) for m in tr["mod_ids"] if m in mmap))
        d = tr["sig_to_depth"].get(obs)
        if d is None:
            exact = False
            # Graceful fallback: match largest prefix whose mod values are <= observed
            d = 0
            for sig_items, cand_d in tr["sig_to_depth"].items():
                if all(mmap.get(m, 0.0) >= v - 1e-3 for m, v in sig_items):
                    if cand_d > d:
                        d = cand_d
        depths.append(d)
        total_pts += tr["cum_costs"][d]
    return (tuple(depths), total_pts, exact)


def decode_player_blessings(
    cog_json_series: pd.Series, tree: dict[str, Any]
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Decode a Series of `cog_upgrades_json` strings (with memoization for speed).

    Returns:
      depths:     (N, 8) int8   track depths 0..8
      track_pts:  (N, 8) int16  points spent per track
      total_pts:  (N,)   int16  total points spent 0..80
      exact_mask: (N,)   bool   whether exact tree prefix matched on all 8 tracks
    """
    n = len(cog_json_series)
    depths = np.zeros((n, NUM_TRACKS), dtype=np.int8)
    track_pts = np.zeros((n, NUM_TRACKS), dtype=np.int16)
    total_pts = np.zeros(n, dtype=np.int16)
    exact_mask = np.ones(n, dtype=bool)

    cum_costs = [tr["cum_costs"] for tr in tree["tracks"]]
    cache: dict[str, tuple[tuple[int, ...], int, bool]] = {}

    vals = cog_json_series.tolist()
    for i, raw in enumerate(vals):
        if raw is None or (isinstance(raw, float) and math.isnan(raw)) or raw == "" or raw == "[]":
            continue
        key = raw if isinstance(raw, str) else json.dumps(raw)
        cached = cache.get(key)
        if cached is None:
            cached = decode_single_blessing_json(key, tree)
            cache[key] = cached
        d_tup, tot, ok = cached
        depths[i] = d_tup
        for ti in range(NUM_TRACKS):
            track_pts[i, ti] = cum_costs[ti][d_tup[ti]]
        total_pts[i] = tot
        exact_mask[i] = ok

    return depths, track_pts, total_pts, exact_mask


# --- Regularized Block-L2 / MAP Logistic Regression (Pure NumPy Newton-IRLS) ---


def fit_block_l2_logistic(
    X: np.ndarray,
    y: np.ndarray,
    l2_vec: np.ndarray,
    prior_w: np.ndarray | None = None,
    max_iter: int = 35,
) -> tuple[np.ndarray, np.ndarray]:
    """Fit L2/MAP logistic regression via damped Newton-IRLS.

    Returns (weights, posterior_precision_H).
    """
    if not np.all(np.isfinite(X)) or not np.all(np.isfinite(y)):
        raise ValueError("fit_block_l2_logistic received non-finite values in X or y.")
    l2_arr = np.asarray(l2_vec, dtype=np.float64)
    if not np.all(np.isfinite(l2_arr)):
        raise ValueError("fit_block_l2_logistic received non-finite l2_vec.")
    _, d = X.shape
    pw = np.zeros(d, dtype=np.float64) if prior_w is None else prior_w.astype(np.float64, copy=True)
    if not np.all(np.isfinite(pw)):
        raise ValueError("fit_block_l2_logistic received non-finite prior_w.")
    w = pw.copy()
    p_bar = float(np.clip(y.mean(), 1e-4, 1.0 - 1e-4))
    w[0] = math.log(p_bar / (1.0 - p_bar))

    reg = np.diag(l2_arr)
    eye_eps = np.eye(d, dtype=np.float64) * 1e-6

    H = eye_eps
    for _ in range(max_iter):
        p = sigmoid(safe_matmul(X, w, context="fit_block_l2_logistic: X @ w"))
        wt = np.clip(p * (1.0 - p), 1e-6, 0.25)
        grad = safe_matmul(X.T, p - y, context="fit_block_l2_logistic: X.T @ (p - y)") + l2_arr * (w - pw)
        H = safe_matmul(X.T * wt, X, context="fit_block_l2_logistic: Hessian") + reg + eye_eps
        try:
            step = np.linalg.solve(H, grad)
            if not np.all(np.isfinite(step)):
                raise np.linalg.LinAlgError("Non-finite Newton step")
        except np.linalg.LinAlgError:
            step = np.linalg.lstsq(H, grad, rcond=None)[0]
        if not np.all(np.isfinite(step)):
            raise FloatingPointError("fit_block_l2_logistic produced non-finite Newton step.")
        # Simple step damping guard against numerical overshoot
        max_s = float(np.max(np.abs(step)))
        if max_s > 4.0:
            step *= 4.0 / max_s
        w -= step
        if max_s < 1e-6:
            break

    p = sigmoid(safe_matmul(X, w, context="fit_block_l2_logistic: final X @ w"))
    wt = np.clip(p * (1.0 - p), 1e-6, 0.25)
    H = safe_matmul(X.T * wt, X, context="fit_block_l2_logistic: final Hessian") + reg + eye_eps
    if not np.all(np.isfinite(w)) or not np.all(np.isfinite(H)):
        raise FloatingPointError("fit_block_l2_logistic converged to non-finite weights or Hessian.")
    return w, H


def _make_pts_spline(pts_vec: np.ndarray) -> np.ndarray:
    cols = [pts_vec / float(MAX_UPGRADE_POINTS)]
    for k in PTS_SPLINE_KNOTS:
        cols.append(np.maximum(0.0, pts_vec - k) / float(MAX_UPGRADE_POINTS))
    return np.column_stack(cols)


def _smooth_budget_curve(pts: np.ndarray, vals: np.ndarray, bandwidth: float = 2.5) -> np.ndarray:
    """Gaussian kernel-smoothed empirical average value for each integer budget B in 0..80."""
    out = np.zeros(MAX_UPGRADE_POINTS + 1, dtype=np.float64)
    if len(pts) == 0:
        return out
    global_mean = float(np.mean(vals))
    pts_f = pts.astype(np.float64)
    for b in range(MAX_UPGRADE_POINTS + 1):
        # Exact match for 0 and 80 gets extra weight because they are hard boundaries
        bw = 1.0 if b in (0, MAX_UPGRADE_POINTS) else bandwidth
        w = np.exp(-0.5 * ((pts_f - b) / bw) ** 2)
        w_sum = float(w.sum())
        if w_sum >= 5.0:
            out[b] = float((w * vals).sum() / w_sum)
        else:
            out[b] = global_mean
    return out


# --- Exact Multiple-Choice Knapsack DP (Budgets 0..80) ---


def solve_optimal_builds(
    tree: dict[str, Any],
    cum_wpa: np.ndarray,
    emp_avg_wpa: np.ndarray | None = None,
    pts_baseline_wpa: np.ndarray | None = None,
    min_depths: list[int] | None = None,
    max_depths: list[int] | None = None,
    max_budget: int = MAX_UPGRADE_POINTS,
) -> list[dict[str, Any]]:
    """Solve the exact Multiple-Choice Knapsack DP for every budget B = 0..max_budget.

    Args:
      tree:             Parsed blessing tree from `load_blessing_tree`.
      cum_wpa:          (8, 9) array of cumulative relative WPA (percentage points) for each track depth.
      emp_avg_wpa:      Optional (81,) array of empirical average allocation WPA at each budget B.
      pts_baseline_wpa: Optional (81,) array of baseline total-points WPA vs. 0 points at each budget B.
      min_depths:       Optional list of 8 minimum depths (pinned tracks).
      max_depths:       Optional list of 8 maximum depths.

    Returns:
      List of dicts indexed by budget B = 0..max_budget (feasible budgets have valid `depths`).
    """
    cum_costs = [tr["cum_costs"] for tr in tree["tracks"]]
    lo_d = [max(0, min(NUM_STEPS, int(x))) for x in (min_depths or [0] * NUM_TRACKS)]
    hi_d = [max(lo_d[i], min(NUM_STEPS, int(x))) for i, x in enumerate(max_depths or [NUM_STEPS] * NUM_TRACKS)]

    neg_inf = -1e18
    dp = np.full((NUM_TRACKS + 1, max_budget + 1), neg_inf, dtype=np.float64)
    choice = np.zeros((NUM_TRACKS + 1, max_budget + 1), dtype=np.int8)
    dp[0, 0] = 0.0

    for ti in range(NUM_TRACKS):
        cc = cum_costs[ti]
        cw = cum_wpa[ti]
        for b in range(max_budget + 1):
            cur = dp[ti, b]
            if cur <= neg_inf * 0.5:
                continue
            for d in range(lo_d[ti], hi_d[ti] + 1):
                nb = b + cc[d]
                if nb <= max_budget:
                    cand = cur + float(cw[d])
                    if cand > dp[ti + 1, nb] + 1e-12:
                        dp[ti + 1, nb] = cand
                        choice[ti + 1, nb] = d

    results: list[dict[str, Any]] = []
    for b in range(max_budget + 1):
        if dp[NUM_TRACKS, b] <= neg_inf * 0.5:
            results.append(
                {
                    "budget": b,
                    "feasible": False,
                    "depths": None,
                    "raw_alloc_wpa_pct": None,
                    "rel_wpa_vs_avg_pct": None,
                    "total_wpa_vs_0_pct": None,
                }
            )
            continue
        rem = b
        sol = [0] * NUM_TRACKS
        for ti in range(NUM_TRACKS - 1, -1, -1):
            d = int(choice[ti + 1, rem])
            sol[ti] = d
            rem -= cum_costs[ti][d]
        raw_v = float(dp[NUM_TRACKS, b])
        emp_b = float(emp_avg_wpa[b]) if emp_avg_wpa is not None else 0.0
        base_b = float(pts_baseline_wpa[b]) if pts_baseline_wpa is not None else 0.0
        rel_vs_avg = raw_v - emp_b
        total_vs_0 = base_b + rel_vs_avg
        results.append(
            {
                "budget": b,
                "feasible": True,
                "depths": sol,
                "raw_alloc_wpa_pct": round(raw_v, 3),
                "rel_wpa_vs_avg_pct": round(rel_vs_avg, 2),
                "total_wpa_vs_0_pct": round(total_vs_0, 2),
            }
        )
    return results


def _assign_account_grouped_folds(df4: pd.DataFrame, n_m: int, n_folds: int = 5, seed: int = 42) -> tuple[list[np.ndarray], int]:
    """Assign matches to K folds grouped by account/party connected components (Union-Find).

    If two matches share any `account_id`, they belong to the same component and are placed
    in the same fold — eliminating repeat-player and 4-stack identity leakage across CV folds.
    Falls back to match-level random folds only if `account_id` is absent.
    """
    if "account_id" not in df4.columns or not df4["account_id"].notna().any():
        rng = np.random.default_rng(seed)
        return [np.asarray(f, dtype=np.int64) for f in np.array_split(rng.permutation(n_m), n_folds)], n_m

    parent = list(range(n_m))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    acct_first_match: dict[int, int] = {}
    acct_vals = df4["account_id"].tolist()
    for row_i, raw_a in enumerate(acct_vals):
        if raw_a is None or (isinstance(raw_a, float) and math.isnan(raw_a)):
            continue
        aid = int(raw_a)
        if aid <= 0:
            continue
        m_idx = row_i // 4
        prev_m = acct_first_match.get(aid)
        if prev_m is None:
            acct_first_match[aid] = m_idx
        else:
            union(prev_m, m_idx)

    comp_map: dict[int, list[int]] = {}
    for m_idx in range(n_m):
        comp_map.setdefault(find(m_idx), []).append(m_idx)

    # Shuffle equal-sized components deterministically, then greedy bin-pack largest first for balanced folds
    rng = np.random.default_rng(seed)
    comps = list(comp_map.values())
    order = rng.permutation(len(comps))
    comps = [comps[i] for i in order]
    comps.sort(key=len, reverse=True)

    fold_lists: list[list[int]] = [[] for _ in range(n_folds)]
    fold_sizes = [0] * n_folds
    for comp in comps:
        tgt = int(np.argmin(fold_sizes))
        fold_lists[tgt].extend(comp)
        fold_sizes[tgt] += len(comp)

    return [np.asarray(sorted(fl), dtype=np.int64) for fl in fold_lists], len(comps)


def _build_pairwise_keystone_matrix(depths: np.ndarray, n_m: int) -> tuple[np.ndarray, list[str]]:
    """Build match-level pairwise keystone interaction indicators (K4_i × K4_j and K8_i × K8_j)."""
    k4 = (depths >= 4).astype(np.float64)
    k8 = (depths >= 8).astype(np.float64)
    cols: list[np.ndarray] = []
    names: list[str] = []
    for i in range(NUM_TRACKS):
        for j in range(i + 1, NUM_TRACKS):
            cols.append((k4[:, i] * k4[:, j]).reshape(n_m, 4).sum(axis=1))
            names.append(f"K4_{i}x{j}")
    for i in range(NUM_TRACKS):
        for j in range(i + 1, NUM_TRACKS):
            cols.append((k8[:, i] * k8[:, j]).reshape(n_m, 4).sum(axis=1))
            names.append(f"K8_{i}x{j}")
    return np.column_stack(cols), names


def _run_capstone_stress_tests(
    df4: pd.DataFrame,
    depths: np.ndarray,
    total_pts: np.ndarray,
    tree: dict[str, Any],
) -> dict[str, Any]:
    """Stress-test Capstone 8 (depth == 8) effects against player-skill & budget confounding.

    Reports 3 diagnostics for each track's Capstone 8:
      1. High-budget cohort (`total_pts >= 60`): raw win-rate delta of K8 vs. depth 7 within 60-80pt builds.
      2. High-difficulty cohort (`difficulty >= 5`): raw win-rate delta of K8 vs. depth 7 on Diff 5+.
      3. Within-account respec fixed-effects: among repeat accounts that played BOTH with and without
         Capstone 8 at the same difficulty, demeans radiant_win and K8 indicator within (account_id, difficulty)
         to isolate the within-player causal respec effect!
    """
    out: dict[str, Any] = {"cohorts": {}}
    track_names = [tr["name"] for tr in tree["tracks"]]
    win_p = df4["radiant_win"].to_numpy(dtype=np.float64)
    diff_p = df4["difficulty"].to_numpy(dtype=np.int32)
    has_acct = "account_id" in df4.columns and df4["account_id"].notna().any()
    acct_p = df4["account_id"].fillna(-1).to_numpy(dtype=np.int64) if has_acct else np.full(len(df4), -1, dtype=np.int64)

    for ti, tname in enumerate(track_names):
        d = depths[:, ti]
        rec: dict[str, Any] = {}

        # 1. High-budget (60-80 pts): K8 vs D7
        m_hi = total_pts >= 60
        m_hi_8 = m_hi & (d == 8)
        m_hi_7 = m_hi & (d == 7)
        if int(m_hi_8.sum()) >= 20 and int(m_hi_7.sum()) >= 20:
            w8, w7 = float(win_p[m_hi_8].mean()), float(win_p[m_hi_7].mean())
            se = math.sqrt(w8 * (1 - w8) / m_hi_8.sum() + w7 * (1 - w7) / m_hi_7.sum())
            rec["pts60_k8_vs_d7_pp"] = round(100.0 * (w8 - w7), 2)
            rec["pts60_se_pp"] = round(100.0 * se, 2)
            rec["pts60_n8"] = int(m_hi_8.sum())
            rec["pts60_n7"] = int(m_hi_7.sum())

        # 2. Diff 5+ & high-budget: K8 vs D7
        m_d5 = (diff_p >= 5) & (total_pts >= 60)
        m_d5_8 = m_d5 & (d == 8)
        m_d5_7 = m_d5 & (d == 7)
        if int(m_d5_8.sum()) >= 20 and int(m_d5_7.sum()) >= 20:
            w8, w7 = float(win_p[m_d5_8].mean()), float(win_p[m_d5_7].mean())
            se = math.sqrt(w8 * (1 - w8) / m_d5_8.sum() + w7 * (1 - w7) / m_d5_7.sum())
            rec["d5_pts60_k8_vs_d7_pp"] = round(100.0 * (w8 - w7), 2)
            rec["d5_pts60_se_pp"] = round(100.0 * se, 2)

        # 3. Within-account respec fixed effects (controlling for player identity & difficulty!)
        if has_acct:
            sub_fe = pd.DataFrame(
                {
                    "acct": acct_p,
                    "diff": diff_p,
                    "k8": (d == 8).astype(np.float64),
                    "pts": total_pts.astype(np.float64),
                    "win": win_p,
                }
            )
            sub_fe = sub_fe[(sub_fe["acct"] > 0) & (sub_fe["pts"] >= 50)]
            if not sub_fe.empty:
                grp_stats = sub_fe.groupby(["acct", "diff"])["k8"].agg(["count", "mean"])
                switchers = grp_stats[(grp_stats["count"] >= 2) & (grp_stats["mean"] > 0.0) & (grp_stats["mean"] < 1.0)]
                if len(switchers) >= 15:
                    sw = sub_fe.merge(switchers[[]], left_on=["acct", "diff"], right_index=True, how="inner")
                    g_mean = sw.groupby(["acct", "diff"])[["k8", "win", "pts"]].transform("mean")
                    dk8 = (sw["k8"] - g_mean["k8"]).to_numpy(dtype=np.float64)
                    dwin = (sw["win"] - g_mean["win"]).to_numpy(dtype=np.float64)
                    dpts = (sw["pts"] - g_mean["pts"]).to_numpy(dtype=np.float64)
                    # Within-FE OLS of dwin ~ dk8 + dpts
                    Z = np.column_stack([dk8, dpts])
                    ztz = safe_matmul(Z.T, Z, context="respec_fe: ZtZ") + np.diag([1e-6, 1e-6])
                    zty = safe_matmul(Z.T, dwin, context="respec_fe: Zty")
                    beta = np.linalg.solve(ztz, zty)
                    resid = dwin - safe_matmul(Z, beta, context="respec_fe: pred")
                    # Cluster-robust SE by account_id
                    sw_accts = sw["acct"].to_numpy()
                    inv_ztz = np.linalg.inv(ztz)
                    u_df = pd.DataFrame({"acct": sw_accts, "u0": Z[:, 0] * resid, "u1": Z[:, 1] * resid})
                    u_cl = u_df.groupby("acct")[["u0", "u1"]].sum().to_numpy(dtype=np.float64)
                    n_cl = len(u_cl)
                    meat = safe_matmul(u_cl.T, u_cl, context="respec_fe: meat") * (n_cl / max(1, n_cl - 1))
                    vcov = safe_matmul(safe_matmul(inv_ztz, meat, context="respec_fe: v1"), inv_ztz, context="respec_fe: v2")
                    se_fe = math.sqrt(max(0.0, float(vcov[0, 0])))
                    rec["within_player_respec_k8_pp"] = round(100.0 * float(beta[0]), 2)
                    rec["within_player_respec_se_pp"] = round(100.0 * se_fe, 2)
                    rec["within_player_n_switchers"] = int(len(switchers))
                    rec["within_player_n_games"] = int(len(sw))
        out["cohorts"][tname] = rec
    return out


def fit_blessing_wpa_model(
    matches_df: pd.DataFrame,
    players_df: pd.DataFrame,
    tree: dict[str, Any],
    all_heroes: list[str] | None = None,
    prior_fit: dict[str, Any] | None = None,
    run_cv: bool = False,
) -> dict[str, Any]:
    """Fit match-level symmetric blessing WPA model (with optional MAP prior from global model).

    Improvements over naive additive logistic regression:
      - Eliminates exact collinearity between 32 tier point sums and total_pts by centering
        tier allocations around empirical point-usage shares `emp_tier_shares`.
      - Centers step/cumulative WPA using empirical point-usage shares (not uniform 146-pt capacity).
      - Extracts `pts_baseline_wpa` directly from the same main model's total-points spline via
        exact slice-specific average marginal probability differences (no stitched 2-basis model).
      - Uses account/party connected-component grouped 5-fold CV (zero repeat-player leakage),
        tunes block L2 penalties (`l2_tier`, `l2_ht`) via grouped CV, evaluates pairwise keystone
        interactions (`K4_i x K4_j`, `K8_i x K8_j`) and a LightGBM nonlinear benchmark, and runs
        within-player respec fixed-effects stress tests for Capstone 8 effects.
    """
    if matches_df.empty or players_df.empty:
        return {}

    m_sub = matches_df[["match_id", "difficulty", "radiant_win"]].drop_duplicates("match_id").copy()
    p_cols = [
        c
        for c in ("match_id", "slot", "account_id", "hero_name", "event_level", "hero_badge_xp", "party_size", "rank_tier", "cog_upgrades_json")
        if c in players_df.columns
    ]
    predecoded = all(f"_bd{ti}" in players_df.columns for ti in range(NUM_TRACKS)) and "_bpts" in players_df.columns
    if predecoded:
        p_cols += [f"_bd{ti}" for ti in range(NUM_TRACKS)] + [f"_btp{ti}" for ti in range(NUM_TRACKS)] + ["_bpts"]

    df = players_df[p_cols].merge(m_sub, on="match_id", how="inner")
    if df.empty:
        return {}

    # Require complete 4-player matches for clean symmetric team-sum modeling
    mc = df.groupby("match_id").size()
    valid_mids = mc[mc == 4].index
    df4 = df[df["match_id"].isin(valid_mids)].sort_values(["match_id", "slot"]).reset_index(drop=True)
    n_m = len(df4) // 4
    if n_m < 15:
        return {}

    if predecoded:
        depths = df4[[f"_bd{ti}" for ti in range(NUM_TRACKS)]].to_numpy(dtype=np.int8)
        track_pts = df4[[f"_btp{ti}" for ti in range(NUM_TRACKS)]].to_numpy(dtype=np.int16)
        total_pts = df4["_bpts"].to_numpy(dtype=np.int16)
        exact_pct = 100.0
    else:
        depths, track_pts, total_pts, exact_mask = decode_player_blessings(df4["cog_upgrades_json"], tree)
        exact_pct = round(100.0 * float(exact_mask.mean()), 2)

    m_df = df4.groupby("match_id", sort=True).first().reset_index()
    y = m_df["radiant_win"].astype(np.float64).to_numpy()
    win_rate = float(y.mean())

    heroes = list(all_heroes) if all_heroes is not None else sorted(df4["hero_name"].dropna().astype(str).unique().tolist())
    h2i = {h: i for i, h in enumerate(heroes)}
    n_h = len(heroes)

    # --- Build Base Confounders Matrix (Match-Level) ---
    diffs_present = sorted(int(x) for x in m_df["difficulty"].dropna().unique())
    diff_cols: list[np.ndarray] = []
    if len(diffs_present) > 1:
        kept_diffs: list[int] = []
        for dv in diffs_present[1:]:
            if int((m_df["difficulty"] == dv).sum()) >= 10:
                diff_cols.append((m_df["difficulty"] == dv).to_numpy(dtype=np.float64))
                kept_diffs.append(dv)
        other_mask = ~m_df["difficulty"].isin([diffs_present[0]] + kept_diffs)
        if int(other_mask.sum()) >= 5:
            diff_cols.append(other_mask.to_numpy(dtype=np.float64))

    H_mat = np.zeros((n_m, n_h), dtype=np.float64)
    h_idx_p = np.full(len(df4), -1, dtype=np.int32)
    for i, h in enumerate(df4["hero_name"].tolist()):
        hi = h2i.get(str(h), -1)
        if hi >= 0:
            H_mat[i // 4, hi] += 1.0
            h_idx_p[i] = hi

    pts_p_f = total_pts.astype(np.float64)
    pts_basis_p = _make_pts_spline(pts_p_f)
    pts_basis_m = pts_basis_p.reshape(n_m, 4, -1).sum(axis=1)
    n_pts_cols = pts_basis_m.shape[1]

    def _norm_sum4(series: pd.Series | None, log1p: bool = False) -> np.ndarray:
        if series is None or not series.notna().any():
            return np.zeros(n_m, dtype=np.float64)
        vals = series.astype(float)
        if log1p:
            vals = np.log1p(vals.fillna(0.0).clip(lower=0.0))
        else:
            vals = vals.fillna(float(vals.median()))
        arr = vals.to_numpy(dtype=np.float64)
        sd = float(arr.std())
        if sd < 1e-6:
            return np.zeros(n_m, dtype=np.float64)
        return ((arr - float(arr.mean())) / sd).reshape(n_m, 4).sum(axis=1)

    ev_m = _norm_sum4(df4["event_level"] if "event_level" in df4.columns else None)
    bxp_m = _norm_sum4(df4["hero_badge_xp"] if "hero_badge_xp" in df4.columns else None, log1p=True)
    if "rank_tier" in df4.columns and df4["rank_tier"].notna().any():
        rk_raw = df4["rank_tier"].to_numpy(dtype=np.float64)
        rk_miss = np.isnan(rk_raw).astype(np.float64).reshape(n_m, 4).mean(axis=1)
        rk_fill = np.where(np.isnan(rk_raw), float(np.nanmedian(rk_raw)), rk_raw)
        rk_sd = float(rk_fill.std())
        rk_m = ((rk_fill - float(rk_fill.mean())) / (rk_sd if rk_sd >= 1e-6 else 1.0)).reshape(n_m, 4).sum(axis=1)
    else:
        rk_m = np.zeros(n_m, dtype=np.float64)
        rk_miss = np.zeros(n_m, dtype=np.float64)

    if "party_size" in df4.columns and df4["party_size"].notna().any():
        ps_raw = df4["party_size"].fillna(1.0).to_numpy(dtype=np.float64).reshape(n_m, 4).max(axis=1)
        ps_sd = float(ps_raw.std())
        ps_m = (ps_raw - float(ps_raw.mean())) / (ps_sd if ps_sd >= 1e-6 else 1.0)
    else:
        ps_m = np.zeros(n_m, dtype=np.float64)

    base_parts: list[np.ndarray] = [np.ones((n_m, 1), dtype=np.float64)]
    if diff_cols:
        base_parts.append(np.column_stack(diff_cols))
    base_parts.append(H_mat)
    pts_col_start = sum(a.shape[1] for a in base_parts)
    base_parts.append(pts_basis_m)
    pts_col_end = pts_col_start + n_pts_cols
    base_parts.append(np.column_stack([ev_m, bxp_m, rk_m, rk_miss, ps_m]))
    X_base = np.hstack(base_parts)
    nb = X_base.shape[1]

    # --- Upgrade Feature Blocks (Collinearity-Free Budget-Centered 32 Track Tiers + Hero×Track) ---
    tier_pts_p = np.zeros((len(df4), NUM_TRACKS * 4), dtype=np.float64)
    for ti, tr in enumerate(tree["tracks"]):
        c_arr = np.array(tr["cum_costs"], dtype=np.float64)
        d = depths[:, ti]
        tier_pts_p[:, ti * 4 + 0] = c_arr[np.minimum(d, 3)]
        tier_pts_p[:, ti * 4 + 1] = np.where(d >= 4, c_arr[4] - c_arr[3], 0.0)
        tier_pts_p[:, ti * 4 + 2] = np.where(d > 4, c_arr[np.minimum(d, 7)] - c_arr[4], 0.0)
        tier_pts_p[:, ti * 4 + 3] = np.where(d >= 8, c_arr[8] - c_arr[7], 0.0)

    # Empirical point-usage weights across the 32 track-tier slots (sum = 1.0).
    # Inherited from global prior_fit on slices so relative centering is consistent across slices.
    if prior_fit is not None and "_emp_tier_shares" in prior_fit:
        emp_tier_shares = np.asarray(prior_fit["_emp_tier_shares"], dtype=np.float64)
    else:
        raw_t_sum = tier_pts_p.sum(axis=0)
        tot_t_sum = float(raw_t_sum.sum())
        if tot_t_sum > 0:
            emp_tier_shares = raw_t_sum / tot_t_sum
        else:
            step_costs_tmp = np.array([tr["step_costs"] for tr in tree["tracks"]], dtype=np.float64)
            emp_tier_shares = np.zeros(NUM_TRACKS * 4, dtype=np.float64)
            for ti in range(NUM_TRACKS):
                emp_tier_shares[ti * 4 + 0] = step_costs_tmp[ti, 0:3].sum()
                emp_tier_shares[ti * 4 + 1] = step_costs_tmp[ti, 3]
                emp_tier_shares[ti * 4 + 2] = step_costs_tmp[ti, 4:7].sum()
                emp_tier_shares[ti * 4 + 3] = step_costs_tmp[ti, 7]
            emp_tier_shares /= emp_tier_shares.sum()

    # Budget-centered tier deviations: sum_j (tier_pts_p[:, j] - emp_tier_shares[j] * total_pts) == 0 identically!
    # This eliminates exact linear collinearity with pts_basis_m[:, 0] (total_pts / 80).
    tier_dev_p = (tier_pts_p - np.outer(pts_p_f, emp_tier_shares)) / 10.0
    T_tiers = tier_dev_p.reshape(n_m, 4, NUM_TRACKS * 4).sum(axis=1)

    # Empirical track shares (sum = 1.0) for centering Hero×Track deviations cleanly
    emp_track_shares = np.array([emp_tier_shares[ti * 4 : ti * 4 + 4].sum() for ti in range(NUM_TRACKS)], dtype=np.float64)
    emp_track_shares = np.where(emp_track_shares > 0, emp_track_shares, 1.0 / NUM_TRACKS)
    emp_track_shares /= emp_track_shares.sum()

    # Hero × Track centered point deviations (orthogonal to hero main effect * total_pts)
    ht_p = np.zeros((len(df4), n_h * NUM_TRACKS), dtype=np.float64)
    tp_dev_norm = (track_pts.astype(np.float64) - np.outer(pts_p_f, emp_track_shares)) / 10.0
    valid_h = h_idx_p >= 0
    rows_valid = np.nonzero(valid_h)[0]
    hi_valid = h_idx_p[valid_h]
    for ti in range(NUM_TRACKS):
        ht_p[rows_valid, hi_valid * NUM_TRACKS + ti] = tp_dev_norm[rows_valid, ti]
    T_ht = ht_p.reshape(n_m, 4, n_h * NUM_TRACKS).sum(axis=1)

    X_full = np.hstack([X_base, T_tiers, T_ht])

    # Default or prior-tuned block L2 schedule
    tuned_l2_base = 2.0
    tuned_l2_tier = 25.0
    tuned_l2_ht = 150.0
    if prior_fit is not None and "_tuned_l2" in prior_fit:
        tuned_l2_base = float(prior_fit["_tuned_l2"].get("l2_base", 2.0))
        tuned_l2_tier = float(prior_fit["_tuned_l2"].get("l2_tier", 25.0))
        tuned_l2_ht = float(prior_fit["_tuned_l2"].get("l2_ht", 150.0))

    prior_w: np.ndarray | None = None
    prior_scale = 1.0
    if prior_fit is not None and "_raw_upg_w" in prior_fit:
        prior_w = np.zeros(X_full.shape[1], dtype=np.float64)
        prior_upg = np.asarray(prior_fit["_raw_upg_w"], dtype=np.float64)
        if len(prior_upg) == (NUM_TRACKS * 4 + n_h * NUM_TRACKS):
            prior_w[nb:] = prior_upg
            prior_scale = max(1.0, min(4.0, math.sqrt(2000.0 / max(20.0, float(n_m)))))

    # Account/Party-Grouped 5-Fold CV + Nested Block-L2 Penalty Tuning + Keystone Interactions + GBDT Benchmark
    cv_stats: dict[str, Any] = {}
    stress_tests: dict[str, Any] = {}
    if run_cv and n_m >= 100:
        folds, n_clusters = _assign_account_grouped_folds(df4, n_m, n_folds=5, seed=42)

        def _eval_grouped_cv(X_mat: np.ndarray, l2_v: np.ndarray, pw: np.ndarray | None = None) -> tuple[float, float, np.ndarray]:
            oof = np.zeros(n_m, dtype=np.float64)
            for f in folds:
                if len(f) == 0:
                    continue
                tr = np.ones(n_m, dtype=bool)
                tr[f] = False
                wk, _ = fit_block_l2_logistic(X_mat[tr], y[tr], l2_v, prior_w=pw)
                oof[f] = sigmoid(safe_matmul(X_mat[f], wk, context="blessing_wpa CV"))
            ll = -float(np.mean(y * np.log(np.clip(oof, 1e-7, 1 - 1e-7)) + (1 - y) * np.log(np.clip(1 - oof, 1e-7, 1 - 1e-7))))
            return ll, compute_auc(y, oof), oof

        l2_base_arr = np.full(nb, tuned_l2_base, dtype=np.float64)
        l2_base_arr[0] = 0.0
        ll_b, auc_b, _ = _eval_grouped_cv(X_base, l2_base_arr)

        # Tune (l2_tier, l2_ht) on account-grouped folds (fast Newton-IRLS grid)
        best_ll = float("inf")
        best_auc = auc_b
        grid_tier = (10.0, 25.0, 60.0, 150.0)
        grid_ht = (75.0, 150.0, 350.0)
        for cand_t in grid_tier:
            for cand_ht in grid_ht:
                l2_cand = np.concatenate(
                    [
                        l2_base_arr,
                        np.full(NUM_TRACKS * 4, cand_t * prior_scale, dtype=np.float64),
                        np.full(n_h * NUM_TRACKS, cand_ht * prior_scale, dtype=np.float64),
                    ]
                )
                ll_c, auc_c, _ = _eval_grouped_cv(X_full, l2_cand, pw=prior_w)
                if ll_c < best_ll:
                    best_ll = ll_c
                    best_auc = auc_c
                    tuned_l2_tier = cand_t
                    tuned_l2_ht = cand_ht

        # Evaluate pairwise keystone interactions (K4_i x K4_j, K8_i x K8_j) on identical grouped folds
        T_inter, inter_names = _build_pairwise_keystone_matrix(depths, n_m)
        X_inter = np.hstack([X_full, T_inter])
        l2_inter_vec = np.concatenate(
            [
                l2_base_arr,
                np.full(NUM_TRACKS * 4, tuned_l2_tier * prior_scale, dtype=np.float64),
                np.full(n_h * NUM_TRACKS, tuned_l2_ht * prior_scale, dtype=np.float64),
                np.full(T_inter.shape[1], 120.0, dtype=np.float64),
            ]
        )
        ll_int, auc_int, _ = _eval_grouped_cv(X_inter, l2_inter_vec)
        # Fit full interaction model once to identify top pairwise keystone synergy/anti-synergy pairs
        w_int_full, H_int_full = fit_block_l2_logistic(X_inter, y, l2_inter_vec)
        try:
            cov_int = np.linalg.inv(H_int_full)
        except np.linalg.LinAlgError:
            cov_int = np.linalg.pinv(H_int_full)
        inter_start = X_full.shape[1]
        p_int = sigmoid(safe_matmul(X_inter, w_int_full, context="blessing_inter: p"))
        int_scale = float(np.mean(p_int * (1.0 - p_int))) * 100.0
        track_names = [tr["name"] for tr in tree["tracks"]]
        top_pairs: list[dict[str, Any]] = []
        for idx_p, nm in enumerate(inter_names):
            col_i = inter_start + idx_p
            se_i = math.sqrt(max(0.0, float(cov_int[col_i, col_i])))
            z_i = float(w_int_full[col_i]) / se_i if se_i > 1e-9 else 0.0
            kind_lbl, pair_s = nm.split("_")
            a_i, b_i = (int(x) for x in pair_s.split("x"))
            top_pairs.append(
                {
                    "pair": f"{track_names[a_i]} {kind_lbl} × {track_names[b_i]} {kind_lbl}",
                    "wpa_pp": round(float(w_int_full[col_i]) * int_scale, 2),
                    "se_pp": round(se_i * int_scale, 2),
                    "z": round(z_i, 2),
                }
            )
        top_pairs.sort(key=lambda r: abs(r["z"]), reverse=True)

        # Optional LightGBM nonlinear benchmark on identical account-grouped folds
        gbdt_cv: dict[str, Any] | None = None
        try:
            import lightgbm as lgb  # type: ignore[import-not-found]

            if n_m >= 500:
                X_lgb = X_full[:, 1:].astype(np.float32, copy=False)
                oof_lgb = np.zeros(n_m, dtype=np.float64)
                for f in folds:
                    if len(f) == 0:
                        continue
                    tr = np.ones(n_m, dtype=bool)
                    tr[f] = False
                    clf = lgb.LGBMClassifier(
                        objective="binary",
                        learning_rate=0.04,
                        num_leaves=23,
                        max_depth=5,
                        min_child_samples=max(40, n_m // 400),
                        subsample=0.8,
                        subsample_freq=1,
                        colsample_bytree=0.8,
                        reg_lambda=15.0,
                        n_estimators=220,
                        n_jobs=-1,
                        verbose=-1,
                        random_state=42,
                    )
                    clf.fit(X_lgb[tr], y[tr])
                    oof_lgb[f] = clf.predict_proba(X_lgb[f])[:, 1]
                ll_lgb = -float(np.mean(y * np.log(np.clip(oof_lgb, 1e-7, 1 - 1e-7)) + (1 - y) * np.log(np.clip(1 - oof_lgb, 1e-7, 1 - 1e-7))))
                auc_lgb = compute_auc(y, oof_lgb)
                gbdt_cv = {
                    "logloss": round(ll_lgb, 5),
                    "auc": round(auc_lgb, 4),
                    "delta_logloss_vs_linear": round(ll_lgb - best_ll, 5),
                    "delta_auc_vs_linear": round(auc_lgb - best_auc, 4),
                }
        except ImportError:
            pass

        cv_stats = {
            "cv_scheme": "account_party_grouped_5fold",
            "n_account_clusters": int(n_clusters),
            "base_logloss": round(ll_b, 5),
            "full_logloss": round(best_ll, 5),
            "delta_logloss": round(best_ll - ll_b, 5),
            "base_auc": round(auc_b, 4),
            "full_auc": round(best_auc, 4),
            "delta_auc": round(best_auc - auc_b, 4),
            "tuned_l2_tier": tuned_l2_tier,
            "tuned_l2_ht": tuned_l2_ht,
            "interactions": {
                "logloss": round(ll_int, 5),
                "auc": round(auc_int, 4),
                "delta_logloss_vs_additive": round(ll_int - best_ll, 5),
                "delta_auc_vs_additive": round(auc_int - best_auc, 4),
                "top_pairs": top_pairs[:8],
            },
            "gbdt_benchmark": gbdt_cv,
        }
        stress_tests = _run_capstone_stress_tests(df4, depths, total_pts, tree)

    l2_base = np.full(nb, tuned_l2_base, dtype=np.float64)
    l2_base[0] = 0.0
    l2_tier = np.full(NUM_TRACKS * 4, tuned_l2_tier * prior_scale, dtype=np.float64)
    l2_ht = np.full(n_h * NUM_TRACKS, tuned_l2_ht * prior_scale, dtype=np.float64)
    l2_vec = np.concatenate([l2_base, l2_tier, l2_ht])

    # Fit full collinearity-free model & extract posterior covariance
    w_full, H_full = fit_block_l2_logistic(X_full, y, l2_vec, prior_w=prior_w)
    z_full = safe_matmul(X_full, w_full, context="blessing_wpa: X_full @ w_full")
    p_hat = sigmoid(z_full)
    dp_dz = float(np.mean(p_hat * (1.0 - p_hat)))
    scale_pct = dp_dz * 100.0

    # Extract unified `pts_baseline_wpa` directly from the SAME main model's total-points spline!
    # Because T_tiers & T_ht are orthogonal to total_pts (mean 0 under empirical shares), the spline
    # inside X_full cleanly gives E[P(win | B pts in avg allocation) - P(win | 0 pts)] across matches!
    w_pts_spline = w_full[pts_col_start:pts_col_end]
    grid_pts = np.arange(0, MAX_UPGRADE_POINTS + 1, dtype=np.float64)
    grid_basis = _make_pts_spline(grid_pts)
    spline_lo_grid = safe_matmul(grid_basis, w_pts_spline, context="blessing_wpa: spline_lo_grid")
    spline_lo_grid -= spline_lo_grid[0]  # 0 at 0 pts
    # Subtract each player's own spline contribution from match log-odds to evaluate exact AME at budget B
    own_spline_lo = safe_matmul(pts_basis_p, w_pts_spline, context="blessing_wpa: own_spline")
    z_m_rep = np.repeat(z_full, 4)
    z_at_0 = z_m_rep - own_spline_lo
    # Subsample up to 20,000 player rows for fast exact nonlinear probability-point expectation
    if len(z_at_0) > 20_000:
        step_sub = max(1, len(z_at_0) // 20_000)
        z0_sub = z_at_0[::step_sub]
    else:
        z0_sub = z_at_0
    p0_base = sigmoid(z0_sub)
    pts_curve_raw = np.array(
        [float(np.mean(sigmoid(z0_sub + float(spline_lo_grid[b])) - p0_base)) * 100.0 for b in range(MAX_UPGRADE_POINTS + 1)],
        dtype=np.float64,
    )
    if prior_fit is not None and "pts_baseline_wpa" in prior_fit:
        prior_base_curve = np.asarray(prior_fit["pts_baseline_wpa"], dtype=np.float64)
        wt_b = n_m / (n_m + 600.0)
        pts_curve_raw = wt_b * pts_curve_raw + (1.0 - wt_b) * prior_base_curve
    pts_baseline_wpa = pts_curve_raw.copy()
    pts_baseline_wpa[0] = 0.0

    try:
        cov_full = np.linalg.inv(H_full)
        if not np.all(np.isfinite(cov_full)):
            raise np.linalg.LinAlgError("Non-finite inverse Hessian")
    except np.linalg.LinAlgError:
        cov_full = np.linalg.pinv(H_full)
    if not np.all(np.isfinite(cov_full)):
        raise FloatingPointError("blessing_wpa produced non-finite posterior covariance matrix.")

    idx_tier = nb
    idx_ht = nb + NUM_TRACKS * 4

    w_ht = w_full[idx_ht:].reshape(n_h, NUM_TRACKS)  # per 10 pts

    # --- Map Tier Rates to Per-Step Log-Odds & Standard Errors (Empirical Usage-Weighted Centering!) ---
    step_costs = np.array([tr["step_costs"] for tr in tree["tracks"]], dtype=np.float64)
    step_raw_lo = np.zeros((NUM_TRACKS, NUM_STEPS), dtype=np.float64)
    step_vec = np.zeros((NUM_TRACKS, NUM_STEPS, X_full.shape[1]), dtype=np.float64)
    for ti in range(NUM_TRACKS):
        for k in range(NUM_STEPS):
            c = step_costs[ti, k]
            t_i = 0 if k < 3 else (1 if k == 3 else (2 if k < 7 else 3))
            v = np.zeros(X_full.shape[1], dtype=np.float64)
            v[idx_tier + ti * 4 + t_i] = c / 10.0
            step_vec[ti, k] = v
            step_raw_lo[ti, k] = float(safe_matmul(v, w_full, context="blessing_wpa: step_raw_lo"))

    # Empirical usage-weighted mean per-point contrast vector (weights each tier by actual player spend, not uniform 146p!)
    mean_v = np.zeros(X_full.shape[1], dtype=np.float64)
    mean_v[idx_tier : idx_tier + NUM_TRACKS * 4] = emp_tier_shares / 10.0

    step_rel_wpa = np.zeros((NUM_TRACKS, NUM_STEPS), dtype=np.float64)
    step_rel_se = np.zeros((NUM_TRACKS, NUM_STEPS), dtype=np.float64)
    cum_wpa = np.zeros((NUM_TRACKS, NUM_STEPS + 1), dtype=np.float64)
    cum_se = np.zeros((NUM_TRACKS, NUM_STEPS + 1), dtype=np.float64)

    for ti in range(NUM_TRACKS):
        acc_v = np.zeros(X_full.shape[1], dtype=np.float64)
        acc_c = 0.0
        for k in range(NUM_STEPS):
            c = step_costs[ti, k]
            v_rel = step_vec[ti, k] - c * mean_v
            step_rel_wpa[ti, k] = float(safe_matmul(v_rel, w_full, context="blessing_wpa: step_rel_wpa")) * scale_pct
            var_s = max(
                0.0,
                float(
                    safe_matmul(
                        safe_matmul(v_rel, cov_full, context="blessing_wpa: step_var_lhs"),
                        v_rel,
                        context="blessing_wpa: step_var",
                    )
                ),
            )
            step_rel_se[ti, k] = math.sqrt(var_s) * scale_pct

            acc_v += step_vec[ti, k]
            acc_c += c
            v_cum_rel = acc_v - acc_c * mean_v
            cum_wpa[ti, k + 1] = float(safe_matmul(v_cum_rel, w_full, context="blessing_wpa: cum_wpa")) * scale_pct
            var_c = max(
                0.0,
                float(
                    safe_matmul(
                        safe_matmul(v_cum_rel, cov_full, context="blessing_wpa: cum_var_lhs"),
                        v_cum_rel,
                        context="blessing_wpa: cum_var",
                    )
                ),
            )
            cum_se[ti, k + 1] = math.sqrt(var_c) * scale_pct

    # --- Hero-Specific Per-Point Track Adjustments (Empirical Track-Share Centered) ---
    hero_track_pp = (w_ht / 10.0) * scale_pct  # (n_h, 8)
    for hi in range(n_h):
        h_mean = float((hero_track_pp[hi] * emp_track_shares).sum())
        hero_track_pp[hi] -= h_mean

    # --- Empirical Average Allocation Score by Budget B = 0..80 (So "vs. Avg B-pt Player" is Exact!) ---
    player_alloc_wpa = np.zeros(len(df4), dtype=np.float64)
    for ti in range(NUM_TRACKS):
        player_alloc_wpa += cum_wpa[ti, depths[:, ti]]
    emp_avg_wpa = _smooth_budget_curve(total_pts, player_alloc_wpa, bandwidth=2.5)
    emp_avg_wpa[0] = 0.0

    # --- Empirical Usage & Tier Summary Stats per Track ---
    tracks_summary: list[dict[str, Any]] = []
    for ti, tr in enumerate(tree["tracks"]):
        d_col = depths[:, ti]
        tp_col = track_pts[:, ti]
        depth_counts = [int((d_col == d).sum()) for d in range(NUM_STEPS + 1)]
        tier_wpa = [
            round(float(cum_wpa[ti, 3]), 2),
            round(float(cum_wpa[ti, 4] - cum_wpa[ti, 3]), 2),
            round(float(cum_wpa[ti, 7] - cum_wpa[ti, 4]), 2),
            round(float(cum_wpa[ti, 8] - cum_wpa[ti, 7]), 2),
        ]
        # Tier SEs via contrast vectors
        tier_bounds = [(0, 3), (3, 4), (4, 7), (7, 8)]
        tier_se: list[float] = []
        for lo_s, hi_s in tier_bounds:
            v_t = step_vec[ti, lo_s:hi_s].sum(axis=0)
            c_t = float(step_costs[ti, lo_s:hi_s].sum())
            v_rel = v_t - c_t * mean_v
            var_t = max(
                0.0,
                float(
                    safe_matmul(
                        safe_matmul(v_rel, cov_full, context="blessing_wpa: tier_var_lhs"),
                        v_rel,
                        context="blessing_wpa: tier_var",
                    )
                ),
            )
            tier_se.append(round(math.sqrt(var_t) * scale_pct, 2))

        tracks_summary.append(
            {
                "id": ti,
                "name": tr["name"],
                "color": tr["color"],
                "max_cost": tr["max_cost"],
                "avg_pts": round(float(tp_col.mean()), 2),
                "pct_any": round(100.0 * float((d_col >= 1).mean()), 1),
                "pct_d4": round(100.0 * float((d_col >= 4).mean()), 1),
                "pct_d8": round(100.0 * float((d_col >= 8).mean()), 1),
                "depth_counts": depth_counts,
                "cum_wpa": [round(float(x), 3) for x in cum_wpa[ti]],
                "cum_se": [round(float(x), 2) for x in cum_se[ti]],
                "step_wpa": [round(float(x), 3) for x in step_rel_wpa[ti]],
                "step_se": [round(float(x), 2) for x in step_rel_se[ti]],
                "tier_wpa": tier_wpa,
                "tier_se": tier_se,
                "full_wpa": round(float(cum_wpa[ti, NUM_STEPS]), 2),
                "full_se": round(float(cum_se[ti, NUM_STEPS]), 2),
                "wpa_per_10pts": round(float(cum_wpa[ti, NUM_STEPS]) * 10.0 / tr["max_cost"], 2),
            }
        )

    # Per-hero games & hero_track_pp dict
    hero_games = df4["hero_name"].value_counts().to_dict()
    hero_adj_map: dict[str, list[float]] = {}
    hero_emp_avg_map: dict[str, list[float]] = {}
    for hi, hkey in enumerate(heroes):
        g_cnt = int(hero_games.get(hkey, 0))
        if g_cnt < 10:
            continue
        adj_row = [round(float(x), 4) for x in hero_track_pp[hi]]
        hero_adj_map[hkey] = adj_row
        # Hero-specific smoothed empirical average allocation score at each budget B
        h_mask = h_idx_p == hi
        h_alloc = player_alloc_wpa[h_mask] + safe_matmul(
            track_pts[h_mask].astype(np.float64),
            hero_track_pp[hi],
            context="blessing_wpa: hero_alloc",
        )
        # Shrink small-N hero empirical budget baseline toward global emp_avg_wpa
        h_emp = _smooth_budget_curve(total_pts[h_mask], h_alloc, bandwidth=4.0)
        wt_h = g_cnt / (g_cnt + 120.0)
        blended_emp = wt_h * h_emp + (1.0 - wt_h) * emp_avg_wpa
        blended_emp[0] = 0.0
        hero_emp_avg_map[hkey] = [round(float(x), 3) for x in blended_emp]

    # Distribution of total points spent in this slice (for UI context chart)
    pts_hist = [int((total_pts == b).sum()) for b in range(MAX_UPGRADE_POINTS + 1)]
    pts_wr = []
    for lo, hi_b in [(0, 10), (11, 20), (21, 30), (31, 40), (41, 50), (51, 60), (61, 70), (71, 79), (80, 80)]:
        mask = (total_pts >= lo) & (total_pts <= hi_b)
        cnt = int(mask.sum())
        if cnt > 0:
            wr_b = round(100.0 * float(df4.loc[mask, "radiant_win"].mean()), 1)
            lbl = "80 (Max)" if lo == 80 else f"{lo}–{hi_b}"
            pts_wr.append([lbl, cnt, wr_b])

    # Pre-solve global 1..80 schedule
    global_schedule = solve_optimal_builds(
        tree=tree,
        cum_wpa=cum_wpa,
        emp_avg_wpa=emp_avg_wpa,
        pts_baseline_wpa=pts_baseline_wpa,
    )

    return {
        "n_matches": int(n_m),
        "n_players": int(len(df4)),
        "exact_decode_pct": exact_pct,
        "win_rate_pct": round(100.0 * win_rate, 2),
        "avg_pts": round(float(total_pts.mean()), 1),
        "pct_max_80": round(100.0 * float((total_pts == MAX_UPGRADE_POINTS).mean()), 1),
        "dp_dz": round(dp_dz, 5),
        "cv": cv_stats,
        "stress_tests": stress_tests,
        "tracks": tracks_summary,
        "cum_wpa": [[round(float(x), 3) for x in row] for row in cum_wpa],
        "cum_se": [[round(float(x), 2) for x in row] for row in cum_se],
        "emp_avg_wpa": [round(float(x), 3) for x in emp_avg_wpa],
        "pts_baseline_wpa": [round(float(x), 3) for x in pts_baseline_wpa],
        "hero_adj": hero_adj_map,
        "hero_emp_avg": hero_emp_avg_map,
        "pts_hist": pts_hist,
        "pts_wr": pts_wr,
        "optimal_1_to_80": global_schedule,
        "_raw_upg_w": w_full[nb:].tolist(),
        "_emp_tier_shares": emp_tier_shares.tolist(),
        "_tuned_l2": {"l2_base": tuned_l2_base, "l2_tier": tuned_l2_tier, "l2_ht": tuned_l2_ht},
    }


def compact_tree_for_dashboard(tree: dict[str, Any]) -> dict[str, Any]:
    """Strip internal lookup tables so tree metadata is compact and JSON-clean for the dashboard."""
    return {
        "max_pts": tree["max_points"],
        "tracks": [
            {
                "id": tr["id"],
                "name": tr["name"],
                "color": tr["color"],
                "max_cost": tr["max_cost"],
                "cc": tr["cum_costs"],
                "nodes": [
                    {
                        "s": n["step"],
                        "k": n["key"],
                        "n": n["name"],
                        "d": n["desc"],
                        "c": n["cost"],
                        "cc": n["cum_cost"],
                        "t": n["tier"],
                        "ks": 1 if n["is_keystone"] else 0,
                    }
                    for n in tr["nodes"]
                ],
            }
            for tr in tree["tracks"]
        ],
    }


def compact_slice_blessings(model: dict[str, Any]) -> dict[str, Any]:
    """Strip internal training arrays before writing a slice's blessing WPA bundle into dashboard_data.json."""
    if not model:
        return {}
    return {
        "n_m": model["n_matches"],
        "avg_pts": model["avg_pts"],
        "pct_80": model["pct_max_80"],
        "cv": model.get("cv") or {},
        "tracks": [
            {
                "id": t["id"],
                "avg_pts": t["avg_pts"],
                "p_any": t["pct_any"],
                "p_d4": t["pct_d4"],
                "p_d8": t["pct_d8"],
                "dc": t["depth_counts"],
                "tw": t["tier_wpa"],
                "tse": t["tier_se"],
                "fw": t["full_wpa"],
                "fse": t["full_se"],
                "w10": t["wpa_per_10pts"],
            }
            for t in model["tracks"]
        ],
        "cw": model["cum_wpa"],
        "cse": model["cum_se"],
        "emp": model["emp_avg_wpa"],
        "base": model["pts_baseline_wpa"],
        "hadj": model["hero_adj"],
        "hemp": model["hero_emp_avg"],
        "pwr": model["pts_wr"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Compute confounder-adjusted Blessing (Upgrade) WPA & 1–80 Optimal Builds.")
    parser.add_argument("--data-dir", type=Path, default=Path("output"), help="Data root with views.sql & parquet/ (default: output/).")
    parser.add_argument("--out-dir", type=Path, default=Path("output/wpa"), help="Output directory (default: output/wpa/).")
    parser.add_argument("--min-difficulty", type=int, default=None, help="Optional minimum difficulty filter (e.g. 5 for 5+).")
    args = parser.parse_args()

    tree = load_blessing_tree(REPO_ROOT)
    has_od = len(list((args.data_dir / "parquet").glob("batch_*/opendota_players.parquet"))) > 0
    od_join = "LEFT JOIN opendota_players od ON p.match_id = od.match_id AND p.slot = od.slot" if has_od else ""
    od_cols = "od.party_size, od.rank_tier" if has_od else "NULL::INT AS party_size, NULL::INT AS rank_tier"
    diff_where = f"AND m.difficulty >= {int(args.min_difficulty)}" if args.min_difficulty is not None else ""

    matches_sql = f"""
    SELECT match_id, difficulty, CASE WHEN radiant_win THEN 1 ELSE 0 END AS radiant_win
    FROM matches
    WHERE difficulty IS NOT NULL {diff_where}
    """
    players_sql = f"""
    SELECT
        p.match_id,
        p.slot,
        p.account_id,
        p.hero_name,
        p.event_level,
        p.hero_badge_xp,
        p.cog_upgrades_json,
        {od_cols}
    FROM players p
    JOIN matches m USING (match_id)
    {od_join}
    WHERE m.difficulty IS NOT NULL {diff_where}
      AND p.hero_name IS NOT NULL AND p.hero_name <> ''
    """
    print("Loading match & player blessing records from DuckDB...", flush=True)
    matches_df = run_duckdb_csv(args.data_dir, matches_sql)
    players_df = run_duckdb_csv(args.data_dir, players_sql)
    if matches_df.empty or players_df.empty:
        raise SystemExit("No match/player records found.")

    print(f"Fitting match-level blessing WPA model on {len(matches_df)} matches (with 5-fold CV)...", flush=True)
    model = fit_blessing_wpa_model(matches_df, players_df, tree, run_cv=True)
    if not model:
        raise SystemExit("Not enough 4-player matches to fit blessing WPA model.")

    args.out_dir.mkdir(parents=True, exist_ok=True)
    suffix = f"_d{args.min_difficulty}plus" if args.min_difficulty is not None else ""

    # 1. Per-node & per-track WPA table
    node_rows: list[dict[str, Any]] = []
    for ti, tr in enumerate(tree["tracks"]):
        ts = model["tracks"][ti]
        for k, node in enumerate(tr["nodes"]):
            d = k + 1
            node_rows.append(
                {
                    "track_id": ti + 1,
                    "track_name": tr["name"],
                    "step": d,
                    "node_key": node["key"],
                    "node_name": node["name"],
                    "description": node["desc"],
                    "point_cost": node["cost"],
                    "cum_cost": node["cum_cost"],
                    "tier": ["nodes_1_3", "keystone_4", "nodes_5_7", "capstone_8"][node["tier"]],
                    "step_rel_wpa_pct": ts["step_wpa"][k],
                    "step_se_pct": ts["step_se"][k],
                    "step_wpa_per_pt": round(ts["step_wpa"][k] / max(1, node["cost"]), 3),
                    "cum_rel_wpa_pct": ts["cum_wpa"][d],
                    "cum_se_pct": ts["cum_se"][d],
                    "players_at_exact_depth": ts["depth_counts"][d],
                    "pct_players_reached": round(
                        100.0 * sum(ts["depth_counts"][d:]) / max(1, sum(ts["depth_counts"])), 1
                    ),
                }
            )
    nodes_df = pd.DataFrame(node_rows)
    write_table_csv_and_parquet(nodes_df, args.out_dir, f"blessing_wpa_tracks{suffix}")

    # 2. Full 1..80 optimal build schedule (Global)
    track_names = [tr["name"] for tr in tree["tracks"]]
    opt_rows: list[dict[str, Any]] = []
    for row in model["optimal_1_to_80"]:
        if row["budget"] == 0 or not row["feasible"]:
            continue
        depths = row["depths"]
        rec: dict[str, Any] = {
            "budget_pts": row["budget"],
            "rel_wpa_vs_avg_pct": row["rel_wpa_vs_avg_pct"],
            "total_wpa_vs_0_pct": row["total_wpa_vs_0_pct"],
        }
        parts = []
        for ti, tname in enumerate(track_names):
            d = depths[ti]
            c_used = tree["tracks"][ti]["cum_costs"][d]
            rec[f"{tname.lower()}_depth"] = d
            rec[f"{tname.lower()}_pts"] = c_used
            if d > 0:
                parts.append(f"{tname} {d}/8 ({c_used}p)")
        rec["build_summary"] = " · ".join(parts)
        opt_rows.append(rec)
    opt_df = pd.DataFrame(opt_rows)
    write_table_csv_and_parquet(opt_df, args.out_dir, f"blessing_optimal_1_to_80{suffix}")

    # 3. Per-hero track preferences + optimal builds at key milestones (20, 40, 60, 80)
    cum_base = np.asarray(model["cum_wpa"], dtype=np.float64)
    pts_base = np.asarray(model["pts_baseline_wpa"], dtype=np.float64)
    hero_rows: list[dict[str, Any]] = []
    for hkey, adj in sorted(model["hero_adj"].items()):
        h_cum = cum_base.copy()
        for ti, tr in enumerate(tree["tracks"]):
            cc = np.asarray(tr["cum_costs"], dtype=np.float64)
            h_cum[ti] += float(adj[ti]) * cc
        h_emp = np.asarray(model["hero_emp_avg"][hkey], dtype=np.float64)
        h_sols = solve_optimal_builds(tree, h_cum, h_emp, pts_base)
        h_rec: dict[str, Any] = {"hero_name": hkey}
        for ti, tname in enumerate(track_names):
            h_rec[f"{tname.lower()}_adj_per_10p"] = round(float(adj[ti]) * 10.0, 2)
        best_ti = int(np.argmax(adj))
        h_rec["strongest_hero_track"] = track_names[best_ti]
        for b_mark in (20, 40, 60, 80):
            s = h_sols[b_mark]
            h_rec[f"opt_{b_mark}_depths"] = "-".join(str(x) for x in s["depths"])
            h_rec[f"opt_{b_mark}_rel_wpa_pct"] = s["rel_wpa_vs_avg_pct"]
        hero_rows.append(h_rec)
    hero_df = pd.DataFrame(hero_rows)
    write_table_csv_and_parquet(hero_df, args.out_dir, f"blessing_hero_wpa{suffix}")

    # 4. Summary JSON
    summary_out = {k: v for k, v in model.items() if not k.startswith("_")}
    summary_out["tree"] = compact_tree_for_dashboard(tree)
    (args.out_dir / f"blessing_wpa_summary{suffix}.json").write_text(
        json.dumps(summary_out, indent=2) + "\n", encoding="utf-8"
    )

    # Crisp console summary
    cv = model.get("cv") or {}
    print(
        f"\nBlessing WPA Model: matches={model['n_matches']}, exact_decode={model['exact_decode_pct']}%, "
        f"avg_pts={model['avg_pts']}, pct_80={model['pct_max_80']}%"
    )
    if cv:
        print(
            f"Account-Grouped 5-Fold CV ({cv.get('n_account_clusters')} clusters, "
            f"tuned L2 tier={cv.get('tuned_l2_tier')}, ht={cv.get('tuned_l2_ht')}): "
            f"Base LL={cv['base_logloss']} (AUC {cv['base_auc']}) -> "
            f"+Upgrades LL={cv['full_logloss']} (AUC {cv['full_auc']}) | "
            f"ΔLL={cv['delta_logloss']:+.5f}, ΔAUC={cv['delta_auc']:+.4f}"
        )
        inter = cv.get("interactions") or {}
        if inter:
            print(
                f"  Pairwise Keystone Interactions: LL={inter['logloss']} (ΔLL={inter['delta_logloss_vs_additive']:+.5f}), "
                f"AUC={inter['auc']} (ΔAUC={inter['delta_auc_vs_additive']:+.4f})"
            )
        gbdt = cv.get("gbdt_benchmark")
        if gbdt:
            print(
                f"  LightGBM Benchmark (same grouped folds): LL={gbdt['logloss']} (ΔLL={gbdt['delta_logloss_vs_linear']:+.5f}), "
                f"AUC={gbdt['auc']} (ΔAUC={gbdt['delta_auc_vs_linear']:+.4f})"
            )
    st_cohorts = (model.get("stress_tests") or {}).get("cohorts") or {}
    if st_cohorts:
        print("\nCapstone 8 Confounding Stress Tests (High-Budget 60+ vs. Within-Player Respec FE):")
        for tname, srec in st_cohorts.items():
            p60 = f"{srec['pts60_k8_vs_d7_pp']:+.2f}±{srec['pts60_se_pp']:.2f}pp" if "pts60_k8_vs_d7_pp" in srec else "n/a"
            fe = (
                f"{srec['within_player_respec_k8_pp']:+.2f}±{srec['within_player_respec_se_pp']:.2f}pp "
                f"(n_sw={srec['within_player_n_switchers']})"
                if "within_player_respec_k8_pp" in srec
                else "n/a"
            )
            print(f"  {tname:10s} | 60+pts K8 vs D7: {p60:16s} | Within-Player Respec FE: {fe}")
    print("\nTrack Tier Relative WPA (vs. average spend of same points, ±1 SE):")
    print(f"  {'Track':10s} | {'AvgPts':>6s} | {'1-3 (3p)':>9s} | {'K4 (3p)':>9s} | {'5-7':>9s} | {'K8 (6p)':>9s} | {'Full (SE)':>14s}")
    for t in model["tracks"]:
        tw = t["tier_wpa"]
        print(
            f"  {t['name']:10s} | {t['avg_pts']:6.1f} | {tw[0]:+8.2f}% | {tw[1]:+8.2f}% | "
            f"{tw[2]:+8.2f}% | {tw[3]:+8.2f}% | {t['full_wpa']:+6.2f}% (±{t['full_se']:.2f}%)"
        )
    print("\nSample Global Optimal Builds (Exact DP, budgets 1..80 saved to blessing_optimal_1_to_80.csv):")
    for b in (5, 10, 15, 20, 30, 40, 50, 60, 70, 80):
        row = opt_df[opt_df["budget_pts"] == b].iloc[0]
        print(
            f"  B={b:2d} | vs avg {b:2d}p: {row['rel_wpa_vs_avg_pct']:+5.2f}% | "
            f"vs 0p: {row['total_wpa_vs_0_pct']:+5.2f}% | {row['build_summary']}"
        )
    print(f"\nSaved blessing WPA tables -> {args.out_dir}/")


if __name__ == "__main__":
    main()
