"""Нормалізація значень хоста: MAC, hostname, додаткові поля, текст для пошуку."""

import ipaddress
import re
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from dbilling.models import CustomField

HOSTNAME_PATTERN = r"^[A-Za-z0-9._\-]{1,63}$"
CUSTOM_PREFIX = "cf_"
CUSTOM_TEXT_MAX = 1000

_MAC_SEPARATORS = re.compile(r"[\s:.\-]")
_HEX12 = re.compile(r"[0-9A-Fa-f]{12}")
_APOSTROPHES = str.maketrans({"’": "'", "ʼ": "'", "‘": "'", "`": "'"})
_IP_LIKE = re.compile(r"\d{1,3}(?:\.\d{0,3}){0,3}")  # частина IPv4: групи до 3 цифр
_MAC_LIKE = re.compile(r"[0-9a-f]{1,4}(?:[:\-.][0-9a-f]{0,4})+")


def normalize_mac(value: str) -> str:
    """Будь-який поширений формат → AA:BB:CC:DD:EE:FF."""
    raw = _MAC_SEPARATORS.sub("", value)
    if not _HEX12.fullmatch(raw):
        raise ValueError("очікується 12 шістнадцяткових цифр, напр. 14:88:17:96:63:22")
    raw = raw.upper()
    if raw in ("000000000000", "FFFFFFFFFFFF"):
        raise ValueError("недопустима адреса")
    if int(raw[:2], 16) & 1:
        raise ValueError("групова (multicast) адреса не може належати ПК")
    return ":".join(raw[i : i + 2] for i in range(0, 12, 2))


def ip_num(ip: str) -> int:
    return int(ipaddress.IPv4Address(ip))


def fold(text: str) -> str:
    """Нижній регістр, один вид апострофа, одинарні пробіли — і в індексі, і в запиті."""
    return " ".join(text.translate(_APOSTROPHES).lower().split())


def search_terms(query: str, limit: int = 10) -> list[list[str]]:
    """Слова запиту (усі мають збігтися); у кожного — варіанти написання.

    Частина MAC з роздільниками (`14-88-17`, `1488.17`) шукається і без них,
    тому знаходиться незалежно від формату, в якому її ввели.
    """
    terms: list[list[str]] = []
    for word in fold(query).split()[:limit]:
        variants = [word]
        if not _IP_LIKE.fullmatch(word) and _MAC_LIKE.fullmatch(word):
            plain = re.sub(r"[:\-.]", "", word)
            if plain and plain != word:
                variants.append(plain)
        terms.append(variants)
    return terms


def build_search_text(parts: Sequence[str | None]) -> str:
    return fold(" | ".join(p for p in parts if p))


def mac_variants(mac: str) -> list[str]:
    return [mac, mac.replace(":", "")]


# --- Додаткові поля ---


def _parse_number(text: str) -> int | float:
    try:
        number = Decimal(text.replace(",", ".").replace(" ", ""))
    except InvalidOperation as exc:
        raise ValueError("очікується число") from exc
    if not number.is_finite():
        raise ValueError("очікується число")
    if number == number.to_integral_value():
        return int(number)
    return float(number)


def _parse_date(text: str) -> str:
    try:
        if "." in text:
            day, month, year = (int(p) for p in text.split("."))
            return date(year, month, day).isoformat()
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise ValueError("очікується дата") from exc


def parse_custom(
    fields: Sequence[CustomField],
    data: Mapping[str, Any],
    old: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Значення активних полів з форми (`cf_<key>`); значення неактивних полів зберігаються."""
    active = {f.key for f in fields if f.active}
    result: dict[str, Any] = {k: v for k, v in old.items() if k not in active}
    errors: list[str] = []
    for f in fields:
        if not f.active:
            continue
        name = CUSTOM_PREFIX + f.key
        if f.type == "bool":
            if data.get(name) not in (None, "", False):
                result[f.key] = True
            continue
        text = str(data.get(name) or "").strip()
        if not text:
            if f.required:
                errors.append(f"{f.label}: обов'язкове поле")
            continue
        try:
            if f.type == "number":
                result[f.key] = _parse_number(text)
            elif f.type == "date":
                result[f.key] = _parse_date(text)
            elif f.type == "select":
                # Старе значення лишається допустимим, навіть якщо варіант прибрали зі списку.
                if text not in f.options and text != old.get(f.key):
                    raise ValueError("значення не з переліку")
                result[f.key] = text
            else:
                result[f.key] = text[:CUSTOM_TEXT_MAX]
        except ValueError as exc:
            errors.append(f"{f.label}: {exc}")
    return result, errors


def display_custom(field: CustomField, value: Any) -> str:
    if value is None or value == "":
        return ""
    if field.type == "bool":
        return "так" if value else "ні"
    if field.type == "date":
        try:
            return date.fromisoformat(str(value)).strftime("%d.%m.%Y")
        except ValueError:
            return str(value)
    return str(value)


def form_custom(field: CustomField, value: Any) -> Any:
    """Значення для поля форми."""
    if field.type == "bool":
        return bool(value)
    return "" if value is None else str(value)
