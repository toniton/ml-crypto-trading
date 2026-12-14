from __future__ import annotations

import base64
import hashlib
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from src.logging.application_logging_mixin import ApplicationLoggingMixin


class CredentialCipher(ApplicationLoggingMixin):
    """Encrypts and decrypts stored exchange secrets using Fernet symmetric keys."""

    ENCRYPTED_PREFIX = "enc:v1:"

    def __init__(self, encryption_key: Optional[str] = None) -> None:
        self._fernet: Optional[Fernet] = None
        cleaned = encryption_key.strip() if encryption_key else ""
        if not cleaned:
            self.app_logger.warning(
                "CREDENTIAL_ENCRYPTION_KEY is not set; exchange credentials will be "
                "stored without application-layer encryption."
            )
            return
        self._fernet = self._build_fernet(cleaned)

    @property
    def is_enabled(self) -> bool:
        """Return True when symmetric encryption is active."""
        return self._fernet is not None

    @staticmethod
    def _build_fernet(raw_key: str) -> Fernet:
        try:
            return Fernet(raw_key.encode("utf-8"))
        except (ValueError, TypeError):
            derived = base64.urlsafe_b64encode(
                hashlib.sha256(raw_key.encode("utf-8")).digest()
            )
            return Fernet(derived)

    def _is_valid_ciphertext(self, value: str) -> bool:
        if self._fernet is None or not value.startswith(self.ENCRYPTED_PREFIX):
            return False
        token = value[len(self.ENCRYPTED_PREFIX):]
        try:
            self._fernet.decrypt(token.encode("utf-8"))
            return True
        except InvalidToken:
            return False

    def encrypt(self, value: Optional[str]) -> Optional[str]:
        """Encrypt a plaintext string when cipher is enabled."""
        if value is None or value == "" or self._fernet is None:
            return value
        if self._is_valid_ciphertext(value):
            return value
        token = self._fernet.encrypt(value.encode("utf-8")).decode("utf-8")
        return f"{self.ENCRYPTED_PREFIX}{token}"

    def decrypt(self, value: Optional[str]) -> Optional[str]:
        """Decrypt an encrypted string or return legacy plaintext untouched."""
        if not isinstance(value, str) or not value.startswith(self.ENCRYPTED_PREFIX):
            return value
        if self._fernet is None:
            raise RuntimeError(
                "Encrypted credential found in database, but "
                "CREDENTIAL_ENCRYPTION_KEY is not configured."
            )
        token = value[len(self.ENCRYPTED_PREFIX):]
        try:
            return self._fernet.decrypt(token.encode("utf-8")).decode("utf-8")
        except InvalidToken as exc:
            raise RuntimeError(
                "Failed to decrypt stored credential; verify CREDENTIAL_ENCRYPTION_KEY."
            ) from exc
