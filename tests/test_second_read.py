"""Drugi odczyt z powiększonych wycinków: brakujące ceny, przekreślone ceny, gramatura i nazwy. Bez prawdziwego OCR."""
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from db.database import Database
from extractor.dino_tiles import price_beside_name
from extractor.leaflet_parser import detect_offer_conditions, extract_offers
from extractor.name_reread import better_line, missing_first_line, pick_word
from extractor.names import NameFixer
from extractor.ocr import OcrLine, OcrPage
from models import ProductDeal, StoreName

FILLER = [(20 + 60 * i, 1380, 50, 18, w) for i, w in enumerate(("abcd", "efgh", "ijkl", "mnop", "qrst"))]


def lines(*rows):
    return [OcrLine(x, y, w, h, t, 1.0) for x, y, w, h, t in rows]


def read(store, rows, enlarged=(), page_number=2):
    """Oferty strony, na której powiększenia pokazują linie `enlarged` (współrzędne strony)."""
    page = OcrPage(1000, 1400, lines(*rows, *FILLER), path=Path("page-002.webp"))

    def region(path, box, scale=3):
        return [OcrLine((l.x - box[0]) * scale, (l.y - box[1]) * scale, l.w * scale, l.h * scale, l.text, 1.0)
                for l in lines(*enlarged) if box[0] <= l.x and l.x2 <= box[2] and box[1] <= l.y and l.y2 <= box[3]]
    with mock.patch("extractor.leaflet_parser.ocr_region", side_effect=region):
        return {o["name"]: o for o in extract_offers(page, store, page_number)}


class TestMissingPrice(unittest.TestCase):
    TEA = [(100, 300, 220, 26, "Herbata czarna Saga"), (100, 330, 90, 18, "200 g"), (100, 352, 90, 18, "39,95 zł/kg")]
    BUN = [(100, 300, 220, 26, "Herbata czarna Saga"), (100, 330, 90, 18, "200 g")]

    def test_found_next_to_description_when_unit_price_agrees(self):
        got = read("POLOmarket", self.TEA, [(110, 220, 110, 70, "799")])
        self.assertEqual([o["promo_price"] for o in got.values()], [7.99])

    def test_price_against_unit_price_is_not_taken(self):
        self.assertEqual(read("POLOmarket", self.TEA, [(110, 220, 110, 70, "599")]), {})

    def test_without_unit_price_two_reads_must_agree(self):
        self.assertEqual([o["promo_price"] for o in read("POLOmarket", self.BUN, [(110, 220, 110, 70, "799")]).values()], [7.99])
        page = OcrPage(1000, 1400, lines(*self.BUN, *FILLER), path=Path("page-002.webp"))
        values = {2: "799", 3: "199"}

        def region(path, box, scale=3):
            return [OcrLine((110 - box[0]) * scale, (220 - box[1]) * scale, 110 * scale, 70 * scale, values.get(scale, ""), 1.0)]
        with mock.patch("extractor.leaflet_parser.ocr_region", side_effect=region):
            self.assertEqual(extract_offers(page, "POLOmarket", 2), [])


class TestNames(unittest.TestCase):
    def test_words(self):
        for page, big, expected in (
                ("jabtko", ["jabłko", "jabtko"], "jabłko"), ("RZEZNIK", ["RZEŹNIK", "RZEŹNIK"], "RZEŹNIK"),
                ("Łosoś", ["kosoś", "kosoś"], "Łosoś"),                    # "ł" widziane choć raz wystarczy
                ("Coca-Cola", ["Coca-Colo", "Coca-Colo"], "Coca-Cola"), ("kiszona", ["kiszong", "kiszong"], "kiszoną"),
                ("Lactourea", ["Lctourea", "Lctourea"], "Lactourea"), ("ZESTAW", ["ZESTĄW", "ZESTAW"], "ZESTAW"),
                ("żurawina", ["Zurawina", "zurawina"], "żurawina"), ("500", ["50O", "50O"], "500"),
                ("Masło", [], "Masło"), ("Pepsi", ["Repsi", "Tepsi"], "Pepsi")):
            self.assertEqual(pick_word(page, big), expected, page)

    def test_spaces(self):
        first = OcrLine(100, 100, 300, 30, "LALKA ZEZWISAJĄCYMI NOGAMI", 1.0)
        self.assertEqual(better_line(first, [lines((100, 101, 300, 28, "LALKA ZE ZWISAJĄCYMI NOGAMI"))] * 2), "LALKA ZE ZWISAJĄCYMI NOGAMI")
        first = OcrLine(100, 100, 300, 30, "OLEJ KUJAWSKI", 1.0)
        self.assertEqual(better_line(first, [lines((100, 101, 300, 28, "OLEJKUJAWSKI"))] * 2), "OLEJ KUJAWSKI")

    def test_lost_first_line(self):
        first = OcrLine(100, 100, 200, 30, "ŚWIĄTECZNY", 1.0)
        big = lines((100, 65, 80, 30, "KOC"), (100, 100, 200, 30, "ŚWIĄTECZNY"))
        self.assertEqual(missing_first_line(first, [first], [big, big]).text, "KOC")
        self.assertIsNone(missing_first_line(first, [first], [big, big[1:]]))                       # tylko jeden odczyt
        self.assertIsNone(missing_first_line(first, [first, big[0]], [big, big]))                   # OCR strony ją widział

    def test_name_ends_where_description_starts(self):
        got = read("Stokrotka", [(100, 100, 120, 80, "799"), (100, 300, 90, 34, "Frito Lay"), (102, 340, 300, 26, "CHIPSY LAY'S MAX"),
                                 (102, 370, 300, 26, "120 g; karbowane; zielona cebulka"), (102, 398, 160, 20, "66,59 zł/kg")])
        self.assertTrue(all(n.startswith("CHIPSY LAY'S MAX") for n in got), got.keys())

    def test_glued_and_split_words(self):
        fixer = NameFixer(["Płatki z kurczaka", "Zupa z kurczaka i warzywami", "Makaron tradycyjny", "Ser tradycyjny", "Ryż z warzywami"], [])
        for wrong, right in (("Skrzydełka zkurczaka łagodne", "Skrzydełka z kurczaka łagodne"), ("Ryż iwarzywami", "Ryż i warzywami"),
                             ("Makaron trady cyjny", "Makaron tradycyjny"), ("Zupa z kurczaka", "Zupa z kurczaka")):
            self.assertEqual(fixer.fix(wrong), right)


