"""Wspólne narzędzia scraperów: HTTP, pobieranie stron gazetek i OCR → oferty."""
import hashlib
import logging
import re
import socket
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple, TypeVar
from urllib.parse import urlsplit

import httpx

from db.problems import is_disk_full
from extractor.group_offers import extract_group_offers
from extractor.leaflet_parser import extract_offers
from extractor.normalizer import strip_accents
from extractor.ocr import OcrUnavailable, ocr_image
from extractor.parser import DealParser
from models import GroupOffer, Leaflet, ProductDeal
from .printed_dates import GUESSED_VALIDITY, complete, dates_on, page_dates, typical_dates

log = logging.getLogger(__name__)
T = TypeVar("T")

LEAFLETS_DIR = Path(__file__).resolve().parent.parent / "data" / "leaflets"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "pl-PL,pl;q=0.9",
}


# Ponawiamy tylko błędy przejściowe: przerwane połączenie, przekroczony czas, 5xx i 429.
# 403 i 404 to odpowiedź serwera — ponawianie nic nie da, a 403 trzeba uszanować.
RETRIES = 2
BACKOFF = 2.0          # sekundy: 2, potem 4
MAX_RETRY_AFTER = 60   # dłużej nie czekamy, choćby serwer prosił — spróbujemy jutro
PAGE_PAUSE = 0.15      # przerwa między stronami, żeby nie obciążać serwera sklepu
# Tyle stron z rzędu nieudanych = serwer albo internet nie działa; reszty nie próbujemy
MAX_FAILED_IN_ROW = 4


class ScraperError(RuntimeError):
    """Źródło gazetek zmieniło format lub jest niedostępne."""


class LeafletGone(ScraperError):
    """Sklep zdjął gazetkę ze strony (404/410 albo przekierowanie na listę gazetek)."""


class NoOffers(ScraperError):
    """Sklep odpowiedział, ale nie ma z czego zrobić ofert."""


class ServerBusy(ScraperError):
    """Błąd przejściowy serwera (5xx, 429) — warto spróbować jeszcze raz."""

    def __init__(self, message: str, retry_after: int = 0):
        super().__init__(message)
        self.retry_after = retry_after


OFFLINE = "brak połączenia z internetem"
# Wystarczy, że odpowie jeden z nich
ONLINE_HOSTS = ("www.lidl.pl", "www.biedronka.pl", "www.zabka.pl")
WAKE_TIME = 180   # po wybudzeniu laptopa Wi-Fi wraca po kilku–kilkunastu sekundach, czasem dłużej


def online() -> bool:
    for host in ONLINE_HOSTS:
        try:
            socket.create_connection((host, 443), timeout=5).close()
            return True
        except OSError:
            continue
    return False


def wait_online(patient: bool = False) -> bool:
    """Czy jest internet; patient: czeka na niego do WAKE_TIME sekund."""
    waited = 0
    while not online():
        if not patient or waited >= WAKE_TIME:
            return False
        time.sleep(10)
        waited += 10
    return True


def explain(e: BaseException) -> str:
    """Krótki powód dla klienta, bez adresów i nazw błędów (te zostają w logu)."""
    text = str(e)
    m = re.search(r"→ (?:HTTP (\d+))?", text)
    if m and isinstance(e, ScraperError):
        code = int(m.group(1) or 0)
        if code in (401, 403, 429):
            return "sklep odmówił pobrania gazetek"
        if code in (404, 410):
            return "strona sklepu z gazetkami zniknęła albo zmieniła adres"
        return "strona sklepu nie działa" if code else "brak połączenia ze stroną sklepu"
    if isinstance(e, (RuntimeError, OcrUnavailable)) and text:   # nasze własne komunikaty
        return text
    if isinstance(e, (httpx.HTTPError, OSError)):
        return "brak połączenia ze stroną sklepu"
    return "strona sklepu wygląda inaczej niż dotąd i nie umiemy jej odczytać"


def date_in_slug(slug: str, today: date) -> Optional[date]:
    """Data z adresu gazetki: "oferta-od-28-12", "gazetka-04-01", "od-28-12-2026", "kazdego-dnia-25122026".

    Rok bez podania zgadujemy z kontekstu: "od-4-01" oglądane w grudniu to styczeń. Z dwóch dat liczy się pierwsza.
    """
    m = re.search(r"(?<!\d)(\d{2})(\d{2})(20\d{2})(?!\d)", slug)
    # Najpierw data po "od"; "tydzien-52-53-od-28-12" nie może dać 52 ani 53
    for m in [m] if m else [*re.finditer(r"\bod-(?:[a-z]+-)?(\d{1,2})-(\d{1,2})(?:-(20\d{2}))?(?!\d)", slug),
                            *re.finditer(r"(?<!\d)(\d{1,2})-(\d{1,2})(?:-(20\d{2}))?(?!\d)", slug)]:
        day, month = int(m.group(1)), int(m.group(2))
        ahead = month - today.month
        year = int(m.group(3)) if m.group(3) else today.year + (1 if ahead < -6 else -1 if ahead > 6 else 0)
        try:
            return date(year, month, day)
        except ValueError:
            continue
    return None


