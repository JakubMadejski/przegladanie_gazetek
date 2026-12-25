import logging
from abc import ABC, abstractmethod
from contextlib import contextmanager
from datetime import date
from typing import Dict, List, Set, Tuple

import httpx

from extractor.taxonomy import NON_FOOD, classify
from models import Leaflet, ProductDeal, StoreName
from .common import LeafletGone, ScraperError

log = logging.getLogger(__name__)


# Taka część rozpoznanych ofert wystarczy, żeby uznać gazetkę za spożywczą
MIN_FOOD_OFFERS = 0.3


def mostly_food(deals: List[ProductDeal]) -> bool:
    kinds = [k for k in (classify(d.name) for d in deals) if k]
    return sum(k not in NON_FOOD for k in kinds) >= MIN_FOOD_OFFERS * max(1, len(kinds))


class BaseScraper(ABC):
    """Bazowa klasa dla wszystkich scraperów gazetek i ofert sklepowych."""

    def __init__(self, store: StoreName):
        self.store = store
        self._reset()

    def _reset(self):
        # Gazetki pominięte celowo: {nazwa: powód} — sync je pokazuje, żeby nic nie ginęło po cichu
        self.skipped: Dict[str, str] = {}
        # Gazetki, których nie udało się pobrać lub odczytać — dane sklepu są niepełne
        self.problems: List[str] = []
        self.failed_ids: Set[str] = set()
        # Gazetki o nieznanych nazwach: bierzemy je, ale zostają tylko, gdy w środku jest jedzenie
        self.unsure_ids: Set[str] = set()

    def skip(self, name: str, why: str) -> None:
        self.skipped[name] = why
        log.info("%s: pomijam gazetkę %s — %s", self.store.value, name, why)

    @contextmanager
    def guard(self, leaflet_id: str, name: str):
        """Błąd jednej gazetki nie przerywa pobierania pozostałych, ale zostaje zapisany.

        Zdjęta przez sklep → skipped; nieudana (sieć, zmieniony format) → problems i failed_ids,
        dzięki czemu manager nie wyrzuci jej poprzednich, wciąż ważnych ofert.
        """
        try:
            yield
        except LeafletGone:
            self.skip(name, "sklep już ją zdjął")
        except (ScraperError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as e:
            self.problems.append(f"gazetka {name}: {e}")
            self.failed_ids.add(leaflet_id)
            log.debug("%s: gazetka %s nieudana", self.store.value, name, exc_info=True)

    @abstractmethod
    def fetch_leaflets(self) -> List[Leaflet]:
        """Pobiera listę aktualnych gazetek dla danego sklepu."""
        pass

    @abstractmethod
    def fetch_deals_for_leaflet(self, leaflet: Leaflet) -> List[ProductDeal]:
        """Ekstrahuje produkty i promocje z konkretnej gazetki."""
        pass

    @staticmethod
    def should_have_offers(leaflet: Leaflet) -> bool:
        """Gazetka bez ofert to zwykle zmieniony format. Ostatniego dnia i później oferty mogły się już skończyć."""
        return leaflet.valid_to is None or leaflet.valid_to > date.today()

    def recheck(self, leaflet: Leaflet, deals: List[ProductDeal]) -> List[ProductDeal]:
        """Zachowane oferty z gazetki, której nie ma w nowym sync; scraper może je odczytać lepiej niż poprzednio."""
        return deals

    def sync_all(self) -> Tuple[List[Leaflet], List[ProductDeal]]:
        """Pobiera wszystkie gazetki i promocje dla sklepu (bez tych, które się nie udały)."""
        self._reset()
        leaflets, all_deals = [], []
        for l in self.fetch_leaflets():
            if any(l.id == x.id for x in leaflets):
                self.skip(l.title, "ta sama gazetka drugi raz na liście sklepu")
                continue
            with self.guard(l.id, l.title):
                deals = self.fetch_deals_for_leaflet(l)
                if deals and l.id in self.unsure_ids and not mostly_food(deals):
                    self.skip(l.title, "nie spożywcza (sprawdzone po ofertach)")
                    continue
                if not deals and self.should_have_offers(l):
                    raise ScraperError("nie odczytano z niej żadnej oferty")
                all_deals.extend(deals)
                leaflets.append(l)
        return leaflets, all_deals
