"""Fast enhancer sidecar: llama-server (Qwen3-VL) на 8081 + розгортання
промптів. Авто-старт при першому виклику.
(Виділено з app_comfy.py 2026-11-14, механічний спліт без зміни логіки.)"""
import os
import re
import subprocess
import tempfile

import fs_config as _cfg
from comfy_api import api


LLM_DIR = _cfg.llm_dir()
LLM_PORT = 8081
QWEN_SYS_PROMPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "qwen_enhancer_prompt.txt")
PILL_SYS_PROMPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "qwen_pill_prompt.txt")

# Тексти «вигляду» більше НЕ хардкодні: це пігулки юзера з pills.json
# (pills.py, «все з нуля» 2026-11-17), а повзунки — зі sliders.json
# (sliders.py, «як пігулки» 2026-11-18; пресет «Розмір грудей» живе там же).
# Попередні 12 вбудованих сніптів (AUTH/SKIN/FILM/...) — у git-історії.


def apply_pills(prompt, texts):
    """Домальовує у кінець промпта тексти активних пігулок (texts — список
    англійських сніптів у порядку ряду, з pills.active_texts).
    Дублі відсікаються: exact-substring проти промпта і всередині списку."""
    parts = []
    seen = set()
    for text in texts or []:
        text = str(text).strip()
        if not text or text in seen or text in prompt:
            continue
        seen.add(text)
        parts.append(text)
    if not parts:
        return prompt
    if not prompt.strip():
        return ", ".join(parts)  # порожня база: тільки чіпи, без ведучої коми
    return prompt + ", " + ", ".join(parts)


def apply_sliders(prompt, defs, vals):
    """Домальовує у кінець промпта фрази активних повзунків (sliders.json,
    драбини «значення → фраза»): для кожного слайдера зі значенням ≠ дефолту
    — фраза сходинки з steps і фраза-замок (lock) один раз; фрази-пустки
    (сходинка без тексту) нічого не пишуть. defs — видимі слайдери
    (sliders.visible(load())), vals — позиційні значення пулу (слот i ↔
    defs[i], пари ріже sliders.active_sliders). Дублі відсікаються тим самим
    exact-substring механізмом, що й apply_pills."""
    import sliders
    parts = []
    seen = set()
    for sl, v in sliders.active_sliders(defs, vals):
        text = str((sl.get("steps") or {}).get(sliders._key(v)) or "").strip()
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
        return ", ".join(parts)  # порожня база: тільки слайдери, без коми
    return prompt + ", " + ", ".join(parts)


def slider_uc(defs, vals):
    """UC-фрази активних повзунків (≠ дефолт) — у negative prompt
    (страховка на рівні дифузії, не текст-інструкція). Без дублів."""
    import sliders
    out = []
    for sl, _v in sliders.active_sliders(defs, vals):
        uc = str(sl.get("uc") or "").strip()
        if uc and uc not in out:
            out.append(uc)
    return out


def ensure_sidecar():
    """Запускає llama-server з 4B VL-моделлю, якщо ще не працює."""
    import subprocess
    try:
        api(f"http://127.0.0.1:{LLM_PORT}/health", timeout=2)
        return
    except Exception:
        pass
    exe = os.path.join(LLM_DIR, "llama-server.exe")
    model = os.path.join(LLM_DIR, "models", "Qwen3-VL-4B-Q4_K_M.gguf")
    mmproj = os.path.join(LLM_DIR, "models", "mmproj-F16.gguf")
    subprocess.Popen(
        [exe, "-m", model, "--mmproj", mmproj, "-ngl", "12",
         "--host", "127.0.0.1", "--port", str(LLM_PORT), "-c", "16384"],
        cwd=LLM_DIR, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    import time
    for _ in range(60):
        time.sleep(2)
        try:
            api(f"http://127.0.0.1:{LLM_PORT}/health", timeout=2)
            return
        except Exception:
            continue
    raise RuntimeError("llama-server не піднявся за 2 хвилини")


def expand_pill(desc):
    """Укр-опис вигляду → (англ сніпет, укр тултіп) для пігулки Студії.
    Та сама 4B-модель sidecar без фото; відповідь ДВА рядки SNIPPET:/TOOLTIP:
    (тултіп — укр пояснення для людини). Парсинг м'який: якщо модель не
    вдержала формат — весь текст іде в сніпет, тултіп порожній."""
    ensure_sidecar()
    with open(PILL_SYS_PROMPT, encoding="utf-8") as f:
        system = f.read()
    body = {
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": str(desc or "")},
        ],
        "temperature": 0.4, "max_tokens": 120, "stream": False,
    }
    out = api(f"http://127.0.0.1:{LLM_PORT}/v1/chat/completions", body, timeout=120)
    text = out["choices"][0]["message"]["content"].strip()
    # зняти <think>-блок, якщо модель його пише
    if "<think>" in text and "</think>" in text:
        text = text.split("</think>", 1)[1].strip()
    snippet, tip = "", ""
    for line in text.splitlines():
        line = line.strip().strip('"').strip()
        low = line.lower()
        if low.startswith("snippet:"):
            snippet = line[8:].strip().rstrip(".").strip()
        elif low.startswith("tooltip:"):
            tip = line[8:].strip().rstrip(".").strip()
    if not snippet:
        # формат не вдержано — весь текст як сніпет, тултіп не вигадуємо
        snippet = text.replace("\n", " ").strip().strip('"').rstrip(".").strip()
    if not snippet or len(snippet) > 300:
        raise RuntimeError("модель повернула не сніпет — спробуй переформулювати")
    return snippet, tip


