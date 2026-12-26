"""Plan jako decyzja: jeden sklep, dwa sklepy albo najtaniej; uczciwe oszczędności i jeden status na pozycję."""
import itertools
import random
import unittest
from datetime import date
from types import SimpleNamespace
from unittest import mock

from agent import day_info
from agent.deal_hunter import GAP_COST, TYPICAL_DISCOUNT, DealHunterAgent, single_version
from models import DEFAULT_TRIP_VALUE, StoreName, UserSettings, store_locative
from tests.helpers import DealFixtures, setUpModule, tearDownModule  # noqa: F401

L, B, D, N, S, P = (StoreName.LIDL, StoreName.BIEDRONKA, StoreName.DINO, StoreName.NETTO, StoreName.STOKROTKA,
                    StoreName.POLOMARKET)
BUTTER, COFFEE, CHEESE = "Masło ekstra 82% 200g", "Kawa ziarnista Lavazza 1 kg", "Ser gouda plastry 150 g"


class PlanCase(DealFixtures, unittest.TestCase):
    def plan(self, agent, query, max_stores=None, **settings):
        return agent.compare_basket(agent.parse_customer_query_to_items(query), settings=UserSettings(**settings),
                                    max_stores=max_stores)

    def flagged(self, store, name, price, **extra):
        """Oferta z polami z odczytu gazetki, np. unconfirmed, low_30, is_promo."""
        fields = {k: extra.pop(k) for k in ("unconfirmed", "low_30", "is_promo", "size_label") if k in extra}
        return self.deal(store, name, price, **extra).model_copy(update=fields)

    def one(self, deals, query, **settings):
        """Plan jednej pozycji bez bazy: pola, których baza jeszcze nie zna, przechodzą w całości."""
        agent = self.agent_with(deals)
        with mock.patch.object(agent, "find_candidates_and_related", return_value=(list(deals), [])):
            return self.plan(agent, query, **settings)


