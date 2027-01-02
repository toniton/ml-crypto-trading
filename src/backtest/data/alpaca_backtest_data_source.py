from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from api.interfaces.backtest_request import BacktestRequest
from api.interfaces.timeframe import Timeframe
from src.backtest.backtest_data_loader import HistoricalDataPoint
from src.backtest.data.backtest_data_set import BacktestDataSet
from src.core.interfaces.data_source import DataSource
from src.exchange.clients.alpaca.alpaca_rest_service import AlpacaRestService
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.walk_forward.data.dataset_integrity_guard import DatasetIntegrityGuard


class AlpacaBacktestDataSource(DataSource[BacktestRequest, BacktestDataSet]):
    """Loads historical OHLCV bars directly from Alpaca Markets for backtesting."""

    def __init__(
            self,
            rest_service: AlpacaRestService,
            default_timeframe: Timeframe = Timeframe.HOUR1,
            default_lookback_days: int = 30,
    ) -> None:
        self._rest_service = rest_service
        self._default_timeframe = default_timeframe
        self._default_lookback_days = max(1, default_lookback_days)

    def load(self, request: BacktestRequest) -> BacktestDataSet:
        """Fetch paginated Alpaca historical bars and return a BacktestDataSet."""
        dataset_exchange = ExchangeProvidersEnum.ALPACA.value
        requested_exchange = (
            request.data_source.exchange.strip().upper()
            if request.data_source.exchange and request.data_source.exchange.strip()
            else None
        )
        if requested_exchange is not None:
            DatasetIntegrityGuard.validate_same_venue(
                dataset_exchange, requested_exchange
            )
        DatasetIntegrityGuard.validate_same_venue(
            dataset_exchange, request.expected_exchange
        )

        end_dt = request.end_time or datetime.now(timezone.utc)
        if end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=timezone.utc)
        start_dt = (
            request.warmup_start_time
            if request.warmup_start_time is not None
            else (
                request.start_time
                if request.start_time is not None
                else end_dt - timedelta(days=self._default_lookback_days)
            )
        )
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=timezone.utc)

        timeframe = request.data_source.timeframe or self._default_timeframe
        builder = self._rest_service.builder().candles(
            ticker_symbol=request.ticker_symbol,
            timeframe=timeframe,
            start_time=start_dt.timestamp(),
            end_time=end_dt.timestamp(),
        )
        candles = self._rest_service.execute(builder)
        if not candles:
            raise ValueError(
                f"No Alpaca historical bars returned for {request.ticker_symbol} "
                f"({timeframe.value}) between {start_dt.isoformat()} and "
                f"{end_dt.isoformat()}."
            )

        deduped: dict[int, HistoricalDataPoint] = {}
        for candle in candles:
            ts_epoch = int(candle.start_time)
            deduped[ts_epoch] = HistoricalDataPoint(
                timestamp=ts_epoch,
                open_price=candle.open,
                high_price=candle.high,
                low_price=candle.low,
                close_price=candle.close,
                volume=candle.volume,
                market_cap=Decimal("0"),
            )
        points = tuple(deduped[ts] for ts in sorted(deduped))

        return BacktestDataSet(
            dataset_id=f"alpaca:{request.ticker_symbol}:{timeframe.value}",
            ticker_symbol=request.ticker_symbol,
            start_time=datetime.fromtimestamp(points[0].timestamp, tz=timezone.utc),
            end_time=datetime.fromtimestamp(points[-1].timestamp, tz=timezone.utc),
            data_points=points,
            exchange=ExchangeProvidersEnum.ALPACA.value,
        )
