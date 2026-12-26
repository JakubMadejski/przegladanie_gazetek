"""Listy zakupów pisane tak, jak piszą ludzie (tests/data/lists.txt), na małej bazie prawdziwych ofert z 28.12-2.01.

Nowa oferta albo reguła, która psuje dopasowanie, wychodzi tu jako konkretna pozycja: co wpisano i co plan pokazał.
Oferty (tests/data/offers.json) to wycinek bazy bez zdjęć; te same listy na pełnej bazie: python -m tools.lists.
"""
import itertools
import json
import random
import re
import tempfile
import unittest
from datetime import date
from pathlib import Path

from agent.deal_hunter import (DealHunterAgent, available_on, is_ordinary, is_unconfirmed, min_quantity, purchase_limit, set_size,
                               usual_portion)
from agent.list_reader import parse_amount, read_list
from db.database import Database, normalize_polish_text
from models import Leaflet, ProductDeal, StoreName, UserSettings
from tests.helpers import setUpModule, tearDownModule  # noqa: F401
from tools.lists import LISTS, check, load

DAYS = (date(2026, 12, 28), date(2026, 12, 30))


def offers():
    rows = json.loads((LISTS.parent / "offers.json").read_text(encoding="utf-8"))
    return [ProductDeal(id=f"o{n}", leaflet_id=f"t_{r['store']}", normalized_name=normalize_polish_text(r["name"]), **r)
            for n, r in enumerate(rows)]


class ListsBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        db = Database(db_path=Path(cls.tmp.name) / "lists.db")
        deals = offers()
        for store in {d.store for d in deals}:
            db.replace_store_data(store, [Leaflet(id=f"t_{store.value}", store=store, title="t", source_url="x")],
                                  [d for d in deals if d.store == store])
        cls.agent = DealHunterAgent(db=db)

    def items(self, text):
        return [(i.quantity, i.unit, i.query) for i in self.agent.parse_customer_query_to_items(text)]

    def plan(self, text, day=DAYS[0], **kw):
        return self.agent.compare_basket(self.agent.parse_customer_query_to_items(text), day=day, settings=UserSettings(**kw))


class TestPeoplesLists(ListsBase):
    def test_every_item_is_what_a_person_expects(self):
        lists = load()
        self.assertGreaterEqual(len(lists), 60)
        for day in DAYS:
            count, errors, _ = check(self.agent, day, lists)
            self.assertGreater(count, 700)
            self.assertEqual([f"{e.cause} [{e.title}] {e.line} → {e.detail}" for e in errors], [], f"{day:%d.%m}")


class TestReading(ListsBase):
    def test_several_items_in_a_line(self):
        self.assertEqual(self.items("2 mleka 1 chleb 10 jajek"), [(2, None, "mleka"), (1, None, "chleb"), (10, None, "jajek")])
        self.assertEqual(self.items("ziemniaki 2 kg cebula 1 kg"), [(2, "kg", "ziemniaki"), (1, "kg", "cebula")])
        # Jeden produkt z kilku słów zostaje jednym produktem
        for one in ("ser gouda", "jogurt truskawka", "makaron nitki", "udka z kurczaka", "mięso mielone", "kiełbasa śląska",
                    "karma kurczak dla kota", "sól do zmywarki", "bułka tarta", "płyn do naczyń", "filet kurczak"):
            self.assertEqual([q for _, _, q in self.items(one)], [one])

    def test_headings_and_notes(self):
        self.assertEqual([len(entries) for _, entries in read_list("Nabiał:\nmleko\nna rosół\nmarchew\nLidl:\nmasło")], [0, 1, 0, 1, 0, 1])
        self.assertEqual([i.label for i in self.agent.parse_customer_query_to_items("jogurt (dla Zosi), szynka (20 dag, cienko)")],
                         ["jogurt (dla Zosi)", "szynka (cienko)"])
        self.assertEqual(self.items("mąka - 2 kg"), [(2, "kg", "mąka")])

    def test_amounts(self):
        for text, expected in {
            "karton mleka": (1, None, "mleka"), "3 puszki tuńczyka": (3, None, "tuńczyka"), "2 opakowania jajek": (2, "opak", "jajek"),
            "tuzin jajek": (12, None, "jajek"), "piwo 6-pak": (6, None, "piwo"), "woda 6x1,5l": (6, None, "woda 1,5l"),
            "2 łyżki oliwy": (1, None, "oliwy"), "kostki do wc": (1, None, "kostki do wc"), "1/2 kg sera": (0.5, "kg", "sera"),
            "2-3 cebule": (3, None, "cebule"), "mascarpone 250": (250, "g", "mascarpone"), "wódka 0,7": (0.7, "l", "wódka"),
            "herbata 100 torebek": (100, "torebek", "herbata"), "pampersy 4": (1, None, "pampersy 4"),
        }.items():
            self.assertEqual(parse_amount(text), expected, text)

    def test_portion_of_goods_sold_by_weight(self):
        self.assertEqual([usual_portion(q) for q in ("szynka", "kiełbasa", "ziemniaki", "karp")], [0.2, 0.5, 1.0, 1.0])


