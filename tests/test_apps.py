"""„Nie mam tej aplikacji”: ceny z aplikacją lub kartą i za punkty w planie, wyszukiwarce, obserwowanych i ustawieniach."""
import unittest
from datetime import date
from unittest import mock

from fastapi.testclient import TestClient

from agent import apps
from agent.alerts import watch_offers
from agent.best_deals import best_deals
from models import GroupOffer, StoreName, UserSettings, condition_kind, is_app_condition, other_conditions, points_cost
from tests.helpers import DealFixtures, FrozenDate, setUpModule, tearDownModule  # noqa: F401

B, L, D, S, P, Z = (StoreName.BIEDRONKA, StoreName.LIDL, StoreName.DINO, StoreName.STOKROTKA, StoreName.POLOMARKET,
                    StoreName.ZABKA)
MB = "z kartą lub aplikacją Moja Biedronka"
LP = "z aplikacją Lidl Plus"
POINTS = "z aplikacją Nasza Stokrotka, za 20 Płatków, limit 1 szt."
BUTTER = "Masło ekstra 82% 200g"


class TestConditions(unittest.TestCase):
    # Wszystkie rodzaje warunków z bazy (grudzień 2026) i z parserów; True = aplikacja, karta albo punkty
    KNOWN = {
        MB: True, f"{MB}, limit 5 kg.": True, f"{MB}, przy zakupie 4 szt., limit 8 opak.": True,
        f"{MB}, 1+1 gratis, limit 3 szt.": True, LP: True, f"{LP}, przy zakupie 2 szt., limit 4 opak.": True,
        "z aplikacją POLOmarket": True, "wymagana aplikacja / karta lojalnościowa": True, "z aplikacją Nasza Stokrotka": True,
        "z aplikacją Żappka, przy zakupie 7 szt.": True, "z kartą lub aplikacją, limit 1 szt.": True,
        "z aplikacją lub kartą, przy zakupie 2 szt.": True, "z aplikacją ALDI": True, "z aplikacją Netto": True,
        "z Kaufland Card": True, "z kartą Skarbonka Auchan": True, "z aplikacją żappka": True,
        "limit 2 szt. na kartę": True, "cena z Netto+": True, "z apką": True, "cena z PoloKartą": True, "z kuponem": True,
        POINTS: True, "za 280 frikasów": True, "za 1 120 frikasów": True, "za 10 naklejek": True, "za 5 gwiazdek": True,
        "limit 4 szt.": False, "przy zakupie 2 szt.": False, "przy zakupie min. 2 sztuk": False, "2+2 gratis": False,
        "drugi produkt 52% taniej": False, "przy zakupie 2 szt. (druga sztuka 6,99 zł)": False, "limit 10 opak.": False,
        "drugi za 1 zł": False, "za 3 sztuki": False, "za 100 gramów": False, "za 2 opakowania": False,
        "przy zakupie 1 kartonu": False, "+ kaucja 0,50 zł": False, "cena regularna": False,
        "także bez karty": False, "bez aplikacji i karty": False, "z kuponem z gazetki": False, "płatność kartą": False,
    }

    def test_known_conditions(self):
        for text, expected in self.KNOWN.items():
            with self.subTest(text):
                self.assertEqual(is_app_condition(text), expected)
        self.assertFalse(is_app_condition(None))

    def test_points_kind_and_other_conditions(self):
        self.assertEqual(points_cost(POINTS), "za 20 Płatków")
        self.assertIsNone(points_cost(LP))
        self.assertEqual([condition_kind(c) for c in (POINTS, LP, "limit 2 szt.", None)], ["punkty", "aplikacja", "", ""])
        self.assertEqual(other_conditions(f"{LP}, przy zakupie 2 szt. (druga sztuka 6,99 zł)"),
                         "przy zakupie 2 szt. (druga sztuka 6,99 zł)")
        self.assertIsNone(other_conditions(LP))


class AppCase(DealFixtures, unittest.TestCase):
    def plan(self, agent, query, exclude_app=False, **settings):
        items = agent.parse_customer_query_to_items(query)
        return agent.compare_basket(items, exclude_app=exclude_app, settings=UserSettings(**settings))

    def client(self, agent):
        import api.app as api_module
        self.enterContext(mock.patch.object(api_module, "db", agent.db))
        self.enterContext(mock.patch.object(api_module, "agent", agent))
        return TestClient(api_module.app)


