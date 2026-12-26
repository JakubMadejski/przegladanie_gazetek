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
from extractor.product_photo import GRID, Offer, PagePhotos, _free_rect, _looks_like, _match, brands_of, words_of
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
        """Dwa smaki tej samej marki mogą dzielić zdjęcie, dwa różne produkty dostają swoje połowy."""
        product(self.im, 100, 200, 300, 200)
        k = GRID / W

        def ask(first, second):
            return [Offer("a", first, None, (150 * k, 300 * k), ""), Offer("b", second, None, (350 * k, 300 * k), "")]
        self.assertEqual(set(self.find(ask("Sok mango Tymbark 1l", "Sok granat Tymbark 1l"))), {"a", "b"})
        found = self.find(ask("Bateria Grand 20 strzałów", "Bateria Electron 29 strzałów"))
        self.assertEqual([found[k].why for k in "ab"], ["square", "square"])       # każdemu jego część strony
        x, _, w, _ = (float(v) for v in found["a"].box.split(","))
        self.assertLessEqual(round(x + w, 3), 0.32)

    def near(self, name="Mandarynki", **kw):
        """Dwa zdjęcia po dwóch stronach opisu, tak samo daleko."""
        product(self.im, 100, 200, seed=1)
        product(self.im, 100, 500, seed=2)
        self.lines = label(name, "4,99", 110, 415)
        return self.find([offer("a", name, 110, 415)], **kw)

    def test_label_between_two_photos_proves_nothing(self):
        self.assertEqual(self.near(), {})
        self.assertEqual(self.page.missing["a"], "między dwoma zdjęciami")

    def test_recognised_fruit_decides(self):
        """Vision widzi kiwi na dolnym zdjęciu i jabłka na górnym."""
        seen = [{"kiwi": 0.8, "fruit": 0.8}, {"apple": 0.8, "fruit": 0.8}]
        by_picture = {}

        def look(picture):
            return by_picture.setdefault(picture.tobytes(), seen[len(by_picture) % 2])
        found = self.near("Kiwi", look=look)
        self.assertEqual(found["a"].why, "text")
        self.assertEqual(look(self.page.cutout(found["a"].blob)), seen[0])

    def test_other_fruit_is_rejected(self):
        product(self.im, 100, 200)
        self.lines = label("Kiwi", "4,99", 110, 405)
        self.assertEqual(self.find([offer("a", "Kiwi", 110, 405)], look=lambda im: {"apple": 0.9}), {})

    def test_what_a_fresh_product_looks_like(self):
        self.assertEqual(_looks_like("Pomidory malinowe 1 kg"), ("tomato",))
        self.assertEqual(_looks_like("Sok jabłkowy 1 l"), ())

    def test_pack_read_again_from_a_closeup(self):
        """Na całej stronie OCR nie widzi nazwy; z powiększenia wychodzi, że to cudza marka."""
        product(self.im, 100, 200)
        self.lines = label("Ciastka Hit", "5,50", 110, 405) + [line("abc", 140, 340, 60, 24)]
        names = ["Chipsy Lays", "Ciastka Hit"]
        ask = dict(vocabulary=words_of(names), brands=brands_of(names), read=lambda box, scale=3: [line("LAYS", 140, 280, 60, 24)])
        found = self.find([offer("a", "Ciastka Hit", 110, 405)], **ask)
        self.assertEqual(found, {})

    def test_price_seen_only_in_a_closeup(self):
        product(self.im, 100, 200)
        self.lines = label("Mandarynki", "4,99", 110, 405)
        tag = lambda box, scale=3: [line("9,99", 110, 220, 140, 120)]
        self.assertEqual(self.find([offer("a", "Mandarynki", 110, 405)], read=tag), {})

    def test_photo_of_one_brand_between_its_offers_is_shared(self):
        product(self.im, 100, 200, 300, 200)
        self.lines = (label("Olej Kujawski lniany", "7,98", 105, 405) + label("Olej Kujawski dyniowy", "9,98", 285, 405)
                      + [line("KUJAWSKI", 200, 280, 100, 24)])
        found = self.find([offer("a", "Olej Kujawski lniany", 105, 405), offer("b", "Olej Kujawski dyniowy", 285, 405)])
        self.assertEqual({k: p.why for k, p in found.items()}, {"a": "shared", "b": "shared"})

    def test_pin_without_an_object_gives_a_part_of_the_page(self):
        """Vision niczego nie oddziela: zostaje prostokąt wokół pinezki, bez metki i do połowy drogi do drugiej."""
        product(self.im, 0, 0, W, H)
        self.lines = [line("4,99", 100, 700, 120, 60)]
        k = GRID / W
        ask = [Offer("a", "Mandarynki", (0, 0, 9, 9), (200 * k, 500 * k)), Offer("b", "Cytryny", (9, 0, 18, 9), (500 * k, 500 * k))]
        found = PagePhotos(self.im, OcrPage(W, H, self.lines), ask, mask=lambda im: None).photos
        self.assertEqual(found["a"].why, "square")
        x, y, w, h = (float(v) for v in found["a"].box.split(","))
        self.assertLessEqual((x + w) * W, 352)
        self.assertLessEqual((y + h) * H, 700)

    def test_pins_of_another_page_give_nothing(self):
        """Dino pokazuje czasem pod dwoma numerami tę samą stronę: nazw ani cen z drugiej na niej nie ma."""
        product(self.im, 100, 200)
        self.lines = [line("Pierniki", 110, 405), line("4,99", 110, 440, 90, 40)]
        k = GRID / W
        ask = [Offer("a", "Lizak laska", None, (180 * k, 300 * k), price=0.49), Offer("b", "Figurka", None, (190 * k, 350 * k), price=13.95)]
        self.assertEqual(self.find(ask), {})

    def test_photo_on_the_right_when_the_store_always_puts_it_there(self):
        product(self.im, 100, 200, seed=1)
        product(self.im, 420, 200, seed=2)
        self.lines = label("Mandarynki", "4,99", 280, 270)
        o = offer("a", "Mandarynki", 280, 270)
        o.place = "right"
        self.assertAt(self.find([o])["a"], 420, 200)

    def test_largest_rectangle_without_text(self):
        self.assertEqual(_free_rect((0, 0, 40, 40), [(0, 0, 39, 7)]), (0, 8, 40, 40))
        self.assertIsNone(_free_rect((0, 0, 40, 40), [(0, 0, 40, 40)]))

    def test_brands_are_always_capitalised(self):
        self.assertEqual(brands_of(["Ser Hochland gouda", "Hortex ser", "SER TOPIONY"]), {"hochland"})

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
        self.assertLess(path.stat().st_size, 40_000)
        with Image.open(path) as im:
            self.assertEqual((im.format, im.size), ("JPEG", (320, 320)))

    def test_error_while_trimming_gives_the_plain_cutout(self):
        d = self.deal()
        with mock.patch("extractor.photo_cut.Cutter.cut", side_effect=RuntimeError("Vision")), \
                self.assertLogs("scrapers.thumbs", "WARNING"):
            self.assertEqual(thumbs.add_thumbs([d]), 1)
        self.assertTrue(thumbs.thumb_path(d).exists())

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

    def test_server_without_vision_keeps_thumbs_made_on_a_mac(self):
        d = self.deal()
        thumbs.add_thumbs([d])
        with mock.patch.object(thumbs, "available", return_value=False), mock.patch.object(thumbs, "VERSION", "nowsza"):
            again, new = self.deal(), self.deal("dino_1_8", (0.72, 0.25))
            thumbs.add_thumbs([again, new])
        self.assertEqual([again.thumb_box, new.thumb_box], [d.thumb_box, None])
        self.assertTrue(thumbs.thumb_path(again).exists())

    def test_new_version_fills_in_pages_done_before(self):
        with mock.patch.object(thumbs, "VERSION", "stara"), mock.patch.object(thumbs, "_find", return_value={}):
            self.assertEqual(thumbs.add_thumbs([self.deal()]), 0)
        self.assertEqual(thumbs.add_thumbs([self.deal(pin=None)]), 1)       # pinezkę pamięta zapis strony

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
            self.assertEqual(Image.open(io.BytesIO(r.content)).size, (320, 320))


if __name__ == "__main__":
    unittest.main()
