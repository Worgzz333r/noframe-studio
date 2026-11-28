# -*- coding: utf-8 -*-
"""NoFrame Studio — unified configuration (app_config.json) and UI settings (ui_settings_v2.json).

Thread-safe with RLock, atomic writes, and live reload_config().
Does NOT touch legacy ui_settings.json so legacy/gradio branch stays 100% compatible.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
APP_CONFIG_PATH = ROOT_DIR / "app_config.json"
UI_SETTINGS_V2_PATH = ROOT_DIR / "ui_settings_v2.json"

_LOCK = threading.RLock()
_CONFIG_CACHE: dict[str, Any] | None = None

VRAM_PROFILES: dict[str, tuple[list[str], int]] = {
    "8gb": (["--cache-none", "--disable-cuda-malloc", "--disable-async-offload", "--reserve-vram", "2.5"], 6),
    "12gb": (["--reserve-vram", "1.5"], 16),
    "16gb+": ([], 99),
    "custom": ([], 6),
}

DEFAULT_APP_CONFIG: dict[str, Any] = {
    "comfy_dir": str(ROOT_DIR.parent / "ComfyUI"),
    "comfy_python": "",
    "comfy_url": "http://127.0.0.1:8188",
    "comfy_unet": "qwen-image-2.1-UC-Q6_K-int8.safetensors",
    "comfy_clip": "qwen3vl_8b_w4a8.safetensors",
    "comfy_vae": "qwen_image_2.1_vae_bf16.safetensors",
    "comfy_upscaler": "4x-UltraSharp.pth",
    "llm_dir": str(ROOT_DIR.parent / "llm"),
    "llm_url": "http://127.0.0.1:8081",
    "llm_model": "Qwen3-VL-4B-Q4_K_M.gguf",
    "llm_mmproj": "mmproj-F16.gguf",
    "vram_profile": "8gb",
    "comfy_extra_args": "",
    "output_dir": str(ROOT_DIR / "history"),
    "auto_start_comfy": True,
    "auto_start_llm": True,
    "history_limit": 0,  # 0 = Unlimited until user picks a cap
    "save_format": "png",  # "png" | "webp"
}

DEFAULT_UI_SETTINGS: dict[str, Any] = {
    "auto_enhance": True,
    "enhancer_mode": "balanced",
    "upscale": False,
    "upscale_method": "lanczos",
    "model": "uc_int8",
    "lora": "",
    "lora_strength": 0.7,
    "resolution": "1024",
    "seed": -1,
    "steps": 25,
    "cfg": 1.0,
    "denoise": 0.90,
    "feathering": 4.0,
    "mask_crop": False,
    "pills": [],
    "sliders": {},
    "locale": "en",
}


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def reload_config() -> dict[str, Any]:
    """Force-reload app_config.json from disk."""
    global _CONFIG_CACHE
    with _LOCK:
        _CONFIG_CACHE = _read_json(APP_CONFIG_PATH)
        return dict(_CONFIG_CACHE)


def _load() -> dict[str, Any]:
    global _CONFIG_CACHE
    with _LOCK:
        if _CONFIG_CACHE is None:
            _CONFIG_CACHE = _read_json(APP_CONFIG_PATH)
        return _CONFIG_CACHE


def _coerce_value(val: Any, default: Any) -> Any:
    if val is None:
        return default
    if isinstance(default, bool):
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "yes", "on")
        return bool(val)
    if isinstance(default, int):
        try:
            return int(val)
        except (TypeError, ValueError):
            return default
    if isinstance(default, float):
        try:
            return float(val)
        except (TypeError, ValueError):
            return default
    return val


def _validate_http_url(raw: str, field: str) -> str:
    url = raw.strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{field} must be a valid http:// or https:// URL")
    return url


def _validate_local_dir(raw: str, field: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"{field} cannot be empty")
    if cleaned.startswith("\\\\") or cleaned.startswith("//"):
        raise ValueError(f"{field} cannot be a network UNC path")
    return cleaned


def _validate_optional_local_path(raw: str, field: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if cleaned.startswith("\\\\") or cleaned.startswith("//"):
        raise ValueError(f"{field} cannot be a network UNC path")
    return cleaned


def _validate_llm_file(raw: str, field: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"{field} cannot be empty")
    if cleaned.startswith("\\\\") or cleaned.startswith("//"):
        raise ValueError(f"{field} cannot be a network UNC path")
    parts = cleaned.replace("\\", "/").split("/")
    if ".." in parts:
        raise ValueError(f"{field} cannot contain '..' path segments")
    return cleaned


def _validate_vram_profile(raw: str) -> str:
    cleaned = raw.strip().lower()
    if cleaned not in VRAM_PROFILES:
        allowed = ", ".join(VRAM_PROFILES.keys())
        raise ValueError(f"vram_profile must be one of: {allowed}")
    return cleaned


def _validate_extra_args(raw: str) -> str:
    cleaned = raw.strip()
    if len(cleaned) > 500:
        raise ValueError("comfy_extra_args cannot exceed 500 characters")
    return cleaned


def resolve_path(raw: str) -> str:
    """Resolve a configured local path, interpreting relative paths relative to ROOT_DIR."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        return ""
    if os.path.isabs(cleaned):
        return cleaned
    return os.path.abspath(os.path.join(str(ROOT_DIR), cleaned))


