"""Bulk replay URL resolver and concurrent Valve CDN redownloader.

Resolves and caches Valve replay CDN links (`cluster` + `replay_salt` -> `replay_url`)
into `<data-dir>/replay_urls.ndjson`, then concurrently downloads `.dem.bz2` archives
from Valve's CDN (handling 404/410 expired replays cleanly in a status log).

Resolution strategies (`--resolver`):
  - auto (default): Uses cached `<data-dir>/replay_urls.ndjson` first, then batch-queries
    OpenDota `GET /api/explorer` (`matches` table, ~200 IDs per 10-credit call), falls
    back to OpenDota `GET /api/replays?match_id=...` batches for any misses, and only
    falls back to per-match `GET /api/matches/{id}` if `--fallback-matches` is set (or
    if `/api/replays` errors out).
  - explorer: OpenDota Explorer SQL chunks only.
  - replays: OpenDota `GET /api/replays` multi-ID batches only.
  - matches: Per-match `GET /api/matches/{id}` only.

Examples:
  # 1. Resolve and cache links for all IDs in output/seen_matches.txt (no downloads yet):
  python3 pipeline/redownload.py --resolve-only

  # 2. Resolve + concurrently redownload all live replays into output/redownloaded_replays/:
  python3 pipeline/redownload.py

  # 3. Redownload only from already-cached output/replay_urls.ndjson (0 OpenDota API calls):
  python3 pipeline/redownload.py --download-only

  # 4. Smoke test on the 10 newest matches:
  python3 pipeline/redownload.py --limit 10

  # 5. Redownload + rolling re-parse into a new Parquet dir (deleting replays after each batch):
  python3 pipeline/redownload.py --parse-batches --parse-data-dir output_v2 --delete-after-parse
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Sequence

import requests

from opendota_common import (
    BASE_URL,
    REPLAY_SUFFIXES,
    REPLAY_URL_RE,
    DailyQuotaReached,
    StopRequested,
    build_replay_url,
    chunked,
    compute_minute_reset_sleep,
    compute_pacing_wait,
    count_replays_in_dir,
    detect_replay_codec,
    find_existing_replay,
    fmt_bytes,
    fmt_duration,
    has_working_binary as _has_working_binary,
    interruptible_sleep,
    is_replay_filename,
    parse_replay_url,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
USER_AGENT = "MidwayOfMadness-Redownloader/1.0"


# ---------------------------------------------------------------------------
# Match ID & URL Cache Loaders / Writers
# ---------------------------------------------------------------------------


def load_ids_from_text_or_structured_file(path: Path) -> list[int]:
    """Load match IDs from a plain-text ID list, NDJSON, or CSV file."""
    if not path.exists():
        raise SystemExit(f"IDs file not found: {path}")

    ids: list[int] = []
    seen: set[int] = set()

    def _add(val: Any) -> None:
        if val is None:
            return
        s = str(val).strip()
        if s.isdigit():
            mid = int(s)
            if mid > 0 and mid not in seen:
                seen.add(mid)
                ids.append(mid)

    suffix = path.suffix.lower()
    if suffix in (".ndjson", ".jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    _add(obj.get("match_id"))
            except json.JSONDecodeError:
                continue
        return ids

    if suffix == ".csv":
        with path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.reader(f)
            header = next(reader, None)
            col_idx = 0
            if header:
                lower = [h.strip().lower() for h in header]
                if "match_id" in lower:
                    col_idx = lower.index("match_id")
                else:
                    _add(header[0])
            for row in reader:
                if row and col_idx < len(row):
                    _add(row[col_idx])
        return ids

    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.isdigit():
            _add(s)
        elif s.startswith("{"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    _add(obj.get("match_id"))
            except json.JSONDecodeError:
                pass
        else:
            token = s.split(",")[0].split()[0]
            _add(token)
    return ids


def load_ids_from_parquet(data_dir: Path) -> list[int]:
    """Read distinct match_ids from `<data-dir>/parquet/batch_*/matches.parquet` via DuckDB."""
    parquet_root = data_dir / "parquet"
    batches = sorted(parquet_root.glob("batch_*/matches.parquet"))
    if not batches:
        return []

    glob_expr = str((parquet_root / "batch_*" / "matches.parquet").resolve()).replace("'", "''")
    sql = (
        f"SELECT DISTINCT match_id FROM read_parquet('{glob_expr}', union_by_name=true) "
        f"WHERE match_id IS NOT NULL ORDER BY match_id DESC;"
    )

    try:
        import duckdb  # type: ignore[import-not-found]

        rows = duckdb.sql(sql).fetchall()
        return [int(r[0]) for r in rows if r and r[0] is not None]
    except Exception:
        pass

    if _has_working_binary("duckdb", ["--version"]):
        base = ["duckdb"]
    elif shutil.which("nix"):
        base = ["nix", "shell", "nixpkgs#duckdb", "-c", "duckdb"]
    else:
        raise RuntimeError("DuckDB is required to read Parquet match IDs. Install the `duckdb` Python package or CLI.")
    cmd = base + ["-light-mode", "-noheader", "-csv", ":memory:", "-c", sql]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Failed to read match_ids from Parquet via DuckDB:\n{proc.stderr.strip()}")
    return [int(line.strip()) for line in proc.stdout.splitlines() if line.strip().isdigit()]


def load_url_cache(
    urls_path: Path,
    data_dir: Path,
    legacy_manifest_path: Path | None = None,
) -> tuple[dict[int, dict[str, Any]], set[int]]:
    """Load cached replay URLs from replay_urls.ndjson, legacy manifest.json, and staged NDJSON.

    Returns (url_map_by_match_id, ids_already_in_urls_path).
    """
    cache: dict[int, dict[str, Any]] = {}
    persisted_ids: set[int] = set()

    def _ingest_record(rec: dict[str, Any], from_primary: bool) -> None:
        raw_mid = rec.get("match_id")
        if raw_mid is None:
            return
        try:
            mid = int(raw_mid)
        except (TypeError, ValueError):
            return

        url = rec.get("replay_url")
        cluster = rec.get("cluster")
        salt = rec.get("replay_salt")
        if isinstance(url, str) and url.strip():
            url = url.strip()
            pc, _, ps = parse_replay_url(url)
            if cluster is None:
                cluster = pc
            if salt is None:
                salt = ps
        else:
            url = build_replay_url(cluster, mid, salt)

        if not url:
            return

        cache[mid] = {
            "match_id": mid,
            "cluster": int(cluster) if cluster is not None and str(cluster).isdigit() else cluster,
            "replay_salt": int(salt) if salt is not None and str(salt).isdigit() else salt,
            "replay_url": url,
            "start_time": rec.get("start_time"),
            "duration": rec.get("duration"),
            "source": rec.get("source") or ("replay_urls" if from_primary else "imported"),
        }
        if from_primary:
            persisted_ids.add(mid)

    # 1. Seed from legacy replays/manifest.json (lowest priority)
    if legacy_manifest_path and legacy_manifest_path.exists():
        try:
            manifest = json.loads(legacy_manifest_path.read_text(encoding="utf-8"))
            for mid_str, entry in (manifest.get("matches") or {}).items():
                if isinstance(entry, dict):
                    rec = dict(entry)
                    rec.setdefault("match_id", mid_str)
                    rec.setdefault("source", "legacy_manifest")
                    _ingest_record(rec, from_primary=False)
        except Exception:
            pass

    # 2. Seed from staged opendota_players.ndjson
    staged_od = data_dir / "staging_replays" / "opendota_players.ndjson"
    if staged_od.exists():
        try:
            for line in staged_od.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if not s:
                    continue
                obj = json.loads(s)
                if isinstance(obj, dict) and (obj.get("replay_url") or obj.get("replay_salt")):
                    obj.setdefault("source", "opendota_players")
                    _ingest_record(obj, from_primary=False)
        except Exception:
            pass

    # 3. Primary cache: <data-dir>/replay_urls.ndjson (highest priority)
    if urls_path.exists():
        for line in urls_path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    _ingest_record(obj, from_primary=True)
            except json.JSONDecodeError:
                continue

    return cache, persisted_ids


def load_expired_ids(status_log_path: Path) -> set[int]:
    """Load match IDs whose last recorded download status was expired_404."""
    last_status: dict[int, str] = {}
    if not status_log_path.exists():
        return set()
    for line in status_log_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict) and obj.get("match_id") is not None:
                last_status[int(obj["match_id"])] = str(obj.get("status", ""))
        except (json.JSONDecodeError, ValueError, TypeError):
            continue
    return {mid for mid, st in last_status.items() if st == "expired_404"}


class ThreadSafeNdjsonWriter:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def append(self, row: dict[str, Any]) -> None:
        line = json.dumps(row) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line)
                f.flush()


# ---------------------------------------------------------------------------
# Header-Aware OpenDota Resolver Client
# ---------------------------------------------------------------------------


class OpenDotaResolver:
    """Rate-limit-aware OpenDota HTTP client for resolving replay salts in bulk."""

    def __init__(
        self,
        stop_event: threading.Event,
        api_key: str | None = None,
        min_day_reserve: int = 15,
        max_cpm: float | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.stop_event = stop_event
        self.api_key = api_key or os.getenv("OPENDOTA_API_KEY")
        self.min_day_reserve = max(0, min_day_reserve)
        self.max_cpm = max_cpm if max_cpm is not None else (1200.0 if self.api_key else 58.0)
        self.timeout = timeout

        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})

        self.rem_minute: int | None = None
        self.rem_day: int | None = None
        self.credits_used: int = 0
        self.api_calls: int = 0
        self.observed_explorer_cost: int = 10
        self._last_req_start: float = 0.0
        self._last_req_cost: int = 1

    def has_daily_budget(self, needed: int = 1) -> bool:
        if self.api_key:
            return True
        if self.rem_day is None:
            return True
        return (self.rem_day - needed) >= self.min_day_reserve

    def _pace(self, cost: int) -> None:
        if self.stop_event.is_set():
            raise StopRequested()

        if not self.api_key and self.rem_minute is not None and self.rem_minute <= max(2, cost + 1):
            sleep_sec = compute_minute_reset_sleep()
            print(
                f"  [rate-limit] rem_min={self.rem_minute}, rem_day={self.rem_day} "
                f"— sleeping {sleep_sec:.1f}s for minute bucket reset...",
                flush=True,
            )
            if not interruptible_sleep(sleep_sec, self.stop_event):
                raise StopRequested()
            self.rem_minute = 58
            self._last_req_start = time.monotonic()
            self._last_req_cost = 0
            return

        wait = compute_pacing_wait(self._last_req_start, self._last_req_cost, self.max_cpm)
        if wait > 0.01:
            if not interruptible_sleep(wait, self.stop_event):
                raise StopRequested()

    def get_json(
        self,
        path: str,
        params: Sequence[tuple[str, Any]] | dict[str, Any] | None = None,
        expected_cost: int = 1,
        endpoint_tag: str = "",
        max_attempts: int = 6,
    ) -> Any:
        url = f"{BASE_URL}{path}"
        req_params: list[tuple[str, Any]] = []
        if isinstance(params, dict):
            req_params.extend(params.items())
        elif params is not None:
            req_params.extend(params)
        if self.api_key:
            req_params.append(("api_key", self.api_key))

        net_delays = (3.0, 6.0, 12.0, 20.0, 30.0)
        for attempt in range(1, max_attempts + 1):
            if self.stop_event.is_set():
                raise StopRequested()
            if not self.has_daily_budget(expected_cost):
                raise DailyQuotaReached(
                    f"OpenDota daily reserve reached (rem_day={self.rem_day}, reserve={self.min_day_reserve})"
                )

            self._pace(expected_cost)
            self._last_req_start = time.monotonic()
            try:
                resp = self.session.get(url, params=req_params, timeout=self.timeout)
            except requests.RequestException as exc:
                if attempt >= max_attempts:
                    raise
                wait = net_delays[min(attempt - 1, len(net_delays) - 1)]
                print(f"  [api-retry {attempt}/{max_attempts - 1}] {path}: {exc} — sleeping {wait:.0f}s", flush=True)
                if not interruptible_sleep(wait, self.stop_event):
                    raise StopRequested()
                continue

            self.api_calls += 1
            prev_day = self.rem_day
            rm = resp.headers.get("X-Rate-Limit-Remaining-Minute")
            rd = resp.headers.get("X-Rate-Limit-Remaining-Day")
            if rm is not None and rm.lstrip("-").isdigit():
                self.rem_minute = int(rm)
            if rd is not None and rd.lstrip("-").isdigit():
                self.rem_day = int(rd)

            if prev_day is not None and self.rem_day is not None and prev_day >= self.rem_day:
                actual_cost = prev_day - self.rem_day
                if endpoint_tag == "explorer" and 1 <= actual_cost <= 25:
                    self.observed_explorer_cost = actual_cost
            else:
                actual_cost = expected_cost
            self.credits_used += max(0, actual_cost)
            self._last_req_cost = max(1, actual_cost)

            if resp.status_code == 429:
                if not self.has_daily_budget(expected_cost) or (
                    self.rem_day is not None and self.rem_day <= self.min_day_reserve
                ):
                    raise DailyQuotaReached(f"OpenDota daily quota exhausted (HTTP 429, rem_day={self.rem_day})")
                wait = 12.0 * min(attempt, 4)
                print(
                    f"  [429] {path} (rem_min={self.rem_minute}, rem_day={self.rem_day}) — sleeping {wait:.0f}s",
                    flush=True,
                )
                if not interruptible_sleep(wait, self.stop_event):
                    raise StopRequested()
                continue

            if resp.status_code >= 500:
                if attempt >= min(4, max_attempts):
                    resp.raise_for_status()
                wait = 3.0 * attempt
                if not interruptible_sleep(wait, self.stop_event):
                    raise StopRequested()
                continue

            resp.raise_for_status()
            return resp.json()

        raise RuntimeError(f"Failed GET {path} after retries")

    def resolve_via_explorer(self, match_ids: Sequence[int]) -> list[dict[str, Any]]:
        if not match_ids:
            return []
        in_clause = ",".join(str(int(m)) for m in match_ids)
        sql = (
            f"SELECT match_id, cluster, replay_salt, start_time, duration "
            f"FROM matches "
            f"WHERE match_id IN ({in_clause})"
        )
        data = self.get_json(
            "/explorer",
            params={"sql": sql},
            expected_cost=self.observed_explorer_cost,
            endpoint_tag="explorer",
        )
        if not isinstance(data, dict):
            raise RuntimeError(f"Unexpected Explorer payload type: {type(data).__name__}")
        if data.get("err"):
            raise RuntimeError(f"Explorer SQL error: {data['err']}")

        out: list[dict[str, Any]] = []
        for row in data.get("rows") or []:
            if not isinstance(row, dict):
                continue
            mid = row.get("match_id")
            url = build_replay_url(row.get("cluster"), mid, row.get("replay_salt"))
            if mid is not None and url:
                out.append(
                    {
                        "match_id": int(mid),
                        "cluster": int(row["cluster"]),
                        "replay_salt": int(row["replay_salt"]),
                        "replay_url": url,
                        "start_time": row.get("start_time"),
                        "duration": row.get("duration"),
                        "source": "opendota_explorer",
                        "recorded_at": int(time.time()),
                    }
                )
        return out

    def resolve_via_replays(self, match_ids: Sequence[int]) -> list[dict[str, Any]]:
        if not match_ids:
            return []
        params = [("match_id", int(mid)) for mid in match_ids]
        data = self.get_json("/replays", params=params, expected_cost=1, endpoint_tag="replays")
        if not isinstance(data, list):
            raise RuntimeError(f"Unexpected /replays payload: {type(data).__name__}")

        out: list[dict[str, Any]] = []
        for row in data:
            if not isinstance(row, dict):
                continue
            mid = row.get("match_id")
            url = build_replay_url(row.get("cluster"), mid, row.get("replay_salt"))
            if mid is not None and url:
                out.append(
                    {
                        "match_id": int(mid),
                        "cluster": int(row["cluster"]),
                        "replay_salt": int(row["replay_salt"]),
                        "replay_url": url,
                        "start_time": None,
                        "duration": None,
                        "source": "opendota_replays",
                        "recorded_at": int(time.time()),
                    }
                )
        return out

    def resolve_via_match(self, match_id: int) -> dict[str, Any] | None:
        data = self.get_json(f"/matches/{int(match_id)}", expected_cost=1, endpoint_tag="matches")
        if not isinstance(data, dict):
            return None
        url = data.get("replay_url")
        if not (isinstance(url, str) and url.strip()):
            url = build_replay_url(data.get("cluster"), match_id, data.get("replay_salt"))
        if not url:
            return None
        pc, _, ps = parse_replay_url(url)
        return {
            "match_id": int(match_id),
            "cluster": data.get("cluster") if data.get("cluster") is not None else pc,
            "replay_salt": data.get("replay_salt") if data.get("replay_salt") is not None else ps,
            "replay_url": url.strip(),
            "start_time": data.get("start_time"),
            "duration": data.get("duration"),
            "source": "opendota_match",
            "recorded_at": int(time.time()),
        }


# ---------------------------------------------------------------------------
# Concurrent Valve CDN Downloader
# ---------------------------------------------------------------------------


class ValveCDNRedownloader:
    """Thread-safe, connection-pooled Valve replay downloader with 404 tracking."""

    def __init__(self, stop_event: threading.Event, timeout: float = 60.0) -> None:
        self.stop_event = stop_event
        self.timeout = timeout
        self._tls = threading.local()

    def _session(self) -> requests.Session:
        sess = getattr(self._tls, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({"User-Agent": USER_AGENT})
            self._tls.session = sess
        return sess

    def download(
        self,
        match_id: int,
        replay_url: str,
        out_path: Path,
        max_attempts: int = 3,
    ) -> dict[str, Any]:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = out_path.with_name(out_path.name + ".part")
        last_err = ""
        http_status: int | None = None

        for attempt in range(1, max_attempts + 1):
            if self.stop_event.is_set():
                return {
                    "match_id": match_id,
                    "status": "cancelled",
                    "http_status": None,
                    "bytes": 0,
                    "replay_url": replay_url,
                    "error": "interrupted",
                }
            downloaded = 0
            try:
                with self._session().get(replay_url, stream=True, timeout=self.timeout) as resp:
                    http_status = resp.status_code
                    if resp.status_code in (404, 410):
                        return {
                            "match_id": match_id,
                            "status": "expired_404",
                            "http_status": resp.status_code,
                            "bytes": 0,
                            "replay_url": replay_url,
                        }
                    resp.raise_for_status()
                    with tmp_path.open("wb") as f:
                        for chunk in resp.iter_content(chunk_size=256 * 1024):
                            if not chunk:
                                continue
                            f.write(chunk)
                            downloaded += len(chunk)

                try:
                    codec = detect_replay_codec(tmp_path)
                except ValueError as exc:
                    last_err = str(exc)
                    tmp_path.unlink(missing_ok=True)
                    if attempt < max_attempts:
                        time.sleep(1.5 * attempt)
                        continue
                    return {
                        "match_id": match_id,
                        "status": "corrupt",
                        "http_status": http_status,
                        "bytes": 0,
                        "replay_url": replay_url,
                        "error": last_err,
                    }

                tmp_path.replace(out_path)
                return {
                    "match_id": match_id,
                    "status": "downloaded",
                    "http_status": http_status,
                    "codec": codec,
                    "bytes": downloaded,
                    "replay_url": replay_url,
                }

            except Exception as exc:
                tmp_path.unlink(missing_ok=True)
                last_err = str(exc)
                if attempt < max_attempts and not self.stop_event.is_set():
                    time.sleep(2.0 * attempt)
                    continue
                break

        tmp_path.unlink(missing_ok=True)
        return {
            "match_id": match_id,
            "status": "error",
            "http_status": http_status,
            "bytes": 0,
            "replay_url": replay_url,
            "error": last_err,
        }


# ---------------------------------------------------------------------------
# Optional Rolling Parquet Re-parse Commit
# ---------------------------------------------------------------------------


def commit_batch_via_run_batch(
    replays_dir: Path,
    parse_data_dir: Path,
    batch_size: int,
    parse_threads: int,
    delete_replays: bool,
) -> int:
    staged = count_replays_in_dir(replays_dir)
    if staged == 0:
        return 0
    print(
        f"\n>>> Committing {staged} replay(s) from {replays_dir} -> {parse_data_dir}/parquet/ ...",
        flush=True,
    )
    cmd = [
        sys.executable,
        str(REPO_ROOT / "pipeline" / "run_batch.py"),
        "--replays-dir",
        str(replays_dir),
        "--data-dir",
        str(parse_data_dir),
        "--batch-size",
        str(batch_size),
        "--threads",
        str(parse_threads),
    ]
    if delete_replays:
        cmd.append("--delete-replays")

    proc = subprocess.run(cmd, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"run_batch.py failed with exit code {proc.returncode}")
    return staged


# ---------------------------------------------------------------------------
# CLI & Main Orchestration
# ---------------------------------------------------------------------------


def collect_target_match_ids(args: argparse.Namespace, urls_path: Path, legacy_manifest: Path) -> list[int]:
    if args.match_ids:
        raw_ids = list(args.match_ids)
    elif args.ids_file is not None or args.source == "file":
        if args.ids_file is None:
            raise SystemExit("--source file requires --ids-file <path>.")
        raw_ids = load_ids_from_text_or_structured_file(args.ids_file)
    elif args.source == "seen":
        seen_path = args.data_dir / "seen_matches.txt"
        raw_ids = load_ids_from_text_or_structured_file(seen_path)
    elif args.source == "parquet":
        raw_ids = load_ids_from_parquet(args.data_dir)
    elif args.source == "urls":
        cache, _ = load_url_cache(urls_path, args.data_dir, legacy_manifest)
        raw_ids = list(cache.keys())
    else:  # "all"
        combined: list[int] = []
        seen_path = args.data_dir / "seen_matches.txt"
        if seen_path.exists():
            combined.extend(load_ids_from_text_or_structured_file(seen_path))
        cache, _ = load_url_cache(urls_path, args.data_dir, legacy_manifest)
        combined.extend(cache.keys())
        try:
            combined.extend(load_ids_from_parquet(args.data_dir))
        except Exception as exc:
            print(f"[warn] Could not read Parquet match_ids ({exc}); continuing with other sources.", flush=True)
        raw_ids = combined

    # Deduplicate preserving order
    deduped: list[int] = []
    seen_set: set[int] = set()
    for mid in raw_ids:
        if mid not in seen_set:
            if args.min_match_id is not None and mid < args.min_match_id:
                continue
            if args.max_match_id is not None and mid > args.max_match_id:
                continue
            seen_set.add(mid)
            deduped.append(mid)

    if args.order == "newest":
        deduped.sort(reverse=True)
    elif args.order == "oldest":
        deduped.sort()

    if args.limit > 0:
        deduped = deduped[: args.limit]
    return deduped


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Resolve & cache Valve replay URLs and concurrently redownload Dota 2 MoM replays."
    )
    parser.add_argument(
        "match_ids",
        nargs="*",
        type=int,
        help="Optional explicit match IDs to resolve/redownload (overrides --source).",
    )
    parser.add_argument(
        "--source",
        choices=["seen", "parquet", "urls", "file", "all"],
        default="seen",
        help="Where to read match IDs from (default: seen -> <data-dir>/seen_matches.txt).",
    )
    parser.add_argument(
        "--ids-file",
        type=Path,
        default=None,
        help="Path to a text, CSV, or NDJSON file containing match IDs.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("output"),
        help="Root pipeline data directory containing seen_matches.txt and replay_urls.ndjson (default: output/).",
    )
    parser.add_argument(
        "--urls-file",
        type=Path,
        default=None,
        help="Path to persistent replay URL cache NDJSON (default: <data-dir>/replay_urls.ndjson).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Directory to save redownloaded .dem.bz2 replays (default: <data-dir>/redownloaded_replays).",
    )
    parser.add_argument(
        "--reuse-dir",
        type=Path,
        action="append",
        default=[],
        help="Optional directory to check for existing replays (copies/links into --out-dir to skip CDN download; repeatable).",
    )
    parser.add_argument(
        "--order",
        choices=["newest", "oldest", "input"],
        default="newest",
        help="Processing order (default: newest, since newest replays have highest Valve CDN availability).",
    )
    parser.add_argument(
        "--min-match-id",
        type=int,
        default=None,
        help="Only include match IDs >= this value.",
    )
    parser.add_argument(
        "--max-match-id",
        type=int,
        default=None,
        help="Only include match IDs <= this value.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Max match IDs to process (0 = all, default: 0).",
    )
    parser.add_argument(
        "--resolver",
        choices=["auto", "explorer", "replays", "matches"],
        default="auto",
        help="OpenDota URL resolution strategy (default: auto = Explorer batches -> /api/replays batches).",
    )
    parser.add_argument(
        "--fallback-matches",
        action="store_true",
        help="In auto mode, also fall back to per-match GET /api/matches/{id} for IDs missed by Explorer and /api/replays.",
    )
    parser.add_argument(
        "--explorer-chunk-size",
        type=int,
        default=200,
        help="Match IDs per OpenDota Explorer SQL IN(...) query (default: 200).",
    )
    parser.add_argument(
        "--replays-batch-size",
        type=int,
        default=25,
        help="Match IDs per OpenDota GET /api/replays batch call (default: 25).",
    )
    parser.add_argument(
        "--min-day-reserve",
        type=int,
        default=15,
        help="Stop OpenDota API calls when X-Rate-Limit-Remaining-Day hits this reserve (default: 15).",
    )
    parser.add_argument(
        "--max-cpm",
        type=float,
        default=None,
        help="Max OpenDota credits/min pacing target (default: 58 free tier, 1200 with OPENDOTA_API_KEY).",
    )
    parser.add_argument(
        "--resolve-only",
        action="store_true",
        help="Only resolve and save URLs into replay_urls.ndjson; do not download .dem.bz2 files.",
    )
    parser.add_argument(
        "--download-only",
        action="store_true",
        help="Skip OpenDota API resolution; only download matches already present in replay_urls.ndjson.",
    )
    parser.add_argument(
        "--retry-expired",
        action="store_true",
        help="Re-attempt match IDs previously recorded as expired_404 in redownload_status.ndjson.",
    )
    parser.add_argument(
        "--download-workers",
        type=int,
        default=8,
        help="Concurrent Valve CDN download threads (default: 8).",
    )
    parser.add_argument(
        "--min-free-gb",
        type=float,
        default=5.0,
        help="Stop downloading if disk free space drops below this many GB (default: 5.0).",
    )
    parser.add_argument(
        "--parse-batches",
        action="store_true",
        help="Commit downloaded replays in rolling Parquet batches via pipeline/run_batch.py.",
    )
    parser.add_argument(
        "--parse-data-dir",
        type=Path,
        default=None,
        help="Target data directory for --parse-batches (required when --parse-batches is set, e.g. output_v2).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=250,
        help="Replays per rolling Parquet batch when --parse-batches is set (default: 250).",
    )
    parser.add_argument(
        "--parse-threads",
        type=int,
        default=min(10, max(1, (os.cpu_count() or 4) - 2)),
        help="Java worker threads for MomParser when --parse-batches is set.",
    )
    parser.add_argument(
        "--delete-after-parse",
        action="store_true",
        help="Delete downloaded .dem.bz2 files after each Parquet batch commits (requires --parse-batches).",
    )
    args = parser.parse_args(argv)

    if args.resolve_only and args.download_only:
        raise SystemExit("Cannot combine --resolve-only and --download-only.")
    if args.parse_batches and args.parse_data_dir is None:
        raise SystemExit("--parse-batches requires --parse-data-dir <dir> (to avoid accidentally overwriting output/).")
    if args.delete_after_parse and not args.parse_batches:
        raise SystemExit("--delete-after-parse requires --parse-batches.")

    urls_path = args.urls_file or (args.data_dir / "replay_urls.ndjson")
    out_dir = args.out_dir or (args.data_dir / "redownloaded_replays")
    status_log_path = out_dir / "redownload_status.ndjson"
    legacy_manifest = REPO_ROOT / "replays" / "manifest.json"

    target_ids = collect_target_match_ids(args, urls_path, legacy_manifest)
    if not target_ids:
        print("No target match IDs found.")
        return 0

    url_cache, persisted_url_ids = load_url_cache(urls_path, args.data_dir, legacy_manifest)
    expired_ids = set() if args.retry_expired else load_expired_ids(status_log_path)

    url_writer = ThreadSafeNdjsonWriter(urls_path)
    status_writer = ThreadSafeNdjsonWriter(status_log_path)

    # Persist any imported URLs (e.g. from legacy manifest.json) that are in target_ids
    for mid in target_ids:
        if mid in url_cache and mid not in persisted_url_ids:
            rec = dict(url_cache[mid])
            rec.setdefault("recorded_at", int(time.time()))
            url_writer.append(rec)
            persisted_url_ids.add(mid)

    cached_count = sum(1 for mid in target_ids if mid in url_cache)
    missing_url_ids = [mid for mid in target_ids if mid not in url_cache]

    print(
        f"Redownloader starting | target_ids={len(target_ids):,} | cached_urls={cached_count:,} | "
        f"to_resolve={len(missing_url_ids):,} | known_expired={len(expired_ids):,} | "
        f"urls_file={urls_path} | out_dir={out_dir}",
        flush=True,
    )

    stop_event = threading.Event()

    def _handle_sigint(signum: int, frame: Any) -> None:
        if not stop_event.is_set():
            stop_event.set()
            print("\n[SIGINT] Finishing in-flight downloads and saving state...", flush=True)
        else:
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _handle_sigint)
    signal.signal(signal.SIGTERM, _handle_sigint)

    resolver = OpenDotaResolver(
        stop_event=stop_event,
        min_day_reserve=args.min_day_reserve,
        max_cpm=args.max_cpm,
    )
    downloader = ValveCDNRedownloader(stop_event=stop_event)

    stats = {
        "resolved_new": 0,
        "unresolved": 0,
        "downloaded": 0,
        "reused": 0,
        "skipped_existing": 0,
        "skipped_expired": 0,
        "expired_404": 0,
        "corrupt": 0,
        "errors": 0,
        "bytes_downloaded": 0,
        "committed_batches": 0,
        "committed_replays": 0,
    }
    t_start = time.monotonic()
    last_progress_t = t_start
    stop_reason: str | None = None

    in_flight: dict[concurrent.futures.Future[dict[str, Any]], int] = {}
    queued_for_download: set[int] = set()

    def print_progress(force: bool = False) -> None:
        nonlocal last_progress_t
        now = time.monotonic()
        if not force and (now - last_progress_t) < 5.0:
            return
        last_progress_t = now
        elapsed = max(0.001, now - t_start)
        mb_s = (stats["bytes_downloaded"] / (1024 * 1024)) / elapsed
        disk_target = out_dir if out_dir.exists() else args.data_dir
        try:
            free_gb = shutil.disk_usage(disk_target if disk_target.exists() else REPO_ROOT).free / (1024**3)
            free_str = f"{free_gb:.1f}G"
        except OSError:
            free_str = "?"
        print(
            f"[progress {fmt_duration(elapsed)}] resolved=+{stats['resolved_new']:,} | "
            f"dl={stats['downloaded']:,} ({fmt_bytes(stats['bytes_downloaded'])}, {mb_s:.2f} MB/s) | "
            f"404={stats['expired_404']:,} skip_exist={stats['skipped_existing']:,} "
            f"skip_exp={stats['skipped_expired']:,} err={stats['errors'] + stats['corrupt']:,} | "
            f"active={len(in_flight)} rem_day={resolver.rem_day} free={free_str}",
            flush=True,
        )

    def drain_completed(wait_all: bool = False) -> None:
        if not in_flight:
            return
        if wait_all:
            done_set = set(concurrent.futures.as_completed(list(in_flight.keys())))
        else:
            done_set = {f for f in in_flight if f.done()}
        for fut in done_set:
            in_flight.pop(fut)
            res = fut.result()
            st = res["status"]
            if st == "downloaded":
                stats["downloaded"] += 1
                stats["bytes_downloaded"] += int(res.get("bytes", 0))
            elif st == "expired_404":
                stats["expired_404"] += 1
            elif st == "corrupt":
                stats["corrupt"] += 1
            elif st == "error":
                stats["errors"] += 1
            if st != "cancelled":
                rec = dict(res)
                rec["timestamp"] = int(time.time())
                status_writer.append(rec)

    def maybe_commit_batches(force: bool = False) -> None:
        if not args.parse_batches or args.resolve_only:
            return
        # Rolling mid-run commits are only safe when --delete-after-parse removes already-committed files;
        # otherwise run_batch.py runs once at the end (it already chunks internally by --batch-size).
        if not force and not args.delete_after_parse:
            return
        assert args.parse_data_dir is not None
        staged = count_replays_in_dir(out_dir)
        if staged == 0:
            return
        if not force and staged < args.batch_size:
            return
        drain_completed(wait_all=True)
        committed = commit_batch_via_run_batch(
            replays_dir=out_dir,
            parse_data_dir=args.parse_data_dir,
            batch_size=args.batch_size,
            parse_threads=args.parse_threads,
            delete_replays=args.delete_after_parse,
        )
        stats["committed_replays"] += committed
        stats["committed_batches"] += 1

    def check_disk_ok() -> bool:
        nonlocal stop_reason
        if args.resolve_only:
            return True
        target = out_dir if out_dir.exists() else (args.data_dir if args.data_dir.exists() else REPO_ROOT)
        try:
            free_gb = shutil.disk_usage(target).free / (1024**3)
        except OSError:
            return True
        if free_gb >= args.min_free_gb:
            return True
        if args.parse_batches and args.delete_after_parse and count_replays_in_dir(out_dir) > 0:
            print(f"[disk] Low free space ({free_gb:.2f} GB) — flushing Parquet batch first...", flush=True)
            maybe_commit_batches(force=True)
            try:
                free_gb = shutil.disk_usage(target).free / (1024**3)
            except OSError:
                return True
        if free_gb < args.min_free_gb:
            stop_reason = f"Low disk guard triggered ({free_gb:.2f} GB free < {args.min_free_gb:.1f} GB)"
            print(f"\n[stop] {stop_reason}", flush=True)
            return False
        return True

    def enqueue_download(dl_pool: concurrent.futures.ThreadPoolExecutor, mid: int, replay_url: str) -> bool:
        """Schedule a download if not already present or expired. Returns False if disk guard stops."""
        if args.resolve_only or mid in queued_for_download:
            return True
        queued_for_download.add(mid)

        if find_existing_replay(out_dir, mid) is not None:
            stats["skipped_existing"] += 1
            return True

        for reuse_dir in args.reuse_dir:
            existing = find_existing_replay(reuse_dir, mid)
            if existing is not None:
                out_dir.mkdir(parents=True, exist_ok=True)
                dest = out_dir / existing.name
                try:
                    os.link(existing, dest)
                except OSError:
                    shutil.copy2(existing, dest)
                stats["reused"] += 1
                status_writer.append(
                    {
                        "match_id": mid,
                        "status": "reused",
                        "source_path": str(existing),
                        "bytes": dest.stat().st_size,
                        "replay_url": replay_url,
                        "timestamp": int(time.time()),
                    }
                )
                return True

        if mid in expired_ids:
            stats["skipped_expired"] += 1
            return True

        while len(in_flight) >= args.download_workers * 3 and not stop_event.is_set():
            time.sleep(0.1)
            drain_completed(wait_all=False)
            print_progress(force=False)

        if not check_disk_ok():
            return False

        out_path = out_dir / f"{mid}.dem.bz2"
        fut = dl_pool.submit(downloader.download, mid, replay_url, out_path)
        in_flight[fut] = mid
        drain_completed(wait_all=False)
        maybe_commit_batches(force=False)
        print_progress(force=False)
        return True

    def record_resolved_rows(
        dl_pool: concurrent.futures.ThreadPoolExecutor,
        rows: Sequence[dict[str, Any]],
    ) -> bool:
        for row in rows:
            mid = int(row["match_id"])
            url = str(row["replay_url"])
            if mid not in url_cache:
                url_cache[mid] = row
                stats["resolved_new"] += 1
            if mid not in persisted_url_ids:
                url_writer.append(row)
                persisted_url_ids.add(mid)
            if not enqueue_download(dl_pool, mid, url):
                return False
        return True

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.download_workers)) as dl_pool:
            # Phase A: Immediately enqueue all matches whose URLs are already cached
            if not args.resolve_only:
                for mid in target_ids:
                    if stop_event.is_set():
                        raise StopRequested()
                    rec = url_cache.get(mid)
                    if rec:
                        if not enqueue_download(dl_pool, mid, rec["replay_url"]):
                            stop_event.set()
                            break

            # Phase B: Resolve missing URLs via OpenDota (unless --download-only)
            if not args.download_only and missing_url_ids and not stop_event.is_set():
                # Skip API lookups for matches already on disk in --out-dir (unless --resolve-only)
                to_resolve = list(missing_url_ids)
                if not args.resolve_only:
                    filtered_resolve: list[int] = []
                    for mid in to_resolve:
                        if find_existing_replay(out_dir, mid) is not None:
                            stats["skipped_existing"] += 1
                        else:
                            filtered_resolve.append(mid)
                    to_resolve = filtered_resolve

                remaining = list(to_resolve)

                # B1: OpenDota Explorer `matches` table chunks (cheapest: ~200 IDs per 10 credits)
                if remaining and args.resolver in ("auto", "explorer"):
                    print(
                        f"\n[resolve:explorer] Querying {len(remaining):,} IDs in chunks of {args.explorer_chunk_size}...",
                        flush=True,
                    )
                    explorer_aborted = False
                    next_remaining: list[int] = []
                    chunks = chunked(remaining, args.explorer_chunk_size)
                    for idx, chunk in enumerate(chunks, start=1):
                        if stop_event.is_set():
                            raise StopRequested()
                        try:
                            rows = resolver.resolve_via_explorer(chunk)
                        except (DailyQuotaReached, StopRequested):
                            raise
                        except Exception as exc:
                            print(f"  [explorer-err] chunk {idx}/{len(chunks)}: {exc}", flush=True)
                            if args.resolver == "auto":
                                print("  [resolve:auto] Falling back from Explorer -> /api/replays.", flush=True)
                                next_remaining.extend(chunk)
                                for rest in chunks[idx:]:
                                    next_remaining.extend(rest)
                                explorer_aborted = True
                                break
                            next_remaining.extend(chunk)
                            continue

                        found_ids = {int(r["match_id"]) for r in rows}
                        missed = [m for m in chunk if m not in found_ids]
                        next_remaining.extend(missed)

                        print(
                            f"  [explorer {idx}/{len(chunks)}] resolved {len(rows)}/{len(chunk)} "
                            f"(rem_day={resolver.rem_day}, rem_min={resolver.rem_minute})",
                            flush=True,
                        )
                        if not record_resolved_rows(dl_pool, rows):
                            stop_event.set()
                            break

                        # If first Explorer chunk returned 0 salts in auto mode, stop wasting 10-credit Explorer calls
                        if args.resolver == "auto" and idx == 1 and len(rows) == 0 and len(chunk) >= 5:
                            print(
                                "  [resolve:auto] Explorer `matches` returned 0 salts on first chunk — switching to /api/replays.",
                                flush=True,
                            )
                            for rest in chunks[idx:]:
                                next_remaining.extend(rest)
                            explorer_aborted = True
                            break

                    remaining = next_remaining
                    if explorer_aborted and args.resolver == "explorer":
                        remaining = []

                # B2: OpenDota GET /api/replays multi-ID batches
                replays_errored = False
                if remaining and not stop_event.is_set() and args.resolver in ("auto", "replays"):
                    print(
                        f"\n[resolve:replays] Querying {len(remaining):,} IDs in batches of {args.replays_batch_size}...",
                        flush=True,
                    )
                    next_remaining = []
                    chunks = chunked(remaining, args.replays_batch_size)
                    for idx, chunk in enumerate(chunks, start=1):
                        if stop_event.is_set():
                            raise StopRequested()
                        try:
                            rows = resolver.resolve_via_replays(chunk)
                        except (DailyQuotaReached, StopRequested):
                            raise
                        except Exception as exc:
                            print(f"  [replays-err] batch {idx}/{len(chunks)}: {exc}", flush=True)
                            replays_errored = True
                            next_remaining.extend(chunk)
                            if args.resolver == "auto" and idx == 1:
                                for rest in chunks[idx:]:
                                    next_remaining.extend(rest)
                                break
                            continue

                        found_ids = {int(r["match_id"]) for r in rows}
                        missed = [m for m in chunk if m not in found_ids]
                        next_remaining.extend(missed)

                        if idx == 1 or idx % 10 == 0 or idx == len(chunks):
                            print(
                                f"  [replays {idx}/{len(chunks)}] resolved {len(rows)}/{len(chunk)} "
                                f"(rem_day={resolver.rem_day}, rem_min={resolver.rem_minute})",
                                flush=True,
                            )
                        if not record_resolved_rows(dl_pool, rows):
                            stop_event.set()
                            break

                    remaining = next_remaining

                # B3: Per-match GET /api/matches/{id} fallback
                use_matches_fallback = (
                    args.resolver == "matches"
                    or (args.resolver == "auto" and (args.fallback_matches or replays_errored))
                )
                if remaining and not stop_event.is_set() and use_matches_fallback:
                    print(f"\n[resolve:matches] Querying {len(remaining):,} IDs individually...", flush=True)
                    still_missing: list[int] = []
                    for idx, mid in enumerate(remaining, start=1):
                        if stop_event.is_set():
                            raise StopRequested()
                        try:
                            rec = resolver.resolve_via_match(mid)
                        except (DailyQuotaReached, StopRequested):
                            raise
                        except Exception as exc:
                            print(f"  [match-err] {mid}: {exc}", flush=True)
                            still_missing.append(mid)
                            continue
                        if rec is not None:
                            if not record_resolved_rows(dl_pool, [rec]):
                                stop_event.set()
                                break
                        else:
                            still_missing.append(mid)
                        if idx % 25 == 0 or idx == len(remaining):
                            print(
                                f"  [matches {idx}/{len(remaining)}] resolved_total=+{stats['resolved_new']:,} "
                                f"(rem_day={resolver.rem_day}, rem_min={resolver.rem_minute})",
                                flush=True,
                            )
                    remaining = still_missing

                stats["unresolved"] = len(remaining)

            drain_completed(wait_all=True)

    except DailyQuotaReached as exc:
        stop_reason = str(exc)
        print(f"\n[quota] {stop_reason}", flush=True)
        drain_completed(wait_all=True)
    except StopRequested:
        stop_reason = "Interrupted by user (SIGINT/SIGTERM)"
        drain_completed(wait_all=True)

    # Commit any remaining downloaded replays if --parse-batches is enabled
    if args.parse_batches and not args.resolve_only and count_replays_in_dir(out_dir) > 0:
        try:
            maybe_commit_batches(force=True)
        except Exception as exc:
            print(f"[parse-err] Final Parquet batch commit failed: {exc}", flush=True)

    elapsed = time.monotonic() - t_start
    avg_mb_s = (stats["bytes_downloaded"] / (1024 * 1024)) / max(0.001, elapsed)
    target_with_url = sum(1 for mid in target_ids if mid in url_cache)
    print("\n" + "=" * 74)
    print("  MIDWAY OF MADNESS — REDOWNLOAD SUMMARY")
    print("=" * 74)
    print(f"  Status:              {stop_reason or 'Completed'}")
    print(f"  Elapsed:             {fmt_duration(elapsed)}")
    print(f"  Target Match IDs:    {len(target_ids):,}  (with URL: {target_with_url:,})")
    print(f"  URLs Saved Total:    {len(persisted_url_ids):,}  ({urls_path})")
    print(f"  URLs Resolved New:   {stats['resolved_new']:,}  (unresolved: {stats['unresolved']:,})")
    if not args.resolve_only:
        print("-" * 74)
        print(f"  Downloaded Live:     {stats['downloaded']:,}  ({fmt_bytes(stats['bytes_downloaded'])}, avg {avg_mb_s:.2f} MB/s)")
        print(f"  Reused Local:        {stats['reused']:,}")
        print(f"  Skipped Existing:    {stats['skipped_existing']:,}")
        print(f"  Valve Expired (404): {stats['expired_404']:,}  (skipped prev 404: {stats['skipped_expired']:,})")
        print(f"  Errors / Corrupt:    {stats['errors']:,} err / {stats['corrupt']:,} corrupt")
        print(f"  Download Log:        {status_log_path}")
        if args.parse_batches:
            print(f"  Parquet Committed:   {stats['committed_replays']:,} replays ({stats['committed_batches']} batch calls -> {args.parse_data_dir})")
    print("-" * 74)
    print(f"  OpenDota API Calls:  {resolver.api_calls:,}  (credits≈{resolver.credits_used:,}, rem_day={resolver.rem_day})")
    print("=" * 74)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
