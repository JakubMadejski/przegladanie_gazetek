"""Dokładność czytania gazetek: data, cena, warunki i cena regularna kafelka — na małych sztucznych stronach.

Każdy test odtwarza układ z prawdziwej gazetki, w którym parser się mylił.
"""
import unittest
from datetime import date

from extractor.leaflet_dates import find_date_banners, parse_dates
from extractor.leaflet_parser import detect_offer_conditions, extract_offers, parse_size
from extractor.ocr import OcrLine, OcrPage
from extractor.price_facts import parse_facts

REF = date(2026, 12, 21)
# Kilka linii drobnego druku, żeby mediana wysokości była jak na prawdziwej stronie
FILLER = [(20 + 5 * i, 1380, 30, 18, w) for i, w in enumerate(("abcd", "efgh", "ijkl", "mnop", "qrst"))]


def page(*lines) -> OcrPage:
    return OcrPage(1000, 1400, [OcrLine(x, y, w, h, t, 1.0) for x, y, w, h, t in (*lines, *FILLER)])


def offers(store, *lines, page_number=2, **kw):
    return {o["name"]: o for o in extract_offers(page(*lines), store, page_number, **kw)}


class TestDates(unittest.TestCase):
    def test_formats(self):
        def d(day, month=12, year=2026):
            return date(year, month, day)
        for text, expected in {
            "OFERTA OD 22.12 DO 23.12": (d(22), d(23)),
            "Od poniedziałku do środy • 21-23.12": (d(21), d(23)),
            "Tylko w poniedziałek • 28.12": (d(28), d(28)),
            "tylko w środę 23.12": (d(23), d(23)),
            "pon. 21.12 – śr. 23.12": (d(21), d(23)),
            "29.12-4.01": (d(29), d(4, 1, 2027)),
            "od poniedziałku 21.12": (d(21), None),
        }.items():
            self.assertEqual(parse_dates(text, REF), expected, text)

    def test_dates_that_are_not_offer_validity(self):
        for text in ("Loteria trwa w dniach: 1.12-30.12.2026 r.", "Zakupy przeprowadzone w dniu 14.12.2026 r.",
                     "100 g - 2.12 zł", "Najniższa cena z 30 dni", "24-27.12 nieczynne"):
            self.assertIsNone(parse_dates(text, REF), text)
        opening = page((100, 100, 300, 40, "w środę 23.12.2026"), (100, 150, 300, 20, "Ponad 3000 sklepów otwartych"))
        self.assertEqual(find_date_banners(opening, REF), [])

    def test_section_banner_dates_only_offers_below_it(self):
        # Aldi, ostatnia strona: trzy działy z różnymi terminami
        got = offers("Aldi",
                     (600, 20, 380, 40, "od poniedziałku 21.12"),
                     (50, 200, 200, 24, "Kawa mielona"), (50, 230, 200, 18, "opak. 500 g"), (300, 200, 100, 60, "19,99"),
                     (600, 450, 380, 40, "tylko we wtorek 22.12"),
                     (50, 600, 200, 24, "Twaróg sernikowy"), (50, 630, 200, 18, "opak. 1 kg"), (300, 600, 100, 60, "9,99"),
                     (600, 850, 380, 40, "tylko w środę 23.12"),
                     (50, 1000, 200, 24, "Masło klarowane"), (50, 1030, 200, 18, "opak. 500 g"), (300, 1000, 100, 60, "13,99"),
                     ref=REF)
        self.assertEqual({n: (o.get("valid_from"), o.get("valid_to")) for n, o in got.items()}, {
            "Kawa mielona opak. 500 g": (REF, None),
            "Twaróg sernikowy opak. 1 kg": (date(2026, 12, 22),) * 2,
            "Masło klarowane opak. 500 g": (date(2026, 12, 23),) * 2})

    def test_two_line_sticker_belongs_to_the_tile_below(self):
        # Lidl, okładka: naklejka następnego kafelka stoi tuż pod ceną poprzedniego
        got = offers("Lidl",
                     (100, 100, 200, 22, "Pomarańcze luzem"), (100, 126, 60, 18, "1 kg"),
                     (100, 180, 160, 26, "Od wt., 22.12"), (100, 208, 160, 26, "do śr., 23.12"), (100, 260, 160, 90, "1,99"),
                     (100, 365, 160, 26, "Od pon., 21.12"), (100, 393, 160, 26, "do śr., 23.12"), (100, 450, 160, 90, "2,99"),
                     (300, 440, 200, 22, "Masło ekstra"), (300, 466, 60, 18, "200 g"),
                     ref=REF)
        self.assertEqual(got["Pomarańcze luzem 1 kg"]["valid_from"], date(2026, 12, 22))
        self.assertEqual(got["Masło ekstra 200 g"]["valid_from"], REF)


