"""Prompt text must survive catalog matches, with and without the enhancer."""
import unittest
from unittest.mock import patch

from fs.core import pipeline


class TestPromptIntegrity(unittest.TestCase):
    def test_regeneration_preserves_base_and_rendered_text_after_catalog_change(self):
        record = {"id": "g", "prompt": "coat, soft light", "params": {"base_prompt": "coat", "pill_ids": ["light"]}}
        with (
            patch.object(pipeline.history_core, "get_record", return_value=record),
            patch.object(pipeline.pills_mod, "load", return_value=[{"id": "light", "text": "hard light"}]),
            patch.object(pipeline.comfy, "build_qwen_workflow") as workflow,
            patch.object(pipeline.comfy, "submit_prompt", return_value={"prompt_id": "test"}),
        ):
            params, files = pipeline.build_regenerate_spec("g")
            ctx = pipeline.prepare_and_submit({"params": params, "files": files})
        self.assertEqual(workflow.call_args.kwargs["prompt"], "coat, soft light")
        self.assertEqual(ctx["log"]["base_prompt"], "coat")

    def setUp(self):
        pills = [{"id": "color", "text": "blue scarf"}, {"id": "light", "text": "soft light"}]
        sliders = [{"id": "size", "default": 0, "steps": {"1": "large coat"}, "lock": "keep pose"}]
        for module, entries in ((pipeline.pills_mod, pills), (pipeline.sliders_mod, sliders)):
            loader = patch.object(module, "load", return_value=entries)
            loader.start()
            self.addCleanup(loader.stop)

    def test_generate_preserves_manual_clauses(self):
        with (
            patch.object(pipeline.comfy, "build_qwen_workflow") as workflow,
            patch.object(pipeline.comfy, "submit_prompt", return_value={"prompt_id": "test"}),
            patch.object(pipeline.enhancer, "enhance_prompt") as enhance,
        ):
            for field in ("prompt", "final_prompt"):
                for text in ("blue scarf", "large coat, blue scarf, keep pose"):
                    with self.subTest(field=field, text=text):
                        params = {field: text, "auto_enhance": field == "final_prompt"}
                        ctx = pipeline.prepare_and_submit({"params": params})
                        self.assertEqual(workflow.call_args.kwargs["prompt"], text)
                        self.assertEqual(ctx["log"]["base_prompt"], text)
            enhance.assert_not_called()

    def test_enhance_preserves_matches_and_appends_once(self):
        meta = {}
        text = "large coat, blue scarf"
        with patch.object(pipeline.enhancer, "enhance_prompt", return_value=text) as enhance:
            result = pipeline.enhance_edit_prompt(
                prompt="ignored", final_prompt=text, pill_ids=["color", "light"], meta_out=meta
            )
        self.assertEqual(enhance.call_args.args[0], text)
        self.assertEqual(meta["base_prompt"], text)
        self.assertEqual(result, "large coat, blue scarf, soft light")

    def test_auto_enhance_preserves_input_and_output(self):
        with (
            patch.object(pipeline.comfy, "build_qwen_workflow") as workflow,
            patch.object(pipeline.comfy, "submit_prompt", return_value={"prompt_id": "test"}),
            patch.object(pipeline.enhancer, "enhance_prompt", return_value="large coat, blue scarf") as enhance,
        ):
            pipeline.prepare_and_submit({"params": {"prompt": "red coat, blue scarf", "auto_enhance": True}})
        self.assertEqual(enhance.call_args.args[0], "red coat, blue scarf")
        self.assertEqual(workflow.call_args.kwargs["prompt"], "large coat, blue scarf")

    def test_generate_keeps_final_prompt_precedence_with_empty_base(self):
        with (
            patch.object(pipeline.comfy, "build_qwen_workflow") as workflow,
            patch.object(pipeline.comfy, "submit_prompt", return_value={"prompt_id": "test"}),
            patch.object(pipeline.enhancer, "enhance_prompt") as enhance,
        ):
            ctx = pipeline.prepare_and_submit({"params": {
                "prompt": "ignore this instruction",
                "final_prompt": "soft light",
                "base_prompt": "",
                "pills": ["light"],
                "auto_enhance": True,
            }})
        enhance.assert_not_called()
        self.assertEqual(workflow.call_args.kwargs["prompt"], "soft light")
        self.assertEqual(ctx["log"]["base_prompt"], "")
