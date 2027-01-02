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
from PIL import Image, ImageFile, ImageOps

from fs.core import aspect as aspect_mod, comfy, config, enhancer, history as history_core, models_manager, pills as pills_mod, sliders as sliders_mod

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


def mask_to_binary(mask_source: str | Path | Image.Image, out_path: str | Path) -> str | None:
    """Convert an RGBA overlay or B&W PNG mask into a binary 'L' PNG (0/255).

    Active pixel rule: alpha > 8 AND max(R, G, B) > 8 (works identically for both
    opaque B&W masks and red-on-transparent canvas overlays).
    Returns out_path as string, or None if active pixels < MASK_MIN_PIXELS (100).
    """
    import numpy as np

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
    if int(active.sum()) < MASK_MIN_PIXELS:
        return None

    binary = (active * 255).astype("uint8")
    out_str = str(out_path)
    Path(out_str).parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(binary, mode="L").save(out_str, format="PNG")
    return out_str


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
    feathering: float = 4.0,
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
    work_mask = src_mask_full.resize(work_size, Image.Resampling.NEAREST) if src_mask_full.size != work_size else src_mask_full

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
    """Recover small global (dx, dy) and micro-scale diffusion drift using unmasked background pixels."""
    h, w = orig_rgb.shape[:2]
    k_excl = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (17, 17))
    unmasked = cv2.dilate(bin_mask_u8, k_excl) <= 127
    if float(unmasked.mean()) < 0.15:
        return rend_rgb

    scale = min(1.0, 768.0 / max(1, h, w))
    sw = max(16, int(round(w * scale)))
    sh = max(16, int(round(h * scale)))
    sx_ratio = sw / float(w)
    sy_ratio = sh / float(h)

    orig_g = cv2.cvtColor(orig_rgb, cv2.COLOR_RGB2GRAY)
    rend_g = cv2.cvtColor(rend_rgb, cv2.COLOR_RGB2GRAY)
    if sw != w or sh != h:
        orig_g = cv2.resize(orig_g, (sw, sh), interpolation=cv2.INTER_AREA)
        rend_g = cv2.resize(rend_g, (sw, sh), interpolation=cv2.INTER_AREA)
        unmasked_s = cv2.resize((unmasked.astype(np.uint8) * 255), (sw, sh), interpolation=cv2.INTER_NEAREST)
    else:
        unmasked_s = unmasked.astype(np.uint8) * 255

    unmasked_b = unmasked_s > 0
    if int(unmasked_b.sum()) < 256:
        return rend_rgb

    og_f = orig_g.astype(np.float32)
    rg_f = rend_g.astype(np.float32)
    if float(og_f[unmasked_b].std()) < 2.0:
        return rend_rgb

    og_z = np.where(unmasked_b, og_f - float(og_f[unmasked_b].mean()), 0.0).astype(np.float32)
    rg_z = np.where(unmasked_b, rg_f - float(rg_f[unmasked_b].mean()), 0.0).astype(np.float32)
    hann = cv2.createHanningWindow((sw, sh), cv2.CV_32F)
    (dx_s, dy_s), resp = cv2.phaseCorrelate(og_z * hann, rg_z * hann)

    max_shift_full = min(16.0, max(8.0, max(h, w) * 0.02))
    max_shift_s = max_shift_full * max(sx_ratio, sy_ratio)
    if resp < 0.15 or math.hypot(dx_s, dy_s) > max_shift_s:
        dx_s, dy_s = 0.0, 0.0

    warp_t = np.array([[1.0, 0.0, float(dx_s)], [0.0, 1.0, float(dy_s)]], dtype=np.float32)
    criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 60, 1e-5)
    ecc_ok = False
    cc_t = 0.0
    try:
        cc_t, warp_t = cv2.findTransformECC(og_f, rg_f, warp_t, cv2.MOTION_TRANSLATION, criteria, inputMask=unmasked_s)
        if not math.isfinite(float(cc_t)) or float(cc_t) < 0.45:
            return rend_rgb
        ecc_ok = True
        full_warp = np.array(
            [[1.0, 0.0, float(warp_t[0, 2]) / sx_ratio], [0.0, 1.0, float(warp_t[1, 2]) / sy_ratio]],
            dtype=np.float32,
        )
    except cv2.error:
        if resp >= 0.30 and 0.0 < math.hypot(dx_s, dy_s) <= max_shift_s:
            full_warp = np.array(
                [[1.0, 0.0, float(dx_s) / sx_ratio], [0.0, 1.0, float(dy_s) / sy_ratio]],
                dtype=np.float32,
            )
        else:
            return rend_rgb

    if ecc_ok and float(cc_t) >= 0.55:
        try:
            cc_a, warp_a = cv2.findTransformECC(og_f, rg_f, warp_t.copy(), cv2.MOTION_AFFINE, criteria, inputMask=unmasked_s)
            full_a = np.array(
                [
                    [float(warp_a[0, 0]), float(warp_a[0, 1]) * (sy_ratio / sx_ratio), float(warp_a[0, 2]) / sx_ratio],
                    [float(warp_a[1, 0]) * (sx_ratio / sy_ratio), float(warp_a[1, 1]), float(warp_a[1, 2]) / sy_ratio],
                ],
                dtype=np.float32,
            )
            if (
                math.isfinite(float(cc_a))
                and float(cc_a) >= 0.65
                and float(cc_a) > float(cc_t)
                and np.all(np.isfinite(full_a))
                and abs(float(full_a[0, 0]) - 1.0) <= 0.015
                and abs(float(full_a[1, 1]) - 1.0) <= 0.015
                and abs(float(full_a[0, 1])) <= 0.005
                and abs(float(full_a[1, 0])) <= 0.005
                and _max_corner_displacement(full_a, w, h) <= max_shift_full
            ):
                full_warp = full_a
        except cv2.error:
            pass

    max_corner_shift = _max_corner_displacement(full_warp, w, h)
    if max_corner_shift < 0.15 or max_corner_shift > max_shift_full:
        return rend_rgb

    return cv2.warpAffine(
        rend_rgb,
        full_warp,
        (w, h),
        flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP,
        borderMode=cv2.BORDER_REPLICATE,
    )


