"""Kafelki gazetki Dino: opis produktu z cenami drobnym drukiem, czytany wprost z OCR strony.

Przy każdym produkcie stoi kolumna tekstu (wyrównana do lewej albo do prawej):

    Sok jabłkowy / Wosana / 1 l / Cena przy zakupie / 1 szt. - 2,49 zł /
    Cena za szt. przy zakupie / 6 szt. - 1,24 zł / Najniższa cena z 30 dni / przed obniżką: 1,85 zł

Duża cena na zdjęciu bywa ceną bez promocji ("3+3 GRATIS, 2,49 CENA BEZ PROMOCJI"), więc od ilu sztuk
działa cena z danych strony i ile kosztuje jedna sztuka, mówi dopiero ten opis.
"""
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date
from difflib import SequenceMatcher
from typing import Callable, Dict, List, Optional, Tuple

from .normalizer import extract_unit_and_quantity, strip_accents
from .ocr import OcrLine, OcrPage

# OCR czyta lewy brzeg zielonej ramki z ceną jako "(" albo "€", a czasem zjada nim pierwszą cyfrę ("€,15 zł")
_PRICE = r"[\s(\-–:,]*(?P<zl>[€@©Є]?\s?\d{0,3})\s?[.,]\s?(?P<gr>\d{2})(?!\d)"
_PRICE_NO_COMMA = r"[\s(\-–:]*[€@©]?(?P<zl2>\d{1,2})(?P<gr2>\d{2})\s*z"
_TIER_RE = re.compile(r"(?<![\d.,])(?P<n>\d{1,2})\s*(?P<unit>s[z2][tl1i]|opak|kpl|bukiet\w?)\b\.?\s*[-–:]"
                      "(?:" + _PRICE + "|" + _PRICE_NO_COMMA + ")", re.I)
_BEFORE_RE = re.compile(r"przed\s+ob\w{3,6}\b(?:" + _PRICE + "|" + _PRICE_NO_COMMA + ")", re.I)
_UNIT_AFTER_RE = re.compile(r"^\D{0,6}\(?(\d{1,3})[.,](\d{2})\s*[z2]\w?\s*/\s*(kg|l|1|!|\))", re.I)
_BODY_RE = re.compile(r"^(cena|cen|najni|n\w{0,2}ni[zs]|przy z|\d+\s*(szt|opak|kpl)(?!\w*\.?\s*x)|z \d+ dni|przed|obni"
                      r"|\(?\d+[.,]\d\d(?!\s*(?:l|kg)\b))", re.I)
_BADGE_COUNT_RE = re.compile(r"^(\d{1,2})\s*(?:sztuk|opak|kpl)", re.I)
_GRATIS_RE = re.compile(r"^(\d{1,2})\s*\+\s*(\d)$")
# Napisy z ramki z ceną, które stoją tuż nad opisem w tej samej kolumnie: "PRZY ZAKUPIE / 2 SZTUK", "CENA BEZ / PROMOCJI"
_FRAME_RE = re.compile(r"(?:cena )?przy za[kr]upie|\d{1,2} ?(?:sztuk|opak\w*|kpl)\.?|(?:za|z1) ?(?:szt|opak|kpl|kg)\w*\.?|gratis|\d ?\+ ?\d"
                       r"|cena(?: bez)?|bez|promocj\w|cena bez promocj\w|supercena|nowosc\W*|/? ?1? ?(?:kg|szt)\.?|\W*nie laczy sie.*", re.I)
