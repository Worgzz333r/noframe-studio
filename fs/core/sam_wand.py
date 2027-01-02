# -*- coding: utf-8 -*-
"""CPU ONNX SAM 2.1 (Base+ / Tiny) backend for Smart Magic Wand."""
from __future__ import annotations

import gc
import io
import logging
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageOps

from fs.core import config

log = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
_CANDIDATES: list[tuple[str, Path]] = [
    ("sam2.1-base-plus", ROOT_DIR / "models" / "sam2_base_plus"),
    ("sam2.1-tiny", ROOT_DIR / "models" / "sam2"),
]

_INPUT_SIZE = 1024
_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(1, 3, 1, 1)
_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(1, 3, 1, 1)
_MAX_CACHED_IMAGES = 3
IDLE_UNLOAD_SECONDS = 180.0

_session_lock = threading.RLock()
_load_cond = threading.Condition(_session_lock)
_loading: bool = False
_encoder_sess: Any = None
_decoder_sess: Any = None
_active_model_name: str | None = None
_session_gen: int = 0
_active_ops: int = 0
_pending_unload: bool = False
_idle_timer: threading.Timer | None = None
_last_used_at: float = 0.0

_cache_lock = threading.Lock()
_emb_cache: OrderedDict[str, tuple[int, int, int, tuple[np.ndarray, np.ndarray, np.ndarray]]] = OrderedDict()


def _has_model_files(model_dir: Path) -> bool:
    onnx_dir = model_dir / "onnx"
    required = (
        onnx_dir / "vision_encoder.onnx",
        onnx_dir / "vision_encoder.onnx_data",
        onnx_dir / "prompt_encoder_mask_decoder.onnx",
        onnx_dir / "prompt_encoder_mask_decoder.onnx_data",
    )
    try:
        return all(p.is_file() and p.stat().st_size > 0 for p in required)
    except OSError:
        return False


def _resolve_model_dir() -> tuple[str, Path] | None:
    pref = (os.environ.get("FS_SAM_VARIANT") or config.sam_variant() or "auto").strip().lower().replace("_", "-")
    if pref == "off":
        return None
    if pref in ("sam2.1-tiny", "tiny"):
        tiny_dir = ROOT_DIR / "models" / "sam2"
        return ("sam2.1-tiny", tiny_dir) if _has_model_files(tiny_dir) else None
    if pref in ("sam2.1-base-plus", "base-plus", "base"):
        base_dir = ROOT_DIR / "models" / "sam2_base_plus"
        return ("sam2.1-base-plus", base_dir) if _has_model_files(base_dir) else None
    for name, model_dir in _CANDIDATES:
        if _has_model_files(model_dir):
            return name, model_dir
    return None


def list_installed_variants() -> dict[str, dict[str, Any]]:
    """Return installation status and disk size for each supported SAM 2.1 variant."""
    out: dict[str, dict[str, Any]] = {}
    for name, model_dir in _CANDIDATES:
        installed = _has_model_files(model_dir)
        size_b = 0
        if model_dir.is_dir():
            for root, dirs, files in os.walk(model_dir):
                dirs[:] = [d for d in dirs if d != ".cache"]
                for fname in files:
                    if fname.lower().endswith(".part"):
                        continue
                    try:
                        size_b += os.path.getsize(os.path.join(root, fname))
                    except OSError:
                        pass
        out[name] = {"installed": installed, "size_bytes": size_b, "dir": str(model_dir)}
    return out


def _cancel_idle_timer_locked() -> None:
    global _idle_timer
    timer = _idle_timer
    _idle_timer = None
    if timer is not None:
        timer.cancel()


def _schedule_idle_unload_locked(delay: float | None = None) -> None:
    global _idle_timer
    _cancel_idle_timer_locked()
    if not config.sam_auto_unload():
        return
    if _encoder_sess is None and _decoder_sess is None:
        return
    wait_s = IDLE_UNLOAD_SECONDS if delay is None else float(delay)
    timer = threading.Timer(wait_s, lambda: unload_if_unused(min_idle_s=max(0.0, wait_s - 0.5)))
    timer.daemon = True
    _idle_timer = timer
    timer.start()


def _reset_sessions_locked() -> None:
    global _encoder_sess, _decoder_sess, _active_model_name, _session_gen, _pending_unload, _last_used_at
    _cancel_idle_timer_locked()
    _encoder_sess = None
    _decoder_sess = None
    _active_model_name = None
    _pending_unload = False
    _last_used_at = 0.0
    _session_gen += 1
    with _cache_lock:
        _emb_cache.clear()


