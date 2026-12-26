import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from db.database import Database
from models import ProductDeal, StoreName
from extractor.normalizer import (
    strip_accents,
    parse_price,
    extract_unit_and_quantity,
    detect_category,
    detect_conditions
)
from agent.deal_hunter import DealHunterAgent, parse_amount
from scrapers.manager import ScraperManager
from tests.snapshot_scraper import snapshot_scrapers
from tests.helpers import DealFixtures, setUpModule, tearDownModule  # noqa: F401  ("dziś" = 21.12.2026)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "snapshots"


class TestNormalizer(unittest.TestCase):
    def test_strip_accents(self):
        self.assertEqual(strip_accents("Masło Ekstra Łagodne Żółte"), "maslo ekstra lagodne zolte")
        self.assertEqual(strip_accents("Świeży Kurczak"), "swiezy kurczak")

    def test_parse_price(self):
        self.assertEqual(parse_price("4,99 zł"), 4.99)
        self.assertEqual(parse_price("19.99"), 19.99)
        self.assertEqual(parse_price("  7,50 PLN  "), 7.50)
        self.assertIsNone(parse_price("invalid"))

    def test_extract_unit_and_quantity(self):
        self.assertEqual(extract_unit_and_quantity("Kawa ziarnista 1kg"), ("kg", 1.0))
        self.assertEqual(extract_unit_and_quantity("Masło 200g"), ("kg", 0.2))
        self.assertEqual(extract_unit_and_quantity("Mleko 1.5l"), ("l", 1.5))
        self.assertEqual(extract_unit_and_quantity("Jaja 10 sztuk"), ("szt.", 10.0))

    def test_detect_category(self):
        self.assertEqual(detect_category("Masło Ekstra 82%"), "Nabiał")
        self.assertEqual(detect_category("Filet z piersi kurczaka"), "Mięso")
        self.assertEqual(detect_category("Banany luzem"), "Owoce i warzywa")
        self.assertEqual(detect_category("Kawa ziarnista Lavazza"), "Kawa i herbata")

    def test_detect_conditions(self):
        text = "Cena 4.99 zł z aplikacją Moja Biedronka przy zakupie 2 sztuk"
        cond = detect_conditions(text)
        self.assertIn("Moja Biedronka", cond)
        self.assertIn("przy zakupie min. 2 sztuk", cond)


class TestDatabaseAndAgent(unittest.TestCase):
    def setUp(self):
        self.db_path = Path(tempfile.gettempdir()) / f"test_gazetki_run_{os.getpid()}.db"
        if self.db_path.exists():
            self.db_path.unlink()
        self.db = Database(db_path=self.db_path)
        ScraperManager(db=self.db, scrapers=snapshot_scrapers(FIXTURES)).sync_all()
        self.agent = DealHunterAgent(db=self.db)

    def tearDown(self):
        if self.db_path.exists():
            self.db_path.unlink()

    def test_database_stats(self):
        stats = self.db.get_stats()
        self.assertGreaterEqual(stats["leaflets_count"], 7)
        self.assertGreaterEqual(stats["deals_count"], 150)
        self.assertIn("Biedronka", stats["store_counts"])
        self.assertIn("Lidl", stats["store_counts"])
        self.assertIn("Auchan", stats["store_counts"])
        self.assertIn("Żabka", stats["store_counts"])
        self.assertIn("Dino", stats["store_counts"])
        self.assertIn("Kaufland", stats["store_counts"])
        self.assertIn("Carrefour", stats["store_counts"])

    def test_vodka_and_alcohol_search(self):
        # Test wyszukiwania wódki z polskimi znakami i bez
        deals_wodka = self.db.search_deals("wódka")
        self.assertGreaterEqual(len(deals_wodka), 3)
        self.assertTrue(any("zubrowka" in d.name.lower() or "bocian" in d.name.lower() or "soplica" in d.name.lower() for d in deals_wodka))

        deals_bocian = self.db.search_deals("bocian")
        self.assertGreaterEqual(len(deals_bocian), 1)

    def test_suggestions_endpoint(self):
        suggs = self.db.get_suggestions("energetyk")
        self.assertGreaterEqual(len(suggs), 1)
        self.assertTrue(any("energet" in s["name"].lower() for s in suggs))

    def test_typo_tolerance_fuzzy_search(self):
        # Test literówek: 'enrgetyki' -> energetyki
        deals_typo1 = self.db.search_deals("enrgetyki")
        self.assertGreaterEqual(len(deals_typo1), 3)

        # Test literówki: 'msalo' -> masło
        deals_typo2 = self.db.search_deals("msalo")
        self.assertGreaterEqual(len(deals_typo2), 3)

        # Test koszyka z literówkami
        items = self.agent.parse_customer_query_to_items("2x msalo, enrgetyki, kruczak")
        comparison = self.agent.compare_basket(items)
        self.assertEqual(comparison.store_summaries[0].items_found, 3)

    def test_search_deals(self):
        deals_pl = self.db.search_deals("masło")
        self.assertGreaterEqual(len(deals_pl), 3)

        deals_no_pl = self.db.search_deals("maslo")
        self.assertEqual(len(deals_pl), len(deals_no_pl))

    def test_parse_customer_query(self):
        items = self.agent.parse_customer_query_to_items("Chcę kupić: 2x masło, 1kg kurczaka oraz kawę ziarnistą")
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0].query, "masło")
        self.assertEqual(items[0].quantity, 2.0)

    def test_compare_basket(self):
        items = self.agent.parse_customer_query_to_items("masło, mleko, banany")
        comparison = self.agent.compare_basket(items)
        self.assertGreater(comparison.promo_total, 0)
        self.assertGreaterEqual(len(comparison.store_summaries), 5)
        self.assertIn("Plan zakupów", comparison.recommendation)
        # Każda pozycja jest albo w planie jakiegoś sklepu, albo na liście "kup gdziekolwiek"
        planned = sorted(i for t in comparison.trips for i in t.item_indexes)
        self.assertEqual(len(planned) + len(comparison.not_on_promo), len(items))
        for t in comparison.trips:
            for i in t.item_indexes:
                self.assertEqual(comparison.plan[i].choice.store, t.store)

    def test_plan_picks_cheapest_unless_extra_trip_is_not_worth_it(self):
        from agent.deal_hunter import EXTRA_TRIP_MIN_SAVING
        items = self.agent.parse_customer_query_to_items("masło, mleko, banany, kawa, kurczak")
        comparison = self.agent.compare_basket(items)
        visited = {t.store for t in comparison.trips}
        for p in comparison.plan:
            if not p.choice:
                continue
            cheaper = [a for a in p.alternatives if a.calculated_price < p.choice.calculated_price - 0.005]
            # Droższy wybór tylko dlatego, że tańszy sklep został pominięty jako niewart wizyty
            for a in cheaper:
                self.assertNotIn(a.store, visited)
        for sk in comparison.skipped_stores:
            self.assertLess(sk.extra_cost, EXTRA_TRIP_MIN_SAVING)
            self.assertNotIn(sk.store, visited)

    def test_basket_without_app_prices(self):
        from agent.deal_hunter import needs_app
        items = self.agent.parse_customer_query_to_items("masło, mleko, kawa, banany")
        comparison = self.agent.compare_basket(items, exclude_app=True)
        for p in comparison.plan:
            if p.choice:
                self.assertFalse(needs_app(p.choice.matched_deal), p.choice.matched_deal.conditions)

    def test_basket_compares_comparable_products(self):
        # 'kawa' nie może oznaczać kawy ziarnistej 1 kg w jednym sklepie i kawy z ekspresu w drugim
        items = self.agent.parse_customer_query_to_items("kawa")
        comparison = self.agent.compare_basket(items)
        names = {s.matched_deals[0].matched_deal.name for s in comparison.store_summaries if s.items_found}
        self.assertTrue(names)
        self.assertTrue(all("ziarnista" in n.lower() for n in names), names)

    def test_search_matches_whole_words(self):
        # 'ser' nie może trafiać w 'banany deserowe', a 'kawa' w 'ser w kawałku'
        self.assertTrue(all(d.name.lower().startswith("ser") for d in self.db.search_deals("ser", limit=100)))
        self.assertTrue(all("kawa" in d.name.lower() for d in self.db.search_deals("kawa", limit=100)))
        # 'kurczak' nie może zwracać schabu (wspólna marka sklepowa w synonimach)
        self.assertTrue(all("kurczak" in d.name.lower() for d in self.db.search_deals("kruczak", limit=100)))

    def test_amount_note_when_packs_differ(self):
        items = self.agent.parse_customer_query_to_items("300 g masła")
        for s in self.agent.compare_basket(items).store_summaries:
            m = s.matched_deals[0]
            if m.found and m.packs and m.amount_note:
                self.assertRegex(m.amount_note, r"zamiast 300 g$")

    def test_basket_weight_quantity_uses_whole_packs(self):
        # '500 g sera' to tyle opakowań, ile najbliżej daje pół kilo — nie 500 opakowań i nie 1,25 opakowania
        from agent.deal_hunter import deal_size
        items = self.agent.parse_customer_query_to_items("500 g sera")
        comparison = self.agent.compare_basket(items)
        for s in comparison.store_summaries:
            m = s.matched_deals[0]
            if m.found and not m.matched_deal.sold_by_weight:
                size = deal_size(m.matched_deal)[1]
                packs = max(1, int(0.5 / size + 0.5)) if size else 1
                self.assertEqual(m.packs, packs)
                self.assertAlmostEqual(m.calculated_price, round(m.matched_deal.promo_price * packs, 2), places=2)

    def test_agent_single_item_prompt(self):
        response = self.agent.answer_customer_prompt("Ile kosztuje masło?")
        self.assertIn("Najtaniej", response)
        self.assertTrue("Lidl" in response or "Biedronka" in response or "Auchan" in response)

    def test_fastapi_endpoints(self):
        from fastapi.testclient import TestClient
        import api.app as api_module
        # API na bazie testowej, nie na prawdziwych danych użytkownika
        api_module.db = self.db
        api_module.agent = DealHunterAgent(db=self.db)
        client = TestClient(api_module.app)
        
        # Test stats
        res = client.get("/api/stats")
        self.assertEqual(res.status_code, 200)
        self.assertIn("deals_count", res.json())
        self.assertIn("valid_to", res.json()["stores"][0])

        # Test search
        res = client.get("/api/search?q=masło")
        self.assertEqual(res.status_code, 200)
        self.assertGreater(len(res.json()["deals"]), 0)

        # Test basket
        res = client.post("/api/basket", json={"query": "masło, mleko", "exclude_app": True})
        self.assertEqual(res.status_code, 200)
        self.assertIn("trips", res.json())
        self.assertIn("not_on_promo", res.json())

        # Test HTML frontend
        res = client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("GazetkoAgent", res.text)

        # Dni zakupów i plan na konkretny dzień
        days = client.get("/api/days").json()["days"]
        self.assertEqual(len(days), 7)
        self.assertEqual(client.post("/api/basket", json={"query": "masło", "day": days[1]["date"]}).json()["day"],
                         days[1]["date"])

        # Lista na telefon: zapis, odczyt, link z QR, gdy strona otwarta przez adres w sieci
        plan = {"title": "Zakupy dziś", "stores": [{"store": "Lidl", "total": 3.98,
                "items": [{"label": "2x masło", "product": "Masło 200 g", "price": 3.98}]}], "anywhere": ["chleb"]}
        res = client.post("/api/lists", json=plan, headers={"host": "192.168.1.20:8000"})
        self.assertEqual(res.status_code, 200)
        shared = res.json()
        self.assertEqual(shared["url"], f"http://192.168.1.20:8000/?zakupy={shared['id']}")
        self.assertIn("<svg", shared["qr_svg"])
        got = client.get(f"/api/lists/{shared['id']}").json()
        self.assertEqual((got["stores"][0]["items"][0]["label"], got["anywhere"]), ("2x masło", ["chleb"]))
        self.assertEqual(client.get("/api/lists/nie-ma").status_code, 404)

    def test_phone_address(self):
        from api.phone import phone_base_url
        from unittest import mock
        with mock.patch("api.phone.lan_ip", return_value="192.168.1.20"):
            self.assertEqual(phone_base_url("localhost", 8000, "0.0.0.0"), "http://192.168.1.20:8000")
            self.assertIsNone(phone_base_url("localhost", 8000, "127.0.0.1"))   # serwer tylko na tym komputerze
            self.assertIsNone(phone_base_url("192.168.1.20", 8000, "0.0.0.0"))  # już przez adres w sieci


