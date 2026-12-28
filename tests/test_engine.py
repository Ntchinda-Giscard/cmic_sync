from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from cmic_sync.config_store import STATE_LAST_CYCLE
from cmic_sync.db.app_models import EventLog
from cmic_sync.domain import BlockTarget, CustomerKind, PenaltyStatus, PlanningOrder, TargetType, X3Order
from cmic_sync.sync.engine import SyncEngine
from cmic_sync.sync.store import SyncStore
from cmic_sync.worker import run_once
from cmic_sync.x3.gateway import FakeX3Gateway, X3CallError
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


def test_without_an_order_check_due_orders_go_straight_to_the_block(store):
    class NoLookup(FakeX3Gateway):
        checks_orders = False

        def get_order(self, order_number):
            raise AssertionError("aucune lecture de commande ne doit être faite")

    gateway = NoLookup()
    source = ListSource(line("ORD-1", status=DUE), line("ORD-2", status=PenaltyStatus.NONE), line(""))

    report = SyncEngine(source, gateway, store, dry_run=False).run_cycle()

    assert gateway.block_calls == [(order_target("ORD-1"), True)]
    assert (report.blocks_applied, report.anomalies_new) == (1, 1)  # anomalie : numéro vide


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
    assert len(events(sessions, "BLOCK_ORDER")) == 1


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


def test_x3_failure_during_block_leaves_no_registry_entry(sessions, store):
    class X3Down(FakeX3Gateway):
        def set_block(self, target, *, blocked, reason):
            raise X3TransportError("X3 injoignable")

    gateway = X3Down(orders={"ORD-1": X3Order("ORD-1", None)})
    engine = SyncEngine(ListSource(line("ORD-1", status=DUE, amount="10")), gateway, store, dry_run=False)

    with pytest.raises(X3TransportError):
        engine.run_cycle()
    assert store.active_blocks(simulated=False) == {}
    [failure] = events(sessions, "X3_FAILED")
    assert (failure.level, failure.order_number) == ("ERROR", "ORD-1")
    assert failure.message.startswith("Échec du blocage de la commande ORD-1 via le web service")
    assert events(sessions, "BLOCK_ORDER") == []


def test_an_order_refused_by_x3_does_not_stop_the_others(sessions):
    now = [datetime(2026, 12, 28, 8, 0, tzinfo=UTC)]
    store = SyncStore(sessions, clock=lambda: now[0])

    class RefusesFirst(FakeX3Gateway):
        def set_block(self, target, *, blocked, reason):
            if target.key == "ORD-1":
                raise X3CallError("commande soldée")
            super().set_block(target, blocked=blocked, reason=reason)

    gateway = RefusesFirst(orders={n: X3Order(n, None) for n in ("ORD-1", "ORD-2")})
    source = ListSource(line("ORD-1", status=DUE), line("ORD-2", status=DUE))
    engine = SyncEngine(source, gateway, store, dry_run=False)

    first, second = engine.run_cycle(), engine.run_cycle()

    assert (first.blocks_applied, first.blocks_rejected) == (1, 1)
    assert (second.blocks_applied, second.blocks_rejected) == (0, 1)  # réessayé
    assert "refusés par X3 : 1" in first.summary()
    assert set(store.active_blocks(simulated=False)) == {order_target("ORD-2")}
    assert len(events(sessions, "X3_FAILED")) == 1  # même refus : pas de doublon dans le journal

    now[0] += timedelta(days=1, minutes=1)
    engine.run_cycle()
    assert len(events(sessions, "X3_FAILED")) == 2


def test_a_release_refused_by_x3_is_retried_without_stopping_the_others(sessions, store):
    locked = {"ORD-1"}

    class Locked(FakeX3Gateway):
        def set_block(self, target, *, blocked, reason):
            if not blocked and target.key in locked:
                raise X3CallError("Fiche en cours de modification")
            super().set_block(target, blocked=blocked, reason=reason)

    numbers = ("ORD-1", "ORD-2")
    source = ListSource(*(line(n, status=DUE) for n in numbers))
    engine = SyncEngine(source, Locked(orders={n: X3Order(n, None) for n in numbers}), store, dry_run=False)
    engine.run_cycle()

    source.orders = [line(n, status=PenaltyStatus.DELIVERED) for n in numbers]
    first = engine.run_cycle()
    assert (first.blocks_released, first.blocks_rejected) == (1, 1)
    assert set(store.active_blocks(simulated=False)) == {order_target("ORD-1")}

    locked.clear()
    assert engine.run_cycle().blocks_released == 1
    assert store.active_blocks(simulated=False) == {}


# --- Journal : web services X3 distincts, commandes et clients ---

WEB_SERVICES = {TargetType.ORDER: "YBLKCMD", TargetType.CUSTOMER: "YBLKCLI"}


