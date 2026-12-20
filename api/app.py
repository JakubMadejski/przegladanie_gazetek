from fastapi import FastAPI, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from typing import List, Optional
from pathlib import Path
from db.database import Database
from extractor.taxonomy import classify, kind_label
from models import CustomerBasketComparison, ProductDeal, StoreName, STORE_METADATA, WatchStatus
from agent.deal_hunter import DealHunterAgent

app = FastAPI(
    title="GazetkoAgent API",
    description="API porównywarki cen i promocji w polskich supermarketach",
    version="1.0.0"
)

# Włączamy CORS, aby strona na home.pl mogła bez problemu łączyć się z API Maca mini
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

db = Database()
agent = DealHunterAgent(db=db)
# Gazetki pobiera się ręcznie: python -m cli.main sync (API nie ściąga niczego samo)


class BasketRequest(BaseModel):
    query: str
    stores: Optional[List[str]] = None
    exclude_app: bool = False  # pomiń ceny wymagające aplikacji lub karty


@app.get("/api/stats")
def get_stats():
    """Zwraca statystyki bazy danych i podsumowanie sklepów."""
    stats = db.get_stats()
    stores_info = []
    for s_name in [s for s in StoreName if s.value in stats["store_counts"]]:
        meta = STORE_METADATA.get(s_name)
        count = stats["store_counts"].get(s_name.value, 0)
        validity = stats["store_validity"].get(s_name.value, {})
        stores_info.append({
            "name": s_name.value,
            "emoji": meta.logo_emoji if meta else "🏪",
            "loyalty_card": meta.loyalty_card_name if meta else None,
            "deals_count": count,
            "valid_from": validity.get("valid_from"),
            "valid_to": validity.get("valid_to")
        })
    return {
        "leaflets_count": stats["leaflets_count"],
        "deals_count": stats["deals_count"],
        "stores": stores_info
    }


@app.get("/api/suggestions")
def get_suggestions(q: str = Query(..., min_length=2)):
    """Zwraca podpowiedzi produktów do autouzupełniania podczas pisania."""
    suggestions = db.get_suggestions(q, limit=8)
    return {
        "query": q,
        "suggestions": suggestions
    }


@app.get("/api/search")
def search_deals(q: str = Query(..., min_length=2), store: Optional[str] = None):
    """Wyszukuje promocje dla podanego hasła (z automatyczną korektą literówek)."""
    target_store = None
    if store:
        for s in StoreName:
            if s.value.lower() == store.lower():
                target_store = s
                break

    term = q
    deals, corrected_query = db.search_deals_with_info(q, store=target_store, limit=60)
    term = corrected_query or q
    # Najpierw produkty tego rodzaju, o który chodzi ('parówki' → wędliny); reszta osobno
    deals, others = agent.same_kind(term, deals)
    kind = classify(term)
    groups = [g for g in db.search_group_offers(term, store=target_store)
              if not (kind and classify(g.title) not in (None, kind))]
    return {
        "query": q,
        "corrected_query": corrected_query,
        "kind": kind_label(kind) if kind else None,
        "results_count": len(deals),
        "deals": [d.model_dump() for d in deals[:30]],
        "other_deals": [d.model_dump() for d in others[:30]],
        "group_offers": [g.model_dump() for g in groups],
    }


@app.post("/api/basket", response_model=CustomerBasketComparison)
def compare_basket(request: BasketRequest):
    """Plan zakupów: gdzie kupić każdą pozycję z listy w promocji, a co kupić gdziekolwiek."""
    items = agent.parse_customer_query_to_items(request.query)
    if not items:
        raise HTTPException(status_code=400, detail="Nie udało się rozpoznać produktów w podanym zapytaniu.")

    target_stores = None
    if request.stores:
        target_stores = []
        for s_str in request.stores:
            for s_enum in StoreName:
                if s_enum.value.lower() == s_str.lower():
                    target_stores.append(s_enum)
                    break

    return agent.compare_basket(items, stores=target_stores, exclude_app=request.exclude_app)


class WatchRequest(BaseModel):
    query: str
    max_price: Optional[float] = None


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
    return agent.add_watch(query, request.max_price)


@app.delete("/api/watchlist/{watch_id}")
def remove_watch(watch_id: int):
    if not db.remove_watch(str(watch_id)):
        raise HTTPException(status_code=404, detail="Nie ma takiego obserwowanego produktu.")
    return {"ok": True}


class HideRequest(BaseModel):
    reason: Optional[str] = None


@app.post("/api/deals/{deal_id}/hide")
def hide_deal(deal_id: str, request: HideRequest = HideRequest()):
    """Ukrywa źle odczytaną ofertę — także po kolejnych synchronizacjach."""
    deal = db.hide_deal(deal_id, request.reason)
    if deal is None:
        raise HTTPException(status_code=404, detail="Nie ma takiej oferty.")
    return {"ok": True, "name": deal.name}


@app.get("/api/hidden")
def list_hidden():
    return db.list_hidden()


@app.delete("/api/hidden/{deal_id}")
def unhide_deal(deal_id: str):
    if not db.unhide_deal(deal_id):
        raise HTTPException(status_code=404, detail="Ta oferta nie jest ukryta.")
    return {"ok": True}


# Wbudowany frontend HTML serwowany bezpośrednio z Maca mini
@app.get("/", response_class=HTMLResponse)
def index_page():
    html_path = Path(__file__).resolve().parent.parent / "web" / "index.html"
    if html_path.exists():
        with open(html_path, "r", encoding="utf-8") as f:
            return f.read()
    return "<h1>GazetkoAgent API is running!</h1>"

