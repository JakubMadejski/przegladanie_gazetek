"""Pobieranie gazetek bez sieci: ponowienia, pominięte gazetki, daty ze stron i niepełny sync."""
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import httpx

from db.database import Database
from extractor.ocr import OcrLine, OcrPage
from models import Leaflet, ProductDeal, StoreName
from scrapers import common
from scrapers.base import BaseScraper
from scrapers.carry_over import carry_over
from scrapers.common import LeafletGone, ScraperError, get_text, ocr_leaflet
from scrapers.manager import ScraperManager

TODAY = date.today()
TOMORROW, YESTERDAY = TODAY + timedelta(days=1), TODAY - timedelta(days=1)
STORE = StoreName.LIDL


def client_for(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def leaflet(id="l1", store=STORE, valid_to=TOMORROW, **kw) -> Leaflet:
    return Leaflet(id=id, store=store, title=f"Gazetka {id}", source_url="", valid_to=valid_to, **kw)


def deal(name, price=1.0, leaflet_id="l1", valid_to=TOMORROW, page=1, store=STORE) -> ProductDeal:
    return ProductDeal(id=f"{leaflet_id}_{name}_{price}", leaflet_id=leaflet_id, store=store, name=name,
                       promo_price=price, valid_to=valid_to, page_number=page)


def page_of(*lines) -> OcrPage:
    """Strona 1000x1000 z linii (tekst, x, y)."""
    return OcrPage(1000, 1000, [OcrLine(x, y, 10 * len(t), 20, t, 1.0) for t, x, y in lines])


class NoSleep(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(common.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)


class TestRetry(NoSleep):
    def answers(self, *answers):
        self.calls = 0

        def handler(request):
            answer = answers[min(self.calls, len(answers) - 1)]
            self.calls += 1
            if isinstance(answer, Exception):
                raise answer
            return answer
        return client_for(handler)

    def test_timeout_and_5xx_are_retried_with_growing_pause(self):
        c = self.answers(httpx.ReadTimeout("[Errno 60] Operation timed out"), httpx.Response(503), httpx.Response(200, text="ok"))
        self.assertEqual(get_text(c, "https://x/"), "ok")
        waits = [call.args[0] for call in self.sleep.call_args_list]
        self.assertEqual(len(waits), 2)
        self.assertGreater(waits[1], waits[0])

    def test_refusal_and_missing_page_are_not_retried(self):
        for status, error in ((403, ScraperError), (404, LeafletGone)):
            c = self.answers(httpx.Response(status))
            with self.assertRaises(error):
                get_text(c, "https://x/")
            self.assertEqual(self.calls, 1, status)

    def test_gives_up_and_respects_long_retry_after(self):
        c = self.answers(httpx.ConnectError("brak sieci"))
        with self.assertRaises(ScraperError):
            get_text(c, "https://x/")
        self.assertEqual(self.calls, common.RETRIES + 1)
        c = self.answers(httpx.Response(429, headers={"retry-after": "3600"}))
        with self.assertRaises(ScraperError):
            get_text(c, "https://x/")
        self.assertEqual(self.calls, 1)


class TestPages(NoSleep):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, value in (("LEAFLETS_DIR", Path(tmp.name)), ("page_offers", self.fake_page)):
            p = mock.patch.object(common, target, value)
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def fake_page(path, leaflet, number):
        return [{"name": f"Masło numer {number}", "promo_price": 5.0, "page_number": number}]

    def test_missed_page_is_tried_again_and_then_reported(self):
        failures = {"2": 3, "3": 99}   # strona 2 wraca za drugim podejściem, strona 3 nigdy

        def handler(request):
            n = request.url.path[1:-4]
            if failures.get(n, 0) > 0:
                failures[n] -= 1
                raise httpx.ReadTimeout("timeout")
            return httpx.Response(200, content=b"img")
        l = leaflet(pages_count=3)
        with self.assertLogs("scrapers.common", "WARNING"):
            deals = ocr_leaflet(client_for(handler), l, [(n, f"https://x/{n}.jpg") for n in (1, 2, 3)])
        self.assertEqual([d.page_number for d in deals], [1, 2])
        self.assertEqual(l.missing_pages, [3])

    def test_dead_server_is_not_hammered(self):
        calls = []

        def handler(request):
            calls.append(request.url.path)
            raise httpx.ConnectError("brak sieci")
        l = leaflet()
        with self.assertLogs("scrapers.common", "WARNING"):
            ocr_leaflet(client_for(handler), l, [(n, f"https://x/{n}.jpg") for n in range(1, 61)])
        self.assertEqual(len(l.missing_pages), 60)
        self.assertEqual(len(calls), common.MAX_FAILED_IN_ROW * (common.RETRIES + 1))


class TestSkippedLeaflets(NoSleep):
    """Każda gazetka z listy sklepu jest pobrana albo pokazana z powodem pominięcia."""

    def run_scraper(self, module, scraper, handler):
        with mock.patch.object(module, "http_client", lambda: client_for(handler)):
            return scraper.fetch_leaflets()

    def test_biedronka(self):
        from scrapers import biedronka
        day = f"{TODAY:%-d-%-m}"
        links = {"ok1": f"codziennie-niskie-ceny-p-oferta-od-{day}", "gone": f"festiwal-wdlin-oferta-od-{day}",
                 "bad": f"swieta-oferta-od-{day}", "hity": f"hity-i-inspiracje-oferta-od-{day}", "biek": f"biek-od-{day}"}
        listing = "".join(f'<a href="/pl/press,id,{i},title,{s}">' for i, s in links.items())

        def handler(request):
            path = str(request.url)
            if "leaflet-api" in path:
                return httpx.Response(200, json={"images_desktop": [{"page": 0, "images": ["", "https://x/1.png"]}]})
            if "id,ok1," in path:
                return httpx.Response(200, text='galleryLeaflet.init("50156f57-eff2-4d43-a2ce-2bba51632bee")')
            if "id,bad," in path:
                return httpx.Response(200, text="nowy wygląd strony")
            return httpx.Response(200, text=listing)   # lista; tak samo wygląda adres zdjętej gazetki
        s = biedronka.BiedronkaScraper()
        got = self.run_scraper(biedronka, s, handler)
        self.assertEqual([l.id for l in got], ["biedronka_ok1"])
        self.assertEqual(s.skipped[links["gone"]], "sklep już ją zdjął")
        self.assertIn(links["hity"], s.skipped)
        self.assertIn(links["biek"], s.skipped)
        self.assertEqual(s.failed_ids, {"biedronka_bad"})
        self.assertIn(links["bad"], s.problems[0])

    def test_biedronka_leaflet_lasting_over_a_week(self):
        from scrapers.biedronka import skip_reason
        self.assertIsNone(skip_reason("codziennie-niskie-ceny-p-oferta-od-22-12", date(2026, 12, 30)))
        self.assertIn("stara", skip_reason("codziennie-niskie-ceny-p-oferta-od-1-12", date(2026, 12, 30)))

    def test_lidl_food_by_page_descriptions(self):
        from scrapers.lidl import not_food_reason
        tools = {"name": "Katalog", "pages": [{"altText": "Oferta na wiertarkę udarową Parkside z obniżką ceny."},
                                              {"altText": "Prezentacja 64-strzałowej baterii fajerwerków."}]}
        food = {"name": "Rewolucja cenowa!", "pages": [{"altText": "Promocja na ser Gouda w plastrach marki Pilos."},
                                                       {"altText": "Promocja na mąkę pszenną, makaron i ryż."}]}
        compare = {"name": "Taniej", "pages": [{"altText": "Porównanie cen makaronu spaghetti w Lidl i Biedronka."}]}
        self.assertIsNone(not_food_reason({"name": "Gazetka", "pages": []}))
        self.assertIsNone(not_food_reason(food))
        self.assertIn("nie spożywcza", not_food_reason(tools))
        self.assertIsNotNone(not_food_reason(compare))
        self.assertIsNone(not_food_reason({"name": "Nowa", "pages": [{}]}))   # bez opisów rozstrzygną oferty
        self.assertIsNone(not_food_reason({**food, "name": "Lidl gazetka 04-01", "pages": food["pages"] + tools["pages"] * 9}))

    def test_aldi_non_food_and_polomarket_catalogs(self):
        from scrapers import aldi, polomarket
        year, week, _ = TODAY.isocalendar()
        base = "https://www.aldi.pl/gazetki/"
        html = (f'<a href="{base}{year}_cw{week}_mo_promotion_26k52g01.html"></a>'
                f'<a href="{base}{year}_cw{week}_we_promotion_non-food_26k53g02.html"></a>')

        def handler(request):
            url = str(request.url)
            if "gazetki.aldi.pl" in url:
                return httpx.Response(200, text='"aws":{"url":"https://cdn/","policy":"p"},"pages":[1,2]')
            if "promotion_26k52g01" in url:
                return httpx.Response(200, text="https://gazetki.aldi.pl/2026/kw52/2026_cw52_mo_promotion_x/")
            return httpx.Response(200, text=html)
        s = aldi.AldiScraper()
        self.assertEqual([l.pages_count for l in self.run_scraper(aldi, s, handler)], [2])
        self.assertEqual(list(s.skipped), [f"{year}_cw{week}_we_promotion_non-food_26k53g02"])
        self.assertEqual(polomarket.CATALOG_RE.findall(
            '{id:1369,catalogType:"leaflet",name:"Gazetka",image:"a"},{id:1368,catalogType:ab,name:"Frikasy katalog",'),
            ["Frikasy katalog"])


class TestPrintedDates(unittest.TestCase):
    def test_stokrotka_sections_and_badges(self):
        from extractor.leaflet_dates import dates_for_boxes
        page = page_of(("Od poniedziałku do środy • 21-23.12", 300, 40), ("Tylko w poniedziałek • 28.12", 300, 500),
                       ("TYLKO W DNIACI-", 700, 700), ("29.12-4.01", 700, 722))
        boxes = [tuple(int(v * 1000) for v in box) for box in (
            (0.05, 0.10, 0.35, 0.30), (0.05, 0.55, 0.35, 0.75), (0.65, 0.75, 0.95, 0.90))]     # cytryny, masło, pinsa
        self.assertEqual([(str(start), str(end)) for start, end in dates_for_boxes(page, boxes, date(2026, 12, 21))], [
            ("2026-12-21", "2026-12-23"), ("2026-12-28", "2026-12-28"), ("2026-12-29", "2027-01-04")])

    def test_biedronka_cover_dates(self):
        from scrapers.printed_dates import page_dates, typical_dates
        l = leaflet(store=StoreName.BIEDRONKA, valid_from=date(2026, 12, 22), valid_to=date(2026, 12, 28))
        short, long = (date(2026, 12, 22), date(2026, 12, 23)), (date(2026, 12, 22), date(2026, 12, 30))
        self.assertEqual(page_dates(page_of(("OFERTA", 0, 0), ("OD 22.12 DO 23.12", 0, 30)), l), short)
        self.assertIsNone(page_dates(page_of(("Wesołych Świąt", 0, 0)), l))
        self.assertEqual(typical_dates([short, None, long, short]), short)
        # Aldi: "od poniedziałku 21.12" bez końca = do wyczerpania zapasów, czyli przez całą gazetkę
        a = leaflet(store=StoreName.ALDI, valid_from=date(2026, 12, 21), valid_to=date(2026, 12, 27))
        self.assertEqual(page_dates(page_of(("od poniedziałku 21.12", 0, 0)), a), (a.valid_from, a.valid_to))


class TestCarryOver(unittest.TestCase):
    def keep(self, old_leaflets, old_deals, new_leaflets=(), new_deals=(), failed=()):
        return carry_over(old_leaflets, old_deals, new_leaflets, new_deals, set(failed), TODAY)

    def test_only_missing_pages_and_only_valid_offers(self):
        old = [deal("Masło", page=1), deal("Mleko", page=2), deal("Chleb", page=2, valid_to=YESTERDAY)]
        kept = self.keep([leaflet()], old, [leaflet(missing_pages=[2])], [deal("Masło nowe", page=1)])
        self.assertEqual([d.name for d in kept.deals], ["Mleko"])
        self.assertEqual(kept.leaflets, [])   # gazetka jest w nowym sync
        self.assertEqual(len(kept.warnings), 1)

    def test_failed_leaflet_is_kept_whole(self):
        kept = self.keep([leaflet(scraped_at="2020-01-01")], [deal("Masło")], failed=["l1"])
        self.assertEqual(([d.name for d in kept.deals], [l.id for l in kept.leaflets]), (["Masło"], ["l1"]))

    def test_withdrawn_leaflet_stays_briefly_and_not_when_replaced(self):
        def seen(days):
            return leaflet(scraped_at=(TODAY - timedelta(days=days)).isoformat())
        self.assertEqual(len(self.keep([seen(1)], [deal("Masło")]).deals), 1)
        self.assertEqual(self.keep([seen(3)], [deal("Masło")]).deals, [])
        old = [deal("Masło"), deal("Mleko"), deal("Chleb", 2.0)]
        new = [deal("Masło", leaflet_id="l2"), deal("Mleko", leaflet_id="l2"), deal("Chleb", 3.0, leaflet_id="l2")]
        self.assertEqual(self.keep([seen(1)], old, [leaflet("l2")], new).deals, [])

    def test_leaflet_read_much_worse_than_before(self):
        old = [deal(f"Produkt {i}", i + 1.0) for i in range(30)]
        kept = self.keep([leaflet()], old, [leaflet()], old[:5])
        self.assertEqual(len(kept.deals), 25)
        self.assertTrue(kept.warnings)
        self.assertEqual(self.keep([leaflet()], old, [leaflet()], old[:20]).deals, [])


class FakeScraper(BaseScraper):
    def __init__(self, result):
        super().__init__(STORE)
        self.result = result

    def fetch_leaflets(self):
        if isinstance(self.result, Exception):
            raise self.result
        return [l for l, _ in self.result]

    def fetch_deals_for_leaflet(self, l):
        deals = next(d for x, d in self.result if x is l)
        if isinstance(deals, Exception):
            raise deals
        return deals


class TestSyncResult(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(db_path=Path(tmp.name) / "t.db")

    def sync(self, result):
        return ScraperManager(db=self.db, scrapers={STORE: FakeScraper(result)}).sync_all([STORE])[STORE.value]

    def names(self):
        return sorted(d.name for d in self.db.get_deals_by_store(STORE))

    def test_one_broken_leaflet_does_not_stop_the_store(self):
        self.sync([(leaflet("a"), [deal("Masło", leaflet_id="a")]), (leaflet("b"), [deal("Mleko", leaflet_id="b")])])
        res = self.sync([(leaflet("a"), [deal("Chleb", leaflet_id="a")]), (leaflet("b"), ScraperError("HTTP 500"))])
        self.assertEqual(self.names(), ["Chleb", "Mleko"])
        self.assertIn("HTTP 500", res["warnings"][0])

    def test_expired_offers_disappear_when_sync_keeps_failing(self):
        self.db.replace_store_data(STORE, [leaflet("a", valid_to=YESTERDAY), leaflet("b")],
                                   [deal("Masło", leaflet_id="a", valid_to=YESTERDAY), deal("Mleko", leaflet_id="b")])
        # Zanim sync cokolwiek posprząta, minionej oferty i tak nie widać
        self.assertEqual(self.db.search_deals("masło"), [])
        self.assertEqual(self.db.get_suggestions("masło"), [])
        self.assertEqual(self.db.get_stats()["store_counts"], {STORE.value: 1})
        with self.assertLogs("scrapers.manager", "WARNING"):
            res = self.sync(ScraperError("brak sieci"))
        self.assertIn("error", res)
        self.assertEqual(self.names(), ["Mleko"])
        self.assertEqual([l.id for l in self.db.get_leaflets(STORE)], ["b"])

    def test_notes_explain_a_legitimate_drop(self):
        self.db.replace_store_data(STORE, [leaflet("a", valid_to=YESTERDAY)],
                                   [deal(f"P{i}", i + 1.0, "a", YESTERDAY) for i in range(30)])
        later = deal("Mleko", leaflet_id="b")
        later.valid_from = TOMORROW
        res = self.sync([(leaflet("b"), [later])])
        self.assertEqual(res["warnings"], [])
        self.assertIn("30", res["notes"][0])
        self.assertIn(f"{TOMORROW:%d.%m}", res["notes"][1])

    def test_cli_shows_incomplete_store(self):
        import cli.sync_cmd as cli
        results = {STORE: {"leaflets": 1, "deals": 2, "warnings": ["nie pobrano stron 34 z 47"], "notes": [],
                           "skipped": {"home-od-5-12": "przemysłówka", "home-od-12-12": "przemysłówka"}}}

        class FakeManager:
            def __init__(self, db):
                pass
            scrapers = {STORE: None}

            def sync_all(self, stores, on_result, patient):
                for store, res in results.items():
                    on_result(store, res)
                return {s.value: r for s, r in results.items()}
        with mock.patch.object(cli, "ScraperManager", FakeManager), cli.console.capture() as out:
            cli.handle_sync([], self.db)
        text = out.get()
        self.assertIn("możliwe braki: nie pobrano stron 34 z 47", text)
        self.assertIn("pominięte — przemysłówka: home-od-5-12, home-od-12-12", text)
        self.assertIn("Dane mogą być niepełne: Lidl", text)


class TestPrunePdfPages(unittest.TestCase):
    def test_other_versions_of_pdf_pages_are_removed(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from models import Leaflet, StoreName
        from scrapers import common
        leaflet = Leaflet(id="x_1", store=StoreName.STOKROTKA, title="t", source_url="x")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(common, "LEAFLETS_DIR", Path(tmp)):
            folder = common.leaflet_dir(leaflet)
            folder.mkdir(parents=True)
            for name in ("page-001-aaaaaaaa.jpg", "page-001-aaaaaaaa.jpg.ocr.json", "page-001-pdf.jpg",
                         "page-001-pdf.jpg.ocr.json", "page-002-aaaaaaaa.jpg", "gazetka.pdf"):
                (folder / name).write_text("x")
            common.prune_pages(leaflet, {1: 0}, [folder / "page-001-pdf.jpg"])
            self.assertEqual({f.name for f in folder.iterdir()},
                             {"page-001-pdf.jpg", "page-001-pdf.jpg.ocr.json", "gazetka.pdf"})


if __name__ == "__main__":
    unittest.main()
