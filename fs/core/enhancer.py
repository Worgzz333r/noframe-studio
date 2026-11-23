# -*- coding: utf-8 -*-
"""NoFrame Studio — Qwen VL 4B sidecar client, prompt composition, and Studio autocomplete."""
from __future__ import annotations

import base64
import io
import json
import mimetypes
import os
import random
import re
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlparse

from fs.core import comfy, config, sliders as sl_mod

_SIDECAR_LOCK = threading.Lock()
_VL_MAX_SIDE = 1280

_PROMPTS_DIR = config.ROOT_DIR / "fs" / "prompts"
QWEN_SYS_PROMPT = str(_PROMPTS_DIR / "qwen_enhancer_prompt.txt")
PILL_SYS_PROMPT = str(_PROMPTS_DIR / "qwen_pill_prompt.txt")
PILL_COMPLETE_SYS_PROMPT = str(_PROMPTS_DIR / "qwen_pill_complete_prompt.txt")
SLIDER_COMPLETE_SYS_PROMPT = str(_PROMPTS_DIR / "qwen_slider_complete_prompt.txt")


def apply_pills(prompt: str, texts: list[str] | None) -> str:
    """Append active pill snippets idempotently (case-insensitive substring dedup)."""
    parts: list[str] = []
    seen: set[str] = set()
    prompt_low = prompt.lower()
    for text in texts or []:
        s = str(text).strip()
        s_low = s.lower()
        if not s or s_low in seen or s_low in prompt_low:
            continue
        seen.add(s_low)
        parts.append(s)
    if not parts:
        return prompt
    base = prompt.rstrip(" ,.")
    if not base:
        return ", ".join(parts)
    return base + ", " + ", ".join(parts)


def apply_sliders(
    prompt: str,
    defs: list[dict[str, Any]],
    vals: dict[str, Any] | list[Any],
) -> str:
    """Append active slider step phrases and drift-lock phrases idempotently."""
    parts: list[str] = []
    seen: set[str] = set()
    prompt_low = prompt.lower()
    for sl, v in sl_mod.active_sliders(defs, vals):
        text = str((sl.get("steps") or {}).get(sl_mod._key(v)) or "").strip()
        if text and text.lower() not in seen and text.lower() not in prompt_low:
            seen.add(text.lower())
            parts.append(text)
        lock = str(sl.get("lock") or "").strip()
        if lock and lock.lower() not in prompt_low and lock.lower() not in seen:
            seen.add(lock.lower())
            parts.append(lock)
    if not parts:
        return prompt
    base = prompt.rstrip(" ,.")
    if not base:
        return ", ".join(parts)
    return base + ", " + ", ".join(parts)


def slider_uc(defs: list[dict[str, Any]], vals: dict[str, Any] | list[Any]) -> list[str]:
    """Collect deduplicated negative UC phrases for all active non-default sliders."""
    out: list[str] = []
    for sl, _v in sl_mod.active_sliders(defs, vals):
        uc = str(sl.get("uc") or "").strip()
        if uc and uc not in out:
            out.append(uc)
    return out


def collect_active_modifier_topics(
    pill_defs: list[dict[str, Any]] | None,
    pill_ids: list[str] | None,
    slider_defs: list[dict[str, Any]] | None,
    slider_vals: dict[str, Any] | list[Any] | None,
) -> list[str]:
    """Collect short pill/slider labels (NOT full snippets) so the LLM avoids conflicting with them without paraphrasing them."""
    topics: list[str] = []
    wanted = set(pill_ids or [])
    for p in pill_defs or []:
        if p.get("id") in wanted and not p.get("hidden"):
            lbl = str(p.get("label") or "").strip()
            if lbl and lbl not in topics:
                topics.append(lbl)
    for sl, _v in sl_mod.active_sliders(slider_defs or [], slider_vals or {}):
        lbl = str(sl.get("label") or "").strip()
        if lbl and lbl not in topics:
            topics.append(lbl)
    return topics


def collect_active_modifiers(
    pill_texts: list[str] | None,
    slider_defs: list[dict[str, Any]] | None,
    slider_vals: dict[str, Any] | list[Any] | None,
) -> list[str]:
    """Collect active pill snippets and active slider step phrases for LLM context."""
    mods: list[str] = []
    for t in pill_texts or []:
        s = str(t or "").strip()
        if s and s not in mods:
            mods.append(s)
    for sl, v in sl_mod.active_sliders(slider_defs or [], slider_vals or {}):
        step_txt = str((sl.get("steps") or {}).get(sl_mod._key(v)) or "").strip()
        if step_txt and step_txt not in mods:
            mods.append(step_txt)
    return mods


