"""Рендер деталей історії: кеш мініатюр (data-URI), повнорозмірні
посилання через /gradio_api/file=, HTML-картка деталей запису.
(Виділено з app_comfy.py 2026-11-14, механічний спліт без зміни логіки.)"""
import os


_THUMB_CACHE = {}


def _thumb_file(path, height=176):
    """Мініатюра-ФАЙЛ для галереї: Gradio Gallery не приймає data-URI, а
    повнорозмірні PNG декодує при першому відкритті вкладки (лаги). Диск
    сам є кешем: імʼя = hash(шлях|mtime|height), перегенерація тільки коли
    файл результату змінився."""
    if not path:
        return None
    try:
        m = os.path.getmtime(path)
    except OSError:
        return None
    import hashlib
    key = hashlib.md5(f"{path}|{m}|{height}".encode()).hexdigest()[:16]
    try:
        from history import HISTORY_DIR
        tdir = os.path.join(HISTORY_DIR, "thumbs")
        os.makedirs(tdir, exist_ok=True)
        tp = os.path.join(tdir, f"t_{key}.jpg")
        if os.path.isfile(tp):
            return tp
        import io
        from PIL import Image
        with Image.open(path) as im:
            im = im.convert("RGB")
            w, h = im.size
            nh = min(height, h)
            nw = max(1, int(w * nh / h))
            im = im.resize((nw, nh))
            im.save(tp, "JPEG", quality=82)
        return tp
    except Exception:
        return None


def _thumb_b64(path, height=300):
    # кеш по (шлях, mtime) — деталі кликаються часто, JPEG переганяти щоразу дорого
    try:
        m = os.path.getmtime(path)
    except OSError:
        return ""
    key = (path, m, height)
    hit = _THUMB_CACHE.get(key)
    if hit is not None:
        return hit
    try:
        import io, base64
        from PIL import Image
        with Image.open(path) as im:
            im = im.convert("RGB")
            w, h = im.size
            nh = min(height, h)
            nw = max(1, int(w * nh / h))
            im = im.resize((nw, nh))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=82)
            b64 = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception:
        return ""
    if len(_THUMB_CACHE) > 400:
        _THUMB_CACHE.clear()
    _THUMB_CACHE[key] = b64
    return b64


def _file_url(path):
    """URL повного файлу через роздавання Gradio (allowed_paths у launch)."""
    if not path or not os.path.isfile(path):
        return None
    return "/gradio_api/file=" + path.replace("\\", "/")


def _details_html(rec):
    import html as _h
    figures = [
        ("Референс", rec.get("ref")),
        ("До апскейлу", rec.get("raw")),
        ("Результат", rec.get("out")),
    ]
    imgs = ""
    for cap, path in figures:
        thumb = _thumb_b64(path) if path else ""
        if not thumb:
            continue
        url = _file_url(path)
        click = (f' onclick="fsShowFull(\'{_h.escape(url, quote=True)}\')" '
                 f'style="cursor:zoom-in"' if url else "")
        imgs += (f'<figure><figcaption>{_h.escape(cap)}</figcaption>'
                 f'<img src="{thumb}"{click}></figure>')
    params = rec.get("params", {})
    prow = " &nbsp;·&nbsp; ".join(
        f"<b>{_h.escape(str(k))}</b>: {_h.escape(str(v))}" for k, v in params.items())
    return (f'<div class="fs-det-t">{_h.escape(str(rec.get("ts", "")))} · '
            f'{_h.escape(str(rec.get("tab", "")))}</div>'
            f'<div class="fs-det-imgs">{imgs}</div>'
            f'<div class="fs-det-params">{prow}</div>')