def http_client() -> httpx.Client:
    return httpx.Client(headers=HEADERS, timeout=30.0, follow_redirects=True)


def check_status(r: httpx.Response, url: str) -> httpx.Response:
    if r.status_code == 200:
        return r
    error = f"{url} → HTTP {r.status_code}"
    if r.status_code in (404, 410):
        raise LeafletGone(error)
    if r.status_code >= 500 or r.status_code == 429:
        retry_after = r.headers.get("retry-after", "")
        raise ServerBusy(error, int(retry_after) if retry_after.isdigit() else 0)
    raise ScraperError(error)


def with_retry(action: Callable[[], T], url: str) -> T:
    """Wykonuje żądanie, ponawiając błędy przejściowe z rosnącą przerwą."""
    for attempt in range(RETRIES + 1):
        wait = BACKOFF * 2 ** attempt
        try:
            return action()
        except httpx.TransportError as e:
            error = ScraperError(f"{url} → {str(e) or type(e).__name__}")
        except ServerBusy as e:
            error, wait = e, max(wait, e.retry_after)
        if attempt == RETRIES or wait > MAX_RETRY_AFTER:
            raise error
        time.sleep(wait)


def fetch(client: httpx.Client, url: str) -> httpx.Response:
    return with_retry(lambda: check_status(client.get(url), url), url)


def get_text(client: httpx.Client, url: str) -> str:
    return fetch(client, url).text


def get_json(client: httpx.Client, url: str):
    return fetch(client, url).json()


SLUG_MAX = 60


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", strip_accents(text)).strip("-")[:SLUG_MAX]


def folder_name(leaflet_id: str) -> str:
    name = slugify(leaflet_id)
    if len(name) == SLUG_MAX:   # ucięta końcówka to często data: dwie gazetki trafiłyby do jednego katalogu
        name += "-" + hashlib.sha1(leaflet_id.encode()).hexdigest()[:8]
    return name


def leaflet_dir(leaflet: Leaflet) -> Path:
    return LEAFLETS_DIR / slugify(leaflet.store.value) / folder_name(leaflet.id)


def download(client: httpx.Client, url: str, dest: Path) -> Path:
    """Pobiera plik, chyba że już jest na dysku (ponowny sync nie ściąga tego samego)."""
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    r = fetch(client, url)
    time.sleep(PAGE_PAUSE)
    # Strona błędu z kodem 200 zapisana jako obrazek zostałaby w cache na zawsze
    if not r.content or r.content[:200].lstrip().startswith((b"<!", b"<html", b"{")):
        raise ScraperError(f"{url}: zamiast obrazu przyszło coś innego")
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


def prune_pages(leaflet: Leaflet, page_numbers: Iterable[int], files: Iterable[Path] = ()) -> None:
    """Usuwa z cache strony, których w gazetce już nie ma (inaczej dawałyby stare promocje na grupy).

    files: aktualne pliki stron, gdy nie zapisał ich download_page (PDF) — inne wersje tych stron też znikają.
    """
    keep = set(page_numbers)
    names = {f.name for f in files}
    folder = leaflet_dir(leaflet)
    if not keep or not folder.is_dir():
        return
    for f in folder.glob("page-*"):
        m = re.match(r"page-(\d+)", f.name)
        if m and (int(m.group(1)) not in keep or (names and f.name.removesuffix(".ocr.json") not in names)):
            f.unlink()


def page_offers(path: Path, leaflet: Leaflet, page_number: int) -> List[Dict]:
    """OCR obrazu strony → surowe oferty (format DealParser) z datami naklejki, działu albo strony."""
    offers = extract_offers(ocr_image(path), leaflet.store.value, page_number=page_number,
                            ref=leaflet.valid_from or date.today(), not_before=leaflet.valid_from)
    for o in offers:
        dates = complete((o.pop("valid_from", None), o.pop("valid_to", None)), leaflet)
        if dates:
            o["valid_from"], o["valid_to"] = dates
    return offers


