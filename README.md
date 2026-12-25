# 🛒 GazetkoAgent - Inteligentny Asystent Zakupowy & Analizator Gazetek

Autonomiczny agent AI analizujący gazetki promocyjne najpopularniejszych sieci handlowych w Polsce (**Biedronka**, **Lidl**, **Aldi**, **Netto**, **Dino**, **Stokrotka**, **POLOmarket**, **Żabka**). Agent potrafi interpretować zapytania w języku naturalnym, porównywać ceny pojedynczych produktów oraz układać plan zakupów (co i gdzie kupić w promocji), uwzględniając warunki specjalne (np. karty lojalnościowe, wielopaki, limity).

---

## 🌟 Kluczowe funkcjonalności prototypu

1. **Baza Danych & Inteligentne Wyszukiwanie (SQLite + FTS5)**:
   - Pełna obsługa języka polskiego i normalizacja znaków diakrytycznych (`masło` = `maslo`).
   - Wyszukiwanie pełnotekstowe po nazwach, markach, kategoriach i warunkach promocji.
2. **Ekstraktor Ofert & Normalizator Cen**:
   - Przeliczanie cen jednostkowych (za kg / litr / sztukę).
   - Wykrywanie i analiza haczyków/warunków promocji (*„z aplikacją Moja Biedronka”*, *„karta Lidl Plus”*, *„drugi 50% taniej”*, *„limit 3 kg”*).
   - Automatyczna kategoryzacja produktów (nabiał, mięso, owoce/warzywa, kawa itp.).
3. **Mózg Agenta Zakupowego (`DealHunterAgent`)**:
   - Rozpoznawanie intencji użytkownika z dowolnego tekstu (np. *„Gdzie najtaniej kupię masło, banany i filet z kurczaka?”*).
   - Ekstrakcja produktów, ilości i wag (*„2x masło”*, *„1kg kurczaka”*).
   - Plan zakupów: dla każdej pozycji z listy najtańsza porównywalna promocja; sklep, który oszczędza mniej niż Twój próg (domyślnie 10 zł), jest pomijany, a pozycje bez promocji trafiają na listę „kup gdziekolwiek”. Do wyboru są trzy możliwości na te same zakupy: jeden sklep (ten, który ma ceny najwięcej pozycji), dwa sklepy i najtaniej. Gazetki zawierają głównie promocje, więc przy każdej piszemy, których cen nie znamy, zamiast je zgadywać.
   - Cena „przy zakupie 3 szt.” / „drugi 50% taniej” liczy się tylko, gdy na liście jest tyle sztuk (`3x masło`); dla jednej sztuki plan pokazuje podpowiedź „kup 3 szt. po 1,99 zł” z przyciskiem, który zmienia ilość.
   - Towar na wagę (luzem, „na wagę”, ryby i mięso „za 100 g”) jest liczony za kilogram: „karp” to 1 kg, „500 g karpia” to pół kilo. Towar pakowany liczymy w całych opakowaniach: „1,5 l mleka” to 2 kartony, „10 jajek” to jedno opakowanie 10 szt.
   - Promocje na całe grupy produktów bez jednej ceny („Wszystkie parówki Tarczyński — 2+2 gratis”, „Wszystkie kawy Lavazza — drugi 60% taniej”) są czytane z OCR stron i pokazywane w wyszukiwarce oraz przy pasujących pozycjach planu.
   - Każda oferta ma rozpoznany rodzaj produktu (mięso, wędliny, nabiał, chemia, dom…) — `extractor/taxonomy.py`. Dzięki temu „schab” nie podpowiada schabu wędzonego ani nadziewanego, „jajka” nie dają Kinder Niespodzianki, a „parówki” mopa parowego. Produkty innego rodzaju z tym samym słowem są pokazywane osobno („Inne produkty ze słowem…”).
   - Lista zakupów rozumie ilości pisane słowami: „pół kg karpia”, „półtora litra mleka”, „dwa masła”, „20 dkg szynki”, „masło x2”.
   - Obserwowane produkty: zapisujesz, na co czekasz („kawa lavazza”, „karp do 20 zł”), a po każdym `sync` widać, gdzie jest promocja i które oferty są nowe. Lista jest w tabeli `watchlist` w bazie i przetrwa kolejne synchronizacje.
4. **Interaktywny interfejs CLI (`rich`)**:
   - Tryb konwersacyjny, wyszukiwarka tabelaryczna i plan zakupów dla listy.

---

## 🚀 Jak uruchomić prototyp

### 1. Środowisko wirtualne i zależności
```bash
# Aktywacja środowiska
source .venv/bin/activate

# Instalacja zależności (jeśli potrzebne)
pip install -r requirements.txt
```

