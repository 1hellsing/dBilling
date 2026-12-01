"""Конвеєр зовнішнього логування.

root logger → ShipQueueHandler (не блокує, при переповненні відкидає) → черга →
QueueListener (окремий потік) → GELF / Syslog обробники → мережа.

Конфігурація береться з БД (settings_store.LoggingConfig) і перечитується кожні
кілька секунд у кожному процесі (web, worker), тож зміни в UI застосовуються без
перезапуску.
"""

import copy
import logging
import queue
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import QueueHandler, QueueListener

from sqlalchemy.orm import Session, sessionmaker

from dbilling.logship.formats import (
    AUDIT_LOGGER,
    gelf_message,
    gelf_tcp_frames,
    gelf_udp_frames,
    syslog_frames,
    syslog_message,
)
from dbilling.logship.senders import Sender, make_sender
from dbilling.settings_store import LoggingConfig, load_logging, logging_version

QUEUE_SIZE = 10_000
REFRESH_INTERVAL_SEC = 30.0
_ERROR_REPORT_INTERVAL_SEC = 60.0
# Логи самого конвеєра не відправляються (інакше помилка мережі породжує нові помилки).
SHIP_LOGGER = "dbilling.logship"

log = logging.getLogger(SHIP_LOGGER)


class ShipQueueHandler(QueueHandler):
    """Не блокує потік застосунку: якщо черга повна — повідомлення відкидається."""

    def __init__(self, q: "queue.Queue[logging.LogRecord]") -> None:
        super().__init__(q)
        self.dropped = 0

    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            self.dropped += 1

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        # Текст фіксується зараз (args можуть змінитись), traceback — окремо в exc_text,
        # щоб він не потрапив у коротке повідомлення. ctx лишається словником.
        record = copy.copy(record)
        record.msg = record.getMessage()
        record.args = None
        if record.exc_info:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        record.exc_info = None
        record.stack_info = None
        return record


class ShipFilter(logging.Filter):
    def __init__(self, app_level: int) -> None:
        super().__init__()
        self.app_level = app_level
        self.enabled = False

    def filter(self, record: logging.LogRecord) -> bool:
        if not self.enabled or record.name.startswith(SHIP_LOGGER):
            return False
        if record.name == AUDIT_LOGGER:
            return True
        return record.levelno >= self.app_level


class _NetworkHandler(logging.Handler):
    def __init__(self, sender: Sender, name: str) -> None:
        super().__init__()
        self.sender = sender
        self.target = name
        self.failures = 0
        self._last_report = 0.0

    def frames(self, record: logging.LogRecord) -> list[bytes]:
        raise NotImplementedError

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.sender.send(self.frames(record))
        except Exception as exc:
            self.failures += 1
            self._report(exc)

    def _report(self, exc: Exception) -> None:
        # У stdout контейнера, не через logging (щоб не зациклитись), і не частіше раз на хвилину.
        now = time.monotonic()
        if now - self._last_report >= _ERROR_REPORT_INTERVAL_SEC:
            self._last_report = now
            print(
                f'{{"level":"WARNING","logger":"{SHIP_LOGGER}",'
                f'"msg":"{self.target}: не вдалося відправити ({type(exc).__name__}); '
                f'відкинуто всього {self.failures}"}}',
                file=sys.stderr,
                flush=True,
            )

    def close(self) -> None:
        self.sender.close()
        super().close()


class GelfHandler(_NetworkHandler):
    def __init__(self, sender: Sender, *, protocol: str, source: str, process: str) -> None:
        super().__init__(sender, "GELF")
        self.protocol = protocol
        self.source = source
        self.process = process

    def frames(self, record: logging.LogRecord) -> list[bytes]:
        message = gelf_message(record, self.source, self.process)
        return gelf_tcp_frames(message) if self.protocol == "tcp" else gelf_udp_frames(message)


class SyslogHandler(_NetworkHandler):
    def __init__(
        self, sender: Sender, *, protocol: str, source: str, facility: str, process: str
    ) -> None:
        super().__init__(sender, "Syslog")
        self.protocol = protocol
        self.source = source
        self.facility = facility
        self.process = process

    def frames(self, record: logging.LogRecord) -> list[bytes]:
        message = syslog_message(
            record, source=self.source, facility=self.facility, process=self.process
        )
        return syslog_frames(message, self.protocol)


SenderFactory = Callable[[str, str, int], Sender]


