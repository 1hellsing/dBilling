from dataclasses import dataclass, field
from typing import Any

import pytest

from dbilling.auth.directory import DirectoryUnavailable, InvalidCredentials
from dbilling.auth.ldap import (
    IN_CHAIN,
    PAGED_RESULTS_OID,
    LdapConfig,
    LdapConnection,
    LdapDirectory,
    _split_server,
)

SVC_DN = "CN=svc-dbilling,OU=Service,DC=corp,DC=local"
SVC_PW = "svc-secret"
USER_DN = "CN=Іван Петренко,OU=Users,DC=corp,DC=local"


@dataclass
class FakeAD:
    """Імітація AD для тестів LdapDirectory."""

    passwords: dict[str, str] = field(default_factory=dict)
    users: dict[str, dict[str, Any]] = field(default_factory=dict)  # sAMAccountName → attrs
    group_pages: list[list[str]] = field(default_factory=list)
    existing_groups: set[str] = field(default_factory=set)
    down_servers: set[str] = field(default_factory=set)
    filters: list[str] = field(default_factory=list)
    binds: list[tuple[str, str]] = field(default_factory=list)
    unbinds: int = 0

    def connector(self, server: str, user: str, password: str) -> LdapConnection:
        if server in self.down_servers:
            raise DirectoryUnavailable(f"{server} down")
        self.binds.append((server, user))
        if self.passwords.get(user) != password:
            raise InvalidCredentials("bind rejected")
        return FakeConn(self)


class FakeConn:
    def __init__(self, ad: FakeAD) -> None:
        self.ad = ad
        self.result: Any = {}
        self.response: Any = []

    def search(
        self,
        search_base: str,
        search_filter: str,
        search_scope: str = "SUBTREE",
        attributes: Any = None,
        size_limit: int = 0,
        paged_size: int | None = None,
        paged_cookie: Any = None,
    ) -> Any:
        self.ad.filters.append(search_filter)
        if IN_CHAIN in search_filter:
            page = int(paged_cookie or 0)
            pages = self.ad.group_pages or [[]]
            self.response = [{"type": "searchResEntry", "dn": dn} for dn in pages[page]]
            self.response.append({"type": "searchResRef", "uri": ["ldaps://other/"]})
            next_cookie = str(page + 1).encode() if page + 1 < len(pages) else b""
            self.result = {
                "result": 0,
                "controls": {PAGED_RESULTS_OID: {"value": {"size": 0, "cookie": next_cookie}}},
            }
            return True
        if search_scope == "BASE":
            if search_base in self.ad.existing_groups:
                self.response = [{"type": "searchResEntry", "dn": search_base}]
                self.result = {"result": 0}
            else:
                self.response = []
                self.result = {"result": 32}
            return True
        self.response = [
            {"type": "searchResEntry", "dn": attrs["dn"], "attributes": attrs}
            for login, attrs in self.ad.users.items()
            if f"(sAMAccountName={login})" in search_filter
            or f"(userPrincipalName={attrs.get('userPrincipalName')})" in search_filter
        ]
        self.result = {"result": 0}
        return True

    def unbind(self) -> Any:
        self.ad.unbinds += 1
        return True


def _directory(ad: FakeAD, servers: list[str] | None = None) -> LdapDirectory:
    cfg = LdapConfig(
        servers=servers or ["dc1"],
        base_dn="DC=corp,DC=local",
        group_base_dn="",
        bind_dn=SVC_DN,
        bind_password=SVC_PW,
        ca_file="/nonexistent",
        timeout_sec=1,
    )
    return LdapDirectory(cfg, connector=ad.connector)


@pytest.fixture
def ad() -> FakeAD:
    return FakeAD(
        passwords={SVC_DN: SVC_PW, USER_DN: "user-pass"},
        users={
            "ipetrenko": {
                "dn": USER_DN,
                "sAMAccountName": ["ipetrenko"],
                "displayName": "Іван Петренко",
                "userPrincipalName": "ipetrenko@corp.local",
            }
        },
        group_pages=[
            ["CN=dBilling-Admins, OU=Groups, DC=corp, DC=local"],
            ["CN=Nested,OU=Groups,DC=corp,DC=local"],
        ],
        existing_groups={"CN=dBilling-Admins,OU=Groups,DC=corp,DC=local"},
    )


