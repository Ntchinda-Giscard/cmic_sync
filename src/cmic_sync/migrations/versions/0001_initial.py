"""Base de l'intergiciel : blocages, anomalies, journal, paramètres, administrateurs

Revision ID: 0001
Revises:
Create Date: 2026-12-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from cmic_sync.db.types import Money, UTCDateTime

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BigIntPK = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "x3_block",
        sa.Column("id", BigIntPK, autoincrement=True, nullable=False),
        sa.Column("target_type", sa.String(16), nullable=False),
        sa.Column("target_key", sa.String(64), nullable=False),
        sa.Column("order_numbers", sa.String(1000), nullable=False),
        sa.Column("customer", sa.String(64), nullable=True),
        sa.Column("penalty_amount", Money(), nullable=True),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("simulated", sa.Boolean(), nullable=False),
        sa.Column("blocked_at", UTCDateTime(), nullable=False),
        sa.Column("released_at", UTCDateTime(), nullable=True),
        sa.Column("release_reason", sa.String(500), nullable=True),
        sa.Column("released_by", sa.String(64), nullable=True),
        sa.Column("hold_until", UTCDateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_x3_block")),
    )
    op.create_index(
        op.f("ix_x3_block_target_type_target_key_released_at"),
        "x3_block",
        ["target_type", "target_key", "released_at"],
    )

    op.create_table(
        "order_anomaly",
        sa.Column("id", BigIntPK, autoincrement=True, nullable=False),
        sa.Column("order_number", sa.String(64), nullable=False),
        sa.Column("raw_order_number", sa.String(64), nullable=False),
        sa.Column("customer_name", sa.String(100), nullable=True),
        sa.Column("source_ref", sa.String(64), nullable=True),
        sa.Column("first_seen_at", UTCDateTime(), nullable=False),
        sa.Column("last_seen_at", UTCDateTime(), nullable=False),
        sa.Column("resolved_at", UTCDateTime(), nullable=True),
        sa.Column("notified_at", UTCDateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_order_anomaly")),
        sa.UniqueConstraint("order_number", name=op.f("uq_order_anomaly_order_number")),
    )

    op.create_table(
        "event_log",
        sa.Column("id", BigIntPK, autoincrement=True, nullable=False),
        sa.Column("occurred_at", UTCDateTime(), nullable=False),
        sa.Column("level", sa.String(16), nullable=False),
        sa.Column("event_type", sa.String(32), nullable=False),
        sa.Column("order_number", sa.String(64), nullable=True),
        sa.Column("customer", sa.String(100), nullable=True),
        sa.Column("penalty_amount", Money(), nullable=True),
        sa.Column("message", sa.String(1000), nullable=False),
        sa.Column("details", sa.JSON(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_event_log")),
    )
    op.create_index(op.f("ix_event_log_occurred_at"), "event_log", ["occurred_at"])
    op.create_index(op.f("ix_event_log_event_type"), "event_log", ["event_type"])
    op.create_index(op.f("ix_event_log_order_number"), "event_log", ["order_number"])

    op.create_table(
        "app_setting",
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("updated_at", UTCDateTime(), nullable=False),
        sa.Column("updated_by", sa.String(64), nullable=True),
        sa.PrimaryKeyConstraint("name", name=op.f("pk_app_setting")),
    )

    op.create_table(
        "admin_user",
        sa.Column("id", BigIntPK, autoincrement=True, nullable=False),
        sa.Column("username", sa.String(64), nullable=False),
        sa.Column("password_hash", sa.String(255), nullable=False),
        sa.Column("created_at", UTCDateTime(), nullable=False),
        sa.Column("last_login_at", UTCDateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_admin_user")),
        sa.UniqueConstraint("username", name=op.f("uq_admin_user_username")),
    )


def downgrade() -> None:
    op.drop_table("admin_user")
    op.drop_table("app_setting")
    op.drop_table("event_log")
    op.drop_table("order_anomaly")
    op.drop_table("x3_block")
