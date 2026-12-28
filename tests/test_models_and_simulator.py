"""Automated statistical, model-sanity, VPK, simulator, and dashboard integrity tests."""

from __future__ import annotations

import base64
import gzip
import json
import math
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "analysis"))
sys.path.insert(0, str(REPO_ROOT / "pipeline"))

from blessing_wpa import (  # noqa: E402
    _assign_account_grouped_folds,
    decode_single_blessing_json,
    fit_blessing_wpa_model,
    load_blessing_tree,
)
from build_dashboard import render_dashboard_html  # noqa: E402
from build_lookups import validate_lookups  # noqa: E402
from export_dashboard_data import build_difficulty_filter_defs  # noqa: E402
from fetch_icons import parse_vpk_affix_targets  # noqa: E402
from fetch_vpk_data import FALLBACK_COMMIT_SHA, raw_url  # noqa: E402
from item_catalog import build_item_catalog  # noqa: E402
from opendota_common import build_replay_url, compute_pacing_wait, parse_replay_url  # noqa: E402
from shop_simulator import (  # noqa: E402
    ShopCardOption,
    ShopKnowledgeBase,
    ShopState,
    evaluate_shop,
    score_bundle_ev,
    sequential_wor_draw,
)
from wpa_core import (  # noqa: E402
    aggregate_wpa_clustered,
    compute_item_adjusted_aug_residuals,
    compute_remaining_cost,
    estimate_dersimonian_laird_tau2,
    fit_and_score_baseline,
    load_item_cost_catalog,
    load_scroll_costs,
)


