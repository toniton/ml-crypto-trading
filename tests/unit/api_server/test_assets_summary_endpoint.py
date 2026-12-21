from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import yaml

from api.interfaces.market_data import MarketData
from api.interfaces.order import Order
from api.interfaces.trade_action import OrderStatus, TradeAction
from src.agent import AgentGateway
from src.core.interfaces.trading_engine_proxy import AssetRuntimeSnapshot
from src.database.repositories.providers.postgres_order_repository import PostgresOrderRepository
from src.events.message_event_bus import MessageEventBus
from src.llm.dynamic_llm_adapter import DynamicLlmAdapter
from src.recorder.market_data_store import MarketDataStore
from src.retention.manager import RetentionManager
from src.server.app import ChatApp
from src.server.services.asset_performance_service import AssetPerformanceService
from src.vcs.application.service import VCSService
from tests.unit.api_server.helpers import (
    make_db_manager,
    make_test_llm_manager,
    make_test_trading_proxy,
)

SAMPLE_CONFIG = """
assets:
  - name: "Bitcoin"
    base_ticker_symbol: "BTC"
    quote_ticker_symbol: "USD"
    exchange: "CRYPTO_DOT_COM"
    min_quantity: 0.00005
    quote_decimals: 2
    quantity_decimals: 5
    candles_timeframe: "MIN1"
    schedule: 1
    consensus:
      buy: 1.3
      sell: 0.5
    strategies:
      - name: "CalmDipBuy"
        type: "DYNAMIC"
        action: "BUY"
        enabled: true
  - name: "Solana"
    base_ticker_symbol: "SOL"
    quote_ticker_symbol: "USD"
    exchange: "REVOLUT_X"
    min_quantity: 0.1
    quote_decimals: 3
    quantity_decimals: 2
    candles_timeframe: "MIN1"
    schedule: 1
    consensus:
      buy: 1.3
      sell: 0.5
    strategies: []
dynamic_quantity: "max(min_qty, eq * 0.1)"
"""


def _save_order(db_mgr, order: Order) -> None:
    with db_mgr.get_unit_of_work() as uow:
        repo = uow.get_repository(PostgresOrderRepository)
        repo.save(order)


