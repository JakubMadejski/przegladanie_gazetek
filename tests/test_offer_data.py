"""Dane oferty: potwierdzenie ceny drukiem gazetki, najniższa cena z 30 dni, wielkość opakowania i czytelne nazwy."""
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from agent.best_deals import best_deals
from db.database import Database
from extractor.dino_tiles import find_tiles
from extractor.leaflet_parser import (OcrLine, PriceToken, Product, Block, _low_30, _unconfirmed, extract_offers)
from extractor.names import NameFixer, drop_package_text
from extractor.normalizer import size_label
from extractor.ocr import OcrPage
from extractor.parser import DealParser
from extractor.price_facts import PriceFacts
from models import Leaflet, ProductDeal, StoreName
from scrapers import dino
from scrapers.netto import offer_to_raw
from tests.helpers import DealFixtures, setUpModule, tearDownModule  # noqa: F401

LEAFLET = Leaflet(id="dino_1", store=StoreName.DINO, title="t", source_url="", valid_from=date(2026, 12, 21), valid_to=date(2026, 12, 29))


def column(texts, x=100, y=500, h=30, big=None):
    """Kolumna drobnego druku jak w gazetce Dino; big: duża cena nad nią."""
    lines = [OcrLine(x, y + i * 34, 14 * len(t), h, t, 0.5) for i, t in enumerate(texts)]
    if big:
        lines.append(OcrLine(x, y - 180, 170, 130, big, 0.5))
    return lines


def dino_page(*columns):
    return OcrPage(1786, 2500, [l for c in columns for l in c])


def pin(name, price, x=10, y=20, ident=1):
    return {"id": ident, "ean": "1", "product": {"name": name, "price": str(price)}, "xPosition": x, "yPosition": y}


FOLK = ["PRZY ZAKUPIE", "2 SZTUK", "WODKA FOLK", "0,5 L | 38%", "CENA PRZY ZAKUPIE", "1 SZT. - 23,49 (46,98 ZŁ/L)", "CENA ZA SZT. PRZY ZAKUPIE",
        "2 SZT. - 19,89 (39,78 ZŁ/L)", "NAJNIŻSZA CENA Z 30 DNI", "PRZED OBNIŻKĄ: 19,99"]
MOCNE = ["Piwo Mocne Eksportowe", "puszka, 0,5 l", "Cena przy zakupie", "1 szt. - 3,15 zł (6,30 zł/l)", "Najniższa cena z 30 dni",
         "przed obniżką: 2,99 zł"]


