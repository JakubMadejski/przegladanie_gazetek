"""Strona startowa „Najlepsze w tym tygodniu”: GET /api/best zawsze świeży, a „+ Do listy” trafia w plan w tę samą ofertę."""
import unittest
from datetime import timedelta

from agent.best_deals import best_deals, list_text
from models import Leaflet, StoreName, UserSettings
from tests.helpers import FrozenDate, setUpModule, tearDownModule  # noqa: F401  ("dziś" = 21.12.2026)
from tests.test_web_api import ApiCase as _ApiCase

DAY = FrozenDate.today()
POLO, LIDL, DINO = StoreName.POLOMARKET, StoreName.LIDL, StoreName.DINO


class StartPageCase(_ApiCase):
    def offer(self, store, name, promo, regular, conditions=None, extra=""):
        text = f"{name} {extra} cena regularna: {regular:.2f} zł/szt., {int((1 - promo / regular) * 100)}% taniej".replace(".", ",")
        d = self.deal(store, name, promo, conditions=conditions, regular=regular, raw_text=text)
        return d.model_copy(update={"valid_from": DAY, "valid_to": DAY + timedelta(days=3)})

    def sync(self, store, *deals):
        self.db.replace_store_data(store, [Leaflet(id=f"t_{store.value}", store=store, title="t", source_url="x")], list(deals))

    def best(self, **params):
        response = self.client.get("/api/best", params=params)
        self.assertEqual(response.status_code, 200)
        return response.json()["offers"]

    def names(self, **params):
        return [o["name"] for o in self.best(**params)]


class TestFreshAfterEveryChange(StartPageCase):
    """Gdyby ktoś dodał pamięć podręczną: każda z tych zmian musi być widoczna w następnej odpowiedzi."""

    def setUp(self):
        super().setUp()
        self.sync(LIDL, self.offer(LIDL, "Kawa mielona Jacobs 500 g", 19.99, 34.99))
        self.sync(DINO, self.offer(DINO, "Jogurt naturalny Bakoma 400 g", 2.99, 3.99))

    def test_sync(self):
        self.assertEqual(self.names(), ["Kawa mielona Jacobs 500 g", "Jogurt naturalny Bakoma 400 g"])
        self.sync(LIDL, self.offer(LIDL, "Mascarpone Galbani 250 g", 7.99, 12.99))
        self.assertEqual(self.names(), ["Mascarpone Galbani 250 g", "Jogurt naturalny Bakoma 400 g"])

    def test_settings(self):
        self.assertEqual(len(self.names()), 2)
        self.client.put("/api/settings", json={"my_stores": ["Dino"]})
        self.assertEqual(self.names(), ["Jogurt naturalny Bakoma 400 g"])

    def test_hidden_offer_and_undo(self):
        first = self.best()[0]["deal"]["id"]
        self.assertEqual(self.client.post(f"/api/deals/{first}/hide", json={}).status_code, 200)
        self.assertEqual(self.names(), ["Jogurt naturalny Bakoma 400 g"])
        self.client.delete(f"/api/hidden/{first}")
        self.assertEqual(len(self.names()), 2)

    def test_watchlist(self):
        self.names()
        watch = self.client.post("/api/watchlist", json={"query": "jogurt naturalny"}).json()["item"]["id"]
        first = self.best()[0]
        self.assertEqual((first["name"], first["reasons"][0]), ("Jogurt naturalny Bakoma 400 g", "z Twojej listy"))
        self.client.delete(f"/api/watchlist/{watch}")
        self.assertEqual(self.names()[0], "Kawa mielona Jacobs 500 g")

    def test_saved_list(self):
        self.names()
        saved = self.client.put("/api/saved-lists", json={"name": "Co tydzień", "text": "chleb, jogurt naturalny"}).json()["id"]
        self.assertEqual(self.best()[0]["wanted"], "jogurt naturalny")
        self.client.delete(f"/api/saved-lists/{saved}")
        self.assertIsNone(self.best()[0]["wanted"])

    def test_first_cards_do_not_depend_on_limit(self):
        # Strona pobiera 60 ofert od razu i odsłania je po kawałku
        self.assertEqual(self.names(limit=60)[:1], self.names(limit=1))


class TestListText(StartPageCase):
    def test_splitting_words_and_quantity(self):
        one = self.offer(POLO, "Pączek", 0.99, 1.49)
        self.assertEqual(list_text(one, "Pączek z wiśnią i migdałami 90 g"), "Pączek z wiśnią migdałami 90 g")
        self.assertEqual(list_text(one, "Napój Pepsi, Mirinda, 7Up"), "Napój Pepsi Mirinda 7Up")
        self.assertEqual(list_text(one, "Mleko UHT 3,2% Łaciate 1,5 l"), "Mleko UHT 3,2% Łaciate 1,5 l")
        two = self.offer(POLO, "Pasta", 9.99, 15.99, conditions="przy zakupie 2 szt.")
        self.assertEqual(list_text(two, "Pasta do zębów"), "2x Pasta do zębów")
        self.assertLessEqual(len(list_text(two, "bardzo długa nazwa " * 20)), 120)

    def test_plan_finds_the_same_offer(self):
        agent = self.agent_with([
            self.offer(POLO, "Napój gazowany Pepsi, Mirinda lub 7Up", 5.49, 7.99, "przy zakupie 3 szt.", extra="przy zakupie 3 szt."),
            self.offer(POLO, "Ciastka z wiśnią i migdałami 90 g", 2.99, 4.49),
        ])
        offers = best_deals(agent, DAY)
        self.assertEqual(len(offers), 2)
        for offer in offers:
            with self.subTest(offer.list_text):
                [item] = agent.parse_customer_query_to_items(offer.list_text)
                plan = agent.compare_basket([item], day=DAY, settings=UserSettings(trip_value=0)).plan
                self.assertEqual(plan[0].choice.matched_deal.id, offer.deal.id)


class TestVariety(StartPageCase):
    def test_one_kind_does_not_fill_the_first_screen(self):
        coffees = [self.offer(POLO, f"Kawa mielona {brand} 500 g", 20.99 + i, 41.99) for i, brand in
                   enumerate(["Jacobs", "Tchibo", "Lavazza", "Prima"])]
        others = [self.offer(POLO, "Mascarpone Galbani 250 g", 12.99, 19.99), self.offer(POLO, "Karkówka wieprzowa 1 kg", 14.99, 21.99)]
        kinds = [o.kind for o in best_deals(self.agent_with(coffees + others), DAY)][:4]
        self.assertEqual(kinds.count("Kawa i herbata"), 2)


if __name__ == "__main__":
    unittest.main()
