"""Kafelki gazetki Dino: opis produktu z cenami drobnym drukiem, czytany wprost z OCR strony.

Przy każdym produkcie stoi kolumna tekstu (wyrównana do lewej albo do prawej):

    Sok jabłkowy / Wosana / 1 l / Cena przy zakupie / 1 szt. - 2,49 zł /
    Cena za szt. przy zakupie / 6 szt. - 1,24 zł / Najniższa cena z 30 dni / przed obniżką: 1,85 zł

Duża cena na zdjęciu bywa ceną bez promocji ("3+3 GRATIS, 2,49 CENA BEZ PROMOCJI"), więc od ilu sztuk
działa cena z danych strony i ile kosztuje jedna sztuka, mówi dopiero ten opis.
"""
import re
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from typing import Dict, List, Optional, Tuple

from .normalizer import extract_unit_and_quantity, strip_accents
from .ocr import OcrLine, OcrPage

# OCR czyta lewy brzeg zielonej ramki z ceną jako "(" albo "€", a czasem zjada nim pierwszą cyfrę ("€,15 zł")
_PRICE = r"[\s(\-–:,]*(?P<zl>[€@©Є]?\s?\d{0,3})\s?[.,]\s?(?P<gr>\d{2})(?!\d)"
_PRICE_NO_COMMA = r"[\s(\-–:]*[€@©]?(?P<zl2>\d{1,2})(?P<gr2>\d{2})\s*z"
_TIER_RE = re.compile(r"(?<![\d.,])(?P<n>\d{1,2})\s*(?P<unit>s[z2][tl1i]|opak|kpl|bukiet\w?)\b\.?\s*[-–:]"
                      "(?:" + _PRICE + "|" + _PRICE_NO_COMMA + ")", re.I)
_BEFORE_RE = re.compile(r"przed\s+ob\w{3,6}\b(?:" + _PRICE + "|" + _PRICE_NO_COMMA + ")", re.I)
_UNIT_AFTER_RE = re.compile(r"^\D{0,6}\(?(\d{1,3})[.,](\d{2})\s*z\w?\s*/\s*(kg|l|1|!|\))", re.I)
_BODY_RE = re.compile(r"^(cena|cen|najni|n\w{0,2}ni[zs]|przy z|\d+\s*(szt|opak|kpl)|z \d+ dni|przed|obni|\(?\d+[.,]\d\d)", re.I)
_BADGE_COUNT_RE = re.compile(r"^(\d{1,2})\s*(?:sztuk|opak|kpl)", re.I)
_GRATIS_RE = re.compile(r"^(\d{1,2})\s*\+\s*(\d)$")
# Słowa, po których nie rozpozna się produktu
_WEAK = {"mix", "rozne", "rodzaje", "produkt", "szt", "napoj", "gaz", "gazowany", "niegaz", "niegazowany", "luz", "opak",
         "wysokosc", "supercena", "sztuk"}


@dataclass
class Tile:
    lines: List[OcrLine]
    name: str = ""
    tiers: Dict[int, float] = field(default_factory=dict)    # {1: 2.49, 6: 1.24}
    lowest: Optional[float] = None                           # "Najniższa cena z 30 dni"
    before: Optional[float] = None                           # "Cena przed obniżką" (nie: najniższa z 30 dni)
    price_line: Optional[OcrLine] = None                     # duża cena kafelka
    badge_count: Optional[int] = None                        # "PRZY ZAKUPIE 3 SZTUK" / "3+3 GRATIS" → 6
    packs: bool = False                                      # ceny za opakowanie: "przy zakupie 2 opak."

    @property
    def x(self): return min(l.x for l in self.lines)

    @property
    def y(self): return min(l.y for l in self.lines)

    @property
    def x2(self): return max(l.x2 for l in self.lines)

    @property
    def y2(self): return max(l.y2 for l in self.lines)

    def gap(self, line: OcrLine) -> float:
        dx = max(self.x - line.x2, line.x - self.x2, 0)
        dy = max(self.y - line.y2, line.y - self.y2, 0)
        return (dx * dx + dy * dy) ** 0.5


def _norm(text: str) -> str:
    return strip_accents(text).lower()


def _is_body(text: str) -> bool:
    """Linia z cenami, a nie nazwą produktu."""
    return bool(_BODY_RE.match(re.sub(r"^\W+", "", _norm(text))))


def _one_digit_off(value: float) -> List[float]:
    """Ceny różniące się od odczytanej jedną cyfrą: OCR w zielonej ramce myli 3 z 5 i 5 z 6."""
    code = _code(value)
    return [int(code[:i] + d + code[i + 1:]) / 100 for i in range(len(code)) for d in "0123456789"]


