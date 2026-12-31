# -*- coding: utf-8 -*-
"""NoFrame Studio — History store (history.jsonl), migration, Keep last N retention, lazy thumbs & orphan scan."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from fs.core import config, sliders as sliders_mod

_LOCK = threading.RLock()
_IMPORT_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {"path": None, "mtime": None, "recs": []}
_MIGRATED_PATH: str | None = None

FS_TMP_DAYS = 7


def _history_dir() -> Path:
    return Path(config.history_dir())


def _history_file() -> Path:
    return _history_dir() / "history.jsonl"


def _make_stable_id(rec: dict[str, Any], index: int) -> str:
    seed = f"{rec.get('ts', '')}|{rec.get('out', '')}|{index}"
    h = hashlib.sha1(seed.encode("utf-8", errors="ignore")).hexdigest()[:8]
    return f"gen_{index + 1:04d}_{h}"


def _invalidate_cache() -> None:
    _CACHE["mtime"] = None


def _rewrite_unlocked(recs: list[dict[str, Any]]) -> None:
    hfile = _history_file()
    text = "".join(json.dumps(rec, ensure_ascii=False) + "\n" for rec in recs)
    config.atomic_write_text(hfile, text)
    _invalidate_cache()


def ensure_migrated() -> list[dict[str, Any]]:
    """One-time backward-compatible migration adding id, bookmarked, source_gen_id."""
    global _MIGRATED_PATH
    with _LOCK:
        hfile = _history_file()
        hfile_str = str(hfile)
        if _MIGRATED_PATH == hfile_str:
            return read_all()
        if not hfile.is_file():
            return []

        recs: list[dict[str, Any]] = []
        changed = False
        seen_ids: set[str] = set()
        with open(hfile, "r", encoding="utf-8-sig") as f:
            for idx, line in enumerate(f):
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if not isinstance(rec, dict):
                    continue
                rid = str(rec.get("id") or "").strip()
                if not rid or rid in seen_ids:
                    rid = _make_stable_id(rec, idx)
                    while rid in seen_ids:
                        rid = f"gen_{idx + 1:04d}_{uuid.uuid4().hex[:6]}"
                    rec["id"] = rid
                    changed = True
                seen_ids.add(rid)
                if "bookmarked" not in rec:
                    rec["bookmarked"] = False
                    changed = True
                if "source_gen_id" not in rec:
                    rec["source_gen_id"] = None
                    changed = True
                recs.append(rec)

        if changed:
            bak = hfile.with_suffix(".jsonl.bak")
            if not bak.is_file():
                try:
                    shutil.copyfile(hfile, bak)
                except OSError:
                    pass
            _rewrite_unlocked(recs)
        _MIGRATED_PATH = hfile_str
        return read_all()


def read_all() -> list[dict[str, Any]]:
    """Return all records in file order (oldest -> newest), mtime-cached."""
    with _LOCK:
        hfile = _history_file()
        hfile_str = str(hfile)
        try:
            st = os.stat(hfile)
            m: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
        except OSError:
            m = None
        if _CACHE["path"] != hfile_str or _CACHE["mtime"] != m:
            recs: list[dict[str, Any]] = []
            if hfile.is_file():
                with open(hfile, "r", encoding="utf-8-sig") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                            if isinstance(obj, dict):
                                recs.append(obj)
                        except Exception:
                            pass
            _CACHE["path"] = hfile_str
            _CACHE["mtime"] = m
            _CACHE["recs"] = recs
        return list(_CACHE["recs"])


def cleanup_temp_and_logs() -> int:
    """Clean old ComfyUI/input/edit_* temps (>7d) and trim logs (>10MB or >7d)."""
    now = time.time()
    removed = 0

    def _old(path: str, days: int) -> bool:
        try:
            return now - os.path.getmtime(path) > days * 86400
        except OSError:
            return False

    c_in = config.comfy_input()
    if os.path.isdir(c_in):
        try:
            entries = os.listdir(c_in)
        except OSError:
            entries = []
        for fn in entries:
            if fn.startswith("edit_"):
                p = os.path.join(c_in, fn)
                if os.path.isfile(p) and _old(p, FS_TMP_DAYS):
                    try:
                        os.remove(p)
                        removed += 1
                    except OSError:
                        pass

    logs_dir = config.ROOT_DIR / "logs"
    if logs_dir.is_dir():
        max_bytes = 10 * 1024 * 1024
        keep_tail = 1 * 1024 * 1024
        active_service_logs = {"ui_log.txt", "comfy_log.txt", "llm_log.txt"}
        try:
            log_entries = list(logs_dir.iterdir())
        except OSError:
            log_entries = []
        for lp in log_entries:
            if not lp.is_file() or lp.suffix.lower() not in (".log", ".txt"):
                continue
            if lp.name.lower() in active_service_logs:
                # Active service logs are rotated safely by fs_tray.py before spawn.
                continue
            tmp_path = lp.with_name(lp.name + ".trim.tmp")
            try:
                st = lp.stat()
                if st.st_size > max_bytes:
                    with lp.open("rb") as f:
                        start = max(0, st.st_size - keep_tail)
                        f.seek(start)
                        tail = f.read()
                    if start > 0 and tail:
                        nl_pos = tail.find(b"\n", 0, min(len(tail), 4096))
                        if nl_pos != -1:
                            tail = tail[nl_pos + 1 :]
                        else:
                            idx = 0
                            while idx < len(tail) and 0x80 <= tail[idx] <= 0xBF:
                                idx += 1
                            tail = tail[idx:]
                    with tmp_path.open("wb") as f:
                        f.write(tail)
                    os.replace(tmp_path, lp)
                    removed += 1
            except OSError:
                try:
                    if tmp_path.is_file():
                        tmp_path.unlink()
                except OSError:
                    pass

    return removed


def _norm_path(path_str: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path_str))))


def _referenced_files(recs: list[dict[str, Any]], skip_ids: set[str]) -> set[str]:
    out: set[str] = set()
    for r in recs:
        if r.get("id") in skip_ids:
            continue
        for k in ("ref", "out", "raw", "mask_file", "refs_files"):
            v = r.get(k)
            if isinstance(v, list):
                out.update(_norm_path(p) for p in v if p)
            elif v:
                out.add(_norm_path(str(v)))
    return out


def _is_inside_history_dir(path_str: str) -> bool:
    """Return True only if path_str resolves inside _history_dir()."""
    try:
        hdir_root = _history_dir().resolve()
        target = Path(path_str).resolve()
        return hdir_root in target.parents
    except OSError:
        return False


def _is_managed_history_ref(path_str: str) -> bool:
    """Return True only if path_str is inside history/refs/ (never delete external user originals)."""
    try:
        refs_root = (_history_dir() / "refs").resolve()
        target = Path(path_str).resolve()
        return refs_root in target.parents
    except OSError:
        return False


def _remove_record_files(rec: dict[str, Any], keep_norm: set[str]) -> None:
    """Remove out/raw/mask_file/refs_files and managed history/refs/ copy if not shared by another kept record."""
    doomed = [rec.get(k) for k in ("out", "raw", "mask_file")]
    ref_p = rec.get("ref")
    if ref_p and _is_managed_history_ref(str(ref_p)):
        doomed.append(ref_p)
    doomed += list(rec.get("refs_files") or [])
    for p in doomed:
        if not p:
            continue
        p_str = str(p)
        if _norm_path(p_str) not in keep_norm and _is_inside_history_dir(p_str) and os.path.isfile(p_str):
            try:
                os.remove(p_str)
            except OSError:
                pass
    # Also remove cached thumb for this record id
    rid = os.path.basename(str(rec.get("id") or ""))
    if rid:
        thumb = _history_dir() / "thumbs" / f"{rid}.webp"
        if thumb.is_file():
            try:
                thumb.unlink()
            except OSError:
                pass


def count_non_bookmarked() -> int:
    """Return count of non-bookmarked records eligible for Keep last N retention."""
    with _LOCK:
        recs = ensure_migrated()
        return sum(1 for r in recs if not r.get("bookmarked"))


def count_non_bookmarked_in_dir(dir_path: str | Path) -> int:
    """Count non-bookmarked records in an arbitrary target history directory without mutating cache."""
    hfile = Path(dir_path) / "history.jsonl"
    if not hfile.is_file():
        return 0
    cnt = 0
    try:
        with open(hfile, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict) and not obj.get("bookmarked"):
                    cnt += 1
    except OSError:
        return 0
    return cnt


def delete_records(ids: list[str]) -> int:
    """Delete records by id safely (preserving shared files and original ref)."""
    id_set = set(ids or [])
    if not id_set:
        return 0
    with _LOCK:
        recs = ensure_migrated()
        to_del = [r for r in recs if r.get("id") in id_set]
        if not to_del:
            return 0
        keep_norm = _referenced_files(recs, id_set)
        kept = [r for r in recs if r.get("id") not in id_set]
        _rewrite_unlocked(kept)
        for rec in to_del:
            _remove_record_files(rec, keep_norm)
        return len(to_del)


def apply_retention(limit: int) -> int:
    """Keep last N non-bookmarked records; bookmarked records are NEVER deleted and don't count toward N."""
    if limit <= 0:
        return 0
    with _LOCK:
        recs = ensure_migrated()
        regular = [r for r in recs if not r.get("bookmarked")]
        if len(regular) <= limit:
            return 0
        excess = len(regular) - limit
        doomed_ids = {r["id"] for r in regular[:excess]}
        keep_norm = _referenced_files(recs, doomed_ids)
        to_del = [r for r in recs if r.get("id") in doomed_ids]
        kept = [r for r in recs if r.get("id") not in doomed_ids]
        _rewrite_unlocked(kept)
        for rec in to_del:
            _remove_record_files(rec, keep_norm)
        return len(doomed_ids)


