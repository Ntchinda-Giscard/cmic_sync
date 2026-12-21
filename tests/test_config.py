import pytest
from pydantic import ValidationError

from cmic_sync.config import Settings, direct_neon_url
from cmic_sync.db.engines import normalize_url


def settings(**overrides) -> Settings:
    return Settings(
        _env_file=None, SOURCE_DATABASE_URL="sqlite://", APP_DATABASE_URL="sqlite://", **overrides
    )


def test_direct_neon_url_drops_the_pooler_suffix():
    pooled = "postgresql://u:p@ep-abc-123-pooler.sa-east-1.aws.neon.tech/neondb?sslmode=require"
    assert (
        direct_neon_url(pooled)
        == "postgresql://u:p@ep-abc-123.sa-east-1.aws.neon.tech/neondb?sslmode=require"
    )


def test_non_neon_urls_are_left_alone():
    url = "mysql+pymysql://u:p@db-pooler.example.com/cmic_sync"
    assert direct_neon_url(url) == url


def test_normalize_url_selects_the_project_drivers():
    assert normalize_url("postgresql://u@h/db").drivername == "postgresql+psycopg"
    assert normalize_url("mysql://u@h/db").drivername == "mysql+pymysql"


def test_blank_optional_settings_become_none():
    assert settings(app_db_schema="", x3_url=" ").app_db_schema is None


def test_schema_names_are_validated():
    with pytest.raises(ValidationError):
        settings(app_db_schema='x"; drop schema public; --')


def test_migrations_url_prefers_the_explicit_value():
    assert (
        settings(MIGRATIONS_DATABASE_URL="postgresql://direct/db").migrations_url == "postgresql://direct/db"
    )
