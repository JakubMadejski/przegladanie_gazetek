import logging
import math
import re
from datetime import date
from typing import Callable, Collection, Dict, List, NamedTuple, Optional, Set, Tuple
from agent import apps
from agent.day_info import is_ordinary, store_status
from agent.list_reader import PIECES_RE, PREPOSITIONS, WEIGHT_UNITS, parse_amount, read_list  # noqa: F401  (parse_amount: testy)
from agent.price_history import price_note
from agent.shop_days import ALWAYS_OPEN, closed_reason, default_day
from db.database import Database, history_key, normalize_polish_text, word_forms
from extractor.normalizer import extract_unit_and_quantity, same_word, strip_accents
from extractor.synonyms import GENERAL, SAME_AS, canonical, kind_brands, other_colour, same_thing, simpler
from extractor.taxonomy import classify, head_noun, noun_kind
from extractor.variants import find_preference, keeps_variant, preferred_query, read_query, same_product, split_variants
from models import (
    DEFAULT_TRIP_VALUE,
    AppOffer,
    AppSaving,
    BasketItemRequest,
    BulkTip,
    CustomerBasketComparison,
    GroupOffer,
    ItemPlan,
    OptionStore,
    PlanOption,
    ProductDeal,
    SkippedStore,
    StoreBasketMatch,
    StoreBasketSummary,
    StoreName,
    StoreTrip,
    STORE_METADATA,
    store_locative,
    UserSettings,
    WatchItem,
    WatchStatus,
    condition_kind,
    is_app_condition,  # noqa: F401  (używane też przez testy i inne moduły)
)

log = logging.getLogger(__name__)

# Domyślnie dodatkowy sklep w planie musi oszczędzać co najmniej tyle — inaczej kupujemy w sklepie,
# który i tak odwiedzamy (klient zmienia próg w ustawieniach: UserSettings.trip_value)
EXTRA_TRIP_MIN_SAVING = DEFAULT_TRIP_VALUE
# Osobna możliwość "dwa sklepy" albo "najtaniej" ma sens, gdy każdy kolejny sklep daje choć tyle (zł)
MORE_STORES_MIN_SAVING = 1.0
# Jeden sklep: liczy się przede wszystkim, ile pozycji ma w gazetce. Sklep z jedną pozycją mniej wygrywa dopiero,
# gdy całe zakupy wychodzą w nim taniej o więcej niż tyle (zł)
GAP_COST = 10.0
PAIR_GAP_COST = 3.0      # to samo przy dwóch sklepach: tu ważniejsza jest już cena
# Polecany plan: cena znana z góry też jest coś warta (zł za pozycję). Resztę kupuje się "przy okazji", często drożej,
# niż zakładamy: liczymy ją po najniższej zwykłej cenie ze wszystkich gazetek
COVER_VALUE = 1.5
# Typowa obniżka w gazetkach (mediana ofert z podaną ceną regularną) — gdy tej ceny nie ma, a trzeba wybrać sklep
TYPICAL_DISCOUNT = 0.2
# Aplikację sklepu polecamy dopiero, gdy obniżyłaby cały plan o tyle (zł) — dla groszy nie warto jej zakładać
APP_SAVING_MIN = 2.0


def _grosze(value: float) -> int:
    """Kwota w groszach — porównania kwot bez błędów zaokrągleń (16,99 - 13,99 to dokładnie 3 zł)."""
    return int(round(value * 100))


WEEKDAYS = ["pon.", "wt.", "śr.", "czw.", "pt.", "sob.", "niedz."]


def day_label(day: date) -> str:
    """'dziś (pon. 21.12)', 'jutro (wt. 22.12)' albo 'czw. 24.12'."""
    base = f"{WEEKDAYS[day.weekday()]} {day:%d.%m}"
    delta = (day - date.today()).days
    return {0: f"dziś ({base})", 1: f"jutro ({base})"}.get(delta, base)


def available_on(offer, day: date) -> bool:
    """Czy promocja (oferta albo promocja na grupę) obowiązuje w dniu zakupów."""
    return ((offer.valid_from is None or offer.valid_from <= day)
            and (offer.valid_to is None or offer.valid_to >= day))


def open_stores(stores: List[StoreName], day: date) -> List[StoreName]:
    """Sklepy otwarte tego dnia: w święta i niedziele niehandlowe zwykle tylko Żabka."""
    if closed_reason(day) is None:
        return list(stores)
    return [s for s in stores if s.value in ALWAYS_OPEN]


def needs_app(deal: ProductDeal) -> bool:
    """Czy cena wymaga aplikacji lub karty lojalnościowej."""
    return deal.needs_app


# Maksymalna różnica gramatury, przy której produkty uznajemy za porównywalne (np. 500 ml vs 700 ml)
MAX_SIZE_RATIO = 1.6
# Gdy jedna gazetka nie podaje wielkości opakowania, porównujemy tylko ceny tego samego rzędu
UNKNOWN_SIZE_PRICE_RATIO = 2.0


# "przy zakupie 3 szt.", "drugi produkt 50% taniej", "2+1 gratis" — cena promocyjna działa od N sztuk
MIN_QTY_RE = re.compile(r"przy zakupie (?:min\.?\s*)?(\d+)", re.I)
GRATIS_RE = re.compile(r"(\d+)\s*\+\s*(\d+)\s*gratis", re.I)
# Tip "kup więcej" pokazujemy, gdy sztuka wychodzi wyraźnie taniej niż w wybranej promocji
BULK_TIP_MIN_GAIN = 0.15
# ...i nie każe kupić więcej niż trzy razy tyle ani wydać dużo ponad dwa razy tyle, co bez niej
BULK_TIP_MAX_TIMES = 3
BULK_TIP_MAX_COST = 2.2
# "z", "do", "w" przed nazwą (PREPOSITIONS) = produkt pochodny: "Nuggetsy z kurczaka", "Sos do spaghetti",
# ale "Filet z karpia", "Udo z indyka", "Filet z piersi kurczaka" to nadal karp, indyk, kurczak
CUTS = ("element", "mies", "nog", "filet", "plat", "piers", "ud", "skrzyd", "poledwic", "tusz", "porcj", "dzwon", "kawal", "plaster")


def min_quantity(deal: ProductDeal) -> int:
    """Od ilu sztuk obowiązuje cena promocyjna (1 = od jednej)."""
    cond = deal.conditions or ""
    n = 1
    m = MIN_QTY_RE.search(cond)
    if m:
        n = max(n, int(m.group(1)))
    m = GRATIS_RE.search(cond)
    if m:
        n = max(n, int(m.group(1)) + int(m.group(2)))
    if "drugi produkt" in cond.lower():
        n = max(n, 2)
    return n


def set_size(deal: ProductDeal) -> int:
    """Co ile sztuk liczy się promocja: "3+1 gratis" to pełne czwórki, "drugi produkt 50% taniej" — pary (1 = bez kompletów)."""
    cond = deal.conditions or ""
    m = GRATIS_RE.search(cond)
    if m:
        return int(m.group(1)) + int(m.group(2))
    return 2 if "drugi produkt" in cond.lower() else 1


# "limit 1 szt.", "limit 2 kg." — tylko tyle można kupić w cenie promocyjnej
LIMIT_RE = re.compile(r"\blimit (\d+(?:[.,]\d+)?)", re.I)
# Cena odniesienia przy "3 szt. taniej" to nie zawsze cena jednej sztuki: czasem najniższa cena z 30 dni
_LOWEST_PRICE_RE = re.compile(r"najni.{0,3}sz", re.I)
_SINGLE_PRICE_RE = re.compile(r"(?:zakupie|za) .{0,3}[1i] ?(?:szt|opak)|regularn|poza (?:zestaw|promoc)|cena przed obni", re.I)


def purchase_limit(deal: ProductDeal) -> Optional[float]:
    """Ile najwięcej można kupić w cenie promocyjnej (sztuk, a dla towaru na wagę kilogramów)."""
    m = LIMIT_RE.search(deal.conditions or "")
    return float(m.group(1).replace(",", ".")) if m else None


def is_unconfirmed(deal: ProductDeal) -> bool:
    """Ceny lub warunku nie potwierdza wydrukowana gazetka: taka oferta to ostateczność i nigdy nie jest oszczędnością."""
    return bool(getattr(deal, "unconfirmed", False))


def normal_price(deal: ProductDeal) -> Optional[float]:
    """Uczciwa cena odniesienia: niższa z ceny regularnej i najniższej z 30 dni (None, gdy gazetka żadnej nie podaje)."""
    return min((p for p in (deal.regular_price, getattr(deal, "low_30", None)) if p), default=None)


def single_version(deal: ProductDeal) -> Optional[ProductDeal]:
    """Zwykła cena jednej sztuki z promocji "przy zakupie 3 szt." (None, gdy gazetka jej nie podaje)."""
    raw = deal.raw_text or ""
    if min_quantity(deal) == 1 or deal.needs_points or (_LOWEST_PRICE_RE.search(raw) and not _SINGLE_PRICE_RE.search(raw)):
        return None
    return apps.regular_version(deal, SINGLE_PRICE)


SINGLE_PRICE = "cena regularna"      # jedna nazwa zwykłej ceny; "za 1 szt." przy opakowaniu 10 jajek myliło
UNCONFIRMED_NOTE = "Tej ceny nie potwierdza gazetka: sprawdź ją przy półce."


def deal_size(deal: ProductDeal) -> Tuple[str, Optional[float]]:
    """Zwraca (jednostka, wielkość opakowania) oferty, np. ('kg', 0.2) dla masła 200 g.

    Towar na wagę nie ma opakowania: ('kg', None).
    """
    if deal.sold_by_weight:
        return "kg", None
    if deal.unit in ("kg", "l") and deal.unit_price and deal.unit_price > 0:
        return deal.unit, deal.promo_price / deal.unit_price
    unit, qty = extract_unit_and_quantity(deal.name)
    label = getattr(deal, "size_label", None)      # wielkość bywa tylko w opisie: "MASŁO EKSTRA; 200 g"
    if unit == "szt." and label and not deal.pack_count:
        unit, qty = extract_unit_and_quantity(label)
    if unit == "szt.":
        if deal.pack_count:
            qty = float(deal.pack_count)
        elif classify(deal.name) == "jaja":
            return unit, None                       # jajek nie sprzedaje się po jednym — wielkość nieznana
    return unit, qty


# Odmiany, których nie wolno porównywać ze sobą (kawa rozpuszczalna ≠ mielona ≠ ziarnista)
VARIANT_GROUPS = [
    ("ziarnist", "mielon", "rozpuszczaln", "kapsulk"),
    ("plastr", "kostk", "tart"),
]


def _variants(deal: ProductDeal) -> set:
    name = deal.normalized_name or ""
    return {v for group in VARIANT_GROUPS for v in group if v in name}


def _size_unknown(deal: ProductDeal) -> bool:
    """Gazetka podaje cenę za sztukę, ale nie pisze, jak duże jest opakowanie."""
    unit, size = deal_size(deal)
    return unit == "szt." and not deal.pack_count and (size or 1) == 1


def are_comparable(a: ProductDeal, b: ProductDeal) -> bool:
    """Czy dwie oferty dotyczą porównywalnego produktu (ta sama jednostka, odmiana i zbliżona gramatura)."""
    va, vb = _variants(a), _variants(b)
    if va and vb and not (va & vb):
        return False
    if a.sold_by_weight != b.sold_by_weight:
        # Na wagę vs pakowany: tylko duże opakowania (pomidory luzem ≠ pomidory w puszce 400 g)
        unit, size = deal_size(b if a.sold_by_weight else a)
        return unit == "kg" and (size is None or size >= 0.5)
    unit_a, size_a = deal_size(a)
    unit_b, size_b = deal_size(b)
    if unit_a != unit_b:
        if {unit_a, unit_b} == {"kg", "l"}:       # płyn do naczyń: jeden sklep podaje 900 g, inny 0,9 l
            if classify(a.name) != "chemia" or classify(b.name) != "chemia":
                return False
        elif not _size_unknown(a) and not _size_unknown(b):
            return False
        else:   # "Mleko UHT Wypasione" bez wielkości i "Mleko UHT 1 l": podobna cena, więc to samo
            return max(a.promo_price, b.promo_price) <= UNKNOWN_SIZE_PRICE_RATIO * min(a.promo_price, b.promo_price)
    if not size_a or not size_b:
        return True
    if unit_a == "szt." and classify(a.name) == classify(b.name) == "jaja":
        return max(size_a, size_b) / min(size_a, size_b) <= 2      # sześć i dziesięć jajek to nadal zwykłe opakowanie
    return max(size_a, size_b) / min(size_a, size_b) <= MAX_SIZE_RATIO


def price_per_unit(deal: ProductDeal) -> float:
    if deal.sold_by_weight and deal.unit_price:
        return deal.unit_price
    _, size = deal_size(deal)
    return deal.promo_price / size if size else deal.promo_price


