import re
import uuid
from datetime import date
from typing import Dict, List, Optional
from models import ProductDeal, StoreName
from .normalizer import (
    UNIT_PRICE_FRAGMENT_RE,
    strip_accents,
    parse_price,
    extract_unit_and_quantity,
    detect_category,
    detect_conditions
)


PER_100G_RE = re.compile(r"(\d+[,.]\d{2})\s*(?:z[łl1])?\s*/\s*100\s*g", re.I)
BARE_KG_RE = re.compile(r"(?<![\w/])(?<!\d )(?<!\d)kg\.?\s*$")   # Dino: "Pomidor malinowy kg"
PER_100G_IN_NAME_RE = re.compile(r"\s*\)?\d*[,.]?\d+\s*z[łl1]\s*/\s*100\s*g.*$", re.I)


def _close(a: float, b: float, tol: float) -> bool:
    return abs(a - b) <= tol * max(a, b)


def _pack_size_kg(norm_name: str) -> Optional[float]:
    """Gramatura opakowania z nazwy (bez cen jednostkowych), w kg; None gdy nie podano."""
    cleaned = UNIT_PRICE_FRAGMENT_RE.sub(" ", norm_name)
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(kg|g)\b", cleaned)
    if not m:
        return None
    qty = float(m.group(1).replace(",", "."))
    return qty if m.group(2) == "kg" else qty / 1000


NAME_NOISE_RE = re.compile(
    r"^(?:(?:szukaj\s+(?:na\s+standzie|przy\s+kasie|w\s+lod[óo]wce|w\s+zamra[żz]arce)|tak[żzźž]e\s+na\s+lidl\.pl"
    r"|tylko\s+na\s+lidl\.pl|produkt\s+polski)[\s:,.\-]*)+", re.I)


def trim_after_size(name: str) -> str:
    """"SER CAMEMBERT 120 g; Lactalis; różne rodzaje" → "SER CAMEMBERT 120 g".

    Opis po średnikach (producent, opakowanie, warianty) kończy się na fragmencie z gramaturą.
    """
    parts = [p.strip() for p in name.split(";")]
    if len(parts) < 2:
        return name
    for i, part in enumerate(parts):
        if _SIZE_IN_NAME_RE.search(part):
            return "; ".join(parts[:i + 1]).strip(" ;,")
    return parts[0]


# Nagłówki i strzępki z OCR, które nie są produktami: "WTOREK - CZWARTEK 15.12-17.12", "64% COCOA", "i ZWROCIE 6 szt"
_DAYS_RE = re.compile(r"\b(poniedzia\w*|wtor\w*|środ\w*|sroda|czwart\w*|piąt\w*|piat\w*|sobot\w*|niedziel\w*)\b.*\d{1,2}\.\d{2}", re.I)
_SIZE_IN_NAME_RE = re.compile(r"\d+\s*(g|ml|l|kg|szt)\b", re.I)
# Sprzęt elektryczny za kilka złotych to błąd OCR ceny ("Mop parowy 1500 W" za 1,29 zł)
_APPLIANCE_RE = re.compile(r"\b\d{2,4}\s*W\b|odkurzacz|mop parowy|ekspres do kawy|frytkownic|czajnik elektr|blender|robot kuchen")


# Sam opis opakowania bez nazwy produktu (Aldi: "Piwo Warka" / "puszka 0,5 l" w osobnej linii)
_PACKAGING_ONLY_RE = re.compile(
    r"^(puszka|butelka|opak\.?|opakowanie|siatka|koszyk|tacka|słoik|sloik|karton|worek)\s*[\d,.\s]*(g|kg|ml|l|szt\.?)?\s*$", re.I)


