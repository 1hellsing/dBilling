"""Швидкості: розбір і форматування у стилі RouterOS (100M, 512k, 1G)."""

import re
from decimal import Decimal, InvalidOperation

_RATE_RE = re.compile(r"^(\d+(?:[.,]\d+)?)\s*([kmgкмг]?)(?:bit/s|bps|біт/с)?$", re.IGNORECASE)
_UNITS = {
    "": 1_000_000,  # число без одиниці — Мбіт/с
    "k": 1_000,
    "к": 1_000,
    "m": 1_000_000,
    "м": 1_000_000,
    "g": 1_000_000_000,
    "г": 1_000_000_000,
}


def parse_rate(text: str) -> int:
    """'100' / '100M' → 100000000; '512k' → 512000; '1.5G' → 1500000000; '0' → 0."""
    value = text.strip().replace(" ", "")
    match = _RATE_RE.match(value)
    if not match:
        raise ValueError(f"некоректна швидкість: {text!r} (приклади: 100M, 512k, 1G)")
    try:
        number = Decimal(match.group(1).replace(",", "."))
    except InvalidOperation as exc:
        raise ValueError(f"некоректна швидкість: {text!r}") from exc
    bps = number * _UNITS[match.group(2).lower()]
    if bps != bps.to_integral_value():
        raise ValueError(f"швидкість має бути цілою кількістю біт/с: {text!r}")
    return int(bps)


def format_rate(bps: int) -> str:
    """Формат для RouterOS і полів вводу: 100000000 → '100M'."""
    if bps == 0:
        return "0"
    for unit, size in (("G", 1_000_000_000), ("M", 1_000_000), ("k", 1_000)):
        if bps % size == 0:
            return f"{bps // size}{unit}"
    return str(bps)


def human_rate(bps: int) -> str:
    if bps == 0:
        return "—"
    for unit, size in (("Гбіт/с", 1_000_000_000), ("Мбіт/с", 1_000_000), ("кбіт/с", 1_000)):
        if bps >= size:
            value = Decimal(bps) / size
            text = f"{value:.2f}".rstrip("0").rstrip(".")
            return f"{text} {unit}"
    return f"{bps} біт/с"