def toggle_bookmark(gen_id: str) -> dict[str, Any] | None:
    with _LOCK:
        recs = ensure_migrated()
        updated: list[dict[str, Any]] = []
        hit = None
        for rec in recs:
            if rec.get("id") == gen_id:
                new_rec = dict(rec)
                new_rec["bookmarked"] = not bool(rec.get("bookmarked"))
                hit = new_rec
                updated.append(new_rec)
            else:
                updated.append(rec)
        if hit is None:
            return None
        _rewrite_unlocked(updated)
        return {"id": hit["id"], "bookmarked": bool(hit["bookmarked"])}


def set_bookmarks(ids: list[str], bookmarked: bool) -> dict[str, Any]:
    """Batch-set bookmark state for multiple records in a single rewrite."""
    id_set = set(ids or [])
    flag = bool(bookmarked)
    if not id_set:
        return {"updated": 0, "bookmarked": flag}
    with _LOCK:
        recs = ensure_migrated()
        updated: list[dict[str, Any]] = []
        changed = 0
        for rec in recs:
            if rec.get("id") in id_set:
                new_rec = dict(rec)
                if bool(new_rec.get("bookmarked")) != flag:
                    changed += 1
                new_rec["bookmarked"] = flag
                updated.append(new_rec)
            else:
                updated.append(rec)
        if changed > 0:
            _rewrite_unlocked(updated)
        return {"updated": changed, "bookmarked": flag}


