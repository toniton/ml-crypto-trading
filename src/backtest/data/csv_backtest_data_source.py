from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from api.interfaces.backtest_request import BacktestRequest
from src.backtest.backtest_data_loader import BacktestDataLoader
from src.backtest.data.backtest_data_set import BacktestDataSet
from src.core.interfaces.data_source import DataSource
from src.walk_forward.data.dataset_integrity_guard import DatasetIntegrityGuard


class CsvBacktestDataSource(DataSource[BacktestRequest, BacktestDataSet]):
    def __init__(self, path: str, exchange: Optional[str] = None) -> None:
        self._path = path
        self._exchange = (
            exchange.strip().upper() if exchange and exchange.strip() else None
        )

    def load(self, request: BacktestRequest) -> BacktestDataSet:
        requested_exchange = (
            request.data_source.exchange.strip().upper()
            if request.data_source.exchange and request.data_source.exchange.strip()
            else None
        )
        if self._exchange is not None and requested_exchange is not None:
            DatasetIntegrityGuard.validate_same_venue(
                self._exchange, requested_exchange
            )
        dataset_exchange = self._exchange or requested_exchange
        DatasetIntegrityGuard.validate_same_venue(
            dataset_exchange, request.expected_exchange
        )

        loader = BacktestDataLoader(self._path)
        data_points = loader.load(request.ticker_symbol)

        filter_start = request.warmup_start_time if request.warmup_start_time is not None else request.start_time
        if filter_start is not None:
            start_epoch = int(filter_start.timestamp())
            data_points = [data_point for data_point in data_points if data_point.timestamp >= start_epoch]
        if request.end_time is not None:
            end_epoch = int(request.end_time.timestamp())
            data_points = [data_point for data_point in data_points if data_point.timestamp <= end_epoch]

        if not data_points:
            raise ValueError(
                f"No historical data for {request.ticker_symbol} in {self._path}"
            )

        return BacktestDataSet(
            dataset_id=self._dataset_id(request.ticker_symbol),
            ticker_symbol=request.ticker_symbol,
            start_time=datetime.fromtimestamp(min(data_point.timestamp for data_point in data_points), tz=timezone.utc),
            end_time=datetime.fromtimestamp(max(data_point.timestamp for data_point in data_points), tz=timezone.utc),
            data_points=tuple(data_points),
            exchange=dataset_exchange,
        )

    def _dataset_id(self, ticker_symbol: str) -> str:
        return f"csv:{self._path}:{ticker_symbol}"
