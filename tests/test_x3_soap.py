import httpx
import pytest

from cmic_sync.domain import BlockTarget, TargetType, X3Order
from cmic_sync.managed_config import X3Config
from cmic_sync.x3.gateway import SoapX3Gateway, X3CallError, X3NotConfigured, build_block_input
from cmic_sync.x3.soap import X3CallContext, X3SoapClient, X3SoapFault, X3TransportError

NS = (
    'xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
    'xmlns:xsd="http://www.w3.org/2001/XMLSchema" '
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
    'xmlns:soapenc="http://schemas.xmlsoap.org/soap/encoding/"'
)


def response(op: str, inner: str) -> str:
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><soapenv:Envelope {NS}><soapenv:Body>'
        f'<ns1:{op}Response xmlns:ns1="http://www.adonix.com/WSS">'
        f'<{op}Return xsi:type="ns1:CAdxResultXml">{inner}</{op}Return>'
        f"</ns1:{op}Response></soapenv:Body></soapenv:Envelope>"
    )


READ_OK = response(
    "read",
    '<messages xsi:type="soapenc:Array"/>'
    '<resultXml xsi:type="xsd:string">&lt;RESULT&gt;&lt;GRP ID="SOH0_1"&gt;'
    '&lt;FLD NAME="SOHNUM" TYPE="Char"&gt;ORD-0001&lt;/FLD&gt;'
    '&lt;FLD NAME="BPCORD" TYPE="Char"&gt;CLI01&lt;/FLD&gt;'
    "&lt;/GRP&gt;&lt;/RESULT&gt;</resultXml>"
    '<status xsi:type="xsd:int">1</status>',
)


def read_error(text: str) -> str:
    return response(
        "read",
        '<messages xsi:type="soapenc:Array"><messages xsi:type="ns1:CAdxMessage">'
        f'<message xsi:type="xsd:string">{text}</message><type xsi:type="xsd:string">3</type>'
        '</messages></messages><resultXml xsi:nil="true"/><status xsi:type="xsd:int">0</status>',
    )


FAULT = (
    f"<soapenv:Envelope {NS}><soapenv:Body><soapenv:Fault><faultcode>soapenv:Server</faultcode>"
    "<faultstring>Pool alias inconnu</faultstring></soapenv:Fault></soapenv:Body></soapenv:Envelope>"
)


def make_client(handler, **context) -> X3SoapClient:
    return X3SoapClient(
        "http://x3.test/soap",
        X3CallContext(code_lang="FRA", pool_alias="POOLTEST", **context),
        auth=("WSUSER", "secret"),
        transport=httpx.MockTransport(handler),
    )


def make_gateway(handler) -> SoapX3Gateway:
    config = X3Config(backend="soap", order_block_publication="YBLKCMD", customer_block_publication="YBLKCLI")
    return SoapX3Gateway(make_client(handler), config)


# --- Client SOAP ---


def test_read_sends_an_rpc_envelope_and_parses_fields():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content.decode()
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(200, text=READ_OK)

    with make_client(handler) as client:
        result = client.read("SOH", {"SOHNUM": "ORD-0001"})

    assert result.ok
    assert result.fields() == {"SOHNUM": "ORD-0001", "BPCORD": "CLI01"}
    body = seen["body"]
    assert "<wss:read soapenv:encodingStyle=" in body
    assert '<publicName xsi:type="xsd:string">SOH</publicName>' in body
    assert '<poolAlias xsi:type="xsd:string">POOLTEST</poolAlias>' in body
    assert '<key xsi:type="xsd:string">SOHNUM</key><value xsi:type="xsd:string">ORD-0001</value>' in body
    assert "codeUser" not in body  # V12 : authentification HTTP Basic
    assert seen["auth"].startswith("Basic ")


