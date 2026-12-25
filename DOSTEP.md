# Dostęp do GazetkoAgenta przez internet

Po co: dziś strona działa w domowym Wi-Fi. W sklepie, na danych komórkowych, lista działa z pamięci telefonu,
ale domownicy nie widzą swoich odhaczeń, dopóki ktoś nie wróci do domu. Stan wiedzy: 25.12.2026.

## Co trzeba rozstrzygnąć najpierw

1. **Czy w domu jest komputer włączony całą dobę?** Laptop, który usypia albo wychodzi z domu, nie nadaje się na serwer.
2. **Dla kogo?** Dla domowników wystarczy jedno hasło. Dla obcych ludzi potrzebne są konta: ustawienia, listy
   i obserwowane są dziś wspólne dla wszystkich, którzy wejdą na stronę.

## Możliwości

| | Koszt | Kiedy działa | Co trzeba | Dla kogo |
|---|---|---|---|---|
| **A. Tailscale Funnel** | 0 zł | gdy komputer w domu jest włączony | program na komputerze; na telefonach nic; adres `*.ts.net` z HTTPS | domownicy, próba |
| **B. Tailscale (VPN)** | 0 zł, do 6 osób | jw. | aplikacja na każdym telefonie, włączona w sklepie | domownicy, najbezpieczniej |
| **C. Cloudflare Tunnel + Access** | 0 zł + domena | jw. | domena podpięta do Cloudflare; logowanie kodem z e-maila (do 50 osób) | rodzina i znajomi |
| **D. Mały serwer (np. Mikrus)** | ok. 75–85 zł na rok | zawsze | Mac czyta gazetki i wysyła gotowe oferty na serwer | działa niezależnie od domu |
| **E. Większy serwer, wszystko na nim** | od ok. 197 zł na rok | zawsze | serwer sam czyta gazetki (RapidOCR potrzebuje ok. 4 GB pamięci) | bez Maca |

Odradzane: otwieranie portu na routerze (całe Wi-Fi bliżej internetu, często i tak brak publicznego adresu)
i tymczasowe adresy `trycloudflare.com` (adres zmienia się przy każdym uruchomieniu, bez gwarancji działania).

## Rekomendacja

1. **Teraz, na próbę: A z hasłem.** Kilka komend, bez kosztów, łatwo wyłączyć. Sprawdzi, czy lista na żywo w sklepie
   naprawdę się przydaje. Zawsze z długim `GAZETKI_HASLO`: adres jest publiczny.
2. **Jeśli się przyda: D.** Strona jest lekka (baza ok. 4 MB, zdjęcia ok. 6 MB, serwer poniżej 100 MB pamięci), ciężkie jest
   tylko czytanie gazetek, a to robi Mac. Działa też, gdy Mac śpi; wtedy najwyżej oferty są z wczoraj.
3. **Jeśli w domu stoi komputer włączony 24/7 i jest własna domena: C** zamiast D, bez dodatkowych opłat.

## Co trzeba dorobić w programie

- **Do A, B i C: nic.** Hasło, dozwolone adresy i adres w kodzie QR już są (`GAZETKI_HASLO`, `GAZETKI_HOSTS`, `GAZETKI_ADRES`).
  Liczba prób hasła jest ograniczona (10 na 5 minut), a kopie bazy robią się same.
- **Do D:** wysyłanie samych ofert z Maca na serwer, bez nadpisywania list, ustawień i obserwowanych, które powstają na serwerze
  (dziś wszystko jest w jednym pliku bazy).
- **Dla obcych ludzi:** konta, osobne dane każdej osoby, regulamin i polityka prywatności (RODO).

## Prawo

To nie jest porada prawna; przed udostępnieniem strony obcym warto zapytać prawnika.

- **Dla siebie i domowników, za hasłem:** ryzyko jest małe, bo nic nie jest publikowane.
- **Publicznie:** ceny i nazwy to fakty, ale zdjęcia i układ gazetki są chronione prawem autorskim, a zbiór ofert może być chroniony jako baza
  danych. Trybunał Sprawiedliwości UE (CV-Online Latvia, C-762/19, 2021) uznał, że kopiowanie bazy przez wyszukiwarkę
  narusza prawo do niej, gdy zagraża zwrotowi inwestycji jej twórcy. Do tego dochodzą regulaminy sklepów.
- Bezpieczniejsza wersja publiczna: same nazwy i ceny, link do gazetki na stronie sklepu, bez wycinków i zdjęć, albo zgoda sieci.

## Źródła

- Tailscale: [Funnel](https://tailscale.com/kb/1223/funnel) (wszystkie plany, wersja beta, limit przepustowości, odwiedzający nic nie instaluje),
  [cennik](https://tailscale.com/pricing/) (Personal: 0 zł, do 6 osób, tylko użytek niekomercyjny)
- Cloudflare: [Tunnel](https://developers.cloudflare.com/tunnel/get-started/) (domena w Cloudflare),
  [kod z e-maila](https://developers.cloudflare.com/cloudflare-one/identity/one-time-pin/),
  [plan darmowy do 50 osób](https://www.cloudflare.com/plans/zero-trust-services/),
  [tymczasowe tunele](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/do-more-with-tunnels/trycloudflare/)
- Serwery: [Mikrus](https://mikr.us/) (2.1: 1 GB pamięci, Docker, 75 zł/rok w Finlandii, 85 zł w Polsce; 3.5: 4 GB, 197 / 210 zł),
  [Hetzner](https://www.hetzner.com/cloud/cost-optimized) (4 GB od 5,99 € netto miesięcznie, w grudniu 2026 niedostępny)
- Prawo: [omówienie C-762/19](https://www.twobirds.com/en/insights/2021/uk/cv-online-latvia-cjeu-complicates-the-enforcement-of-database-rights),
  [PARP o pobieraniu danych ze stron](https://www.parp.gov.pl/component/content/article/83315:web-scraping-jak-prawidlowo-korzystac-z-tresci-dostepnych-w-internecie)
