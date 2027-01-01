# -*- coding: utf-8 -*-
"""Unit tests for dev-only routes_dev API and smoke_live_gpu CLI."""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from fs.api import routes_dev

ROOT_DIR = Path(__file__).resolve().parents[1]


class TestDevTools(unittest.TestCase):
    def setUp(self) -> None:
        self._app = FastAPI()
        self._app.include_router(routes_dev.router)
        self._client = TestClient(self._app)

    def test_status_and_logs_allowlist(self) -> None:
        with mock.patch("fs.api.routes_system.collect_system_stats", return_value={"comfy_online": False, "llm_online": False}):
            r = self._client.get("/api/dev/status")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertTrue(data["ok"])
        self.assertIn("task", data)

        r_ok = self._client.get("/api/dev/logs?source=ui&lines=20")
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()["source"], "ui")

        for bad in ("../app_config.json", "secrets", "app_comfy.py"):
            r_bad = self._client.get("/api/dev/logs", params={"source": bad})
            self.assertEqual(r_bad.status_code, 400)

    def test_smoke_and_test_validation(self) -> None:
        r_bad_fam = self._client.post("/api/dev/smoke/start", json={"families": ["unknown_model"]})
        self.assertEqual(r_bad_fam.status_code, 400)

        r_empty_fam = self._client.post("/api/dev/smoke/start", json={"families": []})
        self.assertEqual(r_empty_fam.status_code, 400)

        r_bad_preset = self._client.post("/api/dev/tests/start", json={"preset": "rm -rf /"})
        self.assertEqual(r_bad_preset.status_code, 422)

    def test_ui_trigger_and_cleanup(self) -> None:
        events: list[tuple[str, dict]] = []
        with mock.patch("fs.api.app.broadcast_event", side_effect=lambda et, p: events.append((et, p))):
            r_inj = self._client.post("/api/dev/ui-trigger/queue-error", json={"action": "inject"})
            self.assertEqual(r_inj.status_code, 200)
            self.assertIn("SimulatedQueueError", r_inj.json()["last_error"]["error"])

            r_clr = self._client.post("/api/dev/ui-trigger/queue-error", json={"action": "clear"})
            self.assertEqual(r_clr.status_code, 200)

        self.assertEqual(len(events), 2)
        self.assertEqual(events[0][0], "queue_state")

        with mock.patch("fs.core.history.cleanup_temp_and_logs", return_value={"removed": 0}):
            r_cln = self._client.post("/api/dev/cleanup")
        self.assertEqual(r_cln.status_code, 200)
        self.assertTrue(r_cln.json()["ok"])

    def test_cli_scripts_help(self) -> None:
        for script in ("tests/smoke_live_gpu.py", "tests/verify_installer_e2e.py"):
            res = subprocess.run(
                [sys.executable, str(ROOT_DIR / script), "--help"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"{script} --help failed: {res.stderr}")

    def test_launch_sequence_strips_dev_and_tray_env_vars(self) -> None:
        import io
        import os
        import time

        captured_envs: list[dict[str, str]] = []

        class _FakeProc:
            pid = 999999
            returncode = 0

            def __init__(self, _cmd, **kwargs) -> None:
                captured_envs.append(dict(kwargs.get("env") or {}))
                self.stdout = io.StringIO("ok\n")

            def wait(self, timeout=None) -> int:
                return 0

            def poll(self) -> int:
                return 0

        with (
            mock.patch.dict(
                os.environ,
                {
                    "FS_DEV_TOOLS": "1",
                    "FS_PORT": "7899",
                    "FS_TRAY_TOKEN": "secret-tok",
                    "FS_TRAY_PORT": "7900",
                },
                clear=False,
            ),
            mock.patch("fs.api.routes_dev.subprocess.Popen", side_effect=_FakeProc),
        ):
            started = routes_dev._launch_sequence("tests", "env-strip-check", [("step1", ["echo", "ok"])])
            self.assertTrue(started)
            deadline = time.monotonic() + 5.0
            while routes_dev._task_snapshot()["running"] and time.monotonic() < deadline:
                time.sleep(0.02)

        self.assertEqual(len(captured_envs), 1)
        child_env = captured_envs[0]
        for leaked in ("FS_DEV_TOOLS", "FS_PORT", "FS_TRAY_TOKEN", "FS_TRAY_PORT"):
            self.assertNotIn(leaked, child_env)


if __name__ == "__main__":
    unittest.main()