class TestOptions(PlanCase):
    def three_shops(self):
        return self.agent_with([
            self.deal(L, BUTTER, 4.00, regular=7.00), self.deal(L, COFFEE, 55.00, regular=60.00), self.deal(L, CHEESE, 9.00, regular=9.99),
            self.deal(D, COFFEE, 40.00, regular=60.00), self.deal(N, CHEESE, 5.00, regular=9.99)])

    def test_options_compare_the_same_shopping(self):
        res = self.plan(self.three_shops(), "masło, kawa ziarnista, ser gouda, sól")
        self.assertEqual([(o.key, [s.store for s in o.stores], o.total, o.covered, o.items_total) for o in res.options], [
            ("one", [L], 68.0, 3, 4), ("two", [L, D], 53.0, 3, 4), ("cheapest", [L, N, D], 49.0, 3, 4)])
        self.assertEqual([o.extra_cost for o in res.options], [19.0, 4.0, 0.0])
        self.assertEqual([o.not_covered for o in res.options], [["sól"]] * 3)
        # Drugi sklep daje 15 zł, trzeci tylko 4 zł: przy domyślnym progu 10 zł polecamy dwa
        self.assertEqual([o.key for o in res.options if o.selected], ["two"])
        self.assertEqual({t.store for t in res.trips}, {L, D})

    def test_whole_basket_cost_is_comparable(self):
        """Suma sklepu z mniejszą liczbą produktów jest niższa, ale koszt całych zakupów maleje z każdym sklepem."""
        agent = self.agent_with([
            self.deal(L, BUTTER, 4.00, regular=7.00), self.deal(L, COFFEE, 50.00, regular=60.00),
            self.deal(D, CHEESE, 5.00, regular=20.00), self.deal(D, COFFEE, 55.00, regular=60.00)])
        for n in (1, 2):
            res = self.plan(agent, "masło, kawa ziarnista, ser gouda, sól", max_stores=n)
            totals = [o.basket_total for o in res.options]
            self.assertEqual(totals, sorted(totals, reverse=True))
            self.assertEqual({(o.compared, o.items_total, o.estimated) for o in res.options}, {(3, 4, False)})
            for o in res.options:
                self.assertAlmostEqual(o.extra_cost, o.basket_total - totals[-1])
            # Zakupy w sklepach z planu + pozycje "przy okazji" = kwota na karcie wariantu
            chosen = next(o for o in res.options if o.selected)
            outside = sum(p.outside_cost for p in res.plan if p.outside_cost is not None)
            self.assertAlmostEqual(chosen.basket_total, res.promo_total + outside)
        # Gazetka nie podaje zwykłej ceny kawy: kwota jest szacunkiem i to widać
        agent = self.agent_with([self.deal(L, BUTTER, 4.00), self.deal(D, COFFEE, 40.00)])
        one = self.plan(agent, "masło, kawa ziarnista", max_stores=1)
        self.assertEqual((one.options[0].estimated, one.options[-1].estimated, one.options[0].extra_cost), (True, False, None))
        self.assertEqual([p.outside_known for p in one.plan if not p.choice], [False])

    def test_only_one_shop_with_ordinary_prices(self):
        """„Moje sklepy” to tylko Lidl, a on podaje same zwykłe ceny: plan je pokazuje, zamiast pustej listy."""
        agent = self.agent_with([self.deal(L, BUTTER, 6.49).model_copy(update={"is_promo": False}), self.deal(D, BUTTER, 5.00)])
        res = self.plan(agent, "masło, sól", my_stores=[L])
        self.assertEqual([t.store for t in res.trips], [L])
        self.assertEqual((res.promo_count, res.regular_count, res.options[0].covered), (0, 1, 1))

    def test_max_stores_gives_the_full_plan_of_an_option(self):
        agent = self.three_shops()
        for limit, key, stores in ((1, "one", {L}), (2, "two", {L, D}), (3, "cheapest", {L, D, N})):
            res = self.plan(agent, "masło, kawa ziarnista, ser gouda", max_stores=limit)
            self.assertEqual({t.store for t in res.trips}, stores)
            chosen = next(o for o in res.options if o.selected)
            self.assertEqual((chosen.key, chosen.total), (key, res.promo_total))

    def test_no_repeated_options(self):
        agent = self.agent_with([self.deal(L, BUTTER, 4.00, regular=7.00), self.deal(D, BUTTER, 3.50, regular=7.00),
                                 self.deal(L, COFFEE, 40.00, regular=60.00)])
        res = self.plan(agent, "masło, kawa ziarnista")
        self.assertEqual([o.key for o in res.options], ["one"])      # 50 gr nie jest powodem do osobnej możliwości
        self.assertEqual((res.options[0].extra_cost, res.options[0].selected), (0.0, True))
        self.assertEqual([o.key for o in self.plan(agent, "masło, kawa ziarnista", max_stores=2).options if o.selected], ["one"])

    def test_missing_price_is_counted_from_a_leaflet_or_unknown(self):
        def options(regular):
            agent = self.agent_with([self.deal(L, BUTTER, 3.00, regular=8.00), self.deal(L, CHEESE, 4.00, regular=10.00),
                                     self.deal(D, COFFEE, 40.00, regular=regular)])
            return self.plan(agent, "masło, ser gouda, kawa ziarnista").options
        one = options(50.0)[0]
        self.assertEqual((one.stores[0].store, one.not_covered, one.extra_cost), (L, ["kawa ziarnista"], 10.0))
        one = options(None)[0]          # nikt nie podaje zwykłej ceny kawy: nie zgadujemy, ile się traci
        self.assertEqual((one.stores[0].store, one.extra_cost), (L, None))

    def test_one_shop_prefers_coverage_but_not_at_any_price(self):
        agent = self.agent_with([self.deal(L, BUTTER, 4.00, regular=5.00), self.deal(L, CHEESE, 5.00, regular=6.00),
                                 self.deal(L, COFFEE, 41.00, regular=60.00), self.deal(D, COFFEE, 39.00, regular=60.00)])
        self.assertEqual(self.plan(agent, "masło, ser gouda, kawa ziarnista", max_stores=1).trips[0].store, L)
        agent = self.agent_with([self.deal(L, BUTTER, 4.00, regular=5.00), self.deal(L, COFFEE, 80.00, regular=90.00),
                                 self.deal(D, COFFEE, 40.00, regular=60.00)])
        res = self.plan(agent, "masło, kawa ziarnista", max_stores=1)
        self.assertEqual(res.trips[0].store, D)
        self.assertIn("Inny sklep ma ich 2, ale wychodzi drożej", res.options[0].note)

    def test_unknown_regular_price_does_not_force_another_trip(self):
        # Dawniej każda promocja bez podanej ceny regularnej dokładała sklep do planu
        agent = self.agent_with([self.deal(L, COFFEE, 40.0, regular=60.0), self.deal(D, CHEESE, 5.0), self.deal(N, BUTTER, 4.0)])
        res = self.plan(agent, "kawa ziarnista, ser gouda, masło")
        self.assertEqual([t.store for t in res.trips], [L])
        self.assertEqual([p.status for p in res.plan], ["promo", "not_worth", "not_worth"])
        self.assertEqual(res.plan[1].status_note, "W promocji w Dino: 5,00 zł, ale dodatkowa wizyta się nie opłaca.")
        self.assertEqual([sk.known for sk in res.skipped_stores], [False, False])

    def test_default_threshold(self):
        self.assertEqual((DEFAULT_TRIP_VALUE, UserSettings().trip_value), (10.0, 10.0))
        db = self.agent_with([self.deal(L, BUTTER, 4.0)]).db
        db.save_settings(UserSettings(trip_value=3))
        self.assertEqual(db.get_settings().trip_value, 3)            # kto ustawił próg, ten go ma

    def test_stores_visited_anyway(self):
        agent = self.three_shops()
        res = self.plan(agent, "masło, kawa ziarnista, ser gouda", regular_stores=[D, N])
        self.assertEqual({t.store for t in res.trips}, {D, N})
        self.assertEqual([o.key for o in res.options if o.selected], ["two"])
        res = self.plan(agent, "sól", regular_stores=[D, N], max_stores=1)
        self.assertEqual((res.trips, res.options), ([], []))


