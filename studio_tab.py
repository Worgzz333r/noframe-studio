"""Вкладка «Студія» v7 — верстка за мокапом юзера (Downloads/studio-mockup):
ліворуч список пігулок з фільтр-чіпами і прилипленими діями, праворуч картка
редагування: заповни будь-яке з трьох полів → кнопка «Доповнити» — 4B-модель
добудує порожні (категорія і група — тільки вручну); форма «спить» затемненою до першого кліку
по рядку чи «+ Нова пігулка» (data-form + CSS :has(), без wiring). Дані —
pills.json (pills.py), дата-шар не міняється.
Список — кастомний HTML-ряд (машинерія дока черги: клік рядка/чіпа →
прихований таргет → прихований button → сервер; патерн fs-q-hidden)."""
import html
import json

import gradio as gr
import pills


def _esc(text):
    return html.escape(str(text), quote=True)


def _chips_html(filter):
    """Чіпи фільтра за категоріями (динамічні з даних) + «Усі»."""
    cur = pills.load()
    cats = []
    for p in cur:
        c = p.get("cat", "")
        if c and c not in cats:
            cats.append(c)
    out = ['<div class="fs-pill-chips">']
    for cat in [""] + cats:
        on = " on" if (cat or "") == (filter or "") else ""
        label = cat if cat else "Усі"
        out.append(f'<button type="button" class="fs-pill-chip{on}" data-cat="{_esc(cat)}">{_esc(label)}</button>')
    out.append("</div>")
    return "".join(out)


def _list_html(filter, sel_pid):
    """Таблиця списку: Назва / Категорія / Стан. Селект — .sel, схована — .mut.
    filter — категорія-фільтр ("": усі); sel_pid — id обраної пігулки."""
    cur = pills.load()
    rows = [p for p in cur if not filter or p.get("cat", "") == filter]
    # шапка таблиці завжди видима; при 0 рядків підказка живе всередині таблиці
    out = ['<div class="fs-pill-table">',
           '<div class="fs-pill-th"><span>Назва</span><span>Категорія</span><span>Стан</span></div>',
           '<div class="fs-pill-body">']
    if not cur:
        out.append('<div class="fs-pill-emptyrow">Пігулок ще нема. Натисни «+ Нова пігулка», '
                   'заповни будь-яке поле, тисни «Доповнити» — модель добуде решту — '
                   'і «Створити»: перша з’явиться тут і на вкладці генерації.</div>')
    elif not rows:
        out.append('<div class="fs-pill-emptyrow">У цій категорії пігулок нема. '
                   'Клікни «Усі» або інший чіп.</div>')
    else:
        for p in rows:
            hidden = bool(p.get("hidden"))
            cls = "fs-pill-tr"
            if p["id"] == sel_pid:
                cls += " sel"
            if hidden:
                cls += " mut"
            state = "схована" if hidden else "активна"
            out.append(f'<div class="{cls}" data-pid="{_esc(p["id"])}">'
                       f'<span>{_esc(p["label"])}</span>'
                       f'<span class="mut">{_esc(p.get("cat") or "—")}</span>'
                       f'<span>{state}</span></div>')
    out.append("</div></div>")
    return "".join(out)


def _count_html():
    cur = pills.load()
    if not cur:
        return ""
    hidden_n = sum(1 for p in cur if p.get("hidden"))
    tail = f", сховано {hidden_n}" if hidden_n else ""
    return (f'<div class="fs-hint">Пігулок: {len(cur)} з {pills.POOL_SIZE}{tail}. '
            'Клік по рядку відкриває його у формі.</div>')


def _title_html(label, active=False):
    """Заголовок картки редагування + НЕВИДИМНИЙ керунок стану форми:
    data-form="off" — форма спить (затемнена до першого кліку по рядку чи
    «+ Нова пігулка»), "on" — активна. CSS у studio.css ловить :has()."""
    gate = "on" if active else "off"
    if label:
        return f'<p class="fs-sec" data-form="{gate}">Редагування: {_esc(label)}</p>'
    return f'<p class="fs-sec" data-form="{gate}">Редагування: —</p>'


def _selhint_html(label):
    if label:
        return (f'<div class="fs-hint fs-pill-selhint">Обрано: '
                f'<span class="fs-pill-selname">«{_esc(label)}»</span></div>')
    return ('<div class="fs-hint fs-pill-selhint">Клікни по рядку списку, '
            'щоб обрати пігулку.</div>')


