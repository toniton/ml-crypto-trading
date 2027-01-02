from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from api.interfaces.instrument_config import (
    InstrumentConfig,
    OrderTimeInForce,
    SecurityType,
)
from api.interfaces.timeframe import Timeframe
from api.interfaces.trade_action import OrderStatus, TradeAction
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.ibkr.ibkr_contract_resolver import IBKRContractResolver
from src.exchange.clients.ibkr.ibkr_mappers import (
    IBKRAccountBalanceMapper,
    IBKRCandleMapper,
    IBKRInstrumentMetadataMapper,
    IBKRMarketDataMapper,
    IBKRNumberHelper,
    IBKROrderMapper,
)
from src.exchange.clients.ibkr.ibkr_rest_service import IBKRRestService
from src.exchange.clients.ibkr.ibkr_session import (
    IBKRConnectionSettings,
    IBKRGatewayState,
    IBKRHistoricalPacer,
    IBKRSessionManager,
    IBKRSessionRegistry,
)
from src.exchange.clients.ibkr.ibkr_timeframe import IBKRTimeframeMapper
from src.exchange.clients.ibkr.ibkr_websocket_service import IBKRWebSocketService
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum


class _FakeEvent:
    def __init__(self) -> None:
        self.handlers: list = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def emit(self, *args, **kwargs) -> None:
        for handler in list(self.handlers):
            handler(*args, **kwargs)


class _FakeIB:
    def __init__(self) -> None:
        self.errorEvent = _FakeEvent()
        self.disconnectedEvent = _FakeEvent()
        self.pendingTickersEvent = _FakeEvent()
        self.orderStatusEvent = _FakeEvent()
        self.execDetailsEvent = _FakeEvent()
        self.accountValueEvent = _FakeEvent()
        self.positionEvent = _FakeEvent()
        self._connected = False
        self.client = MagicMock()
        self.client.serverVersion.return_value = 178
        self.reqMarketDataType = MagicMock()
        self.reqContractDetailsAsync = AsyncMock()
        self.reqHistoricalDataAsync = AsyncMock()
        self.reqCompletedOrdersAsync = AsyncMock(return_value=[])
        self.tickers = MagicMock(return_value=[])
        self.reqMktData = MagicMock()
        self.accountValues = MagicMock(return_value=[])
        self.positions = MagicMock(return_value=[])
        self.openTrades = MagicMock(return_value=[])
        self.placeOrder = MagicMock()
        self.cancelOrder = MagicMock()
        self.cancelMktData = MagicMock()
        self.cancelHistoricalData = MagicMock()

    def isConnected(self) -> bool:
        return self._connected

    async def connectAsync(self, **_kwargs) -> None:
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False


class TestIBKRTimeframeMapper:
    def test_maps_all_supported_timeframes(self) -> None:
        assert IBKRTimeframeMapper.to_bar_size_setting(Timeframe.MIN1) == "1 min"
        assert IBKRTimeframeMapper.to_bar_size_setting(Timeframe.MIN5) == "5 mins"
        assert IBKRTimeframeMapper.to_bar_size_setting(Timeframe.HOUR1) == "1 hour"
        assert IBKRTimeframeMapper.to_bar_size_setting(Timeframe.HOUR12) == "8 hours"
        assert IBKRTimeframeMapper.to_bar_size_setting(Timeframe.DAY1) == "1 day"
        assert IBKRTimeframeMapper.to_bar_size_setting(Timeframe.DAY7) == "1 W"
        assert IBKRTimeframeMapper.to_bar_size_setting(Timeframe.MON1) == "1 M"

    def test_builds_compliant_duration_strings(self) -> None:
        assert IBKRTimeframeMapper.build_duration_str(300, Timeframe.MIN1) == "300 S"
        assert IBKRTimeframeMapper.build_duration_str(86400 * 3, Timeframe.HOUR1) == "3 D"
        assert IBKRTimeframeMapper.build_duration_str(86400 * 400, Timeframe.DAY1) == "2 Y"


