# -*- coding: utf-8 -*-
"""NoFrame Studio — unified configuration (app_config.json) and UI settings (ui_settings_v2.json).

Thread-safe with RLock, atomic writes, and live reload_config().
Does NOT touch legacy ui_settings.json so legacy/gradio branch stays 100% compatible.
"""
from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import shlex
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
APP_CONFIG_PATH = ROOT_DIR / "app_config.json"
UI_SETTINGS_V2_PATH = ROOT_DIR / "ui_settings_v2.json"

_LOCK = threading.RLock()
_CONFIG_CACHE: dict[str, Any] | None = None

VRAM_PROFILES: dict[str, tuple[list[str], int]] = {
    "4gb": (["--cache-none", "--disable-cuda-malloc", "--disable-async-offload", "--disable-pinned-memory", "--reserve-vram", "0.6"], 0),
    "8gb": (["--cache-none", "--disable-cuda-malloc", "--disable-async-offload", "--disable-pinned-memory", "--reserve-vram", "2.5"], 6),
    "12gb": (["--reserve-vram", "1.5"], 16),
    "16gb+": ([], 99),
    "custom": ([], 6),
}

DEFAULT_APP_CONFIG: dict[str, Any] = {
    "comfy_dir": str(ROOT_DIR.parent / "ComfyUI"),
    "comfy_python": "",
    "comfy_url": "http://127.0.0.1:8188",
    "comfy_unet": "qwen-image-2.1-UC-int8_convrot.safetensors",
    "comfy_clip": "qwen3vl_8b_w4a8.safetensors",
    "comfy_vae": "qwen_image_2.1_vae_bf16.safetensors",
    "comfy_upscaler": "4x-UltraSharp.pth",
    "llm_dir": str(ROOT_DIR.parent / "llm"),
    "llm_url": "http://127.0.0.1:8081",
    "llm_model": "Huihui-Qwen3-VL-4B-Instruct-abliterated-Q4_K_M.gguf",
    "llm_mmproj": "mmproj-F16.gguf",
    "vram_profile": "8gb",
    "comfy_extra_args": "",
    "output_dir": str(ROOT_DIR / "history"),
    "auto_start_comfy": True,
    "auto_start_llm": True,
    "history_limit": 0,  # 0 = Unlimited until user picks a cap
    "save_format": "png",  # "png" | "webp"
    "sam_variant": "auto",  # "auto" | "sam2.1-base-plus" | "sam2.1-tiny" | "off"
    "sam_auto_unload": True,  # Free SAM 2.1 RAM when idle or starting a generation
    "download_speed_limit_mbps": 0,  # 0 = Unlimited, 1..500 = MB/s cap
}

DEFAULT_UI_SETTINGS: dict[str, Any] = {
    "auto_enhance": False,
    "enhancer_mode": "balanced",
    "upscale": False,
    "upscale_method": "lanczos",
    "model": "uc_int8",
    "lora": "",
    "lora_strength": 0.7,
    "resolution": "1024",
    "aspect_ratio": "1:1",
    "custom_width": 1024,
    "custom_height": 1024,
    "seed": -1,
    "steps": 25,
    "cfg": 1.0,
    "denoise": 1.0,
    "feathering": 2.0,
    "mask_crop": False,
    "pills": [],
    "sliders": {},
    "locale": "en",
    "ui_surface": "obsidian",
    "ui_accent": "olive",
    "ui_header": "standard",
}


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text to `path` with fsync and Windows PermissionError retries."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(8):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt >= 7:
                    raise
                time.sleep(0.03 * (attempt + 1))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


_CONFIG_LOAD_OK = False


def _read_json_checked_reason(path: Path) -> tuple[dict[str, Any], bool, str]:
    if not path.is_file():
        return {}, True, ""
    for attempt in range(5):
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data, True, ""
                return {}, False, "corrupt"
        except PermissionError:
            if attempt < 4:
                time.sleep(0.03 * (attempt + 1))
                continue
            return {}, False, "locked"
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}, False, "corrupt"
        except Exception:
            return {}, False, "error"
    return {}, False, "locked"


