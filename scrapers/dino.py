"""Dino: gazetki z marketdino.pl — produkty i ceny ze strukturalnych danych strony (bez zgadywania).

Dane strony (Nuxt payload) zawierają dla każdej gazetki listę "hotspotów" z nazwą produktu,
EAN i ceną promocyjną. Warunków ("przy zakupie 3 szt.", cena przed obniżką) tam nie ma,
więc doczytujemy je z OCR tej samej strony, dopasowując po cenie.
"""
import logging
from datetime import date
from typing import Dict, List

from extractor.leaflet_parser import extract_offers
from extractor.ocr import OcrUnavailable, ocr_image
from models import Leaflet, ProductDeal, StoreName
from .base import BaseScraper
from .common import (ScraperError, download, get_json, http_client, image_suffix, is_current,
                     leaflet_dir, to_deals)

log = logging.getLogger(__name__)

PAYLOAD_URL = "https://marketdino.pl/gazetki/lista/standard/_payload.json"
# "in_store" = gazetka tygodniowa, "alcohol_catalog" = alkohole; "catalog" to zwykle przemysłówka
FOOD_TYPES = {"in_store", "alcohol_catalog"}
WRAPPERS = {"ShallowReactive", "Reactive", "Ref", "ShallowRef", "EmptyRef"}


def decode_payload(raw: list):
    """Dekoduje format "devalue" Nuxta (wartości to indeksy do płaskiej tablicy)."""
    memo: Dict[int, object] = {}

    def resolve(i):
        if not isinstance(i, int) or i < 0:
            return None
        if i in memo:
            return memo[i]
        v = raw[i]
        if isinstance(v, list):
            if len(v) == 2 and v[0] in WRAPPERS:
                out = resolve(v[1])
            else:
                out = [resolve(x) for x in v]
        elif isinstance(v, dict):
            out = {k: resolve(x) for k, x in v.items()}
        else:
            out = v
        memo[i] = out
        return out

    return resolve(0)


class DinoScraper(BaseScraper):
    def __init__(self, use_ocr: bool = True):
        super().__init__(store=StoreName.DINO)
        self.use_ocr = use_ocr
        self._raw_pages: Dict[str, list] = {}

    def fetch_leaflets(self) -> List[Leaflet]:
        with http_client() as client:
            data = decode_payload(get_json(client, PAYLOAD_URL))
        try:
            items = data["data"]["leaflets-list"]["standard"]
        except (KeyError, TypeError):
            raise ScraperError("Dino zmieniło format danych gazetek")
        leaflets = []
        for it in items:
            if it.get("promoNewsType") not in FOOD_TYPES:
                continue
            valid_from = _date(it.get("activeFrom"))
            valid_to = _date(it.get("activeTo"))
            if not is_current(valid_to):
                continue
            leaflet = Leaflet(
                id=f"dino_{it['id']}",
                store=self.store,
                title=it.get("name") or "Dino gazetka",
                valid_from=valid_from,
                valid_to=valid_to,
                source_url="https://marketdino.pl/gazetki",
                pdf_url=(it.get("pdf") or {}).get("file"),
                page_urls=[((p.get("file") or {}).get("url") or "") for p in it.get("pages") or []],
                pages_count=len(it.get("pages") or []),
            )
            self._raw_pages[leaflet.id] = it.get("pages") or []
            leaflets.append(leaflet)
        return leaflets

    def fetch_deals_for_leaflet(self, leaflet: Leaflet) -> List[ProductDeal]:
        raw = []
        with http_client() as client:
            for page_number, page in enumerate(self._raw_pages.get(leaflet.id, []), 1):
                hotspots = [h for h in page.get("hotspots") or [] if h.get("isActive", True) and h.get("product")]
                if not hotspots:
                    continue
                ocr_offers = self._ocr_page(client, leaflet, page_number, page) if self.use_ocr else []
                for h in hotspots:
                    product = h["product"]
                    try:
                        price = float(product.get("price"))
                    except (TypeError, ValueError):
                        continue
                    offer = {
                        "id": f"{leaflet.id}_{h.get('id')}",
                        "name": product.get("name", "").strip(),
                        "promo_price": price,
                        "page_number": page_number,
                        "raw_text": f"{product.get('name')} {price:.2f} zł (EAN {h.get('ean')})",
                    }
                    match = next((o for o in ocr_offers if abs(o["promo_price"] - price) < 0.005), None)
                    if match:
                        offer["conditions"] = match.get("conditions")
                        offer["regular_price"] = match.get("regular_price")
                    raw.append(offer)
        return to_deals(raw, leaflet)

    def _ocr_page(self, client, leaflet: Leaflet, page_number: int, page: dict) -> List[dict]:
        url = (page.get("file") or {}).get("url")
        if not url:
            return []
        try:
            path = download(client, url, leaflet_dir(leaflet) / f"page-{page_number:03d}{image_suffix(url)}")
            return extract_offers(ocr_image(path), self.store.value, page_number)
        except OcrUnavailable:
            self.use_ocr = False
            log.warning("OCR niedostępny — Dino bez warunków promocji")
        except Exception as e:  # OCR to tylko uzupełnienie; ceny mamy z danych strony
            log.warning("OCR strony %s Dino nieudany: %s", page_number, e)
        return []


def _date(s):
    return date.fromisoformat(s[:10]) if s else None
