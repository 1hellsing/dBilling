"""Автентифікація в AD через LDAPS (ldap3).

Порядок:
1. bind сервісним акаунтом, пошук користувача за sAMAccountName або UPN;
2. bind від імені користувача з введеним паролем (перевірка пароля);
3. пошук усіх груп користувача з урахуванням вкладених
   (правило LDAP_MATCHING_RULE_IN_CHAIN, OID 1.2.840.113556.1.4.1941).

Контролери домену перебираються по черзі, поки один не відповість.
"""

import logging
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from ldap3 import AUTO_BIND_NO_TLS, BASE, NONE, SUBTREE, Connection, Server, Tls
from ldap3.core.exceptions import LDAPBindError, LDAPException
from ldap3.utils.conv import escape_filter_chars

from dbilling.auth.directory import DirectoryUnavailable, DirectoryUser, InvalidCredentials
from dbilling.auth.dn import InvalidDnError, normalize_dn

log = logging.getLogger(__name__)

IN_CHAIN = "1.2.840.113556.1.4.1941"
PAGED_RESULTS_OID = "1.2.840.113556.1.4.319"
_ACCOUNT_DISABLED = "(!(userAccountControl:1.2.840.113556.1.4.803:=2))"
_RC_SUCCESS = 0
_RC_SIZE_LIMIT = 4
_RC_NO_SUCH_OBJECT = 32


class LdapConnection(Protocol):
    result: Any
    response: Any

    def search(
        self,
        search_base: str,
        search_filter: str,
        *,
        search_scope: Literal["BASE", "LEVEL", "SUBTREE"] = ...,
        attributes: Any = ...,
        size_limit: int = ...,
        paged_size: int | None = ...,
        paged_cookie: str | bytes | None = ...,
    ) -> Any: ...

    def unbind(self) -> Any: ...


# (сервер, bind DN, пароль) → підключення після успішного bind.
# Кидає InvalidCredentials (bind відхилено) або DirectoryUnavailable (мережа/TLS).
Connector = Callable[[str, str, str], LdapConnection]


@dataclass(frozen=True)
class LdapConfig:
    servers: list[str]
    base_dn: str
    group_base_dn: str
    bind_dn: str
    bind_password: str
    ca_file: str
    timeout_sec: float


def _split_server(spec: str) -> tuple[str, int]:
    spec = spec.strip()
    for prefix in ("ldaps://", "ldap://"):
        if spec.lower().startswith(prefix):
            if prefix == "ldap://":
                raise ValueError("дозволено лише LDAPS (ldaps://)")
            spec = spec[len(prefix) :]
    host, sep, port = spec.rpartition(":")
    if sep and port.isdigit():
        return host, int(port)
    return spec, 636


def ldap3_connector(cfg: LdapConfig) -> Connector:
    tls = Tls(
        validate=ssl.CERT_REQUIRED,
        ca_certs_file=cfg.ca_file,
        version=ssl.PROTOCOL_TLS_CLIENT,
    )

    def connect(server_spec: str, user: str, password: str) -> LdapConnection:
        host, port = _split_server(server_spec)
        server = Server(
            host,
            port=port,
            use_ssl=True,
            tls=tls,
            connect_timeout=int(max(1, cfg.timeout_sec)),
            get_info=NONE,
        )
        try:
            conn = Connection(
                server,
                user=user,
                password=password,
                auto_bind=AUTO_BIND_NO_TLS,
                read_only=True,
                auto_referrals=False,
                receive_timeout=int(max(1, cfg.timeout_sec)),
                raise_exceptions=False,
            )
        except LDAPBindError as exc:
            raise InvalidCredentials(str(exc)) from exc
        except LDAPException as exc:
            raise DirectoryUnavailable(f"{server_spec}: {exc}") from exc
        except OSError as exc:  # помилки TLS/мережі, які ldap3 не обгорнув
            raise DirectoryUnavailable(f"{server_spec}: {exc}") from exc
        return conn

    return connect


def _first(value: Any) -> str:
    if isinstance(value, list | tuple):
        return str(value[0]) if value else ""
    return "" if value is None else str(value)


def _entries(conn: LdapConnection) -> list[dict[str, Any]]:
    return [e for e in (conn.response or []) if e.get("type") == "searchResEntry"]


def _result_code(conn: LdapConnection) -> int:
    result = conn.result or {}
    return int(result.get("result", -1))


