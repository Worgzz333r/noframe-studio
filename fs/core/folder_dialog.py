# -*- coding: utf-8 -*-
"""NoFrame Studio — isolated native folder picker (never blocks tray or FastAPI threads)."""
from __future__ import annotations

import ctypes
import os
import sys


def _force_foreground(hwnd: int) -> None:
    if sys.platform != "win32" or not hwnd:
        return
    try:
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
            u32.ShowWindow(hwnd, 9)
        else:
            u32.ShowWindow(hwnd, 5)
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
    except Exception:
        pass


def pick_directory(initial_dir: str = "") -> str:
    """Open a foreground Windows/Tk folder picker and return normalized path (or empty string)."""
    import tkinter as tk
    from tkinter import filedialog

    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

    initial = os.path.normpath(initial_dir) if initial_dir and os.path.isdir(initial_dir) else os.getcwd()
    r = tk.Tk()
    try:
        r.overrideredirect(True)
        r.geometry("1x1+0+0")
        try:
            r.attributes("-alpha", 0.0)
        except Exception:
            pass
        r.attributes("-topmost", True)
        r.deiconify()
        r.lift()
        r.update()
        if sys.platform == "win32":
            u32 = ctypes.WinDLL("user32")
            u32.GetParent.argtypes = (ctypes.c_void_p,)
            u32.GetParent.restype = ctypes.c_void_p
            hwnd = u32.GetParent(r.winfo_id()) or r.winfo_id()
            _force_foreground(hwnd)
        picked = filedialog.askdirectory(
            parent=r,
            initialdir=initial,
            title="Select Folder",
            mustexist=True,
        )
        return os.path.normpath(picked) if picked else ""
    finally:
        try:
            r.destroy()
        except Exception:
            pass


def pick_file(initial_dir: str = "", exts_csv: str = "") -> str:
    """Open a foreground Windows/Tk file picker and return normalized path (or empty string)."""
    import tkinter as tk
    from tkinter import filedialog

    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

    initial = os.path.normpath(initial_dir) if initial_dir and os.path.isdir(initial_dir) else os.getcwd()
    exts = [e.strip().lower() for e in (exts_csv or "").split(",") if e.strip().startswith(".")]
    filetypes: list[tuple[str, str]] = []
    if exts:
        patterns = " ".join(f"*{e}" for e in exts)
        filetypes.append(("Supported model files", patterns))
    filetypes.append(("All files", "*.*"))

    r = tk.Tk()
    try:
        r.overrideredirect(True)
        r.geometry("1x1+0+0")
        try:
            r.attributes("-alpha", 0.0)
        except Exception:
            pass
        r.attributes("-topmost", True)
        r.deiconify()
        r.lift()
        r.update()
        if sys.platform == "win32":
            u32 = ctypes.WinDLL("user32")
            u32.GetParent.argtypes = (ctypes.c_void_p,)
            u32.GetParent.restype = ctypes.c_void_p
            hwnd = u32.GetParent(r.winfo_id()) or r.winfo_id()
            _force_foreground(hwnd)
        picked = filedialog.askopenfilename(
            parent=r,
            initialdir=initial,
            title="Select Model File",
            filetypes=filetypes,
        )
        return os.path.normpath(picked) if picked else ""
    finally:
        try:
            r.destroy()
        except Exception:
            pass


if __name__ == "__main__":
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass
    if len(sys.argv) >= 2 and sys.argv[1] == "--file":
        arg_dir = sys.argv[2] if len(sys.argv) > 2 else ""
        arg_exts = sys.argv[3] if len(sys.argv) > 3 else ""
        print(pick_file(arg_dir, arg_exts), end="", flush=True)
    else:
        arg_dir = sys.argv[1] if len(sys.argv) > 1 else ""
        print(pick_directory(arg_dir), end="", flush=True)
