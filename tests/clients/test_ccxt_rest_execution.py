import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

from pydantic import SecretStr

from api.interfaces.order import TradeAction
from api.interfaces.timeframe import Timeframe
from src.configuration.environment_config import RevolutXCredentials
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.ccxt.ccxt_rest_builder import CCXTExchangeRestBuilder
from src.exchange.clients.ccxt.ccxt_rest_service import CCXTExchangeRestService
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum


class TestCCXTRestExecution(unittest.TestCase):
    def setUp(self):
        self.mock_exchange = MagicMock()
        with patch.dict(
                CCXTExchangeRestService._CLASS_MAP,
                {ExchangeProvidersEnum.CCXT_BINANCE: MagicMock(return_value=self.mock_exchange)},
        ), patch('src.exchange.clients.ccxt.ccxt_config_helper.EnvironmentConfig'):
            self.service = CCXTExchangeRestService(ExchangeProvidersEnum.CCXT_BINANCE)
        self.builder = CCXTExchangeRestBuilder(ExchangeProvidersEnum.CCXT_BINANCE.value)

    def test_execute_market_data(self):
        self.mock_exchange.fetch_ticker.return_value = {
            'baseVolume': 100,
            'high': 51000,
            'low': 49000,
            'close': 50000,
            'timestamp': 1600000000000
        }
        self.builder.market_data('BTC/USDT')
        self.service.execute(self.builder)
        self.mock_exchange.fetch_ticker.assert_called_once_with(symbol='BTC/USDT')

    def test_execute_create_order(self):
        self.mock_exchange.create_order.return_value = {
            'id': '123',
            'clientOrderId': 'test-uuid',
            'symbol': 'BTC/USDT',
            'price': 50000,
            'amount': 1.5,
            'side': 'buy',
            'timestamp': 1600000000000,
            'status': 'open'
        }
        self.builder.create_order(
            uuid='test-uuid',
            ticker_symbol='BTC/USDT',
            quantity='1.5',
            price=Decimal('50000'),
            trade_action=TradeAction.BUY
        )
        self.service.execute(self.builder)
        self.mock_exchange.create_order.assert_called_once_with(
            symbol='BTC/USDT',
            type='limit',
            side='buy',
            amount=1.5,
            price=50000.0,
            params={'clientOrderId': 'test-uuid'}
        )

    def test_execute_create_order_with_order_metadata_kwargs(self):
        self.mock_exchange.create_order.return_value = {
            'id': '123',
            'clientOrderId': 'test-uuid',
            'symbol': 'BTC/USDT',
            'price': 50000,
            'amount': 1.5,
            'side': 'buy',
            'timestamp': 1600000000000,
            'status': 'open'
        }
        self.builder.create_order(
            uuid='test-uuid',
            ticker_symbol='BTC/USDT',
            quantity='1.5',
            price=Decimal('50000'),
            trade_action=TradeAction.BUY,
            metadata={
                'commit_hash': 'abc1234',
                'winning_strategy': 'TrendBuy',
                'strategy_votes': {'TrendBuy': 'TRUE'},
                'strategy_attributions': {'TrendBuy': 1.0},
            },
        )
        self.service.execute(self.builder)
        self.mock_exchange.create_order.assert_called_once_with(
            symbol='BTC/USDT',
            type='limit',
            side='buy',
            amount=1.5,
            price=50000.0,
            params={'clientOrderId': 'test-uuid'}
        )

    def test_execute_get_open_orders(self):
        self.mock_exchange.fetch_open_orders.return_value = [
            {
                'id': '123',
                'clientOrderId': 'test-uuid',
                'symbol': 'BTC/USDT',
                'price': 50000,
                'amount': 1.5,
                'side': 'buy',
                'timestamp': 1600000000000,
                'status': 'open'
            },
            {
                'id': '124',
                'clientOrderId': 'test-uuid-2',
                'symbol': 'BTC/USDT',
                'price': 49000,
                'amount': 0.5,
                'side': 'sell',
                'timestamp': 1600000000000,
                'status': 'open'
            }
        ]
        self.builder.get_open_orders()
        result = self.service.execute(self.builder)
        self.mock_exchange.fetch_open_orders.assert_called_once_with()
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0].uuid, 'test-uuid')
        self.assertEqual(result[0].status.value, 'PENDING')
        self.assertEqual(result[1].trade_action.value, 'SELL')

    def test_execute_get_open_orders_with_symbol(self):
        self.mock_exchange.fetch_open_orders.return_value = []
        self.builder.get_open_orders('BTC/USDT')
        self.service.execute(self.builder)
        self.mock_exchange.fetch_open_orders.assert_called_once_with(symbol='BTC/USDT')


