"""Torrent entries and local selection of what to seed next.

Anna's Archive used to pick torrents server-side (``/dyn/generate_torrents``).
It went offline on 2026-12-16, so the same algorithm now runs here, over the
full list kept by :mod:`app.torrent_list` (bundled snapshot, cached copy, or an
optional ``TORRENT_LIST_URL``). Torrents are added by magnet link: the
``.torrent`` download URLs in the list pointed at Anna's Archive servers.

``select_torrents`` is a port of upstream ``generate_torrents_page`` in
``allthethings/dyn/views.py`` (Anna's Archive source code, CC0).
"""

from __future__ import annotations

import hashlib
import math
import random
import re
from dataclasses import dataclass
from urllib.parse import quote, urljoin, urlsplit

import httpx

# A very large target used to pull the *whole* index for coverage denominators.
FULL_INDEX_TB = 100_000

# Tracker every Anna's Archive magnet carried; used when an entry has no magnet.
DEFAULT_TRACKERS = ("udp://tracker.opentrackr.org:1337/announce",)

_HEX40 = re.compile(r"^[0-9a-f]{40}$")


def _as_int(value: object, field: str) -> int:
    try:
        out = int(value or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError) as e:
        raise ValueError(f"torrent entry has invalid {field}") from e
    return out


def make_magnet(btih: str, name: str = "", trackers: tuple[str, ...] | list[str] = DEFAULT_TRACKERS) -> str:
    """Build a v1 magnet URI from an infohash, display name and trackers."""
    parts = [f"xt=urn:btih:{btih}"]
    if name:
        parts.append("dn=" + quote(name, safe=""))
    parts.extend("tr=" + quote(t, safe=":/") for t in trackers)
    return "magnet:?" + "&".join(parts)


@dataclass
class TorrentEntry:
    """One entry of the full torrent list (Anna's Archive ``torrents.json`` shape)."""

    display_name: str
    btih: str  # bittorrent info hash — stable join/dedup key
    data_size: int  # actual content size in bytes (what we download & seed)
    torrent_size: int  # size of the .torrent metadata file itself
    top_level_group: str  # e.g. "external"
    group: str  # e.g. "libgen_li_magazines"
    seeders: int
    leechers: int
    magnet_link: str = ""
    url: str = ""  # historical .torrent URL; Anna's Archive servers are gone
    embargo: bool = False
    obsolete: bool = False
    is_metadata: bool = False
    stats_scraped_at: str = ""
    sort_score: float = 0.0

    @classmethod
    def from_json(cls, d: dict) -> "TorrentEntry":
        if not isinstance(d, dict):
            raise ValueError("torrent entry is not an object")
        if not isinstance(d.get("display_name"), str):
            raise ValueError("torrent entry has no display name")
        data_size = _as_int(d.get("data_size"), "data_size")
        torrent_size = _as_int(d.get("torrent_size"), "torrent_size")
        if torrent_size < 0:
            raise ValueError("torrent entry has negative torrent_size")
        if data_size <= 0:
            raise ValueError("torrent entry has non-positive data_size")
        btih = d.get("btih", "")
        if not isinstance(btih, str):
            btih = ""
        btih = btih.strip().lower()
        if not _HEX40.match(btih):
            raise ValueError("torrent entry has invalid btih")
        magnet = d.get("magnet_link") if isinstance(d.get("magnet_link"), str) else ""
        magnet = magnet.strip()
        # A magnet must name this entry's infohash, or we would add something else.
        if not magnet.lower().startswith("magnet:?") or f"urn:btih:{btih}" not in magnet.lower():
            magnet = make_magnet(btih, d["display_name"])
        sort_score = d.get("total_sort_score", 0.0)
        try:
            sort_score = float(sort_score)
        except (TypeError, ValueError):
            sort_score = 0.0
        if not math.isfinite(sort_score):
            sort_score = 0.0
        url = d.get("url") if isinstance(d.get("url"), str) else ""
        scraped = d.get("stats_scraped_at")
        return cls(
            display_name=d["display_name"],
            btih=btih,
            data_size=data_size,
            torrent_size=torrent_size,
            top_level_group=str(d.get("top_level_group_name") or ""),
            group=str(d.get("group_name") or ""),
            seeders=max(0, _as_int(d.get("seeders"), "seeders")),
            leechers=max(0, _as_int(d.get("leechers"), "leechers")),
            magnet_link=magnet,
            url=url.strip(),
            embargo=bool(d.get("embargo")),
            obsolete=bool(d.get("obsolete")),
            is_metadata=bool(d.get("is_metadata")),
            stats_scraped_at=scraped if isinstance(scraped, str) else "",
            sort_score=sort_score,
        )

    @property
    def collection(self) -> str:
        """A stable collection key used for filtering in the UI."""
        return f"{self.top_level_group}/{self.group}" if self.group else self.top_level_group

    @property
    def in_archive(self) -> bool:
        """Counts toward the archive size: current (not obsolete) and released (not embargoed)."""
        return not self.obsolete and not self.embargo

    @property
    def trackers(self) -> list[str]:
        from urllib.parse import parse_qs

        query = self.magnet_link.split("?", 1)[1] if "?" in self.magnet_link else ""
        found = [t for t in parse_qs(query).get("tr", []) if t]
        return found or list(DEFAULT_TRACKERS)


