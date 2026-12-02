"""Налаштування доступу: мапінг груп AD на ролі, сесії. Лише для адміністраторів."""

from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse
from starlette.responses import Response

from dbilling.auth import roles, service
from dbilling.auth.directory import DirectoryUnavailable
from dbilling.auth.service import SESSION_COOKIE
from dbilling.models import ROLES
from dbilling.web.deps import AdminDep, DbDep, DirectoryDep, client_ip, verify_csrf
from dbilling.web.templating import render

router = APIRouter(prefix="/settings")


def _roles_page(
    request: Request,
    db: DbDep,
    *,
    error: str | None = None,
    group_dn: str = "",
    role: str = "viewer",
    status_code: int = 200,
) -> Response:
    return render(
        request,
        "settings_roles.html",
        {
            "mappings": roles.list_mappings(db),
            "roles": ROLES,
            "error": error,
            "form_group_dn": group_dn,
            "form_role": role,
        },
        status_code=status_code,
    )


@router.get("")
def settings_index(request: Request, user: AdminDep) -> Response:
    return render(request, "settings_index.html")


@router.get("/roles")
def roles_page(request: Request, db: DbDep, user: AdminDep) -> Response:
    return _roles_page(request, db)


@router.post("/roles")
def roles_add(
    request: Request,
    db: DbDep,
    directory: DirectoryDep,
    user: AdminDep,
    group_dn: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> Response:
    verify_csrf(user, csrf_token)
    try:
        roles.add_mapping(
            db,
            group_dn=group_dn,
            role=role,
            actor=user.username,
            actor_role=user.role,
            actor_ip=client_ip(request),
            directory=directory,
        )
    except roles.RoleMappingError as exc:
        return _roles_page(
            request, db, error=str(exc), group_dn=group_dn, role=role, status_code=400
        )
    except DirectoryUnavailable:
        return _roles_page(
            request,
            db,
            error="AD недоступний — не вдалося перевірити, що група існує. Спробуйте пізніше.",
            group_dn=group_dn,
            role=role,
            status_code=503,
        )
    return RedirectResponse("/settings/roles", status_code=303)


@router.post("/roles/{mapping_id}/delete")
def roles_delete(
    request: Request,
    db: DbDep,
    user: AdminDep,
    mapping_id: int,
    csrf_token: Annotated[str, Form()] = "",
) -> Response:
    verify_csrf(user, csrf_token)
    try:
        roles.remove_mapping(
            db,
            mapping_id=mapping_id,
            actor=user.username,
            actor_role=user.role,
            actor_ip=client_ip(request),
        )
    except roles.RoleMappingError as exc:
        return _roles_page(request, db, error=str(exc), status_code=404)
    return RedirectResponse("/settings/roles", status_code=303)


@router.get("/sessions")
def sessions_page(request: Request, db: DbDep, user: AdminDep, page: str = "1") -> Response:
    return render(
        request,
        "settings_sessions.html",
        {
            "sessions": service.active_sessions(db),
            "past": service.past_sessions(db, int(page) if page.isdigit() else 1),
            "current_id": user.session_id,
        },
    )


@router.post("/sessions/{session_id}/revoke")
def sessions_revoke(
    request: Request,
    db: DbDep,
    user: AdminDep,
    session_id: str,
    csrf_token: Annotated[str, Form()] = "",
) -> Response:
    verify_csrf(user, csrf_token)
    service.revoke_session(
        db,
        session_id=session_id,
        actor=user.username,
        actor_role=user.role,
        actor_ip=client_ip(request),
    )
    if session_id == user.session_id:
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response
    return RedirectResponse("/settings/sessions", status_code=303)
