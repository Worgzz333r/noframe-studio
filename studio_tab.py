"""Вкладка «Студія»: керування пігулками промпта (CRUD) + заготовка пресетів.
Пігулки — дані pills.json (pills.py), тут тільки UI. Після кожної операції
оновлюється і ряд пігулок на головній вкладці — компоненти пулу приходять
у q-словнику build_qwen_tab. Перемикання вкладки «Керувати пігулками»
робить HEAD-скрипт (клас .fs-pill-manage)."""
import html
import json

import gradio as gr
import pills


def _esc(text):
    return html.escape(str(text), quote=True)


def _count_html():
    cur = pills.load()
    if not cur:
        return ("<div class='fs-hint'>Пігулок ще нема. Заповни форму внизу і натисни "
                "«Зберегти» — перша пігулка з'явиться на вкладці генерації.</div>")
    hidden_n = sum(1 for p in cur if p.get("hidden"))
    tail = f", сховано {hidden_n}" if hidden_n else ""
    return (f"<div class='fs-hint'>Пігулок: {len(cur)} з {pills.POOL_SIZE}{tail}. "
            "Клік по рядку — відкрити у формі нижче.</div>")


def _tips_html(vis):
    tips = {p["label"]: p["tip"] for p in vis if p.get("tip")}
    return ('<div id="fs-pill-tips" style="display:none" data-tips="%s"></div>'
            % _esc(json.dumps(tips, ensure_ascii=False)))


def _samples():
    return [[p["label"], p["text"], p.get("cat") or "—",
             p.get("group") or "—",
             "схована" if p.get("hidden") else "активна"] for p in pills.load()]


