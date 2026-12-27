"""Fetch, resize, and pack Midway of Madness icons into a compact base64 WebP atlas.

Downloads extracted official Dark Carnival VPK icons (heroes, souvenirs, items,
antiques, hero abilities, event NPCs, bosses, captains, event/item affixes, UI badges)
from midway-of-madness-wiki.pages.dev with Valve CDN fallback for any standard Dota 2
items or abilities not in the wiki manifest.

Resizes all raster images to tiny retina WebP thumbnails and stores deduplicated
data URIs in `data/icon_atlas.json` so `analysis/build_dashboard.py` can embed them
inline with full CSP compliance and zero external image requests.

Usage:
  python3 analysis/fetch_icons.py
"""

from __future__ import annotations

import base64
import concurrent.futures
import gzip
import io
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from build_lookups import parse_kv1_blocks
from item_catalog import build_item_catalog

try:
    from PIL import Image
except ImportError:  # Allow importing pure-Python VPK helpers without Pillow
    Image = None  # type: ignore[assignment]

WIKI_BASE = "https://midway-of-madness-wiki.pages.dev/"
VALVE_CDN = "https://cdn.cloudflare.steamstatic.com/apps/dota2/images/dota_react/"
USER_AGENT = "MidwayOfMadnessResearch/1.0 (local analytics dashboard)"

CACHE_DIR = Path("data/icons_cache")
ATLAS_PATH = Path("data/icon_atlas.json")
DASHBOARD_DATA_PATH = Path("output/dashboard_data.json")
MOM_ITEMS_PATH = Path("data/mom_items.json")
VPK_DIR = Path("data/vpk")


def http_get(url: str, timeout: int = 12, retries: int = 2) -> bytes | None:
    """Fetch bytes from URL with gzip support and light retries; returns None on 404."""
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept-Encoding": "gzip",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                return data
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 403, 410):
                return None
            if attempt == retries:
                return None
            time.sleep(0.4 * (attempt + 1))
        except Exception:
            if attempt == retries:
                return None
            time.sleep(0.4 * (attempt + 1))
    return None


