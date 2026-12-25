"""POLOmarket: gazetki z polomarket.pl (przeglądarka FlippingBook), strony jako obrazy, oferty z OCR stron."""
import html as htmllib
import re
from datetime import date
from typing import List, Optional, Tuple
from urllib.parse import unquote

from models import Leaflet, ProductDeal, StoreName
from .base import BaseScraper
from .common import ScraperError, get_text, http_client, is_current, ocr_leaflet

LIST_URL = "https://polomarket.pl/gazetka"
# Karta gazetki: link z adresem przeglądarki, tytuł i "21.12 - 23.12"
CARD_RE = re.compile(
    r'<a href="/gazetka/\d+\?path=([^"]+)"[^>]*>.*?card__title[^>]*>([^<]+)</div>\s*'
    r'<div class="card__description"[^>]*>([^<]+)</div>', re.S)
# Zakładka "Katalog" jest tylko w danych strony. Nie są to promocje do planu zakupów: ceny za punkty
# "frikasy", nowości w cenach regularnych, fajerwerki, alkohole bez cen — pokazujemy, że je pominęliśmy
CATALOG_RE = re.compile(r'\{id:\d+,catalogType:(?!"leaflet")[^,]+,name:"([^"]+)"')
DATES_RE = re.compile(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?\s*[-–]\s*(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?")
VIEWER_HOST = "https://gazetki.polomarket.pl/"
PAGE_IMG = "files/assets/common/page-html5-substrates/page{n:04d}_4.jpg"


class PolomarketScraper(BaseScraper):
    def __init__(self):
        super().__init__(store=StoreName.POLOMARKET)

    def fetch_leaflets(self) -> List[Leaflet]:
        today = date.today()
        leaflets = []
        with http_client() as client:
            html = get_text(client, LIST_URL)
            cards = CARD_RE.findall(html)
            if not cards and "/gazetka/" in html:
                raise ScraperError("POLOmarket zmienił stronę z gazetkami — nie umiem jej odczytać")
            links = len(set(re.findall(r'href="/gazetka/(\d+)\?path=', html)))
            if links > len(cards):   # inaczej brakująca gazetka zniknęłaby bez śladu
                self.problems.append(f"z listy odczytano {len(cards)} z {links} gazetek")
            for name in dict.fromkeys(CATALOG_RE.findall(html)):
                self.skip(name, "katalog bez zwykłych promocji spożywczych")
            for path, title, dates in cards:
                viewer = unquote(htmllib.unescape(path)).rstrip("/") + "/"
                title = htmllib.unescape(title).strip()
                validity = parse_dates(dates, today)
                slug = viewer.rstrip("/").rsplit("/", 1)[-1]
                if validity and not is_current(validity[1]):
                    self.skip(f"{title} {dates.strip()}", "skończyła się")
                    continue
                with self.guard(f"polomarket_{slug}", f"{title} {dates.strip()}"):
                    if not viewer.startswith(VIEWER_HOST) or not validity:
                        raise ScraperError(f"nieznany adres lub daty ({viewer})")
                    count = page_count(get_text(client, viewer))
                    if not count:
                        raise ScraperError("gazetka bez stron")
                    leaflets.append(Leaflet(
                        id=f"polomarket_{slug}",
                        store=self.store,
                        title=title,
                        valid_from=validity[0],
                        valid_to=validity[1],
                        source_url=viewer,
                        page_urls=[viewer + PAGE_IMG.format(n=n) for n in range(1, count + 1)],
                        pages_count=count,
                    ))
        return leaflets

    def fetch_deals_for_leaflet(self, leaflet: Leaflet) -> List[ProductDeal]:
        with http_client() as client:
            return ocr_leaflet(client, leaflet, list(enumerate(leaflet.page_urls, 1)))


def page_count(viewer_html: str) -> int:
    """Przeglądarka linkuje kolejne strony jako "./2/", "./3/"… — największy numer to liczba stron."""
    numbers = [int(n) for n in re.findall(r'href="\./(\d+)/"', viewer_html)]
    return max(numbers) if numbers else 0


def parse_dates(text: str, today: date) -> Optional[Tuple[date, date]]:
    """"21.12 - 23.12" (rok z kontekstu: gazetka z grudnia może sięgać stycznia)."""
    m = DATES_RE.search(text)
    if not m:
        return None
    d1, m1, y1, d2, m2, y2 = m.groups()
    try:
        end_year = int(y2) if y2 else today.year + (1 if int(m2) < today.month - 6 else 0)
        end = date(end_year, int(m2), int(d2))
        start = date(int(y1) if y1 else end.year - (1 if int(m1) > int(m2) else 0), int(m1), int(d1))
    except ValueError:
        return None
    return start, end
