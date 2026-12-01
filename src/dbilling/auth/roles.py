"""Мапінг груп AD на ролі dBilling."""

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from dbilling import audit
from dbilling.auth.directory import Directory
from dbilling.auth.dn import normalize_dn
from dbilling.models import ROLE_ADMIN, ROLE_VIEWER, ROLES, RoleMapping


class RoleMappingError(ValueError):
    pass


def list_mappings(db: Session) -> Sequence[RoleMapping]:
    return db.scalars(select(RoleMapping).order_by(RoleMapping.role, RoleMapping.group_dn)).all()


def resolve_role(db: Session, user_groups: Iterable[str]) -> str | None:
    """admin, якщо користувач у будь-якій admin-групі; інакше viewer; інакше None."""
    groups = set(user_groups)
    roles = {m.role for m in list_mappings(db) if m.group_dn_norm in groups}
    if ROLE_ADMIN in roles:
        return ROLE_ADMIN
    if ROLE_VIEWER in roles:
        return ROLE_VIEWER
    return None


def add_mapping(
    db: Session,
    *,
    group_dn: str,
    role: str,
    actor: str,
    actor_role: str | None,
    actor_ip: str | None,
    directory: Directory | None,
) -> RoleMapping:
    """Додає мапінг. Якщо передано directory — перевіряє, що група існує в AD."""
    if role not in ROLES:
        raise RoleMappingError(f"невідома роль: {role}")
    group_dn = group_dn.strip()
    try:
        norm = normalize_dn(group_dn)
    except ValueError as exc:
        raise RoleMappingError(str(exc)) from exc
    if db.scalar(select(RoleMapping).where(RoleMapping.group_dn_norm == norm)) is not None:
        raise RoleMappingError("для цієї групи вже задано роль")
    if directory is not None and not directory.group_exists(group_dn):
        raise RoleMappingError("групу не знайдено в AD")

    mapping = RoleMapping(
        group_dn=group_dn,
        group_dn_norm=norm,
        role=role,
        created_at=datetime.now(UTC),
        created_by=actor,
    )
    db.add(mapping)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise RoleMappingError("для цієї групи вже задано роль") from exc
    audit.record(
        db,
        actor=actor,
        actor_role=actor_role,
        actor_ip=actor_ip,
        action="role_mapping.create",
        object_type="role_mapping",
        object_id=mapping.id,
        object_label=group_dn,
        after={"group_dn": group_dn, "role": role},
    )
    db.commit()
    return mapping


def remove_mapping(
    db: Session, *, mapping_id: int, actor: str, actor_role: str | None, actor_ip: str | None
) -> None:
    mapping = db.get(RoleMapping, mapping_id)
    if mapping is None:
        raise RoleMappingError("мапінг не знайдено")
    before = {"group_dn": mapping.group_dn, "role": mapping.role}
    db.delete(mapping)
    audit.record(
        db,
        actor=actor,
        actor_role=actor_role,
        actor_ip=actor_ip,
        action="role_mapping.delete",
        object_type="role_mapping",
        object_id=mapping_id,
        object_label=before["group_dn"],
        before=before,
    )
    db.commit()
