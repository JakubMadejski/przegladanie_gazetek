from fastapi import FastAPI, Query, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import Field, field_validator
from typing import Annotated, Dict, List, Optional
from collections import Counter
from pathlib import Path
from datetime import date, timedelta
import hashlib
import os
import sqlite3
from api import security
from api.limits import BodyLimit, IndexPage, RateLimit, SecurityHeaders
from api.password import PasswordMiddleware
from api.validation import (BASKET_ITEMS_MAX, BASKET_MAX, ITEM_MAX, LIST_CHANGES_MAX, PREFERENCES_MAX, QUERY_MAX, Body,
                            RowId, check_numbers, server_problem, validation_error)
from db.backup import repair_if_damaged
from db.database import Database
from db.sync_log import health
from extractor.taxonomy import classify, kind_label
from extractor.variants import read_query, with_preference
from models import DEFAULT_TRIP_VALUE, BasketItemRequest, CustomerBasketComparison, StoreName, STORE_METADATA, UserSettings, WatchStatus, store_locative
from agent.deal_hunter import DealHunterAgent, available_on, day_label, open_stores, right_size, without_size
from agent import apps, day_info
from agent.shop_days import closed_reason

DOCS = os.environ.get("GAZETKI_DOCS") == "1"
app = FastAPI(
    title="GazetkoAgent API",
    description="API porównywarki cen i promocji w polskich supermarketach",
    version="1.0.0",
    # Opis API jest dla programistów (i ciąga skrypty z obcego serwera): GAZETKI_DOCS=1 → /docs
    openapi_url="/openapi.json" if DOCS else None,
)

# Dodane pierwsze jest "w środku". Od zewnątrz: nagłówki, obcy adres i CORS, wielkość danych, hasło, liczba żądań
# Najgłębiej: spakowana strona waży 57 KB zamiast 197 (na telefonie przez Wi-Fi to różnica)
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)
app.add_middleware(RateLimit)
app.add_middleware(PasswordMiddleware)
app.add_middleware(BodyLimit)
# Obce strony nie mogą zmieniać danych; własną domenę dopuszcza GAZETKI_HOSTS / GAZETKI_ORIGINS
security.install(app)
if not DOCS:
    app.add_middleware(SecurityHeaders)
app.add_exception_handler(RequestValidationError, validation_error)
for problem in (sqlite3.Error, RecursionError, Exception):
    app.add_exception_handler(problem, server_problem)

repair_note = repair_if_damaged()
if repair_note:
    print(repair_note, flush=True)
db = Database()
agent = DealHunterAgent(db=db)
INDEX = IndexPage(Path(__file__).resolve().parent.parent / "web" / "index.html")
# Gazetki pobiera się ręcznie: python -m cli.main sync (API nie ściąga niczego samo)


class BasketRequest(Body):
    query: str = Field(max_length=BASKET_MAX)
    stores: Optional[List[str]] = None
    exclude_app: bool = False  # ten jeden raz bez żadnej aplikacji i karty (ustawienia: no_app_stores)
    day: Optional[date] = None  # dzień zakupów (domyślnie dziś, a w święto najbliższy dzień z otwartymi sklepami)
    trip_value: Optional[float] = Field(None, ge=0, le=100)  # bez podania — z ustawień klienta
    regular_stores: Optional[List[str]] = None               # bez podania — z ustawień klienta
    max_stores: Optional[int] = Field(None, ge=1, le=20)     # najwyżej tyle sklepów; bez podania decyduje próg


def parse_stores(names: Optional[List[str]]) -> List[StoreName]:
    """Nazwy sklepów z żądania (wielkość liter bez znaczenia); nieznane nazwy to błąd 400."""
    out = []
    for name in names or []:
        store = next((s for s in StoreName if s.value.lower() == name.strip().lower()), None)
        if store is None:
            raise HTTPException(status_code=400, detail=f"Nieznany sklep: {name}")
        if store not in out:
            out.append(store)
    return out


