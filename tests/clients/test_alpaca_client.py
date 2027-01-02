from decimal import Decimal
import json
import threading
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from api.interfaces.timeframe import Timeframe
from api.interfaces.trade_action import OrderStatus, TradeAction
from src.core.interfaces.subscription_data import SubscriptionVisibility
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.alpaca.alpaca_mappers import (
    AlpacaAccountBalanceMapper,
    AlpacaInstrumentMetadataMapper,
    AlpacaMarketDataMapper,
    AlpacaOrderMapper,
)
from src.exchange.clients.alpaca.alpaca_rest_builder import AlpacaRestBuilder
from src.exchange.clients.alpaca.alpaca_rest_service import AlpacaRestService
from src.exchange.clients.alpaca.alpaca_timeframe import (
    AlpacaSymbol,
    AlpacaTimeframe,
)
from src.exchange.clients.alpaca.alpaca_websocket_service import (
    AlpacaWebSocketService,
)
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.trading.helpers.request_helper import ExchangeRequestError


class TestAlpacaSymbolAndTimeframe(unittest.TestCase):
    def test_timeframe_maps_all_enum_values(self) -> None:
        for tf in Timeframe:
            api_tf = AlpacaTimeframe.to_api_timeframe(tf)
            assert isinstance(api_tf, str) and len(api_tf) >= 3
        assert AlpacaTimeframe.to_api_timeframe(Timeframe.MIN1) == "1Min"
        assert AlpacaTimeframe.to_api_timeframe(Timeframe.HOUR1) == "1Hour"
        assert AlpacaTimeframe.to_api_timeframe(Timeframe.DAY1) == "1Day"
        assert AlpacaTimeframe.to_api_timeframe(Timeframe.DAY7) == "1Week"
        assert AlpacaTimeframe.to_api_timeframe(Timeframe.MON1) == "1Month"

    def test_symbol_normalization_equity_and_crypto(self) -> None:
        assert AlpacaSymbol.to_canonical_symbol("AAPL") == "AAPL_USD"
        assert AlpacaSymbol.to_canonical_symbol("BTC/USD") == "BTC_USD"
        assert AlpacaSymbol.to_canonical_symbol("BTCUSD") == "BTC_USD"
        assert AlpacaSymbol.is_crypto_symbol("BTC_USD") is True
        assert AlpacaSymbol.is_crypto_symbol("ETH/USD") is True
        assert AlpacaSymbol.is_crypto_symbol("AAPL_USD") is False
        assert AlpacaSymbol.is_crypto_symbol("SPY_USD") is False
        assert AlpacaSymbol.to_api_symbol("AAPL_USD", "us_equity") == "AAPL"
        assert AlpacaSymbol.to_api_symbol("BTC_USD", "crypto") == "BTC/USD"
        assert AlpacaSymbol.position_symbol_to_base("BTCUSD", "crypto") == "BTC"
        assert AlpacaSymbol.position_symbol_to_base("BONKUSD", "crypto") == "BONK"
        assert AlpacaSymbol.position_symbol_to_base("BONKUSDT", "crypto") == "BONK"
        assert AlpacaSymbol.position_symbol_to_base("BONK/USD", "crypto") == "BONK"
        assert AlpacaSymbol.position_symbol_to_base("AAPL", "us_equity") == "AAPL"


