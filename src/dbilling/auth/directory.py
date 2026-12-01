"""Абстракція каталогу користувачів (AD). Реалізація LDAPS — у ldap.py."""

from dataclasses import dataclass, field
from typing import Protocol


class DirectoryError(Exception):
    pass


class InvalidCredentials(DirectoryError):
    """Невірний логін/пароль, користувача немає або він вимкнений."""


class DirectoryUnavailable(DirectoryError):
    """AD недоступний або неправильно налаштований (сервісний акаунт, base DN, TLS)."""


@dataclass(frozen=True)
class DirectoryUser:
    username: str  # sAMAccountName
    display_name: str
    dn: str
    groups: frozenset[str] = field(default_factory=frozenset)  # нормалізовані DN, з вкладеними


class Directory(Protocol):
    def authenticate(self, login: str, password: str) -> DirectoryUser: ...

    def group_exists(self, dn: str) -> bool: ...


class UnconfiguredDirectory:
    """Використовується, поки LDAP не налаштовано: вхід лише break-glass адміном."""

    def authenticate(self, login: str, password: str) -> DirectoryUser:
        raise DirectoryUnavailable("LDAP не налаштовано (DBL_LDAP_*)")

    def group_exists(self, dn: str) -> bool:
        raise DirectoryUnavailable("LDAP не налаштовано (DBL_LDAP_*)")
