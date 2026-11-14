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

from comfy_api import (COMFY, COMFY_STARTING_FILE, COMFY_OUT, COMFY_INPUT,
                       api, list_loras, upload_image,
                       fit_size, build_qwen_workflow, _wait_output,
                       _grab_image)

from enhancer import (LLM_DIR, LLM_PORT, QWEN_SYS_PROMPT, ensure_sidecar,
                      enhance_prompt)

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


def qwen_generate(image_paths=None, prompt="", steps=25, seed=-1, enhance=True,
                  lora="(без LoRA)", lora_strength=1.0, denoise=1.0,
                  keep_style=False, final_prompt="", mask_path=None,
                  max_side=1024, upscale=False, mask_feather_pct=4.0,
                  upscale_method="lanczos", model="uc_int8",
                  submit_only=False, resume=None):
    # resume: продовження після submit_only — чекаємо результат свого prompt_id
    # (image_paths/prompt у цьому режимі не потрібні — все в ctx)
    if resume is not None:
        return _qwen_collect(resume)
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
    ctx = {"prompt_id": res["prompt_id"], "prompt": prompt, "prompt_raw": prompt_raw,
           "seed": seed, "crop_ctx": crop_ctx, "up_size": up_size,
           "original_ref_path": original_ref_path,
           "orig_mask_path": orig_mask_path, "orig_ref_files": orig_ref_files,
           "log": {"steps": steps, "seed": seed, "denoise": denoise, "lora": lora,
                   "lora_strength": lora_strength, "enhance": enhance,
                   "keep_style": keep_style, "mask": bool(mask_name),
                   "mask_crop": bool(crop_ctx), "max_side": max_side,
                   "upscale": bool(up_size),
                   "upscale_method": upscale_method if up_size else "off",
                   "model": model,
                   "refs": max(0, len(image_paths) - 1)}}
    if submit_only:
        # режим «додати в чергу»: прогон уже в ComfyUI, очікування окремо
        return res, ctx
    return _qwen_collect(ctx)


def _qwen_collect(ctx):
    """Чекає результат свого prompt_id і логує в історію (resume-режим)."""
    prompt_id = ctx["prompt_id"]
    path = _wait_output(prompt_id, "qwen-генерації", node_id="23")
    raw_download = None
    if ctx["up_size"]:
        try:
            raw_download = _wait_output(prompt_id, "qwen-raw", node_id="24")
        except Exception as e:
            print("raw render save error:", e)
    crop_ctx = ctx["crop_ctx"]
    if crop_ctx:
        from PIL import Image as _PILImage
        _, _, crop_box, work_image = crop_ctx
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
    return _log_and_return("qwen", ctx["prompt"], ctx["log"], ctx["original_ref_path"], path, str(ctx["seed"]), ctx["prompt_raw"], raw_download, mask_path=ctx["orig_mask_path"], ref_files=ctx["orig_ref_files"])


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


def _canvas_run_args(editor_value, seed, steps, max_side, ref2, ref3):
    """Спільна підготовка «Запустити Qwen» (для submit і повного прогону):
    канвас → шляхи файлів, парсинг seed/steps/max_side. Повертає
    (image_paths, mask_path, kwargs для qwen_generate)."""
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
    return ((([photo] if photo else []) + refs), maskp,
            dict(steps=steps_i, seed=seed_i, max_side=max_side_i))


# Реєстрація запущених прогонів: submit лише кладе ctx сюди, а таймер-полінг
# (_poll_tick у build_ui) забирає готові результати з history ComfyUI.
_PENDING = []
_PENDING_LOCK = threading.Lock()


def _qwen_finish(ctx):
    """Неблокуюча перевірка прогону: None = ще виконується; (path, seed) =
    готово (логує в історію); RuntimeError = ComfyUI повідомив помилку."""
    hist = api(f"{COMFY}/history/{ctx['prompt_id']}")
    entry = hist.get(ctx["prompt_id"]) or {}
    if not entry.get("outputs"):
        return None
    if entry.get("status", {}).get("status_str") == "error":
        raise RuntimeError("ComfyUI повідомив помилку генерації")
    path = _grab_image(entry, "23")
    if not path:
        return None
    raw_download = None
    if ctx["up_size"]:
        try:
            raw_download = _grab_image(entry, "24")
        except Exception as e:
            print("raw render save error:", e)
    crop_ctx = ctx["crop_ctx"]
    if crop_ctx:
        from PIL import Image as _PILImage
        _, _, crop_box, work_image = crop_ctx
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
    return _log_and_return("qwen", ctx["prompt"], ctx["log"], ctx["original_ref_path"], path, str(ctx["seed"]), ctx["prompt_raw"], raw_download, mask_path=ctx["orig_mask_path"], ref_files=ctx["orig_ref_files"])


