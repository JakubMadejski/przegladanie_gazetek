"""Bezpieczeństwo strony: próby hasła, nagłówki, wielkość i liczba żądań, zajęta baza, stan pobierania."""
import base64
import hashlib
import re
import sqlite3
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import limits
from api.limits import Counter, RateLimit, client_key
from api.password import COOKIE, TRIES_MAX, PasswordMiddleware
from api.security import SiteGuard
from tests.helpers import setUpModule, tearDownModule  # noqa: F401
from tests.test_web_api import ApiCase, env


def small_app(middleware):
    app = FastAPI()
    app.add_middleware(middleware)
    app.get("/")(lambda: "ok")
    app.get("/api/search")(lambda: "ok")
    return app


class TestPassword(unittest.TestCase):
    def setUp(self):
        self.enterContext(env(GAZETKI_HASLO="dobre"))
        self.app = small_app(PasswordMiddleware)

    def client(self):
        return TestClient(self.app)

    def try_password(self, client, password):
        return client.get("/", auth=("x", password)).status_code

    def test_guessing_is_stopped_even_with_the_right_password(self):
        thief = self.client()
        self.assertEqual([thief.get("/").status_code for _ in range(20)], [401] * 20)   # samo pytanie o hasło to nie próba
        self.assertEqual([self.try_password(thief, f"zle{i}") for i in range(TRIES_MAX)], [401] * TRIES_MAX)
        blocked = thief.get("/", auth=("x", "dobre"))
        self.assertEqual(blocked.status_code, 429)
        self.assertGreater(int(blocked.headers["retry-after"]), 200)

    def test_known_device_is_not_blocked_by_a_stranger(self):
        """Za tunelem wszyscy mają ten sam adres: obcy nie może odciąć domowników."""
        phone, thief = self.client(), self.client()
        cookie = phone.get("/", auth=("x", "dobre")).headers["set-cookie"]
        for part in (COOKIE, "HttpOnly", "SameSite=Lax"):
            self.assertIn(part, cookie)
        for i in range(TRIES_MAX):
            self.try_password(thief, f"zle{i}")
        self.assertEqual(self.try_password(phone, "dobre"), 200)
        self.assertEqual(self.client().get("/", auth=("x", "dobre")).status_code, 429)

    def test_cookie_does_not_replace_password_and_cannot_be_forged(self):
        phone = self.client()
        self.try_password(phone, "dobre")
        self.assertEqual(phone.get("/").status_code, 401)
        thief = self.client()
        thief.cookies.set(COOKIE, "a" * 32 + "." + "b" * 64)
        for i in range(TRIES_MAX):
            self.try_password(thief, f"zle{i}")
        self.assertEqual(self.try_password(thief, "dobre"), 429)
        with env(GAZETKI_HASLO="nowe"):   # po zmianie hasła stare ciasteczko nic nie znaczy
            self.assertEqual(self.try_password(phone, "nowe"), 429)


class TestCounter(unittest.TestCase):
    def test_window_and_memory(self):
        now = [0.0]
        c = Counter(2, 60, clock=lambda: now[0])
        c.add("a"), c.add("a")
        self.assertEqual((c.wait("a"), c.wait("b")), (61, 0))
        now[0] = 61
        self.assertEqual(c.wait("a"), 0)
        with mock.patch.object(limits, "CLIENTS_MAX", 10):
            for i in range(50):
                c.add(str(i))
        self.assertLessEqual(len(c._events), 10)

    def test_ipv6_network_is_one_client(self):
        self.assertEqual(client_key({"client": ("2001:db8::1", 1)}), client_key({"client": ("2001:db8::ffff", 1)}))
        self.assertNotEqual(client_key({"client": ("10.0.0.1", 1)}), client_key({"client": ("10.0.0.2", 1)}))

    def test_expensive_requests_are_limited(self):
        limit = next(r[2] for r in limits.RULES if r[1] == "/api/search")
        client = TestClient(small_app(RateLimit))
        with env(GAZETKI_LIMITY="1"):
            codes = [client.get("/api/search").status_code for _ in range(limit + 3)]
            self.assertEqual((codes.count(200), codes[-1]), (limit, 429))
            self.assertEqual(client.get("/").status_code, 200)


