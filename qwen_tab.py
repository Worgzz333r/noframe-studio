"""Вкладка «Qwen Edit» за макетом qwen.html.

Підключення у вашому app:
    from qwen_tab import build_qwen_tab
    with gr.Tabs():
        ...
        with gr.Tab("Qwen Edit"):
            q = build_qwen_tab(lora_choices, run_fn=..., enhance_fn=...)

run_fn(editor_value, prompt, final_prompt, auto_enhance, keep_style, auth_look, natural_skin, film_look, preserve_face, body_continuity, size_tone, prominent_nipples, lora, lora_strength, denoise, steps, seed, max_side, upscale, ref2, ref3, resolution_scale, mask_feather_pct, upscale_method, model, breast_size)
    -> (result_image, used_seed)
enhance_fn(editor_value, prompt, keep_style, auth_look, natural_skin, film_look, preserve_face, body_continuity, size_tone, prominent_nipples, ref2, ref3, breast_size) -> final_prompt_text
ref2/ref3 — шляхи до референсів (одяг / персонаж / стиль) або None.
editor_value — JSON-рядок з канваса; розпакуйте: img, mask = decode_canvas(editor_value)
(img — PIL RGB, маска — PIL "L": біле = червоний мазок "що змінити"; None, якщо не малювали).

Черга/зупинка тепер у глобальному доці app_comfy (fs-queue-dock) —
stop_fn/queue_fn тут більше не використовуються (параметри лишені для демо).
"""
import json

import gradio as gr
from fs_common import (add_status, attach_status_timer, cmp_trigger_html,
                       progress_pct, status_start, wire_run_events)
from mask_canvas import mask_canvas, decode_canvas

RESOLUTION_PRESETS = ("авто", "640", "768", "896", "1024")
# безпечний ліміт довшої сторони для «авто»: понад нього VRAM 8ГБ
# переповнюється (система тягне памʼять з ОЗП → генерація в рази повільніше)
AUTO_MAX_SIDE = 1024

LEAD = ("Локальний аналог nano banana: генерація + редагування однією моделлю. Кинь фото і опиши "
        "англійською, що змінити — стиль, персонажа, локацію, або просто опиши сцену для генерації з нуля. "
        "Фото на канвасі задає позу і композицію; референси — джерело одягу / персонажа / стилю "
        "(напр. фото одягу з сайта — перенесеться на людину з канваса).")
KEYS = ("Ctrl+Z / Ctrl+Y — назад/вперед · [ ] — розмір пензля · B/E/L — пензель/гумка/ласо · "
        "Esc — вихід з фулскріну. Червоним — що змінити; решта кадру лишиться піксель-в-піксель.")

HELP_HTML = ('<details class="fs-help"><summary>Як це працює</summary><div class="fs-help-body">'
             + LEAD + "</div></details>")


