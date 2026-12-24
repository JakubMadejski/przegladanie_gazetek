"""Wspólne dla testów: zamrożona data i budowanie ofert w tymczasowej bazie.

Nowy plik testów: `from tests.helpers import DealFixtures, setUpModule, tearDownModule`.
"""
import tempfile
from datetime import date
from pathlib import Path
from unittest import mock

from agent.deal_hunter import DealHunterAgent
from db.database import Database
from models import StoreName


class FrozenDate(date):
    """"Dziś" w testach to zawsze poniedziałek 21.12.2026 — inaczej w święta i niedziele plan byłby pusty."""
    @classmethod
    def today(cls):
        return date(2026, 12, 21)


_frozen = [mock.patch(f"{module}.date", FrozenDate) for module in
           ("agent.deal_hunter", "agent.shop_days", "agent.alerts", "api.app", "cli.best_cmd", "db.database")]


def setUpModule():
    import api.app  # noqa: F401  (moduł musi być wczytany przed podmianą daty)
    for p in _frozen:
        p.start()


def tearDownModule():
    for p in _frozen:
        p.stop()


class DealFixtures:
    """Domieszka do TestCase: self.deal(sklep, nazwa, cena) i self.agent_with([oferty])."""

    @staticmethod
    def raw(name, promo, raw_text="", unit_price=None, conditions=None, regular=None):
        from extractor.parser import DealParser
        return DealParser.parse_raw_deal(
            {"name": name, "promo_price": promo, "raw_text": raw_text or name, "unit_price": unit_price,
             "conditions": conditions, "regular_price": regular},
            leaflet_id="t", store=StoreName.LIDL)

    def agent_with(self, deals):
        from models import Leaflet
        tmp = tempfile.TemporaryDirectory()   # osobna baza na każdy test: testy mogą biec równolegle
        self.addCleanup(tmp.cleanup)
        db = Database(db_path=Path(tmp.name) / "test.db")
        for store in {d.store for d in deals}:
            db.replace_store_data(store, [Leaflet(id=f"t_{store.value}", store=store, title="t", source_url="x")],
                                  [d for d in deals if d.store == store])
        return DealHunterAgent(db=db)

    def deal(self, store, name, promo, conditions=None, regular=None, raw_text=""):
        d = self.raw(name, promo, raw_text=raw_text, conditions=conditions, regular=regular)
        return d.model_copy(update={"store": store, "leaflet_id": f"t_{store.value}", "id": f"{store.value}_{name}_{promo}"})
