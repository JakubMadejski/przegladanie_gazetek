"""Dino: gazetki z marketdino.pl — produkty i ceny ze strukturalnych danych strony (bez zgadywania).

Dane strony (Nuxt payload) zawierają dla każdej gazetki listę "hotspotów" z nazwą produktu,
EAN i ceną promocyjną. Warunków ("przy zakupie 3 szt.", cena przed obniżką) tam nie ma,
więc doczytujemy je z opisów produktów na tej samej stronie (OCR), dopasowując po nazwie i cenie.
"""
import logging
import re
from dataclasses import replace
from datetime import date
from typing import Dict, List, Optional

from extractor.dino_tiles import (add_size, find_tiles, fits_unit_price, lowest_price, match_tile, name_score, net_unit_price, price_beside_name, price_confirmed,
                                  printed_price, same_product, settle_prices, tile_box, tile_crop, tile_dates, tile_terms)
from extractor.leaflet_parser import extract_offers
from extractor.ocr import OcrPage, OcrUnavailable, ocr_image, ocr_region
from extractor.price_reread import reread_price
from extractor.taxonomy import classify
from models import Leaflet, ProductDeal, StoreName
from .base import BaseScraper
from .common import (ScraperError, download_page, get_json, http_client, is_current, leaflet_dir, prune_pages,
                     to_deals)
from .printed_dates import page_dates
from .thumbs import pin_hint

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
                ocr = self._ocr_page(client, leaflet, page_number, page) if self.use_ocr else None
                raw += page_offers(hotspots, page_number, leaflet, ocr)
        if self.use_ocr:
            # Strony bez produktów nie są pobierane — ich stare pliki tylko by zalegały
            prune_pages(leaflet, used_pages)
        return to_deals(raw, leaflet)

    def recheck(self, leaflet: Leaflet, deals: List[ProductDeal]) -> List[ProductDeal]:
        """Oferty z gazetki, której sklep chwilowo nie pokazuje, sprawdza jeszcze raz ze stronami zapisanymi na dysku."""
        pages = {int(f.name[5:8]): f for f in leaflet_dir(leaflet).glob("page-*") if f.suffix not in (".json", ".part")}
        out = []
        for number in sorted({d.page_number for d in deals}):
            mine = [d for d in deals if d.page_number == number]
            try:
                ocr = ocr_image(pages[number])
            except (KeyError, OcrUnavailable, OSError, ValueError, RuntimeError):
                out += mine
                continue
            again = {r["id"]: r for r in page_offers([_as_hotspot(d) for d in mine], number, leaflet, ocr)}
            fresh = {d.id: d for d in to_deals([{**r, "valid_from": r.get("valid_from") or d.valid_from,
                                                 "valid_to": r.get("valid_to") or d.valid_to}
                                                for d in mine for r in [again.get(d.id)] if r], leaflet)}
            out += [fresh.get(d.id, d) for d in mine]
        return out

    def _ocr_page(self, client, leaflet: Leaflet, page_number: int, page: dict) -> Optional[OcrPage]:
        url = (page.get("file") or {}).get("url")
        if not url:
            return None
        try:
            return ocr_image(download_page(client, leaflet, page_number, url))
        except OcrUnavailable:
            self.use_ocr = False
            log.warning("OCR niedostępny — Dino bez warunków promocji")
        except Exception as e:  # OCR to tylko uzupełnienie; ceny mamy z danych strony
            log.warning("OCR strony %s Dino nieudany: %s", page_number, e)
        return None


# Dalej od pinezki niż tyle (ułamek strony) to już sąsiedni produkt, nawet gdy ma tę samą cenę
MAX_MATCH_DISTANCE = 0.25