class TestPlan(AppCase):
    def test_default_is_unchanged(self):
        agent = self.agent_with([self.deal(B, BUTTER, 1.99, MB, regular=3.49), self.deal(L, BUTTER, 3.99)])
        res = self.plan(agent, "masło")
        self.assertEqual((res.plan[0].choice.store, res.promo_total), (B, 1.99))
        self.assertEqual((res.app_savings, res.plan[0].app_offers), ([], []))

    def test_plain_price_in_the_same_store(self):
        agent = self.agent_with([self.deal(B, BUTTER, 1.99, MB), self.deal(B, BUTTER, 3.49), self.deal(L, BUTTER, 3.99)])
        p = self.plan(agent, "masło", no_app_stores=[B]).plan[0]
        self.assertEqual((p.choice.store, p.choice.calculated_price), (B, 3.49))
        self.assertEqual([a.text for a in p.app_offers], ["Z aplikacją Moja Biedronka: 1,99 zł zamiast 3,49 zł"])

    def test_only_the_marked_store_is_affected(self):
        agent = self.agent_with([self.deal(B, BUTTER, 1.99, MB), self.deal(L, BUTTER, 2.49, LP), self.deal(D, BUTTER, 4.99)])
        res = self.plan(agent, "masło", no_app_stores=[B])
        self.assertEqual(res.plan[0].choice.store, L)
        self.assertEqual({a.store for a in res.plan[0].alternatives}, {D})
        # Przełącznik na jeden raz: żadnej aplikacji, także Lidla
        self.assertEqual(self.plan(agent, "masło", exclude_app=True).plan[0].choice.store, D)

    def test_regular_price_is_used_but_is_not_a_promotion(self):
        agent = self.agent_with([self.deal(B, BUTTER, 1.99, MB, regular=5.99), self.deal(L, BUTTER, 6.99)])
        res = self.plan(agent, "masło", no_app_stores=[B])
        choice = res.plan[0].choice
        self.assertEqual((choice.store, choice.calculated_price), (B, 5.99))       # tańsza niż promocja w Lidlu
        self.assertTrue(choice.matched_deal.without_app)
        self.assertEqual((choice.matched_deal.conditions, choice.matched_deal.is_promo), ("cena regularna", False))
        self.assertIn("0 z 1 pozycji w promocji, 1 po cenie regularnej", res.recommendation)

    def test_no_trip_only_for_a_regular_price(self):
        coffee = self.deal(L, "Kawa ziarnista Lavazza 1 kg", 49.99)
        agent = self.agent_with([self.deal(B, BUTTER, 1.99, MB, regular=5.99), coffee])
        res = self.plan(agent, "masło, kawa ziarnista", no_app_stores=[B])
        self.assertEqual([t.store for t in res.trips], [L])
        self.assertEqual((res.not_on_promo, res.skipped_stores), (["masło"], []))
        self.assertEqual(res.plan[0].app_offers[0].text, "Z aplikacją Moja Biedronka: 1,99 zł zamiast 5,99 zł")
        # Do Biedronki i tak idziemy: znamy cenę, więc masło jest w planie
        res = self.plan(agent, "masło, kawa ziarnista", no_app_stores=[B], regular_stores=[B])
        self.assertEqual(res.plan[0].choice.calculated_price, 5.99)

    def test_never_a_bulk_tip_or_skipped_store(self):
        agent = self.agent_with([self.deal(B, BUTTER, 1.49, f"{MB}, przy zakupie 3 szt."), self.deal(D, BUTTER, 4.99),
                                 self.deal(L, "Kawa ziarnista Lavazza 1 kg", 49.99), self.deal(L, BUTTER, 5.49),
                                 self.deal(Z, BUTTER, 4.49, "z aplikacją Żappka")])
        res = self.plan(agent, "masło, kawa ziarnista", no_app_stores=[B, Z])
        self.assertIsNone(res.plan[0].bulk_tip)
        self.assertEqual([s.store for s in res.skipped_stores], [D])
        self.assertEqual(res.plan[0].choice.store, L)
        self.assertEqual(self.plan(agent, "masło").plan[0].bulk_tip.store, B)

    def test_bulk_app_price_is_only_a_hint(self):
        agent = self.agent_with([self.deal(B, BUTTER, 1.49, f"{MB}, przy zakupie 3 szt."), self.deal(D, BUTTER, 4.99)])
        p = self.plan(agent, "masło", no_app_stores=[B]).plan[0]
        self.assertEqual([a.text for a in p.app_offers], ["Z aplikacją Moja Biedronka: 1,49 zł/szt. (przy zakupie 3 szt.)"])

    def test_group_offers(self):
        agent = self.agent_with([self.deal(D, "Parówki Śląskie 200g", 4.99)])
        agent.db.save_group_offers([GroupOffer(id="g", leaflet_id="x", store=L, title="Wszystkie parówki Tarczyński",
                                               mechanic="2+2 gratis", conditions=LP)])
        items = agent.parse_customer_query_to_items("parówki")
        p = agent.compare_basket(items, stores=[D, L], settings=UserSettings(no_app_stores=[L])).plan[0]
        self.assertEqual(p.group_offers, [])
        self.assertEqual([a.text for a in p.app_offers], ["Z aplikacją Lidl Plus: Wszystkie parówki Tarczyński – 2+2 gratis"])