def looks_like_junk(name: str) -> bool:
    from extractor.taxonomy import classify
    n = name.strip()
    if _DAYS_RE.search(n) or re.match(r"^(i|oraz|lub|albo|a|z|w|na|do|po)\s", n):
        return True
    if re.search(r"\d+[,.]\d{2}\s*z[łl]\s*za\b", n):            # "Dwusztuk 2 x 5,99 zł za butelkę"
        return True
    if classify(n) is not None:
        return False
    letters = [c for c in n if c.isalpha()]
    has_size = bool(_SIZE_IN_NAME_RE.search(n))
    if letters and not any(c.islower() for c in letters) and not has_size:
        return True                                                    # "64% COCOA", "DAWTONA"
    if len(n.split()) <= 2 and n == n.lower() and not has_size:
        return True                                                    # "super mocny"
    if _PACKAGING_ONLY_RE.match(n):
        return True                                                    # "puszka 0,5 l", "opak. 500 g"
    return n.lower() in ("gotowe do pieczenia",)


def implausible_price(name: str, price: float) -> bool:
    return price < 15 and bool(_APPLIANCE_RE.search(name))


def sold_by_weight_price(name: str, raw_text: str, promo: float, unit_price: Optional[float]) -> Optional[float]:
    """Cena za kg towaru sprzedawanego na wagę, albo None dla towaru pakowanego.

    Gazetki podają takie ceny na dwa sposoby:
    - cena za kg z dopiskiem "1,70 zł/100 g" / "na wagę" / "luzem" (Biedronka, Lidl) albo samo "kg" (Dino);
    - cena za 100 g: "/100 g Filet z łososia 49,90 zł/kg" (Biedronka), "karp, płat 100 g ... 6,49/100 g",
      "Imbir, luzem 100 g" (Lidl).
    """
    norm = strip_accents(name)
    raw_norm = strip_accents(raw_text or "")
    size = _pack_size_kg(norm)
    loose = "na wag" in norm or "luzem" in norm or bool(BARE_KG_RE.search(norm))

    if size is not None and _close(size, 0.1, 0.01):
        # Świeże mięso i ryby nie bywają w paczkach po 100 g: "Sandacz, filet 100 g 6,49" to cena z lady
        from extractor.taxonomy import classify
        per_100g_offer = (loose or bool(PER_100G_RE.search(raw_text or ""))
                          or bool(re.search(r"cena\s*za\s*100\s*g", norm))
                          or classify(name) in ("mieso", "ryby"))
    else:
        # "/100 g Filet z łososia" (Biedronka), "/ 100 g Karp dzwonko" (POLOmarket)
        per_100g_offer = bool(re.match(r"\s*/\s*100\s*g\b", raw_norm)) or bool(re.search(r"cena\s*za\s*100\s*g", raw_norm))
    if per_100g_offer:
        if unit_price and _close(unit_price, promo * 10, 0.05):
            return round(unit_price, 2)
        return round(promo * 10, 2)

    if size is not None and not (loose and size == 1.0):
        return None                                      # towar pakowany: "Margaryna, 1 kg", "Masło 200 g"
    if loose:
        return round(promo, 2)
    # "Limit dzienny 5 kg na kartę" — limit w kilogramach mają tylko towary na wagę
    if re.search(r"limit\w*\s+(?:dzienny\s+)?\d+(?:[,.]\d+)?\s*kg", raw_norm):
        return round(promo, 2)
    for m in PER_100G_RE.finditer(f"{name} {raw_text}"):
        per100 = float(m.group(1).replace(",", "."))
        if per100 > 0 and _close(per100 * 10, promo, 0.12):
            return round(promo, 2)                       # cena za kg z przeliczeniem "1,50 zł/100 g"
    return None


