"""Decode the small digit images used by SimuWang's NAV cells.

The ranking table renders the visible NAV as a sequence of small PNG glyphs.
This module reads those page-rendered pixels and matches them against templates
learned from the same public table. It does not decode API payloads or access
authentication data.
"""
from __future__ import annotations

import base64
import json
import re
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent
TEMPLATE_PATH = ROOT / "data" / "glyph_templates.json"
IMG_SRC_RE = re.compile(
    r'<img\b[^>]*\bsrc="(data:img?/png;base64,[^"]+)"',
    re.I,
)


def _load_templates() -> dict[str, list[np.ndarray]]:
    raw = json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))
    return {
        char: [
            np.asarray(item, dtype="float32") / 255.0
            for item in items
        ]
        for char, items in raw.items()
    }


TEMPLATES = _load_templates()
CHARACTERS = sorted(TEMPLATES)


def _read_png(data_url: str) -> np.ndarray:
    encoded = data_url.split(",", 1)[1]
    raw = np.frombuffer(base64.b64decode(encoded), np.uint8)
    image = cv2.imdecode(raw, cv2.IMREAD_UNCHANGED)
    if image is None:
        raise ValueError("无法解析净值字形图片")
    if image.ndim == 3 and image.shape[2] == 4:
        alpha = image[:, :, 3:4].astype("float32") / 255
        rgb = (image[:, :, :3] * alpha + 255 * (1 - alpha)).astype("uint8")
    elif image.ndim == 3:
        rgb = image[:, :, :3]
    else:
        rgb = cv2.cvtColor(image, cv2.COLOR_GRAY2RGB)
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)


def _normalize_component(
    crop: np.ndarray,
) -> tuple[str, float]:
    height, width = crop.shape[:2]
    scale = min(20 / width, 28 / height)
    resized = cv2.resize(
        crop,
        (max(1, round(width * scale)), max(1, round(height * scale))),
        interpolation=cv2.INTER_AREA,
    )
    canvas = np.zeros((32, 24), np.uint8)
    x0 = (24 - resized.shape[1]) // 2
    y0 = (32 - resized.shape[0]) // 2
    canvas[y0:y0 + resized.shape[0], x0:x0 + resized.shape[1]] = resized
    feature = canvas.reshape(-1).astype("float32") / 255.0

    class_scores = {
        char: min(
            float(np.mean((template.reshape(-1) - feature) ** 2))
            for template in templates
        )
        for char, templates in TEMPLATES.items()
    }
    best_char = min(class_scores, key=class_scores.get)
    best = class_scores[best_char]
    other = min(
        (score for char, score in class_scores.items() if char != best_char),
        default=1.0,
    )
    # Template centers for 0 and 8 are close in this small render. Topology is
    # decisive: 8 has two enclosed holes and 0 has one.
    contours, hierarchy = cv2.findContours(
        crop, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE
    )
    holes = (
        sum(1 for item in hierarchy[0] if item[3] != -1)
        if hierarchy is not None
        else 0
    )
    if best_char == "8" and holes <= 1:
        best_char = "0"
    elif best_char == "0" and holes >= 2:
        best_char = "8"
    confidence = max(0.0, min(1.0, 1.0 - best / max(other, 1e-6)))
    return best_char, confidence


def decode_glyph_images(data_urls: list[str]) -> tuple[str, float] | None:
    """Decode visible NAV glyph images in their DOM order."""
    if not data_urls:
        return None

    decoded: list[str] = []
    confidences: list[float] = []
    for data_url in data_urls:
        gray = _read_png(data_url)
        mask = (gray < 100).astype("uint8") * 255
        count, _, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
        components = []
        for x, y, width, height, area in stats[1:]:
            if area < 6 or height < 3:
                continue
            components.append((int(x), int(y), int(width), int(height), int(area)))
        components.sort(key=lambda item: item[0])
        for x, y, width, height, area in components:
            # A period is a small component near the baseline. Random pastel
            # noise is transparent/light and is removed by the threshold.
            if width <= 8 and height <= 8 and y >= gray.shape[0] // 2:
                decoded.append(".")
                confidences.append(1.0)
                continue
            if height < 10 or area < 12:
                continue
            crop = mask[y:y + height, x:x + width]
            char, confidence = _normalize_component(crop)
            decoded.append(char)
            confidences.append(confidence)

    if not decoded:
        return None
    return "".join(decoded), sum(confidences) / len(confidences)


def decode_glyph_html(value: str) -> tuple[str, float] | None:
    """Decode all glyphs in HTML; callers must remove hidden decoy images."""
    return decode_glyph_images(IMG_SRC_RE.findall(value or ""))
