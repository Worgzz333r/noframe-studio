# -*- coding: utf-8 -*-
"""NoFrame Studio — Studio API routes (Prompt Pills, Sliders Registry, Export/Import Pack)."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query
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
def autocomplete_pill(body: PillAutocompleteBody):
    try:
        res = enhancer.complete_pill(
            label=body.label,
            text=body.text,
            tip=body.tip,
            regenerate=body.regenerate,
            prev_text=body.prev_text,
        )
        return {"ok": True, **res}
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
def autocomplete_slider(body: SliderAutocompleteBody):
    try:
        res = enhancer.complete_slider(
            label=body.label,
            tip=body.tip,
            min_val=body.min,
            max_val=body.max,
            step=body.step,
            default=body.default,
            steps=body.steps,
            lock=body.lock,
            uc=body.uc,
        )
        return {"ok": True, **res}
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


@router.post("/pack/import")
def import_pack(body: PackImportBody):
    """Import combined {"pills", "sliders"}, partial dict, or legacy bare list [...] as pills."""
    mode = (body.mode or "merge").strip().lower()
    if mode not in ("merge", "replace"):
        return JSONResponse({"ok": False, "error": "invalid_mode"}, status_code=400)

    raw = body.data
    raw_pills = None
    raw_sliders = None

    if isinstance(raw, list):
        # Detect legacy pills list vs sliders list (sliders have min/max/step)
        if raw and isinstance(raw[0], dict) and "min" in raw[0] and "max" in raw[0]:
            raw_sliders = raw
        else:
            raw_pills = raw
    elif isinstance(raw, dict):
        if "pills" in raw and isinstance(raw["pills"], list):
            raw_pills = raw["pills"]
        if "sliders" in raw and isinstance(raw["sliders"], list):
            raw_sliders = raw["sliders"]
    else:
        return JSONResponse({"ok": False, "error": "invalid_pack_format"}, status_code=400)

    if raw_pills is None and raw_sliders is None:
        return JSONResponse({"ok": False, "error": "empty_pack"}, status_code=400)

    summary = {"pills_added": 0, "pills_updated": 0, "sliders_added": 0, "sliders_updated": 0}

    if raw_pills is not None:
        with pills_mod.locked():
            inc_p = pills_mod.sanitize(raw_pills)
            if mode == "replace":
                pills_mod.save(inc_p)
                summary["pills_added"] = len(inc_p)
            else:
                cur_p = pills_mod.load()
                merged_p, a, u = _merge_collection(cur_p, inc_p)
                pills_mod.save(merged_p)
                summary["pills_added"] = a
                summary["pills_updated"] = u

    if raw_sliders is not None:
        with sliders_mod.locked():
            inc_s = sliders_mod.sanitize(raw_sliders)
            if mode == "replace":
                sliders_mod.save(inc_s)
                summary["sliders_added"] = len(inc_s)
            else:
                cur_s = sliders_mod.load()
                merged_s, a, u = _merge_collection(cur_s, inc_s)
                sliders_mod.save(merged_s)
                summary["sliders_added"] = a
                summary["sliders_updated"] = u

    return {
        "ok": True,
        "mode": mode,
        "summary": summary,
        "pills": pills_mod.load(),
        "sliders": sliders_mod.load(),
    }