def qwen_submit_canvas(editor_value, prompt, final_prompt, auto_enhance,
                       keep_style, lora, lora_strength, denoise, steps, seed,
                       max_side="1024", upscale=False, ref2=None, ref3=None,
                       resolution_scale=100, mask_feather_pct=4.0,
                       upscale_method="lanczos", model="uc_int8"):
    """Швидкий хендлер «Запустити Qwen»: підготовка канваса + POST у чергу
    ComfyUI. Прогон реєструється в _PENDING — його результат забирає
    таймер-полінг (_poll_tick у build_ui). Наступний клік зі зміненими
    параметрами додає ще один прогон у чергу."""
    paths, maskp, kw = _canvas_run_args(editor_value, seed, steps, max_side,
                                        ref2, ref3)
    _res, ctx = qwen_generate(paths, prompt, final_prompt=final_prompt or "",
                              enhance=bool(auto_enhance),
                              keep_style=bool(keep_style), lora=lora,
                              lora_strength=float(lora_strength or 1.0),
                              denoise=float(denoise or 1.0),
                              mask_path=maskp, upscale=bool(upscale),
                              mask_feather_pct=float(mask_feather_pct or 4.0),
                              upscale_method=upscale_method, model=model,
                              submit_only=True, **kw)
    with _PENDING_LOCK:
        _PENDING.append({"kind": "run", "t0": time.time(), "ctx": ctx})
    print(f"[RUN] submit ok pid={ctx['prompt_id'][:8]}", flush=True)
    return gr.update(value="Генерація йде…")


def qwen_run_canvas(editor_value, prompt, final_prompt, auto_enhance,
                    keep_style, lora, lora_strength, denoise, steps, seed,
                    max_side="1024", upscale=False, ref2=None, ref3=None,
                    resolution_scale=100, mask_feather_pct=4.0,
                    upscale_method="lanczos", model="uc_int8"):
    """Обробник «Запустити Qwen» одним викликом (демо-режим / сумісність):
    editor_value — JSON-рядок {image, mask, w, h} з компонента.
    ref2/ref3 — шляхи до референсів (одяг / персонаж / стиль) або None:
    перше фото = латент-база (композиція), решта — conditioning."""
    paths, maskp, kw = _canvas_run_args(editor_value, seed, steps, max_side,
                                        ref2, ref3)
    return qwen_generate(paths, prompt, final_prompt=final_prompt or "",
                         enhance=bool(auto_enhance),
                         keep_style=bool(keep_style), lora=lora,
                         lora_strength=float(lora_strength or 1.0),
                         denoise=float(denoise or 1.0), mask_path=maskp,
                         upscale=bool(upscale),
                         mask_feather_pct=float(mask_feather_pct or 4.0),
                         upscale_method=upscale_method, model=model, **kw)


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
            with open(fp, encoding="utf-8-sig") as f:
                # sig: BOM (наприклад, від PowerShell-редагувань) ламає
                # передачу css у Gradio — стилі повністю відпадають
                parts.append("/* ==== %s ==== */\n%s"
                             % (name, f.read().lstrip("\ufeff")))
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


