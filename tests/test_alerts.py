"""Alerty na telefon: serwery ntfy i SMTP to atrapy na 127.0.0.1 — testy niczego nie wysyłają w świat."""
import email
import email.policy
import io
import json
import os
import socketserver
import stat
import tempfile
import threading
import unittest
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from rich.console import Console

from agent import alert_channels as channels
from agent.alert_channels import AlertError
from agent.alerts import last_shopping_day, send_alerts
from cli import alerts_cmd
from models import GroupOffer, StoreName
from tests.helpers import DealFixtures, setUpModule, tearDownModule  # noqa: F401  ("dziś" = 21.12.2026)

TODAY = date(2026, 12, 21)
LIDL, DINO, ZABKA = StoreName.LIDL, StoreName.DINO, StoreName.ZABKA
PASSWORD = "sekretne-haslo-123"


class NtfyStub(HTTPServer):
    def __init__(self):
        self.messages, self.statuses, self.auth, self.paths = [], [], [], []
        super().__init__(("127.0.0.1", 0), NtfyHandler)
        self.url = f"http://127.0.0.1:{self.server_port}"


class NtfyHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        status = self.server.statuses.pop(0) if self.server.statuses else 200
        self.server.paths.append(self.path)
        self.server.auth.append(self.headers.get("Authorization"))
        if status == 200:
            self.server.messages.append(body)
        self.send_response(status)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


class SmtpStub(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, auth_ok=True):
        self.messages, self.commands, self.auth_ok = [], [], auth_ok
        super().__init__(("127.0.0.1", 0), SmtpHandler)
        self.port = self.server_address[1]


class SmtpHandler(socketserver.StreamRequestHandler):
    def reply(self, text):
        self.wfile.write(text.encode() + b"\r\n")

    def handle(self):
        self.reply("220 stub")
        while line := self.rfile.readline():
            command = line.decode().strip()
            self.server.commands.append(command)
            verb = command.split(" ")[0].upper()
            if verb == "EHLO":
                self.reply("250-stub\r\n250 AUTH PLAIN")
            elif verb == "AUTH":
                self.reply("235 ok" if self.server.auth_ok else "535 bad credentials for ja@poczta.example")
            elif verb == "DATA":
                self.reply("354 go")
                data = b""
                while (part := self.rfile.readline()) != b".\r\n":
                    data += part
                self.server.messages.append(email.message_from_bytes(data, policy=email.policy.default))
                self.reply("250 ok")
            elif verb == "QUIT":
                return self.reply("221 bye")
            else:
                self.reply("250 ok")


