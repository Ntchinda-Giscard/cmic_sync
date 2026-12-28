"""Règle de retard : blocage quand aujourd'hui dépasse `livraison.date_d` de plus de N jours."""

from datetime import date, timedelta

import pytest
from conftest import livraison
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from cmic_sync.db.app_models import EventLog, X3Block
from cmic_sync.db.source_models import Livraison, SourceBase
from cmic_sync.domain import BlockTarget, PenaltyStatus, TargetType
from cmic_sync.managed_config import ProcessingConfig
from cmic_sync.planning.source import LivraisonSource, OverdueRule
from cmic_sync.worker import run_once

DUE, NONE, DELIVERED = PenaltyStatus.DUE, PenaltyStatus.NONE, PenaltyStatus.DELIVERED
TODAY = date(2026, 12, 28)


@pytest.fixture
def read(tmp_path):
    """Lit des livraisons à travers la vraie requête, à la date TODAY."""

    def _read(*rows, rule: OverdueRule | None = None):
        engine = create_engine(f"sqlite:///{(tmp_path / 'livraisons.db').as_posix()}")
        SourceBase.metadata.create_all(engine)
        with Session(engine) as session, session.begin():
            session.add_all(rows)
        try:
            return LivraisonSource(engine, rule, today=lambda: TODAY).fetch_orders()
        finally:
            engine.dispose()

    return _read


@pytest.mark.parametrize(
    ("days_ago", "expected"), [(0, NONE), (14, NONE), (15, NONE), (16, DUE), (90, DUE), (-5, NONE)]
)
def test_order_is_due_once_the_delay_is_exceeded(read, days_ago, expected):
    [order] = read(livraison("L1", "ORD-1", date_d=TODAY - timedelta(days=days_ago)))
    assert order.penalty_status is expected


def test_the_reason_gives_the_planned_date(read):
    [order] = read(livraison("L1", "ORD-1", date_d=date(2026, 12, 1)))
    assert order.due_reason == "enlèvement prévu le 01/12/2026, délai de 15 jours dépassé"


@pytest.mark.parametrize("statut", ["Livré", "livré ", "LIVRE"])
def test_delivered_orders_are_never_due(read, statut):
    [order] = read(livraison("L1", "ORD-1", date_d=date(2026, 9, 1), statut=statut))
    assert (order.penalty_status, order.date_unusable) == (DELIVERED, False)


def test_delay_and_ignored_statuses_are_configurable(read):
    rule = OverdueRule(delay_days=30, excluded_statuses=())
    orders = read(
        livraison("L1", "ORD-1", date_d=TODAY - timedelta(days=30), statut="Livré"),
        livraison("L2", "ORD-2", date_d=TODAY - timedelta(days=31), statut="Livré"),
        rule=rule,
    )
    assert [o.penalty_status for o in orders] == [NONE, DUE]


@pytest.mark.parametrize("bad_date", [date(1, 1, 1), date(26, 9, 30)])
def test_an_unusable_date_never_blocks_but_is_reported(read, bad_date):
    pending, delivered = read(
        livraison("L1", "ORD-1", date_d=bad_date),
        livraison("L2", "ORD-2", date_d=bad_date, statut="Livré"),
    )
    assert (pending.penalty_status, pending.date_unusable) == (NONE, True)
    assert delivered.date_unusable is False


def test_clearing_the_ignored_statuses_ignores_none():
    assert ProcessingConfig().excluded_status_list == ("Livré",)
    assert ProcessingConfig(excluded_statuses=None).excluded_status_list == ()


def test_a_full_cycle_simulates_the_block_of_overdue_orders_only(service, source_url):
    late = date.today() - timedelta(days=60)
    engine = create_engine(source_url)
    with Session(engine) as session, session.begin():
        session.add_all(
            [
                livraison("LIV-3", "METAL2609BC00003", date_d=late),
                livraison("LIV-4", "METAL2609BC00004", date_d=late, statut="Livré"),
                livraison("LIV-5", "METAL2609BC00005", date_d=date(1, 1, 1)),
            ]
        )
    engine.dispose()

    report = run_once(service)

    assert (report.blocks_applied, report.dates_unusable) == (1, 1)
    assert "dates inexploitables : 1" in report.summary()
    with service.sessions() as session:
        [block] = session.scalars(select(X3Block))
        [event] = session.scalars(select(EventLog).where(EventLog.event_type == "BLOCK_ORDER"))
    assert (block.target_type, block.target_key, block.simulated) == ("ORDER", "METAL2609BC00003", True)
    assert block.penalty_amount is None
    assert (event.web_service, event.details["simulated"]) == ("AOWSIMPORT", True)


def test_a_blocked_order_is_released_once_marked_as_delivered(service, source_url):
    number = "METAL2609BC00003"
    engine = create_engine(source_url)

    def update(code: str, **values) -> None:
        with Session(engine) as session, session.begin():
            row = session.get(Livraison, code)
            for name, value in values.items():
                setattr(row, name, value)

    with Session(engine) as session, session.begin():
        late = date.today() - timedelta(days=60)
        session.add_all([livraison("LIV-3", number, date_d=late), livraison("LIV-4", number)])
    assert run_once(service).blocks_applied == 1

    update("LIV-3", statut="Livré")  # LIV-4 n'est pas livrée : livraison partielle
    assert run_once(service).blocks_released == 0
    update("LIV-4", statut="Livré")
    report = run_once(service)
    again = run_once(service)
    engine.dispose()

    assert (report.blocks_released, again.blocks_released, again.blocks_applied) == (1, 0, 0)
    with service.sessions() as session:
        [block] = session.scalars(select(X3Block))
    assert (block.released_by, block.release_reason) == (
        "auto",
        "Commande livrée dans l'outil de planification",
    )
    assert BlockTarget(TargetType.ORDER, number) not in service.store.active_blocks(simulated=True)
