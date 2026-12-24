"""Polecenie `powiadomienia`: alerty o obserwowanych produktach na telefon (ntfy) albo e-mailem."""
import getpass
import sys
from typing import List, Optional

from rich.console import Console
from rich.markup import escape
from rich.prompt import Confirm, Prompt

from agent import alert_channels as channels
from agent.alert_channels import AlertError
from agent.alerts import AlertState, send_alerts
from agent.deal_hunter import DealHunterAgent
from extractor.normalizer import strip_accents

console = Console()

LABELS = {"ntfy": "Telefon (ntfy)", "email": "E-mail"}
USAGE = """Użycie:
  python -m cli.main powiadomienia                    status
  python -m cli.main powiadomienia ntfy               na telefon przez darmową aplikację ntfy
      [--serwer https://ntfy.mojadomena.pl]           własny serwer zamiast publicznego ntfy.sh
      [--bez-nazw | --z-nazwami] [--nowy-temat] [--token]
  python -m cli.main powiadomienia email              przez Twój serwer poczty (SMTP); brakujące dane zapyta
      [--serwer smtp.poczta.pl] [--port 465] [--uzytkownik ja@poczta.pl] [--od …] [--do …] [--bez-nazw | --z-nazwami]
  python -m cli.main powiadomienia test               wyślij wiadomość próbną
  python -m cli.main powiadomienia wylacz [ntfy|email] [--usun]   wyłącz (--usun: skasuj też temat i hasło)"""


class UsageError(Exception):
    pass


def after_sync(agent: DealHunterAgent) -> None:
    """Po pobraniu gazetek: wyślij alerty. Żaden błąd tutaj nie może zepsuć synchronizacji."""
    try:
        for r in send_alerts(agent):
            if r.sent:
                console.print(f"📱 {LABELS[r.channel]}: wysłano ({r.text}).")
            else:
                console.print(f"[yellow]📱 {LABELS[r.channel]}: nie wysłano — {escape(r.text)}.[/yellow] "
                              "Spróbuję przy następnym pobraniu gazetek.")
    except AlertError as e:
        console.print(f"[yellow]📱 Alerty: {escape(str(e))}[/yellow]", soft_wrap=True)
    except Exception as e:   # sama nazwa błędu: treść wyjątku mogłaby zawierać adres albo temat
        console.print(f"[yellow]📱 Alerty nie zadziałały ({type(e).__name__}); gazetki są pobrane.[/yellow]")


def _interactive() -> bool:
    return sys.stdin.isatty()


def _options(args: List[str], values: tuple = (), flags: tuple = ()) -> dict:
    """['--serwer', 'x', '--bez-nazw'] → {'serwer': 'x', 'bez-nazw': True}; UsageError przy nieznanej opcji."""
    out, i = {}, 0
    while i < len(args):
        name = strip_accents(args[i].lower()).lstrip("-")
        if args[i].startswith("--") and name in flags:
            out[name], i = True, i + 1
        elif args[i].startswith("--") and name in values and i + 1 < len(args):
            out[name], i = args[i + 1].strip(), i + 2
        elif name in ("haslo", "password", "token") or name.startswith(("haslo=", "password=")):
            raise UsageError("Hasła nie podaje się w poleceniu (zostałoby w historii terminala) — program sam o nie zapyta.")
        else:
            raise UsageError(f"Nie rozumiem: {args[i]}")
    return out


def _with_names(options: dict, previous: dict, question: str, default: bool) -> bool:
    if options.get("bez-nazw") or options.get("z-nazwami"):
        return not options.get("bez-nazw")
    if "names" in previous:
        return previous["names"] is True
    return Confirm.ask(question, default=default) if _interactive() else default


