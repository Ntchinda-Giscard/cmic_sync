"""Paramètres modifiables depuis l'interface d'administration (section 6 de la spécification).

Valeurs initiales : variables d'environnement (`Settings`). Dès qu'une section est enregistrée depuis
l'interface, sa version en base fait foi. Les mots de passe sont chiffrés en base (EF-20).
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from sqlalchemy import URL

from cmic_sync.config import Settings
from cmic_sync.domain import TargetType

# Séparateurs du fichier d'import X3 : dans une valeur, ils décaleraient ou ajouteraient des lignes.
_IMPORT_SEPARATORS = re.compile(r"[;|\r\n]")
_EMAIL = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")


def has_import_separator(value: str) -> bool:
    return bool(_IMPORT_SEPARATORS.search(value))


def is_email(value: str) -> bool:
    return bool(_EMAIL.match(value))


class Section(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # Réglages techniques absents de l'interface : toujours lus dans l'environnement, jamais enregistrés.
    env_only: ClassVar[frozenset[str]] = frozenset()


class SourceDbConfig(Section):
    """Base MySQL/MariaDB de l'outil de planification (compte en lecture seule, EF-04)."""

    host: str | None = None
    port: int = Field(default=3306, ge=1, le=65535)
    database: str | None = None
    user: str | None = None
    password: SecretStr | None = None

    @property
    def configured(self) -> bool:
        return bool(self.host and self.database)

    def url(self) -> URL:
        return URL.create(
            "mysql+pymysql",
            username=self.user or None,
            password=self.password.get_secret_value() if self.password else None,
            host=self.host,
            port=self.port,
            database=self.database,
            query={"charset": "utf8mb4"},
        )


class X3Config(Section):
    env_only: ClassVar[frozenset[str]] = frozenset(
        {
            "order_block_publication",
            "block_import_template",
            "block_user",
            "customer_block_publication",
            "order_publication",
            "order_key_field",
            "order_customer_field",
            "customer_publication",
            "customer_key_field",
            "customer_type_field",
            "misc_customer_type_values",
            "not_found_pattern",
            "fake_order_pattern",
        }
    )

    backend: Literal["soap", "fake"] = "fake"
    url: str | None = None
    pool_alias: str | None = None
    lang: str = "FRA"
    user: str | None = None
    password: SecretStr | None = None
    credentials_in_context: bool = False
    timeout_seconds: float = Field(default=30.0, gt=0, le=600)
    # Commandes : import X3 par AOWSIMPORT ; clients : sous-programme dédié, à développer côté X3.
    order_block_publication: str | None = "AOWSIMPORT"
    block_import_template: str = Field(default="ZYSOH", min_length=1)
    block_user: str = Field(default="ADMIN", min_length=1)
    customer_block_publication: str | None = None
    order_publication: str | None = None  # vide : existence des commandes non vérifiée
    order_key_field: str = "SOHNUM"
    order_customer_field: str = "BPCORD"
    customer_publication: str = "BPC"
    customer_key_field: str = "BPCNUM"
    customer_type_field: str = "BPCTYP"
    misc_customer_type_values: str = "2"
    not_found_pattern: str = r"inexistant|n'existe pas|introuvable|does not exist|not found"
    fake_order_pattern: str = r"^(METAL|PFMET)\d{4}BC\d{5}$"

    @field_validator("not_found_pattern", "fake_order_pattern")
    @classmethod
    def _valid_regex(cls, value: str) -> str:
        try:
            re.compile(value)
        except re.error as exc:
            raise ValueError(f"expression régulière invalide ({exc})") from exc
        return value

    @field_validator("block_import_template", "block_user")
    @classmethod
    def _no_import_separator(cls, value: str) -> str:
        if has_import_separator(value):
            raise ValueError("les caractères ; et | sont interdits (séparateurs du fichier d'import X3)")
        return value

    def block_publication(self, target_type: TargetType) -> str | None:
        if target_type is TargetType.ORDER:
            return self.order_block_publication
        return self.customer_block_publication

    @property
    def misc_values(self) -> frozenset[str]:
        return frozenset(v.strip() for v in self.misc_customer_type_values.split(",") if v.strip())


