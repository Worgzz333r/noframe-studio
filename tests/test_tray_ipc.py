import unittest
import os
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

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


if __name__ == "__main__":
    unittest.main()