_PIECES_RE = re.compile(r"\b\d{1,3} ?(?:szt|opak|strza)")
_ALSO_RE = re.compile(r"dost\w{3,5}\s+r[o0]wn", re.I)            # "DOSTĘPNE RÓWNIEŻ: 0,2 l - 13,39": inne pojemności
_UNIT_PRICE_RE = re.compile(r"(?<![\d,.])(\d{1,4})[.,](\d{2})\s*(?:z\w?|\s2\w)\s*/\s*(?:(kg|l|1|!|\|)(?![\d\w])|$)", re.I)
_SIZE_RANGE_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:kg|g|ml|l)?\s*[-–/]\s*(\d+(?:[.,]\d+)?)\s*(kg|g|ml|l)\b", re.I)
# Cyrylica zamiast takich samych liter łacińskich: "3 opаk." i "З ОРАК." to 3 opakowania
_CYRILLIC = str.maketrans("АВЕКМНОРСТХУаеорсхукЗ", "ABEKMHOPCTXYaeopcxyk3")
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
    free: Optional[Tuple[int, int]] = None                   # "3+1 GRATIS" → (3, 1)
    unit_price: Optional[float] = None                       # "19,97 zł/kg" pod gramaturą
    bare: bool = False                                       # sama nazwa i "1 szt.", o cenie mówi tylko duża cena obok
    percent: Optional[int] = None                            # plakietka "-25%"
    unclear: bool = False                                    # ceny jednej sztuki nie dało się odczytać pewnie
    known_size: Optional[float] = None                       # gramatura z danych strony, gdy OCR jej nie odczytał

    @property
    def x(self): return min(l.x for l in self.lines)

    @property
    def y(self): return min(l.y for l in self.lines)

    @property
    def x2(self): return max(l.x2 for l in self.lines)

    @property
    def y2(self): return max(l.y2 for l in self.lines)

    @property
    def text(self) -> str:
        return " ".join(l.text for l in self.lines)

    @property
    def sizes(self) -> List[float]:
        """Masa albo objętość opakowania w kg/l; dwie przy "150 - 175 g"."""
        both = _SIZE_RANGE_RE.search(self.name)
        if both:
            return [extract_unit_and_quantity(f"{both.group(i)} {both.group(3)}")[1] for i in (1, 2)]
        unit, size = extract_unit_and_quantity(self.name)
        return [size] if unit in ("kg", "l") else [self.known_size] if self.known_size else []

    @property
    def size(self) -> Optional[float]:
        both = _SIZE_RANGE_RE.search(self.name)
        # "720 / 420 g" to masa z zalewą i bez niej; cena za kg dotyczy tej drugiej
        return self.sizes[0] if len(self.sizes) == 1 else min(self.sizes) if both and "/" in both.group(0) else None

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


def _green_swaps(value: float) -> List[float]:
    """Ceny, które w zielonej ramce OCR najczęściej myli z odczytaną: 3, 5 i 6 zamienione miejscami w złotówkach."""
    code = _code(value)
    return [int(code[:i] + d + code[i + 1:]) / 100 for i in range(len(code) - 2) for d in "356" if code[i] in "356" and d != code[i]]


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
        near = [g for g in _green_swaps(value) if abs(g - exact) <= 0.03 * exact]
        if not near and any(abs(u * size - value) <= 0.006 + 0.006 * value for u in _green_swaps(exact / size)):
            return value                   # "5,49 zł (56,60 zł/kg)" przy 150 g: źle odczytane jest 36,60 zł/kg, nie cena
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
    lines = list(tile.lines)
    while lines and (_FRAME_RE.fullmatch(_norm(lines[0].text).strip()) or len(_tokens(lines[0].text)) == 0 and _is_body(lines[0].text)):
        lines.pop(0)                       # ramka z ceną nad opisem, nie nazwa
    for i, l in enumerate(lines):
        if _ALSO_RE.search(_norm(l.text)):
            lines = lines[:i]
            break
    names = []
    for l in lines:
        if _is_body(l.text):
            break
        names.append(l.text)
    if not names:
        return False
    tile.lines = lines
    tile.name = " ".join(names)
    _read_prices(tile)
    # Bez promocji opis to sama nazwa, gramatura i "19,97 zł/kg"
    if tile.tiers or tile.before or "cena" in _norm(tile.text) or tile.unit_price and tile.size:
        return True
    # "Nóż stalowy Ambition / różne rodzaje, 1 szt.": bez żadnej ceny drobnym drukiem
    tile.bare = bool(_PIECES_RE.search(_norm(tile.text))) and len(_tokens(tile.name)) >= 2
    return tile.bare


def _read_prices(tile: Tile) -> None:
    text, size = _norm(tile.text), tile.size
    tile.tiers, tile.before = {}, None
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
    unit = _UNIT_PRICE_RE.search(text.split("cena")[0])       # za drobnymi cenami "1 szt. - 4,99 zł (15,12 zł/l)" to już nie ta
    tile.unit_price = int(unit.group(1)) + int(unit.group(2)) / 100 if unit else None


