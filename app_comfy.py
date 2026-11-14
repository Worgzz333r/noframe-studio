# -*- coding: utf-8 -*-
"""Генератор зображень: Gradio-інтерфейс + ComfyUI як бекенд.

Потрібен запущений ComfyUI:  python D:\\AI\\ComfyUI\\main.py --port 8188
Запуск інтерфейсу:           .venv/Scripts/python app_comfy.py
"""
import json
import os
import random
import shutil
import tempfile
import threading
import time
import urllib.parse
import urllib.request

import gradio as gr

# кастомні компоненти редизайну (канвас маски + вкладка Qwen)
from fs_common import make_confirm, progress_pct, reset_progress
from mask_canvas import decode_canvas
from qwen_tab import AUTO_MAX_SIDE, build_qwen_tab

COMFY = "http://127.0.0.1:8188"
COMFY_STARTING_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "comfy_starting.flag")
COMFY_OUT = r"D:\AI\ComfyUI\output"
COMFY_INPUT = r"D:\AI\ComfyUI\input"
QWEN_UNET = "qwen_image_2.1_int8_convrot.safetensors"
QWEN_UNET_UC_INT8 = "qwen-image-2.1-UC-Q6_K-int8.safetensors"
QWEN_UNET_UC_Q4 = "qwen-image-2.1-UC-Q4_K_M.gguf"
# модель → (лоадер, файл): uc_int8 — конвертована convert_uc_convrot.py,
# нативні kitchen-ядра; uc_q4 — GGUF через ComfyUI-GGUF (повільніший).
# Старе значення «uc» (видалений Q6_K GGUF) фолбачиться на uc_int8.
UC_UNETS = {"uc_q4": QWEN_UNET_UC_Q4}
QWEN_CLIP = "qwen3vl_8b_w4a8.safetensors"
QWEN_VAE = "qwen_image_2.1_vae_bf16.safetensors"
LLM_DIR = r"D:\AI\llm"
LLM_PORT = 8081
QWEN_SYS_PROMPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "qwen_enhancer_prompt.txt")


def api(url, data=None, timeout=30):
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def list_loras():
    folder = r"D:\AI\ComfyUI\models\loras"
    if not os.path.isdir(folder):
        return ["(без LoRA)"]
    files = [f for f in os.listdir(folder) if f.endswith((".safetensors", ".cpt", ".pt"))]
    return ["(без LoRA)"] + sorted(files)


def upload_image(path):
    """Завантажує локальний файл у ComfyUI і повертає ім'я для LoadImage."""
    import mimetypes
    import uuid

    name = f"edit_{uuid.uuid4().hex[:8]}{os.path.splitext(path)[1] or '.png'}"
    mime = mimetypes.guess_type(path)[0] or "image/png"
    boundary = uuid.uuid4().hex
    with open(path, "rb") as f:
        content = f.read()
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="image"; filename="{name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"{COMFY}/upload/image", data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=120) as r:
        json.loads(r.read())
    return name


def fit_size(image_path, max_side=1024, multiple=16, min_side=256):
    """Розмір генерації: пропорції референсу, довша сторона <= max_side,
    обидві кратні multiple."""
    from PIL import Image
    with Image.open(image_path) as im:
        w, h = im.size
    scale = min(1.0, max_side / max(w, h))
    w = max(min_side, round(w * scale / multiple) * multiple)
    h = max(min_side, round(h * scale / multiple) * multiple)
    return w, h


def build_qwen_workflow(image_names, prompt, seed, steps=25, cfg=1.0,
                        width=1024, height=1024, lora=None, lora_strength=1.0,
                        denoise=1.0, mask_name=None, upscale=None,
                        mask_feather_pct=4.0, upscale_method="lanczos",
                        model="int8"):
    """Qwen Image 2.1 — генерація/редагування в одній моделі (локальний
    аналог nano banana). image_names: список імен у ComfyUI (0..3 шт).
    prompt вже фінальний (за потреби розгорнутий sidecar-LLM).
    model: "int8" — штатна, "uc_int8" — UC, конвертована в int8_convrot,
    "uc_q4" — UC GGUF через ComfyUI-GGUF. Значення «uc» (видалений
    Q6_K GGUF) з персистів браузерів мапиться на uc_int8."""
    if model == "uc":
        model = "uc_int8"
    model_src = ["3", 0]
    if model in UC_UNETS:
        wf3 = {"class_type": "UnetLoaderGGUF", "inputs": {"unet_name": UC_UNETS[model]}}
    elif model == "uc_int8":
        wf3 = {"class_type": "UNETLoader", "inputs": {
            "unet_name": QWEN_UNET_UC_INT8, "weight_dtype": "default"}}
    else:
        wf3 = {"class_type": "UNETLoader", "inputs": {
            "unet_name": QWEN_UNET, "weight_dtype": "default"}}
    wf = {
        "1": {"class_type": "CLIPLoader", "inputs": {
            "clip_name": QWEN_CLIP, "type": "qwen_image"}},
        "2": {"class_type": "VAELoader", "inputs": {"vae_name": QWEN_VAE}},
        "3": wf3,
    }
    if lora:
        wf["3b"] = {"class_type": "LoraLoaderModelOnly", "inputs": {
            "model": model_src, "lora_name": lora,
            "strength_model": float(lora_strength)}}
        model_src = ["3b", 0]
    wf["4"] = {"class_type": "ModelSamplingAuraFlow", "inputs": {
        "model": model_src, "shift": 3.1}}
    if image_names:
        # edit-флоу: референс масштабується, вшивається в conditioning
        # (EditPlus) і використовується як латент (VAEEncode)
        for i, name in enumerate(image_names[:3]):
            wf[str(10 + i)] = {"class_type": "LoadImage", "inputs": {"image": name}}
            wf[str(15 + i)] = {"class_type": "ImageScale", "inputs": {
                "image": [str(10 + i), 0], "upscale_method": "lanczos",
                "width": int(width), "height": int(height), "crop": "disabled"}}
        wf["20"] = {"class_type": "TextEncodeQwenImageEditPlus", "inputs": {
            "clip": ["1", 0], "prompt": prompt, "vae": ["2", 0],
            "image1": ["15", 0]}}
        if len(image_names[:3]) > 1:
            for i in range(1, len(image_names[:3])):
                wf["20"]["inputs"][f"image{i + 1}"] = [str(15 + i), 0]
        wf["25"] = {"class_type": "VAEEncode", "inputs": {
            "pixels": ["15", 0], "vae": ["2", 0]}}
        latent = ["25", 0]
        positive, negative = ["20", 0], ["26", 0]
        wf["26"] = {"class_type": "TextEncodeQwenImageEditPlus", "inputs": {
            "clip": ["1", 0], "prompt": "", "vae": ["2", 0],
            "image1": ["15", 0]}}
    else:
        # t2i-флоу: all-in-one нода дає positive/negative/latent
        wf["20"] = {"class_type": "TextEncodeQwenImage21", "inputs": {
            "clip": ["1", 0], "prompt": prompt, "negative_prompt": "",
            "resolution": int(max(width, height))}}
        latent, positive, negative = ["20", 2], ["20", 0], ["20", 1]
    wf["21"] = {"class_type": "KSampler", "inputs": {
        "seed": int(seed), "steps": int(steps), "cfg": float(cfg),
        "sampler_name": "euler", "scheduler": "simple",
        "denoise": float(denoise),
        "model": ["4", 0], "positive": positive, "negative": negative,
        "latent_image": latent}}
    wf["22"] = {"class_type": "VAEDecode", "inputs": {
        "samples": ["21", 0], "vae": ["2", 0]}}
    if mask_name:
        # маска: змінюється лише замальована зона, решта — піксель-в-піксель
        # з оригіналу. Розширення й розтушування залежать від масштабу рендера.
        blur_radius = max(1, min(31, round(max(width, height) *
                                           max(1.0, min(6.0, float(mask_feather_pct))) / 200)))
        grow_px = max(4, round(blur_radius * 0.5))
        wf["30"] = {"class_type": "LoadImage", "inputs": {"image": mask_name}}
        wf["31"] = {"class_type": "ImageScale", "inputs": {
            "image": ["30", 0], "upscale_method": "lanczos",
            "width": int(width), "height": int(height), "crop": "disabled"}}
        wf["32"] = {"class_type": "ImageToMask", "inputs": {
            "image": ["31", 0], "channel": "red"}}
        wf["33"] = {"class_type": "GrowMask", "inputs": {
            "mask": ["32", 0], "expand": grow_px, "tapered_corners": True}}
        wf["34"] = {"class_type": "MaskToImage", "inputs": {"mask": ["33", 0]}}
        wf["35"] = {"class_type": "ImageBlur", "inputs": {
            "image": ["34", 0], "blur_radius": blur_radius,
            "sigma": max(0.5, round(blur_radius * 0.4, 1))}}
        wf["36"] = {"class_type": "ImageToMask", "inputs": {
            "image": ["35", 0], "channel": "red"}}
        wf["40"] = {"class_type": "ImageCompositeMasked", "inputs": {
            "destination": ["15", 0], "source": ["22", 0],
            "x": 0, "y": 0, "resize_source": False, "mask": ["36", 0]}}
        out_img = ["40", 0]
    else:
        out_img = ["22", 0]
    raw_img = out_img  # рендер до апскейлу (для «до/після» в Історії)
    if upscale:
        ref_w, ref_h = int(upscale[0]), int(upscale[1])
        # За замовчуванням — чисте масштабування Lanczos. AI-модель лишається
        # окремою опцією, бо може домальовувати ореоли й текстури.
        if str(upscale_method).lower() == "ultrasharp":
            wf["41"] = {"class_type": "UpscaleModelLoader", "inputs": {
                "model_name": "4x-UltraSharp.pth"}}
            wf["42"] = {"class_type": "ImageUpscaleWithModel", "inputs": {
                "upscale_model": ["41", 0], "image": out_img}}
            image_to_scale = ["42", 0]
        else:
            image_to_scale = out_img
        wf["43"] = {"class_type": "ImageScale", "inputs": {
            "image": image_to_scale, "upscale_method": "lanczos",
            "width": ref_w, "height": ref_h, "crop": "disabled"}}
        out_img = ["43", 0]
    wf["23"] = {"class_type": "SaveImage", "inputs": {
        "filename_prefix": "qwen", "images": out_img}}
    if upscale:
        wf["24"] = {"class_type": "SaveImage", "inputs": {
            "filename_prefix": "qwen_raw", "images": raw_img}}
    return wf


