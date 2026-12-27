"""Automated regression tests for Midway of Madness parser & WPA data integrity fixes."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "analysis"))
sys.path.insert(0, str(REPO_ROOT / "pipeline"))

from export_dashboard_data import aggregate_wpa_from_stats  # noqa: E402
from shop_wpa import aggregate_wpa, build_prs_sql, fit_and_score_baseline  # noqa: E402


def _has_duckdb_python() -> bool:
    try:
        import duckdb  # noqa: F401
        return True
    except ImportError:
        return False


def _run_duckdb_query_df(setup_sql: str, query_sql: str) -> pd.DataFrame:
    if _has_duckdb_python():
        import duckdb  # type: ignore[import-not-found]

        con = duckdb.connect(":memory:")
        con.execute(setup_sql)
        df = con.execute(query_sql).df()
        con.close()
        return df
    if shutil.which("duckdb"):
        cmd = ["duckdb", "-light-mode", ":memory:"]
    elif shutil.which("nix"):
        cmd = ["nix", "shell", "nixpkgs#duckdb", "-c", "duckdb", "-light-mode", ":memory:"]
    else:
        raise unittest.SkipTest("Neither Python duckdb nor duckdb CLI is available")

    full_sql = f"{setup_sql}\n.mode csv\n.headers on\n{query_sql}\n"
    proc = subprocess.run(cmd, input=full_sql, text=True, capture_output=True, check=True)
    import io

    return pd.read_csv(io.StringIO(proc.stdout.strip()))


class TestPrsSqlAndMetaRecovery(unittest.TestCase):
    def test_reroll_and_pin_recovery_on_legacy_schema(self) -> None:
        setup_sql = """
        CREATE TABLE matches AS SELECT 100::BIGINT AS match_id, 5::INT AS difficulty, 10996::INT AS build_num, true AS radiant_win;
        CREATE TABLE players AS
            SELECT 100::BIGINT AS match_id, 0::INT AS slot, 42::BIGINT AS account_id, 'npc_dota_hero_axe' AS hero_name,
                   3::INT AS respawns_r0_start, 10::INT AS cog_upgrade_count,
                   4::INT AS max_shop_columns, 1::INT AS max_free_rerolls_seen, 20::INT AS event_level;
        CREATE TABLE rounds AS
            SELECT * FROM (VALUES
                (100::BIGINT, 1, 1, 'r1_room', false, false, 3),
                (100::BIGINT, 2, 1, 'r2_room', false, false, 3),
                (100::BIGINT, 3, 1, 'r3_room', false, false, 3),
                (100::BIGINT, 4, 1, 'r4_boss', true,  false, 3),
                (100::BIGINT, 5, 2, 'mini_1',  false, true,  0),
                (100::BIGINT, 6, 2, 'r6_room', false, false, 3),
                (100::BIGINT, 15, 3, 'cogliacci_arena', true, false, 0)
            ) AS t(match_id, round_number, act, room_name, is_boss_round, is_minigame_round, stars_earned);
        -- Legacy PRS rows with broken rerolls_in_offer (off-by-1), bit-30 mask (1073741824), carryover, and R15 NULL NW
        CREATE TABLE player_round_states AS
            SELECT * FROM (VALUES
                (100::BIGINT, 1,  0, 'npc_dota_hero_axe', 0,    0,    3, 0, 0, false, 0,          false, '[]'),
                (100::BIGINT, 2,  0, 'npc_dota_hero_axe', 1500, 1500, 3, 0, 0, true,  2,          false, '[]'), -- new pin bit 1, 1 reroll (2 rolls)
                (100::BIGINT, 3,  0, 'npc_dota_hero_axe', 2200, 3000, 3, 0, 0, true,  2,          false, '[]'), -- unchanged carryover bit 1 -> NOT a new pin
                (100::BIGINT, 4,  0, 'npc_dota_hero_axe', 2600, 4500, 3, 0, 1, true,  1073741826, false, '[]'), -- carryover bit 1 + bit 30 only -> NOT a new card pin
                (100::BIGINT, 5,  0, 'npc_dota_hero_axe', 3000, 6000, 3, 0, 0, true,  1073741827, false, '[]'), -- minigame (no shop!) -> NOT a shop pin
                (100::BIGINT, 6,  0, 'npc_dota_hero_axe', 3500, 8000, 3, 1, 0, true,  7,          true,  '[]'), -- newly set bit 2 (mask 3 -> 7) -> NEW pin!
                (100::BIGINT, 15, 0, 'npc_dota_hero_axe', NULL, NULL, 3, 1, 0, false, 0,          false, '[]')  -- no-shop R15 transition
            ) AS t(match_id, round_number, slot, hero_name, offer_gold_start, offer_nw_start, respawns_end, lives_purchased, rerolls_in_offer, pinned_any_in_offer, locked_mask_end, life_bought, inventory_after_offer_json);
        CREATE TABLE shop_offers AS
            SELECT * FROM (VALUES
                (100::BIGINT, 2, 0, 1),
                (100::BIGINT, 2, 0, 2), -- 2 distinct rolls -> 1 exact reroll
                (100::BIGINT, 3, 0, 3), -- 1 roll -> 0 rerolls
                (100::BIGINT, 4, 0, 4),
                (100::BIGINT, 4, 0, 5),
                (100::BIGINT, 4, 0, 6), -- 3 rolls -> 2 exact rerolls
                (100::BIGINT, 6, 0, 7)  -- 1 roll -> 0 rerolls
            ) AS t(match_id, round_number, slot, roll_number);
        """
        sql = build_prs_sql(use_od=False, use_shop_offers=True, has_locked_mask_start=False)
        df = _run_duckdb_query_df(setup_sql, sql).sort_values("round_number").set_index("round_number")

        # Exact has_shop_offer detection
        self.assertFalse(bool(df.loc[1, "has_shop_offer"]))
        self.assertTrue(bool(df.loc[2, "has_shop_offer"]))
        self.assertTrue(bool(df.loc[3, "has_shop_offer"]))
        self.assertTrue(bool(df.loc[4, "has_shop_offer"]))
        self.assertFalse(bool(df.loc[5, "has_shop_offer"]))
        self.assertTrue(bool(df.loc[6, "has_shop_offer"]))
        self.assertFalse(bool(df.loc[15, "has_shop_offer"]))

        # Exact rerolls recovered from shop_offers (fixes MomParser off-by-one)
        self.assertEqual(int(df.loc[2, "rerolls_in_offer"]), 1)
        self.assertEqual(int(df.loc[3, "rerolls_in_offer"]), 0)
        self.assertEqual(int(df.loc[4, "rerolls_in_offer"]), 2)
        self.assertEqual(int(df.loc[5, "rerolls_in_offer"]), 0)
        self.assertEqual(int(df.loc[6, "rerolls_in_offer"]), 0)

        # Clean card-slot pin recovery (excludes bit 30, unchanged carryover, and minigames)
        self.assertFalse(bool(df.loc[1, "pinned_any_in_offer"]))
        self.assertTrue(bool(df.loc[2, "pinned_any_in_offer"]))
        self.assertFalse(bool(df.loc[3, "pinned_any_in_offer"]))
        self.assertFalse(bool(df.loc[4, "pinned_any_in_offer"]))
        self.assertFalse(bool(df.loc[5, "pinned_any_in_offer"]))
        self.assertTrue(bool(df.loc[6, "pinned_any_in_offer"]))
        self.assertFalse(bool(df.loc[15, "pinned_any_in_offer"]))

    def test_new_schema_uses_exact_momparser_pin_flag(self) -> None:
        setup_sql = """
        CREATE TABLE matches AS SELECT 200::BIGINT AS match_id, 5::INT AS difficulty, 10996::INT AS build_num, true AS radiant_win;
        CREATE TABLE players AS
            SELECT 200::BIGINT AS match_id, 0::INT AS slot, 99::BIGINT AS account_id, 'npc_dota_hero_axe' AS hero_name,
                   3::INT AS respawns_r0_start, 10::INT AS cog_upgrade_count,
                   4::INT AS max_shop_columns, 1::INT AS max_free_rerolls_seen, 20::INT AS event_level;
        CREATE TABLE rounds AS
            SELECT 200::BIGINT AS match_id, 2::INT AS round_number, 1::INT AS act, 'r2_room' AS room_name,
                   false AS is_boss_round, false AS is_minigame_round, 3::INT AS stars_earned;
        -- Player pinned mid-shop, rerolled, then unpinned (locked_mask_end == 0, but MomParser recorded pinned_any_in_offer = true)
        CREATE TABLE player_round_states AS
            SELECT 200::BIGINT AS match_id, 2::INT AS round_number, 0::INT AS slot, 'npc_dota_hero_axe' AS hero_name,
                   1500::INT AS offer_gold_start, 1500::INT AS offer_nw_start, 3::INT AS respawns_end,
                   0::INT AS lives_purchased, 1::INT AS rerolls_in_offer, true AS pinned_any_in_offer,
                   0::INT AS locked_mask_start, 0::INT AS locked_mask_end, false AS life_bought, '[]' AS inventory_after_offer_json;
        CREATE TABLE shop_offers AS
            SELECT * FROM (VALUES (200::BIGINT, 2, 0, 1), (200::BIGINT, 2, 0, 2)) AS t(match_id, round_number, slot, roll_number);
        """
        sql = build_prs_sql(use_od=False, use_shop_offers=True, has_locked_mask_start=True)
        df = _run_duckdb_query_df(setup_sql, sql)
        self.assertTrue(bool(df.iloc[0]["pinned_any_in_offer"]))
        self.assertEqual(int(df.iloc[0]["rerolls_in_offer"]), 1)


class TestBaselineAndDegenerateWpa(unittest.TestCase):
    def test_baseline_excludes_r15_noshop_leak_and_keeps_nw_positive(self) -> None:
        rng = np.random.default_rng(7)
        rows = []
        for mid in range(1, 301):
            # Richer players win more on shop rounds
            wealth = rng.normal(0.0, 1.0)
            win = int(rng.random() < 1.0 / (1.0 + np.exp(-1.2 * wealth)))
            # R1 (pre-game, NW=0)
            rows.append({
                "match_id": mid, "round_number": 1, "act": 1, "is_minigame_round": False,
                "has_shop_offer": False, "slot": 0, "hero_name": "npc_dota_hero_axe",
                "difficulty": 5, "radiant_win": win, "offer_gold_start": 0.0, "offer_nw_start": 0.0,
                "team_nw_start": 0.0, "respawns_prev": 3, "stars_cum_prev": 0,
                "cog_upgrade_count": 15, "max_shop_columns": 4, "max_free_rerolls_seen": 1,
                "event_level": 40, "party_size": 1, "rank_tier": 50,
            })
            # Shop round R4
            nw = max(500.0, 4000.0 * np.exp(0.5 * wealth))
            rows.append({
                "match_id": mid, "round_number": 4, "act": 1, "is_minigame_round": False,
                "has_shop_offer": True, "slot": 0, "hero_name": "npc_dota_hero_axe",
                "difficulty": 5, "radiant_win": win, "offer_gold_start": 1500.0, "offer_nw_start": nw,
                "team_nw_start": nw, "respawns_prev": 3, "stars_cum_prev": 9,
                "cog_upgrade_count": 15, "max_shop_columns": 4, "max_free_rerolls_seen": 1,
                "event_level": 40, "party_size": 1, "rank_tier": 50,
            })
            # Minigame R5 (non-shop, real NW)
            rows.append({
                "match_id": mid, "round_number": 5, "act": 2, "is_minigame_round": True,
                "has_shop_offer": False, "slot": 0, "hero_name": "npc_dota_hero_axe",
                "difficulty": 5, "radiant_win": win, "offer_gold_start": 1800.0, "offer_nw_start": nw + 1000.0,
                "team_nw_start": nw + 1000.0, "respawns_prev": 3, "stars_cum_prev": 12,
                "cog_upgrade_count": 15, "max_shop_columns": 4, "max_free_rerolls_seen": 1,
                "event_level": 40, "party_size": 1, "rank_tier": 50,
            })
            # R15 no-shop victory leak (NULL NW, 100% wins!)
            if win == 1:
                rows.append({
                    "match_id": mid, "round_number": 15, "act": 3, "is_minigame_round": False,
                    "has_shop_offer": False, "slot": 0, "hero_name": "npc_dota_hero_axe",
                    "difficulty": 5, "radiant_win": 1, "offer_gold_start": np.nan, "offer_nw_start": np.nan,
                    "team_nw_start": np.nan, "respawns_prev": 2, "stars_cum_prev": 30,
                    "cog_upgrade_count": 15, "max_shop_columns": 4, "max_free_rerolls_seen": 1,
                    "event_level": 40, "party_size": 1, "rank_tier": 50,
                })

        prs_df = pd.DataFrame(rows)
        p0, summary = fit_and_score_baseline(prs_df)

        # Shop fit must exclude R1, R5 minigame, and R15 no-shop
        self.assertEqual(summary["n_player_rounds"], 300)
        self.assertGreater(summary["n_excluded_noshop_rows"], 0)
        # NW + team_nw must stay positive (no R15 NULL->0 inversion)
        nw_effect = summary["features"]["log_nw_start"] + summary["features"]["log_team_nw_start"]
        self.assertGreater(nw_effect, 0.2)
        # R1 and R5 receive finite p0; R15 no-shop receives NaN
        self.assertTrue(np.all(np.isfinite(p0[prs_df["round_number"] == 1])))
        self.assertTrue(np.all(np.isfinite(p0[prs_df["round_number"] == 4])))
        self.assertTrue(np.all(np.isfinite(p0[prs_df["round_number"] == 5])))
        self.assertTrue(np.all(np.isnan(p0[prs_df["round_number"] == 15])))

    def test_degenerate_zero_buy_wpa_shrinks_to_prior(self) -> None:
        df = pd.DataFrame({
            "item": ["dead_flag"] * 100,
            "bought": [False] * 100,
            "radiant_win": [1] * 60 + [0] * 40,
            "win_resid": [0.15] * 100,
        })
        out1 = aggregate_wpa(df, ["item"], flag_col="bought", shrink_k=15.0)
        self.assertEqual(float(out1.iloc[0]["n_eff"]), 0.0)
        self.assertEqual(float(out1.iloc[0]["wpa_eb_pct"]), 0.0)

        stats_df = pd.DataFrame([{
            "item": "dead_flag", "_n": 100.0, "_nb": 0.0, "_np": 100.0,
            "_wb": 0.0, "_wp": 60.0, "_rb": 0.0, "_rp": 15.0,
        }])
        out3 = aggregate_wpa_from_stats(stats_df, ["item"], shrink_k=15.0)
        self.assertEqual(float(out3.iloc[0]["wpa_eb_pct"]), 0.0)


class TestMomParserAtomicFailure(unittest.TestCase):
    def test_corrupt_replay_writes_zero_orphans_and_records_failed_out(self) -> None:
        parser_bin = REPO_ROOT / "parser" / "build" / "install" / "mom-parser" / "bin" / "mom-parser"
        if not parser_bin.exists():
            self.skipTest("mom-parser binary not built")

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            bad_replay = tdir / "9999999999.dem.bz2"
            bad_replay.write_bytes(b"NOT_A_VALID_REPLAY_PAYLOAD")
            flist = tdir / "files.txt"
            flist.write_text(str(bad_replay.resolve()) + "\n", encoding="utf-8")
            failed_out = tdir / "failed.txt"
            out_dir = tdir / "ndjson"

            args = [
                str(parser_bin),
                "--file-list", str(flist),
                "--failed-out", str(failed_out),
                "--threads", "1",
                str(tdir),
                str(out_dir),
            ]
            from run_batch import has_working_binary

            if has_working_binary("java", ["-version"]):
                cmd = args
            elif shutil.which("nix"):
                cmd = ["nix", "shell", "nixpkgs#jdk21", "-c"] + args
            else:
                self.skipTest("Java 21 not available")

            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            # All replays failed -> non-zero exit code
            self.assertNotEqual(proc.returncode, 0)
            # Failed path recorded accurately
            self.assertTrue(failed_out.exists())
            recorded = [line.strip() for line in failed_out.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(recorded, [str(bad_replay.resolve())])
            # Zero orphaned NDJSON rows and no leftover .tmp_matches directory
            self.assertFalse((out_dir / ".tmp_matches").exists())
            for tbl in ("matches", "combat_events", "hero_positions", "player_round_states", "shop_offers"):
                p = out_dir / f"{tbl}.ndjson"
                if p.exists():
                    self.assertEqual(p.stat().st_size, 0, f"Unexpected non-empty {tbl}.ndjson after failed parse")


class TestItemAndAntiqueCatalog(unittest.TestCase):
    def test_vpk_catalog_costs_recipes_and_antiques(self) -> None:
        vpk_custom = REPO_ROOT / "data" / "vpk" / "npc_items_custom.txt"
        if not vpk_custom.exists():
            self.skipTest("Valve VPK files not present")

        import json
        import re
        from build_dashboard import pack_multi_diff_data, render_dashboard_html
        from item_catalog import build_item_catalog

        cat = build_item_catalog(REPO_ROOT)
        items = cat["items"]
        antiques = [v for v in items.values() if v["ant"]]
        self.assertEqual(len(antiques), 25)
        self.assertGreaterEqual(len(items), 180)

        # Every item's recipe variants must sum to its exact Source 2 cost, and tooltips have 0 leaked %tokens%
        for ik, it in items.items():
            self.assertGreater(it["cost"], 0, f"Zero cost item: {ik}")
            for variant in it["rec"]:
                var_sum = it["rc"] + sum(items[ck]["cost"] for ck in variant)
                self.assertEqual(var_sum, it["cost"], f"Cost mismatch on {ik} variant {variant}")
            for sec in it["desc"]:
                leaked = re.findall(r"%[a-zA-Z_][a-zA-Z0-9_]*%", sec["text"])
                self.assertEqual(leaked, [], f"Leaked tooltip tokens on {ik}: {leaked}")

        # Verify multi-variant antiques & nested upgrade chains
        self.assertEqual(len(items["item_dc_apex"]["rec"]), 3)
        self.assertEqual(len(items["item_dc_vambrace"]["rec"]), 3)
        self.assertEqual(len(items["item_dc_trident"]["rec"]), 4)
        self.assertEqual(items["item_necronomicon_4"]["rec"], [["item_necronomicon_3"]])
        self.assertEqual(items["item_necronomicon_3"]["rec"], [["item_necronomicon_2"]])
        self.assertEqual(items["item_dc_devils_will"]["rec"], [["item_dagon_5"]])

        # Verify custom IsObsolete=1 disables Buckler/Basilius/Headdress recipes
        for base_k in ("item_buckler", "item_ring_of_basilius", "item_headdress"):
            self.assertEqual(items[base_k]["rec"], [], f"{base_k} should be a base component in MoM")
            self.assertEqual(items[base_k]["cost"], 425)

        # Verify reverse builds-into and transitive reachable antiques
        self.assertIn("item_dc_vambrace", items["item_bracer"]["into"])
        self.assertIn("item_dc_apex", items["item_bracer"]["ants"])
        self.assertIn("item_treads_of_ermacor", items["item_bracer"]["ants"])
        self.assertIn("item_dc_trident", items["item_sange_and_yasha"]["into"])

        # Verify icon coverage + template rendering with zero leftover placeholders
        atlas_path = REPO_ROOT / "data" / "icon_atlas.json"
        atlas = json.loads(atlas_path.read_text(encoding="utf-8")) if atlas_path.exists() else {}
        minimal_bundle = {
            "global_meta": {},
            "diff_filters": [{"key": "all", "label": "All", "games": 1, "wr": 50.0}],
            "difficulties": [],
            "hero_pools": {},
            "hero_diffs": {},
            "sim": {},
            "blessing_tree": {},
            "item_catalog": cat,
            "slices": {
                "all": {
                    "kpis": {}, "stages": [], "sa": {}, "st": {}, "pc": [], "sp": [],
                    "md": [], "gtc": [], "gbc": [], "gts": [], "heroes": [], "hd": {},
                }
            },
        }
        compact = pack_multi_diff_data(minimal_bundle, atlas)
        if atlas:
            missing_icons = [k for k, v in compact["IC"]["items"].items() if v.get("img") is None]
            self.assertEqual(missing_icons, [], f"Items missing icons in atlas: {missing_icons}")

        html = render_dashboard_html(compact, compress=True)
        for tok in ("/*__LOCAL_THEME_CSS__*/", "/*__DATA_BLOCK__*/", "/*__APP_JS__*/", "/*__SIMULATOR_JS__*/", "/*__ITEMS_JS__*/", "/*__UPGRADES_JS__*/"):
            self.assertNotIn(tok, html)
        self.assertIn('id="page-items"', html)
        self.assertIn("function renderItemsPage()", html)


if __name__ == "__main__":
    unittest.main()