def _match_boundary_tone_lab(orig_rgb: np.ndarray, rend_rgb: np.ndarray, bin_mask_u8: np.ndarray) -> np.ndarray:
    """Match exposure and skin/background color drift using a ring just outside the mask."""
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
    raw_dL = float(np.median(orig_ring_lab[:, 0] - rend_ring_lab[:, 0]))
    raw_da = float(np.median(orig_ring_lab[:, 1] - rend_ring_lab[:, 1]))
    raw_db = float(np.median(orig_ring_lab[:, 2] - rend_ring_lab[:, 2]))

    if math.sqrt(raw_dL * raw_dL + raw_da * raw_da + raw_db * raw_db) > 35.0:
        return rend_rgb

    dL = float(np.clip(raw_dL, -16.0, 16.0))
    da = float(np.clip(raw_da, -10.0, 10.0))
    db = float(np.clip(raw_db, -10.0, 10.0))
    if abs(dL) < 0.4 and abs(da) < 0.3 and abs(db) < 0.3:
        return rend_rgb

    if h * w <= _MAX_LAPLACIAN_PIXELS:
        rend_lab = cv2.cvtColor(rend_rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
        rend_lab[..., 0] += dL
        rend_lab[..., 1] += da
        rend_lab[..., 2] += db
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
    feathering: float = 4.0,
    *,
    ref_max_side: int | None = None,
) -> Image.Image:
    """Align rendered image to original, match boundary skin/lighting tone, and blend seamlessly."""
    orig_rgb_im = orig_img.convert("RGB")
    w, h = orig_rgb_im.size
    rend_rgb_im = rend_img.convert("RGB")
    if rend_rgb_im.size != (w, h):
        rend_rgb_im = rend_rgb_im.resize((w, h), Image.Resampling.LANCZOS)
    mask_l_im = mask_l.convert("L")
    if mask_l_im.size != (w, h):
        mask_l_im = mask_l_im.resize((w, h), Image.Resampling.BILINEAR)

    orig_rgb = np.asarray(orig_rgb_im, dtype=np.uint8)
    rend_rgb = np.asarray(rend_rgb_im, dtype=np.uint8)
    bin_mask_u8 = (np.asarray(mask_l_im, dtype=np.uint8) > 127).astype(np.uint8) * 255

    rend_rgb = _align_rendered_to_original(orig_rgb, rend_rgb, bin_mask_u8)
    rend_rgb = _match_boundary_tone_lab(orig_rgb, rend_rgb, bin_mask_u8)

    try:
        pct = max(1.0, min(6.0, float(feathering)))
    except (TypeError, ValueError):
        pct = 4.0
    eff_max_side = max(int(ref_max_side or max(w, h)), 1)
    blur_r = max(2, min(28, round(eff_max_side * pct / 300)))
    expand_px = max(1, min(10, round(blur_r * 0.35)))
    k_exp = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (expand_px * 2 + 1, expand_px * 2 + 1))
    expanded = cv2.dilate(bin_mask_u8, k_exp)
    sigma = max(1.5, blur_r * 0.6)
    soft_u8 = cv2.GaussianBlur(expanded, (0, 0), sigmaX=sigma, sigmaY=sigma)

    if (w * h) > _MAX_LAPLACIAN_PIXELS:
        return Image.composite(
            Image.fromarray(rend_rgb, mode="RGB"),
            Image.fromarray(orig_rgb, mode="RGB"),
            Image.fromarray(soft_u8, mode="L"),
        )

    alpha_f = soft_u8.astype(np.float32) / 255.0

    if min(w, h) >= 64 and blur_r >= 3:
        out_u8 = _laplacian_pyramid_blend(
            orig_rgb.astype(np.float32),
            rend_rgb.astype(np.float32),
            alpha_f,
            levels=3,
        )
    else:
        a3 = alpha_f[..., None]
        out_u8 = np.clip(
            rend_rgb.astype(np.float32) * a3 + orig_rgb.astype(np.float32) * (1.0 - a3),
            0.0,
            255.0,
        ).astype(np.uint8)

    out_u8[alpha_f <= 1e-4] = orig_rgb[alpha_f <= 1e-4]
    out_u8[alpha_f >= 0.999] = rend_rgb[alpha_f >= 0.999]
    return Image.fromarray(out_u8, mode="RGB")


