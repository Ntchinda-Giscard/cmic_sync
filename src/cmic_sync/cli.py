"""Ligne de commande `cmic-sync`."""

from __future__ import annotations

import argparse
import logging
import signal
import threading
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cmic_sync.config import Settings, get_settings
from cmic_sync.db.engines import describe
from cmic_sync.db.source_models import Livraison
from cmic_sync.runtime import build_app_engine, build_runtime, build_source_engine
from cmic_sync.x3.gateway import build_gateway

log = logging.getLogger("cmic_sync")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cmic-sync", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="Teste les connexions : base source, base applicative, X3")
    sub.add_parser("migrate", help="Applique les migrations de la base applicative")
    sub.add_parser("once", help="Exécute un seul cycle de traitement")
    run = sub.add_parser("run", help="Lance le service (un cycle à chaque intervalle)")
    run.add_argument("--migrate", action="store_true", help="Applique les migrations au démarrage")
    load = sub.add_parser(
        "dev-load-source",
        help="[dev] Charge un dump MySQL de l'outil de planification dans PostgreSQL",
    )
    load.add_argument("dump", type=Path)
    load.add_argument("--reset", action="store_true", help="Recrée les tables source avant chargement")

    args = parser.parse_args(argv)
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("alembic.runtime.plugins").setLevel(logging.WARNING)
    handlers = {
        "check": _check,
        "migrate": _migrate,
        "once": _once,
        "run": _run,
        "dev-load-source": _dev_load_source,
    }
    return handlers[args.command](settings, args)


def _check(settings: Settings, _args: argparse.Namespace) -> int:
    ok = True

    source = build_source_engine(settings)
    try:
        with Session(source) as session:
            count = session.scalar(select(func.count()).select_from(Livraison))
        print(f"[OK] Base source      {describe(source)} : {count} livraisons")
    except Exception as exc:
        ok = False
        print(f"[KO] Base source      {describe(source)} : {exc.__class__.__name__}: {exc}")
    finally:
        source.dispose()

    app = build_app_engine(settings)
    try:
        from alembic.runtime.migration import MigrationContext

        with app.connect() as conn:
            schema = settings.app_db_schema if conn.dialect.name == "postgresql" else None
            context = MigrationContext.configure(conn, opts={"version_table_schema": schema})
            revision = context.get_current_revision()
        state = revision or "aucune migration appliquée (lancer `cmic-sync migrate`)"
        print(f"[OK] Base applicative {describe(app)} : révision {state}")
    except Exception as exc:
        ok = False
        print(f"[KO] Base applicative {describe(app)} : {exc.__class__.__name__}: {exc}")
    finally:
        app.dispose()

    try:
        gateway = build_gateway(settings)
        try:
            gateway.ping()
        finally:
            gateway.close()
        print(f"[OK] Sage X3          backend={settings.x3_backend} url={settings.x3_url or '-'}")
    except Exception as exc:
        ok = False
        print(f"[KO] Sage X3          backend={settings.x3_backend} : {exc}")

    return 0 if ok else 1


def _migrate(_settings: Settings, _args: argparse.Namespace) -> int:
    from alembic import command
    from alembic.config import Config

    config = Config()
    config.set_main_option("script_location", "cmic_sync:migrations")
    command.upgrade(config, "head")
    return 0


def _once(settings: Settings, _args: argparse.Namespace) -> int:
    from cmic_sync.worker import run_once

    rt = build_runtime(settings)
    try:
        report = run_once(rt)
    finally:
        rt.close()
    if report is None:
        return 1
    print(report.summary())
    return 0


def _run(settings: Settings, args: argparse.Namespace) -> int:
    from cmic_sync.worker import run_forever

    if args.migrate:
        _migrate(settings, args)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    rt = build_runtime(settings)
    try:
        run_forever(rt, stop)
    finally:
        rt.close()
    return 0


def _dev_load_source(settings: Settings, args: argparse.Namespace) -> int:
    from cmic_sync.devtools.mysql_dump import load_dump_into_postgres

    engine = build_source_engine(settings)
    try:
        counts = load_dump_into_postgres(
            args.dump, engine, schema=settings.source_db_schema, reset=args.reset
        )
    finally:
        engine.dispose()
    for table, count in counts.items():
        print(f"{table} : {count} lignes chargées dans {settings.source_db_schema}.{table}")
    return 0
