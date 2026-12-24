"""Alerty na telefon: co nowego (albo tańszego) dla obserwowanych produktów od ostatniej wysłanej wiadomości.

Po każdym pobraniu gazetek powstaje najwyżej jedna wiadomość na kanał. Zapamiętujemy, co naprawdę wysłano —
gdy wysyłka się nie uda, nic nie jest zapisywane jako wysłane i te same oferty pójdą przy następnym pobraniu
(o ile nadal obowiązują). Pamięć alertów jest w bazie: sklep, nazwa oferty, cena, daty; bez tematów i haseł.
"""
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Set, Tuple

from agent import alert_channels, apps
from agent.alert_channels import AlertError
from agent.deal_hunter import WEEKDAYS, DealHunterAgent, deal_size, open_stores
from db.database import Database, history_key
from models import BasketItemRequest, GroupOffer, ProductDeal, StoreName, WatchItem, condition_kind

log = logging.getLogger(__name__)

EPS = 0.005
MAX_PER_WATCH = 3        # więcej ofert jednego produktu to już lektura, nie powiadomienie
MAX_BYTES = 3500         # ntfy przyjmuje do 4 KB tekstu (dłuższy zamienia w załącznik)


@dataclass
class Offer:
    """Oferta (albo promocja na grupę) pasująca do obserwowanego produktu."""
    id: str
    watch: str
    store: StoreName
    key: str                      # po czym poznajemy tę samą ofertę przy kolejnym pobraniu
    price: Optional[float]        # None: promocja na grupę, np. „2+1 gratis”
    price_label: str
    name: str
    conditions: Optional[str]
    valid_from: Optional[date]
    valid_to: Optional[date]
    page: Optional[int]
    old_price: Optional[float] = None   # cena z poprzedniej wiadomości, gdy teraz jest taniej
    last_day: bool = False


@dataclass
class Batch:
    """Treść jednej wiadomości: nowe lub tańsze oferty i te, które dziś się kończą."""
    fresh: List[Offer] = field(default_factory=list)
    ending: List[Offer] = field(default_factory=list)
    known: List[Offer] = field(default_factory=list)                # widziane przed włączeniem alertów: nie wysyłamy
    watches: List[WatchItem] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.fresh or self.ending)


@dataclass
class Result:
    channel: str
    sent: bool
    text: str      # „2 nowe promocje” albo powód błędu


def _money(value: float) -> str:
    return f"{value:.2f} zł".replace(".", ",")


def _plural(n: int, one: str, few: str, many: str) -> str:
    form = one if n == 1 else few if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else many
    return f"{n} {form}"


def _iso(day: Optional[date]) -> str:
    return day.isoformat() if day else ""


# ---------- Pamięć wysłanych ofert ----------