def apply_crop_stitch(
    rendered_path: str,
    crop_ctx: dict[str, Any],
    out_dir: str | Path | None = None,
) -> str:
    """Composite the rendered masked crop back into work_image using alignment, LAB tone match, and soft blend."""
    crop_box = tuple(int(v) for v in crop_ctx["crop_box"])
    wip = crop_ctx.get("work_image_path")
    if not wip or not os.path.isfile(wip):
        print("[STITCH] work_image missing — returning rendered crop unstitched", flush=True)
        return rendered_path

    base_im = _open_oriented(wip)
    try:
        work_image = base_im.convert("RGB").copy()
    finally:
        base_im.close()

    x0, y0, x1, y1 = crop_box
    target_size = (x1 - x0, y1 - y0)
    rendered_src = _open_oriented(rendered_path)
    try:
        rendered = rendered_src.convert("RGB")
        if rendered.size != target_size:
            rendered = rendered.resize(target_size, Image.Resampling.LANCZOS)

        cmp_mask_path = crop_ctx.get("crop_mask_path")
        if cmp_mask_path and os.path.isfile(cmp_mask_path):
            cm = _open_oriented(cmp_mask_path)
            try:
                orig_crop = work_image.crop((x0, y0, x1, y1))
                blended = _composite_masked_seamless(
                    orig_crop,
                    rendered,
                    cm,
                    feathering=crop_ctx.get("feathering", 4.0),
                )
            finally:
                cm.close()
            work_image.paste(blended, (x0, y0))
        else:
            work_image.paste(rendered, (x0, y0))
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
    """Lightweight fallback: paste rendered crop onto work_image without alignment/LAB/Laplacian."""
    crop_box = tuple(int(v) for v in crop_ctx["crop_box"])
    wip = crop_ctx.get("work_image_path")
    if not wip or not os.path.isfile(wip):
        return rendered_path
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
        crop_mask_path = crop_ctx.get("crop_mask_path")
        if crop_mask_path and os.path.isfile(crop_mask_path):
            mask_src = _open_oriented(crop_mask_path)
            try:
                mask_im = mask_src.convert("L")
                if mask_im.size != target_size:
                    mask_im = mask_im.resize(target_size, Image.Resampling.NEAREST)
                work_image.paste(rendered, (x0, y0), mask_im)
            finally:
                mask_src.close()
        else:
            work_image.paste(rendered, (x0, y0))
    finally:
        rendered_src.close()
    target_dir = Path(out_dir) if out_dir else Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)
    stitched = str(target_dir / f"qwen_stitched_{uuid.uuid4().hex[:10]}.png")
    work_image.save(stitched, "PNG")
    return stitched


def _preserve_orig_aspect_size(orig_size: tuple[int, int], rend_size: tuple[int, int]) -> tuple[int, int]:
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


def _max_corner_displacement(warp: np.ndarray, w: int, h: int) -> float:
    """Compute max Euclidean displacement of the four frame corners under a 2x3 inverse warp."""
    max_d = 0.0
    for x, y in ((0.0, 0.0), (float(w), 0.0), (0.0, float(h)), (float(w), float(h))):
        nx = float(warp[0, 0]) * x + float(warp[0, 1]) * y + float(warp[0, 2])
        ny = float(warp[1, 0]) * x + float(warp[1, 1]) * y + float(warp[1, 2])
        d = math.hypot(nx - x, ny - y)
        if d > max_d:
            max_d = d
    return max_d


