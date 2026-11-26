import unittest
import os
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from unittest import mock

import fs_tray


class TestTrayIPC(unittest.TestCase):
    def setUp(self):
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

        m_kill_port.assert_called_once_with(8188)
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


if __name__ == "__main__":
    unittest.main()
