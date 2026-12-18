import logging
import unittest

from src.exchange.clients.cryptodotcom.handlers.auths.cryptodotcom_auth_handler import (
    CryptoDotComAuthHandler,
)


class TestCryptoDotComAuthHandler(unittest.TestCase):
    def test_sanitize_payload_redacts_nested_secrets_without_mutation(self):
        payload = {
            "id": 1,
            "method": "public/auth",
            "code": 40103,
            "message": "Illegal IP",
            "original": '{"api_key":"secret-api-key","sig":"secret-sig"}',
            "nested": [{"api_key": "k1", "sig": "s1", "other": "ok"}],
        }

        sanitized = CryptoDotComAuthHandler.sanitize_payload(payload)

        self.assertEqual(sanitized["original"], "[REDACTED]")
        self.assertEqual(sanitized["nested"][0]["api_key"], "[REDACTED]")
        self.assertEqual(sanitized["nested"][0]["sig"], "[REDACTED]")
        self.assertEqual(sanitized["nested"][0]["other"], "ok")
        self.assertEqual(
            payload["original"],
            '{"api_key":"secret-api-key","sig":"secret-sig"}',
        )

    def test_handle_auth_response_redacts_secrets_from_error_logs(self):
        handler = CryptoDotComAuthHandler(api_key="my-api-key", secret_key="my-secret")
        response = {
            "id": 1,
            "method": "public/auth",
            "code": 40103,
            "message": "Illegal IP",
            "original": (
                '{"id": 1, "method": "public/auth", '
                '"api_key": "my-api-key", "sig": "deadbeef1234", "nonce": 123}'
            ),
        }

        with self.assertLogs(handler.app_logger.name, level=logging.ERROR) as logs:
            code = handler.handle_auth_response(response)

        self.assertEqual(code, 40103)
        joined = "\n".join(logs.output)
        self.assertIn("40103", joined)
        self.assertIn("Illegal IP", joined)
        self.assertIn("[REDACTED]", joined)
        self.assertNotIn("my-api-key", joined)
        self.assertNotIn("deadbeef1234", joined)
