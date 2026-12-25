from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from api.interfaces.asset import Asset
from api.interfaces.asset_schedule import AssetSchedule
from api.interfaces.backtest_request import (
    BacktestDataSourceRequest,
    BacktestDataSourceType,
    BacktestRequest,
)
from api.interfaces.candle import Candle
from api.interfaces.market_data import MarketData
from api.interfaces.timeframe import Timeframe
from src.backtest.backtest_data_loader import HistoricalDataPoint
from src.backtest.data.backtest_data_set import BacktestDataSet
from src.backtest.data.backtest_data_source_resolver import (
    BacktestDataSourceResolver,
    HoldoutGuardedDataSource,
)
from src.backtest.data.csv_backtest_data_source import CsvBacktestDataSource
from src.backtest.data.recorded_market_data_source import RecordedMarketDataSource
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.recorder.market_data_backfill_service import MarketDataBackfillService
from src.recorder.market_data_store import MarketDataStore
from src.server.services.dataset_service import DatasetService
from src.walk_forward.data.dataset_integrity_guard import (
    DatasetIntegrityError,
    DatasetIntegrityGuard,
)


class _TestDataFactory:
    @staticmethod
    def market_data(timestamp: int, price: str = "100.0") -> MarketData:
        value = Decimal(price)
        return MarketData(
            timestamp=float(timestamp),
            close_price=value,
            high_price=value + Decimal("1"),
            low_price=value - Decimal("1"),
            volume=Decimal("10"),
        )

    @staticmethod
    def csv_bytes(rows: int = 3) -> bytes:
        lines = ["timestamp,open,high,low,close,volume"]
        for idx in range(rows):
            ts = datetime.fromtimestamp(
                1_700_000_000 + idx * 60, tz=timezone.utc
            ).isoformat()
            lines.append(f"{ts},100,105,95,102,10")
        return "\n".join(lines).encode("utf-8")

    @staticmethod
    def asset(
            exchange: ExchangeProvidersEnum = ExchangeProvidersEnum.CRYPTO_DOT_COM,
    ) -> Asset:
        return Asset(
            name="Bitcoin",
            base_ticker_symbol="BTC",
            quote_ticker_symbol="USD",
            exchange=exchange,
            min_quantity=0.001,
            quote_decimals=2,
            quantity_decimals=4,
            candles_timeframe=Timeframe.MIN1,
            schedule=AssetSchedule.EVERY_MINUTE,
        )


class TestMarketDataStoreVenueGuard:
    def test_records_and_normalizes_venue(self) -> None:
        store = MarketDataStore(max_age=None)

        store.record("BTC_USD", _TestDataFactory.market_data(1000), venue=" coinbase ")

        assert store.venue_for("BTC_USD") == "COINBASE"

    def test_rejects_cross_venue_record(self) -> None:
        store = MarketDataStore(max_age=None)
        store.record("BTC_USD", _TestDataFactory.market_data(1000), venue="COINBASE")

        with pytest.raises(ValueError, match="Venue mismatch for BTC_USD"):
            store.record(
                "BTC_USD",
                _TestDataFactory.market_data(1060),
                venue="CRYPTO_DOT_COM",
            )

    def test_rejects_cross_venue_record_if_absent(self) -> None:
        store = MarketDataStore(max_age=None)
        store.set_ticker_venue("BTC_USD", "COINBASE")

        with pytest.raises(ValueError, match="Venue mismatch for BTC_USD"):
            store.record_if_absent(
                "BTC_USD",
                _TestDataFactory.market_data(1060),
                venue="REVOLUT_X",
            )

    def test_snapshot_preserves_venue(self) -> None:
        store = MarketDataStore(max_age=None)
        store.record("BTC_USD", _TestDataFactory.market_data(1000), venue="COINBASE")

        frozen = store.snapshot("BTC_USD")

        assert frozen.venue_for("BTC_USD") == "COINBASE"

    def test_rejects_empty_venue_identifier(self) -> None:
        store = MarketDataStore(max_age=None)

        with pytest.raises(ValueError, match="must not be empty"):
            store.set_ticker_venue("BTC_USD", "   ")


class TestDatasetIntegrityGuardVenueValidation:
    def test_allows_matching_venues_case_insensitive(self) -> None:
        DatasetIntegrityGuard.validate_same_venue("coinbase", "COINBASE")

    def test_rejects_mismatched_venues(self) -> None:
        with pytest.raises(DatasetIntegrityError, match="Cross-venue"):
            DatasetIntegrityGuard.validate_same_venue("COINBASE", "CRYPTO_DOT_COM")

    def test_allows_unknown_venue_when_not_required(self) -> None:
        DatasetIntegrityGuard.validate_same_venue(None, "CRYPTO_DOT_COM")

    def test_rejects_unknown_venue_when_required(self) -> None:
        with pytest.raises(DatasetIntegrityError, match="missing venue metadata"):
            DatasetIntegrityGuard.validate_same_venue(
                None, "CRYPTO_DOT_COM", require_known_venue=True
            )

    def test_allows_any_dataset_when_expected_is_none(self) -> None:
        DatasetIntegrityGuard.validate_same_venue("COINBASE", None)


