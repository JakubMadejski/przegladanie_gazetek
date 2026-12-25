"""Terminal: pomoc, zrozumiałe komunikaty zamiast śladów programu, pobieranie w tle i kolejne próby."""
import io
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from rich.console import Console

from cli import backup_cmd, main as cli_main, sync_cmd
from db import backup, sync_log
from db.database import Database
from db.lock import SyncLock, sync_running
from models import StoreName

LIDL = StoreName.LIDL


class CliCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "gazetki.db"
        self.db = Database(self.path)

    def run_cli(self, *args):
        """(kod wyjścia, tekst na ekranie)"""
        out = io.StringIO()
        console = Console(file=out, width=200)
        with mock.patch.object(cli_main, "console", console), mock.patch.object(sync_cmd, "console", console), \
                mock.patch.object(backup_cmd, "console", console), mock.patch("sys.argv", ["cli", *args]), \
                mock.patch.object(cli_main, "Database", lambda: Database(self.path)), \
                mock.patch.object(cli_main, "DEFAULT_DB_PATH", self.path), \
                mock.patch.object(cli_main, "repair_if_damaged", lambda: backup.repair_if_damaged(self.path)):
            return cli_main.run(), out.getvalue()


class TestHelpAndMessages(CliCase):
    def test_help_lists_every_command(self):
        for args in ((), ("pomoc",), ("--help",)):
            code, text = self.run_cli(*args)
            self.assertEqual(code, 0)
            for name in cli_main.ALIASES:
                if name != "pomoc":
                    self.assertRegex(text, rf"(?m)^  {name}\b", name)

    def test_wrong_input_is_explained(self):
        for args, expected in ((("syncc",), "Chodziło o: python -m cli.main sync"), (("--cos",), "Nie znam opcji"),
                               (("sync", "tesco"), "Nieznany sklep: tesco"), (("sync", "--cos"), "Nieznana opcja: --cos"),
                               (("serwer", "abc"), "[port, np. 8000]"), (("obserwuj", "kawa", "--max", "abc"), "podaj cenę"),
                               (("szukaj", "masło"), "Baza jest pusta"), (("kopie", "przywroc"), "Nie ma jeszcze żadnej kopii"),
                               (("kopie", "cos"), "Nie rozumiem")):
            code, text = self.run_cli(*args)
            self.assertIn(expected, text, args)
            self.assertNotIn("Traceback", text)

    def test_unexpected_error_goes_to_a_file(self):
        with mock.patch.object(cli_main, "print_watchlist", side_effect=RuntimeError("bum")):
            code, text = self.run_cli("obserwowane")
        self.assertEqual(code, 1)
        self.assertIn("Coś poszło nie tak (RuntimeError)", text)
        log = self.path.parent / "ostatni-blad.log"
        self.assertIn("bum", log.read_text())
        self.assertEqual(log.stat().st_mode & 0o077, 0)

    def test_busy_and_damaged_database(self):
        self.db.save_list("Co tydzień", "mleko")
        self.assertEqual(self.run_cli("kopie", "zrob")[0], 0)
        other = sqlite3.connect(self.path)
        other.execute("BEGIN EXCLUSIVE")
        with mock.patch("db.database.BUSY_TIMEOUT_S", 0), mock.patch("db.backup.BUSY_TIMEOUT_S", 0):
            code, text = self.run_cli("lista")
        other.close()
        self.assertEqual((code, "zajęta" in text), (1, True), text)
        self.path.write_bytes(b"x" * 9000)
        code, text = self.run_cli("lista")
        self.assertIn("wróciła kopia", text)
        self.assertIn("Co tydzień: mleko", text)

    def test_restore_from_the_terminal(self):
        self.db.save_list("Co tydzień", "mleko")
        self.run_cli("kopie", "zrob")
        self.db.delete_saved_list(1)
        self.assertIn("Przywrócono", self.run_cli("kopie", "przywroc", "--tak")[1])
        self.assertIn("Co tydzień", self.run_cli("lista")[1])
        self.assertIn("Baza jest cała", self.run_cli("kopie", "sprawdz")[1])

    def test_status(self):
        sync_log.record(self.db, LIDL, ok=False, problem="strona sklepu nie działa")
        text = self.run_cli("stan")[1]
        self.assertRegex(text, r"Lidl .*nie udało się.*strona sklepu nie działa \(od ")
        self.assertIn("Gazetki nie były jeszcze pobrane", text)