def _save_image_copy(src: str | None, folder: Path, base: str, suffix: str = "", fmt: str = "png") -> str | None:
    if not src or not os.path.isfile(src):
        return None
    folder.mkdir(parents=True, exist_ok=True)
    use_webp = fmt.lower() == "webp"
    ext = ".webp" if use_webp else ".png"
    dst = folder / f"{base}{suffix}{ext}"
    if use_webp:
        from PIL import Image, ImageOps

        with Image.open(src) as im:
            oriented = ImageOps.exif_transpose(im)
            oriented.save(dst, format="WEBP", quality=95)
    else:
        from PIL import Image, ImageOps

        with Image.open(src) as im:
            orientation = im.getexif().get(274, 1)
            if (im.format or "").upper() == "PNG" and orientation in (None, 1):
                shutil.copyfile(src, dst)
            else:
                oriented = ImageOps.exif_transpose(im)
                out_im = oriented if oriented.mode in ("1", "L", "LA", "P", "RGB", "RGBA", "I", "I;16") else oriented.convert("RGB")
                out_im.save(dst, format="PNG")
    return str(dst)


def log_generation(
    tab: str,
    prompt: str,
    params: dict[str, Any],
    ref_path: str | None = None,
    out_path: str | None = None,
    prompt_raw: str | None = None,
    raw_path: str | None = None,
    mask_path: str | None = None,
    ref_files: list[str | None] | None = None,
    source_gen_id: str | None = None,
    *,
    finalization_key: tuple[str, str] | None = None,
    _skip_retention: bool = False,
) -> dict[str, Any]:
    """Append a new generation record, respecting config.save_format() and Keep last N."""
    with _LOCK:
        if finalization_key is not None:
            existing = get_finalized_generation(*finalization_key)
            if existing is not None:
                return existing
        hdir = _history_dir()
        fmt = config.save_format()
        base = f"{time.strftime('%Y%m%d_%H%M%S')}_{tab}_{uuid.uuid4().hex[:6]}"

        ref_saved = _save_image_copy(ref_path, hdir / "refs", base, fmt="png")
        out_saved = _save_image_copy(out_path, hdir / "out", base, fmt=fmt)
        raw_saved = _save_image_copy(raw_path, hdir / "raw", base, suffix="_raw", fmt=fmt)
        mask_saved = _save_image_copy(mask_path, hdir / "masks", base, suffix="_mask", fmt="png")
        refs_saved: list[str | None] = []
        for i, p in enumerate(ref_files or []):
            saved = _save_image_copy(p, hdir / "refs_extra", base, suffix=f"_ref{i + 2}", fmt="png")
            refs_saved.append(saved)

        recs = ensure_migrated()
        gen_id = f"gen_{len(recs) + 1:04d}_{uuid.uuid4().hex[:6]}"
        rec = {
            "id": gen_id,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "tab": tab,
            "prompt": prompt,
            "prompt_raw": prompt_raw or prompt,
            "params": params,
            "ref": ref_saved,
            "out": out_saved,
            "raw": raw_saved,
            "mask_file": mask_saved,
            "refs_files": refs_saved,
            "bookmarked": False,
            "source_gen_id": source_gen_id,
        }
        if finalization_key is not None:
            rec["queue_job_id"], rec["comfy_prompt_id"] = finalization_key
            updated = [*recs, rec]
            limit = 0 if _skip_retention else config.history_limit()
            unbookmarked = [r["id"] for r in updated if not r.get("bookmarked")]
            doomed_ids = set(unbookmarked[:-limit]) if limit > 0 else set()
            kept = [r for r in updated if r["id"] not in doomed_ids]
            _rewrite_unlocked(kept)
            if doomed_ids:
                keep_norm = _referenced_files(kept, set())
                for old_rec in updated:
                    if old_rec["id"] in doomed_ids:
                        _remove_record_files(old_rec, keep_norm)
            return rec
        hfile = _history_file()
        hfile.parent.mkdir(parents=True, exist_ok=True)
        needs_leading_nl = False
        if hfile.is_file() and hfile.stat().st_size > 0:
            with open(hfile, "rb") as rf:
                rf.seek(-1, os.SEEK_END)
                needs_leading_nl = rf.read(1) != b"\n"
        with open(hfile, "a", encoding="utf-8", newline="\n") as f:
            if needs_leading_nl:
                f.write("\n")
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        _invalidate_cache()

        if not _skip_retention:
            lim = config.history_limit()
            if lim > 0:
                apply_retention(lim)
        return rec


