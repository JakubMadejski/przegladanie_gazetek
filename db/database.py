import json
import os
import re
import sqlite3
import threading
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Generator, Iterable, List, Optional, Set, Tuple
from models import GroupOffer, Leaflet, ProductDeal, StoreName, UserSettings, WatchItem, is_app_condition, points_cost

from extractor.synonyms import SYNONYM_GROUPS, expand_search_terms, kind_brands, same_thing
from extractor.fuzzy import correct_query_typos, find_best_typo_match
from extractor.taxonomy import classify

# GAZETKI_DB: inne miejsce bazy (testy nigdy nie dotykają prawdziwej)
DEFAULT_DB_PATH = Path(os.environ.get("GAZETKI_DB") or Path(__file__).resolve().parent.parent / "data" / "gazetki.db")

# Ile sekund czekać, gdy inny proces (sync) właśnie zapisuje. Zostajemy przy zwykłym dzienniku SQLite, bez WAL:
# baza bywa kopiowana jako jeden plik, a WAL nie działa bezpiecznie, gdy dzieli ją Mac z kontenerem.
BUSY_TIMEOUT_S = 15

# Wspólna lista na telefonach: ile pozycji można dopisać i ile usuniętych pamiętamy (żeby spóźnione
# "dopisz" z telefonu bez zasięgu nie przywróciło czegoś, co inni już usunęli)
OWN_ITEMS_MAX = 100
OWN_ITEMS_EVER_MAX = 500
# Zapas dla zwykłych ludzi, a zepsuty albo obcy program nie zapcha dysku
SHARED_LISTS_MAX = 500
SAVED_LISTS_MAX = 100
WATCHES_MAX = 100

# Oferta bez daty końca obowiązuje najwyżej tyle dni od pobrania gazetki
UNDATED_DAYS = 7


