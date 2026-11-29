# -*- coding: utf-8 -*-
"""NoFrame Studio — Model registry, local inventory scanner, and resumable HF downloader."""
from __future__ import annotations

import os
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from typing import Any, Callable
from urllib.parse import urlparse, urlunparse

from fs.core import config

_ALLOWED_HF_HOSTS = {"huggingface.co", "www.huggingface.co", "hf.co"}
_MIN_FREE_BUFFER_BYTES = 100 * 1024 * 1024  # 100 MB safety buffer
_CHUNK_BYTES = 256 * 1024
_EMIT_INTERVAL_S = 0.35
_WIN_FORBIDDEN_CHARS = set(':<>"|?*')
_WIN_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

MODEL_SLOTS: dict[str, dict[str, Any]] = {
    "unet": {
        "id": "unet",
        "group": "comfy",
        "config_key": "comfy_unet",
        "scan_dirs": ("models/diffusion_models", "models/unet"),
        "primary_dir": "models/diffusion_models",
        "exts": (".safetensors", ".ckpt"),
        "required": True,
        "label": "Diffusion UNET",
        "open_target": "comfy_unet",
    },
    "clip": {
        "id": "clip",
        "group": "comfy",
        "config_key": "comfy_clip",
        "scan_dirs": ("models/text_encoders", "models/clip"),
        "primary_dir": "models/text_encoders",
        "exts": (".safetensors", ".bin"),
        "required": True,
        "label": "Text / Vision Encoder",
        "open_target": "comfy_clip",
    },
    "vae": {
        "id": "vae",
        "group": "comfy",
        "config_key": "comfy_vae",
        "scan_dirs": ("models/vae",),
        "primary_dir": "models/vae",
        "exts": (".safetensors", ".pt", ".pth"),
        "required": True,
        "label": "VAE",
        "open_target": "comfy_vae",
    },
    "upscaler": {
        "id": "upscaler",
        "group": "comfy",
        "config_key": "comfy_upscaler",
        "scan_dirs": ("models/upscale_models",),
        "primary_dir": "models/upscale_models",
        "exts": (".pth", ".safetensors", ".pt"),
        "required": False,
        "label": "Upscaler",
        "open_target": "comfy_upscaler",
        "hint": "Optional AI neural upscaler model. Built-in Lanczos requires no model file — choose between Lanczos and 4x-UltraSharp in Qwen Edit → Advanced Settings.",
    },
    "llm_model": {
        "id": "llm_model",
        "group": "llm",
        "config_key": "llm_model",
        "scan_dirs": ("models",),
        "primary_dir": "models",
        "exts": (".gguf",),
        "required": False,
        "label": "LLM Prompt Enhancer",
        "open_target": "llm_models",
    },
    "llm_mmproj": {
        "id": "llm_mmproj",
        "group": "llm",
        "config_key": "llm_mmproj",
        "scan_dirs": ("models",),
        "primary_dir": "models",
        "exts": (".gguf",),
        "required": False,
        "label": "Vision Projector (MMProj)",
        "open_target": "llm_models",
    },
}

