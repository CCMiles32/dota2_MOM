#!/usr/bin/env python3
"""Damage models: how much damage a build does, in total and per ability.

A win or loss is one result per match; damage is measured for every player, every round and every
ability, so it carries far more signal about what an item or augment does. Two models are trained on the
same inputs as the state-value model (hero, difficulty, round, gold, items, augments, souvenirs, how the
run is going), both on the state after the shop and the fight that follows it:

  total    log(1 + damage per second the hero dealt to non-heroes that round)
  ability  the same for one of the hero's abilities, with the ability as an extra input

Damage is divided by the fight's length because a round's enemies have a fixed amount of health: a
stronger team does not deal more damage, it deals it faster.

Damage is not winning (it ignores surviving, healing and control), so these models do not replace the
state-value model. The script also measures, on held-out matches, how much winning goes with dealing more
damage than expected, which a planner can use to weigh the two.

Needs output/model/states.parquet (written by state_model.py) and the round_damage_profiles table.

Usage:
    python analysis/damage_model.py --data-dir output
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from state_model import HERO_COL, N_BASE, PARAMS, feature_names, featurize, fit, match_bucket  # noqa: E402
from wpa_core import sql_esc_path  # noqa: E402

AFFIX = "item_dark_carnival_affix_"
REG = {**PARAMS, "objective": "regression", "metric": "l2"}


def hero_abilities(vocab: dict[str, int], hero: str) -> list[str]:
    """Ability keys of a hero, from its augment names (same grouping as overlay/planner.py)."""
    prefix = "aug:" + AFFIX + hero.replace("npc_dota_hero_", "") + "_"
    rests = [k[len(prefix):] for k in vocab if k.startswith(prefix)]
    known = {r.split("_dc_")[0] for r in rests if "_dc_" in r} | {r[: -len("_level")] for r in rests if r.endswith("_level")}
    out = set()
    for rest in rests:
        if "_dc_" in rest:
            base = rest.split("_dc_")[0]
        else:
            fits = [k for k in known if rest == k or rest.startswith(k + "_")]
            parts = rest.split("_")
            base = max(fits, key=len) if fits else ("_".join(parts[:2]) if len(parts) >= 3 else parts[0])
        out.add(base.removesuffix("_dc"))
    return sorted(out)


def build_damage(data_dir: Path, out_path: Path) -> None:
    """Damage each hero dealt to non-heroes, per match, round and inflictor, with the fight's length."""
    import duckdb  # type: ignore[import-not-found]

    con = duckdb.connect(":memory:")
    glob = sql_esc_path(data_dir / "parquet") + "/batch_*/"
    con.execute(f"""
        COPY (
            SELECT d.match_id, p.slot, d.round_number, d.inflictor, sum(d.total_dmg)::BIGINT AS dmg,
                   any_value(r.combat_duration_sec) AS secs
            FROM read_parquet('{glob}round_damage_profiles.parquet', union_by_name=true) d
            JOIN (SELECT match_id, hero_name, min(slot) AS slot FROM read_parquet('{glob}players.parquet', union_by_name=true)
                  GROUP BY 1, 2 HAVING count(*) = 1) p ON p.match_id = d.match_id AND p.hero_name = d.attacker
            JOIN read_parquet('{glob}rounds.parquet', union_by_name=true) r
              ON r.match_id = d.match_id AND r.round_number = d.round_number
            WHERE d.attacker_is_hero AND NOT d.target_is_hero AND d.round_number >= 1 AND r.combat_duration_sec >= 5
            GROUP BY 1, 2, 3, 4
        ) TO '{sql_esc_path(out_path)}' (FORMAT PARQUET, COMPRESSION ZSTD)""")
    con.close()


def r2(y: np.ndarray, p: np.ndarray) -> float:
    return round(float(1 - ((y - p) ** 2).sum() / ((y - y.mean()) ** 2).sum()), 4)


