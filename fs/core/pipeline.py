# -*- coding: utf-8 -*-
"""NoFrame Studio — Qwen Edit generation pipeline (mask crop/stitch, enhance, submit, finish)."""
from __future__ import annotations

import math
import os
import random
import re
import tempfile
import threading
import time
import urllib.error
import uuid
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np
from PIL import Image, ImageFile, ImageFilter, ImageOps

from fs.core import (
    alignment,
    aspect as aspect_mod,
    comfy,
    config,
    enhancer,
    history as history_core,
    image_postproc,
    models_manager,
    pills as pills_mod,
    sliders as sliders_mod,
)

ImageFile.LOAD_TRUNCATED_IMAGES = True

AUTO_MAX_SIDE = 1024
RESOLUTION_PRESETS = ("768", "1024", "1280", "1536", "original")
MASK_ALPHA_THRESHOLD = 8
MASK_MIN_PIXELS = 100


def normalize_resolution(resolution: Any) -> str:
    """Normalize resolution preset ('auto' -> '1024', 'original', or numeric string)."""
    raw = str(resolution or "1024").strip().lower()
    if raw in ("", "auto", "авто"):
        return "1024"
    if raw == "original":
        return "original"
    try:
        fv = float(raw)
        if not math.isfinite(fv):
            return "1024"
        n = max(256, min(2048, int(round(fv / 32) * 32)))
        return str(n)
    except (TypeError, ValueError, OverflowError):
        return "1024"


def _safe_float(val: Any, default: float, lo: float | None = None, hi: float | None = None) -> float:
    if isinstance(val, bool) or val is None or val == "":
        return default
    try:
        fv = float(val)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(fv):
        return default
    if lo is not None:
        fv = max(lo, fv)
    if hi is not None:
        fv = min(hi, fv)
    return fv


def _safe_int(val: Any, default: int, lo: int | None = None, hi: int | None = None) -> int:
    if isinstance(val, bool) or val is None or val == "":
        return default
    try:
        if isinstance(val, int):
            iv = val
        else:
            s = str(val).strip()
            try:
                iv = int(s)
            except ValueError:
                fv = float(s)
                if not math.isfinite(fv):
                    return default
                iv = int(fv)
    except (TypeError, ValueError, OverflowError):
        return default
    if lo is not None:
        iv = max(lo, iv)
    if hi is not None:
        iv = min(hi, iv)
    return iv


def _safe_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off", ""):
            return False
        return default
    return bool(val)


_MAX_LAPLACIAN_PIXELS = 12_000_000


class JobInterruptedError(RuntimeError):
    """Raised when a job is stopped/interrupted by the user or ComfyUI."""


def format_comfy_error(raw: Any) -> str:
    """Map common ComfyUI technical failures to concise, actionable messages."""
    text = str(raw or "").strip()
    low = text.lower()
    if (
        "acceleratorerror" in low
        or "cudaerrormemoryallocation" in low
    ):
        return (
            "GPU ran out of VRAM (CUDA allocation error). ComfyUI may stay stuck until restarted — "
            "click Restart on ComfyUI in Settings → Engines, or lower Resolution / stop LLM Sidecar."
        )
    if (
        "out of memory" in low
        or "outofmemoryerror" in low
    ):
        return (
            "GPU ran out of VRAM. Try restarting ComfyUI, lowering Resolution, stopping LLM Sidecar, "
            "or switching to a lower VRAM Profile in Settings."
        )
    if (
        "hostbuf_file_reader_read failed" in low
        or "winerror 1455" in low
        or "paging file is too small" in low
    ):
        return (
            "ComfyUI failed to read model weights into memory (likely low system RAM or pagefile space). "
            "Close heavy background apps, keep Windows pagefile System Managed, and restart ComfyUI."
        )
    if "textencodeqwenimage21" in low or "qwenimage21cache" in low:
        return "Missing required ComfyUI node for Qwen Image 2.1. Update ComfyUI and check Settings -> Environment Check."
    if "cannot execute because a node is missing" in low:
        return "Missing required ComfyUI node — update ComfyUI in Settings -> Engines."
    if "4x-ultrasharp.pth" in low:
        return "4x-UltraSharp.pth not found in ComfyUI/models/upscale_models. Disable UltraSharp upscale or install the model."
    if any(tok in low for tok in ("not in list", "not found", "no such file", "does not exist", "cannot find")):
        for model_file in dict.fromkeys(
            (
                config.comfy_unet(),
                config.comfy_clip(),
                config.comfy_vae(),
                comfy.QWEN_UNET_UC_INT8,
                comfy.QWEN_CLIP,
                comfy.QWEN_VAE,
            )
        ):
            if model_file and model_file.lower() in low:
                return f"Missing model file in ComfyUI ({model_file}). Check Settings -> Environment Check."
    if "not in list" in low:
        m = re.search(r"['\"]([^'\"]+\.(?:safetensors|ckpt|pth|pt|gguf))['\"]", text, re.IGNORECASE)
        name = m.group(1) if m else "required model"
        return f"Missing model file in ComfyUI ({name}). Check Settings -> Environment Check."
    if (
        "10061" in low
        or "connection refused" in low
        or "actively refused" in low
        or "failed to establish a new connection" in low
    ):
        return "ComfyUI is offline or unreachable. Start ComfyUI from Settings or the system tray."
    return f"ComfyUI execution error: {text}" if text else "ComfyUI execution error"


def _norm_lora(val: Any) -> str | None:
    s = str(val or "").strip()
    if not s or s.startswith("("):
        return None
    return s


def _open_oriented(path: str | Path) -> Image.Image:
    """Open an image file and normalize any EXIF orientation tag into pixel space."""
    with Image.open(path) as im:
        im.load()
        return ImageOps.exif_transpose(im).copy()


def validate_mask_dimensions(image_path: str, mask_path: str) -> None:
    """Ensure uploaded mask matches base image pixel dimensions."""
    im = _open_oriented(image_path)
    mk = _open_oriented(mask_path)
    try:
        if im.size != mk.size:
            raise ValueError(
                f"mask_size_mismatch: mask {mk.size[0]}x{mk.size[1]} != image {im.size[0]}x{im.size[1]}"
            )
    finally:
        im.close()
        mk.close()


def count_active_mask_pixels(mask_source: str | Path | Image.Image | bytes) -> int:
    """Count active mask pixels using alpha > MASK_ALPHA_THRESHOLD and max(RGB) > MASK_ALPHA_THRESHOLD."""
    import io

    if isinstance(mask_source, Image.Image):
        rgba = np.array(mask_source.convert("RGBA"))
    elif isinstance(mask_source, (bytes, bytearray)):
        with Image.open(io.BytesIO(mask_source)) as m:
            m.load()
            rgba = np.array(ImageOps.exif_transpose(m).convert("RGBA"))
    else:
        m = _open_oriented(mask_source)
        try:
            rgba = np.array(m.convert("RGBA"))
        finally:
            m.close()

    rgb_max = rgba[..., :3].max(axis=-1)
    active = (rgba[..., 3] > MASK_ALPHA_THRESHOLD) & (rgb_max > MASK_ALPHA_THRESHOLD)
    return int(active.sum())


def mask_to_binary(
    mask_source: str | Path | Image.Image,
    out_path: str | Path,
    *,
    reject_too_small: bool = False,
) -> str | None:
    """Convert an RGBA overlay or B&W PNG mask into a binary 'L' PNG (0/255).

    Active pixel rule: alpha > 8 AND max(R, G, B) > 8 (works identically for both
    opaque B&W masks and red-on-transparent canvas overlays).
    Returns out_path as string, or None if active pixels == 0 (or < MASK_MIN_PIXELS
    when reject_too_small is False). Raises ValueError when reject_too_small=True
    and 0 < active < MASK_MIN_PIXELS.
    """
    if isinstance(mask_source, Image.Image):
        rgba = np.array(mask_source.convert("RGBA"))
    else:
        m = _open_oriented(mask_source)
        try:
            rgba = np.array(m.convert("RGBA"))
        finally:
            m.close()

    rgb_max = rgba[..., :3].max(axis=-1)
    active = (rgba[..., 3] > MASK_ALPHA_THRESHOLD) & (rgb_max > MASK_ALPHA_THRESHOLD)
    active_count = int(active.sum())
    if active_count == 0:
        return None
    if active_count < MASK_MIN_PIXELS:
        if reject_too_small:
            raise ValueError(
                f"Mask is too small ({active_count} px; minimum is {MASK_MIN_PIXELS} px). "
                "Paint a slightly larger area or clear the mask for full-frame edit."
            )
        return None

    binary = (active * 255).astype("uint8")
    out_str = str(out_path)
    Path(out_str).parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(binary, mode="L").save(out_str, format="PNG")
    return out_str


def _resize_binary_mask(mask_l: Image.Image, target_size: tuple[int, int]) -> np.ndarray:
    """Resize a mask to target_size (W, H) preserving thin strokes during downscale."""
    src_u8 = np.asarray(mask_l.convert("L"), dtype=np.uint8)
    sh, sw = src_u8.shape[:2]
    tw, th = int(target_size[0]), int(target_size[1])
    if (sw, sh) == (tw, th):
        return (src_u8 > 127).astype(np.uint8) * 255
    if tw < sw or th < sh:
        resized = cv2.resize(src_u8, (tw, th), interpolation=cv2.INTER_AREA)
        out = (resized > 24).astype(np.uint8) * 255
        if int(src_u8.max()) > 127 and not np.any(out):
            out = (resized > 0).astype(np.uint8) * 255
        return out
    resized = cv2.resize(src_u8, (tw, th), interpolation=cv2.INTER_LINEAR)
    return (resized > 127).astype(np.uint8) * 255