class TestSavings(AppCase):
    COFFEE = "Kawa ziarnista Lavazza 1 kg"

    def test_whole_plans_are_compared(self):
        agent = self.agent_with([self.deal(L, BUTTER, 2.99, LP, regular=5.99), self.deal(L, self.COFFEE, 39.99, LP, regular=49.99),
                                 self.deal(D, BUTTER, 4.99), self.deal(D, self.COFFEE, 44.99)])
        without, full = self.plan(agent, "2x masło, kawa ziarnista", no_app_stores=[L]), self.plan(agent, "2x masło, kawa ziarnista")
        self.assertEqual((without.promo_total, full.promo_total), (54.97, 45.97))
        self.assertEqual([(a.store, a.saving) for a in without.app_savings], [(L, 9.0)])
        self.assertEqual(without.app_savings[0].text, "Aplikacja Lidl Plus obniżyłaby ten plan o 9,00 zł. Zakupy byłyby wtedy w: Lidl.")
        self.assertIn("Aplikacja Lidl Plus obniżyłaby ten plan o 9,00 zł", without.recommendation)

    def test_trip_threshold_counts_and_pennies_are_silent(self):
        # Kawę kupujemy w Dino; masło z aplikacją w Lidlu 2,50 zł taniej nie jest warte osobnej wizyty — nic nie oszczędza
        agent = self.agent_with([self.deal(L, BUTTER, 2.49, LP), self.deal(D, BUTTER, 4.99), self.deal(D, self.COFFEE, 44.99)])
        self.assertEqual(self.plan(agent, "masło, kawa ziarnista", no_app_stores=[L]).app_savings, [])
        agent = self.agent_with([self.deal(L, BUTTER, 3.99, LP), self.deal(L, BUTTER, 4.99)])
        self.assertEqual(self.plan(agent, "masło", no_app_stores=[L]).app_savings, [])

    def test_unknown_price_without_app(self):
        agent = self.agent_with([self.deal(L, BUTTER, 2.99, LP), self.deal(L, self.COFFEE, 39.99, LP), self.deal(L, self.COFFEE, 45.99)])
        a, = self.plan(agent, "masło, kawa ziarnista", no_app_stores=[L]).app_savings   # ceny masła bez aplikacji nie znamy
        self.assertEqual(a.text, "Aplikacja Lidl Plus obniżyłaby ten plan o co najmniej 6,00 zł.")