def reset_sessions() -> None:
    """Unload cached ONNX Runtime sessions and image embeddings so variant switches take effect."""
    with _session_lock:
        _reset_sessions_locked()
    gc.collect()


def unload_if_unused(min_idle_s: float = 0.0) -> bool:
    """Unload SAM 2.1 ONNX sessions immediately if idle, or defer until active ops finish."""
    global _pending_unload
    with _session_lock:
        if _encoder_sess is None and _decoder_sess is None and not _loading:
            _cancel_idle_timer_locked()
            _pending_unload = False
            return False
        if _active_ops > 0 or _loading:
            _cancel_idle_timer_locked()
            _pending_unload = True
            return False
        if min_idle_s > 0.0 and _last_used_at > 0.0:
            idle_for = time.monotonic() - _last_used_at
            if idle_for < min_idle_s:
                _schedule_idle_unload_locked(max(1.0, min_idle_s - idle_for))
                return False
        _reset_sessions_locked()
    gc.collect()
    return True


def active_model_name() -> str | None:
    """Return the active (loaded or preferred available) SAM 2.1 variant name."""
    with _session_lock:
        if _active_model_name is not None:
            return _active_model_name
    resolved = _resolve_model_dir()
    return resolved[0] if resolved else None


def is_sam_available() -> bool:
    """Return True if SAM 2.1 ONNX model and external weight files exist on disk."""
    return _resolve_model_dir() is not None


def is_sam_loaded() -> bool:
    """Return True if ONNX Runtime sessions are initialized in memory."""
    with _session_lock:
        return _encoder_sess is not None and _decoder_sess is not None


def _ensure_sessions() -> tuple[Any, Any, int]:
    global _encoder_sess, _decoder_sess, _active_model_name, _loading
    while True:
        with _load_cond:
            if _encoder_sess is not None and _decoder_sess is not None:
                return _encoder_sess, _decoder_sess, _session_gen
            if _loading:
                _load_cond.wait()
                continue
            resolved = _resolve_model_dir()
            if resolved is None:
                raise RuntimeError("SAM 2.1 ONNX model files are not available")
            name, model_dir = resolved
            start_gen = _session_gen
            _loading = True
            break

    onnx_dir = model_dir / "onnx"
    try:
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        providers = ["CPUExecutionProvider"]
        enc = ort.InferenceSession(str(onnx_dir / "vision_encoder.onnx"), sess_options=opts, providers=providers)
        dec = ort.InferenceSession(str(onnx_dir / "prompt_encoder_mask_decoder.onnx"), sess_options=opts, providers=providers)
        with _load_cond:
            _loading = False
            _load_cond.notify_all()
            if _session_gen != start_gen:
                raise RuntimeError("SAM model changed during loading — please retry")
            _encoder_sess = enc
            _decoder_sess = dec
            _active_model_name = name
            return enc, dec, _session_gen
    except BaseException:
        with _load_cond:
            if _loading:
                _loading = False
                _load_cond.notify_all()
        raise


def preload_async() -> None:
    """Warm up SAM 2.1 ONNX sessions in a background daemon thread without blocking startup."""
    if config.sam_auto_unload() or not is_sam_available() or is_sam_loaded():
        return

    def _bg() -> None:
        global _pending_unload
        try:
            _ensure_sessions()
            if config.sam_auto_unload():
                unload_if_unused()
                return
            with _session_lock:
                if _active_ops == 0:
                    _pending_unload = False
            log.info("SAM (%s) ONNX sessions preloaded on CPU", _active_model_name or "unknown")
        except Exception as exc:
            log.warning("SAM 2.1 preload failed: %s", exc)

    t = threading.Thread(target=_bg, name="sam2-preload", daemon=True)
    t.start()


