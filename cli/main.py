import os
import re
import sys
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.panel import Panel
from rich.text import Text
from rich.prompt import Prompt
from agent import apps
from agent.deal_hunter import DealHunterAgent
from db.database import Database
from scrapers.manager import ScraperManager
from models import STORE_METADATA, StoreName
from extractor.normalizer import strip_accents

console = Console()


def print_banner():
    banner = Text("🛒 GazetkoAgent - Inteligentny Asystent Zakupowy AI 🛒", style="bold green on black")
    console.print(Panel(banner, subtitle="Biedronka • Lidl • Aldi • Netto • Dino • Stokrotka • POLOmarket • Żabka", border_style="cyan"))


def _default_day(agent: DealHunterAgent):
    """Dzień zakupów, gdy klient go nie podał: None (dziś) albo — w święto — najbliższy dzień z otwartymi sklepami."""
    from agent.deal_hunter import day_label
    day, reason = agent.default_day()
    if reason is None:
        return None
    console.print(f"[yellow]📅 {reason} — pokazuję {day_label(day)}[/yellow] [dim](search, basket i lista: --dzien dziś)[/dim]")
    return day


def _take_day(args):
    """Wyjmuje z argumentów '--dzien jutro' → (reszta, dzień albo None); ValueError, gdy dnia nie da się odczytać."""
    from agent.shop_days import parse_day
    rest, day, i = [], None, 0
    while i < len(args):
        if args[i] in ("--dzien", "--dzień", "--kiedy"):
            value = args[i + 1] if i + 1 < len(args) else ""
            day = parse_day(value)
            if day is None:
                raise ValueError(f"Nie rozumiem dnia: {value or '(brak)'} (np. jutro, czwartek, 24.12)")
            i += 2
            continue
        rest.append(args[i])
        i += 1
    return rest, day


def handle_search(query: str, agent: DealHunterAgent, day=None):
    from agent.deal_hunter import day_label
    day = day or _default_day(agent)
    when = f" ({day_label(day)})" if day else ""
    console.print(f"[bold cyan]🔍 Szukanie promocji{when} dla:[/bold cyan] [bold yellow]{query}[/bold yellow]\n")
    deals, only_app = agent.search_with_apps(query, day=day)
    corrected = agent.correction(query)
    if corrected:
        console.print(f"[yellow]Nie znamy „{query}” – pokazujemy „{corrected}”.[/yellow]")
    if deals and not agent.same_kind(corrected or query, deals)[0]:
        console.print("[yellow]Dokładnie tego nie ma w promocji. Inne warianty i podobne produkty:[/yellow]")

    def print_only_app():
        for d in only_app:
            console.print(f"[blue]📱 {escape(apps.app_offer(d).text)}[/blue] – {escape(d.name)}")

    if not deals:
        console.print("[red]❌ Nie znaleziono żadnych aktualnych promocji dla tego produktu.[/red]")
        print_only_app()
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
        conditions += "".join(f"\n📱 {a.text}" for a in d.app_offers)

        table.add_row(
            store_display,
            d.name,
            f"{d.promo_price:.2f} zł",
            reg_display,
            disc_display,
            conditions
        )

    console.print(table)
    print_only_app()
    cheapest = deals[0]
    console.print(f"\n[bold green]🏆 Najniższa cena:[/bold green] [bold white]{cheapest.name}[/bold white] w [bold yellow]{cheapest.store.value}[/bold yellow] za [bold green]{cheapest.promo_price:.2f} zł[/bold green]!\n")