def cfg(key: str, default: Any = None) -> Any:
    """Priority: FS_<KEY> env var -> app_config.json -> default."""
    env = os.environ.get("FS_" + key.upper())
    if env is not None and env != "":
        return _coerce_value(env, default)
    val = _load().get(key)
    return _coerce_value(val, default)


def get_app_config() -> dict[str, Any]:
    """Return full resolved app config merged with defaults."""
    with _LOCK:
        merged = dict(DEFAULT_APP_CONFIG)
        merged.update(_load())
        for k, d in DEFAULT_APP_CONFIG.items():
            merged[k] = cfg(k, d)
        return merged


def save_app_config(patch: dict[str, Any]) -> dict[str, Any]:
    """Validate, atomically save app_config.json, and refresh in-memory cache."""
    global _CONFIG_CACHE
    with _LOCK:
        cur = _read_json(APP_CONFIG_PATH)
        allowed = set(DEFAULT_APP_CONFIG.keys())
        for k, v in patch.items():
            if k not in allowed:
                continue
            if k in ("comfy_url", "llm_url"):
                if not isinstance(v, str):
                    raise ValueError(f"{k} must be a string")
                cur[k] = _validate_http_url(v, k)
            elif k in ("comfy_dir", "llm_dir", "output_dir"):
                if not isinstance(v, str):
                    raise ValueError(f"{k} must be a string")
                cur[k] = _validate_local_dir(v, k)
            elif k == "comfy_python":
                if not isinstance(v, str):
                    raise ValueError("comfy_python must be a string")
                cur[k] = _validate_optional_local_path(v, k)
            elif k == "vram_profile":
                if not isinstance(v, str):
                    raise ValueError("vram_profile must be a string")
                cur[k] = _validate_vram_profile(v)
            elif k == "comfy_extra_args":
                if not isinstance(v, str):
                    raise ValueError("comfy_extra_args must be a string")
                cur[k] = _validate_extra_args(v)
            elif k in ("llm_model", "llm_mmproj", "comfy_unet", "comfy_clip", "comfy_vae", "comfy_upscaler"):
                if not isinstance(v, str):
                    raise ValueError(f"{k} must be a string")
                cur[k] = _validate_llm_file(v, k)
            elif k in ("auto_start_comfy", "auto_start_llm"):
                cur[k] = _coerce_value(v, True)
            elif k == "history_limit":
                try:
                    cur[k] = max(0, int(v))
                except (TypeError, ValueError):
                    raise ValueError("history_limit must be a non-negative integer")
            elif k == "save_format":
                cur[k] = "webp" if str(v).lower() == "webp" else "png"
        _atomic_write_json(APP_CONFIG_PATH, cur)
        _CONFIG_CACHE = cur
        return get_app_config()