def add_size(tile: Tile, name: str) -> None:
    """Gramatura z nazwy w danych strony, gdy w opisie jej nie widać: bez niej ceny za kg nie poprawią drobnego druku."""
    unit, size = extract_unit_and_quantity(name)
    extra = re.search(r"\d(kg|g|ml|l)\s?\+\s?(\d+)\s?(kg|g|ml|l)\b", name)       # "2l+200ml gratis"
    if extra:
        size += extract_unit_and_quantity(f"{extra.group(2)} {extra.group(3)}")[1] if unit in ("kg", "l") else 0
    if tile.sizes or unit not in ("kg", "l") or not size:
        return
    tile.known_size = size
    _read_prices(tile)
    _use_badges(tile)


def _joined(lines: List[OcrLine]) -> List[OcrLine]:
    """OCR rozrywa czasem wiersz: "3 szt. -" i obok "2,99 zł (130,00 zł/kg)"."""
    out, used = [], set()
    for a in lines:
        if re.fullmatch(r"\d{1,2}\s*(?:s[z2][tl1i]|opak|kpl)\.?\s*[-–:]?", _norm(a.text).strip()):
            b = next((b for b in lines if 0 <= b.x - a.x2 < 1.5 * a.h and abs(b.cy - a.cy) < 0.4 * a.h
                      and re.match(r"\W*[€@]?\d{0,3}[.,]\d\d", b.text)), None)
            if b:
                used |= {id(a), id(b)}
                y = min(a.y, b.y)
                out.append(OcrLine(a.x, y, b.x2 - a.x, max(a.y2, b.y2) - y, f"{a.text.rstrip(' -–:')} - {b.text}", min(a.conf, b.conf)))
    return [l for l in lines if id(l) not in used] + out


def find_tiles(page: OcrPage) -> List[Tile]:
    """Opisy produktów na stronie: linie drobnego druku jedna pod drugą, równane do lewej lub do prawej."""
    for l in page.lines:
        l.text = l.text.translate(_CYRILLIC)
    tol, tall = page.width * 0.012, page.width * 0.035
    small = sorted((l for l in _joined(page.lines) if page.width * 0.012 < l.h and l.text.strip()
                    # Ramka linii bywa zawyżona: "Spód do pizzy w stylu amerykańskim" ma wysokość ceny
                    and (l.h < tall or l.h < 1.3 * tall and l.w > 7 * l.h)), key=lambda l: l.y)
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
    if not regular and tile.unit_price and tile.sizes:        # zwykła cena: "130 g, 28,38 zł/kg" to 3,69, a nie 2,99 sąsiada
        return any(abs(s * tile.unit_price / value - 1) < 0.03 or _misread(_code(s * tile.unit_price), _code(value))
                   for s in tile.sizes)
    return not regular or regular / 3.5 <= value <= regular + 0.005 or _misread(_code(regular), _code(value))


def _on_card(line: OcrLine, price: OcrLine, page: OcrPage) -> bool:
    """Czy linia to plakietka metki: tuż nad dużą ceną."""
    return price.y - page.height * 0.075 < line.cy < price.y + price.h * 0.3 and price.x - price.w < line.cx < price.x2 + price.w * 0.6


def _attach_prices(page: OcrPage, tiles: List[Tile]) -> None:
    """Każdemu opisowi — jego duża cena (najbliższa; jedna cena należy do jednego opisu)."""
    big = [l for l in page.lines if l.h > page.width * 0.035 and not re.search(r"\d\s?(?:g|ml|kg|l|%)\W*$", l.text, re.I) and re.fullmatch(r"\D{0,2}\d{1,3}[.,]?\d{2}\D{0,2}", l.text.strip())]
    # Cena powtórzona w opisie ("3 szt. - 2,69 zł") na pewno jest jego — ma pierwszeństwo przed sąsiadem
    def rank(t: Tile, l: OcrLine) -> float:
        code = _digits(l)
        return t.gap(l) * (0.3 if _printed_in(t, code) else 0.6 if any(_misread(_code(p), code) for p in t.tiers.values()) else 1)

    # Opisy bez żadnej ceny drobnym drukiem wybierają na końcu, żeby nie zabrać ceny sąsiadowi
    pairs = sorted(((tiles[i].bare, gap, i, j) for gap, i, j in ((rank(t, l), i, j)
                    for i, t in enumerate(tiles) for j, l in enumerate(big) if _plausible(t, l))), key=lambda p: p[:2])
    taken = set()
    for bare, gap, i, j in pairs:
        if gap > page.width * (0.1 if bare else 0.2):
            continue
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
            near = _on_card(l, p, page)
            if near and (m or g):
                t.badge_count = int(m.group(1)) if m else int(g.group(1)) + int(g.group(2))
                t.free = (int(g.group(1)), int(g.group(2))) if g else t.free
            off = re.fullmatch(r"-(\d{2})%", text)
            if near and off:
                t.percent = int(off.group(1))
        _use_badges(t)


