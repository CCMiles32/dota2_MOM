"""Shared OpenDota API pacing, Valve replay URL/codec, and formatting helpers.

Used by both `pipeline/daily_collector.py` and `pipeline/redownload.py` so replay
URL construction, codec sniffing, rate-limit pacing, and CLI formatting never drift.
"""

from __future__ import annotations

import math
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Sequence

BASE_URL = "https://api.opendota.com/api"
REPLAY_SUFFIXES = (".dem.bz2", ".dem.zst", ".dem.gz", ".dem")
REPLAY_URL_RE = re.compile(r"replay(\d+)\.valve\.net/\d+/(\d+)_(\d+)\.dem")


class DailyQuotaReached(Exception):
    """Raised when OpenDota's free daily quota (minus reserve) is exhausted."""


class StopRequested(Exception):
    """Raised when a graceful stop signal (SIGINT/SIGTERM) interrupts work."""


def interruptible_sleep(
    seconds: float,
    stop_event: threading.Event,
    on_tick: Callable[[float], None] | None = None,
) -> bool:
    """Sleep up to `seconds`, waking every 0.25s for Ctrl+C and UI countdowns.

    Returns True if completed normally, False if interrupted by `stop_event`.
    """
    end = time.monotonic() + seconds
    while not stop_event.is_set():
        rem = end - time.monotonic()
        if rem <= 0:
            return True
        if on_tick is not None:
            on_tick(rem)
        stop_event.wait(min(0.25, rem))
    return False


def compute_minute_reset_sleep(now_wall: float | None = None) -> float:
    """Seconds until OpenDota's next per-minute rate-limit bucket reset."""
    now = time.time() if now_wall is None else now_wall
    return max(4.0, min(62.0, 61.5 - (now % 60.0)))


def compute_pacing_wait(
    last_req_start: float,
    last_req_cost: int,
    max_cpm: float,
    now_mono: float | None = None,
) -> float:
    """Return required pacing sleep (seconds) to stay within `max_cpm` credits/min."""
    if last_req_start <= 0 or max_cpm <= 0:
        return 0.0
    now = time.monotonic() if now_mono is None else now_mono
    prev_cost = max(1, int(last_req_cost))
    target_interval = (60.0 / max_cpm) * prev_cost
    return max(0.0, target_interval - (now - last_req_start))


def build_replay_url(cluster: Any, match_id: Any, replay_salt: Any) -> str | None:
    """Build Valve CDN replay archive URL from OpenDota cluster, match_id, and replay_salt."""
    if cluster is None or match_id is None or replay_salt is None:
        return None
    try:
        c, m, s = int(cluster), int(match_id), int(replay_salt)
    except (TypeError, ValueError):
        return None
    if c <= 0 or m <= 0 or s <= 0:
        return None
    return f"http://replay{c}.valve.net/570/{m}_{s}.dem.bz2"


def parse_replay_url(url: str) -> tuple[int | None, int | None, int | None]:
    """Extract `(cluster, match_id, replay_salt)` from a Valve replay URL if possible."""
    m = REPLAY_URL_RE.search(url)
    if not m:
        return (None, None, None)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def detect_replay_codec(path: Path) -> str:
    """Sniff replay archive codec by file magic bytes (`zstd`, `bz2`, `gzip`, `raw`)."""
    with path.open("rb") as f:
        magic = f.read(8)
    if magic.startswith(b"\x28\xb5\x2f\xfd"):
        return "zstd"
    if magic.startswith(b"BZh"):
        return "bz2"
    if magic.startswith(b"\x1f\x8b"):
        return "gzip"
    if magic.startswith(b"PBDEMS2"):
        return "raw"
    raise ValueError(f"Unknown replay magic bytes in {path.name}: {magic!r}")


def is_replay_filename(name: str) -> bool:
    low = name.lower()
    return any(low.endswith(suf) for suf in REPLAY_SUFFIXES)


def match_id_from_filename(name: str) -> int | None:
    for suf in REPLAY_SUFFIXES:
        if name.endswith(suf):
            stem = name[: -len(suf)]
            return int(stem) if stem.isdigit() else None
    return None


def find_existing_replay(directory: Path, match_id: int) -> Path | None:
    if not directory.exists():
        return None
    for suf in REPLAY_SUFFIXES:
        candidate = directory / f"{match_id}{suf}"
        if candidate.is_file():
            try:
                detect_replay_codec(candidate)
                return candidate
            except Exception:
                continue
    return None


def count_replays_in_dir(directory: Path) -> int:
    if not directory.exists():
        return 0
    return sum(1 for p in directory.iterdir() if p.is_file() and is_replay_filename(p.name))


def fmt_bytes(num_bytes: float) -> str:
    if num_bytes < 0:
        return "-" + fmt_bytes(-num_bytes)
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.2f} {unit}" if val < 100 else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.2f} TB"


def fmt_duration(seconds: float | None) -> str:
    if seconds is None or math.isnan(seconds) or math.isinf(seconds) or seconds < 0:
        return "--"
    total = int(round(seconds))
    if total < 60:
        return f"{seconds:.1f}s" if seconds < 10 else f"{total}s"
    mins, secs = divmod(total, 60)
    if mins < 60:
        return f"{mins}m {secs:02d}s"
    hours, mins = divmod(mins, 60)
    if hours < 24:
        return f"{hours}h {mins:02d}m {secs:02d}s"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h {mins:02d}m"


def chunked(seq: Sequence[int], size: int) -> list[list[int]]:
    step = max(1, size)
    return [list(seq[i : i + step]) for i in range(0, len(seq), step)]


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
