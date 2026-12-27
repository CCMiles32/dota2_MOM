"""Shared Stage-1 Baseline, Affordability, Cluster-Robust SE, and Empirical-Bayes WPA Core.

Single source of truth imported by both `analysis/shop_wpa.py` and
`analysis/export_dashboard_data.py` so SQL definitions, positivity/affordability filters,
Stage-1 out-of-fold cross-fitting, cluster-robust sandwich standard errors, and
DerSimonian-Laird Method-of-Moments Empirical Bayes shrinkage never drift.
"""

from __future__ import annotations

import io
import json
import math
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent

# Pick-1 Event NPCs with no dismiss button — exclude ~0.5% AFK/disconnected non-clicks from option WPA
FORCED_PICK_NPCS: set[str] = {
    "DoorPrize",
    "SouvenirDealer",
    "ScrollDealer",
    "OgreMagi",
    "Bashy",
    "Splashy",
    "Tonko",
    "Zappy",
    "Tubby",
}

DEFAULT_SCROLL_COSTS: dict[int, int] = {1: 500, 2: 1000, 3: 1600, 4: 2400}

# Exact discrete difficulty buckets up to 10, then coarse endless buckets (non-monotonic WRs!)
DIFF_EXACT_BUCKETS: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7, 8, 9, 10)


def load_scroll_costs(repo_root: Path = REPO_ROOT) -> dict[int, int]:
    """Load exact Valve enchantment scroll gold costs per affix level from data/mom_shop_rules.json."""
    rules_path = repo_root / "data" / "mom_shop_rules.json"
    if rules_path.exists():
        try:
            rules = json.loads(rules_path.read_text(encoding="utf-8"))
            raw = rules.get("enchantment_scroll_costs")
            if isinstance(raw, dict) and raw:
                return {int(k): int(v) for k, v in raw.items() if int(v) > 0}
            sp = rules.get("shop_params", {})
            base = sp.get("m_vecDefaultAffixGoldCosts")
            mult = float(sp.get("m_flAffixEnchantmentScrollPriceMultiplier", 2.0))
            if isinstance(base, list) and base:
                return {i + 1: int(round(float(c) * mult)) for i, c in enumerate(base)}
        except Exception:
            pass
    return dict(DEFAULT_SCROLL_COSTS)


def scroll_cost_sql_expr(
    affix_level_col: str = "s.affix_level",
    scroll_costs: dict[int, int] | None = None,
) -> str:
    """SQL CASE expression returning Valve's base enchantment scroll price for affix_level 1..4."""
    sc = scroll_costs or load_scroll_costs()
    cases = " ".join(f"WHEN {int(lvl)} THEN {int(cost)}" for lvl, cost in sorted(sc.items()))
    default_c = int(sc.get(2, 1000))
    return f"(CASE coalesce({affix_level_col}, 0) {cases} ELSE {default_c} END)"


def sql_esc_path(p: Path) -> str:
    return str(p.resolve()).replace("'", "''")


def run_duckdb_csv(data_dir: Path, sql: str) -> pd.DataFrame:
    """Execute a read-only SQL query against data_dir/views.sql and return a DataFrame."""
    views_sql = (data_dir / "views.sql").resolve()
    mom_items = (REPO_ROOT / "data" / "mom_items.parquet").resolve()
    mom_mods = (REPO_ROOT / "data" / "mom_modifiers.parquet").resolve()

    try:
        import duckdb  # type: ignore[import-not-found]

        con = duckdb.connect(":memory:")
        sql_low = sql.lower()
        for line in views_sql.read_text(encoding="utf-8").splitlines():
            ls = line.strip()
            if not ls or ls.startswith("--"):
                continue
            m = re.match(r"CREATE\s+OR\s+REPLACE\s+VIEW\s+(\w+)\s+AS\s+", ls, re.I)
            if m:
                vname = m.group(1).lower()
                if not re.search(rf"\b{re.escape(vname)}\b", sql_low):
                    continue
            con.execute(ls)
        if re.search(r"\bmom_items\b", sql_low):
            con.execute(f"CREATE OR REPLACE VIEW mom_items AS SELECT * FROM read_parquet('{sql_esc_path(mom_items)}');")
        if re.search(r"\bmom_modifiers\b", sql_low):
            con.execute(f"CREATE OR REPLACE VIEW mom_modifiers AS SELECT * FROM read_parquet('{sql_esc_path(mom_mods)}');")
        df = con.execute(sql).df()
        con.close()
        return df
    except ImportError:
        pass

    preamble = [
        f".read '{sql_esc_path(views_sql)}'",
        f"CREATE OR REPLACE VIEW mom_items AS SELECT * FROM read_parquet('{sql_esc_path(mom_items)}');",
        f"CREATE OR REPLACE VIEW mom_modifiers AS SELECT * FROM read_parquet('{sql_esc_path(mom_mods)}');",
        ".mode csv",
        ".headers on",
    ]
    full_sql = "\n".join(preamble) + "\n" + sql + "\n"

    if shutil.which("duckdb"):
        cmd = ["duckdb", "-light-mode", ":memory:"]
    elif shutil.which("nix"):
        cmd = ["nix", "shell", "nixpkgs#duckdb", "-c", "duckdb", "-light-mode", ":memory:"]
    else:
        raise RuntimeError(
            "DuckDB is required to query Parquet batches. Install the Python package (`pip install duckdb`) or the `duckdb` CLI."
        )

    proc = subprocess.run(cmd, input=full_sql, text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"DuckDB query failed:\n{proc.stderr}\nSQL:\n{sql}")

    stdout = proc.stdout.strip()
    if not stdout:
        return pd.DataFrame()
    return pd.read_csv(io.StringIO(stdout), low_memory=False)


def write_table_csv_and_parquet(df: pd.DataFrame, out_dir: Path, stem: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / f"{stem}.csv"
    pq_path = out_dir / f"{stem}.parquet"
    df.to_csv(csv_path, index=False)
    if len(df) == 0:
        return
    sql = (
        f"COPY (SELECT * FROM read_csv_auto('{sql_esc_path(csv_path)}')) "
        f"TO '{sql_esc_path(pq_path)}' (FORMAT PARQUET, COMPRESSION ZSTD);"
    )
    try:
        import duckdb  # type: ignore[import-not-found]

        con = duckdb.connect(":memory:")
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
            "DuckDB is required to write Parquet output. Install the Python package (`pip install duckdb`) or the `duckdb` CLI."
        )
    subprocess.run(cmd, input=sql, text=True, check=True, stdout=subprocess.DEVNULL)


# ---------------------------------------------------------------------------
# Pure-NumPy Math & Logistic / GBDT Helpers
# ---------------------------------------------------------------------------


def sigmoid(z: np.ndarray) -> np.ndarray:
    z = np.clip(z, -30.0, 30.0)
    return 1.0 / (1.0 + np.exp(-z))


def normal_cdf(x: np.ndarray | float) -> np.ndarray | float:
    """Standard normal CDF Phi(x) with zero scipy dependency."""
    arr = np.asarray(x, dtype=np.float64)
    inv_sqrt2 = 1.0 / math.sqrt(2.0)
    v_erf = np.vectorize(math.erf, otypes=[np.float64])
    out = 0.5 * (1.0 + v_erf(arr * inv_sqrt2))
    return float(out) if np.ndim(x) == 0 else out


def safe_matmul(a: np.ndarray, b: np.ndarray, *, context: str = "matmul") -> np.ndarray:
    """Compute a @ b while suppressing Apple Accelerate spurious BLAS FPE warnings (NumPy #28687)
    and actively asserting finite outputs so real overflow or NaN bugs fail loudly."""
    with np.errstate(divide="ignore", over="ignore", invalid="ignore"):
        res = np.matmul(a, b)
    if not np.all(np.isfinite(res)):
        a_ok = bool(np.all(np.isfinite(a)))
        b_ok = bool(np.all(np.isfinite(b)))
        raise FloatingPointError(
            f"Non-finite result in {context}: shapes {np.shape(a)} @ {np.shape(b)} "
            f"(lhs_finite={a_ok}, rhs_finite={b_ok})"
        )
    return res


def fit_l2_logistic(
    X: np.ndarray,
    y: np.ndarray,
    l2: float | np.ndarray = 10.0,
    max_iter: int = 35,
) -> np.ndarray:
    """Fit L2-regularized logistic regression via damped Newton-IRLS (unpenalized intercept in col 0)."""
    if not np.all(np.isfinite(X)) or not np.all(np.isfinite(y)):
        raise ValueError("fit_l2_logistic received non-finite values in X or y.")
    n, d = X.shape
    w = np.zeros(d, dtype=np.float64)
    p_bar = float(np.clip(y.mean(), 1e-4, 1.0 - 1e-4))
    w[0] = math.log(p_bar / (1.0 - p_bar))

    if np.ndim(l2) == 0:
        l2_vec = np.full(d, float(l2), dtype=np.float64)
        l2_vec[0] = 0.0
    else:
        l2_vec = np.asarray(l2, dtype=np.float64).copy()
        l2_vec[0] = 0.0
    reg = np.diag(l2_vec)
    eye_eps = np.eye(d, dtype=np.float64) * 1e-6

    for _ in range(max_iter):
        p = sigmoid(safe_matmul(X, w, context="fit_l2_logistic: X @ w"))
        wt = np.clip(p * (1.0 - p), 1e-6, 0.25)
        grad = safe_matmul(X.T, p - y, context="fit_l2_logistic: X.T @ (p - y)") + l2_vec * w
        H = safe_matmul(X.T * wt, X, context="fit_l2_logistic: Hessian") + reg + eye_eps
        try:
            step = np.linalg.solve(H, grad)
            if not np.all(np.isfinite(step)):
                raise np.linalg.LinAlgError("Non-finite Newton step")
        except np.linalg.LinAlgError:
            step = np.linalg.lstsq(H, grad, rcond=None)[0]
        if not np.all(np.isfinite(step)):
            raise FloatingPointError("fit_l2_logistic produced non-finite Newton step.")
        max_s = float(np.max(np.abs(step)))
        if max_s > 4.0:
            step *= 4.0 / max_s
        w -= step
        if max_s < 1e-6:
            break
    if not np.all(np.isfinite(w)):
        raise FloatingPointError("fit_l2_logistic converged to non-finite weights.")
    return w


