"""Wycinanie miniaturki: cały produkt na białym tle, bez metek z ceną, naklejek i sąsiadów.

product_photo.py wie, który przedmiot należy do oferty; tutaj powstaje z niego ładny kwadrat:
1. metki i naklejki leżące na produkcie dostają swój prawdziwy kształt (pole jednego koloru wokół napisu),
2. miejsce po nich wypełniają kolory z sąsiedztwa, więc Vision widzi produkt w całości, bez dziur,
3. Vision patrzy na powiększony wycinek i daje gładką maskę; okno rośnie, gdy produkt jest ucięty,
4. zostają tylko przedmioty tej oferty; gdy produktu nie da się oddzielić od tła, zdjęciem jest kadr na cały kwadrat.
"""
import io
import re
from typing import Callable, Dict, List, Optional, Sequence, Tuple

Rect = Tuple[float, float, float, float]
SIZE = 320                                       # kafelek ma 48 px, telefon rysuje go z 2-3 razy gęstszych punktów
WORK = 640                                       # na takim powiększeniu Vision szuka krawędzi
EDGE = 0.05                                      # margines wokół produktu (część boku)
ZOOM = 2.2                                       # najwyżej tyle powiększamy mały wycinek


# ---------- Vision ----------

def fine_mask(im, choose: Callable):
    """Gładka maska "L" wielkości obrazu dla przedmiotów wskazanych przez choose(obraz numerów); None, gdy nic nie ma."""
    import objc

    with objc.autorelease_pool():
        return _fine_mask(im, choose)


def _fine_mask(im, choose):
    import Quartz
    import Vision
    from Foundation import NSMutableIndexSet
    from PIL import Image

    def read(buf, mode, raw_mode):
        Quartz.CVPixelBufferLockBaseAddress(buf, 1)
        try:
            w, h = Quartz.CVPixelBufferGetWidth(buf), Quartz.CVPixelBufferGetHeight(buf)
            stride = Quartz.CVPixelBufferGetBytesPerRow(buf)
            return Image.frombytes(mode, (w, h), bytes(Quartz.CVPixelBufferGetBaseAddress(buf).as_buffer(stride * h)),
                                   "raw", raw_mode, stride)
        finally:
            Quartz.CVPixelBufferUnlockBaseAddress(buf, 1)

    data = io.BytesIO()
    im.save(data, "BMP")
    request = Vision.VNGenerateForegroundInstanceMaskRequest.alloc().init()
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data.getvalue(), None)
    ok, error = handler.performRequests_error_([request], None)
    if not ok:
        raise RuntimeError(f"Vision: {error}")
    for found in request.results() or []:
        chosen = choose(read(found.instanceMask(), "L", "L"))
        if not chosen:
            return None
        ids = NSMutableIndexSet.indexSet()
        for i in chosen:
            ids.addIndex_(i)
        scaled = found.generateScaledMaskForImageForInstances_fromRequestHandler_error_
        buf, error = scaled(ids, handler, None)
        if buf is None:
            raise RuntimeError(f"Vision: {error}")
        soft = read(buf, "F", "F;32F").point(lambda v: v * 255 + 0).convert("L")
        if not scaled.__metadata__()["retval"].get("already_cfretained"):
            Quartz.CVPixelBufferRelease(buf)         # PyObjC nie wie, że bufor jest nasz: 1,6 MB zostawałoby po każdym wywołaniu
        return soft if soft.size == im.size else soft.resize(im.size)
    return None


def masks_of(mask: Callable) -> Callable:
    """To samo co fine_mask, ale z prostej maski numerów (testy)."""
    def segment(im, choose):
        ids = mask(im)
        chosen = choose(ids) if ids else None
        return ids.point(lambda v: 255 if v in chosen else 0).resize(im.size) if chosen else None
    return segment


# ---------- obrazki 0/255 ----------

def _count(mask) -> int:
    return mask.histogram()[255]


def _wide(mask, r: int):
    """Pogrubia o r pól. Rozmycie z progiem daje to samo co MaxFilter, a jest wielokrotnie szybsze."""
    from PIL import ImageFilter
    return mask.filter(ImageFilter.BoxBlur(r)).point(lambda v: 255 if v > 0 else 0)


def _thin(mask, r: int):
    """Odchudza o r pól (jak MinFilter)."""
    from PIL import ImageFilter
    return mask.filter(ImageFilter.BoxBlur(r)).point(lambda v: 255 if v > 254 else 0)


def _near(im, colour, limit: int):
    """255 tam, gdzie kolor różni się od podanego najwyżej o `limit` na każdym kanale."""
    from PIL import Image, ImageChops

    r, g, b = ImageChops.difference(im, Image.new("RGB", im.size, colour)).split()
    return ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda v: 255 if v <= limit else 0)


def _draw(size, blobs):
    from PIL import Image, ImageDraw

    out = Image.new("L", size)
    d = ImageDraw.Draw(out)
    for b in blobs:
        for y, a, e in b.runs:
            d.line((a, y, e - 1, y), fill=255)
    return out


def _solid(mask):
    """Maska bez dziur: tło, które nie dochodzi do brzegu, też jest jej częścią."""
    from PIL import ImageOps

    from .product_photo import blobs_in
    w, h = mask.size
    holes = [b for b in blobs_in(ImageOps.invert(mask), 1)
             if b.box[0] > 0 and b.box[1] > 0 and b.box[2] < w and b.box[3] < h]
    if not holes:
        return mask
    from PIL import ImageChops
    return ImageChops.lighter(mask, _draw(mask.size, holes))


def _hull(mask):
    """Otoczka wypukła: metki są prostokątami, kołami albo rombami."""
    from PIL import Image, ImageDraw

    data, (w, h) = mask.tobytes(), mask.size
    points = []
    for y in range(h):
        row = data[y * w:(y + 1) * w]
        a = row.find(b"\xff")
        if a >= 0:
            points += [(a, y), (row.rfind(b"\xff"), y)]
    out = Image.new("L", mask.size)
    if len(points) < 3:
        return out
    points = sorted(set(points))

    def half(pts):
        line = []
        for p in pts:
            while len(line) > 1 and ((line[-1][0] - line[-2][0]) * (p[1] - line[-2][1])
                                     - (line[-1][1] - line[-2][1]) * (p[0] - line[-2][0])) <= 0:
                line.pop()
            line.append(p)
        return line
    shape = half(points)[:-1] + half(points[::-1])[:-1]
    if len(shape) > 2:
        ImageDraw.Draw(out).polygon(shape, fill=255, outline=255)
    return out


