"""Création des moteurs SQLAlchemy, identiques pour PostgreSQL (dev) et MySQL/MariaDB (prod).

Les modèles ne portent pas de schéma. Sur PostgreSQL, le schéma voulu est appliqué par moteur via
`schema_translate_map` (pas d'état de session, donc compatible avec le pooler PgBouncer de Neon).
Sur MySQL, le schéma est la base de données de l'URL.
"""

from __future__ import annotations

from sqlalchemy import URL, Engine, create_engine, make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool


def normalize_url(url: str) -> URL:
    """Force les pilotes du projet : psycopg 3 pour PostgreSQL, PyMySQL pour MySQL/MariaDB."""
    parsed = make_url(url)
    if parsed.drivername in ("postgres", "postgresql"):
        parsed = parsed.set(drivername="postgresql+psycopg")
    elif parsed.drivername in ("mysql", "mariadb"):
        parsed = parsed.set(drivername="mysql+pymysql")
    return parsed


def build_engine(url: str, *, pg_schema: str | None = None, pooled: bool = True) -> Engine:
    parsed = normalize_url(url)
    backend = parsed.get_backend_name()
    kwargs: dict = {"pool_pre_ping": True}
    if not pooled:
        kwargs["poolclass"] = NullPool

    if backend == "postgresql":
        # Pas d'instructions préparées côté serveur : sûr derrière PgBouncer (mode transaction).
        kwargs["connect_args"] = {"prepare_threshold": None}
        if pg_schema:
            kwargs["execution_options"] = {"schema_translate_map": {None: pg_schema}}
        if pooled:
            kwargs["pool_recycle"] = 240  # Neon suspend le calcul inactif après ~5 min
    elif backend == "mysql" and pooled:
        kwargs["pool_recycle"] = 3600

    return create_engine(parsed, **kwargs)


def session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def describe(engine: Engine) -> str:
    """URL lisible sans mot de passe, pour les logs et `cmic-sync check`."""
    return engine.url.render_as_string(hide_password=True)
