"""Pobieranie gazetek, gdy coś idzie nie tak: bez sieci (podstawione strony sklepów), z prawdziwą bazą w katalogu tymczasowym."""
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

import httpx

from db import sync_log
from db.database import Database
from db.lock import SyncLock
from db.problems import SyncBusy
from models import Leaflet, ProductDeal, StoreName, UserSettings
from scrapers import common
from scrapers.base import BaseScraper
from scrapers.common import OFFLINE, ScraperError, date_in_slug, dedupe, explain, folder_name
from scrapers.manager import ScraperManager, live_scrapers, merge_repeats

TODAY = date.today()
LIDL, DINO = StoreName.LIDL, StoreName.DINO


def days(n: int) -> date:
    return TODAY + timedelta(days=n)


def offer(name, price=4.99, start=0, end=5, leaflet_id="a", store=LIDL, conditions=None) -> ProductDeal:
    return ProductDeal(id=f"{leaflet_id}-{name}-{price}", leaflet_id=leaflet_id, store=store, name=name, promo_price=price,
                       valid_from=days(start), valid_to=days(end), conditions=conditions, page_number=1)


class Shop(BaseScraper):
    """Sklep z gotowymi gazetkami: {id: [oferty] albo błąd}; sam błąd = nie działa cała strona."""
    def __init__(self, leaflets, store=LIDL):
        super().__init__(store)
        self.leaflets = leaflets

    def fetch_leaflets(self):
        if isinstance(self.leaflets, Exception):
            raise self.leaflets
        return [Leaflet(id=i, store=self.store, title=f"Gazetka {i}", source_url="", valid_to=days(5)) for i in self.leaflets]

    def fetch_deals_for_leaflet(self, l):
        if isinstance(self.leaflets[l.id], BaseException):
            raise self.leaflets[l.id]
        return self.leaflets[l.id]


class SyncCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "gazetki.db")

    def sync(self, leaflets, store=LIDL):
        import logging
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        return ScraperManager(self.db, {store: Shop(leaflets, store)}).sync_all([store])[store.value]

    def state(self, store=LIDL, **kw):
        return next(s for s in sync_log.health(self.db, **kw)["stores"] if s["name"] == store.value)

    def names(self):
        return sorted(d.name for d in self.db.get_all_deals())


class TestSilentFailures(SyncCase):
    def test_changed_page_is_reported_and_old_offers_stay(self):
        self.sync({"a": [offer("Masło")]})
        res = self.sync(KeyError("flyer"))
        self.assertEqual(res["error"], "strona sklepu wygląda inaczej niż dotąd i nie umiemy jej odczytać")
        self.assertIn("flyer", res["detail"])
        self.assertEqual(self.names(), ["Masło"])
        self.assertEqual((self.state()["state"], self.state()["problem"]), ("failed", res["error"]))

    def test_leaflet_without_offers_is_a_failure(self):
        self.sync({"a": [offer("Masło")]})
        res = self.sync({"a": []})
        self.assertIn("nie odczytano z niej żadnej oferty", res["warnings"][0])
        self.assertEqual(self.names(), ["Masło"])
        self.assertEqual(self.state()["state"], "failed")

    def test_shop_that_hides_all_leaflets_is_reported(self):
        self.sync({"a": [offer("Masło")]})
        self.assertIn("żadnej nowej gazetki", " ".join(self.sync({})["warnings"]))

    def test_far_fewer_offers_than_usual(self):
        for i in range(4):   # poprzednie dni; stare oferty już się skończyły, więc spadku nie widać inaczej
            sync_log.record(self.db, LIDL, ok=True, offers=200 + i, now=datetime.now() - timedelta(days=5 - i))
        self.assertIn("mało ofert: 1, zwykle ok. 2", self.sync({"a": [offer("Masło")]})["warnings"][0])

    def test_impossible_dates(self):
        res = self.sync({"a": [offer("Masło"), offer("Odwrotnie", start=5, end=1), offer("Za rok", start=360, end=366)]})
        self.assertEqual(self.names(), ["Masło"])
        self.assertIn("niemożliwymi datami: 2", res["warnings"][0])

    def test_same_leaflet_listed_twice(self):
        shop = Shop({"a": [offer("Masło")]})
        shop.fetch_leaflets = lambda: Shop.fetch_leaflets(shop) * 2
        leaflets, deals = shop.sync_all()
        self.assertEqual((len(leaflets), len(deals)), (1, 1))
        self.assertIn("drugi raz", shop.skipped["Gazetka a"])

    def test_unknown_leaflet_stays_only_with_food(self):
        class Unsure(Shop):
            def fetch_leaflets(self):
                self.unsure_ids |= {"jedzenie", "narzedzia"}
                return super().fetch_leaflets()
        shop = Unsure({"jedzenie": [offer("Masło"), offer("Chleb")], "narzedzia": [offer("Wiertarka udarowa"), offer("Koc 150x200")]})
        with mock.patch("scrapers.base.classify", lambda name: "dom" if name[0] in "WK" else "nabial"):
            leaflets, _ = shop.sync_all()
        self.assertEqual([l.id for l in leaflets], ["jedzenie"])
        self.assertIn("nie spożywcza", shop.skipped["Gazetka narzedzia"])


