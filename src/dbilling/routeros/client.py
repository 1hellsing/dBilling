"""Клієнт REST API RouterOS 7 (https://<роутер>/rest/...).

Кожен виклик — коротке HTTPS-з'єднання. Помилки зводяться до трьох типів:
RouterUnavailable (мережа, TLS, таймаут), RouterAuthError (401/403),
RouterApiError (RouterOS відповів помилкою).
"""

import ssl
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

DEFAULT_TIMEOUT_SEC = 10.0


class RouterError(Exception):
    pass


class RouterUnavailable(RouterError):
    pass


class RouterAuthError(RouterError):
    pass


class RouterApiError(RouterError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


@dataclass(frozen=True)
class RouterConnection:
    rest_url: str  # https://host[:port]
    username: str
    password: str
    verify_tls: bool = True
    ca_pem: str = ""
    timeout_sec: float = DEFAULT_TIMEOUT_SEC


def validate_rest_url(url: str) -> str:
    """Лише https://host[:port] без шляху. Повертає нормалізований URL."""
    parts = urlsplit(url.strip())
    if parts.scheme.lower() != "https":
        raise ValueError("адреса має починатися з https:// (REST API RouterOS лише по HTTPS)")
    if not parts.hostname:
        raise ValueError("не вказано адресу роутера")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ValueError("вкажіть лише https://адреса[:порт], без шляху")
    if parts.username or parts.password:
        raise ValueError("логін і пароль вказуються окремо, не в адресі")
    return f"https://{parts.netloc}"


def ssl_context(conn: RouterConnection) -> ssl.SSLContext | bool:
    if not conn.verify_tls:
        return False
    if conn.ca_pem.strip():
        return ssl.create_default_context(cadata=conn.ca_pem)
    return ssl.create_default_context()


def _error_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:300] or response.reason_phrase
    if isinstance(body, dict):
        parts = [str(body.get(k)) for k in ("message", "detail") if body.get(k)]
        if parts:
            return ": ".join(parts)
    return str(body)[:300]


class RouterOsClient:
    def __init__(self, conn: RouterConnection, transport: httpx.BaseTransport | None = None):
        self._conn = conn
        self._transport = transport

    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=f"{self._conn.rest_url}/rest",
            auth=(self._conn.username, self._conn.password),
            verify=ssl_context(self._conn),
            timeout=self._conn.timeout_sec,
            transport=self._transport,
            headers={"Accept": "application/json"},
        )

    def request(self, method: str, path: str, json: Any = None) -> Any:
        try:
            with self._client() as client:
                response = client.request(method, path, json=json)
        except httpx.TimeoutException as exc:
            raise RouterUnavailable(f"таймаут: {exc}") from exc
        except (httpx.TransportError, ssl.SSLError, OSError) as exc:
            raise RouterUnavailable(f"{type(exc).__name__}: {exc}") from exc
        if response.status_code in (401, 403):
            raise RouterAuthError("RouterOS відхилив логін або пароль (чи бракує прав)")
        if response.status_code >= 400:
            raise RouterApiError(response.status_code, _error_message(response))
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise RouterApiError(response.status_code, "відповідь не JSON") from exc

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def get_list(self, path: str) -> list[dict[str, Any]]:
        data = self.get(path)
        if not isinstance(data, list):
            raise RouterApiError(200, f"{path}: очікувався список")
        return [item for item in data if isinstance(item, dict)]
