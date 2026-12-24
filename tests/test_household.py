"""Wspólna lista na telefonach: odhaczenia i dopisane pozycje kilku osób, kolejka z telefonu bez zasięgu, limity."""
import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from api.validation import ITEM_MAX, LIST_CHANGES_MAX
from db.database import OWN_ITEMS_EVER_MAX, OWN_ITEMS_MAX, Database, item_keys, with_item_keys
from tests.helpers import setUpModule, tearDownModule  # noqa: F401

PLAN = {"title": "Zakupy dziś", "stores": [
    {"store": "Lidl", "total": 9.0, "items": [{"label": "masło", "price": 4.0}, {"label": "mleko", "price": 5.0}]},
    {"store": "Dino", "total": 3.0, "items": [{"label": "chleb", "price": 3.0}]}], "anywhere": ["sól", "ocet"]}


class HouseholdCase(unittest.TestCase):
    def setUp(self):
        import api.app as api_module
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(db_path=Path(tmp.name) / "test.db")
        patcher = mock.patch.object(api_module, "db", self.db)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(api_module.app, base_url="http://localhost:8000", raise_server_exceptions=False)
        self.list_id = self.client.post("/api/lists", json=PLAN).json()["id"]
        self.count = 0

    def change(self, key, id=None, **values):
        self.count += 1
        return {"id": id or f"zmiana{self.count:04d}", "key": key, **values}

    def post(self, *changes, list_id=None):
        return self.client.post(f"/api/lists/{list_id or self.list_id}/state", json={"changes": list(changes)})

    def send(self, *changes):
        res = self.post(*changes)
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def state(self):
        return self.client.get(f"/api/lists/{self.list_id}/state").json()


class TestKeys(HouseholdCase):
    def test_new_list_has_keys(self):
        got = self.client.get(f"/api/lists/{self.list_id}").json()
        self.assertEqual([it["key"] for st in got["stores"] for it in st["items"]], ["0:0", "0:1", "1:0"])
        self.assertEqual((got["anywhere"], got["anywhere_keys"]), (["sól", "ocet"], ["any:0", "any:1"]))

    def test_keys_from_request_are_replaced(self):
        for bad in ("9:9", ["x"], {"a": 1}):   # powtórzone klucze albo nie-teksty zepsułyby odhaczanie
            plan = {"title": "x", "stores": [{"store": "Lidl", "items": [{"label": "a", "key": bad}, {"label": "b", "key": bad}]}]}
            shared = self.client.post("/api/lists", json=plan).json()
            got = self.client.get(f"/api/lists/{shared['id']}").json()
            self.assertEqual([it["key"] for it in got["stores"][0]["items"]], ["0:0", "0:1"])

    def test_list_saved_before_keys(self):
        with self.db._connection() as conn:
            conn.execute("INSERT INTO shared_lists VALUES ('stara', ?, ?)",
                         (datetime.now().isoformat(timespec="seconds"), json.dumps(PLAN)))
        self.assertEqual(self.client.get("/api/lists/stara").json()["stores"][1]["items"][0]["key"], "1:0")
        # Odhaczenia zebrane w telefonie przed zmianą mają te same klucze
        done = self.post(self.change("0:1", done=True), self.change("any:1", done=True), list_id="stara").json()["done"]
        self.assertEqual(sorted(done), ["0:1", "any:1"])

    def test_saved_key_wins_over_position(self):
        payload = {"stores": [{"items": [{"label": "a", "key": "0:7"}, {"label": "b"}]}, {"store": "x"}], "anywhere": []}
        self.assertEqual(with_item_keys(payload)["stores"][0]["items"][0]["key"], "0:7")
        self.assertEqual(item_keys(payload), {"0:7", "0:1"})

    def test_older_database_gets_the_table(self):
        with sqlite3.connect(self.db.db_path) as conn:
            conn.execute("DROP TABLE shared_list_items")
        Database(db_path=self.db.db_path)
        self.assertEqual(self.send(self.change("0:0", done=True))["done"], ["0:0"])


