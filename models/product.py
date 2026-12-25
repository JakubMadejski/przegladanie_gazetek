from datetime import date
from typing import Dict, List, Optional
from pydantic import BaseModel, Field, computed_field, field_validator
from .conditions import is_app_condition, points_cost
from .store import StoreName


class AppOffer(BaseModel):
    """Cena tylko z aplikacją lub kartą, której klient nie ma, albo za punkty: pokazujemy ją, ale nigdy nie wybieramy."""
    store: StoreName
    app: str                                # "Moja Biedronka"
    name: str                               # nazwa oferty z gazetki
    price: Optional[float] = None           # None: promocja na grupę produktów, np. "2+2 gratis"
    instead_of: Optional[float] = None      # ile klient zapłaci bez aplikacji
    text: str                               # "Z aplikacją Moja Biedronka: 1,99 zł zamiast 3,49 zł"


class ProductDeal(BaseModel):
    id: str = Field(description="Unikalny identyfikator oferty")
    leaflet_id: str
    store: StoreName
    name: str = Field(description="Pełna nazwa produktu, np. Masło Ekstra 82% Mlekovita")
    normalized_name: Optional[str] = Field(default=None, description="Znormalizowana nazwa do wyszukiwania, np. maslo ekstra mlekovita")
    category: Optional[str] = Field(default=None, description="Kategoria, np. nabiał, mięso, napoje, owoce i warzywa")
    brand: Optional[str] = None
    promo_price: float = Field(description="Aktualna promocyjna cena w PLN")
    regular_price: Optional[float] = Field(default=None, description="Cena regularna w PLN przed obniżką")
    discount_percent: Optional[float] = Field(default=None, description="Procent obniżki (np. 30 dla -30%)")
    unit: Optional[str] = Field(default="szt.", description="Jednostka: szt., kg, l, opak., puszka itp.")
    unit_price: Optional[float] = Field(default=None, description="Cena przeliczona na kg lub litr")
    conditions: Optional[str] = Field(default=None, description="Warunki promocji (np. 'z aplikacją', 'przy zakupie 2 sztuk')")
    valid_from: Optional[date] = None
    valid_to: Optional[date] = None
    page_number: Optional[int] = None
    image_url: Optional[str] = None
    raw_text: Optional[str] = None
    is_promo: bool = Field(default=True, description="True = promocja z gazetki, False = stała cena bazowa z półki")
    sold_by_weight: bool = Field(default=False, description="Towar na wagę: unit_price to cena za kg")
    pack_count: Optional[int] = Field(default=None, description="Ile sztuk jest w opakowaniu (jajka, rolki, 6-pak); None = nie wiadomo")
    unconfirmed: bool = Field(default=False, description="Ceny albo warunku nie potwierdza druk gazetki, lub dane się nie zgadzają")
    low_30: Optional[float] = Field(default=None, description="Wydrukowana najniższa cena z 30 dni, w tej samej jednostce co promo_price")
    size_label: Optional[str] = Field(default=None, description="Wielkość opakowania z gazetki: '6 szt.', '300 g', '6 x 500 ml'; "
                                                                "None = nie wiadomo")
    source_box: Optional[str] = Field(default=None, description="Miejsce oferty na stronie gazetki: 'x,y,w,h' (ułamki)")
    thumb_box: Optional[str] = Field(default=None, description="Zdjęcie produktu na stronie gazetki: 'x,y,w,h' (ułamki); "
                                                               "None = nie ma pewnego zdjęcia")
    history_note: Optional[str] = Field(default=None, description="Z historii cen: 'od 24.12 taniej: 1,99 zł' (nie zapisywane)")
    app_offers: List[AppOffer] = Field(default_factory=list, description="Niższa cena z aplikacją, której klient nie ma, "
                                                                         "albo za punkty (nie zapisywane)")
    without_app: bool = Field(default=False, description="Zwykła cena, bo z promocji klient nie skorzysta: "
                                                         "aplikacja, punkty, więcej sztuk (nie zapisywane)")

    @computed_field(description="Cena wymaga aplikacji lub karty sklepu")
    @property
    def needs_app(self) -> bool:
        return is_app_condition(self.conditions)

    @computed_field(description="Cena wymaga zebranych punktów, np. za 20 Płatków")
    @property
    def needs_points(self) -> bool:
        return points_cost(self.conditions) is not None


