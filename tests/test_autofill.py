"""Dynamic contribution mode: meta-share budget, eviction order, settings route."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="annas-test-"))
os.environ.setdefault("TORRENT_PORT", "0")
os.environ.setdefault("ALLOW_UNAUTHENTICATED_API", "1")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from app import autofill  # noqa: E402

GB = 1000**3


def t(ih, size, done=None, complete=True, seeds=None):
    return {
        "infohash": ih * 40 if len(ih) == 1 else ih,
        "size": size,
        "allocated_bytes": size if done is None else done,
        "is_complete": complete,
        "seeds_total": seeds,
    }


class BudgetTests(unittest.TestCase):
    def test_effective_free_formula(self):
        # 100 GB on disk + 400 GB free -> 500 GB effective, 70% -> 350 GB budget.
        u = autofill.compute_usage([t("a", 100 * GB)], 400 * GB, 70, {})
        self.assertEqual(u["cache_bytes"], 100 * GB)
        self.assertEqual(u["effective_free_bytes"], 500 * GB)
        self.assertEqual(u["limit_bytes"], 350 * GB)
        self.assertFalse(u["over_limit"])

    def test_budget_steady_when_adding_or_deleting(self):
        before = autofill.compute_usage([t("a", 100 * GB)], 400 * GB, 70, {})
        after_delete = autofill.compute_usage([], 500 * GB, 70, {})
        self.assertEqual(before["limit_bytes"], after_delete["limit_bytes"])

    def test_pending_downloads_count_full_size(self):
        # A metadata-pending magnet reports size 0; the list says 50 GB.
        rows = [t("b", 0, done=0, complete=False)]
        u = autofill.compute_usage(rows, 100 * GB, 70, {"b" * 40: 50 * GB})
        self.assertEqual(u["committed_bytes"], 50 * GB)
        self.assertEqual(u["cache_bytes"], 0)

    def test_room_respects_budget_and_real_free(self):
        u = autofill.compute_usage([], 100 * GB, 70, {})
        self.assertEqual(autofill.room_bytes(u), 70 * GB)
        # Pending downloads are subtracted from the budget room.
        rows = [t("b", 60 * GB, done=0, complete=False)]
        u = autofill.compute_usage(rows, 100 * GB, 95, {})
        self.assertEqual(autofill.room_bytes(u), (95 - 60) * GB)
        # On a small disk the 2 GB margin of real free space is what caps it.
        u = autofill.compute_usage([], 10 * GB, 95, {})
        self.assertEqual(autofill.room_bytes(u), 8 * GB)

    def test_unknown_free(self):
        u = autofill.compute_usage([t("a", GB)], None, 70, {})
        self.assertIsNone(u["limit_bytes"])
        self.assertFalse(u["over_limit"])
        self.assertEqual(autofill.room_bytes(u), 0)


class EvictionTests(unittest.TestCase):
    def test_best_seeded_first_until_under(self):
        rows = [t("a", 30 * GB), t("b", 30 * GB), t("c", 30 * GB)]
        u = autofill.compute_usage(rows, 10 * GB, 50, {})  # effective 100, limit 50, committed 90
        seeds = {"a" * 40: 2, "b" * 40: 40, "c" * 40: 9}
        self.assertEqual(autofill.pick_evictions(rows, u, seeds, list_sizes={}), ["b" * 40, "c" * 40])

    def test_incomplete_and_protected_are_kept(self):
        rows = [t("a", 30 * GB, complete=False), t("b", 30 * GB), t("c", 30 * GB)]
        u = autofill.compute_usage(rows, 10 * GB, 50, {})
        seeds = {"a" * 40: 99, "b" * 40: 50, "c" * 40: 1}
        got = autofill.pick_evictions(rows, u, seeds, protected={"b" * 40}, list_sizes={})
        self.assertEqual(got, ["c" * 40])

    def test_unknown_seeds_go_last_and_status_fallback(self):
        rows = [t("a", 30 * GB), t("b", 30 * GB, seeds=5)]
        u = autofill.compute_usage(rows, 0, 50, {})  # limit 30, committed 60
        self.assertEqual(autofill.pick_evictions(rows, u, {}, list_sizes={}), ["b" * 40])

    def test_small_drift_over_budget_is_not_over(self):
        # Budget filled exactly, then other programs write 100 MB: no flip-flop.
        rows = [t("a", 70 * GB)]
        u = autofill.compute_usage(rows, 30 * GB - 100 * 1000**2, 70, {})
        self.assertGreater(u["committed_bytes"], u["limit_bytes"])
        self.assertFalse(u["over_limit"])
        self.assertEqual(autofill.pick_evictions(rows, u, {"a" * 40: 9}, list_sizes={}), [])
        self.assertEqual(autofill.room_bytes(u), 0)

    def test_nothing_when_under(self):
        rows = [t("a", GB)]
        u = autofill.compute_usage(rows, 100 * GB, 70, {})
        self.assertEqual(autofill.pick_evictions(rows, u, {"a" * 40: 100}, list_sizes={}), [])


class ConfigTests(unittest.TestCase):
    def test_defaults_dynamic_70(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CONTRIBUTION_MODE", None)
            os.environ.pop("FREE_SPACE_PCT", None)
            cfg = autofill.config_from({})
        self.assertEqual(cfg["mode"], "dynamic")
        self.assertEqual(cfg["free_space_pct"], 70.0)

    def test_env_then_settings(self):
        with mock.patch.dict(os.environ, {"CONTRIBUTION_MODE": "static", "FREE_SPACE_PCT": "40"}):
            self.assertEqual(autofill.config_from({})["mode"], "static")
            self.assertEqual(autofill.config_from({})["free_space_pct"], 40.0)
            cfg = autofill.config_from({"contribution_mode": "dynamic", "free_space_pct": 55})
        self.assertEqual((cfg["mode"], cfg["free_space_pct"]), ("dynamic", 55.0))

    def test_validate_patch(self):
        self.assertEqual(
            autofill.validate_patch({"mode": "Static", "free_space_pct": 30}),
            {"contribution_mode": "static", "free_space_pct": 30.0},
        )
        for bad in ({"mode": "x"}, {"free_space_pct": 0}, {"free_space_pct": 99}, {"collections": "a"}):
            with self.assertRaises(ValueError):
                autofill.validate_patch(bad)


class RouteTests(unittest.TestCase):
    def test_put_and_get(self):
        from fastapi.testclient import TestClient

        from app.main import app

        with mock.patch.object(autofill, "loop", new=lambda: asyncio.sleep(0)):
            c = TestClient(app)
            r = c.put("/api/contribution", json={"mode": "static", "free_space_pct": 33})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual((r.json()["mode"], r.json()["free_space_pct"]), ("static", 33.0))
            self.assertEqual(c.get("/api/contribution").json()["mode"], "static")
            self.assertEqual(c.put("/api/contribution", json={"free_space_pct": 120}).status_code, 400)
            self.assertEqual(c.put("/api/contribution", json={}).status_code, 400)


if __name__ == "__main__":
    unittest.main()
