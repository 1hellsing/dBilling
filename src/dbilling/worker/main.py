"""Фоновий процес.

Heartbeat (окремий потік, щоб довга синхронізація не робила процес «мертвим»),
синхронізація з MikroTik, перечитування налаштувань логування, очищення журналу.
"""

import logging
import os
import signal
import socket
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from types import FrameType

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from dbilling import __version__, audit
from dbilling.config import Settings
from dbilling.crypto import SecretBox
from dbilling.db import make_engine, make_session_factory
from dbilling.hosts.schedule import run_due
from dbilling.logship.pipeline import ExternalLogging
from dbilling.models import WorkerHeartbeat
from dbilling.routeros.client import RouterOsClient
from dbilling.settings_store import load_logging
from dbilling.sync.runner import sync_due

log = logging.getLogger(__name__)

WORKER_ID = "main"
PURGE_INTERVAL_SEC = 3600.0
SCHEDULE_CHECK_SEC = 10.0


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


class AuditPurger:
    """Раз на годину видаляє події, старші за налаштований термін зберігання."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory
        self._last_run = float("-inf")

    def maybe_run(self, now_monotonic: float | None = None) -> int | None:
        now_monotonic = time.monotonic() if now_monotonic is None else now_monotonic
        if now_monotonic - self._last_run < PURGE_INTERVAL_SEC:
            return None
        self._last_run = now_monotonic
        with self._session_factory() as db:
            cfg, _ = load_logging(db)
            return audit.purge_older_than(db, cfg.audit_retention_days)


class Every:
    """Викликає функцію не частіше, ніж раз на `seconds`."""

    def __init__(self, seconds: float, fn: Callable[[], object]) -> None:
        self._seconds = seconds
        self._fn = fn
        self._last = float("-inf")

    def __call__(self) -> None:
        now = time.monotonic()
        if now - self._last >= self._seconds:
            self._last = now
            self._fn()


def heartbeat_loop(
    session_factory: sessionmaker[Session],
    started_at: datetime,
    interval_sec: float,
    stop: threading.Event,
) -> None:
    while not stop.is_set():
        try:
            write_heartbeat(session_factory, started_at)
        except Exception:
            log.exception("Помилка запису heartbeat")
        stop.wait(interval_sec)


def run_steps(steps: list[tuple[str, Callable[[], object]]]) -> None:
    """Кожен крок незалежний: збій одного не скасовує інших."""
    for name, step in steps:
        try:
            step()
        except Exception:
            log.exception("Помилка кроку worker", extra={"ctx": {"step": name}})


def run_worker(settings: Settings, shipper: ExternalLogging | None = None) -> None:
    session_factory = make_session_factory(make_engine(settings.database_url))
    started_at = datetime.now(UTC)
    purger = AuditPurger(session_factory)
    box = SecretBox(settings.secret_key.get_secret_value())

    steps: list[tuple[str, Callable[[], object]]] = [
        ("audit_purge", purger.maybe_run),
        # Заплановані дії — перед синхронізацією, щоб їхні зміни пішли на роутер у тому ж циклі.
        ("schedule", Every(SCHEDULE_CHECK_SEC, lambda: run_due(session_factory))),
        ("sync", lambda: sync_due(session_factory, box, RouterOsClient)),
    ]
    if shipper is not None:
        refresh = Every(settings.worker_heartbeat_sec, lambda: shipper.refresh(session_factory))
        steps.insert(0, ("logging_refresh", refresh))

    # Черга синхронізації перевіряється часто, щоб зміни з UI доходили до роутера за секунди.
    worker = Worker(tick=lambda: run_steps(steps), interval_sec=settings.sync_poll_sec)
    stop_heartbeat = threading.Event()
    heartbeat = threading.Thread(
        target=heartbeat_loop,
        args=(session_factory, started_at, settings.worker_heartbeat_sec, stop_heartbeat),
        name="heartbeat",
        daemon=True,
    )

    def _on_signal(signum: int, _frame: FrameType | None) -> None:
        log.info("Отримано сигнал, зупиняюсь", extra={"ctx": {"signal": signum}})
        worker.stop()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    heartbeat.start()
    try:
        worker.run()
    finally:
        stop_heartbeat.set()
        if shipper is not None:
            shipper.shutdown()
