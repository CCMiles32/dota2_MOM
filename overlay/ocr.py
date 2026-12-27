"""Read text from an image, on the machine (no cloud).

Windows: the OCR engine built into Windows.
Linux:   Tesseract (install the `tesseract-ocr` package; called `tesseract` on Arch and Fedora).
"""

from __future__ import annotations

import csv
import io
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass

import cv2
import numpy as np


@dataclass
class Line:
    text: str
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


# ---- Windows --------------------------------------------------------------
def _read_windows(img: np.ndarray) -> list[Line]:
    import asyncio

    from winrt.windows.globalization import Language
    from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter

    limit = int(OcrEngine.max_image_dimension)
    f = min(1.0, limit / max(img.shape[:2]))
    if f < 1.0:
        img = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
    bgra = np.ascontiguousarray(cv2.cvtColor(img, cv2.COLOR_BGR2BGRA))

    async def go():
        eng = OcrEngine.try_create_from_language(Language("en-US")) or OcrEngine.try_create_from_user_profile_languages()
        if eng is None:
            raise RuntimeError("Windows has no OCR language installed (Settings > Time & language > Language).")
        writer = DataWriter()
        writer.write_bytes(bgra.tobytes())
        h, w = bgra.shape[:2]
        bmp = SoftwareBitmap.create_copy_from_buffer(writer.detach_buffer(), BitmapPixelFormat.BGRA8, w, h, BitmapAlphaMode.IGNORE)
        return await eng.recognize_async(bmp)

    out: list[Line] = []
    for ln in asyncio.run(go()).lines:
        words = list(ln.words)
        if not words:
            continue
        x0 = min(w.bounding_rect.x for w in words)
        y0 = min(w.bounding_rect.y for w in words)
        x1 = max(w.bounding_rect.x + w.bounding_rect.width for w in words)
        y1 = max(w.bounding_rect.y + w.bounding_rect.height for w in words)
        out.append(Line(ln.text, x0 / f, y0 / f, (x1 - x0) / f, (y1 - y0) / f))
    return out


# ---- Linux (Tesseract) ----------------------------------------------------
def _read_tesseract(img: np.ndarray) -> list[Line]:
    exe = shutil.which("tesseract")
    if not exe:
        raise RuntimeError("Tesseract is not installed. Install the tesseract-ocr package (tesseract on Arch/Fedora).")
    # The shop is light text on dark wood; Tesseract reads dark text on a light page far better.
    gray = 255 - cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        cv2.imwrite(path, gray)
        res = subprocess.run([exe, path, "stdout", "--psm", "11", "-l", "eng", "tsv"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    finally:
        os.unlink(path)
    words: list[Line] = []
    for row in csv.DictReader(io.StringIO(res.stdout), delimiter="\t", quoting=csv.QUOTE_NONE):
        text = (row.get("text") or "").strip()
        try:
            conf = float(row.get("conf") or -1)
        except ValueError:
            conf = -1
        if not text or conf < 25:
            continue
        words.append(Line(text, float(row["left"]), float(row["top"]), float(row["width"]), float(row["height"])))
    # Join words that sit on the same row with a normal word gap, so "TOTAL: 2,700" is one line as on Windows.
    words.sort(key=lambda w: (w.cy, w.x))
    lines: list[Line] = []
    for w in sorted(words, key=lambda w: w.x):
        best = None
        for ln in lines:
            hh = max(ln.h, w.h)
            if abs(ln.cy - w.cy) < 0.45 * hh and 0 <= w.x - (ln.x + ln.w) < 1.3 * hh and min(ln.h, w.h) > 0.45 * hh:
                best = ln
                break
        if best is None:
            lines.append(Line(w.text, w.x, w.y, w.w, w.h))
        else:
            y0, y1 = min(best.y, w.y), max(best.y + best.h, w.y + w.h)
            best.text += " " + w.text
            best.w = w.x + w.w - best.x
            best.y, best.h = y0, y1 - y0
    return lines


def read_lines(bgr: np.ndarray, scale: float = 1.0) -> list[Line]:
    """OCR a BGR image. `scale` resizes it first (small UI text reads better); boxes come back in original pixels."""
    img = bgr
    if scale != 1.0:
        img = cv2.resize(bgr, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC if scale > 1 else cv2.INTER_AREA)
    lines = _read_windows(img) if sys.platform == "win32" else _read_tesseract(img)
    fx, fy = bgr.shape[1] / img.shape[1], bgr.shape[0] / img.shape[0]
    return [Line(ln.text, ln.x * fx, ln.y * fy, ln.w * fx, ln.h * fy) for ln in lines]


if __name__ == "__main__":
    image = cv2.imread(sys.argv[1])
    for line in read_lines(image, float(sys.argv[2]) if len(sys.argv) > 2 else 1.0):
        print(f"{line.x:7.0f} {line.y:7.0f} {line.w:5.0f}x{line.h:<4.0f} {line.text}")
