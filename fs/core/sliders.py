# -*- coding: utf-8 -*-
"""NoFrame Studio — Modifier Sliders CRUD (sliders.json), thread-safe, dict-addressed by id."""
from __future__ import annotations

import json
import math
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from fs.core import config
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
    fv = float(v)
    if not math.isfinite(fv):
        raise ValueError(f"Non-finite slider key: {v!r}")
    fv = round(fv, 6)
    return str(int(fv)) if fv == int(fv) else str(fv)


def new_id() -> str:
    return "s" + uuid.uuid4().hex[:8]


def scale_vals(sl: dict[str, Any]) -> list[float]:
    raw_lo, raw_hi, raw_st = sl.get("min"), sl.get("max"), sl.get("step")
    if isinstance(raw_lo, bool) or isinstance(raw_hi, bool) or isinstance(raw_st, bool):
        return []
    try:
        lo, hi, st = float(raw_lo), float(raw_hi), float(raw_st)
    except (TypeError, ValueError, OverflowError):
        return []
    if not (math.isfinite(lo) and math.isfinite(hi) and math.isfinite(st)):
        return []
    if st <= 0 or hi <= lo:
        return []
    span = hi - lo
    if not math.isfinite(span):
        return []
    ratio = span / st
    if not math.isfinite(ratio) or ratio > MAX_STEPS:
        return []
    if abs(ratio - round(ratio)) > 1e-6:
        return []
    n = int(round(ratio)) + 1
    if n < 1 or n > MAX_STEPS:
        return []
    return [round(lo + i * st, 6) for i in range(n)]


def load() -> list[dict[str, Any]]:
    """Read sliders.json; missing or corrupted -> [] (corrupted backed up to .bak)."""
    with _LOCK:
        if not os.path.isfile(SLIDERS_FILE):
            return []
        for attempt in range(5):
            try:
                with open(SLIDERS_FILE, "r", encoding="utf-8-sig") as f:
                    data = json.load(f)
                break
            except PermissionError:
                if attempt < 4:
                    time.sleep(0.03 * (attempt + 1))
                    continue
                raise
            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                if attempt == 0:
                    time.sleep(0.05)
                    continue
                print(f"[SLIDERS] sliders.json unreadable ({e}) — backing up to .bak", flush=True)
                try:
                    os.replace(SLIDERS_FILE, SLIDERS_FILE + ".bak")
                except OSError:
                    pass
                return []
        if not isinstance(data, list):
            return []
        return sanitize(data)


def save(sliders_list: list[dict[str, Any]]) -> None:
    with _LOCK:
        config.atomic_write_text(Path(SLIDERS_FILE), json.dumps(sliders_list, ensure_ascii=False, indent=1))


def sanitize(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in raw if isinstance(raw, list) else []:
        if not isinstance(row, dict):
            continue
        label = str(row.get("label") or "").strip()
        if not label:
            continue
        if isinstance(row.get("min"), bool) or isinstance(row.get("max"), bool) or isinstance(row.get("step"), bool):
            continue
        try:
            lo = float(row.get("min"))
            hi = float(row.get("max"))
            st = float(row.get("step"))
        except (TypeError, ValueError, OverflowError):
            continue
        vals = scale_vals({"min": lo, "max": hi, "step": st})
        if not vals:
            continue
        sid = str(row.get("id") or "").strip()
        if not sid or sid in seen:
            import hashlib

            base_sid = "s" + hashlib.sha1(f"{label}\0{lo}\0{hi}\0{st}".encode("utf-8")).hexdigest()[:8]
            sid = base_sid
            suffix = 1
            while sid in seen:
                sid = f"{base_sid}_{suffix}"
                suffix += 1
        seen.add(sid)
        raw_default = row.get("default", vals[0])
        try:
            if isinstance(raw_default, bool):
                raise ValueError("bool default")
            dv = float(raw_default)
            if not math.isfinite(dv):
                raise ValueError("non-finite default")
            default = min(vals, key=lambda v: abs(v - dv))
        except (TypeError, ValueError, OverflowError):
            default = vals[0]
        raw_steps = row.get("steps") if isinstance(row.get("steps"), dict) else {}
        norm_steps: dict[str, str] = {}
        for rk, rv in raw_steps.items():
            txt = str(rv or "").strip()
            if not txt:
                continue
            rk_str = str(rk)
            try:
                rf = float(rk_str)
                if math.isfinite(rf):
                    norm_steps.setdefault(_key(rf), txt)
                    continue
            except (TypeError, ValueError, OverflowError):
                pass
            norm_steps.setdefault(rk_str, txt)
        steps: dict[str, str] = {}
        for v in vals:
            k = _key(v)
            text = norm_steps.get(k, str(raw_steps.get(k, "") or "").strip())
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
                raise ValueError("'label' cannot be empty")
            out[key] = val
    if "hidden" in fields:
        out["hidden"] = bool(fields["hidden"])
    nums: dict[str, float] = {}
    for key in ("min", "max", "step", "default"):
        if key not in fields:
            continue
        if isinstance(fields[key], bool):
            raise ValueError(f"'{key}' must be a finite number")
        try:
            fv = float(fields[key])
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"'{key}' must be a finite number")
        if not math.isfinite(fv):
            raise ValueError(f"'{key}' must be a finite number")
        nums[key] = fv
    scale_keys: set[str] | None = None
    if nums:
        lo = nums.get("min")
        hi = nums.get("max")
        st = nums.get("step")
        if lo is None or hi is None or st is None:
            raise ValueError("Scale must update min, max, and step together")
        vals = scale_vals({"min": lo, "max": hi, "step": st})
        if not vals:
            raise ValueError(f"Invalid scale: min < max, step > 0, at most {MAX_STEPS} steps")
        scale_keys = {_key(v) for v in vals}
        if "default" in nums:
            out["default"] = min(vals, key=lambda v: abs(v - nums["default"]))
        else:
            out["default"] = vals[0]
        out.update({"min": lo, "max": hi, "step": st})
    if "steps" in fields:
        raw = fields["steps"] if isinstance(fields["steps"], dict) else {}
        norm_steps: dict[str, str] = {}
        for k, v in raw.items():
            sv = str(v or "").strip()
            if not sv:
                continue
            try:
                nk = _key(float(k))
            except (TypeError, ValueError, OverflowError):
                continue
            if scale_keys is not None and nk not in scale_keys:
                continue
            norm_steps[nk] = sv
        out["steps"] = norm_steps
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
            merged = {**sl, **trimmed}
            valid_keys = {_key(v) for v in scale_vals(merged)}
            if isinstance(merged.get("steps"), dict):
                merged["steps"] = {k: v for k, v in merged["steps"].items() if k in valid_keys}
            sl = merged
            hit = True
        out.append(sl)
    if not hit:
        raise ValueError(f"Slider not found: {sid}")
    return out


def delete(sliders_list: list[dict[str, Any]], sid: str) -> list[dict[str, Any]]:
    out = [s for s in sliders_list if s["id"] != sid]
    if len(out) == len(sliders_list):
        raise ValueError(f"Slider not found: {sid}")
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
        if isinstance(raw_v, bool):
            continue
        try:
            v = float(raw_v)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(v):
            continue
        if abs(v - float(sl.get("default") or 0)) < 1e-9:
            continue
        if _key(v) not in {_key(x) for x in scale_vals(sl)}:
            continue
        out.append((sl, v))
    return out