class AlertState:
    """Co już wysłano danym kanałem (tabele tworzone dopiero, gdy ktoś włączy alerty)."""

    def __init__(self, db: Database, channel: str):
        self.db, self.channel = db, channel
        with db._connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS alert_offers (
                    channel TEXT NOT NULL, store TEXT NOT NULL, key TEXT NOT NULL, price REAL,
                    valid_from TEXT NOT NULL, valid_to TEXT NOT NULL, page INTEGER,
                    warned_to TEXT, saved_at TEXT NOT NULL,
                    PRIMARY KEY (channel, store, key, price, valid_from)
                )""")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS alert_watches (
                    channel TEXT NOT NULL, watch_id INTEGER NOT NULL, max_price REAL, PRIMARY KEY (channel, watch_id)
                )""")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS alert_log (
                    channel TEXT PRIMARY KEY, sent_at TEXT, sent_text TEXT, error_at TEXT, error TEXT
                )""")
            self.rows = [dict(r) for r in conn.execute("SELECT * FROM alert_offers WHERE channel = ?", (channel,))]
            self.watches = {r["watch_id"]: r["max_price"] for r in
                            conn.execute("SELECT * FROM alert_watches WHERE channel = ?", (channel,))}

    def find(self, offer: Offer) -> List[dict]:
        """Wcześniejsze wpisy tej samej promocji; przerwa między gazetkami oznacza już nową promocję.

        Nazwa po ponownym OCR bywa inna, więc ta sama strona, cena i data końca to też ta sama oferta.
        """
        start = _iso(offer.valid_from and offer.valid_from - timedelta(days=1))
        return [r for r in self.rows if r["store"] == offer.store.value
                and (r["key"] == offer.key or (offer.page and offer.price and r["page"] == offer.page
                                               and r["price"] and abs(r["price"] - offer.price) < EPS
                                               and r["valid_to"] == _iso(offer.valid_to)))
                and (not r["valid_to"] or r["valid_to"] >= start)]

    def save(self, batch: Batch, sent: bool, today: date) -> None:
        """Zapamiętuje oferty znane sprzed włączenia alertów, a po udanej wysyłce także wysłane."""
        now = datetime.now().isoformat(timespec="seconds")
        warned = {id(o) for o in batch.ending} if sent else set()
        with self.db._connection() as conn:
            for o in batch.known + (batch.fresh + batch.ending if sent else []):
                conn.execute("""
                    INSERT INTO alert_offers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT DO UPDATE SET valid_to = MAX(valid_to, excluded.valid_to), page = excluded.page,
                        warned_to = COALESCE(excluded.warned_to, warned_to)
                """, (self.channel, o.store.value, o.key, o.price if o.price is not None else 0.0, _iso(o.valid_from),
                      _iso(o.valid_to), o.page, _iso(o.valid_to) if id(o) in warned or (sent and o.last_day) else None, now))
            conn.executemany("INSERT OR REPLACE INTO alert_watches VALUES (?, ?, ?)",
                             [(self.channel, w.id, w.max_price) for w in batch.watches])
            conn.execute("DELETE FROM alert_offers WHERE valid_to != '' AND valid_to < ?",
                         (_iso(today - timedelta(days=60)),))

    def log_result(self, sent: bool, text: str) -> None:
        now = datetime.now().isoformat(timespec="minutes")
        with self.db._connection() as conn:
            conn.execute("INSERT OR IGNORE INTO alert_log (channel) VALUES (?)", (self.channel,))
            if sent:
                conn.execute("UPDATE alert_log SET sent_at = ?, sent_text = ?, error_at = NULL, error = NULL "
                             "WHERE channel = ?", (now, text, self.channel))
            else:
                conn.execute("UPDATE alert_log SET error_at = ?, error = ? WHERE channel = ?", (now, text, self.channel))

    def last_result(self) -> dict:
        with self.db._connection() as conn:
            r = conn.execute("SELECT * FROM alert_log WHERE channel = ?", (self.channel,)).fetchone()
        return dict(r) if r else {}

    def forget(self) -> None:
        """Po wyłączeniu kanału: po ponownym włączeniu zaczynamy od nowa, bez lawiny zaległych ofert."""
        with self.db._connection() as conn:
            for table in ("alert_offers", "alert_watches", "alert_log"):
                conn.execute(f"DELETE FROM {table} WHERE channel = ?", (self.channel,))


# ---------- Co wysłać ----------

def _from_deal(agent: DealHunterAgent, watch: WatchItem, d: ProductDeal) -> Offer:
    unit, size = deal_size(d)
    price = agent.watch_price(d)
    per_kg = "/kg" if d.sold_by_weight and d.unit_price else ""
    return Offer(id=d.id, watch=watch.query, store=d.store, name=d.name, conditions=d.conditions, price=round(price, 2),
                 key=f"{history_key(d.name)}|{f'{size:.2g}{unit}' if size else ''}", price_label=_money(price) + per_kg,
                 valid_from=d.valid_from, valid_to=d.valid_to, page=d.page_number)


def _from_group(watch: WatchItem, g: GroupOffer) -> Offer:
    return Offer(id=g.id, watch=watch.query, store=g.store, name=g.title, conditions=g.conditions, price=None,
                 key=f"grupa|{history_key(g.title)}|{history_key(g.mechanic)}", price_label=g.mechanic,
                 valid_from=g.valid_from, valid_to=g.valid_to, page=g.page_number)


def last_shopping_day(store: StoreName, valid_to: date) -> date:
    """Ostatni dzień, kiedy da się kupić: promocja „do niedzieli” niehandlowej kończy się w sobotę."""
    day = valid_to
    while not open_stores([store], day):
        day -= timedelta(days=1)
    return day


def watch_offers(agent: DealHunterAgent, watch: WatchItem, today: date) -> List[Offer]:
    """Oferty obserwowanego produktu z moich sklepów, w limicie ceny, które da się kupić dziś albo w najbliższy
    dzień zakupów (w święto: po świętach); od najtańszej. Bez cen z aplikacją, której klient nie ma, i za punkty."""
    settings = agent.db.get_settings()
    blocked = settings.no_app_stores
    out: Dict[str, Offer] = {}
    for day in sorted({today, agent.default_day(settings=settings)[0]}):
        stores = set(open_stores(settings.my_stores or list(StoreName), day))
        for d in apps.split(agent.find_candidates(BasketItemRequest(query=watch.query), day), blocked)[0]:
            if d.store in stores and (watch.max_price is None or agent.watch_price(d) <= watch.max_price + 1e-9):
                out.setdefault(d.id, _from_deal(agent, watch, d))
        if watch.max_price is None:   # „2+1 gratis” na całą grupę nie ma ceny, więc limitu nie da się sprawdzić
            for g in apps.split(agent.matching_group_offers(watch.query, day), blocked)[0]:
                if g.store in stores:
                    out.setdefault(g.id, _from_group(watch, g))
    return sorted(out.values(), key=lambda o: (o.price is None, o.price or 0, o.store.value))


def _continues(agent: DealHunterAgent, offer: Offer, today: date) -> bool:
    """Czy następna gazetka (już w bazie) przedłuża tę promocję w tej samej albo niższej cenie."""
    deal = agent.db.get_deal(offer.id)
    if deal is None:
        return False
    entries = agent.db.price_history([deal]).get((deal.store.value, history_key(deal.name)), [])
    usable = ("",) if deal.store in agent.blocked_apps() else ("", "aplikacja")   # za punkty to nie przedłużenie
    entries = [e for e in entries if condition_kind(e["conditions"]) in usable]
    return any(e["valid_from"] and today < e["valid_from"] <= offer.valid_to + timedelta(days=2)
               and e["promo_price"] <= deal.promo_price + EPS for e in entries)


def collect(agent: DealHunterAgent, state: AlertState, today: Optional[date] = None) -> Batch:
    """Nowe i tańsze oferty oraz ostrzeżenia „ostatni dzień”, których jeszcze nie wysłano tym kanałem."""
    today = today or date.today()
    batch = Batch(watches=agent.db.list_watches())
    taken: Set[Tuple] = set()
    for watch in batch.watches:
        # Pierwszy raz (nowy kanał, nowy produkt albo zmieniony limit): to, co klient już widział, nie jest nowością
        first_time = watch.id not in state.watches or state.watches[watch.id] != watch.max_price
        new_ids = agent.db.get_watch_seen(watch.id)[1] if first_time else set()
        for offer in watch_offers(agent, watch, today):
            identity = (offer.store, offer.key, offer.price, offer.valid_from)
            if identity in taken:   # „kawa” i „kawa lavazza” znajdują tę samą ofertę
                continue
            taken.add(identity)
            before = state.find(offer)
            started = offer.valid_from is None or offer.valid_from <= today
            offer.last_day = bool(started and offer.valid_to and last_shopping_day(offer.store, offer.valid_to) == today
                                  and not _continues(agent, offer, today))
            cheapest = min((r["price"] for r in before if r["price"]), default=None)
            cheaper = bool(offer.price and cheapest and offer.price < cheapest - EPS)
            if cheaper:
                offer.old_price = cheapest
            if cheaper or (not before and not (first_time and started and offer.id not in new_ids)):
                batch.fresh.append(offer)
                continue
            batch.known.append(offer)
            if offer.last_day and not any(r["warned_to"] == _iso(offer.valid_to) for r in before):
                batch.ending.append(offer)
    return batch


# ---------- Treść wiadomości ----------

def _line(offer: Offer, today: date) -> str:
    price = offer.price_label + (f" (wcześniej {_money(offer.old_price)})" if offer.old_price else "")
    notes = [offer.conditions] if offer.conditions else []
    if offer.valid_from and offer.valid_from > today:
        notes.append(f"od {WEEKDAYS[offer.valid_from.weekday()]} {offer.valid_from:%d.%m}")
    if offer.last_day:
        notes.append("ostatni dzień")
    elif offer.valid_to:
        notes.append(f"do {offer.valid_to:%d.%m}")
    name = offer.name if len(offer.name) <= 70 else offer.name[:68].rstrip(" ,") + "…"
    return f"• {offer.store.value} {price} – {name}" + (f" ({'; '.join(notes)})" if notes else "")


def _by_watch(offers: List[Offer], today: date) -> List[str]:
    lines, groups = [], {}
    for o in offers:
        groups.setdefault(o.watch, []).append(o)
    for watch, items in groups.items():
        lines.append(f"{watch}:")
        lines += [_line(o, today) for o in items[:MAX_PER_WATCH]]
        if len(items) > MAX_PER_WATCH:
            lines.append(f"  …i {len(items) - MAX_PER_WATCH} więcej")
    return lines


def summary(batch: Batch) -> str:
    parts = []
    if batch.fresh:
        parts.append(_plural(len(batch.fresh), "nowa promocja", "nowe promocje", "nowych promocji"))
    if batch.ending:
        parts.append(_plural(len(batch.ending), "promocja kończy się dziś", "promocje kończą się dziś",
                             "promocji kończy się dziś"))
    return ", ".join(parts)


def message(batch: Batch, names: bool, today: date) -> Tuple[str, str]:
    """(tytuł, treść); names=False — bez nazw produktów, tylko liczby i sklepy."""
    title = f"GazetkoAgent: {summary(batch)}"
    if not names:
        lines = [f"{label}: {', '.join(sorted({o.store.value for o in offers}))}."
                 for label, offers in (("Nowe promocje obserwowanych produktów", batch.fresh),
                                       ("Ostatni dzień promocji", batch.ending)) if offers]
        return title, "\n".join(lines + ["Szczegóły są w GazetkoAgent, w „Obserwowanych”."])
    lines = _by_watch(batch.fresh, today)
    if batch.ending:
        lines += ([""] if lines else []) + ["OSTATNI DZIEŃ"] + _by_watch(batch.ending, today)
    kept, size = [], 0
    for line in lines:
        size += len(line.encode()) + 1
        if size > MAX_BYTES:
            kept.append("…reszta jest w GazetkoAgent, w „Obserwowanych”.")
            break
        kept.append(line)
    return title, "\n".join(kept)


# ---------- Wysyłka ----------

def send_alerts(agent: DealHunterAgent, today: Optional[date] = None) -> List[Result]:
    """Wysyła najwyżej po jednej wiadomości włączonymi kanałami; błąd kanału to wynik, a nie wyjątek."""
    today = today or date.today()
    config = alert_channels.load_config()
    results = []
    for channel in alert_channels.enabled_channels(config):
        settings = config[channel]
        state = AlertState(agent.db, channel)
        batch = collect(agent, state, today)
        if not batch:
            state.save(batch, sent=False, today=today)
            continue
        title, body = message(batch, names=settings.get("names") is True, today=today)
        try:
            alert_channels.send(channel, settings, title, body)
        except AlertError as e:
            state.save(batch, sent=False, today=today)
            state.log_result(False, str(e))
            results.append(Result(channel, False, str(e)))
        else:
            state.save(batch, sent=True, today=today)
            state.log_result(True, summary(batch))
            results.append(Result(channel, True, summary(batch)))
    return results