# Orientacyjna waga jednej sztuki, żeby "3 cytryny" nie znaczyło 3 kg (kg)
PIECE_KG = {"cytryn": 0.12, "limonk": 0.08, "pomarancz": 0.2, "mandaryn": 0.08, "klementyn": 0.08, "grejpfrut": 0.35,
            "grapefruit": 0.35, "jabl": 0.18, "gruszk": 0.18, "gruszek": 0.18, "banan": 0.15, "kiwi": 0.09,
            "sliw": 0.04, "pomidor": 0.13, "ogor": 0.2, "papryk": 0.2, "ziemniak": 0.12, "cebul": 0.1,
            "marchew": 0.1, "ud[ko]": 0.25, "uda\b": 0.25, "podudz": 0.12, "skrzyd": 0.1, "filet": 0.2, "piers": 0.2, "kotlet": 0.12,
            "kielbas": 0.15, "parow": 0.05, "kurczak": 1.5, "pstrag": 0.3, "awokado": 0.2, "mandarynk": 0.08, "nektaryn": 0.13, "brzoskwin": 0.15, "marchwi": 0.1, "burak": 0.15, "batat": 0.3, "pietruszk": 0.1, "seler": 0.5, "mango": 0.4}


# Towar na wagę bez podanej ilości: tyle zwykle bierze się na raz (kg). Nikt pisząc "szynka" nie chce kilograma
# Wielkość opakowania, gdy gazetka jej nie podaje: mleko jest w litrowych kartonach, masło w kostkach 200 g
USUAL_PACK = [(r"mlek", "l", 1.0), (r"masl", "kg", 0.2), (r"cukier|mak[ai]|ryz|sol", "kg", 1.0), (r"sok|olej|kefir|maslank", "l", 1.0), (r"wod[ay]", "l", 1.5),
              (r"makaron", "kg", 0.5)]
PORTION_KG = [(r"kielbas|parowk|frankfurt|serdel|kaszank|pieczark|papryk|cytryn|sliwk", 0.5), (r"boczek|mielon|watrob", 0.5), (r"limonk|imbir|czosn|chili", 0.1), (r"poledwiczk", 0.5)]
PORTION_BY_KIND = {"wedliny": 0.2, "nabial": 0.25, "ryby_przetw": 0.2, "slodycze": 0.3, "dania": 0.3, "przetwory": 0.2, "kawa_herbata": 0.1}


def usual_portion(query: str) -> float:
    """Zwykła porcja towaru na wagę: 200 g szynki, pół kilo kiełbasy, kilogram ziemniaków."""
    text = strip_accents(canonical(query))
    by_name = next((kg for pattern, kg in PORTION_KG if re.search(rf"\b(?:{pattern})", text)), None)
    return by_name or PORTION_BY_KIND.get(classify(text) or "", 1.0)


def piece_weight(query: str) -> Optional[float]:
    """Ile waży zwykle jedna sztuka ('cytryny' → 0,12 kg); None, gdy nie wiadomo."""
    words = strip_accents(canonical(query)).split()
    if len(words) > 1 and not noun_kind(words[0]) and not words[0].startswith(CUTS):
        words.pop(0)                                         # "czerwona papryka", ale nie "chipsy cebulowe"
    return next((kg for word, kg in PIECE_KG.items() if words and re.match(word, words[0])), None)


_SIZE_TAIL_RE = re.compile(r"\s+(\d+(?:[.,]\d+)?) ?(ml|l|g|kg)$")


def without_size(item: BasketItemRequest) -> str:
    """'cola 2l' (z '3x cola 2l') → 'cola': wielkość opakowania sprawdza pack_size, a nie wyszukiwarka."""
    return _SIZE_TAIL_RE.sub("", item.query) if item.unit is None else item.query


def pack_size(item: BasketItemRequest) -> Optional[Tuple[str, float]]:
    """Wielkość jednego opakowania, o którą prosi klient: '2x cola 2l' → ('l', 2.0), 'wódka 0,7l' → ('l', 0.7)."""
    m = _SIZE_TAIL_RE.search(item.query) if item.unit is None else None
    if m:
        value, unit = float(m.group(1).replace(",", ".")), m.group(2)
    elif item.unit in ("l", "ml") and classify(item.query) == "alkohol":
        value, unit = item.quantity, item.unit
    else:
        return None
    return ("kg" if unit in ("g", "kg") else "l"), value / 1000 if unit in ("g", "ml") else value


def right_size(item: BasketItemRequest, deals: List[ProductDeal]) -> Tuple[List[ProductDeal], List[ProductDeal]]:
    """(oferty w opakowaniu, o które prosi klient, reszta); gdy takiego nie ma — wszystkie, bo mniejsza butelka to też wódka."""
    wanted = pack_size(item)
    if not wanted:
        return deals, []
    unit, value = wanted
    right = {id(d) for d in deals if deal_size(d)[0] == unit and abs((deal_size(d)[1] or 0) - value) <= 0.05 * value}
    return ([d for d in deals if id(d) in right], [d for d in deals if id(d) not in right]) if right else (deals, [])


def usual_pack(query: str, base: str) -> Optional[float]:
    """Zwykła wielkość opakowania (kg albo l), gdy gazetka jej nie podaje; None = nie wiadomo."""
    text = strip_accents(canonical(query))
    return next((size for pattern, unit, size in USUAL_PACK if unit == base and re.match(pattern, text)), None)


def pieces_in_pack(deal: ProductDeal) -> Optional[int]:
    """Ile sztuk jest w opakowaniu, także torebek herbaty ("100 x 2 g") i serków ("4 x 150 g"); None = nie wiadomo."""
    if re.search(r"\b1 rolka\b", deal.name):
        return 1
    m = re.match(r"(\d+) x (\d+(?:,\d+)?) (?:g|ml|kg|l)$", deal.size_label or "")
    tea = classify(deal.name) == "kawa_herbata"
    return deal.pack_count or (int(m.group(1)) if m and (tea or float(m.group(2).replace(",", ".")) >= 30 or m.group(0).endswith(("kg", "l"))
                                                          and not m.group(0).endswith("ml")) else None)


def wants_pieces(item: BasketItemRequest) -> bool:
    """Czy klient podał liczbę sztuk, które kupuje się w opakowaniach: '10 jajek', '8 rolek papieru', '100 torebek herbaty'."""
    if item.unit in ("rolek", "torebek"):
        return True
    if item.unit is not None or item.quantity <= 1 or not PIECES_RE.search(strip_accents(item.query)):
        return False
    return item.quantity > 3 or classify(item.query) == "jaja"            # '2 chusteczki' to raczej 2 paczki


def ingredient_only(query: str, name: str) -> bool:
    """'Nerkowce z miodem' dla 'miód': słowo z hasła występuje tylko po przyimku, jako dodatek."""
    stems = query_stems(query)
    words = [w for w in re.split(r"[^\w]+", strip_accents(name)) if w]
    hits = [i for i, w in enumerate(words) if any(w.startswith(s) for s in stems)]

    first = len(re.findall(r"[^\W_]+", strip_accents(name).split(" + ")[0]))      # "Hot dog + kawa + guma" to nie guma

    def added(i: int) -> bool:
        if i >= first:
            return True
        if i > 1 and words[i - 1] in ("smaku", "sm") and words[i - 2] == "o":
            return True                                      # "Podpłomyki o smaku gumy"
        if i > 1 and words[i - 1] in ("i", "oraz"):          # "Rożek z pieczarkami i cebulą"
            i -= next((k for k in (2, 3) if i > k and words[i - k - 1] in PREPOSITIONS), 0)
        return i > 0 and words[i - 1] in PREPOSITIONS and not any(w.startswith(CUTS) for w in words[:i - 1])
    return bool(hits) and all(added(i) for i in hits)


def query_stems(query: str) -> List[Tuple[str, ...]]:
    """Rdzenie słów hasła do porównań z początkiem nazwy: 'orzechy' → 'orzec', 'jajka' → 'jaj', 'udka' → 'udk' albo 'udo'."""
    out = []
    for w in strip_accents(query).split():
        if len(w) > 2:
            base = word_forms(w)[-1]
            out.append((base[:max(3, len(base) - 2)],) + same_thing(w))
    return out


# "Napój gaz. Coca Cola" to cola: "napój" sam nic nie mówi
GENERIC_HEADS = {"napoj", "napoje", "npoj", "n1poj"}


def head_is_query(stems: List[Tuple[str, ...]], deal: ProductDeal) -> Optional[bool]:
    """Czy pierwszy rzeczownik nazwy oferty to hasło (None, gdy nie rozpoznano rzeczownika)."""
    h = head_noun(deal.name)
    if h is None or not stems:
        return None
    if h == "ser" and re.search(r"\bser(?:ek)? twarog", strip_accents(deal.name)):
        h = "twarog"                       # "Ser twarogowy półtłusty" to twaróg
    if h in GENERIC_HEADS:
        words = [""] + re.findall(r"\w+", strip_accents(deal.name))
        if any(w.startswith(s) and prev not in PREPOSITIONS and not prev.isdigit()   # nie "20% soku"
               for prev, w in zip(words, words[1:]) for s in stems):
            return True
    return any(h.startswith(s) or any(word.startswith(h) for word in s) for s in stems)


def _fmt_amount(value: float, base: str) -> str:
    """0.4 kg → '400 g', 1.5 l → '1,5 l'."""
    if value < 1:
        return f"{round(value * 1000):g} {'g' if base == 'kg' else 'ml'}"
    return f"{round(value, 2):g} {base}".replace(".", ",")


def _sentence(text: str) -> str:
    return text if text.endswith(".") else text + "."


def _bulk_dairy(deal: ProductDeal) -> bool:
    """Kilogram twarogu albo sera w jednym opakowaniu: do pieczenia, a nie na zwykłe zakupy."""
    unit, size = deal_size(deal)
    return unit == "kg" and bool(size) and size >= 0.75 and not deal.sold_by_weight and bool(re.search(r"\b(?:ser|twarog)", strip_accents(deal.name)))


def _upper(text: str) -> str:
    return text[:1].upper() + text[1:]


def _whole(x: float) -> int:
    """Najbliższa całkowita liczba opakowań, co najmniej jedno (połówki w górę)."""
    return max(1, math.floor(x + 0.5 + 1e-9))


class Layout(NamedTuple):
    """Rozłożenie listy na sklepy: ceny każdej pozycji i sklep, w którym ją kupić."""
    pools: List[List[ProductDeal]]                    # oferty brane pod uwagę dla pozycji
    references: List[Optional[ProductDeal]]           # wzorzec produktu dla pozycji
    grid: List[Dict[StoreName, StoreBasketMatch]]
    visited: Set[StoreName]
    cheapest: Dict[int, StoreName]
    assignment: Dict[int, StoreName]

    def match(self, idx: int) -> Optional[StoreBasketMatch]:
        return self.grid[idx][self.assignment[idx]] if idx in self.assignment else None


