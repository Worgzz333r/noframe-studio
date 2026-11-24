# -*- coding: utf-8 -*-
"""NoFrame Studio — Qwen Edit generation pipeline (mask crop/stitch, enhance, submit, finish)."""
from __future__ import annotations

import os
import random
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageFile

from fs.core import comfy, enhancer, history as history_core, pills as pills_mod, sliders as sliders_mod

ImageFile.LOAD_TRUNCATED_IMAGES = True

AUTO_MAX_SIDE = 1024
RESOLUTION_PRESETS = ("auto", "1536", "1280", "1024", "896", "768", "640")
MASK_ALPHA_THRESHOLD = 8
MASK_MIN_PIXELS = 100


class JobInterruptedError(RuntimeError):
    """Raised when a job is stopped/interrupted by the user or ComfyUI."""


def _norm_lora(val: Any) -> str | None:
    s = str(val or "").strip()
    if not s or s.startswith("("):
        return None
    return s


def validate_mask_dimensions(image_path: str, mask_path: str) -> None:
    """Ensure uploaded mask matches base image pixel dimensions."""
    with Image.open(image_path) as im, Image.open(mask_path) as mk:
        if im.size != mk.size:
            raise ValueError(
                f"mask_size_mismatch: mask {mk.size[0]}x{mk.size[1]} != image {im.size[0]}x{im.size[1]}"
            )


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
        with Image.open(mask_source) as m:
            rgba = np.array(m.convert("RGBA"))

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


def resolve_max_side(resolution: Any, image_paths: list[str] | None = None) -> int:
    """Resolve resolution preset ('auto' / 'авто' / numeric) to a valid multiple-of-16 max_side."""
    raw = str(resolution or "auto").strip().lower()
    if raw in ("", "auto", "авто"):
        src_size = None
        if image_paths and os.path.isfile(image_paths[0]):
            with Image.open(image_paths[0]) as im:
                src_size = im.size
        longer = max(src_size) if src_size else AUTO_MAX_SIDE
        max_side_i = min(longer, AUTO_MAX_SIDE)
    else:
        try:
            max_side_i = int(float(raw))
        except (TypeError, ValueError):
            max_side_i = AUTO_MAX_SIDE
    max_side_i = max(256, min(2560, int(round(max_side_i / 16) * 16)))
    return max_side_i


def compute_resolution_preview(
    source_size: tuple[int, int] | None,
    resolution: Any = "auto",
) -> dict[str, Any]:
    """Calculate live render preview dimensions for UI display."""
    raw = str(resolution or "auto").strip().lower()
    if not source_size or source_size[0] <= 0 or source_size[1] <= 0:
        side = AUTO_MAX_SIDE if raw in ("", "auto", "авто") else resolve_max_side(raw, None)
        return {
            "source_w": 0,
            "source_h": 0,
            "render_w": side,
            "render_h": side,
            "text": f"Source: — → Qwen render: {side} × {side} px (t2i)",
        }

    sw, sh = int(source_size[0]), int(source_size[1])
    if raw in ("", "auto", "авто"):
        max_side = min(max(sw, sh), AUTO_MAX_SIDE)
    else:
        max_side = resolve_max_side(raw, None)
    scale = min(1.0, max_side / max(sw, sh))
    rw = max(256, round(sw * scale / 16) * 16)
    rh = max(256, round(sh * scale / 16) * 16)
    return {
        "source_w": sw,
        "source_h": sh,
        "render_w": rw,
        "render_h": rh,
        "text": f"Source: {sw} × {sh} px → Qwen render: {rw} × {rh} px",
    }


