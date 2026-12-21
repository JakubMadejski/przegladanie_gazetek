"""Wspólne narzędzia scraperów: HTTP, pobieranie stron gazetek i OCR → oferty."""
import hashlib
import logging
import re
from datetime import date
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx

from extractor.group_offers import extract_group_offers
from extractor.leaflet_parser import extract_offers, page_date_range
from extractor.normalizer import strip_accents
from extractor.ocr import ocr_image
from extractor.parser import DealParser
from models import GroupOffer, Leaflet, ProductDeal, StoreName

log = logging.getLogger(__name__)

LEAFLETS_DIR = Path(__file__).resolve().parent.parent / "data" / "leaflets"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "pl-PL,pl;q=0.9",
}


class ScraperError(RuntimeError):
    """Źródło gazetek zmieniło format lub jest niedostępne."""


def http_client() -> httpx.Client:
    return httpx.Client(headers=HEADERS, timeout=30.0, follow_redirects=True)


def get_text(client: httpx.Client, url: str) -> str:
    r = client.get(url)
    if r.status_code != 200:
        raise ScraperError(f"{url} → HTTP {r.status_code}")
    return r.text


def get_json(client: httpx.Client, url: str):
    r = client.get(url)
    if r.status_code != 200:
        raise ScraperError(f"{url} → HTTP {r.status_code}")
    return r.json()


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", strip_accents(text)).strip("-")[:60]


def leaflet_dir(leaflet: Leaflet) -> Path:
    return LEAFLETS_DIR / slugify(leaflet.store.value) / slugify(leaflet.id)


def download(client: httpx.Client, url: str, dest: Path) -> Path:
    """Pobiera plik, chyba że już jest na dysku (ponowny sync nie ściąga tego samego)."""
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    r = client.get(url)
    if r.status_code != 200:
        raise ScraperError(f"{url} → HTTP {r.status_code}")
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.write_bytes(r.content)
    tmp.replace(dest)
    return dest


def image_suffix(url: str) -> str:
    m = re.search(r"\.(jpe?g|png|webp)(?:$|\?)", url.lower())
    return "." + (m.group(1) if m else "jpg")


def page_file(leaflet: Leaflet, page_number: int, url: str) -> Path:
    """Plik strony w cache: numer strony + skrót adresu obrazka (bez parametrów podpisu CDN).

    Gdy sklep podmieni gazetkę (np. usunie stronę), pod tym samym numerem jest inny obrazek z innym
    adresem — pobieramy go od nowa, zamiast czytać starą stronę z dysku.
    """
    digest = hashlib.sha1(urlsplit(url).path.encode()).hexdigest()[:8]
    return leaflet_dir(leaflet) / f"page-{page_number:03d}-{digest}{image_suffix(url)}"


def download_page(client: httpx.Client, leaflet: Leaflet, page_number: int, url: str) -> Path:
    """Pobiera stronę gazetki do cache i usuwa starsze wersje tej strony."""
    dest = page_file(leaflet, page_number, url)
    if not dest.exists():
        download(client, url, dest)
        # Stara nazwa bez skrótu ("page-064.webp"): ten sam obrazek → zachowujemy gotowy OCR
        legacy = dest.with_name(f"page-{page_number:03d}{dest.suffix}")
        legacy_ocr = legacy.with_name(legacy.name + ".ocr.json")
        if legacy.exists() and legacy_ocr.exists() and legacy.read_bytes() == dest.read_bytes():
            legacy_ocr.replace(dest.with_name(dest.name + ".ocr.json"))
    keep = {dest.name, dest.name + ".ocr.json"}
    for f in dest.parent.glob(f"page-{page_number:03d}[-.]*"):
        if f.name not in keep:
            f.unlink()
    return dest


def prune_pages(leaflet: Leaflet, page_numbers: Iterable[int]) -> None:
    """Usuwa z cache strony, których w gazetce już nie ma (inaczej dawałyby stare promocje na grupy)."""
    keep = set(page_numbers)
    folder = leaflet_dir(leaflet)
    if not keep or not folder.is_dir():
        return
    for f in folder.glob("page-*"):
        m = re.match(r"page-(\d+)", f.name)
        if m and int(m.group(1)) not in keep:
            f.unlink()


def ocr_page_offers(
    client: httpx.Client, leaflet: Leaflet, page_number: int, image_url: str
) -> List[Dict]:
    """Pobiera obraz strony, robi OCR i zwraca surowe oferty (format DealParser).

    Jeśli na stronie wydrukowano zakres dat ("ŚRODA - SOBOTA 16.12-19.12"), oferty dostają te daty.
    """
    path = download_page(client, leaflet, page_number, image_url)
    page = ocr_image(path)
    offers = extract_offers(page, leaflet.store.value, page_number=page_number)
    dates = page_date_range(page, ref=leaflet.valid_from or date.today())
    if dates:
        for o in offers:
            o["valid_from"], o["valid_to"] = dates
    return offers