class TestPoints(AppCase):
    """„Za 20 Płatków”: trzeba uzbierać punkty, więc to nigdy nie jest cena pozycji, nawet gdy klient ma aplikację."""

    def test_never_the_choice_even_with_the_app(self):
        agent = self.agent_with([self.deal(S, BUTTER, 0.99, POINTS), self.deal(S, BUTTER, 3.99, "z aplikacją Nasza Stokrotka"),
                                 self.deal(S, BUTTER, 5.49), self.deal(D, BUTTER, 4.99)])
        hint = "Za 20 Płatków z aplikacją Nasza Stokrotka: 0,99 zł zamiast {} zł (limit 1 szt.)"
        p = self.plan(agent, "masło").plan[0]
        self.assertEqual((p.choice.store, p.choice.calculated_price), (S, 3.99))
        self.assertEqual([a.text for a in p.app_offers], [hint.format("3,99")])
        res = self.plan(agent, "masło", no_app_stores=[S])
        self.assertEqual(res.plan[0].choice.store, D)
        self.assertEqual([a.text for a in res.plan[0].app_offers],
                         ["Z aplikacją Nasza Stokrotka: 3,99 zł zamiast 4,99 zł", hint.format("4,99")])
        self.assertEqual(res.app_savings, [])          # 1 zł to grosze, a punktów nie liczymy jako oszczędności

    def test_search_watchlist_and_alerts(self):
        agent = self.agent_with([self.deal(S, BUTTER, 0.99, POINTS), self.deal(D, BUTTER, 4.99),
                                 self.deal(P, BUTTER, 1.99, "za 280 frikasów", regular=5.99)])
        data = self.client(agent).get("/api/search", params={"q": "masło"}).json()
        self.assertEqual([d["promo_price"] for d in data["deals"]], [4.99, 5.99])
        self.assertEqual(data["deals"][1]["app_offers"][0]["text"], "Za 280 frikasów z aplikacją POLOmarket: 1,99 zł zamiast 5,99 zł")
        self.assertEqual([(d["promo_price"], d["needs_points"]) for d in data["app_deals"]], [(0.99, True)])
        status = agent.add_watch("masło")
        self.assertEqual([d.store for d in status.deals], [D])
        self.assertEqual(len(status.app_offers), 2)
        self.assertEqual({o.store for o in watch_offers(agent, status.item, FrozenDate.today())}, {D})


class TestSearch(AppCase):
    def setUp(self):
        self.agent = self.agent_with([
            self.deal(B, BUTTER, 1.99, MB), self.deal(B, BUTTER, 3.49), self.deal(L, BUTTER, 2.29, LP, regular=5.99),
            self.deal(D, BUTTER, 3.99), self.deal(Z, BUTTER, 0.99, "z aplikacją Żappka")])
        self.api = self.client(self.agent)

    def search(self, **params):
        return self.api.get("/api/search", params={"q": "masło", **params}).json()

    def test_rows_hints_and_app_only(self):
        self.assertEqual([d["promo_price"] for d in self.search()["deals"]], [0.99, 1.99, 2.29, 3.49, 3.99])
        self.agent.db.save_settings(UserSettings(no_app_stores=[B, L, Z]))
        data = self.search()
        self.assertEqual([(d["store"], d["promo_price"]) for d in data["deals"]], [("Biedronka", 3.49), ("Dino", 3.99), ("Lidl", 5.99)])
        self.assertEqual([[a["text"] for a in d["app_offers"]] for d in data["deals"]],
                         [["Z aplikacją Moja Biedronka: 1,99 zł zamiast 3,49 zł"], [],
                          ["Z aplikacją Lidl Plus: 2,29 zł zamiast 5,99 zł"]])
        self.assertEqual([d["store"] for d in data["app_deals"]], ["Żabka"])      # zwykłej ceny gazetka nie podaje
        rows, only_app = self.agent.search_with_apps("masło")
        self.assertEqual((rows[0].promo_price, only_app[0].store), (3.49, Z))

    def test_one_off_switch_does_not_change_settings(self):
        self.agent.db.save_settings(UserSettings(no_app_stores=[Z]))
        self.assertFalse(any(d["needs_app"] for d in self.search(exclude_app=True)["deals"]))
        plan = self.api.post("/api/basket", json={"query": "masło", "exclude_app": True}).json()
        self.assertEqual(plan["plan"][0]["choice"]["calculated_price"], 3.49)
        self.assertEqual(self.agent.db.get_settings().no_app_stores, [Z])
        self.assertTrue(any(d["needs_app"] for d in self.search()["deals"]))

    def test_suggestions_show_a_price_the_customer_can_get(self):
        def lowest():
            return self.api.get("/api/suggestions", params={"q": "masło"}).json()["suggestions"][0]["price"]
        self.assertEqual(lowest(), 0.99)
        self.agent.db.save_settings(UserSettings(no_app_stores=[B, L, Z]))
        self.assertEqual(lowest(), 3.49)

    def test_regular_price_of_goods_sold_by_weight(self):
        carp = self.deal(L, "Karp świeży płat 100 g", 1.79, LP, regular=6.49).model_copy(
            update={"sold_by_weight": True, "unit": "kg", "unit_price": 17.9})
        self.assertEqual(apps.regular_version(carp).unit_price, 64.9)
        self.assertIsNone(apps.regular_version(carp.model_copy(update={"regular_price": None})))


