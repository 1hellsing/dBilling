"""Бажаний стан роутера з БД і план змін (без мережі й БД — лише обчислення)."""

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from dbilling.sync import ros
from dbilling.sync.ros import Owner

# --- Дані з БД, потрібні для синхронізації ---


@dataclass(frozen=True)
class RouterSpec:
    id: int
    name: str
    queue_mode: str  # simple | pcq
    allow_list: str
    internal_list: str
    anchor_comment: str
    no_internet_list: str = "NO-INTERNET-ACCESS"


@dataclass(frozen=True)
class TariffSpec:
    id: int
    name: str
    rate_down: int
    rate_up: int
    limit_at_down: int = 0
    limit_at_up: int = 0
    burst_limit_down: int = 0
    burst_limit_up: int = 0
    burst_threshold_down: int = 0
    burst_threshold_up: int = 0
    burst_time_sec: int = 0
    priority: int = 8
    list_name: str = ""
    total_limit_down: int = 0
    total_limit_up: int = 0


@dataclass(frozen=True)
class HostSpec:
    id: int
    hostname: str
    router_id: int
    ip: str
    mac: str
    enabled: bool
    archived: bool
    server: str  # ім'я DHCP-сервера на роутері
    interface: str
    tariff_id: int | None
    routing_table: str | None
    no_internet: bool = False  # лише локальна мережа: без черги й ISP, у списку заборони
    force_overwrite: bool = False  # перейняти / прибрати чужі записи з IP чи MAC хоста
    sync_status: str = "pending"
    sync_rev: int = 0
    sync_error: str | None = None


# --- План ---


@dataclass
class Op:
    action: str  # add | set | remove | move | conntrack
    path: str
    owner: Owner
    owner_label: str
    ros_id: str | None = None
    values: dict[str, str] = field(default_factory=dict)  # бажані значення
    before: dict[str, Any] = field(default_factory=dict)  # фактичні до зміни
    note: str = ""
    error: str | None = None
    done: bool = False
    actual: dict[str, Any] = field(default_factory=dict, repr=False)  # увесь об'єкт до зміни
    duplicate: bool = False  # зайва копія: такий самий об'єкт власника лишається

    def to_log(self) -> dict[str, Any]:
        data: dict[str, Any] = {"op": self.action, "path": self.path}
        if self.ros_id:
            data["id"] = self.ros_id
        if self.before:
            data["before"] = self.before
        if self.values:
            data["values"] = self.values
        if self.note:
            data["note"] = self.note
        if self.error:
            data["error"] = self.error
        return data


@dataclass
class Plan:
    ops: list[Op]
    owner_errors: dict[Owner, list[str]]
    router_errors: list[str]
    anchor_present: bool
    forced: set[Owner] = field(default_factory=set)  # хости, де виконано примусовий перезапис

    def add_error(self, owner: Owner, message: str) -> None:
        self.owner_errors.setdefault(owner, []).append(message)


@dataclass(frozen=True)
class _Desired:
    path: str
    owner: Owner
    role: str
    label: str
    fields: dict[str, str]


NOTE_FORCED = "чужий запис — примусовий перезапис"


def _pair(a: int, b: int) -> str:
    return f"{a}/{b}"


