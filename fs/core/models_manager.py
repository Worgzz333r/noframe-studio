# -*- coding: utf-8 -*-
"""NoFrame Studio — Model registry, local inventory scanner, and resumable HF downloader."""
from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urljoin, urlparse, urlunparse

from fs import APP_VERSION
from fs.core import config, sam_wand

try:
    import httpx
except Exception:  # pragma: no cover
    httpx = None  # type: ignore[assignment]

try:
    import psutil
except Exception:  # pragma: no cover
    psutil = None  # type: ignore[assignment]

_ALLOWED_HF_HOSTS = {"huggingface.co", "www.huggingface.co", "hf.co"}
_ALLOWED_CIVITAI_HOSTS = {"civitai.com", "www.civitai.com"}
CATALOG_PATH = config.ROOT_DIR / "fs" / "data" / "model_catalog.json"
USER_MODELS_PATH = config.ROOT_DIR / "user_models.json"
_MIN_FREE_BUFFER_BYTES = 100 * 1024 * 1024  # 100 MB safety buffer
_CHUNK_BYTES = 256 * 1024
_WRITE_BUFFER_BYTES = 4 * 1024 * 1024
_HTTP_TIMEOUT_S = 20.0
_URLLIB_LOW_SPEED_BPS = 1024.0
_URLLIB_LOW_SPEED_TIME_S = 25.0
_URLLIB_LOW_SPEED_WINDOW_S = 1.0
_RETRY_DELAYS_S: tuple[float, ...] = (3.0, 5.0, 10.0, 15.0, 20.0, 30.0, 30.0, 45.0)
_RETRYABLE_HTTP_CODES = {408, 425, 429, 500, 502, 503, 504}
_EMIT_INTERVAL_S = 0.35
_CURL_WIFI_AUTO_STEPS_MBPS: tuple[float, ...] = (18.0, 12.0, 8.0, 5.0, 3.0)
_CURL_ETH_AUTO_STEPS_MBPS: tuple[float, ...] = (0.0, 35.0, 20.0, 12.0, 5.0)
_SESSION_DROP_DECAY_S = 600.0   # each 10 min without new network drops -> session drop step -1
_CURL_RECOVER_STABLE_S = 180.0  # in-download: stable transfer this long -> auto-cap step back up by 1
_CURL_HIGH_CPU_PCT = 85.0
_CURL_HIGH_CPU_HOLD_S = 4.0
_CURL_CPU_SAMPLE_S = 1.0
_CURL_MAX_ERROR_ATTEMPTS = 40
_CURL_LIMIT_DEBOUNCE_S = 1.2
_CHUNKED_WORKERS = 4
_CHUNKED_WIFI_WORKERS = 2
_CHUNKED_WIFI_STEPS_MBPS: tuple[float, ...] = (6.0, 10.0, 14.0, 18.0, 24.0, 30.0)
_CHUNKED_WIFI_START_IDX = 3  # 18.0 MB/s
_CHUNKED_ETH_BACKOFF_STEPS_MBPS: tuple[float, ...] = (0.0, 35.0, 20.0, 12.0, 5.0)
_CHUNKED_PING_INTERVAL_S = 5.0
_CHUNKED_PING_HIGH_MS = 80.0
_CHUNKED_PING_HEALTHY_MS = 40.0
_CHUNKED_RAMP_STABLE_S = 20.0
_CHUNKED_DROP_COOLDOWN_S = 15.0
_CHUNKED_CHUNK_BYTES = 8 * 1024 * 1024      # 8 MB per Range chunk
_CHUNKED_MIN_BYTES = 16 * 1024 * 1024       # use multi-chunk downloader for files >= 16 MB
_CHUNKED_MAX_PENDING_CHUNKS = 6             # cap reorder RAM buffer at ~48 MB
_CHUNKED_READ_SIZE = 256 * 1024             # 256 KB stream read slices
_CHUNKED_CONNECT_TIMEOUT_S = 15.0
_CHUNKED_READ_TIMEOUT_S = 25.0
_CHUNKED_LOW_SPEED_BPS = 1024.0
_CHUNKED_LOW_SPEED_TIME_S = 25.0
_CHUNKED_LOW_SPEED_WINDOW_S = 1.0
_CURL_RETRYABLE_CODES: frozenset[int] = frozenset({6, 7, 18, 28, 35, 52, 55, 56, 92})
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
    "lora": {
        "id": "lora",
        "group": "comfy",
        "config_key": "",
        "scan_dirs": ("models/loras",),
        "primary_dir": "models/loras",
        "exts": (".safetensors", ".ckpt", ".pt"),
        "required": False,
        "label": "LoRA Adapter",
        "open_target": "comfy_loras",
        "hint": "Optional LoRA adapters selected from the Edit tab top bar.",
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

def _log_dl(msg: str) -> None:
    try:
        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [MODELS] {msg}", flush=True)
    except Exception:
        pass


def _infer_source_label(url: str) -> str:
    host = (urlparse(str(url or "")).hostname or "").lower()
    if host in _ALLOWED_HF_HOSTS:
        return "Hugging Face"
    if host == "modelscope.cn" or host.endswith(".modelscope.cn") or host == "modelscope.ai" or host.endswith(".modelscope.ai"):
        return "ModelScope"
    if host in _ALLOWED_CIVITAI_HOSTS:
        return "Civitai"
    return host or "Custom"


def _normalize_catalog_sources(raw_item: dict[str, Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    raw_sources = raw_item.get("sources")
    if isinstance(raw_sources, list):
        for entry in raw_sources:
            if isinstance(entry, str) and entry.strip():
                u = entry.strip()
                out.append({"label": _infer_source_label(u), "url": u})
            elif isinstance(entry, dict) and str(entry.get("url") or "").strip():
                u = str(entry["url"]).strip()
                lbl = str(entry.get("label") or "").strip() or _infer_source_label(u)
                out.append({"label": lbl, "url": u})
    if not out and str(raw_item.get("url") or "").strip():
        u = str(raw_item["url"]).strip()
        out.append({"label": _infer_source_label(u), "url": u})
    return out


def _normalize_catalog_item(raw: dict[str, Any], *, user_defined: bool = False) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    cid = str(raw.get("id") or "").strip()
    slot_id = str(raw.get("slot") or "").strip()
    filename = str(raw.get("filename") or "").strip()
    if not cid or slot_id not in MODEL_SLOTS or not filename:
        return None
    sources = _normalize_catalog_sources(raw)
    if not sources:
        return None
    slot_def = MODEL_SLOTS[slot_id]
    aliases_raw = raw.get("aliases") or ()
    aliases = tuple(str(a) for a in aliases_raw if str(a).strip()) if isinstance(aliases_raw, (list, tuple)) else ()
    item: dict[str, Any] = {
        **raw,
        "id": cid,
        "slot": slot_id,
        "group": str(raw.get("group") or slot_def["group"]),
        "name": str(raw.get("name") or filename),
        "filename": filename,
        "aliases": aliases,
        "sources": sources,
        "source_labels": list(dict.fromkeys(s["label"] for s in sources)),
        "url": sources[0]["url"],
        "sha256": str(raw.get("sha256") or "").strip().lower(),
        "gated": bool(raw.get("gated", False)),
        "user_defined": bool(user_defined or raw.get("user_defined", False)),
    }
    return item


def load_catalog_data() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load declarative model catalog JSON and merge optional user_models.json overrides."""
    families_by_id: dict[str, dict[str, Any]] = {}
    items_by_id: dict[str, dict[str, Any]] = {}

    if CATALOG_PATH.is_file():
        try:
            data = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for fam in data.get("families") or []:
                    if isinstance(fam, dict) and str(fam.get("id") or "").strip():
                        fid = str(fam["id"]).strip()
                        families_by_id[fid] = dict(fam, id=fid)
                for raw_item in data.get("items") or []:
                    norm = _normalize_catalog_item(raw_item, user_defined=False)
                    if norm is not None:
                        items_by_id[norm["id"]] = norm
        except Exception as exc:
            _log_dl(f"Failed to load {CATALOG_PATH}: {exc}")

    if USER_MODELS_PATH.is_file():
        try:
            udata = json.loads(USER_MODELS_PATH.read_text(encoding="utf-8"))
            if isinstance(udata, dict):
                for fam in udata.get("families") or []:
                    if isinstance(fam, dict) and str(fam.get("id") or "").strip():
                        fid = str(fam["id"]).strip()
                        base_fam = dict(families_by_id.get(fid) or {})
                        base_fam.update(fam)
                        base_fam["id"] = fid
                        base_fam["user_defined"] = True
                        families_by_id[fid] = base_fam
                for raw_item in udata.get("items") or []:
                    norm = _normalize_catalog_item(raw_item, user_defined=True)
                    if norm is not None:
                        items_by_id[norm["id"]] = norm
            elif isinstance(udata, list):
                for raw_item in udata:
                    norm = _normalize_catalog_item(raw_item, user_defined=True)
                    if norm is not None:
                        items_by_id[norm["id"]] = norm
        except Exception as exc:
            _log_dl(f"Ignoring invalid {USER_MODELS_PATH}: {exc}")

    return list(families_by_id.values()), list(items_by_id.values())


_CATALOG_LOCK = threading.Lock()
_CATALOG_MTIME_SIG: tuple[int | None, int | None] = (None, None)
MODEL_FAMILIES, MODEL_CATALOG = load_catalog_data()
_CATALOG_BY_ID: dict[str, dict[str, Any]] = {item["id"]: item for item in MODEL_CATALOG}


def _stat_mtime_ns(path: Any) -> int | None:
    try:
        return int(os.stat(path).st_mtime_ns)
    except OSError:
        return None


def _refresh_catalog_if_changed() -> None:
    global _CATALOG_MTIME_SIG, MODEL_FAMILIES, MODEL_CATALOG, _CATALOG_BY_ID
    sig = (_stat_mtime_ns(CATALOG_PATH), _stat_mtime_ns(USER_MODELS_PATH))
    if sig == _CATALOG_MTIME_SIG:
        return
    with _CATALOG_LOCK:
        sig = (_stat_mtime_ns(CATALOG_PATH), _stat_mtime_ns(USER_MODELS_PATH))
        if sig == _CATALOG_MTIME_SIG:
            return
        fams, items = load_catalog_data()
        MODEL_FAMILIES = fams
        MODEL_CATALOG = items
        _CATALOG_BY_ID = {item["id"]: item for item in items}
        _CATALOG_MTIME_SIG = sig


def get_catalog_families() -> list[dict[str, Any]]:
    _refresh_catalog_if_changed()
    return [dict(f) for f in MODEL_FAMILIES]


def get_catalog_items() -> list[dict[str, Any]]:
    _refresh_catalog_if_changed()
    return list(MODEL_CATALOG)


def get_catalog_item(catalog_id: str | None) -> dict[str, Any] | None:
    cid = (catalog_id or "").strip()
    if not cid:
        return None
    _refresh_catalog_if_changed()
    return _CATALOG_BY_ID.get(cid)


def get_catalog_family(family_id: str | None) -> dict[str, Any] | None:
    fid = (family_id or "").strip()
    if not fid:
        return None
    _refresh_catalog_if_changed()
    for fam in MODEL_FAMILIES:
        if fam.get("id") == fid:
            return dict(fam)
    return None


_DEFAULT_FAMILY_FALLBACK: dict[str, dict[str, Any]] = {
    "qwen21": {
        "id": "qwen21",
        "name": "Qwen Image 2.1",
        "workflow": "qwen21",
        "roles": ["t2i", "edit"],
        "max_refs": 2,
        "clip_type": "qwen_image",
        "defaults": {"steps": 25, "cfg": 1.0, "denoise": 0.9},
        "optional": False,
        "components": {
            "clip": ["qwen3vl_8b_w4a8.safetensors", "qwen3vl_8b_int8_convrot.safetensors"],
            "vae": ["qwen_image_2.1_vae_bf16.safetensors"],
        },
    },
    "flux2_klein": {
        "id": "flux2_klein",
        "name": "FLUX.2 Klein 4B",
        "workflow": "flux2_klein",
        "roles": ["t2i", "edit"],
        "max_refs": 2,
        "clip_type": "flux2",
        "defaults": {"steps": 4, "cfg": 1.0, "denoise": 1.0},
        "optional": True,
        "components": {
            "clip": ["qwen_3_4b_fp8_mixed.safetensors"],
            "vae": ["flux2-vae.safetensors"],
        },
    },
    "z_image_turbo": {
        "id": "z_image_turbo",
        "name": "Z-Image-Turbo",
        "workflow": "z_image_turbo",
        "roles": ["t2i"],
        "max_refs": 0,
        "clip_type": "lumina2",
        "defaults": {"steps": 8, "cfg": 1.0, "denoise": 1.0},
        "optional": True,
        "components": {
            "clip": ["qwen_3_4b_fp8_mixed.safetensors"],
            "vae": ["ae.safetensors"],
        },
    },
}


def _normalize_family_dict(fam_id: str, raw: dict[str, Any] | None) -> dict[str, Any]:
    fb = _DEFAULT_FAMILY_FALLBACK.get(fam_id) or _DEFAULT_FAMILY_FALLBACK["qwen21"]
    src = raw or {}
    roles_raw = src.get("roles")
    roles = [str(r).strip().lower() for r in roles_raw if str(r).strip()] if isinstance(roles_raw, (list, tuple)) else list(fb["roles"])
    defaults_raw = src.get("defaults") if isinstance(src.get("defaults"), dict) else {}
    defaults = {
        "steps": int(defaults_raw.get("steps", fb["defaults"]["steps"])),
        "cfg": float(defaults_raw.get("cfg", fb["defaults"]["cfg"])),
        "denoise": float(defaults_raw.get("denoise", fb["defaults"]["denoise"])),
    }
    comp_raw = src.get("components") if isinstance(src.get("components"), dict) else {}
    components = {
        "clip": [str(x) for x in (comp_raw.get("clip") or fb["components"]["clip"]) if str(x).strip()],
        "vae": [str(x) for x in (comp_raw.get("vae") or fb["components"]["vae"]) if str(x).strip()],
    }
    return {
        "id": str(src.get("id") or fb["id"]),
        "name": str(src.get("name") or fb["name"]),
        "workflow": str(src.get("workflow") or fb["workflow"]),
        "roles": roles or list(fb["roles"]),
        "max_refs": int(src.get("max_refs", fb["max_refs"])),
        "clip_type": str(src.get("clip_type") or fb["clip_type"]),
        "defaults": defaults,
        "optional": bool(src.get("optional", fb["optional"])),
        "components": components,
    }


def resolve_model_family(unet_name: str | None) -> dict[str, Any]:
    """Resolve a diffusion model filename to its normalized catalog family metadata."""
    _refresh_catalog_if_changed()
    raw = str(unet_name or "").strip().replace("\\", "/")
    low_rel = raw.lower()
    low_base = os.path.basename(low_rel)

    if low_base and low_base != "uc_int8":
        for item in MODEL_CATALOG:
            if item.get("slot") != "unet":
                continue
            cand_names = {str(item.get("filename") or "").lower(), *(str(a).lower() for a in item.get("aliases", ()))}
            if low_base in cand_names or low_rel in cand_names:
                fid = str(item.get("family") or "qwen21")
                return _normalize_family_dict(fid, get_catalog_family(fid))

        if any(tok in low_base for tok in ("flux-2-klein", "flux2-klein", "flux2_klein")):
            return _normalize_family_dict("flux2_klein", get_catalog_family("flux2_klein"))
        if any(tok in low_base for tok in ("z_image", "z-image", "zimage")):
            return _normalize_family_dict("z_image_turbo", get_catalog_family("z_image_turbo"))

    return _normalize_family_dict("qwen21", get_catalog_family("qwen21"))


def _catalog_entry_for_filename(slot_id: str, filename: str) -> dict[str, Any] | None:
    low = filename.lower()
    for item in get_catalog_items():
        if item.get("slot") != slot_id:
            continue
        cands = {str(item.get("filename") or "").lower(), *(str(a).lower() for a in item.get("aliases", ()))}
        if low in cands:
            return item
    return None


def _safe_file_size(path: str) -> int:
    try:
        return os.path.getsize(path) if path and os.path.isfile(path) else 0
    except OSError:
        return 0


def _is_other_family_component(slot_id: str, filename: str, catalog_id: str | None = None) -> bool:
    """Return True if a clip/vae component belongs strictly to a non-qwen21 family."""
    if slot_id not in ("clip", "vae"):
        return False
    if catalog_id:
        item = get_catalog_item(catalog_id)
        if item and str(item.get("family") or "") not in ("", "qwen21"):
            return True
    base = os.path.basename(str(filename or "").replace("\\", "/")).lower()
    if not base:
        return False
    qwen_cands: set[str] = set()
    other_cands: set[str] = set()
    for fam in MODEL_FAMILIES:
        fid = str(fam.get("id") or "").strip()
        comps = (fam.get("components") or {}).get(slot_id) or ()
        target = qwen_cands if fid == "qwen21" else other_cands
        for c in comps:
            target.add(os.path.basename(str(c).replace("\\", "/")).lower())
    for item in get_catalog_items():
        if item.get("slot") != slot_id:
            continue
        fid = str(item.get("family") or "").strip()
        if not fid:
            continue
        target = qwen_cands if fid == "qwen21" else other_cands
        fn = str(item.get("filename") or "").strip().lower()
        if fn:
            target.add(os.path.basename(fn.replace("\\", "/")))
        for a in item.get("aliases") or ():
            an = str(a or "").strip().lower()
            if an:
                target.add(os.path.basename(an.replace("\\", "/")))
    return base in other_cands and base not in qwen_cands


def resolve_family_components(
    unet_name: str | None,
    *,
    online_clips: list[str] | None = None,
    online_vaes: list[str] | None = None,
) -> dict[str, Any]:
    """Resolve required CLIP/VAE components for a diffusion model and report missing files."""
    fam = resolve_model_family(unet_name)
    is_qwen = fam["id"] == "qwen21"

    def _find_component(slot_id: str, candidates: list[str], online_choices: list[str] | None) -> str:
        cands_norm = [str(c).strip() for c in candidates if str(c).strip()]
        if online_choices is not None:
            norm_online = [str(c).replace("\\", "/") for c in online_choices if str(c).strip()]
            for cand in cands_norm:
                cand_low = cand.replace("\\", "/").lower()
                cand_base = os.path.basename(cand_low)
                for choice in norm_online:
                    ch_low = choice.lower()
                    if ch_low == cand_low or os.path.basename(ch_low) == cand_base:
                        return choice
        files, _ = scan_slot_files(slot_id)
        local = [f for f in files if int(f.get("size_bytes") or 0) > 0]
        for cand in cands_norm:
            cand_low = cand.replace("\\", "/").lower()
            cand_base = os.path.basename(cand_low)
            for f in local:
                rel_low = str(f.get("name") or "").replace("\\", "/").lower()
                fn_low = str(f.get("filename") or "").lower()
                if rel_low == cand_low or fn_low == cand_base:
                    return str(f["name"])
        return ""

    clip_cands = list(fam["components"].get("clip") or [])
    vae_cands = list(fam["components"].get("vae") or [])
    if is_qwen:
        cfg_clip = config.comfy_clip()
        cfg_vae = config.comfy_vae()
        if cfg_clip and not _is_other_family_component("clip", cfg_clip):
            clip_low = os.path.basename(cfg_clip.replace("\\", "/")).lower()
            clip_cands = [c for c in clip_cands if os.path.basename(c.replace("\\", "/")).lower() != clip_low]
            clip_cands.insert(0, cfg_clip)
        if cfg_vae and not _is_other_family_component("vae", cfg_vae):
            vae_low = os.path.basename(cfg_vae.replace("\\", "/")).lower()
            vae_cands = [c for c in vae_cands if os.path.basename(c.replace("\\", "/")).lower() != vae_low]
            vae_cands.insert(0, cfg_vae)

    clip_rel = _find_component("clip", clip_cands, online_clips)
    vae_rel = _find_component("vae", vae_cands, online_vaes)

    missing_components: list[dict[str, str]] = []
    if not clip_rel and clip_cands:
        pref = clip_cands[0]
        entry = _catalog_entry_for_filename("clip", os.path.basename(pref))
        missing_components.append({
            "slot": "clip",
            "filename": os.path.basename(pref),
            "catalog_id": str(entry["id"]) if entry else "",
            "name": str(entry["name"]) if entry else os.path.basename(pref),
        })
    if not vae_rel and vae_cands:
        pref = vae_cands[0]
        entry = _catalog_entry_for_filename("vae", os.path.basename(pref))
        missing_components.append({
            "slot": "vae",
            "filename": os.path.basename(pref),
            "catalog_id": str(entry["id"]) if entry else "",
            "name": str(entry["name"]) if entry else os.path.basename(pref),
        })

    return {
        "family": fam,
        "clip": clip_rel,
        "vae": vae_rel,
        "ready": len(missing_components) == 0,
        "missing_components": missing_components,
    }


_CATALOG_MTIME_SIG = (_stat_mtime_ns(CATALOG_PATH), _stat_mtime_ns(USER_MODELS_PATH))

SAM2_TINY_BASE_URL = "https://huggingface.co/onnx-community/sam2.1-hiera-tiny-ONNX/resolve/main"
SAM2_TINY_FILES: tuple[tuple[str, int], ...] = (
    ("preprocessor_config.json", 749),
    ("onnx/vision_encoder.onnx", 354_238),
    ("onnx/vision_encoder.onnx_data", 134_084_864),
    ("onnx/prompt_encoder_mask_decoder.onnx", 213_114),
    ("onnx/prompt_encoder_mask_decoder.onnx_data", 20_958_208),
)
SAM2_TINY_TOTAL_BYTES = sum(sz for _, sz in SAM2_TINY_FILES)

SAM2_VARIANTS: dict[str, dict[str, Any]] = {
    "sam2.1-base-plus": {
        "id": "sam2.1-base-plus",
        "catalog_id": "sam2_base_plus",
        "name": "SAM 2.1 Hiera Base+",
        "badge": "Higher Accuracy · ~327 MB",
        "description": "Higher-accuracy CPU ONNX segmentation model for Magic Wand (preferred when Auto is active).",
        "size_mb": 327,
        "dir_name": "sam2_base_plus",
        "base_url": "https://huggingface.co/onnx-community/sam2.1-hiera-base-plus-ONNX/resolve/main",
        "page_url": "https://huggingface.co/onnx-community/sam2.1-hiera-base-plus-ONNX",
        "files": (
            ("preprocessor_config.json", 749),
            ("onnx/vision_encoder.onnx", 702_836),
            ("onnx/vision_encoder.onnx_data", 305_746_496),
            ("onnx/prompt_encoder_mask_decoder.onnx", 213_114),
            ("onnx/prompt_encoder_mask_decoder.onnx_data", 20_958_208),
        ),
    },
    "sam2.1-tiny": {
        "id": "sam2.1-tiny",
        "catalog_id": "sam2_tiny",
        "name": "SAM 2.1 Hiera Tiny",
        "badge": "Fast · ~148 MB",
        "description": "Lightweight CPU ONNX segmentation model for fast Magic Wand clicks.",
        "size_mb": 148,
        "dir_name": "sam2",
        "base_url": SAM2_TINY_BASE_URL,
        "page_url": "https://huggingface.co/onnx-community/sam2.1-hiera-tiny-ONNX",
        "files": SAM2_TINY_FILES,
    },
}

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)


def _auth_headers_for_url(url: str) -> dict[str, str]:
    headers = {"User-Agent": f"NoFrameStudio/{APP_VERSION}"}
    parsed = urlparse(str(url or ""))
    if (parsed.scheme or "").lower() != "https":
        return headers
    host = (parsed.hostname or "").lower()
    if host in _ALLOWED_HF_HOSTS:
        token = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGINGFACE_HUB_TOKEN") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    elif host in _ALLOWED_CIVITAI_HOSTS:
        token = (os.environ.get("CIVITAI_TOKEN") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return headers


_hf_auth_headers = _auth_headers_for_url


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _is_blocked_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _validate_public_host(host: str, *, allow_localhost_for_tests: bool = False) -> None:
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        raise ValueError("Download URL must include a valid hostname")
    if allow_localhost_for_tests and h in ("127.0.0.1", "localhost"):
        return
    if h == "localhost" or h.endswith((".localhost", ".local", ".internal")):
        raise ValueError(f"Refusing local or private host: {h}")
    if _is_blocked_ip(h):
        raise ValueError(f"Refusing private or local IP address: {h}")


def _assert_resolved_host_public(host: str, port: int = 443, *, allow_localhost_for_tests: bool = False) -> None:
    h = (host or "").strip().lower().rstrip(".")
    _validate_public_host(h, allow_localhost_for_tests=allow_localhost_for_tests)
    if allow_localhost_for_tests and h in ("127.0.0.1", "localhost"):
        return
    infos = socket.getaddrinfo(h, port or 443, type=socket.SOCK_STREAM)
    if not infos:
        raise OSError(f"DNS lookup returned no addresses for '{h}'")
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = str(sockaddr[0])
        if _is_blocked_ip(ip_str):
            raise ValueError(f"Refusing host '{h}' resolving to private or local IP {ip_str}")


def _extract_expected_sha256(headers: Any) -> str | None:
    if not headers:
        return None
    # Only trust X-Linked-Etag (HuggingFace Git-LFS/Xet SHA256); CDN ETag is a Xet Merkle hash, not SHA256.
    raw = (headers.get("X-Linked-Etag") or "").strip()
    if raw.startswith("W/"):
        raw = raw[2:].strip()
    raw = raw.strip('"').strip("'").strip()
    if _SHA256_HEX_RE.fullmatch(raw):
        return raw.lower()
    return None


class _HFRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Capture X-Linked-Etag from HF 302 redirects, block SSRF/HTTP downgrades, and isolate domain tokens."""

    def __init__(self, *, allow_localhost: bool = False) -> None:
        super().__init__()
        self.linked_sha256: str | None = None
        self.final_url: str | None = None
        self._allow_localhost = allow_localhost

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self.linked_sha256 is None:
            sha = _extract_expected_sha256(headers)
            if sha:
                self.linked_sha256 = sha
        resolved_new = urljoin(req.full_url, str(newurl or ""))
        parsed = urlparse(resolved_new)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        is_allowed_local = self._allow_localhost and scheme == "http" and host in ("127.0.0.1", "localhost")
        if scheme != "https" and not is_allowed_local:
            raise urllib.error.URLError(f"Refusing non-HTTPS redirect to {scheme}://{host}")
        try:
            _assert_resolved_host_public(host, parsed.port or 443, allow_localhost_for_tests=self._allow_localhost)
        except ValueError as exc:
            raise urllib.error.URLError(str(exc)) from exc
        self.final_url = resolved_new
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved_new)
        if new_req is not None:
            new_req.remove_header("Authorization")
            auth_hdr = _auth_headers_for_url(resolved_new).get("Authorization")
            if auth_hdr:
                new_req.add_header("Authorization", auth_hdr)
        return new_req


@contextlib.contextmanager
def _thread_background_io() -> Any:
    """Lower both CPU and Disk I/O priority on Windows for heavy background hashing."""
    entered = False
    k32 = None
    h = None
    if sys.platform == "win32":
        try:
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.GetCurrentThread.restype = wintypes.HANDLE
            k32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
            k32.SetThreadPriority.restype = wintypes.BOOL
            h = k32.GetCurrentThread()
            entered = bool(k32.SetThreadPriority(h, 0x00010000))  # THREAD_MODE_BACKGROUND_BEGIN
        except Exception:
            entered = False
    try:
        yield
    finally:
        if entered and k32 is not None and h is not None:
            try:
                k32.SetThreadPriority(h, 0x00020000)  # THREAD_MODE_BACKGROUND_END
            except Exception:
                pass


def _hash_file_sha256(
    path: str,
    cancel_ev: threading.Event | None = None,
    stop_ev: threading.Event | None = None,
    on_progress: Callable[[int], None] | None = None,
) -> str | None:
    h = hashlib.sha256()
    hashed = 0
    with _thread_background_io():
        with open(path, "rb") as f:
            while True:
                if (cancel_ev is not None and cancel_ev.is_set()) or (stop_ev is not None and stop_ev.is_set()):
                    return None
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
                hashed += len(chunk)
                if on_progress is not None:
                    on_progress(hashed)
    return h.hexdigest().lower()


_HASH_READ_BYTES = 1024 * 1024
_HASH_TICK_MAX_BYTES = 32 * 1024 * 1024


class _PartHasher:
    """Incremental SHA256 of a .part file that is only ever appended to (curl --continue-at -)."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._h = hashlib.sha256()
        self.offset = 0

    def reset(self) -> None:
        self._h = hashlib.sha256()
        self.offset = 0

    def catch_up(
        self,
        max_bytes: int | None = None,
        cancel_ev: threading.Event | None = None,
        stop_ev: threading.Event | None = None,
        on_chunk: Callable[[int], None] | None = None,
    ) -> bool:
        """Hash newly appended bytes. Returns False only if cancelled/stopped. Raises OSError on read failure."""
        try:
            size = os.path.getsize(self.path)
        except OSError:
            self.reset()
            return True
        if size < self.offset:
            self.reset()
        if size == self.offset:
            return True
        target = size if max_bytes is None else min(size, self.offset + max_bytes)
        with open(self.path, "rb") as f:
            f.seek(self.offset)
            while self.offset < target:
                if (cancel_ev is not None and cancel_ev.is_set()) or (stop_ev is not None and stop_ev.is_set()):
                    return False
                chunk = f.read(min(_HASH_READ_BYTES, target - self.offset))
                if not chunk:
                    break
                self._h.update(chunk)
                self.offset += len(chunk)
                if on_chunk is not None:
                    on_chunk(self.offset)
        return True

    def hexdigest(self) -> str:
        return self._h.copy().hexdigest().lower()


class DownloadConflictError(RuntimeError):
    """Raised when the requested model file is already downloading or already exists."""


class EngineNotInstalledError(RuntimeError):
    """Raised when downloading models whose runtime engine (ComfyUI / llama.cpp) is not installed."""


def is_comfy_engine_installed() -> bool:
    cdir = config.comfy_dir()
    if not cdir or not os.path.isfile(os.path.join(cdir, "main.py")):
        return False
    resolved_py = config.resolve_comfy_python(cdir, allow_app_fallback=False)
    if not resolved_py:
        return False
    from fs.core import env_installer

    return env_installer.is_python_home_valid(resolved_py)


def is_llm_engine_installed() -> bool:
    ldir = config.llm_dir()
    return bool(ldir and os.path.isfile(os.path.join(ldir, "llama-server.exe")))


class _InstallTransferCoordinator:
    """Serialize heavy runtime installs and model downloads so they never contend on disk/network."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._engine_exec_lock = threading.Lock()
        self._exec_holder: str | None = None
        self._active_env_targets: set[str] = set()
        self._active_model_transfers = 0

    def _wake_downloader(self) -> None:
        dl = _DOWNLOADER
        if dl is not None:
            dl._wake_event.set()

    def mark_env_job_queued(self, target: str) -> None:
        with self._cond:
            self._active_env_targets.add(target)
            self._cond.notify_all()

    def mark_env_job_finished(self, target: str) -> None:
        with self._cond:
            self._active_env_targets.discard(target)
            self._cond.notify_all()
        self._wake_downloader()

    def is_env_target_active(self, target: str) -> bool:
        with self._cond:
            return target in self._active_env_targets

    def has_any_env_active(self) -> bool:
        with self._cond:
            return bool(self._active_env_targets)

    def acquire_env_execution_slot(
        self,
        target: str,
        cancel_ev: threading.Event,
        on_waiting: Callable[[str], None] | None = None,
    ) -> None:
        acquired = self._engine_exec_lock.acquire(blocking=False)
        if not acquired:
            if on_waiting:
                on_waiting("Queued — waiting for active installation…")
            while not self._engine_exec_lock.acquire(timeout=0.25):
                if cancel_ev.is_set():
                    raise InterruptedError("Cancelled")

        try:
            with self._cond:
                need_wait = self._active_model_transfers > 0
            if need_wait and on_waiting:
                on_waiting("Queued — waiting for active model download…")
            with self._cond:
                while self._active_model_transfers > 0:
                    if cancel_ev.is_set():
                        raise InterruptedError("Cancelled")
                    self._cond.wait(timeout=0.25)
                self._exec_holder = target
        except Exception:
            try:
                self._engine_exec_lock.release()
            except RuntimeError:
                pass
            raise

    def release_env_execution_slot(self, target: str) -> None:
        should_release = False
        with self._cond:
            if self._exec_holder == target:
                self._exec_holder = None
                should_release = True
            self._cond.notify_all()
        if should_release:
            try:
                self._engine_exec_lock.release()
            except RuntimeError:
                pass
        self._wake_downloader()

    def try_begin_model_transfer(self) -> bool:
        with self._cond:
            if self._active_env_targets:
                return False
            self._active_model_transfers += 1
            return True

    def end_model_transfer(self) -> None:
        with self._cond:
            if self._active_model_transfers > 0:
                self._active_model_transfers -= 1
            self._cond.notify_all()

    def has_any_transfer_active(self) -> bool:
        with self._cond:
            return bool(self._active_env_targets) or self._active_model_transfers > 0


_COORD = _InstallTransferCoordinator()


def is_any_transfer_active() -> bool:
    """Return True if any engine install or model download transfer is currently running."""
    return _COORD.has_any_transfer_active()


def get_session_drop_step() -> int:
    dl = get_downloader()
    with dl._lock:
        return int(dl._session_drop_step_locked())


def bump_session_drop_step(step: int) -> int:
    dl = get_downloader()
    with dl._lock:
        return int(dl._bump_session_drop_locked(step))


def is_group_busy(group: str) -> bool:
    """Return True if an engine install or any model download for `group` ('comfy'|'llm') is active."""
    grp = (group or "").strip().lower()
    if grp not in ("comfy", "llm"):
        return False
    if _COORD.is_env_target_active(grp):
        return True
    dl = get_downloader()
    for rec in dl.list_downloads():
        if rec.get("status") not in ("queued", "downloading", "pausing", "cancelling"):
            continue
        slot_def = MODEL_SLOTS.get(str(rec.get("slot") or ""))
        if slot_def and slot_def.get("group") == grp:
            return True
    return False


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
                            **({"compat": detect_lora_compatibility(full_path)} if slot_id == "lora" else {}),
                        }
                    )
        except OSError:
            continue

    files.sort(key=lambda item: item["name"].lower())
    return files, partials