# Позначка збірки для детектора застарілої сторінки: Gradio роздає головну
# сторінку БЕЗ кеш-заголовків, тож після рестарту браузер може тримати старий
# фронтенд — його події бʼють у новий бекенд (прогони «зникають»). HEAD містить
# FS_BUILD; той самий скрипт порівнює свою мітку з / (no-store) і показує банер.
FS_BUILD = time.strftime("%Y%m%d%H%M%S")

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
        "var cd=e.target.closest('.fs-queue-dock.fs-collapsed');"
        "if(cd){cd.classList.remove('fs-collapsed');return;}"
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
        # «Порівняти»: тригер .fs-cmp-go (data-before/after) з'являється в DOM
        # після кліку по кнопці — спостерігач відкриває оверлей До/Після.
        "new MutationObserver(function(){"
        "var t=document.querySelector('.fs-cmp-go:not(.fs-done)');"
        "if(t){t.classList.add('fs-done');fsShowCompare(t.getAttribute('data-before'),t.getAttribute('data-after'));}"
        "var rbs=document.querySelectorAll('.fs-reroll-btn,.fs-btn-run');"
        "for(var k=0;k<rbs.length;k++){var rb=rbs[k];"
        "var busy=rb.textContent.indexOf('Генерація йде')!==-1;"
        "if(busy!==rb.classList.contains('fs-reroll-busy'))rb.classList.toggle('fs-reroll-busy',busy);}"
        "}).observe(document.body,{childList:true,subtree:true,characterData:true});"
        "window.fsShowCompare=function(before,after){"
        "var ov=document.createElement('div');"
        "ov.style.cssText='position:fixed;inset:0;background:rgba(0,0,0,.9);z-index:100000;display:flex;align-items:center;justify-content:center;cursor:ew-resize';"
        "var wrap=document.createElement('div');"
        "wrap.style.cssText='position:relative;max-width:96vw;max-height:96vh;touch-action:none';"
        "var afterImg=new Image();afterImg.src=after;"
        "afterImg.style.cssText='max-width:96vw;max-height:96vh;object-fit:contain;display:block;pointer-events:none';"
        "var beforeImg=new Image();beforeImg.src=before;"
        "beforeImg.style.cssText='position:absolute;top:0;left:0;width:100%;height:100%;object-fit:contain;pointer-events:none';"
        "var bar=document.createElement('div');"
        "bar.style.cssText='position:absolute;top:0;bottom:0;width:3px;background:#fff;box-shadow:0 0 6px rgba(0,0,0,.6);pointer-events:none';"
        "wrap.appendChild(afterImg);wrap.appendChild(beforeImg);wrap.appendChild(bar);"
        "var mkLbl=function(t,side){var l=document.createElement('div');"
        "l.textContent=t;l.style.cssText='position:absolute;top:8px;'+side+':10px;font:600 12px Inter,sans-serif;color:#fff;background:rgba(0,0,0,.55);padding:3px 10px;border-radius:999px;pointer-events:none';return l;};"
        "wrap.appendChild(mkLbl('До','left'));wrap.appendChild(mkLbl('Після','right'));"
        "var pos=50;"
        "var setPos=function(p){pos=Math.max(0,Math.min(100,p));"
        "beforeImg.style.clipPath='inset(0 '+(100-pos)+'% 0 0)';bar.style.left=pos+'%';};"
        "var drag=false;"
        "wrap.addEventListener('pointerdown',function(e){e.preventDefault();drag=true;wrap.setPointerCapture(e.pointerId);mv(e);});"
        "var mv=function(e){if(!drag)return;e.preventDefault();var r=wrap.getBoundingClientRect();setPos((e.clientX-r.left)/r.width*100);};"
        "wrap.addEventListener('pointermove',mv);"
        "wrap.addEventListener('pointerup',function(){drag=false;});"
        "var close=function(){document.removeEventListener('keydown',esc);ov.remove();};"
        "var esc=function(e){if(e.key==='Escape')close();};"
        "document.addEventListener('keydown',esc);"
        "ov.addEventListener('click',function(e){if(e.target===ov)close();});"
        "ov.appendChild(wrap);"
        "document.body.appendChild(ov);"
        "setPos(50);"
        "};"
        # детектор застарілої сторінки: порівнює мітку збірки з серверною;
        # перевірка ПЕРІОДИЧНА — сторінка, що застаріла після відкриття
        # (рестарт застосунку), теж отримає банер
        "var fsB='" + FS_BUILD + "';"
        "var fsBanner=function(){var d=document.createElement('div');"
        "d.style.cssText='position:fixed;top:0;left:0;right:0;z-index:200001;"
        "background:#a33;color:#fff;font:600 14px Inter,sans-serif;padding:10px;text-align:center';"
        "d.textContent='Сторінка застаріла після оновлення — натисни Ctrl+Shift+R';"
        "document.body.appendChild(d);};"
        "var fsCheck=function(){fetch('/',{cache:'no-store'})"
        ".then(function(r){return r.text()})"
        ".then(function(t){var m=t.match(/FS_BUILD='([0-9]+)'/);"
        "if(m&&m[1]!==fsB)fsBanner();}).catch(function(){})};"
        "fsCheck();setInterval(fsCheck,15000);"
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