### 2. Przykłady użycia CLI

#### 🔍 Wyszukanie promocji na pojedynczy produkt
```bash
python -m cli.main search "kawa ziarnista"
python -m cli.main search "masło"
```

#### 🧺 Plan zakupów: co i gdzie kupić w promocji
```bash
python -m cli.main basket "2x masło, 1kg kurczaka, kawa, mleko, banany"
python -m cli.main basket "masło, mleko, kawa" --bez-aplikacji   # bez cen z aplikacją/kartą
python -m cli.main basket "masło, karp, jajka" --dzien środa      # plan na dany dzień (jutro, czwartek, 23.12)
```

W święto i niedzielę niehandlową, gdy otwarte są tylko Żabki, wyszukiwarka i plan (na stronie i w terminalu) domyślnie
pokazują najbliższy dzień z otwartymi sklepami. Dzisiejszy dzień można nadal wybrać na pasku dni albo przez `--dzien dziś`.
Kto w „Moich sklepach” ma tylko Żabkę, zostaje przy dzisiaj.

#### 📝 Zapisane listy
W zakładce „Lista zakupów” zapiszesz listę pod nazwą i wczytasz ją jednym kliknięciem (od razu z planem); ✎ zmienia nazwę
i produkty albo usuwa listę. Niezapisany tekst listy też przetrwa zamknięcie strony. W terminalu (wielkość liter i polskie
znaki w nazwie nie mają znaczenia):
```bash
python -m cli.main lista                                      # pokaż zapisane listy
python -m cli.main lista zapisz "Co tydzień" "mleko, chleb"   # zapisz albo nadpisz
python -m cli.main lista "Co tydzień" --dzien jutro           # plan zakupów dla listy
python -m cli.main lista nazwa "Co tydzień" "Na sobotę"       # zmień nazwę
python -m cli.main lista usun "Co tydzień"
```

#### 📈 Historia cen
Każde pobranie gazetek dopisuje ceny do historii, a wyniki pokazują np. „od 24.12 taniej: 1,99 zł”,
„było taniej: 3,99 zł (do 14.12)” albo „najniższa cena od 5 tyg.”.
```bash
python -m cli.main historia "karp"
```

#### 🏷️ Najlepsze okazje
```bash
python -m cli.main okazje                   # najlepsze sprawdzone obniżki na najbliższy dzień zakupów
python -m cli.main okazje --dzien sobota
```
Jedzenie i chemia z „Moich sklepów”; produkty obserwowane i z zapisanych list są na początku („z Twojej listy”). OCR się myli,
więc pokazujemy tylko obniżki, które da się sprawdzić: cena regularna stoi w opisie tej oferty i zgadza się z wydrukowanym
procentem albo ta sama oferta była niedawno droższa w historii cen. Odpadają rabaty ponad 70%, ceny regularne oderwane od historii
lub innych sklepów, oferty, które niedawno były tańsze albo są tańsze w innym Twoim sklepie, i alkohol. To samo zwraca
`GET /api/best?day=2026-12-28&limit=20`. Reguły: `agent/best_deals.py`.

W przeglądarce ta sekcja jest na stronie startowej, zanim czegoś poszukasz: dla wybranego dnia, z podglądem gazetki,
„Zła oferta?” i przyciskiem „+ Do listy”.

#### 🏪 Moje sklepy i opłacalność dodatkowej wizyty
W przeglądarce: „Ustawienia” w prawym górnym rogu. W terminalu:
```bash
python -m cli.main sklepy                              # pokaż ustawienia
python -m cli.main sklepy moje lidl biedronka dino     # wyszukiwarka i plan tylko w tych sklepach (albo: moje wszystkie)
python -m cli.main sklepy zawsze biedronka             # tam chodzę i tak (albo: zawsze nic)
python -m cli.main basket "masło, mleko" --sklepy 1   # najlepszy plan w jednym sklepie (2: w dwóch)
python -m cli.main sklepy prog 5                       # dodatkowy sklep tylko, gdy oszczędza min. 5 zł
python -m cli.main sklepy bez-aplikacji biedronka      # nie mam aplikacji ani karty tego sklepu (albo: bez-aplikacji nic)
```
Sklep, do którego chodzisz i tak, nie jest liczony jako dodatkowa wizyta: przy tej samej cenie plan wybiera ten sklep,
a pozycje z innych sklepów, które oszczędzają mniej niż Twój próg, przenosi właśnie tam. Próg 0 zł oznacza, że każda
pozycja trafia tam, gdzie jest najtaniej. Ustawienia są zapisane w bazie (tabela `settings`).

