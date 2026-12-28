"""Lecture / écriture des paramètres saisis dans l'interface et de l'état interne du service."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from cmic_sync.config import Settings
from cmic_sync.db.app_models import AppSetting
from cmic_sync.managed_config import SECTIONS, ManagedConfig, Section
from cmic_sync.security import SecretCipher, SecretKeyError
from cmic_sync.sync.store import new_event

ENCRYPTED_PREFIX = "enc:"
STATE_LAST_CYCLE = "state.last_cycle"
STATE_LAST_ALERT = "state.last_alert_sent_at"
STATE_LAST_PURGE = "state.last_purge_at"


def _now() -> datetime:
    return datetime.now(UTC)


class ConfigStore:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        env: Settings,
        cipher: SecretCipher | None,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self._sessions = sessions
        self._env = env
        self._cipher = cipher
        self._clock = clock

    # --- Paramètres ---

    def load(self) -> ManagedConfig:
        """Variables d'environnement, remplacées section par section par ce qui est enregistré."""
        config = ManagedConfig.from_env(self._env)
        with self._sessions() as session:
            rows = session.scalars(select(AppSetting).where(AppSetting.name.in_(list(SECTIONS))))
            stored = {row.name: row.value for row in rows}
        updates = {}
        for name, model in SECTIONS.items():
            if name in stored:
                env_only = {field: getattr(getattr(config, name), field) for field in model.env_only}
                updates[name] = model.model_validate(self._decode(json.loads(stored[name])) | env_only)
        return config.model_copy(update=updates)

    def saved_info(self, name: str) -> tuple[datetime, str | None] | None:
        """Date et auteur du dernier enregistrement d'une section ; None si jamais enregistrée."""
        with self._sessions() as session:
            row = session.get(AppSetting, name)
            return (row.updated_at, row.updated_by) if row else None

    def save_section(
        self,
        name: str,
        section: Section,
        *,
        updated_by: str,
        message: str | None = None,
        event_type: str = "CONFIG",
    ) -> None:
        if name not in SECTIONS or not isinstance(section, SECTIONS[name]):
            raise ValueError(f"section inconnue : {name}")
        value = json.dumps(self._encode(section), ensure_ascii=False)
        with self._sessions.begin() as session:
            self._upsert(session, name, value, updated_by)
            session.add(
                new_event(
                    self._clock(),
                    event_type,
                    message or f"Paramètres « {name} » modifiés par {updated_by}",
                    details={"section": name, "by": updated_by},
                )
            )

    # --- État interne (dernier cycle, dernier email, dernière purge) ---

    def get_state(self, name: str) -> dict[str, Any] | None:
        with self._sessions() as session:
            row = session.get(AppSetting, name)
            return json.loads(row.value) if row else None

    def set_state(self, name: str, value: dict[str, Any]) -> None:
        with self._sessions.begin() as session:
            self._upsert(session, name, json.dumps(value, ensure_ascii=False, default=str), "service")

    # --- Interne ---

    def _upsert(self, session: Session, name: str, value: str, updated_by: str) -> None:
        row = session.get(AppSetting, name)
        if row is None:
            session.add(AppSetting(name=name, value=value, updated_at=self._clock(), updated_by=updated_by))
        else:
            row.value = value
            row.updated_at = self._clock()
            row.updated_by = updated_by

    def _encode(self, section: Section) -> dict[str, Any]:
        data = section.model_dump(mode="json", exclude=set(section.env_only))
        for field_name in data:
            value = getattr(section, field_name)
            if isinstance(value, SecretStr):
                if self._cipher is None:
                    raise SecretKeyError("SECRET_KEY est requise pour enregistrer un mot de passe")
                data[field_name] = ENCRYPTED_PREFIX + self._cipher.encrypt(value.get_secret_value())
        return data

    def _decode(self, data: dict[str, Any]) -> dict[str, Any]:
        out = dict(data)
        for key, value in data.items():
            if isinstance(value, str) and value.startswith(ENCRYPTED_PREFIX):
                if self._cipher is None:
                    raise SecretKeyError("SECRET_KEY est requise pour lire les mots de passe enregistrés")
                out[key] = self._cipher.decrypt(value.removeprefix(ENCRYPTED_PREFIX))
        return out