def _host_objects(
    r: RouterSpec, h: HostSpec, t: TariffSpec | None, errors: list[str]
) -> list[_Desired]:
    owner = Owner("host", h.id)
    comment = ros.host_comment(h.id, h.hostname)
    objs = [
        _Desired(ros.LEASE, owner, "lease", h.hostname, {
            "address": h.ip, "mac-address": h.mac, "server": h.server,
            "comment": comment, "disabled": "false",
        }),
    ]  # fmt: skip
    if not h.no_internet:
        objs.append(_Desired(ros.ADDRESS_LIST, owner, "allow", h.hostname, {
            "list": r.allow_list, "address": h.ip, "comment": comment,
            "disabled": "false" if h.enabled else "true",
        }))  # fmt: skip
    if h.interface:
        objs.append(_Desired(ros.ARP, owner, "arp", h.hostname, {
            "address": h.ip, "mac-address": h.mac, "interface": h.interface,
            "comment": comment, "disabled": "false",
        }))  # fmt: skip
    else:
        errors.append(f"у DHCP-сервера «{h.server}» не задано інтерфейс — ARP не створюється")
    if h.no_internet or t is None:
        # Без виходу в інтернет: не в списку доступу, без черги швидкості й маршруту ISP;
        # лише в списку заборони інтернету (для правил firewall роутера).
        objs.append(_Desired(ros.ADDRESS_LIST, owner, "noinet", h.hostname, {
            "list": r.no_internet_list, "address": h.ip, "comment": comment,
            "disabled": "false",
        }))  # fmt: skip
        return objs
    if r.queue_mode == "pcq":
        if t.list_name in (r.allow_list, r.internal_list, r.no_internet_list):
            errors.append(f"address-list профілю «{t.name}» збігається зі службовим списком")
        else:
            objs.append(_Desired(ros.ADDRESS_LIST, owner, "pcq", h.hostname, {
                "list": t.list_name, "address": h.ip, "comment": comment, "disabled": "false",
            }))  # fmt: skip
    else:
        p = t.priority
        objs.append(_Desired(ros.SIMPLE_QUEUE, owner, "queue", h.hostname, {
            "name": ros.host_queue_name(h.id, h.hostname),
            "target": f"{h.ip}/32",
            # У simple queue спершу upload (від користувача), потім download.
            "max-limit": _pair(t.rate_up, t.rate_down),
            "limit-at": _pair(t.limit_at_up, t.limit_at_down),
            "burst-limit": _pair(t.burst_limit_up, t.burst_limit_down),
            "burst-threshold": _pair(t.burst_threshold_up, t.burst_threshold_down),
            "burst-time": f"{t.burst_time_sec}s/{t.burst_time_sec}s",
            "priority": f"{p}/{p}",
            "comment": comment,
            "disabled": "false",
        }))  # fmt: skip
    if h.routing_table:
        objs.append(_Desired(ros.MANGLE, owner, "isp", h.hostname, {
            "chain": "prerouting",
            "action": "mark-routing",
            "src-address": h.ip,
            "dst-address-list": f"!{r.internal_list}",
            "new-routing-mark": h.routing_table,
            "passthrough": "true",
            "comment": ros.isp_comment(h.id, h.hostname),
            "disabled": "false",
        }))  # fmt: skip
    return objs


def _tariff_objects(r: RouterSpec, t: TariffSpec) -> list[_Desired]:
    owner = Owner("tariff", t.id)
    objs: list[_Desired] = []
    for d in ("down", "up"):
        name = ros.tariff_object_name(t.id, d)
        rate = t.rate_down if d == "down" else t.rate_up
        burst = t.burst_limit_down if d == "down" else t.burst_limit_up
        threshold = t.burst_threshold_down if d == "down" else t.burst_threshold_up
        total = t.total_limit_down if d == "down" else t.total_limit_up
        users = f"!{r.internal_list}"
        qtype = {
            "name": name,
            "kind": "pcq",
            "pcq-rate": str(rate),
            "pcq-classifier": "dst-address" if d == "down" else "src-address",
            "pcq-burst-rate": str(burst),
            "pcq-burst-threshold": str(threshold),
        }
        if burst:
            # Без burst час не задається — лишається типове значення RouterOS.
            qtype["pcq-burst-time"] = f"{t.burst_time_sec}s"
        objs.append(_Desired(ros.QUEUE_TYPE, owner, d, t.name, qtype))
        objs.append(_Desired(ros.MANGLE, owner, d, t.name, {
            "chain": "forward", "action": "mark-packet", "new-packet-mark": name,
            "passthrough": "true",
            "dst-address-list": t.list_name if d == "down" else users,
            "src-address-list": users if d == "down" else t.list_name,
            "comment": ros.tariff_comment(t.id, t.name, d), "disabled": "false",
        }))  # fmt: skip
        objs.append(_Desired(ros.QUEUE_TREE, owner, d, t.name, {
            "name": name, "parent": "global", "packet-mark": name, "queue": name,
            "max-limit": str(total), "priority": str(t.priority),
            "comment": ros.tariff_comment(t.id, t.name, d), "disabled": "false",
        }))  # fmt: skip
    return objs