class TestStatisticalAndModelInvariants(unittest.TestCase):
    def test_vpk_lookups_and_scroll_pricing(self) -> None:
        scroll_costs = load_scroll_costs(REPO_ROOT)
        self.assertEqual(scroll_costs, {1: 500, 2: 1000, 3: 1600, 4: 2400})

        rules = json.loads((REPO_ROOT / "data" / "mom_shop_rules.json").read_text(encoding="utf-8"))
        items_by_id = json.loads((REPO_ROOT / "data" / "mom_items.json").read_text(encoding="utf-8"))
        mods_by_id = json.loads((REPO_ROOT / "data" / "mom_modifiers.json").read_text(encoding="utf-8"))
        # Real lookups must pass validation
        validate_lookups(
            loc={f"k{i}": "v" for i in range(600)},
            shop_rules=rules,
            modifiers_list=list(mods_by_id.values()),
            items_list=list(items_by_id.values()),
            items_by_id=items_by_id,
        )
        # Corrupted item_id=1 must fail loudly
        bad_items = dict(items_by_id)
        bad_items["1"] = {"item_id": 1, "internal_name": "Version"}
        with self.assertRaises(ValueError):
            validate_lookups(
                loc={f"k{i}": "v" for i in range(600)},
                shop_rules=rules,
                modifiers_list=list(mods_by_id.values()),
                items_list=list(items_by_id.values()),
                items_by_id=bad_items,
            )

        affix_path = REPO_ROOT / "data" / "vpk" / "npc_items_affixes.txt"
        if affix_path.exists():
            targets = parse_vpk_affix_targets(affix_path)
            self.assertGreater(len(targets), 100)
        else:
            # Always exercise tokenized KV1 parser in fresh-clone CI where data/vpk/ is absent
            with tempfile.TemporaryDirectory() as tmp:
                sample_kv = Path(tmp) / "sample_affixes.txt"
                sample_kv.write_text(
                    '"DOTAAbilities" {\n'
                    '  "item_dark_carnival_affix_axe_spin" {\n'
                    '    "AbilityValues" { "axe_counter_helix_dc" "15" }\n'
                    '  }\n'
                    '}\n',
                    encoding="utf-8",
                )
                self.assertEqual(
                    parse_vpk_affix_targets(sample_kv),
                    {"item_dark_carnival_affix_axe_spin": "axe_counter_helix_dc"},
                )

    def test_blessing_tree_fresh_clone_without_vpk_dir(self) -> None:
        """Verify load_blessing_tree works on a fresh clone with zero data/vpk/ files."""
        prebuilt = REPO_ROOT / "data" / "mom_blessings.json"
        self.assertTrue(prebuilt.exists(), "data/mom_blessings.json must be committed for fresh-clone runs")
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            (fake_root / "data").mkdir()
            shutil.copy2(prebuilt, fake_root / "data" / "mom_blessings.json")
            tree_fb = load_blessing_tree(fake_root)
            self.assertEqual(len(tree_fb["tracks"]), 8)
            self.assertEqual(sum(len(t["nodes"]) for t in tree_fb["tracks"]), 64)
            # Roundtrip decode of a sample track-0 depth-1 modifier
            n0 = tree_fb["tracks"][0]["nodes"][0]
            depths, pts, exact = decode_single_blessing_json(
                json.dumps([{"id": n0["mod_id"], "val": n0["val"]}]),
                tree_fb,
            )
            self.assertTrue(exact)
            self.assertEqual(depths[0], 1)
            self.assertEqual(pts, n0["cost"])
            # If raw VPK is present locally, verify prebuilt tree matches live VPK parse exactly
            if (REPO_ROOT / "data" / "vpk" / "blessings.vdata").exists():
                tree_vpk = load_blessing_tree(REPO_ROOT, prefer_vpk=True)
                self.assertEqual(tree_fb["all_blessing_mod_ids"], tree_vpk["all_blessing_mod_ids"])
                for a, b in zip(tree_fb["tracks"], tree_vpk["tracks"]):
                    self.assertEqual(a["name"], b["name"])
                    self.assertEqual(a["cum_costs"], b["cum_costs"])
                    self.assertEqual(a["sig_to_depth"], b["sig_to_depth"])

    def test_item_catalog_and_vpk_fallback_url(self) -> None:
        self.assertEqual(len(FALLBACK_COMMIT_SHA), 40)
        self.assertIn(FALLBACK_COMMIT_SHA, raw_url(FALLBACK_COMMIT_SHA, "game/test.vdata"))
        # Fresh-clone test (no data/vpk/ directory)
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            (fake_root / "data").mkdir()
            for fn in ("mom_items.json", "mom_shop_rules.json", "mom_modifiers.json", "mom_rarities.json"):
                shutil.copy2(REPO_ROOT / "data" / fn, fake_root / "data" / fn)
            cat_fb = build_item_catalog(fake_root)
            self.assertIn("items", cat_fb)
            self.assertGreaterEqual(len(cat_fb["items"]), 50)
        if (REPO_ROOT / "data" / "vpk" / "items.txt").exists():
            cat_full = build_item_catalog(REPO_ROOT)
            self.assertGreater(len(cat_full["items"]), 150)

    def test_exact_remaining_cost_and_scrolls(self) -> None:
        by_internal, _ = load_item_cost_catalog(REPO_ROOT)
        scroll_costs = load_scroll_costs(REPO_ROOT)
        # Enchantment scroll pricing uses Valve exact affix-level pricing
        self.assertEqual(
            compute_remaining_cost(
                "item_dark_carnival_enchantment_paper", 0, 0.0, [], by_internal,
                offer_kind="enchantment_scroll", affix_level=3, scroll_costs=scroll_costs,
            ),
            1600.0,
        )
        self.assertEqual(
            compute_remaining_cost(
                "item_dark_carnival_enchantment_paper", 0, 20.0, [], by_internal,
                offer_kind="enchantment_scroll", affix_level=2, scroll_costs=scroll_costs,
            ),
            800.0,
        )
        # Component credit on a composite item (e.g., item_echo_sabre or item_black_king_bar)
        bkb = by_internal.get("item_black_king_bar")
        self.assertIsNotNone(bkb)
        assert bkb is not None
        full_cost = float(bkb["cost"])
        comps = [c for c in bkb["components"] if not c.startswith("item_recipe_") and c in by_internal]
        self.assertTrue(len(comps) >= 1)
        owned_c = comps[0]
        rem = compute_remaining_cost("item_black_king_bar", full_cost, 0.0, [owned_c], by_internal)
        self.assertEqual(rem, full_cost - float(by_internal[owned_c]["cost"]))
        rem_disc = compute_remaining_cost("item_black_king_bar", full_cost, 20.0, [owned_c], by_internal)
        self.assertEqual(rem_disc, round((full_cost - float(by_internal[owned_c]["cost"])) * 0.8))

    def test_stage1_oof_baseline_nonmonotonic_difficulty_calibration(self) -> None:
        rng = np.random.default_rng(123)
        # Non-monotonic difficulty win rates mirroring real MoM: Diff 2 = 85%, Diff 4 = 25%, Diff 5 = 60%
        diff_true_logit = {2: 1.7, 4: -1.1, 5: 0.4}
        rows = []
        mid = 1
        for diff, base_lo in diff_true_logit.items():
            for _ in range(120):
                team_gold_shock = rng.normal(0.0, 0.8)
                p_win = 1.0 / (1.0 + math.exp(-(base_lo + 0.6 * team_gold_shock)))
                win = int(rng.random() < p_win)
                for rnd in (2, 6, 11):
                    for slot in range(4):
                        gold = max(200.0, 1500.0 + 400.0 * rnd + 500.0 * team_gold_shock + rng.normal(0, 150))
                        nw = max(500.0, 1200.0 * rnd + 900.0 * team_gold_shock + rng.normal(0, 200))
                        rows.append(
                            {
                                "match_id": mid,
                                "round_number": rnd,
                                "act": 1 if rnd <= 4 else (2 if rnd <= 9 else 3),
                                "room_name": "arena_a",
                                "is_boss_round": False,
                                "is_minigame_round": False,
                                "has_shop_offer": True,
                                "slot": slot,
                                "account_id": mid * 10 + slot,
                                "hero_name": "npc_dota_hero_axe" if slot % 2 == 0 else "npc_dota_hero_lina",
                                "team_heroes_csv": "npc_dota_hero_axe|npc_dota_hero_lina|npc_dota_hero_axe|npc_dota_hero_lina",
                                "difficulty": diff,
                                "build_num": 10996,
                                "radiant_win": win,
                                "offer_gold_start": gold,
                                "offer_nw_start": nw,
                                "team_nw_start": nw,
                                "respawns_prev": 3,
                                "team_respawns_prev": 12,
                                "deaths_cum_prev": 0,
                                "team_deaths_cum_prev": 0,
                                "stars_cum_prev": rnd * 2,
                                "cog_upgrade_count": 20,
                                "max_shop_columns": 3,
                                "max_free_rerolls_seen": 1,
                                "event_level": 10,
                                "party_size": 4,
                                "rank_tier": np.nan if slot == 0 else 50.0,
                            }
                        )
                mid += 1

        df = pd.DataFrame(rows)
        p0, summary = fit_and_score_baseline(df, model_backend="gam")
        self.assertTrue(np.all(np.isfinite(p0)))
        self.assertEqual(summary["oof_folds"], 5)
        self.assertLess(summary["max_diff_cal_err_pp"], 6.0)
        self.assertGreater(summary["brier_skill_score"], 0.15)
        self.assertIn("rank_tier_missing", summary["features"])
        self.assertIn("diff:2", summary["features"])
        self.assertIn("diff:4", summary["features"])

    def test_clustered_se_and_dersimonian_laird_eb_shrinkage(self) -> None:
        # Within-match repeated correlated residuals must yield larger match-clustered SE than i.i.d. SE
        rng = np.random.default_rng(7)
        rows = []
        for m in range(60):
            match_shock = rng.normal(0.0, 0.45)
            bought = m % 2 == 0
            for rep in range(10):
                rows.append(
                    {
                        "match_id": m,
                        "item_key": "item_test",
                        "bought": bought,
                        "radiant_win": 1 if match_shock > 0 else 0,
                        "win_resid": match_shock + rng.normal(0.0, 0.02),
                    }
                )
        df = pd.DataFrame(rows)
        out_cl, _ = aggregate_wpa_clustered(df, ["item_key"], shrink_k=0.0, cluster_col="match_id")
        out_iid, _ = aggregate_wpa_clustered(df, ["item_key"], shrink_k=0.0, cluster_col="nonexistent_iid")
        se_cl = float(out_cl.iloc[0]["se_pct"])
        se_iid = float(out_iid.iloc[0]["se_pct"])
        self.assertGreater(se_cl, 2.0 * se_iid)

        # DerSimonian-Laird EB recovers implied k >> 15 on realistic small true signal tau ~ 0.015
        n_cells = 100
        true_theta = rng.normal(0.0, 0.015, size=n_cells)
        n_eff = rng.uniform(50.0, 800.0, size=n_cells)
        se = np.sqrt(0.21 / n_eff)
        obs = true_theta + rng.normal(0.0, se)
        tau2, implied_k = estimate_dersimonian_laird_tau2(obs, se, np.zeros(n_cells), n_eff)
        self.assertGreater(implied_k, 100.0)
        self.assertLess(math.sqrt(tau2), 0.04)

    def test_item_adjusted_augment_residuals_remove_item_confounding(self) -> None:
        # Neutral affix rolling on a +5% WPA item should adjust down to ~0%
        df = pd.DataFrame(
            {
                "offer_kind": ["shop_item_component"] * 4,
                "item_key": ["item_strong"] * 4,
                "bought": [True, True, False, False],
                "win_resid": [0.025, 0.025, -0.025, -0.025],
            }
        )
        adj = compute_item_adjusted_aug_residuals(
            df,
            item_wpa_map={("shop_item_component", "item_strong"): 0.05},
            item_buyrate_map={("shop_item_component", "item_strong"): 0.50},
        )
        self.assertAlmostEqual(float(adj[df["bought"]].mean() - adj[~df["bought"]].mean()), 0.0, places=6)

    def test_blessing_account_grouped_folds_zero_leakage(self) -> None:
        # Repeat accounts spanning multiple matches must NEVER split across folds
        rows = []
        for m in range(40):
            for slot in range(4):
                # First 20 matches share a 4-stack of accounts 100..103; remaining 20 are unique
                acct = (100 + slot) if m < 10 else (1000 + m * 4 + slot)
                rows.append({"match_id": m, "slot": slot, "account_id": acct})
        df4 = pd.DataFrame(rows)
        folds, n_clusters = _assign_account_grouped_folds(df4, n_m=40, n_folds=5)
        self.assertEqual(n_clusters, 31)  # 10 linked matches collapsed to 1 component + 30 singleton matches
        # All 10 matches of the 4-stack must live in the exact same fold
        stack_folds = {fi for fi, f in enumerate(folds) for m in f if m < 10}
        self.assertEqual(len(stack_folds), 1)

        # Smoke test collinearity-free fit on synthetic matches
        tree = load_blessing_tree(REPO_ROOT)
        rng = np.random.default_rng(9)
        m_rows, p_rows = [], []
        for m in range(60):
            win = int(rng.random() < 0.55)
            m_rows.append({"match_id": m, "difficulty": 5 if m % 3 else 2, "radiant_win": win})
            for slot in range(4):
                p_rows.append(
                    {
                        "match_id": m,
                        "slot": slot,
                        "account_id": m * 4 + slot + 1,
                        "hero_name": "npc_dota_hero_axe",
                        "event_level": 10,
                        "hero_badge_xp": 500,
                        "cog_upgrades_json": "[]",
                    }
                )
        model = fit_blessing_wpa_model(pd.DataFrame(m_rows), pd.DataFrame(p_rows), tree, run_cv=False)
        self.assertEqual(model["n_matches"], 60)
        self.assertEqual(len(model["pts_baseline_wpa"]), 81)
        self.assertTrue(all(math.isfinite(x) for x in model["pts_baseline_wpa"]))

    def test_shop_simulator_exact_wor_and_symmetric_gold_hurdle(self) -> None:
        # 1. Exact sequential WOR sampling never drops cards even when 1 item dominates 96% weight!
        probs = np.array([0.96, 0.01, 0.01, 0.01, 0.01], dtype=np.float64)
        rng = np.random.default_rng(0)
        hits = np.zeros(len(probs), dtype=np.int64)
        for _ in range(1000):
            draw = sequential_wor_draw(probs, 3, rng)
            self.assertEqual(len(draw), 3)
            self.assertEqual(len(set(draw.tolist())), 3)
            hits[draw] += 1
        # Dominant item appears nearly 100% of draws; remaining 4 each appear ~50% (NOT 1-(1-0.01)^3 = 3%!)
        self.assertGreater(hits[0] / 1000.0, 0.98)
        self.assertGreater(hits[1] / 1000.0, 0.40)

        # 2. Diminishing returns on multi-item bundle
        ev_single, _ = score_bundle_ev([(2.0, 1000.0, True)], gold_hurdle_per_100g=0.05)
        ev_double, _ = score_bundle_ev([(2.0, 1000.0, True), (2.0, 1000.0, True)], gold_hurdle_per_100g=0.05)
        self.assertLess(ev_double, 2.0 * ev_single)

        # 3. Expensive low-WPA offer triggers PASS / SAVE GOLD instead of blind BUY
        kb = ShopKnowledgeBase(wpa_dir=Path("/nonexistent_wpa_dir"))
        kb.wpa_global[("shop_item_header", "item_ultimate_scepter")] = 0.20  # tiny +0.20% for 4200g!
        state = ShopState(
            hero_name="npc_dota_hero_axe",
            round_number=3,
            gold=4500,
            reroll_cost=300,
            free_rerolls=0,
            shop_columns=3,
            offers=[ShopCardOption("shop_item_header", "item_ultimate_scepter", "Aghanim's Scepter", 4200.0)],
        )
        res = evaluate_shop(kb, state, n_mc=100, seed=1)
        self.assertEqual(res["recommendation"], "PASS / SAVE GOLD")

    def test_slim_difficulty_tiers_and_compressed_dashboard_bundle(self) -> None:
        # 39 fragmented difficulties collapse cleanly to 10 meaningful tiers
        diffs = list(range(1, 40))
        m_df = pd.DataFrame({"match_id": range(len(diffs) * 30), "difficulty": np.repeat(diffs, 30), "radiant_win": 1})
        dc = m_df.groupby("difficulty", as_index=False).agg(games=("match_id", "count"))
        fdefs = build_difficulty_filter_defs(m_df, dc, granular_diffs=False)
        keys = [k for k, _, _ in fdefs]
        self.assertEqual(keys, ["all", "1", "2", "3", "4", "5", "6-7", "8-10", "11+", "5+"])

        # Gzip+base64 dashboard HTML roundtrip & zero unresolved template markers
        tiny_compact = {"S": ["Axe"], "I": [], "gm": {}, "df": [], "diffs": [], "pools": {}, "hdiffs": {}, "sim": {}, "bt": {}, "slices": {"all": {"heroes": []}}}
        html = render_dashboard_html(tiny_compact, compress=True)
        for marker in ("/*__LOCAL_THEME_CSS__*/", "/*__DATA_BLOCK__*/", "/*__APP_JS__*/", "/*__SIMULATOR_JS__*/", "/*__UPGRADES_JS__*/"):
            self.assertNotIn(marker, html)
        m = re.search(r'<script id="mom-data-gz" type="application/gzip\+base64">([^<]+)</script>', html)
        self.assertIsNotNone(m)
        assert m is not None
        decoded = json.loads(gzip.decompress(base64.b64decode(m.group(1))).decode("utf-8"))
        self.assertEqual(decoded["S"], ["Axe"])

    def test_opendota_common_helpers(self) -> None:
        url = build_replay_url(123, 9148881846, 77777)
        self.assertEqual(url, "http://replay123.valve.net/570/9148881846_77777.dem.bz2")
        self.assertEqual(parse_replay_url(url or ""), (123, 9148881846, 77777))
        self.assertAlmostEqual(compute_pacing_wait(100.0, 1, 60.0, now_mono=100.4), 0.6, places=5)




