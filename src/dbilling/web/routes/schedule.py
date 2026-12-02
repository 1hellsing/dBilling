"""Заплановані дії: загальний список (усім) і скасування (адміністраторам)."""

from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from starlette.responses import Response

from dbilling.catalog.common import ValidationFailed
from dbilling.hosts import schedule
from dbilling.models import Host, ScheduledAction
from dbilling.web.deps import AdminDep, DbDep, UserDep, actor_of, form_dict, verify_csrf
from dbilling.web.templating import render

router = APIRouter(prefix="/schedule")

STATUS_FILTER = {"pending": "очікують", **{k: v for k, v in schedule.STATUS_LABELS.items()
                                          if k != "pending"}, "all": "усі"}  # fmt: skip


def _page(
    request: Request,
    db: DbDep,
    status: str,
    host_id: int | None,
    page: int,
    *,
    errors: list[str] | None = None,
    code: int = 200,
) -> Response:
    found = schedule.search(db, status, host_id, page)
    params = {"status": status, **({"host_id": str(host_id)} if host_id else {})}
    return render(
        request,
        "schedule.html",
        {
            "found": found,
            "status": status,
            "statuses": STATUS_FILTER,
            "status_labels": schedule.STATUS_LABELS,
            "host": db.get(Host, host_id) if host_id else None,
            "page_qs": urlencode(params),
            "errors": errors or [],
        },
        status_code=code,
    )


@router.get("")
def schedule_page(
    request: Request,
    db: DbDep,
    user: UserDep,
    status: str = "pending",
    host_id: str = "",
    page: str = "1",
) -> Response:
    status = status if status in STATUS_FILTER else "pending"
    hid = int(host_id) if host_id.isdigit() else None
    return _page(request, db, status, hid, int(page) if page.isdigit() else 1)


@router.post("/{action_id}/cancel")
async def schedule_cancel(request: Request, db: DbDep, user: AdminDep, action_id: int) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    a = db.get(ScheduledAction, action_id)
    host_id = a.host_id if a else None
    try:
        schedule.cancel(db, actor_of(request, user), action_id)
    except ValidationFailed as exc:
        db.rollback()
        return _page(request, db, "pending", None, 1, errors=exc.errors, code=400)
    # Повернення лише на одну з двох відомих сторінок (без довільних URL).
    if data.get("back") == "host" and host_id is not None:
        return RedirectResponse(f"/hosts/{host_id}#schedule", status_code=303)
    return RedirectResponse("/schedule", status_code=303)
