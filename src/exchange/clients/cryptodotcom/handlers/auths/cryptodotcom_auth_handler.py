from __future__ import annotations

import hashlib
import hmac
import time
from typing import Optional

from pydantic import SecretStr

from src.configuration.exchanges_config import ExchangesConfig
from src.core.interfaces.auth_handler import AuthHandler
from src.logging.application_logging_mixin import ApplicationLoggingMixin


class CryptoDotComAuthHandler(ApplicationLoggingMixin, AuthHandler):
    _SENSITIVE_KEYS: frozenset[str] = frozenset({
        "original",
        "api_key",
        "sig",
        "secret",
        "secret_key",
    })

    def __init__(
            self,
            api_key: Optional[str] = None,
            secret_key: Optional[str | SecretStr] = None,
    ) -> None:
        self._api_key = api_key
        self._secret_key = secret_key

    @classmethod
    def sanitize_payload(cls, payload: object) -> object:
        """Return a recursive copy of payload with sensitive credential fields redacted."""
        if isinstance(payload, dict):
            sanitized: dict[object, object] = {}
            for key, value in payload.items():
                if isinstance(key, str) and key.lower() in cls._SENSITIVE_KEYS:
                    sanitized[key] = "[REDACTED]"
                else:
                    sanitized[key] = cls.sanitize_payload(value)
            return sanitized
        if isinstance(payload, list):
            return [cls.sanitize_payload(item) for item in payload]
        return payload

    @classmethod
    def from_config(cls) -> CryptoDotComAuthHandler:
        """Create an auth handler backed by configured ExchangesConfig credentials."""
        config = ExchangesConfig()
        return cls(
            api_key=config.crypto_dot_com.api_key,
            secret_key=config.crypto_dot_com.secret_key,
        )

    def is_auth_response(self, message: dict) -> bool:
        return "method" in message and message["method"] == "public/auth"

    def get_auth_request(self) -> Optional[dict]:
        if not self._api_key or not self._secret_key:
            self.app_logger.warning(
                "Crypto.com WebSocket credentials are not configured; skipping auth request."
            )
            return None
        nonce = int(time.time() * 1000)
        auth_str = f"public/auth1{self._api_key}{nonce}"
        if isinstance(self._secret_key, SecretStr):
            raw_secret = self._secret_key.get_secret_value()
        else:
            raw_secret = str(self._secret_key or "")
        signature = hmac.new(
            bytes(raw_secret, "utf-8"),
            msg=bytes(auth_str, "utf-8"),
            digestmod=hashlib.sha256,
        ).hexdigest()

        return {
            "id": 1,
            "method": "public/auth",
            "api_key": self._api_key,
            "sig": signature,
            "nonce": nonce
        }

    def handle_auth_response(self, message: dict) -> int:
        code = message["code"] if "code" in message else 0
        if code == 0:
            self.app_logger.info("Crypto.com WebSocket private connection authenticated successfully.")
        else:
            self.app_logger.error(
                "Crypto.com WebSocket authentication failed: %s",
                self.sanitize_payload(message),
            )
        return code
