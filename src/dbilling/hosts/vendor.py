"""Виробник мережевої карти за MAC (база IEEE OUI з пакета netaddr, без мережі)."""

from functools import lru_cache

from netaddr import EUI, AddrFormatError, NotRegisteredError

RANDOM = "випадковий MAC"


@lru_cache(maxsize=4096)
def mac_vendor(mac: str) -> str:
    """Назва виробника; RANDOM — для локально призначеного MAC; "" — якщо невідомо.

    Локально призначені (другий біт першого байта) — це, зокрема, «приватні»
    MAC телефонів і ноутбуків: виробника за ними не визначити.
    """
    try:
        eui = EUI(mac)
    except (AddrFormatError, ValueError, TypeError):
        return ""
    if eui.words[0] & 0x02:
        return RANDOM
    try:
        return str(eui.oui.registration().org).strip()
    except NotRegisteredError:
        return ""
