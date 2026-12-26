"""Ostatnie pojedyncze oferty, których program nie czytał albo czytał z błędem (26.12.2026)."""
import unittest
from unittest import mock

import extractor.leaflet_parser as lp
from extractor.name_reread import pick_word
from extractor.ocr import OcrLine, OcrPage
from extractor.parser import DealParser
from extractor.price_facts import parse_facts
from extractor.spelling import unglued
from extractor.synonyms import canonical
from extractor.taxonomy import classify
from extractor.variants import read_query
from models import StoreName


def line(text, x, y, w, h=20, conf=1.0):
    return OcrLine(x, y, w, h, text, conf)


class PriceTokensTest(unittest.TestCase):
    def tokens(self, lines, store):
        return [t.value for t in lp.find_price_tokens(OcrPage(1500, 2343, lines, None), 20, store=store)]

    def test_letter_o_instead_of_zero(self):
        self.assertEqual(self.tokens([line("O79*", 1061, 1614, 291, 164, 0.3)], "Żabka"), [0.79])

    def test_number_under_per_100g_is_the_old_price(self):
        tile = [line("-100", 1059, 465, 73, 29), line("299", 1047, 500, 90, 62)]
        self.assertEqual(self.tokens(tile, "Stokrotka"), [])
        self.assertEqual(self.tokens(tile[1:], "Stokrotka"), [2.99])
        self.assertEqual(self.tokens([line("100 g", 1059, 465, 73, 29), tile[1]], "Stokrotka"), [2.99])      # gramatura w opisie


class PriceFactsTest(unittest.TestCase):
    def test_wrong_size_in_print(self):
        facts = parse_facts(["330 ml; 14,98 zł/l", "cena poza zestawem:", "7,99 zł; 19,98 zł/l"], size_hint=("l", 0.33))
        self.assertEqual((facts.check(5.99), facts.other_size(5.99)), (2, ("l", 0.4)))
        self.assertEqual(facts.check(6.99), -1)
        right = parse_facts(["2 l; 2,00 zł/l", "cena poza zestawem:", "6,30 zł; 3,15 zł/l"], size_hint=("l", 2.0))
        self.assertIsNone(right.other_size(3.99))

    def test_round_price(self):
        self.assertEqual([lp._round_price(v) for v in (7.6995, 6.992, 11.983, 4.99)], [7.7, 6.99, 11.99, 4.99])


class NamesTest(unittest.TestCase):
    def test_short_middle_line(self):
        block = lp.Block([line("Zawieszka", 633, 1594, 113, 27), line("do WC", 633, 1624, 77, 24), line("Domestos**", 633, 1650, 131, 28),
                          line("wybrane rodzaje***", 636, 1678, 113, 18), line("1 opak. - 3 x 48 g", 633, 1693, 158, 20)])
        self.assertEqual(lp.block_to_product(block, 21).name, "Zawieszka do WC Domestos")

    def test_candle_size_and_glued_beer_style(self):
        self.assertEqual(pick_word("40/6", ["40/60", "40/60"]), "40/60")
        self.assertEqual(pick_word("40/6", ["40/60", "40/50"]), "40/6")
        known = lambda word, lang: lang == "pl" and word in {"spokój", "kanapa"}
        self.assertEqual(unglued("Spokojipa", known), ("Spokój", "IPA"))
        self.assertIsNone(unglued("Kanapa", known))
        self.assertEqual(classify("Fontanna stożkowa"), "dom")


class LostAtTheEndTest(unittest.TestCase):
    """Oferty dobrze odczytane, a potem odrzucone jako napis z opakowania, bo nazwy nie znał słownik rodzajów."""
    def deal(self, name, store, caps):
        block = lp.Block([line(name, 100, 100, 300, 28), line("500 g; 23,98 zł/kg", 100, 135, 200)])
        product = lp.Product(block, name, ("kg", 0.5), parse_facts(["500 g; 23,98 zł/kg"], size_hint=("kg", 0.5)), [lp.PriceToken(line("1199", 100, 300, 200, 90), 11.99)])
        raw = {**lp._base_offer(product, OcrPage(1500, 2343, [], None), 39, caps), "promo_price": 11.99}
        return DealParser.parse_raw_deal(raw, "x", store)

    def test_unknown_word_in_capitals(self):
        self.assertIsNotNone(self.deal("XYLOFIX NATURO", StoreName.STOKROTKA, True))
        self.assertIsNone(self.deal("PILOS", StoreName.LIDL, False))         # sama marka

    def test_kinds(self):
        for name, kind in {"Mix sałat XXL": "owoce_warzywa", "Erytrytol, ksylitol": "sypkie", "Półbagietka francuska": "pieczywo", "Karczek pieczony": "wedliny",
                           "Płyn micelarny Garnier": "kosmetyki", "Płyn Cif spray": "chemia", "Pulpety w sosie koperkowym": "dania", "Pampers pants": "dziecko"}.items():
            self.assertEqual(classify(name), kind, name)


