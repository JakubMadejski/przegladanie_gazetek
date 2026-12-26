"""Wybór silnika OCR, cache wyników różnych silników, składanie cen z RapidOCR i hasło do strony.

Testy nie potrzebują ani Vision, ani RapidOCR.
"""
import base64
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from extractor import ocr
from extractor.ocr import OcrLine, OcrPage, OcrUnavailable, engine_name, ocr_image, ocr_region
from extractor.ocr_rapidocr import RawLine, assemble, clean_text, looks_like_price, pick_price


def env(value=None):
    """GAZETKI_OCR ustawione na `value` albo usunięte."""
    if value is None:
        patched = {k: v for k, v in os.environ.items() if k != "GAZETKI_OCR"}
        return mock.patch.dict(os.environ, patched, clear=True)
    return mock.patch.dict(os.environ, {"GAZETKI_OCR": value})


def machine(platform, *modules):
    """Udaje komputer z danym systemem i zainstalowanymi pakietami OCR."""
    stack = mock.patch.multiple(ocr, _installed=lambda m: m in modules)
    return stack, mock.patch.object(ocr.sys, "platform", platform)


class EngineChoiceTest(unittest.TestCase):
    def choose(self, platform, *modules, setting=None):
        a, b = machine(platform, *modules)
        with a, b, env(setting):
            return engine_name()

    def test_auto(self):
        self.assertEqual(self.choose("darwin", "Vision", "rapidocr"), "vision")
        self.assertEqual(self.choose("darwin", "rapidocr"), "rapidocr")
        self.assertEqual(self.choose("linux", "rapidocr"), "rapidocr")
        self.assertEqual(self.choose("linux", "rapidocr", setting="auto"), "rapidocr")

    def test_setting_wins(self):
        self.assertEqual(self.choose("darwin", "Vision", "rapidocr", setting=" RapidOCR "), "rapidocr")

    def test_clear_message_without_engine(self):
        with self.assertRaisesRegex(OcrUnavailable, "requirements-ocr-linux.txt"):
            self.choose("linux")
        with self.assertRaisesRegex(OcrUnavailable, "requirements.txt"):
            self.choose("darwin")
        with self.assertRaisesRegex(OcrUnavailable, "GAZETKI_OCR=tesseract"):
            self.choose("linux", "rapidocr", setting="tesseract")

    def test_vision_outside_macos(self):
        with mock.patch.object(ocr.sys, "platform", "linux"), self.assertRaisesRegex(OcrUnavailable, "tylko na macOS"):
            ocr._load_vision()


