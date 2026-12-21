"""Environnement Alembic de la base propre de l'intergiciel (fichier SQLite `APP_DB_PATH`).

`cmic-sync` applique les migrations lui-même au démarrage (`cmic_sync.db.migrate`) en passant sa
connexion dans `config.attributes["connection"]`. Lancé en ligne de commande (`alembic ...`), cet
environnement ouvre le fichier SQLite de la configuration.
"""

from __future__ import annotations

import logging

from alembic import context
from sqlalchemy import Connection, URL

from cmic_sync.config import get_settings
from cmic_sync.db.app_models import AppBase
from cmic_sync.db.engines import build_sqlite_engine

if not logging.getLogger().handlers:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

target_metadata = AppBase.metadata


def _configure_and_run(connection: Connection) -> None:
    # render_as_batch : SQLite ne sait pas modifier une colonne en place (ALTER TABLE limité).
    context.configure(
        connection=connection, target_metadata=target_metadata, render_as_batch=True, compare_type=True
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_offline() -> None:
    url = URL.create("sqlite+pysqlite", database=str(get_settings().app_db_path))
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = context.config.attributes.get("connection")
    if connection is not None:
        _configure_and_run(connection)
        return
    engine = build_sqlite_engine(get_settings().app_db_path)
    try:
        with engine.begin() as connection:
            _configure_and_run(connection)
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
