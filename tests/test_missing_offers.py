"""Oferty, które ginęły przy czytaniu gazetek (Stokrotka, POLOmarket, Żabka, Aldi), i nazwy poprawiane słownikiem."""
import unittest
from unittest import mock

import extractor.leaflet_parser as lp
from extractor.names import NameFixer
from extractor.ocr import OcrLine, OcrPage
from extractor.price_facts import parse_facts
from extractor.spelling import unglued, with_marks


def line(text, x, y, w, h=20, conf=1.0):
    return OcrLine(x, y, w, h, text, conf)


def offers(lines, store="Stokrotka", page=5, size=(1500, 2343)):
    return {o["name"]: o for o in lp.extract_offers(OcrPage(*size, list(lines), None), store, page)}


FOOTER = [line("Promocje cenowe nie łączą się. Przekreślona cena oznacza cenę sprzed obniżki", 100, 2224, 1310)]


class BlocksTest(unittest.TestCase):
    def test_long_fine_print_touching_the_next_column(self):
        found = offers([
            line("SER MASCARPONE", 765, 681, 265, 31), line("SER MOZZARELLA", 1102, 681, 255, 31),
            line("FARM MILK", 765, 712, 160, 27), line("GALBANI", 1102, 711, 133, 28),
            line("250 g; przy zakupie 2 szt.: 23,96 zł/kg", 769, 739, 299, 28), line("125 g; Lactalis;", 1102, 742, 122),
            line("Przy zakupie 1 szt.: 6,99 zł (27,96 zł/kg)", 769, 766, 320), line("przy zakupie 2 szt.: 35,92 zł/kg", 1085, 766, 265),
            line("Przy zakupie 1 szt.: 5,59 zł (44,72 zł/kg)", 1102, 787, 316, 24),
            line("599", 925, 1063, 143, 85), line("449", 1255, 1063, 146, 85), *FOOTER])
        self.assertEqual({k.split(" 1")[0]: v["promo_price"] for k, v in found.items()}, {"SER MASCARPONE FARM MILK": 5.99, "SER MOZZARELLA GALBANI": 4.49})

    def test_alcohol_warning_does_not_join_tiles(self):
        lines = [line("PIWO ZŁOTE LWY", 785, 440, 180), line("500 ml; butelka", 785, 470, 105, 13), line("PIWO JOHANNES", 1044, 440, 183),
                 line("500 ml; butelka", 1044, 470, 105, 13), line("1/2 LITRA PIWA ZAWIERA 25 GRAMÓW", 820, 490, 580, 24),
                 line("CZYSTEGO ALKOHOLU ETYLOWEGO.", 820, 516, 560, 24)]
        self.assertEqual(len(lp.build_blocks(lines, 15, 1500)), 2)

    def test_name_above_the_size_not_the_print_on_the_lid(self):
        block = lp.Block([line("IMIACIA", 270, 572, 98), line("SAWIORD", 275, 586, 92), line("ESIOTRA", 274, 604, 94),
                          line("IMITACJA KAWIORU", 37, 608, 210, 20), line("ŁOSOSIA, JESIOTRA NICKAL", 37, 630, 294, 20),
                          line("110 g; 72,64 zł/kg", 39, 652, 110, 18)])
        self.assertEqual(lp.block_to_product(block, 17, True).name, "IMITACJA KAWIORU ŁOSOSIA, JESIOTRA NICKAL")

    def test_first_line_of_short_words(self):
        block = lp.Block([line("ŻEL DO WC", 1278, 1227, 122, 22), line("CILLIT BANG", 1278, 1251, 137, 22), line("750 ml; 15,96 zł/l", 1280, 1275, 144, 16)])
        self.assertTrue(lp.block_to_product(block, 17, True).name.startswith("ŻEL DO WC CILLIT BANG"))


class PriceFactsTest(unittest.TestCase):
    def test_range_of_packs(self):
        facts = parse_facts(["8 t. x 15 g - 10 t. x 16,5 g;", "różne rodzaje; 54,49-59,94 zł/kg"], size_hint=("kg", 0.12))
        self.assertEqual(facts.check(8.99), 2)

    def test_unit_price_of_drained_weight(self):
        facts = parse_facts(["680 g; cena jedn. 23,73 zł/kg"], size_hint=("kg", 0.68))
        self.assertEqual(facts.check(9.49), 0)
        self.assertEqual(parse_facts(["680 g; 23,73 zł/kg"], size_hint=("kg", 0.68)).check(9.49), -1)

    def test_misprinted_unit_price(self):
        self.assertEqual(parse_facts(["500 ml; 93,98 zł/l"], size_hint=("l", 0.5)).check(4.99), 1)
        facts = parse_facts(["opak. 500 g (1 kg = 49,98)"], size_hint=("kg", 0.5))
        self.assertTrue(facts.misprinted(9.99))
        self.assertFalse(facts.misprinted(7.99))

    def test_price_without_returning_bottles_is_not_current(self):
        facts = parse_facts(["1 szt. - 0,5 l; 5,98 zł/l", "Cena bez ekorabatu:", "3,49 zł; 6,98 zł/l", "cena poza zestawem:", "4,70 zł; 9,40 zł/l"], size_hint=("l", 0.5))
        self.assertEqual(facts.without_return, 3.49)
        self.assertEqual(facts.check(2.99), 2)
        self.assertNotEqual(facts.check(3.49), 2)


