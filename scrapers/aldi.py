"""Aldi: gazetki z aldi.pl (przeglądarka iPaper), strony jako obrazy, oferty z OCR stron."""
import json
import re
from datetime import date, timedelta
from typing import List, Optional, Tuple
from urllib.parse import urljoin

from extractor.ocr_fix import fix_with_reference, reference_vocab
from models import Leaflet, ProductDeal, StoreName
from .base import BaseScraper
from .common import ScraperError, get_text, http_client, is_current, ocr_leaflet

LIST_URL = "https://www.aldi.pl/gazetki.html"
# "2026_cw52_mo_promotion_26k52g01" — rok, tydzień, dzień startu, rodzaj. "promotion" to gazetka spożywcza,
# "special" i "promotion_non-food" to przemysłówka (zabawki, tekstylia, fajerwerki) — pomijamy
LEAFLET_RE = re.compile(r'href="((?:https://www\.aldi\.pl)?/gazetki/((\d{4})_cw(\d{1,2})_([a-z]{2})_([a-z0-9_-]+))\.html)["?#]')
FOOD_RE = re.compile(r"^promotion(?!.*non[-_]?food)")
NON_FOOD_RE = re.compile(r"^special|non[-_]?food")   # inny, nieznany rodzaj czytamy i sprawdzamy, czy to jedzenie
VIEWER_RE = re.compile(r"https://gazetki\.aldi\.pl/\d{4}/kw\d+/[a-z0-9_-]+/")
DAYS = {"mo": 1, "tu": 2, "we": 3, "th": 4, "fr": 5, "sa": 6, "su": 7}


class AldiScraper(BaseScraper):
    def __init__(self):
        super().__init__(store=StoreName.ALDI)
        self._texts = {}

    def fetch_leaflets(self) -> List[Leaflet]:
        today = date.today()
        leaflets, used = [], set()
        with http_client() as client:
            html = get_text(client, LIST_URL)
            found = list(dict.fromkeys(LEAFLET_RE.findall(html)))
            if not found:
                raise ScraperError("Aldi zmieniło stronę z gazetkami — nie widać żadnej")
            for url, name, year, week, day, kind in found:
                valid_from, valid_to = week_range(int(year), int(week), day)
                if NON_FOOD_RE.search(kind):
                    self.skip(name, "przemysłówka albo stałe ceny bez dat")
                    continue
                # Gazetki na przyszły tydzień też bierzemy (Aldi publikuje je z wyprzedzeniem), stare pomijamy
                if not valid_from:
                    self.problems.append(f"gazetka {name}: nie rozumiem numeru tygodnia")
                    continue
                if not is_current(valid_to):
                    self.skip(name, "stara")
                    continue
                if valid_from > today + timedelta(days=14):
                    self.skip(name, f"dopiero od {valid_from:%d.%m}")
                    continue
                leaflet_id = f"aldi_{year}_cw{int(week):02d}_{day}"
                if leaflet_id in used:   # druga gazetka od tego samego dnia
                    leaflet_id += f"_{kind[:40]}"
                used.add(leaflet_id)
                if not FOOD_RE.search(kind):
                    self.unsure_ids.add(leaflet_id)
                with self.guard(leaflet_id, name):
                    viewer = VIEWER_RE.search(get_text(client, urljoin(LIST_URL, url)))
                    if not viewer:
                        raise ScraperError("na stronie nie ma przeglądarki gazetki")
                    viewer_html = get_text(client, viewer.group(0))
                    pages = viewer_pages(viewer_html)
                    if not pages:
                        raise ScraperError("gazetka bez stron")
                    self._texts[leaflet_id] = page_texts(viewer_html)
                    leaflets.append(Leaflet(
                        id=leaflet_id,
                        store=self.store,
                        title=f"Aldi gazetka od {valid_from:%d.%m}",
                        valid_from=valid_from,
                        valid_to=valid_to,
                        source_url=viewer.group(0),
                        page_urls=pages,
                        pages_count=len(pages),
                    ))
        return leaflets

    def fetch_deals_for_leaflet(self, leaflet: Leaflet) -> List[ProductDeal]:
        with http_client() as client:
            deals = ocr_leaflet(client, leaflet, list(enumerate(leaflet.page_urls, 1)))
        # Obrazki stron są małe i OCR myli "ł" z "t" — poprawiamy słowami z warstwy tekstowej gazetki
        return fix_with_reference(deals, reference_vocab(self._texts.get(leaflet.id, [])))


def week_range(year: int, week: int, day: str) -> Tuple[Optional[date], Optional[date]]:
    """Tydzień ISO i dzień startu → ważność gazetki (do niedzieli tego tygodnia; dokładne daty stron z OCR)."""
    for y in (year, year - 1):   # "2027_cw53": przełom roku — tydzień 53 należy jeszcze do 2026
        try:
            return date.fromisocalendar(y, week, DAYS.get(day, 1)), date.fromisocalendar(y, week, 7)
        except ValueError:
            if week < 52:
                break
    return None, None


def page_texts(html: str) -> List[str]:
    """Tekst stron z konfiguracji przeglądarki (warstwa tekstowa PDF; kolejność słów bywa pomieszana)."""
    m = re.search(r'"pageTexts":(\[.*?\])\s*,\s*"', html, re.S)
    if not m:
        return []
    try:
        texts = json.loads(m.group(1))
    except json.JSONDecodeError:
        return []
    return [t for t in texts if isinstance(t, str)]


def viewer_pages(html: str) -> List[str]:
    """Adresy obrazów stron z konfiguracji przeglądarki iPaper (podpisany adres CDN + numery stron)."""
    aws = re.search(r'"aws":(\{[^{}]*\})', html)
    pages = re.search(r'"pages":\[([\d,]+)\]', html)
    if not aws or not pages:
        return []
    try:
        cfg = json.loads(aws.group(1))
    except json.JSONDecodeError:
        return []
    base, policy = cfg.get("url"), cfg.get("policy")
    if not base or not policy:
        return []
    return [f"{base}Pages/{n}/Zoom.jpg?{policy}" for n in pages.group(1).split(",") if n]