class TestTwoWeeks(SyncCase):
    """Gazetka na ten tydzień i już opublikowana na następny."""

    def test_same_price_in_both_weeks_is_valid_all_the_time(self):
        now, nxt = offer("Masło", start=-2, end=3), offer("Masło", start=4, end=10, leaflet_id="b")
        for pair in ([now, nxt], [nxt, now]):
            self.sync({"a": [d for d in pair if d.leaflet_id == "a"], "b": [d for d in pair if d.leaflet_id == "b"]})
            [d] = self.db.get_all_deals()
            self.assertEqual((d.valid_from, d.valid_to), (days(-2), days(10)))

    def test_gap_or_other_condition_means_two_offers(self):
        self.sync({"a": [offer("Masło", end=1)], "b": [offer("Masło", start=4, end=10, leaflet_id="b")]})
        self.assertEqual(self.names(), ["Masło", "Masło"])
        card = offer("Masło", start=6, end=12, leaflet_id="b", conditions="z kartą Lidl Plus")
        self.assertEqual(len(dedupe([offer("Masło"), card])), 2)

    def test_misread_name_does_not_lose_this_week(self):
        from collections import Counter
        a, b = offer("Masło ekstra", start=0, end=5), offer("Maslo ekstra", start=6, end=12, leaflet_id="b")
        [d] = merge_repeats([a, b], Counter())
        self.assertEqual((d.valid_from, d.valid_to), (days(0), days(12)))
        later = offer("Mosło ekstra", start=9, end=12, leaflet_id="b")
        self.assertEqual(len(merge_repeats([a, later], Counter())), 2)

    def test_size_given_only_in_one_leaflet_is_still_one_offer(self):
        from collections import Counter
        def priced(name, per_kg, **kw):
            return offer(name, **kw).model_copy(update={"unit": "kg", "unit_price": per_kg})
        short, full = priced("Żelki Bebeto", 29.97, start=0, end=9), priced("Żelki Bebeto 400 g", 29.97, start=5, end=9, leaflet_id="b")
        for pair in ([short, full], [full, short]):
            [d] = merge_repeats(pair, Counter())
            self.assertEqual((d.name, d.valid_from), ("Żelki Bebeto 400 g", days(0)))
        for other in (priced("Żelki Bebeto 200 g", 59.94, leaflet_id="b"), offer("Żelki Bebeto 200 g", leaflet_id="b")):
            self.assertEqual(len(merge_repeats([short, other], Counter())), 2)

    def test_cover_and_section_of_one_leaflet_are_one_offer(self):
        cover, section = offer("Masło", start=0, end=6), offer("Masło", start=3, end=6, conditions="limit 3 szt.")
        [d] = dedupe([cover, section])
        self.assertEqual((d.valid_from, d.conditions), (days(3), "limit 3 szt."))


