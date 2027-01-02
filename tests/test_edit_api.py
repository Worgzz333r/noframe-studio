# -*- coding: utf-8 -*-
"""Integration tests for fs/api/routes_edit.py and /api/library/{id}/regenerate via FastAPI TestClient."""
from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from PIL import Image

from fs.api import app as app_mod
from fs.core import comfy, config, history as history_core, pipeline, queue as queue_mod

HEADERS = {
    "Host": "127.0.0.1:7870",
    "Origin": "http://127.0.0.1:7870",
}


def _png_bytes(size: tuple[int, int], color: tuple[int, int, int], mode: str = "RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, format="PNG")
    return buf.getvalue()


class TestEditAndQueueAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="fs_edit_api_"))
        self._hist_dir = self._tmp / "history"
        self._hist_dir.mkdir(parents=True, exist_ok=True)
        self._jobs_file = self._tmp / "fs_jobs.json"
        self._staging = self._tmp / "staging"

        self._q = queue_mod.JobQueue(
            jobs_file=self._jobs_file,
            staging_root=self._staging,
            ws_factory=lambda _u, _t: None,
            poll_interval=0.1,
        )
        self._q.pause()  # Keep jobs queued during API contract tests

        self._patches = [
            mock.patch.object(config, "history_dir", return_value=str(self._hist_dir)),
            mock.patch.object(config, "save_format", return_value="png"),
            mock.patch.object(config, "history_limit", return_value=0),
            mock.patch.object(queue_mod, "get_queue", return_value=self._q),
            mock.patch.object(comfy, "check_comfy_online", return_value=False),
            mock.patch.object(comfy, "get_object_info", return_value=None),
        ]
        for p in self._patches:
            p.start()
        history_core._MIGRATED_PATH = None
        history_core._invalidate_cache()
        self.client = TestClient(app_mod.app)

    def tearDown(self) -> None:
        self._q.stop(timeout=2.0)
        for p in self._patches:
            p.stop()
        history_core._MIGRATED_PATH = None
        history_core._invalidate_cache()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_get_models_and_loras(self) -> None:
        with mock.patch.object(comfy, "list_loras", return_value=["detail_v1.safetensors"]):
            r = self.client.get("/api/models", headers={"Host": "127.0.0.1:7870"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["models"][0]["id"], config.comfy_unet())
        self.assertEqual(body["active_model"], config.comfy_unet())
        self.assertEqual(body["loras"], ["detail_v1.safetensors"])
        self.assertIn("upscalers", body)
        self.assertIn("active_upscaler", body)

    def test_get_models_places_active_model_first(self) -> None:
        cdir = self._tmp / "ComfyUI_sort"
        mdir = cdir / "models" / "diffusion_models"
        mdir.mkdir(parents=True)
        (mdir / "a_other.safetensors").write_bytes(b"a")
        (mdir / "z_active.safetensors").write_bytes(b"z")
        with mock.patch.object(config, "comfy_dir", return_value=str(cdir)), mock.patch.object(
            config, "comfy_unet", return_value="z_active.safetensors"
        ), mock.patch.object(comfy, "list_loras", return_value=[]):
            r = self.client.get("/api/models", headers={"Host": "127.0.0.1:7870"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["active_model"], "z_active.safetensors")
        self.assertEqual([m["id"] for m in body["models"]], ["z_active.safetensors", "a_other.safetensors"])

    def test_get_models_includes_family_metadata_and_t2i_only_pipeline_strips_inputs(self) -> None:
        cdir = self._tmp / "ComfyUI_fam"
        mdir = cdir / "models" / "diffusion_models"
        tdir = cdir / "models" / "text_encoders"
        vdir = cdir / "models" / "vae"
        mdir.mkdir(parents=True)
        tdir.mkdir(parents=True)
        vdir.mkdir(parents=True)
        (mdir / "z_image_turbo_int8_convrot.safetensors").write_bytes(b"z")
        (mdir / "flux-2-klein-4b-nvfp4.safetensors").write_bytes(b"f")
        with mock.patch.object(config, "comfy_dir", return_value=str(cdir)), mock.patch.object(
            config, "comfy_unet", return_value="flux-2-klein-4b-nvfp4.safetensors"
        ), mock.patch.object(comfy, "list_loras", return_value=[]):
            r = self.client.get("/api/models", headers={"Host": "127.0.0.1:7870"})
        self.assertEqual(r.status_code, 200)
        by_id = {m["id"]: m for m in r.json()["models"]}
        self.assertEqual(by_id["z_image_turbo_int8_convrot.safetensors"]["family"], "z_image_turbo")
        self.assertEqual(by_id["z_image_turbo_int8_convrot.safetensors"]["roles"], ["t2i"])
        self.assertFalse(by_id["z_image_turbo_int8_convrot.safetensors"]["ready"])

        # Missing component raises clear error in pipeline
        with mock.patch.object(config, "comfy_dir", return_value=str(cdir)):
            with self.assertRaises(RuntimeError) as ctx:
                pipeline.prepare_and_submit({
                    "params": {"model": "z_image_turbo_int8_convrot.safetensors", "prompt": "hello"},
                    "files": {},
                    "staging_dir": str(self._tmp),
                })
        self.assertIn("missing required model component", str(ctx.exception).lower())

        # Once components exist, T2I-only strips image/mask/refs & dispatches z_image_turbo workflow
        (tdir / "qwen_3_4b_fp8_mixed.safetensors").write_bytes(b"te")
        (vdir / "ae.safetensors").write_bytes(b"ae")
        src_img = self._tmp / "unused.png"
        Image.new("RGB", (64, 64), (10, 20, 30)).save(src_img)
        captured_wf: dict = {}
        with mock.patch.object(config, "comfy_dir", return_value=str(cdir)), mock.patch.object(
            comfy, "upload_image", side_effect=AssertionError("Must not upload image for T2I-only")
        ), mock.patch.object(
            comfy, "submit_prompt", side_effect=lambda wf, **kw: captured_wf.update(wf) or {"prompt_id": "p_zi"}
        ):
            res = pipeline.prepare_and_submit({
                "params": {"model": "z_image_turbo_int8_convrot.safetensors", "prompt": "cafe sign", "auto_enhance": False},
                "files": {"image": str(src_img)},
                "staging_dir": str(self._tmp),
            })
        self.assertEqual(res["log"]["family"], "z_image_turbo")
        self.assertIsNone(res["original_ref_path"])
        self.assertEqual(captured_wf["4"]["class_type"], "ModelSamplingAuraFlow")

    def test_get_models_upscalers_reflects_disk(self) -> None:
        cdir = self._tmp / "ComfyUI_upscale"
        udir = cdir / "models" / "upscale_models"
        udir.mkdir(parents=True)
        with mock.patch.object(config, "comfy_dir", return_value=str(cdir)), mock.patch.object(
            comfy, "list_loras", return_value=[]
        ):
            r_empty = self.client.get("/api/models", headers={"Host": "127.0.0.1:7870"})
        self.assertEqual(r_empty.status_code, 200)
        self.assertEqual(r_empty.json()["upscalers"], [])
        self.assertEqual(r_empty.json()["active_upscaler"], "")

        (udir / "4x-UltraSharp.pth").write_bytes(b"up1")
        with mock.patch.object(config, "comfy_dir", return_value=str(cdir)), mock.patch.object(
            comfy, "list_loras", return_value=[]
        ):
            r_has = self.client.get("/api/models", headers={"Host": "127.0.0.1:7870"})
        self.assertEqual(r_has.status_code, 200)
        self.assertEqual(len(r_has.json()["upscalers"]), 1)
        self.assertEqual(r_has.json()["upscalers"][0]["id"], "4x-UltraSharp.pth")
        self.assertEqual(r_has.json()["active_upscaler"], "4x-UltraSharp.pth")

    def test_get_models_disambiguates_distinct_unet_files(self) -> None:
        cdir = self._tmp / "ComfyUI_unets"
        ddir = cdir / "models" / "diffusion_models"
        ddir.mkdir(parents=True)
        (ddir / "qwen-image-2.1-UC-int8_convrot.safetensors").write_bytes(b"u1")
        (ddir / "qwen-image-2.1-UC-Q6_K-int8.safetensors").write_bytes(b"u2")
        with mock.patch.object(config, "comfy_dir", return_value=str(cdir)), mock.patch.object(
            config, "comfy_unet", return_value="qwen-image-2.1-UC-int8_convrot.safetensors"
        ), mock.patch.object(comfy, "list_loras", return_value=[]):
            r = self.client.get("/api/models", headers={"Host": "127.0.0.1:7870"})
        self.assertEqual(r.status_code, 200)
        models = r.json()["models"]
        self.assertEqual(len(models), 2)
        labels = [m["label"] for m in models]
        self.assertEqual(len(set(labels)), 2)
        self.assertIn("qwen-image-2.1-UC-Q6_K-int8", labels)

    def test_get_models_uses_live_comfy_choices_when_online(self) -> None:
        fake_infos = {
            "UNETLoader": {"UNETLoader": {"input": {"required": {"unet_name": [["live/unet_a.safetensors"]]}}}},
            "UpscaleModelLoader": {"UpscaleModelLoader": {"input": {"required": {"model_name": [["live_up.pth"]]}}}},
        }
        with (
            mock.patch.object(comfy, "check_comfy_online", return_value=True),
            mock.patch.object(comfy, "get_object_info", side_effect=lambda name, **kw: fake_infos.get(name)),
            mock.patch.object(comfy, "list_live_loras", return_value=["live/lora_1.safetensors"]),
            mock.patch.object(comfy, "list_loras", return_value=["disk_only_lora.safetensors"]),
        ):
            r = self.client.get("/api/models", headers={"Host": "127.0.0.1:7870"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertIn("live/unet_a.safetensors", [m["id"] for m in body["models"]])
        self.assertEqual(body["loras"], ["live/lora_1.safetensors"])
        self.assertEqual([u["id"] for u in body["upscalers"]], ["live_up.pth"])

    def test_extract_loader_choices_supports_v3_combo_schema(self) -> None:
        combo_payload = {
            "UpscaleModelLoader": {
                "input": {
                    "required": {
                        "model_name": ["COMBO", {"multiselect": False, "options": ["4x-UltraSharp.pth"]}]
                    }
                }
            }
        }
        self.assertEqual(
            comfy.extract_loader_choices(combo_payload, "UpscaleModelLoader", "model_name"),
            ["4x-UltraSharp.pth"],
        )
        fake_infos = {
            "UNETLoader": {"UNETLoader": {"input": {"required": {"unet_name": ["COMBO", {"options": ["m1.safetensors"]}]}}}},
            "UpscaleModelLoader": combo_payload,
        }
        with (
            mock.patch.object(comfy, "check_comfy_online", return_value=True),
            mock.patch.object(comfy, "get_object_info", side_effect=lambda name, **kw: fake_infos.get(name)),
            mock.patch.object(comfy, "list_live_loras", return_value=[]),
        ):
            r = self.client.get("/api/models", headers={"Host": "127.0.0.1:7870"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual([u["id"] for u in body["upscalers"]], ["4x-UltraSharp.pth"])
        self.assertIn("m1.safetensors", [m["id"] for m in body["models"]])

    def test_get_models_returns_lora_meta(self) -> None:
        import struct

        cdir = self._tmp / "comfy_lora_meta"
        ldir = cdir / "models" / "loras"
        ldir.mkdir(parents=True)
        hdr = json.dumps(
            {"diffusion_model.transformer_blocks.0.img_mlp.net.0.lora_A.weight": {"dtype": "BF16", "shape": [8, 4096], "data_offsets": [0, 0]}}
        ).encode("utf-8")
        (ldir / "qwen_demo.safetensors").write_bytes(struct.pack("<Q", len(hdr)) + hdr + b"\x00\x00")
        with (
            mock.patch.object(config, "comfy_dir", return_value=str(cdir)),
            mock.patch.object(comfy, "check_comfy_online", return_value=False),
            mock.patch.object(comfy, "list_loras", return_value=["qwen_demo.safetensors"]),
        ):
            r = self.client.get("/api/models", headers={"Host": "127.0.0.1:7870"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["loras"], ["qwen_demo.safetensors"])
        self.assertIn("lora_meta", body)
        self.assertEqual(body["lora_meta"]["qwen_demo.safetensors"]["family"], "qwen21")
        self.assertTrue(body["lora_meta"]["qwen_demo.safetensors"]["compatible"])

    def test_csrf_blocks_missing_origin_on_generate(self) -> None:
        r = self.client.post(
            "/api/generate",
            headers={"Host": "127.0.0.1:7870"},
            data={"params": json.dumps({"prompt": "hi"})},
        )
        self.assertEqual(r.status_code, 403)

    def test_put_config_rejects_bool_history_limit_and_log_helpers(self) -> None:
        from fs.api import routes_system
        from fs.core import history

        r = self.client.put("/api/config", headers=HEADERS, json={"history_limit": True})
        self.assertEqual(r.status_code, 422)

        fake_root = self._tmp / "root_for_logs"
        (fake_root / "logs").mkdir(parents=True, exist_ok=True)
        ui_p = fake_root / "logs" / "ui_log.txt"
        ui_p.write_bytes(b"a" * (11 * 1024 * 1024))
        extra_p = fake_root / "logs" / "extra.log"
        extra_p.write_bytes(("Тест рядок\n".encode("utf-8")) * 600_000)

        with mock.patch.object(history.config, "ROOT_DIR", fake_root):
            history.cleanup_temp_and_logs()
        self.assertEqual(ui_p.stat().st_size, 11 * 1024 * 1024)
        self.assertLessEqual(extra_p.stat().st_size, 1024 * 1024)
        # Must decode strictly as valid UTF-8 with no split characters
        extra_p.read_bytes().decode("utf-8")

        tail_p = fake_root / "logs" / "tail.log"
        tail_p.write_text("\n".join(f"line {i}" for i in range(500)) + "\n", encoding="utf-8")
        lines = routes_system._tail_log_lines(tail_p, max_lines=5)
        self.assertEqual(lines, [f"line {i}" for i in range(495, 500)])

    def test_p2_core_helpers_config_pills_sliders_orphans_enhancer(self) -> None:
        from fs.core import config, enhancer, history, pills, sliders

        # 1. config._load() does not permanently poison cache on transient error
        prev_cache = config._CONFIG_CACHE
        prev_ok = config._CONFIG_LOAD_OK
        try:
            config._CONFIG_CACHE = None
            with mock.patch.object(config, "_read_json_checked", return_value=({}, False)), mock.patch.object(
                config.Path, "is_file", return_value=True
            ):
                self.assertEqual(config._load(), {})
                self.assertIsNone(config._CONFIG_CACHE)
        finally:
            config._CONFIG_CACHE = prev_cache
            config._CONFIG_LOAD_OK = prev_ok

        # 2. Deterministic IDs for pills/sliders missing id
        p1 = pills.sanitize([{"label": "Film", "text": "35mm grain"}])
        p2 = pills.sanitize([{"label": "Film", "text": "35mm grain"}])
        self.assertEqual(p1[0]["id"], p2[0]["id"])
        s1 = sliders.sanitize([{"label": "Warmth", "min": -1, "max": 1, "step": 1, "default": 0, "steps": {"1": "warm"}}])
        s2 = sliders.sanitize([{"label": "Warmth", "min": -1, "max": 1, "step": 1, "default": 0, "steps": {"1": "warm"}}])
        self.assertEqual(s1[0]["id"], s2[0]["id"])

        # 3. scan_orphans includes flux2_ and zimage_ while skipping *_raw_*
        out_dir = self._tmp / "comfy_out_p2"
        out_dir.mkdir(parents=True, exist_ok=True)
        for fn in ("qwen_1.png", "flux2_2.png", "zimage_3.png", "flux2_raw_4.png", "zimage_raw_5.png"):
            (out_dir / fn).write_bytes(b"png")
        with mock.patch.object(config, "comfy_output", return_value=str(out_dir)), mock.patch.object(
            history, "ensure_migrated", return_value=[]
        ):
            found = {o["filename"] for o in history.scan_orphans()}
        self.assertEqual(found, {"qwen_1.png", "flux2_2.png", "zimage_3.png"})

        # 4. enhancer._strip_think handles stray closing </think> & loose JSON quotes
        self.assertEqual(enhancer._strip_think("reasoning text</think>final prompt"), "final prompt")
        parsed_p, parsed_o = enhancer._parse_enhancer_json(
            '{"observed": "portrait", "prompt": "A sign that says "OPEN" on the door."}'
        )
        self.assertEqual(parsed_o, "portrait")
        self.assertIn("OPEN", parsed_p)

    def test_enhance_multipart_with_mask_and_mismatch_400(self) -> None:
        img = _png_bytes((128, 128), (40, 60, 80))
        mask_ok = _png_bytes((128, 128), (255, 255, 255))
        mask_bad = _png_bytes((64, 64), (255, 255, 255))

        with mock.patch("fs.core.enhancer.enhance_prompt", return_value="detailed portrait") as m_enh, \
             mock.patch("fs.core.pills.load", return_value=[{"id": "p1", "label": "Film", "text": "35mm grain", "hidden": False}]), \
             mock.patch("fs.core.sliders.load", return_value=[]):
            r = self.client.post(
                "/api/enhance",
                headers=HEADERS,
                data={"params": json.dumps({"prompt": "make dramatic", "pills": ["p1"]})},
                files={
                    "image": ("image.png", img, "image/png"),
                    "mask": ("mask.png", mask_ok, "image/png"),
                },
            )
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["final_prompt"], "detailed portrait, 35mm grain")
            # Mask path was passed through to enhance_prompt, and pill was NOT passed into LLM
            self.assertIsNotNone(m_enh.call_args.kwargs.get("mask_path"))
            self.assertNotIn("active_modifiers", m_enh.call_args.kwargs)

            # Mismatched mask -> 400
            r_bad = self.client.post(
                "/api/enhance",
                headers=HEADERS,
                data={"params": json.dumps({"prompt": "hi"})},
                files={
                    "image": ("image.png", img, "image/png"),
                    "mask": ("mask.png", mask_bad, "image/png"),
                },
            )
            self.assertEqual(r_bad.status_code, 400)

    def test_generate_queue_lifecycle_and_staged_media(self) -> None:
        img = _png_bytes((100, 80), (20, 40, 200))
        mask = _png_bytes((100, 80), (255, 255, 255))
        ref2 = _png_bytes((64, 64), (200, 180, 40))

        r1 = self.client.post(
            "/api/generate",
            headers=HEADERS,
            data={"params": json.dumps({"prompt": "first edit", "steps": 16, "seed": 123})},
            files={
                "image": ("image.png", img, "image/png"),
                "mask": ("mask.png", mask, "image/png"),
                "ref2": ("ref2.png", ref2, "image/png"),
            },
        )
        self.assertEqual(r1.status_code, 200)
        j1 = r1.json()["job_id"]

        r2 = self.client.post(
            "/api/generate",
            headers=HEADERS,
            data={"params": json.dumps({"prompt": "second edit", "steps": 20})},
        )
        self.assertEqual(r2.status_code, 200)
        j2 = r2.json()["job_id"]

        # Queue snapshot & detail + staged media URLs
        q_snap = self.client.get("/api/queue", headers={"Host": "127.0.0.1:7870"}).json()
        self.assertTrue(q_snap["paused"])
        self.assertEqual([it["job_id"] for it in q_snap["items"]], [j1, j2])

        det = self.client.get(f"/api/queue/{j1}", headers={"Host": "127.0.0.1:7870"})
        self.assertEqual(det.status_code, 200)
        dj = det.json()
        self.assertEqual(dj["params"]["steps"], 16)
        self.assertEqual(dj["urls"]["image"], f"/media/queue/{j1}/image")
        self.assertEqual(dj["urls"]["mask"], f"/media/queue/{j1}/mask")
        self.assertEqual(dj["urls"]["ref2"], f"/media/queue/{j1}/ref2")
        self.assertIsNone(dj["urls"]["ref3"])

        # Fetch staged PNG bytes directly
        m_res = self.client.get(dj["urls"]["image"], headers={"Host": "127.0.0.1:7870"})
        self.assertEqual(m_res.status_code, 200)
        self.assertEqual(m_res.headers["content-type"], "image/png")
        with Image.open(io.BytesIO(m_res.content)) as loaded:
            self.assertEqual(loaded.size, (100, 80))

        # Reorder j2 before j1
        ro = self.client.post("/api/queue/reorder", headers=HEADERS, json={"order": [j2, j1]})
        self.assertEqual(ro.status_code, 200)
        self.assertEqual([it["job_id"] for it in ro.json()["items"]], [j2, j1])

        # Cancel j1 -> 404 on subsequent detail request
        cn = self.client.post(f"/api/queue/{j1}/cancel", headers=HEADERS)
        self.assertEqual(cn.status_code, 200)
        self.assertEqual(self.client.get(f"/api/queue/{j1}", headers={"Host": "127.0.0.1:7870"}).status_code, 404)

        # Stop all clears remaining waiting j2
        sa = self.client.post("/api/queue/stop-all", headers=HEADERS)
        self.assertEqual(sa.status_code, 200)
        self.assertEqual(sa.json()["items"], [])

    def test_library_regenerate_t2i_and_409_missing_ref(self) -> None:
        out_p = self._tmp / "out.png"
        out_p.write_bytes(_png_bytes((64, 64), (10, 20, 30)))

        # Pure t2i record -> 200 queued with image=None
        rec_t2i = history_core.log_generation(
            tab="qwen",
            prompt="sunset mountains",
            params={"steps": 18, "seed": 55, "model": "uc_int8", "enhancer_mode": "strict"},
            ref_path=None,
            out_path=str(out_p),
        )
        r_ok = self.client.post(f"/api/library/{rec_t2i['id']}/regenerate", headers=HEADERS)
        self.assertEqual(r_ok.status_code, 200)
        jid = r_ok.json()["job_id"]
        det = self._q.get_job_detail(jid)
        self.assertIsNone(det["files"]["image"])
        self.assertEqual(det["params"]["seed"], -1)
        self.assertEqual(det["params"]["enhancer_mode"], "strict")
        self.assertEqual(det["params"]["source_gen_id"], rec_t2i["id"])

        # Missing ref record -> 409 source_missing
        ref_p = self._tmp / "ref.png"
        ref_p.write_bytes(_png_bytes((64, 64), (90, 90, 90)))
        rec_ref = history_core.log_generation(
            tab="qwen",
            prompt="edit photo",
            params={"steps": 18, "seed": 66, "model": "uc_int8"},
            ref_path=str(ref_p),
            out_path=str(out_p),
        )
        os.remove(rec_ref["ref"])
        r_409 = self.client.post(f"/api/library/{rec_ref['id']}/regenerate", headers=HEADERS)
        self.assertEqual(r_409.status_code, 409)
        self.assertEqual(r_409.json()["error"], "source_missing")

    def test_invalid_steps_and_corrupt_upload_return_400_without_bricking_queue(self) -> None:
        r_bad_steps = self.client.post(
            "/api/generate",
            headers=HEADERS,
            data={"params": json.dumps({"prompt": "test", "steps": "not_an_int"})},
        )
        self.assertEqual(r_bad_steps.status_code, 400)

        r_bad_img = self.client.post(
            "/api/generate",
            headers=HEADERS,
            data={"params": json.dumps({"prompt": "test", "steps": 20})},
            files={"image": ("image.png", b"not a valid image", "image/png")},
        )
        self.assertEqual(r_bad_img.status_code, 400)

        # Queue snapshot remains healthy
        q_res = self.client.get("/api/queue", headers={"Host": "127.0.0.1:7870"})
        self.assertEqual(q_res.status_code, 200)
        self.assertEqual(q_res.json()["items"], [])

    def test_modular_enhance_isolates_pills_from_llm_and_assembles_deterministically(self) -> None:
        img = _png_bytes((128, 128), (40, 60, 80))
        pills = [{"id": "p1", "label": "oiled up", "text": "glossy skin with visible oil sheen", "hidden": False}]

        with mock.patch(
            "fs.core.enhancer.enhance_prompt",
            return_value="Keep her face and pose intact, warm sunset light.",
        ) as m_enh, \
             mock.patch("fs.core.pills.load", return_value=pills), \
             mock.patch("fs.core.sliders.load", return_value=[]):
            # 1) Non-empty prompt + pill: LLM enhances only prompt, pill appended deterministically once
            r1 = self.client.post(
                "/api/enhance",
                headers=HEADERS,
                data={"params": json.dumps({"prompt": "warm sunset light", "pills": ["p1"]})},
                files={"image": ("image.png", img, "image/png")},
            )
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(
                r1.json()["final_prompt"],
                "Keep her face and pose intact, warm sunset light, glossy skin with visible oil sheen",
            )
            self.assertNotIn("active_modifiers", m_enh.call_args.kwargs)

            # 2) Empty prompt + pill + image: LLM skipped, neutral preservation + pill snippet
            m_enh.reset_mock()
            r2 = self.client.post(
                "/api/enhance",
                headers=HEADERS,
                data={"params": json.dumps({"prompt": "", "pills": ["p1"]})},
                files={"image": ("image.png", img, "image/png")},
            )
            self.assertEqual(r2.status_code, 200)
            m_enh.assert_not_called()
            fp2 = r2.json()["final_prompt"]
            self.assertIn("Keep all other unmentioned details of the original image unchanged", fp2)
            self.assertTrue(fp2.endswith(", glossy skin with visible oil sheen"))
            self.assertEqual(fp2.count("glossy skin with visible oil sheen"), 1)

            # 3) Empty prompt + pill + no image (t2i): LLM skipped, pure pill snippet returned
            r3 = self.client.post(
                "/api/enhance",
                headers=HEADERS,
                data={"params": json.dumps({"prompt": "", "pills": ["p1"]})},
            )
            self.assertEqual(r3.status_code, 200)
            m_enh.assert_not_called()
            self.assertEqual(r3.json()["final_prompt"], "glossy skin with visible oil sheen")

    def test_generate_rejects_corrupt_mask_small_mask_and_gguf_sync(self) -> None:
        img = _png_bytes((128, 128), (50, 60, 70))

        # 1) Corrupt mask bytes -> 400 (not 500)
        r_bad = self.client.post(
            "/api/generate",
            headers=HEADERS,
            data={"params": json.dumps({"prompt": "edit"})},
            files={"image": ("image.png", img, "image/png"), "mask": ("mask.png", b"not-a-png", "image/png")},
        )
        self.assertEqual(r_bad.status_code, 400)
        self.assertIn("invalid image", r_bad.json()["error"].lower())

        # 2) Tiny 49px mask -> 400 (not silently converted to full-frame)
        buf = io.BytesIO()
        tiny = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
        tiny.paste((255, 45, 45, 255), (10, 10, 17, 17))  # 49 px
        tiny.save(buf, format="PNG")
        r_tiny = self.client.post(
            "/api/generate",
            headers=HEADERS,
            data={"params": json.dumps({"prompt": "edit"})},
            files={"image": ("image.png", img, "image/png"), "mask": ("mask.png", buf.getvalue(), "image/png")},
        )
        self.assertEqual(r_tiny.status_code, 400)
        self.assertIn("too small", r_tiny.json()["error"].lower())

        # 3) Unsupported .gguf UNET -> 400 synchronously before queueing
        r_gguf = self.client.post(
            "/api/generate",
            headers=HEADERS,
            data={"params": json.dumps({"prompt": "cat", "model": "Qwen-Image-2.1-Q6_K.gguf"})},
        )
        self.assertEqual(r_gguf.status_code, 400)
        self.assertIn("gguf", r_gguf.json()["error"].lower())


if __name__ == "__main__":
    unittest.main()