#### 📱 Nie mam tej aplikacji
Domyślnie liczymy wszystkie ceny z aplikacją i kartą. W „⚙️ Ustawieniach” wyłącz „mam aplikację” przy sklepach, których
aplikacji ani karty nie masz. Ich ceny z aplikacją nie są wtedy wyborem planu, „najtaniej” w wyszukiwarce, okazją ani alertem:
liczy się zwykła cena z tej samej gazetki, a gdy jej nie ma, cena regularna (oznaczona, i nie jest powodem dodatkowej wizyty).
Nic nie znika po cichu: „Z aplikacją Moja Biedronka: 1,99 zł zamiast 3,49 zł”, a gdy aplikacja obniżyłaby cały plan o co najmniej
2 zł — „Aplikacja Lidl Plus obniżyłaby ten plan o 12,40 zł” (różnica dwóch policzonych planów).
Przełącznik „Bez aplikacji i kart” (`--bez-aplikacji`) pomija wszystkie aplikacje na jeden raz i nie zmienia ustawień.

Ceny za punkty („za 20 Płatków”, „za 280 frikasów”) są zawsze tylko podpowiedzią, także gdy masz aplikację.
Co jest ceną z aplikacją, rozstrzyga jedno miejsce: `models/conditions.py`; reguły zamiany cen są w `agent/apps.py`.

#### 🥛 Warianty: „mleko” to zwykłe mleko
Samo słowo oznacza zwykły produkt: „mleko” nie wybierze mleka smakowego ani w proszku, a „cukier” cukru pudru — takie oferty
są osobno, w „innych produktach”. Dopisany wariant jest traktowany dosłownie: „mleko 3,2%”, „mleko bez laktozy”,
„jajka wolny wybieg”, „kawa lavazza”. Gdy oferta nie podaje np. procentu tłuszczu, trafia do podobnych, a nie do planu.

Jeśli zawsze kupujesz ten sam wariant, zapisz go raz („Ustawienia” → „Co masz na myśli?” albo w terminalu):
```bash
python -m cli.main woli mleko "3,2% bez laktozy"   # „mleko” na liście = mleko 3,2% bez laktozy
python -m cli.main woli                            # pokaż zapisane warianty
python -m cli.main woli mleko -                    # usuń
```
Plan pokazuje wtedy „mleko (Twój wariant: 3,2% bez laktozy)”, a gdy tego wariantu nie ma w promocji, mówi o tym i podaje inne.
Wariant działa tylko dla samego słowa: „mleko 2%” i „mleko zwykłe” zostają bez zmian. Reguły są w `extractor/variants.py`.

Literówki („kruczak”) są poprawiane tylko na bardzo podobne słowo, a plan i wyszukiwarka piszą, co poprawiono.

#### 📄 Oferta „W gazetce”
Małe zdjęcia produktów pochodzą z tych samych stron: przy `sync` Mac (Apple Vision, macOS 14+) wycina z gazetki produkt i zapisuje miniaturkę (ok. 5 KB) w `data/leaflets/<sklep>/<gazetka>/thumbs/`. Zdjęcie ma ok. 75–95% ofert, zależnie od sklepu. Gdy nie wiadomo na pewno, które zdjęcie należy do oferty, zostaje emoji. Pierwszy raz trwa to ok. 2–3 minuty dla wszystkich sklepów, a strony już policzone nie zajmują czasu. Na serwerze z Linuksem nowe miniaturki nie powstają; te skopiowane z Maca razem z `data/` działają.

Przy każdej ofercie odczytanej ze strony gazetki (wszystkie sklepy poza Netto) jest przycisk „📄 W gazetce”:
pokazuje wycięty fragment strony z tą ofertą, a pod nim link do całej strony. Tak sprawdzisz cenę i warunki u źródła,
gdy OCR coś pomylił.

#### 📱 Lista zakupów na telefonie
```bash
python -m cli.main serwer            # strona dostępna w sieci domowej (Wi-Fi), pokazuje adres
python -m cli.main serwer 8000 --lokalnie   # tylko na tym komputerze
```
W planie zakupów kliknij „Lista do sklepu” i zeskanuj kod QR telefonem podłączonym do tej samej sieci Wi-Fi.
Lista jest podzielona na sklepy, a pozycje odhacza się w sklepie.
Udostępnione listy są w bazie przez 30 dni. Lista raz otwarta w domu zostaje w telefonie: ten sam link otworzysz potem
w sklepie, także bez zasięgu (nie odświeżaj wtedy strony: przeglądarka chce ją pobrać na nowo; otwórz link jeszcze raz).

