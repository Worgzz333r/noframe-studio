# -*- coding: utf-8 -*-
"""NoFrame Studio — Models inventory, local import, and resumable downloader API routes."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from fs.core import env_installer, models_manager, queue as queue_core

router = APIRouter(prefix="/api", tags=["models"])


class ModelDownloadBody(BaseModel):
    catalog_id: str | None = None
    custom_url: str | None = None
    slot: str | None = None
    filename: str | None = None
    sha256: str | None = None
    activate: bool = True


class ModelImportBody(BaseModel):
    slot: str
    source_path: str
    mode: str = "copy"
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


def _enqueue_model_download_sync(body: ModelDownloadBody) -> dict:
    cat_item = models_manager.get_catalog_item(body.catalog_id) or {}
    slot = cat_item.get("slot") or body.slot
    grp = models_manager.MODEL_SLOTS.get(slot, {}).get("group")
    inst = env_installer.get_installer()
    allow_weights = (
        (grp == "comfy" and inst.comfy_download_target())
        or (grp == "llm" and inst.is_installing("llm"))
    )
    return models_manager.get_downloader().enqueue(
        catalog_id=body.catalog_id,
        custom_url=body.custom_url,
        slot=body.slot,
        filename=body.filename,
        expected_sha256=body.sha256,
        activate=body.activate,
        require_engine=not allow_weights,
    )


@router.post("/models/download")
async def post_models_download(body: ModelDownloadBody):
    try:
        dl = await asyncio.to_thread(_enqueue_model_download_sync, body)
        return {"ok": True, "download": dl}
    except models_manager.EngineNotInstalledError as exc:
        return JSONResponse({"ok": False, "error": "missing_engine", "message": str(exc)}, status_code=409)
    except models_manager.DownloadConflictError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except OSError as exc:
        return JSONResponse({"ok": False, "error": "file_in_use", "message": str(exc)}, status_code=409)


@router.post("/models/import")
async def post_models_import(body: ModelImportBody):
    try:
        res = await asyncio.to_thread(
            models_manager.import_local_model,
            body.slot,
            body.source_path,
            mode=body.mode,
            filename=body.filename,
            activate=body.activate,
        )
        return res
    except FileNotFoundError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
    except models_manager.DownloadConflictError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except RuntimeError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    except OSError as exc:
        return JSONResponse({"ok": False, "error": "file_in_use", "message": str(exc)}, status_code=409)


def _enqueue_model_pack_sync(pack: str) -> dict:
    inst = env_installer.get_installer()
    comfy_packs = {"required", "flux2_klein_nvfp4", "flux2_klein_fp8", "z_image_turbo"}
    allow_pack = (
        (pack in comfy_packs and inst.comfy_download_target())
        or (pack == "llm" and inst.is_installing("llm"))
    )
    return models_manager.get_downloader().enqueue_pack(
        pack=pack,
        require_engine=not allow_pack,
    )


@router.post("/models/download-pack")
async def post_models_download_pack(body: ModelPackBody):
    try:
        res = await asyncio.to_thread(_enqueue_model_pack_sync, body.pack)
        return res
    except models_manager.EngineNotInstalledError as exc:
        return JSONResponse({"ok": False, "error": "missing_engine", "message": str(exc)}, status_code=409)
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