def _price(m: re.Match, tail: str = "", size: Optional[float] = None) -> Optional[float]:
    """Cena z dopasowania; źle odczytaną cyfrę poprawiamy ceną za kg/l stojącą obok, jeśli jest."""
    if m.group("gr2"):
        zl, cents = m.group("zl2"), int(m.group("gr2"))
    else:
        zl, cents = re.sub(r"\D", "", m.group("zl")), int(m.group("gr"))
    value = round(int(zl) + cents / 100, 2) if zl else None
    unit = _UNIT_AFTER_RE.match(tail)
    if not unit or not size:
        return value
    exact = (int(unit.group(1)) + int(unit.group(2)) / 100) * size
    close = 0.006 + 0.006 * exact
    if value is None:                      # "€,95 zł (15,00 zł/kg)" przy 130 g to 1,95 zł
        guesses = [round(exact - cents / 100) + cents / 100]
    elif abs(value - exact) <= max(close, 0.03 * exact) and value >= 1:
        return value
    else:                                  # "5,65 zł (2,45 zł/l)" przy 1,5 l to 3,65 zł
        guesses = _one_digit_off(value)
    best = min(guesses, key=lambda g: abs(g - exact))
    return round(best, 2) if abs(best - exact) <= max(close, 0.012 * exact) else value


def _near_lowest(value: float, lowest: Optional[float]) -> float:
    """Cena jednej sztuki ponad dwa razy wyższa niż najniższa z 30 dni to zwykle źle odczytana pierwsza cyfra
    ("6,55" i "2,79" to 3,55). Poprawiamy tylko, gdy pasuje dokładnie jedna cyfra."""
    if not lowest or value <= 2 * lowest:
        return value
    fits = {v for v in _one_digit_off(value) if lowest <= v <= 1.5 * lowest and round(v * 100) % 100 == round(value * 100) % 100}
    return fits.pop() if len(fits) == 1 else value


def _parse(tile: Tile) -> bool:
    """Czyta ceny z kolumny; False, gdy to nie opis produktu."""
    names = []
    for l in tile.lines:
        if _is_body(l.text):
            break
        names.append(l.text)
    tile.name = " ".join(names)
    text = _norm(" ".join(l.text for l in tile.lines))
    unit, size = extract_unit_and_quantity(tile.name)
    size = size if unit in ("kg", "l") else None
    for m in _TIER_RE.finditer(text):
        value = _price(m, text[m.end():], size)
        if value and int(m.group("n")) >= 1:
            tile.tiers.setdefault(int(m.group("n")), value)
            tile.packs = tile.packs or m.group("unit").startswith("opak")
    for m in _BEFORE_RE.finditer(text):
        if re.search(r"\bdni\s*$", text[:m.start()]):
            tile.lowest = tile.lowest or _price(m)
            continue                       # "Najniższa cena z 30 dni przed obniżką"
        tile.before = tile.before or _price(m)
    if tile.tiers.get(1):
        tile.tiers[1] = _near_lowest(tile.tiers[1], tile.lowest)
    tile.before = tile.before and _near_lowest(tile.before, tile.lowest)
    return bool(names) and (bool(tile.tiers) or bool(tile.before) or "cena" in text)


def find_tiles(page: OcrPage) -> List[Tile]:
    """Opisy produktów na stronie: linie drobnego druku jedna pod drugą, równane do lewej lub do prawej."""
    tol, tall = page.width * 0.012, page.width * 0.035
    small = sorted((l for l in page.lines if page.width * 0.012 < l.h < tall and l.text.strip()), key=lambda l: l.y)
    columns: List[List[OcrLine]] = []
    for l in small:
        best = None
        for c in columns:
            last = c[-1]
            gap = l.y - last.y2
            # Krótką linię "1 l" OCR często gubi, więc przed cenami dopuszczamy lukę na jeden wiersz
            limit = 2.6 if _is_body(l.text) else 0.9
            if not (-0.6 * last.h < gap < limit * max(l.h, last.h)) or l.cy <= last.cy:
                continue
            offset = min(abs(l.x - last.x), abs(l.x2 - last.x2))
            if offset < tol and (best is None or offset < best[0]):
                best = (offset, c)
        if best:
            best[1].append(l)
        else:
            columns.append([l])
    tiles = []
    for c in columns:
        part: List[OcrLine] = []
        for l in c:
            # Po ostatniej cenie poprzedniego opisu zaczyna się następny produkt w tej samej kolumnie
            if part and not _is_body(l.text) and re.match(r"^\W*[A-ZŻŹŁŚĆ]", l.text) \
                    and any(re.search(r"obni", _norm(p.text)) for p in part[-2:]):
                tiles.append(Tile(part))
                part = []
            part.append(l)
        tiles.append(Tile(part))
    tiles = [t for t in tiles if _parse(t)]
    _attach_prices(page, tiles)
    return tiles


