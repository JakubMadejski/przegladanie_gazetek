"""Sprawdza plan zakupów na listach pisanych tak, jak piszą ludzie (tests/data/lists.txt).

    python -m tools.lists                      # błędy na bazie data/gazetki.db, najbliższy dzień zakupów
    python -m tools.lists --day 2026-12-30 --all   # wszystkie pozycje

Dla każdej pozycji: czy ilość i produkt są dobrze odczytane, czy pokazana oferta jest tym, czego oczekuje rozsądny
człowiek, i czy "nie ma w gazetkach" jest prawdą. Oczekiwania opisuje plik z listami, a nie aplikacja.
"""
import argparse
import re
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

from agent.deal_hunter import DealHunterAgent, available_on, deal_size, is_unconfirmed, open_stores
from db.database import Database
from extractor.normalizer import strip_accents
from models import ItemPlan, ProductDeal, StoreName, UserSettings

LISTS = Path(__file__).resolve().parent.parent / "tests" / "data" / "lists.txt"
AMOUNT_RE = re.compile(r"\s*\*(\d+(?:\.\d+)?)(kg|g|l|ml|szt|op)?$")
CAUSES = {"parse": "źle odczytana pozycja", "amount": "zła ilość", "wrong": "zły produkt",
          "missing": "oferta jest, a plan mówi, że nie ma", "quantity": "kupujemy wyraźnie za dużo albo za mało"}


class Expected(NamedTuple):
    key: str
    good: re.Pattern
    bad: Optional[re.Pattern]
    quantity: float
    unit: Optional[str]

    def fits(self, deal: ProductDeal) -> bool:
        name = strip_accents(deal.name)
        return bool(self.good.search(name)) and not (self.bad and self.bad.search(name))


class ShoppingList(NamedTuple):
    title: str
    lines: List[Tuple[str, List[Expected]]]

    @property
    def text(self) -> str:
        return "\n".join(line for line, _ in self.lines)


class Error(NamedTuple):
    cause: str
    title: str
    line: str
    detail: str


def load(path: Path = LISTS) -> List[ShoppingList]:
    products: Dict[str, Tuple[re.Pattern, Optional[re.Pattern]]] = {}
    lists: List[ShoppingList] = []
    line = ""

    def expected(text: str) -> Expected:
        if text.startswith("!"):
            pattern, _, count = text[1:].partition(" *")
            return Expected(text, re.compile(pattern), None, float(re.match(r"[\d.]+", count).group()) if count else 1.0, re.sub(r"[\d.]+", "", count) or None)
        m = AMOUNT_RE.search(text)
        key = AMOUNT_RE.sub("", text).strip()
        good, bad = products[key]
        return Expected(key, good, bad, float(m.group(1)) if m else 1.0, m.group(2) if m else None)

    for raw in path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if raw.startswith("@ "):
            key, _, pattern = raw[2:].partition(" = ")
            good, _, bad = pattern.partition(" !! ")
            products[key.strip()] = (re.compile(good), re.compile(bad) if bad else None)
        elif raw.startswith("## "):
            lists.append(ShoppingList(raw[3:], []))
        elif raw.startswith("=") and lists:
            body = raw[1:].strip()      # "!wzorzec" to produkt opisany na miejscu: "|" należy wtedy do wzorca
            lists[-1].lines.append((line, [expected(x.strip()) for x in ([body] if body.startswith("!") else body.split("|")) if x.strip()]))
        elif raw and lists:
            line = raw
    return lists


def _base(quantity: float, unit: Optional[str]) -> Tuple[float, str]:
    if unit in ("g", "ml"):
        return quantity / 1000, "kg" if unit == "g" else "l"
    return quantity, unit if unit in ("kg", "l", "op") else "szt"


def shown(plan: ItemPlan) -> Optional[ProductDeal]:
    match = plan.choice or plan.best_known
    return match.matched_deal if match else None


def right_amount(want: Expected, item) -> bool:
    quantity, unit = _base(item.quantity, "op" if item.unit == "opak" else item.unit)
    wanted, wanted_unit = _base(want.quantity, want.unit)
    if want.unit != "op" and unit == "op":
        unit = "szt"
    return abs(quantity - wanted) < 0.011 and unit == wanted_unit


