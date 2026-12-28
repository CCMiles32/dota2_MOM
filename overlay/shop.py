"""Turn a screenshot of the Midway of Madness shop into a list of offers and a buy recommendation.

Reads only pixels: text with Windows OCR, item icons by template matching. Nothing is read from the game.
"""

from __future__ import annotations

import difflib
import collections
import re
import statistics
from dataclasses import dataclass, field

import cv2
import numpy as np

import ocr
from icons import Det, IconLib
from inventory import Inventory, SouvenirLib, read_inventory
from mom_data import MomData

# Icon widths as a fraction of the distance between two shop columns
W_COMP, W_CARD, W_LTO = 0.206, 0.262, 0.164
ICON_SURE, ICON_SURE_LTO, ICON_WITH_TEXT = 0.84, 0.68, 0.60  # offer icons are drawn cropped, so match less exactly
NUM = re.compile(r"\d{1,2},\d{3}|\d{2,5}")


@dataclass
class Offer:
    key: str
    name: str
    kind: str  # card (build target) | comp (part) | lto (limited time item) | souv (souvenir) | aug (augment)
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
    owned: bool = False
    sidxs: list[int] = field(default_factory=list)  # rows of the data tables this offer maps to
    aug_titles: list[str] = field(default_factory=list)  # readings of the augment's title (own, or attached to an item)
    aug_stats: list[str] = field(default_factory=list)
    aug_rarity: str = ""  # COMMON, UNCOMMON, RARE, LEGENDARY ... as printed under the augment
    aug_level: int = 1  # the level that rarity is sold at; rarer augments are stronger
    aug_name: str = ""  # matched augment, readable
    aug_internal: str = ""  # the same augment under the project's internal name
    model: float | None = None  # win-chance change from the state-value model, in points
    record: float = 0.0  # the value from item records alone, kept for comparison
    plan: str = ""  # why this offer is part of the player's plan, if it is
    pure: float | None = None  # the value before your plan tilts it: what the win-chance model alone says
    dmg: float = 0.0  # percent change in damage the damage model expects from buying it
    aug_wpa: float | None = None
    curse: str = ""  # Eldritch penalty attached to an item
    own_wpa: float = 0.0  # the offer's own record, before build-path adjustments
    toward: str = ""  # the item this part builds into
    why: str = ""  # short reason shown to the player
    pinned: bool = False  # the player pinned this build target in the shop


@dataclass
class Shop:
    offers: list[Offer] = field(default_factory=list)
    gold: int | None = None
    stage: int | None = None
    unit: float | None = None
    notes: list[str] = field(default_factory=list)
    lines: list = field(default_factory=list)  # every text line read, kept for non-shop screens
    inv: Inventory = field(default_factory=Inventory)  # what the HUD shows the player has
    owned_augs: list = field(default_factory=list)  # (title, stat labels) from the open augment panel
    tip_souvs: list = field(default_factory=list)  # souvenirs named in an open tooltip
    sub: int | None = None  # the stage about to start within the act ("UP NEXT: STAGE 1-2" -> 2)
    win_chance: float | None = None  # the model's chance of winning from here, before buying
    advice: str = ""  # save-gold advice from the plan
    is_shop: bool = False


def _numbers(text: str) -> list[int]:
    return [int(t.replace(",", "")) for t in NUM.findall(text)]


def _last_number(text: str) -> int | None:
    found = _numbers(text)
    return found[-1] if found else None


def _pick(cands: list[tuple[float, int]], tol: float) -> int | None:
    """Choose a number from several reads of the same spot, given (right edge, value) pairs.

    The current price is the rightmost number (the old one is struck through on its left). Reads that end
    at about the same place are the same number read more than once, so the commonest reading wins.
    """
    if not cands:
        return None
    edge = max(e for e, _ in cands)
    near = [v for e, v in cands if edge - e <= tol]
    return max(set(near), key=lambda v: (near.count(v), -near.index(v)))


_SOUV_LIB: tuple | None = None


def _pooled_lines(bgr: np.ndarray, scales: tuple[float, ...] = (1.0, 1.3, 0.8, 0.62)) -> list:
    """The game's font reads differently at different sizes, so read at several and pool the lines."""
    base = max(1.0, min(2.0, 3000 / bgr.shape[1]))
    lines: list[ocr.Line] = []
    for sc in scales:
        for ln in ocr.read_lines(bgr, scale=base * sc):
            same = [o for o in lines if abs(o.cx - ln.cx) < max(o.w, ln.w) / 2 and abs(o.cy - ln.cy) < max(o.h, ln.h) / 2]
            if not any(o.text.replace(" ", "").upper() == ln.text.replace(" ", "").upper() for o in same):
                lines.append(ln)
    return lines


def read_hud(bgr: np.ndarray, data: MomData, lib: IconLib, lines: list | None = None) -> Shop:
    """Only what the player has: hero, gold, items and souvenirs on the HUD, and the open augment panel."""
    global _SOUV_LIB
    if _SOUV_LIB is None or _SOUV_LIB[0] is not data:
        _SOUV_LIB = (data, SouvenirLib(data))
    shop = Shop()
    shop.lines = lines if lines is not None else _pooled_lines(bgr, (1.0, 1.3))
    shop.inv = read_inventory(bgr, shop.lines, data, lib, _SOUV_LIB[1])
    shop.owned_augs = _read_augment_totals(shop.lines)
    shop.tip_souvs = _read_souvenir_tooltip([ln for ln in shop.lines if ln.x > bgr.shape[1] / 2], data)
    return shop


