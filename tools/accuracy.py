"""Pomiar jakości odczytu gazetek na ręcznie opisanych stronach (tests/truth).

    python -m tools.accuracy                      # tabela: sklepy i razem
    python -m tools.accuracy --list               # każdy błąd z osobna
    python -m tools.accuracy --save przed.json    # zapisz wynik...
    python -m tools.accuracy --compare przed.json # ...i porównaj z nim nowy
    python -m tools.accuracy --images             # z drugim odczytem cen z obrazów stron, które są w data/leaflets

Uruchamia prawdziwą ścieżkę scraperów (OCR z pliku → oferty → DealParser), bez sieci, obrazów i OCR.
Etykiety powstały z samych obrazów stron, przed obejrzeniem wyniku parsera; opis pól: tests/truth/README.md.
"""
import argparse
import contextlib
import hashlib
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import extractor.leaflet_parser as leaflet_parser  # noqa: E402
from extractor.normalizer import strip_accents  # noqa: E402
from extractor.ocr import OcrLine, OcrPage, ocr_region  # noqa: E402
from models import Leaflet, ProductDeal, StoreName  # noqa: E402
from scrapers import common, dino  # noqa: E402

TRUTH = ROOT / "tests" / "truth"
FIELDS = ("cena", "regularna", "wielkość", "warunek", "limit", "daty", "nazwa")
KEY_FIELDS = {"cena", "warunek", "daty"}   # błąd, przez który plan zakupów liczy złą cenę albo zły dzień
NAME_FULL = 0.6                            # poniżej tylu liter z nazwy produktu nie wiadomo, co to jest


# --- Uruchomienie parsera -------------------------------------------------------------------------------------

def load_truth(folder: Path = TRUTH) -> List[dict]:
    return [leaflet for f in sorted(folder.glob("*.json")) if f.name != "baseline.json"
            for leaflet in json.loads(f.read_text(encoding="utf-8"))["leaflets"]]


def _slug(leaflet_id: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", leaflet_id.lower())


def ocr_file(leaflet_id: str, page: int, folder: Path = TRUTH) -> Path:
    return folder / "ocr" / f"{_slug(leaflet_id)}_p{page:03d}.json"


def read_ocr(path: Path, *_, **__) -> OcrPage:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return OcrPage(data["width"], data["height"], [OcrLine(*row) for row in data["lines"]], path=Path(path))


def _dedupe_per_page(original):
    """Ta sama oferta na dwóch opisanych stronach to dwie etykiety — duplikaty usuwamy tylko w obrębie strony."""
    def dedupe(deals):
        pages = sorted({d.page_number for d in deals})
        return [d for n in pages for d in original([x for x in deals if x.page_number == n])]
    return dedupe


def page_image(leaflet: Leaflet, page: int, sha1: str) -> Optional[Path]:
    """Obraz opisanej strony z cache gazetek; None, gdy go nie ma albo sklep podmienił stronę."""
    return next((f for f in common.leaflet_dir(leaflet).glob(f"page-{page:03d}*") if f.suffix != ".json"
                 and hashlib.sha1(f.read_bytes()).hexdigest().startswith(sha1)), None)


@contextlib.contextmanager
def offline(images: Optional[Dict[int, Path]] = None):
    """Podmienia sieć, zegar i OCR. Bez `images` drugi OCR wycinków ("grosze") zawsze zwraca nic: wynik ma być
    taki sam na każdym komputerze, także bez obrazów stron i bez macOS."""
    def page_path(client, leaflet, page_number, url):
        return ocr_file(leaflet.id, page_number)

    patches = [mock.patch.object(common, "is_current", lambda *a, **k: True),
               mock.patch.object(common, "dedupe", _dedupe_per_page(common.dedupe)),
               mock.patch.object(dino, "http_client", lambda: contextlib.nullcontext())]

    def region(path, *args, **kw):
        image = (images or {}).get(int(re.search(r"_p(\d+)\.json$", Path(path).name).group(1)))
        return ocr_region(image, *args, **kw) if image else []

    for module in (common, dino):
        patches += [mock.patch.object(module, "download_page", page_path),
                    mock.patch.object(module, "ocr_image", read_ocr),
                    mock.patch.object(module, "prune_pages", lambda *a, **k: None)]
    patches += [mock.patch.object(m, "ocr_region", region) for m in (leaflet_parser, dino) if hasattr(m, "ocr_region")]
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        yield


def run_parser(truth_leaflet: dict, images: bool = False) -> List[ProductDeal]:
    leaflet = Leaflet(id=truth_leaflet["id"], store=StoreName(truth_leaflet["store"]), title=truth_leaflet["title"],
                      valid_from=truth_leaflet["valid_from"], valid_to=truth_leaflet["valid_to"], source_url="")
    pages = [p["page"] for p in truth_leaflet["pages"]]
    files = {p["page"]: f for p in truth_leaflet["pages"] if images for f in [page_image(leaflet, p["page"], p["image_sha1"])] if f}
    with offline(files):
        if leaflet.store != StoreName.DINO:
            return common.ocr_leaflet(None, leaflet, [(n, "") for n in pages])
        # Nazwy i ceny Dino pochodzą z danych strony sklepu, tu: z zapisanych pinezek produktów
        stored = json.loads((TRUTH / "ocr" / "dino_hotspots.json").read_text(encoding="utf-8"))[leaflet.id]
        scraper = dino.DinoScraper()
        scraper._raw_pages[leaflet.id] = [{"file": {"url": "x"}, "hotspots": stored.get(str(n), []) if n in pages else []}
                                          for n in range(1, max(pages) + 1)]
        return scraper.fetch_deals_for_leaflet(leaflet)


# --- Dopasowanie ofert do etykiet -----------------------------------------------------------------------------

_SIZE_RE = re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:x\s*\d+\s*)?(?:kg|g|ml|l|szt|opak)\b\.?")
_FILLER = {"lub", "oraz", "rozne", "rodzaje", "opak", "opakowanie", "sztuka", "produkt", "polski", "klasa", "wszystkie"}
NAME_OK = 0.55       # od tylu nazwa sama wystarcza
NAME_WEAK = 0.3      # słabsza nazwa (OCR zgubił część) — tylko gdy oferta leży dokładnie w tym miejscu strony
NEAR = 0.06          # ułamek strony