def get_finalized_generation(job_id: str, prompt_id: str) -> dict[str, Any] | None:
    return next(
        (rec for rec in reversed(ensure_migrated())
         if rec.get("queue_job_id") == job_id and rec.get("comfy_prompt_id") == prompt_id),
        None,
    )


def get_record(gen_id: str) -> dict[str, Any] | None:
    recs = ensure_migrated()
    for r in recs:
        if r.get("id") == gen_id:
            return r
    return None


def _norm_lora(val: Any) -> str | None:
    s = str(val or "").strip()
    if not s or s.startswith("("):
        return None
    return s


def _norm_model(params: dict[str, Any]) -> str:
    m = str(params.get("model") or "uc_int8").strip()
    return m or "uc_int8"


def normalize_params(params: dict[str, Any]) -> dict[str, Any]:
    """Normalize legacy params (breast_size -> sliders map, '(без LoRA)' -> None)."""
    p = dict(params or {})
    p["lora"] = _norm_lora(p.get("lora"))
    p["model"] = _norm_model(p)
    if "sliders" not in p and p.get("breast_size") is not None:
        try:
            bv = float(p["breast_size"])
            if abs(bv) > 1e-9:
                defs = sliders_mod.load()
                if defs:
                    p["sliders"] = {defs[0]["id"]: bv}
        except (TypeError, ValueError):
            pass
    return p