class TestIBKRContractResolver:
    def test_infers_stock_and_forex_contracts(self) -> None:
        resolver = IBKRContractResolver()
        stk_contract, stk_type = resolver.build_contract("AAPL_USD")
        assert stk_type == SecurityType.STK
        assert stk_contract.symbol == "AAPL"
        assert stk_contract.exchange == "SMART"
        assert stk_contract.currency == "USD"

        fx_contract, fx_type = resolver.build_contract("EUR_USD")
        assert fx_type == SecurityType.CASH
        assert fx_contract.symbol == "EUR"
        assert fx_contract.currency == "USD"
        assert fx_contract.exchange == "IDEALPRO"

    def test_respects_explicit_instrument_config(self) -> None:
        resolver = IBKRContractResolver()
        cfg = InstrumentConfig(
            sec_type=SecurityType.STK,
            routing_exchange="SMART",
            primary_exchange="NASDAQ",
            allow_extended_hours=True,
            order_tif=OrderTimeInForce.DAY,
        )
        resolver.register_config("MSFT_USD", cfg)
        contract, sec_type = resolver.build_contract("msft/usd")
        assert sec_type == SecurityType.STK
        assert contract.primaryExchange == "NASDAQ"
        assert resolver.what_to_show(sec_type) == "TRADES"
        assert resolver.what_to_show(SecurityType.CASH) == "MIDPOINT"

    def test_rejects_fractional_with_gtc(self) -> None:
        with pytest.raises(ValueError, match="fractional"):
            InstrumentConfig(
                sec_type=SecurityType.STK,
                order_tif=OrderTimeInForce.GTC,
                allow_fractional=True,
            )


