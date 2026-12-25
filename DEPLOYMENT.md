# Uruchomienie na komputerze włączonym całą dobę

**Do zwykłego używania na laptopie to niepotrzebne** — wystarczy [README](README.md). Ten opis przyda się, gdy masz komputer, który
nie śpi: serwer z Linuksem, Raspberry Pi albo stojącego w domu Maca. Wtedy gazetki pobierają się zawsze, a lista na telefonie działa
bez włączania laptopa. Jak wejść na stronę spoza domu, ile to kosztuje i co na to prawo: [DOSTEP.md](DOSTEP.md).

- [Linux z Dockerem](#linux-z-dockerem) · [Linux bez Dockera](#linux-bez-dockera) · [Mac włączony całą dobę](#mac-włączony-całą-dobę)
- [Kto widzi stronę](#kto-widzi-stronę) · [Przeniesienie danych](#przeniesienie-danych) · [Jakość OCR](#jak-dobrze-czyta-ocr-na-linuksie)

## Linux z Dockerem

System 64-bitowy (x86_64 lub arm64, np. Raspberry Pi 4/5), najlepiej od 4 GB pamięci: sam OCR bierze ok. 1,4 GB.

```bash
docker compose up -d --build      # strona + codzienne pobieranie gazetek
docker compose logs -f sync       # postęp; pierwsze pobranie rusza od razu, gdy baza jest pusta
docker compose run --rm sync python -m cli.main stan
docker compose run --rm sync python -m cli.main sync lidl
docker compose run --rm sync python -m cli.main powiadomienia
```

Dane (baza, kopie, strony gazetek, ustawienia powiadomień) są w wolumenie `dane`. Aplikacja działa bez uprawnień roota, w strefie
Europe/Warsaw. Ustawienia można wpisać do pliku `.env` obok `docker-compose.yml`:

| Zmienna | Domyślnie | Do czego |
|---|---|---|
| `GAZETKI_HASLO` | brak | hasło do całej strony (login dowolny) |
| `GAZETKI_BIND` | `127.0.0.1` | adres, na którym widać stronę |
| `GAZETKI_PORT` | `8000` | port strony |
| `GAZETKI_ADRES` | brak | adres strony widziany z telefonu, np. `https://serwer.twoja-siec.ts.net` (trafia do kodu QR) |
| `GAZETKI_HOSTS`, `GAZETKI_ORIGINS` | brak | dodatkowe nazwy strony; strony, które mogą używać API |
| `GAZETKI_SYNC` | `7:30` | godzina codziennego pobierania |

## Linux bez Dockera

```bash
python3 -m venv .venv && . .venv/bin/activate      # Python 3.12 lub nowszy
pip install -r requirements.txt -r requirements-ocr-linux.txt
python -m extractor.ocr_rapidocr                   # pobiera brakujący model (8 MB) i sprawdza OCR
python -m cli.main serwer 8000 --lokalnie
```

Codzienne pobieranie: `crontab -e` i linia (dwie próby później pobierają tylko to, czego zabrakło):

```
30 7,11,15 * * * cd /sciezka/do/projektu && .venv/bin/python -m cli.main sync --jesli-trzeba >> data/sync.log 2>&1
```

Polecenie `automat` i powiadomienia na ekranie są tylko na Macu; wiadomości na telefon i e-mail (`powiadomienia`) działają wszędzie.

## Mac włączony całą dobę

Zainstaluj program jak w README i włącz `python -m cli.main automat wlacz`. Żeby strona działała bez otwartego Terminala i wracała
po restarcie komputera:

```bash
GAZETKI_HASLO="długie hasło" ./deploy/setup_mac.sh     # hasło jest opcjonalne; zapisuje usługę strony
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.gazetkoagent.api.plist
```

Zmiana ustawień: `launchctl bootout gui/$(id -u)/com.gazetkoagent.api`, potem obie linie jeszcze raz. W Ustawieniach systemowych
(Energia) wyłącz usypianie. Logi strony są w `logs/`.

## Kto widzi stronę

Strona nie ma kont, a pozwala zmieniać ustawienia i listy. Dlatego w Dockerze domyślnie widać ją **tylko na samym serwerze**.
Nie ustawiaj `GAZETKI_BIND=0.0.0.0` na serwerze z publicznym adresem. Do wyboru:

- **VPN, np. Tailscale (zalecane)**: zainstaluj Tailscale na serwerze i telefonie, potem na serwerze `tailscale serve --bg 8000`.
  Strona działa po HTTPS tylko na Twoich urządzeniach; jej adres wpisz do `GAZETKI_ADRES`.
- **Tylko sieć domowa**: `GAZETKI_BIND` = adres w sieci domowej, np. `192.168.1.20`, i najlepiej też hasło.
- **Własna domena** (np. z home.pl) przez Cloudflare Tunnel albo reverse proxy z HTTPS (Caddy, nginx) kierujące na `127.0.0.1:8000`:
  adres strony w `GAZETKI_ADRES` i długie, losowe `GAZETKI_HASLO`. Bez HTTPS hasło idzie otwartym tekstem. Program ogranicza liczbę
  prób hasła, ale strona jest wtedy publiczna: zobacz [porównanie i koszty](DOSTEP.md).

## Przeniesienie danych

Skopiuj cały katalog `data/`, gdy nic nie jest pobierane. Gotowe wyniki OCR z Maca są używane także na Linuksie, więc strony nie są
czytane drugi raz. Do samych list, ustawień i historii wystarczy ostatni plik z `data/kopie/`: włóż go do `data/kopie/` na nowym
komputerze i uruchom `python -m cli.main kopie przywroc`. Nowe zdjęcia produktów powstają tylko na Macu.

## Jak dobrze czyta OCR na Linuksie

Silnik wybiera zmienna `GAZETKI_OCR`: `auto` (domyślnie: Vision na macOS, RapidOCR gdzie indziej), `vision` albo `rapidocr`. Każdy wynik w `data/leaflets/` pamięta swój silnik. Gotowe wyniki Vision są używane wszędzie, więc katalog `data/` można skopiować z Maca na serwer bez ponownego OCR.

Pomiar z 24.12.2026 (parser był od tego czasu poprawiany, porównanie silników nadal ma sens): te same strony i ten sam parser, porównanie z ofertami z Apple Vision. „Zgodne” to ta sama nazwa (w przybliżeniu) i ta sama cena.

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
