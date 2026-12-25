"""Zdjęcie produktu na stronie gazetki: prostokąt "x,y,w,h" do miniaturki oferty.

Apple Vision wycina ze strony przedmioty (maski pierwszego planu, ok. 20 ms na stronę), a stąd wiadomo, gdzie
stoją opisy, ceny i pinezki. Zostaje pytanie, który przedmiot należy do której oferty. Cudze zdjęcie jest gorsze
niż emoji, więc bez dowodu (nazwa na opakowaniu, pinezka, jednoznaczne sąsiedztwo) oferta zostaje bez zdjęcia.
Bez Vision (serwer na Linuksie) nic tu nie powstaje; miniaturki policzone na Macu działają wszędzie.
"""
import io
import re
import sys
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .normalizer import strip_accents
from .ocr import OcrLine, OcrPage
from .taxonomy import classify

Rect = Tuple[float, float, float, float]      # x1, y1, x2, y2 na siatce strony
GRID = 400                                    # szerokość strony na siatce masek
VERSION = 1                                   # zmień, gdy zmieniasz wyniki: miniaturki policzą się od nowa
MASK = 512                                    # maska z Vision ma zawsze 512 x 512


# ---------- maski z Vision ----------

def available() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import Quartz  # noqa: F401
        import Vision
    except ImportError:
        return False
    return hasattr(Vision, "VNGenerateForegroundInstanceMaskRequest")      # macOS 14+


def instance_mask(im):
    """Obraz "L": 0 = tło, 1..n = numer przedmiotu; None, gdy Vision niczego nie znalazł."""
    import objc

    with objc.autorelease_pool():                   # bez tego pamięć rosłaby przez cały sync
        return _vision_mask(im)


def _vision_mask(im):
    import Quartz
    import Vision
    from PIL import Image

    # Dane BMP, a nie CGImage: przy CGImage Vision nie zwalniał pamięci (4 MB na każde wywołanie)
    data = io.BytesIO()
    im.convert("RGB").save(data, "BMP")
    request = Vision.VNGenerateForegroundInstanceMaskRequest.alloc().init()
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data.getvalue(), None)
    ok, error = handler.performRequests_error_([request], None)
    if not ok:
        raise RuntimeError(f"Vision: {error}")
    for found in request.results() or []:
        buf = found.instanceMask()
        Quartz.CVPixelBufferLockBaseAddress(buf, 1)
        try:
            w, h = Quartz.CVPixelBufferGetWidth(buf), Quartz.CVPixelBufferGetHeight(buf)
            stride = Quartz.CVPixelBufferGetBytesPerRow(buf)
            raw = bytes(Quartz.CVPixelBufferGetBaseAddress(buf).as_buffer(stride * h))
        finally:
            Quartz.CVPixelBufferUnlockBaseAddress(buf, 1)
        return Image.frombytes("L", (w, h), raw, "raw", "L", stride)
    return None


# ---------- przedmioty ----------

@dataclass
class Blob:
    """Spójny kawałek maski: odcinki (y, x1, x2) na siatce strony."""
    runs: List[Tuple[int, int, int]]
    area: int = 0
    box: Rect = (0, 0, 0, 0)

    def __post_init__(self):
        self.area = sum(b - a for _, a, b in self.runs)
        self.box = (min(a for _, a, _ in self.runs), min(y for y, _, _ in self.runs),
                    max(b for _, _, b in self.runs), max(y for y, _, _ in self.runs) + 1)

    def has(self, x: float, y: float) -> bool:
        return any(ry == int(y) and a <= x < b for ry, a, b in self.runs)

    def distance(self, r: Rect) -> float:
        best = 1e9
        for y, a, b in self.runs:
            dx, dy = max(r[0] - b, a - r[2], 0), max(r[1] - y - 1, y - r[3], 0)
            best = min(best, dx * dx + dy * dy)
        return best ** 0.5

    def covered(self, r: Rect) -> int:
        """Ile pól prostokąta zajmuje przedmiot."""
        return sum(max(0, min(b, r[2]) - max(a, r[0])) for y, a, b in self.runs if r[1] <= y < r[3])


def blobs_in(mask, min_area: float) -> List[Blob]:
    """Spójne obszary jednego numeru (pola stykające się bokiem)."""
    w, h = mask.size
    data = mask.tobytes()
    parent: List[int] = []
    runs: List[Tuple[int, int, int]] = []

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    above: List[Tuple[int, int, int, int]] = []
    for y in range(h):
        row, here, j = data[y * w:(y + 1) * w], [], 0
        for m in re.finditer(rb"([^\x00])\1*", row):
            a, b, value, i = m.start(), m.end(), m.group(1)[0], len(runs)
            runs.append((y, a, b))
            parent.append(i)
            for pa, pb, pv, pi in above:
                if pv == value and pa < b and a < pb:
                    parent[find(i)] = find(pi)
            here.append((a, b, value, i))
        above = here
    groups: Dict[int, List[Tuple[int, int, int]]] = {}
    for i, run in enumerate(runs):
        groups.setdefault(find(i), []).append(run)
    out = [Blob(r) for r in groups.values()]
    return [b for b in out if b.area >= min_area]


# ---------- opisy i ceny ----------

