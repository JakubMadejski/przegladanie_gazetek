"""Daty ważności wydrukowane na stronie gazetki i przypisanie ich do kafelków z ofertami.

Na jednej stronie bywa kilka terminów: baner działu ("Tylko w poniedziałek • 21.12"), naklejka na
kafelku ("OFERTA OD 22.12 DO 23.12") i stopka z datą całej gazetki. Oferta dostaje datę najbliższą
sobie: z naklejki, potem z banera nad nią, potem z całej strony.
"""
import re
from dataclasses import dataclass
from datetime import date
from typing import Dict, List, Optional, Sequence, Tuple

from .normalizer import strip_accents
from .ocr import OcrLine, OcrPage

# "16.12-19.12", także ze skrótem dnia po myślniku: "pon. 21.12 – śr. 23.12" (Aldi)
DATE_RANGE_RE = re.compile(r"(?<![\d,])(\d{1,2})\.(\d{2})(?:\.(\d{4}))?\s*[-–]\s*(?:[a-ząćęłńóśźż]{2,5}\.?\s*)?(\d{1,2})\.(\d{2})(?:\.(\d{4}))?(?![\d,])", re.I)

# Dalej wzorce na tekście bez polskich znaków, małymi literami
_D = r"(?<![\d.,])(\d{1,2})\.(\d{2})(?!\d)(?:\.?\s?(\d{4})\b(?:\s?r\b\.?)?)?\.?"
_DAY = r"(?:poniedz\w*|wtor\w*|srod\w*|czwart\w*|piat\w*|sobo\w*|niedziel\w*|pon|wt|sr|czw|pt|sob|ndz|nd)\b\.?"
_GAP = rf"[\s,()•*:]*(?:{_DAY}[\s,()•*:]*)?"
_FULL_RE = re.compile(rf"{_D}{_GAP}(?:[-–]|do(?:\s+dnia)?\b){_GAP}{_D}")
# "21-23.12", "(28-31.12)", "19-23.12.2026"
_SHORT_RE = re.compile(r"(?<![\d.,])(\d{1,2})\s?[-–]\s?(\d{1,2})\.(\d{2})(?!\d)(?:\.(\d{4})\b)?")
# "21, 22 i 23.12"
_LIST_RE = re.compile(r"(?<![\d.,])(\d{1,2})(?:,\s?\d{1,2})*\s+i\s+(\d{1,2})\.(\d{2})(?!\d)(?:\.(\d{4})\b)?")
# "w środę 16.12,23.12" — dwa osobne dni, nie zakres
_TWO_DAYS_RE = re.compile(rf"\d{{1,2}}\.\d{{2}}\.?\s*(?:,|oraz|i)\s*(\d{{1,2}})\.(\d{{2}})(?!\d)(?:\.(\d{{4}})\b)?")
_FROM_RE = re.compile(rf"\bo[da]\b(?:\s+dnia)?{_GAP}{_D}")           # "Oa pon., 21.12" — OCR myli "d" z "a"
_TO_RE = re.compile(rf"\bdo\b(?:\s+dnia)?{_GAP}{_D}")
_ONLY_RE = re.compile(rf"\btylko\b(?:\s+(?:w|we|dnia|w dniu))?{_GAP}{_D}")
_ON_DAY_RE = re.compile(rf"(?:^|\bw\s|\bwe\s){_GAP}{_DAY}[\s,()•*:]*{_D}")
_BARE_RE = re.compile(rf"^\W*{_D}\W*$")
# Połowa daty: druga jest w linii pod spodem ("Tylko we wt.," / "22.12")
_HALF_RE = re.compile(rf"^\W*(?:tylko|od|do|oferta|w dniach|tylko w dnia\w*[-!]?|(?:tylko\s+|od\s+)?(?:w\s+|we\s+)?{_DAY})[\s,.:]*$")
# Daty, które nie mówią, kiedy obowiązuje cena: zakupy porównawcze, konkursy, godziny otwarcia, regulaminy.
_NOT_VALIDITY_RE = re.compile(
    r"zakupy|przeprowadz|porown|wedlug stanu|stan na|regulamin|kupon wazny|loteri|konkurs|zamkni|nieczynn|otwar"
    r"|\d:\d\d|sprawdz|w okresie|laczn|program|artykul|akcji promocyjnych|karty|kart zabka|gratis\*?.? obowiazuje|do jej wycofania")
