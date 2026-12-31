# -*- coding: utf-8 -*-
"""NoFrame Studio — Studio API routes (Prompt Pills, Sliders Registry, Export/Import Pack)."""
from __future__ import annotations

import asyncio
import math
import threading
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from fs.core import enhancer, pills as pills_mod, sliders as sliders_mod

router = APIRouter(prefix="/api", tags=["studio"])


# ── Pydantic models ──────────────────────────────────────────────────────────

class PillBody(BaseModel):
    label: str
    text: str
    tip: str = ""
    cat: str = ""
    group: str = ""
    hidden: bool = False


class PillAutocompleteBody(BaseModel):
    label: str = ""
    text: str = ""
    tip: str = ""
    regenerate: bool = False
    prev_text: str = ""


class BulkIdsBody(BaseModel):
    ids: list[str]


class BulkVisibilityBody(BaseModel):
    ids: list[str]
    hidden: bool


class SliderBody(BaseModel):
    label: str
    tip: str = ""
    cat: str = ""
    min: float = -2
    max: float = 2
    step: float = 1
    default: float = 0
    steps: dict[str, str] = {}
    lock: str = ""
    uc: str = ""
    hidden: bool = False


class SliderAutocompleteBody(BaseModel):
    label: str = ""
    tip: str = ""
    min: float = -2
    max: float = 2
    step: float = 1
    default: float = 0
    steps: dict[str, str] = {}
    lock: str = ""
    uc: str = ""
    lock_steps: bool = False
    regenerate_steps: bool = False
    steps: dict[str, str] = {}
    lock: str = ""
    uc: str = ""


class PackImportBody(BaseModel):
    mode: str = "merge"  # "merge" | "replace"
    data: Any


# ── Pills CRUD ───────────────────────────────────────────────────────────────

@router.get("/pills")
def get_pills():
    items = pills_mod.load()
    return {"items": items, "count": len(items)}


@router.post("/pills")
def create_pill(body: PillBody):
    try:
        with pills_mod.locked():
            items = pills_mod.load()
            updated = pills_mod.add(
                items,
                label=body.label,
                text=body.text,
                tip=body.tip,
                cat=body.cat,
                group=body.group,
                hidden=body.hidden,
            )
            pills_mod.save(updated)
            return {"ok": True, "item": updated[-1], "items": updated}
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@router.put("/pills/{pid}")
def update_pill(pid: str, body: PillBody):
    try:
        with pills_mod.locked():
            items = pills_mod.load()
            updated = pills_mod.update(
                items,
                pid,
                label=body.label,
                text=body.text,
                tip=body.tip,
                cat=body.cat,
                group=body.group,
                hidden=body.hidden,
            )
            pills_mod.save(updated)
            item = next((p for p in updated if p["id"] == pid), None)
            return {"ok": True, "item": item, "items": updated}
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@router.post("/pills/delete")
def delete_pills(body: BulkIdsBody):
    with pills_mod.locked():
        items = pills_mod.load()
        updated = pills_mod.bulk_delete(items, body.ids)
        pills_mod.save(updated)
        return {"ok": True, "deleted": len(items) - len(updated), "items": updated}


@router.post("/pills/visibility")
def set_pills_visibility(body: BulkVisibilityBody):
    with pills_mod.locked():
        items = pills_mod.load()
        updated = pills_mod.bulk_set_hidden(items, body.ids, body.hidden)
        pills_mod.save(updated)
        return {"ok": True, "items": updated}


@router.post("/pills/autocomplete")
async def autocomplete_pill(request: Request, body: PillAutocompleteBody):
    cancel_event = threading.Event()
    try:
        task = asyncio.create_task(
            asyncio.to_thread(
                enhancer.complete_pill,
                label=body.label,
                text=body.text,
                tip=body.tip,
                regenerate=body.regenerate,
                prev_text=body.prev_text,
                cancel_event=cancel_event,
            )
        )
        try:
            while not task.done():
                if await request.is_disconnected():
                    cancel_event.set()
                    break
                await asyncio.sleep(0.12)
            res = await task
        except asyncio.CancelledError:
            cancel_event.set()
            raise
        return {"ok": True, **res}
    except enhancer.EnhanceCancelledError:
        return JSONResponse({"ok": False, "cancelled": True, "error": "Autocomplete cancelled"}, status_code=499)
    except enhancer.SidecarOfflineError as exc:
        return JSONResponse({"ok": False, "code": "llm_offline", "error": str(exc)}, status_code=503)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


# ── Sliders CRUD ─────────────────────────────────────────────────────────────

@router.get("/sliders")
def get_sliders():
    items = sliders_mod.load()
    return {"items": items, "count": len(items)}


