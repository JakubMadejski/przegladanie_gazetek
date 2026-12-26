import logging
import shutil
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from db import sync_log
from db.backup import make_backup
from db.database import Database
from db.lock import SyncLock
from db.problems import is_busy, is_damaged, is_disk_full, problem_text
from models import Leaflet, ProductDeal, StoreName
from .base import BaseScraper
from extractor.names import NameFixer, clean_names, other_texts, trusted_texts
from extractor.spelling import system_dictionary
from extractor.ocr_fix import fix_ocr_digits, merge_ocr_duplicates, same_offer, word_counts
from .carry_over import SUSPICIOUS_DROP, carry_over, ended_note
from .common import OFFLINE, NoOffers, dedupe, explain, group_offers_for_leaflets, is_current, merge_offers, wait_online
from .thumbs import add_thumbs, drop_pins

log = logging.getLogger(__name__)

# Tyle wolnego miejsca musi być, żeby zacząć (strony wszystkich gazetek zajmują ok. 600 MB)
MIN_FREE_MB = 300
# Data końca dalej niż tyle dni to pomyłka w roku albo w odczycie
FAR_DAYS = 120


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
    fixer = NameFixer(trusted_texts(known), other_texts([*known, *deals]), system_dictionary())
    return clean_names(deals, fixer)


def merge_repeats(deals: List[ProductDeal], vocab: Counter) -> List[ProductDeal]:
    """Ta sama oferta odczytana z różnymi literówkami — jedna. Ale gazetka na ten i na następny tydzień to dwa terminy:
    scalona oferta obowiązuje w obu, a gdy się nie łączą (przerwa, inny warunek), zostają dwie."""
    merged = {d.id: d for d in merge_ocr_duplicates(deals, vocab)}
    for d in deals:
        if d.id in merged:
            continue
        twins = [k for k in merged.values() if k.store == d.store and k.leaflet_id != d.leaflet_id
                 and abs(k.promo_price - d.promo_price) < 0.005 and same_offer(k, d)]
        joined = [k for k in twins if merge_offers(k, d)]
        if twins and not joined:
            merged[d.id] = d
        for k in joined[:1]:
            both = merge_offers(k, d)
            merged[k.id] = k.model_copy(update={"valid_from": both.valid_from, "valid_to": both.valid_to})
    return list(merged.values())


