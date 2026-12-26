"""Wyciąganie ofert (nazwa, cena, cena regularna, warunki) z OCR strony gazetki.

Bez modeli AI — same reguły oparte na układzie strony:
1. Duże liczby to ceny ("1499" -> 14,99; "2,99").
2. Linie zwykłego tekstu grupujemy w bloki (wyrównane do lewej, blisko siebie).
3. Blok z nazwą produktu dostaje cenę potwierdzoną rachunkiem: gramatura x cena jednostkowa albo
   cena regularna minus wydrukowany procent. Dopiero gdy rachunku nie ma — najbliższą w układzie
   typowym dla sklepu. Cena sprzeczna z rachunkiem odpada: lepiej nie pokazać oferty niż pokazać złą cenę.
4. Odznaki ("z aplikacją", "przy zakupie 2 szt.", "-50%") należą do najbliższej ceny, a nie do
   wszystkich ofert w okolicy.
5. Druga, niższa cena przy napisie o aplikacji/karcie to osobna oferta z warunkiem.
6. Daty: naklejka na kafelku, baner nad nim, a potem termin strony (leaflet_dates).
"""
import math
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date
from difflib import SequenceMatcher
from typing import Callable, Collection, Dict, List, Optional, Sequence, Tuple

from .normalizer import strip_accents
from .taxonomy import classify
from .leaflet_dates import DATE_RANGE_RE, PageDates, _is_date_only, find_date_banners, page_date_range  # noqa: F401
from .ocr import OcrLine, OcrPage, ocr_region
from .name_reread import better_line, missing_first_line
from .page_conditions import is_points_bar, page_conditions, points_bars, points_in_price
from .price_reread import broken_price, fits_width, reread_price
from .price_facts import PriceFacts, digit_variants, fold, parse_facts, percent_matches, size_from_unit_price

PRICE_COMMA_RE = re.compile(r"(\d{1,3})\s?[,.]\s?(\d{2})(?!\d)")
# "1499", "929*", także "18°9" (OCR wstawia znak między złotówki a ozdobne grosze)
PRICE_INT_RE = re.compile(r"^\D{0,2}(\d{1,3}[°º'’`]?\d{1,3})\D{0,3}$")
UNIT_PRICE_RE = re.compile(r"(\d{1,4}[,.]\d{2})\s*z[łlt1]?\s*/\s*(kg|l|szt|opak|kpl)\b", re.I)
PER_QTY_RE = re.compile(r"(\d+(?:[,.]\d+)?)\s*(kg|g|ml|l)\s*=\s*(\d{1,4}[,.]\d{2})", re.I)
SIZE_RE = re.compile(
    r"(?:(\d+)\s*(?:t\.|tor\w*|szt\.?|sasz\w*)?\s*[x×]\s*)?(\d+(?:[,.]\d+)?)\s*(kg|g|ml|l|szt\.?|sztuk|kpl|opak\.?)(?![a-ząćęłńóśźż])",
    re.I,
)

# POLOmarket: "Karp dzwonko 1 kg - 49,90" — cena za kg, nie gramatura
DASH_UNIT_RE = re.compile(r"\b1(?:\s*(?:kg|l)|00\s*(?:g|ml))\s*[-–]\s*(\d{1,4}[,.]\d{2})(?:\s*z[łl])?", re.I)
PER_100G_RE = re.compile(r"(?:\d{1,3}\s?[,.]\s?\d{2}\s*(?:z[łl1t]?)?\s*|(?<!\d)(?<!\d ))/\s?100\s?(?:g|ml)\b", re.I)      # nie "90 / 100 g"
UNIT_PAREN_RE = re.compile(r"\(\s*1\s*(?:kg|l|szt\.?|opak\.?)\s*=\s*[\d\s,.]+\)?", re.I)
# Aldi: "3,59 /szt. Cena regularna … -22% NA CO DRUGI PRODUKT 2,79 Cena za co drugą szt." (ceny średnim drukiem)
SECOND_ITEM_RE = re.compile(r"na\s+(?:co\s+)?drug", re.I)
BARE_PRICE_RE = re.compile(r"^\D{0,1}(\d{1,3})\s?[,.]?\s?(\d{2})\D{0,6}$")

# Fragmenty, które nie są częścią nazwy produktu
STOP_WORDS = (
    "cena", "przed obni", "poza promoc", "najni", "ceny regu", "z ostatnich", "obnizk", "limit", "szczegol", "aktywuj", "zeskanuj",
    "przy zakupie", "zakupie", "w zestawie", "tylko w", "kazda z", "kazde", "gratis", "taniej", "oferta", "promocj", "produkt",
    "dostepn", "obowiazuje", "sprzedaz", "sprzedaw", "kolejn", "kupon", "z karta", "z aplikacja",
    "wiecej na", "sprawdz", "www.", "rabat", "wszystkie", "mieszaj", "dowolnie", "najtanszy", "kaucja", "wyczerpan", "etykiet", "paragon", "litra piwa", "alkoholu etyl", "alkoholu osob", "przestepstw", "materialy pirotech", "z instrukcj", "aplikac", "lidl plus",
)

# OCR czasem zwraca cyrylicę zamiast identycznie wyglądających liter łacińskich ("АРКА")
HOMOGLYPHS = str.maketrans("АВЕІКМНОРСТХУаеіорсху", "ABEIKMHOPCTXYaeiopcxy")
NAME_BADGES_RE = re.compile(r"\b(?:Z ?KART[AĄ]|LUB|MOJA|APKA|NOWOŚĆ|NOWOSC|SUPERCENA)\b")
BADGES = {
    "lub", "moja", "apka", "арка", "z karta", "produkt", "polski", "supercena", "nowosc",
    "hit", "plus", "lidl", "biedronka", "zabka", "dino", "taniej", "drugi", "gratis", "mb",
    "na wage", "na wag", "aldi", "cena aldi", "marka aldi", "akcja", "polomarket", "stokrotka", "nowosci",
}
APP_HINTS = ("aplikac", "kupon", "lidl plus", "z karta", "na karte", "karta mb", "apka", "арка", "zappk", "moja")

STORE_APP = {
    "Stokrotka": "z aplikacją Nasza Stokrotka",
    "POLOmarket": "z aplikacją POLOmarket",
    "Aldi": "z aplikacją ALDI",
    "Lidl": "z aplikacją Lidl Plus",
    "Biedronka": "z kartą lub aplikacją Moja Biedronka",
    "Żabka": "z aplikacją Żappka",
}


@dataclass
class PriceToken:
    line: OcrLine
    value: float
    used: bool = False
    alts: List[float] = field(default_factory=list)      # inne możliwe odczyty tej samej ceny
    partial: bool = False                                # znamy tylko złotówki, grosze trzeba policzyć z opisu
    second: Optional[Callable[[float], float]] = None    # "drugi za 2 zł", "drugi 50% taniej": cena drugiej sztuki
    sure: bool = False                                   # dwa niezależne odczyty zgodne
    unsure: bool = False                                 # odczyty się nie zgadzają: tylko z potwierdzeniem w opisie
    tags: List[OcrLine] = field(default_factory=list)    # odznaki należące do tej ceny
    without_app: Optional[float] = None                  # "z aplikacją 14,99 / bez aplikacji 17,99"
    struck: Optional[float] = None                       # przekreślona cena obok
    struck_raw: Optional[float] = None                   # ta sama przed poprawką groszy
    is_regular: bool = False                             # pod napisem "Cena poza promocją" — to nie cena promocyjna
    free: Optional[Tuple[int, int]] = None               # "2+1 gratis" nad ceną regularną: ile płacę, ile dostaję gratis

    @property
    def tag_text(self) -> str:
        """Tekst odznak; napisy z opakowań stojące w ich pobliżu rozrywały "1+1 | GRATIS"."""
        out = ""
        last = None
        for l in (l for l in self.tags if _is_tag(l) or _MECHANIC_WORD_RE.search(_norm(l.text))):
            # Osobne odznaki rozdzielamy: "DRUGI PRODUKT" z sąsiedniego kafelka i własne "16% TANIEJ" to nie jeden napis
            joined = last and l.y - last.y2 < 0.9 * max(l.h, last.h) and _overlap_x(l, last)
            out += (" " if joined else " | ") + l.text
            last = l
        return out.strip(" |")


@dataclass
class Block:
    lines: List[OcrLine]
    x: int = 0
    y: int = 0
    x2: int = 0
    y2: int = 0

    def __post_init__(self):
        self.lines.sort(key=lambda l: (l.y, l.x))
        self.x = min(l.x for l in self.lines)
        self.y = min(l.y for l in self.lines)
        self.x2 = max(l.x2 for l in self.lines)
        self.y2 = max(l.y2 for l in self.lines)

    @property
    def text(self) -> str:
        return " ".join(l.text for l in self.lines)


@dataclass
class Product:
    block: Block
    name: str
    size: Optional[Tuple[str, float]]          # ('kg', 0.52)
    facts: PriceFacts = field(default_factory=PriceFacts)
    prices: List[PriceToken] = field(default_factory=list)
    extra_conditions: List[str] = field(default_factory=list)
    name_top: int = 0
    regular_price: Optional[float] = None      # z ramki "X zł, co drugi za Y zł"
    beside_tile: bool = False                  # nazwa WIELKIMI LITERAMI, bez gramatury, ale tuż przy metce z ceną (Stokrotka)
    priced_in_name: bool = False               # "SZAMPON DO WŁOSÓW BARWA - 6,99 zł/szt."
    lowest_price: Optional[float] = None       # ta sama ramka, gdy to także "najniższa cena z 30 dni"

    @property
    def unit_regular(self) -> Optional[float]:
        """Cena jednej sztuki bez promocji: "Cena za 1 szt. poza promocją", "Przy zakupie 1 szt."."""
        return self.facts.regular or self.facts.single


_APP_OCR_RE = re.compile(r"[ao]pl[il1]?[krx][ao]?[cg](?=[jia])")


_BUY_OCR_RE = re.compile(r"przy\s?z[ao][krh]u\s?p[il1]e")


def _norm(text: str) -> str:
    # "z oplikocją", "zaplikacją" — najczęstsze przekręcenie OCR na odznakach
    n = _BUY_OCR_RE.sub("przy zakupie", _APP_OCR_RE.sub("aplikac", strip_accents(text).lower()))
    return re.sub(r"(\d ?)sz[1li!]\b", r"\1szt", n)              # "2 SZ1."


def _num(s: str) -> float:
    return float(s.replace(",", "."))


def parse_size(text: str, measured: bool = False) -> Optional[Tuple[str, float]]:
    """'Kraina Wędlin, 520 g' -> ('kg', 0.52); '4 x 500 ml' -> ('l', 2.0); '30 szt.' -> ('szt', 30)."""
    both = re.search(r"(\d+)\s*(g|ml)\s*\+\s*(\d+)\s*\2\b", text)       # "750 g + 150 g gratis"
    if both and not measured:
        return ("kg" if both.group(2) == "g" else "l", (int(both.group(1)) + int(both.group(3))) / 1000)
    for m in SIZE_RE.finditer(text):
        mult = int(m.group(1)) if m.group(1) else 1
        qty = _num(m.group(2)) * mult
        unit = m.group(3).lower().rstrip(".")
        if qty <= 0:
            continue
        if unit == "g":
            return ("kg", qty / 1000)
        if unit == "ml":
            return ("l", qty / 1000)
        if unit in ("szt", "sztuk", "kpl", "opak"):
            if measured:
                continue
            return ("szt", qty)
        return (unit, qty)
    return None


def find_price_tokens(page: OcrPage, median_h: float, skip: Sequence[OcrLine] = (), store: str = "") -> List[PriceToken]:
    """Duże liczby, które mogą być cenami. skip: linie z datami ("22.12.2026" to nie 22,12 zł)."""
    tokens = []
    skipped = {id(l) for l in skip}
    big = [l for l in page.lines if l.h >= 2.1 * median_h and id(l) not in skipped]
    for l in big:
        t = re.sub(r"^O(?=\d{2}\W?$)", "0", l.text.strip())      # "O79*" to 0,79, nie 7,99
        if "%" in t or "+" in t or re.fullmatch(r"\D{0,2}\d+\s?(?:kg|g|ml|l|cl)\W*", t, re.I) or re.search(r"\d{1,2}\.\d{1,2}\b", t) and "," not in t and len(t) > 6:
            continue
        m = PRICE_COMMA_RE.search(t)
        if m and m.start() <= 2:
            tokens.append(PriceToken(l, int(m.group(1)) + int(m.group(2)) / 100))
            continue
        if store == "Lidl" and re.fullmatch(r"\d{2,3}\s?,?\s?[-–]", t):        # "299,-" to pełne złotówki
            tokens.append(PriceToken(l, float(re.sub(r"\D", "", t))))
            continue
        m = PRICE_INT_RE.match(t)
        if m and len(re.sub(r"\D", "", m.group(1))) > 2:
            digits = re.sub(r"\D", "", m.group(1))
            if len(digits) > 5:
                continue
            if len(digits) == 4 and digits.startswith("20"):  # rok, nie cena
                continue
            if len(digits) == 5 and digits[-1] not in "059" and digits[-2:] != "22":  # "10918" to nie 109,18 zł, tylko źle odczytany rysunek
                continue
            tokens.append(PriceToken(l, int(digits[:-2]) + int(digits[-2:]) / 100))
            continue
        # '9' duże + '99' małe obok: zł i grosze osobno
        if re.fullmatch(r"\d{1,2}", t):
            for o in page.lines:
                m = re.fullmatch(r"(\d{2})[*°º'’`]{0,2}", o.text.strip())
                if o is not l and m and -0.3 * l.h < o.x - l.x2 < l.h * 0.8 and o.x > l.cx and abs(o.y - l.y) < l.h * 0.5 and o.h < 0.8 * l.h:
                    tokens.append(PriceToken(l, int(t) + int(m.group(1)) / 100))
                    break
        zl = broken_price(t) if l.conf < 0.6 and l.h >= 2.4 * median_h else None
        if zl and l.w < 2.5 * l.h and not any(k.line is l for k in tokens):
            tokens.append(PriceToken(l, int(zl) + 0.99, partial=True))
    if page.path is not None:
        for t in tokens:
            _reread(page, t, store)
    for t in tokens:
        # Ozdobne "⁹⁹" w indeksie górnym OCR czyta jako "22"; ceny na ,22 w sklepach praktycznie nie istnieją
        if round(t.value * 100) % 100 == 22:
            t.alts.append(t.value)
            t.value = int(t.value) + 0.99
        digits = re.sub(r"\D", "", t.line.text)
        if re.fullmatch(r"1\d\d", digits):
            t.alts.append(t.value + 10)                      # "1 99" to czasem 11,99 ze zlanymi jedynkami; rozstrzyga opis
        if t.line.conf < 0.6 and not re.search(r"\d\s?[,.]\s?\d", t.line.text):
            if digits.endswith("29"):
                t.alts.append(int(t.value) + 0.99)          # ",29" bywa prawdziwe, więc ",99" tylko z potwierdzeniem w opisie
            if len(digits) == 4 and not fits_width(t.value, t.line, store):
                t.alts += [int(digits[:3]) / 100, int(digits[0] + digits[2:]) / 100]    # "1999" z wąskiego napisu to 1,99
    for t in tokens:
        t.value = round(t.value, 2)
    if store in PRICE_BELOW_NAME:
        # Metka "2,59 / 100 g / 2,99": pod jednostką stoi już tylko przekreślona cena (samą 2,59 OCR czasem gubi)
        units = [l for l in page.lines if re.fullmatch(r"[-/ ]{0,2}[-/] ?100 ?g?", l.text.strip())]
        tokens = [t for t in tokens if not any(_overlap_x(t.line, u) and -0.3 * u.h < t.line.y - u.y2 < u.h for u in units)]
    return [t for t in tokens if 0.05 <= t.value <= 999]


def _reread(page: OcrPage, token: PriceToken, store: str) -> None:
    """Niepewną cenę bez przecinka ("929", "18°9", "82") czytamy jeszcze raz z powiększonego wycinka."""
    text = token.line.text
    if token.line.conf >= 0.6 or re.search(r"\d\s?[,.]\s?\d", text) or token.value >= 100 and token.value % 1 == 0:
        return                           # "13.99" z separatorem to pewny odczyt
    first = None if token.partial else token.value
    zl = broken_price(text)
    if zl and int(zl) != int(token.value) and re.search(r"\d[^\d,.]\d", text):
        first = None                     # "18°9" to 18 zł z nieczytelnymi groszami, a nie 1,89
    reading = reread_price(page.path, token.line, first, ocr_region, store)
    if reading.value is None or token.partial and not reading.sure:
        token.unsure = reading.tried
        return
    token.alts += reading.others
    token.value, token.partial, token.unsure, token.sure = reading.value, False, reading.tried and not reading.sure, reading.sure


