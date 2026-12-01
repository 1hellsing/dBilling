"""Налаштування журналу і зовнішнього логування (GELF / Syslog). Лише для адміністраторів."""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError
from starlette.responses import Response

from dbilling import audit
from dbilling.logship.pipeline import ExternalLogging, send_test
from dbilling.settings_store import LoggingConfig, load_logging, save_logging
from dbilling.web.deps import AdminDep, DbDep, client_ip, verify_csrf
from dbilling.web.templating import render

router = APIRouter(prefix="/settings")

FIELD_LABELS = {
    "gelf_host": "GELF: адреса",
    "gelf_port": "GELF: порт",
    "gelf_protocol": "GELF: протокол",
    "syslog_host": "Syslog: адреса",
    "syslog_port": "Syslog: порт",
    "syslog_protocol": "Syslog: протокол",
    "syslog_facility": "Syslog: facility",
    "app_log_level": "Рівень технічних логів",
    "source": "Ім'я джерела",
    "audit_retention_days": "Термін зберігання журналу",
}
_CHECKBOXES = ("gelf_enabled", "syslog_enabled")


def _form_to_dict(form: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        k: str(v).strip() for k, v in form.items() if k in LoggingConfig.model_fields
    }
    for name in _CHECKBOXES:
        data[name] = name in form
    return data


def _errors(exc: ValidationError) -> list[str]:
    messages: list[str] = []
    for err in exc.errors():
        loc = [str(p) for p in err.get("loc", ())]
        if loc and loc[0] in FIELD_LABELS:
            messages.append(f"{FIELD_LABELS[loc[0]]}: некоректне значення")
        else:
            messages.append(str(err.get("msg", "")).removeprefix("Value error, "))
    return messages


def _page(
    request: Request,
    values: dict[str, Any],
    *,
    errors: list[str] | None = None,
    tests: list[Any] | None = None,
    saved: bool = False,
    status_code: int = 200,
) -> Response:
    return render(
        request,
        "settings_logging.html",
        {"v": values, "errors": errors or [], "tests": tests, "saved": saved},
        status_code=status_code,
    )


@router.get("/logging")
def logging_page(request: Request, db: DbDep, user: AdminDep, saved: int = 0) -> Response:
    cfg, _ = load_logging(db)
    return _page(request, cfg.model_dump(), saved=bool(saved))


@router.post("/logging")
async def logging_submit(request: Request, db: DbDep, user: AdminDep) -> Response:
    form = await request.form()
    verify_csrf(user, str(form.get("csrf_token", "")))
    values = _form_to_dict(form)
    try:
        cfg = LoggingConfig.model_validate(values)
    except ValidationError as exc:
        return _page(request, values, errors=_errors(exc), status_code=400)

    if form.get("action") == "test":
        results = send_test(cfg, "web")
        audit.record(
            db,
            actor=user.username,
            actor_role=user.role,
            actor_ip=client_ip(request),
            action="logging.test",
            object_type="setting",
            object_id="logging",
            details={r.target: r.message for r in results},
            result="ok" if all(r.ok for r in results) else "error",
        )
        db.commit()
        return _page(request, values, tests=results)

    save_logging(db, cfg, actor=user.username, actor_role=user.role, actor_ip=client_ip(request))
    shipper: ExternalLogging | None = getattr(request.app.state, "log_shipper", None)
    if shipper is not None:
        shipper.refresh(request.app.state.session_factory)
    return RedirectResponse("/settings/logging?saved=1", status_code=303)
