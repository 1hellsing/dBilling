"""Мережеві відправники UDP/TCP.

Помилки мережі кидаються як OSError — рішення (відкинути повідомлення) приймає обробник.
TCP після обриву перепідключається не частіше, ніж раз на RECONNECT_BACKOFF_SEC,
щоб недоступний Graylog не гальмував відправку.
"""

import socket
import threading
import time
from typing import Any, Protocol

CONNECT_TIMEOUT_SEC = 3.0
RECONNECT_BACKOFF_SEC = 5.0


class Sender(Protocol):
    def send(self, frames: list[bytes]) -> None: ...

    def close(self) -> None: ...


class UdpSender:
    def __init__(self, host: str, port: int) -> None:
        self._addr = (host, port)
        self._sock: socket.socket | None = None
        self._resolved: Any = None
        self._lock = threading.Lock()

    def send(self, frames: list[bytes]) -> None:
        with self._lock:
            if self._sock is None:
                info = socket.getaddrinfo(*self._addr, type=socket.SOCK_DGRAM)[0]
                self._sock = socket.socket(info[0], socket.SOCK_DGRAM)
                self._resolved = info[4]
            for frame in frames:
                self._sock.sendto(frame, self._resolved)

    def close(self) -> None:
        with self._lock:
            if self._sock is not None:
                self._sock.close()
                self._sock = None


class TcpSender:
    def __init__(self, host: str, port: int, timeout: float = CONNECT_TIMEOUT_SEC) -> None:
        self._addr = (host, port)
        self._timeout = timeout
        self._sock: socket.socket | None = None
        self._next_attempt = 0.0
        self._lock = threading.Lock()

    def _connect(self) -> socket.socket:
        now = time.monotonic()
        if now < self._next_attempt:
            raise ConnectionError("TCP: очікування перед повторним підключенням")
        try:
            sock = socket.create_connection(self._addr, timeout=self._timeout)
        except OSError:
            self._next_attempt = now + RECONNECT_BACKOFF_SEC
            raise
        sock.settimeout(self._timeout)
        return sock

    def send(self, frames: list[bytes]) -> None:
        with self._lock:
            if self._sock is None:
                self._sock = self._connect()
            try:
                for frame in frames:
                    self._sock.sendall(frame)
            except OSError:
                self._sock.close()
                self._sock = None
                self._next_attempt = time.monotonic() + RECONNECT_BACKOFF_SEC
                raise

    def close(self) -> None:
        with self._lock:
            if self._sock is not None:
                self._sock.close()
                self._sock = None


def make_sender(protocol: str, host: str, port: int) -> Sender:
    if protocol == "tcp":
        return TcpSender(host, port)
    return UdpSender(host, port)
