"""Ilości i ceny jednostkowe: opakowania na sztuki, towar na wagę, wielopaki, kaucja, opisy cen Dino."""
import unittest
from datetime import date

from agent.deal_hunter import is_app_condition, min_quantity, parse_amount
from db.database import Database
from extractor.dino_tiles import find_tiles, match_tile, tile_box, tile_terms
from extractor.normalizer import detect_deposit, extract_unit_and_quantity, pack_count
from extractor.ocr import OcrLine, OcrPage
from extractor.parser import DealParser
from models import Leaflet, StoreName
from scrapers.dino import page_offers
from tests.helpers import DealFixtures, setUpModule, tearDownModule  # noqa: F401


class PackTests(DealFixtures, unittest.TestCase):
    def test_free_piece_counts_only_in_full_sets(self):
        from agent.deal_hunter import set_size
        from models import BasketItemRequest, StoreName
        beer = self.deal(StoreName.DINO, "Piwo mocne 0,5l puszka", 2.36, conditions="3+1 gratis", regular=3.15)
        self.assertEqual(set_size(beer), 4)
        agent = self.agent_with([beer])
        for count, price in ((4, 9.44), (6, 15.74), (8, 18.88)):      # szósta puszka nie zmienia kompletu 3+1
            item = BasketItemRequest(query="piwo", quantity=count)
            self.assertEqual(agent.price_for_quantity(item, beer), price)
        self.assertIn("najwyżej 4 szt.", agent.limit_note(BasketItemRequest(query="piwo", quantity=6), beer))
        # "przy zakupie 4 szt." działa także na piątą i szóstą
        plain = beer.model_copy(update={"conditions": "przy zakupie 4 szt."})
        self.assertEqual(agent.price_for_quantity(BasketItemRequest(query="piwo", quantity=6), plain), 14.16)

    def test_pack_count(self):
        for text, count in [("Jaja świeże M ściółkowe 10szt", 10), ("Papier toaletowy, XXL 16 rolek", 16),
                            ("Papier toalet. rumiankowy Lavenda A8x150l 3w 18m", 8), ("Heineken 6 x 500 ml", 6),
                            ("Jaja ekologiczne 1 opak. - 6 szt.; 1,75 zł/szt.", 6), ("Piwo 4-pak 500 ml", 4),
                            ("Jaja\nLimit: 12 szt. na klienta", None), ("Kawa przy zakupie 2 szt.", None),
                            ("Baton 1 szt. - 2,49 zł, 6 szt. - 1,24 zł", None), ("Makaron 5 jaj. nitka 250g", None),
                            ("Herbata 20x2g", None), ("Brandy Metaxa 5* 0,7l", None)]:
            self.assertEqual(pack_count(text), count, text)

    def test_multipack_size(self):
        for text, size in [("Heineken Sześciosztuk, 6 x 500 ml", ("l", 3.0)), ("Woda 6 x 1,5 l", ("l", 9.0)),
                           ("Woda 6x15L", ("l", 9.0)), ("Piwo 4-pak 500 ml", ("l", 2.0)), ("Kasza 4x100g", ("kg", 0.4)),
                           ("Batony, 5-pak 290 g", ("kg", 0.29)), ("Drops 33,5g", ("kg", 0.0335)),
                           ("Pampers 5 11-17kg 32szt", ("szt.", 32.0)), ("Ręcznik pap. 500l", ("szt.", 1.0))]:
            unit, qty = extract_unit_and_quantity(text)
            self.assertEqual((unit, round(qty, 4)), size, text)
        self.assertEqual(self.raw("Heineken Sześciosztuk, 6 x 500 ml", 22.14).unit_price, 7.38)
        # Cena za jedną puszkę z 4-paka: rozstrzyga wydrukowana cena za litr
        self.assertEqual(self.raw("Piwo Okocim 4-pak 500 ml", 3.48, "przy zakupie 4-paka: 6,96 zł/l").unit_price, 6.96)

    def test_pack_count_is_stored(self):
        agent = self.agent_with([self.deal(StoreName.DINO, "Jaja świeże 10szt", 7.49)])
        self.assertEqual(agent.db.search_deals("jajka")[0].pack_count, 10)
        self.assertIsInstance(agent.db, Database)

    def test_deposit_is_a_note_not_a_condition(self):
        self.assertEqual(detect_deposit("1 L = 7,38 + kaucja 3,00 zł"), "+ kaucja 3,00 zł")
        self.assertEqual(detect_deposit("Cena nie zawiera kaucji."), "+ kaucja")
        d = self.raw("Piwo Lech 500 ml", 4.89, "Piwo Lech 500 ml 1 L = 9,78 + kaucja 0,50 zł")
        self.assertEqual((d.conditions, d.promo_price), ("+ kaucja 0,50 zł", 4.89))
        self.assertFalse(is_app_condition(d.conditions))
        self.assertEqual(min_quantity(d), 1)


