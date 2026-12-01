"""Точка входу.

dbilling web | worker | migrate
dbilling hash-password                         — хеш для DBL_LOCAL_ADMIN_PASSWORD_HASH
dbilling roles list | add <DN> <роль> | remove <DN>
dbilling ldap-test                             — перевірка входу й груп користувача в AD
"""

import argparse
import getpass
import sys

from sqlalchemy.orm import Session, sessionmaker

from dbilling.config import Settings, get_settings
from dbilling.db import make_engine, make_session_factory
from dbilling.logging_setup import configure_logging


def _session_factory(settings: Settings) -> sessionmaker[Session]:
    return make_session_factory(make_engine(settings.database_url))


def _cmd_hash_password() -> int:
    from dbilling.auth.passwords import hash_password

    first = getpass.getpass("Пароль: ")
    second = getpass.getpass("Ще раз: ")
    if first != second:
        print("Паролі не збігаються", file=sys.stderr)
        return 1
    if len(first) < 12:
        print("Пароль має бути не коротшим за 12 символів", file=sys.stderr)
        return 1
    print(hash_password(first))
    return 0


def _cmd_roles(settings: Settings, args: argparse.Namespace) -> int:
    from sqlalchemy import select

    from dbilling import audit
    from dbilling.auth import roles
    from dbilling.auth.dn import normalize_dn
    from dbilling.auth.service import build_directory
    from dbilling.models import RoleMapping

    with _session_factory(settings)() as db:
        if args.roles_command == "list":
            for m in roles.list_mappings(db):
                print(f"{m.role:7}  {m.group_dn}")
            return 0
        if args.roles_command == "add":
            directory = build_directory(settings) if args.check else None
            try:
                roles.add_mapping(
                    db,
                    group_dn=args.dn,
                    role=args.role,
                    actor=audit.ACTOR_CLI,
                    actor_role=None,
                    actor_ip=None,
                    directory=directory,
                )
            except roles.RoleMappingError as exc:
                print(f"Помилка: {exc}", file=sys.stderr)
                return 1
            print("Додано")
            return 0
        if args.roles_command == "remove":
            mapping = db.scalar(
                select(RoleMapping).where(RoleMapping.group_dn_norm == normalize_dn(args.dn))
            )
            if mapping is None:
                print("Не знайдено", file=sys.stderr)
                return 1
            roles.remove_mapping(
                db, mapping_id=mapping.id, actor=audit.ACTOR_CLI, actor_role=None, actor_ip=None
            )
            print("Видалено")
            return 0
    return 2


def _cmd_ldap_test(settings: Settings) -> int:
    from dbilling.auth.directory import DirectoryError
    from dbilling.auth.dn import normalize_login
    from dbilling.auth.roles import resolve_role
    from dbilling.auth.service import build_directory

    login = normalize_login(input("Логін: "))
    password = getpass.getpass("Пароль: ")
    try:
        user = build_directory(settings).authenticate(login, password)
    except DirectoryError as exc:
        print(f"Помилка: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"Користувач: {user.username} ({user.display_name})")
    print(f"DN:         {user.dn}")
    print(f"Груп:       {len(user.groups)}")
    for group in sorted(user.groups):
        print(f"  {group}")
    with _session_factory(settings)() as db:
        print(f"Роль:       {resolve_role(db, user.groups) or 'немає доступу'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dbilling")
    sub = parser.add_subparsers(dest="command", required=True)
    web = sub.add_parser("web", help="веб-інтерфейс")
    # У контейнері слухаємо всі інтерфейси; назовні порт не публікується, доступ лише через nginx.
    web.add_argument("--host", default="0.0.0.0")  # noqa: S104
    web.add_argument("--port", type=int, default=8000)
    sub.add_parser("worker", help="фоновий процес")
    sub.add_parser("migrate", help="застосувати міграції БД")
    sub.add_parser("hash-password", help="хеш пароля для break-glass адміністратора")
    sub.add_parser("ldap-test", help="перевірити вхід і групи користувача в AD")

    roles_p = sub.add_parser("roles", help="мапінг груп AD на ролі")
    roles_sub = roles_p.add_subparsers(dest="roles_command", required=True)
    roles_sub.add_parser("list")
    add_p = roles_sub.add_parser("add")
    add_p.add_argument("dn", help="DN групи AD")
    add_p.add_argument("role", choices=["admin", "viewer"])
    add_p.add_argument("--check", action="store_true", help="перевірити, що група існує в AD")
    rm_p = roles_sub.add_parser("remove")
    rm_p.add_argument("dn", help="DN групи AD")

    args = parser.parse_args(argv)

    if args.command == "hash-password":
        return _cmd_hash_password()

    settings = get_settings()
    configure_logging(settings.log_level)

    if args.command == "web":
        import uvicorn

        from dbilling.logship.pipeline import ExternalLogging
        from dbilling.web.app import create_app

        shipper = ExternalLogging("web")
        shipper.install()
        uvicorn.run(
            create_app(settings, log_shipper=shipper),
            host=args.host,
            port=args.port,
            log_config=None,
            proxy_headers=True,
            # nginx перезаписує X-Forwarded-For адресою клієнта;
            # app доступний лише з мережі compose.
            forwarded_allow_ips="*",
            server_header=False,
        )
        return 0
    if args.command == "worker":
        from dbilling.logship.pipeline import ExternalLogging
        from dbilling.worker.main import run_worker

        shipper = ExternalLogging("worker")
        shipper.install()
        run_worker(settings, shipper)
        return 0
    if args.command == "migrate":
        from dbilling.migrate import upgrade

        upgrade(settings.database_url)
        return 0
    if args.command == "roles":
        return _cmd_roles(settings, args)
    if args.command == "ldap-test":
        return _cmd_ldap_test(settings)
    return 2


if __name__ == "__main__":
    sys.exit(main())