# Napisy z metki cenowej, nie z opisu produktu: odznaki, jednostka przy cenie, procent obniżki.
# Sklejone z opisem łączyły sąsiednie kafelki w jeden blok i dawały produktowi cudze warunki
_TAG_RE = re.compile(
    r"/\s?(?:1\s?)?(?:kg|szt|iszt|opak|l|100\s?g)\.?|[-–]?\s?\d{1,2}\s?%(?:\s*taniej)?(?:\s*przy zakupie.*)?|taniej|supercena|super cena|hit"
    r"|aktywuj( kupon)?( i zeskanuj( aplikacj\w+)?)?|i? ?zeskanuj aplikacj\w+|(?:tylko )?z ?aplikacj\w+|bez aplikacji|aplikacj\w+"
    r"|(?:cena |tylko )?z ?karta|lub|moja|apka|biedronka|cena z aplikacj\w+ lub polokart\w+|.{0,2}cena ?z zappk\w+"
    r"|(?:cena )?przy za[kr]upie(?:\s*\d{1,2}(?:\s*(?:szt|opak)\w*\.?)?)?|kazda z ?\d{1,2} ?(?:sztuk|opak\w*)"
    r"|w zestawie|miksuj|mieszaj|.{0,2}miesza[jl]?|.{0,2}dowolnie.{0,2}|dobieraj|cena poza promocj\w|to wychodzi|za opakowanie"
    r"|\d\s?\+\s?\d(?:\s*gratis)?|gratis|drug[iae](?: tans\w+| produkt)?.{0,2}|na (?:co )?drug\w+(?: produkt)?|(?:drugi, )?tanszy produkt|drugi, tanszy"
    r"|produkt|polski|nowosc|oferta|tylko|u nas|wielosztuka|cena regularna|cena bez(?: promocj\w)?|promocj\w"
    r"|az \d+(?:[,.]\d+)? ?(?:kg|g|l|ml|litr\w*|szt\w*|pran\w*|plukan)|(?:cztero|szescio|osmio)sztuk")
# "PRZY ZAKUPIE" i pod spodem "2 SZT."
_BUY_HEAD_RE = re.compile(r"(?:cena )?przy za[kr]upie")
_BUY_COUNT_RE = re.compile(r"\d{1,2}\s?(?:szt|opak)\w*\.?")


# POLOmarket: "15% OD 12,99 ZŁ - NAJNIŻSZEJ CENY Z OSTATNICH 30 DNI" na metce — cena przed obniżką
_PCT_OFF_RE = re.compile(r"^\D{0,3}(\d{1,2})\s?%\s*[o0][d0]\s*(\d{1,3}[.,]\d{2})")


_MECHANIC_WORD_RE = re.compile(r"\d\s?%|\d\s?\+\s?\d|gratis|promocj|cena bez|przy za[kr]up|limit|aplikac|apka|zappk|kart[aeąy]|kupon|cena za \d|^\d+[,.]\d\d z[lt1]$|\bszt|opak"
                               r"|drug|kazd|za \d+\s?-?\s?pa[kc]|z[lt1] za")


def _is_tag(line: OcrLine) -> bool:
    if line.text.rstrip().endswith(":"):
        return False                     # "cena regularna:" to etykieta w opisie
    return bool(_PCT_OFF_RE.match(_norm(line.text))) or bool(_TAG_RE.fullmatch(_norm(line.text).strip(" •›»*!:,.")))


def find_tag_lines(page: OcrPage) -> List[OcrLine]:
    tags = [l for l in page.lines if _is_tag(l)]
    # "PRZY ZAKUPIE" w środku opisu: pod spodem "2 SZT. - 64,99"
    inside = {id(a) for a in tags if _BUY_HEAD_RE.fullmatch(_norm(a.text).strip(" *.:")) for b in page.lines
              if 0 < b.cy - a.cy < 2 * a.h and _overlap_x(a, b) and re.match(r"\d{1,2}\s?szt\D{0,5}\d+[,.]\d\d", fold(b.text))}
    tags = [l for l in tags if id(l) not in inside]
    ids = {id(l) for l in tags}
    # Dalsze linie metki "8% OD 5,49 ZŁ - NAJNIŻSZEJ / CENY Z OSTATNICH / 30 DNI PRZED OBNIŻKĄ"
    for last in [l for l in tags if _PCT_OFF_RE.match(_norm(l.text))]:
        for o in sorted(page.lines, key=lambda o: o.y):
            if (id(o) not in ids and 0 < o.cy - last.cy < 1.8 * max(o.h, last.h) and _overlap_x(o, last)
                    and re.fullmatch(r"[\W\d]*(?:cen\w|ena|eny|najni\w+|regu\w+|z|ostatni\w+|dni|przed|obni\w+|[\W\d]+)+[\W\d]*", _norm(o.text))):
                tags.append(o)
                ids.add(id(o))
                last = o
    for head in [l for l in tags if _BUY_HEAD_RE.fullmatch(_norm(l.text).strip(" *.:"))]:
        for o in page.lines:
            if (id(o) not in ids and _BUY_COUNT_RE.fullmatch(_norm(o.text).strip()) and 0 < o.cy - head.cy < 2.5 * head.h
                    and o.x < head.x2 and o.x2 > head.x):
                tags.append(o)
                ids.add(id(o))
    return tags


# Ostrzeżenie pod piwem, dużym drukiem na szerokość kilku kafelków: "1/2 LITRA PIWA ZAWIERA 25 GRAMÓW / CZYSTEGO ALKOHOLU…"
_ALCOHOL_WARNING_RE = re.compile(r"piwa zawiera \d|czystego alkoholu|sprzeda. alkoholu|^\W*jest przest.pstwem|lat 18 jest")

_BUY_LINE_RE = re.compile(r"przy zakupie \d", re.I)


def _starts_name(l: OcrLine, lines: Sequence[OcrLine], page_width: int) -> bool:
    """Długa pierwsza linia nazwy: "Flaki wołowe z indykiem i warzywami Zupy", równo pod nią "z Naszej Kuchni, 450 g"."""
    return l.w < 0.62 * page_width and _is_name_line(l.text) and any(
        abs(o.x - l.x) < 0.5 * l.h and 0 < o.cy - l.cy < 1.6 * max(l.h, o.h) and 0.75 < o.h / l.h < 1.33 and o.w < 0.5 * page_width
        and (parse_size(o.text) or UNIT_PRICE_RE.search(o.text)) for o in lines if o is not l)