def _q_mini(total, n_running, pct=None, off=False):
    """Компактна вертикальна смуга для згорнутого стану дока черги (видима лише через CSS)."""
    if off:
        dot, badge = "off", "—"
    else:
        dot = "run" if n_running else ("wait" if total else "idle")
        badge = str(total)
    bar = f'<div class="fs-qminibar"><i style="height:{pct:.1f}%"></i></div>' if pct is not None else ""
    return ('<div class="fs-qmini">'
            f'<span class="fs-qmini-dot {dot}"></span>'
            f'<span class="fs-qmini-badge">{badge}</span>'
            f'{bar}'
            '<span class="fs-qmini-label">Черга</span>'
            '</div>')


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
        return header + body + _q_mini(0, 0)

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
    return header + f'<div class="fs-qbody">{body}</div>' + _q_mini(len(entries), n_running, progress if n_running else None)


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
            f'<span class="fs-qdot off"></span><span>{_esc(message)}</span></div></div>'
            + _q_mini(0, 0, off=True))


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


from comfy_api import COMFY_DIR
from history import (HISTORY_DIR, HISTORY_FILE, cleanup_old_files,
                     log_generation, _log_and_return, _history_records,
                     _rewrite_history, _delete_record, _clear_history,
                     _migrate_history_files, _visible_records, _gallery_value,
                     _history_lock)

from ui_history import (_THUMB_CACHE, _thumb_b64, _file_url, _details_html)

def _owned_server_processes():
    """Повертає лише налаштовані екземпляри ComfyUI та llama-server."""
    import psutil
    import sys

    expected_python = os.path.normcase(os.path.abspath(sys.executable))
    comfy_root = os.path.normcase(os.path.abspath(COMFY_DIR))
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
                    elem_classes="fs-exit-btn fs-ico fs-ico-power")
    make_confirm(btn, "Завершити програму", "Точно завершити?", ui_shutdown)



