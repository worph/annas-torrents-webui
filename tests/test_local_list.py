"""Local torrent list, local selection and magnet adds (no Anna's Archive server)."""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import random
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="annas-test-"))
os.environ.setdefault("TORRENT_PORT", "0")
os.environ.setdefault("ALLOW_UNAUTHENTICATED_API", "1")

from app.selection import TorrentEntry, is_seed_candidate, make_magnet, select_torrents  # noqa: E402
from app.torrent_list import SNAPSHOT_PATH, TorrentList  # noqa: E402

GB = 1_000_000_000


def raw_entry(i: int, **over) -> dict:
    btih = f"{i:040x}"
    d = {
        "display_name": f"t{i}.torrent",
        "btih": btih,
        "magnet_link": make_magnet(btih, f"t{i}.torrent"),
        "data_size": 10 * GB,
        "torrent_size": 1000,
        "top_level_group_name": "external",
        "group_name": "libgen",
        "seeders": 5,
        "leechers": 0,
        "embargo": False,
        "obsolete": False,
        "is_metadata": False,
        "stats_scraped_at": "2026-12-09T20:00:00",
        "url": "https://annas-archive.gl/dyn/small_file/x.torrent",
    }
    d.update(over)
    return d


def entry(i: int, **over) -> TorrentEntry:
    return TorrentEntry.from_json(raw_entry(i, **over))


class TorrentEntryTests(unittest.TestCase):
    def test_url_is_optional_and_magnet_is_kept(self):
        d = raw_entry(1)
        del d["url"]
        e = TorrentEntry.from_json(d)
        self.assertEqual(e.url, "")
        self.assertTrue(e.magnet_link.startswith("magnet:?xt=urn:btih:" + e.btih))
        self.assertEqual(e.trackers, ["udp://tracker.opentrackr.org:1337/announce"])

    def test_magnet_for_another_hash_is_replaced(self):
        e = entry(1, magnet_link=make_magnet("f" * 40))
        self.assertIn("urn:btih:" + e.btih, e.magnet_link)
        self.assertNotIn("f" * 40, e.magnet_link)

    def test_missing_magnet_is_built_from_btih(self):
        e = entry(2, magnet_link=None)
        self.assertIn("urn:btih:" + e.btih, e.magnet_link)

    def test_rejects_bad_btih_and_sizes(self):
        for bad in ({"btih": "nope"}, {"data_size": 0}, {"data_size": []}, {"torrent_size": -1}):
            with self.assertRaises((ValueError, TypeError)):
                TorrentEntry.from_json(raw_entry(3, **bad))

    def test_in_archive_excludes_obsolete_and_embargo(self):
        self.assertTrue(entry(1).in_archive)
        self.assertTrue(entry(1, seeders=0).in_archive)
        self.assertFalse(entry(1, obsolete=True).in_archive)
        self.assertFalse(entry(1, embargo=True).in_archive)


class SelectTorrentsTests(unittest.TestCase):
    def test_upstream_filter(self):
        self.assertTrue(is_seed_candidate(entry(1)))
        self.assertFalse(is_seed_candidate(entry(1, seeders=0)))
        self.assertFalse(is_seed_candidate(entry(1, obsolete=True)))
        self.assertFalse(is_seed_candidate(entry(1, embargo=True)))
        self.assertFalse(is_seed_candidate(entry(1, top_level_group_name="other_aa")))

    def test_least_seeded_per_byte_first(self):
        # Same size: fewer seeders first. Random term (< 2) cannot reorder gaps of 10+.
        entries = [entry(1, seeders=50), entry(2, seeders=1), entry(3, seeders=20)]
        got = select_torrents(entries, 1.0, rng=random.Random(0))
        self.assertEqual([e.btih for e in got], [entries[1].btih, entries[2].btih, entries[0].btih])

    def test_bigger_torrents_rank_as_less_seeded(self):
        small = entry(1, seeders=10, data_size=1 * GB)
        big = entry(2, seeders=10, data_size=100 * GB)
        got = select_torrents([small, big], 1.0, rng=random.Random(0))
        self.assertEqual(got[0].btih, big.btih)

    def test_budget_is_strict_and_skips_what_does_not_fit(self):
        entries = [
            entry(1, seeders=1, data_size=40 * GB),
            entry(2, seeders=10, data_size=30 * GB),  # does not fit after #1
            entry(3, seeders=40, data_size=5 * GB),  # still fits
        ]
        got = select_torrents(entries, 0.05, rng=random.Random(0))  # 50 GB
        self.assertEqual({e.btih for e in got}, {entries[0].btih, entries[2].btih})
        self.assertLess(sum(e.data_size for e in got), 50 * GB)

    def test_exclude_and_collections(self):
        a = entry(1, seeders=1)
        b = entry(2, seeders=2, group_name="scihub")
        c = entry(3, seeders=3)
        got = select_torrents([a, b, c], 1.0, exclude_btih={a.btih.upper()}, rng=random.Random(0))
        self.assertNotIn(a.btih, {e.btih for e in got})
        got = select_torrents([a, b, c], 1.0, collections=["external/scihub"], rng=random.Random(0))
        self.assertEqual([e.btih for e in got], [b.btih])

    def test_duplicate_btih_counted_once(self):
        got = select_torrents([entry(1), entry(1)], 1.0, rng=random.Random(0))
        self.assertEqual(len(got), 1)

    def test_rejects_bad_targets(self):
        for bad in (0, -1, float("nan"), float("inf"), 1e9):
            with self.assertRaises(ValueError):
                select_torrents([entry(1)], bad)


class TorrentListTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.data_dir = os.path.join(self.td.name, "data")
        self.snapshot = os.path.join(self.td.name, "snap.json.gz")
        with gzip.open(self.snapshot, "wb") as f:
            f.write(json.dumps([raw_entry(1), raw_entry(2)]).encode())

    def tearDown(self):
        self.td.cleanup()

    def test_bundled_snapshot_loads(self):
        tl = TorrentList(self.data_dir, snapshot_path=SNAPSHOT_PATH)
        entries = asyncio.run(tl.get())
        self.assertGreater(len(entries), 20_000)
        info = tl.info()
        self.assertEqual(info["source"], "snapshot")
        self.assertEqual(info["as_of"], "2026-12-09")

    def test_cache_beats_snapshot_and_corrupt_cache_falls_back(self):
        os.makedirs(self.data_dir)
        cache = os.path.join(self.data_dir, "torrent-list.json.gz")
        with gzip.open(cache, "wb") as f:
            f.write(json.dumps([raw_entry(7)]).encode())
        tl = TorrentList(self.data_dir, snapshot_path=self.snapshot)
        self.assertEqual([e.btih for e in asyncio.run(tl.get())], [f"{7:040x}"])
        self.assertEqual(tl.info()["source"], "cache")
        with open(cache, "wb") as f:
            f.write(b"not gzip, not json")
        tl = TorrentList(self.data_dir, snapshot_path=self.snapshot)
        self.assertEqual(len(asyncio.run(tl.get())), 2)
        self.assertEqual(tl.info()["source"], "snapshot")

    def test_url_success_replaces_and_caches(self):
        body = json.dumps([raw_entry(9), {"broken": True}]).encode()
        tl = TorrentList(self.data_dir, url="https://lists.example/torrents.json", snapshot_path=self.snapshot)
        with mock.patch("app.torrent_list._trusted_get_bytes", return_value=body) as get:
            entries = asyncio.run(tl.get())
        self.assertEqual([e.btih for e in entries], [f"{9:040x}"])
        self.assertEqual(get.call_args.args[3], {"lists.example"})
        self.assertEqual(tl.info()["source"], "url")
        # Saved gzipped for the next start.
        with gzip.open(os.path.join(self.data_dir, "torrent-list.json.gz")) as f:
            self.assertEqual(json.loads(f.read())[0]["btih"], f"{9:040x}")

    def test_url_failure_keeps_list_and_backs_off(self):
        tl = TorrentList(self.data_dir, url="https://lists.example/t.json", snapshot_path=self.snapshot)
        with mock.patch("app.torrent_list._trusted_get_bytes", side_effect=RuntimeError("down")) as get:
            now = time.time()
            self.assertEqual(len(asyncio.run(tl.get(now=now))), 2)
            asyncio.run(tl.get(now=now + 60))  # within retry backoff: no second call
            self.assertEqual(get.call_count, 1)
            asyncio.run(tl.get(now=now + 2 * 3600))
            self.assertEqual(get.call_count, 2)
        self.assertEqual(tl.info()["source"], "snapshot")

    def test_url_returning_garbage_keeps_list(self):
        tl = TorrentList(self.data_dir, url="https://lists.example/t.json", snapshot_path=self.snapshot)
        with mock.patch("app.torrent_list._trusted_get_bytes", return_value=b'{"not": "a list"}'):
            self.assertEqual(len(asyncio.run(tl.get())), 2)
        self.assertFalse(os.path.exists(os.path.join(self.data_dir, "torrent-list.json.gz")))