def strip_addons(
    prompt: str,
    pill_defs: list[dict[str, Any]] | None = None,
    slider_defs: list[dict[str, Any]] | None = None,
) -> str:
    """Strip any known pill snippets and slider step/lock phrases from prompt."""
    text = (prompt or "").strip()
    if not text:
        return ""
    addons: list[str] = []
    for p in pill_defs or []:
        t = str(p.get("text") or "").strip()
        if t and t not in addons:
            addons.append(t)
    for sl in slider_defs or []:
        for st in (sl.get("steps") or {}).values():
            t = str(st or "").strip()
            if t and t not in addons:
                addons.append(t)
        lk = str(sl.get("lock") or "").strip()
        if lk and lk not in addons:
            addons.append(lk)
    addons.sort(key=len, reverse=True)
    if not addons:
        return text

    for ad in addons:
        pat = re.compile(
            r"(?:^|[,;.]\s*)" + re.escape(ad) + r"(?=$|[,;.])",
            re.IGNORECASE,
        )
        while True:
            new_text, n = pat.subn("", text)
            if n == 0:
                break
            text = new_text
    text = re.sub(r"\s*,\s*,\s*", ", ", text)
    return text.strip(" ,;")


def ensure_sidecar() -> None:
    """Ensure Qwen3-VL 4B llama-server is running (matches fs_tray.py flags: -c 8192 + llm_log.txt)."""
    base = config.llm_url()
    if comfy.check_llm_online(base, timeout=2.0):
        return

    with _SIDECAR_LOCK:
        if comfy.check_llm_online(base, timeout=2.0):
            return

        llm_dir = config.llm_dir()
        exe = os.path.join(llm_dir, "llama-server.exe")
        model = os.path.join(llm_dir, "models", "Qwen3-VL-4B-Q4_K_M.gguf")
        mmproj = os.path.join(llm_dir, "models", "mmproj-F16.gguf")
        if not os.path.isfile(exe):
            raise RuntimeError(f"llama-server.exe не знайдено у {llm_dir}")

        parsed = urlparse(base)
        port = str(parsed.port or 8081)

        logs_dir = config.ROOT_DIR / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        with open(logs_dir / "llm_log.txt", "a", encoding="utf-8") as log_f:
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


def _extract_choice_content(out: Any) -> str:
    if not isinstance(out, dict):
        raise RuntimeError("LLM returned unexpected response format")
    choices = out.get("choices")
    if not isinstance(choices, list) or not choices:
        err = out.get("error")
        raise RuntimeError(f"LLM returned no choices{f': {err}' if err else ''}")
    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(content, str):
        raise RuntimeError("LLM returned empty message content")
    return content.strip()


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


