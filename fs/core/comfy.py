# -*- coding: utf-8 -*-
"""NoFrame Studio — ComfyUI HTTP client, GPU/VRAM stats (zero torch), and Qwen workflow builder."""
from __future__ import annotations

import json
import math
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from fs.core import config as cfg

QWEN_UNET_UC_INT8 = "qwen-image-2.1-UC-int8_convrot.safetensors"
QWEN_CLIP = "qwen3vl_8b_w4a8.safetensors"
QWEN_VAE = "qwen_image_2.1_vae_bf16.safetensors"
QWEN_TURBO_SIGMAS = "1.0, 0.978453, 0.95418, 0.926626, 0.89508, 0.845148, 0.704534, 0.414568, 0"
_TURBO_LORA_RE = re.compile(
    r"(?:^|[\s._/\-])(turbo|lightning|lcm|hyper|4step|8step|step8|step4)(?:$|[\s._/\-])",
    re.IGNORECASE,
)


def is_turbo_lora(lora_name: str | None) -> bool:
    """Return True if a LoRA filename indicates a distilled/turbo step-reduction LoRA."""
    s = str(lora_name or "").strip()
    return bool(s and _TURBO_LORA_RE.search(s))


def compute_continuous_flux2_sigmas(steps: int, width: int, height: int) -> str:
    """Compute Flux2Scheduler sigmas using continuous empirical mu above seq_len=4300.

    ComfyUI's built-in Flux2Scheduler switches to a discontinuous mu branch when
    image_seq_len > 4300 (~1.1 MP). Extending the continuous linear interpolation
    of m_10 and m_200 preserves the intended step-count schedule at higher resolutions.
    """
    n = max(1, int(steps))
    seq_len = round((int(width) * int(height)) / 256.0)
    a1, b1 = 8.73809524e-05, 1.89833333
    a2, b2 = 0.00016927, 0.45666666
    m_200 = a2 * seq_len + b2
    m_10 = a1 * seq_len + b1
    a = (m_200 - m_10) / 190.0
    b = m_200 - 200.0 * a
    mu = float(a * n + b)
    exp_mu = math.exp(mu)
    vals: list[str] = []
    for i in range(n + 1):
        t = 1.0 - (i / float(n))
        if t <= 0.0:
            s = 0.0
        elif t >= 1.0:
            s = 1.0
        else:
            s = exp_mu / (exp_mu + (1.0 / t - 1.0))
        vals.append(f"{s:.6f}".rstrip("0").rstrip(".") or "0")
    return ", ".join(vals)

# Explicit map of every node ID emitted by build_qwen_workflow() -> human phase for WS progress.
# Covered by golden test in tests/test_workflow.py.
NODE_PHASES: dict[str, str] = {
    "1": "Loading model",
    "2": "Loading model",
    "3": "Loading model",
    "3b": "Loading model",
    "4": "Loading model",
    "10": "Encoding prompt & refs",
    "11": "Encoding prompt & refs",
    "12": "Encoding prompt & refs",
    "15": "Encoding prompt & refs",
    "16": "Encoding prompt & refs",
    "17": "Encoding prompt & refs",
    "20": "Encoding prompt & refs",
    "20n": "Encoding prompt & refs",
    "25": "Encoding prompt & refs",
    "26": "Encoding prompt & refs",
    "27": "Encoding prompt & refs",
    "30": "Encoding prompt & refs",
    "31": "Encoding prompt & refs",
    "32": "Encoding prompt & refs",
    "33": "Encoding prompt & refs",
    "34": "Encoding prompt & refs",
    "35": "Encoding prompt & refs",
    "36": "Encoding prompt & refs",
    "50": "Encoding prompt & refs",
    "51": "Encoding prompt & refs",
    "52": "Encoding prompt & refs",
    "53": "Encoding prompt & refs",
    "54": "Encoding prompt & refs",
    "55": "Encoding prompt & refs",
    "60": "Encoding prompt & refs",
    "61": "Sampling",
    "62": "Sampling",
    "63": "Sampling",
    "64": "Sampling",
    "21": "Sampling",
    "22": "Decoding latent",
    "40": "Decoding latent",
    "41": "Upscaling",
    "42": "Upscaling",
    "43": "Upscaling",
    "23": "Saving result",
    "24": "Saving result",
}


def llm_auth_headers(url: str | None = None) -> dict[str, str]:
    """Return Bearer auth header for the local llama-server sidecar only."""
    key = (os.environ.get("FS_LLM_API_KEY") or os.environ.get("LLAMA_API_KEY") or "").strip()
    if not key:
        return {}
    if url:
        try:
            host = (urllib.parse.urlparse(url).hostname or "").lower()
            if host not in ("127.0.0.1", "localhost", "::1"):
                return {}
        except Exception:
            return {}
    return {"Authorization": f"Bearer {key}"}


def build_llm_server_cmd(
    exe: str,
    model_path: str,
    mmproj_path: str,
    *,
    ngl: int,
    profile: str,
    llm_port: int | str,
    ui_port: int | str,
) -> list[str]:
    """Build hardened llama-server.exe command line shared by fs_tray and enhancer."""
    ctx_tokens = "6144" if profile == "4gb" else "8192"
    cmd = [
        exe,
        "-m",
        model_path,
        "--mmproj",
        mmproj_path,
        "-ngl",
        str(ngl),
    ]
    if ngl <= 6 or profile in ("4gb", "8gb"):
        cmd.append("--no-mmproj-offload")
    cmd.extend([
        "--host",
        "127.0.0.1",
        "--port",
        str(llm_port),
        "--no-webui",
        "--no-slots",
        "--no-cors-credentials",
        "--cors-origins",
        f"http://127.0.0.1:{ui_port}",
        "-np",
        "1",
        "-c",
        ctx_tokens,
    ])
    return cmd


