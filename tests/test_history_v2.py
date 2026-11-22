# -*- coding: utf-8 -*-
"""Tests for fs.core.history (migration, Keep last N + bookmark protection, shared refs, lazy thumbs, orphans)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fs.core import config, history


def _make_png(path: Path, color=(120, 180, 60), size=(64, 64)):
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, color).save(path, format="PNG")


class TestHistoryV2(unittest.TestCase):
    def setUp(self):
        history._MIGRATED_PATH = None
        history._invalidate_cache()

    def test_migration_adds_id_and_bookmarked_with_bak(self):
        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp) / "history"
            hdir.mkdir()
            out1 = hdir / "out" / "img1.png"
            _make_png(out1)
            jsonl = hdir / "history.jsonl"
            jsonl.write_text(
                json.dumps({"ts": "2026-11-20 12:00:00", "tab": "qwen", "prompt": "p1", "params": {}, "out": str(out1)})
                + "\n",
                encoding="utf-8",
            )
            with mock.patch.object(config, "history_dir", return_value=str(hdir)):
                recs = history.ensure_migrated()
                self.assertEqual(len(recs), 1)
                self.assertTrue(recs[0]["id"].startswith("gen_0001_"))
                self.assertFalse(recs[0]["bookmarked"])
                self.assertIsNone(recs[0]["source_gen_id"])
                self.assertTrue((hdir / "history.jsonl.bak").is_file())

    def test_keep_last_n_protects_bookmarked_and_shared_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp) / "history"
            src_img = Path(tmp) / "src.png"
            _make_png(src_img)
            with mock.patch.object(config, "history_dir", return_value=str(hdir)), mock.patch.object(
                config, "history_limit", return_value=0
            ), mock.patch.object(config, "save_format", return_value="png"):
                ids = []
                for i in range(5):
                    rec = history.log_generation("qwen", f"p{i}", {"seed": i}, ref_path=str(src_img), out_path=str(src_img))
                    ids.append(rec["id"])
                # Bookmark the oldest record (ids[0])
                bm = history.toggle_bookmark(ids[0])
                self.assertTrue(bm["bookmarked"])

                # Apply retention Keep last 2 -> keeps ids[0] (bookmarked) + ids[3], ids[4] (2 regular)
                removed = history.apply_retention(2)
                self.assertEqual(removed, 2)
                remaining_ids = [r["id"] for r in history.read_all()]
                self.assertEqual(remaining_ids, [ids[0], ids[3], ids[4]])

    def test_lazy_thumb_and_webp_format_and_orphans(self):
        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp) / "history"
            comfy_out = Path(tmp) / "comfy_out"
            _make_png(comfy_out / "qwen_00001_.png")
            _make_png(comfy_out / "qwen_raw_00001_.png")  # must be skipped!

            with mock.patch.object(config, "history_dir", return_value=str(hdir)), mock.patch.object(
                config, "comfy_output", return_value=str(comfy_out)
            ), mock.patch.object(config, "history_limit", return_value=0), mock.patch.object(
                config, "save_format", return_value="webp"
            ):
                orphans = history.scan_orphans()
                self.assertEqual(len(orphans), 1)
                self.assertEqual(orphans[0]["filename"], "qwen_00001_.png")

                imported = history.import_orphans()
                self.assertEqual(imported, 1)
                # Second scan finds 0
                self.assertEqual(len(history.scan_orphans()), 0)

                recs = history.read_all()
                self.assertEqual(len(recs), 1)
                self.assertTrue(recs[0]["out"].endswith(".webp"))

                thumb = history.get_or_create_thumb(recs[0])
                self.assertIsNotNone(thumb)
                self.assertTrue(thumb.endswith(".webp"))
                self.assertTrue(Path(thumb).is_file())

    def test_scan_orphans_excludes_normal_generations_with_comfy_output_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp) / "history"
            comfy_out = Path(tmp) / "comfy_out"
            normal_file = comfy_out / "qwen_00042_.png"
            orphan_file = comfy_out / "qwen_00043_.png"
            _make_png(normal_file)
            _make_png(orphan_file)

            with mock.patch.object(config, "history_dir", return_value=str(hdir)), mock.patch.object(
                config, "comfy_output", return_value=str(comfy_out)
            ), mock.patch.object(config, "history_limit", return_value=0), mock.patch.object(
                config, "save_format", return_value="png"
            ):
                # Normal generation logged by pipeline.check_and_finish records comfy_output_file
                history.log_generation(
                    tab="qwen",
                    prompt="normal render",
                    params={"seed": 1, "comfy_output_file": "qwen_00042_.png"},
                    out_path=str(normal_file),
                )
                orphans = history.scan_orphans()
                self.assertEqual([o["filename"] for o in orphans], ["qwen_00043_.png"])

    def test_delete_cleans_managed_history_refs_but_preserves_shared_and_external(self):
        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp) / "history"
            ext_ref = Path(tmp) / "external_source.png"
            _make_png(ext_ref)
            with mock.patch.object(config, "history_dir", return_value=str(hdir)), mock.patch.object(
                config, "history_limit", return_value=0
            ), mock.patch.object(config, "save_format", return_value="png"):
                rec = history.log_generation("qwen", "test", {"seed": 7}, ref_path=str(ext_ref), out_path=str(ext_ref))
                managed_ref = Path(rec["ref"])
                self.assertTrue(managed_ref.is_file())
                history.delete_records([rec["id"]])
                # Managed copy inside history/refs/ is cleaned up, external original is untouched
                self.assertFalse(managed_ref.is_file())
                self.assertTrue(ext_ref.is_file())


if __name__ == "__main__":
    unittest.main()
