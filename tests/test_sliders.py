"""Тести дата-шару повзунків (sliders.py). Ізольовано в tempfile —
sliders.json проєкту не чіпається. Запуск: .venv/Scripts/python -X utf8 -m
unittest discover -s tests (разом з усім набором)."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sliders  # noqa: E402


def _preset_only(data):
    """Імпорт без пресету: пресет у файлі після load() — фільтруємо для
    перевірок CRUD, що починаються з чистого списку."""
    return [s for s in data if s["label"] != "Розмір грудей"]


class SlidersTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.object(sliders, "SLIDERS_FILE",
                                    os.path.join(self.dir, "sliders.json"))
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- load/save (seed-пресет) ---
    def test_load_missing_seeds_preset(self):
        sl = sliders.load()
        self.assertEqual(len(sl), 1)
        self.assertEqual(sl[0]["label"], "Розмір грудей")
        self.assertTrue(os.path.isfile(sliders.SLIDERS_FILE))
        # повторне читання не дублює пресет
        self.assertEqual(len(sliders.load()), 1)

    def test_preset_shape(self):
        sl = sliders.load()[0]
        self.assertEqual((sl["min"], sl["max"], sl["step"], sl["default"]),
                         (-2.0, 2.0, 1.0, 0.0))
        self.assertEqual(set(sl["steps"]),
                         {sliders._key(k) for k in sliders.BSIZE_SNIPPETS})
        self.assertEqual(sl["steps"]["2"], "noticeably larger breasts")
        self.assertTrue(sl["lock"])
        self.assertTrue(sl["uc"])

    def test_roundtrip(self):
        saved = sliders.add(sliders.add([], "Вологість", min=0, max=2, step=1,
                                        default=0,
                                        steps={"1": "damp skin sheen"}),
                            "Сяйво", min=0, max=3, step=1)
        sliders.save(saved)
        self.assertEqual(sliders.load(), saved)

    def test_load_corrupt_bak_and_reseed(self):
        with open(sliders.SLIDERS_FILE, "w", encoding="utf-8") as f:
            f.write("{битий json")
        sl = sliders.load()
        self.assertEqual(len(sl), 1)  # пресет повернувся
        self.assertTrue(os.path.isfile(sliders.SLIDERS_FILE + ".bak"))
        with open(sliders.SLIDERS_FILE + ".bak", encoding="utf-8") as f:
            self.assertEqual(f.read(), "{битий json")

    def test_load_not_a_list_reseeds(self):
        with open(sliders.SLIDERS_FILE, "w", encoding="utf-8") as f:
            json.dump({"label": "x"}, f)
        self.assertEqual(len(sliders.load()), 1)

    # --- sanitize ---
    def test_sanitize_drops_garbage(self):
        raw = ["сміття", {"label": ""}, {"label": "Без шкали"},
               {"label": "Ок", "min": 0, "max": 2, "step": 1, "junk": 1},
               {"label": "Крок", "min": 0, "max": 2, "step": 0},
               {"label": "Назад", "min": 3, "max": 1, "step": 1}]
        out = sliders.sanitize(raw)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["label"], "Ок")
        self.assertNotIn("junk", out[0])

    def test_sanitize_caps_steps(self):
        # 0..2 кроком 0.25 = 9 сходинок — ок; кроком 0.1 = 21 — дроп
        ok = sliders.sanitize([{"label": "Ок", "min": 0, "max": 2, "step": 0.25}])
        self.assertEqual(len(ok), 1)
        bad = sliders.sanitize([{"label": "Дрібно", "min": 0, "max": 2, "step": 0.1}])
        self.assertEqual(bad, [])

    def test_sanitize_drops_off_scale_steps_and_snaps_default(self):
        out = sliders.sanitize([{"label": "Сл", "min": 0, "max": 2, "step": 1,
                                 "default": 5,
                                 "steps": {"1": "текст", "9": "поза шкалою",
                                           "0": ""}}])
        self.assertEqual(out[0]["steps"], {"1": "текст"})
        self.assertEqual(out[0]["default"], 2)  # прилип до найближчої сходинки

    def test_sanitize_cap(self):
        raw = [{"label": f"С{i}", "min": 0, "max": 2, "step": 1}
               for i in range(40)]
        self.assertEqual(len(sliders.sanitize(raw)), sliders.SLIDER_POOL_SIZE)

    # --- add ---
    def test_add_and_fields(self):
        out = sliders.add([], "Вологість", tip="опис", cat="Шкіра", min=0,
                          max=2, step=1, default=1,
                          steps={"1": "damp", "2": "wet"}, lock="lock phrase")
        self.assertEqual(len(out), 1)
        sl = out[0]
        self.assertTrue(sl["id"].startswith("s"))
        self.assertEqual((sl["label"], sl["tip"], sl["cat"], sl["lock"]),
                         ("Вологість", "опис", "Шкіра", "lock phrase"))
        self.assertEqual(sl["default"], 1.0)
        self.assertFalse(sl["hidden"])

    def test_add_default_snaps(self):
        out = sliders.add([], "Сл", min=0, max=2, step=1, default=1.7)
        self.assertEqual(out[0]["default"], 2.0)

    def test_add_bad_scale_rejected(self):
        with self.assertRaises(ValueError):
            sliders.add([], "Зворотний", min=3, max=1, step=1)
        with self.assertRaises(ValueError):
            sliders.add([], "Нуль крок", min=0, max=2, step=0)
        with self.assertRaises(ValueError):
            sliders.add([], "Дрібно", min=0, max=2, step=0.1)

    def test_add_bad_number_rejected(self):
        with self.assertRaises(ValueError):
            sliders.add([], "Сл", min=None, max=2, step=1)

    def test_add_empty_label_rejected(self):
        with self.assertRaises(ValueError):
            sliders.add([], "  ", min=0, max=2, step=1)

    def test_add_cap(self):
        out = []
        for i in range(sliders.SLIDER_POOL_SIZE):
            out = sliders.add(out, f"С{i}", min=0, max=2, step=1)
        with self.assertRaises(ValueError):
            sliders.add(out, "Зайвий", min=0, max=2, step=1)

    # --- update / delete / hidden ---
    def test_update_partial(self):
        base = sliders.add([], "Сл", min=0, max=2, step=1, cat="Старе")
        sid = base[0]["id"]
        out = sliders.update(base, sid, cat="Нове")
        self.assertEqual(out[0]["cat"], "Нове")
        self.assertEqual(out[0]["label"], "Сл")
        with self.assertRaises(ValueError):
            sliders.update(base, "нема-такого", label="x")

    def test_update_scale_requires_all_three(self):
        base = sliders.add([], "Сл", min=0, max=2, step=1)
        with self.assertRaises(ValueError):
            sliders.update(base, base[0]["id"], max=4)

    def test_delete(self):
        base = sliders.add(sliders.add([], "А", min=0, max=2, step=1),
                           "Б", min=0, max=2, step=1)
        out = sliders.delete(base, base[0]["id"])
        self.assertEqual([s["label"] for s in out], ["Б"])
        with self.assertRaises(ValueError):
            sliders.delete(out, "нема-такого")

    def test_hidden_visible(self):
        base = sliders.add([], "Сл", min=0, max=2, step=1)
        sid = base[0]["id"]
        out = sliders.set_hidden(base, sid, True)
        self.assertEqual(sliders.visible(out), [])
        self.assertEqual(len(sliders.visible(sliders.set_hidden(out, sid, False))), 1)

    # --- active_sliders / scale_vals / _key ---
    def test_key(self):
        self.assertEqual(sliders._key(-2.0), "-2")
        self.assertEqual(sliders._key(0.5), "0.5")
        self.assertEqual(sliders._key(1), "1")

    def test_scale_vals(self):
        self.assertEqual(sliders.scale_vals({"min": -2, "max": 2, "step": 1}),
                         [-2.0, -1.0, 0.0, 1.0, 2.0])
        self.assertEqual(sliders.scale_vals({"min": 2, "max": 2, "step": 1}), [])
        self.assertEqual(sliders.scale_vals({"min": 0, "max": 2, "step": 0}), [])

    def test_active_skips_default_and_off_scale(self):
        sl = sliders.add([], "Сл", min=0, max=2, step=1, default=0,
                         steps={"1": "one", "2": "two"})[0]
        # дефолт → нічого
        self.assertEqual(sliders.active_sliders([sl], [0.0]), [])
        # поза шкалою → нічого
        self.assertEqual(sliders.active_sliders([sl], [1.3]), [])
        # сміття → нічого
        self.assertEqual(sliders.active_sliders([sl], [None]), [])
        # валідне ≠ дефолту → пара
        act = sliders.active_sliders([sl], [2.0])
        self.assertEqual([(s["id"], v) for s, v in act], [(sl["id"], 2.0)])

    # --- slots_view ---
    def test_slots_view_full_pool(self):
        cur = sliders.load()  # 1 пресет
        plan = sliders.slots_view(cur)
        self.assertEqual(len(plan), sliders.SLIDER_POOL_SIZE)
        self.assertTrue(plan[0]["visible"])
        self.assertEqual(plan[0]["label"], "Розмір грудей")
        self.assertFalse(plan[1]["visible"])
        self.assertEqual(plan[1]["min"], -2)  # безпечні дефолти порожніх слотів

    def test_slots_view_respects_hidden(self):
        base = sliders.add([], "Схований", min=0, max=2, step=1, hidden=True)
        plan = sliders.slots_view(base)
        self.assertFalse(plan[0]["visible"])


if __name__ == "__main__":
    unittest.main()

