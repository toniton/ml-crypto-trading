import base64
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import generate_private_key
from pydantic import SecretStr
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from src.configuration.environment_config import (
    AppEnvEnum,
    EnvironmentConfig,
    RevolutXCredentials,
    RobinhoodCredentials,
)
from src.core.interfaces.database_manager import DatabaseManager
from src.database.dao.exchange_credential_dao import ExchangeCredentialDao
from src.database.noop_database_manager import NoopDatabaseManager
from src.database.sqlalchemy_database_manager import SqlAlchemyDatabaseManager
from src.database.sqlalchemy_unit_of_work import SqlAlchemyUnitOfWork
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.exchange.managers.exchange_credential_manager import ExchangeCredentialManager
from src.exchange.managers.rest_manager import RestManager
from src.exchange.managers.websocket_manager import WebSocketManager
from src.security.credential_cipher import CredentialCipher


class _SqliteDbManager(DatabaseManager):
    def __init__(self) -> None:
        self._engine = sa.create_engine("sqlite:///:memory:")
        SqlAlchemyDatabaseManager.BaseTableModel.metadata.create_all(
            self._engine, tables=[ExchangeCredentialDao.__table__]
        )
        self._factory = sessionmaker(bind=self._engine)

    def get_engine(self):
        return self._engine

    def initialize(self) -> None:
        pass

    @contextmanager
    def get_unit_of_work(self):
        uow = SqlAlchemyUnitOfWork(self._factory())
        with uow:
            yield uow


def _generate_ed25519_pem() -> str:
    priv = Ed25519PrivateKey.generate()
    return priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")


