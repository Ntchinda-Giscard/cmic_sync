"""Cycle de traitement : détection des numéros inconnus, blocage et déblocage dans X3.

Règles appliquées (spécification fonctionnelle) :
- EF-14 / RG-04 : si la lecture des commandes X3 est configurée, tout numéro lu est vérifié et un
  numéro introuvable ouvre une anomalie ; sinon c'est X3 qui refuse le blocage d'un numéro inconnu ;
- EF-06/07/08, RG-03 : commande due (enlèvement en retard, voir `planning/source.py`) => blocage de
  la commande, ou du client avec compte si le paramètre « Client avec compte » le demande ;
- EF-09 : blocage idempotent, pas de log en double ;
- EF-11 / RG-02 : déblocage quand la commande est livrée (toutes ses lignes) ou la pénalité indiquée
  payée ; un client n'est débloqué que lorsqu'il n'a plus aucune pénalité due ;
- EF-12 : seuls les blocages du registre de l'intergiciel sont levés ;
- EF-13 : une cible débloquée à la main n'est pas rebloquée avant la fin de la dérogation ;
- EF-03 : une panne source/X3 interrompt le cycle ; chaque action déjà faite est complète. Le refus
  d'UN blocage ou déblocage par X3 (`X3CallError`) n'empêche pas les suivants : il est journalisé et
  réessayé au cycle suivant.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from cmic_sync.db.app_models import X3Block
from cmic_sync.domain import (
    BlockTarget,
    CustomerKind,
    PenaltyStatus,
    PlanningOrder,
    TargetType,
    X3Order,
)
from cmic_sync.planning.source import PlanningSource
from cmic_sync.sync.store import SyncStore
from cmic_sync.x3.gateway import X3CallError, X3Gateway
from cmic_sync.x3.soap import X3Error

RELEASE_REASONS = {
    PenaltyStatus.PAID: "Pénalité payée dans l'outil de planification",
    PenaltyStatus.DELIVERED: "Commande livrée dans l'outil de planification",
}


@dataclass
class CycleReport:
    dry_run: bool
    rows_read: int = 0
    orders: int = 0
    penalty_data_available: bool = False
    anomalies_open: int = 0
    anomalies_new: int = 0
    anomalies_resolved: int = 0
    blocks_applied: int = 0
    blocks_released: int = 0
    blocks_held: int = 0
    blocks_rejected: int = 0
    dates_unusable: int = 0

    def summary(self) -> str:
        mode = "SIMULATION" if self.dry_run else "réel"
        return (
            f"Cycle terminé [{mode}] : {self.rows_read} lignes, {self.orders} commandes, "
            + ("" if self.penalty_data_available else "retards non disponibles (détection seule), ")
            + f"anomalies ouvertes : {self.anomalies_open} "
            f"(+{self.anomalies_new} / -{self.anomalies_resolved}), "
            f"blocages : +{self.blocks_applied}, déblocages : {self.blocks_released}"
            + (f", en dérogation : {self.blocks_held}" if self.blocks_held else "")
            + (f", refusés par X3 : {self.blocks_rejected}" if self.blocks_rejected else "")
            + (f", dates inexploitables : {self.dates_unusable}" if self.dates_unusable else "")
        )


@dataclass
class _TargetState:
    customer: str | None
    order_numbers: list[str] = field(default_factory=list)
    due_amount: Decimal | None = None  # None : la source ne donne pas de montant
    due_reasons: list[str] = field(default_factory=list)
    max_order_due: Decimal = Decimal(0)
    has_due: bool = False
    release_reason: str | None = None  # renseigné si une commande est payée ou livrée


def _aggregate(lines: list[PlanningOrder]) -> tuple[PenaltyStatus, Decimal | None]:
    """Statut d'une commande à partir de ses lignes : due si une ligne est due."""
    due = [line for line in lines if line.penalty_status is PenaltyStatus.DUE]
    if due:
        amounts = [line.penalty_amount for line in due if line.penalty_amount is not None]
        return PenaltyStatus.DUE, sum(amounts, Decimal(0)) if amounts else None
    if any(line.penalty_status is PenaltyStatus.PAID for line in lines):
        return PenaltyStatus.PAID, None
    # Livraison partielle : la commande reste bloquée jusqu'à la dernière ligne.
    if all(line.penalty_status is PenaltyStatus.DELIVERED for line in lines):
        return PenaltyStatus.DELIVERED, None
    return PenaltyStatus.NONE, None