def drop_wrong_dates(deals: List[ProductDeal], today: date) -> Tuple[List[ProductDeal], int]:
    """Oferty z niemożliwymi datami (koniec przed początkiem, za rok) nigdy by się nie pokazały albo wisiałyby wiecznie."""
    far = today + timedelta(days=FAR_DAYS)
    good = [d for d in deals if not (d.valid_from and d.valid_to and d.valid_from > d.valid_to)
            and (d.valid_to or today) <= far and (d.valid_from or today) <= far]
    return good, len(deals) - len(good)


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
        deals, wrong_dates = drop_wrong_dates(deals, today)
        fetched_at = datetime.now().isoformat(timespec="seconds")
        for l in leaflets:
            l.scraped_at = fetched_at
        deals = dedupe(deals)  # ta sama oferta w dwóch gazetkach sklepu (np. poniedziałkowej i czwartkowej)
        # Błędy OCR: "N1pój" → "Napój" i ta sama oferta odczytana kilka razy z różnymi literówkami
        vocab = word_counts([d.name for d in deals] + [d.name for d in self.db.get_all_deals(100000)])
        deals = clean_deals(merge_repeats(fix_ocr_digits(deals, vocab), vocab), self.db.get_all_deals(100000))
        kept = carry_over(old_leaflets, old_deals, leaflets, deals, scraper.failed_ids, today)
        if self.prune_files:
            for l in kept.leaflets:
                mine = [d for d in kept.deals if d.leaflet_id == l.id]
                kept.deals[:] = [d for d in kept.deals if d.leaflet_id != l.id] + self._extra(
                    "ponowne sprawdzenie ofert", lambda: scraper.recheck(l, mine), mine)
        if not deals and not kept.deals:
            # Nie kasujemy działających danych, gdy źródło chwilowo nic nie zwróciło (minione usuwa purge_expired)
            raise NoOffers("; ".join(["nie znaleziono żadnych ofert — zostawiam poprzednie, wciąż ważne",
                                      *scraper.problems]))
        warnings = list(scraper.problems)
        for l in leaflets:
            if l.missing_pages:
                warnings.append(f"nie pobrano stron {', '.join(map(str, l.missing_pages))} z {l.pages_count} ({l.title})")
        still_valid = sum(is_current(d.valid_to, today) for d in old_deals)
        if len(deals) + len(kept.deals) < still_valid * SUSPICIOUS_DROP:
            warnings.append(f"dużo mniej ofert niż ostatnio: {len(deals)}, a z poprzednich wciąż ważnych było {still_valid}")
        elif not deals:
            warnings.append("sklep nie pokazał żadnej nowej gazetki z jedzeniem")
        else:
            usual = sync_log.usual_offers(self.db, store, today)
            if usual and len(deals) + len(kept.deals) < usual * sync_log.FAR_BELOW_USUAL:
                warnings.append(f"mało ofert: {len(deals) + len(kept.deals)}, zwykle ok. {usual} "
                                "(możliwe, że sklep nie wydał jeszcze nowej gazetki)")
        if wrong_dates:
            warnings.append(f"odrzucono oferty z niemożliwymi datami: {wrong_dates}")
        warnings += kept.warnings
        notes = [n for n in (ended_note(old_deals, today),) if n] + kept.notes
        starts = [d.valid_from for d in deals + kept.deals]
        if all(s and s > today for s in starts):
            notes.append(f"nowe oferty dopiero od {min(starts):%d.%m}")

        all_leaflets = leaflets + kept.leaflets
        # Promocje "wszystkie X" czytamy z już zrobionego OCR stron (tylko przy prawdziwych gazetkach)
        groups = self._extra("promocje na grupy produktów", lambda: group_offers_for_leaflets(all_leaflets), [],
                             warnings) if self.prune_files else []
        fresh = len(deals)
        deals = dedupe(deals + kept.deals)
        if self.prune_files:
            self._extra("zdjęcia produktów", lambda: add_thumbs(deals, [d.name for d in self.db.get_all_deals(100000)]), None,
                        warnings)
        else:
            drop_pins(deals)
        self.db.replace_store_data(store, all_leaflets, deals, groups)
        if self.prune_files:
            prune_leaflet_files(store, all_leaflets)
        return {"leaflets": len(all_leaflets), "deals": len(deals), "fresh": fresh, "group_offers": len(groups),
                "warnings": warnings, "notes": notes, "skipped": dict(scraper.skipped)}

    @staticmethod
    def _extra(what: str, action: Callable, default, warnings: Optional[List[str]] = None):
        """Dodatek do ofert: gdy się nie uda, sklep i tak dostaje nowe ceny."""
        try:
            return action()
        except Exception as e:
            if is_disk_full(e):
                raise
            log.warning("%s: %s", what, e, exc_info=log.isEnabledFor(logging.DEBUG))
            if warnings is not None:
                warnings.append(f"nie udały się {what}")
            return default

    def _prepare(self, patient: bool) -> Optional[str]:
        """Kopia bazy i sprawdzenie, czy jest po co zaczynać. Zwraca powód, dla którego nie ma."""
        free = shutil.disk_usage(self.db.db_path.parent).free // 2**20
        if free < MIN_FREE_MB:
            return f"na dysku zostało tylko {free} MB, a potrzeba co najmniej {MIN_FREE_MB} MB — zwolnij trochę miejsca"
        make_backup(self.db.db_path)
        return None if wait_online(patient) else OFFLINE

    def sync_all(
        self,
        stores: Optional[Iterable[StoreName]] = None,
        on_result: Optional[Callable[[StoreName, Dict], None]] = None,
        patient: bool = False,
    ) -> Dict[str, Dict]:
        """Synchronizuje sklepy po kolei; błąd jednego sklepu nie zatrzymuje pozostałych.

        SyncBusy, gdy inne pobieranie właśnie trwa. patient: pobieranie w tle, poczeka na internet po wybudzeniu komputera.
        """
        with SyncLock(self.db.db_path):
            sync_log.run_started(self.db)
            results = {}
            blocked = self._prepare(patient) if self.prune_files else None
            if stores is None:
                # Sklepy bez scrapera (np. stare dane przykładowe) nie mogą udawać aktualnych ofert
                for store in StoreName:
                    if store not in self.scrapers:
                        self.db.replace_store_data(store, [], [])
            for store in stores or list(self.scrapers):
                res = {"error": blocked} if blocked else self._sync_and_record(store)
                if blocked:
                    sync_log.record(self.db, store, ok=False, problem=blocked)
                results[store.value] = res
                if on_result:
                    on_result(store, res)
            # Także sklepy, których sync się nie udał albo nie był uruchomiony: po terminie nic nie zostaje
            self.db.purge_expired()
            sync_log.run_finished(self.db)
            return results

    def _sync_and_record(self, store: StoreName) -> Dict:
        try:
            res = self.sync_store(store)
        except Exception as e:
            if is_damaged(e) or is_busy(e) or is_disk_full(e):
                raise   # to nie wina sklepu: następny sklep skończyłby tak samo
            log.warning("Synchronizacja %s nieudana: %s", store.value, e, exc_info=log.isEnabledFor(logging.DEBUG))
            short = problem_text(e) or explain(e)
            sync_log.record(self.db, store, ok=False, problem=short)
            return {"error": short, "detail": str(e) if str(e) != short else ""}
        # Bez nowych ofert (są tylko zachowane z poprzedniego razu) to nie jest udane pobranie
        sync_log.record(self.db, store, ok=res["fresh"] > 0, offers=res["deals"],
                        problem="; ".join(res["warnings"]) or None)
        return res
