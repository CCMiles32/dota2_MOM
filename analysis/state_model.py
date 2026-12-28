#!/usr/bin/env python3
"""State-value model: chance of winning the run from a player's whole situation after a shop.

`shop_wpa.py` answers "does buying this offer help on average?". This model answers the question a
build planner needs: "given everything I hold, which purchase leaves me best placed?". It learns

    V(state) = P(run is won | hero, difficulty, round, gold, items, augments, souvenirs, how the run is going)

from one row per shop visit, and a purchase is scored as V(state after buying) - V(state after passing).
Because gold is part of the state, spending has a cost the model has learned, and because the whole
inventory is in the state, combinations are covered without counting each one separately.

What keeps it honest
  * Matches, not rows, are split into train / validation / test, since four players and every round of
    a match share one outcome.
  * "How the run is going" (net worth before the shop, lives, deaths, stars, rank, party size) is in the
    state, so a purchase is compared between players who were equally placed before they shopped.
  * The advantage check: on held-out matches, shop visits are grouped by how much the model says the
    purchases improved the state, and each group's real win rate is compared with what was expected
    before the shop. A model that only memorised "rich players win" shows nothing here.
  * The learning curve retrains on growing shares of the matches, to show whether more data would help.

More data improves it without code changes: the item, augment and souvenir vocabulary is taken from the
data (anything seen often enough gets its own input), and the tree count is chosen by early stopping.

Outputs (in --out-dir, default output/model):
  states.parquet      one row per shop visit (cached; delete to rebuild)
  state_model.txt     the LightGBM model, trained on all matches
  state_model.json    the inputs it expects, typical values for inputs a screen reader cannot see, and
                      the held-out results

Usage:
    python analysis/state_model.py --data-dir output
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import zlib
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from wpa_core import REPO_ROOT, build_prs_sql, sql_esc_path  # noqa: E402

TABLES = ("matches", "players", "rounds", "player_round_states", "shop_offers", "event_npc_offers", "opendota_players")

# Inputs describing the run so far; the same before and after the shop.
CONTEXT = [
    "difficulty", "round_number", "act", "is_boss_round", "offer_nw_start", "team_nw_start", "respawns_prev",
    "team_respawns_prev", "deaths_cum_prev", "team_deaths_cum_prev", "stars_cum_prev", "cog_upgrade_count",
    "event_level", "party_size", "rank_tier",
]
# Inputs describing what the player holds; these change with a purchase.
HOLDING = ["gold", "n_items", "inv_value", "n_augs", "aug_levels", "n_souvs"]
# Context a screen reader cannot see; the overlay fills these with the typical value for the difficulty and round.
UNSEEN = ["team_nw_start", "respawns_prev", "team_respawns_prev", "deaths_cum_prev", "team_deaths_cum_prev",
          "stars_cum_prev", "cog_upgrade_count", "event_level", "party_size", "rank_tier"]

PARAMS = dict(
    objective="binary", learning_rate=0.05, num_leaves=63, min_data_in_leaf=300, feature_fraction=0.5,
    bagging_fraction=0.8, bagging_freq=1, lambda_l2=10.0, max_bin=127, cat_smooth=20.0, verbose=-1,
)


# ---------------------------------------------------------------------------
# One row per shop visit
# ---------------------------------------------------------------------------
def build_states(data_dir: Path, out_path: Path, max_batches: int | None = None) -> None:
    import duckdb  # type: ignore[import-not-found]

    batches = sorted(b for b in (data_dir / "parquet").glob("batch_*") if (b / "matches.parquet").exists())
    if max_batches:
        batches = batches[:max_batches]
    if not batches:
        raise SystemExit(f"No parquet batches under {data_dir / 'parquet'}")
    con = duckdb.connect(":memory:")
    have = set()
    for t in TABLES:
        files = [b / f"{t}.parquet" for b in batches if (b / f"{t}.parquet").exists()]
        if files:
            flist = ", ".join(f"'{sql_esc_path(f)}'" for f in files)
            con.execute(f"CREATE VIEW {t} AS SELECT * FROM read_parquet([{flist}], union_by_name=true)")
            have.add(t)
    items = sql_esc_path(REPO_ROOT / "data" / "mom_items.parquet")
    prs_cols = {r[0] for r in con.execute("DESCRIBE SELECT * FROM player_round_states").fetchall()}
    base = build_prs_sql(use_od="opendota_players" in have, use_shop_offers=True,
                         has_locked_mask_start="locked_mask_start" in prs_cols, include_prev_inv=True)
    con.execute(f"CREATE TEMP TABLE base AS {base}")
    # A souvenir is held from the round it was taken (free door prize, post-boss dealer, or bought in the shop).
    con.execute(f"""
        CREATE TEMP TABLE owned AS
        SELECT match_id, slot, souv_key, min(from_round) AS from_round FROM (
            SELECT e.match_id, e.slot, e.round_number AS from_round, mi.internal_name AS souv_key
            FROM event_npc_offers e JOIN read_parquet('{items}') mi ON e.ability_id = mi.item_id
            WHERE e.picked AND NOT e.is_dismiss AND mi.category = 'souvenir'
            UNION ALL
            SELECT s.match_id, s.slot, s.round_number, mi.internal_name
            FROM shop_offers s JOIN read_parquet('{items}') mi ON s.item_id = mi.item_id
            WHERE s.bought AND mi.category = 'souvenir'
        ) GROUP BY 1, 2, 3""")
    con.execute(f"""
        COPY (
            SELECT b.match_id, b.round_number, b.slot, b.hero_name, b.difficulty, b.act,
                   b.is_boss_round::INT AS is_boss_round, b.radiant_win AS win,
                   b.offer_gold_start, prs.offer_gold_end, b.offer_nw_start, b.team_nw_start, b.respawns_prev,
                   b.team_respawns_prev, b.deaths_cum_prev, b.team_deaths_cum_prev, b.stars_cum_prev,
                   b.cog_upgrade_count, b.event_level, b.party_size, b.rank_tier,
                   b.prev_inv_json, prs.inventory_after_offer_json AS inv_json, sv.souvs
            FROM base b
            JOIN player_round_states prs USING (match_id, round_number, slot)
            LEFT JOIN (
                SELECT b2.match_id, b2.round_number, b2.slot,
                       string_agg(o.souv_key || ':' || o.from_round::VARCHAR, '|') AS souvs
                FROM base b2 JOIN owned o ON o.match_id = b2.match_id AND o.slot = b2.slot AND o.from_round <= b2.round_number
                GROUP BY 1, 2, 3
            ) sv USING (match_id, round_number, slot)
            WHERE b.has_shop_offer AND prs.inventory_after_offer_json IS NOT NULL AND b.hero_name IS NOT NULL
        ) TO '{sql_esc_path(out_path)}' (FORMAT PARQUET, COMPRESSION ZSTD)""")
    con.close()


# ---------------------------------------------------------------------------
# Turning a situation into model inputs
# ---------------------------------------------------------------------------
def holding_tokens(inv_json: str | None, souvs: list[str]) -> tuple[dict[str, float], list[float]]:
    """Tokens for what is held ("item:x" count, "aug:x" level total, "souv:x") and the HOLDING numbers bar gold."""
    tok: dict[str, float] = {}
    n_items = value = n_augs = levels = 0.0
    if inv_json:
        try:
            inv = json.loads(inv_json)
        except (TypeError, ValueError):
            inv = []
        for it in inv if isinstance(inv, list) else []:
            name = it.get("item_name")
            if not name:
                continue
            tok["item:" + name] = tok.get("item:" + name, 0.0) + 1.0
            n_items += 1
            value += float(it.get("purchased_price") or 0)
            for a in it.get("augments") or []:
                an = a.get("augment_name")
                if an:
                    lv = float(a.get("level") or 1)
                    tok["aug:" + an] = tok.get("aug:" + an, 0.0) + lv
                    n_augs += 1
                    levels += lv
    for s in souvs:
        tok["souv:" + s] = 1.0
    return tok, [n_items, value, n_augs, levels, float(len(souvs))]


def featurize(df: pd.DataFrame, when: str, vocab: dict[str, int] | None, heroes: dict[str, int], min_count: int = 30):
    """Sparse input matrix for the states `when` = "post" (after the shop) or "pre" (before it)."""
    from scipy import sparse  # type: ignore[import-not-found]

    inv_col, gold_col = ("inv_json", "offer_gold_end") if when == "post" else ("prev_inv_json", "offer_gold_start")
    rounds = df["round_number"].to_numpy()
    rows_tok: list[dict[str, float]] = []
    hold = np.zeros((len(df), len(HOLDING)), dtype=np.float32)
    hold[:, 0] = df[gold_col].to_numpy(dtype=np.float32, na_value=np.nan)
    for i, (inv, sv) in enumerate(zip(df[inv_col].to_numpy(), df["souvs"].to_numpy())):
        held = []
        if isinstance(sv, str) and sv:
            for part in sv.split("|"):
                key, _, frm = part.rpartition(":")
                if when == "post" or int(frm) < rounds[i]:
                    held.append(key)
        tok, nums = holding_tokens(inv if isinstance(inv, str) else None, held)
        rows_tok.append(tok)
        hold[i, 1:] = nums
    if vocab is None:
        counts: dict[str, int] = {}
        for tok in rows_tok:
            for k in tok:
                counts[k] = counts.get(k, 0) + 1
        vocab = {k: j for j, k in enumerate(sorted(k for k, c in counts.items() if c >= min_count))}
    indptr, indices, data = [0], [], []
    for tok in rows_tok:
        for k, v in tok.items():
            j = vocab.get(k)
            if j is not None:
                indices.append(j)
                data.append(v)
        indptr.append(len(indices))
    toks = sparse.csr_matrix((np.asarray(data, dtype=np.float32), np.asarray(indices, dtype=np.int32),
                              np.asarray(indptr, dtype=np.int64)), shape=(len(df), len(vocab)))
    ctx = df[CONTEXT].to_numpy(dtype=np.float32, na_value=np.nan)
    hero = df["hero_name"].map(heroes).fillna(-1).to_numpy(dtype=np.float32).reshape(-1, 1)
    X = sparse.hstack([sparse.csr_matrix(np.nan_to_num(ctx, nan=-1.0)), sparse.csr_matrix(hero + 1.0),
                       sparse.csr_matrix(np.nan_to_num(hold, nan=0.0)), toks], format="csr", dtype=np.float32)
    return X, vocab


def feature_names(vocab: dict[str, int]) -> list[str]:
    return CONTEXT + ["hero"] + HOLDING + [k for k, _ in sorted(vocab.items(), key=lambda kv: kv[1])]


HERO_COL = len(CONTEXT)
N_BASE = len(CONTEXT) + 1  # context + hero: what the "before the shop, ignoring the build" baseline sees


def match_bucket(match_ids: np.ndarray) -> np.ndarray:
    """A stable number in [0, 1) per match, so the split never changes when more matches are added."""
    return np.fromiter((zlib.crc32(str(int(m)).encode()) % 100000 / 100000 for m in match_ids), dtype=np.float64,
                       count=len(match_ids))


def fit(X, y, Xv, yv, rounds: int, seed: int = 1, n_rounds: int | None = None):
    import lightgbm as lgb  # type: ignore[import-not-found]

    dtr = lgb.Dataset(X, label=y, categorical_feature=[HERO_COL], free_raw_data=False)
    if n_rounds is not None:
        return lgb.train({**PARAMS, "seed": seed}, dtr, num_boost_round=n_rounds)
    dv = lgb.Dataset(Xv, label=yv, reference=dtr)
    return lgb.train({**PARAMS, "seed": seed}, dtr, num_boost_round=rounds, valid_sets=[dv],
                     callbacks=[lgb.early_stopping(60, verbose=False)])


def scores(y: np.ndarray, p: np.ndarray) -> dict[str, float]:
    from sklearn.metrics import log_loss, roc_auc_score  # type: ignore[import-not-found]

    return {"logloss": round(float(log_loss(y, p)), 5), "auc": round(float(roc_auc_score(y, p)), 5),
            "brier": round(float(np.mean((p - y) ** 2)), 5)}


def logit(p: np.ndarray) -> np.ndarray:
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def advantage_check(test: pd.DataFrame, v_post: np.ndarray, v_pre: np.ndarray, bins: int = 5) -> tuple[list[dict], dict]:
    """Do visits the model rates as better purchases really win more than expected before the shop?

    "Expected" is the model's own value of the state before the shop (same inventory as the round before,
    gold unspent), so the build the player already had is accounted for. Returns the groups and the slope
    of real gain on rated gain (1.0 = the ratings are the right size; below 1 = they overstate).
    """
    adv = (v_post - v_pre) * 100.0
    changed = (test["inv_json"].fillna("") != test["prev_inv_json"].fillna("")).to_numpy()
    d = pd.DataFrame({"match_id": test["match_id"].to_numpy(), "adv": adv, "resid": (test["win"].to_numpy() - v_pre) * 100.0})[changed]
    slope = float((d["adv"] * d["resid"]).sum() / max(1e-9, (d["adv"] ** 2).sum()))
    # The same slope among visits in the same round that spent about the same gold. This is the one that
    # matters for choosing between offers: it shows the model separates good purchases from bad ones of
    # the same size, and is not just rewarding players for spending more.
    spent = (test["offer_gold_start"] - test["offer_gold_end"]).to_numpy()[changed]
    d["band"] = test["round_number"].to_numpy()[changed] * 100 + pd.qcut(spent, 10, labels=False, duplicates="drop")
    da, dr = d["adv"] - d.groupby("band")["adv"].transform("mean"), d["resid"] - d.groupby("band")["resid"].transform("mean")
    same_spend = float((da * dr).sum() / max(1e-9, (da ** 2).sum()))
    per_match = pd.DataFrame({"m": d["match_id"], "xy": da * dr, "xx": da ** 2}).groupby("m").sum()
    same_spend_se = float(np.sqrt(((per_match["xy"] - same_spend * per_match["xx"]) ** 2).sum()) / per_match["xx"].sum())
    d["bin"] = pd.qcut(d["adv"], bins, labels=False, duplicates="drop")
    out = []
    for b, g in d.groupby("bin"):
        per_match = g.groupby("match_id")["resid"].agg(["sum", "count"])
        mean = per_match["sum"].sum() / per_match["count"].sum()
        # match-clustered standard error of the mean
        se = float(np.sqrt(((per_match["sum"] - mean * per_match["count"]) ** 2).sum()) / per_match["count"].sum())
        out.append({"group": int(b) + 1, "visits": int(len(g)), "matches": int(len(per_match)),
                    "model_says_pts": round(float(g["adv"].mean()), 2), "won_more_than_expected_pts": round(float(mean), 2),
                    "se_pts": round(se, 2)})
    return out, {"all": round(slope, 3), "same_round_and_spend": round(same_spend, 3), "same_round_and_spend_se": round(same_spend_se, 3)}


def evidence_and_income(df: pd.DataFrame, X_post, vocab: dict[str, int]) -> dict:
    """Small tables a planner needs beside the model.

    support: per hero, how many player-runs ever held each item / augment / souvenir (so advice can say how
             much it rests on).  income: typical gold gained between leaving one shop and entering the next.
    """
    from scipy import sparse  # type: ignore[import-not-found]

    n_tok = len(vocab)
    toks = (X_post[:, X_post.shape[1] - n_tok:] > 0).astype(np.float32).tocsr()
    run_code, _ = pd.factorize(df["match_id"].to_numpy() * 10 + df["slot"].to_numpy())
    hero_names = sorted(df["hero_name"].unique())
    hero_code = df["hero_name"].map({h: i for i, h in enumerate(hero_names)}).to_numpy()
    n_runs = int(run_code.max()) + 1
    rows = np.arange(len(df))
    by_run = sparse.csr_matrix((np.ones(len(df), dtype=np.float32), (run_code, rows)), shape=(n_runs, len(df))) @ toks
    by_run.data[:] = 1.0  # held at any point in the run
    run_hero = np.zeros(n_runs, dtype=np.int64)
    run_hero[run_code] = hero_code
    by_hero = (sparse.csr_matrix((np.ones(n_runs, dtype=np.float32), (run_hero, np.arange(n_runs))),
                                 shape=(len(hero_names), n_runs)) @ by_run).toarray()
    names = [k for k, _ in sorted(vocab.items(), key=lambda kv: kv[1])]
    support = {h: {names[j]: int(c) for j, c in enumerate(by_hero[i]) if c >= 5} for i, h in enumerate(hero_names)}
    hero_runs = {h: int((run_hero == i).sum()) for i, h in enumerate(hero_names)}

    d = df[["match_id", "slot", "round_number", "difficulty", "offer_gold_start", "offer_gold_end"]].sort_values(
        ["match_id", "slot", "round_number"])
    nxt = d.groupby(["match_id", "slot"])["offer_gold_start"].shift(-1)
    d = d.assign(income=nxt - d["offer_gold_end"]).dropna(subset=["income"])
    inc = d.groupby(["difficulty", "round_number"])["income"].agg(["median", "count"]).reset_index()
    income = {f"{int(r.difficulty)}|{int(r.round_number)}": int(r["median"]) for _, r in inc.iterrows() if r["count"] >= 50}
    income_any = {str(int(k)): int(v) for k, v in d.groupby("round_number")["income"].median().items()}
    return {"support": support, "hero_runs": hero_runs, "income": income, "income_any_difficulty": income_any}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", type=Path, default=REPO_ROOT / "output")
    ap.add_argument("--out-dir", type=Path, default=None)
    ap.add_argument("--test-frac", type=float, default=0.15, help="Share of matches held out for testing")
    ap.add_argument("--val-frac", type=float, default=0.10, help="Share of matches used to choose the tree count")
    ap.add_argument("--fractions", default="0.1,0.25,0.5,1.0", help="Shares of the training matches for the learning curve")
    ap.add_argument("--max-rounds", type=int, default=3000)
    ap.add_argument("--min-count", type=int, default=30, help="An item/augment/souvenir needs this many rows to get its own input")
    ap.add_argument("--max-batches", type=int, default=None, help="Only use the first N batches (quick runs)")
    ap.add_argument("--no-curve", action="store_true", help="Skip the learning curve")
    ap.add_argument("--refresh-extras", action="store_true",
                    help="Only recompute the evidence counts and gold income in an existing state_model.json (no training)")
    args = ap.parse_args()
    out_dir = args.out_dir or (args.data_dir / "model")
    out_dir.mkdir(parents=True, exist_ok=True)
    states_path = out_dir / "states.parquet"
    t0 = time.time()
    if not states_path.exists():
        print("Building one row per shop visit ...", flush=True)
        build_states(args.data_dir, states_path, args.max_batches)
    df = pd.read_parquet(states_path)
    n_matches = int(df["match_id"].nunique())
    print(f"{len(df):,} shop visits from {n_matches:,} matches ({time.time() - t0:.0f}s); win rate {df['win'].mean():.3f}", flush=True)

    bucket = match_bucket(df["match_id"].to_numpy())
    is_test = bucket < args.test_frac
    is_val = (bucket >= args.test_frac) & (bucket < args.test_frac + args.val_frac)
    is_train = ~is_test & ~is_val
    heroes = {h: i for i, h in enumerate(sorted(df["hero_name"].unique()))}
    y = df["win"].to_numpy(dtype=np.float32)

    X_post, vocab = featurize(df, "post", None, heroes, args.min_count)
    X_pre, _ = featurize(df, "pre", vocab, heroes)
    print(f"{X_post.shape[1]:,} inputs ({len(vocab):,} items, augments and souvenirs) ({time.time() - t0:.0f}s)", flush=True)
    tr, va, te = np.flatnonzero(is_train), np.flatnonzero(is_val), np.flatnonzero(is_test)

    if args.refresh_extras:
        spec_path = out_dir / "state_model.json"
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        if spec["features"] != feature_names(vocab):
            raise SystemExit("The saved model was trained with different inputs: retrain instead of --refresh-extras.")
        spec.update(evidence_and_income(df, X_post, vocab))
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        print(f"Updated {spec_path} ({time.time() - t0:.0f}s)", flush=True)
        return

    # Baseline: how the run was going before the shop, ignoring the build.
    base = fit(X_pre[tr][:, :N_BASE], y[tr], X_pre[va][:, :N_BASE], y[va], args.max_rounds)
    p_base = base.predict(X_pre[te][:, :N_BASE])
    # The state-value model.
    model = fit(X_post[tr], y[tr], X_post[va], y[va], args.max_rounds)
    v_post, v_pre = model.predict(X_post[te]), model.predict(X_pre[te])
    results = {
        "matches": n_matches, "shop_visits": int(len(df)), "test_matches": int(df["match_id"].to_numpy()[te].size and len(set(df["match_id"].to_numpy()[te]))),
        "win_rate": round(float(y.mean()), 4), "trees": int(model.best_iteration or model.current_iteration()),
        "baseline_before_shop": scores(y[te], p_base), "state_model": scores(y[te], v_post),
    }
    results["advantage_check"], results["advantage_slope"] = advantage_check(df.iloc[te], v_post, v_pre)
    print(json.dumps({k: v for k, v in results.items() if k != "advantage_check"}, indent=1), flush=True)
    print(pd.DataFrame(results["advantage_check"]).to_string(index=False), flush=True)

    if not args.no_curve:
        curve = []
        train_bucket = (bucket[tr] - args.test_frac - args.val_frac) / (1 - args.test_frac - args.val_frac)
        for frac in [float(f) for f in args.fractions.split(",")]:
            sub = tr[train_bucket < frac]
            m = fit(X_post[sub], y[sub], X_post[va], y[va], args.max_rounds)
            b = fit(X_pre[sub][:, :N_BASE], y[sub], X_pre[va][:, :N_BASE], y[va], args.max_rounds)
            s, sb = scores(y[te], m.predict(X_post[te])), scores(y[te], b.predict(X_pre[te][:, :N_BASE]))
            curve.append({"share": frac, "matches": int(len(set(df["match_id"].to_numpy()[sub]))), "logloss": s["logloss"],
                          "auc": s["auc"], "baseline_logloss": sb["logloss"],
                          "gain_over_baseline": round(sb["logloss"] - s["logloss"], 5)})
            print("learning curve:", curve[-1], flush=True)
        results["learning_curve"] = curve

    # The model that ships: every match, with the tree count chosen above.
    final = fit(X_post, y, None, None, 0, n_rounds=max(50, int(results["trees"] * 1.1)))
    final.save_model(str(out_dir / "state_model.txt"))
    typical = (df.groupby(["difficulty", "round_number"])[UNSEEN].median().round(2).reset_index())
    spec = {
        "version": 1, "features": feature_names(vocab), "context": CONTEXT, "holding": HOLDING, "hero_col": HERO_COL,
        "heroes": heroes, "vocab_size": len(vocab), "unseen": UNSEEN,
        "typical": {f"{int(r.difficulty)}|{int(r.round_number)}": [None if pd.isna(v) else float(v) for v in r[UNSEEN]]
                    for r in typical.itertuples(index=False) for r in [pd.Series(r._asdict())]},
        "typical_all": [None if pd.isna(v) else float(v) for v in df[UNSEEN].median()],
        "results": results,
        **evidence_and_income(df, X_post, vocab),
    }
    (out_dir / "state_model.json").write_text(json.dumps(spec), encoding="utf-8")
    print(f"Wrote {out_dir / 'state_model.txt'} and state_model.json ({time.time() - t0:.0f}s)", flush=True)


if __name__ == "__main__":
    main()
