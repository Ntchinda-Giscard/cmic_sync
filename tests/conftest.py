import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from cmic_sync.db.app_models import AppBase
from cmic_sync.db.engines import session_factory
from cmic_sync.sync.store import SyncStore


@pytest.fixture
def sessions():
    engine = create_engine("sqlite+pysqlite://", poolclass=StaticPool)
    AppBase.metadata.create_all(engine)
    yield session_factory(engine)
    engine.dispose()


@pytest.fixture
def store(sessions):
    return SyncStore(sessions)