def _use_badges(tile: Tile) -> None:
    """Poprawia drobny druk plakietką przy cenie: "-25%" albo "3+1 GRATIS"."""
    if tile.percent and tile.before and tile.price_line and not (
            tile.lowest and _fits_percent(tile.lowest, int(_digits(tile.price_line)) / 100, tile.percent)):
        _check_discount(tile, int(_digits(tile.price_line)) / 100, tile.percent)
    _tier_from_free(tile)


def _tier_from_free(tile: Tile) -> None:
    """"3+1 GRATIS" i 3,15 zł za jedną → 2,36 zł za sztukę przy czterech, gdy drobny druk jest nieczytelny."""
    single = tile.tiers.get(1) or (int(_digits(tile.price_line)) / 100 if tile.price_line else None)
    if not tile.free or not single:
        return
    count = sum(tile.free)
    each = int(single * tile.free[0] / count * 100 + 1e-6) / 100          # Dino obcina grosze: 2,3625 → 2,36
    if abs(tile.tiers.get(count, 0) - each) > 0.011:
        tile.tiers = {1: single, count: each}


def _check_discount(tile: Tile, price: float, percent: int) -> None:
    """Plakietka "-25%" sprawdza cenę regularną: 4,49 zł i "6,99" to -36%, a 5,99 zgadza się co do procenta."""
    if not _fits_percent(tile.before, price, percent):
        fixed = [v for v in _one_digit_off(tile.before) if _fits_percent(v, price, percent) and round(v * 100) % 10 == round(tile.before * 100) % 10]
        if len(set(fixed)) == 1:
            tile.before = fixed[0]


def _fits_percent(regular: float, price: float, percent: int) -> bool:
    return regular > price and abs((1 - price / regular) * 100 - percent) <= 1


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
            if fits_unit_price(t, price) and similar >= 0.6:
                limit = 9                           # cena za kg przy gramaturze potwierdza źle odczytaną dużą cenę
        if dist >= limit:
            continue
        score = similar + (1.0 if sure else 0.0) - min(dist, 0.9)
        if score > best_score:
            best, best_score = t, score
    return best


def printed_price(tile: Tile, reread: Optional[float] = None) -> Optional[float]:
    """Cena za sztukę z gazetki, gdy zgadzają się co najmniej dwa napisy: duża cena, drobny druk, cena za kg/l.
    reread: duża cena odczytana drugi raz z powiększenia."""
    big = int(_digits(tile.price_line)) / 100 if tile.price_line else None
    counts = [n for n in tile.tiers if n > 1]
    if len(counts) > 1 or tile.bare:
        return None                        # przy samej nazwie duża cena obok może być sąsiada
    tier = tile.tiers[counts[0]] if counts else None
    if tile.free and tier:
        return tier if big and abs(big - tile.tiers.get(1, 0)) < 0.005 else None
    if tier:
        return tier if big and abs(big - tier) < 0.005 else None
    return big if big and not tile.tiers and (fits_unit_price(tile, big) or big == reread) else None


def fits_unit_price(tile: Tile, price: float) -> bool:
    return bool(tile.unit_price) and any(abs(s * tile.unit_price - price) <= 0.006 + 0.006 * s for s in tile.sizes)


def price_confirmed(tile: Tile, price: float, count: Optional[int]) -> bool:
    """Czy gazetka podaje tę cenę i wiadomo, od ilu sztuk działa. count: próg odczytany przez tile_terms."""
    if not (confirms_price(tile, price) or fits_unit_price(tile, price)):
        return False
    more = (tile.badge_count or 1) > 1 or any(n > 1 for n in tile.tiers) or "za szt" in _norm(" ".join(l.text for l in tile.lines))
    return bool(count) or not more or _code(tile.tiers.get(1, 0)) == _code(price)


