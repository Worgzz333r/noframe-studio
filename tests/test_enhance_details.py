import threading
import unittest
from unittest.mock import patch

from fs.core import enhancer, pipeline


class TestEnhanceDetails(unittest.TestCase):
    def setUp(self):
        online = patch.object(enhancer.comfy, "check_llm_online", return_value=True)
        online.start()
        self.addCleanup(online.stop)
        api = patch.object(enhancer.comfy, "api")
        self.api = api.start()
        self.addCleanup(api.stop)

    @staticmethod
    def reply(text):
        return {"choices": [{"message": {"content": text}}]}

    def test_bilingual_inscriptions(self):
        for source in ("Додай напис «東京»", 'Add the text "東京"'):
            self.api.side_effect = [self.reply("東京 中文"), self.reply("Print 東京 on the cup")]
            self.assertEqual(enhancer.enhance_prompt(source), "Print 東京 on the cup")
        for source in ("Напиши „Кав’ярня №7“", "Write ‘Кав’ярня №7’"):
            self.api.side_effect = [self.reply("Cafe 7"), self.reply("Print Кав’ярня №7")]
            self.assertEqual(enhancer.enhance_prompt(source), "Print Кав’ярня №7")

    def test_style_and_count_are_free(self):
        self.api.return_value = self.reply("Two vintage cups")
        self.assertEqual(enhancer.enhance_prompt('2 cups in a "retro" style'), "Two vintage cups")

    def test_swapped_attributes_after_expansion(self):
        with patch.object(pipeline.os.path, "isfile", return_value=True):
            source = pipeline.expand_ref_tokens("колір з #ref2, форму з #ref3", ref2_path="b", ref3_path="c")
        correct = "Color from Image 1, shape from Image 2"
        self.api.side_effect = [self.reply("Color from Image 2, shape from Image 1"), self.reply(correct)]
        self.assertEqual(enhancer.enhance_prompt(source), correct)
        self.assertEqual(self.api.call_count, 2)

    def test_auto_enhance_stops_before_submission(self):
        self.api.return_value = self.reply("Print abc 12 cm")
        with patch.object(pipeline.comfy, "submit_prompt") as submit:
            with self.assertRaisesRegex(RuntimeError, "AbC.*2 cm.*Final Prompt"):
                pipeline.prepare_and_submit({"params": {"prompt": 'Write "AbC" at 2 cm', "auto_enhance": True}})
            submit.assert_not_called()
        self.assertEqual(self.api.call_count, 2)

    def test_transport_errors_and_cancel(self):
        for error in (TimeoutError, ConnectionError):
            self.api.side_effect = error
            with self.assertRaises(error):
                enhancer.enhance_prompt("Write «東京»")
        event = threading.Event()
        event.set()
        with self.assertRaises(enhancer.EnhanceCancelledError):
            enhancer.enhance_prompt("Write «東京»", cancel_event=event)
        with patch.object(enhancer.comfy, "check_llm_online", return_value=False):
            with self.assertRaises(enhancer.SidecarOfflineError):
                enhancer.enhance_prompt("Write «東京»")
        self.assertEqual(self.api.call_count, 2)

    def test_units_in_prose_and_on_sign(self):
        self.api.side_effect = [self.reply("Print 3 cm at 3 cm"), self.reply("Print 3 см at 3 cm")]
        self.assertEqual(enhancer.enhance_prompt("Напиши «3 см» на висоті 3 см"), "Print 3 см at 3 cm")
        self.assertEqual(self.api.call_count, 2)

    def test_literal_alias_versus_source(self):
        with patch.object(pipeline.os.path, "isfile", return_value=True):
            source = pipeline.expand_ref_tokens("Напиши «#ref2» на #ref2", ref2_path="b")
        self.assertEqual(source, "Напиши «#ref2» на Image 1")

    def test_source_first(self):
        correct = "Use fabric from Image 2, color from Image 3"
        self.api.side_effect = [self.reply("Use fabric from Image 3 and color palette from Image 2"), self.reply(correct)]
        self.assertEqual(enhancer.enhance_prompt("З Image 2 візьми тканину, з Image 3 колір"), correct)
        self.assertEqual(self.api.call_count, 2)

    def test_trial_languages_and_post_positioned_inscriptions(self):
        for source in (
            "Escribe «東京» en la taza.",
            "Napisz «東京» na kubku.",
            "Schreib «東京» auf die Tasse.",
        ):
            self.api.side_effect = [self.reply("東京 中文"), self.reply("Print 東京 on the cup")]
            self.assertEqual(enhancer.enhance_prompt(source), "Print 東京 on the cup")
        self.api.side_effect = [self.reply("Cafe 7"), self.reply("Print Кав’ярня №7 on the sign")]
        self.assertEqual(
            enhancer.enhance_prompt("«Кав’ярня №7» — напиши на вивісці."),
            "Print Кав’ярня №7 on the sign",
        )
        self.api.side_effect = None
        self.api.return_value = self.reply("Add text OPEN in a vintage look")
        self.assertEqual(
            enhancer.enhance_prompt('Add text "OPEN". Keep the "retro" look.'),
            "Add text OPEN in a vintage look",
        )

    def test_flexible_prose_measurements(self):
        self.api.side_effect = None
        for accepted in ("Width 2.5 cm and 300 pixels", "Width 2.5cm and 300 px"):
            self.api.reset_mock()
            self.api.return_value = self.reply(accepted)
            self.assertEqual(enhancer.enhance_prompt("Ширина 2,5 см і 300 пікселів"), accepted)
            self.assertEqual(self.api.call_count, 1)
        self.api.reset_mock()
        self.api.return_value = self.reply("Width 12.5 cm and 300 px")
        with self.assertRaisesRegex(RuntimeError, "2.5 cm"):
            enhancer.enhance_prompt("Ширина 2,5 см і 300 пікселів")

    def test_refusal_on_retry_not_masked_by_prior_missing(self):
        self.api.side_effect = [
            self.reply("Print something else"),
            self.reply("I cannot assist with that request"),
        ]
        with self.assertRaisesRegex(RuntimeError, "LLM refused this prompt"):
            enhancer.enhance_prompt('Write "AbC"')

    def test_empty_response_not_masked_as_missing_details(self):
        self.api.side_effect = [self.reply(""), self.reply("")]
        with self.assertRaisesRegex(RuntimeError, "empty prompt"):
            enhancer.enhance_prompt('Write "AbC"')

    def test_multilingual_attribute_transfers(self):
        correct = "Color from Image 2, shape from Image 3"
        for source in (
            "Dla kurtki weź kolor z Image 2, a kształt z Image 3.",
            "Nimm für die Jacke die Farbe aus Image 2 und die Form aus Image 3.",
            "Para la chaqueta, toma el color de Image 2 y la forma de Image 3.",
        ):
            self.api.reset_mock()
            self.api.side_effect = [
                self.reply("Color from Image 3, shape from Image 2"),
                self.reply(correct),
            ]
            self.assertEqual(enhancer.enhance_prompt(source), correct)
            self.assertEqual(self.api.call_count, 2)
            sent_text = self.api.call_args_list[0].args[1]["messages"][1]["content"][-1]["text"]
            self.assertIn("color from Image 2, shape from Image 3", sent_text)
            self.assertNotIn("original color", sent_text)

    def test_unlisted_language_multi_ref_hint_does_not_lock_original_color(self):
        import tempfile
        from pathlib import Path
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for name in ("a.png", "b.png", "c.png"):
                p = Path(tmp) / name
                Image.new("RGB", (8, 8), "#ffffff").save(p)
                paths.append(str(p))
            self.api.side_effect = None
            self.api.return_value = self.reply("Apply color from Image 2 and shape from Image 3")
            enhancer.enhance_prompt(
                "Pour la veste, prends la couleur de Image 2 et la forme de Image 3.",
                image_path=paths,
            )
            sent_text = self.api.call_args_list[0].args[1]["messages"][1]["content"][-1]["text"]
            self.assertNotIn("keep the original color", sent_text.lower())

    def test_shape_only_transfer_hints_keep_unrequested_attributes(self):
        self.api.side_effect = None
        self.api.return_value = self.reply("Transfer only the jacket shape from Image 2 to Image 1")
        enhancer.enhance_prompt("Use Image 1 as the base. Transfer only the jacket shape from Image 2.")
        sent_text = self.api.call_args_list[0].args[1]["messages"][1]["content"][-1]["text"]
        self.assertIn("shape from Image 2", sent_text)
        self.assertIn("do not describe unrequested colors or accessories from the reference", sent_text)

    def test_inscriptions_with_punctuation_inside_quotes(self):
        # 1. CJK with exclamation mark must not be rejected as CJK prose
        self.api.side_effect = None
        self.api.return_value = self.reply('{"observed":"cup","prompt":"Print \\"東京!\\" on the white cup"}')
        self.assertEqual(enhancer.enhance_prompt('Write text "東京!" on the cup'), 'Print "東京!" on the white cup')

        # 2. Decimal point inside Cyrillic measurement inscription stays literal
        self.api.return_value = self.reply('{"observed":"ruler","prompt":"Print \\"3.5 см\\" on the wooden ruler"}')
        self.assertEqual(enhancer.enhance_prompt('Напиши "3.5 см" на лінійці'), 'Print "3.5 см" на wooden ruler'.replace("на wooden", "on the wooden"))

        # 3. #ref2.ua inside literal inscription must not be expanded
        with patch.object(pipeline.os.path, "isfile", return_value=True):
            expanded = pipeline.expand_ref_tokens('Напиши "#ref2.ua" на вивісці', image_path="a", ref2_path="b")
        self.assertEqual(expanded, 'Напиши "#ref2.ua" на вивісці')

        # 4. Dropped inscription containing punctuation must trigger retry/error
        self.api.return_value = self.reply('{"observed":"door","prompt":"A wooden door with a blank sign"}')
        with self.assertRaisesRegex(RuntimeError, "OPEN 24/7!"):
            enhancer.enhance_prompt('Add sign "OPEN 24/7!" on the door')

        # 5. Neighboring sentence must not leak inscription intent across period
        spans = list(enhancer.inscription_spans('Write text "A!". Make the "red" hat blue.'))
        self.assertEqual(len(spans), 1)
        self.assertEqual('Write text "A!". Make the "red" hat blue.'[spans[0][0]:spans[0][1]], '"A!"')

    def test_multiref_lighting_preserves_image_refs_and_bumps_retry_temp(self):
        import tempfile
        from pathlib import Path
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for name in ("base.png", "ref2.png"):
                p = Path(tmp) / name
                Image.new("RGB", (8, 8), "#808080").save(p)
                paths.append(str(p))

            seen_temps = []
            seen_hints = []

            def fake_api(_url, body, **_kw):
                seen_temps.append(body.get("temperature"))
                seen_hints.append(body["messages"][1]["content"][-1]["text"])
                if len(seen_temps) == 1:
                    return self.reply('{"observed":"cool room","prompt":"Relight the scene with warm golden light."}')
                return self.reply('{"observed":"cool room","prompt":"Change the lighting in Image 1 to match Image 2."}')

            self.api.side_effect = fake_api
            out = enhancer.enhance_prompt(
                "change the lighting in Image 1 to match the warm mood of Image 2",
                image_path=paths,
                mode="strict",
            )
            self.assertEqual(out, "Change the lighting in Image 1 to match Image 2.")
            self.assertEqual(len(seen_temps), 2)
            self.assertEqual(seen_temps[0], 0.15)
            self.assertGreaterEqual(seen_temps[1], 0.35)
            sys_prompt = self.api.call_args_list[0].args[1]["messages"][0]["content"]
            self.assertIn("Example 2:", sys_prompt)
            self.assertIn("Image 1", sys_prompt)
            self.assertIn("Image 2", sys_prompt)
            self.assertIn("Required image references", seen_hints[0])
            self.assertIn("Image 1, Image 2", seen_hints[0])
            self.assertIn("omitted required exact strings", seen_hints[1])