def _describe(path: str, item: dict[str, Any]) -> str:
    parts = [ros.LABELS[path]]
    for key in ("list", "address", "target", "mac-address", "server", "interface", "comment"):
        if item.get(key):
            parts.append(f"{key}={item[key]}")
    return " ".join(parts)


_Found = list[tuple[str, dict[str, Any]]]


def _foreign(
    r: RouterSpec, h: HostSpec, state: dict[str, list[dict[str, Any]]], tariff_lists: set[str]
) -> _Found:
    """Чужі (не dBilling) статичні записи з IP чи MAC хоста.

    Звичайно це конфлікт: dBilling їх не чіпає. Для примусового перезапису пошук ширший —
    ще й ARP з тим самим MAC, черги за будь-якого режиму і списки профілів швидкості.
    Список внутрішніх мереж і правила mangle не розглядаються ніколи.
    """
    force = h.force_overwrite
    found: _Found = []
    mac = h.mac.upper()

    def candidates(path: str) -> list[dict[str, Any]]:
        return [
            i for i in state.get(path, [])
            if not ros.is_dynamic(i)
            and ros.owned_tag(path, i, r.allow_list, r.no_internet_list) is None
        ]  # fmt: skip

    for item in candidates(ros.LEASE):
        same_mac = str(item.get("mac-address", "")).upper() == mac
        same_ip = item.get("address") == h.ip and item.get("server") == h.server
        if same_mac or same_ip:
            found.append((ros.LEASE, item))
    for item in candidates(ros.ARP):
        same_mac = force and str(item.get("mac-address", "")).upper() == mac
        if item.get("address") == h.ip or same_mac:
            found.append((ros.ARP, item))
    lists = {r.allow_list, r.no_internet_list} if h.no_internet or force else {r.allow_list}
    if force:
        lists |= tariff_lists
    lists.discard(r.internal_list)
    for item in candidates(ros.ADDRESS_LIST):
        if item.get("list") in lists and ros.normalize("address", item.get("address")) == h.ip:
            found.append((ros.ADDRESS_LIST, item))
    if force or (r.queue_mode == "simple" and not h.no_internet):
        for item in candidates(ros.SIMPLE_QUEUE):
            if h.ip in ros.normalize("target", item.get("target")).split(","):
                found.append((ros.SIMPLE_QUEUE, item))
    return found


def _takeover_role(r: RouterSpec, path: str, item: dict[str, Any]) -> str:
    """Роль, у якій чужий запис переходить до хоста.

    Записи address-list переймаються (змінюються на місці — доступ не переривається),
    решта видаляється й створюється наново: у них можуть бути чужі параметри
    (rate-limit у lease, parent у черги тощо).
    """
    if path != ros.ADDRESS_LIST:
        return "foreign"
    listed = item.get("list")
    if listed == r.allow_list:
        return "allow"
    if listed == r.no_internet_list:
        return "noinet"
    return "pcq"


def _shared_queue(path: str, item: dict[str, Any]) -> bool:
    return path == ros.SIMPLE_QUEUE and "," in ros.normalize("target", item.get("target"))


def _fields_differ(desired: dict[str, str], actual: dict[str, Any]) -> dict[str, str]:
    return {k: v for k, v in desired.items() if ros.differs(k, v, actual.get(k))}


