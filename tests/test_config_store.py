import pytest
from pydantic import ValidationError
from sqlalchemy import select

from cmic_sync.admins import authenticate, change_password, upsert_admin
from cmic_sync.db.app_models import AppSetting, EventLog
from cmic_sync.managed_config import AlertConfig, ProcessingConfig, SmtpConfig
from cmic_sync.security import SecretKeyError, generate_secret_key, hash_password, verify_password

SMTP = SmtpConfig(
    host="smtp.example.test",
    port=465,
    security="ssl",
    user="robot",
    password="mot-de-passe-smtp",
    sender="intergiciel@example.test",
)


def test_defaults_come_from_the_environment(make_service):
    config = make_service(x3_lang="ENG", sync_interval_seconds=120).load_config()

    assert (config.x3.lang, config.processing.interval_seconds, config.processing.dry_run) == (
        "ENG",
        120,
        True,
    )
    assert not config.smtp.configured


def test_saved_section_wins_and_its_password_is_encrypted_at_rest(service):
    service.config_store.save_section("smtp", SMTP, updated_by="admin")

    assert service.load_config().smtp == SMTP
    with service.sessions() as session:
        raw = session.get(AppSetting, "smtp").value
        config_events = list(session.scalars(select(EventLog).where(EventLog.event_type == "CONFIG")))
    assert "mot-de-passe-smtp" not in raw
    assert '"password": "enc:' in raw
    assert len(config_events) == 1
    assert service.config_store.saved_info("smtp")[1] == "admin"


def test_a_different_secret_key_cannot_read_saved_passwords(make_service, service):
    service.config_store.save_section("smtp", SMTP, updated_by="admin")
    other = make_service(secret_key=generate_secret_key())  # même fichier SQLite, autre clé

    with pytest.raises(SecretKeyError):
        other.load_config()


def test_saving_a_password_requires_a_secret_key(make_service):
    service = make_service(secret_key=None)

    with pytest.raises(SecretKeyError):
        service.config_store.save_section("smtp", SMTP, updated_by="admin")


def test_state_values_round_trip(service):
    service.config_store.set_state("state.test", {"at": "2026-12-01T08:00:00+00:00", "n": 3})
    assert service.config_store.get_state("state.test") == {"at": "2026-12-01T08:00:00+00:00", "n": 3}
    assert service.config_store.get_state("state.absent") is None


def test_recipients_are_split_deduplicated_and_validated():
    assert AlertConfig(recipients="a@x.test; b@x.test\na@x.test").recipients == ["a@x.test", "b@x.test"]
    with pytest.raises(ValidationError, match="pas-une-adresse"):
        AlertConfig(recipients="a@x.test, pas-une-adresse")


def test_max_threshold_trigger_needs_a_threshold():
    with pytest.raises(ValidationError, match="seuil"):
        ProcessingConfig(block_trigger="max_threshold")


def test_password_hashing():
    stored = hash_password("cheval correct batterie")
    assert stored.startswith("scrypt$")
    assert verify_password("cheval correct batterie", stored)
    assert not verify_password("autre chose", stored)
    assert not verify_password("x", "pas-un-hachage")


def test_admin_accounts(service):
    with pytest.raises(ValueError, match="trop court"):
        upsert_admin(service.sessions, "admin", "court")
    assert upsert_admin(service.sessions, "admin", "motdepasse-solide") is True
    assert upsert_admin(service.sessions, "admin", "autre-motdepasse") is False

    assert authenticate(service.sessions, "admin", "autre-motdepasse")
    assert not authenticate(service.sessions, "admin", "motdepasse-solide")
    assert not authenticate(service.sessions, "inconnu", "autre-motdepasse")

    with pytest.raises(ValueError, match="actuel incorrect"):
        change_password(service.sessions, "admin", "faux", "nouveau-motdepasse")
    change_password(service.sessions, "admin", "autre-motdepasse", "nouveau-motdepasse")
    assert authenticate(service.sessions, "admin", "nouveau-motdepasse")
