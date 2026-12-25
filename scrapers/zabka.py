"""Żabka: gazetki z zabka.pl (Publitas), strony jako obrazy, oferty z OCR stron."""
import re
from datetime import date
from typing import List, Optional, Tuple

from models import Leaflet, ProductDeal, StoreName
from .base import BaseScraper
from .common import ScraperError, get_json, get_text, http_client, is_current, ocr_leaflet

LIST_PAGES = [
    "https://www.zabka.pl/gazetka-promocyjna/",
    "https://www.zabka.pl/gazetka-spozywcza/",
    "https://www.zabka.pl/gazetka-weekendowa/",
]
PUB_RE = re.compile(r"https?://gazetka\.zabka\.pl/([a-z0-9-]+)/?")
IMAGE_HOST = "https://view.publitas.com"
VALIDITY_RE = re.compile(r"od\s+(?:dnia\s+)?(\d{1,2})\.(\d{2})(?:\.(\d{4}))?\s*(?:r\.?)?\s*(?:do(?:\s+dnia)?|[-–])\s*(\d{1,2})\.(\d{2})\.(\d{4})", re.I)


class ZabkaScraper(BaseScraper):
    def __init__(self):
        super().__init__(store=StoreName.ZABKA)

    def fetch_leaflets(self) -> List[Leaflet]:
        leaflets = []
        with http_client() as client:
            slugs = []
            for url in LIST_PAGES:
                with self.guard("", f"(lista {url})"):   # np. brak strony z ofertą weekendową
                    slugs += [s for s in PUB_RE.findall(get_text(client, url)) if s not in slugs]
            if not slugs:
                raise ScraperError("Żabka zmieniła strony z gazetkami — nie widać żadnej")
            for slug in slugs:
                base = f"https://gazetka.zabka.pl/{slug}/"
                with self.guard(f"zabka_{slug}", slug):
                    spreads = get_json(client, base + "spreads.json")   # zdjęta gazetka → 404
                    pages = [p for s in spreads for p in s.get("pages") or []]
                    text = " ".join(p.get("text") or "" for p in pages)
                    validity = _validity(text)
                    if not validity:
                        raise ScraperError("nie widać dat ważności")
                    if not is_current(validity[1]):
                        self.skip(slug, f"skończyła się {validity[1]:%d.%m}")
                        continue
                    page_urls = [IMAGE_HOST + (p.get("images") or {}).get("at2400", "") for p in pages]
                    leaflets.append(Leaflet(
                        id=f"zabka_{slug}",
                        store=self.store,
                        title=slug.replace("-", " ").capitalize(),
                        valid_from=validity[0],
                        valid_to=validity[1],
                        source_url=base,
                        page_urls=page_urls,
                        pages_count=len(pages),
                    ))
        return leaflets

    def fetch_deals_for_leaflet(self, leaflet: Leaflet) -> List[ProductDeal]:
        with http_client() as client:
            return ocr_leaflet(client, leaflet, [(i, u) for i, u in enumerate(leaflet.page_urls, 1) if u != IMAGE_HOST])


def _validity(text: str) -> Optional[Tuple[date, date]]:
    """Pierwsze "od 16.12 do 29.12.2026" z warstwy tekstowej PDF (stopka "Informacja handlowa obowiązuje...")."""
    for m in VALIDITY_RE.finditer(text):
        d1, m1, y1, d2, m2, y2 = m.groups()
        try:
            end = date(int(y2), int(m2), int(d2))
            start_year = int(y1) if y1 else (end.year - 1 if int(m1) > int(m2) else end.year)
            start = date(start_year, int(m1), int(d1))
        except ValueError:
            continue
        if 0 <= (end - start).days <= 45:
            return start, end
    return None