class GroupOffer(BaseModel):
    """Promocja na całą grupę produktów bez jednej ceny: "Wszystkie parówki Tarczyński — 2+2 gratis"."""
    id: str
    leaflet_id: str
    store: StoreName
    title: str                              # "Wszystkie parówki Tarczyński"
    mechanic: str                           # "2+2 gratis", "drugi produkt 50% taniej", "-30%", "drugi za 1 zł"
    conditions: Optional[str] = None        # "z kartą lub aplikacją Moja Biedronka, limit 4 szt."
    valid_from: Optional[date] = None
    valid_to: Optional[date] = None
    page_number: Optional[int] = None

    @computed_field(description="Promocja wymaga aplikacji lub karty sklepu")
    @property
    def needs_app(self) -> bool:
        return is_app_condition(self.conditions)

    @computed_field(description="Cena wymaga zebranych punktów, np. za 20 Płatków")
    @property
    def needs_points(self) -> bool:
        return points_cost(self.conditions) is not None


class BasketItemRequest(BaseModel):
    query: str
    quantity: float = 1.0
    unit: Optional[str] = None
    preference: Optional[str] = None      # użyty zapisany wariant, np. "3,2% bez laktozy" dla "mleko"
    wanted: Optional[str] = None          # pełne hasło z wariantem: "mleko 3,2% bez laktozy"
    note: Optional[str] = None            # dopisek klienta: "dla Zosi" z "jogurt (dla Zosi)"

    @property
    def search_text(self) -> str:
        return self.wanted or self.query

    @property
    def label(self) -> str:
        """Nazwa w planie; widać w niej, że użyto zapisanego wariantu, i dopisek klienta."""
        extra = [f"Twój wariant: {self.preference}"] * bool(self.preference) + [self.note] * bool(self.note)
        return f"{self.query} ({', '.join(extra)})" if extra else self.query


class StoreBasketMatch(BaseModel):
    store: StoreName
    requested_query: str
    matched_deal: Optional[ProductDeal] = None
    calculated_price: float = 0.0
    found: bool = False
    note: Optional[str] = None
    amount: Optional[str] = None          # za jaką ilość jest cena, np. "1 kg" dla towaru na wagę
    packs: Optional[int] = None           # ile opakowań trzeba kupić (None dla towaru na wagę)
    amount_note: Optional[str] = None     # "400 g zamiast 500 g", gdy całe opakowania dają inną ilość


class BulkTip(BaseModel):
    """Promocja, która działa dopiero przy zakupie kilku sztuk ("przy zakupie 3 szt.")."""
    store: StoreName
    deal: ProductDeal
    quantity: int                          # ile trzeba kupić
    total: float                           # ile to kosztuje razem
    each: float                            # cena za sztukę w tej promocji


class StoreBasketSummary(BaseModel):
    store: StoreName
    total_cost: float
    items_found: int
    items_total: int
    matched_deals: List[StoreBasketMatch]
    savings_vs_regular: float = 0.0
    conditions_summary: List[str] = Field(default_factory=list)


