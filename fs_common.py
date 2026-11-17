"""Спільні UI-хелпери для вкладок (без циклічного імпорту app_comfy).

add_status() / wire_status()  — статус генерації «Генерується… N с» / «Готово · N с»
                                (таймер 1с + прапорець; працює на всіх вкладках однаково).
make_confirm(...)             — двоклікове підтвердження з авто-скиданням через 4 с
                                (короткий «Точно? Клікніть ще раз», озброєна кнопка червоніє).
"""
import os
import re
import time
import itertools
import gradio as gr


# ---------- Тригер «Порівняти» ----------
# Gradio НЕ оновлює DOM компонента, якщо нове значення HTML дорівнює старому —
# тому другий клік з тією ж парою до/після не породжує мутацію і HEAD-
# спостерігач не відкриває оверлей. Ліки: унікальний data-seq на кожен клік.
_cmp_seq = itertools.count(1)


def cmp_trigger_html(before, after, lbl1=None, lbl2=None):
    """HTML тригера .fs-cmp-go з унікальним номером кліка (data-seq).
    lbl1/lbl2 — підписи бейджів оверлея (без них JS ставить «До»/«Після»)."""
    import html as _h
    extra = ""
    if lbl1:
        extra += f' data-lbl1="{_h.escape(str(lbl1), quote=True)}"'
    if lbl2:
        extra += f' data-lbl2="{_h.escape(str(lbl2), quote=True)}"'
    return (f'<div class="fs-cmp-go" data-seq="{next(_cmp_seq)}" '
            f'data-before="{_h.escape(before, quote=True)}" '
            f'data-after="{_h.escape(after, quote=True)}"{extra}></div>')


# ---------- Прогрес генерації ----------
# KSampler у ComfyUI малює tqdm-рядок «NN%|...| k/N [» на кожен крок у
# comfy_log.txt (stdout redirect зі start_studio.bat). Читаємо лог
# інкрементально — нова порція файлу за такт, останній «k/N» у ній і є
# прогрес поточного прогону. Нуль залежностей замість websocket-клієнта.

LOGS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
os.makedirs(LOGS_DIR, exist_ok=True)
COMFY_LOG = os.path.join(LOGS_DIR, "comfy_log.txt")
_prog = {"pos": 0, "cur": 0, "max": 0}


def read_progress():
    """(cur, max) поточного прогону з хвоста comfy_log.txt або None."""
    try:
        size = os.path.getsize(COMFY_LOG)
        if size < _prog["pos"]:          # лог обрізано/перезапущено ComfyUI
            _prog.update(pos=0, cur=0, max=0)
        if size == _prog["pos"]:
            return (_prog["cur"], _prog["max"]) if _prog["max"] else None
        with open(COMFY_LOG, "r", encoding="utf-8", errors="replace") as f:
            f.seek(_prog["pos"])
            chunk = f.read(size - _prog["pos"])
        _prog["pos"] = size
        for m in re.finditer(r"(\d+)/(\d+) \[", chunk):
            _prog["cur"], _prog["max"] = int(m.group(1)), int(m.group(2))
        return (_prog["cur"], _prog["max"]) if _prog["max"] else None
    except OSError:
        return None


def reset_progress():
    """Скидає прогрес (коли черга порожня — інакше бар висів би 100% старого прогону)."""
    _prog["cur"] = _prog["max"] = 0


def progress_pct():
    """Відсоток 0..100 поточного прогону або None, якщо не рахується."""
    cm = read_progress()
    if not cm:
        return None
    cur, total = cm
    if total <= 0:
        return None
    return max(0.0, min(100.0, cur / float(total) * 100.0))


# ---------- Статус генерації ----------

def add_status():
    """Створює статус-рядок і його стани. Повертає (html, flag, t0)."""
    st = gr.HTML("", elem_classes="fs-status", show_label=False, container=False)
    return st, gr.State(False), gr.State(0.0)


def status_start():
    """Обробник на той самий btn.click ДО основної функції: фіксує час старту."""
    return time.time(), True


def status_done(t0):
    """.then після основної функції: «Готово · N с»."""
    try:
        secs = max(0, time.time() - float(t0))
    except (TypeError, ValueError):
        return False, "Готово"
    return False, f"Готово · {secs:.0f} с"


def attach_status_timer(flag, t0, st, progress_fn=None):
    """Таймер 1с: оновлює статус, доки flag=True. progress_fn (опційно)
    додає до «Генерується… N с» відсоток прогону KSampler."""
    def _tick(f, t):
        if not f:
            return gr.update()          # нічего не чіпати, поки немає генерації
        try:
            secs = max(0, time.time() - float(t))
        except (TypeError, ValueError):
            return gr.update()
        if progress_fn is not None:
            pct = progress_fn()
            if pct is not None:
                return f"Генерується… {secs:.0f} с · {pct:.0f}%"
        return f"Генерується… {secs:.0f} с"
    tmr = gr.Timer(1)
    tmr.tick(_tick, [flag, t0], [st])


def wire_run_events(btn_event, st, flag, t0):
    """Обгортає подію запуску: btn_event — те, що повернув .click(...) основної функції.
    Виклик: e = btn.click(run_fn, ...); wire_run_events(e, st, flag, t0).
    success → «Готово · N с»; failure (без .failure статус висів би «Генерується…»
    назавжди) → «Помилка — дивись повідомлення»."""
    btn_event.then(status_done, [t0], [flag, st])
    btn_event.failure(_status_fail, [t0], [flag, st])


def _status_fail(t0):
    return False, "Помилка — дивись повідомлення"


# ---------- Підтвердження з авто-скиданням ----------

def make_confirm(btn, label, armed_label, on_confirm, timeout=4):
    """Двоклікове підтвердження: перший клік міняє підпис на armed_label
    (кнопка червоніє), другий — виконує on_confirm; без другого кліку за
    `timeout` секунд підпис і стан скидаються самі."""
    armed = gr.State(False)
    tmr = gr.Timer(timeout, active=False)

    def _click(armed_now):
        if not armed_now:
            return (gr.update(value=armed_label, variant="stop"),
                    True, gr.update(active=True))
        try:
            on_confirm()
        except Exception as e:      # on_confirm сам повідомляє через gr.Info/Warning
            print("confirm action error:", e)
        return (gr.update(value=label, variant="secondary"),
                False, gr.update(active=False))

    def _reset(armed_now):
        if armed_now:
            return (gr.update(value=label, variant="secondary"),
                    False, gr.update(active=False))
        return gr.update(), gr.update(), gr.update(active=False)

    btn.click(_click, [armed], [btn, armed, tmr])
    tmr.tick(_reset, [armed], [btn, armed, tmr])
