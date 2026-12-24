"""Opcjonalne hasło do całej aplikacji (HTTP Basic), włączane zmienną GAZETKI_HASLO.

Login może być dowolny, liczy się tylko hasło. Basic nie szyfruje hasła, więc poza siecią domową
potrzebny jest HTTPS (Tailscale albo reverse proxy).
"""
import base64
import binascii
import hmac
import os

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse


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


class PasswordMiddleware:
    """Bez ustawionego GAZETKI_HASLO przepuszcza wszystko (serwer w Dockerze domyślnie słucha tylko lokalnie)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        password = os.environ.get("GAZETKI_HASLO", "")
        if scope["type"] != "http" or not password or password_ok(
                Headers(scope=scope).get("authorization", ""), password):
            await self.app(scope, receive, send)
            return
        response = PlainTextResponse("Podaj hasło.", status_code=401, headers={
            "WWW-Authenticate": 'Basic realm="GazetkoAgent", charset="UTF-8"'})
        await response(scope, receive, send)
