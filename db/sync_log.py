"""Kiedy ostatnio udało się pobrać gazetki każdego sklepu, czego brakuje i od kiedy — dla strony, terminala i logu."""
import json
from datetime import date, datetime, timedelta
from statistics import median
from typing import Dict, Iterable, List, Optional

from models import StoreName

from .database import Database
from .lock import sync_running

# Sklepy, których gazetki pobieramy (scrapers.manager.live_scrapers)
LIVE_STORES = (StoreName.BIEDRONKA, StoreName.LIDL, StoreName.DINO, StoreName.ZABKA, StoreName.ALDI,
               StoreName.NETTO, StoreName.STOKROTKA, StoreName.POLOMARKET)
# Po tylu dniach bez udanego pobrania ostrzegamy; jeden nieudany poranek jeszcze niczego nie psuje
STALE_DAYS = 2
RECENT_MAX = 14           # z tylu ostatnich dni liczymy, ile ofert sklep ma zwykle
USUAL_MIN_DAYS = 3
USUAL_MIN_OFFERS = 40
FAR_BELOW_USUAL = 0.25


def _now(now: Optional[datetime] = None) -> datetime:
    return (now or datetime.now()).replace(microsecond=0)


def _rows(db: Database) -> Dict[str, dict]:
    with db._connection() as conn:
        return {r["store"]: dict(r) for r in conn.execute("SELECT * FROM sync_status")}


def get_meta(db: Database, key: str) -> Optional[str]:
    with db._connection() as conn:
        r = conn.execute("SELECT value FROM sync_meta WHERE key = ?", (key,)).fetchone()
    return r["value"] if r else None


def set_meta(db: Database, key: str, value: Optional[str]) -> None:
    with db._connection() as conn:
        conn.execute("INSERT OR REPLACE INTO sync_meta VALUES (?, ?)", (key, value))


def run_started(db: Database, now: Optional[datetime] = None) -> None:
    set_meta(db, "started_at", _now(now).isoformat())
    set_meta(db, "finished_at", None)


def run_finished(db: Database, now: Optional[datetime] = None) -> None:
    set_meta(db, "finished_at", _now(now).isoformat())


def record(db: Database, store: StoreName, *, ok: bool, problem: Optional[str] = None, offers: Optional[int] = None,
           now: Optional[datetime] = None) -> None:
    """Wynik pobrania jednego sklepu. ok: przyszły nowe dane; problem: czego brakuje (także przy ok)."""
    at = _now(now).isoformat()
    old = _rows(db).get(store.value, {})
    recent: List[list] = json.loads(old.get("recent") or "[]")
    if ok and offers is not None:
        recent = ([r for r in recent if r[0] != at[:10]] + [[at[:10], offers]])[-RECENT_MAX:]
    since = (old.get("problem_since") or at) if problem else None
    with db._connection() as conn:
        conn.execute("INSERT OR REPLACE INTO sync_status (store, tried_at, ok, ok_at, problem, problem_since, recent) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (store.value, at, int(ok), at if ok else old.get("ok_at"), problem, since, json.dumps(recent)))


def usual_offers(db: Database, store: StoreName, today: Optional[date] = None) -> Optional[int]:
    """Ile ofert sklep miał zwykle w ostatnich dniach (None: za mało danych, żeby oceniać)."""
    today = (today or date.today()).isoformat()
    counts = [n for day, n in json.loads(_rows(db).get(store.value, {}).get("recent") or "[]") if day != today]
    usual = int(median(counts)) if len(counts) >= USUAL_MIN_DAYS else 0
    return usual if usual >= USUAL_MIN_OFFERS else None


def _last_leaflets(db: Database) -> Dict[str, str]:
    """Baza sprzed tej funkcji: ostatnie pobranie znamy tylko z gazetek."""
    with db._connection() as conn:
        return {r[0]: r[1] for r in conn.execute(
            "SELECT store, MAX(scraped_at) FROM leaflets WHERE scraped_at IS NOT NULL GROUP BY store")}


def _day(iso: str) -> str:
    return f"{iso[8:10]}.{iso[5:7]}"


def _names(states: Iterable[dict]) -> str:
    return ", ".join(s["name"] + (f" (od {_day(s['last_ok'])})" if s["last_ok"] else "") for s in states)


def health(db: Database, now: Optional[datetime] = None) -> dict:
    """Stan danych. `message` jest dla klienta i tylko wtedy, gdy naprawdę coś trzeba wiedzieć.

    state sklepu: ok; partial — są nowe dane, ale niepełne; failed — ostatnia próba nieudana;
    stale — nikt nie próbował od STALE_DAYS dni; never — jeszcze nigdy nie pobrano.
    """
    now = _now(now)
    limit = (now - timedelta(days=STALE_DAYS)).isoformat()
    rows, leaflets = _rows(db), _last_leaflets(db)
    stores = []
    for store in LIVE_STORES:
        row = rows.get(store.value, {})
        last_ok = row.get("ok_at") or leaflets.get(store.value)
        tried = row.get("tried_at") or last_ok
        problem = row.get("problem")
        if not last_ok:
            state = "failed" if problem else "never"
        elif row and not row["ok"]:
            state = "failed"
        elif last_ok < limit:
            state = "stale"
        else:
            state = "partial" if problem else "ok"
        stores.append({"name": store.value, "state": state, "last_ok": last_ok, "last_try": tried, "problem": problem,
                       "since": (last_ok if state in ("failed", "stale") else None) or row.get("problem_since"),
                       "old": not last_ok or last_ok < limit})
    started, finished = get_meta(db, "started_at"), get_meta(db, "finished_at")
    running = sync_running(db.db_path)
    interrupted = bool(started and not finished and not running)
    last_ok = max((s["last_ok"] for s in stores if s["last_ok"]), default=None)
    settings = db.get_settings()   # sklepy, do których klient nie chodzi, nie są powodem do ostrzeżenia
    chosen = {s.value for s in settings.my_stores + settings.regular_stores} if settings.my_stores else None
    mine = [s for s in stores if chosen is None or s["name"] in chosen] or stores
    old = [s for s in mine if s["old"]]
    message = None
    if last_ok is None:
        message = "Gazetki nie były jeszcze pobrane."
    elif len(old) == len(mine):
        reasons = {s["problem"] for s in old}
        why = reasons.pop() if len(reasons) == 1 else None
        last = max((s["last_ok"] for s in old if s["last_ok"]), default=None)
        message = (f"Gazetki ostatnio pobrano {_day(last)}" if last else "Gazetek Twoich sklepów nie udało się jeszcze pobrać") + (f" ({why})" if why else "") + ". Nowsze promocje mogą być niewidoczne."
    elif old:
        message = f"Bez nowych gazetek: {_names(old)}. Pokazujemy ostatnie znane oferty."
    if running and message:
        message += " Właśnie trwa pobieranie."
    return {"level": "warn" if message else "ok", "message": message, "last_ok": last_ok, "last_try": started or last_ok,
            "running": running, "interrupted": interrupted, "stores": stores}


def to_retry(db: Database, since: datetime) -> List[StoreName]:
    """Sklepy bez pełnych danych od podanej chwili — dla kolejnych prób tego samego dnia.

    Także te, w których ofert było mało: sklep mógł wrzucić gazetkę dopiero po naszym porannym pobraniu.
    """
    rows, at = _rows(db), _now(since).isoformat()
    return [s for s in LIVE_STORES
            if (rows.get(s.value, {}).get("ok_at") or "") < at or rows[s.value]["problem"]]