class OcrCacheTest(unittest.TestCase):
    """<obraz>.ocr.json pamięta silnik; wyniki Vision są dobre wszędzie, inne tylko dla swojego silnika."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.image = Path(tmp.name) / "page-001.jpg"
        self.image.write_bytes(b"obraz")
        self.cache = Path(tmp.name) / "page-001.jpg.ocr.json"

    def write(self, text, engine=None):
        data = {"width": 10, "height": 20, "lines": [
            {"x": 1, "y": 2, "w": 3, "h": 4, "text": text, "conf": 1.0}]}
        self.cache.write_text(json.dumps({**data, **({"engine": engine} if engine else {})}), encoding="utf-8")

    def read(self, current):
        """Odczyt strony, gdy bieżącym silnikiem jest `current` (None = żaden nie działa)."""
        def fake_run(path):
            return OcrPage(10, 20, [OcrLine(1, 2, 3, 4, "nowy", 0.9)]), current
        choice = {"side_effect": OcrUnavailable("brak")} if current is None else {"return_value": current}
        with mock.patch.object(ocr, "engine_name", **choice), mock.patch.object(ocr, "_run", side_effect=fake_run) as run:
            page = ocr_image(self.image)
        self.assertEqual(page.path, self.image)
        return page.lines[0].text, run.called

    def test_old_vision_cache_is_never_redone(self):
        for current in ("vision", "rapidocr", None):
            self.write("stary")
            self.assertEqual(self.read(current), ("stary", False))

    def test_other_engine_cache(self):
        self.write("stary", "rapidocr")
        self.assertEqual(self.read("rapidocr"), ("stary", False))
        self.assertEqual(self.read("vision"), ("nowy", True))
        self.assertEqual(json.loads(self.cache.read_text(encoding="utf-8"))["engine"], "vision")

    def test_cache_without_any_engine_is_used_with_warning(self):
        self.write("stary", "rapidocr")
        with self.assertLogs("extractor.ocr", "WARNING"):
            self.assertEqual(self.read(None), ("stary", False))

    def test_new_result_remembers_engine(self):
        self.assertEqual(self.read("rapidocr"), ("nowy", True))
        self.assertEqual(json.loads(self.cache.read_text(encoding="utf-8"))["engine"], "rapidocr")

    def test_region_is_not_reread_by_rapidocr(self):
        with env("rapidocr"):
            self.assertEqual(ocr_region(self.image, (0, 0, 5, 5)), [])

    def test_region_is_read_once(self):
        """Kolejne odświeżenie tej samej gazetki nie powtarza OCR wycinków, a wynik strony zostaje bez zmian."""
        self.write("stary")
        line = OcrLine(1, 2, 3, 4, "7,99", 1.0)
        with mock.patch("extractor.ocr._read_region", return_value=[line]) as read:
            for _ in range(2):
                self.assertEqual(ocr_region(self.image, (0, 0, 5, 5), 2), [line])
            ocr._crops.clear()                       # nowe uruchomienie programu
            self.assertEqual(ocr_region(self.image, (0, 0, 5, 5), 2), [line])
            self.assertEqual(read.call_count, 1)
            ocr_region(self.image, (0, 0, 5, 5), 3)
            self.assertEqual(read.call_count, 2)
        self.assertEqual(self.read("vision"), ("stary", False))
        self.assertEqual([f.name for f in self.image.parent.glob("*.part")], [])

    def test_region_of_other_picture_is_not_saved(self):
        with mock.patch("extractor.ocr._read_region", return_value=[]):
            self.assertEqual(ocr_region(self.image, (0, 0, 5, 5)), [])
        self.assertFalse(self.cache.exists())


class RapidOcrPricesTest(unittest.TestCase):
    """Przykłady z prawdziwych gazetek: (model ogólny, model cen) → cena wydrukowana na stronie."""

    def test_which_lines_are_prices(self):
        for text in ("1999", "4991k", "19,99", "18°9 zł"):
            self.assertTrue(looks_like_price(text), text)
        for text in ("Masło 200 g", "500 g", "-30%", "2+1", "1 kg = 19,95", "9"):
            self.assertFalse(looks_like_price(text), text)

    def test_two_readings(self):
        cases = [("199", "1999", "1999"),      # zgubione grosze: model cen ma rację
                 ("4991", "499", "499"),       # "zł" doklejone jako cyfra
                 ("0990", "0999", "099"),
                 ("2491", "2491", "249"),      # ceny na ,91 nie istnieją, a zgodne 29,90 już tak
                 ("2990", "2990", "2990"),
                 ("3990", "39", "399"),        # drugi odczyt to nie cena
                 ("74.9k", "749", "749"),
                 ("13991", "139", "1399"),
                 ("39900", "3990", "399"),     # zero po "zł"
                 ("240", "2490", "249"),
                 ("1499", "14,99", "14,99"),   # przecinek rozstrzyga
                 ("7 99", "799", "799"),
                 ("1499", "149%", "1499")]     # odczyt drugiego modelu to nie cena
        for first, second, expected in cases:
            self.assertEqual(pick_price((first, 0.9), (second, 0.9))[0], expected, (first, second))

    def test_no_price_when_models_differ_tenfold(self):
        """"2999" i "299": raz było to 29,99, raz 2,99 — zostawiamy ofertę bez ceny zamiast zgadywać."""
        self.assertIsNone(pick_price(("2999", 0.9), ("299", 0.9)))
        self.assertEqual(assemble([RawLine(0, 0, 50, 40, ("2999", 0.9), ("299", 0.9))]), [])

    def test_parser_does_not_reread_uncertain_price(self):
        self.assertGreaterEqual(pick_price(("199", 0.9), ("1999", 0.9))[1], 0.6)

    def test_chinese_leftovers(self):
        self.assertEqual(clean_text("549%日"), "549")
        self.assertEqual(clean_text("29.99/元"), "29.99/")
        self.assertEqual(clean_text("-30%"), "-30%")
        self.assertEqual(clean_text("Żółta gęś"), "Żółta gęś")

    def test_glued_labels(self):
        self.assertEqual(clean_text("przedobniżką/"), "przed obniżką/")
        self.assertEqual(clean_text("cenaprzed obniżką, pozapromocją:"), "cena przed obniżką, poza promocją:")
        self.assertEqual(clean_text("Przyzakupie 2 szt. Limitdzienny 3"), "Przy zakupie 2 szt. Limit dzienny 3")
        self.assertEqual(clean_text("Sprzedaż przypraw"), "Sprzedaż przypraw")

    def test_split_price_is_joined(self):
        lines = assemble([RawLine(100, 100, 150, 200, ("6", 0.9)), RawLine(145, 102, 190, 150, ("50*", 0.8)),
                          RawLine(400, 100, 700, 120, ("Baton 50 g", 0.99))])
        self.assertEqual([l.text for l in lines], ["6,50", "Baton 50 g"])
        self.assertEqual((lines[0].cx, lines[0].cy, lines[0].conf), (145, 150, 0.8))

    def test_boxes_are_tightened_to_vision_size(self):
        text, price = assemble([RawLine(100, 100, 300, 150, ("Masło extra", 0.9)),
                                RawLine(100, 200, 200, 300, ("499", 0.9), ("499", 0.9))])
        self.assertEqual((text.w, text.h, text.cy), (194, 41, 124.5))
        self.assertEqual((price.w, price.h, price.cx, price.cy), (84, 70, 150, 250))

    def test_distant_numbers_stay_separate(self):
        lines = assemble([RawLine(100, 100, 150, 200, ("6", 0.9)), RawLine(300, 102, 345, 150, ("50", 0.8))])
        self.assertEqual(len(lines), 2)


class PdfWithoutMacTest(unittest.TestCase):
    def test_clear_message_without_pypdfium2(self):
        from scrapers import pdf_pages
        with mock.patch.object(pdf_pages.sys, "platform", "linux"), \
                mock.patch.dict("sys.modules", {"pypdfium2": None}), \
                self.assertRaisesRegex(OcrUnavailable, "requirements-ocr-linux.txt"):
            pdf_pages.pdf_page_count(Path("gazetka.pdf"))


class PasswordTest(unittest.TestCase):
    def get(self, password=None, sent=None):
        from fastapi.testclient import TestClient
        import api.app as api_module
        headers = {}
        if sent is not None:
            headers["Authorization"] = "Basic " + base64.b64encode(f"ktos:{sent}".encode()).decode()
        with mock.patch.dict(os.environ, {"GAZETKI_HASLO": password or ""}):
            return TestClient(api_module.app).get("/", headers=headers)

    def test_open_without_setting(self):
        self.assertEqual(self.get().status_code, 200)

    def test_password_required(self):
        denied = self.get("zażółć:gęślą")
        self.assertEqual(denied.status_code, 401)
        self.assertTrue(denied.headers["www-authenticate"].startswith("Basic"))
        self.assertEqual(self.get("zażółć:gęślą", "zażółć").status_code, 401)
        self.assertEqual(self.get("zażółć:gęślą", "zażółć:gęślą").status_code, 200)

    def test_broken_header(self):
        from api.password import password_ok
        for header in ("", "Basic", "Basic ###", "Bearer abc", "Basic " + base64.b64encode(b"bez dwukropka").decode()):
            self.assertFalse(password_ok(header, "haslo"), header)


class ServerSyncTest(unittest.TestCase):
    def test_next_run(self):
        from deploy.codzienny_sync import next_run, parse_time
        self.assertEqual(parse_time("7:30"), (7, 30))
        self.assertEqual(next_run(datetime(2026, 12, 21, 6, 0), 7, 30), datetime(2026, 12, 21, 7, 30))
        self.assertEqual(next_run(datetime(2026, 12, 31, 7, 30), 7, 30), datetime(2027, 1, 1, 7, 30))
        for bad in ("25:00", "7", "rano"):
            with self.assertRaises(SystemExit):
                parse_time(bad)

    def test_port_is_local_by_default(self):
        compose = (Path(__file__).resolve().parent.parent / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn('"${GAZETKI_BIND:-127.0.0.1}:', compose)


if __name__ == "__main__":
    unittest.main()