# "100 g - 2.12 zł", "1 kg = 58.12"
_PRICE_TAIL_RE = re.compile(r"\d\.\d{2}\s*(?:z[l1t]|/|%)|=")

SECTION_H = 0.019        # wysokość linii (ułamek strony), od której napis z datą to baner działu, nie naklejka
MAX_DAYS = 70


@dataclass
class DateBanner:
    start: Optional[date]
    end: Optional[date]
    lines: List[OcrLine]
    kind: str = "sticker"            # "sticker" (jeden kafelek) | "section" (wszystko pod spodem) | "page" (stopka)

    @property
    def x(self) -> int:
        return min(l.x for l in self.lines)

    @property
    def x2(self) -> int:
        return max(l.x2 for l in self.lines)

    @property
    def y(self) -> int:
        return min(l.y for l in self.lines)

    @property
    def y2(self) -> int:
        return max(l.y2 for l in self.lines)

    @property
    def cx(self) -> float:
        return (self.x + self.x2) / 2

    @property
    def cy(self) -> float:
        return (self.y + self.y2) / 2

    @property
    def full(self) -> bool:
        return self.start is not None and self.end is not None


DateRange = Tuple[Optional[date], Optional[date]]


# OCR zwraca czasem cyrylicę zamiast identycznie wyglądających liter ("PІATЕК")
_HOMOGLYPHS = str.maketrans("АВЕІКМНОРСТХУаеіорсху", "ABEIKMHOPCTXYaeiopcxy")
_WEEKDAY_ONLY_RE = re.compile(rf"^\W*{_DAY}[\s,•*:]*{_D}\W*$")
_SHORT_DAY_RE = re.compile(r"\b(?:pon|wt|sr|czw|pt|sob|ndz|nd)\b")
_OPENING_HOURS_RE = re.compile(r"otwar|godz|\d:\d\d")


def _norm(text: str) -> str:
    return strip_accents(text.translate(_HOMOGLYPHS)).replace("–", "-").replace("—", "-")


def _make_date(day: int, month: int, year: Optional[int], ref: date) -> Optional[date]:
    if year is None:
        year = ref.year
        # Gazetka z grudnia sięgająca stycznia (lub odwrotnie)
        if month - ref.month > 6:
            year -= 1
        elif ref.month - month > 6:
            year += 1
    if 32 <= day <= 59 and day // 10 == 5:
        day -= 20                    # "29-51.12" to 31.12: OCR myli 3 z 5
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _int(s: Optional[str]) -> Optional[int]:
    return int(s) if s else None


def parse_dates(text: str, ref: date) -> Optional[DateRange]:
    """Daty ważności z jednej linii: (od, do), z None tam, gdzie gazetka podaje tylko jeden koniec."""
    n = _norm(text)
    if _NOT_VALIDITY_RE.search(n) or _PRICE_TAIL_RE.search(n):
        return None

    def check(start, end) -> Optional[DateRange]:
        return (start, end) if start and end and 0 <= (end - start).days <= MAX_DAYS else None

    m = _FULL_RE.search(n)
    if m:
        d1, m1, y1, d2, m2, y2 = (_int(g) for g in m.groups())
        end = _make_date(d2, m2, y2, ref)
        start = _make_date(d1, m1, y1, end or ref)
        found = check(start, end)
        if found:
            return found
    m = _SHORT_RE.search(n) or _LIST_RE.search(n)
    if m:
        d1, d2, mon, year = (_int(g) for g in m.groups())
        end = _make_date(d2, mon, year, ref)
        found = check(_make_date(d1, mon, year, ref), end)
        if found:
            return found
    m = _TWO_DAYS_RE.search(n)
    if m:
        # Oferta ma jeden zakres dat, więc zostaje ostatni z tych dni (w środku zakresu cena nie obowiązuje)
        day = _make_date(*(_int(g) for g in m.groups()), ref)
        if day:
            return day, day
    for rx, use in ((_ONLY_RE, "both"), (_FROM_RE, "start"), (_TO_RE, "end"), (_ON_DAY_RE, "both"), (_BARE_RE, "both")):
        m = rx.search(n)
        if m:
            d, mon, year = (_int(g) for g in m.groups())
            day = _make_date(d, mon, year, ref)
            if not day:
                continue
            return (day if use != "end" else None, day if use != "start" else None)
    return None


