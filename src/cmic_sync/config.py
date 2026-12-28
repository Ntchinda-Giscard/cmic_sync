"""Configuration de démarrage de l'intergiciel : variables d'environnement (et `.env` en dev).

Deux bases bien distinctes :
- la base *source* : celle de l'outil de planification (une autre application). L'intergiciel la lit
  en lecture seule (EF-04), ne la migre jamais et n'y écrit jamais. MySQL/MariaDB en production ;
  en développement, la copie PostgreSQL Neon de `DATABASE_URL` (schéma `projetyous`) ;
- la base *propre* de l'intergiciel : un fichier SQLite qu'il crée et migre lui-même
  (`APP_DB_PATH`) : blocages posés, anomalies, journal, paramètres saisis dans l'interface, admins.

Les paramètres métier (connexions source et X3, traitement, SMTP, destinataires) sont ensuite
modifiables dans l'interface ; ces variables n'en sont que les valeurs initiales.
"""

from __future__ import annotations

import re
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_IDENTIFIER = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Base de l'outil de planification (source, lecture seule) ---
    # Facultatif : la connexion MySQL peut aussi être saisie dans l'interface (elle prime alors).
    source_database_url: str | None = Field(
        default=None, validation_alias=AliasChoices("SOURCE_DATABASE_URL", "DATABASE_URL")
    )
    # PostgreSQL (dev) uniquement : schéma où se trouve la copie des tables. Ignoré sur MySQL.
    source_db_schema: str | None = "projetyous"

    # --- Base propre de l'intergiciel : fichier SQLite créé au premier démarrage ---
    app_db_path: Path = Path("data/cmic_sync.db")

    # --- Traitement (valeurs initiales) ---
    sync_interval_seconds: int = Field(default=300, ge=10)
    # En simulation, aucune écriture n'est faite dans X3 ; les actions sont seulement journalisées.
    sync_dry_run: bool = True
    # Déclencheur du blocage (section 6) : toute pénalité due, ou seulement au-delà d'un seuil.
    block_trigger: Literal["any", "max_threshold"] = "any"
    penalty_max_threshold: Decimal | None = None
    # Retard d'enlèvement : blocage quand aujourd'hui dépasse `livraison.date_d` de plus de N jours.
    block_delay_days: int = Field(default=15, ge=0, le=3650)
    # Statuts de livraison jamais bloqués (séparés par des virgules) : marchandise déjà partie.
    block_excluded_statuses: str = "Livré"
    # EF-08 / RG-03 : pour un client avec compte, bloquer la commande (défaut) ou le client.
    account_customer_block_target: Literal["customer", "order"] = "order"

    # --- Sage X3 (web services SOAP génériques CAdxWebServiceXmlCC, valeurs initiales) ---
    x3_backend: Literal["soap", "fake"] = "fake"
    x3_url: str | None = None
    x3_pool_alias: str | None = None
    x3_lang: str = "FRA"
    x3_user: str | None = None
    x3_password: SecretStr | None = None
    # X3 V6 : identifiants dans le callContext. X3 V12+ : authentification HTTP Basic (défaut).
    x3_credentials_in_context: bool = False
    x3_timeout_seconds: float = 30.0
    # Facultatif : objet X3 servant à vérifier avant blocage que la commande existe (ex. SOH).
    # Vide : pas de vérification, X3 refuse lui-même l'import d'un numéro inconnu.
    x3_order_publication: str | None = None
    x3_order_key_field: str = "SOHNUM"
    x3_order_customer_field: str = "BPCORD"
    x3_customer_publication: str = "BPC"
    x3_customer_key_field: str = "BPCNUM"
    x3_customer_type_field: str = "BPCTYP"
    # Valeurs du champ type client signifiant « client divers » (séparées par des virgules).
    x3_misc_customer_type_values: str = "2"
    # Blocage d'une commande : import X3 (web service standard AOWSIMPORT) avec ce modèle d'import ;
    # `x3_block_user` est le code utilisateur inscrit dans la ligne importée.
    x3_order_block_publication: str | None = "AOWSIMPORT"
    x3_block_import_template: str = "ZYSOH"
    x3_block_user: str = "ADMIN"
    # Blocage d'un client : sous-programme X3 à développer (inutile si on ne bloque que des commandes).
    x3_customer_block_publication: str | None = None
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
        "source_database_url",
        "source_db_schema",
        "x3_url",
        "x3_pool_alias",
        "x3_user",
        "x3_password",
        "x3_order_publication",
        "x3_order_block_publication",
        "x3_customer_block_publication",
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

    @field_validator("source_db_schema")
    @classmethod
    def _valid_identifier(cls, value: str | None) -> str | None:
        if value is not None and not _IDENTIFIER.match(value):
            raise ValueError(f"nom de schéma invalide : {value!r}")
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings()