def price_beside_name(page: OcrPage, name: str, price: float) -> bool:
    """Czy przy dużej cenie takiej jak w danych strony stoi nazwa tego produktu: ostatnia próba, gdy opisu nie dało się złożyć
    albo dostał cenę sąsiada. Dwa niezależne źródła podają wtedy to samo."""
    lines = [l for l in page.lines if l.h > page.width * 0.035 and _digits(l) == _code(price) and re.fullmatch(r"\D{0,2}\d+[.,]?\d*\D{0,2}", l.text.strip())]
    want = set(_tokens(name))
    if len(lines) != 1 or not want:
        return False
    card = Tile([lines[0]])
    near = [l for l in page.lines if l is not lines[0] and card.gap(l) < 0.14 * page.width]
    if any(_on_card(l, lines[0], page) and (_BADGE_COUNT_RE.match(l.text.strip()) or _GRATIS_RE.match(l.text.strip())) for l in near):
        return False                       # cena od kilku sztuk, a nie wiadomo, od ilu
    have = _tokens(" ".join(l.text for l in near))
    found = sum(any(a == b or len(a) >= 5 and a[:5] == b[:5] for b in have) for a in want)
    return found >= max(1, 0.4 * len(want)) and (found > 1 or len(want) == 1)


def settle_prices(tile: Tile, price: float, read: Callable[[int], List[OcrLine]]) -> None:
    """Drobny druk przeczytany jeszcze raz z powiększenia (read: skala → linie opisu): w zielonej ramce OCR myli 3, 5 i 6
    i gubi pierwszą cyfrę. Zostaje cena, którą widać w większości odczytów; gdy nic nie rozstrzyga — żadna."""
    first = _small_prices(tile)
    votes = [Counter({v: 1} if v else {}) for v in first]

    def suspicious(prices) -> bool:
        """Od -20% Dino drukuje plakietkę. Bez niej taka obniżka to raczej "6,49" zamiast 5,49."""
        return bool(prices[1] and not tile.percent and not tile.free and not tile.tiers and min(prices[1], prices[2] or prices[1]) > price / 0.805)

    for scale in (2, 3, 4, 5, 6):
        higher = votes[1] and votes[2] and max(votes[1]) < min(votes[2])        # najniższa cena wyższa niż przed obniżką: któraś jest źle odczytana
        if scale > 4 and not higher and not any(suspicious((None, v, None)) and not (first[2] and first[2] < v) for v in votes[1]):
            break
        lines = _own_rows(read(scale), tile, scale)
        if not lines:
            continue
        again = replace(tile, lines=lines, lowest=None)
        _read_prices(again)
        seen = _small_prices(again)
        for slot, value in zip(votes, seen):
            slot.update([value] if value else [])
        if scale == 2 and seen == first and not suspicious(first):
            break                          # dwa niezależne odczyty mówią to samo
    if not any(sum(slot.values()) > (v is not None) for slot, v in zip(votes, first)):
        return                             # bez obrazu zostaje pierwszy odczyt
    single, before, lowest = votes
    several = any(n > 1 and _misread(_code(p), _code(price)) for n, p in tile.tiers.items())
    top = [_settled(slot, lambda v: v > price * 1.01 or not several and abs(v - price) < 0.005, first=v) for slot, v in zip((single, before), first)]
    limit = top[0] or top[1]
    tile.lowest = _settled(lowest, lambda v: (not limit or v <= limit + 0.005) and price / 3 <= v <= 4 * price, first=first[2])
    by_badge = [v for v in before if tile.percent and _fits_percent(v, price, tile.percent)]
    if len(by_badge) == 1 and not top[1]:
        top[1] = by_badge[0]               # plakietka "-38%": 12,99, a nie 2,99
    tile.unclear = bool((first[0] or first[1]) and not any(top))
    if top[0]:
        tile.tiers[1] = top[0]
    else:
        tile.tiers.pop(1, None)
    # "Najniższa cena z 30 dni przed obniżką" bez "30 dni" w którymś odczycie to nadal nie cena przed obniżką
    tile.before = top[1] if first[1] or top[1] != tile.lowest else None
    if not top[1] and not top[0] and len(before) > 1 and tile.lowest in before:
        tile.lowest = None                 # "5,49" i "6,49" po równo w cenie przed obniżką: najniższa to ta sama liczba
    if suspicious((None, tile.before, tile.lowest)) and not tile.lowest:
        tile.before, tile.unclear = None, True      # "Cena przed obniżką: 6,99" przy 5,39 i bez "-23%": w gazetce jest 5,99


