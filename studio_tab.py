"""Вкладка «Студія» v8 — верстка за мокапом юзера (Downloads/studio-mockup):
ліворуч список пігулок (пошук за назвою, сортування дата/А-Я, фільтр-чіпи,
таблиця з мультивибором-квадратиками по ховеру і іконкою ока замість «Стан»),
праворуч картка редагування: заповни будь-яке з трьох полів → кнопка
«Доповнити» — 4B-модель добудує порожні (категорія і група — тільки вручну);
форма «спить» затемненою до першого кліку по рядку чи «+ Нова пігулка»
(data-form + CSS :has(), без wiring). Видалення — двоклікове підтвердження,
Сховати/Показати — окремі дії на вибрані/обрану. Дані — pills.json (pills.py),
дата-шар не міняється. Нижче — дзеркальна секція Повзунків (sliders.json).
Список — кастомний HTML-ряд (машинерія дока черги: клік рядка/чіпа →
прихований таргет → прихований button → сервер; патерн fs-q-hidden)."""
import html
import json
import time

import gradio as gr
import pills
import sliders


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


def _list_html(filter, sel_pid, picked=None, search="", sort="date"):
    """Таблиця списку: [квадратик/вибрати-все] Назва / Категорія / [око].
    Селект — .sel, позначені на масову дію — .fs-picked (квадратик по ховеру
    рядка, клік ловить HEAD-JS і НЕ відкриває рядок). filter — категорія або
    ""; search — підстрока назви; sort — date (порядок створення) | alpha."""
    cur = pills.load()
    picked = set(picked or [])
    rows = [p for p in cur if not filter or p.get("cat", "") == filter]
    q = (search or "").strip().lower()
    if q:
        rows = [p for p in rows if q in p.get("label", "").lower()]
    if sort == "alpha":
        rows = sorted(rows, key=lambda p: p.get("label", "").lower())
    # шапка таблиці завжди видима; при 0 рядків підказка живе всередині таблиці
    out = ['<div class="fs-pill-table">',
           '<div class="fs-pill-th">'
           '<span class="fs-pill-pick fs-pill-pick-all" title="Вибрати все / зняти все"></span>'
           '<span>Назва</span><span>Категорія</span><span></span></div>',
           '<div class="fs-pill-body">']
    if not cur:
        out.append('<div class="fs-pill-emptyrow">Пігулок ще нема. Натисни «+ Нова пігулка», '
                   'заповни будь-яке поле, тисни «Доповнити» — модель добуде решту — '
                   'і «Створити»: перша з’явиться тут і на вкладці генерації.</div>')
    elif not rows:
        out.append('<div class="fs-pill-emptyrow">Нічого не знайдено. Скинь пошук '
                   'або клікни «Усі» / інший чіп категорії.</div>')
    else:
        for p in rows:
            hidden = bool(p.get("hidden"))
            cls = "fs-pill-tr"
            if p["id"] == sel_pid:
                cls += " sel"
            if p["id"] in picked:
                cls += " fs-picked"
            if hidden:
                cls += " mut"
            state = "схована" if hidden else "активна"
            out.append(f'<div class="{cls}" data-pid="{_esc(p["id"])}">'
                       f'<span class="fs-pill-pick"></span>'
                       f'<span>{_esc(p["label"])}</span>'
                       f'<span class="mut">{_esc(p.get("cat") or "—")}</span>'
                       f'<span class="fs-pill-eye{" off" if hidden else ""}" title="{state}"></span></div>')
    out.append("</div></div>")
    return "".join(out)


def _count_html():
    cur = pills.load()
    if not cur:
        return ""
    hidden_n = sum(1 for p in cur if p.get("hidden"))
    tail = f", сховано {hidden_n}" if hidden_n else ""
    return f'<div class="fs-hint">Пігулок: {len(cur)} з {pills.POOL_SIZE}{tail}.</div>'


def _sort_html(mode):
    """Чіпи сортування: дата створення | алфавіт."""
    out = ['<div class="fs-pill-sorts">']
    for m, label in (("date", "За датою"), ("alpha", "А-Я")):
        on = " on" if mode == m else ""
        out.append(f'<button type="button" class="fs-pill-chip{on}" data-sort="{m}">{label}</button>')
    out.append("</div>")
    return "".join(out)


def _picks_hint_html(picked):
    n = len(picked or [])
    return f'<div class="fs-hint fs-pill-pickedhint">Вибрано: {n}</div>' if n else ""


def _title_html(label, active=False):
    """Заголовок картки редагування + НЕВИДИМНИЙ керунок стану форми:
    data-form="off" — форма спить (затемнена до першого кліку по рядку чи
    «+ Нова пігулка»), "on" — активна. CSS у studio.css ловить :has()."""
    gate = "on" if active else "off"
    if label:
        return f'<p class="fs-sec" data-form="{gate}">Редагування: {_esc(label)}</p>'
    return f'<p class="fs-sec" data-form="{gate}">Редагування: —</p>'


