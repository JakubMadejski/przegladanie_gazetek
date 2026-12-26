"""„Najlepsze w tym tygodniu”: oferty warte kupienia teraz — tylko takie, których obniżkę da się sprawdzić.

Gazetki czyta OCR, więc wielki rabat to częściej pomyłka niż okazja. Oferta trafia na listę, gdy:
  * cena regularna stoi w opisie tej właśnie oferty (z etykietą „cena regularna”, „najniższa cena z 30 dni”…)
    i zgadza się z wydrukowanym procentem obniżki, albo historia cen pokazuje, że wcześniej było drożej;
  * warunek ceny („przy zakupie 2 szt.”, aplikacja) zgadza się z opisem;
  * ani ten sam sklep niedawno, ani inny sklep klienta teraz nie ma tego samego produktu taniej.
Wszystko, co nie przejdzie, po prostu pomijamy: lepiej nie pokazać okazji niż pokazać fałszywą.
"""
import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Dict, List, Optional, Set, Tuple

from pydantic import BaseModel, Field

from agent import apps
from agent.deal_hunter import (DealHunterAgent, are_comparable, available_on, deal_size, min_quantity, needs_app,
                               open_stores, price_per_unit)
from agent.price_history import price_note
from db.database import history_key
from extractor.normalizer import same_word, strip_accents
from extractor.taxonomy import classify, kind_label
from models import BasketItemRequest, ProductDeal, StoreName, condition_kind

MIN_DISCOUNT = 15.0          # mniejsza obniżka to nie okazja…
MIN_DISCOUNT_WANTED = 10.0   # …chyba że to produkt z listy klienta
MAX_DISCOUNT = 70.0          # większa to prawie zawsze źle odczytana cena
STRONG_DISCOUNT = 50.0       # od tylu procent wymagamy drugiego potwierdzenia
MAX_REGULAR_RATIO = 2.2      # cena regularna ponad tyle razy wyższa niż ten sam produkt gdzie indziej — błąd odczytu
MAX_STRUCK_FRESH = 62.0      # mięso i warzywa bywają o ponad połowę tańsze (podudzia 5,99 zamiast 12,49)
UNLABELLED = {StoreName.DINO, StoreName.STOKROTKA}      # przekreślona cena bez podpisu
RECENT_DAYS = 30             # „niedawno było taniej” — jak w przepisach o najniższej cenie z 30 dni

NEVER = {"alkohol"}
# Nie każdy ma psa albo niemowlę, a szklanki i zabawki to nie zakupy na tydzień: tylko gdy są na liście klienta
ONLY_WANTED = {"dom", "dziecko", "zwierzeta"}
BASICS = {"mieso", "nabial", "jaja", "pieczywo", "owoce_warzywa", "sypkie", "tluszcze", "kawa_herbata", "ryby", "wedliny"}
# Tu marka nic nie zmienia: banany to banany
FRESH = {"mieso", "owoce_warzywa", "jaja", "ryby"}
# Najpierw jedzenie: płyn do paneli z dużą obniżką to nie jest okazja, od której zaczyna się zakupy
HOUSEHOLD = {"chemia", "kosmetyki"}
# Co kupuje prawie każdy i prawie co tydzień
EVERYDAY_RE = re.compile(r"\b(?:mlek|masl|jaj|chleb|bulk|ser\b|twarog|jogurt|smietan|kurcz|schab|karkow|mielon|szynk|kielbas|parow|ziemniak|pomidor|jabl|banan|"
                         r"mandaryn|pomarancz|cebul|marchew|ogor|papryk|makaron|ryz\b|mak[ai]\b|cukier|olej|kaw[ay]|herbat|wod[ay]|sok\b|"
                         r"papier\w* toalet|proszek do pran|plyn do (?:mycia )?naczyn)")
NICHE_RE = re.compile(r"w proszku|ekologiczn|zelatyn|\bbio\b|bezglut|paneli|protez")