class SyncEngine:
    def __init__(
        self,
        source: PlanningSource,
        gateway: X3Gateway,
        store: SyncStore,
        *,
        dry_run: bool,
        block_trigger: Literal["any", "max_threshold"] = "any",
        max_threshold: Decimal | None = None,
        account_target: Literal["customer", "order"] = "customer",
    ) -> None:
        if block_trigger == "max_threshold" and max_threshold is None:
            raise ValueError("BLOCK_TRIGGER=max_threshold exige PENALTY_MAX_THRESHOLD")
        self._source = source
        self._gateway = gateway
        self._store = store
        self._dry_run = dry_run
        self._block_trigger = block_trigger
        self._max_threshold = max_threshold
        self._account_target = account_target

    def run_cycle(self) -> CycleReport:
        lines = self._source.fetch_orders()
        by_number: dict[str, list[PlanningOrder]] = {}
        for line in lines:
            by_number.setdefault(line.order_number, []).append(line)

        report = CycleReport(
            dry_run=self._dry_run,
            rows_read=len(lines),
            orders=len(by_number),
            penalty_data_available=any(line.penalty_status is not None for line in lines),
            dates_unusable=sum(line.date_unusable for line in lines),
        )

        found = self._check_orders_exist(by_number, report)
        if not report.penalty_data_available:
            return report

        targets = self._build_targets(by_number, found)
        active = self._store.active_blocks(simulated=self._dry_run)
        held = self._store.held_targets()

        for target, state in targets.items():
            if state.has_due and self._triggered(state) and target not in active:
                if target in held:
                    report.blocks_held += 1
                    continue
                if self._block(target, state):
                    report.blocks_applied += 1
                else:
                    report.blocks_rejected += 1

        for target, block in active.items():
            state = targets.get(target)
            if state is not None and state.release_reason and not state.has_due:
                if self._release(target, block, state.release_reason):
                    report.blocks_released += 1
                else:
                    report.blocks_rejected += 1
        return report

    # --- Étapes ---

    def _check_orders_exist(
        self, by_number: dict[str, list[PlanningOrder]], report: CycleReport
    ) -> dict[str, X3Order]:
        open_anomalies = self._store.open_anomaly_numbers()
        still_missing: list[str] = []
        found: dict[str, X3Order] = {}
        for number, lines in by_number.items():
            if number and not self._gateway.checks_orders:
                found[number] = X3Order(order_number=number, customer_code=None)
                continue
            x3_order = self._gateway.get_order(number) if number else None
            if x3_order is None:
                report.anomalies_open += 1
                if number in open_anomalies:
                    still_missing.append(number)
                else:
                    self._store.open_anomaly(lines[0])
                    report.anomalies_new += 1
                continue
            if number in open_anomalies:
                self._store.resolve_anomaly(number)
                report.anomalies_resolved += 1
            found[number] = x3_order
        self._store.touch_anomalies(still_missing)
        return found

    def _build_targets(
        self, by_number: dict[str, list[PlanningOrder]], found: dict[str, X3Order]
    ) -> dict[BlockTarget, _TargetState]:
        kinds: dict[str, CustomerKind] = {}
        targets: dict[BlockTarget, _TargetState] = {}
        for number, x3_order in found.items():
            lines = by_number[number]
            status, amount = _aggregate(lines)
            if status is PenaltyStatus.NONE:
                continue
            target = self._target_for(x3_order, kinds)
            state = targets.setdefault(
                target, _TargetState(customer=x3_order.customer_code or lines[0].customer_name)
            )
            state.order_numbers.append(number)
            if status is PenaltyStatus.DUE:
                state.has_due = True
                if amount is not None:
                    state.due_amount = (state.due_amount or Decimal(0)) + amount
                    state.max_order_due = max(state.max_order_due, amount)
                state.due_reasons += [
                    line.due_reason
                    for line in lines
                    if line.due_reason and line.due_reason not in state.due_reasons
                ]
            else:
                state.release_reason = state.release_reason or RELEASE_REASONS[status]
        return targets

    def _target_for(self, x3_order: X3Order, kinds: dict[str, CustomerKind]) -> BlockTarget:
        code = x3_order.customer_code
        if self._account_target == "order" or not code:
            return BlockTarget(TargetType.ORDER, x3_order.order_number)
        if code not in kinds:
            kinds[code] = self._gateway.get_customer_kind(code)
        if kinds[code] is CustomerKind.ACCOUNT:
            return BlockTarget(TargetType.CUSTOMER, code)
        return BlockTarget(TargetType.ORDER, x3_order.order_number)

    def _triggered(self, state: _TargetState) -> bool:
        if self._block_trigger == "any":
            return True
        assert self._max_threshold is not None
        return state.max_order_due >= self._max_threshold

    def _block(self, target: BlockTarget, state: _TargetState) -> bool:
        """Bloque la cible. Retourne False si X3 a refusé ce blocage précis ; lève si X3 est en panne."""
        due = "Pénalité d'enlèvement due" + (f" : {state.due_amount}" if state.due_amount is not None else "")
        cause = f" - {' ; '.join(state.due_reasons)}" if state.due_reasons else ""
        reason = f"{due}{cause} (commande(s) {', '.join(state.order_numbers)})"
        web_service = self._gateway.block_web_service(target.type)
        # X3 d'abord : si l'appel échoue, rien n'est enregistré et le cycle suivant réessaie.
        if not self._dry_run:
            try:
                self._gateway.set_block(target, blocked=True, reason=reason)
            except X3Error as exc:
                self._store.record_x3_failure(
                    target,
                    blocked=True,
                    web_service=web_service,
                    error=str(exc),
                    customer=state.customer,
                    order_numbers=state.order_numbers,
                    amount=state.due_amount,
                    consequence="Rien n'est enregistré ; nouvel essai au prochain cycle",
                    skip_repeat=isinstance(exc, X3CallError),
                )
                if isinstance(exc, X3CallError):
                    return False
                raise
        self._store.record_block(
            target,
            order_numbers=state.order_numbers,
            customer=state.customer,
            amount=state.due_amount,
            reason=reason,
            simulated=self._dry_run,
            web_service=web_service,
        )
        return True

    def _release(self, target: BlockTarget, block: X3Block, reason: str) -> bool:
        """Débloque la cible. Mêmes conventions que `_block` : False si X3 a refusé, lève si en panne."""
        web_service = self._gateway.block_web_service(target.type)
        if not self._dry_run:
            try:
                self._gateway.set_block(target, blocked=False, reason=reason)
            except X3Error as exc:
                self._store.record_x3_failure(
                    target,
                    blocked=False,
                    web_service=web_service,
                    error=str(exc),
                    customer=block.customer,
                    order_numbers=[o for o in block.order_numbers.split(", ") if o],
                    amount=block.penalty_amount,
                    consequence="Le blocage reste actif ; nouvel essai au prochain cycle",
                    skip_repeat=isinstance(exc, X3CallError),
                )
                if isinstance(exc, X3CallError):
                    return False
                raise
        self._store.record_release(block, reason=reason, released_by="auto", web_service=web_service)
        return True
