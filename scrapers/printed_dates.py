"""Ważność ofert z dat wydrukowanych na stronach gazetki.

Same daty czyta i przypisuje do miejsc na stronie extractor.leaflet_dates; tu jest tylko to, co zależy od źródła:
które sklepy nie podają końca ważności i co wtedy przyjąć.
"""
from collections import Counter
from datetime import date
from typing import Iterable, Optional, Tuple

from extractor.leaflet_dates import DateRange, PageDates
from extractor.ocr import OcrPage
from models import Leaflet, StoreName

Dates = Tuple[date, date]

# Źródło nie podaje końca ważności — valid_to gazetki to tylko nasze założenie (tydzień)
GUESSED_VALIDITY = {StoreName.BIEDRONKA, StoreName.ALDI}


def dates_on(page: OcrPage, leaflet: Leaflet) -> PageDates:
    return PageDates(page, ref=leaflet.valid_from or date.today(), not_before=leaflet.valid_from)


def page_dates(page: OcrPage, leaflet: Leaflet) -> Optional[Dates]:
    """Jeden termin całej strony; None, gdy strona go nie podaje albo ma ich kilka (wtedy dates_on(...).at(miejsce))."""
    dates = dates_on(page, leaflet)
    if dates.page_range:
        return dates.page_range
    ranges = {(b.start, b.end) for b in dates.sections}
    return complete(ranges.pop(), leaflet) if len(ranges) == 1 else None


def complete(dates: DateRange, leaflet: Leaflet) -> Optional[Dates]:
    """Uzupełnia brakujący koniec z gazetki; None = to miejsce na stronie nie podaje żadnej daty."""
    start, end = dates
    if not start and not end:
        return None
    # "od poniedziałku 21.12" bez końca (Aldi): do wyczerpania zapasów, czyli przez całą gazetkę
    start, end = start or leaflet.valid_from, end or leaflet.valid_to
    return (start, end) if start and end and start <= end else None


def typical_dates(ranges: Iterable[Optional[Dates]]) -> Optional[Dates]:
    """Najczęstszy zakres dat — dla stron bez daty (okładka) w gazetkach, których końca nie znamy."""
    counts = Counter(r for r in ranges if r)
    return max(counts, key=lambda r: (counts[r], r[1])) if counts else None