class TestInterruptions(SyncCase):
    def real_manager(self, shop):
        """Jak przy prawdziwym pobieraniu (kopia bazy, internet), tylko bez sieci, obrazów i kasowania plików."""
        sm = ScraperManager(self.db, {LIDL: shop})
        sm.prune_files = True
        for target in ("add_thumbs", "prune_leaflet_files"):
            p = mock.patch(f"scrapers.manager.{target}")
            p.start()
            self.addCleanup(p.stop)
        return sm

    def test_no_internet_leaves_everything_as_it_was(self):
        self.sync({"a": [offer("Masło")]})
        shop = Shop({})
        shop.fetch_leaflets = mock.Mock()
        with mock.patch.object(common, "online", return_value=False):
            res = self.real_manager(shop).sync_all([LIDL])
        self.assertEqual(res["Lidl"]["error"], OFFLINE)
        shop.fetch_leaflets.assert_not_called()
        self.assertEqual(self.names(), ["Masło"])
        self.assertEqual(self.state()["problem"], OFFLINE)

    def test_background_sync_waits_for_wifi_after_wake(self):
        with mock.patch.object(common, "online", side_effect=[False, False, True]), mock.patch.object(common.time, "sleep") as nap:
            self.assertTrue(common.wait_online(patient=True))
        self.assertEqual(nap.call_count, 2)
        with mock.patch.object(common, "online", return_value=False), mock.patch.object(common.time, "sleep"):
            self.assertFalse(common.wait_online(patient=True))

    def test_backup_is_made_before_sync(self):
        from db.backup import list_backups
        self.db.save_list("Co tydzień", "mleko")
        with mock.patch.object(common, "online", return_value=True):
            self.real_manager(Shop({"a": [offer("Masło")]})).sync_all([LIDL])
        self.assertEqual(len(list_backups(self.db.db_path)), 1)
        self.assertEqual(self.names(), ["Masło"])

    def test_no_space_on_disk(self):
        with mock.patch("scrapers.manager.shutil.disk_usage", return_value=mock.Mock(free=50 * 2**20)):
            res = self.real_manager(Shop({})).sync_all([LIDL])
        self.assertIn("tylko 50 MB", res["Lidl"]["error"])

    def test_failed_photos_do_not_cost_the_prices(self):
        sm = self.real_manager(Shop({"a": [offer("Masło")]}))
        with mock.patch.object(common, "online", return_value=True), self.assertLogs("scrapers.manager", "WARNING"), \
                mock.patch("scrapers.manager.add_thumbs", side_effect=ValueError("zły obraz")):
            res = sm.sync_all([LIDL])["Lidl"]
        self.assertEqual(res["warnings"], ["nie udały się zdjęcia produktów"])
        self.assertEqual(self.names(), ["Masło"])

    def test_two_at_once(self):
        with SyncLock(self.db.db_path), self.assertRaises(SyncBusy):
            ScraperManager(self.db, {LIDL: Shop({})}).sync_all([LIDL])

    def test_killed_in_the_middle(self):
        class Killed(BaseException):
            pass
        self.sync({"a": [offer("Masło")]})
        with self.assertRaises(Killed):
            self.sync({"a": Killed()})
        self.assertTrue(sync_log.health(self.db)["interrupted"])
        self.assertEqual(self.names(), ["Masło"])
        self.sync({"a": [offer("Chleb")]})   # blokada nie została po przerwanym
        self.assertFalse(sync_log.health(self.db)["interrupted"])


