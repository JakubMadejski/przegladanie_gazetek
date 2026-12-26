"""Źle odczytane ceny: drobny druk Dino, ceny i odznaki sąsiednich kafelków, jedynka podobna do siódemki."""
import unittest
from collections import Counter

from extractor.dino_tiles import _settled, find_tiles, net_unit_price, settle_prices, tile_crop, tile_terms
from extractor.leaflet_parser import PriceToken, _fix_by_tags, _fix_struck, build_blocks, extract_offers
from extractor.ocr import OcrLine, OcrPage
from extractor.price_reread import reread_price


def line(text, x, y, w=200, h=32, conf=0.5):
    return OcrLine(x, y, w, h, text, conf)


def column(*texts, x=100, y=1000):
    """Opis Dino: linie jedna pod drugą, równane do lewej."""
    return [line(t, x, y + 36 * i, w=14 * len(t)) for i, t in enumerate(texts)]


def dino_tile(*texts):
    return find_tiles(OcrPage(1786, 2467, column(*texts)))[0]


def crops(tile, *readings):
    """Udawany drugi odczyt: kolejne wersje opisu dla skali 2, 3 i 4."""
    x0, y0 = tile_crop(tile)[:2]
    pages = dict(zip((2, 3, 4), readings))
    return lambda scale: [OcrLine((l.x - x0) * scale, (l.y - y0) * scale, l.w * scale, l.h * scale, l.text, 0.5)
                          for l in column(*pages.get(scale, ()))]


CHEESE = ("Ser Królewski", "150 g", "Cena przy zakupie", "1 szt. - 5,49 zł", "({} zł/kg)", "Cena za szt.", "przy zakupie",
          "3 szt. - 3,99 zł", "(26,60 zł/kg)", "Najniższa cena", "z 30 dni przed", "obniżką: 5,19 zł")


def cheese(per_kg):
    return [t.format(per_kg) for t in CHEESE]


