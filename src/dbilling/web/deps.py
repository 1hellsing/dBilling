"""Залежності FastAPI: БД, поточний користувач, ролі, CSRF."""

import hmac
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import Depends, Request
from sqlalchemy.orm import Session, sessionmaker

from dbilling.auth.directory import Directory
from dbilling.auth.service import SESSION_COOKIE, SessionExpired, SessionInvalid, load_session
from dbilling.catalog.common import Actor
from dbilling.catalog.routers import ClientFactory
from dbilling.config import Settings
from dbilling.crypto import SecretBox
from dbilling.models import ROLE_ADMIN


class LoginRequired(Exception):
    def __init__(self, reason: str = "") -> None:
        super().__init__(reason)
        self.reason = reason


class AdminRequired(Exception):
    pass


class CsrfFailed(Exception):
    pass


@dataclass(frozen=True)
class CurrentUser:
    session_id: str
    username: str
    display_name: str
    role: str
    csrf_token: str

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN


def get_settings_dep(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_directory(request: Request) -> Directory:
    directory: Directory = request.app.state.directory
    return directory


def get_db(request: Request) -> Iterator[Session]:
    factory: sessionmaker[Session] = request.app.state.session_factory
    with factory() as db:
        yield db


SettingsDep = Annotated[Settings, Depends(get_settings_dep)]
DirectoryDep = Annotated[Directory, Depends(get_directory)]
DbDep = Annotated[Session, Depends(get_db)]


def client_ip(request: Request) -> str | None:
    # Реальну адресу виставляє uvicorn із X-Forwarded-For, який перезаписує nginx.
    return request.client.host if request.client else None


def current_user(request: Request, db: DbDep) -> CurrentUser:
    token = request.cookies.get(SESSION_COOKIE, "")
    try:
        sess = load_session(db, token)
    except SessionExpired as exc:
        raise LoginRequired("expired") from exc
    except SessionInvalid as exc:
        raise LoginRequired() from exc
    user = CurrentUser(
        session_id=sess.id,
        username=sess.username,
        display_name=sess.display_name,
        role=sess.role,
        csrf_token=sess.csrf_token,
    )
    request.state.user = user
    return user


UserDep = Annotated[CurrentUser, Depends(current_user)]


def require_admin(user: UserDep) -> CurrentUser:
    if not user.is_admin:
        raise AdminRequired
    return user


AdminDep = Annotated[CurrentUser, Depends(require_admin)]


def verify_csrf(user: CurrentUser, token: str | None) -> None:
    if not token or not hmac.compare_digest(user.csrf_token, token):
        raise CsrfFailed


def actor_of(request: Request, user: CurrentUser) -> Actor:
    return Actor(username=user.username, role=user.role, ip=client_ip(request))


def get_secret_box(request: Request) -> SecretBox:
    box: SecretBox = request.app.state.secret_box
    return box


def get_client_factory(request: Request) -> ClientFactory:
    factory: ClientFactory = request.app.state.router_client_factory
    return factory


SecretBoxDep = Annotated[SecretBox, Depends(get_secret_box)]
ClientFactoryDep = Annotated[ClientFactory, Depends(get_client_factory)]


async def form_dict(request: Request, checkboxes: tuple[str, ...] = ()) -> dict[str, Any]:
    """Поля форми як словник; чекбокси → bool (відсутній у формі = False)."""
    form = await request.form()
    data: dict[str, Any] = {k: v for k, v in form.items() if isinstance(v, str)}
    for name in checkboxes:
        data[name] = name in form
    return data


def safe_next(value: str | None) -> str:
    """Лише відносний шлях на цьому ж сайті (захист від open redirect)."""
    if not value or not value.startswith("/") or value.startswith(("//", "/\\")):
        return "/"
    return value