def test_authenticate_returns_user_with_nested_groups_across_pages(ad: FakeAD) -> None:
    user = _directory(ad).authenticate("ipetrenko", "user-pass")
    assert user.username == "ipetrenko"
    assert user.display_name == "Іван Петренко"
    assert user.dn == USER_DN
    assert user.groups == frozenset(
        {"cn=dbilling-admins,ou=groups,dc=corp,dc=local", "cn=nested,ou=groups,dc=corp,dc=local"}
    )
    # Сервісний bind, потім bind користувача; обидва підключення закрито.
    assert [b[1] for b in ad.binds] == [SVC_DN, USER_DN]
    assert ad.unbinds == 2
    group_filter = next(f for f in ad.filters if IN_CHAIN in f)
    assert "Іван Петренко" in group_filter


def test_authenticate_by_upn(ad: FakeAD) -> None:
    assert _directory(ad).authenticate("ipetrenko@corp.local", "user-pass").username == "ipetrenko"


def test_wrong_password(ad: FakeAD) -> None:
    with pytest.raises(InvalidCredentials):
        _directory(ad).authenticate("ipetrenko", "wrong")
    assert ad.unbinds == 1  # сервісне підключення закрито навіть при помилці


def test_unknown_user(ad: FakeAD) -> None:
    with pytest.raises(InvalidCredentials):
        _directory(ad).authenticate("nobody", "x")


def test_empty_password_rejected_without_network(ad: FakeAD) -> None:
    with pytest.raises(InvalidCredentials):
        _directory(ad).authenticate("ipetrenko", "")
    assert ad.binds == []


def test_filter_injection_escaped(ad: FakeAD) -> None:
    with pytest.raises(InvalidCredentials):
        _directory(ad).authenticate("*)(objectClass=*", "x")
    user_filter = ad.filters[0]
    assert "\\2a\\29\\28objectClass=\\2a" in user_filter
    assert "(userAccountControl:1.2.840.113556.1.4.803:=2)" in user_filter


def test_failover_to_second_server(ad: FakeAD) -> None:
    ad.down_servers = {"dc1"}
    user = _directory(ad, ["dc1", "dc2"]).authenticate("ipetrenko", "user-pass")
    assert user.username == "ipetrenko"
    assert {b[0] for b in ad.binds} == {"dc2"}


def test_all_servers_down(ad: FakeAD) -> None:
    ad.down_servers = {"dc1", "dc2"}
    with pytest.raises(DirectoryUnavailable):
        _directory(ad, ["dc1", "dc2"]).authenticate("ipetrenko", "user-pass")


def test_service_account_rejected_is_unavailable_not_invalid(ad: FakeAD) -> None:
    ad.passwords[SVC_DN] = "changed"
    with pytest.raises(DirectoryUnavailable):
        _directory(ad).authenticate("ipetrenko", "user-pass")


def test_group_exists(ad: FakeAD) -> None:
    d = _directory(ad)
    assert d.group_exists("CN=dBilling-Admins,OU=Groups,DC=corp,DC=local")
    assert not d.group_exists("CN=Missing,OU=Groups,DC=corp,DC=local")
    assert not d.group_exists("not a dn")


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("dc1.corp.local", ("dc1.corp.local", 636)),
        ("dc1.corp.local:3269", ("dc1.corp.local", 3269)),
        ("ldaps://dc1.corp.local", ("dc1.corp.local", 636)),
        ("LDAPS://dc1.corp.local:636", ("dc1.corp.local", 636)),
    ],
)
def test_split_server(spec: str, expected: tuple[str, int]) -> None:
    assert _split_server(spec) == expected


def test_plain_ldap_refused() -> None:
    with pytest.raises(ValueError, match="LDAPS"):
        _split_server("ldap://dc1.corp.local")