class TestDinoSmallPrint(unittest.TestCase):
    def test_misread_unit_price_does_not_change_the_price(self):
        self.assertEqual(dino_tile(*cheese("56,60")).tiers, {1: 5.49, 3: 3.99})
        # Tu źle odczytana jest cena: 5,75 zł za 500 g to 11,50 zł/kg
        tile = dino_tile("Kopytka", "500 g", "1 szt. - 6,75 zł (11,50 zł/kg)", "3 szt. - 3,99 zł (7,98 zł/kg)")
        self.assertEqual(tile.tiers[1], 5.75)

    def test_cyrillic_letters_in_the_condition(self):
        tile = dino_tile("Mokra karma Doogy", "6 szt. x 100 g", "Cena przy zakupie 1 opak. - 5,79 zł",
                         "Cena za opak. przy zakupie", "3 opаk. - 5,95 zł")          # "а" z cyrylicy
        self.assertEqual((tile_terms(tile, 3.95), tile.packs), ((3, 5.79), True))

    def test_most_readings_win(self):
        text = "Herbata ziołowa Tea|20 x 1,6 g|Cena przed obniżką: {} zł|Najniższa cena z 30 dni|przed obniżką: 3,49 zł"
        tile = dino_tile(*text.format("5,49").split("|"))
        settle_prices(tile, 2.99, crops(tile, *[text.format("3,49").split("|")] * 3))
        self.assertEqual((tile.before, tile.lowest), (3.49, 3.49))

    def test_undecided_price_is_dropped(self):
        text = "Karma Doogy dla psa|1,26 kg|3,45 zł/kg|Cena przed obniżką: {} zł"
        tile = dino_tile(*text.format("6,99").split("|"))
        settle_prices(tile, 4.35, crops(tile, *[text.format(v).split("|") for v in ("-", "5,99", "6,99")]))
        self.assertEqual((tile.before, tile.unclear), (None, True))

    def test_lowest_price_as_unclear_as_the_old_price(self):
        text = "Herbatka owocowa Teekanne|20 torebek x 2 g|122,25 zł/kg|Cena przed obniżką: {} zł|Najniższa cena z 30 dni|przed obniżką: {} zł"
        tile = dino_tile(*text.format("€,49", "€,49").split("|"))
        settle_prices(tile, 4.89, crops(tile, *[text.format(*v).split("|") for v in (("5,49", "6,49"), ("5,49", "5,49"), ("6,49", "6,49"), ("6,49", "6,49"))]))
        self.assertEqual((tile.before, tile.lowest), (None, None))

    def test_badge_decides_between_readings(self):
        text = "Smoczy owoc suszony|150 g|53,27 zł/kg|Cena przed obniżką: {} zł"
        tile = dino_tile(*text.format("2,99").split("|"))
        tile.percent = 38
        settle_prices(tile, 7.99, crops(tile, *[text.format(v).split("|") for v in ("12,99", "2,99", "-")]))
        self.assertEqual(tile.before, 12.99)

    def test_no_image_keeps_the_first_reading(self):
        tile = dino_tile(*cheese("36,60"))
        settle_prices(tile, 3.99, lambda scale: [])
        self.assertEqual((tile.tiers[1], tile.lowest), (5.49, 5.19))

    def test_text_of_the_next_column_is_ignored(self):
        tile = dino_tile("Jogurt naturalny grecki", "400 g", "6,73 zł/kg", "Cena przed obniżką: 2,99 zł")
        own = crops(tile, *[("Jogurt naturalny grecki", "400 g", "6,73 zł/kg", "Cena przed obniżką: 2,99 zł")] * 3)
        settle_prices(tile, 2.69, lambda scale: own(scale) + [line("przed obniżką: 3,", 330 * scale, 55 * scale, 80 * scale, 32 * scale)])
        self.assertEqual(tile.before, 2.99)

    def test_votes(self):
        def fits(v):
            return v <= 4.79
        self.assertEqual(_settled(Counter({5.69: 3, 6.69: 1}), fits, 5.69), 3.69)      # wyższa niż jedna sztuka: to 3,69
        self.assertIsNone(_settled(Counter({3.49: 2, 3.99: 1}), fits, 3.49))
        self.assertIsNone(_settled(Counter({3.49: 2}), fits, None))                    # nowa cena musi być w trzech odczytach

    def test_net_weight(self):
        tile = dino_tile("Mintaj polędwice", "500 / 450 g", "44,42 zł/kg", "Cena przed obniżką: 24,99 zł")
        self.assertEqual(net_unit_price(tile, 19.99), 44.42)
        self.assertIsNone(net_unit_price(dino_tile("Mintaj polędwice", "450 g", "44,42 zł/kg", "Cena przed obniżką: 24,99 zł"), 19.99))


