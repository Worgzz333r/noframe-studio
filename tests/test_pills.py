"""Тести дата-шару пігулок (pills.py). Ізольовано в tempfile — pills.json
проєкту не чіпається. Запуск: .venv/Scripts/python -I -X utf8 -m unittest
discover -s tests (разом з усім набором)."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pills  # noqa: E402


class PillsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.object(pills, "PILLS_FILE",
                                    os.path.join(self.dir, "pills.json"))
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- load/save ---
    def test_load_missing_empty(self):
        self.assertEqual(pills.load(), [])

    def test_roundtrip(self):
        saved = pills.add(pills.add([], "Плівка", "35mm film photo", tip="зерно",
                                    cat="Стиль", group="стиль-зйомки"),
                          "Волога", "damp skin sheen")
        pills.save(saved)
        loaded = pills.load()
        self.assertEqual(loaded, saved)
        self.assertEqual(loaded[0]["tip"], "зерно")

    def test_load_corrupt_bak(self):
        with open(pills.PILLS_FILE, "w", encoding="utf-8") as f:
            f.write("{битий json")
        self.assertEqual(pills.load(), [])
        self.assertTrue(os.path.isfile(pills.PILLS_FILE + ".bak"))
        with open(pills.PILLS_FILE + ".bak", encoding="utf-8") as f:
            self.assertEqual(f.read(), "{битий json")

    def test_load_not_a_list(self):
        with open(pills.PILLS_FILE, "w", encoding="utf-8") as f:
            json.dump({"label": "x"}, f)
        self.assertEqual(pills.load(), [])

    # --- sanitize ---
    def test_sanitize_drops_garbage(self):
        raw = ["сміття", {"label": "", "text": "x"}, {"label": "ok", "text": ""},
               {"label": "Ок", "text": "snip", "id": "dup", "junk": 1},
               {"label": "Два", "text": "snip2", "id": "dup"}]
        out = pills.sanitize(raw)
        self.assertEqual(len(out), 2)
        self.assertNotEqual(out[0]["id"], out[1]["id"])
        self.assertEqual(out[0]["id"], "dup")  # перший валідний лишає свій id
        self.assertNotIn("junk", out[0])
        self.assertEqual(out[0]["group"], "")
        self.assertFalse(out[0]["hidden"])

    def test_sanitize_cap(self):
        raw = [{"label": f"П{i}", "text": "t"} for i in range(40)]
        self.assertEqual(len(pills.sanitize(raw)), pills.POOL_SIZE)

    # --- add ---
    def test_add_and_fields(self):
        out = pills.add([], "Назва", "snippet text", tip="опис", cat="Тіло",
                        group="шкіра")
        self.assertEqual(len(out), 1)
        pill = out[0]
        self.assertTrue(pill["id"].startswith("p"))
        self.assertEqual((pill["label"], pill["text"], pill["tip"],
                          pill["cat"], pill["group"]), ("Назва", "snippet text",
                                                       "опис", "Тіло", "шкіра"))
        self.assertFalse(pill["hidden"])

    def test_add_whitespace_trimmed(self):
        out = pills.add([], "  Назва  ", "  snippet  ")
        self.assertEqual((out[0]["label"], out[0]["text"]), ("Назва", "snippet"))

    def test_add_empty_rejected(self):
        with self.assertRaises(ValueError):
            pills.add([], "", "text")
        with self.assertRaises(ValueError):
            pills.add([], "Назва", "   ")

    def test_add_cap(self):
        out = []
        for i in range(pills.POOL_SIZE):
            out = pills.add(out, f"П{i}", "t")
        with self.assertRaises(ValueError):
            pills.add(out, "Зайва", "t")

    # --- update / delete / move ---
    def test_update_partial(self):
        base = pills.add([], "Назва", "text", cat="Старе")
        pid = base[0]["id"]
        out = pills.update(base, pid, cat="Нове")
        self.assertEqual(out[0]["cat"], "Нове")
        self.assertEqual(out[0]["label"], "Назва")
        with self.assertRaises(ValueError):
            pills.update(base, "нема-такого", label="x")

    def test_update_empty_label_rejected(self):
        base = pills.add([], "Назва", "text")
        with self.assertRaises(ValueError):
            pills.update(base, base[0]["id"], label="  ")

    def test_delete(self):
        base = pills.add(pills.add([], "А", "a"), "Б", "b")
        out = pills.delete(base, base[0]["id"])
        self.assertEqual([p["label"] for p in out], ["Б"])
        with self.assertRaises(ValueError):
            pills.delete(out, "нема-такого")

    def test_move(self):
        base = pills.add(pills.add(pills.add([], "А", "a"), "Б", "b"), "В", "c")
        ids = [p["id"] for p in base]
        mid = ids[1]
        self.assertEqual([p["id"] for p in pills.move(base, mid, -1)],
                         [ids[1], ids[0], ids[2]])
        self.assertEqual([p["id"] for p in pills.move(base, mid, 1)],
                         [ids[0], ids[2], ids[1]])
        # краю клампиться без помилки
        self.assertEqual([p["id"] for p in pills.move(base, ids[0], -5)],
                         [ids[0], ids[1], ids[2]])
        self.assertEqual([p["id"] for p in pills.move(base, ids[2], 5)],
                         [ids[0], ids[1], ids[2]])
        with self.assertRaises(ValueError):
            pills.move(base, "нема-такого", 1)

    # --- hidden / active / groups ---
    def test_hidden_and_visible(self):
        base = pills.add(pills.add([], "Видима", "t1"), "Схована", "t2")
        pid = base[1]["id"]
        out = pills.set_hidden(base, pid, True)
        self.assertEqual([p["label"] for p in pills.visible(out)], ["Видима"])
        # hidden теж валідується як bool
        self.assertTrue(pills.visible(out) != out)

    def test_active_texts_order_and_filter(self):
        base = pills.add(pills.add(pills.add([], "А", "ta"), "Б", "tb"), "В", "tc")
        v3 = pills.set_hidden(base, base[2]["id"], True)
        # порядок = порядок ряду, а не порядок відмічених
        self.assertEqual(pills.active_texts(base, [base[2]["id"], base[0]["id"]]),
                         ["ta", "tc"])
        # схована не вживляється навіть якщо відмічена
        self.assertEqual(pills.active_texts(v3, [base[2]["id"]]), [])
        # невідомий id (пігулку щойно видалили) ігнорується
        self.assertEqual(pills.active_texts(base, ["ghost", base[0]["id"]]), ["ta"])

    def test_groups(self):
        base = pills.add(pills.add(pills.add([], "А", "a", group="стиль"),
                                   "Б", "b", group="стиль"), "В", "c", group="")
        pid = base[2]["id"]
        with_hidden = pills.set_hidden(base, pid, True)
        with_hidden = pills.set_hidden(with_hidden, with_hidden[1]["id"], True)
        self.assertEqual(pills.groups(base),
                         {"стиль": [base[0]["id"], base[1]["id"]]})
        self.assertEqual(pills.groups(with_hidden),
                         {"стиль": [base[0]["id"]]})  # схована випала з групи


    # --- slots_view ---
    def test_slots_view_empty(self):
        plan = pills.slots_view([])
        self.assertEqual(len(plan), pills.POOL_SIZE)
        self.assertTrue(all(not s["visible"] and not s["cat_head"] for s in plan))

    def test_slots_view_cats_and_labels(self):
        cur = pills.add(pills.add(pills.add([], "А", "a", cat="Тіло"), "Б", "b"),
                        "В", "c", cat="Стиль")
        plan = pills.slots_view(cur)
        self.assertEqual([s["label"] for s in plan[:3]], ["А", "Б", "В"])
        self.assertEqual([s["visible"] for s in plan[:3]], [True, True, True])
        self.assertFalse(plan[3]["visible"])
        # категорія малюється перед першою пігулкою своєї категорії
        self.assertEqual(plan[0]["cat_head"], "Тіло")
        self.assertEqual(plan[1]["cat_head"], "")   # та сама категорія
        self.assertEqual(plan[2]["cat_head"], "Стиль")
        # пігулка без категорії не малює заголовок
        self.assertEqual(plan[1]["label"], "Б")

    def test_slots_view_hidden_shifts_plan(self):
        cur = pills.add(pills.add([], "А", "a", cat="Тіло"), "Б", "b", cat="Тіло")
        cur = pills.set_hidden(cur, cur[0]["id"], True)
        plan = pills.slots_view(cur)
        self.assertEqual(plan[0]["label"], "Б")
        self.assertEqual(plan[0]["cat_head"], "Тіло")  # Б стала першою в категорії


if __name__ == "__main__":
    unittest.main()