**Wspólna lista domowników.** Ten sam kod QR może zeskanować kilka osób: widzą nawzajem swoje odhaczenia i pozycje
dopisane na dole listy („+ Dopisz”, najwyżej 100; usunąć można tylko dopisane, nie te z planu).
- Zmiany krążą co ok. 5 sekund, gdy lista jest na ekranie i telefon ma połączenie z domowym serwerem.
- W sklepie, na danych komórkowych, domowy serwer jest zwykle nieosiągalny. Odhaczenia czekają wtedy w telefonie
  i wysyłają się, gdy otworzysz listę w domu — do tego czasu inni ich nie widzą. Na żywo także w sklepie działa to tylko,
  gdy serwer jest dostępny z internetu (np. tunel z [DEPLOYMENT.md](DEPLOYMENT.md)).
- Telefon wysyła tylko pozycje, które na nim zmieniono. Gdy dwie osoby zmienią tę samą, wygrywa zmiana,
  która dotarła na serwer później.
- „Odznacz wszystko” działa u wszystkich (najpierw pyta), ale tylko na odhaczenia, które ten telefon już widzi.
- Kto ma link, może listę zmieniać: innego hasła nie ma.

#### 🔒 Kto może korzystać ze strony
Zmiany (obserwowane, ustawienia, listy) można zapisywać tylko z samej strony GazetkoAgent, nie z innych stron otwartych
w przeglądarce. Serwer odpowiada pod `localhost`, adresem w sieci domowej (np. `192.168.x.x`) i nazwą `*.local`.
Resztę dopuszczają zmienne środowiskowe (kilka wartości po przecinku):

| Zmienna | Kiedy | Przykład |
|---|---|---|
| `GAZETKI_HOSTS` | własna domena, tunel albo serwer proxy | `gazetki.mojadomena.pl, *.trycloudflare.com` |
| `GAZETKI_ORIGINS` | strona na innym serwerze korzysta z tego API | `https://mojadomena.pl` |
| `GAZETKI_ADRES` | kod QR na telefon ma prowadzić pod ten adres (np. Docker) | `http://192.168.1.20:8000` |
| `GAZETKI_BIND` | serwer uruchamiany bez `cli.main serwer`: na czym nasłuchuje | `0.0.0.0` |

#### 💬 Swobodne zapytanie w języku naturalnym
```bash
python -m cli.main "Gdzie najtaniej kupię schab, olej i 10 jajek?"
```

#### 🤖 Tryb interaktywnego czatu
```bash
python -m cli.main chat
```

#### 🔔 Obserwowane produkty
```bash
python -m cli.main obserwuj "kawa lavazza"           # dodaj
python -m cli.main obserwuj "karp" --max 20          # z limitem ceny (towar na wagę: za kg)
python -m cli.main obserwowane                       # co teraz jest w promocji
python -m cli.main nie-obserwuj "karp"               # usuń (nazwa albo numer)
```
To samo jest w zakładce „Obserwowane” na stronie. Po każdym `sync` raport pokazuje obserwowane produkty, a nowe oferty są oznaczone ★.

#### ⏰ Codzienne pobieranie w tle + powiadomienia (macOS, za darmo)
```bash
python -m cli.main automat wlacz 7:30   # codziennie o 7:30 (jeśli Mac śpi — po wybudzeniu)
python -m cli.main automat              # status
python -m cli.main automat test         # testowe powiadomienie
python -m cli.main automat wylacz
```
Działa przez `launchd` (plik `~/Library/LaunchAgents/pl.gazetkoagent.sync.plist`). Po pobraniu gazetek pokazuje powiadomienie, gdy obserwowany produkt wejdzie w nową promocję. Log: `data/sync.log`.

#### 📱 Alerty na telefon lub e-mail (opcjonalne, za darmo)
Domyślnie **wyłączone**: dopóki sam ich nie włączysz, nic o obserwowanych produktach nie opuszcza komputera.
```bash
python -m cli.main powiadomienia                  # status
python -m cli.main powiadomienia ntfy             # aplikacja ntfy (Android, iPhone), publiczny serwer ntfy.sh
python -m cli.main powiadomienia ntfy --serwer https://ntfy.mojadomena.pl   # własny serwer
python -m cli.main powiadomienia email            # przez Twój serwer poczty (SMTP), zapyta o dane i hasło
python -m cli.main powiadomienia test             # wiadomość próbna
python -m cli.main powiadomienia wylacz           # wyłącz (--usun: skasuj też temat i hasło)
```
Po każdym `sync` (także z `automat`) przychodzi najwyżej jedna wiadomość: nowe i tańsze oferty obserwowanych produktów oraz
„ostatni dzień”. Gdy nie ma nic nowego — cisza; ta sama oferta nie przychodzi drugi raz. Liczą się „Moje sklepy”, limit ceny
i dni otwarcia (promocja „do niedzieli” niehandlowej kończy się w sobotę). Gdy wysyłka się nie uda, oferty pójdą przy następnym
pobraniu, a `powiadomienia` pokaże powód.

