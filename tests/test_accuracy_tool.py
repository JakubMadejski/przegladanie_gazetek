"""Narzędzie do pomiaru odczytu (tools/accuracy.py): dopasowanie ofert do etykiet i strażnik regresji."""
import json
import unittest
from datetime import date

from models import ProductDeal, StoreName
from tools import accuracy
from tools.accuracy import check_offer, evaluate_page, match_page, name_similarity, parse_conditions

LEAFLET = {"id": "test", "store": "Lidl"}


def deal(name, price, box="0.1,0.1,0.2,0.1", **kw):
    kw.setdefault("unit", "szt.")
    return ProductDeal(id=f"{name}{price}", leaflet_id="test", store=StoreName.LIDL, name=name, promo_price=price,
                       source_box=box, **kw)


def label(name, price, at=(0.15, 0.15), **kw):
    return {"name": name, "price": price, "at": list(at), **kw}


class NameSimilarityTest(unittest.TestCase):
    def test_ocr_typos_and_missing_brand(self):
        self.assertGreater(name_similarity("WĘDLINIARNIA Kiełbasa z kaczką", "WEDLINIARNIA Kietbasa z kaczka 270 g"), 0.85)
        self.assertGreater(name_similarity("MLEKOVITA Masło klarowane", "Masto klarowane 500 g"), 0.55)

    def test_different_products(self):
        self.assertLess(name_similarity("Kiwi", "Truskawki klasa I; opak. 250 g"), 0.3)
        self.assertLess(name_similarity("Ser Camembert", "Szynka wieprzowa"), 0.3)
        self.assertEqual(name_similarity("Orzeszki Nic Nac's", "/ 1 opak"), 0)


class MatchTest(unittest.TestCase):
    def test_wrong_price_is_a_price_error_not_a_miss(self):
        m = match_page([label("Kiwi", 0.99)], [deal("Kiwi 1 szt", 9.90)])
        self.assertEqual((len(m.pairs), m.missed, m.extra), (1, [], []))
        self.assertIn("cena", check_offer(*m.pairs[0]))

    def test_same_price_and_place_do_not_match_a_different_product(self):
        m = match_page([label("Masło ekstra", 3.99)], [deal("Kefir naturalny", 3.99)])
        self.assertEqual((m.pairs, len(m.missed), len(m.extra)), ([], 1, 1))

    def test_weak_name_matches_only_in_place(self):
        offer = label("Chipsy Lay's Max", 7.99)
        self.assertEqual(len(match_page([offer], [deal("Frito Lay", 7.99)]).pairs), 1)
        self.assertEqual(match_page([offer], [deal("Frito Lay", 7.99, box="0.7,0.7,0.1,0.1")]).pairs, [])

    def test_same_name_twice_pairs_by_price(self):
        offers = [label("Płat z karpia", 2.49, app=False), label("Płat z karpia", 1.79, app=True)]
        m = match_page(offers, [deal("Płat z karpia", 1.79), deal("Płat z karpia", 2.49)])
        self.assertEqual([(o["price"], d.promo_price) for o, d in m.pairs], [(2.49, 2.49), (1.79, 1.79)])

    def test_same_name_twice_pairs_by_place_when_prices_are_wrong(self):
        offers = [label("Lakier do włosów", 20.99, at=(0.1, 0.6)), label("Lakier do włosów", 9.69, at=(0.6, 0.6))]
        deals = [deal("Lakier do włosów", 1.00, box="0.55,0.55,0.2,0.1"), deal("Lakier do włosów", 2.00, box="0.05,0.55,0.2,0.1")]
        self.assertEqual([d.promo_price for _, d in match_page(offers, deals).pairs], [2.00, 1.00])

    def test_second_valid_price_of_a_tile_is_not_extra(self):
        offer = label("Twaróg sernikowy", 4.89, n=2, regular=[9.79], app=True)
        m = match_page([offer], [deal("Twaróg sernikowy", 9.79), deal("Twaróg sernikowy", 4.89), deal("Twaróg sernikowy", 1.11)])
        self.assertIn(m.pairs[0][1].promo_price, (4.89, 9.79))
        self.assertEqual((len(m.variants), [d.promo_price for d in m.extra]), (1, [1.11]))

    def test_optional_offers_do_not_count(self):
        page = {"page": 1, "offers": [label("Delicje", 4.99, optional=True), label("Kiwi", 0.99)]}
        for deals in ([], [deal("Delicje", 5.99)]):
            r = evaluate_page(LEAFLET, page, deals)
            self.assertEqual((r.labels, r.found, r.matched), (1, 0, 0))


