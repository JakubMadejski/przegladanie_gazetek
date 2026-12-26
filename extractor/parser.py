import re
import uuid
from datetime import date
from typing import Dict, List, Optional, Tuple
from models import ProductDeal, StoreName
from .normalizer import (
    UNIT_PRICE_FRAGMENT_RE,
    strip_accents,
    parse_price,
    extract_unit_and_quantity,
    detect_category,
    detect_conditions,
    detect_deposit,
    count_in_pack,
    is_set,
    pack_count,
    size_label,
)
from .taxonomy import classify


PER_100G_RE = re.compile(r"(\d+[,.]\d{2})\s*(?:z[łl1])?\s*/\s*100\s*g", re.I)
BARE_KG_RE = re.compile(r"(?<![\w/])(?<!\d )(?<!\d)kg\.?\s*$")   # Dino: "Pomidor malinowy kg"
_PRICE_RANGE_RE = re.compile(r"cena:\s*\d+,\d{2}\s*-\s*\d+,\d{2}")
_UNIT_RANGE_RE = re.compile(r";\s*(\d{1,3},\d{2})\s*-\s*\d{1,3},\d{2}\s*z\S{0,2}\s*/\s*(kg|l)\b")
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
    r"|tylko\s+na\s+lidl\.pl|w\s+lidlu|produkt\s+polski)[\s:,.\-]*)+", re.I)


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


# Rodzaje, które z ceną "za 1 kg" leżą luzem albo na ladzie: "Papryka czerwona 1 kg", "Schab bez kości 1 kg"
_LOOSE_KINDS = {"mieso", "wedliny", "ryby", "ryby_przetw", "owoce_warzywa"}
_LOOSE_NAME_RE = re.compile(r"\b(kokos|flaki krojone)")
# "1 kg; siatka", "9,99/opak." — kilogram w opakowaniu
_PACKED_RE = re.compile(r"/\s*opak|\bopak\b|\bs[il]at(?:ka|ce)\b|\bkoszyk|\btack[ai]\b|\bwor(?:ek|ku|eczek)\b|\bwiader|\bskrzynk|\bkarton"
                        r"|\bsloik|\bpuszk|\bmrozon|\bzl\s*/\s*szt")
_PER_KG_TAG_RE = re.compile(r"/\s*(?:1\s*)?kg\b")
_ONE_KG_RE = re.compile(r"(?<![\d,.])1\s*kg\b")


def _loose_kilogram(name: str, raw_norm: str, promo: float) -> bool:
    """Czy "1 kg" to cena za kilogram towaru na wagę, a nie kilogramowe opakowanie."""
    # "Kaczka faszerowana … 1 kg - 17,99 zł, produkt zmiennowagowy"
    if "zmiennowag" in raw_norm or re.search(r"\b1\s*kg,?\s*luz\b", raw_norm):
        return True
    m = re.search(r"\b1\s*kg\s*[-–=]\s*(\d+[.,]\d{2})", raw_norm)
    if m and _close(float(m.group(1).replace(",", ".")), promo, 0.001) and not _pack_size_kg(strip_accents(name)):
        return True
    if classify(name) not in _LOOSE_KINDS and not _LOOSE_NAME_RE.search(strip_accents(name)):
        return bool(re.match(r"\s*/\s*1\s*kg\b", raw_norm)) and "szt" not in raw_norm      # metka POLOmarketu "/ 1 kg"
    if "mrozon" in raw_norm or "mrozon" in strip_accents(name):
        return False
    # Opis sklejony z sąsiednim kafelkiem bywa z cudzym "opak.", więc własne "zł/kg" jest ważniejsze
    return bool(_PER_KG_TAG_RE.search(raw_norm)) or not _PACKED_RE.search(raw_norm)