@router.post("/sliders")
def create_slider(body: SliderBody):
    try:
        with sliders_mod.locked():
            items = sliders_mod.load()
            updated = sliders_mod.add(
                items,
                label=body.label,
                tip=body.tip,
                cat=body.cat,
                min=body.min,
                max=body.max,
                step=body.step,
                default=body.default,
                steps=body.steps,
                lock=body.lock,
                uc=body.uc,
                hidden=body.hidden,
            )
            sliders_mod.save(updated)
            return {"ok": True, "item": updated[-1], "items": updated}
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@router.put("/sliders/{sid}")
def update_slider(sid: str, body: SliderBody):
    try:
        with sliders_mod.locked():
            items = sliders_mod.load()
            updated = sliders_mod.update(
                items,
                sid,
                label=body.label,
                tip=body.tip,
                cat=body.cat,
                min=body.min,
                max=body.max,
                step=body.step,
                default=body.default,
                steps=body.steps,
                lock=body.lock,
                uc=body.uc,
                hidden=body.hidden,
            )
            sliders_mod.save(updated)
            item = next((s for s in updated if s["id"] == sid), None)
            return {"ok": True, "item": item, "items": updated}
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


@router.post("/sliders/delete")
def delete_sliders(body: BulkIdsBody):
    with sliders_mod.locked():
        items = sliders_mod.load()
        updated = sliders_mod.bulk_delete(items, body.ids)
        sliders_mod.save(updated)
        return {"ok": True, "deleted": len(items) - len(updated), "items": updated}


@router.post("/sliders/visibility")
def set_sliders_visibility(body: BulkVisibilityBody):
    with sliders_mod.locked():
        items = sliders_mod.load()
        updated = sliders_mod.bulk_set_hidden(items, body.ids, body.hidden)
        sliders_mod.save(updated)
        return {"ok": True, "items": updated}


@router.post("/sliders/autocomplete")
async def autocomplete_slider(request: Request, body: SliderAutocompleteBody):
    if not (
        math.isfinite(body.min)
        and math.isfinite(body.max)
        and math.isfinite(body.step)
        and math.isfinite(body.default)
        and sliders_mod.scale_vals({"min": body.min, "max": body.max, "step": body.step})
    ):
        return JSONResponse(
            {"ok": False, "error": f"Invalid scale: min < max, step > 0, at most {sliders_mod.MAX_STEPS} steps"},
            status_code=400,
        )
    cancel_event = threading.Event()
    try:
        task = asyncio.create_task(
            asyncio.to_thread(
                enhancer.complete_slider,
                label=body.label,
                tip=body.tip,
                min_val=body.min,
                max_val=body.max,
                step=body.step,
                default=body.default,
                steps=body.steps,
                lock=body.lock,
                uc=body.uc,
                lock_steps=body.lock_steps,
                regenerate_steps=body.regenerate_steps,
                cancel_event=cancel_event,
            )
        )
        try:
            while not task.done():
                if await request.is_disconnected():
                    cancel_event.set()
                    break
                await asyncio.sleep(0.12)
            res = await task
        except asyncio.CancelledError:
            cancel_event.set()
            raise
        return {"ok": True, **res}
    except enhancer.EnhanceCancelledError:
        return JSONResponse({"ok": False, "cancelled": True, "error": "Autocomplete cancelled"}, status_code=499)
    except enhancer.SidecarOfflineError as exc:
        return JSONResponse({"ok": False, "code": "llm_offline", "error": str(exc)}, status_code=503)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


# ── Export / Import Pack ─────────────────────────────────────────────────────

STARTER_DEMO_PACK: dict[str, Any] = {
    "pills": [
        {
            "id": "pdemo_film35",
            "label": "35mm Film",
            "text": "shot on 35mm analog film, subtle natural film grain, organic color response",
            "tip": "Classic 35mm film aesthetic with subtle grain",
            "cat": "Style",
            "group": "look",
            "hidden": False,
        },
        {
            "id": "pdemo_digital",
            "label": "Crisp Digital",
            "text": "clean modern full-frame digital photography, sharp natural detail, balanced dynamic range",
            "tip": "Clean high-clarity modern digital look",
            "cat": "Style",
            "group": "look",
            "hidden": False,
        },
        {
            "id": "pdemo_skin",
            "label": "Natural Skin Texture",
            "text": "natural skin pores and fine texture, realistic imperfections, no airbrushing",
            "tip": "Preserves realistic skin detail without plastic smoothing",
            "cat": "Detail",
            "group": "",
            "hidden": False,
        },
    ],
    "sliders": [
        {
            "id": "sdemo_warmth",
            "label": "Lighting Warmth",
            "tip": "Shift lighting temperature cooler or warmer (-2..+2, 0 = unchanged)",
            "cat": "Lighting",
            "min": -2.0,
            "max": 2.0,
            "step": 1.0,
            "default": 0.0,
            "steps": {
                "-2": "cool blue-tinted overcast lighting",
                "-1": "slightly cooler neutral daylight",
                "1": "warm golden-hour glow",
                "2": "rich warm sunset lighting",
            },
            "lock": "keep subject identity, pose, clothing, and background composition unchanged",
            "uc": "unnatural orange cast, washed out highlights, altered face",
            "hidden": False,
        },
        {
            "id": "sdemo_dof",
            "label": "Background Blur",
            "tip": "Increase background bokeh separation (0..+2)",
            "cat": "Camera",
            "min": 0.0,
            "max": 2.0,
            "step": 1.0,
            "default": 0.0,
            "steps": {
                "1": "soft shallow depth of field background blur",
                "2": "strong creamy bokeh background separation",
            },
            "lock": "keep foreground subject sharp and unchanged",
            "uc": "blurry subject, distorted edges, artificial cutout halo",
            "hidden": False,
        },
    ],
}


