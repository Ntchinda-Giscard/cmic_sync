"""Assemblage des composants à partir de la configuration."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import Engine

from cmic_sync.config import Settings
from cmic_sync.db.engines import build_engine, session_factory
from cmic_sync.planning.source import LivraisonSource
from cmic_sync.sync.engine import SyncEngine
from cmic_sync.sync.store import SyncStore
from cmic_sync.x3.gateway import X3Gateway, build_gateway


@dataclass
class Runtime:
    settings: Settings
    source_engine: Engine
    app_engine: Engine
    gateway: X3Gateway
    store: SyncStore
    sync: SyncEngine

    def close(self) -> None:
        self.gateway.close()
        self.source_engine.dispose()
        self.app_engine.dispose()


def build_source_engine(settings: Settings) -> Engine:
    return build_engine(settings.source_database_url, pg_schema=settings.source_db_schema)


def build_app_engine(settings: Settings) -> Engine:
    return build_engine(settings.app_database_url, pg_schema=settings.app_db_schema)


def build_runtime(settings: Settings) -> Runtime:
    source_engine = build_source_engine(settings)
    app_engine = build_app_engine(settings)
    gateway = build_gateway(settings)
    store = SyncStore(session_factory(app_engine))
    sync = SyncEngine(
        LivraisonSource(source_engine),
        gateway,
        store,
        dry_run=settings.sync_dry_run,
        block_trigger=settings.block_trigger,
        max_threshold=settings.penalty_max_threshold,
        account_target=settings.account_customer_block_target,
    )
    return Runtime(settings, source_engine, app_engine, gateway, store, sync)
