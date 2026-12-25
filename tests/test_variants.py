"""Warianty produktów: zwykły produkt zamiast odmiany, procent tłuszczu, zapisane warianty, literówki."""
import io
import unittest
from unittest import mock

from rich.console import Console

from extractor.fuzzy import find_best_typo_match
from extractor.normalizer import same_word
from extractor.ocr_fix import fix_lost_l
from extractor.variants import read_query, split_variants, with_preference
from models import StoreName, UserSettings
from tests.helpers import DealFixtures, setUpModule, tearDownModule  # noqa: F401

L, B, D = StoreName.LIDL, StoreName.BIEDRONKA, StoreName.DINO


class Base(DealFixtures, unittest.TestCase):
    def agent_for(self, *offers):
        """offers: (sklep, nazwa, cena[, warunki])"""
        return self.agent_with([self.deal(*o) for o in offers])

    def plan(self, agent, text, **kw):
        return agent.compare_basket(agent.parse_customer_query_to_items(text), **kw).plan[0]

    def chosen(self, agent, text):
        p = self.plan(agent, text)
        return p.choice.matched_deal.name if p.choice else None


class TestOrdinaryProduct(Base):
    def fits(self, query, *names):
        deals = [self.deal(L, n, 5.0) for n in names]
        return [d.name for d in split_variants(query, deals)[0]]

    def test_wine_colour_and_taste_come_from_description(self):
        from types import SimpleNamespace as Deal
        from extractor.variants import read_query, split_variants
        red = Deal(name="Wino Egri Bikavér 750 ml", raw_text="Węgry\nwytrawne", unit="l")
        white = Deal(name="Wino Landen Liebfraumilch 750 ml", raw_text="Niemcy\npółsłodkie", unit="l")
        unknown = Deal(name="Wino Juliano 750 ml", raw_text="Polska\npółsłodkie", unit="l")
        wines = [red, white, unknown]
        for query, fits in (("wino czerwone", [red]), ("białe wino", [white]), ("wino czerwone wytrawne", [red]),
                            ("wino półsłodkie", [white, unknown]), ("wino", wines)):
            self.assertEqual(split_variants(query, wines)[0], fits, query)
        self.assertEqual(read_query("cebula czerwona").wine, frozenset())

    def test_words_that_leaflets_do_not_print(self):
        from extractor.variants import read_query
        self.assertTrue(read_query("pizza mrożona").matches("Pizza Guseppe Dr.Oetker 335 g"))
        self.assertTrue(read_query("parówki dla dzieci").matches("Parówki Krakus 200 g"))
        self.assertFalse(read_query("kaszka dla dzieci").matches("Kasza jęczmienna perłowa"))
        self.assertTrue(read_query("kaszka").matches("Nestle Kaszka mleczno-ryżowa 230 g"))
        self.assertEqual(read_query("groszek mrożony").base, "groszek mrożony")      # tu to inny produkt

    def test_infant_formula_and_flavoured_sugar_are_not_the_ordinary_product(self):
        from extractor.variants import read_query
        self.assertFalse(read_query("mleko").matches("HIPP Bio Combiotik 2 mleko następne"))
        self.assertTrue(read_query("mleko następne").matches("HIPP Bio Combiotik 2 mleko następne"))
        self.assertFalse(read_query("cukier").matches("CUKIER SMAKOWY DELECTA 12-15 g"))
        self.assertTrue(read_query("cukier").matches("Cukier biały kryształ 1 kg"))

    def test_variant_with_polish_letters_in_query(self):
        from extractor.variants import read_query
        for query, name in (("kapusta pekińska", "Kapusta pekińska 1kg"), ("kapusta włoska", "Kapusta włoska kg"),
                            ("mąka żytnia", "Mąka żytnia typ 720 1 kg"), ("herbata miętowa", "Herbata miętowa Lipton")):
            self.assertTrue(read_query(query).matches(name), query)
        self.assertFalse(read_query("kapusta").matches("Kapusta pekińska 1kg"))

    def test_marked_variant_is_not_the_ordinary_product(self):
        cases = [
            ("mleko", "Mleko UHT 3,2% 1l", "Mleko odtłuszczone w proszku 400 g"),
            ("cukier", "Cukier biały 1kg", "Cukier puder 400 g"),
            ("jogurt", "Jogurt naturalny 400g", "Jogurt pitny truskawka 300 g"),
            ("ser", "Ser Tylżycki 150g", "Ser pleśniowy camembert 120g"),
            ("piwo", "Piwo Lech 0,5l 5% puszka", "Piwo Heineken 0,5l 0% but."),
            ("pasta do zębów", "Pasta do zębów Colgate", "Pasta do zębów dla dzieci Colgate"),
            ("śmietanka", "Śmietanka 30% 330ml", "Śmietana 18% 200g"),
        ]
        for query, ordinary, variant in cases:
            self.assertEqual(self.fits(query, variant, ordinary), [ordinary], query)

    def test_written_variant_is_found(self):
        self.assertEqual(self.fits("cukier puder", "Cukier puder 400 g"), ["Cukier puder 400 g"])
        self.assertEqual(self.fits("ser camembert", "Ser pleśniowy camembert 120g"), ["Ser pleśniowy camembert 120g"])
        self.assertEqual(self.fits("mleko w proszku", "Mleko UHT 1l", "Mleko w proszku 400 g"), ["Mleko w proszku 400 g"])

    def test_one_price_for_several_variants(self):
        name = "Piwo Heineken Original, 0.0% puszka"
        self.assertEqual(self.fits("piwo", name), [name])
        self.assertEqual(self.fits("piwo bezalkoholowe", name), [name])

    def test_similar_words_are_not_the_head(self):
        self.assertEqual(self.fits("cukierki", "Cukierki kokosowe 100 g"), ["Cukierki kokosowe 100 g"])
        self.assertEqual(self.fits("makaron", "Makaron kukurydziany 400 g"), ["Makaron kukurydziany 400 g"])

    def test_only_variant_on_promo_is_shown_as_related(self):
        p = self.plan(self.agent_for((D, "Cukier puder tuba 250g", 3.99)), "cukier")
        self.assertIsNone(p.choice)
        self.assertIsNone(p.bulk_tip)
        self.assertIn("Cukier puder", p.other_products[0])

    def test_bulk_tip_is_ordinary_product(self):
        agent = self.agent_for((L, "Mleko UHT 3,2% 1l", 3.49), (B, "Mleko odtłuszczone w proszku 400 g", 0.99, "przy zakupie 3 szt."),
                               (D, "Mleko UHT 2% 1l", 1.99, "przy zakupie 3 szt."))
        p = self.plan(agent, "mleko")
        self.assertEqual((p.choice.store, p.bulk_tip.store), (L, D))

    def test_ingredient_is_not_the_product(self):
        self.assertIsNone(self.chosen(self.agent_for((D, "Nerkowce z miodem i kokosem 200g", 11.69)), "miód"))
        agent = self.agent_for((D, "Miód wielokwiatowy 900 g", 24.95), (D, "Nerkowce z miodem i kokosem 200g", 11.69))
        self.assertEqual(self.chosen(agent, "miód"), "Miód wielokwiatowy 900 g")

    def test_search_puts_variants_in_other_products(self):
        agent = self.agent_for((L, "Mleko UHT 3,2% 1l", 3.49), (B, "Mleko w proszku 400 g", 0.99))
        same, others = agent.same_kind("mleko", agent.db.search_deals("mleko"))
        self.assertEqual([d.store for d in same + others], [L, B])
        self.assertEqual([d.store for d in agent.search_single_product("mleko")], [L])