def _small_prices(tile: Tile) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    return tile.tiers.get(1), tile.before, tile.lowest


def _settled(votes: Counter, fits: Callable[[float], bool], first: Optional[float]) -> Optional[float]:
    """Cena z co najmniej dwóch odczytów i o dwa głosy lepsza od następnej (albo jedyna możliwa).

    first: odczyt z całej strony; bez niego muszą się zgadzać wszystkie trzy odczyty wycinka."""
    count: Counter = Counter()
    for v, n in votes.items():
        # Najniższa cena "5,69" wyższa od 4,79 za jedną sztukę to 3,69
        swaps = [v] if fits(v) else [w for w in _green_swaps(v) if fits(w)]
        if len(swaps) == 1:
            count[swaps[0]] += n
    ranked = count.most_common(2)
    if not ranked:
        return None
    best, n = ranked[0]
    second = ranked[1][1] if len(ranked) > 1 else 0
    return best if n - second >= (2 if first else 3) or not second and best == first else None


def tile_crop(tile: Tile) -> Tuple[int, int, int, int]:
    edge = tile.lines[0].h // 2
    return max(0, tile.x - edge), max(0, tile.y - edge), tile.x2 + edge, tile.y2 + edge


def _own_rows(lines: List[OcrLine], tile: Tile, scale: int) -> List[OcrLine]:
    """Linie wycinka w kolejności czytania, bez uciętych napisów z sąsiedniej kolumny ("1 szt. -" i "5,49 zł" to jeden wiersz)."""
    x0, tol = tile_crop(tile)[0], tile.lines[0].h * scale
    left = max(l.x for l in tile.lines) - tile.x <= tile.x2 - min(l.x2 for l in tile.lines)       # do której strony równany jest opis
    rows: List[List[OcrLine]] = []
    for l in sorted(lines, key=lambda l: l.cy):
        if rows and l.cy - rows[-1][0].cy < 0.5 * min(l.h, rows[-1][0].h):
            rows[-1].append(l)
        else:
            rows.append([l])
    out = []
    for row in rows:
        row.sort(key=lambda l: l.x if left else -l.x2)
        if (abs(row[0].x - (tile.x - x0) * scale) if left else abs(row[0].x2 - (tile.x2 - x0) * scale)) > tol:
            continue
        own = [row[0]]
        for l in row[1:]:
            if (l.x - own[-1].x2 if left else own[-1].x - l.x2) > 1.5 * tol:
                break
            own.append(l)
        out += sorted(own, key=lambda l: l.x)
    return [replace(l, text=l.text.translate(_CYRILLIC)) for l in out]


def lowest_price(tile: Tile, price: float) -> Optional[float]:
    """Najniższa cena z 30 dni; None, gdy wychodzi więcej niż cena przed obniżką."""
    top = tile.tiers.get(1) or tile.before
    top = top if top and top > price else None          # "2,99" przed obniżką do 7,99 zł to źle przeczytane 12,99
    low = tile.lowest
    return low if low and (not top or low <= top + 0.005) and price / 3 <= low <= 4 * price else None


def net_unit_price(tile: Tile, price: float) -> Optional[float]:
    """Cena za kg z gazetki, gdy podano dwie gramatury: "500 / 450 g, 44,42 zł/kg" liczy masę bez glazury."""
    both = _SIZE_RANGE_RE.search(tile.name)
    return tile.unit_price if both and "/" in both.group(0) and fits_unit_price(tile, price) else None


def same_product(name: str, tile: Tile) -> bool:
    """Nazwa z danych sklepu i opis na stronie to na pewno ten sam produkt, choć ceny są różne."""
    unit, size = extract_unit_and_quantity(name)
    if unit in ("kg", "l") and tile.sizes and not min(tile.sizes) * 0.99 <= size <= max(tile.sizes) * 1.01:
        return False
    return name_score(name, tile.name) >= 0.75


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
