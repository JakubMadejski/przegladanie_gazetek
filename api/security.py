"""Kto może rozmawiać z API: ochrona przed obcymi stronami otwartymi w tej samej przeglądarce.

API zmienia dane bez logowania, więc bez tego każda odwiedzana strona mogłaby po cichu
czyścić obserwowane i ustawienia. Trzy zasady:
  1. nagłówek Host musi być nasz (localhost, adres w sieci domowej, *.local albo nazwa z GAZETKI_HOSTS) —
     inaczej obca domena wskazana na 192.168.x.x ("DNS rebinding") udawałaby naszą stronę;
  2. zapis (POST, PUT, DELETE) tylko z naszej strony, a nie z obcej (nagłówek Origin);
  3. czytanie odpowiedzi z innej domeny (CORS) tylko dla adresów z GAZETKI_ORIGINS.

Zmienne środowiskowe (po przecinku):
  GAZETKI_HOSTS    nazwy, pod którymi strona jest dostępna, np. "gazetki.mojadomena.pl, *.trycloudflare.com"
  GAZETKI_ORIGINS  strony na innym serwerze, które mogą używać tego API, np. "https://mojadomena.pl"
  GAZETKI_ADRES    adres do linków i kodów QR na telefon, np. "http://192.168.1.20:8000" (Docker, serwer proxy)
"""
import ipaddress
import os
import re
import socket
from typing import List, Optional, Tuple
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.datastructures import Headers
from starlette.responses import JSONResponse

HOST_RE = re.compile(r"(\[[0-9a-f:.]+\]|[a-z0-9_-]+(?:\.[a-z0-9_-]+)*)\.?(?::(\d{1,5}))?", re.I)
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _env_list(name: str) -> List[str]:
    return [v.strip().rstrip("/").lower() for v in os.environ.get(name, "").split(",") if v.strip()]


def allowed_origins() -> List[str]:
    """Adresy z GAZETKI_ORIGINS; "*" i "null" pomijamy, bo pasowałyby do każdej strony."""
    return [o for o in _env_list("GAZETKI_ORIGINS") if o.startswith(("http://", "https://")) and "*" not in o]


def public_base_url() -> Optional[str]:
    """Adres serwera widziany z telefonu, jeśli podano go w GAZETKI_ADRES."""
    url = os.environ.get("GAZETKI_ADRES", "").strip().rstrip("/")
    return url if url.startswith(("http://", "https://")) and urlsplit(url).hostname else None


def split_host(value: Optional[str]) -> Tuple[Optional[str], Optional[int]]:
    """"192.168.1.20:8000" → ("192.168.1.20", 8000); (None, None), gdy to nie jest zwykły adres."""
    m = HOST_RE.fullmatch((value or "").strip())
    if not m:
        return None, None
    return m.group(1).lower().strip("[]"), int(m.group(2)) if m.group(2) else None


def configured_hosts() -> List[str]:
    public = public_base_url()
    return _env_list("GAZETKI_HOSTS") + ([urlsplit(public).hostname] if public else [])


def host_allowed(host: Optional[str], server_ip: Optional[str] = None) -> bool:
    """Czy pod tym adresem może działać nasza strona. server_ip: adres, na który przyszło połączenie."""
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        # Sieć domowa, VPN i ten komputer; publiczny adres tylko, gdy to naprawdę adres tego serwera
        return not ip.is_global or host == server_ip or host in configured_hosts()
    # Nazwy bez kropki ("macmini"), *.local i *.localhost rozwiązuje tylko sieć domowa — obcej strony tam nie ma
    if "." not in host or host.endswith((".local", ".localhost")) or host == socket.gethostname().lower():
        return True
    return any(host == h or (h.startswith("*.") and host.endswith(h[1:])) for h in configured_hosts())


def origin_allowed(origin: str, host_header: Optional[str]) -> bool:
    """Czy żądanie zapisu wysłała nasza strona (ten sam adres) albo strona z konfiguracji."""
    origin = origin.strip().lower()
    if origin in allowed_origins():
        return True
    try:
        parts = urlsplit(origin)
        name, port = parts.hostname, parts.port
    except ValueError:
        return False
    if not name or parts.scheme not in ("http", "https"):
        return False   # "null": plik z dysku albo ramka bez pochodzenia
    if name in configured_hosts():
        return True    # serwer proxy mógł podmienić nagłówek Host na localhost
    host, host_port = split_host(host_header)
    # Bez schematu: serwer proxy ma na zewnątrz https, a w środku http. Port domyślny bywa pominięty
    default = (None, 80, 443)
    return name == host and (port == host_port or (port in default and host_port in default))


class SiteGuard:
    """Middleware ASGI: odrzuca żądania pod obcym adresem i zapisy z obcych stron."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        host_header = headers.get("host")
        host, _ = split_host(host_header)
        if not host_allowed(host, (scope.get("server") or (None,))[0]):
            message = (f"Nieznany adres serwera: {host or '(brak)'}. Jeśli to Twoja domena, "
                       "dopisz ją do zmiennej GAZETKI_HOSTS i uruchom serwer ponownie.")
            return await JSONResponse({"detail": message}, status_code=421)(scope, receive, send)
        if scope["method"] not in SAFE_METHODS:
            origin = headers.get("origin")
            foreign = not origin_allowed(origin, host_header) if origin else headers.get("sec-fetch-site") == "cross-site"
            if foreign:
                return await JSONResponse({"detail": "Zmiany można zapisywać tylko ze strony GazetkoAgent."},
                                          status_code=403)(scope, receive, send)
        await self.app(scope, receive, send)


def install(app: FastAPI) -> None:
    """Podpina zabezpieczenia. Wbudowana strona ma ten sam adres co API, więc CORS domyślnie jest wyłączony."""
    origins = allowed_origins()
    if origins:
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"], allow_headers=["*"])
    app.add_middleware(SiteGuard)
