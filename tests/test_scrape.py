"""UDP tracker scrape (BEP 15) and how its counts feed selection."""

from __future__ import annotations

import asyncio
import os
import random
import struct
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="annas-test-"))
os.environ.setdefault("TORRENT_PORT", "0")
os.environ.setdefault("ALLOW_UNAUTHENTICATED_API", "1")

from app import scrape  # noqa: E402
from app.selection import DEFAULT_TRACKERS, TorrentEntry, make_magnet, select_torrents  # noqa: E402

GB = 1_000_000_000


def entry(i: int, **over) -> TorrentEntry:
    btih = f"{i:040x}"
    d = {
        "display_name": f"t{i}",
        "btih": btih,
        "magnet_link": make_magnet(btih, f"t{i}"),
        "data_size": 10 * GB,
        "torrent_size": 1,
        "top_level_group_name": "external",
        "group_name": "g",
        "seeders": 5,
        "leechers": 1,
    }
    d.update(over)
    return TorrentEntry.from_json(d)


class PacketTests(unittest.TestCase):
    def test_connect_round_trip(self):
        req = scrape.connect_request(7)
        self.assertEqual(struct.unpack(">QII", req), (0x41727101980, 0, 7))
        resp = struct.pack(">IIQ", 0, 7, 0xDEADBEEF)
        self.assertEqual(scrape.parse_connect(resp, 7), 0xDEADBEEF)

    def test_scrape_round_trip(self):
        hashes = ["a" * 40, "b" * 40]
        req = scrape.scrape_request(99, 5, hashes)
        self.assertEqual(struct.unpack(">QII", req[:16]), (99, 2, 5))
        self.assertEqual(req[16:], bytes.fromhex("a" * 40) + bytes.fromhex("b" * 40))
        resp = struct.pack(">II", 2, 5) + struct.pack(">III", 3, 10, 1) + struct.pack(">III", 0, 0, 4)
        self.assertEqual(scrape.parse_scrape(resp, 5, hashes), {"a" * 40: (3, 10, 1), "b" * 40: (0, 0, 4)})

    def test_bad_responses(self):
        with self.assertRaises(scrape.TrackerError):
            scrape.parse_connect(struct.pack(">IIQ", 0, 8, 1), 7)  # wrong txid
        with self.assertRaises(scrape.TrackerError) as ctx:
            scrape.parse_scrape(struct.pack(">II", 3, 5) + b"go away", 5, ["a" * 40])
        self.assertIn("go away", str(ctx.exception))
        with self.assertRaises(scrape.TrackerError):
            scrape.parse_scrape(struct.pack(">II", 2, 5) + b"\0" * 11, 5, ["a" * 40])
        with self.assertRaises(ValueError):
            scrape.scrape_request(1, 1, ["a" * 40] * 75)


class FakeTracker(asyncio.DatagramProtocol):
    """Answers connect + scrape; seeders = first byte of each hash."""

    def __init__(self, drop_first: int = 0):
        self.drop_first = drop_first
        self.seen = 0

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.seen += 1
        if self.seen <= self.drop_first:
            return
        conn, action, txid = struct.unpack(">QII", data[:16])
        if action == 0:
            self.transport.sendto(struct.pack(">IIQ", 0, txid, 1234), addr)
            return
        if conn != 1234:
            self.transport.sendto(struct.pack(">II", 3, txid) + b"bad connection id", addr)
            return
        body = data[16:]
        out = struct.pack(">II", 2, txid)
        for i in range(0, len(body), 20):
            out += struct.pack(">III", body[i], 0, 1)
        self.transport.sendto(out, addr)


class UdpClientTests(unittest.TestCase):
    def _run(self, hashes, drop_first=0, **kw):
        async def go():
            loop = asyncio.get_running_loop()
            transport, proto = await loop.create_datagram_endpoint(
                lambda: FakeTracker(drop_first), local_addr=("127.0.0.1", 0)
            )
            port = transport.get_extra_info("sockname")[1]
            try:
                return await scrape.scrape_tracker(f"udp://127.0.0.1:{port}/announce", hashes, rate=1000, **kw)
            finally:
                transport.close()

        return asyncio.run(go())

    def test_batches_and_counts(self):
        hashes = [f"{i:02x}" + "0" * 38 for i in range(150)]
        got = self._run(hashes, batch=70)
        self.assertEqual(len(got), 150)
        self.assertEqual(got[hashes[149]], (149, 0, 1))

    def test_retries_after_a_lost_packet(self):
        got = self._run(["05" + "0" * 38], drop_first=1, timeout=0.3)
        self.assertEqual(got["05" + "0" * 38], (5, 0, 1))

    def test_rejects_non_udp(self):
        with self.assertRaises(ValueError):
            scrape.UdpTracker("http://tracker.example/announce")


class StoreAndSelectionTests(unittest.TestCase):
    def test_fresh_counts_override_stale_do_not(self):
        with tempfile.TemporaryDirectory() as td:
            store = scrape.ScrapeStore(td)
            now = time.time()
            a, b = entry(1), entry(2)
            store.record({a.btih: (0, 3, 9)}, now)
            store.record({b.btih: (50, 0, 0)}, now - scrape.MAX_AGE_SECONDS - 10)
            got = {e.btih: e for e in scrape.apply_scrape([a, b], store, now)}
            self.assertEqual((got[a.btih].seeders, got[a.btih].leechers), (0, 9))
            self.assertEqual(got[b.btih].seeders, 5)  # stale: list value kept
            self.assertEqual(a.seeders, 5)  # originals untouched
            store.last_run = now
            store.save()
            again = scrape.ScrapeStore(td)
            again.load()
            self.assertEqual(again.stats[a.btih], [0, 3, 9, int(now)])
            self.assertEqual(int(again.last_run), int(now))

    def test_corrupt_store_is_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, scrape.STORE_NAME), "w") as f:
                f.write("{not json")
            store = scrape.ScrapeStore(td)
            store.load()
            self.assertEqual(store.stats, {})

    def test_include_unseeded(self):
        dead, alive = entry(1, seeders=0), entry(2, seeders=3)
        self.assertEqual([e.btih for e in select_torrents([dead, alive], 1.0)], [alive.btih])
        got = select_torrents([dead, alive], 1.0, include_unseeded=True, rng=random.Random(0))
        self.assertEqual(got[0].btih, dead.btih)

    def test_run_scrape_groups_by_tracker_and_saves(self):
        with tempfile.TemporaryDirectory() as td:
            store = scrape.ScrapeStore(td)
            calls = []

            async def fake(url, hashes, **kw):
                calls.append((url, list(hashes)))
                return {h: (1, 2, 3) for h in hashes}

            a = entry(1)
            b = entry(2, magnet_link=make_magnet(f"{2:040x}", "t2", ["udp://other.example:6969/announce"]))
            gone = entry(3, obsolete=True)
            orig = scrape.scrape_tracker
            scrape.scrape_tracker = fake
            try:
                n = asyncio.run(scrape.run_scrape([a, b, gone], store, now=1000.0))
            finally:
                scrape.scrape_tracker = orig
            self.assertEqual(n, 2)
            self.assertEqual(sorted(u for u, _ in calls), ["udp://other.example:6969/announce", DEFAULT_TRACKERS[0]])
            self.assertTrue(os.path.exists(os.path.join(td, scrape.STORE_NAME)))
            self.assertEqual(store.last_run, 1000.0)


if __name__ == "__main__":
    unittest.main()
