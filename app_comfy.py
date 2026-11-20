# -*- coding: utf-8 -*-
"""Генератор зображень: Gradio-інтерфейс + ComfyUI як бекенд.

Потрібен запущений ComfyUI:  python D:\\AI\\ComfyUI\\main.py --port 8188
Запуск інтерфейсу:           .venv/Scripts/python app_comfy.py
"""
import html
import json
import os
import random
import shutil
import sys
import tempfile
import threading
import time

# логи у UTF-8 замість системної CP1251 (кракозябри в redirected-консолі)
for _stream in (sys.stdout, sys.stderr):
    if _stream and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass
import urllib.parse
import urllib.request

import gradio as gr

# кастомні компоненти редизайну (канвас маски + вкладка Qwen)
from fs_common import (cmp_trigger_html, make_confirm, progress_pct,
                       reset_progress)
from mask_canvas import decode_canvas
from qwen_tab import AUTO_MAX_SIDE, RESOLUTION_PRESETS, build_qwen_tab
from studio_tab import build_studio_tab

from comfy_api import (COMFY, COMFY_STARTING_FILE, COMFY_OUT, COMFY_INPUT,
                       api, list_loras, upload_image,
                       fit_size, build_qwen_workflow, _wait_output,
                       _grab_image)

from enhancer import (LLM_DIR, LLM_PORT, PILL_SYS_PROMPT, QWEN_SYS_PROMPT,
                      ensure_sidecar, enhance_prompt, complete_pill,
                      apply_pills, apply_sliders, slider_uc)