def _wait_output(prompt_id, err_label, node_id=None):
    import time
    while True:
        time.sleep(1.5)
        hist = api(f"{COMFY}/history/{prompt_id}")
        if prompt_id in hist:
            outputs = hist[prompt_id].get("outputs", {})
            status = hist[prompt_id].get("status", {})
            if status.get("status_str") == "error":
                raise RuntimeError(f"ComfyUI повідомив помилку {err_label}")
            if node_id is not None:
                if node_id not in outputs:
                    continue  # нода ще не віддала результат
                outputs = {node_id: outputs[node_id]}
            if outputs:
                for node in outputs.values():
                    for img in node.get("images", []):
                        q = urllib.parse.urlencode({
                            "filename": img["filename"],
                            "subfolder": img["subfolder"],
                            "type": img["type"]})
                        url = f"{COMFY}/view?{q}"
                        path, _ = urllib.request.urlretrieve(url)
                        return path
    raise RuntimeError(f"таймаут {err_label}")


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
        "temperature": 0.2, "max_tokens": 300, "stream": False,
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


def _to_image_file(obj, name):
    """Приймає шлях / numpy-масив / PIL-Image → шлях до PNG-файлу."""
    from PIL import Image as PILImage
    import numpy as np
    if isinstance(obj, str):
        return obj
    p = os.path.join(tempfile.gettempdir(), name)
    if isinstance(obj, np.ndarray):
        PILImage.fromarray(obj).save(p, format="PNG")
    else:
        obj.save(p, format="PNG")
    return p


def _mask_to_binary(mask_layer, out_path):
    """Шар пензля з ImageMask (RGBA, альфа = замальоване) → ч/б маска.
    Повертає шлях, або None якщо маска порожня (нічого намальовано)."""
    import numpy as np
    from PIL import Image as PILImage
    if isinstance(mask_layer, np.ndarray):
        a = mask_layer
    else:
        with PILImage.open(mask_layer) as m:
            a = np.array(m.convert("RGBA"))
    if a.shape[-1] == 4:
        binary = ((a[..., 3] > 0) * 255).astype("uint8")
    else:
        binary = (a[..., 0] > 0).astype("uint8") * 255
    if (binary > 0).sum() < 100:  # менше 100 пікселів = порожній шар
        return None
    PILImage.fromarray(binary, mode="L").save(out_path, format="PNG")
    return out_path


