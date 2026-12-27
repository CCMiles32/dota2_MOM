"""Batched ingestion pipeline: replays -> multi-threaded MomParser -> immutable Parquet batches.

Features:
  - Parses replays in configurable chunks (default 500/batch) using a single multi-threaded JVM.
  - Streams compressed .dem.bz2 directly in memory (zero 40 MB .dem disk writes).
  - Runs DuckDB purely in-memory (:memory:) with TEMP_DIRECTORY on the target scratch root
    so no persistent .duckdb file is left open for writing (safe on external exFAT drives too).
  - Writes sorted, Zstd-compressed immutable Parquet batches (parquet/batch_0001/*.parquet)
    atomically via temp dir -> rename, plus a Layer-2 pre-aggregated round_damage_profiles.parquet
    for sub-second queries even at 100k-1M matches.
  - Generates a read-only views.sql so DuckDB can query all batches seamlessly via globbing.

Examples:
  # Local test on sample replays:
  python3 pipeline/run_batch.py --replays-dir replays --data-dir output

  # Production run targeting an external drive (deletes parsed .dem.bz2 after commit):
  python3 pipeline/run_batch.py \\
      --replays-dir /path/to/midway_of_madness/replays \\
      --data-dir /path/to/midway_of_madness \\
      --batch-size 500 --threads 10 --delete-replays
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PARSER_BIN = REPO_ROOT / "parser" / "build" / "install" / "mom-parser" / "bin" / "mom-parser"
DEFAULT_ITEM_IDS = REPO_ROOT / "data" / "item_ids.json"

TABLE_ORDER_BYS: list[tuple[str, str]] = [
    ("matches", "match_id"),
    ("players", "match_id, slot"),
    ("rounds", "match_id, round_number"),
    ("player_round_states", "match_id, round_number, slot"),
    ("shop_offers", "match_id, round_number, slot, roll_number, card_slot, component_index"),
    ("purchases", "match_id, round_number, tick"),
    ("event_npc_offers", "match_id, round_number, slot, npc_handle, option_index"),
    ("hero_positions", "match_id, round_number, tick, slot"),
    ("combat_events", "match_id, round_number, tick"),
]


REPLAY_SUFFIX_RE = re.compile(r"(?i)\.dem(\.bz2|\.zst|\.gz)?$")


def is_replay_name(name: str) -> bool:
    if name.startswith("."):
        return False
    low = name.lower()
    return (
        low.endswith(".dem")
        or low.endswith(".dem.bz2")
        or low.endswith(".dem.zst")
        or low.endswith(".dem.gz")
    )


def is_replay_file(p: Path) -> bool:
    return p.is_file() and is_replay_name(p.name)


def parse_match_id_from_name(name: str) -> int | None:
    """Match MomParser.parseMatchId(): strip .dem(.bz2|.zst|.gz), take prefix before '_'."""
    stem = REPLAY_SUFFIX_RE.sub("", name)
    if "_" in stem:
        stem = stem.split("_", 1)[0]
    try:
        mid = int(stem)
        return mid if mid > 0 else None
    except ValueError:
        return None


def fmt_eta(seconds: float) -> str:
    total = int(round(max(0.0, seconds)))
    if total < 60:
        return f"{total}s"
    mins, secs = divmod(total, 60)
    if mins < 60:
        return f"{mins}m{secs:02d}s"
    hours, mins = divmod(mins, 60)
    return f"{hours}h{mins:02d}m"


def find_next_batch_number(parquet_root: Path) -> int:
    parquet_root.mkdir(parents=True, exist_ok=True)
    max_num = 0
    for child in parquet_root.iterdir():
        if child.is_dir():
            m = re.fullmatch(r"batch_(\d+)", child.name)
            if m:
                max_num = max(max_num, int(m.group(1)))
    return max_num + 1


def sql_escape(path: Path) -> str:
    return str(path.resolve()).replace("'", "''")


def load_existing_match_ids(parquet_root: Path) -> set[int]:
    """Read all distinct match_ids already committed under parquet/batch_*/matches.parquet."""
    batches = sorted(parquet_root.glob("batch_*/matches.parquet"))
    if not batches:
        return set()
    glob_esc = sql_escape(parquet_root / "batch_*" / "matches.parquet")
    sql = (
        f"SELECT DISTINCT match_id FROM read_parquet('{glob_esc}', union_by_name=true) "
        f"WHERE match_id IS NOT NULL;"
    )
    try:
        import duckdb  # type: ignore[import-not-found]
        con = duckdb.connect(":memory:")
        rows = con.execute(sql).fetchall()
        con.close()
        return {int(r[0]) for r in rows if r and r[0] is not None}
    except ImportError:
        pass
    base = resolve_cmd("duckdb", "duckdb", ["--version"])
    cmd = base + ["-light-mode", "-noheader", "-csv", ":memory:", "-c", sql]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Failed loading existing match_ids via DuckDB:\n{proc.stderr.strip()}")
    return {int(line.strip()) for line in proc.stdout.splitlines() if line.strip().isdigit()}


def stage_opendota_parquet(
    ndjson_paths: list[Path],
    dst_parquet: Path,
    duckdb_tmp_dir: Path,
    memory_limit: str,
    duckdb_threads: int,
) -> Path | None:
    """Merge and deduplicate one or more opendota_players.ndjson files once into a local Parquet file."""
    valid = [p for p in ndjson_paths if p.exists() and p.stat().st_size > 0]
    if not valid:
        return None
    src_list = ", ".join(f"'{sql_escape(p)}'" for p in valid)
    sql = (
        f"SET memory_limit = '{memory_limit}';\n"
        f"SET threads = {duckdb_threads};\n"
        f"SET temp_directory = '{sql_escape(duckdb_tmp_dir)}';\n"
        f"SET preserve_insertion_order = false;\n"
        f"COPY (\n"
        f"    SELECT *\n"
        f"    FROM read_json_auto([{src_list}], union_by_name=true)\n"
        f"    QUALIFY row_number() OVER (PARTITION BY match_id, slot ORDER BY start_time DESC) = 1\n"
        f"    ORDER BY match_id, slot\n"
        f") TO '{sql_escape(dst_parquet)}' (FORMAT PARQUET, COMPRESSION ZSTD);\n"
    )
    run_duckdb_sql(sql)
    return dst_parquet


def build_batch_conversion_sql(
    ndjson_dir: Path,
    tmp_parquet_dir: Path,
    duckdb_tmp_dir: Path,
    memory_limit: str,
    duckdb_threads: int,
    opendota_source: Path | None,
) -> str:
    lines: list[str] = [
        f"SET memory_limit = '{memory_limit}';",
        f"SET threads = {duckdb_threads};",
        f"SET temp_directory = '{sql_escape(duckdb_tmp_dir)}';",
        "SET preserve_insertion_order = false;",
    ]

    for tbl, order_by in TABLE_ORDER_BYS:
        src = ndjson_dir / f"{tbl}.ndjson"
        dst = tmp_parquet_dir / f"{tbl}.parquet"
        if not src.exists() or src.stat().st_size == 0:
            continue
        lines.append(
            f"COPY (SELECT * FROM read_json_auto('{sql_escape(src)}', maximum_object_size=67108864) "
            f"ORDER BY {order_by}) TO '{sql_escape(dst)}' (FORMAT PARQUET, COMPRESSION ZSTD);"
        )

    # Layer-2 pre-aggregated damage profile table (reads just-written combat_events.parquet — single JSON pass!)
    combat_src = ndjson_dir / "combat_events.ndjson"
    combat_pq = tmp_parquet_dir / "combat_events.parquet"
    dmg_dst = tmp_parquet_dir / "round_damage_profiles.parquet"
    if combat_src.exists() and combat_src.stat().st_size > 0:
        lines.append(
            f"""
