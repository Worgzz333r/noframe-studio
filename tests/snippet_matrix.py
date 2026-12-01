"""Аудит механіки промпта: повзунки (apply_sliders, драбина «значення →
фраза», пресет «Розмір грудей») + синтетичні пігулки (apply_pills) в різних
кількостях і порядку. Власний ЗМІСТ текстів юзера не перевірити — тільки
механіка: без дублів, замок присутній iff значення ≠ дефолту, UC ніколи не
тікає в позитив, частини лупляться в кінець у порядку.
Запуск: python -X utf8 tests/snippet_matrix.py  (з кореня imagegen)."""
import itertools
import json
import os
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fs.core.enhancer import apply_pills, apply_sliders, slider_uc
from fs.core.sliders import BSIZE_LOCK, BSIZE_SNIPPETS, BSIZE_UC, _key

# синтетичні тексти пігулок (як зробив би юзер у Студії)
TEXTS = ["soft window light", "35mm film grain", "candid street photo look",
         "natural skin texture", "faint blue veins under skin"]
BSIZES = [-2, -1, 0, 1, 2]
# пресет-слайдер «Розмір грудей» (те, що сіється в sliders.json)
PRESET = {"id": "s_preset", "label": "Розмір грудей", "tip": "", "cat": "Тіло",
          "min": -2, "max": 2, "step": 1, "default": 0,
          "steps": {_key(k): v for k, v in BSIZE_SNIPPETS.items()},
          "lock": BSIZE_LOCK, "uc": BSIZE_UC, "hidden": False}
rows, problems = [], []

# усі підмножини пігулок (зберігаючи порядок) × усі стани повзунка
for mask in range(2 ** len(TEXTS)):
    active = [t for i, t in enumerate(TEXTS) if mask >> i & 1]
    for bsize in BSIZES:
        base = "BASE" if bsize != 2 else BSIZE_LOCK + ", BASE"
        p = apply_pills(base, active)
        p = apply_sliders(p, [PRESET], [bsize])
        uc = slider_uc([PRESET], [bsize])
        # 1) жоден активний текст не загубився (крім дедупу проти base)
        lost = [t for t in active if t not in base and t not in p]
        if lost:
            problems.append(f"mask={mask} b={bsize}: загублено {lost}")
        # 2) замок присутній iff значення != дефолту
        has_lock = BSIZE_LOCK in p
        if has_lock != (bsize != 0):
            problems.append(f"mask={mask} b={bsize}: замок={has_lock}, очікано {bsize != 0}")
        # 3) дескриптор тільки при ненейтралі, правильний для напрямку
        if bsize:
            desc = BSIZE_SNIPPETS[bsize]
            if desc not in p:
                problems.append(f"mask={mask} b={bsize}: нема дескриптора {desc}")
        else:
            if any(d in p for d in BSIZE_SNIPPETS.values()):
                problems.append(f"mask={mask} b=0: дескриптор при нейтралі")
        # 4) дублі активних текстів у результаті
        for t in active + [BSIZE_LOCK]:
            if p.count(t) > 1:
                problems.append(f"mask={mask} b={bsize}: дубль {t}")
        # 5) UC ніколи не в позитиві, і в негативі тільки при ненейтралі
        if BSIZE_UC in p:
            problems.append(f"mask={mask} b={bsize}: UC витік у позитив")
        if (BSIZE_UC in uc) != (bsize != 0):
            problems.append(f"mask={mask} b={bsize}: uc={uc}, очікано {bsize != 0}")
        # 6) порядок: пігулки в кінці в порядку ряду
        pos = [p.find(t) for t in active if t in p]
        if pos != sorted(pos):
            problems.append(f"mask={mask} b={bsize}: порядок пігулок збито")
        rows.append({"mask": mask, "active": active, "bsize": bsize,
                     "len": len(p), "has_lock": has_lock})

# звіт
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "snippet_matrix.json")
with open(out, "w", encoding="utf-8") as f:
    json.dump({"rows": rows, "problems": problems}, f, ensure_ascii=False, indent=1)

print(f"комбінацій перевірено: {len(rows)} "
      f"({2 ** len(TEXTS)} пігулк-наборів × {len(BSIZES)} станів повзунка)")
if problems:
    print(f"ПРОБЛЕМ: {len(problems)}")
    for pr in problems[:10]:
        print(" -", pr)
else:
    print("проблем механічних: 0 (дублів, замок/дескриптор/UC — усе узгоджено)")