def handle_basket(query: str, agent: DealHunterAgent, exclude_app: bool = False, day=None, max_stores=None):
    from agent.deal_hunter import day_label
    day = day or _default_day(agent)
    when = f" na {day_label(day)}" if day else ""
    console.print(f"[bold cyan]🧺 Plan zakupów{when} dla:[/bold cyan] [bold yellow]{query}[/bold yellow]\n")
    items = agent.parse_customer_query_to_items(query)

    if not items:
        console.print("[red]❌ Nie udało się rozpoznać produktów w podanym zapytaniu.[/red]")
        return

    result = agent.compare_basket(items, exclude_app=exclude_app, day=day, max_stores=max_stores)
    if result.day_note:
        console.print(f"[bold red]⚠️  {result.day_note}[/bold red]\n")
    if not result.trips:
        console.print(Panel(result.recommendation, border_style="yellow"))
        return

    for trip in result.trips:
        meta = STORE_METADATA.get(trip.store)
        emoji = meta.logo_emoji if meta else "🏪"
        table = Table(title=f"{emoji} {trip.store.value} — {trip.total:.2f} zł", title_justify="left",
                      show_header=True, header_style="bold magenta")
        table.add_column("Pozycja", style="cyan")
        table.add_column("Produkt w promocji")
        table.add_column("Cena", justify="right", style="bold green")
        table.add_column("Warunki", style="italic blue")
        table.add_column("Gdzie indziej", style="dim")
        for i in trip.item_indexes:
            p = result.plan[i]
            d = p.choice.matched_deal
            alts = ", ".join(f"{a.store.value} {a.calculated_price:.2f}" for a in p.alternatives[:2])
            price = f"{p.choice.calculated_price:.2f} zł" + (f"\n[dim]za {p.choice.amount}[/dim]" if p.choice.amount else "")
            if p.choice.amount_note:
                price += f"\n[yellow]{p.choice.amount_note}[/yellow]"
            qty = p.item.quantity
            label = (f"{qty:g} {p.item.unit} " if p.item.unit else (f"{qty:g}× " if qty != 1 else "")).replace(".", ",")
            cond = d.conditions or ""
            if d.valid_to and d.valid_to == result.day:
                cond = (cond + "\n" if cond else "") + "[bold red]ostatni dzień promocji[/bold red]"
            if d.history_note:
                color = "red" if d.history_note.startswith(("od ", "było")) else "green"
                cond = (cond + "\n" if cond else "") + f"[{color}]{d.history_note}[/{color}]"
            table.add_row(label + p.item.label, d.name, price, cond, alts)
        console.print(table)

    outside = [p.item.label for p in result.plan if p.choice is None and p.status != "none"]
    nowhere = [p.item.label for p in result.plan if p.choice is None and p.status == "none"]
    if nowhere or outside:
        where = (f"kup przy okazji w: {', '.join(s.value for s in result.regular_stores)}"
                 if result.regular_stores else "kup gdziekolwiek")
        for title, labels in (("Bez promocji w gazetkach", nowhere), ("Poza tym planem", outside)):
            if labels:
                console.print(f"\n[yellow]{title} ({where}):[/yellow] {', '.join(labels)}")
    for note in agent.item_notes(result.plan, result.skipped_stores):
        console.print(f"[dim]• {note}[/dim]")
    for tip in agent._tips_text(result.plan):
        console.print(f"[bold yellow]💡[/bold yellow] {tip}")
    for a in result.app_savings:
        console.print(f"[bold blue]📱 {a.text}[/bold blue]")
    for sk in (sk for sk in result.skipped_stores if sk.extra_cost >= 0.005):
        console.print(f"[dim]Pomijamy sklep {sk.store.value}: {', '.join(sk.items)} – {agent.skip_reason(sk.extra_cost, result.trip_value)}.[/dim]")
    in_trips = [result.plan[i].choice.matched_deal for t in result.trips for i in t.item_indexes]
    on_promo = result.promo_count
    what = "Razem w promocjach" if on_promo == len(in_trips) else "Razem z cenami regularnymi"
    summary = f"\n[bold]{what}: {result.promo_total:.2f} zł[/bold]"
    if result.savings_vs_regular >= 0.5:
        known = f", policzone dla {result.regular_known} z {on_promo}" if result.regular_known < on_promo else ""
        summary += f" (ok. {result.savings_vs_regular:.2f} zł taniej niż normalnie{known})"
    console.print(summary)
    if len(result.options) > 1:
        console.print("\n[bold]Do wyboru[/bold] [dim](więcej sklepów: dopisz --sklepy N)[/dim]")
        for o in result.options:
            console.print(f"{'[green]✓[/green]' if o.selected else ' '} {agent.option_text(o)}" + (f" [dim]{o.note}[/dim]" if o.note else ""))
    for st in result.store_status:
        if st.status != "ok" and not result.day_note:   # w święto wiadomo, że sklepy są zamknięte
            console.print(f"[dim]{st.store.value}: {st.note}.[/dim]")


