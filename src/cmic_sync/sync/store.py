"""Persistance de l'intergiciel : registre des blocages, anomalies et journal.

Chaque action (blocage, déblocage, anomalie) est écrite avec son événement de journal dans une
seule transaction : jamais d'action à moitié enregistrée (EF-03).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session, sessionmaker

from cmic_sync.db.app_models import EventLog, OrderAnomaly, X3Block
from cmic_sync.domain import BlockTarget, PlanningOrder, TargetType


def _now() -> datetime:
    return datetime.now(UTC)


X3_FAILED = "X3_FAILED"
# Un refus identique de la même cible, réessayé à chaque cycle, n'est journalisé qu'une fois par jour.
REPEAT_FAILURE_AFTER = timedelta(days=1)


def block_event_type(target_type: TargetType, *, blocked: bool) -> str:
    """BLOCK_ORDER, BLOCK_CUSTOMER, UNBLOCK_ORDER ou UNBLOCK_CUSTOMER."""
    return f"{'BLOCK' if blocked else 'UNBLOCK'}_{target_type.value}"


def _web_service_text(web_service: str | None, simulated: bool) -> str:
    if simulated:
        return f"(web service {web_service} non appelé)" if web_service else "(web service non renseigné)"
    return f"via le web service {web_service or '(non renseigné)'}"


def _order_column(target: BlockTarget, order_numbers: list[str]) -> str | None:
    if target.type is TargetType.ORDER:
        return target.key
    return order_numbers[0] if len(order_numbers) == 1 else None


def new_event(
    at: datetime,
    event_type: str,
    message: str,
    *,
    level: str = "INFO",
    order_number: str | None = None,
    customer: str | None = None,
    penalty_amount: Decimal | None = None,
    web_service: str | None = None,
    details: dict[str, Any] | None = None,
) -> EventLog:
    return EventLog(
        occurred_at=at,
        level=level,
        event_type=event_type,
        order_number=order_number[:64] if order_number else order_number,
        customer=customer[:100] if customer else customer,
        penalty_amount=penalty_amount,
        web_service=web_service[:64] if web_service else web_service,
        message=message[:1000],
        details=details,
    )


class SyncStore:
    def __init__(self, sessions: sessionmaker[Session], clock: Callable[[], datetime] = _now) -> None:
        self._sessions = sessions
        self._clock = clock

    # --- Journal ---

    def log_event(
        self,
        event_type: str,
        message: str,
        *,
        level: str = "INFO",
        order_number: str | None = None,
        customer: str | None = None,
        penalty_amount: Decimal | None = None,
        web_service: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        with self._sessions.begin() as session:
            session.add(
                self._event(
                    event_type,
                    message,
                    level=level,
                    order_number=order_number,
                    customer=customer,
                    penalty_amount=penalty_amount,
                    web_service=web_service,
                    details=details,
                )
            )

    def _logged_recently(self, event_type: str, message: str) -> bool:
        with self._sessions() as session:
            stmt = select(EventLog.id).where(
                EventLog.event_type == event_type,
                EventLog.message == message[:1000],
                EventLog.occurred_at > self._clock() - REPEAT_FAILURE_AFTER,
            )
            return session.scalar(stmt.limit(1)) is not None

    def _event(
        self,
        event_type: str,
        message: str,
        *,
        level: str = "INFO",
        order_number: str | None = None,
        customer: str | None = None,
        penalty_amount: Decimal | None = None,
        web_service: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> EventLog:
        return new_event(
            self._clock(),
            event_type,
            message,
            level=level,
            order_number=order_number,
            customer=customer,
            penalty_amount=penalty_amount,
            web_service=web_service,
            details=details,
        )

    def purge_events(self, before: datetime) -> int:
        """Rétention du journal : supprime les événements antérieurs à `before`."""
        with self._sessions.begin() as session:
            deleted = session.execute(delete(EventLog).where(EventLog.occurred_at < before)).rowcount
            if deleted:
                session.add(
                    self._event(
                        "PURGE",
                        f"{deleted} événement(s) du journal antérieurs au {before:%d/%m/%Y} supprimés",
                        details={"deleted": deleted},
                    )
                )
            return deleted

    # --- Anomalies (EF-14, EF-15, RG-04) ---

    def open_anomaly_numbers(self) -> set[str]:
        with self._sessions() as session:
            stmt = select(OrderAnomaly.order_number).where(OrderAnomaly.resolved_at.is_(None))
            return set(session.scalars(stmt))

    def open_anomaly(self, order: PlanningOrder) -> None:
        """Ouvre (ou rouvre) l'anomalie d'un numéro introuvable dans X3 et la journalise."""
        now = self._clock()
        with self._sessions.begin() as session:
            row = session.scalar(select(OrderAnomaly).where(OrderAnomaly.order_number == order.order_number))
            if row is None:
                session.add(
                    OrderAnomaly(
                        order_number=order.order_number,
                        raw_order_number=order.raw_order_number[:64],
                        customer_name=order.customer_name[:100] or None,
                        source_ref=order.source_ref,
                        first_seen_at=now,
                        last_seen_at=now,
                    )
                )
            else:
                row.resolved_at = None
                row.notified_at = None
                row.last_seen_at = now
                row.source_ref = order.source_ref
            label = order.raw_order_number or "(vide)"
            session.add(
                self._event(
                    "ANOMALY",
                    f"Numéro de commande introuvable dans X3 : {label!r} (livraison {order.source_ref})",
                    level="WARNING",
                    order_number=order.order_number,
                    customer=order.customer_name or None,
                )
            )

    def touch_anomalies(self, order_numbers: Iterable[str]) -> None:
        numbers = list(order_numbers)
        if not numbers:
            return
        with self._sessions.begin() as session:
            session.execute(
                update(OrderAnomaly)
                .where(OrderAnomaly.order_number.in_(numbers), OrderAnomaly.resolved_at.is_(None))
                .values(last_seen_at=self._clock())
            )

    def resolve_anomaly(self, order_number: str) -> None:
        now = self._clock()
        with self._sessions.begin() as session:
            session.execute(
                update(OrderAnomaly)
                .where(OrderAnomaly.order_number == order_number, OrderAnomaly.resolved_at.is_(None))
                .values(resolved_at=now, last_seen_at=now)
            )
            session.add(
                self._event(
                    "ANOMALY_RESOLVED",
                    f"Le numéro {order_number} existe désormais dans X3",
                    order_number=order_number,
                )
            )

    def unnotified_anomalies(self) -> list[OrderAnomaly]:
        """Anomalies ouvertes pas encore signalées par email (EF-15)."""
        with self._sessions() as session:
            stmt = (
                select(OrderAnomaly)
                .where(OrderAnomaly.resolved_at.is_(None), OrderAnomaly.notified_at.is_(None))
                .order_by(OrderAnomaly.first_seen_at, OrderAnomaly.id)
            )
            return list(session.scalars(stmt))

    def record_digest_sent(self, anomaly_ids: list[int], recipients: list[str]) -> None:
        now = self._clock()
        with self._sessions.begin() as session:
            session.execute(
                update(OrderAnomaly).where(OrderAnomaly.id.in_(anomaly_ids)).values(notified_at=now)
            )
            session.add(
                self._event(
                    "EMAIL",
                    f"Rapport de {len(anomaly_ids)} anomalie(s) envoyé à {', '.join(recipients)}",
                    details={"recipients": recipients, "anomalies": len(anomaly_ids)},
                )
            )

    # --- Blocages (EF-09, EF-10, EF-12) ---

    def active_blocks(self, *, simulated: bool) -> dict[BlockTarget, X3Block]:
        with self._sessions() as session:
            stmt = select(X3Block).where(X3Block.released_at.is_(None), X3Block.simulated == simulated)
            return {BlockTarget(TargetType(b.target_type), b.target_key): b for b in session.scalars(stmt)}

    def held_targets(self) -> set[BlockTarget]:
        """Cibles débloquées à la main (EF-13) à ne pas rebloquer avant `hold_until`."""
        with self._sessions() as session:
            stmt = select(X3Block.target_type, X3Block.target_key).where(
                X3Block.hold_until.is_not(None), X3Block.hold_until > self._clock()
            )
            return {BlockTarget(TargetType(t), k) for t, k in session.execute(stmt)}

    def get_block(self, block_id: int) -> X3Block | None:
        with self._sessions() as session:
            return session.get(X3Block, block_id)

    def record_block(
        self,
        target: BlockTarget,
        *,
        order_numbers: list[str],
        customer: str | None,
        amount: Decimal | None,
        reason: str,
        simulated: bool,
        web_service: str | None = None,
    ) -> None:
        now = self._clock()
        joined = ", ".join(order_numbers)
        prefix = "[SIMULATION] " if simulated else ""
        ws_text = _web_service_text(web_service, simulated)
        with self._sessions.begin() as session:
            session.add(
                X3Block(
                    target_type=target.type.value,
                    target_key=target.key,
                    order_numbers=joined[:1000],
                    customer=customer,
                    penalty_amount=amount,
                    reason=reason[:500],
                    simulated=simulated,
                    blocked_at=now,
                )
            )
            session.add(
                self._event(
                    block_event_type(target.type, blocked=True),
                    f"{prefix}Blocage {target.of_label} {ws_text} : {reason}",
                    order_number=_order_column(target, order_numbers),
                    customer=customer,
                    penalty_amount=amount,
                    web_service=web_service,
                    details={
                        "action": "BLOCK",
                        "target_type": target.type.value,
                        "target_key": target.key,
                        "orders": order_numbers,
                        "simulated": simulated,
                    },
                )
            )

    def record_release(
        self,
        block: X3Block,
        *,
        reason: str,
        released_by: str,
        hold_until: datetime | None = None,
        web_service: str | None = None,
    ) -> bool:
        """Lève un blocage du registre. Retourne False s'il était déjà levé (double clic, cycle)."""
        now = self._clock()
        target = BlockTarget(TargetType(block.target_type), block.target_key)
        orders = [o for o in block.order_numbers.split(", ") if o]
        prefix = "[SIMULATION] " if block.simulated else ""
        manual = "manuel " if released_by != "auto" else ""
        by = f" par {released_by}" if released_by != "auto" else ""
        with self._sessions.begin() as session:
            updated = session.execute(
                update(X3Block)
                .where(X3Block.id == block.id, X3Block.released_at.is_(None))
                .values(
                    released_at=now,
                    release_reason=reason[:500],
                    released_by=released_by[:64],
                    hold_until=hold_until,
                )
            ).rowcount
            if not updated:
                return False
            details: dict[str, Any] = {
                "action": "UNBLOCK",
                "target_type": target.type.value,
                "target_key": target.key,
                "orders": orders,
                "simulated": block.simulated,
                "released_by": released_by,
            }
            if hold_until is not None:
                details["hold_until"] = hold_until.isoformat()
            ws_text = _web_service_text(web_service, block.simulated)
            session.add(
                self._event(
                    block_event_type(target.type, blocked=False),
                    f"{prefix}Déblocage {manual}{target.of_label}{by} {ws_text} : {reason}",
                    order_number=_order_column(target, orders),
                    customer=block.customer,
                    penalty_amount=block.penalty_amount,
                    web_service=web_service,
                    details=details,
                )
            )
            return True

    def record_x3_failure(
        self,
        target: BlockTarget,
        *,
        blocked: bool,
        web_service: str | None,
        error: str,
        customer: str | None = None,
        order_numbers: list[str] | None = None,
        amount: Decimal | None = None,
        by: str = "auto",
        consequence: str = "",
        skip_repeat: bool = False,
    ) -> None:
        """X3 a refusé (ou n'a pas reçu) un blocage / déblocage : rien n'est noté dans le registre."""
        action = "blocage" if blocked else "déblocage"
        manual = f" (demandé par {by})" if by != "auto" else ""
        message = (
            f"Échec du {action} {target.of_label}{manual} via le web service "
            f"{web_service or '(non renseigné)'} : {error}" + (f". {consequence}" if consequence else "")
        )
        if skip_repeat and self._logged_recently(X3_FAILED, message):
            return
        self.log_event(
            X3_FAILED,
            message,
            level="ERROR",
            order_number=_order_column(target, order_numbers or []),
            customer=customer,
            penalty_amount=amount,
            web_service=web_service,
            details={
                "action": "BLOCK" if blocked else "UNBLOCK",
                "target_type": target.type.value,
                "target_key": target.key,
                "orders": order_numbers or [],
                "by": by,
                "error": error,
            },
        )