def fill_in(im, hole):
    """Wypełnia dziurę (255) kolorami z jej brzegów: coraz mniejsze obrazki bez dziury, potem z powrotem w górę."""
    from PIL import Image, ImageOps

    levels = [im.convert("RGB").copy()]
    levels[0].putalpha(ImageOps.invert(hole))
    while max(levels[-1].size) > 1 and levels[-1].getchannel("A").getextrema()[0] < 255:
        last = levels[-1]
        less = last.resize(((last.width + 1) // 2, (last.height + 1) // 2), Image.Resampling.BOX)
        less.putalpha(less.getchannel("A").point(lambda v: min(255, 4 * v)))      # wystarczy jedno znane pole z czterech
        levels.append(less)
    out = levels[-1].convert("RGB")
    for level in reversed(levels[:-1]):
        out = out.resize(level.size, Image.Resampling.BICUBIC)
        out.paste(level.convert("RGB"), (0, 0), level.getchannel("A"))
    return out


def _across(mask):
    """Wypełnia wiersze od pierwszego do ostatniego pola maski."""
    from PIL import Image, ImageDraw

    data, (w, h) = mask.tobytes(), mask.size
    out = Image.new("L", mask.size)
    d = ImageDraw.Draw(out)
    for y in range(h):
        row = data[y * w:(y + 1) * w]
        a = row.find(b"\xff")
        if a >= 0:
            d.line((a, y, row.rfind(b"\xff"), y), fill=255)
    return out


def _borrow(im, hole, good):
    """Szuka na produkcie (good) kawałka, który najlepiej pasuje do otoczenia dziury: druga taka sama butelka, dalsze maliny,
    druga strona etykiety. Zwraca (niedopasowanie, dx, dy, odbicie) z przesunięciem w ułamkach wymiarów albo None."""
    from PIL import ImageChops, ImageOps

    def look(side: int, tries, ring_width: int):
        k = side / max(im.size)
        size = (max(1, round(im.width * k)), max(1, round(im.height * k)))
        small, gap, whole = im.resize(size), _hard(hole.resize(size), 40), _hard(good.resize(size), 200)
        whole = ImageChops.subtract(whole, _wide(gap, 1))
        ring = ImageChops.darker(ImageChops.subtract(_wide(gap, ring_width), _wide(gap, 1)), whole)
        need, around = _count(gap), _count(ring)
        if not need or around < 6:
            return []
        box = ImageChops.lighter(gap, ring).getbbox()
        here, gap, ring = small.crop(box), gap.crop(box), ring.crop(box)
        views = {f: (ImageOps.mirror(small) if f else small, ImageOps.mirror(whole) if f else whole) for f in (False, True)}
        found = []
        for dx, dy, flip in tries(size):
            at = (box[0] + dx, box[1] + dy, box[2] + dx, box[3] + dy)
            if at[2] <= 0 or at[3] <= 0 or at[0] >= size[0] or at[1] >= size[1]:
                continue
            ok = views[flip][1].crop(at)
            covered = _count(ImageChops.darker(gap, ok)) / need
            if covered < 0.4:
                continue
            both = ImageChops.darker(ring, ok)
            n = _count(both)
            if n < 0.5 * around:
                continue
            bars = ImageChops.difference(here, views[flip][0].crop(at)).convert("L").histogram(both)
            worse = 45 * (1 - covered) + 25 * (1 - n / around) + (14 if flip else 0)       # odbite litery rażą
            found.append((sum(v * c for v, c in enumerate(bars)) / n + worse, dx / size[0], dy / size[1], flip))
        return sorted(found)[:4]

    def everywhere(size):
        w, h = size
        return ((dx, dy, flip) for flip in (False, True) for dy in range(-h, h, 2) for dx in range(-w, w, 2) if flip or dx or dy)

    def around(spots, reach: int, step: int):
        return lambda size: {(round(x * size[0]) + i, round(y * size[1]) + j, flip) for _, x, y, flip in spots
                             for i in range(-reach, reach + 1, step) for j in range(-reach, reach + 1, step)}

    spots = look(56, everywhere, 3)
    spots = spots and look(160, around(spots, 4, 2), 6)
    spots = spots and look(160, around(spots[:1], 1, 1), 6)
    return spots[0] if spots else None


def patch_up(im, hole, whole):
    """Zasłania dziurę kawałkami tego samego produktu, a ich kolory wyrównuje do otoczenia, żeby nie było widać szwów.
    Czego nie ma skąd wziąć, to dostaje gładkie kolory z brzegów."""
    from PIL import Image, ImageChops, ImageOps

    good = _hard(whole, 200)
    left = ImageChops.darker(hole, _wide(good, 1))
    good = ImageChops.subtract(_thin(good, 2), _wide(hole, 2))
    if not good.getbbox():
        return im
    out = Image.composite(fill_in(im, ImageChops.invert(good)), im, hole)
    size = _count(left)
    for _ in range(3):
        spot = _borrow(im, left, good) if _count(left) > 0.04 * size else None
        if spot is None:
            break
        _, x, y, flip = spot
        x, y = round(x * im.width), round(y * im.height)
        at = (x, y, x + im.width, y + im.height)
        there, ok = ((ImageOps.mirror(v) if flip else v).crop(at) for v in (im, good))
        part = ImageChops.darker(left, ok)
        change = fill_in(ImageChops.subtract(im, there, 2, 128), ImageChops.invert(ImageChops.darker(good, ok)))
        up = change.point(lambda v: max(0, v - 128) * 2)
        down = change.point(lambda v: max(0, 128 - v) * 2)
        out = Image.composite(ImageChops.subtract(ImageChops.add(there, up), down), out, part)
        left = ImageChops.subtract(left, part)
    return out


# ---------- metki ----------

def find_panel(image, r: Rect, room: float = 1.0, most: float = 4.5):
    """Metka albo naklejka wokół napisu r (piksele strony): (maska "L", x, y, skala) albo None, gdy napis nie ma swojego pola.

    Pole to spójny obszar jednego koloru, który nie wychodzi daleko poza napis; potem dochodzą jego obwódki
    (biały środek, czerwona ramka, zielony pasek). Metka nie jest większa od napisu więcej niż `most` razy.
    """
    from PIL import Image, ImageChops

    from .product_photo import blobs_in
    w, h = r[2] - r[0], r[3] - r[1]
    mx, my = room * (0.6 * w + 1.8 * h), room * 2.4 * h
    x1, y1 = int(max(0, r[0] - mx)), int(max(0, r[1] - my))
    x2, y2 = int(min(image.width, r[2] + mx)), int(min(image.height, r[3] + my))
    if x2 - x1 < 8 or y2 - y1 < 8:
        return None
    crop = image.crop((x1, y1, x2, y2))
    s = min(1.0, 200 / max(crop.size))
    crop = crop.resize((max(1, round(crop.width * s)), max(1, round(crop.height * s))))
    t = (max(0, int((r[0] - x1) * s)), max(0, int((r[1] - y1) * s)),
         min(crop.width, round((r[2] - x1) * s)), min(crop.height, round((r[3] - y1) * s)))
    if t[2] - t[0] < 3 or t[3] - t[1] < 3:
        return None
    text = _draw(crop.size, []).copy()
    text.paste(255, t)
    limit = most * _count(text)
    reach = _draw(crop.size, []).copy()              # duże litery dzielą plakietkę na kawałki: bierzemy też te tuż obok
    reach.paste(255, (t[0], max(0, t[1] - (t[3] - t[1]) // 2), t[2], min(crop.height, t[3] + (t[3] - t[1]) // 2)))

    def field(colour, around, contact, tolerance=45, near=None):
        """Obszary koloru stykające się z `around` na co najmniej `contact` polach (a mniejsze także z `near`)."""
        mine, more = [], []

        def touch(b, at, area) -> int:
            return _count(ImageChops.multiply(_draw(crop.size, [b]).crop(at), area.crop(at))) if area.crop(at).getbbox() else 0
        for b in blobs_in(_near(crop, colour, tolerance), 6):
            at = tuple(map(int, b.box))
            ours = touch(b, at, around) >= contact
            if not ours and (near is None or touch(b, at, near) < contact):
                continue
            if (b.box[0] <= 0 and x1 > 0 or b.box[1] <= 0 and y1 > 0 or b.box[2] >= crop.width and x2 < image.width
                    or b.box[3] >= crop.height and y2 < image.height):
                if ours:
                    return None                      # dochodzi do brzegu okna: tło strony albo opakowanie
                continue
            (mine if ours else more).append(b)
        return _draw(crop.size, mine + more) if mine else None

    colours = sorted(crop.crop(t).quantize(5).convert("RGB").getcolors(65536), reverse=True)
    best = None
    for n, colour in colours[:2]:
        if n < 0.15 * (t[2] - t[0]) * (t[3] - t[1]):
            continue
        got = field(colour, text, 0.05 * _count(text), near=reach)
        if got is None:
            continue
        got = _solid(_thin(_wide(got, 1), 1))
        shape = _hull(got)                           # litery dochodzące do brzegu plakietki wycinają w niej zatoki
        inside = _count(ImageChops.multiply(shape, text)) / max(1, _count(text))
        if _count(shape) < limit and inside > 0.6 and _count(got) > 0.6 * _count(shape) and (best is None or _count(got) > _count(best)):
            best = got
    if best is None:
        return None
    for _ in range(4):
        ring = ImageChops.subtract(_wide(best, 3), _wide(best, 1))
        size, grown = _count(best), None
        if not _count(ring):
            break
        pixels = [c for c, on in zip(crop.getdata(), ring.getdata()) if on]
        strip = Image.new("RGB", (len(pixels), 1))
        strip.putdata(pixels)
        for n, colour in sorted(strip.quantize(6).convert("RGB").getcolors(65536), reverse=True)[:4]:
            if n < 0.12 * len(pixels):
                continue
            got = field(colour, ring, 0.06 * len(pixels), 32)
            if got is None:
                continue
            both = _solid(_thin(_wide(ImageChops.lighter(best, got), 1), 1))
            if 1.03 * size < _count(both) < min(limit, 3.5 * size) and _count(both) > 0.92 * _count(_hull(both)):
                grown = both if grown is None else _solid(ImageChops.lighter(grown, both))
        if grown is None:
            break
        best = grown
    hull = _hull(best)
    if _count(best) < 0.6 * _count(hull):
        return None                                  # poszarpany kształt to wzór na opakowaniu, a nie metka
    return _wide(hull, 1 if s < 0.6 else 2), x1, y1, s


# Naklejki sklepu na zdjęciach (nie z opakowań)
_STICKER_RE = re.compile(r"mieszaj|dowolnie|dobieraj|gramatura|pojemnosc|^nowosc|rowniez w|lodowce|liczba|strzalow|kaliber|"
                         r"^czas$|efektu|^wysokosc|^\W*1 opak|^marka$|^aldi$|marka aldi|^hit!?$|^oferta!?$|dobra cena|wyjatkowa|"
                         r"^1?8\s?\+$|supercena|przy zakupie|za szt|za opak|\bsztuk|\btaniej|gratis|[tl]woje|\bniskie\b|^cen[yv]$|"
                         r"tylko w|supermarketach|z aplikacj|aplikacja|w zestawie|wielosztuka|kaucj|z zappka|^za \d|limitowany|"
                         r"sztuki? w|^hit$|^radio$|^cena|^extra cena|produkt dost|regale|chlodniczym")


_PLAIN_RE = re.compile(r"\W*(cena (za|przy|przed|regul|sprzed|bez kauc|poza)|najni[zs]sza|\d.*(zl|cena))")      # zdania z opisów, bez własnego pola


def stickers(lines, is_price, norm) -> List[Tuple[Rect, bool]]:
    """Napisy z metek i naklejek: (miejsce w pikselach strony, czy to cena); linie jednej plakietki także razem."""
    out, groups = [], []
    for l in lines:
        r = (l.x, l.y, l.x2, l.y2)
        if is_price(l):
            out.append((r, True))
        elif len(l.text) < 32 and _STICKER_RE.search(norm(l.text)) and not _PLAIN_RE.match(norm(l.text)):
            out.append((r, False))
            g = next((g for g in groups if r[0] < g[2] + 0.5 * l.h and g[0] < r[2] + 0.5 * l.h
                      and r[1] < g[3] + 0.9 * l.h and g[1] < r[3] + 0.9 * l.h), None)
            if g is None:
                groups.append(list(r) + [1])
            else:
                g[:] = [min(g[0], r[0]), min(g[1], r[1]), max(g[2], r[2]), max(g[3], r[3]), g[4] + 1]
    return out + [(tuple(g[:4]), False) for g in groups if g[4] > 1]


def round_sticker(image, r: Rect):
    """Okrągła, jednokolorowa naklejka wokół napisu r: (x1, y1, x2, y2) w pikselach strony albo None."""
    from .product_photo import blobs_in

    w, h = r[2] - r[0], r[3] - r[1]
    cx, cy, m = (r[0] + r[2]) / 2, (r[1] + r[3]) / 2, 1.8 * max(w, 2.5 * h)
    x1, y1, x2, y2 = int(max(0, cx - m)), int(max(0, cy - m)), int(min(image.width, cx + m)), int(min(image.height, cy + m))
    if min(x2 - x1, y2 - y1) < 12:
        return None
    crop = image.crop((x1, y1, x2, y2))
    s = min(1.0, 72 / max(crop.size))
    crop = crop.resize((round(crop.width * s), round(crop.height * s)))
    t = tuple(int(v) for v in ((r[0] - x1) * s, (r[1] - y1) * s, (r[2] - x1) * s + 1, (r[3] - y1) * s + 1))
    colour = max(crop.crop(t).quantize(3).convert("RGB").getcolors(65536))[1]
    if min(colour) > 225:
        return None
    for b in blobs_in(_near(crop, colour, 40), 40):
        bw, bh = b.box[2] - b.box[0], b.box[3] - b.box[1]
        if (b.box[0] <= 0 or b.box[1] <= 0 or b.box[2] >= crop.width or b.box[3] >= crop.height or not 0.85 < bw / bh < 1.18
                or not (b.box[0] < (t[0] + t[2]) / 2 < b.box[2] and b.box[1] < (t[1] + t[3]) / 2 < b.box[3])):
            continue
        shape = _draw(crop.size, [b])
        hull = _count(_hull(shape))
        if 0.72 < hull / (bw * bh) < 0.84 and b.area > 0.5 * hull:      # koło zajmuje pi/4 swojego kwadratu
            return (x1 + (b.box[0] - 0.7) / s, y1 + (b.box[1] - 0.7) / s, x1 + (b.box[2] + 0.7) / s, y1 + (b.box[3] + 0.7) / s)
    return None


def _shrink(im, side: int):
    s = min(1.0, side / max(im.size))
    return im.resize((max(1, round(im.width * s)), max(1, round(im.height * s))))


def _rounded(size, radius: int):
    from PIL import Image, ImageDraw

    out = Image.new("L", size)
    ImageDraw.Draw(out).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius, fill=255)
    return out


def _hard(mask, level: int = 127):
    return mask.point(lambda v: 255 if v > level else 0)


class Cutter:
    """Wycina produkty z jednej strony gazetki.

    tags: napisy z metek i naklejek (z funkcji stickers), lines: wszystkie inne napisy, captions: same opisy obok produktów
    (te trzy w pikselach strony), cuts: opisy i metki wycięte już z przedmiotów (na siatce strony).
    """

    def __init__(self, image, grid: int, tags: Sequence[Tuple[Rect, bool]], lines: Sequence = (), cuts: Sequence[Rect] = (),
                 captions: Sequence[Rect] = (), segment: Callable = fine_mask):
        self.image, self.f, self.segment = image, image.width / grid, segment
        self.w, self.h = image.size
        self.tags, self.lines, self.cuts, self.captions = list(tags), list(lines), list(cuts), list(captions)
        self._panels: Dict[Rect, Optional[tuple]] = {}
        self._round: Dict[Rect, Optional[Rect]] = {}
        self.ours: Optional[Callable] = None
        self.part = 0.1                              # mniejszych kawałków nie rozdzielamy
        self.how: Dict[str, float] = {}               # miary ostatniego wycinka (patrz _measure)

    def _panel(self, r: Rect, price: bool):
        if r not in self._panels:
            got = (find_panel(self.image, r) or find_panel(self.image, r, 2.0)) if price else find_panel(self.image, r, 2.0, 12)
            if got is None and price:                # metka w kolorze tła: same cyfry z marginesem
                from PIL import Image
                w, h = r[2] - r[0], r[3] - r[1]
                got = Image.new("L", (round(1.24 * w), round(1.4 * h)), 255), round(r[0] - 0.12 * w), round(r[1] - 0.2 * h), 1.0
            self._panels[r] = got
        return self._panels[r]

    def _hole(self, window, side: float, blob, size=None):
        """Metki i naklejki w oknie: maska podanej wielkości (domyślnie wielkości okna)."""
        from PIL import Image

        x1, y1, x2, y2 = window
        out = Image.new("L", size or (x2 - x1, y2 - y1))
        k = out.width / (x2 - x1)
        for r, price in self.tags:
            if r[0] > x2 + 60 or r[2] < x1 - 60 or r[1] > y2 + 60 or r[3] < y1 - 60:
                continue
            got = self._panel(r, price)
            if got:
                mask, x, y, s = got
                big = mask.resize((max(1, round(mask.width * k / s)), max(1, round(mask.height * k / s))))
                out.paste(255, (round((x - x1) * k), round((y - y1) * k)), big)
        if out.getbbox():                            # metka z kilku pól: bez szpar między nimi
            small = _hard(_shrink(out, 256), 60)
            small = _thin(_wide(small, 4), 4)
            out = _hard(small.resize(out.size), 100)
        rings = []
        for l in self.lines:
            r = (l.x, l.y, l.x2, l.y2)
            if not (x1 < l.cx < x2 and y1 < l.cy < y2) or l.w > 0.4 * side or len(l.text) > 16:
                continue
            if r not in self._round:
                self._round[r] = round_sticker(self.image, r)
            c = self._round[r]
            if c and c[2] - c[0] < 0.4 * side:
                rings.append(tuple((v - o) * k for v, o in zip(c, (x1, y1, x1, y1))))
        if rings:
            self._stick_out(rings, window, blob, out)
        return out

    def _stick_out(self, rings, w, blob, out) -> None:
        """Dorysowuje do metek okrągłe naklejki. Naklejka wystaje poza produkt; koło w całości na opakowaniu to jego nadruk."""
        from PIL import Image, ImageChops, ImageDraw

        k = 160 / out.width
        size = (160, max(8, round(k * out.height)))
        circles = Image.new("L", size)
        for c in rings:
            ImageDraw.Draw(circles).ellipse(tuple(v * k for v in c), fill=255)
        rest = _hull(ImageChops.subtract(self._rough([blob], w, size), circles))
        for c in rings:
            one = Image.new("L", size)
            ImageDraw.Draw(one).ellipse(tuple(v * k for v in c), fill=255)
            if _count(ImageChops.subtract(one, rest)) > 0.12 * _count(one):
                ImageDraw.Draw(out).ellipse(c, fill=255)

    def _flat(self, blob) -> bool:
        """Prostokąt strony albo panel ze zdjęciem (także z wyciętymi opisami), a nie obrys przedmiotu."""
        if blob.whole:
            return True
        box = tuple(int(v) for v in blob.box)
        size = (box[2] - box[0], box[3] - box[1])
        w = tuple(v * self.f for v in box)
        from PIL import ImageChops
        full = ImageChops.lighter(self._rough([blob], w, size), self._cuts(w, size))
        return _count(full) > 0.93 * size[0] * size[1]

    def panel(self) -> bool:
        """Czy na ostatnim wycinku jest opis ze strony: to panel z ceną, a nie sam produkt."""
        return self.how.get("notes", 0) > 0.035 and self.how["lines"] > 2 or self.how.get("notes", 0) > 0.18

    def framed(self) -> bool:
        """Czy ostatnie zdjęcie to kadr ze strony, a nie wycięty przedmiot."""
        return self.how.get("way") == "scene"

    def hidden(self) -> bool:
        """Czy metki zasłaniały tyle produktu, że nie wiadomo, co pod nimi jest."""
        return self.how.get("gone", 0) > (0.45 if self.how.get("way") == "fine" else 0.19)

    def cut(self, blob, others=(), words=(), spot=None, size: int = SIZE, ours: Optional[Callable] = None):
        """Kwadrat z produktem: sam przedmiot na bieli, a gdy nie da się go oddzielić, kadr na cały kwadrat."""
        self.ours = ours                             # prostokąty przedmiotów (na siatce) -> które są z tej oferty
        got = self._best(blob, others, words)
        self.how = got[2] if got else {"way": "scene"}
        if got and self.panel():
            clean = self._off_panel(*got)
            if clean:
                got, self.how = clean, clean[2]
        if got:
            self.how["part"] = self._part(got[1], blob)
            return self.compose(got[0], got[1], size)
        return self.scene(blob, spot, size) if self._flat(blob) else None

    def scrap(self) -> bool:
        """Czy zostało tylko małe miejsce z dużego przedmiotu: sama nakrętka z przezroczystej butelki."""
        return self.how.get("part", 1) < 0.1

    def _part(self, mask, blob) -> float:
        """Jaką część prostokąta przedmiotu zajmuje prostokąt wycinka."""
        w, box = self.how["window"], _hard(mask).getbbox() or (0, 0, 0, 0)
        kx, ky = (w[2] - w[0]) / mask.width / self.f, (w[3] - w[1]) / mask.height / self.f
        x1, y1, x2, y2 = blob.box
        return (box[2] - box[0]) * kx * (box[3] - box[1]) * ky / max(1, (x2 - x1) * (y2 - y1))

    def _best(self, blob, others, words):
        """(wycinek, maska) najlepszego spojrzenia albo None, gdy lepszy będzie kadr ze strony."""
        found, flat = [], self._flat(blob)
        looks = [(0.10, True), (0.05, False), (0.25, True)] + ([(0.6, True)] if blob.whole else [])
        if flat and not blob.whole and self._printed_on(blob) > 0.05:
            looks.insert(0, (-0.03, True))           # panel z opisem: z bliska widać sam produkt
        for margin, filled in looks:
            got = self.silhouette(blob, others, words, margin, filled)
            if got is None:
                continue
            picture, mask, cover, extra, clipped, how = got
            if flat and (cover < 0.8 or margin < 0 or blob.whole):      # przedmiot ma się w panelu cały mieścić
                small = _hard(_shrink(mask, 128))
                if cover > 0.28 and not clipped and _count(small) > 0.6 * _count(_hull(small)):
                    return picture, mask, how
            elif cover > 0.8 and extra < (0.6 if flat else 0.35):
                return picture, mask, how
            else:
                found.append((cover - 0.4 * extra, picture, mask, how))
        if flat:
            return None
        best = max(found, key=lambda t: t[0], default=None)
        return best[1:] if best and best[0] > 0.6 else self._coarse(blob)

    def _printed_on(self, blob) -> float:
        """Jaką część prostokąta przedmiotu zajmują opisy i metki."""
        x1, y1, x2, y2 = blob.box
        return sum(max(0, min(x2, r[2]) - max(x1, r[0])) * max(0, min(y2, r[3]) - max(y1, r[1])) for r in self.cuts) / (
            (x2 - x1) * (y2 - y1))

    def silhouette(self, blob, others=(), words=(), margin: float = 0.1, filled: bool = True):
        """(wycinek bez metek, maska produktu, jaka część przedmiotu ze strony jest w masce, ile jest
        ponad niego, czy ucięty) albo None."""
        from PIL import ImageChops, ImageFilter

        box = [v * self.f for v in blob.box]
        side = max(box[2] - box[0], box[3] - box[1])
        grow = [margin * side] * 4
        for attempt in range(3):
            w, crop, hole = self._window(blob, grow, side)
            clean = fill_in(crop, hole) if filled and hole.getbbox() else crop
            rough = self._rough([blob], w, crop.size)
            foreign = self._rough(others, w, crop.size) if others else None
            state = {}

            def choose(ids):
                return self._mine(ids, rough, foreign, hole, words, w, state, blob.whole)

            mask = self.segment(clean, choose)
            if mask is None:
                return None
            touch = self._touch(mask, w)
            if attempt == 2 or not any(touch) or state.get("tight"):
                break
            grow = [g + 0.22 * side if t else g for g, t in zip(grow, touch)]
        if state.get("tight"):                       # sklejone z sąsiadem: tylko nasza część
            mask = ImageChops.darker(mask, _hard(state["tight"].resize(mask.size)).filter(ImageFilter.GaussianBlur(1)))
        mask = self._tidy(mask, rough)
        if mask is None:
            return None
        mask = ImageChops.subtract(mask, self._captions(w, mask, rough, hole))
        mask = self._tidy(self._complete(mask, hole), rough, hole)
        if mask is None:
            return None
        near = rough.resize((128, 128), 0)
        if self.ours:
            mask, away = self._without_neighbours(mask, w)
            if away:
                near = ImageChops.subtract(near, away.resize((128, 128), 0))
        near = ImageChops.subtract(near, hole.resize((128, 128), 0))
        ours = ImageChops.subtract(_hard(mask.resize((128, 128))), hole.resize((128, 128), 0))
        both, area = _count(ImageChops.darker(near, ours)), max(1, _count(near))
        cover, extra = both / area, (_count(ours) - both) / area
        clipped = bool(state.get("tight")) or any(self._touch(mask, w)) or margin >= 0 and self._leaves(mask, w, blob)
        how = {**self._measure(crop, mask, hole, w), "way": "fine", "window": w, "cover": cover, "extra": extra, "clipped": clipped}
        return self._repaint(crop, mask, hole), mask, cover, extra, clipped, how

    def _without_neighbours(self, mask, w):
        """Rozdziela przedmioty stykające się wąskim przesmykiem i zostawia te, które self.ours uzna za nasze."""
        from PIL import ImageChops, ImageFilter

        from .product_photo import blobs_in
        small = _hard(_shrink(mask, 192))
        area = _count(small)
        for r in (0, 3, 6, 9, 13):
            thin = _thin(small, r) if r else small
            parts = blobs_in(thin, self.part * area)
            if len(parts) > 1:
                break
        else:
            return mask, None
        kx, ky = (w[2] - w[0]) / small.width / self.f, (w[3] - w[1]) / small.height / self.f
        boxes = [(w[0] / self.f + (p.box[0] - r) * kx, w[1] / self.f + (p.box[1] - r) * ky,
                  w[0] / self.f + (p.box[2] + r) * kx, w[1] / self.f + (p.box[3] + r) * ky) for p in parts]
        keep = self.ours(boxes)
        if all(keep):
            return mask, None
        ours = _wide(_draw(small.size, [p for p, ok in zip(parts, keep) if ok]), r + 1)
        away = _wide(_draw(small.size, [p for p, ok in zip(parts, keep) if not ok]), r + 1)
        ours = ImageChops.subtract(ours, away).resize(mask.size).filter(ImageFilter.GaussianBlur(2))
        return ImageChops.darker(mask, _hard(ours).filter(ImageFilter.GaussianBlur(1))), away

    def _measure(self, crop, mask, hole, w) -> Dict[str, float]:
        """Jak dobry jest wycinek: ile zakrywała metka, ile na nim opisów ze strony."""
        gone, rough = self._patch(crop, mask, hole)
        size = _shrink(mask, 128).size
        ours, notes = _hard(mask.resize(size)), _draw(size, [])
        from PIL import ImageChops, ImageDraw
        kx, ky, d, n = size[0] / (w[2] - w[0]), size[1] / (w[3] - w[1]), ImageDraw.Draw(notes), 0
        for x1, y1, x2, y2 in self.captions:
            x, y = ((x1 + x2) / 2 - w[0]) * kx, ((y1 + y2) / 2 - w[1]) * ky
            if 0 <= x < size[0] and 0 <= y < size[1] and ours.getpixel((int(x), int(y))):
                n += 1
                d.rectangle(((x1 - w[0]) * kx, (y1 - w[1]) * ky, (x2 - w[0]) * kx, (y2 - w[1]) * ky), fill=255)
        return {"gone": gone, "rough": rough, "notes": _count(ImageChops.darker(notes, ours)) / max(1, _count(ours)), "lines": n}

    def _patch(self, crop, mask, hole):
        """Ile produktu zakrywała metka (część jego pola) i jak urozmaicony jest wokół niej: gładka łata na etykiecie razi."""
        from PIL import ImageChops, ImageStat

        size = (128, 128)
        ours, under = _hard(mask.resize(size)), _hard(hole.resize(size), 60)
        gone = _count(ImageChops.darker(ours, under)) / max(1, _count(ours))
        ring = ImageChops.darker(ImageChops.subtract(_wide(under, 6), under), ours)
        return gone, ImageStat.Stat(crop.resize(size).convert("L"), ring).stddev[0] if gone and _count(ring) else 0.0

    def _off_panel(self, picture, mask, how):
        """Zdejmuje z maski kolorowy panel, na którym stoi opis: pola w kolorze tła napisów, które się z nimi stykają."""
        from PIL import ImageChops, ImageDraw, ImageFilter

        from .product_photo import blobs_in
        w, small = how["window"], _shrink(picture.convert("RGB"), 256)
        ours = _hard(mask.resize(small.size))
        kx, ky = small.width / (w[2] - w[0]), small.height / (w[3] - w[1])
        gone = _draw(small.size, [])
        for r in self.captions:
            box = tuple(int(v) for v in ((r[0] - w[0]) * kx, (r[1] - w[1]) * ky, (r[2] - w[0]) * kx + 1, (r[3] - w[1]) * ky + 1))
            if box[0] < 0 or box[1] < 0 or box[2] > small.width or box[3] > small.height or not ours.crop(box).getbbox():
                continue
            if gone.crop(box).histogram()[0] == 0:
                continue
            ground = max(small.crop(box).quantize(3).convert("RGB").getcolors(65536))[1]
            text = _draw(small.size, [])
            ImageDraw.Draw(text).rectangle(box, fill=255)
            for b in blobs_in(_near(small, ground, 26), 12):
                at = tuple(map(int, b.box))
                one = _draw(small.size, [b])
                if _count(ImageChops.darker(one.crop(at), text.crop(at))) > 6:
                    gone = ImageChops.lighter(gone, one)
            gone = ImageChops.lighter(gone, text)
        left = _wide(_thin(ImageChops.subtract(ours, _wide(gone, 1)), 3), 3)
        parts = blobs_in(left, 0.04 * _count(ours))
        top = max((b.area for b in parts), default=0)
        if not 0.15 * _count(ours) < top:
            return None
        keep = _solid(_draw(small.size, [b for b in parts if b.area > 0.3 * top]))
        if _count(keep) > 0.93 * _count(ours):
            return None
        out = ImageChops.darker(mask, _hard(keep.resize(mask.size).filter(ImageFilter.GaussianBlur(2))).filter(ImageFilter.GaussianBlur(1)))
        return picture, out, {**self._measure(picture, out, _draw(mask.size, []), w), "way": "off panel", "window": w}

    def _leaves(self, mask, w, blob) -> bool:
        """Czy przedmiot dochodzi do brzegu panelu ze zdjęciem (blat, ramię modela), więc panel go ucina."""
        if blob.whole:
            return False
        size = (128, 128)
        inside = self._rough([blob], w, size)
        x1, y1, x2, y2 = inside.getbbox()
        ours = _hard(mask.resize(size))
        sides = ((x1, y1, x1 + 4, y2), (x1, y1, x2, y1 + 4), (x2 - 4, y1, x2, y2), (x1, y2 - 4, x2, y2))
        return any(_count(ours.crop(b)) > 0.12 * (b[2] - b[0]) * (b[3] - b[1]) for b in sides)

    def _window(self, blob, grow, side):
        box = [v * self.f for v in blob.box]
        w = (int(max(0, box[0] - grow[0])), int(max(0, box[1] - grow[1])),
             int(min(self.w, box[2] + grow[2])), int(min(self.h, box[3] + grow[3])))
        crop = _shrink(self.image.crop(w), WORK)
        return w, crop, _hard(self._hole(w, side, blob, crop.size), 60)

    def _repaint(self, crop, mask, hole):
        """Pod metką kolory samego produktu, bez tła."""
        from PIL import Image, ImageChops, ImageFilter

        if not ImageChops.multiply(hole, mask).getbbox():
            return crop
        gone, rough = self._patch(crop, mask, hole)
        if gone * rough < 0.5:                       # mała albo jednolita: wystarczą kolory z brzegów
            solid = ImageChops.subtract(_thin(_hard(mask, 200), 2), hole)
            if not solid.getbbox():
                return crop
            return Image.composite(fill_in(crop, ImageChops.invert(solid)), crop, hole.filter(ImageFilter.GaussianBlur(1)))
        wide = _wide(hole, 2)
        return Image.composite(patch_up(crop, wide, mask), crop, wide.filter(ImageFilter.GaussianBlur(1)))

    def _complete(self, mask, hole):
        """Kształt produktu pod metką: otoczka widocznej części i jej lustrzane odbicie, bez rogów samej metki."""
        from PIL import ImageChops, ImageFilter, ImageOps

        from .product_photo import blobs_in
        if not ImageChops.multiply(hole, mask).getbbox():
            return mask
        small = _hard(_shrink(mask, 256))
        gap = _wide(_hard(hole.resize(small.size), 60), 4)      # z paskiem wokół: cień i ramka metki
        allowed = added = sure = _draw(small.size, [])
        for b in blobs_in(small, 30):
            whole = _draw(small.size, [b])
            seen = _wide(_thin(ImageChops.subtract(whole, gap), 2), 2)
            parts = blobs_in(seen, 0.04 * b.area)
            if not parts or sum(p.area for p in parts) < 0.3 * b.area:
                continue
            seen = _draw(small.size, parts)
            box = seen.getbbox()
            mirror = _draw(small.size, [])
            mirror.paste(ImageOps.mirror(seen.crop(box)), box[:2])
            hull, tag = _hull(seen), _hard(hole.resize(small.size), 60)
            free = ImageChops.subtract(mirror, gap)
            alike = _count(ImageChops.darker(free, seen)) / max(1, _count(free))
            if alike > 0.88:                         # między widocznymi (albo odbitymi) bokami jest produkt
                sure = ImageChops.lighter(sure, ImageChops.darker(_across(ImageChops.lighter(seen, mirror)), gap))
            if alike > 0.95:                         # symetryczny (butelka, pudełko)
                hidden = _draw(small.size, [])       # czego nie widać po żadnej stronie, to z otoczki
                hidden.paste(ImageOps.mirror(gap.crop(box)), box[:2])
                shape = ImageChops.lighter(mirror, ImageChops.darker(hull, hidden))
                added = ImageChops.lighter(added, ImageChops.darker(mirror, tag))
            else:
                shape = ImageChops.lighter(hull, mirror)
                if _count(seen) > 0.93 * _count(ImageChops.subtract(hull, gap)) and _count(
                        ImageChops.darker(hull, tag)) < 0.12 * _count(seen):      # jedna wypukła paczka
                    added = ImageChops.lighter(added, ImageChops.darker(hull, tag))
                if alike > 0.88:
                    shape = ImageChops.lighter(shape, _across(shape))
            allowed = ImageChops.lighter(allowed, shape)
        if not allowed.getbbox():
            return mask
        allowed = ImageChops.lighter(self._held(allowed, small, gap), sure)
        added = ImageChops.lighter(ImageChops.darker(added, allowed), sure)
        added = added.resize(mask.size).filter(ImageFilter.GaussianBlur(1))
        mask = ImageChops.lighter(mask, added)
        allowed = _wide(allowed, 1).resize(mask.size).filter(ImageFilter.GaussianBlur(1))
        return ImageChops.composite(ImageChops.darker(mask, allowed), mask, gap.resize(mask.size))

    def _held(self, allowed, small, gap):
        """Bez łat, które stykają się z produktem tylko jednym bokiem: tam metka stała już obok niego."""
        from PIL import ImageChops

        from .product_photo import blobs_in
        seen = ImageChops.subtract(small, gap)
        patches = ImageChops.darker(allowed, gap)
        for b in blobs_in(patches, 12):
            one = _draw(small.size, [b])
            rim = ImageChops.subtract(_wide(one, 2), one)
            if _count(ImageChops.darker(rim, seen)) < 0.36 * _count(rim):
                allowed = ImageChops.subtract(allowed, one)
        return allowed

    def _coarse(self, blob):
        """Kształt z całej strony, gdy z bliska Vision widzi co innego; wycięte opisy i metki uzupełnia otoczka."""
        from PIL import ImageChops, ImageFilter

        box = [v * self.f for v in blob.box]
        side = max(box[2] - box[0], box[3] - box[1])
        w, crop, hole = self._window(blob, [0.02 * side] * 4, side)
        mask = self._rough([blob], w, crop.size)
        small = _shrink(mask, 256)
        reach = max(3, int(0.012 * max(small.size)))
        small = _thin(_wide(_hard(small), reach), reach)
        small = _hard(small.filter(ImageFilter.GaussianBlur(2)))
        mask = _hard(small.resize(mask.size).filter(ImageFilter.GaussianBlur(max(1, mask.width // 200))), 140)
        mask = ImageChops.lighter(mask, ImageChops.darker(_hull(_hard(_shrink(mask, 256))).resize(mask.size), hole))
        out = mask.filter(ImageFilter.GaussianBlur(1))
        return self._repaint(crop, mask, hole), out, {**self._measure(crop, out, hole, w), "way": "coarse", "window": w}

    def scene(self, blob, spot, size: int = SIZE):
        """Kadr ze strony na cały kwadrat, bez metek i opisów: warzywa luzem, ser na desce."""
        from PIL import Image

        from .product_photo import _free_rect, blobs_in
        x1, y1, x2, y2 = blob.box
        inset = 0 if blob.whole else 0.02 * min(x2 - x1, y2 - y1)       # panel ma zaokrąglone rogi i ramkę
        r = (x1 + inset, y1 + inset, x2 - inset, y2 - inset)
        w = tuple(int(v * self.f) for v in r)
        hole = self._hole(w, max(w[2] - w[0], w[3] - w[1]), blob)
        cuts = [tuple((v + o) / self.f for v, o in zip(b.box, (w[0], w[1], w[0], w[1]))) for b in blobs_in(hole, 30)]
        for l in self.lines:                         # napis wychodzący poza kadr jest ze strony, a nie z produktu
            x1, y1, x2, y2 = l.x / self.f, l.y / self.f, l.x2 / self.f, l.y2 / self.f
            if r[1] < (y1 + y2) / 2 < r[3] and max(x1, r[0]) < min(x2, r[2]) and max(0, r[0] - x1) + max(0, x2 - r[2]) > 0.25 * (x2 - x1):
                cuts.append((x1, y1, x2, y2))
        cuts += [c for c in self.cuts if c[0] < r[2] and c[2] > r[0] and c[1] < r[3] and c[3] > r[1]]
        if cuts:
            free = _free_rect(r, cuts, 2)
            if free and min(free[2] - free[0], free[3] - free[1]) > 0.5 * min(r[2] - r[0], r[3] - r[1]) and (
                    spot is None or free[0] < spot[0] < free[2] and free[1] < spot[1] < free[3]):
                r = free
        cx, cy = spot or ((r[0] + r[2]) / 2, (r[1] + r[3]) / 2)
        side = min(r[2] - r[0], r[3] - r[1])
        long = max(r[2] - r[0], r[3] - r[1])
        # Lekko podłużny kadr nie gubi końców produktu; bardzo wąski to butelka albo pudełko, które musi być widać całe
        long = side if long < 1.2 * side else long if long > 1.7 * side else min(long, 1.35 * side)
        width, height = (long, side) if r[2] - r[0] > r[3] - r[1] else (side, long)
        left, top = min(max(cx - width / 2, r[0]), r[2] - width), min(max(cy - height / 2, r[1]), r[3] - height)
        self.how["frame"] = (left, top, left + width, top + height)
        crop = self.image.crop(tuple(round(v * self.f) for v in self.how["frame"]))
        k = size / max(crop.size)
        crop = crop.resize((round(crop.width * k), round(crop.height * k)), Image.Resampling.LANCZOS)
        out = Image.new("RGB", (size, size), "white")
        out.paste(crop, ((size - crop.width) // 2, (size - crop.height) // 2), _rounded(crop.size, size // 16))
        return out

    def _rough(self, blobs, w, size):
        """Przedmioty z całej strony narysowane w oknie."""
        from PIL import Image, ImageDraw

        x1, y1 = int(w[0] / self.f), int(w[1] / self.f)
        x2, y2 = int(w[2] / self.f) + 1, int(w[3] / self.f) + 1
        out = Image.new("L", (x2 - x1, y2 - y1))
        d = ImageDraw.Draw(out)
        for b in blobs:
            for y, a, e in b.runs:
                d.line((a - x1, y - y1, e - 1 - x1, y - y1), fill=255)
        f = self.f
        return out.transform(size, Image.Transform.EXTENT,
                             (w[0] / f - x1, w[1] / f - y1, w[2] / f - x1, w[3] / f - y1), Image.Resampling.NEAREST)

    def _touch(self, mask, w):
        """Które boki okna przecina produkt (brzeg strony się nie liczy)."""
        W, H = mask.size
        strong = _hard(mask)
        sides = (strong.crop((0, 0, 2, H)), strong.crop((0, 0, W, 2)), strong.crop((W - 2, 0, W, H)), strong.crop((0, H - 2, W, H)))
        inner = (w[0] > 0, w[1] > 0, w[2] < self.w, w[3] < self.h)
        return [ok and _count(s) > 0.05 * s.width * s.height for ok, s in zip(inner, sides)]

    def _mine(self, ids, rough, foreign, hole, words, w, state, whole=False):
        """Numery przedmiotów z oferty; gdy przedmiot jest sklejony z cudzym, w state["tight"] zostaje przybliżony kształt."""
        from PIL import ImageChops

        size = ids.size
        rough, hole = rough.resize(size, 0), hole.resize(size, 0)
        reach = _wide(rough, 4)
        reach = ImageChops.lighter(reach, ImageChops.darker(self._cuts(w, size), _hull(rough)))
        chosen = {}
        for i in range(1, ids.getextrema()[1] + 1):
            one = ids.point(lambda v, i=i: 255 if v == i else 0)
            area = _count(ImageChops.subtract(one, hole))
            if not area:
                continue
            ours = _count(ImageChops.subtract(ImageChops.darker(one, reach), hole))
            if ours > 0.5 * area or ours > 0.4 * _count(rough):
                chosen[i] = (one, area, ours)
        chosen = self._named(chosen, words, w, size)
        total, inside = sum(c[1] for c in chosen.values()), sum(c[2] for c in chosen.values())
        if foreign is not None:
            foreign = ImageChops.subtract(_wide(foreign.resize(size, 0), 2), rough)
            if any(_count(ImageChops.darker(one, foreign)) > 0.1 * area for one, area, _ in chosen.values()):
                state["tight"] = ImageChops.subtract(ImageChops.lighter(reach, hole), foreign)
        if inside < (0.25 if whole else 0.6) * total:
            state["tight"] = reach
        return list(chosen)

    def _cuts(self, w, size):
        """Opisy i metki wycięte już z przedmiotu na całej stronie."""
        from PIL import Image, ImageDraw

        out = Image.new("L", size)
        d, kx, ky = ImageDraw.Draw(out), size[0] / (w[2] - w[0]), size[1] / (w[3] - w[1])
        for r in self.cuts:
            x1, y1, x2, y2 = (v * self.f for v in r)
            if x1 < w[2] and x2 > w[0] and y1 < w[3] and y2 > w[1]:
                d.rectangle(((x1 - w[0]) * kx - 3, (y1 - w[1]) * ky - 3, (x2 - w[0]) * kx + 3, (y2 - w[1]) * ky + 3), fill=255)
        return out

    def _captions(self, w, mask, rough, hole):
        """Opisy obok produktu, które Vision przykleił do niego; te na jego tle zostają."""
        from PIL import ImageChops, ImageDraw

        size = _shrink(mask, 256).size
        free = ImageChops.subtract(rough.resize(size, 0), _wide(hole.resize(size, 0), 4))
        out, near = _draw(size, []), _hull(_wide(_thin(_wide(free, 2), 7), 5))
        kx, ky = size[0] / (w[2] - w[0]), size[1] / (w[3] - w[1])
        for x1, y1, x2, y2 in self.captions:
            if x1 < w[2] and x2 > w[0] and y1 < w[3] and y2 > w[1]:
                one = _draw(size, [])
                ImageDraw.Draw(one).rectangle(((x1 - w[0]) * kx - 1, (y1 - w[1]) * ky - 1, (x2 - w[0]) * kx + 1, (y2 - w[1]) * ky + 1), fill=255)
                if _count(ImageChops.darker(one, near)) < 0.35 * _count(one):
                    out = ImageChops.lighter(out, one)
        return out.resize(mask.size)

    def _named(self, chosen, words, w, size):
        """Gdy na jednym z kilku przedmiotów jest nazwa oferty, odpadają te bez żadnego napisu (kieliszek, model) i inne smaki."""
        if len(chosen) < 2 or not words:
            return chosen
        kx, ky = size[0] / (w[2] - w[0]), size[1] / (w[3] - w[1])
        score = {}
        for i, (one, _, _) in chosen.items():
            seen, any_text = set(), False
            for l in self.lines:
                x, y = int((l.cx - w[0]) * kx), int((l.cy - w[1]) * ky)
                if 0 <= x < size[0] and 0 <= y < size[1] and one.getpixel((x, y)):
                    any_text = any_text or bool(re.search(r"[^\W\d_]{3}", l.text))
                    seen |= {n for n, match in enumerate(words) if match(l.text)}
            score[i] = (len(seen), any_text)
        top = max(n for n, _ in score.values())
        if not top:
            return chosen
        return {i: c for i, c in chosen.items() if score[i][0] == top or score[i][1] and top < 2}

    def _tidy(self, mask, rough, hole=None):
        """Bez okruchów: zostają kawałki, które są sporą częścią produktu i leżą w jego miejscu."""
        from PIL import ImageChops

        from .product_photo import blobs_in
        small = _hard(_shrink(mask, 256), 110)
        small = _wide(_thin(small, 1), 1)
        parts = blobs_in(small, 8)
        if not parts:
            return None
        top, near = max(b.area for b in parts), rough.resize(small.size, 0)
        if hole is not None:                         # kawałek z samej metki to nie produkt
            seen = ImageChops.subtract(small, hole.resize(small.size))
            parts = [b for b in parts if _count(ImageChops.darker(_draw(small.size, [b]), seen)) > 0.5 * b.area]
        keep = [b for b in parts if b.area > 0.05 * top
                and _count(ImageChops.multiply(_draw(small.size, [b]), near)) > 0.2 * b.area]
        if not keep:
            return None
        allowed = _wide(_draw(small.size, keep), 2).resize(mask.size)
        mask = ImageChops.darker(mask, allowed)
        return mask if hole is not None else mask.point(lambda v: max(0, min(255, round((v - 90) * 1.7))))

    def compose(self, picture, mask, size: int = SIZE):
        """Produkt pośrodku kwadratu, z równym marginesem."""
        from PIL import Image

        box = _hard(mask, 60).getbbox()
        if box is None:
            return None
        picture, mask = picture.crop(box), mask.crop(box)
        room = size * (1 - 2 * EDGE)
        k = min(ZOOM, room / max(picture.size))
        to = (max(1, round(picture.width * k)), max(1, round(picture.height * k)))
        white = Image.new("RGB", picture.size, "white")
        white.paste(picture, (0, 0), mask)
        out = Image.new("RGB", (size, size), "white")
        out.paste(white.resize(to, Image.Resampling.LANCZOS), ((size - to[0]) // 2, (size - to[1]) // 2))
        return out