class TestIBKRMappers:
    def test_number_helper_guards_nan_and_unset_double(self) -> None:
        assert IBKRNumberHelper.to_decimal(math.nan) is None
        assert IBKRNumberHelper.to_decimal(1.7976931348623157e308) is None
        assert IBKRNumberHelper.to_decimal(True) is None
        assert IBKRNumberHelper.to_decimal(12.5) == Decimal("12.5")
        assert IBKRNumberHelper.precision_from_step(Decimal("0.0001")) == 4

    def test_market_data_mapper_falls_back_from_nan_last_to_midpoint(self) -> None:
        ticker = SimpleNamespace(
            bid=100.0,
            ask=100.2,
            last=math.nan,
            close=99.5,
            high=math.nan,
            low=math.nan,
            volume=math.nan,
            time=datetime(2026, 5, 1, 14, 0, 0, tzinfo=timezone.utc),
            marketPrice=lambda: math.nan,
        )
        result = IBKRMarketDataMapper().map(ticker)
        assert result.close_price == Decimal("99.5")
        assert result.bid_price == Decimal("100.0")
        assert result.ask_price == Decimal("100.2")
        assert result.volume == Decimal("0")

    def test_candle_mapper_handles_date_and_datetime(self) -> None:
        bars = [
            SimpleNamespace(
                date=datetime(2026, 5, 1, 14, 30, tzinfo=timezone.utc),
                open=180.0,
                high=182.0,
                low=179.0,
                close=181.5,
                volume=1000,
            ),
            SimpleNamespace(
                date=date(2026, 5, 2),
                open=181.5,
                high=183.0,
                low=180.0,
                close=182.0,
                volume=2000,
            ),
        ]
        candles = IBKRCandleMapper().map(bars)
        assert len(candles) == 2
        assert candles[0].close == Decimal("181.5")
        assert candles[1].start_time > candles[0].start_time

    def test_account_balance_mapper_synthesizes_cash_and_long_positions(self) -> None:
        payload = {
            "account_values": [
                SimpleNamespace(
                    account="DU123", tag="AvailableFunds", currency="USD", value="5000.50"
                ),
                SimpleNamespace(
                    account="DU123", tag="SettledCash", currency="USD", value="3000.00"
                ),
                SimpleNamespace(
                    account="DU123", tag="AvailableFunds", currency="BASE", value="9999"
                ),
            ],
            "positions": [
                SimpleNamespace(
                    account="DU123",
                    contract=SimpleNamespace(symbol="AAPL"),
                    position=10,
                ),
                SimpleNamespace(
                    account="DU123",
                    contract=SimpleNamespace(symbol="TSLA"),
                    position=-2,
                ),
            ],
        }
        balances = IBKRAccountBalanceMapper(
            use_settled_cash=True, account_id="DU123"
        ).map(payload)
        mapped = {b.currency: b.available_balance for b in balances}
        assert mapped == {
            "AAPL": Decimal("10"),
            "TSLA": Decimal("0"),
            "USD": Decimal("3000.00"),
        }

    def test_order_mapper_extracts_uuid_status_and_real_commission(self) -> None:
        trade = SimpleNamespace(
            order=SimpleNamespace(
                orderRef="order-uuid-42",
                permId=9001,
                orderId=12,
                action="BUY",
                lmtPrice=185.25,
                totalQuantity=10,
            ),
            orderStatus=SimpleNamespace(status="Filled", avgFillPrice=185.10),
            contract=SimpleNamespace(symbol="AAPL", currency="USD"),
            fills=[
                SimpleNamespace(
                    execution=SimpleNamespace(
                        time=datetime(2026, 5, 1, 15, 0, tzinfo=timezone.utc)
                    ),
                    commissionReport=SimpleNamespace(commission=1.05),
                ),
                SimpleNamespace(
                    execution=SimpleNamespace(
                        time=datetime(2026, 5, 1, 15, 0, 1, tzinfo=timezone.utc)
                    ),
                    commissionReport=SimpleNamespace(commission=1.7976931348623157e308),
                ),
            ],
            log=[SimpleNamespace(time=datetime(2026, 5, 1, 14, 59, tzinfo=timezone.utc))],
        )
        order = IBKROrderMapper().map(trade)
        assert order.uuid == "order-uuid-42"
        assert order.ticker_symbol == "AAPL_USD"
        assert order.status == OrderStatus.COMPLETED
        assert order.fill_price == Decimal("185.1")
        assert order.fees == Decimal("1.05")

    def test_instrument_metadata_mapper_defaults_whole_shares(self) -> None:
        details = SimpleNamespace(
            contract=SimpleNamespace(symbol="AAPL", currency="USD"),
            minTick=0.01,
            minSize=0,
            sizeIncrement=0,
        )
        meta = IBKRInstrumentMetadataMapper().map(details)
        assert meta is not None
        assert meta.symbol == "AAPL_USD"
        assert meta.price_precision == 2
        assert meta.min_quantity == Decimal("1")
        assert meta.quantity_precision == 0


