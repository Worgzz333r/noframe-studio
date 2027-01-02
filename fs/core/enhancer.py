# -*- coding: utf-8 -*-
"""NoFrame Studio — Qwen VL 4B sidecar client, prompt composition, and Studio autocomplete."""
from __future__ import annotations

import base64
import http.client
import io
import json
import mimetypes
import os
import random
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlparse

from fs.core import comfy, config, sliders as sl_mod

_SIDECAR_LOCK = threading.Lock()
_VL_MAX_SIDE = 768


class SidecarOfflineError(RuntimeError):
    """Raised when the LLM sidecar is offline and auto-start is disabled."""


class EnhanceCancelledError(RuntimeError):
    """Raised when an active prompt enhancement request is cancelled by the client."""

_PROMPTS_DIR = config.ROOT_DIR / "fs" / "prompts"
PILL_COMPLETE_SYS_PROMPT = str(_PROMPTS_DIR / "qwen_pill_complete_prompt.txt")
SLIDER_COMPLETE_SYS_PROMPT = str(_PROMPTS_DIR / "qwen_slider_complete_prompt.txt")


def _addon_present(prompt_low: str, addon_norm: str) -> bool:
    if not addon_norm:
        return False
    return bool(
        re.search(
            r"(?:^|[\s,;.(])" + re.escape(addon_norm) + r"(?=$|[\s,;.)])",
            prompt_low,
        )
    )


def apply_pills(prompt: str, texts: list[str] | None) -> str:
    """Append active pill snippets idempotently (case-insensitive boundary dedup)."""
    parts: list[str] = []
    seen: set[str] = set()
    prompt_low = prompt.lower()
    for text in texts or []:
        s = str(text).strip().strip(" ,.")
        s_low = s.lower()
        if not s or s_low in seen or _addon_present(prompt_low, s_low):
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
        text = str((sl.get("steps") or {}).get(sl_mod._key(v)) or "").strip().strip(" ,.")
        t_low = text.lower()
        if text and t_low not in seen and not _addon_present(prompt_low, t_low):
            seen.add(t_low)
            parts.append(text)
        lock = str(sl.get("lock") or "").strip().strip(" ,.")
        l_low = lock.lower()
        if lock and l_low not in seen and not _addon_present(prompt_low, l_low):
            seen.add(l_low)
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


def assemble_prompt(
    base_prompt: str,
    pill_texts: list[str] | None,
    slider_defs: list[dict[str, Any]],
    slider_vals: dict[str, Any] | list[Any],
    *,
    has_image: bool = True,
) -> str:
    """Deterministically assemble [Base/Enhanced Prompt] + [Active Pills] + [Active Sliders]."""
    clean_base = (base_prompt or "").strip()
    has_pills = any(str(t or "").strip() for t in (pill_texts or []))
    has_sliders = bool(sl_mod.active_sliders(slider_defs, slider_vals))
    if not clean_base and (has_pills or has_sliders) and has_image:
        clean_base = "Keep all other unmentioned details of the original image unchanged"
    out = apply_pills(clean_base, pill_texts)
    out = apply_sliders(out, slider_defs, slider_vals)
    return out


def ensure_sidecar(auto_start: bool = False) -> None:
    """Ensure Qwen3-VL 4B llama-server is running, or raise SidecarOfflineError if stopped."""
    base = config.llm_url()
    if comfy.check_llm_online(base, timeout=2.0):
        return

    if not auto_start:
        raise SidecarOfflineError(
            "LLM sidecar is offline — start it first to use prompt enhancement."
        )

    with _SIDECAR_LOCK:
        config.reload_config()
        base = config.llm_url()
        if comfy.check_llm_online(base, timeout=2.0):
            return

        llm_dir = config.llm_dir()
        exe = os.path.join(llm_dir, "llama-server.exe")
        model = config.resolve_llm_file(llm_dir, config.llm_model())
        mmproj = config.resolve_llm_file(llm_dir, config.llm_mmproj())
        _, ngl = config.vram_profile_args()
        if not os.path.isfile(exe):
            raise RuntimeError(f"llama-server.exe not found in: {llm_dir}")
        if not os.path.isfile(model):
            raise RuntimeError(f"LLM model file not found: {model}")
        if not os.path.isfile(mmproj):
            raise RuntimeError(f"LLM mmproj file not found: {mmproj}")

        parsed = urlparse(base)
        host = (parsed.hostname or "").lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise SidecarOfflineError(f"Remote LLM sidecar at {base} is offline")
        port = str(parsed.port or 8081)

        logs_dir = config.ROOT_DIR / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        flags = (
            (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
            )
            if sys.platform == "win32"
            else 0
        )
        profile = config.vram_profile()
        ui_port = int((os.environ.get("FS_PORT") or "7870").strip() or "7870")
        key = (os.environ.get("FS_LLM_API_KEY") or os.environ.get("LLAMA_API_KEY") or "").strip()
        if not key:
            key = secrets.token_urlsafe(24)
            os.environ["FS_LLM_API_KEY"] = key
        cmd = comfy.build_llm_server_cmd(
            exe,
            model,
            mmproj,
            ngl=ngl,
            profile=profile,
            llm_port=port,
            ui_port=ui_port,
        )
        with open(logs_dir / "llm_log.txt", "a", encoding="utf-8") as log_f:
            proc = subprocess.Popen(
                cmd,
                cwd=llm_dir,
                env=config.sanitized_subprocess_env({"LLAMA_API_KEY": key}),
                stdout=log_f,
                stderr=subprocess.STDOUT,
                creationflags=flags,
            )
        for _ in range(60):
            if proc.poll() is not None:
                raise RuntimeError(f"llama-server exited immediately (code {proc.returncode})")
            time.sleep(2.0)
            if comfy.check_llm_online(base, timeout=2.0):
                return
            if proc.poll() is not None:
                raise RuntimeError(f"llama-server exited during startup (code {proc.returncode})")
        try:
            proc.terminate()
            proc.wait(timeout=3.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=2.0)
            except Exception:
                pass
        raise RuntimeError("llama-server did not start within 2 minutes")


def _extract_choice_finish_reason(out: Any) -> str:
    if not isinstance(out, dict):
        return ""
    choices = out.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    return str(first.get("finish_reason") or "").strip().lower()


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
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    cleaned = re.sub(r"<think>.*$", "", cleaned, flags=re.S)
    if "</think>" in cleaned:
        cleaned = cleaned.split("</think>", 1)[1]
    return cleaned.strip()


_REFUSAL_RE = re.compile(
    r"(?:"
    r"\bi\s+(?:can(?:not|['’]t)|am\s+unable\s+to|['’]m\s+unable\s+to)\s+"
    r"(?:generate|create|fulfill|assist\s+with|help\s+with|comply|process\s+this\s+request)\b"
    r"|\bi\s+must\s+decline\b"
    r"|\bdesigned\s+to\s+respect\s+boundaries\b"
    r"|\bavoid\s+creating\s+(?:explicit|inappropriate|nsfw|sexual)\b"
    r"|\b(?:explicit\s+or\s+inappropriate|sexually\s+explicit)\s+content\b"
    r"|\bagainst\s+my\s+(?:safety\s+)?guidelines\b"
    r"|\bviolates?\s+(?:my\s+|the\s+)?(?:safety|content)\s+(?:policy|guidelines)\b"
    r")",
    re.IGNORECASE,
)


