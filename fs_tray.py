"""
NoFrame Studio — system tray service manager.
Launch: .venv/Scripts/pythonw.exe fs_tray.py   (no console window)
        or via noframe_studio.vbs / start_studio.bat
"""

from __future__ import annotations
import os, sys, time, json, queue, re, secrets, shlex, socket, tempfile, threading, webbrowser, subprocess, ctypes, ctypes.wintypes, atexit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import tkinter as tk
from tkinter import filedialog
from urllib.parse import urlparse
from urllib.request import urlopen, Request, build_opener, ProxyHandler

_ORIG_URLOPEN = urlopen
_LOOPBACK_OPENER = build_opener(ProxyHandler({}))


def _open_local_url(req_or_url, timeout: float = 1.5):
    """Open loopback HTTP URLs bypassing Windows system proxies, while honoring mocked urlopen in tests."""
    if urlopen is not _ORIG_URLOPEN:
        return urlopen(req_or_url, timeout=timeout)
    return _LOOPBACK_OPENER.open(req_or_url, timeout=timeout)


def _is_ui_script_proc(proc, args: list[str], ui_target: str) -> bool:
    for a in args:
        if os.path.normcase(a) == ui_target:
            return True
        if os.path.basename(a).lower() == "app_comfy.py" and _proc_belongs_to_dir(proc, APP_DIR, args):
            return True
    return False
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
    from fs.core import config as _cfg
    COMFY_DIR = _cfg.comfy_dir()
    LLM_DIR   = _cfg.llm_dir()
except Exception:
    _cfg = None
    COMFY_DIR = os.path.abspath(os.path.join(APP_DIR, "..", "ComfyUI"))
    LLM_DIR   = os.path.abspath(os.path.join(APP_DIR, "..", "llm"))

_IPC_PORT = 0
_IPC_TOKEN = ""
_LLM_API_KEY = (os.environ.get("FS_LLM_API_KEY") or "").strip() or secrets.token_urlsafe(24)
IPC_FILE_PATH = os.path.join(
    os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(),
    "NoFrameStudio",
    "tray_ipc.json",
)

COMFY_PORT = 8188
LLM_PORT   = 8081
UI_PORT    = int(os.environ.get("FS_PORT", "7870") or "7870")
NO_WINDOW  = getattr(subprocess, "CREATE_NO_WINDOW", 0)
BG_WORKER_FLAGS = NO_WINDOW | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)

UI_CMD    = [VENV_PYC, os.path.join(APP_DIR, "app_comfy.py")]

# ── Design tokens (нейтральний сірий — без кольорового відтінку) ─────────────
C = dict(bg="#1b1b1b",               # Нейтральний темний фон
         line="#2e2e2e",             # Сепаратори і межі
         hover="#282828",            # Підсвічування рядків при наведенні
         text="#e3e3e3",             # Текст
         muted="#8f8f8f",            # Приглушений текст і неактивні іконки
         on="#22c55e",               # Смарагдова крапка активності
         wait="#f59e0b",             # Бурштинова крапка очікування
         off="#5c5c5c",              # Сіра крапка зупиненого сервісу
         accent="#a3b350",           # Оливковий акцент
         danger="#ff595a",           # Червоний акцент (ховер Вийти/Зупинити)
         danger_hover="#2a1d20",     # Тонке червоне підсвічування ховеру
         btn_stop_hover="#2d181b",   # Ховер кнопки Stop
         btn_restart_hover="#2b2416",# Ховер кнопки Restart
         btn_play_hover="#18281e")   # Ховер кнопки Play
FF = "Segoe UI"
SCALE = 1.0   # dpi/96, виставляється у __main__ після створення root


# ── Життєвий цикл: ТРЕЙ = ВЛАСНИК СТЕКУ («намертво») ────────────────────────
# Windows Job Object з KILL_ON_JOB_CLOSE: всі сервіси привʼязуються до job'а
# трею — смерть трею (крах / кілл / «Вийти») вбиває все дерево СИЛАМИ ОС.
# «Нема трея — нема проги» гарантоване навіть при kill -9, а не логікою коду.
_JOB_HANDLE = None
_TRAY_MUTEX_HANDLE = None
TRAY_MUTEX_NAME = "NoFrameStudioTrayMutex"
TRAY_JOB_NAME = "NoFrameStudioJob"      # іменований: прямі запуски самопривʼязуються
ERROR_ALREADY_EXISTS = 183

# Явні прототипи kernel32: дефолтний restype c_int обрізає 64-бітні HANDLE
# до сміття → SetInformation/Assign мовчки фейлились (грабля ctypes).
if sys.platform == "win32":
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.restype = ctypes.c_void_p
    _k32.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
    _k32.SetInformationJobObject.restype = ctypes.c_int
    _k32.SetInformationJobObject.argtypes = (ctypes.c_void_p, ctypes.c_int,
                                             ctypes.c_void_p, ctypes.c_uint32)
    _k32.AssignProcessToJobObject.restype = ctypes.c_int
    _k32.AssignProcessToJobObject.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    _k32.OpenJobObjectW.restype = ctypes.c_void_p
    _k32.OpenJobObjectW.argtypes = (ctypes.c_uint32, ctypes.c_int,
                                    ctypes.c_wchar_p)
    _k32.CreateMutexW.restype = ctypes.c_void_p
    _k32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int,
                                  ctypes.c_wchar_p)
    _k32.OpenMutexW.restype = ctypes.c_void_p
    _k32.OpenMutexW.argtypes = (ctypes.c_uint32, ctypes.c_int,
                                ctypes.c_wchar_p)
    _k32.OpenProcess.restype = ctypes.c_void_p
    _k32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
    _k32.CloseHandle.restype = ctypes.c_int
    _k32.CloseHandle.argtypes = (ctypes.c_void_p,)
else:
    _k32 = None


def _job_create():
    """Створити іменований job з kill-on-close. Один на життя трею, у __main__."""
    global _JOB_HANDLE
    if not _k32:
        return
    try:
        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in
                        ("ReadOperationCount", "WriteOperationCount",
                         "OtherOperationCount", "ReadTransferCount",
                         "WriteTransferCount", "OtherTransferCount")]

        class _BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", ctypes.c_uint32),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", ctypes.c_uint32),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", ctypes.c_uint32),
                        ("UIRestrictionsClass", ctypes.c_uint32),
                        ("IoInfo", IO_COUNTERS)]

        class _EXT(ctypes.Structure):
            # ⚠ БЕЗ окремого IoInfo: IoInfo ВЖЕ всередині _BASIC (64-112),
            # дубль давав sizeof 192 замість 144 → ERROR_BAD_LENGTH (24)
            _fields_ = [("Basic", _BASIC),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        h = _k32.CreateJobObjectW(None, TRAY_JOB_NAME)
        err1 = ctypes.get_last_error()
        info = _EXT()
        info.Basic.LimitFlags = 0x2000   # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _k32.SetInformationJobObject(h, 9, ctypes.byref(info),
                                          ctypes.sizeof(info))
        err2 = ctypes.get_last_error()
        _JOB_HANDLE = h if (h and ok) else None
        print(f"[JOB] handle={h} create_err={err1} setinfo_ok={ok} "
              f"setinfo_err={err2} sizeof(EXT)={ctypes.sizeof(info)}",
              flush=True)
    except Exception as e:
        _JOB_HANDLE = None
        print("[JOB] create EXC:", type(e).__name__, str(e)[:120], flush=True)


def _job_assign_handle(hproc):
    """Привʼязати щойно спавнений процес (Popen handle) до job'а трею."""
    if _JOB_HANDLE and hproc:
        try:
            _k32.AssignProcessToJobObject(_JOB_HANDLE, int(hproc))
        except Exception:
            pass


def _job_assign_pid(pid):
    """Адопція сироти: привʼязати ВЖЕ РОЗУМНИЙ процес до job'а трею
    (запущений з консолі/до краху попереднього трею — продовжує жити,
    але тепер помирає разом з треем)."""
    if not _JOB_HANDLE or not pid:
        return False
    try:
        PROCESS_SET_QUOTA, PROCESS_TERMINATE = 0x0100, 0x0001
        h = _k32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False,
                             int(pid))
        if not h:
            return False
        ok = bool(_k32.AssignProcessToJobObject(_JOB_HANDLE, h))
        _k32.CloseHandle(h)
        return ok
    except Exception:
        return False


def _has_port_arg(args: list[str], port: int) -> bool:
    """Strictly match --port <port> or --port=<port> in a process argv list."""
    p_str = str(port)
    for idx, tok in enumerate(args):
        if tok == f"--port={p_str}":
            return True
        if tok == "--port" and idx + 1 < len(args) and args[idx + 1] == p_str:
            return True
    return False


def _strip_outer_quotes(tok: str) -> str:
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
        return tok[1:-1]
    return tok


def _get_service_port(key: str, default_port: int) -> int:
    if _cfg:
        try:
            _maybe_reload_cfg()
            if key == "comfy":
                p = urlparse(_cfg.comfy_url()).port
                if p:
                    return int(p)
            elif key == "llm":
                p = urlparse(_cfg.llm_url()).port
                if p:
                    return int(p)
        except Exception:
            pass
    if key == "ui":
        env_p = os.environ.get("FS_PORT", "").strip()
        if env_p.isdigit():
            return int(env_p)
    return int(default_port)


def _is_path_under(path: str, root_dir: str) -> bool:
    if not path or not root_dir or not isinstance(path, str) or not isinstance(root_dir, str):
        return False
    try:
        norm_p = os.path.normcase(os.path.abspath(path))
        norm_r = os.path.normcase(os.path.abspath(root_dir))
        return os.path.commonpath([norm_p, norm_r]) == norm_r
    except (ValueError, OSError):
        return False


def _proc_belongs_to_dir(proc, target_dir: str, args: list[str] | None = None) -> bool:
    if not target_dir or not isinstance(target_dir, str):
        return False
    if args:
        for arg in args:
            if not isinstance(arg, str) or not arg:
                continue
            if os.path.isabs(arg) and _is_path_under(arg, target_dir):
                return True
    try:
        exe = proc.exe()
        if isinstance(exe, str) and _is_path_under(exe, target_dir):
            return True
    except Exception:
        pass
    try:
        cwd = proc.cwd()
        if isinstance(cwd, str) and _is_path_under(cwd, target_dir):
            return True
    except Exception:
        pass
    return False