class LooseGoodsTests(DealFixtures, unittest.TestCase):
    def test_one_kilogram_is_a_price_per_kg_for_loose_goods(self):
        loose = [("PAPRYKA CZERWONA 1 kg", ""), ("FILET Z PIERSI KURCZAKA 1 kg", ""), ("Karkówka wieprzowa", "Karkówka wieprzowa 1 kg"),
                 ("Szynka cygańska", "Szynka cygańska cena regularna: 14,99 zł/kg"), ("Gruszki", "Gruszki klasa I; cena za kg"),
                 ("Ziemniaki, 1 kg", "/ 1 kg Ziemniaki, 1 kg 1,99 zł/kg Buraki gotowane 1opak.")]
        packed = [("POMARAŃCZE 1 kg", "POMARAŃCZE 1 kg; siatka"), ("Pomarańcze 1 kg", "Pomarańcze 1 kg przed obniżką: 9,99/opak."),
                  ("Twaróg sernikowy 1kg", ""), ("Kawa ziarnista 1 kg", ""), ("Mintaj mrożony filet 1 kg", ""),
                  ("Kiwi klasa I; koszyk 1 kg", ""), ("Ziemniaki 2 kg", "")]
        for name, raw in loose:
            d = self.raw(name, 9.99, raw)
            self.assertTrue(d.sold_by_weight and d.unit_price == 9.99, name)
        for name, raw in packed:
            self.assertFalse(self.raw(name, 9.99, raw).sold_by_weight, name)

    def test_price_per_100g_from_printed_kilogram_price(self):
        d = self.raw("FILET NACINANY Z KARPIA", 5.99, "FILET NACINANY Z KARPIA ze skórą; mrożony; 59,90 zł/kg")
        self.assertEqual((d.sold_by_weight, d.unit_price), (True, 59.9))


