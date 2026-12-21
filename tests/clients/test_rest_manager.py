import unittest
from decimal import Decimal
from unittest.mock import MagicMock

from circuitbreaker import CircuitBreakerMonitor

from api.interfaces.trade_action import TradeAction
from src.core.interfaces.exchange_rest_service import ExchangeRestService
from src.exchange.managers.rest_manager import RestManager


class TestRestManager(unittest.TestCase):
    def setUp(self):
        self.rest_manager = RestManager()
        self.mock_service = MagicMock(spec=ExchangeRestService)
        self.mock_service.get_provider_name.return_value = "TEST_EXCHANGE"
        self.rest_manager.register_service(self.mock_service)

    def tearDown(self):
        for cb in CircuitBreakerMonitor.get_circuits():
            cb.reset()

    def test_get_market_data_encapsulation(self):
        mock_builder = self.mock_service.builder.return_value
        self.rest_manager.get_market_data("TEST_EXCHANGE", "BTC/USDT")

        self.mock_service.builder.assert_called_once()
        mock_builder.market_data.assert_called_once_with("BTC/USDT")
        self.mock_service.execute.assert_called_once_with(mock_builder.market_data.return_value)

    def test_get_account_balance_caching(self):
        self.mock_service.execute.return_value = []

        # First call
        self.rest_manager.get_account_balance("TEST_EXCHANGE")
        # Second call (should be cached)
        self.rest_manager.get_account_balance("TEST_EXCHANGE")

        self.assertEqual(self.mock_service.execute.call_count, 1)

    def test_circuit_breaker_on_error(self):
        self.mock_service.execute.side_effect = RuntimeError("Service Down")

        with self.assertRaises(RuntimeError):
            self.rest_manager.get_market_data("TEST_EXCHANGE", "BTC/USDT")

    def test_metrics_collection_on_success(self):
        mock_collector = MagicMock()
        manager = RestManager(metrics_collector=mock_collector)
        manager.register_service(self.mock_service)

        manager.get_market_data("TEST_EXCHANGE", "BTC/USDT")

        mock_collector.record_request.assert_called_once_with("TEST_EXCHANGE", "get_market_data")
        mock_collector.record_duration.assert_called_once()
        self.assertEqual(mock_collector.record_duration.call_args[0][:2], ("TEST_EXCHANGE", "get_market_data"))

    def test_metrics_collection_on_error(self):
        mock_collector = MagicMock()
        manager = RestManager(metrics_collector=mock_collector)
        manager.register_service(self.mock_service)
        self.mock_service.execute.side_effect = RuntimeError("Network Failed")

        with self.assertRaises(RuntimeError):
            manager.get_market_data("TEST_EXCHANGE", "BTC/USDT")

        mock_collector.record_request.assert_called_once_with("TEST_EXCHANGE", "get_market_data")
        mock_collector.record_error.assert_called_once_with("TEST_EXCHANGE", "get_market_data", "RuntimeError")
        mock_collector.record_duration.assert_called_once()
        self.assertEqual(mock_collector.record_duration.call_args[0][:2], ("TEST_EXCHANGE", "get_market_data"))

    def test_metrics_collection_on_circuit_trip(self):
        mock_collector = MagicMock()
        manager = RestManager(metrics_collector=mock_collector)
        manager.register_service(self.mock_service)
        self.mock_service.execute.side_effect = RuntimeError("Service Down")

        for _ in range(5):
            try:
                manager.get_candles("TEST_EXCHANGE", "BTC/USDT", MagicMock())
            except Exception:
                pass

        mock_collector.record_circuit_trip.assert_called_with("TEST_EXCHANGE", "get_candles")

    def test_place_order_encapsulation(self):
        mock_builder = self.mock_service.builder.return_value
        self.rest_manager.place_order(
            "TEST_EXCHANGE", "uuid1", "BTC/USDT", "1.0", Decimal("50000"), TradeAction.BUY
        )

        mock_builder.create_order.assert_called_once_with(
            "uuid1",
            "BTC/USDT",
            "1.0",
            Decimal("50000"),
            TradeAction.BUY,
            None,
            metadata=None,
        )
        self.mock_service.execute.assert_called_once()

    def test_health_reporter_called_on_success_and_failure(self):
        mock_reporter = MagicMock()
        manager = RestManager(health_reporter=mock_reporter)
        manager.register_service(self.mock_service)

        manager.get_market_data("TEST_EXCHANGE", "BTC/USDT")
        mock_reporter.report_rest_success.assert_called_once_with(
            "TEST_EXCHANGE", "get_market_data"
        )

        err = RuntimeError("boom")
        self.mock_service.execute.side_effect = err
        with self.assertRaises(RuntimeError):
            manager.get_market_data("TEST_EXCHANGE", "BTC/USDT")
        mock_reporter.report_rest_failure.assert_called_once_with(
            "TEST_EXCHANGE", "get_market_data", err, circuit_opened=False
        )