class TestLeafletParser(unittest.TestCase):
    """Parser ofert z OCR — na sztucznej stronie, więc działa bez macOS/Vision."""

    @staticmethod
    def page(lines):
        from extractor.ocr import OcrLine, OcrPage
        return OcrPage(1000, 1400, [OcrLine(x, y, w, h, t, 1.0) for x, y, w, h, t in lines])

    def test_product_without_size_needs_price_right_next_to_it(self):
        from extractor.leaflet_parser import extract_offers
        page = self.page([
            (100, 100, 90, 60, "6,99"), (100, 165, 160, 20, "Kapusta biała"),       # cena tuż nad nazwą
            (600, 100, 90, 60, "4,99"), (600, 165, 140, 20, "1 opakowanie"),        # to nie nazwa produktu
            (100, 600, 90, 60, "9,99"), (100, 900, 200, 20, "Gruszki konferencja"),  # cena za daleko
            (300, 1200, 40, 16, "abc"), (320, 1230, 40, 16, "defg"), (340, 1260, 40, 16, "hijk"),
        ])
        names = [o["name"] for o in extract_offers(page, "Aldi")]
        self.assertEqual(names, ["Kapusta biała"])

    def deals_from(self, page, store, page_number=2):
        from extractor.leaflet_parser import extract_offers
        from extractor.parser import DealParser
        return [DealParser.parse_raw_deal(o, "x", StoreName(store)) for o in extract_offers(page, store, page_number)]

    def test_price_per_100g_confirmed_by_price_per_kg_in_description(self):
        # Stokrotka: "Sona, Mirko; 19,80 zł/kg" — cena 1,98 jest za 100 g, a nie 13,99 obok (to kurczak)
        page = self.page([
            (100, 100, 220, 22, "ŚWIEŻY PŁAT Z KARPIA"), (100, 125, 160, 16, "Sona, Mirko; 19,80 zł/kg"),
            (130, 160, 90, 60, "13,99"),
            (100, 300, 90, 60, "1,98"),
            (600, 700, 40, 16, "abc"), (620, 730, 40, 16, "defg"), (640, 760, 40, 16, "hijk"),
        ])
        d = next(d for d in self.deals_from(page, "Stokrotka", page_number=1) if "KARPIA" in d.name)
        self.assertAlmostEqual(d.promo_price, 1.98)
        self.assertTrue(d.sold_by_weight)
        self.assertAlmostEqual(d.unit_price, 19.80)

    def test_regular_price_per_kg_and_per_100g(self):
        # POLOmarket: "cena regularna: 21,99 zł/kg" przy "1 kg" i "5,49 zł/100 g" przy karpiu "1 kg - 49,90"
        page = self.page([
            (100, 100, 90, 60, "14,99"), (100, 170, 260, 22, "Karkówka wieprzowa bez kości"), (100, 195, 60, 18, "1 kg"),
            (100, 215, 300, 16, "cena sprzed pierwszego zastosowania obniżki:"),
            (100, 233, 240, 16, "21,99 zł/kg, 31% taniej"),
            (600, 100, 90, 60, "4,99"), (690, 140, 60, 20, "/ 100 g"),
            (600, 170, 220, 22, "Karp dzwonko Polski karp"), (600, 195, 140, 18, "1 kg - 49,90 zł"),
            (600, 215, 200, 16, "cena regularna:"), (600, 233, 200, 16, "5,49 zł/100 g, 9% taniej"),
            (300, 900, 40, 16, "abc"), (320, 930, 40, 16, "defg"), (340, 960, 40, 16, "hijk"),
        ])
        deals = {d.name: d for d in self.deals_from(page, "POLOmarket")}
        self.assertAlmostEqual(deals["Karkówka wieprzowa bez kości 1 kg"].regular_price, 21.99)
        karp = deals["Karp dzwonko Polski karp"]                 # "1 kg - 49,90" to nie gramatura
        self.assertEqual((karp.promo_price, karp.regular_price, karp.unit_price, karp.sold_by_weight),
                         (4.99, 5.49, 49.9, True))

    def test_extracts_product_price_and_conditions(self):
        from extractor.leaflet_parser import extract_offers
        page = self.page([
            (60, 100, 300, 30, "PILOS Masło ekstra 82%"),
            (60, 135, 120, 30, "200 g"),
            (60, 170, 200, 30, "1 kg = 9,95 zł"),
            (60, 205, 330, 30, "Cena przed obniżką: 4,99 zł"),
            (60, 240, 260, 30, "z aplikacją Lidl Plus"),
            (420, 120, 160, 90, "199"),
            (60, 700, 280, 30, "Jakiś tekst reklamowy"),
        ])
        offers = extract_offers(page, "Lidl")
        self.assertEqual(len(offers), 1)
        o = offers[0]
        self.assertIn("Masło", o["name"])
        self.assertAlmostEqual(o["promo_price"], 1.99)
        self.assertAlmostEqual(o["regular_price"], 4.99)
        self.assertIn("Lidl Plus", o["conditions"])

    def test_fixes_misread_cents_with_unit_price(self):
        from extractor.leaflet_parser import extract_offers
        page = self.page([
            (60, 100, 300, 30, "Makaron Lubella"),
            (60, 135, 300, 30, "400 g; 17,48 zł/kg"),
            (420, 100, 160, 90, "622"),
        ])
        offers = extract_offers(page, "Żabka")
        self.assertEqual([o["promo_price"] for o in offers], [6.99])

    def test_page_date_range(self):
        from datetime import date
        from extractor.leaflet_parser import page_date_range
        page = self.page([(10, 10, 400, 30, "ŚRODA - SOBOTA 30.12-02.01")])
        self.assertEqual(page_date_range(page, ref=date(2026, 12, 28)), (date(2026, 12, 30), date(2027, 1, 2)))

    def test_group_offers(self):
        from extractor.group_offers import extract_group_offers
        page = self.page([
            # (x, y, w, h, tekst) — układ jak w Biedronce: nagłówek, marka, obok duży mechanizm
            (275, 131, 300, 34, "WSZYSTKIE PARÓWKI"),
            (272, 165, 200, 36, "TARCZYŃSKI"),
            (75, 227, 120, 86, "2+2"),
            (73, 314, 120, 47, "GRATIS"),
            (73, 144, 80, 18, "Z KARTĄ"),
            (147, 157, 60, 24, "MOJA"),
            (68, 520, 300, 24, "Limit dzienny 4 szt. gratis"),
            (275, 900, 300, 31, "WSZYSTKIE ŚLEDZIE MARINERO"),
            (113, 958, 120, 31, "DRUGI"),
            (76, 989, 160, 76, "50%"),
            (78, 1066, 140, 50, "TANIEJ"),
            (60, 1300, 900, 16, "Piwo Lech Premium - 4+2 GRATIS. Promocja obowiązuje od 16.12 do 22.12.2026"),
            (500, 600, 200, 18, "Masło ekstra 200 g"),
        ])
        offers = {o["title"]: o for o in extract_group_offers(page)}
        self.assertEqual(offers["Wszystkie parówki tarczyński"]["mechanic"], "2+2 gratis")
        self.assertIn("limit 4 szt.", offers["Wszystkie parówki tarczyński"]["conditions"])
        self.assertEqual(offers["Wszystkie śledzie marinero"]["mechanic"], "drugi produkt 50% taniej")
        self.assertEqual(offers["Piwo Lech Premium"]["mechanic"], "4+2 gratis")
        self.assertEqual(len(offers), 3)

    def test_dino_payload_decoding(self):
        from scrapers.dino import decode_payload
        raw = [{"data": 1}, ["ShallowReactive", 2], {"leaflets-list": 3}, {"standard": 4}, [5], {"id": 6, "name": 7}, 383, "Gazetka 51"]
        self.assertEqual(decode_payload(raw), {"data": {"leaflets-list": {"standard": [{"id": 383, "name": "Gazetka 51"}]}}})