def is_seed_candidate(entry: TorrentEntry, *, include_unseeded: bool = False) -> bool:
    """Upstream filter: skip embargoed, obsolete, unseeded and Anna's own (``other_aa``).

    ``include_unseeded`` keeps torrents with no known seeder: they are the most at
    risk, but may never finish downloading.
    """
    return (
        not entry.embargo
        and not entry.obsolete
        and (include_unseeded or entry.seeders > 0)
        and entry.top_level_group != "other_aa"
    )


def select_torrents(
    entries: list[TorrentEntry],
    max_tb: float,
    *,
    exclude_btih: set[str] | None = None,
    collections: list[str] | None = None,
    include_unseeded: bool = False,
    rng: random.Random | None = None,
) -> list[TorrentEntry]:
    """Pick the torrents most in need of seeding, within ``max_tb`` decimal TB.

    Same scoring as upstream: ``(seeders + 0.1 * leechers) * (avg_size / size)``
    plus a random 0..2 so volunteers spread out; lowest score first (least
    seeded per byte). Fill greedily, skipping torrents that do not fit.

    Differences from upstream: torrents in ``exclude_btih`` (already seeding) and
    outside ``collections`` are dropped *before* filling the budget.
    """
    if not math.isfinite(max_tb) or not 0 < max_tb <= FULL_INDEX_TB:
        raise ValueError(f"max_tb must be finite and between 0 and {FULL_INDEX_TB} TB")
    rng = rng or random.Random()
    exclude = {h.lower() for h in (exclude_btih or set())}
    wanted = set(collections or [])
    pool: list[TorrentEntry] = []
    seen: set[str] = set()
    for e in entries:
        if not is_seed_candidate(e, include_unseeded=include_unseeded) or e.btih in exclude or e.btih in seen:
            continue
        if wanted and e.collection not in wanted and e.top_level_group not in wanted:
            continue
        seen.add(e.btih)
        pool.append(e)
    if not pool:
        return []
    avg_size = sum(e.data_size for e in pool) / len(pool)
    scored: list[tuple[float, TorrentEntry]] = []
    for e in pool:
        # Inverted on purpose: big torrents rank as if they had fewer seeders per byte.
        multiplier = avg_size / e.data_size
        score = (e.seeders + 0.1 * e.leechers) * multiplier + rng.random() * 2.0
        scored.append((score, e))
    scored.sort(key=lambda pair: pair[0])
    max_bytes = 1_000_000_000_000 * max_tb
    total = 0
    out: list[TorrentEntry] = []
    for score, e in scored:
        if total + e.data_size >= max_bytes:
            continue
        total += e.data_size
        e.sort_score = score
        out.append(e)
    return out


async def fetch_torrent_list(
    max_tb: float,
    *,
    exclude_btih: set[str] | None = None,
    collections: list[str] | None = None,
    include_unseeded: bool = False,
) -> list[TorrentEntry]:
    """Prioritized torrents for a target size, selected locally from the full list.

    Seeder counts from our own tracker scrape (when fresh) replace the list's.
    """
    if not math.isfinite(max_tb) or not 0 < max_tb <= FULL_INDEX_TB:
        raise ValueError(f"max_tb must be finite and between 0 and {FULL_INDEX_TB} TB")
    import asyncio

    from .scrape import apply_scrape, default_store
    from .torrent_list import default_list

    entries = await default_list().get()
    store = default_store()
    await asyncio.to_thread(store.ensure_loaded)
    entries = apply_scrape(entries, store)
    return select_torrents(
        entries,
        max_tb,
        exclude_btih=exclude_btih,
        collections=collections,
        include_unseeded=include_unseeded,
    )