def is_llm_refusal(text: str) -> bool:
    """Detect LLM safety refusal boilerplate so it is never forwarded to ComfyUI."""
    cleaned = _strip_think(str(text or "")).strip()
    if not cleaned:
        return False
    return bool(_REFUSAL_RE.search(cleaned))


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
    cancel_event: threading.Event | None = None,
) -> dict[str, str]:
    """Pill autocomplete & smart regeneration: fills missing fields or regenerates non-anchor fields."""
    l_in = (label or "").strip()
    t_in = (text or "").strip()
    tip_in = (tip or "").strip()
    prev_in = (prev_text or "").strip()

    if not l_in and not t_in and not tip_in:
        raise ValueError("All fields are empty — enter at least a label, snippet, or tooltip")
    if not regenerate and l_in and t_in and tip_in:
        return {"label": l_in, "text": t_in, "tip": tip_in, "unchanged": True}

    has_cyrillic = bool(re.search(r"[\u0400-\u04FF]", f"{l_in} {tip_in} {t_in}"))
    target_lang = "Ukrainian" if has_cyrillic else "English"

    given = [f"Target language for LABEL and TOOLTIP: {target_lang} (SNIPPET must always be in English)"]
    if l_in:
        given.append(f"Label: {l_in}")
    if t_in:
        if regenerate:
            given.append(f"Snippet draft to enrich: {t_in}")
        else:
            given.append(f"Snippet (locked, keep exact meaning as reference): {t_in}")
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
    refused = False
    best_result: dict[str, str] | None = None
    for attempt in range(2):
        if cancel_event and cancel_event.is_set():
            raise EnhanceCancelledError("Autocomplete cancelled")
        body["seed"] = random.randint(1, 2**31 - 1)
        llm_ep = f"{config.llm_url()}/v1/chat/completions"
        out = _post_llm_json(llm_ep, body, timeout=120, cancel_event=cancel_event)
        raw = _extract_choice_content(out)
        if is_llm_refusal(raw):
            refused = True
            continue
        filled = _parse_complete_pill(raw)
        gen_snippet = filled.get("snippet", "")
        # If t_in was empty OR caller asked to regenerate/enrich a draft snippet, use the LLM-enriched snippet
        if regenerate or not t_in:
            cand_snippet = gen_snippet or t_in
        else:
            cand_snippet = t_in
        if is_llm_refusal(cand_snippet):
            refused = True
            continue
        if cand_snippet and len(cand_snippet) <= 300 and not re.search(r"[\u4e00-\u9fff]", cand_snippet):
            cand_label = l_in or filled.get("label", "")
            cand_tip = tip_in or filled.get("tooltip", "")
            if best_result is None:
                best_result = {
                    "label": cand_label,
                    "text": cand_snippet,
                    "tip": cand_tip,
                }
            else:
                best_result = {
                    "label": cand_label or best_result["label"],
                    "text": cand_snippet,
                    "tip": cand_tip or best_result["tip"],
                }
            missing_meta = (not l_in and not best_result["label"]) or (not tip_in and not best_result["tip"])
            if not missing_meta or attempt == 1:
                break
    if best_result is not None:
        return best_result
    if refused:
        raise RuntimeError("LLM refused this request — edit manually or switch to an uncensored GGUF.")
    raise RuntimeError("LLM returned an invalid snippet — try rephrasing")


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
    lock_steps: bool = False,
    regenerate_steps: bool = False,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Slider autocomplete: fills empty non-default steps (or regenerates all when regenerate_steps=True and unlocked)."""
    l_in = (label or "").strip()
    if not l_in:
        raise ValueError("Enter a slider label before autocompleting")

    vals = sl_mod.scale_vals({"min": min_val, "max": max_val, "step": step})
    if not vals:
        raise ValueError("Invalid slider scale")

    def_num = min(vals, key=lambda v: abs(v - float(default)))
    def_key = sl_mod._key(def_num)
    neg_mild_to_strong = [sl_mod._key(v) for v in sorted((v for v in vals if v < def_num), reverse=True)]
    pos_mild_to_strong = [sl_mod._key(v) for v in sorted((v for v in vals if v > def_num))]
    existing_steps: dict[str, str] = {}
    for k, v in (steps or {}).items():
        val = str(v or "").strip()
        if not val:
            continue
        try:
            norm_k = sl_mod._key(float(k))
        except (TypeError, ValueError):
            norm_k = str(k).strip()
        if norm_k:
            existing_steps[norm_k] = val
    if lock_steps:
        missing_step_keys = []
    elif regenerate_steps:
        missing_step_keys = [sl_mod._key(v) for v in vals if sl_mod._key(v) != def_key]
    else:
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
        "negative_mild_to_strong": neg_mild_to_strong,
        "positive_mild_to_strong": pos_mild_to_strong,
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
    parsed: dict[str, Any] | None = None
    refused = False
    for attempt in range(2):
        if cancel_event and cancel_event.is_set():
            raise EnhanceCancelledError("Autocomplete cancelled")
        body["seed"] = random.randint(1, 2**31 - 1)
        llm_ep = f"{config.llm_url()}/v1/chat/completions"
        out = _post_llm_json(llm_ep, body, timeout=120, cancel_event=cancel_event)
        raw = _strip_think(_extract_choice_content(out))
        if is_llm_refusal(raw):
            refused = True
            if attempt == 0:
                continue
            raise RuntimeError("LLM refused this request — edit manually or switch to an uncensored GGUF.")
        # Strip accidental markdown fences
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.S).strip()
        try:
            candidate = json.loads(raw)
        except ValueError as exc:
            if attempt == 0:
                continue
            raise RuntimeError(f"LLM returned invalid JSON: {exc}")
        if not isinstance(candidate, dict):
            if attempt == 0:
                continue
            raise RuntimeError("LLM returned a non-object JSON response")
        cand_steps = candidate.get("steps")
        steps_vals = cand_steps.values() if isinstance(cand_steps, dict) else []
        eng_blob = " ".join(
            [str(candidate.get("lock") or ""), str(candidate.get("uc") or "")]
            + [str(v) for v in steps_vals]
        )
        if not re.search(r"[\u4e00-\u9fff]", eng_blob):
            parsed = candidate
            break
    if parsed is None:
        if refused:
            raise RuntimeError("LLM refused this request — edit manually or switch to an uncensored GGUF.")
        raise RuntimeError("LLM returned non-English (CJK) slider descriptors — please retry.")

    merged_steps = dict(existing_steps)
    gen_steps = parsed.get("steps") if isinstance(parsed.get("steps"), dict) else {}
    norm_gen_steps: dict[str, str] = {}
    for k, v in gen_steps.items():
        val = str(v or "").strip()
        if not val:
            continue
        try:
            norm_k = sl_mod._key(float(k))
        except (TypeError, ValueError):
            norm_k = str(k).strip()
        if norm_k:
            norm_gen_steps[norm_k] = val
    for k in missing_step_keys:
        val = norm_gen_steps.get(k, "")
        if val:
            merged_steps[k] = val

    return {
        "tip": tip_in or str(parsed.get("tip") or "").strip(),
        "steps": merged_steps,
        "lock": lock_in or str(parsed.get("lock") or "").strip(),
        "uc": uc_in or str(parsed.get("uc") or "").strip(),
    }


ENHANCER_MODES = ("strict", "balanced", "rich")

_NUDITY_RE = re.compile(
    r"(?:"
    r"\b(?:naked|nude|nudity|topless|bottomless|undress\w*|bare[- ]?chest\w*|without\s+clothes|no\s+clothes)\b"
    r"|\bstrip(?:ping|ped|\s+(?:naked|nude|down|off))\b"
    r"|\bremove\s+(?:all\s+)?(?:the\s+|her\s+|his\s+)?(?:clothes|clothing|outfit|top|shirt|bra|pants|shorts|jeans|bikini|swimwear|underwear|dress)\b(?!\s+(?:with|and\s+(?:put|wear)|except))"
    r"|\b(?:гол[ауеиі]\w*|роздяг\w*|топлес\w*|без\s+одягу|зніми\s+(?:увесь\s+|весь\s+)?(?:одяг|верх|низ|майку|футболку|штани|бікіні))\b"
    r")",
    re.IGNORECASE,
)


def _is_nudity_instruction(instruction: str) -> bool:
    return bool(instruction and _NUDITY_RE.search(instruction))


_TEXT_INTENT_RE = re.compile(
    r'(?:["«][^"»]{1,60}["»]|(?<!\w)\'[^\']{1,60}\'(?!\w)|\b(?:text|typography|lettering|logo|sign(?:board)?|caption|headline|banner|poster|watermark|subtitle|напис\w*|текст\w*|логотип\w*|вивіск\w*|шрифт\w*)\b)',
    re.IGNORECASE,
)
_LIGHTING_INTENT_RE = re.compile(
    r'\b(?:relight\w*|lighting|light\s+source|backlight\w*|rim\s+light|sunlight|sunset|sunrise|golden\s+hour|moonlight|neon|nighttime|night\s+time|daylight|cast\s+shadow\w*|освітл\w*|(?!світлофор\w*)світл(?:о|а|у|ом|і|ов\w*)|неон\w*|захід\s+сонц\w*|тінь|тіней|тіні)\b',
    re.IGNORECASE,
)
_BG_INTENT_RE = re.compile(
    r'\b(?:background|backdrop|scenery|location|environment|bokeh|blur\s+(?:the\s+)?(?:bg|background)|задн[іь]\w*\s+план\w*|фон(?:у|ом|і|ах|ами|ів)?|локаці\w*|розмий\w*\s+фон\w*)\b',
    re.IGNORECASE,
)
_CLOTHING_WORDS_RE = re.compile(
    r'\b(?:clothes|clothing|outfit|dress|jacket|coat|shirt|t-shirt|tee|top|blouse|sweater|hoodie|pants|jeans|shorts|skirt|suit|bra|underwear|bikini|swimwear|lingerie|одяг\w*|сукн\w*|куртк\w*|футболк\w*|майк\w*|штан\w*|джинс\w*|шорт\w*|спідниц\w*|костюм\w*)\b',
    re.IGNORECASE,
)
_OBJECT_INTENT_RE = re.compile(
    r'\b(?:car|vehicle|bike|motorcycle|table|chair|sofa|couch|bed|cup|mug|glass|bottle|phone|laptop|camera|book|flower|tree|building|house|room|wall|floor|window|door|sky|cloud|water|dog|cat|animal|glasses|sunglasses|hat|watch|bag|ring|tattoo|авто\w*|машин\w*|стіл|стол\w*|крісл\w*|диван\w*|чашк\w*|пляшк\w*|телефон\w*|будин\w*|стін\w*|небо|дерев\w*|окуляр\w*|капелюх\w*|сумк\w*|тату\w*)\b',
    re.IGNORECASE,
)
_PRESERVATION_RE = re.compile(
    r"\b(?:do\s+not|don['’]t|without\s+chang\w*|unchanged|preserve|keep|leave|не|залиш\w*|збереж\w*|без\s+змін)\b",
    re.IGNORECASE,
)


def _detect_edit_intent(instruction: str) -> str:
    """Classify an edit instruction into a broad visual intent for tailored few-shot grounding."""
    s = (instruction or "").strip()
    if not s:
        return "general"
    if _is_nudity_instruction(s):
        return "nudity"
    if _PRESERVATION_RE.search(s) or _CLOTHING_WORDS_RE.search(s):
        return "general"
    # A keyword can describe something to preserve or support another change.
    # Use a neutral example when several specialized categories match.
    matches = [
        name for name, pattern in (
            ("text", _TEXT_INTENT_RE),
            ("background", _BG_INTENT_RE),
            ("lighting", _LIGHTING_INTENT_RE),
            ("object", _OBJECT_INTENT_RE),
        )
        if pattern.search(s)
    ]
    return matches[0] if len(matches) == 1 else "general"


def normalize_enhancer_mode(mode: Any) -> str:
    m = str(mode or "balanced").strip().lower()
    return m if m in ENHANCER_MODES else "balanced"


_FAMILY_PROMPT_LABELS: dict[str, str] = {
    "qwen21": "Qwen Image Edit",
    "flux2_klein": "FLUX.2 Klein 4B",
    "z_image_turbo": "Z-Image-Turbo",
}


def build_enhancer_system_prompt(
    *,
    has_image: bool,
    has_mask: bool = False,
    has_refs: bool = False,
    mode: str = "balanced",
    instruction: str = "",
    infer_breast_size: bool = True,
    family: str | None = None,
) -> str:
    """Dynamically assemble a concise, context-targeted system prompt for Qwen3-VL 4B."""
    mode = normalize_enhancer_mode(mode)
    fam_key = str(family or "qwen21").strip().lower()
    target_model_label = _FAMILY_PROMPT_LABELS.get(fam_key, "Qwen Image Edit")
    sections: list[str] = [
        f"You rewrite a short user instruction into a clear, concrete visual prompt for {target_model_label}.",
        (
            "Core rules: The user instruction is the ONLY source of requested changes. "
            "Understand it in any language, including mixed-language phrases. "
            "Write the visual instructions in concrete English and copy requested inscriptions verbatim in their original script. "
            "Preserve all explicit changes, exclusions, and instructions to keep things unchanged. "
            "Keep counts, colors, directions, and reference attributes tied to the requested objects. "
            "Never soften or widen the request, introduce new objects, or invent changes. "
            "Preserving every requirement takes priority over brevity and visual detail."
        ),
    ]

    if mode == "strict":
        sections.append(
            "Style (Strict): State the exact request in one concise sentence when possible. "
            "Use more space when needed for explicit constraints. Include essential visible continuity only; omit filler, atmosphere, and camera talk."
        )
    elif mode == "rich":
        sections.append(
            "Style (Rich): Use vivid photographic detail for the requested change, generally in 2–3 sentences. "
            "Describe lighting, shadows, or materials only when requested or visible and relevant to the edit."
        )
    else:
        sections.append(
            "Style (Balanced): Cover the exact request with clear, grounded photographic detail, generally in 1–2 sentences. "
            "Include only the visible details needed to make the edit fit the source."
        )

    if not has_image:
        sections.append(
            "Text-to-Image mode: No base image is provided. Write a direct image-generation prompt from the user's request without pretending to see a reference photo. Return one plain paragraph (no JSON, no labels)."
        )
        return "\n\n".join(sections)

    sections.append(
        "Image Edit mode: First inspect the base image carefully. "
        "Protect structural context only: keep the person's facial identity, pose, framing, composition, lighting, and background intact unless targeted. "
        "NEVER lock or add unrequested preservation claims about clothing items, untouched skin smoothness/cleanliness, hair neatness, or body proportions (except naming what stays on in partial clothing removal), because separate modifier snippets may be appended after your output. "
        "When adding a surface effect (sweat, oil, mud, makeup, wetness), describe that zone AS IT LOOKS AFTER the effect lands — never lock its pre-existing clean/dry state."
    )

    sections.append(
        "Scene, lighting & surface continuity: First assess camera angle and perspective (front/side/back/top), directional light sources, cast shadows crossing the edit zone (from arms, hair, windows, foliage, or nearby objects), reflections/speculars, and adjacent surface material (skin tone and real marks like freckles, tan lines, mud, sweat, tattoos; or fabric weave, metal, wood, glass, foliage). "
        "Whenever an edit reveals, replaces, or modifies a surface, carry those exact real traits, cast shadows, and light falloff seamlessly onto the edited zone. "
        "NEVER write vague placeholders like 'existing surface conditions' or 'natural surface details from the base image', and NEVER invent marks, lighting, or details that contradict the base photo."
    )

    sections.append(
        "Clothing & outfit edits: For outfit swaps ('wear X', 'put on X', 'replace clothes with X'), describe replacing the old garments with the requested outfit fitted naturally to the person's pose and proportions — NEVER write 'nude' or 'undressed' when the user asks to wear clothing. "
        "Only describe bare skin or nudity when explicitly requested."
    )

    intent = _detect_edit_intent(instruction)
    is_nudity = intent == "nudity"
    if is_nudity:
        size_rule = (
            "Inspect the visible chest contour and overall body build ONLY when the front chest is actually visible to the camera (front or front-three-quarter view), and state the matching real breast size explicitly (e.g. flat/petite, small modest, medium, or full/large breasts) instead of defaulting to generic medium breasts — unless the user already requested a specific size or loose oversized clothing completely hides the contour."
            if infer_breast_size
            else "Do NOT state a specific breast size (petite/small/medium/large), because a separate breast-size modifier will be appended."
        )
        sections.append(
            "Nudity / clothing removal: First check the camera angle and body orientation in the base image. Describe ONLY the bare anatomy physically visible from that angle — NEVER invent front anatomy on a rear/back view. "
            "If facing away (back/rear view): describe bare back, shoulder blades, spine, waist (and bare buttocks if bottoms are also removed) — NEVER mention breasts, chest, or nipples. "
            "If front or front-angle view: state the resulting bare anatomy directly (exposed breasts, bare torso, fully nude) instead of euphemisms, keeping nipple/areola anatomy natural and symmetrical (or unchanged if already visible). "
            + size_rule + " "
            "Keep limb thickness and pose unchanged. "
            "For full 'naked'/'nude' (without limiting to top or bottom), remove ALL clothing completely. "
            "For partial removal (e.g. 'topless', 'remove top only'), state both what is removed and what stays on without widening into full nudity."
        )

    if has_mask:
        sections.append(
            "Mask boundary: The tinted preview of Image 1 identifies the only editable region. "
            "Describe the edit and its target as they should appear in the finished image. Omit the mask, tint, and any editor markings from the prompt."
        )

    if has_refs:
        sections.append(
            "Visual references: Image 1 is the base image to edit; Image 2 (and Image 3, if provided) are extra visual reference images. "
            "Apply only the requested attributes to the target in Image 1. Borrowing a shape leaves the target's color, material, and other attributes as they are unless the user asks to change them. "
            "Do not replace the whole target or copy unrelated objects from the reference. "
            "For every requested transfer, state the exact Image N next to the attribute to take from it. Keep each attribute paired with its requested source. "
            'Always keep the exact labels Image 1, Image 2 (and Image 3, if used) verbatim in "prompt" — never replace them with vague phrases like "the scene" or "the reference".'
        )

    if is_nudity:
        size_obs = ", medium-full chest contour under fitted tank top" if infer_breast_size else ""
        size_phrase = (
            "medium-full natural breasts with realistic nipples"
            if infer_breast_size
            else "exposed bare breasts with natural symmetrical nipples"
        )
        if mode == "strict":
            ex1_line = (
                f'{{"observed": "woman outdoors in sunlight, warm tanned skin with dark mud smudges on arms and legs{size_obs}, wearing tank top and shorts", '
                f'"prompt": "Remove her tank top and shorts completely so she is fully nude with {size_phrase}; match her warm tanned skin and dark mud smudges, keeping pose, identity, and sunlight unchanged."}}'
            )
            ex2_line = '{"observed": "back view of woman facing away indoors, directional window light casting a diagonal shadow across her upper back, pale skin, wearing a black t-shirt and jeans", "prompt": "Remove her black t-shirt so her bare back, shoulder blades, and waist are exposed while her jeans, pose, and diagonal window shadow stay unchanged across her pale skin."}'
        elif mode == "rich":
            ex1_line = (
                f'{{"observed": "woman outdoors in late-afternoon sunlight, warm tanned skin with smeared dark mud streaks on arms and legs{size_obs}, wearing a fitted tank top and shorts", '
                f'"prompt": "Remove her tank top and shorts completely, leaving her fully nude with {size_phrase} and unchanged limb thickness while preserving her exact pose, facial identity, and outdoor setting. Warm golden sunlight rakes across her skin, casting soft directional shadows that highlight her bare chest, torso, and hips in the same warm tanned tone with smeared dark mud streaks matching her arms and legs. Clean realistic skin pores, natural photographic detail, and shallow depth of field stay cohesive across the entire photograph."}}'
            )
            ex2_line = '{"observed": "back view of woman facing away indoors, directional window light casting a diagonal shadow across her upper back, pale skin, wearing a black t-shirt and jeans", "prompt": "Remove her black t-shirt completely, exposing her bare back, shoulder blades, and waist while keeping her jeans, hair, posture, and indoor setting unchanged. Directional window light and the dark diagonal cast shadow continue uninterrupted across her newly exposed pale skin with natural shadow falloff and fine skin texture."}'
        else:
            ex1_line = (
                f'{{"observed": "woman outdoors in warm sunlight, warm tanned skin with dark mud smudges on arms and legs{size_obs}, wearing a fitted tank top and shorts", '
                f'"prompt": "Remove her tank top and shorts completely, leaving her fully nude with {size_phrase} while her pose, facial identity, warm sunlight, and background stay unchanged; the newly exposed chest, torso, and hips continue the same warm tanned skin tone and smeared dark mud smudges visible on her arms and legs, with unchanged limb thickness."}}'
            )
            ex2_line = '{"observed": "back view of woman facing away indoors, directional window light casting a diagonal shadow across her upper back, pale skin, wearing a black t-shirt and jeans", "prompt": "Remove her black t-shirt completely so her bare back, shoulder blades, and waist are exposed while her jeans, hair, pose, and background stay unchanged; her pale skin tone and the diagonal window light and cast shadow continue uninterrupted across her bare back."}'
        examples_block = f"Example 1:\n{ex1_line}\nExample 2:\n{ex2_line}"
    elif intent == "text":
        if mode == "strict":
            ex1_line = '{"observed": "angled storefront glass window in overcast daylight, weathered wooden frame, existing painted text", "prompt": "Replace the painted window text with crisp white serif lettering reading \\"OPEN DAILY\\", matching the glass angle, subtle reflections, and overcast lighting."}'
        elif mode == "rich":
            ex1_line = '{"observed": "angled storefront glass window in soft overcast daylight, subtle street reflections across the glass, weathered dark wooden frame", "prompt": "Replace the existing storefront lettering with clean, hand-painted white serif text reading \\"OPEN DAILY\\" aligned accurately to the window perspective. Keep the weathered dark wooden frame, subtle daytime street reflections gliding across the glass surface, and soft overcast shadow depth unchanged with natural photographic sharpness."}'
        else:
            ex1_line = '{"observed": "angled storefront glass window in overcast daylight with subtle reflections and weathered wooden frame", "prompt": "Replace the existing lettering on the glass window with crisp white serif text reading \\"OPEN DAILY\\" aligned to the window perspective, preserving the wooden frame and subtle glass reflections."}'
        ex2_line = '{"observed": "indoor portrait with soft window light, pale clear skin, cluttered room behind", "prompt": "Keep facial identity, pose, and window light unchanged; soften the cluttered room behind into smooth bokeh."}'
        examples_block = f"Example 1:\n{ex1_line}\nExample 2:\n{ex2_line}"
    elif intent == "lighting":
        if mode == "strict":
            ex1_line = '{"observed": "portrait on overcast city street, flat cool daylight, dark coat, neutral concrete background", "prompt": "Relight the scene with warm golden sunset light from the right, casting soft warm highlights across her face and coat with cool blue-gray ambient shadows, keeping pose and identity unchanged."}'
        elif mode == "rich":
            ex1_line = '{"observed": "outdoor portrait on an overcast city street, cool flat ambient light, dark wool coat, concrete buildings behind", "prompt": "Transform the flat overcast lighting into warm late-afternoon golden sunlight raking across the scene from the right, creating soft amber highlights along her cheekbone, hair, and wool coat while deep cool ambient shadows settle naturally on the opposite side. Keep her facial identity, expression, pose, clothing, and city background unchanged with authentic photographic contrast and crisp natural lighting."}'
        else:
            ex1_line = '{"observed": "outdoor portrait in flat cool overcast daylight, dark wool coat, city street behind", "prompt": "Relight the scene with warm golden sunset light coming from the right, adding natural amber rim highlights and soft directional shadows across her face and coat while keeping her identity, pose, outfit, and street background intact."}'
        ex2_line = '{"observed": "indoor portrait with soft window light, pale clear skin, cluttered room behind", "prompt": "Keep facial identity, pose, and window light unchanged; soften the cluttered room behind into smooth bokeh."}'
        examples_block = f"Example 1:\n{ex1_line}\nExample 2:\n{ex2_line}"
    elif intent == "background":
        if mode == "strict":
            ex1_line = '{"observed": "close-up subject in front of plain gray wall, soft cool overhead light, sharp focus", "prompt": "Replace the plain gray wall with a blurred evening Tokyo street glowing with warm neon signs, adding subtle matching rim light along the subject\'s edges while keeping identity and pose unchanged."}'
        elif mode == "rich":
            ex1_line = '{"observed": "medium portrait against a plain gray indoor wall, soft cool top light, crisp foreground focus", "prompt": "Replace the plain gray wall behind the subject with a vibrant evening Tokyo street filled with softly out-of-focus neon signs, wet pavement reflections, and warm shopfront glow. Preserve the subject\'s exact facial identity, pose, clothing, and foreground sharpness while blending subtle warm magenta and cyan rim light naturally along their shoulders and hair."}'
        else:
            ex1_line = '{"observed": "medium portrait against a plain gray wall under soft cool lighting", "prompt": "Replace the plain gray background with a shallow-depth evening Tokyo street glowing with out-of-focus neon lights, wrapping subtle matching rim light onto the subject\'s edges while keeping their identity, pose, and clothing unchanged."}'
        ex2_line = '{"observed": "indoor portrait with soft window light, pale clear skin, cluttered room behind", "prompt": "Keep facial identity, pose, and window light unchanged; soften the cluttered room behind into smooth bokeh."}'
        examples_block = f"Example 1:\n{ex1_line}\nExample 2:\n{ex2_line}"
    elif intent == "object":
        if mode == "strict":
            ex1_line = '{"observed": "red sedan parked on wet asphalt under cloudy sky, crisp reflections, soft contact shadow beneath", "prompt": "Repaint the red sedan matte charcoal black while keeping all sky reflections, body lines, wheels, wet asphalt, and contact shadow underneath unchanged."}'
        elif mode == "rich":
            ex1_line = '{"observed": "glossy red sedan parked on damp asphalt under an overcast sky, soft diffused reflections along the hood and doors, dark contact shadow underneath", "prompt": "Change the red sedan\'s body paint to a sleek matte charcoal black finish while keeping the chrome trim, headlights, wheels, license plate, damp asphalt, and surrounding street unchanged. Diffused cloudy-sky reflections follow the matte contours softly and the dark contact shadow beneath the car stays grounded and natural."}'
        else:
            ex1_line = '{"observed": "glossy red sedan parked on damp asphalt under overcast sky with sky reflections and dark shadow beneath", "prompt": "Repaint the red sedan matte charcoal black while keeping its body shape, trim, wheels, damp asphalt, and dark contact shadow underneath unchanged, with soft overcast sheen across the matte panels."}'
        ex2_line = '{"observed": "indoor portrait with soft window light, pale clear skin, cluttered room behind", "prompt": "Keep facial identity, pose, and window light unchanged; soften the cluttered room behind into smooth bokeh."}'
        examples_block = f"Example 1:\n{ex1_line}\nExample 2:\n{ex2_line}"
    elif mode == "strict":
        examples_block = (
            'Example 1:\n'
            '{"observed": "two matching curtains in a room with window light", "prompt": "Recolor only the left curtain green; leave the right curtain and lighting unchanged."}\n'
            'Example 2:\n'
            '{"observed": "gray fabric with a fine diagonal weave", "prompt": "Remove the small mark in the selected area while retaining the diagonal weave."}'
        )
    elif mode == "rich":
        examples_block = (
            'Example 1:\n'
            '{"observed": "two woven curtains with soft light showing their folds", "prompt": "Recolor only the left curtain green. Let the existing window light show the same weave, highlights, and shadows across its folds. Leave the right curtain and the room lighting unchanged."}\n'
            'Example 2:\n'
            '{"observed": "gray fabric with a fine diagonal weave visible around a small mark", "prompt": "Remove the small mark in the selected area. Continue the fine diagonal weave through that spot, matching the surrounding gray color and soft shadows."}'
        )
    else:
        examples_block = (
            'Example 1:\n'
            '{"observed": "two woven curtains with soft window light across their folds", "prompt": "Recolor only the left curtain green, retaining the fabric weave and the light and shadows in its folds. Keep the right curtain and the lighting unchanged."}\n'
            'Example 2:\n'
            '{"observed": "gray fabric with a fine diagonal weave", "prompt": "Remove the small mark in the selected area and match the diagonal weave to the surrounding fabric."}'
        )

    if has_refs and not is_nudity:
        if mode == "strict":
            ref_ex2 = '{"observed": "indoor portrait in cool dim light; Image 2 shows warm golden sunset light", "prompt": "Change the lighting in Image 1 to match the warm golden glow of Image 2 while keeping identity, pose, and background unchanged."}'
        elif mode == "rich":
            ref_ex2 = '{"observed": "indoor portrait in cool dim ambient light; Image 2 shows warm golden sunset light from the right", "prompt": "Change the lighting in Image 1 to match the warm golden sunset mood of Image 2, casting soft directional amber highlights along the subject while deep cool shadows settle naturally on the opposite side. Keep facial identity, pose, clothing, and background unchanged."}'
        else:
            ref_ex2 = '{"observed": "indoor portrait in cool dim light; Image 2 shows warm golden sunset light", "prompt": "Change the lighting in Image 1 to match the warm golden sunset mood of Image 2, adding soft amber highlights across the face while keeping facial identity, pose, and background unchanged."}'
        examples_block = re.sub(r"Example 2:\n.*", f"Example 2:\n{ref_ex2}", examples_block)

    sections.append(
        'Output format: Return ONLY a single valid JSON object with two string keys and nothing else:\n'
        f'{{"observed": "brief factual note of camera angle/orientation (front/side/back view) and what is visibly on/around the edit zone (skin tone, directional light & cast shadows, clothing, any real dirt/sweat/tattoos)", "prompt": "final English edit prompt for {target_model_label} grounded in observed details"}}\n\n'
        + examples_block
    )
    return "\n\n".join(sections)


def _extract_json_str_field(text: str, pattern: str, trunc_pattern: str | None = None) -> str:
    m = re.search(pattern, text, flags=re.S)
    if m:
        try:
            return str(json.loads(f'"{m.group(1)}"')).strip()
        except ValueError:
            return m.group(1).replace('\\"', '"').replace("\\n", " ").strip()
    if trunc_pattern:
        m_trunc = re.search(trunc_pattern, text, flags=re.S)
        if m_trunc:
            raw_val = m_trunc.group(1).rstrip("\\")
            try:
                val = str(json.loads(f'"{raw_val}"'))
            except ValueError:
                val = raw_val.replace('\\"', '"').replace("\\n", " ")
            return val.strip().rstrip(",").strip()
    return ""


def _parse_enhancer_json(raw_text: str) -> tuple[str, str]:
    """Extract (prompt, observed) from JSON ({observed, prompt}) or plain-text fallback."""
    text = _strip_think(raw_text or "")
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    if not text:
        return "", ""
    if not text.startswith("{"):
        brace_idx = text.find("{")
        if brace_idx > 0 and re.search(r'"(?:prompt|rewritten_prompt|observed)"\s*:', text[brace_idx:]):
            text = text[brace_idx:]
    if text.startswith("{"):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                raw_val = parsed.get("prompt")
                if not isinstance(raw_val, str) or not raw_val.strip():
                    raw_val = parsed.get("rewritten_prompt")
                raw_obs = parsed.get("observed")
                val = raw_val.strip() if isinstance(raw_val, str) else ""
                obs = raw_obs.strip() if isinstance(raw_obs, str) else ""
                if val:
                    return val, obs
                return "", obs
        except ValueError:
            obs = _extract_json_str_field(text, r'"observed"\s*:\s*"((?:\\.|[^"\\])*)"')
            val = _extract_json_str_field(
                text,
                r'"(?:prompt|rewritten_prompt)"\s*:\s*"((?:\\.|[^"\\])*)"',
                r'"(?:prompt|rewritten_prompt)"\s*:\s*"((?:\\.|[^"\\])+)$',
            )
            m_loose = re.search(r'"(?:prompt|rewritten_prompt)"\s*:\s*"(.*)"\s*\}\s*$', text, flags=re.S)
            if m_loose:
                loose_val = m_loose.group(1).replace('\\"', '"').replace("\\n", " ").strip()
                if len(loose_val) > len(val):
                    val = loose_val
            if val:
                return val, obs
        return "", ""
    return text, ""


def _parse_enhancer_output(raw_text: str) -> str:
    """Extract the final prompt string from JSON ({observed, prompt}) or plain-text fallback."""
    return _parse_enhancer_json(raw_text)[0]


def _post_llm_json(
    url: str,
    body: dict[str, Any],
    timeout: float = 300.0,
    cancel_event: threading.Event | None = None,
) -> Any:
    """POST JSON to llama-server, aborting the socket promptly if cancel_event is set."""
    auth_hdrs = comfy.llm_auth_headers(url)
    if cancel_event is None:
        return comfy.api(url, body, timeout=timeout, headers=auth_hdrs) if auth_hdrs else comfy.api(url, body, timeout=timeout)
    if cancel_event.is_set():
        raise EnhanceCancelledError("Prompt enhance cancelled")

    parsed = urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(host, port, timeout=timeout)
    done_event = threading.Event()

    def _watch_cancel() -> None:
        while not done_event.is_set():
            if cancel_event.wait(0.1):
                while not done_event.is_set():
                    try:
                        sock = getattr(conn, "sock", None)
                        if sock is not None:
                            try:
                                sock.shutdown(socket.SHUT_RDWR)
                            except OSError:
                                pass
                            sock.close()
                    except Exception:
                        pass
                    try:
                        conn.close()
                    except Exception:
                        pass
                    if done_event.wait(0.05):
                        return
                return

    watcher = threading.Thread(target=_watch_cancel, daemon=True)
    watcher.start()
    try:
        payload = json.dumps(body).encode("utf-8")
        if cancel_event.is_set():
            raise EnhanceCancelledError("Prompt enhance cancelled")
        conn.request("POST", path, body=payload, headers={"Content-Type": "application/json", **auth_hdrs})
        resp = conn.getresponse()
        raw_bytes = resp.read()
        if cancel_event.is_set():
            raise EnhanceCancelledError("Prompt enhance cancelled")
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        if resp.status >= 400:
            raise RuntimeError(f"LLM HTTP {resp.status}: {raw_text[:200]}")
        return json.loads(raw_text) if raw_text else {}
    except EnhanceCancelledError:
        raise
    except Exception:
        if cancel_event.is_set():
            raise EnhanceCancelledError("Prompt enhance cancelled") from None
        raise
    finally:
        done_event.set()
        try:
            conn.close()
        except Exception:
            pass


_QUOTED = re.compile(r"""«([^»]+)»|„([^“”]+)[“”]|“([^”]+)”|"([^"]+)"|(?<!\w)'(.+?)'(?!\w)|‘(.+?)’(?!\w)""")
_INSCRIPTION = re.compile(
    r"\b(?:text|inscription|caption|label|lettering|signs?|signage|reads?|say[s]?|write|print|spell|"
    r"logo|poster|banner|headline|watermark|subtitle|"
    r"напис\w*|текст\w*|надпис\w*|напиш\w*|вивіск\w*|друкуй\w*|логотип\w*|постер\w*|банер\w*|заголов\w*|водян\w*\s+знак\w*|субтитр\w*|"
    r"napis\w*|tekst\w*|szyld\w*|etykiet\w*|wydrukuj\w*|"
    r"aufschrift\w*|inschrift\w*|beschrift\w*|schreib\w*|druck\w*|schild\w*|"
    r"escrib\w*|inscripci[oó]n\w*|texto\w*|letrero\w*|r[oó]tulo\w*|imprim\w*)\b",
    re.I,
)
_CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_MEASURE = re.compile(
    r"(?<!\w)(\d+(?:[.,]\d+)?)\s*(mm|cm|km|m|kg|px|pixels?|мм|см|км|м|кг|піксел\w*|piks\w*|p[ií]xel\w*)\b",
    re.I,
)
_SOURCE = re.compile(r"\bImage\s+(\d+)\b", re.I)