def _read_json_checked(path: Path) -> tuple[dict[str, Any], bool]:
    data, ok, _ = _read_json_checked_reason(path)
    return data, ok


def _read_json(path: Path) -> dict[str, Any]:
    return _read_json_checked(path)[0]


def reload_config() -> dict[str, Any]:
    """Force-reload app_config.json from disk without poisoning cache on transient read errors."""
    global _CONFIG_CACHE, _CONFIG_LOAD_OK
    with _LOCK:
        data, ok = _read_json_checked(APP_CONFIG_PATH)
        if not ok and APP_CONFIG_PATH.is_file() and _CONFIG_CACHE is not None:
            _CONFIG_LOAD_OK = False
            return dict(_CONFIG_CACHE)
        _CONFIG_CACHE = data
        _CONFIG_LOAD_OK = ok
        return dict(_CONFIG_CACHE)


def _load() -> dict[str, Any]:
    global _CONFIG_CACHE, _CONFIG_LOAD_OK
    with _LOCK:
        if _CONFIG_CACHE is None:
            data, ok = _read_json_checked(APP_CONFIG_PATH)
            if not ok and APP_CONFIG_PATH.is_file():
                # Transient read error: do not poison cache permanently with {}
                return {}
            _CONFIG_CACHE = data
            _CONFIG_LOAD_OK = ok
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
        if isinstance(val, bool):
            return default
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
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip()
    if (
        scheme not in ("http", "https")
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"{field} must be a valid http:// or https:// base URL without path, query, or credentials")
    _ = parsed.port  # raises ValueError if port is invalid/out of range
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_link_local or ip.is_unspecified:
            raise ValueError(f"{field} cannot target link-local or unspecified IP addresses")
    except ValueError as exc:
        if "link-local" in str(exc):
            raise
    return f"{scheme}://{parsed.netloc}"


_WIN_FORBIDDEN_CHARS = set(':<>"|?*')
_WIN_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _is_unc_path(raw: str) -> bool:
    return len(raw) >= 2 and raw[0] in ("\\", "/") and raw[1] in ("\\", "/")


def _is_drive_relative(raw: str) -> bool:
    return len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":" and (len(raw) == 2 or raw[2] not in ("\\", "/"))


def _is_root_relative(raw: str) -> bool:
    return bool(raw) and raw[0] in ("\\", "/") and not _is_unc_path(raw)


_PYTHON_EXE_RX = re.compile(r"^python(?:3(?:\.\d+)?)?(?:\.exe)?$", re.IGNORECASE)


def _validate_local_dir(raw: str, field: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"{field} cannot be empty")
    if (
        any(ord(ch) < 32 for ch in cleaned)
        or _is_unc_path(cleaned)
        or _is_drive_relative(cleaned)
        or _is_root_relative(cleaned)
    ):
        raise ValueError(f"{field} cannot be a network UNC, root-relative, or drive-relative path")
    return cleaned