def one_transaction(method):
    """Cała metoda w jednej transakcji: albo zapisze się wszystko, albo nic (także to, co wołają metody w środku)."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._transaction():
            return method(self, *args, **kwargs)
    return wrapper


# Dopasowanie od początku słowa: 'ser' trafia w 'ser gouda', ale nie w 'banany deserowe'
WORD_MATCH_SQL = "(' ' || REPLACE(REPLACE(normalized_name, '-', ' '), '/', ' ')) LIKE ?"


def word_pattern(term: str) -> str:
    return f"% {term}%"


# Polskie końcówki odmiany: 'kurczak' → 'kurczaka', 'banan' → 'banany'; ale 'cukier' ≠ 'cukierki'
INFLECTION_SUFFIXES = {"", "a", "u", "y", "i", "e", "o", "ie", "em", "om", "ow", "ach", "ami"}
SOFT_SUFFIXES = {"ia", "iu", "iem", "iom", "iami"}


def _word_matches(token: str, token_orig: str, word: str) -> bool:
    if token == word:
        return True
    suffix = token[len(word):]
    # 'karp' → 'karpia', 'łosoś' → 'łososia' (miękkie końcówki tylko dla dłuższych słów: 'ser' ≠ 'seria')
    soft = suffix in SOFT_SUFFIXES and len(word) >= 4
    if not token.startswith(word) or (suffix not in INFLECTION_SUFFIXES and not soft):
        return False
    # Krótkie słowa: polskie znaki rozróżniają znaczenie ('mak' to nie 'mąka')
    return len(word) > 4 or strip_accents_simple(token_orig[:len(word)]) == token_orig[:len(word)]


def _has_all_words(normalized_name: str, words: List[str], name: Optional[str] = None) -> bool:
    if name:
        originals = [t for t in re.split(r"[^\w]+", name.lower()) if t]
        tokens = [strip_accents_simple(t) for t in originals]
    else:
        tokens = (normalized_name or "").replace("-", " ").replace("/", " ").split()
        originals = tokens
    return all(any(_word_matches(t, o, w) for t, o in zip(tokens, originals)) for w in words)


# Odmiana w zapytaniu: '500 g karpia' → 'karp', 'filet z kurczaka' → 'kurczak'
QUERY_SUFFIXES = ("ami", "ach", "ow", "em", "om", "ia", "ie", "a", "u", "y", "i", "e")


def word_forms(word: str) -> List[str]:
    """Słowo z zapytania i jego możliwe formy podstawowe (bez końcówki odmiany)."""
    forms = [word]
    if len(word) >= 5:
        for suf in QUERY_SUFFIXES:
            if word.endswith(suf) and len(word) - len(suf) >= 4:
                forms.append(word[:-len(suf)])
    return forms


def _matches_query_word(normalized_name: str, name: str, word: str) -> bool:
    """Słowo z zapytania w nazwie: forma odmieniona dokładnie ('pomidorów' ≠ 'pomidorowa'),
    forma podstawowa z końcówkami ('pomidor' → 'pomidory')."""
    forms = word_forms(word)
    tokens = [strip_accents_simple(t) for t in re.split(r"[^\w]+", (name or normalized_name).lower()) if t]
    if any(w in tokens for w in same_thing(word)):
        return True
    if len(forms) == 1:
        return _has_all_words(normalized_name, [word], name)
    return word in tokens or any(_has_all_words(normalized_name, [f], name) for f in forms[1:])


def _close_forms(a: str, b: str) -> bool:
    """Czy dwa słowa to odmiany tego samego ('jaja'/'jajka', 'kawa'/'kawy'), a nie różne słowa ('mięso'/'mielone')."""
    cp = 0
    for x, y in zip(a, b):
        if x != y:
            break
        cp += 1
    return cp >= 4 or (cp >= 3 and min(len(a), len(b)) <= 4)


def _stem(word: str) -> str:
    """Rdzeń do luźnego porównania liczby mnogiej i pojedynczej: 'kawy'/'kawa' → 'kaw', 'parówki' → 'parówk'."""
    for suf in sorted(QUERY_SUFFIXES + ("o",), key=len, reverse=True):
        if word.endswith(suf) and len(word) - len(suf) >= 3:
            return word[:-len(suf)]
    return word


def with_item_keys(payload: dict, fresh: bool = False) -> dict:
    """Lista na telefon z kluczem przy każdej pozycji: "sklep:pozycja" albo "any:pozycja".

    Tak samo telefony numerowały pozycje, zanim klucze trafiły do listy — dzięki temu pasują do siebie
    stare listy, stare odhaczenia i nowa strona. Klucz już zapisany w liście zostaje;
    fresh: nowa lista, klucze nadajemy od zera (cokolwiek przysłano).
    """
    def key(saved, group, i: int) -> str:
        return saved if saved and not fresh else f"{group}:{i}"

    stores = []
    for si, trip in enumerate(payload.get("stores") or []):
        items = trip.get("items")
        if isinstance(items, list):
            items = [{**it, "key": key(it.get("key"), si, ii)} if isinstance(it, dict) else it
                     for ii, it in enumerate(items)]
            trip = {**trip, "items": items}
        stores.append(trip)
    anywhere = [f"any:{i}" for i in range(len(payload.get("anywhere") or []))]
    return {**payload, "stores": stores, "anywhere_keys": (not fresh and payload.get("anywhere_keys")) or anywhere}


def item_keys(payload: dict) -> Set[str]:
    payload = with_item_keys(payload)
    keys = {it["key"] for trip in payload["stores"] for it in (trip.get("items") or []) if isinstance(it, dict)}
    return keys | set(payload["anywhere_keys"])


def strip_accents_simple(text: str) -> str:
    return unicodedata.normalize("NFKD", text.replace("ł", "l").replace("Ł", "L")).encode("ascii", "ignore").decode()


def history_key(name: str) -> str:
    """Klucz produktu w historii cen: nazwa bez polskich znaków, interpunkcji i podwójnych spacji."""
    return " ".join(t for t in re.split(r"[^\w]+", normalize_polish_text(name)) if t)


def normalize_polish_text(text: str) -> str:
    """Usuwa polskie znaki diakrytyczne i normalizuje tekst do prostego wyszukiwania."""
    if not text:
        return ""
    text = text.lower().strip()
    replacements = {
        'ą': 'a', 'ć': 'c', 'ę': 'e', 'ł': 'l', 'ń': 'n',
        'ó': 'o', 'ś': 's', 'ź': 'z', 'ż': 'z'
    }
    for pl, lat in replacements.items():
        text = text.replace(pl, lat)
    text = unicodedata.normalize('NFKD', text)
    cleaned = ''.join(c for c in text if not unicodedata.combining(c))
    cleaned = ''.join(c if c.isalnum() or c.isspace() else ' ' for c in cleaned)
    return ' '.join(cleaned.split())


class Database:
    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = db_path or DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()   # połączenie otwartej transakcji (osobne dla każdego wątku)
        self._init_db()

    @contextmanager
    def _connection(self) -> Generator[sqlite3.Connection, None, None]:
        outer = getattr(self._local, "conn", None)
        if outer is not None:   # w środku _transaction(): zatwierdzi ją dopiero najbardziej zewnętrzny poziom
            yield outer
            return
        conn = sqlite3.connect(self.db_path, timeout=BUSY_TIMEOUT_S)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def _transaction(self) -> Generator[sqlite3.Connection, None, None]:
        """Wszystkie _connection() w środku to jedno połączenie i jedna transakcja."""
        with self._connection() as conn:
            if getattr(self._local, "conn", None) is not None:
                yield conn
                return
            self._local.conn = conn
            try:
                yield conn
            finally:
                self._local.conn = None

    def _init_db(self):
        with self._connection() as conn:
            cur = conn.cursor()
            
            # Tabela gazetek
            cur.execute("""
                CREATE TABLE IF NOT EXISTS leaflets (
                    id TEXT PRIMARY KEY,
                    store TEXT NOT NULL,
                    title TEXT NOT NULL,
                    valid_from TEXT,
                    valid_to TEXT,
                    cover_image_url TEXT,
                    source_url TEXT NOT NULL,
                    pdf_url TEXT,
                    pages_count INTEGER DEFAULT 0,
                    scraped_at TEXT
                )
            """)

            # Tabela promocji / produktów
            cur.execute("""
                CREATE TABLE IF NOT EXISTS product_deals (
                    id TEXT PRIMARY KEY,
                    leaflet_id TEXT NOT NULL,
                    store TEXT NOT NULL,
                    name TEXT NOT NULL,
                    normalized_name TEXT NOT NULL,
                    category TEXT,
                    brand TEXT,
                    promo_price REAL NOT NULL,
                    regular_price REAL,
                    discount_percent REAL,
                    unit TEXT,
                    unit_price REAL,
                    conditions TEXT,
                    valid_from TEXT,
                    valid_to TEXT,
                    page_number INTEGER,
                    image_url TEXT,
                    raw_text TEXT,
                    is_promo INTEGER DEFAULT 1,
                    sold_by_weight INTEGER DEFAULT 0,
                    FOREIGN KEY (leaflet_id) REFERENCES leaflets(id) ON DELETE CASCADE
                )
            """)

            # Baza ze starszej wersji programu: dokładamy brakujące kolumny (błąd zapisu nie może przejść po cichu)
            present = {r["name"] for r in cur.execute("PRAGMA table_info(product_deals)")}
            for column in ("is_promo INTEGER DEFAULT 1", "sold_by_weight INTEGER DEFAULT 0", "source_box TEXT",
                           "pack_count INTEGER", "unconfirmed INTEGER DEFAULT 0", "low_30 REAL", "size_label TEXT",
                           "thumb_box TEXT"):
                if column.split()[0] not in present:
                    cur.execute(f"ALTER TABLE product_deals ADD COLUMN {column}")

            cur.execute("""
                CREATE TABLE IF NOT EXISTS group_offers (
                    id TEXT PRIMARY KEY,
                    leaflet_id TEXT NOT NULL,
                    store TEXT NOT NULL,
                    title TEXT NOT NULL,
                    mechanic TEXT NOT NULL,
                    conditions TEXT,
                    valid_from TEXT,
                    valid_to TEXT,
                    page_number INTEGER
                )
            """)
            # Obserwowane produkty użytkownika — sync ich nie kasuje
            cur.execute("""
                CREATE TABLE IF NOT EXISTS watchlist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    query TEXT NOT NULL,
                    norm_query TEXT NOT NULL UNIQUE,
                    max_price REAL,
                    created_at TEXT,
                    seen_ids TEXT NOT NULL DEFAULT '[]',
                    new_ids TEXT NOT NULL DEFAULT '[]'
                )
            """)
            # Oferty ukryte przez użytkownika (zła cena z OCR itp.) — sync ich nie przywraca
            cur.execute("""
                CREATE TABLE IF NOT EXISTS hidden_deals (
                    deal_id TEXT PRIMARY KEY,
                    store TEXT NOT NULL,
                    name TEXT NOT NULL,
                    reason TEXT,
                    hidden_at TEXT,
                    deal_json TEXT NOT NULL
                )
            """)
            # Listy zakupów wysłane na telefon (plan zapisany pod krótkim id)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS shared_lists (
                    id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
            """)
            # Wspólne odhaczenia i dopisane pozycje listy na telefonie. label: tylko pozycje dopisane na telefonie;
            # changes: ostatnie zmiany (id), żeby ponowione wysłanie nie zadziałało drugi raz
            cur.execute("""
                CREATE TABLE IF NOT EXISTS shared_list_items (
                    list_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    done INTEGER NOT NULL DEFAULT 0,
                    label TEXT,
                    deleted INTEGER NOT NULL DEFAULT 0,
                    changes TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (list_id, key)
                )
            """)
            # Zapisane listy zakupów ("Co tydzień") — sync ich nie kasuje
            cur.execute("""
                CREATE TABLE IF NOT EXISTS saved_lists (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    norm_name TEXT NOT NULL UNIQUE,
                    text TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            # Ustawienia klienta (moje sklepy, próg opłacalności dodatkowej wizyty)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            # Historia cen: każda oferta widziana przy pobieraniu gazetek (produkt = sklep + nazwa)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS price_history (
                    store TEXT NOT NULL,
                    key TEXT NOT NULL,
                    name TEXT NOT NULL,
                    promo_price REAL NOT NULL,
                    unit_price REAL,
                    conditions TEXT,
                    valid_from TEXT NOT NULL DEFAULT '',
                    valid_to TEXT,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    PRIMARY KEY (store, key, promo_price, valid_from)
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_deals_store ON product_deals(store)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_deals_normalized ON product_deals(normalized_name)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_deals_promo_price ON product_deals(promo_price)")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sync_status (
                    store TEXT PRIMARY KEY,
                    tried_at TEXT NOT NULL,
                    ok INTEGER NOT NULL,
                    ok_at TEXT,
                    problem TEXT,
                    problem_since TEXT,
                    recent TEXT NOT NULL DEFAULT '[]'
                )
            """)
            conn.execute("CREATE TABLE IF NOT EXISTS sync_meta (key TEXT PRIMARY KEY, value TEXT)")
            # Wyszukiwanie pełnotekstowe z pierwszej wersji: nic z niego nie czyta, a podwajało zapis ofert
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'deals_fts'").fetchone():
                conn.execute("DROP TABLE deals_fts")

    def save_leaflet(self, leaflet: Leaflet):
        with self._connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT OR REPLACE INTO leaflets (
                    id, store, title, valid_from, valid_to, cover_image_url,
                    source_url, pdf_url, pages_count, scraped_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                leaflet.id,
                leaflet.store.value,
                leaflet.title,
                leaflet.valid_from.isoformat() if leaflet.valid_from else None,
                leaflet.valid_to.isoformat() if leaflet.valid_to else None,
                leaflet.cover_image_url,
                leaflet.source_url,
                leaflet.pdf_url,
                leaflet.pages_count,
                leaflet.scraped_at
            ))

    def save_deals(self, deals: List[ProductDeal]):
        hidden = self.hidden_ids()
        deals = [d for d in deals if d.id not in hidden]
        if not deals:
            return

        with self._connection() as conn:
            cur = conn.cursor()
            for deal in deals:
                norm_name = deal.normalized_name or normalize_polish_text(deal.name)
                cur.execute("""
                    INSERT OR REPLACE INTO product_deals (
                        id, leaflet_id, store, name, normalized_name, category,
                        brand, promo_price, regular_price, discount_percent,
                        unit, unit_price, conditions, valid_from, valid_to,
                        page_number, image_url, raw_text, is_promo, sold_by_weight, source_box, pack_count,
                        unconfirmed, low_30, size_label, thumb_box
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    deal.id,
                    deal.leaflet_id,
                    deal.store.value,
                    deal.name,
                    norm_name,
                    deal.category,
                    deal.brand,
                    deal.promo_price,
                    deal.regular_price,
                    deal.discount_percent,
                    deal.unit,
                    deal.unit_price,
                    deal.conditions,
                    deal.valid_from.isoformat() if deal.valid_from else None,
                    deal.valid_to.isoformat() if deal.valid_to else None,
                    deal.page_number,
                    deal.image_url,
                    deal.raw_text,
                    1 if deal.is_promo else 0,
                    1 if deal.sold_by_weight else 0,
                    deal.source_box,
                    deal.pack_count,
                    1 if deal.unconfirmed else 0,
                    deal.low_30,
                    deal.size_label,
                    deal.thumb_box,
                ))

    @one_transaction
    def replace_store_data(self, store: StoreName, leaflets: List[Leaflet], deals: List[ProductDeal],
                           group_offers: Optional[List[GroupOffer]] = None):
        """Zastępuje wszystkie gazetki i oferty sklepu nowymi (stare gazetki znikają z bazy)."""
        with self._connection() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM product_deals WHERE store = ?", (store.value,))
            cur.execute("DELETE FROM leaflets WHERE store = ?", (store.value,))
            cur.execute("DELETE FROM group_offers WHERE store = ?", (store.value,))
        for leaflet in leaflets:
            self.save_leaflet(leaflet)
        self.save_deals(deals)
        self.save_group_offers(group_offers or [])
        self.record_prices(deals)

    def get_leaflets(self, store: StoreName) -> List[Leaflet]:
        with self._connection() as conn:
            rows = conn.execute("SELECT * FROM leaflets WHERE store = ? ORDER BY valid_from, id", (store.value,)).fetchall()
        return [Leaflet(**dict(r)) for r in rows]

    def purge_expired(self, today: Optional[date] = None) -> int:
        """Usuwa oferty i gazetki, których ważność minęła — także sklepów, których sync się nie udał."""
        today = today or date.today()
        day, undated = today.isoformat(), (today - timedelta(days=UNDATED_DAYS)).isoformat()
        with self._connection() as conn:
            removed = conn.execute("DELETE FROM product_deals WHERE valid_to < ?", (day,)).rowcount
            # Bez daty końca: tydzień od pobrania gazetki, inaczej zostałyby na zawsze, gdy sklep przestanie się pobierać
            removed += conn.execute("DELETE FROM product_deals WHERE valid_to IS NULL AND leaflet_id IN "
                                    "(SELECT id FROM leaflets WHERE scraped_at < ?)", (undated,)).rowcount
            conn.execute("DELETE FROM group_offers WHERE valid_to < ?", (day,))
            conn.execute("DELETE FROM leaflets WHERE valid_to < ? "
                         "AND id NOT IN (SELECT leaflet_id FROM product_deals)", (day,))
        return removed

    def save_shared_list(self, payload: dict, keep_days: int = 30) -> str:
        """Zapisuje listę zakupów na telefon i zwraca jej krótkie id (stare listy znikają po miesiącu)."""
        import secrets
        list_id = secrets.token_urlsafe(6)
        now = datetime.now()
        with self._connection() as conn:
            conn.execute("DELETE FROM shared_lists WHERE created_at < ?",
                         ((now - timedelta(days=keep_days)).isoformat(timespec="seconds"),))
            conn.execute("DELETE FROM shared_list_items WHERE list_id NOT IN (SELECT id FROM shared_lists)")
            if conn.execute("SELECT COUNT(*) FROM shared_lists").fetchone()[0] >= SHARED_LISTS_MAX:
                raise ValueError(f"Jest już {SHARED_LISTS_MAX} list na telefon z ostatnich {keep_days} dni. Użyj jednej z nich.")
            conn.execute("INSERT INTO shared_lists (id, created_at, payload) VALUES (?, ?, ?)",
                         (list_id, now.isoformat(timespec="seconds"),
                          json.dumps(with_item_keys(payload, fresh=True), ensure_ascii=False)))
        return list_id

    def get_settings(self) -> UserSettings:
        with self._connection() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        known = {s.value for s in StoreName}
        good: dict = {}
        for r in rows:   # jedna zła wartość nie może skasować pozostałych ustawień
            key = r["key"]
            if key not in UserSettings.model_fields:
                continue
            try:
                value = json.loads(r["value"])
                if key in ("my_stores", "regular_stores", "no_app_stores"):   # sklep usunięty z aplikacji
                    value = [v for v in value if v in known]
                UserSettings(**{key: value})
            except (ValueError, TypeError):
                continue
            good[key] = value
        return UserSettings(**good)

    def save_settings(self, settings: UserSettings) -> UserSettings:
        data = settings.model_dump(mode="json")
        with self._connection() as conn:
            for key, value in data.items():
                conn.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                             "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                             (key, json.dumps(value, ensure_ascii=False)))
        return settings

    def get_shared_list(self, list_id: str) -> Optional[dict]:
        with self._connection() as conn:
            r = conn.execute("SELECT payload, created_at FROM shared_lists WHERE id = ?", (list_id,)).fetchone()
        if not r:
            return None
        return {**with_item_keys(json.loads(r["payload"])), "id": list_id, "created_at": r["created_at"]}

    def shared_list_state(self, list_id: str) -> Optional[dict]:
        """Co jest w koszyku i co dopisano na telefonach: {"done": [klucze], "own": [{key, label}]}."""
        with self._connection() as conn:
            if not conn.execute("SELECT 1 FROM shared_lists WHERE id = ?", (list_id,)).fetchone():
                return None
            rows = conn.execute("SELECT key, done, label FROM shared_list_items WHERE list_id = ? AND NOT deleted "
                                "ORDER BY rowid", (list_id,)).fetchall()
        return {"done": [r["key"] for r in rows if r["done"]],
                "own": [{"key": r["key"], "label": r["label"]} for r in rows if r["label"] is not None]}

    def change_shared_list(self, list_id: str, changes: List[dict]) -> Optional[dict]:
        """Zapisuje zmiany z telefonu i zwraca stan listy (jak shared_list_state) oraz odrzucone pozycje.

        Zmiana dotyczy jednej pozycji: {id, key, label?, done?, removed?}, więc dwie osoby odhaczające różne
        produkty niczego sobie nie nadpiszą. Przy tej samej pozycji wygrywa zmiana, która dotarła później.
        Zmiany nieznanych albo usuniętych pozycji pomijamy: błąd zablokowałby całą kolejkę telefonu.
        """
        rejected = []
        with self._transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")   # od razu blokada zapisu: niżej najpierw czytamy, potem zapisujemy
            r = conn.execute("SELECT payload FROM shared_lists WHERE id = ?", (list_id,)).fetchone()
            if not r:
                return None
            planned = item_keys(json.loads(r["payload"]))
            for change in changes:
                error = self._change_shared_item(conn, list_id, planned, change)
                if error:
                    rejected.append({"key": change["key"], "message": error})
            return {**self.shared_list_state(list_id), "rejected": rejected}

    @staticmethod
    def _change_shared_item(conn: sqlite3.Connection, list_id: str, planned: Set[str], change: dict) -> Optional[str]:
        key, label = change["key"], change.get("label")
        row = conn.execute("SELECT done, label, deleted, changes FROM shared_list_items WHERE list_id = ? AND key = ?",
                           (list_id, key)).fetchone()
        if row is None and key not in planned:
            if label is None or change.get("removed"):
                return None
            live, ever = conn.execute("SELECT COALESCE(SUM(NOT deleted), 0), COUNT(*) FROM shared_list_items "
                                      "WHERE list_id = ? AND label IS NOT NULL", (list_id,)).fetchone()
            if live >= OWN_ITEMS_MAX or ever >= OWN_ITEMS_EVER_MAX:
                return f"Do listy można dopisać najwyżej {OWN_ITEMS_MAX} pozycji."
        own = key not in planned
        past = row["changes"].split() if row else []
        if change["id"] in past or (row and row["deleted"]):
            return None
        done = row["done"] if row and change.get("done") is None else int(bool(change.get("done")))
        conn.execute("INSERT INTO shared_list_items (list_id, key, done, label, deleted, changes) "
                     "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(list_id, key) DO UPDATE SET "
                     "done = excluded.done, deleted = excluded.deleted, changes = excluded.changes",
                     (list_id, key, done, label if own else None, int(own and bool(change.get("removed"))),
                      " ".join((past + [change["id"]])[-20:])))
        return None

    def record_prices(self, deals: List[ProductDeal], seen: Optional[date] = None):
        """Dopisuje oferty do historii cen (ta sama oferta przy kolejnym pobraniu tylko odświeża last_seen)."""
        hidden = self.hidden_ids()
        seen_iso = (seen or date.today()).isoformat()
        rows = [(d.store.value, history_key(d.name), d.name, round(d.promo_price, 2), d.unit_price, d.conditions,
                 d.valid_from.isoformat() if d.valid_from else "", d.valid_to.isoformat() if d.valid_to else None,
                 seen_iso, seen_iso) for d in deals if d.id not in hidden and d.is_promo]
        with self._connection() as conn:
            conn.executemany("""
                INSERT INTO price_history (store, key, name, promo_price, unit_price, conditions, valid_from, valid_to,
                                           first_seen, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (store, key, promo_price, valid_from) DO UPDATE SET
                    last_seen = excluded.last_seen, valid_to = excluded.valid_to, conditions = excluded.conditions
            """, rows)
            # Oferta, która się jeszcze nie zaczęła, a ma teraz inną cenę: poprawiony błąd odczytu; tej ceny nikt nie zapłacił
            now: dict = {}
            for r in rows:
                if r[6] > seen_iso:
                    now.setdefault((r[0], r[1], r[6]), set()).add(r[3])
            stored = conn.execute("SELECT store, key, valid_from, promo_price FROM price_history WHERE valid_from > ?", (seen_iso,)).fetchall()
            wrong = [(r["store"], r["key"], r["valid_from"], r["promo_price"]) for r in stored
                     if r["promo_price"] not in now.get((r["store"], r["key"], r["valid_from"]), {r["promo_price"]})]
            conn.executemany("DELETE FROM price_history WHERE store = ? AND key = ? AND valid_from = ? AND promo_price = ?", wrong)

    def price_history(self, deals: List[ProductDeal]) -> dict:
        """{(sklep, klucz): [wpisy historii]} dla podanych ofert — jednym zapytaniem."""
        keys = {(d.store.value, history_key(d.name)) for d in deals}
        if not keys:
            return {}
        out: dict = {k: [] for k in keys}
        with self._connection() as conn:
            for store in {s for s, _ in keys}:
                names = [k for s, k in keys if s == store]
                for i in range(0, len(names), 400):
                    chunk = names[i:i + 400]
                    rows = conn.execute(
                        f"SELECT * FROM price_history WHERE store = ? AND key IN ({','.join('?' * len(chunk))})",
                        [store] + chunk).fetchall()
                    for r in rows:
                        out[(store, r["key"])].append({
                            "name": r["name"], "promo_price": r["promo_price"], "unit_price": r["unit_price"],
                            "conditions": r["conditions"],
                            "valid_from": date.fromisoformat(r["valid_from"]) if r["valid_from"] else None,
                            "valid_to": date.fromisoformat(r["valid_to"]) if r["valid_to"] else None,
                            "first_seen": date.fromisoformat(r["first_seen"]),
                        })
        return out

    def product_history(self, query: str, limit: int = 200) -> List[dict]:
        """Cała historia cen produktów, których nazwa zawiera wszystkie słowa zapytania (do 'historia masło')."""
        words = [w for w in history_key(query).split() if len(w) > 1]
        if not words:
            return []
        where = " AND ".join(["(' ' || key) LIKE ?"] * len(words))
        with self._connection() as conn:
            rows = conn.execute(f"SELECT * FROM price_history WHERE {where} ORDER BY store, key, valid_from",
                                [f"% {w}%" for w in words]).fetchall()
        return [dict(r) for r in rows[:limit]]

    def save_group_offers(self, offers: List[GroupOffer]):
        with self._connection() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO group_offers (id, leaflet_id, store, title, mechanic, conditions, "
                "valid_from, valid_to, page_number) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(o.id, o.leaflet_id, o.store.value, o.title, o.mechanic, o.conditions,
                  o.valid_from.isoformat() if o.valid_from else None,
                  o.valid_to.isoformat() if o.valid_to else None, o.page_number) for o in offers])

    def search_group_offers(self, query: str, store: Optional[StoreName] = None) -> List[GroupOffer]:
        """Promocje "wszystkie X" pasujące do zapytania: 'kawa' → 'Wszystkie kawy Lavazza'."""
        words = [w for w in re.split(r"[^\w]+", query.lower()) if len(w) >= 3]
        if not words:
            return []
        today = date.today().isoformat()
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT * FROM group_offers WHERE (valid_to IS NULL OR valid_to >= ?)"
                + (" AND store = ?" if store else "") + " ORDER BY store, title",
                (today, store.value) if store else (today,)).fetchall()
        # Każde słowo z zapytania: rdzeń albo synonim ('jajka' → 'jaja'), bez polskich znaków
        wanted = []
        for w in words:
            w = strip_accents_simple(w)
            alts = {_stem(w)} | {_stem(t) for t in expand_search_terms(w)
                                 if len(t) >= 3 and " " not in t and t[:3] == w[:3]}
            wanted.append(alts)
        out = []
        for r in rows:
            stems = {_stem(strip_accents_simple(t)) for t in re.split(r"[^\w]+", r["title"].lower()) if t}
            if all(alts & stems for alts in wanted):
                out.append(GroupOffer(
                    id=r["id"], leaflet_id=r["leaflet_id"], store=StoreName(r["store"]), title=r["title"],
                    mechanic=r["mechanic"], conditions=r["conditions"],
                    valid_from=date.fromisoformat(r["valid_from"]) if r["valid_from"] else None,
                    valid_to=date.fromisoformat(r["valid_to"]) if r["valid_to"] else None,
                    page_number=r["page_number"]))
        return out

    def _get_vocabulary(self) -> Set[str]:
        """Zwraca unikalne słowa z bazy danych do korekty literówek."""
        with self._connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT normalized_name FROM product_deals")
            words = set()
            for r in cur.fetchall():
                for w in r["normalized_name"].split():
                    if len(w) >= 3:
                        words.add(w)
            return words

    def search_deals(self, query: str, store: Optional[StoreName] = None, limit: int = 20,
                     stores: Optional[List[StoreName]] = None) -> List[ProductDeal]:
        deals, _ = self.search_deals_with_info(query, store=store, limit=limit, stores=stores)
        return deals

    def search_deals_with_info(self, query: str, store: Optional[StoreName] = None, limit: int = 20,
                               stores: Optional[List[StoreName]] = None, correct: bool = True) -> Tuple[List[ProductDeal], Optional[str]]:
        """Wyszukuje promocje z automatyczną korektą literówek (np. enrgetyki -> energetyki).

        store — jeden sklep; stores — tylko te sklepy (filtr w SQL, przed limitem wyników).
        """
        only = [store] if store else list(stores or [])
        # Minione oferty nie mogą wyjść w wynikach ani zająć miejsca w limicie, nawet gdy sync od dni nie działa
        store_sql = " AND (valid_to IS NULL OR valid_to >= ?)"
        store_params = [date.today().isoformat()]
        if only:
            store_sql += f" AND store IN ({', '.join('?' * len(only))})"
            store_params += [s.value for s in only]
        norm_query = normalize_polish_text(query)
        words = [w for w in norm_query.split() if len(w) > 1]
        if not words:
            return [], None

        expanded_terms = expand_search_terms(norm_query)

        with self._connection() as conn:
            cur = conn.cursor()
            
            # 1. Dokładne dopasowanie wszystkich słów z zapytania (także w formie podstawowej: 'karpia' → 'karp')
            conditions = []
            params = []
            for w in words:
                forms = word_forms(w) + list(same_thing(w))
                conditions.append("(" + " OR ".join([WORD_MATCH_SQL] * len(forms)) + ")")
                params.extend(word_pattern(f) for f in forms)

            where_clause = " AND ".join(conditions) + store_sql
            params.extend(store_params)

            sql = f"""
                SELECT * FROM product_deals 
                WHERE {where_clause}
                ORDER BY promo_price ASC
                LIMIT ?
            """
            params.append(limit)
            cur.execute(sql, params)
            rows = cur.fetchall()

            exact = []
            if rows:
                # Odrzucamy trafienia w środku dłuższego słowa ('kawa' -> 'w kawałku'),
                # zostawiając polskie końcówki ('kurczak' -> 'kurczaka')
                exact = [r for r in rows
                         if all(_matches_query_word(r["normalized_name"], r["name"], w) for w in words)]
                # Wiele słów: dokładne trafienie wystarczy. Jedno słowo: dokładamy synonimy
                # ('jajka' to też 'Jaja z wolnego wybiegu', 'kawy' to też 'Kawa mielona')
                if exact and len(words) > 1:
                    return [self._row_to_deal(r) for r in exact], None

            # 2. Szukanie po synonimach i rdzeniach słów (np. energetyki -> monster, red bull)
            syn_conditions = []
            syn_params = []
            for term in expanded_terms:
                syn_conditions.append(WORD_MATCH_SQL)
                syn_params.append(word_pattern(term))

            if syn_conditions:
                syn_where = f"({' OR '.join(syn_conditions)}){store_sql}"
                syn_params.extend(store_params)
                syn_params.append(limit)
                cur.execute(f"SELECT * FROM product_deals WHERE {syn_where} ORDER BY promo_price ASC LIMIT ?", syn_params)
                rows = cur.fetchall()

            def hit(r, t: str) -> bool:
                # Słowo z zapytania i jego odmiany ('ser' dla 'sera') muszą pasować w całości
                # ('ser' nie znajdzie 'serwetek'); marka-synonim ('monster') wystarczy jako początek słowa
                if t in words:
                    return _matches_query_word(r["normalized_name"], r["name"], t)
                if any(_close_forms(w, t) for w in words):
                    return _has_all_words(r["normalized_name"], [t], r["name"])
                return (" " + t) in (" " + r["normalized_name"].replace("-", " ").replace("/", " "))

            # 2a. Odmiany i bliskie formy ('jajka' → 'jaja', 'kawy' → 'kawa') — każde słowo zapytania musi trafić
            close_by_word = [[t for t in expanded_terms if t == w or _close_forms(t, w)] or [w] for w in words]
            close = [r for r in rows if all(any(hit(r, t) for t in terms) for terms in close_by_word)]
            # Marka zamiast nazwy ('energetyki' → 'Napój Monster'), ale tylko w tym samym rodzaju produktów
            brand_kind, brands = kind_brands(words[0]) if len(words) == 1 else (None, [])
            close += [r for r in rows if brands and any(hit(r, t) for t in brands) and classify(r["name"]) == brand_kind]
            if exact or close:
                seen, merged = set(), []
                for r in sorted(exact + close, key=lambda r: r["promo_price"]):
                    if r["id"] not in seen:
                        seen.add(r["id"])
                        merged.append(r)
                return [self._row_to_deal(r) for r in merged[:limit]], None

            # 2b. Skojarzenia i marki ('energetyki' → Monster, Red Bull) — tylko gdy nic innego nie ma
            #     i tylko dla jednego słowa (dla 'mięso mielone' dałyby 'kawę mieloną')
            loose = [r for r in rows if any(hit(r, t) for t in expanded_terms)] if len(words) == 1 else []
            if loose:
                return [self._row_to_deal(r) for r in loose[:limit]], None

            # 3. Jeśli wciąż brak wyników -> automatyczna korekta literówek w słowach zapytania
            #    (nie dla krótkich słów: 'mak' to nie literówka w 'maki')
            #    Raz: dwa słowa bywają poprawiane na siebie nawzajem bez końca ("pomidorki" ↔ "pomidorowe")
            if not correct or all(len(w) <= 3 for w in words):
                return [], None
            vocab = self._get_vocabulary() | set(SYNONYM_GROUPS)
            corrected_query, has_corrections = correct_query_typos(norm_query, vocab)

            if has_corrections and corrected_query != norm_query:
                # Poprawione zapytanie przechodzi przez te same, ścisłe etapy co oryginał
                # (a nie luźne OR, które dla 'męso mielone' dawało kawę mieloną)
                deals, _ = self.search_deals_with_info(corrected_query, store=store, limit=limit, stores=stores, correct=False)
                if deals:
                    return deals, corrected_query

            return [], None

    def get_suggestions(self, prefix: str, limit: int = 8, no_app_stores: Iterable[StoreName] = ()) -> List[dict]:
        """Zwraca inteligentne podpowiedzi produktów dla autouzupełniania (uwzględnia synonimy i literówki).

        no_app_stores: sklepy, których aplikacji klient nie ma — zamiast ceny z aplikacją cena regularna.
        """
        blocked = {s.value for s in no_app_stores}
        rows_limit = 10 * limit if blocked else limit   # część wierszy może odpaść
        norm = normalize_polish_text(prefix)
        if len(norm) < 2:
            return []

        expanded = expand_search_terms(norm)
        if norm.startswith("energet"):
            expanded.append("energet")

        with self._connection() as conn:
            cur = conn.cursor()

            conditions = []
            params = []
            for term in expanded:
                conditions.append(WORD_MATCH_SQL)
                params.append(word_pattern(term))

            current = " AND (valid_to IS NULL OR valid_to >= ?)"
            today = date.today().isoformat()
            where_clause = "(" + " OR ".join(conditions) + ")" + current
            sql = f"""
                SELECT DISTINCT name, store, promo_price, category, conditions, regular_price
                FROM product_deals
                WHERE {where_clause}
                ORDER BY promo_price ASC
                LIMIT ?
            """
            params += [today, rows_limit]
            cur.execute(sql, params)
            rows = cur.fetchall()

            # Jeśli brak wyników, spróbujmy poprawić literówkę w prefiksie
            if not rows and len(norm) >= 3:
                vocab = self._get_vocabulary()
                typo_fix = find_best_typo_match(norm, vocab)
                if typo_fix:
                    fix_expanded = expand_search_terms(typo_fix)
                    fix_cond = " OR ".join([WORD_MATCH_SQL for _ in fix_expanded])
                    fix_params = [word_pattern(t) for t in fix_expanded] + [today, rows_limit]
                    cur.execute(f"SELECT DISTINCT name, store, promo_price, category, conditions, regular_price FROM product_deals WHERE ({fix_cond}){current} ORDER BY promo_price ASC LIMIT ?", fix_params)
                    rows = cur.fetchall()
            
            suggestions = []
            seen = set()
            prices = [(r["regular_price"] if points_cost(r["conditions"]) or (r["store"] in blocked and is_app_condition(r["conditions"]))
                       else r["promo_price"], r) for r in rows]
            for price, r in sorted((p for p in prices if p[0]), key=lambda p: p[0]):
                name = r["name"]
                if name not in seen:
                    seen.add(name)
                    suggestions.append({
                        "name": name,
                        "store": r["store"],
                        "price": price,
                        "category": r["category"]
                    })
            return suggestions[:limit]

    def stores_with_app_offers(self) -> Set[StoreName]:
        """Sklepy, które mają teraz w bazie ceny z aplikacją lub kartą."""
        with self._connection() as conn:
            rows = conn.execute("SELECT DISTINCT store, conditions FROM product_deals WHERE conditions IS NOT NULL").fetchall()
        return {StoreName(r["store"]) for r in rows if is_app_condition(r["conditions"])}

    def get_deals_by_store(self, store: StoreName, limit: int = 50) -> List[ProductDeal]:
        with self._connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT * FROM product_deals WHERE store = ? ORDER BY promo_price ASC LIMIT ?
            """, (store.value, limit))
            return [self._row_to_deal(r) for r in cur.fetchall()]

    def get_all_deals(self, limit: int = 500) -> List[ProductDeal]:
        with self._connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT * FROM product_deals ORDER BY store, promo_price ASC LIMIT ?", (limit,))
            return [self._row_to_deal(r) for r in cur.fetchall()]

    # ---------- Ukryte oferty ----------

    def hidden_ids(self) -> Set[str]:
        with self._connection() as conn:
            return {r[0] for r in conn.execute("SELECT deal_id FROM hidden_deals")}

    def get_deal(self, deal_id: str) -> Optional[ProductDeal]:
        with self._connection() as conn:
            r = conn.execute("SELECT * FROM product_deals WHERE id = ?", (deal_id,)).fetchone()
        return self._row_to_deal(r) if r else None

    def hide_deal(self, deal_id: str, reason: Optional[str] = None) -> Optional[ProductDeal]:
        """Ukrywa ofertę (np. źle odczytaną cenę) teraz i przy kolejnych synchronizacjach."""
        deal = self.get_deal(deal_id)
        if deal is None:
            return None
        with self._connection() as conn:
            conn.execute("INSERT OR REPLACE INTO hidden_deals (deal_id, store, name, reason, hidden_at, deal_json) "
                         "VALUES (?, ?, ?, ?, ?, ?)",
                         (deal.id, deal.store.value, deal.name, reason, datetime.now().isoformat(timespec="seconds"),
                          deal.model_dump_json()))
            conn.execute("DELETE FROM product_deals WHERE id = ?", (deal_id,))
        return deal

    def list_hidden(self) -> List[dict]:
        with self._connection() as conn:
            rows = conn.execute("SELECT deal_id, store, name, reason, hidden_at, deal_json FROM hidden_deals "
                                "ORDER BY hidden_at DESC").fetchall()
        out = []
        for r in rows:
            deal = json.loads(r["deal_json"])
            out.append({"id": r["deal_id"], "store": r["store"], "name": r["name"], "reason": r["reason"],
                        "hidden_at": r["hidden_at"], "promo_price": deal.get("promo_price")})
        return out

    def unhide_deal(self, deal_id: str) -> bool:
        """Przywraca ukrytą ofertę (od razu, jeśli jej gazetka nadal jest w bazie)."""
        with self._connection() as conn:
            r = conn.execute("SELECT deal_json FROM hidden_deals WHERE deal_id = ?", (deal_id,)).fetchone()
            if not r:
                return False
            conn.execute("DELETE FROM hidden_deals WHERE deal_id = ?", (deal_id,))
            deal = ProductDeal.model_validate_json(r["deal_json"])
            still_current = conn.execute("SELECT 1 FROM leaflets WHERE id = ?", (deal.leaflet_id,)).fetchone()
        if still_current:
            self.save_deals([deal])
        return True

    # ---------- Zapisane listy zakupów ----------

    LIST_NAME_MAX, LIST_TEXT_MAX = 40, 4000

    def list_saved_lists(self) -> List[dict]:
        with self._connection() as conn:
            rows = conn.execute("SELECT id, name, text, updated_at FROM saved_lists ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def find_saved_list(self, name: str) -> Optional[dict]:
        """Lista po nazwie — bez względu na wielkość liter i polskie znaki."""
        with self._connection() as conn:
            r = conn.execute("SELECT id, name, text, updated_at FROM saved_lists WHERE norm_name = ?",
                             (normalize_polish_text(name),)).fetchone()
        return dict(r) if r else None

    def save_list(self, name: str, text: str, list_id: Optional[int] = None) -> Optional[dict]:
        """Zapisuje listę pod nazwą (istniejącą o tej nazwie nadpisuje) albo zmienia listę o danym id.

        ValueError z komunikatem dla klienta, gdy nazwa lub treść jest zła; None, gdy nie ma listy o tym id.
        """
        name, text = " ".join(name.split()), text.strip()
        norm = normalize_polish_text(name)
        if not norm:
            raise ValueError("Podaj nazwę listy (co najmniej jedna litera lub cyfra).")
        if len(name) > self.LIST_NAME_MAX:
            raise ValueError(f"Nazwa listy może mieć najwyżej {self.LIST_NAME_MAX} znaków.")
        if not normalize_polish_text(text):
            raise ValueError("Lista jest pusta — wpisz produkty.")
        if len(text) > self.LIST_TEXT_MAX:
            raise ValueError(f"Lista może mieć najwyżej {self.LIST_TEXT_MAX} znaków.")
        now = datetime.now().isoformat(timespec="seconds")
        with self._connection() as conn:
            if list_id is None:
                if conn.execute("SELECT COUNT(*) FROM saved_lists WHERE norm_name != ?", (norm,)).fetchone()[0] >= SAVED_LISTS_MAX:
                    raise ValueError(f"Można zapisać najwyżej {SAVED_LISTS_MAX} list. Usuń którąś ze starych.")
                conn.execute("INSERT INTO saved_lists (name, norm_name, text, updated_at) VALUES (?, ?, ?, ?) "
                             "ON CONFLICT(norm_name) DO UPDATE SET name = excluded.name, text = excluded.text, "
                             "updated_at = excluded.updated_at", (name, norm, text, now))
            else:
                try:
                    conn.execute("UPDATE saved_lists SET name = ?, norm_name = ?, text = ?, updated_at = ? "
                                 "WHERE id = ?", (name, norm, text, now, list_id))
                except sqlite3.IntegrityError:
                    raise ValueError(f"Masz już inną listę o nazwie „{name}”.") from None
            r = conn.execute("SELECT id, name, text, updated_at FROM saved_lists WHERE "
                             + ("norm_name = ?" if list_id is None else "id = ?"),
                             (norm if list_id is None else list_id,)).fetchone()
        return dict(r) if r else None

    def delete_saved_list(self, list_id: int) -> bool:
        with self._connection() as conn:
            return conn.execute("DELETE FROM saved_lists WHERE id = ?", (list_id,)).rowcount > 0

    # ---------- Obserwowane produkty ----------

    WATCH_QUERY_MAX = 120

    def check_watch_query(self, query: str) -> str:
        """Uporządkowana nazwa albo ValueError z komunikatem dla klienta (długa blokowała całą listę)."""
        query = " ".join(query.split())
        if len(query) > self.WATCH_QUERY_MAX:
            raise ValueError(f"Nazwa produktu może mieć najwyżej {self.WATCH_QUERY_MAX} znaków.")
        return query

    def add_watch(self, query: str, max_price: Optional[float] = None) -> WatchItem:
        """Dodaje produkt do obserwowanych (albo zmienia limit ceny, jeśli już jest)."""
        query = self.check_watch_query(query)
        norm = normalize_polish_text(query)
        with self._connection() as conn:
            if conn.execute("SELECT COUNT(*) FROM watchlist WHERE norm_query != ?", (norm,)).fetchone()[0] >= WATCHES_MAX:
                raise ValueError(f"Można obserwować najwyżej {WATCHES_MAX} produktów. Usuń któryś z listy.")
            conn.execute(
                "INSERT INTO watchlist (query, norm_query, max_price, created_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(norm_query) DO UPDATE SET max_price = COALESCE(excluded.max_price, watchlist.max_price), query = excluded.query",
                (query, norm, max_price, datetime.now().isoformat(timespec="seconds")))
        return next(w for w in self.list_watches() if normalize_polish_text(w.query) == norm)

    def list_watches(self) -> List[WatchItem]:
        with self._connection() as conn:
            rows = conn.execute("SELECT id, query, max_price, created_at FROM watchlist ORDER BY id").fetchall()
        return [WatchItem(id=r["id"], query=r["query"], max_price=r["max_price"], created_at=r["created_at"]) for r in rows]

    def remove_watch(self, key: str) -> bool:
        """Usuwa po numerze albo po nazwie."""
        with self._connection() as conn:
            if str(key).isdigit():
                cur = conn.execute("DELETE FROM watchlist WHERE id = ?", (int(key),))
            else:
                cur = conn.execute("DELETE FROM watchlist WHERE norm_query = ?", (normalize_polish_text(key),))
            return cur.rowcount > 0

    def get_watch_seen(self, watch_id: int) -> Tuple[Set[str], Set[str]]:
        """(oferty widziane przy ostatnim sync, oferty nowe w ostatnim sync)."""
        with self._connection() as conn:
            r = conn.execute("SELECT seen_ids, new_ids FROM watchlist WHERE id = ?", (watch_id,)).fetchone()
        if not r:
            return set(), set()
        return set(json.loads(r["seen_ids"] or "[]")), set(json.loads(r["new_ids"] or "[]"))

    def set_watch_seen(self, watch_id: int, seen: Set[str], new: Set[str]):
        with self._connection() as conn:
            conn.execute("UPDATE watchlist SET seen_ids = ?, new_ids = ? WHERE id = ?",
                         (json.dumps(sorted(seen)), json.dumps(sorted(new)), watch_id))

    def offers_on(self, day: date) -> List[Tuple[StoreName, str, bool]]:
        """(sklep, nazwa, czy promocja) ofert ważnych danego dnia, bez ukrytych — do szybkich podliczeń."""
        d = day.isoformat()
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT store, name, is_promo FROM product_deals WHERE (valid_from IS NULL OR valid_from <= ?) "
                "AND (valid_to IS NULL OR valid_to >= ?) AND id NOT IN (SELECT deal_id FROM hidden_deals)", (d, d)).fetchall()
        known = {s.value for s in StoreName}
        return [(StoreName(r[0]) if r[0] in known else StoreName.OTHER, r[1], bool(r[2])) for r in rows]

    def get_stats(self) -> dict:
        with self._connection() as conn:
            cur = conn.cursor()
            # Tylko to, co jeszcze obowiązuje: gazetka z wczoraj to nie jest "sklep w bazie"
            current, day = "(valid_to IS NULL OR valid_to >= ?)", (date.today().isoformat(),)
            cur.execute(f"SELECT COUNT(*) FROM leaflets WHERE {current} "
                        f"OR id IN (SELECT leaflet_id FROM product_deals WHERE {current})", day * 2)
            leaflets_count = cur.fetchone()[0]
            
            cur.execute(f"SELECT COUNT(*) FROM product_deals WHERE {current}", day)
            deals_count = cur.fetchone()[0]

            cur.execute(f"SELECT store, COUNT(*) FROM product_deals WHERE {current} GROUP BY store", day)
            store_counts = dict(cur.fetchall())

            cur.execute(f"SELECT store, MIN(valid_from), MAX(valid_to) FROM leaflets WHERE {current} GROUP BY store", day)
            store_validity = {
                store: {"valid_from": v_from, "valid_to": v_to}
                for store, v_from, v_to in cur.fetchall()
            }

            return {
                "leaflets_count": leaflets_count,
                "deals_count": deals_count,
                "store_counts": store_counts,
                "store_validity": store_validity
            }

    def _row_to_deal(self, r: sqlite3.Row) -> ProductDeal:
        def parse_date(d_str):
            if not d_str:
                return None
            try:
                return date.fromisoformat(d_str)
            except Exception:
                return None

        return ProductDeal(
            id=r["id"],
            leaflet_id=r["leaflet_id"],
            store=StoreName(r["store"]) if r["store"] in [s.value for s in StoreName] else StoreName.OTHER,
            name=r["name"],
            normalized_name=r["normalized_name"],
            category=r["category"],
            brand=r["brand"],
            promo_price=r["promo_price"],
            regular_price=r["regular_price"],
            discount_percent=r["discount_percent"],
            unit=r["unit"],
            unit_price=r["unit_price"],
            conditions=r["conditions"],
            valid_from=parse_date(r["valid_from"]),
            valid_to=parse_date(r["valid_to"]),
            page_number=r["page_number"],
            image_url=r["image_url"],
            raw_text=r["raw_text"],
            is_promo=bool(r["is_promo"]),
            sold_by_weight=bool(r["sold_by_weight"]),
            source_box=r["source_box"],
            pack_count=r["pack_count"],
            unconfirmed=bool(r["unconfirmed"]),
            low_30=r["low_30"],
            size_label=r["size_label"],
            thumb_box=r["thumb_box"],
        )
