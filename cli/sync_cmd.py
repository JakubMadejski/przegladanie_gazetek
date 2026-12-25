"""Polecenia `sync` (pobranie gazetek) i `stan` (co jest pobrane, czego brakuje i od kiedy)."""
from datetime import datetime
from typing import List, Optional

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from agent.deal_hunter import DealHunterAgent
from db import sync_log
from db.backup import list_backups
from db.database import Database
from db.lock import busy_text, sync_running
from db.problems import SyncBusy
from extractor.normalizer import strip_accents
from models import StoreName
from scrapers.manager import ScraperManager

console = Console()

BACKGROUND, IF_NEEDED = "--powiadom", "--jesli-trzeba"
STATES = {"ok": ("green", "aktualne"), "partial": ("yellow", "niepełne"), "failed": ("red", "nie udało się"),
          "stale": ("yellow", "dawno nie pobierane"), "never": ("dim", "jeszcze nie pobrane")}


def _choose_stores(args: List[str], sm: ScraperManager) -> Optional[List[StoreName]]:
    """Sklepy z nazw w poleceniu (brak nazw: None, czyli wszystkie); ValueError przy nieznanej."""
    by_name = {strip_accents(s.value.lower()): s for s in sm.scrapers}
    unknown = [a for a in args if strip_accents(a.lower()) not in by_name]
    if unknown:
        raise ValueError(f"Nieznany sklep: {', '.join(unknown)}. Dostępne: {', '.join(s.value for s in sm.scrapers)}")
    return [by_name[strip_accents(a.lower())] for a in args] or None


def print_result(store: StoreName, res: dict) -> None:
    if "error" in res:
        console.print(f"  ❌ [cyan]{store.value}[/cyan]: {escape(res['error'])}")
    else:
        mark = "⚠️ " if res.get("warnings") else "✅"
        console.print(f"  {mark} [cyan]{store.value}[/cyan]: {res['leaflets']} gazetek, {res['deals']} ofert, "
                      f"{res.get('group_offers', 0)} promocji na grupy produktów")
    by_reason: dict = {}
    for name, why in res.get("skipped", {}).items():
        by_reason.setdefault(why, []).append(name)
    lines = [("dim", res["detail"])] if res.get("detail") else []
    lines += [("yellow", f"możliwe braki: {t}") for t in res.get("warnings", [])]
    lines += [("dim", t) for t in res.get("notes", [])]
    lines += [("dim", f"pominięte — {why}: {', '.join(names)}") for why, names in by_reason.items()]
    for style, text in lines:   # soft_wrap: w logu jedna informacja = jeden wiersz
        console.print(f"      [{style}]{escape(text)}[/{style}]", soft_wrap=True)