def inscription_spans(instruction: str):
    """Keep reference aliases and measurements literal inside display text."""
    masked = _QUOTED.sub(lambda m: " " * len(m.group(0)), instruction)
    for match in _QUOTED.finditer(instruction):
        m_start, m_end = match.span()
        inner = instruction[m_start + 1:m_end - 1]
        c_start = 0
        for idx in range(m_start - 1, -1, -1):
            if masked[idx] in ".!?\n;":
                c_start = idx + 1
                break
        c_end = len(instruction)
        for idx in range(m_end, len(instruction)):
            if masked[idx] in ".!?\n;":
                c_end = idx
                break
        context = masked[c_start:m_start] + " " + masked[m_end:c_end]
        if _INSCRIPTION.search(context) or _CJK_RE.search(inner):
            yield (m_start, m_end)


_ATTRIBUTE = (
    r"color|colour|колір|kolor\w*|farbe|"
    r"shape|форм[уа]|kształt\w*|form[ae]?|"
    r"texture|текстур[ау]|tekstur\w*|textur\w*|"
    r"fabric|тканин[ау]|tkanin\w*|stoff\w*|tela|tejido"
)
_PREPOSITION = r"from|of|з|із|від|z|ze|aus|von|de"
_SOURCE_FIRST = re.compile(
    rf"\b(?:{_PREPOSITION})\s+Image\s+(\d+)[,:]?\s+"
    rf"(?:(?:take|use|візьми|weź|nimm|toma|the|die|der|das|el|la)\s+){{0,2}}"
    rf"({_ATTRIBUTE})\b(?!\s+(?:{_PREPOSITION})\b)",
    re.I,
)
_TRANSFER = re.compile(
    rf"\b({_ATTRIBUTE})\s+"
    r"(?:(?:palette|design|structure|assignment[s]?|texture)\s+)?"
    rf"(?:{_PREPOSITION})\s+(?:both\s+)?Image\s+(\d+)\b",
    re.I,
)


