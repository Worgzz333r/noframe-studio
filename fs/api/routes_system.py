# -*- coding: utf-8 -*-
"""NoFrame Studio — System, Services IPC, Config, and UI Settings API routes."""
from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from http.client import HTTPException
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator

from fs import APP_VERSION
from fs.core import comfy, config, env_installer, history, models_manager, queue as queue_core, sam_wand

router = APIRouter(prefix="/api", tags=["system"])

_HIST_STATS_CACHE: dict[str, Any] = {"dir": "", "ts": 0.0, "val": (0, 0.0)}
_HIST_STATS_TTL = 10.0
_HIST_STATS_LOCK = threading.Lock()


def _invalidate_history_stats_cache() -> None:
    with _HIST_STATS_LOCK:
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
    with comfy.open_url(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8")
        return json.loads(raw) if raw else {"ok": True}


def _count_history_records() -> tuple[int, float]:
    """Count records in history.jsonl and compute total history folder size in MB (10s TTL cache)."""
    hdir_str = config.history_dir()
    now = time.monotonic()
    with _HIST_STATS_LOCK:
        if _HIST_STATS_CACHE["dir"] == hdir_str and (now - _HIST_STATS_CACHE["ts"]) < _HIST_STATS_TTL:
            return _HIST_STATS_CACHE["val"]

    hdir = Path(hdir_str)
    try:
        count = len(history.read_all())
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
    with _HIST_STATS_LOCK:
        _HIST_STATS_CACHE["dir"] = hdir_str
        _HIST_STATS_CACHE["ts"] = now
        _HIST_STATS_CACHE["val"] = val
    return val


_READINESS_TTL_S = 10.0
_QWEN_REQUIRED_NODES = ("TextEncodeQwenImage21", "QwenImage21Cache")
_QWEN_MODEL_LOADERS = (("UNETLoader", "unet_name"), ("CLIPLoader", "clip_name"), ("VAELoader", "vae_name"))
_comfy_ready_cache: tuple[float, tuple[bool, str, str, str, str, str], tuple[bool, str]] | None = None
_comfy_ready_lock = threading.Lock()


def _live_qwen_readiness(url: str, model_names: tuple[str, str, str]) -> tuple[bool, str]:
    try:
        for node in _QWEN_REQUIRED_NODES:
            if comfy.get_object_info(node, base_url=url, raise_on_error=True) is None:
                return (False, "missing_nodes")
        for (node, input_key), name in zip(_QWEN_MODEL_LOADERS, model_names):
            info = comfy.get_object_info(node, base_url=url, raise_on_error=True)
            if info is None:
                return (False, "missing_nodes")
            choices = comfy.extract_loader_choices(info, node, input_key)
            # ComfyUI validates model names against loader choices, including the relative folder.
            if name.replace("\\", "/").lower() not in {choice.replace("\\", "/").lower() for choice in choices}:
                return (False, "missing_models")
    except (OSError, ValueError, HTTPException):
        return (False, "readiness_unavailable")
    return (True, "")


def _comfy_readiness(comfy_online: bool = False, *, use_cache: bool = False) -> tuple[bool, str]:
    """Check the live Qwen workflow online or the local launch prerequisites offline."""
    global _comfy_ready_cache
    model_names = (config.comfy_unet(), config.comfy_clip(), config.comfy_vae())
    cdir = config.comfy_dir() if not comfy_online else ""
    resolved_py = config.resolve_comfy_python(cdir) if cdir else ""
    target = config.comfy_url() if comfy_online else cdir
    key = (comfy_online, target, *model_names, resolved_py)
    now = time.monotonic()
    if use_cache:
        with _comfy_ready_lock:
            if (
                _comfy_ready_cache is not None
                and (now - _comfy_ready_cache[0]) < _READINESS_TTL_S
                and _comfy_ready_cache[1] == key
            ):
                return _comfy_ready_cache[2]

    main_py = os.path.join(cdir, "main.py") if cdir else ""
    if comfy_online:
        res = _live_qwen_readiness(target, model_names)
    elif not cdir or not os.path.isfile(main_py) or not env_installer.is_python_home_valid(resolved_py):
        res = (False, "missing_engine")
    elif config.missing_comfy_models(cdir):
        res = (False, "missing_models")
    else:
        res = (True, "")

    with _comfy_ready_lock:
        if _comfy_ready_cache is None or now >= _comfy_ready_cache[0]:
            _comfy_ready_cache = (now, key, res)
    return res


def _llm_readiness(llm_online: bool = False) -> tuple[bool, str]:
    """Return (runnable, missing_reason) for local LLM Sidecar (engine + non-empty model + mmproj)."""
    if llm_online:
        return (True, "")
    ldir = config.llm_dir()
    exe_path = os.path.join(ldir, "llama-server.exe") if ldir else ""
    if not ldir or not os.path.isfile(exe_path):
        return (False, "missing_engine")
    m_path = config.resolve_llm_file(ldir, config.llm_model())
    mm_path = config.resolve_llm_file(ldir, config.llm_mmproj())
    if not config._is_nonempty_file(m_path) or not config._is_nonempty_file(mm_path):
        return (False, "missing_model")
    return (True, "")


def collect_system_stats(cache_readiness: bool = False) -> dict[str, Any]:
    comfy_on = comfy.check_comfy_online()
    llm_on = comfy.check_llm_online()
    comfy_ready, comfy_missing = _comfy_readiness(comfy_on, use_cache=cache_readiness)
    llm_ready, llm_missing = _llm_readiness(llm_on)
    llm_model = comfy.get_llm_model_name() if llm_on else ""
    transfer_busy = models_manager.is_any_transfer_active()
    vram = comfy.get_gpu_vram_stats(
        comfy_online=comfy_on,
        allow_nvidia_smi_cache=True,
        skip_nvidia_smi_when_cached=transfer_busy,
    )
    return {
        "comfy_online": comfy_on,
        "llm_online": llm_on,
        "comfy_ready": comfy_ready,
        "comfy_missing": comfy_missing,
        "llm_ready": llm_ready,
        "llm_missing": llm_missing,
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
    svc_errors, svc_error_seqs = _fetch_tray_service_error_state(timeout=0.4) if (port and token) else ({}, {})
    return {
        **stats,
        "version": APP_VERSION,
        "history_dir": config.history_dir(),
        "history_count": h_count,
        "history_size_mb": h_mb,
        "tray_ipc_available": bool(port and token),
        "service_errors": svc_errors,
        "service_error_seqs": svc_error_seqs,
        "comfy_url": config.comfy_url(),
        "llm_url": config.llm_url(),
        "comfy_unet": config.comfy_unet(),
        "llm_model_config": config.llm_model(),
    }


@router.post("/system/free-vram")
def post_free_vram():
    try:
        ok = comfy.free_vram()
        return {"ok": ok}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


def _fetch_tray_service_error_state(timeout: float = 0.8) -> tuple[dict[str, str], dict[str, int]]:
    try:
        res = _call_tray_ipc("/service-errors", {}, timeout=timeout)
        errs = res.get("errors") if isinstance(res, dict) else None
        seqs = res.get("seqs") if isinstance(res, dict) else None
        out_errs = {str(k): str(v) for k, v in errs.items() if v} if isinstance(errs, dict) else {}
        out_seqs: dict[str, int] = {}
        if isinstance(seqs, dict):
            for k, v in seqs.items():
                try:
                    out_seqs[str(k)] = int(v)
                except (TypeError, ValueError):
                    pass
        return out_errs, out_seqs
    except Exception:
        pass
    return {}, {}


def _fetch_tray_service_errors(timeout: float = 0.8) -> dict[str, str]:
    errs, _seqs = _fetch_tray_service_error_state(timeout=timeout)
    return errs


def _match_model_in_choices(choices: list[str], filename: str) -> bool:
    target = (filename or "").strip().replace("\\", "/").lower()
    if not target:
        return False
    has_subdir = "/" in target
    for c in choices:
        c_norm = str(c).strip().replace("\\", "/").lower()
        if has_subdir:
            if c_norm == target:
                return True
        elif c_norm == target or os.path.basename(c_norm) == target:
            return True
    return False


def _python_has_torch(py_path: str) -> bool | None:
    """Fast check whether py_path has PyTorch installed without importing torch."""
    if not py_path or not os.path.isfile(py_path):
        return False
    p = Path(py_path)
    if not config._PYTHON_EXE_RX.fullmatch(p.name):
        return False
    for sp_root in (p.parent.parent, p.parent):
        if (sp_root / "Lib" / "site-packages" / "torch").is_dir():
            return True
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        proc = subprocess.run(
            [
                py_path,
                "-c",
                "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('torch') is not None else 1)",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            creationflags=flags,
            env=config.sanitized_subprocess_env(),
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return None


def _find_model_file(base_dir: str, rel_folders: tuple[str, ...], filename: str) -> str | None:
    return config.find_comfy_model_file(base_dir, rel_folders, filename)


def _tail_log_lines(path: Path, max_lines: int = 40) -> list[str]:
    if not path.is_file():
        return []
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            window = max(65536, max_lines * 512)
            start = max(0, size - window)
            f.seek(start)
            raw = f.read()
        if start > 0 and raw:
            nl_pos = raw.find(b"\n")
            if nl_pos != -1:
                raw = raw[nl_pos + 1 :]
        lines = raw.decode("utf-8", errors="replace").splitlines()
        return lines[-max_lines:]
    except OSError as exc:
        return [f"<unreadable: {exc}>"]


def collect_preflight() -> dict[str, Any]:
    """Run environment and model/node readiness checks for ComfyUI and LLM sidecar."""
    cdir = config.comfy_dir()
    ldir = config.llm_dir()
    c_url = config.comfy_url()
    l_url = config.llm_url()
    comfy_on = comfy.check_comfy_online(c_url, timeout=1.5)
    llm_on = comfy.check_llm_online(l_url, timeout=1.5)
    service_errors = _fetch_tray_service_errors()

    explicit_py = config.comfy_python()
    resolved_py = config.resolve_comfy_python(cdir)
    py_source = "custom" if explicit_py else "auto"

    checks: list[dict[str, Any]] = []

    # 1. ComfyUI directory & main.py
    main_py = os.path.join(cdir, "main.py") if cdir else ""
    cdir_ok = bool(cdir and os.path.isdir(cdir) and os.path.isfile(main_py))
    checks.append(
        {
            "id": "comfy_dir",
            "group": "comfy",
            "label": "ComfyUI Directory",
            "status": "ok" if cdir_ok else "missing",
            "required": True,
            "detail": cdir if cdir_ok else f"Missing main.py in {cdir or '(empty)'}",
        }
    )

    # 2. ComfyUI Python executable + PyTorch check
    py_ok = bool(resolved_py and os.path.isfile(resolved_py))
    if not py_ok:
        py_status = "missing"
        py_detail = f"Not found: {resolved_py or '(empty)'}"
    elif not env_installer.is_python_home_valid(resolved_py):
        py_status = "missing"
        py_detail = f"{resolved_py} ({py_source}) — venv base Python is missing; click Install / Update ComfyUI to repair"
    else:
        has_torch = _python_has_torch(resolved_py)
        if has_torch is False and not comfy_on:
            py_status = "missing"
            py_detail = f"{resolved_py} ({py_source}) — PyTorch not installed; set ComfyUI Python in Advanced Launch & Path Overrides"
        elif has_torch is False and comfy_on:
            py_status = "warn"
            py_detail = f"{resolved_py} ({py_source}) — PyTorch not installed (ComfyUI is running externally; set ComfyUI Python for tray launch)"
        else:
            py_status = "ok"
            py_detail = f"{resolved_py} ({py_source})"

    checks.append(
        {
            "id": "comfy_python",
            "group": "comfy",
            "label": "ComfyUI Python",
            "status": py_status,
            "required": True,
            "detail": py_detail,
        }
    )

    # 3-5. Required Qwen 2.1 models (prefer live /object_info when ComfyUI is online, fallback to disk)
    model_specs = [
        (
            "model_unet",
            "Qwen 2.1 UNET",
            config.comfy_unet(),
            "UNETLoader",
            "unet_name",
            ("models/diffusion_models", "models/unet"),
            True,
        ),
        (
            "model_clip",
            "Qwen3-VL CLIP",
            config.comfy_clip(),
            "CLIPLoader",
            "clip_name",
            ("models/text_encoders", "models/clip"),
            True,
        ),
        (
            "model_vae",
            "Qwen 2.1 VAE",
            config.comfy_vae(),
            "VAELoader",
            "vae_name",
            ("models/vae",),
            True,
        ),
    ]
    for cid, label, fname, node_name, input_key, folders, req in model_specs:
        found_online = False
        if comfy_on:
            info = comfy.get_object_info(node_name, base_url=c_url, timeout=2.0)
            choices = comfy.extract_loader_choices(info, node_name, input_key)
            found_online = _match_model_in_choices(choices, fname)
        found_disk = _find_model_file(cdir, folders, fname)
        ok = found_online or bool(found_disk)
        detail = fname
        if ok and found_online and not found_disk:
            detail = f"{fname} (via ComfyUI)"
        elif not ok:
            detail = f"Missing {fname} in {', '.join(folders)}"
        checks.append(
            {
                "id": cid,
                "group": "comfy",
                "label": label,
                "status": "ok" if ok else "missing",
                "required": req,
                "detail": detail,
            }
        )

    # 6. Native Qwen 2.1 nodes (verified when ComfyUI is online)
    if comfy_on:
        has_enc = comfy.get_object_info("TextEncodeQwenImage21", base_url=c_url, timeout=2.0) is not None
        has_cache = comfy.get_object_info("QwenImage21Cache", base_url=c_url, timeout=2.0) is not None
        missing_nodes = []
        if not has_enc:
            missing_nodes.append("TextEncodeQwenImage21")
        if not has_cache:
            missing_nodes.append("QwenImage21Cache")
        checks.append(
            {
                "id": "nodes_qwen21",
                "group": "comfy",
                "label": "Qwen 2.1 ComfyUI Nodes",
                "status": "ok" if not missing_nodes else "missing",
                "required": True,
                "detail": "TextEncodeQwenImage21, QwenImage21Cache"
                if not missing_nodes
                else f"Missing node(s): {', '.join(missing_nodes)}",
            }
        )
    else:
        checks.append(
            {
                "id": "nodes_qwen21",
                "group": "comfy",
                "label": "Qwen 2.1 ComfyUI Nodes",
                "status": "skipped",
                "required": True,
                "detail": "Start ComfyUI to verify native Qwen 2.1 nodes",
            }
        )

    # 7. Optional upscaler
    upscaler_name = config.comfy_upscaler()
    us_online = False
    if comfy_on:
        us_info = comfy.get_object_info("UpscaleModelLoader", base_url=c_url, timeout=2.0)
        us_choices = comfy.extract_loader_choices(us_info, "UpscaleModelLoader", "model_name")
        us_online = _match_model_in_choices(us_choices, upscaler_name)
    us_disk = _find_model_file(cdir, ("models/upscale_models",), upscaler_name)
    us_ok = us_online or bool(us_disk)
    checks.append(
        {
            "id": "model_ultrasharp",
            "group": "comfy",
            "label": "Upscaler Model",
            "status": "ok" if us_ok else "warn",
            "required": False,
            "detail": upscaler_name if us_ok else f"Optional ({upscaler_name}) — only needed for 4x-UltraSharp upscale",
        }
    )

    if sys.platform == "win32":
        vc_dll = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "vcruntime140.dll")
        vc_ok = os.path.isfile(vc_dll)
        checks.append(
            {
                "id": "vc_redist",
                "group": "comfy",
                "label": "Visual C++ Redistributable (x64)",
                "status": "ok" if vc_ok else "warn",
                "required": False,
                "detail": "vcruntime140.dll OK"
                if vc_ok
                else "Missing vcruntime140.dll — install Microsoft VC++ 2015–2022 Redistributable (x64) for llama.cpp / SAM 2.1 / PyTorch",
            }
        )

    # 8-10. Optional LLM Sidecar
    llm_exe = os.path.join(ldir, "llama-server.exe") if ldir else ""
    llm_exe_ok = bool(ldir and os.path.isfile(llm_exe))
    checks.append(
        {
            "id": "llm_exe",
            "group": "llm",
            "label": "llama-server.exe",
            "status": "ok" if llm_exe_ok else "warn",
            "required": False,
            "detail": llm_exe if llm_exe_ok else "Optional — needed for Auto-enhance & Studio AI Complete",
        }
    )

    llm_m_name = config.llm_model()
    llm_m_path = config.resolve_llm_file(ldir, llm_m_name) if ldir else llm_m_name
    llm_m_ok = bool(ldir and os.path.isfile(llm_m_path))
    checks.append(
        {
            "id": "llm_model",
            "group": "llm",
            "label": "LLM Sidecar Model",
            "status": "ok" if llm_m_ok else "warn",
            "required": False,
            "detail": llm_m_name if llm_m_ok else f"Missing: {llm_m_path}",
        }
    )

    llm_mm_name = config.llm_mmproj()
    llm_mm_path = config.resolve_llm_file(ldir, llm_mm_name) if ldir else llm_mm_name
    llm_mm_ok = bool(ldir and os.path.isfile(llm_mm_path))
    checks.append(
        {
            "id": "llm_mmproj",
            "group": "llm",
            "label": "LLM Vision MMProj",
            "status": "ok" if llm_mm_ok else "warn",
            "required": False,
            "detail": llm_mm_name if llm_mm_ok else f"Missing: {llm_mm_path}",
        }
    )

    req_checks = [c for c in checks if c["required"] and c["status"] != "skipped"]
    ok_count = sum(1 for c in req_checks if c["status"] == "ok")
    missing_required = sum(1 for c in req_checks if c["status"] == "missing")
    warnings = sum(1 for c in checks if not c["required"] and c["status"] in ("missing", "warn"))

    return {
        "comfy_online": comfy_on,
        "llm_online": llm_on,
        "resolved_comfy_python": resolved_py,
        "comfy_python_source": py_source,
        "service_errors": service_errors,
        "checks": checks,
        "summary": {
            "ready": missing_required == 0,
            "ok_count": ok_count,
            "required_total": len(req_checks),
            "missing_required": missing_required,
            "warnings": warnings,
        },
    }


@router.get("/system/preflight")
def get_system_preflight():
    return collect_preflight()


_WIN_USER_PATH_RE = re.compile(
    r"([A-Za-z]:(?:\\\\|\\|/)+Users(?:\\\\|\\|/)+)([^\\/\"'\r\n]{1,80}?(?=(?:\\\\|\\|/|\s*[\"'\r\n]|$))|[^\\/\s\"']+)",
    re.IGNORECASE,
)
_LOG_PROMPT_JSON_RE = re.compile(
    r'("(?:prompt|final_prompt|negative_prompt|prompt_raw|content)"\s*:\s*")((?:\\.|[^"\\])*)(")',
    re.IGNORECASE,
)
_DIAG_SECRET_RES = (
    (re.compile(r"(Authorization\s*:\s*Bearer\s+)[^\s\"']+", re.IGNORECASE), r"\1<REDACTED>"),
    (re.compile(r"\bhf_[A-Za-z0-9]{10,}\b"), "<REDACTED_HF_TOKEN>"),
    (re.compile(r"((?:X-FS-Token|LLAMA_API_KEY|CIVITAI_TOKEN|HF_TOKEN|HUGGINGFACE_HUB_TOKEN)\s*[:=]\s*[\"']?)[^\s\"',;}]+", re.IGNORECASE), r"\1<REDACTED>"),
)


def sanitize_diagnostics_text(text: str) -> str:
    """Mask local Windows usernames/home paths, secrets, and potential user prompts in log tails."""
    masked = text
    home = os.path.expanduser("~")
    if home and len(home) > 3:
        m_home = re.match(r"^([A-Za-z]:[\\/]+Users[\\/]+)([^\\/]+)$", home, re.IGNORECASE)
        if m_home:
            home_user = m_home.group(2)
            masked = re.sub(
                rf"([A-Za-z]:(?:\\\\|\\|/)+Users(?:\\\\|\\|/)+){re.escape(home_user)}",
                r"\1<USER>",
                masked,
                flags=re.IGNORECASE,
            )
        else:
            for variant in dict.fromkeys((home, home.replace("\\", "/"), home.replace("\\", "\\\\"))):
                masked = masked.replace(variant, "<HOME>")
    masked = _WIN_USER_PATH_RE.sub(r"\1<USER>", masked)
    for rx, repl in _DIAG_SECRET_RES:
        masked = rx.sub(repl, masked)

    out_lines: list[str] = []
    in_log_section = False
    for line in masked.splitlines():
        if line.startswith("=== ") and "_log.txt" in line:
            in_log_section = True
            out_lines.append(line)
            continue
        if in_log_section:
            line = _LOG_PROMPT_JSON_RE.sub(r"\1<REDACTED>\3", line)
        out_lines.append(line)
    return "\n".join(out_lines)


@router.get("/system/diagnostics")
def get_system_diagnostics():
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    stats = collect_system_stats()
    preflight = collect_preflight()
    cfg_data = config.get_app_config()
    summary = preflight["summary"]

    lines = [
        f"NoFrame Studio Diagnostics ({ts})",
        f"Version: {APP_VERSION}",
        f"OS: {platform.platform()}",
        f"Python: {sys.version.split()[0]}",
        f"GPU: {stats.get('gpu_name')} | VRAM: {stats.get('vram_used_gb')} / {stats.get('vram_total_gb')} GB ({stats.get('vram_pct')}%)",
        f"Services: ComfyUI={'ONLINE' if preflight['comfy_online'] else 'OFFLINE'} | LLM={'ONLINE' if preflight['llm_online'] else 'OFFLINE'}",
        "",
        "=== Config ===",
        json.dumps(cfg_data, ensure_ascii=False, indent=2),
        "",
        f"=== Preflight ({summary['ok_count']}/{summary['required_total']} required, {summary['missing_required']} missing, {summary['warnings']} warnings) ===",
    ]
    tag_map = {"ok": "OK", "missing": "MISSING", "warn": "WARN", "skipped": "SKIP"}
    for c in preflight["checks"]:
        tag = tag_map.get(c["status"], c["status"].upper())
        lines.append(f"[{tag}] {c['label']}: {c['detail']}")

    svc_errs = preflight.get("service_errors") or {}
    if svc_errs:
        lines.extend(["", "=== Tray Service Errors ==="])
        for k, v in svc_errs.items():
            lines.append(f"{k}: {v}")

    logs_dir = config.ROOT_DIR / "logs"
    for fname in ("ui_log.txt", "comfy_log.txt", "llm_log.txt"):
        tail = _tail_log_lines(logs_dir / fname, max_lines=40)
        lines.extend(["", f"=== {fname} (last {len(tail)} lines) ==="])
        lines.extend(tail if tail else ["<empty or missing>"])

    return {"text": sanitize_diagnostics_text("\n".join(lines)), "generated_at": ts}


def _resolve_model_folder(cdir: str, primary_rel: str, fallback_rel: str, active_name: str) -> str:
    primary = os.path.join(cdir, primary_rel)
    fallback = os.path.join(cdir, fallback_rel)
    act = (active_name or "").strip().replace("/", os.sep).replace("\\", os.sep)
    if act and not os.path.isabs(act):
        if not os.path.isfile(os.path.join(primary, act)) and os.path.isfile(os.path.join(fallback, act)):
            return fallback
    return primary


class OpenFolderBody(BaseModel):
    target: str = "history"


@router.post("/system/open-folder")
def post_open_folder(body: OpenFolderBody):
    target = body.target.strip().lower()
    if target == "history":
        folder = config.history_dir()
    elif target == "comfy":
        folder = config.comfy_dir()
    elif target == "comfy_unet":
        folder = _resolve_model_folder(config.comfy_dir(), os.path.join("models", "diffusion_models"), os.path.join("models", "unet"), config.comfy_unet())
    elif target == "comfy_clip":
        folder = _resolve_model_folder(config.comfy_dir(), os.path.join("models", "text_encoders"), os.path.join("models", "clip"), config.comfy_clip())
    elif target == "comfy_vae":
        folder = os.path.join(config.comfy_dir(), "models", "vae")
    elif target == "comfy_upscaler":
        folder = os.path.join(config.comfy_dir(), "models", "upscale_models")
    elif target == "comfy_loras":
        folder = os.path.join(config.comfy_dir(), "models", "loras")
    elif target == "llm":
        folder = config.llm_dir()
    elif target == "llm_models":
        folder = os.path.join(config.llm_dir(), "models")
    elif target == "sam2":
        folder = str(config.ROOT_DIR / "models")
    elif target == "logs":
        folder = str(config.ROOT_DIR / "logs")
    else:
        return JSONResponse({"error": "invalid_target"}, status_code=400)

    if not folder or folder.startswith("\\\\") or folder.startswith("//") or os.path.isfile(folder):
        return JSONResponse({"error": "invalid_folder"}, status_code=400)
    try:
        os.makedirs(folder, exist_ok=True)
        if not os.path.isdir(folder):
            return JSONResponse({"error": "invalid_folder"}, status_code=400)
        if sys.platform == "win32":
            os.startfile(folder)  # type: ignore[attr-defined]
    except OSError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    return {"ok": True, "path": folder}


def _resolve_existing_browse_dir(raw: str | None) -> str:
    candidate = config.resolve_path(raw) if raw and raw.strip() else ""
    cur = candidate
    while cur and not os.path.isdir(cur):
        parent = os.path.dirname(cur)
        if parent == cur:
            cur = ""
            break
        cur = parent
    if cur and os.path.isdir(cur):
        return cur
    hdir = config.history_dir()
    if hdir and os.path.isdir(hdir):
        return hdir
    return str(config.ROOT_DIR)


_BROWSE_LOCK = threading.Lock()


class BrowseDirBody(BaseModel):
    initial_dir: str | None = None


class BrowseFileBody(BaseModel):
    initial_dir: str | None = None
    slot: str | None = None


@router.post("/system/browse-dir")
def post_browse_dir(body: BrowseDirBody):
    if not _BROWSE_LOCK.acquire(blocking=False):
        return JSONResponse({"ok": False, "error": "dialog_already_open"}, status_code=409)
    try:
        initial = _resolve_existing_browse_dir(body.initial_dir)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        out = subprocess.check_output(
            [sys.executable, "-X", "utf8", "-m", "fs.core.folder_dialog", initial],
            cwd=str(config.ROOT_DIR),
            timeout=120,
            creationflags=flags,
            env=config.sanitized_subprocess_env(),
            text=True,
            encoding="utf-8",
        )
        return {"ok": True, "path": out.strip()}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    finally:
        _BROWSE_LOCK.release()


@router.post("/system/browse-file")
def post_browse_file(body: BrowseFileBody):
    if not _BROWSE_LOCK.acquire(blocking=False):
        return JSONResponse({"ok": False, "error": "dialog_already_open"}, status_code=409)
    try:
        initial = _resolve_existing_browse_dir(body.initial_dir)
        slot_def = models_manager.MODEL_SLOTS.get((body.slot or "").strip())
        exts_csv = ",".join(slot_def["exts"]) if slot_def else ".safetensors,.gguf,.ckpt,.pth,.pt,.bin"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        out = subprocess.check_output(
            [sys.executable, "-X", "utf8", "-m", "fs.core.folder_dialog", "--file", initial, exts_csv],
            cwd=str(config.ROOT_DIR),
            timeout=120,
            creationflags=flags,
            env=config.sanitized_subprocess_env(),
            text=True,
            encoding="utf-8",
        )
        return {"ok": True, "path": out.strip()}
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    finally:
        _BROWSE_LOCK.release()


@router.post("/system/service/{svc}/{action}")
def post_service_action(svc: str, action: str):
    if svc not in ("comfy", "llm") or action not in ("start", "stop", "restart"):
        return JSONResponse({"error": "invalid_service_or_action"}, status_code=400)
    if svc == "comfy" and (action == "restart" or (action == "start" and not comfy.check_comfy_online())):
        comfy_ready, comfy_missing = _comfy_readiness()
        if not comfy_ready:
            msg = (
                "ComfyUI engine is not installed or Python runtime is missing — install ComfyUI in Settings first."
                if comfy_missing == "missing_engine"
                else "Required Qwen 2.1 models (UNET / CLIP / VAE) are missing — download them in Settings first."
            )
            return JSONResponse({"ok": False, "error": comfy_missing, "message": msg}, status_code=409)
    if svc == "llm" and action in ("start", "restart"):
        llm_online_check = False if action == "restart" else comfy.check_llm_online()
        llm_ready, llm_missing = _llm_readiness(llm_online_check)
        if not llm_ready:
            msg = (
                "llama.cpp (llama-server.exe) is not installed — install it in Settings first."
                if llm_missing == "missing_engine"
                else "LLM Sidecar GGUF / MMProj model file is missing — download it in Settings first."
            )
            return JSONResponse({"ok": False, "error": llm_missing, "message": msg}, status_code=409)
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
    comfy_python: str | None = None
    comfy_url: str | None = None
    comfy_unet: str | None = None
    comfy_clip: str | None = None
    comfy_vae: str | None = None
    comfy_upscaler: str | None = None
    llm_dir: str | None = None
    llm_url: str | None = None
    llm_model: str | None = None
    llm_mmproj: str | None = None
    vram_profile: str | None = None
    comfy_extra_args: str | None = None
    output_dir: str | None = None
    auto_start_comfy: bool | None = None
    auto_start_llm: bool | None = None
    history_limit: int | None = None
    save_format: str | None = None
    sam_variant: str | None = None
    sam_auto_unload: bool | None = None
    download_speed_limit_mbps: Any = None
    confirm: bool = False

    @field_validator("history_limit", mode="before")
    @classmethod
    def _reject_bool_history_limit(cls, v: Any) -> Any:
        if isinstance(v, bool):
            raise ValueError("history_limit must be an integer, not boolean")
        return v


@router.put("/config")
def put_config(body: ConfigUpdateBody):
    patch = body.model_dump(exclude_none=True, exclude={"confirm"})
    output_dir_changing = False
    target_out_resolved = ""
    if "comfy_dir" in patch:
        new_cdir_raw = str(patch["comfy_dir"]).strip()
        try:
            config._validate_local_dir(new_cdir_raw, "comfy_dir")
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        target_cdir = config.resolve_path(new_cdir_raw)
        cur_cdir = str(config.comfy_dir()).strip()
        if target_cdir and os.path.normcase(os.path.abspath(target_cdir)) != os.path.normcase(os.path.abspath(cur_cdir)):
            if models_manager.is_group_busy("comfy"):
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "install_or_download_active",
                        "message": "Cannot change ComfyUI directory while an installation or model download is active.",
                    },
                    status_code=409,
                )
    if "llm_dir" in patch:
        new_ldir_raw = str(patch["llm_dir"]).strip()
        try:
            config._validate_local_dir(new_ldir_raw, "llm_dir")
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        target_ldir = config.resolve_path(new_ldir_raw)
        cur_ldir = str(config.llm_dir()).strip()
        if target_ldir and os.path.normcase(os.path.abspath(target_ldir)) != os.path.normcase(os.path.abspath(cur_ldir)):
            if models_manager.is_group_busy("llm") or env_installer.get_installer().is_installing("llm"):
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "install_or_download_active",
                        "message": "Cannot change LLM Sidecar directory while an installation or model download is active.",
                    },
                    status_code=409,
                )
    if "output_dir" in patch:
        new_out_raw = str(patch["output_dir"]).strip()
        try:
            config._validate_local_dir(new_out_raw, "output_dir")
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        target_out_resolved = config.resolve_path(new_out_raw)
        cur_out = str(config.history_dir()).strip()
        if target_out_resolved and os.path.normcase(os.path.abspath(target_out_resolved)) != os.path.normcase(
            os.path.abspath(cur_out)
        ):
            output_dir_changing = True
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
    if "history_limit" in patch or output_dir_changing:
        new_lim = int(patch["history_limit"]) if "history_limit" in patch else config.history_limit()
        if new_lim < 0:
            return JSONResponse({"ok": False, "error": "history_limit must be >= 0"}, status_code=400)
        non_bm_count = (
            history.count_non_bookmarked_in_dir(target_out_resolved)
            if output_dir_changing and target_out_resolved
            else history.count_non_bookmarked()
        )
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
    effective_lim = int(patch["history_limit"]) if "history_limit" in patch else config.history_limit()
    if ("history_limit" in patch or output_dir_changing) and effective_lim > 0:
        trimmed = history.apply_retention(effective_lim)
    if "sam_variant" in patch:
        sam_wand.reset_sessions()
        sam_wand.preload_async()
    if "sam_auto_unload" in patch:
        if updated.get("sam_auto_unload"):
            sam_wand.unload_if_unused()
        else:
            sam_wand.preload_async()
    if "comfy_dir" in patch or "llm_dir" in patch:
        models_manager.get_downloader().hydrate_partials_from_disk()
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
    c_url_raw = (body.comfy_url or config.comfy_url()).strip()
    l_url_raw = (body.llm_url or config.llm_url()).strip()
    c_dir = config.resolve_path(body.comfy_dir) if body.comfy_dir else config.comfy_dir()
    l_dir = config.resolve_path(body.llm_dir) if body.llm_dir else config.llm_dir()
    o_dir = config.resolve_path(body.output_dir) if body.output_dir else config.history_dir()

    def _safe_http(u: str, field: str) -> str | None:
        try:
            return config._validate_http_url(u, field)
        except ValueError:
            return None

    c_url = _safe_http(c_url_raw, "comfy_url")
    l_url = _safe_http(l_url_raw, "llm_url")
    return {
        "comfy_online": comfy.check_comfy_online(c_url, timeout=2.0) if c_url else False,
        "llm_online": comfy.check_llm_online(l_url, timeout=2.0) if l_url else False,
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