PILL_COMPLETE_SYS_PROMPT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        "qwen_pill_complete_prompt.txt")


def _parse_complete(text):
    """Мʼкий парс відповіді LABEL:/SNIPPET:/TOOLTIP: для complete_pill."""
    # think-блок вирізається де б він не стояв (обрив по </think> губить
    # LABEL/SNIPPET, якщо модель вставила think між рядками)
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    out = {}
    for line in text.splitlines():
        line = line.strip().strip('"').strip()
        low = line.lower()
        for key, name in (("label:", "label"), ("snippet:", "snippet"),
                          ("tooltip:", "tooltip")):
            if low.startswith(key):
                out[name] = (line[len(key):].strip().strip('"').strip()
                             .rstrip(".").strip())
                break
    return out


def complete_pill(label, snippet, tip):
    """Автодоповнення пігулки Студії з будь-якого заданого поля: юзер вписав
    назву / сніпет / тултіп (щось одне або кілька) — модель добудує решту.
    Та сама 4B sidecar; відповідь ТРИ рядки LABEL:/SNIPPET:/TOOLTIP:.
    Повертає dict(label/snippet/tooltip); сніпет обовʼязковий — без нього
    RuntimeError. Викликається на blur — гварди (щось задано, щось порожнє)
    живуть у studio_tab, тут тільки валідність сніпета."""
    ensure_sidecar()
    given = []
    if (label or "").strip():
        given.append(f"Назва: {label.strip()}")
    if (snippet or "").strip():
        given.append(f"Сніпет: {snippet.strip()}")
    if (tip or "").strip():
        given.append(f"Тултіп: {tip.strip()}")
    if not given:
        raise ValueError("усі поля порожні — нема чого доповнювати")
    with open(PILL_COMPLETE_SYS_PROMPT, encoding="utf-8") as f:
        system = f.read()
    body = {
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": "\n".join(given)},
        ],
        "temperature": 0.4, "max_tokens": 300, "stream": False,
    }
    out = api(f"http://127.0.0.1:{LLM_PORT}/v1/chat/completions", body, timeout=120)
    text = out["choices"][0]["message"]["content"].strip()
    filled = _parse_complete(text)
    new_snippet = filled.get("snippet", "")
    if not new_snippet or len(new_snippet) > 300:
        raise RuntimeError("модель повернула не сніпет — спробуй переформулювати")
    return {"label": filled.get("label", ""), "snippet": new_snippet,
            "tooltip": filled.get("tooltip", "")}


def sleep_sidecar():
    """Кіляє llama-server: звільняє ~1-1.5 ГБ VRAM + ~4 ГБ ОЗП перед
    батч-генерацією. Безпечно з окремих хендлерів — LLM-виклики синхронні,
    під час сну in-flight запитів нема. Наступний виклик LLM чесно підніме
    заново (ensure_sidecar, ~10-15 с). Повертає кількість кіллів."""
    import psutil
    killed = 0
    for proc in psutil.process_iter(["name"]):
        try:
            if (proc.info["name"] or "").lower() == "llama-server.exe":
                proc.terminate()
                killed += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return killed


def enhance_prompt(prompt, image_path=None, keep_style=False, mask_path=None):
    """Швидкий prompt enhancer: 4B VL-модель через llama.cpp sidecar.
    Бачить фото + розгортає коротку інструкцію у детальний промпт.
    image_path — шлях або список шляхів: перше фото = база редагування,
    решта — референси (одяг / персонаж / стиль). None — t2i без референсу.
    keep_style: preserve the source photo's visual treatment.
    mask_path: optional grayscale mask; shown to the enhancer as a red overlay."""
    ensure_sidecar()
    import base64
    import mimetypes
    image_paths = [p for p in ((image_path if isinstance(image_path, (list, tuple))
                                else [image_path]) or []) if p]
    content = []

    def add_image(p, label):
        with open(p, "rb") as f:
            b64 = base64.b64encode(f.read()).decode()
        mime = mimetypes.guess_type(p)[0] or "image/png"
        content.append({"type": "text", "text": label})
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"}})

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
        add_image(preview_path, "This next image is a preview of the editable area. The translucent red region is the mask; keep the edit inside it when the request is local.")
    ref_start = 3 if mask_path and image_paths else 2
    for index, p in enumerate(image_paths[1:], start=ref_start):
        label = (f"This is image {index}, a visual reference for the requested edit. "
                 "Use only the requested attributes from it; do not copy its person or scene.")
        add_image(p, label)
    with open(QWEN_SYS_PROMPT, encoding="utf-8") as f:
        system = f.read()
    instr = (prompt or "").strip()
    hint = ("\n\nUser instruction (follow it exactly; add only photographic detail "
            "around it, no changes it does not mention): "
            + (instr if instr else
               "(empty — describe the base image as it is; do not invent any edit)"))
    if keep_style:
        hint += "\nPreserve the source photo's lighting, colors, and photographic look."
    body = {
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": content + [{"type": "text", "text": hint}]},
        ],
        "temperature": 0.35, "max_tokens": 450, "stream": False,
    }
    out = api(f"http://127.0.0.1:{LLM_PORT}/v1/chat/completions", body, timeout=300)
    text = out["choices"][0]["message"]["content"].strip()
    # зняти <think>-блок, якщо модель його пише
    if "<think>" in text and "</think>" in text:
        text = text.split("</think>", 1)[1].strip()
    # Accept a structured response defensively, but normally the enhancer returns plain text.
    if text.startswith("{"):
        try:
            text = json.loads(text).get("rewritten_prompt", "").strip()
        except ValueError:
            pass
    if not text:
        raise RuntimeError("enhancer повернув порожній промпт")
    return text