class LdapDirectory:
    def __init__(self, cfg: LdapConfig, connector: Connector | None = None) -> None:
        if not cfg.servers:
            raise ValueError("не задано жодного контролера домену")
        self._cfg = cfg
        self._connect = connector or ldap3_connector(cfg)

    # --- публічний інтерфейс ---

    def authenticate(self, login: str, password: str) -> DirectoryUser:
        if not login or not password:
            # Порожній пароль у LDAP — анонімний bind, який "успішний". Не допускаємо.
            raise InvalidCredentials("порожній логін або пароль")
        return self._on_any_server(lambda server: self._authenticate_on(server, login, password))

    def group_exists(self, dn: str) -> bool:
        try:
            normalize_dn(dn)
        except InvalidDnError:
            return False
        return self._on_any_server(lambda server: self._group_exists_on(server, dn))

    # --- реалізація ---

    def _on_any_server[T](self, fn: Callable[[str], T]) -> T:
        last_error: DirectoryUnavailable | None = None
        for server in self._cfg.servers:
            try:
                return fn(server)
            except DirectoryUnavailable as exc:
                log.warning(
                    "Контролер домену недоступний",
                    extra={"ctx": {"server": server, "error": str(exc)}},
                )
                last_error = exc
        raise last_error or DirectoryUnavailable("немає доступних контролерів домену")

    def _service_conn(self, server: str) -> LdapConnection:
        try:
            return self._connect(server, self._cfg.bind_dn, self._cfg.bind_password)
        except InvalidCredentials as exc:
            log.error("Сервісний акаунт LDAP не пройшов bind", extra={"ctx": {"server": server}})
            raise DirectoryUnavailable("сервісний акаунт LDAP відхилено") from exc

    def _authenticate_on(self, server: str, login: str, password: str) -> DirectoryUser:
        svc = self._service_conn(server)
        try:
            found = self._find_user(svc, login)
            if found is None:
                raise InvalidCredentials("користувача не знайдено")
            user_dn, username, display_name = found

            user_conn = self._connect(server, user_dn, password)
            user_conn.unbind()

            groups = self._user_groups(svc, user_dn)
        finally:
            svc.unbind()
        return DirectoryUser(
            username=username, display_name=display_name or username, dn=user_dn, groups=groups
        )

    def _find_user(self, conn: LdapConnection, login: str) -> tuple[str, str, str] | None:
        attr = "userPrincipalName" if "@" in login else "sAMAccountName"
        flt = (
            f"(&(objectCategory=person)(objectClass=user)"
            f"({attr}={escape_filter_chars(login)}){_ACCOUNT_DISABLED})"
        )
        conn.search(
            self._cfg.base_dn,
            flt,
            search_scope=SUBTREE,
            attributes=["sAMAccountName", "displayName", "userPrincipalName"],
            size_limit=2,
        )
        code = _result_code(conn)
        if code not in (_RC_SUCCESS, _RC_SIZE_LIMIT):
            raise DirectoryUnavailable(f"пошук користувача: код {code} ({conn.result})")
        entries = _entries(conn)
        if len(entries) != 1:
            if len(entries) > 1:
                log.warning("Логін неоднозначний", extra={"ctx": {"login": login}})
            return None
        entry = entries[0]
        attrs = entry.get("attributes", {})
        return (
            str(entry["dn"]),
            _first(attrs.get("sAMAccountName")) or login,
            _first(attrs.get("displayName")),
        )

    def _user_groups(self, conn: LdapConnection, user_dn: str) -> frozenset[str]:
        base = self._cfg.group_base_dn or self._cfg.base_dn
        flt = f"(&(objectClass=group)(member:{IN_CHAIN}:={escape_filter_chars(user_dn)}))"
        groups: set[str] = set()
        cookie: Any = None
        while True:
            conn.search(
                base,
                flt,
                search_scope=SUBTREE,
                attributes=["cn"],
                paged_size=500,
                paged_cookie=cookie,
            )
            code = _result_code(conn)
            if code != _RC_SUCCESS:
                raise DirectoryUnavailable(f"пошук груп: код {code} ({conn.result})")
            for entry in _entries(conn):
                try:
                    groups.add(normalize_dn(str(entry["dn"])))
                except InvalidDnError:
                    log.warning("Некоректний DN групи", extra={"ctx": {"dn": entry.get("dn")}})
            controls = (conn.result or {}).get("controls") or {}
            cookie = (controls.get(PAGED_RESULTS_OID) or {}).get("value", {}).get("cookie")
            if not cookie:
                break
        return frozenset(groups)

    def _group_exists_on(self, server: str, dn: str) -> bool:
        svc = self._service_conn(server)
        try:
            svc.search(dn, "(objectClass=group)", search_scope=BASE, attributes=["cn"])
            code = _result_code(svc)
            if code == _RC_NO_SUCH_OBJECT:
                return False
            if code != _RC_SUCCESS:
                raise DirectoryUnavailable(f"перевірка групи: код {code} ({svc.result})")
            return bool(_entries(svc))
        finally:
            svc.unbind()