def test_journal_tells_order_and_customer_blocks_apart_with_their_web_service(sessions, store):
    gateway = FakeX3Gateway(
        orders={"ORD-1": X3Order("ORD-1", "DIV01"), "ORD-2": X3Order("ORD-2", "CLI01")},
        customer_kinds={"DIV01": CustomerKind.MISCELLANEOUS, "CLI01": CustomerKind.ACCOUNT},
        web_services=WEB_SERVICES,
    )
    source = ListSource(line("ORD-1", status=DUE, amount="10"), line("ORD-2", status=DUE, amount="20"))
    engine = SyncEngine(source, gateway, store, dry_run=False)
    engine.run_cycle()
    source.orders = [line("ORD-1", status=PAID), line("ORD-2", status=PAID)]
    engine.run_cycle()

    [order_block] = events(sessions, "BLOCK_ORDER")
    [customer_block] = events(sessions, "BLOCK_CUSTOMER")
    [order_unblock] = events(sessions, "UNBLOCK_ORDER")
    [customer_unblock] = events(sessions, "UNBLOCK_CUSTOMER")
    assert (order_block.web_service, order_block.order_number) == ("YBLKCMD", "ORD-1")
    assert (customer_block.web_service, customer_block.customer) == ("YBLKCLI", "CLI01")
    assert customer_block.message.startswith("Blocage du client CLI01 via le web service YBLKCLI")
    assert order_unblock.message.startswith("Déblocage de la commande ORD-1 via le web service YBLKCMD")
    assert customer_unblock.web_service == "YBLKCLI"


def test_simulated_block_names_the_web_service_it_did_not_call(sessions, store):
    gateway = FakeX3Gateway(orders={"ORD-1": X3Order("ORD-1", None)}, web_services=WEB_SERVICES)
    SyncEngine(ListSource(line("ORD-1", status=DUE, amount="10")), gateway, store, dry_run=True).run_cycle()

    [event] = events(sessions, "BLOCK_ORDER")
    assert (event.web_service, event.details["simulated"]) == ("YBLKCMD", True)
    assert event.message.startswith(
        "[SIMULATION] Blocage de la commande ORD-1 (web service YBLKCMD non appelé)"
    )


def test_manual_release_hold_prevents_reblocking_until_it_expires(sessions):
    now = [datetime(2026, 12, 1, 8, 0, tzinfo=UTC)]
    store = SyncStore(sessions, clock=lambda: now[0])
    gateway = FakeX3Gateway(orders={"ORD-1": X3Order("ORD-1", None)})
    engine = SyncEngine(ListSource(line("ORD-1", status=DUE, amount="10")), gateway, store, dry_run=False)
    engine.run_cycle()
    block = store.active_blocks(simulated=False)[order_target("ORD-1")]

    assert store.record_release(
        block, reason="accord", released_by="admin", hold_until=now[0] + timedelta(hours=24)
    )
    held = engine.run_cycle()
    now[0] += timedelta(hours=25)
    expired = engine.run_cycle()

    assert (held.blocks_applied, held.blocks_held) == (0, 1)
    assert expired.blocks_applied == 1


def test_release_is_recorded_only_once(store):
    gateway = FakeX3Gateway(orders={"ORD-1": X3Order("ORD-1", None)})
    SyncEngine(ListSource(line("ORD-1", status=DUE, amount="10")), gateway, store, dry_run=False).run_cycle()
    block = store.active_blocks(simulated=False)[order_target("ORD-1")]

    assert store.record_release(block, reason="premier", released_by="admin") is True
    assert store.record_release(block, reason="second", released_by="admin") is False


# --- Boucle du service ---


def test_worker_logs_an_error_and_survives_when_the_source_is_down(make_service, tmp_path):
    empty = tmp_path / "vide.db"  # base sans table livraison : lecture impossible
    service = make_service(SOURCE_DATABASE_URL=f"sqlite:///{empty.as_posix()}")

    assert run_once(service) is None
    [cycle] = events(service.sessions, "CYCLE")
    assert cycle.level == "ERROR"
    assert cycle.message.startswith("Cycle interrompu (lancement automatique)")
    assert service.config_store.get_state(STATE_LAST_CYCLE)["ok"] is False


def test_worker_runs_a_cycle_against_the_planning_database(service):
    report = run_once(service)

    assert report is not None
    assert (report.rows_read, report.anomalies_new) == (2, 1)
    assert service.store.open_anomaly_numbers() == {"BC*999"}
    [cycle] = events(service.sessions, "CYCLE")
    assert cycle.level == "INFO"
    assert "lancement automatique" in cycle.message
    assert (cycle.details["rows_read"], cycle.details["anomalies_new"]) == (2, 1)


def test_stopped_processing_skips_automatic_cycles_but_not_manual_ones(service):
    config = service.load_config()
    service.config_store.save_section(
        "processing", config.processing.model_copy(update={"enabled": False}), updated_by="test"
    )

    assert run_once(service) is None
    assert service.config_store.get_state(STATE_LAST_CYCLE) is None
    assert run_once(service, force=True) is not None
