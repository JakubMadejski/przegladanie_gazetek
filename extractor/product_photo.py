"""Zdjęcie produktu na stronie gazetki: prostokąt "x,y,w,h" do miniaturki oferty.

Apple Vision wycina ze strony przedmioty (maski pierwszego planu, ok. 20 ms na stronę), a stąd wiadomo, gdzie
stoją opisy, ceny i pinezki. Zostaje pytanie, który przedmiot należy do której oferty. Cudze zdjęcie jest gorsze
niż emoji, więc bez dowodu oferta zostaje bez zdjęcia. Dowody: pinezka, nazwa na opakowaniu (także przeczytana
z powiększenia), świeży produkt rozpoznany przez Vision ("kiwi"), miejsce w kafelku, jednoznaczne sąsiedztwo.
Gdy wiadomo, gdzie jest produkt, ale Vision go nie oddziela od tła, miniaturką jest prostokąt strony.
Samo wycinanie miniaturki jest w photo_cut.py.
Bez Vision (serwer na Linuksie) nic tu nie powstaje; miniaturki policzone na Macu działają wszędzie.
"""
import io
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .normalizer import strip_accents
from .ocr import OcrLine, OcrPage
from .photo_cut import SIZE, Cutter, fine_mask, masks_of, stickers
from .taxonomy import classify, noun_kind

Rect = Tuple[float, float, float, float]      # x1, y1, x2, y2 na siatce strony
GRID = 400                                    # szerokość strony na siatce masek
VERSION = 6                                   # zmień, gdy zmieniasz wyniki: miniaturki policzą się od nowa
MASK = 512                                    # maska z Vision ma zawsze 512 x 512


# ---------- maski z Vision ----------

def available() -> bool:
    if sys.platform != "darwin":
        return False
    try:
        import Quartz
        import Vision
    except ImportError:
        return False
    # PyObjC szuka nazw dopiero przy pierwszym użyciu i gubi się, gdy robi to kilka wątków naraz
    for name in ("CVPixelBufferLockBaseAddress", "CVPixelBufferUnlockBaseAddress", "CVPixelBufferGetBaseAddress",
                 "CVPixelBufferGetWidth", "CVPixelBufferGetHeight", "CVPixelBufferGetBytesPerRow", "CVPixelBufferRelease",
                 "CGImageSourceCreateWithURL", "CGImageSourceCreateImageAtIndex", "CGImageGetWidth", "CGImageGetHeight"):
        getattr(Quartz, name)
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


def image_labels(im) -> Dict[str, float]:
    """Co Vision rozpoznaje na zdjęciu: {"kiwi": 0.75, "fruit": 0.75, ...}."""
    import objc
    import Vision

    with objc.autorelease_pool():
        data = io.BytesIO()
        im.convert("RGB").save(data, "BMP")
        request = Vision.VNClassifyImageRequest.alloc().init()
        handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data.getvalue(), None)
        ok, error = handler.performRequests_error_([request], None)
        if not ok:
            raise RuntimeError(f"Vision: {error}")
        return {str(o.identifier()): float(o.confidence()) for o in request.results() or [] if o.confidence() > 0.05}


# ---------- przedmioty ----------

@dataclass
class Blob:
    """Spójny kawałek maski: odcinki (y, x1, x2) na siatce strony."""
    runs: List[Tuple[int, int, int]]
    area: int = 0
    box: Rect = (0, 0, 0, 0)
    whole: bool = False                             # prostokąt strony, a nie wycięty przedmiot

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
        x1, y1, x2, y2 = self.box
        if r[0] >= x2 or r[2] <= x1 or r[1] >= y2 or r[3] <= y1:
            return 0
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
_UNIT_LINE_RE = re.compile(r"\d\s?(g|kg|ml|l|szt)\.?\s?-\s?\d+[.,]\d\d\s?z")
_BADGE_RE = re.compile(r"supercena|przy zakupie|za szt|za opak|\bsztuk|\btaniej|gratis|mieszaj|dobieraj|dowolnie|twoje|\bniskie\b|"
                       r"^ceny$|tylko w|supermarketach|z aplikacj|regale chlod|produkt dost|w zestawie|nowosc|wielosztuka|kaucj")
_WEAK = {"rozne", "rodzaje", "produkt", "opak", "szt", "mix", "bez", "dla", "lub", "oraz", "luz", "waga", "extra", "polski",
         "polska", "swieze", "swiezy", "swieza", "klasa", "premium", "sztuka", "sztuk", "wybrane", "smaki", "duze", "duzy",
         "cena", "zakupie", "ser", "sok", "zel", "tea", "pod", "max", "bio", "eko", "xxl", "gaz", "led", "air", "duo", "big",
         "set", "new", "nowosc", "produkty", "produktu", "polska", "polski", "dobierz", "tylko", "cheese", "strzaly", "strzalow", "pxb", "pxg", "pxo", "pxp", "the", "and", "with", "kraj", "pochodzenia", "original", "classic", "smak", "smaku", "but", "puszka", "butelka",
         "piersi"}


# Zawsze w opakowaniu z napisem
_PACKED = {"alkohol", "napoje", "kawa_herbata", "chemia", "kosmetyki", "zwierzeta", "przetwory", "sypkie", "tluszcze",
           "slodycze", "dziecko"}


# Bez etykiety na zdjęciu widać tylko szyjkę albo kawałek pudełka
_LABELLED = {"alkohol", "napoje", "kawa_herbata", "chemia", "kosmetyki", "zwierzeta", "dziecko"}


# Świeże produkty bez opakowania: początek słowa z nazwy -> jak nazywa je Vision
_LOOKS = {
    "cytryn": ("lemon",), "limonk": ("lime",), "pomarancz": ("oranges",), "mandaryn": ("mandarine", "oranges"),
    "klementyn": ("mandarine", "oranges"), "grejpfrut": ("grapefruit",), "grapefruit": ("grapefruit",), "jabl": ("apple",),
    "gruszk": ("pear",), "banan": ("banana",), "winogron": ("grape",), "mango": ("mango",), "awokado": ("avocado",),
    "kiwi": ("kiwi",), "ananas": ("pineapple",), "granat": ("pomegranate",), "truskawk": ("strawberry",),
    "malin": ("raspberry",), "borowk": ("blueberry",), "pomidor": ("tomato",), "ogor": ("cucumber",),
    "papryk": ("bell_pepper", "pepper_veggie"), "ziemniak": ("potato",), "marchew": ("carrot",), "cebul": ("onion",),
    "czosn": ("garlic",), "burak": ("beet",), "buracz": ("beet",), "salat": ("lettuce",), "kapust": ("lettuce",),
    "brokul": ("broccoli",), "kalafior": ("cauliflower",), "pieczark": ("mushroom",), "rzodkiew": ("radish",),
    "melon": ("melon", "honeydew", "cantaloupe"), "arbuz": ("watermelon",), "sliwk": ("plum",), "jaj": ("egg",),
    "kielbas": ("sausage",), "parowk": ("sausage",), "kabanos": ("sausage",), "szynk": ("ham",), "bocz": ("bacon",),
    "loso": ("salmon",), "chleb": ("bread", "white_bread"), "bulk": ("bread", "bagel"), "bagiet": ("bread",),
}
_FRESH = {"owoce_warzywa", "mieso", "wedliny", "ryby", "jaja", "pieczywo"}
_PLANTS = {v for k, vs in _LOOKS.items() for v in vs} - {"egg", "sausage", "ham", "bacon", "salmon", "bread", "white_bread", "bagel"}
_DEAL_RE = re.compile(r"\s*(\d\s?\+\s?\d|-?\s?\d\d\s?%)")
_CYRILLIC = str.maketrans("ЗОз", "303")           # tak OCR czyta czasem cyfry
_COUPON_RE = re.compile(r"kupon|aplikacj|lojalno|aktywuj")
_BAKED_RE = re.compile(r"paczek|paczki|donut|rogal|drozdzowk|ciasto|chrust|faworki|eklerk|wafel tort|babka|makowiec|sernik")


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