class TestChoiceAgainstBruteForce(unittest.TestCase):
    def test_random_baskets(self):
        """_choose_stores kontra wszystkie przypisania pozycji do sklepów (gdy limit sklepów i kara za brak ceny też działają)."""
        agent = DealHunterAgent.__new__(DealHunterAgent)
        agent._usual_cost = lambda item, d, printed=False: d.promo_price if not d.is_promo else d.regular_price
        stores = [L, B, D, N]
        for seed in range(600):
            rng = random.Random(seed)
            grid = []
            for _ in range(rng.randint(1, 4)):
                row = {}
                for st in stores:
                    price, ordinary = rng.randint(100, 900) / 100, rng.random() < 0.25
                    regular = None if ordinary or rng.random() < 0.4 else round(price + rng.randint(0, 600) / 100, 2)
                    row[st] = SimpleNamespace(found=rng.random() < 0.6, calculated_price=price, store=st, matched_deal=SimpleNamespace(
                        promo_price=price, regular_price=regular, is_promo=not ordinary, without_app=False))
                grid.append(row)
            promos = [[m for m in row.values() if m.found and m.matched_deal.is_promo] for row in grid]
            if not any(promos):
                continue
            trip, limit = rng.choice([0, 1, 3, 10]), rng.choice([1, 2, 3])
            gap = rng.choice([0, GAP_COST])
            visited, _ = agent._choose_stores([None] * len(grid), grid, stores, [], trip, limit, gap)
            self.assertTrue(0 < len(visited) <= limit)

            def cost(chosen):
                total = max(0, len(chosen) - 1) * round(trip * 100)
                for row in grid:
                    found = [m for m in row.values() if m.found]
                    here = [round(m.calculated_price * 100) for m in found if m.store in chosen]
                    known = [round(c * 100) for m in found if (c := agent._usual_cost(None, m.matched_deal)) is not None]
                    if here:
                        total += min(here)
                    elif found:
                        total += round(gap * 100) + (min(known) if known else int(
                            min(round(m.calculated_price * 100) for m in found) / (1 - TYPICAL_DISCOUNT)))
                return total
            useful = [st for st in stores if any(row[st].found for row in grid)]
            sets = [c for n in range(1, limit + 1) for c in itertools.combinations(useful, n)]
            self.assertEqual(cost(visited), min(map(cost, sets)), f"seed {seed}")


