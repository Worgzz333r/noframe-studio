"""
Filthy Studios — системний трей-менеджер сервісів.
Запуск: .venv/Scripts/pythonw.exe fs_tray.py   (без консольного вікна)
       або через filthy_studios.vbs (ярлик робочого столу)

Дизайн popup — 1:1 з HTML-макета (C:\\Users\\<USER>\\Downloads\\tray_popup.py).
"""

from __future__ import annotations
import os, sys, time, threading, webbrowser, subprocess, ctypes, ctypes.wintypes
import tkinter as tk
from urllib.request import urlopen
import pystray
from PIL import Image, ImageDraw, ImageTk

# Підклас win32-іконки pystray: правий клік показує наш tkinter-popup,
# лівий клік (як і раніше) виконує default-пункт меню.
if sys.platform == "win32":
    from pystray._win32 import Icon as _PyIcon, win32 as _pw

    class _FSIcon(_PyIcon):
        on_rclick = None   # колбек, виставляється у FSTray.run()

        def _on_notify(self, wparam, lparam):
            if lparam == _pw.WM_RBUTTONUP and self.on_rclick:
                self.on_rclick()
                return
            super()._on_notify(wparam, lparam)
else:
    _FSIcon = pystray.Icon

# ── Шляхи та порти ──────────────────────────────────────────────────────────
APP_DIR  = os.path.dirname(os.path.abspath(__file__))
VENV_PYC = os.path.join(APP_DIR, ".venv", "Scripts", "python.exe")

try:
    sys.path.insert(0, APP_DIR)
    import fs_config as _cfg
    COMFY_DIR = _cfg.comfy_dir()
    LLM_DIR   = _cfg.llm_dir()
except Exception:
    COMFY_DIR = r"D:\AI\ComfyUI"
    LLM_DIR   = r"D:\AI\llm"

COMFY_PORT = 8188
LLM_PORT   = 8081
UI_PORT    = 7860
NO_WINDOW  = getattr(subprocess, "CREATE_NO_WINDOW", 0)

COMFY_CMD = [VENV_PYC, "main.py", "--port", str(COMFY_PORT), "--cache-none"]
LLM_EXE   = os.path.join(LLM_DIR, "llama-server.exe")
LLM_CMD   = [LLM_EXE,
             "-m",       os.path.join(LLM_DIR, "models", "Qwen3-VL-4B-Q4_K_M.gguf"),
             "--mmproj", os.path.join(LLM_DIR, "models", "mmproj-F16.gguf"),
             "-ngl", "12", "--host", "127.0.0.1", "--port", str(LLM_PORT), "-c", "8192"]
UI_CMD    = [VENV_PYC, os.path.join(APP_DIR, "app_comfy.py")]

# ── Design tokens (синхрон з studio.css :root — оливковий редизайн) ──────────
# Якщо макет рестайлу змінить палітру — правиться ТІЛЬКИ цей dict (одне місце).
C = dict(bg="#17171a",        # --fs-card
         line="#27272c",      # --fs-line-0 (рамка і сепаратори)
         hover="#27272c",     # --fs-hover
         text="#ececee",      # --fs-text
         muted="#92929a",     # --fs-mut
         on="#34c759",        # крапка on — як fs-comfy.ready у шапці
         wait="#f5a524",      # крапка wait — бурштин хедера
         off="#4a4a53",       # --fs-line-3
         accent="#a3b350")    # --fs-acc (олива — штрихи іконок)
FF = "Segoe UI"
SCALE = 1.0   # dpi/96, виставляється у __main__ після створення root

def _S(px: int) -> int:
    """CSS-пікселі макета → фізичні пікселі екрана (DPI-скейл)."""
    return max(1, round(px * SCALE))

def _pick_font_family(root: "tk.Tk") -> str:
    """Перший наявний шрифт з піраміди — як у ZCode/браузера."""
    import tkinter.font as tkfont
    fams = set(tkfont.families(root))
    for cand in ("Segoe UI Variable Text", "Segoe UI Variable Display",
                 "Inter", "Roboto", "Segoe UI"):
        if cand in fams:
            return cand
    return "Segoe UI"


