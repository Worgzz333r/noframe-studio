# -*- coding: utf-8 -*-
"""NoFrame Studio — Qwen VL 4B sidecar client, prompt composition, and Studio autocomplete."""
from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import time
from typing import Any

from fs.core import comfy, config, sliders as sl_mod

_PROMPTS_DIR = config.ROOT_DIR / "fs" / "prompts"
QWEN_SYS_PROMPT = str(_PROMPTS_DIR / "qwen_enhancer_prompt.txt")
PILL_SYS_PROMPT = str(_PROMPTS_DIR / "qwen_pill_prompt.txt")
PILL_COMPLETE_SYS_PROMPT = str(_PROMPTS_DIR / "qwen_pill_complete_prompt.txt")
SLIDER_COMPLETE_SYS_PROMPT = str(_PROMPTS_DIR / "qwen_slider_complete_prompt.txt")


def apply_pills(prompt: str, texts: list[str] | None) -> str:
    """Append active pill snippets idempotently (exact-substring dedup)."""
    parts: list[str] = []
    seen: set[str] = set()
    for text in texts or []:
        s = str(text).strip()
        if not s or s in seen or s in prompt:
            continue
        seen.add(s)
        parts.append(s)
    if not parts:
        return prompt
    if not prompt.strip():
        return ", ".join(parts)
    return prompt + ", " + ", ".join(parts)


def apply_sliders(
    prompt: str,
    defs: list[dict[str, Any]],
    vals: dict[str, Any] | list[Any],
) -> str:
    """Append active slider step phrases and drift-lock phrases idempotently."""
    parts: list[str] = []
    seen: set[str] = set()
    for sl, v in sl_mod.active_sliders(defs, vals):
        text = str((sl.get("steps") or {}).get(sl_mod._key(v)) or "").strip()
        if text and text not in seen and text not in prompt:
            seen.add(text)
            parts.append(text)
        lock = str(sl.get("lock") or "").strip()
        if lock and lock not in prompt and lock not in seen:
            seen.add(lock)
            parts.append(lock)
    if not parts:
        return prompt
    if not prompt.strip():
        return ", ".join(parts)
    return prompt + ", " + ", ".join(parts)


def slider_uc(defs: list[dict[str, Any]], vals: dict[str, Any] | list[Any]) -> list[str]:
    """Collect deduplicated negative UC phrases for all active non-default sliders."""
    out: list[str] = []
    for sl, _v in sl_mod.active_sliders(defs, vals):
        uc = str(sl.get("uc") or "").strip()
        if uc and uc not in out:
            out.append(uc)
    return out


def ensure_sidecar() -> None:
    """Ensure Qwen3-VL 4B llama-server is running (matches fs_tray.py flags: -c 8192 + llm_log.txt)."""
    base = config.llm_url()
    if comfy.check_llm_online(base, timeout=2.0):
        return

    llm_dir = config.llm_dir()
    exe = os.path.join(llm_dir, "llama-server.exe")
    model = os.path.join(llm_dir, "models", "Qwen3-VL-4B-Q4_K_M.gguf")
    mmproj = os.path.join(llm_dir, "models", "mmproj-F16.gguf")
    if not os.path.isfile(exe):
        raise RuntimeError(f"llama-server.exe не знайдено у {llm_dir}")

    # Extract port from configured llm_url (default 8081)
    port = "8081"
    m = re.search(r":(\d+)", base)
    if m:
        port = m.group(1)

    logs_dir = config.ROOT_DIR / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_f = open(logs_dir / "llm_log.txt", "a", encoding="utf-8")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    subprocess.Popen(
        [
            exe,
            "-m",
            model,
            "--mmproj",
            mmproj,
            "-ngl",
            "12",
            "--host",
            "127.0.0.1",
            "--port",
            port,
            "-c",
            "8192",
        ],
        cwd=llm_dir,
        stdout=log_f,
        stderr=subprocess.STDOUT,
        creationflags=flags,
    )
    for _ in range(60):
        time.sleep(2.0)
        if comfy.check_llm_online(base, timeout=2.0):
            return
    raise RuntimeError("llama-server не піднявся за 2 хвилини")


