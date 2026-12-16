import re
from typing import Dict, List, Optional, Tuple
from db.database import Database, normalize_polish_text
from extractor.normalizer import extract_unit_and_quantity, strip_accents
from models import (
    BasketItemRequest,
    CustomerBasketComparison,
    ProductDeal,
    StoreBasketMatch,
    StoreBasketSummary,
    StoreName,
    STORE_METADATA
)

# Maksymalna różnica gramatury, przy której produkty uznajemy za porównywalne (np. 500 ml vs 700 ml)
MAX_SIZE_RATIO = 1.6
WEIGHT_UNITS = ("kg", "g", "l", "ml")


def deal_size(deal: ProductDeal) -> Tuple[str, Optional[float]]:
    """Zwraca (jednostka, wielkość opakowania) oferty, np. ('kg', 0.2) dla masła 200 g."""
    if deal.unit in ("kg", "l") and deal.unit_price and deal.unit_price > 0:
        return deal.unit, deal.promo_price / deal.unit_price
    unit, qty = extract_unit_and_quantity(deal.name)
    return unit, qty


# Odmiany, których nie wolno porównywać ze sobą (kawa rozpuszczalna ≠ mielona ≠ ziarnista)
VARIANT_GROUPS = [
    ("ziarnist", "mielon", "rozpuszczaln", "kapsulk"),
    ("plastr", "kostk", "tart"),
]


def _variants(deal: ProductDeal) -> set:
    name = deal.normalized_name or ""
    return {v for group in VARIANT_GROUPS for v in group if v in name}


def are_comparable(a: ProductDeal, b: ProductDeal) -> bool:
    """Czy dwie oferty dotyczą porównywalnego produktu (ta sama jednostka, odmiana i zbliżona gramatura)."""
    va, vb = _variants(a), _variants(b)
    if va and vb and not (va & vb):
        return False
    unit_a, size_a = deal_size(a)
    unit_b, size_b = deal_size(b)
    if unit_a != unit_b:
        return False
    if not size_a or not size_b:
        return True
    return max(size_a, size_b) / min(size_a, size_b) <= MAX_SIZE_RATIO


def price_per_unit(deal: ProductDeal) -> float:
    _, size = deal_size(deal)
    return deal.promo_price / size if size else deal.promo_price