class TestAlpacaMappers(unittest.TestCase):
    def test_market_data_mapper_stock_and_crypto_snapshots_and_ws(self) -> None:
        stock_snapshot = {
            "latestTrade": {"p": 185.5, "t": "2026-01-15T15:30:00.123456789Z"},
            "latestQuote": {"bp": 185.4, "ap": 185.6, "t": "2026-01-15T15:30:00Z"},
            "dailyBar": {"h": 187.0, "l": 183.2, "v": 1200000, "c": 185.5},
        }
        md = AlpacaMarketDataMapper("AAPL_USD").map(stock_snapshot)
        assert md is not None
        assert md.close_price == Decimal("185.5")
        assert md.bid_price == Decimal("185.4")
        assert md.ask_price == Decimal("185.6")
        assert md.high_price == Decimal("187.0")
        assert md.low_price == Decimal("183.2")
        assert md.volume == Decimal("1200000")
        assert md.timestamp > 0

        crypto_snap = {
            "snapshots": {
                "BTC/USD": {
                    "latestTrade": {"p": 98500.25, "t": "2026-01-15T15:30:00Z"},
                    "latestQuote": {"bp": 98490.0, "ap": 98510.0},
                    "dailyBar": {"h": 99000.0, "l": 97000.0, "v": 42.5},
                }
            }
        }
        cmd = AlpacaMarketDataMapper("BTC_USD").map(crypto_snap)
        assert cmd is not None
        assert cmd.close_price == Decimal("98500.25")
        assert cmd.volume == Decimal("42.5")

        ws_quote = {"T": "q", "S": "AAPL", "bp": 185.0, "ap": 185.2, "t": "2026-01-15T15:31:00Z"}
        qmd = AlpacaMarketDataMapper("AAPL_USD").map(ws_quote)
        assert qmd is not None
        assert qmd.close_price == Decimal("185.1")

    def test_account_balance_mapper_synthesizes_cash_and_long_positions(self) -> None:
        payload = {
            "account": {
                "currency": "USD",
                "non_marginable_buying_power": "12500.50",
                "cash": "10000.00",
            },
            "positions": [
                {
                    "symbol": "AAPL",
                    "asset_class": "us_equity",
                    "side": "long",
                    "qty": "10",
                    "qty_available": "8",
                },
                {
                    "symbol": "BTCUSD",
                    "asset_class": "crypto",
                    "side": "long",
                    "qty": "0.25",
                },
                {
                    "symbol": "BONKUSD",
                    "asset_class": "crypto",
                    "side": "long",
                    "qty": "1000",
                },
                {
                    "symbol": "TSLA",
                    "asset_class": "us_equity",
                    "side": "short",
                    "qty": "-5",
                },
            ],
        }
        balances = AlpacaAccountBalanceMapper().map(payload)
        mapped = {b.currency: b.available_balance for b in balances}
        assert mapped == {
            "USD": Decimal("12500.50"),
            "AAPL": Decimal("8"),
            "BTC": Decimal("0.25"),
            "BONK": Decimal("1000"),
        }

    def test_order_and_instrument_metadata_mappers(self) -> None:
        order = AlpacaOrderMapper().map(
            {
                "id": "alpaca-venue-1",
                "client_order_id": "client-1",
                "symbol": "AAPL",
                "side": "buy",
                "qty": "2.5",
                "limit_price": "180.00",
                "filled_avg_price": "179.90",
                "status": "filled",
                "created_at": "2026-01-15T15:30:00Z",
                "filled_at": "2026-01-15T15:30:05Z",
            }
        )
        assert order is not None
        assert order.uuid == "client-1"
        assert order.provider_name == "ALPACA"
        assert order.ticker_symbol == "AAPL_USD"
        assert order.status == OrderStatus.COMPLETED
        assert order.fill_price == Decimal("179.90")
        assert order.executed_time is not None

        frac_meta = AlpacaInstrumentMetadataMapper("AAPL_USD").map(
            {
                "class": "us_equity",
                "status": "active",
                "tradable": True,
                "fractionable": True,
            }
        )
        assert frac_meta is not None
        assert frac_meta.min_quantity == Decimal("0.0001")
        assert frac_meta.quantity_precision == 4
        assert frac_meta.price_precision == 2

        inactive = AlpacaInstrumentMetadataMapper("AAPL_USD").map(
            {"class": "us_equity", "status": "inactive", "tradable": False}
        )
        assert inactive is None


