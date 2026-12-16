import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Generator, List, Optional, Tuple
from models import Leaflet, ProductDeal, StoreName

from extractor.synonyms import expand_search_terms, stem_polish_word
from extractor.fuzzy import correct_query_typos, find_best_typo_match

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "gazetki.db"


# Dopasowanie od początku słowa: 'ser' trafia w 'ser gouda', ale nie w 'banany deserowe'
WORD_MATCH_SQL = "(' ' || REPLACE(REPLACE(normalized_name, '-', ' '), '/', ' ')) LIKE ?"


def word_pattern(term: str) -> str:
    return f"% {term}%"


# Polskie końcówki odmiany: 'kurczak' → 'kurczaka', 'banan' → 'banany'; ale 'cukier' ≠ 'cukierki'
INFLECTION_SUFFIXES = {"", "a", "u", "y", "i", "e", "o", "ie", "em", "om", "ow", "ach", "ami"}


def _word_matches(token: str, token_orig: str, word: str) -> bool:
    if token == word:
        return True
    if not token.startswith(word) or token[len(word):] not in INFLECTION_SUFFIXES:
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


def strip_accents_simple(text: str) -> str:
    return unicodedata.normalize("NFKD", text.replace("ł", "l").replace("Ł", "L")).encode("ascii", "ignore").decode()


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
        self._init_db()

    @contextmanager
    def _connection(self) -> Generator[sqlite3.Connection, None, None]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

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
                    FOREIGN KEY (leaflet_id) REFERENCES leaflets(id) ON DELETE CASCADE
                )
            """)

            try:
                cur.execute("ALTER TABLE product_deals ADD COLUMN is_promo INTEGER DEFAULT 1")
            except Exception:
                pass

            cur.execute("CREATE INDEX IF NOT EXISTS idx_deals_store ON product_deals(store)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_deals_normalized ON product_deals(normalized_name)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_deals_promo_price ON product_deals(promo_price)")

            cur.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS deals_fts USING fts5(
                    id UNINDEXED,
                    store,
                    name,
                    normalized_name,
                    category,
                    conditions,
                    tokenize='unicode61'
                )
            """)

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
                        page_number, image_url, raw_text, is_promo
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    1 if deal.is_promo else 0
                ))

                cur.execute("DELETE FROM deals_fts WHERE id = ?", (deal.id,))
                cur.execute("""
                    INSERT INTO deals_fts (id, store, name, normalized_name, category, conditions)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (
                    deal.id,
                    deal.store.value,
                    deal.name,
                    norm_name,
                    deal.category or "",
                    deal.conditions or ""
                ))

    def replace_store_data(self, store: StoreName, leaflets: List[Leaflet], deals: List[ProductDeal]):
        """Zastępuje wszystkie gazetki i oferty sklepu nowymi (stare gazetki znikają z bazy)."""
        with self._connection() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM deals_fts WHERE store = ?", (store.value,))
            cur.execute("DELETE FROM product_deals WHERE store = ?", (store.value,))
            cur.execute("DELETE FROM leaflets WHERE store = ?", (store.value,))
        for leaflet in leaflets:
            self.save_leaflet(leaflet)
        self.save_deals(deals)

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

    def search_deals(self, query: str, store: Optional[StoreName] = None, limit: int = 20) -> List[ProductDeal]:
        deals, _ = self.search_deals_with_info(query, store=store, limit=limit)
        return deals

    def search_deals_with_info(self, query: str, store: Optional[StoreName] = None, limit: int = 20) -> Tuple[List[ProductDeal], Optional[str]]:
        """Wyszukuje promocje z automatyczną korektą literówek (np. enrgetyki -> energetyki)."""
        norm_query = normalize_polish_text(query)
        words = [w for w in norm_query.split() if len(w) > 1]
        if not words:
            return [], None

        expanded_terms = expand_search_terms(norm_query)

        with self._connection() as conn:
            cur = conn.cursor()
            
            # 1. Dokładne dopasowanie wszystkich słów z zapytania
            conditions = []
            params = []
            for w in words:
                conditions.append(WORD_MATCH_SQL)
                params.append(word_pattern(w))

            where_clause = " AND ".join(conditions)
            if store:
                where_clause += " AND store = ?"
                params.append(store.value)

            sql = f"""
                SELECT * FROM product_deals 
                WHERE {where_clause}
                ORDER BY promo_price ASC
                LIMIT ?
            """
            params.append(limit)
            cur.execute(sql, params)
            rows = cur.fetchall()

            if rows:
                # Odrzucamy trafienia w środku dłuższego słowa ('kawa' -> 'w kawałku'),
                # zostawiając polskie końcówki ('kurczak' -> 'kurczaka')
                exact = [r for r in rows if _has_all_words(r["normalized_name"], words, r["name"])]
                if exact:
                    return [self._row_to_deal(r) for r in exact], None

            # 2. Szukanie po synonimach i rdzeniach słów (np. energetyki -> monster, red bull)
            syn_conditions = []
            syn_params = []
            for term in expanded_terms:
                syn_conditions.append(WORD_MATCH_SQL)
                syn_params.append(word_pattern(term))

            if syn_conditions:
                syn_where = " OR ".join(syn_conditions)
                if store:
                    syn_where = f"({syn_where}) AND store = ?"
                    syn_params.append(store.value)
                syn_params.append(limit)
                cur.execute(f"SELECT * FROM product_deals WHERE {syn_where} ORDER BY promo_price ASC LIMIT ?", syn_params)
                rows = cur.fetchall()

            def synonym_hit(r) -> bool:
                # Synonim (np. 'monster' dla 'energetyki') wystarczy jako początek słowa;
                # samo słowo z zapytania musi pasować w całości ('mak' nie znajdzie 'makaronu')
                return any(
                    _has_all_words(r["normalized_name"], [t], r["name"]) if t in words
                    else (" " + t) in (" " + r["normalized_name"].replace("-", " ").replace("/", " "))
                    for t in expanded_terms
                )

            rows = [r for r in rows if synonym_hit(r)]
            if rows:
                return [self._row_to_deal(r) for r in rows], None

            # 3. Jeśli wciąż brak wyników -> automatyczna korekta literówek w słowach zapytania
            #    (nie dla krótkich słów: 'mak' to nie literówka w 'maki')
            if all(len(w) <= 3 for w in words):
                return [], None
            vocab = self._get_vocabulary()
            corrected_query, has_corrections = correct_query_typos(norm_query, vocab)

            if has_corrections and corrected_query != norm_query:
                corrected_expanded = expand_search_terms(corrected_query)
                corr_conditions = [WORD_MATCH_SQL for _ in corrected_expanded]
                corr_params = [word_pattern(t) for t in corrected_expanded]
                
                corr_where = " OR ".join(corr_conditions)
                if store:
                    corr_where = f"({corr_where}) AND store = ?"
                    corr_params.append(store.value)
                corr_params.append(limit)
                cur.execute(f"SELECT * FROM product_deals WHERE {corr_where} ORDER BY promo_price ASC LIMIT ?", corr_params)
                rows = cur.fetchall()
                if rows:
                    return [self._row_to_deal(r) for r in rows], corrected_query

            return [], None

    def get_suggestions(self, prefix: str, limit: int = 8) -> List[dict]:
        """Zwraca inteligentne podpowiedzi produktów dla autouzupełniania (uwzględnia synonimy i literówki)."""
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

            where_clause = " OR ".join(conditions)
            sql = f"""
                SELECT DISTINCT name, store, promo_price, category
                FROM product_deals
                WHERE {where_clause}
                ORDER BY promo_price ASC
                LIMIT ?
            """
            params.append(limit)
            cur.execute(sql, params)
            rows = cur.fetchall()

            # Jeśli brak wyników, spróbujmy poprawić literówkę w prefiksie
            if not rows and len(norm) >= 3:
                vocab = self._get_vocabulary()
                typo_fix = find_best_typo_match(norm, vocab)
                if typo_fix:
                    fix_expanded = expand_search_terms(typo_fix)
                    fix_cond = " OR ".join([WORD_MATCH_SQL for _ in fix_expanded])
                    fix_params = [word_pattern(t) for t in fix_expanded] + [limit]
                    cur.execute(f"SELECT DISTINCT name, store, promo_price, category FROM product_deals WHERE {fix_cond} ORDER BY promo_price ASC LIMIT ?", fix_params)
                    rows = cur.fetchall()
            
            suggestions = []
            seen = set()
            for r in rows:
                name = r["name"]
                if name not in seen:
                    seen.add(name)
                    suggestions.append({
                        "name": name,
                        "store": r["store"],
                        "price": r["promo_price"],
                        "category": r["category"]
                    })
            return suggestions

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

    def get_stats(self) -> dict:
        with self._connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM leaflets")
            leaflets_count = cur.fetchone()[0]
            
            cur.execute("SELECT COUNT(*) FROM product_deals")
            deals_count = cur.fetchone()[0]

            cur.execute("SELECT store, COUNT(*) FROM product_deals GROUP BY store")
            store_counts = dict(cur.fetchall())

            cur.execute("SELECT store, MIN(valid_from), MAX(valid_to) FROM leaflets GROUP BY store")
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
            is_promo=bool(r["is_promo"]) if "is_promo" in r.keys() else True,
        )