class AlertCase(DealFixtures, unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "ustawienia"
        self.out = io.StringIO()
        for patch in (mock.patch.dict(os.environ, {"GAZETKO_CONFIG_DIR": str(self.dir)}),
                      mock.patch.object(channels, "RETRY_DELAYS", (0, 0)),
                      mock.patch.object(alerts_cmd, "console", Console(file=self.out, width=300))):
            patch.start()
            self.addCleanup(patch.stop)

    def serve(self, server):
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def ntfy(self, names=True):
        stub = self.serve(NtfyStub())
        channels.save_config({"ntfy": {"enabled": True, "server": stub.url, "topic": "temat-testowy", "names": names}})
        return stub

    def email(self, **kwargs):
        stub = self.serve(SmtpStub(**kwargs))
        channels.write_private(channels.smtp_password_path(), PASSWORD + "\n")
        channels.save_config({**channels.load_config(), "email": {
            "enabled": True, "host": "127.0.0.1", "port": stub.port, "user": "ja@poczta.example",
            "from": "ja@poczta.example", "to": "ja@poczta.example", "names": True}})
        return stub

    def offer(self, store, name, price, start=TODAY, end=TODAY + timedelta(days=5), **kwargs):
        return self.deal(store, name, price, **kwargs).model_copy(update={"valid_from": start, "valid_to": end})

    def sync(self, agent, *deals, today=TODAY):
        """Kolejne pobranie gazetek: podmienia oferty sklepów i wysyła alerty."""
        from models import Leaflet
        for store in (LIDL, DINO, ZABKA):
            mine = [d for d in deals if d.store == store]
            agent.db.replace_store_data(store, [Leaflet(id=f"t_{store.value}", store=store, title="t", source_url="x")], mine)
        agent.refresh_watchlist()
        return send_alerts(agent, today)

    def cli(self, agent, *args):
        self.out.truncate(0)
        self.out.seek(0)
        alerts_cmd.handle_alerts(list(args), agent)
        return self.out.getvalue()


class SendingTest(AlertCase):
    def setUp(self):
        super().setUp()
        self.agent = self.agent_with([])
        self.agent.add_watch("masło")
        self.butter = self.offer(LIDL, "Masło ekstra Mlekovita 200 g", 5.99, conditions="z aplikacją Lidl Plus")

    def test_off_by_default(self):
        with mock.patch("httpx.post") as post, mock.patch("smtplib.SMTP") as smtp, mock.patch("smtplib.SMTP_SSL") as ssl:
            self.assertEqual(self.sync(self.agent, self.butter), [])
            alerts_cmd.after_sync(self.agent)
            alerts_cmd.send_test()
        self.assertFalse(post.called or smtp.called or ssl.called)
        self.assertFalse(self.dir.exists())

    def test_new_offer_once(self):
        stub = self.ntfy()
        [r] = self.sync(self.agent, self.butter)
        self.assertEqual((r.sent, r.text), (True, "1 nowa promocja"))
        [m] = stub.messages
        self.assertEqual((m["topic"], m["title"]), ("temat-testowy", "GazetkoAgent: 1 nowa promocja"))
        self.assertEqual(m["message"], "masło:\n• Lidl 5,99 zł – Masło ekstra Mlekovita 200 g (z aplikacją Lidl Plus; do 26.12)")
        self.assertEqual(stub.paths, ["/"])   # temat nie trafia do adresu
        self.assertEqual(self.sync(self.agent, self.butter), [])   # nic nowego: żadnej wiadomości
        self.assertEqual(len(stub.messages), 1)

    def test_same_offer_read_differently_is_not_new(self):
        stub = self.ntfy()
        self.sync(self.agent, self.butter.model_copy(update={"page_number": 4}))
        renamed = self.offer(LIDL, "Masło extra Mlekowita 200 g", 5.99).model_copy(update={"page_number": 4})
        self.assertEqual(self.sync(self.agent, renamed), [])
        # Ta sama cena w kolejnej gazetce, dzień po dniu: promocja trwa dalej
        self.assertEqual(self.sync(self.agent, self.offer(LIDL, "Masło ekstra Mlekovita 200 g", 5.99,
                                                          end=TODAY + timedelta(days=12))), [])
        self.assertEqual(len(stub.messages), 1)

    def test_cheaper_offer(self):
        stub = self.ntfy()
        self.sync(self.agent, self.butter)
        self.sync(self.agent, self.offer(LIDL, "Masło ekstra Mlekovita 200 g", 6.49))   # drożej — to nie powód do alertu
        self.assertEqual(len(stub.messages), 1)
        self.sync(self.agent, self.offer(LIDL, "Masło ekstra Mlekovita 200 g", 4.99))
        self.assertIn("Lidl 4,99 zł (wcześniej 5,99 zł)", stub.messages[1]["message"])

    def test_offers_seen_before_turning_on_are_not_news(self):
        self.sync(self.agent, self.butter)
        stub = self.ntfy()
        self.assertEqual(self.sync(self.agent, self.butter), [])
        self.sync(self.agent, self.butter, self.offer(DINO, "Masło polskie 200 g", 4.49))
        self.assertIn("Dino 4,49 zł", stub.messages[0]["message"])
        self.assertNotIn("Lidl", stub.messages[0]["message"])

    def test_watch_added_later(self):
        stub = self.ntfy()
        coffee = self.offer(DINO, "Kawa mielona Lavazza 250 g", 19.99)
        self.sync(self.agent, self.butter, coffee)
        self.agent.add_watch("kawa")   # tę kawę klient właśnie zobaczył na ekranie
        self.assertEqual(self.sync(self.agent, self.butter, coffee), [])
        self.assertEqual(len(stub.messages), 1)

    def test_last_day_warning_once(self):
        stub = self.ntfy()
        self.sync(self.agent, self.butter)
        tuesday = TODAY + timedelta(days=1)
        ending = self.offer(LIDL, "Masło ekstra Mlekovita 200 g", 5.99, end=tuesday)
        self.sync(self.agent, ending, today=TODAY)
        self.assertEqual(len(stub.messages), 1)
        with mock.patch("agent.alerts.last_shopping_day", return_value=TODAY):
            [r] = self.sync(self.agent, ending)
            self.assertEqual(r.text, "1 promocja kończy się dziś")
            self.assertTrue(stub.messages[1]["message"].startswith("OSTATNI DZIEŃ\nmasło:\n• Lidl 5,99 zł"))
            self.assertEqual(self.sync(self.agent, ending), [])

    def test_no_last_day_warning_when_next_leaflet_continues(self):
        stub = self.ntfy()
        today_only = self.offer(LIDL, "Masło ekstra Mlekovita 200 g", 5.99, end=TODAY)
        following = self.offer(LIDL, "Masło ekstra Mlekovita 200 g", 5.49, start=TODAY + timedelta(days=1),
                               end=TODAY + timedelta(days=6))
        self.sync(self.agent, today_only, following)
        self.assertNotIn("ostatni dzień", stub.messages[0]["message"])

    def test_last_shopping_day(self):
        self.assertEqual(last_shopping_day(LIDL, date(2026, 12, 27)), date(2026, 12, 23))    # święta i niedziela
        self.assertEqual(last_shopping_day(ZABKA, date(2026, 12, 27)), date(2026, 12, 27))

    def test_my_stores_and_price_limit(self):
        stub = self.ntfy()
        db = self.agent.db
        db.save_settings(db.get_settings().model_copy(update={"my_stores": [DINO]}))
        self.agent.add_watch("masło", 5.0)
        self.assertEqual(self.sync(self.agent, self.butter, self.offer(DINO, "Masło polskie 200 g", 5.49)), [])
        self.sync(self.agent, self.butter, self.offer(DINO, "Masło polskie 200 g", 4.99))
        self.assertEqual([("Dino" in m["message"], "Lidl" in m["message"]) for m in stub.messages], [(True, False)])

    def test_holiday_announces_the_next_shopping_day(self):
        """W Wigilię: oferty dostępne od poniedziałku 28.12 z datą, a kończące się w święta wcale."""
        from tests.helpers import FrozenDate
        stub, eve = self.ntfy(), date(2026, 12, 24)
        after = self.offer(DINO, "Masło polskie 200 g", 4.99, start=date(2026, 12, 28), end=date(2026, 12, 31))
        gone = self.offer(LIDL, "Masło ekstra 200 g", 3.99, end=date(2026, 12, 26))
        with mock.patch.object(FrozenDate, "today", classmethod(lambda cls: eve)):
            self.sync(self.agent, after, gone, today=eve)
        [m] = stub.messages
        self.assertIn("Dino 4,99 zł – Masło polskie 200 g (od pon. 28.12; do 31.12)", m["message"])
        self.assertNotIn("Lidl", m["message"])

    def test_without_names(self):
        stub = self.ntfy(names=False)
        self.sync(self.agent, self.butter, self.offer(DINO, "Masło polskie 200 g", 4.99))
        text = json.dumps(stub.messages, ensure_ascii=False).lower()
        self.assertIn("dino, lidl", text)
        for private in ("masło", "mlekovita", "4,99"):
            self.assertNotIn(private, text)

    def test_group_offer(self):
        stub = self.ntfy()
        g = GroupOffer(id="g1", leaflet_id="x", store=LIDL, title="Wszystkie masła Łaciate", mechanic="2+1 gratis",
                       valid_from=TODAY, valid_to=TODAY + timedelta(days=2))
        self.agent.db.save_group_offers([g])
        self.agent.refresh_watchlist()
        send_alerts(self.agent, TODAY)
        self.assertEqual(send_alerts(self.agent, TODAY), [])
        self.assertIn("Lidl 2+1 gratis – Wszystkie masła Łaciate", stub.messages[0]["message"])

    def test_long_message_is_cut(self):
        stub = self.ntfy()
        for i in range(60):
            self.agent.add_watch(f"kawa marka{chr(97 + i % 26)}{chr(97 + i // 26)}x")
        deals = [self.offer(DINO, f"Kawa marka{chr(97 + i % 26)}{chr(97 + i // 26)}x palona mielona 250 g", 10 + i)
                 for i in range(60)]
        self.sync(self.agent, *deals)
        body = stub.messages[0]["message"]
        self.assertLess(len(body.encode()), 4096)
        self.assertIn("…reszta jest w GazetkoAgent", body)

    # ---------- błędy ----------

    def test_retries_then_sends_at_next_sync(self):
        stub = self.ntfy()
        stub.statuses = [503, 503]
        self.assertTrue(self.sync(self.agent, self.butter)[0].sent)   # trzecia próba od razu się udała
        stub.statuses = [500, 500, 500]
        dino = self.offer(DINO, "Masło polskie 200 g", 4.99)
        [r] = self.sync(self.agent, self.butter, dino)
        self.assertEqual((r.sent, r.text), (False, "serwer ntfy zwrócił błąd 500"))
        self.assertIn("nieudana", self.cli(self.agent))
        self.assertTrue(self.sync(self.agent, self.butter, dino)[0].sent)
        self.assertIn("Dino 4,99 zł", stub.messages[1]["message"])
        self.assertNotIn("nieudana", self.cli(self.agent))

    def test_failure_does_not_break_sync_or_leak(self):
        self.ntfy()
        config = channels.load_config()
        config["ntfy"]["server"] = "http://127.0.0.1:1"
        channels.save_config(config)
        self.sync(self.agent, self.butter)
        alerts_cmd.after_sync(self.agent)
        self.assertIn("nie wysłano — brak połączenia z serwerem ntfy", self.out.getvalue())
        self.assertNotIn("temat-testowy", self.out.getvalue())
        with mock.patch.object(alerts_cmd, "send_alerts", side_effect=RuntimeError("temat-testowy")):
            alerts_cmd.after_sync(self.agent)
        self.assertNotIn("temat-testowy", self.out.getvalue())
        channels.config_path().write_text("{zepsute")
        alerts_cmd.after_sync(self.agent)

    def test_channels_are_independent(self):
        stub, mail = self.ntfy(), self.email(auth_ok=False)
        self.assertEqual([r.sent for r in self.sync(self.agent, self.butter)], [True, False])
        mail.auth_ok = True
        self.assertEqual([(r.channel, r.sent) for r in self.sync(self.agent, self.butter)], [("email", True)])
        self.assertEqual((len(stub.messages), len(mail.messages)), (1, 1))

    def test_email(self):
        stub = self.email()
        self.sync(self.agent, self.butter)
        [m] = stub.messages
        self.assertEqual(m["Subject"], "GazetkoAgent: 1 nowa promocja")
        self.assertIn("• Lidl 5,99 zł – Masło ekstra Mlekovita 200 g", m.get_content())
        self.assertTrue(m["Message-ID"].endswith("@poczta.example>"))
        self.assertIn("ehlo localhost", [c.lower() for c in stub.commands])   # bez nazwy komputera

    def test_email_login_error_hides_details(self):
        self.email(auth_ok=False)
        [r] = self.sync(self.agent, self.butter)
        self.assertIn("odrzucił login lub hasło", r.text)
        self.assertNotIn("poczta.example", r.text)

    def test_password_never_sent_without_encryption(self):
        stub = self.email()
        with mock.patch.object(channels, "is_loopback", return_value=False):
            [r] = self.sync(self.agent, self.butter)
        self.assertIn("szyfrowania", r.text)
        self.assertFalse(any(c.upper().startswith(("AUTH", "MAIL")) for c in stub.commands))


class SecretsTest(AlertCase):
    def test_files_are_private(self):
        self.email()
        for path in (channels.config_path(), channels.smtp_password_path()):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.dir.stat().st_mode), 0o700)
        self.assertNotIn(PASSWORD, channels.config_path().read_text())

    def test_readable_password_file_is_refused(self):
        self.email()
        channels.smtp_password_path().chmod(0o644)
        with self.assertRaisesRegex(AlertError, "chmod 600"):
            channels.read_secret("GAZETKO_SMTP_PASSWORD", channels.smtp_password_path())
        with mock.patch.dict(os.environ, {"GAZETKO_SMTP_PASSWORD": "z-env"}):
            self.assertEqual(channels.read_secret("GAZETKO_SMTP_PASSWORD", channels.smtp_password_path()), "z-env")

    def test_password_file_in_repository_is_refused(self):
        self.email()
        (self.dir / ".git").mkdir()
        with self.assertRaisesRegex(AlertError, "git"):
            channels.read_secret("GAZETKO_SMTP_PASSWORD", channels.smtp_password_path())

    def test_nothing_secret_in_database(self):
        self.ntfy()
        self.email()
        agent = self.agent_with([])
        agent.add_watch("masło")
        self.sync(agent, self.offer(LIDL, "Masło ekstra 200 g", 5.99))
        content = agent.db.db_path.read_bytes()
        for secret in ("temat-testowy", PASSWORD, "poczta.example"):
            self.assertNotIn(secret.encode(), content)


