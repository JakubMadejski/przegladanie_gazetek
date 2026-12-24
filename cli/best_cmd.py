"""Polecenie `okazje`: najlepsze sprawdzone obniżki z moich sklepów."""
from datetime import date
from typing import Optional

from rich.console import Console
from rich.markup import escape
from rich.table import Table

from agent.best_deals import best_deals
from agent.deal_hunter import DealHunterAgent, day_label
from models import STORE_METADATA

console = Console()


def handle_best(agent: DealHunterAgent, day: Optional[date] = None, limit: int = 20):
    day = day or date.today()
    offers = best_deals(agent, day, limit)
    if not offers:
        console.print(f"[yellow]Brak sprawdzonych okazji na {day_label(day)}.[/yellow] "
                      "[dim]Pokazujemy tylko obniżki, które potwierdza gazetka albo historia cen.[/dim]")
        return
    table = Table(title=f"🏷️  Najlepsze okazje: {day_label(day)}", title_justify="left", header_style="bold magenta")
    table.add_column("Sklep", style="cyan", no_wrap=True)
    table.add_column("Produkt")
    table.add_column("Cena", justify="right", style="bold green", no_wrap=True)
    table.add_column("Było", justify="right", style="dim", no_wrap=True)
    table.add_column("Dlaczego", style="yellow")
    table.add_column("Warunki", style="italic blue")
    for o in offers:
        meta = STORE_METADATA.get(o.deal.store)
        name = escape(o.name)
        if o.also:
            stores = sorted({a.store.value for a in o.also if a.store != o.deal.store})
            name += f"\n[dim]+ {len(o.also)} podobne{' (też ' + ', '.join(stores) + ')' if stores else ''}[/dim]"
        table.add_row(f"{meta.logo_emoji if meta else '🏪'} {o.deal.store.value}", name, o.price_label, o.regular_label,
                      ", ".join(o.reasons), escape(o.deal.conditions or ""))
    console.print(table)
    console.print("[dim]Tylko jedzenie i chemia z obniżką potwierdzoną w gazetce albo w historii cen; "
                  "bez alkoholu i podejrzanie dużych rabatów.[/dim]")
