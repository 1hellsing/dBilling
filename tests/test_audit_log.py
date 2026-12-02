from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from dbilling import audit, audit_query
from dbilling.models import AppSetting, AuditEvent
from dbilling.settings_store import LoggingConfig, load_logging, save_logging
from tests.conftest import csrf_from, login_as

NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def _events(db: Session) -> list[AuditEvent]:
    return list(db.scalars(select(AuditEvent).order_by(AuditEvent.id)))


# --- налаштування ---


def test_logging_config_requires_host_when_enabled() -> None:
    with pytest.raises(ValidationError, match="GELF"):
        LoggingConfig(gelf_enabled=True)
    with pytest.raises(ValidationError, match="Syslog"):
        LoggingConfig(syslog_enabled=True)
    with pytest.raises(ValidationError):
        LoggingConfig(gelf_host="bad host; rm -rf")


def test_save_logging_audits_only_changed_fields(db: Session) -> None:
    save_logging(
        db,
        LoggingConfig(gelf_enabled=True, gelf_host="graylog", audit_retention_days=90),
        actor="ivan",
        actor_role="admin",
        actor_ip="10.0.0.5",
    )
    cfg, version = load_logging(db)
    assert cfg.gelf_host == "graylog"
    assert version is not None
    ev = _events(db)[-1]
    assert ev.action == "settings.update"
    assert ev.before == {"audit_retention_days": 0, "gelf_enabled": False, "gelf_host": ""}
    assert ev.after == {"audit_retention_days": 90, "gelf_enabled": True, "gelf_host": "graylog"}


def test_corrupted_setting_falls_back_to_defaults(db: Session) -> None:
    db.add(AppSetting(key="logging", value={"gelf_port": "abc"}, updated_at=NOW, updated_by="x"))
    db.commit()
    cfg, _ = load_logging(db)
    assert cfg == LoggingConfig()


# --- очищення ---


def test_purge_older_than(db: Session) -> None:
    for days in (400, 100, 1):
        audit.record(db, actor="ivan", action="x", now=NOW - timedelta(days=days))
    db.commit()
    assert audit.purge_older_than(db, 0, NOW) == 0
    assert audit.purge_older_than(db, 90, NOW) == 2
    events = _events(db)
    assert [e.action for e in events] == ["x", "audit.purged"]
    assert events[-1].details is not None
    assert events[-1].details["deleted"] == 2


# --- пошук ---


def test_search_filters_and_pagination(db: Session) -> None:
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Europe/Kyiv")
    for i in range(60):
        audit.record(
            db,
            actor="ivan" if i % 2 else "olena",
            actor_ip="10.0.0.5",
            action="auth.login" if i % 3 else "auth.login_failed",
            result="ok" if i % 3 else "error",
            object_label="100%_label" if i == 5 else None,
            now=NOW - timedelta(hours=i),
        )
    db.commit()

    page1 = audit_query.search(db, audit_query.AuditFilter(), tz, 1)
    assert page1.total == 60
    assert page1.pages == 2
    assert len(page1.events) == audit_query.PAGE_SIZE
    assert page1.events[0].ts == NOW  # новіші спочатку

    only_ivan = audit_query.search(db, audit_query.AuditFilter(actor="IVA"), tz)
    assert only_ivan.total == 30
    errors = audit_query.search(db, audit_query.AuditFilter(result="error"), tz)
    assert all(e.action == "auth.login_failed" for e in errors.events)
    # % і _ у пошуку — звичайні символи, а не шаблони LIKE.
    assert audit_query.search(db, audit_query.AuditFilter(q="100%_"), tz).total == 1
    assert audit_query.search(db, audit_query.AuditFilter(q="0%_l"), tz).total == 1
    assert audit_query.search(db, audit_query.AuditFilter(q="%"), tz).total == 1

    # Дата — за київським часом: NOW (12:00 Київ) і ще 11 подій того ж дня (до 00:00 Київ).
    today = audit_query.search(
        db, audit_query.AuditFilter(date_from=NOW.date(), date_to=NOW.date()), tz
    )
    assert today.total == 13


def test_diff_marks_changes() -> None:
    rows = audit_query.diff({"a": 1, "b": 2}, {"b": 3, "c": 4})
    assert [(r.key, r.old, r.new, r.changed) for r in rows] == [
        ("a", 1, None, True),
        ("b", 2, 3, True),
        ("c", None, 4, True),
    ]
    assert not audit_query.diff({"a": 1}, {"a": 1})[0].changed


# --- веб ---


def test_viewer_sees_audit_log(client: TestClient) -> None:
    login_as(client, "ivan", "wrong")
    login_as(client, "olena", "olena-pass")
    page = client.get("/audit")
    assert page.status_code == 200
    assert "Невдала спроба входу" in page.text
    assert "невірний логін або пароль" in page.text
    # Подія — один рядок, подробиці відкриває кнопка «Деталі».
    assert 'title="auth.login_failed"' in page.text
    assert 'data-toggle-row="audit-' in page.text
    assert 'class="detail-row" id="audit-' in page.text
    filtered = client.get("/audit", params={"action": "auth.login", "actor": "olena"})
    assert 'title="auth.login_failed"' not in filtered.text
    assert "Знайдено: 1" in filtered.text


def test_audit_page_requires_login(client: TestClient) -> None:
    assert client.get("/audit").status_code == 303


def test_viewer_cannot_change_logging(client: TestClient) -> None:
    login_as(client, "olena", "olena-pass")
    assert client.get("/settings/logging").status_code == 403


def test_admin_saves_logging_settings(client: TestClient, db: Session) -> None:
    login_as(client, "ivan", "ivan-pass")
    token = csrf_from(client.get("/settings/logging").text)
    form = {
        "csrf_token": token,
        "action": "save",
        "gelf_enabled": "on",
        "gelf_host": "graylog.corp.local",
        "gelf_port": "12201",
        "gelf_protocol": "tcp",
        "syslog_host": "",
        "syslog_port": "514",
        "syslog_protocol": "udp",
        "syslog_facility": "local3",
        "source": "dbilling-prod",
        "app_log_level": "ERROR",
        "audit_retention_days": "365",
    }
    response = client.post("/settings/logging", data=form)
    assert response.status_code == 303
    cfg, _ = load_logging(db)
    assert cfg.gelf_enabled
    assert cfg.gelf_protocol == "tcp"
    assert not cfg.syslog_enabled
    assert cfg.syslog_facility == "local3"
    assert cfg.audit_retention_days == 365
    assert "Налаштування збережено" in client.get(response.headers["location"]).text

    bad = client.post("/settings/logging", data={**form, "gelf_host": ""})
    assert bad.status_code == 400
    assert "для GELF потрібно вказати адресу" in bad.text

    no_csrf = client.post("/settings/logging", data={**form, "csrf_token": "x"})
    assert no_csrf.status_code == 403


def test_logging_test_button_without_targets(client: TestClient, db: Session) -> None:
    login_as(client, "ivan", "ivan-pass")
    token = csrf_from(client.get("/settings/logging").text)
    response = client.post(
        "/settings/logging",
        data={"csrf_token": token, "action": "test", "source": "dbilling"},
    )
    assert response.status_code == 200
    assert "Жоден сервер не увімкнено" in response.text
    assert _events(db)[-1].action == "logging.test"
