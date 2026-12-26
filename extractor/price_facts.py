"""Co opis produktu mówi o jego cenie: gramatura, ceny jednostkowe, cena regularna, procent obniżki.

Z tych liczb da się policzyć, ile produkt powinien kosztować, i sprawdzić cenę odczytaną z dużego druku.
Cena jednostkowa stojąca po etykiecie "cena przed obniżką" / "poza promocją" to cena regularna, nawet gdy
etykieta i liczba są w różnych liniach.
"""
import re
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

_FOLD = str.maketrans("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ–—", "acelnoszzACELNOSZZ--")

_NUM = r"\d{1,4}\s?[,.]\s?\d{2}(?!\d|\.\d{4}|-\d\d?\.)"      # "29.12.2026" i "16.12-22.12" to daty
_QTY = r"\d+(?:[,.]\d+)?"
_UNIT = r"(kg|g|ml|l)(?![a-z])"
# "13,57-14,07 zł/kg", "1,70 zł/100 g", "2,99/100 g", "8,15 zt/l"
_PER_UNIT_RE = re.compile(rf"({_NUM})(?:\s?-\s?({_NUM}))?\s*z?[l1t]?[\s*]*/\s*(100)?\s*{_UNIT}")
# "339,80 zł/" — OCR zgubił jednostkę na końcu linii; to ta sama, w której jest gramatura
_PER_CUT_RE = re.compile(rf"({_NUM})\s*z[l1t]?\s*/\s*$", re.M)
_PER_SZT_RE = re.compile(rf"({_NUM})(?:\s?-\s?({_NUM}))?\s*z?[l1t]?\s*/\s*szt")
# "1 kg = 7,39", "(1 kg = 39,99/29,99)"
_QTY_EQ_RE = re.compile(rf"({_QTY})\s*{_UNIT}\s*=\s*({_NUM})(?:\s?[-/]\s?({_NUM}))?")
# POLOmarket: "100 g - 2,50 zł przy zakupie 3 szt."
_QTY_DASH_RE = re.compile(rf"({_QTY})\s*{_UNIT}\s*-\s*({_NUM})(?=\s*(?:z|przy|lub|$|\n))", re.M)
_SIZE_RANGE_RE = re.compile(rf"(?<![\d,.])({_QTY})\s*(?:kg|g|ml|l)?\s*[-/]\s*({_QTY})\s*{_UNIT}")
_SIZE_ONE_RE = re.compile(rf"(?<![\d,.])(?:(\d+)\s*(?:t\.|tor\w*|szt\.?|sasz\w*)?\s*[x×]\s*)?({_QTY})\s*{_UNIT}")
_PACK = rf"(\d+)\s*(?:t\.|tor\w*|szt\.?|sasz\w*)?\s*[x×]\s*({_QTY})\s*{_UNIT}"
_PACK_RANGE_RE = re.compile(rf"(?<![\d,.]){_PACK}\s*-\s*{_PACK}")

# "sprzed pierwszego zastosowania obniżki", "cena przed / obniżką" (w dwóch liniach), "cena poza zestawem"
_LABEL_RE = re.compile(
    r"najni\w{0,3}s?z\w*\s*cen\w*(?:\s+z(?:\s+ostatnich)?\s*\d+\s+dni)?(?:\s*s?przed\s+(?:pierwsz\w+\s+)?obni\w*)?"
    r"|s?przed\s*(?:pier|obni)|zastosowania\s+obni|poza\s*(?:promoc|zestaw)|regu[li1!|]?[ao]rn|req[u]?larn")
_LOWEST_RE = re.compile(r"najni")
# Po etykiecie szukamy ceny tylko do końca jej zdania: "…każde kolejne będzie sprzedawane w cenie 9,99" to nie to
_LABEL_STOP_RE = re.compile(r"limit|kolejn|szczegol|sprzedawan|przy zakupie [2-9]|cena za 1|cena z apl")
_PERCENT_RE = re.compile(r"(?<![\d,.])(\d{1,2})\s?%\s*taniej")
_BUY_BEFORE_RE = re.compile(rf"przy zakupie\s*(\d{{1,2}})\s*(?:szt|opak)\w*\.?:?\s*(?:{_NUM}\s*z?[l1t]?\s*\(?)?\s*$")
_BUY_AFTER_RE = re.compile(r"^[ \t]*z?[l1t]?[ \t]*przy zakupie\s*(\d{1,2})\s*(?:szt|opak)")
_SINGLE_RE = re.compile(rf"przy zakupie\s*(?:1\s*(?:szt|opak)|jednego \d{{1,2}} ?-? ?pak)\w*\.?\s*[:-]?\s*({_NUM})(?!\s*z?[l1t]?\s*/\s*(?:100|kg|l))")