class CheckTest(unittest.TestCase):
    def errors(self, offer, d, dates=None):
        return set(check_offer(offer, d, dates))

    def test_correct_offer(self):
        d = deal("Schab z wędzarni", 6.99, unit="kg", unit_price=46.6, regular_price=8.99, conditions="przy zakupie 2 szt.",
                 valid_from=date(2026, 12, 21), valid_to=date(2026, 12, 23))
        offer = label("Schab z wędzarni", 6.99, n=2, regular=[8.99], size=[[0.15, "kg"]])
        self.assertEqual(self.errors(offer, d, ["2026-12-21", "2026-12-23"]), set())
        self.assertEqual(self.errors(offer, d, ["2026-12-21", "2026-12-24"]), {"daty"})
        self.assertEqual(self.errors({**offer, "app": True}, d), {"warunek"})
        self.assertEqual(self.errors({**offer, "size": [[0.5, "kg"]]}, d), {"wielkość"})
        self.assertEqual(self.errors({**offer, "regular": [9.99]}, d), {"regularna"})

    def test_second_item_price(self):
        offer = label("Ser tarty", 8.29, n=2, second=2.69, regular=[8.29])
        for price, wrong in ((8.29, False), (5.49, False), (2.69, True)):
            d = deal("Ser tarty", price, conditions="przy zakupie 2 szt.", regular_price=None if price == 8.29 else 8.29)
            self.assertEqual("cena" in self.errors(offer, d), wrong, price)

    def test_lowest_30_day_price_does_not_replace_printed_regular_price(self):
        offer = label("Baton", 2.65, regular=[3.99], lowest30=2.66)
        self.assertEqual(self.errors(offer, deal("Baton", 2.65, regular_price=2.66)), {"regularna"})
        # Żabka: "najniższa cena" niższa od ceny promocyjnej — brak ceny regularnej jest poprawny
        self.assertEqual(self.errors(label("Makaron", 6.99, lowest30=5.50), deal("Makaron", 6.99)), set())

    def test_goods_by_weight(self):
        offer = label("Karp wędzony", 4.49, per="100g")
        ok = deal("Karp wędzony", 4.49, unit="kg", unit_price=44.9, sold_by_weight=True)
        self.assertEqual(self.errors(offer, ok), set())
        self.assertEqual(self.errors(offer, ok.model_copy(update={"unit_price": 4.49})), {"wielkość"})
        # Zła cena i policzona z niej cena za kg to jeden błąd
        self.assertEqual(self.errors(offer, ok.model_copy(update={"promo_price": 9.99, "unit_price": 99.9})), {"cena"})

    def test_unknown_fields_are_not_judged(self):
        offer = label("Zestaw", 25.99, app=True, unknown=["condition", "size"], size=[[1, "kg"]])
        self.assertEqual(self.errors(offer, deal("Zestaw", 25.99)), set())

    def test_conditions(self):
        self.assertEqual(parse_conditions("z aplikacją Lidl Plus, przy zakupie 3 szt., limit 6 szt."),
                         {"app": True, "n": 3, "limit": 6, "spend": None})
        self.assertEqual(parse_conditions("2+1 gratis")["n"], 3)
        self.assertEqual(parse_conditions("drugi produkt 50% taniej")["n"], 2)
        self.assertEqual(parse_conditions("przy zakupach za min. 10 zł"), {"app": False, "n": 1, "limit": None, "spend": 10})
        self.assertEqual(parse_conditions(None)["n"], 1)


class CompareTest(unittest.TestCase):
    def test_same_error_with_another_reading_is_neither_fixed_nor_new(self):
        page = {"page": 1, "offers": [label("Kiwi", 0.99)]}
        before, after = ({"RAZEM": {"errors": evaluate_page(LEAFLET, page, [d]).errors}}
                         for d in (deal("Kiwi 1 szt", 9.90), deal("Kiwi sztuka", 2.49)))
        self.assertEqual(accuracy.error_keys(before).keys(), accuracy.error_keys(after).keys())


class BaselineTest(unittest.TestCase):
    """Odczyt opisanych stron nie może się wyraźnie pogorszyć. Po poprawie parsera podnieś poprzeczkę:
    przepisz recall i cenę z wiersza RAZEM do tests/truth/baseline.json."""

    def test_not_worse_than_baseline(self):
        baseline = json.loads((accuracy.TRUTH / "baseline.json").read_text(encoding="utf-8"))
        total = accuracy.evaluate()["RAZEM"]
        rates = total.rates()
        self.assertEqual(total.labels, baseline["labels"], "zmieniły się etykiety — zmierz baseline od nowa")
        self.assertGreaterEqual(rates["recall"], baseline["recall"] - 0.05)
        self.assertLessEqual(rates["cena"], baseline["wrong_price"] + 0.03)


if __name__ == "__main__":
    unittest.main()
