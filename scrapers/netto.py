"""Netto: gazetki z publicznego API Tjek (to samo, z którego korzysta netto.pl) — gotowe oferty, bez OCR.

Każda oferta ma nazwę, cenę, cenę przed obniżką, gramaturę, warunek "przy zakupie N szt.",
stronę gazetki i wycinek obrazka z gazetki.
"""
import hashlib
import re
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from extractor.parser import DealParser
from extractor.taxonomy import classify
from models import Leaflet, ProductDeal, StoreName
from .base import BaseScraper
from .common import dedupe, get_json, http_client, is_current

API = "https://squid-api.tjek.com/v2"
DEALER_ID = "acc54D"  # Netto Polska
SITE_URL = "https://www.netto.pl/gazetka-netto/"
# Katalogi bez jedzenia (zabawki, przemysłówka) pomijamy
SKIP_RE = re.compile(r"non\s*food|zabawk|ogr[oó]d|dom\b", re.I)
WARSAW = ZoneInfo("Europe/Warsaw")
UNIT_LABELS = {"g": "g", "kg": "kg", "ml": "ml", "l": "l", "cl": "cl"}


class NettoScraper(BaseScraper):
    def __init__(self):
        super().__init__(store=StoreName.NETTO)
        self._offers: Dict[str, List[dict]] = {}

    def fetch_leaflets(self) -> List[Leaflet]:
        leaflets = []
        with http_client() as client:
            catalogs = get_json(client, f"{API}/catalogs?dealer_ids={DEALER_ID}&limit=50")
            for c in catalogs:
                label = c.get("label") or "Netto gazetka"
                if SKIP_RE.search(label):
                    self.skip(label, "bez jedzenia")
                    continue
                valid_from, valid_to = _local_date(c.get("run_from")), _local_date(c.get("run_till"))
                if not is_current(valid_to):
                    self.skip(label, "stara")
                    continue
                leaflets.append(Leaflet(
                    id=f"netto_{c['id']}",
                    store=self.store,
                    title=label,
                    valid_from=valid_from,
                    valid_to=valid_to,
                    cover_image_url=(c.get("images") or {}).get("view"),
                    source_url=f"{SITE_URL}?leafletid={c['id']}",
                    pdf_url=c.get("pdf_url"),
                    pages_count=c.get("page_count") or 0,
                ))
        return leaflets

    def fetch_deals_for_leaflet(self, leaflet: Leaflet) -> List[ProductDeal]:
        catalog_id = leaflet.id.split("_", 1)[1]
        offers: List[dict] = []
        with http_client() as client:
            for offset in range(0, 2000, 100):
                batch = get_json(client, f"{API}/offers?catalog_id={catalog_id}&limit=100&offset={offset}")
                offers += batch
                if len(batch) < 100:
                    break
        raw = [r for r in (offer_to_raw(o, leaflet) for o in offers) if r]
        deals = DealParser.parse_deal_list(raw, leaflet_id=leaflet.id, store=self.store,
                                           default_valid_from=leaflet.valid_from, default_valid_to=leaflet.valid_to)
        return dedupe([d for d in deals if is_current(d.valid_to)])


def offer_to_raw(o: dict, leaflet: Leaflet) -> Optional[dict]:
    """Oferta Tjek → surowa oferta w formacie DealParser."""
    pricing = o.get("pricing") or {}
    price = pricing.get("price")
    heading = re.sub(r"\*+", "", o.get("heading") or "").strip()
    if not heading or not price:
        return None
    desc = (o.get("description") or "").strip()
    q = o.get("quantity") or {}
    size = _size_label(q, desc)
    heading = with_kind(heading, desc)
    name = f"{heading} {size}".strip() if size and size.split()[0] not in heading else heading

    conds = []
    min_pieces = (q.get("pieces") or {}).get("min")
    if min_pieces and min_pieces > 1:
        conds.append(f"przy zakupie {min_pieces} szt.")
    low = desc.lower()
    if "aplikacj" in low or "netto+" in low:
        conds.append("z aplikacją Netto")
    limit = re.search(r"limit\w*[^0-9]{0,20}(\d+)\s*(szt|kg|opak)", low)
    if limit:
        conds.append(f"limit: {limit.group(1)} {limit.group(2)}")
    pre = _regular_price(desc, pricing.get("pre_price"), price, min_pieces)
    whole = _whole_set(f"{heading} {desc}", price, pre)
    if whole:
        single = price if "gratis" in whole[1] else None
        price, pre = whole[0], pre or single
        conds = [whole[1]] + [c for c in conds if not c.startswith("przy zakupie")]
    # "DRUGI PRODUKT ZA 1 ZŁ" / "drugi produkt -50%": API podaje cenę drugiej sztuki, a kupując dwie
    # płacisz cenę regularną + tę cenę — ofertą jest średnia cena sztuki
    if pre and price < pre and re.search(r"drugi\s+produkt", desc, re.I):
        second = price
        price = round((pre + second) / 2, 2)
        conds = [c for c in conds if not c.startswith("przy zakupie")]
        conds.insert(0, f"przy zakupie 2 szt. (druga sztuka {_num(second)} zł)")
    key = f"{o.get('id')}"
    return {
        "id": f"{leaflet.id}_{hashlib.sha1(key.encode()).hexdigest()[:10]}",
        "name": name,
        "promo_price": float(price),
        "regular_price": round(float(pre), 2) if pre and pre > price else None,
        "low_30": _printed(_LOWEST_RE, desc),
        "raw_text": f"{heading}\n{desc}",
        "conditions": ", ".join(conds) or None,
        "page_number": o.get("catalog_page") or 1,
        "image_url": (o.get("images") or {}).get("zoom") or (o.get("images") or {}).get("view"),
        "valid_from": _local_date(o.get("run_from")) or leaflet.valid_from,
        "valid_to": _local_date(o.get("run_till")) or leaflet.valid_to,
    }


