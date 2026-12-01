import pytest

from dbilling.auth.dn import InvalidDnError, normalize_dn, normalize_login
from dbilling.auth.passwords import hash_password, verify_password


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "CN=dBilling-Admins,OU=Groups,DC=corp,DC=local",
            "cn=dbilling-admins,ou=groups,dc=corp,dc=local",
        ),
        (" cn = Admins , ou=Groups ,DC=corp,DC=local ", "cn=admins,ou=groups,dc=corp,dc=local"),
        ("CN=Doe\\, John,OU=Users,DC=corp", "cn=doe\\, john,ou=users,dc=corp"),
    ],
)
def test_normalize_dn(raw: str, expected: str) -> None:
    assert normalize_dn(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "not a dn", "CN"])
def test_normalize_dn_invalid(raw: str) -> None:
    with pytest.raises(InvalidDnError):
        normalize_dn(raw)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("ivan", "ivan"),
        ("  ivan ", "ivan"),
        ("CORP\\ivan", "ivan"),
        ("ivan@corp.local", "ivan@corp.local"),
    ],
)
def test_normalize_login(raw: str, expected: str) -> None:
    assert normalize_login(raw) == expected


def test_password_hash_roundtrip() -> None:
    encoded = hash_password("correct horse battery")
    assert "$" not in encoded  # безпечно для .env + docker compose
    assert encoded.startswith("scrypt:")
    assert verify_password("correct horse battery", encoded)
    assert not verify_password("wrong", encoded)
    assert hash_password("same") != hash_password("same")  # сіль


@pytest.mark.parametrize("encoded", ["", "garbage", "bcrypt:1:2:3:4:5", "scrypt:x:8:1:AA:BB"])
def test_verify_password_malformed(encoded: str) -> None:
    assert not verify_password("x", encoded)


def test_empty_password_never_verifies() -> None:
    assert not verify_password("", hash_password("x"))
    with pytest.raises(ValueError, match="порожній"):
        hash_password("")
