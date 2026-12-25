"""Dane z żądań: usuwanie nieprawidłowych znaków i zrozumiałe komunikaty o błędach."""
import re
from typing import Annotated, Any

from fastapi import Path as PathParam
from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, model_validator

from db.problems import is_busy, is_disk_full, problem_text

QUERY_MAX = 120      # nazwa produktu w wyszukiwarce (najdłuższe nazwy w gazetkach mają ok. 110 znaków)
ITEM_MAX = 120       # jedna pozycja listy zakupów
BASKET_MAX = 5000    # cała lista zakupów
BASKET_ITEMS_MAX = 150
PREFERENCES_MAX = 200   # zapisane warianty („mleko” → „3,2%”)
LIST_CHANGES_MAX = 200   # zmiany listy na telefonie w jednym żądaniu (większą kolejkę telefon wysyła w częściach)

# Numer wiersza w bazie (SQLite: liczba 64-bitowa)
RowId = Annotated[int, PathParam(ge=0, le=2**63 - 1)]


DEPTH_MAX = 12   # lista na telefon ma 5 poziomów


def clean_text(value: Any, depth: int = 0) -> Any:
    """Usuwa połówki znaków ("\\ud83d" bez pary, np. z uciętej emotki): nie da się ich zapisać ani odesłać."""
    if depth > DEPTH_MAX:
        raise ValueError("Nieprawidłowe dane.")
    if isinstance(value, str):
        return value.encode("utf-8", "ignore").decode("utf-8")
    if isinstance(value, list):
        return [clean_text(v, depth + 1) for v in value]
    if isinstance(value, dict):
        return {clean_text(k): clean_text(v, depth + 1) for k, v in value.items()}
    return value


class Body(BaseModel):
    """Baza dla treści żądań."""

    @model_validator(mode="before")
    @classmethod
    def _clean(cls, data: Any) -> Any:
        return clean_text(data)


def check_numbers(text: str) -> None:
    """Liczba na kilkaset cyfr to nieskończona ilość towaru — dalej liczyłoby się to bez sensu albo z błędem."""
    if re.search(r"\d{16,}", text):
        raise ValueError("Za duża liczba na liście zakupów.")


def _message(error: dict) -> str:
    ctx = error.get("ctx") or {}
    kind = error.get("type")
    if kind == "string_too_long":
        return f"Tekst jest za długi (najwyżej {ctx.get('max_length')} znaków)."
    if kind == "string_too_short":
        return f"Wpisz co najmniej {ctx.get('min_length')} znaki."
    if kind == "value_error" and ctx.get("error"):
        return str(ctx["error"])
    field = ".".join(str(p) for p in error.get("loc", ())[1:])
    return f"Nieprawidłowa wartość{f' ({field})' if field else ''}."


async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    """Jeden komunikat po polsku. Bez odsyłania danych: domyślna odpowiedź wywracała się na NaN i Infinity."""
    errors = exc.errors()
    message = _message(errors[0]) if errors else "Nieprawidłowe dane."
    return JSONResponse({"detail": clean_text(message)}, status_code=422)


async def server_problem(_: Request, exc: Exception) -> JSONResponse:
    """Zajęta albo uszkodzona baza, pełny dysk i nieprzewidziane błędy: zdanie po polsku, bez szczegółów programu."""
    if isinstance(exc, RecursionError):
        return JSONResponse({"detail": "Nieprawidłowe dane."}, status_code=400)
    status = 503 if is_busy(exc) else 507 if is_disk_full(exc) else 500
    return JSONResponse({"detail": problem_text(exc) or "Coś poszło nie tak. Odśwież stronę i spróbuj jeszcze raz."},
                        status_code=status, headers={"Retry-After": "5"} if status == 503 else None)