class ContextWpaHelperTests(unittest.TestCase):
    """Helpers behind the context (given-what-you-own) WPA tables in shop_wpa.py."""

    def test_parse_inventory_augment_names(self) -> None:
        from shop_wpa import parse_inventory_augment_names

        inv = json.dumps(
            [
                {"item_name": "item_boots", "augments": [{"augment_name": "affix_a", "level": 3}, {"augment_name": "affix_b"}]},
                {"item_name": "item_crown", "augments": []},
                "item_plain_string",
            ]
        )
        self.assertEqual(parse_inventory_augment_names(inv), ["affix_a", "affix_b"])
        self.assertEqual(parse_inventory_augment_names(None), [])
        self.assertEqual(parse_inventory_augment_names("not json"), [])

    def test_owned_souvenirs_start_after_the_round_they_were_taken(self) -> None:
        import duckdb

        from shop_wpa import build_owned_souvenirs
        from wpa_core import sql_esc_path

        tmp = Path(tempfile.mkdtemp(prefix="mom_ctx_test_"))
        try:
            batch = tmp / "batch_0001"
            batch.mkdir()
            con = duckdb.connect(":memory:")
            items = tmp / "mom_items.parquet"
            con.execute(
                f"""COPY (SELECT * FROM (VALUES (1, 'relic_a', 'souvenir'), (2, 'relic_b', 'souvenir'), (3, 'item_boots', 'base_item'))
                        t(item_id, internal_name, category)) TO '{sql_esc_path(items)}' (FORMAT PARQUET)"""
            )
            con.execute(
                f"""COPY (SELECT * FROM (VALUES (10, 0, 1, 1, true, false), (10, 0, 5, 2, false, false), (10, 0, 5, 2, true, true))
                        t(match_id, slot, round_number, ability_id, picked, is_dismiss))
                    TO '{sql_esc_path(batch / "event_npc_offers.parquet")}' (FORMAT PARQUET)"""
            )
            con.execute(
                f"""COPY (SELECT * FROM (VALUES (10, 0, 7, 2, true), (10, 0, 3, 3, true))
                        t(match_id, slot, round_number, item_id, bought))
                    TO '{sql_esc_path(batch / "shop_offers.parquet")}' (FORMAT PARQUET)"""
            )
            out = tmp / "own.parquet"
            self.assertTrue(build_owned_souvenirs([batch], sql_esc_path(items), out))
            rows = con.execute(f"SELECT souv_key, from_round FROM read_parquet('{sql_esc_path(out)}') ORDER BY 1").fetchall()
            con.close()
            # relic_a picked at the round-1 door prize; relic_b only counts from the round-7 purchase
            # (the unpicked and dismissed dealer rows are ignored); boots is not a souvenir.
            self.assertEqual(rows, [("relic_a", 1), ("relic_b", 7)])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class StateModelHelperTests(unittest.TestCase):
    def test_holding_tokens_counts_items_augment_levels_and_souvenirs(self) -> None:
        from state_model import holding_tokens

        inv = json.dumps([
            {"item_name": "item_boots", "purchased_price": 500, "augments": []},
            {"item_name": "item_boots", "purchased_price": 400, "augments": [{"augment_name": "aug_a", "level": 2}]},
            {"item_name": "item_kaya", "purchased_price": 2000,
             "augments": [{"augment_name": "aug_a", "level": 1}, {"augment_name": "aug_b", "level": 3}]},
        ])
        tok, nums = holding_tokens(inv, ["relic_x"])
        self.assertEqual(tok, {"item:item_boots": 2.0, "item:item_kaya": 1.0, "aug:aug_a": 3.0, "aug:aug_b": 3.0, "souv:relic_x": 1.0})
        self.assertEqual(nums, [3.0, 2900.0, 3.0, 6.0, 1.0])  # items, value, augments, levels, souvenirs
        self.assertEqual(holding_tokens(None, []), ({}, [0.0, 0.0, 0.0, 0.0, 0.0]))
        self.assertEqual(holding_tokens("not json", [])[0], {})

    def test_match_split_is_stable_and_keeps_a_match_together(self) -> None:
        from state_model import match_bucket

        ids = np.array([9140753776, 9140753776, 9140753777, 123])
        a, b = match_bucket(ids), match_bucket(ids[::-1])[::-1]
        self.assertTrue(np.array_equal(a, b))  # depends only on the match id, not on order or on other matches
        self.assertEqual(a[0], a[1])
        self.assertTrue(((a >= 0) & (a < 1)).all())

    def test_featurize_moves_gold_and_tokens_between_pre_and_post(self) -> None:
        import pandas as pd
        from state_model import CONTEXT, HOLDING, featurize

        row = {c: 1 for c in CONTEXT}
        row.update(hero_name="npc_dota_hero_mars", round_number=3, offer_gold_start=900, offer_gold_end=400,
                   prev_inv_json="[]", inv_json=json.dumps([{"item_name": "item_boots", "purchased_price": 500, "augments": []}]),
                   souvs="relic_x:3|relic_y:1")
        df = pd.DataFrame([row])
        heroes = {"npc_dota_hero_mars": 0}
        post, vocab = featurize(df, "post", None, heroes, min_count=1)
        pre, _ = featurize(df, "pre", vocab, heroes)
        gold = len(CONTEXT) + 1 + HOLDING.index("gold")
        tok = lambda name: len(CONTEXT) + 1 + len(HOLDING) + vocab[name]  # noqa: E731
        self.assertEqual((post[0, gold], pre[0, gold]), (400.0, 900.0))
        self.assertEqual((post[0, tok("item:item_boots")], pre[0, tok("item:item_boots")]), (1.0, 0.0))
        # a souvenir taken this round is held after the shop but not before it; an earlier one is held in both
        self.assertEqual((post[0, tok("souv:relic_x")], pre[0, tok("souv:relic_x")]), (1.0, 0.0))
        self.assertEqual((post[0, tok("souv:relic_y")], pre[0, tok("souv:relic_y")]), (1.0, 1.0))


