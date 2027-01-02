# -*- coding: utf-8 -*-
"""NoFrame Studio — unified single-pass INTER_LANCZOS4 hybrid alignment engine.

Handles both full-frame and masked diffusion drift recovery:
  1. Grayscale ECC (subpixel accurate when lighting is preserved)
  2. Structural-inlier Sobel ECC at 1408px cap (invariant to relighting / sky swaps)
  3. CLAHE + SIFT + RANSAC fallback (recovers 2–4.5% scale + large shift across heavy relights)
  4. Deadzone skip (< 0.5 px when no resize is needed -> zero unnecessary resampling blur)
  5. Single-pass scale+affine warp via INTER_LANCZOS4 with OOB border guard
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

DEADZONE_PX = 0.5
MAX_SCALE_DELTA = 0.045
MAX_SHEAR = 0.012
MAX_SHIFT_FRAC = 0.05
MAX_OOB_FRAC = 0.035


def _open_oriented(path: str | Path) -> Image.Image:
    with Image.open(path) as im:
        im.load()
        return ImageOps.exif_transpose(im).copy()


def preserve_orig_aspect_size(orig_size: tuple[int, int], rend_size: tuple[int, int]) -> tuple[int, int]:
    """Return rendered size adjusted to orig_size aspect ratio without upscaling past orig_size."""
    orig_w, orig_h = int(orig_size[0]), int(orig_size[1])
    rend_w, rend_h = int(rend_size[0]), int(rend_size[1])
    if orig_w <= 0 or orig_h <= 0 or rend_w <= 0 or rend_h <= 0:
        return (rend_w, rend_h)
    orig_ar = orig_w / orig_h
    rend_ar = rend_w / rend_h
    if abs(orig_ar - rend_ar) / orig_ar <= 0.0005:
        return (rend_w, rend_h)
    scale = math.sqrt((rend_w * rend_h) / (orig_w * orig_h))
    base_w = min(orig_w, max(1, int(round(orig_w * scale))))
    best_pair = (base_w, min(orig_h, max(1, int(round(base_w / orig_ar)))))
    best_key = (abs((best_pair[0] / best_pair[1]) - orig_ar) / orig_ar, 0)
    for tw in range(max(1, base_w - 24), min(orig_w, base_w + 24) + 1):
        th = min(orig_h, max(1, int(round(tw / orig_ar))))
        key = (abs((tw / th) - orig_ar) / orig_ar, abs(tw - base_w))
        if key < best_key:
            best_key = key
            best_pair = (tw, th)
    return best_pair


def max_corner_displacement(warp: np.ndarray, w: int, h: int) -> float:
    """Compute max Euclidean displacement of the four frame corners under a 2x3 affine warp."""
    max_d = 0.0
    for x, y in ((0.0, 0.0), (float(w), 0.0), (0.0, float(h)), (float(w), float(h))):
        nx = float(warp[0, 0]) * x + float(warp[0, 1]) * y + float(warp[0, 2])
        ny = float(warp[1, 0]) * x + float(warp[1, 1]) * y + float(warp[1, 2])
        d = math.hypot(nx - x, ny - y)
        if d > max_d:
            max_d = d
    return max_d


def gradient_magnitude_f32(gray_u8: np.ndarray) -> np.ndarray:
    """Normalized Sobel gradient magnitude invariant to lighting/season inversion."""
    blur = cv2.GaussianBlur(gray_u8.astype(np.float32), (3, 3), 0.8)
    gx = cv2.Sobel(blur, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(blur, cv2.CV_32F, 0, 1, ksize=3)
    mag = np.sqrt(gx * gx + gy * gy)
    p99 = float(np.percentile(mag, 99.0))
    if p99 <= 1e-6:
        return np.zeros_like(mag, dtype=np.float32)
    return np.clip(mag / p99, 0.0, 1.0).astype(np.float32)


def structural_inlier_mask(
    ga: np.ndarray,
    gb_shifted: np.ndarray,
    base_mask: np.ndarray | None = None,
) -> np.ndarray | None:
    """Build a binary uint8 mask of regions whose local gradient structure agrees."""
    h, w = ga.shape[:2]
    k = max(31, (min(h, w) // 10) | 1)
    mu_a = cv2.boxFilter(ga, cv2.CV_32F, (k, k))
    mu_b = cv2.boxFilter(gb_shifted, cv2.CV_32F, (k, k))
    da = ga - mu_a
    db = gb_shifted - mu_b
    cov = cv2.boxFilter(da * db, cv2.CV_32F, (k, k))
    va = cv2.boxFilter(da * da, cv2.CV_32F, (k, k))
    vb = cv2.boxFilter(db * db, cv2.CV_32F, (k, k))
    denom = np.sqrt(np.maximum(va * vb, 0.0)) + 1e-6
    ncc = cov / denom
    energy = np.minimum(va, vb)
    if base_mask is not None:
        bm = base_mask > 0
        if int(bm.sum()) < 256:
            return None
        e_thr = max(1e-5, float(np.percentile(energy[bm], 30.0)))
        valid = bm & (ncc >= 0.25) & (energy >= e_thr)
        if float(valid.sum()) / float(bm.sum()) < 0.15:
            ncc_thr = max(0.10, float(np.percentile(ncc[bm], 60.0)))
            valid = bm & (ncc >= ncc_thr)
    else:
        e_thr = max(1e-5, float(np.percentile(energy, 30.0)))
        valid = (ncc >= 0.25) & (energy >= e_thr)
        if float(valid.mean()) < 0.15:
            ncc_thr = max(0.10, float(np.percentile(ncc, 60.0)))
            valid = ncc >= ncc_thr
    mask = (valid.astype(np.uint8)) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))
    if base_mask is not None:
        mask = cv2.bitwise_and(mask, base_mask)
    if float((mask > 0).mean()) < 0.06:
        return None
    return mask


def pearson_corr_masked(ga: np.ndarray, gb_warped: np.ndarray, mask: np.ndarray | None) -> float:
    """Compute Pearson correlation between two float32 gradient maps inside an optional uint8 mask."""
    if mask is not None:
        sel = mask > 0
        if int(sel.sum()) < 64:
            return -1.0
        a = ga[sel]
        b = gb_warped[sel]
    else:
        a = ga.ravel()
        b = gb_warped.ravel()
    a = a - float(a.mean())
    b = b - float(b.mean())
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom <= 1e-8:
        return -1.0
    return float(np.dot(a, b) / denom)


def _oob_fraction(composed_dst_to_src: np.ndarray, w: int, h: int, src_w: int, src_h: int) -> float:
    corners = np.array(
        [[0.0, 0.0, 1.0], [w - 1.0, 0.0, 1.0], [0.0, h - 1.0, 1.0], [w - 1.0, h - 1.0, 1.0]],
        dtype=np.float32,
    )
    mapped = corners @ composed_dst_to_src.T
    min_x, max_x = float(mapped[:, 0].min()), float(mapped[:, 0].max())
    min_y, max_y = float(mapped[:, 1].min()), float(mapped[:, 1].max())
    oob_l = max(0.0, -0.5 - min_x) / max(1.0, float(src_w))
    oob_r = max(0.0, max_x - (src_w - 0.5)) / max(1.0, float(src_w))
    oob_t = max(0.0, -0.5 - min_y) / max(1.0, float(src_h))
    oob_b = max(0.0, max_y - (src_h - 0.5)) / max(1.0, float(src_h))
    return min(1.0, max(oob_l, oob_r) + max(oob_t, oob_b))


def estimate_sift_inverse_warp(
    orig_rgb: np.ndarray,
    rend_rgb: np.ndarray,
    *,
    input_mask: np.ndarray | None = None,
    max_scale_delta: float = MAX_SCALE_DELTA,
    max_shift_frac: float = MAX_SHIFT_FRAC,
) -> tuple[np.ndarray | None, float]:
    """Estimate dst(orig)->src(rend) inverse affine warp via CLAHE + SIFT + RANSAC.

    Returns (M_inv_2x3, inlier_ratio) compatible with WARP_INVERSE_MAP convention.
    """
    if not hasattr(cv2, "SIFT_create"):
        return None, 0.0
    h, w = orig_rgb.shape[:2]
    if h < 64 or w < 64:
        return None, 0.0
    try:
        sc = min(1.0, 640.0 / max(1, h, w))
        sw = max(32, int(round(w * sc)))
        sh = max(32, int(round(h * sc)))
        g1 = cv2.resize(cv2.cvtColor(orig_rgb, cv2.COLOR_RGB2GRAY), (sw, sh), interpolation=cv2.INTER_AREA)
        g2 = cv2.resize(cv2.cvtColor(rend_rgb, cv2.COLOR_RGB2GRAY), (sw, sh), interpolation=cv2.INTER_AREA)
        ms = cv2.resize(input_mask, (sw, sh), interpolation=cv2.INTER_NEAREST) if input_mask is not None else None
        clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
        g1c = clahe.apply(g1)
        g2c = clahe.apply(g2)

        sift = cv2.SIFT_create(nfeatures=1200)
        kp1, d1 = sift.detectAndCompute(g1c, ms)
        kp2, d2 = sift.detectAndCompute(g2c, ms)
        if d1 is None or d2 is None or len(kp1) < 14 or len(kp2) < 14:
            return None, 0.0

        bf = cv2.BFMatcher(cv2.NORM_L2)
        raw_matches = bf.knnMatch(d1, d2, k=2)
        good = [m for pair in raw_matches if len(pair) == 2 for m, n in [pair] if m.distance < 0.72 * n.distance]
        if len(good) < 14:
            return None, 0.0

        pts1 = np.float32([kp1[m.queryIdx].pt for m in good]) / sc
        pts2 = np.float32([kp2[m.trainIdx].pt for m in good]) / sc
        reproj_thresh = max(3.0, max(h, w) * 0.0035)
        # M maps src(rend) -> dst(orig)
        M_fwd, inliers = cv2.estimateAffinePartial2D(pts2, pts1, method=cv2.RANSAC, ransacReprojThreshold=reproj_thresh)
        if M_fwd is None or inliers is None or not np.all(np.isfinite(M_fwd)):
            return None, 0.0

        inl = inliers.ravel().astype(bool)
        n_inl = int(inl.sum())
        inlier_ratio = n_inl / float(len(good))
        min_inl = 12 if input_mask is not None else 16
        if n_inl < min_inl or inlier_ratio < 0.35:
            return None, 0.0

        pred = (M_fwd[:, :2] @ pts2[inl].T).T + M_fwd[:, 2]
        med_err = float(np.median(np.hypot(pred[:, 0] - pts1[inl, 0], pred[:, 1] - pts1[inl, 1])))
        if med_err > max(2.5, max(h, w) * 0.0025):
            return None, 0.0

        scale = math.hypot(float(M_fwd[0, 0]), float(M_fwd[0, 1]))
        angle = abs(math.degrees(math.atan2(float(M_fwd[1, 0]), float(M_fwd[0, 0]))))
        if not ((1.0 - max_scale_delta) <= scale <= (1.0 + max_scale_delta)) or angle > 1.5:
            return None, 0.0

        max_shift = max(16.0, max(h, w) * max_shift_frac)
        if max_corner_displacement(M_fwd, w, h) > max_shift:
            return None, 0.0

        M_inv = cv2.invertAffineTransform(M_fwd).astype(np.float32)
        if not np.all(np.isfinite(M_inv)):
            return None, 0.0
        return M_inv, inlier_ratio
    except Exception:
        return None, 0.0


def align_fullframe_sift_fallback(orig_rgb: np.ndarray, rend_rgb: np.ndarray) -> tuple[np.ndarray, bool]:
    """Recover full-frame micro-drift across dramatic relighting via CLAHE+SIFT+RANSAC + INTER_LANCZOS4."""
    h, w = orig_rgb.shape[:2]
    M_inv, _ratio = estimate_sift_inverse_warp(orig_rgb, rend_rgb)
    if M_inv is None:
        return rend_rgb, False
    shift = max_corner_displacement(M_inv, w, h)
    if shift < DEADZONE_PX:
        return rend_rgb, False
    if _oob_fraction(M_inv, w, h, w, h) > MAX_OOB_FRAC:
        return rend_rgb, False
    warped = cv2.warpAffine(
        rend_rgb,
        M_inv,
        (w, h),
        flags=cv2.INTER_LANCZOS4 | cv2.WARP_INVERSE_MAP,
        borderMode=cv2.BORDER_REPLICATE,
    )
    return warped, True


def estimate_gradient_warp(
    orig_rgb: np.ndarray,
    rend_rgb: np.ndarray,
    *,
    base_mask: np.ndarray | None = None,
    max_scale_delta: float = MAX_SCALE_DELTA,
    max_shift_frac: float = MAX_SHIFT_FRAC,
) -> tuple[np.ndarray | None, float, np.ndarray | None, np.ndarray | None, np.ndarray | None, float, float]:
    """Estimate warp using two-pass Sobel-edge ECC with automatic structural-inlier masking.

    Returns (full_warp, score, ga, gb, inlier_mask, sx_ratio, sy_ratio).
    """
    h, w = orig_rgb.shape[:2]
    if h < 32 or w < 32:
        return None, -1.0, None, None, None, 1.0, 1.0

    scale = min(1.0, 1408.0 / max(1, h, w))
    sw = max(32, int(round(w * scale)))
    sh = max(32, int(round(h * scale)))
    sx_ratio = sw / float(w)
    sy_ratio = sh / float(h)

    orig_g = cv2.cvtColor(orig_rgb, cv2.COLOR_RGB2GRAY)
    rend_g = cv2.cvtColor(rend_rgb, cv2.COLOR_RGB2GRAY)
    if sw != w or sh != h:
        orig_g = cv2.resize(orig_g, (sw, sh), interpolation=cv2.INTER_AREA)
        rend_g = cv2.resize(rend_g, (sw, sh), interpolation=cv2.INTER_AREA)
        mask_s = cv2.resize(base_mask, (sw, sh), interpolation=cv2.INTER_NEAREST) if base_mask is not None else None
    else:
        mask_s = base_mask

    ga = gradient_magnitude_f32(orig_g)
    gb = gradient_magnitude_f32(rend_g)
    if float(ga.std()) < 0.01 or float(gb.std()) < 0.01:
        return None, -1.0, ga, gb, None, sx_ratio, sy_ratio

    max_affine_shift = max(24.0, max(h, w) * max_shift_frac)
    max_shift_s = max_affine_shift * max(sx_ratio, sy_ratio)
    hann = cv2.createHanningWindow((sw, sh), cv2.CV_32F)
    if mask_s is not None:
        mb = mask_s > 0
        if int(mb.sum()) < 256:
            return None, -1.0, ga, gb, None, sx_ratio, sy_ratio
        ga_z = np.where(mb, ga - float(ga[mb].mean()), 0.0).astype(np.float32)
        gb_z = np.where(mb, gb - float(gb[mb].mean()), 0.0).astype(np.float32)
    else:
        ga_z = (ga - float(ga.mean())).astype(np.float32)
        gb_z = (gb - float(gb.mean())).astype(np.float32)
    (dx_s, dy_s), resp = cv2.phaseCorrelate(ga_z * hann, gb_z * hann)
    if resp < 0.10 or math.hypot(dx_s, dy_s) > max_shift_s:
        dx_s, dy_s = 0.0, 0.0

    # Pass 1: coarse Sobel translation
    warp_t = np.array([[1.0, 0.0, float(dx_s)], [0.0, 1.0, float(dy_s)]], dtype=np.float32)
    criteria_p1 = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 60, 1e-5)
    try:
        cc_t, warp_t = cv2.findTransformECC(ga, gb, warp_t, cv2.MOTION_TRANSLATION, criteria_p1, mask_s, 5)
    except cv2.error:
        return None, -1.0, ga, gb, None, sx_ratio, sy_ratio
    if not math.isfinite(float(cc_t)) or float(cc_t) < 0.40:
        return None, -1.0, ga, gb, None, sx_ratio, sy_ratio

    # Structural-inlier mask excluding replaced sky / heavily altered regions
    gb_shifted = cv2.warpAffine(
        gb,
        warp_t,
        (sw, sh),
        flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
        borderMode=cv2.BORDER_REFLECT_101,
    )
    inlier_mask = structural_inlier_mask(ga, gb_shifted, base_mask=mask_s)
    eff_mask = inlier_mask if inlier_mask is not None else mask_s

    # Pass 2: refine translation + affine inside inlier_mask
    criteria_p2 = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 80, 1e-5)
    if inlier_mask is not None:
        try:
            cc_t2, warp_t2 = cv2.findTransformECC(
                ga, gb, warp_t.copy(), cv2.MOTION_TRANSLATION, criteria_p2, inlier_mask, 5
            )
            if math.isfinite(float(cc_t2)) and float(cc_t2) >= 0.40:
                cc_t, warp_t = cc_t2, warp_t2
        except cv2.error:
            pass

    best_score = float(cc_t)
    full_warp = np.array(
        [[1.0, 0.0, float(warp_t[0, 2]) / sx_ratio], [0.0, 1.0, float(warp_t[1, 2]) / sy_ratio]],
        dtype=np.float32,
    )

    try:
        cc_a, warp_a = cv2.findTransformECC(
            ga, gb, warp_t.copy(), cv2.MOTION_AFFINE, criteria_p2, eff_mask, 5
        )
        full_a = np.array(
            [
                [float(warp_a[0, 0]), float(warp_a[0, 1]) * (sy_ratio / sx_ratio), float(warp_a[0, 2]) / sx_ratio],
                [float(warp_a[1, 0]) * (sx_ratio / sy_ratio), float(warp_a[1, 1]), float(warp_a[1, 2]) / sy_ratio],
            ],
            dtype=np.float32,
        )
        if (
            math.isfinite(float(cc_a))
            and float(cc_a) >= 0.45
            and float(cc_a) >= float(cc_t) + 0.002
            and np.all(np.isfinite(full_a))
            and abs(float(full_a[0, 0]) - 1.0) <= max_scale_delta
            and abs(float(full_a[1, 1]) - 1.0) <= max_scale_delta
            and abs(float(full_a[0, 1])) <= MAX_SHEAR
            and abs(float(full_a[1, 0])) <= MAX_SHEAR
            and max_corner_displacement(full_a, w, h) <= max_affine_shift
        ):
            full_warp = full_a
            best_score = float(cc_a)
    except cv2.error:
        pass

    return full_warp, best_score, ga, gb, inlier_mask, sx_ratio, sy_ratio


def _quadrant_agreement(
    ga: np.ndarray,
    gb: np.ndarray,
    gb_warped: np.ndarray,
    mask: np.ndarray | None,
) -> tuple[int, int, int]:
    """Return (active_quadrants, improved_quadrants, degraded_quadrants) on a 2x2 grid."""
    gh, gw = ga.shape[:2]
    my, mx = gh // 2, gw // 2
    if my < 16 or mx < 16:
        return 0, 0, 0
    active_q = 0
    improved_q = 0
    degraded_q = 0
    for y0, y1 in ((0, my), (my, gh)):
        for x0, x1 in ((0, mx), (mx, gw)):
            qa = ga[y0:y1, x0:x1]
            qb = gb[y0:y1, x0:x1]
            qw = gb_warped[y0:y1, x0:x1]
            qm = mask[y0:y1, x0:x1] if mask is not None else None
            if qm is not None:
                sel = qm > 0
                if int(sel.sum()) < 64 or float(qa[sel].std()) <= 0.015:
                    continue
            else:
                if float(qa.std()) <= 0.015:
                    continue
            active_q += 1
            q_id = pearson_corr_masked(qa, qb, qm)
            q_cand = pearson_corr_masked(qa, qw, qm)
            if q_cand > q_id + 0.001:
                improved_q += 1
            elif q_cand < q_id - 0.005:
                degraded_q += 1
    return active_q, improved_q, degraded_q


def _estimate_hybrid_warp(
    orig_rgb: np.ndarray,
    rend_cmp: np.ndarray,
    *,
    input_mask: np.ndarray | None = None,
    max_scale_delta: float = MAX_SCALE_DELTA,
    max_shift_frac: float = MAX_SHIFT_FRAC,
) -> tuple[np.ndarray | None, str, np.ndarray | None]:
    """Unified warp estimator shared by full-frame and masked alignment.

    Returns (best_warp_2x3_inv, method_name, fallback_trans_2x3_inv).
    """
    oh, ow = orig_rgb.shape[:2]
    if oh < 16 or ow < 16:
        return None, "identity", None

    scale = min(1.0, 1408.0 / max(1, oh, ow))
    sw = max(16, int(round(ow * scale)))
    sh = max(16, int(round(oh * scale)))
    sx_r = sw / float(ow)
    sy_r = sh / float(oh)

    orig_g = cv2.cvtColor(orig_rgb, cv2.COLOR_RGB2GRAY)
    rend_g = cv2.cvtColor(rend_cmp, cv2.COLOR_RGB2GRAY)
    if sw != ow or sh != oh:
        orig_g = cv2.resize(orig_g, (sw, sh), interpolation=cv2.INTER_AREA)
        rend_g = cv2.resize(rend_g, (sw, sh), interpolation=cv2.INTER_AREA)
        mask_s = cv2.resize(input_mask, (sw, sh), interpolation=cv2.INTER_NEAREST) if input_mask is not None else None
    else:
        mask_s = input_mask

    og_f = orig_g.astype(np.float32)
    rg_f = rend_g.astype(np.float32)
    if mask_s is not None:
        mb = mask_s > 0
        if int(mb.sum()) < 256 or float(og_f[mb].std()) < 2.0:
            return None, "identity", None
    else:
        mb = None
        if float(og_f.std()) < 2.0 or float(rg_f.std()) < 2.0:
            return None, "identity", None

    max_shift_full = max(24.0, max(oh, ow) * max_shift_frac)
    max_shift_s = max_shift_full * max(sx_r, sy_r)

    candidates: list[tuple[str, np.ndarray, np.ndarray | None]] = []
    gray_cc = -1.0

    # 1. Grayscale ECC (highest subpixel precision when lighting is preserved)
    og_z = np.where(mb, og_f - float(og_f[mb].mean()), 0.0).astype(np.float32) if mb is not None else (og_f - float(og_f.mean())).astype(np.float32)
    rg_z = np.where(mb, rg_f - float(rg_f[mb].mean()), 0.0).astype(np.float32) if mb is not None else (rg_f - float(rg_f.mean())).astype(np.float32)
    hann = cv2.createHanningWindow((sw, sh), cv2.CV_32F)
    (dx_s, dy_s), resp = cv2.phaseCorrelate(og_z * hann, rg_z * hann)
    if resp < 0.12 or math.hypot(dx_s, dy_s) > max_shift_s:
        dx_s, dy_s = 0.0, 0.0

    warp_t = np.array([[1.0, 0.0, float(dx_s)], [0.0, 1.0, float(dy_s)]], dtype=np.float32)
    criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 60, 1e-5)
    try:
        cc_t, warp_t = cv2.findTransformECC(og_f, rg_f, warp_t, cv2.MOTION_TRANSLATION, criteria, inputMask=mask_s)
        if math.isfinite(float(cc_t)) and float(cc_t) >= 0.45:
            gray_cc = float(cc_t)
            gray_trans_w = np.array(
                [[1.0, 0.0, float(warp_t[0, 2]) / sx_r], [0.0, 1.0, float(warp_t[1, 2]) / sy_r]],
                dtype=np.float32,
            )
            gray_w = gray_trans_w
            gray_trans_ok = gray_trans_w if max_corner_displacement(gray_trans_w, ow, oh) <= max_shift_full else None
            if gray_cc >= 0.55:
                try:
                    cc_a, warp_a = cv2.findTransformECC(
                        og_f, rg_f, warp_t.copy(), cv2.MOTION_AFFINE, criteria, inputMask=mask_s
                    )
                    fa = np.array(
                        [
                            [float(warp_a[0, 0]), float(warp_a[0, 1]) * (sy_r / sx_r), float(warp_a[0, 2]) / sx_r],
                            [float(warp_a[1, 0]) * (sx_r / sy_r), float(warp_a[1, 1]), float(warp_a[1, 2]) / sy_r],
                        ],
                        dtype=np.float32,
                    )
                    if (
                        math.isfinite(float(cc_a))
                        and float(cc_a) >= 0.65
                        and float(cc_a) >= gray_cc - 0.005
                        and np.all(np.isfinite(fa))
                        and abs(float(fa[0, 0]) - 1.0) <= max_scale_delta
                        and abs(float(fa[1, 1]) - 1.0) <= max_scale_delta
                        and abs(float(fa[0, 1])) <= MAX_SHEAR
                        and abs(float(fa[1, 0])) <= MAX_SHEAR
                        and max_corner_displacement(fa, ow, oh) <= max_shift_full
                    ):
                        gray_w = fa
                except cv2.error:
                    pass
            if max_corner_displacement(gray_w, ow, oh) <= max_shift_full:
                candidates.append(("gray_ecc", gray_w, gray_trans_ok))
    except cv2.error:
        if resp >= 0.30 and 0.0 < math.hypot(dx_s, dy_s) <= max_shift_s:
            pc_w = np.array([[1.0, 0.0, float(dx_s) / sx_r], [0.0, 1.0, float(dy_s) / sy_r]], dtype=np.float32)
            candidates.append(("phase_corr", pc_w, pc_w))

    # High-confidence grayscale ECC fast-path:
    # - sub-deadzone shift -> return identity immediately (skip Sobel/SIFT cost)
    # - otherwise verify identity gain + 2x2 quadrant agreement so a single moving object
    #   on a static background cannot drag the whole frame.
    ga: np.ndarray | None = None
    gb: np.ndarray | None = None
    gsx, gsy = sx_r, sy_r
    if gray_cc >= 0.88 and candidates:
        cand_name, cand_w, cand_trans = candidates[0]
        if max_corner_displacement(cand_w, ow, oh) < DEADZONE_PX:
            return None, "identity", None
        ga = gradient_magnitude_f32(orig_g)
        gb = gradient_magnitude_f32(rend_g)
        ws_fp = np.array(
            [
                [float(cand_w[0, 0]), float(cand_w[0, 1]) * (sx_r / sy_r), float(cand_w[0, 2]) * sx_r],
                [float(cand_w[1, 0]) * (sy_r / sx_r), float(cand_w[1, 1]), float(cand_w[1, 2]) * sy_r],
            ],
            dtype=np.float32,
        )
        gb_fp = cv2.warpAffine(
            gb, ws_fp, (sw, sh), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REFLECT_101
        )
        id_r_fp = pearson_corr_masked(ga, gb, mask_s)
        cand_r_fp = pearson_corr_masked(ga, gb_fp, mask_s)
        active_q, improved_q, degraded_q = _quadrant_agreement(ga, gb, gb_fp, mask_s)
        spatial_ok = (
            active_q == 0
            or (active_q == 1 and improved_q == 1 and degraded_q == 0)
            or (active_q >= 2 and improved_q >= 2 and (degraded_q == 0 or improved_q >= 2 * degraded_q))
        )
        if cand_r_fp > id_r_fp + 0.002 and spatial_ok:
            return cand_w, cand_name, cand_trans

    # 2. Structural-inlier Sobel ECC (handles relighting, sky replacement, luminance inversion)
    grad_warp, _gscore, ga_s, gb_s, inlier_mask, gsx_s, gsy_s = estimate_gradient_warp(
        orig_rgb,
        rend_cmp,
        base_mask=input_mask,
        max_scale_delta=max_scale_delta,
        max_shift_frac=max_shift_frac,
    )
    if ga_s is not None and gb_s is not None:
        ga, gb, gsx, gsy = ga_s, gb_s, gsx_s, gsy_s
    if grad_warp is not None and max_corner_displacement(grad_warp, ow, oh) <= max_shift_full:
        is_pure_trans = (
            abs(float(grad_warp[0, 0]) - 1.0) < 1e-4
            and abs(float(grad_warp[1, 1]) - 1.0) < 1e-4
            and abs(float(grad_warp[0, 1])) < 1e-4
            and abs(float(grad_warp[1, 0])) < 1e-4
        )
        candidates.append(("sobel_ecc", grad_warp, grad_warp if is_pure_trans else None))

    # 3. CLAHE + SIFT + RANSAC fallback (recovers heavy relights + 2-4.5% scale shifts like #59)
    if gray_cc < 0.78:
        sift_w, _sratio = estimate_sift_inverse_warp(
            orig_rgb,
            rend_cmp,
            input_mask=input_mask,
            max_scale_delta=max_scale_delta,
            max_shift_frac=max_shift_frac,
        )
        if sift_w is not None:
            candidates.append(("sift_ransac", sift_w, None))

    if not candidates:
        return None, "identity", None

    if ga is None or gb is None:
        ga = gradient_magnitude_f32(orig_g)
        gb = gradient_magnitude_f32(rend_g)
        gsx, gsy = sx_r, sy_r
    gh, gw = ga.shape[:2]
    eval_base = cv2.resize(input_mask, (gw, gh), interpolation=cv2.INTER_NEAREST) if (input_mask is not None and (gw, gh) != (ow, oh)) else input_mask

    def _warp_gb(wmat: np.ndarray) -> np.ndarray:
        ws = np.array(
            [
                [float(wmat[0, 0]), float(wmat[0, 1]) * (gsx / gsy), float(wmat[0, 2]) * gsx],
                [float(wmat[1, 0]) * (gsy / gsx), float(wmat[1, 1]), float(wmat[1, 2]) * gsy],
            ],
            dtype=np.float32,
        )
        return cv2.warpAffine(
            gb, ws, (gw, gh), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REFLECT_101
        )

    # Anchor evaluation mask ONLY on a post-shift candidate (never unshifted ga/gb when drift is large)
    eval_mask = inlier_mask
    if eval_mask is None:
        best_full_r = pearson_corr_masked(ga, gb, eval_base)
        best_gbw = None
        for _name, wmat, _tw in candidates:
            gbw = _warp_gb(wmat)
            fr = pearson_corr_masked(ga, gbw, eval_base)
            if fr > best_full_r:
                best_full_r = fr
                best_gbw = gbw
        if best_gbw is not None:
            eval_mask = structural_inlier_mask(ga, best_gbw, base_mask=eval_base)
    if eval_mask is None:
        eval_mask = eval_base

    id_score = pearson_corr_masked(ga, gb, eval_mask)
    best_name, best_warp, best_trans, best_score = "identity", None, None, id_score
    for name, wmat, tw in candidates:
        gbw = _warp_gb(wmat)
        sc = pearson_corr_masked(ga, gbw, eval_mask)
        min_gain = 0.005 if name == "sift_ransac" else 0.002
        if sc > best_score + min_gain:
            active_q, improved_q, degraded_q = _quadrant_agreement(ga, gb, gbw, eval_mask)
            if active_q >= 2 and improved_q <= 1 and degraded_q >= 2:
                continue
            best_name, best_warp, best_trans, best_score = name, wmat, tw, sc

    return best_warp, best_name, best_trans


def _resize_clean(img: np.ndarray, target_w: int, target_h: int) -> np.ndarray:
    """Use INTER_AREA for >1.5x downscale (anti-aliased) and INTER_LANCZOS4 otherwise."""
    ih, iw = img.shape[:2]
    interp = cv2.INTER_AREA if (iw > target_w * 1.5 and ih > target_h * 1.5) else cv2.INTER_LANCZOS4
    return cv2.resize(img, (target_w, target_h), interpolation=interp)


def _apply_single_pass_warp(
    rend_rgb: np.ndarray,
    target_w: int,
    target_h: int,
    best_warp: np.ndarray | None,
    *,
    border_mode: int = cv2.BORDER_REFLECT_101,
    deadzone_px: float = DEADZONE_PX,
    max_oob_frac: float = MAX_OOB_FRAC,
    fallback_trans: np.ndarray | None = None,
) -> tuple[np.ndarray, bool]:
    """Compose optional resize + affine warp in one INTER_LANCZOS4 pass with half-pixel alignment, AA downscale, deadzone, and OOB guard."""
    rh, rw = rend_rgb.shape[:2]
    need_resize = (rw, rh) != (target_w, target_h)
    if best_warp is None:
        if not need_resize:
            return rend_rgb, False
        return _resize_clean(rend_rgb, target_w, target_h), False

    shift_px = max_corner_displacement(best_warp, target_w, target_h)
    if shift_px < deadzone_px:
        if not need_resize:
            return rend_rgb, False
        return _resize_clean(rend_rgb, target_w, target_h), False

    sx_out = rw / float(target_w)
    sy_out = rh / float(target_h)
    hx = 0.5 * (sx_out - 1.0)
    hy = 0.5 * (sy_out - 1.0)
    composed = np.array(
        [
            [float(best_warp[0, 0]) * sx_out, float(best_warp[0, 1]) * sx_out, float(best_warp[0, 2]) * sx_out + hx],
            [float(best_warp[1, 0]) * sy_out, float(best_warp[1, 1]) * sy_out, float(best_warp[1, 2]) * sy_out + hy],
        ],
        dtype=np.float32,
    )
    oob = _oob_fraction(composed, target_w, target_h, rw, rh)
    if oob > max_oob_frac:
        # Use independent translation candidate if available, else evaluate affine displacement at frame center
        if fallback_trans is not None:
            tx = float(fallback_trans[0, 2])
            ty = float(fallback_trans[1, 2])
        else:
            cx = (target_w - 1.0) * 0.5
            cy = (target_h - 1.0) * 0.5
            tx = (float(best_warp[0, 0]) - 1.0) * cx + float(best_warp[0, 1]) * cy + float(best_warp[0, 2])
            ty = float(best_warp[1, 0]) * cx + (float(best_warp[1, 1]) - 1.0) * cy + float(best_warp[1, 2])
        trans_composed = np.array(
            [[sx_out, 0.0, tx * sx_out + hx], [0.0, sy_out, ty * sy_out + hy]],
            dtype=np.float32,
        )
        if math.hypot(tx, ty) >= deadzone_px and _oob_fraction(trans_composed, target_w, target_h, rw, rh) <= max_oob_frac:
            composed = trans_composed
        else:
            if not need_resize:
                return rend_rgb, False
            return _resize_clean(rend_rgb, target_w, target_h), False

    src_for_warp = rend_rgb
    if sx_out > 1.5 or sy_out > 1.5:
        sig_x = 0.45 * math.sqrt(max(0.0, sx_out * sx_out - 1.0)) if sx_out > 1.5 else 0.0
        sig_y = 0.45 * math.sqrt(max(0.0, sy_out * sy_out - 1.0)) if sy_out > 1.5 else 0.0
        if sig_x > 0.0 and sig_y > 0.0:
            src_for_warp = cv2.GaussianBlur(rend_rgb, (0, 0), sigmaX=sig_x, sigmaY=sig_y)
        elif sig_x > 0.0:
            src_for_warp = cv2.GaussianBlur(rend_rgb, (0, 1), sigmaX=sig_x, sigmaY=0.0)
        elif sig_y > 0.0:
            src_for_warp = cv2.GaussianBlur(rend_rgb, (1, 0), sigmaX=0.0, sigmaY=sig_y)

    warped = cv2.warpAffine(
        src_for_warp,
        composed,
        (target_w, target_h),
        flags=cv2.INTER_LANCZOS4 | cv2.WARP_INVERSE_MAP,
        borderMode=border_mode,
    )
    return warped, True


def align_fullframe_to_original(orig_rgb: np.ndarray, rend_rgb: np.ndarray) -> tuple[np.ndarray, bool]:
    """Recover full-frame diffusion drift in a single INTER_LANCZOS4 pass."""
    oh, ow = orig_rgb.shape[:2]
    rh, rw = rend_rgb.shape[:2]
    if oh < 16 or ow < 16 or rh < 16 or rw < 16:
        return rend_rgb, False
    rend_cmp = cv2.resize(rend_rgb, (ow, oh), interpolation=cv2.INTER_AREA) if (rw, rh) != (ow, oh) else rend_rgb
    best_warp, _method, trans_warp = _estimate_hybrid_warp(orig_rgb, rend_cmp)
    return _apply_single_pass_warp(
        rend_rgb, ow, oh, best_warp, border_mode=cv2.BORDER_REFLECT_101, fallback_trans=trans_warp
    )


def align_rendered_to_original_masked(
    orig_rgb: np.ndarray,
    rend_rgb: np.ndarray,
    bin_mask_u8: np.ndarray,
) -> np.ndarray:
    """Recover diffusion drift on masked edits using unmasked background pixels (hybrid ECC + Sobel + SIFT)."""
    oh, ow = orig_rgb.shape[:2]
    rh, rw = rend_rgb.shape[:2]
    k_excl = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (17, 17))
    unmasked = cv2.dilate(bin_mask_u8, k_excl) <= 127
    if float(unmasked.mean()) < 0.15:
        if (rw, rh) != (ow, oh):
            return _resize_clean(rend_rgb, ow, oh)
        return rend_rgb
    unmasked_u8 = (unmasked.astype(np.uint8)) * 255
    rend_cmp = cv2.resize(rend_rgb, (ow, oh), interpolation=cv2.INTER_AREA) if (rw, rh) != (ow, oh) else rend_rgb
    best_warp, _method, trans_warp = _estimate_hybrid_warp(orig_rgb, rend_cmp, input_mask=unmasked_u8)
    aligned, _warped = _apply_single_pass_warp(
        rend_rgb, ow, oh, best_warp, border_mode=cv2.BORDER_REPLICATE, fallback_trans=trans_warp
    )
    return aligned


def apply_fullframe_align(
    rendered_path: str,
    orig_path: str,
    *,
    preserve_aspect: bool = True,
    target_size: tuple[int, int] | None = None,
    out_dir: str | Path | None = None,
) -> str:
    """Restore original aspect ratio and remove diffusion drift in one single-pass INTER_LANCZOS4 warp."""
    if not orig_path or not os.path.isfile(orig_path) or not rendered_path or not os.path.isfile(rendered_path):
        return rendered_path

    orig_im = _open_oriented(orig_path)
    rend_im = _open_oriented(rendered_path)
    try:
        orig_rgb = orig_im.convert("RGB")
        rend_rgb = rend_im.convert("RGB")
        if target_size is not None and int(target_size[0]) > 0 and int(target_size[1]) > 0:
            eff_size = (int(target_size[0]), int(target_size[1]))
        else:
            eff_size = preserve_orig_aspect_size(orig_rgb.size, rend_rgb.size) if preserve_aspect else rend_rgb.size
        did_resize = rend_rgb.size != eff_size
        orig_cmp = orig_rgb.resize(eff_size, Image.Resampling.LANCZOS) if orig_rgb.size != eff_size else orig_rgb
        aligned_arr, did_warp = align_fullframe_to_original(
            np.asarray(orig_cmp, dtype=np.uint8),
            np.asarray(rend_rgb, dtype=np.uint8),
        )
    finally:
        orig_im.close()
        rend_im.close()

    if not did_warp and not did_resize:
        return rendered_path

    target_dir = Path(out_dir) if out_dir else Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = str(target_dir / f"qwen_aligned_{uuid.uuid4().hex[:10]}.png")
    Image.fromarray(aligned_arr, mode="RGB").save(out_path, "PNG")
    return out_path
