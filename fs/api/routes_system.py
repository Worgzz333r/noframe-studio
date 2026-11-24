# -*- coding: utf-8 -*-
"""NoFrame Studio — System, Services IPC, Config, and UI Settings API routes."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from fs.core import comfy, config, history, queue as queue_core

router = APIRouter(prefix="/api", tags=["system"])

_HIST_STATS_CACHE: dict[str, Any] = {"dir": "", "ts": 0.0, "val": (0, 0.0)}
_HIST_STATS_TTL = 10.0


def _invalidate_history_stats_cache() -> None:
    _HIST_STATS_CACHE["ts"] = 0.0


def _tray_ipc_config() -> tuple[str | None, str | None]:
    port = os.environ.get("FS_TRAY_PORT", "").strip()
    token = os.environ.get("FS_TRAY_TOKEN", "").strip()
    return (port or None, token or None)


def _call_tray_ipc(path: str, payload: dict[str, Any] | None = None, timeout: float = 15.0) -> dict[str, Any]:
    port, token = _tray_ipc_config()
    if not port or not token:
        raise RuntimeError("tray_ipc_unavailable")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload or {}).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-FS-Token": token},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8")
        return json.loads(raw) if raw else {"ok": True}


def _count_history_records() -> tuple[int, float]:
    """Count lines in history.jsonl and compute total history folder size in MB (10s TTL cache)."""
    hdir_str = config.history_dir()
    now = time.monotonic()
    if _HIST_STATS_CACHE["dir"] == hdir_str and (now - _HIST_STATS_CACHE["ts"]) < _HIST_STATS_TTL:
        return _HIST_STATS_CACHE["val"]

    hdir = Path(hdir_str)
    jsonl = hdir / "history.jsonl"
    count = 0
    if jsonl.is_file():
        try:
            with open(jsonl, "r", encoding="utf-8") as f:
                count = sum(1 for line in f if line.strip())
        except Exception:
            count = 0
    total_bytes = 0
    if hdir.is_dir():
        try:
            for root, _dirs, files in os.walk(hdir):
                for fname in files:
                    try:
                        total_bytes += os.path.getsize(os.path.join(root, fname))
                    except OSError:
                        pass
        except Exception:
            pass
    val = (count, round(total_bytes / (1024 * 1024), 1))
    _HIST_STATS_CACHE["dir"] = hdir_str
    _HIST_STATS_CACHE["ts"] = now
    _HIST_STATS_CACHE["val"] = val
    return val


def collect_system_stats() -> dict[str, Any]:
    comfy_on = comfy.check_comfy_online()
    llm_on = comfy.check_llm_online()
    llm_model = comfy.get_llm_model_name() if llm_on else ""
    vram = comfy.get_gpu_vram_stats(comfy_online=comfy_on)
    return {
        "comfy_online": comfy_on,
        "llm_online": llm_on,
        "llm_model": llm_model,
        "gpu_name": vram["gpu_name"],
        "vram_used_gb": vram["vram_used_gb"],
        "vram_total_gb": vram["vram_total_gb"],
        "vram_pct": vram["vram_pct"],
    }


@router.get("/system/status")
def get_system_status():
    stats = collect_system_stats()
    h_count, h_mb = _count_history_records()
    port, token = _tray_ipc_config()
    return {
        **stats,
        "history_dir": config.history_dir(),
        "history_count": h_count,
        "history_size_mb": h_mb,
        "tray_ipc_available": bool(port and token),
        "comfy_url": config.comfy_url(),
        "llm_url": config.llm_url(),
    }


@router.post("/system/free-vram")
def post_free_vram():
    try:
        ok = comfy.free_vram()
        return {"ok": ok}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


class OpenFolderBody(BaseModel):
    target: str = "history"


@router.post("/system/open-folder")
def post_open_folder(body: OpenFolderBody):
    target = body.target.strip().lower()
    if target == "history":
        folder = config.history_dir()
    elif target == "comfy":
        folder = config.comfy_dir()
    else:
        return JSONResponse({"error": "invalid_target"}, status_code=400)

    if not folder or folder.startswith("\\\\") or folder.startswith("//"):
        return JSONResponse({"error": "invalid_folder"}, status_code=400)
    os.makedirs(folder, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(folder)  # type: ignore[attr-defined]
    return {"ok": True, "path": folder}


class BrowseDirBody(BaseModel):
    initial_dir: str | None = None


@router.post("/system/browse-dir")
def post_browse_dir(body: BrowseDirBody):
    initial = (body.initial_dir or config.history_dir() or str(config.ROOT_DIR)).strip()
    port, token = _tray_ipc_config()
    if port and token:
        try:
            res = _call_tray_ipc("/browse-dir", {"initial_dir": initial}, timeout=120.0)
            return {"ok": True, "path": res.get("path") or ""}
        except Exception:
            pass

    # Fallback: isolated Tk subprocess so FastAPI worker threads never touch tkinter
    script = (
        "import sys, tkinter as tk; from tkinter import filedialog; "
        "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
        "p = filedialog.askdirectory(initialdir=sys.argv[1] if len(sys.argv)>1 else ''); "
        "r.destroy(); print(p or '', end='')"
    )
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        out = subprocess.check_output(
            [sys.executable, "-c", script, initial],
            timeout=120,
            creationflags=flags,
            text=True,
        )
        return {"ok": True, "path": out.strip()}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@router.post("/system/service/{svc}/{action}")
def post_service_action(svc: str, action: str):
    if svc not in ("comfy", "llm") or action not in ("start", "stop", "restart"):
        return JSONResponse({"error": "invalid_service_or_action"}, status_code=400)
    try:
        res = _call_tray_ipc(f"/service/{svc}/{action}", {}, timeout=10.0)
        return {"ok": True, **res}
    except RuntimeError:
        return JSONResponse(
            {
                "ok": False,
                "error": "tray_ipc_unavailable",
                "message": "System tray IPC is unavailable (UI was started without fs_tray.py).",
            },
            status_code=503,
        )
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


@router.get("/config")
def get_config():
    return config.get_app_config()


class ConfigUpdateBody(BaseModel):
    comfy_dir: str | None = None
    comfy_url: str | None = None
    llm_dir: str | None = None
    llm_url: str | None = None
    output_dir: str | None = None
    auto_start_comfy: bool | None = None
    auto_start_llm: bool | None = None
    history_limit: int | None = None
    save_format: str | None = None
    confirm: bool = False


@router.put("/config")
def put_config(body: ConfigUpdateBody):
    patch = body.model_dump(exclude_none=True, exclude={"confirm"})
    if "output_dir" in patch:
        new_out = str(patch["output_dir"]).strip()
        cur_out = str(config.history_dir()).strip()
        if new_out and os.path.normcase(os.path.abspath(new_out)) != os.path.normcase(os.path.abspath(cur_out)):
            snap = queue_core.get_queue().snapshot()
            if snap.get("running") or snap.get("current_job") or (snap.get("items") or []):
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "queue_active",
                        "message": "Cannot change Output / History directory while generation queue is active. Wait or stop the queue first.",
                    },
                    status_code=409,
                )
    if "history_limit" in patch:
        new_lim = int(patch["history_limit"])
        non_bm_count = history.count_non_bookmarked()
        if new_lim > 0 and non_bm_count > new_lim and not body.confirm:
            return {
                "requires_confirm": True,
                "will_delete_count": non_bm_count - new_lim,
                "current_count": non_bm_count,
                "new_limit": new_lim,
            }
    try:
        updated = config.save_app_config(patch)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    trimmed = 0
    if "history_limit" in patch and int(patch["history_limit"]) > 0:
        trimmed = history.apply_retention(int(patch["history_limit"]))
    _invalidate_history_stats_cache()
    return {"ok": True, "config": updated, "trimmed": trimmed}


class ConfigTestBody(BaseModel):
    comfy_dir: str | None = None
    comfy_url: str | None = None
    llm_dir: str | None = None
    llm_url: str | None = None
    output_dir: str | None = None


@router.post("/config/test")
def post_config_test(body: ConfigTestBody):
    from urllib.parse import urlparse

    c_url = (body.comfy_url or config.comfy_url()).strip()
    l_url = (body.llm_url or config.llm_url()).strip()
    c_dir = (body.comfy_dir or config.comfy_dir()).strip()
    l_dir = (body.llm_dir or config.llm_dir()).strip()
    o_dir = (body.output_dir or config.history_dir()).strip()

    def _safe_http(u: str) -> bool:
        p = urlparse(u)
        return p.scheme in ("http", "https") and bool(p.netloc)

    return {
        "comfy_online": comfy.check_comfy_online(c_url, timeout=2.0) if _safe_http(c_url) else False,
        "llm_online": comfy.check_llm_online(l_url, timeout=2.0) if _safe_http(l_url) else False,
        "comfy_dir_exists": bool(c_dir) and not c_dir.startswith(("\\\\", "//")) and os.path.isdir(c_dir),
        "llm_dir_exists": bool(l_dir) and not l_dir.startswith(("\\\\", "//")) and os.path.isdir(l_dir),
        "output_dir_exists": bool(o_dir) and not o_dir.startswith(("\\\\", "//")) and os.path.isdir(o_dir),
    }


@router.get("/ui-settings")
def get_ui_settings():
    return config.load_ui_settings()


@router.put("/ui-settings")
def put_ui_settings(patch: dict[str, Any]):
    return config.save_ui_settings(patch)


@router.post("/ui-settings/reset")
def post_ui_settings_reset():
    return {"ok": True, "settings": config.reset_ui_settings()}