class ItemPlan(BaseModel):
    """Gdzie kupić jedną pozycję z listy: najtańsza porównywalna promocja i pozostałe sklepy."""
    item: BasketItemRequest
    choice: Optional[StoreBasketMatch] = None       # None = brak promocji w gazetkach
    alternatives: List[StoreBasketMatch] = Field(default_factory=list)  # inne sklepy, od najtańszego
    bulk_tip: Optional[BulkTip] = None   # wyraźnie taniej, jeśli kupisz więcej sztuk
    other_products: List[str] = Field(default_factory=list)  # inne pasujące produkty (gdy hasło jest ogólne)
    group_offers: List[GroupOffer] = Field(default_factory=list)  # "wszystkie X: 2+1 gratis" pasujące do pozycji
    corrected_query: Optional[str] = None  # hasło po poprawieniu literówki: "kruczak" → "kurczak"
    preference_note: Optional[str] = None  # "Twojego wariantu (Lavazza) nie ma w promocji"
    app_offers: List[AppOffer] = Field(default_factory=list)  # taniej z aplikacją, której klient nie ma, albo za punkty
    # "promo" | "regular" (zwykła cena z gazetki) | "multi" (promocja tylko przy większej liczbie sztuk) | "points" (za punkty)
    # | "not_worth" (taniej w sklepie, do którego nie warto iść) | "none"
    status: str = "none"
    status_note: Optional[str] = None      # jedno krótkie zdanie dla kupującego albo nic
    # Pozycja spoza planu: najlepsza znana cena w sklepach klienta i ile mniej więcej zapłaci przy okazji, bez promocji
    best_known: Optional[StoreBasketMatch] = None
    outside_cost: Optional[float] = None
    outside_known: bool = True             # False: gazetka nie podaje zwykłej ceny, to szacunek z typowej obniżki


class StoreTrip(BaseModel):
    """Zakupy w jednym sklepie według planu."""
    store: StoreName
    item_indexes: List[int]
    total: float
    savings_vs_regular: float = 0.0


class SkippedStore(BaseModel):
    """Sklep pominięty w planie, bo dodatkowa wizyta oszczędzałaby grosze."""
    store: StoreName
    extra_cost: float                       # o ile drożej wychodzi plan bez tego sklepu
    items: List[str]
    known: bool = True                      # False: nie wiadomo, ile by się tam oszczędziło (extra_cost = 0)


class AppSaving(BaseModel):
    """O ile tańszy byłby cały plan z aplikacją (kartą) sklepu, której klient nie ma."""
    store: StoreName
    app: str
    saving: float
    text: str                               # "Aplikacja Lidl Plus obniżyłaby ten plan o 12,40 zł."


class OptionStore(BaseModel):
    """Sklep w opcji planu: ile pozycji tam kupić i za ile."""
    store: StoreName
    items: int                              # liczba pozycji z listy
    total: float


class PlanOption(BaseModel):
    """Jeden ze sposobów na te same zakupy: jeden sklep, dwa sklepy albo najtaniej."""
    key: str                                # "one" | "two" | "cheapest"
    stores: List[OptionStore] = Field(default_factory=list)
    total: float = 0.0                      # suma cen znanych z gazetek w tych sklepach
    basket_total: float = 0.0               # koszt tych samych zakupów w każdej opcji: total + reszta po zwykłej cenie
    compared: int = 0                       # ile pozycji obejmuje basket_total (z ceną choć w jednym sklepie)
    estimated: bool = False                 # część reszty to szacunek, bo gazetka nie podaje zwykłej ceny
    covered: int = 0                        # ile pozycji ma tam cenę w gazetce
    items_total: int = 0
    not_covered: List[str] = Field(default_factory=list)  # pozycje bez ceny w tych sklepach (nie zgadujemy jej)
    extra_cost: Optional[float] = None      # o ile drożej niż najtańsza opcja za te same zakupy; None = nie wiadomo
    selected: bool = False                  # opcja, którą pokazuje plan
    note: Optional[str] = None              # jedno zdanie: dlaczego te sklepy i czego w nich nie ma


class StoreStatus(BaseModel):
    """Czy sklep ma gazetkę na dzień zakupów: brak ofert to nie to samo, co drogi sklep."""
    store: StoreName
    status: str = "ok"                      # "ok" | "partial" | "none"
    food_offers: int = 0
    note: Optional[str] = None              # "Nowej gazetki spożywczej jeszcze nie ma"


# Kolejny sklep to dojazd i kolejka: dla 3 zł plan prowadził rodzinę do 4-5 sklepów. Kto ustawił własny próg, ten go ma
DEFAULT_TRIP_VALUE = 10.0