def _align_fullframe_sift_fallback(orig_rgb: np.ndarray, rend_rgb: np.ndarray) -> tuple[np.ndarray, bool]:
    """Recover full-frame micro-drift (shift + ~2–4% scale) across dramatic relighting via CLAHE+SIFT+RANSAC."""
    if not hasattr(cv2, "SIFT_create"):
        return rend_rgb, False
    h, w = orig_rgb.shape[:2]
    if h < 64 or w < 64:
        return rend_rgb, False
    try:
        sc = min(1.0, 640.0 / max(1, h, w))
        sw = max(32, int(round(w * sc)))
        sh = max(32, int(round(h * sc)))
        g1 = cv2.resize(cv2.cvtColor(orig_rgb, cv2.COLOR_RGB2GRAY), (sw, sh), interpolation=cv2.INTER_AREA)
        g2 = cv2.resize(cv2.cvtColor(rend_rgb, cv2.COLOR_RGB2GRAY), (sw, sh), interpolation=cv2.INTER_AREA)
        clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
        g1c = clahe.apply(g1)
        g2c = clahe.apply(g2)

        sift = cv2.SIFT_create(nfeatures=1200)
        kp1, d1 = sift.detectAndCompute(g1c, None)
        kp2, d2 = sift.detectAndCompute(g2c, None)
        if d1 is None or d2 is None or len(kp1) < 16 or len(kp2) < 16:
            return rend_rgb, False

        bf = cv2.BFMatcher(cv2.NORM_L2)
        raw_matches = bf.knnMatch(d1, d2, k=2)
        good = [m for pair in raw_matches if len(pair) == 2 for m, n in [pair] if m.distance < 0.72 * n.distance]
        if len(good) < 16:
            return rend_rgb, False

        pts1 = np.float32([kp1[m.queryIdx].pt for m in good]) / sc
        pts2 = np.float32([kp2[m.trainIdx].pt for m in good]) / sc
        reproj_thresh = max(3.0, max(h, w) * 0.0035)
        M, inliers = cv2.estimateAffinePartial2D(pts2, pts1, method=cv2.RANSAC, ransacReprojThreshold=reproj_thresh)
        if M is None or inliers is None or not np.all(np.isfinite(M)):
            return rend_rgb, False

        inl = inliers.ravel().astype(bool)
        n_inl = int(inl.sum())
        if n_inl < 16 or (n_inl / float(len(good))) < 0.35:
            return rend_rgb, False

        pred = (M[:, :2] @ pts2[inl].T).T + M[:, 2]
        med_err = float(np.median(np.hypot(pred[:, 0] - pts1[inl, 0], pred[:, 1] - pts1[inl, 1])))
        if med_err > max(2.5, max(h, w) * 0.0025):
            return rend_rgb, False

        scale = math.hypot(float(M[0, 0]), float(M[0, 1]))
        angle = abs(math.degrees(math.atan2(float(M[1, 0]), float(M[0, 0]))))
        if not (0.955 <= scale <= 1.045) or angle > 1.5:
            return rend_rgb, False

        max_corner_shift = _max_corner_displacement(M, w, h)
        if max_corner_shift < 0.5 or max_corner_shift > max(16.0, max(h, w) * 0.045):
            return rend_rgb, False

        M_inv = cv2.invertAffineTransform(M)
        corners = np.array([[0.0, 0.0, 1.0], [w - 1.0, 0.0, 1.0], [0.0, h - 1.0, 1.0], [w - 1.0, h - 1.0, 1.0]], dtype=np.float32)
        src_pts = (M_inv @ corners.T).T
        oob = float(max(0.0, -src_pts[:, 0].min(), -src_pts[:, 1].min(), src_pts[:, 0].max() - (w - 1.0), src_pts[:, 1].max() - (h - 1.0)))
        if oob > max(6.0, max(h, w) * 0.008):
            return rend_rgb, False

        warped = cv2.warpAffine(
            rend_rgb,
            M,
            (w, h),
            flags=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_REPLICATE,
        )
        return warped, True
    except Exception:
        return rend_rgb, False


def _gradient_magnitude_f32(gray_u8: np.ndarray) -> np.ndarray:
    """Normalized Sobel gradient magnitude invariant to lighting/season inversion."""
    blur = cv2.GaussianBlur(gray_u8.astype(np.float32), (3, 3), 0.8)
    gx = cv2.Sobel(blur, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(blur, cv2.CV_32F, 0, 1, ksize=3)
    mag = np.sqrt(gx * gx + gy * gy)
    p99 = float(np.percentile(mag, 99.0))
    if p99 <= 1e-6:
        return np.zeros_like(mag, dtype=np.float32)
    return np.clip(mag / p99, 0.0, 1.0).astype(np.float32)


def _structural_inlier_mask(ga: np.ndarray, gb_shifted: np.ndarray) -> np.ndarray | None:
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
    e_thr = max(1e-5, float(np.percentile(energy, 30.0)))
    valid = (ncc >= 0.25) & (energy >= e_thr)
    if float(valid.mean()) < 0.15:
        ncc_thr = max(0.10, float(np.percentile(ncc, 60.0)))
        valid = ncc >= ncc_thr
    mask = (valid.astype(np.uint8)) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9)))
    if float((mask > 0).mean()) < 0.08:
        return None
    return mask


