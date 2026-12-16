"""Biedronka: gazetki spożywcze z biedronka.pl, strony z leaflet-api, oferty z OCR stron."""
import re
from datetime import date, timedelta
from typing import List

from models import Leaflet, ProductDeal, StoreName
from .base import BaseScraper
from .common import get_json, get_text, http_client, ocr_leaflet

LIST_URL = "https://www.biedronka.pl/pl/gazetki"
LEAFLET_API = "https://leaflet-api.prod.biedronka.cloud/api/leaflets/{uuid}?ctx=web"
# Gazetki z jedzeniem; pomijamy "home", "drogeria", zabawki, "hity i inspiracje" (przemysłówka)
FOOD_RE = re.compile(r"codziennie-niskie-ceny|festiwal|oferta")
SKIP_RE = re.compile(r"home|drogeri|zabaw|inspiracj|good-to-go")


class BiedronkaScraper(BaseScraper):
    def __init__(self):
        super().__init__(store=StoreName.BIEDRONKA)

    def fetch_leaflets(self) -> List[Leaflet]:
        today = date.today()
        leaflets = []
        with http_client() as client:
            html = get_text(client, LIST_URL)
            presses = dict(re.findall(r"/pl/press,id,([a-z0-9]+),title,([a-z0-9-]+)", html))
            for press_id, slug in presses.items():
                if not FOOD_RE.search(slug) or SKIP_RE.search(slug):
                    continue
                valid_from = _date_from_slug(slug, today)
                # Gazetka sprzed ponad tygodnia już nie obowiązuje; ważność stron i tak czytamy z OCR
                if valid_from and not (today - timedelta(days=7) <= valid_from <= today + timedelta(days=7)):
                    continue
                url = f"https://www.biedronka.pl/pl/press,id,{press_id},title,{slug}"
                m = re.search(r'galleryLeaflet\.init\("([0-9a-f-]{36})"\)', get_text(client, url))
                if not m:
                    continue
                data = get_json(client, LEAFLET_API.format(uuid=m.group(1)))
                pages = sorted(data.get("images_desktop") or [], key=lambda p: p.get("page", 0))
                page_urls = [next((u for u in reversed(p.get("images") or []) if u), None) for p in pages]
                leaflets.append(Leaflet(
                    id=f"biedronka_{press_id}",
                    store=self.store,
                    title=slug.replace("-", " ").capitalize(),
                    valid_from=valid_from,
                    valid_to=valid_from + timedelta(days=6) if valid_from else None,
                    source_url=url,
                    page_urls=[u for u in page_urls if u],
                    pages_count=len(page_urls),
                ))
        return leaflets

    def fetch_deals_for_leaflet(self, leaflet: Leaflet) -> List[ProductDeal]:
        with http_client() as client:
            deals = ocr_leaflet(client, leaflet, list(enumerate(leaflet.page_urls, 1)))
        # Prawdziwa ważność jest wydrukowana na stronach — zawężamy gazetkę do niej
        ends = [d.valid_to for d in deals if d.valid_to]
        if ends:
            leaflet.valid_to = max(ends)
        return deals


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