def encode_image(image_bytes: bytes, image_key: str, orig_w: int = 0, orig_h: int = 0) -> dict[str, Any]:
    """Encode image into SAM 2.1 embeddings and store in LRU cache."""
    if not image_key or len(image_key) > 128:
        raise ValueError("image_key must be 1..128 characters")
    if orig_w < 0 or orig_h < 0 or orig_w > 8192 or orig_h > 8192:
        raise ValueError("orig_w and orig_h must be within 0..8192")

    global _active_ops, _pending_unload, _last_used_at
    with _session_lock:
        cur_gen = _session_gen
    cached_dims: tuple[int, int] | None = None
    with _cache_lock:
        if image_key in _emb_cache:
            w, h, emb_gen, _ = _emb_cache[image_key]
            if emb_gen == cur_gen:
                _emb_cache.move_to_end(image_key)
                cached_dims = (w, h)
            else:
                _emb_cache.pop(image_key, None)
    if cached_dims is not None:
        with _session_lock:
            _last_used_at = time.monotonic()
            _schedule_idle_unload_locked()
        return {"ok": True, "image_key": image_key, "w": cached_dims[0], "h": cached_dims[1], "cached": True}

    with Image.open(io.BytesIO(image_bytes)) as im:
        raw_w, raw_h = im.size
        if raw_w <= 0 or raw_h <= 0 or raw_w > 8192 or raw_h > 8192:
            raise ValueError("Image dimensions must be within 1..8192")
        im.load()
        oriented = ImageOps.exif_transpose(im)
        rgb = oriented.convert("RGB")
        src_w, src_h = rgb.size
        target_w = orig_w if orig_w > 0 else src_w
        target_h = orig_h if orig_h > 0 else src_h
        if target_w <= 0 or target_h <= 0 or target_w > 8192 or target_h > 8192:
            raise ValueError("Image dimensions must be within 1..8192")
        if src_w != _INPUT_SIZE or src_h != _INPUT_SIZE:
            rgb = rgb.resize((_INPUT_SIZE, _INPUT_SIZE), Image.Resampling.BILINEAR)
        arr = np.asarray(rgb, dtype=np.float32) / 255.0

    # HWC -> NCHW + ImageNet normalize
    nchw = np.transpose(arr, (2, 0, 1))[None, ...]
    pixel_values = np.ascontiguousarray((nchw - _MEAN) / _STD, dtype=np.float32)

    encode_ok = False
    with _session_lock:
        _cancel_idle_timer_locked()
        _active_ops += 1
        _last_used_at = time.monotonic()
    try:
        enc, _, gen = _ensure_sessions()
        embs = enc.run(None, {"pixel_values": pixel_values})
        emb_tuple = (embs[0], embs[1], embs[2])

        with _session_lock:
            if _session_gen != gen:
                raise RuntimeError("SAM model changed during encoding — please retry")
            with _cache_lock:
                _emb_cache[image_key] = (target_w, target_h, gen, emb_tuple)
                _emb_cache.move_to_end(image_key)
                while len(_emb_cache) > _MAX_CACHED_IMAGES:
                    _emb_cache.popitem(last=False)
        encode_ok = True
    finally:
        did_unload = False
        with _session_lock:
            _last_used_at = time.monotonic()
            _active_ops = max(0, _active_ops - 1)
            if _active_ops == 0:
                was_pending = _pending_unload
                _pending_unload = False
                if was_pending and not encode_ok and config.sam_auto_unload():
                    _reset_sessions_locked()
                    did_unload = True
                elif _encoder_sess is not None or _decoder_sess is not None:
                    _schedule_idle_unload_locked(15.0 if was_pending else None)
        if did_unload:
            gc.collect()

    return {"ok": True, "image_key": image_key, "w": target_w, "h": target_h, "cached": False}