def fit_reg(X, y, Xv, yv, cats: list[int], max_rounds: int, n_rounds: int | None = None):
    import lightgbm as lgb  # type: ignore[import-not-found]

    dtr = lgb.Dataset(X, label=y, categorical_feature=cats, free_raw_data=False)
    if n_rounds is not None:
        return lgb.train(REG, dtr, num_boost_round=n_rounds)
    return lgb.train(REG, dtr, num_boost_round=max_rounds, valid_sets=[lgb.Dataset(Xv, label=yv, reference=dtr)],
                     callbacks=[lgb.early_stopping(50, verbose=False)])


def main() -> None:
    from scipy import sparse  # type: ignore[import-not-found]

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", type=Path, default=Path("output"))
    ap.add_argument("--out-dir", type=Path, default=None)
    ap.add_argument("--max-rounds", type=int, default=1500)
    ap.add_argument("--ability-sample", type=float, default=0.5, help="Share of shop visits used for the per-ability model")
    args = ap.parse_args()
    out_dir = args.out_dir or (args.data_dir / "model")
    t0 = time.time()
    spec = json.loads((out_dir / "state_model.json").read_text(encoding="utf-8"))
    dmg_path = out_dir / "damage.parquet"
    if not dmg_path.exists():
        print("Summing damage per player, round and ability ...", flush=True)
        build_damage(args.data_dir, dmg_path)
    df = pd.read_parquet(out_dir / "states.parquet")
    dmg = pd.read_parquet(dmg_path)
    print(f"{len(df):,} shop visits, {len(dmg):,} damage rows ({time.time() - t0:.0f}s)", flush=True)

    heroes = spec["heroes"]
    n_ctx = len(spec["context"]) + 1 + len(spec["holding"])
    vocab = {name: i for i, name in enumerate(spec["features"][n_ctx:])}
    X, _ = featurize(df, "post", vocab, heroes)
    if feature_names(vocab) != spec["features"]:
        raise SystemExit("states.parquet does not match state_model.json: run state_model.py first.")
    key = ["match_id", "slot", "round_number"]
    total = dmg.groupby(key, as_index=False).agg(dmg=("dmg", "sum"), secs=("secs", "first"))
    df = df.merge(total, on=key, how="left")
    has = df["dmg"].notna().to_numpy()
    y_total = np.log1p((df["dmg"].fillna(0) / df["secs"].fillna(1).clip(lower=5)).to_numpy(dtype=np.float32))
    bucket = match_bucket(df["match_id"].to_numpy())
    te, va = bucket < 0.15, (bucket >= 0.15) & (bucket < 0.25)
    tr = ~te & ~va
    results: dict = {"matches": int(df["match_id"].nunique()), "rows_with_damage": int(has.sum())}

    # ---- total damage ----------------------------------------------------
    i_tr, i_va, i_te = (np.flatnonzero(m & has) for m in (tr, va, te))
    base = fit_reg(X[i_tr][:, :N_BASE], y_total[i_tr], X[i_va][:, :N_BASE], y_total[i_va], [HERO_COL], args.max_rounds)
    full = fit_reg(X[i_tr], y_total[i_tr], X[i_va], y_total[i_va], [HERO_COL], args.max_rounds)
    p_base, p_full = base.predict(X[i_te][:, :N_BASE]), full.predict(X[i_te])
    results["total"] = {"r2_run_so_far_only": r2(y_total[i_te], p_base), "r2_with_build": r2(y_total[i_te], p_full),
                        "trees": int(full.best_iteration)}
    print("total damage:", results["total"], f"({time.time() - t0:.0f}s)", flush=True)

    # How much winning goes with dealing more damage than the run so far would predict (held-out matches).
    win = df["win"].to_numpy(dtype=np.float32)
    wbase = fit(X[i_tr][:, :N_BASE], win[i_tr], X[i_va][:, :N_BASE], win[i_va], 1500)
    w_res = (win[i_te] - wbase.predict(X[i_te][:, :N_BASE])) * 100.0
    d_res = y_total[i_te] - p_base
    slope = float((d_res * w_res).sum() / (d_res ** 2).sum())  # win points per 1.0 of log damage
    g = pd.DataFrame({"m": df["match_id"].to_numpy()[i_te], "xy": d_res * w_res, "xx": d_res ** 2}).groupby("m").sum()
    se = float(np.sqrt(((g["xy"] - slope * g["xx"]) ** 2).sum()) / g["xx"].sum())
    results["win_points_per_10pct_damage"] = {"value": round(slope * np.log(1.1), 3), "se": round(se * np.log(1.1), 3)}
    print("win points per +10% damage:", results["win_points_per_10pct_damage"], flush=True)
    final_total = fit_reg(X[has], y_total[has], None, None, [HERO_COL], 0, n_rounds=int(full.best_iteration * 1.1))
    final_total.save_model(str(out_dir / "damage_total.txt"))

    # ---- per ability -----------------------------------------------------
    abil = {h: hero_abilities({"aug:" + k[4:] if k.startswith("aug:") else k: 0 for k in vocab}, h) for h in heroes}
    codes: dict[str, int] = {}
    rows = []
    d2 = dmg.merge(df.loc[has, key + ["hero_name"]].assign(row=np.flatnonzero(has)), on=key, how="inner")
    for hero, keys in abil.items():
        short = hero.replace("npc_dota_hero_", "")
        sub = d2[d2["hero_name"] == hero]
        infl = sub["inflictor"].fillna("")
        visits = df.index[(df["hero_name"] == hero).to_numpy() & has].to_numpy()
        for k in sorted(keys, key=len, reverse=True):
            # the ability's own damage, and anything it spawns that is named after it
            hit = infl.str.startswith(f"{short}_{k}") & ~infl.isin([f"{short}_{o}" for o in keys if o != k and o.startswith(k)])
            per = sub[hit].groupby("row")["dmg"].sum()
            if len(per) < 500 or per.sum() <= 0:
                continue
            codes[f"{hero}|{k}"] = len(codes)
            a = pd.DataFrame({"row": visits, "code": codes[f"{hero}|{k}"]})
            a["dmg"] = a["row"].map(per).fillna(0.0)
            rows.append(a)
    ab = pd.concat(rows, ignore_index=True)
    rng = np.random.default_rng(7)
    keep_visit = rng.random(len(df)) < args.ability_sample
    ab = ab[keep_visit[ab["row"].to_numpy()]].reset_index(drop=True)
    r = ab["row"].to_numpy()
    y_ab = np.log1p((ab["dmg"].to_numpy() / df["secs"].to_numpy()[r].clip(min=5)).astype(np.float32))
    Xa = sparse.hstack([X[r], sparse.csr_matrix((ab["code"].to_numpy(dtype=np.float32) + 1.0).reshape(-1, 1))], format="csr")
    ab_col = Xa.shape[1] - 1
    a_tr, a_va, a_te = tr[r], va[r], te[r]
    n_ctx_cols = list(range(N_BASE)) + [ab_col]
    base_ab = fit_reg(Xa[a_tr][:, n_ctx_cols], y_ab[a_tr], Xa[a_va][:, n_ctx_cols], y_ab[a_va], [HERO_COL, N_BASE], args.max_rounds)
    full_ab = fit_reg(Xa[a_tr], y_ab[a_tr], Xa[a_va], y_ab[a_va], [HERO_COL, ab_col], args.max_rounds)
    results["ability"] = {"abilities": len(codes), "rows": int(len(ab)),
                          "r2_run_so_far_only": r2(y_ab[a_te], base_ab.predict(Xa[a_te][:, n_ctx_cols])),
                          "r2_with_build": r2(y_ab[a_te], full_ab.predict(Xa[a_te])), "trees": int(full_ab.best_iteration)}
    print("ability damage:", results["ability"], f"({time.time() - t0:.0f}s)", flush=True)
    final_ab = fit_reg(Xa, y_ab, None, None, [HERO_COL, ab_col], 0, n_rounds=int(full_ab.best_iteration * 1.1))
    final_ab.save_model(str(out_dir / "damage_ability.txt"))

    (out_dir / "damage_model.json").write_text(json.dumps({"version": 1, "ability_codes": codes, "results": results}), encoding="utf-8")
    print(f"Wrote damage_total.txt, damage_ability.txt and damage_model.json to {out_dir} ({time.time() - t0:.0f}s)", flush=True)


if __name__ == "__main__":
    main()
