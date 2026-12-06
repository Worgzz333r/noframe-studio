# -*- coding: utf-8 -*-
"""NoFrame Studio — Models inventory and resumable HuggingFace download API routes."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from fs.core import models_manager, queue as queue_core

router = APIRouter(prefix="/api", tags=["models"])


class ModelDownloadBody(BaseModel):
    catalog_id: str | None = None
    custom_url: str | None = None
    slot: str | None = None
    filename: str | None = None
    activate: bool = True


class ModelDeleteBody(BaseModel):
    slot: str
    name: str


class SamVariantBody(BaseModel):
    variant: str = "sam2.1-tiny"


class ModelPackBody(BaseModel):
    pack: str = "required"


@router.get("/models/inventory")
async def get_models_inventory():
    return await asyncio.to_thread(models_manager.build_inventory)


@router.get("/models/downloads")
async def get_models_downloads():
    downloads = await asyncio.to_thread(models_manager.get_downloader().list_downloads)
    return {"downloads": downloads}


@router.post("/models/download")
async def post_models_download(body: ModelDownloadBody):
    try:
        dl = await asyncio.to_thread(
            models_manager.get_downloader().enqueue,
            catalog_id=body.catalog_id,
            custom_url=body.custom_url,
            slot=body.slot,
            filename=body.filename,
            activate=body.activate,
        )
        return {"ok": True, "download": dl}
    except models_manager.DownloadConflictError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except OSError as exc:
        return JSONResponse({"ok": False, "error": "file_in_use", "message": str(exc)}, status_code=409)


@router.post("/models/download-pack")
async def post_models_download_pack(body: ModelPackBody):
    try:
        res = await asyncio.to_thread(
            models_manager.get_downloader().enqueue_pack,
            pack=body.pack,
        )
        return res
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except OSError as exc:
        return JSONResponse({"ok": False, "error": "file_in_use", "message": str(exc)}, status_code=409)


@router.post("/models/download/{dl_id}/pause")
async def post_models_download_pause(dl_id: str):
    dl = await asyncio.to_thread(models_manager.get_downloader().pause_download, dl_id)
    if dl is None:
        return JSONResponse({"ok": False, "error": "Download not found"}, status_code=404)
    return {"ok": True, "download": dl}


@router.post("/models/download/{dl_id}/cancel")
async def post_models_download_cancel(dl_id: str):
    dl = await asyncio.to_thread(models_manager.get_downloader().cancel_download, dl_id)
    if dl is None:
        return JSONResponse({"ok": False, "error": "Download not found"}, status_code=404)
    return {"ok": True, "download": dl}


@router.post("/models/catalog/{catalog_id}/discard-partial")
async def post_models_catalog_discard_partial(catalog_id: str):
    try:
        return await asyncio.to_thread(models_manager.get_downloader().discard_partial, catalog_id)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except OSError as exc:
        return JSONResponse({"ok": False, "error": "file_in_use", "message": str(exc)}, status_code=409)


@router.post("/models/download-pack")
async def post_models_download_pack(body: ModelPackBody):
    try:
        res = await asyncio.to_thread(
            models_manager.get_downloader().enqueue_pack,
            pack=body.pack,
        )
        return res
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except OSError as exc:
        return JSONResponse({"ok": False, "error": "file_in_use", "message": str(exc)}, status_code=409)


@router.post("/models/downloads/clear")
async def post_models_downloads_clear():
    cleared = await asyncio.to_thread(models_manager.get_downloader().clear_finished)
    return {"ok": True, "cleared": cleared}


@router.post("/models/delete")
async def post_models_delete(body: ModelDeleteBody):
    snap = await asyncio.to_thread(queue_core.get_queue().snapshot)
    if snap.get("running") or snap.get("current_job") or (snap.get("items") or []):
        return JSONResponse(
            {
                "ok": False,
                "error": "queue_active",
                "message": "Cannot delete a model while the generation queue is active.",
            },
            status_code=409,
        )
    try:
        return await asyncio.to_thread(models_manager.delete_local_model, body.slot, body.name)
    except FileNotFoundError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    except models_manager.DownloadConflictError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except OSError as exc:
        return JSONResponse({"ok": False, "error": "file_in_use", "message": str(exc)}, status_code=409)


@router.post("/models/download-pack")
async def post_models_download_pack(body: ModelPackBody):
    try:
        res = await asyncio.to_thread(
            models_manager.get_downloader().enqueue_pack,
            pack=body.pack,
        )
        return res
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except OSError as exc:
        return JSONResponse({"ok": False, "error": "file_in_use", "message": str(exc)}, status_code=409)


@router.post("/models/sam/download")
async def post_models_sam_download(body: SamVariantBody | None = Body(default=None)):
    variant = body.variant if body is not None else "sam2.1-tiny"
    try:
        dl = await asyncio.to_thread(models_manager.get_downloader().enqueue_sam2_variant, variant)
        return {"ok": True, "download": dl}
    except models_manager.DownloadConflictError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except OSError as exc:
        return JSONResponse({"ok": False, "error": "file_in_use", "message": str(exc)}, status_code=409)


@router.post("/models/download-pack")
async def post_models_download_pack(body: ModelPackBody):
    try:
        res = await asyncio.to_thread(
            models_manager.get_downloader().enqueue_pack,
            pack=body.pack,
        )
        return res
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except OSError as exc:
        return JSONResponse({"ok": False, "error": "file_in_use", "message": str(exc)}, status_code=409)


@router.post("/models/sam/delete")
async def post_models_sam_delete(body: SamVariantBody):
    try:
        return await asyncio.to_thread(models_manager.delete_sam2_variant, body.variant)
    except FileNotFoundError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    except models_manager.DownloadConflictError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except OSError as exc:
        return JSONResponse({"ok": False, "error": "file_in_use", "message": str(exc)}, status_code=409)


@router.post("/models/download-pack")
async def post_models_download_pack(body: ModelPackBody):
    try:
        res = await asyncio.to_thread(
            models_manager.get_downloader().enqueue_pack,
            pack=body.pack,
        )
        return res
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except OSError as exc:
        return JSONResponse({"ok": False, "error": "file_in_use", "message": str(exc)}, status_code=409)