def build_blocks(lines: List[OcrLine], median_h: float, page_width: Optional[int] = None) -> List[Block]:
    """Łączy sąsiednie linie zwykłego tekstu w bloki (union-find)."""
    small = [l for l in lines if l.h < 2.1 * median_h and l.text.strip() and not _ALCOHOL_WARNING_RE.search(_norm(l.text))
             # paski na pół strony (stopki, hasła) skleiłyby sąsiednie kolumny produktów
             and not (page_width and l.w > 0.5 * page_width and not _starts_name(l, lines, page_width))]
    parent = list(range(len(small)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    # Kolumna, w której linia stoi (wyrównana do lewej albo do prawej z linią tuż nad lub pod nią)
    columns = [{side for o in small if o is not l and -0.3 * l.h < max(l.y, o.y) - min(l.y2, o.y2) < 1.2 * max(l.h, o.h)
                for side in ("l", "r") if abs((l.x - o.x) if side == "l" else (l.x2 - o.x2)) < 0.6 * median_h}
               for l in small]

    for i, a in enumerate(small):
        for j in range(i + 1, len(small)):
            b = small[j]
            hmax = max(a.h, b.h)
            v_gap = max(a.y, b.y) - min(a.y2, b.y2)
            h_gap = max(a.x, b.x) - min(a.x2, b.x2)
            low, up = (a, b) if a.y > b.y else (b, a)
            # Długa linia drobnego druku zahacza o początek sąsiedniej kolumny o parę punktów
            edge = -0.3 * median_h if min(a.w, b.w) > 4 * median_h else 0
            header = v_gap > 0.9 * up.h and low.h > 1.25 * up.h     # pod drobnym drukiem nagłówek następnej sekcji
            stacked = not header and v_gap < 1.5 * hmax and (abs(a.x - b.x) < 2.5 * median_h or (h_gap < edge and v_gap < 0.8 * hmax))
            same_row = v_gap < -0.4 * min(a.h, b.h) and h_gap < 1.2 * median_h  # dalej to już sąsiednia kolumna
            # Bez odstępu to zwykle jedna linia rozerwana na słowa, chyba że obie części zaczynają się równo ze swoją kolumną
            apart = h_gap > 0.3 * median_h or "l" in columns[i] and "l" in columns[j]
            if same_row and not stacked and apart and columns[i] and columns[j]:
                same_row = False         # obok siebie stoją dwa opisy, każdy we własnej kolumnie
            if not stacked and _BUY_LINE_RE.match(a.text) and _BUY_LINE_RE.match(b.text):
                same_row = False         # "Przy zakupie 1 szt.: 6,99 zł" obok "przy zakupie 2 szt.: 35,92 zł/kg" to dwa kafelki
            if stacked or same_row:
                parent[find(i)] = find(j)

    groups: Dict[int, List[OcrLine]] = {}
    for i, l in enumerate(small):
        groups.setdefault(find(i), []).append(l)
    return [part for g in groups.values() for part in _split_block(Block(g))]


# Drugi towar w kafelku ma cenę w nazwie: "SZAMPON DO WŁOSÓW / BARWA - 6,99 zł/szt."
_INLINE_PRICE_RE = re.compile(r"^([^a-ząćęłńóśźż\d]*?)\s*[-–]\s*(\d{1,3},\d{2})\s*z[łlt]\s*/\s*szt\.?\W*$")


def _split_block(block: Block) -> List[Block]:
    """Dwa produkty jeden pod drugim sklejone w blok: nazwa → drobny druk → znowu nazwa większą czcionką."""
    first = next((l for l in block.lines if _is_name_line(l.text)), None)
    if first is None:
        return [block]
    for k, l in enumerate(block.lines):
        m = _INLINE_PRICE_RE.match(l.text)
        if m and len(m.group(1)) > 3 and k and _is_detail_line(block.lines[k - 1].text):
            # "PASTA DO ZĘBÓW LACALUT 10,99", niżej samo "FLORA - 17,99 zł/szt.": rodzaj towaru jest wyżej
            name = m.group(1).strip()
            named = [replace(l, text=name if " " in name else f"{first.text} {name}"), replace(l, y=l.y + 1, text=l.text[m.end(1):].strip())]
            return _split_block(Block(block.lines[:k])) + _split_block(Block(named + block.lines[k + 1:]))
    detail_h: List[int] = []
    for k, l in enumerate(block.lines):
        if l.y <= first.y:
            continue
        if _is_detail_line(l.text):
            detail_h.append(l.h)
        elif (detail_h and _is_name_line(l.text) and l.text.strip()[:1].isupper()
              and l.h > 0.8 * first.h and (l.h > 1.15 * statistics.median(detail_h)
                                           or l.y - max(x.y2 for x in block.lines[:k]) > 0.9 * l.h)):
            above = [x for x in block.lines if x.cy < l.y + 0.3 * l.h]
            below = [x for x in block.lines if x.cy >= l.y + 0.3 * l.h]
            if above and below:
                return [Block(above)] + _split_block(Block(below))
    return [block]


def _is_detail_line(text: str) -> bool:
    """Drobny druk pod nazwą: sama gramatura, ceny jednostkowe, cena regularna, limity."""
    if parse_size(text) and len(_norm(text)) < 14 and not _is_name_line(text):
        return True
    return bool(PRICE_COMMA_RE.search(text) or _is_regular_label(text) or re.search(r"limit|szczeg", _norm(text)))


# "/ 1 opak.", "1 szt.", "/puszka" z metki cenowej
_PACK_ONLY_RE = re.compile(r"[/\s\d.,-]*(?:zl ?/? ?)?(?:opak\w*|szt|sztuk\w*)[\s.\d]*|[/\s\d]*[/\d]\s*(?:puszk\w*|butelk\w*|para)")


# "JABŁKA PROMOCJA": odmiana albo hasło przy nazwie towaru
_PROMOTED_RE = re.compile(r"(?:jablk\w|gruszk\w|pomidor\w|ziemniaki|banany|cytryny|pomarancze|mandarynki) promocja")


def _is_name_line(text: str) -> bool:
    n = _norm(text).strip(" •›»*-.,:")
    if len(n) < 3 or len(n) > 70 or n in BADGES:        # dłuższe linie to drobny druk
        return False
    if any(s in n for s in STOP_WORDS) and not _PROMOTED_RE.fullmatch(n) or n.endswith("!") and len(n.split()) > 2:     # hasło, nie nazwa
        return False
    if re.match(r"\d+[.,]\d\d za (?:litr|kilogram|kg)", n) or _PACK_ONLY_RE.fullmatch(n) or re.match(r"alk\.? ?\d|i zwroc", n):       # "RABAT przy zakupie / i ZWROCIE 2 szt."
        return False
    if UNIT_PRICE_RE.search(text) or PER_QTY_RE.search(text):
        return False
    letters = sum(c.isalpha() for c in n)
    words = [sum(c.isalpha() for c in w) for w in n.split()]
    has_word = any(w >= 4 for w in words) or sum(w == 3 for w in words) >= 2       # "Hot dog"
    return has_word and letters >= len(n.replace(" ", "")) * 0.5


def _is_brand_line(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    return len(letters) >= 3 and all(c.isupper() for c in letters) and len(text.split()) <= 3


def _clean_name(parts: List[str]) -> str:
    name = " ".join(p.strip(" •›»*·-") for p in parts)
    name = re.sub(r"\s+", " ", name).strip(" ,.;:")
    name = NAME_BADGES_RE.sub("", name)
    name = re.sub(r"\bMasto\b", "Masło", name)
    # Aldi: "opak. 500 g (1 kg = 29,98)" — cena jednostkowa w nawiasie nie jest częścią nazwy
    name = UNIT_PAREN_RE.sub("", name)
    name = DASH_UNIT_RE.sub("", name)
    name = PER_100G_RE.sub("", name)
    # "Heineken 6 x 500 ml 1 L = 7,38", "Herbata 25 torebek 1 torebka = 0,28", "Truskawki klasa I; opak. 250 g"
    name = re.sub(r"\s\d+ ?[^\W\d]+\.? ?= ?\d.*$", "", name)
    name = re.sub(r"\s*\bklasa [Il1]\b;?|[;,]? masa netto.*$", "", name)
    # "Napój Coca-Cola Coca-Cola, Sprite"
    name = re.sub(r"\b([^\W\d]{4,}(?:[- ][^\W\d]{4,})?) \1\b", r"\1", name)
    # "z białym 1 czarnym", "Uszka z kapustą 1 grzybami": spójnik "i"; "7Up lub" — urwana lista
    name = re.sub(r"(?<=[^\W\d_]) [1I|] (?=[a-ząćęłńóśźż]{4,})(?!szt|opak|rolk|para|karton|puszk|butel|tabl|kaps|saszet|litr)", " i ", name)
    name = re.sub(r"\s+[vw]szystkie (?:rodzaje|smaki)\b.*$", "", name)
    name = re.sub(r"\s+(?:lub|oraz)$", "", name.strip(" ,.;:"))
    name = re.sub(r"\s+", " ", name).strip(" ,.;:")
    return name


_SECTION_BADGE_RE = re.compile(r"wieprzowina|wolowina|cielecina|kurczak|indyk|kaczka|krolik|mrozon[yea]|gotowe do|(?:gotowe do )?pieczenia|bez dodatku|(?:bez dodatku )?cukru")
_SHORT_NOUN_RE = re.compile(r"(?:sok|ser|bob|dip|sos)\b")                  # "KUBUŚ / Sok 100%": jedno słowo z trzech liter też jest nazwą
_VARIANTS_LINE_RE = re.compile(r"-? ?(?:rozne|wybrane|wszystkie) (?:rodzaje|smaki|kolory|wzory)\W*|butelka.*|puszka.*")


def _font_size(l: OcrLine) -> float:
    """Wielkość pisma z wysokości i szerokości znaku (sama wysokość linii w OCR skacze o 20%)."""
    return math.sqrt(l.h * l.w / max(1, len(l.text)))


def _logo_key(text: str) -> str:
    return re.sub(r"[^a-z]", "", _norm(text))


def _is_description(l: OcrLine, name: List[str], sizes: List[float]) -> bool:
    """Czy linia pod nazwą to już opis: mniejsze pismo ("bez antybiotyków, z kurczaka wolnorosnącego") albo same warianty."""
    text, start, n = l.text.strip(), " ".join(name), _norm(l.text).strip()
    if _VARIANTS_LINE_RE.fullmatch(n) or re.match(r"[1t] ?opak\.? ?-|klasa [i1l]\b", n):
        return True
    if start.endswith(":") or text[:1].isdigit() and "%" not in text or "sztuk" in n:
        return False                                 # "Napój gazowany, 1 l: / Fanta, Sprite", "4 x 1 l", "30 torebek"
    titled = [f for f, x in zip(sizes, name) if not _is_brand_line(x)]
    if not titled:                                   # po samej marce zawsze stoi nazwa
        return False
    if _font_size(l) > 0.74 * statistics.median(titled) or len(text.split()) == 1 and not re.match(r"opak|butelka|karton|tacka", n):
        return False                                 # "mielona", "jadalne" mniejszym pismem też mówi, co to jest
    # Krótka lista smaków zostaje ("Ser żółty Hochland tylżycki, gouda"), dłuższy opis nie
    return len(start) + len(text) > 48 or bool(re.search(r"opak|:|;|\bcm\b|strzal|rozne", n))


def _price_in_name(p: Product) -> None:
    """Cena wpisana w nazwę: "HERBATA LIŚCIASTA / ADALBERT'S / - 14,99 zł/szt."."""
    above: List[OcrLine] = []
    for l in (l for l in p.block.lines if l.y >= p.name_top):
        m = _INLINE_PRICE_RE.match(l.text)
        if m:
            value = _num(m.group(2).replace(",", "."))
            name = _clean_name([o.text for o in above] + [m.group(1)])
            if p.facts.check(value) >= 0 and len(name) > 5 and all(o.text.isupper() for o in above):
                p.name, p.priced_in_name = name, True
                p.prices.append(PriceToken(l, value, used=True, sure=True))
            return
        above.append(l)


def _above_size(block: Block, median_h: float) -> Optional[OcrLine]:
    """Początek nazwy, która stoi równo tuż nad gramaturą, gdy wyżej w bloku są napisy z opakowania ("IMITACIA AWIORU" na wieczku)."""
    size = next((l for l in block.lines if re.match(r"\d", l.text) and parse_size(l.text)), None)
    first, low = None, size
    for l in sorted((l for l in block.lines if size and l.cy < size.y), key=lambda l: -l.y):
        if abs(l.x - size.x) < 0.5 * median_h and low.y - l.y2 < 0.8 * l.h and l.text.isupper() and _is_name_line(l.text):
            first = low = l
    above = [l for l in block.lines if first and l.y < first.y and _is_name_line(l.text)]
    # Napis z opakowania nie stoi równo z nazwą z żadnej strony
    side = above and all(min(abs(l.x - o.x), abs(l.x2 - o.x2)) > median_h for l in above for o in (first, size))
    return first if side else None


def block_to_product(block: Block, median_h: float, caps_names: bool = False,
                     require_size: bool = True) -> Optional[Product]:
    first = next((l for l in block.lines if _is_name_line(l.text)
                  and not re.match(r"[/\W]*\d+ ?(?:opa\w|szt|g|ml|kg|l)\b", _norm(l.text))), None)
    if first is None:
        return None
    if caps_names and not first.text.isupper():          # "Frito Lay" obok "CHIPSY LAY'S MAX" to logo z opakowania
        first = next((l for l in block.lines if l.text.isupper() and _is_name_line(l.text)), first)
    if caps_names:
        first = _above_size(block, median_h) or first
    # "KOC / ŚWIĄTECZNY", "Ser / pleśniowy", "ŻEL DO WC / CILLIT BANG": pierwsza linia nazwy bywa z samych krótkich słów
    short = next((l for l in block.lines if re.fullmatch(r"[^\W\d_]{3}(?: [^\W\d_]{2,3}){0,2}|Sok 100 ?%", l.text.strip()) and _norm(l.text) not in BADGES and 0.7 < l.h / first.h < 1.4
                  and (l.text == "BIO" or l.text.isupper() <= first.text.isupper()) and not first.text.startswith(l.text)
                  and 0 < first.cy - l.cy < 1.7 * max(l.h, first.h) and min(abs(l.x - first.x), abs(l.x2 - first.x2)) < median_h), None)
    if short:
        first = short
    texts = [l.text for l in block.lines]
    # Nazwa czytana jedną kolumną tekstu (odznaki z sąsiedniej kolumny nie przerywają jej)
    column = [l for l in block.lines if l.y >= first.y
              and min(abs(l.x - first.x), abs(l.x2 - first.x2)) < 2.5 * median_h
              # "4,99*" z metki obok marki "PILOS" nie kończy nazwy
              and not (l.x2 <= first.x and l.y < first.y2 and re.fullmatch(r"\d{1,3}[,.]\d{2}\W*", l.text.strip()))]
    # Lidl: znaczek działu ("Kurczak", "Mrożony", "Gotowe do pieczenia") stoi nad marką pisaną WIELKIMI LITERAMI
    brand = next((k for k, l in enumerate(column[:4]) if _is_brand_line(l.text)), 0)
    if brand and all(_SECTION_BADGE_RE.fullmatch(_norm(l.text).strip()) for l in column[:brand]):
        column = column[brand:]
    name_parts = []
    sizes: List[float] = []
    for l in column:
        if l is short or _is_name_line(l.text) or name_parts and _SHORT_NOUN_RE.match(_norm(l.text)):
            if caps_names and name_parts:
                upper, was = l.text.isupper(), " ".join(name_parts).isupper()
                if was and not upper and not l.text.strip()[:1].isdigit():
                    break                # nazwa jest WIELKIMI LITERAMI, opis pod nią zwykłymi
                if upper and not was and _is_name_line(l.text):
                    name_parts, sizes = [], []           # "Lorenz" nad "ORZESZKI NIC NAC'S" to napis z opakowania
            elif len(name_parts) == 1 and name_parts[0][-1] not in ",/+" and _logo_key(name_parts[0]) == _logo_key(l.text):
                name_parts, sizes = [], []               # logo "Tefal®" nad marką "TEFAL"
            elif name_parts and _is_description(l, name_parts, sizes):
                break
            name_parts.append(l.text)
            sizes.append(_font_size(l))
        elif name_parts and re.fullmatch(r"(?:do|dla) \w{2,3}", l.text.strip(), re.I) and 0.7 < l.h / first.h < 1.4:
            name_parts.append(l.text)    # "Zawieszka / do WC / Domestos"
            sizes.append(_font_size(l))
        elif name_parts:
            # Pierwsza linia nie-nazwy kończy nazwę, ale gramatura bywa w osobnej linii
            size_only = parse_size(l.text) and len(_norm(l.text)) < 14 and "cena" not in _norm(l.text)
            if size_only and not UNIT_PRICE_RE.search(l.text):
                name_parts.append(l.text)
            break
    if not name_parts:
        return None
    # "Kotlet mielony z purée ziemniaczanym i buraczkami lub kotlet drobiowy…": wystarczy początek nazwy
    while len(name_parts) > 2 and sum(map(len, name_parts)) + len(name_parts) > 110 and any(map(parse_size, texts)):
        name_parts.pop()
    name = _clean_name(name_parts)
    if len(name) < 4 or len(name) == 4 and not (classify(name) or name.istitle()) or len(name) > 120:
        return None

    # "1 opak. - 500" i pod spodem "100 g - 2,00 zł": OCR zgubił literę g
    if any(re.match(r"100 ?g ?- ?\d", t) for t in texts):
        texts = [re.sub(r"(opak\.? ?- ?\d{2,4})\s*$", r"\1 g", t) for t in texts]
        name = re.sub(r"(opak\.? ?- ?\d{2,4})$", r"\1 g", name)
    # "0,80 zł/100 g" to cena, a "Limit dzienny 5 kg na kartę" — limit, nie gramatura
    described_all = " ".join(texts)
    described = " ".join(re.sub(r"przy zakupie \d+ ?szt", " ", t, flags=re.I) for t in texts if not re.search(r"\blimit|na kart|na konto|na kupon|na paragon", _norm(t)))
    size = parse_size(name)
    if not size or size == ("szt", 1.0):                      # "1 opak. - 240 g": liczy się masa
        size = parse_size(re.sub(r"\b1\s?opak\.?\s?-\s?", " ", PER_100G_RE.sub(" ", DASH_UNIT_RE.sub(" ", described))), measured=bool(size)) or size
    size = size or parse_size(PER_100G_RE.sub(" ", DASH_UNIT_RE.sub(" ", described)))
    if not size:
        n = fold(block.text)
        if re.search(r"cena ?za ?(?:1 ?)?kg\b", n) or re.search(r"\bna wag[ea]\b", fold(name)):
            size = ("kg", 1.0)
        elif (classify(name) or not name.isupper()) and any(re.fullmatch(r"(?:cena za )?(?:1 )?sztuk[ae]", fold(t).strip(" .;")) for t in texts):
            size = ("szt", 1.0)
    hint = size if size and size[0] != "szt" else None
    facts = parse_facts(texts, size_hint=hint, by_weight=not hint, loose_goods=_sold_by_weight_kind(name))
    promo_text = facts.regular or facts.single or facts.lowest or re.search(r"przy zakupie \d", _norm(described_all))
    if not size and not facts.unit_prices and not promo_text and require_size:
        # Bez gramatury i ceny jednostkowej to raczej hasło reklamowe niż produkt
        return None
    return Product(block, name, size, facts, name_top=first.y)


REGULAR_LABEL_RE = re.compile(r"s?przed ?(pier|obni)|poza ?(promoc|zestaw)|najnizsz|regu[li1!|]?arn")


def _is_regular_label(text: str) -> bool:
    return bool(REGULAR_LABEL_RE.search(_norm(text)))


def _distance(block: Block, line: OcrLine) -> float:
    dx = max(block.x - line.x2, line.x - block.x2, 0)
    dy = max(block.y - line.y2, line.y - block.y2, 0)
    return (dx * dx + dy * dy) ** 0.5


def _below_distance(block: Block, line: OcrLine) -> float:
    """Kafelek "nazwa na górze, zdjęcie, cena na dole" (Stokrotka): cena tylko pod nazwą, w tej samej kolumnie."""
    if line.cy < block.y2:
        return float("inf")
    dx = max(block.x - line.x2, line.x - block.x2, 0)
    return (line.y - block.y2) + 3 * dx


# Sklepy, które na części stron stawiają cenę pod zdjęciem, daleko pod nazwą — najbliższa cena to tam
# często cena z kafelka powyżej
PRICE_BELOW_NAME = {"Stokrotka"}

# Gdzie stoi cena względem opisu produktu (pionowo-poziomo). Policzone na gazetkach z cen potwierdzonych
# rachunkiem; cena w innym miejscu to prawie zawsze cena sąsiada
PRICE_PLACES = {
    "Aldi": {"mid-right", "below-in", "above-right", "mid-in"},
    "Biedronka": {"above-in", "mid-left", "mid-in"},
    "Dino": {"above-in", "mid-left", "mid-right", "mid-in", "below-in", "above-left"},
    "Lidl": {"below-in", "mid-left", "mid-in", "above-in"},
    "POLOmarket": {"above-in", "mid-left", "mid-in", "mid-right"},
    "Żabka": {"mid-left", "mid-right", "mid-in", "above-in", "below-in"},
}


def _place(p: Product, line: OcrLine) -> str:
    b = p.block
    aligned = abs(line.x - b.x) < 0.3 * line.h             # wąski opis ("Beziki / 100 g") nad szeroką ceną, równo z lewej
    h = "in" if aligned else "left" if line.cx < b.x else "right" if line.cx > b.x2 else "in"
    beside = h != "in" and line.y < b.y2                   # cena obok opisu, choć jej środek jest już pod ostatnią linią
    v = "above" if line.cy < p.name_top else "below" if line.cy > b.y2 and not beside else "mid"
    return f"{v}-{h}"


# Towar, który bywa sprzedawany na wagę z lady: mięso, wędliny, ryby, owoce i warzywa, ciasta
_BY_WEIGHT_KINDS = {"mieso", "wedliny", "ryby", "ryby_przetw", "owoce_warzywa"}
_CAKE_RE = re.compile(r"ciast|sernik|szarlotk|makowiec|piernik|keks|babk", re.I)


def _sold_by_weight_kind(name: str) -> bool:
    return classify(name) in _BY_WEIGHT_KINDS or bool(_CAKE_RE.search(_norm(name)))


def _typical_cents(value: float) -> bool:
    """Ceny w sklepach kończą się na 9, 0 lub 5 (",99", ",49", ",50", ",95")."""
    return round(value * 100) % 10 in (0, 5, 9)


def _round_price(value: float) -> float:
    """6.992 → 6.99; 11.983 → 11.99 (ceny w sklepach prawie zawsze kończą się na 9)."""
    if abs(value - round(value, 1)) < 0.002:
        return round(value, 1)           # 150 g po 51,33 zł/kg to 7,70, a nie 7,69
    nine = int(value * 10) / 10 + 0.09
    return round(nine if abs(nine - value) <= 0.02 else value, 2)


def _offer_box(p: Product, page: OcrPage) -> str:
    """Prostokąt oferty na stronie (nazwa + ceny) jako 'x,y,w,h' w ułamkach strony — do wycinka z gazetki."""
    xs = [p.block.x, p.block.x2] + [v for t in p.prices for v in (t.line.x, t.line.x2)]
    ys = [p.block.y, p.block.y2] + [v for t in p.prices for v in (t.line.y, t.line.y2)]
    x, y = max(0, min(xs)), max(0, min(ys))
    w, h = min(page.width, max(xs)) - x, min(page.height, max(ys)) - y
    return ",".join(f"{v:.4f}" for v in (x / page.width, y / page.height, w / page.width, h / page.height))


def detect_offer_conditions(text: str, store: str) -> List[str]:
    n = _norm(text)
    out = []
    if any(re.search(rf"(?<!\w){h}" if h == "apka" else h, n) for h in APP_HINTS):       # nie "czapka"
        out.append(STORE_APP.get(store, "z aplikacją lub kartą"))
    m = re.search(r"(\d)\s*\+\s*(\d)\s*gratis", n)
    if m:
        out.append(f"{m.group(1)}+{m.group(2)} gratis")
    # "DRUGI 50% TANIEJ", "-60% na drugi produkt", "drugi tańszy -50%"
    m = re.search(r"drug(?:i|a|ie)\b[^\d%|]{0,25}(\d{1,2})\s*%|(\d{1,2})\s*%\s*(?:taniej\s*)?(?:na\s+)?(?:co\s+)?drug", n)
    if m:
        out.append(f"drugi produkt {m.group(1) or m.group(2)}% taniej")
    # Pierwsze "przy zakupie N" z N >= 2 ("Przy zakupie 1 szt.: 6,99 zł" to cena bez promocji — Stokrotka).
    # "Przy zakupie 6,99 zł" to cena z sąsiedniej linii, nie 6 sztuk (Żabka)
    m = next((m for m in re.finditer(r"(?:przy za[kr]upie|kazda z|kazde z|cena za 1 \w+\.? przy zakupie)\s*(\d{1,2})(?![,.]?\d)", n)
              if 2 <= int(m.group(1)) <= 12), None)
    # "przy zakupie dwóch 4-paków: 5,58 zł/l" (Stokrotka): cena puszki dopiero od ośmiu
    packs = re.search(r"przy za[kr]upie (dwoch|trzech|[23]) (\d{1,2}) ?-? ?pak", n)
    # Sama cena "Przy zakupie 1 szt.: 13,99 zł" w opisie: ta duża obowiązuje dopiero od dwóch
    single = re.search(r"przy za[kr]upie (?:1|jedne[jg]o?) ?(?:szt|opak)\w*\.? ?: ?\d", n)
    back = re.search(r"\bi ?zwroc\w* ?(\d{1,2}) ?szt", n)           # Żabka: "RABAT przy zakupie i ZWROCIE 2 szt." butelek
    if back and 1 <= int(back.group(1)) <= 12:
        out.append(f"przy zakupie {back.group(1)} szt. i zwrocie butelek")
    elif packs:
        out.append(f"przy zakupie {(3 if packs.group(1) in ('trzech', '3') else 2) * int(packs.group(2))} szt.")
    elif (m or single and not any(c.startswith("drugi") for c in out)) and not any("gratis" in c for c in out):
        out.append(f"przy zakupie {m.group(1) if m else 2} szt.")
    points = points_in_price(text)
    if points:
        out.append(points)               # punkty z programu lojalnościowego: "za 280 frikasów"
    m = re.search(r"limit[^\d|]{0,35}(\d{1,3})\s*(szt|kg|opak)", n)
    if m:
        out.append(f"limit {m.group(1)} {m.group(2)}.")
    return out


# "25,98 zł/l", "25.96/1" (OCR: "l" jako "1") — cena za litr albo kilogram, nie za sztukę
_PER_UNIT_TAIL_RE = re.compile(r"/\s*(?:kg|l|1|!|100)|z[łl1t]\s*/\s*$", re.I)


def _bare_price(text: str) -> Optional[float]:
    """"3,59", "2.79", "799 /szt." → cena; dłuższy tekst to nie sama cena."""
    m = BARE_PRICE_RE.match(text.strip())
    if not m or _PER_UNIT_TAIL_RE.search(text):
        return None
    return round(int(m.group(1)) + int(m.group(2)) / 100, 2)


def _overlap_x(a: OcrLine, b: OcrLine) -> bool:
    return a.x < b.x2 and a.x2 > b.x


def _gap(a: OcrLine, b: OcrLine) -> float:
    dx = max(a.x - b.x2, b.x - a.x2, 0)
    dy = max(a.y - b.y2, b.y - a.y2, 0)
    return (dx * dx + dy * dy) ** 0.5


def _second_item_prices(page: OcrPage, products: List[Product], tokens: List[PriceToken], max_dist: float) -> None:
    """Ramka "X /szt. Cena regularna … -22% NA CO DRUGI PRODUKT Y Cena za co drugą szt." (Aldi).

    Kupując dwie sztuki płacisz X + Y, więc ofertą jest średnia cena sztuki przy zakupie 2 szt.
    """
    prices = [(l, v) for l in page.lines for v in [_bare_price(l.text)] if v]
    frames = []
    for label in (l for l in page.lines if SECOND_ITEM_RE.search(_norm(l.text)) and "cena za" not in _norm(l.text)):
        column = [(l, v) for l, v in prices if _overlap_x(l, label)]
        second = min(((l, v) for l, v in column if 0 < l.cy - label.cy < 0.09 * page.height), key=lambda x: x[0].cy, default=None)
        regular = max(((l, v) for l, v in column if 0 < label.cy - l.cy < 0.13 * page.height), key=lambda x: x[0].cy, default=None)
        if not second or not regular or not second[1] < regular[1]:
            continue
        if not any(_is_regular_label(l.text) for l in page.lines if _overlap_x(l, label) and regular[0].y <= l.cy <= label.cy):
            continue
        lowest = any("najni" in _norm(l.text) for l in page.lines if _overlap_x(l, label) and regular[0].y <= l.cy <= label.cy)
        frames.append((Block([label, second[0], regular[0]]), regular, second, lowest))
    # Globalnie od najbliższych par; nazwa stoi na lewo od ramki z ceną (kafelek: nazwa | cena)
    pairs = sorted(
        ((_distance(p.block, b.lines[-1]) * (1 if p.block.x2 <= b.x + 20 else 3), i, j)
         for j, (b, *_) in enumerate(frames) for i, p in enumerate(products) if b.x2 > p.block.x), key=lambda x: x[0])
    taken = set()
    for dist, i, j in pairs:
        p = products[i]
        b, (_, regular), (_, second), lowest = frames[j]
        if dist > max_dist * 0.6:
            break
        if p.prices or j in taken:
            continue
        taken.add(j)
        average = round((regular + second) / 2 + 1e-6, 2)
        fake = OcrLine(text=f"{average:.2f}", x=b.x, y=b.y, w=b.x2 - b.x, h=b.y2 - b.y, conf=1.0)
        p.prices.append(PriceToken(fake, average, used=True))
        p.regular_price = regular
        p.lowest_price = regular if lowest else None
        second_pl = f"{second:.2f}".replace(".", ",")
        p.extra_conditions.append(f"przy zakupie 2 szt. (druga sztuka {second_pl} zł)")
    for t in tokens:
        # "7,99 Cena za co drugą szt." bez czytelnej ceny pierwszej sztuki: za jedną zapłacimy więcej
        if any("cena za co drug" in _norm(l.text) and _overlap_x(l, t.line) and -0.3 * t.line.h < l.y - t.line.y2 < 0.7 * t.line.h
               for l in page.lines):
            t.used = True
    for _, (reg_line, _), (second_line, _), _ in frames:
        for t in tokens:
            if t.line in (reg_line, second_line):
                t.used = True


# Duży napis bez ceny: "1+1", "-50%", "2+1 GRATIS" — kafelek z samą mechaniką promocji
_FREE_RE = re.compile(r"(?<![\d,.])([1-9])\s?\+\s?([1-9])(?![\d,.%])")
_MECHANIC_RE = re.compile(r"\d\s?\+\s?\d|^\W*(?:drug\w+\s*)?[-–]?\s?\d{1,2}\s?%(?!\*)", re.I)      # nie "w zestawie: 0%**"


_SECOND_FOR_RE = re.compile(r"(?:za )?(\d{1,2}) ?z[l1t]")


def _find_deals(page: OcrPage, tokens: List[PriceToken], median_h: float) -> List[PriceToken]:
    """Wielkie "2+1 GRATIS", "DRUGI ZA 2 zł", "DRUGI 50% TANIEJ" zamiast ceny (Biedronka). Cena jednej sztuki stoi w opisie."""
    out = []
    for l in page.lines:
        text = _norm(l.text).strip(" *-–")
        if l.h < 2.1 * median_h or any(t.line is l or _overlap_x(l, t.line) and -0.3 * l.h < t.line.y - l.y2 < 1.6 * l.h for t in tokens):
            continue
        around = " ".join(_norm(o.text) for o in sorted(page.lines, key=lambda o: o.y) if _overlap_x(o, l) and o is not l
                          and -0.9 * l.h < o.y - l.y2 < 0.9 * l.h or _overlap_x(o, l) and 0 <= l.y - o.y2 < 0.7 * l.h)
        free, second, pct = _FREE_RE.search(text), _SECOND_FOR_RE.fullmatch(text), re.fullmatch(r"(\d{2}) ?%", text)
        token = PriceToken(l, 0.0)
        if free and "gratis" in text + around:
            token.free = (int(free.group(1)), int(free.group(2)))
        elif second and re.search(r"drug\w+ (?:\w+ )?za\b", around + " " + text):
            token.second = lambda regular, x=float(second.group(1)): x
        elif pct and re.search(r"\bdrug", around):
            token.second = lambda regular, k=int(pct.group(1)): round(regular * (1 - k / 100) + 1e-6, 2)
        else:
            continue
        out.append(token)
    return out


def _tag_groups(lines: List[OcrLine]) -> List[List[OcrLine]]:
    """Napisy jeden pod drugim ("PRZY ZAKUPIE" / "2 SZT.", "DRUGI" / "50% TANIEJ") to jedna odznaka."""
    groups: List[List[OcrLine]] = []
    for l in sorted(lines, key=lambda l: (l.y, l.x)):
        home = next((g for g in groups if l.y - g[-1].y2 < 0.7 * min(l.h, g[-1].h) and l.cy > g[-1].cy
                     and min(l.x2, g[-1].x2) - max(l.x, g[-1].x) > 0.5 * min(l.w, g[-1].w)), None)
        if home is None:
            groups.append([l])
        else:
            home.append(l)
    return groups


def _fix_struck(value: float, t: PriceToken) -> Optional[float]:
    """Kreska przekreślająca cenę psuje odczyt groszy ("6,99" → "6,29"); wydrukowany procent mówi, które są dobre."""
    pct = _tag_percent(t)
    if not pct:                          # "4,99" przekreślone bywa odczytane jako 4,88 — bez procentu nie ma czym poprawić
        return value if _typical_cents(value) or t.value < 1 else None
    if percent_matches(t.value, value, pct):
        cents = f"{value:.2f}"[-2:]                       # "4,88" i "6,94" to przekreślone 4,99 i 6,99, gdy procent pasuje do obu
        nines = int(value) + (99 if cents[0] in "89" else int(cents[0] + "9")) / 100
        return round(nines, 2) if not _typical_cents(value) and percent_matches(t.value, nines, pct) else value
    fits = [v for v in (round(int(value) + c / 100, 2) for c in range(100)) if _typical_cents(v) and percent_matches(t.value, v, pct)]
    if not fits and round(value * 100) % 100 == 99:
        return value                     # źle przeczytany jest raczej procent
    # Prawie wszystkie ceny regularne kończą się na ,99; poza tym bierzemy najbliższą odczytowi
    return min(fits, key=lambda v: (round(v * 100) % 100 != 99, abs(v - value)), default=None)


def _describe_tokens(page: OcrPage, tokens: List[PriceToken], loose: List[OcrLine], median_h: float,
                     separate_mechanics: bool = False, deals: Sequence[PriceToken] = (), terms_below: bool = False) -> None:
    """separate_mechanics: "−30%" i "1+1 GRATIS" nigdy nie stoją przy cenie, tylko zamiast niej (Stokrotka).

    terms_below: "PRZY ZAKUPIE 3 SZT." stoi zawsze pod ceną (Żabka), a nad ceną jest już z kafelka wyżej.
    Przypisuje odznaki do najbliższych cen i czyta to, co stoi przy samej cenie (przekreślona cena, rola)."""
    # Kafelek "1+1 GRATIS" bez ceny też zbiera swoje odznaki, inaczej trafiłyby do sąsiada z ceną
    mechanics = [l for l in page.lines if l.h >= 2.1 * median_h and _MECHANIC_RE.search(l.text)
                 and not any(t.line is l for t in tokens)
                 and (separate_mechanics or not any(_overlap_x(l, t.line) and -0.3 * l.h < t.line.y - l.y2 < 1.6 * max(l.h, median_h * 2) for t in tokens))]
    dealt = {id(d.line) for d in deals}
    anchors = [(t.line, t) for t in [*tokens, *deals]] + [(l, None) for l in mechanics if id(l) not in dealt]
    if not anchors:
        return

    def dist(tag: OcrLine, anchor: OcrLine) -> float:
        dx = max(tag.x - anchor.x2, anchor.x - tag.x2, 0)
        # Odznaki stoją raczej nad ceną niż pod nią; tuż pod ceną bywa tylko "przy zakupie 2 szt."
        dy = max(anchor.y - tag.y2, 0) if tag.cy < anchor.cy else 1.5 * max(tag.y - anchor.y2, 0)
        if tag.cy > anchor.cy and abs(tag.x - anchor.x) < 2 * median_h and _norm(tag.text).startswith("limit"):
            dy *= 0.5                    # "Limit dzienny 6 szt. na kartę" na dole kafelka, równo z jego lewym brzegiem
        if terms_below and tag.cy < anchor.cy and dy and (_BUY_HEAD_RE.match(_norm(tag.text)) or _BUY_COUNT_RE.fullmatch(_norm(tag.text).strip())):
            dy *= 2
        return math.hypot(1.5 * dx, dy)

    for t in tokens:
        t.is_regular = any(
            re.fullmatch(r"cena (?:poza promocj\w|bez promocji)", fold(o.text).strip(" *:.")) and _overlap_x(o, t.line)
            and -0.3 * t.line.h < t.line.y - o.y2 < 0.7 * t.line.h for o in page.lines)
        if not t.is_regular:
            continue
        # Lidl: wielkie "2 + 1 gratis", pod nim "Cena poza promocją 10,15"
        above = [l for l in page.lines if l.h >= 2.1 * median_h and _FREE_RE.search(_norm(l.text)) and 0 < t.line.y - l.y2 < 0.12 * page.height
                 and l.x < t.line.x2 and l.x2 > t.line.x]
        if above and any("gratis" in _norm(l.text) for l in page.lines if l is above[0] or _gap(l, above[0]) < above[0].h):
            m = _FREE_RE.search(_norm(above[0].text))
            paid, extra = int(m.group(1)), int(m.group(2))
            # Obok bywa gotowy wynik: "To wychodzi za opakowanie 4,89"
            each = next((u for u in tokens if u is not t and abs(u.value - t.value * paid / (paid + extra)) < 0.02
                         and abs(u.line.cy - t.line.cy) < 0.5 * t.line.h), None)
            if not each:
                t.free = (paid, extra)
            owner = each or t
            owner.tags.append(above[0])
            anchors = [(l, o) for l, o in anchors if l is not above[0]] + [(above[0], owner)]

    if separate_mechanics:               # "50%" przy cenie to napis z opakowania ("50% mniej tłuszczu")
        loose = [l for l in loose if not re.search(r"\d\s?%", l.text)]
    groups = []
    for group in _tag_groups([l for l in loose if not any(l is a for a, _ in anchors) and not any(l in t.tags for t in tokens)]):
        groups.append(group)
    # Od najbliższych; odznaka stojąca na innej odznace ("TYLKO Z APLIKACJĄ" nad "72% TANIEJ") idzie z nią do tej samej ceny
    while groups:
        d, k, owner = min(((min(dist(l, a) for l in g for a, t in anchors if t is owner), k, owner)
                           for k, g in enumerate(groups) for owner in {id(t): t for _, t in anchors}.values()),
                          key=lambda x: x[:2])
        group = groups.pop(k)
        if owner is None or min(_gap(l, owner.line) for l in group) >= 0.12 * page.height:
            continue
        # Stokrotka: "z aplikacją" jest zawsze nad ceną; pod nią należy do następnego kafelka
        if separate_mechanics and group[0].cy > owner.line.cy and _norm(group[0].text).startswith("z aplikac"):
            continue
        # Aldi: "1+1 GRATIS" pod ceną otwiera następny kafelek
        if group[0].cy > owner.line.y2 and any(_FREE_RE.search(_norm(l.text)) for l in group) and _overlap_x(group[0], owner.line):
            continue
        # Żabka odwrotnie: "Cena z Żappką" stoi pod ceną, więc ta nad ceną jest z kafelka wyżej
        if group[0].cy < owner.line.cy and re.search(r"cena ?z ?zappk", _norm(group[0].text)):
            continue
        owner.tags += group
        anchors += [(l, owner) for l in group if l.cy < owner.line.cy and _is_tag(l)]
    for t in tokens:
        t.tags.sort(key=lambda l: (l.y, l.x))
        _fix_by_tags(t)
        l = t.line
        near = [(o, v) for o in page.lines for v in [_bare_price(o.text)]
                if v and o is not l and o.h < 0.75 * l.h and t.value < v <= 4 * t.value and _gap(o, l) < 0.6 * l.h
                and o.cy > l.y and o.x - l.x2 < 0.8 * l.h
                and (o.cx > l.x + 0.2 * l.w or o.cy > l.y2 and abs(o.x - l.x) < 0.4 * l.h)]
        if near and not any(o is x.line for o, _ in near for x in tokens):
            raw = min(near, key=lambda x: _gap(x[0], l))[1]
            fits = [v for v in _readings(t) if percent_matches(v, raw, _tag_percent(t))]
            if t.unsure and not t.partial and fits:
                t.value, t.unsure = fits[0], False        # "-35%" i przekreślone 1,99 potwierdzają odczyt 1,29
            t.struck, t.struck_raw = _fix_struck(raw, t), raw
        for tag in t.tags:
            if _norm(tag.text).strip() == "bez aplikacji":          # "z aplikacją 14,99 / bez aplikacji 17,99/kg"
                without = [m for o in page.lines if _overlap_x(o, tag) and 0 < o.cy - tag.cy < 2 * tag.h + o.h
                           for m in [PRICE_COMMA_RE.match(o.text.strip())] if m]
                t.without_app = _num(".".join(without[0].groups())) if without else None
            m = _PCT_OFF_RE.match(_norm(tag.text))
            if m and percent_matches(t.value, _num(m.group(2)), int(m.group(1))):
                t.struck = t.struck or _num(m.group(2))


def _fix_by_tags(t: PriceToken) -> None:
    """"-45% OD 46,99 ZŁ" i "-1% OD 25,99 ZŁ" nad i pod ceną "25,13": z obu wychodzi 25,73."""
    badges = [(_num(m.group(2)), int(m.group(1))) for l in t.tags for m in [_PCT_OFF_RE.match(_norm(l.text))] if m]
    if not badges or any(percent_matches(t.value, *b) for b in badges):
        return
    fits = [v for v in dict.fromkeys([*t.alts, *digit_variants(t.value)]) if (_typical_cents(v) or len(badges) > 1) and all(percent_matches(v, *b) for b in badges)]
    if len(fits) == 1:
        t.value, t.unsure = fits[0], False


_PACK_LABEL_RE = re.compile(r"cena ?za ?1 ?(?:szt|opak)\.?(?: ?poza ?promocj\w)?|poza ?promocj\w")


def _regular_near_label(p: Product, page: OcrPage, median_h: float, products: Sequence[Product] = ()) -> None:
    """Cena regularna w osobnej ramce na prawo od etykiety "Cena przed obniżką" (Biedronka)."""
    b = p.block
    # Ramki "Cena za 1 szt. / poza promocją: | 13,49" stoją pod opisem jako osobne bloki; w drugiej linii OCR bywa pusty
    frames = [l for l in page.lines if not any(l is x for x in b.lines) and b.x - 2 * median_h < l.x < b.x2 + 4 * median_h
              and p.name_top < l.y < b.y2 + 4 * median_h and not any(
                  q is not p and abs(q.block.x - l.x) < 1.5 * median_h and abs(q.block.y - b.y) < 6 * median_h for q in products) and _PACK_LABEL_RE.fullmatch(_norm(l.text).strip(" :."))]
    for label in [l for l in b.lines if _is_regular_label(l.text) or _PACK_LABEL_RE.fullmatch(_norm(l.text).strip(" :."))] + frames:
        near = sorted(
            (l for l in page.lines if l is not label and 0 <= l.x - label.x2 < 6 * median_h
             and len(l.text) < 25 and l.h < 2.2 * label.h and abs(l.cy - label.cy) < 2.5 * median_h and PRICE_COMMA_RE.search(l.text)
             and not re.search(r"\d\s*/(?!\s?opak)", l.text)),
            key=lambda l: (abs(l.cy - label.cy), l.x),
        )
        # Gdy OCR zgubił liczbę z tej ramki, najbliższa jest z następnej, za jej własną etykietą
        if near and not any(label.x2 < o.x < near[0].x and abs(o.cy - label.cy) < 2.5 * median_h and o is not near[0]
                            and (_is_regular_label(o.text) or _PACK_LABEL_RE.fullmatch(_norm(o.text).strip(" :."))) for o in page.lines):
            m = PRICE_COMMA_RE.search(near[0].text)
            value = int(m.group(1)) + int(m.group(2)) / 100
            # "Najniższa cena / z 30 dni przed / obniżką:" — słowo "najniższa" bywa dwie linie wyżej
            above = [l for l in p.block.lines if _overlap_x(l, label) and 0 <= label.cy - l.cy < 3 * label.h]
            if any("najni" in _norm(l.text) for l in above):
                p.facts.lowest = p.facts.lowest or value
            else:
                p.facts.regular = p.facts.regular or value


def _regular_above(t: PriceToken, page: OcrPage) -> Optional[float]:
    """Aldi: nad ceną promocyjną stoi "5,99 /szt. Cena regularna/najniższa cena sprzed pierwszej obniżki"."""
    l = t.line
    labels = [o for o in page.lines if _is_regular_label(o.text) and _overlap_x(o, l) and 0 < l.y - o.y2 < 0.11 * page.height]
    if not labels:
        return None
    top = min(labels, key=lambda o: o.y)
    prices = [(o, v) for o in page.lines for v in [_bare_price(o.text)]
              if v and o is not l and _overlap_x(o, l) and 0 < top.cy - o.cy < 2.2 * max(o.h, top.h)
              and o.h < 0.9 * l.h]       # równie duża cena należy do kafelka wyżej
    if not prices or "supercena" in _norm(t.tag_text):
        return None
    value = max(prices, key=lambda x: x[0].cy)[1]
    return value if t.value < value <= 4 * t.value else None


# "17,97 ZŁ ZA 3-PAK" nad ceną "5,99 para": kupuje się cały pakiet
_PACK_RE = re.compile(r"(\d{1,3}[,.]\d{2})\s*z[l1t]\s*za\s*(\d{1,2})\s*-?\s*pa[kc]")


def _tag_percent(t: PriceToken) -> Optional[int]:
    m = re.search(r"(?<!\d)[-–]?\s?(\d{1,2})\s?%", " ".join(l.text for l in t.tags if "drug" not in _norm(l.text)))
    return int(m.group(1)) if m and 5 <= int(m.group(1)) <= 95 else None


def _regular_from_badge(t: PriceToken) -> Optional[float]:
    """Cena przed obniżką policzona z odznaki "-25%", gdy samej ceny nie dało się odczytać: 5,99 zł → 7,99 zł.

    Tylko gdy pasuje dokładnie jedna cena z końcówką ,99 (na znanych cenach zgadza się w ponad 90%, reszta o parę groszy).
    """
    badges = [m for l in t.tags for m in [re.fullmatch(r"[-–]?\s?(\d{2})\s?%(?:\s*taniej)?", _norm(l.text).strip(" *"))] if m]
    if len({m.group(1) for m in badges}) != 1 or any("drug" in _norm(l.text) for l in t.tags):
        return None
    pct = int(badges[0].group(1))
    fits = [z + 0.99 for z in range(int(t.value), int(t.value * 4) + 1) if percent_matches(t.value, z + 0.99, pct)]
    return round(fits[0], 2) if len(fits) == 1 and pct >= 5 else None


def _evidence(p: Product, t: PriceToken, value: float) -> int:
    """2 = cena potwierdzona, 1 = prawdopodobna, 0 = brak danych, -1 = sprzeczna z opisem."""
    level = p.facts.check(value)
    if level == 2:
        return 2
    if t.free:                           # "2+1 gratis, cena poza promocją 10,15": ta sama liczba co w opisie
        return 2 if any(r and abs(r - value) < 0.005 for r in (p.facts.regular, p.facts.lowest)) else max(level, 0)
    regs = [r for r in (p.facts.regular, p.facts.lowest, p.facts.single, p.regular_price) if r]
    pct = _tag_percent(t)
    if any(percent_matches(value, r, pct) for r in regs):
        return 2
    # Przekreślona cena przy dużej cenie to ta sama liczba co "cena przed obniżką" w opisie
    if level >= 0 and t.struck and value < t.struck and any(abs(t.struck - r) < 0.005 for r in regs):
        return 2
    # Aldi: "opak. 500 g (1 kg = 49,98)" zamiast 19,98 przy "-23% 9,99 12,99": trzy liczby z metki przeważają nad jedną cyfrą w opisie
    if level < 0 and t.struck and percent_matches(value, t.struck, pct) and p.facts.misprinted(value):
        return 1
    return level


def _readings(t: PriceToken) -> List[float]:
    return [t.value] + [a for a in t.alts if abs(a - t.value) > 0.004]


def _best_reading(p: Product, t: PriceToken, repair: bool = False) -> Tuple[int, float]:
    """Odczyt ceny najlepiej zgodny z opisem produktu. repair: także z jedną cyfrą źle przeczytaną."""
    if t.partial:
        fits = [v for v in map(_round_price, p.facts.expected()) if int(v) in map(int, _readings(t)) and _typical_cents(v)]
        return (2, fits[0]) if fits else (-1, t.value)
    expected = p.facts.expected()
    # Inne odczyty tylko z potwierdzeniem: "49,99" nie wygra z 4,99 dlatego, że opis mniej mu przeczy
    level, value = max(((e, v) for v in _readings(t) for e in [_evidence(p, t, v)] if e == 2 or v == t.value),
                       key=lambda x: (x[0], -min((abs(x[1] - e) for e in expected), default=0) if x[0] == 2 else 0))
    if level == 0 and t.unsure:
        return -1, value                 # każdy odczyt inny, a opis nie rozstrzyga — lepiej bez oferty
    if level < 2 and repair:
        fixed = [v for r in _readings(t) for v in digit_variants(r) if _typical_cents(v) and _evidence(p, t, v) == 2]
        if fixed:
            return 2, fixed[0]
        # OCR źle przeczytał grosze w indeksie górnym ("6⁹⁹" → "622"), ale złotówki się zgadzają
        for e in p.facts.expected():
            if any(int(r) == int(e) and r >= 1 and not _typical_cents(r) for r in _readings(t)):
                return 2, _round_price(e)
    return level, value


# "1 l" OCR czyta jako "11", "1 1" albo "1|": samo w linii albo przed ceną ("11 - 4,00 zł przy zakupie 2 szt.")
_LITRE_RE = re.compile(r"(?:^|(?<=rodzaje, )|(?<=\*, ))1\s?[1|I!](?=\s*$|\s?[-;]\s?(?:\d{1,3}[.,]\d{2}\s?z|r[oóö]))")


_DOUBLED_LITRE_RE = re.compile(r"(?<![\d,.])11 l(?=\s?;)")               # "11 l; pomidorowo-warzywny" to 1 l soku


_DEGREE_SIZE_RE = re.compile(r"(\d)\s?[°º]\s?(?=(?:k?g|m?l)\b)")               # "350°g"
# Drobny druk dwóch kafelków sczytany jako jedna linia: "…skyr, Przy zakupie 1 szt.: 4,79 zł"
_NEXT_COLUMN_RE = re.compile(r"\s(?=(?:Przy zakupie \d|Najni[żz]sza cena z)\b)")


def _two_names(l: OcrLine, lines: List[OcrLine]) -> Optional[Tuple[int, int]]:
    """"KAWA EKSP. ZBOŻOWA NAPÓJ KAWOWY": nazwy dwóch kafelków w jednej linii. (miejsce podziału w tekście, x drugiej kolumny)

    Pod spodem obie kolumny muszą mieć po dwie linie zaczynające się równo, w tym własną gramaturę, a żadna nie może
    przechodzić przez granicę.
    """
    if not l.text.isupper() or l.text.count(" ") < 1:
        return None
    under = [o for o in lines if o is not l and 0 < o.cy - l.cy < 6 * l.h and o.x < l.x2 and o.x2 > l.x]
    left = [o for o in under if abs(o.x - l.x) < 0.5 * l.h]
    for x in sorted({o.x for o in under if o.x > l.x + 0.25 * l.w and o.x < l.x2 - 0.15 * l.w}):
        right = [o for o in under if abs(o.x - x) < 0.3 * l.h]
        if not all(len(c) > 1 and any(o.text[:1].isdigit() and parse_size(o.text) for o in c) for c in (left, right)) or any(o.x < x - 0.3 * l.h and o.x2 > x + 0.3 * l.h for o in under):
            continue
        cuts = [i for i, c in enumerate(l.text) if c == " "]
        cut = min(cuts, key=lambda i: abs(l.x + l.w * (i + 1) / len(l.text) - x))
        if abs(l.x + l.w * (cut + 1) / len(l.text) - x) < 1.5 * l.h:
            return cut, x
    return None


def _split_columns(lines: List[OcrLine], width: int) -> List[OcrLine]:
    out = []
    for l in lines:
        names = _two_names(l, lines) if l.w > 0.25 * width else None
        if names:
            cut, x = names
            out += [OcrLine(l.x, l.y, x - l.h // 3 - l.x, l.h, l.text[:cut], l.conf), OcrLine(x, l.y, l.x2 - x, l.h, l.text[cut + 1:], l.conf)]
            continue
        m = next((m for m in _NEXT_COLUMN_RE.finditer(l.text) if l.w > 0.25 * width), None)
        x = l.x + l.w * m.end() / len(l.text) if m else 0
        # Druga część musi się zaczynać tam, gdzie zaczynają się linie następnej kolumny
        start = min((o.x for o in lines if o is not l and abs(o.x - x) < 2.5 * l.h and abs(o.cy - l.cy) < 6 * l.h), key=lambda v: abs(v - x), default=None) if m else None
        if start is None:
            out.append(l)
        else:
            out += [OcrLine(l.x, l.y, start - 2 * (l.h // 3) - l.x, l.h, l.text[:m.start()], l.conf),
                    OcrLine(start, l.y, l.x2 - start, l.h, l.text[m.end():], l.conf)]
    return out


def extract_offers(page: OcrPage, store: str, page_number: int = 1, ref: Optional[date] = None,
                   not_before: Optional[date] = None, search: bool = True, owners: Optional[Dict[int, Block]] = None, line_h: Optional[float] = None) -> List[Dict]:
    """Zwraca surowe oferty w formacie DealParser (name, promo_price, regular_price, conditions...).

    ref: dzień, względem którego czytamy daty bez roku — wtedy oferty dostają valid_from / valid_to z naklejki,
    banera albo ze strony (tylko te końce, które wydrukowano). not_before: początek ważności gazetki.
    search: szukać na obrazie strony cen, których nie ma w OCR. owners: {id linii z ceną: opis, przy którym ją znaleziono}.
    line_h: wysokość drobnego druku z pierwszego czytania (dopisane ceny by ją zmieniły, a z nią podział na opisy).
    """
    page.lines = _split_columns(page.lines, page.width)
    for l in page.lines:
        l.text = _DOUBLED_LITRE_RE.sub("1 l", _LITRE_RE.sub("1 l", re.sub(r"\bbez plikacji\b", "bez aplikacji", re.sub(r"\bTopak\b", "1 opak", l.text.translate(HOMOGLYPHS)))))
        l.text = _DEGREE_SIZE_RE.sub(r"\1 ", l.text)
        litres = re.fullmatch(r"([2-9])\s?[1I|]", l.text.strip())            # "21" nad "1 L = 16,50" to 2 l
        if litres and any(0 < o.y - l.y < 5 * l.h and abs(o.x - l.x) < l.h and re.match(r"1 ?[Ll] ?=", o.text) for o in page.lines):
            l.text = f"{litres.group(1)} l"
    text_heights = [l.h for l in page.lines if len(l.text) > 3]
    if not text_heights:
        return []
    median_h = line_h or statistics.median(text_heights)
    banners = find_date_banners(page, ref, not_before)
    dated = [l for b in banners for l in b.lines]
    tokens = find_price_tokens(page, median_h, skip=dated, store=store)
    if search and store in SUPERCENA_ABOVE and page.path is not None:
        lost = _under_supercena(page, tokens, median_h)
        if lost:
            page.lines = [l for l in page.lines if not any(_covers(f, l) for f in lost)] + lost
            tokens = find_price_tokens(page, median_h, skip=dated, store=store)
    tags = find_tag_lines(page)
    # Naklejki z datą i odznaki nie wchodzą do opisów; daty w linii z nazwą ("TYLKO 14.12 Masło") zostają
    outside = {id(l) for l in tags} | {id(l) for l in dated if _is_date_only(l.text)}
    outside |= {id(l) for l in page.lines if is_points_bar(l)}
    # Stokrotka: "bez aplikacji / 17,99/kg / 24,99" to dalszy ciąg metki
    outside |= {id(l) for tag in tags if _norm(tag.text).strip() == "bez aplikacji" for l in page.lines
                if _overlap_x(l, tag) and 0 < l.cy - tag.cy < 3.5 * tag.h and re.match(r"\d{1,3}[,.]\d{2}(?:\s?/\s?\w+)?\W*$", l.text)}
    blocks = build_blocks([l for l in page.lines if id(l) not in outside], median_h, page.width)
    caps = store in PRICE_BELOW_NAME         # Stokrotka: nazwy WIELKIMI LITERAMI
    products = [p for p in (block_to_product(b, median_h, caps) for b in blocks) if p]
    for p in products if caps else []:
        _price_in_name(p)
    product_blocks = {id(p.block) for p in products}
    max_dist = page.width * 0.32

    # Bloki z nazwą, które nie stały się produktem (np. brak gramatury): cena przy nich nie jest dla sąsiada
    # Odznaki ("NA STAŁE W OFERCIE"), stopka i napisy z opakowań, które nie nazywają towaru, o cenę nie konkurują
    def claims_price(b: Block) -> bool:
        names = [l.text for l in b.lines if _is_name_line(l.text) and l.h > median_h * 0.8 and not _is_regular_label(l.text)]
        return bool(names) and b.y < 0.92 * page.height and (
            classify(" ".join(names)) is not None or any(_is_detail_line(l.text) for l in b.lines))

    strangers = [Product(b, "", None, name_top=b.y) for b in blocks if id(b) not in product_blocks and claims_price(b)]
    # Odznaki to krótkie napisy spoza opisów produktów i spoza drobnego druku na pół strony
    described = {id(l) for l in dated} | {id(l) for p in products for l in p.block.lines} | {
        id(l) for p in strangers if any(_is_detail_line(l.text) for l in p.block.lines) for l in p.block.lines}
    loose = [l for l in page.lines if id(l) not in described and len(l.text) <= 45 and l.w < 0.5 * page.width]
    deals = _find_deals(page, tokens, median_h)
    _describe_tokens(page, tokens, loose, median_h, separate_mechanics=store in PRICE_BELOW_NAME, deals=deals, terms_below=store == "Żabka")
    for p in products:
        _regular_near_label(p, page, median_h, products)
    _second_item_prices(page, products, tokens, max_dist)
    promo = [t for t in tokens if not t.is_regular or t.free]

    places = PRICE_PLACES.get(store)
    below = False
    if store in PRICE_BELOW_NAME:
        # Część stron ma układ "nazwa → zdjęcie → cena", część "cena → nazwa": rozstrzygają ceny pewne
        votes = [_place(p, t.line).split("-")[0] for p in products for t in promo
                 if _distance(p.block, t.line) < max_dist and p.facts.check(t.value) == 2]
        margin = votes.count("below") - votes.count("above")
        if not margin and products and promo:
            # Bez pewnych cen: czy strona kończy się ceną, czy nazwą?
            # (początku strony nie sprawdzamy: nad ceną w obu układach stoją napisy z opakowań)
            # Cenę na dole strony OCR czasem gubi, a zostaje po niej samo "/100 g"
            units = [l.cy for l in tags if re.fullmatch(r"/ ?(?:100 ?g|kg|szt)\.?", _norm(l.text).strip())]
            margin = 1 if max([t.line.cy for t in promo] + units) > max(p.block.y2 for p in products) else -1
        below = page_number > 1 and margin >= 0
        places = {"below-in", "below-right", "mid-right", "mid-left"} if below else {"above-in", "mid-left", "mid-in", "mid-right"}
        if page_number == 1:
            places = None                    # okładka ma swobodny układ
        elif _mixed_layout(products, promo, median_h):
            below, places = False, None      # raz nazwa nad ceną, raz pod nią, ale zawsze przy niej: rozstrzyga odległość

    # Kafelki bez ceny: "1+1 GRATIS", "drugi −50%" zamiast ceny (Stokrotka)
    mechanics = [l for l in page.lines if l.h >= 2.1 * median_h and _MECHANIC_RE.search(l.text)] if below else []

    def priceless(p: Product, before: float = float("inf")) -> bool:
        return any(_below_distance(p.block, l) < min(before, page.height * 0.36) for l in mechanics)

    def owned(p: Product, t: PriceToken) -> Optional[bool]:
        """Czy to przy tym opisie drugi odczyt znalazł cenę; None = cena z pierwszego odczytu."""
        block = (owners or {}).get(id(t.line))
        return block and block.x < p.block.x2 and block.x2 > p.block.x and block.y < p.block.y2 and block.y2 > p.block.y

    def foreign(p: Product, t: PriceToken) -> bool:
        return owned(p, t) is False

    def usual(p: Product, t: PriceToken) -> bool:
        return places is None or _place(p, t.line) in places

    def cost(p: Product, t: PriceToken) -> float:
        if below:
            under = _below_distance(p.block, t.line)
            if under < page.height * 0.36:
                return under * 0.5
        return _distance(p.block, t.line) * (1 if usual(p, t) else 2.5) + (0 if usual(p, t) else 4 * median_h)

    def reachable(p: Product, t: PriceToken, share: float) -> bool:
        return (_distance(p.block, t.line) < max_dist * share
                or below and _below_distance(p.block, t.line) < page.height * 0.36)

    def assign(min_level: int, share: float, limit: float, repair: bool = False) -> None:
        """Łączy produkty z cenami od najkrótszych odległości; min_level: jak pewna musi być cena."""
        pairs = []
        for i, p in enumerate(products):
            if p.prices:
                continue
            for j, t in enumerate(promo):
                if t.used or foreign(p, t) or not (owned(p, t) or reachable(p, t, share)):
                    continue
                level, value = _best_reading(p, t, repair)
                if owned(p, t) and level >= max(0, min_level):
                    pairs.append((0, i, j, value))
                    continue
                if level < 2 and below and _place(p, t.line).startswith("above"):
                    continue             # w układzie "nazwa → cena" cena nad nazwą należy do kafelka wyżej
                if level < 2 and store == "Aldi" and t.line.x2 < p.block.x:
                    continue             # kafelki w rzędzie: cena na lewo od nazwy jest sąsiada
                if level < 2 and (t.line.h < 0.025 * page.height          # napis z opakowania, nie cena
                                  or below and priceless(p, _below_distance(p.block, t.line))
                                  or any(cost(p, d) < 0.5 * cost(p, t) for d in deals)):     # "DRUGI PRODUKT 50% TANIEJ" tuż przy nazwie
                    continue
                if level >= min_level:
                    c = cost(p, t) * (0.5 if level == 1 else 1)
                    if c - (0 if usual(p, t) else 4 * median_h) < limit:
                        pairs.append((c, i, j, value))
        for c, i, j, value in sorted(pairs):
            p, t = products[i], promo[j]
            if p.prices or t.used:
                continue
            if min_level < 2 and _belongs_elsewhere(p, t, c):
                continue
            t.value, t.used = value, True
            p.prices.append(t)

    def _belongs_elsewhere(p: Product, t: PriceToken, c: float) -> bool:
        if c < 0.5 * median_h:
            return False                 # cena przylega do nazwy
        # W układzie "nazwa → zdjęcie → cena" najbliżej ceny stoją napisy z opakowania albo następny kafelek
        return any(cost(q, t) < 0.5 * c for q in ([] if below else strangers) + [q for q in products if q is not p and not q.prices])

    # 1) Ceny potwierdzone rachunkiem; potem z poprawką jednej źle przeczytanej cyfry; na końcu bez dowodu
    assign(2, 1.0, float("inf"))
    assign(2, 0.6, max_dist * 0.6, repair=True)
    assign(0, 0.6, max_dist * 0.6)
    if store == "Aldi":
        assign(0, 1.0, max_dist)         # szeroki kafelek na górze strony: "Mango" z lewej, cena z prawej
    if below and page_number > 1:
        assign(0, 0.0, 0.18 * page.height)       # wysoki kafelek: między nazwą a ceną stoi duże zdjęcie
    if store in PRICE_BELOW_NAME and page_number == 1:
        below = True                         # okładka: na końcu ceny daleko pod nazwą
        assign(0, 0.0, max_dist * 0.6)

    if below and page_number > 1:
        # Pojedyncze kafelki "cena → nazwa" na stronie o odwrotnym układzie: cena tuż nad nazwą, której nikt nie wziął
        for p in products:
            touching = [t for t in promo if not t.used and not t.unsure and not t.partial and _place(p, t.line) == "above-in" and _evidence(p, t, t.value) >= 0
                        and _distance(p.block, t.line) < 2 * median_h]
            if not p.prices and touching and not priceless(p):
                t = min(touching, key=lambda t: _distance(p.block, t.line))
                t.used = True
                p.prices.append(t)

    if store in PRICE_BELOW_NAME and page_number > 1:
        # Kafelki na całą szerokość strony: nazwa z lewej, cena w przeciwnym rogu, za daleko dla zwykłych odległości
        for p in products:
            under = [t for t in promo if p.block.y2 < t.line.cy < min(p.block.y2 + 0.36 * page.height, 0.95 * page.height)
                     and not foreign(p, t) and t.line.h > 0.025 * page.height]
            proven = [(t, v) for t in under if not t.used for level, v in [_best_reading(p, t)] if level == 2
                      and not any(q is not p and not q.prices and _best_reading(q, t)[0] == 2 for q in products)]
            # Bez rachunku (mandarynki "1 kg") tylko, gdy w kafelku między tą nazwą a następną nie ma innej nazwy ani ceny
            others = [q for q in products + strangers if q is not p]
            right = min((q.block.x for q in others if q.block.x > p.block.x2 and abs(q.name_top - p.name_top) < 0.03 * page.height), default=page.width)
            bottom = min((q.name_top for q in others if q.name_top > p.block.y2 and p.block.x - median_h < q.block.x < right), default=0.93 * page.height)

            def inside(l: OcrLine, left: int = p.block.x, right: int = right, top: int = p.block.y2, bottom: float = bottom) -> bool:
                return left <= l.x < right and top < l.cy < bottom

            row = [t for t in under if inside(t.line)]
            if below and not proven and p.name.split()[0].isupper() and len(row) == 1 and not row[0].used and not any(inside(l) for l in mechanics):
                proven = [(row[0], v) for level, v in [_best_reading(p, row[0])] if level >= 0]
            if not p.prices and len(proven) == 1:
                t, t.value = proven[0]
                t.used = True
                p.prices.append(t)

    # Ceny, której OCR strony nie zobaczył albo przekręcił, szukamy jeszcze raz przy opisach bez ceny
    if search:
        found = _missing_prices(page, [p for p in products if not p.prices], tokens, median_h, below and page_number > 1, places or set())
        if found:                        # od nowa: odznaki, daty i sąsiednie ceny też muszą o nich wiedzieć
            hidden = {id(l) for l in page.lines for f, _ in found if _covers(f, l)}
            page = OcrPage(page.width, page.height, [l for l in page.lines if id(l) not in hidden] + [f for f, _ in found], page.path)
            return extract_offers(page, store, page_number, ref, not_before, search=False,
                                  owners={id(f): b for f, b in found}, line_h=median_h)

    # Kafelki z samą mechaniką promocji: cenę liczymy z ceny jednej sztuki podanej w opisie
    pairs = sorted((cost(p, d), i, j) for i, p in enumerate(products) if not p.prices and p.unit_regular
                   for j, d in enumerate(deals) if usual(p, d) and reachable(p, d, 0.6))
    for c, i, j in pairs:
        p, d = products[i], deals[j]
        if p.prices or d.used or c > max_dist * 0.6:
            continue
        d.used, d.value = True, p.unit_regular
        if d.second:
            second = d.second(d.value)
            p.regular_price, d.value = d.value, round((d.value + second) / 2 + 1e-6, 2)
            p.extra_conditions.append("przy zakupie 2 szt. (druga sztuka %s zł)" % f"{second:.2f}".replace(".", ","))
        p.prices.append(d)

    # 2) Druga, niższa cena "z aplikacją/kartą" obok tego samego produktu
    #    (nie w sklepach z jedną ceną w kafelku — tam niższa cena obok należy do sąsiedniego produktu)
    for p in ([] if store in PRICE_BELOW_NAME else products):
        if not p.prices:
            continue
        main = p.prices[0]
        for t in promo:
            if t.used or t.free or t.partial or t.unsure or foreign(p, t) or t.value >= main.value * 0.97:
                continue
            stacked = _overlap_x(t.line, main.line) and _gap(t.line, main.line) < 0.16 * page.height
            level = _best_reading(p, t)[0]
            if not stacked and (level < 2 or _distance(p.block, t.line) > max_dist * 0.8):
                continue
            if level < 2 and any(_distance(q.block, t.line) < min(_distance(p.block, t.line), _gap(t.line, main.line))
                                 for q in strangers + [q for q in products if not q.prices]):
                continue                 # to cena innego produktu, stojącego bliżej
            pct = _tag_percent(t)
            regs = [r for r in (p.facts.regular, p.facts.lowest, main.struck, p.regular_price) if r]
            if pct and regs and not any(percent_matches(t.value, r, pct) for r in regs):
                continue
            if level < 0 and not (pct and regs) and not (t.struck and t.struck in regs):
                # Cena jednostkowa w opisie dotyczy zwykłej ceny; cena z aplikacją musi mieć inny dowód
                if not stacked:
                    continue
            if any(h in _norm(t.tag_text) for h in APP_HINTS):
                t.used = True
                p.prices.append(t)
                break

    # 3) Produkty bez gramatury ("Jemioła polska", "Poinsecja 7-pędowa") — tylko z ceną tuż przy nazwie,
    #    inaczej to raczej hasło reklamowe
    for b in blocks:
        if id(b) in product_blocks:
            continue
        p = block_to_product(b, median_h, caps, require_size=False)
        # Tylko rozpoznany rodzaj jedzenia/chemii z nazwą od wielkiej litery ("1 opakowanie", "pierwszej obniżki",
        # zniekształcone logotypy i hasła odpadają)
        # Jedno słowo ("Kabanosy") tylko z drobnym drukiem pod spodem
        if not p or len(p.name.split()) < 2 and not any(_is_detail_line(l.text) or _VARIANTS_LINE_RE.fullmatch(_norm(l.text).strip()) for l in b.lines) or not p.name[0].isupper():
            continue
        if p.name.isupper() or classify(p.name) is None:
            # Stokrotka: "ŚWIECA ZAPACHOWA W SŁOIKU" bez gramatury; napis z opakowania nie stoi równo z metką
            if classify(p.name) in _BY_WEIGHT_KINDS:
                continue                 # "ŁOPATKA DO CIASTA"; mięso i warzywa zawsze mają wagę albo cenę za kg
            tiles_near = [t for t in promo if not t.used and not t.unsure and not t.partial and store in PRICE_BELOW_NAME]
            tile = min((t for t in tiles_near if _tile_offset(b, t, median_h) is not None), key=lambda t: _tile_offset(b, t, median_h), default=None)
            if tile and not any(q is not b and _name_words(q) and (_tile_offset(q, tile, median_h) or 9e9) < _tile_offset(b, tile, median_h) for q in blocks):
                tile.used, p.beside_tile = True, True
                p.prices.append(tile)
                products.append(p)
            continue
        near = [t for t in promo if not t.used and not foreign(p, t) and not t.unsure and not t.partial and not (below and page_number > 1 and _place(p, t.line).startswith("above"))
                and _evidence(p, t, t.value) >= 0
                and (_distance(b, t.line) < 1.6 * median_h or _touches_through_tags(b, t, median_h))]
        if near:
            t = min(near, key=lambda t: _distance(b, t.line))
            t.used = True
            p.prices.append(t)
            products.append(p)

    if not any(p.prices for p in products):
        products = _listed_products(page, promo) or products

    offers = []
    priced = [p for p in products if p.prices]
    if store in STRUCK_IN_CORNER and page.path is not None:
        for p in priced:
            _check_struck(p, p.prices[0], page)
    if page.path is not None:
        for p in priced:
            if not p.size and not p.facts.unit_prices and not p.beside_tile and classify(p.name) not in (None, "dom"):
                p.size = _search_size(p, page, median_h)
        for p in priced:
            if _PACKAGING_NAME_RE.fullmatch(p.name):
                _name_above(p, page, median_h)
            elif not p.priced_in_name:
                _reread_name(p, page, median_h, caps)
    dates = PageDates(page, banners=banners)
    tiles: Dict[int, List[Tuple[int, int, int, int]]] = {
        -1 - j: [(t.line.x, t.line.y, t.line.x2, t.line.y2)] for j, t in enumerate(tokens) if not t.used}
    for i, p in enumerate(priced):
        tiles[i] = [(l.x, l.y, l.x2, l.y2) for t in p.prices for l in
                    [t.line] + [tag for tag in t.tags if tag.cy < t.line.cy and _MECHANIC_RE.search(tag.text)]]
        # "bez aplikacji 14,99" pod dużą ceną to dalej ten sam kafelek; naklejka z datą stoi czasem obok niego
        tiles[i] += [(tag.x, tag.y, tag.x2, tag.y2 + 2 * tag.h) for t in p.prices for tag in t.tags if _norm(tag.text).strip(" .") == "bez aplikacji"]
    stickers = dates.assign_stickers(tiles) if ref else {}
    app = STORE_APP.get(store, "z aplikacją lub kartą")
    everywhere = page_conditions(page, app)
    bars = points_bars(page, {i: [(p.block.x, p.block.y, p.block.x2, p.block.y2)] + [
        (t.line.x, t.line.y, t.line.x2, t.line.y2) for t in p.prices] for i, p in enumerate(priced)})
    for i, p in enumerate(priced):
        base = _base_offer(p, page, page_number, caps)
        if ref:
            t = p.prices[0].line
            start, end = dates.at((min(t.x, p.block.x), min(t.y, p.name_top), t.x2, max(t.y2, p.name_top)), stickers.get(i))
            base.update({k: v for k, v in (("valid_from", start), ("valid_to", end)) if v})
        extra = everywhere + ([app, bars[i]] if i in bars else [])
        offers += [{**o, "conditions": _with(o["conditions"], extra)} for o in _offers_for(p, base, page, store)]
    return offers


def _with(conditions: Optional[str], extra: List[str]) -> Optional[str]:
    """Dopisuje warunki strony przed warunkami kafelka, bez powtórzeń."""
    own = conditions.split(", ") if conditions else []
    return ", ".join([c for c in dict.fromkeys(extra) if c not in own] + own) or None


# "Ser Camembert lekki Président 120 g - 7,50 zł, Ser Królewski Sierpc 135 g - 7,99 zł"
_LISTED_RE = re.compile(r"(?:^|[,.:;*])\s*([^\W\d][^;:.\d]{5,80}?)\s(\d+(?:,\d+)?)\s?(g|kg|l|ml|1)\s?-\s?(\d{1,2},\d{2})\s?zł")


# Sklepy, w których żółta albo pomarańczowa metka ma nad ceną pasek "SUPERCENA"
SUPERCENA_ABOVE = {"POLOmarket", "Stokrotka"}
_TILE_PRICE_RE = re.compile(r"(\d{1,3})\s?[,.]?\s?(\d[\d%])\W?")


def _under_supercena(page: OcrPage, tokens: List[PriceToken], median_h: float) -> List[OcrLine]:
    """Ceny, których OCR strony nie zobaczył pod paskiem "SUPERCENA": czytane z samej metki, gdy zgodzą się dwa powiększenia."""
    out = []
    for tag in (l for l in page.lines if _norm(l.text).strip(" .") == "supercena"):
        if any(t.line.x < tag.x2 and t.line.x2 > tag.x - tag.h and 0 < t.line.cy - tag.cy < 5 * tag.h for t in tokens):
            continue
        # "149,99" zaczyna się dalej na lewo niż pasek, a "6,99" z szerszego wycinka zbiera sąsiednie napisy
        zones = [(max(0, int(tag.x - side * tag.h)), tag.y2 - 2, min(page.width, tag.x2 + 2 * tag.h), min(page.height, int(tag.y2 + 4.2 * tag.h)))
                 for side in (1, 2.2)]
        reads: List[Tuple[float, OcrLine]] = []
        for zone, scale in ((z, s) for z in zones for s in (2, 3, 4)):
            for l in _region_lines(page, zone, scale):
                m = _TILE_PRICE_RE.fullmatch(l.text.strip()) if l.h > 2.1 * median_h else None
                value = _num(f"{m.group(1)}.{m.group(2).replace('%', '9')}") if m else 0      # "109%" to 10,99 z ozdobnym "99"
                if value and _typical_cents(value):
                    reads.append((value, l))
        votes = Counter(v for v, _ in reads)
        value = max(votes, key=lambda v: votes[v], default=0)
        value = next((v for v in votes if votes[v] > 1 and v > 100 and f"{v:.2f}"[1:] == f"{value:.2f}"), value)
        if votes[value] > 1:
            l = next(l for v, l in reads if v == value)
            out.append(OcrLine(l.x, l.y, l.w, max(l.h, int(2.5 * median_h)), f"{value:.2f}", 1.0))
    return out


def _covers(price: OcrLine, line: OcrLine) -> bool:
    """Czy linia to ten sam duży napis, który przeczytaliśmy lepiej."""
    return (line.h > 0.5 * price.h and abs(line.cy - price.cy) < 0.5 * price.h
            and min(line.x2, price.x2) - max(line.x, price.x) > 0.5 * min(line.w, price.w))


def _same_zlotys(text: str, value: float) -> bool:
    """Czy to cena `value` z przekręconymi groszami: "102" i "1029" to 10,99, "39g" to 3,99, "500g" to 5,99."""
    digits, zl = re.sub(r"\D", "", text), str(int(value))
    whole = _bare_price(text)
    if whole and _typical_cents(whole) and round(whole * 100) % 100 != 29:
        return abs(whole - value) < 0.005                    # "199" to 1,99, a nie 1,69 z przekręconymi groszami; "29" bywa ozdobnym "99"
    return (len(zl) < len(digits) <= len(zl) + 2 and digits.startswith(zl) and value >= 1
            and len(re.sub(r"[\d\s]", "", text)) <= 3 and not re.search(r"%|\+|\bml\b|kg", text))


def _missing_prices(page: OcrPage, products: List[Product], tokens: List[PriceToken], median_h: float, below: bool,
                    places: Collection[str]) -> List[Tuple[OcrLine, Block]]:
    """Ceny przy opisach, które zostały bez ceny, jako nowe linie strony, każda ze swoim opisem.

    Gdy opis mówi, ile produkt kosztuje (gramatura i cena za kg), wystarczy duży napis z tymi złotówkami. Bez tego cenę
    muszą tak samo pokazać dwa powiększenia, a przy kafelku "1+1 gratis" nie szukamy jej wcale.
    """
    found: List[Tuple[OcrLine, Block]] = []
    usual_h = statistics.median([t.line.h for t in tokens]) if len(tokens) > 1 else 0
    taken = [t.line for t in tokens if t.used]

    # Samotne "/100 g" bez ceny obok: Vision zgubił całą cenę, a kafelek bywa dalej od nazwy, niż zwykle szukamy
    orphans = [l for l in page.lines if re.fullmatch(r"/ ?(?:100 ?g|kg|szt|opak)\.?", _norm(l.text).strip())
               and not any(_gap(l, t.line) < 1.5 * l.h for t in tokens)] if below else []

    def free(line: OcrLine, p: Product) -> bool:
        b = Block([l for l in p.block.lines if l.y >= p.name_top and _is_name_line(l.text)] or list(p.block.lines))
        above = below and line.cy < b.y2             # nad nazwą tylko równo z nią, inaczej to cena kafelka wyżej
        return not (above and _beside(b, line) is None) and not any(_gap(line, k) < 0.2 * min(line.h, k.h) for k in taken + [f for f, _ in found])

    for p in sorted(products, key=lambda p: not p.facts.unit_prices):       # najpierw te, których cenę da się sprawdzić
        b, known = p.block, bool(p.facts.unit_prices)
        targets = [v for v in dict.fromkeys(map(_round_price, p.facts.targets())) if _typical_cents(v)]
        under = 0.3 if below else 0.22 if "below-in" in places else 0.09
        wide, near = (_zone(page, b, 0.25, under), _zone(page, b, 0.16, under if below else 0.09))
        inside = [l for l in page.lines if l.h >= 2.1 * median_h and wide[0] < l.cx < wide[2] and wide[1] < l.cy < wide[3]]
        seen = [(l, v) for l in inside if known and free(l, p) for v in [_price_like(l.text, p.facts, targets)] if v]
        if not known and (any(_MECHANIC_RE.search(l.text) and not (below and (l.cy < b.y or l.x2 < b.x or l.x > b.x2 + 0.08 * page.width)) for l in inside) or re.search(r"gratis|rabat", _norm(b.text))):
            continue
        if not seen and page.path is not None:
            def read(zone: Tuple[int, int, int, int], scale: int) -> List[Tuple[OcrLine, float]]:
                lines = [l for l in _region_lines(page, zone, scale) if l.h >= (1.4 if known else 2.1) * median_h and free(l, p)]
                return [(l, v) for l in lines for v in [_price_like(l.text, p.facts, targets)]
                        if v and (known or l.h >= 0.6 * usual_h)]

            if known:                    # Vision gubi cenę zależnie od wycinka, więc próbujemy kilku, aż któryś zgodzi się z opisem
                parts = [(max(near[0], b.x - 60), b.y2, near[2], wide[3]), (wide[0], near[1], b.x + 20, near[3]),
                         (b.x2 - 20, near[1], wide[2], near[3]), (near[0], near[1], near[2], b.y + 20),
                         (max(0, b.x - 60), max(0, int(b.y - 0.3 * page.height)), min(page.width, b.x2 + 60), b.y)]     # pod, z lewej, z prawej, nad
                parts += [(max(0, l.x - 4 * l.h), max(0, l.y - 4 * l.h), min(page.width, l.x2 + 3 * l.h), min(page.height, l.y2 + 2 * l.h))
                          for l in orphans if l.cy > b.y2 and l.cy - b.y2 < 0.3 * page.height and l.x2 > b.x and l.x - b.x2 < 0.25 * page.width]
                # Mała przekreślona cena w rogu metki nad nazwą: duża stoi tuż nad nią, z lewej
                parts += [(max(0, int(b.x - side * l.h)), max(0, int(l.y - up * l.h)), l.x2 - l.h, int(l.y - 0.1 * l.h))
                          for l in page.lines for side, up in ((0, 3.5), (1.8, 4.4))
                          if not below and l.h < 2.1 * median_h and _bare_price(l.text) and l.x > b.x and 0 < p.name_top - l.y2 < 2 * l.h and l.x < b.x2]
                seen = next((r for zone, scale in [(near, 2), (wide, 2), (near, 3), (wide, 3), *((z, 2) for z in parts), *((z, 3) for z in parts)]
                             if zone[2] - zone[0] > 60 and zone[3] - zone[1] > 60 for r in [read(zone, scale)] if r), [])
            else:
                again = read(near, 3)
                seen = [(l, v) for l, v in read(near, 2) if any(v == w and _covers(l, k) for k, w in again)
                        and not any(_distance(q.block, l) < _distance(b, l) for q in products)]      # nie cena sąsiada
        if not seen:
            seen = [x for t in tokens for x in [_after_return(p, t)] if x and wide[0] < t.line.cx < wide[2]]
        if seen:
            top = max(l.h for l, _ in seen)              # mniejsza bywa cena bez aplikacji
            l, v = min((x for x in seen if x[0].h >= 0.7 * top), key=lambda x: _distance(b, x[0]))
            found.append((OcrLine(l.x, l.y, l.w, max(l.h, int(2.5 * median_h)), f"{v:.2f}", 1.0), b))
            app = _price_with_app(p, l, v, page, targets) if page.path is not None else None
            if app:                      # "3,99 z aplikacją", a pod nią "bez aplikacji 4,19": liczy się ta pierwsza
                found[-1] = (OcrLine(app.x, app.y, app.w, max(app.h, int(2.5 * median_h)), app.text, 1.0), b)
    return found


def _price_with_app(p: Product, l: OcrLine, value: float, page: OcrPage, targets: Sequence[float]) -> Optional[OcrLine]:
    """Duża cena z aplikacją nad znalezioną małą ceną "bez aplikacji"; zgodna z opisem w dwóch powiększeniach."""
    tag = next((o for o in page.lines if _norm(o.text).strip(" .") == "bez aplikacji" and _overlap_x(o, l) and 0 < l.cy - o.cy < 3 * o.h), None)
    lower = [v for v in targets if v < value - 0.005]
    if not tag or not lower:
        return None
    zone = (max(0, tag.x - 2 * tag.h), max(0, tag.y - 5 * tag.h), min(page.width, tag.x2 + 2 * tag.h), tag.y - tag.h)
    reads = [{v: o for o in _region_lines(page, zone, scale) for v in [_price_like(o.text, p.facts, lower)] if v and v < value and o.h > 1.5 * l.h}
             for scale in (2, 3, 4)]
    votes = Counter(v for r in reads for v in r)
    best = max(votes, key=lambda v: votes[v], default=None)
    if not best or votes[best] < 2:
        return None
    return replace(next(r[best] for r in reads if best in r), text=f"{best:.2f}")


def _after_return(p: Product, t: PriceToken) -> Optional[Tuple[OcrLine, float]]:
    """Żabka: pod małym kółkiem "4,49 przy zakupie 2 szt." stoi duże "3,99" za zwrot butelek, którego Vision często nie widzi.

    Wystarczą dwa zgodne wydruki: cena bez rabatu mniej 50 groszy i cena za litr razy pojemność."""
    if t.value != p.facts.without_return or t.line.cy > p.block.y:
        return None
    price, l = round(t.value - 0.5, 2), t.line
    if not any(abs(price - e) < 0.006 for e in p.facts.expected()):
        return None
    return OcrLine(max(0, int(l.x - 0.8 * l.w)), int(l.y2 + 0.3 * l.h), int(1.7 * l.w), int(1.7 * l.h), f"{price:.2f}", 1.0), price


def _zone(page: OcrPage, b: Block, side: float, under: float) -> Tuple[int, int, int, int]:
    return (max(0, int(b.x - side * page.width)), max(0, int(b.y - 0.09 * page.height)),
            min(page.width, int(b.x2 + side * page.width)), min(page.height, int(b.y2 + under * page.height)))


def _price_like(text: str, facts: PriceFacts, targets: Sequence[float]) -> Optional[float]:
    """Cena z wycinka; gdy opis podaje cenę za kg, tylko zgodna z opisem ("7,99*130" i "79°" to 7,99)."""
    value = _bare_price(text)
    if not facts.unit_prices:
        return value if value and _typical_cents(value) else None
    m = PRICE_COMMA_RE.search(text) if not _PER_UNIT_TAIL_RE.search(text) else None
    if not value and m and m.start() <= 2:
        value = _num(".".join(m.groups()))
    if value and facts.check(value) >= (1 if _typical_cents(value) else 2):
        return value
    return next((v for v in targets if _same_zlotys(text, v)), None)


def _reread_name(p: Product, page: OcrPage, median_h: float, caps_names: bool) -> None:
    """Nazwa z ogonkami i zgubioną pierwszą linią, przeczytana jeszcze raz z powiększonego opisu."""
    b, pad = p.block, int(median_h)
    lines = [l for l in b.lines if l.y2 > p.name_top][:5]
    if not lines or not any(w in p.name for l in lines for w in l.text.split()):
        return
    zone = (max(0, b.x - pad), max(0, int(p.name_top - 1.6 * lines[0].h)), min(page.width, b.x2 + pad),
            min(page.height, max(l.y2 for l in lines) + pad))
    reads = [r for r in (_region_lines(page, zone, 3), _region_lines(page, zone, 2)) if r]
    if not reads:
        return
    for r in reads:
        for l in r:
            l.text = l.text.translate(HOMOGLYPHS)
    fixed = [replace(l, text=better_line(l, reads)) if l in lines else l for l in b.lines]
    top = missing_first_line(lines[0], page.lines, reads) if len(reads) > 1 else None
    if top and (_is_name_line(top.text) or len(top.text) == 3 and caps_names) and _norm(top.text) not in BADGES:
        fixed.append(top)
    if [l.text for l in fixed] == [l.text for l in b.lines]:
        return
    again = block_to_product(Block(fixed), median_h, caps_names, require_size=False)
    if again and (top or SequenceMatcher(None, strip_accents(again.name), strip_accents(p.name)).ratio() > 0.7):
        p.name = again.name


_PACKAGING_NAME_RE = re.compile(r"(?:puszka|butelka)\b[\s\d,.x]*(?:ml|l)?", re.I)


def _name_above(p: Product, page: OcrPage, median_h: float) -> None:
    """Nazwa zgubiona, bo OCR skleił ją z napisem na zdjęciu ("IWIE Zywiec"): zostało "puszka 0,5 l". Czytamy sam opis jeszcze raz."""
    b, first = p.block, min(p.block.lines, key=lambda l: l.y)
    zone = (max(0, int(first.x - median_h)), max(0, int(b.y - 5 * median_h)), min(page.width, int(b.x2 + median_h)), int(b.y2 + median_h))
    found = []
    for scale in (3, 2):
        names: List[OcrLine] = []
        for l in sorted((l for l in _region_lines(page, zone, scale) if l.cy < first.y), key=lambda l: -l.y):
            under = names[-1] if names else first
            if abs(l.x - first.x) < 0.6 * median_h and under.y - l.y2 < median_h and _is_name_line(l.text):
                names.append(l)
        found.append(names[::-1])
    texts = [strip_accents(" ".join(l.text for l in names)) for names in found]
    if texts[0] and texts[0] == texts[1]:
        # Z opisu pod nazwą zostaje sama pojemność, jak u sąsiadów: "Piwo Warka"
        p.name, p.name_top = _clean_name([l.text for l in found[0]]), found[0][0].y


def _region_lines(page: OcrPage, zone: Tuple[int, int, int, int], scale: int) -> List[OcrLine]:
    """Linie z powiększonego wycinka we współrzędnych strony."""
    try:
        lines = ocr_region(page.path, zone, scale)
    except Exception:                    # brak OCR albo pliku strony: zostaje pierwszy odczyt
        return []
    return [OcrLine(zone[0] + l.x // scale, zone[1] + l.y // scale, l.w // scale, l.h // scale, l.text, l.conf) for l in lines]


def _listed_products(page: OcrPage, promo: List[PriceToken]) -> List[Product]:
    """Strona z jedną wielką ceną na kilka produktów ("Każdy za 5,00", Żabka): ich nazwy i ceny regularne podaje
    drobny druk na dole."""
    big = [t for t in promo if t.line.h > 0.07 * page.height and not t.unsure and not t.partial]
    if len(big) != 1:
        return []
    lines = sorted((l for l in page.lines if l.y > 0.8 * page.height and l.w > 0.5 * page.width), key=lambda l: l.y)
    out = []
    for m in _LISTED_RE.finditer(" ".join(l.text for l in lines)):
        unit = "l" if m.group(3) == "1" else m.group(3)
        name = f"{m.group(1).strip(' ,*')} {m.group(2)} {unit}"
        product = Product(Block([big[0].line]), name, parse_size(name), PriceFacts(regular=_num(m.group(4))), [big[0]])
        if product.size and product.facts.regular > big[0].value:
            out.append(product)
    return out if len(out) > 1 else []


def _touches_through_tags(b: Block, t: PriceToken, median_h: float) -> bool:
    """Między ceną a nazwą stoi tylko jej własna odznaka ("/ 1 szt.")."""
    own = [tag for tag in t.tags if tag.y >= t.line.cy and tag.y2 <= b.y + 2 and _PCT_OFF_RE.match(_norm(tag.text)) and _overlap_x(tag, t.line)]
    if own:                              # "-1% OD 9,99 ZŁ - NAJNIŻSZEJ / CENY Z OSTATNICH / 30 DNI PRZED OBNIŻKĄ" pod ceną
        low = own[0]
        for tag in sorted((x for x in t.tags if x.y > low.y and x.y2 <= b.y + 2), key=lambda x: x.y):
            low = tag if tag.y - low.y2 < 0.5 * median_h and _overlap_x(tag, low) else low
        if b.y - low.y2 < 1.5 * median_h and own[0].y - t.line.y2 < 2 * median_h and abs(b.x - low.x) < 3 * median_h:
            return True
    return _distance(b, t.line) < 3.5 * median_h and any(
        _gap(tag, t.line) < median_h and _distance(b, tag) < 1.5 * median_h and _overlap_x(tag, t.line) for tag in t.tags)


def _name_words(b: Block) -> int:
    return sum(len(l.text.split()) for l in b.lines if _is_name_line(l.text))


def _tile_offset(b: Block, t: PriceToken, median_h: float) -> Optional[float]:
    """Jak krzywo stoi przy metce nazwa pisana jednym krojem: pod nią, równo z jej brzegiem, albo tuż obok; None = nie przy metce."""
    names = [x for x in b.lines if _is_name_line(x.text)]
    names = [x for x in names if x.text.isupper()] or names
    if not names or t.line.h < 2.5 * median_h or max(x.h for x in names) > 1.7 * min(x.h for x in names):
        return None
    return _beside(b, t.line)


def _beside(b: Block, l: OcrLine) -> Optional[float]:
    """Przesunięcie opisu względem metki, gdy stoi tuż obok niej albo pod nią, równo z jej brzegiem; inaczej None."""
    gap, edge = min(abs(b.x - l.x2), abs(l.x - b.x2)), min(abs(b.x - l.x), abs(b.x2 - l.x2))
    if gap < 1.2 * l.h and b.y < l.y2 and b.y2 > l.y:
        return 1 + gap + 0.5 * abs((b.y + b.y2) / 2 - l.cy)
    if 0 <= b.y - l.y2 < 1.2 * l.h and edge < 1.2 * l.h:
        return 1 + edge + 0.5 * (b.y - l.y2)
    return None


def _mixed_layout(products: List[Product], prices: List[PriceToken], median_h: float) -> bool:
    """Czy prawie każda nazwa przylega do dokładnie jednej ceny, a ceny stoją raz nad nazwami, raz pod nimi.

    Na stronie "nazwa → zdjęcie → cena" górny rząd nazw nie ma ceny przy sobie, więc tam to nie zachodzi.
    """
    big = [t for t in prices if t.line.h >= 2.5 * median_h]

    def side(p: Product, l: OcrLine) -> Optional[str]:
        b = p.block
        if min(abs(b.x - l.x), abs(b.x2 - l.x2)) > 1.2 * l.h:
            return None
        return "above" if -0.3 * l.h < p.name_top - l.y2 < l.h else "below" if -0.3 * l.h < l.y - b.y2 < 0.8 * l.h else None
    touching = [[(id(t), s) for t in big for s in [side(p, t.line)] if s] for p in products]
    sole = [found[0] for found in touching if len(found) == 1]
    return (len(sole) >= 4 and len(sole) >= 0.8 * len(products) and len({t for t, _ in sole}) == len(sole)
            and len({s for _, s in sole}) == 2)


# Sklepy, które przekreślają poprzednią cenę małym drukiem w rogu metki
STRUCK_IN_CORNER = {"Stokrotka", "Aldi"}
_NOT_REDUCED_RE = re.compile(r"supercena|akcja|cena aldi|zawsze tanio|gratis|cena regularna")


def _check_struck(p: Product, t: PriceToken, page: OcrPage) -> None:
    """Przekreśloną cenę, której nic nie potwierdza albo której brakuje, czytamy z powiększonego rogu metki."""
    f, l, pct = p.facts, t.line, _tag_percent(t)
    known = (f.regular, f.lowest, p.regular_price, t.without_app, f.single and t.struck)
    if t.free or t.second or any(known) or t.struck and pct and percent_matches(t.value, t.struck, pct) or _NOT_REDUCED_RE.search(_norm(t.tag_text)):
        return
    if any(_NOT_REDUCED_RE.fullmatch(_norm(o.text).strip()) and _overlap_x(o, l) and 0 < l.cy - o.cy < 1.5 * l.h for o in page.lines):
        return
    zone = (max(0, int(l.x - 0.2 * l.w)), int(l.y + 0.4 * l.h), min(page.width, int(l.x2 + 0.9 * l.h)), min(page.height, int(l.y2 + 0.9 * l.h)))
    def crossed(v: Optional[float]) -> Optional[float]:
        """Kreska robi z "7,99" "2,99", a przekreślona cena nie może być niższa od promocyjnej."""
        return v + 5 if v and 2 <= v < 3 and v <= t.value < v + 5 else v

    reads = [[t.struck_raw]] if t.struck_raw else []
    for scale in (3, 2, 4):
        reads.append([v for o in _region_lines(page, zone, scale) for v in [crossed(_bare_price(o.text))]
                      if v and 0.15 * l.h < o.h < 0.7 * l.h and t.value < v <= (f.single or 3 * t.value)])
    votes = Counter(v for r in reads for v in set(r) if not pct or percent_matches(t.value, v, pct))
    best = max(votes, key=lambda v: (votes[v], _typical_cents(v)), default=None)
    if best and (votes[best] > 1 and _typical_cents(best) or pct and _typical_cents(best)):
        t.struck = t.struck_raw = best
    elif len(reads) > 3 and any(reads[1:]):
        t.struck = t.struck_raw = None            # każdy odczyt inny: lepiej bez ceny regularnej


_SIZE_LINE_RE = re.compile(r"(?:1 ?opak\.? ?- ?)?\d+(?:[,.]\d+)?(?: ?[x×-] ?\d+(?:[,.]\d+)?)? ?(?:kg|g|ml|l)\b(?! ?[-=/])", re.I)


def _search_size(p: Product, page: OcrPage, median_h: float) -> Optional[Tuple[str, float]]:
    """Gramatura z opisu powiększonego 3 razy: samotne "1 l" pod nazwą OCR strony często pomija."""
    b, pad = p.block, int(median_h)
    zone = (max(0, b.x - pad), max(0, p.name_top - pad // 2), min(page.width, b.x2 + 2 * pad), min(page.height, b.y2 + 2 * pad))
    for l in sorted(_region_lines(page, zone, 3), key=lambda l: l.y):
        m = _SIZE_LINE_RE.match(_LITRE_RE.sub("1 l", l.text.strip()))
        size = parse_size(m.group(0), measured=True) if m and l.h < 1.8 * median_h and l.x < b.x2 else None
        if size and p.facts.check(p.prices[0].value) >= 0 and 0.005 <= size[1] <= 10:
            return size
    return None


def _regular_for(p: Product, t: PriceToken, page: OcrPage) -> Optional[float]:
    """Cena regularna oferty: z opisu, przekreślona przy cenie albo wydrukowana nad nią."""
    price = t.value
    f = p.facts
    # Przekreślona cena to najniższa z 30 dni, więc nie przekracza ceny jednej sztuki z opisu — wyższa jest źle odczytana
    if t.struck_raw and t.struck_raw in (f.lowest, f.regular, f.single):
        t.struck = t.struck_raw          # "29,94" bez literówki: tę samą cenę podaje opis
    struck = t.struck if not (t.struck and f.single and t.struck > f.single + 0.005) else None
    if struck and any(abs(struck * 100 - s * 1000) < 0.5 for u, s in [p.size or ("", 0), *f.sizes] if u in ("kg", "l")):
        struck = None                    # "500" obok ceny margaryny 500 g to gramatura z opakowania, nie 5,00 zł
    beside = [struck, _regular_above(t, page)]
    if f.lowest and f.lowest > price and not (struck and (
            abs(struck - f.lowest) < 0.005 or percent_matches(price, struck, _tag_percent(t)))):
        beside = []                      # opis podaje najniższą cenę, więc inna liczba obok ceny jest cudza
    candidates = [p.regular_price, f.regular_by_percent(price), f.regular, f.single, t.without_app, *beside, f.lowest]
    if f.regular_unit:
        # Bez gramatury: cena w gazetce jest za kg albo za 100 g — ta wersja, przy której obniżka ma sens
        candidates[5:5] = [f.regular_unit, round(f.regular_unit / 10, 2)]
    if f.regular and f.by_weight or p.size == ("kg", 1.0):
        candidates += [round(r / 10, 2) for r in (f.regular, f.lowest) if r]
    # Równa albo niższa od promocyjnej nie jest regularna, a "-75%" i więcej to raczej cena za inną ilość
    return next((r for r in candidates if r and price * 1.01 < r <= price * 4), None) or (
        _regular_from_badge(t) if price == t.value else None)


# Aldi: gwiazdka przy przekreślonej cenie i na dole strony "*Najniższa cena sprzed pierwszej obniżki"
_LOWEST_FOOTNOTE_RE = re.compile(r"\W*\*\W*najni\w+\s*cen")


def _low_30(p: Product, t: PriceToken, regular: Optional[float], page: OcrPage, store: str) -> Optional[float]:
    """Wydrukowana "najniższa cena z 30 dni" w tej samej jednostce co cena oferty; None, gdy jej nie ma albo jest nieczytelna."""
    f, price = p.facts, t.value
    # POLOmarket: "-27% OD 10,99 ZŁ - NAJNIŻSZEJ CENY Z OSTATNICH 30 DNI" na metce
    tag = next((_num(m.group(2)) for l in t.tags for m in [_PCT_OFF_RE.match(_norm(l.text))] if m and "najni" in _norm(l.text)), None)
    if tag and tag > price or not (f.lowest or f.lowest_unit or p.lowest_price):
        low = tag
    else:
        low = f.lowest or p.lowest_price or f.lowest_unit
    notes = page.lines if store == "Aldi" else p.block.lines
    if not low and t.struck and any(_LOWEST_FOOTNOTE_RE.match(_norm(l.text)) for l in notes):
        low = t.struck                   # Lidl, Aldi: "* najniższa cena z 30 dni przed obniżką" i przekreślone 6,99*
    if not low and store == "Stokrotka" and f.single and t.struck and price < t.struck < f.single:
        low = t.struck                   # cenę jednej sztuki podaje opis, więc przekreślona to najniższa z 30 dni
    if low and (f.by_weight or p.size == ("kg", 1.0)):
        # Opis podaje ją za kg, a duża cena jest za 100 g
        low = min((low, round(low / 10, 2)), key=lambda v: abs(math.log(v / price)))
    if not low or not price / 3 <= low <= price * 4:
        return None
    top = max((r for r in (regular, f.regular, f.single) if r), default=None)
    return low if not top or low <= top + 0.005 else None        # wyższa niż regularna jest źle odczytana


def _seen_again(t: PriceToken, page: Optional[OcrPage]) -> bool:
    """Rozstrzygnięcie sporu dwóch odczytów: dwa kolejne powiększenia pokazują tę samą cenę co pierwszy."""
    if page is None or page.path is None or t.unsure:
        return False
    l, pad = t.line, t.line.h // 3
    zone = (max(0, l.x - pad), max(0, l.y - pad), min(page.width, l.x2 + pad), min(page.height, l.y2 + pad))
    code = f"{t.value:.2f}".replace(".", "").zfill(3)
    return all(any(re.sub(r"\D", "", o.text) == code for o in _region_lines(page, zone, scale)) for scale in (2, 4))


def _unconfirmed(p: Product, t: PriceToken, page: Optional[OcrPage] = None) -> bool:
    """Dwa odczyty tej ceny się różnią, a opis nie rozstrzyga, który jest dobry ("799" i 1,99 przy czosnku 1 szt.)."""
    if _evidence(p, t, t.value) > 0:
        return False
    def same_width(v: float) -> bool:    # 5,99 obok 59,99 to tylko zgubiona cyfra, a nie inna cena
        return len(f"{v:.2f}") == len(f"{t.value:.2f}") and int(v) != int(t.value)
    return t.unsure or any(_typical_cents(a) and same_width(a) for a in t.alts) and not _seen_again(t, page)


def _base_offer(p: Product, page: OcrPage, page_number: int, caps_names: bool = False) -> Dict:
    main = p.prices[0]
    per_100g_tag = any(re.fullmatch(r"/\s?100\s?g\.?", fold(l.text).strip()) for l in main.tags)
    size = p.size
    if not size or size[0] == "szt":
        size = size_from_unit_price(p.facts, main.value, main.struck) or size
    size = p.facts.other_size(main.value) or size
    # "Awokado / 1 kg" przy metce "/ 1 szt." i cenie regularnej "5,99 zł/szt.": kilogram to pomyłka w gazetce
    by_piece = size == ("kg", 1.0) and classify(p.name) == "owoce_warzywa" and re.search(r"\d ?z[lł1t] ?/ ?szt", _norm(p.block.text)) and not re.search(r"/ ?kg", _norm(p.block.text)) and any(
        re.fullmatch(r"/ ?1 ?szt\.?", _norm(l.text).strip()) for l in main.tags)
    if by_piece:
        size = ("szt", 1.0)
    base = {
        "name": re.sub(r" 1 ?kg$", "", p.name) if by_piece else p.name,
        "unit_info": f"{size[1]:g} {size[0]}" if size else "",
        "page_number": page_number,
        # "/100 g" z metki należy do ceny, a DealParser szuka go na początku opisu
        "raw_text": ("/100 g " if per_100g_tag else "") + (re.sub(r"\b1 ?kg\b", "1 szt.", p.block.text) if by_piece else p.block.text)[:400],
        "box": _offer_box(p, page),
    }
    # Stokrotka pisze tak każdą nazwę: "ERYTRYTOL, KSYLITOL NATURO / 500 g; 23,98 zł/kg" to nie napis z opakowania
    if p.beside_tile or caps_names and (size or p.facts.unit_prices):
        base["real_name"] = True
    per_kg = p.facts.per_kg_for(main.value) if p.facts.by_weight and not p.size else None
    if per_kg:
        base["unit_price"] = round(per_kg, 2)      # cena za kg z opisu, w gazetce cena za 100 g
        base["per_100g"] = True
    return base


_TIER_RE = re.compile(r"przy zakupie (\d{1,2}) (?:szt|opak)\w*\.?: ?(\d{1,3}[,.]\d{2}) ?z[l1t]? ?/ ?(szt|kg|l)\b")


def _tier(p: Product, t: PriceToken) -> Optional[int]:
    """"przy zakupie 3 opak.: 1,00 zł/szt., przy zakupie 2 opak.: 1,10 zł/szt.": od ilu obowiązuje duża cena (10,99 za 10 szt.)."""
    text = _norm(p.block.text)
    tiers = [(int(n), _num(v), unit) for n, v, unit in _TIER_RE.findall(text) if 2 <= int(n) <= 12]
    if len(tiers) < 2:
        return None
    count = re.search(r"(?<![\d,.])(\d{1,3}) szt\b(?!\.? ?:)", text)
    size = {"szt": float(count.group(1)) if count else None, **({p.size[0]: p.size[1]} if p.size and p.size[0] != "szt" else {})}
    fits = [n for n, v, unit in tiers if size.get(unit) and abs(v * size[unit] / t.value - 1) < 0.02]
    return fits[0] if len(fits) == 1 else None


def _offers_for(p: Product, base: Dict, page: OcrPage, store: str) -> List[Dict]:
    main = p.prices[0]
    app_cond = STORE_APP.get(store, "z aplikacją lub kartą")

    def conditions(t: PriceToken) -> List[str]:
        own = [l for l in p.block.lines if l.y >= p.name_top - 2 or _norm(l.text).startswith(("limit", "i zwroc"))] or p.block.lines
        conds = detect_offer_conditions(" ".join(l.text for l in own) + " | " + t.tag_text, store)
        tier = _tier(p, t)
        if tier:
            conds = [f"przy zakupie {tier} szt." if c.startswith("przy zakupie") else c for c in conds]
        if p.extra_conditions:
            conds = p.extra_conditions + [c for c in conds if not c.startswith(("przy zakupie", "drugi produkt"))]
        return conds

    def offer(t: PriceToken, conds: List[str]) -> Dict:
        price = t.value
        regular = _regular_for(p, t, page)
        pack = _PACK_RE.search(fold(t.tag_text.replace(" | ", " ") + " " + p.block.text))
        if pack and abs(float(pack.group(1).replace(",", ".")) / int(pack.group(2)) - price) < 0.02:
            price = float(pack.group(1).replace(",", "."))
            regular = None
        if t.free:
            conds = [c for c in conds if not c.startswith("przy zakupie") and "gratis" not in c] + ["%d+%d gratis" % t.free]
        free = next((re.match(r"(\d)\+(\d) gratis", c) for c in conds if "gratis" in c), None)
        if free and (t.free or any(fold(l.text).strip(" *.") == "cena regularna" for l in t.tags)
                     or "cena bez promocj" in _norm(t.tag_text)):
            # "1+1 GRATIS, 45,99 /szt., cena regularna" (Aldi), "2+1 GRATIS, 3,15, cena bez promocji" (Dino):
            # przy tej liczbie sztuk każda wychodzi taniej
            paid, extra = int(free.group(1)), int(free.group(2))
            regular, price = price, round(price * paid / (paid + extra) + 1e-6, 2)
        # "/ 1 kg" przy cenie: towar na wagę, nie kilogramowa paczka (POLOmarket, Stokrotka, Biedronka)
        loose = p.size in (None, ("kg", 1.0)) and any(re.fullmatch(r"/\s?(?:1\s?)?kg\.?", fold(l.text).strip()) for l in t.tags)
        by_kg = {"unit_price": price, "per_100g": True} if loose else {}
        return {**base, **by_kg, "low_30": _low_30(p, t, regular, page, store), "unconfirmed": _unconfirmed(p, t, page), "promo_price": price, "regular_price": regular, "conditions": ", ".join(conds) or None}

    if len(p.prices) > 1:
        plain = [c for c in conditions(main) if c != app_cond]
        app = [c for c in conditions(p.prices[1]) if c != app_cond]
        return [offer(main, plain), offer(p.prices[1], [app_cond] + app)]
    return [offer(main, conditions(main))]