def _adopt_orphans():
    """Сервіси, що живуть БЕЗ трею (запущені з консолі / хвости після
    краху попереднього трею), привʼязуються до цього трею. UI і Comfy —
    python-процеси (за cmdline), sidecar — llama-server.exe (за імʼям)."""
    if not _JOB_HANDLE:
        return
    import psutil
    ui_target = os.path.normcase(os.path.join(APP_DIR, "app_comfy.py"))
    comfy_port = _get_service_port("comfy", COMFY_PORT)
    comfy_dir = _get_comfy_dir()
    llm_dir = _get_llm_dir()
    for pr in psutil.process_iter():
        try:
            name = pr.name().lower()
            hit = None
            if name.startswith("python"):
                args = pr.cmdline() or []
                if _is_ui_script_proc(pr, args, ui_target):
                    hit = "UI"
                elif (
                    any(os.path.basename(a).lower() == "main.py" for a in args)
                    and _has_port_arg(args, comfy_port)
                    and _proc_belongs_to_dir(pr, comfy_dir, args)
                ):
                    hit = "ComfyUI"
            elif name == "llama-server.exe":
                args = pr.cmdline() or []
                if _proc_belongs_to_dir(pr, llm_dir, args):
                    hit = "sidecar"
            if hit and _job_assign_pid(pr.pid):
                print(f"[JOB] adopted orphan {hit} pid={pr.pid}", flush=True)
        except Exception:
            continue


def tray_already_running() -> bool:
    """Single-instance трею за named mutex: True = живий інший інстанс."""
    if not _k32:
        return False
    h = _k32.CreateMutexW(None, False, TRAY_MUTEX_NAME)
    exists = ctypes.get_last_error() == ERROR_ALREADY_EXISTS
    if h:
        _k32.CloseHandle(h)
    return bool(exists)


def tray_mutex_acquire():
    """Захопити mutex власності (initial owner) — тримаємо до смерті процесу."""
    if not _k32:
        return None
    h = _k32.CreateMutexW(None, True, TRAY_MUTEX_NAME)
    if h and ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        _k32.CloseHandle(h)
        return None
    return h


def _release_os_handles() -> None:
    """Звільнити Windows Job Object та Named Mutex перед перезапуском трею."""
    global _JOB_HANDLE, _TRAY_MUTEX_HANDLE
    if not _k32:
        _JOB_HANDLE = None
        _TRAY_MUTEX_HANDLE = None
        return
    for attr in ("_JOB_HANDLE", "_TRAY_MUTEX_HANDLE"):
        h = globals().get(attr)
        if h:
            try:
                _k32.CloseHandle(h)
            except Exception:
                pass
            globals()[attr] = None


def _write_ipc_file(port: int, token: str) -> None:
    """Атомарний запис координат IPC для виявлення активного трею іншими процесами."""
    try:
        os.makedirs(os.path.dirname(IPC_FILE_PATH), exist_ok=True)
        tmp = IPC_FILE_PATH + f".tmp.{os.getpid()}"
        payload = {
            "pid": os.getpid(),
            "port": port,
            "token": token,
            "time": time.time(),
        }
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(tmp, IPC_FILE_PATH)
    except Exception:
        pass


