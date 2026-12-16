import sys
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich.text import Text
from rich.prompt import Prompt
from agent.deal_hunter import DealHunterAgent
from db.database import Database
from scrapers.manager import ScraperManager
from models import STORE_METADATA
from extractor.normalizer import strip_accents

console = Console()


def print_banner():
    banner = Text("🛒 GazetkoAgent - Inteligentny Asystent Zakupowy AI 🛒", style="bold green on black")
    console.print(Panel(banner, subtitle="Biedronka • Lidl • Dino • Żabka", border_style="cyan"))


def handle_search(query: str, agent: DealHunterAgent):
    console.print(f"[bold cyan]🔍 Szukanie promocji dla:[/bold cyan] [bold yellow]{query}[/bold yellow]\n")
    deals = agent.search_single_product(query)

    if not deals:
        console.print("[red]❌ Nie znaleziono żadnych aktualnych promocji dla tego produktu.[/red]")
        return

    table = Table(title=f"Wyniki dla: {query}", show_header=True, header_style="bold magenta")
    table.add_column("Sklep", style="cyan", width=12)
    table.add_column("Produkt", style="white")
    table.add_column("Cena promocyjna", justify="right", style="bold green")
    table.add_column("Cena regularna", justify="right", style="dim")
    table.add_column("Rabat", justify="center", style="bold yellow")
    table.add_column("Warunki promocji", style="italic blue")

    for d in deals:
        meta = STORE_METADATA.get(d.store)
        emoji = meta.logo_emoji if meta else "🏪"
        store_display = f"{emoji} {d.store.value}"
        reg_display = f"{d.regular_price:.2f} zł" if d.regular_price else "-"
        disc_display = f"-{d.discount_percent:.0f}%" if d.discount_percent else "-"
        conditions = d.conditions or "Brak warunków"

        table.add_row(
            store_display,
            d.name,
            f"{d.promo_price:.2f} zł",
            reg_display,
            disc_display,
            conditions
        )

    console.print(table)
    cheapest = deals[0]
    console.print(f"\n[bold green]🏆 Najniższa cena:[/bold green] [bold white]{cheapest.name}[/bold white] w [bold yellow]{cheapest.store.value}[/bold yellow] za [bold green]{cheapest.promo_price:.2f} zł[/bold green]!\n")


def handle_basket(query: str, agent: DealHunterAgent):
    console.print(f"[bold cyan]🧺 Porównanie koszyka zakupowego dla:[/bold cyan] [bold yellow]{query}[/bold yellow]\n")
    items = agent.parse_customer_query_to_items(query)

    if not items:
        console.print("[red]❌ Nie udało się rozpoznać produktów w podanym zapytaniu.[/red]")
        return

    comparison = agent.compare_basket(items)

    table = Table(title="Porównanie kosztów koszyka w sklepach", show_header=True, header_style="bold magenta")
    table.add_column("Sklep", style="cyan", width=14)
    table.add_column("Suma koszyka", justify="right", style="bold green")
    table.add_column("Oszczędność", justify="right", style="bold yellow")
    table.add_column("Dostępne pozycje", justify="center")

    for s in comparison.store_summaries:
        meta = STORE_METADATA.get(s.store)
        emoji = meta.logo_emoji if meta else "🏪"
        is_winner = (s.store == comparison.best_store)
        winner_tag = " 🏆 [NAJTANIEJ]" if is_winner else ""
        table.add_row(
            f"{emoji} {s.store.value}{winner_tag}",
            f"{s.total_cost:.2f} zł",
            f"{s.savings_vs_regular:.2f} zł",
            f"{s.items_found}/{s.items_total}"
        )

    console.print(table)

    # Szczegóły koszyka
    console.print(Panel(comparison.recommendation, title="Rekomendacja Agenta", border_style="green"))


def handle_sync(store_names=None):
    console.print("[bold yellow]🔄 Pobieram aktualne gazetki (strony + OCR, może potrwać kilka minut)...[/bold yellow]")
    sm = ScraperManager()
    stores = None
    if store_names:
        by_name = {strip_accents(s.value): s for s in sm.scrapers}
        stores = [by_name[strip_accents(n)] for n in store_names if strip_accents(n) in by_name]
        if not stores:
            console.print(f"[red]Nieznany sklep. Dostępne: {', '.join(s.value for s in sm.scrapers)}[/red]")
            return

    def report(store, res):
        if "error" in res:
            console.print(f"  ❌ [cyan]{store.value}[/cyan]: {res['error']}")
        else:
            console.print(f"  ✅ [cyan]{store.value}[/cyan]: {res['leaflets']} gazetek, {res['deals']} ofert")

    sm.sync_all(stores, on_result=report)
    stats = sm.db.get_stats()
    console.print(f"\n[bold green]Gotowe.[/bold green] W bazie: {stats['deals_count']} ofert z {stats['leaflets_count']} gazetek.")


def interactive_chat(agent: DealHunterAgent):
    print_banner()
    console.print("[dim]Wpisz pytanie (np. 'ile kosztuje kawa w biedronce', 'masło, jaja i mleko - gdzie najtaniej'), lub 'exit' aby zakończyć.[/dim]\n")

    while True:
        try:
            user_input = Prompt.ask("[bold green]Ty[/bold green]")
            if not user_input or user_input.strip().lower() in ["exit", "quit", "q"]:
                console.print("[cyan]Do widzenia! Udanych i tanich zakupów! 👋[/cyan]")
                break

            response = agent.answer_customer_prompt(user_input)
            console.print(Panel(response, title="GazetkoAgent", border_style="cyan"))
        except (KeyboardInterrupt, EOFError):
            console.print("\n[cyan]Do widzenia![/cyan]")
            break


def main():
    db = Database()
    agent = DealHunterAgent(db=db)

    command = sys.argv[1].lower() if len(sys.argv) > 1 else ""
    if command == "sync":
        handle_sync(sys.argv[2:])
        return

    if db.get_stats()["deals_count"] == 0:
        console.print("[yellow]Baza jest pusta. Najpierw pobierz gazetki:[/yellow] python -m cli.main sync")
        return

    if len(sys.argv) < 2:
        interactive_chat(agent)
        return

    if command == "search":
        if len(sys.argv) < 3:
            console.print("[red]Użycie: python -m cli.main search \"nazwa_produktu\"[/red]")
            return
        query = " ".join(sys.argv[2:])
        handle_search(query, agent)
    elif command in ["basket", "koszyk", "compare"]:
        if len(sys.argv) < 3:
            console.print("[red]Użycie: python -m cli.main basket \"masło, mleko, kawa\"[/red]")
            return
        query = " ".join(sys.argv[2:])
        handle_basket(query, agent)
    elif command == "chat":
        interactive_chat(agent)
    else:
        # Traktujemy jako bezpośrednie zapytanie
        full_query = " ".join(sys.argv[1:])
        console.print(Panel(agent.answer_customer_prompt(full_query), title="GazetkoAgent", border_style="cyan"))


if __name__ == "__main__":
    main()

