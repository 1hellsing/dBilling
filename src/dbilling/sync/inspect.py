"""Фактичні записи на роутері, пов'язані з хостом (для картки хоста; лише читання)."""

from dataclasses import dataclass

from dbilling.routeros.client import RouterOsClient
from dbilling.sync import ros

_FIELDS = {
    ros.LEASE: ("address", "mac-address", "server", "status", "last-seen", "host-name",
                "agent-remote-id", "agent-circuit-id"),
    ros.ARP: ("address", "mac-address", "interface", "complete"),
    ros.ADDRESS_LIST: ("list", "address"),
    ros.SIMPLE_QUEUE: ("name", "target", "max-limit", "limit-at"),
    ros.MANGLE: ("chain", "action", "src-address", "dst-address-list", "new-routing-mark"),
}  # fmt: skip


@dataclass(frozen=True)
class RouterRecord:
    label: str
    ours: bool  # створено dBilling для цього хоста
    foreign: bool  # створено не dBilling (і не динамічний) — синхронізація його не чіпає
    dynamic: bool
    disabled: bool
    fields: list[tuple[str, str]]
    comment: str


def host_records(
    client: RouterOsClient, host_id: int, ip: str, mac: str, allow_list: str
) -> list[RouterRecord]:
    records: list[RouterRecord] = []
    mac = mac.upper()
    for path, fields in _FIELDS.items():
        # Список адрес може бути великим — фільтр на боці роутера.
        query = f"{path}?address={ip}" if path == ros.ADDRESS_LIST else path
        for item in client.get_list(query):
            tag = ros.owned_tag(path, item, allow_list)
            ours = tag is not None and tag.owner == ros.Owner("host", host_id)
            related = (
                ours
                or ros.normalize("address", item.get("address")) == ip
                or str(item.get("mac-address", "")).upper() == mac
                or ip in ros.normalize("target", item.get("target")).split(",")
                or ros.normalize("src-address", item.get("src-address")) == ip
            )
            if not related:
                continue
            dynamic = ros.is_dynamic(item)
            records.append(
                RouterRecord(
                    label=ros.LABELS[path],
                    ours=ours,
                    foreign=tag is None and not dynamic,
                    dynamic=dynamic,
                    disabled=ros.normalize("disabled", item.get("disabled")),
                    fields=[(f, str(item[f])) for f in fields if item.get(f) not in (None, "")],
                    comment=str(item.get("comment", "") or ""),
                )
            )
    return records