def compute_auc(y_true: np.ndarray, y_score: np.ndarray) -> float:
    mask = np.isfinite(y_true) & np.isfinite(y_score)
    y_t = y_true[mask]
    y_s = y_score[mask]
    pos = y_t == 1
    neg = y_t == 0
    n_pos = int(pos.sum())
    n_neg = int(neg.sum())
    if n_pos == 0 or n_neg == 0:
        return float("nan")
    s = pd.Series(y_s).rank(method="average").to_numpy()
    auc = (s[pos].sum() - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)
    return float(auc)


def compute_brier(y_true: np.ndarray, y_prob: np.ndarray) -> tuple[float, float, float]:
    """Return (brier, null_brier, brier_skill_score)."""
    mask = np.isfinite(y_true) & np.isfinite(y_prob)
    if not np.any(mask):
        return (float("nan"), float("nan"), float("nan"))
    yt = y_true[mask].astype(np.float64)
    yp = y_prob[mask].astype(np.float64)
    brier = float(np.mean((yt - yp) ** 2))
    null_brier = float(np.mean((yt - yt.mean()) ** 2))
    bss = 1.0 - (brier / null_brier) if null_brier > 1e-12 else 0.0
    return (brier, null_brier, float(bss))


def difficulty_bucket_label(diff: int) -> str:
    """Bucket difficulty with exact tiers 1..10 and coarse endless buckets 11-12, 13-15, 16-20, 21+."""
    d = int(diff)
    if d <= 10:
        return str(max(1, d))
    if d <= 12:
        return "11-12"
    if d <= 15:
        return "13-15"
    if d <= 20:
        return "16-20"
    return "21+"


# ---------------------------------------------------------------------------
# Exact Component-Credit Remaining Cost Calculator
# ---------------------------------------------------------------------------


def load_item_cost_catalog(repo_root: Path = REPO_ROOT) -> tuple[dict[str, dict[str, Any]], dict[int, dict[str, Any]]]:
    """Load mom_items.json keyed by internal_name and item_id."""
    p = repo_root / "data" / "mom_items.json"
    raw = json.loads(p.read_text(encoding="utf-8"))
    by_internal: dict[str, dict[str, Any]] = {}
    by_id: dict[int, dict[str, Any]] = {}
    for k, rec in raw.items():
        iid = int(rec.get("item_id", k))
        iname = str(rec.get("internal_name", ""))
        comps = json.loads(rec.get("components_json") or "[]")
        item = {
            "item_id": iid,
            "internal_name": iname,
            "display_name": str(rec.get("display_name", iname)),
            "category": str(rec.get("category", "unknown")),
            "cost": int(rec.get("cost") or 0),
            "is_antique": bool(rec.get("is_antique", False)),
            "components": comps,
        }
        by_id[iid] = item
        if iname:
            by_internal[iname] = item
    return by_internal, by_id


def parse_inventory_item_names(inv_json: str | None) -> list[str]:
    """Extract list of owned item internal_names from inventory_after_offer_json."""
    if not inv_json or not isinstance(inv_json, str) or len(inv_json) < 3:
        return []
    try:
        arr = json.loads(inv_json)
    except Exception:
        return []
    if not isinstance(arr, list):
        return []
    out: list[str] = []
    for entry in arr:
        if isinstance(entry, dict):
            nm = entry.get("item_name")
            if isinstance(nm, str) and nm:
                out.append(nm)
        elif isinstance(entry, str) and entry:
            out.append(entry)
    return out


def compute_remaining_cost(
    item_key: str,
    base_cost: float,
    price_discount: float,
    owned_items: list[str],
    by_internal: dict[str, dict[str, Any]],
    *,
    offer_kind: str = "shop_item_header",
    affix_level: int = 0,
    scroll_costs: dict[int, int] | None = None,
) -> float:
    """Compute exact remaining gold cost after crediting owned components (recursive) & discount.

    For enchantment scrolls, uses Valve's exact affix-level scroll price table
    (`m_vecDefaultAffixGoldCosts * m_flAffixEnchantmentScrollPriceMultiplier`).
    """
    disc_mult = max(0.0, 1.0 - float(price_discount or 0.0) / 100.0)
    if offer_kind == "enchantment_scroll":
        sc = scroll_costs or DEFAULT_SCROLL_COSTS
        s_base = float(sc.get(int(affix_level or 0), sc.get(2, 1000)))
        return round(s_base * disc_mult)

    b_cost = float(base_cost or 0.0)
    if b_cost <= 0:
        rec = by_internal.get(item_key)
        b_cost = float(rec["cost"]) if rec else 0.0
    if b_cost <= 0 or offer_kind not in ("shop_item_header", "limited_time_offer") or not owned_items:
        return round(b_cost * disc_mult)

    rec = by_internal.get(item_key)
    comps = rec["components"] if rec else []
    if not comps:
        return round(b_cost * disc_mult)

    # Greedy recursive consumption of owned components (handles multi-level upgrades & duplicate components)
    bag: dict[str, int] = {}
    for nm in owned_items:
        bag[nm] = bag.get(nm, 0) + 1

    def _credit(comp_list: list[str], depth: int = 0) -> float:
        if depth > 4:
            return 0.0
        cred = 0.0
        for cname in comp_list:
            if cname.startswith("item_recipe_"):
                continue
            if bag.get(cname, 0) > 0:
                bag[cname] -= 1
                crec = by_internal.get(cname)
                cred += float(crec["cost"]) if crec else 0.0
            else:
                crec = by_internal.get(cname)
                if crec and crec["components"]:
                    cred += _credit(crec["components"], depth + 1)
        return cred

    credit = _credit(comps)
    rem = max(0.0, b_cost - credit)
    return round(rem * disc_mult)


def build_item_component_credit_df(repo_root: Path = REPO_ROOT) -> pd.DataFrame:
    """Build compact (item_id, comp_name, comp_cost, req_qty) table for fast DuckDB remaining-cost SQL."""
    by_internal, _ = load_item_cost_catalog(repo_root)
    rows: list[dict[str, Any]] = []
    for iname, rec in by_internal.items():
        comps = [c for c in rec["components"] if not c.startswith("item_recipe_")]
        if not comps:
            continue
        # Count direct components (plus flatten one level only for non-leaf if needed; direct captures >97% of upgrades)
        counts: dict[str, int] = {}
        for c in comps:
            counts[c] = counts.get(c, 0) + 1
        for cname, qty in counts.items():
            crec = by_internal.get(cname)
            ccost = int(crec["cost"]) if crec else 0
            if ccost > 0:
                rows.append(
                    {
                        "item_id": int(rec["item_id"]),
                        "comp_name": cname,
                        "comp_cost": float(ccost),
                        "req_qty": int(qty),
                    }
                )
    return pd.DataFrame(rows) if rows else pd.DataFrame(columns=["item_id", "comp_name", "comp_cost", "req_qty"])


# ---------------------------------------------------------------------------
# Unified Pre-Shop / Pre-NPC Player-Round States SQL Builder
# ---------------------------------------------------------------------------


