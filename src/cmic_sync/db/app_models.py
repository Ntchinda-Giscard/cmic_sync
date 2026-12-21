"""Tables propres à l'intergiciel, dans son fichier SQLite. Schéma géré par Alembic
(`cmic_sync/migrations`, appliqué automatiquement au démarrage).

Montants en texte exact (`Money`), horodatages UTC sans fuseau (`UTCDateTime`).
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, Index, Integer, MetaData, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from cmic_sync.db.types import Money, UTCDateTime

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

# BIGINT auto-incrémenté partout, sauf SQLite qui n'auto-incrémente que INTEGER.
BigIntPK = BigInteger().with_variant(Integer(), "sqlite")


class AppBase(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class X3Block(AppBase):
    """Registre des blocages posés par l'intergiciel (EF-09, EF-10, EF-12).

    Un blocage est actif tant que `released_at` est nul. Seuls les blocages de ce registre sont
    levés : ceux posés par d'autres processus X3 ne sont jamais touchés.
    """

    __tablename__ = "x3_block"
    __table_args__ = (Index(None, "target_type", "target_key", "released_at"),)

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    target_type: Mapped[str] = mapped_column(String(16))  # ORDER | CUSTOMER
    target_key: Mapped[str] = mapped_column(String(64))
    order_numbers: Mapped[str] = mapped_column(String(1000))
    customer: Mapped[str | None] = mapped_column(String(64))
    penalty_amount: Mapped[Decimal | None] = mapped_column(Money())
    reason: Mapped[str] = mapped_column(String(500))
    simulated: Mapped[bool] = mapped_column(Boolean, default=False)
    blocked_at: Mapped[datetime] = mapped_column(UTCDateTime())
    released_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    release_reason: Mapped[str | None] = mapped_column(String(500))
    released_by: Mapped[str | None] = mapped_column(String(64))
    # Déblocage manuel (EF-13) : pas de nouveau blocage automatique de la cible avant cette date.
    hold_until: Mapped[datetime | None] = mapped_column(UTCDateTime())


class OrderAnomaly(AppBase):
    """Numéro de commande lu dans l'outil de planification mais introuvable dans X3 (EF-14, RG-04)."""

    __tablename__ = "order_anomaly"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    order_number: Mapped[str] = mapped_column(String(64), unique=True)
    raw_order_number: Mapped[str] = mapped_column(String(64))
    customer_name: Mapped[str | None] = mapped_column(String(100))
    source_ref: Mapped[str | None] = mapped_column(String(64))
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime())
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime())
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    notified_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class EventLog(AppBase):
    """Journal de toutes les actions : blocages, déblocages, anomalies, emails, erreurs (RG-05)."""

    __tablename__ = "event_log"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    level: Mapped[str] = mapped_column(String(16))
    event_type: Mapped[str] = mapped_column(String(32), index=True)
    order_number: Mapped[str | None] = mapped_column(String(64), index=True)
    customer: Mapped[str | None] = mapped_column(String(100))
    penalty_amount: Mapped[Decimal | None] = mapped_column(Money())
    # Web service X3 appelé (ou qui l'aurait été en simulation) pour un blocage / déblocage.
    web_service: Mapped[str | None] = mapped_column(String(64))
    message: Mapped[str] = mapped_column(String(1000))
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class AppSetting(AppBase):
    """Paramètres saisis dans l'interface (une ligne par section, JSON ; secrets chiffrés, EF-20)
    et état interne du service (clés `state.*`)."""

    __tablename__ = "app_setting"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime())
    updated_by: Mapped[str | None] = mapped_column(String(64))


class AdminUser(AppBase):
    """Administrateurs de l'interface (EF-19). Mot de passe haché (scrypt)."""

    __tablename__ = "admin_user"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime())
    last_login_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
