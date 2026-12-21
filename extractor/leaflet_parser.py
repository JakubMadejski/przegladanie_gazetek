"""Wyciąganie ofert (nazwa, cena, cena regularna, warunki) z OCR strony gazetki.

Bez modeli AI — same reguły oparte na układzie strony:
1. Duże liczby to ceny ("1499" -> 14,99; "2,99").
2. Linie zwykłego tekstu grupujemy w bloki (wyrównane do lewej, blisko siebie).
3. Blok z nazwą produktu dostaje cenę, która zgadza się z gramaturą x ceną jednostkową
   (wymaganą prawem przy każdej ofercie), a gdy jej brak — najbliższą.
4. Druga, niższa cena przy napisie o aplikacji/karcie to osobna oferta z warunkiem.
"""
import math
import re
import statistics
from dataclasses import dataclass, field
from datetime import date
from typing import Dict, List, Optional, Tuple

from .normalizer import strip_accents
from .taxonomy import classify
from .ocr import OcrLine, OcrPage, ocr_region

PRICE_COMMA_RE = re.compile(r"(\d{1,3})\s?[,.]\s?(\d{2})(?!\d)")
# "1499", "929*", także "18°9" (OCR wstawia znak między złotówki a ozdobne grosze)
PRICE_INT_RE = re.compile(r"^\D{0,2}(\d{1,3}[°º'’`]?\d{1,3})\D{0,3}$")
UNIT_PRICE_RE = re.compile(r"(\d{1,4}[,.]\d{2})\s*z[łlt1]?\s*/\s*(kg|l|szt|opak|kpl)\b", re.I)
PER_QTY_RE = re.compile(r"(\d+(?:[,.]\d+)?)\s*(kg|g|ml|l)\s*=\s*(\d{1,4}[,.]\d{2})", re.I)
SIZE_RE = re.compile(
    r"(?:(\d+)\s*[x×]\s*)?(\d+(?:[,.]\d+)?)\s*(kg|g|ml|l|szt\.?|sztuk|kpl|opak\.?)(?![a-ząćęłńóśźż])",
    re.I,
)

# POLOmarket: "Karp dzwonko 1 kg - 49,90" — cena za kg, nie gramatura
DASH_UNIT_RE = re.compile(r"\b1\s*(?:kg|l)\s*[-–]\s*(\d{1,4}[,.]\d{2})(?:\s*z[łl])?", re.I)
UNIT_PAREN_RE = re.compile(r"\(\s*1\s*(?:kg|l|szt\.?|opak\.?)\s*=\s*[\d\s,.]+\)?", re.I)
# Aldi: "3,59 /szt. Cena regularna … -22% NA CO DRUGI PRODUKT 2,79 Cena za co drugą szt." (ceny średnim drukiem)
SECOND_ITEM_RE = re.compile(r"na\s+co\s+drug", re.I)
BARE_PRICE_RE = re.compile(r"^\D{0,1}(\d{1,3})\s?[,.]?\s?(\d{2})\D{0,6}$")

# Fragmenty, które nie są częścią nazwy produktu
STOP_WORDS = (
    "cena", "przed obni", "poza promoc", "najnizsza", "limit", "szczegol", "aktywuj", "zeskanuj",
    "przy zakupie", "zakupie", "w zestawie", "tylko w", "kazda z", "kazde", "gratis", "taniej", "oferta", "promocj", "produkt",
    "dostepn", "obowiazuje", "sprzedaz", "sprzedaw", "kolejn", "kupon", "z karta", "z aplikacja",
    "wiecej na", "sprawdz", "www.", "rabat", "wszystkie", "mieszaj", "dowolnie", "najtanszy", "aplikac", "lidl plus",
)

