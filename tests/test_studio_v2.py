# -*- coding: utf-8 -*-
"""Tests for fs.core.pills, fs.core.sliders (dict addressing, no pool caps), enhancer, and Studio API."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient

from fs.api.app import app
from fs.core import enhancer, pills, sliders


class TestStudioV2(unittest.TestCase):
    def test_unlimited_pills_and_sliders(self):
        # Verify POOL_SIZE=32 and SLIDER_POOL_SIZE=12 caps are gone
        plist = []
        for i in range(40):
            plist = pills.add(plist, label=f"P{i}", text=f"snippet {i}")
        self.assertEqual(len(plist), 40)

        slist = []
        for i in range(18):
            slist = sliders.add(slist, label=f"S{i}", min=-1, max=1, step=1, default=0)
        self.assertEqual(len(slist), 18)

    def test_slider_dict_addressing_and_enhancer(self):
        slist = sliders.add(
            [],
            label="Lighting",
            min=-1,
            max=1,
            step=1,
            default=0,
            steps={"-1": "dim moody lighting", "1": "bright sunlit"},
            lock="keep face unchanged",
            uc="harsh shadows",
        )
        sid = slist[0]["id"]
        # Default -> empty
        self.assertEqual(sliders.active_sliders(slist, {sid: 0}), [])
        # Active by id
        active = sliders.active_sliders(slist, {sid: 1})
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0][1], 1.0)
        p = enhancer.apply_sliders("portrait", slist, {sid: 1})
        self.assertIn("bright sunlit", p)
        self.assertIn("keep face unchanged", p)
        self.assertEqual(enhancer.slider_uc(slist, {sid: 1}), ["harsh shadows"])
        # Idempotent re-application
        self.assertEqual(enhancer.apply_sliders(p, slist, {sid: 1}), p)

    def test_studio_api_crud_and_pack_import_formats(self):
        with tempfile.TemporaryDirectory() as tmp:
            p_file = str(Path(tmp) / "pills.json")
            s_file = str(Path(tmp) / "sliders.json")
            with mock.patch.object(pills, "PILLS_FILE", p_file), mock.patch.object(
                sliders, "SLIDERS_FILE", s_file
            ):
                c = TestClient(app, base_url="http://127.0.0.1:7870", raise_server_exceptions=False)
                hdr = {"Origin": "http://127.0.0.1:7870"}

                # Create pill
                r = c.post(
                    "/api/pills",
                    json={"label": "Film", "text": "35mm film grain", "cat": "Style", "group": "look"},
                    headers=hdr,
                )
                self.assertEqual(r.status_code, 200)
                pid = r.json()["item"]["id"]

                # Update pill
                r = c.put(
                    f"/api/pills/{pid}",
                    json={"label": "Film 35", "text": "35mm film grain, Kodak", "cat": "Style", "group": "look"},
                    headers=hdr,
                )
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["item"]["label"], "Film 35")

                # Create slider (clean start has 0 sliders)
                r = c.post(
                    "/api/sliders",
                    json={"label": "Warmth", "min": -1, "max": 1, "step": 1, "default": 0, "steps": {"1": "warm"}},
                    headers=hdr,
                )
                self.assertEqual(r.status_code, 200)

                # Export pack
                r = c.get("/api/pack/export?pills=1&sliders=1&hidden=1")
                self.assertEqual(r.status_code, 200)
                pack = r.json()
                self.assertEqual(len(pack["pills"]), 1)
                self.assertEqual(len(pack["sliders"]), 1)

                # Import legacy bare list (merge)
                r = c.post(
                    "/api/pack/import",
                    json={"mode": "merge", "data": [{"id": "pleg1", "label": "Warm", "text": "warm tone"}]},
                    headers=hdr,
                )
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["summary"]["pills_added"], 1)
                self.assertEqual(len(r.json()["pills"]), 2)

                # Non-destructive pill autocomplete when all 3 fields already filled -> unchanged without LLM
                r = c.post(
                    "/api/pills/autocomplete",
                    json={"label": "A", "text": "B", "tip": "C"},
                    headers=hdr,
                )
                self.assertEqual(r.status_code, 200)
                self.assertTrue(r.json().get("unchanged"))

    def test_demo_pack_endpoint_and_idempotent_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            p_file = str(Path(tmp) / "pills.json")
            s_file = str(Path(tmp) / "sliders.json")
            with mock.patch.object(pills, "PILLS_FILE", p_file), mock.patch.object(
                sliders, "SLIDERS_FILE", s_file
            ):
                c = TestClient(app, base_url="http://127.0.0.1:7870", raise_server_exceptions=False)
                hdr = {"Origin": "http://127.0.0.1:7870"}

                # Clean start -> both empty
                self.assertEqual(c.get("/api/pills").json()["items"], [])
                self.assertEqual(c.get("/api/sliders").json()["items"], [])

                # Fetch demo pack
                demo = c.get("/api/pack/demo")
                self.assertEqual(demo.status_code, 200)
                pack = demo.json()
                self.assertEqual(len(pack["pills"]), 3)
                self.assertEqual(len(pack["sliders"]), 2)

                # First merge import adds 3 pills and 2 sliders
                r1 = c.post("/api/pack/import", json={"mode": "merge", "data": pack}, headers=hdr)
                self.assertEqual(r1.status_code, 200)
                s1 = r1.json()["summary"]
                self.assertEqual((s1["pills_added"], s1["sliders_added"]), (3, 2))

                # Second merge import updates without duplicating
                r2 = c.post("/api/pack/import", json={"mode": "merge", "data": pack}, headers=hdr)
                self.assertEqual(r2.status_code, 200)
                s2 = r2.json()["summary"]
                self.assertEqual((s2["pills_added"], s2["pills_updated"]), (0, 3))
                self.assertEqual((s2["sliders_added"], s2["sliders_updated"]), (0, 2))
                self.assertEqual(len(r2.json()["pills"]), 3)
                self.assertEqual(len(r2.json()["sliders"]), 2)

    def test_wave3_non_finite_sliders_and_replace_guard(self):
        # Non-finite / overflow slider scales must return empty or raise ValueError (never OverflowError)
        self.assertEqual(sliders.scale_vals({"min": -1e308, "max": 1e308, "step": 1.0}), [])
        self.assertEqual(sliders.scale_vals({"min": -1.0, "max": 1.0, "step": 1e-308}), [])
        self.assertEqual(sliders.scale_vals({"min": float("nan"), "max": 1.0, "step": 1.0}), [])
        with self.assertRaises(ValueError):
            sliders.add([], label="Bad", min=-1e308, max=1e308, step=1.0, default=0.0)

        with tempfile.TemporaryDirectory() as tmp:
            p_file = str(Path(tmp) / "pills.json")
            s_file = str(Path(tmp) / "sliders.json")
            with mock.patch.object(pills, "PILLS_FILE", p_file), mock.patch.object(
                sliders, "SLIDERS_FILE", s_file
            ):
                c = TestClient(app, base_url="http://127.0.0.1:7870", raise_server_exceptions=False)
                hdr = {"Origin": "http://127.0.0.1:7870"}

                # Reject overflowing / invalid slider create & autocomplete with 400/422 instead of 500/502
                r_sl = c.post(
                    "/api/sliders",
                    json={"label": "Big", "min": -1e308, "max": 1e308, "step": 1, "default": 0},
                    headers=hdr,
                )
                self.assertEqual(r_sl.status_code, 400)

                r_ac = c.post(
                    "/api/sliders/autocomplete",
                    json={"label": "Big", "min": 1, "max": 1, "step": 1, "default": 1},
                    headers=hdr,
                )
                self.assertEqual(r_ac.status_code, 400)

                # Seed 1 pill + 1 slider, then try destructive replace with invalid/empty pack
                self.assertEqual(
                    c.post("/api/pills", json={"label": "Keep", "text": "keep text"}, headers=hdr).status_code, 200
                )
                self.assertEqual(
                    c.post("/api/sliders", json={"label": "KeepS", "min": -1, "max": 1, "step": 1}, headers=hdr).status_code,
                    200,
                )

                r_empty = c.post(
                    "/api/pack/import",
                    json={"mode": "replace", "data": {"pills": [], "sliders": []}},
                    headers=hdr,
                )
                self.assertEqual(r_empty.status_code, 400)

                r_bad = c.post(
                    "/api/pack/import",
                    json={"mode": "replace", "data": {"pills": [{"label": "", "text": ""}]}},
                    headers=hdr,
                )
                self.assertEqual(r_bad.status_code, 400)

                # Existing items remain intact
                self.assertEqual(len(c.get("/api/pills").json()["items"]), 1)
                self.assertEqual(len(c.get("/api/sliders").json()["items"]), 1)

                # Strict schema validation rejects unknown fields, wrong types, or missing required keys (merge & replace)
                bad_packs = [
                    {"unknown_root_key": 1, "pills": [{"label": "X", "text": "y"}]},
                    {"pills": [{"label": "X", "text": "y", "extra_field": True}]},
                    {"pills": [{"label": "MissingText"}]},
                    {"sliders": [{"label": "NoScale"}]},
                    {"sliders": [{"label": "BadSteps", "min": -1, "max": 1, "step": 1, "steps": ["a"]}]},
                    {"sliders": [{"label": "ExtraField", "min": -1, "max": 1, "step": 1, "foo": 2}]},
                ]
                for mode in ("merge", "replace"):
                    for payload in bad_packs:
                        resp = c.post("/api/pack/import", json={"mode": mode, "data": payload}, headers=hdr)
                        self.assertEqual(resp.status_code, 400, msg=f"{mode}: {payload}")
                        self.assertFalse(resp.json()["ok"])

                # Valid optional metadata keys on root object still succeed
                r_meta = c.post(
                    "/api/pack/import",
                    json={"mode": "merge", "data": {"version": 1, "pills": [{"label": "Meta", "text": "ok"}]}},
                    headers=hdr,
                )
                self.assertEqual(r_meta.status_code, 200)

    def test_p2_pack_import_cap_and_rollback_on_slider_save_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            p_file = str(Path(tmp) / "pills.json")
            s_file = str(Path(tmp) / "sliders.json")
            with mock.patch.object(pills, "PILLS_FILE", p_file), mock.patch.object(
                sliders, "SLIDERS_FILE", s_file
            ):
                c = TestClient(app, base_url="http://127.0.0.1:7870", raise_server_exceptions=False)
                hdr = {"Origin": "http://127.0.0.1:7870"}

                # Reject packs > 500 items with 400
                big_pills = [{"label": f"P{i}", "text": f"text_{i}"} for i in range(501)]
                r_big = c.post(
                    "/api/pack/import",
                    json={"mode": "replace", "data": {"pills": big_pills}},
                    headers=hdr,
                )
                self.assertEqual(r_big.status_code, 400)
                self.assertEqual(r_big.json().get("error"), "pack_too_large")

                # Seed existing pill & slider
                pills.save(pills.add([], "OrigPill", "orig_text"))
                sliders.save(sliders.add([], "OrigSlider", min=-1, max=1, step=1))

                # Fail sliders.save during dual pack import -> pills.json must roll back
                with mock.patch.object(sliders, "save", side_effect=OSError("disk full")):
                    r_fail = c.post(
                        "/api/pack/import",
                        json={
                            "mode": "replace",
                            "data": {
                                "pills": [{"label": "NewPill", "text": "new_text"}],
                                "sliders": [{"label": "NewSlider", "min": 0, "max": 2, "step": 1}],
                            },
                        },
                        headers=hdr,
                    )
                    self.assertEqual(r_fail.status_code, 500)

                cur_pills = pills.load()
                self.assertEqual([p["label"] for p in cur_pills], ["OrigPill"])


if __name__ == "__main__":
    unittest.main()
