"""API auth, cross-site request check, and public (/view) snapshot redaction.

Two ways to run:
- standalone: API_TOKEN protects the private API (pasted once in Settings);
- behind a login gate (BEHIND_AUTH_GATE=1): the gate in front authenticates
  every request, so no token is needed. ALLOW_UNAUTHENTICATED_API=1 is the same
  switch, meant for trusted local development.
Either way, state-changing requests from another site are refused.
"""

from __future__ import annotations

import os
import secrets
import time
from typing import Callable
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

_TRUE_VALUES = frozenset({"1", "true", "yes"})


def _env_flag(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in _TRUE_VALUES


API_TOKEN = (os.environ.get("API_TOKEN") or "").strip()
BEHIND_AUTH_GATE = _env_flag("BEHIND_AUTH_GATE")
ALLOW_UNAUTHENTICATED_API = _env_flag("ALLOW_UNAUTHENTICATED_API") or BEHIND_AUTH_GATE

_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# Paths that never require a token.
_PUBLIC_PREFIXES = ("/api/public/",)
_PUBLIC_EXACT = {"/", "/view", "/favicon.ico"}
_SSE_TICKET_TTL = 60.0
_SSE_TICKET_MAX = 64
_SSE_TICKETS: dict[str, float] = {}


def auth_required() -> bool:
    return bool(API_TOKEN) or not ALLOW_UNAUTHENTICATED_API


def auth_configured() -> bool:
    return bool(API_TOKEN)


def token_ok(request: Request) -> bool:
    if not API_TOKEN:
        return ALLOW_UNAUTHENTICATED_API
    got = (request.headers.get("X-API-Token") or "").strip()
    if not got:
        auth = request.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            got = auth[7:].strip()
    if not got or len(got) != len(API_TOKEN):
        return False
    return secrets.compare_digest(got, API_TOKEN)


def issue_sse_ticket() -> str | None:
    """Create a short-lived, one-use ticket for browsers that cannot set SSE headers."""
    if not API_TOKEN:
        return None
    now = time.monotonic()
    for ticket, expires in list(_SSE_TICKETS.items()):
        if expires <= now:
            _SSE_TICKETS.pop(ticket, None)
    # Cap outstanding tickets so a stolen token cannot fill memory unboundedly.
    while len(_SSE_TICKETS) >= _SSE_TICKET_MAX:
        oldest = min(_SSE_TICKETS, key=_SSE_TICKETS.get)
        _SSE_TICKETS.pop(oldest, None)
    ticket = secrets.token_urlsafe(24)
    _SSE_TICKETS[ticket] = now + _SSE_TICKET_TTL
    return ticket


def _sse_ticket_ok(request: Request) -> bool:
    if request.method.upper() != "GET" or request.url.path != "/api/events":
        return False
    ticket = (request.query_params.get("ticket") or "").strip()
    if not ticket:
        return False
    expires = _SSE_TICKETS.pop(ticket, None)
    return bool(expires and expires > time.monotonic())


def _origin_hosts(request: Request) -> set[str]:
    """Hosts this request may legitimately come from (lower-case host[:port])."""
    hosts: set[str] = set()
    for name in ("host", "x-forwarded-host"):
        for value in (request.headers.get(name) or "").split(","):
            if value.strip():
                hosts.add(value.strip().lower())
    for url in (os.environ.get("PUBLIC_URL") or "").replace(",", " ").split():
        netloc = urlsplit(url).netloc.lower()
        if netloc:
            hosts.add(netloc)
    return hosts


def is_cross_site(request: Request) -> bool:
    """True for a browser request another site triggered (CSRF).

    Browsers send Sec-Fetch-Site on every fetch; older ones send Origin on
    POST. A request with neither (curl, scripts) is not a browser forgery.
    """
    site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if site:
        return site not in {"same-origin", "none"}
    origin = (request.headers.get("origin") or "").strip().lower()
    if not origin:
        return False
    if origin == "null":
        return True
    netloc = urlsplit(origin).netloc
    if not netloc:
        return True
    hosts = _origin_hosts(request)
    # Compare with and without default ports.
    bare = {h.rsplit(":", 1)[0] if h.endswith((":80", ":443")) else h for h in hosts}
    n = netloc.rsplit(":", 1)[0] if netloc.endswith((":80", ":443")) else netloc
    return n not in bare


def _is_public_path(path: str) -> bool:
    import posixpath

    # Normalize so /api/public/../config cannot prefix-match as public.
    path = posixpath.normpath(path or "/")
    if not path.startswith("/"):
        path = "/" + path
    if path in _PUBLIC_EXACT:
        return True
    if path.startswith("/assets/") or path.startswith("/static/"):
        return True
    if path == "/api/healthz":
        return True
    return any(path == p or path.startswith(p) for p in _PUBLIC_PREFIXES)


class ApiTokenMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: Callable):
        path = request.url.path
        if _is_public_path(path) or not path.startswith("/api/"):
            return await call_next(request)
        if request.method.upper() in _UNSAFE_METHODS and is_cross_site(request):
            return JSONResponse(
                {"detail": "cross-site request refused"},
                status_code=403,
                headers={"Cache-Control": "no-store"},
            )
        if not API_TOKEN and not ALLOW_UNAUTHENTICATED_API:
            return JSONResponse(
                {"detail": "API_TOKEN must be configured"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        if not token_ok(request) and not _sse_ticket_ok(request):
            return JSONResponse(
                {"detail": "unauthorized"},
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response


def redact_snapshot(snap: dict) -> dict:
    """Public /view snapshot: contribution + activity only — no host capacity.

    Keeps rates, lifetime totals, torrent/peer counts, and archive coverage so
    sharing still shows impact. Drops disk_free / disk_total / disk_free_known
    so volunteer boxes are harder to fingerprint by free capacity.

    Pause/limit aggregates are included so /view can show whether the seedbox
    is paused without exposing private control chrome or paths.
    """
    g = snap.get("global") or {}
    raw_coverage = snap.get("coverage") or {}
    coverage = {
        key: raw_coverage[key]
        for key in ("seeded_bytes", "total_bytes", "percent", "index_ready")
        if key in raw_coverage
    }
    ctrl = snap.get("controls") or {}
    return {
        "connection": snap.get("connection"),
        "coverage": coverage,
        "global": {
            "download_rate": g.get("download_rate", 0),
            "upload_rate": g.get("upload_rate", 0),
            "total_upload": g.get("total_upload", 0),
            "total_download": g.get("total_download", 0),
            "committed_bytes": g.get("committed_bytes", 0),
            "num_torrents": g.get("num_torrents", 0),
            "num_peers": g.get("num_peers", 0),
            "backend_ok": g.get("backend_ok", True),
        },
        # Aggregates only — no per-torrent names or swarm detail on /view.
        "torrents": [],
        "provision": {"running": False, "phase": "idle", "message": "idle"},
        "controls": {
            "seeding_paused": bool(ctrl.get("seeding_paused", False)),
            "downloads_paused": bool(ctrl.get("downloads_paused", False)),
            "upload_limit": int(ctrl.get("upload_limit", -1)),
            "download_limit": int(ctrl.get("download_limit", -1)),
        },
        "public": True,
    }


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Browser hardening for the control-plane UI (CSP + clickjacking)."""

    async def dispatch(self, request: Request, call_next: Callable):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        # localStorage token + inline-free static JS/CSS; allow SSE/fetch same-origin.
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'",
        )
        return response