class UserSettings(BaseModel):
    """Ustawienia klienta: w których sklepach robi zakupy i ile musi zyskać, by iść do kolejnego."""
    my_stores: List[StoreName] = Field(default_factory=list)       # pusto = wszystkie sklepy
    regular_stores: List[StoreName] = Field(default_factory=list)  # sklepy, do których i tak chodzi
    trip_value: float = Field(DEFAULT_TRIP_VALUE, ge=0, le=100)    # min. oszczędność warta osobnej wizyty (zł)
    preferences: Dict[str, str] = Field(default_factory=dict)      # "gdy piszę mleko, chodzi mi o 3,2% bez laktozy"
    no_app_stores: List[StoreName] = Field(default_factory=list)   # sklepy, których aplikacji ani karty klient nie ma

    @field_validator("preferences")
    @classmethod
    def clean_preferences(cls, value: Dict[str, str]) -> Dict[str, str]:
        out = {}
        for word, variant in value.items():
            word, variant = " ".join(word.lower().split()), " ".join(variant.split())
            if max(len(word), len(variant)) > 80:
                raise ValueError("za długi wariant")
            if word and variant:
                out[word] = variant
        return out


class CustomerBasketComparison(BaseModel):
    items_requested: List[BasketItemRequest]
    day: Optional[date] = None                               # dzień zakupów, na który liczony jest plan
    day_note: Optional[str] = None                           # np. "24.12 (Wigilia) większość sklepów jest zamknięta"
    plan: List[ItemPlan] = Field(default_factory=list)       # w kolejności z listy
    trips: List[StoreTrip] = Field(default_factory=list)     # sklepy do odwiedzenia
    not_on_promo: List[str] = Field(default_factory=list)    # pozycje bez promocji (kup gdziekolwiek)
    skipped_stores: List[SkippedStore] = Field(default_factory=list)
    app_savings: List[AppSaving] = Field(default_factory=list)  # ile dałyby aplikacje, których klient nie ma
    promo_total: float = 0.0
    savings_vs_regular: float = 0.0
    promo_count: int = 0                                     # pozycje kupowane w promocji
    regular_count: int = 0                                   # pozycje kupowane po zwykłej cenie z gazetki
    options: List[PlanOption] = Field(default_factory=list)  # jeden sklep / dwa sklepy / najtaniej (bez powtórek)
    store_status: List[StoreStatus] = Field(default_factory=list)  # gazetki sklepów klienta na ten dzień
    regular_known: int = 0                                   # dla ilu pozycji z planu gazetka podaje cenę regularną
    trip_value: float = DEFAULT_TRIP_VALUE                   # próg opłacalności dodatkowego sklepu (zł)
    regular_stores: List[StoreName] = Field(default_factory=list)  # sklepy, do których klient i tak chodzi
    my_stores_applied: bool = False                          # plan zawężony do "moich sklepów" z ustawień
    my_stores_used: List[StoreName] = Field(default_factory=list)  # moje sklepy, które mają teraz gazetki
    store_summaries: List[StoreBasketSummary]                # pełna tabela: każda pozycja w każdym sklepie
    recommendation: str


class WatchItem(BaseModel):
    """Obserwowany produkt: 'daj znać, kiedy kawa Lavazza będzie w promocji (najlepiej poniżej 40 zł)'."""
    id: int
    query: str
    max_price: Optional[float] = None       # cena za sztukę/opakowanie, a dla towaru na wagę za kg
    created_at: Optional[str] = None


class WatchStatus(BaseModel):
    """Co teraz jest w promocji dla obserwowanego produktu."""
    item: WatchItem
    deals: List[ProductDeal] = Field(default_factory=list)          # od najtańszej
    new_ids: List[str] = Field(default_factory=list)                # oferty, które doszły przy ostatnim sync
    group_offers: List[GroupOffer] = Field(default_factory=list)
    app_offers: List[AppOffer] = Field(default_factory=list)        # tylko z aplikacją, której klient nie ma, albo za punkty
    error: Optional[str] = None                                     # nie udało się sprawdzić tej pozycji
    above_max: int = 0                                              # ile promocji jest, ale powyżej max_price
