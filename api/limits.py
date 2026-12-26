"""Ograniczenia żądań: nagłówki bezpieczeństwa, wielkość danych i liczba żądań na minutę.

W domu nikt tych limitów nie zauważy. Są po to, żeby zepsuty program albo obcy (gdy strona jest widoczna z internetu)
nie zapchał dysku, nie zajął całego komputera i nie zgadywał hasła.
"""
import base64
import hashlib
import ipaddress
import os
import re
import time
from collections import deque
from pathlib import Path
from typing import Callable, Deque, Dict, Optional, Tuple

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse

MAX_BODY = 300_000   # bajtów; największa lista na telefon ma ok. 60 tys. znaków
CLIENTS_MAX = 2000   # tylu różnych klientów pamiętamy naraz

# (metoda, początek adresu) → najwyżej tyle żądań w tylu sekundach z jednego adresu. Pierwsza pasująca reguła wygrywa
RULES: Tuple[Tuple[str, str, int, int], ...] = (
    ("POST", "/api/basket", 60, 60),
    ("GET", "/api/search", 120, 60),
    ("GET", "/api/best", 60, 60),
    ("GET", "/api/popular", 60, 60),
    ("GET", "/api/watchlist", 120, 60),
    ("POST", "/api/watchlist", 60, 60),
    ("POST", "/api/lists/", 240, 60),   # odhaczanie na kilku telefonach zza jednego routera
    ("POST", "/api/lists", 20, 60),
    ("PUT", "/api/", 60, 60),
    ("GET", "/api/deals/", 600, 60),    # miniaturki: strona wyników ma ich kilkadziesiąt
)


def client_key(scope) -> str:
    """Adres klienta; w IPv6 cała sieć /64, bo jeden komputer ma w niej dowolnie wiele adresów."""
    host = (scope.get("client") or ("?",))[0]
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host
    return str(ipaddress.ip_network((ip, 64), strict=False)) if ip.version == 6 else host


class Counter:
    """Ile zdarzeń miał każdy klucz w ostatnich `seconds` sekundach (w pamięci, znika po ponownym uruchomieniu)."""

    def __init__(self, limit: int, seconds: int, clock: Callable[[], float] = time.monotonic):
        self.limit, self.seconds, self.clock = limit, seconds, clock
        self._events: Dict[str, Deque[float]] = {}

    def _fresh(self, key: str) -> Deque[float]:
        events = self._events.get(key) or deque()
        while events and events[0] <= self.clock() - self.seconds:
            events.popleft()
        return events

    def wait(self, key: str) -> int:
        """Ile sekund trzeba odczekać (0: można)."""
        events = self._fresh(key)
        return 0 if len(events) < self.limit else max(1, int(events[0] + self.seconds - self.clock()) + 1)

    def add(self, key: str) -> None:
        events = self._fresh(key)
        events.append(self.clock())
        self._events.pop(key, None)   # na koniec słownika: najdawniej widziane klucze są na początku
        self._events[key] = events
        while len(self._events) > CLIENTS_MAX:
            self._events.pop(next(iter(self._events)))


def too_many(seconds: int, message: str = "Za dużo żądań naraz. Odczekaj chwilę i spróbuj ponownie.") -> JSONResponse:
    return JSONResponse({"detail": message}, status_code=429, headers={"Retry-After": str(seconds)})


class RateLimit:
    """Middleware ASGI: limit żądań do kosztownych adresów. GAZETKI_LIMITY=0 wyłącza."""

    def __init__(self, app):
        self.app = app
        self.counters = [(method, path, Counter(limit, seconds)) for method, path, limit, seconds in RULES]

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and os.environ.get("GAZETKI_LIMITY", "1") != "0":
            for method, path, counter in self.counters:
                if scope["method"] == method and scope["path"].startswith(path):
                    key = client_key(scope)
                    wait = counter.wait(key)
                    if wait:
                        return await too_many(wait)(scope, receive, send)
                    counter.add(key)
                    break
        await self.app(scope, receive, send)


class BodyTooLarge(Exception):
    pass


class BodyLimit:
    """Middleware ASGI: za duże dane odrzucamy w trakcie odbierania, zanim trafią do pamięci."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        length = next((v for k, v in scope["headers"] if k == b"content-length"), b"0")
        refuse = JSONResponse({"detail": "Za dużo danych w jednym żądaniu."}, status_code=413)
        if not length.isdigit() or int(length) > MAX_BODY:
            return await refuse(scope, receive, send)
        received, started, over = 0, False, False

        async def limited_receive():
            nonlocal received, over
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_BODY:   # bez Content-Length (w kawałkach)
                over = True
                raise BodyTooLarge
            return message

        async def tracked_send(message):
            nonlocal started
            if over and not started:
                return   # FastAPI zamienia przerwane odbieranie na własny błąd 400
            started = True
            await send(message)
        try:
            await self.app(scope, limited_receive, tracked_send)
        except BodyTooLarge:
            pass
        if over and not started:
            await refuse(scope, receive, send)


def _script_hashes(html: str) -> str:
    """Skróty skryptów wpisanych w stronę: przeglądarka uruchomi tylko je, a nie skrypt podrzucony np. w nazwie produktu."""
    return " ".join("'sha256-" + base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode() + "'"
                    for body in re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.S))


def page_policy(html: str) -> str:
    # style w atrybutach są w wielu miejscach strony; zdjęcia Netto przychodzą z serwera Tjek, reszta jest nasza.
    # manifest (ikona na ekranie głównym) strona składa sama, dlatego data:
    return ("default-src 'none'; "
            f"script-src {_script_hashes(html) or chr(39) + 'none' + chr(39)}; style-src 'unsafe-inline'; "
            "img-src 'self' data: https://*.tjek.com; connect-src 'self'; font-src 'self'; manifest-src 'self' data:; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


class IndexPage:
    """Strona z dysku razem z jej polityką; czytana ponownie dopiero, gdy plik się zmieni."""

    def __init__(self, path: Path):
        self.path = path
        self._cached: Optional[Tuple[int, str, str]] = None

    def load(self) -> Tuple[str, str]:
        stamp = self.path.stat().st_mtime_ns
        if self._cached is None or self._cached[0] != stamp:
            # newline="": skrót musi dotyczyć dokładnie tych znaków, które dostanie przeglądarka
            with open(self.path, encoding="utf-8", newline="") as f:
                html = f.read()
            self._cached = (stamp, html, page_policy(html))
        return self._cached[1], self._cached[2]


class SecurityHeaders:
    """Middleware ASGI: nagłówki dla każdej odpowiedzi. Treść z API nigdy nie jest stroną, więc nie może nic uruchomić."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "same-origin"   # adres listy zakupów to jej jedyne hasło
                headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
                if not os.environ.get("GAZETKI_ORIGINS"):
                    headers["Cross-Origin-Resource-Policy"] = "same-origin"
            await send(message)
        await self.app(scope, receive, with_headers)