_PRICE = r"(\d{1,3})\s?[.,]\s?(\d{2})(?!\d)"
_LABEL_RE = re.compile(r"najni\w*\s*cen|przed (?:pier|ob)|re[gq]u\w+|poza (?:zestaw|promoc)|zastosowania obni")
_LOWEST_RE = re.compile(r"najni\w*\s*cen.{0,90}?" + _PRICE)
_PERCENT_RE = re.compile(r"(\d{1,2})\s*%\s*tani|obnizk\w*(?: w zestawie)?:?\s*-\s*(\d{1,2})\s*%")
_SET_SIZE_RE = re.compile(r"przy zakup\w*\s*(\d{1,2})(?!\d|\s*[.,]\s*\d)")
_STOP = {"szt", "opak", "rozne", "rodzaje", "wszystkie", "lub", "oraz", "mix", "wybrane", "luz", "waga", "wage",
         "but", "bzzw", "puszka", "promocja"}


class SameProduct(BaseModel):
    """Ten sam produkt w innym smaku, opakowaniu albo sklepie."""
    store: StoreName
    name: str
    price_label: str


class BestOffer(BaseModel):
    deal: ProductDeal
    name: str = Field(description="Nazwa do pokazania (z marką, gdy jest tylko w opisie)")
    kind: str = Field(description="Etykieta rodzaju, np. „Nabiał”")
    price_label: str = Field(description="„19,99 zł” albo „19,99 zł/kg”")
    regular_label: str = Field(description="Cena, z którą porównujemy")
    discount: int = Field(description="Obniżka w procentach względem regular_label")
    reasons: List[str] = Field(description="Dlaczego warto, np. ['z Twojej listy', '−45%', 'ostatni dzień']")
    wanted: Optional[str] = Field(default=None, description="Hasło z obserwowanych albo z zapisanej listy")
    last_day: bool = False
    list_text: str = Field(default="", description="Pozycja do dopisania na listę zakupów, np. „2x Pasta do zębów Sensodyne”")
    also: List[SameProduct] = Field(default_factory=list)


@dataclass
class Proof:
    """Na czym opiera się obniżka."""
    baseline: float
    discount: float
    reasons: List[str] = field(default_factory=list)


def money(value: float) -> str:
    return f"{value:.2f} zł".replace(".", ",")


def _norm(text: Optional[str]) -> str:
    return " ".join(strip_accents(text or "").lower().replace("ł", "l").split())


def _prices(match_groups) -> float:
    return int(match_groups[-2]) + int(match_groups[-1]) / 100


def _printed(text: str, price: float) -> int:
    zl, gr = f"{price:.2f}".split(".")
    return len(re.findall(rf"(?<![\d.,]){zl}\s?[.,]\s?{gr}(?!\d)", text))


def _discount(price: float, baseline: float) -> float:
    return (1 - price / baseline) * 100


def condition_confirmed(deal: ProductDeal) -> bool:
    """Czy liczba sztuk i aplikacja z warunków oferty zgadzają się z jej opisem w gazetce."""
    text, cond, n = _norm(deal.raw_text), _norm(deal.conditions), min_quantity(deal)
    if "gratis" in cond or "drugi" in cond:
        return True
    if n > 1:   # „PRZY ZAKUPIE 7,50 zł 2 SZT.” odczytane jako „przy zakupie 7 szt.”
        return re.search(rf"(?<![\d.,]){n}\s*(?:-?\s*pak|s[zu]|opak|kpl)", text) is not None
    if "poza zestaw" in text or any(int(x) > 1 for x in _SET_SIZE_RE.findall(text)):
        return False
    # „100 g - 1,07 zł lub 1,50 zł”: cena zależy od karty, a w warunkach jej nie ma
    return needs_app(deal) or not re.search(r"\d\s*z\w?\s+lub\s+\d|aplikacj|polokart", text)


