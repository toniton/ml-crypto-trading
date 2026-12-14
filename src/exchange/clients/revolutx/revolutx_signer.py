from __future__ import annotations

import base64
from dataclasses import dataclass
import time
from typing import Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


@dataclass(frozen=True)
class RevolutXSigningPayload:
    """Canonical HTTP request components signed for Revolut X authentication."""

    method: str
    request_path: str
    query_string: str = ""
    body: str = ""
    timestamp_ms: Optional[int] = None


class RevolutXSigner:
    """Constructs Ed25519 authentication headers for Revolut X REST requests."""

    @staticmethod
    def load_ed25519_key(secret_key_pem: str) -> Ed25519PrivateKey:
        """Parse and validate an unencrypted Ed25519 PEM private key."""
        normalized = secret_key_pem.strip().replace("\\n", "\n")
        if not normalized:
            raise ValueError("Revolut X Ed25519 secret key cannot be empty.")
        loaded = serialization.load_pem_private_key(
            normalized.encode("utf-8"),
            password=None,
        )
        if not isinstance(loaded, Ed25519PrivateKey):
            raise ValueError("Revolut X secret key must be an Ed25519 private key.")
        return loaded

    @classmethod
    def sign_headers(
            cls,
            api_key: str,
            secret_key_pem: str,
            payload: RevolutXSigningPayload,
    ) -> dict[str, str]:
        """Return signed X-Revx-* authentication headers for the request."""
        if not api_key or not secret_key_pem:
            raise ValueError("Revolut X api_key and secret_key are required.")
        private_key = cls.load_ed25519_key(secret_key_pem)
        timestamp = str(
            payload.timestamp_ms
            if payload.timestamp_ms is not None
            else int(time.time() * 1000)
        )
        method_upper = payload.method.upper()
        message = (
            f"{timestamp}{method_upper}{payload.request_path}"
            f"{payload.query_string}{payload.body}"
        )
        raw_sig = private_key.sign(message.encode("utf-8"))
        signature = base64.b64encode(raw_sig).decode("ascii")

        headers: dict[str, str] = {
            "X-Revx-API-Key": api_key,
            "X-Revx-Timestamp": timestamp,
            "X-Revx-Signature": signature,
        }
        if method_upper in ("POST", "PUT"):
            headers["Content-Type"] = "application/json"
        return headers