class TestMatching(unittest.TestCase):
    def test_polish_word_matching(self):
        from db.database import _has_all_words
        self.assertTrue(_has_all_words("", ["kurczak"], "Filet z kurczaka"))
        self.assertTrue(_has_all_words("", ["sledz"], "Śledzie w oleju"))
        self.assertFalse(_has_all_words("", ["mak"], "Mąka tortowa"))
        self.assertFalse(_has_all_words("", ["cukier"], "Cukierki 1kg"))
        self.assertFalse(_has_all_words("", ["kawa"], "Ser w kawałku"))

    def test_coffee_variants_not_comparable(self):
        from agent.deal_hunter import are_comparable
        def deal(name):
            return ProductDeal(id=name, leaflet_id="x", store=StoreName.LIDL, name=name,
                               normalized_name=strip_accents(name), promo_price=10.0)
        self.assertFalse(are_comparable(deal("Kawa rozpuszczalna 200 g"), deal("Kawa mielona 250 g")))
        self.assertTrue(are_comparable(deal("Kawa mielona 500 g"), deal("Kawa mielona Lavazza 400 g")))


class TestWeightAndQuantityRules(DealFixtures, unittest.TestCase):
    """Towar na wagę, promocje 'przy zakupie N szt.' i produkty pochodne ('nuggetsy z kurczaka')."""

    def test_sold_by_weight_prices(self):
        # Biedronka: cena za kg, w nazwie przeliczenie na 100 g — nie 169,90 zł/kg
        d = self.raw("Polskie pomidory malinowe układane na wagę 1,70 zł/100 g", 16.99)
        self.assertTrue(d.sold_by_weight)
        self.assertEqual(d.unit_price, 16.99)
        self.assertEqual(d.name, "Polskie pomidory malinowe układane na wagę")
        # Lidl: ryba za 100 g
        d = self.raw("Polski świeży karp, płat ze skórą 100 g", 1.79,
                     raw_text="Polski świeży karp, płat ze skórą 100 g cena przed obniżką: 6,49/100 g")
        self.assertTrue(d.sold_by_weight)
        self.assertEqual(d.unit_price, 17.9)
        # Biedronka: cena za 100 g z ceną za kg obok
        d = self.raw("Filet z mintaja bez skóry Marinero", 4.39, raw_text="/100 g Filet z mintaja 43,90 zł/kg", unit_price=43.9)
        self.assertTrue(d.sold_by_weight)
        self.assertEqual(d.unit_price, 43.9)
        # Dino: samo "kg" w nazwie
        d = self.raw("Filet nacinany z karpia Polski Karp kg", 39.95)
        self.assertTrue(d.sold_by_weight)
        self.assertEqual((d.unit, d.unit_price), ("kg", 39.95))
        # Pakowane: zostają pakowane, nawet z ceną za 100 g na metce
        self.assertFalse(self.raw("Margaryna Flora, 1 kg", 12.59, raw_text="Margaryna Flora, 1 kg 1,26 zł/100 g").sold_by_weight)
        self.assertFalse(self.raw("Czekolada gorzka Meltié, 100 g", 4.89, raw_text="Czekolada, 100 g 48,90 zł/kg").sold_by_weight)

    def test_watchlist_marks_new_offers_after_sync(self):
        from models import Leaflet
        karp = self.deal(StoreName.LIDL, "Polski świeży karp, płat ze skórą 100 g", 1.79)
        filet = self.deal(StoreName.LIDL, "Polski świeży karp, filet nacinany ze skórą 100 g", 6.99)
        agent = self.agent_with([karp, self.deal(StoreName.DINO, "Masło ekstra 82% Polskie 200g", 4.29)])
        self.assertTrue(karp.sold_by_weight and filet.sold_by_weight)  # cena z lady za 100 g

        st = agent.add_watch("karp", max_price=20)
        self.assertEqual([d.id for d in st.deals], [karp.id])
        self.assertEqual(st.new_ids, [])                     # to, co już było, nie jest "nowe"
        self.assertEqual(agent.add_watch("Karp").item.max_price, 20)  # ponowne dodanie nie kasuje limitu

        # Nowa gazetka: dochodzi tańszy karp w Dino i drogi filet (69,90 zł/kg) w Lidlu
        dino_karp = self.deal(StoreName.DINO, "Karp świeży kg", 15.99)
        agent.db.replace_store_data(StoreName.DINO, [Leaflet(id="t_Dino", store=StoreName.DINO, title="t", source_url="x")], [dino_karp])
        agent.db.replace_store_data(StoreName.LIDL, [Leaflet(id="t_Lidl", store=StoreName.LIDL, title="t", source_url="x")], [karp, filet])
        st = agent.refresh_watchlist()[0]
        self.assertEqual([d.id for d in st.deals], [dino_karp.id, karp.id])
        self.assertEqual(st.new_ids, [dino_karp.id])
        self.assertEqual(st.above_max, 1)                    # filet jest, ale powyżej limitu
        # Kolejny sync bez zmian: nic nowego
        self.assertEqual(agent.refresh_watchlist()[0].new_ids, [])

        self.assertTrue(agent.db.remove_watch("karp"))
        self.assertEqual(agent.watchlist(), [])

    def test_whole_packs(self):
        agent = self.agent_with([
            self.deal(StoreName.BIEDRONKA, "Szynka lub schab wędzone Kraina Wędlin Select", 4.49),
            self.deal(StoreName.DINO, "Jaja świeże L wolny wybieg Farmio 10szt", 9.99),
            self.deal(StoreName.DINO, "Mleko UHT 3,2% Wypasione 1l", 2.45),
        ])
        from models import UserSettings
        plan = agent.compare_basket(agent.parse_customer_query_to_items("20 dkg szynki, 10 jajek, 1,5 l mleka"),
                                    settings=UserSettings(trip_value=0)).plan
        szynka, jajka, mleko = (p.choice for p in plan)
        self.assertEqual((szynka.packs, szynka.calculated_price), (1, 4.49))    # nie 200 × 4,49 zł
        self.assertEqual((jajka.packs, jajka.calculated_price), (1, 9.99))      # 10 jajek to jedno opakowanie
        self.assertEqual((mleko.packs, mleko.calculated_price), (2, 4.90))      # pół kartonu się nie kupi

    def test_product_is_the_first_noun(self):
        agent = self.agent_with([
            self.deal(StoreName.DINO, "Czekolada mleczna z całymi orzechami 220g", 9.49),
            self.deal(StoreName.LIDL, "BELBAKE Orzechy laskowe siekane 200 g", 12.99),
        ])
        p = agent.compare_basket(agent.parse_customer_query_to_items("orzechy")).plan[0]
        self.assertIn("Orzechy laskowe", p.choice.matched_deal.name)
        same, others = agent.same_kind("orzechy", agent.db.search_deals("orzechy"))
        self.assertEqual([d.name[:7] for d in same], ["BELBAKE"])
        self.assertEqual([d.name[:9] for d in others], ["Czekolada"])
        # Nic tego rodzaju: wyszukiwarka dostaje wszystko jako "inne produkty ze słowem"
        same, others = agent.same_kind("mozzarella", [self.deal(StoreName.LIDL, "Minipizza z mozzarellą 160 g", 5.99)])
        self.assertEqual((len(same), len(others)), (0, 1))

    def test_junk_and_implausible_offers_are_dropped(self):
        for name in ["WTOREK - CZWARTEK 15.12-17.12", "64% COCOA", "i ZWROCIE 6 szt", "Dwusztuk 2 x 5,99 zł za butelkę", "super mocny"]:
            self.assertIsNone(self.raw(name, 2.99), name)
        self.assertIsNone(self.raw("SILVERCREST Mop parowy 2 w 1, 1500 W", 1.29))   # błąd OCR ceny
        self.assertIsNotNone(self.raw("SILVERCREST Mop parowy 2 w 1, 1500 W", 129.0))
        self.assertIsNotNone(self.raw("DAWTONA Passata 690 g", 4.99))
        # Dopiski z gazetki nie są częścią nazwy
        self.assertEqual(self.raw("Szukaj na standzie LAVAZZA Qualità Oro, kawa mielona 250 g", 28.99).name,
                         "LAVAZZA Qualità Oro, kawa mielona 250 g")

    def test_counter_prices(self):
        # Świeża ryba "100 g" to cena z lady za 100 g; limit w kg ma tylko towar na wagę
        d = self.raw("Polski świeży karp, filet nacinany ze skórą 100 g", 6.99, raw_text="filet 100 g 1 kg = 69,90", unit_price=69.9)
        self.assertTrue(d.sold_by_weight)
        self.assertEqual(d.unit_price, 69.9)
        d = self.raw("Szynka wieprzowa bez kości pakowana próżniowo", 7.99, raw_text="Szynka Limit dzienny 5 kg na kartę MB.")
        self.assertTrue(d.sold_by_weight)
        self.assertEqual(d.unit_price, 7.99)
        self.assertFalse(self.raw("PIKOK Szynka konserwowa 100 g", 4.99, unit_price=49.9).sold_by_weight)

    def test_hidden_offer_stays_hidden_after_sync(self):
        from models import Leaflet
        mop = self.deal(StoreName.LIDL, "SILVERCREST Mop parowy 2 w 1, 1500 W", 129.0)
        maslo = self.deal(StoreName.LIDL, "PILOS Masło ekstra 82% 200 g", 4.99)
        agent = self.agent_with([mop, maslo])
        self.assertIsNotNone(agent.db.hide_deal(mop.id, "zła cena"))
        self.assertEqual(agent.db.search_deals("mop"), [])
        self.assertEqual([h["name"] for h in agent.db.list_hidden()], [mop.name])
        # Kolejny sync z tą samą gazetką nie przywraca ukrytej oferty
        leaflet = Leaflet(id="t_Lidl", store=StoreName.LIDL, title="t", source_url="x")
        agent.db.replace_store_data(StoreName.LIDL, [leaflet], [mop, maslo])
        self.assertEqual(agent.db.search_deals("mop"), [])
        self.assertEqual(len(agent.db.search_deals("masło")), 1)
        # Przywrócenie działa od razu, bo gazetka nadal jest w bazie
        self.assertTrue(agent.db.unhide_deal(mop.id))
        self.assertEqual(len(agent.db.search_deals("mop")), 1)
        self.assertIsNone(agent.db.hide_deal("nie-ma-takiej"))

    def test_ocr_digits_and_duplicates(self):
        from extractor.ocr_fix import fix_name, merge_ocr_duplicates, word_counts
        vocab = word_counts(["Napój gazowany", "Szynka konserwowa", "Twarog sernikowy", "Kawa Café", "Napój", "Szynka"])
        self.assertEqual(fix_name("N1pój energetyczny Tiger, 250 ml", vocab), "Napój energetyczny Tiger, 250 ml")
        self.assertEqual(fix_name("Szynk1 konserwowa, 200 g", vocab), "Szynka konserwowa, 200 g")
        self.assertEqual(fix_name("Jaja 10szt, 4x100g, 1opak", vocab), "Jaja 10szt, 4x100g, 1opak")   # gramatury zostają
        a = self.deal(StoreName.BIEDRONKA, "Szynka wieprzowa bez kości pakowana próżniowo Kraina Mięs", 7.99)
        b = self.deal(StoreName.BIEDRONKA, "Szynka wieprzowa bez kości pkowana prózniowo Kraino Mies", 7.99)
        oro = self.deal(StoreName.LIDL, "LAVAZZA Qualità Oro 250 g", 28.99)
        rossa = self.deal(StoreName.LIDL, "LAVAZZA Qualità Rossa 250 g", 28.99)
        big = self.deal(StoreName.LIDL, "LAVAZZA Qualità Oro 500 g", 28.99)
        vocab = word_counts([a.name, "pakowana", "Kraina Mięs", "próżniowo"])
        merged = merge_ocr_duplicates([a, b, oro, rossa, big], vocab)
        self.assertEqual(sorted(d.name for d in merged), sorted([a.name, oro.name, rossa.name, big.name]))

    def test_multi_buy_price_needs_that_quantity(self):
        agent = self.agent_with([
            self.deal(StoreName.LIDL, "PILOS Masło ekstra 82% 200 g", 1.99, "przy zakupie 3 szt.", regular=4.99),
            self.deal(StoreName.DINO, "Masło ekstra 82% Polskie 200g", 4.29),
        ])
        # Jedno masło: cena 1,99 zł nie obowiązuje — plan bierze Dino, a Lidl to podpowiedź "kup 3 szt."
        p = agent.compare_basket(agent.parse_customer_query_to_items("masło")).plan[0]
        self.assertEqual(p.choice.store, StoreName.DINO)
        self.assertEqual((p.bulk_tip.store, p.bulk_tip.quantity, p.bulk_tip.total), (StoreName.LIDL, 3, 5.97))
        # Trzy masła: promocja działa
        p = agent.compare_basket(agent.parse_customer_query_to_items("3x masło")).plan[0]
        self.assertEqual((p.choice.store, p.choice.calculated_price), (StoreName.LIDL, 5.97))
        self.assertIsNone(p.bulk_tip)

    def test_weighed_goods_priced_per_kg(self):
        agent = self.agent_with([
            self.deal(StoreName.LIDL, "Polski świeży karp, płat ze skórą 100 g", 1.79,
                      raw_text="Polski świeży karp, płat ze skórą 100 g 6,49/100 g", regular=6.49),
            self.deal(StoreName.DINO, "Filet nacinany z karpia Polski Karp kg", 39.95),
        ])
        p = agent.compare_basket(agent.parse_customer_query_to_items("karp")).plan[0]
        self.assertEqual((p.choice.store, p.choice.calculated_price, p.choice.amount), (StoreName.LIDL, 17.9, "1 kg"))
        self.assertEqual([a.store for a in p.alternatives], [StoreName.DINO])   # "filet z karpia" to też karp
        p = agent.compare_basket(agent.parse_customer_query_to_items("500 g karpia")).plan[0]
        self.assertAlmostEqual(p.choice.calculated_price, 8.95)

    def test_group_offers_search(self):
        from models import GroupOffer
        agent = self.agent_with([self.deal(StoreName.LIDL, "PIKOK Parówki z szynki 500 g", 6.79)])
        agent.db.save_group_offers([
            GroupOffer(id="g1", leaflet_id="t_Biedronka", store=StoreName.BIEDRONKA,
                       title="Wszystkie parówki Tarczyński", mechanic="2+2 gratis"),
            GroupOffer(id="g2", leaflet_id="t_Lidl", store=StoreName.LIDL,
                       title="Wszystkie kawy Lavazza", mechanic="drugi produkt 60% taniej"),
        ])
        self.assertEqual([g.id for g in agent.db.search_group_offers("parówka")], ["g1"])
        self.assertEqual([g.id for g in agent.db.search_group_offers("kawa")], ["g2"])
        self.assertEqual(agent.db.search_group_offers("masło"), [])
        # W planie: tylko sklepy, z których są gazetki (Biedronki tu nie ma)
        p = agent.compare_basket(agent.parse_customer_query_to_items("parówki")).plan[0]
        self.assertEqual(p.group_offers, [])
        p = agent.compare_basket(agent.parse_customer_query_to_items("parówki"),
                                 stores=[StoreName.LIDL, StoreName.BIEDRONKA]).plan[0]
        self.assertEqual([g.id for g in p.group_offers], ["g1"])

    def test_other_kind_is_not_the_product(self):
        agent = self.agent_with([
            self.deal(StoreName.BIEDRONKA, "Schab wędzony na wiśniowo w plastrach, 100 g", 4.49),
            self.deal(StoreName.LIDL, "Jajko Kinder niespodzianka 20 g", 3.99),
            self.deal(StoreName.DINO, "Jaja świeże L wolny wybieg 10 szt", 9.99),
        ])
        plan = agent.compare_basket(agent.parse_customer_query_to_items("schab, jajka")).plan
        # Surowego schabu nie ma w promocji — wędzony schab to inny produkt: tylko jako podpowiedź
        self.assertIsNone(plan[0].choice)
        self.assertTrue(any("Schab wędzony" in o for o in plan[0].other_products))
        self.assertEqual(plan[1].choice.store, StoreName.DINO)

    def test_derived_products_do_not_match(self):
        agent = self.agent_with([
            self.deal(StoreName.BIEDRONKA, "Nuggetsy z kurczaka panierowane Yeemy, 300 g", 7.99),
            self.deal(StoreName.LIDL, "RZEŹNIK Polski kurczak - filety z piersi, XXL 1 kg", 12.99),
        ])
        p = agent.compare_basket(agent.parse_customer_query_to_items("kurczak")).plan[0]
        self.assertEqual(p.choice.store, StoreName.LIDL)
        self.assertFalse(p.alternatives)


