import json
import re
import smtplib
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from cmic_sync.admins import upsert_admin
from cmic_sync.domain import BlockTarget, TargetType
from cmic_sync.web.app import create_app
from cmic_sync.x3.soap import X3Result, X3SoapClient

PASSWORD = "motdepasse-solide"


@pytest.fixture
def client(service):
    upsert_admin(service.sessions, "admin", PASSWORD)
    with TestClient(create_app(service, start_worker=False)) as test_client:
        yield test_client


def csrf_of(response) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', response.text)
    assert match, "jeton CSRF absent de la page"
    return match.group(1)


def login(client, password=PASSWORD, next_path="/"):
    token = csrf_of(client.get("/login"))
    return client.post(
        "/login",
        data={"csrf": token, "username": "admin", "password": password, "next": next_path},
        follow_redirects=False,
    )


@pytest.fixture
def admin(client):
    assert login(client).status_code == 303
    return client


def post(client, path, data=None, page=None):
    token = csrf_of(client.get(page or "/"))
    return client.post(path, data={"csrf": token, **(data or {})}, follow_redirects=False)


# --- Accès ---


def test_healthcheck_is_public(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_pages_require_a_login(client):
    response = client.get("/logs?level=ERROR", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=/logs%3Flevel%3DERROR"


def test_wrong_password_is_rejected_and_logged(client, service):
    response = login(client, password="mauvais-motdepasse")
    assert response.status_code == 401
    assert "incorrect" in response.text


def test_repeated_failures_are_throttled(client):
    for _ in range(5):
        login(client, password="mauvais-motdepasse")
    assert login(client).status_code == 429


def test_login_does_not_redirect_outside_the_site(client):
    assert login(client, next_path="//evil.example").headers["location"] == "/"


def test_forms_without_csrf_token_are_refused(admin, service):
    response = admin.post("/service/stop", data={}, follow_redirects=False)
    assert response.status_code == 403
    assert service.load_config().processing.enabled is True


def test_security_headers(admin):
    response = admin.get("/")
    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/blocks",
        "/blocks?state=released",
        "/anomalies",
        "/anomalies?state=resolved",
        "/logs",
        "/account",
        "/settings/source",
        "/settings/x3",
        "/settings/processing",
        "/settings/smtp",
        "/settings/alerts",
    ],
)
def test_pages_render(admin, path):
    assert admin.get(path).status_code == 200


def test_unknown_page_is_a_404(admin):
    assert admin.get("/settings/inconnu").status_code == 404


# --- Paramètres ---


SMTP_FORM = {
    "host": "smtp.example.test",
    "port": "587",
    "security": "starttls",
    "user": "robot",
    "password": "mot-de-passe-smtp",
    "sender": "intergiciel@example.test",
    "timeout_seconds": "30",
    "action": "save",
}


def test_smtp_settings_are_saved_and_a_blank_password_keeps_the_stored_one(admin, service):
    assert post(admin, "/settings/smtp", SMTP_FORM, "/settings/smtp").status_code == 303
    assert (
        post(
            admin, "/settings/smtp", {**SMTP_FORM, "password": "", "port": "2525"}, "/settings/smtp"
        ).status_code
        == 303
    )

    smtp = service.load_config().smtp
    assert smtp.port == 2525
    assert smtp.password.get_secret_value() == "mot-de-passe-smtp"
    page = admin.get("/settings/smtp").text
    assert "mot-de-passe-smtp" not in page
    assert "laisser vide pour le conserver" in page


def test_invalid_values_are_explained_in_french(admin, service):
    form = {"interval_seconds": "5", "block_trigger": "max_threshold", "max_threshold": "", "action": "save"}
    response = post(admin, "/settings/processing", form, "/settings/processing")

    assert response.status_code == 400
    assert "supérieur ou égal à 10" in response.text
    assert service.config_store.saved_info("processing") is None


def test_recipients_are_saved_one_per_line(admin, service):
    form = {"recipients": "a@example.test\nb@example.test", "frequency": "hourly", "action": "save"}
    assert post(admin, "/settings/alerts", form, "/settings/alerts").status_code == 303
    assert service.load_config().alerts.recipients == ["a@example.test", "b@example.test"]


