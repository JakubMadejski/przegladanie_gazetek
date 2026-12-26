"""Uwagi z trzeciej recenzji (26.12.2026): warunki, terminy i stare ceny z gazetek, okazje bez podpisu, dobór produktów."""
import unittest
from datetime import date
from unittest import mock

from agent.best_deals import _brandless, _similarity, best_deals, struck_proof
from extractor.dino_tiles import settle_prices
from extractor.leaflet_dates import PageDates
from extractor.leaflet_parser import _two_names, detect_offer_conditions
from extractor.ocr import OcrLine, OcrPage
from extractor.parser import DealParser
from extractor.synonyms import canonical
from extractor.taxonomy import classify
from models import ProductDeal, StoreName
from tests.test_misread_prices import crops, dino_tile
from tests.test_second_read import read
from tests.helpers import setUpModule, tearDownModule  # noqa: F401
from tests.test_variants import L, Base


def deal(name="Podudzia z kurczaka 1 kg", price=5.99, regular=12.49, store=StoreName.STOKROTKA, **kw):
    return ProductDeal(**{"id": name, "store": store, "name": name, "promo_price": price, "regular_price": regular, "raw_text": name, "leaflet_id": "l", **kw})


class TestConditions(unittest.TestCase):
    def found(self, text):
        return detect_offer_conditions(text, "Stokrotka")

    def test_price_of_one_piece_means_the_big_price_needs_two(self):
        self.assertEqual(self.found("ŁOSOŚ WELL DONE 100 g Przy zakupie 1 szt.: 13,99 zł"), ["przy zakupie 2 szt."])
        self.assertEqual(self.found("SEREK 150 g; przy zakupie 3 szt.: 13,27 zł/kg Przy zakupie 1 szt.: 2,69 zł"), ["przy zakupie 3 szt."])

    def test_four_packs(self):
        self.assertEqual(self.found("PIWO 500 ml; przy zakupie dwóch 4-paków: 5,58 zł/l Przy zakupie jednego 4-paka: 4,49 zł/puszka"),
                         ["przy zakupie 8 szt."])

    def test_which_of_two_thresholds(self):
        text = "10 szt.; przy zakupie 3 opak.: 1,00 zł/szt., przy zakupie 2 opak.: 1,10 zł/szt."
        for price, count in (("1099", 2), ("999", 3)):
            got = read("Stokrotka", [(100, 100, 120, 80, price), (100, 200, 300, 26, "JAJA EKOLOGICZNE"), (100, 230, 420, 18, text),
                                     (100, 252, 330, 18, "Przy zakupie 1 opak.: 15,99 zł (1,60 zł/szt.)")])
            [o] = got.values()
            self.assertEqual((o["conditions"], o["regular_price"]), (f"przy zakupie {count} szt.", 15.99))

    def test_struck_price_below_the_single_price_is_the_lowest_one(self):
        got = read("Stokrotka", [(100, 100, 120, 80, "999"), (180, 185, 50, 20, "14,99"), (100, 215, 300, 26, "LODY ZIELONA BUDKA"),
                                 (100, 245, 60, 18, "1 l"), (100, 267, 260, 18, "Przy zakupie 1 szt.: 20,99 zł")])
        [o] = got.values()
        self.assertEqual((o["regular_price"], o["low_30"]), (20.99, 14.99))


    def test_from_price_is_not_for_the_biggest_pack(self):
        raw = {"name": "Kawa Jacobs", "promo_price": 15.99, "unit_info": "0.25 kg",
               "raw_text": "Kawa Jacobs cena: 15,99-32,99 zł 52-250 g; 99,96-307,50 zł/kg"}
        self.assertEqual(DealParser.parse_raw_deal(raw, "l", StoreName.ZABKA).unit_price, 99.96)


class TestPageLayout(unittest.TestCase):
    def line(self, x, y, w, h, text):
        return OcrLine(x, y, w, h, text, 1.0)

    def test_banner_over_half_a_page(self):
        page = OcrPage(1000, 1500, [self.line(10, 40, 860, 34, "Od wtorku do poniedziałku 29.12.2026-4.01.2027"),
                                    self.line(480, 985, 340, 30, "Tylko w sobotę 2.01.2027"),
                                    self.line(20, 988, 250, 18, "SER CAMEMBERT FARM MILK")])
        dates = PageDates(page, ref=date(2026, 12, 26))
        self.assertEqual(dates.at((20, 988, 160, 1400)), (date(2026, 12, 29), date(2027, 1, 4)))
        self.assertEqual(dates.at((490, 1040, 640, 1400)), (date(2027, 1, 2), date(2027, 1, 2)))

    def test_only_stickers_do_not_limit_other_tiles(self):
        stickers = [l for x, y in ((100, 300), (600, 700)) for l in (self.line(x, y, 130, 16, "TYLKO W DNIACH"), self.line(x, y + 18, 130, 24, "29-31.12"))]
        dates = PageDates(OcrPage(1000, 1500, stickers), ref=date(2026, 12, 26))
        tiles = {i: [(x, y, x + 140, y + 80)] for i, (x, y) in enumerate(((100, 350), (600, 750), (100, 900), (600, 1200)))}
        found = dates.assign_stickers(tiles)
        self.assertEqual([dates.at(tiles[i][0], found.get(i))[1] for i in tiles], [date(2026, 12, 31)] * 2 + [None] * 2)

    def test_sticker_in_the_bottom_row(self):
        page = OcrPage(1000, 1500, [self.line(600, 1370, 130, 16, "TYLKO W DNIACH"), self.line(600, 1388, 130, 24, "29-31.12")])
        dates = PageDates(page, ref=date(2026, 12, 26))
        self.assertEqual([b.kind for b in dates.banners], ["sticker"])
        self.assertEqual(list(dates.assign_stickers({0: [(450, 1340, 590, 1410)], 1: [(100, 300, 240, 380)]})), [0])

    def test_names_of_two_tiles_in_one_line(self):
        name = self.line(391, 673, 572, 30, "KAWA EKSP. ZBOŻOWA NAPÓJ KAWOWY")
        rest = [self.line(391, 711, 123, 28, "ANATOL"), self.line(724, 708, 197, 28, "NESCAFÉ 3W1"),
                self.line(391, 739, 248, 24, "20 g; klasyczna"), self.line(724, 739, 201, 24, "15 g - 10 t.")]
        cut, x = _two_names(name, [name, *rest])
        self.assertEqual((name.text[:cut], x), ("KAWA EKSP. ZBOŻOWA", 724))
        self.assertIsNone(_two_names(name, [name, *rest[:3]]))         # jedna gramatura: jeden produkt