def resolve_inputs(
    image_path: str | None = None,
    mask_path: str | None = None,
    ref2_path: str | None = None,
    ref3_path: str | None = None,
) -> tuple[list[str], str | None]:
    """Rule 1: if canvas image is empty and Ref 2/3 exists, first ref becomes base image."""
    photo = image_path if (image_path and os.path.isfile(image_path)) else None
    refs = [p for p in (ref2_path, ref3_path) if p and os.path.isfile(p)]
    eff_mask = mask_path if (photo and mask_path and os.path.isfile(mask_path)) else None

    if not photo and refs:
        photo = refs[0]
        refs = refs[1:]
        eff_mask = None

    image_paths = ([photo] if photo else []) + refs
    return image_paths, eff_mask


_REF_TOKEN_RE = re.compile(r"(?i)(?<!\w)[#@](?:base|ref([123]))\b")


def expand_ref_tokens(
    text: str,
    *,
    image_path: str | None = None,
    ref2_path: str | None = None,
    ref3_path: str | None = None,
) -> str:
    """Map #base/#ref1/#ref2/#ref3 (and @-aliases) to Image 1/2/3 matching resolve_inputs() slot order."""
    if not text:
        return text
    low = text.lower()
    if "ref" not in low and "base" not in low:
        return text
    present_slots: list[int] = []
    if image_path and os.path.isfile(image_path):
        present_slots.append(1)
    if ref2_path and os.path.isfile(ref2_path):
        present_slots.append(2)
    if ref3_path and os.path.isfile(ref3_path):
        present_slots.append(3)
    slot_to_img = {slot: idx for idx, slot in enumerate(present_slots, start=1)}

    def _repl(match: re.Match[str]) -> str:
        slot = int(match.group(1)) if match.group(1) else 1
        mapped = slot_to_img.get(slot)
        if mapped is None:
            return match.group(0)
        return f"Image {mapped}"

    parts = []
    start = 0
    for left, right in enhancer.inscription_spans(text):
        parts.append(_REF_TOKEN_RE.sub(_repl, text[start:left]))
        parts.append(text[left:right])
        start = right
    parts.append(_REF_TOKEN_RE.sub(_repl, text[start:]))
    return "".join(parts)


def resolve_max_side(resolution: Any, image_paths: list[str] | None = None) -> int:
    """Backwards-compatible helper returning the resolved target dimension for a resolution preset."""
    norm = normalize_resolution(resolution)
    if norm == "original":
        if image_paths and os.path.isfile(image_paths[0]):
            im = _open_oriented(image_paths[0])
            try:
                return max(256, min(2048, int(round(min(max(im.size), 2048) / 32) * 32)))
            finally:
                im.close()
        return 1024
    return int(norm)


def compute_resolution_preview(
    source_size: tuple[int, int] | None,
    resolution: Any = "1024",
) -> dict[str, Any]:
    """Calculate live area-based render preview dimensions for UI display."""
    norm = normalize_resolution(resolution)
    if not source_size or source_size[0] <= 0 or source_size[1] <= 0:
        rw, rh = comfy.fit_dimensions(0, 0, norm)
        mp = round((rw * rh) / 1_000_000, 2)
        return {
            "source_w": 0,
            "source_h": 0,
            "render_w": rw,
            "render_h": rh,
            "megapixels": mp,
            "text": f"Source: — → Qwen render: {rw} × {rh} px ({mp:.2f} MP, t2i)",
        }

    sw, sh = int(source_size[0]), int(source_size[1])
    rw, rh = comfy.fit_dimensions(sw, sh, norm)
    mp = round((rw * rh) / 1_000_000, 2)
    return {
        "source_w": sw,
        "source_h": sh,
        "render_w": rw,
        "render_h": rh,
        "megapixels": mp,
        "text": f"Source: {sw} × {sh} px → Qwen render: {rw} × {rh} px ({mp:.2f} MP)",
    }


