# -*- coding: utf-8 -*-
"""Offline benchmark for complete_pill & complete_slider prompt quality against live Qwen3-VL 4B."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fs.core import enhancer  # noqa: E402

PILL_CASES = [
    {"label": "nipple covers", "tip": ""},
    {"label": "black heart shaped nipple stickers", "tip": ""},
    {"label": "ripped top", "tip": ""},
    {"label": "nipple cross tape", "tip": ""},
    {"label": "wet hair", "tip": ""},
    {"label": "oiled up", "tip": ""},
    {"label": "червона помада", "tip": ""},
    {"label": "torn fishnet stockings", "tip": ""},
    {"label": "golden hour glow", "tip": ""},
    {"label": "facial cumshot", "tip": ""},
    {"label": "lace choker", "tip": ""},
    {"label": "messy bun", "tip": ""},
]

SLIDER_CASES = [
    {"label": "Breast size", "tip": "Changes only breast size", "min_val": -2, "max_val": 2, "step": 1, "default": 0},
    {"label": "Розмір грудей", "tip": "Змінює тільки розмір грудей", "min_val": -2, "max_val": 2, "step": 1, "default": 0},
    {"label": "Skin gloss", "tip": "Adds oil/sweat shine on skin", "min_val": 0, "max_val": 3, "step": 1, "default": 0},
]

FILLER_PATTERNS = [
    r"\bno filters\b",
    r"\bnatural lighting\b",
    r"\bintimate realism\b",
    r"\bmatching (?:breast )?skin tone\b",
    r"\bstudio lighting\b",
    r"\bsubtle reflection\b",
    r"\bno visible seams\b",
    r"\bdarkened tear zones\b",
]


def check_pill(case: dict, res: dict) -> list[str]:
    issues: list[str] = []
    txt = res.get("text", "")
    low = txt.lower()
    words = txt.split()
    if len(words) < 6 or len(words) > 26:
        issues.append(f"word_count={len(words)}")
    for pat in FILLER_PATTERNS:
        if re.search(pat, low):
            issues.append(f"filler:{pat}")
    # Color contradiction: explicit non-skin color + skin tone
    if re.search(r"\b(black|red|pink|white|gold|silver|blue)\b", case["label"].lower()) and "skin tone" in low:
        issues.append("color_vs_skin_tone")
    # CJK / Chinese character leakage
    if re.search(r"[\u4e00-\u9fff]", txt):
        issues.append("cjk_leak")
    # Vague "exposed skin" for clothing-tearing prompts instead of explicit body zone
    if "ripped" in case["label"].lower() and "exposed skin" in low and "breast" not in low and "chest" not in low:
        issues.append("vague_exposed_skin")
    return issues


def main() -> None:
    print("=== PILL EVAL ===")
    total_issues = 0
    for c in PILL_CASES:
        try:
            res = enhancer.complete_pill(label=c["label"], tip=c["tip"])
            issues = check_pill(c, res)
            total_issues += len(issues)
            flag = "OK" if not issues else f"ISSUES={issues}"
            print(f"[{flag}] {c['label']!r}")
            print(f"   LABEL  : {res.get('label')}")
            print(f"   SNIPPET: {res.get('text')}")
            print(f"   TOOLTIP: {res.get('tip')}")
        except Exception as exc:
            total_issues += 1
            print(f"[ERR] {c['label']!r}: {exc}")

    print("\n=== SLIDER EVAL ===")
    for s in SLIDER_CASES:
        try:
            res = enhancer.complete_slider(**s)
            eng_blob = " ".join(
                [str(res.get("lock") or ""), str(res.get("uc") or "")]
                + [str(v) for v in (res.get("steps") or {}).values()]
            )
            s_issues = []
            if re.search(r"[\u4e00-\u9fff]", eng_blob):
                s_issues.append("cjk_leak")
            if not res.get("uc"):
                s_issues.append("empty_uc")
            total_issues += len(s_issues)
            flag = "OK" if not s_issues else f"ISSUES={s_issues}"
            print(f"[{flag}] {s['label']!r}")
            print(f"   TIP  : {res.get('tip')}")
            print(f"   STEPS: {json.dumps(res.get('steps'), ensure_ascii=False)}")
            print(f"   LOCK : {res.get('lock')}")
            print(f"   UC   : {res.get('uc')}")
        except Exception as exc:
            total_issues += 1
            print(f"[ERR] {s['label']!r}: {exc}")

    print(f"\nTotal issues: {total_issues}")


if __name__ == "__main__":
    main()
