"""Client SOAP minimal des web services génériques Sage X3 (`CAdxWebServiceXmlCC`).

Le service est de style RPC/encoded : l'enveloppe est construite à la main plutôt que via un client
WSDL. Points d'accès usuels :

- X3 V12+ (Syracuse) :
  `http(s)://<serveur>:<port>/soap-generic/syracuse/collaboration/syracuse/CAdxWebServiceXmlCC`
  avec authentification HTTP Basic ; `codeUser`/`password` absents du callContext.
- X3 V6 : identifiants transmis dans le callContext.

Chaque appel renvoie un `CAdxResultXml` : `status` (1 = succès, 0 = échec), `messages`
(type 1 info, 2 avertissement, 3 erreur) et `resultXml` (XML sous forme de chaîne).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from types import TracebackType
from xml.etree.ElementTree import Element, ParseError
from xml.sax.saxutils import escape, quoteattr

import httpx
from defusedxml import ElementTree as SafeET


class X3Error(Exception):
    """Erreur d'échange avec X3."""


class X3TransportError(X3Error):
    """X3 injoignable, authentification refusée ou réponse HTTP inexploitable."""


class X3SoapFault(X3Error):
    """Faute SOAP renvoyée par X3 (pool, publication inconnue, etc.)."""


@dataclass(frozen=True, slots=True)
class X3Message:
    type: int  # 1 information, 2 avertissement, 3 erreur
    text: str


@dataclass(frozen=True, slots=True)
class X3Result:
    status: int
    messages: tuple[X3Message, ...]
    result_xml: str | None

    @property
    def ok(self) -> bool:
        return self.status == 1

    def error_text(self) -> str:
        return " | ".join(m.text for m in self.messages if m.text) or f"statut {self.status}"

    def fields(self) -> dict[str, str]:
        """Champs `<FLD NAME="...">` du résultat (première occurrence de chaque nom)."""
        if not self.result_xml:
            return {}
        try:
            root = SafeET.fromstring(self.result_xml)
        except (ParseError, ValueError) as exc:
            raise X3Error("resultXml illisible") from exc
        out: dict[str, str] = {}
        for fld in root.iter("FLD"):
            name = fld.get("NAME")
            if name and name not in out:
                out[name] = (fld.text or "").strip()
        return out


@dataclass(frozen=True, slots=True)
class X3CallContext:
    code_lang: str
    pool_alias: str
    pool_id: str = ""
    request_config: str = "adxwss.optreturn=XML"
    code_user: str | None = None  # X3 V6 uniquement
    password: str | None = None  # X3 V6 uniquement


def build_param_xml(groups: Mapping[str, Mapping[str, str]]) -> str:
    """`<PARAM><GRP ID="..."><FLD NAME="...">valeur</FLD></GRP></PARAM>` pour `run`."""
    parts = ["<PARAM>"]
    for grp_id, fields in groups.items():
        parts.append(f"<GRP ID={quoteattr(grp_id)}>")
        parts.extend(f"<FLD NAME={quoteattr(name)}>{escape(value)}</FLD>" for name, value in fields.items())
        parts.append("</GRP>")
    parts.append("</PARAM>")
    return "".join(parts)


_ENVELOPE = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"'
    ' xmlns:soapenc="http://schemas.xmlsoap.org/soap/encoding/"'
    ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
    ' xmlns:xsd="http://www.w3.org/2001/XMLSchema"'
    ' xmlns:wss="http://www.adonix.com/WSS">'
    "<soapenv:Header/><soapenv:Body>"
    '<wss:{op} soapenv:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
    "{context}{params}"
    "</wss:{op}></soapenv:Body></soapenv:Envelope>"
)


def _str(name: str, value: str) -> str:
    return f'<{name} xsi:type="xsd:string">{escape(value)}</{name}>'


def _keys(keys: Mapping[str, str]) -> str:
    # En SOAP-encoding, le nom des éléments d'un tableau n'est pas significatif.
    items = "".join(
        f'<keys xsi:type="wss:CAdxParamKeyValue">{_str("key", k)}{_str("value", v)}</keys>'
        for k, v in keys.items()
    )
    return (
        '<objectKeys xsi:type="wss:ArrayOfCAdxParamKeyValue"'
        f' soapenc:arrayType="wss:CAdxParamKeyValue[{len(keys)}]">{items}</objectKeys>'
    )


