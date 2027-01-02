from __future__ import annotations

import uuid
from collections import OrderedDict
from datetime import datetime
from threading import Lock
from typing import Optional

from api.interfaces.backtest_request import (
    BacktestDataSourceRequest,
    BacktestDataSourceType,
    BacktestRequest,
    DatasetPartitionMode,
)
from src.backtest.data.alpaca_backtest_data_source import AlpacaBacktestDataSource
from src.backtest.data.backtest_data_set import BacktestDataSet
from src.backtest.data.csv_backtest_data_source import CsvBacktestDataSource
from src.backtest.data.recorded_market_data_source import RecordedMarketDataSource
from src.core.interfaces.data_source import DataSource
from src.core.interfaces.exchange_credential_provider import ExchangeCredentialProvider
from src.exchange.clients.alpaca.alpaca_rest_service import AlpacaRestService
from src.recorder.market_data_store import MarketDataStore
from src.research.governance.oos_holdout import (
    HoldoutPartitioner,
    HoldoutPolicy,
    OosAuditRegistry,
    OosHoldoutViolationError,
)
from src.server.services.dataset_service import DatasetService
from src.walk_forward.data.dataset_integrity_guard import DatasetIntegrityGuard

MAX_PINNED_SNAPSHOTS = 64


class HoldoutGuardedDataSource(DataSource[BacktestRequest, BacktestDataSet]):
    """Enforces blinded dev splits and audited one-shot locked OOS unlocks."""

    def __init__(
            self,
            inner: DataSource[BacktestRequest, BacktestDataSet],
            oos_audit_registry: Optional[OosAuditRegistry] = None,
            default_policy: Optional[HoldoutPolicy] = None,
    ) -> None:
        self._inner = inner
        self._oos_audit_registry = oos_audit_registry
        self._default_policy = default_policy or HoldoutPolicy()

    @property
    def inner(self) -> DataSource[BacktestRequest, BacktestDataSet]:
        return self._inner

    def load(self, request: BacktestRequest) -> BacktestDataSet:
        dataset = self._inner.load(request)
        if request.partition_mode == DatasetPartitionMode.FULL:
            return dataset

        policy = HoldoutPolicy(
            holdout_fraction=request.holdout_fraction,
            min_dev_points=self._default_policy.min_dev_points,
            min_oos_points=self._default_policy.min_oos_points,
            max_oos_unlocks_per_campaign=self._default_policy.max_oos_unlocks_per_campaign,
            block_tuning_after_oos_access=self._default_policy.block_tuning_after_oos_access,
        )
        dev_dataset, oos_dataset = HoldoutPartitioner.split(dataset, policy)

        if request.partition_mode == DatasetPartitionMode.DEVELOPMENT_ONLY:
            return dev_dataset

        if not request.oos_campaign_id or not request.oos_campaign_id.strip():
            raise OosHoldoutViolationError(
                "oos_campaign_id is required when requesting LOCKED_OOS data."
            )
        if not request.oos_commit_hash or not request.oos_commit_hash.strip():
            raise OosHoldoutViolationError(
                "oos_commit_hash is required when requesting LOCKED_OOS data."
            )
        if self._oos_audit_registry is None:
            raise OosHoldoutViolationError(
                "An OosAuditRegistry is required to unlock LOCKED_OOS data."
            )

        self._oos_audit_registry.record_unlock(
            ticker_symbol=request.ticker_symbol,
            campaign_id=request.oos_campaign_id,
            commit_hash=request.oos_commit_hash,
            candidate_id=request.oos_candidate_id,
            actor=request.oos_actor,
            oos_dataset=oos_dataset,
            max_unlocks=policy.max_oos_unlocks_per_campaign,
        )
        return oos_dataset


class BacktestDataSourceResolver:
    def __init__(
            self,
            market_data_store: MarketDataStore,
            dataset_service: DatasetService,
            max_snapshots: int = MAX_PINNED_SNAPSHOTS,
            oos_audit_registry: Optional[OosAuditRegistry] = None,
            alpaca_rest_service: Optional[AlpacaRestService] = None,
            credential_manager: Optional[ExchangeCredentialProvider] = None,
    ) -> None:
        self._market_data_store = market_data_store
        self._dataset_service = dataset_service
        self._max_snapshots = max(1, max_snapshots)
        self._oos_audit_registry = oos_audit_registry
        self._alpaca_rest_service = alpaca_rest_service
        self._credential_manager = credential_manager
        self._snapshots: OrderedDict[str, MarketDataStore] = OrderedDict()
        self._snapshot_lock = Lock()

    def pin_market_data_snapshot(
            self,
            ticker_symbol: str,
            start_time: Optional[datetime] = None,
            end_time: Optional[datetime] = None,
    ) -> Optional[str]:
        """Freeze current recorded market data so queued candidates share an identical window."""
        start_epoch = int(start_time.timestamp()) if start_time is not None else None
        end_epoch = int(end_time.timestamp()) if end_time is not None else None
        frozen_store = self._market_data_store.snapshot(
            ticker_symbol,
            start_epoch=start_epoch,
            end_epoch=end_epoch,
        )
        if frozen_store.size(ticker_symbol) == 0:
            return None

        snapshot_id = f"snapshot:{uuid.uuid4().hex[:12]}"
        with self._snapshot_lock:
            self._snapshots[snapshot_id] = frozen_store
            while len(self._snapshots) > self._max_snapshots:
                self._snapshots.popitem(last=False)
        return snapshot_id

    def resolve(
            self,
            request: BacktestDataSourceRequest,
    ) -> DataSource[BacktestRequest, BacktestDataSet]:
        if request.source_type == BacktestDataSourceType.CSV:
            path = request.path
            metadata_exchange: Optional[str] = None
            if not path and request.source_id:
                path = self._dataset_service.get_dataset_csv_path(request.source_id)
                metadata = self._dataset_service.get_dataset(request.source_id)
                if metadata is not None:
                    metadata_exchange = metadata.exchange
            if not path:
                raise ValueError(
                    "A CSV data source requires a valid 'path' or 'source_id'."
                )
            if metadata_exchange is not None and request.exchange is not None:
                DatasetIntegrityGuard.validate_same_venue(
                    metadata_exchange, request.exchange
                )
            return HoldoutGuardedDataSource(
                CsvBacktestDataSource(
                    path, exchange=metadata_exchange or request.exchange
                ),
                oos_audit_registry=self._oos_audit_registry,
            )

        if request.source_type == BacktestDataSourceType.MARKET_DATA:
            if request.source_id:
                with self._snapshot_lock:
                    pinned_store = self._snapshots.get(request.source_id)
                if pinned_store is not None:
                    return HoldoutGuardedDataSource(
                        RecordedMarketDataSource(pinned_store),
                        oos_audit_registry=self._oos_audit_registry,
                    )
            return HoldoutGuardedDataSource(
                RecordedMarketDataSource(self._market_data_store),
                oos_audit_registry=self._oos_audit_registry,
            )

        if request.source_type == BacktestDataSourceType.ALPACA:
            alpaca_service = self._alpaca_rest_service or AlpacaRestService(
                credential_manager=self._credential_manager,
            )
            return HoldoutGuardedDataSource(
                AlpacaBacktestDataSource(alpaca_service),
                oos_audit_registry=self._oos_audit_registry,
            )

        raise ValueError(f"Unsupported data source type: {request.source_type}")


# Alias for shared simulation components (Backtest, Walk-Forward, Optimization)
SimulationDataSourceResolver = BacktestDataSourceResolver