class TestAlpacaRestService(unittest.TestCase):
    def setUp(self) -> None:
        self.cred_manager = MagicMock()
        self.cred_manager.resolve_credentials.return_value = ResolvedExchangeCredentials(
            provider=ExchangeProvidersEnum.ALPACA.value,
            api_key="alpaca-key",
            secret_key="alpaca-secret",
            extra_config={"trading_mode": "paper", "data_feed": "iex"},
            source="database",
        )
        self.service = AlpacaRestService(
            provider=ExchangeProvidersEnum.ALPACA.value,
            credential_manager=self.cred_manager,
        )

    def _seed_asset_class(self, ticker_symbol: str, asset_class: str) -> None:
        canonical = AlpacaSymbol.to_canonical_symbol(ticker_symbol)
        self.service._asset_cache[canonical] = (
            time.monotonic(),
            {"symbol": canonical, "class": asset_class, "status": "active"},
        )

    @patch("src.exchange.clients.alpaca.alpaca_rest_service.RequestHelper.execute_request")
    def test_market_data_routes_to_data_host_with_feed_and_auth_headers(
            self, mock_exec: MagicMock
    ) -> None:
        self._seed_asset_class("SPY_USD", "us_equity")
        mock_exec.return_value = {
            "latestTrade": {"p": 500.25, "t": "2026-01-15T15:30:00Z"},
            "dailyBar": {"h": 505.0, "l": 495.0, "v": 1000},
        }
        market = self.service.execute(self.service.builder().market_data("SPY_USD"))
        req = mock_exec.call_args[0][0]
        assert req.full_url.startswith("https://data.alpaca.markets/v2/stocks/SPY/snapshot")
        assert "feed=iex" in req.full_url
        headers_lower = {k.lower(): v for k, v in req.header_items()}
        assert headers_lower["apca-api-key-id"] == "alpaca-key"
        assert headers_lower["apca-api-secret-key"] == "alpaca-secret"
        assert market is not None
        assert market.close_price == Decimal("500.25")

    @patch("src.exchange.clients.alpaca.alpaca_rest_service.RequestHelper.execute_request")
    def test_candles_paginates_with_next_page_token(self, mock_exec: MagicMock) -> None:
        self._seed_asset_class("AAPL_USD", "us_equity")
        mock_exec.side_effect = [
            {
                "bars": {
                    "AAPL": [
                        {
                            "t": "2026-01-15T15:00:00Z",
                            "o": 100,
                            "h": 102,
                            "l": 99,
                            "c": 101,
                            "v": 10,
                        }
                    ]
                },
                "next_page_token": "tok-2",
            },
            {
                "bars": {
                    "AAPL": [
                        {
                            "t": "2026-01-15T16:00:00Z",
                            "o": 101,
                            "h": 105,
                            "l": 100,
                            "c": 104,
                            "v": 20,
                        }
                    ]
                },
                "next_page_token": None,
            },
        ]
        candles = self.service.execute(
            self.service.builder().candles("AAPL_USD", Timeframe.HOUR1)
        )
        assert mock_exec.call_count == 2
        first_url = mock_exec.call_args_list[0][0][0].full_url
        second_url = mock_exec.call_args_list[1][0][0].full_url
        assert first_url.startswith("https://data.alpaca.markets/v2/stocks/bars?")
        assert "symbols=AAPL" in first_url
        assert "page_token=tok-2" in second_url
        assert len(candles) == 2
        assert candles[1].close == Decimal("104")

    @patch("src.exchange.clients.alpaca.alpaca_rest_service.RequestHelper.execute_request")
    def test_account_balance_combines_account_and_positions(
            self, mock_exec: MagicMock
    ) -> None:
        mock_exec.side_effect = [
            {"currency": "USD", "cash": "5000.00"},
            [{"symbol": "AAPL", "asset_class": "us_equity", "side": "long", "qty": "3"}],
        ]
        balances = self.service.execute(self.service.builder().account_balance())
        assert [(b.currency, b.available_balance) for b in balances] == [
            ("USD", Decimal("5000.00")),
            ("AAPL", Decimal("3")),
        ]
        assert mock_exec.call_args_list[0][0][0].full_url.startswith(
            "https://paper-api.alpaca.markets/v2/account"
        )

    @patch("src.exchange.clients.alpaca.alpaca_rest_service.RequestHelper.execute_request")
    def test_order_rules_fractional_day_crypto_gtc_and_cancel_lookup(
            self, mock_exec: MagicMock
    ) -> None:
        self._seed_asset_class("AAPL_USD", "us_equity")
        self._seed_asset_class("BTC_USD", "crypto")
        mock_exec.return_value = {"id": "venue-frac", "client_order_id": "client-frac"}
        self.service.execute(
            self.service.builder().create_order(
                uuid="client-frac",
                ticker_symbol="AAPL_USD",
                quantity="0.5",
                price=Decimal("180"),
                trade_action=TradeAction.BUY,
                metadata={"time_in_force": "gtc", "extended_hours": True},
            )
        )
        frac_body = json.loads(mock_exec.call_args[0][0].data.decode("utf-8"))
        assert frac_body["symbol"] == "AAPL"
        assert frac_body["time_in_force"] == "day"
        assert frac_body["extended_hours"] is True

        mock_exec.return_value = {"id": "venue-crypto", "client_order_id": "client-crypto"}
        self.service.execute(
            self.service.builder().create_order(
                uuid="client-crypto",
                ticker_symbol="BTC_USD",
                quantity="0.01",
                price=Decimal("95000"),
                trade_action=TradeAction.BUY,
                metadata={"time_in_force": "day"},
            )
        )
        crypto_body = json.loads(mock_exec.call_args[0][0].data.decode("utf-8"))
        assert crypto_body["symbol"] == "BTC/USD"
        assert crypto_body["time_in_force"] == "gtc"
        assert "extended_hours" not in crypto_body

        self.service._client_to_venue_order_id.clear()
        mock_exec.side_effect = [
            {"id": "venue-999", "client_order_id": "client-999"},
            {},
        ]
        self.service.execute(self.service.builder().cancel_order("client-999"))
        cancel_req = mock_exec.call_args_list[-1][0][0]
        assert cancel_req.get_method() == "DELETE"
        assert cancel_req.full_url.endswith("/v2/orders/venue-999")

    @patch("src.exchange.clients.alpaca.alpaca_rest_service.RequestHelper.execute_request")
    def test_instrument_metadata_404_returns_none_and_reload_switches_mode(
            self, mock_exec: MagicMock
    ) -> None:
        mock_exec.side_effect = [
            ExchangeRequestError("not found", http_status=404),
            ExchangeRequestError("not found", http_status=404),
        ]
        assert (
            self.service.execute(self.service.builder().instrument_metadata("FAKE_USD"))
            is None
        )

        self.service.reload_credentials(
            ResolvedExchangeCredentials(
                provider=ExchangeProvidersEnum.ALPACA.value,
                api_key="live-key",
                secret_key="live-secret",
                extra_config={
                    "trading_mode": "live",
                    "data_feed": "sip",
                    "maker_fee_pct": "0.01",
                    "taker_fee_pct": "0.02",
                },
                source="database",
            )
        )
        mock_exec.side_effect = None
        mock_exec.return_value = {"currency": "USD", "cash": "100"}
        self.service.execute(self.service.builder().account_summary())
        assert mock_exec.call_args[0][0].full_url.startswith(
            "https://api.alpaca.markets/v2/account"
        )
        fees = self.service.execute(self.service.builder().account_fees())
        assert fees.maker_fee_pct == Decimal("0.01")
        assert fees.taker_fee_pct == Decimal("0.02")

    def test_builder_rejects_uninitialized_build_request(self) -> None:
        with self.assertRaises(RuntimeError):
            AlpacaRestBuilder().build_request("https://paper-api.alpaca.markets")

    def test_rewrite_for_asset_class_candles_preserves_ticker_symbol(self) -> None:
        builder = AlpacaRestBuilder().candles("MYCOIN_USD", Timeframe.HOUR1, limit=10)
        builder.rewrite_for_asset_class("MYCOIN_USD", "crypto")
        endpoint = builder.get_endpoint()
        assert endpoint is not None
        assert endpoint.path == "/v1beta3/crypto/us/bars"
        assert builder.get_params()["symbols"] == "MYCOIN/USD"
        assert builder.get_params()["_ticker_symbol"] == "MYCOIN_USD"

        equity_builder = AlpacaRestBuilder().candles("BTC_USD", Timeframe.DAY1, limit=5)
        equity_builder.rewrite_for_asset_class("BTC_USD", "us_equity")
        eq_endpoint = equity_builder.get_endpoint()
        assert eq_endpoint is not None
        assert eq_endpoint.path == "/v2/stocks/bars"
        assert equity_builder.get_params()["symbols"] == "BTC"
        assert equity_builder.get_params()["_ticker_symbol"] == "BTC_USD"

    @patch("src.exchange.clients.alpaca.alpaca_rest_service.RequestHelper.execute_request")
    def test_discovers_unlisted_crypto_pair_before_routing(
            self, mock_exec: MagicMock
    ) -> None:
        mock_exec.side_effect = [
            ExchangeRequestError("not found", http_status=404),
            {"symbol": "BONK/USD", "class": "crypto", "status": "active"},
            {
                "snapshots": {
                    "BONK/USD": {
                        "latestTrade": {"p": 0.000025, "t": "2026-01-15T15:30:00Z"},
                    }
                }
            },
            {"bars": []},
            {"id": "venue-bonk", "client_order_id": "client-bonk"},
            [],
        ]

        md = self.service.execute(self.service.builder().market_data("BONK_USD"))
        assert md is not None
        assert md.close_price == Decimal("0.000025")
        assert mock_exec.call_args_list[0][0][0].full_url.endswith("/v2/assets/BONK")
        assert mock_exec.call_args_list[1][0][0].full_url.endswith(
            "/v2/assets/BONK%2FUSD"
        )
        assert "/v1beta3/crypto/us/snapshots" in mock_exec.call_args_list[2][0][0].full_url

        self.service.execute(
            self.service.builder().candles("BONK_USD", Timeframe.HOUR1, limit=5)
        )
        assert "/v1beta3/crypto/us/bars" in mock_exec.call_args_list[3][0][0].full_url

        self.service.execute(
            self.service.builder().create_order(
                uuid="client-bonk",
                ticker_symbol="BONK_USD",
                quantity="1000",
                price=Decimal("0.00002"),
                trade_action=TradeAction.BUY,
                metadata={"time_in_force": "day"},
            )
        )
        order_body = json.loads(mock_exec.call_args_list[4][0][0].data.decode("utf-8"))
        assert order_body["symbol"] == "BONK/USD"
        assert order_body["time_in_force"] == "gtc"

        self.service.execute(self.service.builder().get_open_orders("BONK_USD"))
        assert "symbols=BONK%2FUSD" in mock_exec.call_args_list[5][0][0].full_url

        fees = self.service.execute(self.service.builder().instrument_fees("BONK_USD"))
        assert fees.maker_fee_pct == Decimal("0.15")
        assert fees.taker_fee_pct == Decimal("0.25")
        assert mock_exec.call_count == 6

    @patch("src.exchange.clients.alpaca.alpaca_rest_service.RequestHelper.execute_request")
    def test_send_request_snapshots_credentials_and_base_url_atomically(
            self, mock_exec: MagicMock
    ) -> None:
        mock_exec.return_value = {"status": "ACTIVE"}
        builder = self.service.builder().account_summary()
        original_sign = builder.sign

        def sign_with_concurrent_reload(
                api_key: str, secret_key: str
        ) -> AlpacaRestBuilder:
            self.service.reload_credentials(
                ResolvedExchangeCredentials(
                    provider=ExchangeProvidersEnum.ALPACA.value,
                    api_key="live-key",
                    secret_key="live-secret",
                    extra_config={"trading_mode": "live", "data_feed": "sip"},
                    source="database",
                )
            )
            return original_sign(api_key, secret_key)

        builder.sign = sign_with_concurrent_reload  # type: ignore[method-assign]
        self.service.execute(builder)
        sent_req = mock_exec.call_args[0][0]
        assert sent_req.full_url.startswith(
            "https://paper-api.alpaca.markets/v2/account"
        )
        headers_lower = {k.lower(): v for k, v in sent_req.header_items()}
        assert headers_lower["apca-api-key-id"] == "alpaca-key"
        assert headers_lower["apca-api-secret-key"] == "alpaca-secret"


