# -*- coding: utf-8 -*-
"""NoFrame Studio — Qwen Edit, Enhance, Models, and Two-Layer Queue API routes."""
from __future__ import annotations

import asyncio
import io
import json
import mimetypes
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel

from fs.core import comfy, enhancer, pipeline, queue as queue_core

router = APIRouter(tags=["edit"])
MAX_UPLOAD_BYTES = 40 * 1024 * 1024  # 40 MB per image slot

AVAILABLE_MODELS = [
    {"id": "uc_int8", "label": "UC int8 (Q6) — Uncensored"},
]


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
            im.load()
            if fmt == "PNG":
                return raw
            buf = io.BytesIO()
            im.save(buf, format="PNG")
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


def _run_enhance_sync(
    p: dict[str, Any],
    file_bytes: dict[str, bytes | None],
    cancel_event: threading.Event | None = None,
) -> str:
    raw_pills = p.get("pills")
    if raw_pills is None:
        pill_ids: list[str] = []
    elif isinstance(raw_pills, list):
        pill_ids = [str(x).strip() for x in raw_pills if isinstance(x, (str, int)) and str(x).strip()]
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
        }
        if cancel_event is not None:
            enh_kwargs["cancel_event"] = cancel_event
        return pipeline.enhance_edit_prompt(**enh_kwargs)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@router.get("/api/models")
def get_models():
    return {
        "models": list(AVAILABLE_MODELS),
        "loras": comfy.list_loras(),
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
        file_bytes = {
            "image": await _read_upload_bytes(image, "image"),
            "mask": await _read_upload_bytes(mask, "mask"),
            "ref2": await _read_upload_bytes(ref2, "ref2"),
            "ref3": await _read_upload_bytes(ref3, "ref3"),
        }
        task = asyncio.create_task(asyncio.to_thread(_run_enhance_sync, p, file_bytes, cancel_event))
        while not task.done():
            if await request.is_disconnected():
                cancel_event.set()
                break
            await asyncio.sleep(0.12)
        final_prompt = await task
        return {"final_prompt": final_prompt}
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
        file_bytes = {
            "image": await _read_upload_bytes(image, "image"),
            "mask": await _read_upload_bytes(mask, "mask"),
            "ref2": await _read_upload_bytes(ref2, "ref2"),
            "ref3": await _read_upload_bytes(ref3, "ref3"),
        }
        res = await asyncio.to_thread(queue_core.get_queue().enqueue, p, file_bytes=file_bytes)
        return res
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@router.get("/api/queue")
def get_queue_state():
    return queue_core.get_queue().snapshot()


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
    return {
        "job_id": detail["job_id"],
        "status": detail["status"],
        "params": detail["params"],
        "ctx_prompt": (detail.get("ctx") or {}).get("prompt") or "",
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
    mime = mimetypes.guess_type(path)[0] or "image/png"
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return Response(content=raw, media_type=mime, headers={"Cache-Control": "no-store"})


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
