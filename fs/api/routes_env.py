# -*- coding: utf-8 -*-
"""NoFrame Studio — Environment installer & GPU detection API routes."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from fs.core import env_installer

router = APIRouter(prefix="/api", tags=["env"])


class ComfyInstallBody(BaseModel):
    target_dir: str | None = None
    cuda_tag: str | None = None
    comfy_tag: str | None = None


class LlmInstallBody(BaseModel):
    target_dir: str | None = None
    backend: str | None = None
    with_models: bool = False


@router.post("/env/inspect/comfy")
def inspect_comfy(body: ComfyInstallBody):
    try:
        info = env_installer.inspect_comfy_folder(body.target_dir or "")
        info["in_progress"] = env_installer.get_installer().installing_at(info["path"])
        return info
    except (ValueError, OSError, StopIteration) as exc:
        return JSONResponse({"error": str(exc) or "Drive unavailable"}, status_code=400)


@router.get("/env/status")
async def get_env_status():
    return await asyncio.to_thread(env_installer.get_installer().get_env_status)


@router.post("/env/install/comfy")
async def post_env_install_comfy(body: ComfyInstallBody | None = Body(default=None)):
    try:
        job = await asyncio.to_thread(
            env_installer.get_installer().start_comfy_install,
            target_dir=body.target_dir if body else None,
            cuda_tag=body.cuda_tag if body else None,
            comfy_tag=body.comfy_tag if body else None,
        )
        return {"ok": True, "job": job}
    except env_installer.InstallConflictError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    except (ValueError, RuntimeError, OSError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@router.post("/env/install/llm")
async def post_env_install_llm(body: LlmInstallBody | None = Body(default=None)):
    try:
        job = await asyncio.to_thread(
            env_installer.get_installer().start_llm_install,
            target_dir=body.target_dir if body else None,
            backend=body.backend if body else None,
            with_models=bool(body and body.with_models),
        )
        return {"ok": True, "job": job}
    except env_installer.InstallConflictError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)
    except (ValueError, RuntimeError, OSError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@router.post("/env/install/{target}/cancel")
async def post_env_install_cancel(target: str):
    if target not in ("comfy", "llm"):
        return JSONResponse({"ok": False, "error": "Invalid target"}, status_code=400)
    job = await asyncio.to_thread(env_installer.get_installer().cancel_install, target)
    if job is None:
        return JSONResponse({"ok": False, "error": "Install job not found"}, status_code=404)
    return {"ok": True, "job": job}
