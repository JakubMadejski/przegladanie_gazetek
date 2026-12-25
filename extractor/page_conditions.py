"""Warunki, które nie stoją przy cenie: nagłówek strony, drobny druk pod kuponami i pasek z punktami pod produktem.

Stokrotka: "Z aplikacją NASZA STOKROTKA jeszcze taniej!" nad całą stroną i "20 PŁATKÓW" pod cukrem za 0,99.
Bez nich plan poleca cenę, której przy kasie nie ma.
"""
import re
import statistics
from typing import Dict, List, Optional, Sequence, Tuple

from .ocr import OcrLine, OcrPage
from .price_facts import fold

# Punkty programów lojalnościowych: początek słowa (OCR gubi ogonki) → zapis w warunku
_POINTS = {"platk": "Płatków", "frikas": "frikasów", "punkt": "punktów", "pkt": "punktów", "znaczk": "znaczków", "naklej": "naklejek"}
_AMOUNT = r"([1-9tl|i]?\d{2,4})\s?(platk|frikas|punkt|pkt|znaczk|naklej)\w*"      # "T120" to 1120
_BAR_RE = re.compile(rf"\W*{_AMOUNT}\W*")
_PRICE_IN_POINTS_RE = re.compile(rf"cena za {_AMOUNT}")
# Reklama aplikacji ("Nie masz aplikacji?", "pobierz aplikację", "szczegóły w aplikacji") to nie warunek
_HEADER_RE = re.compile(r"\W*(?:tylko |cen[ay] |ceny? tylko )?z (?:nasza |nowa )?(?:aplikacj[aei]|kart[ae]|zappk[ae])\b(?!.*duzej rodziny)")
_MEMBERS_RE = re.compile(r"(.{0,4})akcja \w*acznie dla uczestnikow programu lojaln")
_MIN_SPEND_RE = re.compile(r"(?:dobierz do zakupow|przy zakupach) (?:za|od|powyzej) (?:min\w*\.?\s?)?(\d{1,3}) ?z[l1t]")


def _points(m: "re.Match") -> str:
    amount = re.sub(r"^[tl|i]", "1", m.group(1))
    return f"za {amount} {_POINTS[m.group(2)]}"


def points_in_price(text: str) -> Optional[str]:
    """"CENA ZA 280 FRIKASÓW" na metce → "za 280 frikasów"."""
    m = _PRICE_IN_POINTS_RE.search(fold(text))
    return _points(m) if m else None


def page_conditions(page: OcrPage, app: str) -> List[str]:
    """Warunki wszystkich ofert strony. app: jak nazywa się aplikacja sklepu ("z aplikacją Nasza Stokrotka")."""
    heights = [l.h for l in page.lines if len(l.text) > 3]
    if not heights:
        return []
    median_h = statistics.median(heights)
    out = []
    # Szeroki napis u góry; samo "z aplikacją" nad ceną to odznaka jednego kafelka
    header = any(_HEADER_RE.match(fold(l.text)) and l.h >= 1.5 * median_h and l.w >= 0.35 * page.width and l.y2 < 0.2 * page.height
                 for l in page.lines)
    # Żabka: zdanie w stopce. Z gwiazdkami ("*** Akcja wyłącznie…") dotyczy tylko cen z takim samym odnośnikiem
    print_text = " ".join(fold(l.text) for l in sorted(page.lines, key=lambda l: (round(l.cy / median_h), l.x)) if l.y > 0.7 * page.height)
    members = any("*" not in m.group(1) for m in _MEMBERS_RE.finditer(print_text))
    if header or members:
        out.append(app)
    for l in page.lines:
        m = _MIN_SPEND_RE.search(fold(l.text))
        if m and l.h >= 1.5 * median_h:
            out.append(f"przy zakupach za min. {m.group(1)} zł")
            break
    return out


def is_points_bar(line: OcrLine) -> bool:
    return bool(_BAR_RE.fullmatch(fold(line.text)))


def points_bars(page: OcrPage, tiles: Dict[int, Sequence[Tuple[int, int, int, int]]]) -> Dict[int, str]:
    """Pasek "20 PŁATKÓW" → kafelek: najbliższy w tej samej kolumnie. tiles: prostokąty nazw i cen."""
    out: Dict[int, Tuple[float, str]] = {}
    for l in page.lines:
        m = _BAR_RE.fullmatch(fold(l.text))
        if not m:
            continue
        near = [(_gap(l, box), key) for key, boxes in tiles.items() for box in boxes if l.x < box[2] and l.x2 > box[0]]
        if not near:
            continue
        gap, key = min(near)
        if gap < 0.1 * page.height and (key not in out or gap < out[key][0]):
            out[key] = (gap, _points(m))
    return {k: text for k, (_, text) in out.items()}


def _gap(l: OcrLine, box: Tuple[int, int, int, int]) -> float:
    return max(l.y - box[3], box[1] - l.y2, 0)
