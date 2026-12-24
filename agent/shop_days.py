"""Kiedy sklepy są otwarte: święta i niedziele handlowe w Polsce (ustawa o ograniczeniu handlu w niedziele).

Od 2025 r. Wigilia jest dniem wolnym, a niedziele handlowe to: ostatnia niedziela stycznia, kwietnia,
czerwca i sierpnia, niedziela przed Wielkanocą oraz trzy niedziele przed Bożym Narodzeniem.
Żabki zwykle są otwarte (w sklepie pracuje właściciel), więc ich to nie dotyczy.
"""
from datetime import date, timedelta
from typing import Iterable, Optional, Tuple

ALWAYS_OPEN = {"Żabka"}

FIXED_HOLIDAYS = {
    (1, 1): "Nowy Rok", (1, 6): "Trzech Króli", (5, 1): "Święto Pracy", (5, 3): "Święto Konstytucji 3 Maja",
    (8, 15): "Wniebowzięcie NMP", (11, 1): "Wszystkich Świętych", (11, 11): "Święto Niepodległości",
    (12, 24): "Wigilia", (12, 25): "Boże Narodzenie", (12, 26): "drugi dzień świąt",
}


def easter(year: int) -> date:
    """Wielkanoc (algorytm Meeusa/Jonesa/Butchera)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def _last_sunday(year: int, month: int) -> date:
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    d = nxt - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - 6) % 7)


def trading_sundays(year: int) -> set:
    xmas = date(year, 12, 25)
    last_before_xmas = xmas - timedelta(days=(xmas.weekday() + 1) % 7 or 7)
    return {
        _last_sunday(year, 1), _last_sunday(year, 4), _last_sunday(year, 6), _last_sunday(year, 8),
        easter(year) - timedelta(days=7),
        last_before_xmas, last_before_xmas - timedelta(days=7), last_before_xmas - timedelta(days=14),
    }


def holiday_name(day: date) -> Optional[str]:
    if (day.month, day.day) in FIXED_HOLIDAYS:
        return FIXED_HOLIDAYS[(day.month, day.day)]
    e = easter(day.year)
    movable = {e: "Wielkanoc", e + timedelta(days=1): "Poniedziałek Wielkanocny",
               e + timedelta(days=49): "Zielone Świątki", e + timedelta(days=60): "Boże Ciało"}
    return movable.get(day)


def closed_reason(day: date) -> Optional[str]:
    """Powód zamknięcia sklepów tego dnia ("Wigilia", "niedziela niehandlowa") albo None, gdy otwarte."""
    name = holiday_name(day)
    if name:
        return name
    if day.weekday() == 6 and day not in trading_sundays(day.year):
        return "niedziela niehandlowa"
    return None


def default_day(stores: Iterable[str] = (), today: Optional[date] = None) -> Tuple[date, Optional[str]]:
    """Domyślny dzień zakupów i powód, gdy to nie dziś: najbliższy dzień z otwartymi sklepami.

    `stores` to nazwy sklepów klienta (puste = wszystkie): kto chodzi tylko do Żabki, zostaje przy dzisiaj.
    """
    today = today or date.today()
    reason = closed_reason(today)
    stores = set(stores)
    if reason is None or (stores and stores <= ALWAYS_OPEN):
        return today, None
    day = today
    while closed_reason(day):
        day += timedelta(days=1)
    return day, f"Dziś {reason}, otwarte tylko Żabki"


_WEEKDAY_PREFIXES = ["pon", "wt", "sr", "czw", "pi", "so", "nie"]


def parse_day(text: str, today: Optional[date] = None) -> Optional[date]:
    """'dziś', 'jutro', 'pojutrze', 'czwartek'/'czw', '24.12' albo '2026-12-24' → data (najbliższa w przód)."""
    import unicodedata
    today = today or date.today()
    t = "".join(c for c in unicodedata.normalize("NFD", text.strip().lower()) if unicodedata.category(c) != "Mn")
    t = t.replace("ł", "l").rstrip(".")
    if t in ("dzis", "dzisiaj", "teraz"):
        return today
    if t == "jutro":
        return today + timedelta(days=1)
    if t == "pojutrze":
        return today + timedelta(days=2)
    for i, prefix in enumerate(_WEEKDAY_PREFIXES):
        if t.startswith(prefix):
            return today + timedelta(days=(i - today.weekday()) % 7)
    try:
        return date.fromisoformat(t)
    except ValueError:
        pass
    import re
    m = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?", t)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), m.group(3)
        year = (int(y) + 2000 if len(y) == 2 else int(y)) if y else today.year
        try:
            result = date(year, mo, d)
        except ValueError:
            return None
        if not y and result < today - timedelta(days=31):
            result = date(year + 1, mo, d)
        return result
    return None