def unit_price_agrees(deal: ProductDeal) -> bool:
    """Czy cena × gramatura daje cenę za kg/l z opisu: „4,30 zł”, a obok „150 g; 32,00 zł/kg” to źle odczytane 4,80."""
    unit, size = deal_size(deal)
    if unit not in ("kg", "l") or not size:
        return True
    text = _norm(deal.raw_text)
    printed = [_prices(g) for g in re.findall(_PRICE + rf"\s*z?\w?\s*/\s*{unit}\b", text)]
    printed += [_prices(g) * 10 for g in re.findall(r"\b100 (?:g|ml)\s*-\s*" + _PRICE, text)]
    if deal.regular_price:   # „cena regularna: 21,99 zł/kg” nie mówi nic o cenie w promocji
        printed = [p for p in printed if p < 0.97 * deal.regular_price / size]
    return not printed or any(abs(deal.promo_price / size / p - 1) < 0.04 for p in printed if p)


def full_name(deal: ProductDeal) -> str:
    """Nazwa z marką z początku opisu: „KAWA MIELONA” → „KAWA MIELONA JACOBS KRÖNUNG”."""
    raw, name = " ".join((deal.raw_text or "").split()), " ".join(deal.name.split())
    if raw.startswith(name + " "):
        m = re.match(r"([^\W\d_][^\d;:,.*•/()%]{2,40}?)\s+\d+(?:,\d+)?(?:-\d+)? ?(?:g|kg|ml|l)\s*;", raw[len(name) + 1:])
        if m:
            return f"{name} {m.group(1)}"
    return name


def list_text(deal: ProductDeal, name: str) -> str:
    """Pozycja listy zakupów, z której plan znajdzie tę ofertę.

    Przecinki, „i” oraz „oraz” dzielą listę na pozycje, więc znikają z nazwy; cena „przy zakupie 2 szt.”
    obowiązuje dopiero od dwóch sztuk, więc tyle dopisujemy.
    """
    words = re.sub(r",(?!\d)|(?<!\d),|;|\s(?:i|oraz)(?=\s)", " ", name, flags=re.I).split()
    while len(" ".join(words)) > 100:   # serwer przyjmuje pozycje do 120 znaków
        words.pop()
    n = min_quantity(deal)
    return (f"{n}x " if n > 1 else "") + " ".join(words)


def printed_proof(deal: ProductDeal) -> Optional[Proof]:
    """Obniżka potwierdzona drukiem przy ofercie: cena regularna z etykietą, a jeśli jest — także procent."""
    text, price, regular = _norm(deal.raw_text), deal.promo_price, deal.regular_price
    if not regular or regular <= price or not _LABEL_RE.search(text) or not _printed(text, regular):
        return None
    percents = [int(a or b) for a, b in _PERCENT_RE.findall(text)]
    if "drugi" in _norm(deal.conditions):   # „drugi 52% taniej” to 26% na sztuce
        percents = [p / 2 for p in percents]
    exact = _discount(price, regular)
    matches = any(abs(p - exact) <= 1.5 for p in percents)
    if percents and not matches:
        return None
    lowest = [_prices(m.groups()) for m in _LOWEST_RE.finditer(text)]
    if any(v <= price + 0.005 for v in lowest):
        return None   # w ostatnich 30 dniach było tak samo tanio albo taniej
    baseline = min([regular] + lowest)
    discount = _discount(price, baseline)
    if discount > MAX_DISCOUNT or (discount >= STRONG_DISCOUNT and not matches and _printed(text, regular) < 2):
        return None
    reasons = [f"−{int(discount)}%"]
    if lowest:
        reasons.append("taniej niż przez ostatnie 30 dni")
    return Proof(baseline, discount, reasons)


