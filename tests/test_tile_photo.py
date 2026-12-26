"""Zdjęcia z kafelków jednej oferty (Netto) i zasady, po których brzydkie zdjęcie znika (bez Vision i bez sieci)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw

import scrapers.thumbs as thumbs
from extractor.ocr import OcrPage
from extractor.photo_cut import Cutter, fill_in, masks_of, patch_up
from extractor.product_photo import GRID, Offer, PagePhotos, brands_of, words_of
from extractor.tile_photo import TilePhotos
from models import ProductDeal, StoreName
from tests.test_photo_cut import blob, colours, dino_tag, not_white, pack
from tests.test_thumbs import fake_mask, label, line, offer, product

W, H = 800, 1000


class PatchTest(unittest.TestCase):
    def test_no_black_far_from_known_colours(self):
        im = Image.new("RGB", (300, 300), (200, 40, 40))
        hole = Image.new("L", im.size, 255)
        hole.paste(0, (0, 0, 6, 6))
        im.paste((0, 0, 0), (6, 6, 300, 300))
        for at in ((40, 40), (290, 290)):
            self.assertGreater(fill_in(im, hole).getpixel(at)[0], 150)

    def test_hole_gets_the_same_pattern_from_a_second_pack(self):
        """Dwie takie same paczki: pod metką na jednej widać wzór z drugiej, a nie smugę."""
        im = Image.new("RGB", (400, 200), "white")
        for x in (10, 210):
            pack(im, (x, 10, x + 180, 190), seed=5)
        want, whole = im.copy(), Image.new("L", im.size)
        d = ImageDraw.Draw(whole)
        d.rectangle((10, 10, 189, 189), fill=255)
        d.rectangle((210, 10, 389, 189), fill=255)
        hole = Image.new("L", im.size)
        ImageDraw.Draw(hole).rectangle((60, 60, 120, 120), fill=255)
        im.paste("white", (60, 60, 121, 121))

        def off(got):
            spots = [(x, y) for x in range(70, 112, 6) for y in range(70, 112, 6)]
            return sum(abs(a - b) for p in spots for a, b in zip(got.getpixel(p), want.getpixel(p))) / len(spots)
        self.assertLess(off(patch_up(im, hole, whole)), 0.5 * off(fill_in(im, hole)))


class NeighbourTest(unittest.TestCase):
    def setUp(self):
        """Dwie paczki złączone wąskim przesmykiem."""
        self.im = Image.new("RGB", (W, H), "white")
        pack(self.im, (100, 200, 300, 500))
        pack(self.im, (320, 200, 520, 500), seed=2)
        ImageDraw.Draw(self.im).rectangle((295, 480, 325, 492), fill=(30, 40, 180))

    def cut(self, ours):
        cutter = Cutter(self.im, GRID, (), segment=masks_of(not_white))
        return colours(cutter.cut(blob((100, 200, 520, 500)), ours=ours))

    def test_only_our_part_stays(self):
        x1, y1, x2, y2 = self.cut(lambda boxes: [b[0] < 120 for b in boxes])
        self.assertAlmostEqual((x2 - x1) / (y2 - y1), 200 / 300, delta=0.1)

    def test_all_ours(self):
        x1, y1, x2, y2 = self.cut(lambda boxes: [True] * len(boxes))
        self.assertAlmostEqual((x2 - x1) / (y2 - y1), 420 / 300, delta=0.1)


class RejectedTest(unittest.TestCase):
    """portrait() oddaje None i zapisuje powód."""

    def setUp(self):
        self.im = Image.new("RGB", (W, 1200), "white")
        self.lines = []

    def page(self, offers, mask=fake_mask, **kw):
        return PagePhotos(self.im, OcrPage(W, 1200, self.lines), offers, mask=mask, **kw)

    def test_good_photo_stays(self):
        product(self.im, 100, 200)
        self.lines = label("Mandarynki", "4,99", 110, 405)
        page = self.page([offer("a", "Mandarynki", 110, 405)])
        self.assertIsNotNone(page.portrait("a"))
        self.assertEqual(page.missing, {})

    def test_coupon(self):
        product(self.im, 100, 200)
        self.lines = label("Hot dog", "4,99", 110, 405)
        for text, reason in (("AKTYWUJ KUPON", "kupon"), ("PRODUKT MROŻONY", None)):
            page = self.page([offer("a", "Hot dog", 110, 405)])
            page.read = lambda box, scale=3, text=text: [line(text, 110, 280, 140, 30)]
            page.portrait("a")
            self.assertEqual(page.missing.get("a"), reason)

    def test_only_the_cap_of_a_bottle(self):
        """Vision z bliska widzi tylko nakrętkę przezroczystej butelki."""
        product(self.im, 100, 200, 160, 300)
        self.lines = label("Napój Kinley", "4,99", 110, 505) + [line("KINLEY", 130, 350, 100, 24)]
        page = self.page([offer("a", "Napój Kinley", 110, 505)])
        cap = Image.new("L", (100, 100))
        cap.paste(255, (45, 20, 55, 28))
        page.photos["a"].blob.whole = False
        with mock.patch.object(Cutter, "silhouette", lambda self, *a: (Image.new("RGB", cap.size), cap, 0.9, 0, False, {
                "way": "fine", "window": (80, 180, 280, 520)})):
            self.assertIsNone(page.portrait("a"))
        self.assertEqual(page.missing["a"], "skrawek produktu")

    def test_price_tag_missed_by_the_first_reading_is_removed(self):
        product(self.im, 100, 200, 300, 300)
        digits = dino_tag(self.im, 200, 300)
        page = self.page([offer("a", "Mandarynki", 110, 505)])
        self.assertIn("a", page.photos)
        page.read = lambda box, scale=3: [line("499", digits[0], digits[1], digits[2] - digits[0], 60)]
        out = page.portrait("a")
        reds = sum(n for n, (r, g, b) in out.getcolors(1 << 18) if r > 210 and g < 45 and b < 60)
        self.assertLess(reds, 60)

    def test_part_of_a_pack_is_no_photo(self):
        """Vision nie widzi przedmiotu, a kadr ze strony przecina jego napis; warzywa w takim kadrze są w porządku."""
        product(self.im, 0, 0, W, 1200)
        k = GRID / W
        for name, text, reason in (("Woda Muszyna 1,5 l", "", "opakowanie bez nazwy"), ("Mandarynki", "", None),
                                   ("Mandarynki", "FRESH", "ucięte opakowanie")):
            ask = [Offer("a", name, (0, 0, 9, 9), (200 * k, 500 * k)), Offer("b", "Cytryny", (9, 0, 18, 9), (500 * k, 500 * k))]
            page = self.page(ask, mask=lambda im: None)
            x, y, w, h = (float(v) for v in page.photos["a"].box.split(","))
            if text:                                 # duży napis wystaje za prawy brzeg kadru
                page.pack = [line(text, 40, 480, int((x + w) * W) + 100, 150)]
            page.portrait("a")
            self.assertEqual(page.missing.get("a"), reason, (name, text))

    def test_photo_outside_the_tile_with_another_brand(self):
        """Stokrotka: w kafelkach obok zdjęcia są w środku, a przy Lindt najbliższe jest cudze ciastko z napisem."""
        k = GRID / W
        for x in (20, 220):
            product(self.im, x, 100, 140, 160, seed=x)
        product(self.im, 500, 100, 140, 160, seed=9)
        self.lines = [line("Mandarynki", 30, 270), line("Cytryny", 230, 270), line("Czekolada Lindt", 510, 300),
                      line("GERARD", 520, 180, 100, 30)]
        names = ["Czekolada Lindt", "Pralinki Lindt", "Mandarynki", "Cytryny"]

        def found(inside):
            ask = [Offer(n, n, (x * k, 90 * k, (x + 160) * k, 300 * k), place="inside") for n, x in (("Mandarynki", 10), ("Cytryny", 210))]
            ask.append(Offer("l", "Czekolada Lindt", (500 * k, 290 * k, 660 * k, 340 * k), place="inside"))
            return self.page(ask if inside else ask[2:], vocabulary=words_of(names), brands=brands_of(names))
        page = found(True)
        self.assertNotIn("l", page.photos)
        self.assertEqual(page.missing["l"], "poza kafelkiem")
        self.assertIn("l", found(False).photos)      # strona bez zdjęć w kafelkach: stoją obok opisów


class TileTest(unittest.TestCase):
    def tile(self, name, lines=(), read=None):
        k = GRID / W
        return TilePhotos(self.im, OcrPage(W, H, list(lines)), [Offer("a", name, (0, 0, GRID, H * k), None, name)], mask=not_white, read=read)

    def setUp(self):
        self.im = Image.new("RGB", (W, H), "white")

    def box(self, photos):
        x, y, w, h = (float(v) for v in photos.photos["a"].box.split(","))
        return round(x * W), round(y * H), round(w * W), round(h * H)

    def test_neighbour_cut_by_the_edge_is_left_out(self):
        pack(self.im, (250, 200, 550, 700))
        pack(self.im, (700, 200, 800, 700), seed=2)
        for got, want in zip(self.box(self.tile("Mandarynki")), (250, 200, 300, 500)):
            self.assertAlmostEqual(got, want, delta=12)

    def test_two_flavours_stay_together(self):
        pack(self.im, (150, 200, 350, 600))
        pack(self.im, (380, 200, 580, 600), seed=2)
        self.assertAlmostEqual(self.box(self.tile("Jogurt"))[2], 430, delta=15)

    def test_name_on_the_pack_beats_size(self):
        pack(self.im, (100, 200, 400, 700))
        pack(self.im, (500, 300, 700, 700), seed=2)
        got = self.box(self.tile("Sok Hortex", [line("HORTEX", 540, 450, 120, 40)]))
        self.assertAlmostEqual(got[0], 500, delta=12)
        self.assertAlmostEqual(got[2], 200, delta=12)

    def test_white_tag_joined_with_the_label(self):
        """Białe pole metki przechodzi w białą etykietę: puszka zostaje cała, a nie tylko jej dół."""
        pack(self.im, (400, 100, 600, 700))
        d = ImageDraw.Draw(self.im)
        d.rectangle((0, 0, 399, H), fill=(60, 90, 130))
        d.rectangle((60, 200, 520, 380), fill="white")
        d.rectangle((140, 240, 260, 330), fill="black")
        got = self.tile("Napój gazowany", [line("399", 140, 240, 120, 90)])
        self.assertFalse(any(r[2] * W / GRID > 330 for r in got.cut))

    def test_empty_tile(self):
        photos = self.tile("Mandarynki")
        self.assertEqual((photos.photos, photos.missing), ({}, {"a": "brak przedmiotu"}))


class NettoThumbsTest(unittest.TestCase):
    """add_thumbs() dla ofert z własnym obrazkiem zamiast strony gazetki."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.asked = []
        real = thumbs.TilePhotos
        for p in (mock.patch.object(thumbs, "LEAFLETS_DIR", self.root), mock.patch.object(thumbs, "available", return_value=True),
                  mock.patch.object(thumbs, "ocr_image", lambda path: OcrPage(W, H, [])),
                  mock.patch.object(thumbs, "ocr_region", return_value=[]), mock.patch.object(thumbs, "_labels", return_value={}),
                  mock.patch.object(thumbs, "download", self.download),
                  mock.patch.object(thumbs, "TilePhotos", lambda *a, **kw: real(*a, mask=not_white, **kw))):
            p.start()
            self.addCleanup(p.stop)

    def download(self, client, url, dest):
        self.asked.append(url)
        if "brak" in url:
            raise OSError("brak internetu")
        dest.parent.mkdir(parents=True, exist_ok=True)
        im = Image.new("RGB", (W * 2, H * 2), "white")
        pack(im, (400, 400, 1000, 1400))
        im.save(dest, "PNG")
        return dest

    def deal(self, n=1, url="https://example.com/1", **kw):
        return ProductDeal(**{**dict(id=f"netto_1_{n}", leaflet_id="netto_1", store=StoreName.NETTO, name="Mandarynki", promo_price=4.99,
                                     page_number=2, image_url=url), **kw})

    def files(self, folder):
        return sorted(f.name for f in (self.root / "netto").glob(f"*/{folder}/*"))

    def test_thumb_from_the_picture_of_the_offer(self):
        d = self.deal()
        self.assertEqual(thumbs.add_thumbs([d]), 1)
        with Image.open(thumbs.thumb_path(d)) as im:
            self.assertEqual((im.format, im.size), ("JPEG", (320, 320)))
        self.assertEqual(self.files("tiles"), [thumbs.tile_path(d).name])
        with Image.open(thumbs.tile_path(d)) as im:
            self.assertEqual(max(im.size), thumbs.TILE_SIDE)

    def test_next_sync_downloads_only_what_changed(self):
        thumbs.add_thumbs([self.deal(), self.deal(2, "https://example.com/2")])
        self.asked.clear()
        again = [self.deal(), self.deal(2, "https://example.com/nowy")]
        self.assertEqual(thumbs.add_thumbs(again), 2)
        self.assertEqual(self.asked, ["https://example.com/nowy"])
        self.assertEqual(self.files("tiles"), sorted(thumbs.tile_path(d).name for d in again))

    def test_new_version_needs_no_network(self):
        with mock.patch.object(thumbs, "VERSION", "stara"):
            thumbs.add_thumbs([self.deal()])
        self.asked.clear()
        self.assertEqual(thumbs.add_thumbs([self.deal()]), 1)
        self.assertEqual(self.asked, [])

    def test_gone_offer_leaves_no_files(self):
        old, new = self.deal(), self.deal(2, "https://example.com/2")
        thumbs.add_thumbs([old])
        thumbs.add_thumbs([new])
        self.assertEqual(self.files("tiles"), [thumbs.tile_path(new).name])
        self.assertEqual(self.files("thumbs"), sorted(["tiles.json", thumbs.thumb_path(new).name]))

    def test_no_internet_ends_after_a_few_tries_and_the_next_sync_goes_on(self):
        deals = [self.deal(n, f"https://example.com/brak{n}") for n in range(30)]
        with self.assertLogs("scrapers.thumbs", "WARNING"):
            self.assertEqual(thumbs.add_thumbs(deals), 0)
        self.assertLess(len(self.asked), thumbs.MAX_FAILED_IN_ROW + thumbs.DOWNLOADS + 1)
        self.assertEqual(self.files("tiles"), [])
        self.assertEqual(thumbs.add_thumbs([self.deal()]), 1)

    def test_thumbs_stay_without_vision(self):
        d = self.deal()
        thumbs.add_thumbs([d])
        with mock.patch.object(thumbs, "available", return_value=False), mock.patch.object(thumbs, "VERSION", "nowsza"):
            again, new = self.deal(), self.deal(2, "https://example.com/2")
            self.asked.clear()
            self.assertEqual(thumbs.add_thumbs([again, new]), 1)
        self.assertEqual((again.thumb_box, new.thumb_box, self.asked), (d.thumb_box, None, []))

    def test_rejected_photo_is_remembered(self):
        with mock.patch.object(thumbs.PagePhotos, "portrait", return_value=None):
            self.assertEqual(thumbs.add_thumbs([self.deal()]), 0)
        self.asked.clear()
        self.assertEqual(thumbs.add_thumbs([self.deal()]), 0)
        self.assertEqual(self.asked, [])
        saved = json.loads((self.root / "netto" / thumbs.leaflet_folder(self.deal()).name / "thumbs" / "tiles.json").read_text())
        self.assertIsNone(saved["netto_1_1"]["box"])


if __name__ == "__main__":
    unittest.main()
