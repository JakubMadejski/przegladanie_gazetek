"""API strony: ochrona przed obcymi stronami, limity danych, link na telefon, jedna transakcja przy sync."""
import os
import sqlite3
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent.deal_hunter import DealHunterAgent
from api import security
from models import Leaflet, StoreName
from tests.helpers import DealFixtures, setUpModule, tearDownModule  # noqa: F401

LAN = "http://192.168.1.20:8000"


def env(**values):
    """Tylko podane zmienne GAZETKI_*, bez tych z prawdziwego środowiska."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GAZETKI_")}
    return mock.patch.dict(os.environ, {**clean, "GAZETKI_LIMITY": "0", **values}, clear=True)


class ApiCase(DealFixtures, unittest.TestCase):
    def setUp(self):
        import api.app as api_module
        self.agent = self.agent_with([
            self.deal(StoreName.LIDL, "Masło ekstra 82% 200g", 3.99),
            self.deal(StoreName.ZABKA, "Napój energetyczny Black różne rodzaje", 3.70),
            self.deal(StoreName.ZABKA, "Napój Monster różne rodzaje", 6.50),
            self.deal(StoreName.DINO, "Napój energet. Monster 0,5l puszka mix", 4.35),
            self.deal(StoreName.DINO, "Rum Galeon Black 0,7l", 39.65),
            self.deal(StoreName.DINO, "Zabawka zestaw Hot Wheels Monster Trucks", 69.99),
        ])
        self.db = self.agent.db
        for patcher in (env(), mock.patch.object(api_module, "db", self.db), mock.patch.object(api_module, "agent", self.agent)):
            patcher.start()
            self.addCleanup(patcher.stop)
        # Błąd serwera ma być odpowiedzią 500, a nie wyjątkiem w teście
        self.client = TestClient(api_module.app, base_url="http://localhost:8000", raise_server_exceptions=False)

    def send(self, method, path, body, **kwargs):
        """Surowy JSON: NaN, Infinity i połówek znaków zwykły klient by nie wysłał."""
        return self.client.request(method, path, content=body, headers={"content-type": "application/json"}, **kwargs)


class TestForeignSites(ApiCase):
    def watch(self, host="localhost:8000", **headers):
        return self.client.post("/api/watchlist", json={"query": "masło"}, headers={"host": host, **headers}).status_code

    def test_write_only_from_our_page(self):
        self.assertEqual(self.watch(origin="https://evil.example"), 403)
        self.assertEqual(self.watch(origin="null"), 403)
        self.assertEqual(self.watch(origin="http://localhost:3000"), 403)   # inny program na tym komputerze
        self.assertEqual(self.watch(**{"sec-fetch-site": "cross-site"}), 403)
        self.assertEqual(self.db.list_watches(), [])
        self.assertEqual(self.watch(origin="http://localhost:8000"), 200)
        self.assertEqual(self.watch(), 200)   # curl i skrypty nie wysyłają Origin
        self.assertEqual(self.watch(host="192.168.1.20:8000", origin=LAN), 200)
        self.assertEqual(self.watch(host="mac-mini.local:8000", origin="http://mac-mini.local:8000"), 200)

    def test_no_cors_by_default(self):
        res = self.client.get("/api/watchlist", headers={"origin": "https://evil.example"})
        self.assertNotIn("access-control-allow-origin", res.headers)

    def test_unknown_host_is_rejected(self):
        for host in ("evil.example", "evil.example:8000", "192.168.1.20.evil.example", "mac.local.evil.example", "8.8.8.8", "a b", ""):
            self.assertEqual(self.client.get("/api/stats", headers={"host": host}).status_code, 421, host)
        for host in ("localhost:8000", "127.0.0.1", "[::1]:8000", "10.0.0.5:8000", "100.101.102.103", "mac-mini.local", "macmini"):
            self.assertEqual(self.client.get("/api/stats", headers={"host": host}).status_code, 200, host)

    def test_configured_domain_behind_proxy(self):
        with env(GAZETKI_HOSTS="gazetki.example.pl, *.trycloudflare.com"):
            self.assertEqual(self.watch(host="gazetki.example.pl", origin="https://gazetki.example.pl"), 200)
            self.assertEqual(self.watch(host="localhost:8000", origin="https://gazetki.example.pl"), 200)   # proxy podmienia Host
            self.assertEqual(self.watch(host="abc.trycloudflare.com", origin="https://abc.trycloudflare.com"), 200)
            self.assertEqual(self.watch(host="abc.trycloudflare.com", origin="https://obcy.trycloudflare.com"), 403)
            self.assertEqual(self.watch(host="localhost:8000", origin="https://obcy.trycloudflare.com"), 403)

    def test_cors_only_for_configured_origin(self):
        with env(GAZETKI_ORIGINS="https://strona.example.pl, *, null"):
            app = FastAPI()
            security.install(app)
            app.post("/x")(lambda: {"ok": True})
            client = TestClient(app, base_url="http://localhost:8000")
            ours = client.post("/x", headers={"origin": "https://strona.example.pl"})
            self.assertEqual((ours.status_code, ours.headers["access-control-allow-origin"]), (200, "https://strona.example.pl"))
            for origin in ("https://evil.example", "null"):
                res = client.post("/x", headers={"origin": origin})
                self.assertEqual(res.status_code, 403)
                self.assertNotIn("access-control-allow-origin", res.headers)


class TestPhoneLink(ApiCase):
    def share(self, host="localhost:8000"):
        return self.client.post("/api/lists", json={"title": "Zakupy", "stores": [], "anywhere": ["sól"]}, headers={"host": host})

    def test_qr_on_localhost_uses_bind_address(self):
        with mock.patch("api.phone.lan_ip", return_value="192.168.1.20"):
            with env(GAZETKI_BIND="0.0.0.0"):
                self.assertTrue(self.share().json()["url"].startswith(LAN + "/?zakupy="))
                self.assertIn("<svg", self.share().json()["qr_svg"])
            with env(GAZETKI_BIND="127.0.0.1"):
                self.assertIsNone(self.share().json()["url"])
            for listens in (True, False):   # sam uvicorn, bez GAZETKI_BIND: pytamy, czy serwer widać w sieci
                with mock.patch("api.phone.listens", return_value=listens):
                    self.assertEqual(bool(self.share().json()["url"]), listens)

    def test_link_never_points_to_foreign_host(self):
        self.assertEqual(self.share("evil.example").status_code, 421)
        self.assertTrue(self.share("192.168.1.20:8000").json()["url"].startswith(LAN + "/"))
        with env(GAZETKI_ADRES="https://gazetki.example.pl/"):
            self.assertTrue(self.share().json()["url"].startswith("https://gazetki.example.pl/?zakupy="))

    def test_cli_tells_the_app_what_it_listens_on(self):
        from cli import main as cli_main
        for args, bind in ((["8775", "--lokalnie"], "127.0.0.1"), (["8775"], "0.0.0.0")):
            with env(), mock.patch("uvicorn.run") as run, mock.patch.object(cli_main, "console"):
                cli_main.handle_server(args)
                self.assertEqual((os.environ["GAZETKI_BIND"], run.call_args.kwargs["host"]), (bind, bind))

    def test_list_page_is_kept_by_the_phone(self):
        self.assertIn("max-age=604800", self.client.get("/?zakupy=abc").headers["cache-control"])
        self.assertEqual(self.client.get("/").headers["cache-control"], "no-cache")


class TestBadInput(ApiCase):
    def assertPolishError(self, res, *statuses):
        self.assertIn(res.status_code, statuses, res.text)
        self.assertIsInstance(res.json()["detail"], str)   # strona pokazuje ten tekst klientowi

    def test_long_texts(self):
        words = " ".join(f"slowo{i}" for i in range(1000))
        self.assertPolishError(self.client.post("/api/watchlist", json={"query": words}), 400)
        self.assertPolishError(self.client.get("/api/search", params={"q": words}), 422)
        self.assertPolishError(self.client.post("/api/basket", json={"query": words}), 422)
        self.assertPolishError(self.client.post("/api/basket", json={"query": words[:3000]}), 400)   # jedna pozycja
        self.assertPolishError(self.client.post("/api/basket", json={"query": "masło," * 200}), 400)
        self.assertEqual(self.client.get("/api/watchlist").json(), [])

    def test_strange_numbers(self):
        self.assertPolishError(self.client.post("/api/basket", json={"query": "9" * 400 + " kg masła"}), 400)
        self.assertPolishError(self.client.delete("/api/watchlist/" + "9" * 40), 422)
        self.assertPolishError(self.client.delete("/api/saved-lists/" + "9" * 40), 422)
        for value in ("NaN", "Infinity", "-Infinity"):
            self.assertPolishError(self.send("PUT", "/api/settings", '{"trip_value": %s}' % value), 422)
            self.assertPolishError(self.send("POST", "/api/basket", '{"query": "masło", "trip_value": %s}' % value), 422)
            self.assertPolishError(self.send("POST", "/api/watchlist", '{"query": "masło", "max_price": %s}' % value), 422)
            shared = self.send("POST", "/api/lists", '{"title": "x", "stores": [{"total": %s}]}' % value).json()
            self.assertEqual(self.client.get(f"/api/lists/{shared['id']}").status_code, 200)

    def test_half_of_a_character(self):
        half = r'"mas\u0142o \ud83d"'
        self.assertEqual(self.send("POST", "/api/watchlist", '{"query": %s}' % half).json()["item"]["query"], "masło")
        for path, body in (("/api/basket", '{"query": %s}'), ("/api/lists", '{"title": %s, "anywhere": ["\\udc00"]}')):
            self.assertEqual(self.send("POST", path, body % half).status_code, 200, path)
        self.assertEqual(self.send("PUT", "/api/saved-lists", '{"name": %s, "text": %s}' % (half, half)).json()["name"], "masło")
        self.assertPolishError(self.send("PUT", "/api/settings", r'{"my_stores": ["\ud800"]}'), 400)


class TestWatchlistIsolation(ApiCase):
    def broken(self):
        """Pozycja sprzed wprowadzenia limitu długości: SQLite nie przyjmuje tak długiego zapytania."""
        words = " ".join(f"slowo{i}" for i in range(1200))
        with sqlite3.connect(self.db.db_path) as conn:
            conn.execute("INSERT INTO watchlist (query, norm_query) VALUES (?, ?)", (words, words))
        conn.close()

    def test_one_broken_item_does_not_block_the_rest(self):
        self.broken()
        self.agent.add_watch("masło")
        with self.assertLogs("agent.deal_hunter", "WARNING"):
            rows = self.client.get("/api/watchlist").json()
        self.assertEqual([bool(r["error"]) for r in rows], [True, False])
        self.assertEqual(len(rows[1]["deals"]), 1)
        with self.assertLogs("agent.deal_hunter", "WARNING"):
            self.assertEqual(len(self.agent.refresh_watchlist()), 2)   # tak samo po sync
        self.assertEqual(self.client.delete(f"/api/watchlist/{rows[0]['item']['id']}").status_code, 200)

    def test_failed_matching_leaves_nothing(self):
        with mock.patch.object(DealHunterAgent, "_watch_matches", side_effect=sqlite3.OperationalError("x")):
            self.assertEqual(self.client.post("/api/watchlist", json={"query": "masło"}).status_code, 500)
        self.assertEqual(self.db.list_watches(), [])


class TestEnergyDrinks(ApiCase):
    DRINKS = ["Napój Monster różne rodzaje", "Napój energet. Monster 0,5l puszka mix", "Napój energetyczny Black różne rodzaje"]

    def names(self, q):
        data = self.client.get("/api/search", params={"q": q}).json()
        self.assertEqual(data["other_deals"], [])
        return sorted(d["name"] for d in data["deals"]), data["corrected_query"]

    def test_brands_but_only_drinks(self):
        self.assertEqual(self.names("energetyki"), (sorted(self.DRINKS), None))

    def test_typo_is_announced(self):
        self.assertEqual(self.names("enrgetyki"), (sorted(self.DRINKS), "energetyki"))


class TestReplaceStoreData(ApiCase):
    def names(self):
        return [d.name for d in self.db.get_deals_by_store(StoreName.LIDL)]

    def replace(self, name="Nowe masło 200g"):
        self.db.replace_store_data(StoreName.LIDL, [Leaflet(id="n", store=StoreName.LIDL, title="n", source_url="x")],
                                   [self.deal(StoreName.LIDL, name, 2.99)])

    def test_crash_keeps_old_offers(self):
        old = self.names()
        with mock.patch.object(self.db, "record_prices", side_effect=RuntimeError("koniec")), self.assertRaises(RuntimeError):
            self.replace()
        self.assertEqual(self.names(), old)
        self.replace()   # po błędzie baza działa dalej
        self.assertEqual(self.names(), ["Nowe masło 200g"])

    def test_reader_never_sees_empty_store(self):
        seen, record = [], self.db.record_prices

        def spy(deals):
            with sqlite3.connect(self.db.db_path) as other:   # inny proces w trakcie podmiany
                seen.append(other.execute("SELECT name FROM product_deals WHERE store = 'Lidl'").fetchall())
            other.close()
            record(deals)
        with mock.patch.object(self.db, "record_prices", side_effect=spy):
            self.replace()
        self.assertEqual(seen, [[("Masło ekstra 82% 200g",)]])
        self.assertEqual(self.names(), ["Nowe masło 200g"])


if __name__ == "__main__":
    unittest.main()