import pills
import sliders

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
                  keep_style=False, pill_ids=None, final_prompt="",
                  mask_path=None, max_side=1024, upscale=False,
                  mask_feather_pct=4.0, upscale_method="lanczos", model="uc_int8",
                  slider_vals=None, submit_only=False, resume=None):
    # resume: продовження після submit_only — чекаємо результат свого prompt_id
    # (image_paths/prompt у цьому режимі не потрібні — все в ctx)
    if resume is not None:
        return _qwen_collect(resume)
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

    orig_mask_path = mask_path
    orig_ref_files = list(image_paths[1:]) if len(image_paths) > 1 else []

    crop_ctx = None
    if mask_path and image_paths:
        _raw_crop = _prepare_masked_qwen_crop(image_paths[0], mask_path, max_side, upscale)
        if _raw_crop:
            import uuid as _uuid
            crop_path, _crop_mask, crop_box, work_image = _raw_crop
            mask_path = _crop_mask
            image_paths = [crop_path] + image_paths[1:]
            # Зберігаємо work_image на диск — потрібно для стичу після рестарту UI
            _wip = os.path.join(tempfile.gettempdir(),
                                f"fs_work_{_uuid.uuid4().hex}.png")
            work_image.save(_wip, "PNG")
            crop_ctx = {
                "crop_path": crop_path, "crop_mask_path": _crop_mask,
                "crop_box": list(crop_box), "work_image_path": _wip,
            }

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
    elif enhance and (prompt or "").strip():
        # авто-покращення тільки при непорожній інструкції; порожні поля +
        # активні чіпи = генерація ТІЛЬКИ з чіпами (запит юзера 2026-11-18),
        # опис фото можна отримати явно кнопкою «Покращити» — у фінальному
        prompt = enhance_prompt(prompt, image_paths, keep_style=keep_style,
                                mask_path=mask_path)
    # слайдери: позиційні значення пулу → пари зі СВІЖИМ списком видимих
    # (інваріант слот i ↔ visible[i], як у пігулок; значення поза шкалою
    # або = дефолту ігноруються всередині sliders.active_sliders)
    _sl_defs = sliders.visible(sliders.load())
    _sl_vals = list(slider_vals or [])
    pill_ids = [pid for pid in (pill_ids or []) if isinstance(pid, str)]
    prompt = apply_pills(prompt, pills.active_texts(pills.load(), pill_ids))
    prompt = apply_sliders(prompt, _sl_defs, _sl_vals)
    names = [upload_image(p) for p in image_paths]
    mask_name = None
    if mask_path:
        mask_name = upload_image(mask_path)
    lora_name = None if not lora or lora.startswith("(") else lora
    wf = build_qwen_workflow(names, prompt, seed, steps,
                             width=width, height=height,
                             lora=lora_name, lora_strength=lora_strength,
                             denoise=denoise, mask_name=mask_name,
                             upscale=up_size,
                             mask_feather_pct=mask_feather_pct,
                             upscale_method=upscale_method, model=model,
                             negative_prompt=", ".join(slider_uc(_sl_defs, _sl_vals)))
    res = api(f"{COMFY}/prompt", {"prompt": wf}, timeout=60)
    ctx = {"prompt_id": res["prompt_id"], "prompt": prompt, "prompt_raw": prompt_raw,
           "seed": seed, "crop_ctx": crop_ctx, "up_size": up_size,
           "original_ref_path": original_ref_path,
           "orig_mask_path": orig_mask_path, "orig_ref_files": orig_ref_files,
           "log": {"steps": steps, "seed": seed, "denoise": denoise, "lora": lora,
                   "lora_strength": lora_strength, "enhance": enhance,
                   "keep_style": keep_style, "pill_ids": pill_ids,
                   "sliders": {sl["id"]: v for sl, v in
                               sliders.active_sliders(_sl_defs, _sl_vals)},
                   "mask": bool(mask_name),
                   "mask_crop": bool(crop_ctx), "max_side": max_side,
                   "upscale": bool(up_size),
                   "upscale_method": upscale_method if up_size else "off",
                   "model": model,
                   "refs": max(0, len(image_paths) - 1)}}
    if submit_only:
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
        path = _apply_crop_stitch(path, crop_ctx)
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
    {"image": dataURL-jpeg, "mask": null, "w", "h"}. JPEG 95 (не 90): саме
    з цього dataURL будується work_image для маскового стичу, і артефакти
    JPEG розповзались би по ВСЬОМУ кадру («решта піксель-в-піксель» у
    підказці канваса). PNG дав би 0 артефактів, але 1024² ~1.5МБ → base64
    роздув value у 5 разів — компроміс у 95."""
    import base64, io
    from PIL import Image as _PILImage
    with _PILImage.open(image_path) as im:
        im = im.convert("RGB")
        w, h = im.size
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=95)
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

_PENDING_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fs_pending.json")


def _save_pending():
    """Атомарний запис _PENDING у JSON (ctx має бути JSON-серіалізованим)."""
    data = []
    for p in _PENDING:
        ctx = p.get("ctx", {})
        if isinstance(ctx.get("crop_ctx"), tuple):
            continue  # PIL tuple не серіалізується — пропустити
        data.append({"kind": p["kind"], "t0": p["t0"], "ctx": ctx})
    tmp = _PENDING_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, _PENDING_FILE)
    except OSError as e:
        print(f"[PENDING] save error: {e}", flush=True)


def _load_pending():
    """Завантажує збережені прогони при старті. Повертає список або []."""
    if not os.path.isfile(_PENDING_FILE):
        return []
    try:
        with open(_PENDING_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        print(f"[PENDING] load error: {e}", flush=True)
        return []


def _recover_orphans():
    """При старті: забирає завершені прогони з ComfyUI history → history.jsonl.
    Незавершені повертаються в _PENDING для продовження полінгу таймером."""
    saved = _load_pending()
    if not saved:
        return
    print(f"[RECOVER] знайдено {len(saved)} збережених прогонів", flush=True)
    try:
        with urllib.request.urlopen(f"{COMFY}/history", timeout=5) as r:
            history = json.loads(r.read().decode())
    except Exception as e:
        print(f"[RECOVER] ComfyUI недоступний ({e}) — прогони повернуто в чергу", flush=True)
        with _PENDING_LOCK:
            _PENDING.extend(saved)
        return
    recovered = 0
    to_queue = []
    for p in saved:
        ctx = p.get("ctx", {})
        pid = ctx.get("prompt_id", "")
        if history.get(pid, {}).get("outputs"):
            try:
                result = _qwen_finish(ctx)
                if result is not None:
                    recovered += 1
                    print(f"[RECOVER] відновлено {pid[:8]}", flush=True)
                    continue
            except Exception as e:
                print(f"[RECOVER] помилка {pid[:8]}: {e}", flush=True)
        to_queue.append(p)
    if to_queue:
        with _PENDING_LOCK:
            _PENDING.extend(to_queue)
    print(f"[RECOVER] відновлено: {recovered}, в чергу: {len(to_queue)}", flush=True)
    with _PENDING_LOCK:
        _save_pending()


def _apply_crop_stitch(rendered_path, crop_ctx):
    """Вставляє відрендерений кроп назад у повне зображення.
    Підтримує dict (серіалізований, новий) і tuple (legacy in-memory) формати."""
    from PIL import Image as _PILImage
    import uuid as _uuid
    if isinstance(crop_ctx, dict):
        crop_box = tuple(crop_ctx["crop_box"])
        wip = crop_ctx.get("work_image_path")
        if not wip or not os.path.isfile(wip):
            print("[STITCH] work_image загублено — результат без стичу", flush=True)
            return rendered_path
        work_image = _PILImage.open(wip).copy()
    else:
        # Legacy tuple: (crop_path, crop_mask_path, crop_box, work_image)
        _, _, crop_box, work_image = crop_ctx
    x0, y0, x1, y1 = crop_box
    with _PILImage.open(rendered_path) as rendered:
        rendered = rendered.convert("RGB")
        if rendered.size != (x1 - x0, y1 - y0):
            rendered = rendered.resize((x1 - x0, y1 - y0), _PILImage.Resampling.LANCZOS)
        work_image.paste(rendered, (x0, y0))
    stitched = os.path.join(tempfile.gettempdir(),
                            f"qwen_mask_result_{_uuid.uuid4().hex}.png")
    work_image.save(stitched, "PNG")
    return stitched


def _qwen_finish(ctx):
    """Неблокуюча перевірка прогону: None = ще виконується; (path, seed) =
    готово (логує в історію); RuntimeError = ComfyUI повідомив помилку."""
    hist = api(f"{COMFY}/history/{ctx['prompt_id']}")
    entry = hist.get(ctx["prompt_id"]) or {}
    # СТАТУС ПЕРЕВІРЯЄМО ДО outputs: перерваний/помилковий прогон має
    # порожні outputs — інакше він назавжди застрягав би в _PENDING як
    # «виконується» (статус тікав «Генерується… N с», кнопка стоп
    # лишалась активною, а запис оживав би після рестарту з
    # fs_pending.json)
    st = (entry.get("status") or {})
    if st.get("status_str") == "error":
        interrupted = any("interrupted" in str(m).lower()
                          for m in (st.get("messages") or []))
        raise RuntimeError("Генерацію зупинено" if interrupted
                           else "ComfyUI повідомив помилку генерації")
    if not entry.get("outputs"):
        return None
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
        path = _apply_crop_stitch(path, crop_ctx)
    return _log_and_return("qwen", ctx["prompt"], ctx["log"], ctx["original_ref_path"], path, str(ctx["seed"]), ctx["prompt_raw"], raw_download, mask_path=ctx["orig_mask_path"], ref_files=ctx["orig_ref_files"])


def qwen_submit_canvas(editor_value, prompt, final_prompt, auto_enhance,
                       keep_style, pill_ids, lora, lora_strength, denoise, steps, seed,
                       max_side="1024", upscale=False, ref2=None, ref3=None,
                       resolution_scale=100, mask_feather_pct=4.0,
                       upscale_method="lanczos", model="uc_int8",
                       *slider_vals):
    """Швидкий хендлер «Запустити Qwen»: підготовка канваса + POST у чергу
    ComfyUI. Прогон реєструється в _PENDING — його результат забирає
    таймер-полінг (_poll_tick у build_ui). Наступний клік зі зміненими
    параметрами додає ще один прогон у чергу."""
    paths, maskp, kw = _canvas_run_args(editor_value, seed, steps, max_side,
                                        ref2, ref3)
    _res, ctx = qwen_generate(paths, prompt, final_prompt=final_prompt or "",
                              enhance=bool(auto_enhance),
                              keep_style=bool(keep_style),
                              pill_ids=list(pill_ids or []),
                              slider_vals=list(slider_vals or []),
                              lora=lora,
                              lora_strength=float(lora_strength or 1.0),
                              denoise=float(denoise or 1.0),
                              mask_path=maskp, upscale=bool(upscale),
                              mask_feather_pct=float(mask_feather_pct or 4.0),
                              upscale_method=upscale_method, model=model,
                              submit_only=True, **kw)
    with _PENDING_LOCK:
        _PENDING.append({"kind": "run", "t0": time.time(), "ctx": ctx})
        _save_pending()
    print(f"[RUN] submit ok pid={ctx['prompt_id'][:8]}", flush=True)
    return gr.update(value="Генерація йде…")

# порядок виходів load_queue_item = порядок компонентів у build_ui;
# пігулки (32 слоти + pill_state) і слайдери (12 слотів) додаються
# в build_ui ПІСЛЯ цих ключів — у тому ж порядку
_QUEUE_LOAD_KEYS = ("editor", "prompt", "final", "auto", "keep",
                    "lora", "lora_s", "denoise", "steps", "seed", "res", "ups",
                    "ref2", "ref3", "scale", "mask_feather", "upscale_method",
                    "model")
_RESOLUTION_PRESETS = RESOLUTION_PRESETS


def load_queue_item(pid):
    """Клік по рядку черги → підтягнути фото/референси, промпт і налаштування
    прогону на вкладку Qwen («активне» завдання). Прогон шукається в _PENDING;
    завершений (уже прибраний з черги) не підтягується — вкладка не міняється.
    Маска канваса НЕ відновлюється (маска не зберігається в ctx, лише в історії)."""
    pid = (pid or "").strip()
    ctx = None
    with _PENDING_LOCK:
        for p in _PENDING:
            c = p.get("ctx") or {}
            if c.get("prompt_id") == pid:
                ctx = c
                break
    if ctx is None:
        gr.Warning("Прогон уже завершився — налаштування беруться з «Бібліотеки»")
        return [gr.update() for _ in _QUEUE_LOAD_KEYS]
    log = ctx.get("log") or {}
    refs = ctx.get("orig_ref_files") or []

    def _ref(i):
        if len(refs) > i and refs[i] and os.path.isfile(refs[i]):
            return gr.update(value=refs[i])
        return gr.update()

    editor_v = gr.update()
    base_img = ctx.get("original_ref_path")
    if base_img and os.path.isfile(base_img):
        try:
            import base64 as _b64
            import io as _io
            from PIL import Image as _PILImage
            buf = _io.BytesIO()
            with _PILImage.open(base_img) as im:
                im = im.convert("RGB")
                w, h = im.size
                im.save(buf, "JPEG", quality=90)
            url = "data:image/jpeg;base64," + _b64.b64encode(buf.getvalue()).decode()
            editor_v = gr.update(value=json.dumps({"image": url, "mask": None,
                                                   "w": int(w), "h": int(h)}))
        except Exception as e:
            print("queue load editor error:", e)

    res_val = str(log.get("max_side", "авто"))
    if res_val not in _RESOLUTION_PRESETS:
        res_val = "авто"
    lora_val = log.get("lora")
    lora_upd = gr.update(value=lora_val) if lora_val else gr.update()

    # пігулки: слоти показують УВІМКНЕНІ чіпи за id з лога (id пігулок, яких
    # вже не існує, мовчки пропускаються — набір міг змінитися після прогону)
    active_ids = {pid for pid in (log.get("pill_ids") or [])
                  if isinstance(pid, str)}
    vis = pills.visible(pills.load())

    # слайдери: значення з лога {id: value}; слот поза логом → дефолт.
    # Легаси-логи (до системи слайдерів): breast_size → пресет-слайдер,
    # впізнається по сходинках BSIZE_SNIPPETS.
    vis_sl = sliders.visible(sliders.load())
    sl_log = log.get("sliders")
    if not isinstance(sl_log, dict):
        sl_log = {}
        try:
            _lb = int(log.get("breast_size") or 0)
        except (TypeError, ValueError):
            _lb = 0
        if _lb:
            _preset_keys = {sliders._key(k) for k in sliders.BSIZE_SNIPPETS}
            for _s in vis_sl:
                if set((_s.get("steps") or {}).keys()) == _preset_keys:
                    sl_log = {_s["id"]: _lb}
                    break

    return [
        editor_v,
        gr.update(value=ctx.get("prompt_raw") or ctx.get("prompt") or ""),
        gr.update(value=ctx.get("prompt") or ""),
        gr.update(value=bool(log.get("enhance", True))),
        gr.update(value=bool(log.get("keep_style"))),
        lora_upd,
        gr.update(value=float(log.get("lora_strength") or 1.0)),
        gr.update(value=float(log.get("denoise") or 1.0)),
        gr.update(value=int(log.get("steps") or 25)),
        gr.update(value=str(ctx.get("seed") or "-1")),
        gr.update(value=res_val),
        gr.update(value=bool(log.get("upscale"))),
        _ref(0),
        _ref(1),
        gr.update(),
        gr.update(),
        gr.update(value=log.get("upscale_method", "lanczos")),
        gr.update(value=log.get("model", "uc_int8")),
        *[gr.update(value=sl_log.get(vis_sl[i]["id"], vis_sl[i]["default"]))
          if i < len(vis_sl)
          else gr.update()
          for i in range(sliders.SLIDER_POOL_SIZE)],
        *[gr.update(value=i < len(vis) and vis[i]["id"] in active_ids)
          for i in range(pills.POOL_SIZE)],
        gr.update(value=[pid for pid in (log.get("pill_ids") or [])
                         if isinstance(pid, str)]),
    ]



def qwen_run_canvas(editor_value, prompt, final_prompt, auto_enhance,
                    keep_style, pill_ids, lora, lora_strength, denoise, steps, seed,
                    max_side="1024", upscale=False, ref2=None, ref3=None,
                    resolution_scale=100, mask_feather_pct=4.0,
                    upscale_method="lanczos", model="uc_int8",
                    *slider_vals):
    """Обробник «Запустити Qwen» одним викликом (демо-режим / сумісність):
    editor_value — JSON-рядок {image, mask, w, h} з компонента.
    ref2/ref3 — шляхи до референсів (одяг / персонаж / стиль) або None:
    перше фото = латент-база (композиція), решта — conditioning."""
    paths, maskp, kw = _canvas_run_args(editor_value, seed, steps, max_side,
                                        ref2, ref3)
    return qwen_generate(paths, prompt, final_prompt=final_prompt or "",
                         enhance=bool(auto_enhance),
                         keep_style=bool(keep_style),
                         pill_ids=list(pill_ids or []),
                         slider_vals=list(slider_vals or []),
                         lora=lora,
                         lora_strength=float(lora_strength or 1.0),
                         denoise=float(denoise or 1.0), mask_path=maskp,
                         upscale=bool(upscale),
                         mask_feather_pct=float(mask_feather_pct or 4.0),
                         upscale_method=upscale_method, model=model, **kw)


def qwen_enhance_canvas(editor_value, prompt, final_prompt="", keep_style=False,
                        pill_ids=None, ref2=None, ref3=None, *slider_vals):
    """«Покращити промпт» для канваса mask_canvas: показує результат
    enhancer'а ДО генерації, юзер може відредагувати фінальний промпт.
    ДЖЕРЕЛО = «Фінальний промпт», якщо непорожній, інакше «Що зробити»
    (фікс 2026-11-18: кнопка читала лише «Що зробити» → з порожнім полем
    4B вигадував «інструкцію» сам і роздягав; юзер же пише у фінальне).
    Пігулки і повзунки ДОЛІПЛЮЮТЬСЯ до результату (юзер хоче бачити у
    «Фінальному» готовий текст з чіпами; apply_pills/apply_sliders
    ідемпотентні — при генерації дубля не буде).
    Референси передаються далі — enhancer бачить одяг/стиль і описує
    перенесення, а не вигадує річ сам."""
    img, mask = decode_canvas(editor_value)
    photo = _pil_tmp(img, "qwen_canvas_photo.png")
    maskp = _pil_tmp(mask, "qwen_canvas_mask.png")
    refs = [r for r in (ref2, ref3) if r]
    if not photo and refs:
        photo, refs = refs[0], refs[1:]
    src = (final_prompt or "").strip() or (prompt or "").strip()
    text = enhance_prompt(src, ([photo] if photo else []) + refs,
                          keep_style=bool(keep_style), mask_path=maskp)
    _sl_defs = sliders.visible(sliders.load())
    _sl_vals = list(slider_vals or [])
    text = apply_pills(text, pills.active_texts(pills.load(), pill_ids or []))
    return apply_sliders(text, _sl_defs, _sl_vals)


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
SETTINGS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui_settings.json")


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
# FS_BUILD; той самий скрипт порівнює свою мітку з / (no-store) і сам
# перезавантажує сторінку, коли сервер повернувся з новим білдом (рестарт
# з трея — стара вкладка оживає сама, без банера і Ctrl+Shift+R).
FS_BUILD = time.strftime("%Y%m%d%H%M%S")

# Шрифти підключаються через head (Gradio 6: head/css живуть у launch())
# + глобальний JS: Ctrl+Enter = запуск (П.4), дії рядків черги-дока (П.1),
# авто-згортання дока на вузьких екранах.
_HEAD_P1 = r'''<link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;700&family=Inter:wght@400;500;600&display=swap" rel="stylesheet"><script>document.addEventListener('keydown',function(e){if((e.ctrlKey||e.metaKey)&&e.key==='Enter'){var ae=document.activeElement;if(ae&&/TEXTAREA|INPUT/.test(ae.tagName)){var panes=document.querySelectorAll('[role=tabpanel]');var panel=null;for(var i=0;i<panes.length;i++){if(panes[i].offsetParent!==null){panel=panes[i];break;}}var scope=panel||document;var btns=scope.querySelectorAll('.fs-btn-run');for(var j=0;j<btns.length;j++){if(btns[j].offsetParent!==null){e.preventDefault();btns[j].click();break;}}}}});window.fsQueueAnim=function(d,collapse){if(d.dataset.fsQAnim)return;d.dataset.fsQAnim='1';window.fsDockTouched=1;var r0=d.getBoundingClientRect(),c0=getComputedStyle(d);var a={width:r0.width+'px',height:r0.height+'px',paddingLeft:c0.paddingLeft,paddingRight:c0.paddingRight};d.style.transition='none';if(collapse)d.classList.add('fs-collapsed');else d.classList.remove('fs-collapsed');var r1=d.getBoundingClientRect(),c1=getComputedStyle(d);var b={width:r1.width+'px',height:r1.height+'px',paddingLeft:c1.paddingLeft,paddingRight:c1.paddingRight};var cw=r1.width-parseFloat(c1.paddingLeft)-parseFloat(c1.paddingRight);d.style.setProperty('min-width','0px','important');var anim=d.animate?d.animate([a,b],{duration:220,easing:'cubic-bezier(.4,0,.2,1)'}):null;var fade=collapse?[d.querySelector('.fs-qmini')]:[].slice.call(d.querySelectorAll('.fs-qhead,.fs-qbody,.fs-qctl'));for(var k=0;k<fade.length;k++){if(!fade[k])continue;if(!collapse)fade[k].style.minWidth=cw+'px';if(fade[k].animate)fade[k].animate([{opacity:0},{opacity:1}],{duration:180,easing:'ease'});}var done=0;var fin=function(){if(done)return;done=1;if(anim){try{anim.cancel();}catch(e){}}d.style.removeProperty('min-width');d.style.transition='';for(var k=0;k<fade.length;k++){if(fade[k])fade[k].style.minWidth='';}delete d.dataset.fsQAnim;};if(anim)anim.onfinish=fin;setTimeout(fin,320);};document.addEventListener('click',function(e){var d=e.target.closest('.fs-qdel');if(d){e.preventDefault();var ta=document.querySelector('.fs-q-target textarea');if(ta){ta.value=d.getAttribute('data-pid')||'';ta.dispatchEvent(new Event('input',{bubbles:true}));setTimeout(function(){var b=document.getElementById('q-del-btn');if(b)b.click();},80);}return;}var cd=e.target.closest('.fs-queue-dock.fs-collapsed');if(cd&&!e.target.closest('.fs-qctl')){window.fsQueueAnim(cd,false);return;}var lt=e.target.closest('.fs-look-toggle');if(lt){var g=lt.closest('.fs-checks');if(g){if(g.getAttribute('data-fs-anim'))return;g.setAttribute('data-fs-anim','1');setTimeout(function(){g.removeAttribute('data-fs-anim');},300);if(g.classList.contains('fs-look-open')){var ex=g.querySelectorAll('.fs-look-extra');var k=0;var h0=g.getBoundingClientRect().height;g.style.setProperty('overflow','hidden','important');for(k=0;k<ex.length;k++)ex[k].style.setProperty('display','none','important');var hc=g.getBoundingClientRect().height;for(k=0;k<ex.length;k++)ex[k].style.removeProperty('display');for(k=0;k<ex.length;k++){ex[k].style.setProperty('display','inline-flex','important');ex[k].style.setProperty('animation','none','important');}g.classList.remove('fs-look-open');g.classList.add('fs-tip-off');window.fsAnimBusy=1;var anms=[];if(g.animate){anms.push(g.animate([{height:h0+'px'},{height:hc+'px'}],{duration:220,easing:'cubic-bezier(.4,0,.2,1)',fill:'forwards'}));for(k=0;k<ex.length;k++){if(ex[k].animate)anms.push(ex[k].animate([{opacity:1},{opacity:0}],{duration:180,easing:'ease',fill:'forwards'}));}}var fdone=0;var fin=function(){if(fdone)return;fdone=1;window.fsAnimBusy=0;g.classList.remove('fs-tip-off');for(k=0;k<ex.length;k++){ex[k].style.removeProperty('display');ex[k].style.removeProperty('animation');}g.style.overflow='';for(var i=0;i<anms.length;i++){try{anms[i].cancel();}catch(e){}}};if(anms.length)anms[0].onfinish=fin;setTimeout(fin,400);lt.textContent='Додатки до промпта ▾';;}else{var hcur=g.getBoundingClientRect().height;window.fsAnimBusy=1;window.fsAnimOpen(g);g.style.setProperty('overflow','hidden','important');g.style.height=hcur+'px';g.classList.add('fs-look-open');g.classList.add('fs-tip-off');g.style.height='auto';var hf=g.getBoundingClientRect().height;g.style.height=hcur+'px';void g.offsetHeight;g.style.transition='height .22s cubic-bezier(.4,0,.2,1)';g.style.height=hf+'px';setTimeout(function(){g.style.transition='';g.style.height='';g.style.overflow='';window.fsAnimBusy=0;g.classList.remove('fs-tip-off');window.fsChipTips();window.fsTicks();},230);lt.textContent='Сховати додатки ▴';}}}var st=e.target.closest('.fs-slider-toggle');if(st){var sg=st.closest('.fs-slider-group');if(sg){var so=sg.querySelector('.fs-slider-options');if(so){if(sg.getAttribute('data-fs-anim'))return;sg.setAttribute('data-fs-anim','1');setTimeout(function(){sg.removeAttribute('data-fs-anim');},300);var fsg=window.fsGap(so);if(sg.classList.contains('fs-sliders-open')){var h0=so.getBoundingClientRect().height;window.fsAnimBusy=1;so.style.setProperty('overflow','hidden','important');var anms=[];if(so.animate){anms.push(so.animate([{height:h0+'px',marginTop:'0px'},{height:'0px',marginTop:(-fsg)+'px'}],{duration:220,easing:'cubic-bezier(.4,0,.2,1)',fill:'forwards'}));anms.push(so.animate([{opacity:1},{opacity:0}],{duration:180,easing:'ease',fill:'forwards'}));var sdone=0;var sfin=function(){if(sdone)return;sdone=1;window.fsAnimBusy=0;sg.classList.remove('fs-sliders-open');st.textContent='Повзунки ▾';so.style.overflow='';so.style.height='';so.style.marginTop='';so.style.opacity='';window.fsTicks();for(var i=0;i<anms.length;i++){try{anms[i].cancel();}catch(e){}}};anms[0].onfinish=sfin;setTimeout(sfin,400);}else{sg.classList.remove('fs-sliders-open');so.style.overflow='';}}else{window.fsAnimBusy=1;window.fsAnimOpen(sg);sg.classList.add('fs-sliders-open');st.textContent='Сховати повзунки ▴';so.style.setProperty('overflow','hidden','important');so.style.height='0px';so.style.marginTop=(-fsg)+'px';void so.offsetHeight;so.style.transition='height .22s cubic-bezier(.4,0,.2,1),margin-top .22s cubic-bezier(.4,0,.2,1)';so.style.height=so.scrollHeight+'px';so.style.marginTop='0px';setTimeout(function(){so.style.transition='';so.style.height='';so.style.marginTop='';so.style.overflow='';window.fsAnimBusy=0;window.fsTicks();},240);}}}}var t=e.target.closest('.fs-qtoggle');if(t){var root=t.closest('.fs-queue-dock');if(root)window.fsQueueAnim(root,!root.classList.contains('fs-collapsed'));}var qr=e.target.closest('.fs-qrow[data-pid]');if(qr){var ta=document.querySelector('.fs-q-load-target textarea');if(ta){ta.value=qr.getAttribute('data-pid');ta.dispatchEvent(new Event('input',{bubbles:true}));var lb=document.getElementById('q-load-btn');if(lb)setTimeout(function(){lb.click();},80);}return;}});function fsCollapseDock(){if(window.fsDockTouched)return;if(window.innerWidth<1360){document.querySelectorAll('.fs-queue-dock').forEach(function(d){d.classList.add('fs-collapsed');});}}window.addEventListener('DOMContentLoaded',fsCollapseDock);setTimeout(fsCollapseDock,3000);setTimeout(fsCollapseDock,8000);window.fsShowFull=function(src){var ov=document.createElement('div');ov.style.cssText='position:fixed;inset:0;background:rgba(0,0,0,.86);z-index:99999;display:flex;align-items:center;justify-content:center;cursor:zoom-out';var im=document.createElement('img');im.src=src;im.style.cssText='width:96vw;height:92vh;object-fit:contain';ov.appendChild(im);var close=function(){document.removeEventListener('keydown',esc);ov.remove();};var esc=function(e){if(e.key==='Escape')close();};document.addEventListener('keydown',esc);ov.addEventListener('click',close);document.body.appendChild(ov);};window.fsHelpFabSync=function(){var col=document.querySelector('.fs-sticky.fs-result-column');var btn=document.querySelector('.fs-help-btn');if(!col||!btn)return;if(!window.fsLabEl||!window.fsLabEl.isConnected){var w=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);var n;while((n=w.nextNode())){if((n.nodeValue||'').trim().toLowerCase()==='результат'){window.fsLabEl=n.parentElement;break;}}}if(!window.fsLabEl)return;var img=document.getElementById('qwen-out-img');if(!img)return;var cr=col.getBoundingClientRect(),lr=window.fsLabEl.getBoundingClientRect(),br=btn.getBoundingClientRect();var ir=img.getBoundingClientRect();btn.style.top=Math.max(0,Math.round(lr.top+lr.height/2-cr.top-br.height/2))+'px';btn.style.right=Math.max(0,Math.round(cr.right-ir.right+14))+'px';};window.setInterval(fsHelpFabSync,1000);window.fsCmpPickSync=function(){var h=document.querySelector('.fs-cmp-pick-hint .fs-cmp-pick-on');document.body.classList.toggle('fs-cmp-picking',!!h);var g=document.querySelector('.fs-gallery .grid-container');if(!g)return;var pk=h?(h.getAttribute('data-picks')||'').split(','):[];var its=g.querySelectorAll('.gallery-item');for(var k=0;k<its.length;k++){its[k].classList.toggle('fs-picked',pk.indexOf(''+k)!==-1);}};new MutationObserver(function(){if(window.fsAnimBusy)return;var t=document.querySelector('.fs-cmp-go:not(.fs-done)');if(t){t.classList.add('fs-done');fsShowCompare(t.getAttribute('data-before'),t.getAttribute('data-after'),t.getAttribute('data-lbl1'),t.getAttribute('data-lbl2'));}var rbs=document.querySelectorAll('.fs-reroll-btn,.fs-btn-run');for(var k=0;k<rbs.length;k++){var rb=rbs[k];var busy=rb.textContent.indexOf('Генерація йде')!==-1;if(busy!==rb.classList.contains('fs-reroll-busy'))rb.classList.toggle('fs-reroll-busy',busy);}fsChipTips();fsTicks();fsCmpPickSync();fsHelpFabSync();}).observe(document.body,{childList:true,subtree:true,characterData:true});window.fsHelpClose=function(){var p=document.getElementById('fs-help-pop');if(!p)return;p.classList.add('fs-help-pop-out');setTimeout(function(){p.remove();},130);document.removeEventListener('keydown',fsHelpEsc);document.removeEventListener('click',fsHelpOut);window.removeEventListener('scroll',fsHelpClose,true);};window.fsHelpEsc=function(e){if(e.key==='Escape')fsHelpClose();};window.fsHelpOut=function(e){var p=document.getElementById('fs-help-pop');if(p&&!p.contains(e.target)&&!(window.fsHelpBtn&&window.fsHelpBtn.contains(e.target)))fsHelpClose();};window.fsHelpToggle=function(btn){if(document.getElementById('fs-help-pop')){fsHelpClose();return;}var src=document.getElementById('fs-help-src');if(!src)return;var pop=document.createElement('div');pop.id='fs-help-pop';pop.className='fs-help-pop';pop.innerHTML=src.innerHTML;var x=document.createElement('button');x.type='button';x.className='fs-help-x';x.textContent='\u2715';x.addEventListener('click',function(e){e.stopPropagation();fsHelpClose();});pop.appendChild(x);document.body.appendChild(pop);var r=btn.getBoundingClientRect();pop.style.top=(r.bottom+8)+'px';pop.style.right=Math.max(10,window.innerWidth-r.right-2)+'px';window.fsHelpBtn=btn;setTimeout(function(){document.addEventListener('click',fsHelpOut);},0);document.addEventListener('keydown',fsHelpEsc);window.addEventListener('scroll',fsHelpClose,true);};document.addEventListener('click',function(e){var b=e.target.closest('.fs-help-btn');if(b){e.preventDefault();window.fsHelpToggle(b);}});window.fsChipSync=function(){var ls=document.querySelectorAll('.fs-checks label.checkbox-container');for(var k=0;k<ls.length;k++){var ci=ls[k].querySelector('input');if(ci)ls[k].classList.toggle('fs-chip-on',!!ci.checked);}};window.fsChipTips=function(){var tips=(function(){var el=document.getElementById('fs-pill-tips');try{return el?JSON.parse(el.getAttribute('data-tips')||'{}'):{}}catch(e){return{}}})();;var ls=document.querySelectorAll('.fs-checks label.checkbox-container');for(var k=0;k<ls.length;k++){var t=ls[k].textContent.trim();var tip=tips[t];if(tip&&ls[k].getAttribute('data-tip')!==tip)ls[k].setAttribute('data-tip',tip);var card=ls[k].closest('.fs-card');if(card){var lr=ls[k].getBoundingClientRect(),cr=card.getBoundingClientRect();ls[k].classList.toggle('fs-tip-r',!!tip&&(lr.left-cr.left)+240>cr.width);}var st2=document.getElementById('fs-slider-tips');var tips2={};if(st2){try{tips2=JSON.parse(st2.getAttribute('data-tips')||'{}')}catch(e){}}var sls=document.querySelectorAll('.fs-sl label');for(var k2=0;k2<sls.length;k2++){var sp=sls[k2].querySelector('span');var t2=sp?sp.textContent.trim():sls[k2].textContent.trim();var tip2=tips2[t2];if(tip2&&sls[k2].getAttribute('data-tip')!==tip2)sls[k2].setAttribute('data-tip',tip2);}}};window.addEventListener('resize',function(){fsChipTips();fsTicks();});window.fsTicks=function(){var ins=document.querySelectorAll('input[type=range]');for(var k=0;k<ins.length;k++){var inp=ins[k];if(inp.closest('.mc'))continue;var mn=parseFloat(inp.min||inp.getAttribute('aria-valuemin')),mx=parseFloat(inp.max||inp.getAttribute('aria-valuemax')),st=parseFloat(inp.step)||1;if(!isFinite(mn)||!isFinite(mx))continue;var n=Math.round((mx-mn)/st);if(n<1)continue;var ts=st;var tot=n+1;if(tot>16){ts=st*Math.ceil(tot/12);tot=Math.round((mx-mn)/ts)+1;}var cont=inp.closest('.fs-sl')||inp.closest('.slider_input_container')||inp.parentElement;if(!cont)continue;var rect=inp.getBoundingClientRect(),cr=cont.getBoundingClientRect();if(!rect.width)continue;var left=rect.left-cr.left,width=rect.width,top=rect.top-cr.top+rect.height/2+3;var box=cont.querySelector('.fs-ticks');if(box){box.style.left=left+'px';box.style.top=top+'px';box.style.width=width+'px';var span=Math.max(0,width-14);for(var j=0;j<box.children.length;j++){var p=box.children.length>1?j/(box.children.length-1):0;box.children[j].style.left=(span*p+6.5)+'px';}continue;}box=document.createElement('div');box.className='fs-ticks';box.style.left=left+'px';box.style.top=top+'px';box.style.width=width+'px';for(var i=0;i<tot;i++)(function(i){var d=document.createElement('div');d.className='fs-tick';var p=tot>1?i/(tot-1):0;d.style.left=(Math.max(0,width-14)*p+6.5)+'px';d.addEventListener('click',function(e){e.stopPropagation();inp.value=mn+i*ts;inp.dispatchEvent(new Event('input',{bubbles:true}));inp.dispatchEvent(new Event('change',{bubbles:true}));});box.appendChild(d);})(i);cont.appendChild(box);}};window.fsAnimOpen=function(el){el.classList.add('fs-anim-open');clearTimeout(el._fsAO);el._fsAO=setTimeout(function(){el.classList.remove('fs-anim-open');},400);};window.fsGap=function(el){var p=el.parentElement;while(p&&getComputedStyle(p).display==='contents')p=p.parentElement;if(!p)return 0;var cs=getComputedStyle(p);if(cs.display.indexOf('flex')===-1&&cs.display.indexOf('grid')===-1)return 0;return parseFloat(cs.rowGap)||0;};window.fsScrollBy=function(px){var y0=window.scrollY;try{window.scrollBy({top:px,behavior:'smooth'});}catch(e){}setTimeout(function(){if(Math.abs(window.scrollY-y0)<2)window.scrollTo(0,y0+px);},180);};document.addEventListener('click',function(e){var b=e.target.closest('#tab-qwen button.label-wrap');if(b){var acc=b.closest('.gr-accordion');if(!acc)return;var c=acc.querySelector('[data-testid=accordion-content]');if(!c)return;if(b.dataset.fsAnim){return;}if(c.style.display!=='none'){e.stopPropagation();e.preventDefault();b.dataset.fsAnim='1';c.style.overflow='hidden';c.style.height=c.scrollHeight+'px';b.style.marginBottom='0px';void c.offsetHeight;c.style.transition='height .22s cubic-bezier(.4,0,.2,1),opacity .2s ease,transform .22s ease';c.style.height='0px';c.style.opacity='0';c.style.transform='translateY(-6px)';setTimeout(function(){c.style.transition='';c.style.height='';c.style.overflow='';c.style.opacity='';c.style.transform='';if(c.style.display!=='none')b.click();setTimeout(function(){delete b.dataset.fsAnim;b.style.marginBottom='';},60);},230);return;}e.stopPropagation();e.preventDefault();b.dataset.fsAnim='1';window.fsAnimOpen(acc);b.click();c.style.overflow='hidden';c.style.height='0px';c.style.transition='height .22s cubic-bezier(.4,0,.2,1)';var n=0;requestAnimationFrame(function retry(){if(c.scrollHeight<2&&n++<60){requestAnimationFrame(retry);return;}c.style.height=c.scrollHeight+'px';setTimeout(function(){c.style.transition='';c.style.height='';c.style.overflow='';fsTicks();var r=c.getBoundingClientRect();var over=r.bottom-window.innerHeight;if(over>0){var hb=b.getBoundingClientRect();var byHeader=hb.top-16;if(byHeader<0)byHeader=0;fsScrollBy(Math.min(over+16,byHeader));}delete b.dataset.fsAnim;},230);});return;}var lt=e.target.closest('.fs-look-toggle');if(lt){setTimeout(function(){var g=lt.closest('.fs-checks');if(!g||!g.classList.contains('fs-look-open'))return;var ex=g.querySelectorAll('.fs-look-extra');var last=ex[ex.length-1];if(!last)return;var r=last.getBoundingClientRect();var over=r.bottom-window.innerHeight;if(over>0)fsScrollBy(over+12);},260);return;}var d=e.target.closest('details.fs-help');if(d){var sm=e.target.closest('summary');if(!sm||sm.parentNode!==d)return;e.preventDefault();if(d.dataset.fsAnim)return;d.dataset.fsAnim='1';var hb=d.querySelector('.fs-help-body');var wasOpen=d.open;var h0=d.getBoundingClientRect().height;var h1;if(wasOpen){d.open=false;h1=d.getBoundingClientRect().height;d.open=true;}else{d.open=true;h1=d.getBoundingClientRect().height;}d.style.setProperty('overflow','hidden','important');var an=[];if(d.animate){an.push(d.animate([{height:h0+'px'},{height:h1+'px'}],{duration:220,easing:'cubic-bezier(.4,0,.2,1)',fill:'forwards'}));if(wasOpen&&hb&&hb.animate)an.push(hb.animate([{opacity:1},{opacity:0}],{duration:180,easing:'ease',fill:'forwards'}));}if(!wasOpen)window.fsAnimOpen(d);var hdone=0;var hfin=function(){if(hdone)return;hdone=1;if(wasOpen)d.open=false;for(var i=0;i<an.length;i++){try{an[i].cancel();}catch(x){}}d.style.removeProperty('overflow');delete d.dataset.fsAnim;};if(an.length)an[0].onfinish=hfin;setTimeout(hfin,320);if(!wasOpen)setTimeout(function(){if(!d.open||!hb)return;var r=hb.getBoundingClientRect();var over=r.bottom-window.innerHeight;if(over>0)fsScrollBy(over+12);},250);return;}},true);document.addEventListener('click',function(e){var tb=e.target.closest('[role=tab]');if(tb)document.body.classList.toggle('fs-studio-tab',tb.textContent.indexOf('Студія')!==-1);},true);document.addEventListener('click',function(e){var st3=e.target.closest('.fs-subtab');if(st3){document.body.classList.toggle('fs-subtab-sl',st3.getAttribute('data-subtab')==='sl');var ps2=st3.parentNode;for(var j=0;j<ps2.children.length;j++)ps2.children[j].classList.toggle('on',ps2.children[j]===st3);return;}},true);window.fsGroupExclusive=function(cb){if(!cb.checked)return;var wrap=cb.closest('.fs-checks');if(!wrap)return;var tipsEl=document.getElementById('fs-pill-tips');var groups={};try{groups=JSON.parse(tipsEl.getAttribute('data-groups')||'{}')}catch(e){}var lbl=cb.closest('label');if(!lbl)return;var name=lbl.textContent.trim();var g=groups[name];if(!g)return;var ls=wrap.querySelectorAll('label.checkbox-container');for(var k=0;k<ls.length;k++){var l=ls[k];if(l===lbl)continue;var other=l.querySelector('input[type=checkbox]');if(other&&other.checked&&groups[l.textContent.trim()]===g){other.checked=false;other.dispatchEvent(new Event('change',{bubbles:true}));}}};document.addEventListener('change',function(e){fsChipSync();if(e.target&&e.target.type==='checkbox')fsGroupExclusive(e.target);},true);document.addEventListener('DOMContentLoaded',function(){fsChipSync();fsChipTips();fsTicks();fsCmpPickSync();fsHelpFabSync();});window.setInterval(function(){fsChipSync();},1500);fsChipSync();fsChipTips();fsTicks();window.fsShowCompare=function(before,after,lbl1,lbl2){var ov=document.createElement('div');ov.style.cssText='position:fixed;inset:0;background:rgba(0,0,0,.9);z-index:100000;display:flex;align-items:center;justify-content:center;cursor:ew-resize';var wrap=document.createElement('div');wrap.style.cssText='position:relative;width:96vw;height:92vh;touch-action:none';var afterImg=new Image();afterImg.src=after;afterImg.style.cssText='width:100%;height:100%;object-fit:contain;display:block;pointer-events:none';afterImg.onload=function(){var vw=window.innerWidth*.96,vh=window.innerHeight*.92;var s=Math.min(vw/this.naturalWidth,vh/this.naturalHeight);wrap.style.width=Math.round(this.naturalWidth*s)+'px';wrap.style.height=Math.round(this.naturalHeight*s)+'px';setPos(pos);};var beforeImg=new Image();beforeImg.src=before;beforeImg.style.cssText='position:absolute;top:0;left:0;width:100%;height:100%;object-fit:contain;pointer-events:none';var bar=document.createElement('div');bar.style.cssText='position:absolute;top:0;bottom:0;width:3px;background:#fff;box-shadow:0 0 6px rgba(0,0,0,.6);pointer-events:none';wrap.appendChild(afterImg);wrap.appendChild(beforeImg);wrap.appendChild(bar);var mkLbl=function(t,side){var l=document.createElement('div');l.textContent=t;l.style.cssText='position:absolute;top:8px;'+side+':10px;font:600 12px Inter,sans-serif;color:#fff;background:rgba(0,0,0,.55);padding:3px 10px;border-radius:999px;pointer-events:none';return l;};wrap.appendChild(mkLbl(lbl1||'До','left'));wrap.appendChild(mkLbl(lbl2||'Після','right'));var pos=50;var setPos=function(p){pos=Math.max(0,Math.min(100,p));beforeImg.style.clipPath='inset(0 '+(100-pos)+'% 0 0)';bar.style.left=pos+'%';};var drag=false;wrap.addEventListener('pointerdown',function(e){e.preventDefault();drag=true;wrap.setPointerCapture(e.pointerId);mv(e);});var mv=function(e){if(!drag)return;e.preventDefault();var r=wrap.getBoundingClientRect();setPos((e.clientX-r.left)/r.width*100);};wrap.addEventListener('pointermove',mv);wrap.addEventListener('pointerup',function(){drag=false;});var close=function(){document.removeEventListener('keydown',esc);ov.remove();};var esc=function(e){if(e.key==='Escape')close();};document.addEventListener('keydown',esc);ov.addEventListener('click',function(e){if(e.target===ov)close();});ov.appendChild(wrap);document.body.appendChild(ov);setPos(50);};document.addEventListener('click',function(e){var m=e.target.closest('.fs-pill-manage');if(m){var ts=document.querySelectorAll('[role=tab]');for(var i=0;i<ts.length;i++){if(ts[i].textContent.indexOf('Студія')!==-1){ts[i].click();break;}}}},true);document.addEventListener('click',function(e){var pk=e.target.closest('.fs-pill-pick');if(pk){e.preventDefault();var wrap=pk.closest('.fs-pill-tablewrap');var isSl=!!wrap&&!!wrap.querySelector('.fs-pill-tr[data-sid]');var key=isSl?'data-sid':'data-pid';var rows,ids;if(pk.classList.contains('fs-pill-pick-all')){rows=[].slice.call(wrap.querySelectorAll('.fs-pill-tr['+key+']'));var all=rows.length>0&&rows.every(function(x){return x.classList.contains('fs-picked')});rows.forEach(function(x){x.classList.toggle('fs-picked',!all)});pk.classList.toggle('fs-all',!all);}else{var tr=pk.closest('.fs-pill-tr');if(tr)tr.classList.toggle('fs-picked');var allr=[].slice.call(wrap.querySelectorAll('.fs-pill-tr['+key+']'));var ev2=allr.length>0&&allr.every(function(x){return x.classList.contains('fs-picked')});var pa=wrap.querySelector('.fs-pill-pick-all');if(pa)pa.classList.toggle('fs-all',ev2);}ids=[].map.call(wrap.querySelectorAll('.fs-pill-tr.fs-picked'),function(r){return r.getAttribute(key)});var t=document.querySelector(isSl?'#sl-picked-target textarea':'#st-picked-target textarea');if(t){t.value=ids.join(',');t.dispatchEvent(new Event('input',{bubbles:true}));setTimeout(function(){var b=document.getElementById(isSl?'sl-picked-btn':'st-picked-btn');if(b)b.click();},60);}return;}var ey=e.target.closest('.fs-pill-eye');if(ey){e.preventDefault();var er=ey.closest('.fs-pill-tr');var iw=ey.closest('.fs-pill-tablewrap');var iSl=!!iw&&!!iw.querySelector('.fs-pill-tr[data-sid]');er.classList.toggle('mut');ey.classList.toggle('off');var cc=iw.closest('.fs-card').querySelector('.fs-cnt');if(cc){var alleyes=iw.querySelectorAll('.fs-pill-eye');var hid=0;for(var qi=0;qi<alleyes.length;qi++){if(alleyes[qi].classList.contains('off'))hid++;}var base=cc.textContent.split('·')[0].trim();cc.textContent=base+(hid?' · сховано '+hid:'');}var iid=er.getAttribute(iSl?'data-sid':'data-pid');var t5=document.querySelector(iSl?'#sl-eye-target textarea':'#st-eye-target textarea');if(t5){t5.value=iid;t5.dispatchEvent(new Event('input',{bubbles:true}));setTimeout(function(){var b5=document.getElementById(iSl?'sl-eye-btn':'st-eye-btn');if(b5)b5.click();},10);}return;}var r=e.target.closest('.fs-pill-tr[data-pid]');if(r){var t=document.querySelector('#st-pid-target textarea');if(t){t.value=r.getAttribute('data-pid');t.dispatchEvent(new Event('input',{bubbles:true}));setTimeout(function(){var b=document.getElementById('st-row-btn');if(b)b.click();},80);}return;}var s=e.target.closest('.fs-pill-chip[data-sort]');if(s){var ps=s.parentNode;for(var i=0;i<ps.children.length;i++)ps.children[i].classList.toggle('on',ps.children[i]===s);var sw=s.closest('.fs-pill-tablewrap');var isSl=!!sw&&!!sw.querySelector('.fs-pill-tr[data-sid]');var t4=document.querySelector(isSl?'#sl-sort-target textarea':'#st-sort-target textarea');if(t4){t4.value=s.getAttribute('data-sort');t4.dispatchEvent(new Event('input',{bubbles:true}));setTimeout(function(){var b4=document.getElementById(isSl?'sl-sort-btn':'st-sort-btn');if(b4)b4.click();},60);}return;}var c=e.target.closest('.fs-pill-chip[data-cat]');if(c){var t2=document.querySelector('#st-filter-target textarea');if(t2){t2.value=c.getAttribute('data-cat');t2.dispatchEvent(new Event('input',{bubbles:true}));setTimeout(function(){var b2=document.getElementById('st-filter-btn');if(b2)b2.click();},80);}return;}},true);document.addEventListener('click',function(e){var r=e.target.closest('.fs-sl-tr[data-sid]');if(r){var t=document.querySelector('#sl-pid-target textarea');if(t){t.value=r.getAttribute('data-sid');t.dispatchEvent(new Event('input',{bubbles:true}));setTimeout(function(){var b=document.getElementById('sl-row-btn');if(b)b.click();},80);}return;}},true);var fsB=''' + chr(39)
_HEAD_P2 = r'''';window.fsInitTabSlider=function(){var tc=document.querySelector('.tab-container[role=tablist]');if(!tc)return;var sl=tc.querySelector('.fs-tab-slider');if(!sl){sl=document.createElement('div');sl.className='fs-tab-slider';tc.appendChild(sl);}var sel=tc.querySelector('button[role=tab].selected,button[role=tab][aria-selected=true]');if(sel){sl.style.left=sel.offsetLeft+'px';sl.style.width=sel.offsetWidth+'px';}};document.addEventListener('click',function(e){if(e.target.closest('button[role=tab]'))setTimeout(window.fsInitTabSlider,20);});window.addEventListener('resize',window.fsInitTabSlider);setTimeout(window.fsInitTabSlider,300);setTimeout(window.fsInitTabSlider,1000);document.addEventListener('click',function(e){var im=e.target.closest('#qwen-out-img img');if(im&&im.src)window.fsShowFull(im.src);});var fsSt=document.createElement('style');fsSt.textContent='#qwen-out-img img{cursor:zoom-in}';document.head.appendChild(fsSt);var fsCheck=function(){fetch('/',{cache:'no-store'}).then(function(r){return r.text()}).then(function(t){var m=t.match(/fsB=(?:\\u0027|&#39;|&#x27;|&quot;|'|")([0-9]{14})/);if(m&&m[1]!==fsB)location.reload();}).catch(function(){})};fsCheck();setInterval(fsCheck,15000);</script>'''
HEAD = _HEAD_P1 + FS_BUILD + _HEAD_P2
# Чіп моделі в шапці — живе дзеркало дропдауна «Модель дифузки» (єдине джерело
# істини — канвас, шапка тільки показує). Мапа значення → короткий чіп-лейбл
# поповнюється з choices при білді, тож майбутній скан папки моделей підхопиться сам.
_MODEL_CHIP_LABELS = {"uc_int8": "UC int8 (Q6)"}


def _header_html(model_value="uc_int8", comfy="off"):
    """Шапка. comfy — стан бекенду для чіпа-індикатора:
    off (сірий) / ready (зелений, вільний) / busy (бурштин, генерує)."""
    model_lbl = _MODEL_CHIP_LABELS.get(model_value, model_value)
    return '''
<div class="app-head">
  <img class="app-logo" alt="NoFrame Studio" src="%s">
  <div>
    <h1 class="app-title"><span style="color: #eaf0d4;">NoFrame</span> Studio</h1>
    <p class="app-sub">Без цензури. Без лімітів. Без питань.</p>
  </div>
  <div class="app-chips"><span class="chip">%s</span><span class="chip fs-comfy %s"><i class="fs-cdot"></i>ComfyUI</span></div>
</div>''' % (_logo_data_uri(), html.escape(str(model_lbl)), comfy)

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
            f'<div class="fs-qrow {cls}" data-pid="{_esc(pid)}">'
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
    """Повертає HTML черги, стани кнопок і стан бекенду off|ready|busy."""
    try:
        with urllib.request.urlopen(f"{COMFY}/queue", timeout=3) as r:
            q = json.loads(r.read().decode())
    except Exception:
        reset_progress()
        return _queue_unavailable_html(), False, False, "off"

    entries = [_q_entry(e, status) for status, key in (("Генерується", "queue_running"),
                                                        ("У черзі", "queue_pending"))
               for e in q.get(key, [])]
    n_running = sum(1 for status, _, _ in entries if status == "Генерується")
    n_pending = len(entries) - n_running
    pct = progress_pct()
    if not n_running:
        reset_progress()
        pct = None
    state = "busy" if n_running else "ready"
    return _render_queue(entries, pct), bool(n_running), bool(n_pending), state


def ui_queue_html():
    return ui_queue_panel()[0]


def _comfy_state():
    """off | ready | busy — живий чіп ComfyUI в шапці (окремий GET: виклики
    рідкі — .change моделі / поза 3с-тіком черги)."""
    try:
        with urllib.request.urlopen(f"{COMFY}/queue", timeout=3) as r:
            q = json.loads(r.read().decode())
    except Exception:
        return "off"
    return "busy" if q.get("queue_running") else "ready"


def refresh_queue_panel(model_value="uc_int8"):
    markup, has_running, has_pending, state = ui_queue_panel()
    return (markup, gr.update(interactive=has_running),
            gr.update(interactive=has_pending),
            _header_html(model_value, state))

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


def build_ui():
    with gr.Blocks(title="NoFrame Studio — Qwen Edit",
                   fill_width=True) as demo:
        with gr.Column(elem_classes="app-header"):
            header = gr.HTML(_header_html())

        # Глобальна панель черги (П.1): видима на всіх вкладках, одна на все вікно
        queue_html, has_running, has_pending, _comfy0 = ui_queue_panel()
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
            # приховані для кліку по рядку черги: pid у текстбокс → кнопка
            # (проводка нижче, після build_qwen_tab — потрібні її компоненти)
            q_load_target = gr.Textbox(show_label=False, container=False,
                                       elem_classes="fs-q-load-target fs-q-hidden")
            q_load_btn = gr.Button("↺", elem_id="q-load-btn",
                                   elem_classes="fs-q-hidden", size="sm",
                                   variant="secondary")
            dock_tmr = gr.Timer(3)
            # тік переїхав під build_qwen_tab: йому потрібен q["model"] для
            # живого чіпа моделі і header для чіпа-статусу ComfyUI

        with gr.Tabs() as tabs:
            with gr.Tab("Qwen Edit", id="tab-qwen", elem_id="tab-qwen"):
                # дефолт «(без LoRA)»: UC-моделі uncensor-LoRA не потребують,
                # а старий дефолт chatrlabs підставлявся після кожного reload
                q = build_qwen_tab(lora_choices=list_loras(),
                                   run_fn=qwen_run_canvas,
                                   enhance_fn=qwen_enhance_canvas,
                                   submit_fn=qwen_submit_canvas)
                # клік по рядку черги → прогон стає «активним» на вкладці:
                # фото+референси+промпт+налаштування з ctx прогону
                q_load_btn.click(load_queue_item, [q_load_target],
                                 [q[k] for k in _QUEUE_LOAD_KEYS]
                                 + q["pill_slots"] + [q["pill_state"]])

                # живий чіп моделі в шапці: дропдаун «Модель дифузки» — джерело
                # істини, шапка тільки показує вибір (.change ловить і відновлення
                # налаштувань з demo.load — gr.update(value=…) стріляє change)
                for _lbl, _val in q["model"].choices:
                    _MODEL_CHIP_LABELS.setdefault(
                        _val, str(_lbl).split(" — ")[0])

                def _render_header(model_value):
                    return _header_html(model_value, _comfy_state())

                q["model"].change(_render_header, [q["model"]], [header])

                # 3с-тік черги тепер і за статус-чіп ComfyUI в шапці
                # (off сірий / ready зелений / busy бурштин)
                dock_tmr.tick(refresh_queue_panel, [q["model"]],
                              [dock_html, q_stop, q_clear, header])


            with gr.Tab("Бібліотека", id="tab-history", elem_id="tab-history"):
                hist_state = gr.State(_visible_records())
                sel_rec = gr.State(None)
                # режим вибору ДВОХ генерацій для порівняння: None = вимкнений,
                # [] / [rec] = озброєний і стільки-то мініатюр позначено ✓
                cmp_picks = gr.State(None)
                with gr.Row():
                    with gr.Column(scale=6):
                        gal = gr.Gallery(label="Останні генерації (новіші зверху)",
                                         value=_gallery_value(_visible_records()),
                                         columns=10, height=440, interactive=False,
                                         allow_preview=False, object_fit="cover",
                                         elem_classes="fs-gallery")
                        # підказка режиму вибору (заповнюється при озброєнні,
                        # несе data-picks для JS-галочок на мініатюрах)
                        cmp_pick_hint = gr.HTML("", elem_classes="fs-cmp-pick-hint",
                                                show_label=False, container=False)
                        with gr.Row(elem_classes="fs-exitrow"):
                            refresh_btn = gr.Button("Оновити", size="sm",
                                                    elem_classes="fs-btn-sm fs-ico fs-ico-reload")
                            # «Порівняти результати» — друга по порядку (посередині):
                            # клік вмикає режим вибору двох мініатюр (✓), друга ✓
                            # одразу відкриває порівняння (див. _on_select)
                            hist_cmp2 = gr.Button("Порівняти результати", size="sm",
                                                  elem_classes="fs-btn-sm fs-ico fs-ico-cmp")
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

                def _on_select(evt: gr.SelectData, recs, picks):
                    try:
                        rec = recs[evt.index]
                    except Exception:
                        rec = None
                    if rec is None:
                        return (gr.update(), gr.update(), "", None,
                                gr.update(), gr.update(), gr.update(), gr.update())
                    det = (_details_html(rec), gr.update(visible=True),
                           rec.get("prompt") or "", rec)
                    if picks is None:            # режим вимкнений — тільки деталки
                        return det + (gr.update(), gr.update(), gr.update(),
                                      gr.update())
                    key = rec.get("out")
                    cur = [p for p in picks if p.get("out") != key]
                    if len(cur) < len(picks):    # клік по позначеній ✓ — зняти
                        new_picks = cur
                    elif picks:                  # друга ✓ — одразу порівняння
                        base = picks[0]
                        a = _file_url(base.get("out"))
                        b = _file_url(key)
                        if a and b and key and os.path.isfile(key):
                            l1 = f"Seed {base.get('seed')}" if base.get("seed") else "А"
                            l2 = f"Seed {rec.get('seed')}" if rec.get("seed") else "Б"
                            return det + (gr.update(value=cmp_trigger_html(a, b, l1, l2)),
                                          None, "", gr.update(value=_CMP2_LABEL))
                        gr.Warning("Файл однієї з генерацій зник — режим скинуто")
                        new_picks = []
                    else:                        # перша ✓
                        new_picks = [rec]
                    return det + (gr.update(), new_picks,
                                  _pick_hint(new_picks, recs), gr.update())

                gal.select(_on_select, [hist_state, cmp_picks],
                           [details, hist_sel, hist_prompt, sel_rec,
                            cmp_trigger, cmp_picks, cmp_pick_hint, hist_cmp2])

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
                    # слайдери з лога {id: value}; легаси-логи (breast_size)
                    # → пресет-слайдер по збігу сходинок BSIZE_SNIPPETS
                    vis_sl = sliders.visible(sliders.load())
                    sl_log = params.get("sliders")
                    if not isinstance(sl_log, dict):
                        sl_log = {}
                        try:
                            _lb = int(params.get("breast_size") or 0)
                        except (TypeError, ValueError):
                            _lb = 0
                        if _lb:
                            _preset_keys = {sliders._key(k)
                                            for k in sliders.BSIZE_SNIPPETS}
                            for _s in vis_sl:
                                if set((_s.get("steps") or {}).keys()) == _preset_keys:
                                    sl_log = {_s["id"]: _lb}
                                    break
                    # позиційні значення пулу: слот i ↔ visible[i]
                    r_sl_vals = [sl_log.get(s["id"], s["default"])
                                 for s in vis_sl]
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
                            slider_vals=r_sl_vals,
                            submit_only=True)
                    except Exception as e:
                        gr.Warning(f"Не вдалось додати в чергу: {e}")
                        return gr.update()
                    with _PENDING_LOCK:
                        _PENDING.append({"kind": "reroll", "t0": time.time(),
                                         "ctx": ctx})
                        _save_pending()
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
                    rec = rec or {}
                    a = _file_url(rec.get("ref") or rec.get("raw"))
                    b = _file_url(rec.get("out"))
                    if not a or not b or a == b:
                        gr.Warning("Немає пари для порівняння — потрібні фото і результат")
                        return gr.update()
                    return gr.update(value=cmp_trigger_html(a, b))

                hist_cmp.click(_open_cmp, [sel_rec], [cmp_trigger])

                # «Порівняти результати»: клік вмикає режим вибору — під галереєю
                # з'являється підказка, на мініатюрах ✓ (JS за data-picks з
                # підказки), друга ✓ ОДРАЗУ відкриває порівняння результат|результат
                # з підписами-seed'ами (логіка в _on_select). Повторний клік по
                # кнопці скасовує режим.
                _CMP2_LABEL = "Порівняти результати"
                _CMP2_ARMED = "Скасувати вибір"

                def _pick_hint(picks, recs):
                    """Підказка під галереєю: текст стану + data-picks (індекси
                    позначених мініатюр — їх читає HEAD-JS для ✓ на плитках)."""
                    if picks is None:
                        return ""
                    idxs = []
                    for p in picks:
                        for i, r in enumerate(recs):
                            if r.get("out") == p.get("out"):
                                idxs.append(str(i))
                                break
                    txt = ("Вибери ДВІ генерації з мініатюр — порівняння "
                           "відкриється сам; клік по вибраній знімає галочку")
                    if len(picks) == 1:
                        txt = "Вибрано 1 з 2 — клікни ще одну мініатюру"
                    return (f'<div class="fs-hint fs-cmp-pick-on" '
                            f'data-picks="{",".join(idxs)}">{txt}</div>')

                def _cmp2_toggle(picks):
                    if picks is not None:
                        return (gr.update(value=_CMP2_LABEL), None, "")
                    return (gr.update(value=_CMP2_ARMED), [], _pick_hint([], []))

                hist_cmp2.click(_cmp2_toggle, [cmp_picks],
                                [hist_cmp2, cmp_picks, cmp_pick_hint])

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

            with gr.Tab("Студія", id="tab-studio", elem_id="tab-studio"):
                # CRUD пігулок; кожна операція оновлює і пул на вкладці генерації
                build_studio_tab(q, complete_fn=complete_pill)

        # Полінг завершених прогонів (раз на 2с): submit лише кладе
        # прогон у чергу ComfyUI і реєструє його в _PENDING, тут
        # готові результати забираються з /history — надійніше за
        # .then-ланцюжки Gradio 6.31, які мовчки губляться.
        def _poll_tick():
            out_upd = used_upd = rr_upd = st_upd = flag_upd = gr.update()
            run_upd = gr.update()
            still_run = still_rr = 0
            done_list = []
            _pending_modified = False
            with _PENDING_LOCK:
                for p in list(_PENDING):
                    try:
                        r = _qwen_finish(p["ctx"])
                    except Exception as e:
                        print(f"[POLL] помилка прогону: {e}", flush=True)
                        if "зупинено" in str(e).lower():
                            gr.Info(str(e))
                            _poll_tick.st_sticky = "Зупинено"
                        else:
                            gr.Warning(f"Помилка генерації: {e}")
                            _poll_tick.st_sticky = "Помилка"
                        _PENDING.remove(p)
                        _pending_modified = True
                        continue
                    if r is None:
                        if p["kind"] == "run":
                            still_run += 1
                        else:
                            still_rr += 1
                        continue
                    _PENDING.remove(p)
                    _pending_modified = True
                    done_list.append((p, r))
            if _pending_modified:
                _save_pending()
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
            # статус: прогони спорожніли — «Готово · N с». Пишемо КОЖНИЙ
            # idle-тик, але тривалість фіксуємо ОДИН раз (done_secs, перший
            # idle-тик після завершення) — інакше лічильник тікав далі
            # хвилинами («Готово · 345 с»). Текст сталий — це зцілює гонку
            # з 1с таймером статусу: його запізніла відповідь «Генерується…
            # N с» може прилетіти ПІЗНІШЕ за «Готово» і тоді застигала б
            # назавжди (flag вже False → 1с таймер мовчить); наступний
            # idle-тик перепише «Готово» назад. flag тут НЕ чіпаємо:
            # запізнілий idle-тик не має права гасити новий запуск
            # (status_start).
            if not still_run and not still_rr:
                if getattr(_poll_tick, "st_sticky", None):
                    # липкий текст після зупинки/помилки — інакше статус
                    # застигав би на «Генерується… N с» до наступного прогону
                    st_upd = _poll_tick.st_sticky
                elif _poll_tick.last["path"]:
                    if _poll_tick.done_secs is None:
                        _poll_tick.done_secs = max(
                            0, time.time() - float(_poll_tick.prev_t0 or 0))
                    st_upd = f"Готово · {_poll_tick.done_secs:.0f} с"
                if _poll_tick.prev:
                    flag_upd = False
                    _poll_tick.prev = False
            if still_run or still_rr:
                _poll_tick.prev = True
                _poll_tick.done_secs = None
                _poll_tick.st_sticky = None
                _poll_tick.prev_t0 = min(
                    (p["t0"] for p in _PENDING),
                    default=_poll_tick.prev_t0)
            return (out_upd, used_upd, run_upd, rr_upd, st_upd, flag_upd)

        _poll_tick.prev = False
        _poll_tick.prev_t0 = 0.0
        _poll_tick.done_secs = None
        _poll_tick.st_sticky = None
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
            ("q_pills", q["pill_state"], "change"),
            ("q_denoise", q["denoise"], "release"), ("q_steps", q["steps"], "release"),
            ("q_res", q["res"], "change"),
            ("q_mask_feather", q["mask_feather"], "release"),
            ("q_upscale_method", q["upscale_method"], "change"),
            ("q_ups", q["ups"], "change"),
            ("q_auto", q["auto"], "change"), ("q_keep", q["keep"], "change"),
            *[("q_sl%d" % i, sl, "release") for i, sl in enumerate(q["sl_pool"])],
        ]
        _tracked_comps = [c for _, c, _ in TRACK] + q["pill_slots"]

        def _save_settings(*vals):
            data = {"_version": 2}
            for (key, _, _), v in zip(TRACK, vals):
                try:
                    json.dumps(v)
                except (TypeError, ValueError):
                    continue
                data[key] = v
            payload = json.dumps(data)
            # файлова копія: переживає очистку BrowserState і працює між
            # перезапусками навіть якщо localStorage недоступний
            try:
                tmp = SETTINGS_FILE + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(payload)
                os.replace(tmp, SETTINGS_FILE)
            except OSError as e:
                print("settings save error:", e, flush=True)
            return payload

        for _key, _comp, _ev in TRACK:
            getattr(_comp, _ev)(_save_settings, inputs=_tracked_comps,
                                outputs=[settings_bs])

        def _load_settings(blob):
            # файлова копія пріоритетна: BrowserState могло бути очищено,
            # а файл переживає перезапуски; помилки читання → BrowserState
            data = None
            try:
                with open(SETTINGS_FILE, encoding="utf-8-sig") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                data = None
            if not isinstance(data, dict):
                data = json.loads(blob or "{}")
            # Невідома роздільність у збереженні → безпечний дефолт «авто».
            # Список — канон RESOLUTION_PRESETS (раніше тут був вужчий
            # хардкод без 1280/1536: легітимний пресет мовчки скидався).
            if data.get("q_res") not in _RESOLUTION_PRESETS:
                data["q_res"] = "авто"
            # q_bsize — легаси-ключ хардкодного «Розміру грудей» (тепер
            # пресет у sliders.json, значення тримають q_sl*): чиститься
            data.pop("q_bsize", None)
            # значення слайдерів з валідацією: відновлюємо тільки слоти
            # видимих слайдерів і тільки числа з їхньої шкали/дефолту
            vis_sl = sliders.visible(sliders.load())
            for i in range(sliders.SLIDER_POOL_SIZE):
                key = "q_sl%d" % i
                v = data.get(key)
                if i >= len(vis_sl):
                    data.pop(key, None)
                    continue
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    data.pop(key, None)
                    continue
                ok = any(abs(fv - x) < 1e-9 for x in sliders.scale_vals(vis_sl[i]))
                if not ok and abs(fv - float(vis_sl[i]["default"])) > 1e-9:
                    data.pop(key, None)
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
            # id видалених/переіменованих пігулок у збереженні — пропустити
            saved_pills = data.get("q_pills")
            if not isinstance(saved_pills, list):
                saved_pills = []
            saved_pills = [pid for pid in saved_pills if isinstance(pid, str)
                           and any(p["id"] == pid for p in pills.visible(pills.load()))]
            data["q_pills"] = saved_pills  # валідоване — TRACK-цикл відновить state
            lora_ok = set(list_loras())
            upd = []
            for key, _comp, _ev in TRACK:
                v = data.get(key)
                if v is None or (key in ("lora", "q_lora") and v not in lora_ok):
                    upd.append(gr.update())     # немає/некоректне — лишається дефолт
                else:
                    upd.append(gr.update(value=v))
            # відновлення активних пігулок: 32 слоти (чекбокси), сам pill_state
            # відновлює TRACK-пара q_pills вище; слотові .change → _pill_sync
            # перепишуть state тим самим значенням (без циклу: state→слоти не зʼєднані)
            vis = pills.visible(pills.load())
            upd += [gr.update(value=bool(i < len(vis) and vis[i]["id"] in saved_pills))
                    for i in range(pills.POOL_SIZE)]
            # синхронізуємо видимість слайдера сили з відновленою LoRA
            # (.change при старті не стріляє — виставляємо видимість вручну)
            restored_lora = data.get("q_lora")
            if restored_lora in lora_ok:
                for i, (key, _comp, _ev) in enumerate(TRACK):
                    if key == "q_lora_s":
                        upd[i] = gr.update(visible=not str(restored_lora).startswith("("))
            return upd

        demo.load(_load_settings, [settings_bs], _tracked_comps)
        # синхронізація pill_state на завантаженні сторінки: якщо чекбокси
        # чіпів відновились з персисту, а gr.State скинувся після рестарту
        # сервера — без цього чіп виглядає активним, а в генерацію не падає
        demo.load(q["pill_sync"], q["pill_slots"], q["pill_state"])

    return demo


if __name__ == "__main__":
    # ── Гард власності: трей = єдиний легітимний власник стеку. Прямий
    # запуск UI з консолі без трея = сирота в фоні, яку ніхто не контролює
    # («нема трея — нема проги»). Якщо трей живий — UI САМОПРИВʼЯЗУЄТЬСЯ до
    # іменованого job трею (помере разом з ним). Escape-хатч для розробника:
    # FS_ALLOW_NO_TRAY=1 дозволяє сироту, але самопривʼязка все одно
    # намагається, якщо job існує.
    if sys.platform == "win32":
        import ctypes as _ct
        _k32 = _ct.WinDLL("kernel32", use_last_error=True)
        _k32.OpenMutexW.restype = _ct.c_void_p
        _k32.OpenMutexW.argtypes = (_ct.c_uint32, _ct.c_int, _ct.c_wchar_p)
        _k32.OpenJobObjectW.restype = _ct.c_void_p
        _k32.OpenJobObjectW.argtypes = (_ct.c_uint32, _ct.c_int, _ct.c_wchar_p)
        _k32.AssignProcessToJobObject.restype = _ct.c_int
        _k32.AssignProcessToJobObject.argtypes = (_ct.c_void_p, _ct.c_void_p)
        _k32.GetCurrentProcess.restype = _ct.c_void_p
        _mutex = _k32.OpenMutexW(0x00100000, False, "FilthyStudiosTrayMutex")
        if not _mutex and os.environ.get("FS_ALLOW_NO_TRAY") != "1":
            print("[FS] Трей не запущений — UI не стартує. Запусти трей: "
                  "ярлик filthy_studios.vbs або start_studio.bat "
                  "(для тестів: FS_ALLOW_NO_TRAY=1).", flush=True)
            sys.exit(1)
        _hjob = _k32.OpenJobObjectW(0x0008, False, "FilthyStudiosJob")  # JOB_OBJECT_ASSIGN_PROCESS
        if _hjob:
            _k32.AssignProcessToJobObject(_hjob, _k32.GetCurrentProcess())
            _k32.CloseHandle(_hjob)
        if _mutex:
            _k32.CloseHandle(_mutex)
    cleanup_old_files()
    _migrate_history_files()
    _recover_orphans()   # відновити прогони що були в черзі під час рестарту
    build_ui().launch(server_name="127.0.0.1", server_port=7860, inbrowser=os.environ.get("FS_STARTUP_BROWSER") != "1",
                      css=CSS, head=HEAD,
                      allowed_paths=[COMFY_OUT, HISTORY_DIR],
                      favicon_path=os.path.join(STATIC_DIR, "favicon.png"))
