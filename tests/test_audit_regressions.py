# -*- coding: utf-8 -*-
"""Regression tests for backend audit fixes (config validation, retention count, studio locks, uploads, orphans)."""
from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from PIL import Image

from fs.api import app as app_mod
from fs.core import config, enhancer, history, pills, queue as queue_mod, sliders

HEADERS = {
    "Host": "127.0.0.1:7870",
    "Origin": "http://127.0.0.1:7870",
}


def _img_bytes(fmt: str = "JPEG", size: tuple[int, int] = (64, 64), color: tuple[int, int, int] = (180, 90, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    return buf.getvalue()


class TestAuditRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="fs_audit_reg_"))
        self._hist_dir = self._tmp / "history"
        self._hist_dir.mkdir(parents=True, exist_ok=True)
        self._cfg_file = self._tmp / "app_config.json"
        self._ui_file = self._tmp / "ui_settings_v2.json"
        self._jobs_file = self._tmp / "fs_jobs.json"
        self._staging = self._tmp / "staging"

        self._q = queue_mod.JobQueue(
            jobs_file=self._jobs_file,
            staging_root=self._staging,
            ws_factory=lambda _u, _t: None,
            poll_interval=0.1,
        )
        self._q.pause()

        self._patches = [
            mock.patch.object(config, "APP_CONFIG_PATH", self._cfg_file),
            mock.patch.object(config, "UI_SETTINGS_V2_PATH", self._ui_file),
            mock.patch.object(config, "history_dir", return_value=str(self._hist_dir)),
            mock.patch.object(queue_mod, "get_queue", return_value=self._q),
        ]
        for p in self._patches:
            p.start()
        config.reload_config()
        history._MIGRATED_PATH = None
        history._invalidate_cache()
        self.client = TestClient(app_mod.app)

    def tearDown(self) -> None:
        self._q.stop(timeout=2.0)
        for p in self._patches:
            p.stop()
        history._MIGRATED_PATH = None
        history._invalidate_cache()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_config_rejects_empty_dir_unc_and_file_scheme(self) -> None:
        # Empty output_dir must be rejected with 400
        r1 = self.client.put("/api/config", headers=HEADERS, json={"output_dir": "   "})
        self.assertEqual(r1.status_code, 400)

        # UNC path must be rejected with 400
        r2 = self.client.put("/api/config", headers=HEADERS, json={"output_dir": r"\\evil-server\share"})
        self.assertEqual(r2.status_code, 400)

        # file:// scheme in comfy_url must be rejected with 400
        r3 = self.client.put("/api/config", headers=HEADERS, json={"comfy_url": "file:///C:/Windows/win.ini"})
        self.assertEqual(r3.status_code, 400)

        # Valid http URL and local dir succeed
        r4 = self.client.put(
            "/api/config",
            headers=HEADERS,
            json={"comfy_url": "http://127.0.0.1:8188/", "output_dir": str(self._hist_dir)},
        )
        self.assertEqual(r4.status_code, 200)
        self.assertEqual(r4.json()["config"]["comfy_url"], "http://127.0.0.1:8188")

    def test_retention_confirm_counts_only_non_bookmarked_records(self) -> None:
        src = self._tmp / "sample.png"
        src.write_bytes(_img_bytes("PNG"))
        ids = []
        for i in range(4):
            rec = history.log_generation("qwen", f"p{i}", {"seed": i}, out_path=str(src))
            ids.append(rec["id"])
        # Bookmark 2 of the 4 records -> only 2 non-bookmarked records remain
        history.toggle_bookmark(ids[0])
        history.toggle_bookmark(ids[1])
        self.assertEqual(history.count_non_bookmarked(), 2)

        # Setting history_limit=2 should NOT require confirmation because only 2 non-bookmarked records exist
        r_ok = self.client.put("/api/config", headers=HEADERS, json={"history_limit": 2})
        self.assertEqual(r_ok.status_code, 200)
        self.assertFalse(r_ok.json().get("requires_confirm", False))

        # Setting history_limit=1 SHOULD require confirmation with will_delete_count == 1
        r_confirm = self.client.put("/api/config", headers=HEADERS, json={"history_limit": 1})
        self.assertEqual(r_confirm.status_code, 200)
        self.assertTrue(r_confirm.json().get("requires_confirm"))
        self.assertEqual(r_confirm.json()["will_delete_count"], 1)

    def test_jpeg_upload_is_normalized_to_valid_png(self) -> None:
        jpg = _img_bytes("JPEG", size=(80, 60))
        r = self.client.post(
            "/api/generate",
            headers=HEADERS,
            data={"params": json.dumps({"prompt": "normalize jpeg", "steps": 15})},
            files={"image": ("photo.jpg", jpg, "image/jpeg")},
        )
        self.assertEqual(r.status_code, 200)
        jid = r.json()["job_id"]
        det = self._q.get_job_detail(jid)
        staged_path = det["files"]["image"]
        self.assertTrue(staged_path.endswith(".png"))
        with Image.open(staged_path) as im:
            self.assertEqual(im.format, "PNG")
            self.assertEqual(im.size, (80, 60))

    def test_ui_settings_sanitizes_corrupt_types(self) -> None:
        r = self.client.put(
            "/api/ui-settings",
            headers=HEADERS,
            json={
                "steps": "999",
                "denoise": -5,
                "seed": "not_a_seed",
                "pills": "not_a_list",
                "sliders": ["not_a_dict"],
                "upscale_method": "4x-UltraSharp",
            },
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["steps"], 100)
        self.assertEqual(body["denoise"], 0.05)
        self.assertEqual(body["seed"], -1)
        self.assertEqual(body["pills"], [])
        self.assertEqual(body["sliders"], {})
        self.assertEqual(body["upscale_method"], "ultrasharp")

    def test_ui_settings_theme_sanitization_and_reset_preserves_theme(self) -> None:
        r = self.client.put(
            "/api/ui-settings",
            headers=HEADERS,
            json={"ui_surface": "GRAPHITE", "ui_accent": "SKY"},
        )
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["ui_surface"], "graphite")
        self.assertEqual(body["ui_accent"], "sky")

        for surf in ("DAYLIGHT", "PAPER"):
            r_lt = self.client.put(
                "/api/ui-settings",
                headers=HEADERS,
                json={"ui_surface": surf},
            )
            self.assertEqual(r_lt.status_code, 200)
            self.assertEqual(r_lt.json()["ui_surface"], surf.lower())

        r_hex = self.client.put(
            "/api/ui-settings",
            headers=HEADERS,
            json={"ui_surface": "invalid_surface", "ui_accent": "#33aa77", "ui_header": "invalid_hdr"},
        )
        self.assertEqual(r_hex.status_code, 200)
        self.assertEqual(r_hex.json()["ui_surface"], "obsidian")
        self.assertEqual(r_hex.json()["ui_accent"], "#33aa77")
        self.assertEqual(r_hex.json()["ui_header"], "standard")

        r_bad = self.client.put(
            "/api/ui-settings",
            headers=HEADERS,
            json={"ui_accent": "javascript:alert(1)"},
        )
        self.assertEqual(r_bad.status_code, 200)
        self.assertEqual(r_bad.json()["ui_accent"], "olive")

        self.client.put(
            "/api/ui-settings",
            headers=HEADERS,
            json={"ui_surface": "paper", "ui_accent": "lavender", "ui_header": "compact", "steps": 40},
        )
        r_reset = self.client.post("/api/ui-settings/reset", headers=HEADERS)
        self.assertEqual(r_reset.status_code, 200)
        settings = r_reset.json()["settings"]
        self.assertEqual(settings["steps"], 25)
        self.assertEqual(settings["ui_surface"], "paper")
        self.assertEqual(settings["ui_accent"], "lavender")
        self.assertEqual(settings["ui_header"], "compact")

    def test_enhancer_mask_preview_does_not_leak_temp_file(self) -> None:
        img_p = self._tmp / "base.png"
        msk_p = self._tmp / "mask.png"
        img_p.write_bytes(_img_bytes("PNG", size=(2000, 1500)))
        msk_p.write_bytes(_img_bytes("PNG", size=(2000, 1500), color=(255, 255, 255)))
        leaked_tmp = Path(tempfile.gettempdir()) / "qwen_mask_preview.png"
        if leaked_tmp.is_file():
            leaked_tmp.unlink()

        captured_body = {}

        def _fake_api(_url, body=None, timeout=120):
            captured_body.update(body or {})
            return {"choices": [{"message": {"content": "```json\n{\"rewritten_prompt\": \"clean in-memory result\"}\n```"}}]}

        with mock.patch("fs.core.enhancer.ensure_sidecar"), mock.patch("fs.core.comfy.api", side_effect=_fake_api):
            res = enhancer.enhance_prompt("add warm light", image_path=str(img_p), mask_path=str(msk_p))

        self.assertEqual(res, "clean in-memory result")
        self.assertFalse(leaked_tmp.is_file())

    def test_modular_enhancer_modes_and_observed_json_parser(self) -> None:
        # 1. Context-modular system prompt selection & pill isolation
        t2i_sys = enhancer.build_enhancer_system_prompt(has_image=False, mode="rich")
        self.assertIn("Text-to-Image mode", t2i_sys)
        self.assertIn("Style (Rich)", t2i_sys)
        self.assertNotIn("Mask boundary", t2i_sys)
        self.assertNotIn('"observed"', t2i_sys)

        mask_sys = enhancer.build_enhancer_system_prompt(
            has_image=True,
            has_mask=True,
            has_refs=True,
            mode="strict",
            instruction="wearing bikini top and bikini bottom, no other clothes",
        )
        bal_sys = enhancer.build_enhancer_system_prompt(
            has_image=True,
            mode="balanced",
            instruction="replace all her clothes with a matte black string bikini",
        )
        rich_sys = enhancer.build_enhancer_system_prompt(
            has_image=True,
            mode="rich",
            instruction="change jacket to linen top",
        )
        nudity_sys = enhancer.build_enhancer_system_prompt(
            has_image=True,
            mode="strict",
            instruction="naked",
            infer_breast_size=True,
        )
        nudity_no_size_sys = enhancer.build_enhancer_system_prompt(
            has_image=True,
            mode="strict",
            instruction="naked",
            infer_breast_size=False,
        )
        uk_nudity_sys = enhancer.build_enhancer_system_prompt(
            has_image=True,
            mode="balanced",
            instruction="роздягни",
        )
        self.assertIn("Style (Strict)", mask_sys)
        self.assertIn("Mask boundary", mask_sys)
        self.assertIn("Visual references", mask_sys)
        self.assertIn("Omit the mask, tint, and any editor markings", mask_sys)
        self.assertIn("Keep each attribute paired with its requested source", mask_sys)
        self.assertIn('"observed"', mask_sys)
        self.assertIn("NEVER lock or add unrequested preservation claims", mask_sys)
        self.assertIn("NEVER write 'nude'", mask_sys)
        self.assertNotIn("Nudity / clothing removal:", mask_sys)
        self.assertNotIn("Nudity / clothing removal:", bal_sys)
        self.assertIn("Nudity / clothing removal:", nudity_sys)
        self.assertIn("Inspect the visible chest contour", nudity_sys)
        self.assertIn("Do NOT state a specific breast size", nudity_no_size_sys)
        self.assertIn("Nudity / clothing removal:", uk_nudity_sys)

        from fs.core import pipeline as _pl
        s_defs = [{"id": "sb", "label": "Breast Size", "cat": "Breasts", "min": -2, "max": 2, "step": 1, "default": 0, "steps": {"-1": "smaller breasts", "1": "larger breasts"}, "hidden": False}]
        self.assertFalse(_pl._has_active_breast_slider(s_defs, {"sb": 0}))
        self.assertTrue(_pl._has_active_breast_slider(s_defs, {"sb": -1}))
        self.assertNotIn("If the instruction is empty", mask_sys)
        ex1_strict = json.loads(mask_sys.split("Example 1:\n", 1)[1].split("\nExample 2:", 1)[0])
        ex1_bal = json.loads(bal_sys.split("Example 1:\n", 1)[1].split("\nExample 2:", 1)[0])
        ex1_rich = json.loads(rich_sys.split("Example 1:\n", 1)[1].split("\nExample 2:", 1)[0])
        self.assertNotEqual(ex1_strict["prompt"], ex1_bal["prompt"])
        self.assertNotEqual(ex1_bal["prompt"], ex1_rich["prompt"])
        for ex1 in (ex1_strict, ex1_bal, ex1_rich):
            self.assertNotIn("fully nude", ex1["prompt"].lower())
            self.assertNotIn("swimwear", ex1["prompt"].lower())
            self.assertNotIn("bikini", ex1["prompt"].lower())
        self.assertGreater(len(ex1_rich["prompt"]), len(ex1_bal["prompt"]))
        self.assertGreater(len(ex1_bal["prompt"]), len(ex1_strict["prompt"]))
        ex2_json = json.loads(mask_sys.split("Example 2:\n", 1)[1])
        self.assertNotIn("grey hoodie", ex2_json["prompt"])

        # Nudity instructions get tailored anatomy + size Example 1 without bikini contamination
        n_bal = enhancer.build_enhancer_system_prompt(has_image=True, mode="balanced", instruction="naked", infer_breast_size=True)
        n_rich = enhancer.build_enhancer_system_prompt(has_image=True, mode="rich", instruction="naked", infer_breast_size=True)
        ex1_n_strict = json.loads(nudity_sys.split("Example 1:\n", 1)[1].split("\nExample 2:", 1)[0])
        ex1_n_no_size = json.loads(nudity_no_size_sys.split("Example 1:\n", 1)[1].split("\nExample 2:", 1)[0])
        ex1_n_bal = json.loads(n_bal.split("Example 1:\n", 1)[1].split("\nExample 2:", 1)[0])
        ex1_n_rich = json.loads(n_rich.split("Example 1:\n", 1)[1].split("\nExample 2:", 1)[0])
        for nex in (ex1_n_strict, ex1_n_bal, ex1_n_rich):
            self.assertIn("fully nude", nex["prompt"])
            self.assertIn("nipples", nex["prompt"])
            self.assertIn("medium-full", nex["prompt"])
            self.assertNotIn("bikini", nex["prompt"].lower())
        self.assertIn("fully nude", ex1_n_no_size["prompt"])
        self.assertIn("nipples", ex1_n_no_size["prompt"])
        self.assertNotIn("medium-full", ex1_n_no_size["prompt"])
        self.assertGreater(len(ex1_n_rich["prompt"]), len(ex1_n_bal["prompt"]))
        self.assertGreater(len(ex1_n_bal["prompt"]), len(ex1_n_strict["prompt"]))

        # Back-view topless grounding & cast-shadow continuity
        topless_bal = enhancer.build_enhancer_system_prompt(has_image=True, mode="balanced", instruction="topless", infer_breast_size=True)
        self.assertIn("back/rear view", topless_bal)
        self.assertIn("NEVER mention breasts", topless_bal)
        self.assertIn("cast shadows", topless_bal)
        ex2_n_bal = json.loads(topless_bal.split("Example 2:\n", 1)[1])
        self.assertIn("bare back", ex2_n_bal["prompt"])
        self.assertNotIn("breasts", ex2_n_bal["prompt"].lower())
        self.assertNotIn("nipples", ex2_n_bal["prompt"].lower())

        # Universal multi-intent routing + valid JSON examples + observed extraction
        self.assertEqual(enhancer._detect_edit_intent("add text 'OPEN' on the sign"), "text")
        self.assertEqual(enhancer._detect_edit_intent("change lighting to neon night"), "lighting")
        self.assertEqual(enhancer._detect_edit_intent("replace background with Tokyo street"), "background")
        self.assertEqual(enhancer._detect_edit_intent("change car color to matte black"), "object")
        self.assertEqual(enhancer._detect_edit_intent("topless"), "nudity")
        self.assertEqual(enhancer._detect_edit_intent("replace denim jacket with red blazer"), "general")
        for instruction in (
            "Change only the jacket color to green. Do not change the background.",
            "Зміни лише колір куртки на зелений, фон не чіпай.",
            "Зроби фон darker, але залиш warm light.",
            "Change the background and lighting.",
            "Замініть тло на ліс.",
        ):
            with self.subTest(instruction=instruction):
                self.assertEqual(enhancer._detect_edit_intent(instruction), "general")
                prompt = enhancer.build_enhancer_system_prompt(has_image=True, mode="strict", instruction=instruction)
                self.assertIn("including mixed-language phrases", prompt)
                self.assertIn("Preserving every requirement takes priority", prompt)
                self.assertNotIn("Tokyo street", prompt)
        for sample_instr in (
            "add text 'OPEN' on the sign",
            "change lighting to neon night",
            "replace background with Tokyo street",
            "change car color to matte black",
            "replace denim jacket with red blazer",
            "topless",
        ):
            for m_name in ("strict", "balanced", "rich"):
                sp = enhancer.build_enhancer_system_prompt(has_image=True, mode=m_name, instruction=sample_instr)
                ex1_obj = json.loads(sp.split("Example 1:\n", 1)[1].split("\nExample 2:", 1)[0])
                self.assertTrue(ex1_obj.get("observed") and ex1_obj.get("prompt"))
        pr, obs = enhancer._parse_enhancer_json('{"observed": "back view, window light", "prompt": "remove t-shirt"}')
        self.assertEqual(pr, "remove t-shirt")
        self.assertEqual(obs, "back view, window light")

        # 2. JSON {observed, prompt} parser + malformed/truncated JSON fallbacks + plain text fallback
        self.assertEqual(
            enhancer._parse_enhancer_output('{"observed": "tanned muddy skin", "prompt": "remove top seamlessly"}'),
            "remove top seamlessly",
        )
        self.assertEqual(
            enhancer._parse_enhancer_output('{"observed": "mud", "prompt": "clean edit with \\"quotes\\""'),
            'clean edit with "quotes"',
        )
        self.assertEqual(
            enhancer._parse_enhancer_output('{"observed": "mud", "prompt": "Remove only the top, leaving her upper body'),
            "Remove only the top, leaving her upper body",
        )
        self.assertEqual(enhancer._parse_enhancer_output('{"observed": "tanned muddy skin'), "")
        self.assertEqual(enhancer._parse_enhancer_output('{"observed": "tanned muddy skin", "prompt": ""}'), "")
        self.assertEqual(
            enhancer._parse_enhancer_output("<think>hmm</think>Plain English prompt."),
            "Plain English prompt.",
        )

        # 3. Empty prompt raises ValueError before touching sidecar; truncated JSON triggers retry
        with mock.patch("fs.core.enhancer.ensure_sidecar") as m_sidecar:
            with self.assertRaises(ValueError):
                enhancer.enhance_prompt("   ")
            m_sidecar.assert_not_called()

        responses = iter(
            [
                {"choices": [{"message": {"content": '{"observed": "truncated before prompt'}}]},
                {"choices": [{"message": {"content": '{"observed": "portrait", "prompt": "retried valid prompt"}'}}]},
            ]
        )
        with mock.patch("fs.core.enhancer.ensure_sidecar"), mock.patch(
            "fs.core.comfy.api", side_effect=lambda *_a, **_kw: next(responses)
        ) as m_api:
            out = enhancer.enhance_prompt("blur background")
        self.assertEqual(out, "retried valid prompt")
        self.assertEqual(m_api.call_count, 2)

    def test_library_search_by_prompt_and_seed(self) -> None:
        out1 = self._tmp / "o1.png"
        out2 = self._tmp / "o2.png"
        out1.write_bytes(_img_bytes("PNG"))
        out2.write_bytes(_img_bytes("PNG"))
        history.log_generation(
            tab="qwen",
            prompt="neon cyberpunk alley at night",
            prompt_raw="cyberpunk alley",
            params={"seed": 11122, "model": "uc_int8"},
            out_path=str(out1),
        )
        history.log_generation(
            tab="qwen",
            prompt="warm sunlit meadow portrait",
            prompt_raw="sunlit meadow",
            params={"seed": 77742, "model": "uc_int8"},
            out_path=str(out2),
        )
        r1 = self.client.get("/api/library?q=cyberpunk", headers=HEADERS)
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()["total"], 1)
        self.assertIn("cyberpunk", r1.json()["items"][0]["prompt_raw"].lower())

        r2 = self.client.get("/api/library?q=77742", headers=HEADERS)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["total"], 1)
        self.assertIn("meadow", r2.json()["items"][0]["prompt_raw"].lower())

    def test_config_blocks_output_dir_change_while_queue_active(self) -> None:
        self._q.enqueue({"prompt": "queued test job", "auto_enhance": False})
        other_dir = str(self._tmp / "other_history")
        r = self.client.put(
            "/api/config",
            headers=HEADERS,
            json={"output_dir": other_dir},
        )
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.json().get("error"), "queue_active")

    def test_prepare_masked_qwen_crop_aligns_bottom_edge_to_multiple_of_32(self) -> None:
        from PIL import Image, ImageDraw
        from fs.core import pipeline

        img_p = self._tmp / "wide_odd_h.png"
        msk_p = self._tmp / "wide_odd_mask.png"
        Image.new("RGB", (640, 429), (120, 120, 120)).save(img_p, "PNG")
        msk = Image.new("L", (640, 429), 0)
        ImageDraw.Draw(msk).rectangle((220, 320, 340, 428), fill=255)
        msk.save(msk_p, "PNG")

        ctx = pipeline.prepare_masked_qwen_crop(
            str(img_p),
            str(msk_p),
            resolution="1024",
            upscale=True,
            work_dir=self._tmp,
        )
        self.assertIsNotNone(ctx)
        x0, y0, x1, y1 = ctx["crop_box"]
        self.assertEqual((x1 - x0) % 32, 0)
        self.assertEqual((y1 - y0) % 32, 0)
        self.assertGreaterEqual(x1 - x0, 256)
        self.assertGreaterEqual(y1 - y0, 256)

    def test_app_config_example_is_valid_utf8_json_without_bom(self) -> None:
        ex_path = Path(__file__).resolve().parent.parent / "app_config.example.json"
        raw = ex_path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        parsed = json.loads(raw.decode("utf-8"))
        for key in (
            "comfy_dir",
            "comfy_python",
            "comfy_url",
            "llm_dir",
            "llm_url",
            "llm_model",
            "llm_mmproj",
            "vram_profile",
            "comfy_extra_args",
            "auto_start_comfy",
            "auto_start_llm",
            "history_limit",
            "save_format",
        ):
            self.assertIn(key, parsed)

    def test_resolve_comfy_python_priority_and_relative_dirs(self) -> None:
        fake_root = self._tmp / "studio"
        fake_root.mkdir()
        comfy_parent = self._tmp / "portable"
        comfy = comfy_parent / "ComfyUI"
        comfy.mkdir(parents=True)

        app_venv_py = fake_root / ".venv" / "Scripts" / "python.exe"
        comfy_venv_py = comfy / ".venv" / "Scripts" / "python.exe"
        inner_emb_py = comfy / "python_embeded" / "python.exe"
        outer_emb_py = comfy_parent / "python_embeded" / "python.exe"
        explicit_py = self._tmp / "custom_py" / "python.exe"
        for p in (app_venv_py, comfy_venv_py, inner_emb_py, outer_emb_py, explicit_py):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("", encoding="utf-8")

        with mock.patch.object(config, "ROOT_DIR", fake_root):
            self.client.put(
                "/api/config",
                headers=HEADERS,
                json={"comfy_dir": r"..\portable\ComfyUI", "llm_dir": r"..\llm", "output_dir": "hist"},
            )
            self.assertEqual(Path(config.comfy_dir()).resolve(), comfy.resolve())
            self.assertEqual(Path(config.llm_dir()).resolve(), (fake_root / ".." / "llm").resolve())
            self.assertEqual(Path(config.resolve_path(config.cfg("output_dir", ""))).resolve(), (fake_root / "hist").resolve())

            # Priority: explicit -> ../python_embeded -> comfy/python_embeded -> comfy/.venv -> app/.venv
            self.assertEqual(Path(config.resolve_comfy_python()), outer_emb_py)
            outer_emb_py.unlink()
            self.assertEqual(Path(config.resolve_comfy_python()), inner_emb_py)
            inner_emb_py.unlink()
            self.assertEqual(Path(config.resolve_comfy_python()), comfy_venv_py)
            comfy_venv_py.unlink()
            self.assertEqual(Path(config.resolve_comfy_python()), app_venv_py)

            self.client.put("/api/config", headers=HEADERS, json={"comfy_python": str(explicit_py)})
            self.assertEqual(Path(config.resolve_comfy_python()), explicit_py)

    def test_config_validates_vram_profile_comfy_python_and_llm_files(self) -> None:
        # Invalid vram_profile
        r_bad_prof = self.client.put("/api/config", headers=HEADERS, json={"vram_profile": "2gb"})
        self.assertEqual(r_bad_prof.status_code, 400)
        r_4gb = self.client.put("/api/config", headers=HEADERS, json={"vram_profile": "4gb"})
        self.assertEqual(r_4gb.status_code, 200)
        self.assertEqual(r_4gb.json()["config"]["vram_profile"], "4gb")

        # UNC path in comfy_python rejected; empty string allowed
        r_unc_py = self.client.put("/api/config", headers=HEADERS, json={"comfy_python": r"\\server\share\python.exe"})
        self.assertEqual(r_unc_py.status_code, 400)
        r_empty_py = self.client.put("/api/config", headers=HEADERS, json={"comfy_python": "   "})
        self.assertEqual(r_empty_py.status_code, 200)
        self.assertEqual(r_empty_py.json()["config"]["comfy_python"], "")

        # sam_auto_unload defaults to True and toggles via PUT /api/config
        self.assertTrue(config.sam_auto_unload())
        with (
            mock.patch("fs.core.sam_wand.preload_async") as m_preload,
            mock.patch("fs.core.sam_wand.unload_if_unused") as m_unload,
        ):
            r_off = self.client.put("/api/config", headers=HEADERS, json={"sam_auto_unload": False})
            self.assertEqual(r_off.status_code, 200)
            self.assertIs(r_off.json()["config"]["sam_auto_unload"], False)
            self.assertFalse(config.sam_auto_unload())
            m_preload.assert_called_once()
            r_on = self.client.put("/api/config", headers=HEADERS, json={"sam_auto_unload": True})
            self.assertEqual(r_on.status_code, 200)
            self.assertIs(r_on.json()["config"]["sam_auto_unload"], True)
            self.assertTrue(config.sam_auto_unload())
            m_unload.assert_called_once()

        # '..' and UNC rejected for llm_model / llm_mmproj
        r_dot_llm = self.client.put("/api/config", headers=HEADERS, json={"llm_model": r"..\secret.gguf"})
        self.assertEqual(r_dot_llm.status_code, 400)
        r_unc_mm = self.client.put("/api/config", headers=HEADERS, json={"llm_mmproj": "//host/share/mm.gguf"})
        self.assertEqual(r_unc_mm.status_code, 400)

        # Valid values succeed
        r_ok = self.client.put(
            "/api/config",
            headers=HEADERS,
            json={
                "vram_profile": "12GB",
                "comfy_extra_args": "--highvram",
                "llm_model": "custom.gguf",
                "llm_mmproj": "custom-mm.gguf",
            },
        )
        self.assertEqual(r_ok.status_code, 200)
        cfg = r_ok.json()["config"]
        self.assertEqual(cfg["vram_profile"], "12gb")
        self.assertEqual(cfg["comfy_extra_args"], "--highvram")
        self.assertEqual(cfg["llm_model"], "custom.gguf")
        self.assertEqual(cfg["llm_mmproj"], "custom-mm.gguf")

    def test_preflight_offline_and_online_object_info(self) -> None:
        from fs.core import comfy

        cdir = self._tmp / "ComfyUI"
        ldir = self._tmp / "llm"
        cdir.mkdir()
        ldir.mkdir()
        py_exe = self._tmp / "py" / "python.exe"
        py_exe.parent.mkdir(parents=True, exist_ok=True)
        py_exe.write_text("", encoding="utf-8")

        self.client.put(
            "/api/config",
            headers=HEADERS,
            json={"comfy_dir": str(cdir), "comfy_python": str(py_exe), "llm_dir": str(ldir)},
        )

        # Offline missing everything
        with mock.patch.object(comfy, "check_comfy_online", return_value=False), mock.patch.object(
            comfy, "check_llm_online", return_value=False
        ):
            r0 = self.client.get("/api/system/preflight", headers=HEADERS)
            self.assertEqual(r0.status_code, 200)
            d0 = r0.json()
            self.assertFalse(d0["summary"]["ready"])
            self.assertGreater(d0["summary"]["missing_required"], 0)

        # Populate disk files (no UltraSharp, no LLM) -> offline ready with nodes skipped & warnings
        (cdir / "main.py").write_text("", encoding="utf-8")
        (cdir / "models" / "diffusion_models").mkdir(parents=True)
        (cdir / "models" / "text_encoders").mkdir(parents=True)
        (cdir / "models" / "vae").mkdir(parents=True)
        (cdir / "models" / "diffusion_models" / comfy.QWEN_UNET_UC_INT8).write_bytes(b"unet")
        (cdir / "models" / "text_encoders" / comfy.QWEN_CLIP).write_bytes(b"clip")
        (cdir / "models" / "vae" / comfy.QWEN_VAE).write_bytes(b"vae")

        with mock.patch.object(comfy, "check_comfy_online", return_value=False), mock.patch.object(
            comfy, "check_llm_online", return_value=False
        ):
            r1 = self.client.get("/api/system/preflight", headers=HEADERS)
            self.assertEqual(r1.status_code, 200)
            d1 = r1.json()
            self.assertTrue(d1["summary"]["ready"])
            by_id = {c["id"]: c for c in d1["checks"]}
            self.assertEqual(by_id["nodes_qwen21"]["status"], "skipped")
            self.assertEqual(by_id["model_ultrasharp"]["status"], "warn")
            self.assertEqual(by_id["llm_exe"]["status"], "warn")

        # Online via /object_info (e.g. extra_model_paths with subdirs + UltraSharp + Qwen nodes)
        fake_info = {
            "UNETLoader": {"UNETLoader": {"input": {"required": {"unet_name": [[f"qwen/{comfy.QWEN_UNET_UC_INT8}"]]}}}},
            "CLIPLoader": {"CLIPLoader": {"input": {"required": {"clip_name": [[f"sub/{comfy.QWEN_CLIP}"]]}}}},
            "VAELoader": {"VAELoader": {"input": {"required": {"vae_name": [[comfy.QWEN_VAE]]}}}},
            "UpscaleModelLoader": {"UpscaleModelLoader": {"input": {"required": {"model_name": [["4x-UltraSharp.pth"]]}}}},
            "TextEncodeQwenImage21": {"TextEncodeQwenImage21": {}},
            "QwenImage21Cache": {"QwenImage21Cache": {}},
        }
        with mock.patch.object(comfy, "check_comfy_online", return_value=True), mock.patch.object(
            comfy, "check_llm_online", return_value=False
        ), mock.patch.object(comfy, "get_object_info", side_effect=lambda name, **_kw: fake_info.get(name)):
            r2 = self.client.get("/api/system/preflight", headers=HEADERS)
            self.assertEqual(r2.status_code, 200)
            d2 = r2.json()
            self.assertTrue(d2["summary"]["ready"])
            self.assertEqual(d2["summary"]["missing_required"], 0)
            by_id2 = {c["id"]: c for c in d2["checks"]}
            self.assertEqual(by_id2["nodes_qwen21"]["status"], "ok")
            self.assertEqual(by_id2["model_ultrasharp"]["status"], "ok")

    def test_preflight_flags_comfy_python_without_torch(self) -> None:
        from fs.api import routes_system
        from fs.core import comfy

        cdir = self._tmp / "ComfyUI_notorch"
        (cdir / "models" / "diffusion_models").mkdir(parents=True)
        (cdir / "models" / "text_encoders").mkdir(parents=True)
        (cdir / "models" / "vae").mkdir(parents=True)
        (cdir / "main.py").write_text("", encoding="utf-8")
        (cdir / "models" / "diffusion_models" / comfy.QWEN_UNET_UC_INT8).write_bytes(b"unet")
        (cdir / "models" / "text_encoders" / comfy.QWEN_CLIP).write_bytes(b"clip")
        (cdir / "models" / "vae" / comfy.QWEN_VAE).write_bytes(b"vae")

        py_exe = self._tmp / "ui_py" / "python.exe"
        py_exe.parent.mkdir(parents=True, exist_ok=True)
        py_exe.write_text("", encoding="utf-8")
        self.client.put(
            "/api/config",
            headers=HEADERS,
            json={"comfy_dir": str(cdir), "comfy_python": str(py_exe), "llm_dir": str(self._tmp / "no_llm")},
        )

        fake_info = {
            "UNETLoader": {"UNETLoader": {"input": {"required": {"unet_name": [[comfy.QWEN_UNET_UC_INT8]]}}}},
            "CLIPLoader": {"CLIPLoader": {"input": {"required": {"clip_name": [[comfy.QWEN_CLIP]]}}}},
            "VAELoader": {"VAELoader": {"input": {"required": {"vae_name": [[comfy.QWEN_VAE]]}}}},
            "TextEncodeQwenImage21": {"TextEncodeQwenImage21": {}},
            "QwenImage21Cache": {"QwenImage21Cache": {}},
        }

        with mock.patch.object(routes_system, "_python_has_torch", return_value=False), mock.patch.object(
            comfy, "check_llm_online", return_value=False
        ):
            with mock.patch.object(comfy, "check_comfy_online", return_value=False):
                r_off = self.client.get("/api/system/preflight", headers=HEADERS)
                self.assertEqual(r_off.status_code, 200)
                d_off = r_off.json()
                by_off = {c["id"]: c for c in d_off["checks"]}
                self.assertEqual(by_off["comfy_python"]["status"], "missing")
                self.assertIn("PyTorch", by_off["comfy_python"]["detail"])
                self.assertFalse(d_off["summary"]["ready"])

            with mock.patch.object(comfy, "check_comfy_online", return_value=True), mock.patch.object(
                comfy, "get_object_info", side_effect=lambda name, **_kw: fake_info.get(name)
            ):
                r_on = self.client.get("/api/system/preflight", headers=HEADERS)
                self.assertEqual(r_on.status_code, 200)
                d_on = r_on.json()
                by_on = {c["id"]: c for c in d_on["checks"]}
                self.assertEqual(by_on["comfy_python"]["status"], "warn")
                self.assertIn("PyTorch", by_on["comfy_python"]["detail"])
                self.assertTrue(d_on["summary"]["ready"])
                self.assertGreaterEqual(d_on["summary"]["warnings"], 1)

    def test_open_folder_logs_and_diagnostics_report(self) -> None:
        from fs import APP_VERSION
        from fs.core import comfy

        fake_root = self._tmp / "root_diag"
        logs_dir = fake_root / "logs"
        logs_dir.mkdir(parents=True)
        (logs_dir / "ui_log.txt").write_text(
            'line1\nsample-ui-log-entry at C:\\Users\\SecretUserName\\app\n{"prompt": "private secret prompt"}\n',
            encoding="utf-8",
        )

        fake_cfg = {**config.DEFAULT_APP_CONFIG, "comfy_dir": r"C:\Users\SecretUserName\ComfyUI"}
        with mock.patch.object(config, "ROOT_DIR", fake_root), mock.patch.object(
            config, "get_app_config", return_value=fake_cfg
        ), mock.patch.object(
            config, "comfy_dir", return_value=r"C:\Users\SecretUserName\ComfyUI"
        ), mock.patch(
            "os.startfile", create=True
        ) as m_startfile, mock.patch.object(comfy, "check_comfy_online", return_value=False), mock.patch.object(
            comfy, "check_llm_online", return_value=False
        ):
            r_open = self.client.post("/api/system/open-folder", headers=HEADERS, json={"target": "logs"})
            self.assertEqual(r_open.status_code, 200)
            self.assertEqual(Path(r_open.json()["path"]), logs_dir)
            m_startfile.assert_called_once_with(str(logs_dir))

            r_diag = self.client.get("/api/system/diagnostics", headers=HEADERS)
            self.assertEqual(r_diag.status_code, 200)
            txt = r_diag.json()["text"]
            self.assertIn("NoFrame Studio Diagnostics", txt)
            self.assertIn(f"Version: {APP_VERSION}", txt)
            self.assertIn("=== Config ===", txt)
            self.assertIn("=== Preflight", txt)
            self.assertIn("sample-ui-log-entry", txt)
            self.assertNotIn("SecretUserName", txt)
            self.assertIn(r"C:\Users\<USER>\app", txt)
            self.assertIn(r"C:\\Users\\<USER>\\ComfyUI", txt)
            self.assertNotIn("private secret prompt", txt)
            self.assertIn("<REDACTED>", txt)

    def test_format_comfy_error_mappings(self) -> None:
        from fs.core import pipeline

        self.assertIn("out of VRAM", pipeline.format_comfy_error("CUDA out of memory while allocating 512 MiB"))
        self.assertIn("low system RAM", pipeline.format_comfy_error("hostbuf_file_reader_read failed"))
        acc_msg = pipeline.format_comfy_error("torch.AcceleratorError: CUDA error: out of memory\ncudaErrorMemoryAllocation")
        self.assertIn("out of VRAM", acc_msg)
        self.assertIn("Restart", acc_msg)
        self.assertIn(
            "Missing required ComfyUI node",
            pipeline.format_comfy_error("Cannot execute because a node is missing: TextEncodeQwenImage21"),
        )
        self.assertIn("4x-UltraSharp.pth", pipeline.format_comfy_error("4x-UltraSharp.pth not in list"))
        self.assertIn(
            "qwen3vl_8b_w4a8.safetensors",
            pipeline.format_comfy_error("Value not in list: clip_name: 'qwen3vl_8b_w4a8.safetensors'"),
        )
        self.assertIn("offline or unreachable", pipeline.format_comfy_error("[WinError 10061] Connection refused"))
        self.assertEqual(pipeline.format_comfy_error("unexpected boom"), "ComfyUI execution error: unexpected boom")

    def test_browse_dir_resolves_relative_and_invokes_folder_dialog(self) -> None:
        from fs.api import routes_system

        fake_root = self._tmp / "studio_root"
        fake_root.mkdir()
        comfy_dir = self._tmp / "ComfyUI"
        comfy_dir.mkdir()

        with mock.patch.object(config, "ROOT_DIR", fake_root), mock.patch.object(
            routes_system.subprocess, "check_output", return_value=str(comfy_dir)
        ) as m_sub:
            r1 = self.client.post(
                "/api/system/browse-dir",
                headers=HEADERS,
                json={"initial_dir": r"..\ComfyUI\nonexistent_sub"},
            )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(Path(r1.json()["path"]), comfy_dir)
        cmd = m_sub.call_args.args[0]
        self.assertEqual(cmd[-3:-1], ["-m", "fs.core.folder_dialog"])
        self.assertEqual(Path(cmd[-1]), comfy_dir)
        self.assertEqual(Path(m_sub.call_args.kwargs["cwd"]), fake_root)

    def test_pages_css_has_no_undefined_fs_line_1(self) -> None:
        css_path = Path(__file__).resolve().parent.parent / "frontend" / "css" / "pages.css"
        self.assertNotIn("--fs-line-1", css_path.read_text(encoding="utf-8"))

    def test_enhancer_refusal_is_blocked_and_never_returned(self) -> None:
        refusal = (
            "I cannot generate that image. I\u2019m designed to respect boundaries "
            "and avoid creating explicit or inappropriate content. If you have another "
            "request, I\u2019d be happy to help."
        )
        self.assertTrue(enhancer.is_llm_refusal(refusal))
        self.assertFalse(
            enhancer.is_llm_refusal(
                "Replace her denim jacket with a fitted sleeveless linen top in warm sunlight."
            )
        )

        with mock.patch("fs.core.enhancer.ensure_sidecar"), mock.patch(
            "fs.core.comfy.api",
            return_value={"choices": [{"message": {"content": refusal}}]},
        ):
            with self.assertRaises(RuntimeError) as cm:
                enhancer.enhance_prompt("make her wear something else")
        self.assertIn("refused", str(cm.exception).lower())
        self.assertLess(len(str(cm.exception)), 90)

    def test_enhance_prompt_cancel_event_and_499_endpoint(self) -> None:
        import threading

        ev = threading.Event()
        ev.set()
        with mock.patch("fs.core.enhancer.ensure_sidecar") as m_sc:
            with self.assertRaises(enhancer.EnhanceCancelledError):
                enhancer.enhance_prompt("add warm lighting", cancel_event=ev)
            m_sc.assert_not_called()

        with mock.patch(
            "fs.core.pipeline.enhance_edit_prompt",
            side_effect=enhancer.EnhanceCancelledError("Prompt enhance cancelled"),
        ):
            r_cancel = self.client.post(
                "/api/enhance",
                data={"params": json.dumps({"prompt": "add warm sunlight"})},
                headers=HEADERS,
            )
            self.assertEqual(r_cancel.status_code, 499)
            self.assertTrue(r_cancel.json().get("cancelled"))

    def test_ensure_sidecar_offline_raises_without_spawning(self) -> None:
        with mock.patch("fs.core.comfy.check_llm_online", return_value=False), mock.patch(
            "subprocess.Popen"
        ) as m_popen:
            with self.assertRaises(enhancer.SidecarOfflineError):
                enhancer.ensure_sidecar()
            m_popen.assert_not_called()

    def test_llm_endpoints_return_503_when_sidecar_offline(self) -> None:
        with mock.patch(
            "fs.core.enhancer.ensure_sidecar",
            side_effect=enhancer.SidecarOfflineError("LLM sidecar is offline"),
        ):
            r_enh = self.client.post(
                "/api/enhance",
                data={"params": json.dumps({"prompt": "add warm sunlight"})},
                headers=HEADERS,
            )
            self.assertEqual(r_enh.status_code, 503)
            self.assertEqual(r_enh.json().get("code"), "llm_offline")

            r_pill = self.client.post(
                "/api/pills/autocomplete",
                json={"label": "Warm Sun"},
                headers=HEADERS,
            )
            self.assertEqual(r_pill.status_code, 503)
            self.assertEqual(r_pill.json().get("code"), "llm_offline")

            r_slider = self.client.post(
                "/api/sliders/autocomplete",
                json={"label": "Lighting"},
                headers=HEADERS,
            )
            self.assertEqual(r_slider.status_code, 503)
            self.assertEqual(r_slider.json().get("code"), "llm_offline")

    def test_history_detail_includes_source_gen_seq(self) -> None:
        out1 = self._tmp / "out1.png"
        out2 = self._tmp / "out2.png"
        out1.write_bytes(_img_bytes("PNG"))
        out2.write_bytes(_img_bytes("PNG"))

        rec1 = history.log_generation("qwen", "p1", {"model": "uc_int8"}, out_path=str(out1))
        rec2 = history.log_generation(
            "qwen",
            "p2",
            {"model": "uc_int8"},
            out_path=str(out2),
            source_gen_id=rec1["id"],
        )

        d1 = history.get_record_detail(rec1["id"])
        d2 = history.get_record_detail(rec2["id"])
        self.assertIsNotNone(d1)
        self.assertIsNotNone(d2)
        self.assertIsNone(d1["source_gen_seq"])
        self.assertEqual(d2["source_gen_seq"], 1)

        history.delete_records([rec1["id"]])
        d2_after = history.get_record_detail(rec2["id"])
        self.assertIsNotNone(d2_after)
        self.assertIsNone(d2_after["source_gen_seq"])

    def test_p0_config_validation_security_headers_and_combined_retention(self) -> None:
        # 1. Root-relative output_dir rejected with 400
        r_root = self.client.put("/api/config", headers=HEADERS, json={"output_dir": "/my_history"})
        self.assertEqual(r_root.status_code, 400)

        # 2. Non-python comfy_python rejected with 400
        r_cmd = self.client.put("/api/config", headers=HEADERS, json={"comfy_python": r"C:\Windows\System32\cmd.exe"})
        self.assertEqual(r_cmd.status_code, 400)

        # 3. URL path/query/userinfo/link-local rejected with 400; extra_args --port/--listen rejected
        for bad_url in (
            "http://127.0.0.1:8188/extra?x=1",
            "http://user:pass@127.0.0.1:8188",
            "http://169.254.169.254:80",
        ):
            r_u = self.client.put("/api/config", headers=HEADERS, json={"comfy_url": bad_url})
            self.assertEqual(r_u.status_code, 400, bad_url)

        for bad_args in ("--port 9999", "--listen 0.0.0.0", "--enable-cors-header=*"):
            r_a = self.client.put("/api/config", headers=HEADERS, json={"comfy_extra_args": bad_args})
            self.assertEqual(r_a.status_code, 400, bad_args)

        # 4. Security headers and /api/health identity contract
        r_health = self.client.get("/api/health", headers=HEADERS)
        self.assertEqual(r_health.status_code, 200)
        health_body = r_health.json()
        self.assertEqual(health_body.get("status"), "ok")
        self.assertEqual(health_body.get("app"), "noframe_studio")
        self.assertTrue(str(health_body.get("build_id") or "").strip())
        self.assertEqual(r_health.headers.get("access-control-allow-origin"), "*")
        self.assertEqual(r_health.headers.get("x-frame-options"), "DENY")
        self.assertEqual(r_health.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(r_health.headers.get("content-security-policy"), "frame-ancestors 'none'")

        # 5. Combined output_dir + history_limit checks confirmation against target directory
        new_hist = self._tmp / "new_hist_target"
        new_hist.mkdir(parents=True, exist_ok=True)
        (new_hist / "history.jsonl").write_text(
            "".join(json.dumps({"id": f"g_{i}", "bookmarked": False, "out": ""}) + "\n" for i in range(4)),
            encoding="utf-8",
        )
        r_comb = self.client.put(
            "/api/config",
            headers=HEADERS,
            json={"output_dir": str(new_hist), "history_limit": 2},
        )
        self.assertEqual(r_comb.status_code, 200)
        body = r_comb.json()
        self.assertTrue(body.get("requires_confirm"))
        self.assertEqual(body.get("current_count"), 4)
        self.assertEqual(body.get("will_delete_count"), 2)

    def test_comfy_grab_image_does_not_leak_temp_file_on_network_error(self) -> None:
        from fs.core import comfy
        import tempfile

        fake_entry = {"outputs": {"23": {"images": [{"filename": "out.png", "subfolder": "", "type": "output"}]}}}
        with (
            mock.patch.object(comfy.urllib.request, "urlopen", side_effect=OSError("connection refused")),
            mock.patch.object(tempfile, "mkstemp") as m_mkstemp,
        ):
            with self.assertRaises(OSError):
                comfy.grab_image(fake_entry, "23")
            m_mkstemp.assert_not_called()

    def test_p2_enhancer_think_json_and_addon_boundaries(self) -> None:
        # Unclosed <think> truncated at max_tokens is still stripped
        self.assertEqual(
            enhancer._strip_think("clean output text\n<think>unclosed reasoning chain"),
            "clean output text",
        )
        # Prose-prefixed JSON object with "prompt" is extracted cleanly
        parsed = enhancer._parse_enhancer_json('Sure, here is the result:\n{"prompt": "soft rim lighting"}')
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[0], "soft rim lighting")
        # Boundary regex: "withdrawn" must NOT suppress "raw", and trailing '.' must not duplicate
        self.assertIn("raw", enhancer.apply_pills("withdrawn expression", ["raw"]))
        once = enhancer.apply_pills("portrait", ["35mm film grain."])
        twice = enhancer.apply_pills(once, ["35mm film grain."])
        self.assertEqual(once, twice)

    def test_p2_wand_segment_limit_and_model_delete_in_use_409(self) -> None:
        from fs.core import models_manager, sam_wand

        pts = [{"x": float(i), "y": 10.0, "label": 1} for i in range(257)]
        with mock.patch.object(sam_wand, "is_sam_available", return_value=True):
            r_seg = self.client.post(
                "/api/wand/segment",
                headers=HEADERS,
                json={"image_key": "k1", "points": pts},
            )
        self.assertEqual(r_seg.status_code, 400)
        self.assertEqual(r_seg.json().get("error"), "too_many_points")

        with mock.patch.object(models_manager, "delete_local_model", side_effect=PermissionError("in use")):
            r_del = self.client.post(
                "/api/models/delete",
                headers=HEADERS,
                json={"slot": "unet", "name": "model.safetensors"},
            )
        self.assertEqual(r_del.status_code, 409)
        self.assertEqual(r_del.json().get("error"), "file_in_use")

    def test_p2_app_config_example_schema_parity(self) -> None:
        example_path = Path(__file__).resolve().parents[1] / "app_config.example.json"
        data = json.loads(example_path.read_text(encoding="utf-8"))
        self.assertEqual(set(data.keys()), set(config.DEFAULT_APP_CONFIG.keys()))

    def test_reset_session_ui_settings_clears_session_fields_and_preserves_prefs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ui_file = Path(tmp) / "ui_settings_v2.json"
            with mock.patch.object(config, "UI_SETTINGS_V2_PATH", ui_file):
                res_missing = config.reset_session_ui_settings()
                self.assertFalse(ui_file.exists())
                self.assertEqual(res_missing["seed"], -1)

                config.save_ui_settings(
                    {
                        "model": "custom.safetensors",
                        "steps": 16,
                        "denoise": 0.85,
                        "upscale": True,
                        "lora": "my_lora.safetensors",
                        "seed": 987654,
                        "pills": ["p1"],
                        "sliders": {"s1": 2.0},
                    }
                )
                res = config.reset_session_ui_settings()
                reloaded = config.load_ui_settings()
                self.assertEqual(res["seed"], -1)
                self.assertEqual(res["pills"], [])
                self.assertEqual(res["sliders"], {})
                self.assertEqual(reloaded["seed"], -1)
                self.assertEqual(reloaded["pills"], [])
                self.assertEqual(reloaded["sliders"], {})
                self.assertEqual(reloaded["model"], "custom.safetensors")
                self.assertEqual(reloaded["steps"], 16)
                self.assertEqual(reloaded["denoise"], 0.85)
                self.assertTrue(reloaded["upscale"])
                self.assertEqual(reloaded["lora"], "my_lora.safetensors")

    def test_launchers_guide_and_docs_beta_checks(self) -> None:
        import subprocess

        root = Path(__file__).resolve().parents[1]
        for rel in ("start_studio.bat", "noframe_studio.vbs", "frontend/index.html", "CHANGELOG.md", "README.md"):
            raw = (root / rel).read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {rel}")
            raw.decode("utf-8")

        bat_text = (root / "start_studio.bat").read_text(encoding="utf-8")
        vbs_text = (root / "noframe_studio.vbs").read_text(encoding="utf-8")
        for text, name in ((bat_text, "start_studio.bat"), (vbs_text, "noframe_studio.vbs")):
            for token in (".setup_ok", "pystray", "fastapi", "uvicorn", "PIL"):
                self.assertIn(token, text, f"Missing {token} check in {name}")

        # Run start_studio.bat in an isolated temp dir with dummy pythonw.exe & missing deps
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            bat_copy = tmp_dir / "start_studio.bat"
            bat_copy.write_text(bat_text, encoding="utf-8")
            pyw = tmp_dir / ".venv" / "Scripts" / "pythonw.exe"
            pyw.parent.mkdir(parents=True, exist_ok=True)
            pyw.write_text("", encoding="utf-8")

            proc = subprocess.run(
                ["cmd", "/c", str(bat_copy)],
                input="\r\n",
                text=True,
                capture_output=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 1)
            combined = proc.stdout + "\n" + proc.stderr
            self.assertIn("setup.bat", combined)

        index_html = (root / "frontend" / "index.html").read_text(encoding="utf-8")
        self.assertIn("Queue Pill</span> at bottom-right", index_html)
        self.assertNotIn("Queue Pill</span> at bottom-left", index_html)
        self.assertIn('id="set-dl-speed-input"', index_html)
        self.assertIn('id="fs-onboarding-cta"', index_html)
        self.assertIn('id="set-quick-setup-card"', index_html)
        self.assertNotIn("--fs-line-1", index_html)
        self.assertNotIn("--fs-surf-1", index_html)

        pages_css = (root / "frontend" / "css" / "pages.css").read_text(encoding="utf-8")
        self.assertIn(".fs-qs-card", pages_css)
        self.assertNotIn("--fs-line-1", pages_css)
        self.assertNotIn("--fs-surf-1", pages_css)

        for doc_name in ("CHANGELOG.md", "README.md"):
            doc_text = (root / doc_name).read_text(encoding="utf-8")
            self.assertNotIn("Models & Setup", doc_text)

    def test_installer_iss_config_schema_and_cleanup(self) -> None:
        import re

        iss_path = Path(__file__).resolve().parents[1] / "installer" / "NoFrameStudio.iss"
        raw = iss_path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BOM found in NoFrameStudio.iss")
        iss_text = raw.decode("utf-8")

        self.assertIn('Type: dirifempty; Name: "{autoprograms}\\{#MyAppName}"', iss_text)
        self.assertIn("function ShouldSkipPage(", iss_text)
        self.assertIn("function UpdateReadyMemo(", iss_text)
        self.assertIn("function GetCustomSetupExitCode", iss_text)
        norm_iss = iss_text.replace("\r\n", "\n")
        self.assertIn('[Dirs]\nName: "{app}\\logs"', norm_iss)
        self.assertNotIn('if not exist ""{app}\\logs""', norm_iss)

        setup_bat = (Path(__file__).resolve().parents[1] / "setup.bat").read_text(encoding="utf-8")
        self.assertIn("for /f \"delims=\" %%H in ('.venv\\Scripts\\python.exe -c", setup_bat)

        m = re.search(r"procedure WriteAppConfig;.*?SaveStringToFile", iss_text, flags=re.S)
        self.assertIsNotNone(m, "WriteAppConfig block not found")
        block = m.group(0)
        keys = re.findall(r'"([a-z0-9_]+)":', block)
        self.assertEqual(len(keys), len(config.DEFAULT_APP_CONFIG))
        self.assertEqual(set(keys), set(config.DEFAULT_APP_CONFIG.keys()))

    def test_system_status_and_service_start_llm_readiness_guard(self) -> None:
        from fs.core import comfy

        ldir = self._tmp / "llm_sidecar"
        self.client.put(
            "/api/config",
            headers=HEADERS,
            json={
                "llm_dir": str(ldir),
                "llm_model": "model.gguf",
                "llm_mmproj": "mmproj.gguf",
            },
        )
        with (
            mock.patch.object(comfy, "check_comfy_online", return_value=False),
            mock.patch.object(comfy, "check_llm_online", return_value=False),
        ):
            # 1. Missing llama-server.exe
            r1 = self.client.get("/api/system/status", headers=HEADERS)
            self.assertEqual(r1.status_code, 200)
            self.assertFalse(r1.json()["llm_ready"])
            self.assertEqual(r1.json()["llm_missing"], "missing_engine")
            s1 = self.client.post("/api/system/service/llm/start", headers=HEADERS)
            self.assertEqual(s1.status_code, 409)
            self.assertEqual(s1.json()["error"], "missing_engine")

            # 2. Engine exists, model/mmproj missing
            ldir.mkdir(parents=True, exist_ok=True)
            (ldir / "llama-server.exe").write_text("", encoding="utf-8")
            r2 = self.client.get("/api/system/status", headers=HEADERS)
            self.assertEqual(r2.status_code, 200)
            self.assertFalse(r2.json()["llm_ready"])
            self.assertEqual(r2.json()["llm_missing"], "missing_model")
            s2 = self.client.post("/api/system/service/llm/start", headers=HEADERS)
            self.assertEqual(s2.status_code, 409)
            self.assertEqual(s2.json()["error"], "missing_model")

            # 3. Engine + model + mmproj all present
            (ldir / "models").mkdir(parents=True, exist_ok=True)
            (ldir / "models" / "model.gguf").write_text("gguf", encoding="utf-8")
            (ldir / "models" / "mmproj.gguf").write_text("mm", encoding="utf-8")
            r3 = self.client.get("/api/system/status", headers=HEADERS)
            self.assertEqual(r3.status_code, 200)
            self.assertTrue(r3.json()["llm_ready"])
            self.assertEqual(r3.json()["llm_missing"], "")

    def test_comfy_readiness_service_start_and_busy_path_guards(self) -> None:
        from fs.core import comfy, models_manager

        cdir = self._tmp / "comfy_guard"
        (cdir / "models" / "diffusion_models").mkdir(parents=True, exist_ok=True)
        (cdir / "models" / "text_encoders").mkdir(parents=True, exist_ok=True)
        (cdir / "models" / "vae").mkdir(parents=True, exist_ok=True)
        self.client.put(
            "/api/config",
            headers=HEADERS,
            json={
                "comfy_dir": str(cdir),
                "comfy_python": str(cdir / ".venv" / "Scripts" / "python.exe"),
                "comfy_unet": "u.safetensors",
                "comfy_clip": "c.safetensors",
                "comfy_vae": "v.safetensors",
            },
        )

        with (
            mock.patch.object(comfy, "check_comfy_online", return_value=False),
            mock.patch.object(comfy, "check_llm_online", return_value=False),
        ):
            r_miss_eng = self.client.get("/api/system/status", headers=HEADERS)
            self.assertEqual(r_miss_eng.status_code, 200)
            self.assertFalse(r_miss_eng.json()["comfy_ready"])
            self.assertEqual(r_miss_eng.json()["comfy_missing"], "missing_engine")

            s_eng = self.client.post("/api/system/service/comfy/start", headers=HEADERS)
            self.assertEqual(s_eng.status_code, 409)
            self.assertEqual(s_eng.json()["error"], "missing_engine")

            (cdir / "main.py").write_text("# stub", encoding="utf-8")
            (cdir / ".venv" / "Scripts").mkdir(parents=True, exist_ok=True)
            (cdir / ".venv" / "Scripts" / "python.exe").write_text("", encoding="utf-8")
            r_miss_mod = self.client.get("/api/system/status", headers=HEADERS)
            self.assertFalse(r_miss_mod.json()["comfy_ready"])
            self.assertEqual(r_miss_mod.json()["comfy_missing"], "missing_models")

            s_mod = self.client.post("/api/system/service/comfy/start", headers=HEADERS)
            self.assertEqual(s_mod.status_code, 409)
            self.assertEqual(s_mod.json()["error"], "missing_models")

            (cdir / "models" / "diffusion_models" / "u.safetensors").write_text("u", encoding="utf-8")
            (cdir / "models" / "text_encoders" / "c.safetensors").write_text("c", encoding="utf-8")
            (cdir / "models" / "vae" / "v.safetensors").write_text("v", encoding="utf-8")
            r_ok = self.client.get("/api/system/status", headers=HEADERS)
            self.assertTrue(r_ok.json()["comfy_ready"])
            self.assertEqual(r_ok.json()["comfy_missing"], "")

        # Changing comfy_dir / llm_dir while group is busy returns HTTP 409
        other_cdir = self._tmp / "comfy_other"
        other_ldir = self._tmp / "llm_other"
        with mock.patch.object(models_manager, "is_group_busy", side_effect=lambda g: g == "comfy"):
            r_c_busy = self.client.put("/api/config", headers=HEADERS, json={"comfy_dir": str(other_cdir)})
            self.assertEqual(r_c_busy.status_code, 409)
            self.assertEqual(r_c_busy.json()["error"], "install_or_download_active")
        with mock.patch.object(models_manager, "is_group_busy", side_effect=lambda g: g == "llm"):
            r_l_busy = self.client.put("/api/config", headers=HEADERS, json={"llm_dir": str(other_ldir)})
            self.assertEqual(r_l_busy.status_code, 409)
            self.assertEqual(r_l_busy.json()["error"], "install_or_download_active")

    def test_config_missing_comfy_models_variants(self) -> None:
        cdir = self._tmp / "comfy_models_var"
        (cdir / "models" / "diffusion_models" / "sub").mkdir(parents=True, exist_ok=True)
        (cdir / "models" / "text_encoders").mkdir(parents=True, exist_ok=True)
        (cdir / "models" / "vae").mkdir(parents=True, exist_ok=True)
        abs_clip = self._tmp / "abs_clip.safetensors"

        r_cfg = self.client.put(
            "/api/config",
            headers=HEADERS,
            json={
                "comfy_dir": str(cdir),
                "comfy_unet": "u.safetensors",
                "comfy_clip": "c.safetensors",
                "comfy_vae": "v.safetensors",
            },
        )
        self.assertEqual(r_cfg.status_code, 200)
        # All 3 missing
        self.assertEqual(config.missing_comfy_models(str(cdir)), ["unet", "clip", "vae"])

        # Absolute path override (missing -> present)
        with mock.patch.object(config, "comfy_clip", return_value=str(abs_clip)):
            self.assertEqual(config.missing_comfy_models(str(cdir)), ["unet", "clip", "vae"])
            abs_clip.write_text("clip", encoding="utf-8")
            self.assertEqual(config.missing_comfy_models(str(cdir)), ["unet", "vae"])

        # Nested subfolder file requires matching relative path (ComfyUI rejects bare/wrong-folder names)
        (cdir / "models" / "diffusion_models" / "sub" / "u.safetensors").write_text("u", encoding="utf-8")
        (cdir / "models" / "text_encoders" / "c.safetensors").write_text("c", encoding="utf-8")
        (cdir / "models" / "vae" / "v.safetensors").write_text("v", encoding="utf-8")
        self.assertEqual(config.missing_comfy_models(str(cdir)), ["unet"])

        # Wrong subfolder-prefixed config value is reported missing
        r_wrong = self.client.put("/api/config", headers=HEADERS, json={"comfy_unet": "other/u.safetensors"})
        self.assertEqual(r_wrong.status_code, 200)
        self.assertEqual(config.missing_comfy_models(str(cdir)), ["unet"])

        # Exact relative subfolder path matches
        r_sub = self.client.put("/api/config", headers=HEADERS, json={"comfy_unet": "sub/u.safetensors"})
        self.assertEqual(r_sub.status_code, 200)
        self.assertEqual(config.missing_comfy_models(str(cdir)), [])

        # Empty name counts as missing
        with mock.patch.object(config, "comfy_vae", return_value=""):
            self.assertEqual(config.missing_comfy_models(str(cdir)), ["vae"])

    def test_comfy_readiness_sse_cache_ttl_vs_uncached(self) -> None:
        from fs.api import routes_system
        from fs.core import comfy

        cdir = self._tmp / "comfy_cache"
        (cdir / "models" / "diffusion_models").mkdir(parents=True, exist_ok=True)
        (cdir / "models" / "text_encoders").mkdir(parents=True, exist_ok=True)
        (cdir / "models" / "vae").mkdir(parents=True, exist_ok=True)
        (cdir / "main.py").write_text("# stub", encoding="utf-8")
        (cdir / ".venv" / "Scripts").mkdir(parents=True, exist_ok=True)
        (cdir / ".venv" / "Scripts" / "python.exe").write_text("", encoding="utf-8")

        self.client.put(
            "/api/config",
            headers=HEADERS,
            json={
                "comfy_dir": str(cdir),
                "comfy_python": str(cdir / ".venv" / "Scripts" / "python.exe"),
                "comfy_unet": "u.safetensors",
                "comfy_clip": "c.safetensors",
                "comfy_vae": "v.safetensors",
            },
        )
        routes_system._comfy_ready_cache = None
        self.addCleanup(setattr, routes_system, "_comfy_ready_cache", None)

        with mock.patch.object(comfy, "check_comfy_online", return_value=False):
            # Populate cache with missing_models
            self.assertEqual(routes_system._comfy_readiness(False, use_cache=True), (False, "missing_models"))

            # Create files on disk while within TTL
            (cdir / "models" / "diffusion_models" / "u.safetensors").write_text("u", encoding="utf-8")
            (cdir / "models" / "text_encoders" / "c.safetensors").write_text("c", encoding="utf-8")
            (cdir / "models" / "vae" / "v.safetensors").write_text("v", encoding="utf-8")

            # Cached SSE call still sees stale value within TTL
            self.assertEqual(routes_system._comfy_readiness(False, use_cache=True), (False, "missing_models"))
            # Uncached check sees live state immediately and refreshes cache
            self.assertEqual(routes_system._comfy_readiness(False, use_cache=False), (True, ""))
            self.assertEqual(routes_system._comfy_readiness(False, use_cache=True), (True, ""))

    def test_comfy_readiness_requires_live_nodes_and_exact_active_model_paths(self) -> None:
        from fs.core import comfy

        self.client.put(
            "/api/config",
            headers=HEADERS,
            json={"comfy_unet": "u.safetensors", "comfy_clip": "encoders/c.safetensors", "comfy_vae": "v.safetensors"},
        )
        node_info = {"TextEncodeQwenImage21": {}}
        choices = {
            "UNETLoader": ("unet_name", ["other/u.safetensors"]),
            "CLIPLoader": ("clip_name", ["encoders\\c.safetensors"]),
            "VAELoader": ("vae_name", ["v.safetensors"]),
        }
        for node, (input_key, filenames) in choices.items():
            node_info[node] = {"input": {"required": {input_key: [filenames]}}}

        def object_info(url, **_kwargs):
            node = url.rsplit("/", 1)[-1]
            return {node: node_info[node]} if node in node_info else {}

        with (
            mock.patch.object(comfy, "check_comfy_online", return_value=True),
            mock.patch.object(comfy, "check_llm_online", return_value=False),
            mock.patch.object(comfy, "get_gpu_vram_stats", return_value=dict.fromkeys(
                ("gpu_name", "vram_used_gb", "vram_total_gb", "vram_pct"),
            )),
            mock.patch.object(comfy, "api", side_effect=object_info) as api,
        ):
            for reason in ("missing_nodes", "missing_models", "", "readiness_unavailable"):
                if reason == "missing_models":
                    node_info["QwenImage21Cache"] = {}
                elif not reason:
                    choices["UNETLoader"][1].append("u.safetensors")
                elif reason == "readiness_unavailable":
                    api.side_effect = TimeoutError("ComfyUI metadata timed out")
                with self.subTest(reason=reason):
                    response = self.client.get("/api/system/status", headers=HEADERS)
                    self.assertEqual(response.status_code, 200)
                    status = response.json()
                    self.assertTrue(status["comfy_online"])
                    self.assertEqual(status["comfy_ready"], not reason)
                    self.assertEqual(status["comfy_missing"], reason)

    def test_tray_comfy_models_ready_fail_closed_on_exception(self) -> None:
        import fs_tray

        self.addCleanup(setattr, fs_tray, "_last_comfy_models_note", None)
        with (
            mock.patch.object(fs_tray, "_maybe_reload_cfg"),
            mock.patch.object(fs_tray._cfg, "missing_comfy_models", side_effect=OSError("boom")),
        ):
            self.assertFalse(fs_tray._comfy_models_ready(str(self._tmp)))

        with (
            mock.patch.object(fs_tray, "_maybe_reload_cfg"),
            mock.patch.object(fs_tray._cfg, "missing_comfy_models", return_value=[]),
        ):
            self.assertTrue(fs_tray._comfy_models_ready(str(self._tmp)))

    def test_gpu_vram_stats_nvidia_smi_cache_and_transfer_skip(self) -> None:
        from fs.core import comfy

        comfy._nvidia_smi_cache = None
        self.addCleanup(setattr, comfy, "_nvidia_smi_cache", None)
        sample = {"gpu_name": "Test GPU", "vram_used_gb": 0.5, "vram_total_gb": 4.0, "vram_pct": 12}

        with mock.patch.object(comfy, "_vram_from_nvidia_smi", return_value=sample) as m_smi:
            r1 = comfy.get_gpu_vram_stats(comfy_online=False, allow_nvidia_smi_cache=True)
            self.assertEqual(r1["gpu_name"], "Test GPU")
            self.assertEqual(m_smi.call_count, 1)

            # Within TTL: uses cached reading without spawning nvidia-smi again
            r2 = comfy.get_gpu_vram_stats(comfy_online=False, allow_nvidia_smi_cache=True)
            self.assertEqual(r2["gpu_name"], "Test GPU")
            self.assertEqual(m_smi.call_count, 1)

            # Even after TTL expires, skip_nvidia_smi_when_cached=True returns cached value
            with comfy._nvidia_smi_lock:
                comfy._nvidia_smi_cache = (0.0, dict(sample))
            r3 = comfy.get_gpu_vram_stats(
                comfy_online=False,
                allow_nvidia_smi_cache=True,
                skip_nvidia_smi_when_cached=True,
            )
            self.assertEqual(r3["gpu_name"], "Test GPU")
            self.assertEqual(m_smi.call_count, 1)

            # Uncached call refreshes when TTL expired and skip flag is False
            r4 = comfy.get_gpu_vram_stats(comfy_online=False, allow_nvidia_smi_cache=True)
            self.assertEqual(r4["gpu_name"], "Test GPU")
            self.assertEqual(m_smi.call_count, 2)

    def test_dec20_audit_regressions(self) -> None:
        import io
        from PIL import Image
        from fs.api import routes_edit, routes_system
        from fs.core import comfy, config, enhancer, history, sliders

        # 1. enhancer.complete_slider raises RuntimeError when both attempts return CJK
        cjk_resp = {"choices": [{"message": {"content": '{"tip":"ok","lock":"中文","uc":"bad","steps":{"1":"a"}}'}}]}
        with mock.patch.object(comfy, "api", return_value=cjk_resp):
            with self.assertRaises(RuntimeError):
                enhancer.complete_slider(
                    label="Mood",
                    tip="",
                    min_val=0.0,
                    max_val=1.0,
                    step=1.0,
                    default=0.0,
                    steps={},
                    lock="",
                    uc="",
                )

        # 2. config refuses to wipe corrupted app_config.json and rejects float('inf')
        with tempfile.TemporaryDirectory() as tmp:
            bad_cfg = Path(tmp) / "app_config.json"
            bad_cfg.write_text("{broken json", encoding="utf-8")
            with (
                mock.patch.object(config, "APP_CONFIG_PATH", bad_cfg),
                mock.patch.object(config, "_CONFIG_CACHE", None),
                mock.patch.object(config, "_CONFIG_LOAD_OK", False),
            ):
                config._load()
                with self.assertRaises(ValueError):
                    config.save_app_config({"history_limit": 5})
                self.assertEqual(bad_cfg.read_text(encoding="utf-8"), "{broken json")

        with tempfile.TemporaryDirectory() as tmp:
            good_cfg = Path(tmp) / "app_config.json"
            good_cfg.write_text("{}", encoding="utf-8")
            with (
                mock.patch.object(config, "APP_CONFIG_PATH", good_cfg),
                mock.patch.object(config, "_CONFIG_CACHE", {}),
                mock.patch.object(config, "_CONFIG_LOAD_OK", True),
            ):
                with self.assertRaises(ValueError):
                    config.save_app_config({"download_speed_limit_mbps": float("inf")})

        # 3. put_config requires confirmation when changing output_dir with history_limit > 0
        with tempfile.TemporaryDirectory() as tmp:
            target_dir = Path(tmp) / "new_hist"
            target_dir.mkdir(parents=True, exist_ok=True)
            body = routes_system.ConfigUpdateBody(output_dir=str(target_dir), confirm=False)
            with (
                mock.patch.object(config, "history_dir", return_value=str(Path(tmp) / "old_hist")),
                mock.patch.object(config, "history_limit", return_value=10),
                mock.patch.object(history, "count_non_bookmarked_in_dir", return_value=25),
            ):
                res = routes_system.put_config(body)
            self.assertTrue(res["requires_confirm"])
            self.assertEqual(res["will_delete_count"], 15)

        # 4. CMYK JPEG upload converts cleanly to valid PNG
        cmyk_buf = io.BytesIO()
        Image.new("CMYK", (16, 16), (0, 255, 255, 0)).save(cmyk_buf, format="JPEG")
        out_png = routes_edit._validate_and_normalize_image_bytes(cmyk_buf.getvalue(), "image")
        with Image.open(io.BytesIO(out_png)) as im:
            self.assertEqual(im.format, "PNG")
            self.assertEqual(im.mode, "RGB")

        # 5. sliders.sanitize preserves non-canonical numeric step keys
        sanitized = sliders.sanitize(
            [
                {
                    "id": "sl_test",
                    "label": "Temp",
                    "min": -2,
                    "max": 2,
                    "step": 1,
                    "default": 0,
                    "steps": {"-2.0": "very cool", "1.0": "warm", "+2": "hot"},
                }
            ]
        )
        self.assertEqual(sanitized[0]["steps"], {"-2": "very cool", "1": "warm", "2": "hot"})

        # 6. history._save_image_copy transcodes JPEG to valid PNG bytes when fmt="png"
        with tempfile.TemporaryDirectory() as tmp:
            src_jpg = Path(tmp) / "src.jpg"
            Image.new("RGB", (12, 12), (10, 20, 30)).save(src_jpg, format="JPEG")
            saved = history._save_image_copy(str(src_jpg), Path(tmp) / "out", "item1", fmt="png")
            self.assertIsNotNone(saved)
            with Image.open(saved) as im:
                self.assertEqual(im.format, "PNG")