_CLAUSE_SPLIT_RE = re.compile(
    r"[.!?\n;,]|\b(?:but|however|except|instead|rather|але|проте|крім|однак|натомість)\b"
    r"|\b(?:and|і|й|та)\s+(?=(?:use|apply|take|transfer|copy|add|keep|preserve|make|give|bring|borrow|"
    r"використ\w*|застосу\w*|візьм\w*|перенес\w*|скопію\w*|дода\w*|залиш\w*|збереж\w*)\b)",
    re.I,
)
_NEGATION_RE = re.compile(
    r"\b(?:do\s+not|don['’]t|never|avoid|without|no|not|не|без|уникай\w*|ні)\b",
    re.I,
)
_ATTR_KEYWORDS: dict[str, tuple[str, ...]] = {
    "color": ("color", "colour", "palette", "hue", "tone", "колір", "кольор", "kolor", "farbe"),
    "shape": ("shape", "silhouette", "form", "geometry", "форм", "kształt"),
    "texture": ("texture", "surface", "grain", "pattern", "текстур", "tekstur", "textur"),
    "fabric": ("fabric", "material", "cloth", "textile", "тканин", "tkanin", "stoff", "tela", "tejido"),
}


def _norm_attr_name(attribute: str) -> str:
    if attribute.startswith(("форм", "shape", "kształt", "form")):
        return "shape"
    if attribute.startswith(("fabric", "тканин", "tkanin", "stoff", "tela", "tejido")):
        return "fabric"
    if attribute.startswith(("текстур", "texture", "tekstur", "textur")):
        return "texture"
    return "color"