def _strip_think(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()


def _parse_complete_pill(text: str) -> dict[str, str]:
    text = _strip_think(text)
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip().strip('"').strip()
        low = line.lower()
        for key, name in (("label:", "label"), ("snippet:", "snippet"), ("tooltip:", "tooltip")):
            if low.startswith(key):
                out[name] = line[len(key) :].strip().strip('"').strip().rstrip(".").strip()
                break
    return out


def complete_pill(label: str = "", text: str = "", tip: str = "") -> dict[str, str]:
    """Non-destructive pill autocomplete: fills ONLY empty fields, never overwrites existing ones."""
    l_in = (label or "").strip()
    t_in = (text or "").strip()
    tip_in = (tip or "").strip()

    given = []
    if l_in:
        given.append(f"Назва: {l_in}")
    if t_in:
        given.append(f"Сніпет: {t_in}")
    if tip_in:
        given.append(f"Тултіп: {tip_in}")
    if not given:
        raise ValueError("усі поля порожні — введіть хоча б назву, сніпет або опис")
    if l_in and t_in and tip_in:
        return {"label": l_in, "text": t_in, "tip": tip_in, "unchanged": True}

    ensure_sidecar()
    with open(PILL_COMPLETE_SYS_PROMPT, encoding="utf-8") as f:
        system = f.read()
    body = {
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": "\n".join(given)},
        ],
        "temperature": 0.4,
        "max_tokens": 300,
        "stream": False,
    }
    out = comfy.api(f"{config.llm_url()}/v1/chat/completions", body, timeout=120)
    raw = out["choices"][0]["message"]["content"].strip()
    filled = _parse_complete_pill(raw)
    new_snippet = t_in or filled.get("snippet", "")
    if not new_snippet or len(new_snippet) > 300:
        raise RuntimeError("модель повернула не сніпет — спробуй переформулювати")
    return {
        "label": l_in or filled.get("label", ""),
        "text": new_snippet,
        "tip": tip_in or filled.get("tooltip", ""),
    }


def complete_slider(
    label: str = "",
    tip: str = "",
    min_val: float = -2,
    max_val: float = 2,
    step: float = 1,
    default: float = 0,
    steps: dict[str, str] | None = None,
    lock: str = "",
    uc: str = "",
) -> dict[str, Any]:
    """Non-destructive slider autocomplete: fills ONLY empty non-default steps and empty tip/lock/uc."""
    l_in = (label or "").strip()
    if not l_in:
        raise ValueError("введіть назву слайдера перед автодоповненням")

    vals = sl_mod.scale_vals({"min": min_val, "max": max_val, "step": step})
    if not vals:
        raise ValueError("некоректна шкала слайдера")

    def_key = sl_mod._key(min(vals, key=lambda v: abs(v - float(default))))
    existing_steps = {
        str(k): str(v).strip() for k, v in (steps or {}).items() if str(v or "").strip()
    }
    missing_step_keys = [
        sl_mod._key(v)
        for v in vals
        if sl_mod._key(v) != def_key and sl_mod._key(v) not in existing_steps
    ]
    tip_in = (tip or "").strip()
    lock_in = (lock or "").strip()
    uc_in = (uc or "").strip()

    if not missing_step_keys and tip_in and lock_in and uc_in:
        return {
            "tip": tip_in,
            "steps": existing_steps,
            "lock": lock_in,
            "uc": uc_in,
            "unchanged": True,
        }

    ensure_sidecar()
    with open(SLIDER_COMPLETE_SYS_PROMPT, encoding="utf-8") as f:
        system = f.read()

    user_payload = {
        "label": l_in,
        "tip": tip_in,
        "scale_values": [sl_mod._key(v) for v in vals],
        "default_neutral": def_key,
        "existing_steps": existing_steps,
        "existing_lock": lock_in,
        "existing_uc": uc_in,
    }
    body = {
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ],
        "temperature": 0.35,
        "max_tokens": 500,
        "stream": False,
    }
    out = comfy.api(f"{config.llm_url()}/v1/chat/completions", body, timeout=120)
    raw = _strip_think(out["choices"][0]["message"]["content"].strip())
    # Strip accidental markdown fences
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S).strip()
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"модель повернула невалідний JSON: {exc}")

    merged_steps = dict(existing_steps)
    gen_steps = parsed.get("steps") if isinstance(parsed.get("steps"), dict) else {}
    for k in missing_step_keys:
        val = str(gen_steps.get(k) or "").strip()
        if val:
            merged_steps[k] = val

    return {
        "tip": tip_in or str(parsed.get("tip") or "").strip(),
        "steps": merged_steps,
        "lock": lock_in or str(parsed.get("lock") or "").strip(),
        "uc": uc_in or str(parsed.get("uc") or "").strip(),
    }


