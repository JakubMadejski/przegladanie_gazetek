"""Miniaturki: zdjęcie produktu ze strony gazetki (małe sztuczne strony, bez Vision)."""
import io
import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

import scrapers.thumbs as thumbs
from db.database import Database
from extractor.ocr import OcrLine, OcrPage
from extractor.product_photo import GRID, Offer, PagePhotos, _match, words_of
from models import Leaflet, ProductDeal, StoreName

W, H = 800, 1200


def product(im, x, y, w=160, h=200, seed=1):
    """Kolorowy prostokąt "zdjęcia" (szum, bo jednokolorowe pole to metka)."""
    rnd = random.Random(seed)
    noise = Image.new("RGB", (w // 8, h // 8))
    noise.putdata([tuple(rnd.randrange(200) for _ in range(3)) for _ in range(noise.width * noise.height)])
    im.paste(noise.resize((w, h), Image.Resampling.NEAREST), (x, y))


def fake_mask(im):
    """Zamiast Vision: wszystko, co nie jest białe, to przedmiot."""
    white = im.convert("L").point(lambda v: 0 if v > 235 else 1)
    return white.resize((512, 512), Image.Resampling.NEAREST) if white.getbbox() else None


def line(text, x, y, w=120, h=24):
    return OcrLine(x=x, y=y, w=w, h=h, text=text, conf=1.0)


def label(name, price, x, y):
    """Opis pod zdjęciem: nazwa i duża cena."""
    return [line(name, x, y), line(price, x, y + 30, 90, 40)]


def offer(key, name, x, y, pin=None):
    k = GRID / W
    return Offer(key, name, (x * k, y * k, (x + 120) * k, (y + 70) * k), pin, name)


class FindPhotosTest(unittest.TestCase):
    def setUp(self):
        self.im = Image.new("RGB", (W, H), "white")
        self.lines = []

    def find(self, offers, **kw):
        self.page = PagePhotos(self.im, OcrPage(W, H, self.lines), offers, mask=fake_mask, **kw)
        return self.page.photos

    def assertAt(self, photo, x, y, w=160, h=200):
        got = [float(v) for v in photo.box.split(",")]
        for a, b in zip(got, (x / W, y / H, w / W, h / H)):
            self.assertAlmostEqual(a, b, delta=0.02)

    def test_each_offer_gets_the_photo_above_it(self):
        product(self.im, 100, 200, seed=1)
        product(self.im, 500, 200, seed=2)
        self.lines = label("Mandarynki", "4,99", 110, 405) + label("Cytryny", "6,99", 510, 405)
        found = self.find([offer("a", "Mandarynki", 110, 405), offer("b", "Cytryny", 510, 405)])
        self.assertAt(found["a"], 100, 200)
        self.assertAt(found["b"], 500, 200)

    def test_photo_with_the_price_of_an_unread_neighbour_is_left_out(self):
        """Zdjęcie między dwiema cenami: jedna jest oferty, której nie odczytano — nie zgadujemy."""
        product(self.im, 300, 200)
        self.lines = label("Mandarynki", "4,99", 175, 260) + [line("7,99", 470, 270, 90, 40)]
        self.assertEqual(self.find([offer("a", "Mandarynki", 175, 260)]), {})

    def test_name_on_the_pack_beats_distance(self):
        product(self.im, 100, 200, seed=1)
        product(self.im, 300, 200, seed=2)
        self.lines = label("Ketchup Pudliszki", "4,99", 220, 405) + [line("PUDLISZKI", 330, 280, 90, 24)]
        self.assertAt(self.find([offer("a", "Ketchup Pudliszki", 220, 405)])["a"], 300, 200)

    def test_pack_with_a_foreign_brand_is_rejected(self):
        product(self.im, 100, 200)
        self.lines = label("Ciastka Hit", "5,50", 110, 405) + [line("LAYS", 140, 280, 60, 24)]
        ask = [offer("a", "Ciastka Hit", 110, 405)]
        self.assertEqual(self.find(ask, vocabulary=words_of(["Chipsy Lay's"])), {})

    def test_beer_without_any_text_is_a_decoration(self):
        product(self.im, 100, 200)
        self.lines = label("Piwo Beck's", "3,50", 110, 405)
        self.assertEqual(self.find([offer("a", "Piwo Beck's", 110, 405)]), {})

    def test_pin_points_at_the_photo(self):
        product(self.im, 100, 200, seed=1)
        product(self.im, 500, 200, seed=2)
        k = GRID / W
        far = Offer("a", "Mandarynki", None, (580 * k, 300 * k), "")
        found = self.find([far])
        self.assertAt(found["a"], 500, 200)
        self.assertEqual(found["a"].why, "pin")

    def test_two_pins_on_one_photo(self):
        """Dwa smaki tej samej marki mogą dzielić zdjęcie, dwa różne produkty nie."""
        product(self.im, 100, 200, 300, 200)
        k = GRID / W

        def ask(first, second):
            return [Offer("a", first, None, (150 * k, 300 * k), ""), Offer("b", second, None, (350 * k, 300 * k), "")]
        self.assertEqual(set(self.find(ask("Sok mango Tymbark 1l", "Sok granat Tymbark 1l"))), {"a", "b"})
        self.assertEqual(self.find(ask("Bateria Grand 20 strzałów", "Bateria Electron 29 strzałów")), {})

    def test_price_tag_is_not_a_photo(self):
        ImageDraw.Draw(self.im).rectangle((100, 200, 260, 300), fill=(220, 20, 30))
        self.lines = [line("4,99", 120, 225, 120, 50), line("Mandarynki", 110, 310)]
        self.assertEqual(self.find([Offer("a", "Mandarynki", (50, 100, 130, 170), None, "Mandarynki")]), {})

    def test_cutout_is_a_small_square_on_white(self):
        product(self.im, 100, 200)
        self.lines = label("Mandarynki", "4,99", 110, 405)
        photo = self.find([offer("a", "Mandarynki", 110, 405)])["a"]
        cut = self.page.cutout(photo.blob)
        self.assertEqual(cut.size, (160, 160))
        self.assertEqual(cut.getpixel((0, 0)), (255, 255, 255))
        self.assertNotEqual(cut.getpixel((80, 80)), (255, 255, 255))

    def test_small_photo_is_not_enlarged(self):
        product(self.im, 100, 200, 80, 100)
        self.lines = label("Mandarynki", "4,99", 100, 305)
        photo = self.find([offer("a", "Mandarynki", 100, 305)])["a"]
        dark = self.page.cutout(photo.blob).convert("L").point(lambda v: 255 if v < 230 else 0).getbbox()
        self.assertLessEqual(dark[2] - dark[0], 90)
        self.assertLessEqual(dark[3] - dark[1], 110)

    def test_match_is_the_cheapest_assignment(self):
        self.assertEqual(_match([[0.01, 0.05], [0.0, 0.5]], 0.1)[1], [1, 0])      # zamiast 0.01 i 0.5
        self.assertEqual(_match([[0.3]], 0.1), (0.1, [None]))


class AddThumbsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "leaflets" / "dino" / "dino-1"
        self.folder.mkdir(parents=True)
        im = Image.new("RGB", (W, H), "white")
        product(im, 100, 200, seed=1)
        product(im, 500, 200, seed=2)
        im.save(self.folder / "page-001-abc.png")
        lines = [line("Mandarynki", 110, 700)]
        (self.folder / "page-001-abc.png.ocr.json").write_text(json.dumps(
            {"engine": "vision", "width": W, "height": H, "lines": [vars(l) for l in lines]}), encoding="utf-8")
        self.masks = mock.Mock(side_effect=fake_mask)
        real = thumbs.PagePhotos
        for p in (mock.patch.object(thumbs, "LEAFLETS_DIR", self.root / "leaflets"),
                  mock.patch.object(thumbs, "available", return_value=True),
                  mock.patch.object(thumbs, "PagePhotos", lambda *a, **kw: real(*a, mask=self.masks, **kw))):
            p.start()
            self.addCleanup(p.stop)

    def deal(self, i="dino_1_7", pin=(0.2, 0.25), **kw):
        return ProductDeal(**{**dict(id=i, leaflet_id="dino_1", store=StoreName.DINO, name="Mandarynki", promo_price=4.99,
                                     page_number=1, thumb_box=thumbs.pin_hint(pin) if pin else None), **kw})

    def test_saves_a_small_jpeg(self):
        d = self.deal()
        self.assertEqual(thumbs.add_thumbs([d]), 1)
        self.assertRegex(d.thumb_box, r"^0\.1\d+,0\.1\d+,0\.2\d+,0\.1\d+$")
        path = thumbs.thumb_path(d)
        self.assertEqual(path.parent, self.folder / "thumbs")
        self.assertLess(path.stat().st_size, 20_000)
        with Image.open(path) as im:
            self.assertEqual((im.format, im.size), ("JPEG", (160, 160)))

    def test_next_sync_uses_the_saved_result_and_the_remembered_pin(self):
        first = self.deal()
        thumbs.add_thumbs([first])
        calls = self.masks.call_count
        again, kept = self.deal(), self.deal(pin=None)       # kept: oferta zachowana z bazy, bez pinezki
        thumbs.add_thumbs([again])
        thumbs.add_thumbs([kept])
        self.assertEqual(self.masks.call_count, calls)
        self.assertEqual([again.thumb_box, kept.thumb_box], [first.thumb_box] * 2)

    def test_thumbs_of_gone_offers_are_deleted(self):
        old, new = self.deal(), self.deal("dino_1_8", (0.72, 0.25))
        thumbs.add_thumbs([old])
        thumbs.add_thumbs([new])
        self.assertFalse(thumbs.thumb_path(old).exists())
        self.assertTrue(thumbs.thumb_path(new).exists())

    def test_without_vision_or_after_an_error_there_is_no_photo(self):
        d = self.deal()
        with mock.patch.object(thumbs, "available", return_value=False):
            self.assertEqual(thumbs.add_thumbs([d]), 0)
        self.assertIsNone(d.thumb_box)
        self.masks.side_effect = RuntimeError("Vision")
        d = self.deal()
        with self.assertLogs("scrapers.thumbs", "WARNING"):
            self.assertEqual(thumbs.add_thumbs([d]), 0)
        self.assertIsNone(d.thumb_box)

    def test_switched_off_store(self):
        d = self.deal()
        with mock.patch.object(thumbs, "SWITCHED_OFF", {StoreName.DINO}):
            thumbs.add_thumbs([d])
        self.assertIsNone(d.thumb_box)
        self.masks.assert_not_called()

    def test_endpoint(self):
        from fastapi.testclient import TestClient
        from api import app as web
        ok, none = self.deal(), self.deal("dino_1_9", None, name="Cytryny")
        thumbs.add_thumbs([ok])
        db = Database(self.root / "test.db")
        db.replace_store_data(StoreName.DINO, [Leaflet(id="dino_1", store=StoreName.DINO, title="t", source_url="u")], [ok, none])
        with mock.patch.object(web, "db", db):
            client = TestClient(web.app, base_url="http://localhost")
            r = client.get("/api/deals/dino_1_7/thumb")
            self.assertEqual((r.status_code, r.headers["content-type"]), (200, "image/jpeg"))
            self.assertIn("max-age", r.headers["cache-control"])
            again = client.get("/api/deals/dino_1_7/thumb", headers={"If-None-Match": r.headers["etag"]})
            self.assertEqual((again.status_code, again.content), (304, b""))
            for bad in ("dino_1_9", "nie-ma", "..%2F..%2Fgazetki.db"):
                self.assertEqual(client.get(f"/api/deals/{bad}/thumb").status_code, 404)
            thumbs.thumb_path(ok).unlink()                   # zostaje prostokąt ze strony gazetki
            r = client.get("/api/deals/dino_1_7/thumb")
            self.assertEqual(Image.open(io.BytesIO(r.content)).size, (160, 160))


if __name__ == "__main__":
    unittest.main()
