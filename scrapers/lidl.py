"""Lidl: lista gazetek z lidl.pl, strony z API leaflets.schwarz, oferty z OCR stron."""
import re
from datetime import date
from typing import List

from models import Leaflet, ProductDeal, StoreName
from .base import BaseScraper
from .common import get_json, get_text, http_client, is_current, ocr_leaflet

LIST_URL = "https://www.lidl.pl/c/nasze-gazetki/s10008614"
FLYER_API = "https://endpoints.leaflets.schwarz/v4/flyer?flyer_identifier={slug}&region_id=0&region_code=0"


class LidlScraper(BaseScraper):
    def __init__(self):
        super().__init__(store=StoreName.LIDL)

    def fetch_leaflets(self) -> List[Leaflet]:
        leaflets = []
        with http_client() as client:
            html = get_text(client, LIST_URL)
            # Tylko gazetki spożywcze — katalogi (zabawki, alkohole, przemysłówka) pomijamy
            slugs = sorted({s for s in re.findall(r"/gazetki/([a-z0-9-]+)/", html) if "katalog" not in s})
            for slug in slugs:
                flyer = get_json(client, FLYER_API.format(slug=slug)).get("flyer") or {}
                if flyer.get("name") != "Gazetka":
                    continue
                valid_from = _date(flyer.get("offerStartDate") or flyer.get("startDate"))
                valid_to = _date(flyer.get("offerEndDate") or flyer.get("endDate"))
                if not is_current(valid_to):
                    continue
                pages = flyer.get("pages") or []
                leaflets.append(Leaflet(
                    id=f"lidl_{slug}",
                    store=self.store,
                    title=f"Lidl gazetka od {valid_from:%d.%m}" if valid_from else "Lidl gazetka",
                    valid_from=valid_from,
                    valid_to=valid_to,
                    cover_image_url=flyer.get("thumbnailUrl"),
                    source_url=flyer.get("flyerUrlAbsolute") or LIST_URL,
                    pdf_url=flyer.get("pdfUrl"),
                    page_urls=[p.get("zoom") or p.get("image") for p in pages],
                    pages_count=len(pages),
                ))
        return leaflets

    def fetch_deals_for_leaflet(self, leaflet: Leaflet) -> List[ProductDeal]:
        with http_client() as client:
            return ocr_leaflet(client, leaflet, [(i, u) for i, u in enumerate(leaflet.page_urls, 1) if u])


def _date(s):
    return date.fromisoformat(s[:10]) if s else None