def _cleanup_ipc_file() -> None:
    """Видалити IPC-файл при завершенні роботи трею (тільки якщо цей процес є його власником)."""
    try:
        if os.path.isfile(IPC_FILE_PATH):
            with open(IPC_FILE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("pid") == os.getpid():
                os.remove(IPC_FILE_PATH)
    except Exception:
        pass


def _force_cleanup_ipc_file() -> None:
    """Примусово видалити IPC-файл (наприклад, при ліквідації завислих процесів)."""
    try:
        if os.path.isfile(IPC_FILE_PATH):
            os.remove(IPC_FILE_PATH)
    except Exception:
        pass


atexit.register(_cleanup_ipc_file)


def _try_activate_existing_instance(open_browser: bool = True) -> bool:
    """Якщо трей вже працює, надіслати IPC-сигнал на активацію замість мертвого MessageBox."""
    if not os.path.isfile(IPC_FILE_PATH):
        return False
    try:
        with open(IPC_FILE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        port = int(data.get("port") or 0)
        token = str(data.get("token") or "")
        pid = int(data.get("pid") or 0)
        if not port or not token:
            return False

        if pid:
            try:
                import psutil
                if not psutil.pid_exists(pid):
                    _force_cleanup_ipc_file()
                    return False
            except Exception:
                pass

        payload = json.dumps({"open_browser": bool(open_browser)}).encode("utf-8")
        req = Request(
            f"http://127.0.0.1:{port}/activate",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "X-FS-Token": token,
            },
            method="POST",
        )
        with _open_local_url(req, timeout=3.0) as resp:
            if resp.status == 200:
                print(f"[FS] Tray already running (PID {pid}). Sent activation signal.", flush=True)
                return True
    except Exception:
        pass
    return False


def _kill_stale_tray_instances() -> None:
    """Зупинити застарілі або завислі процеси fs_tray.py перед перезапуском."""
    try:
        import psutil
        skip_pids = {os.getpid(), os.getppid()}
        app_dir_norm = os.path.normcase(os.path.abspath(APP_DIR))
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                if p.pid in skip_pids:
                    continue
                name = (p.info.get("name") or "").lower()
                cmdline = p.info.get("cmdline") or []
                cmd_str = " ".join(cmdline).lower()
                if ("python" in name or "pythonw" in name) and "fs_tray.py" in cmd_str:
                    same_dir = any(_is_path_under(a, APP_DIR) for a in cmdline)
                    if not same_dir:
                        try:
                            same_dir = os.path.normcase(os.path.abspath(p.cwd())) == app_dir_norm
                        except Exception:
                            same_dir = False
                    if same_dir:
                        p.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass
    except Exception:
        pass
    _force_cleanup_ipc_file()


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
def _port_alive(port: int, path: str = "/api/health") -> bool:
    try:
        with _open_local_url(f"http://127.0.0.1:{port}{path}", timeout=1.5) as r:
            r.read(64)
        return True
    except Exception:
        return False


def _tcp_port_in_use(port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _is_noframe_ui_alive(port: int, timeout: float = 1.2) -> bool:
    """Verify port is served specifically by NoFrame Studio (status=='ok' and app/build_id match)."""
    try:
        with _open_local_url(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as r:
            if getattr(r, "status", 200) != 200:
                return False
            data = json.loads(r.read(4096).decode("utf-8"))
        if not isinstance(data, dict) or data.get("status") != "ok":
            return False
        app_id = data.get("app")
        if app_id is not None and app_id != "noframe_studio":
            return False
        return app_id == "noframe_studio" or bool(str(data.get("build_id") or "").strip())
    except Exception:
        return False


# ── Завершення процесу на порту ──────────────────────────────────────────────
_PYTHON_EXE_RX = re.compile(r"^python(?:3(?:\.\d+)?)?(?:\.exe)?$", re.IGNORECASE)


def _is_expected_service_proc(proc, key: str) -> bool:
    """Verify a process listening on a port actually belongs to the expected NoFrame Studio service."""
    try:
        name = (proc.name() or "").lower()
        args = proc.cmdline() or []
    except Exception:
        return False
    if key == "ui":
        ui_target = os.path.normcase(os.path.join(APP_DIR, "app_comfy.py"))
        return _is_ui_script_proc(proc, args, ui_target)
    if key == "comfy":
        return (
            name.startswith("python")
            and any(os.path.basename(a).lower() == "main.py" for a in args)
            and _proc_belongs_to_dir(proc, _get_comfy_dir(), args)
        )
    if key == "llm":
        return name == "llama-server.exe" and _proc_belongs_to_dir(proc, _get_llm_dir(), args)
    return True


def _request_ui_graceful_shutdown(port: int, timeout: float = 1.5) -> bool:
    """Ask app_comfy.py to exit cleanly so FastAPI lifespan runs before TerminateProcess."""
    if not _IPC_TOKEN:
        return False
    try:
        req = Request(
            f"http://127.0.0.1:{port}/api/internal/shutdown",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{port}",
                "X-FS-Token": _IPC_TOKEN,
            },
            method="POST",
        )
        with _open_local_url(req, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def _kill_port(port: int, service_key: str | None = None) -> None:
    try:
        import psutil
        targets = []
        seen_pids = set()
        for conn in psutil.net_connections(kind="tcp"):
            if conn.status == psutil.CONN_LISTEN and conn.laddr.port == port and conn.pid:
                if conn.pid in seen_pids:
                    continue
                seen_pids.add(conn.pid)
                try:
                    p = psutil.Process(conn.pid)
                    if service_key and not _is_expected_service_proc(p, service_key):
                        print(
                            f"[FS] Refusing to kill unrelated process on port {port} "
                            f"(pid={conn.pid}, expected={service_key}).",
                            flush=True,
                        )
                        continue
                    targets.extend(p.children(recursive=True))
                    targets.append(p)
                except Exception:
                    pass
        if service_key == "ui" and targets and _IPC_TOKEN:
            _request_ui_graceful_shutdown(port)
            _, alive = psutil.wait_procs(targets, timeout=6.0)
            targets = list(alive)
        for proc in targets:
            try:
                proc.terminate()
            except Exception:
                pass
        if targets:
            _, alive = psutil.wait_procs(targets, timeout=8)
            for proc in alive:
                try:
                    proc.kill()
                except Exception:
                    pass
    except ImportError:
        if service_key:
            return
        subprocess.run(
            ["powershell", "-Command",
             f"Stop-Process -Id (Get-NetTCPConnection -LocalPort {port} -State Listen"
             f" | Select-Object -ExpandProperty OwningProcess) -Force -ErrorAction SilentlyContinue"],
            creationflags=NO_WINDOW, timeout=10)


def _kill_service(key: str, port: int) -> None:
    """Зупинити сервіс за портом, а якщо залишились завислі процеси без порту — добити їх."""
    _kill_port(port, service_key=key)
    leftovers = _service_procs(key)
    if not leftovers:
        return
    try:
        import psutil
        targets = []
        seen_pids = set()
        for p in leftovers:
            try:
                for ch in p.children(recursive=True):
                    if ch.pid not in seen_pids:
                        seen_pids.add(ch.pid)
                        targets.append(ch)
            except Exception:
                pass
            if p.pid not in seen_pids:
                seen_pids.add(p.pid)
                targets.append(p)
        if key == "ui" and targets and _IPC_TOKEN:
            _request_ui_graceful_shutdown(port)
            _, alive = psutil.wait_procs(targets, timeout=6.0)
            targets = list(alive)
        for proc in targets:
            try:
                proc.terminate()
            except Exception:
                pass
        if targets:
            _, alive = psutil.wait_procs(targets, timeout=5)
            for proc in alive:
                try:
                    proc.kill()
                except Exception:
                    pass
    except ImportError:
        for proc in leftovers:
            try:
                proc.terminate()
            except Exception:
                pass


def _force_foreground(hwnd: int) -> None:
    """Bring a Win32 window handle to the foreground reliably across threads."""
    if sys.platform != "win32" or not hwnd:
        return
    u32 = ctypes.WinDLL("user32")
    u32.IsIconic.argtypes = (ctypes.c_void_p,)
    u32.ShowWindow.argtypes = (ctypes.c_void_p, ctypes.c_int)
    u32.GetForegroundWindow.restype = ctypes.c_void_p
    u32.GetWindowThreadProcessId.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    u32.GetWindowThreadProcessId.restype = ctypes.c_uint32
    u32.AttachThreadInput.argtypes = (ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int)
    u32.SetForegroundWindow.argtypes = (ctypes.c_void_p,)
    u32.BringWindowToTop.argtypes = (ctypes.c_void_p,)

    if u32.IsIconic(hwnd):
        u32.ShowWindow(hwnd, 9)   # SW_RESTORE
    else:
        u32.ShowWindow(hwnd, 5)   # SW_SHOW
    fg = u32.GetForegroundWindow()
    fg_tid = u32.GetWindowThreadProcessId(fg, None) if fg else 0
    tgt_tid = u32.GetWindowThreadProcessId(hwnd, None)
    if fg_tid and tgt_tid and fg_tid != tgt_tid:
        attached = bool(u32.AttachThreadInput(fg_tid, tgt_tid, 1))
        try:
            u32.SetForegroundWindow(hwnd)
            u32.BringWindowToTop(hwnd)
        finally:
            if attached:
                u32.AttachThreadInput(fg_tid, tgt_tid, 0)
    else:
        u32.SetForegroundWindow(hwnd)
        u32.BringWindowToTop(hwnd)


def _is_unsafe_win_path(raw: str) -> bool:
    if not raw or "\x00" in raw:
        return False if not raw else True
    if len(raw) >= 2 and raw[0] in ("\\", "/") and raw[1] in ("\\", "/"):
        return True
    if len(raw) >= 2 and raw[0].isalpha() and raw[1] == ":" and (len(raw) == 2 or raw[2] not in ("\\", "/")):
        return True
    if raw[0] in ("\\", "/"):
        return True
    return False


def _resolve_existing_dir(raw: str, fallback: str) -> str:
    """Resolve relative paths against APP_DIR and walk up to the nearest existing directory."""
    cleaned = (raw or "").strip()
    if _is_unsafe_win_path(cleaned):
        return fallback if os.path.isdir(fallback) else APP_DIR
    if cleaned and not os.path.isabs(cleaned):
        cleaned = os.path.abspath(os.path.join(APP_DIR, cleaned))
    cur = cleaned
    while cur and not os.path.isdir(cur):
        parent = os.path.dirname(cur)
        if parent == cur:
            cur = ""
            break
        cur = parent
    if cur and os.path.isdir(cur):
        return cur
    return fallback if os.path.isdir(fallback) else APP_DIR


# ── Підняти існуюче вікно браузера з вкладкою UI ────────────────────────────
def _focus_ui_window(exact_only: bool = False) -> bool:
    """Шукає вікно браузера з відкритою вкладкою UI (за заголовком сторінки
    «NoFrame Studio — …») і виводить його наперед. False — такого вікна немає,
    треба відкривати нову вкладку. exact_only — приймати ТІЛЬКИ точну сторінку
    апки («… — Edit» або legacy «… Qwen Edit»), без фолбеку на будь-яку вкладку з «noframe studio»
    у заголовку (мокап тощо)."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p,
                                      ctypes.c_void_p)
        user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.EnumWindows.argtypes = [EnumProc, ctypes.c_void_p]
        user32.EnumWindows.restype = ctypes.c_bool
        hits = []

        def _on_win(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n > 0:
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                t = buf.value.lower()
                if "noframe studio" in t and "starting noframe studio" not in t:
                    is_exact_ui = (
                        any(
                            f"noframe studio {dash} {tab}" in t
                            for dash in ("—", "-")
                            for tab in ("edit", "library", "studio", "settings")
                        )
                        or "qwen edit" in t
                    )
                    hits.append((0 if is_exact_ui else 1, hwnd))
            return True

        user32.EnumWindows(EnumProc(_on_win), None)
        if not hits:
            return False
        hits.sort(key=lambda pair: pair[0])
        if exact_only and hits[0][0] != 0:
            return False
        _force_foreground(hits[0][1])
        return True
    except Exception:
        return False


# ── Запуск сервісів ──────────────────────────────────────────────────────────
_CFG_MTIME_LOCK = threading.Lock()
_CFG_LAST_MTIME: float | None = None


def _maybe_reload_cfg() -> None:
    global _CFG_LAST_MTIME
    if not _cfg:
        return
    try:
        cfg_path = str(_cfg.APP_CONFIG_PATH)
        mtime = os.path.getmtime(cfg_path) if os.path.isfile(cfg_path) else None
    except OSError:
        mtime = None
    with _CFG_MTIME_LOCK:
        if mtime != _CFG_LAST_MTIME:
            try:
                _cfg.reload_config()
                if getattr(_cfg, "_CONFIG_LOAD_OK", True):
                    _CFG_LAST_MTIME = mtime
            except Exception:
                pass


def _logs() -> str:
    p = os.path.join(APP_DIR, "logs")
    os.makedirs(p, exist_ok=True)
    return p

def _get_comfy_dir() -> str:
    if _cfg:
        try:
            _maybe_reload_cfg()
            return _cfg.comfy_dir()
        except Exception:
            pass
    return COMFY_DIR


def _get_llm_dir() -> str:
    if _cfg:
        try:
            _maybe_reload_cfg()
            return _cfg.llm_dir()
        except Exception:
            pass
    return LLM_DIR


_SERVICE_ERRORS: dict[str, str] = {}
_SERVICE_ERROR_SEQ: dict[str, int] = {}
_SERVICE_ERR_LOCK = threading.Lock()
_ICON_LOCK = threading.Lock()
_SERVICE_LOCKS = {k: threading.Lock() for k in ("ui", "comfy", "llm")}
_QUIT_LOCK = threading.Lock()
_PORT_ALERT_OPEN = False
_PORT_ALERT_LOCK = threading.Lock()


def _show_port_conflict_alert(port: int) -> None:
    """Show a non-blocking Windows warning dialog (one at a time) when UI port is occupied."""
    global _PORT_ALERT_OPEN
    if sys.platform != "win32" or os.environ.get("FS_NO_POPUP") == "1":
        return
    with _PORT_ALERT_LOCK:
        if _PORT_ALERT_OPEN:
            return
        _PORT_ALERT_OPEN = True

    def _popup() -> None:
        global _PORT_ALERT_OPEN
        try:
            ctypes.windll.user32.MessageBoxW(
                0,
                f"NoFrame Studio UI cannot start because port {port} is already in use by another application.\n\n"
                "Close the conflicting app or set FS_PORT to another port.",
                "NoFrame Studio — Port Conflict",
                0x30,
            )
        except Exception:
            pass
        finally:
            with _PORT_ALERT_LOCK:
                _PORT_ALERT_OPEN = False

    threading.Thread(target=_popup, daemon=True).start()


def _clear_service_error(key: str) -> None:
    with _SERVICE_ERR_LOCK:
        _SERVICE_ERRORS.pop(key, None)


def _rotate_log_if_needed(log_path: str, max_bytes: int = 5 * 1024 * 1024, max_days: int = 7) -> None:
    """Rotate log_path -> log_path.1 when size > max_bytes or mtime > max_days before spawning."""
    try:
        if not os.path.isfile(log_path):
            return
        st = os.stat(log_path)
        if st.st_size > max_bytes or max(0.0, time.time() - st.st_mtime) > max_days * 86400:
            os.replace(log_path, log_path + ".1")
    except OSError:
        pass


def _log_service_error(key: str, log_filename: str, msg: str) -> None:
    with _SERVICE_ERR_LOCK:
        _SERVICE_ERRORS[key] = msg
        _SERVICE_ERROR_SEQ[key] = _SERVICE_ERROR_SEQ.get(key, 0) + 1
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] [FS-ERROR] {msg}\n"
    try:
        with open(os.path.join(_logs(), log_filename), "a", encoding="utf-8") as lf:
            lf.write(line)
    except Exception:
        pass
    print(f"[FS] {key}: {msg}", flush=True)


def _build_comfy_cmd(cdir: str) -> tuple[list[str] | None, str | None]:
    if not cdir or not os.path.isdir(cdir):
        return None, f"ComfyUI directory not found: {cdir}"
    main_py = os.path.join(cdir, "main.py")
    if not os.path.isfile(main_py):
        return None, f"ComfyUI main.py not found in: {cdir}"

    if _cfg:
        try:
            _maybe_reload_cfg()
            py_exe = _cfg.resolve_comfy_python(cdir)
            llm_on = bool(_cfg.auto_start_llm())
            if not llm_on:
                try:
                    from fs.core import comfy as _comfy_mod
                    llm_on = bool(_comfy_mod.check_llm_online(timeout=0.5))
                except Exception:
                    llm_on = False
            profile_flags, _ = _cfg.vram_profile_args(adaptive=True, llm_active=llm_on)
            extra_raw = _cfg.comfy_extra_args()
        except Exception:
            py_exe = VENV_PYC
            profile_flags = ["--cache-none", "--disable-cuda-malloc", "--disable-async-offload", "--disable-pinned-memory", "--reserve-vram", "2.5"]
            extra_raw = ""
    else:
        py_exe = VENV_PYC
        profile_flags = ["--cache-none", "--disable-cuda-malloc", "--disable-async-offload", "--disable-pinned-memory", "--reserve-vram", "2.5"]
        extra_raw = ""

    if not py_exe or not os.path.isfile(py_exe):
        return None, f"ComfyUI Python executable not found: {py_exe}"
    if not _PYTHON_EXE_RX.fullmatch(os.path.basename(py_exe)):
        return None, f"Invalid ComfyUI Python executable name: {py_exe}"
    try:
        from fs.core import env_installer as _ei
        if not _ei.is_python_home_valid(py_exe):
            return None, f"ComfyUI Python venv base Python is missing ({py_exe}) — repair via Settings → Install / Update ComfyUI"
    except Exception:
        pass

    extra_args: list[str] = []
    if extra_raw:
        if _cfg is not None:
            try:
                extra_raw = _cfg._validate_extra_args(extra_raw)
            except ValueError as exc:
                return None, str(exc)
        try:
            extra_args = [_strip_outer_quotes(tok) for tok in shlex.split(extra_raw, posix=False)]
        except ValueError as exc:
            return None, f"Invalid comfy_extra_args: {exc}"

    has_preview_flag = any(
        tok.lower() == "--preview-method" or tok.lower().startswith("--preview-method=")
        for tok in extra_args
    )
    preview_flags = [] if has_preview_flag else ["--preview-method", "auto"]

    comfy_port = _get_service_port("comfy", COMFY_PORT)
    cmd = [
        py_exe,
        "main.py",
        "--listen",
        "127.0.0.1",
        "--port",
        str(comfy_port),
        *profile_flags,
        *preview_flags,
        *extra_args,
    ]
    return cmd, None


def _build_llm_cmd(ldir: str) -> tuple[list[str] | None, str | None]:
    if not ldir or not os.path.isdir(ldir):
        return None, f"LLM sidecar directory not found: {ldir}"
    exe = os.path.join(ldir, "llama-server.exe")
    if not os.path.isfile(exe):
        return None, f"llama-server.exe not found in: {ldir}"

    profile = "8gb"
    if _cfg:
        try:
            _maybe_reload_cfg()
            model_path = _cfg.resolve_llm_file(ldir, _cfg.llm_model())
            mmproj_path = _cfg.resolve_llm_file(ldir, _cfg.llm_mmproj())
            profile = _cfg.vram_profile()
            _, ngl = _cfg.vram_profile_args()
        except Exception:
            model_path = os.path.join(ldir, "models", "Huihui-Qwen3-VL-4B-Instruct-abliterated-Q4_K_M.gguf")
            mmproj_path = os.path.join(ldir, "models", "mmproj-F16.gguf")
            profile = "8gb"
            ngl = 6
    else:
        model_path = os.path.join(ldir, "models", "Huihui-Qwen3-VL-4B-Instruct-abliterated-Q4_K_M.gguf")
        mmproj_path = os.path.join(ldir, "models", "mmproj-F16.gguf")
        ngl = 6

    if not model_path or not os.path.isfile(model_path):
        return None, f"LLM model file not found: {model_path}"
    if not mmproj_path or not os.path.isfile(mmproj_path):
        return None, f"LLM mmproj file not found: {mmproj_path}"

    llm_port = _get_service_port("llm", LLM_PORT)
    ui_port = _get_service_port("ui", UI_PORT)
    try:
        from fs.core import comfy as _comfy
        cmd = _comfy.build_llm_server_cmd(
            exe,
            model_path,
            mmproj_path,
            ngl=ngl,
            profile=profile,
            llm_port=llm_port,
            ui_port=ui_port,
        )
        return cmd, None
    except Exception:
        pass
    ctx_tokens = "6144" if profile == "4gb" else "8192"
    cmd = [
        exe,
        "-m",
        model_path,
        "--mmproj",
        mmproj_path,
        "-ngl",
        str(ngl),
    ]
    if ngl <= 6 or profile in ("4gb", "8gb"):
        cmd.append("--no-mmproj-offload")
    cmd.extend([
        "--host",
        "127.0.0.1",
        "--port",
        str(llm_port),
        "--no-webui",
        "--no-slots",
        "--no-cors-credentials",
        "--cors-origins",
        f"http://127.0.0.1:{ui_port}",
        "-np",
        "1",
        "-c",
        ctx_tokens,
    ])
    return cmd, None


_last_comfy_models_note: str | None = None


def _comfy_models_ready(cdir: str) -> bool:
    """Return True if all 3 required Qwen 2.1 models exist in cdir (fail-open only if _cfg unavailable)."""
    global _last_comfy_models_note
    if not _cfg or not cdir:
        return True
    try:
        _maybe_reload_cfg()
        missing = _cfg.missing_comfy_models(cdir)
        note = ("missing " + ", ".join(missing)) if missing else None
    except Exception as exc:
        missing, note = ["?"], f"model check failed: {exc}"
    if note != _last_comfy_models_note:
        _last_comfy_models_note = note
        if note:
            print(f"[FS] comfy: auto-start skipped ({note})", flush=True)
    return not missing


def _comfy_splash_state() -> str:
    """Fast local-only ComfyUI state hint for startup.html query string."""
    auto_comfy = True
    if _cfg and hasattr(_cfg, "auto_start_comfy"):
        try:
            _maybe_reload_cfg()
            auto_comfy = _cfg.auto_start_comfy()
        except Exception:
            pass
    cdir = _get_comfy_dir()
    if not cdir or not os.path.isfile(os.path.join(cdir, "main.py")):
        return "not_installed"
    if not auto_comfy:
        return "manual"
    if not _comfy_models_ready(cdir):
        return "missing_models"
    return "starting"


def _start_comfy() -> bool:
    comfy_port = _get_service_port("comfy", COMFY_PORT)
    if _port_alive(comfy_port, "/queue"):
        _clear_service_error("comfy")
        return True
    if _service_procs("comfy"):
        _clear_service_error("comfy")
        return True
    if _tcp_port_in_use(comfy_port):
        _log_service_error(
            "comfy",
            "comfy_log.txt",
            f"Port {comfy_port} is already in use by another application.",
        )
        return False
    cdir = _get_comfy_dir()
    cmd, err = _build_comfy_cmd(cdir)
    if err or not cmd:
        _log_service_error("comfy", "comfy_log.txt", err or "Failed to build ComfyUI command")
        return False
    try:
        comfy_log = os.path.join(_logs(), "comfy_log.txt")
        _rotate_log_if_needed(comfy_log)
        comfy_env = (
            _cfg.sanitized_subprocess_env()
            if _cfg is not None
            else {k: v for k, v in os.environ.items() if k not in ("FS_TRAY_TOKEN", "FS_TRAY_PORT", "FS_LLM_API_KEY", "LLAMA_API_KEY")}
        )
        with open(comfy_log, "a", encoding="utf-8") as lf:
            proc = subprocess.Popen(
                cmd,
                cwd=cdir,
                env=comfy_env,
                stdout=lf,
                stderr=subprocess.STDOUT,
                creationflags=BG_WORKER_FLAGS,
            )
        _job_assign_handle(int(proc._handle))     # смерть трею = смерть Comfy
        _clear_service_error("comfy")
        return True
    except OSError as exc:
        _log_service_error("comfy", "comfy_log.txt", f"Failed to launch ComfyUI: {exc}")
        return False


def _start_llm() -> bool:
    llm_port = _get_service_port("llm", LLM_PORT)
    if _port_alive(llm_port, "/health"):
        _clear_service_error("llm")
        return True
    if _service_procs("llm"):
        _clear_service_error("llm")
        return True
    if _tcp_port_in_use(llm_port):
        _log_service_error(
            "llm",
            "llm_log.txt",
            f"Port {llm_port} is already in use by another application.",
        )
        return False
    ldir = _get_llm_dir()
    cmd, err = _build_llm_cmd(ldir)
    if err or not cmd:
        _log_service_error("llm", "llm_log.txt", err or "Failed to build LLM command")
        return False
    try:
        llm_log = os.path.join(_logs(), "llm_log.txt")
        _rotate_log_if_needed(llm_log)
        llm_env = (
            _cfg.sanitized_subprocess_env({"LLAMA_API_KEY": _LLM_API_KEY})
            if _cfg is not None
            else {
                **{k: v for k, v in os.environ.items() if k not in ("FS_TRAY_TOKEN", "FS_TRAY_PORT", "FS_LLM_API_KEY", "LLAMA_API_KEY")},
                "LLAMA_API_KEY": _LLM_API_KEY,
            }
        )
        with open(llm_log, "a", encoding="utf-8") as lf:
            proc = subprocess.Popen(
                cmd,
                cwd=ldir,
                env=llm_env,
                stdout=lf,
                stderr=subprocess.STDOUT,
                creationflags=BG_WORKER_FLAGS,
            )
        _job_assign_handle(int(proc._handle))     # смерть трею = смерть sidecar
        _clear_service_error("llm")
        return True
    except OSError as exc:
        _log_service_error("llm", "llm_log.txt", f"Failed to launch LLM sidecar: {exc}")
        return False

def _service_procs(key: str) -> list:
    """Живі процеси сервісу ('ui' | 'comfy' | 'llm')."""
    try:
        import psutil
        ui_target = os.path.normcase(os.path.join(APP_DIR, "app_comfy.py")) if key == "ui" else ""
        comfy_dir = _get_comfy_dir() if key == "comfy" else ""
        llm_dir = _get_llm_dir() if key == "llm" else ""
        out = []
        for p in psutil.process_iter(["name", "cmdline"]):
            try:
                name = (p.info["name"] or "").lower()
                args = p.info["cmdline"] or []
                if key == "ui":
                    if _is_ui_script_proc(p, args, ui_target):
                        out.append(p)
                elif key == "comfy" and name.startswith("python"):
                    if any(os.path.basename(a).lower() == "main.py" for a in args) and _proc_belongs_to_dir(
                        p, comfy_dir, args
                    ):
                        out.append(p)
                elif key == "llm" and name == "llama-server.exe":
                    if _proc_belongs_to_dir(p, llm_dir, args):
                        out.append(p)
            except Exception:
                continue
        return out
    except ImportError:
        return []


def _ui_procs() -> list:
    """Процеси app_comfy.py, що живі зараз."""
    return _service_procs("ui")


def _ui_proc_alive() -> bool:
    """Чи вже працює процес app_comfy (може стартувати довго, порт ще ні)."""
    return bool(_service_procs("ui"))


def _open_ui_in_browser() -> None:
    """Розумне відкриття (без стакання сторінок): UI мертвий → стартити
    (вкладку відкриє _wait_open_ui); живий → сфокусувати ІСНУЮЧУ вкладку
    з будь-якого браузера (EnumWindows за заголовком); вікна з вкладкою
    немає взагалі → ОДНА нова вкладка. os.startfile тут заборонений —
    він клепає нову вкладку на кожен клік."""
    ui_port = _get_service_port("ui", UI_PORT)
    if not _is_noframe_ui_alive(ui_port):
        svc_lock = _SERVICE_LOCKS.get("ui")
        if svc_lock:
            if not svc_lock.acquire(blocking=False):
                return
            try:
                if not _is_noframe_ui_alive(ui_port):
                    _start_ui()
                elif not _focus_ui_window():
                    webbrowser.open(f"http://127.0.0.1:{ui_port}")
            finally:
                svc_lock.release()
        else:
            _start_ui()
        return
    if _focus_ui_window():
        return
    webbrowser.open(f"http://127.0.0.1:{ui_port}")


def _start_ui(open_browser: bool | None = None) -> bool:
    if open_browser is None:
        from_splash = os.environ.pop("FS_STARTUP_BROWSER", "") == "1"
        open_browser = not from_splash
    else:
        os.environ.pop("FS_STARTUP_BROWSER", None)
    ui_port = _get_service_port("ui", UI_PORT)
    if _port_alive(ui_port) or _tcp_port_in_use(ui_port):
        if _is_noframe_ui_alive(ui_port):
            _clear_service_error("ui")
            if open_browser and not _focus_ui_window():
                webbrowser.open(f"http://127.0.0.1:{ui_port}")
            return True
        _log_service_error(
            "ui",
            "ui_log.txt",
            f"Port {ui_port} is already in use by another application. Close it or set FS_PORT to another port.",
        )
        _show_port_conflict_alert(ui_port)
        return False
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
            _clear_service_error("ui")
            if open_browser:
                threading.Thread(target=_wait_open_ui, daemon=True).start()
            return True
    if not os.path.isfile(VENV_PYC):
        _log_service_error("ui", "ui_log.txt", f"UI Python executable not found: {VENV_PYC}")
        return False
    # FS_STARTUP_BROWSER=1 — app_comfy НЕ відкриває свою вкладку (інакше
    # виходило дві: його inbrowser + наш _wait_open_ui)
    env = dict(os.environ, FS_STARTUP_BROWSER="1")
    env["FS_LLM_API_KEY"] = _LLM_API_KEY
    if _IPC_PORT and _IPC_TOKEN:
        env["FS_TRAY_PORT"] = str(_IPC_PORT)
        env["FS_TRAY_TOKEN"] = _IPC_TOKEN
    try:
        ui_log = os.path.join(_logs(), "ui_log.txt")
        _rotate_log_if_needed(ui_log)
        with open(ui_log, "a", encoding="utf-8") as lf:
            proc = subprocess.Popen(UI_CMD, cwd=APP_DIR, env=env,
                stdout=lf, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
        _job_assign_handle(int(proc._handle))     # смерть трею = смерть UI
        _clear_service_error("ui")
        if open_browser:
            threading.Thread(target=_wait_open_ui, daemon=True).start()
        return True
    except OSError as exc:
        _log_service_error("ui", "ui_log.txt", f"Failed to launch UI server: {exc}")
        return False

def _wait_open_ui() -> None:
    ui_port = _get_service_port("ui", UI_PORT)
    # Спершу перевірка, потім sleep — раніше sleep(2) ішов ДО першої
    # перевірки і додавав до 2с марного очікування після підйому порту
    for _ in range(240):
        if _port_alive(ui_port):
            # Рестарт: стара вкладка досі відкрита (мертва, з минулим
            # білдом) — підняти ЇЇ замість відкривання нової; вона оживе
            # сама: fsCheck у HEAD бачить новий FS_BUILD і робить reload.
            # Тільки точна сторінка апки («… — Edit» або legacy «… Qwen Edit») — інакше фокус
            # міг би зʼїсти мокап/інша вкладка, а нова б не відкрилась.
            if _focus_ui_window(exact_only=True):
                return
            webbrowser.open(f"http://127.0.0.1:{ui_port}")
            return
        time.sleep(0.5)


# ── Іконка трею (логотип + 3 крапки статусу) ────────────────────────────────
_LOGO_PATH  = os.path.join(APP_DIR, "frontend", "assets", "logo_256.png")
_logo_cache: "Image.Image | None" = None

_DOT_RGB = {"on": (52, 199, 89, 255),     # #34c759
            "wait": (245, 165, 36, 255),  # #f5a524
            "off": (74, 74, 84, 255)}     # #4a4a54

def _make_tray_icon(states) -> "Image.Image":
    global _logo_cache
    with _ICON_LOCK:
        if _logo_cache is None and os.path.exists(_LOGO_PATH):
            try:
                raw = Image.open(_LOGO_PATH).convert("RGBA")
                _logo_cache = raw.resize((64, 64), Image.Resampling.LANCZOS)
            except Exception:
                pass
        base = _logo_cache.copy() if _logo_cache else Image.new("RGBA", (64, 64), (28, 28, 30, 255))
    d    = ImageDraw.Draw(base)

    for i, st in enumerate(states):
        x, y, r = 42 + i * 8, 57, 3
        d.ellipse([x-r-1, y-r-1, x+r+1, y+r+1], fill=(0, 0, 0, 160))
        d.ellipse([x-r, y-r, x+r, y+r], fill=_DOT_RGB[st])

    return base


# ── Кастомне popup-меню (Telegram Desktop Minimalist) ────────────────────────
_dot_cache: dict = {}

def _dot_image(state: str, d: int) -> "ImageTk.PhotoImage":
    """Чиста гладка крапка статусу через PIL з 4× суперсемплінгом і LANCZOS."""
    key = (state, d)
    if key not in _dot_cache:
        ss = 4
        sz = d * ss
        img = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
        dr = ImageDraw.Draw(img)
        # інсет ~1/8: еліпс не торкається меж картинки — AA-край лишається
        # всередині і крапка ЧИТАЄТЬСЯ круглою (дотик до межі = квадрат-вигляд)
        m = max(1, sz // 8)
        dr.ellipse([m, m, sz - 1 - m, sz - 1 - m], fill=C[state])
        img = img.resize((d, d), Image.Resampling.LANCZOS)
        _dot_cache[key] = ImageTk.PhotoImage(img)
    return _dot_cache[key]


_ic_cache: dict = {}

def _icon_photo(kind: str, fg: str, size: int) -> "ImageTk.PhotoImage":
    """Векторні іконки через PIL з 4× суперсемплінгом: stop, play, restart (кругові
    стрілки юзера) та external_link (перехід у браузер)."""
    key = (kind, fg, size)
    if key not in _ic_cache:
        ss = 4
        px = size * ss
        img = Image.new("RGBA", (px, px), (0, 0, 0, 0))
        dr = ImageDraw.Draw(img)
        k = px / 24.0
        w = max(1, round(2.2 * k))
        if kind == "stop":
            # Заокруглений акуратний квадрат Stop
            dr.rounded_rectangle([6*k, 6*k, 18*k, 18*k], radius=2.5*k, fill=fg)
        elif kind == "play":
            # Акуратний трикутник Play
            dr.polygon([(7*k, 5*k), (7*k, 19*k), (19*k, 12*k)], fill=fg)
        elif kind == "restart":
            # Симетричні подвійні кругові стрілки за годинниковою (за макетом юзера)
            r = 7.5 * k
            cx, cy = 12 * k, 12 * k
            bbox = [cx - r, cy - r, cx + r, cy + r]
            dr.arc(bbox, start=205, end=350, fill=fg, width=w)
            dr.line([(4.5*k, 4.5*k), (4.5*k, 9.5*k), (9.5*k, 9.5*k)], fill=fg, width=w, joint="curve")
            dr.arc(bbox, start=25, end=170, fill=fg, width=w)
            dr.line([(19.5*k, 19.5*k), (19.5*k, 14.5*k), (14.5*k, 14.5*k)], fill=fg, width=w, joint="curve")
        elif kind == "external_link":
            # Квадрат з відкритим кутком + стрілка назовні (перехід у браузер)
            dr.line([(10*k, 5*k), (5*k, 5*k), (5*k, 19*k), (19*k, 19*k), (19*k, 14*k)], fill=fg, width=w, joint="curve")
            dr.line([(11*k, 13*k), (19.5*k, 4.5*k)], fill=fg, width=w)
            dr.line([(14.5*k, 4.5*k), (19.5*k, 4.5*k), (19.5*k, 9.5*k)], fill=fg, width=w, joint="curve")
        img = img.resize((size, size), Image.Resampling.LANCZOS)
        _ic_cache[key] = ImageTk.PhotoImage(img)
    return _ic_cache[key]


class Icon(tk.Canvas):
    """Мікро-кнопка дії (20x20): ховер міняє КОЛІР ЛИШЕ ГЛІФА — квадрат не підсвічується."""

    def __init__(self, master, kind, command, disabled=False, hover_fg=None):
        size = _S(20)
        super().__init__(master, width=size, height=size, bg=C["bg"],
                         highlightthickness=0, bd=0)
        self.kind, self.command, self.disabled = kind, command, disabled
        self._size = size
        self._inner = max(1, round(size * 0.75))
        self._norm_fg = C["off"] if disabled else C["muted"]
        self._hover_fg = hover_fg or "#ffffff"
        self._img = _icon_photo(kind, self._norm_fg, self._inner)
        self.create_image(size / 2, size / 2, anchor="center", image=self._img)
        if not disabled:
            self.configure(cursor="hand2")
            self.bind("<Enter>", lambda e: self._on_enter())
            self.bind("<Leave>", lambda e: self._on_leave())
            self.bind("<Button-1>", lambda e: self.command())

    def _on_enter(self):
        self.delete("all")
        self._img = _icon_photo(self.kind, self._hover_fg, self._inner)
        self.create_image(self._size / 2, self._size / 2, anchor="center", image=self._img)

    def _on_leave(self):
        self.delete("all")
        self._img = _icon_photo(self.kind, self._norm_fg, self._inner)
        self.create_image(self._size / 2, self._size / 2, anchor="center", image=self._img)


class TrayPopup:
    """Popup 1:1 з HTML-макета + заокруглені кутки (SetWindowRgn).

    services — callable, що повертає [{"name":…, "state": on|wait|off}, …]
    (викликається при кожному _build — popup живо оновлюється з монітора).
    """

    R = 10   # 10px кутки в нативному стилі Telegram

    def __init__(self, root, services, cb):
        self.root, self.services, self.cb = root, services, cb
        self.win = None
        self.visible = False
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
        try: w.attributes("-toolwindow", True)
        except Exception: pass
        w.configure(bg=C["bg"])              # без зовнішньої рамки — чистий card
        w.withdraw()
        self.body = tk.Frame(w, bg=C["bg"], pady=_S(5))
        self.body.pack(fill="both", expand=True)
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
        w.bind("<Destroy>", lambda e: setattr(self, "visible", False) if e.widget is w else None)
        self.visible = True
        w.focus_force()
        w.bind("<Escape>", lambda e: self.hide())

    def hide(self):
        self.visible = False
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
            user32.GetParent.argtypes = [ctypes.c_void_p]
            user32.GetParent.restype = ctypes.c_void_p
            gdi32.CreateRoundRectRgn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
            gdi32.CreateRoundRectRgn.restype = ctypes.c_void_p
            user32.SetWindowRgn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool]
            user32.SetWindowRgn.restype = ctypes.c_int
            gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
            gdi32.DeleteObject.restype = ctypes.c_bool
            user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
            user32.SetWindowPos.restype = ctypes.c_bool
            # справжній HWND топрівня — батько внутрішнього tk-вікна
            hwnd = user32.GetParent(w.winfo_id()) or w.winfo_id()
            rgn = gdi32.CreateRoundRectRgn(0, 0, ww + 1, hh + 1,
                                           2 * _S(self.R), 2 * _S(self.R))
            if rgn and not user32.SetWindowRgn(hwnd, rgn, True):
                gdi32.DeleteObject(rgn)
            x, y = self._pos if self._pos else (w.winfo_x(), w.winfo_y())
            SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE = 0x1, 0x4, 0x10
            user32.SetWindowPos(hwnd, 0, x, y, 0, 0,
                                SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
        except Exception:
            pass   # без регіону кутки лишаться прямими

    # ---------- побудова (Telegram Style) ----------
    def _build(self):
        for c in self.body.winfo_children():
            c.destroy()
        svcs = self.services()   # ОДИН знімок станів: рядки і лейбл узгоджені

        # Заголовок (стриманий, нативний)
        tk.Label(self.body, text="NoFrame Studio", bg=C["bg"], fg=C["muted"],
                 font=(FF, 9), anchor="w", padx=_S(18), pady=_S(5)
                 ).pack(fill="x")

        # Рядки сервісів
        for i, s in enumerate(svcs):
            self._service_row(i, s)

        self._sep()

        self._item("Open in Browser", self.cb["open_browser"],
                   right_icon="external_link")

        running = any(s["state"] != "off" for s in svcs)
        stop_txt = "Stop All" if running else "Start All"
        stop_fn = self.cb["stop_all"] if running else self.cb["start_all"]
        self._item(stop_txt, stop_fn, right_icon="stop" if running else "play")

        self._item("Full Restart", self.cb["restart_all"], right_icon="restart")

        self._sep()

        self._item("Quit", self.cb["quit"], danger=True)

    def _service_row(self, i, s):
        row = tk.Frame(self.body, bg=C["bg"], height=_S(30), width=_S(224))
        row.pack(fill="x", pady=1)
        row.pack_propagate(False)

        # Крапка статусу
        d = _S(9)
        dot = tk.Canvas(row, width=d, height=d, bg=C["bg"], highlightthickness=0)
        dot.pack(side="left", padx=(_S(18), _S(12)))
        dot_img = _dot_image(s["state"], d)
        # nw-якор у (0,0): дробовий центр (d/2) тк-trunkate'ить позицію і
        # обрізає правий/нижній край картинки (асиметрія крапки)
        dot.create_image(0, 0, anchor="nw", image=dot_img)

        # Назва сервісу
        tk.Label(row, text=s["name"], bg=C["bg"], fg=C["text"], font=(FF, 9)
                 ).pack(side="left")

        # Мікро-кнопки дій
        acts = tk.Frame(row, bg=C["bg"])
        acts.pack(side="right", padx=(0, _S(16)))
        off = s["state"] == "off"
        stopping = bool(s.get("stopping"))
        if off:
            Icon(acts, "play", lambda: self.cb["start"](i),
                 hover_fg=C["accent"]).pack(side="left", padx=1)
        else:
            Icon(acts, "stop", lambda: self.cb["stop"](i), disabled=stopping,
                 hover_fg=C["accent"]).pack(side="left", padx=1)
            Icon(acts, "restart", lambda: self.cb["restart"](i), disabled=stopping,
                 hover_fg=C["accent"]).pack(side="left", padx=1)

    def _item(self, text, command, right_icon=None, danger=False):
        row = tk.Frame(self.body, bg=C["bg"], cursor="hand2")
        row.pack(fill="x", pady=1)

        fg_norm = C["muted"] if danger else C["text"]
        fg_hover = C["danger"] if danger else "#ffffff"
        bg_hover = C["danger_hover"] if danger else C["hover"]

        lbl = tk.Label(row, text=text, bg=C["bg"], fg=fg_norm,
                       font=(FF, 9), anchor="w", padx=_S(18), pady=_S(5))
        lbl.pack(side="left")

        ic_cv = None
        if right_icon:
            ic_sz = _S(14)
            ic_cv = tk.Canvas(row, width=ic_sz, height=ic_sz, bg=C["bg"], highlightthickness=0)
            ic_cv.pack(side="right", padx=(_S(12), _S(18)))
            img_norm = _icon_photo(right_icon, C["muted"], ic_sz)
            img_hover = _icon_photo(right_icon, "#ffffff", ic_sz)
            ic_cv.create_image(ic_sz / 2, ic_sz / 2, anchor="center", image=img_norm)

        widgets = [row, lbl]
        if ic_cv:
            widgets.append(ic_cv)

        def on_enter(e):
            for w in widgets:
                w.configure(bg=bg_hover)
            lbl.configure(fg=fg_hover)
            if ic_cv:
                ic_cv.delete("all")
                ic_cv.create_image(ic_sz / 2, ic_sz / 2, anchor="center", image=img_hover)

        def on_leave(e):
            for w in widgets:
                w.configure(bg=C["bg"])
            lbl.configure(fg=fg_norm)
            if ic_cv:
                ic_cv.delete("all")
                ic_cv.create_image(ic_sz / 2, ic_sz / 2, anchor="center", image=img_norm)

        def _on_click(e=None):
            self.hide()
            try:
                command()
            except Exception:
                pass

        for w in widgets:
            w.bind("<Enter>", on_enter)
            w.bind("<Leave>", on_leave)
            w.bind("<Button-1>", _on_click)

    def _sep(self):
        tk.Frame(self.body, bg=C["line"], height=1
                 ).pack(fill="x", pady=_S(4))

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
            user32.MonitorFromPoint.argtypes = [ctypes.wintypes.POINT, ctypes.c_ulong]
            user32.MonitorFromPoint.restype = ctypes.c_void_p
            user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            user32.GetMonitorInfoW.restype = ctypes.c_bool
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
    ("comfy", "ComfyUI",     COMFY_PORT, "/queue",      _start_comfy),
    ("llm",   "LLM Sidecar", LLM_PORT,   "/health",     _start_llm),
    ("ui",    "NoFrame UI",  UI_PORT,    "/api/health", _start_ui),
]
_WAIT_SECS = 60   # скільки після кліку «Запустити» горить бурштинова крапка
                  # (холодний старт ComfyUI — 30-60с, 25 було замало)
_STOP_SECS = 15   # скільки після кліку «Зупинити» горить бурштинова крапка
                  # (жовтий = «ЩЕ ВМИРАЄ» — чесний стан замість миттєвої сірості;
                  # знімається одразу, коли kill-потік реально добив процес)


# ── Головний клас ────────────────────────────────────────────────────────────
class FSTray:
    def __init__(self, root: tk.Tk, *, open_browser_on_start: bool = False):
        self.root      = root
        self._open_browser_on_start = bool(open_browser_on_start)
        self._state_lock = threading.RLock()
        self._tk_queue: "queue.Queue" = queue.Queue()
        self.states    = ["off"] * len(SERVICES)
        self._last_start = {key: 0.0 for key, *_ in SERVICES}
        self._last_stop  = {key: 0.0 for key, *_ in SERVICES}
        self._icon: "pystray.Icon | None" = None
        self._running  = True
        self._quitting = False
        self._proc_poll_ticks = 0
        self._popup    = TrayPopup(root, self._svc_list, self._callbacks())
        self.root.after(50, self._drain_tk_queue)

    def _enqueue_tk(self, fn, *args):
        """Thread-safe dispatch onto Tk mainloop without calling root.after() from worker threads."""
        self._tk_queue.put((fn, args))

    def _drain_tk_queue(self):
        try:
            while True:
                fn, args = self._tk_queue.get_nowait()
                try:
                    fn(*args)
                except Exception:
                    pass
        except queue.Empty:
            pass
        if self._running or self._quitting or not self._tk_queue.empty():
            try:
                self.root.after(50, self._drain_tk_queue)
            except Exception:
                pass

    # -- стани ---------------------------------------------------------------
    def _svc_list(self):
        now = time.time()
        with self._state_lock:
            snap = list(self.states)
            stops = dict(self._last_stop)
        return [
            {
                "name": name,
                "state": st,
                "stopping": (now - stops.get(key, 0.0)) < _STOP_SECS,
            }
            for (key, name, _, _, _), st in zip(SERVICES, snap)
        ]

    def _state(self, key, port, path):
        now = time.time()
        eff_port = _get_service_port(key, port)
        with self._state_lock:
            last_stop = self._last_stop.get(key, 0.0)
            last_start = self._last_start.get(key, 0.0)
        # 1. ЗУПИНЯЄТЬСЯ — жовтий ПОНАД УСЕ
        if now - last_stop < _STOP_SECS:
            return "wait"
        if key == "ui":
            alive = _is_noframe_ui_alive(eff_port)
        else:
            alive = _port_alive(eff_port, path) if path else _port_alive(eff_port)
        if alive:
            return "on"
        # 2. СТАРТУЄ або ПІДВИСАЄ (порт таймаутить, але процес живий) — жовтий
        if now - last_start < _WAIT_SECS:
            return "wait"
        popup_visible = bool(getattr(getattr(self, "_popup", None), "visible", False))
        ticks = getattr(self, "_proc_poll_ticks", 0)
        if (popup_visible or (ticks % 5 == 0)) and _service_procs(key):
            return "wait"
        return "off"

    def _poll_states(self) -> bool:
        self._proc_poll_ticks = getattr(self, "_proc_poll_ticks", 0) + 1
        new = [self._state(key, port, path) for key, _, port, path, _ in SERVICES]
        with self._state_lock:
            changed = new != self.states
            self.states = new
        return changed

    # -- колбеки popup --------------------------------------------------------
    def _callbacks(self):
        return {
            "start":        self._cb_start,
            "stop":         self._cb_stop,
            "restart":      self._cb_restart,
            "open_browser": lambda: threading.Thread(target=_open_ui_in_browser, daemon=True).start(),
            "start_all":    self._cb_start_all,
            "stop_all":     self._cb_stop_all,
            "restart_all":  self._restart_full,
            "quit":         self._quit,
        }

    def _refresh_ui_now(self):
        """Миттєве оновлення станів у відкритому popup та на іконці трею."""
        with self._state_lock:
            snap = list(self.states)
        if self._icon:
            try:
                ico = _make_tray_icon(snap)
                with _ICON_LOCK:
                    self._icon.icon = ico
            except Exception:
                pass
        self._enqueue_tk(self._popup.refresh)

    def _cb_start(self, i):
        key, *_ = SERVICES[i]
        with self._state_lock:
            self._last_start[key] = time.time()
            self.states[i] = "wait"
        self._refresh_ui_now()
        threading.Thread(target=self._spawn_clean, args=(i, False), daemon=True).start()

    def _spawn_clean_locked(self, i, expect_stopped: bool = False, open_browser: bool | None = None):
        key, _, port, path, fn = SERVICES[i]
        eff_port = _get_service_port(key, port)
        if expect_stopped:
            for _ in range(40):                    # до 10с на звільнення порту й процесу
                alive = _port_alive(eff_port, path) if path else _port_alive(eff_port)
                if not alive and not _service_procs(key):
                    break
                time.sleep(0.25)
        with self._state_lock:
            if getattr(self, "_shutting_down", False):
                return
            self._last_start[key] = time.time()
            if not hasattr(self, "_started_ports"):
                self._started_ports = {}
            self._started_ports[key] = eff_port
        try:
            ok = fn(open_browser=open_browser) if key == "ui" and open_browser is not None else fn()
        except Exception as exc:
            _log_service_error(key, f"{key}_log.txt", f"Unhandled error starting {key}: {exc}")
            ok = False
        if ok is False:
            with self._state_lock:
                self._last_start[key] = 0.0
                self.states[i] = "off"
            self._refresh_ui_now()

    def _spawn_clean(self, i, expect_stopped: bool = False, open_browser: bool | None = None):
        key = SERVICES[i][0]
        svc_lock = _SERVICE_LOCKS.get(key)
        if svc_lock:
            svc_lock.acquire()
        try:
            self._spawn_clean_locked(i, expect_stopped=expect_stopped, open_browser=open_browser)
        finally:
            if svc_lock:
                svc_lock.release()

    def _cb_stop(self, i):
        key, _, port, _, _ = SERVICES[i]
        eff_port = _get_service_port(key, port)
        tracked_port = getattr(self, "_started_ports", {}).get(key)
        with self._state_lock:
            self._last_start[key] = 0.0
            self._last_stop[key] = time.time()
            self.states[i] = "wait"
        self._refresh_ui_now()
        def _do():
            svc_lock = _SERVICE_LOCKS.get(key)
            if svc_lock:
                svc_lock.acquire()
            try:
                ports = {eff_port}
                if tracked_port:
                    ports.add(tracked_port)
                for p_kill in ports:
                    _kill_service(key, p_kill)
            finally:
                if svc_lock:
                    svc_lock.release()
                with self._state_lock:
                    self._last_stop[key] = 0.0
        threading.Thread(target=_do, daemon=True).start()

    def _cb_restart(self, i):
        key, _, port, _, _ = SERVICES[i]
        eff_port = _get_service_port(key, port)
        tracked_port = getattr(self, "_started_ports", {}).get(key)
        with self._state_lock:
            now = time.time()
            self._last_start[key] = now
            self._last_stop[key] = now
            self.states[i] = "wait"
        self._refresh_ui_now()
        def _do():
            svc_lock = _SERVICE_LOCKS.get(key)
            if svc_lock:
                svc_lock.acquire()
            try:
                ports = {eff_port}
                if tracked_port:
                    ports.add(tracked_port)
                for p_kill in ports:
                    _kill_service(key, p_kill)
                with self._state_lock:
                    self._last_stop[key] = 0.0
                    self._last_start[key] = time.time()
                self._spawn_clean_locked(i, expect_stopped=True)
            finally:
                with self._state_lock:
                    self._last_stop[key] = 0.0
                if svc_lock:
                    svc_lock.release()
        threading.Thread(target=_do, daemon=True).start()

    def _cb_start_all(self):
        with self._state_lock:
            now = time.time()
            for i in range(len(SERVICES)):
                key, *_ = SERVICES[i]
                self._last_start[key] = now
                self.states[i] = "wait"
        self._refresh_ui_now()
        for i in range(len(SERVICES)):
            threading.Thread(target=self._spawn_clean, args=(i, False), daemon=True).start()

    def _cb_stop_all(self):
        with self._state_lock:
            now = time.time()
            for i in range(len(SERVICES)):
                key, _, port, _, _ = SERVICES[i]
                self._last_start[key] = 0.0
                self._last_stop[key] = now
                self.states[i] = "wait"
        self._refresh_ui_now()
        for i in range(len(SERVICES)):
            key, _, port, _, _ = SERVICES[i]
            eff_port = _get_service_port(key, port)
            ports = {eff_port}
            tracked_port = getattr(self, "_started_ports", {}).get(key)
            if tracked_port:
                ports.add(tracked_port)
            def _do(ps=ports, k=key):
                svc_lock = _SERVICE_LOCKS.get(k)
                if svc_lock:
                    svc_lock.acquire()
                try:
                    for p in ps:
                        _kill_service(k, p)
                finally:
                    if svc_lock:
                        svc_lock.release()
                    with self._state_lock:
                        self._last_stop[k] = 0.0
            threading.Thread(target=_do, daemon=True).start()

    def _quit(self) -> None:
        with _QUIT_LOCK:
            if getattr(self, "_quitting", False):
                return
            self._quitting = True
            self._shutting_down = True
        self._popup.hide()
        self._running = False
        _cleanup_ipc_file()
        if self._icon:
            try: self._icon.stop()
            except Exception: pass
        def _shutdown():
            srv = getattr(self, "_ipc_server", None)
            if srv is not None:
                try: srv.shutdown()
                except Exception: pass
                try: srv.server_close()
                except Exception: pass
            kill_threads = []
            for key, _, port, _, _ in SERVICES:
                ports = {_get_service_port(key, port)}
                tp = getattr(self, "_started_ports", {}).get(key)
                if tp:
                    ports.add(tp)
                def _k(k=key, ps=ports):
                    svc_lock = _SERVICE_LOCKS.get(k)
                    if svc_lock:
                        svc_lock.acquire()
                    try:
                        for p in ps:
                            try: _kill_service(k, p)
                            except Exception: pass
                    finally:
                        if svc_lock:
                            svc_lock.release()
                kt = threading.Thread(target=_k, daemon=True)
                kt.start()
                kill_threads.append(kt)
            for kt in kill_threads:
                if hasattr(kt, "join"):
                    kt.join(timeout=10.0)
            _release_os_handles()
            self._enqueue_tk(self.root.quit)
            time.sleep(0.5)
            os._exit(0)
        threading.Thread(target=_shutdown, daemon=True).start()

    def _restart_full(self) -> None:
        with _QUIT_LOCK:
            if getattr(self, "_quitting", False):
                return
            self._quitting = True
            self._shutting_down = True
        self._popup.hide()
        self._running = False
        if self._icon:
            try: self._icon.stop()
            except Exception: pass
        def _do_restart():
            for key, _, port, _, _ in SERVICES:
                svc_lock = _SERVICE_LOCKS.get(key)
                if svc_lock:
                    svc_lock.acquire()
                try:
                    ports = {_get_service_port(key, port)}
                    tp = getattr(self, "_started_ports", {}).get(key)
                    if tp:
                        ports.add(tp)
                    for p in ports:
                        try: _kill_service(key, p)
                        except Exception: pass
                finally:
                    if svc_lock:
                        svc_lock.release()
            _cleanup_ipc_file()
            srv = getattr(self, "_ipc_server", None)
            if srv is not None:
                try: srv.shutdown()
                except Exception: pass
                try: srv.server_close()
                except Exception: pass
            _release_os_handles()
            env = dict(os.environ, FS_RESTARTING="1")
            flags = NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            try:
                subprocess.Popen(
                    [sys.executable, os.path.abspath(__file__)],
                    cwd=APP_DIR,
                    env=env,
                    creationflags=flags,
                )
            except Exception as exc:
                print(f"[FS] Failed to restart tray: {exc}", flush=True)
            self._enqueue_tk(self.root.quit)
            time.sleep(0.5)
            os._exit(0)
        threading.Thread(target=_do_restart, daemon=True).start()

    # Фоновий моніторинг портів
    def _monitor(self) -> None:
        while self._running:
            changed = self._poll_states()
            if changed:
                self._refresh_ui_now()
            time.sleep(1.0)

    def _start_ipc_server(self) -> None:
        """Localhost HTTP IPC for FastAPI Settings tab (service control + native Tk browse-dir)."""
        global _IPC_PORT, _IPC_TOKEN
        token = secrets.token_hex(16)
        tray = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def _send(self, code: int, obj: dict):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                got_tok = self.headers.get("X-FS-Token") or ""
                if not secrets.compare_digest(got_tok, token):
                    self._send(403, {"error": "forbidden"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    self._send(400, {"error": "invalid_content_length"})
                    return
                if length < 0 or length > 65536:
                    self._send(413, {"error": "payload_too_large"})
                    return
                body = {}
                if length > 0:
                    try:
                        parsed = json.loads(self.rfile.read(length).decode("utf-8"))
                        if isinstance(parsed, dict):
                            body = parsed
                    except Exception:
                        body = {}

                if self.path == "/service-errors":
                    with _SERVICE_ERR_LOCK:
                        errs_snap = dict(_SERVICE_ERRORS)
                        seqs_snap = dict(_SERVICE_ERROR_SEQ)
                    self._send(200, {"ok": True, "errors": errs_snap, "seqs": seqs_snap})
                    return

                if self.path == "/activate":
                    open_browser = bool(body.get("open_browser", True))
                    tray._enqueue_tk(tray._activate_from_external, open_browser)
                    self._send(200, {"ok": True, "action": "activated"})
                    return

                parts = [p for p in self.path.split("/") if p]
                if len(parts) == 3 and parts[0] == "service":
                    svc_key, act = parts[1], parts[2]
                    idx = next((i for i, s in enumerate(SERVICES) if s[0] == svc_key), None)
                    if idx is None or act not in ("start", "stop", "restart"):
                        self._send(400, {"error": "invalid_request"})
                        return
                    if act in ("start", "restart"):
                        _clear_service_error(svc_key)
                    fn = {"start": tray._cb_start, "stop": tray._cb_stop, "restart": tray._cb_restart}[act]
                    tray._enqueue_tk(fn, idx)
                    self._send(200, {"ok": True, "service": svc_key, "action": act})
                    return

                self._send(404, {"error": "not_found"})

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        srv.daemon_threads = True
        _IPC_PORT = srv.server_address[1]
        _IPC_TOKEN = token
        self._ipc_server = srv
        _write_ipc_file(_IPC_PORT, _IPC_TOKEN)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

    def _activate_from_external(self, open_browser: bool = True) -> None:
        """Викликається з IPC при спробі повторного запуску застосунку (не блокує Tk mainloop)."""
        threading.Thread(
            target=self._ensure_services_running,
            args=(open_browser,),
            daemon=True,
        ).start()

    def _ensure_services_running(self, open_browser: bool = False) -> None:
        """Підняти вимкнені сервіси (UI, ComfyUI, LLM) та за потреби сфокусувати/відкрити браузер."""
        self._poll_states()
        auto_comfy = True
        auto_llm = True
        if _cfg and hasattr(_cfg, "auto_start_comfy"):
            try:
                _maybe_reload_cfg()
                auto_comfy = _cfg.auto_start_comfy()
                auto_llm = _cfg.auto_start_llm()
            except Exception:
                pass
        dead = []
        ui_was_dead = False
        for i, st in enumerate(self.states):
            if st != "off":
                continue
            key = SERVICES[i][0]
            if key == "comfy":
                if not auto_comfy:
                    continue
                cdir = _get_comfy_dir()
                if not cdir or not os.path.isfile(os.path.join(cdir, "main.py")):
                    continue
                if not _comfy_models_ready(cdir):
                    continue
            if key == "llm":
                if not auto_llm:
                    continue
                ldir = _get_llm_dir()
                if not ldir or not os.path.isfile(os.path.join(ldir, "llama-server.exe")):
                    continue
                if _cfg:
                    try:
                        m_p = _cfg.resolve_llm_file(ldir, _cfg.llm_model())
                        mm_p = _cfg.resolve_llm_file(ldir, _cfg.llm_mmproj())
                        if not m_p or not os.path.isfile(m_p) or not mm_p or not os.path.isfile(mm_p):
                            continue
                    except Exception:
                        pass
            if key == "ui":
                ui_was_dead = True
            dead.append(i)
        if dead:
            with self._state_lock:
                for i in dead:
                    key = SERVICES[i][0]
                    self._last_start[key] = time.time()
                    self.states[i] = "wait"
            self._refresh_ui_now()
            for i in dead:
                ob = bool(open_browser) if SERVICES[i][0] == "ui" else None
                threading.Thread(target=self._spawn_clean, args=(i, False, ob), daemon=True).start()
        if open_browser and not ui_was_dead:
            os.environ.pop("FS_STARTUP_BROWSER", None)
            threading.Thread(target=_open_ui_in_browser, daemon=True).start()

    def run(self) -> None:
        self._start_ipc_server()
        # Адопція сиріт: сервіси, що живуть без трею (запущені з консолі / до
        # краху попереднього трею), привʼязуються до нашого job — далі «нема
        # трея — нема проги» діє і для них
        _adopt_orphans()
        # Початковий знімок, потім ДОСПАВНИТИ МЕРТВІ з урахуванням auto_start_*
        self._ensure_services_running(open_browser=self._open_browser_on_start)
        # Моніторинг
        threading.Thread(target=self._monitor, daemon=True).start()

        # Трей-іконка: лівий клік = default-пункт (відкрити UI), правий клік
        # перехоплюється _FSIcon → наш tkinter-popup. Нативне меню лишається
        # мінімальним — тільки фолбек.
        icon_img = _make_tray_icon(self.states)
        self._icon = _FSIcon(
            "noframe_studio",
            icon_img,
            "NoFrame Studio",
            menu=pystray.Menu(
                pystray.MenuItem(
                    "Open NoFrame Studio",
                    lambda icon, item: threading.Thread(target=_open_ui_in_browser, daemon=True).start(),
                    default=True),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Full Restart", lambda icon, item: self._enqueue_tk(self._restart_full)),
                pystray.MenuItem("Quit", lambda icon, item: self._enqueue_tk(self._quit)),
            ),
        )
        self._icon.on_rclick = lambda: self._enqueue_tk(self._popup.show)

        # pystray у фоновому треді, щоб не блокував tk.mainloop
        threading.Thread(target=self._icon.run, daemon=True).start()

        # tk.mainloop — головний луп для popup-вікон
        self.root.mainloop()


# ── Точка входу ─────────────────────────────────────────────────────────────
if __name__ == "__main__":
    want_splash = "--splash" in sys.argv[1:]
    restarting = os.environ.pop("FS_RESTARTING", "") == "1"
    # Atomic single-instance: acquire named mutex once without TOCTOU race
    _tray_mutex = tray_mutex_acquire()
    if _k32 and not _tray_mutex and restarting:
        for _ in range(25):
            time.sleep(0.2)
            _tray_mutex = tray_mutex_acquire()
            if _tray_mutex:
                break
    _TRAY_MUTEX_HANDLE = _tray_mutex
    if _k32 and not _tray_mutex:
        from_bat = os.environ.get("FS_STARTUP_BROWSER") == "1" and not want_splash
        if want_splash:
            os.environ.pop("FS_STARTUP_BROWSER", None)
        # 1. If NoFrame UI is already serving on UI_PORT — focus it without duplicating tabs.
        if _is_noframe_ui_alive(UI_PORT):
            if not from_bat:
                _open_ui_in_browser()
            _try_activate_existing_instance(open_browser=False)
            sys.exit(0)

        # 2. Якщо UI не працює (наприклад, сервіси зупинені у треї) — будимо трей через IPC
        for _act_try in range(8):
            if _try_activate_existing_instance(open_browser=not from_bat):
                sys.exit(0)
            if _act_try < 7:
                time.sleep(0.25)

        # 3. Якщо і UI не відповідає, і трей не відповідає на IPC (реальне зависання процесу)
        if os.environ.get("FS_NO_POPUP") == "1":
            sys.exit(0)

        restart = False
        try:
            # 0x24 = MB_ICONQUESTION (0x20) | MB_YESNO (0x04)
            res = ctypes.windll.user32.MessageBoxW(
                0,
                "NoFrame Studio is already running in the background but is not responding.\n\n"
                "Terminate the old tray process and restart?",
                "NoFrame Studio",
                0x24,
            )
            restart = (res == 6)  # IDYES == 6
        except Exception:
            pass

        if restart:
            _kill_stale_tray_instances()
            for _ in range(5):
                time.sleep(0.2)
                _tray_mutex = tray_mutex_acquire()
                if _tray_mutex:
                    break
            _TRAY_MUTEX_HANDLE = _tray_mutex
            if not _tray_mutex:
                sys.exit(1)
        else:
            sys.exit(0)
    splash_opened = False
    if want_splash:
        os.environ.pop("FS_STARTUP_BROWSER", None)
        if os.environ.get("FS_NO_POPUP") != "1":
            splash_path = os.path.join(APP_DIR, "startup.html")
            if os.path.isfile(splash_path):
                try:
                    from pathlib import Path as _Path
                    splash_uri = _Path(splash_path).resolve().as_uri()
                    eff_uport = _get_service_port("ui", UI_PORT)
                    eff_cport = _get_service_port("comfy", COMFY_PORT)
                    comfy_st = _comfy_splash_state()
                    splash_opened = bool(
                        webbrowser.open(
                            f"{splash_uri}?port={eff_uport}&comfy_port={eff_cport}&comfy_state={comfy_st}"
                        )
                    )
                    if splash_opened:
                        os.environ["FS_STARTUP_BROWSER"] = "1"
                except Exception:
                    splash_opened = False
    _job_create()                        # «нема трея — нема проги» на рівні ОС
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
    open_browser_on_start = not (splash_opened or restarting or os.environ.get("FS_NO_POPUP") == "1")
    FSTray(root, open_browser_on_start=open_browser_on_start).run()