def complete_pill(
    label: str = "",
    text: str = "",
    tip: str = "",
    regenerate: bool = False,
    prev_text: str = "",
) -> dict[str, str]:
    """Pill autocomplete & smart regeneration: fills missing fields or regenerates non-anchor fields."""
    l_in = (label or "").strip()
    t_in = (text or "").strip()
    tip_in = (tip or "").strip()
    prev_in = (prev_text or "").strip()

    if not l_in and not t_in and not tip_in:
        raise ValueError("усі поля порожні — введіть хоча б назву, сніпет або опис")
    if not regenerate and l_in and t_in and tip_in:
        return {"label": l_in, "text": t_in, "tip": tip_in, "unchanged": True}

    has_cyrillic = bool(re.search(r"[\u0400-\u04FF]", f"{l_in} {tip_in} {t_in}"))
    target_lang = "Ukrainian" if has_cyrillic else "English"

    given = [f"Target language for LABEL and TOOLTIP: {target_lang} (SNIPPET must always be in English)"]
    if l_in:
        given.append(f"Label: {l_in}")
    if t_in:
        given.append(f"Snippet draft to enrich: {t_in}")
    if tip_in:
        given.append(f"Tooltip / description: {tip_in}")
    if prev_in and prev_in != t_in:
        given.append(
            f"Previous snippet (write a fresh, distinct phrasing with concrete visual detail; do not copy verbatim): {prev_in}"
        )

    ensure_sidecar()
    with open(PILL_COMPLETE_SYS_PROMPT, encoding="utf-8") as f:
        system = f.read()
    body = {
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": "\n".join(given)},
        ],
        "temperature": 0.75 if (regenerate or prev_in) else 0.58,
        "top_p": 0.9,
        "max_tokens": 300,
        # Random seed per request: llama-server's fixed default seed would replay
        # the identical token stream word-for-word on identical input
        "seed": random.randint(1, 2**31 - 1),
        "stream": False,
    }
    out = comfy.api(f"{config.llm_url()}/v1/chat/completions", body, timeout=120)
    raw = _extract_choice_content(out)
    filled = _parse_complete_pill(raw)
    gen_snippet = filled.get("snippet", "")
    # If t_in was empty OR caller asked to regenerate/enrich a draft snippet, use the LLM-enriched snippet
    if regenerate or not t_in:
        new_snippet = gen_snippet or t_in
    else:
        new_snippet = t_in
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
        # Random seed per request (see complete_pill) — avoids identical replays
        "seed": random.randint(1, 2**31 - 1),
        "stream": False,
    }
    out = comfy.api(f"{config.llm_url()}/v1/chat/completions", body, timeout=120)
    raw = _strip_think(_extract_choice_content(out))
    # Strip accidental markdown fences
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S).strip()
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(f"модель повернула невалідний JSON: {exc}")
    if not isinstance(parsed, dict):
        raise RuntimeError("модель повернула не JSON-об'єкт")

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
    active_modifiers: list[str] | None = None,
) -> str:
    """Expand short user edit instruction into a detailed photographic prompt using Qwen3-VL 4B."""
    ensure_sidecar()
    image_paths = [
        p
        for p in ((image_path if isinstance(image_path, (list, tuple)) else [image_path]) or [])
        if p
    ]
    content: list[dict[str, Any]] = []

    def _encode_pil_png_b64(pil_img: Any) -> str:
        from PIL import Image as _PILImage

        im = pil_img.convert("RGB")
        if max(im.size) > _VL_MAX_SIDE:
            im.thumbnail((_VL_MAX_SIDE, _VL_MAX_SIDE), _PILImage.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="PNG", optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii")

    def add_image(p: str, lbl: str) -> None:
        from PIL import Image as _PILImage

        try:
            with _PILImage.open(p) as im:
                b64 = _encode_pil_png_b64(im)
            mime = "image/png"
        except Exception:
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
            b64_preview = _encode_pil_png_b64(source)
        content.append(
            {
                "type": "text",
                "text": "This next image is a preview of the editable area. The translucent red region is the mask; keep the edit inside it when the request is local.",
            }
        )
        content.append(
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_preview}"}}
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
    mods = [str(m).strip() for m in (active_modifiers or []) if str(m or "").strip()]
    if instr:
        hint = (
            "\n\nUser instruction (follow it exactly; add only photographic detail "
            "around it, no changes it does not mention): "
            + instr
        )
        if mods:
            hint += (
                "\nExcluded attributes handled by separate modifiers appended later "
                "(do NOT describe, edit, lock, or mention these topics at all — neither their current state nor any new state): "
                + ", ".join(mods)
            )
    elif mods:
        hint = (
            "\n\nUser instruction: (no manual text — separate modifiers for these topics will be appended after your output: "
            + ", ".join(mods)
            + ". Write a concise preservation prompt keeping the person's identity, proportions, pose, clothing, lighting, "
            "and background from the base image intact, while OMITTING and NOT mentioning or describing those excluded topics at all)."
        )
    else:
        hint = (
            "\n\nUser instruction (follow it exactly; add only photographic detail "
            "around it, no changes it does not mention): "
            "(empty — describe the base image as it is; do not invent any edit)"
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
        # Random seed per request (see complete_pill) — same instruction no longer
        # replays the exact same enhanced prompt word-for-word
        "seed": random.randint(1, 2**31 - 1),
        "stream": False,
    }
    out = comfy.api(f"{config.llm_url()}/v1/chat/completions", body, timeout=300)
    text = _strip_think(_extract_choice_content(out))
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                text = str(parsed.get("rewritten_prompt") or "").strip()
        except ValueError:
            pass
    if not text:
        raise RuntimeError("enhancer повернув порожній промпт")
    return text
