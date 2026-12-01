from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from dbilling import __version__
from dbilling.config import Settings, get_settings
from dbilling.db import make_engine, make_session_factory
from dbilling.health import DbHealthProbe, HealthProbe, HealthReport, check_health

_WEB_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=_WEB_DIR / "templates")
templates.env.globals["app_version"] = __version__


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _health(request: Request, settings: Annotated[Settings, Depends(_settings)]) -> HealthReport:
    probe: HealthProbe = request.app.state.health_probe
    return check_health(probe, settings.worker_stale_after_sec)


def create_app(
    settings: Settings | None = None, health_probe: HealthProbe | None = None
) -> FastAPI:
    settings = settings or get_settings()
    if health_probe is None:
        health_probe = DbHealthProbe(make_session_factory(make_engine(settings.database_url)))

    # Лише веб-інтерфейс: автодокументація API не потрібна і не публікується.
    app = FastAPI(
        title="dBilling", version=__version__, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.settings = settings
    app.state.health_probe = health_probe
    app.mount("/static", StaticFiles(directory=_WEB_DIR / "static"), name="static")

    @app.get("/healthz")
    def healthz(report: Annotated[HealthReport, Depends(_health)]) -> JSONResponse:
        body = {
            "status": report.status,
            "database": "ok" if report.database_ok else "fail",
            "worker": report.worker,
            "version": __version__,
        }
        return JSONResponse(body, status_code=200 if report.database_ok else 503)

    @app.get("/", response_class=HTMLResponse)
    def index(
        request: Request,
        report: Annotated[HealthReport, Depends(_health)],
        settings: Annotated[Settings, Depends(_settings)],
    ) -> HTMLResponse:
        last_beat = (
            report.worker_last_beat.astimezone(ZoneInfo(settings.timezone))
            if report.worker_last_beat
            else None
        )
        return templates.TemplateResponse(
            request, "index.html", {"report": report, "worker_last_beat": last_beat}
        )

    return app