class TestDinoBadge(unittest.TestCase):
    def test_big_discount_without_a_badge_is_a_misread_price(self):
        text = "Burger wołowy Drosed|115 g|46,87 zł/kg|Cena przed obniżką: {} zł"
        for percent, before in ((None, None), (23, 6.99)):
            tile = dino_tile(*text.format("6,99").split("|"))
            tile.percent = percent
            settle_prices(tile, 5.39, crops(tile, *[text.format("6,99").split("|")] * 5))
            self.assertEqual(tile.before, before)


class TestBestDeals(unittest.TestCase):
    def test_struck_price_without_a_label(self):
        self.assertEqual(int(struck_proof(deal(), "mieso", []).discount), 52)
        self.assertIsNone(struck_proof(deal(), "kawa_herbata", []))                          # tyle taniej tylko świeże
        self.assertIsNone(struck_proof(deal(), "mieso", [deal("Indyk", 12.49, None)]))       # to cena sąsiada
        self.assertIsNone(struck_proof(deal(store=StoreName.LIDL), "mieso", []))
        self.assertEqual(struck_proof(deal(price=8.0, regular=12.0, low_30=10.0), "mieso", []).baseline, 10.0)

    def test_name_without_a_brand_proves_nothing(self):
        self.assertTrue(_brandless("Napój gazowany 2 l") and _brandless("Czekolada 220 g"))
        self.assertFalse(_brandless("Napój gazowany Kinley 1 l") or _brandless("KAWA MIELONA"))

    def test_one_word_names_are_compared(self):
        self.assertEqual(_similarity({"cytryny"}, {"cytryna"}), 1.0)
        self.assertEqual(_similarity({"cytryny"}, {"banany"}), 0.0)


class TestChoice(Base):
    def chosen(self, query, *deals):
        agent = self.agent_for(*deals)
        return [p.choice and (p.choice.matched_deal.name, p.choice.calculated_price)
                for p in agent.compare_basket(agent.parse_customer_query_to_items(query)).plan]

    def test_accusative(self):
        self.assertEqual([canonical(w) for w in ("pietruszkę", "marchewkę", "trochę")], ["pietruszka", "marchewka", "trochę"])
        self.assertEqual(self.chosen("pietruszkę", (L, "Krewetki z natką pietruszki 200 g", 9.99)), [None])

    def test_yoghurt_for_children_and_whole_chicken(self):
        self.assertEqual(self.chosen("jogurty dla dzieci", (L, "Jogurt naturalny 400 g", 2.0)), [None])
        both = ((L, "Elementy z kurczaka 1 kg", 5.0), (L, "Kurczak Sielski 1 kg", 9.0))
        self.assertEqual(self.chosen("kurczaka całego", *both), [("Kurczak Sielski 1 kg", 9.0)])

    def test_two_sausages_are_two_packs(self):
        self.assertEqual(self.chosen("2x parówki", (L, "Parówki Berlinki 240 g", 6.0)), [("Parówki Berlinki 240 g", 12.0)])

    def test_correction_does_not_run_in_circles(self):
        db = self.agent_for((L, "Krewetki koktajlowe 200 g", 9.99)).db
        with mock.patch("db.database.correct_query_typos", side_effect=lambda q, vocab: ({"pomidorki": "pomidorek"}.get(q, "pomidorki"), True)):
            self.assertEqual(db.search_deals_with_info("pomidorki"), ([], None))

    def test_kinds_and_units(self):
        self.assertEqual([classify(n) for n in ("Paluszki rybne 300 g", "Paluszki surimi 100 g")], ["dania", "ryby_przetw"])
        [item] = self.agent_for().parse_customer_query_to_items("czekolada mleczna 2 tabl.")
        self.assertEqual((item.query, item.quantity), ("czekolada mleczna", 2))


if __name__ == "__main__":
    unittest.main()