# Żabka: "cena: 8,99-9,99 zł" pod nazwą kilku wariantów; na metce stoi najniższa ("od 8,99")
_FROM_RE = re.compile(rf"^\s*cena\s*:\s*({_NUM})\s*-\s*({_NUM})\s*z", re.M)

# Cyfry, które OCR myli w cenach: ozdobne "1" i "7", "3" i "8", "5" i "6"
CONFUSED = {"1": "7", "7": "1", "3": "8", "8": "3", "5": "6", "6": "5"}


def fold(text: str) -> str:
    """Małe litery bez polskich znaków, z zachowaniem długości (pozycje dopasowań pasują do oryginału)."""
    return text.translate(_FOLD).lower()


def _num(s: str) -> float:
    return float(re.sub(r"\s", "", s).replace(",", "."))


def _to_base(value: float, qty: float, unit: str) -> Tuple[str, float]:
    """Cena za `qty` jednostek → (kg|l, cena za 1 kg/l)."""
    if unit in ("g", "ml"):
        return ("kg" if unit == "g" else "l", value * 1000 / qty)
    return unit, value / qty


@dataclass
class UnitPrice:
    unit: str                    # "kg" | "l" | "szt"
    values: Tuple[float, ...]    # jedna cena albo końce zakresu
    qty: Optional[int] = None    # "przy zakupie N szt."
    weak: bool = False           # drobny druk "100 g - 1,62 zł": OCR czyta w nim 7 jako 1


