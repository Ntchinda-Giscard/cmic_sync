"""Journal : web service X3 appelé, types distincts commande / client

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-21
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("event_log") as batch:
        batch.add_column(sa.Column("web_service", sa.String(64), nullable=True))

    # Anciens types génériques : la cible figurait dans le message (« Blocage ORDER … »).
    for old, kind in (("BLOCK", "Blocage"), ("UNBLOCK", "Déblocage")):
        for target in ("ORDER", "CUSTOMER"):
            op.execute(
                sa.text(
                    "UPDATE event_log SET event_type = :new "
                    "WHERE event_type = :old AND (message LIKE :p1 OR message LIKE :p2)"
                ).bindparams(
                    new=f"{old}_{target}",
                    old=old,
                    p1=f"%{kind} {target} %",
                    p2=f"%{kind} manuel {target} %",
                )
            )
    op.execute(
        sa.text(
            "UPDATE event_log SET event_type = 'CYCLE' WHERE event_type = 'ERROR' AND message LIKE :p"
        ).bindparams(p="Cycle interrompu%")
    )


def downgrade() -> None:
    for target in ("ORDER", "CUSTOMER"):
        op.execute(f"UPDATE event_log SET event_type = 'BLOCK' WHERE event_type = 'BLOCK_{target}'")
        op.execute(f"UPDATE event_log SET event_type = 'UNBLOCK' WHERE event_type = 'UNBLOCK_{target}'")
    with op.batch_alter_table("event_log") as batch:
        batch.drop_column("web_service")