def make_plan(
    r: RouterSpec,
    hosts: dict[int, HostSpec],
    tariffs: dict[int, TariffSpec],
    state: dict[str, list[dict[str, Any]]],
) -> Plan:
    """Що змінити на роутері, щоб він відповідав БД.

    hosts — усі хости (з усіх роутерів): потрібні, щоб відрізнити об'єкти хоста,
    який переїхав на інший роутер чи в архів, від чужого сміття.
    """
    plan = Plan(ops=[], owner_errors={}, router_errors=[], anchor_present=False)
    labels: dict[Owner, str] = {}
    desired: dict[tuple[str, Owner, str], _Desired] = {}
    skip: set[Owner] = set()  # власники, чиї об'єкти не чіпаємо (конфлікт)
    used_tariffs: set[int] = set()
    tariff_lists = {t.list_name for t in tariffs.values() if t.list_name}
    if r.queue_mode != "pcq":
        tariff_lists = set()
    taken: list[tuple[tuple[str, Owner, str], dict[str, Any]]] = []  # чужі → до хоста
    claimed: set[tuple[str, str]] = set()  # (path, .id) чужих, уже взятих іншим хостом

    for h in sorted(hosts.values(), key=lambda x: x.id):
        owner = Owner("host", h.id)
        labels[owner] = h.hostname
        if h.router_id != r.id or h.archived:
            continue
        t = None if h.no_internet or h.tariff_id is None else tariffs.get(h.tariff_id)
        if t is None and not h.no_internet:
            plan.add_error(owner, "профіль швидкості не знайдено")
            skip.add(owner)
            continue
        found = _foreign(r, h, state, tariff_lists)
        if found and not h.force_overwrite:
            plan.add_error(
                owner,
                "на роутері є записи, створені не dBilling, з IP чи MAC цього хоста: "
                + "; ".join(_describe(p, i) for p, i in found)
                + ". dBilling їх не змінює — видаліть їх вручну, змініть IP/MAC хоста "
                "або виконайте примусовий перезапис.",
            )
            skip.add(owner)
            continue
        shared = [_describe(p, i) for p, i in found if _shared_queue(p, i)]
        if shared:
            plan.add_error(
                owner,
                "примусовий перезапис неможливий: черга обмежує й інші адреси — "
                + "; ".join(shared)
                + ". Приберіть з неї IP хоста вручну.",
            )
            skip.add(owner)
            continue
        if h.force_overwrite:
            plan.forced.add(owner)
            for p, item in found:
                ref = (p, str(item.get(".id")))
                if ref not in claimed:
                    claimed.add(ref)
                    taken.append(((p, owner, _takeover_role(r, p, item)), item))
        errors: list[str] = []
        for d in _host_objects(r, h, t, errors):
            desired[(d.path, d.owner, d.role)] = d
        for e in errors:
            plan.add_error(owner, e)
        if t is not None:
            used_tariffs.add(t.id)

    if r.queue_mode == "pcq":
        for tid in sorted(used_tariffs):
            t = tariffs[tid]
            labels[Owner("tariff", tid)] = t.name
            for d in _tariff_objects(r, t):
                desired[(d.path, d.owner, d.role)] = d

    # Фактичні наші об'єкти.
    actual: dict[tuple[str, Owner, str], list[dict[str, Any]]] = defaultdict(list)
    for path in ros.PATHS:
        for item in state.get(path, []):
            tag = ros.owned_tag(path, item, r.allow_list, r.no_internet_list)
            if tag is None:
                continue
            labels.setdefault(tag.owner, tag.label)
            actual[(path, tag.owner, tag.role)].append(item)
    # Чужі записи — після своїх: якщо свій уже є, чужий стає зайвою копією.
    for key, item in taken:
        actual[key].append(item)
    foreign_ids = {(p, str(i.get(".id"))) for (p, _o, _r), i in taken}

    def note(path: str, item: dict[str, Any]) -> str:
        return NOTE_FORCED if (path, str(item.get(".id"))) in foreign_ids else ""

    plan.anchor_present = any(
        str(i.get("comment", "")) == r.anchor_comment for i in state.get(ros.MANGLE, [])
    )

    removes: list[Op] = []
    sets: list[Op] = []
    adds: list[Op] = []
    for key, items in actual.items():
        path, owner, _role = key
        if owner in skip:
            continue
        keep = 1 if key in desired else 0
        for item in items[keep:]:
            removes.append(Op("remove", path, owner, labels.get(owner, ""), ros_id=item.get(".id"),
                              before=dict(item), actual=dict(item), note=note(path, item),
                              duplicate=bool(keep)))  # fmt: skip
    for key, d in desired.items():
        items = actual.get(key, [])
        if items:
            item = items[0]
            changed = _fields_differ(d.fields, item)
            if changed:
                before = {k: item.get(k) for k in changed}
                sets.append(Op("set", d.path, d.owner, d.label, ros_id=item.get(".id"),
                               values=changed, before=before, actual=dict(item),
                               note=note(d.path, item)))  # fmt: skip
            continue
        if d.path == ros.MANGLE and not plan.anchor_present:
            plan.add_error(
                d.owner,
                f"у /ip firewall mangle немає правила-якоря з comment «{r.anchor_comment}»",
            )
            continue
        adds.extend(_dynamic_cleanup(d, state))
        adds.append(Op("add", d.path, d.owner, d.label, values=dict(d.fields)))

    if not plan.anchor_present and any(d.path == ros.MANGLE for d in desired.values()):
        plan.router_errors.append(
            f"у /ip firewall mangle немає правила-якоря з comment «{r.anchor_comment}»"
        )

    removes.sort(key=lambda o: ros.REMOVE_ORDER.index(o.path))
    # Динамічні записи прибираються перед додаванням статичних.
    adds.sort(key=lambda o: (o.action != "remove", ros.ADD_ORDER.index(o.path)))
    plan.ops = removes + sets + adds
    return plan


