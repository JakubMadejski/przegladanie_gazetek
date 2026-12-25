"""Stokrotka: gazetki ze stokrotka.pl jako PDF (przycisk "pobierz"), strony renderowane lokalnie, oferty z OCR.

Strona gazetki pokazuje od razu tylko kilka pierwszych obrazów, a reszty nie da się pewnie odgadnąć z nazw plików
(okładkowe "hity cenowe" nazywają się inaczej niż reszta). PDF ma wszystkie strony i to jedno żądanie.
"""
import re
import tempfile
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import httpx

from models import Leaflet, ProductDeal, StoreName
from .base import BaseScraper
from .common import (ScraperError, check_status, get_text, http_client, is_current, leaflet_dir, page_offers,
                     prune_pages, slugify, to_deals, with_retry)
from .pdf_pages import pdf_page_count, render_pdf

BASE = "https://stokrotka.pl"
LIST_URL = f"{BASE}/oferta/gazetki-promocyjne/"
PDF_URL = LIST_URL + "download-file,{slug}.html"
LEAFLET_RE = re.compile(r"/oferta/gazetki-promocyjne/([a-z0-9-]+-\d+)\.html")
SKIP_RES = [(re.compile(p), why) for p, why in (
    (r"^express", "małe sklepy Express mają inne ceny"),
    (r"kalendarz|kaucj|w-dobrym-smaku", "nie oferta spożywcza"),
)]
VALIDITY_RE = re.compile(r"od\s+(\d{1,2})\.(\d{2})\.(\d{4})\s+do\s+(\d{1,2})\.(\d{2})\.(\d{4})")


class StokrotkaScraper(BaseScraper):
    def __init__(self):
        super().__init__(store=StoreName.STOKROTKA)

    def fetch_leaflets(self) -> List[Leaflet]:
        leaflets = []
        with http_client() as client:
            slugs = list(dict.fromkeys(LEAFLET_RE.findall(get_text(client, LIST_URL))))
            if not slugs:
                raise ScraperError("Stokrotka zmieniła stronę z gazetkami — nie widać żadnej")
            has_supermarket = any(s.startswith("supermarket-") for s in slugs)
            for slug in slugs:
                if slug.startswith("market-") and has_supermarket:
                    self.skip(slug, "mniejsze sklepy Market, te same promocje co w Supermarket")
                    continue
                why = next((why for rx, why in SKIP_RES if rx.search(slug)), None)
                if why:
                    self.skip(slug, why)
                    continue
                with self.guard(f"stokrotka_{slug}", slug):
                    url = f"{LIST_URL}{slug}.html"
                    validity = parse_validity(get_text(client, url))
                    if not validity:
                        raise ScraperError("nie widać dat ważności")
                    if not is_current(validity[1]):
                        self.skip(slug, f"skończyła się {validity[1]:%d.%m}")
                        continue
                    leaflets.append(Leaflet(
                        id=f"stokrotka_{slug}",
                        store=self.store,
                        title=f"Stokrotka {kind_name(slug)} od {validity[0]:%d.%m}",
                        valid_from=validity[0],
                        valid_to=validity[1],
                        source_url=url,
                        pdf_url=PDF_URL.format(slug=slug),
                    ))
        return leaflets

    def fetch_deals_for_leaflet(self, leaflet: Leaflet) -> List[ProductDeal]:
        with http_client() as client:
            pages = with_retry(lambda: pdf_pages(client, leaflet), leaflet.pdf_url)
        leaflet.pages_count = len(pages)
        raw = []
        for number, path in pages.items():
            raw += page_offers(path, leaflet, number)
        prune_pages(leaflet, pages, pages.values())
        return to_deals(raw, leaflet)


def kind_name(slug: str) -> str:
    """"karnawalowe-okazje-1513" → "Karnawalowe okazje"."""
    return slug.rsplit("-", 1)[0].replace("-", " ").capitalize()


def parse_validity(html: str) -> Optional[Tuple[date, date]]:
    """"Obowiązuje od 21.12.2026 do 28.12.2026." z nagłówka gazetki."""
    m = VALIDITY_RE.search(html)
    if not m:
        return None
    d1, m1, y1, d2, m2, y2 = map(int, m.groups())
    try:
        return date(y1, m1, d1), date(y2, m2, d2)
    except ValueError:
        return None


def pdf_pages(client: httpx.Client, leaflet: Leaflet) -> Dict[int, Path]:
    """{numer strony: obraz}. PDF pobieramy tylko wtedy, gdy sklep go podmienił albo brakuje stron w cache."""
    folder = leaflet_dir(leaflet)
    with client.stream("GET", leaflet.pdf_url, timeout=120.0) as r:
        check_status(r, leaflet.pdf_url)
        # Nazwa i rozmiar pliku z nagłówków mówią, czy to wciąż ta sama wersja gazetki
        name = re.search(r'filename="([^"]+)"', r.headers.get("content-disposition", ""))
        version = slugify(name.group(1) if name else leaflet.id)[:45] + f"-{r.headers.get('content-length', '')}"
        cached = {int(p.name[5:8]): p for p in folder.glob(f"page-???-{version}.jpg")}
        marker = folder / f"pages-{version}.txt"
        if marker.exists() and len(cached) == int(marker.read_text() or 0) > 0:
            return dict(sorted(cached.items()))   # bez czytania treści — połączenie zamykamy od razu
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "gazetka.pdf"
            with open(pdf, "wb") as f:
                for chunk in r.iter_bytes():
                    f.write(chunk)
            count = pdf_page_count(pdf)
            if not count:
                raise ScraperError("PDF bez stron")
            pages = {n: folder / f"page-{n:03d}-{version}.jpg" for n in range(1, count + 1)}
            render_pdf(pdf, pages)
    keep = {p.name for p in pages.values()}
    for old in [*folder.glob("page-*"), *folder.glob("pages-*.txt")]:   # poprzednia wersja gazetki
        if old.name.removesuffix(".ocr.json") not in keep:
            old.unlink()
    marker.write_text(str(count))
    return pages