def struck_proof(deal: ProductDeal, kind: str, page: List[ProductDeal]) -> Optional[Proof]:
    """Obniżka względem ceny przekreślonej, przy której gazetka nie drukuje podpisu (Dino, świeże towary w Stokrotce).

    Ostrożniej niż przy podpisanej: bez liczby, która jest też ceną sąsiada z tej samej strony, i bez podejrzanie dużych obniżek.
    """
    regular, price = deal.regular_price, deal.promo_price
    if not regular or deal.store not in UNLABELLED or _LABEL_RE.search(_norm(deal.raw_text)):
        return None
    if deal.store == StoreName.STOKROTKA and any(o.id != deal.id and abs(regular - o.promo_price) < 0.005 for o in page):
        return None
    baseline = min(regular, deal.low_30 or regular)
    discount = _discount(price, baseline)
    if discount > (MAX_STRUCK_FRESH if kind in FRESH else STRONG_DISCOUNT):
        return None
    return Proof(baseline, discount, [f"−{int(discount)}%"] + (["taniej niż przez ostatnie 30 dni"] if deal.low_30 else []))


def _same_terms(deal: ProductDeal, entry: dict) -> bool:
    """Czy wpis historii to ta sama cena „od ilu sztuk”, z aplikacją lub bez, i to samo opakowanie."""
    then = deal.model_copy(update={"conditions": entry["conditions"]})
    if condition_kind(entry["conditions"]) != condition_kind(deal.conditions) or min_quantity(then) != min_quantity(deal):
        return False
    if deal.unit_price and entry["unit_price"]:
        return abs((deal.unit_price / entry["unit_price"]) / (deal.promo_price / entry["promo_price"]) - 1) < 0.1
    return True


def history_proof(deal: ProductDeal, entries: List[dict], day: date) -> Tuple[bool, Optional[Proof]]:
    """(czy historia nie przeczy okazji, obniżka względem najniższej z poprzednich cen)."""
    price, start = deal.promo_price, deal.valid_from or day
    entries = [e for e in entries if _same_terms(deal, e)]
    if any(e["valid_from"] and e["valid_from"] > day and e["promo_price"] < price - 0.005 for e in entries):
        return False, None   # za chwilę będzie taniej
    past = [e for e in entries if e["valid_to"] and start - timedelta(days=RECENT_DAYS) <= e["valid_to"] < start]
    if not past:
        return True, None
    low, high = min(e["promo_price"] for e in past), max(e["promo_price"] for e in past)
    if low < price * 0.97 or (deal.regular_price and deal.regular_price > MAX_REGULAR_RATIO * high):
        return False, None
    discount = _discount(price, low)
    if not MIN_DISCOUNT_WANTED <= discount < STRONG_DISCOUNT:
        return True, None
    return True, Proof(low, discount, [f"−{int(discount)}% od poprzedniej gazetki"])


def _brandless(name: str) -> bool:
    """Nazwa bez marki ("Napój gazowany 2 l", "Czekolada 220 g"): dalej nie ma żadnego słowa z wielkiej litery.

    W kolejnej gazetce pod taką nazwą bywa zupełnie inny produkt, więc jej poprzednia cena niczego nie dowodzi.
    """
    return not any(w[0].isupper() for w in re.findall(r"[^\W\d_]{2,}", name)[1:])


def name_words(name: str) -> Set[str]:
    """Słowa, po których poznajemy ten sam produkt (bez gramatur, procentów i „różne rodzaje”)."""
    return {w for w in re.findall(r"[^\W\d_]{3,}", _norm(name)) if w not in _STOP}


def _similarity(a: Set[str], b: Set[str]) -> float:
    if len(a) == len(b) == 1 and same_word(*a, *b):
        return 1.0                       # "Cytryny 1 kg" i "Cytryna"
    return len(a & b) / len(a | b) if len(a & b) >= 2 else 0.0


def _unit_suffix(deal: ProductDeal) -> str:
    """„/kg”, gdy cena z gazetki jest za kilogram („cena regularna: 33,99 zł/kg”)."""
    if deal.sold_by_weight and deal.unit_price and abs(deal.unit_price - deal.promo_price) < 0.005:
        return "/kg"
    if not deal.regular_price:
        return ""
    zl, gr = f"{deal.regular_price:.2f}".split(".")
    m = re.search(rf"{zl}\s?[.,]\s?{gr}\s*z\w?\s*/\s*(kg|100 g)", _norm(deal.raw_text))
    return f"/{m.group(1)}" if m else ""