class TestHeadersAndSizes(ApiCase):
    def test_page_runs_only_its_own_script(self):
        r = self.client.get("/")
        script = re.search(r"<script>(.*?)</script>", r.text, re.S).group(1)
        digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
        policy = r.headers["content-security-policy"]
        self.assertIn(f"script-src 'sha256-{digest}'", policy)
        self.assertNotIn("unsafe-inline", policy.split("style-src")[0])
        self.assertNotRegex(r.text, r"<[a-z]+ [^>]*\son(click|error|load|input)=")   # takich polityka by nie uruchomiła
        self.assertIn("frame-ancestors 'none'", policy)

    def test_every_answer_has_headers(self):
        for path in ("/", "/api/stats", "/api/brak", "/api/search?q=x"):
            h = self.client.get(path).headers
            self.assertEqual((h["x-content-type-options"], h["x-frame-options"], h["referrer-policy"]),
                             ("nosniff", "DENY", "same-origin"), path)
        self.assertEqual(self.client.get("/", headers={"host": "evil.example"}).headers["x-frame-options"], "DENY")
        for path in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual(self.client.get(path).status_code, 404)

    def test_too_much_data(self):
        big = b'{"name": "a", "text": "' + b"x" * limits.MAX_BODY + b'"}'
        chunks = (big[i:i + 50_000] for i in range(0, len(big), 50_000))
        for body in (big, chunks):
            r = self.send("PUT", "/api/saved-lists", body)
            self.assertEqual((r.status_code, r.json()["detail"]), (413, "Za dużo danych w jednym żądaniu."))
        for n in (3000, 100_000):
            r = self.send("POST", "/api/lists", '{"title": "a", "stores": [{"a": ' + "[" * n + "]" * n + "}]}")
            self.assertIn(r.status_code, (400, 422), n)

    def test_caps_on_saved_things(self):
        import api.app as api_module
        r = self.client.put("/api/settings", json={"preferences": {f"slowo{i}": "x" for i in range(300)}})
        self.assertEqual(r.status_code, 400)
        with mock.patch.multiple("db.database", WATCHES_MAX=2, SAVED_LISTS_MAX=2, SHARED_LISTS_MAX=2):
            add = {"watch": lambda i: self.client.post("/api/watchlist", json={"query": f"kawa {i}"}),
                   "saved": lambda i: self.client.put("/api/saved-lists", json={"name": f"L{i}", "text": "kawa"}),
                   "shared": lambda i: self.client.post("/api/lists", json={"title": "x"})}
            for name, action in add.items():
                self.assertEqual([action(i).status_code for i in range(3)], [200, 200, 400], name)
            again = self.client.put("/api/saved-lists", json={"name": "L1", "text": "mleko", "overwrite": True})
            self.assertEqual(again.status_code, 200)   # pełna lista nie blokuje zmian w zapisanych
        self.assertIs(api_module.db, self.db)


class TestTrouble(ApiCase):
    def test_busy_database(self):
        other = sqlite3.connect(self.db.db_path)
        self.addCleanup(other.close)
        other.execute("BEGIN EXCLUSIVE")
        with mock.patch("db.database.BUSY_TIMEOUT_S", 0):
            r = self.client.post("/api/watchlist", json={"query": "kawa"})
        self.assertEqual((r.status_code, r.headers["retry-after"]), (503, "5"))
        self.assertIn("zajęta", r.json()["detail"])

    def test_unexpected_error_tells_nothing_about_the_program(self):
        with mock.patch.object(self.db, "get_stats", side_effect=KeyError("tajna_nazwa")):
            r = self.client.get("/api/stats")
        self.assertEqual(r.status_code, 500)
        self.assertNotIn("tajna", r.text)
        self.assertIn("Coś poszło nie tak", r.json()["detail"])

    def test_health(self):
        from datetime import datetime, timedelta
        from db import sync_log
        from models import StoreName
        for s in sync_log.LIVE_STORES:
            sync_log.record(self.db, s, ok=True, offers=9, now=datetime.now() - timedelta(days=0 if s != StoreName.LIDL else 5))
        h = self.client.get("/api/health").json()
        self.assertEqual({s["name"]: s["state"] for s in h["stores"]}["Lidl"], "stale")
        self.assertIn("Lidl", h["message"])
        self.assertEqual(self.client.get("/api/stats").json()["sync"]["message"], h["message"])


class TestOrder(unittest.TestCase):
    def test_guards_are_in_the_right_order(self):
        import api.app as api_module
        names = [m.cls.__name__ for m in api_module.app.user_middleware]
        self.assertEqual(names, ["SecurityHeaders", SiteGuard.__name__, "BodyLimit", "PasswordMiddleware", "RateLimit", "GZipMiddleware"])


class TestCompression(unittest.TestCase):
    def test_page_is_compressed(self):
        import gzip
        from fastapi.testclient import TestClient
        import api.app as api_module
        client = TestClient(api_module.app)
        with client.stream("GET", "/", headers={"Accept-Encoding": "gzip"}) as r:
            raw = b"".join(r.iter_raw())
        self.assertEqual(r.headers["content-encoding"], "gzip")
        self.assertIn("content-security-policy", r.headers)
        page = client.get("/", headers={"Accept-Encoding": "identity"})
        self.assertNotIn("content-encoding", page.headers)
        self.assertEqual(gzip.decompress(raw), page.content)
        self.assertLess(len(raw) * 3, len(page.content))

    def test_photos_are_left_alone(self):
        """JPEG jest już spakowany; pomija go sama biblioteka, więc pilnujemy, żeby tak zostało po aktualizacji."""
        from fastapi import FastAPI, Response
        from fastapi.testclient import TestClient
        import api.app as api_module
        gzip_guard = next(m for m in api_module.app.user_middleware if m.cls.__name__ == "GZipMiddleware")
        small = FastAPI()
        small.add_middleware(gzip_guard.cls, **gzip_guard.kwargs)
        small.get("/thumb")(lambda: Response(b"x" * 5000, media_type="image/jpeg"))
        r = TestClient(small).get("/thumb", headers={"Accept-Encoding": "gzip"})
        self.assertNotIn("content-encoding", r.headers)


if __name__ == "__main__":
    unittest.main()