class TestPrices(unittest.TestCase):
    def test_misread_digit_is_repaired_from_the_description(self):
        # POLOmarket: ozdobne "1" czytane jako "7"
        got = offers("POLOmarket",
                     (100, 100, 100, 60, "7,99"), (110, 70, 90, 20, "20% TANIEJ"),
                     (100, 170, 220, 22, "Kefir naturalny"), (100, 196, 60, 18, "400 g"),
                     (100, 218, 260, 16, "cena sprzed pierwszego zastosowania"), (100, 236, 240, 16, "obniżki: 2,49 zł/szt., 20% taniej"))
        o = got["Kefir naturalny 400 g"]
        self.assertEqual((o["promo_price"], o["regular_price"]), (1.99, 2.49))

    def test_fine_print_unit_price_alone_does_not_reject_a_price(self):
        # OCR czyta w drobnym druku 7 jako 1 ("100 g - 1,12 zł" zamiast 1,72) — cena zostaje
        got = offers("POLOmarket", (100, 100, 100, 60, "6,89"), (100, 170, 220, 22, "Orzeszki ziemne"),
                     (100, 196, 60, 18, "400 g"), (100, 218, 200, 16, "100 g - 1,12 zł"))
        self.assertEqual(got["Orzeszki ziemne 400 g"]["promo_price"], 6.89)

    def test_neighbours_price_is_rejected_by_unit_price(self):
        got = offers("Lidl", (100, 100, 220, 22, "Coca-Cola Zero"), (100, 126, 160, 18, "4 x 2 L"), (100, 148, 90, 18, "1 L = 3,00"),
                     (330, 100, 160, 90, "1,99"), (100, 300, 180, 90, "23,96"))
        self.assertEqual([o["promo_price"] for o in got.values()], [23.96])

    def test_size_on_a_badge_is_not_a_price(self):
        # Zielone kółko "1 opak. / 500 g" przy winogronach
        got = offers("POLOmarket", (100, 100, 100, 24, "1 opak."), (100, 130, 120, 60, "500 g"), (300, 300, 200, 22, "Winogrona jasne"),
                     (300, 326, 60, 18, "500 g"), (300, 220, 110, 60, "9,99"))
        self.assertEqual({n: o["promo_price"] for n, o in got.items()}, {"Winogrona jasne 500 g": 9.99})

    def test_name_above_photo_above_price(self):
        # Stokrotka: 19,99 stoi tuż nad następną nazwą, ale należy do kafelka wyżej; ten niżej ma tylko "1+1 GRATIS"
        got = offers("Stokrotka",
                     (100, 100, 220, 22, "POMIDORY MALINOWE"), (100, 126, 60, 18, "1 kg"), (100, 330, 150, 80, "19,99"),
                     (100, 450, 260, 22, "RĘCZNIK PAPIEROWY FOXY"), (100, 476, 160, 18, "2 rolki; 2-warstwowy"),
                     (100, 700, 120, 80, "1+1"), (100, 785, 120, 24, "GRATIS"),
                     (600, 100, 220, 22, "PIECZARKI KRAJOWE"), (600, 126, 60, 18, "1 kg"), (600, 330, 150, 80, "8,99"))
        self.assertEqual({n: o["promo_price"] for n, o in got.items()},
                         {"POMIDORY MALINOWE 1 kg": 19.99, "PIECZARKI KRAJOWE 1 kg": 8.99})

    def test_neighbouring_columns_are_not_one_product(self):
        got = offers("Stokrotka",
                     (100, 100, 200, 22, "SER TOPIONY HOCHLAND"), (100, 126, 170, 18, "130 g; plastry"), (100, 330, 130, 80, "3,99"),
                     (312, 100, 200, 22, "ŚMIETANKA ŁACIATA"), (312, 126, 170, 18, "200 g; Mlekpol"), (312, 330, 130, 80, "2,99"))
        self.assertEqual({n.split()[0]: o["promo_price"] for n, o in got.items()}, {"SER": 3.99, "ŚMIETANKA": 2.99})

    def test_price_of_a_pack_sold_only_whole(self):
        got = offers("Aldi", (300, 60, 110, 24, "17,97 ZŁ"), (300, 86, 110, 24, "ZA 3-PAK"), (300, 120, 110, 60, "5,99"),
                     (50, 120, 200, 24, "Skarpety damskie"), (50, 150, 160, 18, "opak. 3 szt."))
        self.assertEqual([o["promo_price"] for o in got.values()], [17.97])

    def test_tea_bags_multiply_the_size(self):
        self.assertEqual(parse_size("Herbata 20 t. x 1,5 g"), ("kg", 0.03))
        self.assertEqual(parse_facts(["10 t. x 3 g; 9,97 zł/100 g"]).check(2.99), 2)

    def test_small_print_mismatch_does_not_drop_the_price(self):
        # W gazetce wydrukowano 4,49 zł i 9,98 zł/l za puszkę 500 ml — to pomyłka w druku, nie cena sąsiada
        facts = parse_facts(["500 ml; puszka; 9,98 zł/l"], size_hint=("l", 0.5))
        self.assertEqual((facts.check(4.49), facts.check(7.99)), (0, -1))

    def test_drained_weight(self):
        facts = parse_facts(["słoik 190 g (1 kg = 199,92)", "masa netto", "po odsączeniu: 125 g"], size_hint=("kg", 0.19))
        self.assertEqual(facts.check(24.99), 2)