def enhance_prompt(
    prompt: str,
    image_path: str | list[str] | None = None,
    keep_style: bool = False,
    mask_path: str | None = None,
) -> str:
    """Expand short user edit instruction into a detailed photographic prompt using Qwen3-VL 4B."""
    ensure_sidecar()
    image_paths = [
        p
        for p in ((image_path if isinstance(image_path, (list, tuple)) else [image_path]) or [])
        if p
    ]
    content: list[dict[str, Any]] = []

    def add_image(p: str, lbl: str) -> None:
        with open(p, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        mime = mimetypes.guess_type(p)[0] or "image/png"
        content.append({"type": "text", "text": lbl})
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})

    if image_paths:
        add_image(image_paths[0], "This is image 1, the base image to edit.")
    if mask_path and image_paths:
        from PIL import Image as _PILImage

        with _PILImage.open(image_paths[0]) as source, _PILImage.open(mask_path) as mask:
            source = source.convert("RGBA")
            mask = mask.convert("L")
            if mask.size != source.size:
                mask = mask.resize(source.size, _PILImage.Resampling.NEAREST)
            overlay = _PILImage.new("RGBA", source.size, (255, 45, 45, 0))
            overlay.putalpha(mask.point(lambda value: int(value * 0.48)))
            source.alpha_composite(overlay)
            preview_path = os.path.join(tempfile.gettempdir(), "qwen_mask_preview.png")
            source.convert("RGB").save(preview_path, "PNG")
        add_image(
            preview_path,
            "This next image is a preview of the editable area. The translucent red region is the mask; keep the edit inside it when the request is local.",
        )

    ref_start = 3 if mask_path and image_paths else 2
    for index, p in enumerate(image_paths[1:], start=ref_start):
        lbl = (
            f"This is image {index}, a visual reference for the requested edit. "
            "Use only the requested attributes from it; do not copy its person or scene."
        )
        add_image(p, lbl)

    with open(QWEN_SYS_PROMPT, encoding="utf-8") as f:
        system = f.read()

    instr = (prompt or "").strip()
    hint = (
        "\n\nUser instruction (follow it exactly; add only photographic detail "
        "around it, no changes it does not mention): "
        + (instr if instr else "(empty — describe the base image as it is; do not invent any edit)")
    )
    if keep_style:
        hint += "\nPreserve the source photo's lighting, colors, and photographic look."

    body = {
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": content + [{"type": "text", "text": hint}]},
        ],
        "temperature": 0.35,
        "max_tokens": 450,
        "stream": False,
    }
    out = comfy.api(f"{config.llm_url()}/v1/chat/completions", body, timeout=300)
    text = _strip_think(out["choices"][0]["message"]["content"].strip())
    if text.startswith("{"):
        try:
            text = json.loads(text).get("rewritten_prompt", "").strip()
        except ValueError:
            pass
    if not text:
        raise RuntimeError("enhancer повернув порожній промпт")
    return text