def _store_from_text(text: str):
    """'zabka' → Żabka, 'polo' → POLOmarket (bez polskich znaków i wielkości liter, wystarczy początek)."""
    t = strip_accents(text.lower())
    matches = [s for s in StoreName if strip_accents(s.value.lower()).startswith(t)]
    return matches[0] if len(matches) == 1 else None


def handle_settings(args, db: Database):
    """Moje sklepy, sklepy odwiedzane i tak oraz próg opłacalności dodatkowej wizyty."""
    usage = ("Użycie:\n"
             "  python -m cli.main sklepy                         pokaż ustawienia\n"
             "  python -m cli.main sklepy moje lidl biedronka dino  tylko te sklepy (albo: moje wszystkie)\n"
             "  python -m cli.main sklepy zawsze biedronka        chodzę tam i tak (albo: zawsze nic)\n"
             "  python -m cli.main sklepy prog 5                  dodatkowy sklep tylko, gdy oszczędza min. 5 zł\n"
             "  python -m cli.main sklepy bez-aplikacji biedronka  nie mam aplikacji ani karty tego sklepu (albo: bez-aplikacji nic)")
    settings = db.get_settings()
    if args:
        action, values = args[0].lower(), args[1:]
        if action in ("moje", "zawsze", "bez-aplikacji") and not values:
            console.print(usage)
            return
        if action in ("moje", "zawsze", "bez-aplikacji"):
            stores = []
            if not (len(values) == 1 and values[0].lower() in ("wszystkie", "nic", "brak", "zadne", "żadne")):
                for v in values:
                    store = _store_from_text(v.strip(","))
                    if store is None:
                        console.print(f"[red]Nie znam sklepu: {v}[/red] (dostępne: {', '.join(s.value for s in StoreName)})")
                        return
                    if store not in stores:
                        stores.append(store)
            if action == "moje":
                settings.my_stores = stores
                settings.regular_stores = [s for s in settings.regular_stores if not stores or s in stores]
            elif action == "bez-aplikacji":
                settings.no_app_stores = stores
            else:
                settings.regular_stores = stores
                if settings.my_stores:
                    settings.my_stores += [s for s in stores if s not in settings.my_stores]
        elif action in ("prog", "próg") and values:
            try:
                value = float(values[0].replace(",", ".").removesuffix("zł").strip())
            except ValueError:
                value = -1
            if not 0 <= value <= 100:
                console.print("[red]Próg to kwota w zł od 0 do 100, np. 5[/red]")
                return
            settings.trip_value = value
        else:
            console.print(usage)
            return
        db.save_settings(settings)
        console.print("[green]✓ Zapisano.[/green]")
    mine = ", ".join(s.value for s in settings.my_stores) or "wszystkie"
    regular = ", ".join(s.value for s in settings.regular_stores) or "—"
    value = f"{settings.trip_value:.2f}".replace(".", ",")
    no_app = ", ".join(f"{s.value} ({apps.app_name(s)})" for s in settings.no_app_stores) or "— (liczymy wszystkie ceny z aplikacją)"
    console.print(f"[bold]Moje sklepy:[/bold] {mine}\n"
                  f"[bold]Chodzę tam i tak:[/bold] {regular}\n"
                  f"[bold]Dodatkowy sklep, gdy oszczędza min.:[/bold] {value} zł\n"
                  f"[bold]Nie mam aplikacji ani karty:[/bold] {no_app}")
    present = db.get_stats()["store_counts"]
    missing = [s.value for s in settings.my_stores + settings.regular_stores if s.value not in present]
    if missing:
        console.print(f"[yellow]Brak aktualnych gazetek: {', '.join(dict.fromkeys(missing))}[/yellow]"
                      + (" — plan liczymy dla wszystkich sklepów." if all(s.value not in present for s in settings.my_stores) and settings.my_stores else ""))
    if not args:
        console.print(f"\n[dim]{usage}[/dim]")