def tokens(name: str) -> List[str]:
    text = _SIZE_RE.sub(" ", strip_accents(name).lower())
    return [t for t in re.findall(r"[a-z]{3,}|\d+", text) if t not in _FILLER]


def _coverage(a: List[str], b: List[str]) -> float:
    """Jaka część liter słów z a ma odpowiednik w b; literówki OCR ("Masto") liczą się prawie w całości."""
    def best(t: str) -> float:
        r = max((SequenceMatcher(None, t, u).ratio() for u in b), default=0)
        return r if r >= 0.7 else 0
    return sum(len(t) * best(t) for t in a) / max(1, sum(map(len, a)))


def name_similarity(truth: str, found: str) -> float:
    """0–1. Parser często gubi markę albo dokleja opis, więc liczy się głównie strona lepiej pokryta."""
    a, b = tokens(truth), tokens(found)
    if not a or not b:
        return 0.0
    x, y = _coverage(a, b), _coverage(b, a)
    return 0.6 * max(x, y) + 0.4 * min(x, y)


def distance(at, box: Optional[str]) -> float:
    """Odległość nazwy produktu na stronie od prostokąta oferty (0 = w środku)."""
    if not box:
        return 1.0
    x, y, w, h = (float(v) for v in box.split(","))
    dx, dy = max(x - at[0], 0, at[0] - x - w), max(y - at[1], 0, at[1] - y - h)
    return (dx * dx + dy * dy) ** 0.5


def close(a: Optional[float], b: Optional[float], tol: float = 0.011) -> bool:
    return a is not None and b is not None and abs(a - b) <= tol


def pair_score(offer: dict, deal: ProductDeal) -> Optional[float]:
    """Czy to może być ta sama oferta. Cena NIGDY nie decyduje sama i jej niezgodność nie rozłącza pary —
    inaczej zła cena wyglądałaby na ofertę nieznalezioną; rozstrzyga tylko między ofertami o tej samej nazwie."""
    name, dist = name_similarity(offer["name"], deal.name), distance(offer["at"], deal.source_box)
    if name < NAME_WEAK or name < NAME_OK and dist > NEAR:
        return None
    price = any(close(p, deal.promo_price) for p in good_prices(offer))
    return name - min(dist, 0.6) + (0.15 if price else 0)


class Match(NamedTuple):
    pairs: List[Tuple[dict, ProductDeal]]
    missed: List[dict]
    extra: List[ProductDeal]        # nic takiego na stronie nie ma
    variants: List[ProductDeal]     # druga poprawna oferta z tego samego kafelka (np. cena bez aplikacji)