class TestHealth(SyncCase):
    def test_message_only_when_it_matters(self):
        now = datetime(2026, 12, 28, 9)
        self.assertEqual(sync_log.health(self.db, now)["message"], "Gazetki nie były jeszcze pobrane.")
        for s in sync_log.LIVE_STORES:
            sync_log.record(self.db, s, ok=True, offers=100, now=now - timedelta(days=1))
        self.assertIsNone(sync_log.health(self.db, now)["message"])
        sync_log.record(self.db, LIDL, ok=False, problem="strona sklepu nie działa", now=now)
        self.assertIsNone(sync_log.health(self.db, now)["message"])   # jeden zły poranek to jeszcze nie kłopot
        self.assertEqual(self.state(now=now)["state"], "failed")
        later = now + timedelta(days=2)
        for s in sync_log.LIVE_STORES:
            if s != LIDL:
                sync_log.record(self.db, s, ok=True, offers=100, now=later)
        h = sync_log.health(self.db, later)
        self.assertEqual((h["level"], h["message"]),
                         ("warn", "Bez nowych gazetek: Lidl (od 27.12). Pokazujemy ostatnie znane oferty."))
        self.assertEqual(next(s for s in h["stores"] if s["name"] == "Lidl")["since"][:10], "2026-12-27")
        self.db.save_settings(UserSettings(my_stores=[DINO]))   # do Lidla ten klient nie chodzi
        self.assertIsNone(sync_log.health(self.db, later)["message"])

    def test_nobody_synced_for_days(self):
        now = datetime(2026, 12, 28, 9)
        for s in sync_log.LIVE_STORES:
            sync_log.record(self.db, s, ok=True, offers=100, now=now - timedelta(days=6))
            sync_log.record(self.db, s, ok=False, problem=OFFLINE, now=now)
        self.assertEqual(sync_log.health(self.db, now)["message"], "Gazetki ostatnio pobrano 22.12 (brak połączenia z internetem). "
                                                                   "Nowsze promocje mogą być niewidoczne.")

    def test_retry_covers_failed_and_thin_shops(self):
        now = datetime(2026, 12, 28, 7, 30)
        for s in sync_log.LIVE_STORES:
            sync_log.record(self.db, s, ok=True, offers=100, now=now)
        self.assertEqual(sync_log.to_retry(self.db, now), [])
        sync_log.record(self.db, LIDL, ok=False, problem="x", now=now + timedelta(minutes=1))
        sync_log.record(self.db, DINO, ok=True, problem="mało ofert", now=now)
        self.assertEqual(sync_log.to_retry(self.db, now), [LIDL, DINO])
        self.assertEqual(sync_log.to_retry(self.db, now + timedelta(days=1)), list(sync_log.LIVE_STORES))

    def test_live_stores_match_scrapers(self):
        self.assertEqual(set(live_scrapers()), set(sync_log.LIVE_STORES))


class TestExplain(unittest.TestCase):
    def test_reasons_are_short_and_without_addresses(self):
        url = "https://www.lidl.pl/x?token=1"
        for error, text in ((ScraperError(f"{url} → HTTP 403"), "sklep odmówił pobrania gazetek"),
                            (ScraperError(f"{url} → HTTP 503"), "strona sklepu nie działa"),
                            (ScraperError(f"{url} → timed out"), "brak połączenia ze stroną sklepu"),
                            (ScraperError("Lidl zmienił stronę z gazetkami — nie widać żadnej"),
                             "Lidl zmienił stronę z gazetkami — nie widać żadnej"),
                            (TypeError("NoneType"), "strona sklepu wygląda inaczej niż dotąd i nie umiemy jej odczytać")):
            self.assertEqual(explain(error), text)


class TestPageFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, value in (("LEAFLETS_DIR", Path(tmp.name)), ("PAGE_PAUSE", 0)):
            p = mock.patch.object(common, target, value)
            p.start()
            self.addCleanup(p.stop)
        self.leaflet = Leaflet(id="a", store=LIDL, title="A", source_url="", valid_to=days(3), pages_count=2)

    def read(self, contents, page_offers):
        client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=contents[r.url.path])))
        with mock.patch.object(common, "page_offers", page_offers), self.assertLogs("scrapers.common", "WARNING"):
            return common.ocr_leaflet(client, self.leaflet, [(1, "https://x/1.jpg"), (2, "https://x/2.jpg")])

    def test_error_page_instead_of_picture_is_not_cached(self):
        found = self.read({"/1.jpg": b"\xff\xd8obraz", "/2.jpg": b"<!DOCTYPE html><p>Przerwa techniczna"},
                          lambda path, l, n: [{"name": f"Masło {n}", "promo_price": 5.0, "page_number": n}])
        self.assertEqual((len(found), self.leaflet.missing_pages), (1, [2]))
        self.assertEqual(len(list(common.leaflet_dir(self.leaflet).glob("page-002*"))), 0)

    def test_broken_page_is_downloaded_again(self):
        tries = []

        def page_offers(path, l, n):
            tries.append(n)
            if n == 2 and tries.count(2) == 1:
                raise ValueError("ucięty wynik OCR")
            return [{"name": f"Masło {n}", "promo_price": 5.0, "page_number": n}]
        found = self.read({"/1.jpg": b"\xff\xd8a", "/2.jpg": b"\xff\xd8b"}, page_offers)
        self.assertEqual((len(found), self.leaflet.missing_pages, tries), (2, [], [1, 2, 2]))

    def test_long_ids_do_not_share_a_folder(self):
        base = "biedronka_" + "bardzo-dlugi-adres-gazetki-" * 3
        self.assertNotEqual(folder_name(base + "od-28-12"), folder_name(base + "od-04-01"))
        self.assertEqual(folder_name("lidl_gazetka-21-12-pon-kw52"), "lidl-gazetka-21-12-pon-kw52")


