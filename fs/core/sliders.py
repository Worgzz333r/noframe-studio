# -*- coding: utf-8 -*-
"""NoFrame Studio — Modifier Sliders CRUD (sliders.json), thread-safe, dict-addressed by id."""
from __future__ import annotations

import json
import os
import threading
import uuid
from pathlib import Path
from typing import Any

from fs.core.config import ROOT_DIR

SLIDERS_FILE = str(ROOT_DIR / "sliders.json")
_LOCK = threading.RLock()
MAX_STEPS = 9

BSIZE_SNIPPETS = {
    -2: "noticeably smaller breasts",
    -1: "slightly smaller breasts",
    1: "slightly larger breasts",
    2: "noticeably larger breasts",
}
BSIZE_LOCK = "keep her face, waist, hips, ass and skin tone exactly unchanged"
BSIZE_UC = "different face, altered body proportions, changed skin tone"


def _key(v: float | int | str) -> str:
    fv = round(float(v), 6)
    return str(int(fv)) if fv == int(fv) else str(fv)


def new_id() -> str:
    return "s" + uuid.uuid4().hex[:8]


def scale_vals(sl: dict[str, Any]) -> list[float]:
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


def _seed() -> list[dict[str, Any]]:
    return [
        {
            "id": new_id(),
            "label": "Розмір грудей",
            "tip": "Драбина -2..+2; 0 = не згадувати взагалі. Змінює тільки "
            "груди — інше тіло фіксує фраза-замок.",
            "cat": "Тіло",
            "min": -2,
            "max": 2,
            "step": 1,
            "default": 0,
            "steps": {_key(k): v for k, v in BSIZE_SNIPPETS.items()},
            "lock": BSIZE_LOCK,
            "uc": BSIZE_UC,
            "hidden": False,
        }
    ]


def load() -> list[dict[str, Any]]:
    with _LOCK:
        seeded = False
        if not os.path.isfile(SLIDERS_FILE):
            seeded = True
        else:
            try:
                with open(SLIDERS_FILE, "r", encoding="utf-8-sig") as f:
                    data = json.load(f)
            except (json.JSONDecodeError, OSError) as e:
                print(f"[SLIDERS] sliders.json unreadable ({e}) — backing up to .bak", flush=True)
                try:
                    os.replace(SLIDERS_FILE, SLIDERS_FILE + ".bak")
                except OSError:
                    pass
                seeded = True
            if not seeded:
                if not isinstance(data, list):
                    seeded = True
                else:
                    return sanitize(data)
        res = _seed()
        if seeded:
            try:
                save(res)
            except OSError:
                pass
        return res


def save(sliders_list: list[dict[str, Any]]) -> None:
    with _LOCK:
        Path(SLIDERS_FILE).parent.mkdir(parents=True, exist_ok=True)
        tmp = SLIDERS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(sliders_list, f, ensure_ascii=False, indent=1)
        os.replace(tmp, SLIDERS_FILE)


