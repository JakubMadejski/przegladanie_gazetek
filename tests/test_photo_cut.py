"""Wycinanie miniaturek: metki zamalowane, kształt pod metką odtworzony, produkt pośrodku kwadratu (bez Vision)."""
import random
import unittest

from PIL import Image, ImageDraw

from extractor.photo_cut import SIZE, Cutter, fill_in, find_panel, masks_of, round_sticker, stickers
from extractor.product_photo import GRID, Blob, _norm
from extractor.ocr import OcrLine

W, H = 800, 1000
F = W / GRID


def pack(im, box, seed=1):
    """Paczka: nierówny, niebieskawy wzór."""
    rnd = random.Random(seed)
    w, h = (box[2] - box[0]) // 10, (box[3] - box[1]) // 10
    noise = Image.new("RGB", (w, h))
    noise.putdata([(rnd.randrange(60), rnd.randrange(90), 150 + rnd.randrange(80)) for _ in range(w * h)])
    im.paste(noise.resize((box[2] - box[0], box[3] - box[1])), box[:2])


def not_white(im):
    """Zamiast Vision: jeden przedmiot, czyli wszystko poza bielą."""
    white = im.convert("L").point(lambda v: 0 if v > 235 else 1)
    return white.resize((512, 512), Image.Resampling.NEAREST) if white.getbbox() else None


def blob(box, whole=False):
    b = Blob([(y, int(box[0] / F), int(box[2] / F)) for y in range(int(box[1] / F), int(box[3] / F))])
    b.whole = whole
    return b


def dino_tag(im, x, y):
    """Metka: czerwona ramka, białe pole, zielony pasek; zwraca miejsce cyfr."""
    d = ImageDraw.Draw(im)
    d.rectangle((x, y, x + 110, y + 100), fill=(220, 20, 30))
    d.rectangle((x + 5, y + 5, x + 105, y + 95), fill="white")
    d.rectangle((x + 5, y + 75, x + 105, y + 95), fill=(20, 140, 50))
    for i in range(3):
        d.rectangle((x + 20 + 25 * i, y + 20, x + 32 + 25 * i, y + 60), fill=(220, 20, 30))
    return (x + 20, y + 20, x + 82, y + 60)


def colours(im):
    """Prostokąt, w którym jest coś innego niż biel."""
    return im.convert("L").point(lambda v: 255 if v < 235 else 0).getbbox()


class PanelTest(unittest.TestCase):
    def setUp(self):
        self.im = Image.new("RGB", (W, H), "white")
        pack(self.im, (200, 200, 500, 600))

    def test_whole_tag_with_its_frame(self):
        digits = dino_tag(self.im, 300, 400)
        mask, x, y, s = find_panel(self.im, digits)
        got = [v / s + o for v, o in zip(mask.getbbox(), (x, y, x, y))]
        for a, b in zip(got, (300, 400, 410, 500)):
            self.assertAlmostEqual(a, b, delta=8)

    def test_text_printed_on_the_page_has_no_panel(self):
        for x in range(600, 700, 12):
            ImageDraw.Draw(self.im).rectangle((x, 700, x + 4, 720), fill=(0, 0, 0))
        self.assertIsNone(find_panel(self.im, (598, 695, 702, 725)))

    def test_round_sticker(self):
        d = ImageDraw.Draw(self.im)
        d.ellipse((460, 300, 560, 400), fill=(100, 30, 130))
        d.rectangle((490, 345, 530, 355), fill="white")
        got = round_sticker(self.im, (490, 340, 530, 360))
        for a, b in zip(got, (460, 300, 560, 400)):
            self.assertAlmostEqual(a, b, delta=6)
        self.assertIsNone(round_sticker(self.im, (300, 300, 340, 320)))      # wzór paczki

    def test_which_texts_are_tags(self):
        def line(text, y):
            return OcrLine(x=10, y=y, w=100, h=20, text=text, conf=1.0)
        lines = [line("4,99", 0), line("PRZY ZAKUPIE", 100), line("2 SZTUK", 122), line("Cena przed obniżką: 5,99", 300),
                 line("Kefir naturalny", 400)]
        got = stickers(lines, lambda l: l.text == "4,99", _norm)
        self.assertEqual(got, [((10, 0, 110, 20), True), ((10, 100, 110, 120), False), ((10, 122, 110, 142), False),
                               ((10, 100, 110, 142), False)])

    def test_hole_is_filled_with_colours_around_it(self):
        im = Image.new("RGB", (100, 100), (200, 40, 40))
        ImageDraw.Draw(im).rectangle((40, 40, 60, 60), fill="white")
        hole = Image.new("L", im.size)
        ImageDraw.Draw(hole).rectangle((38, 38, 62, 62), fill=255)
        for a, b in zip(fill_in(im, hole).getpixel((50, 50)), (200, 40, 40)):
            self.assertAlmostEqual(a, b, delta=6)