class TestBeta3AuditFixes(unittest.TestCase):
    def test_queue_snapshot_includes_last_done(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q = queue_mod.JobQueue(
                jobs_file=Path(tmp) / "jobs.json",
                staging_root=Path(tmp) / "staging",
                ws_factory=lambda _u, _t: None,
                poll_interval=0.05,
            )
            try:
                self.assertIsNone(q.snapshot()["last_done"])
                q._last_done = {"job_id": "j1", "gen_id": "g1"}
                snap = q.snapshot()
                self.assertEqual(snap["last_done"], {"job_id": "j1", "gen_id": "g1"})
            finally:
                q.stop(timeout=2.0)

    def test_recovered_job_stops_when_comfy_offline(self) -> None:
        import urllib.error
        from fs.core import comfy, pipeline

        with tempfile.TemporaryDirectory() as tmp:
            q = queue_mod.JobQueue(
                jobs_file=Path(tmp) / "jobs.json",
                staging_root=Path(tmp) / "staging",
                ws_factory=lambda _u, _t: None,
                poll_interval=0.01,
            )
            try:
                q._stop_requested = True
                ctx = {"prompt_id": "pid-offline", "params": {}}
                with (
                    mock.patch.object(pipeline, "check_and_finish", side_effect=urllib.error.URLError("refused")),
                    mock.patch.object(comfy, "get_comfy_queue", side_effect=urllib.error.URLError("refused")),
                    mock.patch.object(q, "_stop_event") as stop_ev,
                ):
                    stop_ev.is_set.return_value = False
                    stop_ev.wait.return_value = False
                    with self.assertRaises(pipeline.JobInterruptedError):
                        q._monitor_until_done(ctx, None, was_recovered=True)
            finally:
                q.stop(timeout=2.0)

    def test_download_item_refreshes_dest_dir_after_config_change(self) -> None:
        from fs.core import models_manager

        with tempfile.TemporaryDirectory() as tmp:
            old_dir = Path(tmp) / "old_comfy"
            new_dir = Path(tmp) / "new_comfy"
            old_unet = old_dir / "models" / "diffusion_models"
            new_unet = new_dir / "models" / "diffusion_models"
            old_unet.mkdir(parents=True)
            new_unet.mkdir(parents=True)
            mgr = models_manager.ModelDownloadManager()
            dl_id = "dl_refresh_test"
            ev = __import__("threading").Event()
            with mgr._lock:
                mgr._cancel_events[dl_id] = ev
                mgr._items[dl_id] = {
                    "id": dl_id,
                    "slot": "unet",
                    "filename": "test.safetensors",
                    "url": "https://huggingface.co/x/y/resolve/main/test.safetensors",
                    "dest_dir": str(old_unet),
                    "dest_path": str(old_unet / "test.safetensors"),
                    "part_path": str(old_unet / "test.safetensors.part"),
                    "status": "queued",
                    "activate": False,
                    "require_engine": False,
                    "downloaded_bytes": 0,
                    "total_bytes": 0,
                    "total_estimated": True,
                    "pct": 0.0,
                    "speed_mbps": 0.0,
                    "eta_s": None,
                    "detail": "",
                    "error": "",
                    "updated_at": 0.0,
                }
            captured = {}

            def _fake_stream(_id, _url, dest_dir, dest_path, part_path, *_args, **_kwargs):
                captured["dest_dir"] = dest_dir
                captured["dest_path"] = dest_path
                captured["part_path"] = part_path
                return ("done", 12, 12)

            with (
                mock.patch.object(models_manager, "_slot_base_dir", return_value=str(new_dir)),
                mock.patch.object(mgr, "_stream_http_to_part", side_effect=_fake_stream),
                mock.patch.object(mgr, "_finish_success"),
            ):
                mgr._download_item(dl_id)

            self.assertEqual(Path(captured["dest_dir"]).resolve(), new_unet.resolve())
            self.assertEqual(Path(captured["dest_path"]).resolve(), (new_unet / "test.safetensors").resolve())
            self.assertEqual(Path(captured["part_path"]).resolve(), (new_unet / "test.safetensors.part").resolve())

    def test_is_comfy_engine_installed_requires_valid_python(self) -> None:
        from fs.core import models_manager

        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "comfy"
            cdir.mkdir()
            (cdir / "main.py").write_bytes(b"# stub\n")
            with mock.patch.object(config, "comfy_dir", return_value=str(cdir)), \
                 mock.patch.object(config, "comfy_python", return_value=""):
                self.assertFalse(models_manager.is_comfy_engine_installed())
                py = cdir / ".venv" / "Scripts" / "python.exe"
                py.parent.mkdir(parents=True)
                py.write_bytes(b"")
                self.assertTrue(models_manager.is_comfy_engine_installed())

    def test_validate_target_filename_enforces_mmproj_rules(self) -> None:
        from fs.core import models_manager

        with self.assertRaises(ValueError):
            models_manager._validate_target_filename("mmproj-F16.gguf", "llm_model")
        with self.assertRaises(ValueError):
            models_manager._validate_target_filename("qwen3-4b.gguf", "llm_mmproj")
        self.assertEqual(
            models_manager._validate_target_filename("qwen3-4b.gguf", "llm_model"),
            "qwen3-4b.gguf",
        )
        self.assertEqual(
            models_manager._validate_target_filename("mmproj-F16.gguf", "llm_mmproj"),
            "mmproj-F16.gguf",
        )

    def test_output_dir_change_applies_retention_after_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            cfg_file = tmp_p / "app_config.json"
            old_dir = tmp_p / "old_out"
            new_dir = tmp_p / "new_out"
            old_dir.mkdir()
            new_dir.mkdir()
            src = tmp_p / "img.png"
            src.write_bytes(_img_bytes("PNG"))
            q = queue_mod.JobQueue(
                jobs_file=tmp_p / "jobs.json",
                staging_root=tmp_p / "staging",
                ws_factory=lambda _u, _t: None,
                poll_interval=0.1,
            )
            try:
                with (
                    mock.patch.object(config, "APP_CONFIG_PATH", cfg_file),
                    mock.patch.object(queue_mod, "get_queue", return_value=q),
                ):
                    config.save_app_config({"output_dir": str(old_dir), "history_limit": 0})
                    config.reload_config()
                    history._MIGRATED_PATH = None
                    history._invalidate_cache()
                    with mock.patch.object(config, "history_dir", return_value=str(new_dir)):
                        for i in range(4):
                            history.log_generation("qwen", f"p{i}", {"seed": i}, out_path=str(src))
                    config.save_app_config({"output_dir": str(old_dir), "history_limit": 2})
                    config.reload_config()
                    client = TestClient(app_mod.app)
                    r = client.put(
                        "/api/config",
                        headers=HEADERS,
                        json={"output_dir": str(new_dir), "confirm": True},
                    )
                    self.assertEqual(r.status_code, 200)
                    self.assertEqual(r.json()["trimmed"], 2)
            finally:
                q.stop(timeout=2.0)
                history._MIGRATED_PATH = None
                history._invalidate_cache()

    def test_reveal_in_explorer_passes_separate_select_arg(self) -> None:
        import sys
        from fs.api import routes_library

        with tempfile.TemporaryDirectory() as tmp:
            spaced = Path(tmp) / "folder with spaces" / "out image.png"
            spaced.parent.mkdir(parents=True)
            spaced.write_bytes(_img_bytes("PNG"))
            fake_rec = {"id": "rec1", "out_path": str(spaced)}
            with (
                mock.patch.object(routes_library.history, "resolve_media_path", return_value=str(spaced)),
                mock.patch.object(routes_library.subprocess, "Popen") as popen,
                mock.patch.object(sys, "platform", "win32"),
            ):
                res = routes_library.post_library_reveal("rec1", kind="out")
            self.assertTrue(res["ok"])
            popen.assert_called_once()
            import os
            cmd = popen.call_args.args[0]
            self.assertEqual(cmd, ["explorer", "/select,", os.path.normpath(str(spaced))])

    def test_medium_and_low_audit_fixes(self) -> None:
        from fs.core import comfy, env_installer, models_manager, pipeline

        # M9: _TEXT_INTENT_RE does not trigger on two apostrophes
        self.assertEqual(enhancer._detect_edit_intent("Change the woman's friend's mood to happy"), "general")
        self.assertEqual(enhancer._detect_edit_intent("Add text 'OPEN' on the sign"), "text")

        # M9: complete_slider normalizes non-canonical numeric keys
        with (
            mock.patch.object(enhancer, "ensure_sidecar"),
            mock.patch.object(
                enhancer.comfy,
                "api",
                return_value={"choices": [{"message": {"content": '{"tip":"t","steps":{"+1":"warmer","1.0":"warmer","-1.0":"cooler"},"lock":"l","uc":"u"}'}}]},
            ),
        ):
            out = enhancer.complete_slider(label="Warmth", min_val=-1, max_val=1, step=1, default=0, steps={"+1": "user warm"})
        self.assertEqual(out["steps"]["1"], "user warm")
        self.assertEqual(out["steps"]["-1"], "cooler")

        # M9: complete_pill retries when first snippet exceeds 300 chars
        long_snip = "x" * 310
        with (
            mock.patch.object(enhancer, "ensure_sidecar"),
            mock.patch.object(
                enhancer.comfy,
                "api",
                side_effect=[
                    {"choices": [{"message": {"content": f"LABEL: L\nSNIPPET: {long_snip}\nTOOLTIP: T"}}]},
                    {"choices": [{"message": {"content": "LABEL: L\nSNIPPET: clean snippet\nTOOLTIP: T"}}]},
                ],
            ) as api_mock,
        ):
            p_out = enhancer.complete_pill(label="Glow")
        self.assertEqual(p_out["text"], "clean snippet")
        self.assertEqual(api_mock.call_count, 2)

        # M13: find_comfy_model_file does not falsely match bare basename in nested subfolder by default
        with tempfile.TemporaryDirectory() as tmp:
            nested = Path(tmp) / "models" / "diffusion_models" / "sub"
            nested.mkdir(parents=True)
            (nested / "qwen.safetensors").write_bytes(b"x")
            self.assertIsNone(config.find_comfy_model_file(tmp, ("models/diffusion_models",), "qwen.safetensors"))
            self.assertIsNotNone(config.find_comfy_model_file(tmp, ("models/diffusion_models",), "sub/qwen.safetensors"))
            self.assertIsNotNone(config.find_comfy_model_file(tmp, ("models/diffusion_models",), "qwen.safetensors", recursive=True))

        # M14: _save_image_copy transposes EXIF-rotated JPEG
        with tempfile.TemporaryDirectory() as tmp:
            src_jpg = Path(tmp) / "rot.jpg"
            im = Image.new("RGB", (20, 10), (10, 20, 30))
            exif = Image.Exif()
            exif[274] = 6  # rotate 90 CW -> transposed size (10, 20)
            im.save(src_jpg, format="JPEG", exif=exif)
            saved = history._save_image_copy(str(src_jpg), Path(tmp) / "out", "rot", fmt="png")
            with Image.open(saved) as out_im:
                self.assertEqual(out_im.size, (10, 20))

        # M14: build_regenerate_spec maps legacy list sliders against visible()
        loaded = [
            {"id": "hidden_sl", "hidden": True, "min": -1, "max": 1, "step": 1, "default": 0, "steps": {}},
            {"id": "vis_sl", "hidden": False, "min": -1, "max": 1, "step": 1, "default": 0, "steps": {"1": "bright"}},
        ]
        with (
            mock.patch.object(sliders, "load", return_value=loaded),
            mock.patch.object(history, "get_record", return_value={"id": "g1", "prompt": "p", "params": {"sliders": [1]}}),
        ):
            regen_params, _regen_files = pipeline.build_regenerate_spec("g1")
        self.assertEqual(regen_params["sliders"], {"vis_sl": 1})

        # M15: _is_retryable_download_error rejects insecure redirect URLError
        import urllib.error
        self.assertFalse(models_manager._is_retryable_download_error(urllib.error.URLError("Only https:// redirects allowed")))
        self.assertTrue(models_manager._is_retryable_download_error(urllib.error.URLError("temporary network reset")))

        # L5: _set_progress does not overwrite Stopping… phase
        with tempfile.TemporaryDirectory() as tmp:
            q = queue_mod.JobQueue(jobs_file=Path(tmp) / "j.json", staging_root=Path(tmp) / "s", ws_factory=lambda _u, _t: None)
            try:
                q._stop_requested = True
                q._phase = "Stopping…"
                q._set_progress(phase="Sampling", pct=50)
                self.assertEqual(q._phase, "Stopping…")
            finally:
                q.stop(timeout=2.0)

        # L6: fit_dimensions handles inf/nan safely & pills reject bool
        self.assertEqual(comfy.fit_dimensions(0, 0, resolution="inf"), (1024, 1024))
        self.assertEqual(comfy.fit_dimensions(512, 512, resolution="nan"), (512, 512))
        self.assertEqual(config._sanitize_ui_setting("pills", ["p1", True, False, 2], []), ["p1", "2"])

        # L11: sliders.update() prunes out-of-range steps keys
        sl_list = [{
            "id": "s1", "label": "S", "tip": "", "cat": "General",
            "min": -2, "max": 2, "step": 1, "default": 0,
            "steps": {"-2": "a", "-1": "b", "1": "c", "2": "d"}, "lock": "", "uc": "", "hidden": False,
        }]
        updated = sliders.update(sl_list, "s1", min=-1, max=1, step=1)
        self.assertEqual(set(updated[0]["steps"].keys()), {"-1", "1"})

        # M1: cancel_install returns cleanly without holding lock across _kill_proc_tree
        ei = env_installer.EnvInstaller()
        self.assertIsNone(ei.cancel_install("comfy"))


if __name__ == "__main__":
    unittest.main()