class TestBackgroundSync(CliCase):
    """Tak pobiera gazetki automat: `sync --powiadom --jesli-trzeba`."""

    def background(self, results, now=None):
        asked = []

        class FakeManager:
            scrapers = dict.fromkeys(sync_log.LIVE_STORES)

            def __init__(self, db):
                self.db = db

            def sync_all(self, stores, on_result, patient):
                asked.append((stores, patient))
                out = {}
                for s in stores or self.scrapers:
                    res = results.get(s, {"leaflets": 1, "deals": 90})
                    sync_log.record(self.db, s, ok="error" not in res, problem=res.get("error"), offers=res.get("deals"))
                    on_result(s, res)
                    out[s.value] = res
                return out
        with mock.patch.object(sync_cmd, "ScraperManager", FakeManager), mock.patch("cli.automation.notify") as notify, \
                mock.patch("cli.automation.trim_log"):
            code, text = self.run_cli("sync", "--powiadom", "--jesli-trzeba")
        return code, text, asked, [c.args[0] for c in notify.call_args_list]

    def test_only_missing_shops_are_tried_again_the_same_day(self):
        code, _, asked, _ = self.background({LIDL: {"error": "strona sklepu nie działa"}})
        self.assertEqual((code, asked), (1, [(None, True)]))
        code, _, asked, _ = self.background({})
        self.assertEqual((code, asked), (0, [([LIDL], True)]))
        code, text, asked, _ = self.background({})
        self.assertEqual((code, asked), (0, []))
        self.assertIn("już pobrane", text)

    def test_one_notification_a_day_about_trouble(self):
        broken = dict.fromkeys(sync_log.LIVE_STORES, {"error": "brak połączenia z internetem"})
        self.assertEqual(len(self.background(broken)[3]), 1)
        self.assertEqual(self.background(broken)[3], [])

    def test_watched_products_stay_out_of_the_log(self):
        self.db.add_watch("test ciążowy")
        text = self.background({})[1]
        self.assertNotIn("ciążowy", text)
        self.assertIn("Obserwowane produkty: 1", text)

    def test_killed_program_leaves_no_lock(self):
        code = ("import sys, time; from db.lock import SyncLock\n"
                "with SyncLock(sys.argv[1]): print('mam', flush=True); time.sleep(60)")
        p = subprocess.Popen([sys.executable, "-c", code, str(self.path)], stdout=subprocess.PIPE, text=True,
                             cwd=Path(__file__).resolve().parent.parent)
        self.addCleanup(p.stdout.close)
        self.assertEqual(p.stdout.readline().strip(), "mam")
        self.assertTrue(sync_running(self.path))
        self.assertIn("właśnie pobierane", self.run_cli("sync")[1])
        p.kill()
        p.wait()
        with SyncLock(self.path):
            pass


class TestServerLoop(unittest.TestCase):
    def test_docker_sync_retries_the_same_day(self):
        from deploy import codzienny_sync
        for codes, runs in (([0], 1), ([1, 0], 2), ([1, 1, 1], 3)):
            results = [mock.Mock(returncode=c) for c in codes]
            with mock.patch.object(codzienny_sync.subprocess, "run", side_effect=results) as run, \
                    mock.patch.object(codzienny_sync.time, "sleep"), mock.patch("builtins.print"):
                codzienny_sync.sync()
            self.assertEqual(run.call_count, runs)
            self.assertIn("--jesli-trzeba", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
