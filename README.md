# 🛒 GazetkoAgent

Wpisujesz listę zakupów, a program mówi, co i w którym sklepie kupić w promocji. Czyta aktualne gazetki ośmiu sieci:
**Biedronka, Lidl, Aldi, Netto, Dino, Stokrotka, POLOmarket, Żabka**. Działa na Twoim komputerze, za darmo i bez zakładania konta.

- [Dla użytkownika](#dla-użytkownika): [pierwsze uruchomienie](#pierwsze-uruchomienie) · [na co dzień](#na-co-dzień) · [telefon](#lista-na-telefonie) · [gdy coś nie działa](#gdy-coś-nie-działa) · [kopie zapasowe](#kopie-zapasowe) · [bezpieczeństwo](#bezpieczeństwo) · [polecenia](#polecenia-w-terminalu)
- [Dla programisty](#dla-programisty)

---

# Dla użytkownika

## Pierwsze uruchomienie

Potrzebny jest Mac (macOS 14 lub nowszy) i [Python 3.12 lub nowszy](https://www.python.org/downloads/). Linux i Docker: [DEPLOYMENT.md](DEPLOYMENT.md).
Otwórz program **Terminal** i wklej po kolei (pierwsza linia to katalog, w którym leży projekt):

```bash
cd ~/Desktop/Prokjekty_github/przegladanie_gazetek
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m cli.main sync              # pobiera gazetki; za pierwszym razem kilka–kilkanaście minut
python -m cli.main automat wlacz     # od teraz same pobierają się co rano o 7:30
```

## Na co dzień

```bash
cd ~/Desktop/Prokjekty_github/przegladanie_gazetek
source .venv/bin/activate
python -m cli.main serwer
```

Otwórz w przeglądarce **http://localhost:8000**. Strona działa, dopóki okno Terminala jest otwarte (koniec: Ctrl+C).

- **Jeden produkt**: gdzie jest najtaniej. „Kiedy kupujesz?” zmienia dzień; w święta i niedziele niehandlowe program sam
  pokazuje najbliższy dzień z otwartymi sklepami.
- **Lista zakupów**: wklej listę („2x masło, pół kg karpia, kawa”) i kliknij „Gdzie co kupić?”. Do wyboru jest jeden sklep,
  dwa albo najtaniej. Listę można zapisać pod nazwą.
- **Obserwowane**: wpisz, na co czekasz („kawa lavazza do 40 zł”), a program powie, gdy będzie w promocji.
- **Ustawienia**: Twoje sklepy, ile ma oszczędzać wizyta w dodatkowym sklepie, aplikacje, których nie masz, i co znaczy
  u Ciebie samo „mleko”.

Dobrze wiedzieć:

- Gazetki podają głównie promocje. Gdy nie znamy ceny, piszemy to, zamiast zgadywać.
- Ceny czyta komputer z obrazków, więc czasem się myli. „Zobacz w gazetce” pokazuje fragment strony z ofertą, a „Zła oferta?”
  ukrywa źle odczytaną, także po następnych pobraniach.
- „Przy zakupie 3 szt.” liczy się tylko, gdy na liście są 3 sztuki. Ceny za punkty są tylko podpowiedzią.
- „Mleko” to zwykłe mleko, a „mleko bez laktozy” to dokładnie takie. Swój stały wariant zapiszesz raz w Ustawieniach.
- Żółty pasek nad wynikami znaczy, że któryś z Twoich sklepów od co najmniej dwóch dni nie ma nowych danych.

## Codzienne pobieranie

```bash
python -m cli.main automat wlacz 7:30   # codziennie o tej godzinie
python -m cli.main automat              # czy jest włączone
python -m cli.main automat wylacz
```

Laptop spał o 7:30? Gazetki pobiorą się po otwarciu. Był wyłączony? Po zalogowaniu. Nie było internetu albo któryś sklep nie
odpowiadał? Program spróbuje jeszcze dwa razy tego samego dnia i tylko tych sklepów, których brakuje. Gdy obserwowany produkt
wejdzie w promocję, zobaczysz powiadomienie. Kto włączył automat przed 26.12.2026, niech raz powtórzy `automat wlacz`:
starsze ustawienie nie nadrabia opuszczonych pobrań.

## Lista na telefonie

W planie zakupów kliknij „Lista do sklepu” i zeskanuj kod telefonem w tej samej sieci Wi-Fi.

- Lista raz otwarta w domu zostaje w telefonie i działa w sklepie bez zasięgu. Nie odświeżaj jej tam: otwórz link jeszcze raz.
- Kilka osób może mieć tę samą listę: widzą nawzajem swoje odhaczenia i dopisane pozycje. Zmiany zrobione poza domem dotrą
  do innych, gdy telefon znów połączy się z domowym komputerem ([jak to zmienić](DOSTEP.md)).
- Kto ma link, może listę zmieniać. Listy znikają po 30 dniach.

**Wiadomości o promocjach na telefon lub e-mail** są domyślnie wyłączone: `python -m cli.main powiadomienia ntfy` albo
`powiadomienia email`; próba: `powiadomienia test`; wyłączenie: `powiadomienia wylacz`. Po pobraniu gazetek przychodzi najwyżej
jedna wiadomość i tylko o nowych ofertach. Temat ntfy traktuj jak hasło: kto go zna, czyta Twoje wiadomości, dlatego na
publicznym serwerze są one domyślnie bez nazw produktów.

## Gdy coś nie działa

Zacznij od `python -m cli.main stan`: pokazuje, kiedy pobrano każdy sklep, czego brakuje i od kiedy.

| Co widzisz | Co zrobić |
|---|---|
| Żółty pasek „Bez nowych gazetek: Lidl (od 23.12)” | `python -m cli.main sync lidl`. Jeśli dalej nie działa, sklep pewnie zmienił stronę i trzeba poprawić program. Stare oferty zostają tylko do końca swojej ważności. |
| „Baza jest pusta” | `python -m cli.main sync` |
| „Gazetki są właśnie pobierane” | poczekaj, to automat albo drugie okno |
| „Port 8000 jest już zajęty” | strona już działa: http://localhost:8000 |
| „Baza była uszkodzona, więc wróciła kopia” | nic, program naprawił się sam; pobierz gazetki: `sync` |
| „Brakuje miejsca na dysku” | zwolnij co najmniej 1 GB i powtórz `sync` |
| Telefon nie otwiera strony | ten sam Wi-Fi? Serwer uruchomiony bez `--lokalnie`? macOS pyta o połączenia przychodzące: „Pozwól” |
| `command not found: python` | najpierw `source .venv/bin/activate` w katalogu projektu |
| Mało ofert w święta | sklepy wydają nowe gazetki dopiero po nich; `stan` mówi, od kiedy obowiązują |

Zapis pobierania jest w `data/sync.log` (razem z powodami pominięcia gazetek), a ostatni błąd programu w `data/ostatni-blad.log`.

## Kopie zapasowe

Przed każdym pobraniem gazetek program zapisuje kopię bazy w `data/kopie/`: po jednej z ostatnich 7 dni i 3 najnowsze, każda ok. 1,4 MB.
Są w niej listy, ustawienia, obserwowane, ukryte oferty i historia cen.

```bash
python -m cli.main kopie              # lista kopii
python -m cli.main kopie zrob         # kopia teraz
python -m cli.main kopie przywroc     # wróć do ostatniej (przywroc 3: do trzeciej z listy)
python -m cli.main kopie sprawdz      # czy baza i kopie są całe
```

Przy przywracaniu obecny stan też zostaje jako kopia. Kopie leżą na tym samym dysku: na wypadek awarii laptopa skopiuj czasem
katalog `data/kopie` na pendrive.

## Bezpieczeństwo

- Wszystko zostaje na Twoim komputerze. Program łączy się tylko ze stronami sklepów, a wiadomości wysyła dopiero, gdy je włączysz.
- `serwer` pokazuje stronę wszystkim w tej samej sieci Wi-Fi, żeby działał telefon. **W obcej sieci** (kawiarnia, hotel) uruchom
  `python -m cli.main serwer --lokalnie` albo ustaw hasło: `GAZETKI_HASLO="długie hasło" python -m cli.main serwer` (login dowolny).
- Po 10 złych hasłach z jednego adresu trzeba odczekać 5 minut; urządzeń, które już się zalogowały, to nie dotyczy.
- Strona w internecie: najpierw przeczytaj [DOSTEP.md](DOSTEP.md) (możliwości, koszty, prawo).

## Polecenia w terminalu

`python -m cli.main` bez niczego pokazuje wszystkie polecenia. Najważniejsze:

```bash
python -m cli.main szukaj "kawa ziarnista"
python -m cli.main plan "2x masło, 1 kg kurczaka, kawa" --dzien sobota   # jutro, czwartek, 28.12
python -m cli.main plan "masło, mleko" --sklepy 1 --bez-aplikacji        # jeden sklep, bez cen z aplikacją
python -m cli.main okazje                                                # najlepsze sprawdzone obniżki
python -m cli.main historia "masło"
python -m cli.main lista zapisz "Co tydzień" "mleko, chleb"              # potem: lista "Co tydzień"
python -m cli.main obserwuj "kawa lavazza" --max 40
python -m cli.main sklepy moje lidl biedronka dino                       # albo: moje wszystkie
python -m cli.main sklepy zawsze biedronka                               # chodzę tam i tak
python -m cli.main sklepy prog 5                                         # dodatkowy sklep, gdy oszczędza min. 5 zł
python -m cli.main sklepy bez-aplikacji biedronka                        # nie mam tej aplikacji ani karty
python -m cli.main woli mleko "3,2% bez laktozy"
python -m cli.main "gdzie najtaniej kupię schab i 10 jajek?"
```

## Skąd są dane

Gazetki ze stron sklepów, bez obchodzenia zabezpieczeń. **Kaufland** i **Carrefour** blokują automatyczne pobieranie, a **Auchan**
nie udostępnia gazetek w formie do odczytania, dlatego ich nie ma. Z Biedronki, Lidla i Aldi bierzemy gazetki z jedzeniem,
a katalogi zabawek, narzędzi i alkoholi pomijamy (`data/sync.log` mówi które).

---

# Dla programisty

Python 3.12–3.14, FastAPI, SQLite, jeden plik HTML bez budowania. Żadnych płatnych API. Uruchomienie na Linuksie, Dockerze i komputerze
włączonym całą dobę: [DEPLOYMENT.md](DEPLOYMENT.md). Plan prac: [PLAN.md](PLAN.md).

## Testy

```bash
python -m unittest discover -s tests -t .
python -m tools.accuracy --save przed.json      # jakość odczytu na 60 ręcznie opisanych stronach (tests/truth), przed zmianą
python -m tools.accuracy --compare przed.json   # po zmianie; --list pokazuje każdy błąd
```

Testy nie używają sieci, prawdziwej bazy ani ustawień (`tests/__init__.py`), przechodzą też bez pakietów macOS;
`.github/workflows/tests.yml` uruchamia je na Linuksie.

## Układ

| Katalog | Co robi |
|---|---|
| `scrapers/` | Pobieranie: po jednym pliku na sklep, `common.py` (HTTP, strony, OCR → oferty), `manager.py` (kolejność, blokada, podmiana danych), `carry_over.py` (co zostaje, gdy pobranie jest niepełne), `thumbs.py` (zdjęcia produktów) |
| `extractor/` | OCR (`ocr.py`, `ocr_rapidocr.py`), tekst strony → oferty (`leaflet_parser.py`), daty, ceny, nazwy (`names.py`), rodzaje produktów (`taxonomy.py`), warianty (`variants.py`) |
| `agent/` | Dopasowanie produktów i plan (`deal_hunter.py`), okazje, ceny z aplikacją (`apps.py`), dni otwarcia, wiadomości |
| `models/` | Modele Pydantic; co jest ceną z aplikacją, rozstrzyga tylko `conditions.py` |
| `db/` | `database.py` (dane), `backup.py` (kopie, naprawa), `sync_log.py` (stan pobierania), `lock.py`, `problems.py` (błędy po polsku) |
| `api/` | Adresy (`app.py`), kto może się łączyć (`security.py`), hasło, limity i nagłówki (`limits.py`) |
| `cli/`, `web/`, `deploy/`, `tools/` | Terminal, strona, uruchamianie na serwerze, pomiar jakości |

Dane są w `data/` (poza gitem): `gazetki.db`, `kopie/`, `leaflets/` (strony, wyniki OCR i miniaturki; można usunąć, pobiorą się znowu), `sync.log`.

## Źródła

| Sklep | Źródło | Oferty |
|---|---|---|
| Lidl | lidl.pl → API leaflets.schwarz; jedzenie poznajemy po opisach stron | OCR |
| Biedronka | biedronka.pl/pl/gazetki → leaflet-api; jedzenie po adresie, nieznane nazwy po odczytanych ofertach | OCR |
| Dino | marketdino.pl (dane strony) | gotowe dane, sprawdzane z wydrukowaną gazetką |
| Żabka | zabka.pl → gazetka.zabka.pl (Publitas) | OCR |
| Netto | API Tjek (z niego korzysta netto.pl) | gotowe dane i obrazek każdej oferty |
| Aldi | aldi.pl/gazetki.html → gazetki.aldi.pl (iPaper) | OCR + warstwa tekstowa |
| Stokrotka | stokrotka.pl → PDF gazetki Supermarket i katalogów | OCR |
| POLOmarket | polomarket.pl/gazetka (FlippingBook) | OCR |

## Zasady pobierania

- Błędy przejściowe (przerwane połączenie, 5xx) ponawiamy z rosnącą przerwą; odmowy (403) i zdjętych gazetek (404) nie.
- Nic nie znika po cichu: każda pominięta gazetka ma powód. Ostrzegamy o gazetce bez ofert, brakujących stronach, niemożliwych
  datach i liczbie ofert dużo mniejszej niż zwykle.
- Dane sklepu podmienia jedna transakcja. Oferty z nieudanych stron i gazetek zostają z poprzedniego razu do końca ważności,
  a z gazetki zdjętej przed terminem najwyżej 2 dni. Oferty po terminie nigdy się nie pokazują.
- Gazetka na następny tydzień jest pobierana razem z bieżącą; ta sama cena w obu obowiązuje przez cały czas.
- Naraz działa jedno pobieranie (`data/gazetki.lock`).
- Oferta `unconfirmed` ma cenę, której nie udało się potwierdzić: jest oznaczona i nie trafia do planu.

## API

`/api/search`, `/api/basket`, `/api/best`, `/api/popular`, `/api/days`, `/api/stats`, `/api/health`, `/api/settings`, `/api/watchlist`,
`/api/saved-lists`, `/api/lists` (lista na telefon), `/api/hidden`, `/api/deals/{id}/…`. Pełny opis: `GAZETKI_DOCS=1` i adres `/docs`.

`/api/health` mówi o każdym sklepie: `state` (`ok`, `partial`, `failed`, `stale`, `never`), `last_ok`, `problem`, `since`; `message` to gotowe
zdanie dla klienta albo `null`. Skrót jest w `/api/stats` pod `sync`.

## Zmienne środowiskowe

| Zmienna | Do czego |
|---|---|
| `GAZETKI_HASLO` | hasło do całej strony |
| `GAZETKI_HOSTS` | dodatkowe nazwy, pod którymi strona może działać (domena, tunel), po przecinku |
| `GAZETKI_ORIGINS` | strony na innych serwerach, które mogą używać tego API |
| `GAZETKI_ADRES` | adres do linków i kodów QR na telefon, np. `http://192.168.1.20:8000` |
| `GAZETKI_BIND` | na czym słucha serwer uruchomiony bez `cli.main serwer` |
| `GAZETKI_LIMITY=0` | wyłącza limity liczby żądań |
| `GAZETKI_DOCS=1` | opis API pod `/docs` (wyłącza też nagłówki bezpieczeństwa; tylko do pracy nad programem) |
| `GAZETKI_DB` | inny plik bazy |
| `GAZETKI_OCR` | `auto`, `vision` albo `rapidocr` |
| `GAZETKI_DEBUG=1` | terminal pokazuje pełne błędy |
| `GAZETKO_CONFIG_DIR` | katalog ustawień powiadomień (domyślnie `~/.config/gazetkoagent`) |
| `GAZETKO_SMTP_PASSWORD`, `GAZETKO_NTFY_TOKEN` | hasło poczty i token ntfy zamiast plików |

Zabezpieczenia strony: tylko znane adresy (ochrona przed DNS rebinding), zapis tylko z własnej strony, polityka treści (CSP) ze skrótem
jedynego skryptu, limity wielkości i liczby żądań. Nie dodawaj w HTML atrybutów `onclick=` ani skryptów z innych adresów: CSP ich nie uruchomi.

## Pomysły na później

Konta i osobne dane dla wielu osób, sklepy w okolicy, bot w komunikatorze, płatne alerty, API dla serwisów z przepisami.