@dataclass
class PriceFacts:
    sizes: List[Tuple[str, float]] = field(default_factory=list)
    unit_prices: List[UnitPrice] = field(default_factory=list)      # bieżące, bez cen sprzed obniżki
    regular: Optional[float] = None
    regulars: List[float] = field(default_factory=list)     # wszystkie odczyty ceny regularnej: w drobnym druku 37,99 bywa 31,99
    regular_unit: Optional[float] = None       # regularna za kg/l, gdy nie wiemy, za ile towaru jest cena
    lowest: Optional[float] = None             # "najniższa cena z 30 dni" — bywa niższa od promocyjnej
    lowest_unit: Optional[float] = None        # ta sama za kg/l, gdy nie wiemy, za ile towaru jest cena
    single: Optional[float] = None             # "Przy zakupie 1 szt.: 6,99 zł"
    maybe_drained: bool = False                # "cena jedn." przy słoikach liczona od masy po odsączeniu
    lowest_variant: Optional[float] = None     # "cena: 8,99-9,99 zł": na metce stoi 8,99
    without_return: Optional[float] = None     # "Cena bez ekorabatu: 4,49 zł" (Żabka): bez zwrotu butelek
    percent: Optional[int] = None
    implied: Optional[Tuple[str, float]] = None    # wielkość policzona z "cena poza zestawem: 7,99 zł; 19,98 zł/l"
    by_weight: bool = False                    # brak gramatury: cena w dużym druku może być za kg albo za 100 g
    loose_goods: bool = False                  # rodzaj towaru z lady (mięso, ryby, owoce) — szersza tolerancja

    def expected(self, weak: bool = False) -> List[float]:
        """Ceny opakowania wynikające z gramatury i ceny jednostkowej."""
        if self.lowest_variant:
            return [] if weak else [self.lowest_variant]
        multi = any(u.qty and u.qty > 1 for u in self.unit_prices)
        out = []
        for u in self.unit_prices:
            if u.weak != weak or (multi and u.qty == 1):
                continue
            sizes = sorted(size for unit, size in self.sizes if unit == u.unit)
            if len(sizes) == len(u.values) == 2:
                # "240-260 g, 100 g = 5,83-5,38": mniejszemu opakowaniu odpowiada wyższa cena za kg
                out += [size * v for size, v in zip(sizes, sorted(u.values, reverse=True))]
            else:
                out += [size * v for size in sizes for v in u.values]
        return out

    def targets(self) -> List[float]:
        """Ceny, które mogą stać na metce: opakowania z gramatury, a towaru z lady za kg i za 100 g."""
        by_kg = [v for u in self.unit_prices if u.unit == "kg" and not u.weak for v in u.values] if self.by_weight else []
        return self.expected() + [v / 10 for v in by_kg if self.loose_goods] + by_kg

    def check(self, price: float) -> int:
        """2 = cena potwierdzona rachunkiem, 1 = zgodna z niepewnym drobnym drukiem, 0 = nie wiadomo, -1 = sprzeczna."""
        strong, weak = self.expected(), self.expected(weak=True)
        if self.lowest_variant:
            return 2 if abs(price - self.lowest_variant) < 0.005 else -1
        if any(_close(price, e) for e in strong) or self._by_weight_match(price) or self._percent_match(price):
            return 2
        if self.other_size(price):
            return 2
        if any(_close(price, e) for e in weak):
            return 1
        weak_all = weak + [v for u in self.unit_prices if u.weak for s in self.sizes if s[0] == u.unit
                           for x in u.values for v in (s[1] * y for y in digit_variants(x))]
        if any(_close(price, e) for e in weak_all):
            return 1
        if self.regular and price >= self.regular - 0.005:
            return -1
        # Wędlina z lady z ceną "39,90 zł/kg": 4,59 zł to nie jest ani cena za kg, ani za 100 g
        strong_kg = [v for u in self.unit_prices if u.unit == "kg" and not u.weak for v in u.values]
        if self.by_weight and self.loose_goods and strong_kg:
            return -1
        # "Ryba po grecku 16,90 zł/kg" i cena 16,69: prawie to samo, więc to źle przeczytana cena
        if self.by_weight and any(u.unit == "kg" and 0.011 < abs(p - v) < 0.1 * v for u in self.unit_prices for v in u.values
                                  for p in (price, price * 10)):
            return -1
        # Stokrotka: "680 g; cena jedn. 23,73 zł/kg" przy papryce za 9,49 zł, bo cena za kg jest od masy po odsączeniu (400 g)
        if self.maybe_drained and any(0.33 < price / e < 0.95 for e in strong):
            return 0
        # Sztuki są niepewne ("1 opak. - 2 szt.; 9,50 zł/szt." to 19 zł) — zaprzecza tylko waga i objętość
        # OCR gubi pierwszą cyfrę ceny za kg: 5,49 zł za 400 g to 13,73 zł/kg, a odczytano "3,73"
        for unit, size in self.sizes:
            whole = {f"{price / size + d:.2f}" for d in (-0.01, 0, 0.01)}
            if any(w != f"{v:.2f}" and w.endswith(f"{v:.2f}") for u in self.unit_prices if u.unit == unit != "szt" and not u.weak
                   for v in u.values for w in whole):
                return 1
            # Pomyłka w samej gazetce: "93,98 zł/l" przy piwie za 4,99 zł (9,98 zł/l)
            if any(w == s[:i] + s[i + 1:] for u in self.unit_prices if u.unit == unit != "szt" and not u.weak
                   for s in (f"{v:.2f}" for v in u.values) for i in range(len(s) - 3) for w in whole):
                return 1
        firm = [e for (u, s) in self.sizes for up in self.unit_prices if up.unit == u != "szt" and not up.weak
                for e in (s * v for v in up.values)]
        if firm and len({s for s in self.sizes if s[0] != "szt"}) == 1:
            # Różnica paru procent to raczej pomyłka w druku ("4,49 zł, 9,98 zł/l") niż cena sąsiada
            return 0 if min(abs(price - e) / e for e in firm) < 0.12 and not (self.regular and self.percent) else -1
        if weak_all and all(max(price / e, e / price) > 1.6 for e in weak_all):
            return -1
        if self.regular and self.percent and abs(1 - price / self.regular - self.percent / 100) > 0.04:
            return -1
        return 0

    def other_size(self, price: float) -> Optional[Tuple[str, float]]:
        """Wielkość, gdy gazetka podaje złą ("330 ml; 14,98 zł/l" przy piwie 0,4 l za 5,99 zł), a obie pary cen mówią to samo."""
        if not self.implied or any(_close(price, e) for e in self.expected()):
            return None
        unit, size = self.implied
        fits = any(abs(price - size * v) < 0.006 + 0.005 * size for u in self.unit_prices if u.unit == unit and not u.weak for v in u.values)
        return self.implied if fits and any(u == unit for u, _ in self.sizes) else None

    def misprinted(self, price: float) -> bool:
        """Czy cena jednostkowa z opisu różni się od policzonej z ceny jedną cyfrą."""
        pairs = [(f"{price / size:.2f}", f"{v:.2f}") for unit, size in self.sizes for u in self.unit_prices if u.unit == unit for v in u.values]
        return any(len(a) == len(b) and sum(x != y for x, y in zip(a, b)) == 1 for a, b in pairs)

    def _percent_match(self, price: float) -> bool:
        return any(percent_matches(price, reg, self.percent) for reg in (*self.regulars, self.regular, self.lowest))

    def regular_by_percent(self, price: float) -> Optional[float]:
        """Ten z odczytów ceny regularnej, który zgadza się z wydrukowanym procentem."""
        return next((r for r in self.regulars if percent_matches(price, r, self.percent)), None)

    def _by_weight_match(self, price: float) -> bool:
        if not self.by_weight:
            return False
        return self.per_kg_for(price) is not None or any(
            u.unit == "kg" and abs(price - v) < 0.011 for u in self.unit_prices for v in u.values)

    def per_kg_for(self, price: float) -> Optional[float]:
        """Cena za kg, jeśli `price` to cena za 100 g zgodna z opisem."""
        for u in self.unit_prices:
            for v in u.values:
                if u.unit == "kg" and abs(price * 10 - v) < (0.11 if self.loose_goods else 0.051):
                    return v
        return None