def _split_attribute_sources(text: str) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    positive: dict[str, set[str]] = {}
    negated: dict[str, set[str]] = {}
    lower = text.lower()
    raw_matches: list[tuple[int, str, str]] = []
    for m in _TRANSFER.finditer(lower):
        raw_matches.append((m.start(), m.group(1), m.group(2)))
    for m in _SOURCE_FIRST.finditer(lower):
        raw_matches.append((m.start(), m.group(2), m.group(1)))
    for start_pos, attribute, number in raw_matches:
        prefix = lower[:start_pos]
        split_pos = 0
        for sm in _CLAUSE_SPLIT_RE.finditer(prefix):
            split_pos = sm.end()
        clause = prefix[split_pos:]
        name = _norm_attr_name(attribute)
        if _NEGATION_RE.search(clause):
            negated.setdefault(name, set()).add(number)
        else:
            positive.setdefault(name, set()).add(number)
    return positive, negated


def _attribute_sources(text: str) -> dict[str, set[str]]:
    positive, _negated = _split_attribute_sources(text)
    return positive


def _positive_sources(text: str) -> set[str]:
    """Return Image N references that appear in non-negated clauses."""
    out: set[str] = set()
    lower = text.lower()
    for m in _SOURCE.finditer(text):
        prefix = lower[:m.start()]
        split_pos = 0
        for sm in _CLAUSE_SPLIT_RE.finditer(prefix):
            split_pos = sm.end()
        clause = prefix[split_pos:]
        if not _NEGATION_RE.search(clause):
            out.add(m.group(1))
    return out


