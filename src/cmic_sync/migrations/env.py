"""Environnement Alembic de la base applicative (PostgreSQL en dev, MySQL/MariaDB en prod).

Les migrations s'écrivent SANS schéma. Sur PostgreSQL, on se place dans `APP_DB_SCHEMA` via
`search_path`, ce qui exige une connexion directe (non poolée) : avec Neon, l'URL utilisée est
`MIGRATIONS_DATABASE_URL`, sinon `DATABASE_URL_UNPOOLED`, sinon l'URL applicative sans `-pooler`.
"""

from __future__ import annotations

import logging

from alembic import context
from sqlalchemy import text

from cmic_sync.config import get_settings
from cmic_sync.db.app_models import AppBase
from cmic_sync.db.engines import build_engine

if not logging.getLogger().handlers:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

target_metadata = AppBase.metadata


def run_migrations_offline() -> None:
    settings = get_settings()
    context.configure(url=settings.migrations_url, target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    settings = get_settings()
    engine = build_engine(settings.migrations_url, pooled=False)
    with engine.connect() as connection:
        if connection.dialect.name == "postgresql" and settings.app_db_schema:
            host = connection.engine.url.host or ""
            if "-pooler." in host:
                raise RuntimeError(
                    "Migrations via le pooler Neon refusées : fournir une URL directe "
                    "(MIGRATIONS_DATABASE_URL ou DATABASE_URL_UNPOOLED)"
                )
            schema = settings.app_db_schema
            connection.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
            connection.execute(text(f'SET search_path TO "{schema}"'))
            connection.commit()
            # Pour que l'autogénération compare bien avec ce schéma.
            connection.dialect.default_schema_name = schema

        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