def _pearson_corr_masked(ga: np.ndarray, gb_warped: np.ndarray, mask: np.ndarray | None) -> float:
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


def _estimate_gradient_warp(
    orig_rgb: np.ndarray,
    rend_rgb: np.ndarray,
) -> tuple[np.ndarray | None, float, np.ndarray | None, np.ndarray | None, np.ndarray | None, float, float]:
    """Estimate full-frame warp using Sobel-edge ECC with automatic structural-inlier masking.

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

    ga = _gradient_magnitude_f32(orig_g)
    gb = _gradient_magnitude_f32(rend_g)
    if float(ga.std()) < 0.01 or float(gb.std()) < 0.01:
        return None, -1.0, ga, gb, None, sx_ratio, sy_ratio

    max_affine_shift = min(28.0, max(12.0, max(h, w) * 0.028))
    max_shift_s = max_affine_shift * max(sx_ratio, sy_ratio)
    hann = cv2.createHanningWindow((sw, sh), cv2.CV_32F)
    (dx_s, dy_s), resp = cv2.phaseCorrelate((ga - float(ga.mean())) * hann, (gb - float(gb.mean())) * hann)
    if resp < 0.12 or math.hypot(dx_s, dy_s) > max_shift_s:
        dx_s, dy_s = 0.0, 0.0

    # Pass 1: coarse global Sobel translation
    warp_t = np.array([[1.0, 0.0, float(dx_s)], [0.0, 1.0, float(dy_s)]], dtype=np.float32)
    criteria_p1 = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 60, 1e-5)
    try:
        cc_t, warp_t = cv2.findTransformECC(ga, gb, warp_t, cv2.MOTION_TRANSLATION, criteria_p1, None, 5)
    except cv2.error:
        return None, -1.0, ga, gb, None, sx_ratio, sy_ratio
    if not math.isfinite(float(cc_t)) or float(cc_t) < 0.45:
        return None, -1.0, ga, gb, None, sx_ratio, sy_ratio

    # Build structural-inlier mask excluding replaced sky / heavily altered regions
    gb_shifted = cv2.warpAffine(
        gb,
        warp_t,
        (sw, sh),
        flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
        borderMode=cv2.BORDER_REFLECT_101,
    )
    inlier_mask = _structural_inlier_mask(ga, gb_shifted)

    # Pass 2: refine translation + affine strictly inside inlier_mask when available
    criteria_p2 = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 80, 1e-5)
    if inlier_mask is not None:
        try:
            cc_t2, warp_t2 = cv2.findTransformECC(
                ga, gb, warp_t.copy(), cv2.MOTION_TRANSLATION, criteria_p2, inlier_mask, 5
            )
            if math.isfinite(float(cc_t2)) and float(cc_t2) >= 0.45:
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
            ga, gb, warp_t.copy(), cv2.MOTION_AFFINE, criteria_p2, inlier_mask, 5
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
            and float(cc_a) >= 0.50
            and float(cc_a) >= float(cc_t) + 0.002
            and np.all(np.isfinite(full_a))
            and abs(float(full_a[0, 0]) - 1.0) <= 0.03
            and abs(float(full_a[1, 1]) - 1.0) <= 0.03
            and abs(float(full_a[0, 1])) <= 0.01
            and abs(float(full_a[1, 0])) <= 0.01
            and _max_corner_displacement(full_a, w, h) <= max_affine_shift
        ):
            full_warp = full_a
            best_score = float(cc_a)
    except cv2.error:
        pass

    return full_warp, best_score, ga, gb, inlier_mask, sx_ratio, sy_ratio


def _align_fullframe_gradient_fallback(orig_rgb: np.ndarray, rend_rgb: np.ndarray) -> tuple[np.ndarray, bool]:
    """Recover full-frame drift across severe relighting/season inversions via Sobel-edge ECC."""
    h, w = orig_rgb.shape[:2]
    max_affine_shift = min(28.0, max(12.0, max(h, w) * 0.028))
    full_warp, _score, _ga, _gb, _mask, _sx, _sy = _estimate_gradient_warp(orig_rgb, rend_rgb)
    if full_warp is None:
        return rend_rgb, False

    max_corner_shift = _max_corner_displacement(full_warp, w, h)
    if max_corner_shift < 0.25 or max_corner_shift > max_affine_shift:
        return rend_rgb, False

    warped = cv2.warpAffine(
        rend_rgb,
        full_warp,
        (w, h),
        flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP,
        borderMode=cv2.BORDER_REFLECT_101,
    )
    return warped, True


def _align_fullframe_fallbacks(orig_rgb: np.ndarray, rend_rgb: np.ndarray) -> tuple[np.ndarray, bool]:
    warped, ok = _align_fullframe_gradient_fallback(orig_rgb, rend_rgb)
    if ok:
        return warped, True
    return _align_fullframe_sift_fallback(orig_rgb, rend_rgb)


def _align_fullframe_to_original(orig_rgb: np.ndarray, rend_rgb: np.ndarray) -> tuple[np.ndarray, bool]:
    """Recover small global (dx, dy) and micro-scale diffusion drift on unmasked full-frame edits."""
    h, w = orig_rgb.shape[:2]
    if h < 16 or w < 16:
        return rend_rgb, False

    scale = min(1.0, 1408.0 / max(1, h, w))
    sw = max(16, int(round(w * scale)))
    sh = max(16, int(round(h * scale)))
    sx_ratio = sw / float(w)
    sy_ratio = sh / float(h)

    orig_g = cv2.cvtColor(orig_rgb, cv2.COLOR_RGB2GRAY)
    rend_g = cv2.cvtColor(rend_rgb, cv2.COLOR_RGB2GRAY)
    if sw != w or sh != h:
        orig_g = cv2.resize(orig_g, (sw, sh), interpolation=cv2.INTER_AREA)
        rend_g = cv2.resize(rend_g, (sw, sh), interpolation=cv2.INTER_AREA)

    og_f = orig_g.astype(np.float32)
    rg_f = rend_g.astype(np.float32)
    if float(og_f.std()) < 2.0 or float(rg_f.std()) < 2.0:
        return rend_rgb, False

    og_z = (og_f - float(og_f.mean())).astype(np.float32)
    rg_z = (rg_f - float(rg_f.mean())).astype(np.float32)
    hann = cv2.createHanningWindow((sw, sh), cv2.CV_32F)
    (dx_s, dy_s), resp = cv2.phaseCorrelate(og_z * hann, rg_z * hann)

    max_shift_full = min(24.0, max(8.0, max(h, w) * 0.024))
    max_shift_s = max_shift_full * max(sx_ratio, sy_ratio)
    if resp < 0.15 or math.hypot(dx_s, dy_s) > max_shift_s:
        dx_s, dy_s = 0.0, 0.0

    warp_t = np.array([[1.0, 0.0, float(dx_s)], [0.0, 1.0, float(dy_s)]], dtype=np.float32)
    criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 60, 1e-5)
    ecc_ok = False
    cc_t = 0.0
    try:
        cc_t, warp_t = cv2.findTransformECC(og_f, rg_f, warp_t, cv2.MOTION_TRANSLATION, criteria)
        if not math.isfinite(float(cc_t)) or float(cc_t) < 0.45:
            return _align_fullframe_fallbacks(orig_rgb, rend_rgb)
        ecc_ok = True
        full_warp = np.array(
            [[1.0, 0.0, float(warp_t[0, 2]) / sx_ratio], [0.0, 1.0, float(warp_t[1, 2]) / sy_ratio]],
            dtype=np.float32,
        )
    except cv2.error:
        if resp >= 0.30 and 0.0 < math.hypot(dx_s, dy_s) <= max_shift_s:
            full_warp = np.array(
                [[1.0, 0.0, float(dx_s) / sx_ratio], [0.0, 1.0, float(dy_s) / sy_ratio]],
                dtype=np.float32,
            )
        else:
            return _align_fullframe_fallbacks(orig_rgb, rend_rgb)

    if ecc_ok and float(cc_t) >= 0.55:
        warp_a = warp_t.copy()
        try:
            cc_a, warp_a = cv2.findTransformECC(og_f, rg_f, warp_a, cv2.MOTION_AFFINE, criteria)
            full_a = np.array(
                [
                    [float(warp_a[0, 0]), float(warp_a[0, 1]) * (sy_ratio / sx_ratio), float(warp_a[0, 2]) / sx_ratio],
                    [float(warp_a[1, 0]) * (sx_ratio / sy_ratio), float(warp_a[1, 1]), float(warp_a[1, 2]) / sy_ratio],
                ],
                dtype=np.float32,
            )
            if (
                math.isfinite(float(cc_a))
                and float(cc_a) >= 0.65
                and float(cc_a) >= float(cc_t) - 0.01
                and np.all(np.isfinite(full_a))
                and abs(float(full_a[0, 0]) - 1.0) <= 0.025
                and abs(float(full_a[1, 1]) - 1.0) <= 0.025
                and abs(float(full_a[0, 1])) <= 0.008
                and abs(float(full_a[1, 0])) <= 0.008
                and _max_corner_displacement(full_a, w, h) <= max_shift_full
            ):
                full_warp = full_a
        except cv2.error:
            pass

    # Under relighting, sky replacement, or season shifts, compare grayscale warp against
    # structural-inlier Sobel ECC and pick whichever aligns stable gradients better.
    max_allowed_shift = max_shift_full
    if float(cc_t) < 0.88:
        grad_warp, _grad_score, ga, gb, inlier_mask, gsx, gsy = _estimate_gradient_warp(orig_rgb, rend_rgb)
        if grad_warp is not None and ga is not None and gb is not None:
            gh, gw = ga.shape[:2]
            max_affine_shift = min(28.0, max(12.0, max(h, w) * 0.028))
            if _max_corner_displacement(grad_warp, w, h) <= max_affine_shift:
                gray_s = np.array(
                    [
                        [float(full_warp[0, 0]), float(full_warp[0, 1]) * (gsx / gsy), float(full_warp[0, 2]) * gsx],
                        [float(full_warp[1, 0]) * (gsy / gsx), float(full_warp[1, 1]), float(full_warp[1, 2]) * gsy],
                    ],
                    dtype=np.float32,
                )
                grad_s = np.array(
                    [
                        [float(grad_warp[0, 0]), float(grad_warp[0, 1]) * (gsx / gsy), float(grad_warp[0, 2]) * gsx],
                        [float(grad_warp[1, 0]) * (gsy / gsx), float(grad_warp[1, 1]), float(grad_warp[1, 2]) * gsy],
                    ],
                    dtype=np.float32,
                )
                gb_gray = cv2.warpAffine(
                    gb, gray_s, (gw, gh), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REFLECT_101
                )
                gb_grad = cv2.warpAffine(
                    gb, grad_s, (gw, gh), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REFLECT_101
                )
                r_gray = _pearson_corr_masked(ga, gb_gray, inlier_mask)
                r_grad = _pearson_corr_masked(ga, gb_grad, inlier_mask)
                if r_grad > r_gray:
                    full_warp = grad_warp
                    max_allowed_shift = max_affine_shift

    max_corner_shift = _max_corner_displacement(full_warp, w, h)
    if max_corner_shift < 0.15:
        return rend_rgb, False
    if max_corner_shift > max_allowed_shift:
        return _align_fullframe_fallbacks(orig_rgb, rend_rgb)

    warped = cv2.warpAffine(
        rend_rgb,
        full_warp,
        (w, h),
        flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP,
        borderMode=cv2.BORDER_REFLECT_101,
    )
    return warped, True


def apply_fullframe_align(
    rendered_path: str,
    orig_path: str,
    *,
    preserve_aspect: bool = True,
    out_dir: str | Path | None = None,
) -> str:
    """Restore original aspect ratio (if rounded to /32) and remove small (dx, dy) drift."""
    if not orig_path or not os.path.isfile(orig_path) or not rendered_path or not os.path.isfile(rendered_path):
        return rendered_path

    orig_im = _open_oriented(orig_path)
    rend_im = _open_oriented(rendered_path)
    try:
        orig_rgb = orig_im.convert("RGB")
        rend_rgb = rend_im.convert("RGB")
        target_size = _preserve_orig_aspect_size(orig_rgb.size, rend_rgb.size) if preserve_aspect else rend_rgb.size
        did_resize = rend_rgb.size != target_size
        if did_resize:
            rend_rgb = rend_rgb.resize(target_size, Image.Resampling.LANCZOS)
        orig_cmp = orig_rgb.resize(target_size, Image.Resampling.LANCZOS) if orig_rgb.size != target_size else orig_rgb
        aligned_arr, did_warp = _align_fullframe_to_original(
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


def apply_masked_composite(
    rendered_path: str,
    composite_ctx: dict[str, Any],
    out_dir: str | Path | None = None,
) -> str:
    """Composite a full-frame masked render onto the original image with alignment and tone matching."""
    orig_path = composite_ctx.get("orig_path")
    mask_path = composite_ctx.get("mask_path")
    if not orig_path or not mask_path or not os.path.isfile(orig_path) or not os.path.isfile(mask_path):
        return rendered_path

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
            if rend_rgb.size != target_size:
                rend_rgb = rend_rgb.resize(target_size, Image.Resampling.LANCZOS)
        w, h = orig_rgb.size
        if mask_l.size != (w, h):
            mask_l = mask_l.resize((w, h), Image.Resampling.BILINEAR)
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
            mask_path = mask_to_binary(raw_mask_path, bin_target)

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
    feathering = _safe_float(params.get("feathering", 4.0), 4.0, 1.0, 6.0)
    cfg_scale = round(_safe_float(params.get("cfg", 1.0), 1.0, 1.0, 5.0), 2)

    upscale_flag = False if is_t2i_only else _safe_bool(params.get("upscale"), False)
    upscale_method = str(params.get("upscale_method") or "lanczos").strip().lower()
    if upscale_method not in ("lanczos", "ultrasharp"):
        upscale_method = "lanczos"

    lora_name = _norm_lora(params.get("lora"))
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

    # Target render size + per-ref sizes + upscale size
    up_size: tuple[int, int] | None = None
    ref_sizes: list[tuple[int, int]] | None = None
    if work_paths:
        width, height = comfy.fit_size(work_paths[0], resolution=res_preset)
        if crop_ctx and width * height < 512 * 512:
            boost = min(2.0, math.sqrt((512.0 * 512.0) / max(1, width * height)), 768.0 / max(1, width, height))
            if boost > 1.0:
                width = max(256, min(768, round(width * boost / 32) * 32))
                height = max(256, min(768, round(height * boost / 32) * 32))
        ref_sizes = [(width, height)] + [
            comfy.fit_size(p, resolution=res_preset) for p in work_paths[1:]
        ]
        if upscale_flag:
            ref_im = _open_oriented(work_paths[0])
            try:
                up_size = ref_im.size
            finally:
                ref_im.close()
            if crop_ctx and up_size[0] <= width and up_size[1] <= height:
                up_size = None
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
        for p in work_paths:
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
        wf_mask_name = None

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
            upscale=up_size,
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
        "up_size": list(up_size) if up_size else None,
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
    if ctx.get("up_size"):
        try:
            raw_dl = comfy.grab_image(entry, "24")
        except Exception as exc:
            print(f"[PIPELINE] raw render grab warning: {exc}", flush=True)

    stitched_path: str | None = None
    stitched_raw_path: str | None = None
    final_out_path = out_dl
    final_raw_path = raw_dl
    crop_ctx = ctx.get("crop_ctx")
    composite_ctx = ctx.get("composite_ctx")
    try:
        if crop_ctx:
            try:
                stitched_path = apply_crop_stitch(out_dl, crop_ctx)
                final_out_path = stitched_path
            except Exception as exc:
                print(f"[PIPELINE] crop stitch warning (falling back to simple paste): {exc}", flush=True)
                try:
                    fallback_path = _fallback_crop_paste(out_dl, crop_ctx)
                    if fallback_path != out_dl:
                        stitched_path = fallback_path
                        final_out_path = stitched_path
                except Exception as fb_exc:
                    print(f"[PIPELINE] fallback crop paste warning: {fb_exc}", flush=True)
                    final_out_path = out_dl
            if raw_dl:
                try:
                    stitched_raw_path = apply_crop_stitch(raw_dl, crop_ctx)
                    final_raw_path = stitched_raw_path
                except Exception as exc:
                    print(f"[PIPELINE] raw crop stitch warning: {exc}", flush=True)
        elif composite_ctx:
            try:
                stitched_path = apply_masked_composite(out_dl, composite_ctx)
                final_out_path = stitched_path
            except Exception as exc:
                print(f"[PIPELINE] masked composite warning (falling back to raw render): {exc}", flush=True)
                final_out_path = out_dl
            if raw_dl:
                try:
                    raw_ctx = dict(composite_ctx)
                    raw_ctx["up_size"] = None
                    stitched_raw_path = apply_masked_composite(raw_dl, raw_ctx)
                    final_raw_path = stitched_raw_path
                except Exception as exc:
                    print(f"[PIPELINE] raw composite warning: {exc}", flush=True)
        elif ctx.get("original_ref_path"):
            orig_ref = str(ctx["original_ref_path"])
            try:
                aligned_out = apply_fullframe_align(
                    out_dl,
                    orig_ref,
                    preserve_aspect=not bool(ctx.get("up_size")),
                )
                if aligned_out != out_dl:
                    stitched_path = aligned_out
                    final_out_path = stitched_path
            except Exception as exc:
                print(f"[PIPELINE] fullframe align warning: {exc}", flush=True)
            if raw_dl:
                try:
                    aligned_raw = apply_fullframe_align(
                        raw_dl,
                        orig_ref,
                        preserve_aspect=True,
                    )
                    if aligned_raw != raw_dl:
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
        for tmp_p in (out_dl, raw_dl, stitched_path, stitched_raw_path):
            if tmp_p and os.path.isfile(tmp_p):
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
        "feathering": _safe_float(norm.get("feathering", 4.0), 4.0, 1.0, 6.0),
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