COPY (
    SELECT
        match_id,
        round_number,
        encounter_id,
        room_name,
        game_state,
        (floor(time_in_round_sec / 30) * 30)::INT AS sec_bucket_30s,
        attacker_is_hero,
        target_is_hero,
        attacker,
        inflictor,
        damage_type,
        damage_category,
        count(*)::BIGINT AS hits,
        sum(value)::BIGINT AS total_dmg,
        round(avg(value), 2) AS mean_hit,
        quantile_cont(value, 0.50)::INT AS p50_hit,
        quantile_cont(value, 0.90)::INT AS p90_hit,
        quantile_cont(value, 0.95)::INT AS p95_hit,
        max(value)::INT AS max_hit,
        sum(CASE WHEN value < 50 THEN 1 ELSE 0 END)::BIGINT AS hits_lt50,
        sum(CASE WHEN value >= 50 AND value < 250 THEN 1 ELSE 0 END)::BIGINT AS hits_50_250,
        sum(CASE WHEN value >= 250 AND value < 750 THEN 1 ELSE 0 END)::BIGINT AS hits_250_750,
        sum(CASE WHEN value >= 750 THEN 1 ELSE 0 END)::BIGINT AS hits_ge750
    FROM read_parquet('{sql_escape(combat_pq)}')
    WHERE event_type = 'damage'
    GROUP BY ALL
    ORDER BY match_id, round_number, game_state, sec_bucket_30s, total_dmg DESC
) TO '{sql_escape(dmg_dst)}' (FORMAT PARQUET, COMPRESSION ZSTD);
""".strip()
        )

    # Optional OpenDota match/player confounder metadata (party_id, party_size, rank_tier)
    if opendota_source and opendota_source.exists() and opendota_source.stat().st_size > 0:
        matches_pq = tmp_parquet_dir / "matches.parquet"
        od_dst = tmp_parquet_dir / "opendota_players.parquet"
        od_reader = (
            f"read_parquet('{sql_escape(opendota_source)}')"
            if opendota_source.suffix.lower() == ".parquet"
            else f"read_json_auto('{sql_escape(opendota_source)}')"
        )
        lines.append(
            f"""
