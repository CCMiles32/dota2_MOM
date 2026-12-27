"""Turn a screenshot of the Midway of Madness shop into a list of offers and a buy recommendation.

Reads only pixels: text with Windows OCR, item icons by template matching. Nothing is read from the game.
"""

from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field

import numpy as np

import ocr
from icons import Det, IconLib
from mom_data import MomData

# Icon widths as a fraction of the distance between two shop columns
W_COMP, W_CARD, W_LTO = 0.206, 0.262, 0.164
ICON_SURE, ICON_SURE_LTO, ICON_WITH_TEXT = 0.84, 0.68, 0.60  # offer icons are drawn cropped, so match less exactly
NUM = re.compile(r"\d{1,2},\d{3}|\d{2,5}")


@dataclass
class Offer:
    key: str
    name: str
    kind: str  # card | comp | lto
    x: float
    y: float
    w: float
    h: float
    price: int | None = None
    seen_by: str = ""  # icon, text, or icon+text
    column: int = -1
    wpa: float = 0.0
    source: str = ""
    value: float = 0.0
    share: float = 0.0
    affordable: bool = True


@dataclass
class Shop:
    offers: list[Offer] = field(default_factory=list)
    gold: int | None = None
    stage: int | None = None
    unit: float | None = None
    notes: list[str] = field(default_factory=list)


def _last_number(text: str) -> int | None:
    found = NUM.findall(text.replace(" ", "") if re.fullmatch(r"[\d ,]+", text) else text)
    return int(found[-1].replace(",", "")) if found else None