class X3SoapClient:
    def __init__(
        self,
        url: str,
        context: X3CallContext,
        *,
        auth: tuple[str, str] | None = None,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._url = url
        self._context = context
        self._http = httpx.Client(
            auth=auth,
            timeout=timeout,
            transport=transport,
            headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": '""'},
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> X3SoapClient:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()

    def get_description(self, public_name: str) -> X3Result:
        return self._call("getDescription", _str("publicName", public_name))

    def read(self, public_name: str, keys: Mapping[str, str]) -> X3Result:
        return self._call("read", _str("publicName", public_name) + _keys(keys))

    def query(self, public_name: str, keys: Mapping[str, str], list_size: int = 1) -> X3Result:
        size = f'<listSize xsi:type="xsd:int">{int(list_size)}</listSize>'
        return self._call("query", _str("publicName", public_name) + _keys(keys) + size)

    def run(self, public_name: str, input_xml: str, *, request_config: str | None = None) -> X3Result:
        """`input_xml` : XML `<PARAM>` ou JSON, X3 accepte les deux."""
        params = _str("publicName", public_name) + _str("inputXml", input_xml)
        return self._call("run", params, request_config=request_config)

    def _context_xml(self, request_config: str | None = None) -> str:
        ctx = self._context
        parts = [_str("codeLang", ctx.code_lang)]
        if ctx.code_user is not None:
            parts += [_str("codeUser", ctx.code_user), _str("password", ctx.password or "")]
        parts += [
            _str("poolAlias", ctx.pool_alias),
            _str("poolId", ctx.pool_id),
            _str("requestConfig", request_config or ctx.request_config),
        ]
        return f'<callContext xsi:type="wss:CAdxCallContext">{"".join(parts)}</callContext>'

    def _call(self, operation: str, params: str, *, request_config: str | None = None) -> X3Result:
        context = self._context_xml(request_config)
        envelope = _ENVELOPE.format(op=operation, context=context, params=params)
        try:
            response = self._http.post(self._url, content=envelope.encode("utf-8"))
        except httpx.HTTPError as exc:
            raise X3TransportError(f"X3 injoignable ({operation}) : {exc.__class__.__name__}") from exc
        if response.status_code in (401, 403):
            raise X3TransportError(f"X3 a refusé l'authentification (HTTP {response.status_code})")
        try:
            return _parse_response(response.content)
        except X3SoapFault:
            raise
        except X3Error as exc:
            if response.status_code >= 400:
                raise X3TransportError(
                    f"réponse HTTP {response.status_code} inexploitable ({operation})"
                ) from exc
            raise


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _first(root: Element, name: str) -> Element | None:
    return next((el for el in root.iter() if _local(el.tag) == name), None)


def _messages(root: Element) -> Iterator[X3Message]:
    for el in root.iter():
        children = {_local(child.tag): child for child in el}
        if "message" in children and "type" in children:
            raw_type = (children["type"].text or "").strip()
            yield X3Message(
                type=int(raw_type) if raw_type.isdigit() else 0,
                text=(children["message"].text or "").strip(),
            )


def _parse_response(content: bytes) -> X3Result:
    try:
        root = SafeET.fromstring(content)
    except (ParseError, ValueError) as exc:
        raise X3Error("réponse X3 non XML") from exc

    fault = _first(root, "Fault")
    if fault is not None:
        faultstring = _first(fault, "faultstring")
        text = (faultstring.text or "").strip() if faultstring is not None else ""
        raise X3SoapFault(text or "faute SOAP sans message")

    status_el = _first(root, "status")
    raw_status = (status_el.text or "").strip() if status_el is not None else ""
    if not raw_status.isdigit():
        raise X3Error("réponse X3 sans statut")

    result_el = _first(root, "resultXml")
    result_xml = result_el.text if result_el is not None and (result_el.text or "").strip() else None
    return X3Result(status=int(raw_status), messages=tuple(_messages(root)), result_xml=result_xml)