COPY (
    WITH batch_ids AS (
        SELECT DISTINCT match_id FROM read_parquet('{sql_escape(matches_pq)}')
    )
    SELECT od.*
    FROM {od_reader} od
    INNER JOIN batch_ids b USING (match_id)
    QUALIFY row_number() OVER (PARTITION BY od.match_id, od.slot ORDER BY od.start_time DESC) = 1
    ORDER BY od.match_id, od.slot
) TO '{sql_escape(od_dst)}' (FORMAT PARQUET, COMPRESSION ZSTD);
""".strip()
        )

    return "\n\n".join(lines) + "\n"


def write_readonly_views_sql(data_dir: Path) -> Path:
    """Create a DuckDB read-only views script that globs across all immutable Parquet batches."""
    parquet_root = data_dir / "parquet"
    views_path = data_dir / "views.sql"
    all_tables = [t for t, _ in TABLE_ORDER_BYS] + ["round_damage_profiles"]

    # Include opendota_players only if at least one batch has it
    if list(parquet_root.glob("batch_*/opendota_players.parquet")):
        all_tables.append("opendota_players")

    lines = [
        "-- Auto-generated read-only views across all immutable Parquet batches.",
        f"-- Usage: duckdb -init '{sql_escape(views_path)}'",
        "SET memory_limit = '16GB';",
        "",
    ]
    for tbl in all_tables:
        glob_path = parquet_root / "batch_*" / f"{tbl}.parquet"
        lines.append(
            f"CREATE OR REPLACE VIEW {tbl} AS "
            f"SELECT * FROM read_parquet('{sql_escape(glob_path)}', union_by_name=true);"
        )
    # Register static MoM ID/cost/modifier lookup tables if built
    for lookup_tbl in ("mom_items", "mom_modifiers"):
        lp = REPO_ROOT / "data" / f"{lookup_tbl}.parquet"
        if lp.exists():
            lines.append(
                f"CREATE OR REPLACE VIEW {lookup_tbl} AS "
                f"SELECT * FROM read_parquet('{sql_escape(lp)}');"
            )
    views_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return views_path


def has_working_binary(binary: str, test_args: list[str]) -> bool:
    if not shutil.which(binary):
        return False
    try:
        proc = subprocess.run(
            [binary] + test_args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return proc.returncode == 0
    except OSError:
        return False


def resolve_cmd(binary: str, nix_pkg: str, test_args: list[str] | None = None) -> list[str]:
    if has_working_binary(binary, test_args or ["--version"]):
        return [binary]
    if shutil.which("nix"):
        return ["nix", "shell", f"nixpkgs#{nix_pkg}", "-c", binary]
    raise RuntimeError(f"Required binary '{binary}' was not found on PATH. Please install {binary} and retry.")


def run_duckdb_sql(sql: str) -> None:
    try:
        import duckdb  # type: ignore[import-not-found]
        con = duckdb.connect(":memory:")
        con.execute(sql)
        con.close()
        return
    except ImportError:
        pass
    base = resolve_cmd("duckdb", "duckdb", ["--version"])
    cmd = base + ["-light-mode", ":memory:"]
    proc = subprocess.run(cmd, input=sql, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"DuckDB exited with status {proc.returncode}")


def run_mom_parser(
    parser_bin: Path,
    file_list: Path,
    ndjson_out: Path,
    threads: int,
    item_ids: Path,
    jvm_xmx: str,
    failed_out: Path | None = None,
) -> set[Path]:
    env = os.environ.copy()
    env["MOM_PARSER_OPTS"] = f"-Xmx{jvm_xmx}"

    parser_args = [
        str(parser_bin),
        "--file-list", str(file_list),
        "--threads", str(threads),
        "--item-ids", str(item_ids),
    ]
    if failed_out is not None:
        parser_args.extend(["--failed-out", str(failed_out)])
    parser_args.extend([str(file_list.parent), str(ndjson_out)])

    if has_working_binary("java", ["-version"]):
        cmd = parser_args
    elif shutil.which("nix"):
        cmd = ["nix", "shell", "nixpkgs#jdk21", "-c"] + parser_args
    else:
        raise RuntimeError("Java 21+ is required to run MomParser. Install JDK 21 and ensure `java` is on PATH.")

    proc = subprocess.run(cmd, env=env, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"MomParser exited with status {proc.returncode}")

    failed_paths: set[Path] = set()
    if failed_out is not None and failed_out.exists():
        for line in failed_out.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s:
                failed_paths.add(Path(s).resolve())
    return failed_paths


def dir_size_mb(path: Path) -> float:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file()) / (1024 * 1024)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run multi-threaded MomParser and write crash-safe batched Parquet files."
    )
    parser.add_argument(
        "--replays-dir",
        type=Path,
        action="append",
        default=None,
        help="Directory containing .dem or .dem.bz2 replays (repeatable; default: replays/).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("output"),
        help="Root output directory for parquet/batches, scratch/, and views.sql (default: output/).",
    )
    parser.add_argument(
        "--scratch-dir",
        type=Path,
        default=None,
        help="Directory for temporary NDJSON and DuckDB spill files (default: <data-dir>/scratch).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="Max replays per immutable Parquet batch (default: 500).",
    )
    parser.add_argument(
        "--max-replays",
        type=int,
        default=0,
        help="Optional cap on total new replays to process in this run (0 = all; useful for smoke tests).",
    )
    parser.add_argument(
        "--threads",
        type=int,
        default=min(10, max(1, (os.cpu_count() or 4) - 2)),
        help="Java worker threads for MomParser (default: min(10, cores-2)).",
    )
    parser.add_argument(
        "--jvm-xmx",
        type=str,
        default="6g",
        help="Max JVM heap size for MomParser (default: 6g).",
    )
    parser.add_argument(
        "--duckdb-memory",
        type=str,
        default="16GB",
        help="DuckDB memory_limit during Parquet conversion (default: 16GB).",
    )
    parser.add_argument(
        "--parser-bin",
        type=Path,
        default=DEFAULT_PARSER_BIN,
        help=f"Path to mom-parser binary (default: {DEFAULT_PARSER_BIN}).",
    )
    parser.add_argument(
        "--item-ids",
        type=Path,
        default=DEFAULT_ITEM_IDS,
        help=f"Path to item_ids.json (default: {DEFAULT_ITEM_IDS}).",
    )
    parser.add_argument(
        "--opendota-ndjson",
        type=Path,
        action="append",
        default=None,
        help="Optional path(s) to opendota_players.ndjson (repeatable; auto-detected in each --replays-dir if omitted).",
    )
    parser.add_argument(
        "--skip-existing",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Skip replays whose match_id is already committed in parquet/batch_*/matches.parquet (default: enabled).",
    )
    parser.add_argument(
        "--keep-ndjson",
        action="store_true",
        help="Keep intermediate NDJSON files in scratch/ instead of cleaning them after Parquet export.",
    )
    parser.add_argument(
        "--delete-replays",
        action="store_true",
        help="Delete raw replay files in each batch ONLY AFTER its Parquet batch commits atomically.",
    )
    parser.add_argument(
        "--reset-batches",
        action="store_true",
        help="Remove existing parquet/batch_* directories before starting (useful for clean rebuilds).",
    )
    args = parser.parse_args()

    replays_dirs: list[Path] = args.replays_dir if args.replays_dir else [Path("replays")]
    for rd in replays_dirs:
        if not rd.exists():
            raise SystemExit(f"Replays directory not found: {rd}")

    if not args.parser_bin.exists():
        raise SystemExit(
            f"mom-parser binary not found at {args.parser_bin}.\n"
            "Build it first: gradle -p parser installDist --no-daemon"
        )

    scratch_root = args.scratch_dir.expanduser() if args.scratch_dir is not None else (args.data_dir / "scratch")
    duckdb_tmp = scratch_root / "duckdb_tmp"
    scratch_root.mkdir(parents=True, exist_ok=True)

    # Refuse to start if disk is critically full (<500 MB free), since NDJSON scratch will fail
    args.data_dir.mkdir(parents=True, exist_ok=True)
    parquet_root = args.data_dir / "parquet"
    parquet_root.mkdir(parents=True, exist_ok=True)
    free_data_mb = shutil.disk_usage(parquet_root.resolve()).free / (1024 * 1024)
    free_scratch_mb = shutil.disk_usage(scratch_root.resolve()).free / (1024 * 1024)
    free_mb = min(free_data_mb, free_scratch_mb)
    if free_mb < 500:
        raise SystemExit(
            f"Only {free_mb:.0f} MB free on {parquet_root.resolve()} / {scratch_root.resolve()}. "
            "Free at least 1-2 GB (or target an external drive with --data-dir) so NDJSON scratch fits."
        )

    if args.reset_batches and parquet_root.exists():
        for child in parquet_root.iterdir():
            if child.is_dir() and (child.name.startswith("batch_") or child.name.startswith(".tmp_batch_")):
                shutil.rmtree(child)

    # Clean any orphaned .tmp_batch_* from a previous interrupted run
    for child in parquet_root.iterdir():
        if child.is_dir() and child.name.startswith(".tmp_batch_"):
            shutil.rmtree(child)

    duckdb_tmp.mkdir(parents=True, exist_ok=True)

    existing_ids: set[int] = set()
    if args.skip_existing and not args.reset_batches:
        existing_ids = load_existing_match_ids(parquet_root)

    # Fast os.scandir discovery across all --replays-dir paths with match_id deduplication
    total_scanned = 0
    skipped_existing = 0
    skipped_dup_input = 0
    seen_input_ids: set[int] = set()
    discovered: list[tuple[str, Path]] = []
    for rd in replays_dirs:
        with os.scandir(rd) as it:
            for entry in it:
                if not is_replay_name(entry.name) or not entry.is_file():
                    continue
                total_scanned += 1
                mid = parse_match_id_from_name(entry.name)
                if mid is not None:
                    if mid in existing_ids:
                        skipped_existing += 1
                        continue
                    if mid in seen_input_ids:
                        skipped_dup_input += 1
                        continue
                    seen_input_ids.add(mid)
                discovered.append((entry.name, Path(entry.path)))

    discovered.sort(key=lambda item: item[0])
    replays = [item[1] for item in discovered]

    if args.skip_existing and existing_ids:
        print(
            f"Dedup check: scanned={total_scanned}, already_committed={len(existing_ids)}, "
            f"skipped_existing={skipped_existing}, skipped_dup_input={skipped_dup_input}, "
            f"new_remaining={len(replays)}",
            flush=True,
        )

    if not replays:
        if skipped_existing > 0:
            print("All discovered replays are already committed in Parquet — nothing to do!", flush=True)
            write_readonly_views_sql(args.data_dir)
            shutil.rmtree(duckdb_tmp, ignore_errors=True)
            return
        raise SystemExit(f"No replay files found in {[str(d) for d in replays_dirs]}")

    if args.max_replays > 0 and len(replays) > args.max_replays:
        print(f"Capping run to --max-replays {args.max_replays} (out of {len(replays)} new replays).", flush=True)
        replays = replays[: args.max_replays]

    # Collect OpenDota metadata NDJSONs and pre-stage once into a local Parquet file in scratch_root
    od_ndjsons: list[Path] = []
    if args.opendota_ndjson:
        od_ndjsons.extend(args.opendota_ndjson)
    else:
        for rd in replays_dirs:
            cand = rd / "opendota_players.ndjson"
            if cand.exists() and cand.stat().st_size > 0:
                od_ndjsons.append(cand)

    od_staged_parquet: Path | None = None
    if od_ndjsons:
        t_od = time.perf_counter()
        od_staged_parquet = stage_opendota_parquet(
            ndjson_paths=od_ndjsons,
            dst_parquet=scratch_root / "opendota_all.parquet",
            duckdb_tmp_dir=duckdb_tmp,
            memory_limit=args.duckdb_memory,
            duckdb_threads=max(4, args.threads),
        )
        if od_staged_parquet is not None:
            print(
                f"Pre-staged {len(od_ndjsons)} OpenDota NDJSON file(s) -> {od_staged_parquet} "
                f"({od_staged_parquet.stat().st_size / (1024 * 1024):.1f} MB) in {time.perf_counter() - t_od:.2f}s",
                flush=True,
            )

    next_batch = find_next_batch_number(parquet_root)
    total_batches = (len(replays) + args.batch_size - 1) // args.batch_size
    print(
        f"Processing {len(replays)} replay(s) in {total_batches} batch(es) "
        f"(batch_size={args.batch_size}, threads={args.threads}, scratch={scratch_root}) -> {parquet_root.resolve()}",
        flush=True,
    )

    t_all = time.perf_counter()
    batches_committed = 0
    replays_done = 0
    try:
        for b_idx in range(total_batches):
            chunk = replays[b_idx * args.batch_size : (b_idx + 1) * args.batch_size]
            batch_name = f"batch_{next_batch + b_idx:04d}"
            ndjson_dir = scratch_root / f"ndjson_{batch_name}"
            tmp_parquet_dir = parquet_root / f".tmp_{batch_name}"
            final_parquet_dir = parquet_root / batch_name
            file_list = scratch_root / f"files_{batch_name}.txt"
            failed_out = scratch_root / f"failed_{batch_name}.txt"

            shutil.rmtree(ndjson_dir, ignore_errors=True)
            shutil.rmtree(tmp_parquet_dir, ignore_errors=True)
            failed_out.unlink(missing_ok=True)
            ndjson_dir.mkdir(parents=True, exist_ok=True)
            tmp_parquet_dir.mkdir(parents=True, exist_ok=True)
            file_list.write_text("\n".join(str(p.resolve()) for p in chunk) + "\n", encoding="utf-8")

            print(f"\n=== [{b_idx + 1}/{total_batches}] {batch_name} ({len(chunk)} replays) ===", flush=True)
            t0 = time.perf_counter()

            failed_paths: set[Path] = set()
            try:
                # 1. Multi-threaded Clarity parse -> NDJSON in scratch/
                failed_paths = run_mom_parser(
                    args.parser_bin,
                    file_list,
                    ndjson_dir,
                    args.threads,
                    args.item_ids,
                    args.jvm_xmx,
                    failed_out=failed_out,
                )
                t_parse = time.perf_counter() - t0

                # 2. In-memory DuckDB -> sorted Zstd Parquet in .tmp_batch_XXXX/
                t1 = time.perf_counter()
                sql = build_batch_conversion_sql(
                    ndjson_dir=ndjson_dir,
                    tmp_parquet_dir=tmp_parquet_dir,
                    duckdb_tmp_dir=duckdb_tmp,
                    memory_limit=args.duckdb_memory,
                    duckdb_threads=max(4, args.threads),
                    opendota_source=od_staged_parquet,
                )
                run_duckdb_sql(sql)
                t_pq = time.perf_counter() - t1

                # 3. Atomic commit: rename .tmp_batch_XXXX -> batch_XXXX
                tmp_parquet_dir.rename(final_parquet_dir)
                batches_committed += 1
            except BaseException:
                # Never strand multi-GB partial NDJSON/temp files on a full disk (raw replays stay untouched)
                file_list.unlink(missing_ok=True)
                failed_out.unlink(missing_ok=True)
                shutil.rmtree(ndjson_dir, ignore_errors=True)
                shutil.rmtree(tmp_parquet_dir, ignore_errors=True)
                shutil.rmtree(duckdb_tmp, ignore_errors=True)
                if batches_committed > 0:
                    write_readonly_views_sql(args.data_dir)
                raise

            if failed_paths:
                failed_log = args.data_dir / "failed_replays.log"
                with failed_log.open("a", encoding="utf-8") as fl:
                    for fp in sorted(failed_paths):
                        fl.write(f"{batch_name}\t{fp}\n")
                print(
                    f"Warning: {len(failed_paths)} replay(s) failed in {batch_name}; "
                    f"preserved on disk and logged to {failed_log}",
                    flush=True,
                )

            pq_mb = dir_size_mb(final_parquet_dir)
            replays_done += len(chunk)
            elapsed_all = time.perf_counter() - t_all
            rate = replays_done / max(0.001, elapsed_all)
            eta_s = (len(replays) - replays_done) / max(0.001, rate)
            print(
                f"Committed {final_parquet_dir} ({pq_mb:.2f} MB) | "
                f"parse={t_parse:.2f}s, parquet={t_pq:.2f}s, total={t_parse + t_pq:.2f}s | "
                f"progress={replays_done}/{len(replays)} ({100.0 * replays_done / len(replays):.1f}%) "
                f"rate={rate:.2f}/s ETA={fmt_eta(eta_s)}",
                flush=True,
            )

            # 4. Clean temporary NDJSON scratch (and optionally raw replays that succeeded)
            file_list.unlink(missing_ok=True)
            failed_out.unlink(missing_ok=True)
            if not args.keep_ndjson:
                shutil.rmtree(ndjson_dir, ignore_errors=True)
            if args.delete_replays:
                deleted = 0
                preserved = 0
                for rp in chunk:
                    if rp.resolve() in failed_paths:
                        preserved += 1
                        continue
                    rp.unlink(missing_ok=True)
                    deleted += 1
                msg = f"Deleted {deleted} processed replay file(s)"
                if preserved:
                    msg += f" (preserved {preserved} failed replay file(s))"
                print(msg, flush=True)
    finally:
        if od_staged_parquet is not None:
            od_staged_parquet.unlink(missing_ok=True)
        shutil.rmtree(duckdb_tmp, ignore_errors=True)

    views_path = write_readonly_views_sql(args.data_dir)
    elapsed = time.perf_counter() - t_all
    print(f"\nAll done in {elapsed:.2f}s! Read-only DuckDB views written to: {views_path}", flush=True)
    print(f"Query command: duckdb -init '{views_path}'", flush=True)


if __name__ == "__main__":
    main()