class TestWrittenVariant(Base):
    def test_fat_percent_must_match(self):
        agent = self.agent_for((L, "Mleko UHT 3,2% 1l", 2.49), (B, "Mleko UHT 2% 1l", 3.49), (D, "Mleko Łaciate 1l", 1.99))
        self.assertEqual(self.chosen(agent, "mleko 2%"), "Mleko UHT 2% 1l")
        self.assertEqual(self.chosen(agent, "mleko 3,2%"), "Mleko UHT 3,2% 1l")
        self.assertEqual(self.chosen(agent, "2 l mleka 3,2%"), "Mleko UHT 3,2% 1l")
        p = self.plan(agent, "mleko 1,5%")
        self.assertIsNone(p.choice)
        self.assertEqual(len(p.other_products), 3)

    def test_unstated_percent_is_not_claimed(self):
        agent = self.agent_for((L, "Masło ekstra 200 g", 3.99), (B, "Masło ekstra 82% 200 g", 5.99))
        self.assertEqual(self.chosen(agent, "masło 82%"), "Masło ekstra 82% 200 g")
        self.assertEqual(self.chosen(agent, "masło"), "Masło ekstra 200 g")

    def test_percent_without_sign(self):
        agent = self.agent_for((L, "Mleko 1l", 3.0))
        parsed = [(i.quantity, i.unit, i.query) for i in agent.parse_customer_query_to_items(
            "mleko 3,2, śmietana 18, 2x masło 82, mleko 1,5 l, mleko 2")]
        self.assertEqual(parsed, [(1, None, "mleko 3,2%"), (1, None, "śmietana 18%"), (2, None, "masło 82%"),
                                  (1.5, "l", "mleko"), (2, None, "mleko")])

    def test_features_written_differently(self):
        for query, name in [("piwo bezalkoholowe", "Piwo Heineken 0,5l 0% but."), ("woda gazowana", "Woda gaz. mineral. 1,5l"),
                            ("woda niegazowana", "Woda niegaz. 1,5l"), ("cola zero", "Cola bez cukru 1l"),
                            ("ser żółty", "Ser gouda plastry 150g"), ("mleko bez laktozy", "Mleko bezlaktozowe 1l")]:
            self.assertTrue(read_query(query).matches(name), query)
        self.assertFalse(read_query("woda gazowana").matches("Woda niegaz. 1,5l"))
        self.assertFalse(read_query("mleko bez laktozy").matches("Mleko UHT 3,2% 1l"))
        self.assertFalse(read_query("ser żółty").matches("Ser feta 150g"))

    def test_words_and_brand(self):
        agent = self.agent_for((L, "Jaja z wolnego wybiegu 10szt", 11.99), (B, "Jaja ściółkowe 10szt", 7.99),
                               (L, "Kawa ziarnista Lavazza 1 kg", 69.99), (B, "Kawa ziarnista Tchibo 1 kg", 49.99))
        self.assertEqual(self.chosen(agent, "jajka z wolnego wybiegu"), "Jaja z wolnego wybiegu 10szt")
        self.assertEqual(self.chosen(agent, "kawa Lavazza"), "Kawa ziarnista Lavazza 1 kg")

    def test_diaper_size(self):
        agent = self.agent_for((D, "Pieluchomajtki 5 active baby 11-17kg Pampers 32szt", 42.95))
        self.assertIsNone(self.chosen(agent, "pampersy 4"))
        self.assertIsNotNone(self.chosen(agent, "pampersy 5"))
        self.assertIsNotNone(self.chosen(agent, "pampersy"))


