"""Find Dota item icons in a screenshot by template matching against the downloaded icon set."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

ICON_DIR = Path(__file__).resolve().parent / "icons"
NORM_W = 24  # icons are matched at this width; the screenshot is shrunk to suit
ASPECT = 64 / 88
CROP = 0.12  # ignore icon edges, where the game draws borders and badges


@dataclass
class Det:
    key: str
    score: float
    x: float
    y: float
    w: float
    h: float

    @property
    def cx(self) -> float:
        return self.x + self.w / 2

    @property
    def cy(self) -> float:
        return self.y + self.h / 2


class IconLib:
    def __init__(self, icon_dir: Path = ICON_DIR):
        self.raw: dict[str, np.ndarray] = {}
        for f in sorted(icon_dir.glob("*.png")):
            im = cv2.imread(str(f), cv2.IMREAD_UNCHANGED)
            if im is None:
                continue
            if im.ndim == 3 and im.shape[2] == 4:
                a = im[:, :, 3:4].astype(np.float32) / 255
                im = (im[:, :, :3].astype(np.float32) * a + 20 * (1 - a)).astype(np.uint8)
            self.raw[f.stem] = cv2.resize(im, (88, 64), interpolation=cv2.INTER_AREA)
        self._cache: dict[int, dict[str, np.ndarray]] = {}

    def _templates(self, w: int) -> dict[str, np.ndarray]:
        if w not in self._cache:
            h = max(8, round(w * ASPECT))
            mx, my = round(w * CROP), round(h * CROP)
            self._cache[w] = {
                k: cv2.resize(im, (w, h), interpolation=cv2.INTER_AREA)[my : h - my, mx : w - mx]
                for k, im in self.raw.items()
            }
        return self._cache[w]

    def detect(self, bgr: np.ndarray, widths: list[float], thresh: float = 0.62) -> list[Det]:
        """Find icons drawn at any of the given on-screen widths (pixels). Returns non-overlapping best matches."""
        ref = min(widths)
        f = NORM_W / ref
        small = cv2.resize(bgr, None, fx=f, fy=f, interpolation=cv2.INTER_AREA if f < 1 else cv2.INTER_CUBIC)
        dets: list[Det] = []
        for wpx in widths:
            w = max(12, round(wpx * f))
            h = max(8, round(w * ASPECT))
            mx, my = round(w * CROP), round(h * CROP)
            for key, tpl in self._templates(w).items():
                if tpl.shape[0] >= small.shape[0] or tpl.shape[1] >= small.shape[1]:
                    continue
                res = cv2.matchTemplate(small, tpl, cv2.TM_CCOEFF_NORMED)
                while True:
                    _, mv, _, ml = cv2.minMaxLoc(res)
                    if mv < thresh:
                        break
                    x, y = ml[0] - mx, ml[1] - my
                    dets.append(Det(key, float(mv), x / f, y / f, w / f, h / f))
                    cv2.rectangle(res, (ml[0] - w // 2, ml[1] - h // 2), (ml[0] + w // 2, ml[1] + h // 2), -1.0, -1)
        dets.sort(key=lambda d: -d.score)
        kept: list[Det] = []
        for d in dets:
            if all(abs(d.cx - k.cx) > 0.6 * max(d.w, k.w) or abs(d.cy - k.cy) > 0.6 * max(d.h, k.h) for k in kept):
                kept.append(d)
        return kept