def _below(a: OcrLine, b: OcrLine) -> bool:
    """b to dalszy ciąg napisu a: linia tuż pod nim, w tej samej kolumnie."""
    h = max(a.h, b.h)
    return 0 < b.cy - a.cy < 2.2 * h and b.y - a.y2 < 0.9 * h and (
        abs(a.x - b.x) < 2 * h or abs(a.cx - b.cx) < 1.5 * h) and b.h < 1.8 * a.h and a.h < 1.8 * b.h


def _is_date_only(text: str) -> bool:
    """Linia złożona z samej daty, dni tygodnia i słów "od/do/tylko/oferta" (naklejka, nie nazwa produktu)."""
    n = _norm(text)
    n = re.sub(rf"\d{{1,2}}\.\d{{0,2}}(?:\.\d{{4}})?|\b\d{{1,2}}\b|{_DAY}", " ", n)
    n = re.sub(r"\b(?:od|oa|do|tylko|oferta|wazna|dostepna|dostepne|w|we|dniach|dniu|dnia|i|r)\b", " ", n)
    return not re.search(r"[a-z]{3,}", n)


def find_date_banners(page: OcrPage, ref: Optional[date] = None, not_before: Optional[date] = None) -> List[DateBanner]:
    """Wszystkie daty ważności na stronie. not_before: początek gazetki — terminy, które minęły przed nim
    (np. stopka z poprzedniej gazetki), pomijamy."""
    ref = ref or date.today()
    out: List[DateBanner] = []
    taken = set()
    lines = sorted(page.lines, key=lambda l: (l.y, l.x))
    for i, l in enumerate(lines):
        if id(l) in taken:
            continue
        found = parse_dates(l.text, ref)
        half = bool(_HALF_RE.match(_norm(l.text)))
        # Naklejka w dwóch liniach: "Od pon., 21.12" / "do śr., 23.12"; "Tylko we wt.," / "22.12"
        if half or (found and None in found):
            for o in lines[i + 1:]:
                if o.y - l.y2 > 2 * l.h:
                    break
                if id(o) in taken or not _below(l, o) or len(o.text) > 40:
                    continue
                if not half and not re.match(r"\W*do\b", _norm(o.text)):
                    continue
                both = parse_dates(f"{l.text} {o.text}", ref)
                if both and (found is None or None not in both):
                    out.append(DateBanner(both[0], both[1], [l, o]))
                    taken |= {id(l), id(o)}
                    break
            if id(l) in taken:
                continue
        if not found:
            continue
        # Sama liczba "22.12" albo "31.12" bez słów i zakresu: za mało, żeby uznać ją za termin oferty
        if _BARE_RE.match(_norm(l.text)):
            continue
        out.append(DateBanner(found[0], found[1], [l]))
        taken.add(id(l))
    # "w środę 23.12.2026* / Ponad 3000 sklepów otwartych" to godziny otwarcia, nie termin oferty
    out = [b for b in out if not any(
        _OPENING_HOURS_RE.search(_norm(l.text)) for l in lines
        if 0 < l.cy - b.cy < 3.5 * max(x.h for x in b.lines) and l.x < b.x2 and l.x2 > b.x)]
    if not_before:
        out = [b for b in out if (b.end or b.start) >= not_before or (b.end is None)]
    for b in out:
        b.kind = _kind(b, page)
    return out


