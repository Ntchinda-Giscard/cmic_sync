"""Création des moteurs SQLAlchemy.

- Base source (outil de planification) : MySQL/MariaDB en production, PostgreSQL Neon en dev. Les
  modèles ne portent pas de schéma ; sur PostgreSQL il est appliqué par `schema_translate_map` (pas
  d'état de session, donc compatible avec le pooler PgBouncer de Neon). Sur MySQL, le schéma est la
  base de données de l'URL.
- Base propre de l'intergiciel : fichier SQLite, créé s'il n'existe pas.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sqlalchemy import URL, Engine, create_engine, event, make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

CONNECT_TIMEOUT_SECONDS = 10


def normalize_url(url: str | URL) -> URL:
    """Force les pilotes du projet : psycopg 3 pour PostgreSQL, PyMySQL pour MySQL/MariaDB."""
    parsed = make_url(url)
    if parsed.drivername in ("postgres", "postgresql"):
        parsed = parsed.set(drivername="postgresql+psycopg")
    elif parsed.drivername in ("mysql", "mariadb"):
        parsed = parsed.set(drivername="mysql+pymysql")
    return parsed


def build_engine(url: str | URL, *, pg_schema: str | None = None, pooled: bool = True) -> Engine:
    parsed = normalize_url(url)
    backend = parsed.get_backend_name()
    kwargs: dict[str, Any] = {"pool_pre_ping": True}
    if not pooled:
        kwargs["poolclass"] = NullPool

    if backend == "postgresql":
        # Pas d'instructions préparées côté serveur : sûr derrière PgBouncer (mode transaction).
        kwargs["connect_args"] = {"prepare_threshold": None, "connect_timeout": CONNECT_TIMEOUT_SECONDS}
        if pg_schema:
            kwargs["execution_options"] = {"schema_translate_map": {None: pg_schema}}
        if pooled:
            kwargs["pool_recycle"] = 240  # Neon suspend le calcul inactif après ~5 min
    elif backend == "mysql":
        kwargs["connect_args"] = {"connect_timeout": CONNECT_TIMEOUT_SECONDS}
        if pooled:
            kwargs["pool_recycle"] = 3600

    return create_engine(parsed, **kwargs)


def build_sqlite_engine(path: Path) -> Engine:
    """Base propre de l'intergiciel. Le fichier (et son dossier) est créé au besoin.

    Partagée par l'interface web et la boucle de traitement (threads différents) : mode WAL pour
    lire pendant une écriture, et attente jusqu'à 30 s si la base est verrouillée.
    """
    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(
        URL.create("sqlite+pysqlite", database=str(path)),
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    event.listen(engine, "connect", _sqlite_pragmas)
    return engine


def _sqlite_pragmas(dbapi_connection: Any, _record: Any) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def describe(engine: Engine) -> str:
    """URL lisible sans mot de passe, pour les logs et `cmic-sync check`."""
    return engine.url.render_as_string(hide_password=True)
