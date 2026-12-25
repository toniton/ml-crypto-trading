from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from api.interfaces.backtest_request import (
    BacktestDataSourceRequest,
    BacktestDataSourceType,
    BacktestRequest,
    DatasetPartitionMode,
)
from api.interfaces.market_data import MarketData
from src.agent.automation.experiment_suggester import NoSignalsExperimentSuggester
from src.backtest.backtest_data_loader import HistoricalDataPoint
from src.backtest.data.backtest_data_set import BacktestDataSet
from src.backtest.data.backtest_data_source_resolver import BacktestDataSourceResolver
from src.events.agent_events import TradingActivityAnomalyDetectedEvent
from src.recorder.market_data_store import MarketDataStore
from src.research.governance import (
    HoldoutPartitioner,
    HoldoutPolicy,
    OosAuditRegistry,
    OosHoldoutViolationError,
)
from src.server.services.dataset_service import DatasetService


class _HoldoutFixtures:
    @staticmethod
    def build_dataset(count: int = 25, exchange: str = "CRYPTO_DOT_COM") -> BacktestDataSet:
        base_ts = 1_700_000_000
        points = tuple(
            HistoricalDataPoint(
                timestamp=base_ts + idx * 3600,
                open_price=Decimal("100"),
                high_price=Decimal("102"),
                low_price=Decimal("98"),
                close_price=Decimal("101"),
                volume=Decimal("10"),
                market_cap=Decimal("0"),
            )
            for idx in range(count)
        )
        return BacktestDataSet(
            dataset_id="ds_holdout",
            ticker_symbol="BTC_USD",
            start_time=datetime.fromtimestamp(points[0].timestamp, tz=timezone.utc),
            end_time=datetime.fromtimestamp(points[-1].timestamp, tz=timezone.utc),
            data_points=points,
            exchange=exchange,
        )

    @staticmethod
    def populate_store(count: int = 25) -> MarketDataStore:
        store = MarketDataStore(max_age=None)
        base_ts = 1_700_000_000
        for idx in range(count):
            store.record(
                "BTC_USD",
                MarketData(
                    timestamp=float(base_ts + idx * 3600),
                    close_price=Decimal("100") + Decimal(idx),
                    high_price=Decimal("105") + Decimal(idx),
                    low_price=Decimal("95") + Decimal(idx),
                    volume=Decimal("20"),
                ),
                venue="CRYPTO_DOT_COM",
            )
        return store


class TestHoldoutPartitioner:
    def test_splits_chronologically_with_zero_overlap_and_preserves_exchange(self) -> None:
        dataset = _HoldoutFixtures.build_dataset(count=25, exchange="COINBASE")
        policy = HoldoutPolicy(holdout_fraction=0.20, min_dev_points=10, min_oos_points=5)

        dev_ds, oos_ds = HoldoutPartitioner.split(dataset, policy)

        assert len(dev_ds) == 20
        assert len(oos_ds) == 5
        assert dev_ds.timestamps[-1] < oos_ds.timestamps[0]
        assert set(dev_ds.timestamps).isdisjoint(set(oos_ds.timestamps))
        assert dev_ds.exchange == "COINBASE"
        assert oos_ds.exchange == "COINBASE"

    def test_rejects_dataset_too_small_for_split(self) -> None:
        dataset = _HoldoutFixtures.build_dataset(count=10)
        policy = HoldoutPolicy(min_dev_points=10, min_oos_points=5)

        with pytest.raises(OosHoldoutViolationError, match="at least 15 required"):
            HoldoutPartitioner.split(dataset, policy)


