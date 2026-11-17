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
                      enhance_prompt, apply_look_snippets, BSIZE_UC)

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
                  keep_style=False, auth_look=False, natural_skin=False,
                  film_look=False, preserve_face=False, body_continuity=False,
                  size_tone=False, prominent_nipples=False, final_prompt="",
                  mask_path=None, max_side=1024, upscale=False,
                  mask_feather_pct=4.0, upscale_method="lanczos", model="uc_int8",
                  breast_size=0, wet=False, soaked=False, oiled=False,
                  apoc=False, veins=False, submit_only=False, resume=None):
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
    elif enhance:
        prompt = (enhance_prompt(prompt, image_paths, keep_style=keep_style,
                                 mask_path=mask_path)
                  if image_paths else prompt)
    bsize = max(-2, min(2, int(breast_size or 0)))
    prompt = apply_look_snippets(prompt, auth=auth_look, skin=natural_skin,
                                 film=film_look, face=preserve_face,
                                 body=body_continuity, stone=size_tone,
                                 nipple=prominent_nipples, bsize=bsize,
                                 wet=wet, soaked=soaked, oiled=oiled,
                                 apoc=apoc, veins=veins)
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
                             negative_prompt=(BSIZE_UC if bsize else ""))
    res = api(f"{COMFY}/prompt", {"prompt": wf}, timeout=60)
    ctx = {"prompt_id": res["prompt_id"], "prompt": prompt, "prompt_raw": prompt_raw,
           "seed": seed, "crop_ctx": crop_ctx, "up_size": up_size,
           "original_ref_path": original_ref_path,
           "orig_mask_path": orig_mask_path, "orig_ref_files": orig_ref_files,
           "log": {"steps": steps, "seed": seed, "denoise": denoise, "lora": lora,
                   "lora_strength": lora_strength, "enhance": enhance,
                   "keep_style": keep_style, "auth_look": auth_look,
                   "natural_skin": natural_skin, "film_look": film_look,
                   "preserve_face": preserve_face,
                   "body_continuity": body_continuity,
                   "size_tone": size_tone,
                   "prominent_nipples": prominent_nipples,
                   "breast_size": bsize,
                   "wet": bool(wet), "soaked": bool(soaked),
                   "oiled": bool(oiled), "apoc": bool(apoc),
                   "veins": bool(veins),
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
        path = _apply_crop_stitch(path, crop_ctx)
    return _log_and_return("qwen", ctx["prompt"], ctx["log"], ctx["original_ref_path"], path, str(ctx["seed"]), ctx["prompt_raw"], raw_download, mask_path=ctx["orig_mask_path"], ref_files=ctx["orig_ref_files"])


def qwen_submit_canvas(editor_value, prompt, final_prompt, auto_enhance,
                       keep_style, auth_look, natural_skin, film_look,
                       preserve_face, body_continuity, size_tone,
                       prominent_nipples, lora, lora_strength, denoise, steps, seed,
                       max_side="1024", upscale=False, ref2=None, ref3=None,
                       resolution_scale=100, mask_feather_pct=4.0,
                       upscale_method="lanczos", model="uc_int8",
                       breast_size=0, wet=False, soaked=False, oiled=False,
                       apoc=False, veins=False):
    """Швидкий хендлер «Запустити Qwen»: підготовка канваса + POST у чергу
    ComfyUI. Прогон реєструється в _PENDING — його результат забирає
    таймер-полінг (_poll_tick у build_ui). Наступний клік зі зміненими
    параметрами додає ще один прогон у чергу."""
    paths, maskp, kw = _canvas_run_args(editor_value, seed, steps, max_side,
                                        ref2, ref3)
    _res, ctx = qwen_generate(paths, prompt, final_prompt=final_prompt or "",
                              enhance=bool(auto_enhance),
                              keep_style=bool(keep_style),
                              auth_look=bool(auth_look),
                              natural_skin=bool(natural_skin),
                              film_look=bool(film_look),
                              preserve_face=bool(preserve_face),
                              body_continuity=bool(body_continuity),
                              size_tone=bool(size_tone),
                              prominent_nipples=bool(prominent_nipples),
                              breast_size=int(breast_size or 0),
                              wet=bool(wet), soaked=bool(soaked), oiled=bool(oiled),
                              apoc=bool(apoc), veins=bool(veins),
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

# порядок виходів load_queue_item = порядок компонентів у build_ui
_QUEUE_LOAD_KEYS = ("editor", "prompt", "final", "auto", "keep", "auth", "skin",
                    "film", "face", "body", "stone", "nipple", "lora", "lora_s",
                    "denoise", "steps", "seed", "res", "ups", "ref2", "ref3",
                    "scale", "mask_feather", "upscale_method", "model", "bsize",
                    "wet", "soaked", "oiled", "apoc", "veins")
_RESOLUTION_PRESETS = ("авто", "640", "768", "896", "1024")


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

    return [
        editor_v,
        gr.update(value=ctx.get("prompt_raw") or ctx.get("prompt") or ""),
        gr.update(value=ctx.get("prompt") or ""),
        gr.update(value=bool(log.get("enhance", True))),
        gr.update(value=bool(log.get("keep_style"))),
        gr.update(value=bool(log.get("auth_look"))),
        gr.update(value=bool(log.get("natural_skin"))),
        gr.update(value=bool(log.get("film_look"))),
        gr.update(value=bool(log.get("preserve_face"))),
        gr.update(value=bool(log.get("body_continuity"))),
        gr.update(value=bool(log.get("size_tone"))),
        gr.update(value=bool(log.get("prominent_nipples"))),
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
        gr.update(value=int(log.get("breast_size") or 0)),
        gr.update(value=bool(log.get("wet"))),
        gr.update(value=bool(log.get("soaked"))),
        gr.update(value=bool(log.get("oiled"))),
        gr.update(value=bool(log.get("apoc"))),
        gr.update(value=bool(log.get("veins"))),
    ]



def qwen_run_canvas(editor_value, prompt, final_prompt, auto_enhance,
                    keep_style, auth_look, natural_skin, film_look,
                    preserve_face, body_continuity, size_tone,
                    prominent_nipples, lora, lora_strength, denoise, steps, seed,
                    max_side="1024", upscale=False, ref2=None, ref3=None,
                    resolution_scale=100, mask_feather_pct=4.0,
                    upscale_method="lanczos", model="uc_int8",
                    breast_size=0, wet=False, soaked=False, oiled=False,
                    apoc=False, veins=False):
    """Обробник «Запустити Qwen» одним викликом (демо-режим / сумісність):
    editor_value — JSON-рядок {image, mask, w, h} з компонента.
    ref2/ref3 — шляхи до референсів (одяг / персонаж / стиль) або None:
    перше фото = латент-база (композиція), решта — conditioning."""
    paths, maskp, kw = _canvas_run_args(editor_value, seed, steps, max_side,
                                        ref2, ref3)
    return qwen_generate(paths, prompt, final_prompt=final_prompt or "",
                         enhance=bool(auto_enhance),
                         keep_style=bool(keep_style),
                         auth_look=bool(auth_look),
                         natural_skin=bool(natural_skin),
                         film_look=bool(film_look),
                         preserve_face=bool(preserve_face),
                         body_continuity=bool(body_continuity),
                         size_tone=bool(size_tone),
                         prominent_nipples=bool(prominent_nipples),
                         breast_size=int(breast_size or 0),
                         wet=bool(wet), soaked=bool(soaked), oiled=bool(oiled),
                         apoc=bool(apoc), veins=bool(veins),
                         lora=lora,
                         lora_strength=float(lora_strength or 1.0),
                         denoise=float(denoise or 1.0), mask_path=maskp,
                         upscale=bool(upscale),
                         mask_feather_pct=float(mask_feather_pct or 4.0),
                         upscale_method=upscale_method, model=model, **kw)


def qwen_enhance_canvas(editor_value, prompt, keep_style=False, auth_look=False,
                        natural_skin=False, film_look=False, preserve_face=False,
                        body_continuity=False, size_tone=False,
                        prominent_nipples=False, ref2=None, ref3=None,
                        breast_size=0, wet=False, soaked=False, oiled=False,
                        apoc=False, veins=False):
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
    text = enhance_prompt(prompt, ([photo] if photo else []) + refs,
                          keep_style=bool(keep_style), mask_path=maskp)
    return apply_look_snippets(text, auth=bool(auth_look),
                               skin=bool(natural_skin), film=bool(film_look),
                               face=bool(preserve_face),
                               body=bool(body_continuity),
                               stone=bool(size_tone),
                               nipple=bool(prominent_nipples),
                               bsize=int(breast_size or 0), wet=bool(wet),
                               soaked=bool(soaked), oiled=bool(oiled),
                               apoc=bool(apoc), veins=bool(veins))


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
# FS_BUILD; той самий скрипт порівнює свою мітку з / (no-store) і показує банер.
FS_BUILD = time.strftime("%Y%m%d%H%M%S")

# Шрифти підключаються через head (Gradio 6: head/css живуть у launch())
# + глобальний JS: Ctrl+Enter = запуск (П.4), дії рядків черги-дока (П.1),
# авто-згортання дока на вузьких екранах.
_HEAD_P1 = r'''<link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@500;700&family=Inter:wght@400;500;600&display=swap" rel="stylesheet"><script>document.addEventListener('keydown',function(e){if((e.ctrlKey||e.metaKey)&&e.key==='Enter'){var ae=document.activeElement;if(ae&&/TEXTAREA|INPUT/.test(ae.tagName)){var panes=document.querySelectorAll('[role=tabpanel]');var panel=null;for(var i=0;i<panes.length;i++){if(panes[i].offsetParent!==null){panel=panes[i];break;}}var scope=panel||document;var btns=scope.querySelectorAll('.fs-btn-run');for(var j=0;j<btns.length;j++){if(btns[j].offsetParent!==null){e.preventDefault();btns[j].click();break;}}}}});window.fsQueueAnim=function(d,collapse){if(d.dataset.fsQAnim)return;d.dataset.fsQAnim='1';window.fsDockTouched=1;var r0=d.getBoundingClientRect(),c0=getComputedStyle(d);var a={width:r0.width+'px',height:r0.height+'px',paddingLeft:c0.paddingLeft,paddingRight:c0.paddingRight};d.style.transition='none';if(collapse)d.classList.add('fs-collapsed');else d.classList.remove('fs-collapsed');var r1=d.getBoundingClientRect(),c1=getComputedStyle(d);var b={width:r1.width+'px',height:r1.height+'px',paddingLeft:c1.paddingLeft,paddingRight:c1.paddingRight};var cw=r1.width-parseFloat(c1.paddingLeft)-parseFloat(c1.paddingRight);d.style.setProperty('min-width','0px','important');var anim=d.animate?d.animate([a,b],{duration:220,easing:'cubic-bezier(.4,0,.2,1)'}):null;var fade=collapse?[d.querySelector('.fs-qmini')]:[].slice.call(d.querySelectorAll('.fs-qhead,.fs-qbody,.fs-qctl'));for(var k=0;k<fade.length;k++){if(!fade[k])continue;if(!collapse)fade[k].style.minWidth=cw+'px';if(fade[k].animate)fade[k].animate([{opacity:0},{opacity:1}],{duration:180,easing:'ease'});}var done=0;var fin=function(){if(done)return;done=1;if(anim){try{anim.cancel();}catch(e){}}d.style.removeProperty('min-width');d.style.transition='';for(var k=0;k<fade.length;k++){if(fade[k])fade[k].style.minWidth='';}delete d.dataset.fsQAnim;};if(anim)anim.onfinish=fin;setTimeout(fin,320);};document.addEventListener('click',function(e){var d=e.target.closest('.fs-qdel');if(d){e.preventDefault();var ta=document.querySelector('.fs-q-target textarea');if(ta){ta.value=d.getAttribute('data-pid')||'';ta.dispatchEvent(new Event('input',{bubbles:true}));setTimeout(function(){var b=document.getElementById('q-del-btn');if(b)b.click();},80);}return;}var cd=e.target.closest('.fs-queue-dock.fs-collapsed');if(cd&&!e.target.closest('.fs-qctl')){window.fsQueueAnim(cd,false);return;}var lt=e.target.closest('.fs-look-toggle');if(lt){var g=lt.closest('.fs-checks');if(g){if(g.getAttribute('data-fs-anim'))return;g.setAttribute('data-fs-anim','1');setTimeout(function(){g.removeAttribute('data-fs-anim');},300);if(g.classList.contains('fs-look-open')){var ex=g.querySelectorAll('.fs-look-extra');var k=0;var h0=g.getBoundingClientRect().height;g.style.setProperty('overflow','hidden','important');for(k=0;k<ex.length;k++)ex[k].style.setProperty('display','none','important');var hc=g.getBoundingClientRect().height;for(k=0;k<ex.length;k++)ex[k].style.removeProperty('display');for(k=0;k<ex.length;k++){ex[k].style.setProperty('display','inline-flex','important');ex[k].style.setProperty('animation','none','important');}g.classList.remove('fs-look-open');g.classList.add('fs-tip-off');window.fsAnimBusy=1;var anms=[];if(g.animate){anms.push(g.animate([{height:h0+'px'},{height:hc+'px'}],{duration:220,easing:'cubic-bezier(.4,0,.2,1)',fill:'forwards'}));for(k=0;k<ex.length;k++){if(ex[k].animate)anms.push(ex[k].animate([{opacity:1},{opacity:0}],{duration:180,easing:'ease',fill:'forwards'}));}}var fdone=0;var fin=function(){if(fdone)return;fdone=1;window.fsAnimBusy=0;g.classList.remove('fs-tip-off');for(k=0;k<ex.length;k++){ex[k].style.removeProperty('display');ex[k].style.removeProperty('animation');}g.style.overflow='';for(var i=0;i<anms.length;i++){try{anms[i].cancel();}catch(e){}}};if(anms.length)anms[0].onfinish=fin;setTimeout(fin,400);lt.textContent='Додатки до промпта ▾';;}else{var hcur=g.getBoundingClientRect().height;window.fsAnimBusy=1;window.fsAnimOpen(g);g.style.setProperty('overflow','hidden','important');g.style.height=hcur+'px';g.classList.add('fs-look-open');g.classList.add('fs-tip-off');g.style.height='auto';var hf=g.getBoundingClientRect().height;g.style.height=hcur+'px';void g.offsetHeight;g.style.transition='height .22s cubic-bezier(.4,0,.2,1)';g.style.height=hf+'px';setTimeout(function(){g.style.transition='';g.style.height='';g.style.overflow='';window.fsAnimBusy=0;g.classList.remove('fs-tip-off');window.fsChipTips();window.fsTicks();},230);lt.textContent='Сховати додатки ▴';}}}var st=e.target.closest('.fs-slider-toggle');if(st){var sg=st.closest('.fs-slider-group');if(sg){var so=sg.querySelector('.fs-slider-options');if(so){if(sg.getAttribute('data-fs-anim'))return;sg.setAttribute('data-fs-anim','1');setTimeout(function(){sg.removeAttribute('data-fs-anim');},300);var fsg=window.fsGap(so);if(sg.classList.contains('fs-sliders-open')){var h0=so.getBoundingClientRect().height;window.fsAnimBusy=1;so.style.setProperty('overflow','hidden','important');var anms=[];if(so.animate){anms.push(so.animate([{height:h0+'px',marginTop:'0px'},{height:'0px',marginTop:(-fsg)+'px'}],{duration:220,easing:'cubic-bezier(.4,0,.2,1)',fill:'forwards'}));anms.push(so.animate([{opacity:1},{opacity:0}],{duration:180,easing:'ease',fill:'forwards'}));var sdone=0;var sfin=function(){if(sdone)return;sdone=1;window.fsAnimBusy=0;sg.classList.remove('fs-sliders-open');st.textContent='Параметри повзунків ▾';so.style.overflow='';so.style.height='';so.style.marginTop='';so.style.opacity='';window.fsTicks();for(var i=0;i<anms.length;i++){try{anms[i].cancel();}catch(e){}}};anms[0].onfinish=sfin;setTimeout(sfin,400);}else{sg.classList.remove('fs-sliders-open');so.style.overflow='';}}else{window.fsAnimBusy=1;window.fsAnimOpen(sg);sg.classList.add('fs-sliders-open');st.textContent='Сховати повзунки ▴';so.style.setProperty('overflow','hidden','important');so.style.height='0px';so.style.marginTop=(-fsg)+'px';void so.offsetHeight;so.style.transition='height .22s cubic-bezier(.4,0,.2,1),margin-top .22s cubic-bezier(.4,0,.2,1)';so.style.height=so.scrollHeight+'px';so.style.marginTop='0px';setTimeout(function(){so.style.transition='';so.style.height='';so.style.marginTop='';so.style.overflow='';window.fsAnimBusy=0;window.fsTicks();},240);}}}}var t=e.target.closest('.fs-qtoggle');if(t){var root=t.closest('.fs-queue-dock');if(root)window.fsQueueAnim(root,!root.classList.contains('fs-collapsed'));}var qr=e.target.closest('.fs-qrow[data-pid]');if(qr){var ta=document.querySelector('.fs-q-load-target textarea');if(ta){ta.value=qr.getAttribute('data-pid');ta.dispatchEvent(new Event('input',{bubbles:true}));var lb=document.getElementById('q-load-btn');if(lb)setTimeout(function(){lb.click();},80);}return;}});function fsCollapseDock(){if(window.fsDockTouched)return;if(window.innerWidth<1360){document.querySelectorAll('.fs-queue-dock').forEach(function(d){d.classList.add('fs-collapsed');});}}window.addEventListener('DOMContentLoaded',fsCollapseDock);setTimeout(fsCollapseDock,3000);setTimeout(fsCollapseDock,8000);window.fsShowFull=function(src){var ov=document.createElement('div');ov.style.cssText='position:fixed;inset:0;background:rgba(0,0,0,.86);z-index:99999;display:flex;align-items:center;justify-content:center;cursor:zoom-out';var im=document.createElement('img');im.src=src;im.style.cssText='max-width:96vw;max-height:96vh;object-fit:contain';ov.appendChild(im);var close=function(){document.removeEventListener('keydown',esc);ov.remove();};var esc=function(e){if(e.key==='Escape')close();};document.addEventListener('keydown',esc);ov.addEventListener('click',close);document.body.appendChild(ov);};new MutationObserver(function(){if(window.fsAnimBusy)return;var t=document.querySelector('.fs-cmp-go:not(.fs-done)');if(t){t.classList.add('fs-done');fsShowCompare(t.getAttribute('data-before'),t.getAttribute('data-after'));}var rbs=document.querySelectorAll('.fs-reroll-btn,.fs-btn-run');for(var k=0;k<rbs.length;k++){var rb=rbs[k];var busy=rb.textContent.indexOf('Генерація йде')!==-1;if(busy!==rb.classList.contains('fs-reroll-busy'))rb.classList.toggle('fs-reroll-busy',busy);}fsChipTips();fsTicks();}).observe(document.body,{childList:true,subtree:true,characterData:true});window.fsChipSync=function(){var ls=document.querySelectorAll('.fs-checks label.checkbox-container');for(var k=0;k<ls.length;k++){var ci=ls[k].querySelector('input');if(ci)ls[k].classList.toggle('fs-chip-on',!!ci.checked);}};window.fsChipTips=function(){var tips={'Автопокращення промпта':'Швидка 4B-модель (~30 сек) розгортає короткий запит у детальний промпт','Стиль фото':'Зберігати світло, кольори і плівковий вигляд оригінального фото','Апскейл до розміру фото':'Збільшити готовий результат до розміру оригінального фото','Аутентичний вигляд':'Як знято на телефон: природне світло, автентичність, без ретуші','Натуральна шкіра':'Текстура шкіри з порами і дрібними недосконалостями, без пластику','Плівка 35мм':'Kodak Portra, легке зерно, аналогова естетика','Зберегти обличчя':'Жорстка фіксація ідентичності та рис обличчя','Консистентність тіла':'Бруд, піт і волога продовжуються на нововідкритій шкірі','Точний розмір грудей':'Без зменшення; тон нової шкіри збігається з оригіналом','Виразні соски':'Детальні, природного розміру, анатомічно правильне розташування','Волога шкіра':'Зволожена шкіра: м’який природний блиск, здоровий вигляд','Мокра шкіра':'Як після дощу чи купання: краплі води на шкірі, що стікають','Змазана маслом':'Глянцевий шар масла на тілі, блискучі відблиски','Пост-апокаліпсис':'Пил, бруд і подряпини на шкірі й одязі, вишерпаний вигляд','Жилки під шкірою':'Ледь помітні вени на передпліччях, кистях і декольте — проти воскової однорідності'};var ls=document.querySelectorAll('.fs-checks label.checkbox-container');for(var k=0;k<ls.length;k++){var t=ls[k].textContent.trim();var tip=tips[t];if(tip&&ls[k].getAttribute('data-tip')!==tip)ls[k].setAttribute('data-tip',tip);var card=ls[k].closest('.fs-card');if(card){var lr=ls[k].getBoundingClientRect(),cr=card.getBoundingClientRect();ls[k].classList.toggle('fs-tip-r',!!tip&&(lr.left-cr.left)+240>cr.width);}}};window.addEventListener('resize',function(){fsChipTips();fsTicks();});window.fsTicks=function(){var ins=document.querySelectorAll('input[type=range]');for(var k=0;k<ins.length;k++){var inp=ins[k];if(inp.closest('.mc'))continue;var mn=parseFloat(inp.min||inp.getAttribute('aria-valuemin')),mx=parseFloat(inp.max||inp.getAttribute('aria-valuemax')),st=parseFloat(inp.step)||1;if(!isFinite(mn)||!isFinite(mx))continue;var n=Math.round((mx-mn)/st);if(n<1)continue;var ts=st;var tot=n+1;if(tot>16){ts=st*Math.ceil(tot/12);tot=Math.round((mx-mn)/ts)+1;}var cont=inp.closest('.fs-bsize')||inp.closest('.slider_input_container')||inp.parentElement;if(!cont)continue;var rect=inp.getBoundingClientRect(),cr=cont.getBoundingClientRect();if(!rect.width)continue;var left=rect.left-cr.left,width=rect.width,top=rect.top-cr.top+rect.height/2+3;var box=cont.querySelector('.fs-ticks');if(box){box.style.left=left+'px';box.style.top=top+'px';box.style.width=width+'px';var span=Math.max(0,width-14);for(var j=0;j<box.children.length;j++){var p=box.children.length>1?j/(box.children.length-1):0;box.children[j].style.left=(span*p+6.5)+'px';}continue;}box=document.createElement('div');box.className='fs-ticks';box.style.left=left+'px';box.style.top=top+'px';box.style.width=width+'px';for(var i=0;i<tot;i++)(function(i){var d=document.createElement('div');d.className='fs-tick';var p=tot>1?i/(tot-1):0;d.style.left=(Math.max(0,width-14)*p+6.5)+'px';d.addEventListener('click',function(e){e.stopPropagation();inp.value=mn+i*ts;inp.dispatchEvent(new Event('input',{bubbles:true}));inp.dispatchEvent(new Event('change',{bubbles:true}));});box.appendChild(d);})(i);cont.appendChild(box);}};window.fsAnimOpen=function(el){el.classList.add('fs-anim-open');clearTimeout(el._fsAO);el._fsAO=setTimeout(function(){el.classList.remove('fs-anim-open');},400);};window.fsGap=function(el){var p=el.parentElement;while(p&&getComputedStyle(p).display==='contents')p=p.parentElement;if(!p)return 0;var cs=getComputedStyle(p);if(cs.display.indexOf('flex')===-1&&cs.display.indexOf('grid')===-1)return 0;return parseFloat(cs.rowGap)||0;};window.fsScrollBy=function(px){var y0=window.scrollY;try{window.scrollBy({top:px,behavior:'smooth'});}catch(e){}setTimeout(function(){if(Math.abs(window.scrollY-y0)<2)window.scrollTo(0,y0+px);},180);};document.addEventListener('click',function(e){var b=e.target.closest('#tab-qwen button.label-wrap');if(b){var acc=b.closest('.gr-accordion');if(!acc)return;var c=acc.querySelector('[data-testid=accordion-content]');if(!c)return;if(b.dataset.fsAnim){return;}if(c.style.display!=='none'){e.stopPropagation();e.preventDefault();b.dataset.fsAnim='1';c.style.overflow='hidden';c.style.height=c.scrollHeight+'px';b.style.marginBottom='0px';void c.offsetHeight;c.style.transition='height .22s cubic-bezier(.4,0,.2,1),opacity .2s ease,transform .22s ease';c.style.height='0px';c.style.opacity='0';c.style.transform='translateY(-6px)';setTimeout(function(){c.style.transition='';c.style.height='';c.style.overflow='';c.style.opacity='';c.style.transform='';if(c.style.display!=='none')b.click();setTimeout(function(){delete b.dataset.fsAnim;b.style.marginBottom='';},60);},230);return;}e.stopPropagation();e.preventDefault();b.dataset.fsAnim='1';window.fsAnimOpen(acc);b.click();c.style.overflow='hidden';c.style.height='0px';c.style.transition='height .22s cubic-bezier(.4,0,.2,1)';var n=0;requestAnimationFrame(function retry(){if(c.scrollHeight<2&&n++<60){requestAnimationFrame(retry);return;}c.style.height=c.scrollHeight+'px';setTimeout(function(){c.style.transition='';c.style.height='';c.style.overflow='';fsTicks();var r=c.getBoundingClientRect();var over=r.bottom-window.innerHeight;if(over>0){var hb=b.getBoundingClientRect();var byHeader=hb.top-16;if(byHeader<0)byHeader=0;fsScrollBy(Math.min(over+16,byHeader));}delete b.dataset.fsAnim;},230);});return;}var lt=e.target.closest('.fs-look-toggle');if(lt){setTimeout(function(){var g=lt.closest('.fs-checks');if(!g||!g.classList.contains('fs-look-open'))return;var ex=g.querySelectorAll('.fs-look-extra');var last=ex[ex.length-1];if(!last)return;var r=last.getBoundingClientRect();var over=r.bottom-window.innerHeight;if(over>0)fsScrollBy(over+12);},260);return;}var d=e.target.closest('details.fs-help');if(d){var sm=e.target.closest('summary');if(!sm||sm.parentNode!==d)return;e.preventDefault();if(d.dataset.fsAnim)return;d.dataset.fsAnim='1';var hb=d.querySelector('.fs-help-body');var wasOpen=d.open;var h0=d.getBoundingClientRect().height;var h1;if(wasOpen){d.open=false;h1=d.getBoundingClientRect().height;d.open=true;}else{d.open=true;h1=d.getBoundingClientRect().height;}d.style.setProperty('overflow','hidden','important');var an=[];if(d.animate){an.push(d.animate([{height:h0+'px'},{height:h1+'px'}],{duration:220,easing:'cubic-bezier(.4,0,.2,1)',fill:'forwards'}));if(wasOpen&&hb&&hb.animate)an.push(hb.animate([{opacity:1},{opacity:0}],{duration:180,easing:'ease',fill:'forwards'}));}if(!wasOpen)window.fsAnimOpen(d);var hdone=0;var hfin=function(){if(hdone)return;hdone=1;if(wasOpen)d.open=false;for(var i=0;i<an.length;i++){try{an[i].cancel();}catch(x){}}d.style.removeProperty('overflow');delete d.dataset.fsAnim;};if(an.length)an[0].onfinish=hfin;setTimeout(hfin,320);if(!wasOpen)setTimeout(function(){if(!d.open||!hb)return;var r=hb.getBoundingClientRect();var over=r.bottom-window.innerHeight;if(over>0)fsScrollBy(over+12);},250);return;}},true);document.addEventListener('change',function(){fsChipSync();},true);document.addEventListener('DOMContentLoaded',function(){fsChipSync();fsChipTips();fsTicks();});window.setInterval(function(){fsChipSync();},1500);fsChipSync();fsChipTips();fsTicks();window.fsShowCompare=function(before,after){var ov=document.createElement('div');ov.style.cssText='position:fixed;inset:0;background:rgba(0,0,0,.9);z-index:100000;display:flex;align-items:center;justify-content:center;cursor:ew-resize';var wrap=document.createElement('div');wrap.style.cssText='position:relative;max-width:96vw;max-height:96vh;touch-action:none';var afterImg=new Image();afterImg.src=after;afterImg.style.cssText='max-width:96vw;max-height:96vh;object-fit:contain;display:block;pointer-events:none';var beforeImg=new Image();beforeImg.src=before;beforeImg.style.cssText='position:absolute;top:0;left:0;width:100%;height:100%;object-fit:contain;pointer-events:none';var bar=document.createElement('div');bar.style.cssText='position:absolute;top:0;bottom:0;width:3px;background:#fff;box-shadow:0 0 6px rgba(0,0,0,.6);pointer-events:none';wrap.appendChild(afterImg);wrap.appendChild(beforeImg);wrap.appendChild(bar);var mkLbl=function(t,side){var l=document.createElement('div');l.textContent=t;l.style.cssText='position:absolute;top:8px;'+side+':10px;font:600 12px Inter,sans-serif;color:#fff;background:rgba(0,0,0,.55);padding:3px 10px;border-radius:999px;pointer-events:none';return l;};wrap.appendChild(mkLbl('До','left'));wrap.appendChild(mkLbl('Після','right'));var pos=50;var setPos=function(p){pos=Math.max(0,Math.min(100,p));beforeImg.style.clipPath='inset(0 '+(100-pos)+'% 0 0)';bar.style.left=pos+'%';};var drag=false;wrap.addEventListener('pointerdown',function(e){e.preventDefault();drag=true;wrap.setPointerCapture(e.pointerId);mv(e);});var mv=function(e){if(!drag)return;e.preventDefault();var r=wrap.getBoundingClientRect();setPos((e.clientX-r.left)/r.width*100);};wrap.addEventListener('pointermove',mv);wrap.addEventListener('pointerup',function(){drag=false;});var close=function(){document.removeEventListener('keydown',esc);ov.remove();};var esc=function(e){if(e.key==='Escape')close();};document.addEventListener('keydown',esc);ov.addEventListener('click',function(e){if(e.target===ov)close();});ov.appendChild(wrap);document.body.appendChild(ov);setPos(50);};var fsB=''' + chr(39)
_HEAD_P2 = r'''';var fsBanner=function(){var d=document.createElement('div');d.style.cssText='position:fixed;top:0;left:0;right:0;z-index:200001;background:#a33;color:#fff;font:600 14px Inter,sans-serif;padding:10px;text-align:center';d.textContent='Сторінка застаріла після оновлення — натисни Ctrl+Shift+R';document.body.appendChild(d);};var fsCheck=function(){fetch('/',{cache:'no-store'}).then(function(r){return r.text()}).then(function(t){var m=t.match(/FS_BUILD='([0-9]+)'/);if(m&&m[1]!==fsB)fsBanner();}).catch(function(){})};fsCheck();setInterval(fsCheck,15000);</script>'''
HEAD = _HEAD_P1 + FS_BUILD + _HEAD_P2
# Чіп моделі в шапці — живе дзеркало дропдауна «Модель дифузки» (єдине джерело
# істини — канвас, шапка тільки показує). Мапа значення → короткий чіп-лейбл
# поповнюється з choices при білді, тож майбутній скан папки моделей підхопиться сам.
_MODEL_CHIP_LABELS = {"uc_int8": "UC int8 (Q6)"}


def _header_html(model_value="uc_int8"):
    model_lbl = _MODEL_CHIP_LABELS.get(model_value, model_value)
    return '''
<div class="app-head">
  <img class="app-logo" alt="Filthy Studios" src="%s">
  <div>
    <h1 class="app-title">Filthy <span class="accent">Studios</span></h1>
    <p class="app-sub">Без цензури. Без лімітів. Без питань.</p>
  </div>
  <div class="app-chips"><span class="chip">%s</span><span class="chip">ComfyUI</span></div>
</div>''' % (_logo_data_uri(), html.escape(str(model_lbl)))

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


def build_ui():
    with gr.Blocks(title="Filthy Studios — Qwen Edit",
                   fill_width=True) as demo:
        with gr.Column(elem_classes="app-header"):
            header = gr.HTML(_header_html())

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
            # приховані для кліку по рядку черги: pid у текстбокс → кнопка
            # (проводка нижче, після build_qwen_tab — потрібні її компоненти)
            q_load_target = gr.Textbox(show_label=False, container=False,
                                       elem_classes="fs-q-load-target fs-q-hidden")
            q_load_btn = gr.Button("↺", elem_id="q-load-btn",
                                   elem_classes="fs-q-hidden", size="sm",
                                   variant="secondary")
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
                # клік по рядку черги → прогон стає «активним» на вкладці:
                # фото+референси+промпт+налаштування з ctx прогону
                q_load_btn.click(load_queue_item, [q_load_target],
                                 [q[k] for k in _QUEUE_LOAD_KEYS])

                # живий чіп моделі в шапці: дропдаун «Модель дифузки» — джерело
                # істини, шапка тільки показує вибір (.change ловить і відновлення
                # налаштувань з demo.load — gr.update(value=…) стріляє change)
                for _lbl, _val in q["model"].choices:
                    _MODEL_CHIP_LABELS.setdefault(
                        _val, str(_lbl).split(" — ")[0])
                q["model"].change(_header_html, [q["model"]], [header])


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
                    r_bsize = max(-2, min(2, int(params.get("breast_size") or 0)))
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
                            breast_size=r_bsize,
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
            _pending_modified = False
            with _PENDING_LOCK:
                for p in list(_PENDING):
                    try:
                        r = _qwen_finish(p["ctx"])
                    except Exception as e:
                        print(f"[POLL] помилка прогону: {e}", flush=True)
                        gr.Warning(f"Помилка генерації: {e}")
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
            # статус: прогони спорожніли — «Готово · N с» (ОДИН раз: prev
            # скидається, інакше кожен тік переписував би «Готово» з новим,
            # зростаючим secs — час «тікає» після завершення)
            if not still_run and not still_rr and _poll_tick.prev:
                secs = max(0, time.time() - float(_poll_tick.prev_t0 or 0))
                st_upd = f"Готово · {secs:.0f} с"
                flag_upd = False
                _poll_tick.prev = False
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
            ("q_auth", q["auth"], "change"), ("q_skin", q["skin"], "change"),
            ("q_film", q["film"], "change"), ("q_face", q["face"], "change"),
            ("q_body", q["body"], "change"), ("q_stone", q["stone"], "change"),
            ("q_nipple", q["nipple"], "change"),
            ("q_wet", q["wet"], "change"), ("q_soaked", q["soaked"], "change"),
            ("q_oiled", q["oiled"], "change"), ("q_apoc", q["apoc"], "change"),
            ("q_veins", q["veins"], "change"),
            ("q_denoise", q["denoise"], "release"), ("q_steps", q["steps"], "release"),
            ("q_res", q["res"], "change"),
            ("q_mask_feather", q["mask_feather"], "release"),
            ("q_upscale_method", q["upscale_method"], "change"),
            ("q_ups", q["ups"], "change"),
            ("q_auto", q["auto"], "change"), ("q_keep", q["keep"], "change"),
            ("q_bsize", q["bsize"], "release"),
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
            # Старі налаштування могли містити режим «Фото» або розмір 1280;
            # у новому наборі пресетів повертаємо безпечний дефолт «авто».
            if data.get("q_res") not in ("авто", "640", "768", "896", "1024"):
                data["q_res"] = "авто"
            # bsize у збереженні могло бути некоректним (напр., старий формат)
            if data.get("q_bsize") in (-2, -1, 0, 1, 2):
                data.pop("q_bsize", None)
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
    _recover_orphans()   # відновити прогони що були в черзі під час рестарту
    build_ui().launch(server_name="127.0.0.1", server_port=7860, inbrowser=os.environ.get("FS_STARTUP_BROWSER") != "1",
                      css=CSS, head=HEAD,
                      allowed_paths=[COMFY_OUT, HISTORY_DIR],
                      favicon_path=os.path.join(STATIC_DIR, "favicon.png"))