def wanted_deals(agent: DealHunterAgent, day: date) -> Dict[str, str]:
    """{id oferty: hasło} dla obserwowanych (w limicie ceny) i pozycji zapisanych list."""
    out: Dict[str, str] = {}
    for watch in agent.db.list_watches():
        for d in agent.find_candidates(BasketItemRequest(query=watch.query), day):
            if watch.max_price is None or agent.watch_price(d) <= watch.max_price + 1e-9:
                out.setdefault(d.id, watch.query)
    seen = set()
    for saved in agent.db.list_saved_lists():
        for item in agent.parse_customer_query_to_items(saved["text"]):
            if item.search_text not in seen:
                seen.add(item.search_text)
                for d in agent.find_candidates(item, day):
                    out.setdefault(d.id, item.query)
    return out


def _score(deal: ProductDeal, proof: Proof, kind: str) -> float:
    """Procent obniżki, trochę za oszczędność w złotych i podstawowe produkty, mniej za haczyki."""
    saving = proof.baseline - deal.promo_price
    score = proof.discount + 5 * math.log2(1 + saving) + (8 if kind in BASICS else -8 if kind == "slodycze" or kind in HOUSEHOLD else 0)
    name = _norm(deal.name)
    score += -12 if NICHE_RE.search(name) else 6 if EVERYDAY_RE.search(name) else 0
    return score - min(16, 4 * (min_quantity(deal) - 1)) - (4 if needs_app(deal) else 0)


def best_deals(agent: DealHunterAgent, day: Optional[date] = None, limit: int = 20) -> List[BestOffer]:
    """Okazje na dany dzień (domyślnie: najbliższy dzień zakupów) ze sklepów klienta, najlepsze na początku."""
    settings = agent.db.get_settings()
    day = day or agent.default_day(settings=settings)[0]
    mine = set(open_stores(agent.my_stores(settings), day))
    # Cena z aplikacją, której klient nie ma, albo za punkty nie jest dla niego okazją ani tańszą ofertą gdzie indziej
    everything = [d for d in agent.db.get_all_deals(limit=100_000)
                  if d.is_promo and not apps.is_blocked(d, settings.no_app_stores)]
    today = [d for d in everything if d.store in mine and available_on(d, day)]
    wanted = wanted_deals(agent, day)
    history = agent.db.price_history(today)

    # Do porównań z innymi sklepami bierzemy wszystkie oferty z bazy, także z innych dni
    by_kind: Dict[str, List[Tuple[ProductDeal, Set[str]]]] = {}
    for d in everything:
        by_kind.setdefault(classify(d.name) or "", []).append((d, name_words(full_name(d))))

    by_page: Dict[tuple, List[ProductDeal]] = {}
    for d in everything:
        by_page.setdefault((d.leaflet_id, d.page_number), []).append(d)

    found = []
    for d in today:
        kind, is_wanted = classify(d.name), d.id in wanted
        if not kind or kind in NEVER or (kind in ONLY_WANTED and not is_wanted) or not name_words(d.name):
            continue   # bez rozpoznanego rodzaju to często śmieć z OCR („/ 1 opak”)
        if d.unconfirmed or not condition_confirmed(d) or not unit_price_agrees(d):
            continue
        entries = history.get((d.store.value, history_key(d.name)), [])
        plausible, from_history = history_proof(d, entries, day)
        printed = printed_proof(d) or struck_proof(d, kind, by_page[d.leaflet_id, d.page_number])
        proof = printed or (from_history if not d.regular_price and (kind in FRESH or not _brandless(full_name(d))) else None)
        if not plausible or not proof or proof.discount < (MIN_DISCOUNT_WANTED if is_wanted else MIN_DISCOUNT):
            continue
        if not _holds_against_others(d, proof, by_kind[kind], mine, day):
            continue
        note = price_note(d, entries, day, condition_kind)
        if note and note.startswith("najniższa"):
            proof.reasons.append(note)
        found.append((d, proof, kind))

    offers = [_group(group, wanted, day) for group in _same_products(found)]
    return _in_order(offers, limit)