def _parse_bencode(data: bytes, pos: int = 0, depth: int = 0) -> tuple[object, int]:
    """Parse enough bencode to validate metadata without trusting its contents."""
    if depth > 100 or pos >= len(data):
        raise ValueError("invalid bencode")
    token = data[pos : pos + 1]
    if token == b"i":
        end = data.find(b"e", pos + 1)
        if end < 0:
            raise ValueError("unterminated integer")
        raw = data[pos + 1 : end]
        if not raw or (raw.startswith(b"0") and raw != b"0") or raw.startswith(b"-0"):
            raise ValueError("invalid integer")
        int(raw)
        return int(raw), end + 1
    if token == b"l":
        items = []
        pos += 1
        while pos < len(data) and data[pos : pos + 1] != b"e":
            item, pos = _parse_bencode(data, pos, depth + 1)
            items.append(item)
        if pos >= len(data):
            raise ValueError("unterminated list")
        return items, pos + 1
    if token == b"d":
        items: dict[bytes, object] = {}
        pos += 1
        while pos < len(data) and data[pos : pos + 1] != b"e":
            key, pos = _parse_bencode(data, pos, depth + 1)
            if not isinstance(key, bytes):
                raise ValueError("dictionary key is not bytes")
            if key in items:
                raise ValueError("duplicate dictionary key")
            value, pos = _parse_bencode(data, pos, depth + 1)
            items[key] = value
        if pos >= len(data):
            raise ValueError("unterminated dictionary")
        return items, pos + 1
    if token.isdigit():
        colon = data.find(b":", pos)
        if colon < 0:
            raise ValueError("invalid byte string")
        size_raw = data[pos:colon]
        if not size_raw or (len(size_raw) > 1 and size_raw.startswith(b"0")):
            raise ValueError("invalid byte string length")
        size = int(size_raw)
        start = colon + 1
        end = start + size
        if size < 0 or end > len(data):
            raise ValueError("byte string exceeds payload")
        return data[start:end], end
    raise ValueError("unknown bencode token")


def _torrent_info_slice(data: bytes) -> tuple[int, int]:
    """Return (start, end) of the raw info dictionary in a torrent payload."""
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("torrent metadata is too large")
    if data[:1] != b"d":
        raise ValueError("torrent is not a bencoded dictionary")
    pos = 1
    info_start = None
    info_end = None
    while pos < len(data) and data[pos : pos + 1] != b"e":
        key, pos = _parse_bencode(data, pos)
        if not isinstance(key, bytes):
            raise ValueError("dictionary key is not bytes")
        value_start = pos
        _, pos = _parse_bencode(data, pos)
        if key == b"info":
            if info_start is not None:
                raise ValueError("torrent has duplicate info dictionary")
            info_start, info_end = value_start, pos
    if pos >= len(data) or data[pos : pos + 1] != b"e" or info_start is None or info_end is None:
        raise ValueError("torrent has no info dictionary")
    if pos + 1 != len(data):
        raise ValueError("torrent has trailing data after dictionary")
    return info_start, info_end


def _torrent_infohash(data: bytes) -> str:
    """Return the v1 infohash from a valid top-level torrent dictionary."""
    info_start, info_end = _torrent_info_slice(data)
    return hashlib.sha1(data[info_start:info_end]).hexdigest()


def _torrent_content_size(data: bytes) -> int:
    """Total content bytes from the info dict (single- or multi-file)."""
    info_start, info_end = _torrent_info_slice(data)
    info, _ = _parse_bencode(data, info_start)
    if not isinstance(info, dict):
        raise ValueError("torrent info is not a dictionary")
    if b"length" in info:
        length = int(info[b"length"])
        if length < 0:
            raise ValueError("torrent length is negative")
        return length
    files = info.get(b"files")
    if not isinstance(files, list):
        raise ValueError("torrent has no length or files")
    total = 0
    for item in files:
        if not isinstance(item, dict) or b"length" not in item:
            raise ValueError("torrent file entry has no length")
        length = int(item[b"length"])
        if length < 0:
            raise ValueError("torrent file length is negative")
        total += length
    return total


def _validate_https_host(url: str, allowed_hosts: set[str]) -> None:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme != "https" or host not in allowed_hosts:
        raise ValueError("URL is outside the trusted HTTPS hosts")


async def _trusted_get(
    client: httpx.AsyncClient,
    url: str,
    max_bytes: int,
    allowed_hosts: set[str],
) -> tuple[str, bytes]:
    """Stream a GET restricted to ``allowed_hosts``; abort past ``max_bytes``.

    Returns ``(final_url, body)``. Redirect targets must stay on allowed hosts.
    """
    allowed = {h.lower().rstrip(".") for h in allowed_hosts}
    for _ in range(4):
        _validate_https_host(url, allowed)
        async with client.stream("GET", url, follow_redirects=False) as response:
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if not location:
                    raise ValueError("server returned an empty redirect")
                url = urljoin(str(response.url), location)
                continue
            response.raise_for_status()
            cl = response.headers.get("content-length")
            if cl and cl.isdigit() and int(cl) > max_bytes:
                raise ValueError(f"response exceeds the {max_bytes} byte limit")
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"response exceeds the {max_bytes} byte limit")
                chunks.append(chunk)
            return str(response.url), b"".join(chunks)
    raise ValueError("too many redirects")


async def _trusted_get_bytes(
    client: httpx.AsyncClient,
    url: str,
    max_bytes: int,
    allowed_hosts: set[str],
) -> bytes:
    _url, body = await _trusted_get(client, url, max_bytes, allowed_hosts)
    return body