def _active_file_exists(slot_id: str, active_val: str, local_files: list[dict[str, Any]]) -> bool:
    if any(item["active"] and int(item.get("size_bytes") or 0) > 0 for item in local_files):
        return True
    base_dir = _slot_base_dir(slot_id)
    cleaned = (active_val or "").strip()
    if not cleaned:
        return False
    if os.path.isabs(cleaned):
        return config._is_nonempty_file(cleaned)
    if base_dir:
        for rel_dir in MODEL_SLOTS[slot_id]["scan_dirs"]:
            if config._is_nonempty_file(os.path.join(base_dir, rel_dir, cleaned)):
                return True
    return False


def normalize_and_validate_download_url(raw_url: str, *, allow_localhost_for_tests: bool = False) -> str:
    cleaned = (raw_url or "").strip()
    if not cleaned:
        raise ValueError("Download URL cannot be empty")
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if parsed.username or parsed.password:
        raise ValueError("Download URL cannot contain embedded credentials")
    if allow_localhost_for_tests and scheme in ("http", "https") and host in ("127.0.0.1", "localhost"):
        return urlunparse(parsed)
    if scheme != "https":
        raise ValueError("Only public https:// model file URLs are allowed")
    _validate_public_host(host, allow_localhost_for_tests=allow_localhost_for_tests)
    if host in _ALLOWED_HF_HOSTS:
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
    if not parsed.path or parsed.path == "/":
        raise ValueError("Download URL must point to a model file path")
    return urlunparse(parsed)


def validate_model_file_format(path: str, filename: str = "", *, strict: bool = True) -> None:
    """Reject empty files, HTML/XML/JSON error pages, and malformed safetensors/GGUF headers."""
    if not os.path.isfile(path):
        raise ValueError("Model file does not exist")
    size = os.path.getsize(path)
    if size <= 0:
        raise ValueError("Model file is empty (0 bytes)")
    target = (filename or os.path.basename(path)).lower()
    with open(path, "rb") as f:
        head = f.read(512)
    head_l = head.lstrip().lower()
    if head_l.startswith((b"<!doctype html", b"<html", b"<head", b"<?xml")):
        raise ValueError("File appears to be an HTML/XML page instead of a model file")
    if size < 65536 and head_l.startswith((b'{"error"', b'{"message"', b'{"detail"')):
        raise ValueError("File appears to be a JSON error response instead of a model file")
    if not strict:
        return
    if target.endswith(".safetensors"):
        if size < 10:
            raise ValueError("Invalid .safetensors file (too small)")
        hlen = struct.unpack("<Q", head[:8])[0]
        if hlen < 2 or hlen > min(64 * 1024 * 1024, size - 8):
            raise ValueError("Invalid .safetensors header length")
        with open(path, "rb") as f:
            f.seek(8)
            raw_hdr = f.read(hlen)
        try:
            parsed = json.loads(raw_hdr.decode("utf-8"))
        except Exception as exc:
            raise ValueError("Invalid .safetensors JSON header") from exc
        if not isinstance(parsed, dict):
            raise ValueError("Invalid .safetensors header structure")
    elif target.endswith(".gguf"):
        if size < 4 or head[:4] != b"GGUF":
            raise ValueError("Invalid .gguf file (missing GGUF magic header)")
    elif target.endswith((".pth", ".pt", ".ckpt")):
        is_zip = head[:2] == b"PK"
        is_pickle = len(head) >= 2 and head[0] == 0x80 and head[1] in (2, 3, 4, 5)
        if not (is_zip or is_pickle):
            raise ValueError("Invalid PyTorch checkpoint file (expected ZIP or pickle header)")


_LORA_DOUBLE_BLOCK_RE = re.compile(r"double_blocks[._](\d+)(?:[._]|$)")
_LORA_SINGLE_BLOCK_RE = re.compile(r"single_blocks[._](\d+)(?:[._]|$)")
_LORA_TB_RE = re.compile(r"(?<!single_)transformer_blocks[._](\d+)(?:[._]|$)")
_LORA_STB_RE = re.compile(r"single_transformer_blocks[._](\d+)(?:[._]|$)")
_LORA_UNKNOWN_COMPAT: dict[str, Any] = {
    "family": "unknown",
    "family_name": "Unknown",
    "short_label": "Unknown",
    "compatible": None,
}


def detect_lora_compatibility(path: str) -> dict[str, Any]:
    """Inspect a .safetensors LoRA JSON header and classify target model compatibility.

    Reads only the header bytes (never loads tensor weights) and never raises.
    """
    if not path or not str(path).lower().endswith(".safetensors"):
        return dict(_LORA_UNKNOWN_COMPAT)
    try:
        if not os.path.isfile(path):
            return dict(_LORA_UNKNOWN_COMPAT)
        size = os.path.getsize(path)
        if size < 10:
            return dict(_LORA_UNKNOWN_COMPAT)
        with open(path, "rb") as f:
            raw_len = f.read(8)
            if len(raw_len) < 8:
                return dict(_LORA_UNKNOWN_COMPAT)
            hlen = struct.unpack("<Q", raw_len)[0]
            if hlen < 2 or hlen > min(32 * 1024 * 1024, size - 8):
                return dict(_LORA_UNKNOWN_COMPAT)
            raw_hdr = f.read(hlen)
        parsed = json.loads(raw_hdr.decode("utf-8"))
        if not isinstance(parsed, dict):
            return dict(_LORA_UNKNOWN_COMPAT)
    except Exception:
        return dict(_LORA_UNKNOWN_COMPAT)

    meta = parsed.get("__metadata__")
    meta_dict = meta if isinstance(meta, dict) else {}
    keys = [str(k) for k in parsed.keys() if k != "__metadata__"]
    keys_low = [k.lower() for k in keys]
    base_ver = " ".join(
        str(meta_dict.get(k) or "")
        for k in ("ss_base_model_version", "modelspec.architecture", "base_model", "ss_sd_model_name")
    ).lower()

    def _has_any(sub: str) -> bool:
        return any(sub in k for k in keys_low)

    # 1. Z-Image-Turbo (Lumina2 / NextDiT)
    if any(t in base_ver for t in ("zimage", "z-image", "z_image", "lumina2")):
        return {
            "family": "z_image_turbo",
            "family_name": "Z-Image-Turbo",
            "short_label": "Z-Image",
            "compatible": True,
        }
    has_layers_prefix = any(("layers." in k or "layers_" in k) for k in keys_low)
    if has_layers_prefix and (
        _has_any("adaln_modulation")
        or (_has_any("attention.to_q") and _has_any("feed_forward.w1"))
    ):
        return {
            "family": "z_image_turbo",
            "family_name": "Z-Image-Turbo",
            "short_label": "Z-Image",
            "compatible": True,
        }

    # 2. Qwen Image 2.1
    if any(t in base_ver for t in ("qwen-image", "qwen_image", "qwen21", "qwen-2.1")):
        return {
            "family": "qwen21",
            "family_name": "Qwen Image 2.1",
            "short_label": "Qwen 2.1",
            "compatible": True,
        }
    has_tb = _has_any("transformer_blocks")
    has_stb = _has_any("single_transformer_blocks")
    if has_tb and (
        _has_any("img_mlp")
        or _has_any("txt_mlp")
        or _has_any("img_mod")
        or _has_any("txt_mod")
    ):
        return {
            "family": "qwen21",
            "family_name": "Qwen Image 2.1",
            "short_label": "Qwen 2.1",
            "compatible": True,
        }
    if has_tb and _has_any("time_text_embed") and not _has_any("ff_context") and not has_stb:
        return {
            "family": "qwen21",
            "family_name": "Qwen Image 2.1",
            "short_label": "Qwen 2.1",
            "compatible": True,
        }

    # 3. FLUX.2 Klein 4B vs FLUX.1 (12B)
    if any(t in base_ver for t in ("flux2", "flux.2", "flux-2", "klein")):
        return {
            "family": "flux2_klein",
            "family_name": "FLUX.2 Klein 4B",
            "short_label": "FLUX.2 Klein",
            "compatible": True,
        }
    if any(t in base_ver for t in ("flux1", "flux.1", "flux-1")):
        return {
            "family": "unsupported",
            "family_name": "Unsupported (FLUX.1)",
            "short_label": "FLUX.1",
            "compatible": False,
        }

    double_idxs = [int(m.group(1)) for k in keys_low if (m := _LORA_DOUBLE_BLOCK_RE.search(k))]
    single_idxs = [int(m.group(1)) for k in keys_low if (m := _LORA_SINGLE_BLOCK_RE.search(k))]
    if double_idxs or single_idxs:
        max_double = max(double_idxs) if double_idxs else -1
        max_single = max(single_idxs) if single_idxs else -1
        if max_double >= 8 or max_single >= 20:
            return {
                "family": "unsupported",
                "family_name": "Unsupported (FLUX.1)",
                "short_label": "FLUX.1",
                "compatible": False,
            }
        return {
            "family": "flux2_klein",
            "family_name": "FLUX.2 Klein 4B",
            "short_label": "FLUX.2 Klein",
            "compatible": True,
        }

    if has_stb:
        stb_idxs = [int(m.group(1)) for k in keys_low if (m := _LORA_STB_RE.search(k))]
        tb_idxs = [int(m.group(1)) for k in keys_low if (m := _LORA_TB_RE.search(k))]
        max_stb = max(stb_idxs) if stb_idxs else -1
        max_tb = max(tb_idxs) if tb_idxs else -1
        if max_stb >= 20 or max_tb >= 8:
            return {
                "family": "unsupported",
                "family_name": "Unsupported (FLUX.1)",
                "short_label": "FLUX.1",
                "compatible": False,
            }
        return {
            "family": "flux2_klein",
            "family_name": "FLUX.2 Klein 4B",
            "short_label": "FLUX.2 Klein",
            "compatible": True,
        }

    # 4. Unsupported SDXL / SD 1.5 / SD3 / Wan / Hunyuan
    if (
        any(t in base_ver for t in ("sdxl", "sd_xl", "pony", "illustrious"))
        or _has_any("lora_te2_")
        or _has_any("text_encoder_2")
    ):
        return {
            "family": "unsupported",
            "family_name": "Unsupported (SDXL)",
            "short_label": "SDXL",
            "compatible": False,
        }
    if any(t in base_ver for t in ("sd_v1", "sd15", "sd_1", "sd2")) or any(
        _has_any(tok)
        for tok in (
            "down_blocks",
            "up_blocks",
            "mid_block",
            "lora_unet_input_blocks",
            "lora_unet_output_blocks",
            "lora_te_text_model",
            "lora_te1_",
        )
    ):
        return {
            "family": "unsupported",
            "family_name": "Unsupported (SD 1.5 / SDXL)",
            "short_label": "SD / SDXL",
            "compatible": False,
        }
    if (
        any(t in base_ver for t in ("sd3", "wan", "hunyuan", "auraflow", "hidream", "chroma"))
        or _has_any("joint_blocks")
        or _has_any("double_stream_blocks")
    ):
        return {
            "family": "unsupported",
            "family_name": "Unsupported architecture",
            "short_label": "Unsupported",
            "compatible": False,
        }

    return dict(_LORA_UNKNOWN_COMPAT)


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
    if slot_id == "llm_model" and "mmproj" in raw.lower():
        raise ValueError("Cannot download an mmproj file into the main LLM model slot")
    if slot_id == "llm_mmproj" and "mmproj" not in raw.lower():
        raise ValueError("Filename for 'llm_mmproj' must include 'mmproj'")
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


def _is_dns_or_offline_error(exc: BaseException) -> bool:
    low = str(exc or "").lower()
    return any(tok in low for tok in ("11001", "getaddrinfo", "name or service not known", "10051", "10065"))


def _replace_with_retry(src: str | Path, dst: str | Path, retries: int = 5, delay: float = 0.15) -> None:
    """Replace destination file with short retries for transient Windows file locks."""
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            last_err = exc
            if attempt + 1 < retries:
                time.sleep(delay * (attempt + 1))
    if last_err is not None:
        raise last_err


