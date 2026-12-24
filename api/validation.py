"""Dane z żądań: usuwanie nieprawidłowych znaków i zrozumiałe komunikaty o błędach."""
import re
from typing import Annotated, Any

from fastapi import Path as PathParam
from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, model_validator

QUERY_MAX = 120      # nazwa produktu w wyszukiwarce (najdłuższe nazwy w gazetkach mają ok. 110 znaków)
ITEM_MAX = 120       # jedna pozycja listy zakupów
BASKET_MAX = 5000    # cała lista zakupów
BASKET_ITEMS_MAX = 150
LIST_CHANGES_MAX = 200   # zmiany listy na telefonie w jednym żądaniu (większą kolejkę telefon wysyła w częściach)

# Numer wiersza w bazie (SQLite: liczba 64-bitowa)
RowId = Annotated[int, PathParam(ge=0, le=2**63 - 1)]


def clean_text(value: Any) -> Any:
    """Usuwa połówki znaków ("\\ud83d" bez pary, np. z uciętej emotki): nie da się ich zapisać ani odesłać."""
    if isinstance(value, str):
        return value.encode("utf-8", "ignore").decode("utf-8")
    if isinstance(value, list):
        return [clean_text(v) for v in value]
    if isinstance(value, dict):
        return {clean_text(k): clean_text(v) for k, v in value.items()}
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