def handle_preferences(args, db: Database):
    """Twoje warianty: "gdy piszę mleko, chodzi mi o 3,2% bez laktozy"."""
    from rich.markup import escape
    from extractor.variants import find_preference, with_preference
    settings = db.get_settings()
    if len(args) == 1:
        saved = find_preference(settings.preferences, args[0].lower())
        console.print(f"{escape(saved[0])} → [bold]{escape(saved[1])}[/bold]" if saved
                      else f"[yellow]Brak zapisanego wariantu dla „{escape(args[0])}”.[/yellow]")
        return
    if args:
        word, variant = " ".join(args[0].lower().split()), " ".join(args[1:]).strip()
        remove = variant in ("-", "")
        if remove and not find_preference(settings.preferences, word):
            console.print(f"[yellow]Brak zapisanego wariantu dla „{escape(word)}”.[/yellow]")
            return
        if not word or max(len(word), len(variant)) > 80:
            console.print("[red]Podaj słowo i wariant (najwyżej 80 znaków).[/red]")
            return
        settings.preferences = with_preference(settings.preferences, word, None if remove else variant)
        db.save_settings(settings)
        console.print(f"[green]✓ {'Usunięto' if remove else 'Zapisano'}.[/green]")
    for word, variant in settings.preferences.items():
        console.print(f"  {escape(word)} → [bold]{escape(variant)}[/bold]")
    if not settings.preferences:
        console.print("[dim]Brak zapisanych wariantów.[/dim]")
    if not args:
        console.print('\n[dim]Użycie: python -m cli.main woli mleko "3,2% bez laktozy"   (usuń: woli mleko -)[/dim]')


def handle_lists(args, agent: DealHunterAgent):
    """Zapisane listy zakupów: pokaż, zapisz, usuń albo policz plan dla listy."""
    from rich.markup import escape
    usage = ('Użycie:\n'
             '  python -m cli.main lista                                      pokaż zapisane listy\n'
             '  python -m cli.main lista "Co tydzień" --dzien jutro           plan zakupów dla listy\n'
             '  python -m cli.main lista zapisz "Co tydzień" "mleko, chleb"   zapisz (albo nadpisz) listę\n'
             '  python -m cli.main lista nazwa "Co tydzień" "Na sobotę"       zmień nazwę\n'
             '  python -m cli.main lista usun "Co tydzień"                    usuń listę')
    db = agent.db
    try:
        args, day = _take_day(args)
    except ValueError as e:
        console.print(f"[red]{escape(str(e))}[/red]")
        return
    exclude_app = "--bez-aplikacji" in args
    args = [a for a in args if a != "--bez-aplikacji"]
    if not args:
        lists = db.list_saved_lists()
        for sl in lists:
            console.print(f"[bold cyan]{escape(sl['name'])}[/bold cyan]: {escape(', '.join(sl['text'].splitlines()))}")
        if not lists:
            console.print("[yellow]Nie masz zapisanych list.[/yellow]")
        console.print(f"\n[dim]{escape(usage)}[/dim]")
        return

    action = strip_accents(args[0].lower())
    if action in ("zapisz", "nazwa", "usun") and len(args) < (2 if action == "usun" else 3):
        console.print(escape(usage))
        return
    if action == "zapisz":
        previous = db.find_saved_list(args[1])
        try:
            saved = db.save_list(args[1], " ".join(args[2:]))
        except ValueError as e:
            console.print(f"[red]{escape(str(e))}[/red]")
            return
        console.print(f"[green]✓ Zapisano listę[/green] [bold]{escape(saved['name'])}[/bold]: {escape(saved['text'])}")
        if previous and previous["text"] != saved["text"]:
            console.print(f"[dim]Poprzednio: {escape(previous['text'])}[/dim]")
        return

    name = args[1] if action == "nazwa" else " ".join(args[1:] if action == "usun" else args)
    found = db.find_saved_list(name)
    if found is None:
        known = ", ".join(sl["name"] for sl in db.list_saved_lists()) or "brak"
        console.print(f"[red]Nie ma listy „{escape(name)}”.[/red] Zapisane listy: {escape(known)}")
    elif action == "usun":
        db.delete_saved_list(found["id"])
        console.print(f"[green]✓ Usunięto listę[/green] [bold]{escape(found['name'])}[/bold] ({escape(found['text'])})")
    elif action == "nazwa":
        try:
            saved = db.save_list(" ".join(args[2:]), found["text"], found["id"])
        except ValueError as e:
            console.print(f"[red]{escape(str(e))}[/red]")
            return
        console.print(f"[green]✓ Zmieniono nazwę:[/green] {escape(found['name'])} → [bold]{escape(saved['name'])}[/bold]")
    elif db.get_stats()["deals_count"] == 0:
        console.print("[yellow]Baza jest pusta. Najpierw pobierz gazetki:[/yellow] python -m cli.main sync")
    else:
        handle_basket(found["text"], agent, exclude_app=exclude_app, day=day)


