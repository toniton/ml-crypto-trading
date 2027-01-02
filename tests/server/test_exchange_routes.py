from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.interfaces.candle import Candle
from src.agent import AgentGateway
from src.configuration.environment_config import AppEnvEnum, EnvironmentConfig
from src.configuration.llm_config import (
    LlmConfig,
    LlmModelConfig,
    LlmPricingConfig,
    LlmProvider,
)
from src.core.interfaces.database_manager import DatabaseManager
from src.database.dao.exchange_credential_dao import ExchangeCredentialDao
from src.database.sqlalchemy_database_manager import SqlAlchemyDatabaseManager
from src.database.sqlalchemy_unit_of_work import SqlAlchemyUnitOfWork
from src.events.message_event_bus import MessageEventBus
from src.exchange.managers.exchange_credential_manager import ExchangeCredentialManager
from src.llm.llm_runtime_manager import LlmRuntimeManager
from src.recorder.market_data_store import MarketDataStore
from src.retention.manager import RetentionManager
from src.security.credential_cipher import CredentialCipher
from src.server.app import ChatApp
from src.server.routes.exchange_routes import create_exchange_router
from src.vcs.application.service import VCSService
from tests.unit.agent.fakes import FakeLlmAdapter
from tests.unit.api_server.helpers import make_db_manager, make_test_trading_proxy


class _RoutesTestDbManager(DatabaseManager):
    def __init__(self) -> None:
        self._engine = sa.create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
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


def _ed25519_pem() -> str:
    priv = Ed25519PrivateKey.generate()
    return priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")


