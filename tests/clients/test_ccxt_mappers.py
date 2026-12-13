from decimal import Decimal
from api.interfaces.trade_action import OrderStatus, TradeAction
from src.exchange.clients.ccxt.ccxt_mapper import (
    CCXTAccountBalanceMapper,
    CCXTFeesMapper,
    CCXTInstrumentMetadataMapper,
    CCXTOrderMapper,
    CCXTTickerMapper,
)


class TestCCXTTickerMapper:
    def test_bid_price_mapped_correctly(self):
        source = {
            "baseVolume": 100,
            "high": 51000,
            "low": 49000,
            "close": 50000,
            "bid": 49990.5,
            "ask": 50010.5,
            "timestamp": 1600000000000,
        }
        market_data = CCXTTickerMapper().map(source)
        assert market_data.bid_price == Decimal("49990.5")

    def test_ask_price_mapped_correctly(self):
        source = {
            "baseVolume": 100,
            "high": 51000,
            "low": 49000,
            "close": 50000,
            "bid": 49990.5,
            "ask": 50010.5,
            "timestamp": 1600000000000,
        }
        market_data = CCXTTickerMapper().map(source)
        assert market_data.ask_price == Decimal("50010.5")

    def test_bid_price_none_when_absent(self):
        source = {
            "baseVolume": 100,
            "high": 51000,
            "low": 49000,
            "close": 50000,
            "timestamp": 1600000000000,
        }
        market_data = CCXTTickerMapper().map(source)
        assert market_data.bid_price is None

    def test_ask_price_none_when_absent(self):
        source = {
            "baseVolume": 100,
            "high": 51000,
            "low": 49000,
            "close": 50000,
            "timestamp": 1600000000000,
        }
        market_data = CCXTTickerMapper().map(source)
        assert market_data.ask_price is None


class TestCCXTRevolutXMappers:
    def test_account_balance_mapper_handles_unified_revolutx_payload(self) -> None:
        source = {
            "info": [
                {"currency": "BTC", "available": "1.25", "reserved": "0.10", "total": "1.35"},
                {"currency": "USD", "available": "0", "reserved": "0", "total": "0"},
            ],
            "free": {"BTC": 1.25, "USD": 0.0, "EUR": 500.0},
        }
        balances = CCXTAccountBalanceMapper().map(source)
        assert [(b.currency, b.available_balance) for b in balances] == [
            ("BTC", Decimal("1.25")),
            ("EUR", Decimal("500.0")),
        ]

    def test_account_balance_mapper_preserves_legacy_binance_info_fallback(self) -> None:
        source = {
            "info": {
                "balances": [
                    {"asset": "USDT", "free": "250.5"},
                    {"asset": "ETH", "free": "0"},
                ]
            }
        }
        balances = CCXTAccountBalanceMapper().map(source)
        assert len(balances) == 1
        assert balances[0].currency == "USDT"
        assert balances[0].available_balance == Decimal("250.5")

    def test_order_mapper_handles_revolutx_minimal_create_order_response(self) -> None:
        source = {
            "id": "venue-uuid-1",
            "clientOrderId": "client-uuid-1",
            "symbol": "BTC/USD",
            "side": "buy",
            "type": "limit",
            "price": None,
            "amount": None,
            "timestamp": None,
            "status": "open",
            "fee": None,
            "average": None,
        }
        order = CCXTOrderMapper("CCXT_REVOLUTX").map(source)
        assert order.uuid == "client-uuid-1"
        assert order.provider_name == "CCXT_REVOLUTX"
        assert order.price == Decimal("0")
        assert order.quantity == "0"
        assert order.created_time == 0.0
        assert order.status == OrderStatus.PENDING
        assert order.trade_action == TradeAction.BUY

    def test_instrument_metadata_and_fees_mappers_for_revolutx(self) -> None:
        market = {
            "symbol": "BTC/USD",
            "precision": {"amount": 1e-07, "price": 0.01},
            "limits": {
                "amount": {"min": 1e-07, "max": 1000.0},
                "cost": {"min": 0.01, "max": None},
                "price": {"min": None, "max": None},
            },
            "maker": 0.0,
            "taker": 0.0009,
        }
        meta = CCXTInstrumentMetadataMapper("CCXT_REVOLUTX").map(market)
        assert meta is not None
        assert meta.symbol == "BTC_USD"
        assert meta.quantity_precision == 7
        assert meta.price_precision == 2
        assert meta.min_notional == Decimal("0.01")

        fees = CCXTFeesMapper().map(market)
        assert fees is not None
        assert fees.maker_fee_pct == Decimal("0")
        assert fees.taker_fee_pct == Decimal("0.09")