_PRICE_RE = re.compile(r"\D{0,3}\d{1,3}(?P<sep>\s?[.,]\s?|\s)?\d{2}(?P<tail>\D{0,8}|\s*/\s?[1Il]?\s?\w{1,6}\.?)")
_SIZE_TAIL_RE = re.compile(r"\s*(g|gr|kg|ml|l|cl|cm|mm|m|w|%|szt|gb|kcal|kj)\b", re.I)
# Napisy z opisów i metek (nie z opakowań): nie są częścią zdjęcia
_LABEL_RE = re.compile(r"supercena|\bcena\b|\bceny\b|najni[zs]sza|obnizk|przy zakupie|\bzakup|regularna|z aplikacj|zappka|\bszt\b|"
                       r"rozne rodzaje|\btaniej|gratis|\d\s?zl\b|zl\s?/|/\s?(szt|kg|opak|100)|\d+[.,]\d{2}\s?/|tylko w|limit|"
                       r"mieszaj|dobieraj|dowolnie|twoje|\bniskie\b|oferta|sztuk\b|za szt|w zestawie|-\s?\d\d\s?%|supermarketach")
_ORPHAN_RE = re.compile(r"\d\s?zl\s?/|najni[zs]sza|rozne rodzaje|\d\s?(g|kg|ml|l|szt)\b.*\d[.,]\d\d|supercena|\d\s?% taniej")
_BADGE_RE = re.compile(r"supercena|przy zakupie|za szt|za opak|\bsztuk|\btaniej|gratis|mieszaj|dobieraj|dowolnie|twoje|\bniskie\b|"
                       r"^ceny$|tylko w|supermarketach|z aplikacj|regale chlod|produkt dost|w zestawie|nowosc|wielosztuka|kaucj")
_WEAK = {"rozne", "rodzaje", "produkt", "opak", "szt", "mix", "bez", "dla", "lub", "oraz", "luz", "waga", "extra", "polski",
         "polska", "swieze", "swiezy", "swieza", "klasa", "premium", "sztuka", "sztuk", "wybrane", "smaki", "duze", "duzy",
         "cena", "zakupie", "ser", "sok", "zel", "tea", "pod", "max", "bio", "eko", "xxl", "gaz", "led", "air", "duo", "big",
         "set", "new", "nowosc", "produkty", "produktu", "polska", "polski", "dobierz", "tylko", "cheese", "strzaly", "strzalow", "pxb", "pxg", "pxo", "pxp", "the", "and", "with", "kraj", "pochodzenia", "original", "classic", "smak", "smaku", "but", "puszka", "butelka"}


# Zawsze w opakowaniu z napisem
_PACKED = {"alkohol", "napoje", "kawa_herbata", "chemia", "kosmetyki", "zwierzeta", "przetwory", "sypkie", "tluszcze",
           "slodycze", "dziecko"}


def _norm(text: str) -> str:
    return strip_accents(text).lower()


def _tokens(text: str) -> List[str]:
    return [w for w in re.split(r"[^a-z]+", re.sub(r"['’`]", "", _norm(text))) if len(w) >= 3 and w not in _WEAK]


def _same_word(a: str, b: str) -> bool:
    """Słowo z nazwy i z opakowania: odmiana ("pierogi"/"pierogów") albo jedna litera źle odczytana."""
    if a == b:
        return True
    if min(len(a), len(b)) < 5:
        return False
    n = min(len(a), len(b))
    return a[:max(5, n - 2)] == b[:max(5, n - 2)] or SequenceMatcher(None, a, b).ratio() >= 0.84


def _is_price(line: OcrLine, page: OcrPage) -> bool:
    if line.h < page.width * 0.02:
        return False
    text = line.text.strip()
    m = _PRICE_RE.fullmatch(text)
    if not m and line.h > page.width * 0.045 and "%" not in text and "+" not in text:
        return bool(re.match(r"\d{2,4}\D?$", text))    # "39g": 3,99 z groszami zapisanymi małym drukiem
    if not m or _SIZE_TAIL_RE.match(m.group("tail")):
        return False
    # Małe "360" na butelce to nie cena; duże "1498" na metce już tak
    return bool(m.group("sep")) or text.rstrip("*/ ")[-1:] in "059" or line.h > page.width * 0.035


@dataclass
class Offer:
    """Opis oferty na stronie, po którym szukamy zdjęcia."""
    key: str
    name: str
    box: Optional[Rect] = None                      # opis z ceną
    pin: Optional[Tuple[float, float]] = None       # pinezka na zdjęciu (Dino)
    raw_text: str = ""
    words: List[str] = field(default_factory=list)


@dataclass
class Photo:
    box: str                                        # "x,y,w,h" w ułamkach strony
    why: str                                        # dowód: "pin", "text", "near"
    score: float = 0.0
    gap: float = 0.0                                # odstęp od opisu (w szerokościach strony)
    blob: Optional[Blob] = None


def _center_in(line: OcrLine, r: Rect, k: float) -> bool:
    return r[0] <= line.cx * k <= r[2] and r[1] <= line.cy * k <= r[3]