def _validate_optional_local_path(raw: str, field: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if (
        any(ord(ch) < 32 for ch in cleaned)
        or _is_unc_path(cleaned)
        or _is_drive_relative(cleaned)
        or _is_root_relative(cleaned)
    ):
        raise ValueError(f"{field} cannot be a network UNC, root-relative, or drive-relative path")
    return cleaned


def _validate_comfy_python(raw: str) -> str:
    cleaned = _validate_optional_local_path(raw, "comfy_python")
    if not cleaned:
        return ""
    base = os.path.basename(cleaned.replace("\\", "/"))
    if not _PYTHON_EXE_RX.fullmatch(base):
        raise ValueError("comfy_python must point to a python executable (e.g. python.exe)")
    return cleaned


def _validate_comfy_model_file(raw: str, field: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"{field} cannot be empty")
    if _is_unc_path(cleaned) or os.path.isabs(cleaned) or _is_drive_relative(cleaned) or _is_root_relative(cleaned):
        raise ValueError(f"{field} must be a relative model path inside ComfyUI models")
    if any(ord(ch) < 32 or ch in _WIN_FORBIDDEN_CHARS for ch in cleaned):
        raise ValueError(f"{field} contains invalid or forbidden characters")
    parts = cleaned.replace("\\", "/").split("/")
    if ".." in parts or any(not seg for seg in parts):
        raise ValueError(f"{field} cannot contain '..' or empty path segments")
    for seg in parts:
        if seg.endswith((".", " ")):
            raise ValueError(f"{field} contains a path segment ending with a dot or space")
        stem = seg.split(".", 1)[0].upper()
        if stem in _WIN_RESERVED_NAMES:
            raise ValueError(f"{field} uses a reserved Windows device name: {stem}")
    if field == "comfy_unet" and cleaned.lower().endswith(".gguf"):
        raise ValueError("comfy_unet does not support .gguf files yet (use .safetensors or .ckpt)")
    return cleaned


def _validate_llm_file(raw: str, field: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError(f"{field} cannot be empty")
    if _is_unc_path(cleaned) or _is_drive_relative(cleaned) or _is_root_relative(cleaned):
        raise ValueError(f"{field} cannot be a network UNC, drive-relative, or root-relative path")
    if any(ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"{field} contains invalid control characters")
    parts = cleaned.replace("\\", "/").split("/")
    if ".." in parts:
        raise ValueError(f"{field} cannot contain '..' path segments")
    rest = cleaned[3:] if (len(cleaned) >= 3 and cleaned[0].isalpha() and cleaned[1] == ":" and cleaned[2] in ("\\", "/")) else cleaned
    if any(ch in _WIN_FORBIDDEN_CHARS for ch in rest):
        raise ValueError(f"{field} contains forbidden characters")
    return cleaned


def _validate_vram_profile(raw: str) -> str:
    cleaned = raw.strip().lower()
    if cleaned not in VRAM_PROFILES:
        allowed = ", ".join(VRAM_PROFILES.keys())
        raise ValueError(f"vram_profile must be one of: {allowed}")
    return cleaned


_SAM_VARIANTS = ("auto", "sam2.1-base-plus", "sam2.1-tiny", "off")


def _validate_sam_variant(raw: str) -> str:
    cleaned = raw.strip().lower().replace("_", "-")
    if cleaned not in _SAM_VARIANTS:
        allowed = ", ".join(_SAM_VARIANTS)
        raise ValueError(f"sam_variant must be one of: {allowed}")
    return cleaned


_SENSITIVE_SUBPROC_ENV_KEYS = ("FS_TRAY_TOKEN", "FS_TRAY_PORT", "FS_LLM_API_KEY", "LLAMA_API_KEY")


def sanitized_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of os.environ without tray/LLM secrets, optionally adding extra entries."""
    env = {k: v for k, v in os.environ.items() if k not in _SENSITIVE_SUBPROC_ENV_KEYS}
    if extra:
        env.update(extra)
    return env


def _validate_extra_args(raw: str) -> str:
    cleaned = raw.strip()
    if any(ord(ch) < 32 for ch in cleaned):
        raise ValueError("comfy_extra_args cannot contain control characters")
    if len(cleaned) > 500:
        raise ValueError("comfy_extra_args cannot exceed 500 characters")
    if cleaned:
        try:
            tokens = shlex.split(cleaned, posix=False)
        except ValueError as exc:
            raise ValueError(f"Invalid comfy_extra_args: {exc}") from exc
        managed_flags = ("--port", "--listen", "--enable-cors-header")
        for tok in tokens:
            flag = tok.strip("\"'").lower()
            flag_name = flag.split("=", 1)[0]
            if flag_name in managed_flags or (
                len(flag_name) >= 4
                and flag_name.startswith("--")
                and any(b.startswith(flag_name) for b in managed_flags)
            ):
                raise ValueError(f"Flag {tok!r} is managed by NoFrame Studio and not allowed in comfy_extra_args")
    return cleaned


def resolve_path(raw: str) -> str:
    """Resolve a configured local path, interpreting relative paths relative to ROOT_DIR."""
    cleaned = str(raw or "").strip()
    if not cleaned or _is_unc_path(cleaned) or _is_drive_relative(cleaned) or _is_root_relative(cleaned):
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


def _read_existing_app_config() -> dict[str, Any]:
    if not APP_CONFIG_PATH.is_file():
        return {}
    for attempt in range(5):
        try:
            with open(APP_CONFIG_PATH, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except PermissionError:
            if attempt < 4:
                time.sleep(0.03 * (attempt + 1))
                continue
            if _CONFIG_CACHE is not None and _CONFIG_LOAD_OK:
                return dict(_CONFIG_CACHE)
            raise
        except Exception as exc:
            if _CONFIG_CACHE is not None and _CONFIG_LOAD_OK:
                return dict(_CONFIG_CACHE)
            raise ValueError(f"Existing {APP_CONFIG_PATH.name} could not be parsed: {exc}") from exc
    return {}


def save_app_config(patch: dict[str, Any]) -> dict[str, Any]:
    """Validate, atomically save app_config.json, and refresh in-memory cache."""
    global _CONFIG_CACHE, _CONFIG_LOAD_OK
    with _LOCK:
        cur = _read_existing_app_config()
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
                cur[k] = _validate_comfy_python(v)
            elif k == "vram_profile":
                if not isinstance(v, str):
                    raise ValueError("vram_profile must be a string")
                cur[k] = _validate_vram_profile(v)
            elif k == "comfy_extra_args":
                if not isinstance(v, str):
                    raise ValueError("comfy_extra_args must be a string")
                cur[k] = _validate_extra_args(v)
            elif k in ("comfy_unet", "comfy_clip", "comfy_vae", "comfy_upscaler"):
                if not isinstance(v, str):
                    raise ValueError(f"{k} must be a string")
                cur[k] = _validate_comfy_model_file(v, k)
            elif k in ("llm_model", "llm_mmproj"):
                if not isinstance(v, str):
                    raise ValueError(f"{k} must be a string")
                cur[k] = _validate_llm_file(v, k)
            elif k in ("auto_start_comfy", "auto_start_llm", "sam_auto_unload"):
                cur[k] = _coerce_value(v, True)
            elif k == "history_limit":
                if isinstance(v, bool):
                    raise ValueError("history_limit must be a non-negative integer")
                try:
                    iv = int(v)
                except (TypeError, ValueError, OverflowError):
                    raise ValueError("history_limit must be a non-negative integer")
                if iv < 0:
                    raise ValueError("history_limit must be a non-negative integer")
                cur[k] = iv
            elif k == "save_format":
                cur[k] = "webp" if str(v).lower() == "webp" else "png"
            elif k == "sam_variant":
                if not isinstance(v, str):
                    raise ValueError("sam_variant must be a string")
                cur[k] = _validate_sam_variant(v)
            elif k == "download_speed_limit_mbps":
                if isinstance(v, bool):
                    raise ValueError("download_speed_limit_mbps must be an integer between 0 and 500")
                if isinstance(v, str) and v.strip().lower() in ("", "auto"):
                    iv = 0
                else:
                    try:
                        iv = int(v)
                    except (TypeError, ValueError, OverflowError):
                        raise ValueError("download_speed_limit_mbps must be an integer between 0 and 500")
                if iv < 0 or iv > 500:
                    raise ValueError("download_speed_limit_mbps must be an integer between 0 and 500")
                cur[k] = iv
        _atomic_write_json(APP_CONFIG_PATH, cur)
        _CONFIG_CACHE = cur
        _CONFIG_LOAD_OK = True
        return get_app_config()


# ── Dynamic path & URL getters ───────────────────────────────────────────────

def comfy_dir() -> str:
    return resolve_path(str(cfg("comfy_dir", DEFAULT_APP_CONFIG["comfy_dir"]))) or resolve_path(DEFAULT_APP_CONFIG["comfy_dir"])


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


COMFY_REQUIRED_MODEL_FOLDERS: dict[str, tuple[str, ...]] = {
    "unet": ("models/diffusion_models", "models/unet"),
    "clip": ("models/text_encoders", "models/clip"),
    "vae": ("models/vae",),
}


def _is_nonempty_file(path: str) -> bool:
    try:
        return bool(path) and os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def find_comfy_model_file(
    base_dir: str,
    rel_folders: tuple[str, ...],
    filename: str,
    *,
    recursive: bool = False,
) -> str | None:
    """Locate a non-empty ComfyUI model file by its exact relative path under rel_folders."""
    if not base_dir or not filename or not os.path.isdir(base_dir):
        return None
    norm_name = filename.replace("\\", "/").lstrip("/")
    target = os.path.basename(norm_name).lower()
    for rel in rel_folders:
        folder = os.path.join(base_dir, rel)
        if not os.path.isdir(folder):
            continue
        direct = os.path.join(folder, norm_name.replace("/", os.sep))
        if _is_nonempty_file(direct):
            return direct
        if recursive:
            try:
                for root, _dirs, files in os.walk(folder):
                    for fname in files:
                        if fname.lower() == target:
                            cand = os.path.join(root, fname)
                            if _is_nonempty_file(cand):
                                return cand
            except OSError:
                continue
    return None


def missing_comfy_models(cdir: str) -> list[str]:
    """Return slot keys ('unet', 'clip', 'vae') whose configured file is not found or empty."""
    missing: list[str] = []
    for slot, fname in (("unet", comfy_unet()), ("clip", comfy_clip()), ("vae", comfy_vae())):
        cleaned = (fname or "").strip()
        if not cleaned:
            missing.append(slot)
            continue
        if os.path.isabs(cleaned):
            if not _is_nonempty_file(cleaned):
                missing.append(slot)
            continue
        if not find_comfy_model_file(cdir, COMFY_REQUIRED_MODEL_FOLDERS[slot], cleaned):
            missing.append(slot)
    return missing


def comfy_upscaler() -> str:
    val = str(cfg("comfy_upscaler", DEFAULT_APP_CONFIG["comfy_upscaler"]) or "").strip()
    return val or str(DEFAULT_APP_CONFIG["comfy_upscaler"])


def comfy_output() -> str:
    return os.path.join(comfy_dir(), "output")


def comfy_input() -> str:
    return os.path.join(comfy_dir(), "input")


def llm_dir() -> str:
    return resolve_path(str(cfg("llm_dir", DEFAULT_APP_CONFIG["llm_dir"]))) or resolve_path(DEFAULT_APP_CONFIG["llm_dir"])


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


def system_ram_gb() -> float:
    """Return total physical system RAM in GiB (0.0 if unavailable)."""
    if sys.platform == "win32":
        try:
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return round(stat.ullTotalPhys / float(1024**3), 2)
        except Exception:
            pass
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        if pages > 0 and page_size > 0:
            return round((pages * page_size) / float(1024**3), 2)
    except Exception:
        pass
    return 0.0


def vram_profile_args(
    profile: str | None = None,
    *,
    adaptive: bool = False,
    total_ram_gb: float | None = None,
    llm_active: bool | None = None,
) -> tuple[list[str], int]:
    """Return (comfy_flags, llm_ngl) for the VRAM profile.

    When adaptive=True on the '8gb' profile:
      - Keeps full conservative flags on <= 16-24 GB RAM systems to prevent OOM.
      - On >= 28 GB RAM systems, drops --cache-none/--disable-cuda-malloc/--disable-async-offload/
        --disable-pinned-memory so ComfyUI 0.47 DynamicVRAM caches weights in RAM (~20% faster).
      - Uses dynamic --reserve-vram: 1.0 GB when LLM sidecar is disabled/offline, 2.5 GB when active.
    """
    key = (profile if profile is not None else vram_profile()).strip().lower()
    flags, ngl = VRAM_PROFILES.get(key, VRAM_PROFILES["8gb"])
    out_flags = list(flags)
    if adaptive and key == "8gb":
        ram = system_ram_gb() if total_ram_gb is None else float(total_ram_gb)
        llm_on = auto_start_llm() if llm_active is None else bool(llm_active)
        if ram >= 28.0:
            drop = {
                "--cache-none",
                "--disable-cuda-malloc",
                "--disable-async-offload",
                "--disable-pinned-memory",
            }
            out_flags = [f for f in out_flags if f not in drop]
        reserve_val = "2.5" if llm_on else "1.0"
        if "--reserve-vram" in out_flags:
            idx = out_flags.index("--reserve-vram")
            if idx + 1 < len(out_flags):
                out_flags[idx + 1] = reserve_val
        else:
            out_flags.extend(["--reserve-vram", reserve_val])
    return out_flags, ngl


def resolve_llm_file(ldir: str, filename_or_path: str) -> str:
    cleaned = str(filename_or_path or "").strip()
    if not cleaned or _is_unc_path(cleaned) or _is_drive_relative(cleaned) or _is_root_relative(cleaned):
        return ""
    if os.path.isabs(cleaned):
        return cleaned
    return os.path.join(ldir, "models", cleaned)


def resolve_comfy_python(
    cdir: str | None = None,
    *,
    use_override: bool = True,
    allow_app_fallback: bool = True,
) -> str:
    """Resolve ComfyUI Python executable: explicit override -> portable/venv auto-detect -> app venv."""
    explicit = comfy_python() if use_override else ""
    if explicit:
        return explicit

    base = Path(resolve_path(cdir) if cdir else comfy_dir())
    candidates = [
        base.parent / "python_embeded" / "python.exe",
        base / "python_embeded" / "python.exe",
        base / ".venv" / "Scripts" / "python.exe",
        base / "venv" / "Scripts" / "python.exe",
    ]
    if allow_app_fallback:
        candidates.append(ROOT_DIR / ".venv" / "Scripts" / "python.exe")
    for cand in candidates:
        if cand.is_file():
            return str(cand)

    if not allow_app_fallback:
        return ""
    fallback = ROOT_DIR / ".venv" / "Scripts" / "python.exe"
    return str(fallback) if fallback.is_file() or not sys.executable else sys.executable


def history_dir() -> str:
    return resolve_path(str(cfg("output_dir", DEFAULT_APP_CONFIG["output_dir"]))) or resolve_path(DEFAULT_APP_CONFIG["output_dir"])


def auto_start_comfy() -> bool:
    return bool(cfg("auto_start_comfy", True))


def auto_start_llm() -> bool:
    return bool(cfg("auto_start_llm", True))


def history_limit() -> int:
    return int(cfg("history_limit", 0))


def save_format() -> str:
    fmt = str(cfg("save_format", "png")).lower()
    return "webp" if fmt == "webp" else "png"


def download_speed_limit_mbps() -> int:
    try:
        val = int(cfg("download_speed_limit_mbps", 0))
    except (TypeError, ValueError):
        return 0
    return max(0, min(500, val))


def sam_variant() -> str:
    val = str(cfg("sam_variant", "auto") or "auto").strip().lower().replace("_", "-")
    return val if val in _SAM_VARIANTS else "auto"


def sam_auto_unload() -> bool:
    return bool(cfg("sam_auto_unload", True))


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
            fv = float(s)
            if not math.isfinite(fv):
                return str(fallback)
            n = max(256, min(2048, round(fv / 32) * 32))
            return str(n)
        except (TypeError, ValueError, OverflowError):
            return str(fallback)
    if key == "aspect_ratio":
        from fs.core import aspect as aspect_mod
        return aspect_mod.normalize_aspect_ratio(val)
    if key in ("custom_width", "custom_height"):
        from fs.core import aspect as aspect_mod
        return aspect_mod.normalize_custom_side(val, int(fallback))
    if key in ("model", "lora", "locale"):
        return str(val or "").strip() if val is not None else str(fallback)
    if key == "ui_surface":
        s = str(val or "").strip().lower()
        return s if s in ("obsidian", "graphite", "daylight", "paper") else "obsidian"
    if key == "ui_header":
        return "compact" if str(val or "").strip().lower() == "compact" else "standard"
    if key == "ui_accent":
        s = str(val or "").strip().lower()
        if s in ("olive", "sky", "amber", "lavender", "coral", "mono") or re.fullmatch(r"#[0-9a-f]{6}", s):
            return s
        return "olive"
    if key == "seed":
        if isinstance(val, bool):
            return int(fallback)
        try:
            iv = int(val)
            return iv if iv >= -1 else -1
        except (TypeError, ValueError, OverflowError):
            return int(fallback)
    if key == "steps":
        if isinstance(val, bool):
            return int(fallback)
        try:
            return max(1, min(100, int(val)))
        except (TypeError, ValueError, OverflowError):
            return int(fallback)
    for fkey, lo, hi, digits in (
        ("denoise", 0.05, 1.0, 3),
        ("cfg", 1.0, 5.0, 2),
        ("lora_strength", 0.0, 2.0, 3),
        ("feathering", 0.0, 25.0, 2),
    ):
        if key == fkey:
            if isinstance(val, bool):
                return float(fallback)
            try:
                fv = float(val)
                if not math.isfinite(fv):
                    return float(fallback)
                return round(max(lo, min(hi, fv)), digits)
            except (TypeError, ValueError, OverflowError):
                return float(fallback)
    if key == "pills":
        if isinstance(val, list):
            return [str(x).strip() for x in val if isinstance(x, (str, int)) and not isinstance(x, bool) and str(x).strip()]
        return list(fallback)
    if key == "sliders":
        if isinstance(val, dict):
            out: dict[str, float] = {}
            for sk, sv in val.items():
                if isinstance(sv, bool):
                    continue
                try:
                    fv = float(sv)
                    if math.isfinite(fv):
                        out[str(sk)] = fv
                except (TypeError, ValueError, OverflowError):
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
        if UI_SETTINGS_V2_PATH.is_file():
            raw, ok, reason = _read_json_checked_reason(UI_SETTINGS_V2_PATH)
            if not ok:
                if reason == "corrupt":
                    bak_path = UI_SETTINGS_V2_PATH.with_name(f"{UI_SETTINGS_V2_PATH.name}.bak")
                    try:
                        os.replace(UI_SETTINGS_V2_PATH, bak_path)
                    except OSError:
                        pass
                    raw = {}
                else:
                    raise OSError("ui_settings_v2.json is temporarily unreadable")
        else:
            raw = {}
        cur = dict(DEFAULT_UI_SETTINGS)
        for k, v in raw.items():
            if k in DEFAULT_UI_SETTINGS:
                cur[k] = _sanitize_ui_setting(k, v, DEFAULT_UI_SETTINGS[k])
        for k, v in patch.items():
            if k in DEFAULT_UI_SETTINGS:
                cur[k] = _sanitize_ui_setting(k, v, cur[k])
        _atomic_write_json(UI_SETTINGS_V2_PATH, cur)
        return cur


def reset_ui_settings() -> dict[str, Any]:
    with _LOCK:
        cur = dict(DEFAULT_UI_SETTINGS)
        if UI_SETTINGS_V2_PATH.is_file():
            raw, ok = _read_json_checked(UI_SETTINGS_V2_PATH)
            if ok:
                for k in ("locale", "ui_surface", "ui_accent", "ui_header"):
                    if k in raw:
                        cur[k] = _sanitize_ui_setting(k, raw[k], DEFAULT_UI_SETTINGS[k])
        _atomic_write_json(UI_SETTINGS_V2_PATH, cur)
        return cur


def reset_session_ui_settings() -> dict[str, Any]:
    """Reset per-session fields (seed, pills, sliders) on server restart, preserving user preferences."""
    with _LOCK:
        if not UI_SETTINGS_V2_PATH.is_file():
            return load_ui_settings()
        cur = load_ui_settings()
        if cur.get("seed", -1) == -1 and not cur.get("pills") and not cur.get("sliders"):
            return cur
        return save_ui_settings({"seed": -1, "pills": [], "sliders": {}})
