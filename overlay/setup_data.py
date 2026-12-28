"""Download the published dashboard data and full-size item icons the overlay needs.

Run once before first use, and again whenever you want fresher win-rate data:
    python setup_data.py
"""

from __future__ import annotations

import base64
import gzip
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "data"
ICON_DIR = HERE / "icons"
SITE = "https://ccmiles32.github.io/dota2_MOM/"
WIKI = "https://midway-of-madness-wiki.pages.dev/"
VALVE_CDN = "https://cdn.cloudflare.steamstatic.com/apps/dota2/images/dota_react/items/"
UA = {"User-Agent": "mom-shop-overlay"}


def slice_file(key: str) -> str:
    return key.replace("+", "_plus") + ".json"


def fetch_data() -> dict:
    DATA_DIR.mkdir(exist_ok=True)
    (DATA_DIR / "slices").mkdir(exist_ok=True)
    html = requests.get(SITE, headers=UA, timeout=60).text
    m = re.search(r'<script id="mom-data-gz"[^>]*>([^<]+)</script>', html)
    if not m:
        raise SystemExit("Could not find the data block in the published dashboard.")
    base = json.loads(gzip.decompress(base64.b64decode(m.group(1))))
    (DATA_DIR / "base.json").write_text(json.dumps(base), encoding="utf-8")
    print(f"base data: {len(base['IC']['items'])} items, {len(base['pools'])} heroes")
    sdir = base.get("slices_dir")
    for df in base["df"] if sdir else []:
        if df["key"] in base["slices"]:
            continue
        r = requests.get(f"{SITE}{sdir}/{slice_file(df['key'])}", headers=UA, timeout=120)
        if r.ok:
            (DATA_DIR / "slices" / slice_file(df["key"])).write_bytes(r.content)
            print(f"  difficulty slice {df['label']}: {len(r.content) / 1e6:.1f} MB")
        else:
            print(f"  difficulty slice {df['label']}: not available ({r.status_code})")
    # "Given what you own" win rates. Published beside the dashboard once the data owner has run
    # analysis/shop_wpa.py; a local run of that script takes priority.
    local = HERE.parent / "output" / "wpa" / "context_wpa.json"
    if local.exists():
        (DATA_DIR / "context_wpa.json").write_bytes(local.read_bytes())
        print("  context data: copied from output/wpa")
    else:
        r = requests.get(SITE + "context_wpa.json", headers=UA, timeout=120)
        if r.ok and r.content[:1] == b"{":
            (DATA_DIR / "context_wpa.json").write_bytes(r.content)
            print(f"  context data: {len(r.content) / 1e6:.1f} MB")
        else:
            (DATA_DIR / "context_wpa.json").unlink(missing_ok=True)
            print("  context data: not published yet (suggestions use the general numbers)")
    return base


def fetch_icons(base: dict) -> None:
    ICON_DIR.mkdir(exist_ok=True)
    try:
        manifest = requests.get(WIKI + "icons/manifest.json", headers=UA, timeout=30).json().get("items", {})
    except Exception:
        manifest = {}
    local = DATA_DIR / "wiki_manifest.json"
    if not manifest and local.exists():
        manifest = json.loads(local.read_text(encoding="utf-8")).get("items", {})

    def one(key: str) -> bool:
        out = ICON_DIR / f"{key}.png"
        if out.exists() and out.stat().st_size > 500:
            return True
        short = key.removeprefix("item_")
        urls = []
        if key in manifest:
            urls.append(WIKI + manifest[key])
        urls += [WIKI + f"icons/items/{key}.png", VALVE_CDN + f"{short}.png", VALVE_CDN + f"{short.removeprefix('dc_')}.png"]
        for u in urls:
            try:
                r = requests.get(u, headers=UA, timeout=30)
                if r.ok and r.content[:4] in (b"\x89PNG", b"RIFF") or (r.ok and r.content[:2] == b"\xff\xd8"):
                    out.write_bytes(r.content)
                    return True
            except Exception:
                continue
        return False

    keys = list(base["IC"]["items"])
    with ThreadPoolExecutor(8) as ex:
        ok = list(ex.map(one, keys))
    missing = [k for k, good in zip(keys, ok) if not good]
    print(f"icons: {sum(ok)}/{len(keys)} downloaded" + (f", missing: {missing}" if missing else ""))


if __name__ == "__main__":
    b = fetch_data() if "--icons-only" not in sys.argv else json.loads((DATA_DIR / "base.json").read_text(encoding="utf-8"))
    fetch_icons(b)