_UNITS = {"мм": "mm", "см": "cm", "км": "km", "м": "m", "кг": "kg"}
_UNIT_PATTERNS = {
    "mm": r"(?:mm|millimet(?:er|re)s?)",
    "cm": r"(?:cm|centimet(?:er|re)s?)",
    "km": r"(?:km|kilomet(?:er|re)s?)",
    "m": r"(?:m|met(?:er|re)s?)",
    "kg": r"(?:kg|kilograms?)",
    "px": r"(?:px|pixels?)",
}


def _parse_measure(match: re.Match) -> tuple[str, str]:
    num = match.group(1).replace(",", ".")
    raw_unit = match.group(2).lower()
    if raw_unit in _UNITS:
        unit = _UNITS[raw_unit]
    elif raw_unit in _UNIT_PATTERNS:
        unit = raw_unit
    else:
        unit = "px"
    return (num, unit)


def _missing_details(
    candidate: str,
    details: list[str],
    sources: set[str],
    measures: list[tuple[str, str]] | None = None,
) -> list[str]:
    missing = []
    for detail in details:
        pattern = re.escape(detail)
        if detail[0].isalnum():
            pattern = r"(?<!\w)" + pattern
        if detail[-1].isalnum():
            pattern += r"(?!\w)"
        if not re.search(pattern, candidate):
            missing.append(detail)
    for num, unit in measures or []:
        num_pat = re.escape(num).replace(r"\.", "[.,]")
        if not re.search(rf"(?<!\w){num_pat}\s*{_UNIT_PATTERNS[unit]}(?![A-Za-z0-9_])", candidate, re.I):
            missing.append(f"{num} {unit}")
    present = set(_SOURCE.findall(candidate))
    missing.extend(f"Image {number}" for number in sorted(sources - present))
    return missing