def _plausible(tile: Tile, line: OcrLine) -> bool:
    """Cena promocyjna nie jest wyższa niż regularna ani ponad 3,5 raza niższa (to cena sąsiada)."""
    regular, value = tile.tiers.get(1) or tile.before, int(_digits(line)) / 100
    return not regular or regular / 3.5 <= value <= regular + 0.005 or _misread(_code(regular), _code(value))


def _attach_prices(page: OcrPage, tiles: List[Tile]) -> None:
    """Każdemu opisowi — jego duża cena (najbliższa; jedna cena należy do jednego opisu)."""
    big = [l for l in page.lines if l.h > page.width * 0.035 and re.fullmatch(r"\D{0,2}\d{1,3}[.,]?\d{2}\D{0,2}", l.text.strip())]
    # Cena powtórzona w opisie ("3 szt. - 2,69 zł") na pewno jest jego — ma pierwszeństwo przed sąsiadem
    def rank(t: Tile, l: OcrLine) -> float:
        code = _digits(l)
        return t.gap(l) * (0.3 if _printed_in(t, code) else 0.6 if any(_misread(_code(p), code) for p in t.tiers.values()) else 1)

    pairs = sorted(((rank(t, l), i, j)
                    for i, t in enumerate(tiles) for j, l in enumerate(big) if _plausible(t, l)),
                   key=lambda p: p[0])
    taken = set()
    for gap, i, j in pairs:
        if gap > page.width * 0.2:
            break
        if tiles[i].price_line or j in taken:
            continue
        tiles[i].price_line = big[j]
        taken.add(j)
    for t in tiles:
        p = t.price_line
        if not p:
            continue
        for l in page.lines:
            text = l.text.strip()
            m, g = _BADGE_COUNT_RE.match(text), _GRATIS_RE.match(text)
            near = p.y - page.height * 0.075 < l.cy < p.y + p.h * 0.3 and p.x - p.w < l.cx < p.x2 + p.w * 0.6
            if near and (m or g):
                t.badge_count = int(m.group(1)) if m else int(g.group(1)) + int(g.group(2))
            off = re.fullmatch(r"-(\d{2})%", text)
            if near and off and t.before:
                _check_discount(t, int(_digits(p)) / 100, int(off.group(1)))


def _check_discount(tile: Tile, price: float, percent: int) -> None:
    """Plakietka "-25%" sprawdza cenę regularną: 4,49 zł i "6,99" to -36%, a 5,99 zgadza się co do procenta."""
    def fits(regular: float) -> bool:
        return regular > price and abs((1 - price / regular) * 100 - percent) <= 1

    if not fits(tile.before):
        fixed = [v for v in _one_digit_off(tile.before) if fits(v) and round(v * 100) % 10 == round(tile.before * 100) % 10]
        if len(set(fixed)) == 1:
            tile.before = fixed[0]


def _tokens(text: str) -> List[str]:
    words = [w for w in re.split(r"[^a-z0-9]+", _norm(text)) if len(w) >= 3 and w[0].isalpha()]
    # Także przekręcone przez OCR: "nopoj gazowony"
    return [w for w in words if w not in _WEAK
            and not any(len(w) >= 5 and len(w) == len(k) and _misread(w, k) for k in _WEAK)]


def name_score(product: str, tile_name: str) -> float:
    """Jaka część słów opisu jest w nazwie z danych strony (z tolerancją błędów OCR: "Tworóg", "m1linowy")."""
    want, have = _tokens(product), _tokens(tile_name)
    if not want or not have:
        return 0.0

    def same(a: str, b: str) -> bool:
        if a.startswith(b[:4]) or b.startswith(a[:4]) or SequenceMatcher(None, a, b).ratio() >= 0.7:
            return True
        return len(a) == len(b) and sum(x != y and "1" not in (x, y) for x, y in zip(a, b)) <= 1      # "h1ils"

    hits = sum(any(same(a, b) for a in want) for b in have)
    back = sum(any(same(a, b) for b in have) for a in want)
    if hits < 2 and min(len(have), len(want)) > 1:
        return 0.6 * hits / len(have)             # samo "Likier" to za mało
    return max(hits / len(have), back / len(want))


def _digits(line: Optional[OcrLine]) -> str:
    return re.sub(r"\D", "", line.text) if line else ""


def _code(price: float) -> str:
    return f"{round(price * 100):03d}"