class CutTest(unittest.TestCase):
    def setUp(self):
        self.im = Image.new("RGB", (W, H), "white")

    def cut(self, b, tags=(), others=(), **kw):
        return Cutter(self.im, GRID, tags, segment=masks_of(not_white), **kw).cut(b, others)

    def test_product_fills_the_square_with_an_even_margin(self):
        pack(self.im, (200, 200, 400, 500))
        out = self.cut(blob((200, 200, 400, 500)))
        self.assertEqual(out.size, (SIZE, SIZE))
        x1, y1, x2, y2 = colours(out)
        self.assertGreater(y2 - y1, 0.85 * SIZE)
        self.assertAlmostEqual(x1, SIZE - x2, delta=4)
        self.assertAlmostEqual(y1, SIZE - y2, delta=4)

    def test_small_picture_is_not_blown_up(self):
        pack(self.im, (200, 200, 240, 260))
        x1, y1, x2, y2 = colours(self.cut(blob((200, 200, 240, 260))))
        self.assertLess(y2 - y1, 2.5 * 60)

    def test_product_cut_off_by_the_first_look_is_shown_whole(self):
        pack(self.im, (200, 200, 400, 500))
        x1, y1, x2, y2 = colours(self.cut(blob((200, 200, 400, 420))))
        self.assertAlmostEqual((x2 - x1) / (y2 - y1), 200 / 300, delta=0.05)

    def test_tag_in_the_corner_leaves_no_notch(self):
        pack(self.im, (200, 200, 400, 500))
        digits = dino_tag(self.im, 330, 430)                 # wystaje poza prawy dolny róg
        out = self.cut(blob((200, 200, 400, 500)), [(digits, True)])
        x1, y1, x2, y2 = colours(out)
        self.assertAlmostEqual((x2 - x1) / (y2 - y1), 200 / 300, delta=0.06)
        r, g, b = out.getpixel((x2 - 14, y2 - 14))
        self.assertGreater(b, max(r, g) + 30)                # róg w kolorze paczki, a nie metki ani bieli

    def test_neighbour_is_left_out(self):
        pack(self.im, (200, 200, 400, 500))
        pack(self.im, (402, 200, 600, 500), seed=2)
        x1, y1, x2, y2 = colours(self.cut(blob((200, 200, 400, 500)), others=[blob((402, 200, 600, 500))]))
        self.assertAlmostEqual((x2 - x1) / (y2 - y1), 200 / 300, delta=0.08)

    def test_scene_fills_the_whole_square_without_captions(self):
        pack(self.im, (0, 0, W, H))
        ImageDraw.Draw(self.im).rectangle((200, 200, 500, 260), fill="white")
        out = self.cut(blob((200, 200, 500, 560), whole=True), cuts=[(100, 100, 250, 131)])
        self.assertEqual(colours(out), (0, 0, SIZE, SIZE))
        self.assertLess(max(out.getpixel((x, 4))[0] for x in range(40, SIZE - 40, 20)), 120)


if __name__ == "__main__":
    unittest.main()