class TestDinoAgainstPrint(unittest.TestCase):
    def offers(self, page, *pins):
        return dino.page_offers(list(pins), 2, LEAFLET, page)

    def test_frame_above_name_does_not_hide_the_offer(self):
        [o] = self.offers(dino_page(column(FOLK, big="1989")), pin("Wódka Folk 0,5l 38%", 19.89))
        self.assertEqual((o["promo_price"], o["conditions"], o["regular_price"], o["low_30"], o["unconfirmed"]),
                         (19.89, "przy zakupie 2 szt.", 23.49, 19.99, False))

    def test_plain_price_without_promotion_is_confirmed_by_unit_price(self):
        page = dino_page(column(["Ciasto", "Cytryniak Janczewscy", "375 g", "19,97 zł/kg"], big="749"))
        [o] = self.offers(page, pin("Ciasto cytryniak Janczewscy 375g", 7.49))
        self.assertEqual((o["unconfirmed"], o["conditions"], o["regular_price"]), (False, None, None))

    def test_gratis_badge_gives_count_and_price_when_small_print_is_unreadable(self):
        badge = [OcrLine(120, 270, 90, 40, "3+1", 1.0), OcrLine(120, 312, 90, 30, "GRATIS", 1.0)]
        [o] = self.offers(dino_page(column(MOCNE, big="315") + badge), pin("Piwo mocne eksportowe 0,5l 8% puszka", 2.36))
        self.assertEqual((o["promo_price"], o["conditions"], o["regular_price"], o["unconfirmed"]),
                         (2.36, "3+1 gratis", 3.15, False))

    def test_single_price_in_shop_data_becomes_the_promotion(self):
        badge = [OcrLine(120, 270, 90, 40, "3+1", 1.0), OcrLine(120, 312, 90, 30, "GRATIS", 1.0)]
        [o] = self.offers(dino_page(column(MOCNE, big="315") + badge), pin("Piwo mocne eksportowe 0,5l 8% puszka", 3.15))
        self.assertEqual((o["promo_price"], o["conditions"], o["regular_price"]), (2.36, "3+1 gratis", 3.15))

    def test_two_printed_readings_win_with_shop_data(self):
        page = dino_page(column(["NAPOJ SPIRYTUSOWY", "BALLANTINE'S SUNSHINE", "0,7 L | 30%", "82,84 ZŁ/L", "CENA PRZED", "OBNIŻKĄ: 61,99"],
                                big="5799"))
        [o] = self.offers(page, pin("Napój spirytusowy Ballantines Sunshine 0,7l 30%", 49.95))
        self.assertEqual((o["promo_price"], o["regular_price"], o["unconfirmed"]), (57.99, 61.99, False))
        page = dino_page(column(["NAPOJ SPIRYTUSOWY", "BALLANTINE'S SUNSHINE", "0,7 L | 30%", "CENA PRZED", "OBNIŻKĄ: 61,99"], big="5799"))
        [o] = self.offers(page, pin("Napój spirytusowy Ballantines Sunshine 0,7l 30%", 49.95))
        self.assertTrue(o["unconfirmed"])                       # sama duża cena przeciw danym sklepu to za mało

    def test_offer_not_printed_at_all_is_unconfirmed(self):
        page = dino_page(column(["Ciasto", "Cytryniak Janczewscy", "375 g", "19,97 zł/kg"], big="749"))
        offers = self.offers(page, pin("Ciasto cytryniak Janczewscy 375g", 7.49), pin("Jogurt naturalny grecki 400g", 2.69, 70, 60, 2))
        self.assertEqual([o["unconfirmed"] for o in offers], [False, True])

    def test_bare_name_never_takes_the_neighbours_price(self):
        page = dino_page(column(["Nóż stalowy", "Ambition Premium", "różne rodzaje, 1 szt."], big="6999"))
        self.assertTrue(find_tiles(page)[0].bare)
        [o] = self.offers(page, pin("Nóż stalowy Ambition Premium", 6.99))
        self.assertEqual((o["promo_price"], o["unconfirmed"]), (6.99, True))

    def test_recheck_of_kept_offers_is_repeatable(self):
        old = ProductDeal(id="dino_1_7", leaflet_id="dino_1", store=StoreName.DINO, name="Wódka Folk 0,5l 38%", promo_price=19.89,
                          raw_text="Wódka Folk 0,5l 38% 19.89 zł (EAN 590)", page_number=6, valid_from=LEAFLET.valid_from,
                          valid_to=date(2099, 1, 1), source_box="0.05,0.1,0.1,0.1")
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "page-006-abc.webp").touch()
            with mock.patch.object(dino, "leaflet_dir", lambda l: Path(tmp)), \
                    mock.patch.object(dino, "ocr_image", lambda p: dino_page(column(FOLK, big="1989"))):
                scraper = dino.DinoScraper()
                [once] = scraper.recheck(LEAFLET, [old])
                [twice] = scraper.recheck(LEAFLET, [once])
                missing = scraper.recheck(LEAFLET, [old.model_copy(update={"page_number": 9})])
        self.assertEqual((once.id, once.conditions, once.regular_price), ("dino_1_7", "przy zakupie 2 szt.", 23.49))
        self.assertEqual(once, twice)
        self.assertEqual(missing[0].conditions, None)       # strony nie ma na dysku: oferta zostaje, jaka była


def product(name="Czosnek", size=None, **facts):
    return Product(Block([OcrLine(100, 300, 200, 30, name, 1.0)]), name, size, PriceFacts(**facts))


def token(value, text="799", **kw):
    return PriceToken(OcrLine(100, 100, 150, 100, text, 0.3), value, **kw)


