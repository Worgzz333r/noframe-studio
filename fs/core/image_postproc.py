# -*- coding: utf-8 -*-
"""NoFrame Studio — post-decode anti-Nyquist cleanup, isotropic /32 pad/unpad, and LAB tone guard.

Extracted from pipeline.py to keep core modules focused and maintainable.
"""
from __future__ import annotations

import math
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageOps


def _open_oriented(path: str | Path) -> Image.Image:
    with Image.open(path) as im:
        im.load()
        return ImageOps.exif_transpose(im).copy()


def is_qwen_nyquist_filter_enabled() -> bool:
    """Return True unless explicitly disabled via FS_QWEN_NYQUIST_FILTER=0."""
    raw = str(os.environ.get("FS_QWEN_NYQUIST_FILTER", "1")).strip().lower()
    return raw not in ("0", "false", "off", "no")


def apply_qwen_nyquist_filter(
    rgb: np.ndarray,
    *,
    luma_clamp: float = 2.5,
    chroma_strength: float = 1.0,
    edge_protect: bool = True,
) -> np.ndarray:
    """Suppress Qwen Image 2.1 + WanVAE 16x Nyquist artifacts in float32 YCbCr.

    - Cb/Cr: separable [0.25, 0.5, 0.25] binomial filter (strict zero at Nyquist)
      removes 2px green/magenta chroma aliasing from WanVAE on fine textures.
    - Y: narrowband demodulator on (-1)^(x+y), (-1)^x, (-1)^y carriers with
      GaussianBlur(sigma=5) clamped to +-luma_clamp removes phase-locked 2x2 grid
      on flat skies/skin without touching real detail.
    - edge_protect: blends back original pixels on very sharp high-contrast edges
      (grad > 80..220) to preserve crisp small colored typography and 1px lines.
    """
    if rgb is None or rgb.ndim != 3 or rgb.shape[2] != 3:
        return rgb
    h, w = rgb.shape[:2]
    if h < 16 or w < 16:
        return rgb

    f = rgb.astype(np.float32)
    r, g, b = f[..., 0], f[..., 1], f[..., 2]
    y = 0.299 * r + 0.587 * g + 0.114 * b
    cb = -0.168736 * r - 0.331264 * g + 0.5 * b
    cr = 0.5 * r - 0.418688 * g - 0.081312 * b

    if chroma_strength > 0.0:
        k = np.array([0.25, 0.5, 0.25], dtype=np.float32)
        cb_f = cv2.sepFilter2D(cb, cv2.CV_32F, k, k, borderType=cv2.BORDER_REFLECT_101)
        cr_f = cv2.sepFilter2D(cr, cv2.CV_32F, k, k, borderType=cv2.BORDER_REFLECT_101)
        cs = float(np.clip(chroma_strength, 0.0, 1.0))
        cb = cb * (1.0 - cs) + cb_f * cs
        cr = cr * (1.0 - cs) + cr_f * cs

    if luma_clamp > 0.0:
        yy = np.where((np.arange(h) & 1) == 0, 1.0, -1.0).astype(np.float32)[:, None]
        xx = np.where((np.arange(w) & 1) == 0, 1.0, -1.0).astype(np.float32)[None, :]
        corr = np.zeros_like(y)
        for carrier in (yy * xx, xx, yy):
            demod = cv2.GaussianBlur(
                y * carrier, (0, 0), sigmaX=5.0, sigmaY=5.0, borderType=cv2.BORDER_REFLECT_101
            )
            corr += np.clip(demod, -luma_clamp, luma_clamp) * carrier
        y = y - corr

    ro = y + 1.402 * cr
    go = y - 0.344136 * cb - 0.714136 * cr
    bo = y + 1.772 * cb
    filtered = np.stack([ro, go, bo], axis=-1)

    if edge_protect:
        gray = 0.299 * r + 0.587 * g + 0.114 * b
        gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
        grad = np.hypot(gx, gy)
        # Include Laplacian magnitude so 1px thin strokes/text centers (where Sobel is 0) are also protected
        lap = np.abs(cv2.Laplacian(gray, cv2.CV_32F))
        edge_energy = np.maximum(grad, lap * 0.65)
        protect = np.clip((edge_energy - 80.0) / 140.0, 0.0, 1.0)[..., None]
        filtered = filtered * (1.0 - protect) + f * protect

    return np.clip(filtered, 0.0, 255.0).round().astype(np.uint8)