class TestAssetsSummary:
    """Unit and endpoint tests for /api/v1/performance/assets/summary."""

    def test_calculate_assets_summary_realized_unrealized_and_fallbacks(self, tmp_path) -> None:
        db_mgr = make_db_manager(str(tmp_path / "summary.db"))
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=7)

        # BTC: 1 completed round trip (+100 realized) + 1 open buy lot (1 BTC @ 1000, mark 1100 -> +100 unrealized)
        _save_order(
            db_mgr,
            Order(
                uuid="btc-buy-1",
                provider_name="CRYPTO_DOT_COM",
                ticker_symbol="BTC_USD",
                price=Decimal("1000"),
                fill_price=Decimal("1000"),
                quantity="1",
                trade_action=TradeAction.BUY,
                status=OrderStatus.COMPLETED,
                fees=Decimal("0"),
                created_time=(now - timedelta(days=3)).timestamp(),
                executed_time=(now - timedelta(days=3)).timestamp(),
            ),
        )
        _save_order(
            db_mgr,
            Order(
                uuid="btc-sell-1",
                provider_name="CRYPTO_DOT_COM",
                ticker_symbol="BTC_USD",
                price=Decimal("1100"),
                fill_price=Decimal("1100"),
                quantity="1",
                trade_action=TradeAction.SELL,
                status=OrderStatus.COMPLETED,
                fees=Decimal("0"),
                created_time=(now - timedelta(days=2)).timestamp(),
                executed_time=(now - timedelta(days=2)).timestamp(),
            ),
        )
        _save_order(
            db_mgr,
            Order(
                uuid="btc-buy-2",
                provider_name="CRYPTO_DOT_COM",
                ticker_symbol="BTC_USD",
                price=Decimal("1000"),
                fill_price=Decimal("1000"),
                quantity="1",
                trade_action=TradeAction.BUY,
                status=OrderStatus.COMPLETED,
                fees=Decimal("0"),
                created_time=(now - timedelta(days=1)).timestamp(),
                executed_time=(now - timedelta(days=1)).timestamp(),
            ),
        )

        # MarketDataStore fallback price for SOL_USD (no engine snapshot)
        store = MarketDataStore(db_mgr)
        store.record(
            "SOL_USD",
            MarketData(
                volume=Decimal("10"),
                high_price=Decimal("155"),
                low_price=Decimal("145"),
                close_price=Decimal("150.25"),
                timestamp=now.timestamp(),
            ),
        )

        proxy = MagicMock()
        proxy.get_market_data_store.return_value = store
        proxy.list_monitored_assets.return_value = []
        proxy.get_asset_snapshot.side_effect = lambda sym: (
            AssetRuntimeSnapshot(
                ticker_symbol="BTC_USD",
                latest_price=1100.0,
                position_quantity=1.0,
                starting_balance=2000.0,
                available_balance=1000.0,
            )
            if sym == "BTC_USD"
            else None
        )

        service = AssetPerformanceService(db_mgr, trading_proxy=proxy)
        response = service.calculate_assets_summary(
            configured_assets=[
                {
                    "base_ticker_symbol": "BTC",
                    "quote_ticker_symbol": "USD",
                    "separator": "_",
                    "exchange": "CRYPTO_DOT_COM",
                    "quote_decimals": 2,
                    "strategies": [{"name": "CalmDipBuy", "enabled": True}],
                },
                {
                    "base_ticker_symbol": "SOL",
                    "quote_ticker_symbol": "USD",
                    "separator": "_",
                    "exchange": "REVOLUT_X",
                    "quote_decimals": 3,
                    "strategies": [],
                },
            ],
            period="7d",
            start=start,
            end=now,
        )

        assert response.period == "7d"
        assert len(response.assets) == 2

        btc = response.assets[0]
        assert btc.symbol == "BTC_USD"
        assert btc.latest_price == 1100.0
        assert btc.realized_pnl == 100.0
        assert btc.unrealized_pnl == 100.0
        assert btc.total_pnl == 200.0
        assert btc.pnl_pct == 10.0  # 200 / 2000 * 100
        assert btc.trades_count == 1
        assert btc.has_open_position is True
        assert btc.is_track_only is False

        sol = response.assets[1]
        assert sol.symbol == "SOL_USD"
        assert sol.latest_price == 150.25
        assert sol.quote_decimals == 3
        assert sol.trades_count == 0
        assert sol.pnl_pct is None
        assert sol.is_track_only is True

    def test_summary_endpoint_not_shadowed_and_validates_period(self, tmp_path) -> None:
        db_mgr = make_db_manager(str(tmp_path / "summary_route.db"))
        vcs = VCSService(db_mgr)
        vcs.seed_if_empty(yaml.safe_load(SAMPLE_CONFIG), author="test", message="seed")
        llm_manager = make_test_llm_manager(db_mgr)
        agent = AgentGateway(DynamicLlmAdapter(llm_manager), vcs=vcs)
        app = ChatApp.create(
            trading_proxy=make_test_trading_proxy(market_data_store=MarketDataStore(db_mgr)),
            agent=agent,
            event_bus=MessageEventBus(),
            db_manager=db_mgr,
            vcs=vcs,
            llm_manager=llm_manager,
            retention_manager=RetentionManager(db_mgr),
        )
        client = TestClient(app)

        res_7d = client.get("/api/v1/performance/assets/summary?period=7d")
        assert res_7d.status_code == 200
        body = res_7d.json()
        assert body["period"] == "7d"
        assert [a["symbol"] for a in body["assets"]] == ["BTC_USD", "SOL_USD"]
        assert body["assets"][1]["is_track_only"] is True

        res_all = client.get("/api/v1/performance/assets/summary?period=all")
        assert res_all.status_code == 200
        assert res_all.json()["period"] == "all"

        res_invalid = client.get("/api/v1/performance/assets/summary?period=invalid")
        assert res_invalid.status_code == 422