class TestShoppingDay(DealFixtures, unittest.TestCase):
    """Plan na konkretny dzień: tylko promocje ważne tego dnia, święta i niedziele niehandlowe."""

    def dated(self, store, name, promo, start, end, regular=None):
        return self.deal(store, name, promo, regular=regular).model_copy(update={"valid_from": start, "valid_to": end})

    def test_plan_uses_only_offers_valid_that_day(self):
        from datetime import date
        from agent.deal_hunter import BasketItemRequest
        mon, wed, thu = date(2026, 12, 21), date(2026, 12, 23), date(2026, 12, 24)
        agent = self.agent_with([
            self.dated(StoreName.DINO, "Masło ekstra 82% 200g", 3.99, date(2026, 12, 16), date(2026, 12, 22)),
            self.dated(StoreName.LIDL, "Masło extra 82% 200g", 5.49, mon, date(2026, 12, 30)),
            self.dated(StoreName.ZABKA, "Masło ekstra 82% 200g", 6.49, mon, date(2026, 12, 29)),
        ])
        items = [BasketItemRequest(query="masło")]
        self.assertEqual(agent.compare_basket(items, day=mon).plan[0].choice.store, StoreName.DINO)
        res = agent.compare_basket(items, day=wed)             # promocja w Dino skończyła się we wtorek
        self.assertEqual(res.plan[0].choice.store, StoreName.LIDL)
        self.assertIsNone(res.day_note)
        res = agent.compare_basket(items, day=thu)             # Wigilia: otwarta tylko Żabka
        self.assertEqual(res.plan[0].choice.store, StoreName.ZABKA)
        self.assertIn("Wigilia", res.day_note)
        self.assertIn("Ostatni dzień", agent.compare_basket(items, day=date(2026, 12, 22)).recommendation)

    def test_holidays_and_trading_sundays(self):
        from datetime import date
        from agent.shop_days import closed_reason, parse_day
        self.assertEqual(closed_reason(date(2026, 12, 24)), "Wigilia")
        self.assertEqual(closed_reason(date(2026, 12, 27)), "niedziela niehandlowa")
        self.assertIsNone(closed_reason(date(2026, 12, 20)))   # niedziela przed świętami jest handlowa
        self.assertIsNone(closed_reason(date(2026, 3, 29)))    # niedziela przed Wielkanocą
        self.assertEqual(closed_reason(date(2026, 4, 6)), "Poniedziałek Wielkanocny")
        self.assertEqual(closed_reason(date(2026, 6, 4)), "Boże Ciało")
        self.assertIsNone(closed_reason(date(2026, 12, 23)))
        mon = date(2026, 12, 21)
        self.assertEqual(parse_day("jutro", mon), date(2026, 12, 22))
        self.assertEqual(parse_day("czwartek", mon), date(2026, 12, 24))
        self.assertEqual(parse_day("śr.", mon), date(2026, 12, 23))
        self.assertEqual(parse_day("2.01", mon), date(2027, 1, 2))
        self.assertIsNone(parse_day("kiedyś", mon))


