"""Co wiadomo o danym dniu zakupów: które sklepy mają gazetkę spożywczą i na co są teraz promocje."""
from datetime import date
from typing import Dict, List, Optional

from agent import apps
from agent.shop_days import ALWAYS_OPEN, closed_reason
from extractor.taxonomy import NON_FOOD, classify
from models import BasketItemRequest, StoreName, StoreStatus, UserSettings

# Poniżej tylu ofert spożywczych gazetka nie wystarczy do zwykłych zakupów (pełna ma ich ponad sto)
FEW_FOOD_OFFERS = 30
NO_LEAFLET = "Nowej gazetki spożywczej jeszcze nie ma"

# Produkty, o które ludzie pytają najczęściej: (podpis, hasło, emoji). Pokazujemy tylko te, które są w promocji
POPULAR = [
    ("Masło", "masło", "🧈"), ("Mleko", "mleko", "🥛"), ("Jajka", "jajka", "🥚"), ("Kawa", "kawa", "☕"),
    ("Kurczak", "kurczak", "🍗"), ("Ser żółty", "ser żółty", "🧀"), ("Szynka", "szynka", "🥓"), ("Banany", "banany", "🍌"),
    ("Pomidory", "pomidory", "🍅"), ("Ziemniaki", "ziemniaki", "🥔"), ("Jabłka", "jabłka", "🍎"), ("Mandarynki", "mandarynki", "🍊"),
    ("Chleb", "chleb", "🍞"), ("Jogurt", "jogurt", "🥣"), ("Makaron", "makaron", "🍝"), ("Olej", "olej", "🌻"),
    ("Czekolada", "czekolada", "🍫"), ("Chipsy", "chipsy", "🥔"), ("Piwo", "piwo", "🍺"), ("Energetyki", "energetyki", "⚡"),
    ("Papier toaletowy", "papier toaletowy", "🧻"),
]
POPULAR_LIMIT = 10


def is_ordinary(deal) -> bool:
    """Zwykła cena z gazetki ("cena regularna", cennik Lidla, cena bez aplikacji) — to nie jest promocja."""
    return deal.without_app or not deal.is_promo


def store_status(agent, day: date, settings: Optional[UserSettings] = None) -> List[StoreStatus]:
    """Stan gazetek w sklepach klienta: "none", gdy na ten dzień sklep nie ma żadnych promocji na jedzenie."""
    settings = settings or agent.db.get_settings()
    chosen = settings.my_stores or agent.my_stores(settings)
    stores = [s for s in StoreName if s in chosen or s in settings.regular_stores]
    food: Dict[StoreName, int] = {s: 0 for s in stores}
    ordinary = dict(food)
    for store, name, is_promo in agent.db.offers_on(day):
        if store in food and classify(name) not in NON_FOOD | {None}:
            (food if is_promo else ordinary)[store] += 1
    closed = closed_reason(day)
    out = []
    for s in stores:
        n = food[s]
        if closed and s.value not in ALWAYS_OPEN:
            status, note = "none", f"Zamknięte ({closed})"
        elif ordinary[s] > n:
            status, note = "partial", "Gazetka podaje tylko zwykłe ceny, prawie bez promocji"
        elif n == 0:
            status, note = "none", NO_LEAFLET
        elif n < FEW_FOOD_OFFERS:
            word = "oferta spożywcza" if n == 1 else "oferty spożywcze" if n % 10 in (2, 3, 4) and n not in (12, 13, 14) else "ofert spożywczych"
            status, note = "partial", f"Tylko {n} {word}, nowej gazetki jeszcze nie ma"
        else:
            status, note = "ok", None
        out.append(StoreStatus(store=s, status=status, food_offers=n, note=note))
    return out


def popular(agent, day: date, limit: int = POPULAR_LIMIT) -> List[dict]:
    """Popularne produkty, które naprawdę są tego dnia w promocji w sklepach klienta."""
    from agent.deal_hunter import open_stores
    settings = agent.db.get_settings()
    stores = set(open_stores(agent.my_stores(settings), day))
    out = []
    for label, query, emoji in POPULAR:
        found = agent.find_candidates(BasketItemRequest(query=query), day)
        offers = [d for d in apps.split(found, settings.no_app_stores)[0] if d.store in stores and not is_ordinary(d)]
        if offers:
            out.append({"label": label, "query": query, "emoji": emoji, "offers": len(offers)})
        if len(out) == limit:
            break
    return out
