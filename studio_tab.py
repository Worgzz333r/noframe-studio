"""Вкладка «Студія» v9 — верстка за новим макетом (Claude Design «Студія — макет:
Пігулки та Повзунки»): лічильник у шапці картки, під-вкладки-сегмент, футер
«Нова пігулка» + 3 дії в ряд, «Доповнити» в рядку підпису, сходинки повзунка
як «значення | фраза». Логіка і дата-шар — як у v8:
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


def _list_html(filter, sel_pid, picked=None, sort="date"):
    """Таблиця списку: [квадратик/вибрати-все] Назва / Категорія / [око].
    Селект — .sel, позначені на масову дію — .fs-picked (квадратик по ховеру
    рядка, клік ловить HEAD-JS і НЕ відкриває рядок). filter — категорія або
    ""; sort — date (порядок створення) | alpha."""
    cur = pills.load()
    picked = set(picked or [])
    rows = [p for p in cur if not filter or p.get("cat", "") == filter]
    if sort == "alpha":
        rows = sorted(rows, key=lambda p: p.get("label", "").lower())
    # всі видимі рядки позначені → квадратик «вибрати все» сам показує галочку
    all_picked = bool(rows) and all(p["id"] in picked for p in rows)
    # шапка таблиці завжди видима; при 0 рядків підказка живе всередині таблиці
    out = ['<div class="fs-pill-table">',
           '<div class="fs-pill-th">'
           f'<span class="fs-pill-pick fs-pill-pick-all{" fs-all" if all_picked else ""}" title="Вибрати все / зняти все"></span>'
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
            state = "Показати" if hidden else "Сховати"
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
    tail = f" · сховано {hidden_n}" if hidden_n else ""
    # живе в шапці картки праворуч від заголовка: «7 з 32 · сховано 1»
    return f'<div class="fs-hint fs-cnt">{len(cur)} з {pills.POOL_SIZE}{tail}</div>'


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


def _sl_list_html(sel_sid, picked=None, sort="date"):
    """Таблиця повзунків — ІДЕНТИЧНА пігулковій: [квадратик/вибрати-все]
    Назва / Категорія / [око]. Селект — .sel, позначені — .fs-picked (квадратик
    по ховеру, HEAD-JS, клік не відкриває рядок). sort — date | alpha."""
    cur = sliders.load()
    picked = set(picked or [])
    rows = cur
    if sort == "alpha":
        rows = sorted(cur, key=lambda s: s.get("label", "").lower())
    # всі видимі рядки позначені → квадратик «вибрати все» сам показує галочку
    all_picked = bool(rows) and all(s["id"] in picked for s in rows)
    out = ['<div class="fs-pill-table fs-sl-table">',
           '<div class="fs-pill-th">'
           f'<span class="fs-pill-pick fs-pill-pick-all{" fs-all" if all_picked else ""}" title="Вибрати все / зняти все"></span>'
           '<span>Назва</span><span>Категорія</span><span></span></div>',
           '<div class="fs-pill-body">']
    if not cur:
        out.append('<div class="fs-pill-emptyrow">Повзунків ще нема. Натисни '
                   '«+ Новий повзунок», задай шкалу (мін/макс/крок), розпишись '
                   'текстами сходинок — і «Створити»: з’явиться тут і на вкладці '
                   'генерації.</div>')
    for s in rows:
        hidden = bool(s.get("hidden"))
        cls = "fs-pill-tr fs-sl-tr"
        if s["id"] == sel_sid:
            cls += " sel"
        if s["id"] in picked:
            cls += " fs-picked"
        if hidden:
            cls += " mut"
        state = "Показати" if hidden else "Сховати"
        out.append(f'<div class="{cls}" data-sid="{_esc(s["id"])}">'
                   f'<span class="fs-pill-pick"></span>'
                   f'<span>{_esc(s["label"])}</span>'
                   f'<span class="mut">{_esc(s.get("cat") or "—")}</span>'
                   f'<span class="fs-pill-eye{" off" if hidden else ""}" title="{state}"></span></div>')
    out.append("</div></div>")
    return "".join(out)


def _sl_count_html():
    cur = sliders.load()
    if not cur:
        return ""
    hidden_n = sum(1 for s in cur if s.get("hidden"))
    tail = f" · сховано {hidden_n}" if hidden_n else ""
    return (f'<div class="fs-hint fs-cnt">{len(cur)} з '
            f'{sliders.SLIDER_POOL_SIZE}{tail}</div>')


def _sl_selhint_html(label):
    # рудимент (sel_hint прибрано з футерів обох списків)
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
    # лейбл = ЛИШЕ значення шкали («-2»): CSS (.fs-sl-step) малює його як
    # плашку ліворуч від поля, як у макеті
    return [gr.update(visible=True, label=sliders._key(vals[i]),
                      value=str(steps.get(sliders._key(vals[i]), "")))
            if i < len(vals) else gr.update(visible=False, value="")
            for i in range(sliders.MAX_STEPS)]


def build_studio_tab(q, complete_fn=None):
    """Малює вкладку Студія за мокапом; q — словник build_qwen_tab
    (пул слотів головної вкладки оновлюється після кожної операції);
    complete_fn — enhancer.complete_pill (кнопка «Доповнити» добудує порожні)."""
    # ---- під-вкладки Студії: чіпи-перемикачі (HEAD-JS ховає/показує
    # workspace-ряди через класи на body) ----
    gr.HTML('<div class="fs-subtabs">'
            '<button type="button" class="fs-subtab on" data-subtab="pills">Пігулки</button>'
            '<button type="button" class="fs-subtab" data-subtab="sl">Повзунки</button>'
            '</div>')
    with gr.Row(elem_classes="fs-pill-workspace"):
        # ---- ЛІВА КАРТКА: список ----
        with gr.Column(scale=1, elem_classes="fs-pill-leftcol"):
            with gr.Group(elem_classes="fs-card fs-pill-listcard"):
                # шапка картки: заголовок ліворуч, лічильник праворуч (макет)
                with gr.Row(elem_classes="fs-pill-listhead"):
                    gr.HTML('<p class="fs-sec">Пігулки промпта</p>')
                    pill_count = gr.HTML(_count_html())
                filter_state = gr.State("")
                sort_state = gr.State("date")
                chips = gr.HTML(_chips_html(""))
                # тулбар всередині каркасу таблиці: чіпи сортування (пошук
                # прибрано до запиту юзера); .on чіпів перемикає HEAD-JS
                # локально, серверу йде delegation через st-sort-target/btn
                with gr.Group(elem_classes="fs-pill-tablewrap"):
                    gr.HTML('<div class="fs-pill-toolbar">' + _sort_html("date") + '</div>')
                    pill_list = gr.HTML(_list_html("", None))
                with gr.Group(elem_classes="fs-pill-foot"):
                    with gr.Row(elem_classes="fs-pill-pickedrow"):
                        picked_hint = gr.HTML(_picks_hint_html([]), scale=1)
                        # «Зняти вибір» — текстове посилання (fs-pill-lnk), не пілюля
                        btn_clear_picks = gr.Button("Зняти вибір", size="sm", scale=0,
                                                    visible=False,
                                                    elem_classes="fs-btn-sm fs-pill-lnk")
                    # «Нова пігулка» — окрема кнопка на всю ширину з плюсом (CSS-іконка)
                    btn_new = gr.Button("Нова пігулка", size="sm",
                                        elem_classes="fs-btn-sm fs-pill-newbtn fs-ico fs-ico-plus")
                    with gr.Row(elem_classes="fs-pill-actions"):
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
                f_label = gr.Textbox(label="Назва (укр)", elem_classes="fs-pill-line",
                                     placeholder="Напиши назву або просто суть")
                f_text = gr.Textbox(label="Сніпет (піде в промпт)", lines=2,
                                    placeholder="Англ фрагмент промпта — можна лишити порожнім, «Доповнити» запише")
                with gr.Row(elem_classes="fs-pill-completerow"):
                    f_tip = gr.Textbox(label="Опис / тултіп (укр)", elem_classes="fs-pill-line",
                                       placeholder="Опиши вигляд своїми словами — це стане тултіпом, решту добуде модель")
                    # CSS виносить кнопку в рядок підпису поля (праворуч), з іскрою
                    btn_complete = gr.Button("Доповнити", size="sm", scale=0,
                                             elem_classes="fs-btn-sm fs-ico fs-ico-sparkle")
                f_cat = gr.Textbox(label="Категорія", elem_classes="fs-pill-line",
                                   placeholder="Необовʼязково — для групування у списку")
                f_group = gr.Textbox(label="Група взаємовиключності (опційно)", elem_classes="fs-pill-line",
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
                with gr.Row(elem_classes="fs-pill-listhead"):
                    gr.HTML('<p class="fs-sec">Повзунки промпта</p>')
                    sl_count = gr.HTML(_sl_count_html())
                sl_sort_state = gr.State("date")
                with gr.Group(elem_classes="fs-pill-tablewrap"):
                    gr.HTML('<div class="fs-pill-toolbar">' + _sort_html("date") + '</div>')
                    sl_list = gr.HTML(_sl_list_html(None))
                with gr.Group(elem_classes="fs-pill-foot"):
                    with gr.Row(elem_classes="fs-pill-pickedrow"):
                        sl_picked_hint = gr.HTML(_picks_hint_html([]), scale=1)
                        sl_btn_clear_picks = gr.Button("Зняти вибір", size="sm", scale=0,
                                                       visible=False,
                                                       elem_classes="fs-btn-sm fs-pill-lnk")
                    sl_btn_new = gr.Button("Новий повзунок", size="sm",
                                           elem_classes="fs-btn-sm fs-pill-newbtn fs-ico fs-ico-plus")
                    with gr.Row(elem_classes="fs-pill-actions"):
                        sl_btn_del = gr.Button("Видалити", size="sm",
                                               elem_classes="fs-btn-sm fs-pill-danger fs-act-target")

        # ---- ПРАВА КАРТКА: редагування повзунка ----
        with gr.Column(scale=1, elem_classes="fs-pill-rightcol"):
            with gr.Group(elem_classes="fs-card fs-pill-editcard"):
                with gr.Row(elem_classes="fs-pill-edithead"):
                    sl_title = gr.HTML(_title_html(None))
                gr.HTML('<div class="fs-hint">Обери повзунок зі списку або натисни '
                        '«+ Новий повзунок» — поля розблокуються</div>',
                        elem_classes="fs-pill-edit-hintwrap")
                sf_label = gr.Textbox(label="Назва (укр)", elem_classes="fs-pill-line",
                                      placeholder="Напр. «Вологість шкіри»")
                sf_cat = gr.Textbox(label="Категорія", elem_classes="fs-pill-line",
                                    placeholder="Необовʼязково — для списку")
                sf_tip = gr.Textbox(label="Підказка / тултіп (укр)", elem_classes="fs-pill-line",
                                    placeholder="Що робить повзунок — бачитиметься при наведенні")
                with gr.Row(elem_classes="fs-sl-scale-row"):
                    sf_min = gr.Number(label="Мін", value=-2)
                    sf_max = gr.Number(label="Макс", value=2)
                    sf_step = gr.Number(label="Крок", value=1)
                    sf_default = gr.Number(label="Дефолт", value=0)
                # текст сходинок: MAX_STEPS статичних полів; лейбл = фактичне
                # значення шкали (синк від мін/макс/крок), видимість по кількості.
                # Макет: «Фрази сходинок» + рядки «[значення] [фраза]» — лейбл поля
                # CSS (.fs-sl-step) малює плашкою ліворуч; заголовок ховається,
                # коли жодної сходинки не видно (спляча форма / крива шкала)
                with gr.Group(elem_classes="fs-sl-steps"):
                    gr.HTML('<p class="fs-sl-steps-t">Фрази сходинок</p>')
                    sf_steps = [gr.Textbox(label=f"{i + 1}", visible=False,
                                           elem_classes="fs-sl-step",
                                           placeholder="Англ фраза; порожньо = нічого не писати")
                                for i in range(sliders.MAX_STEPS)]
                sf_lock = gr.Textbox(label="Фраза-замок (опційно)", elem_classes="fs-pill-line",
                                     placeholder="Додається разом з фразою, коли значення ≠ дефолту",
                                     info="Напр. «keep face and body proportions exactly unchanged»")
                sf_uc = gr.Textbox(label="Negative-prompt фраза (опційно)", elem_classes="fs-pill-line",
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
    st_eye_target = gr.Textbox(show_label=False, container=False,
                               elem_id="st-eye-target",
                               elem_classes="fs-q-hidden fs-pill-pid-target")
    st_eye_btn = gr.Button("e", elem_id="st-eye-btn", elem_classes="fs-q-hidden")
    st_sort_target = gr.Textbox(show_label=False, container=False,
                                elem_id="st-sort-target",
                                elem_classes="fs-q-hidden fs-pill-filter-target")
    st_sort_btn = gr.Button("s", elem_id="st-sort-btn", elem_classes="fs-q-hidden")

    # ---- прихована машинерія повзунків (та сама схема: рядок списку →
    # HEAD-делегація → таргет → button → хендлер) ----
    edit_sid = gr.State(None)
    sl_picked = gr.State([])   # sid з мультивибору (квадратики в таблиці)
    sl_armed = gr.State(0.0)   # озброєння підтвердження видалення
    sl_pid_target = gr.Textbox(show_label=False, container=False,
                               elem_id="sl-pid-target",
                               elem_classes="fs-q-hidden fs-pill-pid-target")
    sl_row_btn = gr.Button("s", elem_id="sl-row-btn", elem_classes="fs-q-hidden")
    sl_picked_target = gr.Textbox(show_label=False, container=False,
                                  elem_id="sl-picked-target",
                                  elem_classes="fs-q-hidden fs-pill-pid-target")
    sl_picked_btn = gr.Button("p", elem_id="sl-picked-btn", elem_classes="fs-q-hidden")
    sl_eye_target = gr.Textbox(show_label=False, container=False,
                               elem_id="sl-eye-target",
                               elem_classes="fs-q-hidden fs-pill-pid-target")
    sl_eye_btn = gr.Button("e", elem_id="sl-eye-btn", elem_classes="fs-q-hidden")
    sl_sort_target = gr.Textbox(show_label=False, container=False,
                                elem_id="sl-sort-target",
                                elem_classes="fs-q-hidden fs-pill-filter-target")
    sl_sort_btn = gr.Button("t", elem_id="sl-sort-btn", elem_classes="fs-q-hidden")

    # ---- імпорт / експорт: СПІЛЬНИЙ (пігулки + повзунки одним файлом;
    # імпорт розуміє і спільний JSON, і старі окремі — замінює лише те,
    # що у файлі є) ----
    with gr.Accordion("Імпорт / експорт (пігулки + повзунки)", open=False,
                      elem_classes="fs-pill-io"):
        gr.HTML('<div class="fs-hint">Експорт — повна копія набору (пігулки + '
                'повзунки) одним JSON: бекап або перенос на іншу машину. Імпорт '
                'розуміє і спільний файл, і старі окремі — замінює лише те, що в '
                'ньому є (пресет «Розмір грудей» повернеться автоматично, якщо '
                'повзунків у файлі не буде).</div>')
        io_text = gr.Textbox(label="JSON пігулок і повзунків", lines=5,
                             placeholder="Експорт заповнить це поле; імпорт читає звідси")
        with gr.Row():
            btn_export = gr.Button("Експорт у текст", size="sm", elem_classes="fs-btn-sm")
            btn_import = gr.Button("Імпортувати (заміна)", size="sm", elem_classes="fs-btn-sm")

    # ---- вихідні бандли (ВСІ повернення ПЛОСКІ — Gradio не розплющує списки) ----
    _slots, _heads = q["pill_slots"], q["pill_heads"]
    _core_out = ([pill_list, pill_count, chips] + _slots + _heads
                 + [q["pill_toggle"], q["pill_tips"]])
    _form_out = [f_label, f_text, f_tip, f_cat, f_group]
    _form_empty = ["", "", "", "", ""]  # сирі "": спільний update-обʼєкт на багато
    # виходів у Gradio 6.31 застосовується недетерміновано (перевірено наживо)

    # ==== бандли повзунків (теж ПЛОСКІ, свіжі gr.update на кожну позицію) ====
    _sl_pool = q["sl_pool"]
    _sl_core_out = ([sl_list, sl_count] + _sl_pool
                    + [q["sl_toggle"], q["sl_tips"]])              # 2+12+2 = 16
    _sl_form_out = ([sf_label, sf_cat, sf_tip, sf_min, sf_max, sf_step,
                     sf_default, sf_lock, sf_uc] + sf_steps)       # 9+9 = 18
    _sl_form_empty = (["", "", "", None, None, None, None, "", ""]
                      + [gr.update(visible=False, value="")
                         for _ in range(sliders.MAX_STEPS)])

    def _refresh(filter, sel_pid, picked=None, sort="date"):
        """Плоский бандл: список тут + пул головної вкладки. 3+32+32+2 = 69."""
        cur = pills.load()
        vis = pills.visible(cur)
        ups = [_list_html(filter, sel_pid, picked, sort), _count_html(),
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
    def _row_pick(pid, filter, picked, sort):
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
                gr.update(value=_list_html(filter, pid, picked, sort)),
                gr.update(value="Оновити"),
                picked)

    # ---- фільтр-чіп ----
    def _filter_apply(cat, picked, edit_pid, sort):
        cat = str(cat or "")
        return (gr.update(value=cat), _chips_html(cat),
                _list_html(cat, edit_pid, picked, sort), picked)

    # ---- сортування (HEAD-делегація чіпів data-sort; .on перемкнув JS) ----
    def _sort_apply(mode, filter, picked, edit_pid):
        mode = str(mode or "date")
        if mode not in ("date", "alpha"):
            mode = "date"
        return mode, _list_html(filter, edit_pid, picked, mode)

    # ---- мультивибір: HEAD-JS зібрав pid у таргет → State ----
    def _picks_store(raw):
        ids = [s.strip() for s in str(raw or "").split(",") if s.strip()]
        return ids, _picks_hint_html(ids), gr.update(visible=bool(ids))

    def _clear_picks(edit_pid, filter, sort):
        return ([], _list_html(filter, edit_pid, [], sort),
                "", gr.update(visible=False))

    # ---- око в рядку: клік перемикає приховування одного рядка (без тостів) ----
    def _eye_toggle(pid, picked, filter, sort):
        cur = pills.load()
        p = next((x for x in cur if x["id"] == pid), None)
        if p is None:
            gr.Warning("Пігулку не знайдено — список оновився?")
            return [gr.skip()] * len(_core_out)
        cur = pills.set_hidden(cur, pid, not p.get("hidden"))
        pills.save(cur)
        return _refresh(filter, pid, picked, sort)

    def _delete(pid, picked, filter, armed_now, sort):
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
            return (_refresh(filter, None, left, sort) + _form_empty
                    + [_title_html(None), gr.update(value=None), gr.update(value="Створити")]
                    + [left, 0.0, gr.update(value="Видалити")])
        return (_refresh(filter, pid, left, sort) + [gr.skip()] * 5 + [gr.skip()] * 3
                + [left, 0.0, gr.update(value="Видалити")])

    # ---- форма ----
    def _new():
        """Нова пігулка: форма чиста, «Створити» створить запис у кінці списку.
        Підпис кнопки збереження їде разом (Створити/Оновити за наявності обраної)."""
        return None, *_form_empty, _title_html(None, True), gr.update(value="Створити")

    def _save(label, text, tip, cat, group, pid, filter, picked, sort):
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
        return (_refresh(filter, sel, picked, sort) + _form_empty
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
        """Спільний експорт: пігулки + повзунки одним JSON."""
        gr.Info("Набір у полі нижче — скопіюй і збережи")
        return gr.update(value=json.dumps(
            {"pills": pills.load(), "sliders": sliders.load()},
            ensure_ascii=False, indent=1))

    def _import(raw, filter, picked, sort):
        """Спільний імпорт: {"pills": [...], "sliders": [...]} — замінює лише
        ті набори, що є у файлі; старий формат (список = тільки пігулки)
        теж розуміє. Сторона, якої у файлі нема — no-op (без ре-рендера)."""
        noop_pills = ([gr.update()] * len(_core_out) + [gr.update()] * len(_form_out)
                      + [gr.update()] * 3)
        noop_sl = ([gr.update()] * len(_sl_core_out) + [gr.update()] * len(_sl_form_out)
                   + [gr.update()] * 3)
        try:
            data = json.loads(raw or "")
        except (json.JSONDecodeError, TypeError) as e:
            gr.Warning(f"Некоректний JSON: {e}")
            return noop_pills + [picked] + noop_sl
        pills_part, sl_part = None, None
        if isinstance(data, dict):
            if "pills" in data:
                pills_part = data["pills"]
            if "sliders" in data:
                sl_part = data["sliders"]
            if pills_part is None and sl_part is None:
                gr.Warning("У файлі нема ні «pills», ні «sliders»")
                return noop_pills + [picked] + noop_sl
        elif isinstance(data, list):
            pills_part = data  # легаси: старий експорт — тільки пігулки
        else:
            gr.Warning("Незрозумілий формат — очікую список або обʼєкт")
            return noop_pills + [picked] + noop_sl
        out_pills, out_sl = noop_pills, noop_sl
        msg = []
        left = picked
        if pills_part is not None:
            cur = pills.sanitize(pills_part if isinstance(pills_part, list) else [])
            pills.save(cur)
            alive = {p["id"] for p in cur}
            left = [x for x in (picked or []) if x in alive]
            msg.append(f"пігулок {len(cur)}")
            out_pills = (_refresh(filter, None, left, sort) + _form_empty
                         + [_title_html(None), gr.update(value=None),
                            gr.update(value="Створити")] + [left])
        if sl_part is not None:
            scur = sliders.sanitize(sl_part if isinstance(sl_part, list) else [])
            sliders.save(scur)
            msg.append(f"повзунків {len(scur)}")
            out_sl = (_sl_refresh(None) + _sl_form_empty
                      + [_title_html(None), gr.update(value=None),
                         gr.update(value="Створити")])
        gr.Info("Імпортовано: " + ", ".join(msg))
        return out_pills + [left] + out_sl

    # ==== повзунки: хендлери (дзеркало пігулкових, плоскі повернення) ====
    def _sl_refresh(sel_sid, picked=None, sort="date"):
        """Плоский бандл: список тут + пул головної вкладки. 2+12+2 = 16.
        value=default у слотах — свідомо як у пігулок value=False: операція
        Студії скидає позиції, персист відновиться на наступному release."""
        cur = sliders.load()
        vis = sliders.visible(cur)
        ups = [_sl_list_html(sel_sid, picked, sort), _sl_count_html()]
        plan = sliders.slots_view(cur)
        ups += [gr.update(label=plan[i]["label"], visible=plan[i]["visible"],
                          minimum=plan[i]["min"], maximum=plan[i]["max"],
                          step=plan[i]["step"], value=plan[i]["default"])
                for i in range(sliders.SLIDER_POOL_SIZE)]
        ups += [gr.update(visible=bool(vis)), gr.update(value=_sl_tips_html(vis))]
        return ups

    def _sl_row_pick(sid, sl_picked, sort):
        """Клік по рядку списку (HEAD-делегація → sl-pid-target → цей хендлер)."""
        cur = sliders.load()
        s = next((x for x in cur if x["id"] == sid), None)
        if s is None:
            gr.Warning("Рядок не знайдено — список оновився?")
            return ([gr.update()] * (1 + len(_sl_form_out) + 3) + [sl_picked])
        return (gr.update(value=sid),
                gr.update(value=s["label"]), gr.update(value=s.get("cat") or ""),
                gr.update(value=s.get("tip") or ""),
                gr.update(value=s["min"]), gr.update(value=s["max"]),
                gr.update(value=s["step"]), gr.update(value=s["default"]),
                gr.update(value=s.get("lock") or ""),
                gr.update(value=s.get("uc") or ""),
                *_sl_step_ups(s),
                _title_html(s["label"], True),
                gr.update(value=_sl_list_html(sid, sl_picked, sort)),
                gr.update(value="Оновити"),
                sl_picked)

    def _sl_stepsync(mn, mx, st):
        """Лейбли/видимість полів сходинок за поточною шкалою (value не чіпає —
        юзер уже щось написав). Крива шкала → усі сховані."""
        vals = sliders.scale_vals({"min": mn, "max": mx, "step": st})
        return [gr.update(visible=True, label=sliders._key(vals[i]))
                if i < len(vals) else gr.update(visible=False)
                for i in range(sliders.MAX_STEPS)]

    def _sl_new():
        """Новий повзунок: форма чиста, шкала -2..2 крок 1 (дефолти полів)."""
        return (None, "", "", "", None, None, None, None, "", "",
                *_sl_step_ups(None),
                _title_html(None, True), gr.update(value="Створити"))

    def _sl_save(sl_picked, sort, label, cat, tip, mn, mx, st, df, lock, uc, sid, *step_texts):
        """Створити/Оновити: сходинки збираються у steps {значення: фраза}
        за поточною шкалою; порожній текст сходинки = та сходинка нічого
        не пише. sl_picked/sort першими — щоб список перерендерився з
        позначками. Помилка валідації → тост + повний no-op."""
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
        return (_sl_refresh(sel, sl_picked, sort) + _sl_form_empty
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

    # ---- сховати/показати повзунки: ОКРЕМІ дії, мультивибір якщо є ----
    # ---- око в рядку повзунка: перемикання приховування одного рядка ----
    def _sl_eye_toggle(sid, sl_picked, sort):
        cur = sliders.load()
        s = next((x for x in cur if x["id"] == sid), None)
        if s is None:
            gr.Warning("Повзунок не знайдено — список оновився?")
            return [gr.skip()] * len(_sl_core_out)
        cur = sliders.set_hidden(cur, sid, not s.get("hidden"))
        sliders.save(cur)
        return _sl_refresh(sid, sl_picked, sort)

    # ---- мультивибір/сортування повзунків ----
    def _sl_picks_store(raw):
        ids = [s.strip() for s in str(raw or "").split(",") if s.strip()]
        return ids, _picks_hint_html(ids), gr.update(visible=bool(ids))

    def _sl_clear_picks(edit_sid, sort):
        return ([], _sl_list_html(edit_sid, [], sort),
                "", gr.update(visible=False))

    def _sl_sort_apply(mode, edit_sid, sl_picked):
        mode = str(mode or "date")
        if mode not in ("date", "alpha"):
            mode = "date"
        return mode, _sl_list_html(edit_sid, sl_picked, mode)

    def _sl_delete(sid, sl_picked, armed_now, sort):
        """Видалення з ПІДТВЕРДЖЕННЯМ (як у пігулок): перший клік озброює,
        другий протягом 10с — виконує. Таргети: мультивибір якщо є, інакше
        обраний. Рівно 40 виходів у кожній гілці."""
        targets = list(sl_picked or []) or ([sid] if sid else [])
        noop = ([gr.skip()] * len(_sl_core_out)
                + [gr.skip()] * len(_sl_form_out) + [gr.skip()] * 3)
        if not targets:
            gr.Warning("Спершу клікни по рядку або познач повзунки квадратиками")
            return noop + [sl_picked, False, gr.update(value="Видалити")]
        now = time.time()
        if not armed_now or (now - float(armed_now or 0)) > 10:
            label = (f"Точно видалити ({len(targets)})?" if len(targets) > 1
                     else "Точно видалити?")
            gr.Info(label + " Клікни ще раз протягом 10с")
            return noop + [sl_picked, now, gr.update(value=label)]
        cur = sliders.load()
        removed = 0
        for t in targets:
            try:
                cur = sliders.delete(cur, t)
                removed += 1
            except ValueError:
                pass
        if not removed:
            gr.Warning("Повзунок не знайдено — список оновився?")
            return noop + [sl_picked, False, gr.update(value="Видалити")]
        sliders.save(cur)
        gr.Info(f"Видалено: {removed}")
        left = [x for x in (sl_picked or []) if x not in targets]
        if sid in targets or not sid:
            return (_sl_refresh(None, left, sort) + _sl_form_empty
                    + [_title_html(None), gr.update(value=None),
                       gr.update(value="Створити"), left, 0.0,
                       gr.update(value="Видалити")])
        return (_sl_refresh(sid, left, sort) + [gr.skip()] * len(_sl_form_out)
                + [gr.skip()] * 3 + [left, 0.0, gr.update(value="Видалити")])

    # ---- wiring (show_progress="hidden" скрізь на швидких діях — без
    # підвантажень; повільний LLM-клік «Доповнити» лишає індикатор) ----
    st_row_btn.click(_row_pick, [st_pid_target, filter_state, picked, sort_state],
                     [edit_pid] + _form_out + [edit_title, pill_list, btn_save, picked],
                     show_progress="hidden")
    st_filter_btn.click(_filter_apply, [st_filter_target, picked, edit_pid, sort_state],
                        [filter_state, chips, pill_list, picked], show_progress="hidden")
    st_picked_btn.click(_picks_store, [st_picked_target],
                        [picked, picked_hint, btn_clear_picks], show_progress="hidden")
    st_sort_btn.click(_sort_apply, [st_sort_target, filter_state, picked, edit_pid],
                      [sort_state, pill_list], show_progress="hidden")
    btn_new.click(_new, None, [edit_pid] + _form_out + [edit_title, btn_save],
                  show_progress="hidden")
    btn_save.click(_save, [f_label, f_text, f_tip, f_cat, f_group, edit_pid, filter_state,
                           picked, sort_state],
                   _core_out + _form_out + [edit_title, edit_pid, btn_save, picked],
                   show_progress="hidden")
    btn_cancel.click(_cancel, edit_pid, _form_out + [edit_title], show_progress="hidden")
    st_eye_btn.click(_eye_toggle, [st_eye_target, picked, filter_state, sort_state],
                     _core_out, show_progress="hidden")
    btn_del.click(_delete, [edit_pid, picked, filter_state, armed, sort_state],
                  _core_out + _form_out + [edit_title, edit_pid, btn_save, picked, armed, btn_del],
                  show_progress="hidden")
    btn_clear_picks.click(_clear_picks, [edit_pid, filter_state, sort_state],
                          [picked, pill_list, picked_hint, btn_clear_picks],
                          show_progress="hidden")
    if complete_fn is not None:
        # РУЧНИЙ тригер (blur відхилено юзером — переписував під час правок):
        # кнопка добудує порожні, заповнене не чіпає (тільки gr.update(value=...))
        btn_complete.click(_complete, [f_label, f_text, f_tip],
                           [f_label, f_text, f_tip])
    btn_export.click(_export, None, io_text, show_progress="hidden")
    btn_import.click(_import, [io_text, filter_state, picked, sort_state],
                     _core_out + _form_out + [edit_title, edit_pid, btn_save, picked]
                     + _sl_core_out + _sl_form_out
                     + [sl_title, edit_sid, sl_btn_save],
                     show_progress="hidden")

    # ==== wiring повзунків ====
    for _num in (sf_min, sf_max, sf_step):
        _num.change(_sl_stepsync, [sf_min, sf_max, sf_step], sf_steps,
                    show_progress="hidden")
    sl_row_btn.click(_sl_row_pick, [sl_pid_target, sl_picked, sl_sort_state],
                     [edit_sid] + _sl_form_out
                     + [sl_title, sl_list, sl_btn_save, sl_picked],
                     show_progress="hidden")
    sl_picked_btn.click(_sl_picks_store, [sl_picked_target],
                        [sl_picked, sl_picked_hint, sl_btn_clear_picks],
                        show_progress="hidden")
    sl_sort_btn.click(_sl_sort_apply, [sl_sort_target, edit_sid, sl_picked],
                      [sl_sort_state, sl_list], show_progress="hidden")
    sl_btn_new.click(_sl_new, None,
                     [edit_sid] + _sl_form_out + [sl_title, sl_btn_save],
                     show_progress="hidden")
    sl_btn_save.click(_sl_save,
                      [sl_picked, sl_sort_state] +
                      [sf_label, sf_cat, sf_tip, sf_min, sf_max, sf_step,
                       sf_default, sf_lock, sf_uc, edit_sid] + sf_steps,
                      _sl_core_out + _sl_form_out + [sl_title, edit_sid, sl_btn_save],
                      show_progress="hidden")
    sl_btn_cancel.click(_sl_cancel, edit_sid, _sl_form_out + [sl_title],
                        show_progress="hidden")
    sl_eye_btn.click(_sl_eye_toggle, [sl_eye_target, sl_picked, sl_sort_state],
                     _sl_core_out, show_progress="hidden")
    sl_btn_del.click(_sl_delete, [edit_sid, sl_picked, sl_armed, sl_sort_state],
                     _sl_core_out + _sl_form_out
                     + [sl_title, edit_sid, sl_btn_save, sl_picked, sl_armed, sl_btn_del],
                     show_progress="hidden")
    sl_btn_clear_picks.click(_sl_clear_picks, [edit_sid, sl_sort_state],
                             [sl_picked, sl_list, sl_picked_hint, sl_btn_clear_picks],
                             show_progress="hidden")
    return dict(edit_pid=edit_pid, edit_sid=edit_sid)