class TestAuditFindings(Base):
    def test_typos_do_not_become_other_products(self):
        words = ["platki", "kaczka", "kaczki", "proszek", "piers", "swieze", "kurczak", "maslo", "bulki", "buraczki", "mleko"]
        for word, expected in [("opłatek", None), ("soczki", None), ("groszek", None), ("pieprz", None), ("świece", None),
                               ("kruczak", "kurczak"), ("msalo", "maslo"), ("mlkeo", "mleko"), ("bułek", "bulki"),
                               ("buraki", "buraczki")]:
            self.assertEqual(find_best_typo_match(word, words), expected, word)

    def test_correction_is_visible_in_plan(self):
        agent = self.agent_for((L, "Kurczak cały 1 kg", 9.99), (B, "Mleko w proszku 400 g", 5.0), (L, "Mleko 2% 1l", 3.0))
        res = agent.compare_basket(agent.parse_customer_query_to_items("kruczak, mlkeo 2%, kurczaka"))
        self.assertEqual([p.corrected_query for p in res.plan], ["kurczak", "mleko 2%", None])
        self.assertTrue(all(p.choice for p in res.plan))
        self.assertIn("„kruczak” – pokazujemy „kurczak”", res.recommendation)

    def test_alcoholic_mix_is_not_cola(self):
        agent = self.agent_for((StoreName.NETTO, "Ballantine's & Cola 330 ml", 8.99), (B, "Napój gazowany Coca-Cola, 2,5 l", 7.49))
        self.assertEqual(self.chosen(agent, "4 cola"), "Napój gazowany Coca-Cola, 2,5 l")

    def test_litres_show_bulk_tip(self):
        agent = self.agent_for((StoreName.POLOMARKET, "Mleko UHT 3,2% Wypasione", 2.99, "przy zakupie 3 szt."))
        p = self.plan(agent, "2 l mleka")
        self.assertIsNone(p.choice)
        self.assertEqual((p.bulk_tip.quantity, p.bulk_tip.each), (3, 2.99))

    def test_reference_can_be_bought_in_this_quantity(self):
        agent = self.agent_for((L, "Szampon Pantene 400 ml", 14.59, "przy zakupie 2 szt."), (B, "Szampon Elseve 1 l", 36.99))
        self.assertEqual(self.chosen(agent, "szampon"), "Szampon Elseve 1 l")

    def test_herring_glass_and_snack(self):
        agent = self.agent_for((D, "Filety śledziowe Marinus 200g mix", 5.89), (D, "Szklanka do whisky Krosno 300ml", 5.99),
                               (D, "Whisky Grants 0,7l 40%+ szklanki", 74.95), (L, "Bake Rolls pizza, czosnek", 3.99),
                               (L, "Pizza Guseppe", 12.99))
        self.assertEqual(self.chosen(agent, "śledzie"), "Filety śledziowe Marinus 200g mix")
        self.assertEqual([d.name for d in agent.search_single_product("whisky")], ["Whisky Grants 0,7l 40%+ szklanki"])
        self.assertEqual([d.name for d in agent.search_single_product("pizza")], ["Pizza Guseppe"])

    def test_ocr_lost_l(self):
        self.assertEqual(fix_lost_l("kosoś norweski, SATATKA, Kierbasa"), "łosoś norweski, SAŁATKA, Kiełbasa")
        for name in ("Maska do włosów", "Chrzan tarty", "Whisky Chivas Regal"):
            self.assertEqual(fix_lost_l(name), name)


