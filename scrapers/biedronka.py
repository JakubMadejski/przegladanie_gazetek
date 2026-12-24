"""Biedronka: gazetki spożywcze z biedronka.pl, strony z leaflet-api, oferty z OCR stron."""
import re
from datetime import date, timedelta
from typing import List, Optional

from models import Leaflet, ProductDeal, StoreName
from .base import BaseScraper
from .common import LeafletGone, ScraperError, get_json, get_text, http_client, ocr_leaflet

LIST_URL = "https://www.biedronka.pl/pl/gazetki"
LEAFLET_API = "https://leaflet-api.prod.biedronka.cloud/api/leaflets/{uuid}?ctx=web"
LIST_LINK_RE = re.compile(r"/pl/press,id,([a-z0-9]+),title,([a-z0-9-]+)")
# Gazetki z jedzeniem poznajemy po adresie; reszta to przemysłówka i katalogi
FOOD_RE = re.compile(r"codziennie-niskie-ceny|festiwal|oferta")
SKIP_RES = [(re.compile(p), why) for p, why in (
    (r"home|drogeri|zabaw|inspiracj", "przemysłówka"),
    (r"good-to-go", "poradnik, nie oferta"),
    (r"^biek\b", "oferta dostaw BIEK, nie sklepów"),
    (r"happy-hours", "ceny tylko w wybranych godzinach"),
)]
# Strony gazetki miewają ważność dłuższą niż tydzień (22.12 → 30.12); minione i tak odrzucamy po datach stron
MAX_AGE = timedelta(days=14)
GALLERY_RE = re.compile(r'galleryLeaflet\.init\("([0-9a-f-]{36})"\)')


class BiedronkaScraper(BaseScraper):
    def __init__(self):
        super().__init__(store=StoreName.BIEDRONKA)

    def fetch_leaflets(self) -> List[Leaflet]:
        today = date.today()
        leaflets = []
        with http_client() as client:
            presses = dict(LIST_LINK_RE.findall(get_text(client, LIST_URL)))
            if not presses:
                raise ScraperError("Biedronka zmieniła stronę z gazetkami — nie widać żadnej")
            for press_id, slug in presses.items():
                why = skip_reason(slug, today)
                if why:
                    self.skip(slug, why)
                    continue
                with self.guard(f"biedronka_{press_id}", slug):
                    leaflets.append(self._leaflet(client, press_id, slug, today))
        return leaflets

    def _leaflet(self, client, press_id: str, slug: str, today: date) -> Leaflet:
        url = f"https://www.biedronka.pl/pl/press,id,{press_id},title,{slug}"
        html = get_text(client, url)
        m = GALLERY_RE.search(html)
        if not m:
            # Zdjęta gazetka: jej adres pokazuje po prostu listę gazetek (choć lista nadal do niej linkuje)
            if LIST_LINK_RE.search(html):
                raise LeafletGone(f"{url} → lista gazetek")
            raise ScraperError("na stronie nie ma przeglądarki gazetki")
        data = get_json(client, LEAFLET_API.format(uuid=m.group(1)))
        pages = sorted(data.get("images_desktop") or [], key=lambda p: p.get("page", 0))
        page_urls = [next((u for u in reversed(p.get("images") or []) if u), None) for p in pages]
        page_urls = [u for u in page_urls if u]
        if not page_urls:
            raise ScraperError("gazetka bez stron")
        valid_from = _date_from_slug(slug, today)
        return Leaflet(
            id=f"biedronka_{press_id}",
            store=self.store,
            title=slug.replace("-", " ").capitalize(),
            valid_from=valid_from,
            valid_to=valid_from + timedelta(days=6) if valid_from else None,
            source_url=url,
            page_urls=page_urls,
            pages_count=len(page_urls),
        )

    def fetch_deals_for_leaflet(self, leaflet: Leaflet) -> List[ProductDeal]:
        with http_client() as client:
            deals = ocr_leaflet(client, leaflet, list(enumerate(leaflet.page_urls, 1)))
        # Prawdziwa ważność jest wydrukowana na stronach — zawężamy gazetkę do niej
        ends = [d.valid_to for d in deals if d.valid_to]
        if ends:
            leaflet.valid_to = max(ends)
        return deals


def skip_reason(slug: str, today: date) -> Optional[str]:
    """Dlaczego nie bierzemy gazetki o tym adresie (None = bierzemy)."""
    for rx, why in SKIP_RES:
        if rx.search(slug):
            return why
    if not FOOD_RE.search(slug):
        return "nie wygląda na gazetkę spożywczą"
    valid_from = _date_from_slug(slug, today)
    if valid_from and valid_from < today - MAX_AGE:
        return f"stara (od {valid_from:%d.%m})"
    if valid_from and valid_from > today + MAX_AGE:
        return f"dopiero od {valid_from:%d.%m}"
    return None


def _date_from_slug(slug: str, today: date):
    m = re.search(r"od-(\d{1,2})-(\d{1,2})", slug)
    if not m:
        return None
    day, month = int(m.group(1)), int(m.group(2))
    year = today.year - 1 if month - today.month > 6 else today.year + 1 if today.month - month > 6 else today.year
    try:
        return date(year, month, day)
    except ValueError:
        return None