def handle_server(args):
    """Strona w przeglądarce, widoczna też z telefonu w tej samej sieci Wi-Fi."""
    import uvicorn
    from api.phone import lan_ip
    port = int(args[0]) if args and args[0].isdigit() else 8000
    local_only = "--lokalnie" in args
    host = "127.0.0.1" if local_only else "0.0.0.0"
    os.environ["GAZETKI_BIND"] = host   # dla kodu QR na telefon: z samego połączenia tego nie widać
    console.print(f"[bold green]GazetkoAgent:[/bold green] http://localhost:{port}")
    ip = None if local_only else lan_ip()
    if ip:
        console.print(f"[bold]Na telefonie[/bold] (ta sama sieć Wi-Fi): http://{ip}:{port}")
        console.print("[dim]Strona jest dostępna dla urządzeń w Twojej sieci domowej. Tylko ten komputer: --lokalnie[/dim]")
    uvicorn.run("api.app:app", host=host, port=port, log_level="warning")


def handle_history(query: str, db: Database):
    """Historia cen produktów (z kolejnych pobrań gazetek)."""
    rows = db.product_history(query)
    if not rows:
        console.print(f"[yellow]Brak historii cen dla „{query}”.[/yellow] Historia rośnie z każdym pobraniem gazetek (sync).")
        return
    table = Table(title=f"📈 Historia cen: {query}", show_header=True, header_style="bold magenta")
    table.add_column("Sklep", style="yellow")
    table.add_column("Produkt")
    table.add_column("Cena", justify="right", style="bold green")
    table.add_column("Ważna", style="dim")
    table.add_column("Warunki", style="italic blue")
    for r in rows:
        when = "–".join(x[8:10] + "." + x[5:7] for x in (r["valid_from"], r["valid_to"] or "") if x)
        table.add_row(r["store"], r["name"], f"{r['promo_price']:.2f} zł", when, r["conditions"] or "")
    console.print(table)


def handle_sync(store_names=None, notify_watch: bool = False):
    from datetime import datetime
    if notify_watch:
        from cli.automation import trim_log
        trim_log()
    console.print(f"[bold yellow]🔄 Pobieram aktualne gazetki (strony + OCR, może potrwać kilka minut)...[/bold yellow] [dim]{datetime.now():%Y-%m-%d %H:%M}[/dim]")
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
            console.print(f"  ❌ [cyan]{store.value}[/cyan]: {escape(res['error'])}")
        else:
            mark = "⚠️ " if res.get("warnings") else "✅"
            console.print(f"  {mark} [cyan]{store.value}[/cyan]: {res['leaflets']} gazetek, {res['deals']} ofert, {res.get('group_offers', 0)} promocji na grupy produktów")
        by_reason = {}
        for name, why in res.get("skipped", {}).items():
            by_reason.setdefault(why, []).append(name)
        lines = [("yellow", f"możliwe braki: {t}") for t in res.get("warnings", [])]
        lines += [("dim", t) for t in res.get("notes", [])]
        lines += [("dim", f"pominięte — {why}: {', '.join(names)}") for why, names in by_reason.items()]
        for style, text in lines:   # soft_wrap: w logu jedna informacja = jeden wiersz
            console.print(f"      [{style}]{escape(text)}[/{style}]", soft_wrap=True)

    results = sm.sync_all(stores, on_result=report)
    stats = sm.db.get_stats()
    console.print(f"\n[bold green]Gotowe.[/bold green] W bazie: {stats['deals_count']} ofert z {stats['leaflets_count']} gazetek.")

    incomplete = [name for name, res in results.items() if "error" in res or res.get("warnings")]
    if incomplete:
        console.print(f"[yellow]⚠️  Dane mogą być niepełne: {', '.join(incomplete)}.[/yellow] "
                      "Spróbuj później: python -m cli.main sync " + " ".join(incomplete))

    agent = DealHunterAgent(db=sm.db)
    statuses = agent.refresh_watchlist()
    if statuses:
        console.print()
        print_watchlist(statuses, title="👀 Obserwowane produkty po aktualizacji")

    if notify_watch:
        from cli.automation import notify, watch_notification
        message = watch_notification(statuses)
        failed = [name for name, res in results.items() if "error" in res]
        if results and len(failed) == len(results):
            message = "Nie udało się pobrać gazetek — sprawdź połączenie z internetem."
        if message:
            notify(message)

    from cli.alerts_cmd import after_sync
    after_sync(agent)   # telefon/e-mail — tylko gdy klient je włączył