def _only_these_days(b: DateBanner, page: OcrPage) -> bool:
    """Naklejka "TYLKO W DNIACH / 29-31.12" (Stokrotka)."""
    return any("tylko w dniach" in _norm(l.text) for l in page.lines if l.x < b.x2 and l.x2 > b.x and -0.5 * l.h < b.y2 - l.y2 < 3 * l.h)


def _kind(b: DateBanner, page: OcrPage) -> str:
    h = max(l.h for l in b.lines) / page.height
    text = _norm(" ".join(l.text for l in b.lines))
    fine_print = len(text) > 60 or b.x2 - b.x > 0.55 * page.width and h < SECTION_H
    if b.y > 0.9 * page.height and b.x2 - b.x < 0.3 * page.width and _only_these_days(b, page):
        return "sticker"             # przy ostatnim rzędzie kafelków, a nie stopka
    if fine_print or b.y > 0.9 * page.height:
        return "page"
    if _SHORT_DAY_RE.search(text) and b.y2 > 0.07 * page.height:
        return "sticker"             # "Od pon., 21.12" — skróty dni są na naklejkach, w banerach dni są pełne
    if re.search(r"^\W*oferta (?:wazna )?w dni", text):
        return "section"             # "OFERTA W DNIACH: 28-31.12" — nagłówek działu mniejszym drukiem
    # "SOBOTA 19.12" nad kuponami na ten dzień: nagłówek kolumny
    if h >= SECTION_H or _WEEKDAY_ONLY_RE.match(text) or b.y2 < 0.12 * page.height:
        return "section"
    return "sticker"


def page_date_range(page: OcrPage, ref: Optional[date] = None, not_before: Optional[date] = None) -> Optional[Tuple[date, date]]:
    """Termin całej strony: baner u góry ("ŚRODA - SOBOTA 16.12-19.12"), stopka albo powtarzająca się naklejka.

    Gdy strona ma działy z różnymi terminami albo jedną naklejkę na kafelku, terminu strony nie ma —
    dokładny termin miejsca na stronie daje PageDates.
    """
    return _page_range(find_date_banners(page, ref, not_before), page)


def _page_range(banners: Sequence[DateBanner], page: OcrPage) -> Optional[Tuple[date, date]]:
    top = [b for b in banners if b.kind == "section" and b.y2 < 0.12 * page.height]
    if top:
        return (top[0].start, top[0].end) if top[0].full and len({(b.start, b.end) for b in top}) == 1 else None
    for kind, need in (("section", 1), ("page", 1), ("sticker", 2)):
        found = [(b.start, b.end) for b in banners if b.kind == kind and (b.full or kind == "sticker")]
        if not found:
            continue
        best = max(set(found), key=found.count)
        if None not in best and found.count(best) >= need and found.count(best) > 0.6 * len(found):
            return best
    return None