class DealHunterAgent:
    """Inteligentny agent zakupowy analizujący oferty promocyjne i optymalizujący koszyk klienta."""

    def __init__(self, db: Optional[Database] = None):
        self.db = db or Database()
        self._corrections: Dict[Tuple[date, str], Optional[str]] = {}    # poprawki literówek z ostatnich wyszukiwań

    def parse_customer_query_to_items(self, query: str) -> List[BasketItemRequest]:
        """Pozycje listy zakupów ze swobodnego tekstu (agent/list_reader.py) z zapisanymi wariantami klienta."""
        return [item for _, items in self.read_lines(query) for item in items]

    def read_lines(self, text: str) -> List[Tuple[str, List[BasketItemRequest]]]:
        """Jak parse_customer_query_to_items, ale osobno dla każdego wiersza."""
        preferences = self.db.get_settings().preferences if self.db else {}
        out = []
        for line, entries in read_list(text, self._printed_together):
            items = []
            for quantity, unit, name, note in entries:
                item = BasketItemRequest(query=name, quantity=quantity, unit=unit, note=note)
                saved = find_preference(preferences, name)
                if saved:   # samo "mleko" → zapisany wariant; "mleko 2%" zostaje, jak jest
                    item.preference, item.wanted = saved[1], preferred_query(*saved)
                items.append(item)
            out.append((line, items))
        return out

    def _printed_together(self, first: str, second: str) -> bool:
        """Czy gazetki piszą te słowa obok siebie ('sól peklowa'): wtedy to jeden produkt, a nie dwa bez przecinka."""
        pair = f"{strip_accents(first)} {strip_accents(second)}"
        return any(f" {pair} " in f" {d.normalized_name} " for d in self.db.search_deals(pair, limit=50))

    def blocked_apps(self, no_apps: bool = False, settings: Optional[UserSettings] = None) -> Set[StoreName]:
        """Sklepy, których ceny z aplikacją lub kartą są dla klienta niedostępne (no_apps: wszystkie, na jeden raz)."""
        return set(StoreName) if no_apps else set((settings or self.db.get_settings()).no_app_stores)

    def search_single_product(self, product_query: str, store: Optional[StoreName] = None,
                              day: Optional[date] = None) -> List[ProductDeal]:
        """Szuka ofert dla pojedynczego produktu w jednym sklepie albo w "moich sklepach" z ustawień."""
        return self.search_with_apps(product_query, store, day)[0]

    def search_with_apps(self, product_query: str, store: Optional[StoreName] = None,
                         day: Optional[date] = None) -> Tuple[List[ProductDeal], List[ProductDeal]]:
        """(oferty dla klienta, oferty tylko z aplikacją, której klient nie ma)."""
        day = day or date.today()
        mine = None if store else self.my_stores()
        wanted = read_query(product_query)
        deals, corrected = self.db.search_deals_with_info(wanted.base, store=store, limit=120, stores=mine)
        product_query = wanted.restore(corrected)
        open_now = open_stores(list(StoreName), day)
        same, others = self.same_kind(product_query, [d for d in deals if available_on(d, day) and d.store in open_now])
        blocked = self.blocked_apps()
        rows, only_app = apps.for_listing(same, blocked)
        if not rows:
            rows, rest = apps.for_listing(others, blocked)
            only_app = only_app or rest
        return rows[:10], only_app[:5]

    @staticmethod
    def same_kind(query: str, deals: List[ProductDeal]) -> Tuple[List[ProductDeal], List[ProductDeal]]:
        """Dzieli oferty na te tego samego rodzaju co zapytanie i resztę.

        'schab' to mięso, więc wędlina 'Schab wędzony' i 'Schab nadziewany' (danie) idą do reszty;
        'jajka' to jaja, nie 'Jajko Kinder'; 'parówki' to wędliny, nie 'Mop parowy'.
        Gdy rodzaju zapytania nie znamy albo nic nie pasuje — wszystko zostaje.
        """
        kind = classify(canonical(query))
        if kind:
            same = [d for d in deals if classify(d.name) == kind]
            others = [d for d in deals if classify(d.name) != kind]
        else:
            same, others = list(deals), []
        # 'orzechy': 'Czekolada z orzechami' to czekolada — na czele produkty, których nazwa zaczyna się od hasła
        base = read_query(query).base
        # 'Napój Monster' to energetyk, choć tego słowa nie ma w nazwie
        stems = query_stems(base) + [(b.split()[0],) for b in kind_brands(strip_accents(base))[1] if len(b.split()[0]) > 2]
        if any(head_is_query(stems, d) for d in same):
            others = [d for d in same if head_is_query(stems, d) is False] + others
            same = [d for d in same if head_is_query(stems, d) is not False]
        # 'mleko' to nie 'Mleko w proszku', a 'mleko 2%' to nie 'Mleko 3,2%'
        same, variants = split_variants(query, same)
        return same, variants + others

    def correction(self, query: str) -> Optional[str]:
        """Hasło po poprawieniu literówki, jeśli wyszukiwarka musiała ją poprawić (odmiana to nie poprawka)."""
        wanted = read_query(query)
        key = (date.today(), wanted.base)
        corrected = self._corrections.pop(key) if key in self._corrections else self.db.search_deals_with_info(wanted.base, limit=1)[1]
        if not corrected or same_product(strip_accents(wanted.base), corrected):
            return None
        return wanted.restore(corrected)

    def find_candidates(self, item: BasketItemRequest, day: Optional[date] = None) -> List[ProductDeal]:
        """Oferty, które naprawdę są tym, o co chodzi w pozycji listy (ze wszystkich sklepów)."""
        return self.find_candidates_and_related(item, day)[0]

    def find_candidates_and_related(self, item: BasketItemRequest,
                                    day: Optional[date] = None) -> Tuple[List[ProductDeal], List[ProductDeal]]:
        """(pasujące oferty, oferty tylko podobne — najpierw inne warianty tego samego produktu).

        Podobne to inny wariant ('mleko w proszku' dla 'mleko', 'mleko 3,2%' dla 'mleko 2%'), inny rodzaj produktu ze słowem z listy ('schab wędzony' dla 'schab', gdy surowego
        schabu nie ma w promocji) albo trafienia po jednym słowie ('mięso cielęce' dla 'mięso mielone').
        Nie trafiają do planu — pokazujemy je tylko jako "inne pasujące oferty".
        Liczą się tylko promocje ważne w dniu zakupów (domyślnie dziś).
        """
        day = day or date.today()
        if item.preference:
            # Zapisany wariant: zwykłe warianty nie są tym, o co chodzi, ale pokazujemy je jako podobne
            candidates, related = self.find_candidates_and_related(BasketItemRequest(
                query=item.search_text, quantity=item.quantity, unit=item.unit), day)
            ordinary, _ = self.find_candidates_and_related(item.model_copy(update={"preference": None}), day)
            ids = {d.id for d in candidates}
            return candidates, sorted((d for d in ordinary if d.id not in ids), key=price_per_unit) + related
        product, size = canonical(without_size(item)), item.query[len(without_size(item)):]

        def search(query: str, typos: bool = False) -> Tuple[List[ProductDeal], List[ProductDeal]]:
            return self._find_product(item.model_copy(update={"query": query + size}), day, typos)

        def look_up(query: str, typos: bool = False) -> Tuple[List[ProductDeal], List[ProductDeal]]:
            key = re.sub(r" \d$", "", " ".join(strip_accents(query).split()))       # "mleko modyfikowane 2"
            if key in GENERAL:
                found = [search(q)[0] for q in GENERAL[key]]
                first = next((deals for deals in found if any(self.applies(item, d) and not is_unconfirmed(d) for d in deals)), [])
                return first, [min(deals, key=price_per_unit) for deals in found if deals and deals is not first]
            if key in SAME_AS:
                pairs = [search(q) for q in SAME_AS[key]]
                candidates = {d.id: d for deals, _ in pairs for d in deals}
                return list(candidates.values()), list({d.id: d for _, deals in pairs for d in deals if d.id not in candidates}.values())
            return search(query, typos)

        candidates, related = look_up(product, typos=True)
        wanted = read_query(product)
        if not candidates and not (wanted.head and not wanted.marked):     # "czekolada biała" to nie "czekolada"
            for query in [q for q in simpler(product) if keeps_variant(product, q)]:
                candidates, others = look_up(query)
                candidates = [d for d in candidates if not other_colour(product, d.name)]
                if candidates:
                    ids = {d.id for d in candidates}
                    return candidates, others + [d for d in related if d.id not in ids]
        if not candidates and not any(self._same_head(product, d) for d in related):     # "zupa pomidorowa": pokażemy inne zupy
            ids = {d.id for d in related}
            others = self.db.search_deals(product.split()[0], limit=100)
            related = self._closest_first(product, related + [d for d in others if available_on(d, day) and d.id not in ids])
        if not candidates:       # "lody waniliowe": gazetka pisze "Lody ... wanilia"
            flavours = [w[:-3] if re.fullmatch(r"\w{4,}ow[yae]", w) else "" for w in strip_accents(product).split()[1:]]
            if flavours and all(flavours):
                same = [d for d in related if self._same_head(product, d)]
                candidates = [d for d in same if all(f" {f}" in f" {d.normalized_name}" for f in flavours) and not ingredient_only(product.split()[0], d.name)]
                related = [d for d in related if d not in candidates]
        return candidates, related

    def _find_product(self, item: BasketItemRequest, day: date, typos: bool = True) -> Tuple[List[ProductDeal], List[ProductDeal]]:
        """Jedno wyszukanie dla find_candidates_and_related: dokładnie to hasło, bez zamienników."""
        wanted = read_query(without_size(item))
        query = wanted.base
        found, corrected = self.db.search_deals_with_info(query, limit=500)
        if typos:                            # plan zaraz zapyta o poprawkę tego hasła: correction()
            if len(self._corrections) > 500:
                self._corrections.clear()
            self._corrections[date.today(), query] = corrected
        if corrected and not typos:
            return [], []
        if corrected:   # literówka: dalej jak dla poprawionego hasła ('mlkeo' to też nie mleko w proszku)
            return self._find_product(item.model_copy(
                update={"query": wanted.restore(corrected) + item.query[len(without_size(item)):]}), day, typos=False)
        deals = [d for d in found if available_on(d, day)] or self._misread(query, day)
        if not deals:
            related: List[ProductDeal] = []
            for w in query.split():
                if len(w) > 3:
                    related += [d for d in self.db.search_deals(w, limit=100) if available_on(d, day)]
            return [], self._closest_first(query, related)
        kind = wanted.kind or classify(query)
        if kind:
            same = [d for d in deals if classify(d.name) == kind]
            # Rodzaj zapytania znany: inne rodzaje nie są tym produktem, nawet gdy nic innego nie ma
            related = [d for d in deals if classify(d.name) not in (kind, None)]
            # Gdy taksonomia nie rozpoznała nazwy (OCR, rzadki produkt), dopuszczamy ją tylko bez lepszych trafień
            if not same:
                unknown = [d for d in deals if classify(d.name) is None]
                same = [d for d in unknown if not ingredient_only(query, d.name)]
                related += [d for d in unknown if d not in same]
            deals = same
            if not deals:
                return [], self._closest_first(query, related)
        else:   # nieznane słowo to zwykle marka: 'surówka' to nie "Kiełbasa surowa"
            whole = [d for d in deals if all(any(same_word(w, t) for t in strip_accents(d.normalized_name or d.name).split())
                                             for w in strip_accents(query).split() if len(w) > 3)]
            first = [d for d in whole if any(same_word(strip_accents(query).split()[0], t) for t in strip_accents(d.normalized_name or d.name).split()[:3])]
            deals = first or whole               # "monte" to "Deser Monte", a nie "Ananas w soku Del Monte"
            related = [d for d in found if available_on(d, day) and d not in deals]
        # "wódka 0,7 l", "2x cola 2 l": klient podał wielkość butelki — inne tylko, gdy takiej nie ma
        deals, other_size = right_size(item, deals)
        related += other_size
        # '2 l mleka' to nie produkt na wagę ('Mleko zagęszczone 411 g') i odwrotnie
        if item.unit in WEIGHT_UNITS:
            other = "l" if item.unit in ("g", "kg") else "kg"
            wrong = [d for d in deals if deal_size(d)[0] == other]
            if len(wrong) < len(deals):
                deals = [d for d in deals if deal_size(d)[0] != other]
                related += wrong
        # Nazwa w gazetce zaczyna się od rodzaju produktu (czasem po marce): "jajka" to "Jaja z chowu...",
        # a nie "Majonez ... z żółtkami jaj". Jeśli są oferty z tym słowem na początku nazwy — tylko one.
        query_words = strip_accents(query).split()
        stems = query_stems(query)
        # "kurczak" to nie "Nuggetsy z kurczaka", a "pieczarki" to nie "Rożek z pieczarkami" — chyba że klient napisał "filet z kurczaka"
        allow_prep = any(w in PREPOSITIONS for w in query_words)
        if not allow_prep:
            related += [d for d in deals if ingredient_only(query, d.name)]
            deals = [d for d in deals if not ingredient_only(query, d.name)]
        if stems:
            def head_match(d: ProductDeal) -> bool:
                words = [re.sub(r"[^\w]+", "", w) for w in strip_accents(d.normalized_name or d.name).split()]
                head = [w for w in words if w][:6]

                def ok(i: int) -> bool:
                    if allow_prep or i == 0 or head[i - 1] not in PREPOSITIONS:
                        return True
                    return any(w.startswith(CUTS) for w in head[:i - 1])

                return all(any(t.startswith(s) and ok(i) for i, t in enumerate(head))
                           for s in stems)
            heads = [d for d in deals if head_match(d)]
            if heads:
                deals = heads
            # Produktem jest pierwszy rzeczownik nazwy: dla 'orzechy' 'Czekolada z orzechami' to czekolada.
            # Odrzucamy oferty z innym rzeczownikiem na czele, jeśli są takie z właściwym.
            if any(head_is_query(stems, d) for d in deals):
                deals = [d for d in deals if head_is_query(stems, d) is not False]
        if kind == "slodycze" and item.unit not in WEIGHT_UNITS and any(not d.sold_by_weight for d in deals):
            # "Cukierki" to paczka, a nie kilogram luzem (mięso, sery i warzywa na wagę są zwykłym zakupem)
            related += [d for d in deals if d.sold_by_weight]
            deals = [d for d in deals if not d.sold_by_weight]
        deals, variants = split_variants(item.query, deals)
        return deals, sorted(variants, key=price_per_unit) + sorted(related, key=price_per_unit)

    def _misread(self, query: str, day: date) -> List[ProductDeal]:
        """Oferty, których nazwę źle odczytał OCR: "Ketir" dla 'kefir', "Wroszczyzna" dla 'włoszczyzna'."""
        word = strip_accents(query).strip()
        if len(word) < 5 or " " in word or not noun_kind(word):
            return []
        close = [w for w in self.db._get_vocabulary() if len(w) == len(word) and w[0] == word[0] and noun_kind(w) in (None, noun_kind(word))
                 and sum(a != b for a, b in zip(w, word)) == 1]
        return [d for w in close for d in self.db.search_deals(w, limit=20) if available_on(d, day)]

    @staticmethod
    def _closest_first(query: str, deals: List[ProductDeal]) -> List[ProductDeal]:
        """Podobne oferty: najpierw ten sam produkt w innym wariancie ('łosoś wędzony' dla 'łosoś'), potem reszta od najtańszej."""
        return sorted({d.id: d for d in deals}.values(), key=lambda d: (not DealHunterAgent._same_head(query, d), price_per_unit(d)))

    @staticmethod
    def _same_head(query: str, deal: ProductDeal) -> bool:
        """Czy oferta to ten sam produkt, choć może inny wariant: "Szampon H&S" dla 'szampon przeciwłupieżowy'."""
        stems = query_stems(query)[:1]
        return bool(stems) and (head_is_query(stems, deal) or strip_accents(deal.name).startswith(stems[0]))

    @staticmethod
    def pick_reference(candidates: List[ProductDeal], usable=lambda d: True) -> Optional[ProductDeal]:
        """Wybiera wzorzec produktu: ten, którego porównywalny odpowiednik ma najwięcej sklepów.

        Dzięki temu 'kawa' oznacza kawę ziarnistą 1 kg (dostępną wszędzie), a nie kawę z ekspresu
        z jednego sklepu albo ser 'w kawałku'. `usable` mówi, czy promocja działa przy żądanej ilości:
        wzorcem nie może być pasta "od 2 szt.", gdy inną da się kupić pojedynczo.
        """
        best, best_score = None, None
        for c in candidates:
            comparable = [d for d in candidates if are_comparable(c, d)]
            score = (any(usable(d) for d in comparable), len({d.store for d in comparable}), len(comparable), -c.promo_price)
            if best_score is None or score > best_score:
                best, best_score = c, score
        return best

    @staticmethod
    def packs_needed(item: BasketItemRequest, deal: ProductDeal) -> Optional[int]:
        """Ile opakowań/sztuk trzeba kupić (None dla towaru na wagę, liczonego za kg).

        Kupuje się całe opakowania, najbliżej żądanej ilości: '1,5 l mleka' to 2 kartony 1 l, '500 g sera'
        przy 400 g to 1 opakowanie,
        '20 dkg szynki' w opakowaniu nieznanej wagi to 1 opakowanie, '10 jajek' przy 10 szt. to 1 opakowanie.
        Gdy nie wiemy, ile sztuk jest w opakowaniu, liczymy jedno i mówimy o tym w amount_note.
        """
        if deal.sold_by_weight and deal.unit_price:
            return None
        unit, size = deal_size(deal)
        if item.unit in WEIGHT_UNITS:
            amount = item.quantity / 1000.0 if item.unit in ("g", "ml") else item.quantity
            base = "kg" if item.unit in ("g", "kg") else "l"
            if unit != base and unit in ("kg", "l") and classify(deal.name) in ("nabial", "chemia"):
                unit = base                      # "Kefir 1 kg" to w praktyce litr
            size = size if unit == base else usual_pack(item.query, base) if _size_unknown(deal) else None
            return _whole(amount / size) if size else 1
        count = pieces_in_pack(deal)
        if wants_pieces(item):
            return _whole(item.quantity / count) if count else 1          # '10 jajek' z opakowania 10 szt.
        if item.unit is None and item.quantity > 3:
            if count and count > 1:
                return _whole(item.quantity / count)                      # '6 piw' z sześciopaku
            if DealHunterAgent._uncounted_rolls(deal):
                return 1
        if item.unit is None and item.quantity <= 3 and classify(item.query) == "wedliny":
            return _whole(item.quantity)                                  # "parówki x2" to dwie paczki, nie dwie parówki
        weight = piece_weight(item.query) if item.unit is None and item.quantity > 1 else None
        if weight and unit == "kg" and (size or 0) >= 2 * weight:
            return _whole(item.quantity * weight / size)                  # "2 cytryny" to siatka 500 g, a nie dwie siatki
        return _whole(item.quantity)

    @staticmethod
    def _uncounted_rolls(deal: ProductDeal) -> bool:
        """'Bułki rustykalne 300 g' — kilka bułek w opakowaniu, ale nie wiadomo ile ('Bułka 80 g' to jedna)."""
        unit, size = deal_size(deal)
        return (not deal.pack_count and bool(re.search(r"\b(bulki|buleczki|kajzerki)\b", strip_accents(deal.name)))
                and (unit == "szt." or bool(size and size >= 0.15)))

    def amount_note(self, item: BasketItemRequest, deal: ProductDeal) -> Optional[str]:
        """'400 g zamiast 500 g' — gdy całe opakowania dają wyraźnie inną ilość, niż klient chciał, albo jej nie znamy."""
        packs = self.packs_needed(item, deal)
        if item.unit not in WEIGHT_UNITS:
            return self._pieces_note(item, deal, packs)
        unit, size = deal_size(deal)
        base = "kg" if item.unit in ("g", "kg") else "l"
        if packs is None:
            return None
        if unit != base and unit in ("kg", "l") and classify(deal.name) in ("nabial", "chemia"):
            unit = base
        if unit != base or not size:
            usual = usual_pack(item.query, base) if _size_unknown(deal) else None
            return "gazetka nie podaje wielkości opakowania" + (f", liczymy {_fmt_amount(usual, base)}" if usual else "")
        want = self.weight_amount(item)
        got = packs * size
        if abs(got - want) <= 0.1 * want:
            return None
        return f"{_fmt_amount(got, base)} zamiast {_fmt_amount(want, base)}"

    @staticmethod
    def _pieces_note(item: BasketItemRequest, deal: ProductDeal, packs: Optional[int]) -> Optional[str]:
        if item.quantity == 1 and item.unit is None and packs is None and usual_portion(item.query) < 1:
            return f"zwykła porcja {_fmt_amount(usual_portion(item.query), 'kg')}: dopisz wagę, jeśli chcesz inną"
        if item.quantity <= 1 or item.unit == "opak":
            return None
        if packs is None:
            grams = piece_weight(item.query)
            return f"licząc ok. {grams * 1000:g} g na sztukę" if grams else f"licząc {_fmt_amount(usual_portion(item.query), 'kg')} na sztukę"
        if not wants_pieces(item) and packs == item.quantity:
            return None
        count = pieces_in_pack(deal)
        if not count and piece_weight(item.query) and deal_size(deal)[0] == "kg":
            return f"licząc ok. {piece_weight(item.query) * 1000:g} g na sztukę"
        if not count:
            return "gazetka nie podaje, ile sztuk jest w opakowaniu"
        got = packs * count
        return f"{got} szt. zamiast {item.quantity:g} szt." if got != item.quantity else None

    @staticmethod
    def weight_amount(item: BasketItemRequest) -> float:
        """Ilość w kg dla towaru na wagę ('karp' bez ilości to 1 kg, 'szynka' 200 g, '3 cytryny' to ok. 0,36 kg)."""
        if item.unit in ("g", "ml"):
            return item.quantity / 1000.0
        if item.unit is None and item.quantity > 1:
            return item.quantity * (piece_weight(item.query) or usual_portion(item.query))
        return usual_portion(item.query) if item.unit is None else item.quantity

    def _bill(self, item: BasketItemRequest, deal: ProductDeal) -> Tuple[float, float, float, Optional[float]]:
        """(ilość, z tego poza promocją: ponad limit albo bez kompletu, cena promocyjna i zwykła za sztukę albo za kg)."""
        packs = self.packs_needed(item, deal)
        amount, promo, usual = ((self.weight_amount(item), deal.unit_price, deal.regular_price and
                                 deal.regular_price * deal.unit_price / deal.promo_price) if packs is None
                                else (packs, deal.promo_price, deal.regular_price))
        limit = purchase_limit(deal)
        over = max(0.0, amount - limit) if limit else 0.0
        if packs is not None:
            over += (amount - over) % set_size(deal)      # 6 piw "3+1 gratis": czwórka w promocji, dwa po zwykłej cenie
        return amount, over, promo, usual

    def price_for_quantity(self, item: BasketItemRequest, deal: ProductDeal) -> float:
        """Cena za żądaną ilość: całe opakowania, a towar na wagę wg ceny za kg; ponad limit promocji po cenie zwykłej."""
        amount, over, promo, usual = self._bill(item, deal)
        return round((amount - over) * promo + over * (usual or promo), 2)

    def cost_per_unit(self, item: BasketItemRequest, deal: ProductDeal) -> float:
        """Cena za kg, litr albo sztukę przy tej ilości (z limitem promocji)."""
        amount, over, promo, usual = self._bill(item, deal)
        return price_per_unit(deal) * (1 + over / amount * ((usual or promo) / promo - 1)) if over else price_per_unit(deal)

    def limit_note(self, item: BasketItemRequest, deal: ProductDeal) -> Optional[str]:
        amount, over, promo, usual = self._bill(item, deal)
        if not over or not usual:
            return None
        unit = "kg" if self.packs_needed(item, deal) is None else "szt."
        return f"W promocji najwyżej {amount - over:g} {unit}, reszta po {apps.money(usual)}.".replace(".5 ", ",5 ")

    def amount_label(self, item: BasketItemRequest, deal: ProductDeal) -> Optional[str]:
        packs = self.packs_needed(item, deal)
        if packs is None:
            return f"{round(self.weight_amount(item), 2):g} kg".replace(".", ",")
        if packs != item.quantity or item.unit in WEIGHT_UNITS or (packs != 1 and (deal.pack_count or 1) > 1):
            return f"{packs} opak."
        return f"{packs} szt." if packs != 1 else None

    @staticmethod
    def pieces(item: BasketItemRequest) -> Optional[float]:
        """Ile sztuk/opakowań chce klient (None, gdy podał wagę: '500 g sera')."""
        return None if item.unit in WEIGHT_UNITS else item.quantity

    def applies(self, item: BasketItemRequest, deal: ProductDeal) -> bool:
        """Czy cena promocyjna obowiązuje przy tej ilości (np. 'przy zakupie 3 szt.' nie działa dla 1 sztuki)."""
        packs = self.packs_needed(item, deal)
        _, over, _, usual = self._bill(item, deal)
        return (packs is None or packs >= min_quantity(deal)) and (not over or usual is not None)

    def match_in_store(self, item: BasketItemRequest, store: StoreName,
                       candidates: List[ProductDeal], reference: Optional[ProductDeal]) -> StoreBasketMatch:
        """Najtańsza w danym sklepie oferta porównywalna ze wzorcem."""
        in_store = [d for d in candidates if d.store == store]
        if reference is not None:
            if item.unit in WEIGHT_UNITS:
                # Klient podał wagę/objętość ('500 g sera') — liczy się cena za kg/l, nie wielkość opakowania
                ref_unit = deal_size(reference)[0]
                in_store = [d for d in in_store if deal_size(d)[0] == ref_unit]
            elif not wants_pieces(item):          # '10 jajek': pasuje opakowanie każdej wielkości
                in_store = [d for d in in_store if are_comparable(reference, d)]

        usable = [d for d in in_store if self.applies(item, d)]
        if not usable:
            bulk = [min_quantity(d) for d in in_store if min_quantity(d) > 1]
            return StoreBasketMatch(
                store=store,
                requested_query=item.query,
                matched_deal=None,
                calculated_price=0.0,
                found=False,
                note=(f"Promocja dopiero przy zakupie {min(bulk)} szt." if bulk
                      else "Brak porównywalnej oferty w aktualnej gazetce"),
            )
        in_store = usable
        # Cen za litr i za sztukę nie da się porównać: gdy wielkość podaje tylko część ofert, liczy się rachunek
        mixed = len({deal_size(d)[0] for d in in_store}) > 1 or bool(reference and _size_unknown(reference))

        def cost(d: ProductDeal) -> float:
            if not wants_pieces(item):
                return self.price_for_quantity(item, d) if mixed else self.cost_per_unit(item, d)
            covered = min(item.quantity, (self.packs_needed(item, d) or 1) * (pieces_in_pack(d) or 0))
            return self.price_for_quantity(item, d) / covered if covered else float("inf")

        best_deal = min(in_store, key=lambda d: (cost(d), d.promo_price))
        return StoreBasketMatch(
            store=store,
            requested_query=item.query,
            matched_deal=best_deal,
            calculated_price=self.price_for_quantity(item, best_deal),
            packs=self.packs_needed(item, best_deal),
            amount_note=self.amount_note(item, best_deal),
            found=True,
            note=best_deal.conditions,
            amount=self.amount_label(item, best_deal),
        )

    def matching_group_offers(self, query: str, day: Optional[date] = None,
                              store: Optional[StoreName] = None) -> List[GroupOffer]:
        """Promocje na grupy produktów pasujące do hasła ('Wszystkie jajka Kinder' to słodycze, nie jajka)."""
        query = canonical(query)
        query_kind = classify(query)
        day = day or date.today()
        return [g for g in self.db.search_group_offers(query, store=store)
                if available_on(g, day) and not (query_kind and classify(g.title) not in (None, query_kind))]

    def annotate_history(self, deals: List[ProductDeal], day: Optional[date] = None) -> None:
        """Dopisuje do ofert notatkę z historii cen ('od 24.12 taniej: 1,99 zł', 'było taniej: …')."""
        day = day or date.today()
        unique = list({id(d): d for d in deals if not d.without_app}.values())   # cena regularna to nie promocja
        history = self.db.price_history(unique)
        for d in unique:
            entries = history.get((d.store.value, history_key(d.name)), [])
            d.history_note = price_note(d, entries, day, condition_kind)

    # ---------- Obserwowane produkty ----------

    @staticmethod
    def watch_price(deal: ProductDeal) -> float:
        """Cena porównywana z limitem: za kg dla towaru na wagę, inaczej za sztukę/opakowanie."""
        return deal.unit_price if deal.sold_by_weight and deal.unit_price else deal.promo_price

    def _watch_matches(self, watch: WatchItem) -> Tuple[WatchStatus, Set[str]]:
        """(obecne promocje, id wszystkich pasujących ofert — także tych z aplikacją, której klient nie ma)."""
        blocked = self.blocked_apps()
        found, _ = self.find_candidates_and_related(BasketItemRequest(query=watch.query))
        found = sorted(found, key=lambda d: (self.watch_price(d), d.store.value))
        within = [d for d in found if watch.max_price is None or self.watch_price(d) <= watch.max_price + 1e-9]
        above = len(apps.split(found, blocked)[0]) - len(apps.split(within, blocked)[0])
        deals, only_app = apps.for_listing(within, blocked, regular=False, shown_price=self.watch_price)
        groups, app_groups = apps.split(self.matching_group_offers(watch.query), blocked)
        app_offers = [apps.app_offer(d, self.watch_price(d), per="/kg" if d.sold_by_weight and d.unit_price else "")
                      for d in only_app] + [apps.group_app_offer(g) for g in app_groups]
        status = WatchStatus(item=watch, deals=deals, group_offers=groups, above_max=above, app_offers=app_offers)
        return status, {d.id for d in within} | {g.id for g in groups + app_groups}

    def watch_status(self, watch: WatchItem) -> WatchStatus:
        status, _ = self._watch_matches(watch)
        _, new = self.db.get_watch_seen(watch.id)
        status.new_ids = [x for x in [d.id for d in status.deals] + [g.id for g in status.group_offers] if x in new]
        return status

    def watchlist(self) -> List[WatchStatus]:
        return [self._safe_watch(w, self.watch_status) for w in self.db.list_watches()]

    @staticmethod
    def _safe_watch(watch: WatchItem, check: Callable[[WatchItem], WatchStatus]) -> WatchStatus:
        """Jedna zepsuta pozycja nie może zablokować całej listy ani synchronizacji."""
        try:
            return check(watch)
        except Exception as e:
            log.warning("Obserwowany produkt #%s: %s", watch.id, e)
            return WatchStatus(item=watch, error="Nie udało się sprawdzić tego produktu. Usuń go i dodaj pod krótszą nazwą.")

    def add_watch(self, query: str, max_price: Optional[float] = None) -> WatchStatus:
        """Dodaje obserwowany produkt; obecne promocje to punkt odniesienia (nie są 'nowe')."""
        query = self.db.check_watch_query(query)
        # Najpierw dopasowanie, potem zapis: gdy coś się nie uda, nie zostaje zepsuta pozycja
        self._watch_matches(WatchItem(id=0, query=query, max_price=max_price))
        watch = self.db.add_watch(query, max_price)
        status, ids = self._watch_matches(watch)
        self.db.set_watch_seen(watch.id, ids, set())
        return status

    def refresh_watchlist(self) -> List[WatchStatus]:
        """Po pobraniu gazetek: zapamiętuje, które promocje obserwowanych produktów są nowe."""
        def refresh(watch: WatchItem) -> WatchStatus:
            _, current = self._watch_matches(watch)
            seen, _ = self.db.get_watch_seen(watch.id)
            self.db.set_watch_seen(watch.id, current, current - seen)
            return self.watch_status(watch)
        return [self._safe_watch(w, refresh) for w in self.db.list_watches()]

    def my_stores(self, settings: Optional[UserSettings] = None) -> List[StoreName]:
        """Sklepy z ofertami w bazie, zawężone do "moich sklepów" z ustawień (pusta lista = wszystkie)."""
        settings = settings or self.db.get_settings()
        present = self.db.get_stats()["store_counts"]
        stores = [s for s in StoreName if s.value in present]
        chosen = [s for s in stores if s in settings.my_stores]
        return chosen or stores

    def default_day(self, stores: Optional[List[StoreName]] = None,
                    settings: Optional[UserSettings] = None) -> Tuple[date, Optional[str]]:
        """Dzień zakupów, gdy klient go nie wybrał, i powód, jeśli to nie dziś (np. Wigilia)."""
        if not stores:
            settings = settings or self.db.get_settings()
            stores = self.my_stores(settings) + settings.regular_stores
        return default_day(s.value for s in stores)

    def compare_basket(self, items: List[BasketItemRequest], stores: Optional[List[StoreName]] = None,
                       exclude_app: bool = False, day: Optional[date] = None,
                       settings: Optional[UserSettings] = None, max_stores: Optional[int] = None) -> CustomerBasketComparison:
        """Plan zakupów: gdzie kupić każdą pozycję w promocji, a co kupić gdziekolwiek.

        Gazetki zawierają tylko promocje, więc nie da się uczciwie powiedzieć, który sklep jest
        najtańszy na całą listę. Zamiast tego dla każdej pozycji wskazujemy najtańszą porównywalną
        promocję, a sklepy, które dodałyby wizytę dla kilku groszy, pomijamy.

        Ceny z aplikacją sklepów z ustawienia no_app_stores (exclude_app: wszystkich) nigdy nie są wyborem;
        mówimy tylko, ile by dały (ItemPlan.app_offers, app_savings).
        """
        settings = settings or self.db.get_settings()
        blocked = self.blocked_apps(exclude_app, settings)
        my_stores_applied = False
        present = self.db.get_stats()["store_counts"]
        my_stores_used = [s for s in settings.my_stores if s.value in present] if stores is None else []
        if stores is None:
            stores = self.my_stores(settings)
            my_stores_applied = set(stores) != set(self.my_stores(UserSettings()))
        day = day or date.today()
        closed = closed_reason(day)
        trip_value = settings.trip_value
        # Sklepy, do których klient i tak chodzi (otwarte w dniu zakupów): wizyta nic nie kosztuje,
        # więc nigdy ich nie pomijamy — także gdy nie należą do zawężonej listy sklepów
        regular = open_stores(list(settings.regular_stores), day)
        stores = open_stores(list(stores) + [s for s in regular if s not in stores and s.value in present], day)

        found = [self.find_candidates_and_related(item, day) for item in items]
        candidates_by_item = [candidates for candidates, _ in found]
        layouts, chosen = self._lay_out(items, candidates_by_item, blocked, stores, regular, trip_value, max_stores)
        layout = layouts[chosen]
        grid, assignment = layout.grid, layout.assignment

        # Pominięte sklepy: tam były najtańsze promocje, ale różnica nie jest warta osobnej wizyty
        skipped: List[SkippedStore] = []
        for store in stores:
            idxs = [i for i, st in layout.cheapest.items() if st == store]
            if store in layout.visited or not idxs:
                continue
            costs = [(self._final_cost(items[i], grid[i], assignment.get(i)), _grosze(grid[i][store].calculated_price)) for i in idxs]
            sure = [i for i, ((_, known), _) in zip(idxs, costs) if known]
            skipped.append(SkippedStore(store=store, items=[items[i].label for i in sure or idxs], known=bool(sure),
                                        extra_cost=round(sum(here - there for (here, known), there in costs if known) / 100, 2)))
        skipped.sort(key=lambda sk: (sk.extra_cost, sk.store.value))

        plan = []
        for idx, item in enumerate(items):
            row = grid[idx]
            choice = layout.match(idx)
            alternatives = sorted((m for st, m in row.items() if m.found and m is not choice),
                                  key=lambda m: m.calculated_price)
            candidates = [d for d in layout.pools[idx] if not is_ordinary(d)]
            related, _ = apps.split(found[idx][1], blocked)
            _, only_app = apps.split(candidates_by_item[idx], blocked)
            groups, app_groups = apps.split([g for g in self.matching_group_offers(item.search_text, day)
                                             if g.store in stores], blocked)
            reference = layout.references[idx]
            status, status_note = self._status(item, choice, row, [d for d in candidates_by_item[idx] if d.store in stores],
                                               reference, blocked, bool(max_stores))
            wanted = read_query(without_size(item))
            if status == "none" and not status_note:
                similar = [d for d in related if d.store in stores and self._same_head(wanted.base, d)]
                if similar:      # "wino czerwone wytrawne", "parówki bez glutenu": produkt jest, wariantu nie widać
                    status_note = ("Gazetki nie podają takiego wariantu. Innych w promocji: " if wanted.precise else
                                   "Dokładnie tego nie ma. Podobnych w promocji: ") + f"{len(similar)}."
            if choice and not status_note and " ".join(strip_accents(wanted.base).split()) in GENERAL:
                status_note = "Ogólne hasło: wybraliśmy jeden z produktów w promocji."
            # "Kup więcej" tylko w sklepach z planu — chyba że dla tej pozycji i tak jest osobna wizyta
            here = set(assignment.values()) | set(regular)
            alone = choice and list(assignment.values()).count(choice.store) == 1
            reachable = [s for s in stores if s in here or alone or not here]
            best_known = None if choice else next(iter(alternatives), None)
            outside, sure = self._outside_cost(item, row)
            plan.append(ItemPlan(
                status=status, status_note=status_note, best_known=best_known,
                outside_cost=round(outside / 100, 2) if best_known else None, outside_known=sure,
                item=item, choice=choice, alternatives=alternatives,
                bulk_tip=self._bulk_tip(item, choice, candidates, reference, reachable),
                other_products=self._other_products(candidates, related, choice, reference),
                group_offers=groups,
                app_offers=([hint for points in (False, True) for hint in self._app_hint(
                                item, choice, [d for d in only_app if d.store in stores and d.needs_points == points], reference)]
                            + [apps.group_app_offer(g) for g in app_groups]),
                corrected_query=self.correction(item.wanted or without_size(item)),
                preference_note=(f"Twojego wariantu ({item.preference}) nie ma w promocji"
                                 if item.preference and not any(d.store in stores for d in candidates) else None),
            ))

        trips = []
        for store in stores:
            idxs = [i for i, st in assignment.items() if st == store]
            if not idxs:
                continue
            total = sum(grid[i][store].calculated_price for i in idxs)
            trips.append(StoreTrip(store=store, item_indexes=sorted(idxs), total=round(total, 2),
                                   savings_vs_regular=round(sum(self._saving(items[i], grid[i][store]) for i in idxs), 2)))
        trips.sort(key=lambda t: (-len(t.item_indexes), t.total))

        not_on_promo = [item.label for idx, item in enumerate(items) if idx not in assignment]
        promo_total = round(sum(t.total for t in trips), 2)
        savings = round(sum(t.savings_vs_regular for t in trips), 2)
        regular_known = sum(1 for t in trips for i in t.item_indexes
                            if plan[i].status == "promo" and normal_price(grid[i][t.store].matched_deal))

        store_summaries = []
        for store in stores:
            matches = [grid[i][store] for i in range(len(items))]
            store_summaries.append(StoreBasketSummary(
                store=store,
                total_cost=round(sum(m.calculated_price for m in matches if m.found), 2),
                items_found=sum(1 for m in matches if m.found),
                items_total=len(items),
                matched_deals=matches,
                savings_vs_regular=round(sum(self._saving(items[i], m) for i, m in enumerate(matches)), 2),
                conditions_summary=[f"{m.matched_deal.name}: {m.matched_deal.conditions}"
                                    for m in matches if m.found and m.matched_deal.conditions],
            ))
        store_summaries.sort(key=lambda s: (-s.items_found, s.total_cost))

        shown = [m.matched_deal for p in plan for m in ([p.choice] if p.choice else []) + p.alternatives]
        self.annotate_history(shown, day)
        day_note = None
        if closed:
            day_note = (f"{day:%d.%m} ({closed}) większość sklepów jest zamknięta"
                        + (" – plan tylko dla Żabki." if stores else " – wybierz inny dzień."))
        app_savings = self._app_savings(items, candidates_by_item, blocked, layout, stores, regular, trip_value, max_stores)
        options = self._options(items, layouts, chosen, stores)
        recommendation = self._plan_text(items, plan, trips, not_on_promo, skipped, promo_total, savings, day,
                                         regular_known, trip_value, regular, my_stores_applied, app_savings, options)
        return CustomerBasketComparison(
            items_requested=items,
            day=day,
            day_note=day_note,
            plan=plan,
            trips=trips,
            not_on_promo=not_on_promo,
            skipped_stores=skipped,
            app_savings=app_savings,
            promo_total=promo_total,
            savings_vs_regular=savings,
            regular_known=regular_known,
            trip_value=trip_value,
            regular_stores=regular,
            my_stores_applied=my_stores_applied,
            my_stores_used=my_stores_used,
            store_summaries=store_summaries,
            promo_count=sum(p.status == "promo" for p in plan),
            regular_count=sum(p.choice is not None and p.status != "promo" for p in plan),
            options=options,
            store_status=store_status(self, day, settings),
            recommendation=(f"{day_note}\n\n" if day_note else "") + recommendation,
        )

    def _lay_out(self, items: List[BasketItemRequest], candidates: List[List[ProductDeal]],
                 blocked: Collection[StoreName], stores: List[StoreName], regular: List[StoreName],
                 trip_value: float, max_stores: Optional[int] = None) -> Tuple[Dict[str, Layout], str]:
        """Możliwe plany (jeden sklep, dwa sklepy, najtaniej) i klucz tego, który polecamy.

        Sklepy z `blocked`: bez cen z aplikacją, za to z cenami regularnymi.
        """
        # Wzorzec liczony raz na pozycję, wspólnie dla wszystkich sklepów
        pools = [apps.with_regular(deals, blocked)[0] for deals in candidates]
        references, grid = [], []
        for item, pool in zip(items, pools):
            # Niepotwierdzona cena nie wchodzi do planu: mówi o niej tylko status pozycji
            offers = [d for d in pool if not is_unconfirmed(d)]
            reference = self.pick_reference(offers, lambda d: self.applies(item, d))
            # Za mało sztuk na promocję: zostaje cena jednej sztuki, jeśli gazetka ją podaje
            singles = [single_version(d) for d in offers if min_quantity(d) > 1 and not self.applies(item, d)]
            offers = offers + [d for d in singles if d]
            if reference and item.quantity == 1 and item.unit is None and _bulk_dairy(reference):
                # Jeden "twaróg" to kostka 340 g za 6,19 zł, a nie kilogram za 19,99 zł, choć tylko on jest bez warunku
                reference = self.pick_reference([d for d in offers if self.applies(item, d) and not d.sold_by_weight
                                                 and 0.1 <= (deal_size(d)[1] or 0) <= 0.5]) or reference
            # Tabela: każda pozycja w każdym sklepie
            row = {store: self.match_in_store(item, store, offers, reference) for store in stores}
            references.append(reference)
            grid.append(row)

        costs = self._cost_of_sets(items, grid, stores)

        def layout(trip: float, limit: Optional[int] = None, gap_cost: float = 0.0) -> Layout:
            visited, cheapest = self._choose_stores(items, grid, stores, regular, trip, limit, gap_cost, costs)
            # Każda pozycja w najtańszym z odwiedzanych sklepów (przy tej samej cenie — w sklepie odwiedzanym i tak);
            # pozycja, której nie ma w żadnym z nich, trafia na listę "kup gdziekolwiek"
            assignment: Dict[int, StoreName] = {}
            for idx, row in enumerate(grid):
                here = [m for st, m in row.items() if m.found and st in visited]
                if here:
                    assignment[idx] = min(here, key=lambda m: (_grosze(m.calculated_price), m.store not in regular)).store
            return Layout(pools, references, grid, visited, cheapest, assignment)

        def shops(plan: Layout) -> Set[StoreName]:
            return set(plan.assignment.values())

        def price(plan: Layout) -> int:
            return sum(self._final_cost(item, row, plan.assignment.get(i))[0] for i, (item, row) in enumerate(zip(items, grid)))

        step = min(trip_value, MORE_STORES_MIN_SAVING)
        best = layout(trip_value)                       # najlepszy plan przy progu klienta
        size = len(shops(best))
        one, two = layout(trip_value, 1, GAP_COST), layout(step, 2, PAIR_GAP_COST)
        if price(one) - price(two) < _grosze(step):     # para z większą liczbą cen nic nie oszczędza: bierzemy najtańszą
            two = layout(step, 2)
        found = {"one": one, "two": two,
                 "cheapest": layout(step, max_stores) if max_stores and max_stores > 2 else best if size > 2 else layout(step)}
        keep = None
        if not max_stores and (regular or not size):    # sklepy odwiedzane i tak są w planie zawsze, także bez promocji
            keep = {0: "none", 1: "one", 2: "two"}.get(size, "cheapest")
            found[keep] = best

        # Bez powtórek: więcej sklepów to osobna możliwość tylko wtedy, gdy naprawdę coś oszczędza
        layouts: Dict[str, Layout] = {}
        for key, plan in found.items():
            if key == "cheapest" and len(shops(plan)) == 2 and "two" not in layouts:
                key = "two"
            previous = [p for k, p in layouts.items() if k != "none"]
            if key == keep or not previous or len(shops(plan)) > len(shops(previous[-1])) and price(previous[-1]) - price(plan) >= max(1, _grosze(step)):
                layouts[key] = plan
        if keep:
            return layouts, keep
        if max_stores:
            wanted = {1: ["one"], 2: ["one", "two"]}.get(max_stores, list(layouts))
            return layouts, [key for key in layouts if key in wanted][-1]

        def with_trips(plan: Layout) -> int:
            gaps = -len(plan.assignment)                 # różnica między planami: ile pozycji zostaje bez ceny
            return price(plan) + (len(shops(plan)) - 1) * _grosze(trip_value) + gaps * _grosze(COVER_VALUE)
        # Przy remisie (oszczędność równa progowi) plan z większą liczbą sklepów
        chosen = min(reversed(list(layouts)), key=lambda key: with_trips(layouts[key]))
        # Np. jeden sklep z trochę mniejszą liczbą cen, ale wyraźnie tańszy
        best = layout(trip_value, gap_cost=COVER_VALUE)
        if with_trips(best) < with_trips(layouts[chosen]) and 3 * len(best.assignment) >= 2 * len(layouts[chosen].assignment):
            key = {1: "one", 2: "two"}.get(len(shops(best)), "cheapest")
            layouts = {k: best if k == key else plan for k, plan in {**layouts, key: best}.items()}
            # Więcej sklepów to osobna możliwość tylko wtedy, gdy coś oszczędza
            layouts = {k: layouts[k] for k in ("none", "one", "two", "cheapest") if k in layouts and (
                k == key or len(shops(layouts[k])) < len(shops(best)) or price(best) - price(layouts[k]) >= max(1, _grosze(step)))}
            chosen = key
        return layouts, chosen

    def _options(self, items: List[BasketItemRequest], layouts: Dict[str, Layout], chosen: str,
                 stores: List[StoreName]) -> List[PlanOption]:
        """Porównanie możliwych planów na tych samych zakupach. Ceny, której nie ma w gazetce, nie zgadujemy."""
        layouts = {key: plan for key, plan in layouts.items() if plan.assignment}
        if not layouts:
            return []
        cheapest = min(reversed(list(layouts.values())),
                       key=lambda plan: sum(self._final_cost(item, row, plan.assignment.get(i))[0] for i, (item, row) in enumerate(zip(items, plan.grid))))
        most = max(sum(row[st].found for row in cheapest.grid) for st in stores)   # najwięcej pozycji w jednym sklepie
        out, previous = [], None
        for key, plan in layouts.items():
            shops = []
            for store in stores:
                bought = [i for i, st in plan.assignment.items() if st == store]
                if bought:
                    shops.append(OptionStore(store=store, items=len(bought),
                                             total=round(sum(plan.grid[i][store].calculated_price for i in bought), 2)))
            shops.sort(key=lambda s: (-s.items, s.total))
            extra, known = self._difference(items, plan, cheapest)
            if len(shops) == 1:
                where = store_locative(shops[0].store)
                covered = f"{len(plan.assignment)} z {len(items)}"
                note = (f"{where[:1].upper()}{where[1:]} są ceny {covered} pozycji, najwięcej ze wszystkich sklepów."
                        if len(plan.assignment) >= most else
                        f"{where[:1].upper()}{where[1:]} są ceny {covered} pozycji. Inny sklep ma ich {most}, ale wychodzi drożej.")
            else:
                saved, sure = self._difference(items, previous or plan, plan)
                more = len(plan.assignment) - len(previous.assignment) if previous else 0
                what = "Drugi sklep" if len(shops) == 2 else "Kolejne sklepy" if key == "cheapest" else "Sklepy"
                note = (f"{what} {'oszczędza' if len(shops) == 2 else 'oszczędzają'} {'' if sure else 'co najmniej '}{apps.money(saved / 100)}."
                        if previous and saved >= 100 else
                        f"{what} {'dokłada' if len(shops) == 2 else 'dokładają'} ceny {more} pozycji." if more > 0 else None)
            previous = plan
            whole = [self._final_cost(item, row, plan.assignment.get(i)) for i, (item, row) in enumerate(zip(items, plan.grid))]
            out.append(PlanOption(
                basket_total=round(sum(cost for cost, _ in whole) / 100, 2), estimated=not all(sure for _, sure in whole),
                compared=sum(any(m.found for m in row.values()) for row in plan.grid),
                note=note,
                key=key, stores=shops, total=round(sum(s.total for s in shops), 2), covered=len(plan.assignment),
                items_total=len(items), not_covered=[item.label for i, item in enumerate(items) if i not in plan.assignment],
                extra_cost=round(extra / 100, 2) if known else None, selected=key == chosen))
        return out

    def _difference(self, items: List[BasketItemRequest], plan: Layout, cheaper: Layout) -> Tuple[int, bool]:
        """(o ile groszy plan jest droższy, czy to pełna kwota). Liczą się te same zakupy: pozycja spoza planu
        kosztuje tyle, co najniższa znana cena regularna; gdy jej nie ma, pozycji nie doliczamy i kwota jest niepełna."""
        extra, known = 0, True
        for i, (item, row) in enumerate(zip(items, plan.grid)):
            (here, sure), (there, sure2) = (self._final_cost(item, row, p.assignment.get(i)) for p in (plan, cheaper))
            if sure and sure2:
                extra += here - there
            elif here != there:
                known = False
        return extra, known

    def _app_hint(self, item: BasketItemRequest, choice: Optional[StoreBasketMatch], only_app: List[ProductDeal],
                  reference: Optional[ProductDeal]) -> List[AppOffer]:
        """Najlepsza cena z aplikacją, której klient nie ma (albo za punkty), jeśli byłaby niższa niż w planie (najwyżej jedna)."""
        if not only_app:
            return []
        reference = reference or self.pick_reference(only_app, lambda d: self.applies(item, d))
        stores = [st for st in StoreName if any(d.store == st for d in only_app)]
        best, matches = None, []
        for st in stores:
            m = self.match_in_store(item, st, only_app, reference)
            matches += [m] if m.found else self._limited_matches(item, st, only_app, reference, choice)
        for m in matches:
            if choice:
                pays = choice.calculated_price
                if m.calculated_price > pays - apps.CENT:
                    continue
            else:   # bez promocji: klient zapłaciłby cenę regularną, jeśli gazetka ją podaje
                pays = self._usual_cost(item, m.matched_deal)
            if best is None or m.calculated_price < best[0].calculated_price:
                best = (m, pays)
        if best:
            return [apps.app_offer(best[0].matched_deal, best[0].calculated_price, best[1], rest=best[0].note
                                   if self._bill(item, best[0].matched_deal)[1] else None)]
        tip = self._bulk_tip(item, choice, only_app, reference, stores)
        return [apps.app_offer(tip.deal, per="/szt.")] if tip else []

    def _limited_matches(self, item: BasketItemRequest, store: StoreName, deals: List[ProductDeal],
                         reference: Optional[ProductDeal], choice: Optional[StoreBasketMatch]) -> List[StoreBasketMatch]:
        """Oferty z limitem mniejszym niż potrzeba: tyle, ile wolno, w promocji, a reszta w cenie z planu."""
        out = []
        for d in deals:
            limit = purchase_limit(d)
            if (d.store != store or not limit or limit < min_quantity(d) or not choice or not choice.packs or choice.packs <= limit
                    or self.packs_needed(item, d) != choice.packs or not are_comparable(choice.matched_deal, d)):
                continue
            each = choice.calculated_price / choice.packs
            out.append(StoreBasketMatch(store=store, requested_query=item.query, matched_deal=d, found=True, packs=choice.packs,
                                        calculated_price=round(limit * d.promo_price + (choice.packs - limit) * each, 2),
                                        note=f"reszta po {apps.money(each)}"))
        return out

    def _app_savings(self, items: List[BasketItemRequest], candidates: List[List[ProductDeal]],
                     blocked: Set[StoreName], layout: Layout, stores: List[StoreName], regular: List[StoreName],
                     trip_value: float, max_stores: Optional[int] = None) -> List[AppSaving]:
        """Ile taniej wyszedłby cały plan z aplikacją jednego ze sklepów: liczymy drugi plan i porównujemy oba.

        Pozycja bez promocji kosztuje tyle, co cena regularna; gdy jej nie znamy, pozycji nie liczymy (stąd "co najmniej").
        Pozycje, dla których drugi plan wybrał nieporównywalny produkt, też nie są oszczędnością.
        """
        out = []
        for store in stores:
            if store not in blocked or not any(d.store == store and d.needs_app and not d.needs_points
                                               for deals in candidates for d in deals):
                continue
            layouts, chosen = self._lay_out(items, candidates, blocked - {store}, stores, regular, trip_value, max_stores)
            other = layouts[chosen]
            saved, unknown = 0, False
            for idx, item in enumerate(items):
                now, then = layout.match(idx), other.match(idx)
                if any(m and is_unconfirmed(m.matched_deal) for m in (now, then)):
                    continue
                if now and then and not (item.unit in WEIGHT_UNITS or wants_pieces(item)
                                         or are_comparable(now.matched_deal, then.matched_deal)):
                    continue
                costs = [_grosze(m.calculated_price) if m else self._regular_cost(item, row)
                         for m, row in ((now, layout.grid[idx]), (then, other.grid[idx]))]
                if None not in costs:
                    saved += costs[0] - costs[1]
                elif then:
                    unknown = True
            if saved < _grosze(APP_SAVING_MIN):
                continue
            name, saving = apps.app_name(store), saved / 100
            text = f"Aplikacja {name} obniżyłaby ten plan o {'co najmniej ' if unknown else ''}{apps.money(saving)}."
            shops, before = set(other.assignment.values()), set(layout.assignment.values())
            if shops != before:
                text += f" Zakupy byłyby wtedy w: {', '.join(st.value for st in stores if st in shops)}."
            out.append(AppSaving(store=store, app=name, saving=saving, text=text))
        return sorted(out, key=lambda a: -a.saving)

    def _regular_cost(self, item: BasketItemRequest, row: Dict[StoreName, StoreBasketMatch]) -> Optional[int]:
        """Najniższa znana cena regularna pozycji w groszach (None, gdy żadna gazetka jej nie podaje)."""
        costs = [self._usual_cost(item, m.matched_deal, printed=True) for m in row.values() if m.found]
        return min((_grosze(c) for c in costs if c is not None), default=None)

    def _outside_cost(self, item: BasketItemRequest, row: Dict[StoreName, StoreBasketMatch]) -> Tuple[int, bool]:
        """(koszt pozycji kupionej bez promocji w groszach, czy znany z gazetki).

        Nieznany szacujemy z typowej obniżki; klient widzi wtedy "ok." (PlanOption.estimated, ItemPlan.outside_known).
        """
        known = self._regular_cost(item, row)
        if known is not None:
            return known, True
        promo = [_grosze(m.calculated_price) for m in row.values() if m.found]
        return (int(min(promo) / (1 - TYPICAL_DISCOUNT)), False) if promo else (0, True)

    def _final_cost(self, item: BasketItemRequest, row: Dict[StoreName, StoreBasketMatch],
                    store: Optional[StoreName]) -> Tuple[int, bool]:
        """(koszt pozycji w groszach, czy znany): w wybranym sklepie albo — bez promocji — po cenie regularnej."""
        return (_grosze(row[store].calculated_price), True) if store is not None else self._outside_cost(item, row)

    def _cost_of_sets(self, items: List[BasketItemRequest], grid: List[Dict[StoreName, StoreBasketMatch]],
                      stores: List[StoreName]) -> Tuple[List[int], List[int]]:
        """Dla każdego zestawu sklepów (bity numeru zestawu): koszt listy w groszach i liczba pozycji bez znanej tam ceny."""
        size = 1 << len(stores)
        totals, gaps = [0] * size, [0] * size
        for item, row in zip(items, grid):
            here = [_grosze(row[st].calculated_price) if row[st].found else None for st in stores]
            if all(p is None for p in here):
                continue
            outside = self._outside_cost(item, row)[0]
            lowest: List[Optional[int]] = [None] * size
            totals[0] += outside
            gaps[0] += 1
            for mask in range(1, size):
                top = mask.bit_length() - 1
                rest, price = lowest[mask ^ (1 << top)], here[top]
                low = rest if price is None else price if rest is None else min(rest, price)
                lowest[mask] = low
                totals[mask] += outside if low is None else low
                gaps[mask] += low is None
        return totals, gaps

    def _choose_stores(self, items: List[BasketItemRequest], grid: List[Dict[StoreName, StoreBasketMatch]],
                       stores: List[StoreName], regular: List[StoreName], trip_value: float,
                       max_stores: Optional[int] = None, gap_cost: float = 0.0,
                       costs: Optional[Tuple[List[int], List[int]]] = None):
        """Które sklepy odwiedzić: najtańszy zestaw, w którym każdy dodatkowy sklep kosztuje trip_value.

        Jedna wizyta jest "za darmo" (na zakupy i tak idziemy), a gdy klient ma sklepy odwiedzane
        i tak — darmowe są właśnie one. Pozycję bez promocji w odwiedzanych sklepach kupujemy po cenie
        regularnej (_outside_cost). max_stores: najwyżej tyle sklepów, licząc te odwiedzane i tak;
        gap_cost (zł): kara za każdą pozycję, której ceny te sklepy nie podają, choć znamy ją skądinąd.
        Sklepów jest kilka, więc sprawdzamy wszystkie zestawy — wynik nie zależy od kolejności.
        Zwraca (odwiedzane sklepy, najtańszy sklep dla każdej pozycji).
        """
        prices = [{st: _grosze(m.calculated_price) for st, m in row.items() if m.found} for row in grid]
        # Cena regularna nie jest powodem wizyty w sklepie, chyba że jest niższa od najtańszej promocji gdzie indziej
        worth = []
        for row, p in zip(grid, prices):
            promo = [p[st] for st in p if not is_ordinary(row[st].matched_deal)]
            worth.append({st: v for st, v in p.items()
                          if promo and (v < min(promo) or not is_ordinary(row[st].matched_deal))})
        cheapest = {i: min(p, key=lambda st: (p[st], st not in regular, stores.index(st)))
                    for i, p in enumerate(worth) if p}
        always = set() if max_stores else set(regular)
        if cheapest:
            useful = prices if max_stores else worth
            optional = {st for st in stores if st not in always and any(st in p for p in useful)}
        elif max_stores and len(regular) > max_stores:
            optional = {st for st in stores if st in regular}
        elif not regular:      # same zwykłe ceny (np. "moje sklepy" to tylko Lidl): jedna wizyta i tak jest za darmo
            optional = {st for st in stores if any(st in p for p in prices)}
        else:
            return set(regular), cheapest
        totals, gaps = costs or self._cost_of_sets(items, grid, stores)
        free = 0 if regular else 1
        trip = _grosze(trip_value)
        # Sklep dodajemy, gdy oszczędza co najmniej trip_value (stąd -1); przy progu 0 — gdy cokolwiek oszczędza
        per_store = trip * 1000 - 1 if trip > 0 else 1
        best = None
        for mask, total in enumerate(totals):
            in_set = {st for k, st in enumerate(stores) if mask >> k & 1}
            chosen = in_set - always
            if (not chosen <= optional or not always & set(stores) <= in_set or not (chosen or always)
                    or (max_stores and len(chosen) > max_stores)):
                continue
            # Przy remisie: najpierw wykorzystana darmowa wizyta (promocja zamiast "kup gdziekolwiek"),
            # potem mniej pozycji bez ceny, potem mniej sklepów
            visits = len(chosen - set(regular))
            key = (total * 1000 + max(0, visits - free) * per_store + gaps[mask] * _grosze(gap_cost) * 1000,
                   max(0, free - visits), gaps[mask], len(chosen), sorted(stores.index(st) for st in chosen))
            if best is None or key < best[0]:
                best = (key, in_set | always)
        return best[1] if best else set(), cheapest   # pusto: sklepy odwiedzane i tak nie mają teraz gazetek

    def _status(self, item: BasketItemRequest, choice: Optional[StoreBasketMatch], row: Dict[StoreName, StoreBasketMatch],
                candidates: List[ProductDeal], reference: Optional[ProductDeal],
                blocked: Collection[StoreName], limited: bool = False) -> Tuple[str, Optional[str]]:
        """(status pozycji, jedno zdanie dla kupującego) — patrz ItemPlan.status."""
        def price(m: StoreBasketMatch) -> str:
            return apps.money(m.calculated_price) + (f" za {m.amount}" if m.amount else "")

        def pieces(d: ProductDeal) -> str:
            return f"{min_quantity(d)} {'opak.' if (d.pack_count or 1) > 1 else 'szt.'}"

        if choice and not is_ordinary(choice.matched_deal):
            return "promo", UNCONFIRMED_NOTE if is_unconfirmed(choice.matched_deal) else self.limit_note(item, choice.matched_deal)
        usable, only_app = apps.split(candidates, blocked)
        found = sorted((m for m in row.values() if m.found), key=lambda m: (m.calculated_price, is_ordinary(m.matched_deal)))
        if not choice and any(not is_ordinary(m.matched_deal) for m in found):
            best = found[0]
            sure = "" if not is_unconfirmed(best.matched_deal) else " (cena niepotwierdzona)"
            what = "Najniższa zwykła cena" if is_ordinary(best.matched_deal) else "W promocji"
            why = "" if limited else ", ale dodatkowa wizyta się nie opłaca"   # przy "tylko jeden sklep" to wybór klienta
            return "not_worth", _sentence(f"{what} {store_locative(best.store)}: {price(best)}{sure}{why}")
        more = [d for d in usable if not is_ordinary(d) and min_quantity(d) > 1 and not self.applies(item, d)
                and not is_unconfirmed(d) and (reference is None or wants_pieces(item) or are_comparable(reference, d)
                                             or (choice and choice.matched_deal.id == d.id))]
        single = choice or next(iter(found), None)
        if single:   # promocja droższa od zwykłej ceny innego produktu niczego nie zmienia, a w innym sklepie to inny plan
            each = single.calculated_price / (single.packs or 1)
            more = [d for d in more if d.promo_price < each and (not choice or d.store == choice.store)]
        if more:
            d = min(more, key=lambda d: (price_per_unit(d), d.promo_price))
            now = f", a zwykła cena {store_locative(single.store)} to {price(single)}" if single and not choice else ""
            return "multi", _sentence(f"Promocja {store_locative(d.store)} dopiero od {pieces(d)}: po {apps.money(d.promo_price)}{now}")
        points = [d for d in only_app if d.needs_points and (reference is None or are_comparable(reference, d))
                  and (not choice or d.store == choice.store)]
        if points:
            return "points", f"Promocja {store_locative(points[0].store)} tylko za punkty z aplikacji {apps.app_name(points[0].store)}."
        if found:
            return "regular", None if choice else _sentence(f"Bez promocji. Zwykła cena {store_locative(single.store)}: {price(single)}")
        if only_app:
            d = min(only_app, key=price_per_unit)
            return "none", f"Promocja {store_locative(d.store)} tylko z aplikacją {apps.app_name(d.store)}."
        doubtful = [d for d in usable if is_unconfirmed(d)]
        if doubtful:
            d = min(doubtful, key=lambda d: (not self.applies(item, d), price_per_unit(d)))
            many = f" od {pieces(d)}" if not self.applies(item, d) and min_quantity(d) > 1 else ""
            return "none", f"{_upper(store_locative(d.store))} odczytaliśmy {apps.money(d.promo_price)}{many}, ale gazetka tego nie potwierdza. Sprawdź przy półce."
        return "none", None

    def _bulk_tip(self, item: BasketItemRequest, choice: Optional[StoreBasketMatch],
                  candidates: List[ProductDeal], reference: Optional[ProductDeal],
                  stores: List[StoreName]) -> Optional[BulkTip]:
        """Promocja "przy zakupie N szt.", jeśli sztuka wychodzi w niej wyraźnie taniej niż w planie."""
        if reference is None:
            return None
        if self.pieces(item) is not None:
            comparable = [d for d in candidates if wants_pieces(item) or are_comparable(reference, d)]
        else:
            # '2 l mleka': ta sama jednostka, a bez wybranej promocji także oferta bez podanej wielkości opakowania
            units = {"kg"} if item.unit in ("g", "kg") else {"l"}
            comparable = [d for d in candidates if not d.sold_by_weight
                          and deal_size(d)[0] in (units if choice else units | {"szt."})]
        def sensible(d: ProductDeal) -> bool:
            """Zamiast jednego piwa trzy, ale nie dziesięć: rachunek nie może urosnąć dużo bardziej niż oszczędność."""
            packs, n = self.packs_needed(item, d) or 1, min_quantity(d)
            limit = purchase_limit(d)
            if n > BULK_TIP_MAX_TIMES * packs or (limit and n > limit):
                return False
            now = choice.calculated_price if choice else d.regular_price and d.regular_price * packs
            return not now or d.promo_price * n <= BULK_TIP_MAX_COST * now

        bulk = [d for d in comparable if d.store in stores and not is_unconfirmed(d) and min_quantity(d) > 1
                and not self.applies(item, d) and sensible(d)]
        if not bulk:
            return None
        if choice is not None and choice.packs:
            each = choice.calculated_price / choice.packs    # bez wielkości opakowania porównujemy same ceny za sztukę
            bulk = [d for d in bulk if d.promo_price < each or not (_size_unknown(d) or _size_unknown(choice.matched_deal))]
        if not bulk:
            return None
        best = min(bulk, key=lambda d: (price_per_unit(d), d.promo_price))
        if choice is not None and price_per_unit(best) > (1 - BULK_TIP_MIN_GAIN) * price_per_unit(choice.matched_deal):
            return None
        n = min_quantity(best)
        return BulkTip(store=best.store, deal=best, quantity=n, total=round(best.promo_price * n, 2),
                       each=best.promo_price)

    @staticmethod
    def _other_products(candidates: List[ProductDeal], related: List[ProductDeal], choice: Optional[StoreBasketMatch],
                        reference: Optional[ProductDeal], limit: int = 5) -> List[str]:
        """Inne oferty pasujące do hasła — dla ogólnych haseł ('kurczak': filety, skrzydła, udka...).

        Najpierw produkty tej samej klasy co wybrany (porównywalne), potem reszta pasujących,
        na końcu tylko podobne (w podanej kolejności).
        """
        chosen = choice.matched_deal.name if choice else None
        seen, out = {chosen}, []
        ordered = sorted(candidates, key=lambda d: (reference is None or not are_comparable(reference, d),
                                                    price_per_unit(d)))
        for d in ordered + related:
            key = d.name
            if key in seen:
                continue
            seen.add(key)
            short = d.name if len(d.name) <= 48 else d.name[:46].rstrip(" ,") + "…"
            if d.sold_by_weight and d.unit_price:
                price = f"{d.unit_price:.2f} zł/kg"
            elif d.unit in ("kg", "l") and d.unit_price and abs(d.unit_price - d.promo_price) > 0.01:
                price = f"{d.promo_price:.2f} zł, {d.unit_price:.2f} zł/{d.unit}"
            else:
                price = f"{d.promo_price:.2f} zł"
            out.append(f"{short} ({d.store.value} {price.replace('.', ',')})")
            if len(out) == limit:
                break
        return out

    def _usual_cost(self, item: BasketItemRequest, deal: ProductDeal, printed: bool = False) -> Optional[float]:
        """Ile ta sama ilość kosztuje bez promocji (None, gdy gazetka nie podaje zwykłej ceny).

        printed: tyle klient zapłaci bez promocji, czyli cena regularna. Oszczędność liczymy ostrożniej,
        od niższej z dwóch: regularnej i najniższej z 30 dni.
        """
        if is_ordinary(deal):
            return self.price_for_quantity(item, deal)
        usual = printed and deal.regular_price or normal_price(deal)
        if not usual or not deal.promo_price:
            return None
        amount, _, promo, _ = self._bill(item, deal)
        return amount * promo * usual / deal.promo_price

    def _saving(self, item: BasketItemRequest, m: StoreBasketMatch) -> float:
        """Ile promocja naprawdę oszczędza (0, gdy to zwykła cena, cena niepotwierdzona albo nie wiadomo)."""
        d = m.matched_deal
        if not m.found or not d or is_ordinary(d) or is_unconfirmed(d):
            return 0.0
        return max(0.0, (self._usual_cost(item, d) or 0.0) - m.calculated_price)

    @staticmethod
    def skip_reason(extra: float, trip_value: Optional[float] = None) -> str:
        if extra < 0.005:
            return "ta sama cena jest w sklepie z planu"
        if trip_value is not None and extra >= trip_value:
            return f"tam taniej o {extra:.2f} zł, ale to kolejny sklep"
        limit = f" (Twój próg: {trip_value:.2f} zł)" if trip_value is not None else ""
        return f"tam taniej tylko o {extra:.2f} zł{limit}"

    @staticmethod
    def _tips_text(plan) -> List[str]:
        out = [f"Nie znamy „{p.item.query}” – pokazujemy „{p.corrected_query}”." for p in plan if p.corrected_query]
        for p in plan:
            for g in p.group_offers[:3]:
                cond = f" ({g.conditions})" if g.conditions else ""
                out.append(f"Promocja na grupę: {p.item.label} – {g.store.value}: {g.title}, {g.mechanic}{cond}.")
        for p in plan:
            if p.preference_note:
                others = f" Inne warianty: {'; '.join(p.other_products[:3])}." if p.other_products else ""
                out.append(f"{p.item.query}: {p.preference_note}.{others}")
        for p in plan:
            out += [f"{p.item.label}: {a.text}." for a in p.app_offers]
            if p.bulk_tip:
                t = p.bulk_tip
                out.append(f"Opłaca się kupić więcej: {p.item.label} – {t.quantity} {'opak.' if (t.deal.pack_count or 1) > 1 else 'szt.'} w {t.store.value} po "
                           f"{t.each:.2f} zł ({t.deal.name}, razem {t.total:.2f} zł).")
        return out

    @staticmethod
    def option_text(option: PlanOption) -> str:
        """'Jeden sklep (Dino): całe zakupy 80,10 zł, z tego w planie 8 z 10 pozycji za 62,10 zł, o 8,20 zł drożej niż najtaniej.'"""
        count = len(option.stores)
        name = {1: "Jeden sklep", 2: "Dwa sklepy"}.get(count, f"{count} {'sklepy' if count < 5 else 'sklepów'}")
        if count > 2 and not (option.extra_cost or 0) >= 0.005:
            name = f"Najtaniej, {name}"
        about = "ok. " if option.estimated else ""
        text = (f"{name} ({', '.join(s.store.value for s in option.stores)}): całe zakupy {about}{apps.money(option.basket_total)}, "
                f"z tego w planie {option.covered} z {option.items_total} pozycji za {apps.money(option.total)}")
        if option.extra_cost is None:
            return text + "."
        return text + (f", o {apps.money(option.extra_cost)} drożej niż najtaniej." if option.extra_cost >= 0.005 else ", najtaniej.")

    @staticmethod
    def item_notes(plan: List[ItemPlan], skipped: List[SkippedStore] = ()) -> List[str]:
        """Zdania o pozycjach, które bez nich byłyby niejasne; o pominiętym sklepie mówimy tylko raz."""
        told = {label for sk in skipped if sk.known and sk.extra_cost >= 0.005 for label in sk.items}
        return [f"{p.item.label}: {p.status_note}" for p in plan
                if p.status_note and not p.bulk_tip and not (p.status == "not_worth" and p.item.label in told)]

    @classmethod
    def _plan_text(cls, items, plan, trips, not_on_promo, skipped, promo_total, savings,
                   day: Optional[date] = None, regular_known: Optional[int] = None,
                   trip_value: Optional[float] = None, regular: Optional[List[StoreName]] = None,
                   my_stores_applied: bool = False, app_savings: Collection[AppSaving] = (),
                   options: Collection[PlanOption] = ()) -> str:
        when = f" na {day_label(day)}" if day else ""
        where = f"kup przy okazji w: {', '.join(s.value for s in regular)}" if regular else "kup gdziekolwiek"
        worth = [sk for sk in skipped if sk.extra_cost >= 0.005]
        skip_lines = [f"Pomijamy sklep {sk.store.value}: {', '.join(sk.items)} – {cls.skip_reason(sk.extra_cost, trip_value)}, "
                      f"nie warto iść do dodatkowego sklepu." for sk in worth]
        tips = cls.item_notes(plan, skipped) + cls._tips_text(plan) + [a.text for a in app_savings]
        others = [cls.option_text(o) for o in options if not o.selected]
        if others:
            tips = ["Inne możliwości:"] + [f"• {line}" for line in others] + tips
        if not trips and skipped:
            return "\n".join([f"Promocje z listy{when} nie są warte osobnej wizyty — {where}: {', '.join(not_on_promo)}."]
                             + skip_lines + tips)
        if not trips and any(p.status != "none" for p in plan):
            return "\n".join([f"Żadnej pozycji z listy nie kupisz{when} w promocji przy tej ilości — {where}: {', '.join(not_on_promo)}."]
                             + tips)
        if not trips:
            mine = " Twoich sklepów (zmień: python -m cli.main sklepy)" if my_stores_applied else ""
            return "\n".join([f"Żadnej pozycji z listy nie ma{when} w promocji w gazetkach{mine} — kup je tam, gdzie zwykle."]
                             + tips)
        on_promo = sum(plan[i].status == "promo" for t in trips for i in t.item_indexes)
        at_regular = sum(len(t.item_indexes) for t in trips) - on_promo
        saved = ""
        if savings >= 0.5:
            saved = f", ok. {savings:.2f} zł taniej niż normalnie"
            if regular_known is not None and regular_known < on_promo:
                saved += f" (policzone dla {regular_known} z {on_promo} – gazetka nie zawsze podaje cenę regularną)"
        parts = [f"**Plan zakupów{when}** ({on_promo} z {len(items)} pozycji w promocji, "
                 f"{f'{at_regular} po cenie regularnej, ' if at_regular else ''}"
                 f"razem **{promo_total:.2f} zł**{saved}):"]
        for t in trips:
            lines = []
            for i in t.item_indexes:
                m = plan[i].choice
                cond = f" ({m.matched_deal.conditions})" if m.matched_deal.conditions else ""
                amount = f" za {m.amount}" if m.amount else ""
                note = f" [{m.amount_note}]" if m.amount_note else ""
                lines.append(f"{items[i].label} – {m.matched_deal.name} {m.calculated_price:.2f} zł{amount}{cond}{note}")
            parts.append(f"\n**{t.store.value}** – {t.total:.2f} zł\n" + "\n".join(f"• {l}" for l in lines))
        nowhere = [p.item.label for p in plan if p.choice is None and p.status == "none"]
        elsewhere = [p.item.label for p in plan if p.choice is None and p.status != "none"]
        if nowhere:
            parts.append(f"\nBez promocji w gazetkach ({where}): {', '.join(nowhere)}.")
        if elsewhere:
            parts.append(f"\nPoza tym planem ({where}): {', '.join(elsewhere)}.")
        last_day = [items[i].label for t in trips for i in t.item_indexes
                    if day and plan[i].choice.matched_deal.valid_to == day]
        if last_day:
            parts.append(f"Ostatni dzień promocji ({day:%d.%m}): {', '.join(last_day)} – później cena może być wyższa.")
        parts.extend(tips)
        parts.extend(skip_lines)   # przy remisie (ta sama cena) nie ma czego tłumaczyć
        return "\n".join(parts)

    def answer_customer_prompt(self, prompt: str, day: Optional[date] = None) -> str:
        """Główny punkt wejściowy agenta: przyjmuje dowolny prompt klienta i odpowiada."""
        items = self.parse_customer_query_to_items(prompt)
        
        if not items:
            return "Nie rozpoznałem produktów w Twoim zapytaniu. Podaj np.: 'masło, jaja, kawa ziarnista i filet z kurczaka'."

        # Jeśli zapytanie dotyczy pojedynczego produktu (np. "ile kosztuje masło")
        if len(items) == 1 and items[0].quantity == 1.0:
            item = items[0]
            deals, only_app = self.search_with_apps(item.search_text, day=day)
            app_lines = [f"📱 {apps.app_offer(d).text} – {d.name}" for d in only_app]
            corrected = self.correction(item.search_text)
            exact, _ = self.same_kind(corrected or item.search_text, deals)
            if not deals:
                return "\n".join([f"Niestety nie znalazłem żadnych aktualnych promocji na produkt: **{item.label}**."] + app_lines)

            lines = [f"🔍 **Aktualne promocje na: {item.label.capitalize() if not item.preference else item.label}**\n"]
            if corrected:
                lines.append(f"Nie znamy „{item.query}” – pokazujemy „{corrected}”.")
            if not exact:
                lines.append("Dokładnie tego nie ma w promocji. Inne warianty i podobne produkty:")
            for d in deals:
                meta = STORE_METADATA.get(d.store)
                emoji = meta.logo_emoji if meta else "🏪"
                reg_info = f" (zamiast {d.regular_price:.2f} zł, -{d.discount_percent:.0f}%)" if d.regular_price else ""
                cond_info = f" | ⚠️ *{d.conditions}*" if d.conditions else ""
                lines.append(f"{emoji} **{d.store.value}**: **{d.promo_price:.2f} zł**{reg_info} – {d.name}{cond_info}")
                lines += [f"   📱 {a.text}" for a in d.app_offers]
            lines += app_lines

            # Wybór najtańszego (podobne produkty to nie "najtaniej")
            if not exact:
                return "\n".join(lines)
            cheapest = deals[0]
            lines.append(f"\n🏆 **Najtaniej:** **{cheapest.store.value}** ({cheapest.promo_price:.2f} zł)")
            return "\n".join(lines)

        # Jeśli to koszyk wielu produktów
        comparison = self.compare_basket(items, day=day)
        return comparison.recommendation
