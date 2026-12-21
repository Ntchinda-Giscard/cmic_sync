"""Assemblage des composants : base applicative (longue durée) et connexions source / X3,
reconstruites quand leurs paramètres changent dans l'interface."""

from __future__ import annotations

import threading
from dataclasses import dataclass

from sqlalchemy import Engine

from cmic_sync.config import Settings
from cmic_sync.config_store import ConfigStore
from cmic_sync.db.engines import build_engine, session_factory
from cmic_sync.managed_config import ManagedConfig, SourceDbConfig, X3Config
from cmic_sync.planning.source import LivraisonSource
from cmic_sync.security import cipher_from_settings
from cmic_sync.sync.engine import SyncEngine
from cmic_sync.sync.store import SyncStore
from cmic_sync.x3.gateway import X3Gateway, build_gateway


def build_app_engine(settings: Settings) -> Engine:
    return build_engine(settings.app_database_url, pg_schema=settings.app_db_schema)


def build_source_engine(settings: Settings, source: SourceDbConfig) -> Engine:
    """Paramètres saisis dans l'interface s'ils sont complets, sinon SOURCE_DATABASE_URL / DATABASE_URL."""
    if source.configured:
        return build_engine(source.url())
    return build_engine(settings.source_database_url, pg_schema=settings.source_db_schema)


@dataclass
class _Connections:
    source: SourceDbConfig
    x3: X3Config
    engine: Engine
    gateway: X3Gateway

    def close(self) -> None:
        self.gateway.close()
        self.engine.dispose()


class Service:
    def __init__(self, settings: Settings, app_engine: Engine | None = None) -> None:
        self.settings = settings
        self.app_engine = app_engine or build_app_engine(settings)
        self.sessions = session_factory(self.app_engine)
        self.store = SyncStore(self.sessions)
        self.config_store = ConfigStore(self.sessions, settings, cipher_from_settings(settings))
        self.interval_seconds = settings.sync_interval_seconds
        self._lock = threading.Lock()
        self._connections: _Connections | None = None

    def load_config(self) -> ManagedConfig:
        return self.config_store.load()

    def connections(self, config: ManagedConfig) -> tuple[Engine, X3Gateway]:
        with self._lock:
            current = self._connections
            if current is None or current.source != config.source or current.x3 != config.x3:
                gateway = build_gateway(config.x3)
                engine = build_source_engine(self.settings, config.source)
                if current is not None:
                    current.close()
                current = self._connections = _Connections(config.source, config.x3, engine, gateway)
            return current.engine, current.gateway

    def sync_engine(self, config: ManagedConfig) -> SyncEngine:
        engine, gateway = self.connections(config)
        p = config.processing
        return SyncEngine(
            LivraisonSource(engine),
            gateway,
            self.store,
            dry_run=p.dry_run,
            block_trigger=p.block_trigger,
            max_threshold=p.max_threshold,
            account_target=p.account_target,
        )

    def close(self) -> None:
        with self._lock:
            if self._connections is not None:
                self._connections.close()
                self._connections = None
        self.app_engine.dispose()
