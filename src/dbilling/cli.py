"""Точка входу: dbilling web | worker | migrate."""

import argparse
import sys

from dbilling.config import get_settings
from dbilling.logging_setup import configure_logging


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="dbilling")
    sub = parser.add_subparsers(dest="command", required=True)
    web = sub.add_parser("web", help="веб-інтерфейс")
    # У контейнері слухаємо всі інтерфейси; назовні порт не публікується, доступ лише через nginx.
    web.add_argument("--host", default="0.0.0.0")  # noqa: S104
    web.add_argument("--port", type=int, default=8000)
    sub.add_parser("worker", help="фоновий процес")
    sub.add_parser("migrate", help="застосувати міграції БД")
    args = parser.parse_args(argv)

    settings = get_settings()
    configure_logging(settings.log_level)

    if args.command == "web":
        import uvicorn

        from dbilling.web.app import create_app

        uvicorn.run(
            create_app(settings),
            host=args.host,
            port=args.port,
            log_config=None,
            proxy_headers=True,
            # nginx перезаписує X-Forwarded-For адресою клієнта;
            # app доступний лише з мережі compose.
            forwarded_allow_ips="*",
            server_header=False,
        )
    elif args.command == "worker":
        from dbilling.worker.main import run_worker

        run_worker(settings)
    elif args.command == "migrate":
        from dbilling.migrate import upgrade

        upgrade(settings.database_url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
