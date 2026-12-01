"""Фоновий процес.

Етап 1: лише heartbeat. Далі тут з'являться синхронізація з MikroTik,
заплановані дії та періодичний reconcile.
"""

import logging
import os
import signal
import socket
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from types import FrameType

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from dbilling import __version__
from dbilling.config import Settings
from dbilling.db import make_engine, make_session_factory
from dbilling.models import WorkerHeartbeat

log = logging.getLogger(__name__)

WORKER_ID = "main"


class Worker:
    def __init__(self, tick: Callable[[], None], interval_sec: float) -> None:
        self._tick = tick
        self._interval = interval_sec
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        log.info("Worker запущено")
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                # Помилка одного циклу не повинна зупиняти процес.
                log.exception("Помилка циклу worker")
            self._stop.wait(self._interval)
        log.info("Worker зупинено")


def write_heartbeat(session_factory: sessionmaker[Session], started_at: datetime) -> None:
    now = datetime.now(UTC)
    values = {
        "worker_id": WORKER_ID,
        "hostname": socket.gethostname(),
        "pid": os.getpid(),
        "version": __version__,
        "started_at": started_at,
        "last_beat_at": now,
    }
    stmt = insert(WorkerHeartbeat).values(**values)
    stmt = stmt.on_conflict_do_update(
        index_elements=[WorkerHeartbeat.worker_id],
        set_={k: v for k, v in values.items() if k != "worker_id"},
    )
    with session_factory() as session, session.begin():
        session.execute(stmt)


def run_worker(settings: Settings) -> None:
    session_factory = make_session_factory(make_engine(settings.database_url))
    started_at = datetime.now(UTC)
    worker = Worker(
        tick=lambda: write_heartbeat(session_factory, started_at),
        interval_sec=settings.worker_heartbeat_sec,
    )

    def _on_signal(signum: int, _frame: FrameType | None) -> None:
        log.info("Отримано сигнал, зупиняюсь", extra={"ctx": {"signal": signum}})
        worker.stop()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    worker.run()