def _misread(a: str, b: str) -> bool:
    """Czy napisy różnią się najwyżej jednym znakiem ("519" zamiast "319") — typowy błąd OCR."""
    return len(a) == len(b) and sum(x != y for x, y in zip(a, b)) <= 1


def _printed_in(tile: Tile, code: str) -> bool:
    return any(_code(p) == code for p in tile.tiers.values())


def confirms_price(tile: Tile, price: float) -> bool:
    return _printed_in(tile, _code(price)) or _digits(tile.price_line).zfill(3) == _code(price)


def match_tile(page: OcrPage, tiles: List[Tile], name: str, price: float,
               point: Optional[Tuple[float, float]]) -> Optional[Tile]:
    """Opis produktu z pinezki: zgodna nazwa i cena; None, gdy nie ma pewności.

    Pinezka stoi na zdjęciu, a opis bywa daleko od niego, więc odległość rozstrzyga tylko przy słabszej zgodności.
    """
    best, best_score = None, 0.0
    only_price = sum(confirms_price(t, price) for t in tiles) == 1
    for t in tiles:
        similar = name_score(name, t.name)
        sure = confirms_price(t, price)
        dist = 0.0
        if point:
            pin = OcrLine(x=round(point[0] * page.width), y=round(point[1] * page.height), w=0, h=0, text="", conf=1)
            dist = t.gap(pin) / page.width
        if sure:
            # "Napój gazowany, różne rodzaje" — opis bez marki: wystarczy cena, której nie ma nikt inny na stronie
            limit = 9 if similar >= 0.6 or (only_price and similar >= 0.34) else 0.6 if similar >= 0.34 else 0
            if not _tokens(t.name):
                limit = 9 if only_price else 0.45
        else:
            readable = [_code(p) for p in t.tiers.values()] + [_digits(t.price_line)]
            unclear = not any(readable) or any(_misread(c, _code(price)) for c in readable)
            if any(n > 1 and _code(p) == _digits(t.price_line) for n, p in t.tiers.items()):
                unclear = False                     # opis i duża cena mówią to samo, więc to inny produkt
            limit = 0.45 if similar >= 0.75 and unclear else 0
        if dist >= limit:
            continue
        score = similar + (1.0 if sure else 0.0) - min(dist, 0.9)
        if score > best_score:
            best, best_score = t, score
    return best


def tile_terms(tile: Tile, price: float) -> Tuple[Optional[int], Optional[float]]:
    """(od ilu sztuk działa cena, cena jednej sztuki bez promocji)."""
    single = tile.tiers.get(1)
    count = next((n for n, p in tile.tiers.items() if n > 1 and abs(p - price) < 0.005), None)
    if count is None and tile.tiers and (single is None or price < single - 0.005):
        # Cena za sztukę źle odczytana ("5,19" zamiast "3,19") — jedna sztuka kosztuje więcej, więc cena działa od kilku
        count = next((n for n, p in tile.tiers.items() if n > 1 and _misread(_code(p), _code(price).zfill(len(_code(p))))),
                     None) or tile.badge_count
    if count and tile.badge_count and tile.badge_count > 1:
        count = tile.badge_count           # duży napis "3 SZTUK" jest pewniejszy niż drobne "5 szt."
    regular = single if single and single > price else (tile.before if not count else None)
    return count, regular if regular and regular > price * 1.01 else None


def tile_box(tile: Tile, page: OcrPage) -> str:
    """Prostokąt opisu z dużą ceną jako 'x,y,w,h' w ułamkach strony."""
    lines = tile.lines + ([tile.price_line] if tile.price_line else [])
    x, y = max(0, min(l.x for l in lines)), max(0, min(l.y for l in lines))
    w = min(page.width, max(l.x2 for l in lines)) - x
    h = min(page.height, max(l.y2 for l in lines)) - y
    return ",".join(f"{v:.4f}" for v in (x / page.width, y / page.height, w / page.width, h / page.height))


_AVAILABLE_RE = re.compile(r"dost\w{3,5}\s+(od|do)\s+(\d{1,2})\.(\d{2})")


def tile_dates(tile: Tile, leaflet) -> Dict[str, date]:
    """"dostępne od 28.12." pod opisem → {"valid_from": 28.12} (tylko w okresie gazetki)."""
    out = {}
    ref = leaflet.valid_from or date.today()
    for side, day, month in _AVAILABLE_RE.findall(_norm(" ".join(l.text for l in tile.lines))):
        try:
            found = date(ref.year + (1 if int(month) < ref.month - 6 else 0), int(month), int(day))
        except ValueError:
            continue
        if found >= ref and (leaflet.valid_to is None or found <= leaflet.valid_to):
            out["valid_from" if side == "od" else "valid_to"] = found
    return out
