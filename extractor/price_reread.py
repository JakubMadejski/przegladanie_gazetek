"""Drugi odczyt ceny z powiększonego wycinka strony.

Ceny w gazetkach mają grosze w ozdobnym indeksie górnym, a Vision czyta je na całej stronie źle: "829" zamiast 8,99,
"6°9" zamiast 6,99, "82" zamiast 8,99. Czytamy cenę jeszcze raz w całości i osobno same grosze. Zgodne odczyty
wygrywają; gdy każdy mówi co innego, cena zostaje niepewna i musi ją potwierdzić opis produktu.
"""
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence

from .ocr import OcrLine

_COMPLETE_RE = re.compile(r"\D{0,2}(\d{1,3})\s?[,.°º'’`ª-]?\s?(\d{2})\D{0,3}")
# Złotówki i zniekształcone grosze: "6°9", "5º2*", "12ºº", "6 70*", "82", "O79*"
_BROKEN_RE = re.compile(r"\D?([O\d]{1,2}?)[\s,]?(?:[°º'’`ª]{1,2}\d?|\d|\s\d{2})\W{0,3}")
# Szerokość do wysokości ceny: poniżej progu złotówki mają jedną cyfrę, powyżej dwie. Policzone z cen potwierdzonych
# rachunkiem — kroje cyfr są różne w różnych sklepach (w Lidlu przedziały się nakładają, więc go tu nie ma)
_TWO_DIGITS_FROM = {"Aldi": 1.52, "Biedronka": 1.78, "POLOmarket": 1.46, "Stokrotka": 1.85, "Żabka": 1.90}
# Jedynka z daszkiem: Vision czyta ją raz jako 1, raz jako 7, a prawdziwą siódemkę zawsze jako 7 (sprawdzone na 19 cenach;
# w Dino jest odwrotnie)
_FLAGGED_ONE = {"POLOmarket", "Stokrotka"}
Region = Callable[..., List[OcrLine]]


@dataclass
class Reading:
    value: Optional[float]                 # None = żaden odczyt nie dał pełnej ceny
    others: List[float] = field(default_factory=list)
    sure: bool = False                     # co najmniej dwa niezależne odczyty zgodne
    tried: bool = False                    # drugi odczyt coś zwrócił (bez obrazu albo Vision nie ma czego porównać)


def broken_price(text: str) -> Optional[str]:
    """Złotówki z ceny, w której OCR zgubił grosze; None, gdy to nie wygląda na cenę."""
    m = _BROKEN_RE.fullmatch(text.strip())
    return m.group(1).replace("O", "0") if m else None


def typical_cents(cents: str) -> bool:
    return cents[-1] in "059" or cents in ("98", "97", "96", "88")


def _complete(text: str) -> Optional[float]:
    m = _COMPLETE_RE.fullmatch(text.strip())
    return round(int(m.group(1)) + int(m.group(2)) / 100, 2) if m and typical_cents(m.group(2)) else None


def _whole(lines: Sequence[OcrLine]) -> Optional[float]:
    """Cena z wycinka: jedna linia "8.99" albo złotówki i grosze osobno ("4", "80*")."""
    if not lines:
        return None
    big = max(l.h for l in lines)
    top = [l for l in lines if l.h > 0.4 * big]
    for l in top:
        value = _complete(l.text)
        if value and l.h > 0.6 * big:
            return value
    for a in top:
        for b in lines:
            zl, gr = re.fullmatch(r"\D?(\d{1,2})\D?", a.text.strip()), re.fullmatch(r"\D?(\d{2})\W{0,3}", b.text.strip())
            if a is not b and zl and gr and typical_cents(gr.group(1)) and b.x > a.x + 0.4 * a.w and b.cy < a.cy + 0.2 * a.h:
                return round(int(zl.group(1)) + int(gr.group(1)) / 100, 2)
    return None


def _zlotys(text: str) -> List[str]:
    """Możliwe złotówki z pierwszego odczytu: "829" → 8, ale "122" to 1,22 albo 12,9⁹ z jedną zgubioną cyfrą groszy."""
    broken = broken_price(text)
    digits = re.sub(r"\D", "", text)
    if broken and re.search(r"\d\D\d", text):
        return [broken]                  # "18°9": znak rozdziela złotówki od groszy
    if len(digits) == 3:
        return [digits[:1], digits[:2]]
    return [broken] if broken else [digits[:-2]] if len(digits) > 3 else []