def build_prs_sql(
    use_od: bool,
    use_shop_offers: bool = True,
    has_locked_mask_start: bool = False,
    include_cv_cols: bool = False,
    include_extra_buy_cols: bool = False,
    include_prev_inv: bool = False,
    build_num: int | None = None,
) -> str:
    """Build unified pre-offer/pre-NPC player_round_states SQL query.

    Includes all Stage-1 confounders:
      - Exact reroll counts from shop_offers (`count(DISTINCT roll_number) - 1`)
      - Exact true shop visits (`has_shop_offer`) and clean card-slot pin transitions
      - Teammate hero composition (`team_heroes_csv`)
      - Team total lives (`team_respawns_prev`) and cumulative prior deaths (`deaths_cum_prev`)
      - Upcoming room & boss indicator (`room_name`, `is_boss_round`)
      - Patch `build_num` and player `account_id`
      - Optional `prev_inv_json` (prior round's post-offer inventory) for exact remaining-cost affordability
    """
    od_join = "LEFT JOIN opendota_players od ON prs.match_id = od.match_id AND prs.slot = od.slot" if use_od else ""
    od_cols = "od.party_size, od.rank_tier" if use_od else "NULL::INT AS party_size, NULL::INT AS rank_tier"

    if use_shop_offers:
        shop_cte = """,
    shop_visit_rolls AS (
        SELECT
            match_id,
            round_number,
            slot,
            count(DISTINCT roll_number)::INT AS shop_roll_count
        FROM shop_offers
        GROUP BY match_id, round_number, slot
    )"""
        shop_join = (
            "LEFT JOIN shop_visit_rolls svr "
            "ON prs.match_id = svr.match_id AND prs.round_number = svr.round_number AND prs.slot = svr.slot"
        )
        has_shop_expr = "(coalesce(svr.shop_roll_count, 0) > 0)"
        rerolls_expr = "greatest(0, coalesce(svr.shop_roll_count, 0) - 1)::INT"
    else:
        shop_cte = ""
        shop_join = ""
        has_shop_expr = "(prs.round_number >= 2 AND NOT coalesce(r.is_minigame_round, false) AND prs.offer_nw_start IS NOT NULL)"
        rerolls_expr = "coalesce(prs.rerolls_in_offer, 0)::INT"

    legacy_pin_expr = f"({has_shop_expr} AND ((pcl.card_lock_mask_end & ~coalesce(pcl.prev_card_lock_mask, 0)) != 0))"
    if has_locked_mask_start:
        pin_expr = (
            f"CASE WHEN prs.locked_mask_start IS NOT NULL "
            f"THEN ({has_shop_expr} AND coalesce(prs.pinned_any_in_offer, false)) "
            f"ELSE {legacy_pin_expr} END"
        )
    else:
        pin_expr = legacy_pin_expr

    extra_selects: list[str] = []
    if include_cv_cols:
        extra_selects.append("prs.offer_nw_end,")
        extra_selects.append("prs.max_hp_start,")
    if include_extra_buy_cols:
        extra_selects.append("p.cog_upgrades_json,")
        extra_selects.append("prs.shard_purchased,")
        extra_selects.append("prs.scepter_purchased,")
    if include_prev_inv:
        extra_selects.append("pcl.prev_inv_json,")
    extra_sql = ("\n        " + "\n        ".join(extra_selects)) if extra_selects else ""

    build_filter = f" AND m.build_num = {int(build_num)}" if build_num is not None else ""

    return f"""
    WITH team_nw AS (
        SELECT match_id, round_number, avg(offer_nw_start) AS team_nw_start
        FROM player_round_states
        WHERE offer_nw_start IS NOT NULL
        GROUP BY match_id, round_number
    ),
    team_comp AS (
        SELECT
            match_id,
            string_agg(hero_name, '|' ORDER BY slot) AS team_heroes_csv
        FROM players
        WHERE hero_name IS NOT NULL AND hero_name <> ''
        GROUP BY match_id
    ),
    round_stars AS (
        SELECT
            match_id,
            round_number,
            coalesce(sum(coalesce(stars_earned, 0)) OVER (
                PARTITION BY match_id ORDER BY round_number ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
            ), 0) AS stars_cum_prev
        FROM rounds
    ),
    prs_seq AS (
        SELECT
            prs.match_id,
            prs.round_number,
            prs.slot,
            (coalesce(prs.locked_mask_end, 0) & 15) AS card_lock_mask_end,
            lag(coalesce(prs.locked_mask_end, 0) & 15) OVER (
                PARTITION BY prs.match_id, prs.slot ORDER BY prs.round_number
            ) AS prev_card_lock_mask,
            coalesce(
                lag(prs.respawns_end) OVER (PARTITION BY prs.match_id, prs.slot ORDER BY prs.round_number),
                p.respawns_r0_start,
                3
            ) AS respawns_prev,
            coalesce(
                lag(prs.lives_purchased) OVER (PARTITION BY prs.match_id, prs.slot ORDER BY prs.round_number),
                0
            ) AS lives_bought_prev,
            greatest(
                0,
                coalesce(p.respawns_r0_start, 3)
                + coalesce(lag(prs.lives_purchased) OVER (PARTITION BY prs.match_id, prs.slot ORDER BY prs.round_number), 0)
                - coalesce(lag(prs.respawns_end) OVER (PARTITION BY prs.match_id, prs.slot ORDER BY prs.round_number), p.respawns_r0_start, 3)
            ) AS deaths_cum_prev,
            lag(prs.inventory_after_offer_json) OVER (
                PARTITION BY prs.match_id, prs.slot ORDER BY prs.round_number
            ) AS prev_inv_json
        FROM player_round_states prs
        JOIN players p ON prs.match_id = p.match_id AND prs.slot = p.slot
    ),
    team_lives AS (
        SELECT
            match_id,
            round_number,
            sum(respawns_prev) AS team_respawns_prev,
            sum(deaths_cum_prev) AS team_deaths_cum_prev
        FROM prs_seq
        GROUP BY match_id, round_number
    ){shop_cte}
    SELECT
        prs.match_id,
        prs.round_number,
        r.act,
        r.room_name,
        coalesce(r.is_boss_round, false) AS is_boss_round,
        coalesce(r.is_minigame_round, false) AS is_minigame_round,
        {has_shop_expr} AS has_shop_offer,
        prs.slot,
        p.account_id,
        prs.hero_name,
        tc.team_heroes_csv,
        m.difficulty,
        m.build_num,
        CASE WHEN m.radiant_win THEN 1 ELSE 0 END AS radiant_win,
        prs.offer_gold_start,
        prs.offer_nw_start,
        tn.team_nw_start,
        pcl.respawns_prev,
        coalesce(tl.team_respawns_prev, 12) AS team_respawns_prev,
        pcl.deaths_cum_prev,
        coalesce(tl.team_deaths_cum_prev, 0) AS team_deaths_cum_prev,
        coalesce(rs.stars_cum_prev, 0) AS stars_cum_prev,
        p.cog_upgrade_count,
        p.max_shop_columns,
        p.max_free_rerolls_seen,
        p.event_level,
        {od_cols},{extra_sql}
        {rerolls_expr} AS rerolls_in_offer,
        {pin_expr} AS pinned_any_in_offer,
        prs.life_bought
    FROM player_round_states prs
    JOIN matches m USING (match_id)
    JOIN players p ON prs.match_id = p.match_id AND prs.slot = p.slot
    JOIN rounds r ON prs.match_id = r.match_id AND prs.round_number = r.round_number
    LEFT JOIN team_nw tn ON prs.match_id = tn.match_id AND prs.round_number = tn.round_number
    LEFT JOIN team_comp tc ON prs.match_id = tc.match_id
    LEFT JOIN round_stars rs ON prs.match_id = rs.match_id AND prs.round_number = rs.round_number
    LEFT JOIN prs_seq pcl ON prs.match_id = pcl.match_id AND prs.round_number = pcl.round_number AND prs.slot = pcl.slot
    LEFT JOIN team_lives tl ON prs.match_id = tl.match_id AND prs.round_number = tl.round_number
    {shop_join}
    {od_join}
    WHERE prs.round_number >= 1 AND m.difficulty IS NOT NULL{build_filter}
    """


# ---------------------------------------------------------------------------
# Stage-1 Baseline Feature Matrix & Match-Grouped OOF Cross-Fitting
# ---------------------------------------------------------------------------


def _assign_match_folds(match_ids: np.ndarray, n_folds: int = 5, seed: int = 42) -> np.ndarray:
    """Deterministic match-grouped K-fold assignment so all rows of a match stay in one fold."""
    uniq = np.unique(match_ids)
    rng = np.random.default_rng(seed)
    perm = rng.permutation(len(uniq))
    fold_for_uniq = np.empty(len(uniq), dtype=np.int32)
    fold_for_uniq[perm] = np.arange(len(uniq), dtype=np.int32) % n_folds
    idx = np.searchsorted(uniq, match_ids)
    return fold_for_uniq[idx]


