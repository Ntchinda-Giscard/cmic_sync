from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from cmic_sync.db.app_models import EventLog
from cmic_sync.domain import BlockTarget, CustomerKind, PenaltyStatus, PlanningOrder, TargetType, X3Order
from cmic_sync.planning.source import SourceUnavailable
from cmic_sync.sync.engine import SyncEngine
from cmic_sync.worker import run_once
from cmic_sync.x3.gateway import FakeX3Gateway
from cmic_sync.x3.soap import X3TransportError

DUE, PAID = PenaltyStatus.DUE, PenaltyStatus.PAID


class ListSource:
    def __init__(self, *orders: PlanningOrder) -> None:
        self.orders = list(orders)

    def fetch_orders(self) -> list[PlanningOrder]:
        return list(self.orders)


def line(number: str, *, status=None, amount=None, customer="CLIENT TEST") -> PlanningOrder:
    return PlanningOrder(
        source_ref=f"L-{number}",
        order_number=number,
        raw_order_number=number,
        customer_name=customer,
        pickup_date=None,
        penalty_amount=Decimal(amount) if amount is not None else None,
        penalty_status=status,
    )


def order_target(number: str) -> BlockTarget:
    return BlockTarget(TargetType.ORDER, number)


def events(sessions, event_type: str) -> list[EventLog]:
    with sessions() as session:
        return list(session.scalars(select(EventLog).where(EventLog.event_type == event_type)))


# --- Détection des numéros inconnus (EF-14, RG-04) ---


def test_unknown_order_opens_a_single_anomaly_across_cycles(sessions, store):
    engine = SyncEngine(ListSource(line("ORD-404")), FakeX3Gateway(orders={}), store, dry_run=False)

    first, second = engine.run_cycle(), engine.run_cycle()

    assert (first.anomalies_new, second.anomalies_new) == (1, 0)
    assert second.anomalies_open == 1
    assert len(events(sessions, "ANOMALY")) == 1


def test_anomaly_is_resolved_once_the_order_exists_in_x3(store):
    x3_orders: dict[str, X3Order] = {}
    engine = SyncEngine(ListSource(line("ORD-1")), FakeX3Gateway(orders=x3_orders), store, dry_run=False)
    engine.run_cycle()

    x3_orders["ORD-1"] = X3Order("ORD-1", None)
    report = engine.run_cycle()

    assert (report.anomalies_resolved, report.anomalies_open) == (1, 0)
    assert store.open_anomaly_numbers() == set()


def test_blank_order_number_is_an_anomaly_without_calling_x3(store):
    class NoBlankLookup(FakeX3Gateway):
        def get_order(self, order_number):
            assert order_number, "X3 ne doit pas être interrogé avec un numéro vide"
            return super().get_order(order_number)

    report = SyncEngine(ListSource(line("")), NoBlankLookup(orders={}), store, dry_run=False).run_cycle()

    assert report.anomalies_new == 1


def test_without_penalty_data_only_detection_runs(store):
    gateway = FakeX3Gateway(orders={"ORD-1": X3Order("ORD-1", None)})

    report = SyncEngine(ListSource(line("ORD-1")), gateway, store, dry_run=False).run_cycle()

    assert not report.penalty_data_available
    assert gateway.block_calls == []


# --- Blocage / déblocage ---


def test_due_penalty_blocks_the_order_of_a_miscellaneous_customer_once(sessions, store):
    gateway = FakeX3Gateway(
        orders={"ORD-1": X3Order("ORD-1", "DIV01")},
        customer_kinds={"DIV01": CustomerKind.MISCELLANEOUS},
    )
    engine = SyncEngine(ListSource(line("ORD-1", status=DUE, amount="1500")), gateway, store, dry_run=False)

    engine.run_cycle()
    engine.run_cycle()

    assert gateway.block_calls == [(order_target("ORD-1"), True)]
    assert len(events(sessions, "BLOCK")) == 1


def test_paid_penalty_releases_the_order(store):
    source = ListSource(line("ORD-1", status=DUE, amount="1500"))
    gateway = FakeX3Gateway(orders={"ORD-1": X3Order("ORD-1", None)})
    engine = SyncEngine(source, gateway, store, dry_run=False)
    engine.run_cycle()

    source.orders = [line("ORD-1", status=PAID, amount="1500")]
    report = engine.run_cycle()

    assert report.blocks_released == 1
    assert gateway.block_calls[-1] == (order_target("ORD-1"), False)
    assert store.active_blocks(simulated=False) == {}