def _tag(small, r: Rect) -> Rect:
    """Metka z ceną: pole w kolorze tła cyfr, większe od nich najwyżej kilka razy; inaczej same cyfry z marginesem."""
    from PIL import ImageDraw

    w, h = r[2] - r[0], r[3] - r[1]
    pad = (r[0] - 0.12 * w, r[1] - 0.2 * h, r[2] + 0.12 * w, r[3] + 0.2 * h)
    x1, y1 = int(max(0, r[0] - w)), int(max(0, r[1] - 1.5 * h))
    x2, y2 = int(min(small.width, r[2] + w)), int(min(small.height, r[3] + 1.5 * h))
    if x2 - x1 < 3 or y2 - y1 < 3:
        return pad
    crop = small.crop((x1, y1, x2, y2))
    inside = small.crop((int(r[0]), int(r[1]), max(int(r[0]) + 1, int(r[2])), max(int(r[1]) + 1, int(r[3])))).quantize(4).convert("RGB")
    colour = max(inside.getcolors(65536) or [(1, (255, 255, 255))])[1]
    best = None
    for fx, fy in ((0.02, 0.5), (0.98, 0.5), (0.5, 0.02), (0.5, 0.98), (0.02, 0.05), (0.98, 0.95)):
        px, py = int(r[0] + fx * w - x1), int(r[1] + fy * h - y1)
        if not (0 <= px < crop.width and 0 <= py < crop.height):
            continue
        if sum(abs(a - b) for a, b in zip(crop.getpixel((px, py)), colour)) > 90:
            continue
        filled = crop.copy()
        ImageDraw.floodfill(filled, (px, py), (1, 254, 3), thresh=60)
        ours = filled.point(lambda v: v).getchannel("G").point(lambda v: 255 if v == 254 else 0)
        box = ours.getbbox()
        if not box:
            continue
        touches = (box[0] == 0) + (box[1] == 0) + (box[2] == crop.width) + (box[3] == crop.height)
        if touches or (box[2] - box[0]) * (box[3] - box[1]) > 6 * w * h:
            return pad                              # kolor tła strony, a nie metki
        if best is None or box[2] - box[0] > best[2] - best[0]:
            best = box
    if not best:
        return pad
    return (min(pad[0], best[0] + x1), min(pad[1], best[1] + y1), max(pad[2], best[2] + x1), max(pad[3], best[3] + y1))


def _gap(a: Rect, b: Rect) -> float:
    dx, dy = max(a[0] - b[2], b[0] - a[2], 0), max(a[1] - b[3], b[1] - a[3], 0)
    return (dx * dx + dy * dy) ** 0.5