def apply_qwen_nyquist_filter_file(
    image_path: str,
    *,
    out_dir: str | Path | None = None,
) -> str:
    """Apply Qwen 2.1 Nyquist cleanup to an image file on disk and return the cleaned path."""
    if not image_path or not os.path.isfile(image_path) or not is_qwen_nyquist_filter_enabled():
        return image_path
    im = _open_oriented(image_path)
    try:
        rgb = np.asarray(im.convert("RGB"), dtype=np.uint8)
    finally:
        im.close()
    cleaned = apply_qwen_nyquist_filter(rgb)
    target_dir = Path(out_dir) if out_dir else Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = str(target_dir / f"qwen_nyq_{uuid.uuid4().hex[:10]}.png")
    Image.fromarray(cleaned, mode="RGB").save(out_path, "PNG")
    return out_path


def compute_isotropic_pad_plan(
    orig_w: int,
    orig_h: int,
    target_w: int,
    target_h: int,
    *,
    allow_upscale: bool = False,
) -> dict[str, int] | None:
    """Compute an isotropic resize + minimal symmetric /32 pad plan to avoid anisotropic stretch.

    Returns None when (orig_w, orig_h) already scales isotropically to (target_w, target_h)
    within 0.25% aspect error (no pad needed). Otherwise returns dict with:
      fit_w, fit_h: isotropic size fitting inside padded (pad_w, pad_h)
      pad_w, pad_h: multiple-of-32 diffusion dimensions (<= 2048)
      pad_l, pad_t, pad_r, pad_b: symmetric pixel padding (each side <= 16 px)
    """
    ow, oh = int(orig_w), int(orig_h)
    tw, th = int(target_w), int(target_h)
    if ow <= 0 or oh <= 0 or tw <= 0 or th <= 0:
        return None
    orig_ar = ow / float(oh)
    target_ar = tw / float(th)
    if abs(orig_ar - target_ar) / orig_ar <= 0.0025:
        return None

    # Isotropic target dimensions keeping area close to tw*th (optionally allowing small-crop upscale boost)
    raw_area_scale = math.sqrt((tw * th) / float(ow * oh))
    area_scale = raw_area_scale if allow_upscale else min(1.0, raw_area_scale)
    max_side_scale = 2048.0 / float(max(ow, oh))
    sc = min(area_scale, max_side_scale)
    fit_w = max(64, int(round(ow * sc)))
    fit_h = max(64, int(round(oh * sc)))

    pad_w = min(2048, max(256, ((fit_w + 31) // 32) * 32))
    pad_h = min(2048, max(256, ((fit_h + 31) // 32) * 32))
    # Clamp fit_w/fit_h if ceiling hit 2048 while preserving aspect ratio
    if fit_w > pad_w or fit_h > pad_h:
        clamp_sc = min(pad_w / float(fit_w), pad_h / float(fit_h))
        fit_w = max(64, int(round(fit_w * clamp_sc)))
        fit_h = max(64, int(round(fit_h * clamp_sc)))

    rem_w = max(0, pad_w - fit_w)
    rem_h = max(0, pad_h - fit_h)
    if rem_w == 0 and rem_h == 0:
        return None
    # Guard: padding per side should stay small (<= 16 px); if not, fall back to standard scaling
    pad_l = rem_w // 2
    pad_r = rem_w - pad_l
    pad_t = rem_h // 2
    pad_b = rem_h - pad_t
    if max(pad_l, pad_r, pad_t, pad_b) > 16:
        return None

    return {
        "orig_w": ow,
        "orig_h": oh,
        "fit_w": fit_w,
        "fit_h": fit_h,
        "pad_w": pad_w,
        "pad_h": pad_h,
        "pad_l": pad_l,
        "pad_t": pad_t,
        "pad_r": pad_r,
        "pad_b": pad_b,
    }


def prepare_padded_image(
    image_path: str,
    plan: dict[str, int],
    out_dir: str | Path | None = None,
    *,
    border_mode: int = cv2.BORDER_REPLICATE,
) -> str:
    """Isotropically resize image to (fit_w, fit_h) and pad symmetrically to (pad_w, pad_h)."""
    im = _open_oriented(image_path)
    try:
        rgb_im = im.convert("RGB")
        fit_w, fit_h = int(plan["fit_w"]), int(plan["fit_h"])
        if rgb_im.size != (fit_w, fit_h):
            rgb_im = rgb_im.resize((fit_w, fit_h), Image.Resampling.LANCZOS)
        arr = np.asarray(rgb_im, dtype=np.uint8)
    finally:
        im.close()
    padded = cv2.copyMakeBorder(
        arr,
        int(plan["pad_t"]),
        int(plan["pad_b"]),
        int(plan["pad_l"]),
        int(plan["pad_r"]),
        border_mode,
    )
    target_dir = Path(out_dir) if out_dir else Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = str(target_dir / f"padded_{uuid.uuid4().hex[:10]}.png")
    Image.fromarray(padded, mode="RGB").save(out_path, "PNG")
    return out_path


def unpad_rendered_image(
    rendered_path: str,
    plan: dict[str, int],
    out_dir: str | Path | None = None,
) -> str:
    """Crop symmetric /32 padding back off a rendered image (supports both raw and upscaled outputs)."""
    if not rendered_path or not os.path.isfile(rendered_path) or not plan:
        return rendered_path
    im = _open_oriented(rendered_path)
    try:
        rgb = im.convert("RGB")
        rw, rh = rgb.size
        pad_w, pad_h = int(plan["pad_w"]), int(plan["pad_h"])
        if pad_w <= 0 or pad_h <= 0:
            return rendered_path
        sx = rw / float(pad_w)
        sy = rh / float(pad_h)
        x0 = max(0, int(round(int(plan["pad_l"]) * sx)))
        y0 = max(0, int(round(int(plan["pad_t"]) * sy)))
        cw = max(1, int(round(int(plan["fit_w"]) * sx)))
        ch = max(1, int(round(int(plan["fit_h"]) * sy)))
        x1 = min(rw, x0 + cw)
        y1 = min(rh, y0 + ch)
        if x1 <= x0 or y1 <= y0 or (x0 == 0 and y0 == 0 and x1 == rw and y1 == rh):
            return rendered_path
        cropped = rgb.crop((x0, y0, x1, y1))
    finally:
        im.close()
    target_dir = Path(out_dir) if out_dir else Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = str(target_dir / f"unpad_{uuid.uuid4().hex[:10]}.png")
    cropped.save(out_path, "PNG")
    return out_path


def blend_ultrasharp_with_lanczos(
    native_path: str,
    ultrasharp_path: str,
    *,
    alpha: float = 0.50,
    out_dir: str | Path | None = None,
) -> str:
    """Blend ESRGAN UltraSharp output with Lanczos-upscaled native render to avoid oversharpening."""
    w_us = float(np.clip(alpha, 0.0, 1.0))
    nat_im = _open_oriented(native_path)
    us_im = _open_oriented(ultrasharp_path)
    try:
        us_rgb = us_im.convert("RGB")
        nat_rgb = nat_im.convert("RGB")
        if nat_rgb.size != us_rgb.size:
            nat_rgb = nat_rgb.resize(us_rgb.size, Image.Resampling.LANCZOS)
        blended = Image.blend(nat_rgb, us_rgb, w_us)
    finally:
        nat_im.close()
        us_im.close()
    target_dir = Path(out_dir) if out_dir else Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = str(target_dir / f"us_blend_{uuid.uuid4().hex[:10]}.png")
    blended.save(out_path, "PNG")
    return out_path


def match_boundary_tone_lab(
    orig_rgb: np.ndarray,
    rend_rgb: np.ndarray,
    bin_mask_u8: np.ndarray,
    *,
    max_laplacian_pixels: int = 8_000_000,
    iqr_l_guard: float = 6.0,
    inside_de_guard: float = 18.0,
) -> np.ndarray:
    """Match exposure/color drift using an outer ring, guarded against relight/recolor false shifts.

    Skips global LAB shift when:
      - outer ring L-difference IQR > iqr_l_guard (uneven shadow/reflection crossing boundary), OR
      - median inside-mask color deltaE > inside_de_guard (intentional object recoloring/material swap).
    """
    h, w = orig_rgb.shape[:2]
    r_in = 4
    r_out = max(12, min(32, round(max(h, w) * 0.025)))
    k_in = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (r_in * 2 + 1, r_in * 2 + 1))
    k_out = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (r_out * 2 + 1, r_out * 2 + 1))
    ring = (cv2.dilate(bin_mask_u8, k_out) > 127) & (cv2.dilate(bin_mask_u8, k_in) <= 127)
    if int(ring.sum()) < 120:
        return rend_rgb

    orig_ring_lab = cv2.cvtColor(orig_rgb[ring][None, :, :], cv2.COLOR_RGB2LAB)[0].astype(np.float32)
    rend_ring_lab = cv2.cvtColor(rend_rgb[ring][None, :, :], cv2.COLOR_RGB2LAB)[0].astype(np.float32)
    diff_l = orig_ring_lab[:, 0] - rend_ring_lab[:, 0]
    iqr_l = float(np.percentile(diff_l, 75.0) - np.percentile(diff_l, 25.0))
    if iqr_l > iqr_l_guard:
        return rend_rgb

    raw_dL = float(np.median(diff_l))
    raw_da = float(np.median(orig_ring_lab[:, 1] - rend_ring_lab[:, 1]))
    raw_db = float(np.median(orig_ring_lab[:, 2] - rend_ring_lab[:, 2]))

    inside = bin_mask_u8 > 127
    if int(inside.sum()) >= 120:
        orig_in_lab = cv2.cvtColor(orig_rgb[inside][None, :, :], cv2.COLOR_RGB2LAB)[0].astype(np.float32)
        rend_in_lab = cv2.cvtColor(rend_rgb[inside][None, :, :], cv2.COLOR_RGB2LAB)[0].astype(np.float32)
        in_med_diff = np.median(orig_in_lab, axis=0) - np.median(rend_in_lab, axis=0)
        chroma_de_inside = float(math.hypot(float(in_med_diff[1]), float(in_med_diff[2])))
        rel_dl_inside = abs(float(in_med_diff[0]) - raw_dL)
        if chroma_de_inside > min(inside_de_guard, 14.0) or rel_dl_inside > inside_de_guard:
            return rend_rgb

    if math.sqrt(raw_dL * raw_dL + raw_da * raw_da + raw_db * raw_db) > 35.0:
        return rend_rgb

    dL = float(np.clip(raw_dL, -16.0, 16.0))
    da = float(np.clip(raw_da, -10.0, 10.0))
    db = float(np.clip(raw_db, -10.0, 10.0))
    if abs(dL) < 0.4 and abs(da) < 0.3 and abs(db) < 0.3:
        return rend_rgb

    if h * w <= max_laplacian_pixels:
        dist_in = cv2.distanceTransform((bin_mask_u8 > 127).astype(np.uint8), cv2.DIST_L2, 5)
        falloff_px = max(24.0, float(round(max(h, w) * 0.06)))
        t = np.clip(dist_in / falloff_px, 0.0, 1.0)
        w_map = (1.0 - 0.75 * (t * t * (3.0 - 2.0 * t))).astype(np.float32)
        rend_lab = cv2.cvtColor(rend_rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
        rend_lab[..., 0] += dL * w_map
        rend_lab[..., 1] += da * w_map
        rend_lab[..., 2] += db * w_map
        np.clip(rend_lab, 0.0, 255.0, out=rend_lab)
        return cv2.cvtColor(rend_lab.astype(np.uint8), cv2.COLOR_LAB2RGB)

    rend_lab_u8 = cv2.cvtColor(rend_rgb, cv2.COLOR_RGB2LAB)
    base_lut = np.arange(256, dtype=np.int16)
    for ch, delta in ((0, dL), (1, da), (2, db)):
        shift = int(round(delta))
        if shift != 0:
            lut = np.clip(base_lut + shift, 0, 255).astype(np.uint8)
            rend_lab_u8[..., ch] = cv2.LUT(rend_lab_u8[..., ch], lut)
    return cv2.cvtColor(rend_lab_u8, cv2.COLOR_LAB2RGB)
