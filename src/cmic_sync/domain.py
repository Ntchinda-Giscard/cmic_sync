"""Modèle métier, indépendant des bases et d'X3."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum


class PenaltyStatus(StrEnum):
    DUE = "due"  # pénalité à payer : bloquer
    PAID = "paid"  # pénalité payée : débloquer
    DELIVERED = "delivered"  # livrée : débloquer quand toutes les lignes de la commande le sont
    NONE = "none"  # aucune pénalité


class CustomerKind(StrEnum):
    MISCELLANEOUS = "divers"  # client divers : on bloque la commande (EF-07)
    ACCOUNT = "compte"  # client avec compte : on peut bloquer le client (EF-08)


class TargetType(StrEnum):
    ORDER = "ORDER"
    CUSTOMER = "CUSTOMER"


@dataclass(frozen=True, slots=True)
class BlockTarget:
    type: TargetType
    key: str

    @property
    def of_label(self) -> str:
        """Libellé du journal : « de la commande METAL2609BC00042 » ou « du client CLI01 »."""
        return f"{'de la commande' if self.type is TargetType.ORDER else 'du client'} {self.key}"


@dataclass(frozen=True, slots=True)
class PlanningOrder:
    """Une ligne lue dans l'outil de planification (EF-05).

    `penalty_status is None` signifie que la source ne fournit pas l'information : l'intergiciel
    ne bloque ni ne débloque alors rien et se limite à la détection des numéros inconnus.
    """

    source_ref: str
    order_number: str
    raw_order_number: str
    customer_name: str
    pickup_date: date | None
    penalty_amount: Decimal | None = None
    penalty_status: PenaltyStatus | None = None
    paid_at: datetime | None = None
    due_reason: str | None = None  # motif du blocage, repris dans le registre et le journal
    date_unusable: bool = False  # à livrer, mais date absente ou aberrante : retard non calculable


@dataclass(frozen=True, slots=True)
class X3Order:
    order_number: str
    customer_code: str | None


def normalize_order_number(raw: str) -> str:
    """Normalisation minimale : espaces et casse. Le reste (ex. `*`) doit remonter en anomalie."""
    return raw.strip().upper()
