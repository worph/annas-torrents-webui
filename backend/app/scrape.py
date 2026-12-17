"""Seeder counts from the trackers themselves (UDP scrape, BEP 15).

Anna's Archive used to scrape the tracker and publish the counts in its torrent
list. With its servers gone those counts freeze at the snapshot date, so the
app scrapes on its own: one connect, then batches of up to ``BATCH`` infohashes
per request. Results are stored in ``DATA_DIR/scrape.json`` and laid over the
list's own counts by :func:`apply_scrape` before selection.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import struct
import time
import uuid
from dataclasses import replace
from urllib.parse import urlsplit

from .selection import TorrentEntry

log = logging.getLogger("scrape")

PROTOCOL_ID = 0x41727101980
ACTION_CONNECT, ACTION_SCRAPE, ACTION_ERROR = 0, 2, 3
BATCH = 70  # BEP 15 allows ~74 hashes per packet
TIMEOUT = 5.0
RETRIES = 3
RATE_PER_SECOND = 5.0
MAX_AGE_SECONDS = 7 * 24 * 3600  # older results fall back to the list's counts
INTERVAL_SECONDS = 24 * 3600
STORE_NAME = "scrape.json"


class TrackerError(Exception):
    pass


# --- BEP 15 packets ---------------------------------------------------------


def connect_request(txid: int) -> bytes:
    return struct.pack(">QII", PROTOCOL_ID, ACTION_CONNECT, txid)


def parse_connect(data: bytes, txid: int) -> int:
    action, got_tx = _header(data, txid)
    if action != ACTION_CONNECT or len(data) < 16:
        raise TrackerError("bad connect response")
    return struct.unpack(">Q", data[8:16])[0]


def scrape_request(connection_id: int, txid: int, hashes: list[str]) -> bytes:
    if not 0 < len(hashes) <= 74:
        raise ValueError("scrape takes 1 to 74 infohashes")
    return struct.pack(">QII", connection_id, ACTION_SCRAPE, txid) + b"".join(bytes.fromhex(h) for h in hashes)


def parse_scrape(data: bytes, txid: int, hashes: list[str]) -> dict[str, tuple[int, int, int]]:
    """``{btih: (seeders, completed, leechers)}`` from a scrape response."""
    action, _ = _header(data, txid)
    if action != ACTION_SCRAPE:
        raise TrackerError("bad scrape response")
    body = data[8:]
    if len(body) < 12 * len(hashes):
        raise TrackerError("short scrape response")
    out = {}
    for i, h in enumerate(hashes):
        out[h] = struct.unpack(">III", body[12 * i : 12 * i + 12])
    return out


def _header(data: bytes, txid: int) -> tuple[int, int]:
    if len(data) < 8:
        raise TrackerError("short response")
    action, got_tx = struct.unpack(">II", data[:8])
    if got_tx != txid:
        raise TrackerError("transaction id mismatch")
    if action == ACTION_ERROR:
        raise TrackerError("tracker error: " + data[8:].decode("utf-8", "replace")[:200])
    return action, got_tx


# --- UDP client ---------------------------------------------------------------


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()

    def datagram_received(self, data: bytes, addr) -> None:  # noqa: ANN001
        self.queue.put_nowait(data)


class UdpTracker:
    def __init__(self, url: str, timeout: float = TIMEOUT, retries: int = RETRIES) -> None:
        parts = urlsplit(url)
        if parts.scheme != "udp" or not parts.hostname or not parts.port:
            raise ValueError(f"not a udp tracker URL: {url}")
        self.host, self.port = parts.hostname, parts.port
        self.timeout, self.retries = timeout, retries
        self._transport = None
        self._proto: _Protocol | None = None
        self._conn_id: int | None = None
        self._conn_at = 0.0

    async def __aenter__(self) -> "UdpTracker":
        loop = asyncio.get_running_loop()
        self._transport, self._proto = await loop.create_datagram_endpoint(
            _Protocol, remote_addr=(self.host, self.port)
        )
        return self

    async def __aexit__(self, *exc) -> None:  # noqa: ANN002
        if self._transport is not None:
            self._transport.close()

    async def _ask(self, build, parse):  # noqa: ANN001
        assert self._proto is not None and self._transport is not None
        last: Exception | None = None
        for _ in range(self.retries):
            txid = random.getrandbits(32)
            while not self._proto.queue.empty():
                self._proto.queue.get_nowait()
            self._transport.sendto(build(txid))
            deadline = time.monotonic() + self.timeout
            try:
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise asyncio.TimeoutError
                    data = await asyncio.wait_for(self._proto.queue.get(), left)
                    try:
                        return parse(data, txid)
                    except TrackerError as e:
                        if "transaction id mismatch" in str(e):
                            continue  # a late answer to an earlier try
                        raise
            except asyncio.TimeoutError as e:
                last = e
        raise TrackerError(f"no answer from {self.host}:{self.port}") from last

    async def _connection_id(self) -> int:
        # A connection id is valid for one minute (BEP 15); renew a bit early.
        if self._conn_id is None or time.monotonic() - self._conn_at > 50:
            self._conn_id = await self._ask(connect_request, parse_connect)
            self._conn_at = time.monotonic()
        return self._conn_id

    async def scrape(self, hashes: list[str]) -> dict[str, tuple[int, int, int]]:
        conn = await self._connection_id()
        return await self._ask(
            lambda tx: scrape_request(conn, tx, hashes),
            lambda data, tx: parse_scrape(data, tx, hashes),
        )


async def scrape_tracker(
    url: str,
    hashes: list[str],
    *,
    rate: float = RATE_PER_SECOND,
    batch: int = BATCH,
    timeout: float = TIMEOUT,
) -> dict[str, tuple[int, int, int]]:
    """Scrape every hash on one UDP tracker. Failed batches are skipped and logged."""
    out: dict[str, tuple[int, int, int]] = {}
    failed = 0
    async with UdpTracker(url, timeout=timeout) as tracker:
        for i in range(0, len(hashes), batch):
            chunk = hashes[i : i + batch]
            try:
                out.update(await tracker.scrape(chunk))
            except (TrackerError, OSError) as e:
                failed += 1
                log.debug("scrape batch %d failed on %s: %s", i // batch, url, e)
                if failed >= 10 and not out:
                    raise TrackerError(f"{url} is not answering scrapes") from e
            await asyncio.sleep(1.0 / rate)
    if failed:
        log.warning("%d of %d scrape batches failed on %s", failed, -(-len(hashes) // batch), url)
    return out


# --- results store --------------------------------------------------------------


class ScrapeStore:
    """``{btih: [seeders, completed, leechers, unix_time]}`` persisted under DATA_DIR."""

    def __init__(self, data_dir: str) -> None:
        self.path = os.path.join(data_dir, STORE_NAME)
        self.stats: dict[str, list[int]] = {}
        self.last_run = 0.0
        self._loaded = False

    def load(self) -> None:
        self._loaded = True
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            stats = raw.get("stats") if isinstance(raw, dict) else None
            if isinstance(stats, dict):
                self.stats = {
                    k: [int(x) for x in v]
                    for k, v in stats.items()
                    if isinstance(v, list) and len(v) == 4
                }
            self.last_run = float(raw.get("last_run") or 0)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError) as e:
            log.warning("ignoring unreadable %s: %s", self.path, e)

    def ensure_loaded(self) -> None:
        if not self._loaded:
            self.load()

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = os.path.join(os.path.dirname(self.path), f".{uuid.uuid4().hex}.part")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"last_run": self.last_run, "stats": self.stats}, f, separators=(",", ":"))
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def record(self, results: dict[str, tuple[int, int, int]], now: float) -> None:
        for h, (seeders, completed, leechers) in results.items():
            self.stats[h] = [int(seeders), int(completed), int(leechers), int(now)]

    def info(self, now: float | None = None) -> dict:
        now = now if now is not None else time.time()
        fresh = sum(1 for v in self.stats.values() if now - v[3] <= MAX_AGE_SECONDS)
        return {"last_run": int(self.last_run), "fresh": fresh}


def apply_scrape(
    entries: list[TorrentEntry], store: ScrapeStore, now: float | None = None
) -> list[TorrentEntry]:
    """Entries with fresh tracker counts in place of the list's own."""
    now = now if now is not None else time.time()
    out = []
    for e in entries:
        s = store.stats.get(e.btih)
        if s and now - s[3] <= MAX_AGE_SECONDS:
            e = replace(e, seeders=s[0], leechers=s[2])
        out.append(e)
    return out


