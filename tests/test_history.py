"""Сендбокс-тести історії та чистої логіки ( unittest, без реальних даних ).

Запуск: .venv/Scripts/python.exe -m unittest discover tests -v
Патчить шляхи через модуль-власник: працює і до, і після спліту
app_comfy.py на history/comfy_api (резолвить модуль-власник динамічно).
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app_comfy as A  # noqa: E402


def owner(name):
    """Модуль-власник функцій історії (A до спліту, history після)."""
    m = sys.modules.get(name)
    return m if m is not None else A


class HistorySandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.h = owner("history")
        self.h.HISTORY_DIR = self.tmp
        self.h.HISTORY_FILE = os.path.join(self.tmp, "history.jsonl")
        self.h._HIST_CACHE["mtime"] = None
        # comfy-константи для cleanup (після спліту живуть у comfy_api)
        c = owner("comfy_api")
        self.c = c
        self._saved_comfy = (c.COMFY_OUT, c.COMFY_INPUT)
        c.COMFY_OUT = os.path.join(self.tmp, "output")
        c.COMFY_INPUT = os.path.join(self.tmp, "input")
        os.makedirs(c.COMFY_OUT, exist_ok=True)
        os.makedirs(c.COMFY_INPUT, exist_ok=True)
        # cleanup живе у history (до спліту — A) і тримає ВЛАСНІ біндінги
        # COMFY_OUT/INPUT з import — патчити обидва модулі
        self._cleanup_owner = owner("history")
        self._saved_hist_comfy = (self._cleanup_owner.COMFY_OUT,
                                  self._cleanup_owner.COMFY_INPUT)
        self._cleanup_owner.COMFY_OUT = c.COMFY_OUT
        self._cleanup_owner.COMFY_INPUT = c.COMFY_INPUT

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.c.COMFY_OUT, self.c.COMFY_INPUT = self._saved_comfy
        self._cleanup_owner.COMFY_OUT, self._cleanup_owner.COMFY_INPUT = self._saved_hist_comfy

    def mkpng(self, name):
        from PIL import Image
        p = os.path.join(self.tmp, name)
        Image.new("RGB", (48, 48), (120, 40, 40)).save(p)
        return p

    def mkpng_outside(self, name):
        """Файл ПОЗА історією — імітація темп-файла/фото юзера."""
        from PIL import Image
        if not hasattr(self, "outside"):
            self.outside = tempfile.mkdtemp(prefix="fs_outside_")
            self._outside_dir = self.outside
        p = os.path.join(self.outside, name)
        Image.new("RGB", (48, 48), (90, 90, 40)).save(p)
        return p

    def write_recs(self, recs):
        with open(self.h.HISTORY_FILE, "w", encoding="utf-8") as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        self.h._HIST_CACHE["mtime"] = None

    # ---------- кеш ----------

    def test_cache_read_and_reuse(self):
        self.write_recs([{"ts": "t1", "out": None}, {"ts": "t2", "out": None}])
        self.assertEqual(len(self.h._read_history_all()), 2)
        mtime = os.path.getmtime(self.h.HISTORY_FILE)
        self.h._HIST_CACHE["mtime"] = mtime
        self.assertIs(self.h._read_history_all(), self.h._HIST_CACHE["recs"])

    def test_cache_invalidated_after_rewrite(self):
        self.write_recs([{"ts": "t1", "out": None}])
        self.h._rewrite_history([{"ts": "t1", "out": None}, {"ts": "t2", "out": None}])
        self.assertEqual(len(self.h._read_history_all()), 2)

    def test_history_records_reversed_limit(self):
        self.write_recs([{"ts": "a"}, {"ts": "b"}, {"ts": "c"}])
        recs = self.h._history_records(2)
        self.assertEqual([r["ts"] for r in recs], ["c", "b"])

    # ---------- log_generation ----------

    def test_log_generation_copies_files(self):
        photo, mask, ref2, out = (self.mkpng(n) for n in
                                  ("photo.png", "mask.png", "ref2.png", "tmpdl.png"))
        self.h.log_generation("qwen", "p1", {"dn": 1.0}, photo, out, "p1", None,
                              mask_path=mask, ref_files=[ref2])
        rec = self.h._read_history_all()[0]
        self.assertTrue(rec["out"].startswith(self.tmp + os.sep + "out"))
        self.assertTrue(os.path.isfile(rec["out"]))
        self.assertTrue(rec["mask_file"] and os.path.isfile(rec["mask_file"]))
        self.assertTrue(rec["refs_files"] and os.path.isfile(rec["refs_files"][0]))
        self.assertTrue(rec["ref"] and os.path.isfile(rec["ref"]))

    def test_log_generation_without_optional(self):
        self.h.log_generation("qwen", "p", {}, None, None)
        rec = self.h._read_history_all()[0]
        self.assertIsNone(rec["out"])
        self.assertIsNone(rec.get("mask_file"))
        self.assertEqual(rec.get("refs_files"), [])

    # ---------- видалення / очистка ----------

    def test_delete_record_unique_files_removed(self):
        photo, out, raw, mask = (self.mkpng(n) for n in
                                 ("photo.png", "o1.png", "r1.png", "m1.png"))
        rec = {"ts": "2026-11-14 01:00:00", "tab": "qwen", "prompt": "p",
               "params": {}, "ref": photo, "out": out, "raw": raw,
               "mask_file": mask, "refs_files": []}
        self.write_recs([rec])
        self.assertTrue(self.h._delete_record(rec))
        self.assertFalse(os.path.isfile(out))
        self.assertFalse(os.path.isfile(raw))
        self.assertFalse(os.path.isfile(mask))
        # оригінальне фото (ref) не видаляється ніколи
        self.assertTrue(os.path.isfile(photo))
        self.assertEqual(self.h._read_history_all(), [])

    def test_delete_record_shared_file_kept(self):
        shared_out = self.mkpng("shared.png")
        r1 = {"ts": "a", "out": shared_out, "raw": None, "refs_files": []}
        r2 = {"ts": "b", "out": shared_out, "raw": None, "refs_files": []}
        self.write_recs([r1, r2])
        self.assertTrue(self.h._delete_record(r1))
        self.assertTrue(os.path.isfile(shared_out))  # його ще показує r2
        self.assertEqual(len(self.h._read_history_all()), 1)

    def test_delete_record_missing(self):
        self.assertFalse(self.h._delete_record({"ts": "x", "out": "y"}))

    def test_clear_history_keeps_refs(self):
        photo, out, mask = self.mkpng("photo.png"), self.mkpng("o.png"), self.mkpng("m.png")
        self.write_recs([{"ts": "t", "tab": "qwen", "prompt": "p", "params": {},
                          "ref": photo, "out": out, "raw": None,
                          "mask_file": mask, "refs_files": []}])
        self.h._clear_history()
        self.assertEqual(self.h._read_history_all(), [])
        self.assertTrue(os.path.isfile(photo))   # ref лишається
        self.assertFalse(os.path.isfile(out))
        self.assertFalse(os.path.isfile(mask))

    # ---------- міграція темп-файлів ----------

    def test_migrate_moves_temp_out(self):
        old_out = self.mkpng_outside("tmpdl.png")  # поза HISTORY_DIR
        self.write_recs([{"ts": "2026-11-14 01:00:00", "tab": "qwen",
                          "prompt": "p", "params": {}, "ref": None,
                          "out": old_out, "raw": None}])
        self.h._migrate_history_files()
        rec = self.h._read_history_all()[0]
        self.assertTrue(rec["out"].startswith(self.tmp + os.sep + "out"))
        self.assertTrue(os.path.isfile(rec["out"]))

    def test_migrate_skips_history_paths(self):
        target = self.mkpng("already.png")  # всередині HISTORY_DIR
        outside = self.mkpng_outside("other.png")
        self.write_recs([{"ts": "t1", "tab": "qwen", "prompt": "p", "params": {},
                          "ref": None, "out": target, "raw": None},
                         {"ts": "t2", "tab": "qwen", "prompt": "p", "params": {},
                          "ref": None, "out": outside, "raw": None}])
        self.h._migrate_history_files()
        recs = self.h._read_history_all()
        self.assertEqual(recs[0]["out"], target)  # всередині — не чіплено
        self.assertTrue(recs[1]["out"].startswith(self.tmp + os.sep + "out"))

    # ---------- cleanup_old_files ----------

    def test_cleanup_removes_old_files(self):
        c = self.c
        old = self.mkpng("old.png")
        new = self.mkpng("new.png")
        old_ts = time.time() - (self._cleanup_owner.FS_HISTORY_DAYS + 2) * 86400
        dst_old = os.path.join(c.COMFY_OUT, "old.png")
        shutil.copyfile(old, dst_old)
        os.utime(dst_old, (old_ts, old_ts))
        old_edit = os.path.join(c.COMFY_INPUT, "edit_old.png")
        shutil.copyfile(new, old_edit)
        os.utime(old_edit, (old_ts, old_ts))
        dst_new = os.path.join(c.COMFY_OUT, "new.png")
        shutil.copyfile(new, dst_new)
        self._cleanup_owner.cleanup_old_files()
        self.assertFalse(os.path.isfile(dst_old))
        self.assertFalse(os.path.isfile(old_edit))
        self.assertTrue(os.path.isfile(dst_new))

    # ---------- чиста логіка ----------

    def test_visible_records_filters_missing(self):
        out_ok = self.mkpng("ok.png")
        self.write_recs([{"ts": "a", "out": out_ok, "raw": None},
                         {"ts": "b", "out": os.path.join(self.tmp, "gone.png"),
                          "raw": None}])
        recs = self.h._visible_records()
        self.assertEqual([r["ts"] for r in recs], ["a"])

    def test_gallery_value(self):
        recs = [{"out": "p1.png", "ts": "t1", "tab": "qwen"}]
        self.assertEqual(self.h._gallery_value(recs), [("p1.png", "t1 · qwen")])

    def test_fit_size(self):
        from PIL import Image
        def mk(w, h):
            p = os.path.join(self.tmp, f"sz{w}x{h}.png")
            Image.new("RGB", (w, h), (10, 10, 10)).save(p)
            return p
        self.assertEqual(A.fit_size(mk(1920, 1080), max_side=1024), (1024, 576))
        self.assertEqual(A.fit_size(mk(512, 640), max_side=1024), (512, 640))
        w, h = A.fit_size(mk(736, 1308), max_side=768)
        self.assertEqual((w // 16) * 16, w)

    def test_thumb_cache_hit(self):
        p = self.mkpng("thumb.png")
        b1 = A._thumb_b64(p)
        self.assertTrue(b1.startswith("data:image/jpeg"))
        self.assertIn((p, os.path.getmtime(p), 300), A._THUMB_CACHE)
        self.assertEqual(A._thumb_b64(p), b1)

    def test_file_url(self):
        p = self.mkpng("u.png")
        url = A._file_url(p)
        self.assertTrue(url.startswith("/gradio_api/file="))
        self.assertIsNone(A._file_url(os.path.join(self.tmp, "nope.png")))

    def test_details_html_clickable(self):
        p = self.mkpng("d.png")
        html = A._details_html({"ts": "t", "tab": "qwen", "prompt": "",
                                "params": {"dn": 1.0}, "ref": p, "out": p, "raw": None})
        self.assertIn("fsShowFull", html)
        self.assertIn("cursor:zoom-in", html)
        self.assertIn("dn", html)


if __name__ == "__main__":
    unittest.main()