class TestMyStores(DealFixtures, unittest.TestCase):
    """Moje sklepy, sklepy odwiedzane i tak oraz próg opłacalności dodatkowej wizyty."""

    def plan(self, agent, query, **settings):
        from models import UserSettings
        items = agent.parse_customer_query_to_items(query)
        res = agent.compare_basket(items, settings=UserSettings(**settings))
        return res, {it.query: (p.choice.store if p.choice else None) for it, p in zip(items, res.plan)}

    def test_trip_value_decides_about_extra_store(self):
        agent = self.agent_with([
            self.deal(StoreName.LIDL, "Masło ekstra 82% 200g", 3.99),
            self.deal(StoreName.BIEDRONKA, "Masło ekstra 82% 200g", 5.99),
            self.deal(StoreName.BIEDRONKA, "Kawa ziarnista Lavazza 1 kg", 49.99),
        ])
        res, where = self.plan(agent, "masło, kawa ziarnista", trip_value=3)
        self.assertEqual(where["masło"], StoreName.BIEDRONKA)
        self.assertEqual([sk.store for sk in res.skipped_stores], [StoreName.LIDL])
        self.assertIn("Twój próg: 3.00 zł", res.recommendation)
        _, where = self.plan(agent, "masło, kawa ziarnista", trip_value=1.5)
        self.assertEqual(where["masło"], StoreName.LIDL)
        res, where = self.plan(agent, "masło, kawa ziarnista", trip_value=0)
        self.assertEqual(where["masło"], StoreName.LIDL)
        self.assertEqual(res.trip_value, 0)

    def test_store_visited_anyway_takes_items_and_is_never_skipped(self):
        agent = self.agent_with([
            self.deal(StoreName.LIDL, "Masło ekstra 82% 200g", 3.99),
            self.deal(StoreName.BIEDRONKA, "Masło ekstra 82% 200g", 5.99),
            self.deal(StoreName.DINO, "Kawa ziarnista Lavazza 1 kg", 49.99),
            self.deal(StoreName.LIDL, "Mleko UHT 3,2% 1 l", 2.99),
            self.deal(StoreName.BIEDRONKA, "Mleko UHT 3,2% 1 l", 2.99),
        ])
        # Bez ustawień: Lidl (masło) i Dino (kawa); Biedronki w planie nie ma
        _, where = self.plan(agent, "masło, kawa ziarnista", trip_value=0.5)
        self.assertEqual(where["masło"], StoreName.LIDL)
        # Do Biedronki i tak idziemy: masło 2 zł drożej, ale bez dodatkowej wizyty w Lidlu
        res, where = self.plan(agent, "masło, kawa ziarnista", regular_stores=[StoreName.BIEDRONKA])
        self.assertEqual(where, {"masło": StoreName.BIEDRONKA, "kawa ziarnista": StoreName.DINO})
        self.assertEqual(res.regular_stores, [StoreName.BIEDRONKA])
        # Ta sama cena w dwóch sklepach: wybieramy ten, do którego i tak chodzimy
        _, where = self.plan(agent, "mleko", regular_stores=[StoreName.BIEDRONKA])
        self.assertEqual(where["mleko"], StoreName.BIEDRONKA)
        _, where = self.plan(agent, "mleko", regular_stores=[StoreName.LIDL])
        self.assertEqual(where["mleko"], StoreName.LIDL)
        # Pozycje bez promocji: "kup przy okazji" w sklepie odwiedzanym i tak
        res, _ = self.plan(agent, "masło, chleb", regular_stores=[StoreName.BIEDRONKA])
        self.assertIn("kup przy okazji w: Biedronka", res.recommendation)

    def test_my_stores_limit_plan_and_settings_are_saved(self):
        from models import UserSettings
        agent = self.agent_with([
            self.deal(StoreName.LIDL, "Masło ekstra 82% 200g", 3.99),
            self.deal(StoreName.BIEDRONKA, "Masło ekstra 82% 200g", 5.99),
        ])
        db = agent.db
        self.assertEqual(db.get_settings(), UserSettings())
        res, where = self.plan(agent, "masło", my_stores=[StoreName.BIEDRONKA])
        self.assertEqual(where["masło"], StoreName.BIEDRONKA)
        self.assertEqual([s.store for s in res.store_summaries], [StoreName.BIEDRONKA])
        # Moje sklepy bez aktualnych gazetek (np. Kaufland) — plan dla wszystkich, nie pusty
        _, where = self.plan(agent, "masło", my_stores=[StoreName.KAUFLAND])
        self.assertEqual(where["masło"], StoreName.LIDL)

        db.save_settings(UserSettings(my_stores=[StoreName.BIEDRONKA], trip_value=7.5))
        self.assertEqual(db.get_settings().trip_value, 7.5)
        items = agent.parse_customer_query_to_items("masło")
        self.assertEqual(agent.compare_basket(items).plan[0].choice.store, StoreName.BIEDRONKA)  # z zapisanych
        with db._connection() as conn:   # sklep, którego już nie ma w aplikacji, nie psuje ustawień
            conn.execute("UPDATE settings SET value = '[\"Tesco\", \"Lidl\"]' WHERE key = 'my_stores'")
        self.assertEqual(db.get_settings().my_stores, [StoreName.LIDL])

    def test_promotions_not_worth_a_trip_are_explained(self):
        # Do Biedronki i tak idziemy; masło w Lidlu oszczędza 2 zł — poniżej progu 3 zł
        agent = self.agent_with([
            self.deal(StoreName.LIDL, "Masło ekstra 82% 200g", 3.99, regular=5.99),
            self.deal(StoreName.BIEDRONKA, "Kawa ziarnista Lavazza 1 kg", 49.99),
        ])
        res, where = self.plan(agent, "masło", regular_stores=[StoreName.BIEDRONKA], trip_value=3)
        self.assertEqual((res.trips, where["masło"]), ([], None))
        self.assertIn("nie są warte osobnej wizyty — kup przy okazji w: Biedronka: masło", res.recommendation)
        self.assertIn("Pomijamy sklep Lidl: masło – tam taniej tylko o 2.00 zł (Twój próg: 3.00 zł)", res.recommendation)
        self.assertNotIn("Żadnej pozycji", res.recommendation)
        # Bez sklepu odwiedzanego i tak pierwsza wizyta jest "za darmo": idziemy do Lidla
        _, where = self.plan(agent, "masło")
        self.assertEqual(where["masło"], StoreName.LIDL)

    def test_promotion_without_known_saving_uses_the_free_visit(self):
        # Cena promocyjna = regularna: remis, ale pierwsza wizyta nic nie kosztuje — pokazujemy promocję
        agent = self.agent_with([self.deal(StoreName.LIDL, "Masło ekstra 82% 200g", 3.99, regular=3.99)])
        for d in agent.db.get_all_deals(10):
            self.assertIn(d.regular_price, (None, 3.99))
        _, where = self.plan(agent, "masło")
        self.assertEqual(where["masło"], StoreName.LIDL)

    def test_my_stores_used_lists_only_stores_with_leaflets(self):
        from models import UserSettings
        agent = self.agent_with([
            self.deal(StoreName.LIDL, "Masło ekstra 82% 200g", 3.99),
            self.deal(StoreName.BIEDRONKA, "Masło ekstra 82% 200g", 5.99),
        ])
        items = agent.parse_customer_query_to_items("masło")
        # Moje sklepy obejmują wszystkie z gazetkami + Kaufland bez gazetki: to nie jest "brak gazetek"
        res = agent.compare_basket(items, settings=UserSettings(
            my_stores=[StoreName.LIDL, StoreName.BIEDRONKA, StoreName.KAUFLAND]))
        self.assertEqual((res.my_stores_applied, res.my_stores_used), (False, [StoreName.LIDL, StoreName.BIEDRONKA]))
        res = agent.compare_basket(items, settings=UserSettings(my_stores=[StoreName.KAUFLAND]))
        self.assertEqual((res.my_stores_applied, res.my_stores_used), (False, []))

    def test_saving_equal_to_threshold_is_worth_the_trip(self):
        agent = self.agent_with([
            self.deal(StoreName.LIDL, "Masło ekstra 82% 200g", 13.99),
            self.deal(StoreName.BIEDRONKA, "Masło ekstra 82% 200g", 16.99),   # 16,99 - 13,99 = dokładnie 3 zł
            self.deal(StoreName.BIEDRONKA, "Kawa ziarnista Lavazza 1 kg", 49.99),
        ])
        _, where = self.plan(agent, "masło, kawa ziarnista", trip_value=3)
        self.assertEqual(where["masło"], StoreName.LIDL)
        _, where = self.plan(agent, "masło, kawa ziarnista", trip_value=3.01)
        self.assertEqual(where["masło"], StoreName.BIEDRONKA)

    def test_skipped_stores_report_the_real_loss_once(self):
        agent = self.agent_with([
            self.deal(StoreName.LIDL, "Masło ekstra 82% 200g", 3.00),
            self.deal(StoreName.BIEDRONKA, "Masło ekstra 82% 200g", 4.00),
            self.deal(StoreName.DINO, "Masło ekstra 82% 200g", 5.00),
            self.deal(StoreName.BIEDRONKA, "Kawa ziarnista Lavazza 1 kg", 40.00),
            self.deal(StoreName.DINO, "Kawa ziarnista Lavazza 1 kg", 41.50),
            self.deal(StoreName.DINO, "Ser gouda plastry 150 g", 4.99),
        ])
        res, where = self.plan(agent, "masło, kawa ziarnista, ser gouda", trip_value=3)
        self.assertEqual(set(where.values()), {StoreName.DINO})
        skipped = {sk.store: (sk.extra_cost, sk.items) for sk in res.skipped_stores}
        # Masło kupione w Dino jest o 2 zł droższe niż w Lidlu (a nie o 1 zł "do Biedronki")
        self.assertEqual(skipped, {StoreName.LIDL: (2.0, ["masło"]), StoreName.BIEDRONKA: (1.5, ["kawa ziarnista"])})

    def test_cli_search_and_settings_command(self):
        from models import UserSettings
        from cli.main import handle_settings
        self.enterContext(mock.patch("cli.main.console"))
        agent = self.agent_with([
            self.deal(StoreName.LIDL, "Masło ekstra 82% 200g", 3.99),
            self.deal(StoreName.BIEDRONKA, "Masło ekstra 82% 200g", 5.99),
        ])
        self.assertEqual({d.store for d in agent.search_single_product("masło")}, {StoreName.LIDL, StoreName.BIEDRONKA})
        handle_settings(["moje", "biedr"], agent.db)
        self.assertEqual(agent.db.get_settings().my_stores, [StoreName.BIEDRONKA])
        self.assertEqual({d.store for d in agent.search_single_product("masło")}, {StoreName.BIEDRONKA})
        handle_settings(["moje"], agent.db)                    # bez nazw sklepów: tylko podpowiedź, bez zmian
        handle_settings(["prog", "5,5"], agent.db)
        handle_settings(["zawsze", "żabka"], agent.db)        # trafia też do moich sklepów
        self.assertEqual(agent.db.get_settings(), UserSettings(
            my_stores=[StoreName.BIEDRONKA, StoreName.ZABKA], regular_stores=[StoreName.ZABKA], trip_value=5.5))

    def test_settings_api_and_search_in_my_stores(self):
        from fastapi.testclient import TestClient
        import api.app as api_module
        agent = self.agent_with([
            self.deal(StoreName.LIDL, "Masło ekstra 82% 200g", 3.99),
            self.deal(StoreName.BIEDRONKA, "Masło ekstra 82% 200g", 5.99),
            self.deal(StoreName.DINO, "Masło ekstra 82% 200g", 4.49),
        ])
        with mock.patch.object(api_module, "db", agent.db), mock.patch.object(api_module, "agent", agent):
            client = TestClient(api_module.app)
            self.assertEqual(client.get("/api/settings").json()["trip_value"], 10.0)
            res = client.put("/api/settings", json={"my_stores": ["lidl", "Biedronka"], "regular_stores": ["Dino"],
                                                    "trip_value": 4})
            self.assertEqual(res.status_code, 200)
            # Sklep "chodzę tam i tak" trafia też do moich sklepów
            self.assertEqual(res.json()["my_stores"], ["Lidl", "Biedronka", "Dino"])
            self.assertEqual(client.put("/api/settings", json={"my_stores": ["Tesco"]}).status_code, 400)
            self.assertEqual(client.put("/api/settings", json={"trip_value": -1}).status_code, 422)
            client.put("/api/settings", json={"my_stores": ["Lidl", "Biedronka"], "trip_value": 4})

            data = client.get("/api/search", params={"q": "masło"}).json()
            self.assertEqual({d["store"] for d in data["deals"]}, {"Lidl", "Biedronka"})
            self.assertTrue(data["my_stores_only"])
            self.assertEqual(data["other_stores_count"], 1)
            data = client.get("/api/search", params={"q": "masło", "all_stores": "true"}).json()
            self.assertEqual({d["store"] for d in data["deals"]}, {"Lidl", "Biedronka", "Dino"})
            self.assertFalse(data["my_stores_only"])

            res = client.post("/api/basket", json={"query": "masło"}).json()
            self.assertEqual(res["trip_value"], 4)
            self.assertEqual({s["store"] for s in res["store_summaries"]}, {"Lidl", "Biedronka"})
            # Wartości z żądania mają pierwszeństwo przed zapisanymi
            res = client.post("/api/basket", json={"query": "masło", "trip_value": 0, "regular_stores": ["biedronka"]}).json()
            self.assertEqual((res["trip_value"], res["regular_stores"]), (0, ["Biedronka"]))
            self.assertTrue(res["my_stores_applied"])
            # Sklep "chodzę tam i tak" spoza moich sklepów i tak jest brany pod uwagę
            res = client.post("/api/basket", json={"query": "masło", "trip_value": 3, "regular_stores": ["Dino"]}).json()
            self.assertEqual(res["regular_stores"], ["Dino"])
            self.assertEqual(res["plan"][0]["choice"]["store"], "Dino")    # w Lidlu tylko 0,50 zł taniej


