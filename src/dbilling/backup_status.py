"""Стан резервних копій для сторінки «Стан».

Контейнер backup пише дампи dbilling-*.dump і файл .status (key=value, без секретів)
у каталог, який змонтовано в app лише для читання. Тут лише читання цих даних.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

BackupState = Literal["ok", "stale", "error", "none", "unavailable"]


@dataclass(frozen=True)
class BackupStatus:
    state: BackupState
    last_file: str | None = None
    last_time: datetime | None = None
    last_size: int | None = None
    count: int = 0
    message: str | None = None  # текст помилки останньої спроби


def _read_status_file(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    values: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip()
    return values


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def read_backup_status(
    directory: str | Path, stale_after: timedelta, now: datetime | None = None
) -> BackupStatus:
    now = now or datetime.now(UTC)
    root = Path(directory)
    if not root.is_dir():
        return BackupStatus("unavailable")
    dumps: list[tuple[datetime, Path, int]] = []
    try:
        for path in root.glob("dbilling-*.dump"):
            stat = path.stat()
            dumps.append((datetime.fromtimestamp(stat.st_mtime, UTC), path, stat.st_size))
    except OSError:
        return BackupStatus("unavailable")
    dumps.sort(reverse=True)
    status = _read_status_file(root / ".status")
    failed_at = _parse_time(status.get("time")) if status.get("result") == "error" else None

    latest = dumps[0] if dumps else None

    def result(state: BackupState, message: str | None = None) -> BackupStatus:
        if latest is None:
            return BackupStatus(state, message=message)
        when, path, size = latest
        return BackupStatus(state, path.name, when, size, len(dumps), message)

    # Помилка важлива, лише якщо після неї не було вдалої копії.
    if failed_at is not None and (latest is None or failed_at > latest[0]):
        return result("error", status.get("message") or "невідома помилка")
    if latest is None:
        return result("none")
    if now - latest[0] > stale_after:
        return result("stale")
    return result("ok")


def human_size(size: int | None) -> str:
    if size is None:
        return ""
    value = float(size)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if value < 1024 or unit == "ГБ":
            return f"{value:.0f} {unit}" if unit == "Б" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} Б"