def fits_width(value: float, line: OcrLine, store: str) -> bool:
    """Czy liczba cyfr zgadza się z szerokością napisu ("199" odczytane z szerokiego "12⁹⁹" się nie zgadza)."""
    limit = _TWO_DIGITS_FROM.get(store)
    ratio = line.w / max(1, line.h)
    if not limit or abs(ratio - limit) < 0.08 or not re.fullmatch(r"[\dO][\d°º'’`ª]+\*?", line.text.strip()):
        return True
    return (value >= 10) == (ratio > limit)


def reread_price(path, line: OcrLine, first: Optional[float], region: Region, store: str = "") -> Reading:
    """first: cena z pierwszego odczytu (None, gdy grosze są zniekształcone)."""
    def crop(x1: float, x2: float, y1: float, y2: float, scale: int) -> List[OcrLine]:
        box = (max(0, int(line.x + x1 * line.w)), max(0, int(line.y + y1 * line.h)),
               int(line.x + x2 * line.w), int(line.y + y2 * line.h))
        try:
            return region(path, box, scale)
        except Exception:                  # wycinek to tylko pomoc; bez niego zostaje pierwszy odczyt
            return []

    # Skala 2 czyta całą cenę najpewniej (przy większej Vision gubi złotówki), a drobne grosze wolą 5
    second = _whole(crop(-0.12, 1.15, -0.1, 1.1, 2))
    part = crop(0.42, 1.12, -0.1, 0.62, 5)
    m = next((m for l in sorted(part, key=lambda l: -l.h) for m in [re.search(r"(\d{2})\W{0,3}$", l.text)] if m), None)
    cents = m.group(1) if m and typical_cents(m.group(1)) else None        # same grosze czyta najpewniej
    votes: Counter = Counter()

    def vote(value: float, weight: float = 1) -> None:
        if not fits_width(value, line, store):
            return
        own = f"{value:.2f}"[-2:]
        # Grosze ",29" i ",22" to zwykle źle odczytane ",99"; inne typowe końcówki są warte tyle samo co wycinek
        if cents and own != cents and typical_cents(own) and own != "29" and weight == 1:
            votes[value] += 1
        votes[int(value) + int(cents) / 100 if cents else value] += weight

    if first is not None:
        vote(first)
    if second is not None:
        vote(second)
    for k, zl in enumerate(_zlotys(line.text)):
        if first is None or int(zl) != int(first):
            vote(int(zl) + 0.99, 1 if cents and (k == 0 or first is None or not typical_cents(f"{first:.2f}"[-2:])
                                                or not fits_width(first, line, store)) else 0.4)
    if len([v for v in votes if votes[v] >= 1]) > 1:
        third = _whole(crop(-0.12, 1.15, -0.1, 1.1, 3))               # dwa odczyty się różnią: rozstrzyga trzeci
        if third is not None:
            vote(third)
    tried = second is not None or cents is not None
    if not votes:
        return Reading(None, tried=tried)
    votes = Counter({round(v, 2): n for v, n in votes.items()})
    ranked = sorted(votes, key=lambda v: (-votes[v], f"{v:.2f}"[-2:] != cents, v != first))
    best = ranked[0]
    alone = len([v for v in votes if votes[v] >= 1]) == 1
    if cents:
        sure = alone or votes[best] >= 2 and votes[best] > votes[ranked[1]]
    else:                                  # bez wycinka z groszami "29" i "22" to zwykle źle odczytane "99"
        sure = votes[best] >= 2 and round(best * 100) % 100 not in (22, 29)
    others = ranked[1:] + [round(v, 2) for v in (first, second) if v is not None and round(v, 2) not in ranked]
    if store in _FLAGGED_ONE and "7" in str(int(best)):
        ones = [v for v in (first, second, *(_whole(crop(-0.12, 1.15, -0.1, 1.1, scale)) for scale in (4, 5)))
                if v is not None and _one_for_seven(v, best)]
        if ones:
            others = [v for v in others if round(v, 2) != round(ones[0], 2)] + ([best] if len(ones) == 1 else [])
            best, sure = round(int(ones[0]) + best % 1, 2), sure or len(ones) > 1
    return Reading(best, others, sure, tried)


def _one_for_seven(a: float, b: float) -> bool:
    """Czy złotówki różnią się tylko jedynką w miejscu siódemki: 1,99 i 7,99, 11,99 i 17,99."""
    x, y = str(int(a)), str(int(b))
    return len(x) == len(y) and x != y and all(p == q or (p, q) == ("1", "7") for p, q in zip(x, y))