def size_from_unit_price(facts: PriceFacts, price: float, struck: Optional[float] = None) -> Optional[Tuple[str, float]]:
    """Gramatura, której OCR nie odczytał, policzona z ceny i ceny za kg/l: 5,99 zł i 3,99 zł/l → 1,5 l.

    Drobnemu drukowi POLOmarketu ufamy tylko, gdy zgadzają się obie pary: 1,49 zł przy 1,62 zł/100 g i 1,99 przy 2,16.
    """
    ups = [u for u in facts.unit_prices if u.unit != "szt" and len(u.values) == 1]
    if not ups or facts.by_weight and any(abs(price - u.values[0]) < 0.02 or facts.per_kg_for(price) for u in ups):
        return None
    main = max(ups, key=lambda u: u.qty or 1)
    qty = price / main.values[0]
    one = next((u for u in ups if u is not main and u.unit == main.unit), None)
    regular = facts.regular or struck
    if main.weak and not (one and regular and abs(regular / one.values[0] / qty - 1) < 0.02):
        return None
    # Grosze w cenie za litr są zaokrąglone: 5,49 zł przy 2,75 zł/l to 2 l, a nie 1,995 l
    nice = next((n for step in (0.5, 0.1, 0.05, 0.01) for n in [round(qty / step) * step] if n and abs(n / qty - 1) < 0.004),
                round(qty / 0.005) * 0.005)
    return (main.unit, round(nice, 3)) if 0.01 <= qty <= 10 and nice and abs(nice - qty) <= max(0.02 * qty, 0.0026) else None


def percent_matches(price: float, regular: Optional[float], percent: Optional[int]) -> bool:
    if not regular or not percent or price >= regular:
        return False
    # Gazetki obcinają albo zaokrąglają procent; przy cenach poniżej złotówki grosz to więcej niż 1%
    return abs(1 - price / regular - percent / 100) <= 0.0105 + 0.004 / regular


def _close(a: float, b: float) -> bool:
    # Cena jednostkowa jest zaokrąglona do grosza, więc przy tanich rzeczach liczymy grosze, nie procenty
    return abs(a - b) <= max(0.015, 0.02 * b)


def digit_variants(price: float) -> List[float]:
    """Ceny, które OCR mógł przeczytać jako `price`: jedna cyfra zamieniona na podobną."""
    s = f"{price:.2f}"
    return [float(s[:i] + CONFUSED[c] + s[i + 1:]) for i, c in enumerate(s) if c in CONFUSED]