def ocr_leaflet(client: httpx.Client, leaflet: Leaflet, pages: Iterable[Tuple[int, str]]) -> List[ProductDeal]:
    raw: List[Dict] = []
    numbers = []
    for page_number, url in pages:
        numbers.append(page_number)
        try:
            raw.extend(ocr_page_offers(client, leaflet, page_number, url))
        except (ScraperError, httpx.HTTPError) as e:
            log.warning("Pomijam stronę %s gazetki %s: %s", page_number, leaflet.id, e)
    prune_pages(leaflet, numbers)
    return to_deals(raw, leaflet)


def to_deals(raw: List[Dict], leaflet: Leaflet) -> List[ProductDeal]:
    for r in raw:
        reg, promo = r.get("regular_price"), r.get("promo_price")
        # Cena "przed obniżką" ponad 3,5 raza wyższa to prawie zawsze źle odczytana cena za kg/l;
        # różnica poniżej 1% to nie promocja, tylko szum
        if reg and promo and (reg > promo * 3.5 or reg <= promo * 1.01):
            r["regular_price"] = None
        _apply_one_day_prefix(r, leaflet)
    for i, r in enumerate(raw):
        # Stabilne ID: ten sam produkt z tej samej strony ma to samo ID przy kolejnym syncu
        key = f"{r.get('name')}|{r.get('promo_price')}|{r.get('conditions')}|{r.get('page_number')}"
        r.setdefault("id", f"{leaflet.id}_{hashlib.sha1(key.encode()).hexdigest()[:10]}")
    deals = DealParser.parse_deal_list(
        raw, leaflet_id=leaflet.id, store=leaflet.store,
        default_valid_from=leaflet.valid_from, default_valid_to=leaflet.valid_to,
    )
    # Strony z już minionym zakresem dat (np. "PONIEDZIAŁEK - WTOREK") pomijamy
    return dedupe([d for d in deals if is_current(d.valid_to)])


ONE_DAY_RE = re.compile(r"^\s*TYLKO\s+(?:W\s+\w+\s+)?(\d{1,2})\.(\d{2})\.?\s*", re.IGNORECASE)


def _apply_one_day_prefix(r: Dict, leaflet: Leaflet) -> None:
    """"TYLKO 14.12 Masło..." — oferta jednodniowa: data trafia do ważności, nie do nazwy."""
    m = ONE_DAY_RE.match(r.get("name") or "")
    if not m:
        return
    ref = leaflet.valid_from or date.today()
    try:
        day = date(ref.year + (1 if int(m.group(2)) < ref.month - 6 else 0), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return
    r["name"] = r["name"][m.end():]
    r["valid_from"] = r["valid_to"] = day


def dedupe(deals: List[ProductDeal]) -> List[ProductDeal]:
    """Ta sama oferta bywa na okładce i na stronie działu albo w dwóch gazetkach — zostawiamy jedną.

    Spośród duplikatów wygrywa ta z najdłużej ważną datą i najpełniejszym opisem warunków.
    """
    best: Dict[tuple, ProductDeal] = {}
    for d in deals:
        key = (re.sub(r"[^a-z0-9]+", "", strip_accents(d.name)), d.promo_price)
        cur = best.get(key)
        rank = (d.valid_to or date.max, len(d.conditions or ""))
        if cur is None or rank > (cur.valid_to or date.max, len(cur.conditions or "")):
            best[key] = d
    return list(best.values())


def is_current(valid_to: Optional[date], today: Optional[date] = None) -> bool:
    return valid_to is None or valid_to >= (today or date.today())


def group_offers_for_leaflets(leaflets: Iterable[Leaflet]) -> List[GroupOffer]:
    """Promocje "wszystkie X: 2+1 gratis" ze stron gazetek, które już przeszły OCR (z cache na dysku)."""
    best: Dict[tuple, GroupOffer] = {}
    for leaflet in leaflets:
        folder = leaflet_dir(leaflet)
        if not folder.is_dir():
            continue
        for cache in sorted(folder.glob("page-*.ocr.json")):
            image = cache.with_name(cache.name[:-len(".ocr.json")])
            m = re.match(r"page-(\d+)", image.name)
            if not image.exists() or not m:
                continue
            page = ocr_image(image)
            dates = page_date_range(page, ref=leaflet.valid_from or date.today())
            valid_from, valid_to = dates if dates else (leaflet.valid_from, leaflet.valid_to)
            if not is_current(valid_to):
                continue
            for o in extract_group_offers(page, page_number=int(m.group(1))):
                key = (strip_accents(o["title"]), o["mechanic"])
                offer = GroupOffer(
                    id=f"{leaflet.id}_g_{hashlib.sha1('|'.join(key).encode()).hexdigest()[:10]}",
                    leaflet_id=leaflet.id, store=leaflet.store, title=o["title"], mechanic=o["mechanic"],
                    conditions=o["conditions"], valid_from=valid_from, valid_to=valid_to,
                    page_number=o["page_number"])
                cur = best.get(key)
                if cur is None or (offer.valid_to or date.max) > (cur.valid_to or date.max):
                    best[key] = offer
    return list(best.values())
