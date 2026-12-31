# -*- coding: utf-8 -*-
"""NoFrame Studio — Aspect ratio presets & T2I dimension math (multiple-of-32 aligned)."""
from __future__ import annotations

import math
from typing import Any

ASPECT_PRESETS: dict[str, tuple[int, int]] = {
    "1:1": (1, 1),
    "5:4": (5, 4),
    "4:3": (4, 3),
    "3:2": (3, 2),
    "16:9": (16, 9),
    "21:9": (21, 9),
    "4:5": (4, 5),
    "3:4": (3, 4),
    "2:3": (2, 3),
    "9:16": (9, 16),
}

VALID_ASPECT_RATIOS: tuple[str, ...] = tuple(ASPECT_PRESETS.keys()) + ("custom",)


def normalize_aspect_ratio(val: Any) -> str:
    """Normalize an aspect ratio string to a supported preset or 'custom' (default '1:1')."""
    raw = str(val or "").strip().lower()
    if raw in VALID_ASPECT_RATIOS:
        return raw
    return "1:1"


def _round_half_up(x: float) -> int:
    return int(math.floor(x + 0.5))


def normalize_custom_side(
    val: Any,
    default: int = 1024,
    *,
    multiple: int = 32,
    min_side: int = 256,
    max_side: int = 2048,
) -> int:
    """Parse a finite custom dimension, clamp to [min_side, max_side], and round to `multiple`."""
    if isinstance(val, bool) or val is None or val == "":
        num = default
    else:
        try:
            fv = float(val)
            if not math.isfinite(fv) or fv <= 0:
                num = default
            else:
                num = fv
        except (TypeError, ValueError, OverflowError):
            num = default
    clamped = max(min_side, min(max_side, _round_half_up(num / multiple) * multiple))
    return int(clamped)


def compute_t2i_dimensions(
    resolution: Any = "1024",
    aspect_ratio: Any = "1:1",
    custom_width: Any = None,
    custom_height: Any = None,
    *,
    multiple: int = 32,
    min_side: int = 256,
    max_side: int = 2048,
) -> tuple[int, int]:
    """Compute area-preserving T2I dimensions aligned to `multiple` (32) within [min_side, max_side]."""
    ar = normalize_aspect_ratio(aspect_ratio)
    if ar == "custom":
        w = normalize_custom_side(custom_width, 1024, multiple=multiple, min_side=min_side, max_side=max_side)
        h = normalize_custom_side(custom_height, 1024, multiple=multiple, min_side=min_side, max_side=max_side)
        return w, h

    raw = str(resolution or "1024").strip().lower()
    if raw in ("", "auto", "авто", "original"):
        target = 1024
    else:
        try:
            fv = float(raw)
            target = int(fv) if math.isfinite(fv) and fv > 0 else 1024
        except (TypeError, ValueError, OverflowError):
            target = 1024
    target = max(min_side, min(max_side, target))

    if ar == "1:1":
        side = max(min_side, min(max_side, _round_half_up(target / multiple) * multiple))
        return int(side), int(side)

    rw, rh = ASPECT_PRESETS[ar]
    area = float(target * target)
    ratio = rw / rh
    raw_w = math.sqrt(area * ratio)
    raw_h = math.sqrt(area / ratio)
    cap = min(1.0, max_side / max(raw_w, raw_h))
    w = max(min_side, min(max_side, _round_half_up((raw_w * cap) / multiple) * multiple))
    h = max(min_side, min(max_side, _round_half_up((raw_h * cap) / multiple) * multiple))
    return int(w), int(h)
