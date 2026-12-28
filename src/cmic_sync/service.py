"""Assemblage des composants.

- Base propre (SQLite, `APP_DB_PATH`) : ouverte une fois, migrée au démarrage.
- Connexions à l'outil de planification et à X3 : reconstruites quand leurs paramètres changent
  dans l'interface (comparaison à chaque cycle).
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from cmic_sync.admins import admin_count, upsert_admin
from cmic_sync.config import Settings
from cmic_sync.config_store import ConfigStore
from cmic_sync.db.app_models import X3Block
from cmic_sync.db.engines import build_engine, build_sqlite_engine, describe, session_factory
from cmic_sync.db.migrate import upgrade_to_head
from cmic_sync.db.source_models import Livraison
from cmic_sync.domain import BlockTarget, TargetType
from cmic_sync.managed_config import ManagedConfig, SourceDbConfig, X3Config
from cmic_sync.planning.source import LivraisonSource, OverdueRule, SourceUnavailable
from cmic_sync.security import cipher_from_settings
from cmic_sync.sync.engine import SyncEngine
from cmic_sync.sync.store import SyncStore
from cmic_sync.x3.gateway import X3Gateway, build_gateway
from cmic_sync.x3.soap import X3Error

log = logging.getLogger(__name__)


def build_source_engine(settings: Settings, source: SourceDbConfig) -> Engine:
    """Connexion saisie dans l'interface si elle est complète, sinon SOURCE_DATABASE_URL / DATABASE_URL."""
    if source.configured:
        return build_engine(source.url())
    if settings.source_database_url:
        return build_engine(settings.source_database_url, pg_schema=settings.source_db_schema)
    raise SourceUnavailable(
        "base de l'outil de planification non configurée (Paramètres > Base source, ou SOURCE_DATABASE_URL)"
    )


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
        self.app_engine = app_engine or build_sqlite_engine(settings.app_db_path)
        self.sessions = session_factory(self.app_engine)
        self.store = SyncStore(self.sessions)
        self.config_store = ConfigStore(self.sessions, settings, cipher_from_settings(settings))
        self.tz = ZoneInfo(settings.display_timezone)
        self._lock = threading.Lock()
        self._connections: _Connections | None = None

    # --- Base propre ---

    def migrate(self) -> None:
        upgrade_to_head(self.app_engine)

    def ensure_env_admin(self) -> bool:
        """Crée ADMIN_USERNAME / ADMIN_PASSWORD s'il n'existe encore aucun administrateur."""
        s = self.settings
        if not s.admin_username or not s.admin_password or admin_count(self.sessions):
            return False
        upsert_admin(self.sessions, s.admin_username, s.admin_password.get_secret_value())
        log.info("Administrateur %r créé depuis ADMIN_USERNAME / ADMIN_PASSWORD", s.admin_username)
        return True

    def load_config(self) -> ManagedConfig:
        return self.config_store.load()

    # --- Connexions source / X3 ---

    def connections(self, config: ManagedConfig) -> tuple[Engine, X3Gateway]:
        with self._lock:
            current = self._connections
            if current is None or current.source != config.source or current.x3 != config.x3:
                gateway = build_gateway(config.x3, tz=self.tz)
                try:
                    engine = build_source_engine(self.settings, config.source)
                except BaseException:
                    gateway.close()
                    raise
                if current is not None:
                    current.close()
                current = self._connections = _Connections(config.source, config.x3, engine, gateway)
            return current.engine, current.gateway

    def sync_engine(self, config: ManagedConfig) -> SyncEngine:
        engine, gateway = self.connections(config)
        p = config.processing
        return SyncEngine(
            LivraisonSource(
                engine,
                OverdueRule(delay_days=p.delay_days, excluded_statuses=p.excluded_status_list),
                today=lambda: datetime.now(self.tz).date(),
            ),
            gateway,
            self.store,
            dry_run=p.dry_run,
            block_trigger=p.block_trigger,
            max_threshold=p.max_threshold,
            account_target=p.account_target,
        )

    # --- Actions de l'interface ---

    def release_block(self, block_id: int, *, reason: str, by: str, hold_hours: int) -> X3Block:
        """Déblocage manuel (EF-13). Un blocage réel est levé dans X3 avant d'être noté levé."""
        block = self.store.get_block(block_id)
        if block is None:
            raise LookupError("blocage introuvable")
        if block.released_at is not None:
            raise LookupError("ce blocage est déjà levé")
        target = BlockTarget(TargetType(block.target_type), block.target_key)
        config = self.load_config()
        web_service = config.x3.block_publication(target.type)
        if not block.simulated:
            _, gateway = self.connections(config)
            try:
                gateway.set_block(target, blocked=False, reason=f"Déblocage manuel par {by} : {reason}")
            except X3Error as exc:
                self.store.record_x3_failure(
                    target,
                    blocked=False,
                    web_service=web_service,
                    error=str(exc),
                    customer=block.customer,
                    order_numbers=[o for o in block.order_numbers.split(", ") if o],
                    amount=block.penalty_amount,
                    by=by,
                    consequence="Le blocage reste actif",
                )
                raise
        hold_until = datetime.now(UTC) + timedelta(hours=hold_hours) if hold_hours > 0 else None
        released = self.store.record_release(
            block, reason=reason, released_by=by, hold_until=hold_until, web_service=web_service
        )
        if not released:
            raise LookupError("ce blocage vient d'être levé par ailleurs")
        return block

    def test_source(self, source: SourceDbConfig) -> str:
        engine = build_source_engine(self.settings, source)
        try:
            with Session(engine) as session:
                count = session.scalar(select(func.count()).select_from(Livraison))
            origin = "paramètres de l'interface" if source.configured else "variable d'environnement"
            return f"Connexion réussie ({origin}, {describe(engine)}) : {count} livraisons lisibles."
        finally:
            engine.dispose()

    def test_x3(self, x3: X3Config) -> str:
        gateway = build_gateway(x3, tz=self.tz)
        try:
            gateway.ping()
        finally:
            gateway.close()
        if x3.backend == "fake":
            return "X3 simulé : aucun appel réel n'est fait (choisir le backend SOAP pour la production)."
        return (
            f"Connexion X3 réussie : le web service de blocage {x3.order_block_publication} "
            f"répond (pool {x3.pool_alias}). Rien n'a été bloqué."
        )

    def close(self) -> None:
        with self._lock:
            if self._connections is not None:
                self._connections.close()
                self._connections = None
        self.app_engine.dispose()