class TestConditions(unittest.TestCase):
    def test_price_after_buy_label_is_not_a_quantity(self):
        self.assertEqual(detect_offer_conditions("PRZY ZAKUPIE 6,99 zł; 53,77 zł/kg 2 SZT.", "Żabka"), [])
        self.assertEqual(detect_offer_conditions("PRZY ZAKUPIE 2 SZT.", "Żabka"), ["przy zakupie 2 szt."])

    def test_two_line_buy_badge(self):
        got = offers("Żabka", (100, 100, 110, 70, "6,99"), (90, 190, 140, 20, "PRZY ZAKUPIE"), (120, 212, 60, 20, "2 SZT."),
                     (300, 100, 160, 24, "Chipsy Lay's"), (300, 130, 180, 18, "130 g; 53,77 zł/kg"),
                     (300, 170, 200, 18, "cena poza zestawem:"), (300, 190, 200, 18, "9,99 zł; 76,85 zł/kg"))
        o = next(iter(got.values()))
        self.assertEqual((o["promo_price"], o["regular_price"], o["conditions"]), (6.99, 9.99, "przy zakupie 2 szt."))

    def test_word_containing_app_hint(self):
        self.assertEqual(detect_offer_conditions("WELUROWA CZAPKA MIKOŁAJA", "Stokrotka"), [])
        self.assertEqual(detect_offer_conditions("Z KARTĄ LUB APKĄ", "Biedronka"), ["z kartą lub aplikacją Moja Biedronka"])

    def test_badge_belongs_to_the_price_below_it(self):
        # Biedronka: "TYLKO Z APLIKACJĄ" stoi pod ceną 2,49, ale nad "72% TANIEJ" i ceną 1,79
        got = extract_offers(page(
            (100, 100, 120, 80, "2,49"), (300, 90, 220, 22, "Karp świeży płat"), (300, 116, 120, 18, "24,90 zł/kg"),
            (300, 138, 60, 18, "100 g"),
            (100, 230, 130, 22, "TYLKO Z"), (100, 254, 130, 22, "APLIKACJĄ"), (100, 290, 130, 40, "72% TANIEJ"),
            (100, 345, 120, 80, "1,79"), (300, 335, 220, 22, "Karp świeży filet"), (300, 361, 120, 18, "17,90 zł/kg"),
            (300, 383, 60, 18, "100 g")), "Biedronka", 2)
        self.assertEqual({o["promo_price"]: o["conditions"] for o in got},
                         {2.49: None, 1.79: "z kartą lub aplikacją Moja Biedronka"})

    def test_free_items_over_regular_price(self):
        # Lidl: wielkie "2 + 1 gratis", a pod nim tylko "Cena poza promocją 10,15"
        o = next(iter(offers("Lidl", (50, 60, 480, 100, "2 + 1 gratis"), (50, 200, 260, 28, "Cena poza promocją"),
                             (50, 235, 240, 130, "10,15"), (50, 380, 200, 24, "Pepsi, Mirinda"), (50, 408, 40, 18, "2 L"),
                             (50, 430, 300, 18, "Cena poza promocją: 10,15/but., 1 L = 5,08")).values()))
        self.assertEqual((o["promo_price"], o["regular_price"], o["conditions"]), (6.77, 10.15, "2+1 gratis"))

    def test_free_items_with_printed_result(self):
        o, = offers("Lidl", (50, 60, 480, 100, "1 + 1 gratis"), (50, 200, 200, 28, "Cena poza promocją"), (50, 235, 180, 100, "9,79"),
                    (300, 200, 200, 28, "To wychodzi"), (300, 235, 180, 100, "4,89"),
                    (50, 360, 220, 24, "Twaróg sernikowy"), (50, 388, 60, 18, "1 kg"),
                    (50, 410, 300, 18, "Cena poza promocją: 9,79/opak."), (50, 432, 300, 18, "przy zakupie 2 opak.: 4,89/opak.")).values()
        self.assertEqual((o["promo_price"], o["regular_price"], o["conditions"]), (4.89, 9.79, "1+1 gratis"))

    def test_aldi_free_items_and_second_item(self):
        o, = offers("Aldi", (300, 40, 110, 50, "3+3"), (300, 94, 110, 26, "GRATIS"), (300, 125, 110, 60, "5,99"),
                    (300, 200, 130, 20, "cena regularna"), (50, 120, 200, 24, "Jajko Niespodzianka"), (50, 150, 220, 18, "opak. 20 g (1 kg = 299,50)")
                    ).values()
        self.assertEqual((o["promo_price"], o["regular_price"], o["conditions"]), (3.0, 5.99, "3+3 gratis"))


