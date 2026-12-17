"""The full torrent list, held locally so the app needs no Anna's Archive server.

Sources, in order of preference:

1. ``TORRENT_LIST_URL`` (optional): an HTTPS URL serving the Anna's Archive
   ``torrents.json`` shape (plain or gzipped JSON list), e.g. a community mirror.
   Fetched at most once a day; a good copy is saved to the cache.
2. ``DATA_DIR/torrent-list.json.gz``: the last list fetched from that URL.
3. The snapshot bundled in ``app/snapshot`` (2026-12-10, from the Wayback Machine).

A failing URL never replaces a list we already have.
"""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import logging
import os
import time
import uuid
from urllib.parse import urlsplit

import httpx

from .selection import TorrentEntry, _trusted_get_bytes

log = logging.getLogger("torrent_list")

SNAPSHOT_PATH = os.path.join(os.path.dirname(__file__), "snapshot", "torrents-2026-12-10.json.gz")
SNAPSHOT_DATE = "2026-12-10"
CACHE_NAME = "torrent-list.json.gz"
URL_REFRESH_SECONDS = 24 * 3600
URL_RETRY_SECONDS = 3600
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024
MAX_JSON_BYTES = 256 * 1024 * 1024
MAX_ENTRIES = 200_000


def _decode(raw: bytes) -> list:
    """Bytes (gzip or plain) → JSON list, with size and shape limits."""
    if raw[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as f:
            raw = f.read(MAX_JSON_BYTES + 1)
        if len(raw) > MAX_JSON_BYTES:
            raise ValueError("torrent list is too large once decompressed")
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError("torrent list is not a JSON list")
    if len(data) > MAX_ENTRIES:
        raise ValueError("torrent list has too many entries")
    return data


def _parse(data: list) -> list[TorrentEntry]:
    entries: list[TorrentEntry] = []
    seen: set[str] = set()
    skipped = 0
    for d in data:
        try:
            e = TorrentEntry.from_json(d)
        except (ValueError, TypeError, OverflowError):
            skipped += 1
            continue
        if e.btih in seen:
            continue
        seen.add(e.btih)
        entries.append(e)
    if not entries:
        raise ValueError("torrent list has no usable entries")
    if skipped:
        log.info("skipped %d malformed torrent list entries", skipped)
    return entries


def _as_of(entries: list[TorrentEntry], fallback: str) -> str:
    stamps = [e.stats_scraped_at for e in entries if e.stats_scraped_at]
    return max(stamps)[:10] if stamps else fallback


class TorrentList:
    def __init__(self, data_dir: str, url: str | None = None, snapshot_path: str = SNAPSHOT_PATH) -> None:
        self.data_dir = data_dir
        self.url = (url or "").strip()
        self.snapshot_path = snapshot_path
        self._entries: list[TorrentEntry] = []
        self._source = ""
        self._as_of = ""
        self._last_url_attempt = 0.0
        self._last_url_success = 0.0
        self._lock = asyncio.Lock()

    @property
    def cache_path(self) -> str:
        return os.path.join(self.data_dir, CACHE_NAME)

    def info(self) -> dict:
        """Where the list came from and how old its seeder counts are."""
        return {
            "source": self._source or "none",
            "as_of": self._as_of,
            "entries": len(self._entries),
            "url_configured": bool(self.url),
        }

    def _load_local(self) -> None:
        if os.path.isfile(self.cache_path):
            try:
                with open(self.cache_path, "rb") as f:
                    entries = _parse(_decode(f.read()))
                self._set(entries, "cache", self._as_of)
                self._last_url_success = os.path.getmtime(self.cache_path)
                return
            except (OSError, ValueError) as e:
                log.warning("ignoring unreadable cached torrent list: %s", e)
        with open(self.snapshot_path, "rb") as f:
            entries = _parse(_decode(f.read()))
        self._set(entries, "snapshot", SNAPSHOT_DATE)

    def _set(self, entries: list[TorrentEntry], source: str, fallback_date: str) -> None:
        self._entries = entries
        self._source = source
        self._as_of = _as_of(entries, fallback_date)
        log.info("torrent list: %d entries from %s (as of %s)", len(entries), source, self._as_of)

    def _save_cache(self, raw: bytes) -> None:
        os.makedirs(self.data_dir, exist_ok=True)
        tmp = os.path.join(self.data_dir, f".{uuid.uuid4().hex}.part")
        payload = raw if raw[:2] == b"\x1f\x8b" else gzip.compress(raw, mtime=0)
        try:
            with open(tmp, "wb") as f:
                f.write(payload)
            os.replace(tmp, self.cache_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    async def _refresh_from_url(self, now: float) -> None:
        self._last_url_attempt = now
        host = (urlsplit(self.url).hostname or "").lower()
        try:
            async with httpx.AsyncClient(timeout=120.0, follow_redirects=False) as client:
                raw = await _trusted_get_bytes(client, self.url, MAX_DOWNLOAD_BYTES, {host})
            entries = await asyncio.to_thread(lambda: _parse(_decode(raw)))
            await asyncio.to_thread(self._save_cache, raw)
        except Exception as e:  # noqa: BLE001 — keep whatever list we already have
            log.warning("torrent list URL failed, keeping %s list: %s", self._source or "no", e)
            return
        self._last_url_success = now
        self._set(entries, "url", self._as_of)

    async def get(self, *, force_url: bool = False, now: float | None = None) -> list[TorrentEntry]:
        """The full list. Loads local data first, then refreshes from the URL when due."""
        now = now if now is not None else time.time()
        async with self._lock:
            if not self._entries:
                await asyncio.to_thread(self._load_local)
            if self.url:
                due = now - self._last_url_success >= URL_REFRESH_SECONDS
                backoff = now - self._last_url_attempt < URL_RETRY_SECONDS
                if force_url or (due and not backoff):
                    await self._refresh_from_url(now)
            return self._entries


_default: TorrentList | None = None


def default_list() -> TorrentList:
    global _default
    if _default is None:
        data_dir = os.path.abspath(os.environ.get("DATA_DIR", "/data"))
        _default = TorrentList(data_dir, os.environ.get("TORRENT_LIST_URL"))
    return _default