def build_studio_tab(q, complete_fn=None):
    """Малює вкладку Студія за мокапом; q — словник build_qwen_tab
    (пул слотів головної вкладки оновлюється після кожної операції);
    complete_fn — enhancer.complete_pill (кнопка «Доповнити» добудує порожні)."""
    with gr.Row(elem_classes="fs-pill-workspace"):
        # ---- ЛІВА КАРТКА: список ----
        with gr.Column(scale=1, elem_classes="fs-pill-leftcol"):
            with gr.Group(elem_classes="fs-card fs-pill-listcard"):
                gr.HTML('<p class="fs-sec">Пігулки промпта</p>')
                filter_state = gr.State("")
                chips = gr.HTML(_chips_html(""))
                pill_list = gr.HTML(_list_html("", None))
                pill_count = gr.HTML(_count_html())
                with gr.Group(elem_classes="fs-pill-foot"):
                    sel_hint = gr.HTML(_selhint_html(None))
                    with gr.Row(elem_classes="fs-pill-actions"):
                        btn_new = gr.Button("+ Нова пігулка", size="sm",
                                            elem_classes="fs-btn-sm")
                        btn_hide = gr.Button("Сховати / показати", size="sm",
                                             elem_classes="fs-btn-sm")
                        btn_del = gr.Button("Видалити", size="sm",
                                            elem_classes="fs-btn-sm fs-pill-danger")

        # ---- ПРАВА КАРТКА: редагування ----
        with gr.Column(scale=1, elem_classes="fs-pill-rightcol"):
            with gr.Group(elem_classes="fs-card fs-pill-editcard"):
                with gr.Row(elem_classes="fs-pill-edithead"):
                    edit_title = gr.HTML(_title_html(None))
                # підказка сплячої форми — показується/ховається чистим CSS
                # (:has() за data-form на edit_title), жодного wiring; клас на
                # ОБГОРТЦІ компонента, щоб контейнер не лишав порожній блок
                gr.HTML('<div class="fs-hint">Обери пігулку зі списку або натисни '
                        '«+ Нова пігулка» — поля розблокуються</div>',
                        elem_classes="fs-pill-edit-hintwrap")
                # потік: назва/сніпет/опис-тултіп вгорі, кнопка «Доповнити»
                # добудує порожні — РУЧНИЙ тригер, blur відхилено юзером
                # (переписував під час редагування); категорія/група внизу,
                # тільки вручну
                f_label = gr.Textbox(label="Назва (укр)",
                                     placeholder="Напиши назву або просто суть")
                f_text = gr.Textbox(label="Сніпет (піде в промпт)", lines=2,
                                    placeholder="Англ фрагмент промпта — можна лишити порожнім, «Доповнити» запише")
                with gr.Row(elem_classes="fs-pill-completerow"):
                    f_tip = gr.Textbox(label="Опис / тултіп (укр)",
                                       placeholder="Опиши вигляд своїми словами — це стане тултіпом, решту добуде модель")
                    btn_complete = gr.Button("Доповнити", size="sm", scale=0,
                                             elem_classes="fs-btn-sm")
                f_cat = gr.Textbox(label="Категорія", placeholder="Необовʼязково — для групування у списку")
                f_group = gr.Textbox(label="Група взаємовиключності (опційно)",
                                     placeholder="Однакова назва для взаємовиключних",
                                     info="Пігулки однієї групи: активна максимум одна")
                with gr.Row(elem_classes="fs-pill-savebar"):
                    btn_cancel = gr.Button("Скинути", elem_classes="fs-pill-big")
                    btn_save = gr.Button("Створити", elem_classes="fs-pill-big fs-pill-primary")

    edit_pid = gr.State(None)
    st_pid_target = gr.Textbox(show_label=False, container=False,
                               elem_id="st-pid-target",
                               elem_classes="fs-q-hidden fs-pill-pid-target")
    st_row_btn = gr.Button("r", elem_id="st-row-btn", elem_classes="fs-q-hidden")
    st_filter_target = gr.Textbox(show_label=False, container=False,
                                  elem_id="st-filter-target",
                                  elem_classes="fs-q-hidden fs-pill-filter-target")
    st_filter_btn = gr.Button("f", elem_id="st-filter-btn", elem_classes="fs-q-hidden")

    # ---- імпорт / експорт: згорнутий акордеон ----
    with gr.Accordion("Імпорт / експорт", open=False, elem_classes="fs-pill-io"):
        gr.HTML('<div class="fs-hint">Експорт — копія набору текстом: бекап або '
                'перенос на іншу машину. Імпорт ЗАМІНЮЄ весь поточний набір.</div>')
        io_text = gr.Textbox(label="JSON пігулок", lines=4,
                             placeholder="Експорт заповнить це поле; імпорт читає звідси")
        with gr.Row():
            btn_export = gr.Button("Експорт у текст", size="sm", elem_classes="fs-btn-sm")
            btn_import = gr.Button("Імпортувати (заміна)", size="sm", elem_classes="fs-btn-sm")

    # ---- вихідні бандли (ВСІ повернення ПЛОСКІ — Gradio не розплющує списки) ----
    _slots, _heads = q["pill_slots"], q["pill_heads"]
    _core_out = ([pill_list, pill_count, chips, sel_hint] + _slots + _heads
                 + [q["pill_toggle"], q["pill_tips"]])
    _form_out = [f_label, f_text, f_tip, f_cat, f_group]
    _form_empty = ["", "", "", "", ""]  # сирі "": спільний update-обʼєкт на багато
    # виходів у Gradio 6.31 застосовується недетерміновано (перевірено наживо)

    def _refresh(filter, sel_pid):
        """Плоский бандл: список тут + пул головної вкладки. 4+32+32+2 = 70."""
        cur = pills.load()
        vis = pills.visible(cur)
        sel_label = next((p["label"] for p in cur if p["id"] == sel_pid), None)
        ups = [_list_html(filter, sel_pid), _count_html(), _chips_html(filter),
               _selhint_html(sel_label)]
        plan = pills.slots_view(cur)
        ups += [gr.update(label=plan[i]["label"], visible=plan[i]["visible"], value=False)
                for i in range(pills.POOL_SIZE)]
        ups += [gr.update(value=(f'<div>{_esc(plan[i]["cat_head"])}</div>'
                                 if plan[i]["cat_head"] else ""),
                          visible=bool(plan[i]["cat_head"]))
                for i in range(pills.POOL_SIZE)]
        ups += [gr.update(visible=bool(vis)),
                gr.update(value=_tips_html(vis))]
        return ups

    def _tips_html(vis):
        tips = {p["label"]: p["tip"] for p in vis if p.get("tip")}
        return ('<div id="fs-pill-tips" style="display:none" data-tips="%s"></div>'
                % _esc(json.dumps(tips, ensure_ascii=False)))

    # ---- клік по рядку списку (HEAD-делегація → таргет → цей хендлер) ----
    def _row_pick(pid, filter):
        cur = pills.load()
        p = next((x for x in cur if x["id"] == pid), None)
        if p is None:
            gr.Warning("Рядок не знайдено — список оновився?")
            return gr.update(), *[gr.update()] * 5, gr.update(), gr.update(), gr.update(), gr.update()
        title = _title_html(p["label"], True)
        return (gr.update(value=pid),
                gr.update(value=p["label"]), gr.update(value=p["text"]),
                gr.update(value=p.get("tip") or ""), gr.update(value=p.get("cat") or ""),
                gr.update(value=p.get("group") or ""),
                title,
                gr.update(value=_selhint_html(p["label"])),
                gr.update(value=_list_html(filter, pid)),
                gr.update(value="Оновити"))

    # ---- фільтр-чіп ----
    def _filter_apply(cat):
        cat = str(cat or "")
        return gr.update(value=cat), _chips_html(cat), _list_html(cat, None)

    # ---- дії над обраною ----
    def _toggle_hidden(pid, filter):
        if not pid:
            gr.Warning("Спершу клікни по рядку пігулки")
            return [gr.update()] * len(_core_out)
        cur = pills.load()
        target = next((p for p in cur if p["id"] == pid), None)
        if target is None:
            gr.Warning("Пігулку не знайдено — список оновився?")
            return [gr.update()] * len(_core_out)
        cur = pills.set_hidden(cur, pid, not target.get("hidden"))
        pills.save(cur)
        gr.Info("Сховано з ряду генерації" if not target.get("hidden")
                else "Повернуто в ряд генерації")
        return _refresh(filter, pid)

    def _delete(pid, filter):
        if not pid:
            gr.Warning("Спершу клікни по рядку пігулки")
            return ([gr.update()] * len(_core_out) + _form_empty
                    + [_title_html(None), gr.update(value=None), gr.update()])
        cur = pills.load()
        try:
            cur = pills.delete(cur, pid)
        except ValueError:
            gr.Warning("Пігулку не знайдено — список оновився?")
            return ([gr.update()] * len(_core_out) + _form_empty
                    + [_title_html(None), gr.update(value=None), gr.update()])
        pills.save(cur)
        gr.Info("Пігулку видалено")
        return (_refresh(filter, None) + _form_empty
                + [_title_html(None), gr.update(value=None), gr.update(value="Створити")])

    # ---- форма ----
    def _new():
        """Нова пігулка: форма чиста, «Створити» створить запис у кінці списку.
        Підпис кнопки збереження їде разом (Створити/Оновити за наявності обраної)."""
        return None, *_form_empty, _title_html(None, True), gr.update(value="Створити")

    def _save(label, text, tip, cat, group, pid, filter):
        cur = pills.load()
        try:
            if pid and any(p["id"] == pid for p in cur):
                cur = pills.update(cur, pid, label=label, text=text, tip=tip,
                                   cat=cat, group=group)
                msg = f"«{label.strip()}» оновлено"
                sel = pid
            else:
                cur = pills.add(cur, label=label, text=text, tip=tip,
                                cat=cat, group=group)
                msg = f"«{label.strip()}» додано"
                sel = cur[-1]["id"]  # додана — остання в списку
        except ValueError as e:
            gr.Warning(str(e))
            return [gr.update()] * len(_core_out) + [gr.update()] * 5 \
                + [gr.update(), gr.update(), gr.update()]
        pills.save(cur)
        gr.Info(msg)
        return (_refresh(filter, sel) + _form_empty
                + [_title_html(label.strip(), True), gr.update(value=sel), gr.update(value="Оновити")])

    def _cancel(pid):
        """Скинути: форма повертається до збереженого стану обраної.
        edit_pid НЕ в виходах (sel не міняється) — повернення рівно 6 = outputs
        (зайве значення → Gradio відкидає ВСЕ повернення цілком, наживо)."""
        cur = pills.load()
        p = next((x for x in cur if x["id"] == pid), None)
        if p is None:
            return *_form_empty, _title_html(None)
        return (gr.update(value=p["label"]), gr.update(value=p["text"]),
                gr.update(value=p.get("tip") or ""), gr.update(value=p.get("cat") or ""),
                gr.update(value=p.get("group") or ""),
                _title_html(p["label"], True))

    def _complete(label, text, tip):
        """Кнопка «Доповнити» (РУЧНИЙ тригер — blur відхилено юзером: він
        переписував поля під час редагування): модель добудує ПУСТІ з трьох
        заданих. Заповнене НЕ перезаписує, категорію і групу не чіпає.
        Гвард: щось задано І щось порожньо — інакше пояснювальний тост без
        виклику LLM."""
        label, text, tip = ((label or "").strip(), (text or "").strip(),
                            (tip or "").strip())
        if not (label or text or tip):
            gr.Info("Форма порожня — спершу щось напиши")
            return gr.update(), gr.update(), gr.update()
        if label and text and tip:
            gr.Info("Усі три поля вже заповнені — нічого добирати")
            return gr.update(), gr.update(), gr.update()
        gr.Info("Модель добирає решту полів…")
        try:
            filled = complete_fn(label, text, tip)
        except Exception as e:  # noqa: BLE001 — sidecar/мережа/модель, будь-що
            gr.Warning(f"Автодоповнення не вдалося: {e}")
            return gr.update(), gr.update(), gr.update()
        out = []
        for cur, new in ((label, filled.get("label")),
                         (text, filled.get("snippet")),
                         (tip, filled.get("tooltip"))):
            out.append(gr.update(value=new) if (not cur and new) else gr.update())
        return out

    def _export():
        gr.Info("Набір у полі нижче — скопіюй і збережи")
        return gr.update(value=json.dumps(pills.load(), ensure_ascii=False, indent=1))

    def _import(raw, filter):
        try:
            data = json.loads(raw or "[]")
        except (json.JSONDecodeError, TypeError) as e:
            gr.Warning(f"Некоректний JSON: {e}")
            return [gr.update()] * len(_core_out) + [gr.update()] * 5 \
                + [gr.update(), gr.update(), gr.update()]
        cur = pills.sanitize(data if isinstance(data, list) else [])
        pills.save(cur)
        gr.Info(f"Імпортовано {len(cur)} пігулок (набір замінено)")
        return (_refresh(filter, None) + _form_empty
                + [_title_html(None), gr.update(value=None), gr.update(value="Створити")])

    # ---- wiring ----
    st_row_btn.click(_row_pick, [st_pid_target, filter_state],
                     [edit_pid] + _form_out + [edit_title, sel_hint, pill_list, btn_save])
    st_filter_btn.click(_filter_apply, [st_filter_target],
                        [filter_state, chips, pill_list])
    btn_new.click(_new, None, [edit_pid] + _form_out + [edit_title, btn_save])
    btn_save.click(_save, [f_label, f_text, f_tip, f_cat, f_group, edit_pid, filter_state],
                   _core_out + _form_out + [edit_title, edit_pid, btn_save])
    btn_cancel.click(_cancel, edit_pid, _form_out + [edit_title])
    btn_hide.click(_toggle_hidden, [edit_pid, filter_state], _core_out)
    btn_del.click(_delete, [edit_pid, filter_state],
                  _core_out + _form_out + [edit_title, edit_pid, btn_save])
    if complete_fn is not None:
        # РУЧНИЙ тригер (blur відхилено юзером — переписував під час правок):
        # кнопка добудує порожні, заповнене не чіпає (тільки gr.update(value=...))
        btn_complete.click(_complete, [f_label, f_text, f_tip],
                           [f_label, f_text, f_tip])
    btn_export.click(_export, None, io_text)
    btn_import.click(_import, [io_text, filter_state],
                     _core_out + _form_out + [edit_title, edit_pid, btn_save])
    return dict(edit_pid=edit_pid)