class ListTest(unittest.TestCase):
    def test_paper_plates_and_cups(self):
        for query, text in (("papierowe talerzyki", "talerzyki"), ("talerze jednorazowe", "talerzyki"), ("papierowe kubki", "kubeczki jednorazowe"),
                            ("ręcznik papierowy", "ręcznik papierowy"), ("talerz", "talerz")):
            self.assertEqual(canonical(query), text)

    def test_gluten_free_pitta_is_bread(self):
        name = "Bezglutenowe Chlebki Pitta 220 g"
        self.assertEqual(classify(name), "pieczywo")
        self.assertTrue(read_query("chleb bezglutenowy").matches(name))
        self.assertFalse(read_query("chleb").matches(name))

    def test_plain_product_is_not_its_variant(self):
        for query, name, fits in (("sałata", "Mix sałat XXL Gardinia", False), ("sałata", "Sałata lodowa", True), ("mix sałat", "Mix sałat XXL Gardinia", True),
                                  ("cynamon", "Laski cynamonu", False), ("cynamon", "Cynamon mielony", True), ("laski cynamonu", "Laski cynamonu", True)):
            self.assertEqual(read_query(query).matches(name), fits, (query, name))


class LostNameTest(unittest.TestCase):
    def test_struck_price_beside_the_brand(self):
        block = lp.Block([line("PILOS", 1040, 502, 66, 21), line("4,99*", 909, 512, 122, 48), line("Napój wysokobiałkowy", 1036, 530, 227, 25),
                          line("czekoladowy lub waniliowy**", 1036, 555, 286, 28), line("350 g/330 ml", 1036, 586, 119, 24)])
        self.assertEqual(lp.block_to_product(block, 35).name, "PILOS Napój wysokobiałkowy czekoladowy lub waniliowy 350 g/330 ml")

    def test_long_first_line_is_not_a_footer(self):
        name = [line("Flaki wołowe z indykiem i warzywami Zupy", 65, 1643, 578, 34), line("z Naszej Kuchni, 450 g", 65, 1674, 304, 34), line("22,20 zł/kg", 65, 1704, 116, 26)]
        self.assertEqual([len(b.lines) for b in lp.build_blocks(name, 34, 1146)], [3])
        self.assertEqual([len(b.lines) for b in lp.build_blocks([name[0], line("Smacznego", 65, 1674, 304, 34)], 34, 1146)], [1])

    def test_name_glued_to_the_can(self):
        block = lp.Block([line("puszka 0,5 l", 496, 963, 74, 18), line("(1 l = 5,98)", 493, 983, 67, 20)])
        product = lp.Product(block, "puszka 0,5 l", ("l", 0.5), name_top=963)
        read = [line("Piwo", 496, 906, 46, 23), line("Żywiec", 495, 931, 66, 29), line("puszka 0,5 l", 495, 965, 72, 18)]
        for second, name in ((read, "Piwo Żywiec"), (read[2:], "puszka 0,5 l")):
            product.name = "puszka 0,5 l"
            with mock.patch.object(lp, "_region_lines", side_effect=[read, second]):
                lp._name_above(product, OcrPage(1083, 1708, [], None), 21)
            self.assertEqual(product.name, name)


class TilesTest(unittest.TestCase):
    def test_discount_print_between_price_and_name(self):
        tags = [line("/ 1 szt.", 149, 1538, 86, 33), line("-1% OD 9,99 ZŁ - NAJNIZSZEJ", 65, 1591, 164, 15),
                line("CENY Z OSTATNICH", 92, 1606, 107, 18), line("30 DNI PRZED OBNIZKA", 83, 1621, 128, 18)]
        price = lp.PriceToken(line("989", 95, 1481, 107, 80), 9.89, tags=tags)
        name = lp.Block([line("Płyn do toalet", 45, 1653, 152, 30), line("Domestos**", 48, 1680, 125, 27)])
        self.assertTrue(lp._touches_through_tags(name, price, 21))
        self.assertFalse(lp._touches_through_tags(lp.Block([line("Płyn do toalet", 45, 1720, 152, 30)]), price, 21))

    def test_price_with_app_above_the_one_without(self):
        page = OcrPage(1500, 2343, [line("bez aplikacji", 1238, 1616, 157, 34)], None)
        product = lp.Product(lp.Block([line("NAPÓJ TYMBARK", 1194, 1246, 245, 34)]), "NAPÓJ TYMBARK", ("l", 2.0), parse_facts(
            ["2 l; przy zakupie 2 szt.: 2,00 zł/l (z aplikacją), 2,10 zł/l (bez aplikacji)"], size_hint=("l", 2.0)))
        def read(*texts):
            with mock.patch.object(lp, "_region_lines", side_effect=[[line(t, 1234, 1455, 200, 97)] for t in texts]):
                found = lp._price_with_app(product, line("4.19", 1246, 1650, 60, 44), 4.19, page, [3.99, 4.19])
                return found and found.text
        self.assertEqual(read("399", "389", "399"), "3.99")
        self.assertIsNone(read("399", "xx", "-10%"))

    def test_fruit_sold_by_piece(self):
        page = OcrPage(1237, 2050, [], None)
        def size(name, *text):
            block = lp.Block([line(t, 39, 1120 + 25 * i, 200) for i, t in enumerate((name, "1 kg", *text))])
            product = lp.Product(block, f"{name} 1 kg", ("kg", 1.0), prices=[lp.PriceToken(line("399", 80, 1010, 107, 83), 3.99, tags=[line("/ 1 szt.", 164, 1067, 68, 27)])])
            base = lp._base_offer(product, page, 14)
            return base["name"], base["unit_info"]
        self.assertEqual(size("Awokado", "cena regularna: 5,99 zł/szt., 33% taniej"), ("Awokado", "1 szt"))
        self.assertEqual(size("Kawa ziarnista", "cena regularna: 79,99 zł/szt."), ("Kawa ziarnista 1 kg", "1 kg"))


if __name__ == "__main__":
    unittest.main()
