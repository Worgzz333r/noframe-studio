"""Шар історії: jsonl-записи, кеш по mtime, збереження копій файлів
(out/mask/refs), видалення, чистка, міграція темп-записів.
(Виділено з app_comfy.py 2026-11-14, механічний спліт без зміни логіки.)"""
import json
import os
import shutil
import threading
import time

from comfy_api import COMFY_OUT, COMFY_INPUT


HISTORY_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "history")
HISTORY_FILE = os.path.join(HISTORY_DIR, "history.jsonl")
_history_lock = threading.Lock()

# Ротейція: скільки днів тримати результати/референси/записи історії
# і темпові edit_* у ComfyUI/input (upload_image створює новий на кожен аплоад).
FS_HISTORY_DAYS = 30
FS_TMP_DAYS = 7


def cleanup_old_files():
    """При старті прибирає: edit_* у ComfyUI/input старші за FS_TMP_DAYS;
    результати в ComfyUI/output, референси в history/refs і записи
    history.jsonl старші за FS_HISTORY_DAYS."""
    now = time.time()

    def _old(path, days):
        try:
            return now - os.path.getmtime(path) > days * 86400
        except OSError:
            return False

    removed = 0
    if os.path.isdir(COMFY_INPUT):
        for fn in os.listdir(COMFY_INPUT):
            if fn.startswith("edit_"):
                p = os.path.join(COMFY_INPUT, fn)
                if os.path.isfile(p) and _old(p, FS_TMP_DAYS):
                    try:
                        os.remove(p)
                        removed += 1
                    except OSError:
                        pass

    cutoff = now - FS_HISTORY_DAYS * 86400
    for folder in (COMFY_OUT, os.path.join(HISTORY_DIR, "refs"),
                   os.path.join(HISTORY_DIR, "raw"),
                   os.path.join(HISTORY_DIR, "out"),
                   os.path.join(HISTORY_DIR, "masks"),
                   os.path.join(HISTORY_DIR, "refs_extra"),
                   os.path.join(HISTORY_DIR, "thumbs")):
        if os.path.isdir(folder):
            for fn in os.listdir(folder):
                p = os.path.join(folder, fn)
                if os.path.isfile(p) and _old(p, FS_HISTORY_DAYS):
                    try:
                        os.remove(p)
                        removed += 1
                    except OSError:
                        pass

    # запис історії: лишаємо свіжі; файли видалених записів і так не існують
    # (_visible_records їх ховає), тут лише щоб jsonl не ріс нескінченно
    if os.path.isfile(HISTORY_FILE):
        kept = []
        with open(HISTORY_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                try:
                    ts = time.mktime(time.strptime(rec.get("ts", ""), "%Y-%m-%d %H:%M:%S"))
                except ValueError:
                    ts = now  # незрозумілий запис — лишаємо
                if ts >= cutoff:
                    kept.append(line)
        tmp = HISTORY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(kept) + ("\n" if kept else ""))
        os.replace(tmp, HISTORY_FILE)

    # логи: триммо обидва старші за FS_TMP_DAYS або >10МБ (поки файл не
    # зайнятий живим редіректом — інакше тихо пропускаємо)
    logs_root = os.path.join(os.path.dirname(HISTORY_FILE), "logs")
    for ln in ("comfy_log.txt", "ui_log.txt"):
        lp = os.path.join(logs_root, ln)
        try:
            if not os.path.isfile(lp):
                continue
            if os.path.getsize(lp) > 10 * 1024 * 1024 or (
                    now - os.path.getmtime(lp) > FS_TMP_DAYS * 86400):
                with open(lp, "w", encoding="utf-8"):
                    pass
                removed += 1
        except OSError:
            pass

    if removed:
        print(f"cleanup: видалено старих файлів: {removed}")


