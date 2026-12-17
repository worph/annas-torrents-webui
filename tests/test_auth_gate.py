"""BEHIND_AUTH_GATE mode and the cross-site (CSRF) check."""

import os
import sys
import unittest

os.environ.setdefault("DATA_DIR", os.path.join(os.environ.get("TEMP", "/tmp"), "aa-auth-gate"))
os.environ.setdefault("TORRENT_PORT", "0")
os.environ.setdefault("ALLOW_UNAUTHENTICATED_API", "1")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import auth  # noqa: E402


def _client() -> TestClient:
    app = FastAPI()
    app.add_middleware(auth.ApiTokenMiddleware)

    @app.post("/api/thing")
    def post_thing():
        return {"ok": True}

    @app.get("/api/thing")
    def get_thing():
        return {"ok": True}

    return TestClient(app, base_url="https://seed.example")


class CrossSiteTests(unittest.TestCase):
    def setUp(self):
        self.prev = (auth.API_TOKEN, auth.ALLOW_UNAUTHENTICATED_API)
        auth.API_TOKEN, auth.ALLOW_UNAUTHENTICATED_API = "", True
        self.c = _client()

    def tearDown(self):
        auth.API_TOKEN, auth.ALLOW_UNAUTHENTICATED_API = self.prev

    def test_same_origin_post_allowed(self):
        r = self.c.post("/api/thing", headers={"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(r.status_code, 200)

    def test_cross_site_post_refused(self):
        for site in ("cross-site", "same-site"):
            r = self.c.post("/api/thing", headers={"Sec-Fetch-Site": site})
            self.assertEqual(r.status_code, 403, site)

    def test_cross_site_get_allowed(self):
        r = self.c.get("/api/thing", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status_code, 200)

    def test_origin_fallback(self):
        self.assertEqual(self.c.post("/api/thing", headers={"Origin": "https://seed.example"}).status_code, 200)
        self.assertEqual(self.c.post("/api/thing", headers={"Origin": "https://evil.example"}).status_code, 403)
        self.assertEqual(self.c.post("/api/thing", headers={"Origin": "null"}).status_code, 403)

    def test_forwarded_host_and_public_url(self):
        r = self.c.post("/api/thing", headers={"Origin": "https://pub.example", "X-Forwarded-Host": "pub.example"})
        self.assertEqual(r.status_code, 200)
        prev = os.environ.get("PUBLIC_URL")
        os.environ["PUBLIC_URL"] = "https://a.example, https://b.example"
        try:
            self.assertEqual(self.c.post("/api/thing", headers={"Origin": "https://b.example"}).status_code, 200)
        finally:
            if prev is None:
                os.environ.pop("PUBLIC_URL", None)
            else:
                os.environ["PUBLIC_URL"] = prev

    def test_scripts_without_origin_allowed(self):
        self.assertEqual(self.c.post("/api/thing").status_code, 200)

    def test_token_mode_still_checks_cross_site(self):
        auth.API_TOKEN, auth.ALLOW_UNAUTHENTICATED_API = "t" * 32, False
        h = {"Authorization": "Bearer " + "t" * 32}
        self.assertEqual(self.c.post("/api/thing", headers=h).status_code, 200)
        self.assertEqual(self.c.post("/api/thing", headers={**h, "Sec-Fetch-Site": "cross-site"}).status_code, 403)
        self.assertEqual(self.c.post("/api/thing").status_code, 401)


class GateFlagTests(unittest.TestCase):
    def test_flag_parsing(self):
        for v, want in (("1", True), ("true", True), ("YES", True), ("", False), ("0", False)):
            os.environ["X_TEST_FLAG"] = v
            self.assertEqual(auth._env_flag("X_TEST_FLAG"), want, v)
        os.environ.pop("X_TEST_FLAG", None)


if __name__ == "__main__":
    unittest.main()