def match_page(offers: List[dict], deals: List[ProductDeal]) -> Match:
    scored = sorted(((s, i, j) for i, o in enumerate(offers) for j, d in enumerate(deals)
                     if (s := pair_score(o, d)) is not None), key=lambda x: (-x[0], x[1], x[2]))
    of, df = {}, {}
    for _, i, j in scored:
        if i not in of and j not in df:
            of[i], df[j] = j, i
    variants, extra = [], []
    for j, d in enumerate(deals):
        if j in df:
            continue
        same = any(jj == j and price_ok(offers[i], d) for _, i, jj in scored)
        (variants if same else extra).append(d)
    return Match([(offers[i], deals[j]) for i, j in sorted(of.items())],
                 [o for i, o in enumerate(offers) if i not in of], extra, variants)


# --- Porównanie pól -------------------------------------------------------------------------------------------

def good_prices(offer: dict) -> List[float]:
    """Ceny, których nie uznajemy za błąd: ta z plakietki, za jedną sztukę i średnia za sztukę w zestawie."""
    out = [offer["price"]]
    if offer.get("n", 1) > 1:
        out += offer.get("regular", [])
        if "second" in offer:
            out.append((offer["price"] * (offer["n"] - 1) + offer["second"]) / offer["n"])
    if offer.get("per") == "100g":
        out += [10 * p for p in out]
    return out


def price_ok(offer: dict, deal: ProductDeal) -> bool:
    return any(close(p, deal.promo_price) for p in good_prices(offer))


def _check_price(o: dict, d: ProductDeal) -> Optional[str]:
    return None if price_ok(o, d) else f"{d.promo_price:.2f} zamiast {o['price']:.2f}"


def _check_regular(o: dict, d: ProductDeal) -> Optional[str]:
    if o.get("n", 1) > 1 and any(close(r, d.promo_price) for r in o.get("regular", [])):
        return None   # podana cena za jedną sztukę, czyli właśnie regularna
    scale = [1, 10] if o.get("per") == "100g" else [1]
    good = o.get("regular") or ([o["lowest30"]] if "lowest30" in o else [])
    # Żabka: "Najniższa cena 5,50" przy cenie 6,99 — nie ma z czego obniżać, więc brak jest poprawny
    required = any(g > o["price"] * 1.01 for g in good)
    if d.regular_price is None:
        return f"brak, jest {'/'.join(f'{g:.2f}' for g in good)}" if required else None
    if any(close(g * k, d.regular_price) for g in good for k in scale):
        return None
    return f"{d.regular_price:.2f} zamiast {'/'.join(f'{g:.2f}' for g in good) or 'żadnej'}"


def _check_size(o: dict, d: ProductDeal) -> Optional[str]:
    unknown = o.get("unknown", [])
    if "per" in o:
        if d.unit != "kg":
            return f"jednostka {d.unit}, a cena jest za kg"
        # Gdy cena jest źle odczytana, liczona z niej cena za kg to ten sam błąd, a nie drugi
        base = good_prices(o) if price_ok(o, d) else [d.promo_price, d.promo_price * 10]
        want = [p * 10 for p in base if p < 10 * o["price"]] if o["per"] == "100g" and price_ok(o, d) else base
        if not any(abs((d.unit_price or 0) - w) <= 0.03 * w for w in want):
            return f"{d.unit_price or 0:.2f} zł/kg zamiast {want[0]:.2f}"
        return None if d.sold_by_weight or "weight" in unknown else "nie oznaczono jako na wagę"
    if d.sold_by_weight:
        return "oznaczono jako na wagę, a to towar pakowany"
    sizes = [s for s in o.get("size", []) if s[-1] != "szt"]
    if "size" in unknown or not sizes:
        return None   # liczby sztuk ("9 rolek") stary model danych w ogóle nie zapisuje
    units = {s[-1] for s in sizes}
    if d.unit not in units or not d.unit_price:
        return f"brak ({d.unit}), jest {_size_text(sizes)}"
    prices = [d.promo_price, *good_prices(o)]
    for s in sizes:
        if s[-1] == d.unit and any(p / s[-2] * 0.97 - 0.02 <= d.unit_price <= p / s[0] * 1.03 + 0.02 for p in prices):
            return None
    return f"{d.promo_price / d.unit_price:.3g} {d.unit} zamiast {_size_text(sizes)}"


def _size_text(sizes) -> str:
    return "/".join("-".join(f"{v:g}" for v in s[:-1]) + " " + s[-1] for s in sizes)


