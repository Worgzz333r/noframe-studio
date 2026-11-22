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
                c = TestClient(app, base_url="http://127.0.0.1:7860")
                hdr = {"Origin": "http://127.0.0.1:7860"}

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

                # Export pack
                r = c.get("/api/pack/export?pills=1&sliders=1&hidden=1")
                self.assertEqual(r.status_code, 200)
                pack = r.json()
                self.assertEqual(len(pack["pills"]), 1)
                self.assertGreaterEqual(len(pack["sliders"]), 1)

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


if __name__ == "__main__":
    unittest.main()