def build_handlers(
    cfg: LoggingConfig, process: str, sender_factory: SenderFactory = make_sender
) -> list[_NetworkHandler]:
    handlers: list[_NetworkHandler] = []
    if cfg.gelf_enabled:
        handlers.append(
            GelfHandler(
                sender_factory(cfg.gelf_protocol, cfg.gelf_host, cfg.gelf_port),
                protocol=cfg.gelf_protocol,
                source=cfg.source,
                process=process,
            )
        )
    if cfg.syslog_enabled:
        handlers.append(
            SyslogHandler(
                sender_factory(cfg.syslog_protocol, cfg.syslog_host, cfg.syslog_port),
                protocol=cfg.syslog_protocol,
                source=cfg.source,
                facility=cfg.syslog_facility,
                process=process,
            )
        )
    return handlers


@dataclass(frozen=True)
class TestResult:
    target: str
    ok: bool
    message: str


def send_test(
    cfg: LoggingConfig, process: str, sender_factory: SenderFactory = make_sender
) -> list[TestResult]:
    """Синхронно відправляє тестове повідомлення на кожен увімкнений сервер."""
    record = logging.LogRecord(
        "dbilling.test", logging.INFO, __file__, 0, "dBilling: тестове повідомлення", None, None
    )
    record.__dict__["ctx"] = {"test": True}
    results: list[TestResult] = []
    for handler in build_handlers(cfg, process, sender_factory):
        proto = handler.sender.__class__.__name__.removesuffix("Sender").upper()
        try:
            handler.sender.send(handler.frames(record))
        except Exception as exc:
            results.append(TestResult(handler.target, False, f"{type(exc).__name__}: {exc}"))
        else:
            note = " (UDP не підтверджує доставку — перевірте в Graylog)" if proto == "UDP" else ""
            results.append(TestResult(handler.target, True, f"відправлено{note}"))
        finally:
            handler.close()
    return results


class ExternalLogging:
    """Встановлюється один раз на процес; конфігурацію можна змінювати на льоту."""

    def __init__(self, process: str, sender_factory: SenderFactory = make_sender) -> None:
        self.process = process
        self._sender_factory = sender_factory
        self._queue: queue.Queue[logging.LogRecord] = queue.Queue(QUEUE_SIZE)
        self.queue_handler = ShipQueueHandler(self._queue)
        self._filter = ShipFilter(logging.WARNING)
        self.queue_handler.addFilter(self._filter)
        self._listener: QueueListener | None = None
        self._handlers: list[_NetworkHandler] = []
        self._applied_version: datetime | None = None
        self._applied_once = False
        self._lock = threading.Lock()
        self.config = LoggingConfig()

    def install(self, root: logging.Logger | None = None) -> None:
        (root or logging.getLogger()).addHandler(self.queue_handler)

    def apply(self, cfg: LoggingConfig) -> None:
        with self._lock:
            self._stop_listener()
            self._filter.app_level = logging.getLevelNamesMapping()[cfg.app_log_level]
            self._handlers = build_handlers(cfg, self.process, self._sender_factory)
            # Нікуди відправляти — записи навіть не ставляться в чергу.
            self._filter.enabled = bool(self._handlers)
            if self._handlers:
                self._listener = QueueListener(
                    self._queue, *self._handlers, respect_handler_level=False
                )
                self._listener.start()
            else:
                self._drain()
            self.config = cfg

    def refresh(self, session_factory: sessionmaker[Session]) -> bool:
        """Перечитує налаштування, якщо вони змінились. Повертає True, якщо застосовано."""
        with session_factory() as db:
            version = logging_version(db)
            if self._applied_once and version == self._applied_version:
                return False
            cfg, version = load_logging(db)
        self.apply(cfg)
        self._applied_version = version
        self._applied_once = True
        targets = [h.target for h in self._handlers] or ["вимкнено"]
        log.info("Зовнішнє логування: %s", ", ".join(targets))
        return True

    def flush(self, timeout: float = 5.0) -> None:
        """Чекає, поки черга спорожніє (для тестів і коректної зупинки)."""
        deadline = time.monotonic() + timeout
        while not self._queue.empty() and time.monotonic() < deadline:
            time.sleep(0.01)

    def shutdown(self) -> None:
        with self._lock:
            self._stop_listener()

    def _stop_listener(self) -> None:
        if self._listener is not None:
            self._listener.stop()  # дочікується відправки вже поставлених у чергу записів
            self._listener = None
        for handler in self._handlers:
            handler.close()
        self._handlers = []

    def _drain(self) -> None:
        try:
            while True:
                self._queue.get_nowait()
        except queue.Empty:
            pass


def start_refresher(
    shipper: ExternalLogging,
    session_factory: sessionmaker[Session],
    stop: threading.Event,
    interval: float = REFRESH_INTERVAL_SEC,
) -> threading.Thread:
    def run() -> None:
        while not stop.is_set():
            try:
                shipper.refresh(session_factory)
            except Exception:
                log.exception("Не вдалося перечитати налаштування логування")
            stop.wait(interval)

    thread = threading.Thread(target=run, name="logship-refresh", daemon=True)
    thread.start()
    return thread