# ── Dynamic path & URL getters ───────────────────────────────────────────────

def comfy_dir() -> str:
    return resolve_path(str(cfg("comfy_dir", DEFAULT_APP_CONFIG["comfy_dir"])))


def comfy_python() -> str:
    raw = str(cfg("comfy_python", DEFAULT_APP_CONFIG["comfy_python"]) or "").strip()
    return resolve_path(raw) if raw else ""


def comfy_url() -> str:
    return str(cfg("comfy_url", DEFAULT_APP_CONFIG["comfy_url"])).rstrip("/")


def comfy_unet() -> str:
    val = str(cfg("comfy_unet", DEFAULT_APP_CONFIG["comfy_unet"]) or "").strip()
    return val or str(DEFAULT_APP_CONFIG["comfy_unet"])


def comfy_clip() -> str:
    val = str(cfg("comfy_clip", DEFAULT_APP_CONFIG["comfy_clip"]) or "").strip()
    return val or str(DEFAULT_APP_CONFIG["comfy_clip"])


def comfy_vae() -> str:
    val = str(cfg("comfy_vae", DEFAULT_APP_CONFIG["comfy_vae"]) or "").strip()
    return val or str(DEFAULT_APP_CONFIG["comfy_vae"])


def comfy_upscaler() -> str:
    val = str(cfg("comfy_upscaler", DEFAULT_APP_CONFIG["comfy_upscaler"]) or "").strip()
    return val or str(DEFAULT_APP_CONFIG["comfy_upscaler"])


def comfy_output() -> str:
    return os.path.join(comfy_dir(), "output")


def comfy_input() -> str:
    return os.path.join(comfy_dir(), "input")


def llm_dir() -> str:
    return resolve_path(str(cfg("llm_dir", DEFAULT_APP_CONFIG["llm_dir"])))


def llm_url() -> str:
    return str(cfg("llm_url", DEFAULT_APP_CONFIG["llm_url"])).rstrip("/")


def llm_model() -> str:
    val = str(cfg("llm_model", DEFAULT_APP_CONFIG["llm_model"]) or "").strip()
    return val or str(DEFAULT_APP_CONFIG["llm_model"])


def llm_mmproj() -> str:
    val = str(cfg("llm_mmproj", DEFAULT_APP_CONFIG["llm_mmproj"]) or "").strip()
    return val or str(DEFAULT_APP_CONFIG["llm_mmproj"])


def vram_profile() -> str:
    val = str(cfg("vram_profile", DEFAULT_APP_CONFIG["vram_profile"]) or "").strip().lower()
    return val if val in VRAM_PROFILES else "8gb"


def comfy_extra_args() -> str:
    return str(cfg("comfy_extra_args", DEFAULT_APP_CONFIG["comfy_extra_args"]) or "").strip()


def vram_profile_args(profile: str | None = None) -> tuple[list[str], int]:
    key = (profile if profile is not None else vram_profile()).strip().lower()
    flags, ngl = VRAM_PROFILES.get(key, VRAM_PROFILES["8gb"])
    return list(flags), ngl


def resolve_llm_file(ldir: str, filename_or_path: str) -> str:
    cleaned = str(filename_or_path or "").strip()
    if os.path.isabs(cleaned):
        return cleaned
    return os.path.join(ldir, "models", cleaned)


def resolve_comfy_python(cdir: str | None = None) -> str:
    """Resolve ComfyUI Python executable: explicit override -> portable/venv auto-detect -> app venv."""
    explicit = comfy_python()
    if explicit:
        return explicit

    base = Path(resolve_path(cdir) if cdir else comfy_dir())
    candidates = [
        base.parent / "python_embeded" / "python.exe",
        base / "python_embeded" / "python.exe",
        base / ".venv" / "Scripts" / "python.exe",
        base / "venv" / "Scripts" / "python.exe",
        ROOT_DIR / ".venv" / "Scripts" / "python.exe",
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)

    fallback = ROOT_DIR / ".venv" / "Scripts" / "python.exe"
    return str(fallback) if fallback.is_file() or not sys.executable else str(fallback)