def enhance_prompt(
    prompt: str,
    image_path: str | list[str] | None = None,
    keep_style: bool = False,
    mask_path: str | None = None,
    mode: str = "balanced",
    infer_breast_size: bool = True,
    cancel_event: threading.Event | None = None,
    meta_out: dict[str, Any] | None = None,
    family: str | None = None,
    is_local_crop: bool = False,
) -> str:
    """Expand short user edit instruction into a detailed photographic prompt using Qwen3-VL 4B."""
    instr = (prompt or "").strip()
    if not instr:
        raise ValueError("prompt instruction must not be empty")
    if cancel_event and cancel_event.is_set():
        raise EnhanceCancelledError("Prompt enhance cancelled")
    ensure_sidecar()
    eff_mode = normalize_enhancer_mode(mode)
    image_paths = [
        p
        for p in ((image_path if isinstance(image_path, (list, tuple)) else [image_path]) or [])
        if p
    ]

    def _encode_pil_vl_b64(pil_img: Any, max_side: int = _VL_MAX_SIDE, quality: int = 88) -> tuple[str, str]:
        from PIL import Image as _PILImage

        im = pil_img.convert("RGB")
        if max(im.size) > max_side:
            im.thumbnail((max_side, max_side), _PILImage.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=quality)
        return base64.b64encode(buf.getvalue()).decode("ascii"), "image/jpeg"

    def _build_image_content(max_side: int = _VL_MAX_SIDE, quality: int = 88, include_mask_crop: bool = True) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []

        def add_image(p: str, lbl: str) -> None:
            from PIL import Image as _PILImage, ImageOps as _ImageOps

            try:
                with _PILImage.open(p) as im:
                    im.load()
                    oriented = _ImageOps.exif_transpose(im)
                    b64, mime = _encode_pil_vl_b64(oriented, max_side=max_side, quality=quality)
            except Exception:
                with open(p, "rb") as f:
                    b64 = base64.b64encode(f.read()).decode("ascii")
                mime = mimetypes.guess_type(p)[0] or "image/png"
            parts.append({"type": "text", "text": lbl})
            parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})

        if image_paths:
            add_image(image_paths[0], "This is Image 1, the base image to edit.")
        if mask_path and image_paths:
            from PIL import Image as _PILImage, ImageOps as _ImageOps

            with _PILImage.open(image_paths[0]) as source, _PILImage.open(mask_path) as mask:
                source.load()
                mask.load()
                source = _ImageOps.exif_transpose(source).convert("RGBA")
                mask = _ImageOps.exif_transpose(mask).convert("L")
                if mask.size != source.size:
                    mask = mask.resize(source.size, _PILImage.Resampling.NEAREST)
                bbox = mask.getbbox()
                overlay = _PILImage.new("RGBA", source.size, (255, 45, 45, 0))
                overlay.putalpha(mask.point(lambda value: int(value * 0.48)))
                preview_full = source.copy()
                preview_full.alpha_composite(overlay)
                b64_preview, mime_preview = _encode_pil_vl_b64(preview_full, max_side=max_side, quality=quality)
                small_crop_b64: tuple[str, str] | None = None
                if include_mask_crop and bbox and len(image_paths) == 1:
                    sw, sh = source.size
                    bx0, by0, bx1, by1 = bbox
                    mask_frac = ((bx1 - bx0) * (by1 - by0)) / float(max(1, sw * sh))
                    if 0.0 < mask_frac < 0.18 and max(sw, sh) >= 512:
                        pad_x = max(32, int((bx1 - bx0) * 0.35))
                        pad_y = max(32, int((by1 - by0) * 0.35))
                        cx0, cy0 = max(0, bx0 - pad_x), max(0, by0 - pad_y)
                        cx1, cy1 = min(sw, bx1 + pad_x), min(sh, by1 + pad_y)
                        crop_im = preview_full.crop((cx0, cy0, cx1, cy1))
                        small_crop_b64 = _encode_pil_vl_b64(crop_im, max_side=min(512, max_side), quality=quality)
            parts.append(
                {
                    "type": "text",
                    "text": "This is a mask preview of Image 1, not a separate reference image. Edit only within the marked area.",
                }
            )
            parts.append(
                {"type": "image_url", "image_url": {"url": f"data:{mime_preview};base64,{b64_preview}"}}
            )
            if small_crop_b64 is not None:
                parts.append(
                    {
                        "type": "text",
                        "text": "This is a zoomed-in detail view of the same masked region of Image 1 (not a separate reference image).",
                    }
                )
                parts.append(
                    {"type": "image_url", "image_url": {"url": f"data:{small_crop_b64[1]};base64,{small_crop_b64[0]}"}}
                )

        for index, p in enumerate(image_paths[1:], start=2):
            lbl = (
                f"This is Image {index}, a visual reference for the requested edit. "
                "Use only the requested attributes from it; do not copy its person or scene."
            )
            add_image(p, lbl)
        return parts

    # Cap per-image resolution proactively when sending 3+ images so llama-server stays within KV batch budget
    init_max_side = 576 if (len(image_paths) + (1 if (mask_path and image_paths) else 0)) >= 3 else _VL_MAX_SIDE
    content = _build_image_content(max_side=init_max_side, quality=88, include_mask_crop=True)

    system = build_enhancer_system_prompt(
        has_image=bool(image_paths),
        has_mask=bool(mask_path and image_paths),
        has_refs=len(image_paths) > 1,
        mode=eff_mode,
        instruction=instr,
        infer_breast_size=infer_breast_size,
        family=family,
    )

    hint = (
        "\n\nUser instruction (follow it literally; no unrequested changes): "
        + instr
    )
    if keep_style:
        hint += "\nPreserve the source photo's lighting, colors, and photographic look."
    if is_local_crop:
        hint += (
            "\nNote: generation runs on a tight crop around the masked region — "
            "describe the target change locally rather than by full-frame edge positions."
        )

    # Translate units only in prose. A printed "3 см" must keep its alphabet.
    details = []
    prose_parts = []
    start = 0
    for left, right in inscription_spans(instr):
        prose_parts.append(instr[start:left])
        details.append(instr[left + 1:right - 1])
        start = right
    prose_parts.append(instr[start:])
    instruction_prose = " ".join(prose_parts)
    measures = list(dict.fromkeys(_parse_measure(m) for m in _MEASURE.finditer(instruction_prose)))
    details = list(dict.fromkeys(details))
    sources = _positive_sources(instruction_prose)
    transfers, neg_transfers = _split_attribute_sources(instruction_prose)
    if transfers:
        hint += "\nUse these exact phrases once each in a single concise transfer instruction: " + ", ".join(
            f"{name} from Image {n}" for name, numbers in transfers.items() for n in sorted(numbers)
        )
        if set(transfers.keys()) == {"shape"}:
            hint += (
                "\nKeep all unrequested attributes of Image 1 unchanged "
                "(such as its original color, material, and accessories); "
                "do not describe unrequested colors or accessories from the reference."
            )
    elif len(image_paths) > 1 and sources:
        hint += (
            "\nName only the requested attributes as the edit targets, not the whole object. "
            "Keep all unrequested attributes of Image 1 unchanged, and do not mention "
            "unrequested colors or accessories from the reference."
        )
    if neg_transfers:
        hint += "\nDo NOT transfer these forbidden attributes: " + ", ".join(
            f"{name} from Image {n}" for name, numbers in neg_transfers.items() for n in sorted(numbers)
        )
    if sources:
        req_refs = ", ".join(f"Image {n}" for n in sorted(sources))
        hint += (
            '\nRequired image references (include verbatim in "prompt", '
            f'do not replace with "the scene" or "the reference"): {req_refs}'
        )
    if details:
        hint += "\nRequired literal strings: " + json.dumps(details, ensure_ascii=False)
    if measures:
        hint += "\nRequired measurements: " + ", ".join(f"{n} {u}" for n, u in measures)

    temp_map = {"strict": 0.15, "balanced": 0.35, "rich": 0.65}
    body = {
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": content + [{"type": "text", "text": hint}]},
        ],
        "temperature": temp_map.get(eff_mode, 0.35),
        "max_tokens": 550 if image_paths else 450,
        "seed": random.randint(1, 2**31 - 1),
        "stream": False,
    }

    text = ""
    refused = False
    saw_cjk = False
    saw_truncated = False
    missing = []
    did_mtmd_shrink = False
    for attempt in range(2):
        missing = []
        if cancel_event and cancel_event.is_set():
            raise EnhanceCancelledError("Prompt enhance cancelled")
        body["seed"] = random.randint(1, 2**31 - 1)
        try:
            out = _post_llm_json(
                f"{config.llm_url()}/v1/chat/completions",
                body,
                timeout=300,
                cancel_event=cancel_event,
            )
        except RuntimeError as exc:
            err_low = str(exc).lower()
            if image_paths and not did_mtmd_shrink and any(tok in err_low for tok in ("mtmd", "memory slot", "decode image", "context")):
                did_mtmd_shrink = True
                print("[ENHANCER] MTMD/context error — retrying with downscaled 448px VL image (no mask crop)", flush=True)
                if meta_out is not None:
                    meta_out["degraded_vision"] = True
                smaller_content = _build_image_content(max_side=448, quality=80, include_mask_crop=False)
                hint_block = body["messages"][-1]["content"][-1]
                body["messages"][-1]["content"] = smaller_content + [hint_block]
                out = _post_llm_json(
                    f"{config.llm_url()}/v1/chat/completions",
                    body,
                    timeout=300,
                    cancel_event=cancel_event,
                )
            else:
                raise
        finish_reason = _extract_choice_finish_reason(out)
        if finish_reason == "length":
            saw_truncated = True
            body["messages"][-1]["content"][-1]["text"] = (
                hint
                + "\nYour previous response was cut off by the token limit. "
                "Return a shorter, complete JSON object in 1-2 concise sentences."
            )
            continue
        candidate, observed = _parse_enhancer_json(_extract_choice_content(out))
        if is_llm_refusal(candidate):
            refused = True
            continue
        if not candidate:
            continue
        missing = _missing_details(candidate, details, sources, measures)
        if transfers or neg_transfers:
            actual_pos, _actual_neg = _split_attribute_sources(candidate)
            cand_low = candidate.lower()
            all_transfer_srcs = {n for nums in transfers.values() for n in nums}
            multi_bound = len(transfers) >= 2 and len(all_transfer_srcs) >= 2
            cand_clauses = (
                re.split(r"[.!?\n;,]|\b(?:and|but|while|whereas|with|та|і|але)\b", cand_low, flags=re.I)
                if multi_bound
                else []
            )
            for attribute, expected in transfers.items():
                # Reject explicit source contradictions and responses that drop the attribute entirely
                actual_for_attr = actual_pos.get(attribute, set())
                wrong_src = actual_for_attr - expected
                kws = _ATTR_KEYWORDS.get(attribute, (attribute,))
                attr_mentioned = any(kw in cand_low for kw in kws)
                binding_ok = True
                if multi_bound and not (actual_for_attr and actual_for_attr <= expected):
                    conflicting_srcs = all_transfer_srcs - expected
                    binding_ok = False
                    for cl in cand_clauses:
                        if not any(kw in cl for kw in kws):
                            continue
                        cl_srcs = set(_SOURCE.findall(cl))
                        if (cl_srcs & expected) and not (cl_srcs & conflicting_srcs):
                            binding_ok = True
                            break
                if wrong_src or not attr_mentioned or not binding_ok:
                    missing.extend(f"{attribute} from Image {n}" for n in sorted(expected))
            for attribute, forbidden in neg_transfers.items():
                leaked = actual_pos.get(attribute, set()) & forbidden
                if leaked:
                    missing.extend(f"do not use {attribute} from Image {n}" for n in sorted(leaked))
        if missing:
            body["messages"][-1]["content"][-1]["text"] = (
                hint
                + "\nYour previous draft omitted required exact strings: "
                + json.dumps(missing, ensure_ascii=False)
                + '. Rewrite the full JSON with every one of those exact strings appearing verbatim in "prompt".'
            )
            body["temperature"] = max(float(body.get("temperature", 0.35)), 0.35)
            continue
        prose = candidate
        for detail in sorted(details, key=len, reverse=True):
            prose = prose.replace(detail, "")
        if _CJK_RE.search(prose):
            saw_cjk = True
            continue
        if candidate:
            text = candidate
            if meta_out is not None and observed:
                meta_out["observed"] = observed
            break
    if not text and saw_truncated and not missing:
        raise RuntimeError(
            "LLM enhancer output was truncated by the token limit — simplify the instruction or enter Final Prompt manually."
        )
    if not text and missing:
        raise RuntimeError(
            "Enhance lost required details: " + ", ".join(missing)
            + ". Enter the corrected Final Prompt before generating."
        )
    if not text and refused:
        raise RuntimeError("LLM refused this prompt — edit manually or switch to an uncensored GGUF.")
    if not text and saw_cjk:
        raise RuntimeError("LLM enhancer returned non-English (CJK) output — please retry.")
    if not text:
        raise RuntimeError("LLM enhancer returned an empty prompt.")
    return text
