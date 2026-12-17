"""Contribution size: static (a fixed amount, added once) or dynamic (from free space).

Dynamic mode uses the same budget as meta-share's seed cache:

    effective_free = free + on_disk          (free space as if we held nothing)
    limit          = threshold * effective_free

``effective_free`` does not move when we add or delete torrents (bytes only switch
between "ours" and "free"), so the budget is steady. A pass every minute:

- over budget (something else filled the disk): remove complete torrents, the
  best-seeded first, since the swarm misses those least, until back under;
- under budget: add the least-seeded torrents (the usual selection) into the room.

A torrent counts at its full size from the moment it is added, so a batch that is
still downloading cannot overshoot the budget once it completes. A fixed margin of
free space is never handed out. Pausing downloads pauses adding.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time

from . import settings

log = logging.getLogger("autofill")

MODES = ("dynamic", "static")
DEFAULT_MODE = "dynamic"
DEFAULT_PCT = 70.0
MIN_PCT, MAX_PCT = 1.0, 95.0
INTERVAL_SECONDS = 60
FIRST_PASS_DELAY = 20
# Never hand out the last few GB: the OS, logs and resume data need them.
MARGIN_BYTES = 2 * 1000**3
# Bound one pass; the next pass (a minute later) continues.
MAX_ADDS_PER_PASS = 25
# Ignore room smaller than this (avoids adding one tiny torrent every minute).
MIN_ROOM_BYTES = 1 * 1000**3
# Give space back only past the budget plus this band (max of 1 GB and 1% of the
# budget): a budget filled exactly would otherwise flip-flop with every byte that
# other programs write, removing a torrent one minute and adding one the next.
EVICT_SLACK_PCT = 1.0

state: dict = {
    "mode": DEFAULT_MODE,
    "phase": "starting",  # starting|idle|adding|removing|paused|unknown_free|static|error
    "message": "starting",
    "last_run": None,
    "added_total": 0,
    "removed_total": 0,
}
# btih -> full data size from the torrent list (metadata-pending magnets report 0).
_list_sizes: dict[str, int] = {}
_wake = asyncio.Event()


# --- configuration -------------------------------------------------------------


def _clamp_pct(value) -> float:
    pct = float(value)
    if not (MIN_PCT <= pct <= MAX_PCT):
        raise ValueError(f"free_space_pct must be between {MIN_PCT:g} and {MAX_PCT:g}")
    return pct


def config_from(cur: dict) -> dict:
    """Contribution settings: settings.json > env > defaults."""
    mode = cur.get("contribution_mode") or os.environ.get("CONTRIBUTION_MODE") or DEFAULT_MODE
    mode = str(mode).strip().lower()
    if mode not in MODES:
        mode = DEFAULT_MODE
    try:
        pct = _clamp_pct(cur.get("free_space_pct", os.environ.get("FREE_SPACE_PCT") or DEFAULT_PCT))
    except (TypeError, ValueError):
        pct = DEFAULT_PCT
    cols = cur.get("autofill_collections")
    return {
        "mode": mode,
        "free_space_pct": pct,
        "include_unseeded": bool(cur.get("autofill_include_unseeded", False)),
        "collections": [c for c in cols if isinstance(c, str)] if isinstance(cols, list) else None,
    }


def load_config(data_dir: str) -> dict:
    return config_from(settings.load_settings(data_dir))


def validate_patch(patch: dict) -> dict:
    """settings.json keys for a contribution patch (raises ValueError)."""
    out: dict = {}
    if "mode" in patch:
        mode = str(patch["mode"] or "").strip().lower()
        if mode not in MODES:
            raise ValueError("mode must be dynamic or static")
        out["contribution_mode"] = mode
    if "free_space_pct" in patch:
        out["free_space_pct"] = _clamp_pct(patch["free_space_pct"])
    if "include_unseeded" in patch:
        out["autofill_include_unseeded"] = bool(patch["include_unseeded"])
    if "collections" in patch:
        cols = patch["collections"]
        if cols is not None and not (isinstance(cols, list) and all(isinstance(c, str) for c in cols)):
            raise ValueError("collections must be a list of strings or null")
        out["autofill_collections"] = cols
    return out


def wake() -> None:
    """Run a pass now (settings changed)."""
    _wake.set()


# --- budget ----------------------------------------------------------------------


def on_disk_bytes(t: dict) -> int:
    """Bytes this torrent holds on disk now."""
    for key in ("allocated_bytes", "downloaded"):
        if t.get(key) is not None:
            return max(0, int(t[key]))
    return max(0, int(t.get("size") or 0)) if t.get("is_complete") else 0


def committed_bytes(t: dict, list_sizes: dict[str, int] | None = None) -> int:
    """Bytes this torrent will hold once complete."""
    sizes = _list_sizes if list_sizes is None else list_sizes
    ih = (t.get("infohash") or "").lower()
    return max(int(t.get("size") or 0), int(sizes.get(ih, 0)), on_disk_bytes(t))


def compute_usage(
    torrents: list[dict],
    free: int | None,
    pct: float,
    list_sizes: dict[str, int] | None = None,
) -> dict:
    """The disk figures meta-share reports, plus what is still to download."""
    cache = sum(on_disk_bytes(t) for t in torrents)
    committed = sum(committed_bytes(t, list_sizes) for t in torrents)
    out = {
        "cache_bytes": cache,
        "committed_bytes": committed,
        "free_bytes": None,
        "effective_free_bytes": None,
        "limit_bytes": None,
        "threshold_pct": pct,
        "over_limit": False,
    }
    if free is None:
        return out
    free = max(0, int(free))
    effective = free + cache
    limit = int(effective * pct / 100.0)
    slack = max(MIN_ROOM_BYTES, int(limit * EVICT_SLACK_PCT / 100.0))
    out.update(
        free_bytes=free,
        effective_free_bytes=effective,
        limit_bytes=limit,
        over_limit=committed > limit + slack,
    )
    return out


def room_bytes(usage: dict) -> int:
    """How much more we may add now (budget, and real free space minus pending)."""
    if usage.get("limit_bytes") is None:
        return 0
    budget = usage["limit_bytes"] - usage["committed_bytes"]
    pending = max(0, usage["committed_bytes"] - usage["cache_bytes"])
    real = usage["free_bytes"] - pending - MARGIN_BYTES
    return max(0, min(budget, real))


def pick_evictions(
    torrents: list[dict],
    usage: dict,
    seeders: dict[str, int],
    *,
    protected: set[str] | None = None,
    list_sizes: dict[str, int] | None = None,
) -> list[str]:
    """Infohashes to remove to get back under budget: best-seeded complete first.

    Incomplete torrents are left alone (they are the newest, least-seeded adds);
    so are torrents sharing files with others. Unknown seed counts go last.
    """
    if not usage.get("over_limit") or usage.get("limit_bytes") is None:
        return []
    protected = protected or set()
    pool = []
    for t in torrents:
        ih = (t.get("infohash") or "").lower()
        if not ih or ih in protected or not t.get("is_complete"):
            continue
        seeds = seeders.get(ih)
        if seeds is None and t.get("seeds_total") is not None:
            seeds = int(t["seeds_total"])
        pool.append((seeds if seeds is not None else -1, committed_bytes(t, list_sizes), ih))
    # Most seeders first; among equals, the biggest (frees the most for the least harm).
    pool.sort(key=lambda p: (-p[0], -p[1], p[2]))
    excess = usage["committed_bytes"] - usage["limit_bytes"]
    out: list[str] = []
    for _seeds, size, ih in pool:
        if excess <= 0:
            break
        out.append(ih)
        excess -= size
    return out


# --- the loop --------------------------------------------------------------------


def _set_state(phase: str, message: str, **extra) -> None:
    state.update(phase=phase, message=message, last_run=time.time(), **extra)


async def run_pass() -> None:
    from . import runtime as rt
    from .routes.provision import _available_free
    from .scrape import apply_scrape, default_store
    from .selection import fetch_torrent_list
    from .torrent_list import default_list

    cfg = await asyncio.to_thread(load_config, rt.DATA_DIR)
    state["mode"] = cfg["mode"]
    if cfg["mode"] != "dynamic":
        _set_state("static", "fixed amount: adds only when you start a contribution")
        return
    if rt.provision_state.get("running"):
        _set_state("idle", "waiting for the running contribution to finish")
        return

    async with rt._session_lock:
        sess = rt.session
        backend = rt.TORRENT_BACKEND
    dest = await rt._call_session_object(sess, "default_save_path")
    torrents = await rt._call_session_object(sess, "torrents_status")
    controls = await rt._call_session_object(sess, "controls_state")

    entries = await default_list().get()
    store = default_store()
    await asyncio.to_thread(store.ensure_loaded)
    entries = apply_scrape(entries, store)
    _list_sizes.clear()
    _list_sizes.update({e.btih: int(e.data_size) for e in entries})
    seeders = {e.btih: int(e.seeders) for e in entries}

    free = await _available_free(sess, backend, dest)
    usage = compute_usage(torrents, free, cfg["free_space_pct"])
    if free is None:
        _set_state("unknown_free", "free space unknown for the download destination: not adding")
        return

    if usage["over_limit"]:
        from .pathsafety import shared_content_ids

        shared = shared_content_ids(
            [
                (t["infohash"].lower(), t.get("save_path") or "", t.get("name") or "")
                for t in torrents
                if t.get("infohash")
            ]
        )
        victims = pick_evictions(torrents, usage, seeders, protected=shared)
        if not victims:
            _set_state("idle", "over budget, but nothing complete can be removed yet")
            return
        async with rt._session_lock:
            if rt.session is not sess:
                return
            result = await asyncio.to_thread(rt._locked_call, sess.remove_torrents, victims, True)
        removed = int((result or {}).get("removed") or 0)
        state["removed_total"] += removed
        rt._clear_snapshot_cache()
        log.info("dynamic: over budget, removed %d best-seeded torrents", removed)
        _set_state("removing", f"over budget: removed {removed} well-seeded torrents")
        return

    if controls.get("downloads_paused"):
        _set_state("paused", "downloads paused: not adding")
        return

    room = room_bytes(usage)
    if room < MIN_ROOM_BYTES:
        _set_state("idle", "budget full")
        return
    known = {(t.get("infohash") or "").lower() for t in torrents}
    picks = await fetch_torrent_list(
        room / 1000**4,
        exclude_btih=known,
        collections=cfg["collections"],
        include_unseeded=cfg["include_unseeded"],
    )
    added = 0
    for entry in picks[:MAX_ADDS_PER_PASS]:
        if rt.provision_state.get("running"):
            break
        try:
            ih = await rt._call_session_object(sess, "add_magnet", entry.magnet_link, None, preallocate=False)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("dynamic: add failed for %s: %s", entry.btih, e)
            continue
        if ih:
            added += 1
    state["added_total"] += added
    if added:
        rt._clear_snapshot_cache()
        log.info("dynamic: added %d torrents (room %.1f GB)", added, room / 1000**3)
        _set_state("adding", f"added {added} least-seeded torrents")
    else:
        _set_state("idle", "budget full" if not picks else "nothing more to add")


async def loop() -> None:
    try:
        await asyncio.wait_for(_wake.wait(), timeout=FIRST_PASS_DELAY)
    except asyncio.TimeoutError:
        pass
    while True:
        _wake.clear()
        try:
            await run_pass()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("dynamic pass failed: %s", e)
            _set_state("error", f"last pass failed: {e}")
        try:
            await asyncio.wait_for(_wake.wait(), timeout=INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            pass


def snapshot_usage(torrents: list[dict], g: dict) -> dict:
    """Usage for the status payload (cheap: reuses the snapshot's own figures)."""
    try:
        from . import runtime as rt

        cfg = config_from(settings.load_settings(rt.DATA_DIR))
    except Exception:  # noqa: BLE001
        cfg = config_from({})
    free = g.get("disk_free") if g.get("disk_free_known") is not False else None
    usage = compute_usage(torrents, free, cfg["free_space_pct"])
    return {
        **usage,
        "mode": cfg["mode"],
        "include_unseeded": cfg["include_unseeded"],
        "autofill": {k: state[k] for k in ("phase", "message", "last_run", "added_total", "removed_total")},
    }