def _line_end(text: str, pos: int) -> int:
    """Koniec linii z ceną regularną; przecinek na końcu znaczy, że zdanie trwa w następnej ("24,99/opak.,")."""
    end = text.find("\n", pos)
    if end < 0:
        return len(text)
    if text[:end].rstrip().endswith((",", "/", "=")):
        nxt = text.find("\n", end + 1)
        return len(text) if nxt < 0 else nxt
    return end


def _label_rank(label: str) -> int:
    """Cena regularna albo poza promocją (2) jest ważniejsza niż "cena przed obniżką" (1), a ta niż najniższa z 30 dni (0)."""
    return 0 if _LOWEST_RE.match(label) else 2 if re.match(r"poza|re[gq]u", label) else 1


def parse_facts(lines: Sequence[str], size_hint: Optional[Tuple[str, float]] = None, by_weight: bool = False,
                loose_goods: bool = False) -> PriceFacts:
    """Fakty z linii opisu w kolejności czytania. size_hint: gramatura z nazwy (gdy jest, liczy się tylko ona)."""
    text = fold("\n".join(lines))
    facts = PriceFacts(by_weight=by_weight, loose_goods=loose_goods)
    facts.maybe_drained = bool(re.search(r"\bcena jedn", text))
    zones: List[Tuple[int, int]] = []

    labels = list(_LABEL_RE.finditer(text))
    found = []                   # (waga etykiety, jednostka albo None, cena)
    for k, m in enumerate(labels):
        limit = min(m.end() + 75, labels[k + 1].start() if k + 1 < len(labels) else len(text))
        region = text[m.end():limit]
        stop = _LABEL_STOP_RE.search(region)
        region = region[:stop.start()] if stop else region
        price = re.search(_NUM, region)
        if not price:
            continue
        rank = _label_rank(m.group(0))
        if k and not re.search(_NUM, text[labels[k - 1].end():m.start()]):
            rank = max(rank, _label_rank(labels[k - 1].group(0)))       # "Najniższa cena…/ cena poza promocją: 17,99"
        value = _num(price.group(0))
        before = re.search(rf"({_QTY})\s*{_UNIT}\s*=\s*$", region[:price.start()])
        after = re.match(rf"\s*(?:-\s*{_NUM})?\s*z?[l1t]?[\s*]*/\s*(100)?\s*{_UNIT}", region[price.end():])
        if before and _num(before.group(1)) > 0:
            found.append((rank, *_to_base(value, _num(before.group(1)), before.group(2))))
        elif after:
            found.append((rank, *_to_base(value, float(after.group(1) or 1), after.group(2))))
        else:
            found.append((rank, None, value))
            also = re.match(rf"\s*z?[l1t]?\s*;\s*({_NUM})\s*z?[l1t]?\s*/\s*(100)?\s*{_UNIT}", text[m.end() + price.end():])
            if also and _num(also.group(1)) > 0:
                unit, per = _to_base(_num(also.group(1)), float(also.group(2) or 1), also.group(3))
                nice = round(value / per, 2)
                if unit != "szt" and nice and abs(value / per / nice - 1) < 0.004:
                    facts.implied = (unit, nice)
        zones.append((m.start(), _line_end(text, m.end() + price.end())))

    # Żabka: duża cena jest już po rabacie za butelki, a "Cena bez ekorabatu: 4,49 zł; 8,98 zł/l" to cena bez ich zwrotu
    for m in re.finditer(rf"bez ekorabat\w*\W*({_NUM})", text):
        zones.append((m.start(), _line_end(text, m.end())))
        facts.without_return = _num(m.group(1))

    def current(pos: int) -> bool:
        return not any(a <= pos < b for a, b in zones)

    # Wyrażenia z ceną jednostkową zasłaniamy, żeby "100 g - 2,50" nie było gramaturą
    masked = list(text)

    def add(m, unit: str, values: Sequence[Optional[float]], weak: bool = False):
        masked[m.start():m.end()] = " " * (m.end() - m.start())
        values = tuple(v for v in values if v and v > 0)
        if not values or not current(m.start()):
            return
        line_start = text.rfind("\n", 0, m.start()) + 1
        buy = _BUY_BEFORE_RE.search(text[max(line_start, m.start() - 45):m.start()]) or _BUY_AFTER_RE.match(
            text[m.end():m.end() + 40])
        facts.unit_prices.append(UnitPrice(unit, values, int(buy.group(1)) if buy else None, weak))

    for m in _QTY_EQ_RE.finditer(text):
        qty = _num(m.group(1))
        if qty > 0:
            unit, v1 = _to_base(_num(m.group(3)), qty, m.group(2))
            add(m, unit, (v1, _to_base(_num(m.group(4)), qty, m.group(2))[1] if m.group(4) else None))
    for m in _PER_UNIT_RE.finditer("".join(masked)):
        per = float(m.group(3) or 1)
        unit, v1 = _to_base(_num(m.group(1)), per, m.group(4))
        add(m, unit, (v1, _to_base(_num(m.group(2)), per, m.group(4))[1] if m.group(2) else None))
    if size_hint and size_hint[0] in ("kg", "l"):
        for m in _PER_CUT_RE.finditer("".join(masked)):
            add(m, size_hint[0], (_num(m.group(1)),), weak=True)
    for m in _QTY_DASH_RE.finditer("".join(masked)):
        qty = _num(m.group(1))
        if qty > 0:
            unit, v1 = _to_base(_num(m.group(3)), qty, m.group(2))
            add(m, unit, (v1,), weak=True)
    for m in _PER_SZT_RE.finditer("".join(masked)):
        add(m, "szt", (_num(m.group(1)), _num(m.group(2)) if m.group(2) else None))

    rest = "".join(masked)
    if size_hint:
        facts.sizes = [size_hint]
        m = _SIZE_RANGE_RE.search(rest)          # "270-280 g" — z nazwy znamy tylko jeden koniec
        if m and size_hint[0] in ("kg", "l"):
            ends = [_size(m.group(i), m.group(3)) for i in (1, 2)]
            if any(e == size_hint for e in ends):
                facts.sizes = ends
        packs = _PACK_RANGE_RE.search(rest)       # "8 t. x 15 g - 10 t. x 16,5 g"
        if packs:
            ends = [_size(packs.group(i + 1), packs.group(i + 2), int(packs.group(i))) for i in (1, 4)]
            if size_hint in ends:
                facts.sizes = ends
        if "odsacz" in text:                     # "słoik 190 g (1 kg = 199,92), masa po odsączeniu 125 g"
            facts.sizes += [s for s in (_size(m.group(2), m.group(3)) for m in _SIZE_ONE_RE.finditer(rest))
                            if s[1] > 0 and s not in facts.sizes]
    else:
        for m in _SIZE_ONE_RE.finditer(rest):
            size = _size(m.group(2), m.group(3), int(m.group(1) or 1))
            if size[1] > 0 and size not in facts.sizes:
                facts.sizes.append(size)

    size = facts.sizes[0] if len(facts.sizes) == 1 else None
    for want in (2, 1, 0):
        for rank, unit, value in found:
            if rank != want:
                continue
            if unit is None:
                pack = value
            elif size and size[0] == unit:
                pack = value * size[1]               # 7,99 zł/kg × 1,5 kg = 11,985, czyli 11,99
                pack = round(pack + 0.005 if round(pack * 100 + 0.5) % 10 == 9 else pack, 2)
            else:
                facts.regular_unit = facts.regular_unit or value
                if rank == 0:
                    facts.lowest_unit = facts.lowest_unit or value
                continue
            if rank == 0:
                facts.lowest = facts.lowest or pack
            else:
                facts.regular = facts.regular or pack
                facts.regulars.append(pack)
    m = _SINGLE_RE.search(text)
    if m:
        facts.single = _num(m.group(1))
    m = _FROM_RE.search(text)
    if m and _num(m.group(1)) < _num(m.group(2)):
        facts.lowest_variant = _num(m.group(1))
    m = _PERCENT_RE.search(text)
    if m:
        facts.percent = int(m.group(1))
    return facts


def _size(qty: str, unit: str, mult: int = 1) -> Tuple[str, float]:
    base, per = _to_base(1.0, 1.0, unit)
    return base, _num(qty) * mult / (1000 if unit in ("g", "ml") else 1)