def test_account_customer_stays_blocked_until_no_penalty_is_due(store):
    gateway = FakeX3Gateway(
        orders={n: X3Order(n, "CLI01") for n in ("ORD-1", "ORD-2")},
        customer_kinds={"CLI01": CustomerKind.ACCOUNT},
    )
    source = ListSource(line("ORD-1", status=DUE, amount="100"), line("ORD-2", status=DUE, amount="200"))
    engine = SyncEngine(source, gateway, store, dry_run=False)
    customer = BlockTarget(TargetType.CUSTOMER, "CLI01")

    engine.run_cycle()
    assert gateway.block_calls == [(customer, True)]
    assert store.active_blocks(simulated=False)[customer].penalty_amount == Decimal("300")

    source.orders = [line("ORD-1", status=PAID), line("ORD-2", status=DUE, amount="200")]
    assert engine.run_cycle().blocks_released == 0

    source.orders = [line("ORD-1", status=PAID), line("ORD-2", status=PAID)]
    assert engine.run_cycle().blocks_released == 1
    assert gateway.block_calls[-1] == (customer, False)


def test_account_customer_can_be_configured_to_block_orders(store):
    gateway = FakeX3Gateway(
        orders={"ORD-1": X3Order("ORD-1", "CLI01")}, customer_kinds={"CLI01": CustomerKind.ACCOUNT}
    )
    source = ListSource(line("ORD-1", status=DUE, amount="10"))

    SyncEngine(source, gateway, store, dry_run=False, account_target="order").run_cycle()

    assert gateway.block_calls == [(order_target("ORD-1"), True)]


def test_max_threshold_trigger_blocks_only_from_the_threshold(store):
    gateway = FakeX3Gateway(orders={n: X3Order(n, None) for n in ("ORD-1", "ORD-2")})
    source = ListSource(line("ORD-1", status=DUE, amount="4999"), line("ORD-2", status=DUE, amount="5000"))
    engine = SyncEngine(
        source, gateway, store, dry_run=False, block_trigger="max_threshold", max_threshold=Decimal("5000")
    )

    engine.run_cycle()

    assert gateway.block_calls == [(order_target("ORD-2"), True)]


def test_max_threshold_trigger_requires_a_threshold(store):
    with pytest.raises(ValueError):
        SyncEngine(ListSource(), FakeX3Gateway(), store, dry_run=False, block_trigger="max_threshold")


# --- Simulation et robustesse (EF-03) ---


def test_dry_run_records_simulated_blocks_without_writing_to_x3(store):
    gateway = FakeX3Gateway(orders={"ORD-1": X3Order("ORD-1", None)})
    source = ListSource(line("ORD-1", status=DUE, amount="10"))

    simulated = SyncEngine(source, gateway, store, dry_run=True).run_cycle()
    assert simulated.blocks_applied == 1
    assert gateway.block_calls == []
    assert set(store.active_blocks(simulated=True)) == {order_target("ORD-1")}

    # En mode réel, la simulation ne compte pas : le blocage est posé pour de vrai.
    real = SyncEngine(source, gateway, store, dry_run=False).run_cycle()
    assert real.blocks_applied == 1
    assert gateway.block_calls == [(order_target("ORD-1"), True)]


def test_x3_failure_during_block_leaves_no_registry_entry(store):
    class X3Down(FakeX3Gateway):
        def set_block(self, target, *, blocked, reason):
            raise X3TransportError("X3 injoignable")

    gateway = X3Down(orders={"ORD-1": X3Order("ORD-1", None)})
    engine = SyncEngine(ListSource(line("ORD-1", status=DUE, amount="10")), gateway, store, dry_run=False)

    with pytest.raises(X3TransportError):
        engine.run_cycle()
    assert store.active_blocks(simulated=False) == {}


def test_worker_logs_an_error_and_survives_when_the_source_is_down(sessions, store):
    class SourceDown:
        def fetch_orders(self):
            raise SourceUnavailable("MySQL injoignable")

    engine = SyncEngine(SourceDown(), FakeX3Gateway(), store, dry_run=False)

    assert run_once(SimpleNamespace(sync=engine, store=store)) is None
    assert [e.level for e in events(sessions, "ERROR")] == ["ERROR"]
