"""Lidl: lista gazetek z lidl.pl, strony z API leaflets.schwarz, oferty z OCR stron."""
import re
from datetime import date
from typing import List, Optional

from extractor.taxonomy import NON_FOOD, classify
from models import Leaflet, ProductDeal, StoreName
from .base import BaseScraper
from .common import ScraperError, get_json, get_text, http_client, is_current, ocr_leaflet

LIST_URL = "https://www.lidl.pl/c/nasze-gazetki/s10008614"
FLYER_API = "https://endpoints.leaflets.schwarz/v4/flyer?flyer_identifier={slug}&region_id=0&region_code=0"


SKIP_RES = [(re.compile(p), why) for p, why in (
    (r"alkohol", "katalog alkoholi"),
    (r"zabaw", "zabawki"),
)]
# Nazwa gazetki nic nie mówi: "gazetka-28-12-katalog-kw53" to same fajerwerki i narzędzia, a "Rewolucja
# cenowa" to jedzenie. Lidl opisuje każdą stronę zdaniem (altText) — po nim poznajemy strony z jedzeniem.
MIN_FOOD_PAGES = 0.3
MANY_FOOD_PAGES = 10   # tyle stron z jedzeniem warto przeczytać nawet w grubym katalogu
# Zwykła gazetka tygodniowa: "Gazetka", "Gazetka od poniedziałku", "Lidl gazetka 04-01" (ale nie "Katalog…")
WEEKLY_RE = re.compile(r"^(?:lidl\s+)?gazetka\b(?!.*katalog)", re.I)


class LidlScraper(BaseScraper):
    def __init__(self):
        super().__init__(store=StoreName.LIDL)
        self._regular_price_ids = set()

    def fetch_leaflets(self) -> List[Leaflet]:
        leaflets = []
        with http_client() as client:
            slugs = sorted(set(re.findall(r"/gazetki/([a-z0-9-]+)(?=[/\"'?#])", get_text(client, LIST_URL))))
            if not slugs:
                raise ScraperError("Lidl zmienił stronę z gazetkami — nie widać żadnej")
            for slug in slugs:
                why = next((why for rx, why in SKIP_RES if rx.search(slug)), None)
                if why:
                    self.skip(slug, why)
                    continue
                with self.guard(f"lidl_{slug}", slug):
                    flyer = get_json(client, FLYER_API.format(slug=slug)).get("flyer") or {}
                    valid_from = _date(flyer.get("offerStartDate") or flyer.get("startDate"))
                    valid_to = _date(flyer.get("offerEndDate") or flyer.get("endDate"))
                    pages = flyer.get("pages") or []
                    if not pages:
                        raise ScraperError("gazetka bez stron")
                    if not is_current(valid_to):
                        self.skip(slug, f"skończyła się {valid_to:%d.%m}")
                        continue
                    why = not_food_reason(flyer)
                    if why:
                        self.skip(slug, why)
                        continue
                    if not any(p.get("altText") for p in pages):
                        self.unsure_ids.add(f"lidl_{slug}")
                    if not is_weekly(flyer) and has_regular_prices(pages):
                        self._regular_price_ids.add(f"lidl_{slug}")
                    name = (flyer.get("name") or "gazetka").strip(" !")
                    leaflets.append(Leaflet(
                        id=f"lidl_{slug}",
                        store=self.store,
                        title=f"Lidl {name.lower()}" + (f" od {valid_from:%d.%m}" if valid_from else ""),
                        valid_from=valid_from,
                        valid_to=valid_to,
                        cover_image_url=flyer.get("thumbnailUrl"),
                        source_url=flyer.get("flyerUrlAbsolute") or LIST_URL,
                        pdf_url=flyer.get("pdfUrl"),
                        page_urls=[p.get("zoom") or p.get("image") or "" for p in pages],
                        pages_count=len(pages),
                    ))
        return leaflets

    def fetch_deals_for_leaflet(self, leaflet: Leaflet) -> List[ProductDeal]:
        with http_client() as client:
            deals = ocr_leaflet(client, leaflet, [(i, u) for i, u in enumerate(leaflet.page_urls, 1) if u])
        if leaflet.id in self._regular_price_ids:
            # "Rewolucja cenowa — także bez promocji": to obniżone ceny regularne, nie promocje
            deals = [d.model_copy(update={"is_promo": False, "conditions": ", ".join(
                c for c in (d.conditions, "cena regularna") if c)}) for d in deals]
        return deals


def is_food_page(alt_text: str) -> bool:
    """Czy opis strony mówi o jedzeniu: "Promocja na ser Gouda…" tak, "Oferta na wiertarkę…" nie."""
    if re.search(r"por[oó]wnani[ea] cen", alt_text, re.I):
        return False   # tabele "Lidl kontra Biedronka" — ceny drugiego sklepu, nie oferty
    if classify(alt_text) in NON_FOOD:
        return False
    kinds = {classify(w) for w in re.findall(r"\w{3,}", alt_text)}
    return bool(kinds - NON_FOOD - {None, "alkohol"})


def not_food_reason(flyer: dict) -> Optional[str]:
    """Dlaczego pomijamy gazetkę (None = gazetka z jedzeniem)."""
    texts = [p.get("altText") or "" for p in flyer.get("pages") or []]
    if not any(texts):   # Lidl przestał opisywać strony: rozstrzygną odczytane oferty (unsure_ids)
        return None
    food = sum(map(is_food_page, texts))
    enough = 1 if is_weekly(flyer) else min(MIN_FOOD_PAGES * len(texts), MANY_FOOD_PAGES)
    return None if food >= enough else f"nie spożywcza (stron z jedzeniem: {food} z {len(texts)})"


def is_weekly(flyer: dict) -> bool:
    return bool(WEEKLY_RE.search((flyer.get("name") or "").strip()))


def has_regular_prices(pages: List[dict]) -> bool:
    """Czy to gazetka z cenami regularnymi (słowo "regularna" na większości stron), a nie z promocjami."""
    hits = sum("regularna" in (p.get("keyWords") or "").lower() for p in pages)
    return hits > len(pages) / 2


def _date(s):
    return date.fromisoformat(s[:10]) if s else None