def list_records(
    offset: int = 0,
    limit: int = 40,
    bookmarked_only: bool = False,
    model_filter: str = "all",
    lora_filter: str = "all",
    query: str = "",
) -> dict[str, Any]:
    """Return newest-first paginated Library listing with filter facets and optional text/seed search."""
    all_recs = [r for r in ensure_migrated() if r.get("out") and os.path.isfile(str(r["out"]))]
    total_all = len(all_recs)
    bookmarked_count = sum(1 for r in all_recs if r.get("bookmarked"))

    models_set: set[str] = set()
    loras_set: set[str] = set()
    for r in all_recs:
        p = r.get("params") or {}
        models_set.add(_norm_model(p))
        lr = _norm_lora(p.get("lora"))
        if lr:
            loras_set.add(lr)

    q_low = (query or "").strip().lower()
    filtered: list[tuple[int, dict[str, Any]]] = []
    for idx, r in enumerate(all_recs):
        if bookmarked_only and not r.get("bookmarked"):
            continue
        p = r.get("params") or {}
        model_val = _norm_model(p)
        if model_filter != "all" and model_val != model_filter:
            continue
        lr = _norm_lora(p.get("lora"))
        if lora_filter == "__none__":
            if lr is not None:
                continue
        elif lora_filter != "all" and lr != lora_filter:
            continue
        if q_low:
            haystack = " ".join(
                str(x)
                for x in (
                    idx + 1,
                    f"#{idx + 1}",
                    r.get("prompt") or "",
                    r.get("prompt_raw") or "",
                    p.get("seed") if p.get("seed") is not None else "",
                    model_val,
                    lr or "",
                )
            ).lower()
            if q_low not in haystack:
                continue
        filtered.append((idx + 1, r))

    filtered.reverse()  # newest first
    total = len(filtered)
    page = filtered[offset : offset + limit]

    items = []
    for seq_num, r in page:
        p = normalize_params(r.get("params") or {})
        items.append(
            {
                "id": r["id"],
                "seq": seq_num,
                "ts": r.get("ts", ""),
                "tab": r.get("tab", "qwen"),
                "bookmarked": bool(r.get("bookmarked")),
                "model": p.get("model", "uc_int8"),
                "lora": p.get("lora"),
                "prompt_raw": r.get("prompt_raw") or r.get("prompt") or "",
                "thumb_url": f"/media/history/{r['id']}/thumb",
                "out_url": f"/media/history/{r['id']}/out",
                "has_raw": bool(r.get("raw") and os.path.isfile(str(r["raw"]))),
                "has_ref": bool(r.get("ref") and os.path.isfile(str(r["ref"]))),
                "has_mask": bool(r.get("mask_file") and os.path.isfile(str(r["mask_file"]))),
                "queue_job_id": r.get("queue_job_id"),
            }
        )

    return {
        "total": total,
        "total_all": total_all,
        "bookmarked_count": bookmarked_count,
        "models": sorted(models_set),
        "loras": sorted(loras_set),
        "items": items,
    }