class TestLeafletNames(unittest.TestCase):
    """Nazwy, jakie mogą się pojawić po świętach. Nikt ich jeszcze nie widział, więc reguły mają być wyrozumiałe."""
    DAY = date(2026, 12, 27)

    def test_dates_in_addresses(self):
        for slug, expected in {
            "codziennie-niskie-ceny-p-oferta-od-28-12": date(2026, 12, 28), "od-poniedzialku-28-12": date(2026, 12, 28),
            "gazetka-04-01": date(2027, 1, 4), "lidl-gazetka-04-01": date(2027, 1, 4), "od-28-12-2026": date(2026, 12, 28),
            "gazetka-28-12-3-01": date(2026, 12, 28), "gazetka-52-53-od-28-12": date(2026, 12, 28),
            "rewolucja-cenowa-04012027": date(2027, 1, 4), "od-poniedzialku": None, "gazetka-52-53": None,
        }.items():
            self.assertEqual(date_in_slug(slug, self.DAY), expected, slug)
        self.assertEqual(date_in_slug("oferta-od-28-12", date(2027, 1, 2)), date(2026, 12, 28))

    def test_biedronka(self):
        from scrapers.biedronka import skip_reason
        for slug in ("codziennie-niskie-ceny-p-oferta-od-28-12", "oferta-od-28-12", "od-poniedzialku", "od-poniedzialku-28-12",
                     "gazetka-od-4-01", "gazetka-04-01", "od-czwartku-31-12", "weekendowa-oferta-od-2-01", "promocje-tygodnia",
                     "sylwestrowa-zabawa-oferta-od-28-12", "festiwal-serow-oferta-od-4-01", "tydzien-wloski-od-4-01"):
            self.assertIsNone(skip_reason(slug, self.DAY), slug)
        for slug in ("home-od-28-12", "hity-i-inspiracje-oferta-od-28-12", "magiczna-kraina-zabawek", "biek-od-28-12",
                     "happy-hours-23-12", "nie-do-wyrzucenia-to-good-to-go", "moje-dania-gotowe-z-biedronki",
                     "codziennie-niskie-ceny-p-oferta-od-1-12", "oferta-od-20-01"):
            self.assertIsNotNone(skip_reason(slug, self.DAY), slug)

    def test_lidl(self):
        from scrapers.lidl import not_food_reason
        food = [{"altText": "Promocja na ser Gouda w plastrach marki Pilos."}] * 5
        tools = [{"altText": "Oferta na wiertarkę udarową Parkside z obniżką ceny."}] * 40
        for name in ("Gazetka", "Gazetka od poniedziałku", "Lidl gazetka 04-01", "gazetka 28.12"):
            self.assertIsNone(not_food_reason({"name": name, "pages": food + tools}), name)
            self.assertIsNotNone(not_food_reason({"name": name, "pages": tools}), name)
        self.assertIsNone(not_food_reason({"name": "Oferta od 28.12", "pages": food * 2 + tools}))
        self.assertIsNotNone(not_food_reason({"name": "Gazetka katalog", "pages": food + tools}))

    def test_aldi(self):
        from scrapers import aldi
        self.assertEqual(aldi.week_range(2027, 1, "mo"), (date(2027, 1, 4), date(2027, 1, 10)))
        self.assertEqual(aldi.week_range(2026, 53, "we"), (date(2026, 12, 30), date(2027, 1, 3)))
        self.assertEqual(aldi.week_range(2027, 53, "mo"), (date(2026, 12, 28), date(2027, 1, 3)))
        self.assertEqual(aldi.week_range(2027, 60, "mo"), (None, None))
        year, week, _ = days(7).isocalendar()
        kinds = ("mo_promotion_27k01g01", "mo_promotion-food_27k01g03", "th_weekend_27k01g04", "we_promotion_non-food_27k01g02",
                 "mo_special_27k01g07_ceny-w-dol")
        listing = "".join(f'<a href="/gazetki/{year}_cw{week:02d}_{k}.html?x=1">' for k in kinds)

        def handler(request):
            if "gazetki.aldi.pl" in str(request.url):
                return httpx.Response(200, text='"aws":{"url":"https://cdn/","policy":"p"},"pages":[1,2]')
            if "_cw" in str(request.url):
                return httpx.Response(200, text="https://gazetki.aldi.pl/2027/kw01/x/")
            return httpx.Response(200, text=listing)
        s = aldi.AldiScraper()
        with mock.patch.object(aldi, "http_client", lambda: httpx.Client(transport=httpx.MockTransport(handler))):
            got = s.fetch_leaflets()
        base = f"aldi_{year}_cw{week:02d}"
        self.assertEqual([l.id for l in got], [f"{base}_mo", f"{base}_mo_promotion-food_27k01g03", f"{base}_th"])
        self.assertEqual(s.unsure_ids, {f"{base}_th"})
        self.assertEqual((len(s.skipped), s.problems), (2, []))

    def test_zabka_and_polomarket(self):
        from scrapers import polomarket, zabka
        for text in ("obowiązuje od 30.12.2026 r. do 12.01.2027 r.", "Od dnia 30.12 do dnia 12.01.2027", "od 30.12 – 12.01.2027"):
            self.assertEqual(zabka._validity(text), (date(2026, 12, 30), date(2027, 1, 12)), text)
        self.assertEqual(polomarket.parse_dates("28.12 - 3.01", self.DAY), (date(2026, 12, 28), date(2027, 1, 3)))
        self.assertEqual(polomarket.parse_dates("28.12 - 3.01", date(2027, 1, 2)), (date(2026, 12, 28), date(2027, 1, 3)))
        s = polomarket.PolomarketScraper()
        page = '<a href="/gazetka/1?path=x"><a href="/gazetka/2?path=y">nowy wygląd'
        client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=page)))
        with mock.patch.object(polomarket, "http_client", lambda: client), self.assertRaises(ScraperError):
            s.fetch_leaflets()


if __name__ == "__main__":
    unittest.main()