def _selhint_html(label):
    # рудимент: sel_hint прибрано з футера (дублював «Редагування: X» правої
    # картки); лишається тільки для _sl_selhint_html повзунків
    if label:
        return (f'<div class="fs-hint fs-pill-selhint">Обрано: '
                f'<span class="fs-pill-selname">«{_esc(label)}»</span></div>')
    return ('<div class="fs-hint fs-pill-selhint">Клікни по рядку списку, '
            'щоб обрати пігулку.</div>')


# ==== повзунки (sliders.json, дзеркало пігулок) ====

def _sl_range_html(sl):
    """Людський діапазон для колонки списку: «-2 … 2 · крок 1»."""
    return (f"{sliders._key(sl['min'])} … {sliders._key(sl['max'])}"
            f" · крок {sliders._key(sl['step'])}")


def _sl_list_html(sel_sid):
    """Таблиця слайдерів: Назва / Діапазон / Стан (класи пігулкової таблиці,
    рядки несуть data-sid — HEAD-делегація клікає їх у форму)."""
    cur = sliders.load()
    out = ['<div class="fs-pill-table fs-sl-table">',
           '<div class="fs-pill-th"><span>Назва</span><span>Діапазон</span><span>Стан</span></div>',
           '<div class="fs-pill-body">']
    if not cur:
        out.append('<div class="fs-pill-emptyrow">Повзунків ще нема. Натисни '
                   '«+ Новий повзунок», задай шкалу (мін/макс/крок), розпишись '
                   'текстами сходинок — і «Створити»: з’явиться тут і на вкладці '
                   'генерації.</div>')
    for s in cur:
        hidden = bool(s.get("hidden"))
        cls = "fs-pill-tr fs-sl-tr"
        if s["id"] == sel_sid:
            cls += " sel"
        if hidden:
            cls += " mut"
        state = "схований" if hidden else "активний"
        out.append(f'<div class="{cls}" data-sid="{_esc(s["id"])}">'
                   f'<span>{_esc(s["label"])}</span>'
                   f'<span class="mut">{_esc(_sl_range_html(s))}</span>'
                   f'<span class="fs-pill-eye{" off" if hidden else ""}" title="{state}"></span></div>')
    out.append("</div></div>")
    return "".join(out)


def _sl_count_html():
    cur = sliders.load()
    if not cur:
        return ""
    hidden_n = sum(1 for s in cur if s.get("hidden"))
    tail = f", сховано {hidden_n}" if hidden_n else ""
    return (f'<div class="fs-hint">Повзунків: {len(cur)} з '
            f'{sliders.SLIDER_POOL_SIZE}{tail}. Клік по рядку відкриває '
            'його у формі.</div>')


def _sl_selhint_html(label):
    if label:
        return (f'<div class="fs-hint fs-pill-selhint">Обрано: '
                f'<span class="fs-pill-selname">«{_esc(label)}»</span></div>')
    return ('<div class="fs-hint fs-pill-selhint">Клікни по рядку списку, '
            'щоб обрати повзунок.</div>')


def _sl_tips_html(vis):
    tips = {s["label"]: s["tip"] for s in vis if s.get("tip")}
    return ('<div id="fs-slider-tips" style="display:none" data-tips="%s"></div>'
            % _esc(json.dumps(tips, ensure_ascii=False)))


