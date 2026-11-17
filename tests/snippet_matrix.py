"""Аудит комбінацій сніпетів вигляду: кожен чіп окремо + всі комбінації
+ стани повзунка грудей. Перевіряє: без дублів, замок/дескриптор/UC
логічно узгоджені, tone-частина не суперечить повзунку. Візуальну якість
(чи красиво генерує) валідує юзер наживо — тут тільки механіка промпта.
Запуск: python -I tests/snippet_matrix.py  (з кореня imagegen)."""
import itertools
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from enhancer import (apply_look_snippets, BSIZE_LOCK, BSIZE_LOCK_NOFACE,
                      BSIZE_UC, SIZE_TONE_SNIPPET, TONE_SNIPPET,
                      AUTH_SNIPPET, SKIN_SNIPPET, FILM_SNIPPET, FACE_SNIPPET,
                      BODY_SNIPPET, NIPPLE_SNIPPET,
                      WET_SNIPPET, OILED_SNIPPET, APOC_SNIPPET, VEINS_SNIPPET)

SNIPPETS = {
    "auth": AUTH_SNIPPET, "skin": SKIN_SNIPPET, "film": FILM_SNIPPET,
    "face": FACE_SNIPPET, "body": BODY_SNIPPET,
    "stone": SIZE_TONE_SNIPPET, "nipple": NIPPLE_SNIPPET,
    "wet": WET_SNIPPET, "oiled": OILED_SNIPPET, "apoc": APOC_SNIPPET, "veins": VEINS_SNIPPET,
}
BSIZES = [-2, -1, 0, 1, 2]
rows, problems = [], []

for combo in itertools.product([False, True], repeat=len(SNIPPETS)):
    flags = dict(zip(SNIPPETS, combo))
    for bsize in BSIZES:
        p = apply_look_snippets("BASE", bsize=bsize, **flags)
        # 1) дублі сніпетів
        for name, sn in SNIPPETS.items():
            if flags[name] and p.count(sn) > 1:
                problems.append(f"{flags} b={bsize}: дубль {name}")
        # 2) замок присутній iff bsize != 0
        has_lock = BSIZE_LOCK in p or BSIZE_LOCK_NOFACE in p
        if has_lock != (bsize != 0):
            problems.append(f"{flags} b={bsize}: замок={has_lock}, очікано {bsize != 0}")
        # 3) дескриптор тільки при ненейтралі
        if bsize != 0:
            has_desc = any(f"{'noticeably' if abs(bsize) == 2 else 'slightly'} "
                           f"{'larger' if bsize > 0 else 'smaller'} breasts" in p
                           for _ in [0])
            if not has_desc:
                problems.append(f"{flags} b={bsize}: нема дескриптора")
        # 4) stone: size-частина НЕ має бути поруч з «larger/smaller» (суперечність)
        if bsize != 0 and SIZE_TONE_SNIPPET in p:
            problems.append(f"{flags} b={bsize}: size-частина суперечить повзунку")
        # 5) tone-частина: від stone-чекбокса при будь-якому bsize
        if flags["stone"] and TONE_SNIPPET not in p and SIZE_TONE_SNIPPET not in p:
            problems.append(f"{flags} b={bsize}: tone зник")
        # 6) face у замку ніколи не дублюється з FACE_SNIPPET-текстом
        if flags["face"] and bsize != 0 and BSIZE_LOCK in p:
            problems.append(f"{flags} b={bsize}: face мав бути прибраний із замка")
        # 7) UC є iff bsize != 0 (негатив не в позитиві!)
        if BSIZE_UC in p:
            problems.append(f"{flags} b={bsize}: UC витік у позитив")

        added = [n for n, sn in SNIPPETS.items() if sn in p]
        rows.append({**{k: v for k, v in flags.items()}, "bsize": bsize,
                     "added": added, "len": len(p)})

# звіт
out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "snippet_matrix.json")
with open(out, "w", encoding="utf-8") as f:
    json.dump({"rows": rows, "problems": problems}, f, ensure_ascii=False, indent=1)

print(f"комбінацій перевірено: {len(rows)} ({2 ** len(SNIPPETS)} чіп-наборів × 5 станів повзунка)")
if problems:
    print(f"ПРОБЛЕМ: {len(problems)}")
    for p in problems[:20]:
        print(" -", p)
else:
    print("проблем механічних: 0 (дублів, суперечностей size/tone, витоків UC нема)")
# статистика «щільності»: найдовший промпт
longest = max(rows, key=lambda r: r["len"])
print(f"найдовший промпт: {longest['len']} симв. при chips={[k for k, v in longest.items() if v is True and k != 'bsize']} bsize={longest['bsize']}")
