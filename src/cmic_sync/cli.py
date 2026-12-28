"""Ligne de commande `cmic-sync`."""

from __future__ import annotations

import argparse
import getpass
import logging
import signal
import sys
from pathlib import Path

from cmic_sync.config import Settings, get_settings

log = logging.getLogger("cmic_sync")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cmic-sync", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="Lance l'interface d'administration et le traitement (production)")
    serve.add_argument("--host", help="Adresse d'écoute (défaut : WEB_HOST)")
    serve.add_argument("--port", type=int, help="Port d'écoute (défaut : WEB_PORT)")
    serve.add_argument("--no-worker", action="store_true", help="Interface seule, sans cycles automatiques")
    sub.add_parser("run", help="Lance le traitement seul, sans interface")
    sub.add_parser("once", help="Exécute un seul cycle de traitement")
    sub.add_parser("check", help="Teste les connexions : base propre, base source, X3")
    sub.add_parser("migrate", help="Crée ou met à jour la base SQLite de l'intergiciel")
    admin = sub.add_parser("create-admin", help="Crée un administrateur ou change son mot de passe")
    admin.add_argument("username")
    admin.add_argument(
        "--password-stdin", action="store_true", help="Lit le mot de passe sur l'entrée standard"
    )
    sub.add_parser("gen-secret", help="Génère une valeur pour SECRET_KEY")
    load = sub.add_parser(
        "dev-load-source",
        help="[dev] Charge un dump MySQL de l'outil de planification dans PostgreSQL",
    )
    load.add_argument("dump", type=Path)
    load.add_argument("--reset", action="store_true", help="Recrée les tables source avant chargement")

    args = parser.parse_args(argv)
    if args.command == "gen-secret":  # ne dépend d'aucune configuration
        from cmic_sync.security import generate_secret_key

        print(generate_secret_key())
        return 0

    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("alembic.runtime.plugins").setLevel(logging.WARNING)
    handlers = {
        "serve": _serve,
        "run": _run,
        "once": _once,
        "check": _check,
        "migrate": _migrate,
        "create-admin": _create_admin,
        "dev-load-source": _dev_load_source,
    }
    return handlers[args.command](settings, args)


def _open_service(settings: Settings):  # noqa: ANN202 - import tardif
    from cmic_sync.service import Service

    service = Service(settings)
    service.migrate()
    log.info("Base de l'intergiciel : %s", settings.app_db_path.resolve())
    return service


def _serve(settings: Settings, args: argparse.Namespace) -> int:
    import uvicorn

    from cmic_sync.admins import admin_count
    from cmic_sync.security import SecretKeyError
    from cmic_sync.web.app import create_app

    service = _open_service(settings)
    try:
        service.ensure_env_admin()
        app = create_app(service, start_worker=not args.no_worker)
    except (SecretKeyError, ValueError) as exc:
        print(f"Démarrage impossible : {exc}", file=sys.stderr)
        service.close()
        return 2
    if admin_count(service.sessions) == 0:
        log.warning("Aucun administrateur : en créer un avec `cmic-sync create-admin <identifiant>`")
    host, port = args.host or settings.web_host, args.port or settings.web_port
    log.info("Interface d'administration : http://%s:%s", host, port)
    try:
        uvicorn.run(app, host=host, port=port, log_level=settings.log_level.lower(), proxy_headers=True)
    finally:
        service.close()
    return 0


def _run(settings: Settings, _args: argparse.Namespace) -> int:
    from cmic_sync.worker import WorkerLoop

    service = _open_service(settings)
    loop = WorkerLoop(service)
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: loop.stop(timeout=0))
    try:
        loop.run_forever()
    finally:
        service.close()
    return 0


def _once(settings: Settings, _args: argparse.Namespace) -> int:
    from cmic_sync.worker import run_once

    service = _open_service(settings)
    try:
        report = run_once(service, force=True, trigger="manuel")
    finally:
        service.close()
    if report is None:
        return 1
    print(report.summary())
    return 0