def read_shop(bgr: np.ndarray, data: MomData, lib: IconLib) -> Shop:
    shop = Shop()
    H, W = bgr.shape[:2]
    # The game's font reads differently at different sizes, so read at several and pool the lines.
    base = max(1.0, min(2.0, 3000 / W))
    lines: list[ocr.Line] = []
    for sc in (base, base * 1.3, base * 0.8, base * 0.62):
        for ln in ocr.read_lines(bgr, scale=sc):
            same = [o for o in lines if abs(o.cx - ln.cx) < max(o.w, ln.w) / 2 and abs(o.cy - ln.cy) < max(o.h, ln.h) / 2]
            if not any(o.text.replace(" ", "").upper() == ln.text.replace(" ", "").upper() for o in same):
                lines.append(ln)

    totals = []
    for ln in sorted((ln for ln in lines if re.match(r"\s*TOTAL", ln.text, re.I)), key=lambda ln: ln.cx):
        if totals and ln.cx - totals[-1].cx < 6 * ln.h:  # same label read twice: keep the one with a number
            if _last_number(totals[-1].text) is None:
                totals[-1] = ln
            continue
        totals.append(ln)
    if len(totals) >= 2:
        unit = statistics.median(b.cx - a.cx for a, b in zip(totals, totals[1:]))
    elif totals:
        unit = totals[0].h * 17.8
    else:
        shop.notes.append("Shop not found on screen (no TOTAL labels). Open the shop and try again.")
        return shop
    shop.unit = unit

    for ln in lines:
        m = re.search(r"STAGE\s*(\d)", ln.text, re.I)
        if m:
            shop.stage = int(m.group(1))
    reroll = next((ln for ln in lines if re.search(r"re-?roll", ln.text, re.I)), None)
    if reroll:
        cands = [ln for ln in lines if ln is not reroll and abs(ln.cy - reroll.cy) < reroll.h and ln.x < reroll.x]
        nums = [(_last_number(ln.text), ln) for ln in cands]
        nums = [(n, ln) for n, ln in nums if n is not None]
        if nums:
            shop.gold = max(nums, key=lambda t: t[1].x)[0]

    # Right-hand panel (augments / limited time offers / lives) starts left of its headings
    heads = [ln for ln in lines if re.search(r"AUGMENTS|LIMITED\s*TIME|LIVES", ln.text, re.I)]
    panel_x = (min(ln.x for ln in heads) - 0.28 * unit) if heads else (totals[-1].cx + 0.55 * unit)
    lto_head = next((ln for ln in lines if re.search(r"LIMITED\s*TIME", ln.text, re.I)), None)
    lives_head = next((ln for ln in lines if re.fullmatch(r"\s*LIVES\s*", ln.text, re.I)), None)
    top = min(t.y for t in totals) - 0.55 * unit
    bottom = reroll.y if reroll else H

    rx0, ry0 = int(max(0, totals[0].cx - 0.6 * unit)), int(max(0, top))
    rx1, ry1 = int(min(W, totals[-1].cx + 1.7 * unit)), int(min(H, bottom))
    icons = lib.detect(bgr[ry0:ry1, rx0:rx1], [W_COMP * unit, W_CARD * unit, W_LTO * unit], thresh=ICON_WITH_TEXT)
    for d in icons:
        d.x += rx0
        d.y += ry0
    texts = []
    for ln in lines:
        if not (top < ln.cy < bottom) or ln.cx < totals[0].cx - 0.6 * unit:
            continue
        key, conf = data.match_name(ln.text)
        if key:
            texts.append((ln, key, conf))

    def column_of(cx: float) -> int:
        return min(range(len(totals)), key=lambda i: abs(totals[i].cx - cx))

    def kind_at(cx: float, cy: float) -> str | None:
        if cx > panel_x:
            if lto_head is None or cy < lto_head.y or (lives_head is not None and cy > lives_head.y):
                return None  # augments and lives are not items
            return "lto"
        return "card" if cy < totals[column_of(cx)].y else "comp"

    used_text: set[int] = set()
    for d in sorted(icons, key=lambda d: -d.score):
        kind = kind_at(d.cx, d.cy)
        if kind is None:
            continue
        # The name is printed right of the icon (above it for the big card icon)
        near = None
        for i, (ln, key, conf) in enumerate(texts):
            if i in used_text:
                continue
            if kind == "card":
                ok = abs(ln.cx - d.cx) < 0.3 * unit and 0 < d.y - ln.y < 0.3 * unit
            else:
                ok = -0.05 * unit < ln.x - (d.x + d.w) < 0.25 * unit and d.y - 0.03 * unit < ln.cy < d.y + d.h
            if ok and (near is None or conf > texts[near][2]):
                near = i
        key, seen = d.key, "icon"
        if near is not None:
            ln, tkey, conf = texts[near]
            used_text.add(near)
            if tkey == d.key:
                seen = "icon+text"
            elif conf >= 0.9 or d.score < ICON_SURE:
                key, seen = tkey, "text"
        elif d.score < ICON_SURE:
            # Weak icon match with no name beside it is usually noise. Limited time offer icons are drawn
            # cropped and never match strongly, so accept one that sits exactly in the offer icon slot.
            in_slot = (kind == "lto" and lto_head is not None and d.score >= ICON_SURE_LTO
                       and abs(d.x - (lto_head.x - 0.155 * unit)) < 0.06 * unit and abs(d.w - W_LTO * unit) < 0.03 * unit)
            if not in_slot:
                continue
        if any(abs(o.x - d.x) < 0.5 * d.w and abs(o.y - d.y) < 0.5 * d.h for o in shop.offers):
            continue
        if any(o.key == key and abs(o.x - d.x) < 0.4 * unit and abs(o.y - d.y) < 0.25 * unit for o in shop.offers):
            continue  # same item already placed here by a stronger match
        if kind == "card" and any(o.kind == "card" and column_of(o.x + o.w / 2) == column_of(d.cx) for o in shop.offers):
            continue  # one build target per column; the small icon beside it is its recipe
        shop.offers.append(Offer(key, data.item_name(key), kind, d.x, d.y, d.w, d.h, seen_by=seen))

    for i, (ln, key, conf) in enumerate(texts):
        if i in used_text or conf < 0.8:
            continue
        # Name read but icon not matched: place the offer where the icon should be
        if ln.cx <= panel_x and ln.y < totals[column_of(ln.cx)].y:
            kind, x, y, w = "card", ln.cx - W_CARD * unit / 2, ln.y + 0.2 * unit, W_CARD * unit
        else:
            kind = kind_at(ln.cx, ln.cy)
            w = (W_LTO if kind == "lto" else W_COMP) * unit
            x, y = ln.x - w - 0.03 * unit, ln.y - 0.03 * unit
        if kind is None or any(o.key == key and abs(o.cy_() - ln.cy) < 0.3 * unit and abs(o.x - x) < unit * 0.5 for o in shop.offers):
            continue
        shop.offers.append(Offer(key, data.item_name(key), kind, x, y, w, w * 64 / 88, seen_by="text"))

    # Prices: the number printed just below the name (below the box for limited time offers)
    num_lines = [(ln, _last_number(ln.text)) for ln in lines if not re.search(r"[:%+]", ln.text)]
    num_lines = [(ln, n) for ln, n in num_lines if n is not None and len(re.sub(r"[\d,\s]", "", ln.text)) <= 4]
    for o in shop.offers:
        o.column = column_of(o.x + o.w / 2) if o.kind != "lto" else len(totals)
        if o.kind == "card":
            o.price = _last_number(totals[o.column].text.split(":")[-1])
        else:
            y0, y1 = (o.y + o.h * 0.9, o.y + o.h + 0.2 * unit) if o.kind == "lto" else (o.y + o.h * 0.3, o.y + o.h * 1.1)
            x0, x1 = (o.x, o.x + 0.9 * unit) if o.kind == "lto" else (o.x + o.w * 0.4, o.x + o.w + 0.5 * unit)
            cand = [(ln, n) for ln, n in num_lines if y0 < ln.cy < y1 and x0 - 0.02 * unit < ln.x < x1]
            if cand:
                o.price = max(cand, key=lambda t: t[0].x + t[0].w)[1]  # rightmost: the old price is struck through on the left
        if o.price is None:
            o.price = int(data.items[o.key].get("c") or 0)
            shop.notes.append(f"{o.name}: price not read, using list price {o.price}")
    shop.offers.sort(key=lambda o: (o.column, o.y))
    return shop