class TilesTest(unittest.TestCase):
    def test_wide_tiles_with_the_price_in_the_far_corner(self):
        found = offers([
            line("SER MOZZARELLA FARM MILK", 61, 120, 490, 31), line("125 g; kulka; przy zakupie 2 szt.: 21,52 zł/kg", 61, 165, 590, 24),
            line("269", 1180, 590, 190, 110), line("SER RADAMER SERENADA", 61, 1530, 300, 31), line("Spomlek; 25,90 zł/kg", 61, 1580, 210, 24),
            line("259", 1180, 2040, 190, 110), *FOOTER])
        self.assertEqual(sorted(o["promo_price"] for o in found.values()), [2.59, 2.69])

    def test_second_product_with_the_price_in_its_name(self):
        found = offers([
            line("PASTA DO ZĘBÓW", 800, 900, 240, 28), line("LACALUT", 800, 930, 140, 28), line("75 ml; różne rodzaje; 14,66 zł/100 ml", 800, 960, 330),
            line("FLORA - 17,99 zł/szt.", 800, 990, 280, 28), line("75 ml; 23,99 zł/100 ml", 800, 1020, 200), line("1099", 860, 1300, 190, 90), *FOOTER])
        self.assertEqual({k: v["promo_price"] for k, v in found.items() if "FLORA" in k}, {"PASTA DO ZĘBÓW FLORA": 17.99})
        self.assertIn(10.99, [o["promo_price"] for o in found.values()])

    def test_lost_first_one(self):
        token = lp.PriceToken(line("1 99", 889, 694, 161, 80, 0.3), 1.99, alts=[11.99], partial=True)
        product = lp.Product(lp.Block([line("ORZESZKI", 793, 817, 289)]), "ORZESZKI", ("kg", 0.25), parse_facts(["250 g; 47,96 zł/kg"], size_hint=("kg", 0.25)))
        self.assertEqual(lp._best_reading(product, token), (2, 11.99))

    def test_bottle_price_worked_out_from_two_prints(self):
        product = lp.Product(lp.Block([line("Piwo Warka Classic", 1400, 2100, 300)]), "Piwo Warka Classic", ("l", 0.5), parse_facts(
            ["1 szt. - 0,5 l; 5,98 zł/l", "Cena bez ekorabatu:", "3,49 zł; 6,98 zł/l"], size_hint=("l", 0.5)))
        self.assertEqual(lp._after_return(product, lp.PriceToken(line("349", 1609, 1335, 190, 130), 3.49))[1], 2.99)
        self.assertIsNone(lp._after_return(product, lp.PriceToken(line("399", 1609, 1335, 190, 130), 3.99)))

    def test_price_lost_under_supercena(self):
        page = OcrPage(1237, 2050, [line("SUPERCENA", 700, 400, 120, 27)], None)
        def read(reads):
            with mock.patch.object(lp, "_region_lines", side_effect=[[line(t, 650, 430, 170, 75)] for t in reads]):
                return [l.text for l in lp._under_supercena(page, [], 18)]
        self.assertEqual(read(["109%", "/ 1 szt.", "1099", "10%", "1099", "x"]), ["10.99"])
        self.assertEqual(read(["4999", "4999", "4999", "14999", "14999", "x"]), ["149.99"])
        self.assertEqual(read(["-999", "+999", "8039", "1499", "x", "x"]), [])


class SpellingTest(unittest.TestCase):
    WORDS = {"żelatyna", "łososie", "kurczaka", "olej", "marcowy", "mama", "mamą"}

    def known(self, word, lang):
        return lang == "pl" and word in self.WORDS or lang == "en" and word in {"goat", "friend"}

    def test_marks(self):
        self.assertEqual(with_marks("zelątyna", self.known), "żelatyna")
        self.assertEqual(with_marks("marçowy", self.known), "marcowy")
        self.assertEqual(with_marks("sawiord", self.known), "sawiord")

    def test_glued_preposition(self):
        self.assertEqual(unglued("zkurczaka", self.known), ("z", "kurczaka"))
        self.assertEqual(unglued("Olejz", self.known), ("Olej", "z"))
        self.assertIsNone(unglued("Friendz", self.known))

    def test_brands_and_logos_stay(self):
        fixer = NameFixer(["Ser gouda"], [], self.known)
        self.assertEqual(fixer.fix("ZELĄTYNA SPOŻYWCZA GELLWE"), "Żelatyna spożywcza Gellwe")
        self.assertEqual(fixer.fix("LOSOSIE Szynka szwarcwaldzka"), "LOSOSIE Szynka szwarcwaldzka")
        self.assertEqual(NameFixer(["Ser gouda"], []).fix("ZELĄTYNA SPOŻYWCZA"), "Zelątyna spożywcza")


if __name__ == "__main__":
    unittest.main()
