"""Кастомні повзунки промпта: драбини «значення шкали → англ фраза»,
дані в sliders.json. Дзеркало pills.py: тут тільки дані (load/save + чисті
CRUD); UI (пул слотів, Студія) — qwen_tab.py / studio_tab.py; текст вживлює
enhancer.apply_sliders. Пресет «Розмір грудей» сіється при першому старті —
це той самий повзунок, що раніше був хардкодом у enhancer (BSIZE_*), тепер
керований зі Студії як будь-який інший."""
import json
import os
import uuid

SLIDERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sliders.json")

# Стільки слотів-повзунків рендерить qwen_tab; більше слайдерів не буває.
SLIDER_POOL_SIZE = 12

# Максимум сходинок на шкалі (кількість різних значень min..max кроком step):
# форма Студії рендерить рівно стільки полів текстів сходинок.
MAX_STEPS = 9

# Пресет «Розмір грудей»: драбина -2..+2 + замок. Нейтраль (0 = дефолт) не
# пише нічого — згадка розміру сама провокує модель його міняти. Замок і UC
# додаються лише коли значення ≠ дефолту.
BSIZE_SNIPPETS = {
    -2: "noticeably smaller breasts",
    -1: "slightly smaller breasts",
    1: "slightly larger breasts",
    2: "noticeably larger breasts",
}
BSIZE_LOCK = "keep her face, waist, hips, ass and skin tone exactly unchanged"
# Умовний негатив при ненейтральному повзунку (страховка до замка:
# працює на рівні дифузії на кожному кроці, а не як текст-інструкція)
BSIZE_UC = "different face, altered body proportions, changed skin tone"


def _key(v):
    """Ключ сходинки: число → рядок без хвостових нулів ("-2", "0.5"),
    щоб float-значення слайдера і JSON-ключі сходинок збігалися."""
    v = round(float(v), 6)
    return str(int(v)) if v == int(v) else str(v)


def new_id():
    return "s" + uuid.uuid4().hex[:8]


def scale_vals(sl):
    """Різні значення шкали min..max кроком step (до MAX_STEPS, округлено)."""
    try:
        lo, hi, st = float(sl.get("min")), float(sl.get("max")), float(sl.get("step"))
    except (TypeError, ValueError):
        return []
    if st <= 0 or hi <= lo:
        return []
    n = int(round((hi - lo) / st)) + 1
    if n < 1 or n > MAX_STEPS:
        return []
    return [round(lo + i * st, 6) for i in range(n)]


def _seed():
    """Пресет «Розмір грудей» — перший слайдер, створюється коли файлу нема."""
    return [{"id": new_id(), "label": "Розмір грудей",
             "tip": "Драбина -2..+2; 0 = не згадувати взагалі. Змінює тільки "
                    "груди — інше тіло фіксує фраза-замок.",
             "cat": "Тіло", "min": -2, "max": 2, "step": 1, "default": 0,
             "steps": {_key(k): v for k, v in BSIZE_SNIPPETS.items()},
             "lock": BSIZE_LOCK, "uc": BSIZE_UC, "hidden": False}]


def load():
    """Читає sliders.json; файл відсутній → сіється пресет (і записується).
    Битий файл → копія в .bak, стартуємо з пресету."""
    seeded = False
    if not os.path.isfile(SLIDERS_FILE):
        seeded = True
    else:
        try:
            with open(SLIDERS_FILE, encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            print(f"[SLIDERS] sliders.json не читається ({e}) — копія в .bak",
                  flush=True)
            try:
                os.replace(SLIDERS_FILE, SLIDERS_FILE + ".bak")
            except OSError:
                pass
            seeded = True
        if not seeded:
            if not isinstance(data, list):
                print("[SLIDERS] sliders.json — не список, ігнорується",
                      flush=True)
                seeded = True
            else:
                return sanitize(data)
    sliders = _seed()
    if seeded:
        try:
            save(sliders)
        except OSError:
            pass
    return sliders


def save(sliders):
    """Атомарний запис (tmp + os.replace), як fs_pending.json."""
    tmp = SLIDERS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sliders, f, ensure_ascii=False, indent=1)
    os.replace(tmp, SLIDERS_FILE)


def sanitize(raw):
    """Нормалізує сирі дані (з файлу або імпорту): лишає валідні слайдери,
    підрізає поля, гарантує унікальні id, дропає сміття. Максимум POOL_SIZE."""
    out, seen = [], set()
    for row in raw if isinstance(raw, list) else []:
        if not isinstance(row, dict):
            continue
        label = str(row.get("label") or "").strip()
        if not label:
            continue
        try:
            lo = float(row.get("min"))
            hi = float(row.get("max"))
            st = float(row.get("step"))
        except (TypeError, ValueError):
            continue
        vals = scale_vals({"min": lo, "max": hi, "step": st})
        if not vals:
            continue  # крива шкала (крок ≤ 0, max ≤ min, > MAX_STEPS сходинок)
        sid = str(row.get("id") or "").strip()
        if not sid or sid in seen:
            sid = new_id()
            while sid in seen:
                sid = new_id()
        seen.add(sid)
        raw_default = row.get("default", vals[0])
        try:
            default = min(vals, key=lambda v: abs(v - float(raw_default)))
        except (TypeError, ValueError):
            default = vals[0]
        # сходинки: лишаємо тільки ключі, що лежать на шкалі; порожні = дроп
        raw_steps = row.get("steps") if isinstance(row.get("steps"), dict) else {}
        steps = {}
        for v in vals:
            text = str(raw_steps.get(_key(v), "") or "").strip()
            if text:
                steps[_key(v)] = text
        out.append({"id": sid, "label": label,
                    "tip": str(row.get("tip") or "").strip(),
                    "cat": str(row.get("cat") or "").strip(),
                    "min": lo, "max": hi, "step": st, "default": default,
                    "steps": steps,
                    "lock": str(row.get("lock") or "").strip(),
                    "uc": str(row.get("uc") or "").strip(),
                    "hidden": bool(row.get("hidden"))})
        if len(out) >= SLIDER_POOL_SIZE:
            break
    return out