def test_smtp_test_button_sends_without_saving(admin, service, monkeypatch):
    sent = []

    class FakeSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def starttls(self, context=None):
            pass

        def login(self, user, password):
            pass

        def send_message(self, message):
            sent.append(message)

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    form = {**SMTP_FORM, "action": "test", "test_recipient": "moi@example.test"}
    response = post(admin, "/settings/smtp", form, "/settings/smtp")

    assert response.status_code == 200
    assert "Email de test envoyé à moi@example.test" in response.text
    assert sent and sent[0]["To"] == "moi@example.test"
    assert service.config_store.saved_info("smtp") is None


def test_source_connection_test_reports_the_row_count(admin):
    form = {"host": "", "port": "3306", "action": "test"}
    response = post(admin, "/settings/source", form, "/settings/source")
    assert "2 livraisons lisibles" in response.text


# --- Service ---


def test_stop_and_start_processing(admin, service):
    post(admin, "/service/stop")
    assert service.load_config().processing.enabled is False
    post(admin, "/service/start")
    assert service.load_config().processing.enabled is True


def test_run_now_executes_a_cycle(admin):
    post(admin, "/service/run")
    assert "BC*999" in admin.get("/anomalies").text
    assert "Réussi" in admin.get("/").text


# --- Blocages ---


def simulated_block(service):
    service.store.record_block(
        BlockTarget(TargetType.ORDER, "METAL2609BC00001"),
        order_numbers=["METAL2609BC00001"],
        customer="CLIENT ALPHA",
        amount=Decimal("150000"),
        reason="Pénalité due",
        simulated=True,
    )
    return next(iter(service.store.active_blocks(simulated=True).values()))


def test_manual_release_needs_a_reason(admin, service):
    block = simulated_block(service)
    response = post(
        admin, f"/blocks/{block.id}/release", {"reason": "ok", "hold_hours": "72"}, f"/blocks/{block.id}"
    )
    assert response.status_code == 400
    assert service.store.get_block(block.id).released_at is None


def test_manual_release_records_who_and_holds_the_target(admin, service):
    block = simulated_block(service)
    form = {"reason": "Paiement reçu par virement", "hold_hours": "72"}
    assert post(admin, f"/blocks/{block.id}/release", form, f"/blocks/{block.id}").status_code == 303

    released = service.store.get_block(block.id)
    assert (released.released_by, released.release_reason) == ("admin", "Paiement reçu par virement")
    assert "Déblocage manuel de la commande METAL2609BC00001 par admin" in admin.get("/logs?type=ORDERS").text
    assert released.hold_until is not None
    assert BlockTarget(TargetType.ORDER, "METAL2609BC00001") in service.store.held_targets()


# --- Journal ---


def test_log_filters_and_csv_export(admin, service):
    service.store.log_event("ANOMALY", "Numéro piégé", order_number="=HYPERLINK(1)", level="WARNING")

    assert "Numéro piégé" in admin.get("/logs?type=ANOMALY&q=HYPERLINK").text
    assert "Numéro piégé" not in admin.get("/logs?type=BLOCK_ORDER").text

    csv_text = admin.get("/logs.csv?type=ANOMALY").text
    assert csv_text.startswith("\ufeffDate;Niveau;Événement;Commande;Client;Web service X3")
    assert "'=HYPERLINK(1)" in csv_text


def test_journal_shows_order_and_customer_blocks_with_their_web_service(admin, service):
    service.store.record_block(
        BlockTarget(TargetType.CUSTOMER, "CLI01"),
        order_numbers=["ORD-1", "ORD-2"],
        customer="CLI01",
        amount=Decimal("300"),
        reason="Pénalité due",
        simulated=False,
        web_service="YBLKCLI",
    )
    service.store.record_block(
        BlockTarget(TargetType.ORDER, "ORD-9"),
        order_numbers=["ORD-9"],
        customer="DIV01",
        amount=Decimal("10"),
        reason="Pénalité due",
        simulated=True,
        web_service="YBLKCMD",
    )

    page = admin.get("/logs?type=X3_ACTIONS").text
    assert '<span class="evt evt-block_customer">Blocage client</span>' in page
    assert '<span class="evt evt-block_order">Blocage commande</span>' in page
    assert "YBLKCLI" in page and "YBLKCMD" in page and ">simulé<" in page

    customers_only = admin.get("/logs?type=CUSTOMERS").text
    assert "evt-block_customer" in customers_only and "evt-block_order" not in customers_only

    csv_text = admin.get("/logs.csv?type=X3_ACTIONS").text
    assert ";Blocage client;" in csv_text
    assert "YBLKCMD (simulation, non appelé)" in csv_text


