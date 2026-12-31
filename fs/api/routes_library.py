# -*- coding: utf-8 -*-
"""NoFrame Studio — Library, Media serving (lazy WebP thumbs), and Orphan Recovery routes."""
from __future__ import annotations

import mimetypes
import os
import re
import subprocess
import sys
from pathlib import Path
from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from fs.api import routes_system
from fs.core import config, history, pills as pills_mod, pipeline, queue as queue_core, sliders as sliders_mod

_SAFE_IMAGE_MIMES = {"image/png", "image/webp", "image/jpeg"}
mimetypes.add_type("image/webp", ".webp")

router = APIRouter(tags=["library"])


class LibraryDeleteBody(BaseModel):
    ids: list[str]


class LibraryBatchBookmarkBody(BaseModel):
    ids: list[str]
    bookmarked: bool


@router.get("/api/library")
def get_library(
    offset: int = Query(0, ge=0),
    limit: int = Query(40, ge=1, le=200),
    bookmarked: int = Query(0),
    model: str = Query("all"),
    lora: str = Query("all"),
    q: str = Query(""),
):
    return history.list_records(
        offset=offset,
        limit=limit,
        bookmarked_only=bool(bookmarked),
        model_filter=model,
        lora_filter=lora,
        query=q,
    )


@router.get("/api/library/{gen_id}")
def get_library_detail(gen_id: str):
    detail = history.get_record_detail(gen_id)
    if not detail:
        return JSONResponse({"error": "not_found"}, status_code=404)
    p = detail.get("params") or {}
    pill_ids = p.get("pill_ids") or p.get("pills") or []
    sliders_map = p.get("sliders") or {}
    if pill_ids:
        p_map = {item["id"]: item.get("label") or item["id"] for item in pills_mod.load()}
        detail["pill_labels"] = [p_map.get(pid, pid) for pid in pill_ids]
    else:
        detail["pill_labels"] = []
    if isinstance(sliders_map, dict) and sliders_map:
        s_map = {item["id"]: item.get("label") or item["id"] for item in sliders_mod.load()}
        detail["slider_items"] = [
            {"id": k, "label": s_map.get(k, k), "value": v} for k, v in sliders_map.items()
        ]
    else:
        detail["slider_items"] = []
    return detail


@router.post("/api/library/{gen_id}/bookmark")
def post_library_bookmark(gen_id: str):
    res = history.toggle_bookmark(gen_id)
    if not res:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return res


@router.post("/api/library/bookmark")
def post_library_batch_bookmark(body: LibraryBatchBookmarkBody):
    res = history.set_bookmarks(body.ids, body.bookmarked)
    return {"ok": True, **res}


@router.post("/api/library/{gen_id}/regenerate")
def post_library_regenerate(gen_id: str):
    try:
        params, files = pipeline.build_regenerate_spec(gen_id)
        res = queue_core.get_queue().enqueue(params, file_paths=files)
        return {"ok": True, **res}
    except KeyError:
        return JSONResponse({"error": "not_found"}, status_code=404)
    except FileNotFoundError as exc:
        error = str(exc) or "source_missing"
        missing_slots = {
            "source_missing": "Base image",
            "mask_missing": "Mask",
            "ref2_missing": "Ref 2",
            "ref3_missing": "Ref 3",
        }
        slot = missing_slots.get(error)
        if slot is None:
            return JSONResponse({"error": error}, status_code=500)
        return JSONResponse(
            {"error": error, "slot": slot, "message": f"{slot} is missing from disk"},
            status_code=409,
        )
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=500)


@router.post("/api/library/{gen_id}/reveal")
def post_library_reveal(gen_id: str, kind: str = Query("out")):
    if kind not in ("out", "raw", "ref", "mask", "ref2", "ref3"):
        return JSONResponse({"error": "invalid_kind"}, status_code=400)
    path = history.resolve_media_path(gen_id, kind)
    if not path:
        return JSONResponse({"error": "not_found"}, status_code=404)
    if sys.platform == "win32":
        subprocess.Popen(["explorer", "/select,", os.path.normpath(path)], env=config.sanitized_subprocess_env())
    return {"ok": True, "path": path}


@router.post("/api/library/delete")
def post_library_delete(body: LibraryDeleteBody):
    deleted = history.delete_records(body.ids)
    routes_system._invalidate_history_stats_cache()
    return {"ok": True, "deleted": deleted}


@router.get("/media/history/{gen_id}/{kind}")
def get_history_media(
    gen_id: str,
    kind: str,
    download: int = Query(0),
    seq: int = Query(0, ge=0),
):
    if kind not in ("out", "raw", "ref", "mask", "ref2", "ref3", "thumb"):
        return JSONResponse({"error": "invalid_kind"}, status_code=400)
    path = history.resolve_media_path(gen_id, kind)
    if not path:
        return JSONResponse({"error": "not_found"}, status_code=404)
    raw_mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
    if raw_mime in _SAFE_IMAGE_MIMES:
        media_type = raw_mime
        headers = {"Cache-Control": "public, max-age=3600"}
    else:
        media_type = "application/octet-stream"
        headers = {"Cache-Control": "public, max-age=3600", "Content-Disposition": "attachment"}
    if download:
        ext = Path(path).suffix.lower()
        if ext not in (".png", ".webp", ".jpg", ".jpeg"):
            ext = ".webp" if raw_mime == "image/webp" else ".jpg" if raw_mime == "image/jpeg" else ".png"
        base_name = f"noframe_gen{seq}_{kind}{ext}" if seq > 0 else f"noframe_{Path(path).stem}{ext}"
        dl_name = re.sub(r"[^A-Za-z0-9_.-]", "_", base_name)
        headers["Content-Disposition"] = f'attachment; filename="{dl_name}"'
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return Response(
        content=raw,
        media_type=media_type,
        headers=headers,
    )


@router.get("/api/system/orphans/scan")
def get_orphans_scan():
    files = history.scan_orphans()
    return {"count": len(files), "files": files}


@router.post("/api/system/orphans/import")
def post_orphans_import():
    stats = history.import_orphans_with_stats()
    routes_system._invalidate_history_stats_cache()
    return {"ok": True, "imported_count": stats["imported"], "skipped_limit": stats["skipped_limit"]}