def build_studio_tab(q, expand_fn=None):
    """Малює вкладку Студія; q — словник build_qwen_tab (для оновлення пулу
    слотів головної вкладки після кожної операції); expand_fn — enhancer
    .expand_snippet («Розгорнути»: укр опис → англ сніпет)."""
    gr.HTML('<p class="fs-sec">Пігулки промпта</p>')
    gr.HTML('<div class="fs-hint">Перемикачі-додатки, які домальовуються у фінальний '
            'промпт при генерації. Назва — українською (текст на чіпі), сніпет — '
            'англійською (йде в модель). Пігулки однієї групи взаємовиключні: '
            'активна максимум одна.</div>')
    dataset = gr.Dataset(
        # visible=False на шаблонах: Gradio 6.31 малює компоненти-колонки
        # як порожні «Textbox» над таблицею (дефолтна поведінка, не наш CSS —
        # перевірено на чистому репро); visible=False прибирає їх з DOM,
        # таблиця і кліки по рядках живі (репро: click → "row N")
        components=[gr.Textbox(visible=False), gr.Textbox(visible=False),
                    gr.Textbox(visible=False), gr.Textbox(visible=False),
                    gr.Textbox(visible=False)],
        headers=["Назва", "Сніпет (англ)", "Категорія", "Група", "Стан"],
        samples=_samples(), type="index", elem_classes="fs-studio-dataset")
    pill_count = gr.HTML(_count_html())

    with gr.Row(elem_classes="fs-studio-actions"):
        btn_up = gr.Button("↑ Вгору", size="sm", elem_classes="fs-btn-sm")
        btn_down = gr.Button("↓ Вниз", size="sm", elem_classes="fs-btn-sm")
        btn_hide = gr.Button("Сховати / показати", size="sm", elem_classes="fs-btn-sm")
        btn_del = gr.Button("Видалити", size="sm", elem_classes="fs-btn-sm")

    gr.HTML('<p class="fs-sec">Форма пігулки</p>')
    with gr.Row():
        f_label = gr.Textbox(label="Назва (укр)", placeholder="Волога шкіра")
        f_cat = gr.Textbox(label="Категорія (опційно)", placeholder="Тіло")
        f_group = gr.Textbox(label="Група взаємовиключності (опційно)",
                             placeholder="шкіра-інтенсивність")
    f_text = gr.Textbox(label="Сніпет (піде у промпт)", lines=2,
                        placeholder="Опиши вигляд українською і натисни «Розгорнути» — "
                                    "або впиши готовий англ сніпет")
    f_tip = gr.Textbox(label="Опис-тултіп (укр, опційно)", lines=1,
                       placeholder="Зволожена шкіра: м’який природний блиск, здоровий вигляд")
    with gr.Row():
        btn_new = gr.Button("+ Нова пігулка", variant="secondary", size="sm",
                            elem_classes="fs-btn-sm")
        btn_expand = gr.Button("Розгорнути (укр → англ)", variant="secondary",
                               size="sm", elem_classes="fs-btn-sm")
        btn_save = gr.Button("Зберегти", variant="primary", size="sm",
                             elem_classes="fs-btn-sm")
    edit_pid = gr.State(None)

    gr.HTML('<p class="fs-sec">Імпорт / Експорт</p>')
    gr.HTML('<div class="fs-hint">Експорт — копія набору текстом: бекап або перенос '
            'на іншу машину. Імпорт ЗАМІНЮЄ весь поточний набір.</div>')
    io_text = gr.Textbox(label="JSON пігулок", lines=4,
                         placeholder="Експорт заповнить це поле; імпорт читає звідси")
    with gr.Row():
        btn_export = gr.Button("Експорт у текст", size="sm", elem_classes="fs-btn-sm")
        btn_import = gr.Button("Імпортувати (заміна)", size="sm", elem_classes="fs-btn-sm")

    gr.HTML('<p class="fs-sec">Пресети генерацій</p>')
    gr.HTML('<div class="fs-hint">Пізніше: збережений набір «промпт + пігулки + '
            'повзунки» одним кліком. Зараз у роботі.</div>')

    # ---- оновлення після кожної операції: список тут + пул на головній ----
    _slots, _heads = q["pill_slots"], q["pill_heads"]
    _core_out = ([dataset, pill_count] + _slots + _heads
                 + [q["pill_toggle"], q["pill_tips"], q["pill_manage"]])
    _form_out = [f_label, f_text, f_tip, f_cat, f_group]
    # Сирі "" замість gr.update(value=""): спільний update-обʼєкт на 5 виходів
    # у Gradio 6.31 застосовується недетерміновано (перевірено наживо — поле
    # «Назва» чистилось, решта ні); сирі рядки з мінімального репро працюють.
    _form_empty = ["", "", "", "", ""]

    def _slot_updates():
        cur = pills.load()
        plan = pills.slots_view(cur)
        ups = [gr.Dataset(samples=_samples()), gr.HTML(_count_html())]
        ups += [gr.update(label=plan[i]["label"], visible=plan[i]["visible"], value=False)
                for i in range(pills.POOL_SIZE)]
        ups += [gr.update(value=(f'<div>{_esc(plan[i]["cat_head"])}</div>'
                                 if plan[i]["cat_head"] else ""),
                          visible=bool(plan[i]["cat_head"]))
                for i in range(pills.POOL_SIZE)]
        ups += [gr.update(visible=bool(pills.visible(cur))),
                gr.update(value=_tips_html(pills.visible(cur))),
                gr.update(visible=bool(pills.visible(cur)))]
        return ups

    def _row_click_indexed(idx):
        """Клік по рядку списку → пігулка у формі (редагування на місці).
        Dataset type='index' віддає індекс рядка; мапимо на id через файл.
        ВАЖЛИВО: повернення ПЛОСКЕ — Gradio не розплющує вкладені списки
        (перевірено наживо: вкладений кортеж = ValueError «не вистачає
        виходів» і мертва форма)."""
        cur = pills.load()
        if not isinstance(idx, int) or not 0 <= idx < len(cur):
            gr.Warning("Рядок не знайдено — список оновився?")
            return None, *_form_empty
        p = cur[idx]
        return (p["id"], gr.update(value=p["label"]), gr.update(value=p["text"]),
                gr.update(value=p.get("tip") or ""),
                gr.update(value=p.get("cat") or ""),
                gr.update(value=p.get("group") or ""))

    def _new():
        """Нова пігулка: форма чиста, збереження створить запис у кінці списку.
        Плоске повернення — без вкладених списків (див. _row_click_indexed)."""
        return None, *_form_empty

    def _save(label, text, tip, cat, group, pid):
        cur = pills.load()
        try:
            if pid and any(p["id"] == pid for p in cur):
                cur = pills.update(cur, pid, label=label, text=text, tip=tip,
                                   cat=cat, group=group)
                msg = f"«{label.strip()}» оновлено"
            else:
                cur = pills.add(cur, label=label, text=text, tip=tip,
                                cat=cat, group=group)
                msg = f"«{label.strip()}» додано"
        except ValueError as e:
            gr.Warning(str(e))
            return ([gr.update()] * len(_core_out)
                    + [gr.update()] * 5 + [gr.update()])
        pills.save(cur)
        gr.Info(msg)
        # після зміни набору слоти скидаються (щоб не лишались активні id
        # від старого порядку) — юзер вмикає потрібні заново
        return _slot_updates() + _form_empty + [gr.update(value=None)]

    def _move(delta):
        def _fn(pid):
            if not pid:
                gr.Warning("Спершу клікни по рядку пігулки")
                return [gr.update()] * len(_core_out)
            cur = pills.load()
            try:
                cur = pills.move(cur, pid, delta)
            except ValueError:
                gr.Warning("Пігулку не знайдено — список оновився?")
                return [gr.update()] * len(_core_out)
            pills.save(cur)
            return _slot_updates()
        return _fn

    def _delete(pid):
        if not pid:
            gr.Warning("Спершу клікни по рядку пігулки")
            return ([gr.update()] * len(_core_out) + _form_empty
                    + [gr.update(value=None)])
        cur = pills.load()
        try:
            cur = pills.delete(cur, pid)
        except ValueError:
            gr.Warning("Пігулку не знайдено — список оновився?")
            return ([gr.update()] * len(_core_out) + _form_empty
                    + [gr.update(value=None)])
        pills.save(cur)
        gr.Info("Пігулку видалено")
        return _slot_updates() + _form_empty + [gr.update(value=None)]

    def _toggle_hidden(pid):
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
        return _slot_updates()

    def _expand(text):
        """«Розгорнути»: укр опис у полі сніпта → англ сніпет (4B-модель)."""
        if not (text or "").strip():
            gr.Warning("Спершу опиши вигляд у полі «Сніпет»")
            return gr.update()
        try:
            return gr.update(value=expand_fn(text))
        except Exception as e:  # noqa: BLE001 — sidecar/мережа/модель, будь-що
            gr.Warning(f"Розгортання не вдалося: {e}")
            return gr.update()

    def _export():
        gr.Info("Набір у полі нижче — скопіюй і збережи")
        return gr.update(value=json.dumps(pills.load(), ensure_ascii=False, indent=1))

    def _import(raw):
        try:
            data = json.loads(raw or "[]")
        except (json.JSONDecodeError, TypeError) as e:
            gr.Warning(f"Некоректний JSON: {e}")
            return [gr.update()] * len(_core_out)
        cur = pills.sanitize(data if isinstance(data, list) else [])
        pills.save(cur)
        gr.Info(f"Імпортовано {len(cur)} пігулок (набір замінено)")
        return _slot_updates()

    # ---- wiring ----
    dataset.click(_row_click_indexed, dataset, [edit_pid] + _form_out)
    btn_new.click(_new, None, [edit_pid] + _form_out)
    btn_save.click(_save, [f_label, f_text, f_tip, f_cat, f_group, edit_pid],
                   _core_out + _form_out + [edit_pid])
    btn_up.click(_move(-1), edit_pid, _core_out)
    btn_down.click(_move(1), edit_pid, _core_out)
    btn_hide.click(_toggle_hidden, edit_pid, _core_out)
    btn_del.click(_delete, edit_pid, _core_out)
    if expand_fn is not None:
        btn_expand.click(_expand, f_text, f_text)
    btn_export.click(_export, None, io_text)
    btn_import.click(_import, io_text, _core_out)
    return dict(dataset=dataset, edit_pid=edit_pid)
