"""Робота з DN і логінами AD."""

from ldap3.core.exceptions import LDAPInvalidDnError
from ldap3.utils.dn import parse_dn


class InvalidDnError(ValueError):
    pass


def normalize_dn(dn: str) -> str:
    """Канонічна форма DN для порівняння: без зайвих пробілів, у нижньому регістрі.

    AD порівнює DN без урахування регістру; екрановані символи зберігаються.
    """
    dn = dn.strip()
    if not dn:
        raise InvalidDnError("порожній DN")
    try:
        parts = parse_dn(dn, escape=False, strip=True)
    except LDAPInvalidDnError as exc:
        raise InvalidDnError(f"некоректний DN: {dn}") from exc
    if not parts:
        raise InvalidDnError(f"некоректний DN: {dn}")
    rdns: list[str] = []
    current: list[str] = []
    for attr, value, sep in parts:
        current.append(f"{attr.strip().lower()}={value.strip().lower()}")
        if sep != "+":
            rdns.append("+".join(current))
            current = []
    if current:
        rdns.append("+".join(current))
    return ",".join(rdns)


def normalize_login(raw: str) -> str:
    """Приводить введений логін до sAMAccountName або UPN.

    ``DOMAIN\\user`` → ``user``; ``user@corp.local`` лишається UPN; пробіли обрізаються.
    """
    login = raw.strip()
    if "\\" in login:
        login = login.split("\\", 1)[1]
    return login.strip()
