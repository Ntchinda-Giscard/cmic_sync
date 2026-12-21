from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from pydantic import ValidationError

from cmic_sync.config import Settings
from cmic_sync.db.app_models import AppBase
from cmic_sync.db.engines import normalize_url
from cmic_sync.db.migrate import current_revision, head_revision


def settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_normalize_url_selects_the_project_drivers():
    assert normalize_url("postgresql://u@h/db").drivername == "postgresql+psycopg"
    assert normalize_url("mysql://u@h/db").drivername == "mysql+pymysql"


def test_blank_optional_settings_become_none():
    s = settings(source_db_schema="", x3_url=" ", SOURCE_DATABASE_URL="")
    assert (s.source_db_schema, s.x3_url, s.source_database_url) == (None, None, None)


def test_schema_names_are_validated():
    with pytest.raises(ValidationError):
        settings(source_db_schema='x"; drop schema public; --')


def test_app_database_is_a_local_sqlite_file_by_default():
    assert settings().app_db_path == Path("data/cmic_sync.db")


def test_app_database_file_is_created_and_migrated(service):
    assert service.settings.app_db_path.exists()
    assert current_revision(service.app_engine) == head_revision()


def test_migrations_match_the_models(service):
    with service.app_engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_type": True})
        assert compare_metadata(context, AppBase.metadata) == []


def test_migrating_twice_is_harmless(service):
    service.migrate()
    assert current_revision(service.app_engine) == head_revision()