class TestHonestNumbers(PlanCase):
    def test_ordinary_price_is_not_a_promotion(self):
        res = self.one([self.flagged(L, BUTTER, 6.49, conditions="cena regularna", is_promo=False)], "masło", regular_stores=[L])
        self.assertEqual((res.promo_count, res.regular_count, res.savings_vs_regular), (0, 1, 0))
        self.assertEqual((res.plan[0].status, res.plan[0].choice.calculated_price), ("regular", 6.49))
        self.assertIn("0 z 1 pozycji w promocji, 1 po cenie regularnej", res.recommendation)

    def test_ordinary_price_elsewhere_is_named(self):
        res = self.one([self.flagged(L, BUTTER, 6.49, is_promo=False)], "masło")
        # Same zwykłe ceny: jedna wizyta i tak jest za darmo, więc lepszy sklep z ceną niż pusty plan
        self.assertEqual(([t.store for t in res.trips], res.plan[0].status, res.promo_count, res.regular_count), ([L], "regular", 0, 1))
        # Mamy już swój sklep: po zwykłą cenę nie idzie się osobno, ale mówimy, gdzie jest
        res = self.one([self.flagged(L, BUTTER, 6.49, is_promo=False)], "masło", regular_stores=[D])
        self.assertEqual((res.trips, res.plan[0].status), ([], "regular"))
        self.assertEqual(res.plan[0].status_note, "Bez promocji. Zwykła cena w Lidlu: 6,49 zł.")
        self.assertEqual((res.plan[0].best_known.store, res.plan[0].outside_cost, res.plan[0].outside_known), (L, 6.49, True))

    def test_savings_against_the_lowest_price_of_30_days(self):
        res = self.one([self.flagged(L, BUTTER, 4.00, regular=9.00, low_30=5.00)], "2x masło")
        self.assertEqual((res.savings_vs_regular, res.trips[0].savings_vs_regular), (2.0, 2.0))

    def test_unconfirmed_offer_is_never_chosen(self):
        doubtful = self.flagged(L, BUTTER, 1.99, regular=9.00, unconfirmed=True)
        res = self.one([doubtful, self.deal(D, BUTTER, 4.99)], "masło")
        self.assertEqual((res.plan[0].choice.store, res.plan[0].alternatives), (D, []))
        res = self.one([doubtful], "masło")
        self.assertEqual((res.trips, res.plan[0].status, res.savings_vs_regular), ([], "none", 0))
        self.assertEqual(res.plan[0].status_note, "W Lidlu odczytaliśmy 1,99 zł, ale gazetka tego nie potwierdza. Sprawdź przy półce.")

    def test_sweets_mean_a_pack_not_a_kilogram(self):
        loose = [self.deal(st, name, price, raw_text=f"{name} 1 kg - {price:.2f} zł".replace(".", ","))
                 .model_copy(update={"sold_by_weight": True, "unit": "kg", "unit_price": price})
                 for st, name, price in ((D, "Cukierki Śnieżka kg", 19.65), (P, "Cukierki Brownie z wiśnią", 24.90))]
        agent = self.agent_with(loose + [self.deal(P, "Cukierki Choco Pszczółka 100 g", 3.49)])
        choice = self.plan(agent, "cukierki").plan[0].choice
        self.assertEqual((choice.store, choice.calculated_price), (P, 3.49))
        self.assertEqual(self.plan(agent, "1 kg cukierków").plan[0].choice.calculated_price, 19.65)

    def test_single_price_of_a_multi_buy_competes_with_big_packs(self):
        """Jeden "twaróg" to kostka 340 g po cenie jednej sztuki, a nie kilogram, który akurat jest w promocji bez warunku."""
        cube = self.flagged(S, "Twaróg półtłusty Krasnystaw 340 g", 5.49, regular=6.19, conditions="przy zakupie 2 szt.")
        res = self.one([cube, self.deal(N, "Twaróg półtłusty Garwolin 1 kg", 19.99, regular=24.99)], "twaróg")
        self.assertEqual((res.plan[0].choice.store, res.plan[0].choice.calculated_price), (S, 6.19))


