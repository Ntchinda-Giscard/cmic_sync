"""Opérations métier sur Sage X3, au-dessus du client SOAP générique.

Hypothèses À VALIDER avec le consultant X3 (configurables, voir `config.py`) :
- existence d'une commande et code client : `read` sur la publication `SOH`, clé `SOHNUM`,
  client commandé `BPCORD` ; « fiche inexistante » détectée via `X3_NOT_FOUND_PATTERN` ;
- client divers : `read` sur `BPC`, champ `BPCTYP`, valeurs `X3_MISC_CUSTOMER_TYPE_VALUES` ;
- blocage / déblocage : sous-programme X3 publié (`X3_BLOCK_PUBLICATION`), contrat proposé dans
  `build_block_input`. X3 n'offre pas de blocage standard distinguable des blocages crédit ou
  qualité (EF-12) : le sous-programme doit poser un indicateur propre à l'intergiciel.
"""

from __future__ import annotations

import re
from typing import Protocol

from cmic_sync.config import Settings
from cmic_sync.domain import BlockTarget, CustomerKind, X3Order
from cmic_sync.x3.soap import X3CallContext, X3Error, X3SoapClient, build_param_xml


class X3CallError(X3Error):
    """X3 a répondu en erreur à un appel métier."""


class X3NotConfigured(X3Error):
    """Paramétrage X3 incomplet."""


class X3Gateway(Protocol):
    def ping(self) -> None: ...
    def get_order(self, order_number: str) -> X3Order | None: ...
    def get_customer_kind(self, customer_code: str) -> CustomerKind: ...
    def set_block(self, target: BlockTarget, *, blocked: bool, reason: str) -> None: ...
    def close(self) -> None: ...


def build_block_input(target: BlockTarget, *, blocked: bool, reason: str) -> str:
    """Contrat PROPOSÉ du sous-programme X3 de blocage (à développer côté X3).

    GRP1 : YTYP = ORDER | CUSTOMER, YKEY = n° de commande ou code client,
           YACT = BLOCK | UNBLOCK, YREASON = motif (250 car. max).
    Le sous-programme doit être idempotent (bloquer un élément déjà bloqué n'est pas une erreur).
    """
    return build_param_xml(
        {
            "GRP1": {
                "YTYP": target.type.value,
                "YKEY": target.key,
                "YACT": "BLOCK" if blocked else "UNBLOCK",
                "YREASON": reason[:250],
            }
        }
    )


class SoapX3Gateway:
    def __init__(self, client: X3SoapClient, settings: Settings) -> None:
        self._client = client
        self._s = settings
        self._not_found = re.compile(settings.x3_not_found_pattern, re.IGNORECASE)

    def ping(self) -> None:
        result = self._client.get_description(self._s.x3_order_publication)
        if not result.ok:
            raise X3CallError(f"X3 répond mais en erreur : {result.error_text()}")

    def get_order(self, order_number: str) -> X3Order | None:
        result = self._client.read(self._s.x3_order_publication, {self._s.x3_order_key_field: order_number})
        if not result.ok:
            if self._not_found.search(result.error_text()):
                return None
            raise X3CallError(f"lecture de la commande {order_number} : {result.error_text()}")
        customer = result.fields().get(self._s.x3_order_customer_field) or None
        return X3Order(order_number=order_number, customer_code=customer)

    def get_customer_kind(self, customer_code: str) -> CustomerKind:
        result = self._client.read(
            self._s.x3_customer_publication, {self._s.x3_customer_key_field: customer_code}
        )
        if not result.ok:
            raise X3CallError(f"lecture du client {customer_code} : {result.error_text()}")
        value = result.fields().get(self._s.x3_customer_type_field, "")
        if value in self._s.misc_customer_type_values:
            return CustomerKind.MISCELLANEOUS
        return CustomerKind.ACCOUNT

    def set_block(self, target: BlockTarget, *, blocked: bool, reason: str) -> None:
        if not self._s.x3_block_publication:
            raise X3NotConfigured("X3_BLOCK_PUBLICATION non renseigné : blocage X3 impossible")
        result = self._client.run(
            self._s.x3_block_publication, build_block_input(target, blocked=blocked, reason=reason)
        )
        if not result.ok:
            action = "blocage" if blocked else "déblocage"
            raise X3CallError(f"{action} {target.type} {target.key} : {result.error_text()}")

    def close(self) -> None:
        self._client.close()


class FakeX3Gateway:
    """X3 simulé pour le développement et les tests.

    - `orders` fourni : seules ces commandes existent ;
    - sinon une commande existe si son numéro respecte `order_pattern` (client divers inconnu).
    """

    def __init__(
        self,
        *,
        order_pattern: str | None = None,
        orders: dict[str, X3Order] | None = None,
        customer_kinds: dict[str, CustomerKind] | None = None,
    ) -> None:
        self._pattern = re.compile(order_pattern) if order_pattern else None
        self._orders = orders
        self._kinds = customer_kinds or {}
        self.block_calls: list[tuple[BlockTarget, bool]] = []

    def ping(self) -> None:
        return None

    def get_order(self, order_number: str) -> X3Order | None:
        if self._orders is not None:
            return self._orders.get(order_number)
        if self._pattern and self._pattern.match(order_number):
            return X3Order(order_number=order_number, customer_code=None)
        return None

    def get_customer_kind(self, customer_code: str) -> CustomerKind:
        return self._kinds.get(customer_code, CustomerKind.ACCOUNT)

    def set_block(self, target: BlockTarget, *, blocked: bool, reason: str) -> None:
        self.block_calls.append((target, blocked))

    def close(self) -> None:
        return None


def build_gateway(settings: Settings) -> X3Gateway:
    if settings.x3_backend == "fake":
        return FakeX3Gateway(order_pattern=settings.fake_x3_order_pattern)
    if not settings.x3_url or not settings.x3_pool_alias:
        raise X3NotConfigured("X3_URL et X3_POOL_ALIAS sont requis avec X3_BACKEND=soap")

    password = settings.x3_password.get_secret_value() if settings.x3_password else ""
    in_context = settings.x3_credentials_in_context
    context = X3CallContext(
        code_lang=settings.x3_lang,
        pool_alias=settings.x3_pool_alias,
        code_user=settings.x3_user if in_context else None,
        password=password if in_context else None,
    )
    auth = (settings.x3_user, password) if settings.x3_user and not in_context else None
    client = X3SoapClient(settings.x3_url, context, auth=auth, timeout=settings.x3_timeout_seconds)
    return SoapX3Gateway(client, settings)
