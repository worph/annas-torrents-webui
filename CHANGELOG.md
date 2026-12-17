# Changelog

All notable changes to this project are documented here. Releases should use
annotated Git tags (`vX.Y.Z`) and GitHub Release notes that match this file.

The GHCR image `ghcr.io/worph/annas-torrents-webui:latest` tracks `main` and
version tags — **pin a semver tag** for production, not `latest`.

## 1.4.0 — 2026-12-17

- New layout: the main page is the Impact card (Share is now inside it) and the
  torrent table. A top bar holds one play/pause button for everything and
  compact live figures (rates, peers, disk use against the budget).
- Settings is now a tabbed window: Contribution, Transfers (separate pause and
  speed limits), Storage (free-space tool), Connection.
- Fix: the "You're viewing a volunteer's seedbox" banner meant for `/view` also
  showed on the owner's page (a `display` rule beat the `hidden` attribute).
- README: which paths a login gate must pass for a public `/view`.

## 1.3.1 — 2026-12-17

- Dynamic mode gives space back only once over budget by more than 1% of it
  (at least 1 GB). A budget filled exactly no longer flip-flops (remove one
  torrent, add one back) with every byte other programs write.

## 1.3.0 — 2026-12-17

- **Use free space** (new default): keeps a share of the disk's free space (70%)
  filled with the least-seeded torrents and gives space back, best-seeded first,
  when the disk fills up. Same budget as meta-share's seed cache:
  `limit = pct × (free + on disk)`. Checked every minute; Pause download pauses it.
- **Fixed amount**: the previous behaviour, one switch away.
- A disk line under Contribute shows meta-share's figures (using, free, budget,
  % used, % of free space); `/api/status` carries them under `usage`.
- `GET/PUT /api/contribution`; env `CONTRIBUTION_MODE`, `FREE_SPACE_PCT`.

## 1.2.4 — 2026-12-17

- The container's startup warning about an empty `API_TOKEN` no longer fires
  when `BEHIND_AUTH_GATE=1`.

## 1.2.3 — 2026-12-17

- `BEHIND_AUTH_GATE=1`: when a login gate (SSO / AppShield) is the only way to
  reach the app, it is the authentication; no `API_TOKEN` to paste in Settings.
- State-changing API requests sent by a browser from another site are refused
  (`403`), checked with `Sec-Fetch-Site`, else `Origin`, in every mode.

## 1.2.2 — 2026-12-17

- Share messages no longer end with an `annas-archive.pk` link (used when no
  `/view` link is configured); the README drops its two links to that domain.

## 1.2.1 — 2026-12-17

- Removed the header's **Donate to Anna's Archive** link (`annas-archive.pk/donate`):
  Anna's Archive is offline and says it cannot receive donations, and the domain
  could pass to someone else.

## 1.2.0 — 2026-12-17

- **Own tracker scrape**: once a day the app asks each torrent's UDP tracker
  (BEP 15, batches of 70) for seeders and leechers, about 250 requests for the
  whole list. Fresh results (under 7 days) replace the list's frozen counts in
  selection. Stored in `DATA_DIR/scrape.json`; `TRACKER_SCRAPE=0` turns it off.
- **Include unseeded torrents** (Advanced, off by default): also pick torrents
  with no known seeder. Upstream always skipped them; with live counts they are
  the most at risk, but some may never finish downloading.
- The Impact card shows the date of the last scrape.

## 1.1.0 — 2026-12-17

Anna's Archive went offline on 2026-12-16; every mirror now answers 404, so
selection, collections and coverage all stopped working. This release removes
the dependency on its servers.

- **Bundled torrent list**: the full `torrents.json` (25,505 torrents) from the
  Wayback Machine copy of 2026-12-10 ships in the image (`backend/app/snapshot/`).
- **`TORRENT_LIST_URL`** (optional): a newer list in the same shape, checked at
  most daily and saved to `DATA_DIR/torrent-list.json.gz`. A failing URL never
  replaces a good list.
- **Local selection**: a port of upstream `generate_torrents` scoring (CC0).
  Torrents you already seed are skipped, and collection filters apply before the
  budget is filled.
- **Magnet adds** for both backends. libtorrent saves the `.torrent` once metadata
  arrives (infohash-checked) and re-adds pending magnets after a restart.
- **Coverage** now counts every current, released torrent, including unseeded
  ones that the old endpoint left out of the denominator.
- Removed the Anna's Archive mirror domains and the `.torrent` download code.
- The Impact card shows which list is in use and how old its seed counts are.
- CI: pin the test job to `ubuntu-24.04`; `ubuntu-latest` now ships Python 3.14,
  which cannot install the pinned `pydantic-core`.

## Unreleased

### Bug fixes (deep hunt)
- Libtorrent empty `remove_torrents` no longer claims `files_deleted: true`.
- Frontend: Settings/reconnect no longer leaves provision button stuck (`provisionInFlight`); space free / remove modal recover from interrupted requests.
- CI: container smoke with required `API_TOKEN`; Playwright checks SSE ticket one-shot (without hanging on the event stream).

### Security / trust
- Public `/view` snapshot no longer includes host disk capacity fields.
- Minimal CSP and browser hardening headers on responses.
- README “Exposing safely” checklist.

### Honesty / ops
- Provision refuses unknown free space unless `allow_unknown_disk` is confirmed.
- qBittorrent removals never report `files_deleted: true` without verification.
- Space planner considers best triples to reduce overshoot; preview warns more clearly.
- Document native Windows delete TOCTOU residual.

### Onboarding
- GHCR pull quickstart, Windows Docker notes, `.env.example`, entrypoint chown/token messages.

### Release / community
- Playwright e2e runs with required `API_TOKEN`.
- CONTRIBUTING, SECURITY, CoC, issue/PR templates.
- Libtorrent rates decay to 0 after consecutive `session_stats` misses.
- Optional `TRUST_PROXY_HEADERS` for public SSE IP caps behind a proxy.
