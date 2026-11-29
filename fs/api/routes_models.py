# -*- coding: utf-8 -*-
"""NoFrame Studio — Models inventory and resumable HuggingFace download API routes."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from fs.core import models_manager

router = APIRouter(prefix="/api", tags=["models"])


class ModelDownloadBody(BaseModel):
    catalog_id: str | None = None
    custom_url: str | None = None
    slot: str | None = None
    filename: str | None = None
    activate: bool = True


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


@router.post("/models/downloads/clear")
async def post_models_downloads_clear():
    cleared = await asyncio.to_thread(models_manager.get_downloader().clear_finished)
    return {"ok": True, "cleared": cleared}
