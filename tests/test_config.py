import pytest
from pydantic import ValidationError

from tests.conftest import make_settings


def test_database_url_escapes_password() -> None:
    settings = make_settings(db_password="p@ss:w/rd%", db_host="db", db_port=5433)
    url = settings.database_url
    assert url.drivername == "postgresql+psycopg"
    assert url.password == "p@ss:w/rd%"
    assert url.host == "db"
    assert url.port == 5433
    rendered = url.render_as_string(hide_password=False)
    assert "p%40ss%3Aw%2Frd%25" in rendered


def test_secret_key_too_short_rejected() -> None:
    with pytest.raises(ValidationError):
        make_settings(secret_key="short")


def test_unknown_timezone_rejected() -> None:
    with pytest.raises(ValidationError):
        make_settings(timezone="Mars/Olympus")


def test_valid_timezone_accepted() -> None:
    assert make_settings(timezone="Europe/Kyiv").timezone == "Europe/Kyiv"


def test_password_not_in_repr() -> None:
    settings = make_settings(db_password="supersecret")
    assert "supersecret" not in repr(settings)
