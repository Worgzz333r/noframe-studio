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
    build_flux2_klein_workflow,
    build_qwen_workflow,
    build_workflow,
    build_zimage_turbo_workflow,
    fit_dimensions,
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
            height=1024,
            denoise=0.75,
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
        self.assertEqual(wf["21"]["inputs"]["denoise"], 1.0)
        self.assertEqual(wf["21"]["inputs"]["latent_image"], ["20", 2])
        self.assertNotIn("60", wf)
        self.assertEqual(wf["23"]["inputs"]["images"], ["22", 0])

    def test_t2i_non_square_qwen_latent_upscale(self):
        wf = build_qwen_workflow(
            image_names=[],
            prompt="wide cinematic landscape",
            seed=123,
            steps=20,
            width=1184,
            height=896,
        )
        self._assert_all_nodes_mapped(wf)
        self.assertEqual(wf["20"]["inputs"]["resolution"], 1184)
        self.assertIn("60", wf)
        self.assertEqual(wf["60"]["class_type"], "LatentUpscale")
        self.assertEqual(wf["60"]["inputs"]["samples"], ["20", 2])
        self.assertEqual(wf["60"]["inputs"]["upscale_method"], "nearest-exact")
        self.assertEqual(wf["60"]["inputs"]["width"], 592)
        self.assertEqual(wf["60"]["inputs"]["height"], 448)
        self.assertEqual(wf["60"]["inputs"]["crop"], "disabled")
        self.assertEqual(wf["21"]["inputs"]["latent_image"], ["60", 0])

    def test_non_square_flux2_and_zimage_t2i(self):
        wf_flux = build_flux2_klein_workflow(
            image_names=[],
            prompt="wide coupe",
            seed=1,
            width=1376,
            height=768,
        )
        self._assert_all_nodes_mapped(wf_flux)
        self.assertEqual(wf_flux["60"]["inputs"]["width"], 1376)
        self.assertEqual(wf_flux["60"]["inputs"]["height"], 768)
        self.assertEqual(wf_flux["61"]["inputs"]["width"], 1376)
        self.assertEqual(wf_flux["61"]["inputs"]["height"], 768)

        wf_zi = build_zimage_turbo_workflow(
            image_names=[],
            prompt="poster",
            seed=2,
            width=896,
            height=1152,
        )
        self._assert_all_nodes_mapped(wf_zi)
        self.assertEqual(wf_zi["60"]["inputs"]["width"], 896)
        self.assertEqual(wf_zi["60"]["inputs"]["height"], 1152)

    def test_edit_multiref_lora_mask_ultrasharp_golden(self):
        wf = build_qwen_workflow(
            image_names=["base.png", "ref2.png", "ref3.png"],
            prompt="replace jacket with red coat",
            seed=12345,
            steps=25,
            cfg_scale=3.0,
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
        # LoRA + QwenImage21Cache int8 chain
        self.assertEqual(wf["3b"]["class_type"], "LoraLoaderModelOnly")
        self.assertEqual(wf["3b"]["inputs"]["lora_name"], "style_v1.safetensors")
        self.assertEqual(wf["3b"]["inputs"]["strength_model"], 0.7)
        self.assertEqual(wf["4"]["class_type"], "QwenImage21Cache")
        self.assertEqual(wf["4"]["inputs"]["model"], ["3b", 0])
        self.assertEqual(wf["4"]["inputs"]["device"], "auto")
        self.assertEqual(wf["4"]["inputs"]["dtype"], "int8")
        # Multi-ref encoding via native TextEncodeQwenImage21
        self.assertEqual(wf["20"]["class_type"], "TextEncodeQwenImage21")
        self.assertEqual(wf["20"]["inputs"]["resolution"], 0)
        self.assertEqual(wf["20"]["inputs"]["images.image_1"], ["15", 0])
        self.assertEqual(wf["20"]["inputs"]["images.image_2"], ["16", 0])
        self.assertEqual(wf["20"]["inputs"]["images.image_3"], ["17", 0])
        self.assertEqual(wf["20"]["inputs"]["negative_prompt"], "distorted")
        self.assertNotIn("26", wf)
        self.assertEqual(wf["21"]["inputs"]["positive"], ["20", 0])
        self.assertEqual(wf["21"]["inputs"]["negative"], ["20", 1])
        self.assertEqual(wf["21"]["inputs"]["cfg"], 3.0)
        # Mask pixel composite at full upscale resolution onto untouched original ["10", 0]
        self.assertNotIn("37", wf)
        self.assertNotIn("38", wf)
        self.assertEqual(wf["31"]["inputs"]["upscale_method"], "bilinear")
        self.assertEqual(wf["31"]["inputs"]["width"], 1792)
        self.assertEqual(wf["31"]["inputs"]["height"], 2048)
        self.assertEqual(wf["21"]["inputs"]["model"], ["4", 0])
        self.assertEqual(wf["21"]["inputs"]["latent_image"], ["25", 0])
        self.assertIn("40", wf)
        self.assertEqual(wf["40"]["class_type"], "ImageCompositeMasked")
        self.assertEqual(wf["40"]["inputs"]["destination"], ["10", 0])
        self.assertEqual(wf["40"]["inputs"]["source"], ["43", 0])
        # Upscale UltraSharp model output first + raw save
        self.assertEqual(wf["41"]["inputs"]["model_name"], "4x-UltraSharp.pth")
        self.assertEqual(wf["42"]["inputs"]["image"], ["22", 0])
        self.assertEqual(wf["43"]["inputs"]["width"], 1792)
        self.assertEqual(wf["43"]["inputs"]["height"], 2048)
        self.assertEqual(wf["23"]["inputs"]["images"], ["40", 0])
        self.assertEqual(wf["24"]["inputs"]["images"], ["22", 0])
        self.assertEqual(wf["24"]["inputs"]["filename_prefix"], "qwen_raw")

    def test_edit_masked_without_upscale_composites_at_render_size(self):
        wf = build_qwen_workflow(
            image_names=["base.png"],
            prompt="change top",
            seed=11,
            width=896,
            height=1024,
            mask_name="mask.png",
            upscale=None,
        )
        self._assert_all_nodes_mapped(wf)
        self.assertNotIn("43", wf)
        self.assertNotIn("24", wf)
        self.assertEqual(wf["31"]["inputs"]["width"], 896)
        self.assertEqual(wf["31"]["inputs"]["height"], 1024)
        self.assertEqual(wf["40"]["inputs"]["destination"], ["15", 0])
        self.assertEqual(wf["40"]["inputs"]["source"], ["22", 0])
        self.assertEqual(wf["23"]["inputs"]["images"], ["40", 0])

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

    def test_edit_denoise_full_skips_vae_encode_and_preserves_ref_aspect(self):
        wf = build_qwen_workflow(
            image_names=["base.png", "ref2.png"],
            prompt="apply outfit",
            seed=99,
            width=1376,
            height=768,
            denoise=1.0,
            ref_sizes=[(1376, 768), (768, 1344)],
        )
        self._assert_all_nodes_mapped(wf)
        self.assertNotIn("25", wf)
        self.assertEqual(wf["21"]["inputs"]["latent_image"], ["20", 2])
        self.assertEqual(wf["15"]["inputs"]["width"], 1376)
        self.assertEqual(wf["15"]["inputs"]["height"], 768)
        self.assertEqual(wf["16"]["inputs"]["width"], 768)
        self.assertEqual(wf["16"]["inputs"]["height"], 1344)

    def test_fit_dimensions_area_presets_and_multiples_of_32(self):
        # 16:9 high-res image (2560x1429) across all 5 presets
        self.assertEqual(fit_dimensions(2560, 1429, "768"), (1024, 576))
        self.assertEqual(fit_dimensions(2560, 1429, "1024"), (1376, 768))
        self.assertEqual(fit_dimensions(2560, 1429, "auto"), (1376, 768))
        self.assertEqual(fit_dimensions(2560, 1429, "1280"), (1728, 960))
        self.assertEqual(fit_dimensions(2560, 1429, "1536"), (2048, 1152))
        self.assertEqual(fit_dimensions(2560, 1429, "original"), (2048, 1152))
        # Small image never upscales beyond source scale
        self.assertEqual(fit_dimensions(800, 600, "1536"), (800, 608))
        # t2i fallback (0x0)
        self.assertEqual(fit_dimensions(0, 0, "1024"), (1024, 1024))
        self.assertEqual(fit_dimensions(0, 0, "original"), (1024, 1024))
        self.assertEqual(fit_dimensions(0, 0, "1280"), (1280, 1280))
        for res in ("768", "1024", "1280", "1536", "original"):
            w, h = fit_dimensions(2560, 1429, res)
            self.assertEqual(w % 32, 0)
            self.assertEqual(h % 32, 0)
        # Extreme aspect ratio must still cap max side to <= 2048
        w_pan, h_pan = fit_dimensions(4000, 300, "1024")
        self.assertLessEqual(max(w_pan, h_pan), 2048)

    def test_flux2_klein_t2i_and_edit_workflows_golden(self):
        wf_t2i = build_workflow(
            "flux2_klein",
            image_names=[],
            prompt="minimalist studio portrait",
            seed=7,
            steps=4,
            cfg_scale=1.0,
            width=1024,
            height=1024,
            unet_name="flux-2-klein-4b-nvfp4.safetensors",
            clip_name="qwen_3_4b_fp8_mixed.safetensors",
            vae_name="flux2-vae.safetensors",
        )
        self._assert_all_nodes_mapped(wf_t2i)
        self.assertEqual(wf_t2i["1"]["class_type"], "CLIPLoader")
        self.assertEqual(wf_t2i["1"]["inputs"]["type"], "flux2")
        self.assertEqual(wf_t2i["2"]["inputs"]["vae_name"], "flux2-vae.safetensors")
        self.assertEqual(wf_t2i["20n"]["class_type"], "ConditioningZeroOut")
        self.assertEqual(wf_t2i["60"]["class_type"], "EmptyFlux2LatentImage")
        self.assertEqual(wf_t2i["61"]["class_type"], "Flux2Scheduler")
        self.assertEqual(wf_t2i["21"]["class_type"], "SamplerCustomAdvanced")
        self.assertEqual(wf_t2i["23"]["inputs"]["images"], ["22", 0])
        self.assertNotIn("24", wf_t2i)

        wf_edit = build_flux2_klein_workflow(
            image_names=["base.png", "ref2.png", "ref3.png"],
            prompt="change jacket to green",
            seed=99,
            steps=4,
            cfg_scale=2.0,
            width=896,
            height=1024,
            lora="flux_style.safetensors",
            lora_strength=0.6,
            upscale=(1792, 2048),
            upscale_method="ultrasharp",
            negative_prompt="blurry",
            ref_sizes=[(896, 1024), (768, 768), (512, 768)],
        )
        self._assert_all_nodes_mapped(wf_edit)
        self.assertEqual(wf_edit["3b"]["class_type"], "LoraLoaderModelOnly")
        self.assertEqual(wf_edit["20n"]["class_type"], "CLIPTextEncode")
        self.assertEqual(wf_edit["50"]["class_type"], "ReferenceLatent")
        self.assertEqual(wf_edit["52"]["class_type"], "ReferenceLatent")
        self.assertEqual(wf_edit["55"]["class_type"], "ReferenceLatent")
        self.assertEqual(wf_edit["64"]["inputs"]["model"], ["3b", 0])
        self.assertEqual(wf_edit["64"]["inputs"]["positive"], ["52", 0])
        self.assertEqual(wf_edit["64"]["inputs"]["negative"], ["55", 0])
        self.assertEqual(wf_edit["41"]["class_type"], "UpscaleModelLoader")
        self.assertEqual(wf_edit["23"]["inputs"]["images"], ["43", 0])
        self.assertEqual(wf_edit["24"]["inputs"]["images"], ["22", 0])

    def test_zimage_turbo_workflow_golden_and_dispatcher(self):
        wf = build_workflow(
            "z_image_turbo",
            image_names=["ignored.png"],
            prompt="Кав'ярня №7",
            seed=1001,
            steps=8,
            cfg_scale=1.0,
            width=1024,
            height=1024,
            lora="zi_lora.safetensors",
            lora_strength=0.8,
            unet_name="z_image_turbo_int8_convrot.safetensors",
            clip_name="qwen_3_4b_fp8_mixed.safetensors",
            vae_name="ae.safetensors",
        )
        self._assert_all_nodes_mapped(wf)
        self.assertEqual(wf["1"]["inputs"]["type"], "lumina2")
        self.assertEqual(wf["2"]["inputs"]["vae_name"], "ae.safetensors")
        self.assertEqual(wf["3b"]["class_type"], "LoraLoaderModelOnly")
        self.assertEqual(wf["4"]["class_type"], "ModelSamplingAuraFlow")
        self.assertEqual(wf["4"]["inputs"]["model"], ["3b", 0])
        self.assertEqual(wf["4"]["inputs"]["shift"], 3.0)
        self.assertEqual(wf["60"]["class_type"], "EmptySD3LatentImage")
        self.assertEqual(wf["21"]["inputs"]["sampler_name"], "res_multistep")
        self.assertEqual(wf["21"]["inputs"]["scheduler"], "simple")
        self.assertEqual(wf["21"]["inputs"]["denoise"], 1.0)
        self.assertNotIn("10", wf)
        self.assertEqual(wf["23"]["inputs"]["images"], ["22", 0])

        with self.assertRaises(ValueError):
            build_workflow("unknown_family", image_names=[], prompt="x", seed=1)


if __name__ == "__main__":
    unittest.main()
