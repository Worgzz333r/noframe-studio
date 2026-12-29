import unittest
import os
import sys
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from unittest import mock

import fs_tray


class TestTrayIPC(unittest.TestCase):
    def setUp(self):
        import tempfile

        self._ipc_tmp = tempfile.TemporaryDirectory(prefix="fs_ipc_test_")
        self.addCleanup(self._ipc_tmp.cleanup)
        ipc_patch = mock.patch.object(
            fs_tray, "IPC_FILE_PATH", os.path.join(self._ipc_tmp.name, "tray_ipc.json")
        )
        ipc_patch.start()
        self.addCleanup(ipc_patch.stop)
        fs_tray._force_cleanup_ipc_file()

    def tearDown(self):
        fs_tray._force_cleanup_ipc_file()

    def test_write_and_cleanup_ipc_file(self):
        fs_tray._write_ipc_file(54321, "test_token_123")
        self.assertTrue(os.path.isfile(fs_tray.IPC_FILE_PATH))

        with open(fs_tray.IPC_FILE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data.get("port"), 54321)
        self.assertEqual(data.get("token"), "test_token_123")
        self.assertEqual(data.get("pid"), os.getpid())

        # Cleanup by the owner process should succeed
        fs_tray._cleanup_ipc_file()
        self.assertFalse(os.path.isfile(fs_tray.IPC_FILE_PATH))

    def test_cleanup_foreign_pid_preserved(self):
        # If another process created the file, our exit should NOT delete it
        fs_tray._write_ipc_file(54321, "test_token_123")
        with open(fs_tray.IPC_FILE_PATH, "r+", encoding="utf-8") as f:
            d = json.load(f)
            d["pid"] = 9999998
            f.seek(0)
            json.dump(d, f)
            f.truncate()

        fs_tray._cleanup_ipc_file()
        # Should still exist because PID 9999998 != os.getpid()
        self.assertTrue(os.path.isfile(fs_tray.IPC_FILE_PATH))

    def test_try_activate_no_file(self):
        self.assertFalse(fs_tray._try_activate_existing_instance())

    def test_try_activate_dead_pid(self):
        # Use a PID that almost certainly doesn't exist
        fs_tray._write_ipc_file(54321, "token")
        # Overwrite with dead pid 9999999
        with open(fs_tray.IPC_FILE_PATH, "r+", encoding="utf-8") as f:
            d = json.load(f)
            d["pid"] = 9999999
            f.seek(0)
            json.dump(d, f)
            f.truncate()

        self.assertFalse(fs_tray._try_activate_existing_instance())
        # Should also cleanup the stale file
        self.assertFalse(os.path.isfile(fs_tray.IPC_FILE_PATH))

    def test_try_activate_live_server(self):
        activated = []

        class DummyHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def do_POST(self):
                if self.path == "/activate":
                    tok = self.headers.get("X-FS-Token")
                    if tok == "secret_token":
                        length = int(self.headers.get("Content-Length") or 0)
                        body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                        activated.append(body.get("open_browser"))
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(b'{"ok": true}')
                        return
                    else:
                        self.send_response(403)
                        self.end_headers()
                        return
                self.send_response(404)
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), DummyHandler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()

        try:
            # 1. Valid token with open_browser=True
            fs_tray._write_ipc_file(port, "secret_token")
            res = fs_tray._try_activate_existing_instance(open_browser=True)
            self.assertTrue(res)
            self.assertEqual(activated, [True])

            # 2. Valid token with open_browser=False
            res = fs_tray._try_activate_existing_instance(open_browser=False)
            self.assertTrue(res)
            self.assertEqual(activated, [True, False])

            # 3. Invalid token
            fs_tray._write_ipc_file(port, "wrong_token")
            res = fs_tray._try_activate_existing_instance()
            self.assertFalse(res)
        finally:
            server.shutdown()
            server.server_close()

    def test_frozen_wait_service_is_not_marked_stopping(self):
        tray = fs_tray.FSTray.__new__(fs_tray.FSTray)
        tray._state_lock = threading.RLock()
        tray.states = ["off"] * len(fs_tray.SERVICES)
        tray._last_start = {key: 0.0 for key, *_ in fs_tray.SERVICES}
        tray._last_stop = {key: 0.0 for key, *_ in fs_tray.SERVICES}

        with mock.patch.object(fs_tray, "_port_alive", return_value=False), mock.patch.object(
            fs_tray, "_service_procs", return_value=[object()]
        ):
            self.assertEqual(tray._state("comfy", 8188, "/queue"), "wait")

        tray.states[0] = "wait"
        svcs = tray._svc_list()
        self.assertEqual(svcs[0]["state"], "wait")
        self.assertFalse(svcs[0]["stopping"])

        tray._last_stop["comfy"] = time.time()
        svcs_stopping = tray._svc_list()
        self.assertTrue(svcs_stopping[0]["stopping"])

    def test_kill_service_terminates_leftover_procs_without_port(self):
        fake_proc = mock.MagicMock()
        fake_proc.pid = 12345
        fake_proc.children.return_value = []

        with mock.patch.object(fs_tray, "_kill_port") as m_kill_port, mock.patch.object(
            fs_tray, "_service_procs", return_value=[fake_proc]
        ), mock.patch("psutil.wait_procs", return_value=([], [])):
            fs_tray._kill_service("comfy", 8188)

        m_kill_port.assert_called_once_with(8188, service_key="comfy")
        fake_proc.terminate.assert_called_once_with()

    def test_restart_full_kills_services_releases_handles_and_spawns_new_tray(self):
        tray = fs_tray.FSTray.__new__(fs_tray.FSTray)
        tray._popup = mock.MagicMock()
        tray._icon = mock.MagicMock()
        tray._ipc_server = mock.MagicMock()
        tray.root = mock.MagicMock()
        tray._running = True
        tray._quitting = False
        tray._enqueue_tk = mock.MagicMock()

        call_order = []
        killed = []

        def _fake_kill(key, port):
            killed.append((key, port))
            call_order.append(f"kill:{key}")

        def _fake_release():
            call_order.append("release")

        def _fake_popen(*args, **kwargs):
            call_order.append("popen")
            return mock.MagicMock()

        class _SyncThread:
            def __init__(self, target=None, daemon=None):
                self._target = target

            def start(self):
                if self._target:
                    self._target()

        with mock.patch.object(fs_tray, "_cleanup_ipc_file") as m_clean, mock.patch.object(
            fs_tray, "_kill_service", side_effect=_fake_kill
        ), mock.patch.object(
            fs_tray, "_release_os_handles", side_effect=_fake_release
        ), mock.patch.object(
            fs_tray.subprocess, "Popen", side_effect=_fake_popen
        ) as m_popen, mock.patch.object(
            fs_tray.os, "_exit"
        ) as m_exit, mock.patch.object(
            fs_tray.time, "sleep"
        ), mock.patch.object(
            fs_tray.threading, "Thread", side_effect=_SyncThread
        ):
            tray._restart_full()

        tray._popup.hide.assert_called_once_with()
        tray._icon.stop.assert_called_once_with()
        tray._ipc_server.shutdown.assert_called_once_with()
        tray._ipc_server.server_close.assert_called_once_with()
        m_clean.assert_called_once_with()
        self.assertEqual([k for k, _ in killed], ["comfy", "llm", "ui"])
        self.assertLess(call_order.index("release"), call_order.index("popen"))
        self.assertEqual(m_popen.call_args.kwargs["env"].get("FS_RESTARTING"), "1")
        tray._enqueue_tk.assert_called_once_with(tray.root.quit)
        m_exit.assert_called_once_with(0)

    def test_start_comfy_and_llm_return_false_and_log_when_files_missing(self):
        import shutil
        import tempfile

        tmp = tempfile.mkdtemp(prefix="fs_tray_missing_")
        try:
            missing_dir = os.path.join(tmp, "does_not_exist")
            fs_tray._SERVICE_ERRORS.clear()
            with mock.patch.object(fs_tray, "_port_alive", return_value=False), mock.patch.object(
                fs_tray, "_service_procs", return_value=[]
            ), mock.patch.object(fs_tray, "_tcp_port_in_use", return_value=False), mock.patch.object(
                fs_tray, "_logs", return_value=tmp
            ), mock.patch.object(
                fs_tray, "_get_comfy_dir", return_value=missing_dir
            ), mock.patch.object(
                fs_tray, "_get_llm_dir", return_value=missing_dir
            ):
                self.assertFalse(fs_tray._start_comfy())
                self.assertIn("comfy", fs_tray._SERVICE_ERRORS)
                self.assertIn("not found", fs_tray._SERVICE_ERRORS["comfy"].lower())

                self.assertFalse(fs_tray._start_llm())
                self.assertIn("llm", fs_tray._SERVICE_ERRORS)
                self.assertIn("not found", fs_tray._SERVICE_ERRORS["llm"].lower())

            self.assertTrue(os.path.isfile(os.path.join(tmp, "comfy_log.txt")))
            self.assertTrue(os.path.isfile(os.path.join(tmp, "llm_log.txt")))
        finally:
            fs_tray._SERVICE_ERRORS.clear()
            shutil.rmtree(tmp, ignore_errors=True)

    def test_spawn_clean_resets_wait_state_when_starter_returns_false(self):
        tray = fs_tray.FSTray.__new__(fs_tray.FSTray)
        tray._state_lock = threading.RLock()
        tray.states = ["wait"] * len(fs_tray.SERVICES)
        tray._last_start = {key: time.time() for key, *_ in fs_tray.SERVICES}
        tray._last_stop = {key: 0.0 for key, *_ in fs_tray.SERVICES}
        tray._refresh_ui_now = mock.MagicMock()

        fake_services = [("comfy", "ComfyUI", 8188, "/queue", lambda: False)] + list(fs_tray.SERVICES[1:])
        with mock.patch.object(fs_tray, "SERVICES", fake_services), mock.patch.object(
            fs_tray, "_port_alive", return_value=False
        ), mock.patch.object(fs_tray, "_service_procs", return_value=[]):
            tray._spawn_clean(0)

        self.assertEqual(tray._last_start["comfy"], 0.0)
        self.assertEqual(tray.states[0], "off")
        tray._refresh_ui_now.assert_called_once_with()

    def test_ipc_service_errors_endpoint(self):
        import shutil
        import tempfile
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen

        tmp = tempfile.mkdtemp(prefix="fs_tray_ipc_err_")
        ipc_file = os.path.join(tmp, "tray_ipc.json")
        tray = fs_tray.FSTray.__new__(fs_tray.FSTray)
        tray._enqueue_tk = mock.MagicMock()

        orig_ipc_path = fs_tray.IPC_FILE_PATH
        orig_port = fs_tray._IPC_PORT
        orig_tok = fs_tray._IPC_TOKEN
        srv = None
        try:
            fs_tray.IPC_FILE_PATH = ipc_file
            fs_tray._SERVICE_ERRORS.clear()
            fs_tray._SERVICE_ERRORS["comfy"] = "ComfyUI main.py not found"
            tray._start_ipc_server()
            srv = tray._ipc_server
            port = fs_tray._IPC_PORT
            token = fs_tray._IPC_TOKEN

            req_bad = Request(
                f"http://127.0.0.1:{port}/service-errors",
                data=b"{}",
                headers={"Content-Type": "application/json", "X-FS-Token": "wrong"},
                method="POST",
            )
            with self.assertRaises(HTTPError) as cm:
                urlopen(req_bad, timeout=3.0)
            self.assertEqual(cm.exception.code, 403)

            req_ok = Request(
                f"http://127.0.0.1:{port}/service-errors",
                data=b"{}",
                headers={"Content-Type": "application/json", "X-FS-Token": token},
                method="POST",
            )
            with urlopen(req_ok, timeout=3.0) as r:
                self.assertEqual(r.status, 200)
                body = json.loads(r.read().decode("utf-8"))
            self.assertTrue(body["ok"])
            self.assertEqual(body["errors"], {"comfy": "ComfyUI main.py not found"})
        finally:
            if srv is not None:
                srv.shutdown()
                srv.server_close()
            fs_tray._SERVICE_ERRORS.clear()
            fs_tray.IPC_FILE_PATH = orig_ipc_path
            fs_tray._IPC_PORT = orig_port
            fs_tray._IPC_TOKEN = orig_tok
            shutil.rmtree(tmp, ignore_errors=True)

    def test_resolve_existing_dir_handles_relative_and_missing_subdirs(self):
        import shutil
        import tempfile

        tmp = tempfile.mkdtemp(prefix="fs_tray_dir_")
        try:
            app_sub = os.path.join(tmp, "studio")
            sib = os.path.join(tmp, "ComfyUI")
            os.makedirs(app_sub)
            os.makedirs(sib)
            with mock.patch.object(fs_tray, "APP_DIR", app_sub):
                self.assertEqual(
                    os.path.normcase(fs_tray._resolve_existing_dir(r"..\ComfyUI\missing_child", app_sub)),
                    os.path.normcase(sib),
                )
                self.assertEqual(
                    os.path.normcase(fs_tray._resolve_existing_dir(r"Z:\__definitely_missing__\abc", app_sub)),
                    os.path.normcase(app_sub),
                )
                # Wave 1: mixed-slash UNC and drive-relative paths must fall back safely
                self.assertEqual(
                    os.path.normcase(fs_tray._resolve_existing_dir(r"\/evil\share", app_sub)),
                    os.path.normcase(app_sub),
                )
                self.assertEqual(
                    os.path.normcase(fs_tray._resolve_existing_dir("C:relative_escape", app_sub)),
                    os.path.normcase(app_sub),
                )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_tray_port_matching_and_quoted_extra_args(self):
        import shutil
        import tempfile

        self.assertTrue(fs_tray._has_port_arg(["python.exe", "main.py", "--port", "8188"], 8188))
        self.assertTrue(fs_tray._has_port_arg(["python.exe", "main.py", "--port=8188"], 8188))
        self.assertFalse(fs_tray._has_port_arg(["python.exe", "main.py", "--port", "18188"], 8188))
        self.assertFalse(fs_tray._has_port_arg(["python.exe", "main.py", "--port", "81880"], 8188))

        tmp = tempfile.mkdtemp(prefix="fs_tray_cmd_")
        try:
            (Path_cdir := os.path.join(tmp, "ComfyUI"))
            os.makedirs(Path_cdir)
            with open(os.path.join(Path_cdir, "main.py"), "w", encoding="utf-8") as f:
                f.write("# stub\n")
            fake_py = os.path.join(tmp, "python.exe")
            with open(fake_py, "w", encoding="utf-8") as f:
                f.write("")

            with mock.patch.object(fs_tray._cfg, "resolve_comfy_python", return_value=fake_py), mock.patch.object(
                fs_tray._cfg, "vram_profile_args", return_value=([], 6)
            ), mock.patch.object(
                fs_tray._cfg, "comfy_extra_args", return_value=r'--output-directory "D:\My Folder"'
            ), mock.patch.object(
                fs_tray._cfg, "comfy_url", return_value="http://127.0.0.1:8199"
            ):
                cmd, err = fs_tray._build_comfy_cmd(Path_cdir)
            self.assertIsNone(err)
            self.assertEqual(
                cmd,
                [fake_py, "main.py", "--listen", "127.0.0.1", "--port", "8199", "--preview-method", "auto", "--output-directory", r"D:\My Folder"],
            )

            with mock.patch.object(fs_tray._cfg, "resolve_comfy_python", return_value=fake_py), mock.patch.object(
                fs_tray._cfg, "vram_profile_args", return_value=([], 6)
            ), mock.patch.object(
                fs_tray._cfg, "comfy_extra_args", return_value="--preview-method none"
            ), mock.patch.object(
                fs_tray._cfg, "comfy_url", return_value="http://127.0.0.1:8199"
            ):
                cmd_override, err2 = fs_tray._build_comfy_cmd(Path_cdir)
            self.assertIsNone(err2)
            self.assertEqual(cmd_override, [fake_py, "main.py", "--listen", "127.0.0.1", "--port", "8199", "--preview-method", "none"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_start_ui_detects_port_conflict_with_foreign_app(self):
        fs_tray._SERVICE_ERRORS.clear()
        try:
            with mock.patch.object(fs_tray, "_port_alive", return_value=True), mock.patch.object(
                fs_tray, "_is_noframe_ui_alive", return_value=False
            ), mock.patch.object(
                fs_tray, "_show_port_conflict_alert"
            ) as m_alert, mock.patch.object(
                fs_tray, "_log_service_error", wraps=fs_tray._log_service_error
            ):
                # Avoid writing to real logs/ui_log.txt during test
                with mock.patch("builtins.open", mock.mock_open()):
                    ok = fs_tray._start_ui()
            self.assertFalse(ok)
            self.assertIn("already in use", fs_tray._SERVICE_ERRORS.get("ui", ""))
            m_alert.assert_called_once_with(fs_tray._get_service_port("ui", fs_tray.UI_PORT))
        finally:
            fs_tray._SERVICE_ERRORS.clear()

    def test_kill_port_skips_unrelated_foreign_process(self):
        import psutil

        foreign_proc = mock.MagicMock()
        foreign_proc.name.return_value = "notepad.exe"
        foreign_proc.cmdline.return_value = [r"C:\Windows\System32\notepad.exe"]
        foreign_proc.children.return_value = []

        conn = mock.MagicMock()
        conn.status = psutil.CONN_LISTEN
        conn.laddr = mock.MagicMock(port=7870)
        conn.pid = 42424

        with mock.patch("psutil.net_connections", return_value=[conn]), mock.patch(
            "psutil.Process", return_value=foreign_proc
        ):
            fs_tray._kill_port(7870, service_key="ui")

        foreign_proc.terminate.assert_not_called()
        foreign_proc.kill.assert_not_called()

    def test_double_quit_is_reentrancy_guarded(self):
        tray = fs_tray.FSTray.__new__(fs_tray.FSTray)
        tray._popup = mock.MagicMock()
        tray._icon = mock.MagicMock()
        tray._ipc_server = mock.MagicMock()
        tray.root = mock.MagicMock()
        tray._running = True
        tray._quitting = False
        tray._enqueue_tk = mock.MagicMock()

        class _NoopThread:
            def __init__(self, target=None, daemon=None):
                self._target = target

            def start(self):
                return

        with mock.patch.object(fs_tray, "_cleanup_ipc_file") as m_clean, mock.patch.object(
            fs_tray.threading, "Thread", side_effect=_NoopThread
        ):
            tray._quit()
            tray._quit()

        m_clean.assert_called_once_with()
        tray._icon.stop.assert_called_once_with()

    def test_llm_cmd_ctx_size_and_low_headroom_vram_guard(self):
        import tempfile
        from fs.core import comfy

        tmp = tempfile.mkdtemp(prefix="fs_llm_cmd_")
        try:
            os.makedirs(os.path.join(tmp, "models"), exist_ok=True)
            for fn in ("llama-server.exe", os.path.join("models", "m.gguf"), os.path.join("models", "mm.gguf")):
                with open(os.path.join(tmp, fn), "w", encoding="utf-8") as f:
                    f.write("stub")

            with (
                mock.patch.object(fs_tray._cfg, "resolve_llm_file", side_effect=lambda d, p: os.path.join(d, "models", p)),
                mock.patch.object(fs_tray._cfg, "llm_model", return_value="m.gguf"),
                mock.patch.object(fs_tray._cfg, "llm_mmproj", return_value="mm.gguf"),
                mock.patch.object(fs_tray._cfg, "vram_profile", return_value="4gb"),
                mock.patch.object(fs_tray._cfg, "vram_profile_args", return_value=([], 0)),
            ):
                cmd_4, err_4 = fs_tray._build_llm_cmd(tmp)
            self.assertIsNone(err_4)
            self.assertIn("--no-mmproj-offload", cmd_4)
            ngl_idx = cmd_4.index("-ngl")
            self.assertEqual(cmd_4[ngl_idx + 1], "0")
            self.assertIn("-np", cmd_4)
            self.assertEqual(cmd_4[cmd_4.index("-np") + 1], "1")
            self.assertEqual(cmd_4[-2:], ["-c", "6144"])

            with (
                mock.patch.object(fs_tray._cfg, "resolve_llm_file", side_effect=lambda d, p: os.path.join(d, "models", p)),
                mock.patch.object(fs_tray._cfg, "llm_model", return_value="m.gguf"),
                mock.patch.object(fs_tray._cfg, "llm_mmproj", return_value="mm.gguf"),
                mock.patch.object(fs_tray._cfg, "vram_profile", return_value="8gb"),
                mock.patch.object(fs_tray._cfg, "vram_profile_args", return_value=([], 6)),
            ):
                cmd_8, err_8 = fs_tray._build_llm_cmd(tmp)
            self.assertIsNone(err_8)
            self.assertIn("--no-mmproj-offload", cmd_8)
            self.assertIn("-np", cmd_8)
            self.assertEqual(cmd_8[cmd_8.index("-np") + 1], "1")
            self.assertEqual(cmd_8[-2:], ["-c", "8192"])

            with (
                mock.patch.object(fs_tray._cfg, "resolve_llm_file", side_effect=lambda d, p: os.path.join(d, "models", p)),
                mock.patch.object(fs_tray._cfg, "llm_model", return_value="m.gguf"),
                mock.patch.object(fs_tray._cfg, "llm_mmproj", return_value="mm.gguf"),
                mock.patch.object(fs_tray._cfg, "vram_profile", return_value="16gb+"),
                mock.patch.object(fs_tray._cfg, "vram_profile_args", return_value=([], 99)),
            ):
                cmd_16, err_16 = fs_tray._build_llm_cmd(tmp)
            self.assertIsNone(err_16)
            self.assertNotIn("--no-mmproj-offload", cmd_16)
            self.assertIn("-np", cmd_16)
            self.assertEqual(cmd_16[cmd_16.index("-np") + 1], "1")
            self.assertEqual(cmd_16[-2:], ["-c", "8192"])
        finally:
            import shutil

            shutil.rmtree(tmp, ignore_errors=True)

        self.assertIn("--disable-pinned-memory", fs_tray._cfg.vram_profile_args("4gb")[0])
        self.assertIn("--disable-pinned-memory", fs_tray._cfg.vram_profile_args("8gb")[0])
        self.assertNotIn("--disable-pinned-memory", fs_tray._cfg.vram_profile_args("12gb")[0])
        self.assertNotIn("--disable-pinned-memory", fs_tray._cfg.vram_profile_args("16gb+")[0])

        with (
            mock.patch.object(comfy.cfg, "vram_profile", return_value="8gb"),
            mock.patch.object(comfy, "_vram_from_comfy", return_value={"vram_total_gb": 8.0, "vram_used_gb": 7.2}),
            mock.patch.object(comfy, "get_comfy_queue", return_value={"queue_running": [], "queue_pending": []}),
            mock.patch.object(comfy, "free_vram", return_value=True) as m_free,
        ):
            self.assertTrue(comfy.free_vram_if_low_headroom())
            m_free.assert_called_once()

        with (
            mock.patch.object(comfy.cfg, "vram_profile", return_value="8gb"),
            mock.patch.object(comfy, "_vram_from_comfy", return_value={"vram_total_gb": 8.0, "vram_used_gb": 7.2}),
            mock.patch.object(comfy, "get_comfy_queue", return_value={"queue_running": [[0, "pid1"]], "queue_pending": []}),
            mock.patch.object(comfy, "free_vram", return_value=True) as m_free_busy,
        ):
            self.assertFalse(comfy.free_vram_if_low_headroom())
            m_free_busy.assert_not_called()

    def test_comfy_splash_state_and_ui_health_identity(self):
        import io
        import shutil
        import tempfile

        tmp = tempfile.mkdtemp(prefix="fs_splash_state_")
        try:
            missing_dir = os.path.join(tmp, "missing")
            comfy_dir = os.path.join(tmp, "ComfyUI")
            os.makedirs(comfy_dir, exist_ok=True)
            with open(os.path.join(comfy_dir, "main.py"), "w", encoding="utf-8") as f:
                f.write("# stub\n")

            with mock.patch.object(fs_tray, "_get_comfy_dir", return_value=missing_dir), mock.patch.object(
                fs_tray._cfg, "auto_start_comfy", return_value=True
            ):
                self.assertEqual(fs_tray._comfy_splash_state(), "not_installed")

            with mock.patch.object(fs_tray, "_get_comfy_dir", return_value=comfy_dir), mock.patch.object(
                fs_tray._cfg, "auto_start_comfy", return_value=False
            ):
                self.assertEqual(fs_tray._comfy_splash_state(), "manual")

            with mock.patch.object(fs_tray, "_get_comfy_dir", return_value=comfy_dir), mock.patch.object(
                fs_tray._cfg, "auto_start_comfy", return_value=True
            ), mock.patch.object(fs_tray, "_comfy_models_ready", return_value=False):
                self.assertEqual(fs_tray._comfy_splash_state(), "missing_models")

            with mock.patch.object(fs_tray, "_get_comfy_dir", return_value=comfy_dir), mock.patch.object(
                fs_tray._cfg, "auto_start_comfy", return_value=True
            ), mock.patch.object(fs_tray, "_comfy_models_ready", return_value=True):
                self.assertEqual(fs_tray._comfy_splash_state(), "starting")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

        class _FakeResp(io.BytesIO):
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        for payload, expected in (
            ({"status": "ok", "app": "noframe_studio", "build_id": "123"}, True),
            ({"status": "ok", "app": "other_app", "build_id": "123"}, False),
            ({"status": "ok", "build_id": "123"}, True),
            ({"status": "ok"}, False),
        ):
            raw = json.dumps(payload).encode("utf-8")
            with mock.patch.object(fs_tray, "urlopen", return_value=_FakeResp(raw)):
                self.assertEqual(fs_tray._is_noframe_ui_alive(7870), expected, payload)

    def test_foreign_comfy_and_llm_procs_are_not_adopted_or_killed(self):
        import psutil

        foreign_comfy = mock.MagicMock()
        foreign_comfy.pid = 77771
        foreign_comfy.name.return_value = "python.exe"
        foreign_comfy.cmdline.return_value = [r"D:\ExternalTools\python.exe", "main.py", "--port", "8188"]
        foreign_comfy.exe.return_value = r"D:\ExternalTools\python.exe"
        foreign_comfy.cwd.return_value = r"D:\ExternalTools\ComfyUI"
        foreign_comfy.children.return_value = []

        foreign_llm = mock.MagicMock()
        foreign_llm.pid = 77772
        foreign_llm.name.return_value = "llama-server.exe"
        foreign_llm.cmdline.return_value = [r"D:\OtherLLM\llama-server.exe", "--port", "8081"]
        foreign_llm.exe.return_value = r"D:\OtherLLM\llama-server.exe"
        foreign_llm.cwd.return_value = r"D:\OtherLLM"
        foreign_llm.children.return_value = []

        conn_comfy = mock.MagicMock(status=psutil.CONN_LISTEN, laddr=mock.MagicMock(port=8188), pid=77771)
        conn_llm = mock.MagicMock(status=psutil.CONN_LISTEN, laddr=mock.MagicMock(port=8081), pid=77772)

        with (
            mock.patch.object(fs_tray, "_get_comfy_dir", return_value=r"D:\NoFrame\ComfyUI"),
            mock.patch.object(fs_tray, "_get_llm_dir", return_value=r"D:\NoFrame\llm"),
            mock.patch.object(fs_tray, "_JOB_HANDLE", 1),
            mock.patch.object(fs_tray, "_job_assign_pid") as m_assign,
            mock.patch("psutil.process_iter", return_value=[foreign_comfy, foreign_llm]),
            mock.patch("psutil.net_connections", return_value=[conn_comfy, conn_llm]),
            mock.patch("psutil.Process", side_effect=lambda pid: foreign_comfy if pid == 77771 else foreign_llm),
        ):
            fs_tray._adopt_orphans()
            self.assertFalse(fs_tray._is_expected_service_proc(foreign_comfy, "comfy"))
            self.assertFalse(fs_tray._is_expected_service_proc(foreign_llm, "llm"))
            fs_tray._kill_port(8188, service_key="comfy")
            fs_tray._kill_port(8081, service_key="llm")

        m_assign.assert_not_called()
        foreign_comfy.terminate.assert_not_called()
        foreign_llm.terminate.assert_not_called()

    def test_service_start_ipc_clears_error_and_repeated_error_increments_seq(self):
        import shutil
        import tempfile
        from urllib.request import Request, urlopen

        tmp = tempfile.mkdtemp(prefix="fs_tray_ipc_seq_")
        ipc_file = os.path.join(tmp, "tray_ipc.json")
        tray = fs_tray.FSTray.__new__(fs_tray.FSTray)
        tray._enqueue_tk = mock.MagicMock()

        orig_ipc_path = fs_tray.IPC_FILE_PATH
        orig_port = fs_tray._IPC_PORT
        orig_tok = fs_tray._IPC_TOKEN
        srv = None
        try:
            fs_tray.IPC_FILE_PATH = ipc_file
            fs_tray._SERVICE_ERRORS.clear()
            fs_tray._SERVICE_ERROR_SEQ.clear()
            with mock.patch.object(fs_tray, "_logs", return_value=tmp):
                fs_tray._log_service_error("comfy", "comfy_log.txt", "same error")
            tray._start_ipc_server()
            srv = tray._ipc_server
            port = fs_tray._IPC_PORT
            token = fs_tray._IPC_TOKEN

            def _ipc(path):
                req = Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=b"{}",
                    headers={"Content-Type": "application/json", "X-FS-Token": token},
                    method="POST",
                )
                with urlopen(req, timeout=3.0) as r:
                    return json.loads(r.read().decode("utf-8"))

            before = _ipc("/service-errors")
            self.assertEqual(before["errors"]["comfy"], "same error")
            seq1 = before["seqs"]["comfy"]
            self.assertEqual(seq1, 1)

            _ipc("/service/comfy/start")
            cleared = _ipc("/service-errors")
            self.assertNotIn("comfy", cleared["errors"])

            with mock.patch.object(fs_tray, "_logs", return_value=tmp):
                fs_tray._log_service_error("comfy", "comfy_log.txt", "same error")
            after = _ipc("/service-errors")
            self.assertEqual(after["errors"]["comfy"], "same error")
            self.assertGreater(after["seqs"]["comfy"], seq1)
        finally:
            if srv is not None:
                srv.shutdown()
                srv.server_close()
            fs_tray._SERVICE_ERRORS.clear()
            fs_tray._SERVICE_ERROR_SEQ.clear()
            fs_tray.IPC_FILE_PATH = orig_ipc_path
            fs_tray._IPC_PORT = orig_port
            fs_tray._IPC_TOKEN = orig_tok
            shutil.rmtree(tmp, ignore_errors=True)

    @unittest.skipUnless(sys.platform == "win32", "Windows EnumWindows test")
    def test_focus_ui_window_matches_edit_and_legacy_titles(self):
        import ctypes

        for title, expect in (
            ("NoFrame Studio — Edit - Google Chrome", True),
            ("NoFrame Studio - Edit - Microsoft Edge", True),
            ("NoFrame Studio — Qwen Edit - Chrome", True),
            ("Starting NoFrame Studio", False),
            ("NoFrame Studio Docs - Chrome", False),
        ):
            focused: list[int] = []

            class _FakeUser32:
                def __init__(self):
                    self.IsWindowVisible = mock.MagicMock(return_value=True)
                    self.GetWindowTextLengthW = mock.MagicMock(return_value=len(title))
                    self.GetWindowTextW = mock.MagicMock(
                        side_effect=lambda _hwnd, buf, _n: (setattr(buf, "value", title) or len(title))
                    )
                    self.EnumWindows = mock.MagicMock(
                        side_effect=lambda cb, _lp: (cb(1234, None) or True)
                    )

            with mock.patch.object(ctypes, "windll", create=True) as m_windll, mock.patch.object(
                fs_tray, "_force_foreground", side_effect=lambda h: focused.append(h)
            ):
                m_windll.user32 = _FakeUser32()
                ok = fs_tray._focus_ui_window(exact_only=True)
            self.assertEqual(ok, expect, msg=f"title={title!r}")
            self.assertEqual(focused, [1234] if expect else [])

    def test_build_comfy_cmd_enforces_listen_and_blocks_abbreviated_flags(self):
        import shutil
        import tempfile

        tmp = tempfile.mkdtemp(prefix="fs_tray_cmd_")
        try:
            main_py = os.path.join(tmp, "main.py")
            py_exe = os.path.join(tmp, "python.exe")
            for p in (main_py, py_exe):
                with open(p, "w", encoding="utf-8") as f:
                    f.write("")
            with (
                mock.patch.object(fs_tray, "_maybe_reload_cfg"),
                mock.patch.object(fs_tray._cfg, "resolve_comfy_python", return_value=py_exe),
                mock.patch.object(fs_tray._cfg, "vram_profile_args", return_value=([], 0)),
                mock.patch.object(fs_tray._cfg, "comfy_extra_args", return_value="--lowvram"),
            ):
                cmd, err = fs_tray._build_comfy_cmd(tmp)
            self.assertIsNone(err)
            assert cmd is not None
            self.assertIn("--listen", cmd)
            self.assertEqual(cmd[cmd.index("--listen") + 1], "127.0.0.1")

            for bad in ("--lis 0.0.0.0", "--po 9999", "--enable-cors *", "--enable-c=*"):
                with (
                    mock.patch.object(fs_tray, "_maybe_reload_cfg"),
                    mock.patch.object(fs_tray._cfg, "resolve_comfy_python", return_value=py_exe),
                    mock.patch.object(fs_tray._cfg, "vram_profile_args", return_value=([], 0)),
                    mock.patch.object(fs_tray._cfg, "comfy_extra_args", return_value=bad),
                ):
                    cmd_b, err_b = fs_tray._build_comfy_cmd(tmp)
                self.assertIsNone(cmd_b, msg=bad)
                self.assertIsNotNone(err_b, msg=bad)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_internal_shutdown_endpoint_and_ipc_file_location(self):
        from fastapi.testclient import TestClient
        from fs.api import app as app_mod

        norm_ipc = os.path.normcase(os.path.abspath(fs_tray.IPC_FILE_PATH))
        logs_dir = os.path.normcase(os.path.abspath(os.path.join(fs_tray.APP_DIR, "logs")))
        self.assertFalse(norm_ipc.startswith(logs_dir + os.sep))

        fake_srv = mock.MagicMock()
        fake_srv.should_exit = False
        app_mod.register_uvicorn_server(fake_srv)
        try:
            with TestClient(app_mod.app) as client, mock.patch.dict(
                os.environ, {"FS_TRAY_TOKEN": "tok_test_xyz"}, clear=False
            ):
                r_no = client.post(
                    "/api/internal/shutdown",
                    headers={"Host": "127.0.0.1:7870", "Origin": "http://127.0.0.1:7870"},
                )
                self.assertEqual(r_no.status_code, 403)
                r_bad = client.post(
                    "/api/internal/shutdown",
                    headers={"Host": "127.0.0.1:7870", "Origin": "http://127.0.0.1:7870", "X-FS-Token": "wrong"},
                )
                self.assertEqual(r_bad.status_code, 403)
                r_ok = client.post(
                    "/api/internal/shutdown",
                    headers={"Host": "127.0.0.1:7870", "Origin": "http://127.0.0.1:7870", "X-FS-Token": "tok_test_xyz"},
                )
                self.assertEqual(r_ok.status_code, 200)
                self.assertTrue(fake_srv.should_exit)
        finally:
            app_mod.register_uvicorn_server(None)


if __name__ == "__main__":
    unittest.main()
