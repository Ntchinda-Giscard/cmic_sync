"""Opérations métier sur Sage X3, au-dessus du client SOAP générique.

Hypothèses À VALIDER avec le consultant X3 (modifiables par variables d'environnement `X3_*`) :
- existence d'une commande et code client (facultatif, désactivé par défaut) : `read` sur
  `order_publication` (ex. `SOH`), clé `SOHNUM`, client commandé `BPCORD` ; « fiche inexistante »
  détectée via `not_found_pattern` ;
- client divers : `read` sur `BPC`, champ `BPCTYP`, valeurs `misc_customer_type_values` ;
- blocage d'un client (option, désactivée par défaut) : sous-programme X3 à développer
  (`customer_block_publication`), contrat proposé dans `build_block_input`.

Fourni par le client : le blocage d'une commande passe par le web service d'import `AOWSIMPORT` et le
modèle d'import `ZYSOH` (`build_order_block_input`). L'équivalent pour DÉBLOQUER une commande n'est pas
encore connu : `set_block(..., blocked=False)` échoue explicitement plutôt que d'envoyer autre chose.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterator
from datetime import datetime, tzinfo
from typing import Any, Protocol

from cmic_sync.domain import BlockTarget, CustomerKind, TargetType, X3Order
from cmic_sync.managed_config import X3Config, has_import_separator
from cmic_sync.x3.soap import X3CallContext, X3Error, X3Result, X3SoapClient, build_param_xml

log = logging.getLogger(__name__)

IMPORT_REQUEST_CONFIG = "adxwss.optreturn=JSON&adxwss.beautify=true&adxwss.trace.on=off"
X3_MESSAGE_ERROR = 3


class X3CallError(X3Error):
    """X3 a répondu en erreur à un appel métier."""


class X3NotConfigured(X3Error):
    """Paramétrage X3 incomplet."""


class X3Gateway(Protocol):
    @property
    def checks_orders(self) -> bool: ...
    def ping(self) -> None: ...
    def get_order(self, order_number: str) -> X3Order | None: ...
    def get_customer_kind(self, customer_code: str) -> CustomerKind: ...
    def block_web_service(self, target_type: TargetType) -> str | None: ...
    def set_block(self, target: BlockTarget, *, blocked: bool, reason: str) -> None: ...
    def close(self) -> None: ...


def block_web_service_missing(target_type: TargetType) -> str:
    if target_type is TargetType.ORDER:
        return "web service X3 de blocage des commandes non renseigné (X3_ORDER_BLOCK_PUBLICATION)"
    return "web service X3 de blocage des clients non renseigné (X3_CUSTOMER_BLOCK_PUBLICATION)"


def build_order_block_input(order_number: str, *, template: str, user: str, at: datetime) -> str:
    """Paramètre JSON d'AOWSIMPORT qui bloque une commande.

    Ligne importée : `E;<n° commande>;;MANUEL;2;<HH:MM du blocage>;<utilisateur>`, `|` terminant
    l'enregistrement. Les autres valeurs sont fixées par le modèle d'import du client.
    """
    if not order_number or has_import_separator(order_number):
        raise X3CallError(f"numéro de commande {order_number!r} impossible à importer (caractère ; ou |)")
    return json.dumps(
        {
            "GRP1": {
                "I_MODIMP": template,
                "I_AOWSTA": "NO",
                "I_EXEC": "REALTIME",
                "I_RECORDSEP": "|",
                "I_FILE": f"E;{order_number};;MANUEL;2;{at:%H:%M};{user}|END",
            }
        },
        ensure_ascii=False,
    )


def _values(node: Any, name: str) -> Iterator[str]:
    """Valeurs d'un champ, quel que soit le groupe qui le contient dans la réponse JSON."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == name and not isinstance(value, dict | list):
                yield str(value).strip()
            else:
                yield from _values(value, name)
    elif isinstance(node, list):
        for item in node:
            yield from _values(item, name)


