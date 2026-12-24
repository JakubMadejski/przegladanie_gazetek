"""Zapisane listy zakupów i domyślny dzień zakupów (święta, niedziele niehandlowe)."""
import io
import unittest
from contextlib import contextmanager
from datetime import date
from unittest import mock

from rich.console import Console

from agent.shop_days import default_day
from models import StoreName, UserSettings
from tests.helpers import DealFixtures, FrozenDate, setUpModule, tearDownModule  # noqa: F401


@contextmanager
def today_is(day: date):
    """Przestawia "dziś" zamrożone w tests.helpers."""
    with mock.patch.object(FrozenDate, "today", classmethod(lambda cls: day)):
        yield


WIGILIA = date(2026, 12, 24)      # czwartek; 25-26.12 święta, 27.12 niedziela niehandlowa
PONIEDZIALEK = date(2026, 12, 28)


class Fixtures(DealFixtures):
    def setUp(self):
        self.agent = self.agent_with([
            self.deal(StoreName.LIDL, "Masło ekstra 82% 200g", 3.99),
            self.deal(StoreName.ZABKA, "Masło ekstra 82% 200g", 6.99),
        ])
        self.db = self.agent.db

    def client(self):
        from fastapi.testclient import TestClient
        import api.app as api_module
        for name, value in (("db", self.db), ("agent", self.agent)):
            patcher = mock.patch.object(api_module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return TestClient(api_module.app)

    def cli(self, *args) -> str:
        from cli import main as cli_main
        out = io.StringIO()
        with mock.patch.object(cli_main, "console", Console(file=out, width=200)), \
                mock.patch.object(cli_main, "Database", lambda: self.db), \
                mock.patch("sys.argv", ["cli", *args]):
            cli_main.main()
        return out.getvalue()


class TestSavedLists(Fixtures, unittest.TestCase):
    def test_name_ignores_case_and_accents(self):
        first = self.db.save_list("  Co   tydzień ", " mleko, chleb\n")
        self.assertEqual((first["name"], first["text"]), ("Co tydzień", "mleko, chleb"))
        self.assertEqual(self.db.find_saved_list("CO TYDZIEN")["id"], first["id"])
        again = self.db.save_list("co tydzien", "masło")
        self.assertEqual((again["id"], again["text"]), (first["id"], "masło"))
        self.assertEqual(len(self.db.list_saved_lists()), 1)

    def test_validation(self):
        for name, text in (("", "mleko"), ("  ", "mleko"), ("!?", "mleko"), ("x" * 41, "mleko"),
                           ("Obiad", ""), ("Obiad", " , ,\n"), ("Obiad", "a" * 4001)):
            with self.subTest(name=name, text=text[:10]), self.assertRaises(ValueError):
                self.db.save_list(name, text)
        self.assertEqual(self.db.list_saved_lists(), [])

    def test_api(self):
        client = self.client()
        res = client.put("/api/saved-lists", json={"name": "Co tydzień", "text": "mleko"})
        self.assertEqual(res.status_code, 200)
        url = f"/api/saved-lists/{res.json()['id']}"
        # Ta sama nazwa: nadpisanie dopiero za zgodą
        res = client.put("/api/saved-lists", json={"name": "co tydzien", "text": "chleb"})
        self.assertEqual(res.status_code, 409)
        self.assertIn("Co tydzień", res.json()["detail"])
        self.assertEqual(client.get("/api/saved-lists").json()[0]["text"], "mleko")
        res = client.put("/api/saved-lists", json={"name": "Co tydzień", "text": "chleb", "overwrite": True})
        self.assertEqual(res.json()["text"], "chleb")
        # Zmiana nazwy; nazwa innej listy jest zajęta
        client.put("/api/saved-lists", json={"name": "Obiad", "text": "schab"})
        self.assertEqual(client.put(url, json={"name": "obiad", "text": "chleb"}).status_code, 400)
        self.assertEqual(client.put(url, json={"name": "Na sobotę", "text": "chleb"}).json()["name"], "Na sobotę")
        self.assertEqual([sl["name"] for sl in client.get("/api/saved-lists").json()], ["Na sobotę", "Obiad"])
        self.assertEqual(client.put(url, json={"name": "Na sobotę", "text": " "}).status_code, 400)
        self.assertEqual(client.put("/api/saved-lists/999", json={"name": "Nowa", "text": "x"}).status_code, 404)
        self.assertEqual(client.delete(url).status_code, 200)
        self.assertEqual(client.delete(url).status_code, 404)

    def test_cli(self):
        self.assertIn("Zapisano", self.cli("lista", "zapisz", "Co tydzień", "masło, chleb"))
        self.assertIn("masło, chleb", self.cli("lista"))
        self.assertIn("Lidl", self.cli("lista", "co tydzien"))
        self.assertIn("na jutro", self.cli("lista", "Co tydzień", "--dzien", "jutro"))
        self.assertIn("Nie rozumiem dnia", self.cli("lista", "Co tydzień", "--dzien", "kiedyś"))
        self.assertIn("Poprzednio: masło, chleb", self.cli("lista", "zapisz", "co tydzień", "masło"))
        self.assertIn("Użycie", self.cli("lista", "zapisz", "Co tydzień"))
        self.cli("lista", "nazwa", "co tydzien", "Sobota [x]")
        self.assertIn("Sobota [x]", self.cli("lista"))
        self.assertIn("Nie ma listy", self.cli("lista", "usun", "Co tydzień"))
        self.assertIn("Usunięto", self.cli("lista", "usuń", "sobota [x]"))
        self.assertEqual(self.db.list_saved_lists(), [])


class TestDefaultDay(Fixtures, unittest.TestCase):
    def test_next_open_day(self):
        self.assertEqual(default_day(), (date(2026, 12, 21), None))
        self.assertEqual(default_day(today=WIGILIA), (PONIEDZIALEK, "Dziś Wigilia, otwarte tylko Żabki"))
        self.assertEqual(default_day(today=date(2027, 1, 1))[0], date(2027, 1, 2))
        self.assertEqual(default_day(today=date(2026, 12, 20))[0], date(2026, 12, 20))   # niedziela handlowa
        self.assertEqual(default_day(["Żabka"], today=WIGILIA), (WIGILIA, None))
        self.assertEqual(default_day(["Żabka", "Lidl"], today=WIGILIA)[0], PONIEDZIALEK)

    def test_default_day_depends_on_my_stores(self):
        with today_is(WIGILIA):
            self.assertEqual(self.agent.default_day()[0], PONIEDZIALEK)
            self.db.save_settings(UserSettings(my_stores=[StoreName.ZABKA], regular_stores=[StoreName.ZABKA]))
            self.assertEqual(self.agent.default_day(), (WIGILIA, None))
            # Sama Żabka jako "chodzę tam i tak" nie zawęża sklepów
            self.db.save_settings(UserSettings(regular_stores=[StoreName.ZABKA]))
            self.assertEqual(self.agent.default_day()[0], PONIEDZIALEK)

    def test_api(self):
        client = self.client()
        self.assertEqual(client.get("/api/days").json()["default_day"], "2026-12-21")
        with today_is(WIGILIA):
            days = client.get("/api/days").json()
            self.assertEqual((days["days"][0]["date"], days["default_day"]), ("2026-12-24", "2026-12-28"))
            self.assertIn("Wigilia", days["default_reason"])
            res = client.get("/api/search", params={"q": "masło"}).json()
            self.assertEqual((res["day"], len(res["deals"])), ("2026-12-28", 2))
            self.assertEqual(client.get("/api/search", params={"q": "masło", "store": "Żabka"}).json()["day"], "2026-12-24")
            self.assertEqual(client.post("/api/basket", json={"query": "masło"}).json()["day"], "2026-12-28")
            # Dzisiejszy dzień wybrany wprost zostaje
            res = client.get("/api/search", params={"q": "masło", "day": "2026-12-24"}).json()
            self.assertEqual([d["store"] for d in res["deals"]], ["Żabka"])
            res = client.post("/api/basket", json={"query": "masło", "day": "2026-12-24"}).json()
            self.assertEqual((res["day"], res["trips"][0]["store"]), ("2026-12-24", "Żabka"))

    def test_cli(self):
        self.assertNotIn("Wigilia", self.cli("search", "masło"))
        with today_is(WIGILIA):
            for args in (("search", "masło"), ("basket", "masło, chleb"), ("masło, chleb",)):
                with self.subTest(args=args):
                    out = self.cli(*args)
                    self.assertIn("Dziś Wigilia", out)
                    self.assertIn("28.12", out)
                    self.assertIn("Lidl", out)
            for command in ("search", "basket"):
                out = self.cli(command, "masło", "--dzien", "dziś")
                self.assertNotIn("Lidl", out)
                self.assertIn("Żabka", out)


if __name__ == "__main__":
    unittest.main()
