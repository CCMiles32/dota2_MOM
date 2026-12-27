"""Read text from an image with the OCR engine built into Windows (no cloud, no extra install)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import cv2
import numpy as np
from winrt.windows.globalization import Language
from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
from winrt.windows.media.ocr import OcrEngine
from winrt.windows.storage.streams import DataWriter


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


def _engine() -> OcrEngine:
    eng = OcrEngine.try_create_from_language(Language("en-US"))
    if eng is None:
        eng = OcrEngine.try_create_from_user_profile_languages()
    if eng is None:
        raise RuntimeError("Windows has no OCR language installed (Settings > Time & language > Language).")
    return eng


async def _recognize(bgra: np.ndarray):
    h, w = bgra.shape[:2]
    writer = DataWriter()
    writer.write_bytes(bgra.tobytes())
    bmp = SoftwareBitmap.create_copy_from_buffer(
        writer.detach_buffer(), BitmapPixelFormat.BGRA8, w, h, BitmapAlphaMode.IGNORE
    )
    return await _engine().recognize_async(bmp)


def read_lines(bgr: np.ndarray, scale: float = 1.0) -> list[Line]:
    """OCR a BGR image. `scale` enlarges it first (small UI text reads better); boxes come back in original pixels."""
    img = bgr
    if scale != 1.0:
        img = cv2.resize(bgr, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    limit = int(OcrEngine.max_image_dimension)
    big = max(img.shape[:2])
    if big > limit:
        f = limit / big
        img = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)
        scale *= f
    bgra = cv2.cvtColor(img, cv2.COLOR_BGR2BGRA)
    result = asyncio.run(_recognize(np.ascontiguousarray(bgra)))
    out: list[Line] = []
    for ln in result.lines:
        words = list(ln.words)
        if not words:
            continue
        x0 = min(w.bounding_rect.x for w in words)
        y0 = min(w.bounding_rect.y for w in words)
        x1 = max(w.bounding_rect.x + w.bounding_rect.width for w in words)
        y1 = max(w.bounding_rect.y + w.bounding_rect.height for w in words)
        out.append(Line(ln.text, x0 / scale, y0 / scale, (x1 - x0) / scale, (y1 - y0) / scale))
    return out


if __name__ == "__main__":
    import sys

    image = cv2.imread(sys.argv[1])
    for line in read_lines(image, float(sys.argv[2]) if len(sys.argv) > 2 else 1.0):
        print(f"{line.x:7.0f} {line.y:7.0f} {line.w:5.0f}x{line.h:<4.0f} {line.text}")
