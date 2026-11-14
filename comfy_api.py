"""ComfyUI-клієнт: HTTP api, аплоад, побудова Qwen-workflow, очікування
результату. Тільки транспорт/перенос даних — без UI і без історії.
(Виділено з app_comfy.py 2026-11-14, механічний спліт без зміни логіки.)"""
import json
import os
import time
import urllib.parse
import urllib.request

import fs_config as _cfg


COMFY = _cfg.cfg("comfy_url", "http://127.0.0.1:8188")
COMFY_STARTING_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "comfy_starting.flag")
COMFY_DIR = _cfg.comfy_dir()
COMFY_OUT = _cfg.comfy_output()
COMFY_INPUT = _cfg.comfy_input()
QWEN_UNET = "qwen_image_2.1_int8_convrot.safetensors"
QWEN_UNET_UC_INT8 = "qwen-image-2.1-UC-Q6_K-int8.safetensors"
QWEN_UNET_UC_Q4 = "qwen-image-2.1-UC-Q4_K_M.gguf"
# модель → (лоадер, файл): uc_int8 — конвертована convert_uc_convrot.py,
# нативні kitchen-ядра; uc_q4 — GGUF через ComfyUI-GGUF (повільніший).
# Старе значення «uc» (видалений Q6_K GGUF) фолбачиться на uc_int8.
UC_UNETS = {"uc_q4": QWEN_UNET_UC_Q4}
QWEN_CLIP = "qwen3vl_8b_w4a8.safetensors"
QWEN_VAE = "qwen_image_2.1_vae_bf16.safetensors"


def api(url, data=None, timeout=30):
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def list_loras():
    folder = os.path.join(COMFY_DIR, "models", "loras")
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


def _grab_image(entry, node_id):
    """Неблокуюче: шлях-темп зображення з outputs ВИКОНАНОГО промпта
    (entry = /history/{id}); None, якщо нода ще не віддала результат."""
    outputs = entry.get("outputs", {})
    if node_id not in outputs:
        return None
    for img in outputs[node_id].get("images", []):
        q = urllib.parse.urlencode({
            "filename": img["filename"],
            "subfolder": img["subfolder"],
            "type": img["type"]})
        url = f"{COMFY}/view?{q}"
        path, _ = urllib.request.urlretrieve(url)
        return path
    return None


def _wait_output(prompt_id, err_label, node_id=None):
    import time
    while True:
        time.sleep(1.5)
        hist = api(f"{COMFY}/history/{prompt_id}")
        entry = hist.get(prompt_id)
        if not entry:
            continue
        if entry.get("status", {}).get("status_str") == "error":
            raise RuntimeError(f"ComfyUI повідомив помилку {err_label}")
        if not entry.get("outputs"):
            continue  # виконання ще йде (outputs порожні)
        if node_id is not None:
            path = _grab_image(entry, node_id)
            if path:
                return path
            continue  # нода ще не віддала результат
        for node in entry.get("outputs", {}).values():
            for img in node.get("images", []):
                q = urllib.parse.urlencode({
                    "filename": img["filename"],
                    "subfolder": img["subfolder"],
                    "type": img["type"]})
                url = f"{COMFY}/view?{q}"
                path, _ = urllib.request.urlretrieve(url)
                return path
    raise RuntimeError(f"таймаут {err_label}")
