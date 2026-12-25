import logging
import shutil
from datetime import date, datetime
from typing import Callable, Dict, Iterable, List, Optional

from db.database import Database
from models import Leaflet, ProductDeal, StoreName
from .base import BaseScraper
from extractor.names import NameFixer, clean_names, other_texts, trusted_texts
from extractor.ocr_fix import fix_ocr_digits, merge_ocr_duplicates, word_counts
from .carry_over import SUSPICIOUS_DROP, carry_over, ended_note
from .common import dedupe, group_offers_for_leaflets, is_current
from .thumbs import add_thumbs, drop_pins

log = logging.getLogger(__name__)


def live_scrapers() -> Dict[StoreName, BaseScraper]:
    """Sklepy, których gazetki da się pobrać za darmo i bez obchodzenia zabezpieczeń.

    Kaufland i Carrefour blokują automatyczne pobieranie (HTTP 403), Auchan nie publikuje
    gazetek w formie możliwej do odczytania bez przeglądarki — dlatego ich tu nie ma.
    """
    from .aldi import AldiScraper
    from .biedronka import BiedronkaScraper
    from .dino import DinoScraper
    from .lidl import LidlScraper
    from .netto import NettoScraper
    from .polomarket import PolomarketScraper
    from .stokrotka import StokrotkaScraper
    from .zabka import ZabkaScraper

    return {
        StoreName.BIEDRONKA: BiedronkaScraper(),
        StoreName.LIDL: LidlScraper(),
        StoreName.DINO: DinoScraper(),
        StoreName.ZABKA: ZabkaScraper(),
        StoreName.ALDI: AldiScraper(),
        StoreName.NETTO: NettoScraper(),
        StoreName.STOKROTKA: StokrotkaScraper(),
        StoreName.POLOMARKET: PolomarketScraper(),
    }


def prune_leaflet_files(store: StoreName, current: List[Leaflet]) -> None:
    """Usuwa z data/leaflets strony gazetek, których sklep już nie publikuje."""
    from .common import LEAFLETS_DIR, leaflet_dir

    keep = {leaflet_dir(l) for l in current}
    store_dir = leaflet_dir(Leaflet(id="x", store=store, title="", source_url="")).parent
    if not store_dir.is_dir() or store_dir.parent != LEAFLETS_DIR:
        return
    for d in store_dir.iterdir():
        if d.is_dir() and d not in keep:
            shutil.rmtree(d)


# W tych sklepach nazwy są z danych, a nie z obrazka: poprawiać nie ma czego
TYPED_NAMES = {StoreName.DINO, StoreName.NETTO}


def clean_deals(deals: List[ProductDeal], known: List[ProductDeal]) -> List[ProductDeal]:
    """Nazwy do pokazania klientowi; known: oferty z bazy, z których bierzemy pewną pisownię słów."""
    if not any(d.store not in TYPED_NAMES for d in deals):
        return deals
    fixer = NameFixer(trusted_texts(known), other_texts([*known, *deals]))
    return clean_names(deals, fixer)