def get_record_detail(gen_id: str) -> dict[str, Any] | None:
    all_recs = ensure_migrated()
    seq_num = 0
    visible_idx = 0
    rec = None
    for idx, r in enumerate(all_recs):
        is_vis = bool(r.get("out") and os.path.isfile(str(r["out"])))
        if is_vis:
            visible_idx += 1
        if r.get("id") == gen_id:
            seq_num = visible_idx if is_vis else (idx + 1)
            rec = r
            break
    if rec is None:
        return None

    p = normalize_params(rec.get("params") or {})
    raw_refs = list(rec.get("refs_files") or [])
    has_ref2 = len(raw_refs) >= 1 and bool(raw_refs[0]) and os.path.isfile(str(raw_refs[0]))
    has_ref3 = len(raw_refs) >= 2 and bool(raw_refs[1]) and os.path.isfile(str(raw_refs[1]))
    refs_files = [rf for rf in raw_refs if rf and os.path.isfile(str(rf))]
    has_out = bool(rec.get("out") and os.path.isfile(str(rec["out"])))
    has_raw = bool(rec.get("raw") and os.path.isfile(str(rec["raw"])))
    has_ref = bool(rec.get("ref") and os.path.isfile(str(rec["ref"])))
    has_mask = bool(rec.get("mask_file") and os.path.isfile(str(rec["mask_file"])))

    width = height = None
    if has_out:
        try:
            from PIL import Image

            with Image.open(rec["out"]) as im:
                width, height = im.size
        except Exception:
            pass

    src_id = rec.get("source_gen_id")
    source_gen_seq = None
    if src_id:
        vis_src_idx = 0
        for idx, r in enumerate(all_recs):
            is_vis_r = bool(r.get("out") and os.path.isfile(str(r["out"])))
            if is_vis_r:
                vis_src_idx += 1
            if r.get("id") == src_id:
                source_gen_seq = vis_src_idx if is_vis_r else (idx + 1)
                break

    return {
        "id": rec["id"],
        "seq": seq_num,
        "ts": rec.get("ts", ""),
        "tab": rec.get("tab", "qwen"),
        "bookmarked": bool(rec.get("bookmarked")),
        "source_gen_id": src_id,
        "source_gen_seq": source_gen_seq,
        "prompt": rec.get("prompt") or "",
        "prompt_raw": rec.get("prompt_raw") or rec.get("prompt") or "",
        "params": p,
        "width": width,
        "height": height,
        "has_out": has_out,
        "has_raw": has_raw,
        "has_ref": has_ref,
        "has_mask": has_mask,
        "refs_count": len(refs_files),
        "urls": {
            "out": f"/media/history/{rec['id']}/out" if has_out else None,
            "raw": f"/media/history/{rec['id']}/raw" if has_raw else None,
            "ref": f"/media/history/{rec['id']}/ref" if has_ref else None,
            "mask": f"/media/history/{rec['id']}/mask" if has_mask else None,
            "ref2": f"/media/history/{rec['id']}/ref2" if has_ref2 else None,
            "ref3": f"/media/history/{rec['id']}/ref3" if has_ref3 else None,
            "thumb": f"/media/history/{rec['id']}/thumb" if has_out else None,
        },
    }


_SAFE_REF_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


def resolve_media_path(gen_id: str, kind: str) -> str | None:
    """Resolve an allowed media path for a history record (with containment and raster checks)."""
    rec = get_record(gen_id)
    if not rec:
        return None
    if kind == "thumb":
        return get_or_create_thumb(rec)
    if kind == "out":
        p = rec.get("out")
    elif kind == "raw":
        p = rec.get("raw")
    elif kind == "ref":
        p = rec.get("ref")
    elif kind == "mask":
        p = rec.get("mask_file")
    elif kind in ("ref2", "ref3"):
        idx = 0 if kind == "ref2" else 1
        rfs = rec.get("refs_files") or []
        p = rfs[idx] if idx < len(rfs) else None
    else:
        return None
    if not p:
        return None
    p_str = str(p)
    if not os.path.isfile(p_str):
        return None
    if kind == "ref":
        if not (_is_inside_history_dir(p_str) or os.path.splitext(p_str)[1].lower() in _SAFE_REF_EXTS):
            return None
    elif not _is_inside_history_dir(p_str):
        return None
    return p_str