def setup_ntfy(args: List[str]) -> None:
    options = _options(args, values=("serwer",), flags=("bez-nazw", "z-nazwami", "nowy-temat", "token"))
    config = channels.load_config()
    old = config.get("ntfy", {})
    try:
        server = channels.clean_server(options.get("serwer") or old.get("server") or channels.PUBLIC_NTFY)
    except ValueError as e:
        raise UsageError(str(e))
    public = channels.is_public_ntfy(server)
    same_server = server == old.get("server")
    if public:
        console.print("[bold yellow]Zanim włączysz:[/bold yellow] ntfy.sh to publiczny serwer bez haseł. Każdy, kto zna nazwę "
                      "tematu, przeczyta Twoje wiadomości, a widzi je też właściciel serwera.\n"
                      "Dlatego temat jest długi i losowy — [bold]traktuj go jak hasło[/bold] i nikomu nie wysyłaj. "
                      "Możesz też wysyłać alerty bez nazw produktów albo użyć własnego serwera (--serwer).\n")
    # Zgoda na nazwy dotyczy konkretnego serwera: po zmianie pytamy od nowa
    names = _with_names(options, old if same_server else {},
                        "Czy w wiadomościach mają być nazwy obserwowanych produktów?", default=not public)
    if options.get("token"):
        if not _interactive():
            raise UsageError(f"Token wpisz w terminalu albo ustaw zmienną {channels.NTFY_TOKEN_ENV}.")
        token = getpass.getpass("Token dostępu do serwera ntfy (nie będzie widoczny): ").strip()
        if token:
            channels.write_private(channels.ntfy_token_path(), token + "\n")
    elif not same_server:
        channels.ntfy_token_path().unlink(missing_ok=True)   # token starego serwera nie może trafić do nowego
    topic = old.get("topic") if same_server and not options.get("nowy-temat") else None
    if not (isinstance(topic, str) and channels.TOPIC_RE.fullmatch(topic)):
        topic = channels.new_topic()
    config["ntfy"] = {"enabled": True, "server": server, "topic": topic, "names": names}
    channels.save_config(config)
    console.print(f"[green]✓ Włączono alerty na telefon[/green] ({'z nazwami' if names else 'bez nazw'} produktów).\n")
    _show_subscription(config["ntfy"])
    console.print("\nSprawdź: python -m cli.main powiadomienia test")


def _show_subscription(settings: dict) -> None:
    server, topic = settings["server"], settings["topic"]
    console.print("Na telefonie: zainstaluj aplikację [bold]ntfy[/bold] (Android, iPhone) → „+” → wpisz temat:")
    console.print(f"  [bold cyan]{topic}[/bold cyan]", highlight=False)
    if not channels.is_public_ntfy(server):
        console.print(f"  i zaznacz własny serwer: [cyan]{escape(server)}[/cyan]", highlight=False)
    if _interactive():
        import segno
        console.print("Albo zeskanuj kod aparatem:")
        segno.make(f"{server}/{topic}", error="l").terminal(compact=True)


def _ask(options: dict, key: str, question: str, previous: Optional[str]) -> str:
    if options.get(key):
        return options[key]
    if _interactive():
        value = Prompt.ask(question, default=previous) if previous else Prompt.ask(question)
        if value and value.strip():
            return value.strip()
    elif previous:
        return previous
    raise UsageError(f"Podaj --{key}.")


def setup_email(args: List[str]) -> None:
    options = _options(args, values=("serwer", "port", "uzytkownik", "od", "do"), flags=("bez-nazw", "z-nazwami"))
    config = channels.load_config()
    old = config.get("email", {})
    console.print("Wiadomości wyśle Twój własny serwer poczty. Gmail, WP, Onet i inne wymagają osobnego "
                  "[bold]hasła aplikacji[/bold] (utworzysz je w ustawieniach konta).")
    host = _ask(options, "serwer", "Serwer SMTP (np. smtp.gmail.com)", old.get("host"))
    port = _ask(options, "port", "Port (465 albo 587)", str(old.get("port") or 465))
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise UsageError("Port to liczba, zwykle 465 albo 587.")
    user = _ask(options, "uzytkownik", "Login (zwykle adres e-mail)", old.get("user"))
    sender = options.get("od") or old.get("from") or user
    to = _ask(options, "do", "Na jaki adres wysyłać", old.get("to") or (user if "@" in user else None))
    for address in (sender, to):
        if address.count("@") != 1 or any(c.isspace() or c in "<>,;" for c in address):
            raise UsageError(f"To nie wygląda na adres e-mail: {address}")
    names = _with_names(options, old, "Czy w wiadomościach mają być nazwy obserwowanych produktów?", default=True)

    account_changed = (host, user) != (old.get("host"), old.get("user"))
    path = channels.smtp_password_path()
    if account_changed:
        path.unlink(missing_ok=True)   # hasło starego konta nie może trafić na nowy serwer
    if _interactive() and (not path.exists() or Confirm.ask("Zmienić zapisane hasło?", default=False)):
        password = getpass.getpass("Hasło do poczty (nie będzie widoczne; Enter = pomiń): ").strip()
        if password:
            channels.write_private(path, password + "\n")
    config["email"] = {"enabled": True, "host": host, "port": int(port), "user": user, "from": sender, "to": to,
                       "names": names}
    channels.save_config(config)
    console.print(f"[green]✓ Włączono alerty e-mailem[/green] na adres {escape(to)} "
                  f"({'z nazwami' if names else 'bez nazw'} produktów).")
    if not channels.read_secret(channels.SMTP_PASSWORD_ENV, path):
        console.print(f"[yellow]Brakuje hasła.[/yellow] Uruchom to polecenie w terminalu albo zapisz hasło w pliku {path} "
                      "(chmod 600).", soft_wrap=True)
    elif not path.exists():
        console.print(f"[yellow]Hasło jest tylko w zmiennej {channels.SMTP_PASSWORD_ENV}.[/yellow] Codzienne pobieranie w tle "
                      f"jej nie widzi — do automatu zapisz hasło w pliku {path} (chmod 600).", soft_wrap=True)
    else:
        console.print(f"[dim]Hasło jest w pliku {path}, który możesz czytać tylko Ty.[/dim]", soft_wrap=True)
    console.print("Sprawdź: python -m cli.main powiadomienia test")