class PlannerTests(unittest.TestCase):
    def test_augments_are_grouped_by_ability(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "overlay"))
        try:
            import planner
        except ImportError as exc:  # the overlay needs numpy only; anything else missing is a real failure
            self.skipTest(str(exc))
        pre = "aug:item_dark_carnival_affix_"

        class Fake:
            spec = {"features": ["gold", pre + "mars_spear_dc_damage", pre + "mars_spear_dc_level", pre + "mars_bulwark_dc_level",
                                 pre + "sniper_take_aim_level", pre + "sniper_take_aim_attack_range",
                                 pre + "sniper_keen_scope_bonus_damage_for_range", pre + "relic_veil_of_avernus_barrier"]}

        self.assertEqual({k: len(v) for k, v in planner.abilities(Fake, "npc_dota_hero_mars").items()}, {"bulwark": 1, "spear": 2})
        self.assertEqual(sorted(planner.abilities(Fake, "npc_dota_hero_sniper")), ["keen_scope", "take_aim"])
        self.assertEqual(planner.souvenir_augments(Fake, "item_dark_carnival_relic_veil_of_avernus"),
                         ["item_dark_carnival_affix_relic_veil_of_avernus_barrier"])


class DamageModelHelperTests(unittest.TestCase):
    def test_hero_abilities_match_the_overlay_grouping(self) -> None:
        try:
            from analysis import damage_model
        except ImportError as exc:
            self.skipTest(str(exc))
        pre = "aug:item_dark_carnival_affix_"
        vocab = {pre + "mars_spear_dc_damage": 0, pre + "mars_spear_dc_level": 1, pre + "mars_bulwark_dc_level": 2,
                 pre + "sniper_take_aim_level": 3, pre + "sniper_take_aim_attack_range": 4, "item:item_blink": 5}
        self.assertEqual(damage_model.hero_abilities(vocab, "npc_dota_hero_mars"), ["bulwark", "spear"])
        self.assertEqual(damage_model.hero_abilities(vocab, "npc_dota_hero_sniper"), ["take_aim"])
        self.assertEqual(damage_model.r2(damage_model.np.array([1.0, 2.0, 3.0]), damage_model.np.array([1.0, 2.0, 3.0])), 1.0)


class GameLinkTests(unittest.TestCase):
    def test_parse_takes_hero_gold_and_carried_items_only(self) -> None:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "overlay"))
        import gsi

        st = gsi.parse({"map": {"game_state": "DOTA_GAMERULES_STATE_GAME_IN_PROGRESS"}, "player": {"gold": 1234},
                        "hero": {"name": "npc_dota_hero_mars"},
                        "items": {"slot0": {"name": "item_boots"}, "slot1": {"name": "empty"}, "slot7": {"name": "item_blink"},
                                  "stash0": {"name": "item_branches"}, "teleport0": {"name": "item_tpscroll"}}})
        self.assertEqual((st.hero, st.gold, st.items, st.in_game), ("npc_dota_hero_mars", 1234, ["item_boots", "item_blink"], True))
        empty = gsi.parse({"hero": "not a dict", "items": [], "player": {"gold": "x"}})
        self.assertEqual((empty.hero, empty.gold, empty.items, empty.in_game), ("", None, [], False))
        self.assertFalse(gsi.parse({"hero": {"name": "npc_dota_hero_mars"}, "map": {"game_state": "DOTA_GAMERULES_STATE_POST_GAME"}}).in_game)


if __name__ == "__main__":
    unittest.main()
