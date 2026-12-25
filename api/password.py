"""Opcjonalne hasło do całej aplikacji (HTTP Basic), włączane zmienną GAZETKI_HASLO.

Login może być dowolny, liczy się tylko hasło. Basic nie szyfruje hasła, więc poza siecią domową
potrzebny jest HTTPS (Tailscale albo reverse proxy).

Po TRIES_MAX złych hasłach z jednego adresu trzeba odczekać. Za tunelem albo proxy wszyscy mogą mieć ten sam adres,
więc urządzenie, które raz podało dobre hasło, dostaje ciasteczko i obcy zgadujący hasło go nie zablokuje.
"""
import base64
import binascii
import hashlib
import hmac
import os
import secrets
from functools import lru_cache
from http.cookies import CookieError, SimpleCookie

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse

from api.limits import Counter, client_key

TRIES_MAX, TRIES_SECONDS = 10, 5 * 60
COOKIE = "gazetki_znane"
COOKIE_AGE = 180 * 86400


def password_ok(header: str, password: str) -> bool:
    """Czy nagłówek Authorization zawiera to hasło (porównanie w stałym czasie)."""
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "basic":
        return False
    try:
        given = base64.b64decode(value.strip(), validate=True).partition(b":")[2]
    except (binascii.Error, ValueError):
        return False
    return hmac.compare_digest(given, password.encode("utf-8"))


@lru_cache(maxsize=4)
def _key(password: str) -> bytes:
    # Wolny skrót (liczony raz): z ciasteczka skradzionego z telefonu nie da się szybko odgadnąć hasła
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), b"gazetkoagent: znane urzadzenie", 200_000)


def _signature(token: str, password: str) -> str:
    return hmac.new(_key(password), token.encode("utf-8"), "sha256").hexdigest()


def _cookie_ok(headers: Headers, password: str) -> bool:
    try:
        morsel = SimpleCookie(headers.get("cookie", "")).get(COOKIE)
    except CookieError:
        return False
    token, _, signature = (morsel.value if morsel else "").partition(".")
    return bool(token) and hmac.compare_digest(signature.encode("utf-8"), _signature(token, password).encode())


class PasswordMiddleware:
    """Bez ustawionego GAZETKI_HASLO przepuszcza wszystko (serwer w Dockerze domyślnie słucha tylko lokalnie)."""

    def __init__(self, app):
        self.app = app
        self.failures = Counter(TRIES_MAX, TRIES_SECONDS)

    async def __call__(self, scope, receive, send):
        password = os.environ.get("GAZETKI_HASLO", "")
        if scope["type"] != "http" or not password:
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        given, client = headers.get("authorization", ""), client_key(scope)
        wait = self.failures.wait(client)
        known = _cookie_ok(headers, password)
        if wait and not known:   # także dobre hasło czeka: inaczej blokada nic by nie dała
            minutes = -(-wait // 60)
            response = PlainTextResponse(f"Za dużo błędnych haseł. Spróbuj ponownie za {minutes} min.", status_code=429,
                                         headers={"Retry-After": str(wait)})
            return await response(scope, receive, send)
        if password_ok(given, password):
            if known:
                return await self.app(scope, receive, send)
            token = secrets.token_hex(16)
            value = f"{token}.{_signature(token, password)}"
            secure = "; Secure" if scope.get("scheme") == "https" or headers.get("x-forwarded-proto") == "https" else ""

            async def with_cookie(message):
                if message["type"] == "http.response.start":
                    MutableHeaders(scope=message).append(
                        "set-cookie", f"{COOKIE}={value}; Max-Age={COOKIE_AGE}; Path=/; HttpOnly; SameSite=Lax{secure}")
                await send(message)
            return await self.app(scope, receive, with_cookie)
        if given:   # samo wejście bez hasła to nie próba: przeglądarka dopiero o nie zapyta
            self.failures.add(client)
        response = PlainTextResponse("Podaj hasło.", status_code=401, headers={
            "WWW-Authenticate": 'Basic realm="GazetkoAgent", charset="UTF-8"'})
        await response(scope, receive, send)