def test_dashboard_warns_when_a_needed_block_web_service_is_missing(admin, service):
    assert "Web service X3 de blocage" not in admin.get("/").text  # commandes seules : AOWSIMPORT suffit

    processing = service.load_config().processing.model_copy(update={"account_target": "customer"})
    service.config_store.save_section("processing", processing, updated_by="test")

    page = admin.get("/").text
    assert "Web service X3 de blocage des clients (X3_CUSTOMER_BLOCK_PUBLICATION) non renseigné" in page


def test_x3_page_only_shows_the_connection(admin):
    page = admin.get("/settings/x3").text
    names = set(re.findall(r'<(?:input|select|textarea)[^>]* name="([^"]+)"', page)) - {"csrf"}
    assert names == {
        "backend",
        "url",
        "pool_alias",
        "lang",
        "user",
        "password",
        "credentials_in_context",
        "timeout_seconds",
    }


def test_saving_the_x3_page_leaves_technical_settings_to_the_environment(make_service):
    form = {"backend": "soap", "url": "http://x3.invalid/soap", "pool_alias": "SEEDPOOL", "action": "save"}
    service = make_service(x3_order_publication="YSOH", x3_block_user="ROBOT")
    upsert_admin(service.sessions, "admin", PASSWORD)
    with TestClient(create_app(service, start_worker=False)) as client:
        assert login(client).status_code == 303
        assert post(client, "/settings/x3", form, "/settings/x3").status_code == 303

    x3 = service.load_config().x3
    assert (x3.backend, x3.pool_alias) == ("soap", "SEEDPOOL")
    assert (x3.order_publication, x3.block_user, x3.order_block_publication) == (
        "YSOH",
        "ROBOT",
        "AOWSIMPORT",
    )
    later = make_service(x3_block_user="AUTRE").load_config().x3  # même base, environnement modifié
    assert (later.pool_alias, later.block_user) == ("SEEDPOOL", "AUTRE")


def test_blocking_rule_is_editable(admin, service):
    form = {
        "enabled": "1",
        "dry_run": "1",
        "interval_seconds": "300",
        "delay_days": "20",
        "excluded_statuses": "",
        "block_trigger": "any",
        "account_target": "order",
        "log_retention_days": "365",
        "action": "save",
    }
    assert post(admin, "/settings/processing", form, "/settings/processing").status_code == 303
    saved = service.load_config().processing
    assert (saved.delay_days, saved.excluded_status_list, saved.dry_run) == (20, (), True)


@pytest.mark.parametrize("accepted", [True, False], ids=["accepté", "refusé"])
def test_the_unblock_button_sends_the_unblock_line_to_x3(admin, service, monkeypatch, accepted):
    lines = []

    def run(self, public_name, input_xml, *, request_config=None):
        lines.append((public_name, json.loads(input_xml)["GRP1"]["I_FILE"]))
        output = json.dumps({"GRP1": {"O_STATUS": "0" if accepted else "4", "O_MESSA": "fiche verrouillée"}})
        return X3Result(status=1, messages=(), result_xml=output)

    monkeypatch.setattr(X3SoapClient, "run", run)
    x3 = service.load_config().x3.model_copy(
        update={"backend": "soap", "url": "http://x3.invalid/soap", "pool_alias": "POOLTEST"}
    )
    service.config_store.save_section("x3", x3, updated_by="test")
    target = BlockTarget(TargetType.ORDER, "ORD-1")
    service.store.record_block(
        target, order_numbers=["ORD-1"], customer=None, amount=None, reason="retard", simulated=False
    )
    block = service.store.active_blocks(simulated=False)[target]
    assert "montant non fourni" in admin.get(f"/blocks/{block.id}").text

    post(
        admin, f"/blocks/{block.id}/release", {"reason": "accord", "hold_hours": "24"}, f"/blocks/{block.id}"
    )

    [(web_service, imported)] = lines
    assert web_service == "AOWSIMPORT"
    assert re.fullmatch(r"E;ORD-1;;MANUEL;1;\d\d:\d\d;ADMIN\|END", imported)
    assert (target in service.store.active_blocks(simulated=False)) is not accepted
    journal = admin.get("/logs").text
    if accepted:
        assert "Déblocage manuel de la commande ORD-1 par admin via le web service AOWSIMPORT" in journal
        assert target in service.store.held_targets()  # dérogation de 24 h : pas de reblocage immédiat
    else:
        assert "fiche verrouillée" in journal