def _price_label(d) -> str:
    if d.sold_by_weight and d.unit_price:
        return f"{d.unit_price:.2f} zł/kg"
    return f"{d.promo_price:.2f} zł"


def print_watchlist(statuses, title="👀 Obserwowane produkty"):
    if not statuses:
        console.print('[dim]Nic nie obserwujesz. Dodaj produkt:[/dim] python -m cli.main obserwuj "kawa lavazza" --max 40')
        return
    console.print(f"[bold cyan]{title}[/bold cyan]")

    def print_app_offers(st):   # tylko z aplikacją, której klient nie ma
        for a in st.app_offers[:3]:
            name = "" if a.price is None else f" – {a.name}"
            console.print(f"       [blue]📱 {escape(a.text + name)}[/blue]")

    for st in statuses:
        w = st.item
        limit = f" [dim](do {w.max_price:.2f} zł)[/dim]" if w.max_price is not None else ""
        new = set(st.new_ids)
        if st.error:
            console.print(f"  [dim]#{w.id}[/dim] [bold]{w.query[:60]}[/bold]: [red]{st.error}[/red] [dim](nie-obserwuj {w.id})[/dim]")
            continue
        if not st.deals and not st.group_offers:
            extra = f" — {st.above_max} {'promocja' if st.above_max == 1 else 'promocje'} powyżej limitu" if st.above_max else ""
            console.print(f"  [dim]#{w.id}[/dim] [bold]{w.query}[/bold]{limit}: [dim]brak promocji{extra}[/dim]")
            print_app_offers(st)
            continue
        badge = f" [bold black on yellow] {len(new)} NOWE [/bold black on yellow]" if new else ""
        console.print(f"  [dim]#{w.id}[/dim] [bold]{w.query}[/bold]{limit}{badge}")
        for d in st.deals[:5]:
            mark = "[yellow]★[/yellow] " if d.id in new else "  "
            cond = f" [italic blue]{d.conditions}[/italic blue]" if d.conditions else ""
            console.print(f"     {mark}[cyan]{d.store.value:<10}[/cyan] [bold green]{_price_label(d):>13}[/bold green]  {d.name}{cond}")
            for a in d.app_offers:
                console.print(f"       [blue]📱 {escape(a.text)}[/blue]")
        if len(st.deals) > 5:
            console.print(f"       [dim]…i {len(st.deals) - 5} więcej[/dim]")
        for g in st.group_offers:
            mark = "[yellow]★[/yellow] " if g.id in new else "  "
            console.print(f"     {mark}[cyan]{g.store.value:<10}[/cyan] [bold red]{g.mechanic:>13}[/bold red]  {g.title}")
        print_app_offers(st)


