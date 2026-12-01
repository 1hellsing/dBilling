from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from dbilling import __version__
from dbilling.health import HealthProbe, HealthReport, check_health
from dbilling.web.deps import SettingsDep, UserDep
from dbilling.web.templating import render

router = APIRouter()


def _report(request: Request, settings: SettingsDep) -> HealthReport:
    probe: HealthProbe = request.app.state.health_probe
    return check_health(probe, settings.worker_stale_after_sec)


@router.get("/healthz")
def healthz(request: Request, settings: SettingsDep) -> JSONResponse:
    report = _report(request, settings)
    body = {
        "status": report.status,
        "database": "ok" if report.database_ok else "fail",
        "worker": report.worker,
        "version": __version__,
    }
    return JSONResponse(body, status_code=200 if report.database_ok else 503)


@router.get("/")
def index(request: Request, settings: SettingsDep, user: UserDep) -> Response:
    return render(request, "index.html", {"report": _report(request, settings)})
