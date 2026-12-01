import hmac
import secrets
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse
from starlette.responses import Response

from dbilling.auth import service
from dbilling.auth.service import SESSION_COOKIE, LoginError
from dbilling.models import UserSession
from dbilling.web.deps import (
    DbDep,
    DirectoryDep,
    LoginRequired,
    SettingsDep,
    UserDep,
    client_ip,
    current_user,
    safe_next,
    verify_csrf,
)
from dbilling.web.templating import render

router = APIRouter()

LOGIN_CSRF_COOKIE = "dbl_login_csrf"

ERROR_TEXT = {
    LoginError.INVALID: "Невірний логін або пароль.",
    LoginError.NO_ROLE: (
        "Немає доступу: ваш обліковий запис не входить до жодної групи AD з доступом до dBilling."
    ),
    LoginError.RATE_LIMITED: "Забагато невдалих спроб входу. Спробуйте пізніше.",
    LoginError.UNAVAILABLE: "Сервіс автентифікації (AD) недоступний. Спробуйте пізніше.",
}
ERROR_STATUS = {
    LoginError.INVALID: 401,
    LoginError.NO_ROLE: 403,
    LoginError.RATE_LIMITED: 429,
    LoginError.UNAVAILABLE: 503,
}
REASON_TEXT = {"expired": "Сесія завершилась. Увійдіть знову."}


def _login_page(
    request: Request,
    settings: SettingsDep,
    *,
    next_url: str,
    username: str = "",
    error: str | None = None,
    info: str | None = None,
    status_code: int = 200,
) -> Response:
    token = request.cookies.get(LOGIN_CSRF_COOKIE) or secrets.token_urlsafe(32)
    response = render(
        request,
        "login.html",
        {
            "csrf_token": token,
            "next_url": next_url,
            "username": username,
            "error": error,
            "info": info,
        },
        status_code=status_code,
    )
    response.set_cookie(
        LOGIN_CSRF_COOKIE,
        token,
        max_age=3600,
        path="/login",
        httponly=True,
        secure=settings.cookie_secure,
        samesite="strict",
    )
    return response


@router.get("/login")
def login_form(
    request: Request,
    settings: SettingsDep,
    db: DbDep,
    next: str = "/",  # ім'я параметра в URL
    reason: str = "",
) -> Response:
    try:
        current_user(request, db)
    except LoginRequired:
        pass
    else:
        return RedirectResponse(safe_next(next), status_code=303)
    return _login_page(request, settings, next_url=safe_next(next), info=REASON_TEXT.get(reason))


@router.post("/login")
def login_submit(
    request: Request,
    settings: SettingsDep,
    db: DbDep,
    directory: DirectoryDep,
    username: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
    next_url: Annotated[str, Form(alias="next")] = "/",
) -> Response:
    next_url = safe_next(next_url)
    cookie_token = request.cookies.get(LOGIN_CSRF_COOKIE, "")
    if not cookie_token or not hmac.compare_digest(cookie_token, csrf_token):
        return _login_page(
            request,
            settings,
            next_url=next_url,
            username=username,
            error="Сторінка застаріла. Спробуйте ще раз.",
            status_code=400,
        )

    outcome = service.login(
        db,
        settings=settings,
        directory=directory,
        username=username,
        password=password,
        ip=client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )
    if outcome.error is not None or outcome.token is None:
        error = outcome.error or LoginError.INVALID
        return _login_page(
            request,
            settings,
            next_url=next_url,
            username=username,
            error=ERROR_TEXT[error],
            status_code=ERROR_STATUS[error],
        )

    response = RedirectResponse(next_url, status_code=303)
    response.set_cookie(
        SESSION_COOKIE,
        outcome.token,
        max_age=int(settings.session_lifetime_hours * 3600),
        path="/",
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
    )
    response.delete_cookie(LOGIN_CSRF_COOKIE, path="/login")
    return response


@router.post("/logout")
def logout(
    request: Request,
    db: DbDep,
    user: UserDep,
    csrf_token: Annotated[str, Form()] = "",
) -> Response:
    verify_csrf(user, csrf_token)
    sess = db.get(UserSession, user.session_id)
    if sess is not None:
        service.logout(db, sess, client_ip(request))
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response
