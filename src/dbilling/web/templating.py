from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.templating import Jinja2Templates
from starlette.responses import Response

from dbilling import __version__, audit_query
from dbilling.backup_status import human_size
from dbilling.models import ROLE_ADMIN, ROLE_VIEWER
from dbilling.rates import format_rate, human_rate

ROLE_LABELS = {ROLE_ADMIN: "Адміністратор", ROLE_VIEWER: "Перегляд"}
QUEUE_MODE_LABELS = {
    "simple": "Simple queue (черга на кожен хост)",
    "pcq": "PCQ (черга на профіль)",
}

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
templates.env.globals["app_version"] = __version__
templates.env.globals["role_labels"] = ROLE_LABELS
templates.env.globals["queue_mode_labels"] = QUEUE_MODE_LABELS
templates.env.globals["action_labels"] = audit_query.ACTION_LABELS
templates.env.globals["reason_labels"] = audit_query.REASON_LABELS
templates.env.globals["audit_diff"] = audit_query.diff
templates.env.globals["pretty"] = audit_query.pretty
templates.env.filters["rate"] = human_rate
templates.env.filters["ros_rate"] = format_rate
templates.env.filters["size"] = human_size


def configure_templates(timezone: str) -> None:
    tz = ZoneInfo(timezone)

    def fmt_dt(value: datetime | None) -> str:
        if value is None:
            return ""
        return value.astimezone(tz).strftime("%d.%m.%Y %H:%M:%S")

    templates.env.filters["dt"] = fmt_dt


def render(
    request: Request, name: str, context: dict[str, Any] | None = None, status_code: int = 200
) -> Response:
    ctx = {"user": getattr(request.state, "user", None)}
    ctx.update(context or {})
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)
