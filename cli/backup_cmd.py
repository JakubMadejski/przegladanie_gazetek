"""Polecenie `kopie`: kopie zapasowe bazy (listy, ustawienia, obserwowane, historia cen i oferty)."""
from typing import List

from rich.console import Console
from rich.markup import escape
from rich.prompt import Confirm

from db.backup import DamagedBackup, backup_dir, check, check_backup, list_backups, make_backup, restore
from db.database import Database
from extractor.normalizer import strip_accents

console = Console()

USAGE = """Użycie:
  python -m cli.main kopie                pokaż kopie (powstają same przed każdym pobraniem gazetek)
  python -m cli.main kopie zrob           zrób kopię teraz
  python -m cli.main kopie przywroc       wróć do ostatniej kopii (albo: przywroc 3 — numer z listy)
  python -m cli.main kopie sprawdz        sprawdź, czy baza i kopie są całe
  Dopisz --tak, żeby program nie pytał o zgodę."""


def handle_backups(args: List[str], db: Database) -> int:
    path = db.db_path
    action = strip_accents(args[0].lower()) if args else ""
    rest = [a for a in args[1:] if a != "--tak"]
    if action in ("zrob", "utworz"):
        made = make_backup(path)
        console.print(f"[green]✓ Kopia zapisana:[/green] {escape(str(made))}" if made else "Baza jest pusta, nie ma czego kopiować.",
                      soft_wrap=True)
        return 0
    backups = list_backups(path)
    if action == "przywroc":
        number = rest[0] if rest else "1"
        if not backups:
            console.print("[yellow]Nie ma jeszcze żadnej kopii.[/yellow]")
            return 1
        if not number.isdecimal() or not 1 <= int(number) <= len(backups):
            console.print(f"[red]Podaj numer kopii od 1 do {len(backups)}.[/red] Lista: python -m cli.main kopie")
            return 2
        chosen = backups[int(number) - 1]
        console.print(f"Wracam do stanu z [bold]{chosen.made:%d.%m.%Y %H:%M}[/bold]: list, ustawień, obserwowanych, historii cen i ofert. "
                      "Obecna baza też zostanie, jako najnowsza kopia.")
        if "--tak" not in args and not Confirm.ask("Przywrócić?", default=False):
            return 1
        try:
            restore(path, chosen.path)
        except DamagedBackup as e:
            console.print(f"[red]{escape(str(e))}[/red] Spróbuj starszej.")
            return 1
        console.print("[green]✓ Przywrócono.[/green] Pobierz jeszcze aktualne gazetki: python -m cli.main sync")
        return 0
    if action == "sprawdz":
        broken = check(path)
        console.print("[green]✓ Baza jest cała.[/green]" if broken is None else f"[red]Baza jest uszkodzona: {escape(broken)}[/red]")
        for b in backups:
            bad = check_backup(b.path)
            console.print(f"[red]✗ {escape(bad)}[/red]" if bad else f"[green]✓[/green] kopia z {b.made:%d.%m.%Y %H:%M}")
        return 0
    if action:
        console.print(f"[red]Nie rozumiem: {escape(args[0])}[/red]")
        console.print(USAGE, style="dim", highlight=False)
        return 2
    for i, b in enumerate(backups, 1):
        console.print(f"  {i}. {b.made:%d.%m.%Y %H:%M}  [dim]{b.size / 2**20:.1f} MB[/dim]")
    if not backups:
        console.print("Nie ma jeszcze kopii. Pierwsza powstanie przy następnym pobraniu gazetek.")
    console.print(f"[dim]Katalog: {escape(str(backup_dir(path)))}[/dim]\n", soft_wrap=True)
    console.print(USAGE, style="dim", highlight=False)
    return 0
