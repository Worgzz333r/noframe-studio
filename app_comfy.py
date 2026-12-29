# -*- coding: utf-8 -*-
"""NoFrame Studio — thin Uvicorn entrypoint on 127.0.0.1:7870.

Compatible with fs_tray.py (Windows Job + Tray Mutex guard + startup.html).
Direct dev launch: set FS_ALLOW_NO_TRAY=1 && .venv/Scripts/python app_comfy.py
"""
from __future__ import annotations

import logging
import os
import socket
import sys
import threading
import time
import webbrowser


class _HealthAccessFilter(logging.Filter):
    """Suppress high-frequency 200 OK GET /api/health lines from uvicorn.access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            if "GET /api/health" in msg and " 200" in msg:
                return False
        except Exception:
            pass
        return True

# Force UTF-8 stdout/stderr instead of system CP1251 (prevents crashes on Cyrillic logs)
for _stream in (sys.stdout, sys.stderr):
    if _stream and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass


def _enforce_tray_guard() -> None:
    """Tray is the single legitimate owner of the stack. Self-attach to NoFrameStudioJob."""
    if sys.platform != "win32":
        return
    import ctypes as _ct

    _k32 = _ct.WinDLL("kernel32", use_last_error=True)
    _k32.OpenMutexW.restype = _ct.c_void_p
    _k32.OpenMutexW.argtypes = (_ct.c_uint32, _ct.c_int, _ct.c_wchar_p)
    _k32.OpenJobObjectW.restype = _ct.c_void_p
    _k32.OpenJobObjectW.argtypes = (_ct.c_uint32, _ct.c_int, _ct.c_wchar_p)
    _k32.AssignProcessToJobObject.restype = _ct.c_int
    _k32.AssignProcessToJobObject.argtypes = (_ct.c_void_p, _ct.c_void_p)
    _k32.GetCurrentProcess.restype = _ct.c_void_p
    _k32.CloseHandle.restype = _ct.c_int
    _k32.CloseHandle.argtypes = (_ct.c_void_p,)

    _mutex = _k32.OpenMutexW(0x00100000, False, "NoFrameStudioTrayMutex")
    if not _mutex and os.environ.get("FS_ALLOW_NO_TRAY") != "1":
        print(
            "[FS] Tray manager is not running — UI cannot start directly. "
            "Launch start_studio.bat or noframe_studio.vbs "
            "(for tests/dev: FS_ALLOW_NO_TRAY=1).",
            flush=True,
        )
        sys.exit(1)

    JOB_OBJECT_ASSIGN_PROCESS = 0x0001
    _hjob = _k32.OpenJobObjectW(JOB_OBJECT_ASSIGN_PROCESS, False, "NoFrameStudioJob")
    if _hjob:
        ok = _k32.AssignProcessToJobObject(_hjob, _k32.GetCurrentProcess())
        if not ok:
            err = _ct.get_last_error()
            # ERROR_ACCESS_DENIED (5) is expected if already assigned to a parent Job Object on older Windows
            if err != 5:
                print(f"[FS] Warning: AssignProcessToJobObject failed (winerr={err})", flush=True)
        _k32.CloseHandle(_hjob)
    if _mutex:
        _k32.CloseHandle(_mutex)


def _maybe_open_browser(url: str) -> None:
    if os.environ.get("FS_STARTUP_BROWSER") == "1":
        return
    if os.environ.get("FS_NO_BROWSER") == "1":
        return

    def _open():
        time.sleep(0.8)
        webbrowser.open(url)

    threading.Thread(target=_open, daemon=True).start()


def _check_port_available(host: str, port: int) -> bool:
    """Return True if (host, port) can be bound exclusively on this machine."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def main() -> None:
    _enforce_tray_guard()

    import uvicorn

    host = "127.0.0.1"
    port = int((os.environ.get("FS_PORT") or "7870").strip() or "7870")
    if not _check_port_available(host, port):
        print(
            f"[FS] Port {port} is already in use by another application. "
            "Close the conflicting app or set FS_PORT to another port.",
            flush=True,
        )
        sys.exit(1)
    _maybe_open_browser(f"http://{host}:{port}/")

    try:
        from fs.core import config as _cfg

        _cfg.reset_session_ui_settings()
    except Exception as exc:
        print(f"[FS] Warning: could not reset session UI settings: {exc}", flush=True)

    from fs.api import app as _app_mod

    uv_cfg = uvicorn.Config(
        _app_mod.app,
        host=host,
        port=port,
        log_level="info",
        timeout_graceful_shutdown=2,
    )
    server = uvicorn.Server(uv_cfg)
    _app_mod.register_uvicorn_server(server)
    logging.getLogger("uvicorn.access").addFilter(_HealthAccessFilter())
    server.run()


if __name__ == "__main__":
    main()
