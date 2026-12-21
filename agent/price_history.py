"""Notatki z historii cen: czy promocja jest naprawdę dobra.

Historia to wszystkie oferty widziane przy pobieraniu gazetek (ten sam sklep i ta sama nazwa produktu).
Porównujemy tylko ceny tego samego rodzaju: z aplikacją z aplikacją, bez aplikacji bez aplikacji.
"""
from datetime import date
from typing import Callable, List, Optional

from models import ProductDeal

# Ta sama cena (z dokładnością do groszy) to nie "taniej"
EPS = 0.005
# "Najniższa cena od N tygodni" ma sens dopiero przy dłuższej historii
MIN_WEEKS = 2


def _money(v: float) -> str:
    return f"{v:.2f}".replace(".", ",") + " zł"


def _day(d: date) -> str:
    return f"{d:%d.%m}"


def price_note(deal: ProductDeal, entries: List[dict], day: date, is_app: Callable[[Optional[str]], bool]) -> Optional[str]:
    """'od 24.12 taniej: 1,99 zł', 'było taniej: 3,99 zł (do 14.12)', 'najniższa cena od 5 tyg.' albo None.

    entries: wpisy historii tego produktu w tym sklepie (z Database.price_history),
    is_app: funkcja mówiąca, czy warunki oferty (tekst) wymagają aplikacji/karty.
    """
    app = is_app(deal.conditions)
    price = deal.promo_price
    others = [e for e in entries
              if is_app(e["conditions"]) == app
              and not (abs(e["promo_price"] - price) < EPS and e["valid_from"] == deal.valid_from)]

    # 1) Ta sama oferta będzie wkrótce tańsza (nowa gazetka już jest w bazie)
    soon = [e for e in others if e["valid_from"] and e["valid_from"] > day and e["promo_price"] < price - EPS]
    if soon:
        best = min(soon, key=lambda e: (e["promo_price"], e["valid_from"]))
        return f"od {_day(best['valid_from'])} taniej: {_money(best['promo_price'])}"

    # 2) Wcześniejsze gazetki
    start = deal.valid_from or day
    past = [e for e in others if e["valid_to"] and e["valid_to"] < start]
    if not past:
        return None
    low = min(past, key=lambda e: e["promo_price"])
    if low["promo_price"] < price - EPS:
        return f"było taniej: {_money(low['promo_price'])} (do {_day(low['valid_to'])})"
    oldest = min(e["valid_from"] or e["first_seen"] for e in past)
    weeks = (day - oldest).days // 7
    if weeks >= MIN_WEEKS:
        return f"najniższa cena od {weeks} tyg."
    last = max(past, key=lambda e: e["valid_to"])
    if last["promo_price"] > price + EPS:
        return f"taniej niż ostatnio ({_money(last['promo_price'])})"
    return None