class DealParser:
    """Parsuje surowe opisy produktów z gazetek do obiektów ProductDeal."""

    @staticmethod
    def parse_raw_deal(
        raw_data: Dict,
        leaflet_id: str,
        store: StoreName,
        default_valid_from: Optional[date] = None,
        default_valid_to: Optional[date] = None
    ) -> Optional[ProductDeal]:
        # "Szukaj na standzie LAVAZZA …", "także na lidl.pl SILVERCREST Mop…" — dopiski z gazetki, nie nazwa
        name = NAME_NOISE_RE.sub("", raw_data.get("name", "").strip()).strip() or raw_data.get("name", "").strip()
        name = trim_after_size(name)
        if not name:
            return None

        promo_price = raw_data.get("promo_price")
        if isinstance(promo_price, str):
            promo_price = parse_price(promo_price)
        if promo_price is None or promo_price <= 0:
            return None
        if looks_like_junk(name) or implausible_price(name, promo_price):
            return None

        regular_price = raw_data.get("regular_price")
        if isinstance(regular_price, str):
            regular_price = parse_price(regular_price)

        discount_percent = raw_data.get("discount_percent")
        if discount_percent is None and regular_price and regular_price > promo_price:
            discount_percent = round(((regular_price - promo_price) / regular_price) * 100, 1)

        raw_text = raw_data.get("raw_text", f"{name} {promo_price} zł {raw_data.get('conditions', '')}")
        conditions = raw_data.get("conditions") or detect_conditions(raw_text)

        unit, qty = extract_unit_and_quantity(name + " " + raw_data.get("unit_info", ""))
        unit_price = raw_data.get("unit_price")
        if unit_price is None and qty > 0 and unit in ["kg", "l"]:
            unit_price = round(promo_price / qty, 2)

        # "Płat z karpia; 19,80 zł/kg" za 1,98 zł — parser gazetki potwierdził cenę za 100 g rachunkiem
        per_kg = (round(unit_price, 2) if raw_data.get("per_100g") and unit_price
                  else sold_by_weight_price(name, raw_text, promo_price, unit_price))
        if per_kg is not None:
            unit, unit_price = "kg", per_kg
        # "Pomidory malinowe na wagę 1,70 zł/100 g" -> cena za 100 g nie jest częścią nazwy
        name = PER_100G_IN_NAME_RE.sub("", name).strip(" ,") or name

        # Jedna spójna taksonomia dla wszystkich sklepów; kategoria ze źródła tylko, gdy nie rozpoznamy rodzaju
        category = detect_category(name)
        if category == "Inne" and raw_data.get("category"):
            category = raw_data["category"]
        # Tylko prawdziwe zdjęcie ze źródła — bez zgadywania URL-i (frontend pokazuje ikonę kategorii)
        image_url = raw_data.get("image_url")

        deal_id = raw_data.get("id") or f"{store.value.lower()}_{uuid.uuid4().hex[:8]}"

        return ProductDeal(
            id=deal_id,
            leaflet_id=leaflet_id,
            store=store,
            name=name,
            normalized_name=strip_accents(name),
            category=category,
            brand=raw_data.get("brand"),
            promo_price=promo_price,
            regular_price=regular_price,
            discount_percent=discount_percent,
            unit=unit,
            unit_price=unit_price,
            conditions=conditions,
            valid_from=raw_data.get("valid_from") or default_valid_from,
            valid_to=raw_data.get("valid_to") or default_valid_to,
            page_number=raw_data.get("page_number", 1),
            image_url=image_url,
            raw_text=raw_text,
            sold_by_weight=per_kg is not None,
            source_box=raw_data.get("box"),
        )

    @classmethod
    def parse_deal_list(
        cls,
        raw_list: List[Dict],
        leaflet_id: str,
        store: StoreName,
        default_valid_from: Optional[date] = None,
        default_valid_to: Optional[date] = None
    ) -> List[ProductDeal]:
        deals = []
        for raw in raw_list:
            deal = cls.parse_raw_deal(
                raw,
                leaflet_id=leaflet_id,
                store=store,
                default_valid_from=default_valid_from,
                default_valid_to=default_valid_to
            )
            if deal:
                deals.append(deal)
        return deals