def _clean_logits_256(
    logits_256: np.ndarray,
    points: list[tuple[float, float, int]],
    orig_w: int,
    orig_h: int,
) -> np.ndarray:
    """Remove tiny disconnected islands and fill small internal holes on 256x256 SAM logits."""
    logits = logits_256.copy()
    bin_mask = (logits > 0.0).astype(np.uint8)
    if not np.any(bin_mask):
        return logits

    sx = 256.0 / max(1, orig_w)
    sy = 256.0 / max(1, orig_h)
    pos_pts: list[tuple[int, int]] = []
    neg_pts: list[tuple[int, int]] = []
    for x, y, lbl in points:
        px = int(np.clip(x * sx, 0, 255))
        py = int(np.clip(y * sy, 0, 255))
        if lbl > 0:
            pos_pts.append((px, py))
        else:
            neg_pts.append((px, py))

    # 1. Remove small disconnected islands unless they contain a positive prompt point
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(bin_mask, connectivity=8)
    if num_labels > 2:
        areas = stats[1:, cv2.CC_STAT_AREA]
        max_area = int(areas.max()) if len(areas) else 0
        min_keep = max(16, int(max_area * 0.02))
        kept_labels = {int(labels[py, px]) for px, py in pos_pts if labels[py, px] > 0}
        for c in range(1, num_labels):
            area = int(stats[c, cv2.CC_STAT_AREA])
            if area < min_keep and c not in kept_labels:
                mask_c = labels == c
                logits[mask_c] = np.minimum(logits[mask_c], -2.0)
                bin_mask[mask_c] = 0

    # 2. Fill small internal holes that don't touch image borders or contain negative points
    fg_area = int(bin_mask.sum())
    if fg_area > 0:
        bg_mask = (1 - bin_mask).astype(np.uint8)
        bg_num, bg_labels, bg_stats, _ = cv2.connectedComponentsWithStats(bg_mask, connectivity=8)
        if bg_num > 1:
            max_hole = max(64, int(fg_area * 0.03))
            neg_labels = {int(bg_labels[py, px]) for px, py in neg_pts if bg_labels[py, px] > 0}
            for c in range(1, bg_num):
                if c in neg_labels:
                    continue
                left = int(bg_stats[c, cv2.CC_STAT_LEFT])
                top = int(bg_stats[c, cv2.CC_STAT_TOP])
                width = int(bg_stats[c, cv2.CC_STAT_WIDTH])
                height = int(bg_stats[c, cv2.CC_STAT_HEIGHT])
                if left == 0 or top == 0 or left + width >= 256 or top + height >= 256:
                    continue
                area = int(bg_stats[c, cv2.CC_STAT_AREA])
                if area <= max_hole:
                    hole_c = bg_labels == c
                    logits[hole_c] = np.maximum(logits[hole_c], 2.0)
                    bin_mask[hole_c] = 1

    # 3. Clamp distant sub-zero background logits so bicubic upscale never produces ghost alpha specks
    near_fg = cv2.dilate(bin_mask, np.ones((3, 3), dtype=np.uint8)) > 0
    logits[~near_fg] = np.minimum(logits[~near_fg], -2.0)

    return logits


