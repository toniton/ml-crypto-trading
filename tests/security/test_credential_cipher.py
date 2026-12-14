import os
from pathlib import Path
import subprocess

from cryptography.fernet import Fernet
import pytest

from src.security.credential_cipher import CredentialCipher


class TestCredentialCipher:
    def test_encrypt_decrypt_roundtrip_with_fernet_key(self) -> None:
        key = Fernet.generate_key().decode("utf-8")
        cipher = CredentialCipher(key)
        assert cipher.is_enabled is True

        encrypted = cipher.encrypt("super-secret-value")
        assert encrypted is not None
        assert encrypted.startswith(CredentialCipher.ENCRYPTED_PREFIX)
        assert encrypted != "super-secret-value"
        assert cipher.decrypt(encrypted) == "super-secret-value"

    def test_encrypt_decrypt_roundtrip_with_passphrase(self) -> None:
        cipher = CredentialCipher("my-arbitrary-passphrase")
        encrypted = cipher.encrypt("pem-body-123")
        assert encrypted is not None
        assert cipher.decrypt(encrypted) == "pem-body-123"

    def test_prevents_double_encryption(self) -> None:
        cipher = CredentialCipher("passphrase-1")
        once = cipher.encrypt("secret")
        twice = cipher.encrypt(once)
        assert once == twice

    def test_plaintext_passthrough_when_key_unset(self) -> None:
        cipher = CredentialCipher(None)
        assert cipher.is_enabled is False
        assert cipher.encrypt("plain-key") == "plain-key"
        assert cipher.decrypt("plain-key") == "plain-key"
        assert cipher.encrypt(None) is None
        assert cipher.decrypt(None) is None

    def test_decrypt_encrypted_without_key_raises(self) -> None:
        writer = CredentialCipher("secret-pass")
        encrypted = writer.encrypt("top-secret")

        reader = CredentialCipher(None)
        with pytest.raises(RuntimeError, match="CREDENTIAL_ENCRYPTION_KEY"):
            reader.decrypt(encrypted)

    def test_decrypt_with_wrong_key_raises(self) -> None:
        writer = CredentialCipher("key-one")
        encrypted = writer.encrypt("top-secret")

        reader = CredentialCipher("key-two")
        with pytest.raises(RuntimeError, match="Failed to decrypt"):
            reader.decrypt(encrypted)

    def test_cloud_entrypoint_requires_credential_encryption_key(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        entrypoint = repo_root / "deploy" / "cloud-entrypoint.sh"
        env = os.environ.copy()
        env.pop("CREDENTIAL_ENCRYPTION_KEY", None)
        env.pop("ALLOW_UNENCRYPTED_CREDENTIALS", None)
        env["TENANT_USER_ID"] = "usr-42"
        env["SKIP_MIGRATIONS"] = "true"

        proc = subprocess.run(
            ["bash", str(entrypoint)],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert proc.returncode == 1
        assert "CREDENTIAL_ENCRYPTION_KEY" in proc.stderr
        assert "usr-42" in proc.stderr

    def test_plaintext_starting_with_prefix_is_encrypted_and_roundtrips(self) -> None:
        cipher = CredentialCipher("passphrase-1")
        tricky_plaintext = "enc:v1:not-a-fernet-token"

        encrypted = cipher.encrypt(tricky_plaintext)
        assert encrypted is not None
        assert encrypted != tricky_plaintext
        assert encrypted.startswith(CredentialCipher.ENCRYPTED_PREFIX)
        assert cipher.decrypt(encrypted) == tricky_plaintext
        assert cipher.encrypt(encrypted) == encrypted