def test_v6_context_carries_the_credentials():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content.decode()
        return httpx.Response(200, text=READ_OK)

    make_client(handler, code_user="WSUSER", password="pw").read("SOH", {"SOHNUM": "X"})

    assert '<codeUser xsi:type="xsd:string">WSUSER</codeUser>' in seen["body"]


def test_values_are_xml_escaped():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content.decode()
        return httpx.Response(200, text=READ_OK)

    make_client(handler).read("SOH", {"SOHNUM": "A&B<C>"})

    assert "A&amp;B&lt;C&gt;" in seen["body"]


def test_soap_fault_is_raised():
    client = make_client(lambda r: httpx.Response(500, text=FAULT))
    with pytest.raises(X3SoapFault, match="Pool alias inconnu"):
        client.read("SOH", {"SOHNUM": "X"})


@pytest.mark.parametrize(
    "handler",
    [
        lambda r: httpx.Response(401, text="Unauthorized"),
        lambda r: httpx.Response(502, text="Bad gateway"),
        lambda r: (_ for _ in ()).throw(httpx.ConnectError("connexion refusée")),
    ],
    ids=["auth", "http-502", "network"],
)
def test_transport_problems_raise_transport_error(handler):
    with pytest.raises(X3TransportError):
        make_client(handler).read("SOH", {"SOHNUM": "X"})


# --- Passerelle métier ---


def test_gateway_reads_the_order_customer():
    gateway = make_gateway(lambda r: httpx.Response(200, text=READ_OK))
    assert gateway.get_order("ORD-0001") == X3Order("ORD-0001", "CLI01")


def test_gateway_returns_none_for_a_missing_order():
    gateway = make_gateway(lambda r: httpx.Response(200, text=read_error("ORD-9999 : Fiche inexistante")))
    assert gateway.get_order("ORD-9999") is None


def test_gateway_raises_on_other_x3_errors():
    gateway = make_gateway(lambda r: httpx.Response(200, text=read_error("Accès refusé")))
    with pytest.raises(X3CallError, match="Accès refusé"):
        gateway.get_order("ORD-0001")


def test_block_input_follows_the_proposed_contract():
    xml = build_block_input(BlockTarget(TargetType.CUSTOMER, "CLI01"), blocked=True, reason="Due <10> & co")
    assert xml == (
        '<PARAM><GRP ID="GRP1"><FLD NAME="YKEY">CLI01</FLD>'
        '<FLD NAME="YACT">BLOCK</FLD><FLD NAME="YREASON">Due &lt;10&gt; &amp; co</FLD></GRP></PARAM>'
    )


@pytest.mark.parametrize(
    ("target", "publication"),
    [
        (BlockTarget(TargetType.ORDER, "ORD-1"), "YBLKCMD"),
        (BlockTarget(TargetType.CUSTOMER, "CLI01"), "YBLKCLI"),
    ],
)
def test_orders_and_customers_use_their_own_web_service(target, publication):
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content.decode()
        return httpx.Response(200, text=response("run", '<status xsi:type="xsd:int">1</status>'))

    gateway = make_gateway(handler)
    gateway.set_block(target, blocked=False, reason="payée")

    assert gateway.block_web_service(target.type) == publication
    assert "<wss:run " in seen["body"]
    assert f'<publicName xsi:type="xsd:string">{publication}</publicName>' in seen["body"]
    # Le paramètre XML voyage échappé dans <inputXml> (chaîne RPC/encoded).
    assert f'&lt;FLD NAME="YKEY"&gt;{target.key}&lt;/FLD&gt;' in seen["body"]
    assert "UNBLOCK" in seen["body"]


def test_missing_customer_web_service_is_reported():
    gateway = SoapX3Gateway(make_client(lambda r: httpx.Response(500)), X3Config(backend="soap"))
    with pytest.raises(X3NotConfigured, match="blocage des clients"):
        gateway.set_block(BlockTarget(TargetType.CUSTOMER, "CLI01"), blocked=True, reason="due")