def sold_by_weight_price(name: str, raw_text: str, promo: float, unit_price: Optional[float],
                         unit_info: str = "") -> Optional[float]:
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

    if size is None:
        if re.search(r"\bcena za (?:1 )?kg\b", raw_norm):                 # Aldi: "Gruszki Konferencja; cena za kg"
            return round(promo, 2)
        if classify(name) in _LOOSE_KINDS and not re.search(r"\d\s*(?:g|szt)\b|opak", raw_norm):
            per_kg = [float(p.replace(",", ".")) for p in re.findall(r"(\d+[.,]\d{2})\s*z\w\s*/\s*kg", raw_norm)]
            if any(_close(p, promo * 10, 0.011) for p in per_kg):
                return round(promo * 10, 2)                               # "Filet z karpia 59,90 zł/kg" za 5,99 zł
            if any(promo <= p <= promo * 2.5 for p in per_kg):
                return round(promo, 2)                                    # "Szynka cygańska, cena regularna: 34,99 zł/kg"
    one_kg = size == 1.0 or (size is None and bool(_ONE_KG_RE.search(f"{unit_info} {raw_norm}"))
                             and _pack_size_kg(unit_info or "") in (None, 1.0))
    if one_kg and _loose_kilogram(name, raw_norm, promo):
        return round(promo, 2)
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


# Liczbę sztuk podaną tylko w opisie ("JAJA EKOLOGICZNE" / "10 szt.") bierzemy przy towarze liczonym na sztuki
_COUNTED_RE = re.compile(r"\bjaj|papier\w* toal|recznik\w* pap|kapsulk|tabletk|chustecz|podpask|tampon|wkladk|pieluch|pielusz"
                         r"|pampers|bulk[ai]\b|bulecz|kajzerk|worki|szczoteczk|saszet")
_PRINTED_UNIT_RE = re.compile(r"(?:1\s*(kg|l|1)\s*=\s*(\d+[.,]\d{2}))|(?:(\d+[.,]\d{2})\s*z\w?\s*/\s*(kg|l)\b)", re.I)


def pack_size(name: str, unit_info: str, raw_text: str, promo: float) -> Tuple[str, float, Optional[int]]:
    """(jednostka, wielkość opakowania, ile sztuk w opakowaniu): 'Heineken 6 x 500 ml' → ('l', 3.0, 6)."""
    if is_set(name):
        return "szt.", 1.0, None                         # "HOT DOG + NAPÓJ 0,5 L": cena za litr nie ma sensu
    unit, qty = extract_unit_and_quantity(f"{name} {unit_info}")
    if unit == "szt.":
        # Żabka, POLOmarket: gramatura tylko w opisie — "Pomidorki" / "1 opak. - 250 g"
        packed = re.match(r".{0,90}?\b1 ?opak\.?\s*-\s*(\d+(?:[.,]\d+)?\s*(?:kg|g|ml|l))\b", raw_text or "", re.I | re.S)
        if packed:
            unit, qty = extract_unit_and_quantity(packed.group(1))
    count = pack_count(name)
    if count is None and _COUNTED_RE.search(strip_accents(name)):
        count = pack_count(raw_text)
        # Bułki są na sztuki, więc "4 szt." obok to raczej próg promocji niż zawartość opakowania
        if count and re.search(r"\bbul|kajzerk", strip_accents(name)) and "opak" not in raw_text.lower():
            count = None
    if unit == "szt.":                                   # herbata "20 x 2 g" ma gramaturę, więc sztuk nie liczymy
        count = count or count_in_pack(raw_text)
    if classify(name) == "jaja" and not (count and 4 <= count <= 60):
        count = None                                     # "6 szt." z limitu albo sąsiedniego kafelka
    if unit in ("kg", "l"):
        # "4-pak piwa 500 ml" za 3,48 zł: cena bywa za jedną puszkę — rozstrzyga wydrukowana cena za litr
        printed = [float((a or b).replace(",", ".")) for _, a, b, _ in _PRINTED_UNIT_RE.findall(raw_text or "")]
        if count and printed and not any(_close(promo / qty, p, 0.03) for p in printed) \
                and any(_close(promo * count / qty, p, 0.03) for p in printed):
            qty, count = qty / count, None
        if qty < 0.01:
            return "szt.", 1.0, count                    # "Lody 2,5 g" — śmieć z OCR, nie gramatura
    elif count:
        qty = float(count)
    return unit, qty, count


