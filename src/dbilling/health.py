"""Перевірка стану: доступність БД і свіжість heartbeat фонового процесу."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from dbilling.models import WorkerHeartbeat

log = logging.getLogger(__name__)

WorkerState = Literal["ok", "stale", "unknown"]


class HealthProbe(Protocol):
    def database_ok(self) -> bool: ...

    def worker_last_beat(self) -> datetime | None: ...


class DbHealthProbe:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def database_ok(self) -> bool:
        try:
            with self._session_factory() as session:
                session.execute(text("SELECT 1"))
        except SQLAlchemyError:
            log.warning("БД недоступна", exc_info=True)
            return False
        return True

    def worker_last_beat(self) -> datetime | None:
        try:
            with self._session_factory() as session:
                return session.scalar(select(func.max(WorkerHeartbeat.last_beat_at)))
        except SQLAlchemyError:
            log.warning("Не вдалося прочитати heartbeat worker", exc_info=True)
            return None


@dataclass(frozen=True)
class HealthReport:
    database_ok: bool
    worker: WorkerState
    worker_last_beat: datetime | None

    @property
    def status(self) -> Literal["ok", "degraded", "fail"]:
        if not self.database_ok:
            return "fail"
        return "ok" if self.worker == "ok" else "degraded"


def check_health(
    probe: HealthProbe, stale_after_sec: float, now: datetime | None = None
) -> HealthReport:
    now = now or datetime.now(UTC)
    db_ok = probe.database_ok()
    last_beat = probe.worker_last_beat() if db_ok else None
    worker: WorkerState
    if last_beat is None:
        worker = "unknown"
    elif (now - last_beat).total_seconds() <= stale_after_sec:
        worker = "ok"
    else:
        worker = "stale"
    return HealthReport(database_ok=db_ok, worker=worker, worker_last_beat=last_beat)
