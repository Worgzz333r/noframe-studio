# -*- coding: utf-8 -*-
"""Static and functional tests for the native Win32 NoFrameStudio.exe launcher."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
LAUNCHER_DIR = ROOT_DIR / "launcher"


def _find_built_launcher() -> Path | None:
    for cand in (ROOT_DIR / "dist" / "NoFrameStudio.exe", ROOT_DIR / "NoFrameStudio.exe"):
        if cand.is_file() and cand.stat().st_size > 0:
            return cand
    return None


class TestNativeLauncher(unittest.TestCase):
    def test_launcher_sources_and_iss_integration(self) -> None:
        required = (
            LAUNCHER_DIR / "NoFrameStudio.c",
            LAUNCHER_DIR / "NoFrameStudio.rc",
            LAUNCHER_DIR / "NoFrameStudio.manifest",
            LAUNCHER_DIR / "build_launcher.ps1",
        )
        for path in required:
            self.assertTrue(path.is_file(), f"Missing launcher file: {path}")
            raw = path.read_bytes()
            self.assertFalse(raw.startswith((b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")), f"BOM found in {path}")
            raw.decode("utf-8")

        iss_txt = (ROOT_DIR / "installer" / "NoFrameStudio.iss").read_text(encoding="utf-8")
        self.assertIn('DestName: "NoFrameStudio.exe"', iss_txt)
        self.assertIn('Filename: "{app}\\NoFrameStudio.exe"', iss_txt)
        self.assertIn("LauncherExePath", iss_txt)

        gi_txt = (ROOT_DIR / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("NoFrameStudio.exe", gi_txt)

    @unittest.skipUnless(sys.platform == "win32" and _find_built_launcher() is not None, "Built NoFrameStudio.exe not available")
    def test_launcher_errors_and_unicode_launch_args(self) -> None:
        built = _find_built_launcher()
        assert built is not None

        env = dict(os.environ, FS_NO_POPUP="1")
        with tempfile.TemporaryDirectory(prefix="fs_launch_") as tmp:
            app_dir = Path(tmp) / "Тест Студія" / "App Dir"
            app_dir.mkdir(parents=True)
            exe_copy = app_dir / "NoFrameStudio.exe"
            shutil.copy2(built, exe_copy)

            # 1. Missing .venv\Scripts\pythonw.exe -> exit 1
            r1 = subprocess.run([str(exe_copy)], env=env, timeout=10)
            self.assertEqual(r1.returncode, 1)

            # 2. pythonw.exe + fs_tray.py present, deps missing -> exit 1
            py_dst = app_dir / ".venv" / "Scripts" / "pythonw.exe"
            py_dst.parent.mkdir(parents=True)
            real_pyw = Path(sys.executable).with_name("pythonw.exe")
            py_src = real_pyw if real_pyw.is_file() else Path(sys.executable)
            shutil.copy2(py_src, py_dst)
            for dll in py_src.parent.glob("*.dll"):
                shutil.copy2(dll, py_dst.parent / dll.name)
            tray_py = app_dir / "fs_tray.py"
            result_json = app_dir / "launch_result.json"
            tray_py.write_text(
                "import json, os, pathlib, sys\n"
                "pathlib.Path('launch_result.json').write_text("
                "json.dumps({'argv': sys.argv, 'cwd': os.getcwd()}, ensure_ascii=False), encoding='utf-8')\n",
                encoding="utf-8",
            )
            r2 = subprocess.run([str(exe_copy)], env=env, timeout=10)
            self.assertEqual(r2.returncode, 1)
            self.assertFalse(result_json.exists())

            # 3. With .setup_ok, default launch passes --splash and uses app_dir as cwd
            (app_dir / ".venv" / ".setup_ok").write_text("ok\n", encoding="utf-8")
            venv_cfg = app_dir / ".venv" / "pyvenv.cfg"
            if (Path(sys.prefix) / "pyvenv.cfg").is_file():
                shutil.copy2(Path(sys.prefix) / "pyvenv.cfg", venv_cfg)
            else:
                venv_cfg.write_text(
                    f"home = {Path(sys.executable).parent}\ninclude-system-site-packages = true\n",
                    encoding="utf-8",
                )

            def _run_and_read(args: list[str]) -> dict:
                if result_json.exists():
                    result_json.unlink()
                proc = subprocess.run([str(exe_copy), *args], env=env, cwd=str(tmp), timeout=10)
                self.assertEqual(proc.returncode, 0)
                deadline = time.monotonic() + 5.0
                while not result_json.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(result_json.is_file(), f"launch_result.json not created for args={args}")
                return json.loads(result_json.read_text(encoding="utf-8"))

            res_default = _run_and_read([])
            self.assertEqual(os.path.normcase(os.path.abspath(res_default["cwd"])), os.path.normcase(os.path.abspath(app_dir)))
            self.assertEqual(Path(res_default["argv"][0]).name.lower(), "fs_tray.py")
            self.assertEqual(res_default["argv"][1:], ["--splash"])

            res_no_splash = _run_and_read(["--no-splash"])
            self.assertEqual(Path(res_no_splash["argv"][0]).name.lower(), "fs_tray.py")
            self.assertEqual(res_no_splash["argv"][1:], [])

            res_splash = _run_and_read(["--splash"])
            self.assertEqual(Path(res_splash["argv"][0]).name.lower(), "fs_tray.py")
            self.assertEqual(res_splash["argv"][1:], ["--splash"])


if __name__ == "__main__":
    unittest.main()
