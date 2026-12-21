"""Lecture de l'outil de planification (EF-04, EF-05)."""

from __future__ import annotations

from datetime import date
from typing import Protocol

from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from cmic_sync.db.source_models import Livraison
from cmic_sync.domain import PlanningOrder, normalize_order_number


class SourceUnavailable(Exception):
    """Base de l'outil de planification injoignable : le cycle s'arrête (EF-03)."""


class PlanningSource(Protocol):
    def fetch_orders(self) -> list[PlanningOrder]: ...


class LivraisonSource:
    """Adaptateur du schéma `projetyous` actuel.

    ATTENTION : la table `livraison` ne contient ni montant de pénalité, ni statut dû/payé, ni date
    de paiement (exigés par EF-05). Tant que l'outil de planification ne les expose pas,
    `penalty_status` vaut None et l'intergiciel se limite à détecter les numéros inconnus d'X3.
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def fetch_orders(self) -> list[PlanningOrder]:
        # Seules les colonnes utiles sont lues (limite le transfert réseau).
        stmt = select(Livraison.code_liv, Livraison.client, Livraison.date_d, Livraison.ncde).order_by(
            Livraison.code_liv
        )
        try:
            with Session(self._engine) as session:
                rows = session.execute(stmt).all()
        except SQLAlchemyError as exc:
            raise SourceUnavailable(
                f"lecture de l'outil de planification impossible : {exc.__class__.__name__}"
            ) from exc

        return [
            PlanningOrder(
                source_ref=row.code_liv,
                order_number=normalize_order_number(row.ncde or ""),
                raw_order_number=row.ncde or "",
                customer_name=(row.client or "").strip(),
                # MySQL peut renvoyer une chaîne pour une date invalide ('0000-00-00').
                pickup_date=row.date_d if isinstance(row.date_d, date) else None,
            )
            for row in rows
        ]