def read_shop(bgr: np.ndarray, data: MomData, lib: IconLib) -> Shop:
    H, W = bgr.shape[:2]
    lines = _pooled_lines(bgr)
    shop = read_hud(bgr, data, lib, lines)

    totals = []
    # ("TOTAL BONUS:" is a line in the game's side panel, not a shop column)
    for ln in sorted((ln for ln in lines if re.match(r"\s*TOTAL(?!\s*[A-Za-z]{3})", ln.text, re.I)), key=lambda ln: ln.cx):
        if totals and ln.cx - totals[-1].cx < 6 * ln.h:  # same label read twice: keep the one with a number
            if _last_number(totals[-1].text) is None:
                totals[-1] = ln
            continue
        totals.append(ln)
    if totals:
        row_y = statistics.median(t.y for t in totals)
        totals = [t for t in totals if abs(t.y - row_y) < 2 * t.h]
        totals = _add_missing_totals(bgr, lines, totals, data)
    if len(totals) >= 2:
        unit = statistics.median(b.cx - a.cx for a, b in zip(totals, totals[1:]))
    elif totals:
        unit = totals[0].h * 17.8
    else:
        shop.lines = lines
        shop.notes.append("No shop or choice found on screen. Open the shop and try again.")
        return shop
    shop.unit, shop.lines, shop.is_shop = unit, lines, True

    for ln in lines:
        m = re.search(r"STAGE\s*(\d)(?:\s*-\s*(\d))?", ln.text, re.I)
        if m:
            shop.stage = int(m.group(1))
            if m.group(2):
                shop.sub = int(m.group(2))
    reroll = next((ln for ln in lines if re.search(r"re-?\s*roll|roll\s*shop|shop\s*free", ln.text, re.I)), None)
    if reroll:
        cands = [ln for ln in lines if ln is not reroll and abs(ln.cy - reroll.cy) < reroll.h and ln.x < reroll.x]
        shop.gold = _read_gold(bgr, reroll, unit, [n for ln in cands if (n := _last_number(ln.text)) is not None])

    # Right-hand panel (augments / limited time offers / lives) starts left of its headings
    # (an item tooltip open over the shop has its own AUGMENTS heading, further left: ignore that one)
    heads = [ln for ln in lines if re.search(r"AUGMENTS|LIMITED\s*TIME|LIVES", ln.text, re.I) and ln.x > totals[-1].cx + 0.35 * unit]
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
        tot = totals[column_of(d.cx)]
        if d.cx <= panel_x and abs(d.cy - tot.cy) < 0.08 * unit:
            continue  # on the TOTAL line itself: the coin pile, not an item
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

    # Souvenirs can be limited time offers too. There are no pictures of them to match, so go by name.
    for ln in lines:
        if not (top < ln.cy < bottom) or kind_at(ln.cx, ln.cy) != "lto":
            continue
        sidx, conf = data.match_souvenir(ln.text)
        w = W_LTO * unit
        x, y = ln.x - w - 0.03 * unit, ln.y - 0.03 * unit
        if sidx is None or any(abs(o.y - y) < 0.12 * unit for o in shop.offers if o.kind in ("lto", "souv")):
            continue
        shop.offers.append(Offer("", data.S[sidx], "souv", x, y, w, w * 64 / 88, seen_by="text", sidxs=[sidx]))

    # Prices: the number printed just below the name (below the box for limited time offers).
    # Only numbers that are believable for the item count, which throws out misread digits.
    num_lines = [ln for ln in lines if not re.search(r"[:%]", ln.text) and _numbers(ln.text)]
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    for o in shop.offers:
        o.column = column_of(o.x + o.w / 2) if o.kind in ("card", "comp") else len(totals)
        if o.key:
            o.sidxs = list(data.items[o.key]["rs"])
        listed = int(data.items[o.key].get("c") or 0) if o.key else data.cat_cost.get(o.sidxs[0], 0)
        is_lto = o.kind in ("lto", "souv")
        if o.kind == "card":
            o.price = _last_number(totals[o.column].text.split(":")[-1])
            o.pinned = _is_pinned(hsv, o)
        else:
            y0, y1 = (o.y + o.h * 0.9, o.y + o.h + 0.2 * unit) if is_lto else (o.y + o.h * 0.3, o.y + o.h * 1.1)
            x0, x1 = (o.x, o.x + 0.9 * unit) if is_lto else (o.x + o.w * 0.4, o.x + o.w + 0.5 * unit)
            # An item sold with an augment on it costs its own price plus the augment's.
            lo, hi = (0.45 * listed, 1.25 * listed if is_lto else max(3.2 * listed, listed + 1300)) if listed else (0, 99999)
            cand = []
            for ln in num_lines:
                if y0 < ln.cy < y1 and x0 - 0.02 * unit < ln.x < x1:
                    good = [n for n in _numbers(ln.text) if lo <= n <= hi]
                    if good:
                        cand.append((ln.x + ln.w, good[-1]))
            o.price = _pick(cand, 0.05 * unit)
        if o.price is None:
            o.price = listed
            if o.kind == "comp" and _is_owned(bgr, o, lines, unit):
                o.owned = True
            else:
                shop.notes.append(f"{o.name}: price not read, using list price {o.price}")

    _read_attached_augments(shop, lines, unit, panel_x)
    aug_top = next((ln.y + ln.h for ln in lines if re.search(r"AUGMENTS", ln.text, re.I) and ln.cx > panel_x), None)
    if aug_top is not None:
        aug_bottom = lto_head.y if lto_head else (lives_head.y if lives_head else bottom)
        _read_augment_panel(shop, [ln for ln in lines if ln.cx > panel_x and aug_top < ln.cy < aug_bottom], len(totals))
    shop.offers.sort(key=lambda o: (o.column, o.y))
    if shop.inv.gold is not None:
        if shop.gold is None:
            shop.gold = shop.inv.gold
        elif shop.gold != shop.inv.gold:
            shop.notes.append(f"gold reads {shop.gold:,} in the shop and {shop.inv.gold:,} on the HUD: check it")
    return shop