def _is_retryable_download_error(exc: BaseException) -> bool:
    """Return True for transient network/HTTP errors that can safely resume from .part."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in _RETRYABLE_HTTP_CODES
    if isinstance(exc, urllib.error.URLError):
        reason_str = str(exc.reason or "").lower()
        if (
            "only https://" in reason_str
            or "disallowed redirect" in reason_str
            or "insecure redirect" in reason_str
            or "refusing " in reason_str
        ):
            return False
        return True
    if isinstance(exc, (http.client.HTTPException, TimeoutError, socket.timeout, ConnectionError)):
        return True
    if isinstance(exc, OSError):
        if isinstance(exc, (PermissionError, FileNotFoundError)):
            return False
        if getattr(exc, "errno", None) in (errno.ENOSPC, errno.EACCES, errno.EPERM, errno.ENOENT):
            return False
        return True
    return False


def _format_download_error(exc: BaseException, url: str = "") -> str:
    """Return a clean, actionable user-facing error message for download failures."""
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in (401, 403):
            host = (urlparse(str(url or getattr(exc, "url", "") or "")).hostname or "").lower()
            if host in _ALLOWED_CIVITAI_HOSTS:
                return f"Access denied (HTTP {exc.code}) — check CIVITAI_TOKEN if this model requires authentication"
            if host in _ALLOWED_HF_HOSTS:
                return f"Access denied (HTTP {exc.code}) — check HF_TOKEN if this model requires authentication"
            return f"Access denied (HTTP {exc.code}) — server rejected the request"
        if exc.code == 404:
            return "Model file not found on server (HTTP 404)"
        return f"Server error (HTTP {exc.code}) — click Resume to retry"
    msg = str(exc or "").strip()
    low = msg.lower()
    if "11001" in low or "getaddrinfo" in low or "name or service not known" in low:
        return "Network / DNS unreachable — check your internet connection and click Resume"
    if isinstance(exc, (TimeoutError, socket.timeout)) or "timed out" in low:
        return "Connection timed out — click Resume to continue"
    if (
        isinstance(exc, (http.client.IncompleteRead, http.client.RemoteDisconnected, ConnectionResetError, ConnectionAbortedError))
        or "incompleteread" in low
        or "remotedisconnected" in low
        or "10054" in low
        or "10053" in low
        or "interrupted early" in low
    ):
        return "Connection interrupted — click Resume to continue"
    return msg or "Download failed"


def _set_current_thread_below_normal() -> None:
    """Lower current thread scheduling priority on Windows so UI and drivers stay responsive."""
    if sys.platform != "win32":
        return
    try:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentThread.restype = wintypes.HANDLE
        kernel32.SetThreadPriority.argtypes = [wintypes.HANDLE, ctypes.c_int]
        kernel32.SetThreadPriority.restype = wintypes.BOOL
        kernel32.SetThreadPriority(kernel32.GetCurrentThread(), -1)  # THREAD_PRIORITY_BELOW_NORMAL
    except Exception:
        pass


def _set_process_low_io_priority(proc: Any) -> bool:
    """Set Windows ProcessIoPriority = IoPriorityLow (1) so heavy downloads never starve system disk I/O."""
    if sys.platform != "win32" or proc is None:
        return False
    handle = getattr(proc, "_handle", None)
    if not handle:
        return False
    try:
        from ctypes import wintypes

        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtSetInformationProcess.argtypes = [wintypes.HANDLE, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
        ntdll.NtSetInformationProcess.restype = ctypes.c_long
        prio = ctypes.c_ulong(1)  # IoPriorityLow
        status = ntdll.NtSetInformationProcess(
            wintypes.HANDLE(int(handle)),
            33,  # ProcessIoPriority
            ctypes.byref(prio),
            ctypes.sizeof(prio),
        )
        return status == 0
    except Exception:
        return False


def _read_system_cpu_percent() -> float | None:
    if psutil is None:
        return None
    try:
        return float(psutil.cpu_percent(interval=None))
    except Exception:
        return None


class _TokenBucket:
    """Token-bucket rate limiter with a 0.25s max burst cap (no post-stall catchup flood)."""

    MAX_BURST_S = 0.25

    def __init__(self) -> None:
        self._tokens = 0.0
        self._last_ts: float | None = None
        self._last_rate_bps = 0.0

    def reset(self, now: float | None = None) -> None:
        self._tokens = 0.0
        self._last_ts = now
        self._last_rate_bps = 0.0

    def consume(self, n_bytes: int, limit_mbps: float, now: float | None = None) -> float:
        t = time.monotonic() if now is None else now
        if limit_mbps <= 0.0:
            self.reset(t)
            return 0.0
        rate_bps = float(limit_mbps) * 1024.0 * 1024.0
        max_burst = max(float(64 * 1024), rate_bps * self.MAX_BURST_S)
        if self._last_ts is None or abs(rate_bps - self._last_rate_bps) > 1.0:
            self._tokens = 0.0
            self._last_ts = t
            self._last_rate_bps = rate_bps
        else:
            dt = max(0.0, t - self._last_ts)
            self._tokens = min(max_burst, self._tokens + dt * rate_bps)
            self._last_ts = t
        self._tokens -= float(n_bytes)
        if self._tokens < 0.0:
            return (-self._tokens) / rate_bps
        return 0.0


class _AutoSpeedGovernor:
    """Slow-start AIMD download speed governor: avoids initial gigabit spikes and remembers drops."""

    AUTO_STEPS_MBPS = (5.0, 8.0, 12.0, 15.0, 20.0, 25.0, 35.0, 50.0)
    START_STEP_IDX = 3  # 15 MB/s safe slow-start
    DROP_CEILINGS_MBPS = (0.0, 20.0, 12.0, 8.0, 5.0)
    HIGH_CPU_PCT = 80.0
    LOW_CPU_PCT = 65.0
    SAMPLE_INTERVAL_S = 0.5
    RAMP_UP_S = 5.0
    COOLDOWN_AFTER_CUT_S = 20.0
    SLOW_READ_S = 2.0

    def __init__(
        self,
        cpu_reader: Callable[[], float | None] | None = None,
        initial_drop_step: int = 0,
    ) -> None:
        self._cpu_reader = cpu_reader or _read_system_cpu_percent
        self._drop_step = max(0, min(len(self.DROP_CEILINGS_MBPS) - 1, int(initial_drop_step)))
        self._step_idx = self.START_STEP_IDX
        ceiling = self.DROP_CEILINGS_MBPS[self._drop_step]
        if ceiling > 0.0:
            while self._step_idx > 0 and self.AUTO_STEPS_MBPS[self._step_idx] > ceiling:
                self._step_idx -= 1
        self._last_sample_at: float | None = None
        self._cooldown_until = 0.0
        self._calm_since: float | None = None
        try:
            self._cpu_reader()  # prime psutil non-blocking counter
        except Exception:
            pass

    @property
    def drop_step(self) -> int:
        return self._drop_step

    def _current_auto_cap(self) -> float:
        auto_cap = self.AUTO_STEPS_MBPS[self._step_idx]
        drop_ceiling = self.DROP_CEILINGS_MBPS[self._drop_step]
        if drop_ceiling > 0.0:
            return min(auto_cap, drop_ceiling)
        return auto_cap

    def on_read_stall(self, read_dt: float, now: float | None = None) -> float | None:
        if read_dt < self.SLOW_READ_S:
            return None
        t = time.monotonic() if now is None else now
        self._step_idx = max(0, self._step_idx - 2)
        self._cooldown_until = t + self.COOLDOWN_AFTER_CUT_S
        self._calm_since = None
        return self._current_auto_cap()

    def on_network_drop(self, now: float | None = None) -> float:
        t = time.monotonic() if now is None else now
        self._drop_step = min(len(self.DROP_CEILINGS_MBPS) - 1, self._drop_step + 1)
        ceiling = self.DROP_CEILINGS_MBPS[self._drop_step]
        if ceiling > 0.0:
            while self._step_idx > 0 and self.AUTO_STEPS_MBPS[self._step_idx] > ceiling:
                self._step_idx -= 1
        self._cooldown_until = t + self.COOLDOWN_AFTER_CUT_S
        self._calm_since = None
        return ceiling

    def effective_limit_mbps(self, configured_mbps: int, now: float | None = None) -> float:
        if configured_mbps > 0:
            return float(configured_mbps)

        t = time.monotonic() if now is None else now
        if self._last_sample_at is None:
            self._last_sample_at = t
        elif (t - self._last_sample_at) >= self.SAMPLE_INTERVAL_S:
            self._last_sample_at = t
            try:
                cpu = self._cpu_reader()
            except Exception:
                cpu = None
            if cpu is not None:
                if cpu >= self.HIGH_CPU_PCT:
                    self._step_idx = max(0, self._step_idx - 2)
                    self._cooldown_until = t + self.COOLDOWN_AFTER_CUT_S
                    self._calm_since = None
                elif cpu <= self.LOW_CPU_PCT and t >= self._cooldown_until:
                    if self._calm_since is None:
                        self._calm_since = t
                    elif (t - self._calm_since) >= self.RAMP_UP_S:
                        self._step_idx = min(len(self.AUTO_STEPS_MBPS) - 1, self._step_idx + 1)
                        self._calm_since = t
                else:
                    self._calm_since = None

        return self._current_auto_cap()


def _wait_cancelable(cancel_ev: threading.Event, stop_ev: threading.Event | None, delay_s: float) -> bool:
    """Sleep up to delay_s in <=0.2s slices; return True if cancelled or stopped."""
    deadline = time.monotonic() + max(0.0, delay_s)
    while True:
        if cancel_ev.is_set() or (stop_ev is not None and stop_ev.is_set()):
            return True
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            return False
        if cancel_ev.wait(min(0.2, rem)):
            return True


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


def _find_system_curl() -> str | None:
    """Locate Windows built-in curl.exe (libcurl + Schannel) when available."""
    if sys.platform != "win32":
        return None
    sys_curl = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "curl.exe")
    if os.path.isfile(sys_curl):
        return sys_curl
    return shutil.which("curl.exe")


_WIFI_TOKENS = ("wi-fi", "wifi", "wireless", "wlan", "802.11")
_VIRTUAL_TOKENS = (
    "vpn",
    "wireguard",
    "wintun",
    "tunnel",
    "tap-",
    "tap ",
    "warp",
    "tailscale",
    "zerotier",
    "radmin",
    "miniport",
    "virtual",
    "loopback",
    "filter",
    "qos",
    "bluetooth",
    "hyper-v",
    "vmware",
    "virtualbox",
)


def _classify_wifi_from_adapters(best_type: int, best_descr: str, active_rows: list[tuple[int, str]]) -> bool:
    """Classify default-route connectivity as Wi-Fi, including when routed through a VPN tunnel."""
    low = (best_descr or "").lower()
    if best_type == 71 or any(tok in low for tok in _WIFI_TOKENS):
        return True
    if best_type in (53, 131) or any(tok in low for tok in _VIRTUAL_TOKENS):
        has_active_wifi = any(t == 71 or any(tok in d.lower() for tok in _WIFI_TOKENS) for t, d in active_rows)
        has_active_phys_eth = any(
            t == 6
            and not any(tok in d.lower() for tok in _VIRTUAL_TOKENS)
            and not any(tok in d.lower() for tok in _WIFI_TOKENS)
            for t, d in active_rows
        )
        if has_active_wifi and not has_active_phys_eth:
            return True
    return False


def _is_wifi_default_route() -> bool:
    """Detect via IP Helper API whether the default internet route uses a Wi-Fi adapter (even under VPN)."""
    if sys.platform != "win32":
        return False
    try:
        from ctypes import wintypes

        class _MIB_IFROW(ctypes.Structure):
            _fields_ = [
                ("wszName", wintypes.WCHAR * 256),
                ("dwIndex", wintypes.DWORD),
                ("dwType", wintypes.DWORD),
                ("dwMtu", wintypes.DWORD),
                ("dwSpeed", wintypes.DWORD),
                ("dwPhysAddrLen", wintypes.DWORD),
                ("bPhysAddr", ctypes.c_ubyte * 8),
                ("dwAdminStatus", wintypes.DWORD),
                ("dwOperStatus", wintypes.DWORD),
                ("dwLastChange", wintypes.DWORD),
                ("dwInOctets", wintypes.DWORD),
                ("dwInUcastPkts", wintypes.DWORD),
                ("dwInNUcastPkts", wintypes.DWORD),
                ("dwInDiscards", wintypes.DWORD),
                ("dwInErrors", wintypes.DWORD),
                ("dwInUnknownProtos", wintypes.DWORD),
                ("dwOutOctets", wintypes.DWORD),
                ("dwOutUcastPkts", wintypes.DWORD),
                ("dwOutNUcastPkts", wintypes.DWORD),
                ("dwOutDiscards", wintypes.DWORD),
                ("dwOutErrors", wintypes.DWORD),
                ("dwOutQLen", wintypes.DWORD),
                ("dwDescrLen", wintypes.DWORD),
                ("bDescr", ctypes.c_ubyte * 256),
            ]

        iphlp = ctypes.windll.iphlpapi
        dest = struct.unpack("<I", socket.inet_aton("1.1.1.1"))[0]
        idx = wintypes.DWORD(0)
        if iphlp.GetBestInterface(dest, ctypes.byref(idx)) != 0 or idx.value == 0:
            return False
        row = _MIB_IFROW()
        row.dwIndex = idx.value
        if iphlp.GetIfEntry(ctypes.byref(row)) != 0:
            return False
        best_type = int(row.dwType)
        descr_len = min(int(row.dwDescrLen), 256)
        best_descr = bytes(row.bDescr[:descr_len]).decode("mbcs", errors="replace").rstrip("\x00")
        if _classify_wifi_from_adapters(best_type, best_descr, []):
            return True

        low = best_descr.lower()
        if best_type in (53, 131) or any(tok in low for tok in _VIRTUAL_TOKENS):
            sz = wintypes.DWORD(0)
            iphlp.GetIfTable(None, ctypes.byref(sz), False)
            if sz.value >= 4:
                buf = ctypes.create_string_buffer(sz.value)
                if iphlp.GetIfTable(buf, ctypes.byref(sz), False) == 0:
                    cnt = struct.unpack_from("<I", buf, 0)[0]
                    row_sz = ctypes.sizeof(_MIB_IFROW)
                    active_rows: list[tuple[int, str]] = []
                    for i in range(cnt):
                        off = 4 + i * row_sz
                        if off + row_sz > len(buf):
                            break
                        r = _MIB_IFROW.from_buffer_copy(buf, off)
                        if r.dwOperStatus in (4, 5) and r.dwType != 24:
                            d_len = min(int(r.dwDescrLen), 256)
                            d_txt = bytes(r.bDescr[:d_len]).decode("mbcs", errors="replace").rstrip("\x00")
                            active_rows.append((int(r.dwType), d_txt))
                    return _classify_wifi_from_adapters(best_type, best_descr, active_rows)
        return False
    except Exception:
        return False


def _get_default_gateway_ipv4() -> int | None:
    """Return the default IPv4 gateway address in network byte order via IP Helper API (Windows only)."""
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes

        class _MIB_IPFORWARDROW(ctypes.Structure):
            _fields_ = [
                ("dwForwardDest", wintypes.DWORD),
                ("dwForwardMask", wintypes.DWORD),
                ("dwForwardPolicy", wintypes.DWORD),
                ("dwForwardNextHop", wintypes.DWORD),
                ("dwForwardIfIndex", wintypes.DWORD),
                ("dwForwardType", wintypes.DWORD),
                ("dwForwardProto", wintypes.DWORD),
                ("dwForwardAge", wintypes.DWORD),
                ("dwForwardNextHopAS", wintypes.DWORD),
                ("dwForwardMetric1", wintypes.DWORD),
                ("dwForwardMetric2", wintypes.DWORD),
                ("dwForwardMetric3", wintypes.DWORD),
                ("dwForwardMetric4", wintypes.DWORD),
                ("dwForwardMetric5", wintypes.DWORD),
            ]

        iphlp = ctypes.windll.iphlpapi
        dest = struct.unpack("<I", socket.inet_aton("1.1.1.1"))[0]
        row = _MIB_IPFORWARDROW()
        if iphlp.GetBestRoute(wintypes.DWORD(dest), wintypes.DWORD(0), ctypes.byref(row)) != 0:
            return None
        hop = int(row.dwForwardNextHop)
        return hop if hop != 0 else None
    except Exception:
        return None


def _ping_ipv4_rtt_ms(ipv4_addr: int, timeout_ms: int = 400) -> float | None:
    """Send a single ICMP echo via Windows iphlpapi (zero subprocesses); returns RTT in ms or None."""
    if sys.platform != "win32" or not ipv4_addr:
        return None
    handle = None
    iphlp = None
    try:
        from ctypes import wintypes

        iphlp = ctypes.windll.iphlpapi
        iphlp.IcmpCreateFile.restype = wintypes.HANDLE
        iphlp.IcmpCloseHandle.argtypes = [wintypes.HANDLE]
        iphlp.IcmpCloseHandle.restype = wintypes.BOOL
        iphlp.IcmpSendEcho.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.WORD,
            ctypes.c_void_p,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        iphlp.IcmpSendEcho.restype = wintypes.DWORD

        handle = iphlp.IcmpCreateFile()
        if not handle or handle == wintypes.HANDLE(-1).value:
            handle = None
            return None
        payload = b"ns"
        reply_buf = ctypes.create_string_buffer(64)
        cnt = iphlp.IcmpSendEcho(
            handle,
            wintypes.DWORD(int(ipv4_addr)),
            payload,
            wintypes.WORD(len(payload)),
            None,
            reply_buf,
            wintypes.DWORD(len(reply_buf)),
            wintypes.DWORD(max(50, int(timeout_ms))),
        )
        if cnt < 1:
            return None
        # ICMP_ECHO_REPLY: Address (4), Status (4), RoundTripTime (4)
        _addr, status, rtt_ms = struct.unpack_from("<III", reply_buf, 0)
        if status != 0:
            return None
        return float(rtt_ms)
    except Exception:
        return None
    finally:
        if handle is not None and iphlp is not None:
            try:
                iphlp.IcmpCloseHandle(handle)
            except Exception:
                pass


def _compute_curl_limit_mbps(configured_mbps: int, is_wifi: bool, drop_step: int) -> float:
    """Resolve effective curl rate cap in MB/s (0.0 means unthrottled)."""
    if configured_mbps > 0:
        return float(configured_mbps)
    steps = _CURL_WIFI_AUTO_STEPS_MBPS if is_wifi else _CURL_ETH_AUTO_STEPS_MBPS
    idx = max(0, min(len(steps) - 1, int(drop_step)))
    return steps[idx]


def _build_curl_invocation(
    curl_exe: str,
    url: str,
    part_path: str,
    header_path: str,
    *,
    offset: int = 0,
    limit_mbps: float = 0.0,
    auth_headers: dict[str, str] | None = None,
) -> tuple[list[str], str]:
    """Build curl.exe command args and stdin config (-K -) keeping auth tokens off CLI."""
    cmd = [
        curl_exe,
        "--silent",
        "--show-error",
        "--fail",
        "--proto", "=https",
        "--proto-redir", "=https",
        "--connect-timeout", "20",
        "--speed-limit", "1024",
        "--speed-time", "25",
        "--output", part_path,
        "--dump-header", header_path,
        "-K", "-",
    ]
    if offset > 0:
        cmd.extend(["--continue-at", "-"])
    if limit_mbps > 0:
        rate_k = max(64, int(round(limit_mbps * 1024)))
        cmd.extend(["--limit-rate", f"{rate_k}K"])
    cmd.append(url)

    cfg_lines = [f'user-agent = "NoFrameStudio/{APP_VERSION}"']
    if auth_headers:
        auth_val = str(auth_headers.get("Authorization") or "")
        auth_clean = auth_val.replace("\r", "").replace("\n", "").replace('"', "").strip()
        if auth_clean:
            cfg_lines.append(f'header = "Authorization: {auth_clean}"')
    return cmd, "\n".join(cfg_lines) + "\n"


def _parse_curl_dump_headers(header_path: str, offset: int = 0) -> tuple[int, str | None]:
    """Extract (total_bytes, expected_sha256) from curl --dump-header output."""
    if not header_path or not os.path.isfile(header_path):
        return (0, None)
    try:
        with open(header_path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
    except OSError:
        return (0, None)

    norm_raw = raw.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
    blocks = [b.strip() for b in re.split(r"\n\s*\n", norm_raw) if b.strip()]
    http_blocks: list[list[str]] = []
    for blk in blocks:
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        if not lines or not lines[0].upper().startswith("HTTP/"):
            continue
        m_st = re.match(r"^HTTP/\S+\s+(\d{3})", lines[0], re.IGNORECASE)
        if m_st and 100 <= int(m_st.group(1)) < 200:
            continue
        http_blocks.append(lines)

    if not http_blocks:
        return (0, None)

    expected_sha: str | None = None
    for lines in http_blocks:
        for ln in lines[1:]:
            if ":" not in ln:
                continue
            k, v = ln.split(":", 1)
            if k.strip().lower() == "x-linked-etag":
                cand = v.strip()
                if cand.startswith("W/"):
                    cand = cand[2:].strip()
                cand = cand.strip('"').strip("'").strip()
                if _SHA256_HEX_RE.fullmatch(cand):
                    expected_sha = cand.lower()
                    break
        if expected_sha:
            break

    last_lines = http_blocks[-1]
    m_last = re.match(r"^HTTP/\S+\s+(\d{3})", last_lines[0], re.IGNORECASE)
    status_code = int(m_last.group(1)) if m_last else 0
    cr_total = 0
    c_len = 0
    for ln in last_lines[1:]:
        if ":" not in ln:
            continue
        k, v = ln.split(":", 1)
        kl = k.strip().lower()
        vl = v.strip()
        if kl == "content-range":
            cr_total = _parse_content_range_total(vl)
        elif kl == "content-length" and vl.isdigit():
            c_len = int(vl)

    total_bytes = 0
    if cr_total > 0:
        total_bytes = cr_total
    elif status_code == 206 and c_len > 0 and offset > 0:
        total_bytes = offset + c_len
    elif status_code == 200 and c_len > 0:
        total_bytes = c_len
    return (total_bytes, expected_sha)


def _parse_curl_status_and_location(header_path: str) -> tuple[int, str]:
    """Extract (status_code, location) from the last non-1xx HTTP block in curl --dump-header."""
    if not header_path or not os.path.isfile(header_path):
        return (0, "")
    try:
        with open(header_path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
    except OSError:
        return (0, "")

    norm_raw = raw.replace("\r\r\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
    blocks = [b.strip() for b in re.split(r"\n\s*\n", norm_raw) if b.strip()]
    http_blocks: list[list[str]] = []
    for blk in blocks:
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        if not lines or not lines[0].upper().startswith("HTTP/"):
            continue
        m_st = re.match(r"^HTTP/\S+\s+(\d{3})", lines[0], re.IGNORECASE)
        if m_st and 100 <= int(m_st.group(1)) < 200:
            continue
        http_blocks.append(lines)
    if not http_blocks:
        return (0, "")

    last_lines = http_blocks[-1]
    m_last = re.match(r"^HTTP/\S+\s+(\d{3})", last_lines[0], re.IGNORECASE)
    status_code = int(m_last.group(1)) if m_last else 0
    location = ""
    for ln in last_lines[1:]:
        if ":" not in ln:
            continue
        k, v = ln.split(":", 1)
        if k.strip().lower() == "location":
            location = v.strip()
    return (status_code, location)


def _truncate_part_to_offset(part_path: str, offset: int) -> None:
    """Restore .part back to offset (or remove when offset == 0) after discarding a redirect body."""
    if not os.path.isfile(part_path):
        return
    try:
        if offset <= 0:
            os.remove(part_path)
            return
        if os.path.getsize(part_path) > offset:
            with open(part_path, "r+b") as f:
                f.truncate(offset)
    except OSError:
        pass


def _is_mirror_fallback_eligible(exc: BaseException, part_bytes: int) -> bool:
    """Return True when switching to a mirror URL is safe without losing resumable progress."""
    if "Refusing " in str(exc):
        return False
    low = str(exc).lower()
    if any(tok in low for tok in ("insufficient disk space", "disk write error")):
        return False
    if isinstance(exc, urllib.error.HTTPError):
        return True
    if isinstance(exc, RuntimeError):
        if any(tok in low for tok in ("sha256 mismatch", "format check", "integrity check")):
            return True
    if part_bytes > 0:
        return False
    return True


def _parse_curl_http_error_code(stderr_text: str) -> int | None:
    m = re.search(r"returned error:\s*(\d{3})", stderr_text or "")
    return int(m.group(1)) if m else None


def _terminate_proc_soft(proc: subprocess.Popen[Any] | None) -> None:
    """Best-effort terminate/kill of an active curl.exe child process."""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=2.0)
            return
        except subprocess.TimeoutExpired:
            pass
        proc.kill()
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass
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
        self._active_procs: dict[str, subprocess.Popen[Any]] = {}
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._allow_localhost_for_tests = allow_localhost_for_tests
        self._session_drop_step = 0
        self._session_drop_at: float | None = None

    def _session_drop_step_locked(self) -> int:
        step = self._session_drop_step
        if step > 0 and self._session_drop_at is not None:
            now = time.monotonic()
            decay = int((now - self._session_drop_at) // _SESSION_DROP_DECAY_S)
            if decay > 0:
                step = max(0, step - decay)
                self._session_drop_step = step
                self._session_drop_at = now if step > 0 else None
        return step

    def _bump_session_drop_locked(self, step: int) -> int:
        self._session_drop_step = max(self._session_drop_step, int(step))
        self._session_drop_at = time.monotonic() if self._session_drop_step > 0 else None
        return self._session_drop_step

    def _lower_session_drop_locked(self, step: int) -> None:
        if self._session_drop_step > step:
            self._session_drop_step = max(0, int(step))
            self._session_drop_at = time.monotonic() if self._session_drop_step > 0 else None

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
            "total_estimated": bool(rec.get("total_estimated", False)),
            "pct": rec["pct"],
            "speed_mbps": rec["speed_mbps"],
            "eta_s": rec["eta_s"],
            "detail": rec.get("detail", ""),
            "error": rec["error"],
            "expected_sha256": str(rec.get("expected_sha256") or ""),
            "activate": rec["activate"],
            "updated_at": rec["updated_at"],
        }

    def list_downloads(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._public_rec(r) for r in self._items.values()]

    def hydrate_partials_from_disk(self) -> int:
        """Scan configured model folders for leftover .part files and register them as paused."""
        added = 0
        now_ts = time.time()

        with self._lock:
            stale_paused: list[str] = []
            for dl_id, rec in self._items.items():
                if rec.get("status") != "paused":
                    continue
                if rec.get("sam2_files"):
                    s_dir = str(rec.get("dest_dir") or "")
                    files_spec = rec.get("sam2_files") or []
                    all_done = bool(s_dir and files_spec) and all(
                        os.path.isfile(os.path.join(s_dir, rel))
                        and os.path.getsize(os.path.join(s_dir, rel)) > 0
                        for rel, _sz in files_spec
                    )
                    has_any_partial = bool(s_dir) and any(
                        (
                            os.path.isfile(os.path.join(s_dir, rel))
                            and os.path.getsize(os.path.join(s_dir, rel)) > 0
                        )
                        or (
                            os.path.isfile(os.path.join(s_dir, rel + ".part"))
                            and os.path.getsize(os.path.join(s_dir, rel + ".part")) > 0
                        )
                        for rel, _sz in files_spec
                    )
                    if all_done or not has_any_partial:
                        stale_paused.append(dl_id)
                else:
                    dp = str(rec.get("dest_path") or "")
                    pp = str(rec.get("part_path") or "")
                    final_ok = bool(dp and os.path.isfile(dp) and os.path.getsize(dp) > 0)
                    part_ok = bool(pp and os.path.isfile(pp) and os.path.getsize(pp) > 0)
                    if final_ok or not part_ok:
                        stale_paused.append(dl_id)
            for dl_id in stale_paused:
                self._items.pop(dl_id, None)
                self._cancel_events.pop(dl_id, None)

        for item in get_catalog_items():
            slot_id = item["slot"]
            slot_def = MODEL_SLOTS[slot_id]
            base_dir = _slot_base_dir(slot_id)
            if not base_dir or base_dir.startswith(("\\\\", "//")):
                continue
            dest_dir = os.path.join(base_dir, slot_def["primary_dir"])
            dest_path = os.path.join(dest_dir, item["filename"])
            part_path = dest_path + ".part"
            if os.path.isfile(dest_path) and os.path.getsize(dest_path) > 0:
                continue
            if not os.path.isfile(part_path):
                continue
            try:
                part_bytes = os.path.getsize(part_path)
            except OSError:
                continue
            if part_bytes <= 0:
                continue

            norm_dest = os.path.normcase(os.path.abspath(dest_path))
            expected_total = int(float(item.get("size_gb") or 0) * (1024 ** 3))
            pct = round((part_bytes / expected_total) * 100.0, 1) if expected_total > 0 else 0.0

            with self._lock:
                already_tracked = any(
                    rec.get("catalog_id") == item["id"]
                    or (
                        rec.get("dest_path")
                        and os.path.normcase(os.path.abspath(str(rec["dest_path"]))) == norm_dest
                    )
                    for rec in self._items.values()
                )
                if already_tracked:
                    continue
                dl_id = f"dl_{uuid.uuid4().hex[:10]}"
                item_fam = str(item.get("family") or "").strip()
                should_auto_activate = (
                    item_fam in ("", "qwen21", "qwen3vl_enhancer", "tools")
                    and not _is_other_family_component(slot_id, item["filename"], item["id"])
                )
                rec = {
                    "id": dl_id,
                    "catalog_id": item["id"],
                    "slot": slot_id,
                    "label": item["name"],
                    "filename": item["filename"],
                    "url": item["url"],
                    "dest_dir": dest_dir,
                    "dest_path": dest_path,
                    "part_path": part_path,
                    "activate": should_auto_activate,
                    "status": "paused",
                    "downloaded_bytes": part_bytes,
                    "total_bytes": expected_total,
                    "total_estimated": expected_total > 0,
                    "pct": min(99.9, pct),
                    "speed_mbps": 0.0,
                    "eta_s": None,
                    "detail": "",
                    "error": "",
                    "updated_at": now_ts,
                }
                self._items[dl_id] = rec
                added += 1

        for _key, vdef in SAM2_VARIANTS.items():
            dest_dir = str(config.ROOT_DIR / "models" / vdef["dir_name"])
            if not os.path.isdir(dest_dir):
                continue
            if sam_wand._has_model_files(Path(dest_dir)):
                continue

            dl_bytes = 0
            for rel, _sz in vdef["files"]:
                fp = os.path.join(dest_dir, rel)
                pp = fp + ".part"
                try:
                    if os.path.isfile(fp):
                        dl_bytes += os.path.getsize(fp)
                    elif os.path.isfile(pp):
                        dl_bytes += os.path.getsize(pp)
                except OSError:
                    continue
            if dl_bytes <= 0:
                continue

            total_bytes = sum(sz for _, sz in vdef["files"])
            pct = round((dl_bytes / total_bytes) * 100.0, 1) if total_bytes > 0 else 0.0
            with self._lock:
                already_tracked = any(
                    rec.get("catalog_id") == vdef["catalog_id"] for rec in self._items.values()
                )
                if already_tracked:
                    continue
                dl_id = f"dl_{uuid.uuid4().hex[:10]}"
                rec = {
                    "id": dl_id,
                    "catalog_id": vdef["catalog_id"],
                    "slot": "sam2",
                    "label": f"{vdef['name']} (CPU ONNX)",
                    "filename": vdef["id"],
                    "url": vdef["base_url"],
                    "dest_dir": dest_dir,
                    "dest_path": dest_dir,
                    "part_path": "",
                    "sam2_files": list(vdef["files"]),
                    "activate": False,
                    "status": "paused",
                    "downloaded_bytes": dl_bytes,
                    "total_bytes": total_bytes,
                    "total_estimated": False,
                    "pct": min(99.9, pct),
                    "speed_mbps": 0.0,
                    "eta_s": None,
                    "detail": "",
                    "error": "",
                    "updated_at": now_ts,
                }
                self._items[dl_id] = rec
                added += 1

        return added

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
        expected_sha256: str | None = None,
        activate: bool = True,
        require_engine: bool = False,
    ) -> dict[str, Any]:
        cat_id = (catalog_id or "").strip() or None
        expected_total = 0
        explicit_sha = (expected_sha256 or "").strip().lower()
        if explicit_sha and not _SHA256_HEX_RE.fullmatch(explicit_sha):
            raise ValueError("Expected SHA256 must be a 64-character hexadecimal string")
        urls: list[str] = []
        source_labels: list[str] = []
        if cat_id:
            item = get_catalog_item(cat_id)
            if not item:
                raise ValueError(f"Unknown catalog model id: {cat_id}")
            slot_id = item["slot"]
            safe_filename = item["filename"]
            item_sources = item.get("sources") or [{"label": _infer_source_label(item["url"]), "url": item["url"]}]
            for src in item_sources:
                nu = normalize_and_validate_download_url(
                    src["url"], allow_localhost_for_tests=self._allow_localhost_for_tests
                )
                urls.append(nu)
                source_labels.append(str(src.get("label") or _infer_source_label(nu)))
            norm_url = urls[0]
            if not explicit_sha and item.get("sha256"):
                cand_sha = str(item["sha256"]).strip().lower()
                if _SHA256_HEX_RE.fullmatch(cand_sha):
                    explicit_sha = cand_sha
            label = item["name"]
            expected_total = int(float(item.get("size_gb") or 0) * (1024 ** 3))
        else:
            slot_id = (slot or "").strip()
            if slot_id not in MODEL_SLOTS:
                raise ValueError(f"Invalid target model slot: {slot_id or '(empty)'}")
            norm_url = normalize_and_validate_download_url(
                custom_url or "", allow_localhost_for_tests=self._allow_localhost_for_tests
            )
            urls = [norm_url]
            source_labels = [_infer_source_label(norm_url)]
            raw_fname = (filename or "").strip()
            if not raw_fname:
                raw_fname = unquote(os.path.basename(urlparse(norm_url).path))
            safe_filename = _validate_target_filename(raw_fname, slot_id)
            label = safe_filename

        slot_def = MODEL_SLOTS[slot_id]
        if require_engine:
            grp = slot_def["group"]
            if grp == "comfy" and not (is_comfy_engine_installed() or _COORD.is_env_target_active("comfy")):
                raise EngineNotInstalledError("Install ComfyUI engine first before downloading ComfyUI models.")
            if grp == "llm" and not (is_llm_engine_installed() or _COORD.is_env_target_active("llm")):
                raise EngineNotInstalledError("Install llama.cpp first before downloading LLM Prompt Enhancer models.")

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

            if cat_id:
                cat_entry = get_catalog_item(cat_id) or {}
                for alias_name in cat_entry.get("aliases", ()):
                    for rel_dir in slot_def["scan_dirs"]:
                        alias_path = os.path.join(base_dir, rel_dir, str(alias_name))
                        if os.path.isfile(alias_path) and os.path.getsize(alias_path) > 0:
                            raise DownloadConflictError(
                                f"{alias_name} already exists on disk (alias of {safe_filename})"
                            )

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
                "urls": urls,
                "source_labels": source_labels,
                "expected_sha256": explicit_sha,
                "dest_dir": dest_dir,
                "dest_path": dest_path,
                "part_path": part_path,
                "activate": bool(activate),
                "require_engine": bool(require_engine),
                "status": "queued",
                "downloaded_bytes": part_bytes,
                "total_bytes": expected_total,
                "total_estimated": expected_total > 0,
                "pct": min(99.9, pct),
                "speed_mbps": 0.0,
                "eta_s": None,
                "detail": "",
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
        active_proc = None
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
                active_proc = self._active_procs.get(dl_id)
                self._emit(rec)
            snap = self._public_rec(rec)
        if active_resp is not None:
            _close_response_soft(active_resp)
        if active_proc is not None:
            _terminate_proc_soft(active_proc)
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
        active_proc = None
        part_to_remove = ""
        sam2_dir_to_clean = ""
        sam2_files_to_clean: list[tuple[str, int]] = []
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
                active_proc = self._active_procs.get(dl_id)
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
                    if rec.get("sam2_files") and rec.get("dest_dir"):
                        sam2_dir_to_clean = str(rec["dest_dir"])
                        sam2_files_to_clean = list(rec.get("sam2_files") or [])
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
                    "detail": "",
                    "error": "",
                    "updated_at": time.time(),
                }
                snap = self._public_rec(emit_rec)

        if active_resp is not None:
            _close_response_soft(active_resp)
        if active_proc is not None:
            _terminate_proc_soft(active_proc)
        if part_to_remove:
            self._remove_part_file_safe(part_to_remove)
        if sam2_dir_to_clean:
            self._cleanup_sam2_parts(sam2_dir_to_clean, sam2_files_to_clean)
        if emit_rec is not None:
            with self._lock:
                self._emit(emit_rec)
        return snap

    def cancel_queued_for_dir(self, target_dir: str) -> int:
        """Cancel queued downloads targeting a rolled-back engine directory."""
        if not target_dir:
            return 0
        norm_base = os.path.normcase(os.path.abspath(target_dir))
        to_cancel: list[str] = []
        with self._lock:
            for dl_id in list(self._queue):
                rec = self._items.get(dl_id)
                if not rec or rec.get("status") != "queued":
                    continue
                dest = str(rec.get("dest_dir") or rec.get("dest_path") or "")
                if not dest:
                    continue
                norm_dest = os.path.normcase(os.path.abspath(dest))
                try:
                    if os.path.commonpath([norm_base, norm_dest]) == norm_base:
                        to_cancel.append(dl_id)
                except ValueError:
                    continue
        for dl_id in to_cancel:
            self.cancel_download(dl_id)
        return len(to_cancel)

    def discard_partial(self, catalog_id: str) -> dict[str, Any]:
        """Cancel any active/tracked download for catalog_id and delete its partial .part file."""
        item = get_catalog_item((catalog_id or "").strip())
        if not item:
            raise ValueError(f"Unknown catalog model id: {catalog_id}")
        base_dir = _slot_base_dir(item["slot"])
        slot_def = MODEL_SLOTS[item["slot"]]
        dest_dir = os.path.join(base_dir, slot_def["primary_dir"]) if base_dir else ""
        part_path = os.path.join(dest_dir, item["filename"] + ".part") if dest_dir else ""
        if dest_dir and part_path:
            abs_dir = os.path.abspath(dest_dir)
            abs_part = os.path.abspath(part_path)
            try:
                if os.path.commonpath([abs_dir, abs_part]) != abs_dir:
                    raise ValueError(f"Invalid catalog model path for {catalog_id}")
            except ValueError as exc:
                raise ValueError(f"Invalid catalog model path for {catalog_id}") from exc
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

    def enqueue_sam2_variant(self, variant: str = "sam2.1-tiny") -> dict[str, Any]:
        """Enqueue sequential download of a SAM 2.1 ONNX variant bundle."""
        key = (variant or "sam2.1-tiny").strip().lower().replace("_", "-")
        vdef = SAM2_VARIANTS.get(key)
        if not vdef:
            raise ValueError(f"Unknown SAM 2.1 variant: {variant}")
        installed = sam_wand.list_installed_variants().get(key, {})
        if installed.get("installed"):
            raise DownloadConflictError(f"{vdef['name']} is already installed")
        dest_dir = str(config.ROOT_DIR / "models" / vdef["dir_name"])
        total_bytes = sum(sz for _, sz in vdef["files"])
        with self._lock:
            stale_ids: list[str] = []
            for existing_id, existing in self._items.items():
                if existing.get("catalog_id") == vdef["catalog_id"]:
                    if existing["status"] in ("queued", "downloading", "pausing", "cancelling"):
                        raise DownloadConflictError(f"{vdef['name']} is already in the download queue")
                    stale_ids.append(existing_id)
            for sid in stale_ids:
                self._items.pop(sid, None)
                self._cancel_events.pop(sid, None)

            dl_id = f"dl_{uuid.uuid4().hex[:10]}"
            rec = {
                "id": dl_id,
                "catalog_id": vdef["catalog_id"],
                "slot": "sam2",
                "label": f"{vdef['name']} (CPU ONNX)",
                "filename": vdef["id"],
                "url": vdef["base_url"],
                "dest_dir": dest_dir,
                "dest_path": dest_dir,
                "part_path": "",
                "sam2_files": list(vdef["files"]),
                "activate": False,
                "status": "queued",
                "downloaded_bytes": 0,
                "total_bytes": total_bytes,
                "total_estimated": False,
                "pct": 0.0,
                "speed_mbps": 0.0,
                "eta_s": None,
                "detail": "",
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

    def enqueue_sam2_tiny(self) -> dict[str, Any]:
        """Enqueue sequential download of the 5-file SAM 2.1 Hiera Tiny ONNX bundle."""
        return self.enqueue_sam2_variant("sam2.1-tiny")

    @staticmethod
    def _existing_ancestor(path: str) -> str:
        cur = os.path.abspath(path)
        while cur and not os.path.exists(cur):
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        return cur or os.path.abspath(path)

    def enqueue_pack(self, pack: str = "required", *, require_engine: bool = False) -> dict[str, Any]:
        """Enqueue a curated model pack ('required', 'llm', or optional comfy family packs)."""
        pack_key = (pack or "").strip().lower()
        is_optional_comfy = False
        if pack_key == "required":
            profile = config.vram_profile()
            clip_id = "qwen3vl_8b_int8" if profile in ("12gb", "16gb+") else "qwen3vl_8b_w4a8"
            catalog_ids = ["qwen21_uc_int8", clip_id, "qwen21_vae_bf16"]
        elif pack_key == "llm":
            catalog_ids = ["huihui_qwen3vl_4b_ablit_q4", "qwen3vl_4b_mmproj_f16"]
        elif pack_key == "flux2_klein_nvfp4":
            catalog_ids = ["flux2_klein_4b_nvfp4", "qwen3_4b_fp8_mixed", "flux2_vae"]
            is_optional_comfy = True
        elif pack_key == "flux2_klein_fp8":
            catalog_ids = ["flux2_klein_4b_fp8", "qwen3_4b_fp8_mixed", "flux2_vae"]
            is_optional_comfy = True
        elif pack_key == "z_image_turbo":
            catalog_ids = ["z_image_turbo_int8", "qwen3_4b_fp8_mixed", "flux_ae_vae"]
            is_optional_comfy = True
        else:
            raise ValueError(f"Unknown model pack: {pack}")

        if require_engine:
            if (pack_key == "required" or is_optional_comfy) and not (is_comfy_engine_installed() or _COORD.is_env_target_active("comfy")):
                raise EngineNotInstalledError("Install ComfyUI engine first before downloading image generation models.")
            if pack_key == "llm" and not (is_llm_engine_installed() or _COORD.is_env_target_active("llm")):
                raise EngineNotInstalledError("Install llama.cpp first before downloading LLM Prompt Enhancer models.")

        _refresh_catalog_if_changed()
        active_map = get_active_model_map()
        to_enqueue: list[tuple[str, str, int]] = []
        skipped: list[dict[str, str]] = []

        with self._lock:
            active_slot_families: set[tuple[str, str]] = set()
            for rec in self._items.values():
                if rec.get("status") not in ("queued", "downloading", "pausing", "cancelling"):
                    continue
                r_slot = str(rec.get("slot") or "")
                r_cid = str(rec.get("catalog_id") or "")
                r_item = _CATALOG_BY_ID.get(r_cid) if r_cid else None
                r_fam = str((r_item or {}).get("family") or ("qwen3vl_enhancer" if r_slot.startswith("llm_") else "qwen21"))
                active_slot_families.add((r_slot, r_fam))

        for cid in catalog_ids:
            item = _CATALOG_BY_ID.get(cid)
            if not item:
                continue
            slot_id = item["slot"]
            slot_def = MODEL_SLOTS[slot_id]
            base_dir = _slot_base_dir(slot_id)
            if not base_dir or base_dir.startswith(("\\\\", "//")):
                raise ValueError(f"Configured base folder for '{slot_def['group']}' is invalid")

            dest_dir = os.path.join(base_dir, slot_def["primary_dir"])
            dest_path = os.path.join(dest_dir, item["filename"])
            part_path = dest_path + ".part"

            local_files, _ = scan_slot_files(slot_id)
            cand_names = {item["filename"].lower(), *(str(a).lower() for a in item.get("aliases", ()))}
            active_ok = _active_file_exists(slot_id, active_map.get(slot_id, ""), local_files)
            if active_ok and slot_id in ("clip", "vae") and _is_other_family_component(slot_id, active_map.get(slot_id, "")):
                active_ok = False
            matched_local = next(
                (
                    f
                    for f in local_files
                    if str(f.get("filename") or "").lower() in cand_names and int(f.get("size_bytes") or 0) > 0
                ),
                None,
            )
            disk_ok = os.path.isfile(dest_path) and os.path.getsize(dest_path) > 0

            if is_optional_comfy:
                # Never skip or activate based on another family's active slot.
                if matched_local is not None or disk_ok:
                    skipped.append({"catalog_id": cid, "slot": slot_id, "reason": "already_installed"})
                    continue
            elif active_ok or matched_local is not None or disk_ok:
                cfg_key = slot_def.get("config_key") or ""
                if not active_ok and cfg_key:
                    activate_name = str(matched_local["name"]) if matched_local is not None else item["filename"]
                    config.save_app_config({cfg_key: activate_name})
                    active_map[slot_id] = activate_name
                    skipped.append({"catalog_id": cid, "slot": slot_id, "reason": "activated_existing"})
                else:
                    skipped.append({"catalog_id": cid, "slot": slot_id, "reason": "already_installed"})
                continue
            if self.is_dest_active(dest_path):
                skipped.append({"catalog_id": cid, "slot": slot_id, "reason": "already_queued"})
                continue
            item_fam = str(item.get("family") or ("qwen3vl_enhancer" if slot_id.startswith("llm_") else "qwen21"))
            if not is_optional_comfy and (slot_id, item_fam) in active_slot_families:
                skipped.append({"catalog_id": cid, "slot": slot_id, "reason": "slot_busy"})
                continue

            part_bytes = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
            expected_total = int(float(item.get("size_gb") or 0) * (1024 ** 3))
            remaining = max(0, expected_total - part_bytes)
            to_enqueue.append((cid, dest_dir, remaining))

        # Upfront total disk space check across all missing files per target drive
        drive_needs: dict[str, tuple[str, int]] = {}
        for _cid, dest_dir, remaining in to_enqueue:
            anc = self._existing_ancestor(dest_dir)
            drive_key = os.path.splitdrive(anc)[0].lower() or anc
            prev_anc, prev_bytes = drive_needs.get(drive_key, (anc, 0))
            drive_needs[drive_key] = (prev_anc, prev_bytes + remaining)

        if pack_key == "required" and _COORD.is_env_target_active("comfy") and to_enqueue:
            anc = self._existing_ancestor(config.comfy_dir() or to_enqueue[0][1])
            drive_key = os.path.splitdrive(anc)[0].lower() or anc
            prev_anc, prev_bytes = drive_needs.get(drive_key, (anc, 0))
            drive_needs[drive_key] = (prev_anc, prev_bytes + 6 * (1024 ** 3))
        elif pack_key == "llm" and _COORD.is_env_target_active("llm") and to_enqueue:
            anc = self._existing_ancestor(config.llm_dir() or to_enqueue[0][1])
            drive_key = os.path.splitdrive(anc)[0].lower() or anc
            prev_anc, prev_bytes = drive_needs.get(drive_key, (anc, 0))
            drive_needs[drive_key] = (prev_anc, prev_bytes + 512 * (1024 ** 2))

        for anc, total_remaining in drive_needs.values():
            if total_remaining <= 0:
                continue
            free_bytes = shutil.disk_usage(anc).free
            if free_bytes < total_remaining + _MIN_FREE_BUFFER_BYTES:
                need_gb = round((total_remaining + _MIN_FREE_BUFFER_BYTES) / (1024 ** 3), 2)
                free_gb = round(free_bytes / (1024 ** 3), 2)
                raise ValueError(f"Insufficient disk space: {free_gb} GB free, need at least {need_gb} GB")

        downloads: list[dict[str, Any]] = []
        enqueue_activate = not is_optional_comfy
        for cid, _dest_dir, _remaining in to_enqueue:
            try:
                dl = self.enqueue(catalog_id=cid, activate=enqueue_activate, require_engine=require_engine)
                downloads.append(dl)
            except DownloadConflictError as exc:
                item = _CATALOG_BY_ID[cid]
                skipped.append({"catalog_id": cid, "slot": item["slot"], "reason": str(exc)})

        return {"ok": True, "pack": pack_key, "downloads": downloads, "skipped": skipped}

    def is_dest_active(self, path: str) -> bool:
        norm = os.path.normcase(os.path.abspath(path))
        with self._lock:
            for rec in self._items.values():
                if rec.get("status") in ("queued", "downloading", "pausing", "cancelling"):
                    dest = str(rec.get("dest_path") or "")
                    if dest and os.path.normcase(os.path.abspath(dest)) == norm:
                        return True
        return False

    @staticmethod
    def _cleanup_sam2_parts(
        dest_dir: str,
        sam2_files: list[tuple[str, int]] | None = None,
    ) -> None:
        if not dest_dir or not os.path.isdir(dest_dir):
            return
        for root, _dirs, files in os.walk(dest_dir):
            for fname in files:
                if fname.lower().endswith(".part"):
                    ModelDownloadManager._remove_part_file_safe(os.path.join(root, fname))
        if sam2_files:
            abs_dir = os.path.abspath(dest_dir)
            targets = [os.path.join(abs_dir, rel.replace("/", os.sep)) for rel, _sz in sam2_files]
            if not sam_wand._has_model_files(Path(abs_dir)):
                for fp in targets:
                    if os.path.commonpath([abs_dir, fp]) == abs_dir and os.path.isfile(fp):
                        ModelDownloadManager._remove_part_file_safe(fp)

    def _finalize_cancelled(self, dl_id: str, part_path: str, dest_dir: str = "") -> None:
        if part_path:
            self._remove_part_file_safe(part_path)
        sam2_dest = ""
        sam2_files: list[tuple[str, int]] = []
        cancelled: dict[str, Any] | None = None
        with self._lock:
            self._discard_ids.discard(dl_id)
            self._cancel_events.pop(dl_id, None)
            rec = self._items.pop(dl_id, None)
            if rec:
                if rec.get("sam2_files"):
                    sam2_files = list(rec.get("sam2_files") or [])
                    if rec.get("dest_dir"):
                        sam2_dest = str(rec["dest_dir"])
                cancelled = {
                    **rec,
                    "status": "cancelled",
                    "downloaded_bytes": 0,
                    "pct": 0.0,
                    "speed_mbps": 0.0,
                    "eta_s": None,
                    "detail": "",
                    "error": "",
                    "updated_at": time.time(),
                }
        if dest_dir:
            self._cleanup_sam2_parts(dest_dir, sam2_files)
        if sam2_dest and sam2_dest != dest_dir:
            self._cleanup_sam2_parts(sam2_dest, sam2_files)
        if cancelled is not None:
            self._emit(cancelled)

    def _finish_cancelled_or_paused(self, dl_id: str, part_path: str, cur_bytes: int, total_bytes: int) -> None:
        with self._lock:
            rec = self._items.get(dl_id)
            is_discard = dl_id in self._discard_ids or (rec is not None and rec.get("status") == "cancelling")
        if is_discard:
            self._finalize_cancelled(dl_id, part_path)
        else:
            self._mark_paused(dl_id, cur_bytes, total_bytes)

    def clear_finished(self) -> int:
        with self._lock:
            to_del = [
                k for k, r in self._items.items() if r["status"] in ("done", "error")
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
            active_procs = list(self._active_procs.values())
            worker = self._worker
        for resp in active_resps:
            _close_response_soft(resp)
        for proc in active_procs:
            _terminate_proc_soft(proc)
        self._wake_event.set()
        if worker and worker.is_alive():
            worker.join(timeout=timeout)

    def _worker_loop(self) -> None:
        _set_current_thread_below_normal()
        while not self._stop_event.is_set():
            has_runnable = False
            with self._lock:
                for cand in self._queue:
                    rec = self._items.get(cand)
                    ev = self._cancel_events.get(cand)
                    if rec and rec["status"] == "queued" and (not ev or not ev.is_set()):
                        has_runnable = True
                        break
            if not has_runnable:
                self._wake_event.wait(timeout=0.5)
                self._wake_event.clear()
                continue

            if not _COORD.try_begin_model_transfer():
                with self._lock:
                    for cand in self._queue:
                        rec = self._items.get(cand)
                        ev = self._cancel_events.get(cand)
                        if rec and rec["status"] == "queued" and (not ev or not ev.is_set()):
                            if rec.get("detail") != "Waiting for engine installation…":
                                rec["detail"] = "Waiting for engine installation…"
                                rec["updated_at"] = time.time()
                                self._emit(rec)
                            break
                self._wake_event.wait(timeout=0.4)
                self._wake_event.clear()
                continue

            dl_id: str | None = None
            try:
                with self._lock:
                    while self._queue:
                        cand = self._queue.popleft()
                        rec = self._items.get(cand)
                        ev = self._cancel_events.get(cand)
                        if rec and rec["status"] == "queued" and (not ev or not ev.is_set()):
                            dl_id = cand
                            break
                if not dl_id:
                    continue
                try:
                    self._download_item(dl_id)
                except Exception as exc:
                    _log_dl(f"Unexpected worker error for {dl_id}: {exc}")
                    with self._lock:
                        rec = self._items.get(dl_id)
                        if rec and rec.get("status") not in ("done", "cancelled", "paused"):
                            rec["status"] = "error"
                            rec["speed_mbps"] = 0.0
                            rec["eta_s"] = None
                            rec["detail"] = ""
                            rec["error"] = str(exc) or "Unexpected download error"
                            rec["updated_at"] = time.time()
                            self._emit(rec)
            finally:
                _COORD.end_model_transfer()

    def _probe_mirror_reachable(self, mirror_url: str) -> bool:
        """Return True if a mirror URL responds to a lightweight SSRF-checked HEAD probe."""
        try:
            self._probe_download_head(mirror_url)
            return True
        except ValueError as exc:
            if "Refusing " in str(exc):
                raise
            return False
        except urllib.error.URLError as exc:
            if "Refusing " in str(exc):
                raise
            return False
        except (urllib.error.HTTPError, TimeoutError, OSError):
            return False

    def _probe_download_head(self, url: str) -> tuple[int, str | None, str]:
        """Lightweight HEAD probe to fetch total size, X-Linked-Etag SHA256, and SSRF-checked final URL."""
        parsed0 = urlparse(url)
        _assert_resolved_host_public(
            parsed0.hostname or "",
            parsed0.port or 443,
            allow_localhost_for_tests=self._allow_localhost_for_tests,
        )
        req = urllib.request.Request(url, headers=_auth_headers_for_url(url), method="HEAD")
        redir_handler = _HFRedirectHandler(allow_localhost=self._allow_localhost_for_tests)
        opener = urllib.request.build_opener(redir_handler)
        try:
            with opener.open(req, timeout=8.0) as resp:
                raw_cl = str(resp.headers.get("Content-Length") or "").strip()
                c_len = int(raw_cl) if raw_cl.isdigit() else 0
                sha = redir_handler.linked_sha256 or _extract_expected_sha256(resp.headers)
                final_u = str(redir_handler.final_url or resp.geturl() or url)
                return (max(0, c_len), sha, final_u)
        except urllib.error.HTTPError as exc:
            code = exc.code
            final_u = str(redir_handler.final_url or getattr(exc, "url", "") or url)
            try:
                exc.close()
            except Exception:
                pass
            if code in (405, 501):
                return (0, redir_handler.linked_sha256, final_u)
            raise

    def _verify_part_sha(
        self,
        hasher: _PartHasher,
        total_bytes: int,
        cancel_ev: threading.Event,
        on_status: Callable[[int, int, str], None] | None,
    ) -> str | None:
        """Finish incremental SHA256 verification and emit progress status; returns None if aborted."""
        if on_status is not None:
            on_status(total_bytes, total_bytes, "Verifying integrity…")
        last_emit = time.monotonic()

        def _on_chunk(off: int) -> None:
            nonlocal last_emit
            if on_status is None:
                return
            now = time.monotonic()
            if (now - last_emit) < _EMIT_INTERVAL_S:
                return
            last_emit = now
            if total_bytes > 0:
                pct = min(100, int(off * 100 / total_bytes))
                msg = f"Verifying integrity… {pct}%"
            else:
                msg = "Verifying integrity…"
            on_status(total_bytes, total_bytes, msg)

        try:
            with _thread_background_io():
                ok = hasher.catch_up(None, cancel_ev, self._stop_event, _on_chunk)
        except OSError:
            return _hash_file_sha256(
                hasher.path,
                cancel_ev=cancel_ev,
                stop_ev=self._stop_event,
                on_progress=_on_chunk,
            )
        if not ok:
            return None
        return hasher.hexdigest()

    def _finalize_part_to_dest(self, part_path: str, dest_path: str) -> None:
        """Validate downloaded file format before atomically promoting .part to final destination."""
        try:
            validate_model_file_format(
                part_path,
                os.path.basename(dest_path),
                strict=not self._allow_localhost_for_tests,
            )
        except ValueError as exc:
            self._remove_part_file_safe(part_path)
            raise RuntimeError(f"Downloaded file failed format check: {exc}") from exc
        _replace_with_retry(part_path, dest_path)

    def _stream_http_to_part_curl(
        self,
        dl_id: str,
        curl_exe: str,
        url: str,
        dest_dir: str,
        dest_path: str,
        part_path: str,
        cancel_ev: threading.Event,
        *,
        expected_sha256: str | None = None,
        on_progress: Callable[[int, int, float], None] | None = None,
        on_retry: Callable[[int, int, str], None] | None = None,
    ) -> tuple[str, int, int] | None:
        """Native Windows curl.exe (libcurl + Schannel) resumable download; returns None to fallback to urllib."""
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        cur_bytes = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
        hasher = _PartHasher(part_path)
        total_bytes = 0
        expected_sha256 = (expected_sha256 or "").strip().lower() or None
        effective_url = url
        probe_done = False
        cdn_refreshes = 0
        curl_redirects = 0
        is_wifi = _is_wifi_default_route()
        with self._lock:
            cur_drop_step = self._session_drop_step_locked()
        _log_dl(
            f"Start {os.path.basename(dest_path)} via curl.exe "
            f"(offset={cur_bytes}, wifi={is_wifi}, mode_cfg={config.download_speed_limit_mbps()} MB/s, drop_step={cur_drop_step})"
        )

        consec_failures = 0
        error_attempts = 0
        bytes_transferred_any = 0

        while error_attempts < _CURL_MAX_ERROR_ATTEMPTS:
            if cancel_ev.is_set() or self._stop_event.is_set():
                return ("aborted", cur_bytes, total_bytes)

            offset = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
            cur_bytes = offset
            start_offset = offset
            proc: subprocess.Popen[Any] | None = None
            header_tmp_path = ""

            try:
                if not probe_done:
                    try:
                        probe_res = self._probe_download_head(url)
                        if len(probe_res) >= 3:
                            probed_total, probed_sha, final_u = probe_res
                        else:
                            probed_total, probed_sha = probe_res
                            final_u = url
                        if probed_total > 0:
                            total_bytes = probed_total
                        if probed_sha and not expected_sha256:
                            expected_sha256 = probed_sha
                        if final_u:
                            effective_url = final_u
                    except urllib.error.HTTPError as exc:
                        if exc.code in (401, 403, 404):
                            raise
                        _log_dl(
                            f"HEAD probe skipped for {os.path.basename(dest_path)} (HTTP {exc.code}) — continuing with curl.exe"
                        )
                    except Exception as exc:
                        if "Refusing non-HTTPS redirect" in str(exc) or "Refusing " in str(exc):
                            raise
                        _log_dl(
                            f"HEAD probe skipped for {os.path.basename(dest_path)} "
                            f"({type(exc).__name__}: {exc}) — continuing with curl.exe"
                        )
                    probe_done = True

                if total_bytes > 0 and offset == total_bytes and os.path.isfile(part_path):
                    if expected_sha256:
                        actual_sha = self._verify_part_sha(hasher, total_bytes or cur_bytes, cancel_ev, on_retry)
                        if actual_sha is None:
                            return ("aborted", cur_bytes, total_bytes)
                        if actual_sha != expected_sha256:
                            self._remove_part_file_safe(part_path)
                            hasher.reset()
                            raise RuntimeError(
                                "Integrity check failed (SHA256 mismatch) — corrupted partial file removed. Please retry."
                            )
                    if cancel_ev.is_set() or self._stop_event.is_set():
                        return ("aborted", cur_bytes, total_bytes)
                    self._finalize_part_to_dest(part_path, dest_path)
                    _log_dl(f"Done {os.path.basename(dest_path)} ({total_bytes} bytes)")
                    return ("ok", total_bytes, total_bytes)

                if total_bytes > 0 and offset > total_bytes:
                    self._remove_part_file_safe(part_path)
                    hasher.reset()
                    offset = 0
                    cur_bytes = 0
                    start_offset = 0

                if total_bytes > 0:
                    remaining = max(0, total_bytes - offset)
                    free_bytes = shutil.disk_usage(dest_dir).free
                    if free_bytes < remaining + _MIN_FREE_BUFFER_BYTES:
                        need_gb = round((remaining + _MIN_FREE_BUFFER_BYTES) / (1024 ** 3), 2)
                        free_gb = round(free_bytes / (1024 ** 3), 2)
                        raise RuntimeError(f"Insufficient disk space: {free_gb} GB free, need at least {need_gb} GB")

                fd, header_tmp_path = tempfile.mkstemp(prefix="fs_curl_hdr_", suffix=".txt")
                os.close(fd)

                eff_parsed = urlparse(effective_url)
                _assert_resolved_host_public(
                    eff_parsed.hostname or "",
                    eff_parsed.port or 443,
                    allow_localhost_for_tests=self._allow_localhost_for_tests,
                )
                cfg_limit = config.download_speed_limit_mbps()
                active_limit_mbps = _compute_curl_limit_mbps(cfg_limit, is_wifi, cur_drop_step)
                cmd, stdin_cfg = _build_curl_invocation(
                    curl_exe,
                    effective_url,
                    part_path,
                    header_tmp_path,
                    offset=offset,
                    limit_mbps=active_limit_mbps,
                    auth_headers=_auth_headers_for_url(effective_url),
                )
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
                    subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000
                )
                try:
                    proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        env=config.sanitized_subprocess_env(),
                        creationflags=creationflags,
                    )
                except OSError as exc:
                    if bytes_transferred_any == 0:
                        _log_dl(f"curl.exe launch failed ({exc}) — falling back to Python urllib")
                        return None
                    raise

                _set_process_low_io_priority(proc)

                with self._lock:
                    self._active_procs[dl_id] = proc

                if proc.stdin is not None:
                    try:
                        proc.stdin.write(stdin_cfg.encode("utf-8"))
                        proc.stdin.flush()
                    except OSError:
                        pass
                    finally:
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass

                if on_progress:
                    on_progress(cur_bytes, total_bytes, 0.0)

                started_at = time.monotonic()
                prev_loop_t = started_at
                last_emit_at = started_at
                last_cpu_sample_at = started_at
                stable_since = started_at
                high_cpu_since: float | None = None
                last_pressure_cut_at = 0.0
                last_emit_bytes = cur_bytes
                ewma_bps = 0.0
                speed_changed = False
                pending_limit: float | None = None
                pending_limit_since = 0.0
                disk_checked_for_total = total_bytes > 0
                _read_system_cpu_percent()

                while proc.poll() is None:
                    if cancel_ev.is_set() or self._stop_event.is_set():
                        _terminate_proc_soft(proc)
                        return ("aborted", cur_bytes, total_bytes)

                    now_loop = time.monotonic()
                    loop_dt = now_loop - prev_loop_t
                    prev_loop_t = now_loop

                    new_cfg = config.download_speed_limit_mbps()
                    want_limit = _compute_curl_limit_mbps(new_cfg, is_wifi, cur_drop_step)
                    if abs(want_limit - active_limit_mbps) > 1e-6:
                        if pending_limit is None or abs(want_limit - pending_limit) > 1e-6:
                            pending_limit = want_limit
                            pending_limit_since = now_loop
                        elif (now_loop - pending_limit_since) >= _CURL_LIMIT_DEBOUNCE_S:
                            _log_dl(
                                f"{os.path.basename(dest_path)}: limit {active_limit_mbps:.0f} -> {want_limit:.0f} MB/s (restarting curl)"
                            )
                            _terminate_proc_soft(proc)
                            speed_changed = True
                            break
                    else:
                        pending_limit = None

                    if new_cfg == 0:
                        steps = _CURL_WIFI_AUTO_STEPS_MBPS if is_wifi else _CURL_ETH_AUTO_STEPS_MBPS
                        if cur_drop_step < len(steps) - 1 and (now_loop - last_pressure_cut_at) >= 15.0:
                            cut_reason = ""
                            if 2.0 <= loop_dt <= 30.0:
                                cut_reason = f"System stall ({loop_dt:.1f}s)"
                            elif (now_loop - last_cpu_sample_at) >= _CURL_CPU_SAMPLE_S:
                                last_cpu_sample_at = now_loop
                                cpu_pct = _read_system_cpu_percent()
                                if cpu_pct is not None and cpu_pct >= _CURL_HIGH_CPU_PCT:
                                    if high_cpu_since is None:
                                        high_cpu_since = now_loop
                                    elif (now_loop - high_cpu_since) >= _CURL_HIGH_CPU_HOLD_S:
                                        cut_reason = f"High CPU ({cpu_pct:.0f}%)"
                                else:
                                    high_cpu_since = None
                            if cut_reason:
                                cur_drop_step += 1  # local pressure cut: this download only, NOT persisted to session
                                last_pressure_cut_at = now_loop
                                high_cpu_since = None
                                next_cap = _compute_curl_limit_mbps(0, is_wifi, cur_drop_step)
                                _log_dl(
                                    f"{os.path.basename(dest_path)}: {cut_reason} — stepping down auto-cap to {next_cap:.0f} MB/s (this download only)"
                                )
                                _terminate_proc_soft(proc)
                                speed_changed = True
                                break
                        if high_cpu_since is not None:
                            stable_since = now_loop
                        if (
                            cur_drop_step > 0
                            and cur_bytes > start_offset
                            and (now_loop - stable_since) >= _CURL_RECOVER_STABLE_S
                        ):
                            cur_drop_step -= 1
                            with self._lock:
                                self._lower_session_drop_locked(cur_drop_step)
                            next_cap = _compute_curl_limit_mbps(0, is_wifi, cur_drop_step)
                            _log_dl(
                                f"{os.path.basename(dest_path)}: stable for {now_loop - stable_since:.0f}s — stepping auto-cap up to {next_cap:.0f} MB/s"
                                if next_cap > 0
                                else f"{os.path.basename(dest_path)}: stable for {now_loop - stable_since:.0f}s — removing auto-cap"
                            )
                            _terminate_proc_soft(proc)
                            speed_changed = True
                            break

                    if os.path.isfile(part_path):
                        try:
                            sz = os.path.getsize(part_path)
                            if sz > cur_bytes:
                                bytes_transferred_any += sz - cur_bytes
                                cur_bytes = sz
                        except OSError:
                            pass

                    t_h0 = time.monotonic()
                    try:
                        hasher.catch_up(_HASH_TICK_MAX_BYTES, cancel_ev, self._stop_event)
                    except OSError:
                        pass  # sharing violation etc. — final verification will retry/fallback
                    prev_loop_t += time.monotonic() - t_h0  # exclude hashing time from "System stall" detection

                    if (total_bytes <= 0 or not expected_sha256) and header_tmp_path:
                        hdr_total, hdr_sha = _parse_curl_dump_headers(header_tmp_path, offset=start_offset)
                        if total_bytes <= 0 and hdr_total > 0:
                            total_bytes = hdr_total
                        if not expected_sha256 and hdr_sha:
                            expected_sha256 = hdr_sha

                    if total_bytes > 0 and not disk_checked_for_total:
                        disk_checked_for_total = True
                        remaining = max(0, total_bytes - cur_bytes)
                        free_bytes = shutil.disk_usage(dest_dir).free
                        if free_bytes < remaining + _MIN_FREE_BUFFER_BYTES:
                            need_gb = round((remaining + _MIN_FREE_BUFFER_BYTES) / (1024 ** 3), 2)
                            free_gb = round(free_bytes / (1024 ** 3), 2)
                            _terminate_proc_soft(proc)
                            raise RuntimeError(f"Insufficient disk space: {free_gb} GB free, need at least {need_gb} GB")

                    now = time.monotonic()
                    if (now - last_emit_at) >= _EMIT_INTERVAL_S:
                        dt = max(0.05, now - last_emit_at)
                        inst_bps = max(0.0, (cur_bytes - last_emit_bytes) / dt)
                        ewma_bps = inst_bps if ewma_bps <= 0.0 else (0.35 * inst_bps + 0.65 * ewma_bps)
                        if on_progress:
                            on_progress(cur_bytes, total_bytes, ewma_bps)
                        last_emit_at = now
                        last_emit_bytes = cur_bytes

                    if cancel_ev.wait(0.2) or self._stop_event.is_set():
                        _terminate_proc_soft(proc)
                        return ("aborted", cur_bytes, total_bytes)

                rc = proc.returncode
                stderr_raw = b""
                if proc.stderr is not None:
                    try:
                        stderr_raw = proc.stderr.read() or b""
                    except OSError:
                        pass
                stderr_clean = stderr_raw.decode("utf-8", errors="replace").strip()

                with self._lock:
                    self._active_procs.pop(dl_id, None)

                hdr_total, hdr_sha = _parse_curl_dump_headers(header_tmp_path, offset=start_offset)
                if total_bytes <= 0 and hdr_total > 0:
                    total_bytes = hdr_total
                if not expected_sha256 and hdr_sha:
                    expected_sha256 = hdr_sha

                if os.path.isfile(part_path):
                    try:
                        cur_bytes = os.path.getsize(part_path)
                    except OSError:
                        pass

                if speed_changed:
                    continue

                if cancel_ev.is_set() or self._stop_event.is_set():
                    return ("aborted", cur_bytes, total_bytes)

                last_status, last_loc = _parse_curl_status_and_location(header_tmp_path)
                if 300 <= last_status < 400 and last_loc:
                    _truncate_part_to_offset(part_path, start_offset)
                    if hasher.offset > start_offset:
                        hasher.reset()
                    cur_bytes = start_offset
                    curl_redirects += 1
                    if curl_redirects > 10:
                        raise urllib.error.URLError("Too many redirects")
                    next_url = urljoin(effective_url, last_loc)
                    parsed_next = urlparse(next_url)
                    scheme = (parsed_next.scheme or "").lower()
                    host = (parsed_next.hostname or "").lower()
                    is_allowed_local = (
                        self._allow_localhost_for_tests
                        and scheme == "http"
                        and host in ("127.0.0.1", "localhost")
                    )
                    if scheme != "https" and not is_allowed_local:
                        raise urllib.error.URLError(f"Refusing non-HTTPS redirect to {scheme}://{host}")
                    _assert_resolved_host_public(
                        host,
                        parsed_next.port or 443,
                        allow_localhost_for_tests=self._allow_localhost_for_tests,
                    )
                    effective_url = next_url
                    continue
                curl_redirects = 0

                if rc == 0:
                    if cur_bytes <= 0:
                        raise OSError("Download returned 0 bytes")
                    if total_bytes > 0 and cur_bytes < total_bytes:
                        raise OSError(f"Download interrupted early ({cur_bytes} / {total_bytes} bytes)")
                    if expected_sha256:
                        actual_sha = self._verify_part_sha(hasher, total_bytes or cur_bytes, cancel_ev, on_retry)
                        if actual_sha is None:
                            return ("aborted", cur_bytes, total_bytes)
                        if actual_sha != expected_sha256:
                            self._remove_part_file_safe(part_path)
                            hasher.reset()
                            raise RuntimeError(
                                "Integrity check failed (SHA256 mismatch) — corrupted partial file removed. Please retry."
                            )
                    if cancel_ev.is_set() or self._stop_event.is_set():
                        return ("aborted", cur_bytes, total_bytes)
                    self._finalize_part_to_dest(part_path, dest_path)
                    final_total = total_bytes if total_bytes > 0 else cur_bytes
                    _log_dl(f"Done {os.path.basename(dest_path)} ({final_total} bytes)")
                    return ("ok", final_total, final_total)

                http_code = _parse_curl_http_error_code(stderr_clean) if rc == 22 else None
                if rc == 33 or (rc == 22 and http_code == 416):
                    if start_offset > 0 and total_bytes > 0 and start_offset == total_bytes and os.path.isfile(part_path):
                        if expected_sha256:
                            actual_sha = self._verify_part_sha(hasher, total_bytes or cur_bytes, cancel_ev, on_retry)
                            if actual_sha is None:
                                return ("aborted", cur_bytes, total_bytes)
                            if actual_sha != expected_sha256:
                                self._remove_part_file_safe(part_path)
                                hasher.reset()
                                raise RuntimeError(
                                    "Integrity check failed (SHA256 mismatch) — corrupted partial file removed. Please retry."
                                )
                        self._finalize_part_to_dest(part_path, dest_path)
                        _log_dl(f"Done {os.path.basename(dest_path)} ({total_bytes} bytes)")
                        return ("ok", total_bytes, total_bytes)
                    self._remove_part_file_safe(part_path)
                    hasher.reset()
                    cur_bytes = 0
                    if consec_failures < len(_RETRY_DELAYS_S):
                        consec_failures += 1
                        error_attempts += 1
                        continue
                    raise RuntimeError("Server rejected resume range — please retry download")

                if rc == 22 and http_code in (401, 403, 404):
                    if http_code in (401, 403) and effective_url != url and cdn_refreshes < 2:
                        cdn_refreshes += 1
                        probe_done = False
                        effective_url = url
                        _log_dl(
                            f"Refreshing expired CDN URL after HTTP {http_code} for {os.path.basename(dest_path)} "
                            f"({cdn_refreshes}/2)"
                        )
                        continue
                    raise urllib.error.HTTPError(url, http_code, f"HTTP {http_code}", {}, None)  # type: ignore[arg-type]

                if rc == 23:
                    raise RuntimeError("Disk write error while downloading model (check free space and permissions)")

                is_retryable_curl = rc in _CURL_RETRYABLE_CODES or (rc == 22 and http_code in _RETRYABLE_HTTP_CODES)
                if not is_retryable_curl:
                    raise RuntimeError(f"Download failed (curl exit {rc}): {stderr_clean or 'unknown error'}")

                bytes_this_attempt = max(0, cur_bytes - start_offset)
                if bytes_this_attempt >= 5 * 1024 * 1024:
                    consec_failures = 0

                if consec_failures >= len(_RETRY_DELAYS_S):
                    if rc == 6:
                        raise OSError(11001, "getaddrinfo failed")
                    raise OSError(f"Network error (curl exit {rc}): {stderr_clean or 'connection dropped'}")

                delay = _RETRY_DELAYS_S[consec_failures]
                consec_failures += 1
                error_attempts += 1

                if bytes_this_attempt >= 1024 * 1024 and rc not in (6, 7):
                    steps = _CURL_WIFI_AUTO_STEPS_MBPS if is_wifi else _CURL_ETH_AUTO_STEPS_MBPS
                    cur_drop_step = min(len(steps) - 1, cur_drop_step + 1)
                    with self._lock:
                        self._bump_session_drop_locked(cur_drop_step)

                drop_cap = _compute_curl_limit_mbps(0, is_wifi, cur_drop_step)
                _log_dl(
                    f"Retry {consec_failures}/{len(_RETRY_DELAYS_S)} {os.path.basename(dest_path)} "
                    f"at {cur_bytes} B in {int(round(delay))}s (curl rc={rc}, drop_cap={drop_cap:.0f} MB/s): {stderr_clean}"
                )
                cap_note = (
                    f" · auto-cap {int(drop_cap)} MB/s"
                    if (config.download_speed_limit_mbps() == 0 and drop_cap > 0)
                    else ""
                )
                prefix = "Waiting for network / DNS" if rc in (6, 7) else "Network dropped"
                if on_retry:
                    on_retry(
                        cur_bytes,
                        total_bytes,
                        f"{prefix} — retrying ({consec_failures}/{len(_RETRY_DELAYS_S)}) in {int(round(delay))}s{cap_note}…",
                    )
                if _wait_cancelable(cancel_ev, self._stop_event, delay):
                    return ("aborted", cur_bytes, total_bytes)
            except Exception as exc:
                if cancel_ev.is_set() or self._stop_event.is_set():
                    return ("aborted", cur_bytes, total_bytes)
                if _is_retryable_download_error(exc) and consec_failures < len(_RETRY_DELAYS_S):
                    delay = _RETRY_DELAYS_S[consec_failures]
                    consec_failures += 1
                    error_attempts += 1
                    drop_cap = _compute_curl_limit_mbps(0, is_wifi, cur_drop_step)
                    _log_dl(
                        f"Retry {consec_failures}/{len(_RETRY_DELAYS_S)} {os.path.basename(dest_path)} "
                        f"at {cur_bytes} B in {int(round(delay))}s (drop_cap={drop_cap:.0f} MB/s): "
                        f"{type(exc).__name__} errno={getattr(exc, 'errno', None)} {exc}"
                    )
                    prefix = "Waiting for network / DNS" if _is_dns_or_offline_error(exc) else "Network dropped"
                    if on_retry:
                        on_retry(
                            cur_bytes,
                            total_bytes,
                            f"{prefix} — retrying ({consec_failures}/{len(_RETRY_DELAYS_S)}) in {int(round(delay))}s…",
                        )
                    if _wait_cancelable(cancel_ev, self._stop_event, delay):
                        return ("aborted", cur_bytes, total_bytes)
                    continue
                _log_dl(f"Failed {os.path.basename(dest_path)} at {cur_bytes} B: {type(exc).__name__}: {exc}")
                raise
            finally:
                with self._lock:
                    self._active_procs.pop(dl_id, None)
                if proc is not None:
                    _terminate_proc_soft(proc)
                    if proc.stderr is not None:
                        try:
                            proc.stderr.close()
                        except OSError:
                            pass
                if header_tmp_path and os.path.isfile(header_tmp_path):
                    try:
                        os.remove(header_tmp_path)
                    except OSError:
                        pass

        raise RuntimeError("Download failed after retries")

    def _resolve_chunked_meta(
        self, url: str, *, raise_auth_errors: bool = False
    ) -> tuple[str, int, str | None] | None:
        """Probe final CDN URL, total size, Accept-Ranges, and SHA256 using httpx HTTP/1.1."""
        if httpx is None:
            return None
        cur_url = url
        expected_sha: str | None = None
        try:
            with httpx.Client(http2=False, follow_redirects=False, timeout=httpx.Timeout(10.0)) as client:
                for _ in range(11):
                    p0 = urlparse(cur_url)
                    _assert_resolved_host_public(
                        p0.hostname or "",
                        p0.port or 443,
                        allow_localhost_for_tests=self._allow_localhost_for_tests,
                    )
                    resp = client.head(cur_url, headers=_auth_headers_for_url(cur_url))
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("location")
                        if not loc:
                            return None
                        if expected_sha is None:
                            expected_sha = _extract_expected_sha256(resp.headers)
                        next_url = urljoin(cur_url, loc)
                        parsed = urlparse(next_url)
                        scheme = (parsed.scheme or "").lower()
                        host = (parsed.hostname or "").lower()
                        is_allowed_local = (
                            self._allow_localhost_for_tests
                            and scheme == "http"
                            and host in ("127.0.0.1", "localhost")
                        )
                        if scheme != "https" and not is_allowed_local:
                            raise urllib.error.URLError(f"Refusing non-HTTPS redirect to {scheme}://{host}")
                        _assert_resolved_host_public(
                            host,
                            parsed.port or 443,
                            allow_localhost_for_tests=self._allow_localhost_for_tests,
                        )
                        cur_url = next_url
                        continue
                    if resp.status_code in (401, 403) and raise_auth_errors:
                        raise urllib.error.HTTPError(
                            url, resp.status_code, f"HTTP {resp.status_code}", {}, None  # type: ignore[arg-type]
                        )
                    if resp.status_code != 200:
                        return None
                    c_len_hdr = resp.headers.get("content-length") or "0"
                    total_bytes = int(c_len_hdr) if c_len_hdr.isdigit() else 0
                    accept_ranges = (resp.headers.get("accept-ranges") or "").lower()
                    expected_sha = expected_sha or _extract_expected_sha256(resp.headers)
                    if total_bytes < _CHUNKED_MIN_BYTES or "bytes" not in accept_ranges:
                        return None
                    return (str(resp.url), total_bytes, expected_sha)
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError) and raise_auth_errors:
                raise
            if "Refusing non-HTTPS redirect" in str(exc) or "Refusing " in str(exc):
                raise
            _log_dl(f"Chunked probe skipped ({type(exc).__name__}: {exc})")
            return None
        return None

    def _stream_http_to_part_chunked(
        self,
        dl_id: str,
        url: str,
        dest_dir: str,
        dest_path: str,
        part_path: str,
        cancel_ev: threading.Event,
        *,
        expected_sha256: str | None = None,
        on_progress: Callable[[int, int, float], None] | None = None,
        on_retry: Callable[[int, int, str], None] | None = None,
    ) -> tuple[str, int, int] | None:
        """Parallel HTTP/1.1 Range chunked downloader (Steam-style): sequential writes + in-RAM SHA256."""
        if cancel_ev.is_set() or self._stop_event.is_set():
            cur_b = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
            return ("aborted", cur_b, 0)
        meta = self._resolve_chunked_meta(url)
        if meta is None:
            return None
        final_url, total_bytes, probed_sha256 = meta
        expected_sha256 = (expected_sha256 or "").strip().lower() or probed_sha256

        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        offset = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
        if cancel_ev.is_set() or self._stop_event.is_set():
            return ("aborted", offset, total_bytes)

        if offset == total_bytes and os.path.isfile(part_path):
            if expected_sha256:
                actual_sha = self._verify_part_sha(_PartHasher(part_path), total_bytes, cancel_ev, on_retry)
                if actual_sha is None:
                    return ("aborted", offset, total_bytes)
                if actual_sha != expected_sha256:
                    self._remove_part_file_safe(part_path)
                    raise RuntimeError(
                        "Integrity check failed (SHA256 mismatch) — corrupted partial file removed. Please retry."
                    )
            if cancel_ev.is_set() or self._stop_event.is_set():
                return ("aborted", offset, total_bytes)
            self._finalize_part_to_dest(part_path, dest_path)
            _log_dl(f"Done {os.path.basename(dest_path)} ({total_bytes} bytes)")
            return ("ok", total_bytes, total_bytes)

        if offset > total_bytes:
            self._remove_part_file_safe(part_path)
            offset = 0

        remaining = max(0, total_bytes - offset)
        free_bytes = shutil.disk_usage(dest_dir).free
        if free_bytes < remaining + _MIN_FREE_BUFFER_BYTES:
            need_gb = round((remaining + _MIN_FREE_BUFFER_BYTES) / (1024 ** 3), 2)
            free_gb = round(free_bytes / (1024 ** 3), 2)
            raise RuntimeError(f"Insufficient disk space: {free_gb} GB free, need at least {need_gb} GB")

        chunks: list[tuple[int, int]] = []
        pos = offset
        while pos < total_bytes:
            end = min(total_bytes - 1, pos + _CHUNKED_CHUNK_BYTES - 1)
            chunks.append((pos, end))
            pos = end + 1
        num_chunks = len(chunks)
        if num_chunks <= 0:
            return None

        is_wifi = _is_wifi_default_route()
        with self._lock:
            cur_drop_step = self._session_drop_step_locked()
        n_workers = min(_CHUNKED_WIFI_WORKERS if is_wifi else _CHUNKED_WORKERS, num_chunks)
        gw_ip = _get_default_gateway_ipv4() if is_wifi else None
        base_rtt = _ping_ipv4_rtt_ms(gw_ip) if gw_ip is not None else None

        ram_hash = hashlib.sha256() if (expected_sha256 and offset == 0) else None
        state_lock = threading.Lock()
        state_cond = threading.Condition(state_lock)
        wifi_step_idx = max(0, _CHUNKED_WIFI_START_IDX - cur_drop_step)
        wifi_max_idx = wifi_step_idx if cur_drop_step > 0 else (len(_CHUNKED_WIFI_STEPS_MBPS) - 1)
        eth_drop_step = cur_drop_step
        last_drop_bump_at = 0.0
        healthy_since: float | None = None

        def _effective_limit_mbps() -> float:
            cfg_limit = config.download_speed_limit_mbps()
            if cfg_limit > 0:
                return float(cfg_limit)
            with state_lock:
                if is_wifi:
                    return _CHUNKED_WIFI_STEPS_MBPS[wifi_step_idx]
                idx_e = max(0, min(len(_CHUNKED_ETH_BACKOFF_STEPS_MBPS) - 1, eth_drop_step))
                return _CHUNKED_ETH_BACKOFF_STEPS_MBPS[idx_e]

        def _on_network_drop(reason: str) -> None:
            nonlocal wifi_step_idx, wifi_max_idx, eth_drop_step, last_drop_bump_at, healthy_since
            if config.download_speed_limit_mbps() > 0:
                return
            now_d = time.monotonic()
            new_cap: float | None = None
            new_sess_step: int | None = None
            with state_lock:
                if last_drop_bump_at > 0.0 and (now_d - last_drop_bump_at) < _CHUNKED_DROP_COOLDOWN_S:
                    return
                last_drop_bump_at = now_d
                healthy_since = None
                if is_wifi:
                    prev_idx = wifi_step_idx
                    wifi_step_idx = max(0, wifi_step_idx - 1)
                    wifi_max_idx = min(wifi_max_idx, wifi_step_idx)
                    new_cap = _CHUNKED_WIFI_STEPS_MBPS[wifi_step_idx]
                    new_sess_step = max(1, _CHUNKED_WIFI_START_IDX - wifi_step_idx)
                    if wifi_step_idx == prev_idx and cur_drop_step >= new_sess_step:
                        new_cap = None
                else:
                    eth_drop_step = min(len(_CHUNKED_ETH_BACKOFF_STEPS_MBPS) - 1, eth_drop_step + 1)
                    new_cap = _CHUNKED_ETH_BACKOFF_STEPS_MBPS[eth_drop_step]
                    new_sess_step = eth_drop_step
            if new_sess_step is not None:
                with self._lock:
                    self._bump_session_drop_locked(new_sess_step)
            if new_cap is not None:
                _log_dl(
                    f"{os.path.basename(dest_path)}: {reason} — stepping auto-cap down to {new_cap:.0f} MB/s"
                )

        init_cap = _effective_limit_mbps()
        rtt_txt = f"{base_rtt:.0f}ms" if base_rtt is not None else "n/a"
        _log_dl(
            f"Start {os.path.basename(dest_path)} via httpx-chunked "
            f"({n_workers}x{_CHUNKED_CHUNK_BYTES // (1024 * 1024)}MB, wifi={is_wifi}, cap={init_cap:.0f} MB/s, "
            f"gw_rtt={rtt_txt}, offset={offset}, total={total_bytes}, mode_cfg={config.download_speed_limit_mbps()} MB/s)"
        )

        next_assign_idx = 0
        next_write_idx = 0
        completed_buf: dict[int, bytes] = {}
        retry_queue: deque[int] = deque()
        chunk_retries: dict[int, int] = {}
        auth_retries: dict[int, int] = {}
        bytes_in_flight = 0
        written_bytes = offset
        fatal_error: list[BaseException | None] = [None]
        abort_ev = threading.Event()
        url_lock = threading.Lock()
        url_state: dict[str, Any] = {"url": final_url, "gen": 0}
        bucket = _TokenBucket()
        bucket_lock = threading.Lock()
        active_clients: list[Any] = []
        clients_lock = threading.Lock()

        def _is_aborted() -> bool:
            return abort_ev.is_set() or cancel_ev.is_set() or self._stop_event.is_set()

        def _wait_slice(delay_s: float) -> bool:
            deadline = time.monotonic() + max(0.0, delay_s)
            while True:
                if _is_aborted():
                    return True
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    return False
                abort_ev.wait(min(0.2, rem))

        def _close_all_clients() -> None:
            with clients_lock:
                clients = list(active_clients)
            for c in clients:
                try:
                    c.close()
                except Exception:
                    pass

        def _refresh_cdn_url(seen_gen: int) -> tuple[str, int] | None:
            with url_lock:
                if int(url_state["gen"]) > seen_gen:
                    return (str(url_state["url"]), int(url_state["gen"]))
                refreshed = self._resolve_chunked_meta(url, raise_auth_errors=True)
                if refreshed is None:
                    return None
                url_state["url"] = refreshed[0]
                url_state["gen"] = int(url_state["gen"]) + 1
                return (str(url_state["url"]), int(url_state["gen"]))

        def _worker() -> None:
            nonlocal next_assign_idx, bytes_in_flight
            client = httpx.Client(
                http2=False,
                follow_redirects=False,
                timeout=httpx.Timeout(
                    connect=_CHUNKED_CONNECT_TIMEOUT_S,
                    read=_CHUNKED_READ_TIMEOUT_S,
                    write=15.0,
                    pool=15.0,
                ),
            )
            with clients_lock:
                active_clients.append(client)
            try:
                while not _is_aborted():
                    idx: int | None = None
                    with state_cond:
                        if _is_aborted() or fatal_error[0] is not None:
                            break
                        if retry_queue:
                            idx = retry_queue.popleft()
                        elif (
                            next_assign_idx < num_chunks
                            and (next_assign_idx - next_write_idx) < _CHUNKED_MAX_PENDING_CHUNKS
                        ):
                            idx = next_assign_idx
                            next_assign_idx += 1
                        elif next_write_idx >= num_chunks:
                            break
                        else:
                            state_cond.wait(timeout=0.2)
                            continue

                    c_start, c_end = chunks[idx]
                    expected_len = c_end - c_start + 1
                    added_in_flight = 0
                    requeued_auth = False
                    try:
                        with url_lock:
                            target_url = str(url_state["url"])
                            url_gen = int(url_state["gen"])
                        buf = bytearray()
                        req_url = target_url
                        chunk_done = False
                        for _redir in range(6):
                            headers = _hf_auth_headers(req_url)
                            headers["Range"] = f"bytes={c_start}-{c_end}"
                            follow_next = False
                            with client.stream("GET", req_url, headers=headers) as resp:
                                if resp.status_code in (301, 302, 303, 307, 308):
                                    loc = resp.headers.get("location")
                                    if not loc:
                                        raise OSError(f"HTTP {resp.status_code} redirect missing Location header")
                                    next_url = urljoin(req_url, loc)
                                    parsed = urlparse(next_url)
                                    scheme = (parsed.scheme or "").lower()
                                    host = (parsed.hostname or "").lower()
                                    is_allowed_local = (
                                        self._allow_localhost_for_tests
                                        and scheme == "http"
                                        and host in ("127.0.0.1", "localhost")
                                    )
                                    if scheme != "https" and not is_allowed_local:
                                        raise urllib.error.URLError(
                                            f"Refusing non-HTTPS redirect to {scheme}://{host}"
                                        )
                                    _assert_resolved_host_public(
                                        host,
                                        parsed.port or 443,
                                        allow_localhost_for_tests=self._allow_localhost_for_tests,
                                    )
                                    req_url = next_url
                                    follow_next = True
                                elif resp.status_code in (401, 403):
                                    with state_lock:
                                        a_cnt = auth_retries.get(idx, 0)
                                        can_auth_retry = a_cnt < 2
                                    if can_auth_retry:
                                        refreshed = _refresh_cdn_url(url_gen)
                                        if refreshed is not None:
                                            requeued_auth = True
                                            with state_cond:
                                                auth_retries[idx] = auth_retries.get(idx, 0) + 1
                                                retry_queue.appendleft(idx)
                                                state_cond.notify_all()
                                            break
                                        raise OSError(
                                            f"Transient CDN refresh failure after HTTP {resp.status_code}"
                                        )
                                    raise urllib.error.HTTPError(
                                        url, resp.status_code, f"HTTP {resp.status_code}", {}, None  # type: ignore[arg-type]
                                    )
                                elif resp.status_code == 404:
                                    raise urllib.error.HTTPError(
                                        url, 404, "HTTP 404", {}, None  # type: ignore[arg-type]
                                    )
                                elif resp.status_code != 206:
                                    raise OSError(f"Unexpected HTTP {resp.status_code} for range {c_start}-{c_end}")
                                else:
                                    speed_win_t = time.monotonic()
                                    speed_win_bytes = 0
                                    low_speed_since: float | None = None
                                    for piece in resp.iter_bytes():
                                        if _is_aborted():
                                            break
                                        if not piece:
                                            continue
                                        buf.extend(piece)
                                        n_piece = len(piece)
                                        with state_lock:
                                            bytes_in_flight += n_piece
                                        added_in_flight += n_piece
                                        speed_win_bytes += n_piece
                                        now_chk = time.monotonic()
                                        win_dt = now_chk - speed_win_t
                                        if win_dt >= _CHUNKED_LOW_SPEED_WINDOW_S:
                                            win_bps = speed_win_bytes / max(1e-6, win_dt)
                                            prev_win_t = speed_win_t
                                            speed_win_t = now_chk
                                            speed_win_bytes = 0
                                            if win_bps < _CHUNKED_LOW_SPEED_BPS:
                                                if low_speed_since is None:
                                                    low_speed_since = prev_win_t
                                                if (now_chk - low_speed_since) >= _CHUNKED_LOW_SPEED_TIME_S:
                                                    raise TimeoutError(
                                                        f"Chunk {idx} stalled (below {int(_CHUNKED_LOW_SPEED_BPS)} B/s for {int(_CHUNKED_LOW_SPEED_TIME_S)}s)"
                                                    )
                                            else:
                                                low_speed_since = None
                                        eff_limit = _effective_limit_mbps()
                                        if eff_limit > 0:
                                            with bucket_lock:
                                                sleep_s = bucket.consume(n_piece, eff_limit)
                                            if sleep_s > 0.005:
                                                t_slp = time.monotonic()
                                                if _wait_slice(sleep_s):
                                                    break
                                                slept = max(0.0, time.monotonic() - t_slp)
                                                speed_win_t += slept
                                                if low_speed_since is not None:
                                                    low_speed_since += slept
                                    chunk_done = True
                                    break
                            if not follow_next:
                                break
                        if requeued_auth:
                            continue
                        if not chunk_done and not _is_aborted():
                            raise OSError(f"Too many redirects for chunk {idx}")
                        if _is_aborted():
                            with state_lock:
                                bytes_in_flight = max(0, bytes_in_flight - added_in_flight)
                            break
                        if len(buf) != expected_len:
                            raise OSError(f"Short chunk {idx}: {len(buf)}/{expected_len}")
                        with state_cond:
                            completed_buf[idx] = bytes(buf)
                            bytes_in_flight = max(0, bytes_in_flight - added_in_flight)
                            added_in_flight = 0
                            state_cond.notify_all()
                    except Exception as exc:
                        with state_lock:
                            bytes_in_flight = max(0, bytes_in_flight - added_in_flight)
                        if requeued_auth:
                            continue
                        if _is_aborted():
                            break
                        is_retryable = not isinstance(exc, urllib.error.HTTPError) and (
                            isinstance(exc, httpx.HTTPError) or _is_retryable_download_error(exc)
                        )
                        with state_lock:
                            r_num = chunk_retries.get(idx, 0)
                            can_retry = is_retryable and r_num < len(_RETRY_DELAYS_S)
                            if can_retry:
                                chunk_retries[idx] = r_num + 1
                        if can_retry:
                            _on_network_drop(f"chunk {idx} {type(exc).__name__}")
                            delay = _RETRY_DELAYS_S[r_num]
                            _log_dl(
                                f"Chunk {idx} retry {r_num + 1}/{len(_RETRY_DELAYS_S)} "
                                f"{os.path.basename(dest_path)} in {int(round(delay))}s: {type(exc).__name__}: {exc}"
                            )
                            if on_retry is not None:
                                with state_lock:
                                    cur_w = min(
                                        total_bytes,
                                        written_bytes
                                        + sum(len(v) for v in completed_buf.values())
                                        + bytes_in_flight,
                                    )
                                on_retry(
                                    cur_w,
                                    total_bytes,
                                    f"Chunk retry ({r_num + 1}/{len(_RETRY_DELAYS_S)}) in {int(round(delay))}s…",
                                )
                            if _wait_slice(delay):
                                break
                            with state_cond:
                                retry_queue.appendleft(idx)
                                state_cond.notify_all()
                        else:
                            with state_cond:
                                if fatal_error[0] is None:
                                    fatal_error[0] = exc
                                abort_ev.set()
                                state_cond.notify_all()
                            break
            except Exception as outer_exc:
                with state_cond:
                    if fatal_error[0] is None:
                        fatal_error[0] = outer_exc
                    abort_ev.set()
                    state_cond.notify_all()
            finally:
                with clients_lock:
                    try:
                        active_clients.remove(client)
                    except ValueError:
                        pass
                try:
                    client.close()
                except Exception:
                    pass

        class _ChunkedCancelAdapter:
            def close(self) -> None:
                abort_ev.set()
                with state_cond:
                    state_cond.notify_all()
                _close_all_clients()

        cancel_adapter = _ChunkedCancelAdapter()
        with self._lock:
            self._active_resps[dl_id] = cancel_adapter

        threads: list[threading.Thread] = []
        mode = "ab" if offset > 0 else "wb"

        try:
            with _thread_background_io(), open(part_path, mode, buffering=_WRITE_BUFFER_BYTES) as out_f:
                if on_progress is not None:
                    on_progress(offset, total_bytes, 0.0)

                started_at = time.monotonic()
                last_emit_at = started_at
                last_emit_bytes = offset
                last_ping_at = started_at
                ewma_bps = 0.0

                threads = [
                    threading.Thread(target=_worker, name=f"fs-chunk-{i}", daemon=True)
                    for i in range(n_workers)
                ]
                for t in threads:
                    t.start()

                while next_write_idx < num_chunks:
                    if cancel_ev.is_set() or self._stop_event.is_set():
                        abort_ev.set()
                        _close_all_clients()
                        out_f.flush()
                        break

                    batch: list[bytes] = []
                    err_now: BaseException | None = None
                    cur_live = written_bytes
                    with state_cond:
                        if (
                            next_write_idx not in completed_buf
                            and fatal_error[0] is None
                            and not abort_ev.is_set()
                        ):
                            state_cond.wait(timeout=min(0.2, max(0.01, float(_EMIT_INTERVAL_S))))
                        while next_write_idx in completed_buf:
                            batch.append(completed_buf.pop(next_write_idx))
                            next_write_idx += 1
                        buffered_b = sum(len(v) for v in completed_buf.values())
                        pending_b = sum(len(b) for b in batch)
                        cur_live = min(total_bytes, written_bytes + pending_b + buffered_b + bytes_in_flight)
                        err_now = fatal_error[0]
                        if batch:
                            state_cond.notify_all()

                    wrote_now = 0
                    for chunk_data in batch:
                        out_f.write(chunk_data)
                        if ram_hash is not None:
                            ram_hash.update(chunk_data)
                        wrote_now += len(chunk_data)
                    if wrote_now:
                        with state_lock:
                            written_bytes += wrote_now

                    if err_now is not None:
                        out_f.flush()
                        break

                    now = time.monotonic()
                    if (
                        is_wifi
                        and config.download_speed_limit_mbps() == 0
                        and gw_ip is not None
                        and base_rtt is not None
                        and (now - last_ping_at) >= _CHUNKED_PING_INTERVAL_S
                    ):
                        last_ping_at = now
                        rtt = _ping_ipv4_rtt_ms(gw_ip, timeout_ms=400)
                        high_ms = max(_CHUNKED_PING_HIGH_MS, base_rtt + 60.0)
                        healthy_ms = max(_CHUNKED_PING_HEALTHY_MS, base_rtt + 20.0)
                        step_msg: str | None = None
                        if rtt is None or rtt >= high_ms:
                            with state_lock:
                                healthy_since = None
                                if wifi_step_idx > 0:
                                    wifi_step_idx -= 1
                                    wifi_max_idx = min(wifi_max_idx, wifi_step_idx)
                                    new_cap = _CHUNKED_WIFI_STEPS_MBPS[wifi_step_idx]
                                    rtt_desc = "timeout" if rtt is None else f"{rtt:.0f}ms"
                                    step_msg = f"gateway RTT {rtt_desc} — stepping Wi-Fi cap down to {new_cap:.0f} MB/s"
                        elif rtt <= healthy_ms:
                            with state_lock:
                                if healthy_since is None:
                                    healthy_since = now
                                elif (
                                    (now - healthy_since) >= _CHUNKED_RAMP_STABLE_S
                                    and wifi_step_idx < wifi_max_idx
                                    and ewma_bps >= 0.75 * (_CHUNKED_WIFI_STEPS_MBPS[wifi_step_idx] * 1024 * 1024)
                                ):
                                    wifi_step_idx += 1
                                    healthy_since = now
                                    new_cap = _CHUNKED_WIFI_STEPS_MBPS[wifi_step_idx]
                                    step_msg = f"gateway RTT {rtt:.0f}ms healthy — stepping Wi-Fi cap up to {new_cap:.0f} MB/s"
                        else:
                            with state_lock:
                                healthy_since = None
                        if step_msg:
                            _log_dl(f"{os.path.basename(dest_path)}: {step_msg}")

                    finished_loop = next_write_idx >= num_chunks
                    if (now - last_emit_at) >= _EMIT_INTERVAL_S or (finished_loop and cur_live > last_emit_bytes):
                        dt = max(0.05, now - last_emit_at)
                        inst_bps = max(0.0, (cur_live - last_emit_bytes) / dt)
                        ewma_bps = inst_bps if ewma_bps <= 0.0 else (0.35 * inst_bps + 0.65 * ewma_bps)
                        if on_progress is not None:
                            on_progress(cur_live, total_bytes, ewma_bps)
                        last_emit_at = now
                        last_emit_bytes = cur_live
                out_f.flush()
        finally:
            abort_ev.set()
            with state_cond:
                state_cond.notify_all()
            _close_all_clients()
            with self._lock:
                if self._active_resps.get(dl_id) is cancel_adapter:
                    self._active_resps.pop(dl_id, None)
            for t in threads:
                t.join(timeout=3.0)

        if cancel_ev.is_set() or self._stop_event.is_set():
            return ("aborted", written_bytes, total_bytes)

        if fatal_error[0] is not None:
            raise fatal_error[0]

        if written_bytes != total_bytes:
            raise OSError(f"Download interrupted early ({written_bytes} / {total_bytes} bytes)")

        if expected_sha256:
            if ram_hash is not None:
                actual_sha = ram_hash.hexdigest().lower()
            else:
                actual_sha = self._verify_part_sha(_PartHasher(part_path), total_bytes, cancel_ev, on_retry)
                if actual_sha is None:
                    return ("aborted", written_bytes, total_bytes)
            if actual_sha != expected_sha256:
                self._remove_part_file_safe(part_path)
                raise RuntimeError(
                    "Integrity check failed (SHA256 mismatch) — corrupted partial file removed. Please retry."
                )

        if cancel_ev.is_set() or self._stop_event.is_set():
            return ("aborted", written_bytes, total_bytes)

        self._finalize_part_to_dest(part_path, dest_path)
        _log_dl(f"Done {os.path.basename(dest_path)} ({total_bytes} bytes)")
        return ("ok", total_bytes, total_bytes)

    def _stream_http_to_part(
        self,
        dl_id: str,
        url: str,
        dest_dir: str,
        dest_path: str,
        part_path: str,
        cancel_ev: threading.Event,
        *,
        expected_sha256: str | None = None,
        on_progress: Callable[[int, int, float], None] | None = None,
        on_retry: Callable[[int, int, str], None] | None = None,
    ) -> tuple[str, int, int]:
        """Dispatch to httpx chunked downloader or native curl.exe on Windows HTTPS downloads, falling back to Python urllib."""
        if httpx is not None and not self._allow_localhost_for_tests and url.lower().startswith("https://"):
            res = self._stream_http_to_part_chunked(
                dl_id,
                url,
                dest_dir,
                dest_path,
                part_path,
                cancel_ev,
                expected_sha256=expected_sha256,
                on_progress=on_progress,
                on_retry=on_retry,
            )
            if res is not None:
                return res
        if sys.platform == "win32" and not self._allow_localhost_for_tests and url.lower().startswith("https://"):
            curl_exe = _find_system_curl()
            if curl_exe:
                res = self._stream_http_to_part_curl(
                    dl_id,
                    curl_exe,
                    url,
                    dest_dir,
                    dest_path,
                    part_path,
                    cancel_ev,
                    expected_sha256=expected_sha256,
                    on_progress=on_progress,
                    on_retry=on_retry,
                )
                if res is not None:
                    return res
        return self._stream_http_to_part_urllib(
            dl_id,
            url,
            dest_dir,
            dest_path,
            part_path,
            cancel_ev,
            expected_sha256=expected_sha256,
            on_progress=on_progress,
            on_retry=on_retry,
        )

    def _stream_http_to_part_urllib(
        self,
        dl_id: str,
        url: str,
        dest_dir: str,
        dest_path: str,
        part_path: str,
        cancel_ev: threading.Event,
        *,
        expected_sha256: str | None = None,
        on_progress: Callable[[int, int, float], None] | None = None,
        on_retry: Callable[[int, int, str], None] | None = None,
    ) -> tuple[str, int, int]:
        """Resumable HTTP download into part_path with transient auto-retries, throttling, domain-isolated auth, and SHA256 verification."""
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        explicit_sha = (expected_sha256 or "").strip().lower() or None
        cur_bytes = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
        total_bytes = 0
        with self._lock:
            init_drop = self._session_drop_step_locked()
        governor = _AutoSpeedGovernor(initial_drop_step=init_drop)
        bucket = _TokenBucket()
        _log_dl(
            f"Start {os.path.basename(dest_path)} (offset={cur_bytes}, mode_cfg={config.download_speed_limit_mbps()} MB/s, drop_step={init_drop})"
        )

        for retry_idx in range(len(_RETRY_DELAYS_S) + 1):
            if cancel_ev.is_set() or self._stop_event.is_set():
                return ("aborted", cur_bytes, total_bytes)

            offset = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
            cur_bytes = offset
            attempt_start_bytes = offset
            resp = None
            mode = "wb"
            start_offset = 0
            expected_sha256_run: str | None = explicit_sha

            try:
                p0 = urlparse(url)
                _assert_resolved_host_public(
                    p0.hostname or "",
                    p0.port or 443,
                    allow_localhost_for_tests=self._allow_localhost_for_tests,
                )
                for attempt in range(2):
                    if cancel_ev.is_set() or self._stop_event.is_set():
                        return ("aborted", cur_bytes, total_bytes)
                    headers = _auth_headers_for_url(url)
                    if offset > 0:
                        headers["Range"] = f"bytes={offset}-"
                    req = urllib.request.Request(url, headers=headers)
                    redir_handler = _HFRedirectHandler(allow_localhost=self._allow_localhost_for_tests)
                    try:
                        opener = urllib.request.build_opener(redir_handler)
                        resp = opener.open(req, timeout=_HTTP_TIMEOUT_S)
                        status_code = getattr(resp, "status", 200) or 200
                        expected_sha256_run = explicit_sha or redir_handler.linked_sha256 or _extract_expected_sha256(resp.headers)
                        cr_hdr = str(resp.headers.get("Content-Range") or "").strip()
                        raw_cl = str(resp.headers.get("Content-Length") or "").strip()
                        c_len = int(raw_cl) if raw_cl.isdigit() else 0
                        if status_code == 206 and offset > 0:
                            if cr_hdr.lower().startswith(f"bytes {offset}-"):
                                mode = "ab"
                                start_offset = offset
                                cr_total = _parse_content_range_total(cr_hdr)
                                total_bytes = cr_total or (start_offset + c_len if c_len > 0 else 0)
                            else:
                                # Server returned misaligned 206 Content-Range; restart cleanly from 0
                                try:
                                    resp.close()
                                except Exception:
                                    pass
                                offset = 0
                                if attempt == 0:
                                    continue
                                raise RuntimeError(f"Misaligned HTTP 206 Content-Range: {cr_hdr or '(missing)'}")
                        else:
                            mode = "wb"
                            start_offset = 0
                            total_bytes = c_len if c_len > 0 else 0
                        break
                    except urllib.error.HTTPError as exc:
                        code = exc.code
                        hdrs = exc.headers
                        try:
                            exc.close()
                        except Exception:
                            pass
                        if code == 416 and offset > 0 and attempt == 0:
                            cr_total = _parse_content_range_total(hdrs.get("Content-Range") if hdrs else None)
                            expected_416_sha = explicit_sha or redir_handler.linked_sha256 or _extract_expected_sha256(hdrs)
                            if cr_total > 0 and offset == cr_total:
                                if expected_416_sha:
                                    if on_retry:
                                        on_retry(cr_total, cr_total, "Verifying integrity…")
                                    actual_416_sha = _hash_file_sha256(
                                        part_path, cancel_ev=cancel_ev, stop_ev=self._stop_event
                                    )
                                    if actual_416_sha is None:
                                        return ("aborted", offset, cr_total)
                                    if actual_416_sha != expected_416_sha:
                                        self._remove_part_file_safe(part_path)
                                        raise RuntimeError(
                                            "Integrity check failed (SHA256 mismatch) — corrupted partial file removed. Please retry."
                                        )
                                self._finalize_part_to_dest(part_path, dest_path)
                                return ("ok", cr_total, cr_total)
                            offset = 0
                            cur_bytes = 0
                            continue
                        raise

                if resp is None:
                    raise RuntimeError("No HTTP response received")

                with self._lock:
                    self._active_resps[dl_id] = resp

                if cancel_ev.is_set() or self._stop_event.is_set():
                    return ("aborted", cur_bytes, total_bytes)

                if total_bytes > 0:
                    remaining = max(0, total_bytes - start_offset)
                    free_bytes = shutil.disk_usage(dest_dir).free
                    if free_bytes < remaining + _MIN_FREE_BUFFER_BYTES:
                        need_gb = round((remaining + _MIN_FREE_BUFFER_BYTES) / (1024 ** 3), 2)
                        free_gb = round(free_bytes / (1024 ** 3), 2)
                        raise RuntimeError(f"Insufficient disk space: {free_gb} GB free, need at least {need_gb} GB")

                cur_bytes = start_offset
                attempt_start_bytes = start_offset
                started_at = time.monotonic()
                last_emit_at = started_at
                last_emit_bytes = cur_bytes
                ewma_bps = 0.0
                last_limit = governor.effective_limit_mbps(config.download_speed_limit_mbps(), started_at)
                bucket.reset(started_at)
                incremental_hash = hashlib.sha256() if (expected_sha256_run and start_offset == 0) else None
                expected_sha256 = expected_sha256_run
                speed_win_t = started_at
                speed_win_bytes = cur_bytes
                low_speed_since: float | None = None

                if on_progress:
                    on_progress(cur_bytes, total_bytes, 0.0)

                aborted_loop = False
                read_fn = getattr(resp, "read1", None) or resp.read
                with open(part_path, mode, buffering=_WRITE_BUFFER_BYTES) as out_f:
                    while True:
                        if cancel_ev.is_set() or self._stop_event.is_set():
                            out_f.flush()
                            aborted_loop = True
                            break
                        cfg_limit = config.download_speed_limit_mbps()
                        loop_now = time.monotonic()
                        limit_mbps = governor.effective_limit_mbps(cfg_limit, loop_now)
                        if limit_mbps != last_limit:
                            _log_dl(f"{os.path.basename(dest_path)}: limit {last_limit:.0f} -> {limit_mbps:.0f} MB/s")
                            last_limit = limit_mbps
                        chunk_sz = (64 * 1024) if (0.0 < limit_mbps < 5.0) else _CHUNK_BYTES
                        t_read = time.monotonic()
                        chunk = read_fn(chunk_sz)
                        read_dt = time.monotonic() - t_read
                        if not chunk:
                            break
                        if cfg_limit == 0 and read_dt >= governor.SLOW_READ_S:
                            new_cap = governor.on_read_stall(read_dt, time.monotonic())
                            if new_cap is not None:
                                _log_dl(f"{os.path.basename(dest_path)}: slow read {read_dt:.1f}s -> cut to {new_cap:.0f} MB/s")
                        out_f.write(chunk)
                        if incremental_hash is not None:
                            incremental_hash.update(chunk)
                        cur_bytes += len(chunk)

                        now_chk = time.monotonic()
                        win_dt = now_chk - speed_win_t
                        if win_dt >= _URLLIB_LOW_SPEED_WINDOW_S:
                            win_bps = (cur_bytes - speed_win_bytes) / max(1e-6, win_dt)
                            prev_win_t = speed_win_t
                            speed_win_t = now_chk
                            speed_win_bytes = cur_bytes
                            if win_bps < _URLLIB_LOW_SPEED_BPS:
                                if low_speed_since is None:
                                    low_speed_since = prev_win_t
                                if (now_chk - low_speed_since) >= _URLLIB_LOW_SPEED_TIME_S:
                                    out_f.flush()
                                    raise TimeoutError(
                                        f"Download stalled (below {int(_URLLIB_LOW_SPEED_BPS)} B/s for {int(_URLLIB_LOW_SPEED_TIME_S)}s)"
                                    )
                            else:
                                low_speed_since = None

                        limit_mbps = governor.effective_limit_mbps(cfg_limit, time.monotonic())
                        sleep_s = bucket.consume(len(chunk), limit_mbps, time.monotonic())
                        if sleep_s > 0.005:
                            if _wait_cancelable(cancel_ev, self._stop_event, sleep_s):
                                out_f.flush()
                                aborted_loop = True
                                break

                        now = time.monotonic()
                        if (now - last_emit_at) >= _EMIT_INTERVAL_S:
                            dt = max(0.05, now - last_emit_at)
                            inst_bps = (cur_bytes - last_emit_bytes) / dt
                            ewma_bps = inst_bps if ewma_bps <= 0.0 else (0.35 * inst_bps + 0.65 * ewma_bps)
                            if on_progress:
                                on_progress(cur_bytes, total_bytes, ewma_bps)
                            last_emit_at = now
                            last_emit_bytes = cur_bytes
                    out_f.flush()

                if aborted_loop or cancel_ev.is_set() or self._stop_event.is_set():
                    return ("aborted", cur_bytes, total_bytes)

                if cur_bytes <= 0:
                    raise OSError("Download returned 0 bytes")

                if total_bytes > 0 and cur_bytes < total_bytes:
                    raise OSError(f"Download interrupted early ({cur_bytes} / {total_bytes} bytes)")

                if expected_sha256:
                    if incremental_hash is not None:
                        actual_sha = incremental_hash.hexdigest().lower()
                    else:
                        actual_sha = self._verify_part_sha(
                            _PartHasher(part_path), total_bytes or cur_bytes, cancel_ev, on_retry
                        )
                        if actual_sha is None:
                            return ("aborted", cur_bytes, total_bytes)
                    if actual_sha != expected_sha256:
                        self._remove_part_file_safe(part_path)
                        raise RuntimeError(
                            "Integrity check failed (SHA256 mismatch) — corrupted partial file removed. Please retry."
                        )

                if cancel_ev.is_set() or self._stop_event.is_set():
                    return ("aborted", cur_bytes, total_bytes)

                self._finalize_part_to_dest(part_path, dest_path)
                final_total = total_bytes if total_bytes > 0 else cur_bytes
                _log_dl(f"Done {os.path.basename(dest_path)} ({final_total} bytes)")
                return ("ok", final_total, final_total)
            except Exception as exc:
                if cancel_ev.is_set() or self._stop_event.is_set():
                    return ("aborted", cur_bytes, total_bytes)
                if _is_retryable_download_error(exc) and retry_idx < len(_RETRY_DELAYS_S):
                    delay = _RETRY_DELAYS_S[retry_idx]
                    bytes_this_attempt = max(0, cur_bytes - attempt_start_bytes)
                    if bytes_this_attempt > 0 and not _is_dns_or_offline_error(exc):
                        drop_cap = governor.on_network_drop()
                        with self._lock:
                            self._bump_session_drop_locked(governor.drop_step)
                    else:
                        drop_cap = governor._current_auto_cap()
                    _log_dl(
                        f"Retry {retry_idx + 1}/{len(_RETRY_DELAYS_S)} {os.path.basename(dest_path)} "
                        f"at {cur_bytes} B in {int(round(delay))}s (drop_cap={drop_cap:.0f} MB/s): "
                        f"{type(exc).__name__} errno={getattr(exc, 'errno', None)} {exc}"
                    )
                    cap_note = (
                        f" · auto-cap {int(drop_cap)} MB/s"
                        if (config.download_speed_limit_mbps() == 0 and drop_cap > 0)
                        else ""
                    )
                    prefix = "Waiting for network / DNS" if _is_dns_or_offline_error(exc) else "Network dropped"
                    if on_retry:
                        on_retry(
                            cur_bytes,
                            total_bytes,
                            f"{prefix} — retrying ({retry_idx + 1}/{len(_RETRY_DELAYS_S)}) in {int(round(delay))}s{cap_note}…",
                        )
                    if _wait_cancelable(cancel_ev, self._stop_event, delay):
                        return ("aborted", cur_bytes, total_bytes)
                    continue
                _log_dl(f"Failed {os.path.basename(dest_path)} at {cur_bytes} B: {type(exc).__name__}: {exc}")
                raise
            finally:
                with self._lock:
                    self._active_resps.pop(dl_id, None)
                _close_response_soft(resp)

        raise RuntimeError("Download failed after retries")

    def _download_sam2_bundle(self, dl_id: str, rec_snapshot: dict[str, Any], cancel_ev: threading.Event) -> None:
        dest_dir = str(rec_snapshot["dest_dir"])
        base_url = str(rec_snapshot.get("url") or SAM2_TINY_BASE_URL).rstrip("/")
        sam_files: list[tuple[str, int]] = list(rec_snapshot["sam2_files"])
        total_bundle_bytes = int(rec_snapshot.get("total_bytes") or sum(sz for _, sz in sam_files))
        completed_base = 0
        try:
            os.makedirs(dest_dir, exist_ok=True)
            for rel_path, _est_size in sam_files:
                target_path = os.path.join(dest_dir, rel_path.replace("/", os.sep))
                part_path = target_path + ".part"
                if os.path.isfile(target_path) and os.path.getsize(target_path) > 0:
                    completed_base += os.path.getsize(target_path)
                    continue
                file_url = f"{base_url}/{rel_path}"

                def _on_prog(f_cur: int, _f_tot: int, bps: float, base_b: int = completed_base) -> None:
                    self._update_progress(dl_id, base_b + f_cur, total_bundle_bytes, bps)

                def _on_retry(f_cur: int, _f_tot: int, msg: str, base_b: int = completed_base) -> None:
                    self._update_progress(dl_id, base_b + f_cur, total_bundle_bytes, 0.0, detail=msg)

                status, f_final, _ = self._stream_http_to_part(
                    dl_id,
                    file_url,
                    dest_dir,
                    target_path,
                    part_path,
                    cancel_ev,
                    on_progress=_on_prog,
                    on_retry=_on_retry,
                )
                if status == "aborted":
                    self._finish_cancelled_or_paused(dl_id, part_path, completed_base + f_final, total_bundle_bytes)
                    return
                completed_base += f_final

            sam_wand.reset_sessions()
            sam_wand.preload_async()
            with self._lock:
                rec = self._items.get(dl_id)
                if rec:
                    rec["status"] = "done"
                    rec["downloaded_bytes"] = completed_base
                    rec["total_bytes"] = completed_base
                    rec["pct"] = 100.0
                    rec["speed_mbps"] = 0.0
                    rec["eta_s"] = 0
                    rec["detail"] = ""
                    rec["error"] = ""
                    rec["updated_at"] = time.time()
                    self._emit(rec)
        except Exception as exc:
            if cancel_ev.is_set() or self._stop_event.is_set():
                self._finish_cancelled_or_paused(dl_id, "", completed_base, total_bundle_bytes)
                return
            with self._lock:
                rec = self._items.get(dl_id)
                if rec:
                    rec["status"] = "error"
                    rec["downloaded_bytes"] = completed_base
                    rec["pct"] = round(min(99.9, (completed_base / total_bundle_bytes) * 100.0), 1) if total_bundle_bytes > 0 and completed_base > 0 else 0.0
                    rec["speed_mbps"] = 0.0
                    rec["eta_s"] = None
                    rec["detail"] = ""
                    rec["error"] = _format_download_error(exc)
                    rec["updated_at"] = time.time()
                    self._emit(rec)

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
                dest_dir_early = str(rec.get("dest_dir") or "") if rec.get("sam2_files") else ""
            else:
                is_discard = None
                rec["status"] = "downloading"
                if rec.get("detail") == "Waiting for engine installation…":
                    rec["detail"] = ""
                rec["error"] = ""
                rec["updated_at"] = time.time()
                self._emit(rec)
                rec_snap = dict(rec)
        if is_discard is not None:
            if is_discard:
                self._finalize_cancelled(dl_id, part_path_early, dest_dir_early)
            else:
                self._mark_paused(dl_id, cur_b, tot_b)
            return

        if rec_snap.get("sam2_files"):
            self._download_sam2_bundle(dl_id, rec_snap, cancel_ev)
            return

        if rec_snap.get("require_engine"):
            slot_group = MODEL_SLOTS[rec_snap["slot"]]["group"]
            engine_ok = (
                is_comfy_engine_installed()
                if slot_group == "comfy"
                else is_llm_engine_installed()
            )
            if not engine_ok:
                with self._lock:
                    rec = self._items.get(dl_id)
                    if rec:
                        rec["status"] = "error"
                        rec["speed_mbps"] = 0.0
                        rec["eta_s"] = None
                        rec["detail"] = ""
                        rec["error"] = "Engine installation did not complete — install the engine first."
                        rec["updated_at"] = time.time()
                        self._emit(rec)
                return

        slot_id = rec_snap["slot"]
        safe_filename = rec_snap["filename"]
        activate = rec_snap["activate"]
        url = rec_snap["url"]
        dest_dir = rec_snap["dest_dir"]
        dest_path = rec_snap["dest_path"]
        part_path = rec_snap["part_path"]
        fresh_base = _slot_base_dir(slot_id)
        if fresh_base:
            fresh_dir = os.path.join(fresh_base, MODEL_SLOTS[slot_id]["primary_dir"])
            if os.path.normcase(os.path.abspath(fresh_dir)) != os.path.normcase(os.path.abspath(dest_dir)):
                dest_dir = fresh_dir
                dest_path = os.path.join(dest_dir, safe_filename)
                part_path = dest_path + ".part"
                with self._lock:
                    rec = self._items.get(dl_id)
                    if rec:
                        rec["dest_dir"] = dest_dir
                        rec["dest_path"] = dest_path
                        rec["part_path"] = part_path

        def _on_prog(cur_b: int, tot_b: int, bps: float) -> None:
            if bps <= 0.0:
                with rec_update_ctx(self, dl_id, cur_b, tot_b):
                    pass
            else:
                self._update_progress(dl_id, cur_b, tot_b, bps)

        def _on_retry(cur_b: int, tot_b: int, msg: str) -> None:
            self._update_progress(dl_id, cur_b, tot_b, 0.0, detail=msg)

        candidate_urls = list(rec_snap.get("urls") or [url])
        cand_labels = list(rec_snap.get("source_labels") or [])
        explicit_sha = (rec_snap.get("expected_sha256") or "").strip().lower() or None
        last_exc: Exception | None = None
        last_url = url
        try:
            for src_idx, src_url in enumerate(candidate_urls):
                last_url = src_url
                if src_idx > 0:
                    mirror_lbl = cand_labels[src_idx] if src_idx < len(cand_labels) else _infer_source_label(src_url)
                    _log_dl(f"Fallback mirror {src_idx + 1}/{len(candidate_urls)} ({mirror_lbl}) for {safe_filename}")
                    self._remove_part_file_safe(part_path)
                    with self._lock:
                        rec = self._items.get(dl_id)
                        if rec:
                            rec["url"] = src_url
                            rec["detail"] = f"Primary source failed — trying mirror ({mirror_lbl})…"
                            rec["updated_at"] = time.time()
                            self._emit(rec)
                try:
                    status, final_bytes, total_bytes = self._stream_http_to_part(
                        dl_id,
                        src_url,
                        dest_dir,
                        dest_path,
                        part_path,
                        cancel_ev,
                        expected_sha256=explicit_sha,
                        on_progress=_on_prog,
                        on_retry=_on_retry,
                    )
                    if status == "aborted":
                        self._finish_cancelled_or_paused(dl_id, part_path, final_bytes, total_bytes)
                        return
                    self._finish_success(dl_id, slot_id, safe_filename, activate, final_bytes)
                    return
                except Exception as exc:
                    if cancel_ev.is_set() or self._stop_event.is_set():
                        cur_b = _safe_file_size(part_path)
                        self._finish_cancelled_or_paused(dl_id, part_path, cur_b, 0)
                        return
                    last_exc = exc
                    if src_idx + 1 < len(candidate_urls):
                        cur_part_bytes = _safe_file_size(part_path)
                        next_mirror = candidate_urls[src_idx + 1]
                        if _is_mirror_fallback_eligible(exc, cur_part_bytes) and self._probe_mirror_reachable(next_mirror):
                            continue
                    raise
            if last_exc is not None:
                raise last_exc
        except Exception as exc:
            if cancel_ev.is_set() or self._stop_event.is_set():
                cur_b = _safe_file_size(part_path)
                self._finish_cancelled_or_paused(dl_id, part_path, cur_b, 0)
                return
            with self._lock:
                rec = self._items.get(dl_id)
                if rec:
                    rec["status"] = "error"
                    part_sz = _safe_file_size(part_path)
                    rec["downloaded_bytes"] = part_sz
                    tot_b = int(rec.get("total_bytes") or 0)
                    if tot_b > 0 and part_sz > 0:
                        rec["pct"] = round(min(99.9, (part_sz / tot_b) * 100.0), 1)
                    elif part_sz <= 0:
                        rec["pct"] = 0.0
                    rec["speed_mbps"] = 0.0
                    rec["eta_s"] = None
                    rec["detail"] = ""
                    rec["error"] = _format_download_error(exc, last_url)
                    rec["updated_at"] = time.time()
                    self._emit(rec)

    def _update_progress(self, dl_id: str, cur_bytes: int, total_bytes: int, bps: float, detail: str = "") -> None:
        with self._lock:
            rec = self._items.get(dl_id)
            if not rec or rec["status"] != "downloading":
                return
            rec["downloaded_bytes"] = cur_bytes
            if total_bytes > 0:
                rec["total_bytes"] = total_bytes
                rec["total_estimated"] = False
                rec["pct"] = round(min(99.9, (cur_bytes / total_bytes) * 100.0), 1)
                rec["eta_s"] = max(0, round((total_bytes - cur_bytes) / bps)) if bps > 1.0 else None
            else:
                rec["eta_s"] = None
                if rec.get("total_estimated"):
                    rec["pct"] = 0.0
            rec["speed_mbps"] = round(bps / (1024 * 1024), 2)
            rec["detail"] = detail
            rec["updated_at"] = time.time()
            self._emit(rec)

    def _mark_paused(self, dl_id: str, cur_bytes: int, total_bytes: int) -> None:
        cancel_part = ""
        with self._lock:
            rec = self._items.get(dl_id)
            if not rec:
                return
            if dl_id in self._discard_ids or rec.get("status") == "cancelling":
                cancel_part = str(rec.get("part_path") or "")
            else:
                rec["status"] = "paused"
                rec["downloaded_bytes"] = cur_bytes
                eff_total = total_bytes if total_bytes > 0 else int(rec.get("total_bytes") or 0)
                if total_bytes > 0:
                    rec["total_bytes"] = total_bytes
                    rec["total_estimated"] = False
                if eff_total > 0:
                    rec["pct"] = round(min(99.9, (cur_bytes / eff_total) * 100.0), 1)
                rec["speed_mbps"] = 0.0
                rec["eta_s"] = None
                rec["detail"] = ""
                rec["updated_at"] = time.time()
                self._emit(rec)
                return
        self._finalize_cancelled(dl_id, cancel_part)

    def _finish_success(self, dl_id: str, slot_id: str, filename: str, activate: bool, final_bytes: int) -> None:
        slot_def = MODEL_SLOTS[slot_id]
        cfg_key = slot_def.get("config_key") or ""
        with self._lock:
            rec_existing = self._items.get(dl_id)
            cat_id = rec_existing.get("catalog_id") if rec_existing else None
        if not cfg_key or _is_other_family_component(slot_id, filename, cat_id):
            should_activate = False
        else:
            should_activate = bool(activate)
            if should_activate:
                config.save_app_config({cfg_key: filename})

        with self._lock:
            rec = self._items.get(dl_id)
            if not rec:
                return
            rec["status"] = "done"
            rec["downloaded_bytes"] = final_bytes
            rec["total_bytes"] = final_bytes
            rec["total_estimated"] = False
            rec["pct"] = 100.0
            rec["speed_mbps"] = 0.0
            rec["eta_s"] = 0
            rec["detail"] = ""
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
                    rec["total_estimated"] = False
                    rec["pct"] = round(min(99.9, (self._cur / self._tot) * 100.0), 1)
                rec["detail"] = ""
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


def import_local_model(
    slot_id: str,
    source_path: str,
    *,
    mode: str = "copy",
    filename: str | None = None,
    activate: bool = True,
) -> dict[str, Any]:
    """Import an already-downloaded local model file into a slot directory via copy or move."""
    if slot_id not in MODEL_SLOTS:
        raise ValueError(f"Unknown model slot: {slot_id}")
    eff_mode = (mode or "copy").strip().lower()
    if eff_mode not in ("copy", "move"):
        raise ValueError("Import mode must be 'copy' or 'move'")
    raw_src = (source_path or "").strip()
    if not raw_src:
        raise ValueError("Source file path cannot be empty")
    if config._is_unc_path(raw_src) or raw_src.startswith(("\\\\", "//")):
        raise ValueError("Network UNC paths are not supported for model import")
    abs_src = os.path.abspath(raw_src)
    if not os.path.isfile(abs_src):
        raise FileNotFoundError(f"Source file not found: {source_path}")
    size_b = os.path.getsize(abs_src)
    if size_b <= 0:
        raise ValueError("Source model file is empty (0 bytes)")

    raw_fname = (filename or "").strip() or os.path.basename(abs_src)
    safe_filename = _validate_target_filename(raw_fname, slot_id)
    validate_model_file_format(abs_src, safe_filename, strict=True)

    slot_def = MODEL_SLOTS[slot_id]
    base_dir = _slot_base_dir(slot_id)
    if not base_dir or base_dir.startswith(("\\\\", "//")):
        raise ValueError(f"Configured base folder for '{slot_def['group']}' is invalid")

    dest_dir = os.path.join(base_dir, slot_def["primary_dir"])
    os.makedirs(dest_dir, exist_ok=True)
    abs_dir = os.path.abspath(dest_dir)
    dest_path = os.path.join(abs_dir, safe_filename)
    abs_dest = os.path.abspath(dest_path)
    if os.path.commonpath([abs_dir, abs_dest]) != abs_dir or abs_dest == abs_dir:
        raise ValueError("Target path escapes model directory")

    if os.path.normcase(abs_src) == os.path.normcase(abs_dest):
        raise DownloadConflictError(f"{safe_filename} is already inside the target model folder")
    if get_downloader().is_dest_active(abs_dest):
        raise DownloadConflictError(f"{safe_filename} is currently downloading")
    if os.path.isfile(abs_dest) and os.path.getsize(abs_dest) > 0:
        raise DownloadConflictError(f"{safe_filename} already exists in {slot_def['primary_dir']}")

    move_warning = ""
    same_drive = os.path.splitdrive(abs_src)[0].lower() == os.path.splitdrive(abs_dest)[0].lower()
    if eff_mode == "move" and same_drive:
        _replace_with_retry(abs_src, abs_dest)
    else:
        free_bytes = shutil.disk_usage(abs_dir).free
        if free_bytes < size_b + _MIN_FREE_BUFFER_BYTES:
            need_gb = round((size_b + _MIN_FREE_BUFFER_BYTES) / (1024 ** 3), 2)
            free_gb = round(free_bytes / (1024 ** 3), 2)
            raise RuntimeError(f"Insufficient disk space: {free_gb} GB free, need at least {need_gb} GB")
        tmp_path = f"{abs_dest}.import.{uuid.uuid4().hex[:8]}.tmp"
        try:
            shutil.copy2(abs_src, tmp_path)
            _replace_with_retry(tmp_path, abs_dest)
        except Exception:
            if os.path.isfile(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise
        if eff_mode == "move":
            try:
                os.remove(abs_src)
            except OSError as exc:
                _log_dl(f"Import move could not remove source {abs_src}: {exc}")
                eff_mode = "copy"
                move_warning = f"Copied to models folder, but could not remove original file: {exc}"

    cfg_key = slot_def.get("config_key") or ""
    if not cfg_key or _is_other_family_component(slot_id, safe_filename):
        should_activate = False
    else:
        should_activate = bool(activate)
        if should_activate:
            config.save_app_config({cfg_key: safe_filename})

    result: dict[str, Any] = {
        "ok": True,
        "slot": slot_id,
        "filename": safe_filename,
        "path": abs_dest,
        "size_bytes": size_b,
        "mode": eff_mode,
        "activated": should_activate,
    }
    if move_warning:
        result["move_warning"] = move_warning
    if slot_id == "lora":
        result["compat"] = detect_lora_compatibility(abs_dest)
    return result


def delete_local_model(slot_id: str, rel_name: str) -> dict[str, Any]:
    """Safely delete an installed model file from a configured slot directory."""
    if slot_id not in MODEL_SLOTS:
        raise ValueError(f"Unknown model slot: {slot_id}")
    raw = (rel_name or "").strip().replace("\\", "/")
    if not raw:
        raise ValueError("Model filename cannot be empty")
    if os.path.isabs(raw) or raw.startswith("/"):
        raise ValueError("Model filename must be relative")
    parts = raw.split("/")
    if ".." in parts or any(not seg for seg in parts):
        raise ValueError("Model filename cannot contain '..' or empty path segments")

    files, _ = scan_slot_files(slot_id)
    matched = next((f for f in files if f["name"].lower() == raw.lower()), None)
    if matched is None:
        raise FileNotFoundError(f"Model file not found: {rel_name}")

    base_dir = _slot_base_dir(slot_id)
    abs_base = os.path.abspath(base_dir)
    abs_target = os.path.abspath(matched["path"])
    if os.path.commonpath([abs_base, abs_target]) != abs_base or abs_target == abs_base:
        raise ValueError("Target path escapes model directory")

    if get_downloader().is_dest_active(abs_target):
        raise DownloadConflictError(f"{matched['filename']} is currently downloading")

    os.remove(abs_target)
    reassigned_to: str | None = None
    slot_def = MODEL_SLOTS[slot_id]
    cfg_key = slot_def.get("config_key") or ""
    if matched["active"] and cfg_key:
        rem_files, _ = scan_slot_files(slot_id)
        rem_nonempty = [f for f in rem_files if int(f.get("size_bytes") or 0) > 0]
        if rem_nonempty:
            fallback: dict[str, Any] | None = None
            if slot_id == "unet":
                cat_qwen = {
                    str(it.get("filename") or "").lower()
                    for it in get_catalog_items()
                    if it.get("slot") == "unet" and it.get("family") == "qwen21"
                }
                fallback = next(
                    (f for f in rem_nonempty if str(f.get("filename") or "").lower() in cat_qwen),
                    None,
                )
                if fallback is None:
                    fallback = next(
                        (f for f in rem_nonempty if resolve_model_family(f["name"]).get("id") == "qwen21"),
                        None,
                    )
            elif slot_id in ("clip", "vae"):
                qwen_cands = [
                    str(x).lower()
                    for x in (_DEFAULT_FAMILY_FALLBACK["qwen21"]["components"].get(slot_id) or ())
                ]
                fallback = next(
                    (
                        f
                        for f in rem_nonempty
                        if str(f.get("filename") or "").lower() in qwen_cands
                        or str(f.get("name") or "").lower() in qwen_cands
                    ),
                    None,
                )
            if fallback is None and slot_id in ("clip", "vae"):
                fallback = next(
                    (
                        f
                        for f in rem_nonempty
                        if not _is_other_family_component(slot_id, str(f.get("filename") or ""))
                    ),
                    None,
                )
            elif fallback is None:
                fallback = rem_nonempty[0]
            if fallback is not None:
                reassigned_to = str(fallback["name"])
                config.save_app_config({cfg_key: reassigned_to})

    return {
        "ok": True,
        "slot": slot_id,
        "deleted": matched["name"],
        "was_active": bool(matched["active"]),
        "reassigned_to": reassigned_to,
    }


def delete_sam2_variant(variant: str) -> dict[str, Any]:
    """Safely delete an installed SAM 2.1 ONNX variant directory."""
    key = (variant or "").strip().lower().replace("_", "-")
    vdef = SAM2_VARIANTS.get(key)
    if not vdef:
        raise ValueError(f"Unknown SAM 2.1 variant: {variant}")
    dl_mgr = get_downloader()
    target_dir = config.ROOT_DIR / "models" / vdef["dir_name"]
    with dl_mgr._lock, sam_wand._session_lock:
        for rec in dl_mgr._items.values():
            if rec.get("catalog_id") == vdef["catalog_id"] and rec.get("status") in (
                "queued",
                "downloading",
                "pausing",
                "cancelling",
            ):
                raise DownloadConflictError(f"{vdef['name']} is currently downloading")
        if sam_wand._active_ops > 0 or sam_wand._loading:
            raise DownloadConflictError("SAM 2.1 Magic Wand is currently in use — please wait a moment and try again")

        if not target_dir.is_dir():
            raise FileNotFoundError(f"SAM 2.1 variant directory not found: {key}")

        sam_wand.reset_sessions()
        shutil.rmtree(target_dir)

    if config.sam_variant() == key:
        config.save_app_config({"sam_variant": "auto"})
    sam_wand.preload_async()
    return {"ok": True, "deleted": key}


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
    for item in get_catalog_items():
        slot_id = item["slot"]
        fname = item["filename"]
        low = fname.lower()
        aliases = [str(a).lower() for a in item.get("aliases", ())]
        candidate_names = [low, *aliases]
        candidate_set = set(candidate_names)
        slot_files = [f for f in all_local_names_by_slot[slot_id] if int(f.get("size_bytes") or 0) > 0]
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

    installed_sam = sam_wand.list_installed_variants()
    active_sam_name = sam_wand.active_model_name()
    sam_variants_out = []
    for vid in ("sam2.1-base-plus", "sam2.1-tiny"):
        vdef = SAM2_VARIANTS[vid]
        inst = installed_sam.get(vid, {})
        is_inst = bool(inst.get("installed"))
        sam_variants_out.append(
            {
                "id": vdef["id"],
                "catalog_id": vdef["catalog_id"],
                "name": vdef["name"],
                "badge": vdef["badge"],
                "description": vdef["description"],
                "size_mb": vdef["size_mb"],
                "size_mb_actual": round(int(inst.get("size_bytes") or 0) / (1024 * 1024), 1),
                "page_url": vdef["page_url"],
                "installed": is_inst,
                "active": bool(is_inst and active_sam_name == vid),
            }
        )

    families_list = get_catalog_families()
    family_readiness: dict[str, dict[str, Any]] = {}
    all_unet_files = [f for f in all_local_names_by_slot.get("unet", []) if int(f.get("size_bytes") or 0) > 0]
    for fam in families_list:
        fid = fam.get("id")
        if fam.get("group") != "comfy" or fam.get("section") != "comfy":
            continue
        unet_items = [c for c in catalog_out if c.get("family") == fid and c.get("slot") == "unet"]
        installed_unets = [c["filename"] for c in unet_items if c.get("installed")]
        for f in all_unet_files:
            fname = str(f.get("filename") or "")
            rel = str(f.get("name") or "")
            if rel and rel not in installed_unets and fname not in installed_unets:
                if resolve_model_family(rel).get("id") == fid:
                    installed_unets.append(rel)
        comp_req = fam.get("components") or {}
        missing_comps: list[str] = []
        for c_slot in ("clip", "vae"):
            cands = [str(x).lower() for x in (comp_req.get(c_slot) or ())]
            if not cands:
                continue
            slot_files = [f for f in all_local_names_by_slot.get(c_slot, []) if int(f.get("size_bytes") or 0) > 0]
            found = any(
                str(f.get("filename") or "").lower() in cands or str(f.get("name") or "").lower() in cands
                for f in slot_files
            )
            if not found and fid == "qwen21":
                found = bool(slots_out[c_slot]["active_exists"])
            if not found:
                missing_comps.append(comp_req[c_slot][0])
        family_readiness[fid] = {
            "id": fid,
            "unet_installed": bool(installed_unets),
            "installed_unets": installed_unets,
            "components_ready": len(missing_comps) == 0,
            "missing_components": missing_comps,
            "ready": bool(installed_unets) and len(missing_comps) == 0,
        }

    image_models_bytes = sum(
        int(f.get("size_bytes") or 0) for sid in ("unet", "clip", "vae") for f in slots_out[sid]["files"]
    )
    loras_bytes = sum(int(f.get("size_bytes") or 0) for f in slots_out["lora"]["files"])
    llm_bytes = sum(
        int(f.get("size_bytes") or 0) for sid in ("llm_model", "llm_mmproj") for f in slots_out[sid]["files"]
    )
    tools_bytes = sum(int(f.get("size_bytes") or 0) for f in slots_out["upscaler"]["files"]) + sum(
        int(v.get("size_bytes") or 0) for v in installed_sam.values()
    )
    total_bytes = image_models_bytes + loras_bytes + llm_bytes + tools_bytes
    disk_free_bytes = 0
    disk_total_bytes = 0
    disk_label = ""
    for cand in (config.comfy_dir(), ldir, str(config.ROOT_DIR)):
        if cand and os.path.exists(cand):
            try:
                usage = shutil.disk_usage(cand)
                disk_free_bytes = int(usage.free)
                disk_total_bytes = int(usage.total)
                disk_label = os.path.splitdrive(os.path.abspath(cand))[0] or "/"
                break
            except OSError:
                continue

    return {
        "active": active_map,
        "families": families_list,
        "family_readiness": family_readiness,
        "slots": slots_out,
        "catalog": catalog_out,
        "downloads": get_downloader().list_downloads(),
        "storage": {
            "image_models_bytes": image_models_bytes,
            "loras_bytes": loras_bytes,
            "llm_bytes": llm_bytes,
            "tools_bytes": tools_bytes,
            "total_bytes": total_bytes,
            "disk_free_bytes": disk_free_bytes,
            "disk_total_bytes": disk_total_bytes,
            "disk_label": disk_label,
        },
        "sam": {
            "available": sam_wand.is_sam_available(),
            "loaded": sam_wand.is_sam_loaded(),
            "model": active_sam_name,
            "configured_variant": config.sam_variant(),
            "open_target": "sam2",
            "variants": sam_variants_out,
        },
        "summary": {
            "comfy_ready": comfy_ready,
            "comfy_total": len(comfy_req_slots),
            "all_comfy_ready": comfy_ready == len(comfy_req_slots),
            "comfy_engine_ok": is_comfy_engine_installed(),
            "llm_ready": llm_ready,
            "llm_total": len(llm_slots),
            "llm_exe_ok": llm_exe_ok,
            "lora_count": len(slots_out["lora"]["files"]),
            "image_families_ready": sum(1 for fr in family_readiness.values() if fr.get("ready")),
            "image_families_total": len(family_readiness),
            "comfy_dir": config.comfy_dir(),
            "llm_dir": ldir,
        },
    }
