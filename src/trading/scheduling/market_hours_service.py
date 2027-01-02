from __future__ import annotations

from datetime import datetime, time, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from api.interfaces.asset import Asset
from src.core.weekday import Weekday
from src.trading.strategies.models.strategy_schedule import (
    StrategySchedule,
    TradingWindow,
)


class MarketHoursService:
    """Evaluates strict trading-session open/closed state for TradFi assets."""

    @classmethod
    def is_market_open(
            cls,
            asset: Asset,
            now: Optional[datetime | float] = None,
    ) -> bool:
        """Return True when the asset's market is open at the given instant."""
        schedule = asset.market_hours
        if schedule is None:
            return True
        if not schedule.windows:
            return False

        utc_dt = cls._to_utc_datetime(now)
        local_dt = utc_dt.astimezone(ZoneInfo(schedule.timezone))

        if asset.market_holidays:
            local_date_str = local_dt.date().isoformat()
            if local_date_str in asset.market_holidays:
                return False

        return any(
            cls._is_window_open(window, local_dt) for window in schedule.windows
        )

    @staticmethod
    def _to_utc_datetime(now: Optional[datetime | float]) -> datetime:
        if now is None:
            return datetime.now(timezone.utc)
        if isinstance(now, (int, float)):
            return datetime.fromtimestamp(float(now), tz=timezone.utc)
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    @staticmethod
    def _is_window_open(window: TradingWindow, local_dt: datetime) -> bool:
        current_weekday = Weekday(local_dt.weekday())
        current_time = local_dt.time()

        if window.start_time < window.end_time:
            return (
                current_weekday in window.days
                and window.start_time <= current_time < window.end_time
            )

        if current_weekday in window.days and current_time >= window.start_time:
            return True
        prev_weekday = Weekday((local_dt.weekday() - 1) % 7)
        return prev_weekday in window.days and current_time < window.end_time

    @staticmethod
    def default_us_equities_rth_schedule() -> StrategySchedule:
        """Return standard US Equities Regular Trading Hours (Mon-Fri 09:30-16:00 ET)."""
        return StrategySchedule(
            timezone="America/New_York",
            windows=[
                TradingWindow(
                    days=[
                        Weekday.MONDAY,
                        Weekday.TUESDAY,
                        Weekday.WEDNESDAY,
                        Weekday.THURSDAY,
                        Weekday.FRIDAY,
                    ],
                    start_time=time(9, 30, 0),
                    end_time=time(16, 0, 0),
                )
            ],
        )

    @staticmethod
    def default_forex_schedule() -> StrategySchedule:
        """Return standard spot Forex hours (Sun 17:00 ET through Fri 17:00 ET)."""
        return StrategySchedule(
            timezone="America/New_York",
            windows=[
                TradingWindow(
                    days=[
                        Weekday.SUNDAY,
                        Weekday.MONDAY,
                        Weekday.TUESDAY,
                        Weekday.WEDNESDAY,
                        Weekday.THURSDAY,
                    ],
                    start_time=time(17, 0, 0),
                    end_time=time(12, 0, 0),
                ),
                TradingWindow(
                    days=[
                        Weekday.MONDAY,
                        Weekday.TUESDAY,
                        Weekday.WEDNESDAY,
                        Weekday.THURSDAY,
                        Weekday.FRIDAY,
                    ],
                    start_time=time(11, 0, 0),
                    end_time=time(17, 0, 0),
                ),
            ],
        )