def _add_missing_totals(bgr: np.ndarray, lines: list, totals: list, data: MomData) -> list:
    """A column whose TOTAL line was not read still has its build's name above it: add that column back."""
    if not totals:
        return totals
    row = statistics.median(t.y for t in totals)
    h = statistics.median(t.h for t in totals)
    unit = statistics.median(b.cx - a.cx for a, b in zip(totals, totals[1:])) if len(totals) >= 2 else h * 17.8
    H, W = bgr.shape[:2]
    out = list(totals)
    for ln in lines:
        if not (row - 0.56 * unit < ln.y < row - 0.3 * unit) or any(abs(t.cx - ln.cx) < 0.45 * unit for t in out):
            continue
        key, conf = data.match_name(ln.text)
        if not key or conf < 0.85:
            continue
        x0, x1 = int(max(0, ln.cx - 0.3 * unit)), int(min(W, ln.cx + 0.3 * unit))
        y0, y1 = int(max(0, row - h)), int(min(H, row + 2.2 * h))
        votes = []
        for zoom in (2.0, 3.0):
            for got in ocr.read_lines(bgr[y0:y1, x0:x1], zoom):
                n = _last_number(got.text.split(":")[-1])
                if n is not None and n >= 100:
                    votes.append(n)
        text = f"TOTAL: {max(set(votes), key=votes.count)}" if votes else "TOTAL"
        out.append(ocr.Line(text, ln.cx - 0.15 * unit, row, 0.3 * unit, h))
    return sorted(out, key=lambda t: t.cx)