class SettingsRequest(Body):
    my_stores: List[str] = []
    regular_stores: List[str] = []
    trip_value: float = Field(DEFAULT_TRIP_VALUE, ge=0, le=100)
    preferences: Optional[Dict[str, str]] = None   # bez podania — zapisane warianty zostają
    no_app_stores: Optional[List[str]] = None      # sklepy, których aplikacji nie mam; bez podania — bez zmian


@app.get("/api/settings", response_model=UserSettings)
def get_settings():
    """Moje sklepy, sklepy odwiedzane i tak oraz próg opłacalności dodatkowej wizyty."""
    return db.get_settings()


@app.put("/api/settings", response_model=UserSettings)
def put_settings(request: SettingsRequest):
    my = parse_stores(request.my_stores)
    regular = parse_stores(request.regular_stores)
    if my:   # sklep "i tak tam chodzę" musi być wśród moich sklepów
        my += [s for s in regular if s not in my]
    settings = db.get_settings().model_copy(update={
        "my_stores": my, "regular_stores": regular, "trip_value": request.trip_value})
    if request.no_app_stores is not None:
        settings.no_app_stores = parse_stores(request.no_app_stores)
    if request.preferences is not None:
        if len(request.preferences) > PREFERENCES_MAX:
            raise HTTPException(status_code=400, detail=f"Można zapisać najwyżej {PREFERENCES_MAX} wariantów.")
        merged: Dict[str, str] = {}
        for word, variant in request.preferences.items():   # "mleka" i "mleko" to jeden wpis (ostatni wygrywa)
            merged = with_preference(merged, " ".join(word.lower().split()), variant.strip())
        try:
            settings = UserSettings(**{**settings.model_dump(), "preferences": merged})
        except ValueError:
            raise HTTPException(status_code=400, detail="Słowo i wariant mogą mieć najwyżej 80 znaków.")
    return db.save_settings(settings)


@app.get("/api/stats")
def get_stats(day: Optional[date] = None):
    """Zwraca statystyki bazy danych i podsumowanie sklepów (store_status: czy mają gazetkę na dany dzień)."""
    stats, state = db.get_stats(), health(db)
    stores_info = []
    with_apps = db.stores_with_app_offers() | set(db.get_settings().no_app_stores)
    for s_name in [s for s in StoreName if s.value in stats["store_counts"]]:
        meta = STORE_METADATA.get(s_name)
        count = stats["store_counts"].get(s_name.value, 0)
        validity = stats["store_validity"].get(s_name.value, {})
        stores_info.append({
            "name": s_name.value,
            "locative": store_locative(s_name),
            "emoji": meta.logo_emoji if meta else "🏪",
            "loyalty_card": meta.loyalty_card_name if meta else None,
            # Nazwa aplikacji (karty) sklepu; null, gdy sklep nie ma dla niej osobnych cen
            "app": apps.app_name(s_name) if (meta and meta.loyalty_card_name) or s_name in with_apps else None,
            "deals_count": count,
            "valid_from": validity.get("valid_from"),
            "valid_to": validity.get("valid_to")
        })
    return {
        "leaflets_count": stats["leaflets_count"],
        "deals_count": stats["deals_count"],
        "stores": stores_info,
        "store_status": day_info.store_status(agent, day or agent.default_day()[0]),
        # message: zdanie dla klienta, gdy gazetek dawno nie udało się pobrać (szczegóły: /api/health)
        "sync": {k: state[k] for k in ("level", "message", "last_ok", "running")},
    }


@app.get("/api/health")
def get_health():
    """Kiedy ostatnio pobrano gazetki każdego sklepu, czego brakuje i od kiedy (to samo co polecenie `stan`)."""
    return health(db)


@app.get("/api/days")
def shopping_days(days: int = Query(7, ge=1, le=14)):
    """Najbliższe dni zakupów: ile promocji obowiązuje i czy sklepy są otwarte."""
    today = date.today()
    out = []
    for i in range(days):
        d = today + timedelta(days=i)
        offers = db.offers_on(d)
        promos = Counter(store for store, _, is_promo in offers if is_promo)   # zwykłe ceny z gazetki to nie promocje
        with_leaflet = {store for store, _, _ in offers}
        stores = open_stores([s for s in StoreName if s in with_leaflet], d)
        out.append({
            "date": d.isoformat(),
            "label": day_label(d),
            "closed": closed_reason(d),
            "deals_count": sum(promos[s] for s in stores),
            "open_stores": [s.value for s in stores],
        })
    day, reason = agent.default_day()
    return {"days": out, "default_day": day.isoformat(), "default_reason": reason}


