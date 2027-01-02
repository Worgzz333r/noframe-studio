# -*- coding: utf-8 -*-
"""NoFrame Studio — Qwen Edit, Enhance, Models, and Two-Layer Queue API routes."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import mimetypes
import os
import shutil
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, Field

from fs.core import comfy, config, enhancer, models_manager, pipeline, queue as queue_core, sam_wand

router = APIRouter(tags=["edit"])

log = logging.getLogger(__name__)
MAX_UPLOAD_BYTES = 40 * 1024 * 1024  # 40 MB per image slot
_SAFE_IMAGE_MIMES = {
    "image/png",
    "image/jpeg",
    "image/webp",
}
mimetypes.add_type("image/webp", ".webp")


def _safe_media_headers(mime: str, filename: str = "media") -> dict[str, str]:
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if mime not in _SAFE_IMAGE_MIMES:
        safe_name = os.path.basename(filename or "media").replace('"', "_")
        headers["Content-Disposition"] = f'attachment; filename="{safe_name}"'
    return headers


class _UploadTooLargeError(ValueError):
    pass


async def _read_upload_bytes_limited(upload: UploadFile, limit: int = MAX_UPLOAD_BYTES) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise _UploadTooLargeError("image_too_large")
        chunks.append(chunk)
    return b"".join(chunks)


def _list_available_models(
    online_choices: list[str] | None = None,
    *,
    online_clips: list[str] | None = None,
    online_vaes: list[str] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Build dynamic UNET dropdown options enriched with family roles, defaults, and component readiness."""
    active_unet = config.comfy_unet()

    catalog_labels: dict[str, str] = {}
    for item in models_manager.get_catalog_items():
        if item.get("slot") != "unet":
            continue
        lbl = str(item.get("display_name") or item.get("name") or item["filename"])
        catalog_labels[str(item["filename"]).lower()] = lbl

    def _stem(rel_name: str) -> str:
        for ext in (".safetensors", ".ckpt"):
            if rel_name.lower().endswith(ext):
                return rel_name[: -len(ext)]
        return rel_name

    def _label_for_unet(rel_name: str) -> str:
        base = os.path.basename(rel_name.replace("\\", "/")).lower()
        if base in catalog_labels:
            return catalog_labels[base]
        return _stem(rel_name)

    if online_choices is not None:
        norm_choices = sorted({str(c).replace("\\", "/") for c in online_choices if str(c).strip()})
        entries = [{"name": n, "path": n} for n in norm_choices]
    else:
        files, _ = models_manager.scan_slot_files("unet")
        entries = [f for f in files if int(f.get("size_bytes") or 0) > 0]

    def _build_entry(unet_id: str, installed: bool) -> dict[str, Any]:
        comp = models_manager.resolve_family_components(
            unet_id,
            online_clips=online_clips,
            online_vaes=online_vaes,
        )
        fam = comp["family"]
        return {
            "id": unet_id,
            "label": _label_for_unet(unet_id),
            "installed": installed,
            "family": fam["id"],
            "family_name": fam["name"],
            "roles": list(fam["roles"]),
            "max_refs": int(fam["max_refs"]),
            "defaults": dict(fam["defaults"]),
            "ready": bool(installed and comp["ready"]),
            "missing_components": list(comp["missing_components"]),
        }

    models: list[dict[str, Any]] = [_build_entry(f["name"], True) for f in entries]
    matched_active = ""
    if active_unet:
        for idx, f in enumerate(entries):
            if models_manager._matches_active(f["name"], f["path"], active_unet):
                matched_active = f["name"]
                if idx > 0:
                    models.insert(0, models.pop(idx))
                break
        if not matched_active:
            models.insert(0, _build_entry(active_unet, False))
            matched_active = active_unet

    # Guarantee unique display labels when multiple UNET files exist
    counts: dict[str, int] = {}
    for m in models:
        counts[m["label"]] = counts.get(m["label"], 0) + 1
    for m in models:
        if counts.get(m["label"], 0) > 1:
            m["label"] = f"{m['label']} ({_stem(m['id'])})"
    return models, matched_active