class TestTicks(HouseholdCase):
    def test_two_phones_merge(self):
        self.send(self.change("0:0", done=True))
        self.send(self.change("1:0", done=True))   # drugi telefon nie wie o pierwszym odhaczeniu
        self.assertEqual(sorted(self.state()["done"]), ["0:0", "1:0"])
        self.send(self.change("0:0", done=False))  # ta sama pozycja: wygrywa późniejsza zmiana
        self.assertEqual(self.state()["done"], ["1:0"])

    def test_simultaneous_changes_are_not_lost(self):
        keys = ["0:0", "0:1", "1:0", "any:0", "any:1"]
        start, errors = threading.Barrier(len(keys)), []

        def phone(n, key):
            db = Database(db_path=self.db.db_path)
            start.wait()
            try:
                for i in range(8):
                    db.change_shared_list(self.list_id, [{"id": f"{n}tick{i:05d}", "key": key, "done": True},
                                                         {"id": f"{n}own{i:06d}", "key": f"own:{n}x{i}", "label": f"p{n}-{i}"}])
            except Exception as e:   # np. "database is locked"
                errors.append(e)
        threads = [threading.Thread(target=phone, args=a) for a in enumerate(keys)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        state = self.state()
        self.assertEqual(sorted(state["done"]), sorted(keys))
        self.assertEqual(len({o["label"] for o in state["own"]}), 40)

    def test_repeated_change_works_once(self):
        """Telefon nie dostał odpowiedzi i wysyła to samo jeszcze raz — w międzyczasie ktoś inny pozycję odznaczył."""
        tick = self.change("0:0", done=True)
        self.send(tick)
        self.send(self.change("0:0", done=False))
        self.assertEqual(self.send(tick)["done"], [])

    def test_unknown_items_do_not_block_the_queue(self):
        state = self.send(self.change("7:7", done=True), self.change("own:nieznana", done=True),
                          self.change("own:nieznana", removed=True), self.change("0:0", done=True))
        self.assertEqual((state["done"], state["own"], state["rejected"]), (["0:0"], [], []))

    def test_lists_are_separate(self):
        other = self.client.post("/api/lists", json=PLAN).json()["id"]
        self.send(self.change("0:0", done=True), self.change("own:aa", label="świeczki"))
        self.assertEqual(self.client.get(f"/api/lists/{other}/state").json(), {"done": [], "own": []})

    def test_missing_list(self):
        self.assertEqual(self.client.get("/api/lists/nie-ma/state").status_code, 404)
        res = self.post(self.change("0:0", done=True), list_id="nie-ma")
        self.assertEqual(res.status_code, 404)
        self.assertTrue(res.json()["detail"].startswith("Nie ma takiej listy"))   # po tym poznaje to telefon

    def test_ticks_go_with_the_old_list(self):
        self.send(self.change("0:0", done=True))
        with self.db._connection() as conn:
            conn.execute("UPDATE shared_lists SET created_at = ?", ((datetime.now() - timedelta(days=31)).isoformat(),))
        self.db.save_shared_list(PLAN)
        with self.db._connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM shared_list_items").fetchone()[0], 0)


class TestOwnItems(HouseholdCase):
    def test_add_tick_remove(self):
        state = self.send(self.change("own:aa", label="  baterie \n AA ", done=True), self.change("own:bb", label="<b>worki</b>"))
        self.assertEqual(state["own"], [{"key": "own:aa", "label": "baterie AA"}, {"key": "own:bb", "label": "<b>worki</b>"}])
        self.assertEqual(state["done"], ["own:aa"])
        state = self.send(self.change("own:aa", removed=True))
        self.assertEqual(([o["key"] for o in state["own"]], state["done"]), (["own:bb"], []))

    def test_removed_item_stays_removed(self):
        add = self.change("own:aa", label="baterie")
        self.send(add)
        self.send(self.change("own:aa", removed=True))
        # Spóźnione "dopisz" i odhaczenie z telefonu, który nie wie o usunięciu
        self.send(add, self.change("own:aa", label="baterie", done=True), self.change("own:aa", done=True))
        self.assertEqual((self.state()["own"], self.state()["done"]), ([], []))

    def test_plan_items_cannot_be_removed_or_renamed(self):
        self.send(self.change("0:0", removed=True, done=True))
        self.assertEqual(self.state()["done"], ["0:0"])
        self.assertEqual(self.post(self.change("0:0", label="inna nazwa")).status_code, 422)
        self.assertEqual(self.state()["own"], [])

    def test_limit_of_own_items(self):
        self.send(*(self.change(f"own:{i}", label=f"p{i}") for i in range(OWN_ITEMS_MAX)))
        state = self.send(self.change("own:zaduzo", label="jeszcze"), self.change("0:0", done=True))
        self.assertEqual([r["key"] for r in state["rejected"]], ["own:zaduzo"])
        self.assertIn(str(OWN_ITEMS_MAX), state["rejected"][0]["message"])
        self.assertEqual((len(state["own"]), state["done"]), (OWN_ITEMS_MAX, ["0:0"]))   # reszta kolejki przeszła
        self.send(self.change("own:0", removed=True))
        self.assertEqual(self.send(self.change("own:nowa", label="jeszcze"))["rejected"], [])

    def test_removed_items_do_not_grow_forever(self):
        with self.db._connection() as conn:
            conn.executemany("INSERT INTO shared_list_items (list_id, key, label, deleted) VALUES (?, ?, 'x', 1)",
                             [(self.list_id, f"own:{i}") for i in range(OWN_ITEMS_EVER_MAX)])
        self.assertEqual(len(self.send(self.change("own:nowa", label="x"))["rejected"]), 1)


class TestBadInput(HouseholdCase):
    def test_rejected_with_polish_message(self):
        for change in (self.change("0:0", id="x", done=True), self.change("0:0", id="ZŁE-ID-ZMIANY", done=True),
                       self.change("own:<script>", label="x"), self.change("own:" + "a" * 40, label="x"),
                       self.change("inne:1", done=True), self.change("0:0", done="nie wiem"),
                       self.change("own:aa", label="   "), self.change("own:aa", label="x" * (ITEM_MAX + 1)),
                       self.change("own:aa", label=5), {"key": "0:0", "done": True}):
            with self.subTest(change=change):
                res = self.post(change)
                self.assertEqual(res.status_code, 422)
                self.assertIsInstance(res.json()["detail"], str)
        self.assertEqual(self.state(), {"done": [], "own": []})

    def test_too_many_changes_at_once(self):
        changes = [self.change("0:0", done=True) for _ in range(LIST_CHANGES_MAX + 1)]
        self.assertEqual(self.post(*changes).status_code, 422)
        self.assertEqual(self.post(*changes[1:]).status_code, 200)

    def test_broken_emoji(self):
        res = self.client.post(f"/api/lists/{self.list_id}/state", headers={"content-type": "application/json"},
                               content='{"changes": [{"id": "abcdefgh", "key": "own:aa", "label": "sok \\ud83d"}]}')
        self.assertEqual(res.json()["own"], [{"key": "own:aa", "label": "sok"}])

    def test_foreign_site_cannot_change_the_list(self):
        res = self.client.post(f"/api/lists/{self.list_id}/state", json={"changes": [self.change("0:0", done=True)]},
                               headers={"origin": "https://evil.example"})
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self.state()["done"], [])


class TestPage(HouseholdCase):
    def test_limits_match_the_server(self):
        html = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn(f"CHANGES_MAX = {LIST_CHANGES_MAX};", html)
        self.assertIn(f'id="ownInput" maxlength="{ITEM_MAX}"', html)


if __name__ == "__main__":
    unittest.main()