def build_baseline_features(
    df: pd.DataFrame,
    *,
    include_econ_round: bool = True,
    fit_meta: dict[str, Any] | None = None,
) -> tuple[np.ndarray, list[str], dict[str, Any]]:
    """Build nonlinear GAM design matrix X for pre-shop (or R1 pre-game) baseline win probability p0(X).

    Fixes linear-difficulty/round misspecification by one-hot encoding difficulty buckets
    (1..10, 11-12, 13-15, 16-20, 21+) and round_number (2..15), adding missingness indicators
    for rank_tier/party_size, teammate hero composition, team lives, cumulative deaths,
    boss/room indicators, build_num indicators, and Act×gold / diff×team_nw interactions.
    """
    n = len(df)
    work = df.copy()
    if include_econ_round:
        numeric_cols = [
            "log_gold_start",
            "log_nw_start",
            "log_team_nw_start",
            "respawns_prev",
            "team_respawns_prev",
            "deaths_cum_prev",
            "team_deaths_cum_prev",
            "stars_cum_prev",
            "cog_upgrade_count",
            "max_shop_columns",
            "max_free_rerolls_seen",
            "event_level",
            "party_size",
            "rank_tier",
        ]
        # Explicit missingness indicators BEFORE any imputation (never zero-fill silently!)
        work["gold_missing"] = work["offer_gold_start"].isna().astype(float) if "offer_gold_start" in work.columns else 0.0
        work["nw_missing"] = work["offer_nw_start"].isna().astype(float) if "offer_nw_start" in work.columns else 0.0
        work["log_gold_start"] = np.log1p(work["offer_gold_start"].astype(float).clip(lower=0)) if "offer_gold_start" in work.columns else np.nan
        work["log_nw_start"] = np.log1p(work["offer_nw_start"].astype(float).clip(lower=0)) if "offer_nw_start" in work.columns else np.nan
        work["log_team_nw_start"] = np.log1p(work["team_nw_start"].astype(float).clip(lower=0)) if "team_nw_start" in work.columns else np.nan
    else:
        numeric_cols = [
            "respawns_prev",
            "team_respawns_prev",
            "cog_upgrade_count",
            "max_shop_columns",
            "max_free_rerolls_seen",
            "event_level",
            "party_size",
            "rank_tier",
        ]

    if fit_meta is not None:
        if "blessing_points_spent" in fit_meta["numeric_stats"]:
            numeric_cols.append("blessing_points_spent")
    elif "blessing_points_spent" in work.columns and work["blessing_points_spent"].notna().any():
        numeric_cols.append("blessing_points_spent")

    stats: dict[str, tuple[float, float, float]] = {}
    cols_arr: list[np.ndarray] = [np.ones(n, dtype=np.float64)]
    feat_names: list[str] = ["intercept"]
    std_lookup: dict[str, np.ndarray] = {}

    for col in numeric_cols:
        vals = work[col].astype(float) if col in work.columns else pd.Series(np.nan, index=work.index, dtype=float)
        if fit_meta is not None and col in fit_meta["numeric_stats"]:
            mu, sd, med = fit_meta["numeric_stats"][col]
            vals = vals.fillna(med)
        else:
            med = float(vals.median()) if vals.notna().any() else 0.0
            vals = vals.fillna(med)
            mu = float(vals.mean())
            sd = float(vals.std())
            if sd < 1e-6 or not math.isfinite(sd):
                sd = 1.0
        stats[col] = (mu, sd, med)
        arr = ((vals - mu) / sd).to_numpy(dtype=np.float64)
        cols_arr.append(arr)
        feat_names.append(col)
        std_lookup[col] = arr

    # Explicit missingness indicators for partially missing covariates (rank_tier ~17% NULL)
    for mcol in ("rank_tier", "party_size"):
        miss = work[mcol].isna().astype(np.float64).to_numpy() if mcol in work.columns else np.ones(n, dtype=np.float64)
        cols_arr.append(miss)
        feat_names.append(f"{mcol}_missing")
    if include_econ_round:
        cols_arr.append(work["gold_missing"].to_numpy(dtype=np.float64))
        feat_names.append("gold_missing")
        cols_arr.append(work["nw_missing"].to_numpy(dtype=np.float64))
        feat_names.append("nw_missing")

    # Categorical difficulty buckets (reference = Diff 5, the modal difficulty)
    diff_vals = work["difficulty"].fillna(5).astype(int).to_numpy()
    diff_buckets = np.array([difficulty_bucket_label(int(d)) for d in diff_vals], dtype=object)
    if fit_meta is not None:
        active_diff_buckets = list(fit_meta["active_diff_buckets"])
    else:
        vc = pd.Series(diff_buckets).value_counts()
        active_diff_buckets = [b for b in sorted(vc.index.tolist()) if b != "5" and vc[b] >= 10]
    diff_cols_map: dict[str, np.ndarray] = {}
    for b in active_diff_buckets:
        ind = (diff_buckets == b).astype(np.float64)
        cols_arr.append(ind)
        feat_names.append(f"diff:{b}")
        diff_cols_map[b] = ind
    # Smooth linear tail slope inside 21+ endless ascensions
    tail_diff = np.maximum(0.0, diff_vals.astype(np.float64) - 20.0) / 10.0
    cols_arr.append(tail_diff)
    feat_names.append("diff_tail_gt20")

    # Categorical round_number indicators + boss/room indicators + Act×econ interactions
    if include_econ_round:
        rnd_vals = work["round_number"].fillna(2).astype(int).to_numpy()
        if fit_meta is not None:
            active_rounds = list(fit_meta["active_rounds"])
        else:
            r_vc = pd.Series(rnd_vals).value_counts()
            active_rounds = sorted(int(r) for r in r_vc.index if int(r) != 2 and r_vc[r] >= 10)
        for rv in active_rounds:
            cols_arr.append((rnd_vals == rv).astype(np.float64))
            feat_names.append(f"round:{rv}")

        is_boss = work["is_boss_round"].fillna(False).astype(bool).to_numpy(dtype=np.float64) if "is_boss_round" in work.columns else np.zeros(n)
        cols_arr.append(is_boss)
        feat_names.append("is_boss_round")

        if "room_name" in work.columns:
            rooms = work["room_name"].fillna("").astype(str).to_numpy()
            if fit_meta is not None:
                active_rooms = list(fit_meta["active_rooms"])
            else:
                rm_vc = pd.Series(rooms).value_counts()
                active_rooms = sorted(r for r in rm_vc.index if r and rm_vc[r] >= 40)
            for rm in active_rooms:
                cols_arr.append((rooms == rm).astype(np.float64))
                feat_names.append(f"room:{rm}")
        else:
            active_rooms = []

        # Key nonlinear economic interactions: Act × log_gold_start & high/low diff × log_team_nw_start
        act_vals = work["act"].fillna(1).astype(int).to_numpy() if "act" in work.columns else np.ones(n, dtype=int)
        z_gold = std_lookup["log_gold_start"]
        z_tnw = std_lookup["log_team_nw_start"]
        for act in (2, 3):
            act_ind = (act_vals == act).astype(np.float64)
            cols_arr.append(act_ind * z_gold)
            feat_names.append(f"act{act}_x_log_gold")
            cols_arr.append(act_ind * z_tnw)
            feat_names.append(f"act{act}_x_log_team_nw")
        cols_arr.append((diff_vals <= 4).astype(np.float64) * z_tnw)
        feat_names.append("diff_le4_x_log_team_nw")
        cols_arr.append((diff_vals >= 6).astype(np.float64) * z_tnw)
        feat_names.append("diff_ge6_x_log_team_nw")
    else:
        active_rounds = []
        active_rooms = []

    # Patch build_num indicators (guards against silent mixing once Valve patches the mode)
    if "build_num" in work.columns:
        bnums = work["build_num"].fillna(-1).astype(int).to_numpy()
        if fit_meta is not None:
            active_builds = list(fit_meta["active_builds"])
        else:
            b_vc = pd.Series(bnums).value_counts()
            modal_b = int(b_vc.index[0]) if len(b_vc) else -1
            active_builds = sorted(int(b) for b in b_vc.index if int(b) != modal_b and b_vc[b] >= 20)
        for bv in active_builds:
            cols_arr.append((bnums == bv).astype(np.float64))
            feat_names.append(f"build:{bv}")
    else:
        active_builds = []

    # Own hero indicators + Teammate (3 allies) hero composition indicators
    if fit_meta is not None:
        active_heroes = list(fit_meta["active_heroes"])
    else:
        hero_counts = work["hero_name"].value_counts()
        active_heroes = sorted(hero_counts[hero_counts >= 10].index.tolist())
    hero_arr = work["hero_name"].fillna("").astype(str).to_numpy()
    for h in active_heroes:
        cols_arr.append((hero_arr == h).astype(np.float64))
        feat_names.append(f"hero:{h}")

    has_team_comp = "team_heroes_csv" in work.columns and work["team_heroes_csv"].notna().any()
    if fit_meta is not None:
        include_allies = bool(fit_meta.get("include_allies", False))
    else:
        include_allies = has_team_comp
    if include_allies and active_heroes:
        h_to_idx = {h: i for i, h in enumerate(active_heroes)}
        ally_mat = np.zeros((n, len(active_heroes)), dtype=np.float64)
        team_csv = work["team_heroes_csv"].fillna("").astype(str).tolist()
        own_list = hero_arr.tolist()
        for row_i, (tcsv, own_h) in enumerate(zip(team_csv, own_list)):
            if not tcsv:
                continue
            skipped_self = False
            for h in tcsv.split("|"):
                if h == own_h and not skipped_self:
                    skipped_self = True
                    continue
                j = h_to_idx.get(h)
                if j is not None:
                    ally_mat[row_i, j] = 1.0
        for j, h in enumerate(active_heroes):
            cols_arr.append(ally_mat[:, j])
            feat_names.append(f"ally:{h}")

    X = np.column_stack(cols_arr)
    meta = {
        "include_econ_round": include_econ_round,
        "numeric_stats": stats,
        "active_diff_buckets": active_diff_buckets,
        "active_rounds": active_rounds,
        "active_rooms": active_rooms,
        "active_builds": active_builds,
        "active_heroes": active_heroes,
        "include_allies": include_allies,
    }
    return X, feat_names, meta


def _compute_calibration_by_difficulty(
    diff_vals: np.ndarray,
    match_ids: np.ndarray,
    y_true: np.ndarray,
    p_pred: np.ndarray,
) -> list[dict[str, Any]]:
    """Compute per-difficulty OOF calibration metrics (pred vs actual WR, error pp, Brier, BSS)."""
    out: list[dict[str, Any]] = []
    buckets = np.array([difficulty_bucket_label(int(d)) for d in diff_vals], dtype=object)
    order = [str(d) for d in DIFF_EXACT_BUCKETS] + ["11-12", "13-15", "16-20", "21+"]
    for b in order:
        m = buckets == b
        cnt = int(m.sum())
        if cnt < 20:
            continue
        yt = y_true[m]
        yp = p_pred[m]
        n_m = int(len(np.unique(match_ids[m])))
        brier, null_b, bss = compute_brier(yt, yp)
        actual_pct = 100.0 * float(yt.mean())
        pred_pct = 100.0 * float(yp.mean())
        out.append(
            {
                "bucket": b,
                "n_matches": n_m,
                "n": cnt,
                "actual_wr_pct": round(actual_pct, 2),
                "pred_wr_pct": round(pred_pct, 2),
                "cal_err_pp": round(pred_pct - actual_pct, 2),
                "auc": round(compute_auc(yt, yp), 4) if len(np.unique(yt)) > 1 else None,
                "brier": round(brier, 5),
                "bss": round(bss, 4),
            }
        )
    return out


def _estimate_marginal_gold_wpa_by_act(
    shop_df: pd.DataFrame,
    weights: np.ndarray,
    feat_names: list[str],
    feat_meta: dict[str, Any],
    *,
    delta_gold: float = 500.0,
) -> dict[str, dict[str, float]]:
    """Empirically compute marginal win probability per +100g saved by Act from the Stage-1 baseline.

    Evaluates two complementary quantities via finite differences on actual shop visits:
      - `gold_only_per_100g_pct`: dP(win) / d(100g liquid gold) holding NW constant (cost of converting liquid gold into an item)
      - `gold_and_nw_per_100g_pct`: dP(win) / d(100g gold + 100g NW) (true opportunity cost of burning gold on a reroll!)
    """
    if shop_df.empty:
        return {"1": {"gold_only": 0.08, "gold_and_nw": 0.14}, "2": {"gold_only": 0.05, "gold_and_nw": 0.09}, "3": {"gold_only": 0.02, "gold_and_nw": 0.04}}

    # Subsample up to 40,000 rows for fast exact marginal evaluation
    if len(shop_df) > 40_000:
        sub = shop_df.sample(n=40_000, random_state=42).copy()
    else:
        sub = shop_df.copy()

    X0, _, _ = build_baseline_features(sub, include_econ_round=True, fit_meta=feat_meta)
    p0 = sigmoid(safe_matmul(X0, weights, context="gold_slope: p0"))

    sub_g = sub.copy()
    sub_g["offer_gold_start"] = sub_g["offer_gold_start"].fillna(0).astype(float) + delta_gold
    Xg, _, _ = build_baseline_features(sub_g, include_econ_round=True, fit_meta=feat_meta)
    pg = sigmoid(safe_matmul(Xg, weights, context="gold_slope: p_gold"))

    sub_gnw = sub_g.copy()
    sub_gnw["offer_nw_start"] = sub_gnw["offer_nw_start"].fillna(0).astype(float) + delta_gold
    sub_gnw["team_nw_start"] = sub_gnw["team_nw_start"].fillna(0).astype(float) + (delta_gold / 4.0)
    Xgnw, _, _ = build_baseline_features(sub_gnw, include_econ_round=True, fit_meta=feat_meta)
    pgnw = sigmoid(safe_matmul(Xgnw, weights, context="gold_slope: p_gold_nw"))

    scale = 100.0 / (delta_gold / 100.0)  # percentage points per +100g
    acts = sub["act"].fillna(1).astype(int).to_numpy()
    res: dict[str, dict[str, float]] = {}
    for act in (1, 2, 3):
        m = acts == act
        if int(m.sum()) < 20:
            res[str(act)] = {"gold_only": 0.05, "gold_and_nw": 0.10}
            continue
        dp_g = float(np.mean(pg[m] - p0[m])) * scale
        dp_gnw = float(np.mean(pgnw[m] - p0[m])) * scale
        # Clamp strictly non-negative to guard against finite-sample noise while preserving empirical magnitudes
        res[str(act)] = {
            "gold_only": round(max(0.0, dp_g), 4),
            "gold_and_nw": round(max(0.0, dp_gnw), 4),
        }
    return res