**Prywatność.** Temat na publicznym ntfy.sh nie ma hasła: kto zna jego nazwę, czyta wiadomości (widzi je też właściciel serwera).
Dlatego temat jest losowy (26 znaków) — traktuj go jak hasło — a na ntfy.sh wiadomości domyślnie są bez nazw produktów
(`--z-nazwami` / `--bez-nazw`). Ustawienia są w `~/.config/gazetkoagent/` (pliki 0600, poza gitem i bazą). Hasło SMTP program
zapisuje w `smtp-haslo` w tym katalogu albo bierze ze zmiennej `GAZETKO_SMTP_PASSWORD` (codzienne pobieranie w tle jej nie widzi);
token własnego serwera ntfy: `ntfy --token` albo `GAZETKO_NTFY_TOKEN`. Hasło idzie tylko szyfrowanym połączeniem.

#### 🚫 Źle odczytane oferty
OCR czasem pomyli cenę albo nazwę. Przy każdej ofercie na stronie jest „Zła oferta?” — ukryta oferta znika z wyszukiwarki, planu i obserwowanych, także po kolejnych synchronizacjach. Lista ukrytych (z przyciskiem „Przywróć”) jest w zakładce „Obserwowane”.

#### 🔄 Pobranie aktualnych gazetek (ręcznie, za darmo)
```bash
python -m cli.main sync              # wszystkie sklepy
python -m cli.main sync biedronka    # jeden sklep
```

Skąd są dane:

| Sklep | Źródło | Jak czytamy oferty |
|---|---|---|
| Lidl | lidl.pl → API gazetek (leaflets.schwarz); jedzenie poznajemy po opisach stron, nie po nazwie gazetki | OCR stron |
| Biedronka | biedronka.pl/gazetki → leaflet-api | OCR stron |
| Dino | marketdino.pl (dane strony z produktami i cenami) | gotowe dane; warunki promocji i potwierdzenie ceny z OCR stron |
| Żabka | zabka.pl → gazetka.zabka.pl (Publitas) | OCR stron |
| Netto | publiczne API Tjek (to samo, z którego korzysta netto.pl) | gotowe dane: nazwa, cena, gramatura, warunki — bez OCR |
| Aldi | aldi.pl/gazetki → gazetki.aldi.pl (iPaper) | OCR stron, błędy liter poprawiane tekstem stron z przeglądarki |
| Stokrotka | stokrotka.pl/oferta/gazetki-promocyjne → PDF gazetki Supermarket i katalogów z datami (bez Express) | OCR stron z PDF (cena pod nazwą, w kafelkach), daty sekcji i kafelków |
| POLOmarket | polomarket.pl/gazetka → gazetki.polomarket.pl (FlippingBook) | OCR stron |

Kaufland i Carrefour blokują automatyczne pobieranie (HTTP 403), a Auchan nie udostępnia gazetek w formie do odczytu — tych sklepów nie ma.

**Gdy coś się nie pobierze.** Przerwane połączenia i błędy serwera (5xx) są ponawiane z rosnącą przerwą, a brakujące strony próbujemy pobrać jeszcze raz na końcu gazetki; odmowy (403) i zdjętych gazetek (404) nie ponawiamy. Wynik `sync` (i `data/sync.log`) pokazuje przy sklepie ⚠️ „możliwe braki”, gdy strony lub gazetki się nie udały albo ofert jest podejrzanie mało, a pod spodem — które gazetki pominięto i dlaczego. Oferty z nieudanych stron i gazetek zostają z poprzedniego razu do końca swojej ważności, a z gazetki zdjętej przez sklep przed terminem — najwyżej 2 dni. Oferty po terminie nie są pokazywane, nawet gdy sync od kilku dni nie działa.

Przy synchronizacji poprawiamy typowe błędy OCR: cyfry w słowach („N1pój” → „Napój”, „Szynk1” → „Szynka”, tylko gdy poprawione słowo występuje w innych ofertach) i tę samą ofertę odczytaną kilka razy z różnymi literówkami.

Nazwy z OCR przed pokazaniem są czyszczone (`extractor/names.py`): bez strzępków metki („ZŁ/SZT.”) i napisów z opakowań, z wielkich liter na zwykłe, a zgubione ogonki i „ł” wracają tylko na słowo znane z pewnej pisowni („raciate” → „łaciate”).

