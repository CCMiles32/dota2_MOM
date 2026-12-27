# Midway of Madness Analytics

An end-to-end replay collection, Source 2 `.dem` parsing, DuckDB/Parquet analytics, and statistical modeling pipeline for Dota 2's **Midway of Madness** (`DarkCarnival` / `game_mode = 19`) event mode.

- **Live 5-Page Dashboard:** https://ccmiles32.github.io/dota2_MOM/ *(52,468 matches · lazy-loaded difficulty slices)*
- **Precomputed Downloads (Offline Dashboard + WPA Tables):** [GitHub Releases (`v1.0.0`)](https://github.com/CCMiles32/dota2_MOM/releases/tag/v1.0.0)
- **Full 18 GB Parquet Warehouse (52,468 Matches / 2.22B Combat Events):** [Hugging Face Datasets (`CCMiles32/dota2-midway-of-madness`)](https://huggingface.co/datasets/CCMiles32/dota2-midway-of-madness)

## Quickstart With Prebuilt Data (No Replay Collection Needed)

- **Explore the dashboard right now:** Open https://ccmiles32.github.io/dota2_MOM/ in your browser, or download standalone `dashboard.html` (11 MB) from [Release `v1.0.0`](https://github.com/CCMiles32/dota2_MOM/releases/tag/v1.0.0).
- **Run the Shop Decision Simulator immediately:** Download `wpa_tables.tar.gz` (4 MB) from [Release `v1.0.0`](https://github.com/CCMiles32/dota2_MOM/releases/tag/v1.0.0) and unpack into `output/`:
  ```bash
  mkdir -p output
  tar -xzf wpa_tables.tar.gz -C output
  python3 analysis/shop_simulator.py --interactive
  ```
- **Re-run all WPA models, Blessing DP, or `--backtest` on all 52,468 matches (~865 MB core tables):**
  ```bash
  pip install huggingface_hub
  hf download CCMiles32/dota2-midway-of-madness \
    --repo-type dataset --local-dir output \
    --include "parquet/batch_*/matches.parquet" \
    --include "parquet/batch_*/players.parquet" \
    --include "parquet/batch_*/rounds.parquet" \
    --include "parquet/batch_*/player_round_states.parquet" \
    --include "parquet/batch_*/shop_offers.parquet" \
    --include "parquet/batch_*/purchases.parquet" \
    --include "parquet/batch_*/event_npc_offers.parquet" \
    --include "parquet/batch_*/opendota_players.parquet"
  python3 -c 'from pathlib import Path; from pipeline.run_batch import write_views_sql; write_views_sql(Path("output"))'
  python3 analysis/shop_wpa.py --data-dir output
  python3 analysis/blessing_wpa.py --data-dir output
  ```
- **Query directly with DuckDB (zero local download):**
  ```sql
  SELECT difficulty, count(*) AS matches, round(100.0 * avg(CASE WHEN radiant_win THEN 1 ELSE 0 END), 2) AS wr_pct
  FROM 'hf://datasets/CCMiles32/dota2-midway-of-madness/parquet/batch_*/matches.parquet'
  GROUP BY 1 ORDER BY 1;
  ```
  *(To pull the full 18 GB warehouse including `round_damage_profiles`, `hero_positions`, and `combat_events`, omit the `--include` flags above.)*

## What It Includes

- **High-Throughput Replay Collector (`pipeline/daily_collector.py`)** — Quota-aware OpenDota discovery (`sweep` -> gap backfill -> historical `backfill`) with concurrent Valve CDN downloads, live terminal telemetry (`rich`), and rolling Parquet commits.
- **Multi-Threaded Source 2 Replay Parser (`parser/`)** — Java 21 + [Clarity 5](https://github.com/skadistats/clarity) extractor that streams compressed `.dem.bz2` / `.dem.zst` / `.dem.gz` archives in memory into 9 normalized fact tables (matches, players, rounds, round states, shop offers, purchases, event NPCs, 3-second hero positions, and combat events).
- **Immutable Parquet & DuckDB Warehouse (`pipeline/run_batch.py`)** — Atomic Zstd-compressed Parquet batch ingestion, pre-aggregated Layer-2 `round_damage_profiles`, and auto-generated read-only `views.sql`.
- **Confounder-Adjusted WPA Engine (`analysis/wpa_core.py`, `analysis/shop_wpa.py`)** — Match-grouped out-of-fold cross-fitted Stage-1 baseline (LightGBM or interacted Logistic GAM with categorical difficulty/round, teammate composition, lives, deaths, boss/room, `build_num`, and explicit `rank_tier` missingness), exact component-credited remaining-cost positivity filtering, Valve exact enchantment scroll pricing, overlap-weighted propensity adjustment, item-adjusted augment WPA, exact match-clustered sandwich SEs, and DerSimonian-Laird Method-of-Moments Empirical-Bayes shrinkage.
- **Cog-Board Upgrade Optimizer (`analysis/blessing_wpa.py`)** — Lossless 8-track blessing decoder against Valve's `blessings.vdata`, collinearity-free empirical-usage-centered WPA, account/party-grouped 5-fold CV with nested L2 tuning, pairwise keystone interaction & LightGBM benchmarks, within-player respec fixed-effects stress tests, and exact Multiple-Choice Knapsack DP for point budgets `1..80`.
- **Shop Decision Simulator & Backtester (`analysis/shop_simulator.py`)** — Combines Valve's official shop draw weights (`data/mom_shop_rules.json`) with empirical WPA tables and Stage-1 marginal gold opportunity costs to simulate diminishing-returns Buy bundles, sequential multi-roll Reroll EV (exact sequential without-replacement sampling), Pinning, and Pass/Save Gold — plus an offline held-out replay backtester (`--backtest`).
- **Interactive 5-Page HTML Dashboard (`analysis/export_dashboard_data.py`, `analysis/build_dashboard.py`, `analysis/dashboard/`)** — Compact gzip-compressed (~11 MB with 768 inline WebP icons, down from 49 MB; 10 difficulty tiers, optional `--split-slices`) self-contained dashboard covering:
  1. Stage & Meta Analytics
  2. Hero & Round Explorer
  3. Shop Decision Simulator
  4. Upgrade Planner (1–80 Points)
  5. Items & Antiques (All 187 Items & Exact Gold Costs + 25 Antique Crafting Trees + Owned-Component Calculator)

## Architecture

```text
OpenDota API + Valve CDN (.dem.bz2)
        │
        ▼
pipeline/daily_collector.py   (or pipeline/redownload.py)
        │
        ▼
pipeline/run_batch.py ──► parser/ (MomParser: Java 21 + Clarity 5)
        │                          │
        ▼                          ▼
output/parquet/batch_XXXX/*.parquet + output/views.sql (DuckDB)
        │
        ├──► analysis/shop_wpa.py             (Shop, Augment & NPC WPA)
        ├──► analysis/blessing_wpa.py         (Cog-Board 1–80 Upgrade DP)
        ├──► analysis/shop_simulator.py       (CLI Buy/Reroll/Pin Advisor)
        └──► analysis/export_dashboard_data.py
                     │
                     ▼
             analysis/build_dashboard.py ──► output/dashboard.html
```

## Project Layout

```text
├── .github/workflows/ci.yml       # Python tests + Java 21 MomParser build CI
├── analysis/
│   ├── dashboard/                 # Extracted HTML/CSS/JS dashboard frontend assets
│   │   ├── app.js                 # Async gzip loader, Page 1 Overview & Page 2 Hero Explorer
│   │   ├── items.js               # Page 5 Items & Antiques catalog & crafting tree UI
│   │   ├── simulator.js           # Page 3 Shop Decision Simulator (unified with Python engine)
│   │   ├── template.html          # 5-page responsive HTML layout
│   │   ├── theme.css              # Dark/light CSS custom properties
│   │   └── upgrades.js            # Page 4 1–80 Upgrade Planner & bootstrapper
│   ├── blessing_wpa.py            # Cog-board blessing WPA, grouped CV, stress tests & 1–80 DP
│   ├── build_dashboard.py         # Packs & gzip-compresses frontend + data into dashboard.html
│   ├── build_lookups.py           # Parses & validates Valve KV1/KV3 VPK files into data/
│   ├── export_dashboard_data.py   # Chunked low-RAM multi-difficulty analytics JSON exporter
│   ├── fetch_icons.py             # Downloads & packs WebP icon atlas (data/icon_atlas.json)
│   ├── fetch_vpk_data.py          # Downloads official Valve Dark Carnival VPK/VData files
│   ├── item_catalog.py            # Complete VPK item costs, stats, recipes & Antique build trees
│   ├── shop_simulator.py          # Valve-weighted Monte Carlo shop simulator & replay backtester
│   ├── shop_wpa.py                # DuckDB-streamed Shop, Augment, NPC & Meta WPA CLI
│   └── wpa_core.py                # Shared OOF baseline, affordability, clustered SE & DL-EB core
├── data/                          # Prebuilt MoM & Dota 2 lookup tables (items, modifiers, rules, blessings)
├── parser/
│   ├── gradlew                    # Bundled Gradle 8.14 wrapper (no manual Gradle install needed)
│   ├── build.gradle
│   ├── settings.gradle
│   └── src/main/java/MomParser.java
├── pipeline/
│   ├── daily_collector.py         # Daily quota-maximizing OpenDota + Valve CDN collector
│   ├── explore.sql                # Sample DuckDB verification & exploratory queries
│   ├── opendota_common.py         # Shared OpenDota pacing, replay URL & codec utilities
│   ├── redownload.py              # Bulk replay URL resolver & Valve CDN redownloader
│   └── run_batch.py               # Multi-threaded MomParser -> immutable Parquet batch runner
├── tests/
│   ├── test_data_integrity.py     # Parser failure-isolation & SQL/WPA data-integrity tests
│   └── test_models_and_simulator.py # Statistical, OOF calibration, EB, blessing & simulator tests
├── requirements.txt
└── LICENSE
```

## Prerequisites

- **Python 3.10+**
- **Java 21 (JDK 21)** (uses the bundled Gradle wrapper `./parser/gradlew` — no manual Gradle install required)
- Optional: **DuckDB CLI** (if running `pipeline/explore.sql` interactively; Python scripts use the `duckdb` Python package directly)
- Optional: `OPENDOTA_API_KEY` environment variable for higher OpenDota rate limits (free tier supports 3,000 credits/day, 60 calls/min)

## Setup

1. **Install Python dependencies**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

2. **Build the Java replay parser**

```bash
./parser/gradlew -p parser installDist --no-daemon
```

This creates `parser/build/install/mom-parser/bin/mom-parser`.

3. **Fetch Valve Dark Carnival VPK data (optional for core WPA/tests, required for full dashboard icons & crafting tooltips)**

Prebuilt lookup tables (`data/mom_items.json`, `data/mom_modifiers.json`, `data/mom_shop_rules.json`, `data/mom_blessings.json`) are already included in `data/`, so `shop_wpa.py`, `blessing_wpa.py`, `shop_simulator.py`, and the automated test suite run out of the box on a fresh clone. To fetch raw Valve VPK/VData files for `item_catalog.py`, `export_dashboard_data.py`, and `fetch_icons.py` (with automatic pinned-commit SHA fallback if Valve retires seasonal files):

```bash
python3 analysis/fetch_vpk_data.py
```

To regenerate the lookup tables in `data/` after a Dota 2 patch:

```bash
python3 analysis/build_lookups.py
```

## Usage

### 1. Collect & Parse Replays

Run a quick 10-match smoke test into `output/`:

```bash
python3 pipeline/daily_collector.py --target 10 --batch-size 10
```

Run a full daily collection (automatically maximizes your daily OpenDota quota and commits immutable Parquet batches):

```bash
python3 pipeline/daily_collector.py
# With a paid OpenDota key:
OPENDOTA_API_KEY="your_key" python3 pipeline/daily_collector.py
```

Check dataset progress, quota, and storage without making API calls:

```bash
python3 pipeline/daily_collector.py --stats-only
```

### 2. Parse Local Replays or Redownload Historical Matches

Parse an existing directory of `.dem` or `.dem.bz2` files into Parquet batches:

```bash
python3 pipeline/run_batch.py --replays-dir /path/to/replays --data-dir output --batch-size 500
```

Resolve & redownload previously seen match IDs (e.g., to re-parse after updating `MomParser`):

```bash
python3 pipeline/redownload.py --data-dir output
```

### 3. Query the Dataset with DuckDB

`run_batch.py` automatically writes `output/views.sql` registering views across all `output/parquet/batch_*` directories:

```bash
duckdb -init output/views.sql < pipeline/explore.sql
```

### 4. Run WPA & Upgrade Optimization

```bash
python3 analysis/shop_wpa.py --data-dir output
python3 analysis/blessing_wpa.py --data-dir output
```

CSV and Parquet outputs are written to `output/wpa/`.

### 5. Run the Shop Decision Simulator

Evaluate a manual shop state:

```bash
python3 analysis/shop_simulator.py \
  --hero legion_commander --round 6 --gold 3400 --reroll-cost 150 \
  --offers black_king_bar,mjollnir,assault --lto pipe
```

Or audit a real shop visit from your Parquet dataset, run an offline held-out backtest, or launch interactive mode:

```bash
python3 analysis/shop_simulator.py --from-replay <match_id> --slot 0 --round 6
python3 analysis/shop_simulator.py --backtest --backtest-samples 1000
python3 analysis/shop_simulator.py --interactive
```

### 6. Build the Interactive HTML Dashboard

```bash
python3 analysis/export_dashboard_data.py --data-dir output --out output/dashboard_data.json
python3 analysis/fetch_icons.py
python3 analysis/build_dashboard.py --data-json output/dashboard_data.json --out-html output/dashboard.html
```

Open `output/dashboard.html` in any browser. Pass `--split-slices-dir docs/slices` to `build_dashboard.py` to emit a lightweight (~2.3 MB) `index.html` with lazy-loaded per-slice JSONs for static web hosting (like GitHub Pages), or `--build-num <patch>` to `export_dashboard_data.py` to isolate a single Valve balance patch.

### 7. Run Automated Tests

```bash
python3 -m unittest discover -s tests -v
```

## Methodology & Sampling Bias Notes

- **OpenDota `/parsedMatches` Sampling Bias:** `pipeline/daily_collector.py` ingests replays discovered via OpenDota's `/parsedMatches` feed (replays explicitly requested for parsing). Compared to the general unparsed Dota 2 population, this sample systematically over-represents engaged players, 4-stacks, high-difficulty clears, and wins (for example, Difficulty 5 represents ~58% of collected matches and high endless ascensions exhibit >50% win rates). All dashboard win rates, hero pick rates, and difficulty distributions reflect this OpenDota-parsed population.
- **Confounder & Positivity Controls:** Stage-1 win-probability residuals are strictly out-of-fold (match-grouped 5-fold cross-fitting), shop WPA restricts by default to offers affordable after exact owned-component credit (`remaining_cost <= offer_gold_start`) with overlap-weighted propensity adjustment, augment WPA subtracts carrying-item WPA confounding, and all standard errors are match-clustered sandwich SEs shrunk via data-driven DerSimonian-Laird Empirical Bayes.
- **Blessing Causal Stress Tests:** `analysis/blessing_wpa.py` evaluates out-of-sample generalization via account/party connected-component grouped CV (eliminating repeat-player leakage) and runs within-player respec fixed-effects diagnostics (`blessing_wpa_summary.json`) to separate true negative capstones from player-skill selection bias.

## Parquet Fact Schema

Each batch under `output/parquet/batch_XXXX/` contains sorted, Zstd-compressed Parquet tables:

| Table | Granularity | Contents |
| --- | --- | --- |
| `matches` | 1 row / match | Outcome, difficulty, random seed, max round, final room, patch build, duration |
| `players` | 4 rows / match | Hero, facet, event level/XP, guild, Cog-board upgrades JSON, souvenirs |
| `rounds` | 1 row / round | Encounter/room name, act, stars, elites, optional objectives, duration |
| `player_round_states` | 4 rows / round | Pre/post-shop gold & net worth, rerolls, combat stats, abilities, inventory + augments |
| `shop_offers` | 1 row / offered slot | Cards, components, LTOs, scrolls, recipes, discounts, affixes, bought/locked flags |
| `purchases` | 1 row / combat-log buy | Item purchase events with tick timestamps |
| `event_npc_offers` | 1 row / NPC option | DoorPrize souvenir drafts & Funhouse NPC choices, costs, rewards, pick status |
| `hero_positions` | 3s combat snapshots | `(x, y)` coordinates and alive status for heroes, bosses, and Roshan |
| `combat_events` | 1 row / combat event | Damage, heals, deaths, gold, ability/item casts, and selective CC/debuffs |
| `round_damage_profiles` | Layer-2 aggregate | 30s-bucketed damage totals, quantiles, and hit-size buckets by room & ability |
| `opendota_players` | Optional confounder table | Party ID/size, rank tier, region, and patch metadata from OpenDota |

## Acknowledgements & Disclaimer

- Replay parsing powered by [skadistats/clarity](https://github.com/skadistats/clarity).
- Match discovery and confounder metadata via the [OpenDota API](https://docs.opendota.com/).
- Official Dark Carnival VPK/VData definitions fetched from [SteamTracking/GameTracking-Dota2](https://github.com/SteamTracking/GameTracking-Dota2) and icons from [Midway of Madness Wiki](https://midway-of-madness-wiki.pages.dev/) / Valve CDN.
- Dota 2 and Midway of Madness are trademarks of Valve Corporation. This project is an independent, non-commercial analytics tool and is not affiliated with or endorsed by Valve.