def _dynamic_cleanup(d: _Desired, state: dict[str, list[dict[str, Any]]]) -> list[Op]:
    """Динамічний lease чи ARP з тим самим IP/MAC заважає статичному — його прибираємо.

    Це не налаштування, а тимчасові записи: пристрій отримає адресу заново.
    """
    if d.path not in (ros.LEASE, ros.ARP):
        return []
    ops: list[Op] = []
    for item in state.get(d.path, []):
        if not ros.is_dynamic(item):
            continue
        same_ip = item.get("address") == d.fields["address"]
        same_mac = str(item.get("mac-address", "")).upper() == d.fields["mac-address"].upper()
        if d.path == ros.LEASE and item.get("server") != d.fields["server"]:
            continue
        if same_ip or (d.path == ros.LEASE and same_mac):
            ops.append(Op("remove", d.path, d.owner, d.label, ros_id=item.get(".id"),
                          before=dict(item), note="динамічний запис"))  # fmt: skip
    return ops


def conntrack_targets(
    ops: list[Op], allow_list: str, no_internet_list: str = ""
) -> list[tuple[Owner, str, str]]:
    """IP, яким щойно закрили доступ: їхні з'єднання треба скинути (owner, label, ip).

    Доступ закрито, якщо запис у списку доступу вимкнули або видалили, а інтернет —
    якщо IP додали до списку заборони інтернету.
    """
    result: list[tuple[Owner, str, str]] = []
    for op in ops:
        if op.path != ros.ADDRESS_LIST or op.error:
            continue
        if op.action == "add":
            if no_internet_list and op.values.get("list") == no_internet_list:
                result.append((op.owner, op.owner_label, op.values.get("address", "")))
            continue
        if op.action not in ("set", "remove") or op.duplicate:
            # Зайва копія: доступ лишається за основним записом.
            continue
        item = op.actual or op.before
        if item.get("list") != allow_list or ros.normalize("disabled", item.get("disabled")):
            continue
        closed = op.action == "remove" or ros.normalize("disabled", op.values.get("disabled"))
        if closed and item.get("address"):
            result.append((op.owner, op.owner_label, ros.normalize("address", item["address"])))
    return result