@app.get("/api/suggestions")
def get_suggestions(q: str = Query(..., min_length=2, max_length=QUERY_MAX)):
    """Zwraca podpowiedzi produktów do autouzupełniania podczas pisania."""
    suggestions = db.get_suggestions(q, limit=8, no_app_stores=db.get_settings().no_app_stores)
    return {
        "query": q,
        "suggestions": suggestions
    }


@app.get("/api/search")
def search_deals(q: str = Query(..., min_length=2, max_length=QUERY_MAX), store: Optional[str] = None, day: Optional[date] = None,
                 all_stores: bool = False, exclude_app: bool = False):
    """Wyszukuje promocje dla podanego hasła (z automatyczną korektą literówek), ważne w dniu zakupów.

    Domyślnie tylko w "moich sklepach" z ustawień; all_stores=true pokazuje wszystkie.
    Ceny z aplikacją, której klient nie ma (ustawienia, a przy exclude_app=true: żadnej), są osobno w app_deals.
    """
    target_store = None
    if store:
        for s in StoreName:
            if s.value.lower() == store.lower():
                target_store = s
                break
    day = day or agent.default_day([target_store] if target_store else None)[0]

    term = q
    open_now = set(open_stores(list(StoreName), day))
    settings = db.get_settings()
    blocked = agent.blocked_apps(exclude_app, settings)
    mine = set(agent.my_stores(settings)) if settings.my_stores and not target_store else None
    if mine == set(agent.my_stores(UserSettings())):
        mine = None   # żaden z "moich" sklepów nie ma gazetki — szukamy wszędzie
    asked = BasketItemRequest(query=q)
    wanted = read_query(without_size(asked))   # wielkość ("0,7l") sprawdza right_size, a wariant ("2%", "bez laktozy") sprawdza agent.same_kind, nie baza
    deals, corrected_query = db.search_deals_with_info(wanted.base, store=target_store, limit=120)
    deals = [d for d in deals if available_on(d, day) and d.store in open_now]
    other_stores_count = 0
    if mine is not None:
        if not all_stores:
            # Ile jest gdzie indziej: osobne zapytanie, bo limit wyników zaniżałby liczbę
            rest = [s for s in StoreName if s in open_now and s not in mine]
            found, corrected = db.search_deals_with_info(wanted.base, limit=5000, stores=rest) if rest else ([], None)
            found = agent.same_kind(wanted.restore(corrected), [d for d in found if available_on(d, day)])[0]
            other_stores_count = len(apps.for_listing(found, blocked)[0])
            # Osobne zapytanie tylko w moich sklepach: limit wyników nie obcina ich ofert
            deals, corrected_query = db.search_deals_with_info(wanted.base, limit=120, stores=sorted(mine, key=list(StoreName).index))
            deals = [d for d in deals if available_on(d, day) and d.store in open_now]
            open_now &= mine
    deals = deals[:60]
    corrected_query = corrected_query and wanted.restore(corrected_query)
    term = corrected_query or wanted.restore(None)
    # Najpierw produkty tego rodzaju, o który chodzi ('parówki' → wędliny); reszta osobno
    deals, others = agent.same_kind(term, deals)
    deals, other_size = right_size(asked, deals)
    others = other_size + others
    kind = classify(term)
    groups = agent.matching_group_offers(term, day, store=target_store)
    groups, app_groups = apps.split([g for g in groups if g.store in open_now], blocked)
    # Wiersze z cenami dla tego klienta; oferty tylko z aplikacją osobno (z podobnych produktów, gdy nie ma nic lepszego)
    deals, app_deals = apps.for_listing(deals, blocked)
    others, app_others = apps.for_listing(others, blocked)
    if not deals:
        app_deals += app_others
    agent.annotate_history(deals[:30] + others[:30], day)
    return {
        "query": q,
        "day": day.isoformat(),
        "closed": closed_reason(day),
        "corrected_query": corrected_query,
        "kind": kind_label(kind) if kind else None,
        "results_count": len(deals),
        "deals": [d.model_dump() for d in deals[:30]],
        "other_deals": [d.model_dump() for d in others[:30]],
        "group_offers": [g.model_dump() for g in groups],
        "app_deals": [d.model_dump() for d in app_deals[:15]],
        "app_group_offers": [g.model_dump() for g in app_groups],
        "my_stores_only": mine is not None and not all_stores,
        "other_stores_count": other_stores_count,
        "store_status": day_info.store_status(agent, day, settings),
    }


