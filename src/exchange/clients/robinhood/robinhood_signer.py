from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import time
from typing import Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


@dataclass(frozen=True)
class RobinhoodSigningPayload:
    """Canonical HTTP request components signed for Robinhood Crypto auth."""

    method: str
    request_path: str
    body: str = ""
    timestamp_sec: Optional[int] = None


class RobinhoodSigner:
    """Constructs Ed25519 authentication headers for Robinhood Crypto REST requests."""

    RAW_SEED_BYTES = 32
    KEYPAIR_BYTES = 64

    @classmethod
    def load_ed25519_key(cls, secret_key: str) -> Ed25519PrivateKey:
        """Parse an Ed25519 private key from PKCS#8 PEM or Base64 raw seed."""
        cleaned = secret_key.strip().replace("\\n", "\n")
        if not cleaned:
            raise ValueError("Robinhood Crypto Ed25519 secret key cannot be empty.")

        if cleaned.startswith("-----BEGIN"):
            try:
                loaded = serialization.load_pem_private_key(
                    cleaned.encode("utf-8"),
                    password=None,
                )
            except Exception as exc:
                raise ValueError(
                    "Invalid Ed25519 PEM private key. Provide an unencrypted "
                    "Ed25519 PEM key or a Base64-encoded 32-byte seed."
                ) from exc
            if not isinstance(loaded, Ed25519PrivateKey):
                raise ValueError("Robinhood Crypto secret key must be an Ed25519 key.")
            return loaded

        compact_b64 = "".join(cleaned.split())
        try:
            raw_bytes = base64.b64decode(compact_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(
                "Invalid Ed25519 secret key format. Provide a Base64-encoded "
                "32-byte seed or an unencrypted Ed25519 PEM private key."
            ) from exc

        if len(raw_bytes) == cls.KEYPAIR_BYTES:
            raw_bytes = raw_bytes[: cls.RAW_SEED_BYTES]
        if len(raw_bytes) != cls.RAW_SEED_BYTES:
            raise ValueError(
                "Invalid Ed25519 Base64 seed length. Expected 32 bytes "
                f"(or 64-byte keypair), got {len(raw_bytes)} bytes."
            )
        return Ed25519PrivateKey.from_private_bytes(raw_bytes)

    @classmethod
    def sign_headers(
            cls,
            api_key: str,
            secret_key: str,
            payload: RobinhoodSigningPayload,
    ) -> dict[str, str]:
        """Return signed x-api-key, x-timestamp, and x-signature headers."""
        if not api_key or not secret_key:
            raise ValueError("Robinhood Crypto api_key and secret_key are required.")
        private_key = cls.load_ed25519_key(secret_key)
        timestamp = str(
            payload.timestamp_sec
            if payload.timestamp_sec is not None
            else int(time.time())
        )
        method_upper = payload.method.upper()
        message = (
            f"{api_key}{timestamp}{payload.request_path}{method_upper}{payload.body}"
        )
        raw_sig = private_key.sign(message.encode("utf-8"))
        signature = base64.b64encode(raw_sig).decode("ascii")

        headers: dict[str, str] = {
            "x-api-key": api_key,
            "x-timestamp": timestamp,
            "x-signature": signature,
        }
        if method_upper in ("POST", "PUT"):
            headers["Content-Type"] = "application/json; charset=utf-8"
        return headers
