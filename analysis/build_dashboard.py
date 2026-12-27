"""Build a compact, self-contained, five-page Midway of Madness HTML dashboard.

Reads extracted frontend templates/assets from `analysis/dashboard/`:
  - `template.html`  (5-page responsive layout)
  - `theme.css`      (dark/light CSS custom properties)
  - `app.js`         (data loader, Page 1 Overview, Page 2 Hero & Round Explorer)
  - `simulator.js`   (Page 3 Shop Decision Simulator — unified with Python shop_simulator.py)
  - `items.js`       (Page 5 Items, Costs & Antique Crafting Guide + Owned-Component Calculator)
  - `upgrades.js`    (Page 4 1–80 Upgrade Planner + async gzip bootstrapper)

By default, dictionary-encodes and gzip-compresses (`compresslevel=9`) the analytics
payload into a base64 `<script id="mom-data-gz">` block decoded natively via browser
`DecompressionStream('gzip')`, shrinking `output/dashboard.html` from ~49 MB to ~2–3 MB.

Usage:
  python3 analysis/build_dashboard.py
  python3 analysis/build_dashboard.py --out-html output/dashboard.html
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import os
from pathlib import Path
from typing import Any

from item_catalog import build_item_catalog

DASHBOARD_ASSETS_DIR = Path(__file__).resolve().parent / "dashboard"


def pack_multi_diff_data(d: dict[str, Any], atlas: dict[str, Any] | None = None) -> dict[str, Any]:
    """Dictionary-encode all difficulty slices with one shared string table + icon indices."""
    strings: list[str] = []
    str_idx: dict[str, int] = {}

    def intern(s: Any) -> int:
        val = str(s or "")
        if val not in str_idx:
            str_idx[val] = len(strings)
            strings.append(val)
        return str_idx[val]

    def pack_shop(rows: list[dict[str, Any]]) -> list[list[Any]]:
        return [
            [
                intern(r["n"]),
                r["o"],
                r["br"],
                r["wpa"],
                int(r["cost"] or 0),
                r["w1k"],
                r.get("wr"),
                r.get("wd"),
            ]
            for r in rows
        ]

    item_img_map = (atlas or {}).get("item", {})

    packed_slices: dict[str, Any] = {}
    for skey, sl in d["slices"].items():
        hd_c: dict[str, Any] = {}
        for hk, hv in sl["hd"].items():
            sc_c: dict[str, Any] = {}
            for sck, scv in hv["sc"].items():
                sc_c[sck] = [
                    pack_shop(scv["cards"]),
                    pack_shop(scv["scrolls"]),
                    pack_shop(scv["ltos"]),
                    pack_shop(scv["components"]),
                ]
            hd_c[hk] = {
                "dp": [
                    [intern(r["n"]), r["o"], r["pr"], r["wpa"], r.get("wr"), r.get("wd"), r.get("b", 0)]
                    for r in hv["dp"]
                ],
                "sd": [
                    [intern(r["n"]), r["o"], r["pr"], r["wpa"], r.get("wr"), r.get("wd"), r.get("b", 0)]
                    for r in hv["sd"]
                ],
                "ev": [
                    [
                        intern(r["npc"]),
                        intern(r["n"]),
                        r["o"],
                        r["pr"],
                        r["wpa"],
                        r.get("wr"),
                        r.get("wd"),
                        int(r.get("cost") or 0),
                        int(r.get("rew") or 0),
                        r.get("b", 0),
                    ]
                    for r in hv["ev"]
                ],
                "ne": [
                    [intern(r["npc"]), r["enc"], r["take"], r.get("use_wpa"), r.get("use_wd")]
                    for r in hv.get("ne", [])
                ],
                "ag": [
                    [intern(r["n"]), r["o"], r["br"], r["wpa"], r.get("wr"), r.get("wd")]
                    for r in hv["ag"]
                ],
                "ab": [
                    [
                        intern(a["k"]),
                        intern(a["n"]),
                        {"physical": "P", "magical": "M", "pure": "U", "utility": "S"}.get(a["dt"], "-"),
                        a["dmg_pg"],
                        a["share"],
                        a["casts_pg"],
                        a["mean"],
                        a["max"],
                        a["lvl"],
                        a["r4"],
                        a["kit"],
                        a.get("heal_pg", 0),
                    ]
                    for a in hv.get("ab", [])
                ],
                "fm": [
                    [intern(f["k"]), intern(f["n"]), f["o"], f["pr"], f["wpa"]]
                    for f in hv.get("fm", [])
                ],
                "sw": {intern(k): v for k, v in (hv.get("sw") or {}).items()},
                "ssw": {intern(k): v for k, v in (hv.get("ssw") or {}).items()},
                "sc": sc_c,
                "rd": hv.get("rd", []),
                "cv": hv["cv"],
            }

        sa_c: dict[str, Any] = {}
        for rm, rows in sl["sa"].items():
            sa_c[rm] = [
                [
                    intern(r["attacker"]),
                    intern(r["inflictor"]),
                    {"physical": "P", "magical": "M", "pure": "U"}.get(r["dtype"], "-"),
                    r["hits"],
                    r["dmg"],
                    r["mean"],
                    r["max"],
                    r["lt50"],
                    r["m250"],
                    r["b750"],
                    r["nuke"],
                    r.get("kills", 0),
                ]
                for r in rows
            ]

        st_c: dict[str, Any] = {}
        for rm, rows in sl["st"].items():
            st_c[rm] = [[r["s"], r["taken"], r["dealt"], r.get("d100", 0), r.get("dr100", 0)] for r in rows]

        heroes_c = []
        for h in sl["heroes"]:
            h_copy = dict(h)
            ts_idx = item_img_map.get(h.get("top_souvenir", ""))
            if ts_idx is not None:
                h_copy["ts_i"] = ts_idx
            heroes_c.append(h_copy)

        npcs_c = [
            [
                intern(x["npc"]),
                x["enc"],
                x["take"],
                x["use_wpa"],
                x["min_r"],
                x["max_r"],
                [
                    [
                        intern(o["n"]),
                        o["o"],
                        o["pr"],
                        o["wpa"],
                        int(o["cost"] or 0),
                        int(o.get("rew") or 0),
                        o.get("wr"),
                        o.get("wd"),
                        o.get("b", 0),
                    ]
                    for o in x.get("opts", [])
                ],
                intern(x.get("label", x["npc"])),
                intern(x.get("role", "")),
                int(x.get("opt_obj", 0)),
                x.get("use_wd"),
            ]
            for x in sl.get("npcs", [])
        ]
        sw_g_c = {
            tk: {intern(k): v for k, v in mp.items()}
            for tk, mp in (sl.get("sw_g") or {}).items()
        }

        packed_slices[skey] = {
            "kpis": sl["kpis"],
            "rnds": sl.get("rnds", []),
            "ds": sl.get("ds", {}),
            "stages": sl["stages"],
            "sa": sa_c,
            "st": st_c,
            "pc": sl["pc"],
            "sp": sl["sp"],
            "md": sl["md"],
            "npcs": npcs_c,
            "sw_g": sw_g_c,
            "gtc": pack_shop(sl["gtc"]),
            "gbc": pack_shop(sl["gbc"]),
            "gts": [[intern(r["n"]), r["o"], r["pr"], r["wpa"]] for r in sl["gts"]],
            "heroes": heroes_c,
            "hd": hd_c,
            "upg": sl.get("upg") or {},
        }

    pools_c = {
        hk: {
            "pi": [intern(x) for x in pv.get("pi", [])],
            "pa": [intern(x) for x in pv.get("pa", [])],
            "ps": [intern(x) for x in pv.get("ps", [])],
            "pf": [intern(x) for x in pv.get("pf", [])],
            "psc_ab": [intern(x) for x in pv.get("psc_ab", [])],
            "psc_sv": [intern(x) for x in pv.get("psc_sv", [])],
        }
        for hk, pv in d["hero_pools"].items()
    }

    sim_raw = d.get("sim") or {}
    sim_cat_c: dict[int, list[Any]] = {}
    for dn, rec in (sim_raw.get("catalog") or {}).items():
        sim_cat_c[intern(dn)] = [rec[0], rec[1], [intern(c) for c in rec[2]], rec[3]]
    lto_upg_c = {
        hk: {intern(b): intern(u) for b, u in mp.items()}
        for hk, mp in (sim_raw.get("lto_upgrades") or {}).items()
    }
    sim_c = {
        "params": sim_raw.get("params") or {},
        "lto_shared": [intern(x) for x in (sim_raw.get("lto_shared") or [])],
        "lto_upg": lto_upg_c,
        "shared_scrolls": [intern(x) for x in (sim_raw.get("shared_scrolls") or [])],
        "cat": sim_cat_c,
    }

    npc_img_map = (atlas or {}).get("npc", {})
    ab_img_map = (atlas or {}).get("ability", {})
    atk_img_map = (atlas or {}).get("attacker", {})

    si_map: dict[int, int] = {}
    ni_map: dict[int, int] = {}
    abi_map: dict[int, int] = {}
    ati_map: dict[int, int] = {}
    for idx, s in enumerate(strings):
        if s in item_img_map:
            si_map[idx] = item_img_map[s]
        if s in npc_img_map:
            ni_map[idx] = npc_img_map[s]
        if s in ab_img_map:
            abi_map[idx] = ab_img_map[s]
        if s in atk_img_map:
            ati_map[idx] = atk_img_map[s]

    # Pack complete VPK item, cost, stat, and antique crafting-tree catalog
    ic_raw = d.get("item_catalog") or {}
    ic_items_c: dict[str, dict[str, Any]] = {}
    for ik, rec in (ic_raw.get("items") or {}).items():
        img_idx = item_img_map.get(rec["name"])
        if img_idx is None:
            for rn in rec.get("raw") or []:
                if rn in item_img_map:
                    img_idx = item_img_map[rn]
                    break
        raw_sidxs = [str_idx[rn] for rn in (rec.get("raw") or []) if rn in str_idx]
        if rec["name"] in str_idx and str_idx[rec["name"]] not in raw_sidxs:
            raw_sidxs.append(str_idx[rec["name"]])
        ic_items_c[ik] = {
            "k": ik,
            "n": rec["name"],
            "rs": raw_sidxs,
            "al": rec.get("alias", ""),
            "r": rec["role"],
            "c": rec["cost"],
            "dc": rec["disc"],
            "rc": rec["rc"],
            "rec": rec["rec"],
            "in": rec["into"],
            "ants": rec["ants"],
            "ant": rec["ant"],
            "core": rec["core"],
            "lto": rec["lto"],
            "tool": rec["tool"],
            "cust": rec["cust"],
            "h": rec["heroes"],
            "lu": rec["lto_upg"],
            "st": rec["stats"],
            "d": rec["desc"],
            "cd": rec.get("cd", ""),
            "mc": rec.get("mc", ""),
            "img": img_idx,
        }
    ic_c = {
        "items": ic_items_c,
        "rules": ic_raw.get("rules") or {},
    }

    out = {
        "S": strings,
        "I": (atlas or {}).get("images", []),
        "UI": (atlas or {}).get("ui", {}),
        "HI": (atlas or {}).get("hero", {}),
        "STI": (atlas or {}).get("stage", {}),
        "SI": si_map,
        "NI": ni_map,
        "ABI": abi_map,
        "ATI": ati_map,
        "gm": d["global_meta"],
        "df": d["diff_filters"],
        "diffs": d["difficulties"],
        "pools": pools_c,
        "hdiffs": d["hero_diffs"],
        "sim": sim_c,
        "bt": d.get("blessing_tree") or {},
        "IC": ic_c,
        "slices": packed_slices,
    }
    if "slices_dir" in d:
        out["slices_dir"] = d["slices_dir"]
    return out


def render_dashboard_html(
    compact: dict[str, Any],
    *,
    for_artifact: bool = False,
    compress: bool = True,
    assets_dir: Path = DASHBOARD_ASSETS_DIR,
) -> str:
    """Assemble standalone HTML from extracted frontend assets + packed JSON payload."""
    template = (assets_dir / "template.html").read_text(encoding="utf-8")
    theme_css = "" if for_artifact else (assets_dir / "theme.css").read_text(encoding="utf-8")
    app_js = (assets_dir / "app.js").read_text(encoding="utf-8")
    sim_js = (assets_dir / "simulator.js").read_text(encoding="utf-8")
    items_js = (assets_dir / "items.js").read_text(encoding="utf-8")
    upg_js = (assets_dir / "upgrades.js").read_text(encoding="utf-8")

    payload_json = json.dumps(compact, separators=(",", ":")).replace("</", "<\\/")
    if compress:
        gz_b64 = base64.b64encode(gzip.compress(payload_json.encode("utf-8"), compresslevel=9)).decode("ascii")
        data_block = f'<script id="mom-data-gz" type="application/gzip+base64">{gz_b64}</script>'
    else:
        data_block = f"<script>window.__MOM_RAW_DATA__ = {payload_json};</script>"

    return (
        template.replace("/*__LOCAL_THEME_CSS__*/", theme_css)
        .replace("/*__DATA_BLOCK__*/", data_block)
        .replace("/*__APP_JS__*/", app_js)
        .replace("/*__SIMULATOR_JS__*/", sim_js)
        .replace("/*__ITEMS_JS__*/", items_js)
        .replace("/*__UPGRADES_JS__*/", upg_js)
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Build standalone multi-difficulty Midway of Madness HTML dashboard.")
    parser.add_argument("--data-json", type=Path, default=Path("output/dashboard_data.json"))
    parser.add_argument("--icon-atlas", type=Path, default=Path("data/icon_atlas.json"))
    parser.add_argument("--out-html", type=Path, default=Path("output/dashboard.html"))
    parser.add_argument("--for-artifact", action="store_true", help="Omit :root theme fallbacks when embedding inside a themed iframe.")
    parser.add_argument("--uncompressed", action="store_true", help="Embed plain JSON instead of gzip+base64 payload.")
    parser.add_argument(
        "--split-slices-dir",
        type=Path,
        default=None,
        help="Write non-'all' packed difficulty slices as lazy-loaded JSON files in this directory (for static web hosting).",
    )
    args = parser.parse_args()

    raw = json.loads(args.data_json.read_text(encoding="utf-8"))
    if not raw.get("item_catalog"):
        vpk_check = Path(__file__).resolve().parent.parent / "data" / "vpk" / "npc_items_custom.txt"
        if vpk_check.exists():
            raw["item_catalog"] = build_item_catalog()
    atlas = json.loads(args.icon_atlas.read_text(encoding="utf-8")) if args.icon_atlas.exists() else None
    compact = pack_multi_diff_data(raw, atlas)
    split_count = 0
    if args.split_slices_dir is not None and len(compact.get("slices", {})) > 1:
        args.split_slices_dir.mkdir(parents=True, exist_ok=True)
        for skey in list(compact["slices"].keys()):
            if skey == "all":
                continue
            safe_key = skey.replace("+", "_plus")
            (args.split_slices_dir / f"{safe_key}.json").write_text(
                json.dumps(compact["slices"].pop(skey), separators=(",", ":")),
                encoding="utf-8",
            )
            split_count += 1
        rel_dir = os.path.relpath(args.split_slices_dir.resolve(), args.out_html.resolve().parent)
        compact["slices_dir"] = rel_dir.replace("\\", "/")
    html = render_dashboard_html(compact, for_artifact=args.for_artifact, compress=not args.uncompressed)

    args.out_html.parent.mkdir(parents=True, exist_ok=True)
    args.out_html.write_text(html, encoding="utf-8")
    n_imgs = len(compact.get("I", []))
    mode = "plain JSON" if args.uncompressed else "gzip+base64"
    split_note = f", +{split_count} lazy slices in {args.split_slices_dir}" if split_count else ""
    print(
        f"Built {args.out_html} ({args.out_html.stat().st_size / 1024:.1f} KB, {mode}, "
        f"{len(compact['slices'])} inline slice(s){split_note}, {n_imgs} inline icons)"
    )


if __name__ == "__main__":
    main()