class TestOosAuditRegistry:
    def test_persists_unlock_to_jsonl_and_blocks_second_unlock(self, tmp_path) -> None:
        audit_path = tmp_path / "oos_audit.jsonl"
        registry = OosAuditRegistry(storage_path=audit_path)
        _, oos_ds = HoldoutPartitioner.split(
            _HoldoutFixtures.build_dataset(25), HoldoutPolicy()
        )

        record = registry.record_unlock(
            ticker_symbol="btc/usd",
            campaign_id="camp-1",
            commit_hash="b" * 40,
            candidate_id="cand_best",
            actor="researcher",
            oos_dataset=oos_ds,
        )

        assert record.ticker_symbol == "BTC_USD"
        assert audit_path.exists()

        reloaded = OosAuditRegistry(storage_path=audit_path)
        assert reloaded.has_accessed_oos("BTC_USD", campaign_id="camp-1") is True
        assert len(reloaded.list_accesses("BTC_USD")) == 1

        with pytest.raises(OosHoldoutViolationError, match="already unlocked"):
            reloaded.record_unlock(
                ticker_symbol="BTC_USD",
                campaign_id="camp-1",
                commit_hash="c" * 40,
                oos_dataset=oos_ds,
            )


class TestResolverAndSuggesterHoldoutGuards:
    def test_resolver_blinds_dev_slice_and_audits_one_shot_locked_oos(
            self, tmp_path
    ) -> None:
        store = _HoldoutFixtures.populate_store(25)
        registry = OosAuditRegistry(storage_path=tmp_path / "audit.jsonl")
        resolver = BacktestDataSourceResolver(
            market_data_store=store,
            dataset_service=DatasetService(storage_dir=str(tmp_path)),
            oos_audit_registry=registry,
        )
        source = resolver.resolve(
            BacktestDataSourceRequest(source_type=BacktestDataSourceType.MARKET_DATA)
        )

        dev_ds = source.load(
            BacktestRequest(
                ticker_symbol="BTC_USD",
                partition_mode=DatasetPartitionMode.DEVELOPMENT_ONLY,
                holdout_fraction=0.20,
            )
        )
        assert len(dev_ds) == 20
        assert registry.has_accessed_oos("BTC_USD") is False

        with pytest.raises(OosHoldoutViolationError, match="oos_campaign_id is required"):
            source.load(
                BacktestRequest(
                    ticker_symbol="BTC_USD",
                    partition_mode=DatasetPartitionMode.LOCKED_OOS,
                )
            )

        oos_ds = source.load(
            BacktestRequest(
                ticker_symbol="BTC_USD",
                partition_mode=DatasetPartitionMode.LOCKED_OOS,
                holdout_fraction=0.20,
                oos_campaign_id="camp-final",
                oos_commit_hash="d" * 40,
                oos_candidate_id="cand_winner",
                oos_actor="validator",
            )
        )
        assert len(oos_ds) == 5
        assert dev_ds.timestamps[-1] < oos_ds.timestamps[0]

        with pytest.raises(OosHoldoutViolationError, match="already unlocked"):
            source.load(
                BacktestRequest(
                    ticker_symbol="BTC_USD",
                    partition_mode=DatasetPartitionMode.LOCKED_OOS,
                    holdout_fraction=0.20,
                    oos_campaign_id="camp-final",
                    oos_commit_hash="d" * 40,
                )
            )

    def test_experiment_suggester_blocks_tuning_after_oos_access(self) -> None:
        registry = OosAuditRegistry()
        _, oos_ds = HoldoutPartitioner.split(
            _HoldoutFixtures.build_dataset(25), HoldoutPolicy()
        )
        registry.record_unlock(
            ticker_symbol="BTC_USD",
            campaign_id="camp-1",
            commit_hash="e" * 40,
            oos_dataset=oos_ds,
        )
        suggester = NoSignalsExperimentSuggester(
            configuration_service=MagicMock(),
            oos_audit_registry=registry,
        )
        event = TradingActivityAnomalyDetectedEvent(
            asset="BTC_USD",
            anomaly_kind="NO_SIGNALS",
            threshold=3600.0,
        )

        with pytest.raises(OosHoldoutViolationError, match="Automated tuning blocked"):
            suggester.suggest(event)
