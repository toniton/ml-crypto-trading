from __future__ import annotations

from datetime import datetime, timezone

from api.interfaces.asset import Asset
from api.interfaces.asset_schedule import AssetSchedule
from api.interfaces.timeframe import Timeframe
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.trading.scheduling.market_hours_service import MarketHoursService


def _make_asset(market_hours=None, market_holidays=None) -> Asset:
    return Asset(
        base_ticker_symbol="AAPL",
        quote_ticker_symbol="USD",
        quote_decimals=2,
        name="Apple Inc.",
        exchange=ExchangeProvidersEnum.INTERACTIVE_BROKERS,
        min_quantity=1,
        quantity_decimals=0,
        schedule=AssetSchedule.EVERY_MINUTE,
        candles_timeframe=Timeframe.MIN5,
        market_hours=market_hours,
        market_holidays=market_holidays,
    )


class TestMarketHoursService:
    def test_no_schedule_is_always_open(self) -> None:
        asset = _make_asset(market_hours=None)
        saturday = datetime(2026, 5, 2, 12, 0, tzinfo=timezone.utc)
        assert MarketHoursService.is_market_open(asset, saturday) is True

    def test_us_equities_rth_open_closed_weekend_and_midnight(self) -> None:
        schedule = MarketHoursService.default_us_equities_rth_schedule()
        asset = _make_asset(market_hours=schedule, market_holidays=["2026-07-03"])

        # EDT (UTC-4): 13:30 UTC == 09:30 EDT (open)
        assert MarketHoursService.is_market_open(
            asset, datetime(2026, 5, 1, 13, 30, tzinfo=timezone.utc)
        ) is True
        # 13:29 UTC == 09:29 EDT (closed)
        assert MarketHoursService.is_market_open(
            asset, datetime(2026, 5, 1, 13, 29, tzinfo=timezone.utc)
        ) is False
        # 20:00 UTC == 16:00 EDT (closed at exact end boundary)
        assert MarketHoursService.is_market_open(
            asset, datetime(2026, 5, 1, 20, 0, tzinfo=timezone.utc)
        ) is False
        # Midnight Monday local (04:00 UTC EDT) MUST be closed
        assert MarketHoursService.is_market_open(
            asset, datetime(2026, 5, 4, 4, 0, tzinfo=timezone.utc)
        ) is False
        # Saturday closed
        assert MarketHoursService.is_market_open(
            asset, datetime(2026, 5, 2, 15, 0, tzinfo=timezone.utc)
        ) is False
        # Holiday closed
        assert MarketHoursService.is_market_open(
            asset, datetime(2026, 7, 3, 15, 0, tzinfo=timezone.utc)
        ) is False

    def test_forex_schedule_wraps_sun_to_fri_without_midnight_gap(self) -> None:
        asset = _make_asset(market_hours=MarketHoursService.default_forex_schedule())

        # Sunday 16:59 EDT (20:59 UTC) -> closed
        assert MarketHoursService.is_market_open(
            asset, datetime(2026, 5, 3, 20, 59, tzinfo=timezone.utc)
        ) is False
        # Sunday 17:00 EDT (21:00 UTC) -> open
        assert MarketHoursService.is_market_open(
            asset, datetime(2026, 5, 3, 21, 0, tzinfo=timezone.utc)
        ) is True
        # Tuesday midnight EDT (04:00 UTC) -> open
        assert MarketHoursService.is_market_open(
            asset, datetime(2026, 5, 5, 4, 0, 0, 500000, tzinfo=timezone.utc)
        ) is True
        # Friday 17:00 EDT (21:00 UTC) -> closed
        assert MarketHoursService.is_market_open(
            asset, datetime(2026, 5, 1, 21, 0, tzinfo=timezone.utc)
        ) is False