class ProcessingConfig(Section):
    enabled: bool = True  # démarrage / arrêt du traitement depuis l'interface
    interval_seconds: int = Field(default=300, ge=10, le=86400)
    dry_run: bool = True
    delay_days: int = Field(default=15, ge=0, le=3650)
    excluded_statuses: str | None = "Livré"  # séparés par des virgules ; vide : tous les statuts comptent
    block_trigger: Literal["any", "max_threshold"] = "any"
    max_threshold: Decimal | None = Field(default=None, ge=0)
    account_target: Literal["customer", "order"] = "order"
    log_retention_days: int = Field(default=365, ge=1, le=3650)

    @property
    def excluded_status_list(self) -> tuple[str, ...]:
        return tuple(v.strip() for v in (self.excluded_statuses or "").split(",") if v.strip())

    @model_validator(mode="after")
    def _threshold_required(self) -> ProcessingConfig:
        if self.block_trigger == "max_threshold" and self.max_threshold is None:
            raise ValueError("Le seuil maximum est requis avec le déclencheur « seuil maximum ».")
        return self


class SmtpConfig(Section):
    host: str | None = None
    port: int = Field(default=587, ge=1, le=65535)
    security: Literal["none", "starttls", "ssl"] = "starttls"
    user: str | None = None
    password: SecretStr | None = None
    sender: str | None = None
    timeout_seconds: float = Field(default=30.0, gt=0, le=300)

    @field_validator("sender")
    @classmethod
    def _valid_sender(cls, value: str | None) -> str | None:
        if value is not None and not is_email(value):
            raise ValueError("adresse email invalide")
        return value

    @property
    def configured(self) -> bool:
        return bool(self.host and self.sender)


class AlertConfig(Section):
    """Personnes désignées recevant le rapport d'anomalies (EF-15, EF-17)."""

    recipients: list[str] = Field(default_factory=list)
    frequency: Literal["cycle", "hourly", "daily"] = "daily"

    @field_validator("recipients", mode="before")
    @classmethod
    def _split(cls, value: object) -> object:
        if isinstance(value, str):
            value = re.split(r"[\s,;]+", value)
        if isinstance(value, list):
            seen: dict[str, None] = {}
            for item in value:
                address = str(item).strip()
                if address:
                    seen.setdefault(address, None)
            return list(seen)
        return value

    @field_validator("recipients")
    @classmethod
    def _valid_addresses(cls, value: list[str]) -> list[str]:
        invalid = [address for address in value if not is_email(address)]
        if invalid:
            raise ValueError(f"adresse(s) invalide(s) : {', '.join(invalid)}")
        return value


SECTIONS: dict[str, type[Section]] = {
    "source": SourceDbConfig,
    "x3": X3Config,
    "processing": ProcessingConfig,
    "smtp": SmtpConfig,
    "alerts": AlertConfig,
}


class ManagedConfig(BaseModel):
    source: SourceDbConfig = Field(default_factory=SourceDbConfig)
    x3: X3Config = Field(default_factory=X3Config)
    processing: ProcessingConfig = Field(default_factory=ProcessingConfig)
    smtp: SmtpConfig = Field(default_factory=SmtpConfig)
    alerts: AlertConfig = Field(default_factory=AlertConfig)

    @classmethod
    def from_env(cls, s: Settings) -> ManagedConfig:
        """Valeurs par défaut issues des variables d'environnement."""
        return cls(
            x3=X3Config(
                backend=s.x3_backend,
                url=s.x3_url,
                pool_alias=s.x3_pool_alias,
                lang=s.x3_lang,
                user=s.x3_user,
                password=s.x3_password,
                credentials_in_context=s.x3_credentials_in_context,
                timeout_seconds=s.x3_timeout_seconds,
                order_block_publication=s.x3_order_block_publication,
                block_import_template=s.x3_block_import_template,
                block_user=s.x3_block_user,
                customer_block_publication=s.x3_customer_block_publication,
                order_publication=s.x3_order_publication,
                order_key_field=s.x3_order_key_field,
                order_customer_field=s.x3_order_customer_field,
                customer_publication=s.x3_customer_publication,
                customer_key_field=s.x3_customer_key_field,
                customer_type_field=s.x3_customer_type_field,
                misc_customer_type_values=s.x3_misc_customer_type_values,
                not_found_pattern=s.x3_not_found_pattern,
                fake_order_pattern=s.fake_x3_order_pattern,
            ),
            processing=ProcessingConfig(
                interval_seconds=s.sync_interval_seconds,
                dry_run=s.sync_dry_run,
                delay_days=s.block_delay_days,
                excluded_statuses=s.block_excluded_statuses,
                block_trigger=s.block_trigger,
                max_threshold=s.penalty_max_threshold,
                account_target=s.account_customer_block_target,
            ),
        )