def handle_automation(args):
    from cli import automation
    if sys.platform != "darwin":
        console.print("Komenda „automat” działa tylko na macOS. Na serwerze gazetki pobiera co dzień usługa „sync” "
                      "z docker-compose.yml albo cron (README, „Uruchomienie na serwerze (Linux)”).")
        return
    action = strip_accents(args[0]) if args else ""
    if action in ("wlacz", "on"):
        hour, minute = 7, 30
        if len(args) > 1:
            m = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?", args[1])
            if not m or int(m.group(1)) > 23 or int(m.group(2) or 0) > 59:
                console.print("[red]Podaj godzinę jak 7:30[/red]")
                return
            hour, minute = int(m.group(1)), int(m.group(2) or 0)
        try:
            path = automation.enable(hour, minute)
        except RuntimeError as e:
            console.print(f"[red]Nie udało się włączyć: {e}[/red]")
            return
        console.print(f"[green]✓ Gazetki będą pobierane codziennie o {hour}:{minute:02d}[/green] (jeśli Mac śpi — po wybudzeniu).")
        console.print(f"[dim]Powiadomienie pokaże się, gdy obserwowany produkt wejdzie w nową promocję. Log: {automation.LOG_PATH}\nUstawienie: {path}[/dim]")
    elif action in ("wylacz", "off"):
        console.print("[green]✓ Wyłączono codzienne pobieranie.[/green]" if automation.disable()
                      else "Codzienne pobieranie nie było włączone.")
    elif action in ("test",):
        ok = automation.notify("Tak będą wyglądać powiadomienia o obserwowanych produktach.")
        console.print("[green]✓ Wysłano testowe powiadomienie.[/green]" if ok else "[red]Nie udało się wysłać powiadomienia.[/red]")
    else:
        st = automation.status()
        if st is None:
            console.print("Codzienne pobieranie gazetek jest [bold]wyłączone[/bold]. Włącz: python -m cli.main automat wlacz 7:30")
        else:
            console.print(f"Codzienne pobieranie: [bold green]włączone[/bold green], o {st['hour']}:{st['minute']:02d}"
                          f"{'' if st['loaded'] else ' [yellow](nie załadowane — uruchom: automat wlacz)[/yellow]'}. Log: {st['log']}")
            console.print("[dim]Wyłącz: python -m cli.main automat wylacz · test powiadomienia: python -m cli.main automat test[/dim]")


def handle_watch(args, agent: DealHunterAgent):
    max_price = None
    rest = []
    i = 0
    while i < len(args):
        if args[i] in ("--max", "--do") and i + 1 < len(args):
            max_price = float(args[i + 1].replace(",", ".").replace("zł", ""))
            i += 2
            continue
        rest.append(args[i])
        i += 1
    query = " ".join(rest).strip()
    # 'kawa lavazza do 40 zł' też działa
    m = re.search(r"\s+(?:do|max|poniżej|ponizej)\s+(\d+(?:[.,]\d+)?)\s*(?:zł|zl)?$", query)
    if m and max_price is None:
        max_price = float(m.group(1).replace(",", "."))
        query = query[:m.start()].strip()
    if not query:
        console.print('[red]Użycie: python -m cli.main obserwuj "kawa lavazza" [--max 40][/red]')
        return
    try:
        st = agent.add_watch(query, max_price)
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        return
    console.print(f"[green]✓ Obserwujesz:[/green] [bold]{st.item.query}[/bold]" +
                  (f" do {max_price:.2f} zł" if max_price is not None else "") +
                  ". Po każdym [bold]sync[/bold] zobaczysz, co doszło.\n")
    print_watchlist([st], title="Teraz w promocji")


def interactive_chat(agent: DealHunterAgent):
    print_banner()
    console.print("[dim]Wpisz pytanie (np. 'ile kosztuje kawa w biedronce', 'masło, jaja i mleko - gdzie najtaniej'), lub 'exit' aby zakończyć.[/dim]\n")

    day = _default_day(agent)
    while True:
        try:
            user_input = Prompt.ask("[bold green]Ty[/bold green]")
            if not user_input or user_input.strip().lower() in ["exit", "quit", "q"]:
                console.print("[cyan]Do widzenia! Udanych i tanich zakupów! 👋[/cyan]")
                break

            response = agent.answer_customer_prompt(user_input, day=day)
            console.print(Panel(response, title="GazetkoAgent", border_style="cyan"))
        except (KeyboardInterrupt, EOFError):
            console.print("\n[cyan]Do widzenia![/cyan]")
            break


