"""Read what the player already has from the HUD at the bottom of the screen.

Only the picture is used: item icons in the inventory grid, the round souvenir icons under the
SOUVENIRS label, the hero name above the portrait and the gold counter in the corner.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field

import cv2
import numpy as np

from icons import IconLib
from mom_data import MomData

ITEM_W = 0.0585  # inventory slot width as a fraction of screen height
ITEM_THRESH = 0.80
SOUV_D = 0.046  # souvenir circle diameter as a fraction of screen height
SOUV_THRESH = 0.80  # live captures: the right souvenir scores 0.84-0.96, look-alikes up to 0.76
MIN_STD = 30.0  # grey-level spread a real icon has


@dataclass
class Inventory:
    items: list[str] = field(default_factory=list)  # item keys
    souvenirs: list[int] = field(default_factory=list)  # string indices
    hero: str | None = None  # hero key
    gold: int | None = None
    seen: bool = False  # the HUD was on screen at all


class SouvenirLib:
    """Souvenir pictures from the dashboard data, matched by their centre (the HUD shows them in a circle)."""

    def __init__(self, data: MomData):
        self.icons: dict[int, np.ndarray] = {}
        table, images = data.base.get("SI", {}), data.base.get("I", [])
        for sidx in set(data.souvenirs.values()):
            idx = table.get(str(sidx))
            if idx is None:
                continue
            raw = base64.b64decode(images[idx].split(",", 1)[1])
            im = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
            if im is not None:
                self.icons[sidx] = im

    def detect(self, region: np.ndarray, diameter: float) -> list[tuple[int, float, float]]:
        """Souvenirs in the region as (string index, score, centre x), best first, one per place."""
        hits: list[tuple[int, float, float]] = []
        for scale in (0.86, 1.0, 1.15):
            side = max(14, round(diameter * scale))
            m = round(side * 0.2)
            for sidx, im in self.icons.items():
                tpl = cv2.resize(im, (side, side), interpolation=cv2.INTER_AREA if side < im.shape[0] else cv2.INTER_CUBIC)[m:-m, m:-m]
                if tpl.shape[0] >= region.shape[0] or tpl.shape[1] >= region.shape[1]:
                    continue
                res = cv2.matchTemplate(region, tpl, cv2.TM_CCOEFF_NORMED)
                _, mv, _, ml = cv2.minMaxLoc(res)
                patch = region[ml[1] : ml[1] + tpl.shape[0], ml[0] : ml[0] + tpl.shape[1]]
                if mv >= SOUV_THRESH and _textured(patch):
                    hits.append((sidx, float(mv), ml[0] + tpl.shape[1] / 2))
        hits.sort(key=lambda h: -h[1])
        kept: list[tuple[int, float, float]] = []
        for h in hits:
            if all(abs(h[2] - k[2]) > 0.6 * diameter for k in kept):
                kept.append(h)
        return kept


def _textured(patch: np.ndarray) -> bool:
    """False for empty slots and plain background, which correlate with dark icons by accident."""
    return patch.size > 0 and float(cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY).std()) >= MIN_STD


def read_inventory(bgr: np.ndarray, lines: list, data: MomData, lib: IconLib, souv_lib: SouvenirLib) -> Inventory:
    H, W = bgr.shape[:2]
    inv = Inventory()
    low = [ln for ln in lines if ln.y > 0.78 * H]

    heroes = {re.sub(r"[^A-Z]", "", name.upper()): key for key, name in data.heroes}
    for ln in low:
        key = heroes.get(re.sub(r"[^A-Z]", "", ln.text.upper()))
        if key and 0.2 * W < ln.cx < 0.6 * W:
            inv.hero, inv.seen = key, True
            break

    # Gold counter in the bottom right corner: read the patch again enlarged and take the commonest answer.
    num = re.compile(r"(\d{1,3}(?:,\d{3})+|\d{1,6})\s*$")
    clock = re.compile(r"\d\s*[/:.-]\s*\d")  # a taskbar date or time over a windowed game is not gold
    spots = [ln for ln in low if ln.cx > 0.86 * W and ln.y > 0.9 * H and num.search(ln.text.strip()) and not clock.search(ln.text)]
    if spots:
        import ocr

        ln = max(spots, key=lambda l: l.h)
        x0, y0 = int(max(0, ln.x - 1.1 * ln.h)), int(max(0, ln.y - 0.8 * ln.h))
        patch = bgr[y0 : int(min(H, ln.y + 2 * ln.h)), x0:W]
        golds = [int(num.search(l.text.strip()).group(1).replace(",", "")) for l in spots]
        for zoom in (2, 3, 4):
            for got in ocr.read_lines(patch, zoom):
                if (m := num.search(got.text.strip())) and got.h > 0.6 * ln.h and not clock.search(got.text):
                    golds.append(int(m.group(1).replace(",", "")))
        if golds:
            best = max(set(golds), key=golds.count)
            inv.gold = best if golds.count(best) >= 2 else None

    label = next((ln for ln in low if re.search(r"SOUVENIRS", ln.text, re.I)), None)
    if label is not None:
        inv.seen = True
        x0, x1 = int(max(0, label.cx - 0.2 * H)), int(min(W, label.cx + 0.2 * H))
        y0 = int(label.y + label.h)
        region = bgr[y0 : int(min(H, y0 + 1.7 * SOUV_D * H)), x0:x1]
        if region.shape[0] > 20:
            inv.souvenirs = [s for s, _, _ in souv_lib.detect(region, SOUV_D * H)]

    # The inventory grid sits right of the ability bar, in the bottom strip.
    y0, x0, x1 = int(0.83 * H), int(0.55 * W), int(0.82 * W)
    dets = lib.detect(bgr[y0:H, x0:x1], [ITEM_W * H * s for s in (0.92, 1.0, 1.08)], thresh=ITEM_THRESH)
    dets = [d for d in dets if _textured(bgr[y0 + max(0, int(d.y)) : y0 + int(d.y + d.h), x0 + max(0, int(d.x)) : x0 + int(d.x + d.w)])]
    inv.items = [d.key for d in sorted(dets, key=lambda d: (round(d.y / (0.03 * H)), d.x))]
    if dets:
        inv.seen = True
    return inv


if __name__ == "__main__":
    import sys

    import ocr

    data, lib = MomData(), IconLib()
    for path in sys.argv[1:]:
        img = cv2.imread(path)
        lines = ocr.read_lines(img, max(1.0, min(2.0, 3000 / img.shape[1])))
        got = read_inventory(img, lines, data, lib, SouvenirLib(data))
        print(path, "| hero", got.hero, "| gold", got.gold, "| items", [data.item_name(k) for k in got.items],
              "| souvenirs", [data.S[s] for s in got.souvenirs])
