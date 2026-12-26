# Plan prac

Lista rzeczy do poprawy po drugiej rundzie recenzji (25.12.2026). Oceny: klient 6,5 → 7,5, projektant 6 → 7,5,
łowca promocji 5 → 6,5; średnia 5,8 → 7,2. Zrobione punkty oznaczamy `[x]` i dopisujemy datę.

## 1. Warianty planu da się porównać (zgłosili wszyscy trzej) — zrobione 25.12.2026

- [x] Każdy wariant pokazuje koszt **tych samych zakupów**: produkty z planu + reszta kupiona przy okazji po zwykłej cenie
      (`PlanOption.basket_total`; „ok.”, gdy gazetka nie podaje zwykłej ceny).
- [x] „najtaniej” stoi przy najniższej kwocie, przy pozostałych „o 12,21 zł drożej”.
- [x] „Dlaczego tak?” tłumaczy to, co jest na ekranie, także gdy klient sam wybrał wariant.
- [x] Wariant „2 sklepy” nie znika, gdy para z większą liczbą cen nic nie oszczędza.

## 2. Plan nie pomija połowy listy (łowca, projektant) — zrobione 25.12.2026

- [x] Przy wyborze wariantu liczy się też, ile listy ma cenę (`COVER_VALUE`, 1,50 zł za pozycję). Próg ustawiony przez klienta
      i sklepy „chodzę tam i tak” działają jak dotąd.
- [x] Pominięte produkty mają swoją kartę „Dokup przy okazji”: zwykła cena i najlepsza znana oferta ze sklepem.
      Na 10 listach próbnych cenę ma 166 z 202 pozycji (w samym planie 123); reszty nie podaje żadna gazetka.
- [x] „Moje sklepy” = tylko Lidl: plan pokazuje jego zwykłe ceny zamiast 0 produktów.

## 3. Trafniejsze produkty — zrobione 25.12.2026

- [x] „wino czerwone”, „białe”, „wytrawne”…: kolor i smak czytamy z opisu i nazwy (szczep, „Bianco”, „Red”). Gdy gazetka
      nie podaje wariantu, plan to mówi i liczy, ile innych jest w promocji.
- [x] „mydło” nie daje płynu do podłóg, „kaszka” kaszy jęczmiennej, a „twaróg” kilograma za 19,99 zł;
      „pizza mrożona” i „parówki dla dzieci” znajdują oferty.
- [x] Niepewna cena nigdy nie trafia do planu; pozycja mówi, ile odczytaliśmy i że trzeba sprawdzić przy półce.

## 4. Teksty, które mylą — zrobione 25.12.2026

- [x] Jedno określenie „zwykła cena” w planie, wyszukiwarce i liście do sklepu, bez „cena za 1 szt.” przy opakowaniu jajek.
- [x] Towar na wagę: „Zwykle” i „najniższa cena z 30 dni” zawsze za kg, jak cena w planie.
- [x] Najtańsza cena w wyszukiwarce z wielkością: „10,50 zł za 6 szt.”.
- [x] Powtórzenia w nazwach: „Żywiec 0.5 l 0,5 l”, „Pepsi Pepsi-Cola”.
- „od” przy cenie najtańszego wariantu („od 5,50”): odłożone, dotyczy 6 ofert z ok. 1000.

## 5. Telefon — zrobione 25.12.2026

- [x] Po „Gdzie co kupić?” formularz zwija się do paska „12 produktów, w pon. 28.12 · Zmień”.
- [x] Podpowiedź na wierszu, gdy więcej sztuk kosztuje w tym sklepie razem mniej.
- [x] „Zobacz w gazetce” na początku rozwiniętego produktu; uwaga o gazetkach nad listą, gdy klient wybrał swoje sklepy.

## 6. Źle odczytane ceny

- [x] Dino s. 57 ser Królewski: cena jednej sztuki 8,49 zł (w gazetce 5,49 zł). 25.12.2026: drobny druk czytany do 4 razy,
      wygrywa większość odczytów; źle odczytana cena za kg nie poprawia już dobrej ceny.
- [x] Dino s. 82 Doogy: warunek „przy zakupie 3 opak.” jest; cena regularna karmy 1,26 kg (5,99 zł) jest nieczytelna dla OCR
      (raz 5,99, raz 6,99), więc jej nie podajemy. Mintaj Abramczyk: cena za kg z masy netto (44,42 zł).
- [x] Stokrotka s. 62 Rexona: najniższa cena z 30 dni 13,49 zł (w gazetce 11,97 zł) — opisy dwóch kafelków były sklejone.
- [x] POLOmarket: ręczniki Lanna bez ceny (25,73 zł należy do kapsułek Persil), sok pomarańczowy 4,99 zł, czosnek 1,99 zł,
      pistacje bez warunku z sąsiedniego kafelka.

## 7. Do sprawdzenia naprawdę (nikt jeszcze tego nie zrobił)

- [ ] Zwykły tydzień z pełną gazetką Biedronki i Lidla; cel: poniżej 1% błędów w ofertach wybranych do planu.
- [ ] Kod QR i lista na prawdziwym telefonie (także Safari), prawdziwe powiadomienie ntfy/e-mail, Docker na Linuksie.

## 8. Trzecia runda (zaczęta 25.12.2026)

- [x] Zdjęcia: czyste wycięcie produktu bez tła, sąsiadów i uciętych brzegów — 26.12.2026. Strona 8 gazetki Dino to błąd sklepu
  (wgrał drugi raz obraz strony 7), więc jej 4 oferty zostają bez zdjęcia.