def _list_available_upscalers(online_choices: list[str] | None = None) -> tuple[list[dict[str, str]], str]:
    """Return ONLY installed AI upscaler files from live ComfyUI or upscale_models/."""
    active_cfg = config.comfy_upscaler()
    if online_choices is not None:
        norm_choices = sorted({str(c).replace("\\", "/") for c in online_choices if str(c).strip()})
        entries = [{"name": n, "path": n} for n in norm_choices]
    else:
        files, _ = models_manager.scan_slot_files("upscaler")
        entries = [f for f in files if int(f.get("size_bytes") or 0) > 0]
    if not entries:
        return [], ""

    catalog_labels = {
        str(item["filename"]).lower(): str(item.get("name") or item["filename"])
        for item in models_manager.get_catalog_items()
        if item.get("slot") == "upscaler"
    }

    def _label_for_up(rel_name: str) -> str:
        base = os.path.basename(rel_name.replace("\\", "/")).lower()
        if base in catalog_labels:
            return catalog_labels[base]
        for ext in (".pth", ".safetensors", ".pt"):
            if rel_name.lower().endswith(ext):
                return rel_name[: -len(ext)]
        return rel_name

    upscalers = [{"id": f["name"], "label": _label_for_up(f["name"])} for f in entries]
    active_up = entries[0]["name"]
    if active_cfg:
        for f in entries:
            if models_manager._matches_active(f["name"], f["path"], active_cfg):
                active_up = f["name"]
                break
    return upscalers, active_up


class QueueReorderBody(BaseModel):
    order: list[str]


def _parse_params_json(raw: str) -> dict[str, Any]:
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("params must be a JSON object")
        return parsed
    except ValueError as exc:
        raise ValueError(f"invalid_params_json: {exc}")


