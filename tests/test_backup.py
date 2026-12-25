"""Bezpieczeństwo danych: kopie, uszkodzona i zajęta baza, bazy ze starszych wersji programu."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from db import backup
from db.database import Database
from db.lock import SyncLock, sync_running
from db.problems import BUSY, DAMAGED, SyncBusy, problem_text
from models import Leaflet, ProductDeal, StoreName, UserSettings

# Schemat z pierwszej wersji programu (październik 2026)
FIRST_SCHEMA = """
CREATE TABLE leaflets (id TEXT PRIMARY KEY, store TEXT NOT NULL, title TEXT NOT NULL, valid_from TEXT, valid_to TEXT,
    cover_image_url TEXT, source_url TEXT NOT NULL, pdf_url TEXT, pages_count INTEGER DEFAULT 0, scraped_at TEXT);
CREATE TABLE product_deals (id TEXT PRIMARY KEY, leaflet_id TEXT NOT NULL, store TEXT NOT NULL, name TEXT NOT NULL,
    normalized_name TEXT NOT NULL, category TEXT, brand TEXT, promo_price REAL NOT NULL, regular_price REAL,
    discount_percent REAL, unit TEXT, unit_price REAL, conditions TEXT, valid_from TEXT, valid_to TEXT,
    page_number INTEGER, image_url TEXT, raw_text TEXT);