def _try_fit_lgbm_oof(
    shop_df: pd.DataFrame,
    econ_df: pd.DataFrame,
    y_shop: np.ndarray,
    folds: np.ndarray,
    feat_meta: dict[str, Any],
    X_shop: np.ndarray,
    X_econ: np.ndarray,
    feat_names: list[str],
) -> tuple[np.ndarray, np.ndarray] | None:
    """Match-grouped OOF LightGBM baseline (returns (p0_shop_oof, p0_econ_oof) or None if unavailable)."""
    try:
        import lightgbm as lgb  # type: ignore[import-not-found]
    except ImportError:
        return None
    if len(shop_df) < 1000:
        return None

    # Exclude intercept column 0; LightGBM works directly on dense float32 matrix
    X_tr_all = X_shop[:, 1:].astype(np.float32, copy=False)
    X_ec_all = X_econ[:, 1:].astype(np.float32, copy=False)
    n_folds = int(folds.max()) + 1

    # Map match_ids in econ_df (which is a superset of shop_df including R5/R10) to their fold
    match_to_fold = dict(zip(shop_df["match_id"].to_numpy(), folds))
    econ_folds = np.array([match_to_fold.get(m, -1) for m in econ_df["match_id"].to_numpy()], dtype=np.int32)

    p_shop_oof = np.full(len(shop_df), np.nan, dtype=np.float64)
    p_econ_oof = np.zeros(len(econ_df), dtype=np.float64)
    econ_unseen_mask = econ_folds < 0
    unseen_preds_sum = np.zeros(int(econ_unseen_mask.sum()), dtype=np.float64)

    params = {
        "objective": "binary",
        "metric": "binary_logloss",
        "learning_rate": 0.04,
        "num_leaves": 31,
        "max_depth": 6,
        "min_child_samples": max(50, len(shop_df) // 2500),
        "subsample": 0.8,
        "subsample_freq": 1,
        "colsample_bytree": 0.8,
        "reg_alpha": 1.0,
        "reg_lambda": 15.0,
        "n_estimators": 260,
        "n_jobs": -1,
        "verbose": -1,
        "random_state": 42,
    }

    for k in range(n_folds):
        val_m = folds == k
        tr_m = ~val_m
        if not np.any(val_m) or not np.any(tr_m):
            continue
        clf = lgb.LGBMClassifier(**params)
        clf.fit(X_tr_all[tr_m], y_shop[tr_m])
        p_shop_oof[val_m] = clf.predict_proba(X_tr_all[val_m])[:, 1]
        ec_val = econ_folds == k
        if np.any(ec_val):
            p_econ_oof[ec_val] = clf.predict_proba(X_ec_all[ec_val])[:, 1]
        if np.any(econ_unseen_mask):
            unseen_preds_sum += clf.predict_proba(X_ec_all[econ_unseen_mask])[:, 1] / n_folds

    if np.any(econ_unseen_mask):
        p_econ_oof[econ_unseen_mask] = unseen_preds_sum
    if not np.all(np.isfinite(p_shop_oof)):
        return None
    return np.clip(p_shop_oof, 1e-4, 1.0 - 1e-4), np.clip(p_econ_oof, 1e-4, 1.0 - 1e-4)


def fit_and_score_baseline(
    prs_df: pd.DataFrame,
    *,
    n_folds: int = 5,
    model_backend: str = "auto",
) -> tuple[np.ndarray, dict[str, Any]]:
    """Fit match-grouped out-of-fold cross-fitted Stage-1 baselines for shop visits and R1 offers.

    - Strictly excludes R1 zero-NW, R5/R10 minigames, and R15/R16 no-shop transitions from shop model fit.
    - Uses match-grouped K-fold cross-fitting so EVERY p0(X) and residual `y - p0(X)` is strictly out-of-fold.
    - Compares LightGBM (when installed & n >= 1000) vs interacted Logistic GAM on identical match folds,
      selecting the lower OOF Brier model automatically (`model_backend="auto"`).
    - Always reports per-difficulty OOF calibration curves, OOF Brier Skill Score, and empirical Act-specific
      marginal value of gold (`gold_wpa_per_100g_by_act`) for the Shop Decision Simulator.
    """
    n_total = len(prs_df)
    p0_all = np.full(n_total, np.nan, dtype=np.float64)

    has_shop = prs_df["has_shop_offer"].fillna(False).astype(bool).to_numpy()
    is_mini = (
        prs_df["is_minigame_round"].fillna(False).astype(bool).to_numpy()
        if "is_minigame_round" in prs_df.columns
        else np.zeros(n_total, dtype=bool)
    )
    rnd = prs_df["round_number"].to_numpy()
    has_nw = prs_df["offer_nw_start"].notna().to_numpy()

    shop_fit_mask = has_shop & has_nw & (rnd >= 2) & (~is_mini)
    econ_score_mask = has_nw & (rnd >= 2)
    r1_mask = rnd == 1

    if int(shop_fit_mask.sum()) < 20:
        shop_fit_mask = econ_score_mask

    shop_df = prs_df.loc[shop_fit_mask]
    econ_df = prs_df.loc[econ_score_mask]
    n_shop_matches = int(shop_df["match_id"].nunique()) if not shop_df.empty else 0
    y_shop = shop_df["radiant_win"].to_numpy(dtype=np.float64)

    X_shop, feat_names, feat_meta = build_baseline_features(shop_df, include_econ_round=True)
    X_econ, _, _ = build_baseline_features(econ_df, include_econ_round=True, fit_meta=feat_meta) if not econ_df.empty else (np.zeros((0, X_shop.shape[1])), feat_names, feat_meta)

    l2 = max(10.0, 200.0 / max(1.0, math.sqrt(max(1, n_shop_matches))))
    # Full-fit GAM weights (for interpretable coefficients & smooth empirical gold slope)
    w_gam_full = fit_l2_logistic(X_shop, y_shop, l2=l2)

    # Match-grouped K-fold OOF cross-fitting for GAM (and LightGBM if available)
    eff_folds = min(n_folds, max(1, n_shop_matches))
    if eff_folds >= 2 and len(shop_df) >= 40:
        folds = _assign_match_folds(shop_df["match_id"].to_numpy(), n_folds=eff_folds, seed=42)
        match_to_fold = dict(zip(shop_df["match_id"].to_numpy(), folds))
        econ_folds = np.array([match_to_fold.get(m, -1) for m in econ_df["match_id"].to_numpy()], dtype=np.int32)
        econ_unseen = econ_folds < 0

        p_gam_shop_oof = np.full(len(shop_df), np.nan, dtype=np.float64)
        p_gam_econ_oof = np.zeros(len(econ_df), dtype=np.float64)
        unseen_sum = np.zeros(int(econ_unseen.sum()), dtype=np.float64)

        for k in range(eff_folds):
            val_m = folds == k
            tr_m = ~val_m
            if not np.any(val_m) or not np.any(tr_m):
                continue
            wk = fit_l2_logistic(X_shop[tr_m], y_shop[tr_m], l2=l2)
            p_gam_shop_oof[val_m] = sigmoid(safe_matmul(X_shop[val_m], wk, context="baseline_oof: val"))
            ec_val = econ_folds == k
            if np.any(ec_val):
                p_gam_econ_oof[ec_val] = sigmoid(safe_matmul(X_econ[ec_val], wk, context="baseline_oof: econ"))
            if np.any(econ_unseen):
                unseen_sum += sigmoid(safe_matmul(X_econ[econ_unseen], wk, context="baseline_oof: unseen")) / eff_folds
        if np.any(econ_unseen):
            p_gam_econ_oof[econ_unseen] = unseen_sum
    else:
        folds = np.zeros(len(shop_df), dtype=np.int32)
        p_gam_shop_oof = sigmoid(safe_matmul(X_shop, w_gam_full, context="baseline: shop fit p0"))
        p_gam_econ_oof = sigmoid(safe_matmul(X_econ, w_gam_full, context="baseline: econ score p0")) if not econ_df.empty else np.zeros(0)

    gam_auc = compute_auc(y_shop, p_gam_shop_oof)
    gam_brier, null_brier, gam_bss = compute_brier(y_shop, p_gam_shop_oof)

    selected_backend = "logistic_gam_oof"
    p_shop_final = p_gam_shop_oof
    p_econ_final = p_gam_econ_oof
    lgbm_metrics: dict[str, Any] | None = None

    if model_backend in ("auto", "lightgbm") and eff_folds >= 2 and len(shop_df) >= 1000:
        lgbm_res = _try_fit_lgbm_oof(shop_df, econ_df, y_shop, folds, feat_meta, X_shop, X_econ, feat_names)
        if lgbm_res is not None:
            p_lgb_shop, p_lgb_econ = lgbm_res
            lgb_auc = compute_auc(y_shop, p_lgb_shop)
            lgb_brier, _, lgb_bss = compute_brier(y_shop, p_lgb_shop)
            lgbm_metrics = {
                "oof_auc": round(lgb_auc, 4),
                "oof_brier": round(lgb_brier, 5),
                "oof_bss": round(lgb_bss, 4),
            }
            if model_backend == "lightgbm" or lgb_brier < gam_brier:
                selected_backend = "lightgbm_oof"
                p_shop_final = p_lgb_shop
                p_econ_final = p_lgb_econ

    if not econ_df.empty:
        p0_all[econ_score_mask] = p_econ_final

    # R1 pre-game model (match-grouped OOF cross-fitted cleanly without zero-NW/stars features)
    r1_auc = float("nan")
    r1_brier = float("nan")
    if int(r1_mask.sum()) >= 20:
        r1_df = prs_df.loc[r1_mask]
        y_r1 = r1_df["radiant_win"].to_numpy(dtype=np.float64)
        X_r1, _, _ = build_baseline_features(r1_df, include_econ_round=False)
        n_r1_m = int(r1_df["match_id"].nunique())
        l2_r1 = max(10.0, 200.0 / max(1.0, math.sqrt(max(1, n_r1_m))))
        r1_folds_n = min(n_folds, max(1, n_r1_m))
        if r1_folds_n >= 2 and len(r1_df) >= 40:
            r1_folds = _assign_match_folds(r1_df["match_id"].to_numpy(), n_folds=r1_folds_n, seed=42)
            p0_r1 = np.full(len(r1_df), np.nan, dtype=np.float64)
            for k in range(r1_folds_n):
                vm = r1_folds == k
                tm = ~vm
                if not np.any(vm) or not np.any(tm):
                    continue
                wr = fit_l2_logistic(X_r1[tm], y_r1[tm], l2=l2_r1)
                p0_r1[vm] = sigmoid(safe_matmul(X_r1[vm], wr, context="baseline_r1_oof"))
        else:
            wr = fit_l2_logistic(X_r1, y_r1, l2=l2_r1)
            p0_r1 = sigmoid(safe_matmul(X_r1, wr, context="baseline_r1"))
        p0_all[r1_mask] = p0_r1
        r1_auc = compute_auc(y_r1, p0_r1)
        r1_brier, _, _ = compute_brier(y_r1, p0_r1)
    elif int(r1_mask.sum()) > 0:
        p0_all[r1_mask] = float(prs_df.loc[r1_mask, "radiant_win"].mean())

    auc = compute_auc(y_shop, p_shop_final) if len(y_shop) > 0 else float("nan")
    brier, base_brier, bss = compute_brier(y_shop, p_shop_final) if len(y_shop) > 0 else (float("nan"), float("nan"), float("nan"))
    excluded_noshop = int((~econ_score_mask & ~r1_mask).sum())

    cal_by_diff = (
        _compute_calibration_by_difficulty(
            shop_df["difficulty"].to_numpy(),
            shop_df["match_id"].to_numpy(),
            y_shop,
            p_shop_final,
        )
        if len(y_shop) > 0
        else []
    )
    supported_cal = [c for c in cal_by_diff if c["n_matches"] >= 15] or cal_by_diff
    max_cal_err_pp = max((abs(c["cal_err_pp"]) for c in supported_cal), default=0.0)
    gold_slopes = _estimate_marginal_gold_wpa_by_act(shop_df, w_gam_full, feat_names, feat_meta)

    build_counts: dict[str, int] = {}
    if "build_num" in prs_df.columns:
        vc_b = prs_df.drop_duplicates("match_id")["build_num"].dropna().astype(int).value_counts()
        build_counts = {str(k): int(v) for k, v in vc_b.items()}

    summary = {
        "model_backend": selected_backend,
        "oof_folds": int(eff_folds),
        "n_matches": n_shop_matches,
        "n_player_rounds": int(len(shop_df)),
        "n_r1_player_rounds": int(r1_mask.sum()),
        "n_excluded_noshop_rows": excluded_noshop,
        "build_nums": build_counts,
        "win_rate": round(float(y_shop.mean()), 4) if len(y_shop) > 0 else None,
        "auc": round(auc, 4) if not math.isnan(auc) else None,
        "r1_auc": round(r1_auc, 4) if not math.isnan(r1_auc) else None,
        "brier": round(brier, 5) if not math.isnan(brier) else None,
        "null_brier": round(base_brier, 5) if not math.isnan(base_brier) else None,
        "brier_skill_score": round(bss, 4) if not math.isnan(bss) else None,
        "r1_brier": round(r1_brier, 5) if not math.isnan(r1_brier) else None,
        "max_diff_cal_err_pp": round(max_cal_err_pp, 2),
        "calibration_by_difficulty": cal_by_diff,
        "gam_comparison": {
            "oof_auc": round(gam_auc, 4) if not math.isnan(gam_auc) else None,
            "oof_brier": round(gam_brier, 5) if not math.isnan(gam_brier) else None,
            "oof_bss": round(gam_bss, 4) if not math.isnan(gam_bss) else None,
        },
        "lgbm_comparison": lgbm_metrics,
        "gold_wpa_per_100g_by_act": gold_slopes,
        "l2": round(l2, 2),
        "features": {name: round(float(val), 5) for name, val in zip(feat_names, w_gam_full)},
        "numeric_stats": {k: [round(v[0], 4), round(v[1], 4)] for k, v in feat_meta["numeric_stats"].items()},
        "active_heroes": feat_meta["active_heroes"],
        "sampling_note": (
            "Dataset is collected from OpenDota /parsedMatches (user-requested parsed replays), "
            "which over-represents engaged players, 4-stacks, high-difficulty clears, and wins "
            "relative to the general unparsed Dota 2 population."
        ),
    }
    return p0_all, summary


# ---------------------------------------------------------------------------
# Offer Propensity (Overlap Weighting / DML Adjustment)
# ---------------------------------------------------------------------------


def fit_shop_propensity_model(shop_visit: pd.DataFrame) -> dict[str, Any]:
    """Fit compact 10-feature logistic propensity P(bought = 1 | offer_kind, remaining_cost, cost/gold, offer_set_size, round, diff).

    Returns weights & standardization stats so propensity can be evaluated either in NumPy
    or directly inside DuckDB SQL across 66M+ shop offer rows with zero memory overhead.
    """
    n = len(shop_visit)
    if n < 100:
        return {"constant": 0.5}

    y = shop_visit["bought"].astype(bool).to_numpy(dtype=np.float64)
    p_bar = float(y.mean())
    if p_bar <= 0.001 or p_bar >= 0.999:
        return {"constant": float(np.clip(p_bar, 0.05, 0.95))}

    cost_col = "remaining_cost" if "remaining_cost" in shop_visit.columns else "effective_cost"
    rem_cost = shop_visit[cost_col].fillna(0).astype(float).clip(lower=0).to_numpy()
    gold = shop_visit["offer_gold_start"].fillna(1000).astype(float).clip(lower=1.0).to_numpy()
    cost_ratio = np.clip(rem_cost / gold, 0.0, 2.0)
    log_cost = np.log1p(rem_cost)
    n_opts = (
        shop_visit["visit_affordable_count"].fillna(4).astype(float).to_numpy()
        if "visit_affordable_count" in shop_visit.columns
        else np.full(n, 4.0)
    )
    log_opts = np.log1p(np.maximum(0.0, n_opts))
    rnd = shop_visit["round_number"].fillna(5).astype(float).to_numpy()
    diff = np.minimum(shop_visit["difficulty"].fillna(5).astype(float).to_numpy(), 20.0)

    raw_feats = {
        "log_cost": log_cost,
        "cost_ratio": cost_ratio,
        "log_opts": log_opts,
        "rnd": rnd,
        "diff": diff,
    }
    stats: dict[str, tuple[float, float]] = {}
    cols = [np.ones(n, dtype=np.float64)]
    for k, arr in raw_feats.items():
        mu = float(np.mean(arr))
        sd = float(np.std(arr))
        if sd < 1e-6:
            sd = 1.0
        stats[k] = (mu, sd)
        cols.append((arr - mu) / sd)

    kinds = shop_visit["offer_kind"].fillna("").astype(str).to_numpy()
    kind_order = ("shop_item_component", "limited_time_offer", "enchantment_scroll", "recipe")
    for k in kind_order:
        cols.append((kinds == k).astype(np.float64))

    X = np.column_stack(cols)
    w = fit_l2_logistic(X, y, l2=25.0)
    return {
        "weights": [float(x) for x in w],
        "stats": stats,
        "kind_order": list(kind_order),
    }


def score_shop_propensity_sql(model: dict[str, Any]) -> str:
    """Return a DuckDB SQL expression evaluating clipped overlap propensity e_hat in [0.05, 0.95]."""
    if "constant" in model:
        return f"{float(model['constant']):.6f}::DOUBLE"
    w = model["weights"]
    st = model["stats"]
    terms = [f"({w[0]:.8f})"]
    exprs = {
        "log_cost": "ln(1.0 + greatest(0.0, coalesce(remaining_cost, 0.0)))",
        "cost_ratio": "least(2.0, greatest(0.0, coalesce(remaining_cost, 0.0) / greatest(1.0, coalesce(offer_gold_start, 1000.0))))",
        "log_opts": "ln(1.0 + greatest(0.0, coalesce(visit_affordable_count, 4.0)))",
        "rnd": "coalesce(round_number, 5.0)::DOUBLE",
        "diff": "least(20.0, coalesce(difficulty, 5.0)::DOUBLE)",
    }
    for idx, k in enumerate(("log_cost", "cost_ratio", "log_opts", "rnd", "diff"), start=1):
        mu, sd = st[k]
        terms.append(f"({w[idx]:.8f}) * (({exprs[k]} - ({mu:.8f})) / ({sd:.8f}))")
    for offset, k in enumerate(model["kind_order"]):
        terms.append(f"({w[6 + offset]:.8f}) * (CASE WHEN offer_kind = '{k}' THEN 1.0 ELSE 0.0 END)")
    lin = " + ".join(terms)
    return f"least(0.95, greatest(0.05, 1.0 / (1.0 + exp(-least(30.0, greatest(-30.0, {lin}))))))"


def fit_shop_propensity(shop_visit: pd.DataFrame) -> np.ndarray:
    """Fit compact logistic propensity P(bought = 1 | offer_kind, remaining_cost, cost/gold, offer_set_size, round, diff).

    Used for overlap-weighted (ATO) WPA so item effects aren't confounded by remaining cost,
    gold ratio, or how many affordable alternatives were in the same shop visit.
    """
    n = len(shop_visit)
    model = fit_shop_propensity_model(shop_visit)
    if "constant" in model:
        return np.full(n, float(model["constant"]), dtype=np.float64)

    cost_col = "remaining_cost" if "remaining_cost" in shop_visit.columns else "effective_cost"
    rem_cost = shop_visit[cost_col].fillna(0).astype(float).clip(lower=0).to_numpy()
    gold = shop_visit["offer_gold_start"].fillna(1000).astype(float).clip(lower=1.0).to_numpy()
    cost_ratio = np.clip(rem_cost / gold, 0.0, 2.0)
    log_cost = np.log1p(rem_cost)
    n_opts = (
        shop_visit["visit_affordable_count"].fillna(4).astype(float).to_numpy()
        if "visit_affordable_count" in shop_visit.columns
        else np.full(n, 4.0)
    )
    log_opts = np.log1p(np.maximum(0.0, n_opts))
    rnd = shop_visit["round_number"].fillna(5).astype(float).to_numpy()
    diff = np.minimum(shop_visit["difficulty"].fillna(5).astype(float).to_numpy(), 20.0)

    raw_feats = {"log_cost": log_cost, "cost_ratio": cost_ratio, "log_opts": log_opts, "rnd": rnd, "diff": diff}
    cols = [np.ones(n, dtype=np.float64)]
    for k in ("log_cost", "cost_ratio", "log_opts", "rnd", "diff"):
        mu, sd = model["stats"][k]
        cols.append((raw_feats[k] - mu) / sd)
    kinds = shop_visit["offer_kind"].fillna("").astype(str).to_numpy()
    for k in model["kind_order"]:
        cols.append((kinds == k).astype(np.float64))

    X = np.column_stack(cols)
    w = np.asarray(model["weights"], dtype=np.float64)
    e_hat = sigmoid(safe_matmul(X, w, context="shop_propensity"))
    return np.clip(e_hat, 0.05, 0.95)


# ---------------------------------------------------------------------------
# DerSimonian-Laird Method-of-Moments Empirical Bayes & Match-Clustered SEs
# ---------------------------------------------------------------------------


def estimate_dersimonian_laird_tau2(
    theta_raw: np.ndarray,
    se: np.ndarray,
    prior: np.ndarray,
    n_eff: np.ndarray,
    *,
    min_neff_for_est: float = 15.0,
    tau_min: float = 0.006,
    tau_max: float = 0.08,
) -> tuple[float, float]:
    """Estimate true between-group signal variance tau^2 via DerSimonian-Laird Method of Moments.

    Given cell estimates `theta_raw` with cluster-robust standard errors `se` and parent
    priors `prior`:
      Q = sum_j w_j * (theta_j - prior_j)^2, where w_j = 1 / se_j^2
      tau^2_DL = max(tau_min^2, (Q - J) / (sum(w_j) - sum(w_j^2)/sum(w_j)))

    Returns `(tau2_est, implied_k)` where `implied_k = median(n_eff * se^2) / tau2_est`.
    """
    valid = np.isfinite(theta_raw) & np.isfinite(se) & (se > 1e-5) & (n_eff >= min_neff_for_est)
    if int(valid.sum()) < 5:
        # Fallback conservative signal std = 1.5pp (implies k ~ 900 on typical variance ~0.21)
        tau2 = 0.015 ** 2
        return tau2, 0.21 / tau2

    d = theta_raw[valid] - prior[valid]
    s2 = se[valid] ** 2
    w = 1.0 / s2
    w_sum = float(np.sum(w))
    w2_sum = float(np.sum(w ** 2))
    denom = w_sum - (w2_sum / w_sum) if w_sum > 0 else 0.0
    J = int(valid.sum())
    Q = float(np.sum(w * (d ** 2)))

    if denom <= 1e-9:
        tau2 = 0.015 ** 2
    else:
        tau2_raw = (Q - float(J)) / denom
        tau2 = float(np.clip(tau2_raw, tau_min ** 2, tau_max ** 2))

    # Median effective residual variance sigma^2_eff = median(n_eff * se^2)
    sig2_med = float(np.median(n_eff[valid] * s2))
    implied_k = sig2_med / tau2 if tau2 > 1e-12 else 500.0
    return tau2, float(implied_k)


def _apply_eb_shrinkage_arrays(
    wpa_raw: np.ndarray,
    se_cluster: np.ndarray,
    n_eff: np.ndarray,
    priors: np.ndarray,
    *,
    shrink_k: float | None = None,
    min_neff_for_tau: float = 15.0,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, float, float]:
    """Apply either data-driven DerSimonian-Laird Normal-Normal EB (`shrink_k is None`)
    or fixed-k shrinkage (`shrink_k` float) and return:
      `(wpa_eb, post_se, lcb95, prob_pos, tau_est, implied_k)`.
    """
    n = len(wpa_raw)
    valid = np.isfinite(wpa_raw) & np.isfinite(se_cluster) & (se_cluster > 1e-6) & (n_eff > 0)

    if shrink_k is None:
        tau2, implied_k = estimate_dersimonian_laird_tau2(
            wpa_raw, se_cluster, priors, n_eff, min_neff_for_est=min_neff_for_tau
        )
        s2_safe = np.where(valid, se_cluster ** 2, 1.0)
        wt = np.where(valid, tau2 / (tau2 + s2_safe), 0.0)
        post_var = np.where(valid, (tau2 * s2_safe) / (tau2 + s2_safe), tau2)
        post_se = np.sqrt(np.maximum(post_var, 1e-12))
    else:
        k_val = max(1e-6, float(shrink_k))
        wt = np.where(valid, n_eff / (n_eff + k_val), 0.0)
        # Approximate implied tau^2 from median residual variance / k
        sig2 = float(np.median(n_eff[valid] * (se_cluster[valid] ** 2))) if np.any(valid) else 0.21
        tau2 = max(1e-8, sig2 / k_val)
        implied_k = k_val
        post_se = np.where(valid, se_cluster * np.sqrt(wt), math.sqrt(tau2))

    wpa_eb = wt * np.where(valid, wpa_raw, 0.0) + (1.0 - wt) * priors
    # 95% one-sided Lower Confidence Bound (z = 1.64485)
    lcb95 = wpa_eb - 1.64485 * post_se
    with np.errstate(divide="ignore", invalid="ignore"):
        z_post = np.where(post_se > 1e-9, wpa_eb / post_se, 0.0)
    prob_pos = np.asarray(normal_cdf(z_post), dtype=np.float64)
    return wpa_eb, post_se, lcb95, prob_pos, math.sqrt(tau2), implied_k


def aggregate_wpa_clustered(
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
    cost_col: str = "remaining_cost",
) -> tuple[pd.DataFrame, dict[str, float]]:
    """Vectorized cluster-robust & Empirical-Bayes WPA aggregator (supports overlap weighting).

    1. Aggregates influence scores within `(group_cols, cluster_col)` to compute EXACT
       cluster-robust sandwich standard errors (accounting for up to 56 correlated rows/match
       or repeat accounts!).
    2. When `propensity_col` is given, uses Li-Morgan-Zaslavsky overlap weights
       `w_b = 1 - e_hat`, `w_p = e_hat` (bounded in [0, 1]) to adjust for offer-level confounders.
    3. When `shrink_k is None` (default), estimates true signal variance tau^2 via
       DerSimonian-Laird Method-of-Moments Empirical Bayes at this hierarchy level.
    """
    if df.empty:
        return pd.DataFrame(), {"tau_pct": 0.0, "implied_k": 0.0}

    b = df[flag_col].astype(bool).to_numpy(dtype=np.float64)
    p = 1.0 - b
    win = df["radiant_win"].to_numpy(dtype=np.float64)
    res = df[resid_col].to_numpy(dtype=np.float64)

    if propensity_col and propensity_col in df.columns:
        ehat = np.clip(df[propensity_col].fillna(0.5).to_numpy(dtype=np.float64), 0.05, 0.95)
        wb_wt = b * (1.0 - ehat)
        wp_wt = p * ehat
    else:
        wb_wt = b
        wp_wt = p

    use_cost_col = cost_col if cost_col in df.columns else ("effective_cost" if "effective_cost" in df.columns else None)
    has_cost = use_cost_col is not None
    cost = df[use_cost_col].fillna(0.0).to_numpy(dtype=np.float64) if has_cost else np.zeros(len(df))
    has_reward = "gold_reward" in df.columns
    reward = df["gold_reward"].fillna(0.0).to_numpy(dtype=np.float64) if has_reward else np.zeros(len(df))

    has_cluster = cluster_col in df.columns and df[cluster_col].notna().any()
    cl_vals = df[cluster_col].to_numpy() if has_cluster else np.arange(len(df))

    # Step 1: aggregate within (group_cols, cluster) to obtain cluster-level sufficient statistics
    work = df[group_cols].copy()
    work["_cl"] = cl_vals
    work["_n"] = 1.0
    work["_nb"] = b
    work["_np"] = p
    work["_w_b"] = wb_wt
    work["_w_p"] = wp_wt
    work["_wb"] = win * b
    work["_wp"] = win * p
    work["_rb"] = res * wb_wt
    work["_rp"] = res * wp_wt
    work["_cost"] = cost
    work["_reward"] = reward

    cl_g = work.groupby(group_cols + ["_cl"], dropna=False, sort=False).sum().reset_index()

    # Quadratic cluster terms for exact additive sandwich variance
    cl_g["_n_cl"] = 1.0
    cl_g["_wb2"] = cl_g["_w_b"] ** 2
    cl_g["_wp2"] = cl_g["_w_p"] ** 2
    cl_g["_rb2"] = cl_g["_rb"] ** 2
    cl_g["_rp2"] = cl_g["_rp"] ** 2
    cl_g["_rb_wb"] = cl_g["_rb"] * cl_g["_w_b"]
    cl_g["_rp_wp"] = cl_g["_rp"] * cl_g["_w_p"]
    cl_g["_rb_rp"] = cl_g["_rb"] * cl_g["_rp"]
    cl_g["_rb_wp"] = cl_g["_rb"] * cl_g["_w_p"]
    cl_g["_rp_wb"] = cl_g["_rp"] * cl_g["_w_b"]
    cl_g["_wb_wp"] = cl_g["_w_b"] * cl_g["_w_p"]

    sum_cols = [
        "_n", "_nb", "_np", "_w_b", "_w_p", "_wb", "_wp", "_rb", "_rp", "_cost", "_reward",
        "_n_cl", "_wb2", "_wp2", "_rb2", "_rp2", "_rb_wb", "_rp_wp", "_rb_rp", "_rb_wp", "_rp_wb", "_wb_wp",
    ]
    g = cl_g.groupby(group_cols, dropna=False, sort=False)[sum_cols].sum().reset_index()
    if min_offers > 1:
        g = g[g["_n"] >= min_offers].copy()
    if g.empty:
        return pd.DataFrame(), {"tau_pct": 0.0, "implied_k": 0.0}

    return _finalize_wpa_from_clustered_sums(
        g=g,
        group_cols=group_cols,
        prior_map=prior_map,
        prior_key_cols=prior_key_cols,
        shrink_k=shrink_k,
        has_cost=has_cost,
        has_reward=has_reward,
    )


def aggregate_wpa_from_stats(
    df: pd.DataFrame,
    group_cols: list[str],
    prior_map: dict[tuple[Any, ...], float] | None = None,
    prior_key_cols: list[str] | None = None,
    shrink_k: float | None = None,
    min_offers: int = 1,
    has_cost: bool = False,
    has_reward: bool = False,
) -> tuple[pd.DataFrame, dict[str, float]]:
    """Compute cluster-robust, Empirical-Bayes shrunk WPA from DuckDB additive sufficient stats.

    Supports both full cluster-quadratic stats (`_n_cl, _wb2, _wp2, _rb2, ...`) for exact
    match-clustered sandwich SEs and legacy lightweight stats (`_n, _nb, _np, _rb, _rp`) with
    conservative fallback variance.
    """
    if df.empty:
        return pd.DataFrame(), {"tau_pct": 0.0, "implied_k": 0.0}

    base_cols = ["_n", "_nb", "_np", "_wb", "_wp", "_rb", "_rp"]
    extra_opt = [
        "_w_b", "_w_p", "_n_cl", "_wb2", "_wp2", "_rb2", "_rp2",
        "_rb_wb", "_rp_wp", "_rb_rp", "_rb_wp", "_rp_wb", "_wb_wp",
    ]
    sum_cols = list(base_cols)
    for c in extra_opt:
        if c in df.columns:
            sum_cols.append(c)
    if has_cost and "_cost" in df.columns:
        sum_cols.append("_cost")
    else:
        has_cost = False
    if has_reward and "_reward" in df.columns:
        sum_cols.append("_reward")
    else:
        has_reward = False

    g = df.groupby(group_cols, dropna=False, sort=False)[sum_cols].sum().reset_index()
    if min_offers > 1:
        g = g[g["_n"] >= min_offers].copy()
    if g.empty:
        return pd.DataFrame(), {"tau_pct": 0.0, "implied_k": 0.0}

    return _finalize_wpa_from_clustered_sums(
        g=g,
        group_cols=group_cols,
        prior_map=prior_map,
        prior_key_cols=prior_key_cols,
        shrink_k=shrink_k,
        has_cost=has_cost,
        has_reward=has_reward,
    )


def _finalize_wpa_from_clustered_sums(
    g: pd.DataFrame,
    group_cols: list[str],
    *,
    prior_map: dict[tuple[Any, ...], float] | None,
    prior_key_cols: list[str] | None,
    shrink_k: float | None,
    has_cost: bool,
    has_reward: bool,
) -> tuple[pd.DataFrame, dict[str, float]]:
    n_tot = g["_n"].to_numpy(dtype=np.float64)
    n_buy = g["_nb"].to_numpy(dtype=np.float64)
    n_pass = g["_np"].to_numpy(dtype=np.float64)
    w_b = g["_w_b"].to_numpy(dtype=np.float64) if "_w_b" in g.columns else n_buy
    w_p = g["_w_p"].to_numpy(dtype=np.float64) if "_w_p" in g.columns else n_pass
    rb = g["_rb"].to_numpy(dtype=np.float64)
    rp = g["_rp"].to_numpy(dtype=np.float64)

    with np.errstate(divide="ignore", invalid="ignore"):
        win_buy = np.where(n_buy > 0, g["_wb"].to_numpy(dtype=np.float64) / n_buy, np.nan)
        win_pass = np.where(n_pass > 0, g["_wp"].to_numpy(dtype=np.float64) / n_pass, np.nan)
        both = (n_buy > 0) & (n_pass > 0) & (w_b > 1e-9) & (w_p > 1e-9)
        mu_b = np.where(both, rb / w_b, 0.0)
        mu_p = np.where(both, rp / w_p, 0.0)
        wpa_raw = np.where(both, mu_b - mu_p, 0.0)
        n_eff = np.where(both, (n_buy * n_pass) / (n_buy + n_pass), 0.0)

        # Exact cluster-robust sandwich variance if quadratic cluster sums are present
        if "_rb2" in g.columns and "_n_cl" in g.columns:
            n_cl = g["_n_cl"].to_numpy(dtype=np.float64)
            wb2 = g["_wb2"].to_numpy(dtype=np.float64)
            wp2 = g["_wp2"].to_numpy(dtype=np.float64)
            rb2 = g["_rb2"].to_numpy(dtype=np.float64)
            rp2 = g["_rp2"].to_numpy(dtype=np.float64)
            rb_wb = g["_rb_wb"].to_numpy(dtype=np.float64)
            rp_wp = g["_rp_wp"].to_numpy(dtype=np.float64)
            rb_rp = g["_rb_rp"].to_numpy(dtype=np.float64)
            rb_wp = g["_rb_wp"].to_numpy(dtype=np.float64)
            rp_wb = g["_rp_wb"].to_numpy(dtype=np.float64)
            wb_wp = g["_wb_wp"].to_numpy(dtype=np.float64)

            term_b = (rb2 - 2.0 * mu_b * rb_wb + (mu_b ** 2) * wb2) / np.maximum(w_b ** 2, 1e-12)
            term_p = (rp2 - 2.0 * mu_p * rp_wp + (mu_p ** 2) * wp2) / np.maximum(w_p ** 2, 1e-12)
            cross = (
                rb_rp - mu_p * rb_wp - mu_b * rp_wb + mu_b * mu_p * wb_wp
            ) / np.maximum(w_b * w_p, 1e-12)
            raw_var = term_b + term_p - 2.0 * cross
            # Finite-cluster correction C / (C - 1); floor with conservative variance on tiny cells
            cc = np.where(n_cl > 1.0, n_cl / np.maximum(n_cl - 1.0, 1.0), 1.5)
            var_cl = np.maximum(0.0, raw_var * cc)
            # Guard against degenerate zero empirical variance when n_buy == 1 or n_pass == 1
            var_floor = 0.21 * (1.0 / np.maximum(n_buy, 1.0) + 1.0 / np.maximum(n_pass, 1.0))
            var_final = np.where(
                both & (n_buy >= 3) & (n_pass >= 3) & (n_cl >= 3),
                np.maximum(var_cl, 0.25 * var_floor),
                np.where(both, np.maximum(var_cl, var_floor), np.nan),
            )
            se_cl = np.sqrt(var_final)
        else:
            # Fallback if cluster sums aren't present: assume design effect ~ 1.4 over 0.21 residual variance
            se_cl = np.where(both, np.sqrt(1.4 * 0.21 / np.maximum(n_eff, 1e-9)), np.nan)

    if prior_map and prior_key_cols:
        if len(prior_key_cols) == 1:
            c0 = prior_key_cols[0]
            priors = np.array([prior_map.get((v,), 0.0) for v in g[c0].tolist()], dtype=np.float64)
        else:
            priors = np.array(
                [prior_map.get(k, 0.0) for k in zip(*(g[c].tolist() for c in prior_key_cols))],
                dtype=np.float64,
            )
    else:
        priors = np.zeros(len(g), dtype=np.float64)

    wpa_eb, post_se, lcb95, prob_pos, tau_est, implied_k = _apply_eb_shrinkage_arrays(
        wpa_raw=wpa_raw,
        se_cluster=se_cl,
        n_eff=n_eff,
        priors=priors,
        shrink_k=shrink_k,
    )

    avg_cost = g["_cost"].to_numpy(dtype=np.float64) / n_tot if has_cost else np.zeros(len(g))
    avg_reward = g["_reward"].to_numpy(dtype=np.float64) / n_tot if has_reward else np.zeros(len(g))

    out = g[group_cols].copy()
    out["offers"] = n_tot.astype(int)
    out["bought"] = n_buy.astype(int)
    out["passed"] = n_pass.astype(int)
    if "_n_cl" in g.columns:
        out["n_clusters"] = g["_n_cl"].to_numpy(dtype=int)
    out["buy_rate_pct"] = np.round(100.0 * n_buy / n_tot, 1)
    out["win_rate_bought_pct"] = np.where(np.isnan(win_buy), np.nan, np.round(100.0 * win_buy, 2))
    out["win_rate_passed_pct"] = np.where(np.isnan(win_pass), np.nan, np.round(100.0 * win_pass, 2))
    out["win_diff_pct"] = np.where(both, np.round(100.0 * (win_buy - win_pass), 1), np.nan)
    out["wpa_raw_pct"] = np.where(both, np.round(100.0 * wpa_raw, 2), np.nan)
    out["wpa_eb_pct"] = np.round(100.0 * wpa_eb, 2)
    out["se_pct"] = np.where(np.isfinite(se_cl), np.round(100.0 * se_cl, 2), np.nan)
    out["post_se_pct"] = np.round(100.0 * post_se, 2)
    out["lcb_pct"] = np.round(100.0 * lcb95, 2)
    out["prob_pos"] = np.round(prob_pos, 3)
    out["n_eff"] = np.round(n_eff, 1)
    out["avg_cost"] = np.round(avg_cost, 0) if has_cost else np.nan
    out["avg_reward"] = np.round(avg_reward, 0) if has_reward else np.nan
    with np.errstate(divide="ignore", invalid="ignore"):
        out["wpa_per_1k_gold"] = np.where(
            has_cost & (avg_cost > 0),
            np.round((100.0 * wpa_eb) / (avg_cost / 1000.0), 2),
            np.nan,
        )

    eb_info = {
        "tau_pct": round(100.0 * tau_est, 3),
        "implied_k": round(implied_k, 1),
    }
    return out.sort_values("wpa_eb_pct", ascending=False).reset_index(drop=True), eb_info


# ---------------------------------------------------------------------------
# Item-Adjusted Augment WPA Helper
# ---------------------------------------------------------------------------


def compute_item_adjusted_aug_residuals(
    aug_df: pd.DataFrame,
    item_wpa_map: dict[tuple[str, str], float],
    item_buyrate_map: dict[tuple[str, str], float],
) -> np.ndarray:
    """Adjust each augment offer's residual for the carrying item's baseline WPA:

        r_adj_i = win_resid_i - (bought_i - p_buy_item) * wpa_item

    This isolates WPA(item + affix) - WPA(item without affix), preventing an affix that
    frequently rolls on strong items/scrolls from inheriting the carrying item's WPA.
    """
    r = aug_df["win_resid"].to_numpy(dtype=np.float64)
    b = aug_df["bought"].astype(bool).to_numpy(dtype=np.float64)
    kinds = aug_df["offer_kind"].fillna("").astype(str).tolist()
    ikeys = aug_df["item_key"].fillna("").astype(str).tolist()
    delta = np.array([item_wpa_map.get((k, ik), 0.0) for k, ik in zip(kinds, ikeys)], dtype=np.float64)
    p_bar = np.array([item_buyrate_map.get((k, ik), 0.5) for k, ik in zip(kinds, ikeys)], dtype=np.float64)
    return r - (b - p_bar) * delta
