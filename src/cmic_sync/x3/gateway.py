"""Opérations métier sur Sage X3, au-dessus du client SOAP générique.

Hypothèses À VALIDER avec le consultant X3 (modifiables dans l'interface, page « Sage X3 ») :
- existence d'une commande et code client : `read` sur la publication `SOH`, clé `SOHNUM`,
  client commandé `BPCORD` ; « fiche inexistante » détectée via `not_found_pattern` ;
- client divers : `read` sur `BPC`, champ `BPCTYP`, valeurs `misc_customer_type_values` ;
- blocage / déblocage : DEUX web services X3 (sous-programmes publiés), l'un pour les commandes
  (`order_block_publication`), l'autre pour les clients (`customer_block_publication`) ; contrat
  proposé dans `build_block_input`. X3 n'offre pas de blocage standard distinguable des blocages
  crédit ou qualité (EF-12) : chaque sous-programme doit poser un indicateur propre à l'intergiciel.
"""

from __future__ import annotations

import re
from typing import Protocol

from cmic_sync.domain import BlockTarget, CustomerKind, TargetType, X3Order
from cmic_sync.managed_config import X3Config
from cmic_sync.x3.soap import X3CallContext, X3Error, X3SoapClient, build_param_xml


class X3CallError(X3Error):
    """X3 a répondu en erreur à un appel métier."""


class X3NotConfigured(X3Error):
    """Paramétrage X3 incomplet."""


class X3Gateway(Protocol):
    def ping(self) -> None: ...
    def get_order(self, order_number: str) -> X3Order | None: ...
    def get_customer_kind(self, customer_code: str) -> CustomerKind: ...
    def block_web_service(self, target_type: TargetType) -> str | None: ...
    def set_block(self, target: BlockTarget, *, blocked: bool, reason: str) -> None: ...
    def close(self) -> None: ...


def block_web_service_missing(target_type: TargetType) -> str:
    kind = "des commandes" if target_type is TargetType.ORDER else "des clients"
    return f"web service X3 de blocage {kind} non renseigné (Paramètres > Sage X3)"


def build_block_input(target: BlockTarget, *, blocked: bool, reason: str) -> str:
    """Contrat PROPOSÉ des deux web services X3 de blocage (à développer côté X3).

    Même paramètre pour le web service des commandes et pour celui des clients :
    GRP1 : YKEY = n° de commande (web service commandes) ou code client (web service clients),
           YACT = BLOCK | UNBLOCK, YREASON = motif (250 car. max).
    Chaque sous-programme doit être idempotent (bloquer un élément déjà bloqué n'est pas une erreur).
    """
    return build_param_xml(
        {
            "GRP1": {
                "YKEY": target.key,
                "YACT": "BLOCK" if blocked else "UNBLOCK",
                "YREASON": reason[:250],
            }
        }
    )


class SoapX3Gateway:
    def __init__(self, client: X3SoapClient, config: X3Config) -> None:
        self._client = client
        self._c = config
        self._not_found = re.compile(config.not_found_pattern, re.IGNORECASE)

    def ping(self) -> None:
        result = self._client.get_description(self._c.order_publication)
        if not result.ok:
            raise X3CallError(f"X3 répond mais en erreur : {result.error_text()}")

    def get_order(self, order_number: str) -> X3Order | None:
        result = self._client.read(self._c.order_publication, {self._c.order_key_field: order_number})
        if not result.ok:
            if self._not_found.search(result.error_text()):
                return None
            raise X3CallError(f"lecture de la commande {order_number} : {result.error_text()}")
        customer = result.fields().get(self._c.order_customer_field) or None
        return X3Order(order_number=order_number, customer_code=customer)

    def get_customer_kind(self, customer_code: str) -> CustomerKind:
        result = self._client.read(self._c.customer_publication, {self._c.customer_key_field: customer_code})
        if not result.ok:
            raise X3CallError(f"lecture du client {customer_code} : {result.error_text()}")
        value = result.fields().get(self._c.customer_type_field, "")
        if value in self._c.misc_values:
            return CustomerKind.MISCELLANEOUS
        return CustomerKind.ACCOUNT

    def block_web_service(self, target_type: TargetType) -> str | None:
        return self._c.block_publication(target_type)

    def set_block(self, target: BlockTarget, *, blocked: bool, reason: str) -> None:
        publication = self.block_web_service(target.type)
        if not publication:
            raise X3NotConfigured(block_web_service_missing(target.type))
        result = self._client.run(publication, build_block_input(target, blocked=blocked, reason=reason))
        if not result.ok:
            raise X3CallError(f"X3 a répondu en erreur : {result.error_text()}")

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
        web_services: dict[TargetType, str | None] | None = None,
    ) -> None:
        self._pattern = re.compile(order_pattern) if order_pattern else None
        self._orders = orders
        self._kinds = customer_kinds or {}
        self._web_services = web_services or {}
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

    def block_web_service(self, target_type: TargetType) -> str | None:
        return self._web_services.get(target_type)

    def set_block(self, target: BlockTarget, *, blocked: bool, reason: str) -> None:
        self.block_calls.append((target, blocked))

    def close(self) -> None:
        return None


def build_gateway(config: X3Config) -> X3Gateway:
    if config.backend == "fake":
        return FakeX3Gateway(
            order_pattern=config.fake_order_pattern,
            web_services={t: config.block_publication(t) for t in TargetType},
        )
    if not config.url or not config.pool_alias:
        raise X3NotConfigured("URL du web service et alias du pool X3 requis (backend SOAP)")

    password = config.password.get_secret_value() if config.password else ""
    in_context = config.credentials_in_context
    context = X3CallContext(
        code_lang=config.lang,
        pool_alias=config.pool_alias,
        code_user=config.user if in_context else None,
        password=password if in_context else None,
    )
    auth = (config.user, password) if config.user and not in_context else None
    client = X3SoapClient(config.url, context, auth=auth, timeout=config.timeout_seconds)
    return SoapX3Gateway(client, config)
