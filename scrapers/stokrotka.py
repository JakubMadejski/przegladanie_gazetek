"""Stokrotka: gazetki ze stokrotka.pl, strony jako obrazy, oferty z OCR stron."""
import re
from datetime import date
from typing import List, Optional, Tuple

import httpx

from models import Leaflet, ProductDeal, StoreName
from .base import BaseScraper
from .common import get_text, http_client, is_current, ocr_leaflet

BASE = "https://stokrotka.pl"
LIST_URL = f"{BASE}/oferta/gazetki-promocyjne/"
# Gazetki tygodniowe formatów sklepów; katalogi (święta, kalendarze, kaucja) pomijamy
LEAFLET_RE = re.compile(r"/oferta/gazetki-promocyjne/((?:supermarket|market)-(\d+))\.html")
VALIDITY_RE = re.compile(r"od\s+(\d{1,2})\.(\d{2})\.(\d{4})\s+do\s+(\d{1,2})\.(\d{2})\.(\d{4})")
# "/data/domains/1/pl/c_browser_press_online/214/1512/images/1-supermarket-52-26-online.jpg"
PAGE_IMG_RE = re.compile(r"(/data/domains/\d+/pl/c_browser_press_online/\d+/\d+/images/)(\d+)(-[a-z0-9-]+\.jpg)")
MAX_PAGES = 150
MAX_MISSES = 8  # strony z reklamami mają inne nazwy plików — kilka braków z rzędu to jeszcze nie koniec


class StokrotkaScraper(BaseScraper):
    def __init__(self):
        super().__init__(store=StoreName.STOKROTKA)

    def fetch_leaflets(self) -> List[Leaflet]:
        leaflets = []
        with http_client() as client:
            slugs = list(dict.fromkeys(LEAFLET_RE.findall(get_text(client, LIST_URL))))
            for slug, number in slugs:
                url = f"{LIST_URL}{slug}.html"
                html = get_text(client, url)
                validity = parse_validity(html)
                if not validity or not is_current(validity[1]):
                    continue
                pages = page_urls(client, html)
                if not pages:
                    continue
                kind = slug.split("-")[0]
                leaflets.append(Leaflet(
                    id=f"stokrotka_{slug}",
                    store=self.store,
                    title=f"Stokrotka {kind.capitalize()} od {validity[0]:%d.%m}",
                    valid_from=validity[0],
                    valid_to=validity[1],
                    source_url=url,
                    page_urls=pages,
                    pages_count=len(pages),
                ))
        return leaflets

    def fetch_deals_for_leaflet(self, leaflet: Leaflet) -> List[ProductDeal]:
        with http_client() as client:
            return ocr_leaflet(client, leaflet, list(enumerate(leaflet.page_urls, 1)))


def parse_validity(html: str) -> Optional[Tuple[date, date]]:
    """"Obowiązuje od 21.12.2026 do 28.12.2026." z nagłówka gazetki."""
    m = VALIDITY_RE.search(html)
    if not m:
        return None
    d1, m1, y1, d2, m2, y2 = map(int, m.groups())
    try:
        return date(y1, m1, d1), date(y2, m2, d2)
    except ValueError:
        return None


def page_urls(client: httpx.Client, html: str) -> List[str]:
    """Strona pokazuje od razu tylko kilka pierwszych stron; kolejne mają ten sam wzór nazwy pliku."""
    # Najczęstszy wzór nazwy (strona 0 to pusta okładka "0-pustka.jpg")
    found = [(m.group(1), m.group(3)) for m in PAGE_IMG_RE.finditer(html) if int(m.group(2)) > 0]
    if not found:
        return []
    folder, suffix = max(set(found), key=found.count)
    prefix = BASE + folder
    urls, misses = [], 0
    for n in range(1, MAX_PAGES + 1):
        url = f"{prefix}{n}{suffix}"
        try:
            ok = client.head(url).status_code == 200
        except httpx.HTTPError:
            ok = False
        if ok:
            urls.append(url)
            misses = 0
        else:
            misses += 1
            if misses >= MAX_MISSES:
                break
    return urls