def prepare_masked_qwen_crop(
    image_path: str,
    mask_path: str,
    max_side: int,
    upscale: bool,
    work_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    """Prepare a local crop around the mask bbox and persist work_image for crash-safe stitching.

    Pixels outside the masked area never pass through the diffusion model: after local
    generation, the crop is pasted back onto work_image via apply_crop_stitch().
    """
    with Image.open(image_path) as src:
        original = src.convert("RGB")

    work_size = original.size if upscale else comfy.fit_size(image_path, max_side=max_side)
    if original.size != work_size:
        original = original.resize(work_size, Image.Resampling.LANCZOS)

    with Image.open(mask_path) as m:
        mask = m.convert("L")
    if mask.size != work_size:
        mask = mask.resize(work_size, Image.Resampling.NEAREST)

    bbox = mask.getbbox()
    if not bbox:
        return None

    width, height = work_size
    margin = max(64, round(max(width, height) * 0.18))
    left, top, right, bottom = bbox
    x0 = max(0, ((left - margin) // 16) * 16)
    y0 = max(0, ((top - margin) // 16) * 16)
    x1 = min(width, ((right + margin + 15) // 16) * 16)
    y1 = min(height, ((bottom + margin + 15) // 16) * 16)

    min_crop = min(256, width, height)
    for axis in (0, 1):
        lo, hi, limit = (x0, x1, width) if axis == 0 else (y0, y1, height)
        if hi - lo < min_crop:
            center = (lo + hi) // 2
            lo = max(0, ((center - min_crop // 2) // 16) * 16)
            hi = min(limit, ((lo + min_crop + 15) // 16) * 16)
            if hi == limit and hi - lo < min_crop:
                lo = max(0, hi - min_crop)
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

    original.crop((x0, y0, x1, y1)).save(crop_path, "PNG")
    mask.crop((x0, y0, x1, y1)).save(crop_mask_path, "PNG")
    original.save(work_image_path, "PNG")

    return {
        "crop_path": crop_path,
        "crop_mask_path": crop_mask_path,
        "crop_box": [int(x0), int(y0), int(x1), int(y1)],
        "work_image_path": work_image_path,
    }


def apply_crop_stitch(
    rendered_path: str,
    crop_ctx: dict[str, Any],
    out_dir: str | Path | None = None,
) -> str:
    """Paste the rendered masked crop back into work_image pixel-perfectly."""
    crop_box = tuple(int(v) for v in crop_ctx["crop_box"])
    wip = crop_ctx.get("work_image_path")
    if not wip or not os.path.isfile(wip):
        print("[STITCH] work_image missing — returning rendered crop unstitched", flush=True)
        return rendered_path

    with Image.open(wip) as base_im:
        work_image = base_im.convert("RGB").copy()

    x0, y0, x1, y1 = crop_box
    with Image.open(rendered_path) as rendered:
        rendered = rendered.convert("RGB")
        target_size = (x1 - x0, y1 - y0)
        if rendered.size != target_size:
            rendered = rendered.resize(target_size, Image.Resampling.LANCZOS)
        work_image.paste(rendered, (x0, y0))

    target_dir = Path(out_dir) if out_dir else Path(tempfile.gettempdir())
    target_dir.mkdir(parents=True, exist_ok=True)
    stitched = str(target_dir / f"qwen_stitched_{uuid.uuid4().hex[:10]}.png")
    work_image.save(stitched, "PNG")
    return stitched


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
) -> str:
    """Rule 2: Enhance Final Prompt (if non-empty) else Prompt, passing mask, then append pills & sliders."""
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
        clean_final = enhancer.strip_addons((final_prompt or "").strip(), p_defs, s_defs)
        src_text = clean_final or enhancer.strip_addons((prompt or "").strip(), p_defs, s_defs)
        if src_text:
            enhanced = enhancer.enhance_prompt(
                src_text,
                image_path=image_paths or None,
                keep_style=bool(keep_style),
                mask_path=bin_mask,
            )
            enhanced = enhancer.strip_addons(enhanced, p_defs, s_defs)
        else:
            enhanced = ""
    finally:
        if tmp_mask and os.path.isfile(tmp_mask):
            try:
                os.remove(tmp_mask)
            except OSError:
                pass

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
) -> dict[str, Any]:
    """Prepare images/mask/crop/prompt, upload to ComfyUI, submit workflow, return JSON-serializable ctx."""
    def _check_abort() -> None:
        if should_abort and should_abort():
            raise JobInterruptedError("Generation stopped before submission")

    _check_abort()

    params = dict(job_spec.get("params") or {})
    staging_dir = job_spec.get("staging_dir")
    files = dict(job_spec.get("files") or {})

    image_paths, raw_mask_path = resolve_inputs(
        image_path=files.get("image"),
        mask_path=files.get("mask"),
        ref2_path=files.get("ref2"),
        ref3_path=files.get("ref3"),
    )

    original_ref_path = image_paths[0] if image_paths else None
    orig_ref_files = list(image_paths[1:]) if len(image_paths) > 1 else []

    # Binarize mask (validating matching size if base image exists)
    mask_path: str | None = None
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
    try:
        seed = int(float(params.get("seed", -1)))
    except (TypeError, ValueError):
        seed = -1
    if seed < 0:
        seed = random.randint(0, 2**32 - 1)

    try:
        steps = max(1, min(100, int(float(params.get("steps", 25)))))
    except (TypeError, ValueError):
        steps = 25

    try:
        denoise = max(0.05, min(1.0, float(params.get("denoise", 1.0))))
    except (TypeError, ValueError):
        denoise = 1.0

    try:
        lora_strength = max(0.0, min(2.0, float(params.get("lora_strength", 1.0))))
    except (TypeError, ValueError):
        lora_strength = 1.0

    try:
        feathering = max(1.0, min(6.0, float(params.get("feathering", 4.0))))
    except (TypeError, ValueError):
        feathering = 4.0

    upscale_flag = bool(params.get("upscale", False))
    upscale_method = str(params.get("upscale_method") or "lanczos").strip().lower()
    if upscale_method not in ("lanczos", "ultrasharp"):
        upscale_method = "lanczos"

    model = str(params.get("model") or "uc_int8").strip() or "uc_int8"
    lora_name = _norm_lora(params.get("lora"))
    auto_enhance = bool(params.get("auto_enhance", True))
    use_mask_crop = bool(params.get("mask_crop", True))
    max_side = resolve_max_side(params.get("resolution", "auto"), image_paths)

    # Local masked crop (stores work_image inside staging_dir for restart safety)
    crop_ctx: dict[str, Any] | None = None
    work_paths = list(image_paths)
    work_mask_path = mask_path
    if mask_path and image_paths and use_mask_crop:
        crop_ctx = prepare_masked_qwen_crop(
            image_paths[0],
            mask_path,
            max_side=max_side,
            upscale=upscale_flag,
            work_dir=staging_dir,
        )
        if crop_ctx:
            work_mask_path = crop_ctx["crop_mask_path"]
            work_paths = [crop_ctx["crop_path"]] + image_paths[1:]

    # Target render size + upscale size
    up_size: tuple[int, int] | None = None
    if work_paths:
        width, height = comfy.fit_size(work_paths[0], max_side=max_side)
        if upscale_flag:
            with Image.open(work_paths[0]) as ref_im:
                up_size = ref_im.size
    else:
        width = height = max_side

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
    prompt_raw = str(params.get("prompt") or "")
    final_prompt_in = str(params.get("final_prompt") or "")
    if final_prompt_in.strip():
        base_prompt = enhancer.strip_addons(final_prompt_in.strip(), p_defs, s_defs)
    elif auto_enhance and prompt_raw.strip():
        if on_phase:
            on_phase("Enhancing prompt")
        _check_abort()
        base_prompt = enhancer.enhance_prompt(
            enhancer.strip_addons(prompt_raw.strip(), p_defs, s_defs) or prompt_raw.strip(),
            image_path=work_paths or None,
            mask_path=work_mask_path,
        )
        _check_abort()
        base_prompt = enhancer.strip_addons(base_prompt, p_defs, s_defs)
    else:
        base_prompt = enhancer.strip_addons(prompt_raw.strip(), p_defs, s_defs)

    prompt = enhancer.assemble_prompt(
        base_prompt,
        active_pill_texts,
        s_defs,
        slider_vals,
        has_image=bool(work_paths),
    )
    negative_prompt = ", ".join(enhancer.slider_uc(s_defs, slider_vals))

    active_slider_map = {sl["id"]: v for sl, v in sliders_mod.active_sliders(s_defs, slider_vals)}

    _check_abort()
    if on_phase:
        on_phase("Uploading inputs")

    uploaded_names = []
    for p in work_paths:
        _check_abort()
        uploaded_names.append(comfy.upload_image(p, timeout=20.0))
    _check_abort()
    mask_name = comfy.upload_image(work_mask_path, timeout=20.0) if work_mask_path else None

    _check_abort()
    wf = comfy.build_qwen_workflow(
        image_names=uploaded_names,
        prompt=prompt,
        seed=seed,
        steps=steps,
        width=width,
        height=height,
        lora=lora_name,
        lora_strength=lora_strength,
        denoise=denoise,
        mask_name=mask_name,
        upscale=up_size,
        mask_feather_pct=feathering,
        upscale_method=upscale_method,
        model=model,
        negative_prompt=negative_prompt,
    )

    if on_phase:
        on_phase("Submitting to ComfyUI")
    res = comfy.submit_prompt(wf, client_id=client_id, timeout=20.0)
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
        "up_size": list(up_size) if up_size else None,
        "original_ref_path": original_ref_path,
        "orig_mask_path": orig_mask_path,
        "orig_ref_files": orig_ref_files,
        "source_gen_id": source_gen_id,
        "log": {
            "steps": steps,
            "seed": seed,
            "denoise": denoise,
            "lora": lora_name,
            "lora_strength": lora_strength,
            "enhance": auto_enhance,
            "pill_ids": pill_ids,
            "sliders": active_slider_map,
            "mask": bool(mask_name),
            "mask_crop": bool(crop_ctx),
            "max_side": max_side,
            "resolution": str(params.get("resolution") or "auto"),
            "feathering": feathering,
            "upscale": bool(up_size),
            "upscale_method": upscale_method if up_size else "off",
            "model": model,
            "refs": max(0, len(image_paths) - 1),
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

    if history_entry is None:
        hist = comfy.get_history(prompt_id, timeout=timeout)
        entry = hist.get(prompt_id) or {}
    else:
        entry = history_entry

    # CRITICAL: check status_str BEFORE outputs so interrupted/failed runs never stick forever
    st = entry.get("status") or {}
    if st.get("status_str") == "error":
        messages = st.get("messages") or []
        interrupted = any("interrupted" in str(m).lower() for m in messages)
        if interrupted:
            raise JobInterruptedError("Generation stopped")
        raise RuntimeError(f"ComfyUI execution error: {messages}" if messages else "ComfyUI execution error")

    if not entry.get("outputs"):
        return None

    out_dl = comfy.grab_image(entry, "23")
    if not out_dl:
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
    try:
        if crop_ctx:
            stitched_path = apply_crop_stitch(out_dl, crop_ctx)
            final_out_path = stitched_path
            if raw_dl:
                try:
                    stitched_raw_path = apply_crop_stitch(raw_dl, crop_ctx)
                    final_raw_path = stitched_raw_path
                except Exception as exc:
                    print(f"[PIPELINE] raw crop stitch warning: {exc}", flush=True)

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
        )
    finally:
        for tmp_p in (out_dl, raw_dl, stitched_path, stitched_raw_path):
            if tmp_p and os.path.isfile(tmp_p):
                try:
                    os.remove(tmp_p)
                except OSError:
                    pass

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

    mask_path = rec.get("mask_file")
    if mask_path and not os.path.isfile(str(mask_path)):
        mask_path = None

    refs_files = [p for p in (rec.get("refs_files") or []) if p and os.path.isfile(str(p))]
    norm = history_core.normalize_params(rec.get("params") or {})

    params: dict[str, Any] = {
        "prompt": rec.get("prompt_raw") or rec.get("prompt") or "",
        "final_prompt": rec.get("prompt") or "",
        "auto_enhance": False,
        "mask_crop": bool(norm.get("mask_crop", True)),
        "upscale": bool(norm.get("upscale", False)),
        "upscale_method": norm.get("upscale_method") if norm.get("upscale") else "lanczos",
        "pills": list(norm.get("pill_ids") or []),
        "sliders": dict(norm.get("sliders") or {}),
        "model": norm.get("model") or "uc_int8",
        "lora": norm.get("lora"),
        "lora_strength": float(norm.get("lora_strength", 1.0)),
        "resolution": str(norm.get("resolution") or norm.get("max_side") or "auto"),
        "seed": -1,  # always roll a new seed
        "steps": int(norm.get("steps", 25)),
        "denoise": float(norm.get("denoise", 1.0)),
        "feathering": float(norm.get("feathering", 4.0)),
        "source_gen_id": rec["id"],
    }
    files: dict[str, str | None] = {
        "image": str(ref_path) if ref_path else None,
        "mask": str(mask_path) if mask_path else None,
        "ref2": str(refs_files[0]) if len(refs_files) > 0 else None,
        "ref3": str(refs_files[1]) if len(refs_files) > 1 else None,
    }
    return params, files