class DealHunterAgent:
    """Inteligentny agent zakupowy analizujący oferty promocyjne i optymalizujący koszyk klienta."""

    def __init__(self, db: Optional[Database] = None):
        self.db = db or Database()

    def parse_customer_query_to_items(self, query: str) -> List[BasketItemRequest]:
        """Ekstrahuje listę produktów i ilości ze swobodnego tekstu użytkownika."""
        cleaned = query.lower()

        # Usuwamy interpunkcję na końcach zdań (?, !, .)
        cleaned = re.sub(r"[?!.]+$", "", cleaned)

        # Usuwamy popularne wstępy pytające
        prefixes = [
            "chce kupic", "chcę kupić", "szukam", "gdzie najtaniej kupie",
            "gdzie najtaniej kupię", "porownaj", "porównaj", "ile kosztuje",
            "jaka jest cena", "lista zakupow", "lista zakupów", "koszyk"
        ]
        for p in prefixes:
            if cleaned.startswith(p):
                cleaned = cleaned[len(p):].strip()
                break

        # Usuwamy ewentualny dwukropek na początku
        cleaned = cleaned.lstrip(" :-\t")

        # Dzielimy po przecinkach, 'i', 'oraz', nowej linii
        raw_parts = re.split(r"[,;\n]|\s+oraz\s+|\s+i\s+", cleaned)
        items = []

        for part in raw_parts:
            # Czyszczenie znaków interpunkcyjnych
            part = part.strip(" :-\t?!.")
            if not part:
                continue

            qty = 1.0
            unit = None

            # Wzorce: 2x, 2 x
            match_x = re.match(r"^(\d+(?:[.,]\d+)?)\s*x\s*(.+)$", part)
            if match_x:
                qty = float(match_x.group(1).replace(",", "."))
                part = match_x.group(2).strip()

            # Wzorce: 2 kg, 500 g, 2 l
            match_unit = re.match(r"^(\d+(?:[.,]\d+)?)\s*(kg|g|l|ml|szt|sztuk|opak)\s+(?:z\s+)?(.+)$", part)
            if match_unit:
                qty = float(match_unit.group(1).replace(",", "."))
                unit = match_unit.group(2)
                part = match_unit.group(3).strip()

            # Wzorce: 2 masła
            match_num = re.match(r"^(\d+)\s+(.+)$", part)
            if match_num and not unit:
                qty = float(match_num.group(1))
                part = match_num.group(2).strip()

            part = part.strip(" :-\t?!.")
            if part:
                items.append(BasketItemRequest(query=part, quantity=qty, unit=unit))

        return items

    def search_single_product(self, product_query: str, store: Optional[StoreName] = None) -> List[ProductDeal]:
        """Szuka ofert dla pojedynczego produktu w jednym lub wszystkich sklepach."""
        return self.db.search_deals(product_query, store=store, limit=10)

    def find_candidates(self, item: BasketItemRequest) -> List[ProductDeal]:
        """Wszystkie oferty pasujące do pozycji z listy, ze wszystkich sklepów."""
        deals = self.db.search_deals(item.query, limit=500)
        if not deals:
            # Próba wyszukiwania po pojedynczych słowach kluczowych
            for w in item.query.split():
                if len(w) > 3:
                    deals = self.db.search_deals(w, limit=500)
                    if deals:
                        break
        # Nazwa w gazetce zaczyna się od rodzaju produktu (czasem po marce): "jajka" to "Jaja z chowu...",
        # a nie "Majonez ... z żółtkami jaj". Jeśli są oferty z tym słowem na początku nazwy — tylko one.
        stems = [strip_accents(w)[:max(3, len(w) - 2)] for w in item.query.split() if len(w) > 2]
        if stems:
            def head_match(d: ProductDeal) -> bool:
                head = strip_accents(d.normalized_name or d.name).split()[:4]
                return all(any(t.startswith(s) for t in head) for s in stems)
            heads = [d for d in deals if head_match(d)]
            if heads:
                deals = heads
        return deals

    @staticmethod
    def pick_reference(candidates: List[ProductDeal]) -> Optional[ProductDeal]:
        """Wybiera wzorzec produktu: ten, którego porównywalny odpowiednik ma najwięcej sklepów.

        Dzięki temu 'kawa' oznacza kawę ziarnistą 1 kg (dostępną wszędzie), a nie kawę z ekspresu
        z jednego sklepu albo ser 'w kawałku'.
        """
        best, best_score = None, None
        for c in candidates:
            comparable = [d for d in candidates if are_comparable(c, d)]
            score = (len({d.store for d in comparable}), len(comparable), -price_per_unit(c))
            if best_score is None or score > best_score:
                best, best_score = c, score
        return best

    @staticmethod
    def price_for_quantity(item: BasketItemRequest, deal: ProductDeal) -> float:
        """Cena za żądaną ilość: '2x masło' = 2 opakowania, '500 g sera' = 0,5 kg wg ceny za kg."""
        if item.unit in WEIGHT_UNITS and deal.unit in ("kg", "l") and deal.unit_price:
            amount = item.quantity / 1000.0 if item.unit in ("g", "ml") else item.quantity
            return round(deal.unit_price * amount, 2)
        return round(deal.promo_price * item.quantity, 2)

    def match_in_store(self, item: BasketItemRequest, store: StoreName,
                       candidates: List[ProductDeal], reference: Optional[ProductDeal]) -> StoreBasketMatch:
        """Najtańsza w danym sklepie oferta porównywalna ze wzorcem."""
        in_store = [d for d in candidates if d.store == store]
        if reference is not None:
            if item.unit in WEIGHT_UNITS:
                # Klient podał wagę/objętość ('500 g sera') — liczy się cena za kg/l, nie wielkość opakowania
                ref_unit = deal_size(reference)[0]
                in_store = [d for d in in_store if deal_size(d)[0] == ref_unit]
            else:
                in_store = [d for d in in_store if are_comparable(reference, d)]

        if not in_store:
            return StoreBasketMatch(
                store=store,
                requested_query=item.query,
                matched_deal=None,
                calculated_price=0.0,
                found=False,
                note="Brak porównywalnej oferty w aktualnej gazetce"
            )

        best_deal = min(in_store, key=lambda d: (price_per_unit(d), d.promo_price))
        return StoreBasketMatch(
            store=store,
            requested_query=item.query,
            matched_deal=best_deal,
            calculated_price=self.price_for_quantity(item, best_deal),
            found=True,
            note=best_deal.conditions
        )

    def find_best_deal_for_store(self, item: BasketItemRequest, store: StoreName) -> StoreBasketMatch:
        """Znajduje najlepszą ofertę na dany produkt w konkretnym sklepie."""
        candidates = self.find_candidates(item)
        return self.match_in_store(item, store, candidates, self.pick_reference(candidates))

    def compare_basket(self, items: List[BasketItemRequest], stores: Optional[List[StoreName]] = None) -> CustomerBasketComparison:
        """Porównuje łączny koszt koszyka zakupowego we wszystkich sklepach."""
        if stores is None:
            # Tylko sklepy, których oferty są w bazie
            present = self.db.get_stats()["store_counts"]
            stores = [s for s in StoreName if s.value in present]

        store_summaries = []

        # Kandydaci i wzorzec liczone raz na pozycję, wspólnie dla wszystkich sklepów
        prepared = []
        for item in items:
            candidates = self.find_candidates(item)
            prepared.append((candidates, self.pick_reference(candidates)))

        for store in stores:
            matched_deals: List[StoreBasketMatch] = []
            total_cost = 0.0
            savings_vs_reg = 0.0
            conditions_set = set()

            for item, (candidates, reference) in zip(items, prepared):
                match = self.match_in_store(item, store, candidates, reference)
                matched_deals.append(match)
                if match.found and match.matched_deal:
                    total_cost += match.calculated_price
                    if match.matched_deal.regular_price:
                        packs = match.calculated_price / match.matched_deal.promo_price if match.matched_deal.promo_price else item.quantity
                        reg_total = match.matched_deal.regular_price * packs
                        savings_vs_reg += max(0.0, reg_total - match.calculated_price)
                    if match.matched_deal.conditions:
                        conditions_set.add(f"{match.matched_deal.name}: {match.matched_deal.conditions}")

            items_found = sum(1 for m in matched_deals if m.found)

            store_summaries.append(
                StoreBasketSummary(
                    store=store,
                    total_cost=round(total_cost, 2),
                    items_found=items_found,
                    items_total=len(items),
                    matched_deals=matched_deals,
                    savings_vs_regular=round(savings_vs_reg, 2),
                    conditions_summary=list(conditions_set)
                )
            )

        # Wybór najlepszego sklepu (najniższy koszt spośród sklepów z kompletem produktów)
        eligible_stores = [s for s in store_summaries if s.items_found == len(items)]
        if not eligible_stores:
            # Jeśli żaden sklep nie ma 100%, bierzemy ten z największą liczbą znalezionych pozycji
            store_summaries.sort(key=lambda s: (-s.items_found, s.total_cost))
            best_store_summary = store_summaries[0] if store_summaries else None
        else:
            eligible_stores.sort(key=lambda s: s.total_cost)
            best_store_summary = eligible_stores[0]

        best_store_name = best_store_summary.store if best_store_summary else None
        lowest_total = best_store_summary.total_cost if best_store_summary else 0.0

        # Generowanie rekomendacji tekstowej
        if best_store_summary and len(store_summaries) > 1:
            # Porównujemy tylko ze sklepami, które mają tyle samo pozycji z listy (inaczej to nie "ten sam koszyk")
            same_coverage = sorted(
                (s for s in store_summaries
                 if s is not best_store_summary and s.items_found == best_store_summary.items_found),
                key=lambda s: s.total_cost,
            )
            runner_up = same_coverage[0] if same_coverage else None
            diff = round(runner_up.total_cost - best_store_summary.total_cost, 2) if runner_up else 0.0
            
            rec_parts = [
                f"**Najbardziej opłaca się zrobić zakupy w sieci {best_store_name.value}!**",
                f"Łączny koszt Twojego koszyka wyniesie: **{lowest_total:.2f} zł** (oszczędzasz ok. {best_store_summary.savings_vs_regular:.2f} zł w stosunku do cen regularnych)."
            ]
            if best_store_summary.items_found < best_store_summary.items_total:
                missing = [m.requested_query for m in best_store_summary.matched_deals if not m.found]
                rec_parts.append(
                    f"Żaden sklep nie ma w gazetce wszystkich pozycji — tu znaleziono "
                    f"{best_store_summary.items_found} z {best_store_summary.items_total}"
                    + (f" (brakuje: {', '.join(missing)})." if missing else ".")
                )
            if runner_up and diff > 0:
                rec_parts.append(f"W sieci {runner_up.store.value} ten sam koszyk kosztowałby **{runner_up.total_cost:.2f} zł** (o {diff:.2f} zł drożej).")

            if best_store_summary.conditions_summary:
                rec_parts.append("\n⚠️ **Pamiętaj o warunkach promocyjnych:**")
                for c in best_store_summary.conditions_summary[:4]:
                    rec_parts.append(f"• {c}")

            recommendation = "\n".join(rec_parts)
        else:
            recommendation = "Brak wystarczających danych do pełnego porównania koszyka."

        return CustomerBasketComparison(
            items_requested=items,
            best_store=best_store_name,
            lowest_total=lowest_total,
            store_summaries=store_summaries,
            recommendation=recommendation
        )

    def answer_customer_prompt(self, prompt: str) -> str:
        """Główny punkt wejściowy agenta: przyjmuje dowolny prompt klienta i odpowiada."""
        items = self.parse_customer_query_to_items(prompt)
        
        if not items:
            return "Nie rozpoznałem produktów w Twoim zapytaniu. Podaj np.: 'masło, jaja, kawa ziarnista i filet z kurczaka'."

        # Jeśli zapytanie dotyczy pojedynczego produktu (np. "ile kosztuje masło")
        if len(items) == 1 and items[0].quantity == 1.0:
            item = items[0]
            deals = self.search_single_product(item.query)
            if not deals:
                return f"Niestety nie znalazłem żadnych aktualnych promocji na produkt: **{item.query}**."

            lines = [f"🔍 **Aktualne promocje na: {item.query.capitalize()}**\n"]
            for d in deals:
                meta = STORE_METADATA.get(d.store)
                emoji = meta.logo_emoji if meta else "🏪"
                reg_info = f" (zamiast {d.regular_price:.2f} zł, -{d.discount_percent:.0f}%)" if d.regular_price else ""
                cond_info = f" | ⚠️ *{d.conditions}*" if d.conditions else ""
                lines.append(f"{emoji} **{d.store.value}**: **{d.promo_price:.2f} zł**{reg_info} – {d.name}{cond_info}")

            # Wybór najtańszego
            cheapest = deals[0]
            lines.append(f"\n🏆 **Najtaniej:** **{cheapest.store.value}** ({cheapest.promo_price:.2f} zł)")
            return "\n".join(lines)

        # Jeśli to koszyk wielu produktów
        comparison = self.compare_basket(items)
        return comparison.recommendation