def ocr_leaflet(client: httpx.Client, leaflet: Leaflet, pages: Iterable[Tuple[int, str]]) -> List[ProductDeal]:
    """Pobiera strony i czyta z nich oferty. Strony, których mimo ponowień nie udało się pobrać,
    trafiają do leaflet.missing_pages — manager zachowa dla nich poprzednie oferty i powie o tym."""
    pages = list(pages)
    raw: Dict[int, List[Dict]] = {}

    def read(todo: List[Tuple[int, str]]) -> List[Tuple[int, str]]:
        failed, in_row = [], 0
        for i, (page_number, url) in enumerate(todo):
            try:
                path = download_page(client, leaflet, page_number, url)
            except (ScraperError, httpx.HTTPError) as e:
                log.warning("Strona %s gazetki %s: %s", page_number, leaflet.id, e)
                failed.append((page_number, url))
                in_row += 1
                if in_row >= MAX_FAILED_IN_ROW:
                    return failed + todo[i + 1:]
                continue
            in_row = 0
            try:
                raw[page_number] = page_offers(path, leaflet, page_number)
            except OcrUnavailable:
                raise
            except Exception as e:   # uszkodzony obraz albo ucięty wynik OCR (np. po wyłączeniu komputera): od nowa
                if is_disk_full(e):
                    raise
                log.warning("Strona %s gazetki %s nieczytelna: %s", page_number, leaflet.id, e)
                for f in (path, path.with_name(path.name + ".ocr.json")):
                    f.unlink(missing_ok=True)
                failed.append((page_number, url))
        return failed

    failed = read(pages)
    if failed and raw:   # chwilowy problem z siecią — na koniec jeszcze raz brakujące strony
        failed = read(failed)
    leaflet.missing_pages = sorted(n for n, _ in failed)
    prune_pages(leaflet, [n for n, _ in pages])
    offers = [o for n, _ in pages for o in raw.get(n, [])]
    if leaflet.store in GUESSED_VALIDITY:
        # Okładka bez daty: jej oferty obowiązują tak, jak reszta gazetki, a nie przez założony tydzień
        dates = typical_dates((o["valid_from"], o["valid_to"]) for o in offers if o.get("valid_to"))
        for o in offers:
            if dates and not o.get("valid_to"):
                o["valid_from"], o["valid_to"] = dates
    return to_deals(offers, leaflet)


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

    Spośród duplikatów wygrywa ta z najdłużej ważną datą i najpełniejszym opisem warunków. Gdy ta sama cena jest
    w gazetce na ten i na następny tydzień, oferta obowiązuje od pierwszego dnia pierwszej z nich.
    """
    best: Dict[tuple, List[ProductDeal]] = {}
    for d in deals:
        same = best.setdefault((re.sub(r"[^a-z0-9]+", "", strip_accents(d.name)), d.promo_price), [])
        for i, cur in enumerate(same):
            merged = merge_offers(cur, d)
            if merged:
                same[i] = merged
                break
        else:
            same.append(d)
    return [d for same in best.values() for d in same]


def merge_offers(a: ProductDeal, b: ProductDeal) -> Optional[ProductDeal]:
    """Jedna oferta z dwóch takich samych; None, gdy to osobne promocje (przerwa między nimi albo inny warunek)."""
    def rank(d: ProductDeal):
        return d.valid_to or date.max, len(d.conditions or "")
    winner, other = (b, a) if rank(b) > rank(a) else (a, b)
    if winner.valid_from and other.valid_to and other.valid_to < winner.valid_from:
        if other.valid_to + timedelta(days=1) < winner.valid_from or winner.conditions != other.conditions:
            return None
    elif a.leaflet_id == b.leaflet_id:
        return winner
    earlier = winner.valid_from and (other.valid_from is None or other.valid_from < winner.valid_from)
    if not earlier:
        return winner
    if winner.conditions != other.conditions:
        return None   # w tym tygodniu bez karty, w następnym z kartą
    return winner.model_copy(update={"valid_from": other.valid_from})


def is_current(valid_to: Optional[date], today: Optional[date] = None) -> bool:
    return valid_to is None or valid_to >= (today or date.today())


def group_offers_for_leaflets(leaflets: Iterable[Leaflet]) -> List[GroupOffer]:
    """Promocje "wszystkie X: 2+1 gratis" ze stron gazetek, które już przeszły OCR (z cache na dysku)."""
    best: Dict[tuple, GroupOffer] = {}
    for leaflet in leaflets:
        folder = leaflet_dir(leaflet)
        if not folder.is_dir():
            continue
        pages = []
        for cache in sorted(folder.glob("page-*.ocr.json")):
            image = cache.with_name(cache.name[:-len(".ocr.json")])
            m = re.match(r"page-(\d+)", image.name)
            if image.exists() and m:
                page = ocr_image(image)
                pages.append((int(m.group(1)), page))
        default = (leaflet.valid_from, leaflet.valid_to)
        if leaflet.store in GUESSED_VALIDITY:
            default = typical_dates(page_dates(page, leaflet) for _, page in pages) or default
        for page_number, page in pages:
            dates = dates_on(page, leaflet)
            for o in extract_group_offers(page, page_number=page_number):
                valid_from, valid_to = complete(dates.at(o["line_box"]), leaflet) or default
                if not is_current(valid_to):
                    continue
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