@app.get("/api/popular")
def popular_products(day: Optional[date] = None):
    """Popularne produkty, które są tego dnia w promocji w moich sklepach (przyciski pod wyszukiwarką)."""
    return day_info.popular(agent, day or agent.default_day()[0])


@app.get("/api/best")
def best_offers(day: Optional[date] = None, limit: int = Query(20, ge=1, le=60)):
    """Najlepsze okazje z moich sklepów na dany dzień — tylko obniżki, które da się sprawdzić (agent/best_deals.py)."""
    from agent.best_deals import best_deals
    default, reason = agent.default_day()
    offers = best_deals(agent, day or default, limit)
    return {
        "day": (day or default).isoformat(),
        "day_label": day_label(day or default),
        "closed": closed_reason(day or default),
        "default_reason": None if day else reason,   # „Dziś Wigilia, otwarte tylko Żabki”
        "offers": [o.model_dump(mode="json") for o in offers],
    }


@app.post("/api/basket", response_model=CustomerBasketComparison)
def compare_basket(request: BasketRequest):
    """Plan zakupów: gdzie kupić każdą pozycję z listy w promocji, a co kupić gdziekolwiek."""
    try:
        check_numbers(request.query)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    items = agent.parse_customer_query_to_items(request.query)
    if not items:
        raise HTTPException(status_code=400, detail="Nie udało się rozpoznać produktów w podanym zapytaniu.")
    if len(items) > BASKET_ITEMS_MAX:
        raise HTTPException(status_code=400, detail=f"Lista może mieć najwyżej {BASKET_ITEMS_MAX} pozycji (jest {len(items)}).")
    too_long = next((it.query for it in items if len(it.query) > ITEM_MAX), None)
    if too_long:
        raise HTTPException(status_code=400, detail=f"Za długa pozycja: „{too_long[:40]}…”. "
                                                    "Oddziel produkty przecinkami albo wpisz je w osobnych liniach.")

    target_stores = parse_stores(request.stores) or None
    settings = db.get_settings()
    if request.trip_value is not None:
        settings.trip_value = request.trip_value
    if request.regular_stores is not None:
        settings.regular_stores = parse_stores(request.regular_stores)
    day = request.day or agent.default_day(target_stores, settings)[0]
    return agent.compare_basket(items, stores=target_stores, exclude_app=request.exclude_app, day=day,
                                settings=settings, max_stores=request.max_stores)


class WatchRequest(Body):
    query: str
    max_price: Optional[float] = Field(None, le=1_000_000, allow_inf_nan=False)


@app.get("/api/watchlist", response_model=List[WatchStatus])
def get_watchlist():
    """Obserwowane produkty z tym, co teraz jest dla nich w promocji (i co doszło przy ostatnim sync)."""
    return agent.watchlist()


@app.post("/api/watchlist", response_model=WatchStatus)
def add_watch(request: WatchRequest):
    query = " ".join(request.query.split())
    if len(query) < 2:
        raise HTTPException(status_code=400, detail="Wpisz nazwę produktu.")
    if request.max_price is not None and request.max_price <= 0:
        raise HTTPException(status_code=400, detail="Limit ceny musi być większy od zera.")
    try:
        return agent.add_watch(query, request.max_price)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/watchlist/{watch_id}")
