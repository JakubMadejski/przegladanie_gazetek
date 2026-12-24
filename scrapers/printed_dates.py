"""Daty ważności wydrukowane na stronach gazetek (z OCR).

Data ważności decyduje, czy oferta trafi do planu zakupów, a gazetka rzadko ma jedną: Biedronka i Aldi podają
tylko początek, Stokrotka drukuje "hity cenowe" ważne dwa dni w gazetce na cały tydzień.
"""
import re
from collections import Counter
from datetime import date
from math import hypot
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple

from extractor.leaflet_parser import page_date_range
from extractor.normalizer import strip_accents
from extractor.ocr import OcrLine, OcrPage
from models import Leaflet, StoreName

Dates = Tuple[date, date]

# Źródło nie podaje końca ważności — valid_to gazetki to tylko nasze założenie (tydzień)
GUESSED_VALIDITY = {StoreName.BIEDRONKA, StoreName.ALDI}
# Daty sekcji i pojedynczych kafelków zamiast jednej na stronę
SECTION_DATES = {StoreName.STOKROTKA}

# "OFERTA OD 22.12 DO 23.12", "Od poniedziałku 21.12 do środy 23.12"
FROM_TO_RE = re.compile(r"\bod (?:[a-z]+ )?(\d{1,2}\.\d{2})\S* do (?:[a-z]+ )?(\d{1,2}\.\d{2})")
FROM_RE = re.compile(r"\bod [a-z]+,? \d{1,2}\.\d{2}")

# "21-23.12" (skrócony zapis bez miesiąca na początku), "29.12-4.01", "21.12.2026 - 4.01.2027"
RANGE_RE = re.compile(r"(?<![\d.,])(\d{1,2})(?:\.(\d{2}))?(?:\.\d{4})?\s*[-–]\s*(\d{1,2})\.(\d{2})(?![\d,])")
DAY_RE = re.compile(r"(?<![\d.,-])(\d{1,2})\.(\d{2})(?![\d,])")
# Nagłówek sekcji: "Od poniedziałku do środy • 21-23.12", "Tylko w poniedziałek • 28.12", "Oferta ważna w dniach …"
HEADER_RE = re.compile(r"\bod \w+ do \w+|\btylko w (pon|wto|sro|czw|pia|sob|nie)|\boferta (wazna )?w dni")
# Plakietka na kafelku: "TYLKO W DNIACH" / "21-23.12" w dwóch liniach
BADGE_RE = re.compile(r"^tylko w dni")   # OCR czyta też "TYLKO W DNIACI-"


class DateMark(NamedTuple):
    x: float            # środek napisu (ułamki strony)
    y: float
    header: bool        # nagłówek sekcji (dotyczy ofert poniżej) czy plakietka na jednym kafelku
    valid_from: date
    valid_to: date


def _parse_marked_dates(text: str, ref: date) -> Optional[Dates]:
    def make(day: str, month: str) -> date:
        m = int(month)
        year = ref.year + (1 if ref.month - m > 6 else -1 if m - ref.month > 6 else 0)
        return date(year, m, int(day))

    try:
        r = RANGE_RE.search(text)
        if r:
            start, end = make(r[1], r[2] or r[4]), make(r[3], r[4])
        else:
            d = DAY_RE.search(text)
            if not d:
                return None
            start = end = make(d[1], d[2])
    except ValueError:
        return None
    return (start, end) if 0 <= (end - start).days <= 45 else None


def date_marks(page: OcrPage, ref: date) -> List[DateMark]:
    marks = []
    for line in page.lines:
        text = strip_accents(line.text)
        header, badge = HEADER_RE.search(text), BADGE_RE.search(text)
        if not header and not badge:
            continue
        dates, at = _parse_marked_dates(line.text, ref), line
        if not dates:
            at = _line_below(page, line)
            dates = _parse_marked_dates(at.text, ref) if at else None
        if dates:
            marks.append(DateMark(at.cx / page.width, at.cy / page.height, bool(header and not badge), *dates))
    return marks


def _line_below(page: OcrPage, line: OcrLine) -> Optional[OcrLine]:
    near = [l for l in page.lines if l is not line and 0 < l.cy - line.cy < 3 * max(line.h, l.h)
            and abs(l.cx - line.cx) < max(line.w, l.w)]
    return min(near, key=lambda l: l.cy - line.cy) if near else None


def page_dates(page: OcrPage, leaflet: Leaflet) -> Optional[Dates]:
    """Ważność ofert z tej strony (None = strona jej nie podaje)."""
    ref = leaflet.valid_from or date.today()
    if leaflet.store in SECTION_DATES:
        headers = sorted((m for m in date_marks(page, ref) if m.header), key=lambda m: m.y)
        return (headers[0].valid_from, headers[0].valid_to) if headers else None
    dates = page_date_range(page, ref=ref)
    if dates or leaflet.store not in GUESSED_VALIDITY:
        return dates
    texts = [strip_accents(l.text) for l in page.lines]
    ranges = [d for t in texts for m in FROM_TO_RE.finditer(t) if (d := _parse_marked_dates(f"{m[1]}-{m[2]}", ref))]
    if ranges:
        return typical_dates(ranges)
    if leaflet.valid_from and leaflet.valid_to and any(FROM_RE.search(t) for t in texts):
        return leaflet.valid_from, leaflet.valid_to   # "od poniedziałku 21.12" bez końca: do wyczerpania zapasów
    return None


def typical_dates(ranges: Iterable[Optional[Dates]]) -> Optional[Dates]:
    """Najczęstszy zakres dat — dla stron bez daty (okładka) w gazetkach, których końca nie znamy."""
    counts = Counter(r for r in ranges if r)
    return max(counts, key=lambda r: (counts[r], r[1])) if counts else None


def apply_section_dates(page: OcrPage, offers: List[Dict], ref: Optional[date]) -> None:
    """Oferty dostają daty swojej sekcji albo plakietki: cała gazetka jest do 28.12, ale "hity cenowe" do 23.12."""
    marks = date_marks(page, ref or date.today())
    headers = sorted((m for m in marks if m.header), key=lambda m: m.y)
    placed = []
    for o in offers:
        if not o.get("box"):
            continue
        x, y, w, h = (float(v) for v in o["box"].split(","))
        placed.append((o, x, y, w, h))
        above = [m for m in headers if m.y <= y + h / 2]
        if above:
            o["valid_from"], o["valid_to"] = above[-1].valid_from, above[-1].valid_to
    for m in marks:
        if m.header or not placed:
            continue

        def gap(item) -> Tuple[float, float]:
            """(odległość od brzegu oferty, a gdy plakietka leży na kilku — od środka)."""
            _, x, y, w, h = item
            dx = max(x - m.x, 0, m.x - (x + w))
            dy = max(y - m.y, 0, m.y - (y + h))
            return hypot(dx, dy), hypot(x + w / 2 - m.x, y + h / 2 - m.y)

        nearest = min(placed, key=gap)
        if gap(nearest)[0] < 0.2:
            nearest[0]["valid_from"], nearest[0]["valid_to"] = m.valid_from, m.valid_to
