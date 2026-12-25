"""„Nie mam tej aplikacji”: ceny z aplikacją lub kartą sklepu, której klient nie ma.

Taka cena nigdy nie jest wyborem planu ani „najtaniej”. Zamiast niej liczy się zwykła cena z tego samego sklepu: osobna
oferta bez aplikacji albo cena regularna z opisu promocji (regular_version). Ceny z aplikacją nie ukrywamy po cichu —
zostaje jako informacja, ile by dała (AppOffer).

Cena za punkty ("za 20 Płatków") wymaga aplikacji i uzbieranych punktów, a ilu klient je ma, nie wiemy. Dlatego jest tylko
taką podpowiedzią u każdego, także gdy klient ma aplikację.
"""
from typing import Callable, Collection, Dict, List, Optional, Tuple

from models import STORE_METADATA, AppOffer, GroupOffer, ProductDeal, StoreName, other_conditions, points_cost

# Nazwy z samych gazetek, gdy karta nazywa się inaczej niż aplikacja albo sklep nie ma karty w STORE_METADATA
APP_NAMES = {StoreName.POLOMARKET: "POLOmarket", StoreName.ALDI: "ALDI"}
CENT = 0.005


def app_name(store: StoreName) -> str:
    meta = STORE_METADATA.get(store)
    return APP_NAMES.get(store) or (meta and meta.loyalty_card_name) or store.value


def money(value: float) -> str:
    return f"{value:.2f} zł".replace(".", ",")


def is_blocked(offer, blocked: Collection[StoreName]) -> bool:
    """Czy oferta (także promocja na grupę) wymaga aplikacji sklepu, której klient nie ma, albo punktów."""
    return offer.needs_points or (offer.store in blocked and offer.needs_app)


def _with_app(offer) -> str:
    """„Z aplikacją Moja Biedronka” albo „Za 20 Płatków z aplikacją Nasza Stokrotka”."""
    points = points_cost(offer.conditions)
    return f"{points[:1].upper()}{points[1:]} z aplikacją {app_name(offer.store)}" if points else f"Z aplikacją {app_name(offer.store)}"


def _split_deposit(conditions: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """(warunki bez aplikacji i kaucji, kaucja): kaucję płaci się niezależnie od promocji."""
    parts = [p for p in (other_conditions(conditions) or "").split(", ") if p]
    deposit = [p for p in parts if p.startswith("+ kaucja")]
    rest = ", ".join(p for p in parts if p not in deposit)
    return (rest[:-1] if rest.endswith("kg.") else rest) or None, (deposit or [None])[0]


def regular_version(deal: ProductDeal, label: str = "cena regularna") -> Optional[ProductDeal]:
    """Ta sama rzecz po cenie regularnej z gazetki — tyle płaci klient bez aplikacji (None, gdy gazetka jej nie podaje)."""
    regular = deal.regular_price
    if not regular or regular <= deal.promo_price:
        return None
    _, deposit = _split_deposit(deal.conditions)
    return deal.model_copy(update={
        "promo_price": regular,
        "unit_price": round(deal.unit_price * regular / deal.promo_price, 2) if deal.unit_price else None,
        "regular_price": None, "low_30": None, "discount_percent": None, "valid_from": None, "valid_to": None, "history_note": None,
        "conditions": ", ".join(c for c in (label, deposit) if c),
        "is_promo": False, "without_app": True})


def app_offer(deal: ProductDeal, price: Optional[float] = None, instead_of: Optional[float] = None,
              per: str = "", rest: Optional[str] = None) -> AppOffer:
    """„Z aplikacją Moja Biedronka: 1,99 zł zamiast 3,49 zł (przy zakupie 2 szt.)”."""
    price = deal.promo_price if price is None else price
    conditions, _ = _split_deposit(deal.conditions)
    text = f"{_with_app(deal)}: {money(price)}{per}"
    text += f" zamiast {money(instead_of)}{per}" if instead_of is not None else ""
    conditions = ", ".join(c for c in (conditions, rest) if c)
    text += f" ({conditions})" if conditions else ""
    return AppOffer(store=deal.store, app=app_name(deal.store), name=deal.name, price=round(price, 2),
                    instead_of=None if instead_of is None else round(instead_of, 2), text=text)


def group_app_offer(group: GroupOffer) -> AppOffer:
    """„Z aplikacją Lidl Plus: Wszystkie parówki – 2+2 gratis”."""
    return AppOffer(store=group.store, app=app_name(group.store), name=group.title,
                    text=f"{_with_app(group)}: {group.title} – {group.mechanic}")


def split(deals: List[ProductDeal], blocked: Collection[StoreName]) -> Tuple[List[ProductDeal], List[ProductDeal]]:
    """(oferty dla klienta bez tych aplikacji, oferty tylko z aplikacją albo za punkty)."""
    return [d for d in deals if not is_blocked(d, blocked)], [d for d in deals if is_blocked(d, blocked)]


def with_regular(deals: List[ProductDeal], blocked: Collection[StoreName]) -> Tuple[List[ProductDeal], List[ProductDeal]]:
    """Jak split, ale do ofert dla klienta dochodzą ceny regularne produktów, które są w promocji tylko z aplikacją (za punkty)."""
    usable, only_app = split(deals, blocked)
    return usable + [r for r in map(regular_version, only_app) if r], only_app


def for_listing(deals: List[ProductDeal], blocked: Collection[StoreName], regular: bool = True,
                shown_price: Callable[[ProductDeal], float] = lambda d: d.promo_price
                ) -> Tuple[List[ProductDeal], List[ProductDeal]]:
    """Wiersze wyników bez cen z aplikacją i osobno oferty, których bez aplikacji w ogóle nie widać w gazetce.

    Wiersz produktu z tańszą ceną w aplikacji dostaje dopisek (app_offers). regular=False: bez cen regularnych,
    same promocje (obserwowane produkty). shown_price: cena, którą widać w wierszu (w obserwowanych za kg).
    """
    usable, only_app = split(deals, blocked)
    if not only_app:
        return usable, []

    def key(d: ProductDeal) -> tuple:
        return d.store, d.normalized_name or d.name, d.sold_by_weight

    rows, left = list(usable), []
    by_product: Dict[tuple, ProductDeal] = {}
    for d in usable:   # najtańsza zwykła oferta tego produktu
        if key(d) not in by_product or d.promo_price < by_product[key(d)].promo_price:
            by_product[key(d)] = d
    hinted = set()
    for d in sorted(only_app, key=lambda d: (d.needs_points, d.promo_price)):   # najpierw sama aplikacja, potem punkty
        row = by_product.get(key(d))
        if row is None:
            row = regular_version(d) if regular else None
            if row is None:
                left.append(d)
                continue
            by_product[key(d)] = row
            rows.append(row)
        # Najwyżej dwa dopiski: najtańsza cena z samą aplikacją i jeszcze tańsza za punkty
        pays = min([shown_price(row)] + [o.price for o in row.app_offers])
        if (key(d), d.needs_points) in hinted or shown_price(d) > pays - CENT:
            continue
        hinted.add((key(d), d.needs_points))
        offer = app_offer(d, shown_price(d), shown_price(row), per="/kg" if shown_price(d) != d.promo_price else "")
        hint = row.model_copy(update={"app_offers": row.app_offers + [offer]})
        rows[next(i for i, r in enumerate(rows) if r is row)] = by_product[key(d)] = hint
    return sorted(rows, key=lambda d: d.promo_price) if regular else rows, left