@router.get("/pack/demo")
def get_demo_pack():
    return STARTER_DEMO_PACK


@router.get("/pack/export")
def export_pack(
    pills: int = Query(1),
    sliders: int = Query(1),
    hidden: int = Query(0),
):
    out: dict[str, Any] = {}
    if pills:
        p_all = pills_mod.load()
        out["pills"] = p_all if hidden else pills_mod.visible(p_all)
    if sliders:
        s_all = sliders_mod.load()
        out["sliders"] = s_all if hidden else sliders_mod.visible(s_all)
    return out


def _merge_collection(
    existing: list[dict[str, Any]], incoming: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], int, int]:
    """Merge by id (update matching, append new). Returns (merged, added_count, updated_count)."""
    by_id = {item["id"]: i for i, item in enumerate(existing)}
    merged = list(existing)
    added = 0
    updated = 0
    for item in incoming:
        if item["id"] in by_id:
            merged[by_id[item["id"]]] = item
            updated += 1
        else:
            by_id[item["id"]] = len(merged)
            merged.append(item)
            added += 1
    return merged, added, updated


_TOP_LEVEL_PACK_KEYS = {"pills", "sliders", "version", "exported_at", "app", "name", "description"}
_PILL_SCHEMA_KEYS = {"id", "label", "text", "tip", "cat", "group", "hidden"}
_SLIDER_SCHEMA_KEYS = {"id", "label", "tip", "cat", "min", "max", "step", "default", "steps", "lock", "uc", "hidden"}


def _is_finite_num(v: Any) -> bool:
    if isinstance(v, bool):
        return False
    try:
        return math.isfinite(float(v))
    except (TypeError, ValueError, OverflowError):
        return False


def _validate_pill_schema(row: Any, idx: int) -> str | None:
    if not isinstance(row, dict):
        return f"pills[{idx}] must be an object"
    extra = sorted(set(row.keys()) - _PILL_SCHEMA_KEYS)
    if extra:
        return f"pills[{idx}] has unsupported fields: {', '.join(extra)}"
    if not isinstance(row.get("label"), str) or not row["label"].strip():
        return f"pills[{idx}].label must be a non-empty string"
    if not isinstance(row.get("text"), str) or not row["text"].strip():
        return f"pills[{idx}].text must be a non-empty string"
    for sk in ("id", "tip", "cat", "group"):
        if sk in row and row[sk] is not None and not isinstance(row[sk], str):
            return f"pills[{idx}].{sk} must be a string"
    if "hidden" in row and not isinstance(row["hidden"], bool):
        return f"pills[{idx}].hidden must be a boolean"
    return None


def _validate_slider_schema(row: Any, idx: int) -> str | None:
    if not isinstance(row, dict):
        return f"sliders[{idx}] must be an object"
    extra = sorted(set(row.keys()) - _SLIDER_SCHEMA_KEYS)
    if extra:
        return f"sliders[{idx}] has unsupported fields: {', '.join(extra)}"
    if not isinstance(row.get("label"), str) or not row["label"].strip():
        return f"sliders[{idx}].label must be a non-empty string"
    for nk in ("min", "max", "step"):
        if nk not in row or not _is_finite_num(row[nk]):
            return f"sliders[{idx}].{nk} must be a finite number"
    if not sliders_mod.scale_vals({"min": row["min"], "max": row["max"], "step": row["step"]}):
        return f"sliders[{idx}] has invalid min/max/step scale (max {sliders_mod.MAX_STEPS} steps)"
    if "default" in row and row["default"] is not None and not _is_finite_num(row["default"]):
        return f"sliders[{idx}].default must be a finite number"
    if "steps" in row and row["steps"] is not None:
        if not isinstance(row["steps"], dict):
            return f"sliders[{idx}].steps must be an object"
        for sk, sv in row["steps"].items():
            if not isinstance(sk, str) or not isinstance(sv, str):
                return f"sliders[{idx}].steps values must be strings"
    for sk in ("id", "tip", "cat", "lock", "uc"):
        if sk in row and row[sk] is not None and not isinstance(row[sk], str):
            return f"sliders[{idx}].{sk} must be a string"
    if "hidden" in row and not isinstance(row["hidden"], bool):
        return f"sliders[{idx}].hidden must be a boolean"
    return None


