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
from .common import (ScraperError, download_page, get_json, http_client, is_current, prune_pages,
                     to_deals)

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
                self.skip(it.get("name") or str(it.get("id")), "katalog przemysłowy")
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
        used_pages = []
        pages = self._raw_pages.get(leaflet.id, [])
        with http_client() as client:
            for page_number, page in enumerate(pages, 1):
                hotspots = [h for h in page.get("hotspots") or [] if h.get("isActive", True) and h.get("product")]
                if not hotspots:
                    continue
                used_pages.append(page_number)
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
                    point = _hotspot_point(h)
                    same_price = [o for o in ocr_offers if abs(o["promo_price"] - price) < 0.005]
                    # Ta sama cena bywa na stronie kilka razy — bierzemy ofertę najbliżej pinezki produktu
                    match = min(same_price, key=lambda o: _box_distance(o.get("box"), point)) if same_price else None
                    if match:
                        offer["conditions"] = match.get("conditions")
                        offer["regular_price"] = match.get("regular_price")
                    if match and match.get("box") and _box_distance(match["box"], point) < 0.25:
                        offer["box"] = match["box"]
                    elif point:
                        offer["box"] = _box_around(point)
                    raw.append(offer)
        if self.use_ocr:
            # Strony bez produktów nie są pobierane — ich stare pliki tylko by zalegały
            prune_pages(leaflet, used_pages)
        return to_deals(raw, leaflet)

    def _ocr_page(self, client, leaflet: Leaflet, page_number: int, page: dict) -> List[dict]:
        url = (page.get("file") or {}).get("url")
        if not url:
            return []
        try:
            path = download_page(client, leaflet, page_number, url)
            return extract_offers(ocr_image(path), self.store.value, page_number)
        except OcrUnavailable:
            self.use_ocr = False
            log.warning("OCR niedostępny — Dino bez warunków promocji")
        except Exception as e:  # OCR to tylko uzupełnienie; ceny mamy z danych strony
            log.warning("OCR strony %s Dino nieudany: %s", page_number, e)
        return []


def _hotspot_point(h: dict):
    """Pinezka produktu na stronie (xPosition/yPosition w procentach) jako ułamki (x, y)."""
    try:
        return float(h["xPosition"]) / 100, float(h["yPosition"]) / 100
    except (KeyError, TypeError, ValueError):
        return None


def _box_distance(box, point) -> float:
    """Odległość pinezki od środka prostokąta oferty 'x,y,w,h' (ułamki strony)."""
    if not box or not point:
        return float("inf")
    x, y, w, h = (float(v) for v in box.split(","))
    return ((x + w / 2 - point[0]) ** 2 + (y + h / 2 - point[1]) ** 2) ** 0.5


def _box_around(point, w: float = 0.32, h: float = 0.22) -> str:
    x = min(max(point[0] - w / 2, 0.0), 1 - w)
    y = min(max(point[1] - h / 2, 0.0), 1 - h)
    return ",".join(f"{v:.4f}" for v in (x, y, w, h))


def _date(s):
    return date.fromisoformat(s[:10]) if s else None
