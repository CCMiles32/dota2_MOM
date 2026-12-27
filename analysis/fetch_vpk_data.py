"""Download official Valve Dark Carnival / Midway of Madness data files from SteamTracking/GameTracking-Dota2.

Tries the active `master` branch first and falls back automatically to a pinned known-good
commit SHA (`FALLBACK_COMMIT_SHA`) so the repository remains reproducible even after Valve
eventually removes seasonal Dark Carnival files from the live Dota 2 client.
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path
import requests

REPO_SLUG = "SteamTracking/GameTracking-Dota2"
DEFAULT_REF = "master"
# Known-good GameTracking-Dota2 commit containing complete Dark Carnival / Midway of Madness VPK files
FALLBACK_COMMIT_SHA = "e191b762894441f1742a056d0c7ea36ea74cc3f0"
OUT_DIR = Path("data/vpk")

FILES: dict[str, str] = {
    "dark_carnival_game_mode.vdata": "game/dota/pak01_dir/scripts/dark_carnival_game_mode.vdata",
    "dark_carnival_game_mode_item_pool.vdata": "game/dota/pak01_dir/scripts/dark_carnival_game_mode_item_pool.vdata",
    "dark_carnival_game_mode_item_rarity.vdata": "game/dota/pak01_dir/scripts/dark_carnival_game_mode_item_rarity.vdata",
    "dark_carnival_game_mode_modifiers.vdata": "game/dota/pak01_dir/scripts/dark_carnival_game_mode_modifiers.vdata",
    "blessings.vdata": "game/dota/pak01_dir/scripts/events/dark_carnival/blessings.vdata",
    "npc_ability_ids_dark_carnival_addon.txt": "game/dota/pak01_dir/scripts/npc/dark_carnival_addon_copy/npc_ability_ids_dark_carnival_addon.txt",
    "npc_ability_ids_custom.txt": "game/dota_addons/dark_carnival/scripts/npc/npc_ability_ids_custom.txt",
    "npc_items_custom.txt": "game/dota_addons/dark_carnival/scripts/npc/npc_items_custom.txt",
    "npc_items_affixes.txt": "game/dota_addons/dark_carnival/scripts/npc/npc_items_affixes.txt",
    "npc_items_souvenir_affixes.txt": "game/dota_addons/dark_carnival/scripts/npc/npc_items_souvenir_affixes.txt",
    "npc_items_affixes_event_npcs.txt": "game/dota_addons/dark_carnival/scripts/npc/npc_items_affixes_event_npcs.txt",
    "npc_items_relics.txt": "game/dota_addons/dark_carnival/scripts/npc/npc_items_relics.txt",
    "npc_items_levels_override.txt": "game/dota_addons/dark_carnival/scripts/npc/npc_items_levels_override.txt",
    "items.txt": "game/dota/pak01_dir/scripts/npc/items.txt",
    "dark_carnival_game_mode_english.txt": "game/dota/pak01_dir/resource/localization/dark_carnival_game_mode_english.txt",
    "addon_english.txt": "game/dota_addons/dark_carnival/resource/addon_english.txt",
    "dark_carnival_item_rarity_english.txt": "game/dota_addons/dark_carnival/resource/localization/vdata/dark_carnival_item_rarity/dark_carnival_item_rarity_english.txt",
}


def raw_url(ref: str, repo_path: str) -> str:
    return f"https://raw.githubusercontent.com/{REPO_SLUG}/{ref}/{repo_path}"


def fetch_file(sess: requests.Session, repo_path: str, refs: list[str]) -> tuple[bytes | None, str | None, int | None]:
    last_status: int | None = None
    for ref in refs:
        url = raw_url(ref, repo_path)
        for attempt in range(1, 4):
            try:
                r = sess.get(url, timeout=30)
                last_status = r.status_code
                if r.ok:
                    return r.content, ref, r.status_code
                if r.status_code == 404:
                    break  # Try next fallback ref immediately
                time.sleep(1.5 * attempt)
            except Exception:
                if attempt < 3:
                    time.sleep(1.5 * attempt)
    return None, None, last_status


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch Valve Dark Carnival VPK files from SteamTracking/GameTracking-Dota2.")
    parser.add_argument("--ref", default=DEFAULT_REF, help=f"Primary git ref/SHA (default: {DEFAULT_REF}).")
    parser.add_argument("--force", action="store_true", help="Re-download files even if already present locally.")
    args = parser.parse_args()

    refs = [args.ref]
    if args.ref != FALLBACK_COMMIT_SHA:
        refs.append(FALLBACK_COMMIT_SHA)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    sess = requests.Session()
    failures = 0
    for local_name, repo_path in FILES.items():
        dst = OUT_DIR / local_name
        if not args.force and dst.exists() and dst.stat().st_size > 0:
            print(f"  SKIP {local_name:42s} ({dst.stat().st_size/1024:7.1f} KB)")
            continue
        content, used_ref, status = fetch_file(sess, repo_path, refs)
        if content is not None:
            dst.write_bytes(content)
            ref_tag = "" if used_ref == args.ref else f" [fallback {used_ref[:8]}]"
            print(f"  OK   {local_name:42s} ({len(content)/1024:7.1f} KB){ref_tag}")
        else:
            failures += 1
            print(f"  ERR  {local_name:42s} HTTP {status}")
    if failures:
        raise SystemExit(f"Failed to download {failures} VPK file(s).")


if __name__ == "__main__":
    main()