class ScraperManager:
    """Pobiera gazetki ze sklepów i podmienia ich oferty w bazie."""

    def __init__(self, db: Optional[Database] = None, scrapers: Optional[Dict[StoreName, BaseScraper]] = None):
        self.db = db or Database()
        # Sprzątamy pobrane strony tylko przy prawdziwych scraperach (nie w testach)
        self.prune_files = scrapers is None
        self.scrapers = scrapers if scrapers is not None else live_scrapers()

    def sync_store(self, store: StoreName) -> Dict:
        """Pobiera gazetki sklepu. Zwraca liczby oraz:
        warnings — dane mogą być niepełne (nieudane strony, gazetki, podejrzany spadek),
        notes — wyjaśnienia (co się skończyło, od kiedy obowiązuje nowa gazetka),
        skipped — gazetki pominięte celowo, z powodem.
        """
        scraper = self.scrapers.get(store)
        if not scraper:
            raise ValueError(f"Brak scrapera dla sklepu {store.value}")
        today = date.today()
        old_leaflets, old_deals = self.db.get_leaflets(store), self.db.get_deals_by_store(store, limit=100000)
        leaflets, deals = scraper.sync_all()
        fetched_at = datetime.now().isoformat(timespec="seconds")
        for l in leaflets:
            l.scraped_at = fetched_at
        deals = dedupe(deals)  # ta sama oferta w dwóch gazetkach sklepu (np. poniedziałkowej i czwartkowej)
        # Błędy OCR: "N1pój" → "Napój" i ta sama oferta odczytana kilka razy z różnymi literówkami
        vocab = word_counts([d.name for d in deals] + [d.name for d in self.db.get_all_deals(100000)])
        deals = clean_deals(merge_ocr_duplicates(fix_ocr_digits(deals, vocab), vocab), self.db.get_all_deals(100000))
        kept = carry_over(old_leaflets, old_deals, leaflets, deals, scraper.failed_ids, today)
        if self.prune_files:
            for l in kept.leaflets:
                mine = [d for d in kept.deals if d.leaflet_id == l.id]
                kept.deals[:] = [d for d in kept.deals if d.leaflet_id != l.id] + scraper.recheck(l, mine)
        if not deals and not kept.deals:
            # Nie kasujemy działających danych, gdy źródło chwilowo nic nie zwróciło (minione usuwa purge_expired)
            raise RuntimeError("; ".join(["nie znaleziono żadnych ofert — zostawiam poprzednie, wciąż ważne",
                                          *scraper.problems]))
        warnings = list(scraper.problems)
        for l in leaflets:
            if l.missing_pages:
                warnings.append(f"nie pobrano stron {', '.join(map(str, l.missing_pages))} z {l.pages_count} ({l.title})")
        still_valid = sum(is_current(d.valid_to, today) for d in old_deals)
        if len(deals) + len(kept.deals) < still_valid * SUSPICIOUS_DROP:
            warnings.append(f"dużo mniej ofert niż ostatnio: {len(deals)}, a z poprzednich wciąż ważnych było {still_valid}")
        warnings += kept.warnings
        notes = [n for n in (ended_note(old_deals, today),) if n] + kept.notes
        starts = [d.valid_from for d in deals + kept.deals]
        if all(s and s > today for s in starts):
            notes.append(f"nowe oferty dopiero od {min(starts):%d.%m}")

        all_leaflets = leaflets + kept.leaflets
        # Promocje "wszystkie X" czytamy z już zrobionego OCR stron (tylko przy prawdziwych gazetkach)
        groups = group_offers_for_leaflets(all_leaflets) if self.prune_files else []
        deals = dedupe(deals + kept.deals)
        if self.prune_files:
            add_thumbs(deals, [d.name for d in self.db.get_all_deals(100000)])
        else:
            drop_pins(deals)
        self.db.replace_store_data(store, all_leaflets, deals, groups)
        if self.prune_files:
            prune_leaflet_files(store, all_leaflets)
        return {"leaflets": len(all_leaflets), "deals": len(deals), "group_offers": len(groups),
                "warnings": warnings, "notes": notes, "skipped": dict(scraper.skipped)}

    def sync_all(
        self,
        stores: Optional[Iterable[StoreName]] = None,
        on_result: Optional[Callable[[StoreName, Dict], None]] = None,
    ) -> Dict[str, Dict]:
        """Synchronizuje sklepy po kolei; błąd jednego sklepu nie zatrzymuje pozostałych."""
        results = {}
        if stores is None:
            # Sklepy bez scrapera (np. stare dane przykładowe) nie mogą udawać aktualnych ofert
            for store in StoreName:
                if store not in self.scrapers:
                    self.db.replace_store_data(store, [], [])
        for store in stores or list(self.scrapers):
            try:
                res = self.sync_store(store)
            except Exception as e:
                log.warning("Synchronizacja %s nieudana: %s", store.value, e, exc_info=log.isEnabledFor(logging.DEBUG))
                res = {"error": str(e)}
            results[store.value] = res
            if on_result:
                on_result(store, res)
        # Także sklepy, których sync się nie udał albo nie był uruchomiony: po terminie nic nie zostaje
        self.db.purge_expired()
        return results