**Oferty niepotwierdzone** (`unconfirmed`): ceny Dino pochodzą z danych strony, więc każdą porównujemy z opisem w wydrukowanej gazetce. Gdy opisu nie ma albo mówi co innego, oferta jest oznaczona; jeśli dwa napisy w gazetce zgodnie podają inną cenę niż strona, liczy się cena z gazetki. W sklepach z OCR oznaczamy tylko ceny, których dwa odczyty się różnią, a opis nie rozstrzyga. `low_30` to wydrukowana najniższa cena z 30 dni, a `size_label` wielkość opakowania („6 szt.”, „4 x 100 g”).

OCR działa lokalnie, bez kluczy API i opłat: na macOS przez framework Vision (`pyobjc`), na Linuksie przez RapidOCR ([Uruchomienie na serwerze](#-uruchomienie-na-serwerze-linux)). Strony gazetek i wyniki OCR są zapisywane w `data/leaflets/` (nazwa pliku zawiera skrót adresu obrazka, więc gdy sklep podmieni stronę, pobieramy ją od nowa), dzięki czemu ponowny sync tej samej gazetki nie pobiera jej drugi raz. OCR nie jest nieomylny: ceny są sprawdzane rachunkiem gramatura × cena za kg/l, ale pojedyncze pomyłki w nazwach i cenach się zdarzają.

---

## 🐧 Uruchomienie na serwerze (Linux)

Aplikacja działa też bez Maca, na małym serwerze albo Raspberry Pi 4/5 z 64-bitowym systemem (x86_64 lub arm64, najlepiej od 4 GB pamięci: sam OCR bierze ok. 1,4 GB). Wszystko jest darmowe i lokalne.

```bash
docker compose up -d --build      # strona + codzienne pobieranie gazetek
docker compose logs -f sync       # postęp; pierwsze pobranie rusza od razu, gdy baza jest pusta
docker compose run --rm sync python -m cli.main sync lidl   # pobranie ręczne
docker compose run --rm sync python -m cli.main powiadomienia   # powiadomienia na telefon i e-mail
```

Dane (baza, strony gazetek, ustawienia powiadomień) są w wolumenie `dane`, aplikacja działa bez uprawnień roota, w strefie Europe/Warsaw. Ustawienia można wpisać do pliku `.env` obok `docker-compose.yml`:

| Zmienna | Domyślnie | Do czego |
|---|---|---|
| `GAZETKI_HASLO` | brak | hasło do całej strony (login dowolny) |
| `GAZETKI_BIND` | `127.0.0.1` | adres, na którym widać stronę |
| `GAZETKI_PORT` | `8000` | port strony |
| `GAZETKI_ADRES` | brak | adres strony widziany z telefonu (dopuszcza go i trafia do kodu QR), np. `https://serwer.twoja-siec.ts.net` |
| `GAZETKI_HOSTS`, `GAZETKI_ORIGINS` | brak | jak w [„Kto może korzystać ze strony”](#-kto-może-korzystać-ze-strony) |
| `GAZETKI_SYNC` | `7:30` | godzina codziennego pobierania |

### Dostęp z telefonu, bez wystawiania do internetu

Strona nie ma kont, a pozwala zmieniać ustawienia i listy, dlatego domyślnie widać ją **tylko na samym serwerze**. Nie ustawiaj `GAZETKI_BIND=0.0.0.0` na serwerze z publicznym adresem. Do wyboru:

- **VPN, np. Tailscale (zalecane)**: zainstaluj Tailscale na serwerze i telefonie, potem na serwerze `tailscale serve --bg 8000`. Strona działa po HTTPS tylko na Twoich urządzeniach; jej adres wpisz do `GAZETKI_ADRES`.
- **Reverse proxy z HTTPS** (Caddy, nginx) kierujący na `127.0.0.1:8000`, z domeną w `GAZETKI_ADRES` i długim, losowym `GAZETKI_HASLO`. Aplikacja nie ogranicza liczby prób hasła, a bez HTTPS hasło idzie otwartym tekstem.
- **Tylko sieć domowa** (Raspberry Pi za routerem): `GAZETKI_BIND` = adres w sieci domowej, np. `192.168.1.20`, i najlepiej też hasło.

### Bez Dockera

```bash
python3 -m venv .venv && . .venv/bin/activate      # Python 3.12 lub 3.13
pip install -r requirements.txt -r requirements-ocr-linux.txt
python -m extractor.ocr_rapidocr                   # pobiera brakujący model (8 MB) i sprawdza OCR
python -m cli.main serwer 8000 --lokalnie
```
Codzienne pobieranie: `crontab -e` i linia `30 7 * * * cd /sciezka/do/projektu && .venv/bin/python -m cli.main sync >> data/sync.log 2>&1`. Komenda `automat` i powiadomienia na ekranie działają tylko na macOS; na serwerze zostają powiadomienia na telefon i e-mail (`powiadomienia`).

### Jak dobrze czyta OCR na Linuksie

Silnik wybiera zmienna `GAZETKI_OCR`: `auto` (domyślnie: Vision na macOS, RapidOCR gdzie indziej), `vision` albo `rapidocr`. Każdy wynik w `data/leaflets/` pamięta swój silnik. Gotowe wyniki Vision są używane wszędzie, więc katalog `data/` można skopiować z Maca na serwer bez ponownego OCR.

Pomiar na gazetkach z grudnia 2026: te same strony i ten sam parser, porównanie z ofertami z Apple Vision. „Zgodne” to ta sama nazwa (w przybliżeniu) i ta sama cena.

| Silnik (24 strony, 98 ofert, 6 sklepów) | Zgodne | Inna cena | Brak oferty | Polskie znaki w nazwach | Czas na stronę | Pamięć |
|---|---|---|---|---|---|---|
| **RapidOCR, dwa modele (używany)** | **89%** | **2** | **9** | **94%** | **1,2 s** | **1,4 GB** |
| RapidOCR, sam PP-OCRv6 small | 77% | 7 | 16 | 96% | 1,8 s | 4,2 GB |
| RapidOCR, sam PP-OCRv5 latin | 84% | 1 | 15 | 55% | 1,7 s | 3,9 GB |
| Tesseract 5.5 (pol+eng, najlepszy z 5 wariantów) | 19% | 6 | 73 | za mało nazw | 6,2 s | 0,6 GB |

Pierwszy wiersz jest trochę za dobry, bo reguły łączenia obu modeli powstały między innymi na tych stronach. Pojedyncze modele mierzono bez dopasowania ramek do parsera i bez oszczędzania pamięci. Czas i pamięć są z Maca z Apple Silicon; Vision potrzebuje tam 0,1 s na stronę. Na Raspberry Pi nie mierzono: będzie wyraźnie wolniej, ale każda strona jest czytana tylko raz. Tesseract nie radzi sobie z dużymi cenami z groszami w indeksie górnym, dlatego go nie ma w aplikacji.

Wybrany silnik na wszystkich 412 stronach z OCR:

| Sklep | Oferty z Vision | Zgodne | Inna cena | Brak oferty | Dodatkowe |
|---|---|---|---|---|---|
| Biedronka | 107 | 90% | 1 | 10 | 3 |
| Lidl | 278 | 97% | 0 | 7 | 15 |
| Aldi | 186 | 85% | 5 | 22 | 17 |
| Stokrotka | 196 | 95% | 1 | 9 | 15 |
| POLOmarket | 228 | 89% | 7 | 18 | 68 |
| Żabka | 130 | 81% | 4 | 21 | 57 |
| **Razem** | **1125** | **91%** | **18** | **87** | **175** |

Vision też się myli, więc niezgodność nie znaczy, że błąd zrobił RapidOCR. Dlatego oba silniki zostały sprawdzone także na ręcznie opisanych stronach (`tests/truth`, miary jak w `python -m tools.accuracy`): 52 z 60 stron, 211 ofert. Pozostałych 8 stron nie było pod ręką jako obrazy.

| 52 strony opisane ręcznie | Znalezione oferty | Zła cena | Zła cena regularna | Zły warunek | Błąd ceny, warunku lub dat |
|---|---|---|---|---|---|
| RapidOCR | 84% | 1% | 8% | 2% | 3% |
| Apple Vision | 83% | 2% | 11% | 1% | 3% |

Najsłabiej wypadają Żabka (RapidOCR 57%, Vision 48% znalezionych ofert) i Biedronka (58% i 69%). Po obejrzeniu błędów na tych stronach doszła jedna poprawka (sklejone słowa „przedobniżką”); bez niej zła cena regularna to 11%. Próba jest mała, więc różnice kilku punktów nic nie znaczą: jakość na Linuksie jest zbliżona do Maca.

---

## 🧪 Testy

Projekt posiada pełny zestaw testów jednostkowych i integracyjnych uruchamianych jednym poleceniem:
```bash
python -m unittest discover -s tests -t . -v
```

Jakość odczytu gazetek mierzymy na 60 stronach opisanych ręcznie (`tests/truth/`), bez sieci, obrazów i OCR:
```bash
python -m tools.accuracy --save przed.json      # przed zmianą parsera
python -m tools.accuracy --compare przed.json   # po zmianie; --list pokazuje każdy błąd
```

---

## 🏗️ Architektura projektu

```
├── agent/                 # Logika asystenta: wyszukiwanie, dopasowanie produktów, plan zakupów
│   ├── deal_hunter.py     # DealHunterAgent (NLP, matching, scoring)
│   ├── apps.py            # „Nie mam tej aplikacji”: zwykłe ceny zamiast cen z aplikacją
│   ├── best_deals.py      # „Najlepsze w tym tygodniu”: tylko sprawdzone obniżki
│   ├── alerts.py          # Alerty: co nowego od ostatniej wiadomości, treść
│   └── alert_channels.py  # ntfy i e-mail (SMTP), ustawienia i hasła poza bazą
├── cli/                   # Narzędzie wiersza poleceń z kolorowym interfejsem rich
│   └── main.py            # Punkty wejścia CLI (search, basket, chat, sync)
├── db/                    # Warstwa danych i SQLite
│   └── database.py        # FTS5, indeksy, normalizacja tekstu polskiego
├── extractor/             # Silnik parsowania i normalizacji ofert
│   ├── normalizer.py      # Wykrywanie cen, gramatur, kategorii, warunków
│   ├── variants.py        # Zwykły produkt czy wariant (bez laktozy, 3,2%, smakowe), „Twój wariant”
│   ├── ocr.py             # Darmowy OCR stron: wybór silnika, Apple Vision (macOS), cache wyników
│   ├── ocr_rapidocr.py    # OCR poza macOS (RapidOCR)
│   ├── names.py           # Nazwy do pokazania: bez śmieci, wielkich liter i zgubionych ogonków
│   ├── leaflet_parser.py  # Z tekstu OCR → produkty, ceny, warunki promocji
│   ├── price_facts.py     # Gramatura, ceny jednostkowe i regularne z opisu — do sprawdzania ceny
│   ├── price_reread.py    # Drugi odczyt niepewnej ceny z powiększonego wycinka strony
│   ├── product_photo.py   # Które zdjęcie na stronie gazetki należy do której oferty (miniaturki)
│   ├── page_conditions.py # Warunki z nagłówka strony, punkty, minimalna kwota zakupów
│   ├── leaflet_dates.py   # Daty ważności strony, działu i kafelka
│   └── parser.py          # Konwersja surowych danych do ProductDeal
├── models/                # Modele domenowe Pydantic
│   ├── store.py           # Sieci sklepów i metadane
│   ├── leaflet.py         # Gazetki promocyjne
│   └── product.py         # Oferty, koszyk, dopasowania
├── scrapers/              # Moduły pobierające gazetki
│   ├── base.py            # Interfejs BaseScraper
│   ├── common.py          # HTTP, pobieranie stron, OCR → oferty
│   ├── printed_dates.py   # Co przyjąć, gdy gazetka nie podaje końca ważności
│   ├── pdf_pages.py       # Strony z PDF → obrazy (Quartz na macOS, pypdfium2 na Linuksie)
│   ├── carry_over.py      # Które poprzednie oferty zostają, gdy sync jest niepełny
│   ├── biedronka.py       # Biedronka
│   ├── lidl.py            # Lidl
│   ├── dino.py            # Dino
│   ├── zabka.py           # Żabka
│   ├── aldi.py            # Aldi
│   ├── netto.py           # Netto (API, bez OCR)
│   ├── thumbs.py          # Miniaturki ofert: liczone przy sync, zapisywane obok stron gazetki
│   ├── stokrotka.py       # Stokrotka
│   ├── polomarket.py      # POLOmarket
│   ├── snapshot.py        # Dane z pliku JSON (testy)
│   └── manager.py         # Synchronizacja: podmiana ofert sklepu w bazie
├── deploy/                # Mac mini (launchd), codzienny sync na serwerze
├── data/                  # Baza SQLite i pobrane strony gazetek (poza gitem)
└── tests/                 # Testy (dane przykładowe w tests/fixtures/snapshots)
```

---

## 💡 Ścieżka komercjalizacji (Następne kroki)

1. **Aplikacja mobilna / PWA / Bot Telegram & WhatsApp**:
   - Użytkownik wkleja listę zakupów lub wysyła notatkę głosową przed wyjściem do sklepu.
2. **Konta użytkowników i personalizacja**:
   - Zaznaczanie posiadanych kart lojalnościowych (*„mam tylko aplikację Moja Biedronka”* -> agent filtruje promocje dostępne tylko dla niego).
   - Preferowane sklepy w okolicy (geolokalizacja).
3. **Monetyzacja & Partnerstwa**:
   - Afiliacja i cashback z sieciami handlowymi.
   - Płatna subskrypcja Pro (alerty o ulubionych produktach, np. *„Twoja ulubiona kawa Lavazza jest w promocji -40% od jutra”*).
   - API B2B dla serwisów z przepisami kulinarnymi (np. *„Kup składniki do tego przepisu za 24 zł w Lidlu”*).