def remove_watch(watch_id: RowId):
    if not db.remove_watch(str(watch_id)):
        raise HTTPException(status_code=404, detail="Nie ma takiego obserwowanego produktu.")
    return {"ok": True}


class HideRequest(Body):
    reason: Optional[str] = Field(None, max_length=500)


@app.post("/api/deals/{deal_id}/hide")
def hide_deal(deal_id: str, request: HideRequest = HideRequest()):
    """Ukrywa źle odczytaną ofertę — także po kolejnych synchronizacjach."""
    deal = db.hide_deal(deal_id, request.reason)
    if deal is None:
        raise HTTPException(status_code=404, detail="Nie ma takiej oferty.")
    return {"ok": True, "name": deal.name}


@app.get("/api/deals/{deal_id}/leaflet")
def deal_leaflet(deal_id: str, full: bool = False):
    """Wycinek strony gazetki z ofertą (albo cała strona: ?full=1) — do sprawdzenia ceny z OCR."""
    from api.leaflet_crop import crop_jpeg, page_image
    deal = db.get_deal(deal_id)
    path = page_image(deal) if deal else None
    if path is None:
        raise HTTPException(status_code=404, detail="Nie ma strony gazetki dla tej oferty.")
    headers = {"Cache-Control": "max-age=86400"}
    if full or not deal.source_box:
        return FileResponse(path, headers=headers)
    return Response(crop_jpeg(path, deal.source_box), media_type="image/jpeg", headers=headers)


@app.get("/api/deals/{deal_id}/thumb")
def deal_thumb(deal_id: str, request: Request):
    """Małe zdjęcie produktu z gazetki; 404, gdy nie ma pewnego (strona pokazuje wtedy emoji)."""
    from api.leaflet_crop import thumb_jpeg
    deal = db.get_deal(deal_id)
    data = thumb_jpeg(deal) if deal else None
    if data is None:
        raise HTTPException(status_code=404, detail="Nie ma zdjęcia tego produktu.")
    headers = {"Cache-Control": "private, max-age=86400", "ETag": f'"{hashlib.sha1(data).hexdigest()[:16]}"'}
    if headers["ETag"] in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    return Response(data, media_type="image/jpeg", headers=headers)


NO_LIST = "Nie ma takiej listy (listy znikają po 30 dniach)."


class PhoneListRequest(Body):
    title: str
    day: Optional[date] = None
    stores: List[dict] = []          # [{store, total, items: [{label, product, price, amount, conditions, note}]}]
    anywhere: List[str] = []         # pozycje bez promocji: kup gdziekolwiek