class TestNeighbours(unittest.TestCase):
    def test_two_descriptions_side_by_side(self):
        left = ["DEZODORANT", "REXONA", "40-150 ml; różne rodzaje;", "Najniższa cena z 30 dni przed obniżką: 11,97 zł"]
        right = ["DEZODORANT", "GARNIER", "50 ml; różne rodzaje;", "Najniższa cena z 30 dni przed obniżką: 13,49 zł"]
        lines = [line(t, x, 680 + 27 * i, 330 if i == 3 else 200, 24) for x, texts in ((769, left), (1102, right)) for i, t in enumerate(texts)]
        self.assertEqual(sorted([l.text for l in b.lines] for b in build_blocks(lines, 25, 1500)), sorted([left, right]))

    def test_price_and_condition_of_the_next_tile(self):
        """POLOmarket s. 54: ręcznik ma tylko "drugi produkt 50% taniej", a cena obok należy do kapsułek."""
        lines = [line("DRUGI PRODUKT", 54, 1123, 339, 36), line("50%", 44, 1159, 351, 118), line("TANIEJ", 47, 1274, 339, 77),
                 line("Ręcznik", 455, 1135, 119, 42), line("papierowy", 437, 1179, 153, 39), line("Lanna", 455, 1213, 119, 39),
                 line("1 opak. - 2 rolki", 446, 1254, 128, 27),
                 line("-45% OD 46,99 ZŁ -", 708, 1085, 104, 15), line("CENY REGULARNEJ", 708, 1100, 104, 15),
                 line("PRZY ZAKUPIE 2 OPAK.", 690, 1126, 137, 18), line("2513", 672, 1147, 143, 69), line("/ 1 opak.", 744, 1197, 102, 35),
                 line("-1% OD 25,99 ZŁ - NAJNIŻSZEJ", 672, 1245, 170, 25),
                 line("Kapsułki do prania Persil", 865, 1075, 293, 40),
                 line("1 opak. - 20 szt. - 22 szt.", 868, 1106, 265, 24), line("1 szt - 1,17 zł przy zakupie 2 opak.", 865, 1129, 244, 18),
                 line("1 szt - 2,14 zł przy zakupie 1 opak.", 868, 1147, 247, 21)]
        offers = extract_offers(OcrPage(1237, 2050, lines), "POLOmarket", 54)
        self.assertEqual([(o["name"][:8], o["promo_price"], o["low_30"]) for o in offers], [("Kapsułki", 25.73, 25.99)])

    def test_second_product_label_is_not_a_part_of_the_description(self):
        lines = [line("Pistacje prażone", 595, 1210, 178, 30), line("solone Bacalis", 618, 1240, 155, 27),
                 line("100 g. 1 kg - 49,90 zł", 651, 1266, 122, 21), line("cena regularna: 5,99 zł/100 g, 16% taniej", 526, 1300, 247, 21),
                 line("DRUGI PRODUKT", 398, 1340, 306, 33), line("50%", 387, 1375, 327, 119),
                 line("16% TANIEJ", 818, 1227, 140, 27), line("499", 818, 1278, 110, 83)]
        offer = extract_offers(OcrPage(1237, 2050, lines), "POLOmarket", 7)[0]
        self.assertEqual((offer["promo_price"], offer["regular_price"], offer["conditions"]), (4.99, 5.99, None))


class TestReadings(unittest.TestCase):
    def token(self, value, *tags):
        return PriceToken(line("", 0, 0), value, tags=[line(t, 0, 0) for t in tags])

    def test_price_must_fit_the_badges(self):
        for value, tags, want in ((25.13, ("-45% OD 46,99 ZŁ", "-1% OD 25,99 ZŁ"), 25.73), (25.73, ("-45% OD 46,99 ZŁ",), 25.73),
                                  (9.99, ("-45% OD 46,99 ZŁ",), 9.99)):
            t = self.token(value, *tags)
            _fix_by_tags(t)
            self.assertEqual(t.value, want)

    def test_struck_price_with_misread_nines(self):
        self.assertEqual(_fix_struck(4.88, self.token(3.00, "39% TANIEJ")), 4.99)
        self.assertEqual(_fix_struck(4.99, self.token(3.00, "39% TANIEJ")), 4.99)

    def test_one_that_looks_like_seven(self):
        def reader(*texts):
            by_scale = dict(zip((2, 3, 4, 5), texts))

            def region(path, box, scale):
                whole = box[0] < 443              # wycinek z samymi groszami zaczyna się w środku ceny
                return [line(by_scale[scale] if whole else "99", 0, 0, 180, 150)]
            return region
        price = line("799", 443, 1710, 92, 77, 0.3)
        read = reread_price("x", price, 7.99, reader("199", "799", "199", "199"), "POLOmarket")
        self.assertEqual((read.value, read.sure, 7.99 in read.others), (1.99, True, False))
        self.assertEqual(reread_price("x", price, 7.99, reader("799", "799", "799", "799"), "POLOmarket").value, 7.99)
        self.assertEqual(reread_price("x", price, 7.99, reader("799", "799", "199", "199"), "Dino").value, 7.99)


if __name__ == "__main__":
    unittest.main()
