import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session, sessionmaker
from starlette.responses import Response

from dbilling import __version__
from dbilling.auth.directory import Directory
from dbilling.auth.service import build_directory
from dbilling.catalog.routers import ClientFactory
from dbilling.config import Settings, get_settings
from dbilling.crypto import SecretBox
from dbilling.db import make_engine, make_session_factory
from dbilling.health import DbHealthProbe, HealthProbe
from dbilling.logship.pipeline import ExternalLogging, start_refresher
from dbilling.routeros.client import RouterOsClient
from dbilling.web.deps import AdminRequired, CsrfFailed, LoginRequired
from dbilling.web.routes import (
    audit,
    auth,
    custom_fields,
    hosts,
    locations,
    mismatches,
    routers,
    schedule,
    settings,
    settings_logging,
    settings_sync,
    status,
    tariffs,
)
from dbilling.web.templating import configure_templates, render

_WEB_DIR = Path(__file__).parent
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _same_origin(request: Request) -> bool:
    """Змінюючі запити дозволені лише з цього ж сайту (додатково до CSRF-токена)."""
    if request.headers.get("sec-fetch-site") == "cross-site":
        return False
    origin = request.headers.get("origin")
    if origin is None:
        return True
    if origin == "null":
        return False
    return urlsplit(origin).netloc.lower() == request.headers.get("host", "").lower()


def create_app(
    settings_: Settings | None = None,
    *,
    session_factory: sessionmaker[Session] | None = None,
    health_probe: HealthProbe | None = None,
    directory: Directory | None = None,
    log_shipper: ExternalLogging | None = None,
    router_client_factory: ClientFactory | None = None,
) -> FastAPI:
    cfg = settings_ or get_settings()
    factory = session_factory or make_session_factory(make_engine(cfg.database_url))

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # Налаштування логування перечитуються з БД у фоні (їх може змінити інший процес).
        stop = threading.Event()
        if log_shipper is not None:
            start_refresher(log_shipper, factory, stop)
        try:
            yield
        finally:
            stop.set()
            if log_shipper is not None:
                log_shipper.shutdown()

    # Лише веб-інтерфейс: автодокументація API не потрібна і не публікується.
    app = FastAPI(
        title="dBilling",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = cfg
    app.state.session_factory = factory
    app.state.health_probe = health_probe or DbHealthProbe(factory)
    app.state.directory = directory or build_directory(cfg)
    app.state.log_shipper = log_shipper
    app.state.secret_box = SecretBox(cfg.secret_key.get_secret_value())
    app.state.router_client_factory = router_client_factory or RouterOsClient
    configure_templates(cfg.timezone)

    app.mount("/static", StaticFiles(directory=_WEB_DIR / "static"), name="static")

    @app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
    def _favicon() -> FileResponse:
        # Браузер просить його сам (напр. на сторінках без <link rel="icon">).
        return FileResponse(_WEB_DIR / "static" / "img" / "favicon.ico")

    for module in (
        status,
        auth,
        audit,
        hosts,
        locations,
        mismatches,
        tariffs,
        custom_fields,
        routers,
        schedule,
        settings,
        settings_logging,
        settings_sync,
    ):
        app.include_router(module.router)

    @app.middleware("http")
    async def security(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if request.method not in _SAFE_METHODS and not _same_origin(request):
            return PlainTextResponse("Запит з іншого сайту відхилено", status_code=403)
        response = await call_next(request)
        if not request.url.path.startswith(("/static/", "/favicon.ico")):
            # Сторінки з даними не кешуються (спільні ПК, кнопка «Назад» після виходу).
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(LoginRequired)
    def _login_required(request: Request, exc: LoginRequired) -> Response:
        params: dict[str, str] = {}
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        if request.method == "GET" and target != "/":
            params["next"] = target
        if exc.reason:
            params["reason"] = exc.reason
        url = "/login" + (f"?{urlencode(params)}" if params else "")
        return RedirectResponse(url, status_code=303)

    @app.exception_handler(AdminRequired)
    def _admin_required(request: Request, exc: AdminRequired) -> Response:
        return render(
            request,
            "error.html",
            {"title": "Недостатньо прав", "message": "Ця сторінка доступна лише адміністраторам."},
            status_code=403,
        )

    @app.exception_handler(CsrfFailed)
    def _csrf_failed(request: Request, exc: CsrfFailed) -> Response:
        return render(
            request,
            "error.html",
            {
                "title": "Сторінка застаріла",
                "message": "Оновіть сторінку і повторіть дію.",
            },
            status_code=403,
        )

    return app
