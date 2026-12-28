"""Lecture de l'outil de planification (EF-04, EF-05) et règle de retard d'enlèvement."""

from __future__ import annotations

import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Protocol

from sqlalchemy import Engine, Row, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from cmic_sync.db.source_models import Livraison
from cmic_sync.domain import PenaltyStatus, PlanningOrder, normalize_order_number

# `date_d` est saisie à la main : 0001 ou 0026 signifie « pas de date » ou une faute de frappe.
OLDEST_CREDIBLE_YEAR = 2000


class SourceUnavailable(Exception):
    """Base de l'outil de planification injoignable : le cycle s'arrête (EF-03)."""


class PlanningSource(Protocol):
    def fetch_orders(self) -> list[PlanningOrder]: ...


def fold_status(value: str) -> str:
    """Compare les statuts sans tenir compte de la casse ni des accents (« Livré » = « LIVRE »)."""
    decomposed = unicodedata.normalize("NFKD", value.strip().casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


@dataclass(frozen=True, slots=True)
class OverdueRule:
    """Une commande est à bloquer quand aujourd'hui dépasse `date_d` de plus de `delay_days` jours.

    Avec 15 jours et une date au 1er du mois : rien jusqu'au 16 inclus, blocage à partir du 17.
    Les livraisons dont le statut est dans `excluded_statuses` (déjà livrées) ne sont pas en retard, et
    une commande bloquée dont toutes les lignes ont un de ces statuts est débloquée.
    """

    delay_days: int = 15
    excluded_statuses: tuple[str, ...] = ("Livré",)

    def excludes(self, status: str) -> bool:
        return fold_status(status) in {fold_status(s) for s in self.excluded_statuses}

    def is_overdue(self, pickup_date: date, today: date) -> bool:
        return today > pickup_date + timedelta(days=self.delay_days)


class LivraisonSource:
    """Adaptateur de la table `livraison` de l'outil de planification.

    La table n'a ni montant de pénalité ni statut dû/payé (EF-05) : c'est le retard d'enlèvement
    (`OverdueRule`) qui rend une commande « due ». Rien n'y indique un paiement, donc aucune ligne
    n'est jamais « payée » : c'est la livraison (statut « Livré ») qui débloque.
    """

    def __init__(
        self, engine: Engine, rule: OverdueRule | None = None, *, today: Callable[[], date] = date.today
    ) -> None:
        self._engine = engine
        self._rule = rule or OverdueRule()
        self._today = today

    def fetch_orders(self) -> list[PlanningOrder]:
        # Seules les colonnes utiles sont lues (limite le transfert réseau).
        stmt = select(
            Livraison.code_liv, Livraison.client, Livraison.date_d, Livraison.ncde, Livraison.statut
        ).order_by(Livraison.code_liv)
        try:
            with Session(self._engine) as session:
                rows = session.execute(stmt).all()
        except SQLAlchemyError as exc:
            raise SourceUnavailable(
                f"lecture de l'outil de planification impossible : {exc.__class__.__name__}"
            ) from exc

        today = self._today()
        return [self._to_order(row, today) for row in rows]

    def _to_order(self, row: Row, today: date) -> PlanningOrder:
        # MySQL peut renvoyer une chaîne pour une date invalide ('0000-00-00').
        pickup_date = row.date_d if isinstance(row.date_d, date) else None
        status, reason, date_unusable = PenaltyStatus.NONE, None, False
        if self._rule.excludes(row.statut or ""):
            status = PenaltyStatus.DELIVERED
        elif pickup_date is None or pickup_date.year < OLDEST_CREDIBLE_YEAR:
            date_unusable = True
        elif self._rule.is_overdue(pickup_date, today):
            status = PenaltyStatus.DUE
            reason = (
                f"enlèvement prévu le {pickup_date:%d/%m/%Y}, délai de {self._rule.delay_days} jours dépassé"
            )
        return PlanningOrder(
            source_ref=row.code_liv,
            order_number=normalize_order_number(row.ncde or ""),
            raw_order_number=row.ncde or "",
            customer_name=(row.client or "").strip(),
            pickup_date=pickup_date,
            penalty_status=status,
            due_reason=reason,
            date_unusable=date_unusable,
        )