# ── Перевірка порту ──────────────────────────────────────────────────────────
def _port_alive(port: int, path: str = "/") -> bool:
    try:
        urlopen(f"http://127.0.0.1:{port}{path}", timeout=1.5)
        return True
    except Exception:
        return False


# ── Завершення процесу на порту ──────────────────────────────────────────────
def _kill_port(port: int) -> None:
    try:
        import psutil
        for conn in psutil.net_connections(kind="tcp"):
            if conn.status == psutil.CONN_LISTEN and conn.laddr.port == port and conn.pid:
                try:
                    p = psutil.Process(conn.pid)
                    p.terminate()
                    p.wait(timeout=8)
                except Exception:
                    try: p.kill()
                    except Exception: pass
    except ImportError:
        subprocess.run(
            ["powershell", "-Command",
             f"Stop-Process -Id (Get-NetTCPConnection -LocalPort {port} -State Listen"
             f" | Select-Object -ExpandProperty OwningProcess) -Force -ErrorAction SilentlyContinue"],
            creationflags=NO_WINDOW, timeout=10)


# ── Підняти існуюче вікно браузера з вкладкою UI ────────────────────────────
def _focus_ui_window(exact_only: bool = False) -> bool:
    """Шукає вікно браузера з відкритою вкладкою UI (за заголовком сторінки
    «Filthy Studios — …») і виводить його наперед. False — такого вікна немає,
    треба відкривати нову вкладку. exact_only — приймати ТІЛЬКИ точну сторінку
    апки («… Qwen Edit»), без фолбеку на будь-яку вкладку з «filthy studios»
    у заголовку (мокап тощо)."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p,
                                      ctypes.c_void_p)
        hits = []

        def _on_win(hwnd, _lparam):
            n = user32.GetWindowTextLengthW(hwnd)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                if "filthy studios" in buf.value.lower():
                    t = buf.value.lower()
                    hits.append((0 if "qwen edit" in t else 1, hwnd))
            return True

        user32.EnumWindows(EnumProc(_on_win), None)
        if not hits:
            return False
        # ранжуємо: точна сторінка апки (title «Filthy Studios — Qwen Edit»)
        # вище, бо будь-яка інша вкладка з «filthy studios» у заголовку
        # (наприклад, HTML-мокап трею) інакше перебиває фокус
        hits.sort(key=lambda pair: pair[0])
        if exact_only and hits[0][0] != 0:
            return False
        hwnd = hits[0][1]
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)   # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


# ── Запуск сервісів ──────────────────────────────────────────────────────────
def _logs() -> str:
    p = os.path.join(APP_DIR, "logs")
    os.makedirs(p, exist_ok=True)
    return p

def _start_comfy() -> None:
    if _port_alive(COMFY_PORT, "/queue"): return
    subprocess.Popen(COMFY_CMD, cwd=COMFY_DIR,
        stdout=open(os.path.join(_logs(), "comfy_log.txt"), "a"),
        stderr=subprocess.STDOUT, creationflags=NO_WINDOW)

def _start_llm() -> None:
    if _port_alive(LLM_PORT, "/health"): return
    subprocess.Popen(LLM_CMD, cwd=LLM_DIR,
        stdout=open(os.path.join(_logs(), "llm_log.txt"), "a"),
        stderr=subprocess.STDOUT, creationflags=NO_WINDOW)

def _ui_procs() -> list:
    """Процеси app_comfy.py, що живі зараз."""
    try:
        import psutil
        target = os.path.normcase(os.path.join(APP_DIR, "app_comfy.py"))
        out = []
        for p in psutil.process_iter(["cmdline"]):
            try:
                for a in (p.info["cmdline"] or []):
                    if os.path.normcase(a) == target:
                        out.append(p)
                        break
            except Exception:
                continue
        return out
    except ImportError:
        return []


def _ui_proc_alive() -> bool:
    """Чи вже працює процес app_comfy (може стартувати довго, порт ще ні)."""
    return bool(_ui_procs())


def _start_ui() -> None:
    if _port_alive(UI_PORT):
        # Існуюча вкладка: підняти вікно браузера з нею. Нова вкладка —
        # тільки якщо вікна з заголовком «Filthy Studios» немає.
        if not _focus_ui_window():
            webbrowser.open(f"http://127.0.0.1:{UI_PORT}")
        return
    procs = _ui_procs()
    if procs:
        try:
            oldest = min(p.create_time() for p in procs)
        except Exception:
            oldest = time.time()
        if time.time() - oldest > 90:
            # зомбі: процес є, порту немає, висить > 90с (напівмертвий після
            # падіння) — добиваємо і стартуємо наново, інакше play-кнопка
            # ніколи не зможе підняти UI
            for pr in procs:
                try: pr.terminate()
                except Exception: pass
            time.sleep(1.0)
        else:
            # UI вже стартує (повторний клік / «Запустити все») — другий
            # процес не спавнимо, просто чекаємо порт
            threading.Thread(target=_wait_open_ui, daemon=True).start()
            return
    # FS_STARTUP_BROWSER=1 — app_comfy НЕ відкриває свою вкладку (інакше
    # виходило дві: його inbrowser + наш _wait_open_ui)
    env = dict(os.environ, FS_STARTUP_BROWSER="1")
    subprocess.Popen(UI_CMD, cwd=APP_DIR, env=env,
        stdout=open(os.path.join(_logs(), "ui_log.txt"), "a"),
        stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
    threading.Thread(target=_wait_open_ui, daemon=True).start()

def _wait_open_ui() -> None:
    # Спершу перевірка, потім sleep — раніше sleep(2) ішов ДО першої
    # перевірки і додавав до 2с марного очікування після підйому порту
    for _ in range(240):
        if _port_alive(UI_PORT):
            # Рестарт: стара вкладка досі відкрита (мертва, з минулим
            # білдом) — підняти ЇЇ замість відкривання нової; вона оживе
            # сама: fsCheck у HEAD бачить новий FS_BUILD і робить reload.
            # Тільки точна сторінка апки («… Qwen Edit») — інакше фокус
            # міг би зʼїсти мокап/інша вкладка, а нова б не відкрилась.
            if _focus_ui_window(exact_only=True):
                return
            webbrowser.open(f"http://127.0.0.1:{UI_PORT}")
            return
        time.sleep(0.5)


# ── Іконка трею (логотип + 3 крапки статусу) ────────────────────────────────
_LOGO_PATH  = os.path.join(APP_DIR, "static", "logo_256.png")
_logo_cache: "Image.Image | None" = None

_DOT_RGB = {"on": (52, 199, 89, 255),     # #34c759
            "wait": (245, 165, 36, 255),  # #f5a524
            "off": (74, 74, 84, 255)}     # #4a4a54

def _make_tray_icon(states) -> "Image.Image":
    global _logo_cache
    if _logo_cache is None and os.path.exists(_LOGO_PATH):
        try:
            raw = Image.open(_LOGO_PATH).convert("RGBA")
            _logo_cache = raw.resize((64, 64), Image.LANCZOS)
        except Exception:
            pass

    base = _logo_cache.copy() if _logo_cache else Image.new("RGBA", (64, 64), (28, 28, 30, 255))
    d    = ImageDraw.Draw(base)

    for i, st in enumerate(states):
        x, y, r = 42 + i * 8, 57, 3
        d.ellipse([x-r-1, y-r-1, x+r+1, y+r+1], fill=(0, 0, 0, 160))
        d.ellipse([x-r, y-r, x+r, y+r], fill=_DOT_RGB[st])

    return base


# ── Кастомне popup-меню (1:1 з HTML-макета) ──────────────────────────────────
_dot_cache: dict = {}

def _dot_image(state: str, d: int) -> "ImageTk.PhotoImage":
    """Гладка крапка статусу. tk create_oval без антиаліасінгу на 8px
    виглядає як «недо-квадрат», тому малюємо PIL-ом з суперсемплінгом 4×
    і зводимо через LANCZOS — як border-radius:50% у браузері."""
    key = (state, d)
    if key not in _dot_cache:
        ss = 4
        img = Image.new("RGBA", (d * ss, d * ss), (0, 0, 0, 0))
        dr = ImageDraw.Draw(img)
        dr.ellipse([0, 0, d * ss - 1, d * ss - 1], fill=C[state])
        img = img.resize((d, d), Image.LANCZOS)
        _dot_cache[key] = ImageTk.PhotoImage(img)
    return _dot_cache[key]


_ic_cache: dict = {}

def _icon_photo(kind: str, fg: str, size: int) -> "ImageTk.PhotoImage":
    """Гладкі іконки через PIL з суперсемплінгом 4× — геометрія Tabler SVG
    юзера (player-stop, refresh; play — Tabler player-play для єдиного
    outline-стилю). tk create_* без AA — краї рвані."""
    key = (kind, fg, size)
    if key not in _ic_cache:
        ss = 4
        px = size * ss
        img = Image.new("RGBA", (px, px), (0, 0, 0, 0))
        dr = ImageDraw.Draw(img)
        k = px / 24.0
        w = max(1, round(2 * k))          # stroke-width 2 з SVG
        if kind == "stop":
            # ЗАЛИТИЙ заокруглений квадрат 6..18 (як було до Tabler-версії —
            # outline-квадрат юзеру не зайшов)
            dr.rounded_rectangle([6*k, 6*k, 18*k, 18*k], radius=2*k, fill=fg)
        elif kind == "play":
            # Tabler player-play FILLED: M6 4v16a1...l13-8...z — залитий
            # трикутник (6,4)→(6,20)→(~20.5,12), скруглення r=1 непомітне
            # на 12px рендері
            dr.polygon([(6*k, 4*k), (6*k, 20*k), (20.52*k, 12*k)], fill=fg)
        else:  # refresh — дві дуги r8.1 навколо (12,12) зі L-стрілками
            r = 8.1 * k
            bbox = [12*k - r, 12*k - r, 12*k + r, 12*k + r]
            dr.arc(bbox, start=202, end=353, fill=fg, width=w)     # верхня
            dr.line([(4*k, 5*k), (4*k, 9*k), (8*k, 9*k)],
                    fill=fg, width=w, joint="curve")               # стрілка ↖
            dr.arc(bbox, start=22, end=173, fill=fg, width=w)      # нижня
            dr.line([(20*k, 19*k), (20*k, 15*k), (16*k, 15*k)],
                    fill=fg, width=w, joint="curve")               # стрілка ↘
        img = img.resize((size, size), Image.LANCZOS)
        _ic_cache[key] = ImageTk.PhotoImage(img)
    return _ic_cache[key]


# Наскільки іконка менша за свою 24px кнопку (запуск/стоп помітно менші,
# перезапуск — трохи менший)
_ICON_SHRINK = {"stop": 0.80, "play": 0.80, "restart": 0.90}

class Icon(tk.Canvas):
    """Іконка-кнопка 24x24: stop / play / restart (PIL-рендер, гладкі).
    Сам гліф масштабується до центру кнопки за _ICON_SHRINK."""

    def __init__(self, master, kind, command, disabled=False):
        size = _S(24)
        super().__init__(master, width=size, height=size, bg=C["bg"],
                         highlightthickness=0, bd=0)
        self.kind, self.command, self.disabled = kind, command, disabled
        self._size = size
        self._inner = max(1, round(size * _ICON_SHRINK.get(kind, 0.85)))
        self._fg = C["off"] if disabled else C["muted"]
        self._img = _icon_photo(kind, self._fg, self._inner)
        self.create_image(size / 2, size / 2, anchor="center", image=self._img)
        if not disabled:
            self.configure(cursor="hand2")
            self.bind("<Enter>", lambda e: self._set(C["line"], C["text"]))
            self.bind("<Leave>", lambda e: self._set(C["bg"], C["muted"]))
            self.bind("<Button-1>", lambda e: self.command())

    def _set(self, bg, fg):
        self.configure(bg=bg)
        self._fg = fg
        self.delete("all")
        self._img = _icon_photo(self.kind, fg, self._inner)
        self.create_image(self._size / 2, self._size / 2,
                          anchor="center", image=self._img)


class TrayPopup:
    """Popup 1:1 з HTML-макета + заокруглені кутки (SetWindowRgn).

    services — callable, що повертає [{"name":…, "state": on|wait|off}, …]
    (викликається при кожному _build — popup живо оновлюється з монітора).
    """

    R = 16   # радіус кутків — паритет з --fs-r-card (16px карток апки)

    def __init__(self, root, services, cb):
        self.root, self.services, self.cb = root, services, cb
        self.win = None
        self._pos = None

    # ---------- публічне API ----------
    def show(self):
        if self.win:
            try: self.win.grab_release()
            except Exception: pass
            self.win.destroy()
        w = self.win = tk.Toplevel(self.root)
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        # toolwindow — прибирає вікно з панелі завдань і alt-tab
        try: w.attributes("-toolwindow", True)
        except Exception: pass
        w.configure(bg=C["line"])            # 1px рамка
        # withdraw до фінального geometry: вікно зʼявляється ОДРАЗУ на місці.
        # Це повністю обходить гонку мапінгу tk, коли geometry/регіон у момент
        # першого мапінгу скидали позицію в (0,0)
        w.withdraw()
        self.body = tk.Frame(w, bg=C["bg"], padx=_S(6), pady=_S(6))
        self.body.pack(padx=1, pady=1)
        self._build()
        self._place()
        w.deiconify()
        self._round()
        # надійне закриття кліком поза popup: FocusOut для overrideredirect
        # ненадійний, тому глобальний grab + координатна перевірка
        try: w.grab_set_global()
        except Exception:
            try: w.grab_set()
            except Exception: pass
        w.bind("<Button-1>", self._on_global_click)
        w.focus_force()
        w.bind("<FocusOut>", lambda e: self.hide())
        w.bind("<Escape>", lambda e: self.hide())

    def hide(self):
        if self.win:
            try: self.win.grab_release()
            except Exception: pass
            self.win.destroy()
            self.win = None

    def refresh(self):
        """Оновити стани не закриваючи popup (викликається з монітора)."""
        if self.win:
            self._build()
            if self._pos:
                self.win.geometry(f"+{self._pos[0]}+{self._pos[1]}")
            self._round()

    def _on_global_click(self, e):
        w = self.win
        if not w:
            return
        x, y = w.winfo_rootx(), w.winfo_rooty()
        ww, hh = w.winfo_width(), w.winfo_height()
        if not (x <= e.x_root < x + ww and y <= e.y_root < y + hh):
            self.hide()

    def _round(self):
        """Скруглення кутків (Win10: DWM-скруглень немає) + страховка позиції.
        show() показує вікно через withdraw→geometry→deiconify, тож позиція
        правильна з народження; тут чекаємо мапінгу і ставимо регіон, плюс
        SetWindowPos(_pos) як ремінь безпеки проти будь-якого тк-скоду."""
        w = self.win
        if not w:
            return
        if not w.winfo_ismapped():
            self.root.after(10, self._round)
            return
        try:
            ww, hh = w.winfo_width(), w.winfo_height()
            user32 = ctypes.windll.user32
            gdi32 = ctypes.windll.gdi32
            # справжній HWND топрівня — батько внутрішнього tk-вікна
            hwnd = user32.GetParent(w.winfo_id()) or w.winfo_id()
            rgn = gdi32.CreateRoundRectRgn(0, 0, ww + 1, hh + 1,
                                           2 * _S(self.R), 2 * _S(self.R))
            user32.SetWindowRgn(hwnd, rgn, True)
            x, y = self._pos if self._pos else (w.winfo_x(), w.winfo_y())
            SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE = 0x1, 0x4, 0x10
            user32.SetWindowPos(hwnd, 0, x, y, 0, 0,
                                SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
        except Exception:
            pass   # без регіону кутки лишаться прямими

    # ---------- побудова ----------
    def _build(self):
        for c in self.body.winfo_children():
            c.destroy()
        svcs = self.services()   # ОДИН знімок станів: рядки і лейбл узгоджені
        tk.Label(self.body, text="Filthy Studios", bg=C["bg"], fg=C["muted"],
                 font=(FF, 9), anchor="w", padx=_S(10), pady=_S(6)
                 ).pack(fill="x")

        for i, s in enumerate(svcs):
            self._service_row(i, s)

        self._sep()
        self._item("Відкрити у браузері", self.cb["open_browser"])
        running = any(s["state"] != "off" for s in svcs)
        self._item("Зупинити все" if running else "Запустити все",
                   self.cb["stop_all"] if running else self.cb["start_all"])
        self._sep()
        self._item("Вийти", self.cb["quit"], fg=C["muted"])

    def _service_row(self, i, s):
        row = tk.Frame(self.body, bg=C["bg"], height=_S(32), width=_S(248))
        row.pack(fill="x")
        row.pack_propagate(False)

        d = _S(8)
        dot = tk.Canvas(row, width=d, height=d, bg=C["bg"],
                        highlightthickness=0)
        dot.pack(side="left", padx=(_S(10), _S(10)))
        dot.create_image(0, 0, anchor="nw", image=_dot_image(s["state"], d))

        tk.Label(row, text=s["name"], bg=C["bg"], fg=C["text"], font=(FF, 10)
                 ).pack(side="left")

        acts = tk.Frame(row, bg=C["bg"])
        acts.pack(side="right", padx=(0, _S(16)))
        off, wait = s["state"] == "off", s["state"] == "wait"
        if off:
            Icon(acts, "play", lambda: self.cb["start"](i)).pack(side="left", padx=1)
        else:
            Icon(acts, "stop", lambda: self.cb["stop"](i), wait).pack(side="left", padx=1)
        Icon(acts, "restart", lambda: self.cb["restart"](i), off or wait
             ).pack(side="left", padx=1)

    def _item(self, text, command, fg=None):
        lbl = tk.Label(self.body, text=text, bg=C["bg"], fg=fg or C["text"],
                       font=(FF, 10), anchor="w", padx=_S(10), height=1,
                       cursor="hand2")
        lbl.pack(fill="x", ipady=_S(6))
        lbl.bind("<Enter>", lambda e: lbl.configure(bg=C["hover"]))
        lbl.bind("<Leave>", lambda e: lbl.configure(bg=C["bg"]))
        lbl.bind("<Button-1>", lambda e: (self.hide(), command()))

    def _sep(self):
        tk.Frame(self.body, bg=C["line"], height=1
                 ).pack(fill="x", padx=_S(4), pady=_S(6))

    @staticmethod
    def _cursor_pos() -> "tuple[int, int]":
        try:
            pt = ctypes.wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            return pt.x, pt.y
        except Exception:
            return 200, 200

    @staticmethod
    def _work_rect(mx: int, my: int) -> "tuple[int, int, int, int]":
        """Робоча область (без таскбара) монітора під точкою (mx,my).
        ВАЖЛИВО: у мульти-моніторі лівий екран має від'ємні координати —
        кламп у межі первинного монітора кидає popup у його лівий край."""
        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_long), ("rcMonitor", RECT),
                        ("rcWork", RECT), ("dwFlags", ctypes.c_long)]

        try:
            user32 = ctypes.windll.user32
            pt = ctypes.wintypes.POINT(mx, my)
            hmon = user32.MonitorFromPoint(pt, 2)   # MONITOR_DEFAULTTONEAREST
            info = MONITORINFO()
            info.cbSize = ctypes.sizeof(MONITORINFO)
            if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                rc = info.rcWork
                return rc.left, rc.top, rc.right, rc.bottom
        except Exception:
            pass
        # фолбек: первинний монітор
        try:
            sm = ctypes.windll.user32.GetSystemMetrics
            return 0, 0, sm(0), sm(1)
        except Exception:
            return 0, 0, 1920, 1080

    def _place(self):
        w = self.win
        w.update_idletasks()
        cx, cy = self._cursor_pos()
        # reqwidth/reqheight надійні і для withdrawn-вікна
        ww, hh = w.winfo_reqwidth(), w.winfo_reqheight()
        L, T, R, B = self._work_rect(cx, cy)
        x = cx - ww                    # як нативне меню: курсор у правому-нижньому кутку
        y = cy - hh - _S(8)
        x = max(L + _S(8), min(x, R - ww - _S(8)))
        y = max(T + _S(8), min(y, B - hh - _S(8)))
        w.geometry(f"{ww}x{hh}+{x}+{y}")
        self._pos = (x, y)   # refresh тримає позицію — popup не стрибає


# ── Сервіси ──────────────────────────────────────────────────────────────────
SERVICES = [  # (ключ, назва, порт, health-path, запуск)
    ("comfy", "ComfyUI",     COMFY_PORT, "/queue",  _start_comfy),
    ("llm",   "LLM Sidecar", LLM_PORT,   "/health", _start_llm),
    ("ui",    "Gradio UI",   UI_PORT,    "",        _start_ui),
]
_WAIT_SECS = 60   # скільки після кліку «Запустити» горить бурштинова крапка
                  # (холодний старт ComfyUI — 30-60с, 25 було замало)


# ── Головний клас ────────────────────────────────────────────────────────────
class FSTray:
    def __init__(self, root: tk.Tk):
        self.root      = root
        self.states    = ["off"] * len(SERVICES)
        self._last_start = {key: 0.0 for key, *_ in SERVICES}
        self._icon: "pystray.Icon | None" = None
        self._running  = True
        self._popup    = TrayPopup(root, self._svc_list, self._callbacks())

    # -- стани ---------------------------------------------------------------
    def _svc_list(self):
        return [{"name": name, "state": st}
                for (_, name, _, _, _), st in zip(SERVICES, self.states)]

    def _state(self, key, port, path):
        alive = _port_alive(port, path) if path else _port_alive(port)
        if alive:
            return "on"
        if time.time() - self._last_start.get(key, 0) < _WAIT_SECS:
            return "wait"
        return "off"

    def _poll_states(self) -> bool:
        new = [self._state(key, port, path) for key, _, port, path, _ in SERVICES]
        changed = new != self.states
        self.states = new
        return changed

    # -- колбеки popup --------------------------------------------------------
    def _callbacks(self):
        return {
            "start":        self._cb_start,
            "stop":         self._cb_stop,
            "restart":      self._cb_restart,
            "open_browser": lambda: threading.Thread(target=_start_ui, daemon=True).start(),
            "start_all":    self._cb_start_all,
            "stop_all":     self._cb_stop_all,
            "quit":         self._quit,
        }

    def _cb_start(self, i):
        key, *_ = SERVICES[i]
        self._last_start[key] = time.time()   # «wait» одразу, поки все не встане
        threading.Thread(target=self._spawn_clean, args=(i,), daemon=True).start()

    def _spawn_clean(self, i):
        """Чистий запуск: після недавнього кіла чекаємо, поки порт
        звільниться (а для UI — поки старий процес зникне). Без цього
        restart/повторний запуск програвав гонку умираючому процесу:
        _start_* бачив «порт живий» і не спавнив новий → сервіс виявлявся
        вбитий і НІКОЛИ не повертався."""
        key, _, port, path, fn = SERVICES[i]
        for _ in range(40):                    # до 10с на звільнення порту
            alive = _port_alive(port, path) if path else _port_alive(port)
            if not alive:
                break
            time.sleep(0.25)
        if key == "ui":
            for _ in range(40):                # і поки старий процес не зникне
                if not _ui_proc_alive():
                    break
                time.sleep(0.25)
        fn()

    def _cb_stop(self, i):
        key, _, port, _, _ = SERVICES[i]
        self._last_start[key] = 0.0
        threading.Thread(target=lambda: _kill_port(port), daemon=True).start()

    def _cb_restart(self, i):
        key, _, port, _, _ = SERVICES[i]
        self._last_start[key] = time.time()
        def _do():
            _kill_port(port)
            self._spawn_clean(i)               # чекає порт/процес сам
        threading.Thread(target=_do, daemon=True).start()

    def _cb_start_all(self):
        for i in range(len(SERVICES)):
            self._cb_start(i)

    def _cb_stop_all(self):
        for i in range(len(SERVICES)):
            self._cb_stop(i)

    def _quit(self) -> None:
        self._popup.hide()
        self._running = False
        if self._icon:
            try: self._icon.stop()
            except Exception: pass
        # Кіли у фоновому потоці — кожен wait(8s), у tk-потоці це фриз до ~24с
        def _shutdown():
            for _, _, port, _, _ in SERVICES:
                try: _kill_port(port)
                except Exception: pass
            self.root.after(0, self.root.quit)
        threading.Thread(target=_shutdown, daemon=True).start()

    # Фоновий моніторинг портів
    def _monitor(self) -> None:
        while self._running:
            changed = self._poll_states()
            if changed:
                if self._icon:
                    try:
                        self._icon.icon = _make_tray_icon(self.states)
                    except Exception:
                        pass
                # popup живе оновлюється (як render() у макеті)
                try:
                    self.root.after(0, self._popup.refresh)
                except Exception:
                    pass
            time.sleep(3)

    def run(self) -> None:
        # Автостарт всіх сервісів: стани покажуть «wait» поки порти піднімаються
        self._cb_start_all()
        # Моніторинг
        threading.Thread(target=self._monitor, daemon=True).start()

        # Трей-іконка: лівий клік = default-пункт (відкрити UI), правий клік
        # перехоплюється _FSIcon → наш tkinter-popup. Нативне меню лишається
        # мінімальним — тільки фолбек.
        icon_img = _make_tray_icon(self.states)
        self._icon = _FSIcon(
            "filthy_studios",
            icon_img,
            "Filthy Studios",
            menu=pystray.Menu(
                pystray.MenuItem(
                    "Відкрити Filthy Studios",
                    lambda icon, item: threading.Thread(target=_start_ui, daemon=True).start(),
                    default=True),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Вийти", lambda icon, item: self.root.after(0, self._quit)),
            ),
        )
        self._icon.on_rclick = lambda: self.root.after(0, self._popup.show)

        # pystray у фоновому треді, щоб не блокував tk.mainloop
        threading.Thread(target=self._icon.run, daemon=True).start()

        # tk.mainloop — головний луп для popup-вікон
        self.root.mainloop()


# ── Точка входу ─────────────────────────────────────────────────────────────
if __name__ == "__main__":
    os.makedirs(os.path.join(APP_DIR, "logs"), exist_ok=True)
    if sys.platform == "win32":
        # DPI-aware: без цього tkinter рендерить текст розмитим на скейлі
        # (Chrome/ZCode DPI-aware, тому шрифт у них «правильний»)
        try: ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try: ctypes.windll.user32.SetProcessDPIAware()
            except Exception: pass
    root = tk.Tk()
    root.withdraw()       # сховати головне вікно — лише трей
    FF = _pick_font_family(root)   # Segoe UI Variable / Inter / Roboto / Segoe UI
    SCALE = max(1.0, root.winfo_fpixels("1i") / 96.0)   # DPI-скейл макета
    FSTray(root).run()