class TestSettings(AppCase):
    def test_api_keeps_saved_value(self):
        agent = self.agent_with([self.deal(B, BUTTER, 3.49), self.deal(D, BUTTER, 3.99)])
        api = self.client(agent)
        self.assertEqual(api.get("/api/settings").json()["no_app_stores"], [])
        self.assertEqual(api.put("/api/settings", json={"no_app_stores": ["biedronka", "Żabka"]}).json()["no_app_stores"],
                         ["Biedronka", "Żabka"])
        self.assertEqual(api.put("/api/settings", json={"trip_value": 5}).json()["no_app_stores"], ["Biedronka", "Żabka"])
        self.assertEqual(api.put("/api/settings", json={"no_app_stores": ["Tesco"]}).status_code, 400)
        names = {s["name"]: s["app"] for s in api.get("/api/stats").json()["stores"]}
        self.assertEqual(names, {"Biedronka": "Moja Biedronka", "Dino": None})
        self.assertEqual(api.put("/api/settings", json={"no_app_stores": []}).json()["no_app_stores"], [])

    def test_cli(self):
        from cli.main import handle_settings
        self.enterContext(mock.patch("cli.main.console"))
        db = self.agent_with([self.deal(B, BUTTER, 3.49)]).db
        handle_settings(["bez-aplikacji", "biedronka", "zabka"], db)
        self.assertEqual(db.get_settings().no_app_stores, [B, Z])
        handle_settings(["bez-aplikacji"], db)            # bez nazwy sklepu: tylko podpowiedź
        handle_settings(["bez-aplikacji", "tesco"], db)   # nieznany sklep niczego nie zmienia
        self.assertEqual(db.get_settings().no_app_stores, [B, Z])
        handle_settings(["bez-aplikacji", "nic"], db)
        self.assertEqual(db.get_settings(), UserSettings())


class TestWatchAlertsBest(AppCase):
    def test_watchlist_and_alerts(self):
        agent = self.agent_with([self.deal(B, BUTTER, 1.99, MB), self.deal(D, BUTTER, 3.99), self.deal(L, BUTTER, 2.99, LP)])
        agent.db.save_settings(UserSettings(no_app_stores=[B]))
        status = agent.add_watch("masło", 3.50)
        self.assertEqual([d.store for d in status.deals], [L])
        self.assertEqual([a.text for a in status.app_offers], ["Z aplikacją Moja Biedronka: 1,99 zł"])
        self.assertEqual(status.above_max, 1)
        self.assertEqual({o.store for o in watch_offers(agent, status.item, FrozenDate.today())}, {L})
        # Klient założył aplikację: oferta wraca, ale to nie nowa promocja
        agent.db.save_settings(UserSettings())
        refreshed, = agent.refresh_watchlist()
        self.assertEqual([d.store for d in refreshed.deals], [B, L])
        self.assertEqual(refreshed.new_ids, [])

    def test_best_deals_skip_app_prices(self):
        raw = "Masło ekstra 82% 200g cena regularna: 5,99 zł"
        agent = self.agent_with([self.deal(B, BUTTER, 3.99, MB, regular=5.99, raw_text=raw)])
        day = date(2026, 12, 21)
        self.assertEqual(len(best_deals(agent, day)), 1)
        agent.db.save_settings(UserSettings(no_app_stores=[B]))
        self.assertEqual(best_deals(agent, day), [])


if __name__ == "__main__":
    unittest.main()