class TestDinoPriceBesideName(unittest.TestCase):
    def page(self, *extra):
        return OcrPage(1000, 1400, lines((300, 500, 110, 70, "1999"), (260, 590, 190, 24, "Rzymskie ognie Titan"),
                                         (600, 480, 110, 70, "5999"), (590, 590, 190, 24, "Zestaw Impuls"), *extra))

    def test_same_price_and_name(self):
        self.assertTrue(price_beside_name(self.page(), "Rzymskie ognie Titan 5 strzałów", 19.99))
        self.assertFalse(price_beside_name(self.page(), "Rzymskie ognie Titan 5 strzałów", 59.99))
        self.assertFalse(price_beside_name(self.page(), "Rzymskie ognie Titan 5 strzałów", 9.99))

    def test_price_for_more_pieces_needs_more_than_that(self):
        self.assertFalse(price_beside_name(self.page((300, 450, 110, 24, "2 SZTUK")), "Rzymskie ognie Titan", 19.99))


class TestMixedLayout(unittest.TestCase):
    """Stokrotka, "Przygotuj się na Sylwestra": nazwa raz nad ceną, raz pod nią, zawsze tuż przy niej."""

    LINES = [(643, 715, 150, 85, "699"), (739, 788, 83, 39, "9,99"), (599, 834, 204, 31, "MELON ŻÓŁTY"), (595, 865, 44, 31, "1 kg"),
             (935, 909, 126, 31, "POMELO"), (935, 935, 48, 32, "1 kg"), (983, 984, 143, 89, "599"), (1085, 1063, 65, 31, "9,99"),
             (1265, 838, 143, 89, "599"), (1365, 914, 69, 35, "7,99"), (1316, 963, 129, 28, "ANANAS"), (1299, 994, 146, 27, "MIODOWY"),
             (1405, 1022, 41, 27, "1 kg"), (327, 1165, 143, 85, "599"), (426, 1237, 72, 35, "6,99"), (323, 1294, 184, 27, "GREJPFRUTY"),
             (344, 1325, 163, 27, "CZERWONE"), (469, 1355, 41, 20, "1 kg"), (584, 1494, 156, 98, "399"), (701, 1567, 68, 31, "5,99"),
             (554, 1614, 102, 27, "KOKOS"), (554, 1645, 48, 20, "1 szt."), (653, 1720, 112, 31, "OGÓRKI"), (650, 1754, 214, 31, "SZKLARNIOWE"),
             (647, 1779, 50, 32, "1 kg"), (673, 1836, 187, 89, "1299"), (801, 1909, 72, 38, "14,99"), (1248, 1464, 133, 85, "199"),
             (1338, 1537, 79, 38, "3,99"), (1272, 1590, 153, 27, "MARCHEW"), (1382, 1616, 45, 28, "1 kg")]

    def test_every_price_goes_to_the_name_it_touches(self):
        page = OcrPage(1500, 2343, [OcrLine(*line, 1.0) for line in self.LINES])
        self.assertEqual({o["name"].split()[0]: o["promo_price"] for o in extract_offers(page, "Stokrotka", 20, search=False)},
                         {"MELON": 6.99, "POMELO": 5.99, "ANANAS": 5.99, "GREJPFRUTY": 5.99, "KOKOS": 3.99, "OGÓRKI": 12.99, "MARCHEW": 1.99})


if __name__ == "__main__":
    unittest.main()


class TestReturnedBottles(unittest.TestCase):
    def test_discount_for_returned_bottles_says_so(self):
        self.assertEqual(detect_offer_conditions("RABAT* przy zakupie i ZWROCIE 2 szt. Piwo Warka", "Żabka"),
                         ["przy zakupie 2 szt. i zwrocie butelek"])
        self.assertEqual(detect_offer_conditions("przy zakupie 3 szt.", "Żabka"), ["przy zakupie 3 szt."])


class TestCorrectedReading(unittest.TestCase):
    def test_wrong_price_of_a_coming_offer_leaves_the_history(self):
        def deal(price, start):
            return ProductDeal(id=f"x{price}{start}", leaflet_id="l", store=StoreName.STOKROTKA, name="Ananas miodowy 1 kg",
                               normalized_name="ananas miodowy 1 kg", promo_price=price, valid_from=start, valid_to=start + timedelta(days=6))
        today, coming = date(2026, 12, 26), date(2026, 12, 29)
        with tempfile.TemporaryDirectory() as folder:
            db = Database(Path(folder) / "t.db")
            db.record_prices([deal(8.99, date(2026, 12, 22)), deal(1.99, coming)], seen=today)
            db.record_prices([deal(7.99, date(2026, 12, 22)), deal(5.99, coming)], seen=today)
            # Oferta, która już trwa, mogła naprawdę mieć obie ceny; tej z 29.12 po 1,99 zł nikt jeszcze nie widział w sklepie
            self.assertEqual(sorted(h["promo_price"] for h in db.product_history("ananas")), [5.99, 7.99, 8.99])
