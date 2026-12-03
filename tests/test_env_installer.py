# -*- coding: utf-8 -*-
"""Unit & API tests for fs.core.env_installer and /api/env/* routes."""
from __future__ import annotations

import io
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from fs.api import app as app_mod
from fs.core import config, env_installer

HEADERS = {
    "Host": "127.0.0.1:7870",
    "Origin": "http://127.0.0.1:7870",
}


class TestEnvInstaller(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="fs_env_test_"))
        self._cfg_file = self._tmp / "app_config.json"
        self._patches = [
            mock.patch.object(config, "APP_CONFIG_PATH", self._cfg_file),
        ]
        for p in self._patches:
            p.start()
        config.reload_config()
        self.client = TestClient(app_mod.app)

    def tearDown(self) -> None:
        for p in self._patches:
            p.stop()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_parse_nvidia_smi_output(self) -> None:
        rtx3050 = env_installer.parse_nvidia_smi_output("NVIDIA GeForce RTX 3050 Ti Laptop GPU, 4096, 560.94\n")
        self.assertTrue(rtx3050["found"])
        self.assertEqual(rtx3050["vram_mb"], 4096)
        self.assertEqual(rtx3050["driver_major"], 560)
        self.assertEqual(rtx3050["recommended_torch_cuda"], "cu124")
        self.assertEqual(rtx3050["recommended_llama_backend"], "cuda-12.4")
        self.assertEqual(rtx3050["recommended_vram_profile"], "8gb")

        rtx4070 = env_installer.parse_nvidia_smi_output("NVIDIA GeForce RTX 4070, 12288, 572.16\n")
        self.assertEqual(rtx4070["recommended_torch_cuda"], "cu128")
        self.assertEqual(rtx4070["recommended_llama_backend"], "cuda-12.4")
        self.assertEqual(rtx4070["recommended_vram_profile"], "12gb")

        rtx4080 = env_installer.parse_nvidia_smi_output("NVIDIA GeForce RTX 4080, 16384, 580.10\n")
        self.assertEqual(rtx4080["recommended_torch_cuda"], "cu130")
        self.assertEqual(rtx4080["recommended_vram_profile"], "16gb+")

        rtx5060 = env_installer.parse_nvidia_smi_output("NVIDIA GeForce RTX 5060, 8151, 621.40\n")
        self.assertEqual(rtx5060["recommended_torch_cuda"], "cu130")
        self.assertEqual(rtx5060["recommended_llama_backend"], "cuda-12.4")
        self.assertEqual(rtx5060["recommended_vram_profile"], "8gb")

        old_drv = env_installer.parse_nvidia_smi_output("NVIDIA GeForce GTX 1070, 8192, 535.98\n")
        self.assertEqual(old_drv["recommended_torch_cuda"], "cu124")
        self.assertEqual(old_drv["recommended_llama_backend"], "cpu")
        self.assertEqual(old_drv["recommended_vram_profile"], "8gb")

        none_gpu = env_installer.parse_nvidia_smi_output("")
        self.assertFalse(none_gpu["found"])
        self.assertEqual(none_gpu["recommended_torch_cuda"], "cpu")
        self.assertEqual(none_gpu["recommended_llama_backend"], "cpu")
        self.assertEqual(none_gpu["recommended_vram_profile"], "8gb")

    def test_apply_recommended_vram_profile(self) -> None:
        config._atomic_write_json(self._cfg_file, {"vram_profile": "8gb", "auto_start_llm": True})
        with mock.patch.object(
            env_installer.EnvInstaller,
            "detect_gpu",
            return_value={"found": True, "vram_mb": 16384, "recommended_vram_profile": "16gb+"},
        ):
            chosen = env_installer.apply_recommended_vram_profile(self._cfg_file)
        self.assertEqual(chosen, "16gb+")
        saved = config._read_json(self._cfg_file)
        self.assertEqual(saved.get("vram_profile"), "16gb+")
        self.assertTrue(saved.get("auto_start_llm"))

        # Low-VRAM GPU (<6.5 GB, e.g. 4 GB laptop RTX 3050 Ti) disables auto_start_llm on fresh init
        config._atomic_write_json(self._cfg_file, {"vram_profile": "8gb", "auto_start_llm": True})
        with mock.patch.object(
            env_installer.EnvInstaller,
            "detect_gpu",
            return_value={"found": True, "vram_mb": 4096, "recommended_vram_profile": "8gb"},
        ):
            chosen_low = env_installer.apply_recommended_vram_profile(self._cfg_file)
        self.assertEqual(chosen_low, "8gb")
        saved_low = config._read_json(self._cfg_file)
        self.assertEqual(saved_low.get("vram_profile"), "8gb")
        self.assertFalse(saved_low.get("auto_start_llm"))

    def test_check_free_space_rejects_low_disk(self) -> None:
        low_usage = shutil._ntuple_diskusage(100 * 1024 ** 3, 98 * 1024 ** 3, 2 * 1024 ** 3)
        with mock.patch("shutil.disk_usage", return_value=low_usage):
            with self.assertRaises(ValueError):
                env_installer._check_free_space(self._tmp / "ComfyUI", env_installer._MIN_COMFY_FREE_BYTES)

    def test_select_llama_release_assets(self) -> None:
        assets = [
            {
                "name": "llama-b5000-bin-win-cuda-12.4-x64.zip",
                "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b5000/llama-b5000-bin-win-cuda-12.4-x64.zip",
            },
            {
                "name": "cudart-llama-bin-win-cuda-12.4-x64.zip",
                "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b5000/cudart-llama-bin-win-cuda-12.4-x64.zip",
            },
            {
                "name": "llama-b5000-bin-win-cpu-x64.zip",
                "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b5000/llama-b5000-bin-win-cpu-x64.zip",
            },
        ]

        cuda_sel = env_installer.select_llama_release_assets(assets, "cuda-12.4")
        self.assertEqual(
            [a["name"] for a in cuda_sel],
            ["llama-b5000-bin-win-cuda-12.4-x64.zip", "cudart-llama-bin-win-cuda-12.4-x64.zip"],
        )

        cpu_sel = env_installer.select_llama_release_assets(assets, "cpu")
        self.assertEqual([a["name"] for a in cpu_sel], ["llama-b5000-bin-win-cpu-x64.zip"])

        releases = [
            {"tag_name": "v1.1.0", "prerelease": False, "assets": []},
            {"tag_name": "b5000", "prerelease": True, "assets": assets},
        ]
        tag, picked = env_installer.select_llama_release_from_list(releases, "cuda-12.4")
        self.assertEqual(tag, "b5000")
        self.assertEqual(len(picked), 2)

    def test_filter_requirements_without_torch(self) -> None:
        raw = "\n".join([
            "comfyui-frontend-package==1.57.6",
            "torch",
            "torchsde",
            "torchvision>=0.19.0",
            "torchaudio==2.5.0",
            "safetensors>=0.4.2",
            "comfy-kitchen==0.2.40",
        ])
        filtered = env_installer.filter_requirements_without_torch(raw)
        lines = filtered.splitlines()
        self.assertIn("comfyui-frontend-package==1.57.6", lines)
        self.assertIn("torchsde", lines)
        self.assertIn("safetensors>=0.4.2", lines)
        self.assertIn("comfy-kitchen==0.2.40", lines)
        self.assertNotIn("torch", lines)
        self.assertNotIn("torchvision>=0.19.0", lines)
        self.assertNotIn("torchaudio==2.5.0", lines)

    def test_safe_extract_zip_strip_and_rejects_traversal(self) -> None:
        good_zip = self._tmp / "good.zip"
        with zipfile.ZipFile(good_zip, "w") as zf:
            zf.writestr("ComfyUI-0.43/main.py", "print('ok')\n")
            zf.writestr("ComfyUI-0.43/comfy_extras/nodes_qwen.py", "TextEncodeQwenImage21\n")

        out_dir = self._tmp / "ComfyUI"
        env_installer.safe_extract_zip(good_zip, out_dir, strip_top_dir=True)
        self.assertTrue((out_dir / "main.py").is_file())
        self.assertTrue((out_dir / "comfy_extras" / "nodes_qwen.py").is_file())

        bad_zip = self._tmp / "bad.zip"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("../evil.txt", "nope")
        bad_zip.write_bytes(buf.getvalue())

        with self.assertRaises(ValueError):
            env_installer.safe_extract_zip(bad_zip, out_dir, strip_top_dir=False)

    def test_env_status_and_csrf_protection(self) -> None:
        resp = self.client.get("/api/env/status", headers={"Host": "127.0.0.1:7870"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        for key in ("gpu", "uv", "comfy", "llm", "jobs"):
            self.assertIn(key, data)

        csrf = self.client.post("/api/env/install/comfy", headers={"Host": "127.0.0.1:7870"}, json={})
        self.assertEqual(csrf.status_code, 403)
        self.assertEqual(csrf.json().get("error"), "invalid_origin")