class TestQuantities(PlanCase):
    def test_single_piece_price_of_a_multi_buy_offer(self):
        agent = self.agent_with([self.deal(D, "Mleko UHT 1,5% 1l", 1.89, "przy zakupie 6 szt.", regular=2.29),
                                 self.deal(P, "Mleko UHT 3,2% 1l", 2.99, "przy zakupie 3 szt.", regular=4.49)])
        choice = self.plan(agent, "3 mleko").plan[0].choice
        self.assertEqual((choice.store, choice.calculated_price), (D, 6.87))     # 3 × 2,29 bije "promocję" 3 × 2,99
        p = self.plan(agent, "mleko", regular_stores=[P]).plan[0]
        self.assertEqual((p.status, p.choice.calculated_price, p.bulk_tip.quantity), ("multi", 4.49, 3))

    def test_multi_buy_is_not_called_no_promotion(self):
        agent = self.agent_with([self.deal(D, "Mleko UHT 1,5% 1l", 1.89, "przy zakupie 6 szt."), self.deal(L, COFFEE, 40.0)])
        res = self.plan(agent, "mleko, kawa ziarnista")
        self.assertEqual(res.plan[0].status, "multi")
        self.assertEqual(res.plan[0].status_note, "Promocja w Dino dopiero od 6 szt.: po 1,89 zł.")
        self.assertNotIn("Bez promocji", res.recommendation)

    def test_status_does_not_contradict_the_plan(self):
        # Zwykła cena soku jest niższa niż "promocja" na inny sok: nie ma o czym mówić
        agent = self.agent_with([self.deal(P, "Sok jabłkowy Hortex 1l", 5.49, "przy zakupie 2 szt.", regular=6.99),
                                 self.deal(P, "Sok jabłkowy Ogród 1l", 1.99, "z aplikacją POLOmarket", regular=2.99)])
        p = self.plan(agent, "sok", no_app_stores=[P], regular_stores=[P]).plan[0]
        self.assertEqual((p.status, p.status_note, p.bulk_tip, p.choice.calculated_price), ("regular", None, None, 2.99))
        # Klient sam wybrał jeden sklep: nie mówimy, że wizyta w drugim się nie opłaca
        agent = self.agent_with([self.deal(L, COFFEE, 30.0, regular=60.0), self.deal(D, CHEESE, 5.0, regular=30.0)])
        notes = [p.status_note for p in self.plan(agent, "kawa ziarnista, ser gouda", max_stores=1).plan]
        self.assertEqual(notes, [None, "W promocji w Dino: 5,00 zł."])

    def test_eggs_in_packs_of_six_and_ten(self):
        agent = self.agent_with([self.deal(D, "Jaja świeże M ściółkowe 10szt", 8.99), self.deal(B, "Jaja ekologiczne 6 szt.", 10.50)])
        self.assertEqual(self.plan(agent, "jajka").plan[0].choice.store, D)

    def test_30_day_price_is_not_the_price_of_one_piece(self):
        deal = self.deal(N, "Woda Cisowianka 1,5 l", 1.95, "przy zakupie 6 szt.", regular=2.75)
        lowest = deal.model_copy(update={"raw_text": "*w odniesieniu do najniższej ceny z 30 dni przed obniżką: 2,75"})
        self.assertIsNone(single_version(lowest))
        printed = deal.model_copy(update={"raw_text": "Przy zakupie 1 szt.: 2,75 zł Najniższa cena z 30 dni: 2,75 zł"})
        self.assertEqual(single_version(printed).promo_price, 2.75)

    def test_points_offer_respects_its_limit(self):
        agent = self.agent_with([self.deal(S, "Masło ekstra Farm Milk 200g", 0.99, "z aplikacją Nasza Stokrotka, za 30 Płatków, limit 1 szt."),
                                 self.deal(P, BUTTER, 3.99)])
        hint, = self.plan(agent, "2x masło").plan[0].app_offers
        self.assertEqual(hint.text, "Za 30 Płatków z aplikacją Nasza Stokrotka: 4,98 zł zamiast 7,98 zł (limit 1 szt., reszta po 3,99 zł)")

    def test_limit_in_the_plan(self):
        app = "z aplikacją Nasza Stokrotka, limit 2 szt."
        agent = self.agent_with([self.deal(S, BUTTER, 3.00, app, regular=5.00)])
        p = self.plan(agent, "3x masło").plan[0]
        self.assertEqual((p.choice.calculated_price, p.status_note), (11.0, "W promocji najwyżej 2 szt., reszta po 5,00 zł."))
        # Bez znanej zwykłej ceny promocja z limitem nie wystarczy na całą ilość
        agent = self.agent_with([self.deal(S, BUTTER, 3.00, app), self.deal(D, BUTTER, 4.00)])
        self.assertEqual(self.plan(agent, "3x masło").plan[0].choice.store, D)

    def test_app_saving_respects_the_limit(self):
        agent = self.agent_with([self.deal(S, BUTTER, 1.00, "z aplikacją Nasza Stokrotka, limit 1 szt.", regular=5.00),
                                 self.deal(D, BUTTER, 5.00)])
        res = self.plan(agent, "4x masło", no_app_stores=[S])
        self.assertEqual([a.saving for a in res.app_savings], [4.0])       # nie 4 × 4 zł

    def test_no_silly_bulk_tips(self):
        beer = "Piwo jasne 0,5l"
        def tip(n, price=2.39, query="piwo"):
            agent = self.agent_with([self.deal(D, beer, price, f"przy zakupie {n} szt."), self.deal(D, beer, 3.50)])
            return self.plan(agent, query).plan[0].bulk_tip
        self.assertIsNone(tip(10))
        self.assertIsNone(tip(4))
        self.assertEqual(tip(3).quantity, 3)
        self.assertIsNone(tip(3, price=2.90))       # 8,70 zł zamiast 3,50 zł to już inne zakupy
        self.assertEqual(tip(6, query="4 piwo").quantity, 6)


