from datetime import date, time, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from cmic_sync.config import Settings
from cmic_sync.db.app_models import AppBase
from cmic_sync.db.engines import session_factory
from cmic_sync.db.source_models import Livraison, SourceBase
from cmic_sync.security import generate_secret_key
from cmic_sync.service import Service
from cmic_sync.sync.store import SyncStore

SECRET_KEY = generate_secret_key()


@pytest.fixture
def sessions():
    engine = create_engine("sqlite+pysqlite://", poolclass=StaticPool)
    AppBase.metadata.create_all(engine)
    yield session_factory(engine)
    engine.dispose()


@pytest.fixture
def store(sessions):
    return SyncStore(sessions)


def livraison(
    code: str,
    order_number: str,
    customer: str = "CLIENT TEST",
    *,
    date_d: date | None = None,
    statut: str = "En attente",
) -> Livraison:
    """Livraison synthétique ; par défaut prévue plus tard, donc jamais en retard."""
    return Livraison(
        code_liv=code,
        client=customer,
        heure_d=time(8, 0),
        date_d=date_d or date.today() + timedelta(days=10),
        camion="CAMION-TEST",
        statut=statut,
        ncde=order_number,
        quantite=1,
        chauffeur="CHAUFFEUR-TEST",
    )


@pytest.fixture
def source_url(tmp_path):
    """Base « outil de planification » synthétique (SQLite) : une commande valide, une inconnue d'X3."""
    url = f"sqlite:///{(tmp_path / 'source.db').as_posix()}"
    engine = create_engine(url)
    SourceBase.metadata.create_all(engine)
    with Session(engine) as session, session.begin():
        session.add_all(
            [
                livraison("LIV-1", "METAL2609BC00001", "CLIENT ALPHA"),
                livraison("LIV-2", "BC*999", "CLIENT BETA"),
            ]
        )
    engine.dispose()
    return url


@pytest.fixture
def make_service(tmp_path, source_url):
    """Service complet sur un fichier SQLite temporaire, migré comme en production."""
    created: list[Service] = []

    def factory(**overrides) -> Service:
        values = {
            "_env_file": None,
            "SOURCE_DATABASE_URL": source_url,
            "source_db_schema": None,
            "app_db_path": tmp_path / "app.db",
            "secret_key": SECRET_KEY,
            "x3_backend": "fake",
        }
        values.update(overrides)
        service = Service(Settings(**values))
        service.migrate()
        created.append(service)
        return service

    yield factory
    for service in created:
        service.close()


@pytest.fixture
def service(make_service):
    return make_service()
