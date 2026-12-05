"""Невідповідності: lease на роутерах без хоста в dBilling (перегляд — усім, дії — адмінам)."""

from urllib.parse import urlencode

from fastapi import APIRouter, Query, Request
from fastapi.responses import RedirectResponse
from starlette.responses import Response

from dbilling.catalog.common import ValidationFailed
from dbilling.hosts import mismatch
from dbilling.web.deps import (
    AdminDep,
    ClientFactoryDep,
    DbDep,
    SecretBoxDep,
    UserDep,
    actor_of,
    form_dict,
    verify_csrf,
)
from dbilling.web.templating import render

router = APIRouter(prefix="/mismatches")


def import_link(m: mismatch.Mismatch) -> str:
    """Форма нового хоста з даними lease і примусовим перезаписом чужих записів."""
    params = {"mac": m.mac, "ip": m.ip, "force_overwrite": "1"}
    if m.dhcp_server_id:
        params["dhcp_server_id"] = str(m.dhcp_server_id)
    if name := mismatch.suggest_hostname(m.hostname):
        params["hostname"] = name
    if m.no_internet:
        params["no_internet"] = "1"
    return "/hosts/new?" + urlencode(params)


def _page(
    request: Request,
    db: DbDep,
    box: SecretBoxDep,
    factory: ClientFactoryDep,
    *,
    messages: list[str] | None = None,
    errors: list[str] | None = None,
    status: int = 200,
) -> Response:
    report = mismatch.find(db, box, factory)
    return render(
        request,
        "mismatches.html",
        {
            "report": report,
            "import_link": import_link,
            "many_routers": len({m.router_id for m in report.items}) > 1,
            "messages": messages or [],
            "errors": errors or [],
        },
        status_code=status,
    )


@router.get("")
def mismatches_page(
    request: Request,
    db: DbDep,
    user: UserDep,
    box: SecretBoxDep,
    factory: ClientFactoryDep,
    removed: str = "",
    n: int = 0,
    s: list[str] = Query(default_factory=list),  # noqa: B008
) -> Response:
    messages = []
    if removed:
        messages.append(f"{removed}: з роутера прибрано записів — {n}.")
        messages.extend(f"Не прибрано: {text}." for text in s)
    return _page(request, db, box, factory, messages=messages)


@router.post("/delete")
async def mismatch_delete(
    request: Request, db: DbDep, user: AdminDep, box: SecretBoxDep, factory: ClientFactoryDep
) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    try:
        result = mismatch.delete(
            db, actor_of(request, user), box, factory, int(data.get("router_id") or 0),
            str(data.get("ip", "")), str(data.get("mac", "")), str(data.get("server", "")),
        )  # fmt: skip
    except ValidationFailed as exc:
        db.rollback()
        return _page(request, db, box, factory, errors=exc.errors, status=400)
    if result.errors:
        return _page(request, db, box, factory, errors=result.errors, status=400)
    removed = sum(1 for o in result.ops if o.action == "remove" and o.done)
    label = f"{data.get('ip', '')} {data.get('mac', '')}".strip()
    query = urlencode(
        [("removed", label), ("n", str(removed)), *(("s", t) for t in result.skipped)]
    )
    return RedirectResponse(f"/mismatches?{query}", status_code=303)