class TestPreferences(Base):
    def setUp(self):
        self.agent = self.agent_for((L, "Mleko UHT 3,2% bez laktozy 1l", 4.99), (B, "Mleko UHT 3,2% 1l", 2.99),
                                    (B, "Kawa ziarnista Tchibo 1 kg", 49.99))
        self.db = self.agent.db
        self.db.save_settings(UserSettings(preferences={"mleko": "3,2% bez laktozy", "kawa": "Lavazza"}))

    def test_same_word(self):
        for a, b in [("mleka", "mleko"), ("jajek", "jajka"), ("cukru", "cukier"), ("bułek", "bułki"), ("maka", "mąka"), ("sera", "ser"), ("pomidorów", "pomidory")]:
            self.assertTrue(same_word(a, b), (a, b))
        for a, b in [("mak", "mąka"), ("cukierki", "cukier"), ("mleczko", "mleko"), ("serek", "ser"), ("kawior", "kawa")]:
            self.assertFalse(same_word(a, b), (a, b))

    def test_used_only_for_the_bare_word(self):
        items = self.agent.parse_customer_query_to_items("2 l mleka, mleko 2%, mleko zwykłe, kawę, kawa mielona")
        self.assertEqual([i.preference for i in items], ["3,2% bez laktozy", None, None, "Lavazza", None])
        self.assertEqual((items[0].query, items[0].wanted), ("mleka", "mleko 3,2% bez laktozy"))
        self.assertEqual(self.chosen(self.agent, "mleko zwykłe"), "Mleko UHT 3,2% 1l")

    def test_plan_shows_the_preference(self):
        res = self.agent.compare_basket(self.agent.parse_customer_query_to_items("mleko"))
        self.assertEqual(res.plan[0].choice.matched_deal.name, "Mleko UHT 3,2% bez laktozy 1l")
        self.assertIsNone(res.plan[0].preference_note)
        self.assertIn("mleko (Twój wariant: 3,2% bez laktozy)", res.recommendation)

    def test_missing_variant_is_said_and_ordinary_listed(self):
        res = self.agent.compare_basket(self.agent.parse_customer_query_to_items("kawa"))
        p = res.plan[0]
        self.assertIsNone(p.choice)
        self.assertEqual(p.preference_note, "Twojego wariantu (Lavazza) nie ma w promocji")
        self.assertIn("Tchibo", p.other_products[0])
        self.assertIn("Twojego wariantu (Lavazza) nie ma w promocji", res.recommendation)
        self.assertEqual(res.not_on_promo, ["kawa (Twój wariant: Lavazza)"])

    def test_with_preference_replaces_inflected_word(self):
        self.assertEqual(with_preference({"mleko": "2%"}, "mleka", "3,2%"), {"mleka": "3,2%"})
        self.assertEqual(with_preference({"mleko": "2%"}, "mleko", None), {})

    def test_api_keeps_preferences_when_omitted(self):
        from fastapi.testclient import TestClient
        import api.app as api_module
        with mock.patch.object(api_module, "db", self.db), mock.patch.object(api_module, "agent", self.agent):
            client = TestClient(api_module.app)
            res = client.put("/api/settings", json={"my_stores": ["Lidl"], "regular_stores": [], "trip_value": 5}).json()
            self.assertEqual(res["preferences"], {"mleko": "3,2% bez laktozy", "kawa": "Lavazza"})
            res = client.put("/api/settings", json={"my_stores": [], "preferences": {" Mleko ": "2%", "mleka": "1,5%", "ser": " "}}).json()
            self.assertEqual(res["preferences"], {"mleka": "1,5%"})
            self.assertEqual(client.put("/api/settings", json={"preferences": {"x": "y" * 99}}).status_code, 400)
            self.assertEqual(client.put("/api/settings", json={"preferences": {}}).json()["preferences"], {})
            found = client.get("/api/search", params={"q": "mleko 3,2% bez laktozy"}).json()
            self.assertEqual([d["store"] for d in found["deals"]], ["Lidl"])
            self.assertEqual([d["store"] for d in found["other_deals"]], ["Biedronka"])

    def cli(self, *args) -> str:
        from cli import main as cli_main
        out = io.StringIO()
        with mock.patch.object(cli_main, "console", Console(file=out, width=220)), \
                mock.patch.object(cli_main, "Database", lambda: self.db), mock.patch("sys.argv", ["cli", *args]):
            cli_main.main()
        return out.getvalue()

    def test_cli(self):
        self.assertIn("jajka → z wolnego wybiegu", self.cli("woli", "jajka", "z", "wolnego", "wybiegu"))
        self.cli("woli", "mleko", "-")
        self.assertEqual(self.db.get_settings().preferences, {"kawa": "Lavazza", "jajka": "z wolnego wybiegu"})
        self.assertIn("kawa → Lavazza", self.cli("woli"))
        self.cli("sklepy", "prog", "5")
        self.assertEqual(self.db.get_settings().preferences["kawa"], "Lavazza")
        self.assertIn("Twojego wariantu (Lavazza) nie ma", self.cli("basket", "kawa"))


if __name__ == "__main__":
    unittest.main()
