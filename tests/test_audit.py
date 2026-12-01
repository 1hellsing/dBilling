import logging

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from dbilling import audit
from dbilling.models import AuditEvent


def test_event_logged_only_after_commit(db: Session, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="dbilling.audit")
    audit.record(db, actor="ivan", action="test.action", object_type="host", object_id=5)
    assert not [r for r in caplog.records if r.name == "dbilling.audit"]
    db.commit()
    records = [r for r in caplog.records if r.name == "dbilling.audit"]
    assert len(records) == 1
    ctx = records[0].ctx  # type: ignore[attr-defined]
    assert ctx["actor"] == "ivan"
    assert ctx["action"] == "test.action"
    assert ctx["object_id"] == "5"
    assert ctx["audit_id"] is not None


def test_rolled_back_event_not_logged(db: Session, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="dbilling.audit")
    audit.record(db, actor="ivan", action="test.rollback")
    db.rollback()
    db.commit()
    assert not [r for r in caplog.records if r.name == "dbilling.audit"]
    assert db.scalar(select(AuditEvent)) is None


def test_long_values_truncated(db: Session) -> None:
    ev = audit.record(db, actor="a" * 400, action="x", object_label="b" * 400)
    db.commit()
    assert len(ev.actor) == 255
    assert ev.object_label is not None
    assert len(ev.object_label) == 255