def build_qwen_tab(lora_choices=("chatrlabs-omni-lora-v0.1-bf16.safetensors",), run_fn=None,
                   enhance_fn=None, stop_fn=None, queue_fn=None,
                   submit_fn=None, wait_fn=None):
    run_fn = run_fn or (lambda *a: (None, "—"))
    enhance_fn = enhance_fn or (lambda ed, p: p)

    gr.HTML(HELP_HTML)

    with gr.Row(elem_classes="fs-workspace"):
        with gr.Column(scale=5, elem_classes="fs-input-column"):
            with gr.Group(elem_classes="fs-card fs-editor-card"):
                editor = mask_canvas(height=480)
                gr.HTML(f'<div class="fs-hint">{KEYS}</div>')

            with gr.Group(elem_classes="fs-card"):
                gr.HTML('<p class="fs-sec">Запит</p>')
                prompt = gr.Textbox(label="Що зробити / що згенерувати", lines=3, max_lines=6,
                                    placeholder="Опиши, що змінити — англійською працює стабільніше; короткого запиту достатньо, LLM розгорне його сама")
                with gr.Group(elem_classes="fs-checks"):
                    auto = gr.Checkbox(label="Автопокращення промпта", value=True,
                                        elem_classes="fs-core-chip")
                    keep = gr.Checkbox(label="Стиль фото", value=False,
                                       elem_classes="fs-core-chip")
                    ups = gr.Checkbox(value=False,
                                      label="Апскейл до розміру фото",
                                      elem_classes="fs-upscale-checkbox fs-core-chip")
                    gr.HTML('<button type="button" class="fs-look-toggle">Додатки до промпта ▾</button>',
                            elem_classes="fs-look-toggle-wrap")
                    # --- додаткові категорії промпта (за розгорталкою) ---
                    gr.HTML('<div>Стиль зйомки</div>',
                            elem_classes="fs-chip-cat fs-chip-cat-first fs-look-extra")
                    auth = gr.Checkbox(label="Аутентичний вигляд",
                                       value=False, elem_classes="fs-look-extra")
                    film = gr.Checkbox(label="Плівка 35мм",
                                       value=False, elem_classes="fs-look-extra")
                    gr.HTML('<div>Тіло</div>',
                            elem_classes="fs-chip-cat fs-look-extra")
                    skin = gr.Checkbox(label="Натуральна шкіра",
                                       value=False, elem_classes="fs-look-extra")
                    body = gr.Checkbox(label="Консистентність тіла",
                                       value=False, elem_classes="fs-look-extra")
                    nipple = gr.Checkbox(label="Виразні соски",
                                         value=False, elem_classes="fs-look-extra")
                    wet = gr.Checkbox(label="Волога шкіра",
                                      value=False, elem_classes="fs-look-extra")
                    soaked = gr.Checkbox(label="Мокра шкіра",
                                         value=False, elem_classes="fs-look-extra")
                    oiled = gr.Checkbox(label="Змазана маслом",
                                        value=False, elem_classes="fs-look-extra")
                    apoc = gr.Checkbox(label="Пост-апокаліпсис",
                                       value=False, elem_classes="fs-look-extra")
                    veins = gr.Checkbox(label="Жилки під шкірою",
                                        value=False, elem_classes="fs-look-extra")
                    gr.HTML('<div>Зберегти</div>',
                            elem_classes="fs-chip-cat fs-look-extra")
                    face = gr.Checkbox(label="Зберегти обличчя",
                                       value=False, elem_classes="fs-look-extra")
                    stone = gr.Checkbox(label="Точний розмір грудей",
                                        value=False, elem_classes="fs-look-extra")
                    # «Аутентичний» і «Плівка» — взаємовиключні стилі зйомки:
                    # обидва сніпети одночасно = каша в промпті
                    def _only_auth(v):
                        return gr.update(value=False) if v else gr.update()

                    def _only_film(v):
                        return gr.update(value=False) if v else gr.update()

                    auth.change(_only_auth, auth, film)
                    film.change(_only_film, film, auth)
                    # «Волога» / «Мокра» / «Олія» — драбина інтенсивності шкіри:
                    # одночасно = каша в промпті (краплі дощу + олія суперечать)
                    def _skin_excl(*others):
                        def _fn(v):
                            if v:
                                return [gr.update(value=False) for _ in others]
                            return [gr.update() for _ in others]
                        return _fn

                    _skin_chips = [wet, soaked, oiled]
                    for _chip in _skin_chips:
                        _others = [c for c in _skin_chips if c is not _chip]
                        _chip.change(_skin_excl(*_others), _chip, _others)
                with gr.Group(elem_classes="fs-slider-group"):
                    gr.HTML('<button type="button" class="fs-slider-toggle">Параметри повзунків ▾</button>',
                            elem_classes="fs-slider-toggle-wrap")
                    with gr.Group(elem_classes="fs-slider-options"):
                        bsize = gr.Slider(-2, 2, value=0, step=1, label="Розмір грудей",
                                          elem_classes="fs-bsize")
                final = gr.Textbox(label="Фінальний промпт", lines=3, max_lines=8,
                                   placeholder="Натисни «Покращити» — результат з'явиться тут, відредагуй за потреби. "
                                               "Порожньо = генерація бере поле «Що зробити» вище.")

            with gr.Accordion("Референси (опційно)", open=False, elem_classes="fs-refacc"):
                with gr.Row(elem_classes="fs-refrow"):
                    ref2 = gr.Image(label="Одяг / персонаж / стиль",
                                    type="filepath", height=150, elem_classes="fs-ref",
                                    interactive=True)
                    ref3 = gr.Image(label="Ще один референс",
                                    type="filepath", height=150, elem_classes="fs-ref",
                                    interactive=True)
                gr.HTML('<div class="fs-hint">Перше фото (канвас) задає позу і композицію; '
                        'референси — джерело одягу / персонажа / стилю, який перенесемо на канвас.</div>',
                        elem_classes="fs-hint-wrap")

            with gr.Accordion("Розширені налаштування", open=False):
                q_model = gr.Dropdown(
                    [("UC int8 (Q6) — uncensored", "uc_int8")],
                    value="uc_int8", label="Модель дифузки",
                    info="UC — перевитреновка без цензури: анатомія голого тіла стабільніша, uncensor-LoRA їй не потрібна (можна лишити «без LoRA»).")
                lora = gr.Dropdown(list(lora_choices), value=lora_choices[0],
                                   label="LoRA (uncensor / персонажі / стилі)",
                                   info="Для UC-моделей LoRA uncensor не потрібна — лишай «без LoRA», інакше адаптер лише додає артефактів.")
                # видимість прив'язана до дефолту: «(без LoRA)» → слайдер ховається
                lora_s = gr.Slider(0, 1.5, value=0.7, step=0.05, label="Сила LoRA",
                                   visible=not str(lora_choices[0]).startswith("("))

                def _lora_s_visible(choice):
                    # слайдер сили потрібен лише коли LoRA реально вибрана
                    return gr.update(visible=bool(choice) and not str(choice).startswith("("))

                lora.change(_lora_s_visible, lora, lora_s)
                denoise = gr.Slider(0.4, 1.0, value=1.0, step=0.05,
                                    label="Сила зміни (denoise)",
                                    info="На UC-моделі 0.9 теж застосовує роздягання і краще тримає позу/зерно фото; 1.0 = максимальна сила зміни. Нижче 0.85 редагування перестає застосовуватись.")
                steps = gr.Slider(4, 40, value=25, step=1, label="Кроки (25 = якість, 8 = швидко)")
                mask_feather = gr.Slider(1, 6, value=4, step=0.5,
                                         label="М’якість краю маски (%)",
                                         info="Збільшуй, якщо видно шов; зменшуй для дрібних деталей. Відсоток від розміру рендера.")
                seed = gr.Textbox(label="Seed (-1 = випадковий)", value="-1")
                res = gr.Radio(RESOLUTION_PRESETS, value="авто",
                               label="Роздільна здатність генерації",
                               info="«авто» = розмір оригіналу, а якщо він більший за ліміт 1024 px по довшій стороні — рендер у 1024, щоб 8 ГБ VRAM не переповнялись (переповнення = генерація в рази повільніша). Пресет = фіксована довша сторона. Пропорції фото зберігаються завжди.")
                scale = gr.State(100)
                resolution_preview = gr.Markdown(
                    "Завантаж фото або референс — тут з’явиться розмір, з яким Qwen запуститься.",
                    elem_classes="fs-hint-wrap fs-resolution-preview")
                upscale_method = gr.Radio(
                    [("Lanczos — без домальованих деталей", "lanczos"),
                     ("4x-UltraSharp — AI, можливі артефакти", "ultrasharp")],
                    value="lanczos", label="Спосіб збільшення",
                    info="Lanczos чисто масштабує пікселі. UltraSharp додає різкість і може змінити текстури.")

        with gr.Column(scale=6, elem_classes="fs-sticky fs-result-column"):
            out = gr.Image(label="Результат", type="filepath", interactive=False, height=660, elem_id="qwen-out-img", elem_classes="fs-result", buttons=["download", "fullscreen"])
            with gr.Row(elem_classes="fs-actions"):
                btn_enh = gr.Button("Покращити промпт", variant="secondary", size="lg", elem_classes="fs-btn-enh fs-ico fs-ico-spark")
                btn_run = gr.Button("Запустити Qwen", variant="primary", size="lg", elem_classes="fs-btn-run fs-ico fs-ico-play")
            st, st_flag, st_t0 = add_status()
            with gr.Row(elem_classes="fs-exitrow"):
                btn_tocanvas = gr.Button("Результат → на канвас", size="sm",
                                         elem_classes="fs-btn-sm fs-ico fs-ico-canvas")
                btn_cmp = gr.Button("Порівняти", size="sm", elem_classes="fs-btn-sm fs-ico fs-ico-cmp")
            # прихований тригер: HEAD-скрипт ловить появу .fs-cmp-go
            # і відкриває фулскрін-оверлей До/Після
            cmp_trigger = gr.HTML("", visible=True, elem_classes="fs-cmp-trigger")
            with gr.Group(elem_classes="fs-card"):
                used = gr.Textbox(label="Використаний seed", interactive=False, placeholder="—")
            gr.HTML('<div class="fs-hint">Модель важка для 8 ГБ VRAM; невеликий розмір рендера працює стабільніше.</div>')

    # статус генерації (П.2)
    btn_run.click(status_start, inputs=None, outputs=[st_t0, st_flag])
    _RUN_INPUTS = [editor, prompt, final, auto, keep, auth, skin, film, face,
                   body, stone, nipple, lora, lora_s, denoise, steps, seed,
                   res, ups, ref2, ref3, scale, mask_feather,
                   upscale_method, q_model, bsize, wet, soaked, oiled, apoc, veins]
    if submit_fn is not None:
        # черга генерацій: submit лише кладе прогон у чергу ComfyUI і
        # реєструє його серверно (_PENDING у app_comfy); результат забирає
        # таймер-полінг у build_ui (надійніше за .then-ланцюжки Gradio 6.31).
        # Кнопка під час прогону: «Генерація йде…», при ховері —
        # «Додати в чергу» (CSS fs-reroll-busy, клас від MutationObserver)
        ev = btn_run.click(submit_fn, _RUN_INPUTS, [btn_run])
    else:
        ev = btn_run.click(run_fn, _RUN_INPUTS, [out, used])
        wire_run_events(ev, st, st_flag, st_t0)
    attach_status_timer(st_flag, st_t0, st, progress_fn=progress_pct)

    def _resolution_preview_text(editor_value, mode, ref2_path, ref3_path):
        size = None
        try:
            value = json.loads(editor_value) if isinstance(editor_value, str) else (editor_value or {})
            w, h = int(value.get("w") or 0), int(value.get("h") or 0)
            if value.get("image") and w > 0 and h > 0:
                size = (w, h)
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
        if size is None:
            import os
            from PIL import Image as _PILImage
            for path in (ref2_path, ref3_path):
                if path and os.path.isfile(path):
                    try:
                        with _PILImage.open(path) as image:
                            size = image.size
                        break
                    except (OSError, ValueError):
                        pass
        if size is None:
            return "Завантаж фото або референс — тут з’явиться розрахований розмір генерації."
        w, h = size
        raw = str(mode).strip().lower()
        if raw == "авто":
            target_side = AUTO_MAX_SIDE
            capped = max(w, h) > AUTO_MAX_SIDE
            note = ("оригінал більший за ліміт — рендер уписано в 1024, "
                    "щоб VRAM не переповнявся і генерація не сповільнювалась"
                    if capped else "рендер у натуральному розмірі оригіналу")
        else:
            target_side = int(float(raw))
            note = f"довша сторона {target_side} px"
        factor = min(1.0, target_side / max(w, h))
        out_w = max(256, round(w * factor / 16) * 16)
        out_h = max(256, round(h * factor / 16) * 16)
        return f"**Фото:** {w} × {h} px → **Qwen рендер:** {out_w} × {out_h} px · {note}"

    preview_inputs = [editor, res, ref2, ref3]
    editor.change(_resolution_preview_text, inputs=preview_inputs, outputs=[resolution_preview])
    res.change(_resolution_preview_text, inputs=preview_inputs, outputs=[resolution_preview])
    ref2.change(_resolution_preview_text, inputs=preview_inputs, outputs=[resolution_preview])
    ref3.change(_resolution_preview_text, inputs=preview_inputs, outputs=[resolution_preview])

    # (П.6) Результат → на канвас: json {image: dataURL, mask: null} у editor
    # (_canvas_value локальна, щоб уникнути циклічного імпорту з app_comfy)
    import base64, io, tempfile
    from PIL import Image as _PILImage

    def _canvas_value(image_path):
        with _PILImage.open(image_path) as im:
            im = im.convert("RGB")
            w, h = im.size
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=90)
        url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
        return json.dumps({"image": url, "mask": None, "w": int(w), "h": int(h)})

    def _result_image_path(image, filename):
        if image is None:
            return None
        import os
        if isinstance(image, (str, os.PathLike)):
            path = os.fspath(image)
            return path if path else None
        from PIL import Image as _PILImage
        import numpy as np
        if isinstance(image, np.ndarray):
            image = _PILImage.fromarray(image)
        if not isinstance(image, _PILImage.Image):
            return None
        path = os.path.join(tempfile.gettempdir(), filename)
        image.save(path, "PNG")
        return path

    def _to_canvas(result_image):
        result_path = _result_image_path(result_image, "qwen_result_canvas.png")
        if not result_path:
            gr.Warning("Ще немає результату — спершу запусти генерацію")
            return gr.update()
        return gr.update(value=_canvas_value(result_path))

    btn_tocanvas.click(_to_canvas, [out], [editor])

    # (П.6) Порівняти: до = фото з канваса (data-URI), після = результат
    # (шлях у ComfyUI/output — дозволений allowed_paths); пара кладеться в
    # тригер-HTML, його ловить MutationObserver у HEAD app_comfy.
    def _show_cmp(editor_value, result_image):
        import base64 as _b64
        import io as _io
        img, _mask = decode_canvas(editor_value)
        result_path = _result_image_path(result_image, "qwen_cmp_after.png")
        if img is None or not result_path:
            gr.Warning("Потрібне фото на канвасі і готовий результат")
            return gr.update()
        buf = _io.BytesIO()
        img.convert("RGB").save(buf, "JPEG", quality=92)
        before = "data:image/jpeg;base64," + _b64.b64encode(buf.getvalue()).decode()
        after = "/gradio_api/file=" + result_path.replace("\\", "/")
        return gr.update(value=cmp_trigger_html(before, after))

    btn_cmp.click(_show_cmp, [editor, out], [cmp_trigger])

    btn_enh.click(enhance_fn, [editor, prompt, keep, auth, skin, film, face, body, stone, nipple, ref2, ref3, bsize, wet, soaked, oiled, apoc, veins], final)
    return dict(editor=editor, prompt=prompt, final=final, out=out, used=used, run=btn_run, enhance=btn_enh,
                ref2=ref2, ref3=ref3, seed=seed,
                st=st, st_flag=st_flag, st_t0=st_t0,
                model=q_model,
                lora=lora, lora_s=lora_s, denoise=denoise, steps=steps,
                res=res, scale=scale, mask_feather=mask_feather,
                ups=ups, auto=auto, keep=keep, auth=auth, skin=skin,
                film=film, face=face, body=body, stone=stone,
                nipple=nipple, bsize=bsize, wet=wet, soaked=soaked,
                oiled=oiled, apoc=apoc, veins=veins,
                upscale_method=upscale_method,
                resolution_preview=resolution_preview)


def _demo_run(ed, *a):
    img, mask = decode_canvas(ed)
    if img is None: return None, "немає фото"
    if mask is None: return img, "маски немає"
    from PIL import Image
    red = Image.new("RGB", img.size, (255, 45, 45)); return Image.composite(red, img, mask), f"маска {mask.size}"

if __name__ == "__main__":
    from demo_ui import HEAD, HEADER_HTML
    with gr.Blocks(title="Filthy Studios") as demo:
        with gr.Column(elem_classes="app-header"):
            gr.HTML(HEADER_HTML)
        with gr.Tabs():
            with gr.Tab("Qwen Edit"): build_qwen_tab(run_fn=_demo_run)
    demo.launch(css=open("studio.css", encoding="utf-8").read(), head=HEAD, server_port=7862)