def parse_conditions(text: Optional[str]) -> dict:
    n = strip_accents(text or "").lower()
    out = {"app": bool(re.search(r"aplikac|kart[aey]|kupon|zappk|lidl plus", n)), "n": 1, "limit": None, "spend": None}
    if m := re.search(r"(\d)\s*\+\s*(\d)", n):
        out["n"] = int(m[1]) + int(m[2])
    elif m := re.search(r"(?:przy zakupie|kazda z|kup)\s*(?:min\.?\s*)?(\d{1,2})\s*(?!\d|[.,]\d|zl)", n):
        out["n"] = int(m[1])
    elif re.search(r"\bdrug", n):
        out["n"] = 2
    if m := re.search(r"limit\D{0,20}(\d+)", n):
        out["limit"] = int(m[1])
    if m := re.search(r"(?:za min|zakup\w* (?:za|od|powyzej))\D{0,6}(\d+)", n):
        out["spend"] = int(m[1])
    return out


def _check_condition(o: dict, d: ProductDeal) -> Optional[str]:
    if "condition" in o.get("unknown", []):
        return None
    got = parse_conditions(d.conditions)
    wrong = []
    if got["app"] != o.get("app", False):
        wrong.append("brak aplikacji/karty" if o.get("app") else "zbędna aplikacja/karta")
    if got["n"] != o.get("n", 1):
        wrong.append(f"sztuk {got['n']} zamiast {o.get('n', 1)}")
    if o.get("min_spend") and got["spend"] != o["min_spend"]:
        wrong.append(f"brak „przy zakupach za {o['min_spend']:g} zł”")
    return ", ".join(wrong) or None


def _check_limit(o: dict, d: ProductDeal) -> Optional[str]:
    if "limit" in o.get("unknown", []):
        return None
    want, got = int(re.match(r"\d+", o["limit"])[0]) if o.get("limit") else None, parse_conditions(d.conditions)["limit"]
    return None if want == got else f"{got or 'brak'} zamiast {o.get('limit', 'żadnego')}"


def _check_dates(o: dict, d: ProductDeal, page_dates) -> Optional[str]:
    want = o.get("dates") or page_dates
    if not want:
        return None   # strona nie podaje dat
    got = (d.valid_from, d.valid_to)
    if all(w is None or date.fromisoformat(w) == g for w, g in zip(want, got)):
        return None
    return f"{got[0]}–{got[1]} zamiast {want[0]}–{want[1] or '?'}"


def _check_name(o: dict, d: ProductDeal) -> Optional[str]:
    return None if _coverage(tokens(o["name"]), tokens(d.name)) >= NAME_FULL else f"niepełna: {d.name}"


def check_offer(offer: dict, deal: ProductDeal, page_dates=None) -> Dict[str, str]:
    """{pole: opis błędu} dla dopasowanej pary."""
    found = {"cena": _check_price(offer, deal), "regularna": _check_regular(offer, deal),
             "wielkość": _check_size(offer, deal), "warunek": _check_condition(offer, deal),
             "limit": _check_limit(offer, deal), "daty": _check_dates(offer, deal, page_dates),
             "nazwa": _check_name(offer, deal)}
    return {k: v for k, v in found.items() if v}


# --- Wynik ----------------------------------------------------------------------------------------------------

@dataclass
class Result:
    labels: int = 0
    found: int = 0           # oferty parsera liczone do precyzji
    matched: int = 0
    any_wrong: int = 0       # dopasowane z co najmniej jednym błędnym polem (bez nazwy)
    key_wrong: int = 0       # ...w tym: cena, warunek albo daty
    wrong: Counter = field(default_factory=Counter)
    errors: List[str] = field(default_factory=list)

    def add(self, other: "Result") -> None:
        self.labels += other.labels
        self.found += other.found
        self.matched += other.matched
        self.any_wrong += other.any_wrong
        self.key_wrong += other.key_wrong
        self.wrong += other.wrong
        self.errors += other.errors

    def rates(self) -> Dict[str, float]:
        m = max(1, self.matched)
        return {"recall": self.matched / max(1, self.labels), "precision": self.matched / max(1, self.found),
                **{f: self.wrong[f] / m for f in FIELDS}, "kluczowe": self.key_wrong / m, "dowolny": self.any_wrong / m}