MODEL_CATALOG: list[dict[str, Any]] = [
    {
        "id": "qwen21_uc_int8",
        "slot": "unet",
        "group": "comfy",
        "name": "Qwen 2.1 Uncensored (INT8 ConvRot)",
        "filename": "qwen-image-2.1-UC-int8_convrot.safetensors",
        "size_gb": 6.8,
        "badge": "Uncensored · 8 GB+",
        "description": "Uncensored community INT8 ConvRot build for Qwen Image 2.1 editing.",
        "url": "https://huggingface.co/KasugaiSakura/Qwen-Image-2.1-Uncensored-Abenzerps-GGUF/resolve/main/qwen-image-2.1-UC-int8_convrot.safetensors",
        "page_url": "https://huggingface.co/KasugaiSakura/Qwen-Image-2.1-Uncensored-Abenzerps-GGUF",
    },
    {
        "id": "qwen21_official_int8",
        "slot": "unet",
        "group": "comfy",
        "name": "Qwen 2.1 Official (INT8 ConvRot)",
        "filename": "qwen_image_2.1_int8_convrot.safetensors",
        "size_gb": 6.8,
        "badge": "Official · 8 GB+",
        "description": "Official Comfy-Org INT8 ConvRot quantized diffusion model.",
        "url": "https://huggingface.co/Comfy-Org/Qwen-Image-2.1/resolve/main/diffusion_models/qwen_image_2.1_int8_convrot.safetensors",
        "page_url": "https://huggingface.co/Comfy-Org/Qwen-Image-2.1",
    },
    {
        "id": "qwen3vl_8b_w4a8",
        "slot": "clip",
        "group": "comfy",
        "name": "Qwen3-VL 8B Encoder (W4A8)",
        "filename": "qwen3vl_8b_w4a8.safetensors",
        "size_gb": 5.9,
        "badge": "Recommended · 8 GB+",
        "description": "Compact W4A8 text/vision encoder for 8 GB+ GPUs.",
        "url": "https://huggingface.co/Comfy-Org/Qwen-Image-2.1/resolve/main/text_encoders/qwen3vl_8b_w4a8.safetensors",
        "page_url": "https://huggingface.co/Comfy-Org/Qwen-Image-2.1",
    },
    {
        "id": "qwen3vl_8b_int8",
        "slot": "clip",
        "group": "comfy",
        "name": "Qwen3-VL 8B Encoder (INT8)",
        "filename": "qwen3vl_8b_int8_convrot.safetensors",
        "size_gb": 8.7,
        "badge": "12 GB+ VRAM",
        "description": "Higher-precision INT8 encoder for 12 GB+ GPUs.",
        "url": "https://huggingface.co/Comfy-Org/Qwen-Image-2.1/resolve/main/text_encoders/qwen3vl_8b_int8_convrot.safetensors",
        "page_url": "https://huggingface.co/Comfy-Org/Qwen-Image-2.1",
    },
    {
        "id": "qwen21_vae_bf16",
        "slot": "vae",
        "group": "comfy",
        "name": "Qwen 2.1 VAE (BF16)",
        "filename": "qwen_image_2.1_vae_bf16.safetensors",
        "size_gb": 0.63,
        "badge": "Required",
        "description": "Official Qwen Image 2.1 BF16 variational autoencoder.",
        "url": "https://huggingface.co/Comfy-Org/Qwen-Image-2.1/resolve/main/vae/qwen_image_2.1_vae_bf16.safetensors",
        "page_url": "https://huggingface.co/Comfy-Org/Qwen-Image-2.1",
    },
    {
        "id": "ultrasharp_4x",
        "slot": "upscaler",
        "group": "comfy",
        "name": "4x-UltraSharp",
        "filename": "4x-UltraSharp.pth",
        "size_gb": 0.06,
        "badge": "Optional",
        "description": "ESRGAN detail upscaler used when 4x-UltraSharp upscale is selected.",
        "url": "https://huggingface.co/Kim2091/UltraSharp/resolve/main/4x-UltraSharp.pth",
        "page_url": "https://huggingface.co/Kim2091/UltraSharp",
    },
    {
        "id": "huihui_qwen3vl_4b_ablit_q4",
        "slot": "llm_model",
        "group": "llm",
        "name": "Huihui Qwen3-VL 4B Abliterated (Q4_K_M)",
        "filename": "Huihui-Qwen3-VL-4B-Instruct-abliterated-Q4_K_M.gguf",
        "size_gb": 2.3,
        "badge": "Recommended · Uncensored",
        "description": "Abliterated Qwen3-VL 4B prompt enhancer without safety refusals.",
        "url": "https://huggingface.co/noctrex/Huihui-Qwen3-VL-4B-Instruct-abliterated-GGUF/resolve/main/Huihui-Qwen3-VL-4B-Instruct-abliterated-Q4_K_M.gguf",
        "page_url": "https://huggingface.co/noctrex/Huihui-Qwen3-VL-4B-Instruct-abliterated-GGUF",
    },
    {
        "id": "stock_qwen3vl_4b_q4",
        "slot": "llm_model",
        "group": "llm",
        "name": "Qwen3-VL 4B Official (Q4_K_M)",
        "filename": "Qwen3VL-4B-Instruct-Q4_K_M.gguf",
        "aliases": ("Qwen3-VL-4B-Q4_K_M.gguf",),
        "size_gb": 2.3,
        "badge": "Official",
        "description": "Official Qwen3-VL 4B Instruct GGUF (may refuse NSFW prompts).",
        "url": "https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct-GGUF/resolve/main/Qwen3VL-4B-Instruct-Q4_K_M.gguf",
        "page_url": "https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct-GGUF",
    },
    {
        "id": "qwen3vl_4b_mmproj_f16",
        "slot": "llm_mmproj",
        "group": "llm",
        "name": "Qwen3-VL 4B Vision MMProj (F16)",
        "filename": "mmproj-F16.gguf",
        "size_gb": 0.78,
        "badge": "Required for Vision",
        "description": "Multimodal vision projector required by Qwen3-VL 4B in llama-server.",
        "url": "https://huggingface.co/noctrex/Huihui-Qwen3-VL-4B-Instruct-abliterated-GGUF/resolve/main/mmproj-F16.gguf",
        "page_url": "https://huggingface.co/noctrex/Huihui-Qwen3-VL-4B-Instruct-abliterated-GGUF",
    },
]

_CATALOG_BY_ID: dict[str, dict[str, Any]] = {item["id"]: item for item in MODEL_CATALOG}


class DownloadConflictError(RuntimeError):
    """Raised when the requested model file is already downloading or already exists."""


def get_active_model_map() -> dict[str, str]:
    return {
        "unet": config.comfy_unet(),
        "clip": config.comfy_clip(),
        "vae": config.comfy_vae(),
        "upscaler": config.comfy_upscaler(),
        "llm_model": config.llm_model(),
        "llm_mmproj": config.llm_mmproj(),
    }


def _slot_base_dir(slot_id: str) -> str:
    slot = MODEL_SLOTS[slot_id]
    return config.comfy_dir() if slot["group"] == "comfy" else config.llm_dir()