def history_dir() -> str:
    return resolve_path(str(cfg("output_dir", DEFAULT_APP_CONFIG["output_dir"])))


def auto_start_comfy() -> bool:
    return bool(cfg("auto_start_comfy", True))


def auto_start_llm() -> bool:
    return bool(cfg("auto_start_llm", True))


def history_limit() -> int:
    return int(cfg("history_limit", 0))


def save_format() -> str:
    fmt = str(cfg("save_format", "png")).lower()
    return "webp" if fmt == "webp" else "png"


# ── UI settings v2 (ui_settings_v2.json) ─────────────────────────────────────

def _sanitize_ui_setting(key: str, val: Any, fallback: Any) -> Any:
    if key in ("auto_enhance", "upscale", "mask_crop"):
        return _coerce_value(val, fallback)
    if key == "upscale_method":
        s = str(val or "").strip().lower()
        return "ultrasharp" if s in ("ultrasharp", "4x-ultrasharp") else "lanczos"
    if key == "enhancer_mode":
        s = str(val or "").strip().lower()
        return s if s in ("strict", "balanced", "rich") else "balanced"
    if key == "resolution":
        s = str(val or "").strip().lower()
        if s in ("", "auto", "авто"):
            return "1024"
        if s == "original":
            return "original"
        try:
            n = max(256, min(2048, round(float(s) / 32) * 32))
            return str(n)
        except (TypeError, ValueError):
            return str(fallback)
    if key in ("model", "lora", "locale"):
        return str(val or "").strip() if val is not None else str(fallback)
    if key == "seed":
        try:
            iv = int(val)
            return iv if iv >= -1 else -1
        except (TypeError, ValueError):
            return int(fallback)
    if key == "steps":
        try:
            return max(1, min(100, int(val)))
        except (TypeError, ValueError):
            return int(fallback)
    if key == "denoise":
        try:
            return round(max(0.05, min(1.0, float(val))), 3)
        except (TypeError, ValueError):
            return float(fallback)
    if key == "cfg":
        try:
            return round(max(1.0, min(5.0, float(val))), 2)
        except (TypeError, ValueError):
            return float(fallback)
    if key == "lora_strength":
        try:
            return round(max(0.0, min(2.0, float(val))), 3)
        except (TypeError, ValueError):
            return float(fallback)
    if key == "feathering":
        try:
            return round(max(0.0, min(25.0, float(val))), 2)
        except (TypeError, ValueError):
            return float(fallback)
    if key == "pills":
        if isinstance(val, list):
            return [str(x).strip() for x in val if isinstance(x, (str, int)) and str(x).strip()]
        return list(fallback)
    if key == "sliders":
        if isinstance(val, dict):
            out: dict[str, float] = {}
            for sk, sv in val.items():
                try:
                    out[str(sk)] = float(sv)
                except (TypeError, ValueError):
                    continue
            return out
        return dict(fallback)
    return val


def load_ui_settings() -> dict[str, Any]:
    with _LOCK:
        merged = dict(DEFAULT_UI_SETTINGS)
        raw = _read_json(UI_SETTINGS_V2_PATH)
        for k, v in raw.items():
            if k in DEFAULT_UI_SETTINGS:
                merged[k] = _sanitize_ui_setting(k, v, DEFAULT_UI_SETTINGS[k])
        return merged


def save_ui_settings(patch: dict[str, Any]) -> dict[str, Any]:
    with _LOCK:
        cur = load_ui_settings()
        for k, v in patch.items():
            if k in DEFAULT_UI_SETTINGS:
                cur[k] = _sanitize_ui_setting(k, v, cur[k])
        _atomic_write_json(UI_SETTINGS_V2_PATH, cur)
        return cur


def reset_ui_settings() -> dict[str, Any]:
    with _LOCK:
        cur = dict(DEFAULT_UI_SETTINGS)
        _atomic_write_json(UI_SETTINGS_V2_PATH, cur)
        return cur
