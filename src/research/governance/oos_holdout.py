from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Mapping, Optional, Protocol, Sequence


class TimestampedPoint(Protocol):
    """Minimal contract for a chronologically ordered market observation."""

    timestamp: int


class TimestampedDataset(Protocol):
    """Minimal contract for a dataset inspected by OosAuditRegistry."""

    dataset_id: str
    ticker_symbol: str
    exchange: Optional[str]
    data_points: Sequence[TimestampedPoint]


class OosHoldoutViolationError(ValueError):
    """Raised when sealed out-of-sample holdout governance rules are violated."""


@dataclass(frozen=True)
class HoldoutPolicy:
    """Rules controlling chronological holdout splitting and OOS unlock limits."""

    holdout_fraction: float = 0.20
    min_dev_points: int = 10
    min_oos_points: int = 5
    max_oos_unlocks_per_campaign: int = 1
    block_tuning_after_oos_access: bool = True

    def __post_init__(self) -> None:
        if not 0.0 < self.holdout_fraction < 1.0:
            raise ValueError("holdout_fraction must be strictly between 0 and 1.")
        if self.min_dev_points < 1:
            raise ValueError("min_dev_points must be at least 1.")
        if self.min_oos_points < 1:
            raise ValueError("min_oos_points must be at least 1.")
        if self.max_oos_unlocks_per_campaign < 1:
            raise ValueError("max_oos_unlocks_per_campaign must be at least 1.")


@dataclass(frozen=True)
class OosAccessRecord:
    """Immutable audit record of a single sealed OOS holdout unlock."""

    access_id: str
    ticker_symbol: str
    campaign_id: str
    commit_hash: str
    candidate_id: Optional[str]
    actor: Optional[str]
    oos_start_timestamp: int
    oos_end_timestamp: int
    oos_point_count: int
    accessed_at: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> OosAccessRecord:
        raw_candidate = payload.get("candidate_id")
        raw_actor = payload.get("actor")
        return cls(
            access_id=str(payload["access_id"]),
            ticker_symbol=str(payload["ticker_symbol"]),
            campaign_id=str(payload["campaign_id"]),
            commit_hash=str(payload["commit_hash"]),
            candidate_id=str(raw_candidate) if raw_candidate is not None else None,
            actor=str(raw_actor) if raw_actor is not None else None,
            oos_start_timestamp=int(str(payload["oos_start_timestamp"])),
            oos_end_timestamp=int(str(payload["oos_end_timestamp"])),
            oos_point_count=int(str(payload["oos_point_count"])),
            accessed_at=str(payload["accessed_at"]),
        )


class HoldoutPartitioner:
    """Chronologically splits a BacktestDataSet into disjoint dev and OOS slices."""

    @classmethod
    def split(
            cls,
            dataset: TimestampedDataset,
            policy: HoldoutPolicy,
    ) -> tuple[object, object]:
        """Return (development_dataset, locked_oos_dataset) with zero overlap."""
        from src.backtest.data.backtest_data_set import BacktestDataSet

        points = tuple(dataset.data_points)
        total = len(points)
        min_total = policy.min_dev_points + policy.min_oos_points
        if total < min_total:
            raise OosHoldoutViolationError(
                f"Dataset '{dataset.dataset_id}' has {total} point(s); at least "
                f"{min_total} required for holdout split."
            )

        oos_count = max(policy.min_oos_points, int(round(total * policy.holdout_fraction)))
        if total - oos_count < policy.min_dev_points:
            oos_count = total - policy.min_dev_points

        split_idx = total - oos_count
        dev_points = points[:split_idx]
        oos_points = points[split_idx:]

        dev_dataset = BacktestDataSet(
            dataset_id=f"{dataset.dataset_id}:dev",
            ticker_symbol=dataset.ticker_symbol,
            start_time=datetime.fromtimestamp(dev_points[0].timestamp, tz=timezone.utc),
            end_time=datetime.fromtimestamp(dev_points[-1].timestamp, tz=timezone.utc),
            data_points=dev_points,  # type: ignore[arg-type]
            exchange=dataset.exchange,
        )
        oos_dataset = BacktestDataSet(
            dataset_id=f"{dataset.dataset_id}:oos",
            ticker_symbol=dataset.ticker_symbol,
            start_time=datetime.fromtimestamp(oos_points[0].timestamp, tz=timezone.utc),
            end_time=datetime.fromtimestamp(oos_points[-1].timestamp, tz=timezone.utc),
            data_points=oos_points,  # type: ignore[arg-type]
            exchange=dataset.exchange,
        )
        return dev_dataset, oos_dataset