class TestCCXTRevolutXRestExecution(unittest.TestCase):
    def setUp(self):
        self.mock_exchange = MagicMock()
        self.mock_exchange.has = {
            "fetchTradingFees": False,
            "fetchTradingFee": False,
            "fetchOrders": True,
        }
        self.mock_exchange.timeframes = {
            "1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440,
        }
        self.mock_exchange.fees = {"trading": {"maker": 0.0, "taker": 0.0009}}
        self.mock_exchange.load_markets.return_value = {
            "BTC/USD": {"symbol": "BTC/USD", "maker": 0.0, "taker": 0.0009}
        }
        self.mock_ctor = MagicMock(return_value=self.mock_exchange)
        with patch.dict(
            CCXTExchangeRestService._CLASS_MAP,
            {ExchangeProvidersEnum.CCXT_REVOLUTX: self.mock_ctor},
        ), patch("src.exchange.clients.ccxt.ccxt_config_helper.EnvironmentConfig") as mock_env:
            mock_env.return_value.ccxt_providers.get_provider_credentials.return_value = (
                RevolutXCredentials(
                    api_key="revx-key",
                    secret_key=SecretStr("PEM_LINE1\\nPEM_LINE2"),
                    region="EEA",
                )
            )
            self.service = CCXTExchangeRestService(ExchangeProvidersEnum.CCXT_REVOLUTX)
        self.builder = CCXTExchangeRestBuilder(ExchangeProvidersEnum.CCXT_REVOLUTX.value)

    def test_initializes_revolutx_with_private_key_and_region(self):
        kwargs = self.mock_ctor.call_args[0][0]
        self.assertEqual(kwargs["apiKey"], "revx-key")
        self.assertEqual(kwargs["privateKey"], "PEM_LINE1\nPEM_LINE2")
        self.assertNotIn("secret", kwargs)
        self.assertEqual(kwargs["options"]["region"], "EEA")

    def test_revolutx_credentials_resolves_secret_key_path(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            pem_file = Path(tmp_dir) / "revolutx_ed25519.pem"
            pem_file.write_text(
                "-----BEGIN PRIVATE KEY-----\nabc123\n-----END PRIVATE KEY-----\n",
                encoding="utf-8",
            )
            creds = RevolutXCredentials(
                api_key="revx-key",
                secret_key_path=str(pem_file),
            )
            self.assertEqual(
                creds.resolve_secret_key(),
                "-----BEGIN PRIVATE KEY-----\nabc123\n-----END PRIVATE KEY-----",
            )

    def test_normalizes_underscore_symbol_and_validates_timeframe(self):
        self.mock_exchange.fetch_ticker.return_value = {
            "baseVolume": 10, "high": 100, "low": 90, "close": 95, "timestamp": 1700000000000,
        }
        self.builder.market_data("BTC_USD")
        self.service.execute(self.builder)
        self.mock_exchange.fetch_ticker.assert_called_once_with(symbol="BTC/USD")

        self.builder.candles("BTC_USD", Timeframe.HOUR2)
        with self.assertRaises(ValueError):
            self.service.execute(self.builder)

    def test_fee_fallback_and_override(self):
        self.builder.instrument_fees("BTC_USD")
        fees = self.service.execute(self.builder)
        self.assertEqual(fees.maker_fee_pct, Decimal("0"))
        self.assertEqual(fees.taker_fee_pct, Decimal("0.09"))

        self.service.reload_credentials(
            ResolvedExchangeCredentials(
                provider="CCXT_REVOLUTX",
                api_key="new-key",
                secret_key="PEM",
                extra_config={"maker_fee_pct": "0.02", "taker_fee_pct": "0.05"},
                source="database",
            )
        )
        self.builder.account_fees()
        override_fees = self.service.execute(self.builder)
        self.assertEqual(override_fees.maker_fee_pct, Decimal("0.02"))
        self.assertEqual(override_fees.taker_fee_pct, Decimal("0.05"))

    def test_resolves_venue_order_id_from_cache_and_fallback_lookup(self):
        self.mock_exchange.create_order.return_value = {
            "id": "venue-100",
            "clientOrderId": "client-100",
            "symbol": "BTC/USD",
            "side": "buy",
            "type": "limit",
            "price": None,
            "amount": None,
            "timestamp": None,
            "status": "open",
        }
        self.builder.create_order(
            uuid="client-100",
            ticker_symbol="BTC_USD",
            quantity="0.01",
            price=Decimal("50000"),
            trade_action=TradeAction.BUY,
        )
        self.service.execute(self.builder)

        self.mock_exchange.fetch_order.return_value = {
            "id": "venue-100",
            "clientOrderId": "client-100",
            "symbol": "BTC/USD",
            "side": "buy",
            "price": 50000,
            "amount": 0.01,
            "timestamp": 1700000000000,
            "status": "closed",
        }
        self.builder.get_order("client-100")
        fetched = self.service.execute(self.builder)
        self.mock_exchange.fetch_order.assert_called_once_with(id="venue-100")
        self.assertEqual(fetched.uuid, "client-100")

        # Simulate cache miss on cancel_order
        self.service._client_to_venue_order_id.clear()
        self.mock_exchange.fetch_open_orders.return_value = [
            {"id": "venue-200", "clientOrderId": "client-200"}
        ]
        self.builder.cancel_order("client-200")
        self.service.execute(self.builder)
        self.mock_exchange.cancel_order.assert_called_once_with(id="venue-200")
