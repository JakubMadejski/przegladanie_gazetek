"""Sklep z gotowego pliku JSON z ofertami (tests/fixtures/snapshots) zamiast z internetu."""
import json
from datetime import date
from pathlib import Path
from typing import List

from extractor.parser import DealParser
from models import Leaflet, ProductDeal, StoreName
from scrapers.base import BaseScraper


class SnapshotScraper(BaseScraper):
    def __init__(self, store: StoreName, path: Path):
        super().__init__(store=store)
        self.path = Path(path)

    def _data(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def fetch_leaflets(self) -> List[Leaflet]:
        ld = self._data().get("leaflet", {})
        return [Leaflet(
            id=ld.get("id", f"{self.store.value.lower()}_snapshot"),
            store=self.store,
            title=ld.get("title", f"{self.store.value} (snapshot)"),
            valid_from=date.fromisoformat(ld["valid_from"]) if ld.get("valid_from") else None,
            valid_to=date.fromisoformat(ld["valid_to"]) if ld.get("valid_to") else None,
            source_url=ld.get("source_url", ""),
            pages_count=ld.get("pages_count", 0),
        )]

    def fetch_deals_for_leaflet(self, leaflet: Leaflet) -> List[ProductDeal]:
        return DealParser.parse_deal_list(self._data().get("deals", []), leaflet_id=leaflet.id, store=self.store)


def snapshot_scrapers(directory: Path) -> dict:
    """{StoreName: SnapshotScraper} dla każdego pliku <sklep>.json w katalogu."""
    by_file = {s.value.lower().replace("ż", "z"): s for s in StoreName}
    return {
        by_file[p.stem]: SnapshotScraper(by_file[p.stem], p)
        for p in sorted(Path(directory).glob("*.json")) if p.stem in by_file
    }