def _validate_pack_payload(
    raw: Any,
) -> tuple[list[Any] | None, list[Any] | None, list[str]]:
    raw_pills: list[Any] | None = None
    raw_sliders: list[Any] | None = None
    errors: list[str] = []

    if isinstance(raw, list):
        is_sliders_list = bool(
            raw and any(isinstance(it, dict) and ("min" in it or "max" in it or "step" in it) for it in raw)
        )
        if is_sliders_list:
            raw_sliders = raw
        else:
            raw_pills = raw
    elif isinstance(raw, dict):
        extra_top = sorted(set(raw.keys()) - _TOP_LEVEL_PACK_KEYS)
        if extra_top:
            errors.append(f"Unsupported pack fields: {', '.join(extra_top)}")
        if "pills" not in raw and "sliders" not in raw:
            errors.append("Pack must contain 'pills' and/or 'sliders' array")
        if "pills" in raw:
            if not isinstance(raw["pills"], list):
                errors.append("'pills' must be an array")
            else:
                raw_pills = raw["pills"]
        if "sliders" in raw:
            if not isinstance(raw["sliders"], list):
                errors.append("'sliders' must be an array")
            else:
                raw_sliders = raw["sliders"]
    else:
        errors.append("invalid_pack_format")
        return None, None, errors

    if raw_pills is not None:
        for idx, item in enumerate(raw_pills):
            err = _validate_pill_schema(item, idx)
            if err:
                errors.append(err)
                if len(errors) >= 10:
                    break
    if raw_sliders is not None and len(errors) < 10:
        for idx, item in enumerate(raw_sliders):
            err = _validate_slider_schema(item, idx)
            if err:
                errors.append(err)
                if len(errors) >= 10:
                    break
    return raw_pills, raw_sliders, errors


@router.post("/pack/import")
def import_pack(body: PackImportBody):
    """Import combined {"pills", "sliders"}, partial dict, or legacy bare list [...] as pills."""
    mode = (body.mode or "merge").strip().lower()
    if mode not in ("merge", "replace"):
        return JSONResponse({"ok": False, "error": "invalid_mode"}, status_code=400)

    raw_pills, raw_sliders, schema_errors = _validate_pack_payload(body.data)
    if schema_errors:
        return JSONResponse(
            {"ok": False, "error": "; ".join(schema_errors[:3]), "errors": schema_errors[:10]},
            status_code=400,
        )

    if raw_pills is None and raw_sliders is None:
        return JSONResponse({"ok": False, "error": "empty_pack"}, status_code=400)
    if (isinstance(raw_pills, list) and len(raw_pills) > 500) or (
        isinstance(raw_sliders, list) and len(raw_sliders) > 500
    ):
        return JSONResponse({"ok": False, "error": "pack_too_large"}, status_code=400)

    inc_p = pills_mod.sanitize(raw_pills) if raw_pills is not None else None
    inc_s = sliders_mod.sanitize(raw_sliders) if raw_sliders is not None else None
    total_valid = len(inc_p or []) + len(inc_s or [])
    if total_valid == 0:
        return JSONResponse({"ok": False, "error": "empty_pack"}, status_code=400)

    summary = {"pills_added": 0, "pills_updated": 0, "sliders_added": 0, "sliders_updated": 0}

    with pills_mod.locked():
        with sliders_mod.locked():
            prev_pills = pills_mod.load() if (inc_p is not None and inc_s is not None) else None
            if inc_p is not None:
                if mode == "replace":
                    pills_mod.save(inc_p)
                    summary["pills_added"] = len(inc_p)
                else:
                    cur_p = pills_mod.load()
                    merged_p, a, u = _merge_collection(cur_p, inc_p)
                    pills_mod.save(merged_p)
                    summary["pills_added"] = a
                    summary["pills_updated"] = u

            if inc_s is not None:
                try:
                    if mode == "replace":
                        sliders_mod.save(inc_s)
                        summary["sliders_added"] = len(inc_s)
                    else:
                        cur_s = sliders_mod.load()
                        merged_s, a, u = _merge_collection(cur_s, inc_s)
                        sliders_mod.save(merged_s)
                        summary["sliders_added"] = a
                        summary["sliders_updated"] = u
                except Exception:
                    if prev_pills is not None:
                        try:
                            pills_mod.save(prev_pills)
                        except Exception:
                            pass
                    raise

            return {
                "ok": True,
                "mode": mode,
                "summary": summary,
                "pills": pills_mod.load(),
                "sliders": sliders_mod.load(),
            }
