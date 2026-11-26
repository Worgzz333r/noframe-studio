# -*- coding: utf-8 -*-
"""NoFrame Studio — unified configuration (app_config.json) and UI settings (ui_settings_v2.json).

Thread-safe with RLock, atomic writes, and live reload_config().
Does NOT touch legacy ui_settings.json so legacy/gradio branch stays 100% compatible.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
APP_CONFIG_PATH = ROOT_DIR / "app_config.json"
UI_SETTINGS_V2_PATH = ROOT_DIR / "ui_settings_v2.json"

_LOCK = threading.RLock()
_CONFIG_CACHE: dict[str, Any] | None = None

DEFAULT_APP_CONFIG: dict[str, Any] = {
    "comfy_dir": r"D:\AI\ComfyUI",
    "comfy_url": "http://127.0.0.1:8188",
    "llm_dir": r"D:\AI\llm",
    "llm_url": "http://127.0.0.1:8081",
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
    return str(cfg("comfy_dir", DEFAULT_APP_CONFIG["comfy_dir"]))


def comfy_url() -> str:
    return str(cfg("comfy_url", DEFAULT_APP_CONFIG["comfy_url"])).rstrip("/")


def comfy_output() -> str:
    return os.path.join(comfy_dir(), "output")


def comfy_input() -> str:
    return os.path.join(comfy_dir(), "input")


def llm_dir() -> str:
    return str(cfg("llm_dir", DEFAULT_APP_CONFIG["llm_dir"]))


def llm_url() -> str:
    return str(cfg("llm_url", DEFAULT_APP_CONFIG["llm_url"])).rstrip("/")


def history_dir() -> str:
    return str(cfg("output_dir", DEFAULT_APP_CONFIG["output_dir"]))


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
