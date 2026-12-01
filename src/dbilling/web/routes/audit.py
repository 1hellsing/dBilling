from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from starlette.responses import Response

from dbilling import audit_query
from dbilling.models import AuditEvent
from dbilling.web.deps import DbDep, SettingsDep, UserDep
from dbilling.web.templating import render

router = APIRouter()


@router.get("/audit")
def audit_page(
    request: Request,
    db: DbDep,
    settings: SettingsDep,
    user: UserDep,
    actor: str = "",
    action: str = "",
    object_type: str = "",
    object_id: str = "",
    result: str = "",
    q: str = "",
    date_from: str = "",
    date_to: str = "",
    page: int = 1,
) -> Response:
    flt = audit_query.AuditFilter(
        actor=actor.strip()[:255],
        action=action.strip()[:64],
        object_type=object_type.strip()[:64],
        object_id=object_id.strip()[:64],
        result=result.strip(),
        q=q.strip()[:255],
        date_from=audit_query.parse_date(date_from),
        date_to=audit_query.parse_date(date_to),
    )
    found = audit_query.search(db, flt, ZoneInfo(settings.timezone), page)
    base_qs = urlencode(flt.as_params())
    return render(
        request,
        "audit.html",
        {
            "flt": flt,
            "found": found,
            "base_qs": base_qs,
            "actions": audit_query.distinct_values(db, AuditEvent.action),
            "object_types": audit_query.distinct_values(db, AuditEvent.object_type),
            "action_labels": audit_query.ACTION_LABELS,
            "reason_labels": audit_query.REASON_LABELS,
            "diff": audit_query.diff,
            "pretty": audit_query.pretty,
        },
    )