class OosAuditRegistry:
    """Append-only registry tracking sealed OOS holdout unlocks per ticker/campaign."""

    def __init__(
            self,
            storage_path: Optional[Path] = None,
            default_policy: Optional[HoldoutPolicy] = None,
    ) -> None:
        self._storage_path = storage_path
        self._default_policy = default_policy or HoldoutPolicy()
        self._lock = Lock()
        self._records: list[OosAccessRecord] = []
        if self._storage_path is not None and self._storage_path.exists():
            self._load_existing()

    @staticmethod
    def _normalize_ticker(symbol: str) -> str:
        return symbol.strip().replace("/", "_").replace("-", "_").upper()

    def _load_existing(self) -> None:
        assert self._storage_path is not None
        with open(self._storage_path, "r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                payload = json.loads(stripped)
                if isinstance(payload, Mapping):
                    self._records.append(OosAccessRecord.from_dict(payload))

    def _append_to_disk(self, record: OosAccessRecord) -> None:
        if self._storage_path is None:
            return
        self._storage_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._storage_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record.to_dict(), sort_keys=True) + "\n")

    def record_unlock(
            self,
            *,
            ticker_symbol: str,
            campaign_id: str,
            commit_hash: str,
            oos_dataset: TimestampedDataset,
            candidate_id: Optional[str] = None,
            actor: Optional[str] = None,
            max_unlocks: Optional[int] = None,
    ) -> OosAccessRecord:
        """Record a sealed OOS unlock, rejecting unlocks beyond the campaign limit."""
        norm_ticker = self._normalize_ticker(ticker_symbol)
        norm_campaign = campaign_id.strip()
        norm_commit = commit_hash.strip()
        if not norm_campaign:
            raise OosHoldoutViolationError("oos_campaign_id is required to unlock OOS data.")
        if not norm_commit:
            raise OosHoldoutViolationError("oos_commit_hash is required to unlock OOS data.")

        allowed_unlocks = (
            max_unlocks
            if max_unlocks is not None
            else self._default_policy.max_oos_unlocks_per_campaign
        )
        with self._lock:
            existing_count = sum(
                1
                for rec in self._records
                if rec.ticker_symbol == norm_ticker and rec.campaign_id == norm_campaign
            )
            if existing_count >= allowed_unlocks:
                raise OosHoldoutViolationError(
                    f"Sealed OOS holdout for {norm_ticker} (campaign '{norm_campaign}') "
                    f"already unlocked {existing_count} time(s) (limit={allowed_unlocks})."
                )
            record = OosAccessRecord(
                access_id=f"oos_{uuid.uuid4().hex[:12]}",
                ticker_symbol=norm_ticker,
                campaign_id=norm_campaign,
                commit_hash=norm_commit,
                candidate_id=candidate_id,
                actor=actor,
                oos_start_timestamp=oos_dataset.data_points[0].timestamp,
                oos_end_timestamp=oos_dataset.data_points[-1].timestamp,
                oos_point_count=len(oos_dataset.data_points),
                accessed_at=datetime.now(timezone.utc).isoformat(),
            )
            self._append_to_disk(record)
            self._records.append(record)
            return record

    def list_accesses(
            self,
            ticker_symbol: Optional[str] = None,
            campaign_id: Optional[str] = None,
    ) -> list[OosAccessRecord]:
        """List recorded OOS unlock events filtered by ticker and/or campaign."""
        norm_ticker = self._normalize_ticker(ticker_symbol) if ticker_symbol else None
        norm_campaign = campaign_id.strip() if campaign_id and campaign_id.strip() else None
        with self._lock:
            return [
                rec
                for rec in self._records
                if (norm_ticker is None or rec.ticker_symbol == norm_ticker)
                and (norm_campaign is None or rec.campaign_id == norm_campaign)
            ]

    def has_accessed_oos(
            self,
            ticker_symbol: str,
            campaign_id: Optional[str] = None,
    ) -> bool:
        """Return True if the sealed OOS slice has been unlocked for the given scope."""
        return bool(self.list_accesses(ticker_symbol=ticker_symbol, campaign_id=campaign_id))

    def assert_tuning_allowed(
            self,
            ticker_symbol: str,
            campaign_id: Optional[str] = None,
    ) -> None:
        """Reject automated re-tuning after the sealed OOS holdout has been accessed."""
        if not self._default_policy.block_tuning_after_oos_access:
            return
        accesses = self.list_accesses(ticker_symbol=ticker_symbol, campaign_id=campaign_id)
        if accesses:
            scope = f" (campaign '{campaign_id}')" if campaign_id else ""
            raise OosHoldoutViolationError(
                f"Automated tuning blocked for {self._normalize_ticker(ticker_symbol)}{scope}: "
                f"sealed OOS holdout was already accessed ({len(accesses)} unlock(s))."
            )