def _prepare_masked_qwen_crop(image_path, mask_path, max_side, upscale):
    """Підготуйте локальний кроп навколо маски й збережіть його на диск.

    Пікселі поза виділеною зоною не проходять через модель: після локального
    редагування кроп повертається на незмінений робочий кадр.
    """
    import uuid
    from PIL import Image as PILImage

    with PILImage.open(image_path) as src:
        original = src.convert("RGB")
    work_size = original.size if upscale else fit_size(image_path, max_side=max_side)
    if original.size != work_size:
        original = original.resize(work_size, PILImage.Resampling.LANCZOS)
    with PILImage.open(mask_path) as m:
        mask = m.convert("L")
    if mask.size != work_size:
        mask = mask.resize(work_size, PILImage.Resampling.NEAREST)
    bbox = mask.getbbox()
    if not bbox:
        return None

    width, height = work_size
    margin = max(64, round(max(width, height) * 0.18))
    left, top, right, bottom = bbox
    x0 = max(0, ((left - margin) // 16) * 16)
    y0 = max(0, ((top - margin) // 16) * 16)
    x1 = min(width, ((right + margin + 15) // 16) * 16)
    y1 = min(height, ((bottom + margin + 15) // 16) * 16)

    # Маленькі виділення потребують достатньо фото навколо, щоб модель бачила
    # контекст і могла природно домалювати край зміни.
    min_crop = min(256, width, height)
    for axis in (0, 1):
        lo, hi, limit = (x0, x1, width) if axis == 0 else (y0, y1, height)
        if hi - lo < min_crop:
            center = (lo + hi) // 2
            lo = max(0, ((center - min_crop // 2) // 16) * 16)
            hi = min(limit, ((lo + min_crop + 15) // 16) * 16)
            lo = max(0, hi - min_crop) if hi == limit and hi - lo < min_crop else lo
            if axis == 0:
                x0, x1 = lo, hi
            else:
                y0, y1 = lo, hi

    token = uuid.uuid4().hex
    crop_path = os.path.join(tempfile.gettempdir(), f"qwen_mask_crop_{token}.png")
    crop_mask_path = os.path.join(tempfile.gettempdir(), f"qwen_mask_crop_mask_{token}.png")
    original.crop((x0, y0, x1, y1)).save(crop_path, "PNG")
    mask.crop((x0, y0, x1, y1)).save(crop_mask_path, "PNG")
    return crop_path, crop_mask_path, (x0, y0, x1, y1), original


def _decode_data_url(data, name):
    """data:image/...;base64 → шлях до тимчасового файлу, None якщо порожньо."""
    import base64
    if not data or "," not in data:
        return None
    p = os.path.join(tempfile.gettempdir(), name)
    with open(p, "wb") as f:
        f.write(base64.b64decode(data.split(",", 1)[1]))
    return p


def enhance_only(photo_data, prompt, keep_style=False):
    """Кнопка «✨ Покращити»: показує результат enhancer'а ДО генерації,
    юзер може відредагувати і тільки тоді запускати."""
    photo = _decode_data_url(photo_data, "qwen_enh_photo.png")
    return enhance_prompt(prompt, photo, keep_style=keep_style)


def qwen_generate(image_paths, prompt, steps=25, seed=-1, enhance=True,
                  lora="(без LoRA)", lora_strength=1.0, denoise=1.0,
                  keep_style=False, final_prompt="", mask_path=None,
                  max_side=1024, upscale=False, mask_feather_pct=4.0,
                  upscale_method="lanczos", model="int8"):
    # Gradio ImageMask приходить словником {background, layers, composite};
    # звичайне фото — рядок; без фото — None. Значення можуть бути і шляхами,
    # і numpy-масивами — нормалізуємо все в шляхи до файлів.
    import numpy as np
    from PIL import ImageFile
    ImageFile.LOAD_TRUNCATED_IMAGES = True
    prompt_raw = prompt
    mask_layer = None
    if isinstance(image_paths, dict):
        bg = image_paths.get("background")
        layers = image_paths.get("layers")
        if isinstance(layers, (list, tuple)):
            mask_layer = layers[0] if len(layers) else None
        else:
            mask_layer = layers
        if isinstance(bg, str):
            image_paths = [bg]
        elif isinstance(bg, np.ndarray):
            image_paths = [_to_image_file(bg, "qwen_bg.png")]
        else:
            image_paths = []
    elif isinstance(image_paths, str):
        image_paths = [image_paths] if image_paths else []
    elif not image_paths:
        image_paths = []
    original_ref_path = image_paths[0] if image_paths else None
    if seed is None or seed < 0:
        seed = random.randint(0, 2**32 - 1)

    if mask_path is None and mask_layer is not None and image_paths:
        tmp = os.path.join(tempfile.gettempdir(), "qwen_mask.png")
        mask_path = _mask_to_binary(mask_layer, tmp)

    # оригінальна маска і референси (до мутацій кропу) — для повного
    # збереження в історію, щоб перегенерація відтворювала прогон повністю
    orig_mask_path = mask_path
    orig_ref_files = list(image_paths[1:]) if len(image_paths) > 1 else []

    crop_ctx = None
    if mask_path and image_paths:
        crop_ctx = _prepare_masked_qwen_crop(image_paths[0], mask_path, max_side, upscale)
        if crop_ctx:
            crop_path, mask_path, crop_box, work_image = crop_ctx
            image_paths = [crop_path] + image_paths[1:]

    up_size = None
    if image_paths:
        width, height = fit_size(image_paths[0], max_side=max_side)
        if upscale:
            from PIL import Image as _RefImage
            with _RefImage.open(image_paths[0]) as _ref:
                up_size = _ref.size
    else:
        width = height = 1024
    if final_prompt and final_prompt.strip():
        # юзер вже бачив/редагував промпт (кнопка ✨) — беремо як є
        prompt = final_prompt.strip()
    elif enhance:
        prompt = (enhance_prompt(prompt, image_paths, keep_style=keep_style,
                                 mask_path=mask_path)
                  if image_paths else prompt)
    names = [upload_image(p) for p in image_paths]
    mask_name = None
    if mask_path:  # готова ч/б маска (біле = змінити) з кастомного редактора
        mask_name = upload_image(mask_path)
    lora_name = None if not lora or lora.startswith("(") else lora
    wf = build_qwen_workflow(names, prompt, seed, steps,
                             width=width, height=height,
                             lora=lora_name, lora_strength=lora_strength,
                             denoise=denoise, mask_name=mask_name,
                             upscale=up_size,
                             mask_feather_pct=mask_feather_pct,
                             upscale_method=upscale_method, model=model)
    res = api(f"{COMFY}/prompt", {"prompt": wf}, timeout=60)
    path = _wait_output(res["prompt_id"], "qwen-генерації", node_id="23")
    raw_download = None
    if up_size:
        try:
            raw_download = _wait_output(res["prompt_id"], "qwen-raw", node_id="24")
        except Exception as e:
            print("raw render save error:", e)
    if crop_ctx:
        from PIL import Image as _PILImage
        x0, y0, x1, y1 = crop_box
        with _PILImage.open(path) as rendered:
            rendered = rendered.convert("RGB")
            if rendered.size != (x1 - x0, y1 - y0):
                rendered = rendered.resize((x1 - x0, y1 - y0), _PILImage.Resampling.LANCZOS)
            work_image.paste(rendered, (x0, y0))
        import uuid
        stitched_path = os.path.join(tempfile.gettempdir(), f"qwen_mask_result_{uuid.uuid4().hex}.png")
        work_image.save(stitched_path, "PNG")
        path = stitched_path
    return _log_and_return("qwen", prompt, {"steps": steps, "seed": seed, "denoise": denoise, "lora": lora, "lora_strength": lora_strength, "enhance": enhance, "keep_style": keep_style, "mask": bool(mask_name), "mask_crop": bool(crop_ctx), "max_side": max_side, "upscale": bool(up_size), "upscale_method": upscale_method if up_size else "off", "model": model, "refs": max(0, len(image_paths) - 1)}, original_ref_path, path, str(seed), prompt_raw, raw_download, mask_path=orig_mask_path, ref_files=orig_ref_files)


def qwen_generate_data(photo_data, mask_data, prompt, steps=25, seed=-1,
                       enhance=True, lora="(без LoRA)", lora_strength=1.0,
                       denoise=1.0, keep_style=False, final_prompt=""):
    """Обгортка для кастомного canvas-редактора маски: фото і маска приходять
    data-URL через приховані текстові поля (пишуться з JS)."""
    img = _decode_data_url(photo_data, "qwen_custom_photo.png")
    mask = _decode_data_url(mask_data, "qwen_custom_mask.png")
    return qwen_generate([img] if img else [], prompt, steps=steps, seed=seed,
                         enhance=enhance, lora=lora, lora_strength=lora_strength,
                         denoise=denoise, keep_style=keep_style,
                         final_prompt=final_prompt, mask_path=mask)


def _pil_tmp(img, name):
    """PIL-картинка з канваса -> тимчасовий файл (або None)."""
    if img is None:
        return None
    p = os.path.join(tempfile.gettempdir(), name)
    img.save(p)
    return p


def _canvas_value(image_path):
    """Шлях до картинки → JSON-значення канваса mask_canvas (без маски):
    {"image": dataURL-jpeg, "mask": null, "w", "h"}. JPEG 0.9 — щоб value
    не роздувався (PNG 1024² ~1.5МБ → base64; jpeg ~0.3МБ)."""
    import base64, io
    from PIL import Image as _PILImage
    with _PILImage.open(image_path) as im:
        im = im.convert("RGB")
        w, h = im.size
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90)
    url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    return json.dumps({"image": url, "mask": None, "w": int(w), "h": int(h)})


def qwen_run_canvas(editor_value, prompt, final_prompt, auto_enhance,
                    keep_style, lora, lora_strength, denoise, steps, seed,
                    max_side="1024", upscale=False, ref2=None, ref3=None,
                    resolution_scale=100, mask_feather_pct=4.0,
                    upscale_method="lanczos", model="int8"):
    """Обробник кнопки «Запустити Qwen» для канваса mask_canvas:
    editor_value — JSON-рядок {image, mask, w, h} з компонента.
    ref2/ref3 — шляхи до референсів (одяг / персонаж / стиль) або None:
    перше фото = латент-база (композиція), решта — conditioning."""
    img, mask = decode_canvas(editor_value)
    photo = _pil_tmp(img, "qwen_canvas_photo.png")
    maskp = _pil_tmp(mask, "qwen_canvas_mask.png")
    refs = [r for r in (ref2, ref3) if r]
    # без фото на канвасі перший референс стає базою (його поза/композиція)
    if not photo and refs:
        photo, refs = refs[0], refs[1:]
    try:
        seed_i = int(float(str(seed)))
    except (TypeError, ValueError):
        seed_i = -1
    try:
        steps_i = int(float(steps))
    except (TypeError, ValueError):
        steps_i = 25
    if str(max_side).strip().lower() == "авто":
        # розмір оригіналу (фото з канваса або перший референс), але довша
        # сторона не більше AUTO_MAX_SIDE — інакше 8ГБ VRAM переповняються
        src = None
        if img is not None:
            src = img.size
        elif refs:
            from PIL import Image as _RefImage
            with _RefImage.open(refs[0]) as _ref:
                src = _ref.size
        longer = max(src) if src else AUTO_MAX_SIDE
        max_side_i = min(longer, AUTO_MAX_SIDE)
    else:
        try:
            max_side_i = int(float(str(max_side)))
        except (TypeError, ValueError):
            max_side_i = 768
    max_side_i = max(256, int(round(max_side_i / 16) * 16))
    return qwen_generate(([photo] if photo else []) + refs, prompt,
                         steps=steps_i, seed=seed_i,
                         enhance=bool(auto_enhance), lora=lora,
                         lora_strength=float(lora_strength or 1.0),
                         denoise=float(denoise or 1.0),
                         keep_style=bool(keep_style),
                         final_prompt=final_prompt or "", mask_path=maskp,
                         max_side=max_side_i, upscale=bool(upscale),
                         mask_feather_pct=float(mask_feather_pct or 4.0),
                         upscale_method=upscale_method, model=model)


def qwen_enhance_canvas(editor_value, prompt, keep_style=False, ref2=None, ref3=None):
    """«Покращити промпт» для канваса mask_canvas: показує результат
    enhancer'а ДО генерації, юзер може відредагувати фінальний промпт.
    Референси передаються далі — enhancer бачить одяг/стиль і описує
    перенесення, а не вигадує річ сам."""
    img, mask = decode_canvas(editor_value)
    photo = _pil_tmp(img, "qwen_canvas_photo.png")
    maskp = _pil_tmp(mask, "qwen_canvas_mask.png")
    refs = [r for r in (ref2, ref3) if r]
    if not photo and refs:
        photo, refs = refs[0], refs[1:]
    return enhance_prompt(prompt, ([photo] if photo else []) + refs,
                          keep_style=bool(keep_style), mask_path=maskp)


def load_css():
    """Тема оформлення читається з файлів design/theme/*.css.
    Хочеш змінити дизайн — правь ці файли і перезапусти app."""
    d = os.path.join(os.path.dirname(os.path.abspath(__file__)), "design", "theme")
    parts = []
    for name in ["studio.css"]:
        fp = os.path.join(d, name)
        if os.path.isfile(fp):
            with open(fp, encoding="utf-8") as f:
                parts.append("/* ==== %s ==== */\n%s" % (name, f.read()))
    return "\n".join(parts)

CSS = load_css()


STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


def _logo_data_uri():
    """Логотип Filthy Studios для шапки — data-URI, щоб не залежати
    від маршруту роздачі статики Gradio."""
    import base64
    p = os.path.join(STATIC_DIR, "logo_256.png")
    if not os.path.isfile(p):
        return ""
    with open(p, "rb") as f:
        return "data:image/png;base64," + base64.b64encode(f.read()).decode()


# Шрифти підключаються через head (Gradio 6: head/css живуть у launch())
# + глобальний JS: Ctrl+Enter = запуск (П.4), дії рядків черги-дока (П.1),
# авто-згортання дока на вузьких екранах.
HEAD = ('<link rel="preconnect" href="https://fonts.googleapis.com">'
        '<link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;700'
        '&family=Inter:wght@400;500;600&display=swap" rel="stylesheet">'
        '<script>'
        "document.addEventListener('keydown',function(e){"
        "if((e.ctrlKey||e.metaKey)&&e.key==='Enter'){"
        "var ae=document.activeElement;"
        "if(ae&&/TEXTAREA|INPUT/.test(ae.tagName)){"
        "var panes=document.querySelectorAll('[role=tabpanel]');var panel=null;"
        "for(var i=0;i<panes.length;i++){if(panes[i].offsetParent!==null){panel=panes[i];break;}}"
        "var scope=panel||document;"
        "var btns=scope.querySelectorAll('.fs-btn-run');"
        "for(var j=0;j<btns.length;j++){if(btns[j].offsetParent!==null){e.preventDefault();btns[j].click();break;}}"
        "}}});"
        "document.addEventListener('click',function(e){"
        "var d=e.target.closest('.fs-qdel');"
        "if(d){e.preventDefault();"
        "var ta=document.querySelector('.fs-q-target textarea');"
        "if(ta){ta.value=d.getAttribute('data-pid')||'';"
        "ta.dispatchEvent(new Event('input',{bubbles:true}));"
        "setTimeout(function(){var b=document.getElementById('q-del-btn');if(b)b.click();},80);}"
        "return;}"
        "var t=e.target.closest('.fs-qtoggle');"
        "if(t){var root=t.closest('.fs-queue-dock');if(root)root.classList.toggle('fs-collapsed');}"
        "});"
        "function fsCollapseDock(){"
        "if(window.innerWidth<1360){document.querySelectorAll('.fs-queue-dock').forEach(function(d){d.classList.add('fs-collapsed');});}}"
        "window.addEventListener('DOMContentLoaded',fsCollapseDock);"
        "setTimeout(fsCollapseDock,3000);setTimeout(fsCollapseDock,8000);"
        "window.fsShowFull=function(src){"
        "var ov=document.createElement('div');"
        "ov.style.cssText='position:fixed;inset:0;background:rgba(0,0,0,.86);z-index:99999;display:flex;align-items:center;justify-content:center;cursor:zoom-out';"
        "var im=document.createElement('img');im.src=src;"
        "im.style.cssText='max-width:96vw;max-height:96vh;object-fit:contain';"
        "ov.appendChild(im);"
        "var close=function(){document.removeEventListener('keydown',esc);ov.remove();};"
        "var esc=function(e){if(e.key==='Escape')close();};"
        "document.addEventListener('keydown',esc);"
        "ov.addEventListener('click',close);"
        "document.body.appendChild(ov);"
        "};"
        '</script>')

HEADER_HTML = '''
<div class="app-head">
  <img class="app-logo" alt="Filthy Studios" src="%s">
  <div>
    <h1 class="app-title">Filthy <span class="accent">Studios</span></h1>
    <p class="app-sub">Без цензури. Без лімітів. Без питань.</p>
  </div>
  <div class="app-chips"><span class="chip">Qwen Image 2.1</span><span class="chip">ComfyUI</span><span class="chip">без фільтрів</span></div>
</div>''' % _logo_data_uri()

SEC = lambda t: gr.HTML(f'<p class="fs-sec">{t}</p>')

def _comfy_post(path, payload=None, timeout=5):
    """POST до ComfyUI без парсингу відповіді (/interrupt та /free віддають порожнє тіло)."""
    data = json.dumps(payload).encode() if payload is not None else b""
    req = urllib.request.Request(f"{COMFY}{path}", data=data,
                                 headers={"Content-Type": "application/json"}, method="POST")
    urllib.request.urlopen(req, timeout=timeout).read()


def ui_interrupt():
    """⏹ Обриває поточну генерацію в ComfyUI (результат не збережеться)."""
    try:
        _comfy_post("/interrupt", timeout=5)
        gr.Info("Генерацію зупинено")
    except Exception as e:
        gr.Warning(f"Не вдалося зупинити генерацію: {e}")


QUEUE_IDLE = '<span class="fs-queue idle">Черга: вільно</span>'


def _extract_prompt(graph):
    """Витягує текст промпта з графу workflow (найдовший text/prompt серед нод)."""
    texts = []
    for node in (graph or {}).values():
        if not isinstance(node, dict):
            continue
        inp = node.get("inputs", {})
        for k in ("text", "prompt"):
            v = inp.get(k)
            if isinstance(v, str) and v.strip():
                texts.append(v.strip())
    return max(texts, key=len) if texts else ""


def _q_entry(e, status):
    """[номер, prompt_id, graph, ...] → (status, prompt, prompt_id)."""
    pid = e[1] if isinstance(e, (list, tuple)) and len(e) > 1 else ""
    graph = e[2] if isinstance(e, (list, tuple)) and len(e) > 2 else {}
    return status, _extract_prompt(graph), pid


def _esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _render_queue(entries, progress=None):
    """Рендерить чергу єдиним списком із вирівняними статусами та діями."""
    n_running = sum(1 for status, _, _ in entries if status == "Генерується")
    n_pending = len(entries) - n_running
    header = (
        f'<div class="fs-qhead"><button type="button" class="fs-qtoggle">'
        f'<span class="fs-qtitle">Черга</span>'
        f'<span class="fs-qcount">{len(entries)}</span>'
        f'<span class="fs-qchevron" aria-hidden="true">⌄</span></button></div>'
    )
    if not entries:
        body = ('<div class="fs-qbody"><div class="fs-qempty">'
                '<span class="fs-qdot idle"></span><span>Черга вільна</span></div></div>')
        return header + body

    summary = (
        '<div class="fs-qsummary">'
        f'<span class="fs-qsummary-item"><i class="fs-qsummary-dot run"></i>Виконується {n_running}</span>'
        f'<span class="fs-qsummary-item"><i class="fs-qsummary-dot wait"></i>Очікує {n_pending}</span>'
        '</div>'
    )
    rows = []
    for status, prompt, pid in entries:
        cls = "run" if status == "Генерується" else "wait"
        text = (prompt[:64] + "…") if len(prompt) > 64 else (prompt or "без промпту")
        action = (f'<button type="button" class="fs-qdel" data-pid="{_esc(pid)}" '
                  f'aria-label="Прибрати завдання з черги">✕</button>'
                  if cls == "wait" else "")
        if cls == "run" and progress is not None:
            status_text = f"{status} · {progress:.0f}%"
            bar = f'<div class="fs-qbar"><i style="width:{progress:.1f}%"></i></div>'
        else:
            status_text, bar = status, ""
        rows.append(
            f'<div class="fs-qrow {cls}">'
            f'<div class="fs-qrow-head"><span class="fs-qdot"></span>'
            f'<span class="fs-qstat">{status_text}</span>{action}</div>'
            f'<div class="fs-qprompt">{_esc(text)}</div>{bar}</div>'
        )
    body = summary + '<div class="fs-qlist">' + "".join(rows) + '</div>'
    return header + f'<div class="fs-qbody">{body}</div>'


def _queue_unavailable_html():
    try:
        starting = (os.path.isfile(COMFY_STARTING_FILE)
                    and time.time() - os.path.getmtime(COMFY_STARTING_FILE) < 600)
    except OSError:
        starting = False
    message = "ComfyUI запускається…" if starting else "ComfyUI недоступний"
    return ('<div class="fs-qhead"><button type="button" class="fs-qtoggle">'
            '<span class="fs-qtitle">Черга</span><span class="fs-qcount">—</span>'
            '<span class="fs-qchevron" aria-hidden="true">⌄</span></button></div>'
            f'<div class="fs-qbody"><div class="fs-qempty">'
            f'<span class="fs-qdot off"></span><span>{_esc(message)}</span></div></div>')


def ui_queue_panel():
    """Повертає HTML черги та стани кнопок керування."""
    try:
        with urllib.request.urlopen(f"{COMFY}/queue", timeout=3) as r:
            q = json.loads(r.read().decode())
    except Exception:
        reset_progress()
        return _queue_unavailable_html(), False, False

    entries = [_q_entry(e, status) for status, key in (("Генерується", "queue_running"),
                                                        ("У черзі", "queue_pending"))
               for e in q.get(key, [])]
    n_running = sum(1 for status, _, _ in entries if status == "Генерується")
    n_pending = len(entries) - n_running
    pct = progress_pct()
    if not n_running:
        reset_progress()
        pct = None
    return _render_queue(entries, pct), bool(n_running), bool(n_pending)


def ui_queue_html():
    return ui_queue_panel()[0]


def refresh_queue_panel():
    markup, has_running, has_pending = ui_queue_panel()
    return (markup, gr.update(interactive=has_running),
            gr.update(interactive=has_pending))

def ui_delete_pending(pid):
    """Прибирає очікуючий запис із черги ComfyUI (✕ у рядку дока)."""
    pid = (pid or "").strip()
    if not pid:
        gr.Warning("Порожній id запису черги")
        return
    try:
        _comfy_post("/queue", {"delete": [pid]}, timeout=5)
        gr.Info("Запис прибрано з черги")
    except Exception as e:
        gr.Warning(f"Не вдалося прибрати запис: {e}")


def ui_clear_queue():
    """Прибирає очікуючі завдання; поточну генерацію не зупиняє."""
    try:
        _comfy_post("/queue", {"clear": True}, timeout=5)
        gr.Info("Очікуючі завдання прибрано")
    except Exception as e:
        gr.Warning(f"Не вдалося очистити чергу: {e}")


HISTORY_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "history")
HISTORY_FILE = os.path.join(HISTORY_DIR, "history.jsonl")
_history_lock = threading.Lock()

# Ротейція: скільки днів тримати результати/референси/записи історії
# і темпові edit_* у ComfyUI/input (upload_image створює новий на кожен аплоад).
FS_HISTORY_DAYS = 30
FS_TMP_DAYS = 7


def cleanup_old_files():
    """При старті прибирає: edit_* у ComfyUI/input старші за FS_TMP_DAYS;
    результати в ComfyUI/output, референси в history/refs і записи
    history.jsonl старші за FS_HISTORY_DAYS."""
    now = time.time()

    def _old(path, days):
        try:
            return now - os.path.getmtime(path) > days * 86400
        except OSError:
            return False

    removed = 0
    if os.path.isdir(COMFY_INPUT):
        for fn in os.listdir(COMFY_INPUT):
            if fn.startswith("edit_"):
                p = os.path.join(COMFY_INPUT, fn)
                if os.path.isfile(p) and _old(p, FS_TMP_DAYS):
                    try:
                        os.remove(p)
                        removed += 1
                    except OSError:
                        pass

    cutoff = now - FS_HISTORY_DAYS * 86400
    for folder in (COMFY_OUT, os.path.join(HISTORY_DIR, "refs"),
                   os.path.join(HISTORY_DIR, "raw"),
                   os.path.join(HISTORY_DIR, "out"),
                   os.path.join(HISTORY_DIR, "masks"),
                   os.path.join(HISTORY_DIR, "refs_extra")):
        if os.path.isdir(folder):
            for fn in os.listdir(folder):
                p = os.path.join(folder, fn)
                if os.path.isfile(p) and _old(p, FS_HISTORY_DAYS):
                    try:
                        os.remove(p)
                        removed += 1
                    except OSError:
                        pass

    # запис історії: лишаємо свіжі; файли видалених записів і так не існують
    # (_visible_records їх ховає), тут лише щоб jsonl не ріс нескінченно
    if os.path.isfile(HISTORY_FILE):
        kept = []
        with open(HISTORY_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                try:
                    ts = time.mktime(time.strptime(rec.get("ts", ""), "%Y-%m-%d %H:%M:%S"))
                except ValueError:
                    ts = now  # незрозумілий запис — лишаємо
                if ts >= cutoff:
                    kept.append(line)
        tmp = HISTORY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(kept) + ("\n" if kept else ""))
        os.replace(tmp, HISTORY_FILE)

    if removed:
        print(f"cleanup: видалено старих файлів: {removed}")


def log_generation(tab, prompt, params, ref_path=None, out_path=None, prompt_raw=None,
                   raw_path=None, mask_path=None, ref_files=None):
    """Дописує запис про генерацію в history.jsonl; референс копіюється
    в history/refs/, рендер до апскейлу — в history/raw/, РЕЗУЛЬТАТ — в
    history/out/ (::_wait_output качає його в темп, який не живе довго),
    маска — в history/masks/, додаткові референси — в history/refs_extra/,
    щоб історія не залежала від темпових файлів і перегенерація була
    повною (з маскою і референсами)."""
    import uuid
    try:
        base = (time.strftime("%Y%m%d_%H%M%S") + "_" + tab + "_"
                + uuid.uuid4().hex[:6])

        def _copy(src, folder, suffix=""):
            if src and os.path.isfile(src):
                os.makedirs(folder, exist_ok=True)
                dst = os.path.join(folder, base + suffix + ".png")
                shutil.copyfile(src, dst)
                return dst
            return None

        ref_saved = _copy(ref_path, os.path.join(HISTORY_DIR, "refs"))
        out_saved = _copy(out_path, os.path.join(HISTORY_DIR, "out"))
        raw_saved = _copy(raw_path, os.path.join(HISTORY_DIR, "raw"),
                          suffix="_raw")
        mask_saved = _copy(mask_path, os.path.join(HISTORY_DIR, "masks"),
                           suffix="_mask")
        refs_saved = []
        for i, p in enumerate(ref_files or []):
            saved = _copy(p, os.path.join(HISTORY_DIR, "refs_extra"),
                          suffix=f"_ref{i + 2}")
            if saved:
                refs_saved.append(saved)
        rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "tab": tab,
               "prompt": prompt, "prompt_raw": prompt_raw or prompt,
               "params": params, "ref": ref_saved, "out": out_saved,
               "raw": raw_saved, "mask_file": mask_saved,
               "refs_files": refs_saved}
        with _history_lock:
            with open(HISTORY_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        print("history log error:", e)


def _log_and_return(tab, prompt, params, ref_path, path, seed_str, prompt_raw=None,
                    raw_path=None, mask_path=None, ref_files=None):
    try:
        log_generation(tab, prompt, params, ref_path, path, prompt_raw, raw_path,
                       mask_path=mask_path, ref_files=ref_files)
    except Exception as e:
        print("history log error:", e)
    return path, seed_str


# Кеш історії: перечитуємо jsonl лише коли змінився mtime файлу
# (запис, видалення, ротейція) — _history_records викликається часто.
_HIST_CACHE = {"mtime": None, "recs": []}


def _read_history_all():
    """Усі записи у порядку файлу (старі → нові), з кешем по mtime."""
    try:
        m = os.path.getmtime(HISTORY_FILE)
    except OSError:
        m = None
    if _HIST_CACHE["mtime"] != m:
        recs = []
        if os.path.isfile(HISTORY_FILE):
            with open(HISTORY_FILE, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            recs.append(json.loads(line))
                        except Exception:
                            pass
        _HIST_CACHE["mtime"], _HIST_CACHE["recs"] = m, recs
    return _HIST_CACHE["recs"]


def _history_records(limit=200):
    return list(reversed(_read_history_all()))[:limit]


def _rewrite_history(recs):
    """Атомарно перезаписує jsonl оновленим списком (у порядку файлу)."""
    with _history_lock:
        tmp = HISTORY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for rec in recs:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        os.replace(tmp, HISTORY_FILE)
    _HIST_CACHE["mtime"] = None  # кеш перечитає новий mtime при наступному виклику


def _unique_files(recs, skip_idx, keys):
    """Шляхи файлів у записах, крім skip_idx (щоб не видалити спільний файл)."""
    out = set()
    for j, r in enumerate(recs):
        if j == skip_idx:
            continue
        for k in keys:
            v = r.get(k)
            if isinstance(v, list):
                out.update(p for p in v if p)
            elif v:
                out.add(v)
    return out


def _delete_record(rec):
    """Видаляє запис історії; файли out/raw/mask/refs — тільки якщо на них
    не посилаються інші записи (референс оригіналу ніколи не видаляється)."""
    rec = rec or {}
    key = (rec.get("ts"), rec.get("out"))
    recs = _read_history_all()
    idx = next((i for i, r in enumerate(recs)
                if (r.get("ts"), r.get("out")) == key), None)
    if idx is None:
        return False
    keep = _unique_files(recs, idx, ("out", "raw", "mask_file", "refs_files"))
    doomed = [recs[idx].get(k) for k in ("out", "raw", "mask_file")]
    doomed += list(recs[idx].get("refs_files") or [])
    for p in doomed:
        if p and p not in keep and os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass
    _rewrite_history(recs[:idx] + recs[idx + 1:])
    return True


def _clear_history():
    """Окремі записи + їхні out/raw/mask/refs копії. Референси оригіналів
    не чіпаються (їх чистить 30-денна ротейція) — вони можуть бути
    єдиною копією вхідного фото."""
    recs = _read_history_all()
    for r in recs:
        doomed = [r.get(k) for k in ("out", "raw", "mask_file")]
        doomed += list(r.get("refs_files") or [])
        for p in doomed:
            if p and os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
    _rewrite_history([])


def _migrate_history_files():
    """Старі записи силалися на темпові файли _wait_output (::TEMP\\tmp*):
    копіюємо результат у history/out і переписуємо шлях, щоб повний
    перегляд і перегенерація не залежали від темп-файлів."""
    import uuid
    recs = _read_history_all()
    changed = 0
    out_dir = os.path.join(HISTORY_DIR, "out")
    for r in recs:
        p = r.get("out")
        if not p or not os.path.isfile(p) or p.startswith(HISTORY_DIR):
            continue
        os.makedirs(out_dir, exist_ok=True)
        dst = os.path.join(out_dir, time.strftime("%Y%m%d_%H%M%S")
                           + "_" + str(r.get("tab", "qwen")) + "_"
                           + uuid.uuid4().hex[:6] + ".png")
        try:
            shutil.copyfile(p, dst)
        except OSError:
            continue
        r["out"] = dst
        changed += 1
    if changed:
        _rewrite_history(recs)
        print(f"history migrate: {changed} результатів переписано в history/out")


def _visible_records(limit=60):
    """Записи, чиї файли результатів ще існують (спільний список для
    галереї та стану — щоб індекс кліку збігався)."""
    return [r for r in _history_records(300) if r.get("out") and os.path.isfile(r["out"])][:limit]


def _gallery_value(recs):
    return [(r["out"], f'{r["ts"]} · {r["tab"]}') for r in recs]


_THUMB_CACHE = {}


def _thumb_b64(path, height=300):
    # кеш по (шлях, mtime) — деталі кликаються часто, JPEG переганяти щоразу дорого
    try:
        m = os.path.getmtime(path)
    except OSError:
        return ""
    key = (path, m, height)
    hit = _THUMB_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        import io, base64
        from PIL import Image
        with Image.open(path) as im:
            im = im.convert("RGB")
            w, h = im.size
            nh = min(height, h)
            nw = max(1, int(w * nh / h))
            im = im.resize((nw, nh))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=82)
            b64 = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return ""
    if len(_THUMB_CACHE) > 400:
        _THUMB_CACHE.clear()
    _THUMB_CACHE[key] = b64
    return b64


def _file_url(path):
    """URL повного файлу через роздавання Gradio (allowed_paths у launch)."""
    if not path or not os.path.isfile(path):
        return None
    return "/gradio_api/file=" + path.replace("\\", "/")


def _details_html(rec):
    import html as _h
    figures = [
        ("Референс", rec.get("ref")),
        ("До апскейлу", rec.get("raw")),
        ("Результат", rec.get("out")),
    ]
    imgs = ""
    for cap, path in figures:
        thumb = _thumb_b64(path) if path else ""
        if not thumb:
            continue
        url = _file_url(path)
        click = (f' onclick="fsShowFull(\'{_h.escape(url, quote=True)}\')" '
                 f'style="cursor:zoom-in"' if url else "")
        imgs += (f'<figure><figcaption>{_h.escape(cap)}</figcaption>'
                 f'<img src="{thumb}"{click}></figure>')
    params = rec.get("params", {})
    prow = " &nbsp;·&nbsp; ".join(
        f"<b>{_h.escape(str(k))}</b>: {_h.escape(str(v))}" for k, v in params.items())
    return (f'<div class="fs-det-t">{_h.escape(str(rec.get("ts", "")))} · '
            f'{_h.escape(str(rec.get("tab", "")))}</div>'
            f'<div class="fs-det-imgs">{imgs}</div>'
            f'<div class="fs-det-params">{prow}</div>')


def _owned_server_processes():
    """Повертає лише налаштовані екземпляри ComfyUI та llama-server."""
    import psutil
    import sys

    expected_python = os.path.normcase(os.path.abspath(sys.executable))
    comfy_root = os.path.normcase(os.path.abspath(r"D:\AI\ComfyUI"))
    llm_exe = os.path.normcase(os.path.abspath(os.path.join(LLM_DIR, "llama-server.exe")))
    model = os.path.normcase(os.path.abspath(os.path.join(LLM_DIR, "models", "Qwen3-VL-4B-Q4_K_M.gguf")))
    targets = []

    for conn in psutil.net_connections(kind="tcp"):
        if conn.status != psutil.CONN_LISTEN or not conn.pid or conn.laddr.port not in (8188, LLM_PORT):
            continue
        try:
            proc = psutil.Process(conn.pid)
            exe = os.path.normcase(os.path.abspath(proc.exe()))
            args = proc.cmdline()
            python_arg = os.path.normcase(os.path.abspath(args[0])) if args else ""
            if conn.laddr.port == 8188:
                owned = ((exe == expected_python or python_arg == expected_python)
                         and os.path.normcase(os.path.abspath(proc.cwd())) == comfy_root
                         and len(args) >= 4 and os.path.basename(args[1]).lower() == "main.py"
                         and args[2:4] == ["--port", "8188"])
            else:
                normalized_args = [os.path.normcase(os.path.abspath(arg)) if os.path.isabs(arg) else arg
                                   for arg in args]
                port_index = args.index("--port") if "--port" in args else -1
                owned = (exe == llm_exe and port_index >= 0
                         and args[port_index + 1:port_index + 2] == [str(LLM_PORT)]
                         and model in normalized_args)
            if owned and all(existing.pid != proc.pid for existing in targets):
                targets.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            continue
    return targets


def ui_shutdown():
    """Завершує налаштовані ComfyUI/LLM, потім сам застосунок."""
    import psutil
    gr.Info("Завершую роботу: зупиняю власні фонові сервіси й закриваю застосунок…")
    targets = _owned_server_processes()
    for proc in targets:
        try:
            proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    _, alive = psutil.wait_procs(targets, timeout=10)
    for proc in alive:
        try:
            proc.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    time.sleep(1.0)          # дати тосту/відповіді піти
    os._exit(0)              # завершити сам app



def ui_restart_interface():
    """Перезапускає лише Gradio UI; ComfyUI та LLM лишаються працювати."""
    import subprocess
    app_dir = os.path.dirname(os.path.abspath(__file__))
    helper = os.path.join(app_dir, "restart_interface.bat")
    gr.Info("Перезапускаю лише інтерфейс…")
    subprocess.Popen(
        ["cmd.exe", "/c", "start", "", "/min", helper],
        cwd=app_dir,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    time.sleep(1.0)
    os._exit(0)

def add_exit_btn():
    """Компактна кнопка «Завершити програму» з підтвердженням + авто-скиданням."""
    btn = gr.Button("Завершити програму", variant="secondary", size="sm",
                    elem_classes="fs-exit-btn")
    make_confirm(btn, "Завершити програму", "Точно завершити?", ui_shutdown)



def add_restart_btn():
    btn = gr.Button("Перезапустити UI", size="sm",
                    elem_classes="fs-btn-sm fs-restart-btn")
    btn.click(ui_restart_interface, inputs=None, outputs=None)

def add_queue_timer(*statuses):
    """ЗАСТАРІЛО: черга тепер у глобальному доці (fs-queue-dock) в build_ui.
    Лишино для зворотної сумісності демо qwen_tab.__main__."""
    tmr = gr.Timer(3)
    def _html():
        h = ui_queue_html()
        return (h,) * len(statuses)
    tmr.tick(_html, inputs=None, outputs=list(statuses))


def ui_free_memory():
    """🧹 Вивантажує моделі з VRAM/RAM ComfyUI — звільняє пам'ять,
    сервер залишається працювати (наступна генерація просто довше грузиться)."""
    try:
        _comfy_post("/free", {"unload_models": True, "free_memory": True}, timeout=120)
        gr.Info("Моделі вивантажено — памʼять звільнено")
    except Exception as e:
        gr.Warning(f"Не вдалося звільнити пам'ять: {e}")


def build_ui():
    with gr.Blocks(title="Filthy Studios — Qwen Edit",
                   fill_width=True) as demo:
        with gr.Column(elem_classes="app-header"):
            gr.HTML(HEADER_HTML)
            with gr.Row(elem_classes="fs-headexit"):
                add_restart_btn()
                add_exit_btn()

        # Глобальна панель черги (П.1): видима на всіх вкладках, одна на все вікно
        queue_html, has_running, has_pending = ui_queue_panel()
        with gr.Column(elem_classes="fs-queue-dock"):
            dock_html = gr.HTML(queue_html, elem_classes="fs-queue-body",
                                show_label=False, container=False)
            with gr.Row(elem_classes="fs-qctl"):
                q_stop = gr.Button("Зупинити поточну", size="sm",
                                   elem_classes="fs-btn-sm fs-q-stop",
                                   interactive=has_running)
                q_clear = gr.Button("Прибрати очікуючі", size="sm",
                                    elem_classes="fs-btn-sm",
                                    interactive=has_pending)
            make_confirm(q_stop, "Зупинити поточну", "Точно зупинити?", ui_interrupt)
            make_confirm(q_clear, "Прибрати очікуючі", "Точно прибрати всі очікуючі?",
                         ui_clear_queue)
            # приховані (але відрендерені) компоненти для ✕ у рядку черги:
            # JS пише prompt_id у текстбокс і клікає кнопку (див. HEAD)
            q_target = gr.Textbox(show_label=False, container=False,
                                  elem_classes="fs-q-target")
            q_del = gr.Button("✕", elem_id="q-del-btn", elem_classes="fs-q-hidden",
                              size="sm", variant="secondary")
            q_del.click(ui_delete_pending, [q_target], None)
            dock_tmr = gr.Timer(3)
            dock_tmr.tick(refresh_queue_panel, inputs=None, outputs=[dock_html, q_stop, q_clear])

        with gr.Tabs() as tabs:
            with gr.Tab("Qwen Edit", id="tab-qwen", elem_id="tab-qwen"):
                # дефолт «(без LoRA)»: UC-моделі uncensor-LoRA не потребують,
                # а старий дефолт chatrlabs підставлявся після кожного reload
                q = build_qwen_tab(lora_choices=list_loras(),
                                   run_fn=qwen_run_canvas,
                                   enhance_fn=qwen_enhance_canvas)

            with gr.Tab("Історія", id="tab-history", elem_id="tab-history"):
                hist_state = gr.State(_visible_records())
                sel_rec = gr.State(None)
                with gr.Row():
                    with gr.Column(scale=6):
                        gal = gr.Gallery(label="Останні генерації (новіші зверху)",
                                         value=_gallery_value(_visible_records()),
                                         columns=10, height=440, interactive=False,
                                         allow_preview=False, object_fit="cover",
                                         elem_classes="fs-gallery")
                        with gr.Row(elem_classes="fs-exitrow"):
                            refresh_btn = gr.Button("Оновити", size="sm",
                                                    elem_classes="fs-btn-sm")
                            clear_btn = gr.Button("Очистити все", size="sm",
                                                  elem_classes="fs-btn-sm")
                        clear_arm = gr.State(False)
                    with gr.Column(scale=6):
                        details = gr.HTML('<div class="fs-hint">Обери генерацію зліва — '
                                          'тут зʼявляться деталі: референс, результат, промпт, '
                                          'налаштування.</div>')
                        with gr.Column(visible=False) as hist_sel:
                            hist_prompt = gr.Textbox(label="Промпт цієї генерації", lines=3,
                                                     interactive=True)
                            with gr.Row(elem_classes="fs-hist-actions"):
                                hist_q = gr.Button("Результат → канвас", size="sm",
                                                   elem_classes="fs-btn-sm")
                                hist_reroll = gr.Button("Перегенерувати (новий seed)", size="sm",
                                                        elem_classes="fs-btn-sm")
                                hist_del = gr.Button("Видалити запис", size="sm",
                                                     elem_classes="fs-btn-sm fs-btn-del")

                def _refresh():
                    recs = _visible_records()
                    return _gallery_value(recs), recs

                refresh_btn.click(_refresh, inputs=None, outputs=[gal, hist_state])

                def _on_select(evt: gr.SelectData, recs):
                    try:
                        rec = recs[evt.index]
                    except Exception:
                        return gr.update(), gr.update(), "", None
                    return (_details_html(rec), gr.update(visible=True),
                            rec.get("prompt") or "", rec)

                gal.select(_on_select, [hist_state], [details, hist_sel, hist_prompt, sel_rec])

                # «Перегенерувати (новий seed)»: та сама фотка/промпт/налаштування,
                # seed новий; промпт у записі вже фінальний — enhancer не чіпаємо.
                # Фідбек на місці: кнопка блокується з «Генерація йде…», результат
                # падає в історію і в панель Qwen (без перемикання вкладок).
                _REROLL_LABEL = "Перегенерувати (новий seed)"

                def _reroll_base_img(rec):
                    rec = rec or {}
                    ref = rec.get("ref")
                    if ref and os.path.isfile(ref):
                        return ref
                    out = rec.get("out")
                    return out if (out and os.path.isfile(out)) else None

                def _reroll_start(rec):
                    rec = rec or {}
                    if not _reroll_base_img(rec):
                        gr.Warning("Файл цієї генерації не знайдено — повторити не вийде")
                    return gr.update(value="Генерація йде…", interactive=False)

                def _reroll_run(rec):
                    rec = rec or {}
                    params = rec.get("params") or {}
                    img = _reroll_base_img(rec)
                    restore = gr.update(value=_REROLL_LABEL, interactive=True)
                    if not img:
                        return gr.update(), gr.update(), gr.update(), gr.update(), restore
                    # повне відтворення прогону: маска + додаткові референси
                    # (збережені копії в history/) + апскейл
                    maskf = rec.get("mask_file")
                    maskf = maskf if (maskf and os.path.isfile(maskf)) else None
                    refs = [p for p in (rec.get("refs_files") or [])
                            if p and os.path.isfile(p)]
                    try:
                        path, seed_str = qwen_generate(([img] + refs) if refs else [img],
                                                       rec.get("prompt") or "",
                                                       steps=int(params.get("steps") or 25),
                                                       seed=-1, enhance=False,
                                                       lora=params.get("lora") or "(без LoRA)",
                                                       lora_strength=float(params.get("lora_strength") or 1.0),
                                                       denoise=float(params.get("denoise") or 1.0),
                                                       max_side=int(params.get("max_side") or 1024),
                                                       upscale=bool(params.get("upscale")),
                                                       upscale_method=params.get("upscale_method") or "lanczos",
                                                       mask_path=maskf,
                                                       model=params.get("model") or "int8")
                    except Exception as e:
                        gr.Warning(f"Помилка генерації: {e}")
                        return gr.update(), gr.update(), gr.update(), gr.update(), restore
                    gr.Info("Готово — нова генерація в історії")
                    recs = _visible_records()
                    return _gallery_value(recs), recs, path, seed_str, restore

                ev_reroll = hist_reroll.click(_reroll_start, [sel_rec], [hist_reroll])
                ev_reroll.then(_reroll_run, [sel_rec],
                               [gal, hist_state, q["out"], q["used"], hist_reroll])

                def _delete(rec):
                    if _delete_record(rec):
                        gr.Info("Запис видалено")
                    else:
                        gr.Warning("Запис не знайдено в історії")
                    recs = _visible_records()
                    return (_gallery_value(recs), recs,
                            gr.update(visible=False),
                            '<div class="fs-hint">Обери генерацію зліва — '
                            'тут зʼявляться деталі: референс, результат, промпт, '
                            'налаштування.</div>')

                hist_del.click(_delete, [sel_rec],
                               [gal, hist_state, hist_sel, details])

                # «Очистити все» — двоклікоке озброєння (як у стоп-кнопки)
                _CLEAR_HINT = ('<div class="fs-hint">Обери генерацію зліва — '
                               'тут зʼявляться деталі: референс, результат, промпт, '
                               'налаштування.</div>')

                def _clear_click(armed):
                    if not armed:
                        return (gr.update(value="Точно? Видалиться ВСЯ історія — клікніть ще раз"),
                                True, gr.update(), gr.update(), gr.update())
                    _clear_history()
                    gr.Info("Історію очищено")
                    recs = _visible_records()
                    return (gr.update(value="Очистити все"), False,
                            _gallery_value(recs), recs, _CLEAR_HINT)

                clear_btn.click(_clear_click, [clear_arm],
                                [clear_btn, clear_arm, gal, hist_state, details])

                # (П.7) «Відкрити в Qwen»: результат запису → канвас Qwen + промпт
                def _open_in_qwen(rec):
                    img = (rec or {}).get("out") or (rec or {}).get("ref")
                    if not img or not os.path.isfile(img):
                        gr.Warning("Файл цієї генерації не знайдено")
                        return gr.update(), gr.update(), gr.update()
                    return (gr.update(value=_canvas_value(img)),
                            gr.update(value=rec.get("prompt") or ""),
                            gr.Tabs(selected="tab-qwen"))

                hist_q.click(_open_in_qwen, [sel_rec], [q["editor"], q["prompt"], tabs])

        # (П.8) Персист налаштувань між запусками: localStorage браузера
        # (gr.BrowserState); промпти/зображення/seed свідомо не зберігаємо.
        settings_bs = gr.BrowserState("{}", storage_key="fs_settings")
        TRACK = [
            ("q_lora", q["lora"], "change"), ("q_lora_s", q["lora_s"], "release"),
            ("q_model", q["model"], "change"),
            ("q_denoise", q["denoise"], "release"), ("q_steps", q["steps"], "release"),
            ("q_res", q["res"], "change"),
            ("q_mask_feather", q["mask_feather"], "release"),
            ("q_upscale_method", q["upscale_method"], "change"),
            ("q_ups", q["ups"], "change"),
            ("q_auto", q["auto"], "change"), ("q_keep", q["keep"], "change"),
        ]
        _tracked_comps = [c for _, c, _ in TRACK]

        def _save_settings(*vals):
            data = {"_version": 2}
            for (key, _, _), v in zip(TRACK, vals):
                try:
                    json.dumps(v)
                except (TypeError, ValueError):
                    continue
                data[key] = v
            return json.dumps(data)

        for _key, _comp, _ev in TRACK:
            getattr(_comp, _ev)(_save_settings, inputs=_tracked_comps,
                                outputs=[settings_bs])

        def _load_settings(blob):
            try:
                data = json.loads(blob or "{}")
            except ValueError:
                data = {}
            # Старі налаштування могли містити режим «Фото» або розмір 1280;
            # у новому наборі пресетів повертаємо безпечний дефолт «авто».
            if data.get("q_res") not in ("авто", "640", "768", "896", "1024"):
                data["q_res"] = "авто"
            # Сила LoRA 1.0 у збереженні — старий дефолт; новий дефолт 0.7
            # (стабільніша анатомія), тому старе значення скидаємо на дефолт.
            if data.get("q_lora_s") == 1.0:
                data.pop("q_lora_s")
            # chatrlabs у збереженні — старий дефолт ери LoRA-стеку; UC-моделі
            # LoRA не потрібна, тому старе значення скидається на «(без LoRA)».
            if data.get("q_lora") == "chatrlabs-omni-lora-v0.1-bf16.safetensors":
                data.pop("q_lora")
            lora_ok = set(list_loras())
            upd = []
            for key, _comp, _ev in TRACK:
                v = data.get(key)
                if v is None or (key in ("lora", "q_lora") and v not in lora_ok):
                    upd.append(gr.update())     # немає/некоректне — лишається дефолт
                else:
                    upd.append(gr.update(value=v))
            # синхронізуємо видимість слайдера сили з відновленою LoRA
            # (.change при старті не стріляє — виставляємо видимість вручну)
            restored_lora = data.get("q_lora")
            if restored_lora in lora_ok:
                for i, (key, _comp, _ev) in enumerate(TRACK):
                    if key == "q_lora_s":
                        upd[i] = gr.update(visible=not str(restored_lora).startswith("("))
            return upd

        demo.load(_load_settings, [settings_bs], _tracked_comps)

    return demo


if __name__ == "__main__":
    cleanup_old_files()
    _migrate_history_files()
    build_ui().launch(server_name="127.0.0.1", server_port=7860, inbrowser=os.environ.get("FS_STARTUP_BROWSER") != "1",
                      css=CSS, head=HEAD,
                      allowed_paths=[COMFY_OUT, HISTORY_DIR],
                      favicon_path=os.path.join(STATIC_DIR, "favicon.png"))
