"""Czy warunek promocji oznacza aplikację albo kartę sklepu, a może także zebrane punkty.

Jedyna definicja w programie: korzysta z niej plan, wyszukiwarka, obserwowane, alerty i okazje, a strona dostaje gotową
odpowiedź w polach `needs_app` i `needs_points` oferty. Dotyczy tekstu warunków ("z aplikacją Lidl Plus, limit 3 kg."), nie surowego OCR.
"""
import re
from typing import Optional

_APP_RE = re.compile(
    r"aplikac|\bapk[aąęi]\b|\bapce\b|kart[aąęy]\b|\bkart\b|\bcard\b|kupon|lidl plus|netto ?\+|[żz]app|skarbonk|moja biedronka",
    re.I)
# Te napisy mówią o cenie dostępnej dla każdego: "także bez karty", "kupon z gazetki", "przy płatności kartą"
_FOR_EVERYONE_RE = re.compile(
    r"\bbez (?:aplikacji|apki|karty|kuponu)(?: (?:i|ani|lub|albo|czy) (?:aplikacji|apki|karty|kuponu))?"
    r"|\bkupon\w* z gazetki|\bpłat\w+ kart\w+", re.I)


# "za 20 Płatków", "za 280 frikasów": cena za punkty lub naklejki z programu sklepu. Nazwy punktów wymyśla każda sieć,
# więc liczy się każde słowo po liczbie, które nie jest jednostką ani pieniędzmi
_POINTS_RE = re.compile(
    r"\bza \d[\d ]* ?(?!zł|grosz|gram|szt|opak|kilo|dag\b|litr|rol|tablet|kapsuł|sasz|pacz|produkt)"
    r"[^\W\d_]{3,}", re.I)


def points_cost(conditions: Optional[str]) -> Optional[str]:
    """'z aplikacją Nasza Stokrotka, za 20 Płatków, limit 1 szt.' → 'za 20 Płatków'."""
    m = _POINTS_RE.search(conditions or "")
    return m.group(0) if m else None


def is_app_condition(conditions: Optional[str]) -> bool:
    """Czy cena wymaga aplikacji lub karty (punkty też zbiera się tylko z nią)."""
    return bool(conditions and (_APP_RE.search(_FOR_EVERYONE_RE.sub(" ", conditions)) or _POINTS_RE.search(conditions)))


def condition_kind(conditions: Optional[str]) -> str:
    """'punkty', 'aplikacja' albo '' — ceny różnych rodzajów nie są ze sobą porównywalne w historii cen."""
    return "punkty" if points_cost(conditions) else "aplikacja" if is_app_condition(conditions) else ""


def other_conditions(conditions: Optional[str]) -> Optional[str]:
    """Warunki oprócz aplikacji i punktów: 'z aplikacją Lidl Plus, przy zakupie 2 szt.' → 'przy zakupie 2 szt.'."""
    parts = [p for p in (conditions or "").split(", ") if p and not is_app_condition(p)]
    return ", ".join(parts) or None
