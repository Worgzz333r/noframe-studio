# -*- coding: utf-8 -*-
"""NoFrame Studio — Prompt Pills CRUD (pills.json), thread-safe, unlimited count."""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from fs.core import config
from fs.core.config import ROOT_DIR

PILLS_FILE = str(ROOT_DIR / "pills.json")
_LOCK = threading.RLock()
_FIELDS = ("label", "text", "tip", "cat", "group", "hidden")


def locked() -> threading.RLock:
    """Return module RLock for atomic read-modify-write sequences."""
    return _LOCK


def new_id() -> str:
    return "p" + uuid.uuid4().hex[:8]


def load() -> list[dict[str, Any]]:
    """Read pills.json; missing or corrupted -> [] (corrupted backed up to .bak)."""
    with _LOCK:
        if not os.path.isfile(PILLS_FILE):
            return []
        for attempt in range(5):
            try:
                with open(PILLS_FILE, "r", encoding="utf-8-sig") as f:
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
                print(f"[PILLS] pills.json unreadable ({e}) — backing up to .bak", flush=True)
                try:
                    os.replace(PILLS_FILE, PILLS_FILE + ".bak")
                except OSError:
                    pass
                return []
        if not isinstance(data, list):
            return []
        return sanitize(data)


def save(pills_list: list[dict[str, Any]]) -> None:
    """Atomic write (unique tmp + fsync + os.replace retries) protected by RLock."""
    with _LOCK:
        config.atomic_write_text(Path(PILLS_FILE), json.dumps(pills_list, ensure_ascii=False, indent=1))


def sanitize(raw: Any) -> list[dict[str, Any]]:
    """Normalize raw pill entries: trim strings, ensure unique ids, drop invalid."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in raw if isinstance(raw, list) else []:
        if not isinstance(row, dict):
            continue
        label = str(row.get("label") or "").strip()
        text = str(row.get("text") or "").strip()
        if not label or not text:
            continue
        pid = str(row.get("id") or "").strip()
        if not pid or pid in seen:
            import hashlib

            base_pid = "p" + hashlib.sha1(f"{label}\0{text}".encode("utf-8")).hexdigest()[:8]
            pid = base_pid
            suffix = 1
            while pid in seen:
                pid = f"{base_pid}_{suffix}"
                suffix += 1
        seen.add(pid)
        out.append(
            {
                "id": pid,
                "label": label,
                "text": text,
                "tip": str(row.get("tip") or "").strip(),
                "cat": str(row.get("cat") or "").strip(),
                "group": str(row.get("group") or "").strip(),
                "hidden": bool(row.get("hidden")),
            }
        )
    return out


def _trimmed(**fields: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in _FIELDS:
        if key not in fields:
            continue
        val = fields[key]
        if key == "hidden":
            out[key] = bool(val)
        else:
            s = str(val or "").strip()
            if key in ("label", "text") and not s:
                raise ValueError(f"'{key}' cannot be empty")
            out[key] = s
    return out


def add(
    pills_list: list[dict[str, Any]],
    label: str,
    text: str,
    tip: str = "",
    cat: str = "",
    group: str = "",
    hidden: bool = False,
) -> list[dict[str, Any]]:
    fields = _trimmed(label=label, text=text, tip=tip, cat=cat, group=group, hidden=hidden)
    pill = {"id": new_id(), **fields}
    return list(pills_list) + [pill]


def update(pills_list: list[dict[str, Any]], pid: str, **fields: Any) -> list[dict[str, Any]]:
    trimmed = _trimmed(**fields)
    out: list[dict[str, Any]] = []
    hit = False
    for pill in pills_list:
        if pill["id"] == pid:
            pill = {**pill, **trimmed}
            hit = True
        out.append(pill)
    if not hit:
        raise ValueError(f"Pill not found: {pid}")
    return out


def delete(pills_list: list[dict[str, Any]], pid: str) -> list[dict[str, Any]]:
    out = [p for p in pills_list if p["id"] != pid]
    if len(out) == len(pills_list):
        raise ValueError(f"Pill not found: {pid}")
    return out


def bulk_delete(pills_list: list[dict[str, Any]], ids: list[str]) -> list[dict[str, Any]]:
    id_set = set(ids)
    return [p for p in pills_list if p["id"] not in id_set]


def bulk_set_hidden(
    pills_list: list[dict[str, Any]], ids: list[str], hidden: bool
) -> list[dict[str, Any]]:
    id_set = set(ids)
    return [{**p, "hidden": bool(hidden)} if p["id"] in id_set else p for p in pills_list]


def move(pills_list: list[dict[str, Any]], pid: str, delta: int) -> list[dict[str, Any]]:
    index = next((i for i, p in enumerate(pills_list) if p["id"] == pid), None)
    if index is None:
        raise ValueError(f"Pill not found: {pid}")
    target = max(0, min(len(pills_list) - 1, index + int(delta)))
    if target == index:
        return list(pills_list)
    res = list(pills_list)
    res[index], res[target] = res[target], res[index]
    return res


def set_hidden(pills_list: list[dict[str, Any]], pid: str, hidden: bool) -> list[dict[str, Any]]:
    return update(pills_list, pid, hidden=bool(hidden))


def visible(pills_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [p for p in pills_list if not p.get("hidden")]


def active_texts(pills_list: list[dict[str, Any]], checked_ids: list[str] | set[str]) -> list[str]:
    checked = set(checked_ids or [])
    return [p["text"] for p in visible(pills_list) if p["id"] in checked]


def groups(pills_list: list[dict[str, Any]]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for pill in visible(pills_list):
        grp = pill.get("group", "")
        if grp:
            out.setdefault(grp, []).append(pill["id"])
    return out