def show_status(agent: DealHunterAgent) -> None:
    config = channels.load_config()
    active = channels.enabled_channels(config)
    if not active:
        console.print("Alerty na telefon i e-mail są [bold]wyłączone[/bold] — nic o obserwowanych produktach nie jest wysyłane.")
        console.print(f"\n{escape(USAGE)}", style="dim", highlight=False)
        return
    for channel in active:
        s = config[channel]
        names = "z nazwami produktów" if s.get("names") is True else "bez nazw produktów"
        target = s.get("server") if channel == "ntfy" else f"{s.get('to')} przez {s.get('host')}"
        console.print(f"[bold]{LABELS[channel]}[/bold]: [green]włączone[/green], {escape(str(target))}, {names}")
        if channel == "ntfy":
            console.print(f"  temat (traktuj jak hasło): [cyan]{escape(str(s.get('topic')))}[/cyan]", highlight=False)
        last = AlertState(agent.db, channel).last_result()
        if last.get("sent_at"):
            console.print(f"  ostatnio wysłano: {last['sent_at'].replace('T', ' ')} ({last['sent_text']})")
        if last.get("error"):
            console.print(f"  [yellow]ostatnia próba ({last['error_at'].replace('T', ' ')}) nieudana: {escape(last['error'])}[/yellow]"
                          " — ponowię przy następnym pobraniu gazetek")
    if not agent.db.list_watches():
        console.print('[yellow]Nic nie obserwujesz, więc nie będzie alertów.[/yellow] Dodaj: python -m cli.main obserwuj "kawa"')
    console.print("[dim]Najwyżej jedna wiadomość po każdym pobraniu gazetek (sync, automat), tylko gdy jest coś nowego. "
                  "Próba: powiadomienia test · wyłączenie: powiadomienia wylacz[/dim]")


def send_test() -> None:
    config = channels.load_config()
    active = channels.enabled_channels(config)
    if not active:
        console.print("[yellow]Najpierw włącz kanał:[/yellow] python -m cli.main powiadomienia ntfy (albo email)")
    for channel in active:
        try:
            channels.send(channel, config[channel], "GazetkoAgent: wiadomość próbna",
                          "Działa! Tu pojawią się nowe promocje obserwowanych produktów.")
            console.print(f"[green]✓ {LABELS[channel]}: wysłano wiadomość próbną.[/green]")
        except AlertError as e:
            console.print(f"[red]{LABELS[channel]}: nie wysłano — {escape(str(e))}.[/red]")


def turn_off(args: List[str], agent: DealHunterAgent) -> None:
    remove = "--usun" in (strip_accents(a.lower()) for a in args)
    chosen = [a.lower() for a in args if not a.startswith("--")]
    if any(c not in channels.CHANNELS for c in chosen):
        raise UsageError("Można wyłączyć: ntfy albo email (bez nazwy: oba).")
    config = channels.load_config()
    for channel in chosen or channels.CHANNELS:
        if channel in config:
            AlertState(agent.db, channel).forget()
            config[channel]["enabled"] = False
            if remove:
                del config[channel]
        if remove:
            (channels.ntfy_token_path() if channel == "ntfy" else channels.smtp_password_path()).unlink(missing_ok=True)
    if config or channels.config_path().exists():
        channels.save_config(config)
    left = channels.enabled_channels(config)
    console.print("[green]✓ Wyłączono.[/green] " + (f"Nadal działa: {', '.join(LABELS[c] for c in left)}." if left
                                                   else "Alerty nie są już nigdzie wysyłane."))


def handle_alerts(args: List[str], agent: DealHunterAgent) -> None:
    action, rest = (strip_accents(args[0].lower()), args[1:]) if args else ("", [])
    try:
        if action in ("", "status"):
            show_status(agent)
        elif action == "ntfy":
            setup_ntfy(rest)
        elif action in ("email", "e-mail", "mail"):
            setup_email(rest)
        elif action == "test":
            send_test()
        elif action in ("wylacz", "off"):
            turn_off(rest, agent)
        else:
            raise UsageError(f"Nie rozumiem: {args[0]}")
    except UsageError as e:
        console.print(f"[red]{escape(str(e))}[/red]\n")
        console.print(escape(USAGE), style="dim", highlight=False)
    except AlertError as e:
        console.print(f"[red]{escape(str(e))}[/red]", soft_wrap=True)
