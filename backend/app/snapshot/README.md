# Bundled torrent list snapshot

`torrents-2026-12-10.json.gz` is the full torrent list that Anna's Archive published at
`/dyn/torrents.json` before it went offline on 2026-12-16. It was taken from the Wayback Machine:

    https://web.archive.org/web/20261210013814id_/https://annas-archive.gl/dyn/torrents.json

- 25,505 torrents. Seeder and leecher counts come from Anna's Archive's own tracker scrape,
  last run 2026-12-09.
- The JSON is unchanged apart from compact separators and gzip (`mtime=0`, so rebuilding it
  gives the same bytes).
- Each entry carries `btih` and a `magnet_link`, which is what the app adds. The `url`
  fields point to Anna's Archive servers that no longer exist and are not used.

The app falls back to this file when it has no newer list in `DATA_DIR/torrent-list.json.gz` and
no `TORRENT_LIST_URL` is configured (see `app/torrent_list.py`).