class TestIBKRSessionAndServices:
    def teardown_method(self) -> None:
        IBKRSessionRegistry.clear()

    def test_info_status_codes_are_ignored_and_1101_triggers_resubscribe(self) -> None:
        fake_ib = _FakeIB()
        session = IBKRSessionManager(
            settings=IBKRConnectionSettings(host="127.0.0.1", port=4002),
            ib_factory=lambda: fake_ib,
        )
        errors: list = []
        reconnects: list = []
        resubscribes: list = []
        session.add_error_callback(lambda ex, op, err: errors.append((ex, op, err)))
        session.add_reconnect_callback(lambda: reconnects.append(True))
        session.add_resubscribe_callback(lambda: resubscribes.append(True))

        session._handle_ib_error(-1, 2104, "Market data farm connection is OK")
        session._handle_ib_error(-1, 2106, "HMDS data farm connection is OK")
        session._handle_ib_error(-1, 2158, "Sec-def data farm connection is OK")
        assert errors == []

        session._handle_ib_error(-1, 1100, "Connectivity lost")
        assert session.state == IBKRGatewayState.RECONNECTING
        assert len(errors) == 1

        session._handle_ib_error(-1, 1101, "Connectivity restored - data lost")
        assert session.state == IBKRGatewayState.CONNECTED
        assert len(reconnects) == 1
        assert len(resubscribes) == 1

    def test_reauth_required_after_grace_window(self) -> None:
        session = IBKRSessionManager(
            settings=IBKRConnectionSettings(host="127.0.0.1", port=4002),
            reauth_grace_seconds=0.0,
        )
        auth_events: list = []
        session.add_auth_result_callback(
            lambda ex, ok, code, msg: auth_events.append((ex, ok, code, msg))
        )
        session._handle_disconnect_failure(ConnectionRefusedError("refused"), attempt=3)
        assert session.state == IBKRGatewayState.REAUTH_REQUIRED
        assert auth_events[0][1] is False
        assert auth_events[0][2] == 1100

    def test_historical_pacer_enforces_limit_and_dedup(self) -> None:
        pacer = IBKRHistoricalPacer(max_requests=2, window_seconds=60.0, dedup_ttl_seconds=15.0)
        assert pacer.acquire_wait_seconds() == 0.0
        assert pacer.acquire_wait_seconds() == 0.0
        assert pacer.acquire_wait_seconds() > 0.0

        pacer.put_cached(("k",), ["bar"])
        hit, val = pacer.get_cached(("k",))
        assert hit is True
        assert val == ["bar"]

    def test_rest_service_places_tracks_and_cancels_orders(self) -> None:
        fake_ib = _FakeIB()
        contract = SimpleNamespace(symbol="AAPL", currency="USD", conId=265598)
        details = SimpleNamespace(
            contract=contract, minTick=0.01, minSize=1, sizeIncrement=1
        )
        fake_ib.reqContractDetailsAsync.return_value = [details]

        placed_trade = SimpleNamespace(
            order=SimpleNamespace(
                orderRef="u-1", orderId=77, permId=5001, action="BUY", lmtPrice=150.12, totalQuantity=2
            ),
            orderStatus=SimpleNamespace(status="Submitted", avgFillPrice=0.0),
            contract=contract,
            fills=[],
            log=[],
        )
        fake_ib.placeOrder.return_value = placed_trade
        fake_ib.openTrades.return_value = [placed_trade]

        session = IBKRSessionManager(
            provider=ExchangeProvidersEnum.INTERACTIVE_BROKERS.value,
            settings=IBKRConnectionSettings(host="127.0.0.1", port=4002),
            ib_factory=lambda: fake_ib,
        )
        service = IBKRRestService(session_manager=session)
        try:
            service.execute(
                service.builder().create_order(
                    uuid="u-1",
                    ticker_symbol="AAPL_USD",
                    quantity="2",
                    price=Decimal("150.124"),
                    trade_action=TradeAction.BUY,
                )
            )
            assert session.resolve_order_id("u-1") == 77
            assert session.resolve_uuid(perm_id=5001) == "u-1"

            open_orders = service.execute(service.builder().get_open_orders("AAPL_USD"))
            assert len(open_orders) == 1
            assert open_orders[0].uuid == "u-1"

            service.execute(service.builder().cancel_order("u-1"))
            fake_ib.cancelOrder.assert_called_once_with(placed_trade.order)

            fees = service.execute(service.builder().account_fees())
            assert fees.taker_fee_pct == Decimal("0.05")
        finally:
            session.disconnect()

    def test_rest_and_ws_services_share_registry_session_and_reload(self) -> None:
        rest = IBKRRestService()
        ws = IBKRWebSocketService()
        assert rest.session_manager is ws.session_manager

        rest.reload_credentials(
            ResolvedExchangeCredentials(
                provider=ExchangeProvidersEnum.INTERACTIVE_BROKERS.value,
                extra_config={
                    "host": "ib-gateway-tenant.internal",
                    "port": 4001,
                    "client_id": 7,
                    "trading_mode": "live",
                    "managed_sidecar": True,
                },
                source="env",
            )
        )
        snap = IBKRSessionRegistry.get_status_snapshot()
        assert snap is not None
        assert snap["host"] == "ib-gateway-tenant.internal"
        assert snap["port"] == 4001
        assert snap["trading_mode"] == "live"
        assert snap["managed_sidecar"] is True