def read_souvenir_text(bgr: np.ndarray, data: MomData) -> list[int]:
    """Souvenirs named in a tooltip on the right half of the screen (where the HUD shows them). Text only."""
    half = bgr[:, bgr.shape[1] // 2 :]
    return _read_souvenir_tooltip(_pooled_lines(half, (1.0, 1.3, 0.8)), data)


def _read_souvenir_tooltip(lines: list, data: MomData) -> list[int]:
    """A hovered souvenir shows a tooltip: its name with SOUVENIR printed on the line below."""
    found: list[int] = []
    for tag in lines:
        if not re.fullmatch(r"\s*SOUVENIR\s*", tag.text, re.I):
            continue
        above = [ln for ln in lines if 0 < tag.y - ln.y < 3.5 * tag.h and abs(ln.x - tag.x) < 2 * tag.h and ln is not tag]
        for ln in sorted(above, key=lambda ln: -ln.y):
            sidx, _ = data.match_souvenir(ln.text)
            if sidx is not None:
                if sidx not in found:
                    found.append(sidx)
                break
    return found


def _read_augment_totals(lines: list) -> list[tuple[str, list[str]]]:
    """Augments on the player's items, from the AUGMENT TOTALS list of the item augment panel.

    The list is a title per augment ("ARENA OF BLOOD") followed by its stat lines ("SPEAR REACH: +25").
    """
    head = next((ln for ln in lines if re.search(r"AUGMENT\s*TOTALS", ln.text, re.I)), None)
    if head is None:
        return []
    below = sorted((ln for ln in lines if ln.y > head.y + 0.5 * head.h and head.x - 1.5 * head.h < ln.x < head.x + 6 * head.h),
                   key=lambda ln: ln.y)
    out: list[tuple[str, list[str]]] = []
    last_y = head.y
    for ln in below:
        if ln.y - last_y > 5 * head.h:
            break  # past the end of the list
        last_y = ln.y
        text = ln.text.strip()
        if ":" in text:
            label = text.split(":")[0].strip()
            if out and label and label not in out[-1][1]:
                out[-1][1].append(label)
        elif len(re.sub(r"[^A-Za-z]", "", text)) >= 4 and not any(text.upper() == t.upper() for t, _ in out):
            out.append((text, []))
    return out


def _is_pinned(hsv: np.ndarray, card: Offer) -> bool:
    """The pin button above a build card's picture turns bright blue-purple when the player pins it."""
    cx = card.x + card.w / 2
    reg = hsv[max(0, int(card.y - 0.85 * card.h)) : max(0, int(card.y - 0.1 * card.h)), max(0, int(cx - 0.4 * card.h)) : int(cx + 0.4 * card.h)]
    if reg.size == 0:
        return False
    lit = (reg[..., 0] > 108) & (reg[..., 0] < 145) & (reg[..., 1] > 80) & (reg[..., 2] > 150)
    return float(lit.mean()) > 0.06


RARITIES = ("COMMON", "UNCOMMON", "RARE", "EPIC", "LEGENDARY", "MYTHIC", "ANCIENT", "ELDRITCH")
# The augment level each rarity is sold at (data/mom_rarities.json; recorded shop offers agree exactly).
RARITY_LEVEL = {"COMMON": 1, "UNCOMMON": 2, "RARE": 3, "EPIC": 3, "LEGENDARY": 4, "MYTHIC": 5, "ANCIENT": 5}
SCROLL_PRICE_LEVEL = {500: 1, 1000: 2, 1600: 3, 2400: 4}  # list price of an augment sold on its own


def _rarity(text: str) -> str:
    t = re.sub(r"[^A-Z]", "", text.upper())
    if len(t) < 3:
        return ""
    best = max(RARITIES, key=lambda r: difflib.SequenceMatcher(None, t, r).ratio())
    return best if difflib.SequenceMatcher(None, t, best).ratio() >= 0.7 else ""


def _read_gold(bgr: np.ndarray, reroll: ocr.Line, unit: float, seen: list[int]) -> int | None:
    """Gold sits left of the re-roll button. Read that patch again, enlarged, and take the commonest answer."""
    H, W = bgr.shape[:2]
    x0, x1 = int(max(0, reroll.x - 0.8 * unit)), int(max(1, reroll.x - 0.02 * unit))
    y0, y1 = int(max(0, reroll.y - 0.9 * reroll.h)), int(min(H, reroll.y + 1.9 * reroll.h))
    votes = list(seen)
    patch = bgr[y0:y1, x0:x1]
    if patch.size:
        for zoom in (2.0, 3.0, 4.0):
            for ln in ocr.read_lines(patch, zoom):
                n = _last_number(ln.text)
                if n is not None and ln.h > 0.5 * reroll.h:
                    votes.append(n)
    if not votes:
        return None
    return max(set(votes), key=lambda v: (votes.count(v), v))


def _is_owned(bgr: np.ndarray, o: Offer, lines: list[ocr.Line], unit: float) -> bool:
    """An item you already have shows OWNED instead of a price, on a darkened row."""
    for ln in lines:
        if o.x + o.w * 0.5 < ln.x < o.x + o.w + 0.5 * unit and o.y < ln.cy < o.y + o.h * 1.1:
            t = re.sub(r"[^A-Z]", "", ln.text.upper())
            if t and difflib.SequenceMatcher(None, t, "OWNED").ratio() >= 0.7:
                return True
    H, W = bgr.shape[:2]
    x0, x1 = int(o.x + o.w * 1.05), int(min(W, o.x + o.w + 0.55 * unit))
    y0, y1 = int(max(0, o.y)), int(min(H, o.y + o.h))
    if x1 <= x0 or y1 <= y0:
        return False
    row = cv2.cvtColor(bgr[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
    return float(np.percentile(row, 95)) < 150  # no bright name text or gold price anywhere on the row


def _augment_text(block: list[ocr.Line]) -> tuple[list[str], list[str], str]:
    """Split the lines of an augment box into (title readings, stat labels, rarity).

    The same line is often read more than once with small differences; every reading of the title is kept
    so the caller can try each against the data.
    """
    titles, stats, rarity = [], [], ""
    for ln in sorted(block, key=lambda l: l.y):
        text = ln.text.strip(" |")
        if ":" in text:
            stats.append(text.split(":")[0].strip())
        elif _rarity(text):
            rarity = rarity or _rarity(text)
        elif not stats and re.search(r"[A-Za-z]{3}", text) and not _numbers(text):
            titles.append(text)
    return titles, stats, rarity


def _read_attached_augments(shop: Shop, lines: list[ocr.Line], unit: float, panel_x: float) -> None:
    comps = [o for o in shop.offers if o.kind == "comp"]
    for o in comps:
        below = [c.y for c in comps if c.column == o.column and c.y > o.y + o.h * 0.5]
        y1 = min(below + [o.y + o.h + 0.62 * unit])
        block = [ln for ln in lines if o.x - 0.02 * unit < ln.x < min(panel_x, o.x + 0.95 * unit)
                 and o.y + o.h * 1.02 < ln.cy < y1 - 0.01 * unit]
        titles, stats, rarity = _augment_text(block)
        if rarity == "ELDRITCH":
            raw = [ln.text.strip(" |") for ln in block if ":" in ln.text]
            o.curse = max(raw, key=raw.count).title() if raw else "Eldritch penalty"
        elif titles:
            o.aug_titles, o.aug_stats, o.aug_rarity = titles, stats, rarity
            o.aug_level = RARITY_LEVEL.get(rarity, 1)


def _read_augment_panel(shop: Shop, lines: list[ocr.Line], column: int) -> None:
    block: list[ocr.Line] = []
    for ln in sorted(lines, key=lambda l: l.y):
        price = _last_number(ln.text) if re.fullmatch(r"[\d,.\s]+", ln.text.strip()) else None
        if price is None:
            block.append(ln)
            continue
        titles, stats, rarity = _augment_text(block)
        if titles and not any(o.kind == "aug" and abs(o.y - block[0].y) < ln.h for o in shop.offers):
            first = min(block, key=lambda l: l.y)
            level = RARITY_LEVEL.get(rarity) or SCROLL_PRICE_LEVEL.get(price, 1)  # the price tells the level too
            shop.offers.append(Offer("", max(titles, key=len).title(), "aug", first.x, first.y, ln.h * 2, ln.h * 2,
                                     price=price, seen_by="text", column=column, aug_titles=titles, aug_stats=stats,
                                     aug_rarity=rarity, aug_level=level))
        block = []


def _cy(self: Offer) -> float:
    return self.y + self.h / 2


Offer.cy_ = _cy  # type: ignore[attr-defined]


PIN_BONUS = 1.5  # parts of a build target you pinned count this much more
PART_OWN_WEIGHT = 0.25  # how much of a part's own record counts next to the item it builds into
UNFINISHED_DISCOUNT = 0.7  # a build you cannot finish this visit is worth less than one you can


def score(shop: Shop, data: MomData, hero: str, diff: str = "all", rnd: int | None = None,
          gold: int | None = None, owned_items: set[str] | None = None, owned_souvs: set[int] | None = None,
          owned_augs: dict[str, str] | None = None, use_hud: bool = True, model=None, plan=None, damage=None) -> list[Offer]:
    """Value every buyable offer and split 100 points between them in proportion to that value.

    A part is valued mostly by the item it builds into: it earns that item's win-probability gain in
    proportion to how much of the remaining cost it covers, so parts of a nearly finished or strong item
    rank high and parts of a weak item rank low, whatever the part's own record. Half of the part's own
    record is added on top. A part that combines with something you already own counts toward that item.

    Offers you cannot afford, or that are worth less than keeping the gold, get 0. Things you already own
    are left out. Pass `gold` to override the amount read from the screen.
    """
    # What the HUD shows is added to whatever the caller already knows the player has.
    # (`use_hud=False` leaves that to the caller, who read the HUD separately.)
    owned_items = set(owned_items or ()) | (set(shop.inv.items) if use_hud else set())
    owned_souvs = set(owned_souvs or ()) | (set(shop.inv.souvenirs) if use_hud else set())
    souvs_known = bool(owned_souvs) or (shop.inv.seen and use_hud)
    if not shop.is_shop:
        return score_choices(shop, data, hero, diff, owned_souvs)
    act = shop.stage or (1 if rnd is None else (1 if rnd <= 4 else 2 if rnd <= 9 else 3))
    gold = shop.gold if gold is None else gold
    hurdle = data.buy_hurdle(act)
    # Recorded effect of what you own on each offer (empty until context data has been published).
    owned_ctx = [("item", k, data.item_name(k)) for k in sorted(owned_items) if k in data.items]
    owned_ctx += [("souvenir", data.internal[data.S[s_]], data.S[s_]) for s_ in sorted(owned_souvs) if data.S[s_] in data.internal]
    owned_augs = owned_augs or {}  # internal name -> label, read from the augment panel
    owned_ctx += [("augment", internal, label) for internal, label in sorted(owned_augs.items())]
    have_aug = {k.lower() for k in owned_augs}

    def lift(o: Offer) -> tuple[float, str]:
        internal = o.key or (data.internal.get(data.S[o.sidxs[0]]) if o.sidxs else None)
        amount, reasons = data.context_lift(hero, o.kind, internal, owned_ctx)
        return amount, "; ".join(reasons)

    cards = {o.column: o for o in shop.offers if o.kind == "card"}
    for c in cards.values():
        c.wpa, c.source = data.lookup_wpa(hero, diff, act, rnd, "card", c.sidxs)
        c.own_wpa = c.wpa
        extra, c.why = lift(c)
        c.wpa = round(c.wpa + extra, 2)
    for o in shop.offers:
        if o.kind == "card":
            continue
        o.why, o.toward = "", ""
        if o.kind == "aug" or o.aug_titles:
            tries = [data.match_scroll(hero, t, o.aug_stats) for t in o.aug_titles]
            sidx, name, exact = max(tries, key=lambda t: (t[0] is not None, t[2]), default=(None, "", False))
            if sidx is not None:
                w, src = data.lookup_wpa(hero, diff, act, rnd, "scroll", [sidx])
                o.aug_name, o.aug_wpa = data.pretty(name, hero), w
                o.aug_internal = data.internal.get(name, "")
                if data.internal.get(name, "").lower() in have_aug:
                    o.why = "you already have this augment: it stacks"
                need = data.scroll_souvenir(name)
                if o.why:
                    pass
                elif need is not None and souvs_known and need not in owned_souvs:
                    o.aug_wpa, o.why = 0.0, f"needs {data.S[need]}, which you don't have"
                elif need is not None and not souvs_known:
                    o.why = f"only useful if you have {data.S[need]}"
                elif need is not None:
                    o.why = f"upgrades your {data.S[need]}"
                if o.kind == "aug":
                    o.name, o.sidxs, o.wpa, o.source = "Augment: " + o.aug_name, [sidx], o.aug_wpa, src + ("" if exact else ", closest match")
            elif o.kind == "aug":
                o.wpa, o.source = 0.0, "augment not in the data for this hero"
        if o.kind != "aug":
            o.own_wpa, o.source = data.lookup_wpa(hero, diff, act, rnd, o.kind, o.sidxs)
            o.wpa = o.own_wpa
        if o.kind == "comp":
            card = cards.get(o.column)
            build, o.wpa = 0.0, PART_OWN_WEIGHT * o.own_wpa
            stacks = o.why  # set above when the augment on this part is one you already have
            if card is not None and card.price:
                can_finish = gold is None or card.price <= gold
                weight = PIN_BONUS if card.pinned else (1.0 if can_finish else UNFINISHED_DISCOUNT)
                build = card.wpa * min(1.0, (o.price or 0) / card.price) * weight
                o.toward = card.name
                o.why = f"toward {card.name} ({card.wpa:+.1f})" + (", pinned" if card.pinned else "" if can_finish else ", can't finish yet")
            up = data.upgrade_with_owned(hero, diff, act, o.key, owned_items) if o.key else None
            if up and up[0] > build:
                build, o.toward, o.why = up[0], up[1], f"makes {up[1]} with your {up[2]}"
            o.wpa = round(o.wpa + build, 2)
            o.why = "; ".join(x for x in (o.why, stacks) if x and x != o.why or x == o.why and x) if stacks and stacks != o.why else o.why
        elif o.kind == "lto" and o.key:
            if o.key in owned_items:
                o.owned, o.why = True, "you already have one"
            up = data.upgrade_with_owned(hero, diff, act, o.key, owned_items)
            if up and up[0] > 0:
                o.wpa, o.toward, o.why = round(o.wpa + up[0], 2), up[1], f"makes {up[1]} with your {up[2]}"
        elif o.kind == "souv" and o.sidxs and o.sidxs[0] in owned_souvs:
            o.owned, o.why = True, "you already have it"
        if o.kind != "aug" and o.aug_wpa is not None:
            o.wpa = round(o.wpa + o.aug_wpa, 2)  # the item comes with this augment already on it
        extra, reason = lift(o)
        if extra:
            # A part's own record only counts partly (see PART_OWN_WEIGHT), and so does its lift.
            o.wpa = round(o.wpa + extra * (PART_OWN_WEIGHT if o.kind == "comp" else 1.0), 2)
            o.why = "; ".join(x for x in (o.why, reason) if x)
        card = cards.get(o.column) if o.kind == "comp" else None
        if card is not None and card.why and o.toward == card.name:
            o.why = "; ".join(x for x in (o.why, f"{card.name} {card.why}") if x)
        o.value = o.wpa - (o.price or 0) / 100 * hurdle
        o.record = o.value
        o.affordable = gold is None or (o.price or 0) <= gold
    if model is not None and model.ok and gold is not None:
        _apply_model(shop, data, model, hero, diff, act, rnd, gold, owned_items, owned_souvs, owned_augs, cards, plan, damage)
    buyable = [o for o in shop.offers if o.kind != "card" and not o.owned]
    total = sum(max(0.0, o.value) for o in buyable if o.affordable)
    for o in shop.offers:
        o.share = 0.0
    if total > 0:
        for o in buyable:
            if o.affordable:
                o.share = 100 * max(0.0, o.value) / total
    return sorted(buyable, key=lambda o: (-o.share, -o.value))


def shop_round(act: int, sub: int | None) -> int:
    """Round number in the recorded matches for the shop before stage `act`-`sub`.

    Recorded shops fall on rounds 2-4 (act 1), 6-9 (act 2) and 11-14 (act 3); rounds 5 and 10 are the
    minigames between acts. Without the stage number, the middle of the act is used.
    """
    first, last = {1: (2, 4), 2: (6, 9), 3: (11, 14)}.get(act, (2, 4))
    if sub is None:
        return (first + last) // 2
    return max(first, min(last, (sub if act == 1 else first + sub - 1)))


def _apply_model(shop: Shop, data: MomData, model, hero: str, diff: str, act: int, rnd: int | None, gold: int,
                 owned_items: set[str], owned_souvs: set[int], owned_augs: dict[str, str], cards: dict, plan=None, damage=None) -> None:
    """Replace each offer's value with the state-value model's: win chance after buying minus after passing.

    With a plan (see planner.py) the purchase is judged as if the chosen souvenirs and ability augments
    were already held, offers that are part of the plan count more, and an offer that would stop you
    affording a plan item next shop counts less.
    """
    from state_value import Holding

    if plan is not None and (plan.hero != hero or not (plan.goals or plan.chosen)):
        plan = None  # with nothing chosen the build path is only a suggestion and does not tilt the shop

    digits = re.match(r"\d+", diff or "")
    difficulty = int(digits.group()) if digits else 5  # "All": the difficulty most matches were played on
    rnd = rnd or shop_round(act, shop.sub)
    base = Holding(gold=float(gold))
    for k in owned_items:
        if k in data.items:
            base.add_item(k, float(data.items[k].get("c") or 0))
    for internal in owned_augs:
        base.augs[internal] = base.augs.get(internal, 0.0) + 1.0
    base.souvs = {data.internal[data.S[s]] for s in owned_souvs if data.S[s] in data.internal}
    shown = base  # what the win chance in the header is for: what you really hold
    if plan is not None:
        base = plan.imagine(model, base)
    todo: list[tuple[Offer, object]] = []
    for o in shop.offers:
        if o.kind == "card" or o.owned or not o.price:
            continue
        h = base.copy()
        h.gold -= o.price
        if o.kind in ("comp", "lto"):
            if not model.knows("item", o.key):
                continue
            h.add_item(o.key, float(o.price))
            if o.aug_internal:
                h.augs[o.aug_internal] = h.augs.get(o.aug_internal, 0.0) + o.aug_level
            card = cards.get(o.column) if o.kind == "comp" else None
            if card is not None and card.key and model.knows("item", card.key):
                for parts in data.items[card.key].get("rec") or []:  # the last part finishes the build
                    need: dict[str, int] = {}
                    for part in parts:
                        need[part] = need.get(part, 0) + 1
                    if all(h.items.get(part, 0) >= n for part, n in need.items()):
                        for part in parts:
                            h.remove_item(part)
                        h.add_item(card.key, 0.0)
                        break
        elif o.kind == "souv":
            internal = data.internal.get(data.S[o.sidxs[0]]) if o.sidxs else None
            if not model.knows("souv", internal):
                continue
            h.souvs.add(internal)
        elif o.kind == "aug":
            if not model.knows("aug", o.aug_internal):
                continue
            h.augs[o.aug_internal] = h.augs.get(o.aug_internal, 0.0) + o.aug_level
        todo.append((o, h))
    if not todo:
        return
    shop.win_chance = model.win_chance(hero, difficulty, rnd, act, shown)
    for (o, _), gain in zip(todo, model.gains(hero, difficulty, rnd, act, base, [h for _, h in todo])):
        o.model = round(gain, 2)
        o.value = o.model
        o.why = "; ".join(x for x in (f"model {o.model:+.1f}", o.why) if x)
    for o in shop.offers:
        o.pure = o.value
    if damage is not None and damage.ok and todo:
        from planner import DAMAGE_CAP, DAMAGE_WEIGHT, Plan, damage_change, goal_abilities

        asked = plan if plan is not None else Plan(hero=hero)
        built = goal_abilities(asked, damage)
        what = (" and ".join(k.replace("_", " ").title() for k in built) + " damage") if built else "damage"
        for (o, _), pct in zip(todo, damage_change(asked, damage, difficulty, rnd, act, base, [h for _, h in todo])):
            o.dmg = round(pct, 1)
            if abs(pct) >= 1.0:
                o.why = "; ".join(x for x in (f"{what} {pct:+.0f}%", o.why) if x)
            if built:  # you chose to build around this ability, so its damage counts toward the offer
                o.value = round(o.value + DAMAGE_WEIGHT * max(-DAMAGE_CAP, min(DAMAGE_CAP, pct)), 2)
    if plan is not None:
        _apply_plan(shop, data, model, plan, difficulty, rnd, gold, cards)


def _apply_plan(shop: Shop, data: MomData, model, plan, difficulty: int, rnd: int, gold: int, cards: dict) -> None:
    from planner import DELAY_PENALTY, PICK_BONUS, PICK_FLOOR, PLAN_BONUS, parts_of

    # Items you picked by hand are the plan; with none picked, the whole path the model made for your goals is.
    targets = {t[0]: data.item_name(t[0]) for t in plan.targets if not plan.chosen or t[0] in plan.chosen}
    steps = {part: name for k, name in targets.items() for part in parts_of(data, k)}
    goal_souvs = {data.S[s] for s in range(len(data.S)) if data.internal.get(data.S[s]) in plan.souvs} if plan.souvs else set()
    for o in shop.offers:
        if o.kind == "card" or o.owned:
            continue
        card = cards.get(o.column) if o.kind == "comp" else None
        what, an_item = "", True
        if o.key in targets:
            what = f"in your plan: {targets[o.key]}"
        elif card is not None and card.key in targets:
            what = f"in your plan: toward {targets[card.key]}"
        elif o.key in steps:
            what = f"in your plan: a part of {steps[o.key]}"
        elif o.aug_internal and o.aug_internal.lower() in plan.aug_names:
            what, an_item = "in your plan: augment for what you are building", False
        elif o.kind == "souv" and o.name in goal_souvs:
            what, an_item = "in your plan: the souvenir you chose", False
        if what:
            o.plan = what
            if plan.chosen and an_item:  # you asked for this item: it leads unless something is far better
                o.value = round(max(o.value, PICK_FLOOR) * PICK_BONUS, 2)
            elif o.value > 0:
                o.value = round(o.value * PLAN_BONUS, 2)
            o.why = "; ".join(x for x in (what, o.why) if x)
    # Saving: a plan item is on sale but out of reach now, and within reach next shop if the gold is kept.
    income = model.spec.get("income", {}).get(f"{difficulty}|{rnd}") or model.spec.get("income_any_difficulty", {}).get(str(rnd)) or 0
    waiting = [c for c in cards.values() if c.key in targets and c.price and gold < c.price <= gold + income]
    if not waiting:
        return
    card = min(waiting, key=lambda c: c.price)
    shop.advice = (f"{card.name} is in your plan and {card.price - gold:,} gold short. About {income:,} gold comes before "
                   f"the next shop: pin it, and only buy what leaves you able to afford it.")
    for o in shop.offers:
        if o.kind == "card" or o.owned or not o.price or o.price > gold or o.plan or o.value <= 0:
            continue
        if gold - o.price + income < card.price:
            o.value = round(o.value * DELAY_PENALTY, 2)
            o.why = "; ".join(x for x in (f"would delay {card.name}", o.why) if x)


def score_choices(shop: Shop, data: MomData, hero: str, diff: str, owned_souvs: set[int]) -> list[Offer]:
    """A screen that is not the shop: a souvenir pick, souvenir versus augment, or an event stall.

    Every option named on screen that the data knows is ranked, and 100 points are split between them.
    """
    tables = data.choice_options(hero, diff)
    found: dict[str, Offer] = {}
    for ln in shop.lines:
        t = _norm(ln.text)
        if len(t) < 5:
            continue
        for src in ("dealer", "door", "event"):
            best, ratio = None, 0.0
            for name in tables[src]:
                n = _norm(name.split("(")[0])
                r = 1.0 if n == t else difflib.SequenceMatcher(None, t, n).ratio()
                if r > ratio:
                    best, ratio = name, r
            if best and ratio >= (0.84 if len(t) >= 8 else 0.95) and best not in found:
                found[best] = Offer("", best, "choice", ln.x, ln.y, ln.h * 2, ln.h * 2, seen_by="text", source=src)
    # Beside souvenirs, an augment option is the dealer's souvenir augment, whatever the button calls it.
    if any(_norm(k) in data.souvenirs for k in found):
        for k in [k for k, o in found.items() if "Augment" in k and k not in tables["dealer"]]:
            del found[k]
        for ln in shop.lines:
            if re.search(r"AUGMENT", ln.text, re.I) and not any("Augment" in k for k in found):
                want = "Legendary" if re.search(r"LEGEND", ln.text, re.I) else "Rare"
                alias = next((k for k in tables["dealer"] if "Augment" in k and want in k), None) or next(
                    (k for k in tables["dealer"] if "Augment" in k), None)
                if alias:
                    found[alias] = Offer("", alias, "choice", ln.x, ln.y, ln.h * 2, ln.h * 2, seen_by="text", source="dealer")
    offers = list(found.values())
    # Each reward card prints its cost at the bottom ("LOSE 3 ALL STATS.", "ATTACK SPEED: -5").
    W = max((ln.x + ln.w for ln in shop.lines), default=1920)
    for o in offers:
        title = next((ln for ln in shop.lines if ln.x == o.x and ln.y == o.y), None)
        if title is None:
            continue
        # Put the mark on the round picture above the title, not over its letters.
        o.x, o.y, o.w, o.h = title.cx - 2 * title.h, title.y - 4.8 * title.h, 4 * title.h, 4 * title.h
        costs = [ln.text.strip() for ln in shop.lines
                 if abs(ln.cx - title.cx) < 0.06 * W and 0.08 * W < ln.y - title.y < 0.22 * W
                 and re.search(r"^LOSE\b|:\s*-\s*\d", ln.text, re.I)]
        if costs:
            o.curse = collections.Counter(costs).most_common(1)[0][0].rstrip(".")
    if len(offers) < 2:
        shop.offers = []
        return []
    # A souvenir is recorded in both the starting pick and the post-boss dealer. With an augment option on
    # screen it is the dealer; otherwise use the starting-pick record when there is one.
    heading = " ".join(ln.text for ln in shop.lines).upper()
    dealer = "FREE SOUVENIR" not in heading and "DOOR PRIZE" not in heading and (
        "YOUR REWARD" in heading or any("Augment" in o.name for o in offers))
    for o in offers:
        order = ("dealer", "door", "event") if dealer else ("door", "dealer", "event")
        src = next(s_ for s_ in order if o.name in tables[s_])
        o.wpa = o.own_wpa = tables[src][o.name]
        o.source = {"dealer": "souvenir dealer record", "door": "starting souvenir record", "event": "event stall record"}[src]
        sidx = data.souvenirs.get(_norm(o.name))
        if sidx is not None and sidx in owned_souvs:
            o.owned, o.why = True, "you already have it"
        if "Augment" in o.name and not owned_souvs:
            o.why = "random augment for a souvenir you own"
        o.value, o.price, o.affordable = o.wpa, 0, True
    live = [o for o in offers if not o.owned]
    total = sum(max(0.0, o.value) for o in live)
    for o in offers:
        o.share = 100 * max(0.0, o.value) / total if (total > 0 and not o.owned) else 0.0
    shop.offers, shop.notes = offers, []
    return sorted(live, key=lambda o: (-o.share, -o.value))


def _norm(s_: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", s_.upper())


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
    own = set(sys.argv[3].split(",")) if len(sys.argv) > 3 else set()
    ranked = score(s, d, hero_arg, owned_items=own)
    print(f"load {t1 - t0:.1f}s, read {time.time() - t1:.1f}s | gold={s.gold} stage={s.stage} unit={s.unit}")
    for o in s.offers:
        if o.kind == "card":
            print(f"  card  col{o.column} {o.name:28s} total {o.price}  WPA {o.wpa:+.2f} ({o.source}) [{o.seen_by}]")
    for o in ranked:
        print(f"  {o.share:5.1f}  {o.kind:4s} col{o.column} {o.name:28s} {o.price:>5}g  WPA {o.wpa:+.2f} value {o.value:+.2f}"
              f"  {'' if o.affordable else 'CANNOT AFFORD '}({o.source}) [{o.seen_by}]"
              + (f" +aug {o.aug_name} {o.aug_wpa:+.2f}" if o.aug_wpa is not None and o.kind != "aug" else "")
              + (f" cursed: {o.curse}" if o.curse else "") + (f" | {o.why}" if o.why else ""))
    for o in s.offers:
        if o.owned:
            print(f"  owned: {o.name}")
    for n in s.notes:
        print("  note:", n)
