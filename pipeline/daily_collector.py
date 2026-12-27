"""Daily max-quota Midway of Madness (game_mode = 19) collector with live telemetry.

Automatically maximizes your daily OpenDota API quota (3,000 free credits/day, 60/min;
or higher with OPENDOTA_API_KEY) to download all available Midway of Madness games:

  1. Phase 1 (SWEEP): Pulls newest /parsedMatches down to saved high_water_match_id
     so fresh games (highest Valve CDN availability) are captured first.
  2. Phase 2 (GAPS): Resumes any interrupted sweep range so zero matches are missed
     or re-scanned across daily quota boundaries.
  3. Phase 3 (BACKFILL): Walks backwards from backfill_cursor through the remaining
     live Valve CDN window (--max-age-days, default 6) until daily quota is maxed
     or all available matches are collected.
  4. Optional (--watch): If all available games are collected with daily quota left,
     polls for newly parsed matches until the daily quota is completely maxed out.

Includes a live terminal dashboard (Rich) tracking:
  - Games: total dataset (exact Parquet rows + staged), pulled today, session,
    games/sec, games/min, hit rate, credits/game, window age, ETA
  - API Quota: daily & minute buckets from OpenDota headers, UTC reset countdown,
    endpoint breakdown, dynamic Explorer cost detection, 429s/retries
  - Storage: Parquet size, staging size, total data-dir space, compression ratio,
    projected daily size, disk free space + low-disk safety guard
  - Network: real-time Valve CDN throughput (5s/30s/session/peak in MB/s & Mbps),
    sparkline, bytes transferred (session/today/all-time), OpenDota & CDN latencies,
    active workers & progress, CDN success rate, and host NIC I/O (psutil)

Commits immutable Parquet batches via `pipeline/run_batch.py`.

Examples:
  # Max out today's OpenDota API calls across all available MoM games:
  python3 pipeline/daily_collector.py

  # Burn literally every credit (0 reserve) and keep watching if caught up early:
  python3 pipeline/daily_collector.py --min-day-reserve 0 --watch

  # Inspect current dataset, today's pull, storage & network stats (0 API calls):
  python3 pipeline/daily_collector.py --stats-only

  # Download replays only (skip Parquet parsing/deletion):
  python3 pipeline/daily_collector.py --no-parse

  # Small smoke test (10 games):
  python3 pipeline/daily_collector.py --target 10 --batch-size 10
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

import requests

from opendota_common import (
    BASE_URL,
    REPLAY_SUFFIXES,
    DailyQuotaReached,
    StopRequested,
    build_replay_url,
    compute_minute_reset_sleep,
    compute_pacing_wait,
    count_replays_in_dir as count_staged_replays,
    detect_replay_codec,
    fmt_bytes,
    fmt_duration,
    interruptible_sleep,
    is_replay_filename,
    match_id_from_filename,
)

try:
    import psutil
except ImportError:  # pragma: no cover
    psutil = None  # type: ignore[assignment]

try:
    from rich import box
    from rich.console import Console, Group
    from rich.live import Live
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    HAS_RICH = True
except ImportError:  # pragma: no cover
    HAS_RICH = False

REPO_ROOT = Path(__file__).resolve().parent.parent
GAME_MODE_MOM = 19
DEFAULT_DAILY_FREE_QUOTA = 3000
SPARK_BLOCKS = "▁▂▃▄▅▆▇█"
USER_AGENT = "MidwayOfMadness-DailyCollector/1.0"


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def fmt_speed(bytes_per_sec: float) -> str:
    mb_s = bytes_per_sec / (1024.0 * 1024.0)
    mbps = (bytes_per_sec * 8.0) / 1_000_000.0
    if mb_s >= 100:
        return f"{mb_s:.1f} MB/s ({mbps:.0f} Mbps)"
    if mb_s >= 1:
        return f"{mb_s:.2f} MB/s ({mbps:.1f} Mbps)"
    kb_s = bytes_per_sec / 1024.0
    return f"{kb_s:.1f} KB/s ({mbps:.2f} Mbps)"


def fmt_age_from_ts(ts: int | None) -> str:
    if not ts:
        return "--"
    age_s = max(0.0, time.time() - float(ts))
    if age_s < 3600:
        return f"{age_s / 60.0:.0f}m ago"
    if age_s < 86400:
        return f"{age_s / 3600.0:.1f}h ago"
    return f"{age_s / 86400.0:.2f}d ago"


def utc_reset_info() -> tuple[str, str]:
    """Return (countdown_str, local_reset_clock_str) for OpenDota's 00:00 UTC quota reset."""
    now_utc = datetime.now(timezone.utc)
    next_reset_utc = (now_utc + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    remaining_s = (next_reset_utc - now_utc).total_seconds()
    total_mins = int(remaining_s // 60)
    hours, mins = divmod(total_mins, 60)
    cd = f"{hours}h {mins:02d}m" if hours > 0 else f"{mins}m {int(remaining_s % 60):02d}s"
    local_reset = next_reset_utc.astimezone()
    return cd, local_reset.strftime("%H:%M %Z")


def make_bar(ratio: float, width: int = 20, filled_char: str = "█", empty_char: str = "░") -> str:
    clamped = max(0.0, min(1.0, ratio))
    filled = int(round(clamped * width))
    return filled_char * filled + empty_char * (width - filled)


def make_sparkline(values: Sequence[float], width: int = 28) -> str:
    if not values:
        return "▁" * width
    recent = list(values)[-width:]
    peak = max(recent) if recent else 0.0
    if peak <= 0:
        chars = ["▁"] * len(recent)
    else:
        n_levels = len(SPARK_BLOCKS) - 1
        chars = [SPARK_BLOCKS[min(n_levels, max(0, int(round((v / peak) * n_levels))))] for v in recent]
    if len(chars) < width:
        chars = [" "] * (width - len(chars)) + chars
    return "".join(chars)


def percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    idx = (pct / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return ordered[lo]
    frac = idx - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def local_date_str(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts) if ts is not None else datetime.now()
    return dt.strftime("%Y-%m-%d")


def utc_date_str(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc) if ts is not None else datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# Pure-Python exact Parquet row counter (Thrift Compact Protocol footer)
# ---------------------------------------------------------------------------


class _CompactThriftReader:
    """Minimal Thrift Compact Protocol reader to extract FileMetaData.num_rows."""

    def __init__(self, buf: bytes) -> None:
        self.buf = buf
        self.pos = 0
        self.end = len(buf)

    def read_byte(self) -> int:
        if self.pos >= self.end:
            raise EOFError("Unexpected EOF in Thrift footer")
        b = self.buf[self.pos]
        self.pos += 1
        return b

    def skip_bytes(self, n: int) -> None:
        if n < 0 or self.pos + n > self.end:
            raise EOFError("Invalid skip length in Thrift footer")
        self.pos += n

    def read_varint(self) -> int:
        shift = 0
        result = 0
        while True:
            b = self.read_byte()
            result |= (b & 0x7F) << shift
            if (b & 0x80) == 0:
                return result
            shift += 7
            if shift > 70:
                raise ValueError("Varint overflow in Thrift footer")

    @staticmethod
    def unzigzag(n: int) -> int:
        return (n >> 1) ^ -(n & 1)

    def read_i64(self) -> int:
        return self.unzigzag(self.read_varint())

    def skip_value(self, ftype: int, in_container: bool = False) -> None:
        if ftype in (1, 2):  # BOOL_TRUE / BOOL_FALSE (in container: 1-byte bool)
            if in_container:
                self.skip_bytes(1)
        elif ftype == 3:  # BYTE
            self.skip_bytes(1)
        elif ftype in (4, 5, 6):  # I16, I32, I64
            self.read_varint()
        elif ftype == 7:  # DOUBLE
            self.skip_bytes(8)
        elif ftype == 8:  # BINARY
            length = self.read_varint()
            self.skip_bytes(length)
        elif ftype in (9, 10):  # LIST, SET
            header = self.read_byte()
            size = (header >> 4) & 0x0F
            elem_type = header & 0x0F
            if size == 15:
                size = self.read_varint()
            for _ in range(size):
                self.skip_value(elem_type, in_container=True)
        elif ftype == 11:  # MAP
            size = self.read_varint()
            if size > 0:
                kv = self.read_byte()
                ktype = (kv >> 4) & 0x0F
                vtype = kv & 0x0F
                for _ in range(size):
                    self.skip_value(ktype, in_container=True)
                    self.skip_value(vtype, in_container=True)
        elif ftype == 12:  # STRUCT
            self.skip_struct()
        else:
            raise ValueError(f"Unknown Thrift Compact type {ftype}")

    def skip_struct(self) -> None:
        last_fid = 0
        while True:
            b = self.read_byte()
            if b == 0:
                return
            delta = (b >> 4) & 0x0F
            ftype = b & 0x0F
            if delta == 0:
                last_fid = self.unzigzag(self.read_varint())
            else:
                last_fid += delta
            self.skip_value(ftype, in_container=False)

    def read_parquet_num_rows(self) -> int | None:
        last_fid = 0
        while True:
            b = self.read_byte()
            if b == 0:
                return None
            delta = (b >> 4) & 0x0F
            ftype = b & 0x0F
            if delta == 0:
                last_fid = self.unzigzag(self.read_varint())
            else:
                last_fid += delta
            if last_fid == 3 and ftype == 6:  # FileMetaData.num_rows (i64)
                return self.read_i64()
            self.skip_value(ftype, in_container=False)


def read_parquet_num_rows(path: Path) -> int | None:
    """Return exact row count of a Parquet file using its Thrift footer (no dependencies)."""
    try:
        size = path.stat().st_size
        if size < 12:
            return None
        with path.open("rb") as f:
            f.seek(size - 8)
            footer_len, magic = struct.unpack("<I4s", f.read(8))
            if magic != b"PAR1" or footer_len <= 0 or footer_len > size - 8:
                return None
            f.seek(size - 8 - footer_len)
            footer_bytes = f.read(footer_len)
        return _CompactThriftReader(footer_bytes).read_parquet_num_rows()
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Storage Monitor
# ---------------------------------------------------------------------------


@dataclass
class StorageSnapshot:
    parquet_batches: int = 0
    parquet_matches: int | None = None
    parquet_matches_today: int = 0
    parquet_bytes: int = 0
    staging_count: int = 0
    staging_today: int = 0
    staging_parts: int = 0
    staging_bytes: int = 0
    staging_avg_bytes: float = 0.0
    scratch_bytes: int = 0
    other_output_bytes: int = 0
    total_output_bytes: int = 0
    legacy_replays_count: int = 0
    legacy_replays_bytes: int = 0
    disk_total_bytes: int = 0
    disk_used_bytes: int = 0
    disk_free_bytes: int = 0
    scanned_at: float = 0.0


class StorageMonitor:
    """Efficient cached filesystem & Parquet row-count scanner."""

    def __init__(
        self,
        data_dir: Path,
        legacy_replays_dir: Path | None = None,
        staging_dir: Path | None = None,
        scratch_dir: Path | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.legacy_replays_dir = legacy_replays_dir
        self.staging_dir = staging_dir if staging_dir is not None else (data_dir / "staging_replays")
        self.scratch_dir = scratch_dir if scratch_dir is not None else (data_dir / "scratch")
        self._parquet_row_cache: dict[Path, tuple[int, int, int | None]] = {}
        self._last_snapshot = StorageSnapshot()
        self._lock = threading.Lock()

    def _dir_bytes(self, root: Path) -> int:
        if not root.exists():
            return 0
        total = 0
        try:
            for dirpath, _, filenames in os.walk(root):
                for fn in filenames:
                    try:
                        total += os.stat(os.path.join(dirpath, fn)).st_size
                    except OSError:
                        pass
        except OSError:
            pass
        return total

    def _cached_parquet_rows(self, path: Path) -> int | None:
        try:
            st = path.stat()
        except OSError:
            return None
        cached = self._parquet_row_cache.get(path)
        if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
        rows = read_parquet_num_rows(path)
        self._parquet_row_cache[path] = (st.st_mtime_ns, st.st_size, rows)
        return rows

    def scan(self, force: bool = False, min_interval_sec: float = 2.5) -> StorageSnapshot:
        now = time.monotonic()
        with self._lock:
            if not force and (now - self._last_snapshot.scanned_at) < min_interval_sec:
                return self._last_snapshot

        today_str = local_date_str()
        snap = StorageSnapshot(scanned_at=now)
        parquet_root = self.data_dir / "parquet"
        staging_dir = self.staging_dir
        scratch_dir = self.scratch_dir

        # 1. Parquet batches + exact row counts
        if parquet_root.exists():
            snap.parquet_bytes = self._dir_bytes(parquet_root)
            exact_rows_total = 0
            exact_ok = True
            batches = 0
            today_rows = 0
            try:
                for child in parquet_root.iterdir():
                    if child.is_dir() and re.fullmatch(r"batch_\d+", child.name):
                        batches += 1
                        mp = child / "matches.parquet"
                        if mp.exists():
                            rows = self._cached_parquet_rows(mp)
                            if rows is None:
                                exact_ok = False
                            else:
                                exact_rows_total += rows
                                try:
                                    if local_date_str(mp.stat().st_mtime) == today_str:
                                        today_rows += rows
                                except OSError:
                                    pass
            except OSError:
                exact_ok = False
            snap.parquet_batches = batches
            snap.parquet_matches = exact_rows_total if (batches > 0 and exact_ok) else (0 if batches == 0 else None)
            snap.parquet_matches_today = today_rows

        # 2. Staging replays
        if staging_dir.exists():
            replay_sizes: list[int] = []
            try:
                for entry in staging_dir.iterdir():
                    if not entry.is_file():
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    snap.staging_bytes += st.st_size
                    if entry.name.endswith(".part"):
                        snap.staging_parts += 1
                    elif is_replay_filename(entry.name):
                        snap.staging_count += 1
                        replay_sizes.append(st.st_size)
                        if local_date_str(st.st_mtime) == today_str:
                            snap.staging_today += 1
            except OSError:
                pass
            if replay_sizes:
                snap.staging_avg_bytes = sum(replay_sizes) / len(replay_sizes)

        # 3. Scratch & other output files
        snap.scratch_bytes = self._dir_bytes(scratch_dir)
        if self.data_dir.exists():
            other = 0
            try:
                for child in self.data_dir.iterdir():
                    if child.name in ("parquet", "staging_replays", "scratch"):
                        continue
                    if child.is_file():
                        try:
                            other += child.stat().st_size
                        except OSError:
                            pass
                    elif child.is_dir():
                        other += self._dir_bytes(child)
            except OSError:
                pass
            snap.other_output_bytes = other

        snap.total_output_bytes = (
            snap.parquet_bytes + snap.staging_bytes + snap.scratch_bytes + snap.other_output_bytes
        )

        # 4. Legacy replays dir (if separate)
        if self.legacy_replays_dir and self.legacy_replays_dir.exists():
            try:
                if self.legacy_replays_dir.resolve() != staging_dir.resolve():
                    for entry in self.legacy_replays_dir.iterdir():
                        if entry.is_file():
                            try:
                                sz = entry.stat().st_size
                            except OSError:
                                continue
                            snap.legacy_replays_bytes += sz
                            if is_replay_filename(entry.name):
                                snap.legacy_replays_count += 1
            except OSError:
                pass

        # 5. Disk capacity (report tighter free space if staging/scratch lives on a separate volume)
        try:
            target = self.data_dir if self.data_dir.exists() else self.data_dir.parent
            du = shutil.disk_usage(target)
            snap.disk_total_bytes = du.total
            snap.disk_used_bytes = du.used
            snap.disk_free_bytes = du.free
            for extra_dir in (self.staging_dir, self.scratch_dir):
                probe = extra_dir if extra_dir.exists() else extra_dir.parent
                if probe.exists():
                    du_extra = shutil.disk_usage(probe)
                    if du_extra.free < snap.disk_free_bytes:
                        snap.disk_total_bytes = du_extra.total
                        snap.disk_used_bytes = du_extra.used
                        snap.disk_free_bytes = du_extra.free
        except OSError:
            pass

        with self._lock:
            self._last_snapshot = snap
        return snap


# ---------------------------------------------------------------------------
# Persistent State & Daily Stats Store
# ---------------------------------------------------------------------------


def load_collector_state(state_path: Path) -> dict[str, Any]:
    """Load persistent collector_state.json."""
    if state_path.exists():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("backfill_cursor", None)
                data.setdefault("high_water_match_id", None)
                data.setdefault("total_downloaded", 0)
                data.setdefault("total_committed", 0)
                return data
        except Exception:
            pass
    return {
        "backfill_cursor": None,
        "high_water_match_id": None,
        "total_downloaded": 0,
        "total_committed": 0,
    }


def save_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_daily_stats_store(stats_path: Path) -> dict[str, Any]:
    if stats_path.exists():
        try:
            data = json.loads(stats_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("daily", {})
                data.setdefault("lifetime", {})
                data.setdefault("pending_gaps", [])
                return data
        except Exception:
            pass
    return {
        "daily": {},
        "lifetime": {
            "games_downloaded": 0,
            "games_committed": 0,
            "cdn_bytes": 0,
            "api_bytes": 0,
            "credits_used": 0,
        },
        "pending_gaps": [],
    }


def ensure_day_bucket(store: dict[str, Any], day_key: str) -> dict[str, Any]:
    daily = store.setdefault("daily", {})
    bucket = daily.get(day_key)
    if not isinstance(bucket, dict):
        bucket = {
            "games_downloaded": 0,
            "games_committed": 0,
            "failed_downloads": 0,
            "cdn_bytes": 0,
            "api_bytes": 0,
            "credits_used": 0,
            "batches_committed": 0,
            "runs": 0,
            "elapsed_sec": 0.0,
        }
        daily[day_key] = bucket
    return bucket


def load_seen_matches(seen_path: Path, data_dir: Path, staging_dir: Path | None = None) -> set[int]:
    seen: set[int] = set()
    if seen_path.exists():
        for line in seen_path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if s.isdigit():
                seen.add(int(s))

    legacy_manifest = REPO_ROOT / "replays" / "manifest.json"
    if legacy_manifest.exists():
        try:
            m = json.loads(legacy_manifest.read_text(encoding="utf-8"))
            for mid_str in (m.get("matches") or {}).keys():
                if str(mid_str).isdigit():
                    seen.add(int(mid_str))
        except Exception:
            pass

    staging_dirs: list[Path] = []
    if staging_dir is not None:
        staging_dirs.append(staging_dir)
    default_staging = data_dir / "staging_replays"
    if all(d != default_staging for d in staging_dirs):
        staging_dirs.append(default_staging)
    for sdir in staging_dirs:
        if sdir.exists():
            for p in sdir.iterdir():
                mid = match_id_from_filename(p.name)
                if mid is not None:
                    seen.add(mid)

    return seen


def record_seen_match(seen_path: Path, match_id: int) -> None:
    seen_path.parent.mkdir(parents=True, exist_ok=True)
    with seen_path.open("a", encoding="utf-8") as f:
        f.write(f"{match_id}\n")


def resolve_match_replay_url(match_id: int, match_data: dict[str, Any]) -> str | None:
    url = match_data.get("replay_url")
    if isinstance(url, str) and url.strip():
        return url.strip()
    return build_replay_url(match_data.get("cluster"), match_id, match_data.get("replay_salt"))


def append_replay_url(
    urls_path: Path,
    match_id: int,
    match_data: dict[str, Any],
    replay_url: str,
    source: str = "opendota_match",
) -> None:
    urls_path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "match_id": int(match_id),
        "cluster": match_data.get("cluster"),
        "replay_salt": match_data.get("replay_salt"),
        "replay_url": replay_url,
        "start_time": match_data.get("start_time"),
        "duration": match_data.get("duration"),
        "source": source,
        "recorded_at": int(time.time()),
    }
    with urls_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


def append_opendota_players(ndjson_path: Path, match_id: int, match_data: dict[str, Any]) -> None:
    ndjson_path.parent.mkdir(parents=True, exist_ok=True)
    players = match_data.get("players") or []
    replay_url = resolve_match_replay_url(match_id, match_data)
    with ndjson_path.open("a", encoding="utf-8") as f:
        for idx, pl in enumerate(players):
            row = {
                "match_id": match_id,
                "slot": pl.get("player_slot", idx),
                "account_id": pl.get("account_id"),
                "hero_id": pl.get("hero_id"),
                "personaname": pl.get("personaname"),
                "party_id": pl.get("party_id"),
                "party_size": pl.get("party_size"),
                "rank_tier": pl.get("rank_tier"),
                "leaver_status": pl.get("leaver_status"),
                "region": match_data.get("region"),
                "cluster": match_data.get("cluster"),
                "replay_salt": match_data.get("replay_salt"),
                "replay_url": replay_url,
                "lobby_type": match_data.get("lobby_type"),
                "patch": match_data.get("patch"),
                "start_time": match_data.get("start_time"),
            }
            f.write(json.dumps(row) + "\n")


# ---------------------------------------------------------------------------
# Telemetry & Live Network Metrics
# ---------------------------------------------------------------------------


@dataclass
class ActiveDownload:
    match_id: int
    total_bytes: int
    downloaded_bytes: int = 0
    started_at: float = field(default_factory=time.monotonic)


class CollectorMetrics:
    """Thread-safe real-time telemetry for games, OpenDota quota, storage, and network."""

    def __init__(
        self,
        mode: str,
        batch_size: int,
        download_workers: int,
        max_age_days: int,
        min_day_reserve: int,
        min_free_gb: float,
        is_paid_key: bool,
        target: int,
        seen_count: int,
        base_today_games: int,
        base_today_bytes: int,
        base_today_credits: int,
        base_lifetime_bytes: int,
        base_committed_fallback: int,
        inferred_today_from_files: int = 0,
    ) -> None:
        self.lock = threading.Lock()
        self.start_mono = time.monotonic()
        self.start_wall = time.time()
        self.mode = mode
        self.batch_size = batch_size
        self.download_workers = download_workers
        self.max_age_days = max_age_days
        self.min_day_reserve = min_day_reserve
        self.min_free_gb = min_free_gb
        self.is_paid_key = is_paid_key
        self.target = target

        self.phase = "INIT"
        self.status_detail = "Initializing..."
        self.stop_reason: str | None = None

        # Games
        self.seen_count = seen_count
        self.base_today_games = base_today_games
        self.inferred_today_from_files = inferred_today_from_files
        self.base_today_bytes = base_today_bytes
        self.base_today_credits = base_today_credits
        self.base_lifetime_bytes = base_lifetime_bytes
        self.base_committed_fallback = base_committed_fallback

        self.downloaded_session = 0
        self.committed_session = 0
        self.batches_committed_session = 0
        self.parse_time_total_sec = 0.0
        self.failed_downloads = 0
        self.cdn_expired_404 = 0
        self.cdn_errors = 0
        self.cdn_corrupt_magic = 0
        self.missing_replay_url = 0
        self.api_match_errors = 0
        self.parsed_ids_scanned = 0
        self.mom_hits_found = 0
        self.mom_hits_fresh = 0
        self.skipped_seen = 0
        self.download_times: deque[float] = deque()

        # Cursors
        self.current_cursor: int | None = None
        self.high_water_match_id: int | None = None
        self.backfill_cursor: int | None = None
        self.pending_gaps_count: int = 0
        self.oldest_match_start_time: int | None = None
        self.newest_match_start_time: int | None = None

        # OpenDota API
        self.daily_limit_est = DEFAULT_DAILY_FREE_QUOTA
        self.minute_limit_est = 1200 if is_paid_key else 60
        self.rem_day: int | None = None
        self.rem_minute: int | None = None
        self.credits_used_session = 0
        self.observed_explorer_cost = 10
        self.api_calls_total = 0
        self.api_calls_parsed = 0
        self.api_calls_explorer = 0
        self.api_calls_matches = 0
        self.api_429_count = 0
        self.api_5xx_count = 0
        self.api_retries = 0
        self.api_bytes_recv = 0
        self.api_latencies_ms: deque[float] = deque(maxlen=250)
        self.api_req_times: deque[float] = deque()
        self.api_credit_events: deque[tuple[float, int]] = deque()
        self.quota_resets_observed = 0

        # Valve CDN Network
        self.cdn_bytes_session = 0
        self.cdn_200_count = 0
        self.cdn_retries = 0
        self.cdn_chunk_samples: deque[tuple[float, int]] = deque()
        self.cdn_ttfb_ms: deque[float] = deque(maxlen=250)
        self.cdn_file_durations_s: deque[float] = deque(maxlen=250)
        self.cdn_file_sizes_bytes: deque[int] = deque(maxlen=500)
        self.active_downloads: dict[int, ActiveDownload] = {}
        self.peak_speed_bps = 0.0
        self.speed_history_bps: deque[float] = deque(maxlen=36)
        self._last_spark_sample_t = self.start_mono

        # Host NIC (psutil)
        self._nic_start = self._read_nic()
        self._nic_prev = self._nic_start
        self._nic_prev_t = self.start_mono
        self.nic_rx_bps = 0.0
        self.nic_tx_bps = 0.0
        self.nic_rx_session = 0
        self.nic_tx_session = 0
        self.nic_err_delta = 0
        self.nic_drop_delta = 0

        # Recent event feed
        self.events: deque[tuple[str, str, str]] = deque(maxlen=10)

    @staticmethod
    def _read_nic() -> Any:
        if psutil is None:
            return None
        try:
            return psutil.net_io_counters()
        except Exception:
            return None

    def log(self, message: str, level: str = "info") -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        with self.lock:
            self.events.append((ts, level, message))

    def set_phase(self, phase: str, detail: str = "") -> None:
        with self.lock:
            self.phase = phase
            if detail:
                self.status_detail = detail

    def set_detail(self, detail: str) -> None:
        with self.lock:
            self.status_detail = detail

    def record_api_response(
        self,
        endpoint: str,
        latency_ms: float,
        bytes_recv: int,
        credit_cost: int,
        rem_minute: int | None,
        rem_day: int | None,
        status_code: int,
    ) -> None:
        now = time.monotonic()
        with self.lock:
            self.api_calls_total += 1
            if endpoint == "parsedMatches":
                self.api_calls_parsed += 1
            elif endpoint == "explorer":
                self.api_calls_explorer += 1
            elif endpoint == "matches":
                self.api_calls_matches += 1

            self.api_latencies_ms.append(latency_ms)
            self.api_bytes_recv += bytes_recv
            self.api_req_times.append(now)

            if status_code == 429:
                self.api_429_count += 1
            elif status_code >= 500:
                self.api_5xx_count += 1

            if rem_minute is not None:
                self.rem_minute = rem_minute
                if rem_minute > self.minute_limit_est:
                    self.minute_limit_est = rem_minute

            if rem_day is not None:
                prev_day = self.rem_day
                if prev_day is not None and rem_day > prev_day + 50:
                    self.quota_resets_observed += 1
                self.rem_day = rem_day
                if rem_day > self.daily_limit_est:
                    self.daily_limit_est = rem_day

            if credit_cost > 0:
                self.credits_used_session += credit_cost
                self.api_credit_events.append((now, credit_cost))

    def start_cdn_download(self, match_id: int, total_bytes: int, ttfb_ms: float) -> None:
        with self.lock:
            self.cdn_ttfb_ms.append(ttfb_ms)
            self.active_downloads[match_id] = ActiveDownload(
                match_id=match_id,
                total_bytes=total_bytes,
                downloaded_bytes=0,
            )

    def record_cdn_chunk(self, match_id: int, chunk_bytes: int) -> None:
        now = time.monotonic()
        with self.lock:
            self.cdn_bytes_session += chunk_bytes
            self.cdn_chunk_samples.append((now, chunk_bytes))
            active = self.active_downloads.get(match_id)
            if active is not None:
                active.downloaded_bytes += chunk_bytes

    def finish_cdn_download(
        self,
        match_id: int,
        ok: bool,
        file_bytes: int = 0,
        duration_s: float = 0.0,
        expired_404: bool = False,
        corrupt_magic: bool = False,
    ) -> None:
        now = time.monotonic()
        with self.lock:
            self.active_downloads.pop(match_id, None)
            if ok:
                self.downloaded_session += 1
                self.cdn_200_count += 1
                self.download_times.append(now)
                if file_bytes > 0:
                    self.cdn_file_sizes_bytes.append(file_bytes)
                if duration_s > 0:
                    self.cdn_file_durations_s.append(duration_s)
            else:
                self.failed_downloads += 1
                if expired_404:
                    self.cdn_expired_404 += 1
                elif corrupt_magic:
                    self.cdn_corrupt_magic += 1
                else:
                    self.cdn_errors += 1

    def _prune_windows_locked(self, now: float) -> None:
        cutoff_60 = now - 60.0
        while self.download_times and self.download_times[0] < cutoff_60:
            self.download_times.popleft()
        while self.api_req_times and self.api_req_times[0] < cutoff_60:
            self.api_req_times.popleft()
        while self.api_credit_events and self.api_credit_events[0][0] < cutoff_60:
            self.api_credit_events.popleft()
        cutoff_35 = now - 35.0
        while self.cdn_chunk_samples and self.cdn_chunk_samples[0][0] < cutoff_35:
            self.cdn_chunk_samples.popleft()

    def sample_rates(self) -> dict[str, Any]:
        """Compute rolling throughput, game rate, latencies, and host NIC deltas."""
        now = time.monotonic()
        nic_now = self._read_nic()

        with self.lock:
            self._prune_windows_locked(now)
            elapsed = max(0.001, now - self.start_mono)

            # CDN rolling 5s & 30s speed
            rate_denom = max(1.0, elapsed)
            w5 = min(5.0, rate_denom)
            w30 = min(30.0, rate_denom)
            t5 = now - 5.0
            t30 = now - 30.0
            b5 = sum(b for ts, b in self.cdn_chunk_samples if ts >= t5)
            b30 = sum(b for ts, b in self.cdn_chunk_samples if ts >= t30)
            speed_5s = b5 / w5
            speed_30s = b30 / w30
            speed_avg = self.cdn_bytes_session / rate_denom

            if speed_5s > self.peak_speed_bps:
                self.peak_speed_bps = speed_5s

            if (now - self._last_spark_sample_t) >= 1.0:
                self.speed_history_bps.append(speed_5s)
                self._last_spark_sample_t = now

            # Host NIC rate
            if nic_now is not None and self._nic_start is not None and self._nic_prev is not None:
                dt_nic = now - self._nic_prev_t
                if dt_nic >= 0.4:
                    self.nic_rx_bps = max(0.0, (nic_now.bytes_recv - self._nic_prev.bytes_recv) / dt_nic)
                    self.nic_tx_bps = max(0.0, (nic_now.bytes_sent - self._nic_prev.bytes_sent) / dt_nic)
                    self._nic_prev = nic_now
                    self._nic_prev_t = now
                self.nic_rx_session = max(0, nic_now.bytes_recv - self._nic_start.bytes_recv)
                self.nic_tx_session = max(0, nic_now.bytes_sent - self._nic_start.bytes_sent)
                self.nic_err_delta = max(
                    0,
                    (nic_now.errin - self._nic_start.errin) + (nic_now.errout - self._nic_start.errout),
                )
                self.nic_drop_delta = max(
                    0,
                    (nic_now.dropin - self._nic_start.dropin) + (nic_now.dropout - self._nic_start.dropout),
                )

            # Game rates
            win60 = min(60.0, rate_denom)
            games_per_sec_60s = len(self.download_times) / win60
            games_per_min_60s = games_per_sec_60s * 60.0
            games_per_sec_avg = self.downloaded_session / rate_denom
            games_per_min_avg = games_per_sec_avg * 60.0

            # API rates
            req_per_min_60s = (len(self.api_req_times) / win60) * 60.0
            credits_60s = sum(c for _, c in self.api_credit_events)
            credits_per_min_60s = (credits_60s / win60) * 60.0
            credits_per_min_avg = (self.credits_used_session / rate_denom) * 60.0

            # ETA to daily quota exhaustion
            eta_quota_s: float | None = None
            if not self.is_paid_key and self.rem_day is not None:
                usable_credits = max(0, self.rem_day - self.min_day_reserve)
                rate_cpm = credits_per_min_60s if credits_per_min_60s >= 5.0 else credits_per_min_avg
                if usable_credits == 0:
                    eta_quota_s = 0.0
                elif rate_cpm > 0.1:
                    eta_quota_s = (usable_credits / rate_cpm) * 60.0

            # Today's games (max of tracked daily counter + session vs inferred file count)
            tracked_today_games = self.base_today_games + self.downloaded_session
            today_games = max(tracked_today_games, self.inferred_today_from_files + self.downloaded_session)

            # Latencies
            api_lat_last = self.api_latencies_ms[-1] if self.api_latencies_ms else None
            api_lat_avg = (
                sum(self.api_latencies_ms) / len(self.api_latencies_ms) if self.api_latencies_ms else None
            )
            api_lat_p95 = percentile(self.api_latencies_ms, 95.0)

            cdn_ttfb_avg = sum(self.cdn_ttfb_ms) / len(self.cdn_ttfb_ms) if self.cdn_ttfb_ms else None
            cdn_ttfb_p95 = percentile(self.cdn_ttfb_ms, 95.0)
            cdn_file_avg_s = (
                sum(self.cdn_file_durations_s) / len(self.cdn_file_durations_s)
                if self.cdn_file_durations_s
                else None
            )
            avg_replay_bytes = (
                sum(self.cdn_file_sizes_bytes) / len(self.cdn_file_sizes_bytes)
                if self.cdn_file_sizes_bytes
                else 0.0
            )

            cdn_attempts = self.cdn_200_count + self.failed_downloads
            cdn_success_pct = (100.0 * self.cdn_200_count / cdn_attempts) if cdn_attempts > 0 else 100.0
            credits_per_game = (
                self.credits_used_session / self.downloaded_session if self.downloaded_session > 0 else None
            )

            return {
                "elapsed": elapsed,
                "phase": self.phase,
                "status_detail": self.status_detail,
                "stop_reason": self.stop_reason,
                "seen_count": self.seen_count,
                "downloaded_session": self.downloaded_session,
                "today_games": today_games,
                "committed_session": self.committed_session,
                "batches_committed_session": self.batches_committed_session,
                "parse_time_total_sec": self.parse_time_total_sec,
                "failed_downloads": self.failed_downloads,
                "cdn_expired_404": self.cdn_expired_404,
                "cdn_errors": self.cdn_errors,
                "cdn_corrupt_magic": self.cdn_corrupt_magic,
                "missing_replay_url": self.missing_replay_url,
                "api_match_errors": self.api_match_errors,
                "parsed_ids_scanned": self.parsed_ids_scanned,
                "mom_hits_found": self.mom_hits_found,
                "mom_hits_fresh": self.mom_hits_fresh,
                "skipped_seen": self.skipped_seen,
                "games_per_sec_60s": games_per_sec_60s,
                "games_per_min_60s": games_per_min_60s,
                "games_per_sec_avg": games_per_sec_avg,
                "games_per_min_avg": games_per_min_avg,
                "credits_per_game": credits_per_game,
                "current_cursor": self.current_cursor,
                "high_water_match_id": self.high_water_match_id,
                "backfill_cursor": self.backfill_cursor,
                "pending_gaps_count": self.pending_gaps_count,
                "oldest_match_start_time": self.oldest_match_start_time,
                "newest_match_start_time": self.newest_match_start_time,
                "daily_limit_est": self.daily_limit_est,
                "minute_limit_est": self.minute_limit_est,
                "rem_day": self.rem_day,
                "rem_minute": self.rem_minute,
                "credits_used_session": self.credits_used_session,
                "today_credits": self.base_today_credits + self.credits_used_session,
                "observed_explorer_cost": self.observed_explorer_cost,
                "api_calls_total": self.api_calls_total,
                "api_calls_parsed": self.api_calls_parsed,
                "api_calls_explorer": self.api_calls_explorer,
                "api_calls_matches": self.api_calls_matches,
                "api_429_count": self.api_429_count,
                "api_5xx_count": self.api_5xx_count,
                "api_retries": self.api_retries,
                "api_bytes_recv": self.api_bytes_recv,
                "req_per_min_60s": req_per_min_60s,
                "credits_per_min_60s": credits_per_min_60s,
                "credits_per_min_avg": credits_per_min_avg,
                "eta_quota_s": eta_quota_s,
                "quota_resets_observed": self.quota_resets_observed,
                "cdn_bytes_session": self.cdn_bytes_session,
                "today_bytes": self.base_today_bytes + self.cdn_bytes_session + self.api_bytes_recv,
                "lifetime_bytes": self.base_lifetime_bytes + self.cdn_bytes_session + self.api_bytes_recv,
                "speed_5s": speed_5s,
                "speed_30s": speed_30s,
                "speed_avg": speed_avg,
                "peak_speed_bps": self.peak_speed_bps,
                "speed_history_bps": list(self.speed_history_bps),
                "api_lat_last": api_lat_last,
                "api_lat_avg": api_lat_avg,
                "api_lat_p95": api_lat_p95,
                "cdn_ttfb_avg": cdn_ttfb_avg,
                "cdn_ttfb_p95": cdn_ttfb_p95,
                "cdn_file_avg_s": cdn_file_avg_s,
                "avg_replay_bytes": avg_replay_bytes,
                "cdn_200_count": self.cdn_200_count,
                "cdn_retries": self.cdn_retries,
                "cdn_success_pct": cdn_success_pct,
                "active_downloads": [
                    (ad.match_id, ad.downloaded_bytes, ad.total_bytes)
                    for ad in self.active_downloads.values()
                ],
                "nic_available": self._nic_start is not None,
                "nic_rx_bps": self.nic_rx_bps,
                "nic_tx_bps": self.nic_tx_bps,
                "nic_rx_session": self.nic_rx_session,
                "nic_tx_session": self.nic_tx_session,
                "nic_err_delta": self.nic_err_delta,
                "nic_drop_delta": self.nic_drop_delta,
                "events": list(self.events),
            }


# ---------------------------------------------------------------------------
# Interruptible sleep helper
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Smart OpenDota Client
# ---------------------------------------------------------------------------


class SmartOpenDotaClient:
    """Header-aware OpenDota HTTP client that maximizes daily & per-minute throughput."""

    def __init__(
        self,
        metrics: CollectorMetrics,
        stop_event: threading.Event,
        api_key: str | None = None,
        min_day_reserve: int = 2,
        max_cpm: float | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.metrics = metrics
        self.stop_event = stop_event
        self.api_key = api_key or os.getenv("OPENDOTA_API_KEY")
        self.min_day_reserve = max(0, min_day_reserve)
        self.timeout = timeout
        self.max_cpm = max_cpm if max_cpm is not None else (1200.0 if self.api_key else 58.0)

        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})

        self.rem_minute: int | None = None
        self.rem_day: int | None = None
        self.observed_explorer_cost: int = 10
        self._last_req_start: float = 0.0
        self._last_req_cost: int = 1

    def has_daily_budget(self, needed: int = 1) -> bool:
        if self.api_key:
            return True
        if self.rem_day is None:
            return True
        return (self.rem_day - needed) >= self.min_day_reserve

    def usable_daily_credits(self) -> int | None:
        if self.api_key or self.rem_day is None:
            return None
        return max(0, self.rem_day - self.min_day_reserve)

    def _pace_before_request(self, cost: int) -> None:
        if self.stop_event.is_set():
            raise StopRequested()

        # Check minute bucket header first
        if not self.api_key and self.rem_minute is not None and self.rem_minute <= max(2, cost + 1):
            sleep_sec = compute_minute_reset_sleep()
            prev_phase = self.metrics.phase
            self.metrics.set_phase("COOLDOWN", f"Minute limit ({self.rem_minute} left) — cooling {sleep_sec:.0f}s")
            self.metrics.log(
                f"Minute bucket low (rem_min={self.rem_minute}, rem_day={self.rem_day}) — sleeping {sleep_sec:.1f}s",
                "warn",
            )
            ok = interruptible_sleep(
                sleep_sec,
                self.stop_event,
                on_tick=lambda rem: self.metrics.set_detail(f"Minute bucket reset in {rem:.1f}s..."),
            )
            self.metrics.set_phase(prev_phase)
            if not ok:
                raise StopRequested()
            self.rem_minute = 58
            self._last_req_start = time.monotonic()
            self._last_req_cost = 0
            return

        # Smooth wall-clock interval pacing (accounts for HTTP RTT so we reach full ~58 req/min!)
        wait = compute_pacing_wait(self._last_req_start, self._last_req_cost, self.max_cpm)
        if wait > 0.01:
            if not interruptible_sleep(wait, self.stop_event):
                raise StopRequested()

    def get_json(
        self,
        path: str,
        endpoint_tag: str,
        params: dict[str, Any] | None = None,
        expected_cost: int = 1,
        max_attempts: int = 8,
    ) -> Any:
        url = f"{BASE_URL}{path}"
        req_params = dict(params or {})
        if self.api_key:
            req_params["api_key"] = self.api_key

        net_delays = (3.0, 6.0, 12.0, 20.0, 30.0, 45.0, 60.0)
        attempts = max(1, max_attempts)
        for attempt in range(1, attempts + 1):
            if self.stop_event.is_set():
                raise StopRequested()
            if not self.has_daily_budget(expected_cost):
                raise DailyQuotaReached(
                    f"Daily quota maxed (rem_day={self.rem_day}, reserve={self.min_day_reserve})"
                )

            self._pace_before_request(expected_cost)
            self._last_req_start = time.monotonic()
            t0 = self._last_req_start

            try:
                resp = self.session.get(url, params=req_params, timeout=self.timeout)
            except requests.RequestException as exc:
                if attempt >= attempts:
                    raise
                wait = net_delays[min(attempt - 1, len(net_delays) - 1)]
                with self.metrics.lock:
                    self.metrics.api_retries += 1
                self.metrics.log(f"OpenDota network error ({path}): {exc} — retry in {wait:.0f}s", "warn")
                if not interruptible_sleep(wait, self.stop_event):
                    raise StopRequested()
                continue

            latency_ms = (time.monotonic() - t0) * 1000.0
            payload_bytes = len(resp.content)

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
                    with self.metrics.lock:
                        self.metrics.observed_explorer_cost = actual_cost
            else:
                if prev_day is not None and self.rem_day is not None and self.rem_day > prev_day + 50:
                    self.metrics.log(
                        f"OpenDota UTC daily quota reset detected! rem_day jumped {prev_day} -> {self.rem_day}",
                        "ok",
                    )
                actual_cost = expected_cost

            self._last_req_cost = max(1, actual_cost)
            self.metrics.record_api_response(
                endpoint=endpoint_tag,
                latency_ms=latency_ms,
                bytes_recv=payload_bytes,
                credit_cost=actual_cost,
                rem_minute=self.rem_minute,
                rem_day=self.rem_day,
                status_code=resp.status_code,
            )

            if resp.status_code == 429:
                if not self.has_daily_budget(expected_cost) or (
                    self.rem_day is not None and self.rem_day <= self.min_day_reserve
                ):
                    raise DailyQuotaReached(
                        f"OpenDota daily quota exhausted (HTTP 429, rem_day={self.rem_day})"
                    )
                if attempt >= attempts:
                    resp.raise_for_status()
                wait = 12.0 * min(attempt, 4)
                with self.metrics.lock:
                    self.metrics.api_retries += 1
                self.metrics.log(
                    f"HTTP 429 on {path} (rem_min={self.rem_minute}, rem_day={self.rem_day}) — sleeping {wait:.0f}s",
                    "warn",
                )
                if not interruptible_sleep(wait, self.stop_event):
                    raise StopRequested()
                continue

            if resp.status_code >= 500:
                if attempt >= min(5, attempts):
                    resp.raise_for_status()
                wait = 3.0 * attempt
                with self.metrics.lock:
                    self.metrics.api_retries += 1
                self.metrics.log(f"HTTP {resp.status_code} on {path} — retry in {wait:.0f}s", "warn")
                if not interruptible_sleep(wait, self.stop_event):
                    raise StopRequested()
                continue

            resp.raise_for_status()
            return resp.json()

        raise RuntimeError(f"Failed GET {path} after retries")

    def get_parsed_matches_page(
        self,
        less_than_match_id: int | None = None,
        max_attempts: int = 8,
    ) -> list[int]:
        params = {"less_than_match_id": less_than_match_id} if less_than_match_id is not None else {}
        rows = self.get_json(
            "/parsedMatches",
            endpoint_tag="parsedMatches",
            params=params,
            expected_cost=1,
            max_attempts=max_attempts,
        )
        return [int(r["match_id"]) for r in rows if "match_id" in r]

    def query_mom_in_range(
        self,
        min_id: int,
        max_id: int,
        min_duration: int,
        max_age_days: int,
    ) -> list[dict[str, Any]]:
        cutoff_ts = int(time.time()) - max_age_days * 86400
        sql = (
            f"SELECT match_id, start_time, duration, radiant_win, cluster "
            f"FROM public_matches "
            f"WHERE game_mode = {GAME_MODE_MOM} "
            f"  AND match_id BETWEEN {min_id} AND {max_id} "
            f"  AND duration >= {min_duration} "
            f"  AND start_time >= {cutoff_ts}"
        )
        data = self.get_json(
            "/explorer",
            endpoint_tag="explorer",
            params={"sql": sql},
            expected_cost=self.observed_explorer_cost,
        )
        if data.get("err"):
            raise RuntimeError(f"Explorer error: {data['err']}")
        return data.get("rows") or []

    def get_match(self, match_id: int) -> dict[str, Any]:
        return self.get_json(f"/matches/{match_id}", endpoint_tag="matches", expected_cost=1)


# ---------------------------------------------------------------------------
# Instrumented Valve CDN Downloader (connection-pooled + real-time byte stats)
# ---------------------------------------------------------------------------


class ValveCDNDownloader:
    """Thread-safe, connection-pooled Valve replay downloader with live chunk telemetry."""

    def __init__(self, metrics: CollectorMetrics, stop_event: threading.Event, timeout: float = 60.0) -> None:
        self.metrics = metrics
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
    ) -> tuple[int, bool, str, int]:
        """Download replay atomically (.part -> rename), validating magic bytes.

        Returns (match_id, ok, info_or_error, file_size_bytes).
        """
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if out_path.exists():
            try:
                detect_replay_codec(out_path)
                sz = out_path.stat().st_size
                self.metrics.finish_cdn_download(match_id, ok=True, file_bytes=sz, duration_s=0.0)
                return (match_id, True, "already-staged", sz)
            except Exception:
                out_path.unlink(missing_ok=True)

        tmp_path = out_path.with_name(out_path.name + ".part")
        last_err = ""
        expired_404 = False
        corrupt_magic = False

        for attempt in range(1, max_attempts + 1):
            t_req = time.monotonic()
            downloaded = 0
            try:
                with self._session().get(replay_url, stream=True, timeout=self.timeout) as resp:
                    if resp.status_code in (404, 410):
                        expired_404 = True
                        last_err = f"HTTP {resp.status_code} (expired on Valve CDN)"
                        break
                    resp.raise_for_status()
                    ttfb_ms = (time.monotonic() - t_req) * 1000.0
                    cl = resp.headers.get("Content-Length", "")
                    total_bytes = int(cl) if cl.isdigit() else 0
                    self.metrics.start_cdn_download(match_id, total_bytes, ttfb_ms)

                    with tmp_path.open("wb") as f:
                        for chunk in resp.iter_content(chunk_size=256 * 1024):
                            if not chunk:
                                continue
                            f.write(chunk)
                            n = len(chunk)
                            downloaded += n
                            self.metrics.record_cdn_chunk(match_id, n)

                try:
                    codec = detect_replay_codec(tmp_path)
                except ValueError as exc:
                    corrupt_magic = True
                    last_err = str(exc)
                    tmp_path.unlink(missing_ok=True)
                    if attempt < max_attempts:
                        with self.metrics.lock:
                            self.metrics.cdn_retries += 1
                        time.sleep(1.5 * attempt)
                        continue
                    break

                tmp_path.replace(out_path)
                dur = time.monotonic() - t_req
                self.metrics.finish_cdn_download(match_id, ok=True, file_bytes=downloaded, duration_s=dur)
                return (match_id, True, codec, downloaded)

            except Exception as exc:
                tmp_path.unlink(missing_ok=True)
                with self.metrics.lock:
                    self.metrics.active_downloads.pop(match_id, None)
                last_err = str(exc)
                if attempt < max_attempts and not self.stop_event.is_set():
                    with self.metrics.lock:
                        self.metrics.cdn_retries += 1
                    time.sleep(2.0 * attempt)
                    continue
                break

        tmp_path.unlink(missing_ok=True)
        self.metrics.finish_cdn_download(
            match_id,
            ok=False,
            expired_404=expired_404,
            corrupt_magic=corrupt_magic,
        )
        return (match_id, False, last_err, 0)


# ---------------------------------------------------------------------------
# Rolling Parquet Batch Commit (streamed silently into dashboard events)
# ---------------------------------------------------------------------------


EST_SCRATCH_BYTES_PER_REPLAY = 65 * 1024 * 1024  # ~30-40 MB NDJSON + DuckDB sort headroom
MIN_PARSE_FREE_BYTES = int(1.0 * (1024**3))  # Refuse parsing if < 1.0 GB free
PARSE_OS_HEADROOM_BYTES = int(0.75 * (1024**3))


def choose_safe_parse_batch_size(requested_batch_size: int, staged: int, free_bytes: int) -> int:
    """Cap run_batch.py chunk size so temporary NDJSON scratch fits comfortably on disk."""
    target = max(1, min(requested_batch_size, staged))
    if free_bytes <= 0:
        return target
    if free_bytes < MIN_PARSE_FREE_BYTES:
        return 0
    usable_scratch = max(0.0, (free_bytes - PARSE_OS_HEADROOM_BYTES) * 0.50)
    safe_cap = max(5, int(usable_scratch // EST_SCRATCH_BYTES_PER_REPLAY))
    return min(target, safe_cap)


def commit_staged_batch(
    staging_dir: Path,
    data_dir: Path,
    batch_size: int,
    parse_threads: int,
    delete_replays: bool,
    metrics: CollectorMetrics,
    storage: StorageMonitor,
    on_progress: Callable[[], None] | None = None,
    scratch_dir: Path | None = None,
) -> int:
    staged = count_staged_replays(staging_dir)
    if staged == 0:
        return 0

    disk_now = storage.scan(force=True)
    effective_batch_size = choose_safe_parse_batch_size(
        requested_batch_size=batch_size,
        staged=staged,
        free_bytes=disk_now.disk_free_bytes,
    )
    if effective_batch_size <= 0:
        raise RuntimeError(
            f"Refusing to parse {staged} staged replay(s): only {fmt_bytes(disk_now.disk_free_bytes)} free on disk "
            f"(need >= {fmt_bytes(MIN_PARSE_FREE_BYTES)} for temporary NDJSON scratch)."
        )

    sub_batches = (staged + effective_batch_size - 1) // effective_batch_size
    prev_phase = metrics.phase
    if effective_batch_size < staged:
        metrics.set_phase(
            "PARSING",
            f"Committing {staged} replays in {sub_batches} disk-safe sub-batches (size={effective_batch_size})...",
        )
        metrics.log(
            f"Disk-safe commit: {staged} replays -> {sub_batches} sub-batch(es) of {effective_batch_size} "
            f"(free={fmt_bytes(disk_now.disk_free_bytes)})",
            "info",
        )
    else:
        metrics.set_phase("PARSING", f"Committing {staged} replays -> Parquet batch...")
        metrics.log(f"Starting Parquet commit for {staged} staged replay(s)...", "info")

    cmd = [
        sys.executable,
        str(REPO_ROOT / "pipeline" / "run_batch.py"),
        "--replays-dir",
        str(staging_dir),
        "--data-dir",
        str(data_dir),
        "--batch-size",
        str(effective_batch_size),
        "--threads",
        str(parse_threads),
    ]
    if scratch_dir is not None:
        cmd.extend(["--scratch-dir", str(scratch_dir)])
    if delete_replays:
        cmd.append("--delete-replays")

    t0 = time.monotonic()
    tail_lines: deque[str] = deque(maxlen=25)
    committed_sub_batches = 0
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    assert proc.stdout is not None
    for raw_line in proc.stdout:
        line = raw_line.strip()
        if not line:
            continue
        tail_lines.append(line)
        metrics.set_detail(f"run_batch: {line[:78]}")
        if line.startswith("Committed "):
            committed_sub_batches += 1
            metrics.log(line, "ok")
        elif line.startswith("Deleted "):
            metrics.log(line, "ok")
        if on_progress is not None:
            on_progress()

    rc = proc.wait()
    elapsed = time.monotonic() - t0
    if rc != 0:
        err_tail = "\n".join(tail_lines)
        metrics.set_phase(prev_phase)
        storage.scan(force=True)
        raise RuntimeError(f"run_batch.py failed (exit {rc}):\n{err_tail}")

    if delete_replays:
        od_file = staging_dir / "opendota_players.ndjson"
        if od_file.exists() and count_staged_replays(staging_dir) == 0:
            od_file.unlink(missing_ok=True)

    with metrics.lock:
        metrics.committed_session += staged
        metrics.batches_committed_session += max(1, committed_sub_batches)
        metrics.parse_time_total_sec += elapsed

    storage.scan(force=True)
    metrics.log(f"Batch committed: {staged} replays in {elapsed:.1f}s", "ok")
    metrics.set_phase(prev_phase, "Resuming collection...")
    return staged


# ---------------------------------------------------------------------------
# Lockfile protection (avoid racing another collector on the same data_dir)
# ---------------------------------------------------------------------------


def pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


CONFLICTING_SCRIPTS = ("daily_collector.py", "run_batch.py")


def _extract_data_dir_arg(cmdline: Sequence[str], cwd: Path | None) -> Path:
    raw: str | None = None
    for i, arg in enumerate(cmdline):
        if arg == "--data-dir" and i + 1 < len(cmdline):
            raw = cmdline[i + 1]
            break
        if arg.startswith("--data-dir="):
            raw = arg.split("=", 1)[1]
            break
    base = cwd if cwd is not None else REPO_ROOT
    p = Path(raw) if raw is not None else Path("output")
    try:
        return (p if p.is_absolute() else (base / p)).resolve()
    except OSError:
        return p


def _cmdline_is_conflicting(
    cmdline: Sequence[str],
    cwd: Path | None,
    target_data_dir: Path,
    extra_scratch_dir: Path | None = None,
) -> bool:
    if not cmdline:
        return False
    if any(flag in cmdline for flag in ("--stats-only", "--help", "-h")):
        return False

    exe_name = Path(cmdline[0]).name.lower()
    # Direct Python collector / batch scripts
    if exe_name.startswith("python"):
        script_match = next(
            (arg for arg in cmdline[1:] if not arg.startswith("-") and Path(arg).name in CONFLICTING_SCRIPTS),
            None,
        )
        if script_match is not None:
            proc_data_dir = _extract_data_dir_arg(cmdline, cwd)
            return proc_data_dir == target_data_dir

    # Java MomParser writing into <target_data_dir>/scratch/ or custom scratch_dir
    scratch_prefixes = [str((target_data_dir / "scratch").resolve())]
    if extra_scratch_dir is not None:
        resolved_extra = str(extra_scratch_dir.resolve())
        if resolved_extra not in scratch_prefixes:
            scratch_prefixes.append(resolved_extra)
    if "mom-parser" in " ".join(cmdline) and any(
        prefix in arg for prefix in scratch_prefixes for arg in cmdline
    ):
        return True

    return False


def find_conflicting_processes(data_dir: Path, scratch_dir: Path | None = None) -> list[tuple[int, str]]:
    """Detect any live daily_collector.py, run_batch.py, or mom-parser using data_dir."""
    my_pid = os.getpid()
    target_dir = data_dir.resolve()
    conflicts: list[tuple[int, str]] = []

    if psutil is not None:
        for proc in psutil.process_iter(["pid", "cmdline", "cwd"]):
            try:
                pid = int(proc.info["pid"])
                if pid == my_pid:
                    continue
                cmdline = proc.info.get("cmdline") or []
                if not cmdline:
                    continue
                cwd_raw = proc.info.get("cwd")
                cwd = Path(cwd_raw) if cwd_raw else None
                if _cmdline_is_conflicting(cmdline, cwd, target_dir, extra_scratch_dir=scratch_dir):
                    conflicts.append((pid, " ".join(cmdline)))
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
            except Exception:
                continue
        return conflicts

    # POSIX ps fallback when psutil is unavailable
    try:
        out = subprocess.check_output(["ps", "-eo", "pid=,args="], text=True)
        for line in out.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            pid = int(parts[0])
            if pid == my_pid:
                continue
            cmdline = parts[1].split()
            if _cmdline_is_conflicting(cmdline, None, target_dir, extra_scratch_dir=scratch_dir):
                conflicts.append((pid, parts[1]))
    except Exception:
        pass
    return conflicts


class DataDirLock:
    def __init__(self, data_dir: Path, force: bool = False, scratch_dir: Path | None = None) -> None:
        self.data_dir = data_dir
        self.lock_path = data_dir / ".daily_collector.lock"
        self.force = force
        self.scratch_dir = scratch_dir
        self.acquired = False

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.force:
            # 1. Check .daily_collector.lock from another daily_collector.py
            if self.lock_path.exists():
                try:
                    info = json.loads(self.lock_path.read_text(encoding="utf-8"))
                    old_pid = int(info.get("pid", 0))
                    if old_pid != os.getpid() and pid_is_alive(old_pid):
                        raise SystemExit(
                            f"Refusing to start: another daily_collector.py (PID {old_pid}) is already using {self.data_dir.resolve()}.\n"
                            "Stop it first (Ctrl+C in that tab), monitor read-only with --stats-only, or pass --force to override."
                        )
                except SystemExit:
                    raise
                except Exception:
                    pass

            # 2. Check live run_batch.py / daily_collector.py / mom-parser targeting this data_dir
            conflicts = find_conflicting_processes(self.data_dir, scratch_dir=self.scratch_dir)
            if conflicts:
                lines = "\n".join(f"  - PID {pid}: {cmd}" for pid, cmd in conflicts)
                raise SystemExit(
                    f"Refusing to start: conflicting pipeline process(es) already running against {self.data_dir.resolve()}:\n"
                    f"{lines}\n"
                    "Stop them first (Ctrl+C in that tab), monitor read-only with --stats-only, or pass --force to override."
                )

        payload = {"pid": os.getpid(), "started_at": datetime.now().isoformat()}
        self.lock_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        self.acquired = True

    def release(self) -> None:
        if self.acquired:
            self.lock_path.unlink(missing_ok=True)
            self.acquired = False


# ---------------------------------------------------------------------------
# Dashboard Renderer (Rich Live UI + Plain-Text Fallback)
# ---------------------------------------------------------------------------


def build_rich_dashboard(
    metrics: CollectorMetrics,
    storage: StorageMonitor,
    state: dict[str, Any],
    stats_only: bool = False,
    console_width: int = 120,
) -> Any:
    snap = metrics.sample_rates()
    disk = storage.scan(force=stats_only)

    # Compute ground-truth total dataset games
    committed_total = (
        disk.parquet_matches
        if disk.parquet_matches is not None
        else int(state.get("total_committed", metrics.base_committed_fallback))
    )
    total_games = committed_total + disk.staging_count
    today_games = max(snap["today_games"], disk.parquet_matches_today + disk.staging_today)

    # Header bar
    phase_colors = {
        "SWEEP": "bold cyan",
        "GAPS": "bold blue",
        "BACKFILL": "bold magenta",
        "PARSING": "bold yellow",
        "COOLDOWN": "bold orange1",
        "WATCHING": "bold green",
        "STOPPING": "bold red",
        "DONE": "bold green",
        "STATS": "bold cyan",
    }
    p_style = phase_colors.get(snap["phase"], "bold white")
    header = Text()
    header.append("MIDWAY OF MADNESS ", style="bold white")
    header.append("Daily Max Collector  ", style="cyan")
    header.append(f"[{snap['phase']}]", style=p_style)
    header.append(f"  mode={metrics.mode}", style="dim")
    if not stats_only:
        header.append(f"  elapsed={fmt_duration(snap['elapsed'])}", style="white")
        header.append("  (Ctrl+C commits cleanly)", style="dim")
    header.append(f"\n{snap['status_detail']}", style="italic dim")

    # ---- Panel 1: Games & Throughput ----
    g_tbl = Table.grid(expand=True, padding=(0, 1))
    g_tbl.add_column(style="dim", ratio=5)
    g_tbl.add_column(justify="right", ratio=7)

    g_tbl.add_row("Total Games (Dataset)", Text(f"{total_games:,}", style="bold green"))
    g_tbl.add_row(
        "  Parquet / Staged",
        f"{committed_total:,} ({disk.parquet_batches} batches) + {disk.staging_count:,} staged",
    )
    g_tbl.add_row("Seen Match IDs", f"{snap['seen_count']:,}")
    g_tbl.add_row(
        f"Today ({local_date_str()})",
        Text(f"{today_games:,}  (sess: +{snap['downloaded_session']:,})", style="bold cyan"),
    )
    if not stats_only:
        g_tbl.add_row(
            "Games / sec (60s | avg)",
            Text(
                f"{snap['games_per_sec_60s']:.3f}/s  |  {snap['games_per_sec_avg']:.3f}/s",
                style="bold white",
            ),
        )
        g_tbl.add_row(
            "Games / min (60s | avg)",
            f"{snap['games_per_min_60s']:.1f}/m  |  {snap['games_per_min_avg']:.1f}/m",
        )
        hit_pct = (
            (100.0 * snap["mom_hits_found"] / snap["parsed_ids_scanned"])
            if snap["parsed_ids_scanned"] > 0
            else 0.0
        )
        fresh_pct = (
            (100.0 * snap["mom_hits_fresh"] / snap["mom_hits_found"])
            if snap["mom_hits_found"] > 0
            else 0.0
        )
        g_tbl.add_row(
            "Discovery (MoM | Fresh)",
            f"{snap['mom_hits_found']:,}/{snap['parsed_ids_scanned']:,} ({hit_pct:.1f}%) | {fresh_pct:.0f}% new",
        )
        cpg = f"{snap['credits_per_game']:.2f} cr/game" if snap["credits_per_game"] is not None else "--"
        eff = (
            f" ({100.0 / snap['credits_per_game']:.1f}% eff)"
            if snap["credits_per_game"] and snap["credits_per_game"] > 0
            else ""
        )
        g_tbl.add_row("Quota Efficiency", f"{cpg}{eff}")
        g_tbl.add_row(
            "Misses (404/NoURL/Err)",
            f"{snap['cdn_expired_404']} exp / {snap['missing_replay_url']} no-url / {snap['cdn_errors'] + snap['api_match_errors']} err",
        )
    hw = snap["high_water_match_id"] or state.get("high_water_match_id")
    bc = snap["backfill_cursor"] or state.get("backfill_cursor")
    age_txt = fmt_age_from_ts(snap["oldest_match_start_time"])
    g_tbl.add_row("Cursors (Hi | BF)", f"{hw or '--'} | {bc or '--'}")
    g_tbl.add_row(
        "Window Age / Gaps",
        f"{age_txt} (limit {metrics.max_age_days}d) | {snap['pending_gaps_count']} gaps",
    )

    games_panel = Panel(g_tbl, title="[bold green]Games & Throughput[/]", border_style="green", box=box.ROUNDED)

    # ---- Panel 2: OpenDota API Quota ----
    q_tbl = Table.grid(expand=True, padding=(0, 1))
    q_tbl.add_column(style="dim", ratio=5)
    q_tbl.add_column(justify="right", ratio=7)

    reset_cd, reset_local = utc_reset_info()
    if metrics.is_paid_key:
        q_tbl.add_row("API Tier", Text("Paid API Key (Unlimited Daily)", style="bold green"))
        q_tbl.add_row("Credits Used (Sess|Day)", f"{snap['credits_used_session']:,} | {snap['today_credits']:,}")
    else:
        lim = max(1, snap["daily_limit_est"])
        if snap["rem_day"] is not None:
            used_day = max(0, lim - snap["rem_day"])
            ratio = used_day / lim
            bar_style = "red" if snap["rem_day"] <= metrics.min_day_reserve + 50 else "cyan"
            q_tbl.add_row("Daily Quota Bar", Text(f"{make_bar(ratio, 18)} {ratio * 100:5.1f}%", style=bar_style))
            q_tbl.add_row(
                "Used / Remaining",
                Text(
                    f"{used_day:,} / {lim:,}  ({snap['rem_day']:,} left, rsv {metrics.min_day_reserve})",
                    style="bold white",
                ),
            )
        else:
            q_tbl.add_row("Daily Quota", f"Awaiting API header (limit ~{lim:,}, rsv {metrics.min_day_reserve})")
            q_tbl.add_row("Tracked Today / Sess", f"{snap['today_credits']:,} / {snap['credits_used_session']:,}")

    q_tbl.add_row("Next Quota Reset", f"in {reset_cd} ({reset_local} / 00:00Z)")
    if not stats_only:
        q_tbl.add_row("ETA to Max Quota", Text(fmt_duration(snap["eta_quota_s"]), style="bold yellow"))
        if snap["rem_minute"] is not None:
            m_lim = max(1, snap["minute_limit_est"])
            m_ratio = max(0.0, min(1.0, snap["rem_minute"] / m_lim))
            q_tbl.add_row(
                "Minute Bucket Left",
                f"{make_bar(m_ratio, 12)} {snap['rem_minute']}/{m_lim}",
            )
        else:
            q_tbl.add_row("Minute Bucket Left", "--")
        q_tbl.add_row(
            "API Rate (req | cr/min)",
            f"{snap['req_per_min_60s']:.1f} req/m  |  {snap['credits_per_min_60s']:.1f} cr/m",
        )
        q_tbl.add_row(
            "Calls (parsed/exp/match)",
            f"{snap['api_calls_parsed']} / {snap['api_calls_explorer']} / {snap['api_calls_matches']} (tot {snap['api_calls_total']})",
        )
        q_tbl.add_row(
            "Explorer Cost / 429s",
            f"{snap['observed_explorer_cost']} cr/query | 429={snap['api_429_count']} retry={snap['api_retries']}",
        )
        q_tbl.add_row("Session Credits Used", f"{snap['credits_used_session']:,}")

    quota_panel = Panel(q_tbl, title="[bold cyan]OpenDota API Quota[/]", border_style="cyan", box=box.ROUNDED)

    # ---- Panel 3: Storage & Disk Space ----
    s_tbl = Table.grid(expand=True, padding=(0, 1))
    s_tbl.add_column(style="dim", ratio=5)
    s_tbl.add_column(justify="right", ratio=7)

    s_tbl.add_row("Total Data Dir Space", Text(fmt_bytes(disk.total_output_bytes), style="bold yellow"))
    pq_per_game = (disk.parquet_bytes / committed_total) if committed_total > 0 else 0.0
    s_tbl.add_row(
        "Parquet Dataset",
        f"{fmt_bytes(disk.parquet_bytes)}  ({fmt_bytes(pq_per_game)}/game)",
    )
    avg_replay = snap["avg_replay_bytes"] or disk.staging_avg_bytes
    s_tbl.add_row(
        "Staging Replays",
        f"{fmt_bytes(disk.staging_bytes)}  ({disk.staging_count}/{metrics.batch_size}, {disk.staging_parts} .part)",
    )
    s_tbl.add_row("Avg Compressed Replay", fmt_bytes(avg_replay) if avg_replay > 0 else "--")
    if avg_replay > 0 and pq_per_game > 0:
        comp_ratio = avg_replay / pq_per_game
        s_tbl.add_row("Replay -> Parquet Ratio", f"{comp_ratio:.1f}x smaller in Parquet")
    else:
        s_tbl.add_row("Scratch / Other Files", f"{fmt_bytes(disk.scratch_bytes)} / {fmt_bytes(disk.other_output_bytes)}")
    if disk.legacy_replays_count > 0:
        s_tbl.add_row(
            "Legacy replays/",
            f"{fmt_bytes(disk.legacy_replays_bytes)} ({disk.legacy_replays_count} files)",
        )
    if not stats_only and snap["rem_day"] is not None and pq_per_game > 0:
        est_more_games = max(0, snap["rem_day"] - metrics.min_day_reserve) * 0.92
        s_tbl.add_row(
            "Proj. Remaining Parquet",
            f"+{fmt_bytes(est_more_games * pq_per_game)} (~{int(est_more_games):,} games)",
        )
    if disk.disk_total_bytes > 0:
        used_pct = disk.disk_used_bytes / disk.disk_total_bytes
        free_gb = disk.disk_free_bytes / (1024**3)
        disk_style = "bold red" if free_gb < metrics.min_free_gb * 1.5 else "green"
        s_tbl.add_row(
            "Volume Used Bar",
            f"{make_bar(used_pct, 14)} {used_pct * 100:.1f}%",
        )
        s_tbl.add_row(
            "Disk Free / Total",
            Text(
                f"{fmt_bytes(disk.disk_free_bytes)} / {fmt_bytes(disk.disk_total_bytes)} (min {metrics.min_free_gb:.0f}G)",
                style=disk_style,
            ),
        )

    storage_panel = Panel(s_tbl, title="[bold yellow]Storage & Disk Space[/]", border_style="yellow", box=box.ROUNDED)

    # ---- Panel 4: Network Stats ----
    n_tbl = Table.grid(expand=True, padding=(0, 1))
    n_tbl.add_column(style="dim", ratio=5)
    n_tbl.add_column(justify="right", ratio=7)

    if not stats_only:
        n_tbl.add_row("CDN Speed (5s live)", Text(fmt_speed(snap["speed_5s"]), style="bold magenta"))
        n_tbl.add_row(
            "CDN Speed (30s | avg)",
            f"{snap['speed_30s'] / (1024**2):.2f} MB/s | {snap['speed_avg'] / (1024**2):.2f} MB/s",
        )
        n_tbl.add_row("Peak CDN Speed", fmt_speed(snap["peak_speed_bps"]))
        n_tbl.add_row(
            "Throughput Graph",
            Text(make_sparkline(snap["speed_history_bps"], width=28), style="magenta"),
        )
    n_tbl.add_row(
        "Downloaded (Sess|Today)",
        f"{fmt_bytes(snap['cdn_bytes_session'] + snap['api_bytes_recv'])}  |  {fmt_bytes(snap['today_bytes'])}",
    )
    n_tbl.add_row(
        "All-Time / API JSON",
        f"{fmt_bytes(snap['lifetime_bytes'])}  |  API {fmt_bytes(snap['api_bytes_recv'])}",
    )
    if not stats_only:
        api_lat = (
            f"{snap['api_lat_last']:.0f}ms now | {snap['api_lat_avg']:.0f}ms avg / {snap['api_lat_p95']:.0f}ms p95"
            if snap["api_lat_avg"] is not None
            and snap["api_lat_p95"] is not None
            and snap["api_lat_last"] is not None
            else "--"
        )
        cdn_lat = (
            f"{snap['cdn_ttfb_avg']:.0f}ms TTFB (p95 {snap['cdn_ttfb_p95']:.0f}ms) | {snap['cdn_file_avg_s']:.1f}s/file"
            if snap["cdn_ttfb_avg"] is not None
            and snap["cdn_ttfb_p95"] is not None
            and snap["cdn_file_avg_s"] is not None
            else "--"
        )
        n_tbl.add_row("OpenDota Latency", api_lat)
        n_tbl.add_row("Valve CDN Latency", cdn_lat)

        active = snap["active_downloads"]
        active_str = f"{len(active)}/{metrics.download_workers} workers"
        if active:
            mid0, dl0, tot0 = active[0]
            pct0 = f"{100.0 * dl0 / tot0:.0f}%" if tot0 > 0 else fmt_bytes(dl0)
            active_str += f" (#{mid0} {pct0})"
        n_tbl.add_row("Active Downloads", active_str)
        n_tbl.add_row(
            "CDN Success / Retries",
            f"{snap['cdn_success_pct']:.1f}% ({snap['cdn_200_count']} ok) | retries={snap['cdn_retries']}",
        )
        if snap["nic_available"]:
            n_tbl.add_row(
                "Host NIC Live (RX|TX)",
                f"↓ {snap['nic_rx_bps'] / (1024**2):.2f} MB/s  ↑ {snap['nic_tx_bps'] / (1024**2):.2f} MB/s",
            )
            n_tbl.add_row(
                "Host NIC Sess (Err/Drp)",
                f"↓ {fmt_bytes(snap['nic_rx_session'])} ↑ {fmt_bytes(snap['nic_tx_session'])} ({snap['nic_err_delta']}/{snap['nic_drop_delta']})",
            )

    net_panel = Panel(n_tbl, title="[bold magenta]Network & Transfer Stats[/]", border_style="magenta", box=box.ROUNDED)

    # Assemble 2x2 grid on wide terminals or stacked layout on narrow panes
    if console_width >= 104:
        top_row = Table.grid(expand=True, padding=(0, 1))
        top_row.add_column(ratio=1)
        top_row.add_column(ratio=1)
        top_row.add_row(games_panel, quota_panel)

        bot_row = Table.grid(expand=True, padding=(0, 1))
        bot_row.add_column(ratio=1)
        bot_row.add_column(ratio=1)
        bot_row.add_row(storage_panel, net_panel)

        parts: list[Any] = [Panel(header, border_style="bright_blue", box=box.ROUNDED), top_row, bot_row]
    else:
        parts = [
            Panel(header, border_style="bright_blue", box=box.ROUNDED),
            games_panel,
            quota_panel,
            storage_panel,
            net_panel,
        ]

    if not stats_only:
        ev_text = Text()
        level_styles = {"info": "white", "ok": "green", "warn": "yellow", "err": "bold red"}
        recent_events = snap["events"][-6:]
        if not recent_events:
            ev_text.append("Waiting for first window...", style="dim")
        else:
            for idx, (ts, lvl, msg) in enumerate(recent_events):
                if idx > 0:
                    ev_text.append("\n")
                ev_text.append(f"[{ts}] ", style="dim")
                ev_text.append(msg, style=level_styles.get(lvl, "white"))
        parts.append(Panel(ev_text, title="[bold]Recent Activity[/]", border_style="dim", box=box.ROUNDED))

    return Group(*parts)


def format_plain_summary(
    metrics: CollectorMetrics,
    storage: StorageMonitor,
    state: dict[str, Any],
    final: bool = False,
) -> str:
    snap = metrics.sample_rates()
    disk = storage.scan(force=final)
    committed_total = (
        disk.parquet_matches
        if disk.parquet_matches is not None
        else int(state.get("total_committed", metrics.base_committed_fallback))
    )
    total_games = committed_total + disk.staging_count
    today_games = max(snap["today_games"], disk.parquet_matches_today + disk.staging_today)
    reset_cd, reset_local = utc_reset_info()

    if not final:
        return (
            f"[{snap['phase']}] elapsed={fmt_duration(snap['elapsed'])} | "
            f"total={total_games:,} (pq={committed_total:,} staged={disk.staging_count}) | "
            f"today={today_games:,} (+{snap['downloaded_session']:,}) | "
            f"rate={snap['games_per_sec_60s']:.3f}/s ({snap['games_per_min_60s']:.1f}/m) | "
            f"rem_day={snap['rem_day']} rem_min={snap['rem_minute']} eta={fmt_duration(snap['eta_quota_s'])} | "
            f"cdn={fmt_speed(snap['speed_5s'])} dl={fmt_bytes(snap['cdn_bytes_session'])} | "
            f"space={fmt_bytes(disk.total_output_bytes)} free={fmt_bytes(disk.disk_free_bytes)}"
        )

    lines = [
        "",
        "=" * 78,
        "  MIDWAY OF MADNESS — COLLECTION SUMMARY",
        "=" * 78,
        f"  Stop Reason:          {snap['stop_reason'] or 'Completed'}",
        f"  Elapsed Time:         {fmt_duration(snap['elapsed'])}",
        "-" * 78,
        f"  Total Games Dataset:  {total_games:,}  (Parquet: {committed_total:,} across {disk.parquet_batches} batches | Staged: {disk.staging_count:,})",
        f"  Games Pulled Today:   {today_games:,}  (This session: +{snap['downloaded_session']:,} | Committed session: {snap['committed_session']:,})",
        f"  Games / sec (avg):    {snap['games_per_sec_avg']:.3f} games/s  ({snap['games_per_min_avg']:.2f} games/min)",
        f"  Discovery Scanned:    {snap['parsed_ids_scanned']:,} IDs -> {snap['mom_hits_found']:,} MoM ({snap['mom_hits_fresh']:,} fresh)",
        f"  Misses / Failures:    expired_404={snap['cdn_expired_404']}  no_url={snap['missing_replay_url']}  cdn_err={snap['cdn_errors']}  api_err={snap['api_match_errors']}",
        "-" * 78,
        f"  OpenDota Credits:     session={snap['credits_used_session']:,}  rem_day={snap['rem_day']}  next_reset=in {reset_cd} ({reset_local})",
        f"  API Calls Breakdown:  total={snap['api_calls_total']:,}  parsed={snap['api_calls_parsed']:,}  explorer={snap['api_calls_explorer']:,}  matches={snap['api_calls_matches']:,}  429s={snap['api_429_count']}",
        f"  OpenDota Latency:     avg={snap['api_lat_avg']:.0f}ms  p95={snap['api_lat_p95']:.0f}ms"
        if snap["api_lat_avg"] is not None and snap["api_lat_p95"] is not None
        else "  OpenDota Latency:     --",
        "-" * 78,
        f"  Network Downloaded:   session={fmt_bytes(snap['cdn_bytes_session'] + snap['api_bytes_recv'])}  today={fmt_bytes(snap['today_bytes'])}  all_time={fmt_bytes(snap['lifetime_bytes'])}",
        f"  CDN Speed:            avg={fmt_speed(snap['speed_avg'])}  peak={fmt_speed(snap['peak_speed_bps'])}",
        f"  CDN Latency & Health: TTFB={snap['cdn_ttfb_avg']:.0f}ms  success={snap['cdn_success_pct']:.1f}%  retries={snap['cdn_retries']}"
        if snap["cdn_ttfb_avg"] is not None
        else f"  CDN Latency & Health: success={snap['cdn_success_pct']:.1f}%  retries={snap['cdn_retries']}",
    ]
    if snap["nic_available"]:
        lines.append(
            f"  Host NIC Session I/O: RX={fmt_bytes(snap['nic_rx_session'])}  TX={fmt_bytes(snap['nic_tx_session'])}  err={snap['nic_err_delta']}  drop={snap['nic_drop_delta']}"
        )
    lines.extend(
        [
            "-" * 78,
            f"  Total Space Used:     {fmt_bytes(disk.total_output_bytes)}  (Parquet: {fmt_bytes(disk.parquet_bytes)} | Staging: {fmt_bytes(disk.staging_bytes)} | Other: {fmt_bytes(disk.other_output_bytes + disk.scratch_bytes)})",
            f"  Disk Free / Total:    {fmt_bytes(disk.disk_free_bytes)} free / {fmt_bytes(disk.disk_total_bytes)}",
            f"  Cursors Saved:        high_water={state.get('high_water_match_id')}  backfill={state.get('backfill_cursor')}",
            "=" * 78,
        ]
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Core Collection Engine (Sweep -> Pending Gaps -> Backfill -> Optional Watch)
# ---------------------------------------------------------------------------


def choose_window_pages(
    base_pages: int,
    usable_credits: int | None,
    explorer_cost: int,
    remaining_target: int | None,
) -> int:
    """Dynamically shrink discovery window when quota or target is nearly finished."""
    pages = base_pages
    if remaining_target is not None and remaining_target < 50:
        pages = min(pages, max(1, (remaining_target // 18) + 1))

    if usable_credits is not None:
        # Leave at least a few credits after discovery (pages + explorer_cost) to fetch hits!
        max_discovery = usable_credits - explorer_cost - 1
        if max_discovery <= 0:
            return 0
        if usable_credits < base_pages + explorer_cost + 25:
            # Spend roughly ~35% of remaining non-explorer budget on pages so ~65% pulls matches
            pages = min(pages, max(1, min(max_discovery, max(1, (usable_credits - explorer_cost) // 3))))
    return pages


def merge_and_prune_gaps(gaps: list[list[int]], max_gaps: int = 16) -> list[list[int]]:
    cleaned: list[list[int]] = []
    for g in gaps:
        if isinstance(g, list) and len(g) == 2:
            hi, lo = int(g[0]), int(g[1])
            if hi > lo:
                cleaned.append([hi, lo])
    cleaned.sort(key=lambda pair: pair[0], reverse=True)
    merged: list[list[int]] = []
    for hi, lo in cleaned:
        if merged and hi >= merged[-1][1]:
            merged[-1][1] = min(merged[-1][1], lo)
        else:
            merged.append([hi, lo])
    return merged[:max_gaps]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Maximize daily OpenDota API quota to download all available Midway of Madness games with live stats."
    )
    parser.add_argument(
        "--mode",
        choices=["auto", "sweep", "backfill"],
        default="auto",
        help="auto (default): sweep newest -> fill gaps -> backfill until daily quota is maxed; or force sweep/backfill only.",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("output"),
        help="Root output directory for parquet/, collector_state.json, and stats (default: output/).",
    )
    parser.add_argument(
        "--staging-dir",
        type=Path,
        default=None,
        help="Directory for staged .dem.bz2 replays (default: <data-dir>/staging_replays).",
    )
    parser.add_argument(
        "--scratch-dir",
        type=Path,
        default=None,
        help="Directory for temporary NDJSON/DuckDB scratch during Parquet commits (default: <data-dir>/scratch).",
    )
    parser.add_argument(
        "--target",
        type=int,
        default=0,
        help="Optional max new replays to pull this run (default: 0 = unlimited, pull until daily quota maxed).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=250,
        help="Commit to immutable Parquet and delete staged replays every N replays (default: 250).",
    )
    parser.add_argument(
        "--pages-per-window",
        type=int,
        default=15,
        help="Pages of /parsedMatches (100 IDs/page) per Explorer BETWEEN query (default: 15).",
    )
    parser.add_argument(
        "--max-age-days",
        type=int,
        default=6,
        help="Skip matches older than N days to avoid expired Valve CDN replays (default: 6).",
    )
    parser.add_argument(
        "--min-duration",
        type=int,
        default=300,
        help="Minimum match duration in seconds (default: 300).",
    )
    parser.add_argument(
        "--download-workers",
        type=int,
        default=6,
        help="Concurrent Valve CDN download threads (default: 6).",
    )
    parser.add_argument(
        "--parse-threads",
        type=int,
        default=min(10, max(1, (os.cpu_count() or 4) - 2)),
        help="Java worker threads for MomParser during Parquet commits.",
    )
    parser.add_argument(
        "--min-day-reserve",
        type=int,
        default=2,
        help="Stop cleanly when X-Rate-Limit-Remaining-Day hits this reserve (default: 2; set 0 to burn every call).",
    )
    parser.add_argument(
        "--max-cpm",
        type=float,
        default=None,
        help="Max OpenDota credits/min pacing target (default: 58 free tier, 1200 with OPENDOTA_API_KEY).",
    )
    parser.add_argument(
        "--min-free-gb",
        type=float,
        default=5.0,
        help="Safety stop/commit threshold when disk free space drops below this many GB (default: 5.0).",
    )
    parser.add_argument(
        "--keep-replays",
        action="store_true",
        help="Keep .dem.bz2 files after Parquet commit instead of deleting them.",
    )
    parser.add_argument(
        "--no-parse",
        action="store_true",
        help="Download .dem.bz2 replays and OpenDota metadata only (do not run run_batch.py).",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="If all available games are pulled while daily quota remains, keep polling until daily quota is maxed.",
    )
    parser.add_argument(
        "--watch-interval",
        type=float,
        default=60.0,
        help="Seconds between re-sweep polls in --watch mode (default: 60).",
    )
    parser.add_argument(
        "--reset-cursor",
        action="store_true",
        help="Reset saved backfill_cursor and pending_gaps and scan from newest matches.",
    )
    parser.add_argument(
        "--stats-only",
        action="store_true",
        help="Show current dataset, today's pull, storage, and network stats and exit (0 API calls unless --check-quota).",
    )
    parser.add_argument(
        "--check-quota",
        action="store_true",
        help="With --stats-only, make 1 lightweight OpenDota call to read live X-Rate-Limit-Remaining-Day.",
    )
    parser.add_argument(
        "--plain",
        action="store_true",
        help="Disable live Rich dashboard and print plain-text periodic updates instead.",
    )
    parser.add_argument(
        "--plain-interval",
        type=float,
        default=10.0,
        help="Seconds between plain-text status lines when --plain or non-TTY (default: 10).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ignore existing .daily_collector.lock and running daily_collector.py/run_batch.py conflict checks.",
    )
    args = parser.parse_args(argv)

    data_dir: Path = args.data_dir
    staging_dir = args.staging_dir.expanduser() if args.staging_dir is not None else (data_dir / "staging_replays")
    scratch_dir = args.scratch_dir.expanduser() if args.scratch_dir is not None else (data_dir / "scratch")
    state_path = data_dir / "collector_state.json"
    seen_path = data_dir / "seen_matches.txt"
    replay_urls_path = data_dir / "replay_urls.ndjson"
    stats_path = data_dir / "daily_collector_stats.json"
    opendota_ndjson = staging_dir / "opendota_players.ndjson"

    state = load_collector_state(state_path)
    stats_store = load_daily_stats_store(stats_path)
    today_key = local_date_str()
    day_bucket = ensure_day_bucket(stats_store, today_key)
    lifetime = stats_store.setdefault("lifetime", {})
    seen = load_seen_matches(seen_path, data_dir, staging_dir=staging_dir)

    storage = StorageMonitor(
        data_dir=data_dir,
        legacy_replays_dir=REPO_ROOT / "replays",
        staging_dir=staging_dir,
        scratch_dir=scratch_dir,
    )
    initial_disk = storage.scan(force=True)
    inferred_today = initial_disk.parquet_matches_today + initial_disk.staging_today

    is_paid = bool(os.getenv("OPENDOTA_API_KEY"))
    metrics = CollectorMetrics(
        mode=args.mode,
        batch_size=args.batch_size,
        download_workers=args.download_workers,
        max_age_days=args.max_age_days,
        min_day_reserve=args.min_day_reserve,
        min_free_gb=args.min_free_gb,
        is_paid_key=is_paid,
        target=args.target,
        seen_count=len(seen),
        base_today_games=int(day_bucket.get("games_downloaded", 0)),
        base_today_bytes=int(day_bucket.get("cdn_bytes", 0)) + int(day_bucket.get("api_bytes", 0)),
        base_today_credits=int(day_bucket.get("credits_used", 0)),
        base_lifetime_bytes=int(lifetime.get("cdn_bytes", 0)) + int(lifetime.get("api_bytes", 0)),
        base_committed_fallback=int(state.get("total_committed", 0)),
        inferred_today_from_files=inferred_today,
    )
    metrics.high_water_match_id = state.get("high_water_match_id")
    metrics.backfill_cursor = state.get("backfill_cursor")
    metrics.pending_gaps_count = len(stats_store.get("pending_gaps") or [])

    stop_event = threading.Event()
    use_rich = HAS_RICH and (not args.plain) and sys.stdout.isatty()
    console = Console() if HAS_RICH else None

    # --stats-only mode: read-only snapshot (optionally 1 fast API ping with --check-quota)
    if args.stats_only:
        metrics.set_phase("STATS", f"Snapshot of {data_dir.resolve()}")
        if args.check_quota:
            client = SmartOpenDotaClient(
                metrics=metrics,
                stop_event=stop_event,
                min_day_reserve=0,
                max_cpm=args.max_cpm,
                timeout=8.0,
            )
            try:
                client.get_parsed_matches_page(max_attempts=1)
            except DailyQuotaReached as exc:
                metrics.set_detail(f"Quota check: {exc}")
            except (Exception, KeyboardInterrupt) as exc:
                metrics.set_detail(f"Quota check skipped (offline/network error): {type(exc).__name__}")
        if use_rich and console is not None:
            console.print(
                build_rich_dashboard(metrics, storage, state, stats_only=True, console_width=console.size.width)
            )
        else:
            print(format_plain_summary(metrics, storage, state, final=True))
        return 0

    # Acquire lockfile so two daily_collector instances do not collide
    lock = DataDirLock(data_dir, force=args.force, scratch_dir=scratch_dir)
    lock.acquire()
    staging_dir.mkdir(parents=True, exist_ok=True)
    scratch_dir.mkdir(parents=True, exist_ok=True)

    # Graceful Ctrl+C / SIGTERM handling
    def _handle_signal(signum: int, frame: Any) -> None:
        if not stop_event.is_set():
            stop_event.set()
            metrics.set_phase("STOPPING", "Finishing active downloads & committing staged batch...")
            metrics.log("Interrupt received — draining active downloads cleanly...", "warn")
        else:
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    if args.reset_cursor:
        state["backfill_cursor"] = None
        stats_store["pending_gaps"] = []

    pending_gaps: list[list[int]] = merge_and_prune_gaps(stats_store.get("pending_gaps") or [])
    metrics.pending_gaps_count = len(pending_gaps)

    day_bucket["runs"] = int(day_bucket.get("runs", 0)) + 1
    base_day_games = int(day_bucket.get("games_downloaded", 0))
    base_day_committed = int(day_bucket.get("games_committed", 0))
    base_day_failed = int(day_bucket.get("failed_downloads", 0))
    base_day_cdn_bytes = int(day_bucket.get("cdn_bytes", 0))
    base_day_api_bytes = int(day_bucket.get("api_bytes", 0))
    base_day_credits = int(day_bucket.get("credits_used", 0))
    base_day_batches = int(day_bucket.get("batches_committed", 0))
    base_day_elapsed = float(day_bucket.get("elapsed_sec", 0.0))

    base_life_games = int(lifetime.get("games_downloaded", 0))
    base_life_committed = int(lifetime.get("games_committed", 0))
    base_life_cdn_bytes = int(lifetime.get("cdn_bytes", 0))
    base_life_api_bytes = int(lifetime.get("api_bytes", 0))
    base_life_credits = int(lifetime.get("credits_used", 0))

    def persist_all_state() -> None:
        snap = metrics.sample_rates()
        # Handle midnight local date rollover cleanly while running overnight
        now_day = local_date_str()
        nonlocal today_key, day_bucket
        nonlocal base_day_games, base_day_committed, base_day_failed
        nonlocal base_day_cdn_bytes, base_day_api_bytes, base_day_credits
        nonlocal base_day_batches, base_day_elapsed

        if now_day != today_key:
            today_key = now_day
            day_bucket = ensure_day_bucket(stats_store, today_key)
            with metrics.lock:
                metrics.inferred_today_from_files = 0
                metrics.base_today_games = int(day_bucket.get("games_downloaded", 0)) - snap["downloaded_session"]
            base_day_games = int(day_bucket.get("games_downloaded", 0)) - snap["downloaded_session"]
            base_day_committed = int(day_bucket.get("games_committed", 0)) - snap["committed_session"]
            base_day_failed = int(day_bucket.get("failed_downloads", 0)) - snap["failed_downloads"]
            base_day_cdn_bytes = int(day_bucket.get("cdn_bytes", 0)) - snap["cdn_bytes_session"]
            base_day_api_bytes = int(day_bucket.get("api_bytes", 0)) - snap["api_bytes_recv"]
            base_day_credits = int(day_bucket.get("credits_used", 0)) - snap["credits_used_session"]
            base_day_batches = int(day_bucket.get("batches_committed", 0)) - snap["batches_committed_session"]
            base_day_elapsed = float(day_bucket.get("elapsed_sec", 0.0)) - snap["elapsed"]

        day_bucket["games_downloaded"] = max(0, base_day_games + snap["downloaded_session"])
        day_bucket["games_committed"] = max(0, base_day_committed + snap["committed_session"])
        day_bucket["failed_downloads"] = max(0, base_day_failed + snap["failed_downloads"])
        day_bucket["cdn_bytes"] = max(0, base_day_cdn_bytes + snap["cdn_bytes_session"])
        day_bucket["api_bytes"] = max(0, base_day_api_bytes + snap["api_bytes_recv"])
        day_bucket["credits_used"] = max(0, base_day_credits + snap["credits_used_session"])
        day_bucket["batches_committed"] = max(0, base_day_batches + snap["batches_committed_session"])
        day_bucket["elapsed_sec"] = round(max(0.0, base_day_elapsed + snap["elapsed"]), 1)

        lifetime["games_downloaded"] = base_life_games + snap["downloaded_session"]
        lifetime["games_committed"] = base_life_committed + snap["committed_session"]
        lifetime["cdn_bytes"] = base_life_cdn_bytes + snap["cdn_bytes_session"]
        lifetime["api_bytes"] = base_life_api_bytes + snap["api_bytes_recv"]
        lifetime["credits_used"] = base_life_credits + snap["credits_used_session"]

        stats_store["pending_gaps"] = merge_and_prune_gaps(pending_gaps)
        stats_store["last_updated_utc"] = datetime.now(timezone.utc).isoformat()
        metrics.pending_gaps_count = len(stats_store["pending_gaps"])

        save_json_atomic(state_path, state)
        save_json_atomic(stats_path, stats_store)

    client = SmartOpenDotaClient(
        metrics=metrics,
        stop_event=stop_event,
        min_day_reserve=args.min_day_reserve,
        max_cpm=args.max_cpm,
    )
    downloader = ValveCDNDownloader(metrics=metrics, stop_event=stop_event, timeout=60.0)

    # Background UI refresher thread (updates Live dashboard smoothly 4x/sec even during blocking I/O)
    ui_stop = threading.Event()
    live_ctx: Any = None
    last_plain_print = 0.0

    def refresh_ui(force_plain: bool = False) -> None:
        nonlocal last_plain_print
        if use_rich and live_ctx is not None and console is not None:
            live_ctx.update(
                build_rich_dashboard(metrics, storage, state, stats_only=False, console_width=console.size.width)
            )
        elif not use_rich:
            now = time.monotonic()
            if force_plain or (now - last_plain_print) >= args.plain_interval:
                last_plain_print = now
                print(format_plain_summary(metrics, storage, state, final=False), flush=True)

    def _ui_loop() -> None:
        while not ui_stop.is_set():
            try:
                refresh_ui(force_plain=False)
            except Exception:
                pass
            ui_stop.wait(0.25)

    # In-flight concurrent download pool management
    in_flight: dict[concurrent.futures.Future[tuple[int, bool, str, int]], dict[str, Any]] = {}

    def target_reached() -> bool:
        if args.target <= 0:
            return False
        with metrics.lock:
            done_or_queued = metrics.downloaded_session + len(in_flight)
        return done_or_queued >= args.target

    def remaining_target() -> int | None:
        if args.target <= 0:
            return None
        with metrics.lock:
            return max(0, args.target - (metrics.downloaded_session + len(in_flight)))

    def drain_completed(wait_all: bool = False) -> None:
        if not in_flight:
            return
        if wait_all:
            done_set = set(concurrent.futures.as_completed(list(in_flight.keys())))
        else:
            done_set = {f for f in in_flight if f.done()}
        for fut in done_set:
            meta = in_flight.pop(fut)
            mid, ok, info, _sz = fut.result()
            if ok:
                state["total_downloaded"] = int(state.get("total_downloaded", 0)) + 1
                append_opendota_players(opendota_ndjson, mid, meta)
            else:
                metrics.log(f"CDN fail match={mid}: {info}", "warn")

    commit_failed = False

    def maybe_commit_batch(force: bool = False) -> None:
        nonlocal commit_failed
        if args.no_parse:
            return
        staged = count_staged_replays(staging_dir)
        disk_now = storage.scan(force=False)
        low_disk = (
            disk_now.disk_total_bytes > 0
            and (disk_now.disk_free_bytes / (1024**3)) < args.min_free_gb
        )
        if staged == 0:
            return
        if not force and staged < args.batch_size and not low_disk:
            return
        if low_disk and staged < args.batch_size:
            metrics.log(
                f"Low disk free ({fmt_bytes(disk_now.disk_free_bytes)}) — flushing {staged} staged replays early",
                "warn",
            )
        drain_completed(wait_all=True)
        try:
            committed = commit_staged_batch(
                staging_dir=staging_dir,
                data_dir=data_dir,
                batch_size=args.batch_size,
                parse_threads=args.parse_threads,
                delete_replays=not args.keep_replays,
                metrics=metrics,
                storage=storage,
                on_progress=lambda: refresh_ui(force_plain=False),
                scratch_dir=scratch_dir,
            )
        except Exception:
            commit_failed = True
            raise
        commit_failed = False
        state["total_committed"] = int(state.get("total_committed", 0)) + committed
        persist_all_state()

    def check_disk_guard() -> bool:
        """Return False if disk space remains dangerously low even after flushing staging."""
        disk_now = storage.scan(force=False)
        if disk_now.disk_total_bytes <= 0:
            return True
        free_gb = disk_now.disk_free_bytes / (1024**3)
        if free_gb >= args.min_free_gb:
            return True
        if not args.no_parse and not args.keep_replays and count_staged_replays(staging_dir) > 0:
            maybe_commit_batch(force=True)
            disk_now = storage.scan(force=True)
            free_gb = disk_now.disk_free_bytes / (1024**3)
        if free_gb < args.min_free_gb:
            metrics.stop_reason = (
                f"Low disk safety guard triggered ({free_gb:.2f} GB free < {args.min_free_gb:.1f} GB)"
            )
            metrics.log(metrics.stop_reason, "err")
            return False
        return True

    def scan_segment(
        dl_pool: concurrent.futures.ThreadPoolExecutor,
        phase_name: str,
        start_cursor: int | None,
        stop_at_match_id: int | None,
        stop_on_age_empty: bool,
    ) -> tuple[int | None, int | None, bool, bool, Exception | None]:
        """Walk /parsedMatches downwards from start_cursor until stop_at_match_id, age cutoff, or quota.

        Returns (top_match_id_seen, last_cursor_reached, completed_segment, hit_age_cutoff, stop_exc).
        Captures DailyQuotaReached / StopRequested so callers ALWAYS persist lossless cursors & gaps.
        """
        cursor = start_cursor
        top_seen: int | None = None
        last_completed_id: int | None = start_cursor
        consecutive_empty_mom = 0
        cutoff_ts = int(time.time()) - args.max_age_days * 86400

        metrics.set_phase(
            phase_name,
            f"Scanning from {cursor or 'newest'} down to {stop_at_match_id or f'{args.max_age_days}d cutoff'}",
        )

        try:
            while not stop_event.is_set() and not target_reached():
                if not check_disk_guard():
                    return (top_seen, last_completed_id, False, False, None)

                pages = choose_window_pages(
                    base_pages=args.pages_per_window,
                    usable_credits=client.usable_daily_credits(),
                    explorer_cost=client.observed_explorer_cost,
                    remaining_target=remaining_target(),
                )
                if pages <= 0:
                    raise DailyQuotaReached(
                        f"Daily quota maxed (rem_day={client.rem_day}, reserve={args.min_day_reserve})"
                    )

                # 1. Pull N pages of /parsedMatches
                window_ids: list[int] = []
                hit_stop_boundary = False
                for p_idx in range(pages):
                    if stop_event.is_set():
                        raise StopRequested()
                    metrics.set_detail(
                        f"[{phase_name}] /parsedMatches page {p_idx + 1}/{pages} (cursor={cursor or 'newest'})"
                    )
                    page = client.get_parsed_matches_page(less_than_match_id=cursor)
                    if not page:
                        break
                    page_max = max(page)
                    if top_seen is None or page_max > top_seen:
                        top_seen = page_max
                    for mid in page:
                        if stop_at_match_id is not None and mid <= stop_at_match_id:
                            hit_stop_boundary = True
                            break
                        window_ids.append(mid)
                    cursor = min(page)
                    with metrics.lock:
                        metrics.current_cursor = cursor
                    if hit_stop_boundary:
                        break

                if not window_ids:
                    return (top_seen, cursor, True, False, None)

                min_id, max_id = min(window_ids), max(window_ids)
                id_set = set(window_ids)

                # 2. ONE Explorer BETWEEN query filtered to MoM + duration + live Valve CDN age
                metrics.set_detail(f"[{phase_name}] Explorer filter [{min_id}..{max_id}] ({len(window_ids)} IDs)")
                mom_rows = client.query_mom_in_range(
                    min_id=min_id,
                    max_id=max_id,
                    min_duration=args.min_duration,
                    max_age_days=args.max_age_days,
                )

                # Track match timestamps for window age display
                if mom_rows:
                    row_times = [int(r["start_time"]) for r in mom_rows if r.get("start_time")]
                    if row_times:
                        with metrics.lock:
                            mn, mx = min(row_times), max(row_times)
                            if metrics.oldest_match_start_time is None or mn < metrics.oldest_match_start_time:
                                metrics.oldest_match_start_time = mn
                            if metrics.newest_match_start_time is None or mx > metrics.newest_match_start_time:
                                metrics.newest_match_start_time = mx

                in_window = [r for r in mom_rows if int(r["match_id"]) in id_set]
                hits = [r for r in in_window if int(r["match_id"]) not in seen]
                skipped = len(in_window) - len(hits)
                hits.sort(key=lambda r: int(r["match_id"]), reverse=True)

                with metrics.lock:
                    metrics.parsed_ids_scanned += len(window_ids)
                    metrics.mom_hits_found += len(in_window)
                    metrics.mom_hits_fresh += len(hits)
                    metrics.skipped_seen += skipped

                metrics.log(
                    f"[{phase_name}] {len(window_ids):,} IDs -> {len(in_window)} MoM ({len(hits)} fresh, {skipped} seen) | rem_day={client.rem_day}",
                    "ok" if hits else "info",
                )

                if len(mom_rows) == 0:
                    consecutive_empty_mom += 1
                    last_completed_id = cursor
                    near_cutoff = (
                        metrics.oldest_match_start_time is not None
                        and metrics.oldest_match_start_time <= cutoff_ts + 6 * 3600
                    )
                    if stop_on_age_empty and (near_cutoff or consecutive_empty_mom >= 2):
                        metrics.log(
                            f"[{phase_name}] No MoM matches newer than {args.max_age_days}d in [{min_id}..{max_id}] — window exhausted!",
                            "ok",
                        )
                        return (top_seen, cursor, True, True, None)
                else:
                    consecutive_empty_mom = 0

                # 3. Fetch /matches/{id} + submit concurrent Valve CDN downloads (lossless resume!)
                finished_window = True
                for row in hits:
                    if stop_event.is_set():
                        finished_window = False
                        raise StopRequested()
                    if target_reached():
                        finished_window = False
                        break
                    if not client.has_daily_budget(1):
                        finished_window = False
                        raise DailyQuotaReached(
                            f"Daily quota maxed (rem_day={client.rem_day}, reserve={args.min_day_reserve})"
                        )
                    if not check_disk_guard():
                        finished_window = False
                        return (top_seen, last_completed_id, False, False, None)

                    mid = int(row["match_id"])
                    if mid in seen:
                        last_completed_id = mid
                        continue

                    metrics.set_detail(f"[{phase_name}] GET /matches/{mid} (active CDN: {len(in_flight)})")
                    try:
                        match_data = client.get_match(mid)
                    except (DailyQuotaReached, StopRequested):
                        # Do NOT mark mid seen or advance cursor past mid — resume here next run!
                        finished_window = False
                        raise
                    except Exception as exc:
                        with metrics.lock:
                            metrics.api_match_errors += 1
                        metrics.log(f"Match {mid} API error: {exc}", "warn")
                        seen.add(mid)
                        record_seen_match(seen_path, mid)
                        with metrics.lock:
                            metrics.seen_count = len(seen)
                        last_completed_id = mid
                        continue

                    # Mark seen & advance cursor now that /matches/{mid} succeeded
                    seen.add(mid)
                    record_seen_match(seen_path, mid)
                    with metrics.lock:
                        metrics.seen_count = len(seen)
                    last_completed_id = mid

                    replay_url = resolve_match_replay_url(mid, match_data)
                    if not replay_url:
                        with metrics.lock:
                            metrics.missing_replay_url += 1
                        continue
                    append_replay_url(replay_urls_path, mid, match_data, replay_url)

                    # Keep download queue bounded so memory & staging stay smooth
                    while len(in_flight) >= args.download_workers * 3 and not stop_event.is_set():
                        time.sleep(0.1)
                        drain_completed(wait_all=False)

                    out_path = staging_dir / f"{mid}.dem.bz2"
                    fut = dl_pool.submit(downloader.download, mid, replay_url, out_path)
                    in_flight[fut] = match_data
                    drain_completed(wait_all=False)
                    maybe_commit_batch(force=False)

                if finished_window:
                    last_completed_id = cursor

                if phase_name == "BACKFILL" and last_completed_id is not None:
                    state["backfill_cursor"] = last_completed_id
                    metrics.backfill_cursor = last_completed_id
                    persist_all_state()

                if hit_stop_boundary:
                    return (top_seen, stop_at_match_id, True, False, None)

            return (top_seen, last_completed_id, False, False, None)
        except (DailyQuotaReached, StopRequested) as exc:
            return (top_seen, last_completed_id, False, False, exc)

    # Start Live UI
    ui_thread: threading.Thread | None = None
    try:
        if use_rich and console is not None:
            live_ctx = Live(
                build_rich_dashboard(metrics, storage, state, stats_only=False),
                console=console,
                refresh_per_second=4,
                transient=False,
            )
            live_ctx.start()
        ui_thread = threading.Thread(target=_ui_loop, daemon=True)
        ui_thread.start()

        metrics.log(
            f"Started | mode={args.mode} | data_dir={data_dir} | workers={args.download_workers} | reserve={args.min_day_reserve}",
            "ok",
        )

        with concurrent.futures.ThreadPoolExecutor(max_workers=args.download_workers) as dl_pool:
            while not stop_event.is_set() and not target_reached():
                # -------------------------------------------------------
                # PHASE 1: SWEEP newest -> high_water_match_id
                # -------------------------------------------------------
                if args.mode in ("auto", "sweep"):
                    prev_hw = state.get("high_water_match_id")
                    top_seen, reached_id, completed_sweep, hit_age, stop_exc = scan_segment(
                        dl_pool=dl_pool,
                        phase_name="SWEEP",
                        start_cursor=None,
                        stop_at_match_id=prev_hw,
                        stop_on_age_empty=(prev_hw is None),
                    )
                    if top_seen is not None:
                        new_hw = max(int(prev_hw), top_seen) if prev_hw is not None else top_seen
                        state["high_water_match_id"] = new_hw
                        metrics.high_water_match_id = new_hw
                        # If sweep stopped early above prev_hw, save unscanned gap [reached_id..prev_hw]!
                        if not completed_sweep and prev_hw is not None and reached_id is not None and reached_id > prev_hw:
                            pending_gaps.append([reached_id, int(prev_hw)])
                            pending_gaps = merge_and_prune_gaps(pending_gaps)
                        # On brand-new data_dir with no backfill_cursor yet, seed backfill_cursor from where sweep stopped
                        if state.get("backfill_cursor") is None and reached_id is not None:
                            state["backfill_cursor"] = reached_id
                            metrics.backfill_cursor = reached_id
                        persist_all_state()

                    if stop_exc is not None:
                        raise stop_exc
                    if completed_sweep:
                        metrics.log(f"SWEEP caught up to high_water={prev_hw or 'cutoff'}!", "ok")
                    if args.mode == "sweep" and not args.watch:
                        metrics.stop_reason = "Sweep caught up to high_water_match_id"
                        break

                if stop_event.is_set() or target_reached():
                    break

                # -------------------------------------------------------
                # PHASE 2: FILL PENDING GAPS (from earlier quota-interrupted sweeps)
                # -------------------------------------------------------
                if args.mode == "auto" and pending_gaps:
                    while pending_gaps and not stop_event.is_set() and not target_reached():
                        gap_hi, gap_lo = pending_gaps[0]
                        _, reached_id, completed_gap, hit_age, stop_exc = scan_segment(
                            dl_pool=dl_pool,
                            phase_name="GAPS",
                            start_cursor=gap_hi,
                            stop_at_match_id=gap_lo,
                            stop_on_age_empty=True,
                        )
                        if completed_gap or hit_age:
                            pending_gaps.pop(0)
                        elif reached_id is not None and reached_id < gap_hi:
                            pending_gaps[0] = [reached_id, gap_lo]
                        pending_gaps = merge_and_prune_gaps(pending_gaps)
                        persist_all_state()
                        if stop_exc is not None:
                            raise stop_exc
                        if not completed_gap and not hit_age:
                            break

                if stop_event.is_set() or target_reached():
                    break

                # -------------------------------------------------------
                # PHASE 3: BACKFILL older available games up to max_age_days
                # -------------------------------------------------------
                if args.mode in ("auto", "backfill"):
                    bf_cursor = state.get("backfill_cursor")
                    top_seen, reached_id, completed_bf, hit_age, stop_exc = scan_segment(
                        dl_pool=dl_pool,
                        phase_name="BACKFILL",
                        start_cursor=bf_cursor,
                        stop_at_match_id=None,
                        stop_on_age_empty=True,
                    )
                    if top_seen is not None and state.get("high_water_match_id") is None:
                        state["high_water_match_id"] = top_seen
                        metrics.high_water_match_id = top_seen
                    if reached_id is not None:
                        state["backfill_cursor"] = reached_id
                        metrics.backfill_cursor = reached_id
                    persist_all_state()

                    if stop_exc is not None:
                        raise stop_exc

                    if completed_bf or hit_age:
                        if args.watch and client.has_daily_budget(args.pages_per_window + 2):
                            metrics.set_phase(
                                "WATCHING",
                                f"All live MoM games collected! Waiting {args.watch_interval:.0f}s for new matches...",
                            )
                            metrics.log(
                                f"Caught up with {client.rem_day} daily credits left — watching every {args.watch_interval:.0f}s",
                                "ok",
                            )
                            # Flush staged replays while idle so disk stays clean
                            maybe_commit_batch(force=True)
                            if not interruptible_sleep(
                                args.watch_interval,
                                stop_event,
                                on_tick=lambda rem: metrics.set_detail(
                                    f"Caught up — re-sweeping newest MoM matches in {rem:.0f}s (rem_day={client.rem_day})"
                                ),
                            ):
                                break
                            continue
                        metrics.stop_reason = (
                            f"All available MoM games within last {args.max_age_days} days collected "
                            f"(rem_day={client.rem_day})"
                        )
                        break

                if args.mode == "sweep" and args.watch:
                    metrics.set_phase("WATCHING", f"Waiting {args.watch_interval:.0f}s for new MoM matches...")
                    if not interruptible_sleep(args.watch_interval, stop_event):
                        break

            # Wait for all in-flight downloads before final commit
            drain_completed(wait_all=True)

    except DailyQuotaReached as exc:
        metrics.stop_reason = str(exc)
        metrics.log(str(exc), "ok")
        drain_completed(wait_all=True)
    except StopRequested:
        metrics.stop_reason = "Stopped by user (SIGINT/SIGTERM)"
        drain_completed(wait_all=True)
    except requests.RequestException as exc:
        metrics.stop_reason = f"Network error: {exc}"
        metrics.log(metrics.stop_reason, "err")
        drain_completed(wait_all=True)
    finally:
        # Commit any remaining staged replays cleanly unless --no-parse or a commit just failed
        try:
            if not args.no_parse and not commit_failed and count_staged_replays(staging_dir) > 0:
                maybe_commit_batch(force=True)
        except Exception as exc:
            metrics.log(f"Final batch commit error: {exc}", "err")

        if metrics.stop_reason is None:
            if target_reached():
                metrics.stop_reason = f"Reached target ({args.target} games)"
            elif stop_event.is_set():
                metrics.stop_reason = "Stopped by user"
            else:
                metrics.stop_reason = "Completed"

        metrics.set_phase("DONE", metrics.stop_reason)
        persist_all_state()

        ui_stop.set()
        if ui_thread is not None:
            ui_thread.join(timeout=1.5)
        if live_ctx is not None and console is not None:
            try:
                live_ctx.update(
                    build_rich_dashboard(metrics, storage, state, stats_only=False, console_width=console.size.width)
                )
                live_ctx.stop()
            except Exception:
                pass
        lock.release()

    print(format_plain_summary(metrics, storage, state, final=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