def _cy(self: Offer) -> float:
    return self.y + self.h / 2


Offer.cy_ = _cy  # type: ignore[attr-defined]


def score(shop: Shop, data: MomData, hero: str, diff: str = "all", rnd: int | None = None,
          gold: int | None = None) -> list[Offer]:
    """Value every buyable offer and split 100 points between them in proportion to that value.

    Value = win-probability added for this hero, minus what the gold is worth if kept.
    Offers you cannot afford, or that are worth less than keeping the gold, get 0.
    """
    act = shop.stage or (1 if rnd is None else (1 if rnd <= 4 else 2 if rnd <= 9 else 3))
    gold = shop.gold if gold is None else gold
    hurdle = data.buy_hurdle(act)
    for o in shop.offers:
        o.wpa, o.source = data.lookup_wpa(hero, diff, act, rnd, o.kind, o.key)
        o.value = o.wpa - (o.price or 0) / 100 * hurdle
        o.affordable = gold is None or (o.price or 0) <= gold
    buyable = [o for o in shop.offers if o.kind != "card"]
    total = sum(max(0.0, o.value) for o in buyable if o.affordable)
    for o in shop.offers:
        o.share = 0.0
    if total > 0:
        for o in buyable:
            if o.affordable:
                o.share = 100 * max(0.0, o.value) / total
    return sorted(buyable, key=lambda o: (-o.share, -o.value))


if __name__ == "__main__":
    import sys
    import time

    import cv2

    img = cv2.imread(sys.argv[1])
    hero_arg = sys.argv[2] if len(sys.argv) > 2 else "npc_dota_hero_shredder"
    t0 = time.time()
    d, lib_ = MomData(), IconLib()
    t1 = time.time()
    s = read_shop(img, d, lib_)
    ranked = score(s, d, hero_arg)
    print(f"load {t1 - t0:.1f}s, read {time.time() - t1:.1f}s | gold={s.gold} stage={s.stage} unit={s.unit}")
    for o in s.offers:
        if o.kind == "card":
            print(f"  card  col{o.column} {o.name:28s} total {o.price}  WPA {o.wpa:+.2f} ({o.source}) [{o.seen_by}]")
    for o in ranked:
        print(f"  {o.share:5.1f}  {o.kind:4s} col{o.column} {o.name:28s} {o.price:>5}g  WPA {o.wpa:+.2f} value {o.value:+.2f}"
              f"  {'' if o.affordable else 'CANNOT AFFORD '}({o.source}) [{o.seen_by}]")
    for n in s.notes:
        print("  note:", n)