def odd_quantity(want: Expected, plan: ItemPlan) -> Optional[str]:
    """Kupujemy ponad półtora raza więcej albo mniej, niż klient napisał (jedno opakowanie zawsze wolno)."""
    match = plan.choice or plan.best_known
    if not match or want.unit in (None, "op") or match.packs is None:
        return None
    unit, size = deal_size(match.matched_deal)
    if want.unit == "szt":
        size, unit = match.matched_deal.pack_count, "szt"
    wanted, wanted_unit = _base(want.quantity, want.unit)
    if not size or unit != wanted_unit:
        return None
    got = size * match.packs
    if got < wanted / 1.6 or (match.packs > 1 and got > wanted * 1.6):
        return f"{got:g} {unit} zamiast {wanted:g}"
    return None


def check(agent: DealHunterAgent, day: date, lists: Optional[List[ShoppingList]] = None) -> Tuple[int, List[Error], List[str]]:
    """(liczba pozycji, błędy, opis każdej pozycji)."""
    settings = UserSettings()
    stores = set(open_stores(list(StoreName), day))
    offers = [d for d in agent.db.get_all_deals(limit=100_000) if available_on(d, day) and d.store in stores and not is_unconfirmed(d)]
    count, errors, rows = 0, [], []
    for shopping in lists or load():
        items, wanted = [], []
        for (line, expected), (_, got) in zip(shopping.lines, agent.read_lines(shopping.text)):
            count += len(expected)
            if len(got) != len(expected):
                errors.append(Error("parse", shopping.title, line, " | ".join(f"{i.query} ×{i.quantity:g}{i.unit or ''}" for i in got) or "nic"))
                continue
            items += got
            wanted += [(line, e) for e in expected]
        plans = agent.compare_basket(items, day=day, settings=settings).plan if items else []
        for (line, want), plan in zip(wanted, plans):
            deal, item = shown(plan), plan.item
            match = plan.choice or plan.best_known
            text = f"{deal.store.value} {deal.name[:60]} {match.calculated_price:.2f} zł" + (f" za {match.amount}" if match.amount else "") if deal else "—"
            text = f"[{item.query} ×{item.quantity:g}{item.unit or ''}] {plan.status}: {text}" + (f" ({plan.status_note})" if plan.status_note else "")
            rows.append(f"{shopping.title[:14]:14} {line[:30]:30} {text}")
            if not right_amount(want, item):
                errors.append(Error("amount", shopping.title, line, text))
            elif odd_quantity(want, plan):
                errors.append(Error("quantity", shopping.title, line, f"{odd_quantity(want, plan)}: {text}"))
            if deal and not want.fits(deal):
                errors.append(Error("wrong", shopping.title, line, text))
            elif not deal and plan.status == "none" and "odczytaliśmy" not in (plan.status_note or ""):
                fitting = [d for d in offers if want.fits(d)]
                if fitting:
                    errors.append(Error("missing", shopping.title, line,
                                        f"{text}; jest: " + "; ".join(f"{d.store.value} {d.name[:40]} {d.promo_price}" for d in fitting[:3])))
    return count, errors, rows


def main() -> int:
    parser = argparse.ArgumentParser(description="Plan zakupów na listach pisanych tak, jak piszą ludzie")
    parser.add_argument("--day", type=date.fromisoformat)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--all", action="store_true", help="pokaż każdą pozycję, nie tylko błędy")
    args = parser.parse_args()
    agent = DealHunterAgent(db=Database(args.db))
    day = args.day or agent.default_day(settings=UserSettings())[0]
    count, errors, rows = check(agent, day)
    if args.all:
        print("\n".join(rows) + "\n")
    for cause, label in CAUSES.items():
        mine = [e for e in errors if e.cause == cause]
        if mine:
            print(f"## {label}: {len(mine)}")
            print("\n".join(f"  {e.title[:16]:16} {e.line} → {e.detail}" for e in mine))
    bad = len({(e.title, e.line, e.detail) for e in errors})
    print(f"\n{day:%d.%m}: {count} pozycji, błędów {bad} ({100 * bad / count:.1f}%) "
          + ", ".join(f"{CAUSES[c]} {n}" for c, n in Counter(e.cause for e in errors).most_common()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
