# pylint: disable=protected-access
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch
from circuitbreaker import CircuitBreakerError
from api.interfaces.account_balance import AccountBalance
from api.interfaces.asset_schedule import AssetSchedule
from src.trading.accounts.account_manager import AccountManager
from src.trading.events import OrderRejectedEvent
from src.trading.session.session_manager import SessionManager


class TestAccountManager(unittest.TestCase):
    def setUp(self):
        self.mock_asset = MagicMock()
        self.mock_asset.exchange.value = "BINANCE"
        self.mock_asset.base_ticker_symbol = "BTC"
        self.mock_asset.quote_ticker_symbol = "USDT"
        self.mock_asset.ticker_symbol = "BTC_USDT"
        self.mock_asset.schedule = AssetSchedule.EVERY_MINUTE
        self.mock_asset.key = "BTC/USDT"
        self.assets = [self.mock_asset]
        self.mock_websocket_manager = MagicMock()
        self.mock_rest_manager = MagicMock()
        self.mock_session_manager = MagicMock(spec=SessionManager)
        self.mock_event_bus = MagicMock()
        self.account_manager = AccountManager(
            self.assets,
            self.mock_rest_manager,
            self.mock_websocket_manager,
            self.mock_session_manager,
            self.mock_event_bus,
        )

    def test_init_websocket(self):
        # Mocking WebSocketManager to return a list of services
        self.mock_websocket_manager.get_registered_services.return_value = ["BINANCE"]

        self.account_manager.init_websocket()

        self.mock_websocket_manager.subscribe_account_balance.assert_called_once()
        _, kwargs = self.mock_websocket_manager.subscribe_account_balance.call_args
        self.assertTrue(callable(kwargs.get('callback')), "Callback should be passed")

    def test_init_account_balances_success(self):
        self.mock_session_manager.get_trading_context.return_value = None
        mock_balance = AccountBalance(currency="USDT", available_balance=Decimal("1000.0"))

        with patch.object(self.account_manager, 'get_quote_balance', return_value=mock_balance) as mock_get_balance:
            self.account_manager.init_account_balances()

            mock_get_balance.assert_called_with(self.mock_asset, "BINANCE")
            self.mock_session_manager.init_asset_balance.assert_called_once()
            call_args = self.mock_session_manager.init_asset_balance.call_args
            self.assertEqual(self.mock_asset, call_args[0][0])
            self.assertEqual(Decimal("1000.0"), call_args[0][1])

    def test_init_account_balances_failure(self):
        self.mock_session_manager.get_trading_context.return_value = None

        with patch.object(self.account_manager, 'get_quote_balance', side_effect=Exception("API Error")):
            with self.assertLogs(self.account_manager.app_logger.name, level='ERROR') as log:
                self.account_manager.init_account_balances()
                self.assertIn("Unable to initialize account balance", log.output[0])

            self.mock_session_manager.init_asset_balance.assert_not_called()

    def test_init_asset_balance_already_initialized_returns_true(self):
        self.mock_session_manager.get_trading_context.return_value = MagicMock()

        with patch.object(self.account_manager, 'get_quote_balance') as mock_get_balance:
            result = self.account_manager.init_asset_balance(self.mock_asset)
            self.assertTrue(result)
            mock_get_balance.assert_not_called()
            self.mock_session_manager.init_asset_balance.assert_not_called()

    def test_init_asset_balance_success_returns_true(self):
        self.mock_session_manager.get_trading_context.return_value = None
        mock_balance = AccountBalance(currency="USDT", available_balance=Decimal("500.0"))

        with patch.object(self.account_manager, 'get_quote_balance', return_value=mock_balance):
            result = self.account_manager.init_asset_balance(self.mock_asset)
            self.assertTrue(result)
            self.mock_session_manager.init_asset_balance.assert_called_once_with(self.mock_asset, Decimal("500.0"))

    def test_init_asset_balance_with_base_balance_bootstraps_position(self):
        self.mock_session_manager.get_trading_context.return_value = None
        mock_quote_balance = AccountBalance(currency="USDT", available_balance=Decimal("500.0"))
        mock_base_balance = AccountBalance(currency="BTC", available_balance=Decimal("0.5"))
        self.mock_rest_manager.get_market_data.return_value = MagicMock(close_price=Decimal("50000.0"))

        with patch.object(self.account_manager, 'get_quote_balance', return_value=mock_quote_balance), \
             patch.object(self.account_manager, 'get_base_balance', return_value=mock_base_balance):
            result = self.account_manager.init_asset_balance(self.mock_asset)
            self.assertTrue(result)
            self.mock_rest_manager.get_market_data.assert_called_once_with("BINANCE", "BTC_USDT")
            self.mock_session_manager.init_asset_balance.assert_called_once_with(
                self.mock_asset,
                Decimal("500.0"),
                initial_position_qty=Decimal("0.5"),
                initial_entry_price=Decimal("50000.0"),
            )

    def test_init_asset_balance_failure_returns_false(self):
        self.mock_session_manager.get_trading_context.return_value = None

        with patch.object(self.account_manager, 'get_quote_balance', side_effect=RuntimeError("Timeout")):
            result = self.account_manager.init_asset_balance(self.mock_asset)
            self.assertFalse(result)

    def test_get_balance_cached(self):
        provider_name = "BINANCE"
        currency = "USDT"
        expected_balance = AccountBalance(currency="USDT", available_balance=Decimal("500.0"))
        # We need to manually populate balances because register_service doesn't do it.
        # But wait, self.balances is initialized empty.
        # The test wants to test "cached" behavior, assuming balances are present.
        self.account_manager.balances = {provider_name: {currency: expected_balance}}

        balance = self.account_manager.get_quote_balance(self.mock_asset, provider_name)

        self.assertEqual(balance, expected_balance)

    def test_get_balance_fetch_success(self):
        provider_name = "BINANCE"
        currency = "USDT"
        expected_balance = AccountBalance(currency="USDT", available_balance=Decimal("500.0"))

        mock_provider = MagicMock()
        mock_provider.execute.return_value = [expected_balance]
        mock_provider.account_balance.return_value = MagicMock()

        self.mock_rest_manager.get_account_balance.return_value = [expected_balance]
        balance = self.account_manager.get_quote_balance(self.mock_asset, provider_name)

        self.assertEqual(balance, expected_balance)
        self.assertIn(provider_name, self.account_manager.balances)
        self.assertIn(currency, self.account_manager.balances[provider_name])
        self.assertEqual(self.account_manager.balances[provider_name][currency], expected_balance)

    def test_get_balance_fetch_empty_returns_zero_balance(self):
        provider_name = "BINANCE"

        mock_provider = MagicMock()
        mock_provider.execute.return_value = []
        mock_provider.account_balance.return_value = MagicMock()

        self.mock_rest_manager.get_account_balance.return_value = []
        balance = self.account_manager.get_quote_balance(self.mock_asset, provider_name)

        self.assertEqual(balance.currency, "USDT")
        self.assertEqual(balance.available_balance, Decimal("0"))

    def test_cache_balances_updates_existing(self):
        provider_name = "BINANCE"
        initial_balance = AccountBalance(currency="USDT", available_balance=Decimal("100.0"))
        new_balance = AccountBalance(currency="USDT", available_balance=Decimal("200.0"))

        self.account_manager.balances = {provider_name: {"USDT": initial_balance}}

        self.account_manager._cache_balances(provider_name, [new_balance])

        self.assertEqual(self.account_manager.balances[provider_name]["USDT"], new_balance)

    def test_cache_balances_adds_new_provider(self):
        provider_name = "KRAKEN"
        new_balance = AccountBalance(currency="EUR", available_balance=Decimal("500.0"))

        self.account_manager._cache_balances(provider_name, [new_balance])
        self.assertIn(provider_name, self.account_manager.balances)
        self.assertEqual(self.account_manager.balances[provider_name]["EUR"], new_balance)

    def test_close_account_balances(self):
        closing_balance = AccountBalance(currency="USDT", available_balance=Decimal("1200.0"))
        with patch.object(self.account_manager, "get_quote_balance", return_value=closing_balance):
            self.account_manager.close_account_balances()
            self.mock_session_manager.close_asset_balance.assert_called_once_with(
                self.mock_asset.key, Decimal("1200.0")
            )

    def test_get_balance_refreshes_when_stale(self):
        provider_name = "BINANCE"
        balance = AccountBalance(currency="USDT", available_balance=Decimal("100.0"))
        self.account_manager.balances = {provider_name: {"USDT": balance}}
        self.account_manager.last_balance_updates = {provider_name: {"USDT": 0.0}}

        with patch.object(self.account_manager, "reconcile_account_balances") as mock_reconcile:
            self.account_manager._get_balance("USDT", provider_name)
            mock_reconcile.assert_called_once_with(provider_name)

    def test_order_rejected_triggers_reconciliation(self):
        mock_order = MagicMock()
        mock_order.uuid = "ord-123"
        mock_order.provider_name = "CRYPTO_DOT_COM"
        event = OrderRejectedEvent(symbol="CRO_USD", order=mock_order, reason="Insufficient balance")

        with patch.object(self.account_manager, "reconcile_account_balances") as mock_reconcile:
            self.account_manager._on_order_rejected(event)
            mock_reconcile.assert_called_once_with("CRYPTO_DOT_COM")

    def test_init_asset_balance_cooldown_and_circuit_breaker_logging(self):
        self.mock_session_manager.get_trading_context.return_value = None
        mock_cb = MagicMock()
        mock_cb.name = "RestManager._fetch_account_balance"
        mock_cb.open_remaining = 30
        mock_cb.failure_count = 5
        mock_cb.last_failure = RuntimeError("HTTP 401")
        cb_error = CircuitBreakerError(mock_cb)

        with patch.object(
            self.account_manager, "get_quote_balance", side_effect=cb_error
        ) as mock_get_balance:
            with self.assertLogs(self.account_manager.app_logger.name, level="ERROR") as logs:
                first = self.account_manager.init_asset_balance(self.mock_asset)
                second = self.account_manager.init_asset_balance(self.mock_asset)

            self.assertFalse(first)
            self.assertFalse(second)
            mock_get_balance.assert_called_once()
            self.assertEqual(len(logs.output), 1)
            self.assertIn("BTC_USDT", logs.output[0])
            self.assertNotIn("Traceback", logs.output[0])

    def test_init_asset_balance_clears_cooldown_on_recovery(self):
        self.mock_session_manager.get_trading_context.return_value = None
        mock_balance = AccountBalance(currency="USDT", available_balance=Decimal("500.0"))

        with patch.object(
            self.account_manager, "get_quote_balance", side_effect=RuntimeError("down")
        ):
            self.assertFalse(self.account_manager.init_asset_balance(self.mock_asset))

        # Expire cooldown and recover
        self.account_manager._init_retry_after[self.mock_asset.key] = 0.0
        with patch.object(
            self.account_manager, "get_quote_balance", return_value=mock_balance
        ):
            self.assertTrue(self.account_manager.init_asset_balance(self.mock_asset))
            self.assertNotIn(self.mock_asset.key, self.account_manager._init_retry_after)