- [x] Odczyt: znalezionych ofert 94% zamiast 90% (na obrazach stron, `python -m tools.accuracy --images`), bez nowych błędnych cen;
      błędne nazwy z ok. 16% do ok. 5%. Zostają kafelki z kilkoma produktami naraz — 26.12.2026.
- [x] Dobór produktów: 76 list pisanych tak, jak piszą ludzie (789 pozycji, `python -m tools.lists`): błędnych pozycji było 36%,
      nie ma żadnej; na nowych, niewidzianych listach zostaje ok. 15%. Pilnuje tego `tests/test_lists.py` — 26.12.2026.
- [x] Wygląd: rzeczy zbędne wskazane przez projektanta, wszystkie ekrany na telefonie, szybkość; ciemny motyw, wydruk,
      ikona na ekranie głównym, powiększanie gazetki — 26.12.2026.
- [x] Niezawodność: kopie zapasowe bazy, limit prób hasła, odporność pobierania, porządek w kodzie i opisie — 26.12.2026.

## 9. Trzecia recenzja (26.12.2026): wygląd 8/10, klient 8/10, łowca promocji 7/10

- [x] Stokrotka: „przy zakupie 1 szt.: 13,99” i „dwóch 4-paków” dają warunek, a przy dwóch progach (2 i 3 opak.) liczy się właściwy.
- [x] Stokrotka: najniższa cena z 30 dni przy ofertach na kilka sztuk (rabat nie jest zawyżony), daty banerów na pół strony
      i naklejek „tylko w dniach”, dwie nazwy w jednej linii, cena sąsiada przy „SUPERCENA”.
- [x] Okazje: Dino i świeże mięso ze Stokrotki; bez „−35%” przy nazwach bez marki; cytryny i cytryna to ten sam towar.
- [x] Dino: stara cena bez plakietki „−N%” i bez najniższej z 30 dni, z której wychodzi ponad 20% obniżki, jest źle odczytana, więc jej nie ma.
- [x] Dobór: „pietruszkę”, „jogurty dla dzieci”, „kurczaka całego”, „2x parówki”, „2 tabl.”, paluszki rybne to nie paluszki.
- [x] Plan: „zwykła cena” to cena regularna, a nie najniższa z 30 dni; uwaga o sklepach bez nowej gazetki także bez wybranych sklepów.
- [x] Wyszukiwarka nie zapętla się przy poprawianiu literówek.
- [x] Zdjęcia: Netto wycinane z kafelków; metki zakryte kawałkiem tego samego produktu; ucięte, zasłonięte i cudze zdjęcia znikają
      (zostaje ikona). Zostaje kilka procent brzydkich, np. pasek sąsiada albo pół etykiety — 26.12.2026.
- [x] Stokrotka: Nescafé 3w1 8,99 zł, mozzarella Galbani 4,49 zł, Złote Lwy 4,95 zł i kilkadziesiąt innych brakujących ofert
      (także POLOmarket, Żabka, Aldi); przekręcone nazwy poprawia polski słownik wbudowany w macOS — 26.12.2026.
- [x] Ta sama oferta raz z gramaturą w nazwie, raz bez („Żelki Bebeto” i „Żelki Bebeto 400 g”) jest na liście jeden raz — 26.12.2026.
- [x] Gazetki od 28.12 z Lidla (61 stron) i Biedronki (24 strony) to fajerwerki, narzędzia i sport: słusznie pominięte.
      Pełnych gazetek z jedzeniem na nowy tydzień te sklepy jeszcze nie wydały — sprawdzone 26.12.2026.
- [x] Pojedyncze oferty, których program nie czytał (kiełbasa krakowska, mix sałat, Alpen Gold, płyn do toalet Domestos, Fontanna,
      bułka XXL, Desperados i inne) — 26.12.2026. Ponad 20 ofert Stokrotki program czytał dobrze, ale wyrzucał je na końcu jako „śmieci”,
      bo nazwa była pisana wielkimi literami i nie było jej w słowniku produktów.
- [x] Drobne błędy: „Zawieszka do WC Domestos”, awokado za sztukę, Teekanne z ceną sprzed promocji 5,49, Haribo 7,70, Tymbark 3,99 z aplikacją
      — 26.12.2026.
- [x] Zgubione nazwy, przez które oferta nie trafiała do bazy: Aldi — piwo Żywiec, Biedronka — flaki wołowe, Lidl — napój Pilos;
      „papierowe talerzyki” znajdują „Talerzyki złote”, a „chleb bezglutenowy” bezglutenowe chlebki pitta — 26.12.2026.
      Świeca „40/6”, świeca w słoiku i „spokojipa” są z gazetki Stokrotki, którą sklep już zdjął; znikną same 28.12.
- [x] Ceny „od” nie są dzielone przez największe opakowanie (Żabka, Jacobs: 99,96 zł/kg zamiast 63,96).
- „Schab bez kości” nie znajduje schabu O!mięso: gazetka nie pisze, że jest bez kości (widać to tylko na zdjęciu), więc zostaje.

## Pomysły na później

- [x] Zdjęcia dla większej części ofert (84% zamiast 55%, także Aldi) — 25.12.2026.
- Wersja dostępna z internetu, żeby lista działała na żywo w sklepie: możliwości, koszty i prawo w [DOSTEP.md](DOSTEP.md). Odłożone (25.12.2026): na razie jest tylko laptop.
- [x] Informacja w stopce, których sieci nie ma i dlaczego (Kaufland, Carrefour, Auchan) — 25.12.2026.