class PagePhotos:
    """Przedmioty, opisy i ceny jednej strony."""

    MIN_AREA = 0.0022                               # mniejszy kawałek strony to ozdoba, nie zdjęcie
    NEAR = 0.035 * GRID                             # tyle może dzielić zdjęcie od jego opisu bez innego dowodu

    def __init__(self, image, page: OcrPage, offers: Sequence[Offer], mask=instance_mask,
                 vocabulary: Sequence[str] = ()):
        self.vocabulary = set(vocabulary)           # słowa z nazw wszystkich ofert sklepu (z words_of)
        self.image, self.page, self.offers, self.mask = image, page, list(offers), mask
        self.k = GRID / page.width
        self.w, self.h = GRID, max(1, round(page.height * self.k))
        self.small = image.convert("RGB").resize((self.w, self.h))
        self._labels()
        self.blobs = self._segment((0, 0, self.w, self.h))
        self._look_closer()
        self.photos = self._find()                   # {klucz oferty: Photo}; oferty bez pewnego zdjęcia są pominięte

    # --- opisy ---

    def _rect(self, l: OcrLine) -> Rect:
        return (l.x * self.k, l.y * self.k, l.x2 * self.k, l.y2 * self.k)

    def _labels(self) -> None:
        self.cut: List[Rect] = []                   # czego nie ma na zdjęciach: opisy, metki
        self.prices: List[Tuple[Rect, Optional[str]]] = []      # (metka, oferta albo None)
        self.pack: List[OcrLine] = []               # napisy na opakowaniach (i nagłówki)
        for o in self.offers:
            o.words = _tokens(o.name)
        self._badges()
        named = self._name_lines()
        for l in self.page.lines:
            r = self._rect(l)
            owners = [o for o in self.offers if o.box and _center_in(l, o.box, self.k)]
            if _is_price(l, self.page):
                r = _tag(self.small, r)
                self.cut.append(r)
                self.prices.append((r, owners[0].key if owners else None))
            elif l.cy < 0.065 * self.page.height:   # nagłówek strony
                self.cut.append((r[0] - 2, r[1] - 3, r[2] + 2, r[3] + 3))
            elif _LABEL_RE.search(_norm(l.text)) or id(l) in named:
                self.cut.append((r[0] - 1, r[1] - 1, r[2] + 1, r[3] + 1))
            else:
                self.pack.append(l)

    def _badges(self) -> None:
        """Plakietki wokół napisów ("SUPERCENA", "Twoje niskie ceny"): całe kolorowe pole, a nie same litery."""
        groups: List[Rect] = []
        for l in self.page.lines:
            if l.w > 0.3 * self.page.width or not _BADGE_RE.search(_norm(l.text)):
                continue
            r = self._rect(l)
            self.cut.append(_tag(self.small, r))
            i = next((i for i, g in enumerate(groups) if _gap(r, g) < 0.6 * (r[3] - r[1])), None)
            if i is None:
                groups.append(r)
            else:
                g = groups[i]
                groups[i] = (min(g[0], r[0]), min(g[1], r[1]), max(g[2], r[2]), max(g[3], r[3]))
                self.cut.append(_tag(self.small, groups[i]))

    def _name_lines(self) -> Dict[int, str]:
        """Linie opisów: {id linii: klucz oferty}. Ten sam napis na opakowaniu ("PALMOLIVE") to nie opis."""
        out: Dict[int, str] = {}
        for o in self.offers:
            if not o.box:
                continue
            inside = [l for l in self.page.lines if _center_in(l, o.box, self.k) and not _is_price(l, self.page)
                      and (not o.raw_text or l.text in o.raw_text)]
            sure = [l for l in inside if _LABEL_RE.search(_norm(l.text)) or len(l.text) > 24]
            for l in inside:
                twins = [m for m in inside if m is not l and _norm(l.text) in _norm(m.text)]
                near = sure or [m for m in inside if m not in twins and m is not l]
                if twins and near:
                    def away(line: OcrLine) -> float:
                        return min(_gap(self._rect(line), self._rect(m)) + 0.1 * min(abs(line.x - m.x), abs(line.x2 - m.x2)) * self.k
                                   for m in near if m is not line) if any(m is not line for m in near) else 0.0
                    if min(away(m) for m in twins) < away(l):
                        continue
                out[id(l)] = o.key
        return out

    # --- przedmioty ---

    def _segment(self, window: Rect) -> List[Blob]:
        """Przedmioty w oknie strony, bez opisów i metek."""
        from PIL import Image, ImageDraw, ImageFilter

        x1, y1, x2, y2 = int(max(0, window[0])), int(max(0, window[1])), int(min(self.w, window[2])), int(min(self.h, window[3]))
        if x2 - x1 < 8 or y2 - y1 < 8:
            return []
        f = self.image.width / self.w
        crop = self.image.crop((round(x1 * f), round(y1 * f), round(x2 * f), round(y2 * f)))
        crop.thumbnail((1024, 1024))
        found = self.mask(crop)
        if found is None:
            return []
        full = Image.new("L", (self.w, self.h))
        full.paste(found.resize((x2 - x1, y2 - y1), Image.Resampling.NEAREST), (x1, y1))
        draw = ImageDraw.Draw(full)
        for r in self.cut:
            draw.rectangle((int(r[0]), int(r[1]), int(r[2]), int(r[3])), fill=0)
        full = full.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.MaxFilter(3))
        return blobs_in(full, self.MIN_AREA * self.w * self.h)

    def _look_closer(self) -> None:
        """Vision na całej stronie gubi drobne przedmioty, więc oglądamy też jej zachodzące na siebie części."""
        w, h = 0.5 * self.w, 0.5 * self.h
        for i in range(3):
            for j in range(3):
                x, y = i * 0.5 * w, j * 0.5 * h
                self._add(self._segment((x, y, x + w, y + h)), (x, y, x + w, y + h))

    def _add(self, found: List[Blob], window: Rect) -> None:
        for b in found:
            cut_off = (b.box[0] <= window[0] + 1 and window[0] > 0 or b.box[1] <= window[1] + 1 and window[1] > 0
                       or b.box[2] >= window[2] - 1 and window[2] < self.w or b.box[3] >= window[3] - 1 and window[3] < self.h)
            known = sum(c.covered((a, y, e, y + 1)) for y, a, e in b.runs for c in self.blobs)
            if not cut_off and known < 0.15 * b.area:
                self.blobs.append(b)

    def clutter(self, b: Blob) -> float:
        """Jaką część prostokąta przedmiotu zajmują opisy i metki."""
        x1, y1, x2, y2 = b.box
        cut = sum(max(0, min(x2, r[2]) - max(x1, r[0])) * max(0, min(y2, r[3]) - max(y1, r[1])) for r in self.cut)
        return cut / ((x2 - x1) * (y2 - y1))

    def _unpack(self, b: Blob) -> List[Blob]:
        """Panel z opisem i zdjęciem Vision bierze czasem za jeden przedmiot; w środku panelu widzi już sam produkt."""
        if self.clutter(b) < 0.12:
            return [b]
        x1, y1, x2, y2 = b.box
        px, py = 0.03 * (x2 - x1), 0.03 * (y2 - y1)
        inside = [p for p in self._segment((x1 + px, y1 + py, x2 - px, y2 - py)) if p.area < 0.75 * b.area]
        return inside or [b]

    def _is_photo(self, b: Blob) -> bool:
        """Zdjęcie ma wiele odcieni; metka z ceną, kupon i puste tło mają jeden kolor na prawie całej powierzchni."""
        x1, y1, x2, y2 = b.box
        room = (x2 - x1) * (y2 - y1)

        def share(rects: List[Rect]) -> float:
            return sum(max(0, min(x2, r[2]) - max(x1, r[0])) * max(0, min(y2, r[3]) - max(y1, r[1])) for r in rects) / room

        digits = [self._rect(l) for l in self.page.lines if _is_price(l, self.page)]
        if self.clutter(b) > 0.3 or share(digits) > 0.12 or share([self._rect(l) for l in self.page.lines]) > 0.45:
            return False                             # metka, kupon albo sam napis
        colours: Dict[Tuple[int, int, int], int] = {}
        pixels = self.small.load()
        for y, a, e in b.runs[::2]:
            for x in range(a, e, 2):
                r, g, c = pixels[x, y]
                key = (r + 16 >> 5, g + 16 >> 5, c + 16 >> 5)
                colours[key] = colours.get(key, 0) + 1
        top, every = sorted(colours.values(), reverse=True), sum(colours.values())
        return sum(top[:2]) < 0.76 * every and sum(top[:4]) < 0.92 * every

    def words_on(self, b: Blob) -> List[str]:
        return [w for l in self.pack if b.has(l.cx * self.k, l.cy * self.k) for w in _tokens(l.text)]

    def _own_words(self, o: Offer) -> List[str]:
        """Słowa nazwy, których nie ma w nazwie żadnej innej oferty na stronie ("knorr" niczego nie rozstrzyga)."""
        others = [w for p in self.offers if p is not o and p.name != o.name for w in p.words]
        return [w for w in dict.fromkeys(o.words) if not any(_same_word(w, x) for x in others)]

    def proof(self, o: Offer, b: Blob) -> List[str]:
        """Własne słowa nazwy widoczne na opakowaniu (najmocniejszy dowód)."""
        if id(b) not in self._words:
            self._words[id(b)] = (b, self.words_on(b))       # b zostaje w słowniku, więc id się nie powtórzy
        return [w for w in self.own[o.key] if any(_same_word(w, p) for p in self._words[id(b)][1])]

    def _weight(self, o: Offer, b: Blob) -> float:
        """Siła dowodu: słowo z kilku opakowań ("chipsy") znaczy mniej niż z jednego."""
        return sum(1 / max(1, sum(w in self.proof(o, c) for c in self.blobs)) for w in self.proof(o, b))

    def _anchors(self) -> None:
        """Miejsca, przy których stoją zdjęcia: opis z ceną każdej oferty i ceny bez odczytanej oferty."""
        self.anchors: Dict[str, List[Rect]] = {}
        for i, (r, key) in enumerate(self.prices):
            self.anchors.setdefault(key or f"?{i}", []).append(r)
        named = self._name_lines()
        for l in self.page.lines:
            if id(l) in named:
                self.anchors.setdefault(named[id(l)], []).append(self._rect(l))
        for o in self.offers:
            if o.box and o.key not in self.anchors:
                twin = next((p.key for p in self.offers if p.box == o.box and p.key in self.anchors), None)
                self.anchors[o.key] = self.anchors[twin] if twin else [o.box]
        self._orphans()
        self.own = {o.key: self._own_words(o) for o in self.offers}
        self._words: Dict[int, Tuple[Blob, List[str]]] = {}

    def _orphans(self) -> None:
        """Drobny druk ("24,90 zł/kg") z dala od znanych opisów: produkt, którego oferty nie odczytano, też ma zdjęcie."""
        known = [r for rects in self.anchors.values() for r in rects] + [o.box for o in self.offers if o.box]
        groups: List[List[Rect]] = []
        for l in self.page.lines:
            r = self._rect(l)
            if not _ORPHAN_RE.search(_norm(l.text)) or l.w > 0.4 * self.page.width or l.cy > 0.93 * self.page.height:
                continue
            if any(_gap(r, k) < 0.05 * GRID for k in known):
                continue
            group = next((g for g in groups if any(_gap(r, k) < 0.03 * GRID for k in g)), None)
            if group is None:
                groups.append([r])
            else:
                group.append(r)
        for i, g in enumerate(groups):
            self.anchors[f"?t{i}"] = g

    def gap(self, key: str, b: Blob) -> float:
        """Odstęp opisu od zdjęcia; opis z tą samą metką co inny (dwa smaki) to jedno miejsce."""
        return min((b.distance(r) for r in self.anchors.get(key, [])), default=1e9)

    def _groups(self) -> Dict[str, str]:
        """Oferty z tego samego opisu (dwa smaki w jednej cenie) to jedna grupa — nie są dla siebie konkurencją."""
        first: Dict[Rect, str] = {}
        return {o.key: first.setdefault(o.box, o.key) if o.box else o.key for o in self.offers}

    # --- rozdzielanie sklejonych przedmiotów ---

    def _claims(self, b: Blob) -> set:
        """Kto może rościć sobie prawo do przedmiotu: pinezki, nazwy z opakowania, przylegające ceny."""
        out = {self.group[o.key] for o in self.offers if o.pin and b.has(*o.pin)}
        out |= {self.group[o.key] for o in self.offers if self.proof(o, b)}
        out |= {self.group.get(k, k) for k in self.anchors if self.gap(k, b) <= 3}
        return out

    def _split(self, b: Blob, depth: int = 0) -> List[Blob]:
        if depth >= 3 or len(self._claims(b)) < 2:
            return [b]
        x1, y1, x2, y2 = b.box
        px, py = 0.04 * (x2 - x1) + 3, 0.04 * (y2 - y1) + 3
        parts = [p for p in self._segment((x1 - px, y1 - py, x2 + px, y2 + py))
                 if sum(b.covered((a, y, e, y + 1)) for y, a, e in p.runs) > 0.6 * p.area]
        if len(parts) < 2:
            parts = self._cut_necks(b)
        if len(parts) < 2:
            return [b]
        return [q for p in parts for q in self._split(p, depth + 1)]

    def _cut_necks(self, b: Blob) -> List[Blob]:
        """Rozrywa przedmioty stykające się wąskim przesmykiem."""
        from PIL import Image, ImageChops, ImageDraw, ImageFilter

        x1, y1, x2, y2 = b.box
        whole = Image.new("L", (int(x2 - x1) + 2, int(y2 - y1) + 2))
        draw = ImageDraw.Draw(whole)
        for y, a, e in b.runs:
            draw.line((a - x1 + 1, y - y1 + 1, e - x1, y - y1 + 1), fill=1)
        thin = whole
        for step in range(1, 9):
            thin = thin.filter(ImageFilter.MinFilter(3))
            parts = blobs_in(thin, 0.12 * b.area)
            if len(parts) >= 2:
                break
        else:
            return []
        out = []
        for p in parts:
            one = Image.new("L", whole.size)
            d = ImageDraw.Draw(one)
            for y, a, e in p.runs:
                d.line((a, y, e - 1, y), fill=1)
            for _ in range(step):
                one = one.filter(ImageFilter.MaxFilter(3))
            for q in blobs_in(ImageChops.multiply(one.point(lambda v: 255 * v), whole.point(lambda v: 255 * v)), 1)[:1]:
                out.append(Blob([(int(y + y1 - 1), int(a + x1 - 1), int(e + x1 - 1)) for y, a, e in q.runs]))
        return out

    # --- miniaturka ---

    def _trim(self, mask, x1: int, y1: int, x2: int, y2: int):
        """Usuwa cienkie resztki kolorowej ramki wokół wyciętych metek."""
        from PIL import Image, ImageChops, ImageDraw, ImageFilter

        near = Image.new("L", mask.size)
        draw, kx, ky = ImageDraw.Draw(near), mask.width / (x2 - x1), mask.height / (y2 - y1)
        for r in self.cut:
            if _gap(r, (x1, y1, x2, y2)) == 0:
                draw.rectangle(((r[0] - x1 - 5) * kx, (r[1] - y1 - 5) * ky, (r[2] - x1 + 5) * kx, (r[3] - y1 + 5) * ky), fill=255)
        if near.getbbox() is None:
            return mask
        smooth = mask.resize((MASK // 4, MASK // 4)).filter(ImageFilter.MinFilter(9)).filter(
            ImageFilter.MaxFilter(11)).resize(mask.size)
        return ImageChops.composite(ImageChops.darker(mask, smooth), mask, near)

    def cutout(self, b: Blob, size: int = 160):
        """Kwadrat z samym produktem na białym tle: bez metek, opisów i kawałków sąsiednich produktów."""
        from PIL import Image, ImageChops, ImageDraw, ImageFilter

        f = self.image.width / self.w
        x1, y1, x2, y2 = b.box
        px, py = 0.05 * (x2 - x1) + 2, 0.05 * (y2 - y1) + 2
        x1, y1, x2, y2 = int(max(0, x1 - px)), int(max(0, y1 - py)), int(min(self.w, x2 + px)), int(min(self.h, y2 + py))
        rough = Image.new("L", (x2 - x1, y2 - y1))
        draw = ImageDraw.Draw(rough)
        for y, a, e in b.runs:
            draw.line((a - x1, y - y1, e - 1 - x1, y - y1), fill=255)
        rough = rough.filter(ImageFilter.MaxFilter(5))
        draw = ImageDraw.Draw(rough)
        for r in self.cut:
            draw.rectangle((int(r[0]) - x1, int(r[1]) - y1, int(r[2]) - x1, int(r[3]) - y1), fill=0)
        crop = self.image.crop((round(x1 * f), round(y1 * f), round(x2 * f), round(y2 * f))).convert("RGB")
        crop.thumbnail((1024, 1024))
        fine = self.mask(crop)
        whole = rough.resize((MASK, MASK), Image.Resampling.BILINEAR).point(lambda v: 255 if v > 127 else 0)
        if fine is not None:
            fine = ImageChops.multiply(fine.point(lambda v: 255 if v else 0).resize((MASK, MASK)), whole)
            # Z bliska Vision widzi czasem tylko część produktu — wtedy zostaje maska z całej strony
            if fine.histogram()[255] > 0.7 * b.area / rough.width / rough.height * MASK * MASK:
                whole = fine
        box = whole.getbbox()
        if box is None:
            return None
        kx, ky = crop.width / MASK, crop.height / MASK
        area = (int(box[0] * kx), int(box[1] * ky), max(1, round(box[2] * kx)), max(1, round(box[3] * ky)))
        whole = self._trim(whole, x1, y1, x2, y2)
        crop, alpha = crop.crop(area), whole.resize(crop.size, Image.Resampling.BILINEAR).crop(area)
        room = size - 8
        k = min(1.0, room / max(crop.size))           # nigdy nie powiększamy
        crop = crop.resize((max(1, round(crop.width * k)), max(1, round(crop.height * k))), Image.Resampling.LANCZOS)
        alpha = alpha.resize(crop.size, Image.Resampling.LANCZOS)
        out = Image.new("RGB", (size, size), "white")
        out.paste(crop, ((size - crop.width) // 2, (size - crop.height) // 2), alpha)
        return out

    # --- przydział ---

    def _find(self) -> Dict[str, Photo]:
        self._anchors()
        self.group = self._groups()
        self._add_missing()
        self.blobs = [q for b in self.blobs for p in self._split(b) for q in self._unpack(p) if self._is_photo(q)]
        self._merge_variants()
        return self._assign()

    def _merge_variants(self) -> None:
        """Dwa smaki tego samego produktu na jednym wspólnym zdjęciu: zdjęcie jest dobre dla obu."""
        for i, o in enumerate(self.offers):
            for p in self.offers[:i]:
                if not (o.pin and p.pin) or self.group[o.key] == self.group[p.key]:
                    continue
                if o.words[-1:] != p.words[-1:]:    # nazwa z Dino kończy się marką: inna marka to inny produkt
                    continue
                same = sum(any(_same_word(a, b) for b in p.words) for a in o.words)
                if 2 * same >= max(len(o.words), len(p.words), 1) and any(b.has(*o.pin) and b.has(*p.pin) for b in self.blobs):
                    old, new = self.group[o.key], self.group[p.key]
                    self.group = {k: new if g == old else g for k, g in self.group.items()}

    def _add_missing(self) -> None:
        """Wokół opisu, przy którym nie ma zdjęcia, patrzymy jeszcze raz."""
        for o in self.offers:
            places = [(o.pin[0], o.pin[1], o.pin[0], o.pin[1])] if o.pin else self.anchors.get(o.key, [])
            if not places:
                continue
            box = (min(r[0] for r in places), min(r[1] for r in places), max(r[2] for r in places), max(r[3] for r in places))
            if any(b.has(*o.pin) if o.pin else self.gap(o.key, b) <= self.NEAR for b in self.blobs):
                continue
            m = 0.26 * GRID
            window = (box[0] - m, box[1] - m, box[2] + m, box[3] + m)
            self._add(self._segment(window), window)

    def _photo(self, b: Blob, why: str, score: float) -> Optional[Photo]:
        x1, y1, x2, y2 = b.box
        w, h = x2 - x1, y2 - y1
        if b.area > 0.45 * self.w * self.h or max(w, h) > 6 * min(w, h):
            return None                              # tło całej strony albo pasek
        return Photo(",".join(f"{v:.4f}" for v in (x1 / self.w, y1 / self.h, w / self.w, h / self.h)), why, score, blob=b)

    ALONE = 0.1                                     # koszt opisu bez zdjęcia (w szerokościach strony)
    FAR = 0.085                                     # dalej od opisu niż tyle: tylko z nazwą na opakowaniu
    MARGIN = 0.03                                   # o tyle gorszy musi być przydział, w którym zdjęcie jest cudze

    MARGIN_NEAR = 0.055                             # samo sąsiedztwo to słabszy dowód

    def _cost(self, members: List[Offer], key: str, b: Blob) -> float:
        """Koszt przydziału zdjęcia opisowi: odstęp, a przy dowodzie (pinezka, nazwa na opakowaniu) dużo mniej."""
        pins = [o.pin for o in members if o.pin]
        if pins:
            away = min(b.distance((*p, *p)) for p in pins) / GRID
            return -0.5 if away == 0 else away * 3
        gap = min([self.gap(o.key, b) for o in members] or [self.gap(key, b)]) / GRID
        if self._at_edge(b):
            gap += 0.03                             # ucięte brzegiem strony są zwykle ozdoby
        return gap - 0.1 * min(2.0, max((self._weight(o, b) for o in members), default=0))

    def _at_edge(self, b: Blob) -> bool:
        return b.box[0] <= 1 or b.box[1] <= 1 or b.box[2] >= self.w - 1 or b.box[3] >= self.h - 1

    def _tiny(self, b: Blob) -> bool:
        """Mniejsze od produktów są ikonki przy metkach: telefon i karta sklepu."""
        return (b.box[2] - b.box[0]) * (b.box[3] - b.box[1]) < 0.006 * self.w * self.h

    def _assign(self) -> Dict[str, Photo]:
        """Najlepszy przydział zdjęć do wszystkich opisów i cen strony naraz: jedno zdjęcie — jeden opis.

        Oferta dostaje zdjęcie, gdy każdy przydział oddający je komuś innemu jest wyraźnie gorszy.
        """
        for o in self.offers:                       # opisy scalonych ofert też są ich wspólne
            if self.group[o.key] != o.key and o.key in self.anchors:
                rects = self.anchors.setdefault(self.group[o.key], [])
                rects += [r for r in self.anchors[o.key] if r not in rects]
        keys = list(dict.fromkeys([self.group[o.key] for o in self.offers] + [k for k in self.anchors if k.startswith("?")]))
        members = {k: [o for o in self.offers if self.group[o.key] == k] for k in keys}
        if not self.blobs:
            return {}
        costs = [[self._cost(members[k], k, b) for b in self.blobs] for k in keys]
        best, chosen = _match(costs, self.ALONE)
        out = {}
        for i, k in enumerate(keys):
            j = chosen[i]
            if j is None or not members[k]:
                continue
            b, cost = self.blobs[j], costs[i][j]
            weight = max(self._weight(o, b) for o in members[k])
            pinned = any(o.pin for o in members[k])
            gap = 0 if pinned else min(self.gap(o.key, b) for o in members[k]) / GRID
            if gap > (0.16 if weight > 1 else self.FAR) or self._foreign(members[k], b, weight):
                continue
            margin = min((_match(_forced(costs, n, j), self.ALONE)[0] - best for n in range(len(keys))
                          if n != i and costs[n][j] < cost + self.ALONE + self.MARGIN + 0.5), default=1.0)
            if margin < (self.MARGIN if pinned or weight else self.MARGIN_NEAR):
                continue
            if not pinned and not weight and (self._at_edge(b) or self._tiny(b) or self._other_product(members[k], b)):
                continue
            if self._crowded(keys, chosen, i, j):
                continue
            photo = self._photo(b, "pin" if pinned else "text" if weight else "near", margin)
            if photo:
                photo.gap = gap
                out.update({o.key: photo for o in members[k]})
        return out

    def _other_product(self, mine: List[Offer], b: Blob) -> bool:
        """Na opakowaniu są słowa z nazw innych ofert sklepu ("Lays"), a z tej ("Ciastka Hit") żadnego."""
        self.proof(mine[0], b)
        seen = set(self._words[id(b)][1])
        if any(classify(o.name) in _PACKED for o in mine) and not any(
                re.search(r"[^\W\d_]{3}", l.text) and b.has(l.cx * self.k, l.cy * self.k) for l in self.pack):
            return True                              # piwo bez żadnego napisu to szyszka z tła, a nie butelka
        if any(_same_word(w, s) for o in mine for w in o.words for s in seen):
            return False
        return any(len(w) >= 4 and w in self.vocabulary for w in seen)

    def _crowded(self, keys: List[str], chosen: List[Optional[int]], mine: int, blob: int) -> bool:
        """Do zdjęcia przylega też cudza cena, która nie ma bliższego zdjęcia: to kilka sklejonych produktów."""
        spare = 0 if keys[mine] in self.anchors else 1      # pinezka bez opisu: jedna z cen przy zdjęciu jest jej
        for n, k in enumerate(keys):
            if n == mine or k not in self.anchors:
                continue
            here = self.gap(k, self.blobs[blob])
            theirs = self.gap(k, self.blobs[chosen[n]]) if chosen[n] is not None else 1e9
            if here <= 0.008 * GRID and theirs > here + 0.03 * GRID:
                if spare <= 0:
                    return True
                spare -= 1
        return False

    def _foreign(self, mine: List[Offer], b: Blob, weight: float) -> bool:
        """Na zdjęciu widać nazwę innej oferty: to jej zdjęcie albo kilka produktów, których nie udało się rozdzielić."""
        words = {w for o in mine for w in o.words}
        for p in self.offers:
            other = [w for w in self.proof(p, b) if w not in words]
            if p not in mine and other and self._weight(p, b) >= max(weight, 0.5):
                return True
        return False


def _forced(costs: List[List[float]], row: int, col: int) -> List[List[float]]:
    """Te same koszty, ale kolumna należy do podanego wiersza."""
    out = [[c if n == row or j != col else 1e6 for j, c in enumerate(r)] for n, r in enumerate(costs)]
    out[row] = [c if j == col else 1e6 for j, c in enumerate(costs[row])]
    out[row][col] -= 1e3                            # wymusza przydział, ale jego koszt zaraz wraca do sumy
    return out


def _match(costs: List[List[float]], alone: float) -> Tuple[float, List[Optional[int]]]:
    """Najtańszy przydział wierszy do różnych kolumn (algorytm węgierski); wiersz bez kolumny kosztuje `alone`."""
    n, m = len(costs), len(costs[0]) + len(costs)
    table = [row + [alone] * n for row in costs]
    u, v, owner = [0.0] * (n + 1), [0.0] * (m + 1), [0] * (m + 1)
    for i in range(1, n + 1):
        owner[0], j0 = i, 0
        low, way, used = [1e18] * (m + 1), [0] * (m + 1), [False] * (m + 1)
        while owner[j0]:
            used[j0] = True
            i0, delta, j1 = owner[j0], 1e18, 0
            for j in range(1, m + 1):
                if used[j]:
                    continue
                cur = table[i0 - 1][j - 1] - u[i0] - v[j]
                if cur < low[j]:
                    low[j], way[j] = cur, j0
                if low[j] < delta:
                    delta, j1 = low[j], j
            for j in range(m + 1):
                if used[j]:
                    u[owner[j]] += delta
                    v[j] -= delta
                else:
                    low[j] -= delta
            j0 = j1
        while j0:
            owner[j0] = owner[way[j0]]
            j0 = way[j0]
    chosen: List[Optional[int]] = [None] * n
    total = 0.0
    for j in range(1, m + 1):
        if owner[j]:
            cost = table[owner[j] - 1][j - 1]
            total += cost + 1e3 if cost < -500 else cost
            if j <= m - n:
                chosen[owner[j] - 1] = j - 1
    return total, chosen


def words_of(names: Sequence[str]) -> set:
    return {w for n in names for w in _tokens(n)}
