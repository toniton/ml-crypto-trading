import unittest
from unittest.mock import MagicMock, patch

from src.application import Application
from src.configuration.application_config import ApplicationConfig
from src.configuration.environment_config import AppEnvEnum, EnvironmentConfig
from src.configuration.llm_config import LlmConfig
from src.core.interfaces.database_manager import DatabaseManager
from src.exchange.clients.ccxt.ccxt_rest_service import CCXTExchangeRestService
from src.exchange.clients.revolutx.revolutx_rest_service import RevolutXRestService
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.vcs.application.service import VCSService


class TestCCXTInitialization(unittest.TestCase):
    def setUp(self):
        self.argv_patcher = patch("sys.argv", ["pytest"])
        self.argv_patcher.start()
        self.addCleanup(self.argv_patcher.stop)

        self.app_config = ApplicationConfig(
            trading_config_filepath="/tmp/assets.json",
            simulated=False,
            headless=True,
        )

        self.env_config = EnvironmentConfig(
            app_env=AppEnvEnum.STAGING,
            database_connection_host="localhost"
        )

        self.trading_config = MagicMock()
        self.trading_config.assets = []
        self.trading_config.dynamic_quantity = None

    @patch('src.application.Application._setup_configuration')
    @patch('src.application.SqlAlchemyDatabaseManager')
    @patch('src.application.VCSService')
    @patch('src.application.RefChangeListener')
    @patch('src.application.TradingEngine')
    @patch('src.application.LlmRuntimeManager')
    def test_application_initializes_all_ccxt_providers(
            self, mock_llm_runtime_manager, mock_engine, mock_ref_listener, mock_vcs, mock_db, mock_setup_config
    ):
        mock_vcs.return_value = MagicMock(spec=VCSService)
        mock_db.return_value = MagicMock(spec=DatabaseManager)
        with patch('src.exchange.clients.ccxt.ccxt_rest_service.CCXTExchangeRestService.__init__',
                   autospec=True) as mock_rest_init, \
                patch('src.exchange.clients.ccxt.ccxt_websocket_service.CCXTExchangeWebSocketService.__init__',
                      autospec=True) as mock_ws_init:

            def rest_side_effect(self, provider):
                self._provider = provider

            mock_rest_init.side_effect = rest_side_effect

            def ws_side_effect(self, provider):
                self._provider = provider

            mock_ws_init.side_effect = ws_side_effect

            self.app_config.headless = True
            app = Application(
                application_config=self.app_config,
                environment_config=self.env_config,
                trading_config=self.trading_config,
                llm_config=LlmConfig()
            )
            self.addCleanup(app.shutdown)
            app.startup()

        # Supported providers: 'binance', 'kraken', 'coinbase', 'bybit', 'kucoin' (5) + 'cryptodotcom' (1) + 'revolut_x' (1)
        ccxt_providers = CCXTExchangeRestService.get_supported_providers()
        self.assertEqual(len(ccxt_providers), 5)

        expected_providers = list(ccxt_providers) + [
            ExchangeProvidersEnum.CRYPTO_DOT_COM,
            ExchangeProvidersEnum.REVOLUT_X,
        ]
        # Verify REST services registered
        for provider in expected_providers:
            provider_name = provider.value if isinstance(provider, ExchangeProvidersEnum) else provider
            self.assertTrue(app._managers.rest_manager.get_service(provider_name) is not None)

        # Verify WebSocket services registered
        for provider in expected_providers:
            provider_name = provider.value if isinstance(provider, ExchangeProvidersEnum) else provider
            self.assertTrue(app._managers.websocket_manager.get_service(provider_name) is not None)

        self.assertIsInstance(
            app._managers.rest_manager.get_service(ExchangeProvidersEnum.REVOLUT_X.value),
            RevolutXRestService,
        )
        self.assertEqual(mock_rest_init.call_count, 5)
        self.assertEqual(mock_ws_init.call_count, 5)
