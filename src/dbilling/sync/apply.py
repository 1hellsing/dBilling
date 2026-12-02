"""Виконання плану на роутері: читання стану, зміни, порядок mangle, скидання з'єднань."""

from typing import Any

from dbilling.routeros.client import RouterApiError, RouterError, RouterOsClient
from dbilling.sync import ros
from dbilling.sync.plan import Op, Plan, conntrack_targets
from dbilling.sync.ros import Owner

# Списки можуть бути великими (чужі блок-листи): беремо лише потрібні поля.
_PROPLISTS = {ros.ADDRESS_LIST: ".id,list,address,comment,disabled,dynamic"}


def read_state(client: RouterOsClient) -> dict[str, list[dict[str, Any]]]:
    state: dict[str, list[dict[str, Any]]] = {}
    for path in ros.PATHS:
        props = _PROPLISTS.get(path)
        state[path] = client.get_list(f"{path}?.proplist={props}" if props else path)
    return state


def execute(client: RouterOsClient, ops: list[Op]) -> None:
    """Застосовує операції по черзі.

    Помилка RouterOS в одній операції записується в неї і не зупиняє інші.
    Недоступність роутера чи відмова в доступі (RouterUnavailable, RouterAuthError)
    перериває синхронізацію — її буде повторено.
    """
    for op in ops:
        try:
            if op.action == "add":
                created = client.request("PUT", op.path, json=op.values)
                if isinstance(created, dict):
                    op.ros_id = created.get(".id")
            elif op.action == "set":
                client.request("PATCH", f"{op.path}/{op.ros_id}", json=op.values)
            elif op.action == "remove":
                client.request("DELETE", f"{op.path}/{op.ros_id}")
            op.done = True
        except RouterApiError as exc:
            op.error = str(exc)
        except RouterError as exc:
            op.error = str(exc)
            raise


def _sort_key(tag: ros.OwnedTag) -> tuple[int, int, int]:
    if tag.owner.kind == "tariff":
        return (0, tag.owner.id, 0 if tag.role == "down" else 1)
    return (1, tag.owner.id, 0)


def order_mangle(client: RouterOsClient, plan: Plan, allow_list: str, anchor: str) -> list[Op]:
    """Правила dBilling — суцільним блоком одразу після якоря: профілі, потім хости (за id).

    Переставляються лише ті правила, що стоять не на своєму місці.
    """
    if not plan.anchor_present:
        return []
    items = client.get_list(f"{ros.MANGLE}?.proplist=.id,comment,dynamic")
    ids = [str(i.get(".id")) for i in items]
    tags: dict[str, ros.OwnedTag] = {}
    anchor_id = None
    for item in items:
        rid = str(item.get(".id"))
        if anchor_id is None and str(item.get("comment", "")) == anchor:
            anchor_id = rid
        tag = ros.owned_tag(ros.MANGLE, item, allow_list)
        if tag is not None:
            tags[rid] = tag
    if anchor_id is None or not tags:
        return []
    wanted = sorted(tags, key=lambda rid: _sort_key(tags[rid]))
    wanted_set = set(wanted)
    anchor_pos = ids.index(anchor_id)
    # Перше «чуже» правило після якоря: блок має закінчуватися перед ним.
    follow = next((rid for rid in ids[anchor_pos + 1 :] if rid not in wanted_set), None)
    moves: list[Op] = []
    current = list(ids)
    for rid in reversed(wanted):
        target_pos = current.index(follow) if follow is not None else len(current)
        pos = current.index(rid)
        if pos + 1 == target_pos:
            follow = rid
            continue
        tag = tags[rid]
        op = Op("move", ros.MANGLE, tag.owner, tag.label, ros_id=rid,
                note=f"перед {follow}" if follow else "у кінець")  # fmt: skip
        body: dict[str, str] = {"numbers": rid}
        if follow is not None:
            body["destination"] = follow
        try:
            client.request("POST", f"{ros.MANGLE}/move", json=body)
            op.done = True
        except RouterApiError as exc:
            op.error = str(exc)
        moves.append(op)
        current.remove(rid)
        current.insert(current.index(follow) if follow is not None else len(current), rid)
        follow = rid
    return moves


def _ros_regex_ip(ip: str) -> str:
    # [.] замість \. — у рядках RouterOS зворотна коса риска є екрануванням.
    return "^" + ip.replace(".", "[.]") + "(:|\\$)"


def conntrack_script(ip: str) -> str:
    rx = _ros_regex_ip(ip)
    return f'/ip firewall connection remove [find where src-address~"{rx}" or dst-address~"{rx}"]'


def drop_connections(
    client: RouterOsClient, ops: list[Op], allow_list: str, no_internet_list: str = ""
) -> list[Op]:
    """Скидає відкриті з'єднання хостів, яким закрили доступ (помилка — не критична)."""
    result: list[Op] = []
    seen: set[str] = set()
    for owner, label, ip in conntrack_targets(ops, allow_list, no_internet_list):
        if not ip or ip in seen:
            continue
        seen.add(ip)
        op = Op(
            "conntrack", "/ip/firewall/connection", owner, label, note=f"скинути з'єднання {ip}"
        )
        try:
            client.request(
                "POST", "/execute", json={"script": conntrack_script(ip), "as-string": ""}
            )
            op.done = True
        except RouterApiError as exc:
            op.error = str(exc)
        result.append(op)
    return result


def owner_errors(ops: list[Op]) -> dict[Owner, list[str]]:
    errors: dict[Owner, list[str]] = {}
    for op in ops:
        # Невдале скидання з'єднань не робить хост несинхронізованим.
        if op.error and op.action != "conntrack":
            what = ros.LABELS.get(op.path, op.path)
            errors.setdefault(op.owner, []).append(f"{what} ({op.action}): {op.error}")
    return errors