def add_restart_btn():
    btn = gr.Button("Перезапустити UI", size="sm",
                    elem_classes="fs-btn-sm fs-restart-btn fs-ico fs-ico-reload")
    btn.click(ui_restart_interface, inputs=None, outputs=None)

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
                                   elem_classes="fs-btn-sm fs-q-stop fs-ico fs-ico-stop",
                                   interactive=has_running)
                q_clear = gr.Button("Прибрати очікуючі", size="sm",
                                    elem_classes="fs-btn-sm fs-ico fs-ico-trash",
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
                                   enhance_fn=qwen_enhance_canvas,
                                   submit_fn=qwen_submit_canvas)


            with gr.Tab("Бібліотека", id="tab-history", elem_id="tab-history"):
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
                                                    elem_classes="fs-btn-sm fs-ico fs-ico-reload")
                            clear_btn = gr.Button("Очистити все", size="sm",
                                                  elem_classes="fs-btn-sm fs-ico fs-ico-trash")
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
                                                   elem_classes="fs-btn-sm fs-ico fs-ico-canvas")
                                hist_ref_q = gr.Button("Референс → канвас", size="sm",
                                                       elem_classes="fs-btn-sm fs-ico fs-ico-canvas")
                                hist_cmp = gr.Button("Порівняти", size="sm",
                                                     elem_classes="fs-btn-sm fs-ico fs-ico-cmp")
                                hist_reroll = gr.Button("Перегенерувати (новий seed)", size="sm",
                                                        elem_classes="fs-btn-sm fs-reroll-btn fs-ico fs-ico-reload")
                                hist_del = gr.Button("Видалити запис", size="sm",
                                                     elem_classes="fs-btn-sm fs-btn-del fs-ico fs-ico-trash")
                            # прихований тригер: HEAD-скрипт ловить появу
                            # .fs-cmp-go і відкриває фулскрін-оверлей До/Після
                            cmp_trigger = gr.HTML("",
                                                  visible=True,
                                                  elem_classes="fs-cmp-trigger")

                def _refresh():
                    recs = _visible_records()
                    return _gallery_value(recs), recs

                refresh_btn.click(_refresh, inputs=None, outputs=[gal, hist_state])

                # Автооновлення галереї: тік раз на 5с порівнює mtime
                # history.jsonl — галерея і стан оновлюються тільки коли
                # записи змінились (після кожної генерації, без кнопки).
                # Доставка з 3 повторами: якщо відповідь тіка загубилась на
                # фронтенді, наступні тіки перешлють те саме значення.
                _auto_state = {"m": os.path.getmtime(HISTORY_FILE)
                               if os.path.isfile(HISTORY_FILE) else 0,
                               "retries": 0, "val": None, "recs": None}

                def _auto_refresh():
                    try:
                        m = os.path.getmtime(HISTORY_FILE)
                    except OSError:
                        m = _auto_state["m"]
                    if m != _auto_state["m"]:
                        _auto_state["m"] = m
                        _auto_state["recs"] = _visible_records()
                        _auto_state["val"] = _gallery_value(_auto_state["recs"])
                        _auto_state["retries"] = 3
                    if _auto_state["retries"] > 0:
                        _auto_state["retries"] -= 1
                        return _auto_state["val"], _auto_state["recs"]
                    return gr.update(), gr.update()

                gr.Timer(5).tick(_auto_refresh, None, [gal, hist_state])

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
                # Кнопка НЕ блокується під час генерації: клік у цей час ставить
                # ще одну перегенерацію в чергу; hover-текст міняє CSS
                # (fs-reroll-busy у studio.css, клас вішає MutationObserver у HEAD
                # за текстом кнопки). Результат забирає таймер-полінг _poll_tick.
                _REROLL_LABEL = "Перегенерувати (новий seed)"
                _REROLL_BUSY_LABEL = "Генерація йде…"

                def _reroll_base_img(rec):
                    rec = rec or {}
                    ref = rec.get("ref")
                    if ref and os.path.isfile(ref):
                        return ref
                    out = rec.get("out")
                    return out if (out and os.path.isfile(out)) else None

                def _reroll_start(rec):
                    # швидкий хендлер: одразу будує workflow і кладе прогон у
                    # чергу ComfyUI — він одразу видно в черзі-доці як pending
                    rec = rec or {}
                    img = _reroll_base_img(rec)
                    if not img:
                        gr.Warning("Файл цієї генерації не знайдено — повторити не вийде")
                        return gr.update()
                    params = rec.get("params") or {}
                    maskf = rec.get("mask_file")
                    maskf = maskf if (maskf and os.path.isfile(maskf)) else None
                    refs = [p for p in (rec.get("refs_files") or [])
                            if p and os.path.isfile(p)]
                    try:
                        _res, ctx = qwen_generate(
                            ([img] + refs) if refs else [img],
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
                            model=params.get("model") or "uc_int8",
                            submit_only=True)
                    except Exception as e:
                        gr.Warning(f"Не вдалось додати в чергу: {e}")
                        return gr.update()
                    with _PENDING_LOCK:
                        _PENDING.append({"kind": "reroll", "t0": time.time(),
                                         "ctx": ctx})
                    print(f"[REROLL] submit ok pid={ctx['prompt_id'][:8]}",
                          flush=True)
                    return gr.update(value=_REROLL_BUSY_LABEL)

                ev_reroll = hist_reroll.click(_reroll_start, [sel_rec], [hist_reroll])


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

                # «Порівняти»: референс | результат (фолбек — до-апскейл) у
                # фулскрін-оверлеї fsShowCompare (HEAD). Пара кладеться в
                # тригер-HTML, його ловить MutationObserver у HEAD.
                def _open_cmp(rec):
                    import html as _h
                    rec = rec or {}
                    a = _file_url(rec.get("ref") or rec.get("raw"))
                    b = _file_url(rec.get("out"))
                    if not a or not b or a == b:
                        gr.Warning("Немає пари для порівняння — потрібні фото і результат")
                        return gr.update()
                    trigger = (f'<div class="fs-cmp-go" '
                               f'data-before="{_h.escape(a, quote=True)}" '
                               f'data-after="{_h.escape(b, quote=True)}"></div>')
                    return gr.update(value=trigger)

                hist_cmp.click(_open_cmp, [sel_rec], [cmp_trigger])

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

                # «Референс → канвас»: вихідне фото запису на канвас (напр., щоб
                # перегенерувати з іншим промптом/параметрами від оригіналу)
                def _open_ref_in_qwen(rec):
                    img = (rec or {}).get("ref")
                    if not img or not os.path.isfile(img):
                        gr.Warning("У цього запису немає референса")
                        return gr.update(), gr.update()
                    return (gr.update(value=_canvas_value(img)),
                            gr.Tabs(selected="tab-qwen"))

                hist_ref_q.click(_open_ref_in_qwen, [sel_rec], [q["editor"], tabs])

        # Полінг завершених прогонів (раз на 2с): submit лише кладе
        # прогон у чергу ComfyUI і реєструє його в _PENDING, тут
        # готові результати забираються з /history — надійніше за
        # .then-ланцюжки Gradio 6.31, які мовчки губляться.
        def _poll_tick():
            out_upd = used_upd = rr_upd = st_upd = flag_upd = gr.update()
            run_upd = gr.update()
            still_run = still_rr = 0
            done_list = []
            with _PENDING_LOCK:
                for p in list(_PENDING):
                    try:
                        r = _qwen_finish(p["ctx"])
                    except Exception as e:
                        print(f"[POLL] помилка прогону: {e}", flush=True)
                        gr.Warning(f"Помилка генерації: {e}")
                        _PENDING.remove(p)
                        continue
                    if r is None:
                        if p["kind"] == "run":
                            still_run += 1
                        else:
                            still_rr += 1
                        continue
                    _PENDING.remove(p)
                    done_list.append((p, r))
            if done_list:
                p, (path, seed_str) = done_list[-1]
                _poll_tick.last["pid"] = p["ctx"]["prompt_id"]
                _poll_tick.last["path"] = path
                _poll_tick.last["seed"] = seed_str
                gr.Info("Готово — нова генерація в історії")
                print(f"[POLL] забрано прогонів: {len(done_list)}",
                      flush=True)
            # ІДЕМПОТЕНТНА ДОСТАВКА: останній результат пересилається КОЖЕН
            # тік — якщо чергову відповідь таймера фронтенд загубив, наступна
            # поверне те саме значення (в іншому разі результат «споживається»
            # одним тіком і при втраті відповіді зникає назавжди)
            if _poll_tick.last["path"]:
                out_upd = gr.update(value=_poll_tick.last["path"])
                used_upd = gr.update(value=_poll_tick.last["seed"])
            run_upd = gr.update(value="Генерація йде…" if still_run
                                else "Запустити Qwen")
            rr_upd = gr.update(value=_REROLL_BUSY_LABEL if still_rr
                               else _REROLL_LABEL)
            # статус: прогони спорожніли — «Готово · N с»
            if not still_run and not still_rr and _poll_tick.prev:
                secs = max(0, time.time() - float(_poll_tick.prev_t0 or 0))
                st_upd = f"Готово · {secs:.0f} с"
                flag_upd = False
            if still_run:
                _poll_tick.prev = True
                _poll_tick.prev_t0 = min(
                    (p["t0"] for p in _PENDING if p["kind"] == "run"),
                    default=_poll_tick.prev_t0)
            return (out_upd, used_upd, run_upd, rr_upd, st_upd, flag_upd)

        _poll_tick.prev = False
        _poll_tick.prev_t0 = 0.0
        _poll_tick.last = {"pid": None, "path": None, "seed": None}
        gr.Timer(2).tick(_poll_tick, None,
                         [q["out"], q["used"], q["run"], hist_reroll,
                          q["st"], q["st_flag"]])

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
            # видалені моделі (штатна int8, UC Q4 GGUF) у збереженні — скидання
            # на єдину робочу uc_int8 (Dropdown не приймає значення поза choices).
            if data.get("q_model") not in (None, "uc_int8"):
                data.pop("q_model")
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