_ORIG_URLOPEN = urllib.request.urlopen
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def open_url(req_or_url: str | urllib.request.Request, timeout: float = 30.0):
    """Open HTTP URLs, bypassing Windows system proxies for loopback hosts while honoring patched urlopen."""
    if urllib.request.urlopen is not _ORIG_URLOPEN:
        return urllib.request.urlopen(req_or_url, timeout=timeout)
    raw_url = req_or_url.full_url if isinstance(req_or_url, urllib.request.Request) else str(req_or_url)
    host = (urllib.parse.urlparse(raw_url).hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        return _LOOPBACK_OPENER.open(req_or_url, timeout=timeout)
    return urllib.request.urlopen(req_or_url, timeout=timeout)


def api(
    url: str,
    data: dict[str, Any] | None = None,
    timeout: float = 30.0,
    headers: dict[str, str] | None = None,
) -> Any:
    req_headers: dict[str, str] = {}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode("utf-8") if data is not None else None,
        headers=req_headers,
    )
    with open_url(req, timeout=timeout) as r:
        raw = r.read()
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))


def check_comfy_online(base_url: str | None = None, timeout: float = 1.5) -> bool:
    url = (base_url or cfg.comfy_url()).rstrip("/")
    try:
        with open_url(f"{url}/queue", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def check_llm_online(base_url: str | None = None, timeout: float = 1.5) -> bool:
    url = (base_url or cfg.llm_url()).rstrip("/")
    try:
        with open_url(f"{url}/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _clean_llm_model_name(raw: str) -> str:
    """Turn a GGUF path or OpenAI model id into a concise UI display name."""
    s = (raw or "").strip().replace("\\", "/")
    if "/" in s:
        s = s.rsplit("/", 1)[-1]
    s = re.sub(r"\.(gguf|safetensors|bin|pt)$", "", s, flags=re.IGNORECASE)
    # Strip trailing quantization tags like -Q4_K_M, _IQ4_XS, -FP16, -BF16
    s = re.sub(r"[-_](?:I?Q\d+(?:_[A-Z0-9]+)*|F(?:P)?16|BF16|F32)$", "", s, flags=re.IGNORECASE)
    return s.strip()


def get_llm_model_name(base_url: str | None = None, timeout: float = 1.5) -> str:
    """Query OpenAI-compatible /v1/models on the LLM sidecar and return a clean model name."""
    url = (base_url or cfg.llm_url()).rstrip("/")
    try:
        out = api(f"{url}/v1/models", timeout=timeout, headers=llm_auth_headers(url))
        if not isinstance(out, dict):
            return ""
        raw = ""
        data = out.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            raw = str(data[0].get("id") or "")
        if not raw:
            models = out.get("models")
            if isinstance(models, list) and models and isinstance(models[0], dict):
                raw = str(models[0].get("name") or models[0].get("model") or "")
        return _clean_llm_model_name(raw)
    except Exception:
        return ""


def _vram_from_comfy(base_url: str | None = None, timeout: float = 1.5) -> dict[str, Any] | None:
    url = (base_url or cfg.comfy_url()).rstrip("/")
    try:
        stats = api(f"{url}/system_stats", timeout=timeout)
        devices = stats.get("devices") or []
        if not devices:
            return None
        dev = devices[0]
        total_b = float(dev.get("vram_total") or 0)
        free_b = float(dev.get("vram_free") or 0)
        if total_b <= 0:
            return None
        used_b = max(0.0, total_b - free_b)
        raw_name = str(dev.get("name") or "GPU")
        # ComfyUI often formats as "cuda:0 NVIDIA GeForce RTX 4060 : cudaMallocAsync"
        clean_name = raw_name.split(":", 1)[-1].strip() if raw_name.startswith("cuda:") else raw_name
        if " : " in clean_name:
            clean_name = clean_name.split(" : ", 1)[0].strip()
        if clean_name.startswith("0 "):
            clean_name = clean_name[2:].strip()
        total_gb = round(total_b / (1024 ** 3), 2)
        used_gb = round(used_b / (1024 ** 3), 2)
        pct = round((used_b / total_b) * 100) if total_b > 0 else 0
        return {
            "gpu_name": clean_name or "GPU",
            "vram_used_gb": used_gb,
            "vram_total_gb": total_gb,
            "vram_pct": pct,
        }
    except Exception:
        return None


_NVIDIA_SMI_TTL_S = 60.0
_nvidia_smi_cache: tuple[float, dict[str, Any]] | None = None
_nvidia_smi_lock = threading.Lock()


def _vram_from_nvidia_smi(timeout: float = 2.0) -> dict[str, Any] | None:
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            timeout=timeout,
            creationflags=flags,
            text=True,
        ).strip()
        if not out:
            return None
        first_line = out.splitlines()[0]
        parts = [p.strip() for p in first_line.split(",")]
        if len(parts) < 3:
            return None
        name = parts[0]
        used_mb = float(parts[1])
        total_mb = float(parts[2])
        if total_mb <= 0:
            return None
        used_gb = round(used_mb / 1024.0, 2)
        total_gb = round(total_mb / 1024.0, 2)
        pct = round((used_mb / total_mb) * 100)
        return {
            "gpu_name": name,
            "vram_used_gb": used_gb,
            "vram_total_gb": total_gb,
            "vram_pct": pct,
        }
    except Exception:
        return None


def get_gpu_vram_stats(
    comfy_online: bool | None = None,
    *,
    allow_nvidia_smi_cache: bool = False,
    skip_nvidia_smi_when_cached: bool = False,
) -> dict[str, Any]:
    """Read GPU name & VRAM without importing torch in the UI process."""
    global _nvidia_smi_cache
    if comfy_online is not False:
        res = _vram_from_comfy()
        if res:
            with _nvidia_smi_lock:
                _nvidia_smi_cache = (time.monotonic(), dict(res))
            return res
    now = time.monotonic()
    with _nvidia_smi_lock:
        cached = _nvidia_smi_cache
    if cached is not None:
        if skip_nvidia_smi_when_cached:
            return dict(cached[1])
        if allow_nvidia_smi_cache and (now - cached[0]) < _NVIDIA_SMI_TTL_S:
            return dict(cached[1])
    res = _vram_from_nvidia_smi()
    if res:
        with _nvidia_smi_lock:
            _nvidia_smi_cache = (time.monotonic(), dict(res))
        return res
    return {
        "gpu_name": "GPU unavailable",
        "vram_used_gb": None,
        "vram_total_gb": None,
        "vram_pct": 0,
    }


def free_vram(timeout: float = 10.0) -> bool:
    """Ask ComfyUI to unload models and free VRAM."""
    url = cfg.comfy_url()
    req = urllib.request.Request(
        f"{url}/free",
        data=json.dumps({"unload_models": True, "free_memory": True}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with open_url(req, timeout=timeout) as r:
        return r.status == 200


def free_vram_if_low_headroom(min_free_gb: float = 1.4, timeout: float = 1.2) -> bool:
    """Best-effort idle ComfyUI VRAM unload when free VRAM is tight on <=8 GB GPUs."""
    if cfg.vram_profile() not in ("4gb", "8gb"):
        return False
    try:
        vram = _vram_from_comfy(timeout=timeout)
        if not vram:
            return False
        total_gb = float(vram.get("vram_total_gb") or 0.0)
        used_gb = float(vram.get("vram_used_gb") or 0.0)
        if total_gb <= 0.0 or total_gb > 10.5:
            return False
        if (total_gb - used_gb) >= min_free_gb:
            return False
        cq = get_comfy_queue(timeout=timeout)
        if isinstance(cq, dict) and (cq.get("queue_running") or cq.get("queue_pending")):
            return False
        return bool(free_vram(timeout=2.0))
    except Exception:
        return False


def cancel_prompt(prompt_id: str, timeout: float = 5.0) -> bool:
    """Cancel by ID. Return False if this server can only dequeue pending jobs."""
    if not prompt_id:
        raise ValueError("Missing ComfyUI prompt ID")
    url = cfg.comfy_url()
    encoded_id = urllib.parse.quote(prompt_id, safe="")
    req = urllib.request.Request(
        f"{url}/api/jobs/{encoded_id}/cancel",
        data=b"",
        method="POST",
    )
    try:
        with open_url(req, timeout=timeout):
            return True
    except urllib.error.HTTPError as exc:
        if exc.code not in (404, 405):
            raise

    # Older servers may treat even a JSON POST to /interrupt as global.
    req = urllib.request.Request(
        f"{url}/queue",
        data=json.dumps({"delete": [prompt_id]}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with open_url(req, timeout=timeout):
        return False


def list_loras() -> list[str]:
    """Scan ComfyUI/models/loras recursively and return sorted relative POSIX filenames."""
    folder = os.path.join(cfg.comfy_dir(), "models", "loras")
    if not os.path.isdir(folder):
        return []
    files: list[str] = []
    for root, _dirs, fnames in os.walk(folder):
        for fname in fnames:
            full = os.path.join(root, fname)
            if os.path.isfile(full) and fname.lower().endswith((".safetensors", ".ckpt", ".pt")):
                try:
                    if os.path.getsize(full) <= 0:
                        continue
                except OSError:
                    continue
                rel = os.path.relpath(full, folder).replace("\\", "/")
                files.append(rel)
    return sorted(files)


def list_live_loras(base_url: str | None = None, timeout: float = 1.5) -> list[str] | None:
    """Query live ComfyUI LoraLoader choices; return None if unreachable or unavailable."""
    for node_name in ("LoraLoaderModelOnly", "LoraLoader"):
        info = get_object_info(node_name, base_url=base_url, timeout=timeout)
        if info is None:
            continue
        choices = extract_loader_choices(info, node_name, "lora_name")
        if choices:
            norm = sorted({str(c).replace("\\", "/") for c in choices if str(c).strip()})
            return norm
    return None


def upload_image(path: str, timeout: float = 20.0) -> str:
    """Upload a local image file to ComfyUI and return the filename for LoadImage."""
    name = f"edit_{uuid.uuid4().hex[:8]}{os.path.splitext(path)[1] or '.png'}"
    mime = mimetypes.guess_type(path)[0] or "image/png"
    boundary = uuid.uuid4().hex
    with open(path, "rb") as f:
        content = f.read()
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="image"; filename="{name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("utf-8")
    req = urllib.request.Request(
        f"{cfg.comfy_url()}/upload/image",
        data=body,
        method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with open_url(req, timeout=timeout) as r:
        resp = json.loads(r.read().decode("utf-8"))
    if isinstance(resp, dict) and resp.get("name"):
        return str(resp["name"])
    return name


def fit_dimensions(
    src_w: int,
    src_h: int,
    resolution: Any = "1024",
    multiple: int = 32,
    min_side: int = 256,
    original_max_side: int = 2048,
) -> tuple[int, int]:
    """Compute target render dimensions (area-based MP presets or capped original) aligned to multiple of 32."""
    raw = str(resolution or "1024").strip().lower()
    if src_w <= 0 or src_h <= 0:
        if raw in ("", "auto", "авто", "original"):
            target = 1024
        else:
            try:
                fval = float(raw)
                target = int(fval) if math.isfinite(fval) else 1024
            except (TypeError, ValueError, OverflowError):
                target = 1024
        side = max(min_side, min(original_max_side, round(target / multiple) * multiple))
        return side, side

    if raw == "original":
        scale = min(1.0, original_max_side / max(src_w, src_h))
        rw = max(min_side, round(src_w * scale / multiple) * multiple)
        rh = max(min_side, round(src_h * scale / multiple) * multiple)
        return rw, rh

    if raw in ("", "auto", "авто"):
        target = 1024
    else:
        try:
            fval = float(raw)
            target = int(fval) if math.isfinite(fval) else 1024
        except (TypeError, ValueError, OverflowError):
            target = 1024
    target = max(min_side, min(original_max_side, target))
    scale = min(
        1.0,
        math.sqrt((target * target) / (src_w * src_h)),
        original_max_side / max(src_w, src_h),
    )
    rw = max(min_side, round(src_w * scale / multiple) * multiple)
    rh = max(min_side, round(src_h * scale / multiple) * multiple)
    return rw, rh


def fit_size(
    image_path: str,
    resolution: Any = "1024",
    multiple: int = 32,
    min_side: int = 256,
    *,
    max_side: int | None = None,
) -> tuple[int, int]:
    """Compute target render dimensions for an image file using fit_dimensions()."""
    from PIL import Image, ImageOps

    eff_res = max_side if max_side is not None else resolution
    with Image.open(image_path) as im:
        oriented = ImageOps.exif_transpose(im)
        w, h = oriented.size
    return fit_dimensions(w, h, eff_res, multiple=multiple, min_side=min_side)


def _norm_comfy_model_path(name: str) -> str:
    """Normalize ComfyUI model relative path separators for the current OS."""
    return name.replace("/", os.sep)


def build_qwen_workflow(
    image_names: list[str] | None,
    prompt: str,
    seed: int,
    steps: int = 25,
    cfg_scale: float = 1.0,
    width: int = 1024,
    height: int = 1024,
    lora: str | None = None,
    lora_strength: float = 1.0,
    denoise: float = 1.0,
    mask_name: str | None = None,
    upscale: tuple[int, int] | None = None,
    mask_feather_pct: float = 4.0,
    upscale_method: str = "lanczos",
    model: str = "uc_int8",
    negative_prompt: str = "",
    ref_sizes: list[tuple[int, int]] | None = None,
    unet_name: str | None = None,
    clip_name: str | None = None,
    vae_name: str | None = None,
    upscaler_name: str | None = None,
) -> dict[str, Any]:
    """Build Qwen Image 2.1 ComfyUI workflow graph (edit / t2i, optional LoRA, mask, upscale)."""
    _ = model  # Single active model: uc_int8
    width = max(256, round(int(width) / 32) * 32)
    height = max(256, round(int(height) / 32) * 32)
    model_src = ["3", 0]
    wf: dict[str, Any] = {
        "1": {"class_type": "CLIPLoader", "inputs": {"clip_name": _norm_comfy_model_path(clip_name or QWEN_CLIP), "type": "qwen_image"}},
        "2": {"class_type": "VAELoader", "inputs": {"vae_name": _norm_comfy_model_path(vae_name or QWEN_VAE)}},
        "3": {"class_type": "UNETLoader", "inputs": {"unet_name": _norm_comfy_model_path(unet_name or QWEN_UNET_UC_INT8), "weight_dtype": "default"}},
    }
    if lora:
        wf["3b"] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {
                "model": model_src,
                "lora_name": _norm_comfy_model_path(lora),
                "strength_model": float(lora_strength),
            },
        }
        model_src = ["3b", 0]
    wf["4"] = {
        "class_type": "QwenImage21Cache",
        "inputs": {"model": model_src, "device": "auto", "dtype": "int8"},
    }

    imgs = list(image_names or [])[:3]
    if imgs:
        for i, name in enumerate(imgs):
            if i == 0:
                rw, rh = width, height
            elif ref_sizes and i < len(ref_sizes) and ref_sizes[i]:
                rw = max(256, round(int(ref_sizes[i][0]) / 32) * 32)
                rh = max(256, round(int(ref_sizes[i][1]) / 32) * 32)
            else:
                rw, rh = width, height
            wf[str(10 + i)] = {"class_type": "LoadImage", "inputs": {"image": name}}
            wf[str(15 + i)] = {
                "class_type": "ImageScale",
                "inputs": {
                    "image": [str(10 + i), 0],
                    "upscale_method": "lanczos",
                    "width": rw,
                    "height": rh,
                    "crop": "disabled",
                },
            }
        enc_inputs: dict[str, Any] = {
            "clip": ["1", 0],
            "prompt": prompt,
            "negative_prompt": negative_prompt or "",
            "vae": ["2", 0],
            "resolution": 0,
        }
        for i in range(len(imgs)):
            enc_inputs[f"images.image_{i + 1}"] = [str(15 + i), 0]
        wf["20"] = {
            "class_type": "TextEncodeQwenImage21",
            "inputs": enc_inputs,
        }
        positive, negative = ["20", 0], ["20", 1]
        if float(denoise) >= 1.0:
            latent = ["20", 2]
        else:
            wf["25"] = {
                "class_type": "VAEEncode",
                "inputs": {"pixels": ["15", 0], "vae": ["2", 0]},
            }
            latent = ["25", 0]
    else:
        wf["20"] = {
            "class_type": "TextEncodeQwenImage21",
            "inputs": {
                "clip": ["1", 0],
                "prompt": prompt,
                "negative_prompt": negative_prompt or "",
                "resolution": int(max(width, height)),
            },
        }
        positive, negative = ["20", 0], ["20", 1]
        if width != height:
            # LatentUpscale divides by 8, while Qwen 2.1's 64ch latent uses factor 16 -> pass half dimensions.
            wf["60"] = {
                "class_type": "LatentUpscale",
                "inputs": {
                    "samples": ["20", 2],
                    "upscale_method": "nearest-exact",
                    "width": width // 2,
                    "height": height // 2,
                    "crop": "disabled",
                },
            }
            latent = ["60", 0]
        else:
            latent = ["20", 2]

    eff_denoise = 1.0 if not imgs else float(denoise)
    use_turbo_manual = bool(lora and is_turbo_lora(lora) and int(steps) == 8 and eff_denoise >= 1.0 - 1e-6)
    if use_turbo_manual:
        wf["61"] = {
            "class_type": "ManualSigmas",
            "inputs": {"sigmas": QWEN_TURBO_SIGMAS},
        }
        wf["62"] = {
            "class_type": "KSamplerSelect",
            "inputs": {"sampler_name": "euler"},
        }
        wf["63"] = {
            "class_type": "RandomNoise",
            "inputs": {"noise_seed": int(seed)},
        }
        wf["64"] = {
            "class_type": "CFGGuider",
            "inputs": {
                "model": ["4", 0],
                "positive": positive,
                "negative": negative,
                "cfg": float(cfg_scale),
            },
        }
        wf["21"] = {
            "class_type": "SamplerCustomAdvanced",
            "inputs": {
                "noise": ["63", 0],
                "guider": ["64", 0],
                "sampler": ["62", 0],
                "sigmas": ["61", 0],
                "latent_image": latent,
            },
        }
    else:
        wf["21"] = {
            "class_type": "KSampler",
            "inputs": {
                "seed": int(seed),
                "steps": int(steps),
                "cfg": float(cfg_scale),
                "sampler_name": "euler",
                "scheduler": "simple",
                "denoise": eff_denoise,
                "model": ["4", 0],
                "positive": positive,
                "negative": negative,
                "latent_image": latent,
            },
        }
    wf["22"] = {
        "class_type": "VAEDecode",
        "inputs": {"samples": ["21", 0], "vae": ["2", 0]},
    }

    raw_img = ["22", 0]
    edited_img = ["22", 0]
    if upscale:
        ref_w, ref_h = int(upscale[0]), int(upscale[1])
        if str(upscale_method).lower() == "ultrasharp":
            wf["41"] = {"class_type": "UpscaleModelLoader", "inputs": {"model_name": _norm_comfy_model_path(upscaler_name or "4x-UltraSharp.pth")}}
            wf["42"] = {
                "class_type": "ImageUpscaleWithModel",
                "inputs": {"upscale_model": ["41", 0], "image": edited_img},
            }
            image_to_scale = ["42", 0]
        else:
            image_to_scale = edited_img
        wf["43"] = {
            "class_type": "ImageScale",
            "inputs": {
                "image": image_to_scale,
                "upscale_method": "lanczos",
                "width": ref_w,
                "height": ref_h,
                "crop": "disabled",
            },
        }
        edited_img = ["43", 0]

    if mask_name and imgs:
        # Composite at full output resolution onto untouched original ["10", 0] when upscaling,
        # so unmasked pixels never undergo a downscale->upscale roundtrip.
        if upscale:
            comp_w, comp_h = int(upscale[0]), int(upscale[1])
            comp_dest = ["10", 0]
        else:
            comp_w, comp_h = int(width), int(height)
            comp_dest = ["15", 0]

        blur_radius = max(
            2,
            min(32, round(max(comp_w, comp_h) * max(1.0, min(6.0, float(mask_feather_pct))) / 300)),
        )
        grow_px = max(1, round(blur_radius * 0.5))
        wf["30"] = {"class_type": "LoadImage", "inputs": {"image": mask_name}}
        wf["31"] = {
            "class_type": "ImageScale",
            "inputs": {
                "image": ["30", 0],
                "upscale_method": "bilinear",
                "width": comp_w,
                "height": comp_h,
                "crop": "disabled",
            },
        }
        wf["32"] = {"class_type": "ImageToMask", "inputs": {"image": ["31", 0], "channel": "red"}}
        wf["33"] = {
            "class_type": "GrowMask",
            "inputs": {"mask": ["32", 0], "expand": grow_px, "tapered_corners": True},
        }
        wf["34"] = {"class_type": "MaskToImage", "inputs": {"mask": ["33", 0]}}
        wf["35"] = {
            "class_type": "ImageBlur",
            "inputs": {
                "image": ["34", 0],
                "blur_radius": blur_radius,
                "sigma": max(0.5, round(blur_radius * 0.4, 1)),
            },
        }
        wf["36"] = {"class_type": "ImageToMask", "inputs": {"image": ["35", 0], "channel": "red"}}
        wf["40"] = {
            "class_type": "ImageCompositeMasked",
            "inputs": {
                "destination": comp_dest,
                "source": edited_img,
                "x": 0,
                "y": 0,
                "resize_source": False,
                "mask": ["36", 0],
            },
        }
        out_img = ["40", 0]
    else:
        out_img = edited_img

    wf["23"] = {"class_type": "SaveImage", "inputs": {"filename_prefix": "qwen", "images": out_img}}
    if upscale:
        wf["24"] = {"class_type": "SaveImage", "inputs": {"filename_prefix": "qwen_raw", "images": raw_img}}
    return wf


def _attach_upscale_nodes(
    wf: dict[str, Any],
    image_ref: list[Any],
    upscale: tuple[int, int] | None,
    upscale_method: str,
    upscaler_name: str | None,
) -> list[Any]:
    if not upscale:
        return image_ref
    ref_w, ref_h = int(upscale[0]), int(upscale[1])
    if str(upscale_method).lower() == "ultrasharp":
        wf["41"] = {
            "class_type": "UpscaleModelLoader",
            "inputs": {"model_name": _norm_comfy_model_path(upscaler_name or "4x-UltraSharp.pth")},
        }
        wf["42"] = {
            "class_type": "ImageUpscaleWithModel",
            "inputs": {"upscale_model": ["41", 0], "image": image_ref},
        }
        image_to_scale = ["42", 0]
    else:
        image_to_scale = image_ref
    wf["43"] = {
        "class_type": "ImageScale",
        "inputs": {
            "image": image_to_scale,
            "upscale_method": "lanczos",
            "width": ref_w,
            "height": ref_h,
            "crop": "disabled",
        },
    }
    return ["43", 0]


def build_flux2_klein_workflow(
    image_names: list[str] | None,
    prompt: str,
    seed: int,
    steps: int = 4,
    cfg_scale: float = 1.0,
    width: int = 1024,
    height: int = 1024,
    lora: str | None = None,
    lora_strength: float = 1.0,
    denoise: float = 1.0,
    mask_name: str | None = None,
    upscale: tuple[int, int] | None = None,
    mask_feather_pct: float = 4.0,
    upscale_method: str = "lanczos",
    model: str = "flux-2-klein-4b-nvfp4.safetensors",
    negative_prompt: str = "",
    ref_sizes: list[tuple[int, int]] | None = None,
    unet_name: str | None = None,
    clip_name: str | None = None,
    vae_name: str | None = None,
    upscaler_name: str | None = None,
) -> dict[str, Any]:
    """Build FLUX.2 Klein 4B distilled workflow (T2I or multi-ref Edit via ReferenceLatent)."""
    _ = (model, denoise, mask_name, mask_feather_pct)
    width = max(256, round(int(width) / 32) * 32)
    height = max(256, round(int(height) / 32) * 32)

    wf: dict[str, Any] = {
        "1": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": _norm_comfy_model_path(clip_name or "qwen_3_4b_fp8_mixed.safetensors"),
                "type": "flux2",
                "device": "default",
            },
        },
        "2": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": _norm_comfy_model_path(vae_name or "flux2-vae.safetensors")},
        },
        "3": {
            "class_type": "UNETLoader",
            "inputs": {
                "unet_name": _norm_comfy_model_path(unet_name or "flux-2-klein-4b-nvfp4.safetensors"),
                "weight_dtype": "default",
            },
        },
    }
    model_src: list[Any] = ["3", 0]
    if lora:
        wf["3b"] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {
                "model": model_src,
                "lora_name": _norm_comfy_model_path(lora),
                "strength_model": float(lora_strength),
            },
        }
        model_src = ["3b", 0]

    wf["20"] = {
        "class_type": "CLIPTextEncode",
        "inputs": {"clip": ["1", 0], "text": prompt},
    }
    if negative_prompt and float(cfg_scale) > 1.0 + 1e-6:
        wf["20n"] = {
            "class_type": "CLIPTextEncode",
            "inputs": {"clip": ["1", 0], "text": negative_prompt},
        }
    else:
        wf["20n"] = {
            "class_type": "ConditioningZeroOut",
            "inputs": {"conditioning": ["20", 0]},
        }

    pos_ref: list[Any] = ["20", 0]
    neg_ref: list[Any] = ["20n", 0]
    imgs = list(image_names or [])[:3]
    for i, name in enumerate(imgs):
        if i == 0:
            rw, rh = width, height
        elif ref_sizes and i < len(ref_sizes) and ref_sizes[i]:
            rw = max(256, round(int(ref_sizes[i][0]) / 32) * 32)
            rh = max(256, round(int(ref_sizes[i][1]) / 32) * 32)
        else:
            rw, rh = width, height
        wf[str(10 + i)] = {"class_type": "LoadImage", "inputs": {"image": name}}
        wf[str(15 + i)] = {
            "class_type": "ImageScale",
            "inputs": {
                "image": [str(10 + i), 0],
                "upscale_method": "lanczos",
                "width": rw,
                "height": rh,
                "crop": "disabled",
            },
        }
        wf[str(25 + i)] = {
            "class_type": "VAEEncode",
            "inputs": {"pixels": [str(15 + i), 0], "vae": ["2", 0]},
        }
        wf[str(50 + i)] = {
            "class_type": "ReferenceLatent",
            "inputs": {"conditioning": pos_ref, "latent": [str(25 + i), 0]},
        }
        wf[str(53 + i)] = {
            "class_type": "ReferenceLatent",
            "inputs": {"conditioning": neg_ref, "latent": [str(25 + i), 0]},
        }
        pos_ref = [str(50 + i), 0]
        neg_ref = [str(53 + i), 0]

    wf["60"] = {
        "class_type": "EmptyFlux2LatentImage",
        "inputs": {"width": width, "height": height, "batch_size": 1},
    }
    seq_len = round((width * height) / 256.0)
    if seq_len > 4300:
        wf["61"] = {
            "class_type": "ManualSigmas",
            "inputs": {"sigmas": compute_continuous_flux2_sigmas(int(steps), width, height)},
        }
    else:
        wf["61"] = {
            "class_type": "Flux2Scheduler",
            "inputs": {"steps": int(steps), "width": width, "height": height},
        }
    wf["62"] = {
        "class_type": "KSamplerSelect",
        "inputs": {"sampler_name": "euler"},
    }
    wf["63"] = {
        "class_type": "RandomNoise",
        "inputs": {"noise_seed": int(seed)},
    }
    wf["64"] = {
        "class_type": "CFGGuider",
        "inputs": {
            "model": model_src,
            "positive": pos_ref,
            "negative": neg_ref,
            "cfg": float(cfg_scale),
        },
    }
    wf["21"] = {
        "class_type": "SamplerCustomAdvanced",
        "inputs": {
            "noise": ["63", 0],
            "guider": ["64", 0],
            "sampler": ["62", 0],
            "sigmas": ["61", 0],
            "latent_image": ["60", 0],
        },
    }
    wf["22"] = {
        "class_type": "VAEDecode",
        "inputs": {"samples": ["21", 0], "vae": ["2", 0]},
    }

    raw_img: list[Any] = ["22", 0]
    out_img = _attach_upscale_nodes(wf, raw_img, upscale, upscale_method, upscaler_name)
    wf["23"] = {"class_type": "SaveImage", "inputs": {"filename_prefix": "flux2", "images": out_img}}
    if upscale:
        wf["24"] = {"class_type": "SaveImage", "inputs": {"filename_prefix": "flux2_raw", "images": raw_img}}
    return wf


def build_zimage_turbo_workflow(
    image_names: list[str] | None,
    prompt: str,
    seed: int,
    steps: int = 8,
    cfg_scale: float = 1.0,
    width: int = 1024,
    height: int = 1024,
    lora: str | None = None,
    lora_strength: float = 1.0,
    denoise: float = 1.0,
    mask_name: str | None = None,
    upscale: tuple[int, int] | None = None,
    mask_feather_pct: float = 4.0,
    upscale_method: str = "lanczos",
    model: str = "z_image_turbo_int8_convrot.safetensors",
    negative_prompt: str = "",
    ref_sizes: list[tuple[int, int]] | None = None,
    unet_name: str | None = None,
    clip_name: str | None = None,
    vae_name: str | None = None,
    upscaler_name: str | None = None,
    shift: float = 3.0,
) -> dict[str, Any]:
    """Build Z-Image-Turbo INT8 text-to-image workflow (AuraFlow shift + res_multistep/simple)."""
    _ = (image_names, denoise, mask_name, mask_feather_pct, model, ref_sizes)
    width = max(256, round(int(width) / 32) * 32)
    height = max(256, round(int(height) / 32) * 32)

    wf: dict[str, Any] = {
        "1": {
            "class_type": "CLIPLoader",
            "inputs": {
                "clip_name": _norm_comfy_model_path(clip_name or "qwen_3_4b_fp8_mixed.safetensors"),
                "type": "lumina2",
                "device": "default",
            },
        },
        "2": {
            "class_type": "VAELoader",
            "inputs": {"vae_name": _norm_comfy_model_path(vae_name or "ae.safetensors")},
        },
        "3": {
            "class_type": "UNETLoader",
            "inputs": {
                "unet_name": _norm_comfy_model_path(unet_name or "z_image_turbo_int8_convrot.safetensors"),
                "weight_dtype": "default",
            },
        },
    }
    model_src: list[Any] = ["3", 0]
    if lora:
        wf["3b"] = {
            "class_type": "LoraLoaderModelOnly",
            "inputs": {
                "model": model_src,
                "lora_name": _norm_comfy_model_path(lora),
                "strength_model": float(lora_strength),
            },
        }
        model_src = ["3b", 0]

    wf["4"] = {
        "class_type": "ModelSamplingAuraFlow",
        "inputs": {"model": model_src, "shift": float(shift)},
    }
    wf["20"] = {
        "class_type": "CLIPTextEncode",
        "inputs": {"clip": ["1", 0], "text": prompt},
    }
    if negative_prompt and float(cfg_scale) > 1.0 + 1e-6:
        wf["20n"] = {
            "class_type": "CLIPTextEncode",
            "inputs": {"clip": ["1", 0], "text": negative_prompt},
        }
    else:
        wf["20n"] = {
            "class_type": "ConditioningZeroOut",
            "inputs": {"conditioning": ["20", 0]},
        }
    wf["60"] = {
        "class_type": "EmptySD3LatentImage",
        "inputs": {"width": width, "height": height, "batch_size": 1},
    }
    wf["21"] = {
        "class_type": "KSampler",
        "inputs": {
            "model": ["4", 0],
            "positive": ["20", 0],
            "negative": ["20n", 0],
            "latent_image": ["60", 0],
            "seed": int(seed),
            "steps": int(steps),
            "cfg": float(cfg_scale),
            "sampler_name": "res_multistep",
            "scheduler": "simple",
            "denoise": 1.0,
        },
    }
    wf["22"] = {
        "class_type": "VAEDecode",
        "inputs": {"samples": ["21", 0], "vae": ["2", 0]},
    }

    raw_img: list[Any] = ["22", 0]
    out_img = _attach_upscale_nodes(wf, raw_img, upscale, upscale_method, upscaler_name)
    wf["23"] = {"class_type": "SaveImage", "inputs": {"filename_prefix": "zimage", "images": out_img}}
    if upscale:
        wf["24"] = {"class_type": "SaveImage", "inputs": {"filename_prefix": "zimage_raw", "images": raw_img}}
    return wf


def build_workflow(family: str = "qwen21", **kwargs: Any) -> dict[str, Any]:
    """Dispatch ComfyUI workflow graph construction by model family ID."""
    fid = str(family or "qwen21").strip().lower()
    if fid == "qwen21":
        return build_qwen_workflow(**kwargs)
    if fid == "flux2_klein":
        return build_flux2_klein_workflow(**kwargs)
    if fid == "z_image_turbo":
        return build_zimage_turbo_workflow(**kwargs)
    raise ValueError(f"Unsupported model family workflow: {family}")


def grab_image(entry: dict[str, Any], node_id: str, timeout: float = 60.0) -> str | None:
    """Download completed image from a /history/{prompt_id} entry for node_id with explicit timeout."""
    import tempfile

    outputs = entry.get("outputs", {})
    if node_id not in outputs:
        return None
    for img in outputs[node_id].get("images", []):
        q = urllib.parse.urlencode(
            {
                "filename": img["filename"],
                "subfolder": img["subfolder"],
                "type": img["type"],
            }
        )
        url = f"{cfg.comfy_url()}/view?{q}"
        raw_ext = os.path.splitext(str(img.get("filename") or ""))[1] or ".png"
        ext = raw_ext if re.fullmatch(r"\.[A-Za-z0-9]{1,8}", raw_ext) else ".png"
        tmp_path: str | None = None
        try:
            with open_url(url, timeout=timeout) as r:
                fd, tmp_path = tempfile.mkstemp(prefix="fs_comfy_", suffix=ext)
                with os.fdopen(fd, "wb") as out_f:
                    while True:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        out_f.write(chunk)
            return tmp_path
        except Exception:
            if tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            raise
    return None


def phase_for_node(node_id: str | None) -> str:
    """Map a ComfyUI workflow node ID to a human-readable execution phase."""
    if not node_id:
        return ""
    return NODE_PHASES.get(str(node_id), "")


def comfy_ws_url(client_id: str, base_url: str | None = None) -> str:
    """Build ws://.../ws?clientId=... URL from configured ComfyUI HTTP base URL."""
    base = (base_url or cfg.comfy_url()).rstrip("/")
    if base.startswith("https://"):
        ws_base = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        ws_base = "ws://" + base[len("http://") :]
    else:
        ws_base = "ws://" + base
    return f"{ws_base}/ws?clientId={urllib.parse.quote(client_id)}"


def submit_prompt(
    workflow: dict[str, Any],
    client_id: str | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """POST a workflow graph to ComfyUI /prompt with optional client_id for WS progress."""
    payload: dict[str, Any] = {"prompt": workflow}
    if client_id:
        payload["client_id"] = client_id
    return api(f"{cfg.comfy_url()}/prompt", payload, timeout=timeout)


def get_history(prompt_id: str | None = None, timeout: float = 15.0) -> dict[str, Any]:
    """Fetch /history or /history/{prompt_id} from ComfyUI."""
    url = f"{cfg.comfy_url()}/history/{prompt_id}" if prompt_id else f"{cfg.comfy_url()}/history"
    res = api(url, timeout=timeout)
    return res if isinstance(res, dict) else {}


def get_comfy_queue(timeout: float = 5.0) -> dict[str, Any]:
    """Fetch /queue from ComfyUI (queue_running and queue_pending)."""
    res = api(f"{cfg.comfy_url()}/queue", timeout=timeout)
    return res if isinstance(res, dict) else {}


def get_object_info(
    node_name: str,
    base_url: str | None = None,
    timeout: float = 2.0,
    *,
    raise_on_error: bool = False,
) -> dict[str, Any] | None:
    """Fetch node metadata, returning None for an unregistered node."""
    url = (base_url or cfg.comfy_url()).rstrip("/")
    try:
        res = api(f"{url}/object_info/{urllib.parse.quote(node_name)}", timeout=timeout)
        if not isinstance(res, dict) or (node_name in res and not isinstance(res[node_name], dict)):
            raise ValueError("Invalid ComfyUI object_info response")
        return res if node_name in res else None
    except Exception:
        if raise_on_error:
            raise
        return None


def extract_loader_choices(node_info: dict[str, Any] | None, node_name: str, input_key: str) -> list[str]:
    """Extract filename choices from a ComfyUI /object_info/{node_name} payload."""
    if not isinstance(node_info, dict):
        return []
    node = node_info.get(node_name)
    if not isinstance(node, dict):
        return []
    inp = node.get("input")
    if not isinstance(inp, dict):
        return []
    req = inp.get("required")
    if not isinstance(req, dict):
        return []
    spec = req.get(input_key)
    if not isinstance(spec, (list, tuple)) or not spec:
        return []
    choices = spec[0]
    if isinstance(choices, (list, tuple)):
        return [str(item) for item in choices if isinstance(item, str) and item.strip()]
    if (
        isinstance(choices, str)
        and choices.upper() == "COMBO"
        and len(spec) >= 2
        and isinstance(spec[1], dict)
    ):
        opts = spec[1].get("options")
        if isinstance(opts, (list, tuple)):
            return [str(item) for item in opts if isinstance(item, str) and item.strip()]
    return []