def _matches_active(rel_name: str, full_path: str, active_val: str) -> bool:
    act = (active_val or "").strip()
    if not act:
        return False
    act_norm = act.replace("\\", "/").lower()
    rel_norm = rel_name.replace("\\", "/").lower()
    if rel_norm == act_norm:
        return True
    if os.path.basename(rel_norm) == os.path.basename(act_norm) and "/" not in act_norm:
        return True
    if os.path.isabs(act) and os.path.normcase(os.path.abspath(full_path)) == os.path.normcase(os.path.abspath(act)):
        return True
    return False


def _filename_allowed_for_slot(slot_id: str, fname: str) -> bool:
    low = fname.lower()
    if low.endswith(".part"):
        return False
    exts = MODEL_SLOTS[slot_id]["exts"]
    if not any(low.endswith(ext) for ext in exts):
        return False
    if slot_id == "llm_model" and "mmproj" in low:
        return False
    if slot_id == "llm_mmproj" and "mmproj" not in low:
        return False
    return True


def scan_slot_files(slot_id: str) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Scan local directories for a model slot and detect any partial .part downloads."""
    if slot_id not in MODEL_SLOTS:
        raise ValueError(f"Unknown model slot: {slot_id}")
    slot = MODEL_SLOTS[slot_id]
    base_dir = _slot_base_dir(slot_id)
    active_val = get_active_model_map().get(slot_id, "")

    files: list[dict[str, Any]] = []
    partials: dict[str, int] = {}
    seen: set[str] = set()

    if not base_dir or not os.path.isdir(base_dir):
        return files, partials

    for rel_dir in slot["scan_dirs"]:
        root_dir = os.path.join(base_dir, rel_dir)
        if not os.path.isdir(root_dir):
            continue
        try:
            for dirpath, _dirnames, filenames in os.walk(root_dir):
                for fname in filenames:
                    low = fname.lower()
                    full_path = os.path.join(dirpath, fname)
                    if low.endswith(".part"):
                        target_name = fname[:-5]
                        if _filename_allowed_for_slot(slot_id, target_name):
                            try:
                                psize = os.path.getsize(full_path)
                            except OSError:
                                psize = 0
                            if psize > 0:
                                partials[target_name.lower()] = max(partials.get(target_name.lower(), 0), psize)
                        continue
                    if not _filename_allowed_for_slot(slot_id, fname):
                        continue
                    rel_path = os.path.relpath(full_path, root_dir).replace("\\", "/")
                    key = rel_path.lower()
                    if key in seen:
                        continue
                    seen.add(key)
                    try:
                        size_b = os.path.getsize(full_path)
                    except OSError:
                        size_b = 0
                    files.append(
                        {
                            "name": rel_path,
                            "filename": fname,
                            "size_bytes": size_b,
                            "size_gb": round(size_b / (1024 ** 3), 2),
                            "path": full_path,
                            "active": _matches_active(rel_path, full_path, active_val),
                        }
                    )
        except OSError:
            continue

    files.sort(key=lambda item: item["name"].lower())
    return files, partials


def _active_file_exists(slot_id: str, active_val: str, local_files: list[dict[str, Any]]) -> bool:
    if any(item["active"] for item in local_files):
        return True
    base_dir = _slot_base_dir(slot_id)
    cleaned = (active_val or "").strip()
    if not cleaned:
        return False
    if os.path.isabs(cleaned):
        return os.path.isfile(cleaned)
    if base_dir:
        for rel_dir in MODEL_SLOTS[slot_id]["scan_dirs"]:
            if os.path.isfile(os.path.join(base_dir, rel_dir, cleaned)):
                return True
    return False


def normalize_and_validate_download_url(raw_url: str, *, allow_localhost_for_tests: bool = False) -> str:
    cleaned = (raw_url or "").strip()
    if not cleaned:
        raise ValueError("Download URL cannot be empty")
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host in _ALLOWED_HF_HOSTS:
        parts = parsed.path.split("/")
        # Convert HuggingFace /owner/repo/blob/<rev>/file -> /owner/repo/resolve/<rev>/file
        if len(parts) >= 6 and parts[3] == "blob":
            parts[3] = "resolve"
            parsed = parsed._replace(path="/".join(parts))
        if (
            len(parts) < 6
            or parts[3] != "resolve"
            or not parts[1]
            or not parts[2]
            or not parts[4]
            or not parts[-1]
            or not all(seg for seg in parts[5:])
        ):
            raise ValueError("URL must point to a model file (/owner/repo/resolve/<rev>/<file>)")
        return urlunparse(parsed)
    if allow_localhost_for_tests and parsed.scheme in ("http", "https") and host in ("127.0.0.1", "localhost"):
        return urlunparse(parsed)
    raise ValueError("Only https://huggingface.co/... or https://hf.co/... model file URLs are allowed")


def _validate_target_filename(filename: str, slot_id: str) -> str:
    raw = (filename or "").strip()
    if not raw:
        raise ValueError("Target filename cannot be empty")
    if "/" in raw or "\\" in raw or ".." in raw.replace("\\", "/").split("/"):
        raise ValueError("Filename must be a single file name without directory separators or '..'")
    if os.path.isabs(raw):
        raise ValueError("Filename cannot be an absolute path")
    if any(ord(ch) < 32 or ch in _WIN_FORBIDDEN_CHARS for ch in raw):
        raise ValueError("Filename contains invalid or forbidden characters")
    if raw.endswith((".", " ")):
        raise ValueError("Filename cannot end with a dot or space")
    stem = raw.split(".", 1)[0].upper()
    if stem in _WIN_RESERVED_NAMES:
        raise ValueError(f"Filename uses a reserved Windows device name: {stem}")
    if raw.lower().endswith(".part"):
        raise ValueError("Filename cannot end with .part")
    exts = MODEL_SLOTS[slot_id]["exts"]
    if not any(raw.lower().endswith(ext) for ext in exts):
        raise ValueError(f"Filename for '{slot_id}' must end with one of: {', '.join(exts)}")
    return raw


def _parse_content_range_total(header_val: str | None) -> int:
    if not header_val:
        return 0
    # Examples: "bytes 100-199/500" or "bytes */500"
    if "/" not in header_val:
        return 0
    tail = header_val.rsplit("/", 1)[-1].strip()
    if tail.isdigit():
        return int(tail)
    return 0


def _close_response_soft(resp: Any) -> None:
    """Best-effort shutdown + close of an active urllib response to unblock read()."""
    if resp is None:
        return
    try:
        fp = getattr(resp, "fp", None)
        raw = getattr(fp, "raw", None)
        sock = getattr(raw, "_sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
    except Exception:
        pass
    try:
        resp.close()
    except Exception:
        pass


class ModelDownloadManager:
    """Thread-safe FIFO resumable model download manager with SSE progress emission."""

    def __init__(self, *, allow_localhost_for_tests: bool = False) -> None:
        self._lock = threading.RLock()
        self._emitter: Callable[[str, dict[str, Any]], None] | None = None
        self._items: dict[str, dict[str, Any]] = {}
        self._queue: deque[str] = deque()
        self._cancel_events: dict[str, threading.Event] = {}
        self._discard_ids: set[str] = set()
        self._active_resps: dict[str, Any] = {}
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._allow_localhost_for_tests = allow_localhost_for_tests

    def set_emitter(self, fn: Callable[[str, dict[str, Any]], None] | None) -> None:
        with self._lock:
            self._emitter = fn

    def _emit(self, rec: dict[str, Any]) -> None:
        emitter = self._emitter
        if emitter is None:
            return
        try:
            emitter("model_download", self._public_rec(rec))
        except Exception:
            pass

    @staticmethod
    def _public_rec(rec: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": rec["id"],
            "catalog_id": rec["catalog_id"],
            "slot": rec["slot"],
            "label": rec["label"],
            "filename": rec["filename"],
            "url": rec["url"],
            "status": rec["status"],
            "downloaded_bytes": rec["downloaded_bytes"],
            "total_bytes": rec["total_bytes"],
            "pct": rec["pct"],
            "speed_mbps": rec["speed_mbps"],
            "eta_s": rec["eta_s"],
            "error": rec["error"],
            "activate": rec["activate"],
            "updated_at": rec["updated_at"],
        }

    def list_downloads(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._public_rec(r) for r in self._items.values()]

    def _ensure_worker_locked(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._stop_event.clear()
        self._worker = threading.Thread(target=self._worker_loop, name="fs-model-dl", daemon=True)
        self._worker.start()

    def enqueue(
        self,
        *,
        catalog_id: str | None = None,
        custom_url: str | None = None,
        slot: str | None = None,
        filename: str | None = None,
        activate: bool = True,
    ) -> dict[str, Any]:
        cat_id = (catalog_id or "").strip() or None
        expected_total = 0
        if cat_id:
            item = _CATALOG_BY_ID.get(cat_id)
            if not item:
                raise ValueError(f"Unknown catalog model id: {cat_id}")
            slot_id = item["slot"]
            safe_filename = item["filename"]
            norm_url = normalize_and_validate_download_url(
                item["url"], allow_localhost_for_tests=self._allow_localhost_for_tests
            )
            label = item["name"]
            expected_total = int(float(item.get("size_gb") or 0) * (1024 ** 3))
        else:
            slot_id = (slot or "").strip()
            if slot_id not in MODEL_SLOTS:
                raise ValueError(f"Invalid target model slot: {slot_id or '(empty)'}")
            norm_url = normalize_and_validate_download_url(
                custom_url or "", allow_localhost_for_tests=self._allow_localhost_for_tests
            )
            raw_fname = (filename or "").strip()
            if not raw_fname:
                raw_fname = os.path.basename(urlparse(norm_url).path)
            safe_filename = _validate_target_filename(raw_fname, slot_id)
            label = safe_filename

        slot_def = MODEL_SLOTS[slot_id]
        base_dir = _slot_base_dir(slot_id)
        if not base_dir or base_dir.startswith(("\\\\", "//")):
            raise ValueError(f"Configured base folder for '{slot_def['group']}' is invalid")

        dest_dir = os.path.join(base_dir, slot_def["primary_dir"])
        dest_path = os.path.join(dest_dir, safe_filename)
        abs_dir = os.path.abspath(dest_dir)
        abs_dest = os.path.abspath(dest_path)
        if os.path.commonpath([abs_dir, abs_dest]) != abs_dir or abs_dest == abs_dir:
            raise ValueError("Target path escapes model directory")
        part_path = dest_path + ".part"
        norm_dest = os.path.normcase(abs_dest)

        with self._lock:
            stale_ids: list[str] = []
            for existing_id, existing in self._items.items():
                if os.path.normcase(os.path.abspath(existing["dest_path"])) == norm_dest:
                    if existing["status"] in ("queued", "downloading", "pausing", "cancelling"):
                        raise DownloadConflictError(f"{safe_filename} is already in the download queue")
                    stale_ids.append(existing_id)

            if os.path.isfile(dest_path) and os.path.getsize(dest_path) > 0:
                raise DownloadConflictError(f"{safe_filename} already exists on disk")

            for sid in stale_ids:
                self._items.pop(sid, None)
                self._cancel_events.pop(sid, None)

            part_bytes = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
            pct = round((part_bytes / expected_total) * 100.0, 1) if expected_total > 0 and part_bytes > 0 else 0.0
            dl_id = f"dl_{uuid.uuid4().hex[:10]}"
            rec = {
                "id": dl_id,
                "catalog_id": cat_id,
                "slot": slot_id,
                "label": label,
                "filename": safe_filename,
                "url": norm_url,
                "dest_dir": dest_dir,
                "dest_path": dest_path,
                "part_path": part_path,
                "activate": bool(activate),
                "status": "queued",
                "downloaded_bytes": part_bytes,
                "total_bytes": expected_total,
                "pct": min(99.9, pct),
                "speed_mbps": 0.0,
                "eta_s": None,
                "error": "",
                "updated_at": time.time(),
            }
            self._items[dl_id] = rec
            self._cancel_events[dl_id] = threading.Event()
            self._queue.append(dl_id)
            self._ensure_worker_locked()
            self._wake_event.set()
            snap = self._public_rec(rec)
            self._emit(rec)
            return snap

    def pause_download(self, dl_id: str) -> dict[str, Any] | None:
        active_resp = None
        with self._lock:
            rec = self._items.get(dl_id)
            if not rec:
                return None
            ev = self._cancel_events.get(dl_id)
            if ev:
                ev.set()
            if rec["status"] == "queued":
                try:
                    self._queue.remove(dl_id)
                except ValueError:
                    pass
                rec["status"] = "paused"
                rec["speed_mbps"] = 0.0
                rec["eta_s"] = None
                rec["updated_at"] = time.time()
                self._emit(rec)
            elif rec["status"] == "downloading":
                rec["status"] = "pausing"
                rec["speed_mbps"] = 0.0
                rec["eta_s"] = None
                rec["updated_at"] = time.time()
                active_resp = self._active_resps.get(dl_id)
                self._emit(rec)
            snap = self._public_rec(rec)
        if active_resp is not None:
            _close_response_soft(active_resp)
        return snap

    @staticmethod
    def _remove_part_file_safe(part_path: str) -> bool:
        if not part_path or not os.path.isfile(part_path):
            return False
        for attempt in range(4):
            try:
                os.remove(part_path)
                return True
            except PermissionError:
                time.sleep(0.05 * (attempt + 1))
            except OSError:
                return False
        return False

    def cancel_download(self, dl_id: str) -> dict[str, Any] | None:
        """Cancel a queued, active, paused, or errored download and delete its .part file."""
        active_resp = None
        part_to_remove = ""
        emit_rec: dict[str, Any] | None = None
        snap: dict[str, Any] | None = None

        with self._lock:
            rec = self._items.get(dl_id)
            if not rec:
                return None
            ev = self._cancel_events.get(dl_id)
            if ev:
                ev.set()

            st = rec.get("status")
            if st in ("downloading", "pausing", "cancelling"):
                self._discard_ids.add(dl_id)
                rec["status"] = "cancelling"
                rec["speed_mbps"] = 0.0
                rec["eta_s"] = None
                rec["updated_at"] = time.time()
                active_resp = self._active_resps.get(dl_id)
                self._emit(rec)
                snap = self._public_rec(rec)
            else:
                if st == "queued":
                    try:
                        self._queue.remove(dl_id)
                    except ValueError:
                        pass
                if st in ("queued", "paused", "error"):
                    part_to_remove = str(rec.get("part_path") or "")
                self._discard_ids.discard(dl_id)
                self._cancel_events.pop(dl_id, None)
                self._items.pop(dl_id, None)
                emit_rec = {
                    **rec,
                    "status": "cancelled",
                    "downloaded_bytes": 0,
                    "pct": 0.0,
                    "speed_mbps": 0.0,
                    "eta_s": None,
                    "error": "",
                    "updated_at": time.time(),
                }
                snap = self._public_rec(emit_rec)

        if active_resp is not None:
            _close_response_soft(active_resp)
        if part_to_remove:
            self._remove_part_file_safe(part_to_remove)
        if emit_rec is not None:
            with self._lock:
                self._emit(emit_rec)
        return snap

    def discard_partial(self, catalog_id: str) -> dict[str, Any]:
        """Cancel any active/tracked download for catalog_id and delete its partial .part file."""
        item = _CATALOG_BY_ID.get((catalog_id or "").strip())
        if not item:
            raise ValueError(f"Unknown catalog model id: {catalog_id}")
        base_dir = _slot_base_dir(item["slot"])
        slot_def = MODEL_SLOTS[item["slot"]]
        dest_dir = os.path.join(base_dir, slot_def["primary_dir"]) if base_dir else ""
        part_path = os.path.join(dest_dir, item["filename"] + ".part") if dest_dir else ""
        norm_part = os.path.normcase(os.path.abspath(part_path)) if part_path else ""

        matching_id: str | None = None
        with self._lock:
            for dl_id, rec in self._items.items():
                if rec.get("catalog_id") == item["id"] or (
                    norm_part and os.path.normcase(os.path.abspath(str(rec.get("part_path") or ""))) == norm_part
                ):
                    matching_id = dl_id
                    break
        if matching_id:
            snap = self.cancel_download(matching_id)
            return {"ok": True, "cancelled_id": matching_id, "removed": True, "download": snap}

        removed = self._remove_part_file_safe(part_path)
        return {"ok": True, "removed": removed}

    def _finalize_cancelled(self, dl_id: str, part_path: str) -> None:
        self._remove_part_file_safe(part_path)
        with self._lock:
            self._discard_ids.discard(dl_id)
            self._cancel_events.pop(dl_id, None)
            rec = self._items.pop(dl_id, None)
            if rec:
                cancelled = {
                    **rec,
                    "status": "cancelled",
                    "downloaded_bytes": 0,
                    "pct": 0.0,
                    "speed_mbps": 0.0,
                    "eta_s": None,
                    "error": "",
                    "updated_at": time.time(),
                }
                self._emit(cancelled)

    def _finish_cancelled_or_paused(self, dl_id: str, part_path: str, cur_bytes: int, total_bytes: int) -> None:
        with self._lock:
            is_discard = dl_id in self._discard_ids
        if is_discard:
            self._finalize_cancelled(dl_id, part_path)
        else:
            self._mark_paused(dl_id, cur_bytes, total_bytes)

    def clear_finished(self) -> int:
        with self._lock:
            to_del = [
                k for k, r in self._items.items() if r["status"] in ("done", "error", "paused")
            ]
            for k in to_del:
                self._items.pop(k, None)
                self._cancel_events.pop(k, None)
                self._discard_ids.discard(k)
            return len(to_del)

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        with self._lock:
            for ev in self._cancel_events.values():
                ev.set()
            active_resps = list(self._active_resps.values())
            worker = self._worker
        for resp in active_resps:
            _close_response_soft(resp)
        self._wake_event.set()
        if worker and worker.is_alive():
            worker.join(timeout=timeout)

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            dl_id: str | None = None
            with self._lock:
                while self._queue:
                    cand = self._queue.popleft()
                    rec = self._items.get(cand)
                    ev = self._cancel_events.get(cand)
                    if rec and rec["status"] == "queued" and (not ev or not ev.is_set()):
                        dl_id = cand
                        break
            if not dl_id:
                self._wake_event.wait(timeout=0.5)
                self._wake_event.clear()
                continue
            self._download_item(dl_id)

    def _download_item(self, dl_id: str) -> None:
        with self._lock:
            rec = self._items.get(dl_id)
            cancel_ev = self._cancel_events.get(dl_id)
            if not rec or not cancel_ev:
                return
            part_path_early = str(rec.get("part_path") or "")
            if cancel_ev.is_set() or self._stop_event.is_set() or dl_id in self._discard_ids:
                is_discard = dl_id in self._discard_ids
                cur_b = int(rec.get("downloaded_bytes") or 0)
                tot_b = int(rec.get("total_bytes") or 0)
            else:
                is_discard = None
                rec["status"] = "downloading"
                rec["error"] = ""
                rec["updated_at"] = time.time()
                self._emit(rec)
                url = rec["url"]
                dest_dir = rec["dest_dir"]
                dest_path = rec["dest_path"]
                part_path = rec["part_path"]
                slot_id = rec["slot"]
                safe_filename = rec["filename"]
                activate = rec["activate"]
        if is_discard is not None:
            if is_discard:
                self._finalize_cancelled(dl_id, part_path_early)
            else:
                self._mark_paused(dl_id, cur_b, tot_b)
            return

        cur_bytes = 0
        total_bytes = 0
        try:
            os.makedirs(dest_dir, exist_ok=True)
            offset = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
            cur_bytes = offset
            resp = None
            mode = "wb"
            start_offset = 0

            for attempt in range(2):
                if cancel_ev.is_set() or self._stop_event.is_set():
                    self._finish_cancelled_or_paused(dl_id, part_path, cur_bytes, total_bytes)
                    return
                headers = {"User-Agent": "NoFrameStudio/1.0"}
                if offset > 0:
                    headers["Range"] = f"bytes={offset}-"
                req = urllib.request.Request(url, headers=headers)
                try:
                    resp = urllib.request.urlopen(req, timeout=12.0)
                    status_code = getattr(resp, "status", 200) or 200
                    if status_code == 206 and offset > 0:
                        mode = "ab"
                        start_offset = offset
                        c_len = int(resp.headers.get("Content-Length") or 0)
                        cr_total = _parse_content_range_total(resp.headers.get("Content-Range"))
                        total_bytes = cr_total or (start_offset + c_len if c_len > 0 else 0)
                    else:
                        mode = "wb"
                        start_offset = 0
                        c_len = int(resp.headers.get("Content-Length") or 0)
                        total_bytes = c_len if c_len > 0 else 0
                    break
                except urllib.error.HTTPError as exc:
                    if exc.code == 416 and offset > 0 and attempt == 0:
                        cr_total = _parse_content_range_total(exc.headers.get("Content-Range") if exc.headers else None)
                        if cr_total > 0 and offset == cr_total:
                            os.replace(part_path, dest_path)
                            self._finish_success(dl_id, slot_id, safe_filename, activate, cr_total)
                            return
                        offset = 0
                        cur_bytes = 0
                        continue
                    raise

            if resp is None:
                raise RuntimeError("No HTTP response received")

            with self._lock:
                self._active_resps[dl_id] = resp

            finished_ok = False
            final_total = 0
            try:
                if cancel_ev.is_set() or self._stop_event.is_set():
                    self._finish_cancelled_or_paused(dl_id, part_path, cur_bytes, total_bytes)
                    return

                if total_bytes > 0:
                    remaining = max(0, total_bytes - start_offset)
                    free_bytes = shutil.disk_usage(dest_dir).free
                    if free_bytes < remaining + _MIN_FREE_BUFFER_BYTES:
                        need_gb = round((remaining + _MIN_FREE_BUFFER_BYTES) / (1024 ** 3), 2)
                        free_gb = round(free_bytes / (1024 ** 3), 2)
                        raise RuntimeError(f"Insufficient disk space: {free_gb} GB free, need at least {need_gb} GB")

                cur_bytes = start_offset
                session_bytes = 0
                started_at = time.monotonic()
                last_emit_at = started_at

                with rec_update_ctx(self, dl_id, cur_bytes, total_bytes):
                    pass

                aborted_loop = False
                with open(part_path, mode) as out_f:
                    while True:
                        if cancel_ev.is_set() or self._stop_event.is_set():
                            out_f.flush()
                            aborted_loop = True
                            break
                        chunk = resp.read(_CHUNK_BYTES)
                        if not chunk:
                            break
                        out_f.write(chunk)
                        cur_bytes += len(chunk)
                        session_bytes += len(chunk)

                        now = time.monotonic()
                        if (now - last_emit_at) >= _EMIT_INTERVAL_S:
                            elapsed = max(0.05, now - started_at)
                            bps = session_bytes / elapsed
                            self._update_progress(dl_id, cur_bytes, total_bytes, bps)
                            last_emit_at = now
                    out_f.flush()

                if aborted_loop or cancel_ev.is_set() or self._stop_event.is_set():
                    self._finish_cancelled_or_paused(dl_id, part_path, cur_bytes, total_bytes)
                    return

                if total_bytes > 0 and cur_bytes < total_bytes:
                    raise RuntimeError(f"Download interrupted early ({cur_bytes} / {total_bytes} bytes)")

                os.replace(part_path, dest_path)
                final_total = total_bytes if total_bytes > 0 else cur_bytes
                finished_ok = True
            finally:
                with self._lock:
                    self._active_resps.pop(dl_id, None)
                _close_response_soft(resp)
            if finished_ok:
                self._finish_success(dl_id, slot_id, safe_filename, activate, final_total)
        except Exception as exc:
            if cancel_ev.is_set() or self._stop_event.is_set():
                self._finish_cancelled_or_paused(dl_id, part_path, cur_bytes, total_bytes)
                return
            with self._lock:
                rec = self._items.get(dl_id)
                if rec:
                    rec["status"] = "error"
                    rec["speed_mbps"] = 0.0
                    rec["eta_s"] = None
                    rec["error"] = str(exc)
                    rec["updated_at"] = time.time()
                    self._emit(rec)

    def _update_progress(self, dl_id: str, cur_bytes: int, total_bytes: int, bps: float) -> None:
        with self._lock:
            rec = self._items.get(dl_id)
            if not rec or rec["status"] != "downloading":
                return
            rec["downloaded_bytes"] = cur_bytes
            if total_bytes > 0:
                rec["total_bytes"] = total_bytes
                rec["pct"] = round(min(99.9, (cur_bytes / total_bytes) * 100.0), 1)
                rec["eta_s"] = max(0, round((total_bytes - cur_bytes) / bps)) if bps > 1.0 else None
            else:
                rec["eta_s"] = None
            rec["speed_mbps"] = round(bps / (1024 * 1024), 2)
            rec["updated_at"] = time.time()
            self._emit(rec)

    def _mark_paused(self, dl_id: str, cur_bytes: int, total_bytes: int) -> None:
        with self._lock:
            rec = self._items.get(dl_id)
            if not rec:
                return
            rec["status"] = "paused"
            rec["downloaded_bytes"] = cur_bytes
            if total_bytes > 0:
                rec["total_bytes"] = total_bytes
                rec["pct"] = round(min(99.9, (cur_bytes / total_bytes) * 100.0), 1)
            rec["speed_mbps"] = 0.0
            rec["eta_s"] = None
            rec["updated_at"] = time.time()
            self._emit(rec)

    def _finish_success(self, dl_id: str, slot_id: str, filename: str, activate: bool, final_bytes: int) -> None:
        slot_def = MODEL_SLOTS[slot_id]
        should_activate = bool(activate)
        if not should_activate:
            files, _ = scan_slot_files(slot_id)
            active_val = get_active_model_map().get(slot_id, "")
            should_activate = not _active_file_exists(slot_id, active_val, files)
        if should_activate:
            config.save_app_config({slot_def["config_key"]: filename})

        with self._lock:
            rec = self._items.get(dl_id)
            if not rec:
                return
            rec["status"] = "done"
            rec["downloaded_bytes"] = final_bytes
            rec["total_bytes"] = final_bytes
            rec["pct"] = 100.0
            rec["speed_mbps"] = 0.0
            rec["eta_s"] = 0
            rec["error"] = ""
            rec["updated_at"] = time.time()
            self._emit(rec)


class rec_update_ctx:
    """Internal helper to sync initial content-length on download start."""

    def __init__(self, mgr: ModelDownloadManager, dl_id: str, cur_bytes: int, total_bytes: int) -> None:
        self._mgr = mgr
        self._dl_id = dl_id
        self._cur = cur_bytes
        self._tot = total_bytes

    def __enter__(self) -> None:
        with self._mgr._lock:
            rec = self._mgr._items.get(self._dl_id)
            if rec and rec["status"] == "downloading":
                rec["downloaded_bytes"] = self._cur
                if self._tot > 0:
                    rec["total_bytes"] = self._tot
                    rec["pct"] = round(min(99.9, (self._cur / self._tot) * 100.0), 1)
                rec["updated_at"] = time.time()
                self._mgr._emit(rec)

    def __exit__(self, *_args: Any) -> None:
        return None


_DOWNLOADER: ModelDownloadManager | None = None
_DL_LOCK = threading.Lock()


def get_downloader() -> ModelDownloadManager:
    global _DOWNLOADER
    with _DL_LOCK:
        if _DOWNLOADER is None:
            _DOWNLOADER = ModelDownloadManager()
        return _DOWNLOADER


def build_inventory() -> dict[str, Any]:
    """Return full local model inventory, curated catalog status, and active downloads."""
    active_map = get_active_model_map()
    slots_out: dict[str, dict[str, Any]] = {}
    all_local_names_by_slot: dict[str, list[dict[str, Any]]] = {}
    all_partials_by_slot: dict[str, dict[str, int]] = {}

    for slot_id, slot_def in MODEL_SLOTS.items():
        files, partials = scan_slot_files(slot_id)
        all_local_names_by_slot[slot_id] = files
        all_partials_by_slot[slot_id] = partials
        active_val = active_map.get(slot_id, "")
        active_ok = _active_file_exists(slot_id, active_val, files)
        slots_out[slot_id] = {
            "id": slot_id,
            "group": slot_def["group"],
            "config_key": slot_def["config_key"],
            "label": slot_def["label"],
            "required": slot_def["required"],
            "open_target": slot_def["open_target"],
            "primary_dir": slot_def["primary_dir"],
            "hint": slot_def.get("hint", ""),
            "active": active_val,
            "active_exists": active_ok,
            "files": files,
            "partials": partials,
        }

    catalog_out: list[dict[str, Any]] = []
    for item in MODEL_CATALOG:
        slot_id = item["slot"]
        fname = item["filename"]
        low = fname.lower()
        aliases = [str(a).lower() for a in item.get("aliases", ())]
        candidate_names = [low, *aliases]
        candidate_set = set(candidate_names)
        slot_files = all_local_names_by_slot[slot_id]
        local_match = next(
            (f for f in slot_files if f["filename"].lower() == low or f["name"].lower() == low),
            None,
        )
        if local_match is None and aliases:
            local_match = next(
                (f for f in slot_files if f["filename"].lower() in candidate_set or f["name"].lower() in candidate_set),
                None,
            )
        partial_bytes = max(
            (all_partials_by_slot[slot_id].get(name, 0) for name in candidate_names),
            default=0,
        )
        catalog_out.append(
            {
                **item,
                "installed": local_match is not None,
                "local_name": local_match["name"] if local_match else "",
                "active": bool(local_match and local_match["active"]),
                "partial_bytes": partial_bytes,
            }
        )

    ldir = config.llm_dir()
    llm_exe_ok = bool(ldir and os.path.isfile(os.path.join(ldir, "llama-server.exe")))
    comfy_req_slots = [sid for sid, s in MODEL_SLOTS.items() if s["group"] == "comfy" and s["required"]]
    comfy_ready = sum(1 for sid in comfy_req_slots if slots_out[sid]["active_exists"])
    llm_slots = ["llm_model", "llm_mmproj"]
    llm_ready = sum(1 for sid in llm_slots if slots_out[sid]["active_exists"])

    return {
        "active": active_map,
        "slots": slots_out,
        "catalog": catalog_out,
        "downloads": get_downloader().list_downloads(),
        "summary": {
            "comfy_ready": comfy_ready,
            "comfy_total": len(comfy_req_slots),
            "all_comfy_ready": comfy_ready == len(comfy_req_slots),
            "llm_ready": llm_ready,
            "llm_total": len(llm_slots),
            "llm_exe_ok": llm_exe_ok,
            "comfy_dir": config.comfy_dir(),
            "llm_dir": ldir,
        },
    }
