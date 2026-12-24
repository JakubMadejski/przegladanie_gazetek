"""„Najlepsze w tym tygodniu”: tylko obniżki, które da się sprawdzić."""
import io
import unittest
from datetime import date, timedelta
from unittest import mock

from agent.best_deals import best_deals, full_name
from models import StoreName
from tests.helpers import DealFixtures, setUpModule, tearDownModule  # noqa: F401  ("dziś" = 21.12.2026)

DAY = date(2026, 12, 21)
POLO, LIDL, DINO, ZABKA = StoreName.POLOMARKET, StoreName.LIDL, StoreName.DINO, StoreName.ZABKA


class BestDealsTest(DealFixtures, unittest.TestCase):

    def printed(self, name, promo, regular, percent=None, store=POLO, conditions=None, extra="", label="cena regularna"):
        """Oferta z opisem jak w gazetce POLOmarketu: cena regularna z procentem obniżki."""
        percent = int((1 - promo / regular) * 100) if percent is None else percent
        price = f"{regular:.2f}".replace(".", ",")
        text = f"{name} {extra} {label}: {price} zł/szt., {percent}% taniej"
        d = self.deal(store, name, promo, conditions=conditions, regular=regular, raw_text=text)
        return d.model_copy(update={"valid_from": DAY, "valid_to": DAY + timedelta(days=3)})

    def names(self, deals, day=DAY, **kwargs):
        return [o.name for o in best_deals(self.agent_with(deals), day, **kwargs)]

    def past_price(self, agent, deal, price, days_ago=7, **changes):
        old = deal.model_copy(update={"promo_price": price, "unit_price": None, "valid_from": DAY - timedelta(days=days_ago),
                                      "valid_to": DAY - timedelta(days=days_ago - 5), **changes})
        agent.db.record_prices([old], seen=old.valid_from)

    # ---------- obniżka z gazetki ----------

    def test_reason_and_labels(self):
        [o] = best_deals(self.agent_with([self.printed("Kawa mielona Jacobs 250 g", 16.99, 25.99)]), DAY)
        self.assertEqual((o.price_label, o.regular_label, o.discount), ("16,99 zł", "25,99 zł", 34))
        self.assertEqual(o.reasons, ["−34%"])
        self.assertEqual(o.kind, "Kawa i herbata")

    def test_printed_percent_must_match(self):
        """Winogrona: OCR wziął cenę melona obok (6,99), a druk mówi 20% — oferta odpada."""
        self.assertEqual(self.names([self.printed("Winogrono ciemne", 6.99, 9.99, percent=20)]), [])

    def test_regular_price_has_to_be_printed_at_the_offer(self):
        """Dino: cena regularna wzięta z sąsiedniego kafelka (67,49 zamiast 37,49) nie stoi w opisie oferty."""
        d = self.deal(DINO, "Bombonierka Merci 400g", 29.99, regular=67.49, raw_text="Bombonierka Merci 400g 29.99 zł (EAN 1)")
        self.assertEqual(self.names([d]), [])

    def test_too_good_to_be_true(self):
        self.assertEqual(self.names([self.printed("Kawa mielona Jacobs 250 g", 5.99, 25.99)]), [])
        self.assertEqual(self.names([self.printed("Kawa mielona Jacobs 250 g", 23.99, 25.99)]), [])   # zaledwie −7%

    def test_half_price_needs_second_confirmation(self):
        d = self.printed("Kawa mielona Tchibo 250 g", 13.99, 29.99)
        unsure = d.model_copy(update={"raw_text": "Kawa mielona Tchibo 250 g cena regularna: 29,99 zł"})
        self.assertEqual(len(self.names([d])), 1)
        self.assertEqual(self.names([unsure]), [])

    def test_lowest_price_of_last_30_days(self):
        text = "Śmietana 12% Krasula 400g Cena przed obniżką: 5,39 zł Najniższa cena z 30 dni przed obniżką: {} zł"
        d = self.printed("Śmietana 12% Krasula 400g", 2.95, 5.39)
        self.assertEqual(self.names([d.model_copy(update={"raw_text": text.format("1,95")})]), [])
        [o] = best_deals(self.agent_with([d.model_copy(update={"raw_text": text.format("3,99")})]), DAY)
        self.assertEqual((o.regular_label, o.discount), ("3,99 zł", 26))
        self.assertIn("taniej niż przez ostatnie 30 dni", o.reasons)

    def test_unit_price_reveals_misread_price(self):
        """Almette 4,80 odczytane jako 4,30: obok stoi „150 g; 32,00 zł/kg”."""
        extra = "150 g; 32,00 zł/kg cena poza zestawem: 6,99 zł; 46,60 zł/kg przy zakupie 2 szt."
        good, bad = (self.printed("Ser Almette 150 g", p, 6.99, conditions="przy zakupie 2 szt.", extra=extra)
                     for p in (4.80, 4.30))
        self.assertEqual(len(self.names([good])), 1)
        self.assertEqual(self.names([bad]), [])

    def test_conditions_must_agree_with_print(self):
        ok = self.printed("Mleko UHT 3,2%", 2.99, 4.49, conditions="przy zakupie 3 szt.", extra="PRZY ZAKUPIE 3 SZT.")
        misread = self.printed("Mleko UHT 3,2%", 2.99, 4.49, conditions="przy zakupie 7 szt.", extra="PRZY ZAKUPIE 7,50 zł 2 SZT.")
        missing = self.printed("Mleko UHT 3,2%", 2.99, 4.49, extra="cena poza zestawem: 4,49 zł PRZY ZARUPIE 2 SZT.")
        no_card = self.printed("Mleko UHT 3,2%", 2.99, 4.49, extra="CENA Z APLIKACJĄ LUB POLOKARTĄ").model_copy(
            update={"conditions": None})
        self.assertEqual([len(self.names([d])) for d in (ok, misread, missing, no_card)], [1, 0, 0, 0])

    def test_price_per_kg_label(self):
        d = self.printed("Karkówka wieprzowa", 14.99, 21.99)
        d.raw_text = "Karkówka wieprzowa cena regularna: 21,99 zł/kg, 31% taniej"
        [o] = best_deals(self.agent_with([d]), DAY)
        self.assertEqual((o.price_label, o.regular_label), ("14,99 zł/kg", "21,99 zł/kg"))

    # ---------- historia i inne sklepy ----------

    def test_history_proves_discount_without_regular_price(self):
        d = self.printed("Pomarańcze deserowe", 1.99, 9.99).model_copy(update={
            "regular_price": None, "discount_percent": None, "raw_text": "Pomarańcze deserowe 1,99"})
        agent = self.agent_with([d])
        self.assertEqual(best_deals(agent, DAY), [])
        self.past_price(agent, d, 2.99, days_ago=20)
        [o] = best_deals(agent, DAY)
        self.assertEqual(o.reasons, ["−33% od poprzedniej gazetki", "najniższa cena od 2 tyg."])

    def test_was_cheaper_recently_or_will_be_soon(self):
        d = self.printed("Podudzie z kurcząt", 8.99, 11.99)
        before, soon = self.agent_with([d]), self.agent_with([d])
        self.past_price(before, d, 7.99)
        self.past_price(soon, d, 7.99, valid_from=DAY + timedelta(days=2), valid_to=DAY + timedelta(days=5))
        self.assertEqual((best_deals(before, DAY), best_deals(soon, DAY)), ([], []))

    def test_regular_price_implausible_against_history(self):
        d = self.printed("Masło ekstra Mlekovita 200 g", 5.99, 15.99)
        agent = self.agent_with([d])
        self.assertEqual(len(best_deals(agent, DAY)), 1)
        self.past_price(agent, d, 6.49)
        self.assertEqual(best_deals(agent, DAY), [])

    def test_regular_price_implausible_against_other_store(self):
        d = self.printed("Masło ekstra Mlekovita 200 g", 5.99, 15.99)
        other = self.deal(LIDL, "Masło ekstra Mlekovita 200 g", 6.49)
        self.assertEqual(self.names([d, other]), [])

    def test_cheaper_in_another_of_my_stores(self):
        d = self.printed("Masło ekstra Mlekovita 200 g", 5.99, 8.99)
        other = self.deal(LIDL, "Masło ekstra Mlekovita 200 g", 4.99)
        agent = self.agent_with([d, other])
        self.assertEqual(best_deals(agent, DAY), [])
        agent.db.save_settings(agent.db.get_settings().model_copy(update={"my_stores": [POLO]}))
        self.assertEqual(len(best_deals(agent, DAY)), 1)

    # ---------- co w ogóle pokazujemy ----------

    def test_kinds(self):
        deals = [self.printed(n, 6.99, 9.99) for n in
                 ("Piwo Żywiec 0,5 l", "Zabawka maskotka", "/ 1 opak", "Karma dla psa Pedigree", "Płyn do naczyń Ludwik")]
        self.assertEqual(self.names(deals), ["Płyn do naczyń Ludwik"])

    def test_day_store_and_closed_shops(self):
        polo, zabka = self.printed("Masło ekstra 200 g", 5.99, 8.99), self.printed("Jogurt naturalny Primo", 1.99, 2.99, store=ZABKA)
        late = polo.model_copy(update={"valid_from": DAY + timedelta(days=1)})
        self.assertEqual(self.names([late]), [])
        self.assertEqual(self.names([polo, zabka], day=date(2026, 12, 24)), ["Jogurt naturalny Primo"])   # Wigilia: tylko Żabka
        agent = self.agent_with([polo, zabka])
        agent.db.save_settings(agent.db.get_settings().model_copy(update={"my_stores": [POLO]}))
        self.assertEqual([o.name for o in best_deals(agent, DAY)], ["Masło ekstra 200 g"])

    def test_wanted_first(self):
        deals = [self.printed("Kawa mielona Jacobs 250 g", 16.99, 25.99), self.printed("Ketchup Roleski 465 g", 5.99, 6.99),
                 self.printed("Karma dla psa Pedigree 1 kg", 7.99, 9.99)]
        agent = self.agent_with(deals)
        self.assertEqual([o.name for o in best_deals(agent, DAY)], ["Kawa mielona Jacobs 250 g"])
        agent.db.save_list("Co tydzień", "ketchup, chleb")
        agent.add_watch("karma dla psa", 8.0)
        offers = best_deals(agent, DAY)
        self.assertEqual({o.name for o in offers[:2]}, {"Ketchup Roleski 465 g", "Karma dla psa Pedigree 1 kg"})
        self.assertTrue(all(o.reasons[0] == "z Twojej listy" for o in offers[:2]))
        self.assertIsNone(offers[2].wanted)
        agent.add_watch("karma dla psa", 5.0)   # powyżej limitu klienta to nie okazja dla niego
        self.assertNotIn("Karma dla psa Pedigree 1 kg", [o.name for o in best_deals(agent, DAY)])

    def test_flavours_grouped(self):
        deals = [self.printed("Dżem truskawkowy Łowicz 280 g", 4.99, 6.99), self.printed("Dżem malinowy Łowicz 280 g", 4.99, 6.99),
                 self.printed("Dżem truskawkowy Łowicz 280 g", 4.99, 6.49, store=LIDL)]
        [o] = best_deals(self.agent_with(deals), DAY)
        self.assertEqual({(a.store, a.name) for a in o.also},
                         {(POLO, "Dżem malinowy Łowicz 280 g"), (LIDL, "Dżem truskawkowy Łowicz 280 g")})

    def test_last_day(self):
        [o] = best_deals(self.agent_with([self.printed("Masło ekstra 200 g", 5.99, 8.99)]), DAY + timedelta(days=2))
        self.assertFalse(o.last_day)
        d = self.printed("Masło ekstra 200 g", 5.99, 8.99).model_copy(update={"valid_to": DAY})
        [o] = best_deals(self.agent_with([d]), DAY)
        self.assertTrue(o.last_day and o.reasons[-1] == "ostatni dzień")

    def test_brand_from_description(self):
        d = self.deal(LIDL, "KAWA MIELONA", 27.99, raw_text="KAWA MIELONA JACOBS KRÖNUNG 500 g; 55,98 zł/kg")
        self.assertEqual(full_name(d), "KAWA MIELONA JACOBS KRÖNUNG")

    def test_api_and_cli(self):
        import api.app as app
        from cli.best_cmd import handle_best
        from rich.console import Console
        agent = self.agent_with([self.printed("Kawa mielona Jacobs 250 g", 16.99, 25.99)])
        with mock.patch.object(app, "agent", agent):
            data = app.best_offers(day=None, limit=20)
        self.assertEqual((data["day"], data["closed"]), ("2026-12-21", None))
        self.assertEqual(data["offers"][0]["deal"]["promo_price"], 16.99)
        out = io.StringIO()
        with mock.patch("cli.best_cmd.console", Console(file=out, width=200)):
            handle_best(agent)
        self.assertIn("Kawa mielona Jacobs", out.getvalue())


if __name__ == "__main__":
    unittest.main()