def _fits_label(label: str, unit: str, qty: float) -> bool:
    """Czy "150-175 g" zgadza się z wielkością, z której liczymy cenę za kg."""
    if "+" in label:
        return abs(sum(extract_unit_and_quantity(part)[1] for part in label.split("+")) / qty - 1) < 0.05
    for part in label.split("-"):
        last = label.rsplit(" ", 1)[-1]
        u, q = extract_unit_and_quantity(part if part.strip()[-1:].isalpha() else f"{part} {last}")
        if u == unit and abs(q / qty - 1) < 0.05:
            return True
    u, q = extract_unit_and_quantity(label)
    return u == unit and abs(q / qty - 1) < 0.05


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
        if not raw_data.get("real_name") and looks_like_junk(name) or implausible_price(name, promo_price):
            return None

        regular_price = raw_data.get("regular_price")
        if isinstance(regular_price, str):
            regular_price = parse_price(regular_price)

        discount_percent = raw_data.get("discount_percent")
        if discount_percent is None and regular_price and regular_price > promo_price:
            discount_percent = round(((regular_price - promo_price) / regular_price) * 100, 1)

        raw_text = raw_data.get("raw_text", f"{name} {promo_price} zł {raw_data.get('conditions', '')}")
        conditions = raw_data.get("conditions") or detect_conditions(raw_text)

        deposit = detect_deposit(raw_text)
        if deposit and classify(name) in ("napoje", "alkohol", "nabial", "kawa_herbata", None):
            # Kaucję płaci się przy kasie i dostaje z powrotem — pokazujemy ją, ale nie wliczamy do ceny
            conditions = f"{conditions}, {deposit}" if conditions else deposit

        unit, qty, count = pack_size(name, raw_data.get("unit_info") or "", raw_text, promo_price)
        unit_price = raw_data.get("unit_price")
        if unit_price is None and qty > 0 and unit in ["kg", "l"]:
            unit_price = round(promo_price / qty, 2)
            # "cena: 15,99-32,99 zł, 52-250 g; 99,96-307,50 zł/kg": najniższa cena nie należy do największego opakowania
            printed = _UNIT_RANGE_RE.search(raw_text) if _PRICE_RANGE_RE.search(raw_text) else None
            if printed and printed.group(2) == unit and parse_price(printed.group(1)) > 1.1 * unit_price:
                unit_price = parse_price(printed.group(1))

        # "Płat z karpia; 19,80 zł/kg" za 1,98 zł — parser gazetki potwierdził cenę za 100 g rachunkiem
        per_kg = (round(unit_price, 2) if raw_data.get("per_100g") and unit_price
                  else sold_by_weight_price(name, raw_text, promo_price, unit_price, raw_data.get("unit_info") or ""))
        if per_kg is not None:
            unit, unit_price, count = "kg", per_kg, None
        # Towar na wagę nie ma opakowania; przy nazwie z Dino gramaturę podaje także opis w gazetce
        label = None if per_kg is not None else size_label(name, raw_data.get("size_text") or raw_text,
                                                           raw_data.get("unit_info") or "", count, counted=classify(name) == "jaja")
        if label and unit in ("kg", "l") and not _fits_label(label, unit, qty):
            label = size_label("", "", f"{qty:g} {unit}")      # w opisie stoi też gramatura sąsiada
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
            pack_count=count,
            source_box=raw_data.get("box"),
            thumb_box=raw_data.get("thumb_box"),
            unconfirmed=bool(raw_data.get("unconfirmed")),
            low_30=raw_data.get("low_30"),
            size_label=label,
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