# Rodzaj trunku z opisu ("Polska / Wódka czysta / 40%", "Polska / półsłodkie / 750 ml")
DRINK_KIND_RE = re.compile(r"\b(wódka|likier|whisky|brandy|gin|rum|tequila|koniak|nalewka|cydr|piwo|drink|wino)\b", re.I)
WINE_STYLE_RE = re.compile(r"\b(pół)?(słodkie|wytrawne)\b|\bmusując", re.I)


def with_kind(heading: str, desc: str) -> str:
    """"Żubrówka Biała" + opis "Wódka czysta" → "Wódka Żubrówka Biała": bez rodzaju nie da się jej wyszukać."""
    if classify(heading):
        return heading
    m = DRINK_KIND_RE.search(desc)
    kind = m.group(1).capitalize() if m else ("Wino" if WINE_STYLE_RE.search(desc) else None)
    if not kind or kind.lower() in heading.lower():
        return heading
    return f"{kind} {heading}"


_PRICES = r"(\d+,\d{2}(?:\s*[;,/]\s*\d+,\d{2})*)"
_LOWEST_RE = re.compile(rf"najniższ\w+\s+cen\w+\s+z\s+30\s+dni[^:\d]*:\s*{_PRICES}", re.I)
_REGULAR_RE = re.compile(rf"cena\s+regularna(?:\s+przy\s+zakupie\s+1\s+szt\.?)?:\s*{_PRICES}", re.I)
_FREE_RE = re.compile(r"(?<![\d,])([1-9])\s?\+\s?([1-9])\s*gratis", re.I)
_BUNDLE_RE = re.compile(r"\bkup\s+(\d{1,2})\s*(?:szt\.?\s*)?za\s+(\d+(?:,\d{2})?)\s*zł", re.I)


def _printed(rx: "re.Pattern", desc: str) -> Optional[float]:
    """Cena z opisu; gdy podano kilka ("4,69; 4,79; 4,99" dla różnych smaków), najniższa — oszczędności nie wolno zawyżać."""
    m = rx.search(desc)
    return min(float(p.replace(",", ".")) for p in re.findall(r"\d+,\d{2}", m.group(1))) if m else None


def _whole_set(desc: str, price: float, regular: Optional[float]) -> Optional[Tuple[float, str]]:
    """Dane podają cenę jednej sztuki bez promocji ("2+1 GRATIS, 5,19") albo całego zestawu ("KUP 2 ZA 6 zł").
    Zwraca (cena sztuki w promocji, warunek)."""
    m = _FREE_RE.search(desc)
    if m and (not regular or abs(price - regular) < 0.005):
        paid, extra = int(m.group(1)), int(m.group(2))
        return round(price * paid / (paid + extra) + 1e-6, 2), f"{paid}+{extra} gratis"
    m = _BUNDLE_RE.search(desc)
    if m and int(m.group(1)) > 1 and abs(price - float(m.group(2).replace(",", "."))) < 0.005:
        return round(price / int(m.group(1)) + 1e-6, 2), f"przy zakupie {m.group(1)} szt."
    return None


def _regular_price(desc: str, pre: Optional[float], price: float, pieces: Optional[int]) -> Optional[float]:
    """Cena regularna jednej sztuki: wydrukowana w opisie, a gdy jej tam nie ma — z danych (pre_price)."""
    printed = _printed(_REGULAR_RE, desc)
    if printed:
        return printed
    # 13,98 zł przy 6,99 zł i "przy zakupie 2 szt." to cena obu butelek, a nie jednej bez promocji
    if pre and any(abs(pre - n * price) < 0.005 for n in {pieces or 2, 2}) and round(pre * 100) % 10 not in (0, 5, 9):
        return None
    return pre


def _size_label(q: dict, desc: str) -> str:
    """"125 g", "2,5 kg", "18 szt." — gramatura do nazwy, tak jak w gazetkach innych sklepów."""
    unit = ((q.get("unit") or {}).get("symbol") or "").lower()
    size = (q.get("size") or {}).get("from")
    if unit in UNIT_LABELS and size:
        # "4 × 100 g": dane podają wielkość jednego woreczka
        multi = re.search(rf"(?<!\d)(\d{{1,2}})\s*[x×]\s*{re.escape(_num(size))}\s*{unit}\b", desc)
        if multi and int(multi.group(1)) > 1:
            return f"{multi.group(1)} x {_num(size)} {UNIT_LABELS[unit]}"
        return f"{_num(size)} {UNIT_LABELS[unit]}"
    m = re.search(r"(\d+)\s*(szt|tb|rol\w*)\.?", desc)
    if m and int(m.group(1)) > 1:
        return f"{m.group(1)} szt."
    return ""


def _num(x: float) -> str:
    return (f"{x:.2f}".rstrip("0").rstrip(".")).replace(".", ",")


def _local_date(s: Optional[str]) -> Optional[date]:
    """"2026-12-19T23:00:00+0000" → 20.12.2026 (czas polski)."""
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z").astimezone(WARSAW).date()
    except ValueError:
        return None
