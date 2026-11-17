"""Пігулки промпта: користувацькі перемикачі-додатки, дані в pills.json.
Дефолт повністю порожній — набір кожен збирає сам («все з нуля», 2026-11-17;
попередні 12 вбудованих сніптів видалено, живуть у git-історії enhancer.py).
Тут тільки дані: load/save + чисті CRUD-функції над списком. UI (пул слотів,
Студія) — qwen_tab.py / app_comfy.py; тексти вживляє enhancer.apply_pills."""
import json
import os
import uuid

PILLS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pills.json")

# Стільки слотів-чекбоксів рендерить qwen_tab; більше пігулок не буває.
POOL_SIZE = 32

# Дозволені поля пігулки: label (укр, на чіпі), text (англ сніпет у промпт),
# tip (тултіп), cat (категорія-заголовок, "" = без категорії),
# group (взаємовиключність: активна максимум одна з групи), hidden (око).
_FIELDS = ("label", "text", "tip", "cat", "group", "hidden")


def load():
    """Читає pills.json; файл відсутній або битий → [] (битий зберігається
    як pills.json.bak, щоб юзер не втратив набір безповоротно)."""
    if not os.path.isfile(PILLS_FILE):
        return []
    try:
        with open(PILLS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        print(f"[PILLS] pills.json не читається ({e}) — копія в .bak, стартуємо порожньо",
              flush=True)
        try:
            os.replace(PILLS_FILE, PILLS_FILE + ".bak")
        except OSError:
            pass
        return []
    if not isinstance(data, list):
        print("[PILLS] pills.json — не список, ігнорується", flush=True)
        return []
    return sanitize(data)


def save(pills):
    """Атомарний запис (tmp + os.replace), як fs_pending.json."""
    tmp = PILLS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(pills, f, ensure_ascii=False, indent=1)
    os.replace(tmp, PILLS_FILE)


def new_id():
    return "p" + uuid.uuid4().hex[:8]


def sanitize(raw):
    """Нормалізує сирі дані (з файлу або імпорту): лишає валідні пігулки,
    підрізає поля, гарантує унікальні id, дропає сміття. Максимум POOL_SIZE."""
    pills, seen = [], set()
    for row in raw if isinstance(raw, list) else []:
        if not isinstance(row, dict):
            continue
        label = str(row.get("label") or "").strip()
        text = str(row.get("text") or "").strip()
        if not label or not text:
            continue  # пігулка без назви або без тексту не має сенсу
        pid = str(row.get("id") or "").strip()
        if not pid or pid in seen:
            pid = new_id()
            while pid in seen:
                pid = new_id()
        seen.add(pid)
        pill = {"id": pid, "label": label, "text": text,
                "tip": str(row.get("tip") or "").strip(),
                "cat": str(row.get("cat") or "").strip(),
                "group": str(row.get("group") or "").strip(),
                "hidden": bool(row.get("hidden"))}
        pills.append(pill)
        if len(pills) >= POOL_SIZE:
            break
    return pills


def _trimmed(**fields):
    """Валідує поля для add/update: label/text не порожні, рядки підрізані."""
    out = {}
    for key in _FIELDS:
        if key not in fields:
            continue
        value = fields[key]
        if key == "hidden":
            out[key] = bool(value)
        else:
            value = str(value or "").strip()
            if key in ("label", "text") and not value:
                raise ValueError(f"«{key}» не може бути порожнім")
            out[key] = value
    return out


def add(pills, label, text, tip="", cat="", group="", hidden=False):
    if len(pills) >= POOL_SIZE:
        raise ValueError(f"максимум {POOL_SIZE} пігулок")
    fields = _trimmed(label=label, text=text, tip=tip, cat=cat,
                      group=group, hidden=hidden)
    pill = {"id": new_id()}
    pill.update(fields)
    return pills + [pill]


def update(pills, pid, **fields):
    """Часткове оновлення за id; невідомий id → ValueError."""
    trimmed = _trimmed(**fields)
    out = []
    hit = False
    for pill in pills:
        if pill["id"] == pid:
            pill = {**pill, **trimmed}
            hit = True
        out.append(pill)
    if not hit:
        raise ValueError(f"нема пігулки {pid}")
    return out


def delete(pills, pid):
    out = [p for p in pills if p["id"] != pid]
    if len(out) == len(pills):
        raise ValueError(f"нема пігулки {pid}")
    return out


def move(pills, pid, delta):
    """Переставляє на delta позицій (±1), краю клампиться — порядок = порядок ряду."""
    index = next((i for i, p in enumerate(pills) if p["id"] == pid), None)
    if index is None:
        raise ValueError(f"нема пігулки {pid}")
    target = max(0, min(len(pills) - 1, index + int(delta)))
    if target == index:
        return list(pills)
    pills = list(pills)
    pills[index], pills[target] = pills[target], pills[index]
    return pills


def set_hidden(pills, pid, hidden):
    return update(pills, pid, hidden=bool(hidden))


def visible(pills):
    """Пігулки, які показуються в ряду головної вкладки (hidden — сховані оком)."""
    return [p for p in pills if not p.get("hidden")]


def active_texts(pills, checked_ids):
    """Тексти увімкнених пігулок У ПОРЯДКУ РЯДУ (не порядку кліків — так
    композиція промпта детермінована) — вхід для enhancer.apply_pills.
    checked_ids — колекція id активних слотів; id поза списком ігнорується
    (чекбокс від пігулки, яку щойно видалили, нічого не вживить)."""
    checked = set(checked_ids)
    return [p["text"] for p in visible(pills) if p["id"] in checked]


def groups(pills):
    """{група: [id, ...]} по НЕсхованих пігулках — для взаємовиключності в UI."""
    out = {}
    for pill in visible(pills):
        group = pill.get("group", "")
        if group:
            out.setdefault(group, []).append(pill["id"])
    return out


def slots_view(pills):
    """План пулу слотів для UI (qwen_tab будує з цього, Студія оновлює тим самим):
    на кожен із POOL_SIZE слотів — label/visible чекбокса і заголовок категорії
    перед першою пігулкою своєї категорії."""
    vis = visible(pills)
    out = []
    for i in range(POOL_SIZE):
        pill = vis[i] if i < len(vis) else None
        cat = (pill.get("cat") or "") if pill else ""
        prev_cat = (vis[i - 1].get("cat") or "") if pill and i else None
        first = bool(pill and cat and (i == 0 or prev_cat != cat))
        out.append({"label": pill["label"] if pill else "",
                    "visible": pill is not None,
                    "cat_head": cat if first else "",
                    "tip": (pill.get("tip") or "") if pill else ""})
    return out