def segment_prompt(
    image_key: str,
    points: list[tuple[float, float, int]] | None = None,
    box: tuple[float, float, float, float] | None = None,
    level: str = "auto",
    clean: bool = True,
) -> dict[str, Any] | None:
    """Run SAM 2.1 mask decoder for multi-point and/or box prompts; return tight PNG patch or None."""
    pts_list = list(points) if points else []
    norm_box: tuple[float, float, float, float] | None = None
    if box is not None:
        if len(box) != 4:
            raise ValueError("box must have 4 coordinates")
        x1, y1, x2, y2 = (float(box[0]), float(box[1]), float(box[2]), float(box[3]))
        bx1, bx2 = min(x1, x2), max(x1, x2)
        by1, by2 = min(y1, y2), max(y1, y2)
        if bx2 > bx1 and by2 > by1:
            norm_box = (bx1, by1, bx2, by2)
        elif not pts_list:
            raise ValueError("box must have non-zero width and height")

    if not pts_list and norm_box is None:
        raise ValueError("At least one point or a valid box is required")

    with _cache_lock:
        entry = _emb_cache.get(image_key)
        if entry is None:
            raise KeyError(image_key)
        _emb_cache.move_to_end(image_key)
        orig_w, orig_h, emb_gen, embs = entry

    sx = _INPUT_SIZE / max(1, orig_w)
    sy = _INPUT_SIZE / max(1, orig_h)

    if pts_list:
        scaled_pts = [
            [
                float(np.clip(x * sx, 0.0, _INPUT_SIZE - 1.0)),
                float(np.clip(y * sy, 0.0, _INPUT_SIZE - 1.0)),
            ]
            for x, y, _ in pts_list
        ]
        scaled_lbls = [1 if int(lbl) > 0 else 0 for _, _, lbl in pts_list]
        pts = np.array([[scaled_pts]], dtype=np.float32)
        lbls = np.array([[scaled_lbls]], dtype=np.int64)
    else:
        pts = np.zeros((1, 1, 0, 2), dtype=np.float32)
        lbls = np.zeros((1, 1, 0), dtype=np.int64)

    if norm_box is not None:
        bx1 = float(np.clip(norm_box[0] * sx, 0.0, _INPUT_SIZE - 1.0))
        by1 = float(np.clip(norm_box[1] * sy, 0.0, _INPUT_SIZE - 1.0))
        bx2 = float(np.clip(norm_box[2] * sx, 0.0, _INPUT_SIZE - 1.0))
        by2 = float(np.clip(norm_box[3] * sy, 0.0, _INPUT_SIZE - 1.0))
        boxes = np.array([[[bx1, by1, bx2, by2]]], dtype=np.float32)
    else:
        boxes = np.zeros((1, 0, 4), dtype=np.float32)

    global _active_ops, _pending_unload, _last_used_at
    with _session_lock:
        _cancel_idle_timer_locked()
        _active_ops += 1
        _last_used_at = time.monotonic()
    try:
        _, dec, cur_gen = _ensure_sessions()
        if emb_gen != cur_gen:
            with _cache_lock:
                cur_entry = _emb_cache.get(image_key)
                if cur_entry is not None and cur_entry[2] == emb_gen:
                    _emb_cache.pop(image_key, None)
            raise KeyError(image_key)
        iou_scores, pred_masks, _ = dec.run(
            None,
            {
                "input_points": pts,
                "input_labels": lbls,
                "input_boxes": boxes,
                "image_embeddings.0": embs[0],
                "image_embeddings.1": embs[1],
                "image_embeddings.2": embs[2],
            },
        )
    finally:
        did_unload = False
        with _session_lock:
            _last_used_at = time.monotonic()
            _active_ops = max(0, _active_ops - 1)
            if _active_ops == 0:
                was_pending = _pending_unload
                _pending_unload = False
                if was_pending and config.sam_auto_unload():
                    _reset_sessions_locked()
                    did_unload = True
                elif _encoder_sess is not None or _decoder_sess is not None:
                    _schedule_idle_unload_locked()
        if did_unload:
            gc.collect()

    masks_3 = pred_masks[0, 0]
    areas = [int((masks_3[i] > 0.0).sum()) for i in range(3)]
    order = sorted(range(3), key=lambda i: (areas[i], -float(iou_scores[0, 0, i])))
    level_names = ("s", "m", "l")
    lvl = (level or "auto").lower()

    if lvl in level_names:
        pos = level_names.index(lvl)
        best_idx = order[pos]
        resolved_level = lvl
    else:
        if pts_list:
            sx256 = 256.0 / max(1, orig_w)
            sy256 = 256.0 / max(1, orig_h)
            pts_256 = [
                (
                    int(np.clip(x * sx256, 0, 255)),
                    int(np.clip(y * sy256, 0, 255)),
                    1 if int(lbl) > 0 else 0,
                )
                for x, y, lbl in pts_list
            ]
            sat_counts = [
                sum(1 for px, py, lbl in pts_256 if (masks_3[i, py, px] > 0.0) == (lbl > 0))
                for i in range(3)
            ]
            best_idx = max(range(3), key=lambda i: (sat_counts[i], float(iou_scores[0, 0, i])))
        else:
            best_idx = int(np.argmax(iou_scores[0, 0]))
        resolved_level = level_names[order.index(best_idx)]

    logits_256 = masks_3[best_idx]
    if clean:
        logits_256 = _clean_logits_256(logits_256, pts_list, orig_w, orig_h)

    logits_full = cv2.resize(logits_256, (orig_w, orig_h), interpolation=cv2.INTER_CUBIC)

    # Crisp anti-aliased boundary centered at logit=0 (alpha=128 at logit=0);
    # drop faint outer halo (<64, logit < -0.15) so downstream mask export stays tight to the object.
    alpha_full = np.clip((logits_full + 0.30) * (255.0 / 0.60), 0.0, 255.0).astype(np.uint8)
    alpha_full[alpha_full < 64] = 0
    ys, xs = np.nonzero(alpha_full > 0)
    if len(xs) == 0:
        return None

    x0, x1 = int(xs.min()), int(xs.max()) + 1
    y0, y1 = int(ys.min()), int(ys.max()) + 1
    patch = alpha_full[y0:y1, x0:x1]

    ok, encoded = cv2.imencode(".png", patch)
    if not ok:
        raise RuntimeError("Failed to encode mask patch PNG")

    return {
        "x": x0,
        "y": y0,
        "w": x1 - x0,
        "h": y1 - y0,
        "png_bytes": encoded.tobytes(),
        "level": resolved_level,
    }


def segment_point(image_key: str, x: float, y: float) -> dict[str, Any] | None:
    """Run SAM 2.1 mask decoder for a single foreground point; return tight PNG patch or None."""
    return segment_prompt(image_key, points=[(x, y, 1)])
