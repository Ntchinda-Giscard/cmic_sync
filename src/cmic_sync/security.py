"""Hachage des mots de passe administrateur et chiffrement des secrets stockés (EF-19, EF-20)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

from cryptography.fernet import Fernet, InvalidToken

from cmic_sync.config import Settings

_N, _R, _P = 2**14, 8, 1


class SecretKeyError(Exception):
    """SECRET_KEY absente, invalide, ou différente de celle qui a chiffré les données."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, n, r, p, salt, digest = stored.split("$")
        if algorithm != "scrypt":
            return False
        expected = _unb64(digest)
        candidate = hashlib.scrypt(
            password.encode(), salt=_unb64(salt), n=int(n), r=int(r), p=int(p), dklen=len(expected)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate, expected)


class SecretCipher:
    def __init__(self, key: str) -> None:
        try:
            self._fernet = Fernet(key.encode())
        except (ValueError, TypeError) as exc:
            raise SecretKeyError("SECRET_KEY invalide : en générer une avec `cmic-sync gen-secret`") from exc

    def encrypt(self, plain: str) -> str:
        return self._fernet.encrypt(plain.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except InvalidToken as exc:
            raise SecretKeyError(
                "Impossible de déchiffrer un mot de passe enregistré : SECRET_KEY a-t-elle changé ?"
            ) from exc


def generate_secret_key() -> str:
    return Fernet.generate_key().decode()


def cipher_from_settings(settings: Settings) -> SecretCipher | None:
    if settings.secret_key is None:
        return None
    return SecretCipher(settings.secret_key.get_secret_value())