# OCR czasem zwraca cyrylicę zamiast identycznie wyglądających liter łacińskich ("АРКА")
HOMOGLYPHS = str.maketrans("АВЕКМНОРСТХУаеорсху", "ABEKMHOPCTXYaeopcxy")
NAME_BADGES_RE = re.compile(r"\b(?:Z ?KART[AĄ]|LUB|MOJA|APKA|NOWOŚĆ|NOWOSC|SUPERCENA)\b")
BADGES = {
    "lub", "moja", "apka", "арка", "z karta", "produkt", "polski", "supercena", "nowosc",
    "hit", "plus", "lidl", "biedronka", "zabka", "dino", "taniej", "drugi", "gratis", "mb",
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
    unit_price: Optional[Tuple[str, float]]    # ('kg', 23.06)
    regular_price: Optional[float]
    prices: List[PriceToken] = field(default_factory=list)
    extra_conditions: List[str] = field(default_factory=list)
    name_top: int = 0
    regular_unit: Optional[float] = None      # cena regularna za kg/l, gdy nie znamy wielkości opakowania
    per_100g: bool = False                    # cena za 100 g towaru na wagę (potwierdzona ceną za kg z opisu)


def _norm(text: str) -> str:
    return strip_accents(text).lower()


def _num(s: str) -> float:
    return float(s.replace(",", "."))


def parse_size(text: str) -> Optional[Tuple[str, float]]:
    """'Kraina Wędlin, 520 g' -> ('kg', 0.52); '4 x 500 ml' -> ('l', 2.0); '30 szt.' -> ('szt', 30)."""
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
            return ("szt", qty)
        return (unit, qty)
    return None


def parse_unit_price(lines: List[OcrLine]) -> Optional[Tuple[str, float]]:
    """Cena za kg/l/szt. z linii, które nie opisują ceny sprzed obniżki."""
    for l in lines:
        if _is_regular_label(l.text):
            continue
        m = UNIT_PRICE_RE.search(l.text)
        if m:
            unit = m.group(2).lower()
            return ("szt" if unit in ("szt", "opak", "kpl") else unit, _num(m.group(1)))
        m = PER_QTY_RE.search(l.text)  # Lidl: '100 g = 1,00' / '1 kg = 7,39'
        if m:
            qty, unit, price = _num(m.group(1)), m.group(2).lower(), _num(m.group(3))
            if qty <= 0:
                continue
            if unit == "g":
                return ("kg", price * 1000 / qty)
            if unit == "ml":
                return ("l", price * 1000 / qty)
            return (unit, price / qty)
    return None


def find_price_tokens(page: OcrPage, median_h: float) -> List[PriceToken]:
    tokens = []
    big = [l for l in page.lines if l.h >= 2.1 * median_h]
    for l in big:
        t = l.text.strip()
        if "%" in t or "+" in t or re.search(r"\d{1,2}\.\d{1,2}\b", t) and "," not in t and len(t) > 6:
            continue
        m = PRICE_COMMA_RE.search(t)
        if m and m.start() <= 2:
            tokens.append(PriceToken(l, int(m.group(1)) + int(m.group(2)) / 100))
            continue
        m = PRICE_INT_RE.match(t)
        if m:
            digits = re.sub(r"\D", "", m.group(1))
            if not 3 <= len(digits) <= 5:
                continue
            if len(digits) == 4 and digits.startswith("20"):  # rok, nie cena
                continue
            tokens.append(PriceToken(l, int(digits[:-2]) + int(digits[-2:]) / 100))
            continue
        # '9' duże + '99' małe obok: zł i grosze osobno
        if re.fullmatch(r"\d{1,2}", t):
            for o in page.lines:
                if o is not l and re.fullmatch(r"\d{2}", o.text.strip()) and 0 <= o.x - l.x2 < l.h * 0.8 and abs(o.y - l.y) < l.h * 0.5:
                    tokens.append(PriceToken(l, int(t) + int(o.text.strip()) / 100))
                    break
    if page.path is not None:
        for t in tokens:
            if t.line.conf < 0.6:
                _refine_cents(page.path, t)
    for t in tokens:
        # Ozdobne "⁹⁹" w indeksie górnym OCR czyta jako "22"; ceny na ,22 w sklepach praktycznie nie istnieją
        if round(t.value * 100) % 100 == 22:
            t.value = int(t.value) + 0.99
    for t in tokens:
        t.value = round(t.value, 2)
    return [t for t in tokens if 0.3 <= t.value <= 999]


def _refine_cents(path, token: PriceToken) -> None:
    """Niepewny odczyt ceny bez przecinka ("929", "18°9", "1229"): ozdobne grosze w indeksie górnym.

    Czytamy jeszcze raz osobno złotówki (lewa część, pełna wysokość) i grosze (prawa górna część),
    na powiększonych wycinkach. Wynik przyjmujemy tylko, jeśli grosze mają typową końcówkę.
    """
    digits = re.sub(r"\D", "", token.line.text)
    if not 3 <= len(digits) <= 5 or re.search(r"\d\s?[,.]\s?\d", token.line.text):
        return  # "13.99" z separatorem to pewny odczyt — poprawiamy tylko ceny bez przecinka
    l = token.line
    try:
        left = ocr_region(path, (max(0, l.x - 10), max(0, l.y - 10), l.x + int(l.w * 0.55), l.y2 + 10))
        right = ocr_region(path, (l.x + int(l.w * 0.5) - 10, max(0, l.y - 10), l.x2 + 10, l.y + int(l.h * 0.62)))
    except Exception:
        return
    right_digits = "".join(re.sub(r"\D", "", x.text) for x in right)
    if len(right_digits) < 2 or right_digits[-1] not in "059":
        return
    cents = int(right_digits[-2:])
    zl = digits[:-2]
    left_digits = "".join(re.sub(r"\D", "", x.text) for x in left)
    # Złotówki z wycinka, jeśli pasują do początku pierwszego odczytu i dają dłuższą liczbę ("189" → 18,99)
    if left_digits and digits.startswith(left_digits) and len(left_digits) > len(zl) and len(left_digits) <= 3:
        zl = left_digits
    token.value = int(zl) + cents / 100


def build_blocks(lines: List[OcrLine], median_h: float, page_width: Optional[int] = None) -> List[Block]:
    """Łączy sąsiednie linie zwykłego tekstu w bloki (union-find)."""
    small = [l for l in lines if l.h < 2.1 * median_h and l.text.strip()
             # paski na pół strony (stopki, hasła) skleiłyby sąsiednie kolumny produktów
             and not (page_width and l.w > 0.5 * page_width)]
    parent = list(range(len(small)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, a in enumerate(small):
        for j in range(i + 1, len(small)):
            b = small[j]
            hmax = max(a.h, b.h)
            v_gap = max(a.y, b.y) - min(a.y2, b.y2)
            h_gap = max(a.x, b.x) - min(a.x2, b.x2)
            stacked = v_gap < 1.5 * hmax and (abs(a.x - b.x) < 2.5 * median_h or (h_gap < 0 and v_gap < 0.8 * hmax))
            same_row = v_gap < -0.4 * min(a.h, b.h) and h_gap < 1.2 * median_h  # dalej to już sąsiednia kolumna
            if stacked or same_row:
                parent[find(i)] = find(j)

    groups: Dict[int, List[OcrLine]] = {}
    for i, l in enumerate(small):
        groups.setdefault(find(i), []).append(l)
    return [Block(g) for g in groups.values()]


def _is_name_line(text: str) -> bool:
    n = _norm(text).strip(" •›»*-.,:")
    if len(n) < 3 or n in BADGES:
        return False
    if any(s in n for s in STOP_WORDS):
        return False
    if UNIT_PRICE_RE.search(text) or PER_QTY_RE.search(text):
        return False
    letters = sum(c.isalpha() for c in n)
    has_word = any(sum(c.isalpha() for c in w) >= 4 for w in n.split())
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
    name = re.sub(r"\s+", " ", name).strip(" ,.;:")
    return name


# Sklepy, w których po marce i nazwie stoi opis małą literą ("deser mleczny o smaku…") — w Lidlu
# taka linia to dalszy ciąg nazwy ("Babka z belgijską czekoladą"), więc tam nie tniemy
DESCRIPTION_AFTER_NAME = {"Aldi"}


def block_to_product(block: Block, median_h: float, cut_description: bool = False,
                     require_size: bool = True) -> Optional[Product]:
    first = next((l for l in block.lines if _is_name_line(l.text)), None)
    if first is None:
        return None
    # Nazwa czytana jedną kolumną tekstu (odznaki z sąsiedniej kolumny nie przerywają jej)
    column = [l for l in block.lines if abs(l.x - first.x) < 2.5 * median_h and l.y >= first.y]
    name_parts = []
    started = False
    for l in column:
        if _is_name_line(l.text):
            name_parts.append(l.text)
            started = True
        elif started:
            # Pierwsza linia nie-nazwy kończy nazwę, ale gramatura bywa w osobnej linii
            size_only = parse_size(l.text) and len(_norm(l.text)) < 14
            if size_only and not UNIT_PRICE_RE.search(l.text):
                name_parts.append(l.text)
            break
    if not name_parts:
        return None
    # "DANONE / Fantasia Pudding / deser mleczny o smaku…": po marce wielkimi literami i nazwie
    # opis od małej litery to już nie nazwa
    if cut_description and len(name_parts) > 2 and _is_brand_line(name_parts[0]):
        for k in range(2, len(name_parts)):
            if name_parts[k].strip()[:1].islower() and not parse_size(name_parts[k]):
                name_parts = name_parts[:k]
                break
    name = _clean_name(name_parts)
    if len(name) < 6 or len(name) > 120:
        return None

    size = parse_size(name) or parse_size(DASH_UNIT_RE.sub(" ", block.text))
    unit_price = parse_unit_price(block.lines)
    if not size and not unit_price:
        # "Karp dzwonko … 1 kg - 49,90 zł" (POLOmarket): cena za kg towaru bez gramatury. Przy towarze
        # pakowanym ("100 g - 4,80 zł") drobny druk bywa źle odczytany (7 → 1), więc tylko tutaj
        m = DASH_UNIT_RE.search(block.text)
        if m:
            unit_price = ("kg", _num(m.group(1)))
    if not size and not unit_price and require_size:
        # Bez gramatury i ceny jednostkowej to raczej hasło reklamowe niż produkt
        return None
    regular = parse_regular_price(block.lines, size)
    regular_unit = None
    # Cena regularna za kg tylko dla towaru bez gramatury albo w opakowaniu 1 kg / 1 l ("Karkówka 1 kg") —
    # przy innych gramaturach "/kg" bywa ceną jednostkową, a nie regularną
    if not regular and (not size or (size[0] in ("kg", "l") and abs(size[1] - 1) < 1e-6)):
        regular_unit = parse_regular_unit_price(block.lines)
        if regular_unit and size:
            regular, regular_unit = regular_unit, None
    return Product(block, name, size, unit_price, regular, name_top=first.y, regular_unit=regular_unit)


REGULAR_LABEL_RE = re.compile(r"s?przed (pier|obni)|poza promoc|najnizsz|regu[li1!|]?arn")
# "21,99 zł/kg", "5,49 zł/100 g" — cena za kg/l albo za 100 g/ml
UNIT_TAIL_RE = re.compile(r"^\s*(?:z[łlt1]\s*)?/\s*(100\s*(?:g|ml)|kg|l)\b", re.I)


def _is_regular_label(text: str) -> bool:
    return bool(REGULAR_LABEL_RE.search(_norm(text)))


def parse_regular_unit_price(lines: List[OcrLine]) -> Optional[float]:
    """Cena regularna za kg/l: "cena regularna: 21,99 zł/kg" albo "5,49 zł/100 g" (= 54,90 zł/kg)."""
    ordered = sorted(lines, key=lambda l: (l.y, l.x))
    for i, l in enumerate(ordered):
        if not _is_regular_label(l.text):
            continue
        for cand in ordered[i:i + 2]:
            for m in PRICE_COMMA_RE.finditer(cand.text):
                tail = UNIT_TAIL_RE.match(cand.text[m.end():])
                if tail:
                    value = int(m.group(1)) + int(m.group(2)) / 100
                    return round(value * 10, 2) if tail.group(1).startswith("100") else value
    return None


def parse_regular_price(lines: List[OcrLine], size: Optional[Tuple[str, float]] = None) -> Optional[float]:
    """Cena sprzed obniżki / poza promocją / najniższa z 30 dni."""
    ordered = sorted(lines, key=lambda l: (l.y, l.x))
    for i, l in enumerate(ordered):
        if _is_regular_label(l.text):
            # Lidl: 'cena przed obniżką: 1 kg = 6,99' -> przeliczamy na wielkość opakowania
            for cand in ordered[i:i + 2]:
                m = PER_QTY_RE.search(cand.text)
                if m and size and not PRICE_COMMA_RE.search(cand.text[:m.start()]):
                    qty, unit, price = _num(m.group(1)), m.group(2).lower(), _num(m.group(3))
                    if qty <= 0:
                        continue
                    per = price * 1000 / qty if unit in ("g", "ml") else price / qty
                    unit = {"g": "kg", "ml": "l"}.get(unit, unit)
                    if unit == size[0]:
                        return round(per * size[1], 2)
            for cand in ordered[i:i + 4]:
                for m in PRICE_COMMA_RE.finditer(cand.text):
                    tail = cand.text[m.end():m.end() + 4].lower()
                    if "/kg" in tail or "/l" in tail or "=" in cand.text[max(0, m.start() - 3):m.start()]:
                        continue
                    return int(m.group(1)) + int(m.group(2)) / 100
    return None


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


# Sklepy z ceną pod zdjęciem, daleko pod nazwą — najbliższa cena to często cena z kafelka powyżej
PRICE_BELOW_NAME = {"Stokrotka"}


# Towar, który bywa sprzedawany na wagę z lady: mięso, wędliny, ryby, owoce i warzywa, ciasta
_BY_WEIGHT_KINDS = {"mieso", "wedliny", "ryby", "ryby_przetw", "owoce_warzywa"}
_CAKE_RE = re.compile(r"ciast|sernik|szarlotk|makowiec|piernik|keks|babk", re.I)


def _sold_by_weight_kind(name: str) -> bool:
    return classify(name) in _BY_WEIGHT_KINDS or bool(_CAKE_RE.search(_norm(name)))


def expected_price(p: Product) -> Optional[float]:
    # Sztuki są niepewne ("1 opak. - 2 szt.; 9,50 zł/szt." to 19 zł), liczymy tylko wagę i objętość
    if p.size and p.unit_price and p.size[0] == p.unit_price[0] and p.size[0] in ("kg", "l"):
        return p.size[1] * p.unit_price[1]
    return None


def _typical_cents(value: float) -> bool:
    """Ceny w sklepach kończą się na 9, 0 lub 5 (",99", ",49", ",50", ",95")."""
    return round(value * 100) % 10 in (0, 5, 9)


def _round_price(value: float) -> float:
    """6.992 → 6.99; 11.983 → 11.99 (ceny w sklepach prawie zawsze kończą się na 9)."""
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
    if any(h in n for h in APP_HINTS):
        out.append(STORE_APP.get(store, "z aplikacją lub kartą"))
    m = re.search(r"(\d)\s*\+\s*(\d)\s*gratis", n)
    if m:
        out.append(f"{m.group(1)}+{m.group(2)} gratis")
    m = re.search(r"(\d{1,2})\s*%\s*taniej", n)
    if m and ("drugi" in n or "druga" in n or "drugie" in n):
        out.append(f"drugi produkt {m.group(1)}% taniej")
    # Pierwsze "przy zakupie N" z N >= 2 ("Przy zakupie 1 szt.: 6,99 zł" to cena bez promocji — Stokrotka)
    m = next((m for m in re.finditer(r"(?:przy zakupie|kazda z|kazde z|cena za 1 \w+\.? przy zakupie)\s*(\d{1,2})", n)
              if 2 <= int(m.group(1)) <= 12), None)
    if m and not any("gratis" in c for c in out):
        out.append(f"przy zakupie {m.group(1)} szt.")
    m = re.search(r"limit[^\d]{0,12}(\d{1,3})\s*(szt|kg|opak)", n)
    if m:
        out.append(f"limit {m.group(1)} {m.group(2)}.")
    return out


def _bare_price(text: str) -> Optional[float]:
    """"3,59", "2.79", "799 /szt." → cena; dłuższy tekst to nie sama cena."""
    m = BARE_PRICE_RE.match(text.strip())
    if not m:
        return None
    return round(int(m.group(1)) + int(m.group(2)) / 100, 2)


def _assign_second_item_prices(page: OcrPage, blocks: List[Block], products: List[Product], max_dist: float) -> None:
    """Ramka "X /szt. Cena regularna … NA CO DRUGI PRODUKT Y" (Aldi) obok nazwy produktu.

    Kupując dwie sztuki płacisz X + Y, więc ofertą jest średnia cena sztuki przy zakupie 2 szt.
    """
    candidates = []
    for b in blocks:
        if not SECOND_ITEM_RE.search(_norm(b.text)):
            continue
        prices = [v for v in (_bare_price(l.text) for l in b.lines) if v]
        if len(prices) < 2 or not prices[-1] < prices[0]:
            continue
        regular, second = prices[0], prices[-1]
        candidates.append((b, regular, second))
    # Globalnie od najbliższych par; nazwa stoi na lewo od ramki z ceną (kafelek: nazwa | cena)
    pairs = sorted(
        ((_distance(p.block, b.lines[-1]) * (1 if p.block.x2 <= b.x + 20 else 3), i, j)
         for j, (b, _, _) in enumerate(candidates) for i, p in enumerate(products) if p.block is not b),
        key=lambda x: x[0])
    taken = set()
    for dist, i, j in pairs:
        p = products[i]
        b, regular, second = candidates[j]
        if dist > max_dist * 0.6:
            break
        if p.prices or j in taken:
            continue
        taken.add(j)
        fake = OcrLine(text=f"{(regular + second) / 2:.2f}", x=b.x, y=b.y, w=b.x2 - b.x, h=b.y2 - b.y, conf=1.0)
        p.prices.append(PriceToken(fake, round((regular + second) / 2, 2), used=True))
        p.regular_price = p.regular_price or regular
        second_pl = f"{second:.2f}".replace(".", ",")
        p.extra_conditions.append(f"przy zakupie 2 szt. (druga sztuka {second_pl} zł)")


def extract_offers(page: OcrPage, store: str, page_number: int = 1) -> List[Dict]:
    """Zwraca surowe oferty w formacie DealParser (name, promo_price, regular_price, conditions...)."""
    for l in page.lines:
        l.text = l.text.translate(HOMOGLYPHS)
    text_heights = [l.h for l in page.lines if len(l.text) > 3]
    if not text_heights:
        return []
    median_h = statistics.median(text_heights)
    tokens = find_price_tokens(page, median_h)
    blocks = build_blocks(page.lines, median_h, page.width)
    cut = store in DESCRIPTION_AFTER_NAME
    products = [p for p in (block_to_product(b, median_h, cut) for b in blocks) if p]
    max_dist = page.width * 0.32
    # Kafelki "nazwa → zdjęcie → cena" (Stokrotka): najpierw cena pod nazwą, dopiero potem najbliższa.
    # Okładka ma swobodny układ (ceny nad nazwami), więc tam od razu najbliższa
    below = store in PRICE_BELOW_NAME and page_number > 1

    def rank(p: Product, t: PriceToken) -> int:
        """0 = cena pod nazwą (preferowana w kafelkach "nazwa → cena"), 1 = gdziekolwiek indziej."""
        return 0 if below and _below_distance(p.block, t.line) < page.height * 0.36 else 1
    _assign_second_item_prices(page, blocks, products, max_dist)

    # 1) Ceny potwierdzone rachunkiem gramatura x cena jednostkowa
    for p in products:
        exp = expected_price(p)
        if not exp or p.prices:
            continue
        cands = [t for t in tokens if not t.used and _distance(p.block, t.line) < max_dist
                 and abs(t.value - exp) / exp < 0.04]
        if cands:
            best = min(cands, key=lambda t: (rank(p, t), _distance(p.block, t.line)))
            # Niepewny odczyt groszy ("25,66" zamiast "25,99"): rachunek z ceny jednostkowej jest pewniejszy
            if (best.line.conf < 0.6 and int(best.value) == int(exp) and abs(best.value - exp) > 0.02
                    and not _typical_cents(best.value)):
                best.value = _round_price(exp)
            best.used = True
            p.prices.append(best)

    # 1b) OCR źle przeczytał grosze w indeksie górnym ("6⁹⁹" → "622"), ale złotówki się zgadzają:
    #     poprawiamy grosze rachunkiem gramatura x cena jednostkowa (drobny druk OCR czyta pewnie)
    for p in products:
        exp = expected_price(p)
        if p.prices or not exp:
            continue
        cands = [t for t in tokens if not t.used and _distance(p.block, t.line) < max_dist * 0.6
                 and int(t.value) == int(exp) and t.value >= 1 and not _typical_cents(t.value)]
        if cands:
            best = min(cands, key=lambda t: (rank(p, t), _distance(p.block, t.line)))
            best.value = _round_price(exp)
            best.used = True
            p.prices.append(best)

    # 1c) Towar na wagę bez gramatury, z ceną za kg w opisie ("Sona, Mirko; 19,80 zł/kg", "1 kg - 49,90"):
    #     cena w gazetce to cena za 100 g (kg/10) albo za kg — wybieramy tę, która się zgadza z rachunkiem
    for p in products:
        if p.prices or p.size or not p.unit_price or p.unit_price[0] != "kg" or not _sold_by_weight_kind(p.name):
            continue
        per_kg = p.unit_price[1]
        cands = [t for t in tokens if not t.used and _distance(p.block, t.line) < max_dist * 0.6
                 and (abs(t.value * 10 - per_kg) < 0.11 or abs(t.value - per_kg) < 0.011)]
        if cands:
            best = min(cands, key=lambda t: (rank(p, t), _distance(p.block, t.line)))
            best.used = True
            p.prices.append(best)
            p.per_100g = abs(best.value * 10 - per_kg) < 0.11

    # 2) Pozostałe bloki: najbliższa wolna duża cena (globalnie od najkrótszych odległości)
    phases = ([(_below_distance, page.height * 0.36)] if below else []) + [(_distance, max_dist * 0.6)]
    for distance, limit in phases:
        pairs = sorted(
            ((distance(p.block, t.line), i, j) for i, p in enumerate(products) if not p.prices
             for j, t in enumerate(tokens) if not t.used),
            key=lambda x: x[0],
        )
        for dist, i, j in pairs:
            if dist > limit:
                break
            p, t = products[i], tokens[j]
            if p.prices or t.used:
                continue
            exp = expected_price(p)
            if exp and abs(t.value - exp) / exp > 0.35:
                continue  # zupełnie nie pasuje do ceny jednostkowej
            if distance is _below_distance:
                # Cena tuż nad nazwą innego produktu bez ceny to jego cena (układ "cena → nazwa" na tej samej stronie)
                rival = min((_distance(q.block, t.line) for q in products if q is not p and not q.prices),
                            default=float("inf"))
                if rival < 0.5 * dist:
                    continue
            t.used = True
            p.prices.append(t)

    # 3) Druga, niższa cena "z aplikacją/kartą" obok tego samego produktu
    #    (nie w sklepach z jedną ceną w kafelku — tam niższa cena obok należy do sąsiedniego produktu)
    app_lines = [l for l in page.lines if any(h in _norm(l.text) for h in APP_HINTS)]
    for p in ([] if store in PRICE_BELOW_NAME else products):
        if not p.prices:
            continue
        main = p.prices[0]
        for t in tokens:
            # Cena z aplikacją stoi blisko produktu albo tuż pod/obok jego zwykłej ceny
            near_main = math.hypot(t.line.cx - main.line.cx, t.line.cy - main.line.cy) < max_dist
            if t.used or t.value >= main.value * 0.97 or (
                    _distance(p.block, t.line) > max_dist * 0.8 and not near_main):
                continue
            if any(abs(a.cy - t.line.cy) < page.height * 0.12 and abs(a.cx - t.line.cx) < page.width * 0.45 for a in app_lines):
                t.used = True
                p.prices.append(t)
                break

    # 2b) Produkty bez gramatury ("Jemioła polska", "Poinsecja 7-pędowa") — tylko z ceną tuż przy nazwie,
    #     inaczej to raczej hasło reklamowe
    used_blocks = {id(p.block) for p in products}
    for b in blocks:
        if id(b) in used_blocks:
            continue
        p = block_to_product(b, median_h, cut, require_size=False)
        # Tylko rozpoznany rodzaj jedzenia/chemii z nazwą od wielkiej litery ("1 opakowanie", "pierwszej obniżki",
        # zniekształcone logotypy i hasła odpadają)
        if (not p or len(p.name.split()) < 2 or p.name.isupper() or not p.name[0].isupper()
                or classify(p.name) is None):
            continue
        near = [t for t in tokens if not t.used and _distance(b, t.line) < 1.5 * median_h]
        if near:
            t = min(near, key=lambda t: _distance(b, t.line))
            t.used = True
            p.prices.append(t)
            products.append(p)

    # Cena regularna w osobnej ramce na prawo od etykiety "Cena przed obniżką" (Biedronka)
    for p in products:
        if p.regular_price:
            continue
        for label in (l for l in p.block.lines if _is_regular_label(l.text)):
            near = sorted(
                (l for l in page.lines if l is not label and 0 <= l.x - label.x2 < 6 * median_h
                 and abs(l.cy - label.cy) < 2.5 * median_h and PRICE_COMMA_RE.search(l.text)),
                key=lambda l: (abs(l.cy - label.cy), l.x),
            )
            if near:
                m = PRICE_COMMA_RE.search(near[0].text)
                p.regular_price = int(m.group(1)) + int(m.group(2)) / 100
                break

    # Linie z bloków innych produktów (w kafelkach "nazwa → cena" opis sąsiada stoi tuż przy cenie)
    other_lines = {id(p): {id(l) for q in products if q is not p for l in q.block.lines} for p in products} if below else {}
    offers = []
    for p in products:
        if not p.prices:
            continue
        main = p.prices[0]
        # Kontekst do warunków: blok + krótkie napisy w pobliżu ceny (odznaki "Z KARTĄ", "1+1 GRATIS")
        near = [l for l in page.lines if l.h < 2.1 * median_h
                and abs(l.cy - main.line.cy) < page.height * 0.09 and abs(l.cx - main.line.cx) < page.width * 0.22
                and not (below and id(l) in other_lines.get(id(p), ()))]
        # W kafelkach "nazwa → cena" linie nad nazwą należą do kafelka powyżej
        own = [l for l in p.block.lines if l.y >= p.name_top - 2] if below else p.block.lines
        context = " ".join(l.text for l in own) + " " + " ".join(l.text for l in near)
        conds = detect_offer_conditions(context, store)
        conds = p.extra_conditions + [c for c in conds if not c.startswith("przy zakupie")] if p.extra_conditions else conds
        size_info = f"{p.size[1]:g} {p.size[0]}" if p.size else ""
        regular = p.regular_price
        if not regular and p.regular_unit:
            # Bez gramatury: cena w gazetce jest za kg albo za 100 g — ta wersja, przy której obniżka ma sens
            regular = next((r for r in (p.regular_unit, round(p.regular_unit / 10, 2))
                            if main.value < r <= main.value * 3), None)
        if regular and regular > main.value * 4:
            regular = None        # "-75%" i więcej to raczej cena za inną ilość niż błąd w gazetce
        base = {
            "name": p.name,
            "regular_price": regular if regular and regular > main.value else None,
            "unit_info": size_info,
            "page_number": page_number,
            "raw_text": p.block.text[:400],
            "box": _offer_box(p, page),
        }
        if p.per_100g:
            base["unit_price"] = round(p.unit_price[1], 2)      # cena za kg z opisu, w gazetce cena za 100 g
            base["per_100g"] = True
        app_cond = STORE_APP.get(store, "z aplikacją lub kartą")
        if len(p.prices) > 1:
            plain = [c for c in conds if c != app_cond]
            offers.append({**base, "promo_price": main.value, "conditions": ", ".join(plain) or None})
            offers.append({**base, "promo_price": p.prices[1].value, "conditions": ", ".join([app_cond] + plain)})
        else:
            offers.append({**base, "promo_price": main.value, "conditions": ", ".join(conds) or None})
    return offers


# "16.12-19.12", także ze skrótem dnia po myślniku: "pon. 21.12 – śr. 23.12" (Aldi)
DATE_RANGE_RE = re.compile(r"(?<![\d,])(\d{1,2})\.(\d{2})(?:\.(\d{4}))?\s*[-–]\s*(?:[a-ząćęłńóśźż]{2,5}\.?\s*)?(\d{1,2})\.(\d{2})(?:\.(\d{4}))?(?![\d,])", re.I)


def _make_date(day: int, month: int, year: Optional[int], ref: date) -> Optional[date]:
    if year is None:
        year = ref.year
        # Gazetka z grudnia sięgająca stycznia (lub odwrotnie)
        if month - ref.month > 6:
            year -= 1
        elif ref.month - month > 6:
            year += 1
    try:
        return date(year, month, day)
    except ValueError:
        return None


def page_date_range(page: OcrPage, ref: Optional[date] = None) -> Optional[Tuple[date, date]]:
    """Najczęstszy zakres dat "16.12-19.12" wydrukowany na stronie (np. "ŚRODA - SOBOTA 16.12-19.12")."""
    ref = ref or date.today()
    found = []
    for l in page.lines:
        for m in DATE_RANGE_RE.finditer(l.text):
            d1, m1, y1, d2, m2, y2 = m.groups()
            start = _make_date(int(d1), int(m1), int(y1) if y1 else (int(y2) if y2 else None), ref)
            end = _make_date(int(d2), int(m2), int(y2) if y2 else None, ref)
            if start and end and 0 <= (end - start).days <= 45:
                found.append((start, end))
    if not found:
        return None
    return max(set(found), key=lambda r: (found.count(r), r[1]))