def main():
    db = Database()
    agent = DealHunterAgent(db=db)

    command = sys.argv[1].lower() if len(sys.argv) > 1 else ""
    if command == "sync":
        args = sys.argv[2:]
        handle_sync([a for a in args if not a.startswith("--")], notify_watch="--powiadom" in args)
        return
    if command == "automat":
        handle_automation(sys.argv[2:])
        return
    if command == "powiadomienia":
        from cli.alerts_cmd import handle_alerts
        handle_alerts(sys.argv[2:], agent)
        return
    if command in ("obserwuj", "watch"):
        handle_watch(sys.argv[2:], agent)
        return
    if command in ("sklepy", "ustawienia", "settings"):
        handle_settings(sys.argv[2:], db)
        return
    if command in ("woli", "wole", "wolę"):
        handle_preferences(sys.argv[2:], db)
        return
    if command in ("lista", "listy"):
        handle_lists(sys.argv[2:], agent)
        return
    if command in ("obserwowane", "watchlist"):
        print_watchlist(agent.watchlist())
        return
    if command in ("nie-obserwuj", "unwatch"):
        key = " ".join(sys.argv[2:]).strip().lstrip("#")
        if key and db.remove_watch(key):
            console.print(f"[green]✓ Usunięto z obserwowanych:[/green] {key}")
        else:
            console.print("[red]Nie ma takiego obserwowanego produktu.[/red] Lista: python -m cli.main obserwowane")
        return

    if db.get_stats()["deals_count"] == 0:
        console.print("[yellow]Baza jest pusta. Najpierw pobierz gazetki:[/yellow] python -m cli.main sync")
        return

    if len(sys.argv) < 2:
        interactive_chat(agent)
        return

    if command == "search":
        if len(sys.argv) < 3:
            console.print("[red]Użycie: python -m cli.main search \"nazwa_produktu\" [--dzien jutro][/red]")
            return
        try:
            rest, day = _take_day(sys.argv[2:])
        except ValueError as e:
            console.print(f"[red]{e}[/red]")
            return
        handle_search(" ".join(rest), agent, day=day)
    elif command in ["basket", "koszyk", "compare"]:
        if len(sys.argv) < 3:
            console.print("[red]Użycie: python -m cli.main basket \"masło, mleko, kawa\" "
                          "[--bez-aplikacji] [--sklepy 1] [--dzien jutro|czwartek|24.12][/red]")
            return
        try:
            rest, day = _take_day(sys.argv[2:])
        except ValueError as e:
            console.print(f"[red]{e}[/red]")
            return
        max_stores = None
        if "--sklepy" in rest:
            i = rest.index("--sklepy")
            value = rest[i + 1] if i + 1 < len(rest) else ""
            if not value.isdecimal() or not 1 <= int(value) <= 20:
                console.print("[red]Po --sklepy podaj, do ilu sklepów najwyżej pójdziesz, np. --sklepy 1[/red]")
                return
            max_stores = int(value)
            del rest[i:i + 2]
        exclude_app = "--bez-aplikacji" in rest
        query = " ".join(a for a in rest if a != "--bez-aplikacji")
        handle_basket(query, agent, exclude_app=exclude_app, day=day, max_stores=max_stores)
    elif command == "okazje":
        from cli.best_cmd import handle_best
        try:
            _, day = _take_day(sys.argv[2:])
        except ValueError as e:
            console.print(f"[red]{escape(str(e))}[/red]")
            return
        handle_best(agent, day or _default_day(agent))
    elif command in ("serwer", "server", "serve"):
        handle_server(sys.argv[2:])
    elif command in ("historia", "history"):
        if len(sys.argv) < 3:
            console.print("[red]Użycie: python -m cli.main historia \"masło\"[/red]")
            return
        handle_history(" ".join(sys.argv[2:]), db)
    elif command == "chat":
        interactive_chat(agent)
    else:
        # Traktujemy jako bezpośrednie zapytanie
        full_query = " ".join(sys.argv[1:])
        console.print(Panel(agent.answer_customer_prompt(full_query, day=_default_day(agent)), title="GazetkoAgent", border_style="cyan"))


if __name__ == "__main__":
    main()