def _check(settings: Settings, _args: argparse.Namespace) -> int:
    from zoneinfo import ZoneInfo

    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    from cmic_sync.db.engines import build_sqlite_engine, describe
    from cmic_sync.db.migrate import current_revision, head_revision
    from cmic_sync.db.source_models import Livraison
    from cmic_sync.managed_config import ManagedConfig
    from cmic_sync.service import Service, build_source_engine
    from cmic_sync.x3.gateway import build_gateway

    ok = True
    path = settings.app_db_path.resolve()
    config = ManagedConfig.from_env(settings)
    if not path.exists():
        print(f"[--] Base propre      {path} : pas encore créée (elle le sera au démarrage)")
    else:
        engine = build_sqlite_engine(path)
        try:
            revision, head = current_revision(engine), head_revision()
            if revision == head:
                config = Service(settings, app_engine=engine).load_config()
                print(f"[OK] Base propre      {path} : révision {revision}")
            else:
                print(
                    f"[--] Base propre      {path} : révision {revision}, "
                    f"{head} attendue (`cmic-sync migrate`)"
                )
        except Exception as exc:
            ok = False
            print(f"[KO] Base propre      {path} : {exc.__class__.__name__}: {exc}")
        finally:
            engine.dispose()

    try:
        source = build_source_engine(settings, config.source)
        try:
            with Session(source) as session:
                count = session.scalar(select(func.count()).select_from(Livraison))
            print(f"[OK] Base source      {describe(source)} : {count} livraisons")
        finally:
            source.dispose()
    except Exception as exc:
        ok = False
        print(f"[KO] Base source      {exc.__class__.__name__}: {exc}")

    x3 = config.x3
    try:
        gateway = build_gateway(x3, tz=ZoneInfo(settings.display_timezone))
        try:
            gateway.ping()
        finally:
            gateway.close()
        print(f"[OK] Sage X3          backend={x3.backend} url={x3.url or '-'}")
    except Exception as exc:
        ok = False
        print(f"[KO] Sage X3          backend={x3.backend} : {exc}")
    return 0 if ok else 1


def _migrate(settings: Settings, _args: argparse.Namespace) -> int:
    _open_service(settings).close()
    print(f"Base de l'intergiciel à jour : {settings.app_db_path.resolve()}")
    return 0


def _create_admin(settings: Settings, args: argparse.Namespace) -> int:
    from cmic_sync.admins import MIN_PASSWORD_LENGTH, upsert_admin

    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass(f"Mot de passe ({MIN_PASSWORD_LENGTH} caractères minimum) : ")
        if password != getpass.getpass("Confirmation : "):
            print("Les deux saisies ne correspondent pas.", file=sys.stderr)
            return 1
    service = _open_service(settings)
    try:
        created = upsert_admin(service.sessions, args.username, password)
    except ValueError as exc:
        print(f"Refusé : {exc}", file=sys.stderr)
        return 1
    finally:
        service.close()
    print(f"Administrateur {args.username!r} {'créé' if created else 'mis à jour'}.")
    return 0


def _dev_load_source(settings: Settings, args: argparse.Namespace) -> int:
    from cmic_sync.db.engines import build_engine
    from cmic_sync.devtools.mysql_dump import load_dump_into_postgres

    if not settings.source_database_url:
        print("SOURCE_DATABASE_URL (ou DATABASE_URL) requise", file=sys.stderr)
        return 2
    engine = build_engine(settings.source_database_url, pg_schema=settings.source_db_schema)
    try:
        counts = load_dump_into_postgres(
            args.dump, engine, schema=settings.source_db_schema, reset=args.reset
        )
    finally:
        engine.dispose()
    for table, count in counts.items():
        print(f"{table} : {count} lignes chargées dans {settings.source_db_schema}.{table}")
    return 0
