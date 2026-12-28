"""Load the published Midway of Madness dashboard data and look up item win-probability-added (WPA)."""

from __future__ import annotations

import difflib
import json
import re
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent / "data"
KIND_IDX = {"card": 0, "scroll": 1, "lto": 2, "comp": 3}
KIND_KEY = {"card": "cards", "scroll": "scrolls", "lto": "ltos", "comp": "comps"}
BUY_GOLD_HURDLE_FRAC = 0.35  # same constant as the dashboard's shop simulator


def norm(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", s.upper())


def round_to_act(r: int) -> int:
    return 1 if r <= 4 else (2 if r <= 9 else 3)


class MomData:
    def __init__(self, data_dir: Path = DATA_DIR):
        self.dir = data_dir
        self.base = json.loads((data_dir / "base.json").read_text(encoding="utf-8"))
        self.S: list[str] = self.base["S"]
        self.items: dict[str, dict] = self.base["IC"]["items"]
        self.params: dict = self.base["sim"]["params"]
        self._slices: dict[str, dict] = dict(self.base["slices"])
        self.relic_aug: dict[int, tuple[int, str]] = {}  # souvenir augment -> (its souvenir, what it changes)
        self.internal: dict[str, str] = {}  # display name of a souvenir or augment -> the project's internal name
        self.ctx: dict[str, dict[tuple[int, str], dict[tuple[int, str], tuple[float, int]]]] = {}
        self.ctx_meta: dict = {}
        self.heroes: list[tuple[str, str]] = sorted(
            ((h["key"], h["name"]) for h in self._slices["all"]["heroes"]), key=lambda t: t[1]
        )
        self.diffs: list[tuple[str, str]] = [(d["key"], d["label"]) for d in self.base["df"]]
        # Souvenirs (relics) can show up as limited time offers: normalized name -> string index
        self.souvenirs: dict[str, int] = {}
        self.cat_cost: dict[int, int] = {}
        for sidx, rec in (self.base["sim"].get("cat") or {}).items():
            self.cat_cost[int(sidx)] = int(rec[0] or 0)
            if rec[3] == "R" and not self.S[int(sidx)].startswith("Relic "):
                self.souvenirs[norm(self.S[int(sidx)])] = int(sidx)
        # Text-matching index: normalized on-screen name -> item key
        self.names: dict[str, str] = {}
        for key, rec in self.items.items():
            for nm in (rec["n"], re.sub(r"\s*\(.*?\)\s*$", "", rec["n"])):
                self.names.setdefault(norm(nm), key)
        self._load_relic_map()
        self._load_context()

    def slice(self, key: str) -> dict:
        if key not in self._slices:
            f = self.dir / "slices" / (key.replace("+", "_plus") + ".json")
            self._slices[key] = json.loads(f.read_text(encoding="utf-8")) if f.exists() else self._slices["all"]
        return self._slices[key]

    def item_name(self, key: str) -> str:
        return re.sub(r"\s*\(Lvl 1\)\s*$", "", self.items[key]["n"])

    def match_name(self, text: str, cutoff: float = 0.74) -> tuple[str | None, float]:
        """Fuzzy-match OCR text to an item. Returns (item key, confidence 0..1)."""
        t = norm(text)
        if len(t) < 4:
            return None, 0.0
        if t in self.names:
            return self.names[t], 1.0
        best, score = None, 0.0
        for nm, key in self.names.items():
            r = difflib.SequenceMatcher(None, t, nm).ratio()
            if r > score:
                best, score = key, r
        if score >= (cutoff if len(t) >= 7 else 0.88):  # short names need a near-exact read
            return best, score
        # Long names wrap or get cut off: accept a unique prefix ("ROBE OF THE", "EUL'S SCEPTER OF")
        if len(t) >= 7:
            pref = {k for nm, k in self.names.items() if nm.startswith(t)}
            if len(pref) == 1:
                return pref.pop(), 0.8
            head = t[2:]  # tolerate a misread first letter or two
            pref = {k for nm, k in self.names.items() if len(head) >= 7 and nm[2:].startswith(head)}
            if len(pref) == 1:
                return pref.pop(), 0.75
        return None, score

    def buy_hurdle(self, act: int) -> float:
        """WPA (percentage points) that 100 gold is worth if kept, used as the cost of spending it."""
        rec = (self.params.get("gold_wpa_per_100g_by_act") or {}).get(str(act)) or {}
        return BUY_GOLD_HURDLE_FRAC * max(0.01, float(rec.get("gold_only") or 0.08))

    def lookup_wpa(self, hero: str, diff: str, act: int, rnd: int | None, kind: str, sidxs: list[int]) -> tuple[float, str]:
        """Port of the dashboard's simLookupWpa: most specific data first, wider fallbacks after."""
        if kind == "souv":
            return self._lookup_souvenir(hero, diff, sidxs)
        sl, all_sl = self.slice(diff), self._slices["all"]
        kidx, kkey = KIND_IDX[kind], KIND_KEY[kind]
        best: tuple[float, str] | None = None
        for sidx in sidxs:
            got = self._lookup_one(sl, all_sl, hero, act, rnd, kind, kidx, kkey, sidx)
            if got and (best is None or got[2] < best[2]):  # lower rank = more specific
                best = got
        return (best[0], best[1]) if best else (0.0, "no data")

    @staticmethod
    def _scope(slice_obj: dict, hero: str, scope: str, kidx: int, sidx: int) -> float | None:
        rows = (((slice_obj.get("hd") or {}).get(hero) or {}).get("sc") or {}).get(scope)
        if not rows:
            return None
        for r in rows[kidx]:
            if r[0] == sidx:
                return r[3]
        return None

    def _lookup_one(self, sl, all_sl, hero, act, rnd, kind, kidx, kkey, sidx):
        hd = (sl.get("hd") or {}).get(hero) or {}
        sw = (hd.get("sw") or {}).get(str(sidx)) if kind in ("card", "lto") else None
        v_rnd = self._scope(sl, hero, f"r{rnd}", kidx, sidx) if rnd else None
        v_act = sw[act] if sw and sw[act] is not None else self._scope(sl, hero, f"act{act}", kidx, sidx)
        if v_act is not None and v_rnd is not None:
            return round(0.6 * v_act + 0.4 * v_rnd, 2), f"hero, act {act} + round {rnd}", 0
        if v_act is not None:
            return v_act, f"hero, act {act}", 1
        if v_rnd is not None:
            return v_rnd, f"hero, round {rnd}", 1
        if sw and sw[0] is not None:
            return sw[0], "hero, all rounds", 2
        v_all = self._scope(sl, hero, "all", kidx, sidx)
        if v_all is not None:
            return v_all, "hero, all rounds", 2
        g = (sl.get("sw_g") or {}).get(kkey) or {}
        if g.get(str(sidx)) is not None:
            return g[str(sidx)], "all heroes", 3
        if kind == "lto" and ((sl.get("sw_g") or {}).get("cards") or {}).get(str(sidx)) is not None:
            return sl["sw_g"]["cards"][str(sidx)], "all heroes (as card)", 4
        ahd = (all_sl.get("hd") or {}).get(hero) or {}
        asw = (ahd.get("sw") or {}).get(str(sidx)) if kind in ("card", "lto") else None
        if asw:
            if asw[act] is not None:
                return asw[act], f"hero, act {act}, all difficulties", 5
            if asw[0] is not None:
                return asw[0], "hero, all difficulties", 6
        ag = (all_sl.get("sw_g") or {}).get(kkey) or {}
        if ag.get(str(sidx)) is not None:
            return ag[str(sidx)], "all heroes, all difficulties", 7
        return None

    # ---- souvenirs ---------------------------------------------------------
    def _load_relic_map(self) -> None:
        """Tie each souvenir augment to its souvenir, using the project's item list.

        The augments are named after the souvenir's ability ("Relic Deploy Turrets Turrets" belongs to
        Keen Beacon), so the names alone do not say which souvenir they need.
        """
        path = self.dir.parent.parent / "data" / "mom_items.json"
        if not path.exists():
            return
        index = {name: i for i, name in enumerate(self.S) if isinstance(name, str)}
        recs = list(json.loads(path.read_text(encoding="utf-8")).values())
        for r in recs:
            if r.get("category") in ("souvenir", "augment", "souvenir_augment", "scroll"):
                self.internal.setdefault(r.get("display_name", ""), r.get("internal_name", ""))
        relics = {r["internal_name"].split("relic_", 1)[1]: r["display_name"] for r in recs
                  if r.get("internal_name", "").startswith("item_dark_carnival_relic_")}
        for r in recs:
            internal = r.get("internal_name", "")
            if not internal.startswith("item_dark_carnival_affix_relic_"):
                continue
            rest = internal.split("affix_relic_", 1)[1]
            stem = max((k for k in relics if rest.startswith(k + "_")), key=len, default=None)
            aug, souv = index.get(r["display_name"]), index.get(relics.get(stem, ""))
            if stem and aug is not None and souv is not None:
                self.relic_aug[aug] = (souv, rest[len(stem) + 1:].replace("_", " "))

    # ---- "given what you own" win rates ------------------------------------
    CTX_OFFER = {"card": 0, "comp": 1, "lto": 2, "souv": 2, "aug": 3}
    CTX_OWNED = {"item": 0, "augment": 1, "souvenir": 2}
    CTX_CAP = 3.0  # most the owned things together may move one offer, in WPA points

    def _load_context(self) -> None:
        """Load context_wpa.json (written by analysis/shop_wpa.py) when it has been downloaded."""
        path = self.dir / "context_wpa.json"
        if not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            names = raw["names"]
            for hero, rows in raw["rows"].items():
                table = self.ctx.setdefault(hero, {})
                for kind, item, ckind, cname, offers, _bought, lift, _se in rows:
                    table.setdefault((kind, names[item].lower()), {})[(ckind, names[cname].lower())] = (float(lift), int(offers))
            self.ctx_meta = {k: raw.get(k) for k in ("matches", "min_offers", "min_side", "min_lift")}
        except (KeyError, ValueError, TypeError):
            self.ctx, self.ctx_meta = {}, {}

    def context_lift(self, hero: str, kind: str, internal: str | None,
                     owned: list[tuple[str, str, str]]) -> tuple[float, list[str]]:
        """How much the things you own change an offer's win-rate gain, from recorded matches.

        `owned` is (kind, internal name, display name) per owned thing. This hero's own record is used
        when there is one, otherwise the record across all heroes. Returns the total (capped) and a
        short reason per owned thing that moved it, biggest first.
        """
        if not self.ctx or not internal or kind not in self.CTX_OFFER:
            return 0.0, []
        key = (self.CTX_OFFER[kind], internal.lower())
        mine, everyone = self.ctx.get(hero, {}).get(key, {}), self.ctx.get("*", {}).get(key, {})
        hits: list[tuple[float, str]] = []
        for okind, oname, label in owned:
            ck = (self.CTX_OWNED[okind], oname.lower())
            row = mine.get(ck) or everyone.get(ck)
            if row:
                hits.append((row[0], f"{row[0]:+.1f} with your {label} ({row[1]:,} offers)"))
        hits.sort(key=lambda h: -abs(h[0]))
        total = max(-self.CTX_CAP, min(self.CTX_CAP, sum(h[0] for h in hits)))
        return round(total, 2), [h[1] for h in hits[:2]]

    def match_souvenir(self, text: str) -> tuple[int | None, float]:
        t = norm(text)
        if len(t) < 5:
            return None, 0.0
        if t in self.souvenirs:
            return self.souvenirs[t], 1.0
        best, score = None, 0.0
        for nm, sidx in self.souvenirs.items():
            r = difflib.SequenceMatcher(None, t, nm).ratio()
            if r > score:
                best, score = sidx, r
        return (best, score) if score >= 0.82 else (None, score)

    def _lookup_souvenir(self, hero: str, diff: str, sidxs: list[int]) -> tuple[float, str]:
        sl, all_sl = self.slice(diff), self._slices["all"]
        for sidx in sidxs:
            k = str(sidx)
            for src, table in (
                ("hero souvenir", ((sl.get("hd") or {}).get(hero) or {}).get("ssw") or {}),
                ("all heroes souvenir", (sl.get("sw_g") or {}).get("souvs") or {}),
                ("hero souvenir, all difficulties", ((all_sl.get("hd") or {}).get(hero) or {}).get("ssw") or {}),
                ("all heroes souvenir, all difficulties", (all_sl.get("sw_g") or {}).get("souvs") or {}),
            ):
                if table.get(k) is not None:
                    return table[k], src
        return 0.0, "no data"

    # ---- augments (scrolls) -----------------------------------------------
    _WORDS = {"abilitycooldown": ["cooldown"], "abilitymanacost": ["mana", "cost"], "abilitycastrange": ["cast", "range"],
              "abilityduration": ["duration"], "abilitycastpoint": ["cast", "point"], "dc": [], "relic": [], "hp": ["health"], "limit": ["max"]}

    def _tokens(self, text: str) -> list[str]:
        out: list[str] = []
        for w in re.findall(r"[a-z0-9]+", text.lower().replace("'", "")):
            for t in self._WORDS.get(w, [w]):
                out.append(t[:-1] if len(t) > 3 and t.endswith("s") else t)
        return out

    def hero_prefix(self, hero: str) -> str:
        return hero.replace("npc_dota_hero_", "").replace("_", " ").title()

    def pretty(self, name: str, hero: str) -> str:
        """'Snapfire Lil Shredder Abilitycooldown Abilitymanacost' -> 'Lil Shredder: Cooldown Mana Cost'."""
        for aug, (souv, what) in self.relic_aug.items():
            if self.S[aug] == name:
                return f"{self.S[souv]}: {what.title()} (souvenir)"
        n = name
        pre = self.hero_prefix(hero) + " "
        souv = n.startswith("Relic ")
        if n.startswith(pre):
            n = n[len(pre):]
        n = n.removeprefix("Relic ")
        n = n.replace("Abilitycooldown", "Cooldown").replace("Abilitymanacost", "Mana Cost").replace("Abilitycastrange", "Cast Range")
        n = re.sub(r"\bDc\b ?", "", n).strip()
        return n + (" (souvenir)" if souv else "")

    def scroll_names(self, hero: str) -> dict[int, str]:
        pool = self.base["pools"].get(hero) or {}
        idxs = set(pool.get("psc_ab", [])) | set(pool.get("psc_sv", []))
        rows = ((((self._slices["all"].get("hd") or {}).get(hero) or {}).get("sc") or {}).get("all") or [[], []])[1]
        idxs |= {r[0] for r in rows}
        return {i: self.S[i] for i in idxs}

    def match_scroll(self, hero: str, title: str, stats: list[str]) -> tuple[int | None, str, bool]:
        """Match an augment card (its title and stat labels) to a scroll in the data.

        Returns (string index, scroll name, exact). `exact` is False when only the title matched.
        """
        T, St = set(self._tokens(title)), set()
        for s_ in stats:
            St |= set(self._tokens(s_))
        if not T:
            return None, "", False
        # The hero's own ability augments come first: a souvenir can share its name with an ability.
        own = self._match_ability_scroll(hero, T, St)
        if own[2]:
            return own
        # A souvenir augment is titled with the souvenir's name; its stat lines say which one it is.
        souv, conf = self.match_souvenir(title)
        mine = [(aug, what) for aug, (s_, what) in self.relic_aug.items() if s_ == souv] if souv is not None else []
        if mine:
            def overlap(what: str) -> int:
                return sum(1 for w in self._tokens(what) if any(w == t or w.rstrip("s") == t.rstrip("s") for t in St))
            aug, what = max(mine, key=lambda m: overlap(m[1]))
            if overlap(what) > 0 or own[0] is None:
                return aug, self.S[aug], overlap(what) > 0
        return own

    def _match_ability_scroll(self, hero: str, T: set, St: set) -> tuple[int | None, str, bool]:
        pre = set(self._tokens(self.hero_prefix(hero)))

        def same(a: str, b: str) -> bool:
            return a == b or (min(len(a), len(b)) >= 4 and difflib.SequenceMatcher(None, a, b).ratio() >= 0.8)

        best = (-1.0, 0, None, "")
        for sidx, name in self.scroll_names(hero).items():
            C = [t for t in self._tokens(name)]
            body = [t for t in C if t not in pre] if name.startswith(self.hero_prefix(hero)) else C
            if not all(any(same(t, c) for c in body) for t in T):
                continue
            rest = [c for c in body if not any(same(t, c) for t in T)]
            hit = sum(1 for c in rest if any(same(c, t) for t in St))
            union = len(rest) + sum(1 for t in St if not any(same(c, t) for c in rest))
            sc = hit / union if union else 1.0
            cand = (sc, -len(rest), sidx, name)
            if cand[:2] > best[:2]:
                best = cand
        if best[2] is None:
            return None, "", False
        return best[2], best[3], best[0] >= 0.5

    # ---- best build --------------------------------------------------------
    def best_build(self, hero: str, diff: str, top: int = 6, owned_souvs: set[int] | None = None) -> dict[str, list[tuple[str, float]]]:
        """Highest win-probability items, antiques, augments and souvenirs for a hero."""
        sl = self.slice(diff)
        hd = (sl.get("hd") or {}).get(hero) or (self._slices["all"]["hd"].get(hero) or {})
        cards = ((hd.get("sc") or {}).get("all") or [[]])[0]
        seen = sorted((r for r in cards if r[1] >= 150), key=lambda r: -r[3]) or sorted(cards, key=lambda r: -r[3])
        antique_names = {norm(v["n"]) for v in self.items.values() if v.get("ant")}
        by_sidx = {i: k for k, v in self.items.items() for i in v["rs"]}

        def nm(sidx: int) -> str:
            return self.item_name(by_sidx[sidx]) if sidx in by_sidx else self.S[sidx]

        items = [(nm(r[0]), r[3]) for r in seen if norm(nm(r[0])) not in antique_names][:top]
        antiques = [(nm(r[0]), r[3]) for r in seen if norm(nm(r[0])) in antique_names][:3]
        ag = sorted((r for r in hd.get("ag", []) if r[1] >= 80), key=lambda r: -r[3]) or sorted(hd.get("ag", []), key=lambda r: -r[3])
        augments = [(self.pretty(self.S[r[0]], hero), r[3]) for r in ag[:top]]
        souv = sorted(((self.S[int(k)], v) for k, v in (hd.get("ssw") or {}).items()), key=lambda t: -t[1])[:top]
        out = {"Items": items, "Antiques": antiques, "Augments": augments, "Souvenirs": souv}
        if owned_souvs:
            mine = [(self.pretty(self.S[r[0]], hero), r[3]) for r in sorted(hd.get("ag", []), key=lambda r: -r[3])
                    if self.scroll_souvenir(self.S[r[0]]) in owned_souvs]
            out = {"For your souvenirs": mine[:top], **out}
        return out

    # ---- what you own ------------------------------------------------------
    def inventory_names(self) -> dict[str, tuple[str, object]]:
        """Display name -> ("item", key) or ("souv", string index), for the owned-items picker."""
        out: dict[str, tuple[str, object]] = {}
        for key in self.items:
            out.setdefault(self.item_name(key), ("item", key))
        for sidx in self.souvenirs.values():
            out.setdefault(self.S[sidx], ("souv", sidx))
        return dict(sorted(out.items()))

    def scroll_souvenir(self, scroll_name: str) -> int | None:
        """The souvenir an augment belongs to ('Relic Side Gunner Fire Rate' -> Side Gunner), if any."""
        if not scroll_name.startswith("Relic "):
            return None
        for aug, (souv, _) in self.relic_aug.items():
            if self.S[aug] == scroll_name:
                return souv
        t = norm(scroll_name[6:])
        hits = [(len(nm), sidx) for nm, sidx in self.souvenirs.items() if t.startswith(nm)]
        return max(hits)[1] if hits else None

    def upgrade_with_owned(self, hero: str, diff: str, act: int, key: str, owned: set[str]) -> tuple[float, str, str] | None:
        """Best item that `key` builds into together with something you already own.

        Returns (that item's WPA, its name, the owned part's name), or None.
        """
        best = None
        for target in self.items[key].get("in") or []:
            rec = self.items.get(target)
            if not rec or not rec.get("rec"):
                continue
            parts = [p for p in rec["rec"][0] if p != key]
            have = [p for p in parts if p in owned]
            if not have:
                continue
            w, _ = self.lookup_wpa(hero, diff, act, None, "card", list(rec["rs"]))
            share = (self.items[key].get("c") or 0) / max(1, rec.get("c") or 1)
            cand = (w * min(1.0, share * (1 + len(have))), self.item_name(target), self.item_name(have[0]))
            if best is None or cand[0] > best[0]:
                best = cand
        return best

    # ---- souvenir / augment / event choices --------------------------------
    def choice_options(self, hero: str, diff: str) -> dict[str, dict[str, float]]:
        """Named choices outside the shop and their WPA: {"dealer": .., "door": .., "event": ..}."""
        hd = (self.slice(diff).get("hd") or {}).get(hero) or (self._slices["all"]["hd"].get(hero) or {})
        return {
            "dealer": {self.S[r[0]]: r[3] for r in hd.get("sd", [])},
            "door": {self.S[r[0]]: r[3] for r in hd.get("dp", [])},
            "event": {self.S[r[1]]: r[4] for r in hd.get("ev", [])},
        }