class TestRegularPrice(unittest.TestCase):
    def test_label_and_value_in_two_lines(self):
        for lines in (["Cena przed", "obniżką: 34,99"], ["Cena przed obniżką/", "cena poza promocją:", "34,99/opak., 1 kg = 69,98"]):
            self.assertEqual(parse_facts(["Kawa 500 g", *lines], size_hint=("kg", 0.5)).regular, 34.99, lines)

    def test_struck_price_misread_under_the_line(self):
        # "6,99" przekreślone kreską OCR czyta jako "6,29"; "-28%" mówi, że to 6,99
        o, = offers("Aldi", (300, 60, 100, 40, "-28%"), (300, 120, 110, 60, "4,99"), (350, 185, 60, 22, "6,29*"),
                    (50, 120, 200, 24, "Pomarańcze deserowe"), (50, 150, 100, 18, "cena za kg")).values()
        self.assertEqual((o["promo_price"], o["regular_price"], o["unit_info"]), (4.99, 6.99, "1 kg"))

    def test_price_per_litre_is_not_a_regular_price(self):
        o, = offers("Biedronka", (100, 100, 130, 80, "12,99"), (260, 100, 240, 22, "Żel pod prysznic, 500 ml"),
                    (240, 150, 100, 20, "25,98 zł/l")).values()
        self.assertIsNone(o["regular_price"])

    def test_percent_badge_with_regular_price(self):
        # POLOmarket: "-22% OD 21,99 ZŁ - / CENY REGULARNEJ" na metce, bez ceny regularnej w opisie
        got = offers("POLOmarket", (100, 50, 180, 18, "-22% OD 21,99 ZŁ -"), (110, 70, 160, 18, "CENY REGULARNEJ"),
                     (100, 100, 130, 60, "16,99"), (100, 180, 200, 22, "Pianka do włosów"), (100, 206, 60, 18, "200 ml"))
        self.assertEqual([(n, o["regular_price"]) for n, o in got.items()], [("Pianka do włosów 200 ml", 21.99)])


if __name__ == "__main__":
    unittest.main()
