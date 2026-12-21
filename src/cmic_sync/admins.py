"""Comptes administrateurs de l'interface (EF-19)."""

from __future__ import annotations

from datetime import UTC, datetime
from functools import lru_cache

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from cmic_sync.db.app_models import AdminUser
from cmic_sync.security import hash_password, verify_password

MIN_PASSWORD_LENGTH = 10


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    # Hachage factice : un identifiant inconnu prend le même temps qu'un mauvais mot de passe.
    return hash_password("mot-de-passe-factice")


def admin_count(sessions: sessionmaker[Session]) -> int:
    with sessions() as session:
        return session.scalar(select(func.count()).select_from(AdminUser)) or 0


def upsert_admin(sessions: sessionmaker[Session], username: str, password: str) -> bool:
    """Crée l'administrateur ou change son mot de passe. Retourne True s'il a été créé."""
    username = username.strip()
    if not username:
        raise ValueError("identifiant vide")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"mot de passe trop court ({MIN_PASSWORD_LENGTH} caractères minimum)")
    with sessions.begin() as session:
        admin = session.scalar(select(AdminUser).where(AdminUser.username == username))
        if admin is None:
            session.add(
                AdminUser(
                    username=username, password_hash=hash_password(password), created_at=datetime.now(UTC)
                )
            )
            return True
        admin.password_hash = hash_password(password)
        return False


def change_password(sessions: sessionmaker[Session], username: str, current: str, new: str) -> None:
    if len(new) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"nouveau mot de passe trop court ({MIN_PASSWORD_LENGTH} caractères minimum)")
    with sessions.begin() as session:
        admin = session.scalar(select(AdminUser).where(AdminUser.username == username))
        if admin is None or not verify_password(current, admin.password_hash):
            raise ValueError("mot de passe actuel incorrect")
        admin.password_hash = hash_password(new)


def authenticate(sessions: sessionmaker[Session], username: str, password: str) -> bool:
    with sessions.begin() as session:
        admin = session.scalar(select(AdminUser).where(AdminUser.username == username.strip()))
        if admin is None:
            verify_password(password, _dummy_hash())
            return False
        if not verify_password(password, admin.password_hash):
            return False
        admin.last_login_at = datetime.now(UTC)
        return True
