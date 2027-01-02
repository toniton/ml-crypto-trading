from datetime import datetime, timezone
from decimal import Decimal
import tempfile
from unittest.mock import MagicMock

import pytest

from api.interfaces.backtest_request import (
    BacktestDataSourceRequest,
    BacktestDataSourceType,
    BacktestRequest,
)
from api.interfaces.candle import Candle
from api.interfaces.timeframe import Timeframe
from src.backtest.data.alpaca_backtest_data_source import AlpacaBacktestDataSource
from src.backtest.data.backtest_data_source_resolver import BacktestDataSourceResolver
from src.recorder.market_data_store import MarketDataStore
from src.server.services.dataset_service import DatasetService
from src.walk_forward.data.dataset_integrity_guard import DatasetIntegrityError


class TestAlpacaBacktestDataSource:
    def test_loads_and_deduplicates_candles_with_alpaca_venue(self) -> None:
        rest_service = MagicMock()
        rest_service.builder.return_value.candles.return_value = "builder"
        rest_service.execute.return_value = [
            Candle(
                open=Decimal("100"),
                high=Decimal("105"),
                low=Decimal("99"),
                close=Decimal("104"),
                start_time=1700003600.0,
                volume=Decimal("12"),
            ),
            Candle(
                open=Decimal("98"),
                high=Decimal("101"),
                low=Decimal("97"),
                close=Decimal("100"),
                start_time=1700000000.0,
                volume=Decimal("10"),
            ),
        ]

        source = AlpacaBacktestDataSource(rest_service)
        request = BacktestRequest(
            ticker_symbol="AAPL_USD",
            start_time=datetime(2023, 11, 14, 0, 0, tzinfo=timezone.utc),
            end_time=datetime(2023, 11, 15, 0, 0, tzinfo=timezone.utc),
            data_source=BacktestDataSourceRequest(
                source_type=BacktestDataSourceType.ALPACA,
                timeframe=Timeframe.HOUR1,
            ),
        )
        dataset = source.load(request)

        assert dataset.dataset_id == "alpaca:AAPL_USD:HOUR1"
        assert dataset.exchange == "ALPACA"
        assert len(dataset.data_points) == 2
        assert dataset.data_points[0].timestamp == 1700000000
        assert dataset.data_points[1].close_price == Decimal("104")

    def test_raises_when_no_bars_returned(self) -> None:
        rest_service = MagicMock()
        rest_service.execute.return_value = []
        source = AlpacaBacktestDataSource(rest_service)
        request = BacktestRequest(ticker_symbol="SPY_USD")
        with pytest.raises(ValueError, match="No Alpaca historical bars"):
            source.load(request)

    def test_resolver_returns_alpaca_data_source(self) -> None:
        rest_service = MagicMock()
        resolver = BacktestDataSourceResolver(
            market_data_store=MarketDataStore(),
            dataset_service=DatasetService(storage_dir=tempfile.mkdtemp()),
            alpaca_rest_service=rest_service,
        )
        resolved = resolver.resolve(
            BacktestDataSourceRequest(
                source_type=BacktestDataSourceType.ALPACA,
                timeframe=Timeframe.DAY1,
            )
        )
        assert isinstance(resolved.inner, AlpacaBacktestDataSource)

    def test_dataset_service_saves_candles_as_indexed_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            svc = DatasetService(storage_dir=tmp_dir)
            meta = svc.save_candles_as_csv(
                filename="alpaca_AAPL_USD_HOUR1.csv",
                candles=[
                    Candle(
                        open=Decimal("100"),
                        high=Decimal("102"),
                        low=Decimal("99"),
                        close=Decimal("101"),
                        start_time=1700000000.0,
                        volume=Decimal("5"),
                    )
                ],
                exchange="ALPACA",
            )
            assert meta.row_count == 1
            assert meta.exchange == "ALPACA"
            assert svc.get_dataset_csv_path(meta.id) is not None

    def test_rejects_mismatched_expected_or_requested_venue_before_rest_call(
            self,
    ) -> None:
        rest_service = MagicMock()
        source = AlpacaBacktestDataSource(rest_service)

        mismatch_expected = BacktestRequest(
            ticker_symbol="AAPL_USD",
            expected_exchange="CRYPTO_DOT_COM",
            data_source=BacktestDataSourceRequest(
                source_type=BacktestDataSourceType.ALPACA,
                timeframe=Timeframe.HOUR1,
            ),
        )
        with pytest.raises(DatasetIntegrityError, match="Cross-venue"):
            source.load(mismatch_expected)
        rest_service.execute.assert_not_called()

        mismatch_requested = BacktestRequest(
            ticker_symbol="AAPL_USD",
            data_source=BacktestDataSourceRequest(
                source_type=BacktestDataSourceType.ALPACA,
                exchange="CCXT_BINANCE",
                timeframe=Timeframe.HOUR1,
            ),
        )
        with pytest.raises(DatasetIntegrityError, match="Cross-venue"):
            source.load(mismatch_requested)
        rest_service.execute.assert_not_called()

    def test_accepts_matching_alpaca_expected_exchange(self) -> None:
        rest_service = MagicMock()
        rest_service.execute.return_value = [
            Candle(
                open=Decimal("100"),
                high=Decimal("102"),
                low=Decimal("99"),
                close=Decimal("101"),
                start_time=1700000000.0,
                volume=Decimal("5"),
            )
        ]
        source = AlpacaBacktestDataSource(rest_service)
        request = BacktestRequest(
            ticker_symbol="AAPL_USD",
            expected_exchange="ALPACA",
            data_source=BacktestDataSourceRequest(
                source_type=BacktestDataSourceType.ALPACA,
                timeframe=Timeframe.HOUR1,
            ),
        )
        dataset = source.load(request)
        assert dataset.exchange == "ALPACA"
