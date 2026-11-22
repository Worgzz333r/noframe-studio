# -*- coding: utf-8 -*-
"""Golden snapshot tests for build_qwen_workflow() and NODE_PHASES coverage."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fs.core.comfy import (
    NODE_PHASES,
    QWEN_CLIP,
    QWEN_UNET_UC_INT8,
    QWEN_VAE,
    build_qwen_workflow,
)


class TestWorkflowGolden(unittest.TestCase):
    def _assert_all_nodes_mapped(self, wf: dict):
        unmapped = [nid for nid in wf.keys() if nid not in NODE_PHASES]
        self.assertEqual(unmapped, [], f"Unmapped workflow nodes in NODE_PHASES: {unmapped}")

    def test_t2i_workflow_golden(self):
        wf = build_qwen_workflow(
            image_names=[],
            prompt="cinematic portrait",
            seed=42,
            steps=20,
            width=1024,
            height=768,
            negative_prompt="blurry",
        )
        self._assert_all_nodes_mapped(wf)
        self.assertEqual(set(wf.keys()), {"1", "2", "3", "4", "20", "21", "22", "23"})
        self.assertEqual(wf["1"]["inputs"]["clip_name"], QWEN_CLIP)
        self.assertEqual(wf["2"]["inputs"]["vae_name"], QWEN_VAE)
        self.assertEqual(wf["3"]["inputs"]["unet_name"], QWEN_UNET_UC_INT8)
        self.assertEqual(wf["20"]["class_type"], "TextEncodeQwenImage21")
        self.assertEqual(wf["20"]["inputs"]["resolution"], 1024)
        self.assertEqual(wf["20"]["inputs"]["negative_prompt"], "blurry")
        self.assertEqual(wf["21"]["inputs"]["seed"], 42)
        self.assertEqual(wf["21"]["inputs"]["steps"], 20)
        self.assertEqual(wf["21"]["inputs"]["latent_image"], ["20", 2])
        self.assertEqual(wf["23"]["inputs"]["images"], ["22", 0])

    def test_edit_multiref_lora_mask_ultrasharp_golden(self):
        wf = build_qwen_workflow(
            image_names=["base.png", "ref2.png", "ref3.png"],
            prompt="replace jacket with red coat",
            seed=12345,
            steps=25,
            width=896,
            height=1024,
            lora="style_v1.safetensors",
            lora_strength=0.7,
            denoise=0.9,
            mask_name="mask.png",
            upscale=(1792, 2048),
            mask_feather_pct=5.0,
            upscale_method="ultrasharp",
            negative_prompt="distorted",
        )
        self._assert_all_nodes_mapped(wf)
        # LoRA chain
        self.assertEqual(wf["3b"]["class_type"], "LoraLoaderModelOnly")
        self.assertEqual(wf["3b"]["inputs"]["lora_name"], "style_v1.safetensors")
        self.assertEqual(wf["3b"]["inputs"]["strength_model"], 0.7)
        self.assertEqual(wf["4"]["inputs"]["model"], ["3b", 0])
        # Multi-ref encoding
        self.assertEqual(wf["20"]["class_type"], "TextEncodeQwenImageEditPlus")
        self.assertEqual(wf["20"]["inputs"]["image1"], ["15", 0])
        self.assertEqual(wf["20"]["inputs"]["image2"], ["16", 0])
        self.assertEqual(wf["20"]["inputs"]["image3"], ["17", 0])
        self.assertEqual(wf["26"]["inputs"]["prompt"], "distorted")
        # Mask composite
        self.assertIn("40", wf)
        self.assertEqual(wf["40"]["class_type"], "ImageCompositeMasked")
        # Upscale UltraSharp + raw save
        self.assertEqual(wf["41"]["inputs"]["model_name"], "4x-UltraSharp.pth")
        self.assertEqual(wf["42"]["inputs"]["image"], ["40", 0])
        self.assertEqual(wf["43"]["inputs"]["width"], 1792)
        self.assertEqual(wf["43"]["inputs"]["height"], 2048)
        self.assertEqual(wf["23"]["inputs"]["images"], ["43", 0])
        self.assertEqual(wf["24"]["inputs"]["images"], ["40", 0])
        self.assertEqual(wf["24"]["inputs"]["filename_prefix"], "qwen_raw")

    def test_edit_lanczos_upscale_no_ultrasharp_nodes(self):
        wf = build_qwen_workflow(
            image_names=["base.png"],
            prompt="warm lighting",
            seed=7,
            upscale=(2048, 2048),
            upscale_method="lanczos",
        )
        self._assert_all_nodes_mapped(wf)
        self.assertNotIn("41", wf)
        self.assertNotIn("42", wf)
        self.assertIn("43", wf)
        self.assertEqual(wf["43"]["inputs"]["image"], ["22", 0])
        self.assertIn("24", wf)


if __name__ == "__main__":
    unittest.main()