def handle_sync(args: List[str], db: Database) -> int:
    """Pobiera gazetki. Zwraca 1, gdy któregoś sklepu nie udało się pobrać (dla crona i Dockera)."""
    flags = {strip_accents(a.lower()) for a in args if a.startswith("-")}
    background, if_needed = BACKGROUND in flags, IF_NEEDED in flags
    if flags - {BACKGROUND, IF_NEEDED}:
        console.print(f"[red]Nieznana opcja: {', '.join(sorted(flags - {BACKGROUND, IF_NEEDED}))}[/red]")
        return 2
    if background:
        from cli.automation import trim_log
        trim_log()
    sm = ScraperManager(db=db)
    try:
        stores = _choose_stores([a for a in args if not a.startswith("-")], sm)
    except ValueError as e:
        console.print(f"[red]{escape(str(e))}[/red]")
        return 2
    if if_needed:
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        left = [s for s in sync_log.to_retry(db, midnight) if stores is None or s in stores]
        if not left:
            console.print(f"[dim]{datetime.now():%Y-%m-%d %H:%M}[/dim] Dzisiejsze gazetki są już pobrane.")
            return 0
        stores = left if len(left) < len(sm.scrapers) else None

    if sync_running(db.db_path):   # zanim ogłosimy, że pobieramy; naprawdę pilnuje tego blokada w sync_all
        raise SyncBusy(busy_text(db.db_path))
    console.print("[bold yellow]🔄 Pobieram aktualne gazetki (strony + OCR, może potrwać kilka minut)...[/bold yellow] "
                  f"[dim]{datetime.now():%Y-%m-%d %H:%M}[/dim]")
    results = sm.sync_all(stores, on_result=print_result, patient=background)
    stats = db.get_stats()
    console.print(f"\n[bold green]Gotowe.[/bold green] W bazie: {stats['deals_count']} ofert z {stats['leaflets_count']} gazetek.")

    failed = [name for name, res in results.items() if "error" in res]
    incomplete = [name for name, res in results.items() if "error" in res or res.get("warnings")]
    if incomplete:
        console.print(f"[yellow]⚠️  Dane mogą być niepełne: {', '.join(incomplete)}.[/yellow] "
                      "Spróbuj później: python -m cli.main sync " + " ".join(incomplete))
    health = sync_log.health(db)
    if health["message"]:
        console.print(f"[yellow]⚠️  {escape(health['message'])}[/yellow]", soft_wrap=True)

    agent = DealHunterAgent(db=db)
    statuses = agent.refresh_watchlist()
    if statuses and (background or not console.is_terminal):   # co obserwujesz, to Twoja sprawa: do logu idą same liczby
        new = sum(bool(st.new_ids) for st in statuses)
        console.print(f"Obserwowane produkty: {len(statuses)}, z nową promocją: {new}.")
    elif statuses:
        from cli.main import print_watchlist
        console.print()
        print_watchlist(statuses, title="👀 Obserwowane produkty po aktualizacji")

    if background:
        from cli.automation import notify, watch_notification
        message = watch_notification(statuses)
        if message:
            notify(message)
        trouble = health["message"] or ("Nie udało się pobrać gazetek: " + results[failed[0]]["error"] + "."
                                        if failed and len(failed) == len(results) else None)
        today = f"{datetime.now():%Y-%m-%d}"
        if trouble and sync_log.get_meta(db, "warned_on") != today:   # kolejne próby tego dnia już nie powtarzają
            notify(trouble)
            sync_log.set_meta(db, "warned_on", today)

    from cli.alerts_cmd import after_sync
    after_sync(agent)   # telefon/e-mail — tylko gdy klient je włączył
    return 1 if failed else 0


def _when(iso: Optional[str]) -> str:
    return f"{iso[8:10]}.{iso[5:7]}.{iso[:4]} {iso[11:16]}".strip() if iso else "—"


def handle_status(db: Database) -> int:
    """`stan`: jedno miejsce, w którym widać, czy wszystko działa."""
    h = sync_log.health(db)
    table = Table(title="Gazetki", title_justify="left", header_style="bold magenta")
    for column in ("Sklep", "Stan", "Ostatnio pobrane", "Czego brakuje i od kiedy"):
        table.add_column(column)
    for s in h["stores"]:
        color, label = STATES[s["state"]]
        missing = (escape(s["problem"]) + (f" [dim](od {_when(s['since'])[:10]})[/dim]" if s["since"] else "")) if s["problem"] else ""
        table.add_row(s["name"], f"[{color}]{label}[/{color}]", _when(s["last_ok"]), missing)
    console.print(table)
    if h["running"]:
        console.print("🔄 Właśnie trwa pobieranie gazetek.")
    elif h["interrupted"]:
        console.print(f"[yellow]Ostatnie pobieranie ({_when(h['last_try'])}) zostało przerwane.[/yellow] Uruchom: python -m cli.main sync")
    if h["message"]:
        console.print(f"[yellow]⚠️  {escape(h['message'])}[/yellow]", soft_wrap=True)
    backups = list_backups(db.db_path)
    size = db.db_path.stat().st_size / 2**20
    console.print(f"Baza: {size:.1f} MB, {db.get_stats()['deals_count']} aktualnych ofert, cała i zdrowa.".replace(".", ",", 1))
    console.print(f"Kopie zapasowe: {len(backups)}" + (f", ostatnia z {backups[0].made:%d.%m.%Y %H:%M}" if backups else
                                                       " (pierwsza powstanie przy następnym pobraniu gazetek)") + ".")
    return 0
