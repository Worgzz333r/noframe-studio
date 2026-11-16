"""Fast enhancer sidecar: llama-server (Qwen3-VL) на 8081 + розгортання
промптів. Авто-старт при першому виклику.
(Виділено з app_comfy.py 2026-11-14, механічний спліт без зміни логіки.)"""
import os
import subprocess

import fs_config as _cfg
from comfy_api import api


LLM_DIR = _cfg.llm_dir()
LLM_PORT = 8081
QWEN_SYS_PROMPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "qwen_enhancer_prompt.txt")

# Фрагменти «вигляду» (чекбокси під промптом): домальовуються У ФІНАЛЬНИЙ
# промпт ПІСЛЯ енхансера — їх неможливо «розчинити» при перезаписі.
# Так працюють навіть коли Автопокращення вимкнене.
AUTH_SNIPPET = ("candid amateur smartphone photo look, imperfect natural lighting, "
                "authentic unretouched feel, realistic colors")
SKIN_SNIPPET = ("natural skin texture with visible pores and slight imperfections, "
                "no digital retouching")
FILM_SNIPPET = ("35mm film photo, Kodak Portra color palette, subtle film grain, "
                "analog camera aesthetic")
FACE_SNIPPET = "preserve the person's exact facial identity and features"
BODY_SNIPPET = ("consistent body condition across the whole figure: any dirt, sweat, or "
                "moisture on visible skin continues onto newly revealed skin, no perfectly "
                "clean skin under removed clothing, natural sweat and wetness continuity")
WET_SNIPPET = "freshly moisturized skin with a soft natural sheen, subtle healthy glow"
SOAKED_SNIPPET = ("soaking wet skin as if after swimming or rain, water droplets covering "
                  "the skin, drops running down the body, glistening wet look")
OILED_SNIPPET = ("skin generously coated in slick glossy body oil, wet-look shiny oiled "
                 "skin, strong specular highlights on the curves")
APOC_SNIPPET = ("post-apocalyptic look: dust, dirt smudges and grime on visible skin and "
                "clothes, worn weathered appearance, wasteland survival vibe")
VEINS_SNIPPET = ("faint blue veins visible under the skin on forearms, hands and chest, "
                 "natural micro-variation of skin tone, lifelike skin depth")
SIZE_TONE_SNIPPET = ("keep the person's exact breast size unchanged, no size reduction; "
                     "newly revealed skin matches their existing skin tone")
TONE_SNIPPET = "newly revealed skin matches their existing skin tone"

# Повзунок «Розмір грудей» (bsize -2..+2): дескриптор + замок. Нейтраль (0)
# НЕ пише нічого — згадка розміру сама провокує модель його міняти.
BSIZE_SNIPPETS = {
    -2: "noticeably smaller breasts",
    -1: "slightly smaller breasts",
    1: "slightly larger breasts",
    2: "noticeably larger breasts",
}
BSIZE_LOCK = "keep her face, waist, hips, ass and skin tone exactly unchanged"
BSIZE_LOCK_NOFACE = "keep her waist, hips, ass and skin tone exactly unchanged"
# Умовний негатив при ненейтральному повзунку (страховка до замка:
# працює на рівні дифузії на кожному кроці, а не як текст-інструкція)
BSIZE_UC = "different face, altered body proportions, changed skin tone"
NIPPLE_SNIPPET = ("prominent nipples with detailed areola, natural size and color, "
                  "symmetric anatomically correct placement centered on each breast")


def apply_look_snippets(prompt, auth=False, skin=False, film=False,
                        face=False, body=False, stone=False,
                        nipple=False, bsize=0,
                        wet=False, soaked=False, oiled=False,
                        apoc=False, veins=False):
    """Домальовує фрагменти чекбоксів у промпт (без дублів, якщо вже є).
    bsize — повзунок «Розмір грудей» (-2..+2): ненейтральне значення додає
    дескриптор + замок; «face» із замка прибирається, якщо чекбокс
    «Зберегти обличчя» увімкнений (щоб не дублювати); size-частина
    чекбокса «Точний розмір» вимикається — вона суперечить повзунку
    (tone-частина лишається)."""
    bsize = int(bsize or 0)
    parts = []
    if bsize:
        desc = BSIZE_SNIPPETS.get(bsize)
        if desc and desc not in prompt:
            parts.append(desc)
        lock = BSIZE_LOCK_NOFACE if face else BSIZE_LOCK
        if lock not in prompt:
            parts.append(lock)
        stone_snippet = TONE_SNIPPET
    else:
        stone_snippet = SIZE_TONE_SNIPPET
    for flag, snippet in ((auth, AUTH_SNIPPET), (skin, SKIN_SNIPPET),
                          (film, FILM_SNIPPET), (face, FACE_SNIPPET),
                          (body, BODY_SNIPPET),
                          (stone, stone_snippet), (nipple, NIPPLE_SNIPPET),
                          (wet, WET_SNIPPET), (soaked, SOAKED_SNIPPET),
                          (oiled, OILED_SNIPPET),
                          (apoc, APOC_SNIPPET), (veins, VEINS_SNIPPET)):
        if flag and snippet not in prompt:
            parts.append(snippet)
    return prompt + (", " + ", ".join(parts) if parts else "")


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
    hint = "\n\nUser instruction: " + (prompt or "")
    if keep_style:
        hint += "\nPreserve the source photo's lighting, colors, and photographic look."
    body = {
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": content + [{"type": "text", "text": hint}]},
        ],
        "temperature": 0.55, "max_tokens": 450, "stream": False,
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