class PageDates:
    """Termin dla miejsca na stronie. `tiles` to prostokąty (x, y, x2, y2) kafelków — naklejka z datą
    należy do jednego, najbliższego z nich."""

    def __init__(self, page: OcrPage, ref: Optional[date] = None, not_before: Optional[date] = None,
                 banners: Optional[List[DateBanner]] = None):
        self.page = page
        self.banners = banners if banners is not None else find_date_banners(page, ref, not_before)
        self.page_range = _page_range(self.banners, page)
        self.sections = sorted((b for b in self.banners if b.kind == "section"), key=lambda b: b.y)

    def assign_stickers(self, tiles: Dict[int, List[Tuple[int, int, int, int]]]) -> Dict[int, DateBanner]:
        """Naklejka → kafelek (klucz z `tiles`). Naklejka stoi zwykle nad ceną albo na zdjęciu, rzadko pod ceną."""
        only = [b for b in self.banners if b.kind == "sticker" and _only_these_days(b, self.page)]
        if only and len(only) < 0.8 * len(tiles) and self.page_range in [(b.start, b.end) for b in only]:
            self.page_range = None       # "TYLKO W DNIACH 29-31.12" na kilku kafelkach: pozostałe mają termin gazetki
        out: Dict[int, Tuple[float, DateBanner]] = {}
        limit = 0.13 * self.page.height
        for b in (b for b in self.banners if b.kind == "sticker"):
            scored = sorted((min(self._sticker_distance(b, box) for box in boxes), key) for key, boxes in tiles.items() if boxes)
            if not scored or scored[0][0] > limit:
                continue
            dist, key = scored[0]
            if key not in out or dist < out[key][0]:
                out[key] = (dist, b)
        return {k: b for k, (_, b) in out.items()}

    def _sticker_distance(self, b: DateBanner, box) -> float:
        x, y, x2, y2 = box
        dx = max(x - b.x2, b.x - x2, 0)
        dy = max(y - b.y2, 0)
        if b.y > y2:                     # pod ceną zaczyna się zwykle następny kafelek ze swoją naklejką
            dy = 0.08 * self.page.height + 2.5 * (b.y - y2)
        return (dx * dx + dy * dy) ** 0.5

    def _beside(self, b: DateBanner, x: float, x2: float) -> bool:
        """Czy obok banera, w kolumnie (x, x2), stoi już opis innego kafelka: baner nie idzie wtedy przez całą stronę."""
        h = b.y2 - b.y                   # większy napis obok to hasło działu ("SUPER OKAZJE"), a nie nazwa produktu
        return (x2 < b.x or x > b.x2) and any(
            l.x < x2 and l.x2 > x and l.y < b.y2 + 0.5 * h and l.y2 > b.y - 0.2 * h and (l.x2 < b.x or l.x > b.x2)
            and l.h < 0.8 * h and re.search(r"[^\W\d_]{4,}", l.text) for l in self.page.lines)

    def section_for(self, x: float, y: float, left: Optional[float] = None, right: Optional[float] = None) -> Optional[DateBanner]:
        """Ostatni baner nad tym miejscem; gdy w jednym rzędzie jest kilka (kolumny) — ten nad naszą kolumną."""
        above = [b for b in self.sections if b.y <= y]
        if not above:
            return None
        if left is not None:
            above = [b for i, b in enumerate(above) if not i or not self._beside(b, left, right)]
        last = above[-1]
        row = [b for b in above if last.y - b.y < 0.04 * self.page.height]
        # Baner kończący się nad inną kolumną nie dotyczy tej, jeśli wyżej jest baner obejmujący nasze miejsce
        return min(row, key=lambda b: max(b.x - x, x - b.x2, 0))

    def at(self, box: Tuple[int, int, int, int], sticker: Optional[DateBanner] = None) -> DateRange:
        """(od, do) dla prostokąta oferty; None oznacza "jak w całej gazetce"."""
        x, y, x2, y2 = box
        section = self.section_for((x + x2) / 2, (y + y2) / 2, x, x2)
        base: DateRange = self.page_range or (None, None)
        for b in (section, sticker):
            if b is None:
                continue
            if b.full:
                base = (b.start, b.end)
            elif b.start and b.kind == "section":
                base = (b.start, None)
            elif b.start:
                # "OFERTA OD 23.12" na stronie "22.12-23.12": początek z naklejki, koniec ze strony
                base = (b.start, base[1] if base[1] and base[1] >= b.start else None)
            else:
                base = (base[0] if base[0] and base[0] <= b.end else None, b.end)
        return base


def dates_for_boxes(page: OcrPage, boxes: Sequence[Tuple[int, int, int, int]], ref: Optional[date] = None,
                    not_before: Optional[date] = None) -> List[DateRange]:
    """Terminy ofert o znanych prostokątach (x, y, x2, y2 w pikselach) — gdy oferta nie pochodzi z OCR tej strony."""
    dates = PageDates(page, ref, not_before)
    stickers = dates.assign_stickers({i: [box] for i, box in enumerate(boxes)})
    return [dates.at(box, stickers.get(i)) for i, box in enumerate(boxes)]