class TestRightProduct(PlanCase):
    def chosen(self, query, *deals):
        choice = self.plan(self.agent_with([self.deal(*d) for d in deals]), query, trip_value=0).plan[0].choice
        return choice and choice.matched_deal.name

    def test_ordinary_variant(self):
        self.assertEqual(self.chosen("olej", (S, "OLEJ KUJAWSKI TŁOCZONY NA ZIMNO 250 ml", 7.98), (D, "Olej rzepakowy Kujawski 1l", 8.99)),
                         "Olej rzepakowy Kujawski 1l")
        self.assertIsNone(self.chosen("łosoś", (S, "IMITACJA KAWIORU ŁOSOSIA NICKAL 110 g", 7.99)))
        self.assertIsNone(self.chosen("300 g szynka", (D, "Szynka wieprzowa Drosed 110g", 1.85)))
        self.assertEqual(self.chosen("ziemniaki", (P, "Ziemniaki ugotowane parisienne 100 g", 0.99), (P, "Ziemniaki jadalne, 1 kg", 1.49)),
                         "Ziemniaki jadalne, 1 kg")

    def test_same_thing_different_words(self):
        self.assertEqual(self.chosen("udka z kurczaka", (P, "Udo z kurcząt 1 kg", 8.99)), "Udo z kurcząt 1 kg")
        self.assertIsNone(self.chosen("udka z kurczaka", (P, "Udo z indyka 1 kg", 8.99)))

    def test_bottle_size(self):
        small, big = (D, "Wódka Folk 0,5l 38%", 19.89), (N, "Wódka Krupnik 700 ml", 36.99)
        self.assertEqual(self.chosen("wódka 0,7l", small, big), big[1])
        self.assertEqual(self.chosen("2x wódka 0,7l", small, big), big[1])
        res = self.plan(self.agent_with([self.deal(*small)]), "wódka 0,7l")
        self.assertEqual(res.plan[0].choice.amount_note, "500 ml zamiast 700 ml")
        self.assertIn("500 ml zamiast 700 ml", res.recommendation)

    def test_dish_soap_in_grams_and_litres(self):
        agent = self.agent_with([self.deal(S, "PŁYN DO NACZYŃ LUDWIK 900 g", 6.49), self.deal(N, "Płyn do mycia naczyń Fairy 1,35 l", 13.49)])
        p = self.plan(agent, "płyn do naczyń").plan[0]
        self.assertEqual((p.choice.store, [a.store for a in p.alternatives]), (S, [N]))

    def test_hot_drink_is_not_coffee(self):
        cup = self.deal(StoreName.ZABKA, "Kawa", 6.50).model_copy(update={"unit": "l", "unit_price": 16.25})
        same, others = DealHunterAgent.same_kind("kawa", [cup, self.deal(L, COFFEE, 49.99)])
        self.assertEqual(([d.name for d in same], [d.name for d in others]), ([COFFEE], ["Kawa"]))


