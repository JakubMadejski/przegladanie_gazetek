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