@app.post("/api/lists")
def share_list(request: PhoneListRequest, http: Request):
    """Zapisuje plan zakupów i zwraca link + kod QR do otwarcia na telefonie."""
    from api.phone import THIS_COMPUTER, phone_base_url, qr_svg
    payload = request.model_dump(mode="json")
    if len(str(payload)) > 60_000:
        raise HTTPException(status_code=413, detail="Lista jest za długa.")
    try:
        list_id = db.save_shared_list(payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # Host sprawdził już SiteGuard (api/security.py), więc link nie poprowadzi pod obcy adres
    host = http.url.hostname or "localhost"
    base = (security.public_base_url() or phone_base_url(host, http.url.port, os.environ.get("GAZETKI_BIND"))
            or (None if host in THIS_COMPUTER else str(http.base_url).rstrip("/")))
    url = f"{base}/?zakupy={list_id}" if base else None
    return {"id": list_id, "url": url, "qr_svg": qr_svg(url) if url else None,
            "local_path": f"/?zakupy={list_id}"}


@app.get("/api/lists/{list_id}")
def get_list(list_id: str):
    data = db.get_shared_list(list_id)
    if data is None:
        raise HTTPException(status_code=404, detail=NO_LIST)
    return data


class ListChange(Body):
    """Zmiana jednej pozycji listy na telefonie. Pozycje dopisane na telefonie mają klucz "own:…"."""
    id: str = Field(pattern=r"^[0-9a-z]{8,32}$")   # ta sama zmiana wysłana drugi raz niczego nie zmieni
    key: str = Field(pattern=r"^(\d{1,4}|any|own):[0-9a-z]{1,32}$")
    done: Optional[bool] = None                    # w koszyku czy nie (bez podania: bez zmian)
    label: Optional[str] = Field(None, max_length=ITEM_MAX)   # dopisana pozycja
    removed: bool = False                          # usuń (tylko dopisaną)

    @field_validator("label")
    @classmethod
    def _label(cls, value: Optional[str], info) -> Optional[str]:
        if value is None:
            return None
        value = " ".join(value.split())
        if not value:
            raise ValueError("Wpisz, co dopisać do listy.")
        if not str(info.data.get("key", "")).startswith("own:"):
            raise ValueError("Nie można zmienić nazwy produktu z planu.")
        return value


class ListChanges(Body):
    changes: Annotated[List[ListChange], Field(max_length=LIST_CHANGES_MAX)]


@app.get("/api/lists/{list_id}/state")
def get_list_state(list_id: str):
    """Wspólne odhaczenia i dopisane pozycje (telefon pyta o nie co kilka sekund, gdy lista jest na ekranie)."""
    state = db.shared_list_state(list_id)
    if state is None:
        raise HTTPException(status_code=404, detail=NO_LIST)
    return state


@app.post("/api/lists/{list_id}/state")
def change_list_state(list_id: str, request: ListChanges):
    """Odhaczenia z jednego telefonu, także zebrane bez zasięgu. Zwraca stan listy po zmianach."""
    state = db.change_shared_list(list_id, [c.model_dump() for c in request.changes])
    if state is None:
        raise HTTPException(status_code=404, detail=NO_LIST)
    return state


class SavedListRequest(Body):
    name: str
    text: str
    overwrite: bool = False   # nadpisz listę o tej samej nazwie (bez zgody: błąd 409)


def _save_list(request: SavedListRequest, list_id: Optional[int] = None) -> dict:
    try:
        saved = db.save_list(request.name, request.text, list_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if saved is None:
        raise HTTPException(status_code=404, detail="Nie ma takiej zapisanej listy.")
    return saved


@app.get("/api/saved-lists")
def saved_lists():
    """Listy zakupów zapisane pod nazwą ("Co tydzień")."""
    return db.list_saved_lists()


@app.put("/api/saved-lists")
def put_saved_list(request: SavedListRequest):
    existing = db.find_saved_list(request.name)
    if existing and not request.overwrite:
        raise HTTPException(status_code=409, detail=f"Masz już listę „{existing['name']}”.")
    return _save_list(request)


@app.put("/api/saved-lists/{list_id}")
def update_saved_list(list_id: RowId, request: SavedListRequest):
    """Zmienia nazwę i treść zapisanej listy."""
    return _save_list(request, list_id)


@app.delete("/api/saved-lists/{list_id}")
def delete_saved_list(list_id: RowId):
    if not db.delete_saved_list(list_id):
        raise HTTPException(status_code=404, detail="Nie ma takiej zapisanej listy.")
    return {"ok": True}


@app.get("/api/hidden")
def list_hidden():
    return db.list_hidden()


@app.delete("/api/hidden/{deal_id}")
def unhide_deal(deal_id: str):
    if not db.unhide_deal(deal_id):
        raise HTTPException(status_code=404, detail="Ta oferta nie jest ukryta.")
    return {"ok": True}


# Strona: jeden plik HTML
@app.get("/", response_class=HTMLResponse)
def index_page(zakupy: Optional[str] = None):
    # Lista na telefonie ma się otworzyć w sklepie bez zasięgu: przeglądarka trzyma jej stronę przez tydzień.
    # (Service worker wymaga HTTPS, a w sieci domowej jest zwykłe HTTP). Resztę zawsze sprawdza na serwerze.
    headers = {"Cache-Control": "private, max-age=604800" if zakupy else "no-cache"}
    html, policy = INDEX.load()
    return HTMLResponse(html, headers={**headers, "Content-Security-Policy": policy})