def load_manifest() -> dict[str, dict[str, str]]:
    """Fetch and cache the Midway Wiki icons_manifest.json."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached = CACHE_DIR / "icons_manifest.json"
    if cached.exists() and cached.stat().st_size > 1000:
        return json.loads(cached.read_text(encoding="utf-8"))
    raw = http_get(WIKI_BASE + "data/icons_manifest.json")
    if not raw:
        raise RuntimeError("Failed to fetch icons_manifest.json from Midway Wiki")
    cached.write_bytes(raw)
    return json.loads(raw.decode("utf-8"))


def parse_vpk_affix_targets(path: Path) -> dict[str, str]:
    """Parse `npc_items_affixes.txt` or `npc_items_souvenir_affixes.txt`.

    Uses the tokenized KV1 parser (`parse_kv1_blocks`) rather than fragile brace-depth
    regex scanning. Returns mapping: internal affix item name -> target ability or relic key.
    """
    if not path.exists():
        return {}
    parsed = parse_kv1_blocks(path)
    blocks = parsed.get("DOTAAbilities", {})
    if not isinstance(blocks, dict):
        raise ValueError(f"VPK validation failed: {path.name} missing DOTAAbilities root block")
    out: dict[str, str] = {}
    for iname, props in blocks.items():
        if not isinstance(props, dict):
            continue
        av = props.get("AbilityValues")
        if isinstance(av, dict) and av:
            first_key = next(iter(av.keys()))
            if isinstance(first_key, str) and first_key.strip():
                out[iname] = first_key.strip()
    if len(blocks) > 10 and not out:
        raise ValueError(f"VPK validation failed: parsed 0 affix targets from {path.name}")
    return out


def parse_vpk_textures(paths: list[Path]) -> dict[str, str]:
    """Extract internal item/ability name -> AbilityTextureName via tokenized KV1 parsing."""
    out: dict[str, str] = {}
    for path in paths:
        if not path.exists():
            continue
        parsed = parse_kv1_blocks(path)
        blocks = parsed.get("DOTAAbilities", {})
        if not isinstance(blocks, dict):
            continue
        for iname, props in blocks.items():
            if not isinstance(props, dict):
                continue
            tex = props.get("AbilityTextureName")
            if isinstance(tex, str) and tex.strip():
                out[iname] = tex.strip()
    return out


def camel_to_snake(name: str) -> str:
    s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1).lower()


def encode_image_bytes(raw: bytes, ext: str, size: tuple[int, int], quality: int = 74) -> str | None:
    """Convert raw image bytes to a tiny data URI (WebP for rasters, base64 SVG for SVGs)."""
    if ext == ".svg":
        # Ensure pure vector SVG with no external href/http references
        txt = raw.decode("utf-8", errors="ignore")
        if "http://" in txt.lower() or "https://" in txt.lower():
            # Strip xmlns? No, xmlns="http://www.w3.org/2000/svg" is safe! Only block <image href="http...">
            if re.search(r"<image[^>]+https?://", txt, re.I):
                return None
        b64 = base64.b64encode(raw).decode("ascii")
        return f"data:image/svg+xml;base64,{b64}"

    try:
        with Image.open(io.BytesIO(raw)) as im:
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGBA")
            im = im.resize(size, Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, format="WEBP", quality=quality, method=4)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            return f"data:image/webp;base64,{b64}"
    except Exception:
        return None


def fetch_and_encode(
    spec: tuple[str, list[str], tuple[int, int]]
) -> tuple[str, str | None, str | None]:
    """Download first working URL from candidates (with local cache) and encode as data URI."""
    src_key, urls, size = spec
    safe_name = re.sub(r"[^a-zA-Z0-9_.-]+", "_", src_key)
    cache_file = CACHE_DIR / f"{safe_name}_{size[0]}x{size[1]}.datauri"
    if cache_file.exists():
        txt = cache_file.read_text(encoding="utf-8")
        if txt.startswith("data:image/"):
            return (src_key, txt, "cache")

    for url in urls:
        raw = http_get(url)
        if not raw:
            continue
        ext = ".svg" if url.lower().endswith(".svg") else ".bin"
        uri = encode_image_bytes(raw, ext, size)
        if uri:
            cache_file.write_text(uri, encoding="utf-8")
            return (src_key, uri, url)
    return (src_key, None, None)


def main() -> None:
    manifest = load_manifest()
    items_meta: dict[str, dict[str, Any]] = json.loads(MOM_ITEMS_PATH.read_text(encoding="utf-8"))
    dash: dict[str, Any] = json.loads(DASHBOARD_DATA_PATH.read_text(encoding="utf-8"))

    affix_to_ab = parse_vpk_affix_targets(VPK_DIR / "npc_items_affixes.txt")
    affix_to_sv = parse_vpk_affix_targets(VPK_DIR / "npc_items_souvenir_affixes.txt")
    vpk_textures = parse_vpk_textures([VPK_DIR / "items.txt", VPK_DIR / "npc_items_custom.txt"])

    # Display name -> preferred internal names (prefer non-recipe, then relic/dc/standard)
    disp_to_internals: dict[str, list[str]] = {}
    for meta in items_meta.values():
        dn = meta.get("display_name")
        iname = meta.get("internal_name")
        if dn and iname:
            disp_to_internals.setdefault(dn, []).append(iname)

    def pick_internal(dn: str) -> list[str]:
        cands = disp_to_internals.get(dn, [])
        # Sort so relics & non-recipes come first
        def score(x: str) -> tuple[int, int, str]:
            is_recipe = 1 if x.startswith("item_recipe_") else 0
            is_relic = 0 if "relic_" in x else 1
            return (is_recipe, is_relic, x)
        return sorted(dict.fromkeys(cands), key=score)

    # Collect all entities from dashboard_data.json
    heroes: set[str] = set(dash["hero_pools"].keys())
    item_display_names: set[str] = set()
    souv_display_names: set[str] = set()
    aug_display_names: set[str] = set()
    ev_npcs: set[str] = set()
    ev_picks: set[str] = set()
    inflictors: set[str] = set()
    attackers: set[str] = set()
    stages_top_attacker: dict[str, list[str]] = {}

    for pv in dash["hero_pools"].values():
        item_display_names.update(pv["pi"])
        item_display_names.update(pv["pa"])

    for dn in (dash.get("sim", {}).get("catalog") or {}).keys():
        item_display_names.add(dn)

    # Ensure every item in the full VPK item & antique catalog (including socket tools & all components) gets an icon
    for rec in (build_item_catalog().get("items") or {}).values():
        ik = rec.get("k")
        for rn in rec.get("raw") or []:
            item_display_names.add(rn)
            if ik:
                disp_to_internals.setdefault(rn, []).append(ik)
        pname = rec.get("name")
        if pname:
            item_display_names.add(pname)
            if ik:
                disp_to_internals.setdefault(pname, []).append(ik)

    for sl in dash["slices"].values():
        for h in sl["heroes"]:
            heroes.add(h["key"])
        for r in sl["gtc"] + sl["gbc"]:
            item_display_names.add(r["n"])
        for r in sl["gts"]:
            souv_display_names.add(r["n"])
        for np_row in sl.get("npcs", []):
            ev_npcs.add(np_row["npc"])
            for o in np_row.get("opts", []):
                ev_picks.add(o["n"])
        for sw_map in (sl.get("sw_g") or {}).values():
            item_display_names.update(sw_map.keys())
        for rm, rows in sl["sa"].items():
            for r in rows:
                inflictors.add(r["inflictor"])
                attackers.add(r["attacker"])
                stages_top_attacker.setdefault(rm, []).append(r["attacker"])
        for hv in sl["hd"].values():
            for r in hv["dp"] + hv["sd"]:
                souv_display_names.add(r["n"])
            for r in hv["ag"]:
                aug_display_names.add(r["n"])
            for r in hv["ev"]:
                ev_npcs.add(r["npc"])
                ev_picks.add(r["n"])
            for r in hv.get("ab", []):
                inflictors.add(r["k"])
            for r in hv.get("fm", []):
                inflictors.add(r["k"])
            for scv in hv["sc"].values():
                for k in ("cards", "scrolls", "ltos", "components"):
                    for r in scv[k]:
                        item_display_names.add(r["n"])

    # Registry of unique image downloads: src_key -> (candidate_urls, target_size)
    specs: dict[str, tuple[list[str], tuple[int, int]]] = {}

    def register(src_key: str, urls: list[str], size: tuple[int, int]) -> str:
        if src_key not in specs:
            specs[src_key] = (urls, size)
        return src_key

    # Helper to register a wiki manifest entry
    def reg_wiki(cat: str, key: str, size: tuple[int, int]) -> str | None:
        rel = manifest.get(cat, {}).get(key)
        if not rel:
            return None
        return register(f"wiki:{cat}:{key}", [WIKI_BASE + rel], size)

    def reg_ability_name(ab_name: str) -> str | None:
        # Try exact, with _dc, without _dc in wiki manifest first
        cands = [ab_name, f"{ab_name}_dc", re.sub(r"_dc$", "", ab_name)]
        # Also handle hero prefix quirks (e.g. wisp / timbersaw / windrunner)
        for c in cands:
            sk = reg_wiki("abilities", c, (36, 36))
            if sk:
                return sk
        # Fallback to Valve CDN
        urls = [f"{VALVE_CDN}abilities/{c}.png" for c in dict.fromkeys(cands)]
        return register(f"valve:ab:{ab_name}", urls, (36, 36))

    # 1. UI Icons
    ui_map: dict[str, str] = {}
    ui_want = {
        "logo": ("ui", "emblem_act2", (64, 64)),
        "cogs": ("ui", "cogs", (28, 28)),
        "gold": ("ui", "gold", (28, 28)),
        "antique": ("ui", "antique_badge", (28, 28)),
        "lives": ("ui", "lives", (28, 28)),
        "recipe": ("ui", "recipe", (40, 28)),
        "affix_socket": ("ui", "affix_socket", (32, 32)),
        "affix_legendary": ("ui", "affix_legendary", (36, 36)),
        "affix_rare": ("ui", "affix_rare", (36, 36)),
        "affix_uncommon": ("ui", "affix_uncommon", (36, 36)),
        "affix_common": ("ui", "affix_common", (36, 36)),
        "aghanim_shard": ("ui", "aghanim_shard", (36, 36)),
        "reroll": ("blessings", "shop_free_reroll", (32, 32)),
        "eldritch": ("ui", "eldritch", (32, 32)),
    }
    for uk, (cat, mk, sz) in ui_want.items():
        sk = reg_wiki(cat, mk, sz)
        if sk:
            ui_map[uk] = sk

    # 2. Heroes (31)
    hero_map: dict[str, str] = {}
    for hk in sorted(heroes):
        short = hk.replace("npc_dota_hero_", "")
        sk = reg_wiki("heroes", hk, (64, 36))
        if not sk:
            sk = register(f"valve:hero:{short}", [f"{VALVE_CDN}heroes/{short}.png"], (64, 36))
        hero_map[hk] = sk

    # 3. Event NPCs (all 17 incl. DoorPrize & SouvenirDealer -> official Crumpy portrait!)
    npc_map: dict[str, str] = {}
    crumpy_sk = reg_wiki("npcs", "crumpy", (36, 36))
    npc_fallbacks = {
        "DoorPrize": crumpy_sk or ui_map.get("logo"),
        "SouvenirDealer": crumpy_sk or reg_wiki("npcs", "bristleback_shop", (36, 36)) or ui_map.get("antique"),
    }
    npc_friendly_aliases = {
        "DoorPrize": "Crumpy (Door Prize)",
        "SouvenirDealer": "Crumpy (Souvenirs)",
        "OgreMagi": "Fortuna",
        "EggKeeper": "Eggmund",
        "LifeBroker": "Asmodeal",
        "Tonko": "Keeno",
        "ScrollDealer": "Pogo",
        "AugmentSmith": "Shifty",
        "AugmentTuner": "Smitty",
        "Scrappy": "Recycleseus",
    }
    for npc in sorted(ev_npcs):
        snake = camel_to_snake(npc)
        sk = reg_wiki("npcs", snake, (36, 36)) or npc_fallbacks.get(npc)
        if sk:
            npc_map[npc] = sk
            if npc in npc_friendly_aliases:
                npc_map[npc_friendly_aliases[npc]] = sk

    # 4. Items, Antiques, Souvenirs, Augments, Scrolls, Event Picks
    def resolve_internal_item(iname: str) -> str | None:
        # A. Direct souvenir match
        sk = reg_wiki("souvenirs", iname, (36, 36))
        if sk:
            return sk
        # B. Direct wiki item match
        sk = reg_wiki("items", iname, (44, 32))
        if sk:
            return sk
        # C. Direct event_affix / item_affix match
        sk = reg_wiki("event_affixes", iname, (36, 36))
        if sk:
            return sk
        sk = reg_wiki("item_affixes", iname, (36, 36))
        if sk:
            return sk
        # D. Souvenir augment -> parent souvenir icon!
        if iname in affix_to_sv:
            target_sv = affix_to_sv[iname]
            sk = reg_wiki("souvenirs", target_sv, (36, 36))
            if sk:
                return sk
        # E. Hero ability augment -> target hero ability icon!
        if iname in affix_to_ab:
            target_ab = affix_to_ab[iname]
            sk = reg_ability_name(target_ab)
            if sk:
                return sk
        # F. Generic affix naming fallback (e.g. item_dark_carnival_affix_relic_...)
        if iname.startswith("item_dark_carnival_affix_relic_"):
            rest = iname[len("item_dark_carnival_affix_relic_"):]
            # Longest prefix match against souvenirs
            for sv_key in sorted(manifest.get("souvenirs", {}).keys(), key=len, reverse=True):
                short_sv = sv_key.replace("item_dark_carnival_relic_", "")
                if rest.startswith(short_sv):
                    return reg_wiki("souvenirs", sv_key, (36, 36))
        if iname.startswith("item_dark_carnival_affix_"):
            rest = iname[len("item_dark_carnival_affix_"):]
            for ab_key in sorted(manifest.get("abilities", {}).keys(), key=len, reverse=True):
                ab_clean = re.sub(r"_dc$", "", ab_key)
                if rest.startswith(ab_key) or rest.startswith(ab_clean):
                    return reg_wiki("abilities", ab_key, (36, 36))
            # Generic stat affixes (e.g. bonus armor, damage, attack speed)
            if "socket_tool" in iname:
                return ui_map.get("affix_socket")
            return ui_map.get("affix_socket")
        # G. Recipes -> target item icon if available, else recipe icon
        if iname.startswith("item_recipe_"):
            base_item = "item_" + iname[len("item_recipe_"):]
            sk = resolve_internal_item(base_item)
            if sk:
                return sk
            return ui_map.get("recipe")
        # H. Antiques (item_dc_*) -> strip dc_ and check wiki items + VPK texture + Valve CDN
        cand_urls: list[str] = []
        if iname.startswith("item_dc_"):
            stripped = "item_" + iname[len("item_dc_"):]
            sk = reg_wiki("items", stripped, (44, 32))
            if sk:
                return sk
            tex = vpk_textures.get(iname) or vpk_textures.get(stripped)
            if tex:
                tclean = tex.split("/")[-1].removeprefix("item_")
                cand_urls.append(f"{VALVE_CDN}items/{tclean}.png")
            cand_urls.append(f"{VALVE_CDN}items/{iname[len('item_dc_'):]}.png")
            return register(f"valve:item:{iname}", list(dict.fromkeys(cand_urls)), (44, 32))
        # I. Standard Dota item -> VPK texture or Valve CDN
        if iname.startswith("item_"):
            tex = vpk_textures.get(iname)
            if tex:
                tclean = tex.split("/")[-1].removeprefix("item_")
                cand_urls.append(f"{VALVE_CDN}items/{tclean}.png")
            cand_urls.append(f"{VALVE_CDN}items/{iname[len('item_'):]}.png")
            return register(f"valve:item:{iname}", list(dict.fromkeys(cand_urls)), (44, 32))
        return None

    # Special manual aliases for non-item Event NPC option labels
    fragile_egg_sk = (
        reg_wiki("items", "item_dark_carnival_fragile_egg", (44, 32))
        or reg_wiki("npcs", "egg_keeper", (36, 36))
        or ui_map.get("gold")
    )
    extra_charge_sk = (
        reg_wiki("item_affixes", "item_dark_carnival_affix_item_extra_charge", (36, 36))
        or resolve_internal_item("item_dark_carnival_affix_item_extra_charge")
        or ui_map.get("affix_legendary")
    )
    special_display: dict[str, str | None] = {
        "gold": ui_map.get("gold"),
        "random gold": ui_map.get("gold"),
        "trade gold": ui_map.get("gold"),
        "take gold (+250–750g)": ui_map.get("gold"),
        "gamble gold (100–1000g)": ui_map.get("gold"),
        "safe gold (+300g)": ui_map.get("gold"),
        "trade life for gold (+800g)": ui_map.get("gold"),
        "gain": ui_map.get("gold"),
        "reroll": ui_map.get("reroll"),
        "tune augments": ui_map.get("reroll"),
        "duplicate": reg_wiki("items", "item_dark_carnival_socket_tool_duplicate", (44, 32)) or ui_map.get("affix_socket"),
        "duplicate augment": reg_wiki("items", "item_dark_carnival_socket_tool_duplicate", (44, 32)) or ui_map.get("affix_socket"),
        "fill": ui_map.get("affix_socket"),
        "fill augment slots": reg_wiki("npcs", "augment_smith", (36, 36)) or ui_map.get("affix_socket"),
        "collect augmented item": ui_map.get("affix_legendary") or ui_map.get("affix_socket"),
        "random affix": ui_map.get("affix_rare") or ui_map.get("affix_socket"),
        "random augment": ui_map.get("affix_rare") or ui_map.get("affix_socket"),
        "souvenir augment": ui_map.get("affix_legendary") or ui_map.get("affix_socket"),
        "legendary souvenir augment": ui_map.get("affix_legendary") or ui_map.get("affix_socket"),
        "rare souvenir augment": ui_map.get("affix_rare") or ui_map.get("affix_socket"),
        "2 augment cleansers": reg_wiki("items", "item_dark_carnival_socket_tool_cleanse", (44, 32)) or ui_map.get("affix_socket"),
        "hexed bargain (-10% shop)": reg_wiki("event_affixes", "item_dark_carnival_affix_event_npc_life_broker_shop_discount", (36, 36)) or ui_map.get("affix_socket"),
        "+1 item charge": extra_charge_sk,
        "take the egg (+500g quest)": fragile_egg_sk,
        "turn in egg (+500g)": fragile_egg_sk,
        "turn in egg (+1000g don)": fragile_egg_sk,
        "double or nothing (+1000g)": fragile_egg_sk,
        "give item": reg_wiki("npcs", "rubick", (36, 36)) or ui_map.get("antique"),
        "trade item to rubick": reg_wiki("npcs", "rubick", (36, 36)) or ui_map.get("antique"),
        "scrap": reg_wiki("items", "item_dark_carnival_socket_tool_extract", (44, 32)) or reg_wiki("npcs", "scrappy", (36, 36)),
        "scrap item (extract augments)": reg_wiki("items", "item_dark_carnival_socket_tool_extract", (44, 32)) or reg_wiki("npcs", "scrappy", (36, 36)),
        "support ability hoodwink acorn shot": reg_ability_name("hoodwink_acorn_shot"),
    }

    # Resolve ALL item/souvenir/augment/event-pick display names
    all_display_names = item_display_names | souv_display_names | aug_display_names | ev_picks
    item_map: dict[str, str] = {}
    unmapped_items: list[str] = []

    for dn in sorted(all_display_names):
        low = dn.lower().strip()
        if low in special_display and special_display[low]:
            item_map[dn] = special_display[low]  # type: ignore[assignment]
            continue
        internals = pick_internal(dn)
        found: str | None = None
        for iname in internals:
            found = resolve_internal_item(iname)
            if found:
                break
        if not found:
            # Handle "Recipe: X" display names just in case
            if dn.startswith("Recipe: "):
                base_dn = dn[len("Recipe: "):]
                for iname in pick_internal(base_dn):
                    found = resolve_internal_item(iname)
                    if found:
                        break
                if not found:
                    found = ui_map.get("recipe")
        if found:
            item_map[dn] = found
        else:
            unmapped_items.append(dn)

    # 5. Attackers (37) -> bosses & captains
    attacker_map: dict[str, str] = {}
    boss_alias_rules = [
        ("cogliacci", "cogliacci"),
        ("pugna", "pugna_automaton"),
        ("tidehunter", "tidehunter_automaton"),
        ("life_stealer", "life_stealer_automaton"),
        ("lifestealer", "life_stealer_automaton"),
        ("lich", "lich_automaton"),
        ("sven", "sven_automaton"),
        ("morphling", "morphling_automaton"),
        ("primal_beast", "primal_beast"),
        ("undying", "undying_clown"),
        ("broodmother", "broodmother"),
    ]
    for atk in sorted(attackers):
        sk = reg_wiki("captains", atk, (36, 36))
        if not sk:
            if "aghanim" in atk:
                sk = ui_map.get("aghanim_shard")
            elif "roshan" in atk:
                sk = register("valve:item:aegis", [f"{VALVE_CDN}items/aegis.png"], (44, 32))
            else:
                for sub, bkey in boss_alias_rules:
                    if sub in atk:
                        sk = reg_wiki("bosses", bkey, (52, 30))
                        break
        if not sk and atk.startswith("npc_dota_dark_carnival_"):
            maybe_hero = atk[len("npc_dota_dark_carnival_"):]
            if f"npc_dota_hero_{maybe_hero}" in manifest.get("heroes", {}):
                sk = reg_wiki("heroes", f"npc_dota_hero_{maybe_hero}", (52, 30))
            else:
                # Try generic clown creep icon if clown creep
                if "clown" in atk:
                    sk = reg_wiki("captains", "npc_dota_clown_melee_creep_medium", (36, 36))
        if not sk and ("clown" in atk or "jester" in atk):
            sk = reg_wiki("captains", "npc_dota_clown_melee_creep_medium", (36, 36))
        if not sk and ("scarab" in atk or "zealot" in atk or "bug" in atk or "beetle" in atk):
            sk = reg_wiki("captains", "npc_dota_dark_carnival_nyx_assassin", (36, 36))
        if not sk and ("frog" in atk or "polliwog" in atk):
            sk = reg_wiki("captains", "npc_dota_frog_melee_creep_medium", (36, 36))
        if not sk and ("spider" in atk or "brood" in atk):
            sk = reg_wiki("bosses", "broodmother", (52, 30))
        if not sk and "skeleton" in atk:
            sk = reg_ability_name("skeleton_king_vampiric_aura")
        if not sk and "plague_ward" in atk:
            sk = reg_ability_name("venomancer_plague_ward")
        if not sk and "warlock_golem" in atk:
            sk = reg_ability_name("warlock_rain_of_chaos")
        if not sk and "death_ward" in atk:
            sk = reg_ability_name("witch_doctor_death_ward")
        if not sk and "ursa_cub" in atk:
            sk = reg_wiki("heroes", "npc_dota_hero_ursa", (52, 30))
        if not sk and "stonehall" in atk:
            sk = reg_wiki("heroes", "npc_dota_hero_legion_commander", (52, 30))
        if not sk and "thinker" in atk:
            sk = ui_map.get("logo")
        if sk:
            attacker_map[atk] = sk

    # 6. Hero & Enemy Abilities / Inflictors
    ability_map: dict[str, str] = {}
    # Known Valve / Wiki ability icon mappings for hero sub-abilities & Dark Carnival enemy spells
    inflictor_overrides: dict[str, str] = {
        "bex_unstoppable_madness_dc": "bex_madness",
        "marci_grapple_throw_dc": "marci_grapple_dc",
        "techies_suicide_launch_dc": "techies_suicide",
        "shredder_twisted_chakram": "shredder_chakram_2",
        "dark_carnival_aghanim_shard_attack": "dark_carnival_aghanim_crystal_attack",
        "dark_carnival_aghanim_spear": "rubick_telekinesis",
        "dark_carnival_aghanim_staff_beams": "rubick_fade_bolt",
        "dark_carnival_aghanim_summon_portals": "dark_carnival_aghanim_spell_swap",
        "dark_carnival_whoopie_blast": "ringmaster_whoopee_cushion",
        "pie_catapult_pie_launch": "ringmaster_weighted_pie",
        "jester_arrow_barrage": "drow_ranger_multishot",
        "dark_carnival_frog_shaman_swing": "shadow_shaman_voodoo",
        "dark_carnival_frogmen_tendrils_of_the_deep": "tidehunter_ravage",
        "dark_carnival_tendril_of_beyond_strike": "enigma_black_hole",
        "dark_carnival_lich_automaton_chain_frost_linear": "lich_chain_frost",
        "dark_carnival_lich_automaton_lich_frost_shield": "lich_frost_shield",
        "dark_carnival_lich_automaton_icicle": "lich_frost_nova",
        "dark_carnival_lich_automaton_icicle_bomb": "lich_sinister_gaze",
        "dark_carnival_lich_automaton_hypothermia": "ancient_apparition_ice_blast",
        "dark_carnival_life_stealer_automaton_infest": "life_stealer_infest",
        "dark_carnival_life_stealer_automaton_infest_ally": "life_stealer_infest",
        "dark_carnival_life_stealer_automaton_swipe": "life_stealer_feast",
        "dark_carnival_life_stealer_automaton_open_wounds": "life_stealer_open_wounds",
        "dark_carnival_life_stealer_automaton_rage": "life_stealer_rage",
        "dark_carnival_pugna_automaton_nether_blast": "pugna_nether_blast",
        "dark_carnival_pugna_automaton_nether_ward": "pugna_nether_ward",
        "dark_carnival_pugna_automaton_summon_wards": "pugna_nether_ward",
        "dark_carnival_pugna_automaton_life_drain": "pugna_life_drain",
        "dark_carnival_pugna_automaton_decrepify": "pugna_decrepify",
        "dark_carnival_tidehunter_automaton_ravage": "tidehunter_ravage",
        "dark_carnival_tidehunter_automaton_gush": "tidehunter_gush",
        "dark_carnival_tidehunter_automaton_anchor_smash": "tidehunter_anchor_smash",
        "dark_carnival_sven_automaton_storm_bolt": "sven_storm_bolt",
        "dark_carnival_sven_automaton_storm_hammer": "sven_storm_bolt",
        "dark_carnival_sven_automaton_great_cleave": "sven_great_cleave",
        "dark_carnival_sven_automaton_cleave_wave": "sven_great_cleave",
        "dark_carnival_sven_automaton_cleaving_strike": "sven_great_cleave",
        "dark_carnival_sven_automaton_gods_strength": "sven_gods_strength",
        "dark_carnival_morphling_automaton_waveform": "morphling_waveform",
        "dark_carnival_morphling_automaton_str_waveform": "morphling_waveform",
        "dark_carnival_morphling_automaton_tidal_wave": "morphling_waveform",
        "dark_carnival_morphling_automaton_adaptive_strike": "morphling_adaptive_strike_agi",
        "dark_carnival_morphling_automaton_agi_adaptive_strike": "morphling_adaptive_strike_agi",
        "dark_carnival_morphling_automaton_crystal_maiden_freezing_field": "crystal_maiden_freezing_field",
        "dark_carnival_morphling_automaton_lina_dragon_slave": "lina_dragon_slave",
        "dark_carnival_morphling_automaton_mirana_starstorm": "mirana_starfall",
        "dark_carnival_morphling_automaton_morph_dark_seer_ion_shell": "dark_seer_ion_shell",
        "dark_carnival_morphling_automaton_morph_dazzle_poison_touch": "dazzle_poison_touch",
        "dark_carnival_morphling_automaton_muerta_the_calling": "muerta_the_calling",
        "dark_carnival_morphling_automaton_snapfire_scatterblast": "snapfire_scatterblast",
        "dark_carnival_morphling_automaton_sniper_shrapnel": "sniper_shrapnel",
        "dark_carnival_morphling_automaton_timbersaw_chakram": "shredder_chakram",
        "dark_carnival_morphling_automaton_venomancer_venomous_gale": "venomancer_venomous_gale",
        "dark_carnival_morphling_automaton_windrunner_focus_fire": "windrunner_focusfire",
        "dark_carnival_faceless_void_time_zone_bolt": "faceless_void_time_dilation",
        "dark_carnival_faceless_void_chronosphere": "faceless_void_chronosphere",
        "dark_carnival_primal_beast_onslaught": "primal_beast_onslaught",
        "dark_carnival_primal_beast_boss_onslaught": "primal_beast_onslaught",
        "dark_carnival_primal_beast_trample": "primal_beast_trample",
        "dark_carnival_primal_beast_pulverize": "primal_beast_pulverize",
        "dark_carnival_primal_beast_rock_throw": "primal_beast_rock_throw",
        "dark_carnival_broodmother_spawn_spiderlings": "broodmother_spawn_spiderlings",
        "dark_carnival_undying_decay": "undying_decay",
        "dark_carnival_undying_tombstone": "undying_tombstone",
        "dark_carnival_undead_tusk_bone_ball": "tusk_snowball",
        "dark_carnival_undead_tusk_walrus_kick": "tusk_walrus_kick",
        "dark_carnival_roshan_slam": "roshan_slam",
        "dark_carnival_roshan_grab_and_throw": "roshan_slam",
        "roshan_slam": "roshan_slam",
        "dark_carnival_sniper_assassinate": "sniper_assassinate",
        "dark_carnival_sniper_shrapnel": "sniper_shrapnel",
        "dark_carnival_mirana_arrow": "mirana_arrow",
        "dark_carnival_death_prophet_carrion_swarm": "death_prophet_carrion_swarm",
        "dark_carnival_death_prophet_exorcism": "death_prophet_exorcism",
        "dark_carnival_monkey_king_boundless_strike": "monkey_king_boundless_strike",
        "dark_carnival_naga_siren_rip_tide": "naga_siren_rip_tide",
        "dark_carnival_techies_land_mines": "techies_land_mines",
        "dark_carnival_venomancer_venomous_gale": "venomancer_venomous_gale",
        "dark_carnival_pudge_meat_hook": "pudge_meat_hook",
        "dark_carnival_pudge_rot": "pudge_rot",
        "dark_carnival_gyrocopter_call_down": "gyrocopter_call_down",
        "dark_carnival_phoenix_supernova": "phoenix_supernova",
        "dark_carnival_phoenix_sun_ray": "phoenix_sun_ray",
        "dark_carnival_snapfire_mortimer_kisses": "snapfire_mortimer_kisses",
    }
    for inf in sorted(inflictors):
        if not inf:
            continue
        if inf == "auto_attack":
            ability_map[inf] = register("valve:item:blades_of_attack", [f"{VALVE_CDN}items/blades_of_attack.png"], (36, 36))
            continue
        if inf.startswith("item_dark_carnival_relic_"):
            sk = reg_wiki("souvenirs", inf, (36, 36))
            if sk:
                ability_map[inf] = sk
                continue
        if inf.startswith("item_"):
            sk = resolve_internal_item(inf)
            if sk:
                ability_map[inf] = sk
                continue
        if inf == "ranged_clown_attack":
            sk = reg_wiki("captains", "npc_dota_ranged_clown", (36, 36))
            if sk:
                ability_map[inf] = sk
                continue
        if inf in manifest.get("abilities", {}):
            ability_map[inf] = reg_wiki("abilities", inf, (36, 36))  # type: ignore[assignment]
            continue
        if inf in inflictor_overrides:
            ov = inflictor_overrides[inf]
            if ov == "shredder_chakram_2":
                # Try Valve CDN shredder_chakram_2, fallback to wiki shredder_chakram
                rel_ch = manifest.get("abilities", {}).get("shredder_chakram")
                urls = [f"{VALVE_CDN}abilities/shredder_chakram_2.png"]
                if rel_ch:
                    urls.append(WIKI_BASE + rel_ch)
                ability_map[inf] = register("valve:ab:shredder_twisted_chakram", urls, (36, 36))
            else:
                ability_map[inf] = reg_ability_name(ov)  # type: ignore[assignment]
            continue
        # Clean prefixes and probe Valve/wiki abilities
        cleaned = inf
        cleaned = re.sub(r"^dark_carnival_", "", cleaned)
        cleaned = re.sub(r"_automaton_", "_", cleaned)
        no_dc = re.sub(r"_dc$", "", cleaned)
        if cleaned in manifest.get("abilities", {}):
            ability_map[inf] = reg_wiki("abilities", cleaned, (36, 36))  # type: ignore[assignment]
        elif no_dc in manifest.get("abilities", {}):
            ability_map[inf] = reg_wiki("abilities", no_dc, (36, 36))  # type: ignore[assignment]
        elif f"{cleaned}_dc" in manifest.get("abilities", {}):
            ability_map[inf] = reg_wiki("abilities", f"{cleaned}_dc", (36, 36))  # type: ignore[assignment]
        else:
            # Try Valve CDN directly — if it 404s, fetch_and_encode returns None and JS cleanly falls back!
            cands = list(dict.fromkeys([f"{VALVE_CDN}abilities/{no_dc}.png", f"{VALVE_CDN}abilities/{cleaned}.png"]))
            ability_map[inf] = register(f"valve:inf:{inf}", cands, (36, 36))

    # 7. Stage icons (bosses + non-boss stages from top captain attacker)
    stage_map: dict[str, str] = {}
    stage_boss_overrides = {
        "cogliacci_arena": ("bosses", "cogliacci", (52, 30)),
        "pugna_arena": ("bosses", "pugna_automaton", (52, 30)),
        "tidehunter_arena": ("bosses", "tidehunter_automaton", (52, 30)),
        "lifestealer_arena": ("bosses", "life_stealer_automaton", (52, 30)),
        "lich_arena": ("bosses", "lich_automaton", (52, 30)),
        "sven_arena": ("bosses", "sven_automaton", (52, 30)),
        "morphling_arena": ("bosses", "morphling_automaton", (52, 30)),
        "aghanim_arena": ("ui", "aghanim_shard", (36, 36)),
        "cosmic_arena": ("captains", "npc_dota_dark_carnival_cosmic_horror", (36, 36)),
        "outworld_grove": ("captains", "npc_dota_dark_carnival_cosmic_jelly", (36, 36)),
        "swamp": ("captains", "npc_dota_dark_carnival_frog_shaman", (36, 36)),
        "mire": ("captains", "npc_dota_dark_carnival_bubble_frog", (36, 36)),
        "wetlands": ("captains", "npc_dota_giga_melee_frog", (36, 36)),
        "seal_river": ("captains", "npc_dota_dark_carnival_undead_ogre_seal", (36, 36)),
        "gloom": ("captains", "npc_dota_dark_carnival_gaoler", (36, 36)),
        "meadow": ("captains", "npc_dota_clown_melee_creep_medium", (36, 36)),
        "oasis": ("captains", "npc_dota_dark_carnival_frog_mystic", (36, 36)),
        "ball_park": ("captains", "npc_dota_pie_catapult", (36, 36)),
        "love_tunnel": ("captains", "npc_dota_dark_carnival_whoopie_clown", (36, 36)),
        "rolling_globe_arena": ("captains", "npc_dota_giant_melee_clown", (36, 36)),
        "tight_rope_arena": ("captains", "npc_dota_clown_melee_creep_medium", (36, 36)),
    }
    all_rooms: set[str] = set()
    for sl in dash["slices"].values():
        for st in sl["stages"]:
            all_rooms.add(st["room"])
    for rm in sorted(all_rooms):
        if rm in stage_boss_overrides:
            cat, mk, sz = stage_boss_overrides[rm]
            sk = reg_wiki(cat, mk, sz)
            if sk:
                stage_map[rm] = sk
                continue
        # Otherwise match room name against bosses, or pick first mapped top attacker
        matched: str | None = None
        for sub, bkey in boss_alias_rules:
            if sub in rm:
                matched = reg_wiki("bosses", bkey, (52, 30))
                break
        if not matched:
            for atk in stages_top_attacker.get(rm, []):
                if atk in attacker_map:
                    matched = attacker_map[atk]
                    break
        if matched:
            stage_map[rm] = matched

    # Download & encode all unique image specs in parallel
    spec_list = [(k, urls, sz) for k, (urls, sz) in specs.items()]
    print(f"Fetching/encoding {len(spec_list)} unique icon assets (cached in {CACHE_DIR})...")
    t0 = time.time()
    resolved_uris: dict[str, str] = {}
    failed_specs: list[str] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        for src_key, uri, origin in pool.map(fetch_and_encode, spec_list):
            if uri:
                resolved_uris[src_key] = uri
            else:
                failed_specs.append(src_key)

    elapsed = time.time() - t0

    # Keep only mappings whose src_key actually succeeded
    def prune(m: dict[str, str]) -> dict[str, str]:
        return {k: v for k, v in m.items() if v in resolved_uris}

    hero_map = prune(hero_map)
    item_map = prune(item_map)
    npc_map = prune(npc_map)
    stage_map = prune(stage_map)
    ability_map = prune(ability_map)
    attacker_map = prune(attacker_map)
    ui_map = prune(ui_map)

    # Compact deduplicated image list
    used_keys = sorted(
        set(hero_map.values())
        | set(item_map.values())
        | set(npc_map.values())
        | set(stage_map.values())
        | set(ability_map.values())
        | set(attacker_map.values())
        | set(ui_map.values())
    )
    key_to_idx = {k: i for i, k in enumerate(used_keys)}
    images_list = [resolved_uris[k] for k in used_keys]

    def remap(m: dict[str, str]) -> dict[str, int]:
        return {k: key_to_idx[v] for k, v in m.items()}

    atlas = {
        "meta": {
            "unique_images": len(images_list),
            "heroes_mapped": f"{len(hero_map)}/{len(heroes)}",
            "items_mapped": f"{len(item_map)}/{len(all_display_names)}",
            "npcs_mapped": f"{len(npc_map)}/{len(ev_npcs)}",
            "stages_mapped": f"{len(stage_map)}/{len(all_rooms)}",
            "abilities_mapped": f"{len(ability_map)}/{len(inflictors - {'auto_attack', ''})}",
            "attackers_mapped": f"{len(attacker_map)}/{len(attackers)}",
        },
        "images": images_list,
        "hero": remap(hero_map),
        "item": remap(item_map),
        "npc": remap(npc_map),
        "stage": remap(stage_map),
        "ability": remap(ability_map),
        "attacker": remap(attacker_map),
        "ui": remap(ui_map),
    }

    ATLAS_PATH.parent.mkdir(parents=True, exist_ok=True)
    ATLAS_PATH.write_text(json.dumps(atlas, separators=(",", ":")), encoding="utf-8")
    atlas_kb = ATLAS_PATH.stat().st_size / 1024

    print(f"Done in {elapsed:.1f}s -> {ATLAS_PATH} ({atlas_kb:.1f} KB)")
    print("Coverage:", json.dumps(atlas["meta"], indent=2))

    # Report any remaining misses for items / abilities / attackers so we can inspect
    missed_items = sorted(all_display_names - set(item_map.keys()))
    missed_attackers = sorted(attackers - set(attacker_map.keys()))
    missed_stages = sorted(all_rooms - set(stage_map.keys()))
    missed_valve = [k for k in failed_specs if not k.startswith("valve:inf:")]
    if missed_items:
        print(f"Missed display items ({len(missed_items)}):", missed_items[:25])
    if missed_valve:
        print(f"Failed non-inflictor fetches ({len(missed_valve)}):", missed_valve[:25])
    if missed_attackers:
        print(f"Missed attackers ({len(missed_attackers)}):", missed_attackers[:20])
    if missed_stages:
        print(f"Missed stages ({len(missed_stages)}):", missed_stages[:20])


if __name__ == "__main__":
    main()