def page_offers(hotspots: List[dict], page_number: int, leaflet: Leaflet, ocr: Optional[OcrPage] = None) -> List[dict]:
    """Surowe oferty strony: nazwa i cena z danych Dino, warunki i cena regularna z opisu na stronie (OCR)."""
    tiles = find_tiles(ocr) if ocr else []
    nearby = extract_offers(ocr, StoreName.DINO.value, page_number) if ocr else []
    # Okładka podaje godziny otwarcia ("24-27.12 nieczynne"), a nie daty promocji
    dates = page_dates(ocr, leaflet) if ocr and page_number > 1 else None
    raw, settled = [], set()
    taken = _tiles_of(hotspots, ocr, tiles)
    prices = [_price_of(h) for h in hotspots]
    for h in hotspots:
        product = h["product"]
        try:
            price = float(product.get("price"))
        except (TypeError, ValueError):
            continue
        name = (product.get("name") or "").strip()
        offer = {
            "id": f"{leaflet.id}_{h.get('id')}",
            "name": name,
            "promo_price": price,
            "page_number": page_number,
            "raw_text": f"{name} {price:.2f} zł (EAN {h.get('ean')})",
        }
        if dates:
            offer["valid_from"], offer["valid_to"] = dates
        if classify(name) in ("mieso", "wedliny") and not re.search(r"\d", name):
            offer["unit_info"] = "1 kg"           # paczki mają gramaturę w nazwie; bez niej to cena za kg z lady
        point = _hotspot_point(h)
        if point:
            offer["box"] = _box_around(point)
            if h.get("exact", True):
                offer["thumb_box"] = pin_hint(point)
        tile, count, confirmed, disputed = taken.get(h.get("id")), None, False, False
        if not tile and tiles:
            tile = _disputed_tile(name, tiles, taken.values())
        if tile:
            add_size(tile, name)
            each = printed_price(tile)
            if each and tile.tiers.get(1) and abs(price - tile.tiers[1]) < 0.005 and each < price:
                offer["promo_price"] = price = each       # "2+2 GRATIS, 13,49 cena bez promocji", a w danych właśnie 13,49
        if tile and not price_confirmed(tile, price, tile_terms(tile, price)[0]):
            big = _reread(ocr, tile)
            if big and abs(big - price) < 0.005:
                tile.price_line = replace(tile.price_line, text=f"{big:.2f}")
            printed = printed_price(tile, big) if same_product(name, tile) else None
            if printed and abs(printed - price) > 0.005:
                # Dane strony mówią co innego niż dwa zgodne napisy w gazetce (149,99 i 179,95): liczy się gazetka
                offer["raw_text"] += f"; cena w gazetce: {printed:.2f} zł"
                offer["promo_price"] = price = printed
                disputed = True
        if tile:
            if id(tile) not in settled and ocr.path is not None:
                settle_prices(tile, price, lambda scale: _read_again(ocr, tile, scale))
                settled.add(id(tile))
            count, offer["regular_price"] = tile_terms(tile, price)
            offer["box"] = tile_box(tile, ocr)
            offer["raw_text"] += f"; w gazetce: {tile.name}"
            offer.update(tile_dates(tile, leaflet))
            offer["low_30"] = lowest_price(tile, price)
            net = net_unit_price(tile, price)
            if net:
                offer["unit_price"] = net
            offer["size_text"] = tile.name
            # Spór z danymi strony rozstrzyga dopiero drugi, inaczej zapisany dowód: cena za kg/l przy gramaturze
            # albo "2 szt. - 9,99 zł" zgodne z dużą ceną
            confirmed = price_confirmed(tile, price, count) and (not disputed or fits_unit_price(tile, price) or bool(count))
        if count:
            # "3+1 gratis": cena działa tylko na pełne czwórki, a "przy zakupie 4 szt." także na piątą sztukę
            offer["conditions"] = (f"{tile.free[0]}+{tile.free[1]} gratis" if tile.free and sum(tile.free) == count
                                   else f"przy zakupie {count} {'opak.' if tile.packs else 'szt.'}")
        elif not tile or not (tile.before or tile.unclear or tile.tiers.get(1) == price):
            near = _nearby_offer(nearby, name, price, point)
            if near:
                offer["conditions"] = near.get("conditions")
                confirmed = confirmed or not tile and name_score(name, near["name"]) >= 0.6
                offer["regular_price"] = offer.get("regular_price") or near.get("regular_price")
                if not tile and near.get("box"):
                    offer["box"] = near["box"]
        if not confirmed and not disputed and ocr and not count and prices.count(round(price, 2)) == 1:
            confirmed = price_beside_name(ocr, name, price)
        offer["unconfirmed"] = not confirmed
        raw.append(offer)
    return raw


def _price_of(h: dict) -> Optional[float]:
    try:
        return round(float(h["product"].get("price")), 2)
    except (TypeError, ValueError):
        return None


def _as_hotspot(d: ProductDeal) -> dict:
    """Pinezka odtworzona z zapisanej oferty; w raw_text jest cena z danych strony, nawet gdy liczy się ta z gazetki."""
    m = re.match(r"(.*) (\d+\.\d\d) zł \(EAN (\w+)\)", d.raw_text or "", re.S)
    x, y, w, h = (float(v) for v in d.source_box.split(",")) if d.source_box else (0.5, 0.5, 0, 0)
    return {"id": d.id.rsplit("_", 1)[-1], "ean": m and m.group(3), "xPosition": (x + w / 2) * 100, "yPosition": (y + h / 2) * 100,
            "exact": False,                          # środek opisu, a nie miejsce na zdjęciu (thumbs.py pamięta pinezki)
            "product": {"name": m.group(1) if m else d.name, "price": m.group(2) if m else d.promo_price}}


def _tiles_of(hotspots: List[dict], ocr: Optional[OcrPage], tiles: list) -> dict:
    """{id pinezki: opis na stronie z tą samą nazwą i ceną}."""
    out = {}
    for h in hotspots if tiles else []:
        try:
            tile = match_tile(ocr, tiles, (h["product"].get("name") or "").strip(), float(h["product"].get("price")), _hotspot_point(h))
        except (TypeError, ValueError):
            continue
        if tile:
            out[h.get("id")] = tile
    return out


def _disputed_tile(name: str, tiles: list, taken):
    """Opis tego produktu z inną ceną niż w danych strony; tylko jeden możliwy i nie cudzy."""
    same = [t for t in tiles if not t.bare and not any(t is o for o in taken) and same_product(name, t)]
    return same[0] if len(same) == 1 else None


def _reread(ocr: OcrPage, tile) -> Optional[float]:
    """Duża cena przeczytana jeszcze raz z powiększonego wycinka ("585" to 5,89)."""
    if not tile.price_line or ocr.path is None:
        return None
    return reread_price(ocr.path, tile.price_line, None, ocr_region).value


def _read_again(ocr: OcrPage, tile, scale: int) -> list:
    """Opis produktu przeczytany jeszcze raz z powiększonego wycinka."""
    try:
        return ocr_region(ocr.path, tile_crop(tile), scale)
    except Exception:                    # to tylko sprawdzenie; bez niego zostaje pierwszy odczyt
        return []


def _nearby_offer(offers: List[dict], name: str, price: float, point) -> Optional[dict]:
    """Oferta z OCR z tą samą ceną tuż przy pinezce (gdy opisu produktu nie udało się odczytać)."""
    same = [(_box_distance(o.get("box"), point), o) for o in offers if abs(o["promo_price"] - price) < 0.005]
    same = [(d, o) for d, o in same if d < MAX_MATCH_DISTANCE and (name_score(name, o["name"]) >= 0.34 or d < 0.12)]
    return min(same, key=lambda x: x[0])[1] if same else None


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