def evaluate_page(leaflet: dict, page: dict, deals: List[ProductDeal]) -> Result:
    where = f"{leaflet['id']} s.{page['page']}"
    m = match_page(page["offers"], deals)
    pairs = [(o, d) for o, d in m.pairs if not o.get("optional")]
    r = Result(labels=sum(not o.get("optional") for o in page["offers"]), matched=len(pairs),
               found=len(pairs) + len(m.extra))
    for o in m.missed:
        if not o.get("optional"):
            r.errors.append(f"{where} | NIE ZNALEZIONO | {o['name']} | {o['price']:.2f}")
    for d in m.extra:
        r.errors.append(f"{where} | NADMIAROWA | {d.name} | {d.promo_price:.2f} [{d.conditions or ''}]")
    for o, d in pairs:
        bad = check_offer(o, d, page.get("dates"))
        r.wrong.update(bad.keys())
        r.any_wrong += bool(bad.keys() - {"nazwa"})   # obcięta nazwa to osobna, łagodniejsza sprawa
        r.key_wrong += bool(KEY_FIELDS & bad.keys())
        r.errors += [f"{where} | {k} | {o['name']} (odczyt: {d.name}) | {v}" for k, v in bad.items()]
    return r


def evaluate(leaflets: Optional[List[dict]] = None, images: bool = False) -> Dict[str, Result]:
    results: Dict[str, Result] = {}
    for leaflet in leaflets if leaflets is not None else load_truth():
        deals = run_parser(leaflet, images)
        for page in leaflet["pages"]:
            r = evaluate_page(leaflet, page, [d for d in deals if d.page_number == page["page"]])
            results.setdefault(leaflet["store"], Result()).add(r)
    total = Result()
    for r in results.values():
        total.add(r)
    results["RAZEM"] = total
    return results


COLUMNS = ("recall", "precision", *FIELDS, "kluczowe", "dowolny")


def to_json(results: Dict[str, Result]) -> dict:
    return {s: {"labels": r.labels, "found": r.found, "matched": r.matched,
                "rates": {k: round(v, 4) for k, v in r.rates().items()}, "errors": r.errors}
            for s, r in results.items()}


def error_keys(result: dict) -> Dict[str, str]:
    """{strona | pole | oferta: opis}. Bez odczytanych wartości: inaczej ten sam, inaczej zapisany błąd
    wyglądałby na jeden naprawiony i jeden nowy."""
    return {re.sub(r" \(odczyt: .*", "", " | ".join(e.split(" | ")[:3])): e for e in result["RAZEM"]["errors"]}


def print_table(data: dict, before: Optional[dict] = None) -> None:
    width = 12 if before else 10
    print("recall i precision: im więcej, tym lepiej; dalej odsetek dopasowanych ofert z błędem w danym polu"
          "\n(kluczowe = cena, warunek lub daty; dowolny = którekolwiek pole poza nazwą)")
    print(f"{'sklep':<11}{'etykiet':>8}{'odczyt':>7}" + "".join(f"{c:>{width}}" for c in COLUMNS))
    for store, r in data.items():
        cells = []
        for c in COLUMNS:
            text = f"{100 * r['rates'][c]:.0f}%"
            if before and store in before:
                diff = 100 * (r["rates"][c] - before[store]["rates"][c])
                text += f" ({diff:+.0f})" if abs(diff) >= 0.5 else " (=)"
            cells.append(f"{text:>{width}}")
        print(f"{store:<11}{r['labels']:>8}{r['found']:>7}" + "".join(cells))


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description="Jakość odczytu gazetek na opisanych ręcznie stronach")
    ap.add_argument("--list", action="store_true", help="pokaż każdy błąd")
    ap.add_argument("--save", type=Path, metavar="PLIK", help="zapisz wynik do JSON")
    ap.add_argument("--compare", type=Path, metavar="PLIK", help="porównaj z zapisanym wynikiem")
    ap.add_argument("--images", action="store_true", help="z drugim odczytem cen z obrazów w data/leaflets")
    args = ap.parse_args(argv)
    data = to_json(evaluate(images=args.images))
    before = json.loads(args.compare.read_text(encoding="utf-8")) if args.compare else None
    if args.list:
        print("\n".join(data["RAZEM"]["errors"]) + "\n")
    print_table(data, before)
    if before:
        old, new = error_keys(before), error_keys(data)
        print(f"\nNaprawione błędy: {len(old.keys() - new.keys())}, nowe: {len(new.keys() - old.keys())}")
        if args.list:
            print("\n".join(f"  NOWY {new[k]}" for k in sorted(new.keys() - old.keys())))
    if args.save:
        args.save.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
