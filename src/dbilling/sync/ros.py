"""Об'єкти RouterOS, якими керує dBilling: шляхи, comment/імена, порівняння значень.

Своїми вважаються лише об'єкти з comment `dbl:<host_id>:<hostname>[:isp]` або
`dbl:t<tariff_id>:<назва>:<down|up>`, а також queue type з ім'ям `dbl-t<id>-<down|up>`
(у queue type немає comment). Усе інше dBilling не змінює й не видаляє, зокрема
правило-якір (`dbl:anchor`) і список внутрішніх мереж.
"""

import re
from dataclasses import dataclass
from typing import Any

LEASE = "/ip/dhcp-server/lease"
ARP = "/ip/arp"
ADDRESS_LIST = "/ip/firewall/address-list"
SIMPLE_QUEUE = "/queue/simple"
MANGLE = "/ip/firewall/mangle"
QUEUE_TYPE = "/queue/type"
QUEUE_TREE = "/queue/tree"

PATHS = (LEASE, ARP, ADDRESS_LIST, SIMPLE_QUEUE, MANGLE, QUEUE_TYPE, QUEUE_TREE)

LABELS = {
    LEASE: "DHCP lease",
    ARP: "ARP",
    ADDRESS_LIST: "address-list",
    SIMPLE_QUEUE: "simple queue",
    MANGLE: "mangle",
    QUEUE_TYPE: "queue type",
    QUEUE_TREE: "queue tree",
}

# Видалення — від залежних до незалежних, додавання — навпаки
# (queue tree посилається на queue type).
REMOVE_ORDER = (QUEUE_TREE, MANGLE, SIMPLE_QUEUE, ADDRESS_LIST, ARP, LEASE, QUEUE_TYPE)
ADD_ORDER = (QUEUE_TYPE, QUEUE_TREE, LEASE, ARP, ADDRESS_LIST, SIMPLE_QUEUE, MANGLE)

_HOST_COMMENT = re.compile(r"^dbl:(\d+):([A-Za-z0-9._\-]*)(:isp)?$")
_TARIFF_COMMENT = re.compile(r"^dbl:t(\d+):(.*):(down|up)$", re.DOTALL)
_TARIFF_NAME = re.compile(r"^dbl-t(\d+)-(down|up)$")


def host_comment(host_id: int, hostname: str) -> str:
    return f"dbl:{host_id}:{hostname}"


def isp_comment(host_id: int, hostname: str) -> str:
    return f"dbl:{host_id}:{hostname}:isp"


def host_queue_name(host_id: int, hostname: str) -> str:
    return f"dbl-{host_id}-{hostname}"


def tariff_comment(tariff_id: int, name: str, direction: str) -> str:
    return f"dbl:t{tariff_id}:{name}:{direction}"


def tariff_object_name(tariff_id: int, direction: str) -> str:
    return f"dbl-t{tariff_id}-{direction}"


@dataclass(frozen=True)
class Owner:
    """Кому належить об'єкт: хосту чи профілю швидкості."""

    kind: str  # host | tariff
    id: int

    def __str__(self) -> str:
        return f"{self.kind}#{self.id}"


@dataclass(frozen=True)
class OwnedTag:
    owner: Owner
    role: str  # lease, arp, allow, noinet, pcq, queue, isp, down, up, ...
    label: str  # hostname / назва профілю з comment


def is_dynamic(item: dict[str, Any]) -> bool:
    return str(item.get("dynamic", "")).lower() in ("true", "yes")