def log_generation(tab, prompt, params, ref_path=None, out_path=None, prompt_raw=None,
                   raw_path=None, mask_path=None, ref_files=None):
    """Дописує запис про генерацію в history.jsonl; референс копіюється
    в history/refs/, рендер до апскейлу — в history/raw/, РЕЗУЛЬТАТ — в
    history/out/ (::_wait_output качає його в темп, який не живе довго),
    маска — в history/masks/, додаткові референси — в history/refs_extra/,
    щоб історія не залежала від темпових файлів і перегенерація була
    повною (з маскою і референсами)."""
    import uuid
    try:
        base = (time.strftime("%Y%m%d_%H%M%S") + "_" + tab + "_"
                + uuid.uuid4().hex[:6])

        def _copy(src, folder, suffix=""):
            if src and os.path.isfile(src):
                os.makedirs(folder, exist_ok=True)
                dst = os.path.join(folder, base + suffix + ".png")
                shutil.copyfile(src, dst)
                return dst
            return None

        ref_saved = _copy(ref_path, os.path.join(HISTORY_DIR, "refs"))
        out_saved = _copy(out_path, os.path.join(HISTORY_DIR, "out"))
        raw_saved = _copy(raw_path, os.path.join(HISTORY_DIR, "raw"),
                          suffix="_raw")
        mask_saved = _copy(mask_path, os.path.join(HISTORY_DIR, "masks"),
                           suffix="_mask")
        refs_saved = []
        for i, p in enumerate(ref_files or []):
            saved = _copy(p, os.path.join(HISTORY_DIR, "refs_extra"),
                          suffix=f"_ref{i + 2}")
            if saved:
                refs_saved.append(saved)
        rec = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "tab": tab,
               "prompt": prompt, "prompt_raw": prompt_raw or prompt,
               "params": params, "ref": ref_saved, "out": out_saved,
               "raw": raw_saved, "mask_file": mask_saved,
               "refs_files": refs_saved}
        with _history_lock:
            with open(HISTORY_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        print("history log error:", e)


def _log_and_return(tab, prompt, params, ref_path, path, seed_str, prompt_raw=None,
                    raw_path=None, mask_path=None, ref_files=None):
    try:
        log_generation(tab, prompt, params, ref_path, path, prompt_raw, raw_path,
                       mask_path=mask_path, ref_files=ref_files)
    except Exception as e:
        print("history log error:", e)
    return path, seed_str


# Кеш історії: перечитуємо jsonl лише коли змінився mtime файлу
# (запис, видалення, ротейція) — _history_records викликається часто.
_HIST_CACHE = {"mtime": None, "recs": []}


def _read_history_all():
    """Усі записи у порядку файлу (старі → нові), з кешем по mtime."""
    try:
        m = os.path.getmtime(HISTORY_FILE)
    except OSError:
        m = None
    if _HIST_CACHE["mtime"] != m:
        recs = []
        if os.path.isfile(HISTORY_FILE):
            with open(HISTORY_FILE, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            recs.append(json.loads(line))
                        except Exception:
                            pass
        _HIST_CACHE["mtime"], _HIST_CACHE["recs"] = m, recs
    return _HIST_CACHE["recs"]


def _history_records(limit=200):
    return list(reversed(_read_history_all()))[:limit]


def _rewrite_history(recs):
    """Атомарно перезаписує jsonl оновленим списком (у порядку файлу)."""
    with _history_lock:
        tmp = HISTORY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for rec in recs:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        os.replace(tmp, HISTORY_FILE)
    _HIST_CACHE["mtime"] = None  # кеш перечитає новий mtime при наступному виклику


def _unique_files(recs, skip_idx, keys):
    """Шляхи файлів у записах, крім skip_idx (щоб не видалити спільний файл)."""
    out = set()
    for j, r in enumerate(recs):
        if j == skip_idx:
            continue
        for k in keys:
            v = r.get(k)
            if isinstance(v, list):
                out.update(p for p in v if p)
            elif v:
                out.add(v)
    return out


def _delete_record(rec):
    """Видаляє запис історії; файли out/raw/mask/refs — тільки якщо на них
    не посилаються інші записи (референс оригіналу ніколи не видаляється)."""
    rec = rec or {}
    key = (rec.get("ts"), rec.get("out"))
    recs = _read_history_all()
    idx = next((i for i, r in enumerate(recs)
                if (r.get("ts"), r.get("out")) == key), None)
    if idx is None:
        return False
    keep = _unique_files(recs, idx, ("out", "raw", "mask_file", "refs_files"))
    doomed = [recs[idx].get(k) for k in ("out", "raw", "mask_file")]
    doomed += list(recs[idx].get("refs_files") or [])
    for p in doomed:
        if p and p not in keep and os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass
    _rewrite_history(recs[:idx] + recs[idx + 1:])
    return True


def _clear_history():
    """Окремі записи + їхні out/raw/mask/refs копії. Референси оригіналів
    не чіпаються (їх чистить 30-денна ротейція) — вони можуть бути
    єдиною копією вхідного фото."""
    recs = _read_history_all()
    for r in recs:
        doomed = [r.get(k) for k in ("out", "raw", "mask_file")]
        doomed += list(r.get("refs_files") or [])
        for p in doomed:
            if p and os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
    _rewrite_history([])


def _migrate_history_files():
    """Старі записи силалися на темпові файли _wait_output (::TEMP\\tmp*):
    копіюємо результат у history/out і переписуємо шлях, щоб повний
    перегляд і перегенерація не залежали від темп-файлів."""
    import uuid
    recs = _read_history_all()
    changed = 0
    out_dir = os.path.join(HISTORY_DIR, "out")
    for r in recs:
        p = r.get("out")
        if not p or not os.path.isfile(p) or p.startswith(HISTORY_DIR):
            continue
        os.makedirs(out_dir, exist_ok=True)
        dst = os.path.join(out_dir, time.strftime("%Y%m%d_%H%M%S")
                           + "_" + str(r.get("tab", "qwen")) + "_"
                           + uuid.uuid4().hex[:6] + ".png")
        try:
            shutil.copyfile(p, dst)
        except OSError:
            continue
        r["out"] = dst
        changed += 1
    if changed:
        _rewrite_history(recs)
        print(f"history migrate: {changed} результатів переписано в history/out")


def _visible_records(limit=60):
    """Записи, чиї файли результатів ще існують (спільний список для
    галереї та стану — щоб індекс кліку збігався)."""
    return [r for r in _history_records(300) if r.get("out") and os.path.isfile(r["out"])][:limit]


def _gallery_value(recs):
    # мініатюри-файли замість повнорозмірних PNG: перше відкриття вкладки
    # Історія без цього декодує всі результати повністю (1.5-3МБ кожен) —
    # лагає; 176px вистачає для клітинок 88px з object-fit:cover. Якщо
    # мініатюру зробити не вдалось — фолбек на шлях (як було).
    from ui_history import _thumb_file
    val = []
    for r in recs:
        out = r.get("out") or ""
        val.append((_thumb_file(out) or out,
                    f'{r.get("ts", "")} · {r.get("tab", "")}'))
    return val