class TestBacktestDataSourceVenueGuard:
    def test_recorded_source_propagates_venue_and_rejects_mismatch(self) -> None:
        store = MarketDataStore(max_age=None)
        store.record("BTC_USD", _TestDataFactory.market_data(1000), venue="COINBASE")
        source = RecordedMarketDataSource(store)

        dataset = source.load(
            BacktestRequest(
                ticker_symbol="BTC_USD",
                expected_exchange="COINBASE",
            )
        )
        assert dataset.exchange == "COINBASE"

        with pytest.raises(DatasetIntegrityError, match="Cross-venue"):
            source.load(
                BacktestRequest(
                    ticker_symbol="BTC_USD",
                    expected_exchange="CRYPTO_DOT_COM",
                )
            )

    def test_dataset_service_persists_normalized_exchange_and_resolver_validates(
            self, tmp_path
    ) -> None:
        dataset_service = DatasetService(storage_dir=str(tmp_path))
        metadata = dataset_service.validate_and_save_csv(
            "btc.csv",
            _TestDataFactory.csv_bytes(),
            exchange=" coinbase ",
        )
        assert metadata.exchange == "COINBASE"

        reloaded = dataset_service.get_dataset(metadata.id)
        assert reloaded is not None
        assert reloaded.exchange == "COINBASE"

        resolver = BacktestDataSourceResolver(
            market_data_store=MarketDataStore(max_age=None),
            dataset_service=dataset_service,
        )
        source = resolver.resolve(
            BacktestDataSourceRequest(
                source_type=BacktestDataSourceType.CSV,
                source_id=metadata.id,
            )
        )
        assert isinstance(source, HoldoutGuardedDataSource)
        assert isinstance(source.inner, CsvBacktestDataSource)

        with pytest.raises(DatasetIntegrityError, match="Cross-venue"):
            resolver.resolve(
                BacktestDataSourceRequest(
                    source_type=BacktestDataSourceType.CSV,
                    source_id=metadata.id,
                    exchange="CRYPTO_DOT_COM",
                )
            )

    def test_csv_source_propagates_exchange_and_rejects_mismatch(
            self, tmp_path
    ) -> None:
        csv_path = tmp_path / "sample.csv"
        csv_path.write_bytes(_TestDataFactory.csv_bytes())
        source = CsvBacktestDataSource(str(csv_path), exchange="CRYPTO_DOT_COM")

        loaded = source.load(
            BacktestRequest(
                ticker_symbol="BTC_USD",
                expected_exchange="CRYPTO_DOT_COM",
            )
        )
        assert loaded.exchange == "CRYPTO_DOT_COM"

        with pytest.raises(DatasetIntegrityError, match="Cross-venue"):
            source.load(
                BacktestRequest(
                    ticker_symbol="BTC_USD",
                    expected_exchange="COINBASE",
                )
            )

    def test_backfill_tags_store_venue_and_records_mismatch_failure(self) -> None:
        store = MarketDataStore(max_age=None)
        rest_manager = MagicMock()
        candle = Candle(
            open=Decimal("100"),
            high=Decimal("105"),
            low=Decimal("95"),
            close=Decimal("102"),
            volume=Decimal("5"),
            start_time=1_700_000_000.0,
        )
        rest_manager.get_candles.return_value = [candle]
        service = MarketDataBackfillService(store=store, rest_manager=rest_manager)

        report = service.backfill_assets(
            [_TestDataFactory.asset(ExchangeProvidersEnum.CRYPTO_DOT_COM)],
            now_epoch=1_700_000_120.0,
        )
        assert report.total_inserted == 1
        assert store.venue_for("BTC_USD") == "CRYPTO_DOT_COM"

        conflict_report = service.backfill_assets(
            [_TestDataFactory.asset(ExchangeProvidersEnum.CCXT_COINBASE)],
            now_epoch=1_700_000_180.0,
        )
        assert "BTC_USD" in conflict_report.failed_tickers
        assert "Venue mismatch" in conflict_report.failed_tickers["BTC_USD"]

    def test_backtest_dataset_accepts_exchange_field(self) -> None:
        dataset = BacktestDataSet(
            dataset_id="ds_1",
            ticker_symbol="BTC_USD",
            start_time=datetime.fromtimestamp(1000, tz=timezone.utc),
            end_time=datetime.fromtimestamp(1000, tz=timezone.utc),
            data_points=(
                HistoricalDataPoint(
                    timestamp=1000,
                    open_price=Decimal("100"),
                    high_price=Decimal("101"),
                    low_price=Decimal("99"),
                    close_price=Decimal("100"),
                    volume=Decimal("1"),
                    market_cap=Decimal("0"),
                ),
            ),
            exchange="COINBASE",
        )
        assert dataset.exchange == "COINBASE"