class TestOcrStores(unittest.TestCase):
    def test_disagreeing_readings_without_evidence_are_unconfirmed(self):
        self.assertTrue(_unconfirmed(product(), token(7.99, alts=[1.99])))
        self.assertFalse(_unconfirmed(product(), token(7.99)))
        self.assertFalse(_unconfirmed(product(), token(59.99, alts=[5.99])))          # zgubiona cyfra, nie inna cena

    def test_evidence_beats_disagreement(self):
        p = product(regular=11.99, percent=33)
        self.assertFalse(_unconfirmed(p, token(7.99, alts=[1.99])))

    def test_lowest_price_in_the_unit_of_the_offer(self):
        page = OcrPage(1000, 1000, [])
        per_kg = product("Szynka cygańska", by_weight=True, lowest_unit=34.99)
        self.assertEqual(_low_30(per_kg, token(2.49), None, page, "Biedronka"), 3.5)       # cena za 100 g, opis za kg
        self.assertEqual(_low_30(per_kg, token(24.99), None, page, "Biedronka"), 34.99)

    def test_lowest_price_from_the_tag_is_not_the_regular_one(self):
        tags = [OcrLine(100, 60, 200, 20, "-38% OD 12,99 ZŁ - CENY REGULARNEJ", 1), OcrLine(100, 220, 200, 20, "-27% OD 10,99 ZŁ - NAJNIŻSZEJ", 1)]
        self.assertEqual(_low_30(product(), token(7.99, tags=tags), 12.99, OcrPage(1000, 1000, []), "POLOmarket"), 10.99)

    def test_lowest_price_above_regular_is_a_misread(self):
        self.assertIsNone(_low_30(product(lowest=5.65), token(3.59), 4.99, OcrPage(1000, 1000, []), "Lidl"))

    def test_package_weight_is_not_a_regular_price(self):
        page = OcrPage(1000, 1400, [OcrLine(100, 300, 200, 24, "DELMA", 1), OcrLine(100, 330, 200, 24, "Margaryna", 1),
                                    OcrLine(100, 360, 80, 24, "500 g", 1), OcrLine(100, 390, 180, 24, "1 kg = 9,58", 1),
                                    OcrLine(100, 440, 200, 110, "4,79", 1), OcrLine(310, 460, 60, 40, "500", 1)])
        [o] = extract_offers(page, "Lidl")
        self.assertEqual((o["promo_price"], o["regular_price"]), (4.79, None))


class TestSizeLabel(unittest.TestCase):
    CASES = [
        (("Heineken 6 x 500 ml",), "6 x 500 ml"),
        (("Kasza jęczmienna", "Kasza jęczmienna 4 szt. x 100 g / 1 opak. 4,98 zł/kg"), "4 x 100 g"),
        (("CHLEB GRAHAM", "2,99 CHLEB GRAHAM 300 g; Oskroba; 8,30 zł/kg"), "300 g"),
        (("Ser żółty Hochland", "Ser żółty Hochland 135 g; 35,56 zł/kg"), "135 g"),
        (("Żelki Haribo różne rodzaje, 150 - 175 g",), "150-175 g"),
        (("Wroszczyzna", "Wroszczyzna 1 opak. - 650 g 100 g - 1,15 zł"), "650 g"),
        (("Karkówka", "Karkówka 100 g - 2,50 zł przy zakupie 3 szt. limit 5 kg"), None),       # cena jednostkowa i limit to nie wielkość
        (("HOT DOG + NAPÓJ 0,5 L",), None),
        (("Marchew",), None),
    ]

    def test_printed_sizes(self):
        for args, want in self.CASES:
            with self.subTest(args[0]):
                self.assertEqual(size_label(*args), want)

    def deal(self, name, price, raw="", **extra):
        return DealParser.parse_raw_deal({"name": name, "promo_price": price, "raw_text": raw or name, **extra}, "t", StoreName.ZABKA)

    def test_counted_goods(self):
        eggs = self.deal("Jaja ekologiczne", 10.5, "Jaja ekologiczne 1 opak. - 6 szt.; 1,75 zł/szt.")
        paper = self.deal("PAPIER TOALETOWY QUEEN, 9 ROLEK", 10.5)
        pasta = self.deal("Makaron 5 jaj krajanka 400 g", 4.49)
        self.assertEqual((eggs.size_label, eggs.pack_count, paper.size_label, pasta.size_label), ("6 szt.", 6, "9 rolek", "400 g"))

    def test_label_agrees_with_unit_price(self):
        d = self.deal("Żel do WC Bref", 12.47, "Żel do WC Bref 2 x 50 g; Pine, Ocean", unit_info="0.75 l")
        self.assertEqual((d.unit, d.size_label), ("l", "750 ml"))        # "2 x 50 g" stoi przy sąsiedniej kostce
        self.assertIsNone(self.deal("Schab bez kości na wagę", 19.99).size_label)


def netto(price, desc, pre=None, minimum=None, heading="Makaron Primo Gusto", size=500):
    return offer_to_raw({"id": "x", "heading": heading, "description": desc, "pricing": {"price": price, "pre_price": pre},
                         "quantity": {"unit": {"symbol": "g"}, "size": {"from": size}, "pieces": {"min": minimum}}},
                        Leaflet(id="netto_1", store=StoreName.NETTO, title="t", source_url=""))