def get_or_create_thumb(rec: dict[str, Any]) -> str | None:
    """Lazily generate and cache a 320px WebP thumbnail in history/thumbs/{id}.webp."""
    src = rec.get("out")
    if not src or not os.path.isfile(str(src)):
        return None
    rid = os.path.basename(str(rec.get("id") or ""))
    if not rid:
        return str(src)
    thumbs_dir = _history_dir() / "thumbs"
    thumb_path = thumbs_dir / f"{rid}.webp"
    if thumb_path.is_file():
        return str(thumb_path)
    tmp = thumbs_dir / f"{rid}.{uuid.uuid4().hex[:8]}.webp.tmp"
    try:
        from PIL import Image

        thumbs_dir.mkdir(parents=True, exist_ok=True)
        with Image.open(str(src)) as im:
            im.thumbnail((320, 320), Image.Resampling.LANCZOS)
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGB")
            im.save(tmp, format="WEBP", quality=82)
        os.replace(tmp, thumb_path)
        return str(thumb_path)
    except Exception:
        try:
            if tmp.is_file():
                tmp.unlink()
        except OSError:
            pass
        return str(thumb_path) if thumb_path.is_file() else str(src)


# ── Orphan scan & import (ComfyUI/output/qwen_*.png) ─────────────────────────

def scan_orphans() -> list[dict[str, Any]]:
    """Find full-frame qwen_* outputs in ComfyUI/output not yet imported into history."""
    out_dir = Path(config.comfy_output())
    if not out_dir.is_dir():
        return []

    recs = ensure_migrated()
    imported_names: set[str] = set()
    for r in recs:
        params = r.get("params") or {}
        for key in ("orphan_source", "comfy_output_file"):
            orig = params.get(key)
            if orig:
                imported_names.add(str(orig).lower())
        if r.get("out"):
            imported_names.add(os.path.basename(str(r["out"])).lower())

    entries: list[tuple[float, Path, os.stat_result]] = []
    try:
        for entry in out_dir.iterdir():
            try:
                if not entry.is_file():
                    continue
                st = entry.stat()
                entries.append((st.st_mtime, entry, st))
            except OSError:
                continue
    except OSError:
        return []

    entries.sort(key=lambda item: item[0], reverse=True)
    orphans: list[dict[str, Any]] = []
    for _mtime, entry, st in entries:
        name = entry.name
        low = name.lower()
        if not low.startswith(("qwen_", "flux2_", "zimage_")) or low.startswith(("qwen_raw_", "flux2_raw_", "zimage_raw_")):
            continue
        if not low.endswith((".png", ".webp", ".jpg", ".jpeg")):
            continue
        if low in imported_names:
            continue
        orphans.append(
            {
                "filename": name,
                "path": str(entry),
                "size_kb": round(st.st_size / 1024, 1),
                "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
            }
        )
    return orphans


def import_orphans_with_stats() -> dict[str, int]:
    """Copy unimported ComfyUI/output render files into history/out/ and log them with stats."""
    with _IMPORT_LOCK:
        orphans = scan_orphans()
        skipped_limit = 0
        lim = config.history_limit()
        if lim > 0:
            existing_non_bm = count_non_bookmarked()
            room = max(0, lim - existing_non_bm)
            if room <= 0:
                return {"imported": 0, "skipped_limit": len(orphans)}
            if len(orphans) > room:
                skipped_limit = len(orphans) - room
                orphans = orphans[:room]
        count = 0
        for item in reversed(orphans):
            try:
                fname_low = str(item.get("filename") or "").lower()
                if fname_low.startswith("flux2_"):
                    model_hint = "flux2_klein"
                elif fname_low.startswith("zimage_"):
                    model_hint = "z_image_turbo"
                else:
                    model_hint = "uc_int8"
                log_generation(
                    tab="qwen",
                    prompt="(imported orphan from ComfyUI output)",
                    prompt_raw="(imported orphan)",
                    params={"model": model_hint, "orphan_source": item["filename"]},
                    out_path=item["path"],
                    _skip_retention=True,
                )
                count += 1
            except Exception as exc:
                print(f"[ORPHAN] failed to import {item['filename']}: {exc}", flush=True)
        if count > 0 and lim > 0:
            apply_retention(lim)
        return {"imported": count, "skipped_limit": skipped_limit}


def import_orphans() -> int:
    """Copy unimported ComfyUI/output render files into history/out/ and log them."""
    return import_orphans_with_stats()["imported"]
