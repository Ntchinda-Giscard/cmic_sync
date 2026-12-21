import smtplib
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from cmic_sync.db.app_models import EventLog
from cmic_sync.domain import PlanningOrder
from cmic_sync.managed_config import AlertConfig, ManagedConfig, SmtpConfig
from cmic_sync.notify import EmailError, send_anomaly_digest, send_email

TZ = ZoneInfo("Africa/Douala")
NOW = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)


class FakeSMTP:
    sent: list = []
    fail = False

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        return None

    def login(self, user, password):
        return None

    def send_message(self, message):
        if FakeSMTP.fail:
            raise smtplib.SMTPServerDisconnected("connexion perdue")
        FakeSMTP.sent.append(message)


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.sent, FakeSMTP.fail = [], False
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    return FakeSMTP


def config(frequency="daily") -> ManagedConfig:
    return ManagedConfig(
        smtp=SmtpConfig(host="smtp.example.test", sender="intergiciel@example.test"),
        alerts=AlertConfig(recipients=["logistique@example.test"], frequency=frequency),
    )


def anomaly(number: str) -> PlanningOrder:
    return PlanningOrder(
        source_ref=f"LIV-{number}",
        order_number=number,
        raw_order_number=number,
        customer_name="CLIENT TEST",
        pickup_date=None,
    )


def events(service, event_type):
    with service.sessions() as session:
        return list(session.scalars(select(EventLog).where(EventLog.event_type == event_type)))


def digest(service, cfg, now=NOW, sleep=lambda _s: None):
    return send_anomaly_digest(cfg, service.store, service.config_store, now=now, tz=TZ, sleep=sleep)


def test_each_anomaly_is_reported_once(service, smtp):
    service.store.open_anomaly(anomaly("BC*054"))

    assert digest(service, config()) == 1
    assert digest(service, config(), now=NOW + timedelta(days=2)) == 0

    assert len(smtp.sent) == 1
    assert smtp.sent[0]["To"] == "logistique@example.test"
    assert "BC*054" in smtp.sent[0].get_content()
    assert service.store.unnotified_anomalies() == []
    assert len(events(service, "EMAIL")) == 1


def test_daily_frequency_waits_a_day_between_reports(service, smtp):
    service.store.open_anomaly(anomaly("A-1"))
    digest(service, config("daily"))
    service.store.open_anomaly(anomaly("A-2"))

    assert digest(service, config("daily"), now=NOW + timedelta(hours=3)) == 0
    assert digest(service, config("daily"), now=NOW + timedelta(days=1)) == 1
    assert len(smtp.sent) == 2


def test_failed_sending_is_retried_logged_and_kept_for_later(service, smtp):
    smtp.fail = True
    waits: list[float] = []
    service.store.open_anomaly(anomaly("A-1"))

    assert digest(service, config("cycle"), sleep=waits.append) == 0

    assert len(waits) == 2  # 3 tentatives
    assert [e.level for e in events(service, "EMAIL_FAILED")] == ["ERROR"]
    assert len(service.store.unnotified_anomalies()) == 1


def test_nothing_is_sent_without_smtp_or_recipients(service, smtp):
    service.store.open_anomaly(anomaly("A-1"))

    assert digest(service, ManagedConfig()) == 0
    assert smtp.sent == []


def test_send_email_requires_a_configured_server():
    with pytest.raises(EmailError, match="non configuré"):
        send_email(SmtpConfig(), ["a@example.test"], "sujet", "corps")