def _looks_like(name: str) -> Tuple[str, ...]:
    """Etykiety Vision dla świeżego produktu ("Pomidory malinowe" to pomidor, a "Sok jabłkowy" nie jest jabłkiem)."""
    if classify(name) not in _FRESH:
        return ()
    return next((ids for w in re.split(r"[^a-z]+", _norm(name)) for stem, ids in _LOOKS.items() if w.startswith(stem)), ())


@dataclass
class Offer:
    """Opis oferty na stronie, po którym szukamy zdjęcia."""
    key: str
    name: str
    box: Optional[Rect] = None                      # opis z ceną
    pin: Optional[Tuple[float, float]] = None       # pinezka na zdjęciu (Dino)
    raw_text: str = ""
    price: Optional[float] = None
    place: Optional[str] = None                     # stały układ sklepu: zdjęcie "inside" (w kafelku), "right" (obok), "above"
    words: List[str] = field(default_factory=list)


@dataclass
class Photo:
    box: str                                        # "x,y,w,h" w ułamkach strony
    why: str                                        # dowód: "pin", "text", "near", "name", "shared", "tile", "square"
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
                 vocabulary: Sequence[str] = (), brands: Sequence[str] = (), read=None, look=None):
        self.brands = set(brands)                   # słowa zawsze pisane wielką literą (z brands_of)
        self.look = look                            # zdjęcie -> etykiety Vision (image_labels)
        self.read = read                            # (x1, y1, x2, y2) w pikselach strony -> linie OCR z powiększenia
        self.vocabulary = set(vocabulary)           # słowa z nazw wszystkich ofert sklepu (z words_of)
        self.image, self.page, self.offers, self.mask = image, page, list(offers), mask
        self.k = GRID / page.width
        self.w, self.h = GRID, max(1, round(page.height * self.k))
        self.small = image.convert("RGB").resize((self.w, self.h))
        self._seen: Dict[Tuple[int, int, int, int], List[Blob]] = {}
        self._labels()
        self.blobs = self._segment((0, 0, self.w, self.h))
        self._look_closer()
        self._labels_of: Dict[int, Tuple[Blob, Dict[str, float]]] = {}
        self._cutter: Optional[Cutter] = None
        self.missing: Dict[str, str] = {}           # {klucz oferty: dlaczego bez zdjęcia}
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
        named = {**self._name_lines(), **dict.fromkeys(self._unread_names(), "?")}
        for l in self.page.lines:
            r = self._rect(l)
            owners = [o for o in self.offers if o.box and _center_in(l, o.box, self.k)]
            if _is_price(l, self.page):
                r = self._tag(r)
                self.cut.append(r)
                self.prices.append((r, owners[0].key if owners else self._priced(l)))
            elif _DEAL_RE.match(l.text) and l.h > 0.025 * self.page.width and not any(
                    o.box and _gap(o.box, r) < 0.08 * GRID for o in self.offers):
                r = self._tag(r)
                self.cut.append(r)
                self.prices.append((r, None))        # "2+1", "-50%": oferta bez ceny, której nie ma na liście
            elif l.cy < 0.065 * self.page.height:   # nagłówek strony
                self.cut.append((r[0] - 2, r[1] - 3, r[2] + 2, r[3] + 3))
            elif _LABEL_RE.search(_norm(l.text)) or id(l) in named:
                self.cut.append((r[0] - 1, r[1] - 1, r[2] + 1, r[3] + 1))
            else:
                self.pack.append(l)

    def _tag(self, r: Rect) -> Rect:
        return _tag(self.small, r)

    def _priced(self, l: OcrLine) -> Optional[str]:
        """Metka poza opisami należy do najbliższej oferty z dokładnie tą ceną."""
        value = re.sub(r"\D", "", re.split(r"/", l.text)[0])
        r = self._rect(l)
        near = sorted((_gap(o.box, r), o.key) for o in self.offers
                      if o.box and o.price and f"{o.price:.2f}".replace(".", "") == value)
        return near[0][1] if near and near[0][0] < 0.12 * GRID else None

    def _badges(self) -> None:
        """Plakietki wokół napisów ("SUPERCENA", "Twoje niskie ceny"): całe kolorowe pole, a nie same litery."""
        groups: List[Rect] = []
        for l in self.page.lines:
            if l.w > 0.3 * self.page.width or not _BADGE_RE.search(_norm(l.text)):
                continue
            r = self._rect(l)
            self.cut.append(self._tag(r))
            i = next((i for i, g in enumerate(groups) if _gap(r, g) < 0.6 * (r[3] - r[1])), None)
            if i is None:
                groups.append(r)
            else:
                g = groups[i]
                groups[i] = (min(g[0], r[0]), min(g[1], r[1]), max(g[2], r[2]), max(g[3], r[3]))
                self.cut.append(self._tag(groups[i]))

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

    def _unread_names(self) -> List[int]:
        """Nazwy nad drobnym drukiem "100 g - 3,94 zł" z dala od znanych opisów: opis oferty, której nie odczytano."""
        out: List[int] = []
        wide = 0.012 * self.page.width
        for seed in self.page.lines:
            if not _UNIT_LINE_RE.search(_norm(seed.text)) or any(
                    o.box and _gap(o.box, self._rect(seed)) < 0.01 * GRID for o in self.offers):
                continue
            last = seed
            for _ in range(4):
                above = [l for l in self.page.lines if 0 < last.cy - l.cy < 1.9 * max(l.h, last.h) and 0.4 < last.h / max(1, l.h) < 1.7
                         and min(abs(l.x - last.x), abs(l.x2 - last.x2)) < wide and not _is_price(l, self.page)]
                if not above:
                    break
                last = max(above, key=lambda l: l.cy)
                out.append(id(last))
        return out

    # --- przedmioty ---

    def _segment(self, window: Rect) -> List[Blob]:
        """Przedmioty w oknie strony, bez opisów i metek."""
        x1, y1, x2, y2 = int(max(0, window[0])), int(max(0, window[1])), int(min(self.w, window[2])), int(min(self.h, window[3]))
        if x2 - x1 < 8 or y2 - y1 < 8:
            return []
        if (x1, y1, x2, y2) not in self._seen:
            self._seen[x1, y1, x2, y2] = self._segment_new(x1, y1, x2, y2)
        return list(self._seen[x1, y1, x2, y2])

    def _segment_new(self, x1: int, y1: int, x2: int, y2: int) -> List[Blob]:
        from PIL import Image, ImageDraw, ImageFilter

        f = self.image.width / self.w
        crop = self.image.crop((round(x1 * f), round(y1 * f), round(x2 * f), round(y2 * f)))
        crop.thumbnail((1024, 1024))
        found = self.mask(crop)
        if found is None:
            return []
        part = Image.new("L", (x2 - x1 + 4, y2 - y1 + 4))      # z marginesem, bo filtry gubią brzegi
        part.paste(found.resize((x2 - x1, y2 - y1), Image.Resampling.NEAREST), (2, 2))
        draw = ImageDraw.Draw(part)
        dx, dy = x1 - 2, y1 - 2
        for r in self.cut:
            if r[0] < x2 and r[2] > x1 and r[1] < y2 and r[3] > y1:
                draw.rectangle((int(r[0]) - dx, int(r[1]) - dy, int(r[2]) - dx, int(r[3]) - dy), fill=0)
        part = part.filter(ImageFilter.MinFilter(3)).filter(ImageFilter.MaxFilter(3))
        return [Blob([(y + dy, a + dx, b + dx) for y, a, b in p.runs])
                for p in blobs_in(part, self.MIN_AREA * self.w * self.h)]

    def _look_closer(self) -> None:
        """Vision na całej stronie gubi drobne przedmioty, więc oglądamy też jej zachodzące na siebie części."""
        w, h = 0.5 * self.w, 0.5 * self.h
        for i in range(3):
            for j in range(3):
                x, y = i * 0.5 * w, j * 0.5 * h
                self._add(self._segment((x, y, x + w, y + h)), (x, y, x + w, y + h))

    def _add(self, found: List[Blob], window: Rect) -> None:
        for b in found:
            known = sum(c.covered((a, y, e, y + 1)) for y, a, e in b.runs for c in self.blobs)
            if not self._cut_off(b, window) and known < 0.15 * b.area:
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
        return sum(1 / max(1, sum(w in self.proof(o, c) for c in self.blobs)) for w in self.proof(o, b)) + self._seems(o, b)

    def _seems(self, o: Offer, b: Blob) -> int:
        """Świeży produkt poznany na zdjęciu (1) albo inny niż w nazwie (-1); 0, gdy nic nie wiadomo."""
        ids = _looks_like(o.name) if self.look else ()
        if not ids:
            return 0
        if id(b) not in self._labels_of:
            picture = self.cutout(b)
            self._labels_of[id(b)] = (b, self.look(picture) if picture else {})
        seen = self._labels_of[id(b)][1]
        mine, other = max(seen.get(i, 0) for i in ids), max((v for i, v in seen.items() if i in _PLANTS - set(ids)), default=0)
        if mine >= 0.15 and mine >= other:
            return 1
        return -1 if other >= 0.3 and mine < 0.5 * other else 0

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
        self._tiles: Dict[int, Tuple[Blob, Optional[str]]] = {}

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
        if len(parts) < 2 and depth == 0:
            parts = self._parts(b)
        if len(parts) < 2:
            parts = self._cut_necks(b)
        if len(parts) < 2:
            return [b]
        return [q for p in parts for q in self._split(p, depth + 1)]

    def _parts(self, b: Blob) -> List[Blob]:
        """Z bliska Vision rozdziela produkty, które na całej stronie były jednym przedmiotem."""
        x1, y1, x2, y2 = b.box
        out: List[Blob] = []
        for share in (0.62, 0.45):
            w, h = max(share * (x2 - x1), 0.2 * GRID), max(share * (y2 - y1), 0.2 * GRID)
            nx, ny = max(1, round((x2 - x1) / w * 2) - 1), max(1, round((y2 - y1) / h * 2) - 1)
            for i in range(nx):
                for j in range(ny):
                    x = x1 - 4 + (x2 - x1 + 8 - w) * (i / (nx - 1) if nx > 1 else 0.5)
                    y = y1 - 4 + (y2 - y1 + 8 - h) * (j / (ny - 1) if ny > 1 else 0.5)
                    window = (x, y, x + w, y + h)
                    for p in self._segment(window):
                        if self._cut_off(p, window) or p.area > 0.75 * b.area:
                            continue
                        rows = [(a, y0, e, y0 + 1) for y0, a, e in p.runs]
                        if sum(map(b.covered, rows)) > 0.6 * p.area and sum(c.covered(q) for q in rows for c in out) < 0.15 * p.area:
                            out.append(p)
            if len(out) >= 2:
                break
        return out

    def _cut_off(self, b: Blob, window: Rect) -> bool:
        """Przedmiot dochodzi do brzegu okna, więc może być ucięty (brzeg strony się nie liczy)."""
        return (b.box[0] <= window[0] + 1 and window[0] > 0 or b.box[1] <= window[1] + 1 and window[1] > 0
                or b.box[2] >= window[2] - 1 and window[2] < self.w or b.box[3] >= window[3] - 1 and window[3] < self.h)

    def _cut_necks(self, b: Blob) -> List[Blob]:
        """Rozrywa przedmioty stykające się wąskim przesmykiem."""
        from PIL import Image, ImageChops, ImageDraw, ImageFilter

        x1, y1, x2, y2 = b.box
        whole = Image.new("L", (int(x2 - x1) + 2, int(y2 - y1) + 2))
        draw = ImageDraw.Draw(whole)
        for y, a, e in b.runs:
            draw.line((a - x1 + 1, y - y1 + 1, e - x1, y - y1 + 1), fill=1)
        thin = whole
        for step in range(1, 25):
            thin = thin.filter(ImageFilter.MinFilter(3))
            parts = blobs_in(thin, max(20, (0.12 if step < 9 else 0.05) * b.area))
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
        if b.whole:
            crop = self.image.crop((round(x1 * f), round(y1 * f), round(x2 * f), round(y2 * f))).convert("RGB")
            crop.thumbnail((size - 8, size - 8))
            out = Image.new("RGB", (size, size), "white")
            out.paste(crop, ((size - crop.width) // 2, (size - crop.height) // 2))
            return out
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

    def _make_cutter(self) -> Cutter:
        tags = stickers(self.page.lines, lambda l: _is_price(l, self.page), _norm)
        known, named = {r for r, _ in tags}, self._name_lines()
        lines = {(l.x, l.y, l.x2, l.y2): l for l in [*self.page.lines, *self.pack]}
        return Cutter(self.image, self.w, tags, [l for r, l in lines.items() if r not in known], self.cut,
                      [r for r, l in lines.items() if r not in known and (id(l) in named or _LABEL_RE.search(_norm(l.text)))],
                      fine_mask if self.mask is instance_mask else masks_of(self.mask))

    def portrait(self, key: str):
        """Miniaturka oferty: cały produkt bez metek i sąsiadów (photo_cut.py). None, gdy wyszłaby brzydka albo cudza:
        wtedy oferta nie ma zdjęcia, a powód zapisuje self.missing."""
        if self._cutter is None:
            self._cutter = self._make_cutter()
        o, photo = next(o for o in self.offers if o.key == key), self.photos[key]
        reason = self._read_tags(o, photo.blob)
        picture = None if reason else self._cut_out(o, photo.blob)
        if picture and self._cutter.panel():         # Vision wzięło cały panel z opisem: szukamy w nim samego produktu
            inner = self._inside(o, photo.blob)
            picture = inner and self._cut_out(o, inner.blob)
            if picture and self._cutter.panel():
                picture = None
            if picture:
                photo.box, photo.blob = inner.box, inner.blob
            else:
                reason = "produkt sklejony z opisem"
        if picture:
            reason = "produkt zasłonięty" if self._cutter.hidden() else "skrawek produktu" if self._cutter.scrap() else self._broken(o, photo)
            picture = None if reason else picture
        if picture is None:
            self.missing[key] = reason or "nieudany wycinek"
        return picture

    def _spot(self, o: Offer, b: Blob) -> Optional[Tuple[float, float]]:
        """Środek napisów z nazwą oferty na opakowaniu."""
        seen = [(l.cx * self.k, l.cy * self.k) for l in self.pack
                if _center_in(l, b.box, self.k) and any(_same_word(w, t) for w in o.words for t in _tokens(l.text))]
        return (sum(x for x, _ in seen) / len(seen), sum(y for _, y in seen) / len(seen)) if seen else None

    def _cut_out(self, o: Offer, b: Blob):
        others = {id(c): c for c in [*self.blobs, *(p.blob for p in self.photos.values() if not p.blob.whole)]
                  if c is not b and _gap(c.box, b.box) < 0.15 * GRID
                  and sum(b.covered((a, y, e, y + 1)) for y, a, e in c.runs) < 0.3 * c.area}
        words = [lambda text, w=w: any(_same_word(w, t) for t in _tokens(text)) for w in dict.fromkeys(o.words)]
        return self._cutter.cut(b, list(others.values()), words, o.pin or self._spot(o, b),      # kadr ma pokazać nazwę, a nie sąsiada
                                ours=self._judge(o)) or self.cutout(b, SIZE)

    def _read_tags(self, o: Offer, b: Blob) -> Optional[str]:
        """Metka z ceną, której nie widać w odczycie całej strony, zostałaby na zdjęciu: czytamy to miejsce z bliska."""
        if self.read is None:
            return None
        x1, y1, x2, y2 = b.box
        near = [l for l in self.page.lines if _gap(self._rect(l), b.box) < 0.02 * GRID]

        def coupon(lines: List[OcrLine]) -> bool:    # duży napis; mały znaczek "kupon" bywa obok dobrych zdjęć
            return any(re.search(r"kupon|aktywuj", _norm(l.text)) and (l.x2 - l.x) * self.k > 0.5 * (x2 - x1) and b.has(l.cx * self.k, l.cy * self.k)
                       for l in lines)
        if coupon(near):
            return "kupon"
        self._cutter.tags += [((l.x, l.y, l.x2, l.y2), True) for l in near if self._digits(l) and not _is_price(l, self.page)]
        tags = [(self._rect(l), re.sub(r"\D", "", l.text)) for l in near if _is_price(l, self.page)]
        lonely = [l for l in near if re.search(r"supercena|przy zakupie|^\W*1 ?(szt|opak|opa|kg)\b|\bcena z", _norm(l.text))
                  and not any(_gap(self._rect(l), r) < 0.05 * GRID for r, _ in tags)]
        if o.price and any(text.startswith(f"{o.price:.2f}".replace(".", "")) for _, text in tags) and not lonely:
            return None
        m = 0.03 * GRID
        lines = self.read(tuple(int(v / self.k) for v in (max(0, x1 - m), max(0, y1 - m), min(self.w, x2 + m), min(self.h, y2 + m))), 2)
        if coupon(lines):
            return "kupon"
        for l in lines:
            r = (l.x, l.y, l.x2, l.y2)
            if (_is_price(l, self.page) or self._digits(l)) and not any(
                    _gap(self._rect(l), t) == 0 for t, _ in tags):
                self._cutter.tags.append((r, True))
        return None

    def _digits(self, l: OcrLine) -> bool:
        """Źle odczytana duża cena: "3º2*"."""
        return l.h > 0.05 * self.page.width and bool(re.match(
            r"\W?\d[\dº°'’,.*]{1,4}$", l.text.strip().translate(_CYRILLIC)))

    def _broken(self, o: Offer, photo: Photo) -> Optional[str]:
        """Prostokąt strony (Vision nie widzi przedmiotu) jest dobry dla warzyw i chleba; opakowanie musi być na nim całe."""
        b = photo.blob
        if not self._cutter.framed():
            return "samo logo" if self._logo(b) else None
        frame = self._cutter.how["frame"]
        named = [l for l in self.pack if any(_same_word(w, t) for w in o.words for t in _tokens(l.text))]
        cut = [l for l in self.pack if self._sticks_out(l, frame)]
        if any(l in named for l in cut) and all(l in cut or not _center_in(l, frame, self.k) for l in named) or any(
                l.h * self.k > 0.2 * (frame[3] - frame[1]) for l in cut):
            return "ucięte opakowanie"
        if classify(o.name) in _LABELLED and photo.why == "square" and not any(_center_in(l, frame, self.k) for l in named):
            return "opakowanie bez nazwy"
        return None

    def _sticks_out(self, l: OcrLine, r: Rect) -> bool:
        """Napis przecięty brzegiem prostokąta."""
        x1, y1, x2, y2 = self._rect(l)
        inside = max(0, min(x2, r[2]) - max(x1, r[0])) * max(0, min(y2, r[3]) - max(y1, r[1]))
        return 0.15 < inside / max(1e-6, (x2 - x1) * (y2 - y1)) < 0.85

    def _logo(self, b: Blob) -> bool:
        """Mały przedmiot wypełniony jednym napisem to znak firmy przy ofercie, a nie jej produkt."""
        room = (b.box[2] - b.box[0]) * (b.box[3] - b.box[1])
        return room < 0.01 * self.w * self.h and b.box[2] - b.box[0] > 1.3 * (b.box[3] - b.box[1]) and any(
            (l.x2 - l.x) * self.k > 0.55 * (b.box[2] - b.box[0]) and l.h * self.k > 0.3 * (b.box[3] - b.box[1])
            for l in self.page.lines if _center_in(l, b.box, self.k))

    def _inside(self, o: Offer, b: Blob) -> Optional[Photo]:
        spot = o.pin or self._spot(o, b)
        found = spot and self._at_pin(o, spot, [p.pin for p in self.offers if p.pin and self.group[p.key] != self.group[o.key]])
        return found if found and found.blob.area < 0.8 * b.area else None

    def _judge(self, o: Offer):
        """Funkcja: prostokąty przedmiotów sklejonych na stronie -> które są z tej oferty (kosz cytryn, a nie awokado pod nim)."""
        mine = self.group.get(o.key, o.key)
        own = [(*o.pin, *o.pin)] if o.pin else self.anchors.get(o.key, [])
        rivals = [] if o.pin else [r for k, rects in self.anchors.items() if self.group.get(k, k) != mine for r in rects]
        theirs = {w for p in self.offers if self.group[p.key] != mine for w in p.words if not any(_same_word(w, x) for x in o.words)}
        ids = _looks_like(o.name) if self.look else ()
        if not ids and not rivals and not theirs:
            return None

        def sure(r: Rect) -> Optional[bool]:
            seen = {t for l in self.pack if _center_in(l, r, self.k) for t in _tokens(l.text)}
            if any(_same_word(w, t) for w in o.words for t in seen) or o.pin and _gap(r, own[0]) == 0:
                return True
            if any(_same_word(w, t) for w in theirs for t in seen):
                return False
            if ids:
                labels = self.look(self.image.crop(tuple(int(v / self.k) for v in r)))
                good = max(labels.get(i, 0) for i in ids)
                other = max((v for i, v in labels.items() if i in _PLANTS - set(ids)), default=0)
                return True if good > max(0.3, other) else False if other > max(0.3, 2 * good) else None
            return None

        def judge(boxes: List[Rect]) -> List[bool]:
            found = [sure(r) for r in boxes]
            if own and rivals:                       # bliżej cudzego opisu niż naszego, a inny kawałek odwrotnie
                away = [min(_gap(r, a) for a in own) - min(_gap(r, a) for a in rivals) for r in boxes]
                found = [d < max(min(away) + 0.06 * GRID, 0.03 * GRID) if ok is None else ok for ok, d in zip(found, away)]
            keep = [ok is not False for ok in found]
            return keep if any(keep) else [True] * len(boxes)
        return judge

    # --- przydział ---

    def _find(self) -> Dict[str, Photo]:
        self._anchors()
        self.group = self._groups()
        self._add_missing()
        self.coarse = list(self.blobs)
        self.blobs = self._products(self.blobs)
        found = len(self.blobs)
        self._add_missing()                          # zlepek albo tło odpadły: może z bliska widać sam produkt
        self.blobs[found:] = self._products(self.blobs[found:])
        self._merge_variants()
        photos = self._assign()
        if self._read_packs(photos):
            self.missing = {}
            self._words, self._tiles = {}, {}
            first, photos = photos, self._assign()
            used, left = {id(p.blob) for p in photos.values()}, {id(b) for b in self.blobs}
            for k, p in first.items():              # dokładniejszy odczyt ma dodawać zdjęcia, a nie zabierać pewne
                mine = [o for o in self.offers if o.key == k]
                if k not in photos and id(p.blob) in left - used and (p.why != "near" or not self._other_product(mine, p.blob)):
                    photos[k] = p
                    self.missing.pop(k, None)
        self._share(photos)
        self._by_name(photos)
        for o in self.offers:
            if o.key not in photos and o.box and o.place in ("inside", "right") and not o.pin:
                photo = self._in_tile(o, photos)
                if photo:
                    for p in self.offers:           # dwa smaki z jednego opisu
                        if self.group[p.key] == self.group[o.key]:
                            photos[p.key] = photo
                            self.missing.pop(p.key, None)
        if not self._right_page():
            return {k: p for k, p in photos.items() if p.why != "pin"}
        for o in self.offers:
            if o.pin and o.key not in photos:
                photo = self._at_pin(o, o.pin, [p.pin for p in self.offers if p.pin and self.group[p.key] != self.group[o.key]])
                if photo:
                    photos[o.key] = photo
                    self.missing.pop(o.key, None)
        return photos

    def _read_packs(self, photos: Dict[str, Photo]) -> bool:
        """Nazwy na opakowaniach w pobliżu ofert bez zdjęcia czytamy jeszcze raz z powiększenia."""
        if self.read is None:
            return False
        lost = [o for o in self.offers if o.key not in photos and not o.pin]
        unsure = {id(p.blob) for p in photos.values() if p.why == "near"}
        before, tags = len(self.pack), []
        for b in self.blobs:
            if id(b) in unsure or any(self.gap(o.key, b) < self.FAR * GRID for o in lost):
                x1, y1, x2, y2 = (round(v / self.k) for v in b.box)
                lines = [l for l in self.read((max(0, x1), max(0, y1), min(self.page.width, x2), min(self.page.height, y2)))
                         if not any(_center_in(l, c, self.k) for c in self.cut)]
                if self._printed(b, lines):
                    tags.append(b)
                self.pack += [l for l in lines if not _is_price(l, self.page) and not _LABEL_RE.search(_norm(l.text))]
        self.blobs = [b for b in self.blobs if not any(b is t for t in tags)]
        return len(self.pack) > before or bool(tags)

    def _share(self, photos: Dict[str, Photo]) -> None:
        """Sklejone zdjęcie kilku produktów jednej marki, otoczone ich opisami: dobre dla każdego z nich."""
        taken = {id(p.blob) for p in photos.values()}
        for b in self.blobs:
            if id(b) in taken:
                continue
            near = [k for k in self.anchors if self.gap(k, b) <= 0.035 * GRID]
            mine = [o for o in self.offers if o.key in near and o.key not in photos and not o.pin]
            if len(mine) < 2 or any(k.startswith("?") for k in near) or len(near) > len(mine):
                continue
            seen = set(self.words_on(b))
            if not all(any(_same_word(w, x) for w in o.words if not self.brands or w in self.brands for x in seen) for o in mine):
                continue
            if any(self.proof(p, b) for p in self.offers) and not all(self.proof(o, b) for o in mine):
                mine = [o for o in mine if self.proof(o, b)]      # widać nazwy produktów, a tego jednego nie
            photo = self._photo(b, "shared", 0.0)
            if photo:
                for o in mine:
                    photos[o.key] = photo
                    self.missing.pop(o.key, None)

    def _by_name(self, photos: Dict[str, Photo]) -> None:
        """Nazwa oferty na opakowaniu ("OREO"), którego Vision nie oddzielił od reszty strony, działa jak pinezka."""
        spots: Dict[str, Tuple[float, float]] = {}
        for o in self.offers:
            if o.key in photos or o.pin or o.key not in self.anchors:
                continue
            if len(o.words) == 1 and noun_kind(o.words[0]):
                continue                             # "Kawa": takie słowo jest też w nagłówkach
            words = [w for w in self.own[o.key] if len(w) >= 4]
            lines = [l for l in self.pack if any(_same_word(w, t) for w in words for t in _tokens(l.text)) and not self._paragraph(l)]
            near = sorted((min(_gap(self._rect(l), r) for r in self.anchors[o.key]), l.cx * self.k, l.cy * self.k) for l in lines)
            if near and near[0][0] < 0.25 * GRID:
                spots[o.key] = near[0][1:]
        for o in self.offers:
            if o.key not in spots:
                continue
            used = [p.blob for k, p in photos.items() if self.group[k] != self.group[o.key]]
            if any(b.has(*spots[o.key]) for b in used):
                continue
            others = [v for k, v in spots.items() if self.group[k] != self.group[o.key]]
            others += [((b.box[0] + b.box[2]) / 2, (b.box[1] + b.box[3]) / 2) for b in used]
            photo = self._at_pin(o, spots[o.key], others)
            if photo and photo.why == "square" and not self._clean(photo.blob, spots[o.key]):
                continue
            if photo and not any(b.covered(photo.blob.box) > 0.15 * b.area for b in used):
                photo.why = "name"
                photos[o.key] = photo
                self.missing.pop(o.key, None)

    def _paragraph(self, l: OcrLine) -> bool:
        """Napis z opisu, a nie z opakowania: nad nim albo pod nim stoją linie wyrównane do tego samego brzegu."""
        def beside(m: OcrLine) -> bool:
            return (m is not l and 0.6 < m.h / max(1, l.h) < 1.6 and abs(m.cy - l.cy) < 3.2 * l.h
                    and min(abs(m.x - l.x), abs(m.x2 - l.x2)) < 0.006 * self.page.width)
        return sum(map(beside, self.page.lines)) >= 2

    def _clean(self, b: Blob, spot: Tuple[float, float]) -> bool:
        """Prostokąt strony nadaje się na miniaturkę: nazwa nie przy brzegu, nie pasek, bez cen i opisów."""
        x1, y1, x2, y2 = b.box
        w, h = x2 - x1, y2 - y1
        if min(w, h) < 0.13 * GRID or max(w, h) > 2.2 * min(w, h) or not (
                0.1 < (spot[0] - x1) / w < 0.9 and 0.1 < (spot[1] - y1) / h < 0.9):
            return False
        lines = self.read(tuple(round(v / self.k) for v in b.box)) if self.read else []
        return not self._printed(b, lines) and not any(_is_price(l, self.page) for l in lines) and sum(map(self._paragraph, (
            l for l in self.page.lines if _center_in(l, b.box, self.k)))) < 3

    def _area(self, o: Offer) -> Rect:
        """Miejsce na zdjęcie wewnątrz kafelka: opis razem z ceną albo pole na prawo od opisu."""
        x1, y1, x2, y2 = o.box
        if o.place == "inside":
            return o.box
        right = min([p.box[0] for p in self.offers if p.box and p.box[0] >= x2 - 2 and p.box[1] < y2 and y1 < p.box[3]]
                    + [r[0] for r, key in self.prices if key is None and r[0] >= x2 + 0.05 * GRID and r[1] < y2 and y1 < r[3]]
                    + [self.w, x2 + 0.3 * GRID])
        return (x2, max(0, y1 - 0.06 * GRID), right - 2, min(self.h, y2 + 0.04 * GRID))

    def _in_tile(self, o: Offer, photos: Dict[str, Photo]) -> Optional[Photo]:
        """Vision nie widzi przedmiotu, ale w kafelku oferty jest pole bez napisów z czymś kolorowym."""
        used = [p.blob for p in photos.values()]
        cuts = [c for c in self.cut] + [self._rect(l) for l in self.page.lines if _LABEL_RE.search(_norm(l.text))]
        r = _free_rect(self._area(o), cuts)
        if r is None or min(r[2] - r[0], r[3] - r[1]) < 0.09 * GRID or any(b.covered(r) > 0.1 * b.area for b in used):
            return None
        r = self._content(r)
        if r is None:
            return None
        b = Blob([(row, int(r[0]), int(r[2])) for row in range(int(r[1]), int(r[3]))])
        b.whole = True
        lines = self.read(tuple(round(v / self.k) for v in r)) if self.read else []
        if self._printed(b, lines) or not self._sharp(r):
            return None
        self.pack += lines
        if self._foreign([o], b, self._weight(o, b)) or self._other_product([o], b):
            return None
        inside = [c for c in self._segment((r[0] - 3, r[1] - 3, r[2] + 3, r[3] + 3))
                  if c.area > 0.4 * b.area and self._is_photo(c)]
        return self._photo(max(inside, key=lambda c: c.area, default=b), "tile", 0.0)

    def _printed(self, b: Blob, lines: List[OcrLine]) -> bool:
        """Metka z ceną albo kupon, których nie odczytał OCR całej strony."""
        height = b.box[3] - b.box[1]
        if any(l.h * self.k > 0.5 * height and re.match(r"\s*\d", l.text)
               or re.match(r"\s*/\s?(kg|szt|opak|100)", l.text) for l in lines):
            return True
        if any(l.h * self.k > 0.1 * height and _DEAL_RE.fullmatch(l.text) for l in lines):
            return True                             # "2+1" na zdjęciu: metka oferty, której nie ma na liście
        return any(l.h * self.k > 0.25 * height and (_is_price(l, self.page) or re.match(r"\d{2,4}\b", l.text))
                   or l.h * self.k > 0.12 * height and _COUPON_RE.search(_norm(l.text)) for l in lines)

    def _sharp(self, r: Rect, least: float = 12) -> bool:
        """Zdjęcie ma krawędzie; rozmyte tło strony nie."""
        from PIL import ImageFilter, ImageStat

        edges = self.small.crop(tuple(map(int, r))).convert("L").filter(ImageFilter.FIND_EDGES)
        return ImageStat.Stat(edges).mean[0] > least

    def _content(self, r: Rect, share: float = 0.3) -> Optional[Rect]:
        """Prostokąt bez jednolitych brzegów; None, gdy nic w nim nie ma."""
        from PIL import Image, ImageChops

        crop = self.small.crop(tuple(map(int, r)))
        colours = crop.quantize(8).convert("RGB").getcolors(65536)
        ground = max(colours)[1]
        diff = ImageChops.difference(crop, Image.new("RGB", crop.size, ground)).convert("L").point(lambda v: 255 if v > 28 else 0)
        box = diff.getbbox()
        if box is None or diff.histogram()[255] < share * crop.width * crop.height or (
                min(box[2] - box[0], box[3] - box[1]) < 0.08 * GRID):
            return None
        return (int(r[0]) + box[0], int(r[1]) + box[1], int(r[0]) + box[2], int(r[1]) + box[3])

    def _products(self, blobs: List[Blob]) -> List[Blob]:
        return [q for b in blobs for p in self._split(b) for q in self._unpack(p) if self._is_photo(q)]

    # --- pinezki ---

    def _right_page(self) -> bool:
        """Czy oferty z pinezkami są na tej stronie: Dino podaje czasem pod dwoma numerami ten sam obraz."""
        pinned = [o for o in self.offers if o.pin]
        if any(o.box for o in pinned) or not self.prices:
            return True
        words = [w for l in self.page.lines for w in _tokens(l.text)]
        digits = {re.sub(r"\D", "", l.text) for l in self.page.lines}
        seen = [o for o in pinned if any(_same_word(w, x) for w in o.words for x in words)
                or o.price and f"{o.price:.2f}".replace(".", "") in digits]
        return 2 * len(seen) > len(pinned)

    def _at_pin(self, o: Offer, point: Tuple[float, float], others: List[Tuple[float, float]]) -> Optional[Photo]:
        """Pinezka stoi na produkcie, więc wiadomo, gdzie jest: szukamy go z coraz dalszych okien, a gdy Vision go nie
        oddzieli od sąsiadów, zostaje kwadrat strony wokół pinezki, bez cudzych pinezek i metek."""
        x, y = point
        good = [b for b in self.coarse if b.has(x, y) and not any(b.has(*p) for p in others) and self._is_photo(b)
                and not self._foreign([o], b, self._weight(o, b))]
        best = max(good, key=lambda b: b.area, default=None)
        for m in (0.13, 0.18, 0.24, 0.31, 0.4):
            size = best.area if best else 0
            window = (x - m * GRID, y - m * GRID, x + m * GRID, y + m * GRID)
            for b in self._segment(window):
                if (b.has(x, y) and not self._cut_off(b, window) and not any(b.has(*p) for p in others)
                        and self._is_photo(b) and not self._foreign([o], b, self._weight(o, b))):
                    best = b if best is None or b.area > best.area else best
            if size and best.area < 1.1 * size:
                break                                # z dalszego okna produkt już nie rośnie
        if best:
            return self._photo(best, "pin", 0.0)
        r = self._square(x, y, others)
        if r is None:
            return None
        r = self._content(r, 0.12) or r
        b = Blob([(row, int(r[0]), int(r[2])) for row in range(int(r[1]), int(r[3]))])
        photo = self._photo(b, "square", 0.0)
        b.whole = True
        return photo if photo and self._is_photo(b) else None

    def _square(self, x: float, y: float, others: List[Tuple[float, float]]) -> Optional[Rect]:
        """Największy prostokąt wokół punktu bez metek i opisów, do połowy drogi do cudzych pinezek."""
        limit = [max(0.0, x - 0.27 * GRID), max(0.0, y - 0.27 * GRID), min(self.w, x + 0.27 * GRID), min(self.h, y + 0.27 * GRID)]
        for px, py in others:
            i = (0 if px < x else 2) if abs(px - x) >= abs(py - y) else (1 if py < y else 3)
            half = (px + x) / 2 if i in (0, 2) else (py + y) / 2
            limit[i] = max(limit[i], half) if i < 2 else min(limit[i], half)
        r, open_sides = [x - 2, y - 2, x + 2, y + 2], {0, 1, 2, 3}
        while open_sides:
            for i in sorted(open_sides):
                new = list(r)
                new[i] += -1 if i < 2 else 1
                if (new[i] < limit[i] if i < 2 else new[i] > limit[i]) or any(
                        c[0] < new[2] and new[0] < c[2] and c[1] < new[3] and new[1] < c[3] for c in self.cut):
                    open_sides.discard(i)
                else:
                    r = new
        side = min(r[2] - r[0], r[3] - r[1])
        return tuple(r) if side >= 0.1 * GRID else None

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
            for m in (0.26 * GRID, 0.17 * GRID, 0.36 * GRID):
                window, before = (box[0] - m, box[1] - m, box[2] + m, box[3] + m), len(self.blobs)
                self._add(self._segment(window), window)
                if len(self.blobs) > before:
                    break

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
        if b.area < 0.3 * self._usual:
            gap += 0.02                             # obok zdjęcia produktu stoi kieliszek albo ozdoba
        owner = self._tile_of(b)
        if owner:
            gap += -0.07 if owner == key else 0.03
        elif any(o.place == "above" for o in members):
            if all((b.box[1] + b.box[3]) / 2 > o.box[3] for o in members if o.box):
                gap += 0.08
        elif any(o.place == "right" for o in members):
            ok = any(b.covered(self._area(o)) > 0.6 * b.area for o in members)
            gap = gap - 0.04 if ok else gap + 0.05
        if self._at_edge(b):
            gap += 0.03                             # ucięte brzegiem strony są zwykle ozdoby
        return gap - 0.1 * min(2.0, max((self._weight(o, b) for o in members), default=0))

    def _tile_of(self, b: Blob) -> Optional[str]:
        """Oferta, której kafelek (opis razem z ceną) obejmuje to zdjęcie i żadne inne."""
        if id(b) not in self._tiles:
            inside = {}
            for o in self.offers:
                if o.box and not o.pin and b.covered(o.box) > 0.5 * b.area:
                    inside[self.group[o.key]] = o
            owner = None
            if len(inside) == 1:
                key, o = next(iter(inside.items()))
                alone = not any(c is not b and c.covered(o.box) > 0.5 * c.area for c in self.blobs)
                prices = [k for r, k in self.prices if o.box[0] <= (r[0] + r[2]) / 2 <= o.box[2]
                          and o.box[1] <= (r[1] + r[3]) / 2 <= o.box[3]]
                if alone and prices and len(set(prices)) == 1:
                    owner = key
            self._tiles[id(b)] = (b, owner)
        return self._tiles[id(b)][1]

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
            self._skip(self.offers, "brak przedmiotu")
            return {}
        self._usual = sorted(b.area for b in self.blobs)[len(self.blobs) // 2]
        costs = [[self._cost(members[k], k, b) for b in self.blobs] for k in keys]
        best, chosen = _match(costs, self.ALONE)
        out = {}
        for i, k in enumerate(keys):
            j = chosen[i]
            if not members[k]:
                continue
            if j is None:
                self._skip(members[k], "brak przedmiotu" if min(costs[i]) > self.ALONE else "przedmiot innej oferty")
                continue
            b, cost = self.blobs[j], costs[i][j]
            weight = max(self._weight(o, b) for o in members[k])
            if weight < 0:
                self._skip(members[k], "inny produkt na zdjęciu")
                continue
            pinned = any(o.pin for o in members[k])
            gap = 0 if pinned else min(self.gap(o.key, b) for o in members[k]) / GRID
            if gap > (0.16 if weight > 1 else self.FAR):
                self._skip(members[k], "za daleko")
                continue
            if self._foreign(members[k], b, weight):
                self._skip(members[k], "nazwa innej oferty na zdjęciu")
                continue
            margin = min((_match(_forced(costs, n, j), self.ALONE)[0] - best for n in range(len(keys))
                          if n != i and costs[n][j] < cost + self.ALONE + self.MARGIN + 0.5), default=1.0)
            if margin < (self.MARGIN if pinned or weight else self.MARGIN_NEAR):
                self._skip(members[k], "niejednoznaczne")
                continue
            if not pinned and not weight:
                doubt = ("poza kafelkiem" if self._outside(members[k], b) else "brzeg strony" if self._at_edge(b)
                         else "za małe" if self._tiny(b) or b.area < 0.25 * self._usual
                         else self._other_product(members[k], b) or self._between(members[k], j, chosen, costs[i]))
                if doubt:
                    self._skip(members[k], doubt)
                    continue
            if not pinned and self._crowded(keys, chosen, i, j):
                self._skip(members[k], "kilka cen przy zdjęciu")
                continue
            photo = self._photo(b, "pin" if pinned else "text" if weight else "near", margin)
            if photo:
                photo.gap = gap
                out.update({o.key: photo for o in members[k]})
            else:
                self._skip(members[k], "tło strony")
        return out

    def _outside(self, mine: List[Offer], b: Blob) -> bool:
        """Na tej stronie zdjęcia są w kafelkach z opisem, a to stoi obok i ma napisy, ale żadnego słowa z nazwy z marką."""
        if mine[0].place != "inside" or not mine[0].box or b.covered(mine[0].box) > 0.3 * b.area:
            return False
        room = 0.01 * self.w * self.h
        if sum(any(c.area > room and c.covered(o.box) > 0.8 * c.area for c in self.blobs) for o in self.offers if o.box) < 2:
            return False
        self.proof(mine[0], b)
        seen, words = self._words[id(b)][1], [w for o in mine for w in o.words]
        return any(len(s) >= 4 for s in seen) and any(w in self.brands for w in words) and not any(
            _same_word(w, s) for w in words for s in seen)

    def _skip(self, members: List[Offer], reason: str) -> None:
        self.missing.update({o.key: reason for o in members})

    def _other_product(self, mine: List[Offer], b: Blob) -> Optional[str]:
        """Na opakowaniu są słowa z nazw innych ofert sklepu ("Lays"), a z tej ("Ciastka Hit") żadnego."""
        self.proof(mine[0], b)
        seen = set(self._words[id(b)][1])
        printed = {w for w in seen if len(w) >= 4}
        packed = any(classify(o.name) in _PACKED and not _BAKED_RE.search(_norm(o.name)) for o in mine)
        if packed and self._tile_of(b) is None and not any(
                re.search(r"[^\W\d_]{3}", l.text) and b.has(l.cx * self.k, l.cy * self.k) for l in self.pack):
            return "opakowanie bez napisu"           # piwo bez żadnego napisu to szyszka z tła, a nie butelka
        if any(_same_word(w, s) for o in mine for w in o.words for s in seen):
            return None
        kinds = {classify(o.name) for o in mine}
        return "inna marka" if any(w in self.vocabulary and (
            not self.brands or w in self.brands or noun_kind(w) and noun_kind(w) not in kinds) for w in printed) else None

    def _between(self, mine: List[Offer], j: int, chosen: List[Optional[int]], costs: List[float]) -> Optional[str]:
        """Opis stoi między dwoma zdjęciami w podobnym odstępie, a drugiego nie wziął żaden inny opis."""
        if mine[0].place in ("inside", "right") or not mine[0].box:
            return None
        x, y = (mine[0].box[0] + mine[0].box[2]) / 2, (mine[0].box[1] + mine[0].box[3]) / 2

        def side(b: Blob) -> Tuple[float, float]:
            return (b.box[0] + b.box[2]) / 2 - x, (b.box[1] + b.box[3]) / 2 - y
        ax, ay = side(self.blobs[j])
        for n, c in enumerate(self.blobs):
            if n in chosen or c.area < 0.3 * self.blobs[j].area or costs[n] > costs[j] + 0.02:
                continue
            bx, by = side(c)
            if ax * bx + ay * by < 0:
                return "między dwoma zdjęciami"
        return None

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


def _free_rect(area: Rect, cuts: Sequence[Rect], step: int = 4) -> Optional[Rect]:
    """Największy prostokąt w polu, którego nie dotyka żaden napis (na kratce co `step`)."""
    x0, y0 = area[0], area[1]
    nx, ny = int((area[2] - x0) / step), int((area[3] - y0) / step)
    if nx < 1 or ny < 1:
        return None
    free = [[True] * nx for _ in range(ny)]
    for c in cuts:
        for j in range(max(0, int((c[1] - y0) // step)), min(ny, int((c[3] - y0) // step) + 1)):
            for i in range(max(0, int((c[0] - x0) // step)), min(nx, int((c[2] - x0) // step) + 1)):
                free[j][i] = False
    best, high = None, [0] * nx
    for j in range(ny):
        high = [h + 1 if ok else 0 for h, ok in zip(high, free[j])]
        for i in range(nx):
            low = high[i]
            for e in range(i, nx):
                low = min(low, high[e])
                if not low:
                    break
                size = low * (e - i + 1)
                if best is None or size > best[0]:
                    best = (size, i, j + 1 - low, e + 1, j + 1)
    if best is None:
        return None
    _, a, b, c, d = best
    return (x0 + a * step, y0 + b * step, x0 + c * step, y0 + d * step)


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


def brands_of(names: Sequence[str]) -> set:
    """Marki: słowa, które w środku nazw są prawie zawsze wielką literą ("Hortex"), a nie małą ("ser")."""
    big, small = Counter(), Counter()
    for name in names:
        if name.isupper():
            continue
        for i, w in enumerate(w for w in re.split(r"[^\w'’`]+", name) if len(w) >= 3):
            for token in _tokens(w)[:1]:
                if w[0].islower():
                    small[token] += 1
                elif i or w.isupper():
                    big[token] += 1
    return {w for w, n in big.items() if n > 3 * small[w]}