class TestDayInfo(PlanCase):
    def test_store_status(self):
        food = [self.deal(D, f"Ser gouda {n} g", 5.0 + n / 100) for n in range(100, 140)]
        agent = self.agent_with(food + [self.deal(L, BUTTER, 4.0), self.deal(B, "Szampon Elseve 400 ml", 14.99),
                                        self.flagged(N, BUTTER, 6.0, is_promo=False)])
        status = {s.store: s for s in day_info.store_status(agent, date(2026, 12, 21))}
        self.assertEqual({k.value: (s.status, s.food_offers) for k, s in status.items()},
                         {"Dino": ("ok", 40), "Lidl": ("partial", 1), "Biedronka": ("none", 0), "Netto": ("partial", 0)})
        self.assertEqual(status[B].note, "Nowej gazetki spożywczej jeszcze nie ma")
        self.assertEqual(status[N].note, "Gazetka podaje tylko zwykłe ceny, prawie bez promocji")
        # Mój sklep bez żadnych danych też ma status; w święto sklep jest zamknięty
        settings = UserSettings(my_stores=[StoreName.KAUFLAND])
        self.assertEqual([(s.store, s.status) for s in day_info.store_status(agent, date(2026, 12, 21), settings)],
                         [(StoreName.KAUFLAND, "none")])
        self.assertEqual({s.note for s in day_info.store_status(agent, date(2026, 12, 25))}, {"Zamknięte (Boże Narodzenie)"})

    def test_popular_has_real_offers(self):
        agent = self.agent_with([self.deal(L, BUTTER, 4.0), self.deal(D, BUTTER, 5.0), self.deal(D, "Sok jabłko banan 1l", 3.0),
                                 self.flagged(L, "Mleko UHT 3,2% 1l", 3.0, is_promo=False)])
        self.assertEqual(day_info.popular(agent, date(2026, 12, 21)),
                         [{"label": "Masło", "query": "masło", "emoji": "🧈", "offers": 2}])

    def test_every_store_has_a_locative(self):
        self.assertTrue(all(store_locative(s).startswith("w ") for s in StoreName))
        self.assertEqual((store_locative(S), store_locative(P)), ("w Stokrotce", "w POLOmarkecie"))

    def test_api(self):
        from fastapi.testclient import TestClient
        import api.app as api_module
        agent = self.agent_with([self.deal(L, BUTTER, 4.0, regular=8.0), self.deal(D, COFFEE, 40.0, regular=60.0)])
        with mock.patch.object(api_module, "db", agent.db), mock.patch.object(api_module, "agent", agent):
            client = TestClient(api_module.app)
            res = client.post("/api/basket", json={"query": "masło, kawa ziarnista", "max_stores": 1}).json()
            self.assertEqual([o["key"] for o in res["options"]], ["one", "two"])
            self.assertEqual([t["store"] for t in res["trips"]], ["Dino"])
            self.assertEqual({s["store"] for s in res["store_status"]}, {"Lidl", "Dino"})
            self.assertEqual(client.post("/api/basket", json={"query": "masło", "max_stores": 0}).status_code, 422)
            self.assertEqual([p["label"] for p in client.get("/api/popular").json()], ["Masło", "Kawa"])
            stats = client.get("/api/stats", params={"day": "2026-12-21"}).json()
            self.assertEqual({s["locative"] for s in stats["stores"]}, {"w Lidlu", "w Dino"})
            self.assertEqual(len(stats["store_status"]), 2)
            self.assertIn("store_status", client.get("/api/search", params={"q": "masło 200g"}).json())


if __name__ == "__main__":
    unittest.main()
