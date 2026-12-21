"""Configuration de l'intergiciel, lue depuis les variables d'environnement (et `.env` en dev).

Deux bases distinctes :
- la base *source* : l'outil de planification (MySQL en production, accès lecture seule, EF-04) ;
- la base *applicative* : registre des blocages, anomalies et journal de l'intergiciel.

En développement, les deux pointent sur la base PostgreSQL Neon de `DATABASE_URL`, chacune dans son
propre schéma (`projetyous` et `cmic_sync`). En production MySQL, le schéma est la base de données
indiquée dans l'URL et les paramètres `*_DB_SCHEMA` sont ignorés.
"""

from __future__ import annotations

import re
from decimal import Decimal
from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import make_url

_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Base de l'outil de planification (source, lecture seule) ---
    source_database_url: str = Field(validation_alias=AliasChoices("SOURCE_DATABASE_URL", "DATABASE_URL"))
    source_db_schema: str | None = "projetyous"

    # --- Base propre de l'intergiciel ---
    app_database_url: str = Field(validation_alias=AliasChoices("APP_DATABASE_URL", "DATABASE_URL"))
    app_db_schema: str | None = "cmic_sync"
    # Migrations : connexion directe (non poolée) recommandée par Neon.
    migrations_database_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("MIGRATIONS_DATABASE_URL", "DATABASE_URL_UNPOOLED"),
    )

    # --- Traitement ---
    sync_interval_seconds: int = Field(default=300, ge=10)
    # En simulation, aucune écriture n'est faite dans X3 ; les actions sont seulement journalisées.
    sync_dry_run: bool = True
    # Déclencheur du blocage (section 6) : toute pénalité due, ou seulement au-delà d'un seuil.
    block_trigger: Literal["any", "max_threshold"] = "any"
    penalty_max_threshold: Decimal | None = None
    # EF-08 / RG-03 : pour un client avec compte, bloquer le client (défaut) ou la commande.
    account_customer_block_target: Literal["customer", "order"] = "customer"

    # --- Sage X3 (web services SOAP génériques CAdxWebServiceXmlCC) ---
    x3_backend: Literal["soap", "fake"] = "fake"
    x3_url: str | None = None
    x3_pool_alias: str | None = None
    x3_lang: str = "FRA"
    x3_user: str | None = None
    x3_password: SecretStr | None = None
    # X3 V6 : identifiants dans le callContext. X3 V12+ : authentification HTTP Basic (défaut).
    x3_credentials_in_context: bool = False
    x3_timeout_seconds: float = 30.0
    x3_order_publication: str = "SOH"
    x3_order_key_field: str = "SOHNUM"
    x3_order_customer_field: str = "BPCORD"
    x3_customer_publication: str = "BPC"
    x3_customer_key_field: str = "BPCNUM"
    x3_customer_type_field: str = "BPCTYP"
    # Valeurs du champ type client signifiant « client divers » (séparées par des virgules).
    x3_misc_customer_type_values: str = "2"
    # Sous-programme X3 publié qui pose / lève le blocage (à développer côté X3).
    x3_block_publication: str | None = None
    x3_not_found_pattern: str = r"inexistant|n'existe pas|introuvable|does not exist|not found"
    # Backend « fake » : une commande existe si son numéro respecte ce format.
    fake_x3_order_pattern: str = r"^(METAL|PFMET)\d{4}BC\d{5}$"

    log_level: str = "INFO"

    # --- Interface d'administration ---
    # Clé Fernet : chiffre les mots de passe en base (EF-20) et signe les sessions. `cmic-sync gen-secret`.
    secret_key: SecretStr | None = None
    web_host: str = "127.0.0.1"
    web_port: int = 8080
    session_cookie_secure: bool = False  # true derrière HTTPS
    display_timezone: str = "Africa/Douala"
    # Création du premier administrateur au démarrage, si aucun n'existe.
    admin_username: str | None = None
    admin_password: SecretStr | None = None

    @field_validator(
        "source_db_schema",
        "app_db_schema",
        "migrations_database_url",
        "x3_url",
        "x3_pool_alias",
        "x3_user",
        "x3_block_publication",
        "penalty_max_threshold",
        "secret_key",
        "admin_username",
        "admin_password",
        mode="before",
    )
    @classmethod
    def _empty_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("source_db_schema", "app_db_schema")
    @classmethod
    def _valid_identifier(cls, value: str | None) -> str | None:
        if value is not None and not _IDENTIFIER.match(value):
            raise ValueError(f"nom de schéma invalide : {value!r}")
        return value

    @property
    def migrations_url(self) -> str:
        """URL pour Alembic : explicite, sinon l'URL applicative sans le pooler Neon."""
        if self.migrations_database_url:
            return self.migrations_database_url
        return direct_neon_url(self.app_database_url)

    @property
    def misc_customer_type_values(self) -> frozenset[str]:
        return frozenset(v.strip() for v in self.x3_misc_customer_type_values.split(",") if v.strip())


def direct_neon_url(url: str) -> str:
    """Neon : l'hôte direct est l'hôte poolé sans le suffixe `-pooler`."""
    parsed = make_url(url)
    host = parsed.host or ""
    if host.endswith(".neon.tech") and "-pooler." in host:
        parsed = parsed.set(host=host.replace("-pooler.", ".", 1))
        return parsed.render_as_string(hide_password=False)
    return url


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
