"""Lectures pour les pages de l'interface (tableau de bord, blocages, anomalies, journal)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from urllib.parse import urlencode

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from cmic_sync.db.app_models import EventLog, OrderAnomaly, X3Block

EVENT_TYPES = (
    ("ANOMALY", "Anomalie"),
    ("ANOMALY_RESOLVED", "Anomalie résolue"),
    ("BLOCK", "Blocage"),
    ("UNBLOCK", "Déblocage"),
    ("EMAIL", "Email envoyé"),
    ("EMAIL_FAILED", "Échec d'email"),
    ("CONFIG", "Paramètres"),
    ("SERVICE", "Service"),
    ("AUTH", "Connexion"),
    ("ERROR", "Erreur"),
    ("PURGE", "Purge du journal"),
)
LEVELS = ("INFO", "WARNING", "ERROR")


@dataclass
class DashboardCounts:
    active_blocks: int
    simulated_blocks: int
    open_anomalies: int
    unnotified_anomalies: int
    errors_24h: int


def _count(session: Session, stmt: Select) -> int:
    return session.scalar(select(func.count()).select_from(stmt.subquery())) or 0


def dashboard_counts(sessions: sessionmaker[Session], now: datetime) -> DashboardCounts:
    with sessions() as s:
        active = select(X3Block.id).where(X3Block.released_at.is_(None))
        anomalies = select(OrderAnomaly.id).where(OrderAnomaly.resolved_at.is_(None))
        return DashboardCounts(
            active_blocks=_count(s, active.where(X3Block.simulated.is_(False))),
            simulated_blocks=_count(s, active.where(X3Block.simulated.is_(True))),
            open_anomalies=_count(s, anomalies),
            unnotified_anomalies=_count(s, anomalies.where(OrderAnomaly.notified_at.is_(None))),
            errors_24h=_count(
                s,
                select(EventLog.id).where(
                    EventLog.level == "ERROR", EventLog.occurred_at >= now - timedelta(hours=24)
                ),
            ),
        )


def recent_events(sessions: sessionmaker[Session], limit: int = 10) -> list[EventLog]:
    with sessions() as s:
        stmt = select(EventLog).order_by(EventLog.occurred_at.desc(), EventLog.id.desc()).limit(limit)
        return list(s.scalars(stmt))


def list_blocks(sessions: sessionmaker[Session], *, active: bool, limit: int = 500) -> list[X3Block]:
    with sessions() as s:
        if active:
            stmt = select(X3Block).where(X3Block.released_at.is_(None)).order_by(X3Block.blocked_at.desc())
        else:
            stmt = (
                select(X3Block).where(X3Block.released_at.is_not(None)).order_by(X3Block.released_at.desc())
            )
        return list(s.scalars(stmt.limit(limit)))


def list_anomalies(sessions: sessionmaker[Session], *, open_: bool, limit: int = 500) -> list[OrderAnomaly]:
    with sessions() as s:
        if open_:
            stmt = (
                select(OrderAnomaly)
                .where(OrderAnomaly.resolved_at.is_(None))
                .order_by(OrderAnomaly.first_seen_at.desc())
            )
        else:
            stmt = (
                select(OrderAnomaly)
                .where(OrderAnomaly.resolved_at.is_not(None))
                .order_by(OrderAnomaly.resolved_at.desc())
            )
        return list(s.scalars(stmt.limit(limit)))


def _parse_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


@dataclass
class LogFilter:
    date_from: date | None = None
    date_to: date | None = None
    event_type: str | None = None
    level: str | None = None
    search: str | None = None

    @classmethod
    def from_params(cls, params: Mapping[str, str]) -> LogFilter:
        event_type = params.get("type") or None
        level = params.get("level") or None
        return cls(
            date_from=_parse_date(params.get("from")),
            date_to=_parse_date(params.get("to")),
            event_type=event_type if event_type in dict(EVENT_TYPES) else None,
            level=level if level in LEVELS else None,
            search=(params.get("q") or "").strip()[:100] or None,
        )

    def query_string(self, **extra: object) -> str:
        params = {
            "from": self.date_from.isoformat() if self.date_from else "",
            "to": self.date_to.isoformat() if self.date_to else "",
            "type": self.event_type or "",
            "level": self.level or "",
            "q": self.search or "",
            **{k: str(v) for k, v in extra.items()},
        }
        return urlencode({k: v for k, v in params.items() if v})

    def statement(self, tz: tzinfo) -> Select[tuple[EventLog]]:
        stmt = select(EventLog)
        if self.date_from:
            stmt = stmt.where(EventLog.occurred_at >= _local_midnight(self.date_from, tz))
        if self.date_to:
            stmt = stmt.where(EventLog.occurred_at < _local_midnight(self.date_to + timedelta(days=1), tz))
        if self.event_type:
            stmt = stmt.where(EventLog.event_type == self.event_type)
        if self.level:
            stmt = stmt.where(EventLog.level == self.level)
        if self.search:
            term = self.search
            stmt = stmt.where(
                or_(
                    EventLog.order_number.icontains(term, autoescape=True),
                    EventLog.customer.icontains(term, autoescape=True),
                    EventLog.message.icontains(term, autoescape=True),
                )
            )
        return stmt


def _local_midnight(day: date, tz: tzinfo) -> datetime:
    return datetime.combine(day, time.min, tzinfo=tz).astimezone(UTC)


def query_logs(
    sessions: sessionmaker[Session], f: LogFilter, tz: tzinfo, *, page: int, per_page: int = 50
) -> tuple[list[EventLog], int]:
    stmt = f.statement(tz)
    with sessions() as s:
        total = _count(s, stmt)
        rows = s.scalars(
            stmt.order_by(EventLog.occurred_at.desc(), EventLog.id.desc())
            .offset((page - 1) * per_page)
            .limit(per_page)
        )
        return list(rows), total


def iter_logs(sessions: sessionmaker[Session], f: LogFilter, tz: tzinfo) -> Iterator[EventLog]:
    stmt = f.statement(tz).order_by(EventLog.occurred_at.desc(), EventLog.id.desc())
    with sessions() as s:
        yield from s.scalars(stmt.execution_options(yield_per=1000))