def prepare_masked_qwen_crop(
    image_path: str,
    mask_path: str,
    resolution: Any = "1024",
    upscale: bool = False,
    work_dir: str | Path | None = None,
    feathering: float = 2.0,
    *,
    max_side: int | None = None,
) -> dict[str, Any] | None:
    """Prepare a local crop around the mask bbox and persist work_image for crash-safe stitching.

    Pixels outside the masked area never pass through the diffusion model: after local
    generation, the crop is pasted back onto work_image via apply_crop_stitch().
    """
    eff_res = max_side if max_side is not None else resolution
    src = _open_oriented(image_path)
    try:
        src_full = src.convert("RGB")
    finally:
        src.close()

    m = _open_oriented(mask_path)
    try:
        src_mask_full = m.convert("L")
    finally:
        m.close()
    if src_mask_full.size != src_full.size:
        src_mask_full = src_mask_full.resize(src_full.size, Image.Resampling.NEAREST)

    if upscale:
        work_size = src_full.size
    else:
        fit_sz = comfy.fit_size(image_path, resolution=eff_res)
        work_size = _preserve_orig_aspect_size(src_full.size, fit_sz)

    work_img = src_full.resize(work_size, Image.Resampling.LANCZOS) if src_full.size != work_size else src_full
    if src_mask_full.size != work_size:
        work_mask = Image.fromarray(_resize_binary_mask(src_mask_full, work_size), mode="L")
    else:
        work_mask = src_mask_full

    bbox = work_mask.getbbox()
    if not bbox:
        return None

    width, height = work_size
    margin = max(64, round(max(width, height) * 0.18))
    left, top, right, bottom = bbox
    x0 = max(0, ((left - margin) // 32) * 32)
    y0 = max(0, ((top - margin) // 32) * 32)
    x1 = min(width, ((right + margin + 31) // 32) * 32)
    y1 = min(height, ((bottom + margin + 31) // 32) * 32)

    min_crop = min(256, width, height)
    for axis in (0, 1):
        lo, hi, limit = (x0, x1, width) if axis == 0 else (y0, y1, height)
        b_lo, b_hi = (left, right) if axis == 0 else (top, bottom)
        if hi - lo < min_crop:
            center = (lo + hi) // 2
            lo = max(0, ((center - min_crop // 2) // 32) * 32)
            hi = min(limit, max(hi, ((lo + min_crop + 31) // 32) * 32))
            if hi == limit and hi - lo < min_crop:
                lo = max(0, hi - min_crop)
            lo = min(lo, b_lo)
            hi = max(hi, b_hi)
            if axis == 0:
                x0, x1 = lo, hi
            else:
                y0, y1 = lo, hi

    for axis in (0, 1):
        lo, hi, limit = (x0, x1, width) if axis == 0 else (y0, y1, height)
        b_lo, b_hi = (left, right) if axis == 0 else (top, bottom)
        span = hi - lo
        if limit >= 256 and span >= 256 and (span % 32) != 0:
            target_span = ((span + 31) // 32) * 32
            if target_span <= limit:
                if lo + target_span <= limit and (lo + target_span) >= b_hi and lo <= b_lo:
                    hi = lo + target_span
                elif hi - target_span >= 0 and (hi - target_span) <= b_lo and hi >= b_hi:
                    lo = hi - target_span
                else:
                    cand_lo = max(0, min(b_lo, limit - target_span))
                    cand_hi = cand_lo + target_span
                    if cand_hi >= b_hi:
                        lo, hi = cand_lo, cand_hi
            else:
                shrunk = (limit // 32) * 32
                if shrunk >= (b_hi - b_lo):
                    cand_lo = max(0, min(b_lo, limit - shrunk))
                    cand_hi = cand_lo + shrunk
                    if cand_hi >= b_hi:
                        lo, hi = cand_lo, cand_hi
            if axis == 0:
                x0, x1 = lo, hi
            else:
                y0, y1 = lo, hi

    # Auto-bypass local crop when the crop box already covers >70% of the frame:
    # avoids slicing thin 16px border strips for negligible detail gain.
    crop_area_frac = ((x1 - x0) * (y1 - y0)) / float(max(1, width * height))
    if crop_area_frac > 0.70:
        return None

    out_dir = Path(work_dir) if work_dir else Path(tempfile.gettempdir())
    out_dir.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex[:10]
    crop_path = str(out_dir / f"crop_{token}.png")
    crop_mask_path = str(out_dir / f"crop_mask_{token}.png")
    work_image_path = str(out_dir / f"work_image_{token}.png")

    if src_full.size != work_size:
        sx = src_full.width / float(width)
        sy = src_full.height / float(height)
        ox0 = max(0, min(src_full.width - 1, int(round(x0 * sx))))
        oy0 = max(0, min(src_full.height - 1, int(round(y0 * sy))))
        ox1 = max(ox0 + 1, min(src_full.width, int(round(x1 * sx))))
        oy1 = max(oy0 + 1, min(src_full.height, int(round(y1 * sy))))
        src_full.crop((ox0, oy0, ox1, oy1)).save(crop_path, "PNG")
        src_mask_full.crop((ox0, oy0, ox1, oy1)).save(crop_mask_path, "PNG")
    else:
        work_img.crop((x0, y0, x1, y1)).save(crop_path, "PNG")
        work_mask.crop((x0, y0, x1, y1)).save(crop_mask_path, "PNG")
    work_img.save(work_image_path, "PNG")

    return {
        "crop_path": crop_path,
        "crop_mask_path": crop_mask_path,
        "crop_box": [int(x0), int(y0), int(x1), int(y1)],
        "work_image_path": work_image_path,
        "feathering": float(feathering),
    }


def _align_rendered_to_original(orig_rgb: np.ndarray, rend_rgb: np.ndarray, bin_mask_u8: np.ndarray) -> np.ndarray:
    """Recover global (dx, dy) and micro-scale diffusion drift using unmasked background pixels."""
    return alignment.align_rendered_to_original_masked(orig_rgb, rend_rgb, bin_mask_u8)


def _match_boundary_tone_lab(orig_rgb: np.ndarray, rend_rgb: np.ndarray, bin_mask_u8: np.ndarray) -> np.ndarray:
    """Match exposure and skin/background color drift with IQR and inside-deltaE guards."""
    return image_postproc.match_boundary_tone_lab(
        orig_rgb,
        rend_rgb,
        bin_mask_u8,
        max_laplacian_pixels=_MAX_LAPLACIAN_PIXELS,
    )


def _laplacian_pyramid_blend(
    orig_f: np.ndarray,
    rend_f: np.ndarray,
    alpha_f: np.ndarray,
    levels: int = 3,
) -> np.ndarray:
    """Multi-band Laplacian pyramid blend for smooth lighting transitions and crisp edges."""
    gp_o = [orig_f]
    gp_r = [rend_f]
    gp_a = [alpha_f]
    for _ in range(levels):
        gp_o.append(cv2.pyrDown(gp_o[-1]))
        gp_r.append(cv2.pyrDown(gp_r[-1]))
        gp_a.append(cv2.pyrDown(gp_a[-1]))

    lp_o: list[np.ndarray] = []
    lp_r: list[np.ndarray] = []
    for i in range(levels):
        th, tw = gp_o[i].shape[:2]
        lp_o.append(gp_o[i] - cv2.pyrUp(gp_o[i + 1], dstsize=(tw, th)))
        lp_r.append(gp_r[i] - cv2.pyrUp(gp_r[i + 1], dstsize=(tw, th)))
    lp_o.append(gp_o[levels])
    lp_r.append(gp_r[levels])

    blended_pyr: list[np.ndarray] = []
    for i in range(levels + 1):
        a = gp_a[i][..., None]
        blended_pyr.append(lp_r[i] * a + lp_o[i] * (1.0 - a))

    out = blended_pyr[levels]
    for i in range(levels - 1, -1, -1):
        th, tw = blended_pyr[i].shape[:2]
        out = cv2.pyrUp(out, dstsize=(tw, th)) + blended_pyr[i]
    return np.clip(out, 0.0, 255.0).astype(np.uint8)


def _composite_masked_seamless(
    orig_img: Image.Image,
    rend_img: Image.Image,
    mask_l: Image.Image,
    feathering: float = 2.0,
    *,
    ref_max_side: int | None = None,
) -> Image.Image:
    """Align rendered image to original (single-pass), match boundary tone, and blend seamlessly."""
    orig_rgb_im = orig_img.convert("RGB")
    w, h = orig_rgb_im.size
    rend_rgb_im = rend_img.convert("RGB")

    orig_rgb = np.asarray(orig_rgb_im, dtype=np.uint8)
    rend_rgb = np.asarray(rend_rgb_im, dtype=np.uint8)
    bin_mask_u8 = _resize_binary_mask(mask_l, (w, h))

    # Pass native render directly so alignment + resize occur in one INTER_LANCZOS4 pass
    rend_rgb = _align_rendered_to_original(orig_rgb, rend_rgb, bin_mask_u8)
    rend_rgb = _match_boundary_tone_lab(orig_rgb, rend_rgb, bin_mask_u8)

    try:
        pct = max(1.0, min(6.0, float(feathering)))
    except (TypeError, ValueError):
        pct = 2.0
    eff_max_side = max(int(ref_max_side or max(w, h)), 1)
    blur_r = max(2, min(28, round(eff_max_side * pct / 300)))
    # Tight masks (<= 2.0%, e.g. SAM 2.1): skip outward dilation to prevent background halo.
    # Wider soft feathering (> 2.0%, e.g. freehand brush): apply gentle progressive expansion.
    if pct <= 2.0 + 1e-6:
        expanded = bin_mask_u8
        sigma = max(1.0, blur_r * 0.5)
    else:
        expand_px = max(1, min(8, round((pct - 2.0) * blur_r * 0.15)))
        k_exp = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (expand_px * 2 + 1, expand_px * 2 + 1))
        expanded = cv2.dilate(bin_mask_u8, k_exp)
        sigma = max(1.5, blur_r * 0.6)

    # Cap feather sigma by local mask thickness (per connected component so a tiny spot
    # alongside a large object still keeps an opaque center)
    dist_mask = cv2.distanceTransform((expanded > 127).astype(np.uint8), cv2.DIST_L2, 5)
    num_c, labels_c = cv2.connectedComponents((expanded > 127).astype(np.uint8), connectivity=8)
    if num_c > 2:
        comp_hws: list[float] = []
        for c_idx in range(1, num_c):
            comp_sel = labels_c == c_idx
            comp_hws.append(float(dist_mask[comp_sel].max()) if np.any(comp_sel) else 0.0)
        if all(hw * 0.35 >= sigma for hw in comp_hws):
            max_half_w = max(comp_hws)
            eff_sigma = sigma
            soft_u8 = cv2.GaussianBlur(expanded, (0, 0), sigmaX=eff_sigma, sigmaY=eff_sigma)
        else:
            soft_u8 = np.zeros_like(expanded)
            for c_idx, hw in enumerate(comp_hws, start=1):
                comp_sigma = min(sigma, max(0.8, hw * 0.35)) if hw > 0.0 else sigma
                comp_bin = ((labels_c == c_idx).astype(np.uint8)) * 255
                comp_blur = cv2.GaussianBlur(comp_bin, (0, 0), sigmaX=comp_sigma, sigmaY=comp_sigma)
                np.maximum(soft_u8, comp_blur, out=soft_u8)
            max_half_w = min(comp_hws)
            eff_sigma = min(sigma, max(0.8, max_half_w * 0.35)) if max_half_w > 0.0 else sigma
    else:
        max_half_w = float(dist_mask.max()) if dist_mask.size else 0.0
        eff_sigma = min(sigma, max(0.8, max_half_w * 0.35)) if max_half_w > 0.0 else sigma
        soft_u8 = cv2.GaussianBlur(expanded, (0, 0), sigmaX=eff_sigma, sigmaY=eff_sigma)

    if (w * h) > _MAX_LAPLACIAN_PIXELS:
        return Image.composite(
            Image.fromarray(rend_rgb, mode="RGB"),
            Image.fromarray(orig_rgb, mode="RGB"),
            Image.fromarray(soft_u8, mode="L"),
        )

    alpha_f = soft_u8.astype(np.float32) / 255.0
    if min(w, h) >= 64 and eff_sigma >= 2.5 and max_half_w >= 16.0:
        levels = 3
    elif min(w, h) >= 32 and eff_sigma >= 1.5 and max_half_w >= 8.0:
        levels = 2
    elif min(w, h) >= 16 and eff_sigma >= 1.2 and max_half_w >= 5.0:
        levels = 1
    else:
        levels = 0

    if levels > 0:
        orig_f = orig_rgb.astype(np.float32)
        lap_u8 = _laplacian_pyramid_blend(
            orig_f,
            rend_rgb.astype(np.float32),
            alpha_f,
            levels=levels,
        )
        # Smooth C1 outer transition envelope removes hard pyramid cutoff cliff
        band_px = float(max(4, 1 << (levels + 1)))
        dist_out = cv2.distanceTransform((alpha_f <= 0.02).astype(np.uint8), cv2.DIST_L2, 5)
        t_out = np.clip(1.0 - dist_out / band_px, 0.0, 1.0)
        outer_w = (t_out * t_out * (3.0 - 2.0 * t_out)).astype(np.float32)
        out_f = lap_u8.astype(np.float32) * outer_w[..., None] + orig_f * (1.0 - outer_w[..., None])
        out_u8 = np.clip(out_f, 0.0, 255.0).round().astype(np.uint8)
    else:
        a3 = alpha_f[..., None]
        out_u8 = np.clip(
            rend_rgb.astype(np.float32) * a3 + orig_rgb.astype(np.float32) * (1.0 - a3),
            0.0,
            255.0,
        ).astype(np.uint8)

    return Image.fromarray(out_u8, mode="RGB")


def apply_crop_stitch(
    rendered_path: str,
    crop_ctx: dict[str, Any],
    out_dir: str | Path | None = None,
) -> str:
    """Composite the rendered masked crop back into work_image using single-pass alignment, LAB tone match, and soft blend."""
    crop_box = tuple(int(v) for v in crop_ctx["crop_box"])
    wip = crop_ctx.get("work_image_path")
    if not wip or not os.path.isfile(wip):
        raise RuntimeError("Crop stitch failed: staged work_image is missing")
    cmp_mask_path = crop_ctx.get("crop_mask_path")
    if not cmp_mask_path or not os.path.isfile(cmp_mask_path):
        raise RuntimeError("Crop stitch failed: staged crop_mask is missing")

    base_im = _open_oriented(wip)
    try:
        work_image = base_im.convert("RGB").copy()
    finally:
        base_im.close()

    x0, y0, x1, y1 = crop_box
    rendered_src = _open_oriented(rendered_path)
    try:
        rendered = rendered_src.convert("RGB")
        cm = _open_oriented(cmp_mask_path)
        try:
            orig_crop = work_image.crop((x0, y0, x1, y1))
            blended = _composite_masked_seamless(
                orig_crop,
                rendered,
                cm,
                feathering=crop_ctx.get("feathering", 4.0),
                ref_max_side=max(work_image.size),
            )
        finally:
            cm.close()
        work_image.paste(blended, (x0, y0))
    finally:
        rendered_src.close()

    target_dir = Path(out_dir) if out_dir else Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)
    stitched = str(target_dir / f"qwen_stitched_{uuid.uuid4().hex[:10]}.png")
    work_image.save(stitched, "PNG")
    return stitched


def _fallback_crop_paste(
    rendered_path: str,
    crop_ctx: dict[str, Any],
    out_dir: str | Path | None = None,
) -> str:
    """Lightweight fallback: paste rendered crop onto work_image preserving mask and full geometry."""
    crop_box = tuple(int(v) for v in crop_ctx["crop_box"])
    wip = crop_ctx.get("work_image_path")
    if not wip or not os.path.isfile(wip):
        raise RuntimeError("Fallback crop paste failed: staged work_image is missing")
    crop_mask_path = crop_ctx.get("crop_mask_path")
    if not crop_mask_path or not os.path.isfile(crop_mask_path):
        raise RuntimeError("Fallback crop paste failed: staged crop_mask is missing")

    x0, y0, x1, y1 = crop_box
    target_size = (x1 - x0, y1 - y0)
    base_im = _open_oriented(wip)
    try:
        work_image = base_im.convert("RGB").copy()
    finally:
        base_im.close()
    rendered_src = _open_oriented(rendered_path)
    try:
        rendered = rendered_src.convert("RGB")
        if rendered.size != target_size:
            rendered = rendered.resize(target_size, Image.Resampling.LANCZOS)
        mask_src = _open_oriented(crop_mask_path)
        try:
            mask_u8 = _resize_binary_mask(mask_src, target_size)
            mask_im = Image.fromarray(mask_u8, mode="L").filter(ImageFilter.GaussianBlur(radius=2))
            work_image.paste(rendered, (x0, y0), mask_im)
        finally:
            mask_src.close()
    finally:
        rendered_src.close()
    target_dir = Path(out_dir) if out_dir else Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)
    stitched = str(target_dir / f"qwen_stitched_{uuid.uuid4().hex[:10]}.png")
    work_image.save(stitched, "PNG")
    return stitched


def _preserve_orig_aspect_size(orig_size: tuple[int, int], rend_size: tuple[int, int]) -> tuple[int, int]:
    return alignment.preserve_orig_aspect_size(orig_size, rend_size)


def _max_corner_displacement(warp: np.ndarray, w: int, h: int) -> float:
    return alignment.max_corner_displacement(warp, w, h)


def _align_fullframe_sift_fallback(orig_rgb: np.ndarray, rend_rgb: np.ndarray) -> tuple[np.ndarray, bool]:
    return alignment.align_fullframe_sift_fallback(orig_rgb, rend_rgb)


def _gradient_magnitude_f32(gray_u8: np.ndarray) -> np.ndarray:
    return alignment.gradient_magnitude_f32(gray_u8)


def _structural_inlier_mask(ga: np.ndarray, gb_shifted: np.ndarray) -> np.ndarray | None:
    return alignment.structural_inlier_mask(ga, gb_shifted)


def _pearson_corr_masked(ga: np.ndarray, gb_warped: np.ndarray, mask: np.ndarray | None) -> float:
    return alignment.pearson_corr_masked(ga, gb_warped, mask)


def _estimate_gradient_warp(
    orig_rgb: np.ndarray,
    rend_rgb: np.ndarray,
) -> tuple[np.ndarray | None, float, np.ndarray | None, np.ndarray | None, np.ndarray | None, float, float]:
    return alignment.estimate_gradient_warp(orig_rgb, rend_rgb)


def _align_fullframe_to_original(orig_rgb: np.ndarray, rend_rgb: np.ndarray) -> tuple[np.ndarray, bool]:
    return alignment.align_fullframe_to_original(orig_rgb, rend_rgb)


def apply_fullframe_align(
    rendered_path: str,
    orig_path: str,
    *,
    preserve_aspect: bool = True,
    target_size: tuple[int, int] | None = None,
    out_dir: str | Path | None = None,
) -> str:
    return alignment.apply_fullframe_align(
        rendered_path,
        orig_path,
        preserve_aspect=preserve_aspect,
        target_size=target_size,
        out_dir=out_dir,
    )


def _fallback_masked_composite(
    rendered_path: str,
    composite_ctx: dict[str, Any],
    out_dir: str | Path | None = None,
) -> str:
    """Lightweight PIL-only masked composite fallback (low RAM, preserves mask and geometry)."""
    orig_path = composite_ctx.get("orig_path")
    mask_path = composite_ctx.get("mask_path")
    if not orig_path or not mask_path or not os.path.isfile(orig_path) or not os.path.isfile(mask_path):
        raise RuntimeError("Fallback masked composite failed: original image or mask is missing")

    orig_im = _open_oriented(orig_path)
    rend_im = _open_oriented(rendered_path)
    mask_im = _open_oriented(mask_path)
    try:
        orig_rgb = orig_im.convert("RGB")
        rend_rgb = rend_im.convert("RGB")
        if not composite_ctx.get("up_size") and orig_rgb.size != rend_rgb.size:
            target_size = _preserve_orig_aspect_size(orig_rgb.size, rend_rgb.size)
            if orig_rgb.size != target_size:
                orig_rgb = orig_rgb.resize(target_size, Image.Resampling.LANCZOS)
        w, h = orig_rgb.size
        if rend_rgb.size != (w, h):
            rend_rgb = rend_rgb.resize((w, h), Image.Resampling.LANCZOS)
        mask_u8 = _resize_binary_mask(mask_im, (w, h))
        soft_mask = Image.fromarray(mask_u8, mode="L").filter(ImageFilter.GaussianBlur(radius=2))
        blended = Image.composite(rend_rgb, orig_rgb, soft_mask)
    finally:
        orig_im.close()
        rend_im.close()
        mask_im.close()

    target_dir = Path(out_dir) if out_dir else Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)
    out_p = str(target_dir / f"qwen_masked_fb_{uuid.uuid4().hex[:10]}.png")
    blended.save(out_p, "PNG")
    return out_p


def apply_masked_composite(
    rendered_path: str,
    composite_ctx: dict[str, Any],
    out_dir: str | Path | None = None,
) -> str:
    """Composite a full-frame masked render onto the original image with single-pass alignment and tone matching."""
    orig_path = composite_ctx.get("orig_path")
    mask_path = composite_ctx.get("mask_path")
    if not orig_path or not mask_path or not os.path.isfile(orig_path) or not os.path.isfile(mask_path):
        raise RuntimeError("Masked composite failed: original image or mask is missing")

    orig_im = _open_oriented(orig_path)
    rend_im = _open_oriented(rendered_path)
    mask_im = _open_oriented(mask_path)
    try:
        orig_rgb = orig_im.convert("RGB")
        rend_rgb = rend_im.convert("RGB")
        mask_l = mask_im.convert("L")
        if not composite_ctx.get("up_size") and orig_rgb.size != rend_rgb.size:
            target_size = _preserve_orig_aspect_size(orig_rgb.size, rend_rgb.size)
            if orig_rgb.size != target_size:
                orig_rgb = orig_rgb.resize(target_size, Image.Resampling.LANCZOS)
        w, h = orig_rgb.size
        if mask_l.size != (w, h):
            mask_l = Image.fromarray(_resize_binary_mask(mask_l, (w, h)), mode="L")
        feathering = composite_ctx.get("feathering", 4.0)
        blended: Image.Image | None = None
        if w * h > 4_000_000:
            bbox = mask_l.point(lambda v: 255 if v > 127 else 0).getbbox()
            if bbox:
                left, top, right, bottom = bbox
                margin = max(128, round(max(w, h) * 0.08))
                x0, y0 = max(0, left - margin), max(0, top - margin)
                x1, y1 = min(w, right + margin), min(h, bottom + margin)
                if (x1 - x0) * (y1 - y0) < int(w * h * 0.85):
                    if rend_rgb.size == (w, h):
                        rend_crop = rend_rgb.crop((x0, y0, x1, y1))
                    else:
                        sx = rend_rgb.width / float(w)
                        sy = rend_rgb.height / float(h)
                        rend_crop = rend_rgb.resize(
                            (x1 - x0, y1 - y0),
                            Image.Resampling.LANCZOS,
                            box=(x0 * sx, y0 * sy, x1 * sx, y1 * sy),
                        )
                    blended_crop = _composite_masked_seamless(
                        orig_rgb.crop((x0, y0, x1, y1)),
                        rend_crop,
                        mask_l.crop((x0, y0, x1, y1)),
                        feathering=feathering,
                        ref_max_side=max(w, h),
                    )
                    blended = orig_rgb.copy()
                    blended.paste(blended_crop, (x0, y0))
        if blended is None:
            blended = _composite_masked_seamless(
                orig_rgb,
                rend_rgb,
                mask_l,
                feathering=feathering,
            )
    finally:
        orig_im.close()
        rend_im.close()
        mask_im.close()

    target_dir = Path(out_dir) if out_dir else Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)
    out_path = str(target_dir / f"qwen_comp_{uuid.uuid4().hex[:10]}.png")
    blended.save(out_path, "PNG")
    return out_path


def _has_active_breast_slider(s_defs: list[dict[str, Any]], slider_vals: Any) -> bool:
    """Return True if any non-default active slider controls breast/chest/bust size."""
    for sl, v in sliders_mod.active_sliders(s_defs, slider_vals):
        steps = sl.get("steps") or {}
        step_txt = str(steps.get(sliders_mod._key(v), "") or "")
        hay = " ".join(
            str(x or "")
            for x in (sl.get("label"), sl.get("cat"), sl.get("tip"), step_txt)
        )
        if re.search(r"(?:breast|chest|bust|груд|бюст)", hay, re.I):
            return True
    return False


def enhance_edit_prompt(
    prompt: str = "",
    final_prompt: str = "",
    image_path: str | None = None,
    mask_path: str | None = None,
    ref2_path: str | None = None,
    ref3_path: str | None = None,
    keep_style: bool = False,
    pill_ids: list[str] | None = None,
    slider_vals: dict[str, Any] | list[Any] | None = None,
    work_dir: str | Path | None = None,
    enhancer_mode: str = "balanced",
    cancel_event: threading.Event | None = None,
    meta_out: dict[str, str] | None = None,
    model: str | None = None,
) -> str:
    """Rule 2: Enhance Final Prompt (if non-empty) else Prompt, passing mask, then append pills & sliders."""
    eff_model = (model or "").strip() or config.comfy_unet()
    fam = models_manager.resolve_model_family(eff_model)
    is_t2i_only = "edit" not in (fam.get("roles") or [])
    if is_t2i_only:
        image_paths: list[str] = []
        eff_mask: str | None = None
    else:
        image_paths, eff_mask = resolve_inputs(image_path, mask_path, ref2_path, ref3_path)

    bin_mask: str | None = None
    tmp_mask: str | None = None
    if eff_mask and image_paths:
        validate_mask_dimensions(image_paths[0], eff_mask)
        target_dir = Path(work_dir) if work_dir else Path(tempfile.gettempdir())
        tmp_mask = str(target_dir / f"enhance_mask_{uuid.uuid4().hex[:8]}.png")
        bin_mask = mask_to_binary(eff_mask, tmp_mask)

    p_defs = pills_mod.load()
    s_defs = sliders_mod.load()
    clean_pill_ids = [pid for pid in (pill_ids or []) if isinstance(pid, str)]
    active_pill_texts = pills_mod.active_texts(p_defs, clean_pill_ids)

    try:
        src_text = (final_prompt or "").strip() or (prompt or "").strip()
        src_text = expand_ref_tokens(
            src_text,
            image_path=None if is_t2i_only else image_path,
            ref2_path=None if is_t2i_only else ref2_path,
            ref3_path=None if is_t2i_only else ref3_path,
        )
        if src_text:
            enh_kwargs: dict[str, Any] = {
                "image_path": image_paths or None,
                "keep_style": bool(keep_style),
                "mask_path": bin_mask,
                "mode": enhancer_mode,
                "infer_breast_size": not _has_active_breast_slider(s_defs, slider_vals or {}),
                "family": str(fam.get("id") or "qwen21"),
            }
            if cancel_event is not None:
                enh_kwargs["cancel_event"] = cancel_event
            if meta_out is not None:
                enh_kwargs["meta_out"] = meta_out
            enhanced = enhancer.enhance_prompt(src_text, **enh_kwargs)
        else:
            enhanced = ""
    finally:
        if tmp_mask and os.path.isfile(tmp_mask):
            try:
                os.remove(tmp_mask)
            except OSError:
                pass

    if meta_out is not None:
        meta_out["base_prompt"] = enhanced
    return enhancer.assemble_prompt(
        enhanced,
        active_pill_texts,
        s_defs,
        slider_vals or {},
        has_image=bool(image_paths),
    )


def _run_deferred_ultrasharp_stage(
    cleaned_native_path: str,
    target_size: tuple[int, int],
    upscaler_name: str,
    *,
    timeout_s: float = 120.0,
) -> str:
    """Run UltraSharp in a minimal Stage-2 ComfyUI graph on a post-Nyquist cleaned image."""
    if config.vram_profile() == "4gb":
        comfy.free_vram_if_low_headroom(min_free_gb=1.2)
    up_name = comfy.upload_image(cleaned_native_path, timeout=20.0)
    wf = comfy.build_ultrasharp_workflow(
        up_name,
        int(target_size[0]),
        int(target_size[1]),
        upscaler_name=upscaler_name,
    )
    res = comfy.submit_prompt(wf, timeout=20.0)
    pid = str(res.get("prompt_id") or "")
    if not pid:
        raise RuntimeError(f"ComfyUI did not return prompt_id for UltraSharp stage: {res}")
    deadline = time.monotonic() + float(timeout_s)
    while time.monotonic() < deadline:
        hist = comfy.get_history(pid, timeout=15.0)
        entry = hist.get(pid) if isinstance(hist, dict) else None
        if isinstance(entry, dict):
            st = entry.get("status") or {}
            if st.get("status_str") == "error":
                raise RuntimeError(f"UltraSharp stage failed: {format_comfy_error(st)}")
            if (entry.get("outputs") or {}).get("23"):
                out_p = comfy.grab_image(entry, "23", timeout=30.0)
                if out_p:
                    return out_p
                raise RuntimeError("UltraSharp stage returned no image for node 23")
            if st.get("completed") is True or st.get("status_str") == "success":
                raise RuntimeError("UltraSharp stage completed without output image")
        time.sleep(0.4)
    raise TimeoutError(f"UltraSharp stage timed out after {timeout_s:.0f}s")


def prepare_and_submit(
    job_spec: dict[str, Any],
    client_id: str | None = None,
    on_phase: Callable[[str], None] | None = None,
    should_abort: Callable[[], bool] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Prepare images/mask/crop/prompt, upload to ComfyUI, submit workflow, return JSON-serializable ctx."""
    def _check_abort() -> None:
        if should_abort and should_abort():
            raise JobInterruptedError("Generation stopped before submission")

    _check_abort()

    params = dict(job_spec.get("params") or {})
    staging_dir = job_spec.get("staging_dir")
    files = dict(job_spec.get("files") or {})

    raw_model = str(params.get("model") or "").strip()
    if raw_model and raw_model.lower() != "uc_int8":
        try:
            effective_unet = config._validate_comfy_model_file(raw_model, "model")
        except ValueError:
            effective_unet = config.comfy_unet()
    else:
        effective_unet = config.comfy_unet()
        if raw_model.lower() == "uc_int8" and models_manager.resolve_model_family(effective_unet).get("id") != "qwen21":
            u_files, _ = models_manager.scan_slot_files("unet")
            qwen_unet = next(
                (
                    f["name"]
                    for f in u_files
                    if int(f.get("size_bytes") or 0) > 0
                    and models_manager.resolve_model_family(f["name"]).get("id") == "qwen21"
                ),
                None,
            )
            if qwen_unet:
                effective_unet = str(qwen_unet)
    model = effective_unet
    if str(effective_unet).strip().lower().endswith(".gguf"):
        raise ValueError(
            f"Unsupported GGUF diffusion model '{effective_unet}': "
            "NoFrame Studio currently loads .safetensors/.ckpt checkpoints via UNETLoader."
        )

    comp = models_manager.resolve_family_components(effective_unet)
    fam = comp["family"]
    family_id = str(fam.get("id") or "qwen21")
    is_t2i_only = "edit" not in (fam.get("roles") or [])
    if family_id != "qwen21" and not comp["ready"]:
        online_clips: list[str] | None = None
        online_vaes: list[str] | None = None
        try:
            c_url = config.comfy_url()
            clip_info = comfy.get_object_info("CLIPLoader", base_url=c_url, timeout=2.0)
            if clip_info is not None:
                online_clips = comfy.extract_loader_choices(clip_info, "CLIPLoader", "clip_name")
            vae_info = comfy.get_object_info("VAELoader", base_url=c_url, timeout=2.0)
            if vae_info is not None:
                online_vaes = comfy.extract_loader_choices(vae_info, "VAELoader", "vae_name")
        except Exception:
            pass
        if online_clips is not None or online_vaes is not None:
            comp = models_manager.resolve_family_components(
                effective_unet,
                online_clips=online_clips,
                online_vaes=online_vaes,
            )
            fam = comp["family"]
            family_id = str(fam.get("id") or "qwen21")
            is_t2i_only = "edit" not in (fam.get("roles") or [])
    if family_id != "qwen21" and not comp["ready"]:
        missing_names = ", ".join(m["filename"] for m in (comp.get("missing_components") or []))
        raise RuntimeError(
            f"{fam.get('name', family_id)} is missing required model component(s): {missing_names}. "
            "Download them in Settings -> Models -> Catalog."
        )

    if is_t2i_only:
        image_paths: list[str] = []
        raw_mask_path: str | None = None
        original_ref_path: str | None = None
        orig_ref_files: list[str | None] = []
        mask_path: str | None = None
        orig_mask_path: str | None = None
    else:
        image_paths, raw_mask_path = resolve_inputs(
            image_path=files.get("image"),
            mask_path=files.get("mask"),
            ref2_path=files.get("ref2"),
            ref3_path=files.get("ref3"),
        )

        original_ref_path = image_paths[0] if image_paths else None
        orig_ref_files = list(image_paths[1:])
        if original_ref_path == files.get("image") and orig_ref_files and orig_ref_files[0] != files.get("ref2"):
            orig_ref_files.insert(0, None)

        # Binarize mask (validating matching size if base image exists)
        mask_path = None
        if raw_mask_path and image_paths:
            validate_mask_dimensions(image_paths[0], raw_mask_path)
            bin_target = (
                os.path.join(staging_dir, "mask_binary.png")
                if staging_dir
                else os.path.join(tempfile.gettempdir(), f"qwen_mask_{uuid.uuid4().hex[:8]}.png")
            )
            mask_path = mask_to_binary(raw_mask_path, bin_target, reject_too_small=True)

        orig_mask_path = mask_path

    # Numeric params
    seed = _safe_int(params.get("seed", -1), -1)
    if seed < 0:
        seed = random.randint(0, 2**32 - 1)

    fam_defaults = fam.get("defaults") or {}
    def_steps = _safe_int(fam_defaults.get("steps", 25), 25, 1, 100)
    def_denoise = _safe_float(fam_defaults.get("denoise", 1.0), 1.0, 0.05, 1.0)
    steps = _safe_int(params.get("steps", def_steps), def_steps, 1, 100)
    denoise = _safe_float(params.get("denoise", def_denoise), def_denoise, 0.05, 1.0)
    lora_strength = _safe_float(params.get("lora_strength", 1.0), 1.0, 0.0, 2.0)
    feathering = _safe_float(params.get("feathering", 2.0), 2.0, 1.0, 6.0)
    cfg_scale = round(_safe_float(params.get("cfg", 1.0), 1.0, 1.0, 5.0), 2)

    upscale_flag = False if is_t2i_only else _safe_bool(params.get("upscale"), False)
    upscale_method = str(params.get("upscale_method") or "lanczos").strip().lower()
    if upscale_method not in ("lanczos", "ultrasharp"):
        upscale_method = "lanczos"

    lora_name = _norm_lora(params.get("lora"))
    if lora_name:
        c_dir = config.comfy_dir()
        if c_dir:
            norm_rel = str(lora_name).replace("\\", "/")
            lora_disk_path = os.path.join(c_dir, "models", "loras", *norm_rel.split("/"))
            if os.path.isfile(lora_disk_path):
                l_compat = models_manager.detect_lora_compatibility(lora_disk_path)
                l_fam = str(l_compat.get("family") or "")
                if l_compat.get("compatible") is False or (l_fam and l_fam != "unknown" and l_fam != family_id):
                    raise ValueError(
                        f"Incompatible LoRA '{lora_name}' ({l_compat.get('family_name') or l_fam}) "
                        f"for {fam.get('name', family_id)}. Clear or change the LoRA before generating."
                    )
    auto_enhance = _safe_bool(params.get("auto_enhance"), True)
    enhancer_mode = enhancer.normalize_enhancer_mode(params.get("enhancer_mode", "balanced"))
    use_mask_crop = False if is_t2i_only else _safe_bool(params.get("mask_crop"), False)
    res_preset = normalize_resolution(params.get("resolution", "1024"))
    aspect_ratio = aspect_mod.normalize_aspect_ratio(params.get("aspect_ratio", "1:1"))
    custom_width = aspect_mod.normalize_custom_side(params.get("custom_width"), 1024)
    custom_height = aspect_mod.normalize_custom_side(params.get("custom_height"), 1024)

    # Local masked crop (stores work_image inside staging_dir for restart safety)
    crop_ctx: dict[str, Any] | None = None
    work_paths = list(image_paths)
    work_mask_path = mask_path
    if mask_path and image_paths and use_mask_crop:
        crop_ctx = prepare_masked_qwen_crop(
            image_paths[0],
            mask_path,
            resolution=res_preset,
            upscale=upscale_flag,
            work_dir=staging_dir,
            feathering=feathering,
        )
        if crop_ctx:
            work_mask_path = crop_ctx["crop_mask_path"]
            work_paths = [crop_ctx["crop_path"]] + image_paths[1:]

    # Target render size + per-ref sizes + optional isotropic /32 pad plan + upscale size
    up_size: tuple[int, int] | None = None
    up_size_wf: tuple[int, int] | None = None
    ref_sizes: list[tuple[int, int]] | None = None
    pad_plan: dict[str, int] | None = None
    upload_paths = list(work_paths)
    tmp_padded_path: str | None = None
    if work_paths:
        width, height = comfy.fit_size(work_paths[0], resolution=res_preset)
        crop_boosted = False
        if crop_ctx and width * height < 512 * 512:
            boost = min(2.0, math.sqrt((512.0 * 512.0) / max(1, width * height)), 768.0 / max(1, width, height))
            if boost > 1.0:
                width = max(256, min(768, round(width * boost / 32) * 32))
                height = max(256, min(768, round(height * boost / 32) * 32))
                crop_boosted = True

        src_w = src_h = 0
        if os.path.isfile(work_paths[0]):
            ref_im = _open_oriented(work_paths[0])
            try:
                src_w, src_h = ref_im.size
            finally:
                ref_im.close()
        if src_w > 0 and src_h > 0:
            pad_plan = image_postproc.compute_isotropic_pad_plan(
                src_w, src_h, width, height, allow_upscale=crop_boosted
            )
            if pad_plan is not None:
                width, height = int(pad_plan["pad_w"]), int(pad_plan["pad_h"])
                padded_path = image_postproc.prepare_padded_image(
                    work_paths[0],
                    pad_plan,
                    out_dir=staging_dir,
                    border_mode=cv2.BORDER_REPLICATE,
                )
                upload_paths[0] = padded_path
                if not staging_dir:
                    tmp_padded_path = padded_path

        ref_sizes = [(width, height)] + [
            comfy.fit_size(p, resolution=res_preset) for p in work_paths[1:]
        ]
        if upscale_flag and src_w > 0 and src_h > 0:
            up_size = (src_w, src_h)
            if crop_ctx and up_size[0] <= width and up_size[1] <= height:
                up_size = None
            elif pad_plan is not None:
                up_size_wf = (
                    max(256, int(round(src_w * pad_plan["pad_w"] / float(pad_plan["fit_w"])))),
                    max(256, int(round(src_h * pad_plan["pad_h"] / float(pad_plan["fit_h"])))),
                )
            else:
                up_size_wf = up_size
    else:
        width, height = aspect_mod.compute_t2i_dimensions(
            res_preset, aspect_ratio, custom_width, custom_height
        )

    # Fresh pills & sliders definitions (idempotent positive + reconstructed negative UC)
    p_defs = pills_mod.load()
    s_defs = sliders_mod.load()
    pill_ids = [pid for pid in (params.get("pills") or []) if isinstance(pid, str)]
    slider_vals = params.get("sliders") or {}
    active_pill_texts = pills_mod.active_texts(p_defs, pill_ids)

    # Modular assembly:
    # 1. Final Prompt wins as base (skips 4B enhance) -> deterministically sync active pills & sliders.
    # 2. Else if Auto-enhance & non-empty raw Prompt -> 4B enhances ONLY raw Prompt -> assemble pills & sliders.
    # 3. Else -> assemble raw Prompt (or neutral preservation if image + modifiers) + pills & sliders.
    ref_img_for_tokens = None if is_t2i_only else files.get("image")
    ref2_for_tokens = None if is_t2i_only else files.get("ref2")
    ref3_for_tokens = None if is_t2i_only else files.get("ref3")
    prompt_raw = expand_ref_tokens(
        str(params.get("prompt") or ""),
        image_path=ref_img_for_tokens,
        ref2_path=ref2_for_tokens,
        ref3_path=ref3_for_tokens,
    )
    final_prompt_in = str(params.get("final_prompt") or "").strip()
    recorded_base = params.get("base_prompt")
    if final_prompt_in:
        base_prompt = expand_ref_tokens(
            recorded_base.strip() if isinstance(recorded_base, str) else final_prompt_in,
            image_path=ref_img_for_tokens,
            ref2_path=ref2_for_tokens,
            ref3_path=ref3_for_tokens,
        )
    elif auto_enhance and prompt_raw.strip():
        if on_phase:
            on_phase("Enhancing prompt")
        _check_abort()
        try:
            base_prompt = enhancer.enhance_prompt(
                prompt_raw.strip(),
                image_path=image_paths or None,
                mask_path=mask_path,
                mode=enhancer_mode,
                infer_breast_size=not _has_active_breast_slider(s_defs, slider_vals),
                cancel_event=cancel_event,
                family=family_id,
                is_local_crop=bool(crop_ctx),
            )
        except enhancer.EnhanceCancelledError as exc:
            raise JobInterruptedError("Generation stopped") from exc
        _check_abort()
    else:
        base_prompt = prompt_raw.strip()

    if final_prompt_in and isinstance(recorded_base, str) and (
        recorded_base.strip() != final_prompt_in or params.get("preserve_final") is True
    ):
        # A saved Final Prompt may outlive the catalog entries used to compose it.
        prompt = expand_ref_tokens(
            final_prompt_in,
            image_path=ref_img_for_tokens,
            ref2_path=ref2_for_tokens,
            ref3_path=ref3_for_tokens,
        )
    else:
        prompt = enhancer.assemble_prompt(
            base_prompt, active_pill_texts, s_defs, slider_vals, has_image=bool(work_paths)
        )
    negative_prompt = ", ".join(enhancer.slider_uc(s_defs, slider_vals))

    active_slider_map = {sl["id"]: v for sl, v in sliders_mod.active_sliders(s_defs, slider_vals)}

    _check_abort()
    if on_phase:
        on_phase("Uploading inputs")

    try:
        uploaded_names = []
        for p in upload_paths:
            _check_abort()
            uploaded_names.append(comfy.upload_image(p, timeout=20.0))
        _check_abort()
        composite_ctx: dict[str, Any] | None = None
        if work_mask_path and not crop_ctx and original_ref_path:
            composite_ctx = {
                "orig_path": original_ref_path,
                "mask_path": work_mask_path,
                "feathering": float(feathering),
                "up_size": list(up_size) if up_size else None,
            }
        # Mask compositing is handled in Python (alignment + LAB guard + Laplacian blend)
        wf_mask_name = None

        # For Qwen 2.1 + UltraSharp + Nyquist, defer UltraSharp to Stage 2 so ESRGAN runs on the cleaned VAE grid
        deferred_ultrasharp = bool(
            family_id == "qwen21"
            and upscale_method == "ultrasharp"
            and up_size
            and image_postproc.is_qwen_nyquist_filter_enabled()
        )
        eff_wf_upscale = None if deferred_ultrasharp else (up_size_wf if up_size_wf is not None else up_size)
        _check_abort()
        wf = comfy.build_workflow(
            family=family_id,
            image_names=uploaded_names,
            prompt=prompt,
            seed=seed,
            steps=steps,
            cfg_scale=cfg_scale,
            width=width,
            height=height,
            lora=lora_name,
            lora_strength=lora_strength,
            denoise=denoise,
            mask_name=wf_mask_name,
            upscale=eff_wf_upscale,
            mask_feather_pct=feathering,
            upscale_method=upscale_method,
            model=effective_unet,
            negative_prompt=negative_prompt,
            ref_sizes=ref_sizes,
            unet_name=effective_unet,
            clip_name=comp["clip"] or config.comfy_clip(),
            vae_name=comp["vae"] or config.comfy_vae(),
            upscaler_name=config.comfy_upscaler(),
        )

        if on_phase:
            on_phase("Submitting to ComfyUI")
        res = comfy.submit_prompt(wf, client_id=client_id, timeout=20.0)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = str(exc)
        raise RuntimeError(format_comfy_error(body or exc)) from exc
    except (urllib.error.URLError, ConnectionError, OSError) as exc:
        raise RuntimeError(format_comfy_error(exc)) from exc
    finally:
        if tmp_padded_path and os.path.isfile(tmp_padded_path):
            try:
                os.remove(tmp_padded_path)
            except OSError:
                pass
    prompt_id = str(res.get("prompt_id") or "")
    if not prompt_id:
        raise RuntimeError(f"ComfyUI did not return prompt_id: {res}")

    source_gen_id = params.get("source_gen_id") or None

    return {
        "prompt_id": prompt_id,
        "prompt": prompt,
        "prompt_raw": prompt_raw,
        "negative_prompt": negative_prompt,
        "seed": seed,
        "steps": steps,
        "crop_ctx": crop_ctx,
        "composite_ctx": composite_ctx,
        "pad_plan": pad_plan,
        "family": family_id,
        "upscale_method": upscale_method,
        "up_size": list(up_size) if up_size else None,
        "up_size_wf": list(up_size_wf) if up_size_wf is not None else (list(up_size) if up_size else None),
        "deferred_ultrasharp": deferred_ultrasharp,
        "upscaler_name": config.comfy_upscaler(),
        "original_ref_path": original_ref_path,
        "orig_mask_path": orig_mask_path,
        "orig_ref_files": orig_ref_files,
        "source_gen_id": source_gen_id,
        "log": {
            "base_prompt": base_prompt,
            "steps": steps,
            "cfg": cfg_scale,
            "seed": seed,
            "denoise": 1.0 if (not uploaded_names or is_t2i_only or family_id == "flux2_klein") else denoise,
            "lora": lora_name,
            "lora_strength": lora_strength,
            "enhance": auto_enhance,
            "enhancer_mode": enhancer_mode,
            "pill_ids": pill_ids,
            "sliders": active_slider_map,
            "mask": bool(orig_mask_path),
            "mask_crop": bool(crop_ctx),
            "max_side": max(width, height),
            "width": width,
            "height": height,
            "aspect_ratio": aspect_ratio if not work_paths else "source",
            **({"custom_width": width, "custom_height": height} if (not work_paths and aspect_ratio == "custom") else {}),
            "resolution": res_preset,
            "feathering": feathering,
            "upscale": bool(up_size or (crop_ctx and upscale_flag)),
            "upscale_method": upscale_method if up_size else "off",
            "model": model,
            "family": family_id,
            "refs": max(0, len(image_paths) - 1),
            "ref_slots": [i for i, path in enumerate(orig_ref_files, start=2) if path],
        },
    }


def check_and_finish(
    ctx: dict[str, Any],
    history_entry: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any] | None:
    """Non-blocking check & finalize of a submitted prompt_id.

    Returns None while still running, a result dict once logged to history,
    raises JobInterruptedError if interrupted, or RuntimeError on ComfyUI failure.
    """
    prompt_id = str(ctx.get("prompt_id") or "")
    if not prompt_id:
        raise RuntimeError("Missing prompt_id in execution context")
    finalized = finalized_result(ctx)
    if finalized is not None:
        return finalized

    if history_entry is None:
        hist = comfy.get_history(prompt_id, timeout=timeout)
        entry = hist.get(prompt_id) or {}
    else:
        entry = history_entry

    # CRITICAL: check status_str BEFORE outputs so interrupted/failed runs never stick forever
    st = entry.get("status") or {}
    if st.get("status_str") == "error":
        messages = st.get("messages") or []
        interrupted = False
        err_parts: list[str] = []
        for m in messages:
            if isinstance(m, (list, tuple)) and m:
                ev_type = str(m[0])
                payload = m[1] if len(m) >= 2 else None
                if ev_type == "execution_interrupted":
                    interrupted = True
                    break
                if ev_type == "execution_error" and isinstance(payload, dict):
                    exc_msg = str(payload.get("exception_message") or "").strip()
                    exc_type = str(payload.get("exception_type") or "").strip()
                    node_type = str(payload.get("node_type") or "").strip()
                    if exc_msg:
                        err_parts.append(f"{node_type}: {exc_msg}" if node_type and node_type not in exc_msg else exc_msg)
                    elif exc_type:
                        err_parts.append(f"{node_type}: {exc_type}" if node_type else exc_type)
            elif isinstance(m, str) and "interrupted" in m.lower():
                interrupted = True
                break
        if interrupted:
            raise JobInterruptedError("Generation stopped")
        err_text = " | ".join(err_parts) if err_parts else ""
        raise RuntimeError(format_comfy_error(err_text) if err_text else "ComfyUI execution error")

    if not entry.get("outputs"):
        if st.get("completed") is True or st.get("status_str") == "success":
            raise RuntimeError("ComfyUI finished without producing any outputs")
        return None

    out_dl = comfy.grab_image(entry, "23")
    if not out_dl:
        if st.get("completed") is True or st.get("status_str") == "success":
            raise RuntimeError("ComfyUI finished without producing an output image (node 23 missing)")
        return None

    raw_dl = None
    if ctx.get("up_size") and not ctx.get("deferred_ultrasharp"):
        try:
            raw_dl = comfy.grab_image(entry, "24")
        except Exception as exc:
            print(f"[PIPELINE] raw render grab warning: {exc}", flush=True)

    stitched_path: str | None = None
    stitched_raw_path: str | None = None
    temp_intermediates: list[str] = []
    out_work = out_dl
    raw_work = raw_dl
    crop_ctx = ctx.get("crop_ctx")
    composite_ctx = ctx.get("composite_ctx")
    pad_plan = ctx.get("pad_plan")
    family_id = str(ctx.get("family") or (ctx.get("log") or {}).get("family") or "").strip().lower()
    up_method = str(ctx.get("upscale_method") or (ctx.get("log") or {}).get("upscale_method") or "lanczos").strip().lower()
    try:
        # Step 1: Post-decode anti-Nyquist filter on native Qwen 2.1 pixel grid (before upscale/align)
        if ctx.get("deferred_ultrasharp"):
            try:
                nyq_out = image_postproc.apply_qwen_nyquist_filter_file(out_work)
                if nyq_out != out_work:
                    temp_intermediates.append(nyq_out)
                    out_work = nyq_out
            except Exception as exc:
                print(f"[PIPELINE] qwen nyquist filter warning: {exc}", flush=True)
            raw_work = out_work
            us_target = ctx.get("up_size_wf") or ctx.get("up_size")
            if us_target and len(us_target) == 2:
                try:
                    us_dl = _run_deferred_ultrasharp_stage(
                        raw_work,
                        (int(us_target[0]), int(us_target[1])),
                        str(ctx.get("upscaler_name") or config.comfy_upscaler() or "4x-UltraSharp.pth"),
                    )
                    temp_intermediates.append(us_dl)
                    blended_us = image_postproc.blend_ultrasharp_with_lanczos(raw_work, us_dl, alpha=0.50)
                    temp_intermediates.append(blended_us)
                    out_work = blended_us
                except Exception as exc:
                    print(f"[PIPELINE] deferred UltraSharp stage warning (falling back to Lanczos): {exc}", flush=True)
                    out_work = raw_work
        elif family_id == "qwen21" and image_postproc.is_qwen_nyquist_filter_enabled():
            if raw_work:
                try:
                    nyq_raw = image_postproc.apply_qwen_nyquist_filter_file(raw_work)
                    if nyq_raw != raw_work:
                        temp_intermediates.append(nyq_raw)
                        raw_work = nyq_raw
                except Exception as exc:
                    print(f"[PIPELINE] qwen raw nyquist filter warning: {exc}", flush=True)
            if ctx.get("up_size") and up_method == "lanczos" and raw_work:
                # Use cleaned native VAEDecode output for single-pass unpad + INTER_LANCZOS4 upscale/align
                out_work = raw_work
            elif ctx.get("up_size") and up_method == "ultrasharp" and raw_work:
                try:
                    blended_us = image_postproc.blend_ultrasharp_with_lanczos(raw_work, out_work, alpha=0.50)
                    temp_intermediates.append(blended_us)
                    out_work = blended_us
                except Exception as exc:
                    print(f"[PIPELINE] ultrasharp blend warning: {exc}", flush=True)
            elif not ctx.get("up_size"):
                try:
                    nyq_out = image_postproc.apply_qwen_nyquist_filter_file(out_work)
                    if nyq_out != out_work:
                        temp_intermediates.append(nyq_out)
                        out_work = nyq_out
                except Exception as exc:
                    print(f"[PIPELINE] qwen nyquist filter warning: {exc}", flush=True)
        elif ctx.get("up_size") and up_method == "ultrasharp" and raw_work:
            try:
                blended_us = image_postproc.blend_ultrasharp_with_lanczos(raw_work, out_work, alpha=0.50)
                temp_intermediates.append(blended_us)
                out_work = blended_us
            except Exception as exc:
                print(f"[PIPELINE] ultrasharp blend warning: {exc}", flush=True)

        # Step 2: Unpad symmetric /32 border padding before alignment / compositing
        if pad_plan:
            try:
                unpad_out = image_postproc.unpad_rendered_image(out_work, pad_plan)
                if unpad_out != out_work:
                    temp_intermediates.append(unpad_out)
                    out_work = unpad_out
            except Exception as exc:
                raise RuntimeError(f"Failed to remove /32 padding: {exc}") from exc
            if raw_work:
                try:
                    unpad_raw = image_postproc.unpad_rendered_image(raw_work, pad_plan)
                    if unpad_raw != raw_work:
                        temp_intermediates.append(unpad_raw)
                        raw_work = unpad_raw
                except Exception as exc:
                    print(f"[PIPELINE] raw unpad warning: {exc}", flush=True)

        final_out_path = out_work
        final_raw_path = raw_work

        if crop_ctx:
            try:
                stitched_path = apply_crop_stitch(out_work, crop_ctx)
                final_out_path = stitched_path
            except Exception as exc:
                print(f"[PIPELINE] crop stitch warning (falling back to safe masked paste): {exc}", flush=True)
                try:
                    fallback_path = _fallback_crop_paste(out_work, crop_ctx)
                    stitched_path = fallback_path
                    final_out_path = stitched_path
                except Exception as fb_exc:
                    raise RuntimeError(f"Masked crop stitch failed: {fb_exc}") from fb_exc
            if raw_work:
                try:
                    stitched_raw_path = apply_crop_stitch(raw_work, crop_ctx)
                    final_raw_path = stitched_raw_path
                except Exception as exc:
                    print(f"[PIPELINE] raw crop stitch warning: {exc}", flush=True)
        elif composite_ctx:
            try:
                stitched_path = apply_masked_composite(out_work, composite_ctx)
                final_out_path = stitched_path
            except Exception as exc:
                print(f"[PIPELINE] masked composite warning (falling back to safe masked composite): {exc}", flush=True)
                try:
                    fallback_path = _fallback_masked_composite(out_work, composite_ctx)
                    stitched_path = fallback_path
                    final_out_path = stitched_path
                except Exception as fb_exc:
                    raise RuntimeError(f"Masked composite failed: {fb_exc}") from fb_exc
            if raw_work:
                try:
                    raw_ctx = dict(composite_ctx)
                    raw_ctx["up_size"] = None
                    stitched_raw_path = apply_masked_composite(raw_work, raw_ctx)
                    final_raw_path = stitched_raw_path
                except Exception as exc:
                    print(f"[PIPELINE] raw composite warning: {exc}", flush=True)
        elif ctx.get("original_ref_path"):
            orig_ref = str(ctx["original_ref_path"])
            up_sz = tuple(int(v) for v in ctx["up_size"]) if ctx.get("up_size") else None
            try:
                aligned_out = apply_fullframe_align(
                    out_work,
                    orig_ref,
                    preserve_aspect=not bool(up_sz),
                    target_size=up_sz,
                )
                if aligned_out != out_work:
                    stitched_path = aligned_out
                    final_out_path = stitched_path
            except Exception as exc:
                print(f"[PIPELINE] fullframe align warning: {exc}", flush=True)
            if raw_work:
                try:
                    aligned_raw = apply_fullframe_align(
                        raw_work,
                        orig_ref,
                        preserve_aspect=True,
                    )
                    if aligned_raw != raw_work:
                        stitched_raw_path = aligned_raw
                        final_raw_path = stitched_raw_path
                except Exception as exc:
                    print(f"[PIPELINE] raw fullframe align warning: {exc}", flush=True)

        log_params = dict(ctx.get("log") or {})
        out_imgs = ((entry.get("outputs") or {}).get("23") or {}).get("images") or []
        if out_imgs and isinstance(out_imgs[0], dict) and out_imgs[0].get("filename"):
            log_params["comfy_output_file"] = str(out_imgs[0]["filename"])
        gen_t0 = ctx.get("generation_started_at")
        if gen_t0:
            try:
                log_params["generation_time_s"] = round(max(0.0, time.time() - float(gen_t0)), 1)
            except (TypeError, ValueError):
                pass

        rec = history_core.log_generation(
            tab="qwen",
            prompt=ctx.get("prompt") or "",
            params=log_params,
            ref_path=ctx.get("original_ref_path"),
            out_path=final_out_path,
            prompt_raw=ctx.get("prompt_raw"),
            raw_path=final_raw_path,
            mask_path=ctx.get("orig_mask_path"),
            ref_files=ctx.get("orig_ref_files"),
            source_gen_id=ctx.get("source_gen_id"),
            finalization_key=(str(ctx["job_id"]), prompt_id) if ctx.get("job_id") else None,
        )
    finally:
        for tmp_p in {p for p in (out_dl, raw_dl, stitched_path, stitched_raw_path, *temp_intermediates) if p}:
            if os.path.isfile(tmp_p):
                try:
                    os.remove(tmp_p)
                except OSError:
                    pass

    return _generation_result(ctx, rec)


def finalized_result(ctx: dict[str, Any]) -> dict[str, Any] | None:
    if not ctx.get("job_id") or not ctx.get("prompt_id"):
        return None
    rec = history_core.get_finalized_generation(str(ctx["job_id"]), str(ctx["prompt_id"]))
    return _generation_result(ctx, rec) if rec is not None else None


def _generation_result(ctx: dict[str, Any], rec: dict[str, Any]) -> dict[str, Any]:
    return {
        "gen_id": rec["id"],
        "rec": rec,
        "seed": ctx.get("seed"),
        "source_gen_id": ctx.get("source_gen_id"),
    }


def build_regenerate_spec(gen_id: str) -> tuple[dict[str, Any], dict[str, str | None]]:
    """Build (params, file_paths) to enqueue a Regenerate job from an existing history record.

    - Preserves pure t2i (rec['ref'] is None -> no base image).
    - Raises FileNotFoundError('source_missing') if rec['ref'] was set but file is gone.
    - Reconstructs sliders (including legacy breast_size) so slider_uc() restores negative_prompt.
    """
    rec = history_core.get_record(gen_id)
    if rec is None:
        raise KeyError(f"Record not found: {gen_id}")

    ref_path = rec.get("ref")
    if ref_path is not None and not os.path.isfile(str(ref_path)):
        raise FileNotFoundError("source_missing")

    norm = history_core.normalize_params(rec.get("params") or {})
    mask_path = rec.get("mask_file")
    if (mask_path or norm.get("mask") is True or norm.get("mask_crop") is True) and not (
        mask_path and os.path.isfile(str(mask_path))
    ):
        raise FileNotFoundError("mask_missing")

    refs_files = list(rec.get("refs_files") or [])[:2]
    refs_files.extend([None] * (2 - len(refs_files)))
    expected_slots = set(norm.get("ref_slots") or [])
    count = _safe_int(norm.get("refs"), 0, 0, 2)
    if count == 2:
        expected_slots.update((2, 3))
    elif count == 1 and not expected_slots and not any(refs_files):
        expected_slots.add(2)
    for index, ref_file in enumerate(refs_files, start=2):
        if (ref_file or index in expected_slots) and not (ref_file and os.path.isfile(str(ref_file))):
            raise FileNotFoundError(f"ref{index}_missing")

    params: dict[str, Any] = {
        "prompt": rec.get("prompt_raw") or rec.get("prompt") or "",
        "final_prompt": rec.get("prompt") or "",
        "auto_enhance": False,
        "enhancer_mode": enhancer.normalize_enhancer_mode(norm.get("enhancer_mode", "balanced")),
        "mask_crop": bool(norm.get("mask_crop", False)),
        "upscale": bool(norm.get("upscale", False)),
        "upscale_method": norm.get("upscale_method") if norm.get("upscale") else "lanczos",
        "pills": list(norm.get("pill_ids") or norm.get("pills") or []),
        "sliders": (
            dict(norm["sliders"])
            if isinstance(norm.get("sliders"), dict)
            else {
                str(sl["id"]): val
                for sl, val in zip(sliders_mod.visible(sliders_mod.load()), norm.get("sliders") or [])
                if isinstance(sl, dict) and sl.get("id")
            }
            if isinstance(norm.get("sliders"), list)
            else {}
        ),
        "model": norm.get("model") or "uc_int8",
        "family": norm.get("family") or models_manager.resolve_model_family(norm.get("model") or "uc_int8")["id"],
        "lora": norm.get("lora"),
        "lora_strength": _safe_float(norm.get("lora_strength", 1.0), 1.0, 0.0, 2.0),
        "resolution": normalize_resolution(norm.get("resolution") or norm.get("max_side") or "1024"),
        "aspect_ratio": aspect_mod.normalize_aspect_ratio(norm.get("aspect_ratio") or "1:1"),
        "custom_width": aspect_mod.normalize_custom_side(norm.get("custom_width") or norm.get("width"), 1024),
        "custom_height": aspect_mod.normalize_custom_side(norm.get("custom_height") or norm.get("height"), 1024),
        "seed": -1,  # always roll a new seed
        "steps": _safe_int(norm.get("steps", 25), 25, 1, 100),
        "cfg": _safe_float(norm.get("cfg", 1.0), 1.0, 1.0, 5.0),
        "denoise": _safe_float(norm.get("denoise", 1.0), 1.0, 0.05, 1.0),
        "feathering": _safe_float(norm.get("feathering", 2.0), 2.0, 1.0, 6.0),
        "source_gen_id": rec["id"],
    }
    if isinstance(norm.get("base_prompt"), str):
        params["base_prompt"] = norm["base_prompt"]
        params["preserve_final"] = True
    files: dict[str, str | None] = {
        "image": str(ref_path) if ref_path else None,
        "mask": str(mask_path) if mask_path else None,
        "ref2": str(refs_files[0]) if refs_files[0] else None,
        "ref3": str(refs_files[1]) if refs_files[1] else None,
    }
    return params, files