class CommandTest(AlertCase):
    def setUp(self):
        super().setUp()
        self.agent = self.agent_with([])

    def test_status_when_off(self):
        self.assertIn("wyłączone", self.cli(self.agent))
        self.assertIn("Najpierw włącz kanał", self.cli(self.agent, "test"))

    def test_ntfy_public_server(self):
        with mock.patch("httpx.post") as post:
            text = self.cli(self.agent, "ntfy")
        self.assertFalse(post.called)   # samo włączenie niczego nie wysyła
        config = channels.load_config()["ntfy"]
        self.assertEqual((config["server"], config["names"], len(config["topic"])), ("https://ntfy.sh", False, 26))
        self.assertIn("Każdy, kto zna nazwę tematu", text)
        self.assertIn(config["topic"], text)
        self.cli(self.agent, "ntfy", "--z-nazwami")
        self.assertEqual((channels.load_config()["ntfy"]["topic"], channels.load_config()["ntfy"]["names"]),
                         (config["topic"], True))
        self.cli(self.agent, "ntfy", "--nowy-temat")
        self.assertNotEqual(channels.load_config()["ntfy"]["topic"], config["topic"])

    def test_ntfy_own_server_and_token(self):
        self.cli(self.agent, "ntfy", "--serwer", "https://ntfy.sh", "--z-nazwami")
        first = channels.load_config()["ntfy"]["topic"]
        stub = self.serve(NtfyStub())
        self.cli(self.agent, "ntfy", "--serwer", stub.url)
        self.assertNotEqual(channels.load_config()["ntfy"]["topic"], first)
        channels.write_private(channels.ntfy_token_path(), "tk_test\n")
        self.assertIn("wysłano wiadomość próbną", self.cli(self.agent, "test"))
        self.assertEqual(stub.auth, ["Bearer tk_test"])
        # Powrót na publiczny serwer: zgoda na nazwy i token dotyczyły innego serwera
        self.cli(self.agent, "ntfy", "--serwer", "https://ntfy.sh")
        self.assertFalse(channels.load_config()["ntfy"]["names"])
        self.assertFalse(channels.ntfy_token_path().exists())

    def test_server_address(self):
        self.assertEqual(channels.clean_server("ntfy.dom.pl/"), "https://ntfy.dom.pl")
        self.assertEqual(channels.clean_server("http://192.168.1.10:8080"), "http://192.168.1.10:8080")
        for bad in ("http://ntfy.dom.pl", "https://ja:haslo@ntfy.dom.pl", "https://ntfy.sh/moj-temat", "ftp://x", "https://a:b", ""):
            with self.assertRaises(ValueError, msg=bad):
                channels.clean_server(bad)

    def test_email_setup(self):
        args = ["email", "--serwer", "smtp.poczta.example", "--uzytkownik", "ja@poczta.example", "--port", "587"]
        text = self.cli(self.agent, *args)
        self.assertIn("Brakuje hasła", text)
        config = channels.load_config()["email"]
        self.assertEqual((config["port"], config["from"], config["to"]), (587, "ja@poczta.example", "ja@poczta.example"))
        channels.write_private(channels.smtp_password_path(), PASSWORD)
        self.assertNotIn(PASSWORD, self.cli(self.agent, *args) + self.cli(self.agent))
        self.cli(self.agent, "email", "--serwer", "smtp.inny.example")   # stare hasło nie idzie na nowy serwer
        self.assertFalse(channels.smtp_password_path().exists())

    def test_interactive_setup(self):
        with mock.patch.object(alerts_cmd, "_interactive", return_value=True), \
                mock.patch.object(alerts_cmd.Prompt, "ask", side_effect=["smtp.poczta.example", "465", "ja@poczta.example", "ty@poczta.example"]), \
                mock.patch.object(alerts_cmd.Confirm, "ask", return_value=False), \
                mock.patch("getpass.getpass", return_value=PASSWORD), mock.patch("smtplib.SMTP_SSL") as smtp:
            text = self.cli(self.agent, "email")
        self.assertFalse(smtp.called)
        self.assertNotIn(PASSWORD, text)
        self.assertEqual(channels.smtp_password_path().read_text().strip(), PASSWORD)
        config = channels.load_config()["email"]
        self.assertEqual((config["to"], config["names"]), ("ty@poczta.example", False))

    def test_password_in_command_is_refused(self):
        self.assertIn("Hasła nie podaje się w poleceniu", self.cli(self.agent, "email", "--haslo", "abc"))
        self.assertEqual(channels.load_config(), {})

    def test_turn_off(self):
        stub = self.ntfy()
        self.agent.add_watch("masło")
        self.cli(self.agent, "wyłącz")
        self.assertEqual(self.sync(self.agent, self.offer(LIDL, "Masło ekstra 200 g", 5.99)), [])
        self.assertEqual((stub.messages, channels.load_config()["ntfy"]["topic"]), ([], "temat-testowy"))
        self.cli(self.agent, "wylacz", "ntfy", "--usun")
        self.assertEqual(channels.load_config(), {})


if __name__ == "__main__":
    unittest.main()