class TestExchangeRoutes:
    @staticmethod
    def _build_client() -> TestClient:
        env_cfg = EnvironmentConfig(
            app_env=AppEnvEnum.STAGING,
            database_connection_host="localhost",
        )
        manager = ExchangeCredentialManager(
            db_manager=_RoutesTestDbManager(),
            environment_config=env_cfg,
            cipher=CredentialCipher("route-test-key"),
        )
        app = FastAPI()
        app.include_router(create_exchange_router(manager))
        return TestClient(app)

    def test_exchange_credential_crud_never_leaks_raw_secrets(self) -> None:
        client = self._build_client()
        pem = _ed25519_pem()

        list_resp = client.get("/api/v1/exchanges")
        assert list_resp.status_code == 200
        providers = {item["provider"]: item for item in list_resp.json()["exchanges"]}
        assert "REVOLUT_X" in providers
        assert providers["REVOLUT_X"]["auth_type"] == "ed25519"
        assert providers["REVOLUT_X"]["market_type"] == "crypto"
        assert providers["REVOLUT_X"]["has_credentials"] is False
        assert "ALPACA" in providers
        assert providers["ALPACA"]["market_type"] == "tradfi"
        assert providers["ALPACA"]["supports_trading_mode"] is True
        assert providers["ALPACA"]["supports_data_feed"] is True

        save_resp = client.post(
            "/api/v1/exchanges/credentials",
            json={
                "provider": "REVOLUT_X",
                "api_key": "revx-secret-api-key-4321",
                "secret_key": pem,
                "extra_config": {"region": "EEA"},
            },
        )
        assert save_resp.status_code == 200
        body = save_resp.json()
        assert body["status"] == "saved"
        assert body["exchange"]["has_credentials"] is True
        assert body["exchange"]["has_secret_key"] is True
        assert "has_private_key" not in body["exchange"]
        assert body["exchange"]["masked_api_key"] == "••••••••4321"
        assert "revx-secret-api-key-4321" not in save_resp.text
        assert "BEGIN PRIVATE KEY" not in save_resp.text

        del_resp = client.delete("/api/v1/exchanges/credentials/REVOLUT_X")
        assert del_resp.status_code == 200
        assert del_resp.json()["deleted"] is True

    def test_invalid_pem_returns_400(self) -> None:
        client = self._build_client()
        resp = client.post(
            "/api/v1/exchanges/credentials",
            json={
                "provider": "REVOLUT_X",
                "api_key": "abc",
                "secret_key": "invalid-pem",
            },
        )
        assert resp.status_code == 400

    def test_list_and_delete_return_500_on_db_error(self) -> None:
        env_cfg = EnvironmentConfig(
            app_env=AppEnvEnum.STAGING,
            database_connection_host="localhost",
        )
        failing_db = MagicMock(spec=DatabaseManager)
        failing_db.get_unit_of_work.side_effect = RuntimeError("DB offline")
        manager = ExchangeCredentialManager(
            db_manager=failing_db,
            environment_config=env_cfg,
            cipher=CredentialCipher("route-test-key"),
        )
        app = FastAPI()
        app.include_router(create_exchange_router(manager))
        client = TestClient(app)

        list_resp = client.get("/api/v1/exchanges")
        assert list_resp.status_code == 500
        assert "DB offline" not in list_resp.text

        del_resp = client.delete("/api/v1/exchanges/credentials/REVOLUT_X")
        assert del_resp.status_code == 500
        assert "DB offline" not in del_resp.text

    def test_save_and_test_connection_do_not_expose_raw_exception_details(self) -> None:
        manager = MagicMock(spec=ExchangeCredentialManager)
        manager.save_credential.side_effect = RuntimeError("SECRET_SQL_OR_TOKEN_LEAK")
        manager.test_connection.side_effect = RuntimeError("SECRET_SQL_OR_TOKEN_LEAK")
        app = FastAPI()
        app.include_router(create_exchange_router(manager))
        client = TestClient(app)

        save_resp = client.post(
            "/api/v1/exchanges/credentials",
            json={
                "provider": "REVOLUT_X",
                "api_key": "k",
                "secret_key": "s",
            },
        )
        assert save_resp.status_code == 500
        assert save_resp.json()["detail"] == "Failed to save credentials for 'REVOLUT_X'."
        assert "SECRET_SQL_OR_TOKEN_LEAK" not in save_resp.text

        test_resp = client.post(
            "/api/v1/exchanges/test-connection",
            json={"provider": "REVOLUT_X"},
        )
        assert test_resp.status_code == 500
        assert test_resp.json()["detail"] == "Connection test failed for 'REVOLUT_X'."
        assert "SECRET_SQL_OR_TOKEN_LEAK" not in test_resp.text

    def test_validate_instrument_endpoint_handles_verified_and_errors(self) -> None:
        manager = MagicMock(spec=ExchangeCredentialManager)
        manager.validate_instrument.side_effect = [
            {
                "provider": "REVOLUT_X",
                "symbol": "BTC_USD",
                "status": "verified",
                "source": "exchange_api",
                "message": "BTC_USD verified on Revolut X.",
                "instrument": {
                    "exchange": "REVOLUT_X",
                    "symbol": "BTC_USD",
                    "min_quantity": "0.0001",
                    "quantity_precision": 4,
                    "quantity_step": "0.0001",
                    "price_precision": 2,
                    "min_price": "0.01",
                    "min_notional": "1.00",
                },
            },
            ValueError("Unknown exchange provider 'UNKNOWN'."),
            RuntimeError("SECRET_INTERNAL_TRACE"),
        ]
        app = FastAPI()
        app.include_router(create_exchange_router(manager))
        client = TestClient(app)

        ok_resp = client.get("/api/v1/exchanges/REVOLUT_X/instruments/BTC_USD")
        assert ok_resp.status_code == 200
        assert ok_resp.json()["status"] == "verified"
        assert ok_resp.json()["instrument"]["min_quantity"] == "0.0001"

        bad_resp = client.get("/api/v1/exchanges/UNKNOWN/instruments/BTC_USD")
        assert bad_resp.status_code == 400

        err_resp = client.get("/api/v1/exchanges/REVOLUT_X/instruments/ETH_USD")
        assert err_resp.status_code == 500
        assert "SECRET_INTERNAL_TRACE" not in err_resp.text

    def test_chat_app_wires_resolved_credential_manager_to_alpaca_paths(
            self, tmp_path
    ) -> None:
        db_mgr = make_db_manager(str(tmp_path / "chat_app_cred.db"))
        llm_config = LlmConfig.model_construct(
            models=[
                LlmModelConfig(
                    id="local-test",
                    name="Local Test",
                    provider=LlmProvider.OLLAMA,
                    model_name="llama3.2",
                    default=True,
                    pricing=LlmPricingConfig(
                        input_cost_per_1m="0",
                        output_cost_per_1m="0",
                        currency="USD",
                        pricing_version="2026-04-01",
                    ),
                )
            ]
        )
        llm_manager = LlmRuntimeManager(llm_config=llm_config, db_manager=db_mgr)
        vcs = VCSService(db_mgr)
        agent = AgentGateway(FakeLlmAdapter(["ok"]), vcs=vcs)
        app = ChatApp.create(
            trading_proxy=make_test_trading_proxy(
                market_data_store=MarketDataStore(db_mgr)
            ),
            agent=agent,
            event_bus=MessageEventBus(),
            db_manager=db_mgr,
            vcs=vcs,
            llm_manager=llm_manager,
            retention_manager=RetentionManager(db_mgr),
        )
        resolved = app.state.exchange_credential_manager
        assert resolved is not None
        assert app.state.backtest_service._resolver._credential_manager is resolved
        assert app.state.walk_forward_service._resolver._credential_manager is resolved

        mock_alpaca = MagicMock()
        mock_alpaca.builder.return_value.candles.return_value = "req"
        mock_alpaca.execute.return_value = [
            Candle(
                open=Decimal("100"),
                high=Decimal("102"),
                low=Decimal("99"),
                close=Decimal("101"),
                start_time=1700000000.0,
                volume=Decimal("5"),
            )
        ]
        with patch(
            "src.server.app.AlpacaRestService", return_value=mock_alpaca
        ) as mock_cls:
            client = TestClient(app)
            resp = client.post(
                "/api/v1/backtests/datasets/import/alpaca",
                json={"ticker_symbol": "AAPL_USD", "timeframe": "HOUR1"},
            )
        assert resp.status_code == 200
        mock_cls.assert_called_once_with(credential_manager=resolved)