async def run_scrape(entries: list[TorrentEntry], store: ScrapeStore, now: float | None = None) -> int:
    """Scrape every in-archive torrent, grouped by its first UDP tracker."""
    now = now if now is not None else time.time()
    by_tracker: dict[str, list[str]] = {}
    for e in entries:
        if not e.in_archive:
            continue
        udp = next((t for t in e.trackers if t.startswith("udp://")), None)
        if udp:
            by_tracker.setdefault(udp, []).append(e.btih)
    total = 0
    for url, hashes in by_tracker.items():
        try:
            results = await scrape_tracker(url, hashes)
        except (TrackerError, OSError, ValueError) as e:
            log.warning("scrape of %s failed: %s", url, e)
            continue
        store.record(results, now)
        total += len(results)
        log.info("scraped %d/%d torrents on %s", len(results), len(hashes), url)
    store.last_run = now
    await asyncio.to_thread(store.save)
    return total


_default: ScrapeStore | None = None


def default_store() -> ScrapeStore:
    global _default
    if _default is None:
        _default = ScrapeStore(os.path.abspath(os.environ.get("DATA_DIR", "/data")))
    return _default


def scrape_enabled() -> bool:
    return (os.environ.get("TRACKER_SCRAPE") or "1").strip().lower() not in {"0", "false", "no", "off"}