class TestAlpacaWebSocketService(unittest.IsolatedAsyncioTestCase):
    def _build_service(self) -> AlpacaWebSocketService:
        cred_manager = MagicMock()
        cred_manager.resolve_credentials.return_value = ResolvedExchangeCredentials(
            provider=ExchangeProvidersEnum.ALPACA.value,
            api_key="alpaca-ws-key",
            secret_key="alpaca-ws-secret",
            extra_config={"trading_mode": "paper", "data_feed": "iex"},
            source="database",
        )
        rest_service = AlpacaRestService(
            provider=ExchangeProvidersEnum.ALPACA.value,
            credential_manager=cred_manager,
        )
        return AlpacaWebSocketService(
            provider=ExchangeProvidersEnum.ALPACA.value,
            rest_service=rest_service,
        )

    async def test_decodes_binary_trade_updates_and_emits_orders(self) -> None:
        service = self._build_service()
        builder = service.builder().order_update("AAPL_USD")
        sub_data = builder.get_subscription_data()
        service.subscribe(builder)
        callback = MagicMock()
        service._callback = callback
        service._loop = MagicMock(is_running=MagicMock(return_value=False))

        auth_frame = json.dumps(
            {"stream": "authorization", "data": {"status": "authorized"}}
        ).encode("utf-8")
        auth_cb = MagicMock()
        service.set_auth_result_callback(auth_cb)
        service._handle_trading_frame(auth_frame)
        auth_cb.assert_called_once_with("ALPACA", True, 0, "authorized")

        trade_frame = json.dumps(
            {
                "stream": "trade_updates",
                "data": {
                    "event": "fill",
                    "order": {
                        "id": "v1",
                        "client_order_id": "c1",
                        "symbol": "AAPL",
                        "side": "buy",
                        "qty": "5",
                        "limit_price": "180.00",
                        "filled_avg_price": "179.95",
                        "status": "filled",
                        "created_at": "2026-01-15T15:30:00Z",
                        "filled_at": "2026-01-15T15:30:02Z",
                    },
                },
            }
        ).encode("utf-8")
        service._handle_trading_frame(trade_frame)
        callback.assert_called_once()
        provider, visibility, wrapped = callback.call_args[0]
        assert provider == "ALPACA"
        assert visibility == SubscriptionVisibility.PRIVATE
        assert sub_data.matches(wrapped) is True
        orders = sub_data.parse(wrapped)
        assert len(orders) == 1
        assert orders[0].uuid == "c1"
        assert orders[0].status == OrderStatus.COMPLETED

    async def test_data_frames_emit_ticker_and_1m_candles(self) -> None:
        service = self._build_service()
        ticker_sub = service.builder().market_data("AAPL_USD").get_subscription_data()
        candle_sub = (
            service.builder()
            .candles("AAPL_USD", Timeframe.MIN1)
            .get_subscription_data()
        )
        service.subscribe(service.builder().market_data("AAPL_USD"))
        service.subscribe(service.builder().candles("AAPL_USD", Timeframe.MIN1))
        callback = MagicMock()
        service._callback = callback

        bar_frame = json.dumps(
            [
                {
                    "T": "b",
                    "S": "AAPL",
                    "o": 180.0,
                    "h": 181.0,
                    "l": 179.5,
                    "c": 180.75,
                    "v": 500,
                    "t": "2026-01-15T15:31:00Z",
                }
            ]
        )
        service._handle_data_frame(bar_frame)
        assert callback.call_count == 2
        ticker_msg = callback.call_args_list[0][0][2]
        candle_msg = callback.call_args_list[1][0][2]
        assert ticker_sub.parse(ticker_msg).close_price == Decimal("180.75")
        parsed_candles = candle_sub.parse(candle_msg)
        assert len(parsed_candles) == 1
        assert parsed_candles[0].close == Decimal("180.75")

    async def test_polls_balance_and_skips_ticker_poll_when_ws_connected(self) -> None:
        service = self._build_service()
        sub_data = service.builder().market_data("AAPL_USD").get_subscription_data()
        service._connected_streams.add("stock")
        service._is_running = True
        service._rest_service.execute_raw = MagicMock()

        async def stop_loop(_seconds: float) -> None:
            service._is_running = False

        with patch("asyncio.sleep", side_effect=stop_loop):
            await service._poll_subscription(sub_data)
        service._rest_service.execute_raw.assert_not_called()

        service._is_running = True
        bal_sub = service.builder().account_balance().get_subscription_data()
        callback = MagicMock()
        service._callback = callback
        service._rest_service.execute_raw = MagicMock(
            return_value={"account": {"currency": "USD", "cash": "2500"}, "positions": []}
        )
        with patch("asyncio.sleep", side_effect=AsyncMock(side_effect=stop_loop)):
            await service._poll_subscription(bal_sub)
        callback.assert_called_once()
        balances = bal_sub.parse(callback.call_args[0][2])
        assert balances[0].available_balance == Decimal("2500")

    def test_disconnect_stops_event_loop_cleanly_without_pending_tasks(self) -> None:
        service = self._build_service()
        thread_errors: list[BaseException] = []
        original_excepthook = threading.excepthook

        def capture_excepthook(args: threading.ExceptHookArgs) -> None:
            if args.exc_value is not None:
                thread_errors.append(args.exc_value)

        threading.excepthook = capture_excepthook
        try:
            service.connect(lambda *_args: None)
            time.sleep(0.2)
            service.disconnect()
            assert service._thread is not None
            assert not service._thread.is_alive()
            assert service._loop is None
            assert service._shutdown_event is None
            assert not thread_errors
        finally:
            threading.excepthook = original_excepthook

    async def test_trading_ws_waits_for_authorization_before_listen(self) -> None:
        service = self._build_service()
        service.subscribe(service.builder().order_update("AAPL_USD"))
        service._is_running = True
        auth_cb = MagicMock()
        service.set_auth_result_callback(auth_cb)

        sent_frames: list[dict[str, object]] = []
        ws_ok = MagicMock()

        async def ok_send(raw: str) -> None:
            sent_frames.append(json.loads(raw))

        ws_ok.send = AsyncMock(side_effect=ok_send)
        ws_ok.recv = AsyncMock(
            return_value=json.dumps(
                {"stream": "authorization", "data": {"status": "authorized"}}
            )
        )
        await service._authenticate_trading_socket(ws_ok, "k", "s")
        assert sent_frames == [{"action": "auth", "key": "k", "secret": "s"}]
        auth_cb.assert_called_once_with("ALPACA", True, 0, "authorized")

        ws_fail = MagicMock()
        ws_fail.send = AsyncMock()
        ws_fail.recv = AsyncMock(
            return_value=json.dumps(
                {"stream": "authorization", "data": {"status": "unauthorized"}}
            )
        )
        with self.assertRaises(RuntimeError):
            await service._authenticate_trading_socket(ws_fail, "k", "bad")

    async def test_data_ws_waits_for_connected_then_authenticated(self) -> None:
        service = self._build_service()
        service._is_running = True

        events: list[tuple[str, object]] = []
        recv_frames = iter(
            [
                json.dumps([{"T": "success", "msg": "connected"}]),
                json.dumps([{"T": "success", "msg": "authenticated"}]),
            ]
        )
        ws_ok = MagicMock()

        async def ok_recv() -> str:
            frame = next(recv_frames)
            events.append(("recv", json.loads(frame)))
            return frame

        async def ok_send(raw: str) -> None:
            events.append(("send", json.loads(raw)))

        ws_ok.recv = AsyncMock(side_effect=ok_recv)
        ws_ok.send = AsyncMock(side_effect=ok_send)
        await service._authenticate_data_socket(ws_ok, "k", "s")
        assert events == [
            ("recv", [{"T": "success", "msg": "connected"}]),
            ("send", {"action": "auth", "key": "k", "secret": "s"}),
            ("recv", [{"T": "success", "msg": "authenticated"}]),
        ]

        ws_conn_err = MagicMock()
        ws_conn_err.send = AsyncMock()
        ws_conn_err.recv = AsyncMock(
            return_value=json.dumps(
                [{"T": "error", "code": 406, "msg": "connection limit exceeded"}]
            )
        )
        with self.assertRaises(RuntimeError):
            await service._authenticate_data_socket(ws_conn_err, "k", "s")
        ws_conn_err.send.assert_not_awaited()

        ws_fail = MagicMock()
        ws_fail.send = AsyncMock()
        ws_fail.recv = AsyncMock(
            side_effect=[
                json.dumps([{"T": "success", "msg": "connected"}]),
                json.dumps([{"T": "error", "code": 402, "msg": "auth failed"}]),
            ]
        )
        with self.assertRaises(RuntimeError):
            await service._authenticate_data_socket(ws_fail, "k", "bad")

    async def test_unsubscribe_sends_frame_only_when_last_symbol_sub_removed(
            self,
    ) -> None:
        service = self._build_service()
        stock_ws = MagicMock()
        trading_ws = MagicMock()

        ticker_builder = service.builder().market_data("AAPL_USD")
        candle_builder = service.builder().candles("AAPL_USD", Timeframe.MIN1)
        order_builder = service.builder().order_update("AAPL_USD")
        service.subscribe(ticker_builder)
        service.subscribe(candle_builder)
        service.subscribe(order_builder)

        service._loop = MagicMock(is_running=MagicMock(return_value=True))
        service._active_sockets["stock"] = stock_ws
        service._active_sockets["trading"] = trading_ws

        def fake_schedule(coro: object, _target_loop: object) -> MagicMock:
            coro.close()  # type: ignore[union-attr]
            return MagicMock()

        async def record_send(_ws: object, _frame: dict[str, object]) -> None:
            return None

        with patch.object(service, "_send_ws_frame", side_effect=record_send) as mock_send:
            with patch(
                "src.exchange.clients.alpaca.alpaca_websocket_service.asyncio.run_coroutine_threadsafe",
                side_effect=fake_schedule,
            ):
                service.unsubscribe(ticker_builder)
                mock_send.assert_not_called()

                service.unsubscribe(candle_builder)
                mock_send.assert_called_once_with(
                    stock_ws,
                    {
                        "action": "unsubscribe",
                        "trades": ["AAPL"],
                        "quotes": ["AAPL"],
                        "bars": ["AAPL"],
                    },
                )

                mock_send.reset_mock()
                service.unsubscribe(order_builder)
                mock_send.assert_called_once_with(
                    trading_ws,
                    {"action": "listen", "data": {"streams": []}},
                )