class TestNetto(unittest.TestCase):
    def pick(self, raw):
        return raw["promo_price"], raw["regular_price"], raw["conditions"]

    def test_free_pieces(self):
        self.assertEqual(self.pick(netto(5.99, "2+1 GRATIS\n500 g\nCena regularna:\n5,99 za 1 szt.")), (3.99, 5.99, "2+1 gratis"))

    def test_bundle_price(self):
        self.assertEqual(self.pick(netto(6, "KUP 2 ZA 6 zł\nMIKSUJ DOWOLNIE\nCena regularna:\n3,99 za 1 szt.")), (3.0, 3.99, "przy zakupie 2 szt."))

    def test_price_already_per_piece_stays(self):
        raw = netto(2.99, "Przy zakupie 6 szt. 2,99/1 szt.\nNajniższa cena z 30 dni przed wprowadzeniem obniżki: 2,79\n"
                          "Cena regularna przy zakupie 1 szt.: 4,69; 4,99", minimum=6)
        self.assertEqual((*self.pick(raw), raw["low_30"]), (2.99, 4.69, "przy zakupie 6 szt.", 2.79))

    def test_price_of_two_is_not_regular(self):
        self.assertIsNone(netto(6.99, "2 l", pre=13.98, minimum=2)["regular_price"])
        self.assertEqual(netto(5.99, "50% TANIEJ!", pre=11.99)["regular_price"], 11.99)

    def test_multipack_size_from_description(self):
        self.assertEqual(netto(3.25, "4 × 100 g\n8,13/1 kg", heading="Kasza gryczana", size=100)["name"], "Kasza gryczana 4 x 100 g")


class TestNames(unittest.TestCase):
    def setUp(self):
        self.fixer = NameFixer(["Ser wędzony 1 kg", "boczek wędzony", "Kawa Lavazza\nmielona", "płyn do naczyń", "płyn Ludwik"],
                               ["Zupa pomidorowa", "zupą", "Kaszą gryczaną"])

    def test_shown_names(self):
        for read, want in [("ZŁ/SZT. KAWA MIELONA LAVAZZA 250 g", "Kawa mielona Lavazza 250 g"),
                           ("Lenor PŁYN DO NACZYŃ LUDWIK", "Płyn do naczyń Ludwik"),
                           ("Masło ekstra 83% raciate 200 g", "Masło ekstra 83% łaciate 200 g"),
                           ("Boczek mocno wedzony", "Boczek mocno wędzony"),
                           ("GAŁĄZKI DEKORACY JNE różne rodzaje", "Gałązki dekoracyjne różne rodzaje"),
                           ("CUKIER PUDER, 500 G", "Cukier puder, 500 g"),
                           ("ŚMIETANA 18% OSM PIĄTNICA", "Śmietana 18% OSM Piątnica")]:
            with self.subTest(read):
                self.assertEqual(self.fixer.fix(read), want)

    def test_good_names_stay(self):
        for name in ("MLEKOVITA Masło polskie", "Zupa pomidorowa", "Kasza gryczana", "Hot dog", "Chipsy Lay's solone 130 g"):
            with self.subTest(name):
                self.assertEqual(self.fixer.fix(name), name)

    def test_package_text_only_when_the_rest_names_a_product(self):
        self.assertEqual(drop_package_text("Kawa LAVAZZA QUALITA ORO"), "Kawa LAVAZZA QUALITA ORO")
        self.assertEqual(drop_package_text("ĆWIARTKA Z KURCZAKA 1 kg"), "ĆWIARTKA Z KURCZAKA 1 kg")


class TestStorage(DealFixtures, unittest.TestCase):
    def test_fields_survive_the_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "t.db")
            deal = ProductDeal(id="1", leaflet_id="l", store=StoreName.DINO, name="Wódka", promo_price=19.89, unconfirmed=True, low_30=19.99,
                               size_label="0,5 l")
            db.replace_store_data(StoreName.DINO, [Leaflet(id="l", store=StoreName.DINO, title="t", source_url="")], [deal])
            got = Database(Path(tmp) / "t.db").get_deal("1")
        self.assertEqual((got.unconfirmed, got.low_30, got.size_label), (True, 19.99, "0,5 l"))

    def test_best_deals_skip_unconfirmed(self):
        deal = self.deal(StoreName.POLOMARKET, "Kawa mielona Jacobs 250 g", 16.99, regular=25.99,
                         raw_text="Kawa mielona Jacobs 250 g cena regularna: 25,99 zł/szt., 34% taniej")
        shown = best_deals(self.agent_with([deal]), date(2026, 12, 21))
        hidden = best_deals(self.agent_with([deal.model_copy(update={"unconfirmed": True})]), date(2026, 12, 21))
        self.assertEqual((len(shown), len(hidden)), (1, 0))


if __name__ == "__main__":
    unittest.main()