def _validate_and_normalize_image_bytes(raw: bytes, slot: str) -> bytes:
    """Ensure uploaded bytes are a valid raster image and normalize non-PNG images to PNG."""
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError(f"{slot} exceeds maximum size of {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
    try:
        with Image.open(io.BytesIO(raw)) as im:
            fmt = (im.format or "").upper()
            orientation = im.getexif().get(274, 1)
            im.load()
            if fmt == "PNG" and orientation in (None, 1):
                return raw
            oriented = ImageOps.exif_transpose(im)
            if oriented.mode not in ("1", "L", "LA", "P", "RGB", "RGBA", "I", "I;16"):
                oriented = oriented.convert("RGB")
            buf = io.BytesIO()
            oriented.save(buf, format="PNG")
            return buf.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise ValueError(f"Invalid image file for '{slot}': {exc}")


async def _read_upload_bytes(up: UploadFile | None, slot: str) -> bytes | None:
    if up is None:
        return None
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await up.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_UPLOAD_BYTES:
            raise ValueError(f"{slot} exceeds maximum size of {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
        chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        return None
    return await asyncio.to_thread(_validate_and_normalize_image_bytes, data, slot)


def _validate_upload_mask_and_model(
    p: dict[str, Any],
    file_bytes: dict[str, bytes | None],
    *,
    check_model_gguf: bool = False,
) -> None:
    req_model_m = str(p.get("model") or "").strip()
    eff_unet_m = config.comfy_unet() if (not req_model_m or req_model_m.lower() == "uc_int8") else req_model_m
    if check_model_gguf and eff_unet_m.lower().endswith(".gguf"):
        raise ValueError(
            f"Unsupported GGUF diffusion model '{eff_unet_m}': "
            "NoFrame Studio currently loads .safetensors/.ckpt checkpoints via UNETLoader."
        )
    if file_bytes.get("image") and file_bytes.get("mask"):
        fam_m = models_manager.resolve_model_family(eff_unet_m)
        if "edit" in (fam_m.get("roles") or []):
            try:
                active_px = pipeline.count_active_mask_pixels(file_bytes["mask"])
            except (ValueError, OSError, UnidentifiedImageError, _PILImage.DecompressionBombError) as exc:
                raise ValueError(f"Invalid mask image: {exc}") from exc
            if 0 < active_px < pipeline.MASK_MIN_PIXELS:
                raise ValueError(
                    f"Mask is too small ({active_px} px; minimum is {pipeline.MASK_MIN_PIXELS} px). "
                    "Paint a slightly larger area or clear the mask for full-frame edit."
                )


def _run_enhance_sync(
    p: dict[str, Any],
    file_bytes: dict[str, bytes | None],
    cancel_event: threading.Event | None = None,
) -> dict[str, str]:
    raw_pills = p.get("pills")
    if raw_pills is None:
        pill_ids: list[str] = []
    elif isinstance(raw_pills, list):
        pill_ids = [str(x).strip() for x in raw_pills if isinstance(x, (str, int)) and not isinstance(x, bool) and str(x).strip()]
    else:
        raise ValueError("pills must be a list of pill IDs")

    raw_sliders = p.get("sliders")
    if raw_sliders is None:
        slider_vals: dict[str, Any] = {}
    elif isinstance(raw_sliders, dict):
        slider_vals = raw_sliders
    else:
        raise ValueError("sliders must be an object")

    tmp_dir = Path(tempfile.mkdtemp(prefix="fs_enhance_"))
    saved: dict[str, str | None] = {"image": None, "mask": None, "ref2": None, "ref3": None}
    try:
        for slot in ("image", "mask", "ref2", "ref3"):
            b = file_bytes.get(slot)
            if b:
                dst = tmp_dir / f"{slot}.png"
                dst.write_bytes(b)
                saved[slot] = str(dst)

        meta_out: dict[str, str] = {}
        enh_kwargs: dict[str, Any] = {
            "prompt": str(p.get("prompt") or ""),
            "final_prompt": str(p.get("final_prompt") or ""),
            "image_path": saved["image"],
            "mask_path": saved["mask"],
            "ref2_path": saved["ref2"],
            "ref3_path": saved["ref3"],
            "pill_ids": pill_ids,
            "slider_vals": slider_vals,
            "work_dir": tmp_dir,
            "enhancer_mode": str(p.get("enhancer_mode") or "balanced"),
            "meta_out": meta_out,
            "model": str(p.get("model") or "").strip() or None,
        }
        if cancel_event is not None:
            enh_kwargs["cancel_event"] = cancel_event
        if not queue_core.get_queue().snapshot().get("running"):
            comfy.free_vram_if_low_headroom()
        final_prompt = pipeline.enhance_edit_prompt(**enh_kwargs)
        return {
            "final_prompt": final_prompt,
            "base_prompt": meta_out.get("base_prompt", final_prompt),
            "observed": meta_out.get("observed", ""),
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@router.get("/api/models")
def get_models():
    online_unets: list[str] | None = None
    online_clips: list[str] | None = None
    online_vaes: list[str] | None = None
    online_upscalers: list[str] | None = None
    online_loras: list[str] | None = None
    if comfy.check_comfy_online(timeout=1.0):
        c_url = config.comfy_url()
        unet_info = comfy.get_object_info("UNETLoader", base_url=c_url, timeout=1.2)
        if unet_info is not None:
            online_unets = comfy.extract_loader_choices(unet_info, "UNETLoader", "unet_name")
        clip_info = comfy.get_object_info("CLIPLoader", base_url=c_url, timeout=1.2)
        if clip_info is not None:
            online_clips = comfy.extract_loader_choices(clip_info, "CLIPLoader", "clip_name")
        vae_info = comfy.get_object_info("VAELoader", base_url=c_url, timeout=1.2)
        if vae_info is not None:
            online_vaes = comfy.extract_loader_choices(vae_info, "VAELoader", "vae_name")
        up_info = comfy.get_object_info("UpscaleModelLoader", base_url=c_url, timeout=1.2)
        if up_info is not None:
            online_upscalers = comfy.extract_loader_choices(up_info, "UpscaleModelLoader", "model_name")
        online_loras = comfy.list_live_loras(base_url=c_url, timeout=1.2)
    models, active_unet = _list_available_models(
        online_choices=online_unets,
        online_clips=online_clips,
        online_vaes=online_vaes,
    )
    upscalers, active_upscaler = _list_available_upscalers(online_choices=online_upscalers)
    loras = online_loras if online_loras is not None else comfy.list_loras()
    lora_files, _ = models_manager.scan_slot_files("lora")
    compat_by_key: dict[str, dict[str, Any]] = {}
    for lf in lora_files:
        compat = lf.get("compat") or dict(models_manager._LORA_UNKNOWN_COMPAT)
        compat_by_key[str(lf.get("name") or "").lower()] = compat
        compat_by_key[str(lf.get("filename") or "").lower()] = compat
    c_dir = config.comfy_dir()
    lora_meta: dict[str, dict[str, Any]] = {}
    for raw_name in loras:
        norm_name = str(raw_name).replace("\\", "/")
        low_rel = norm_name.lower()
        low_base = os.path.basename(low_rel)
        if low_rel in compat_by_key:
            base_meta = dict(compat_by_key[low_rel])
        elif low_base in compat_by_key:
            base_meta = dict(compat_by_key[low_base])
        elif c_dir:
            cand = os.path.join(c_dir, "models", "loras", *norm_name.split("/"))
            base_meta = dict(models_manager.detect_lora_compatibility(cand))
        else:
            base_meta = dict(models_manager._LORA_UNKNOWN_COMPAT)
        base_meta["is_turbo"] = comfy.is_turbo_lora(raw_name)
        lora_meta[raw_name] = base_meta
    return {
        "models": models,
        "active_model": active_unet,
        "loras": loras,
        "lora_meta": lora_meta,
        "upscalers": upscalers,
        "active_upscaler": active_upscaler,
    }


@router.post("/api/enhance")
async def post_enhance(
    request: Request,
    params: str = Form("{}"),
    image: UploadFile | None = File(None),
    mask: UploadFile | None = File(None),
    ref2: UploadFile | None = File(None),
    ref3: UploadFile | None = File(None),
):
    cancel_event = threading.Event()
    try:
        p = _parse_params_json(params)
        raw_lora = str(p.get("lora") or "").strip()
        if raw_lora and not raw_lora.startswith("("):
            c_dir = config.comfy_dir()
            if c_dir:
                norm_rel = raw_lora.replace("\\", "/")
                lora_disk = os.path.join(c_dir, "models", "loras", *norm_rel.split("/"))
                if os.path.isfile(lora_disk):
                    req_model = str(p.get("model") or "").strip()
                    eff_unet = config.comfy_unet() if (not req_model or req_model.lower() == "uc_int8") else req_model
                    fam = models_manager.resolve_model_family(eff_unet)
                    fam_id = str(fam.get("id") or "qwen21")
                    l_compat = models_manager.detect_lora_compatibility(lora_disk)
                    l_fam = str(l_compat.get("family") or "")
                    if l_compat.get("compatible") is False or (l_fam and l_fam != "unknown" and l_fam != fam_id):
                        raise ValueError(
                            f"Incompatible LoRA '{raw_lora}' ({l_compat.get('family_name') or l_fam}) "
                            f"for {fam.get('name', fam_id)}. Clear or change the LoRA to generate."
                        )

        file_bytes = {
            "image": await _read_upload_bytes(image, "image"),
            "mask": await _read_upload_bytes(mask, "mask"),
            "ref2": await _read_upload_bytes(ref2, "ref2"),
            "ref3": await _read_upload_bytes(ref3, "ref3"),
        }

        await asyncio.to_thread(_validate_upload_mask_and_model, p, file_bytes, check_model_gguf=False)
        task = asyncio.create_task(asyncio.to_thread(_run_enhance_sync, p, file_bytes, cancel_event))
        try:
            while not task.done():
                if await request.is_disconnected():
                    cancel_event.set()
                    break
                await asyncio.sleep(0.12)
            res = await task
        except asyncio.CancelledError:
            cancel_event.set()
            raise
        return res
    except enhancer.EnhanceCancelledError:
        return JSONResponse({"cancelled": True, "error": "Enhance cancelled"}, status_code=499)
    except enhancer.SidecarOfflineError as exc:
        return JSONResponse({"code": "llm_offline", "error": str(exc)}, status_code=503)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)


@router.post("/api/generate")
async def post_generate(
    params: str = Form("{}"),
    image: UploadFile | None = File(None),
    mask: UploadFile | None = File(None),
    ref2: UploadFile | None = File(None),
    ref3: UploadFile | None = File(None),
):
    try:
        p = _parse_params_json(params)
        raw_bc = p.get("batch_count", 1)
        if raw_bc is None or raw_bc == "":
            batch_count = 1
        elif isinstance(raw_bc, bool):
            raise ValueError("batch_count must be an integer between 1 and 4")
        else:
            try:
                fbc = float(raw_bc)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("batch_count must be an integer between 1 and 4") from exc
            if not math.isfinite(fbc) or not fbc.is_integer():
                raise ValueError("batch_count must be an integer between 1 and 4")
            batch_count = int(fbc)
        if batch_count < 1 or batch_count > 4:
            raise ValueError("batch_count must be an integer between 1 and 4")

        raw_seed = p.get("seed", -1)
        base_seed = -1
        if raw_seed is not None and raw_seed != "":
            if isinstance(raw_seed, bool):
                raise ValueError("seed must be an integer")
            try:
                parsed_seed = int(raw_seed)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("seed must be an integer") from exc
            if parsed_seed >= 0:
                base_seed = parsed_seed

        raw_lora = str(p.get("lora") or "").strip()
        if raw_lora and not raw_lora.startswith("("):
            c_dir = config.comfy_dir()
            if c_dir:
                norm_rel = raw_lora.replace("\\", "/")
                lora_disk = os.path.join(c_dir, "models", "loras", *norm_rel.split("/"))
                if os.path.isfile(lora_disk):
                    req_model = str(p.get("model") or "").strip()
                    eff_unet = config.comfy_unet() if (not req_model or req_model.lower() == "uc_int8") else req_model
                    fam = models_manager.resolve_model_family(eff_unet)
                    fam_id = str(fam.get("id") or "qwen21")
                    l_compat = models_manager.detect_lora_compatibility(lora_disk)
                    l_fam = str(l_compat.get("family") or "")
                    if l_compat.get("compatible") is False or (l_fam and l_fam != "unknown" and l_fam != fam_id):
                        raise ValueError(
                            f"Incompatible LoRA '{raw_lora}' ({l_compat.get('family_name') or l_fam}) "
                            f"for {fam.get('name', fam_id)}. Clear or change the LoRA to generate."
                        )

        file_bytes = {
            "image": await _read_upload_bytes(image, "image"),
            "mask": await _read_upload_bytes(mask, "mask"),
            "ref2": await _read_upload_bytes(ref2, "ref2"),
            "ref3": await _read_upload_bytes(ref3, "ref3"),
        }

        await asyncio.to_thread(_validate_upload_mask_and_model, p, file_bytes, check_model_gguf=True)

        batch_id = f"b_{uuid.uuid4().hex[:8]}" if batch_count > 1 else ""
        batch: list[dict[str, Any]] = []
        q = queue_core.get_queue()
        for idx in range(batch_count):
            job_p = dict(p)
            job_p.pop("batch_count", None)
            job_p.pop("_batch_id", None)
            job_p["seed"] = (base_seed + idx) if base_seed >= 0 else -1
            if batch_id:
                job_p["_batch_id"] = batch_id
            batch.append(job_p)
        results = await asyncio.to_thread(q.enqueue_batch, batch, file_bytes=file_bytes)

        return {
            "job_id": results[0]["job_id"],
            "position": results[0]["position"],
            "job_ids": [r["job_id"] for r in results],
            "queued_count": len(results),
        }
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@router.get("/api/queue")
def get_queue_state():
    return queue_core.get_queue().snapshot()


@router.get("/api/queue/preview")
def get_queue_preview():
    prev = queue_core.get_queue().get_latest_preview()
    if not prev:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    seq, _job_id, mime, img_bytes = prev
    return Response(
        content=img_bytes,
        media_type=mime,
        headers={"Cache-Control": "no-store", "X-Preview-Seq": str(seq)},
    )


@router.get("/api/queue/{job_id}")
def get_queue_job(job_id: str):
    detail = queue_core.get_queue().get_job_detail(job_id)
    if not detail:
        return JSONResponse(
            {"error": "job_not_found", "message": "Job already finished — load settings from Library"},
            status_code=404,
        )
    files = detail.get("files") or {}
    urls = {
        slot: (f"/media/queue/{job_id}/{slot}" if files.get(slot) else None)
        for slot in ("image", "mask", "ref2", "ref3")
    }
    ctx = detail.get("ctx") or {}
    return {
        "job_id": detail["job_id"],
        "status": detail["status"],
        "params": detail["params"],
        "ctx_prompt": ctx.get("prompt") or "",
        "ctx_base_prompt": (ctx.get("log") or {}).get("base_prompt"),
        "urls": urls,
    }


@router.get("/media/queue/{job_id}/{slot}")
def get_queue_media(job_id: str, slot: str):
    if slot not in ("image", "mask", "ref2", "ref3"):
        return JSONResponse({"error": "invalid_slot"}, status_code=400)
    detail = queue_core.get_queue().get_job_detail(job_id)
    if not detail:
        return JSONResponse({"error": "not_found"}, status_code=404)
    path = (detail.get("files") or {}).get(slot)
    if not path or not os.path.isfile(path):
        return JSONResponse({"error": "not_found"}, status_code=404)
    try:
        staging_root = Path(queue_core.get_queue()._staging_root).resolve()
        resolved_path = Path(path).resolve()
        if not resolved_path.is_relative_to(staging_root):
            return JSONResponse({"error": "not_found"}, status_code=404)
    except (AttributeError, OSError, ValueError):
        return JSONResponse({"error": "not_found"}, status_code=404)
    raw_mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    media_type = raw_mime if raw_mime in _SAFE_IMAGE_MIMES else "application/octet-stream"
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return Response(content=raw, media_type=media_type, headers=_safe_media_headers(raw_mime, os.path.basename(path)))


@router.post("/api/queue/pause")
def post_queue_pause():
    return queue_core.get_queue().pause()


@router.post("/api/queue/resume")
def post_queue_resume():
    return queue_core.get_queue().resume()


@router.post("/api/queue/stop-current")
def post_queue_stop_current():
    q = queue_core.get_queue()
    ok = q.stop_current()
    return {"ok": ok, "queue": q.snapshot()}


@router.post("/api/queue/stop-all")
def post_queue_stop_all():
    return queue_core.get_queue().stop_all()


@router.post("/api/queue/reorder")
def post_queue_reorder(body: QueueReorderBody):
    return queue_core.get_queue().reorder(body.order)


@router.post("/api/queue/{job_id}/cancel")
def post_queue_cancel(job_id: str):
    q = queue_core.get_queue()
    ok = q.cancel_job(job_id)
    if not ok:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return {"ok": True, "queue": q.snapshot()}


class WandPoint(BaseModel):
    x: float
    y: float
    label: int = 1


class WandSegmentBody(BaseModel):
    image_key: str
    points: list[WandPoint] = []
    box: list[float] | None = None
    level: Literal["auto", "s", "m", "l"] = "auto"
    x: float | None = None
    y: float | None = None
    clean: bool = True
    expand_px: int = Field(default=0, ge=-12, le=12)


@router.get("/api/wand/status")
def get_wand_status():
    return {
        "available": sam_wand.is_sam_available(),
        "loaded": sam_wand.is_sam_loaded(),
        "model": sam_wand.active_model_name(),
    }


@router.post("/api/wand/encode")
async def post_wand_encode(
    image: UploadFile = File(...),
    image_key: str = Form(...),
    orig_w: int = Form(0),
    orig_h: int = Form(0),
):
    if not sam_wand.is_sam_available():
        return JSONResponse({"error": "sam_unavailable"}, status_code=503)
    if not image_key or len(image_key) > 128 or orig_w < 0 or orig_h < 0 or orig_w > 8192 or orig_h > 8192:
        return JSONResponse({"error": "invalid_params"}, status_code=400)
    try:
        data = await _read_upload_bytes_limited(image, MAX_UPLOAD_BYTES)
    except _UploadTooLargeError:
        return JSONResponse({"error": "image_too_large"}, status_code=413)
    try:
        res = await asyncio.to_thread(sam_wand.encode_image, data, image_key, orig_w, orig_h)
        return res
    except (ValueError, OSError, UnidentifiedImageError, _PILImage.DecompressionBombError):
        return JSONResponse({"error": "invalid_image"}, status_code=400)
    except Exception as exc:
        log.warning("SAM encode failed: %s", exc)
        return JSONResponse({"error": "encode_failed"}, status_code=500)


@router.post("/api/wand/segment")
async def post_wand_segment(body: WandSegmentBody):
    if not sam_wand.is_sam_available():
        return JSONResponse({"error": "sam_unavailable"}, status_code=503)
    if len(body.points) > 256:
        return JSONResponse({"error": "too_many_points"}, status_code=400)

    pts: list[tuple[float, float, int]] = []
    for p in body.points:
        if not (math.isfinite(p.x) and math.isfinite(p.y)):
            return JSONResponse({"error": "invalid_prompt"}, status_code=400)
        pts.append((p.x, p.y, 1 if p.label > 0 else 0))

    if not pts and body.x is not None and body.y is not None:
        if not (math.isfinite(body.x) and math.isfinite(body.y)):
            return JSONResponse({"error": "invalid_prompt"}, status_code=400)
        pts.append((body.x, body.y, 1))

    box_tuple: tuple[float, float, float, float] | None = None
    if body.box is not None:
        if len(body.box) != 4 or not all(math.isfinite(v) for v in body.box):
            return JSONResponse({"error": "invalid_prompt"}, status_code=400)
        box_tuple = (float(body.box[0]), float(body.box[1]), float(body.box[2]), float(body.box[3]))

    if not pts and box_tuple is None:
        return JSONResponse({"error": "empty_prompt"}, status_code=400)

    try:
        res = await asyncio.to_thread(
            sam_wand.segment_prompt,
            body.image_key,
            pts,
            box_tuple,
            body.level,
            body.clean,
            body.expand_px,
        )
    except KeyError:
        return JSONResponse({"error": "not_encoded"}, status_code=404)
    except ValueError:
        return JSONResponse({"error": "invalid_prompt"}, status_code=400)
    except Exception as exc:
        log.warning("SAM segment failed: %s", exc)
        return JSONResponse({"error": "segment_failed"}, status_code=500)

    if res is None:
        return Response(status_code=204)
    return Response(
        content=res["png_bytes"],
        media_type="image/png",
        headers={
            "X-Wand-X": str(res["x"]),
            "X-Wand-Y": str(res["y"]),
            "X-Wand-W": str(res["w"]),
            "X-Wand-H": str(res["h"]),
            "X-Wand-Level": str(res["level"]),
        },
    )