class ProvisionMagnetTests(unittest.TestCase):
    def test_provision_adds_magnets_in_priority_order(self):
        from app import runtime as rt
        from app.routes import provision
        from app.schemas import ProvisionRequest

        picked = [entry(1, seeders=1), entry(2, seeders=2)]
        added: list[str] = []

        class FakeSess:
            def infohashes(self):
                return {"a" * 40}

            def default_save_path(self):
                return "/data/content"

            def add_magnet(self, magnet, save_path=None, *, preallocate=False):
                added.append(magnet)
                return magnet.split("urn:btih:")[1][:40]

        sess = FakeSess()
        req = ProvisionRequest(max_tb=1.0)

        async def fake_fetch(max_tb, *, exclude_btih=None, collections=None, include_unseeded=False):
            self.assertEqual(exclude_btih, {"a" * 40})
            return picked

        async def run():
            with mock.patch.object(rt, "session", sess), mock.patch.object(
                provision, "fetch_torrent_list", side_effect=fake_fetch
            ), mock.patch.object(provision, "_available_free", return_value=10**15):
                await provision._run_provision(req, None, sess)

        asyncio.run(run())
        self.assertEqual(added, [e.magnet_link for e in picked])
        self.assertEqual(rt.provision_state["phase"], "done")
        self.assertEqual(rt.provision_state["added"], 2)
        self.assertEqual(rt.provision_state["selected_bytes"], 20 * GB)


class QbitMagnetTests(unittest.TestCase):
    def test_add_magnet_posts_urls(self):
        from app.session_qbittorrent import QBittorrentSession

        sess = QBittorrentSession.__new__(QBittorrentSession)
        sess.save_path = ""
        sess.category = "annas"
        sess._resolved_category = "annas"
        sess._preallocated = set()
        sess._downloads_paused = False
        sess._seeding_paused = False
        sess._desired_upload_limit = -1
        sess._desired_download_limit = -1
        sess._active_save_path = None
        ih = "c" * 40
        sent = {}
        seen = [set(), {ih}]

        def fake_request(method, path, **kwargs):
            if path.endswith("/add"):
                sent.update(kwargs)
            return mock.Mock(status_code=200, text="Ok.", json=lambda: [])

        with mock.patch.object(sess, "_ensure_category"), mock.patch.object(
            sess, "infohashes", side_effect=lambda: seen.pop(0) if len(seen) > 1 else seen[0]
        ), mock.patch.object(sess, "_request", side_effect=fake_request), mock.patch("time.sleep"):
            self.assertEqual(sess.add_magnet(make_magnet(ih, "x")), ih)
        self.assertNotIn("files", sent)
        self.assertTrue(sent["data"]["urls"].startswith("magnet:?xt=urn:btih:" + ih))
        self.assertEqual(sent["data"]["category"], "annas")

    def test_add_magnet_rejects_non_v1(self):
        from app.session_qbittorrent import QBittorrentSession

        sess = QBittorrentSession.__new__(QBittorrentSession)
        with self.assertRaises(ValueError):
            sess.add_magnet("magnet:?xt=urn:btmh:1220abcd")


try:
    import libtorrent as lt  # noqa: F401

    HAVE_LT = True
except ImportError:
    HAVE_LT = False


@unittest.skipUnless(HAVE_LT, "libtorrent not installed")
class LibtorrentMagnetTests(unittest.TestCase):
    def _session(self, root):
        from app.session_libtorrent import LibtorrentSession

        return LibtorrentSession(
            os.path.join(root, "content"), os.path.join(root, "torrents"), os.path.join(root, "resume"), 0
        )

    def test_torrent_bytes_keeps_infohash(self):
        import libtorrent as lt

        from app.selection import _torrent_infohash
        from app.session_libtorrent import _torrent_bytes

        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "book.pdf")
            with open(src, "wb") as f:
                f.write(os.urandom(70_000))
            fs = lt.file_storage()
            lt.add_files(fs, src)
            ct = lt.create_torrent(fs)
            lt.set_piece_hashes(ct, td)
            ti = lt.torrent_info(lt.bencode(ct.generate()))
            body = _torrent_bytes(ti, ["udp://tracker.example:1337/announce"])
            # libtorrent 2 makes hybrid torrents; info_hash() is then the truncated v2 hash.
            v1 = str(ti.info_hashes().v1).lower()
            self.assertEqual(_torrent_infohash(body), v1)
            self.assertEqual(str(lt.torrent_info(lt.bdecode(body)).info_hashes().v1).lower(), v1)

    def test_magnet_marker_survives_restart(self):
        ih = "e88eeb51f766be3ba91622f5a6a97a59e4a6bfa4"
        with tempfile.TemporaryDirectory() as td:
            sess = self._session(td)
            self.assertEqual(sess.add_magnet(make_magnet(ih, "x")), ih)
            self.assertEqual(sess.add_magnet(make_magnet(ih, "x")), ih)  # idempotent
            self.assertTrue(os.path.exists(os.path.join(td, "resume", ih + ".magnet")))
            self.assertTrue(os.path.exists(os.path.join(td, "resume", ih + ".owned")))
            sess.close()
            again = self._session(td)
            self.assertEqual(again.load_existing(), 1)
            self.assertIn(ih, again.infohashes())
            result = again.remove_torrents([ih], delete_files=False)
            self.assertEqual(result["removed"], 1)
            self.assertFalse(os.path.exists(os.path.join(td, "resume", ih + ".magnet")))
            again.close()


if __name__ == "__main__":
    unittest.main()