class TestHonestPrices(DealFixtures, unittest.TestCase):
    """Porównujemy to samo: cena za kg towaru na wagę, właściwy rodzaj produktu, odmiany nazw."""

    def test_condensed_milk_is_not_milk(self):
        from agent.deal_hunter import BasketItemRequest
        agent = self.agent_with([
            self.deal(StoreName.DINO, "Mleko zagęszczone n/sło. Gostyńskie 411g", 6.99),
            self.deal(StoreName.LIDL, "Mleko UHT 3,2% 1 l", 3.19),
        ])
        res = agent.compare_basket([BasketItemRequest(query="mleko", quantity=2, unit="l")])
        self.assertEqual(res.plan[0].choice.matched_deal.name, "Mleko UHT 3,2% 1 l")
        self.assertEqual(res.plan[0].choice.packs, 2)

    def test_search_finds_inflected_names(self):
        from agent.deal_hunter import BasketItemRequest
        agent = self.agent_with([
            self.deal(StoreName.NETTO, "Świeży płat z karpia SoNa 100 g", 1.99),
            self.deal(StoreName.LIDL, "Polski świeży karp, płat ze skórą 100 g", 1.79),
            self.deal(StoreName.DINO, "Seria ciastek korzennych 150 g", 6.99),
        ])
        stores = {m.store for m in agent.compare_basket([BasketItemRequest(query="karp")]).plan[0].alternatives}
        self.assertEqual(stores, {StoreName.NETTO})                      # 'karpia' to też karp
        self.assertEqual(agent.db.search_deals("ser"), [])               # ale 'ser' to nie 'seria'