class QuantityTests(DealFixtures, unittest.TestCase):
    def choice(self, query, *deals):
        agent = self.agent_with(list(deals))
        plan = agent.compare_basket(agent.parse_customer_query_to_items(query), day=date(2026, 12, 21)).plan[0]
        return plan.choice

    def check(self, query, deal, price, amount=None, note=None):
        c = self.choice(query, deal)
        self.assertEqual((c.calculated_price, c.amount, c.amount_note), (price, amount, note), query)

    def test_eggs(self):
        ten = self.deal(StoreName.ALDI, "Jaja ściółkowe M", 9.99, raw_text="Jaja ściółkowe M opak. 10 szt.")
        self.check("10 jajek", ten, 9.99, "1 opak.")
        self.check("30 jajek", ten, 29.97, "3 opak.")
        self.check("6 jajek", ten, 9.99, "1 opak.", "10 szt. zamiast 6 szt.")
        self.check("2 opakowania jajek", ten, 19.98, "2 opak.")
        self.check("2x jajka", ten, 19.98, "2 opak.")
        self.check("jajka", ten, 9.99)
        unknown = self.deal(StoreName.ALDI, "Jaja od kur z wolnego wybiegu", 9.99)
        self.check("20 jajek", unknown, 9.99, "1 opak.", "gazetka nie podaje, ile sztuk jest w opakowaniu")

    def test_cheapest_pack_per_egg(self):
        six = self.deal(StoreName.ZABKA, "Jaja ekologiczne 6 szt", 10.50)
        ten = self.deal(StoreName.ALDI, "Jaja ściółkowe 10 szt", 9.99)
        self.assertEqual(self.choice("10 jajek", six, ten).calculated_price, 9.99)
        # Dwa opakowania po 7,49 zł są tańsze niż 12 jajek po 1,75 zł — podpowiadamy to
        agent = self.agent_with([six, self.deal(StoreName.DINO, "Jaja świeże 10szt", 7.49, conditions="przy zakupie 2 opak.")])
        plan = agent.compare_basket(agent.parse_customer_query_to_items("10 jajek"), day=date(2026, 12, 21)).plan[0]
        self.assertEqual((plan.bulk_tip.quantity, plan.bulk_tip.total), (2, 14.98))

    def test_rolls_capsules_and_multipacks(self):
        paper = self.deal(StoreName.LIDL, "Papier toaletowy 16 rolek", 19.49)
        self.check("16 rolek papieru", paper, 19.49, "1 opak.")
        self.check("2x papier toaletowy", paper, 38.98, "2 opak.")
        self.check("40 kapsułek do prania", self.deal(StoreName.DINO, "Kapsułki do prania 24szt", 14.99), 29.98, "2 opak.",
                   "48 szt. zamiast 40 szt.")
        self.check("6 piw", self.deal(StoreName.LIDL, "Piwo Heineken 6 x 500 ml", 22.14), 22.14, "1 opak.")
        self.check("10 bułek", self.deal(StoreName.LIDL, "Bułka 80 g", 0.89), 8.9, "10 szt.")
        self.check("10 bułek", self.deal(StoreName.LIDL, "Bułki rustykalne 300 g", 4.99), 4.99, "1 opak.",
                   "gazetka nie podaje, ile sztuk jest w opakowaniu")

    def test_loose_goods_by_weight(self):
        sausage = self.deal(StoreName.DINO, "Kiełbasa Śląska", 22.99, raw_text="Kiełbasa Śląska 1 kg")
        self.check("300 g kiełbasy", sausage, 6.9, "0,3 kg")
        self.check("3 cytryny", self.deal(StoreName.STOKROTKA, "Cytryny 1 kg", 5.0), 1.8, "0,36 kg",
                   "licząc ok. 120 g na sztukę")
        self.check("300 g szynki", self.deal(StoreName.LIDL, "Szynka gotowana", 6.99), 6.99, "1 opak.",
                   "gazetka nie podaje wielkości opakowania")

    def test_amounts_without_pieces_keep_their_meaning(self):
        self.assertEqual(parse_amount("2 opakowania masła"), (2.0, None, "masła"))
        self.assertEqual(parse_amount("8 rolek papieru"), (8.0, "rolek", "papier toaletowy"))
        self.check("2x masło", self.deal(StoreName.LIDL, "Masło ekstra 200 g", 4.49), 8.98, "2 szt.")


def _page(*columns, extra=()):
    """Strona 1000x1400: kolumny (x, y, [linie]) drobnego druku i duże napisy (x, y, wysokość, tekst)."""
    lines = [OcrLine(x=x, y=y + 20 * i, w=200, h=18, text=t, conf=1.0)
             for x, y, texts in columns for i, t in enumerate(texts)]
    lines += [OcrLine(x=x, y=y, w=90, h=h, text=t, conf=1.0) for x, y, h, t in extra]
    return OcrPage(1000, 1400, lines)


WOSANA = (300, 600, ["Sok jabłkowy", "Wosana", "1 l", "Cena przy zakupie", "1 szt. - (2,49 zł", "Cena za szt.", "przy zakupie",
                     "6 szt. - €1,24 zł", "Najniższa cena", "z 30 dni przed", "obniżką: 1,85 zł"])