CREATE VIRTUAL TABLE deals_fts USING fts5(id UNINDEXED, store, name, normalized_name, category, conditions);
INSERT INTO leaflets (id, store, title, source_url) VALUES ('l', 'Lidl', 't', '');
INSERT INTO product_deals (id, leaflet_id, store, name, normalized_name, promo_price) VALUES ('d', 'l', 'Lidl', 'Masło', 'maslo', 4.99);
INSERT INTO deals_fts VALUES ('d', 'Lidl', 'Masło', 'maslo', '', '');
"""


class BackupCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "gazetki.db"
        self.db = Database(self.path)

    def fill(self):
        self.db.save_list("Co tydzień", "mleko, chleb")
        self.db.add_watch("kawa", 40)
        self.db.save_settings(UserSettings(my_stores=[StoreName.LIDL], trip_value=5, preferences={"mleko": "2%"}))
        deal = ProductDeal(id="d1", leaflet_id="l1", store=StoreName.LIDL, name="Masło", promo_price=4.99)
        self.db.replace_store_data(StoreName.LIDL, [Leaflet(id="l1", store=StoreName.LIDL, title="t", source_url="")], [deal])

    def user_data(self, db=None):
        db = db or Database(self.path)
        return ([l["text"] for l in db.list_saved_lists()], [w.query for w in db.list_watches()],
                db.get_settings().my_stores, db.get_settings().preferences, len(db.product_history("masło")))

    def damage(self):
        data = bytearray(self.path.read_bytes())
        data[:4096 * 3] = b"\x00" * (4096 * 3)
        self.path.write_bytes(data)


class TestBackups(BackupCase):
    def test_empty_database_never_replaces_good_copies(self):
        self.assertIsNone(backup.make_backup(self.path))
        self.assertEqual(backup.list_backups(self.path), [])

    def test_copy_and_restore(self):
        self.fill()
        before = self.user_data()
        made = backup.make_backup(self.path)
        self.assertEqual(made.stat().st_mode & 0o077, 0)
        self.db.delete_saved_list(1)
        self.db.remove_watch("kawa")
        self.assertNotEqual(self.user_data(), before)
        backup.restore(self.path, made)
        self.assertEqual(self.user_data(), before)
        self.assertEqual(len(backup.list_backups(self.path)), 2)   # stan sprzed przywrócenia też został

    def test_old_copies_are_dropped_but_a_week_stays(self):
        self.fill()
        now = datetime(2026, 12, 28, 7, 30)
        folder = backup.backup_dir(self.path)
        folder.mkdir()
        times = [now - timedelta(days=d) for d in range(20)] + [now + timedelta(minutes=m) for m in range(1, 6)]
        for t in times:
            (folder / f"gazetki-{t:%Y%m%d-%H%M%S}.db.gz").write_bytes(b"x")
        backup._drop_old(self.path)
        left = [b.made for b in backup.list_backups(self.path)]
        self.assertEqual(sorted({t.date() for t in left}), [(now - timedelta(days=d)).date() for d in range(6, -1, -1)])
        self.assertEqual(len([t for t in left if t.date() == now.date()]), backup.KEEP_LATEST)

    def test_damaged_database_comes_back_from_copy(self):
        self.fill()
        before = self.user_data()
        backup.make_backup(self.path)
        self.damage()
        self.assertIsNotNone(backup.check(self.path))
        journal = self.path.with_name("gazetki.db-journal")   # dziennik starej bazy nie może wejść do nowej
        journal.write_bytes(b"stary dziennik")
        note, db = backup.repair_if_damaged(self.path), Database(self.path)
        self.assertIn("wróciła kopia", note)
        self.assertEqual(self.user_data(db), before)
        self.assertFalse(journal.exists())
        self.assertEqual(len(list(self.path.parent.glob("gazetki-uszkodzona-*.db"))), 1)
        self.assertIsNone(backup.repair_if_damaged(self.path))

    def test_damaged_copy_is_skipped(self):
        self.fill()
        good = backup.make_backup(self.path)
        bad = good.with_name("gazetki-20990101-000000.db.gz")
        bad.write_bytes(good.read_bytes()[:500])
        with self.assertRaises(backup.DamagedBackup):
            backup.restore(self.path, bad)
        self.damage()
        note, db = backup.repair_if_damaged(self.path), Database(self.path)
        self.assertIn("wróciła kopia", note)
        self.assertEqual(self.user_data(db)[0], ["mleko, chleb"])

    def test_damaged_without_copy_starts_anew(self):
        self.fill()
        self.path.write_bytes(b"to nie jest baza" * 1000)
        note, db = backup.repair_if_damaged(self.path), Database(self.path)
        self.assertIn("powstała nowa", note)
        self.assertEqual(db.get_stats()["deals_count"], 0)

    def test_newer_user_data_is_saved_from_a_damaged_database(self):
        self.fill()
        backup.make_backup(self.path)
        self.db.save_list("Na święta", "karp")
        damaged = self.path.with_name("stara.db")
        self.path.rename(damaged)
        backup.restore(self.path, backup.list_backups(self.path)[0].path)
        backup._salvage(damaged, self.path)
        self.assertEqual(self.user_data()[0], ["mleko, chleb", "karp"])


class TestOldDatabases(BackupCase):
    def test_first_version(self):
        self.path.unlink()
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript(FIRST_SCHEMA)
        db = Database(self.path)
        self.assertEqual([d.name for d in db.get_all_deals()], ["Masło"])
        self.assertEqual(db.get_deal("d").is_promo, True)
        self.fill()
        Database(self.path)   # drugie uruchomienie niczego nie zmienia
        self.assertEqual(self.user_data()[0], ["mleko, chleb"])

    def test_one_bad_setting_keeps_the_rest(self):
        self.fill()
        with self.db._connection() as conn:
            conn.execute("UPDATE settings SET value = '-7' WHERE key = 'trip_value'")
            conn.execute("UPDATE settings SET value = '[\"Lidl\", \"Tesco\"]' WHERE key = 'my_stores'")
            conn.execute("INSERT OR REPLACE INTO settings VALUES ('no_app_stores', 'to nie json')")
        s = self.db.get_settings()
        self.assertEqual((s.my_stores, s.preferences, s.trip_value), ([StoreName.LIDL], {"mleko": "2%"}, 10))

    def test_offers_without_end_date_do_not_live_forever(self):
        self.fill()
        with self.db._connection() as conn:
            conn.execute("UPDATE leaflets SET scraped_at = '2026-12-10T07:30:00'")
        self.db.purge_expired(datetime(2026, 12, 15).date())
        self.assertEqual(len(self.db.get_all_deals()), 1)
        self.db.purge_expired(datetime(2026, 12, 25).date())
        self.assertEqual(self.db.get_all_deals(), [])
        self.assertEqual(len(self.db.product_history("masło")), 1)


class TestProblems(BackupCase):
    def test_messages(self):
        with closing(sqlite3.connect(self.path)) as other, mock.patch("db.database.BUSY_TIMEOUT_S", 0):
            other.execute("BEGIN EXCLUSIVE")
            with self.assertRaises(sqlite3.OperationalError) as busy:
                self.db.add_watch("kawa")
        self.assertEqual(problem_text(busy.exception), BUSY)
        self.path.write_bytes(b"x" * 5000)
        with self.assertRaises(sqlite3.DatabaseError) as damaged:
            self.db.list_watches()
        self.assertEqual(problem_text(damaged.exception), DAMAGED)
        self.assertIn("miejsca", problem_text(OSError(28, "No space left on device")))
        self.assertIsNone(problem_text(ValueError("x")))

    def test_full_disk_keeps_old_offers(self):
        self.fill()
        many = [ProductDeal(id=f"n{i}", leaflet_id="l2", store=StoreName.LIDL, name=f"Produkt {i} " + "x" * 500, promo_price=1)
                for i in range(500)]
        real = sqlite3.connect

        def small(*args, **kw):   # baza nie może urosnąć: SQLite zgłasza wtedy to samo co przy pełnym dysku
            conn = real(*args, **kw)
            conn.execute("PRAGMA max_page_count = 40")
            return conn
        with mock.patch("db.database.sqlite3.connect", small), self.assertRaises(sqlite3.OperationalError) as full:
            self.db.replace_store_data(StoreName.LIDL, [Leaflet(id="l2", store=StoreName.LIDL, title="t", source_url="")], many)
        self.assertIn("miejsca", problem_text(full.exception))
        self.assertEqual([d.name for d in self.db.get_all_deals()], ["Masło"])

    def test_second_sync_waits_its_turn(self):
        self.assertFalse(sync_running(self.path))
        with SyncLock(self.path):
            self.assertTrue(sync_running(self.path))
            with self.assertRaises(SyncBusy) as busy, SyncLock(self.path, wait=0):
                pass
        self.assertRegex(str(busy.exception), r"właśnie pobierane \(od \d\d:\d\d\)")
        self.assertFalse(sync_running(self.path))
        with SyncLock(self.path):
            pass


if __name__ == "__main__":
    unittest.main()