class TestPriceHistory(DealFixtures, unittest.TestCase):
    """Historia cen z kolejnych pobrań: 'od 22.12 taniej', 'było taniej', 'najniższa cena od N tyg.'."""

    def offer(self, price, start, end, conditions=None, store=StoreName.NETTO, name="Świeży płat z karpia SoNa 100 g"):
        d = self.deal(store, name, price, conditions=conditions)
        return d.model_copy(update={"id": f"{name}_{price}_{start}", "valid_from": start, "valid_to": end})

    def test_notes_from_history(self):
        from datetime import date
        from models import Leaflet
        mon, tue = date(2026, 12, 21), date(2026, 12, 22)
        now = self.offer(2.99, date(2026, 12, 20), mon)
        soon = self.offer(1.99, tue, date(2026, 12, 23))
        app = self.offer(1.49, tue, date(2026, 12, 23), conditions="z aplikacją Netto")
        agent = self.agent_with([now, soon, app])
        agent.annotate_history([now, soon], mon)
        self.assertEqual(now.history_note, "od 22.12 taniej: 1,99 zł")   # cena z aplikacją się nie liczy
        self.assertEqual(soon.history_note, "taniej niż ostatnio (2,99 zł)")

        # Kolejne tygodnie: ta sama nazwa w nowej gazetce
        leaflet = [Leaflet(id="t_Netto", store=StoreName.NETTO, title="t", source_url="x")]
        dearer = self.offer(3.49, date(2027, 1, 4), date(2027, 1, 10))
        agent.db.replace_store_data(StoreName.NETTO, leaflet, [dearer])
        agent.annotate_history([dearer], date(2027, 1, 5))
        self.assertEqual(dearer.history_note, "było taniej: 1,99 zł (do 23.12)")
        cheapest = self.offer(1.79, date(2027, 1, 11), date(2027, 1, 17))
        agent.db.replace_store_data(StoreName.NETTO, leaflet, [cheapest])
        agent.annotate_history([cheapest], date(2027, 1, 12))
        self.assertEqual(cheapest.history_note, "najniższa cena od 3 tyg.")
        self.assertEqual(len(agent.db.product_history("karpia")), 5)       # 2,99 / 1,99 / 1,49 z apką / 3,49 / 1,79


class TestPageCache(unittest.TestCase):
    """Strony gazetek w cache: podmieniona strona jest pobierana od nowa, niezmieniona zachowuje OCR."""

    def test_changed_page_is_downloaded_again(self):
        import tempfile
        from unittest import mock
        from models import Leaflet
        import scrapers.common as common

        class Client:
            def __init__(self, files): self.files, self.calls = files, []
            def get(self, url):
                self.calls.append(url)
                return mock.Mock(status_code=200, content=self.files[url.split("?")[0]])

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(common, "LEAFLETS_DIR", Path(tmp)):
            leaflet = Leaflet(id="dino_383", store=StoreName.DINO, title="t", source_url="x")
            folder = common.leaflet_dir(leaflet)
            folder.mkdir(parents=True)
            # Stara nazwa bez skrótu adresu, z gotowym OCR
            (folder / "page-064.webp").write_bytes(b"kefir")
            (folder / "page-064.webp.ocr.json").write_text("{}")
            (folder / "page-114.webp").write_bytes(b"old last page")

            client = Client({"https://x/page_383_64_a.webp": b"kefir", "https://x/page_383_64_b.webp": b"maslo"})
            first = common.download_page(client, leaflet, 64, "https://x/page_383_64_a.webp?sig=1")
            self.assertEqual(first.read_bytes(), b"kefir")
            self.assertTrue(first.with_name(first.name + ".ocr.json").exists())   # ten sam obrazek: OCR zostaje
            self.assertFalse((folder / "page-064.webp").exists())
            common.download_page(client, leaflet, 64, "https://x/page_383_64_a.webp?sig=2")
            self.assertEqual(len(client.calls), 1)                                   # inny podpis, ten sam plik

            second = common.download_page(client, leaflet, 64, "https://x/page_383_64_b.webp")
            self.assertEqual(second.read_bytes(), b"maslo")                          # podmieniona strona
            self.assertEqual(sorted(p.name for p in folder.glob("page-064*")), [second.name])
            common.prune_pages(leaflet, range(1, 114))
            self.assertFalse((folder / "page-114.webp").exists())


class TestAmountParsing(unittest.TestCase):
    def test_amounts_in_words(self):
        cases = {
            "pół kg karpia": (0.5, "kg", "karpia"),
            "półtora litra mleka": (1.5, "l", "mleka"),
            "dwa masła": (2.0, None, "masła"),
            "kilo jabłek": (1.0, "kg", "jabłek"),
            "masło x2": (2.0, None, "masło"),
            "mleko 2 l": (2.0, "l", "mleko"),
            "20 dkg szynki": (200.0, "g", "szynki"),
            "pół chleba": (1.0, None, "chleba"),
            "mleko 3,2%": (1.0, None, "mleko 3,2%"),
            "kawa 3w1": (1.0, None, "kawa 3w1"),
        }
        for text, expected in cases.items():
            self.assertEqual(parse_amount(text), expected, text)


class TestListParsing(unittest.TestCase):
    def test_commas_and_sizes(self):
        items = DealHunterAgent(db=None).parse_customer_query_to_items("1,5 l mleka, pampersy 4, mozzarella,chleb")
        self.assertEqual([(i.quantity, i.unit, i.query) for i in items],
                         [(1.5, "l", "mleka"), (1.0, None, "pampersy 4"), (1.0, None, "mozzarella"), (1.0, None, "chleb")])


class TestAutomation(unittest.TestCase):
    def test_daily_sync_and_notification(self):
        from cli.automation import build_plist, watch_notification, LABEL
        from models import WatchItem, WatchStatus, GroupOffer
        plist = build_plist(7, 30, python="/x/python")
        self.assertEqual(plist["Label"], LABEL)
        self.assertEqual(plist["ProgramArguments"][-6:], ["/x/python", "-m", "cli.main", "sync", "--powiadom", "--jesli-trzeba"])
        self.assertEqual(plist["StartCalendarInterval"], [{"Hour": h, "Minute": 30} for h in (7, 11, 15)])
        self.assertEqual(len(build_plist(19, 0)["StartCalendarInterval"]), 2)   # po północy to już następny dzień

        kawa = ProductDeal(id="k1", leaflet_id="l", store=StoreName.LIDL, name="LAVAZZA Oro 250 g", promo_price=28.99)
        karp = ProductDeal(id="c1", leaflet_id="l", store=StoreName.LIDL, name="Karp płat 100 g", promo_price=1.79,
                           unit="kg", unit_price=17.9, sold_by_weight=True)
        grupa = GroupOffer(id="g1", leaflet_id="l", store=StoreName.BIEDRONKA, title="Wszystkie parówki", mechanic="2+2 gratis")
        statuses = [
            WatchStatus(item=WatchItem(id=1, query="kawa lavazza"), deals=[kawa], new_ids=["k1"]),
            WatchStatus(item=WatchItem(id=2, query="karp"), deals=[karp], new_ids=["c1"]),
            WatchStatus(item=WatchItem(id=3, query="parówki"), group_offers=[grupa], new_ids=["g1"]),
            WatchStatus(item=WatchItem(id=4, query="masło"), deals=[kawa], new_ids=[]),   # nic nowego
        ]
        msg = watch_notification(statuses)
        self.assertEqual(msg.split("\n"), ["3 obserwowane produkty w nowej promocji", "kawa lavazza: Lidl 28,99 zł",
                                           "karp: Lidl 17,90 zł/kg", "parówki: Biedronka 2+2 gratis"])
        self.assertIsNone(watch_notification(statuses[3:]))


