# -*- coding: utf-8 -*-
"""NoFrame Studio — Qwen Edit, Enhance, Models, and Two-Layer Queue API routes."""
from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from fs.core import comfy, pipeline, queue as queue_core

router = APIRouter(tags=["edit"])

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
        return parsed if isinstance(parsed, dict) else {}
    except ValueError as exc:
        raise ValueError(f"invalid_params_json: {exc}")


async def _read_upload_bytes(up: UploadFile | None) -> bytes | None:
    if up is None:
        return None
    data = await up.read()
    return data if data else None


@router.get("/api/models")
def get_models():
    return {
        "models": list(AVAILABLE_MODELS),
        "loras": comfy.list_loras(),
    }


@router.post("/api/enhance")
async def post_enhance(
    params: str = Form("{}"),
    image: UploadFile | None = File(None),
    mask: UploadFile | None = File(None),
    ref2: UploadFile | None = File(None),
    ref3: UploadFile | None = File(None),
):
    try:
        p = _parse_params_json(params)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    tmp_dir = Path(tempfile.mkdtemp(prefix="fs_enhance_"))
    saved: dict[str, str | None] = {"image": None, "mask": None, "ref2": None, "ref3": None}
    try:
        for slot, up in (("image", image), ("mask", mask), ("ref2", ref2), ("ref3", ref3)):
            b = await _read_upload_bytes(up)
            if b:
                dst = tmp_dir / f"{slot}.png"
                dst.write_bytes(b)
                saved[slot] = str(dst)

        final_prompt = await asyncio.to_thread(
            pipeline.enhance_edit_prompt,
            prompt=str(p.get("prompt") or ""),
            final_prompt=str(p.get("final_prompt") or ""),
            image_path=saved["image"],
            mask_path=saved["mask"],
            ref2_path=saved["ref2"],
            ref3_path=saved["ref3"],
            keep_style=bool(p.get("keep_style", False)),
            pill_ids=list(p.get("pills") or []),
            slider_vals=p.get("sliders") or {},
            work_dir=tmp_dir,
        )
        return {"final_prompt": final_prompt}
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=502)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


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
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    file_bytes = {
        "image": await _read_upload_bytes(image),
        "mask": await _read_upload_bytes(mask),
        "ref2": await _read_upload_bytes(ref2),
        "ref3": await _read_upload_bytes(ref3),
    }

    try:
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
    return FileResponse(path, media_type=mime, headers={"Cache-Control": "no-store"})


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