class TestPlanIsConsistent(ListsBase):
    """Losowe listy i ustawienia: sumy liczone od nowa, ograniczenia klienta i brak sprzeczności w planie."""

    def price(self, m):
        d, amount = m.matched_deal, m.packs
        each, usual = d.promo_price, d.regular_price
        if d.sold_by_weight and d.unit_price:
            amount = float(m.amount.replace(" kg", "").replace(",", "."))
            each, usual = d.unit_price, d.regular_price and d.regular_price / d.promo_price * d.unit_price
        over = max(0, amount - (purchase_limit(d) or amount))
        over += 0 if d.sold_by_weight else (amount - over) % set_size(d)
        return (amount - over) * each + over * (usual or each)

    def test_random_baskets(self):
        rng = random.Random(5)
        lines = [line for shopping in load() for line, expected in shopping.lines if len(expected) == 1]
        stores = [s for s in StoreName if s.value in self.agent.db.get_stats()["store_counts"]]
        days = [date(2026, 12, 28), date(2026, 12, 30), date(2027, 1, 1), date(2027, 1, 2)]      # 1.01: otwarta tylko Żabka
        for _ in range(60):
            kw = {"trip_value": rng.choice([0, 3, 10, 10, 25])}
            for key, chance in (("my_stores", .35), ("regular_stores", .35), ("no_app_stores", .4)):
                if rng.random() < chance:
                    kw[key] = rng.sample(stores, rng.randint(1, 3))
            if rng.random() < .2:
                kw["preferences"] = {"mleko": "3,2%", "kawa": "Lavazza"}
            settings, limit, day = UserSettings(**kw), rng.choice([None, None, 1, 2]), rng.choice(days)
            text = "\n".join(rng.sample(lines, rng.randint(1, 12)))
            with self.subTest(text=text, day=str(day), limit=limit, **kw):
                res = self.agent.compare_basket(self.agent.parse_customer_query_to_items(text), day=day, settings=settings, max_stores=limit)
                self.check_plan(res, settings, limit, day)

    def check_plan(self, res, settings, limit, day):
        visited = {t.store for t in res.trips}
        allowed = set(self.agent.my_stores(settings)) | set(settings.regular_stores)
        for t in res.trips:
            self.assertAlmostEqual(t.total, sum(res.plan[i].choice.calculated_price for i in t.item_indexes), 2)
        self.assertAlmostEqual(res.promo_total, sum(t.total for t in res.trips), 2)
        self.assertLessEqual(len(visited), limit or 99)
        for p in res.plan:
            known = ([p.choice] if p.choice else []) + p.alternatives
            for m in known:
                d = m.matched_deal
                self.assertAlmostEqual(m.calculated_price, self.price(m), 1, d.name)
                self.assertTrue(m.store in allowed and available_on(d, day) and not is_unconfirmed(d))
                self.assertFalse(d.needs_points or d.needs_app and d.store in settings.no_app_stores)
                self.assertGreaterEqual(m.packs or 99, min_quantity(d))
                self.assertTrue(day != date(2027, 1, 1) or m.store == StoreName.ZABKA)
            here = [m.calculated_price for m in known if m.store in visited]
            self.assertEqual(bool(p.choice), bool(here))
            if p.choice:
                self.assertAlmostEqual(p.choice.calculated_price, min(here), 2)
                self.assertEqual(p.status == "promo", not is_ordinary(p.choice.matched_deal))
                self.assertNotIn("nie opłaca", p.status_note or "")
            else:
                self.assertNotEqual(p.status, "promo")
                self.assertFalse(p.status == "none" and known)
        if not res.trips:
            return
        selected = [o for o in res.options if o.selected]
        self.assertEqual(len(selected), 1)
        self.assertEqual({s.store for s in selected[0].stores}, visited)
        self.assertAlmostEqual(selected[0].total, res.promo_total, 2)
        self.assertAlmostEqual(selected[0].basket_total, res.promo_total + sum(p.outside_cost or 0 for p in res.plan if not p.choice), 1)
        self.assertGreaterEqual(min(o.extra_cost or 0 for o in res.options), 0)
        if limit is None and not settings.regular_stores and not res.regular_stores:
            self.check_best(res, visited, settings.trip_value)

    def check_best(self, res, visited, trip):
        """Siła brutalna: żaden zestaw sklepów nie jest wyraźnie lepszy przy progu klienta (cena znana z góry warta 1,50 zł)."""
        rows = []
        for p in res.plan:
            known = {m.store: m for m in ([p.choice] if p.choice else []) + p.alternatives}
            if known:
                rows.append(({s: m.calculated_price for s, m in known.items()}, self.agent._outside_cost(p.item, known)[0] / 100))

        def cost(chosen):
            total = trip * (len(chosen) - 1)
            for prices, outside in rows:
                here = [v for s, v in prices.items() if s in chosen]
                total += min(here) if here else outside + 1.5
            return total
        stores = sorted({s for prices, _ in rows for s in prices}, key=lambda s: s.value)
        best = min(cost(c) for n in range(1, len(stores) + 1) for c in itertools.combinations(stores, n))
        self.assertLess(cost(visited) - best, max(4, trip))


if __name__ == "__main__":
    unittest.main()