def sanitize(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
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
            continue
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
        raw_steps = row.get("steps") if isinstance(row.get("steps"), dict) else {}
        steps: dict[str, str] = {}
        for v in vals:
            k = _key(v)
            text = str(raw_steps.get(k, "") or "").strip()
            if text:
                steps[k] = text
        out.append(
            {
                "id": sid,
                "label": label,
                "tip": str(row.get("tip") or "").strip(),
                "cat": str(row.get("cat") or "").strip(),
                "min": lo,
                "max": hi,
                "step": st,
                "default": default,
                "steps": steps,
                "lock": str(row.get("lock") or "").strip(),
                "uc": str(row.get("uc") or "").strip(),
                "hidden": bool(row.get("hidden")),
            }
        )
    return out


def _validated(**fields: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("label", "tip", "cat", "lock", "uc"):
        if key in fields:
            val = str(fields[key] or "").strip()
            if key == "label" and not val:
                raise ValueError("«label» не може бути порожнім")
            out[key] = val
    if "hidden" in fields:
        out["hidden"] = bool(fields["hidden"])
    nums: dict[str, float] = {}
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
            raise ValueError(f"крива шкала: min<max, step>0, не більше {MAX_STEPS} сходинок")
        if "default" in nums:
            out["default"] = min(vals, key=lambda v: abs(v - nums["default"]))
        else:
            out["default"] = vals[0]
        out.update({"min": lo, "max": hi, "step": st})
    if "steps" in fields:
        raw = fields["steps"] if isinstance(fields["steps"], dict) else {}
        out["steps"] = {str(k): str(v).strip() for k, v in raw.items() if str(v or "").strip()}
    return out


def add(
    sliders_list: list[dict[str, Any]],
    label: str,
    tip: str = "",
    cat: str = "",
    min: float = -2,
    max: float = 2,
    step: float = 1,
    default: float = 0,
    steps: dict[str, str] | None = None,
    lock: str = "",
    uc: str = "",
    hidden: bool = False,
) -> list[dict[str, Any]]:
    fields = _validated(
        label=label,
        tip=tip,
        cat=cat,
        min=min,
        max=max,
        step=step,
        default=default,
        steps=steps or {},
        lock=lock,
        uc=uc,
        hidden=hidden,
    )
    sl = {"id": new_id(), **fields}
    return list(sliders_list) + [sl]


def update(sliders_list: list[dict[str, Any]], sid: str, **fields: Any) -> list[dict[str, Any]]:
    trimmed = _validated(**fields)
    out: list[dict[str, Any]] = []
    hit = False
    for sl in sliders_list:
        if sl["id"] == sid:
            sl = {**sl, **trimmed}
            hit = True
        out.append(sl)
    if not hit:
        raise ValueError(f"нема слайдера {sid}")
    return out


def delete(sliders_list: list[dict[str, Any]], sid: str) -> list[dict[str, Any]]:
    out = [s for s in sliders_list if s["id"] != sid]
    if len(out) == len(sliders_list):
        raise ValueError(f"нема слайдера {sid}")
    return out


def bulk_delete(sliders_list: list[dict[str, Any]], ids: list[str]) -> list[dict[str, Any]]:
    id_set = set(ids)
    return [s for s in sliders_list if s["id"] not in id_set]


def bulk_set_hidden(
    sliders_list: list[dict[str, Any]], ids: list[str], hidden: bool
) -> list[dict[str, Any]]:
    id_set = set(ids)
    return [{**s, "hidden": bool(hidden)} if s["id"] in id_set else s for s in sliders_list]


def set_hidden(sliders_list: list[dict[str, Any]], sid: str, hidden: bool) -> list[dict[str, Any]]:
    return update(sliders_list, sid, hidden=bool(hidden))


def visible(sliders_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [s for s in sliders_list if not s.get("hidden")]


def locked() -> threading.RLock:
    """Return module RLock for atomic read-modify-write sequences."""
    return _LOCK


def active_sliders(
    defs: list[dict[str, Any]],
    vals: dict[str, Any] | list[Any] | tuple[Any, ...],
) -> list[tuple[dict[str, Any], float]]:
    """Return [(slider, value)] for visible sliders where value != default and lies on scale.

    Supports dict addressing `{slider_id: val}` (new API) as well as legacy positional lists.
    """
    out: list[tuple[dict[str, Any], float]] = []
    is_map = isinstance(vals, dict)
    for i, sl in enumerate(visible(defs)):
        if is_map:
            if sl["id"] not in vals:
                continue
            raw_v = vals[sl["id"]]
        else:
            if i >= len(vals):
                break
            raw_v = vals[i]
        try:
            v = float(raw_v)
        except (TypeError, ValueError):
            continue
        if abs(v - float(sl.get("default") or 0)) < 1e-9:
            continue
        if _key(v) not in {_key(x) for x in scale_vals(sl)}:
            continue
        out.append((sl, v))
    return out
