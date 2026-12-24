"""Co zostaje z poprzedniego sync, gdy nowy pobrał mniej, niż powinien.

Zasady: nigdy nie zostaje oferta po terminie; oferty z nieudanych gazetek i stron zostają do końca swojej
ważności; gazetka zdjęta przez sklep przed terminem — najwyżej kilka dni i tylko, gdy nie ma jej następczyni.
"""
import re
from datetime import date
from typing import Iterable, List, NamedTuple, Set

from extractor.normalizer import strip_accents
from models import Leaflet, ProductDeal
from .common import is_current

# Sklepy zdejmują gazetkę zwykle rano ostatniego dnia, choć wydrukowane ceny jeszcze obowiązują
WITHDRAWN_DAYS = 2
# Oferty bez daty końca nie mogą żyć wiecznie
UNDATED_DAYS = 7
# Mniej niż tyle z wciąż ważnych poprzednich ofert = coś poszło nie tak (zmieniona strona sklepu, OCR)
SUSPICIOUS_DROP = 0.5
MIN_TO_JUDGE = 20   # przy kilku ofertach spadek o połowę nic nie znaczy


class Kept(NamedTuple):
    leaflets: List[Leaflet]        # gazetki, których nie ma w nowym sync, a ich oferty zostają
    deals: List[ProductDeal]
    warnings: List[str]            # czegoś nie udało się pobrać
    notes: List[str]               # normalne: sklep zdjął gazetkę trochę przed terminem


def _key(d: ProductDeal):
    return re.sub(r"[^a-z0-9]+", "", strip_accents(d.name)), d.promo_price


def _seen(leaflet: Leaflet, today: date) -> int:
    """Ile dni temu gazetka była ostatnio u sklepu (baza sprzed tej funkcji nie wie: liczymy od dziś)."""
    if not leaflet.scraped_at:
        leaflet.scraped_at = today.isoformat()
    return (today - date.fromisoformat(leaflet.scraped_at[:10])).days


def carry_over(old_leaflets: Iterable[Leaflet], old_deals: Iterable[ProductDeal], new_leaflets: Iterable[Leaflet],
               new_deals: Iterable[ProductDeal], failed_ids: Set[str], today: date) -> Kept:
    fetched = {l.id: l for l in new_leaflets}
    new_deals = list(new_deals)
    new_keys = {_key(d) for d in new_deals}
    kept = Kept([], [], [], [])
    for leaflet in old_leaflets:
        seen = _seen(leaflet, today)
        deals = [d for d in old_deals if d.leaflet_id == leaflet.id and is_current(d.valid_to, today)
                 and (d.valid_to or seen <= UNDATED_DAYS)]
        repeated = sum(_key(d) in new_keys for d in deals)
        messages = kept.warnings
        if leaflet.id in fetched:
            found = max(repeated, sum(d.leaflet_id == leaflet.id for d in new_deals))
            if len(deals) >= MIN_TO_JUDGE and found < len(deals) * SUSPICIOUS_DROP:
                why = f"z gazetki, z której teraz odczytano tylko {found}"
            else:
                missing = set(fetched[leaflet.id].missing_pages)
                deals = [d for d in deals if d.page_number in missing]
                why = "z niepobranych stron"
        elif leaflet.id in failed_ids:
            why = "z gazetki, której teraz nie udało się pobrać"
        else:
            if seen > WITHDRAWN_DAYS or repeated * 2 >= len(deals):
                continue   # zdjęta dawno albo zastąpiona nową wersją
            why = "z gazetki, którą sklep zdjął przed końcem ważności"
            messages = kept.notes
        deals = [d for d in deals if _key(d) not in new_keys]
        if not deals:
            continue
        kept.deals.extend(deals)
        messages.append(f"zostawiam {len(deals)} wciąż ważnych ofert {why} ({leaflet.title})")
        if leaflet.id not in fetched:
            kept.leaflets.append(leaflet)
    return kept


def ended_note(old_deals: List[ProductDeal], today: date) -> str:
    """"132 oferty skończyły się 23.12" — żeby spadek liczby ofert nie wyglądał na awarię."""
    ended = [d.valid_to for d in old_deals if d.valid_to and d.valid_to < today]
    return f"ofert po terminie: {len(ended)} (ostatnie do {max(ended):%d.%m})" if ended else ""