def _validated(**fields):
    """Валідує поля для add/update: label не порожній, шкала коректна,
    default прилипає до найближчого значення шкали. Кидає ValueError."""
    out = {}
    for key in ("label", "tip", "cat", "lock", "uc"):
        if key in fields:
            value = str(fields[key] or "").strip()
            if key == "label" and not value:
                raise ValueError("«label» не може бути порожнім")
            out[key] = value
    if "hidden" in fields:
        out["hidden"] = bool(fields["hidden"])
    nums = {}
    for key in ("min", "max", "step", "default"):
        if key not in fields:
            continue
        try:
            nums[key] = float(fields[key])
        except (TypeError, ValueError):
            raise ValueError(f"«{key}» має бути числом")
    if nums:
        lo = nums.get("min")
        hi = nums.get("max")
        st = nums.get("step")
        if lo is None or hi is None or st is None:
            raise ValueError("шкалу треба міняти ціліком: min, max і step разом")
        vals = scale_vals({"min": lo, "max": hi, "step": st})
        if not vals:
            raise ValueError(f"крива шкала: min<max, step>0, "
                             f"не більше {MAX_STEPS} сходинок")
        if "default" in nums:
            out["default"] = min(vals, key=lambda v: abs(v - nums["default"]))
        out.update({"min": lo, "max": hi, "step": st})
    if "steps" in fields:
        raw = fields["steps"] if isinstance(fields["steps"], dict) else {}
        # ключі сходинок валідуються від ДАНОГО слайдера/шахи (для add —
        # від ще не зібраного: санкція в sanitize при збереженні відсіє зайві)
        out["steps"] = {str(k): str(v).strip()
                        for k, v in raw.items() if str(v or "").strip()}
    return out


def add(sliders, label, tip="", cat="", min=-2, max=2, step=1, default=0,
        steps=None, lock="", uc="", hidden=False):
    if len(sliders) >= SLIDER_POOL_SIZE:
        raise ValueError(f"максимум {SLIDER_POOL_SIZE} слайдерів")
    fields = _validated(label=label, tip=tip, cat=cat, min=min, max=max,
                        step=step, default=default, steps=steps or {},
                        lock=lock, uc=uc, hidden=hidden)
    sl = {"id": new_id()}
    sl.update(fields)
    return sliders + [sl]


def update(sliders, sid, **fields):
    """Часткове оновлення за id; невідомий id → ValueError."""
    trimmed = _validated(**fields)
    out = []
    hit = False
    for sl in sliders:
        if sl["id"] == sid:
            sl = {**sl, **trimmed}
            hit = True
        out.append(sl)
    if not hit:
        raise ValueError(f"нема слайдера {sid}")
    return out


def delete(sliders, sid):
    out = [s for s in sliders if s["id"] != sid]
    if len(out) == len(sliders):
        raise ValueError(f"нема слайдера {sid}")
    return out


def set_hidden(sliders, sid, hidden):
    return update(sliders, sid, hidden=bool(hidden))


def visible(sliders):
    """Слайдери, які показуються на вкладці генерації (hidden — сховані оком)."""
    return [s for s in sliders if not s.get("hidden")]


def active_sliders(defs, vals):
    """[(слайдер, значення)] серед видимих, де значення ≠ дефолту і лежить
    на шкалі. defs — видимі слайдери (visible(load())), vals — позиційні
    значення пулу: слот i відповідає defs[i] (інваріант слот↔visible, як у
    пігулок). Це вхід для enhancer.apply_sliders і збору uc-фраз."""
    out = []
    for i, sl in enumerate(defs):
        if i >= len(vals):
            break
        try:
            v = float(vals[i])
        except (TypeError, ValueError):
            continue
        if v == float(sl.get("default") or 0):
            continue
        if _key(v) not in {_key(x) for x in scale_vals(sl)}:
            continue
        out.append((sl, v))
    return out


def slots_view(sliders):
    """План пулу слотів для UI (qwen_tab будує з цього, Студія оновлює тим
    самим): на кожен із SLIDER_POOL_SIZE слотів — label/visible/шкала."""
    vis = visible(sliders)
    out = []
    for i in range(SLIDER_POOL_SIZE):
        sl = vis[i] if i < len(vis) else None
        out.append({"label": sl["label"] if sl else "",
                    "tip": (sl.get("tip") or "") if sl else "",
                    "visible": sl is not None,
                    "min": sl["min"] if sl else -2,
                    "max": sl["max"] if sl else 2,
                    "step": sl["step"] if sl else 1,
                    "default": sl["default"] if sl else 0})
    return out
