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

    def test_import_orphans_respects_history_limit_without_looping(self):
        import os
        import time

        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp) / "history"
            comfy_out = Path(tmp) / "comfy_out"
            now = time.time()
            names = [f"qwen_{i:05d}_.png" for i in range(1, 6)]
            for idx, nm in enumerate(names):
                p = comfy_out / nm
                _make_png(p)
                ts = now - (100 - idx * 10)
                os.utime(p, (ts, ts))

            with mock.patch.object(config, "history_dir", return_value=str(hdir)), mock.patch.object(
                config, "comfy_output", return_value=str(comfy_out)
            ), mock.patch.object(config, "history_limit", return_value=2), mock.patch.object(
                config, "save_format", return_value="png"
            ):
                imported = history.import_orphans()
                self.assertEqual(imported, 2)
                recs = history.read_all()
                self.assertEqual(len(recs), 2)
                imported_sources = [r["params"]["orphan_source"] for r in recs]
                self.assertEqual(imported_sources, ["qwen_00004_.png", "qwen_00005_.png"])
                remaining_orphans = [o["filename"] for o in history.scan_orphans()]
                self.assertEqual(remaining_orphans, ["qwen_00003_.png", "qwen_00002_.png", "qwen_00001_.png"])

    def test_wave3_migration_newline_seq_and_case_insensitive_orphans(self):
        import json
        from fastapi.testclient import TestClient
        from fs.api.app import app

        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp) / "history"
            comfy_out = Path(tmp) / "comfy_out"
            comfy_out.mkdir(parents=True, exist_ok=True)
            img1 = Path(tmp) / "o1.png"
            img2 = Path(tmp) / "o2.png"
            _make_png(img1)
            _make_png(img2)

            history._MIGRATED_PATH = None
            history._invalidate_cache()
            with mock.patch.object(config, "history_dir", return_value=str(hdir)), mock.patch.object(
                config, "comfy_output", return_value=str(comfy_out)
            ), mock.patch.object(config, "history_limit", return_value=0), mock.patch.object(
                config, "save_format", return_value="png"
            ):
                # 1. Empty directory must NOT lock _MIGRATED_PATH
                self.assertEqual(history.ensure_migrated(), [])
                hfile = hdir / "history.jsonl"
                hdir.mkdir(parents=True, exist_ok=True)
                # Write legacy record WITHOUT trailing newline and WITHOUT id/bookmarked
                hfile.write_text(json.dumps({"ts": "2026-01-01", "prompt": "old", "out": ""}), encoding="utf-8")
                migrated = history.ensure_migrated()
                self.assertEqual(len(migrated), 1)
                self.assertTrue(migrated[0]["id"])
                self.assertIn("bookmarked", migrated[0])

                # 2. Simulate missing trailing newline before log_generation
                hfile.write_text(json.dumps(migrated[0]), encoding="utf-8")
                rec_a = history.log_generation("qwen", "missing out", {"seed": 1, "comfy_output_file": "QWEN_00001_.PNG"}, out_path=str(img1))
                rec_b = history.log_generation("qwen", "visible out", {"seed": 2}, out_path=str(img2))
                all_r = history.read_all()
                self.assertEqual(len(all_r), 3)

                # Remove img1's output file on disk so only legacy("") is invisible & rec_a is invisible
                Path(rec_a["out"]).unlink()
                listed = history.list_records()
                detail_b = history.get_record_detail(rec_b["id"])
                self.assertEqual(len(listed["items"]), 1)
                self.assertEqual(detail_b["seq"], listed["items"][0]["seq"])

                # 3. Case-insensitive orphan dedup on Windows
                (comfy_out / "qwen_00001_.png").write_bytes(img2.read_bytes())
                (comfy_out / "qwen_00002_.png").write_bytes(img2.read_bytes())
                orphans = [o["filename"] for o in history.scan_orphans()]
                self.assertEqual(orphans, ["qwen_00002_.png"])

                # 4. /media/history/{id}/out returns 404 (not 500) if read_bytes raises FileNotFoundError
                c = TestClient(app, base_url="http://127.0.0.1:7870")
                with mock.patch.object(Path, "read_bytes", side_effect=FileNotFoundError("gone")):
                    r = c.get(f"/media/history/{rec_b['id']}/out")
                    self.assertEqual(r.status_code, 404)

    def test_commit_before_delete_and_import_orphans_does_not_evict_existing(self):
        import os
        import time

        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp) / "history"
            comfy_out = Path(tmp) / "comfy_out"
            img1 = Path(tmp) / "u1.png"
            img2 = Path(tmp) / "u2.png"
            _make_png(img1)
            _make_png(img2)

            with mock.patch.object(config, "history_dir", return_value=str(hdir)), mock.patch.object(
                config, "comfy_output", return_value=str(comfy_out)
            ), mock.patch.object(config, "history_limit", return_value=0), mock.patch.object(
                config, "save_format", return_value="png"
            ):
                r1 = history.log_generation("qwen", "user 1", {"seed": 1}, out_path=str(img1))
                r2 = history.log_generation("qwen", "user 2", {"seed": 2}, out_path=str(img2))

                # 1. If _rewrite_unlocked fails, delete_records and apply_retention must NOT delete files
                with mock.patch.object(history, "_rewrite_unlocked", side_effect=PermissionError("locked")):
                    with self.assertRaises(PermissionError):
                        history.delete_records([r1["id"]])
                    self.assertTrue(Path(r1["out"]).is_file())

                    with self.assertRaises(PermissionError):
                        history.apply_retention(1)
                    self.assertTrue(Path(r1["out"]).is_file())
                    self.assertTrue(Path(r2["out"]).is_file())

                # 2. import_orphans under history_limit=2 must NOT evict existing user generations r1, r2
                orphan = comfy_out / "qwen_00099_.png"
                _make_png(orphan)
                old_ts = time.time() - 3600
                os.utime(orphan, (old_ts, old_ts))
                with mock.patch.object(config, "history_limit", return_value=2):
                    imported = history.import_orphans()
                self.assertEqual(imported, 0)
                self.assertEqual([r["id"] for r in history.read_all()], [r1["id"], r2["id"]])

    def test_stage2_has_mask_batch_bookmarks_and_reveal_ref_kinds(self):
        from fastapi.testclient import TestClient
        from fs.api import app as app_mod

        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp) / "history"
            out_p = Path(tmp) / "out.png"
            mask_p = Path(tmp) / "mask.png"
            ref2_p = Path(tmp) / "ref2.png"
            ref3_p = Path(tmp) / "ref3.png"
            for p in (out_p, mask_p, ref2_p, ref3_p):
                _make_png(p)

            with (
                mock.patch.object(config, "history_dir", return_value=str(hdir)),
                mock.patch.object(config, "history_limit", return_value=0),
                mock.patch.object(config, "save_format", return_value="png"),
                mock.patch("fs.api.routes_library.subprocess.Popen"),
            ):
                r1 = history.log_generation(
                    "qwen",
                    "with mask and refs",
                    {"seed": 11},
                    out_path=str(out_p),
                    mask_path=str(mask_p),
                    ref_files=[str(ref2_p), str(ref3_p)],
                )
                r2 = history.log_generation("qwen", "plain", {"seed": 22}, out_path=str(out_p))

                listed = history.list_records()
                by_id = {it["id"]: it for it in listed["items"]}
                self.assertTrue(by_id[r1["id"]]["has_mask"])
                self.assertFalse(by_id[r2["id"]]["has_mask"])

                client = TestClient(app_mod.app, base_url="http://127.0.0.1:7870")
                headers = {"Host": "127.0.0.1:7870", "Origin": "http://127.0.0.1:7870"}

                bm_on = client.post(
                    "/api/library/bookmark",
                    json={"ids": [r1["id"], r2["id"]], "bookmarked": True},
                    headers=headers,
                )
                self.assertEqual(bm_on.status_code, 200)
                self.assertEqual(bm_on.json()["updated"], 2)
                self.assertTrue(bm_on.json()["bookmarked"])
                self.assertEqual(history.list_records()["bookmarked_count"], 2)

                bm_off = client.post(
                    "/api/library/bookmark",
                    json={"ids": [r1["id"]], "bookmarked": False},
                    headers=headers,
                )
                self.assertEqual(bm_off.status_code, 200)
                self.assertEqual(bm_off.json()["updated"], 1)
                self.assertEqual(history.list_records()["bookmarked_count"], 1)

                for kind in ("ref2", "ref3"):
                    rv = client.post(f"/api/library/{r1['id']}/reveal?kind={kind}", headers=headers)
                    self.assertEqual(rv.status_code, 200, f"reveal failed for {kind}: {rv.text}")
                    self.assertTrue(rv.json()["ok"])

                # Download uses real file extension (PNG)
                dl_png = client.get(f"/media/history/{r1['id']}/out?download=1&seq=7", headers=headers)
                self.assertEqual(dl_png.status_code, 200)
                self.assertEqual(dl_png.headers.get("content-disposition"), 'attachment; filename="noframe_gen7_out.png"')

                # Download uses real file extension (WebP)
                with mock.patch.object(config, "save_format", return_value="webp"):
                    r_webp = history.log_generation("qwen", "webp test", {"seed": 33}, out_path=str(out_p))
                dl_webp = client.get(f"/media/history/{r_webp['id']}/out?download=1&seq=9", headers=headers)
                self.assertEqual(dl_webp.status_code, 200)
                self.assertEqual(dl_webp.headers.get("content-disposition"), 'attachment; filename="noframe_gen9_out.webp"')
                self.assertEqual(dl_webp.headers.get("content-type"), "image/webp")


if __name__ == "__main__":
    unittest.main()
