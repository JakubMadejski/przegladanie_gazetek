import re
from typing import Dict, List, Optional, Tuple
from db.database import Database, normalize_polish_text
from extractor.normalizer import extract_unit_and_quantity, strip_accents
from models import (
    BasketItemRequest,
    CustomerBasketComparison,
    ItemPlan,
    ProductDeal,
    SkippedStore,
    StoreBasketMatch,
    StoreBasketSummary,
    StoreName,
    StoreTrip,
    STORE_METADATA
)

# Dodatkowy sklep w planie musi oszczędzać więcej niż tyle — inaczej kupujemy w sklepie, który i tak odwiedzamy
EXTRA_TRIP_MIN_SAVING = 3.0
APP_RE = re.compile(r"aplikac|kart[aąy]|card|kupon|lidl plus|[żz]app|skarbonk", re.I)


def needs_app(deal: ProductDeal) -> bool:
    """Czy cena wymaga aplikacji lub karty lojalnościowej."""
    return bool(deal.conditions and APP_RE.search(deal.conditions))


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

    def compare_basket(self, items: List[BasketItemRequest], stores: Optional[List[StoreName]] = None,
                       exclude_app: bool = False) -> CustomerBasketComparison:
        """Plan zakupów: gdzie kupić każdą pozycję w promocji, a co kupić gdziekolwiek.

        Gazetki zawierają tylko promocje, więc nie da się uczciwie powiedzieć, który sklep jest
        najtańszy na całą listę. Zamiast tego dla każdej pozycji wskazujemy najtańszą porównywalną
        promocję, a sklepy, które dodałyby wizytę dla kilku groszy, pomijamy.
        """
        if stores is None:
            present = self.db.get_stats()["store_counts"]
            stores = [s for s in StoreName if s.value in present]

        # Kandydaci i wzorzec liczone raz na pozycję, wspólnie dla wszystkich sklepów
        prepared = []
        for item in items:
            candidates = self.find_candidates(item)
            if exclude_app:
                candidates = [d for d in candidates if not needs_app(d)]
            prepared.append((candidates, self.pick_reference(candidates)))

        # Tabela: każda pozycja w każdym sklepie
        grid: List[Dict[StoreName, StoreBasketMatch]] = []
        for item, (candidates, reference) in zip(items, prepared):
            grid.append({store: self.match_in_store(item, store, candidates, reference) for store in stores})

        # 1) Każda pozycja tam, gdzie jest najtańsza
        assignment: Dict[int, StoreName] = {}
        for idx, row in enumerate(grid):
            found = [m for m in row.values() if m.found]
            if found:
                assignment[idx] = min(found, key=lambda m: m.calculated_price).store

        # 2) Sklep, który oszczędza mniej niż EXTRA_TRIP_MIN_SAVING, pomijamy: jego pozycje kupujemy
        #    w sklepach, które i tak odwiedzamy, a jeśli nigdzie indziej nie ma promocji, a znana
        #    obniżka jest mała — "gdziekolwiek" po zwykłej cenie
        skipped: List[SkippedStore] = []
        dropped: set = set()
        while True:
            visited = sorted(set(assignment.values()), key=lambda st: sum(1 for v in assignment.values() if v == st))
            if len(visited) < 2:
                break
            for store in visited:
                others = [st for st in visited if st != store]
                moves, drops, extra = {}, [], 0.0
                for idx in [i for i, st in assignment.items() if st == store]:
                    here = grid[idx][store]
                    options = [grid[idx][st] for st in others if grid[idx][st].found]
                    if options:
                        alt = min(options, key=lambda m: m.calculated_price)
                        moves[idx] = alt.store
                        extra += alt.calculated_price - here.calculated_price
                    elif here.matched_deal.regular_price:
                        drops.append(idx)
                        extra += self._saving(items[idx], here)
                    else:
                        extra = None  # nie wiemy, ile ta promocja oszczędza — zostawiamy sklep
                        break
                if extra is not None and extra < EXTRA_TRIP_MIN_SAVING:
                    assignment.update(moves)
                    for idx in drops:
                        assignment.pop(idx)
                        dropped.add(idx)
                    skipped.append(SkippedStore(store=store, extra_cost=round(extra, 2),
                                                items=[items[i].query for i in sorted(list(moves) + drops)]))
                    break
            else:
                break

        plan = []
        for idx, item in enumerate(items):
            row = grid[idx]
            choice = row[assignment[idx]] if idx in assignment else None
            alternatives = sorted((m for st, m in row.items() if m.found and m is not choice),
                                  key=lambda m: m.calculated_price)
            plan.append(ItemPlan(item=item, choice=choice, alternatives=alternatives))

        trips = []
        for store in stores:
            idxs = [i for i, st in assignment.items() if st == store]
            if not idxs:
                continue
            total = sum(grid[i][store].calculated_price for i in idxs)
            trips.append(StoreTrip(store=store, item_indexes=sorted(idxs), total=round(total, 2),
                                   savings_vs_regular=round(sum(self._saving(items[i], grid[i][store]) for i in idxs), 2)))
        trips.sort(key=lambda t: (-len(t.item_indexes), t.total))

        not_on_promo = [item.query for idx, item in enumerate(items) if idx not in assignment]
        promo_total = round(sum(t.total for t in trips), 2)
        savings = round(sum(t.savings_vs_regular for t in trips), 2)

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

        return CustomerBasketComparison(
            items_requested=items,
            plan=plan,
            trips=trips,
            not_on_promo=not_on_promo,
            skipped_stores=skipped,
            promo_total=promo_total,
            savings_vs_regular=savings,
            store_summaries=store_summaries,
            recommendation=self._plan_text(items, plan, trips, not_on_promo, skipped, promo_total, savings),
        )

    @staticmethod
    def _saving(item: BasketItemRequest, m: StoreBasketMatch) -> float:
        d = m.matched_deal
        if not m.found or not d or not d.regular_price or not d.promo_price:
            return 0.0
        packs = m.calculated_price / d.promo_price
        return max(0.0, d.regular_price * packs - m.calculated_price)

    @staticmethod
    def _plan_text(items, plan, trips, not_on_promo, skipped, promo_total, savings) -> str:
        if not trips:
            return "Żadnej pozycji z listy nie ma w tym tygodniu w promocji w gazetkach — kup je tam, gdzie zwykle."
        parts = [f"**Plan zakupów** ({sum(len(t.item_indexes) for t in trips)} z {len(items)} pozycji w promocji, "
                 f"razem **{promo_total:.2f} zł**" + (f", ok. {savings:.2f} zł taniej niż normalnie" if savings >= 0.5 else "") + "):"]
        for t in trips:
            lines = []
            for i in t.item_indexes:
                m = plan[i].choice
                cond = f" ({m.matched_deal.conditions})" if m.matched_deal.conditions else ""
                lines.append(f"{items[i].query} – {m.matched_deal.name} {m.calculated_price:.2f} zł{cond}")
            parts.append(f"\n**{t.store.value}** – {t.total:.2f} zł\n" + "\n".join(f"• {l}" for l in lines))
        if not_on_promo:
            parts.append(f"\nBez promocji w gazetkach (kup gdziekolwiek): {', '.join(not_on_promo)}.")
        for sk in skipped:
            parts.append(f"Pomijamy sklep {sk.store.value}: {', '.join(sk.items)} – tam taniej tylko o {sk.extra_cost:.2f} zł, "
                         f"nie warto iść do dodatkowego sklepu.")
        return "\n".join(parts)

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
