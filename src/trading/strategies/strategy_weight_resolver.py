from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from src.configuration.strategy_config import StrategyConfig
from src.core.interfaces.trading_strategy import TradingStrategy
from src.trading.regimes.market_regime import MarketRegime
from src.trading.strategies.models.strategy_schedule import (
    StrategySchedule,
    TradingWindow,
    Weekday,
)


class StrategyWeightResolver:
    """Pure, deterministic resolver for strategy effective weights and trading windows."""

    @staticmethod
    def _is_end_of_day_bar(dt: datetime) -> bool:
        return (dt.hour == 23 and dt.minute >= 50) or (dt.hour == 0 and dt.minute == 0 and dt.second == 0)

    @classmethod
    def is_window_active(
            cls,
            window: TradingWindow,
            local_dt: datetime,
            utc_dt: datetime | None = None,
    ) -> bool:
        if utc_dt is not None and cls._is_end_of_day_bar(utc_dt):
            return Weekday(utc_dt.weekday()) in window.days

        if cls._is_end_of_day_bar(local_dt):
            return Weekday(local_dt.weekday()) in window.days

        current_weekday = Weekday(local_dt.weekday())
        current_time = local_dt.time()

        if window.start_time < window.end_time:
            if current_weekday in window.days:
                if window.start_time <= current_time < window.end_time:
                    return True
        else:
            if current_weekday in window.days and current_time >= window.start_time:
                return True
            prev_weekday = Weekday((local_dt.weekday() - 1) % 7)
            if prev_weekday in window.days and current_time < window.end_time:
                return True

        return False

    @classmethod
    def is_schedule_active(cls, schedule: StrategySchedule, dt: datetime | float) -> bool:
        if not schedule.windows:
            return False

        if isinstance(dt, (int, float)):
            utc_dt = datetime.fromtimestamp(float(dt), tz=timezone.utc)
        elif dt.tzinfo is None:
            utc_dt = dt.replace(tzinfo=timezone.utc)
        else:
            utc_dt = dt.astimezone(timezone.utc)

        tz = ZoneInfo(schedule.timezone)
        local_dt = utc_dt.astimezone(tz)

        return any(
            cls.is_window_active(window, local_dt, utc_dt)
            for window in schedule.windows
        )

    @staticmethod
    def _coerce_regime(regime: MarketRegime | str | None) -> MarketRegime | None:
        if regime is None:
            return None
        if isinstance(regime, MarketRegime):
            return regime
        try:
            return MarketRegime(regime.strip().upper())
        except ValueError:
            return None

    @classmethod
    def is_regime_allowed(
            cls,
            strategy: StrategyConfig | TradingStrategy,
            regime: MarketRegime | str | None,
    ) -> bool:
        allowed_regimes = strategy.allowed_regimes
        if not allowed_regimes:
            return True
        resolved_regime = cls._coerce_regime(regime)
        if resolved_regime is None:
            return False
        return resolved_regime in allowed_regimes

    @classmethod
    def resolve_weight_with_reason(
            cls,
            strategy: StrategyConfig | TradingStrategy,
            timestamp: datetime | float,
            regime: MarketRegime | str | None = None,
    ) -> tuple[float, str | None]:
        """Resolve effective strategy weight and an optional rejection reason when zero."""
        if not strategy.enabled:
            return 0.0, "Strategy disabled"

        if strategy.weight <= 0.0:
            return 0.0, "Non-positive strategy weight"

        schedule = strategy.schedule
        if schedule is not None and (
            not schedule.windows or not cls.is_schedule_active(schedule, timestamp)
        ):
            return 0.0, "Outside scheduled trading window"

        if not cls.is_regime_allowed(strategy, regime):
            resolved = cls._coerce_regime(regime)
            label = resolved.value if resolved is not None else str(regime or MarketRegime.UNKNOWN.value)
            return 0.0, f"Regime {label} not allowed"

        resolved_regime = cls._coerce_regime(regime)
        effective = strategy.weight
        zero_reason = "Non-positive strategy weight"
        if (
            resolved_regime is not None
            and resolved_regime is not MarketRegime.UNKNOWN
            and strategy.regime_weights is not None
            and resolved_regime in strategy.regime_weights
        ):
            effective = strategy.regime_weights[resolved_regime]
            zero_reason = f"Zero weight for regime {resolved_regime.value}"

        if effective > 0.0:
            return float(effective), None
        return 0.0, zero_reason

    @classmethod
    def resolve_effective_weight(
            cls,
            strategy: StrategyConfig | TradingStrategy,
            timestamp: datetime | float,
            regime: MarketRegime | str | None = None,
    ) -> float:
        weight, _ = cls.resolve_weight_with_reason(strategy, timestamp, regime=regime)
        return weight