def _sl_step_ups(sl):
    """Оновлення 9 полів сходинок під конкретний слайдер (або під порожню
    форму): лейбл = фактичне значення шкали, видимість по кількості
    сходинок, value = збережений текст (порожня форма → все сховано)."""
    vals = sliders.scale_vals(sl) if sl else []
    steps = (sl or {}).get("steps") or {}
    return [gr.update(visible=True, label=f"Значення {sliders._key(vals[i])}",
                      value=str(steps.get(sliders._key(vals[i]), "")))
            if i < len(vals) else gr.update(visible=False, value="")
            for i in range(sliders.MAX_STEPS)]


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
                sort_state = gr.State("date")
                chips = gr.HTML(_chips_html(""))
                with gr.Row(elem_classes="fs-pill-searchrow"):
                    search = gr.Textbox(show_label=False, container=False, scale=1,
                                        placeholder="Пошук за назвою…",
                                        elem_classes="fs-pill-search")
                    sort_html = gr.HTML(_sort_html("date"), scale=0)
                pill_list = gr.HTML(_list_html("", None))
                pill_count = gr.HTML(_count_html())
                with gr.Group(elem_classes="fs-pill-foot"):
                    with gr.Row(elem_classes="fs-pill-pickedrow"):
                        picked_hint = gr.HTML(_picks_hint_html([]), scale=1)
                        btn_clear_picks = gr.Button("Зняти вибір", size="sm", scale=0,
                                                    visible=False,
                                                    elem_classes="fs-btn-sm")
                    with gr.Row(elem_classes="fs-pill-actions"):
                        btn_new = gr.Button("+ Нова пігулка", size="sm",
                                            elem_classes="fs-btn-sm")
                        btn_hide = gr.Button("Сховати", size="sm",
                                             elem_classes="fs-btn-sm fs-act-target")
                        btn_show = gr.Button("Показати", size="sm",
                                             elem_classes="fs-btn-sm fs-act-target")
                        btn_del = gr.Button("Видалити", size="sm",
                                            elem_classes="fs-btn-sm fs-pill-danger fs-act-target")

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

    # ==== ПОВЗУНКИ: другий workspace-ряд, дзеркало пігулкової пари карток.
    # Права картка носить fs-pill-editcard → спляча форма (:has data-form)
    # працює без нового CSS; таблиця — fs-pill-table/fs-pill-tr ====
    with gr.Row(elem_classes="fs-pill-workspace fs-sl-workspace"):
        # ---- ЛІВА КАРТКА: список повзунків ----
        with gr.Column(scale=1, elem_classes="fs-pill-leftcol"):
            with gr.Group(elem_classes="fs-card fs-pill-listcard"):
                gr.HTML('<p class="fs-sec">Повзунки промпта</p>')
                sl_list = gr.HTML(_sl_list_html(None))
                sl_count = gr.HTML(_sl_count_html())
                with gr.Group(elem_classes="fs-pill-foot"):
                    sl_sel_hint = gr.HTML(_sl_selhint_html(None))
                    with gr.Row(elem_classes="fs-pill-actions"):
                        sl_btn_new = gr.Button("+ Новий повзунок", size="sm",
                                               elem_classes="fs-btn-sm")
                        sl_btn_hide = gr.Button("Сховати / показати", size="sm",
                                                elem_classes="fs-btn-sm")
                        sl_btn_del = gr.Button("Видалити", size="sm",
                                               elem_classes="fs-btn-sm fs-pill-danger")

        # ---- ПРАВА КАРТКА: редагування повзунка ----
        with gr.Column(scale=1, elem_classes="fs-pill-rightcol"):
            with gr.Group(elem_classes="fs-card fs-pill-editcard"):
                with gr.Row(elem_classes="fs-pill-edithead"):
                    sl_title = gr.HTML(_title_html(None))
                gr.HTML('<div class="fs-hint">Обери повзунок зі списку або натисни '
                        '«+ Новий повзунок» — поля розблокуються</div>',
                        elem_classes="fs-pill-edit-hintwrap")
                sf_label = gr.Textbox(label="Назва (укр)",
                                      placeholder="Напр. «Вологість шкіри»")
                sf_cat = gr.Textbox(label="Категорія",
                                    placeholder="Необовʼязково — для списку")
                sf_tip = gr.Textbox(label="Підказка / тултіп (укр)",
                                    placeholder="Що робить повзунок — бачитиметься при наведенні")
                with gr.Row(elem_classes="fs-sl-scale-row"):
                    sf_min = gr.Number(label="Мін", value=-2)
                    sf_max = gr.Number(label="Макс", value=2)
                    sf_step = gr.Number(label="Крок", value=1)
                    sf_default = gr.Number(label="Дефолт", value=0)
                # текст сходинок: MAX_STEPS статичних полів; лейбл = фактичне
                # значення шкали (синк від мін/макс/крок), видимість по кількості
                sf_steps = [gr.Textbox(label=f"Сходинка {i + 1}", visible=False,
                                       placeholder="Англ фраза; порожньо = нічого не писати")
                            for i in range(sliders.MAX_STEPS)]
                sf_lock = gr.Textbox(label="Фраза-замок (опційно)",
                                     placeholder="Додається разом з фразою, коли значення ≠ дефолту",
                                     info="Напр. «keep face and body proportions exactly unchanged» — фіксує решту тіла")
                sf_uc = gr.Textbox(label="Negative-prompt фраза (опційно)",
                                   placeholder="Страховка на рівні дифузії при активному значенні")
                with gr.Row(elem_classes="fs-pill-savebar"):
                    sl_btn_cancel = gr.Button("Скинути", elem_classes="fs-pill-big")
                    sl_btn_save = gr.Button("Створити", elem_classes="fs-pill-big fs-pill-primary")

    edit_pid = gr.State(None)
    picked = gr.State([])   # pid з мультивибору (квадратики в таблиці)
    armed = gr.State(0.0)   # часова мітка озброєння підтвердження видалення
    st_pid_target = gr.Textbox(show_label=False, container=False,
                               elem_id="st-pid-target",
                               elem_classes="fs-q-hidden fs-pill-pid-target")
    st_row_btn = gr.Button("r", elem_id="st-row-btn", elem_classes="fs-q-hidden")
    st_filter_target = gr.Textbox(show_label=False, container=False,
                                  elem_id="st-filter-target",
                                  elem_classes="fs-q-hidden fs-pill-filter-target")
    st_filter_btn = gr.Button("f", elem_id="st-filter-btn", elem_classes="fs-q-hidden")
    st_picked_target = gr.Textbox(show_label=False, container=False,
                                  elem_id="st-picked-target",
                                  elem_classes="fs-q-hidden fs-pill-pid-target")
    st_picked_btn = gr.Button("p", elem_id="st-picked-btn", elem_classes="fs-q-hidden")
    st_sort_target = gr.Textbox(show_label=False, container=False,
                                elem_id="st-sort-target",
                                elem_classes="fs-q-hidden fs-pill-filter-target")
    st_sort_btn = gr.Button("s", elem_id="st-sort-btn", elem_classes="fs-q-hidden")

    # ---- прихована машинерія повзунків (та сама схема: рядок списку →
    # HEAD-делегація → таргет → button → хендлер) ----
    edit_sid = gr.State(None)
    sl_armed = gr.State(0.0)   # озброєння підтвердження видалення
    sl_pid_target = gr.Textbox(show_label=False, container=False,
                               elem_id="sl-pid-target",
                               elem_classes="fs-q-hidden fs-pill-pid-target")
    sl_row_btn = gr.Button("s", elem_id="sl-row-btn", elem_classes="fs-q-hidden")

    # ---- імпорт / експорт: згорнутий акордеон ----
    with gr.Accordion("Імпорт / експорт", open=False, elem_classes="fs-pill-io"):
        gr.HTML('<div class="fs-hint">Експорт — копія набору текстом: бекап або '
                'перенос на іншу машину. Імпорт ЗАМІНЮЄ весь поточний набір.</div>')
        io_text = gr.Textbox(label="JSON пігулок", lines=4,
                             placeholder="Експорт заповнить це поле; імпорт читає звідси")
        with gr.Row():
            btn_export = gr.Button("Експорт у текст", size="sm", elem_classes="fs-btn-sm")
            btn_import = gr.Button("Імпортувати (заміна)", size="sm", elem_classes="fs-btn-sm")

    # ---- імпорт / експорт повзунків ----
    with gr.Accordion("Імпорт / експорт повзунків", open=False, elem_classes="fs-pill-io"):
        gr.HTML('<div class="fs-hint">Експорт — копія набору повзунків текстом. '
                'Імпорт ЗАМІНЮЄ весь поточний набір (пресет «Розмір грудей» '
                'повернеться автоматично, якщо у файлі його не буде).</div>')
        sl_io_text = gr.Textbox(label="JSON повзунків", lines=4,
                                placeholder="Експорт заповнить це поле; імпорт читає звідси")
        with gr.Row():
            sl_btn_export = gr.Button("Експорт у текст", size="sm", elem_classes="fs-btn-sm")
            sl_btn_import = gr.Button("Імпортувати (заміна)", size="sm", elem_classes="fs-btn-sm")

    # ---- вихідні бандли (ВСІ повернення ПЛОСКІ — Gradio не розплющує списки) ----
    _slots, _heads = q["pill_slots"], q["pill_heads"]
    _core_out = ([pill_list, pill_count, chips] + _slots + _heads
                 + [q["pill_toggle"], q["pill_tips"]])
    _form_out = [f_label, f_text, f_tip, f_cat, f_group]
    _form_empty = ["", "", "", "", ""]  # сирі "": спільний update-обʼєкт на багато
    # виходів у Gradio 6.31 застосовується недетерміновано (перевірено наживо)

    # ==== бандли повзунків (теж ПЛОСКІ, свіжі gr.update на кожну позицію) ====
    _sl_pool = q["sl_pool"]
    _sl_core_out = ([sl_list, sl_count, sl_sel_hint] + _sl_pool
                    + [q["sl_toggle"], q["sl_tips"]])              # 3+12+2 = 17
    _sl_form_out = ([sf_label, sf_cat, sf_tip, sf_min, sf_max, sf_step,
                     sf_default, sf_lock, sf_uc] + sf_steps)       # 9+9 = 18
    _sl_form_empty = (["", "", "", None, None, None, None, "", ""]
                      + [gr.update(visible=False, value="")
                         for _ in range(sliders.MAX_STEPS)])

    def _refresh(filter, sel_pid, picked=None, search="", sort="date"):
        """Плоский бандл: список тут + пул головної вкладки. 3+32+32+2 = 69."""
        cur = pills.load()
        vis = pills.visible(cur)
        ups = [_list_html(filter, sel_pid, picked, search, sort), _count_html(),
               _chips_html(filter)]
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
        groups = {p["label"]: (p.get("group") or "") for p in vis}
        return ('<div id="fs-pill-tips" style="display:none" data-tips="%s" data-groups="%s"></div>'
                % (_esc(json.dumps(tips, ensure_ascii=False)),
                   _esc(json.dumps(groups, ensure_ascii=False))))

    # ---- клік по рядку списку (HEAD-делегація → таргет → цей хендлер) ----
    def _row_pick(pid, filter, picked, search, sort):
        cur = pills.load()
        p = next((x for x in cur if x["id"] == pid), None)
        if p is None:
            gr.Warning("Рядок не знайдено — список оновився?")
            return (gr.update(), *[gr.update()] * 5, gr.update(), gr.update(),
                    gr.update(), picked)
        return (gr.update(value=pid),
                gr.update(value=p["label"]), gr.update(value=p["text"]),
                gr.update(value=p.get("tip") or ""), gr.update(value=p.get("cat") or ""),
                gr.update(value=p.get("group") or ""),
                _title_html(p["label"], True),
                gr.update(value=_list_html(filter, pid, picked, search, sort)),
                gr.update(value="Оновити"),
                picked)

    # ---- фільтр-чіп ----
    def _filter_apply(cat, picked, edit_pid, search, sort):
        cat = str(cat or "")
        return (gr.update(value=cat), _chips_html(cat),
                _list_html(cat, edit_pid, picked, search, sort), picked)

    # ---- сортування (HEAD-делегація чіпів data-sort) ----
    def _sort_apply(mode, filter, picked, edit_pid, search):
        mode = str(mode or "date")
        if mode not in ("date", "alpha"):
            mode = "date"
        return mode, _sort_html(mode), _list_html(filter, edit_pid, picked, search, mode)

    def _search_apply(search, filter, picked, edit_pid, sort):
        return _list_html(filter, edit_pid, picked, search, sort)

    # ---- мультивибір: HEAD-JS зібрав pid у таргет → State ----
    def _picks_store(raw):
        ids = [s.strip() for s in str(raw or "").split(",") if s.strip()]
        return ids, _picks_hint_html(ids), gr.update(visible=bool(ids))

    def _clear_picks(edit_pid, filter, search, sort):
        return ([], _list_html(filter, edit_pid, [], search, sort),
                "", gr.update(visible=False))

    # ---- сховати/показати: ОКРЕМІ дії (перемикання на змішаному виборі
    # давало непередбачуваний результат); мультивибір якщо є, інакше обрана ----
    def _set_hidden(value):
        def _fn(pid, picked, filter, search, sort):
            targets = list(picked or []) or ([pid] if pid else [])
            if not targets:
                gr.Warning("Спершу клікни по рядку або познач пігулки квадратиками")
                return [gr.skip()] * len(_core_out) + [picked]
            cur = pills.load()
            changed = 0
            for t in targets:
                if next((p for p in cur if p["id"] == t), None) is not None:
                    cur = pills.set_hidden(cur, t, value)
                    changed += 1
            if not changed:
                gr.Warning("Пігулку не знайдено — список оновився?")
                return [gr.skip()] * len(_core_out) + [picked]
            pills.save(cur)
            gr.Info(("Сховано: %d" if value else "Повернуто в ряд: %d") % changed)
            return _refresh(filter, pid, picked, search, sort) + [picked]
        return _fn

    def _delete(pid, picked, filter, armed_now, search, sort):
        """Видалення з ПІДТВЕРДЖЕННЯМ: перший клік озброює (кнопка «Точно
        видалити (N)?»), другий протягом 10с — виконує. Таргети: мультивибір
        якщо є, інакше обрана."""
        targets = list(picked or []) or ([pid] if pid else [])
        noop = ([gr.skip()] * len(_core_out) + [gr.skip()] * 5 + [gr.skip()] * 3)
        if not targets:
            gr.Warning("Спершу клікни по рядку або познач пігулки квадратиками")
            return noop + [picked, False, gr.update(value="Видалити")]
        now = time.time()
        if not armed_now or (now - float(armed_now or 0)) > 10:
            label = (f"Точно видалити ({len(targets)})?" if len(targets) > 1
                     else "Точно видалити?")
            gr.Info(label + " Клікни ще раз протягом 10с")
            return noop + [picked, now, gr.update(value=label)]
        cur = pills.load()
        removed = 0
        for t in targets:
            try:
                cur = pills.delete(cur, t)
                removed += 1
            except ValueError:
                pass
        if not removed:
            gr.Warning("Пігулку не знайдено — список оновився?")
            return noop + [picked, False, gr.update(value="Видалити")]
        pills.save(cur)
        gr.Info(f"Видалено: {removed}")
        left = [x for x in (picked or []) if x not in targets]
        if pid in targets or not pid:
            return (_refresh(filter, None, left, search, sort) + _form_empty
                    + [_title_html(None), gr.update(value=None), gr.update(value="Створити")]
                    + [left, 0.0, gr.update(value="Видалити")])
        return (_refresh(filter, pid, left, search, sort) + [gr.skip()] * 5 + [gr.skip()] * 3
                + [left, 0.0, gr.update(value="Видалити")])

    # ---- форма ----
    def _new():
        """Нова пігулка: форма чиста, «Створити» створить запис у кінці списку.
        Підпис кнопки збереження їде разом (Створити/Оновити за наявності обраної)."""
        return None, *_form_empty, _title_html(None, True), gr.update(value="Створити")

    def _save(label, text, tip, cat, group, pid, filter, picked, search, sort):
        cur = pills.load()
        try:
            if pid and any(p["id"] == pid for p in cur):
                cur = pills.update(cur, pid, label=label, text=text, tip=tip,
                                   cat=cat, group=group)
                msg = f"«{label.strip()}» оновлено"
                sel = pid
            else:
                if any(p.get("label", "").strip().lower() == label.strip().lower()
                       for p in cur if p.get("label")):
                    gr.Warning(f"Пігулка «{label.strip()}» вже існує — створюю ще одну")
                cur = pills.add(cur, label=label, text=text, tip=tip,
                                cat=cat, group=group)
                msg = f"«{label.strip()}» додано"
                sel = cur[-1]["id"]  # додана — остання в списку
        except ValueError as e:
            gr.Warning(str(e))
            return [gr.update()] * len(_core_out) + [gr.update()] * 5 \
                + [gr.update(), gr.update(), gr.update()] + [picked]
        pills.save(cur)
        gr.Info(msg)
        return (_refresh(filter, sel, picked, search, sort) + _form_empty
                + [_title_html(label.strip(), True), gr.update(value=sel),
                   gr.update(value="Оновити")] + [picked])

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

    def _import(raw, filter, picked, search, sort):
        try:
            data = json.loads(raw or "[]")
        except (json.JSONDecodeError, TypeError) as e:
            gr.Warning(f"Некоректний JSON: {e}")
            return [gr.update()] * len(_core_out) + [gr.update()] * 5 \
                + [gr.update(), gr.update(), gr.update()] + [picked]
        cur = pills.sanitize(data if isinstance(data, list) else [])
        pills.save(cur)
        gr.Info(f"Імпортовано {len(cur)} пігулок (набір замінено)")
        alive = {p["id"] for p in cur}
        left = [x for x in (picked or []) if x in alive]
        return (_refresh(filter, None, left, search, sort) + _form_empty
                + [_title_html(None), gr.update(value=None), gr.update(value="Створити")]
                + [left])

    # ==== повзунки: хендлери (дзеркало пігулкових, плоскі повернення) ====
    def _sl_refresh(sel_sid):
        """Плоский бандл: список тут + пул головної вкладки. 3+12+2 = 17.
        value=default у слотах — свідомо як у пігулок value=False: операція
        Студії скидає позиції, персист відновиться на наступному release."""
        cur = sliders.load()
        vis = sliders.visible(cur)
        sel_label = next((s["label"] for s in cur if s["id"] == sel_sid), None)
        ups = [_sl_list_html(sel_sid), _sl_count_html(), _sl_selhint_html(sel_label)]
        plan = sliders.slots_view(cur)
        ups += [gr.update(label=plan[i]["label"], visible=plan[i]["visible"],
                          minimum=plan[i]["min"], maximum=plan[i]["max"],
                          step=plan[i]["step"], value=plan[i]["default"])
                for i in range(sliders.SLIDER_POOL_SIZE)]
        ups += [gr.update(visible=bool(vis)), gr.update(value=_sl_tips_html(vis))]
        return ups

    def _sl_row_pick(sid):
        """Клік по рядку списку (HEAD-делегація → sl-pid-target → цей хендлер)."""
        cur = sliders.load()
        s = next((x for x in cur if x["id"] == sid), None)
        if s is None:
            gr.Warning("Рядок не знайдено — список оновився?")
            return [gr.update()] * (1 + len(_sl_form_out) + 4)
        return (gr.update(value=sid),
                gr.update(value=s["label"]), gr.update(value=s.get("cat") or ""),
                gr.update(value=s.get("tip") or ""),
                gr.update(value=s["min"]), gr.update(value=s["max"]),
                gr.update(value=s["step"]), gr.update(value=s["default"]),
                gr.update(value=s.get("lock") or ""),
                gr.update(value=s.get("uc") or ""),
                *_sl_step_ups(s),
                _title_html(s["label"], True),
                gr.update(value=_sl_selhint_html(s["label"])),
                gr.update(value=_sl_list_html(sid)),
                gr.update(value="Оновити"))

    def _sl_stepsync(mn, mx, st):
        """Лейбли/видимість полів сходинок за поточною шкалою (value не чіпає —
        юзер уже щось написав). Крива шкала → усі сховані."""
        vals = sliders.scale_vals({"min": mn, "max": mx, "step": st})
        return [gr.update(visible=True, label=f"Значення {sliders._key(vals[i])}")
                if i < len(vals) else gr.update(visible=False)
                for i in range(sliders.MAX_STEPS)]

    def _sl_new():
        """Новий повзунок: форма чиста, шкала -2..2 крок 1 (дефолти полів)."""
        return (None, "", "", "", None, None, None, None, "", "",
                *_sl_step_ups(None),
                _title_html(None, True), gr.update(value="Створити"))

    def _sl_save(label, cat, tip, mn, mx, st, df, lock, uc, sid, *step_texts):
        """Створити/Оновити: сходинки збираються у steps {значення: фраза}
        за поточною шкалою; порожній текст сходинки = та сходинка нічого
        не пише. Помилка валідації → тост + повний no-op (рівно 38 виходів)."""
        cur = sliders.load()
        try:
            vals = sliders.scale_vals({"min": mn, "max": mx, "step": st})
            if not vals:
                raise ValueError(f"крива шкала: мін < макс, крок > 0, "
                                 f"не більше {sliders.MAX_STEPS} сходинок")
            steps = {sliders._key(v): str(t or "").strip()
                     for v, t in zip(vals, step_texts) if str(t or "").strip()}
            fields = dict(label=label, cat=cat, tip=tip, min=mn, max=mx,
                          step=st, default=df, steps=steps, lock=lock, uc=uc)
            if sid and any(s["id"] == sid for s in cur):
                cur = sliders.update(cur, sid, **fields)
                msg = f"«{str(label).strip()}» оновлено"
                sel = sid
            else:
                cur = sliders.add(cur, **fields)
                msg = f"«{str(label).strip()}» додано"
                sel = cur[-1]["id"]  # доданий — останній у списку
        except ValueError as e:
            gr.Warning(str(e))
            return [gr.update()] * (len(_sl_core_out) + len(_sl_form_out) + 3)
        sliders.save(cur)
        gr.Info(msg)
        return (_sl_refresh(sel) + _sl_form_empty
                + [_title_html(str(label).strip(), True), gr.update(value=sel),
                   gr.update(value="Оновити")])

    def _sl_cancel(sid):
        """Скинути: форма повертається до збереженого стану обраного.
        edit_sid НЕ в виходах (sel не міняється) — рівно 19 = outputs."""
        cur = sliders.load()
        s = next((x for x in cur if x["id"] == sid), None)
        if s is None:
            return ("", "", "", None, None, None, None, "", "",
                    *_sl_step_ups(None), _title_html(None))
        return (gr.update(value=s["label"]), gr.update(value=s.get("cat") or ""),
                gr.update(value=s.get("tip") or ""),
                gr.update(value=s["min"]), gr.update(value=s["max"]),
                gr.update(value=s["step"]), gr.update(value=s["default"]),
                gr.update(value=s.get("lock") or ""),
                gr.update(value=s.get("uc") or ""),
                *_sl_step_ups(s), _title_html(s["label"], True))

    def _sl_toggle_hidden(sid):
        """Сховати/показати обраний повзунок (око на вкладці генерації)."""
        if not sid:
            gr.Warning("Спершу клікни по рядку списку")
            return [gr.skip()] * len(_sl_core_out)
        cur = sliders.load()
        target = next((s for s in cur if s["id"] == sid), None)
        if target is None:
            gr.Warning("Повзунок не знайдено — список оновився?")
            return [gr.skip()] * len(_sl_core_out)
        cur = sliders.set_hidden(cur, sid, not target.get("hidden"))
        sliders.save(cur)
        gr.Info("Перемкнено схованість")
        return _sl_refresh(sid)

    def _sl_delete(sid, armed_now):
        """Видалення з ПІДТВЕРДЖЕННЯМ (як у пігулок): перший клік озброює,
        другий протягом 10с — виконує. Рівно 40 виходів у кожній гілці."""
        noop = ([gr.skip()] * len(_sl_core_out)
                + [gr.skip()] * len(_sl_form_out) + [gr.skip()] * 3)
        if not sid:
            gr.Warning("Спершу клікни по рядку списку")
            return noop + [gr.skip(), gr.update(value="Видалити")]
        now = time.time()
        if not armed_now or (now - float(armed_now or 0)) > 10:
            gr.Info("Точно видалити? Клікни ще раз протягом 10с")
            return noop + [now, gr.update(value="Точно видалити?")]
        cur = sliders.load()
        try:
            cur = sliders.delete(cur, sid)
        except ValueError:
            gr.Warning("Повзунок не знайдено — список оновився?")
            return noop + [gr.skip(), gr.update(value="Видалити")]
        sliders.save(cur)
        gr.Info("Видалено")
        return (_sl_refresh(None) + _sl_form_empty
                + [_title_html(None), gr.update(value=None),
                   gr.update(value="Створити"), 0.0, gr.update(value="Видалити")])

    def _sl_export():
        gr.Info("Набір у полі нижче — скопіюй і збережи")
        return gr.update(value=json.dumps(sliders.load(), ensure_ascii=False, indent=1))

    def _sl_import(raw):
        try:
            data = json.loads(raw or "[]")
        except (json.JSONDecodeError, TypeError) as e:
            gr.Warning(f"Некоректний JSON: {e}")
            return [gr.update()] * (len(_sl_core_out) + len(_sl_form_out) + 3)
        cur = sliders.sanitize(data if isinstance(data, list) else [])
        sliders.save(cur)
        gr.Info(f"Імпортовано {len(cur)} повзунків (набір замінено)")
        return (_sl_refresh(None) + _sl_form_empty
                + [_title_html(None), gr.update(value=None),
                   gr.update(value="Створити")])

    # ---- wiring (show_progress="hidden" скрізь на швидких діях — без
    # підвантажень; повільний LLM-клік «Доповнити» лишає індикатор) ----
    st_row_btn.click(_row_pick, [st_pid_target, filter_state, picked, search, sort_state],
                     [edit_pid] + _form_out + [edit_title, pill_list, btn_save, picked],
                     show_progress="hidden")
    st_filter_btn.click(_filter_apply, [st_filter_target, picked, edit_pid, search, sort_state],
                        [filter_state, chips, pill_list, picked], show_progress="hidden")
    st_picked_btn.click(_picks_store, [st_picked_target],
                        [picked, picked_hint, btn_clear_picks], show_progress="hidden")
    st_sort_btn.click(_sort_apply, [st_sort_target, filter_state, picked, edit_pid, search],
                      [sort_state, sort_html, pill_list], show_progress="hidden")
    search.input(_search_apply, [search, filter_state, picked, edit_pid, sort_state],
                 [pill_list], show_progress="hidden")
    btn_new.click(_new, None, [edit_pid] + _form_out + [edit_title, btn_save],
                  show_progress="hidden")
    btn_save.click(_save, [f_label, f_text, f_tip, f_cat, f_group, edit_pid, filter_state,
                           picked, search, sort_state],
                   _core_out + _form_out + [edit_title, edit_pid, btn_save, picked],
                   show_progress="hidden")
    btn_cancel.click(_cancel, edit_pid, _form_out + [edit_title], show_progress="hidden")
    btn_hide.click(_set_hidden(True), [edit_pid, picked, filter_state, search, sort_state],
                   _core_out + [picked], show_progress="hidden")
    btn_show.click(_set_hidden(False), [edit_pid, picked, filter_state, search, sort_state],
                   _core_out + [picked], show_progress="hidden")
    btn_del.click(_delete, [edit_pid, picked, filter_state, armed, search, sort_state],
                  _core_out + _form_out + [edit_title, edit_pid, btn_save, picked, armed, btn_del],
                  show_progress="hidden")
    btn_clear_picks.click(_clear_picks, [edit_pid, filter_state, search, sort_state],
                          [picked, pill_list, picked_hint, btn_clear_picks],
                          show_progress="hidden")
    if complete_fn is not None:
        # РУЧНИЙ тригер (blur відхилено юзером — переписував під час правок):
        # кнопка добудує порожні, заповнене не чіпає (тільки gr.update(value=...))
        btn_complete.click(_complete, [f_label, f_text, f_tip],
                           [f_label, f_text, f_tip])
    btn_export.click(_export, None, io_text, show_progress="hidden")
    btn_import.click(_import, [io_text, filter_state, picked, search, sort_state],
                     _core_out + _form_out + [edit_title, edit_pid, btn_save, picked],
                     show_progress="hidden")

    # ==== wiring повзунків ====
    for _num in (sf_min, sf_max, sf_step):
        _num.change(_sl_stepsync, [sf_min, sf_max, sf_step], sf_steps,
                    show_progress="hidden")
    sl_row_btn.click(_sl_row_pick, [sl_pid_target],
                     [edit_sid] + _sl_form_out
                     + [sl_title, sl_sel_hint, sl_list, sl_btn_save],
                     show_progress="hidden")
    sl_btn_new.click(_sl_new, None,
                     [edit_sid] + _sl_form_out + [sl_title, sl_btn_save],
                     show_progress="hidden")
    sl_btn_save.click(_sl_save,
                      [sf_label, sf_cat, sf_tip, sf_min, sf_max, sf_step,
                       sf_default, sf_lock, sf_uc, edit_sid] + sf_steps,
                      _sl_core_out + _sl_form_out + [sl_title, edit_sid, sl_btn_save],
                      show_progress="hidden")
    sl_btn_cancel.click(_sl_cancel, edit_sid, _sl_form_out + [sl_title],
                        show_progress="hidden")
    sl_btn_hide.click(_sl_toggle_hidden, [edit_sid], _sl_core_out,
                      show_progress="hidden")
    sl_btn_del.click(_sl_delete, [edit_sid, sl_armed],
                     _sl_core_out + _sl_form_out
                     + [sl_title, edit_sid, sl_btn_save, sl_armed, sl_btn_del],
                     show_progress="hidden")
    sl_btn_export.click(_sl_export, None, sl_io_text, show_progress="hidden")
    sl_btn_import.click(_sl_import, [sl_io_text],
                        _sl_core_out + _sl_form_out + [sl_title, edit_sid, sl_btn_save],
                        show_progress="hidden")
    return dict(edit_pid=edit_pid, edit_sid=edit_sid)
