# Ręcznie opisane strony gazetek

Wzorzec do mierzenia odczytu: `python -m tools.accuracy` (opcje: `--list`, `--save`, `--compare`,
`--images` — z powtórnym odczytem wycinków, gdy obrazy stron są w `data/`).

- 60 stron, 250 ofert z gazetek z grudnia 2026. Kolejność stron w każdym sklepie wylosowana (ziarno 20261224), strony
  z próbki wcześniejszego audytu pominięte. Odrzucone po obejrzeniu: strony bez cen, z samym alkoholem i z odzieżą.
- Opisane są wszystkie oferty spożywcze i domowe **z ceną**. Promocje bez ceny („2+1 gratis”, „drugi 50% taniej”)
  nie są tu ofertami. Etykiety powstały z obrazu, przed obejrzeniem wyniku parsera. **Nie poprawiaj ich pod parser** —
  tylko wtedy, gdy na stronie gazetki naprawdę jest co innego.
- Obrazów nie ma w repozytorium; `image_sha1` to początek SHA-1 pliku strony. `ocr/` to zapisany wynik Apple Vision
  (`[x, y, w, h, tekst, pewność]`), a `ocr/dino_hotspots.json` — pinezki produktów Dino odtworzone z bazy.

## Pola oferty

| pole | znaczenie |
|---|---|
| `name`, `at` | nazwa i jej miejsce na stronie (ułamki szerokości i wysokości) |
| `price` | cena z plakietki za sztukę; przy `n` > 1 obowiązuje od `n` sztuk |
| `second` | „drugi za …”: `price` to wtedy pierwsza sztuka, `second` — druga (0 = gratis) |
| `per` | `kg` albo `100g`: cena towaru na wagę |
| `regular` | cena regularna / poza promocją (kilka = różne warianty) |
| `lowest30` | wydrukowana tylko jako „najniższa cena” (z 30 dni, sprzed pierwszej obniżki) |
| `size` | `[ilość, jednostka]` albo `[od, do, jednostka]`; kilka = każda poprawna (np. masa po odsączeniu) |
| `app`, `limit`, `min_spend` | aplikacja/karta, limit, minimalna kwota zakupów |
| `price_from`, `price_max` | „od 3,50”, przedział cen |
| `dates` | daty kafelka, a na poziomie strony — strony; brak = nie wydrukowano; `null` = bez daty końca |
| `optional` | oferta sporna: nie liczy się ani jako brak, ani jako nadmiarowa |
| `unknown` | pola nieczytelne albo niejednoznaczne — nieoceniane |

## Czego ten pomiar nie widzi

- Powtórnego OCR wycinków (ceny, wagi, nazwy): bez `--images` jest wyłączony, w prawdziwym sync działa.
- Jakości samego OCR po zmianie silnika — tekst jest zapisany raz.
- Dino: nazwy i ceny pochodzą z danych sklepu, więc recall jest bliski 100% z definicji; mierzymy tylko to, co parser
  dokłada z OCR (warunek, cena regularna, waga). Produktów, które odpadły przed zapisem do bazy, tu nie widać.
- Aldi: poprawiania literówek warstwą tekstową gazetki (nie jest zapisana). Netto: brak stron w cache.