NEKTAR = (300, 1000, ["Nektar grejpfrut", "Tymbark", "1 l", "Cena przed", "obniżką: 5,99 zł", "Najniższa cena z 30 dni",
                      "przed obniżką: 5,49 zł"])


class DinoTileTests(unittest.TestCase):
    leaflet = Leaflet(id="dino_1", store=StoreName.DINO, title="t", source_url="x",
                      valid_from=date(2026, 12, 23), valid_to=date(2026, 12, 29))

    def offer(self, page, name, price, x=20, y=40):
        spot = {"id": 1, "ean": "1", "xPosition": x, "yPosition": y, "product": {"name": name, "price": price}}
        return page_offers([spot], 2, self.leaflet, page)[0]

    def test_price_for_several_pieces(self):
        # Duża cena 2,49 to "CENA BEZ PROMOCJI" (3+3 gratis), a cena z danych Dino działa od 6 sztuk
        page = _page(WOSANA, NEKTAR, extra=[(180, 520, 60, "249"), (180, 490, 25, "3+3"), (180, 960, 60, "499")])
        o = self.offer(page, "Sok jabłkowy Wosana 1l", 1.24)
        self.assertEqual((o["conditions"], o["regular_price"]), ("3+3 gratis", 2.49))
        x, y, w, h = (float(v) for v in o["box"].split(","))
        self.assertTrue(x <= 0.18 and y <= 0.372 and x + w >= 0.49 and y + h >= 0.57)       # opis razem z dużą ceną

    def test_price_before_reduction_is_not_the_30_day_minimum(self):
        o = self.offer(_page(WOSANA, NEKTAR, extra=[(180, 960, 60, "499")]), "Nektar czerwony grejpfrut Tymbark 1l", 4.99)
        self.assertEqual((o.get("conditions"), o["regular_price"]), (None, 5.99))

    def test_neighbours_condition_is_not_borrowed(self):
        page = _page(WOSANA, extra=[(180, 520, 60, "249")])
        o = self.offer(page, "Kawa mielona Jacobs 250g", 2.49, x=90, y=95)
        self.assertIsNone(o.get("conditions"))

    def test_misread_digit_is_fixed_with_unit_price(self):
        page = _page((300, 600, ["Napój Aqua Fruta", "1,5 l", "Cena przy zakupie", "1 szt. - 5,65 zł (2,43 zł/l)",
                                 "Cena za szt. przy zakupie", "3 szt. - 2,69 zł (1,79 zł/l)"]))
        tile = match_tile(page, find_tiles(page), "Napój niegaz. Aqua Fruta 1,5l", 2.69, None)
        self.assertEqual(tile_terms(tile, 2.69), (3, 3.65))
        self.assertTrue(tile_box(tile, page))

    def test_packs_dates_and_meat_from_the_counter(self):
        eggs = _page((300, 600, ["Jaja świeże", "10 szt. / 1 opak.", "Cena przy zakupie", "1 opak. - 8,99 zł",
                                 "Cena za opak. przy zakupie", "2 opak. - 7,49 zł", "* dostępne od 28.12."]))
        o = self.offer(eggs, "Jaja świeże M 10szt", 7.49)
        self.assertEqual((o["conditions"], o["valid_from"]), ("przy zakupie 2 opak.", date(2026, 12, 28)))
        period = _page(extra=[(200, 20, 30, "Promocja w terminie od 21.12. do 23.12.2026 r.")])
        o = self.offer(period, "Karkówka wieprzowa bez kości", 17.99)
        self.assertEqual((o["valid_from"], o["valid_to"]), (date(2026, 12, 21), date(2026, 12, 23)))
        deal = DealParser.parse_raw_deal(o, leaflet_id="dino_1", store=StoreName.DINO)
        self.assertEqual((deal.sold_by_weight, deal.unit_price), (True, 17.99))


if __name__ == "__main__":
    unittest.main()
