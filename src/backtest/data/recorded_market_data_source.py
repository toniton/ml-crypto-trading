from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from api.interfaces.backtest_request import BacktestRequest
from src.backtest.backtest_data_loader import HistoricalDataPoint
from src.backtest.data.backtest_data_set import BacktestDataSet
from src.core.interfaces.data_source import DataSource
from src.recorder.market_data_store import MarketDataStore
from src.walk_forward.data.dataset_integrity_guard import DatasetIntegrityGuard


class RecordedMarketDataSource(DataSource[BacktestRequest, BacktestDataSet]):
    def __init__(self, store: MarketDataStore) -> None:
        self._store = store

    def load(self, request: BacktestRequest) -> BacktestDataSet:
        store_venue = self._store.venue_for(request.ticker_symbol)
        requested_exchange = (
            request.data_source.exchange.strip().upper()
            if request.data_source.exchange and request.data_source.exchange.strip()
            else None
        )
        if store_venue is not None and requested_exchange is not None:
            DatasetIntegrityGuard.validate_same_venue(store_venue, requested_exchange)
        dataset_exchange = store_venue or requested_exchange
        DatasetIntegrityGuard.validate_same_venue(
            dataset_exchange, request.expected_exchange
        )

        all_items = self._store.observations(request.ticker_symbol)
        if not all_items:
            raise ValueError(
                f"No recorded market data for {request.ticker_symbol}."
            )

        market_data_items = all_items
        filter_start = request.warmup_start_time if request.warmup_start_time is not None else request.start_time
        if filter_start is not None:
            start_epoch = int(filter_start.timestamp())
            market_data_items = tuple(
                item for item in market_data_items if int(item.timestamp) >= start_epoch
            )
        if request.end_time is not None:
            end_epoch = int(request.end_time.timestamp())
            market_data_items = tuple(
                item for item in market_data_items if int(item.timestamp) <= end_epoch
            )

        if not market_data_items:
            avail_start = datetime.fromtimestamp(
                min(int(item.timestamp) for item in all_items), tz=timezone.utc
            ).isoformat()
            avail_end = datetime.fromtimestamp(
                max(int(item.timestamp) for item in all_items), tz=timezone.utc
            ).isoformat()
            req_start = filter_start.isoformat() if filter_start is not None else "start"
            req_end = request.end_time.isoformat() if request.end_time is not None else "end"
            raise ValueError(
                f"No recorded market data for {request.ticker_symbol} in requested window "
                f"({req_start} to {req_end}); available recorded range is {avail_start} to {avail_end}."
            )

        data_points_list: list[HistoricalDataPoint] = []
        prev_close: Optional[Decimal] = None
        for item in market_data_items:
            open_price = prev_close if prev_close is not None else item.close_price
            prev_close = item.close_price
            data_points_list.append(
                HistoricalDataPoint(
                    timestamp=int(item.timestamp),
                    open_price=open_price,
                    high_price=item.high_price,
                    low_price=item.low_price,
                    close_price=item.close_price,
                    volume=item.volume,
                    market_cap=Decimal("0"),
                )
            )
        data_points = tuple(data_points_list)

        return BacktestDataSet(
            dataset_id=(
                    request.data_source.source_id
                    or self._store.dataset_id(request.ticker_symbol)
            ),
            ticker_symbol=request.ticker_symbol,
            start_time=datetime.fromtimestamp(
                min(data_point.timestamp for data_point in data_points), tz=timezone.utc
            ),
            end_time=datetime.fromtimestamp(
                max(data_point.timestamp for data_point in data_points), tz=timezone.utc
            ),
            data_points=data_points,
            exchange=dataset_exchange,
        )