def owned_tag(
    path: str, item: dict[str, Any], allow_list: str, no_internet_list: str = ""
) -> OwnedTag | None:
    """Чи наш це об'єкт і яку роль він виконує."""
    if is_dynamic(item):
        return None
    if path == QUEUE_TYPE:
        m = _TARIFF_NAME.match(str(item.get("name", "")))
        return OwnedTag(Owner("tariff", int(m[1])), m[2], "") if m else None
    comment = str(item.get("comment", "") or "")
    if m := _HOST_COMMENT.match(comment):
        owner = Owner("host", int(m[1]))
        is_isp = bool(m[3])
        if path == MANGLE:
            role = "isp" if is_isp else "unexpected"
        elif is_isp:
            role = "unexpected"
        elif path == ADDRESS_LIST:
            listed = item.get("list")
            if listed == allow_list:
                role = "allow"
            elif no_internet_list and listed == no_internet_list:
                role = "noinet"
            else:
                role = "pcq"
        else:
            role = {LEASE: "lease", ARP: "arp", SIMPLE_QUEUE: "queue"}.get(path, "unexpected")
        return OwnedTag(owner, role, m[2])
    if (m := _TARIFF_COMMENT.match(comment)) and path in (MANGLE, QUEUE_TREE):
        return OwnedTag(Owner("tariff", int(m[1])), m[3], m[2])
    return None


# --- Порівняння значень ---
# RouterOS повертає значення інакше, ніж їх записали: "100M" → "100000000",
# "8s" → "8s" чи "00:00:08", "1.2.3.4/32" → "1.2.3.4". Порівнюються нормалізовані.

_RATE_FIELDS = frozenset(
    {
        "max-limit",
        "limit-at",
        "burst-limit",
        "burst-threshold",
        "pcq-rate",
        "pcq-burst-rate",
        "pcq-burst-threshold",
    }
)
_TIME_FIELDS = frozenset({"burst-time", "pcq-burst-time"})
_BOOL_FIELDS = frozenset({"disabled", "passthrough"})
_ADDRESS_FIELDS = frozenset({"address", "target", "src-address", "dst-address"})

_RATE = re.compile(r"^(\d+(?:\.\d+)?)([kKMG]?)$")
_RATE_MULT = {"": 1, "k": 1_000, "K": 1_000, "M": 1_000_000, "G": 1_000_000_000}
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|w|d|h|m|s)")
_DURATION_SEC = {"w": 604800.0, "d": 86400.0, "h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}


def _rate(text: str) -> int | str:
    m = _RATE.match(text.strip())
    if not m:
        return text
    return round(float(m[1]) * _RATE_MULT[m[2]])


def _duration(text: str) -> float | str:
    text = text.strip()
    if not text:
        return 0.0
    if ":" in text:
        try:
            numbers = [float(p) for p in text.split(":")]
        except ValueError:
            return text
        total = 0.0
        for p in numbers:
            total = total * 60 + p
        return total
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    parts = _DURATION_PART.findall(text)
    if not parts or "".join(n + u for n, u in parts) != text:
        return text
    return sum(float(n) * _DURATION_SEC[u] for n, u in parts)


def _pair(value: str, parse: Any) -> tuple[Any, ...]:
    items = tuple(parse(p) for p in value.split("/")) if value else ()
    # "0/0", "0" і відсутнє значення — одне й те саме.
    return () if all(i == 0 for i in items) else items


def duration_seconds(text: str) -> float | None:
    """Тривалість RouterOS ("18h2m6s", "00:01:05") у секундах; None — не тривалість ("never")."""
    value = _duration(text) if text.strip() else None
    return value if isinstance(value, float) else None


def normalize(field: str, value: Any) -> Any:
    text = "" if value is None else str(value).strip()
    if field in _BOOL_FIELDS:
        return text.lower() in ("true", "yes")
    if field in _RATE_FIELDS:
        return _pair(text, _rate)
    if field in _TIME_FIELDS:
        return _pair(text, _duration)
    if field in _ADDRESS_FIELDS:
        return ",".join(p.strip().removesuffix("/32") for p in text.split(",") if p.strip())
    if field == "mac-address":
        return text.upper()
    return text


def differs(field: str, desired: str, actual: Any) -> bool:
    return bool(normalize(field, desired) != normalize(field, actual))