def _holds_against_others(deal: ProductDeal, proof: Proof, others, mine: Set[StoreName], day: date) -> bool:
    """Ten sam produkt w innych sklepach: cena regularna nie może być oderwana od ich cen, a nasza ma być najniższa."""
    words, unit = name_words(full_name(deal)), price_per_unit(deal)
    for other, other_words in others:
        if other.store == deal.store or _similarity(words, other_words) < 0.66 or not are_comparable(deal, other):
            continue
        ratio = price_per_unit(other) / unit   # ile razy drożej (za kg/l/szt.) jest tam
        if proof.baseline / deal.promo_price > MAX_REGULAR_RATIO * ratio or ratio > 1 / (1 - MAX_DISCOUNT / 100):
            return False
        if ratio < 0.97 and other.store in mine and available_on(other, day) and not (
                needs_app(other) and not needs_app(deal)) and min_quantity(other) <= min_quantity(deal):
            return False
    return True


def _same_products(found) -> List[list]:
    """Łączy smaki i opakowania tego samego produktu oraz ten sam produkt w różnych sklepach."""
    found = sorted(found, key=lambda f: -_score(*f))
    groups: List[list] = []
    for item in found:
        d, proof, kind = item
        words = name_words(full_name(d))
        for group in groups:
            first, first_proof, first_kind = group[0]
            if kind != first_kind:
                continue
            similar = _similarity(words, name_words(full_name(first)))
            same_price = (d.store == first.store and abs(d.promo_price - first.promo_price) < 0.005
                          and abs(proof.baseline - first_proof.baseline) < 0.005)
            if similar == 1 or (same_price and similar >= 0.4) or (similar >= 0.66 and are_comparable(d, first)):
                group.append(item)
                break
        else:
            groups.append([item])
    return groups


def _group(group: list, wanted: Dict[str, str], day: date) -> Tuple[float, BestOffer]:
    group = sorted(group, key=lambda g: (g[0].id not in wanted, -_score(*g)))
    deal, proof, kind = group[0]
    suffix, last = _unit_suffix(deal), deal.valid_to == day
    reasons = (["z Twojej listy"] if deal.id in wanted else []) + proof.reasons + (["ostatni dzień"] if last else [])
    offer = BestOffer(
        deal=deal, name=full_name(deal), kind=kind_label(kind), price_label=money(deal.promo_price) + suffix,
        regular_label=money(proof.baseline) + suffix, discount=int(proof.discount), reasons=reasons,
        wanted=wanted.get(deal.id), last_day=last,
        list_text=list_text(deal, full_name(deal)),
        also=[SameProduct(store=d.store, name=full_name(d), price_label=money(d.promo_price) + _unit_suffix(d))
              for d, _, _ in group[1:]])
    return _score(deal, proof, kind), offer


def _in_order(scored: List[Tuple[float, BestOffer]], limit: int) -> List[BestOffer]:
    """Najpierw produkty z listy klienta, potem reszta; kolejna oferta tego samego rodzaju i sklepu traci punkty (różnorodność)."""
    left, out, used = list(scored), [], {}
    while left and len(out) < limit:
        best = max(left, key=lambda s: (s[1].wanted is not None, s[0] - 14 * used.get(s[1].kind, 0) - 4 * used.get(s[1].deal.store, 0)))
        left.remove(best)
        for key in (best[1].kind, best[1].deal.store):
            used[key] = used.get(key, 0) + 1
        out.append(best[1])
    return out