def import_error(result: X3Result) -> str | None:
    """Erreur d'un import AOWSIMPORT, ou None s'il a réussi.

    L'appel peut aboutir alors que l'import est rejeté : outre `status` (1 = OK), on contrôle les
    messages d'erreur et `O_STATUS` (0 = OK) / `O_MESSA` dans le résultat.
    """
    errors = [m.text for m in result.messages if m.type == X3_MESSAGE_ERROR and m.text]
    if not result.ok or errors:
        return " | ".join(errors) or result.error_text()
    if not result.result_xml:
        return None
    try:
        output = json.loads(result.result_xml)
    except ValueError:
        output = result.fields()  # réponse XML malgré la demande de JSON
    if any(status not in ("", "0") for status in _values(output, "O_STATUS")):
        detail = " | ".join(text for text in _values(output, "O_MESSA") if text)
        return detail or "import rejeté sans message (O_STATUS différent de 0)"
    return None


def build_block_input(target: BlockTarget, *, blocked: bool, reason: str) -> str:
    """Contrat PROPOSÉ du web service X3 de blocage des clients (à développer côté X3).

    GRP1 : YKEY = code client, YACT = BLOCK | UNBLOCK, YREASON = motif (250 car. max).
    Le sous-programme doit être idempotent (bloquer un élément déjà bloqué n'est pas une erreur).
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
    def __init__(self, client: X3SoapClient, config: X3Config, *, now: Callable[[], datetime]) -> None:
        self._client = client
        self._c = config
        self._now = now  # heure locale : elle est inscrite dans X3 avec le blocage
        self._not_found = re.compile(config.not_found_pattern, re.IGNORECASE)

    @property
    def checks_orders(self) -> bool:
        return self._c.order_publication is not None

    def ping(self) -> None:
        """Vérifie que les web services utilisés existent, sans rien exécuter."""
        block_publication = self.block_web_service(TargetType.ORDER)
        if not block_publication:
            raise X3NotConfigured(block_web_service_missing(TargetType.ORDER))
        for publication in (block_publication, self._c.order_publication):
            if publication is None:
                continue
            result = self._client.get_description(publication)
            if not result.ok:
                raise X3CallError(f"X3 répond, mais pas le web service {publication} : {result.error_text()}")

    def get_order(self, order_number: str) -> X3Order | None:
        if self._c.order_publication is None:
            raise X3NotConfigured("lecture des commandes X3 non configurée (X3_ORDER_PUBLICATION)")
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
        if target.type is TargetType.ORDER:
            self._block_order(publication, target.key, blocked=blocked)
            return
        result = self._client.run(publication, build_block_input(target, blocked=blocked, reason=reason))
        if not result.ok:
            raise X3CallError(f"X3 a répondu en erreur : {result.error_text()}")

    def _block_order(self, publication: str, order_number: str, *, blocked: bool) -> None:
        if not blocked:
            raise X3NotConfigured(
                "la ligne d'import X3 qui débloque une commande n'est pas encore définie : "
                "débloquer la commande directement dans X3"
            )
        payload = build_order_block_input(
            order_number, template=self._c.block_import_template, user=self._c.block_user, at=self._now()
        )
        result = self._client.run(publication, payload, request_config=IMPORT_REQUEST_CONFIG)
        response = " ".join((result.result_xml or "").split())
        log.info("Réponse X3 pour %s : statut %s, %s", order_number, result.status, response[:500] or "vide")
        error = import_error(result)
        if error is not None:
            raise X3CallError(f"import {self._c.block_import_template} rejeté : {error}")

    def close(self) -> None:
        self._client.close()


class FakeX3Gateway:
    """X3 simulé pour le développement et les tests.

    - `orders` fourni : seules ces commandes existent ;
    - sinon une commande existe si son numéro respecte `order_pattern` (client divers inconnu).
    """

    checks_orders = True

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


def build_gateway(config: X3Config, *, tz: tzinfo) -> X3Gateway:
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
    return SoapX3Gateway(client, config, now=lambda: datetime.now(tz))