class TestExchangeCredentialManager:
    @staticmethod
    def _build_env_config(
            revx_key: str | None = None,
            revx_pem: str | None = None,
            revx_region: str | None = None,
    ) -> EnvironmentConfig:
        return EnvironmentConfig(
            app_env=AppEnvEnum.STAGING,
            database_connection_host="localhost",
            revolut_x=RevolutXCredentials(
                api_key=revx_key,
                secret_key=SecretStr(revx_pem) if revx_pem else None,
                region=revx_region,
            ),
        )

    def test_db_precedence_over_env_fallback_and_hot_reload(self) -> None:
        db = _SqliteDbManager()
        env_pem = _generate_ed25519_pem()
        db_pem = _generate_ed25519_pem()
        env_cfg = self._build_env_config(
            revx_key="env-api-key-1111",
            revx_pem=env_pem,
            revx_region="UK",
        )
        rest_manager = MagicMock()
        ws_manager = MagicMock()
        rest_service = MagicMock()
        ws_service = MagicMock()
        rest_manager.find.return_value = rest_service
        ws_manager.find.return_value = ws_service

        manager = ExchangeCredentialManager(
            db_manager=db,
            environment_config=env_cfg,
            rest_manager=rest_manager,
            websocket_manager=ws_manager,
            cipher=CredentialCipher("test-encryption-key"),
        )

        # Fallback to .env before DB write
        resolved_env = manager.resolve_credentials(ExchangeProvidersEnum.REVOLUT_X)
        assert resolved_env.source == "env"
        assert resolved_env.api_key == "env-api-key-1111"
        assert resolved_env.extra_config == {"region": "UK"}

        # Save to DB overrides .env and triggers hot-reload
        saved_status = manager.save_credential(
            provider="REVOLUT_X",
            api_key="db-api-key-9876",
            secret_key=db_pem,
            extra_config={"region": "EEA", "taker_fee_pct": "0.05"},
        )
        assert saved_status["has_credentials"] is True
        assert saved_status["credential_source"] == "database"
        assert saved_status["masked_api_key"] == "••••••••9876"
        assert saved_status["has_secret_key"] is True
        assert "has_private_key" not in saved_status
        rest_service.reload_credentials.assert_called_once()
        ws_service.reload_credentials.assert_called_once()

        resolved_db = manager.resolve_credentials("REVOLUT_X")
        assert resolved_db.source == "database"
        assert resolved_db.api_key == "db-api-key-9876"
        assert resolved_db.secret_key == db_pem.strip()

        # Deleting DB credential reverts to .env fallback and triggers hot-reload
        assert manager.delete_credential("REVOLUT_X") is True
        assert manager.resolve_credentials("REVOLUT_X").source == "env"
        assert rest_service.reload_credentials.call_count == 2
        assert ws_service.reload_credentials.call_count == 2

    def test_validates_ed25519_private_key_rejects_invalid_and_rsa(self) -> None:
        db = _SqliteDbManager()
        manager = ExchangeCredentialManager(
            db_manager=db,
            environment_config=self._build_env_config(),
            cipher=CredentialCipher(None),
        )

        with pytest.raises(ValueError, match="Invalid private key PEM"):
            manager.save_credential(
                provider="REVOLUT_X",
                api_key="key",
                secret_key="not-a-pem",
            )

        rsa_pem = generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("utf-8")
        with pytest.raises(ValueError, match="must be an Ed25519 key"):
            manager.save_credential(
                provider="REVOLUT_X",
                api_key="key",
                secret_key=rsa_pem,
            )

    def test_test_connection_success_and_sanitized_error(self) -> None:
        db = _SqliteDbManager()
        pem = _generate_ed25519_pem()
        manager = ExchangeCredentialManager(
            db_manager=db,
            environment_config=self._build_env_config(),
            cipher=CredentialCipher(None),
        )
        manager.save_credential(
            provider="REVOLUT_X",
            api_key="secret-revx-api-key",
            secret_key=pem,
        )

        with patch(
                "src.exchange.managers.exchange_credential_manager.RequestHelper.execute_request",
                return_value=[],
        ) as mock_exec:
            ok_res = manager.test_connection("REVOLUT_X")
            assert ok_res["status"] == "connected"
            assert "latency_ms" in ok_res
            sent_request = mock_exec.call_args[0][0]
            headers_lower = {k.lower(): v for k, v in sent_request.header_items()}
            assert sent_request.full_url.endswith("/1.0/balances")
            assert headers_lower["x-revx-api-key"] == "secret-revx-api-key"
            assert "x-revx-signature" in headers_lower

            mock_exec.side_effect = RuntimeError(
                "Auth failed for secret-revx-api-key"
            )
            err_res = manager.test_connection("REVOLUT_X")
            assert err_res["status"] == "error"
            assert "secret-revx-api-key" not in err_res["message"]
            assert "[REDACTED]" in err_res["message"]

    def test_resolve_credentials_fails_closed_on_db_error_instead_of_env_fallback(
            self,
    ) -> None:
        env_pem = _generate_ed25519_pem()
        env_cfg = self._build_env_config(
            revx_key="env-api-key-1111",
            revx_pem=env_pem,
            revx_region="UK",
        )
        failing_db = MagicMock(spec=DatabaseManager)
        failing_db.get_unit_of_work.side_effect = RuntimeError("DB connection refused")

        manager = ExchangeCredentialManager(
            db_manager=failing_db,
            environment_config=env_cfg,
            cipher=CredentialCipher("test-encryption-key"),
        )

        with pytest.raises(RuntimeError, match="DB connection refused"):
            manager.resolve_credentials("REVOLUT_X")

    def test_resolve_credentials_fails_closed_on_decryption_error(self) -> None:
        db = _SqliteDbManager()
        env_pem = _generate_ed25519_pem()
        db_pem = _generate_ed25519_pem()
        env_cfg = self._build_env_config(
            revx_key="env-api-key-1111",
            revx_pem=env_pem,
            revx_region="UK",
        )
        writer_manager = ExchangeCredentialManager(
            db_manager=db,
            environment_config=env_cfg,
            cipher=CredentialCipher("primary-encryption-key"),
        )
        writer_manager.save_credential(
            provider="REVOLUT_X",
            api_key="db-api-key-9876",
            secret_key=db_pem,
        )

        reader_manager = ExchangeCredentialManager(
            db_manager=db,
            environment_config=env_cfg,
            cipher=CredentialCipher("wrong-encryption-key"),
        )
        with pytest.raises(RuntimeError, match="Failed to decrypt stored credential"):
            reader_manager.resolve_credentials("REVOLUT_X")

    def test_list_providers_status_propagates_db_error(self) -> None:
        env_pem = _generate_ed25519_pem()
        env_cfg = self._build_env_config(
            revx_key="env-api-key-1111",
            revx_pem=env_pem,
        )
        failing_db = MagicMock(spec=DatabaseManager)
        failing_db.get_unit_of_work.side_effect = RuntimeError("DB timeout")

        manager = ExchangeCredentialManager(
            db_manager=failing_db,
            environment_config=env_cfg,
            cipher=CredentialCipher("test-encryption-key"),
        )

        with pytest.raises(RuntimeError, match="DB timeout"):
            manager.list_providers_status()

    def test_noop_database_manager_falls_back_to_env(self) -> None:
        env_pem = _generate_ed25519_pem()
        env_cfg = self._build_env_config(
            revx_key="env-api-key-1111",
            revx_pem=env_pem,
            revx_region="EEA",
        )
        manager = ExchangeCredentialManager(
            db_manager=NoopDatabaseManager(),
            environment_config=env_cfg,
            cipher=CredentialCipher("test-encryption-key"),
        )

        resolved = manager.resolve_credentials("REVOLUT_X")
        assert resolved.source == "env"
        assert resolved.api_key == "env-api-key-1111"
        statuses = {item["provider"]: item for item in manager.list_providers_status()}
        assert statuses["REVOLUT_X"]["credential_source"] == "env"

    def test_default_cipher_loads_env_key_without_unrelated_config_fields(
            self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("APP_ENV", raising=False)
        monkeypatch.delenv("DATABASE_CONNECTION_HOST", raising=False)
        monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", "standalone-secret-key")

        manager = ExchangeCredentialManager(
            db_manager=NoopDatabaseManager(),
            environment_config=None,
        )
        assert manager._cipher.is_enabled is True

    def test_reload_and_apply_match_lowercase_registered_services(self) -> None:
        db = _SqliteDbManager()
        env_cfg = self._build_env_config()
        rest_manager = RestManager()
        ws_manager = WebSocketManager()

        rest_service = MagicMock()
        rest_service.get_provider_name.return_value = "crypto_dot_com"
        ws_service = MagicMock()
        ws_service.get_provider_name.return_value = "crypto_dot_com"
        rest_manager.register_service(rest_service)
        ws_manager.register_service(ws_service)

        manager = ExchangeCredentialManager(
            db_manager=db,
            environment_config=env_cfg,
            rest_manager=rest_manager,
            websocket_manager=ws_manager,
            cipher=CredentialCipher("test-encryption-key"),
        )

        manager.save_credential(
            provider="CRYPTO_DOT_COM",
            api_key="cdc-api-key",
            secret_key="cdc-secret-key",
        )
        assert rest_service.reload_credentials.call_count == 1
        assert ws_service.reload_credentials.call_count == 1

        manager.apply_database_credentials()
        assert rest_service.reload_credentials.call_count == 2
        assert ws_service.reload_credentials.call_count == 2

        assert manager.delete_credential("CRYPTO_DOT_COM") is True
        assert rest_service.reload_credentials.call_count == 3
        assert ws_service.reload_credentials.call_count == 3

    def test_save_credential_rejects_non_finite_and_invalid_fee_overrides(
            self,
    ) -> None:
        db = _SqliteDbManager()
        manager = ExchangeCredentialManager(
            db_manager=db,
            environment_config=self._build_env_config(),
            cipher=CredentialCipher("test-encryption-key"),
        )
        for invalid_fee in ("nan", "inf", "-inf", "Infinity", True, "-0.01", "abc"):
            with pytest.raises(ValueError):
                manager.save_credential(
                    provider="REVOLUT_X",
                    api_key="revx-key",
                    secret_key=_generate_ed25519_pem(),
                    extra_config={"maker_fee_pct": invalid_fee},
                )

    def test_robinhood_crypto_env_fallback_base64_and_connection_test(self) -> None:
        db = _SqliteDbManager()
        priv = Ed25519PrivateKey.generate()
        seed_b64 = base64.b64encode(
            priv.private_bytes(
                serialization.Encoding.Raw,
                serialization.PrivateFormat.Raw,
                serialization.NoEncryption(),
            )
        ).decode("ascii")
        env_cfg = EnvironmentConfig(
            app_env=AppEnvEnum.STAGING,
            database_connection_host="localhost",
            robinhood_crypto=RobinhoodCredentials(
                api_key="rh-env-key-1234",
                secret_key=SecretStr(seed_b64),
                api_version="v1",
                candle_source_exchange="coinbase",
            ),
        )
        manager = ExchangeCredentialManager(
            db_manager=db,
            environment_config=env_cfg,
            cipher=CredentialCipher("test-encryption-key"),
        )

        resolved_env = manager.resolve_credentials(
            ExchangeProvidersEnum.ROBINHOOD_CRYPTO
        )
        assert resolved_env.source == "env"
        assert resolved_env.api_key == "rh-env-key-1234"
        assert resolved_env.secret_key == seed_b64
        assert resolved_env.extra_config == {
            "api_version": "v1",
            "candle_source_exchange": "coinbase",
        }

        saved = manager.save_credential(
            provider="ROBINHOOD_CRYPTO",
            api_key="rh-db-key-5678",
            secret_key=seed_b64,
            extra_config={"api_version": "v2", "candle_source_exchange": "kraken"},
        )
        assert saved["has_credentials"] is True
        assert saved["credential_source"] == "database"
        assert saved["masked_api_key"] == "••••••••5678"

        resolved_db = manager.resolve_credentials("ROBINHOOD_CRYPTO")
        assert resolved_db.secret_key == seed_b64

        with patch(
                "src.exchange.managers.exchange_credential_manager."
                "RequestHelper.execute_request",
                return_value={"results": []},
        ) as mock_exec:
            res = manager.test_connection("ROBINHOOD_CRYPTO")
            assert res["status"] == "connected"
            sent_request = mock_exec.call_args[0][0]
            headers_lower = {k.lower(): v for k, v in sent_request.header_items()}
            assert sent_request.full_url.endswith("/api/v2/crypto/trading/accounts/")
            assert headers_lower["x-api-key"] == "rh-db-key-5678"
            assert "x-signature" in headers_lower
            assert "x-timestamp" in headers_lower