class TestTaxonomy(unittest.TestCase):
    """Rodzaj produktu po głównym rzeczowniku nazwy — rozróżnia rzeczy o podobnych nazwach."""

    def test_tricky_names(self):
        from extractor.taxonomy import classify
        from extractor.synonyms import expand_search_terms
        cases = {
            "Woda Zywiec Zdrój różne rodzaje": "napoje", "Piwo Żywiec 0,5l": "alkohol",
            "Woda toaletowa Lucca Cipriano, 100 ml": "kosmetyki", "Napój gaz. tonic Jurajski 1,5l": "napoje",
            "Herbatka grzaniec malinowy Loyd 10x3g": "kawa_herbata", "Grzaniec Galicyjski 0,75l": "alkohol",
            "Jajko Kinder niespodzianka zawieszka 20g": "slodycze", "Zawieszka do WC Domestos": "chemia",
            "Orzechy ziemne Felix prażone": "slodycze", "Filety śledziowe w oleju": "ryby_przetw",
            "Kurczak w sos kurko z kasz bulg Voila!": "dania",
        }
        for name, kind in cases.items():
            self.assertEqual(classify(name), kind, name)
        self.assertNotIn("woda", expand_search_terms("wodka"))       # wódka i woda mają wspólny rdzeń 'wod'

    def test_kinds(self):
        from extractor.taxonomy import classify
        cases = {
            "schab": "mieso",
            "RZEŹNIK Schab wieprzowy bez kości 1 kg": "mieso",
            "Schab lub szynka wędzone Kraina Wędlin": "wedliny",
            "Wieprzowina SKIBA Schab nadziewany śliwkami 1 kg": "dania",
            "jajka": "jaja",
            "Jajko Kinder niespodzianka": "slodycze",
            "Makaron 2 jaj. łazanki Abak 500g": "sypkie",
            "Majonez klasyczny z żółtkami jaj": "przetwory",
            "parówki": "wedliny",
            "SILVERCREST Mop parowy 2 w 1, 1500 W": "dom",
            "Nuggetsy z kurczaka panierowane": "dania",
            "Filet z mintaja bez skóry": "ryby",
            "Łosoś wędzony na zimno": "ryby_przetw",
            "MUTTI Pomidory polpa lub pelati 400 g": "przetwory",
            "Bułka z żółtym serem, 70 g": "pieczywo",
            "Ekspres do kawy Delta Q": "dom",
            "Karma dla kota mokra z królikiem": "zwierzeta",
            "Masło klarowane Mleczna Dolina": "tluszcze",
            "Żywiec Jasne Pełne, 12 x 500 ml": "alkohol",
            # słowo z innej kategorii ukryte w środku: parboiLED, kLINEK, BALONowa
            "Ryż parboiled Kupiec 4x100g": "sypkie",
            "Twaróg półtłusty klinek": "nabial",
            "Napój bezalkoholowy Hellena guma balonowa": "napoje",
            "KITKAT Figurka Mikołaja, mała 17 g": "slodycze",
            "Łopatka do ciasta": "dom",
            "Łopatka wieprzowa bez kości": "mieso",
            "Tatar z łososia": "ryby_przetw",
            "Zimny ogień w kształcie serca w blistrze": "dom",
            "Mini pralinki, karmelki baileys, guinness 102 g": "slodycze",
            "Kalendarz biurkowy 2027": "dom",
        }
        for name, kind in cases.items():
            self.assertEqual(classify(name), kind, name)


class TestSync(unittest.TestCase):
    def test_sync_replaces_store_data_and_keeps_it_on_failure(self):
        from scrapers.base import BaseScraper
        from models import Leaflet

        class FakeScraper(BaseScraper):
            def __init__(self, names):
                super().__init__(StoreName.DINO)
                self.names = names

            def fetch_leaflets(self):
                return [Leaflet(id="dino_x", store=StoreName.DINO, title="x", source_url="")]

            def fetch_deals_for_leaflet(self, leaflet):
                return [ProductDeal(id=f"d{i}", leaflet_id=leaflet.id, store=StoreName.DINO, name=n,
                                    normalized_name=strip_accents(n), promo_price=1.0)
                        for i, n in enumerate(self.names)]

        db_path = Path(tempfile.gettempdir()) / f"test_gazetki_sync_{os.getpid()}.db"
        db_path.unlink(missing_ok=True)
        db = Database(db_path=db_path)
        try:
            ScraperManager(db=db, scrapers={StoreName.DINO: FakeScraper(["Masło", "Mleko"])}).sync_all()
            ScraperManager(db=db, scrapers={StoreName.DINO: FakeScraper(["Chleb"])}).sync_all()
            self.assertEqual([d.name for d in db.get_deals_by_store(StoreName.DINO)], ["Chleb"])
            res = ScraperManager(db=db, scrapers={StoreName.DINO: FakeScraper([])}).sync_all()
            self.assertIn("nie odczytano z niej żadnej oferty", res["Dino"]["warnings"][0])
            self.assertEqual(len(db.get_deals_by_store(StoreName.DINO)), 1)
        finally:
            db_path.unlink(missing_ok=True)


class TestNewStores(unittest.TestCase):
    """Aldi, Netto, Stokrotka i POLOmarket — parsowanie bez sieci."""

    def test_netto_offer_from_api(self):
        from models import Leaflet
        from scrapers.netto import offer_to_raw, _local_date
        leaflet = Leaflet(id="netto_x", store=StoreName.NETTO, title="t", source_url="u")
        raw = offer_to_raw({
            "id": "abc", "heading": "Serek kremowy Apetina Arla**", "catalog_page": 12,
            "description": "CENA ZA 1 SZT. PRZY ZAKUPIE 2 SZT.\n125 g",
            "pricing": {"price": 3.99, "pre_price": 5.69},
            "quantity": {"unit": {"symbol": "g"}, "size": {"from": 125, "to": 125}, "pieces": {"min": 2}},
            "run_from": "2026-12-19T23:00:00+0000", "run_till": "2026-12-23T22:59:59+0000",
        }, leaflet)
        self.assertEqual(raw["name"], "Serek kremowy Apetina Arla 125 g")
        self.assertEqual(raw["regular_price"], 5.69)
        self.assertEqual(raw["conditions"], "przy zakupie 2 szt.")
        self.assertEqual(str(raw["valid_from"]), "2026-12-20")    # czas polski, nie UTC
        self.assertEqual(str(_local_date("2026-12-23T22:59:59+0000")), "2026-12-23")

    def test_netto_drink_kind_from_description(self):
        from scrapers.netto import with_kind
        self.assertEqual(with_kind("Żubrówka Biała", "Polska / Wódka czysta / 40%"), "Wódka Żubrówka Biała")
        self.assertEqual(with_kind("Talamanca", "Hiszpania / półwytrawne / 750 ml"), "Wino Talamanca")
        self.assertEqual(with_kind("Mleko UHT", "1 l"), "Mleko UHT")

    def test_aldi_leaflet_config(self):
        from scrapers.aldi import page_texts, viewer_pages, week_range
        start, end = week_range(2026, 52, "mo")
        self.assertEqual((str(start), str(end)), ("2026-12-21", "2026-12-27"))
        html = ('{"aws":{"url":"https://cdn.ipaper.io/P/","policy":"token=abc"},"pages":[1,2,3],'
                '"pageTexts":["MILSANI Ser Gouda","Kiełbasa śląska"], "x": 1')
        self.assertEqual(viewer_pages(html)[1], "https://cdn.ipaper.io/P/Pages/2/Zoom.jpg?token=abc")
        self.assertEqual(page_texts(html), ["MILSANI Ser Gouda", "Kiełbasa śląska"])

    def test_text_layer_fixes_ocr_letters(self):
        from extractor.ocr_fix import fix_with_reference, reference_vocab
        deal = ProductDeal(id="a", leaflet_id="l", store=StoreName.ALDI, name="MORLINY Kietbasa Satatka", promo_price=5)
        vocab = reference_vocab(["MORLINY Kiełbasa śląska", "Sałatka warzywna"])
        self.assertEqual(fix_with_reference([deal], vocab)[0].name, "MORLINY Kiełbasa Sałatka")

    def test_stokrotka_and_polomarket_dates(self):
        from datetime import date
        from scrapers.polomarket import CARD_RE, page_count, parse_dates
        from scrapers.stokrotka import parse_validity
        self.assertEqual(parse_validity("Obowiązuje\n od 21.12.2026 do 28.12.2026."), (date(2026, 12, 21), date(2026, 12, 28)))
        self.assertEqual(parse_dates("28.12 - 03.01", date(2026, 12, 21)), (date(2026, 12, 28), date(2027, 1, 3)))
        self.assertEqual(page_count('<a href="./2/"></a><a href="./92/"></a>'), 92)
        card = ('<a href="/gazetka/1?path=https%3A%2F%2Fgazetki.polomarket.pl%2Fgazetki%2Foferta%2F" class="card">'
                '<div class="card__title" x>Gazetka POLOmarket</div> <div class="card__description" x>16.12 - 23.12</div></a>')
        self.assertEqual(CARD_RE.findall(card)[0][1:], ("Gazetka POLOmarket", "16.12 - 23.12"))

    def test_leaflet_text_rules(self):
        from extractor.leaflet_parser import DATE_RANGE_RE, detect_offer_conditions
        from extractor.parser import looks_like_junk, trim_after_size
        self.assertTrue(DATE_RANGE_RE.search("pon. 21.12 – śr. 23.12"))
        # "Przy zakupie 1 szt." to cena bez promocji — liczy się "przy zakupie 2"
        self.assertIn("przy zakupie 2 szt.", detect_offer_conditions(
            "Cena przy zakupie 1 szt. - 41,69 zł Cena za szt. przy zakupie 2 szt. - 32,99 zł", "Dino"))
        self.assertTrue(looks_like_junk("puszka 0,5 l"))
        self.assertEqual(trim_after_size("SER CAMEMBERT 120 g; Lactalis; różne rodzaje"), "SER CAMEMBERT 120 g")

    def test_min_quantity_reads_min_prefix(self):
        from agent.deal_hunter import min_quantity
        deal = ProductDeal(id="a", leaflet_id="l", store=StoreName.LIDL, name="Jogurt 150 g", promo_price=2,
                           conditions="przy zakupie min. 3 sztuk")
        self.assertEqual(min_quantity(deal), 3)


if __name__ == "__main__":
    unittest.main()

