from __future__ import annotations

from typing import Optional, Sequence

from api.interfaces.candle import Candle
from src.backtest.backtest_data_loader import HistoricalDataPoint


class DatasetIntegrityError(ValueError):
    pass


class DatasetIntegrityGuard:
    @staticmethod
    def validate_historical_points(
            points: Sequence[HistoricalDataPoint],
            min_required_points: int = 10,
            require_volume: bool = False,
    ) -> None:
        if not points:
            raise DatasetIntegrityError("Historical dataset is empty.")

        if len(points) < min_required_points:
            raise DatasetIntegrityError(
                f"Insufficient historical data: {len(points)} observations provided, "
                f"at least {min_required_points} required."
            )

        prev_timestamp = -1
        zero_volume_count = 0

        for idx, pt in enumerate(points):
            if pt.timestamp <= prev_timestamp:
                raise DatasetIntegrityError(
                    f"Dataset timestamp order violation at index {idx}: "
                    f"timestamp {pt.timestamp} <= previous {prev_timestamp}"
                )
            prev_timestamp = pt.timestamp

            if pt.volume <= 0:
                zero_volume_count += 1

        if require_volume and zero_volume_count == len(points):
            raise DatasetIntegrityError("Historical dataset lacks volume data across all observations.")

    @staticmethod
    def validate_candles(
            candles: Sequence[Candle],
            min_required_candles: int = 10,
    ) -> None:
        if not candles:
            raise DatasetIntegrityError("Candle dataset is empty.")

        if len(candles) < min_required_candles:
            raise DatasetIntegrityError(
                f"Insufficient candles: {len(candles)} candles provided, "
                f"at least {min_required_candles} required."
            )

        prev_time = -1.0
        for idx, candle in enumerate(candles):
            if candle.start_time <= prev_time:
                raise DatasetIntegrityError(
                    f"Candle sequence timestamp order violation at index {idx}: "
                    f"start_time {candle.start_time} <= previous {prev_time}"
                )
            prev_time = candle.start_time

    @classmethod
    def validate_same_venue(
            cls,
            dataset_exchange: Optional[str],
            expected_exchange: Optional[str],
            require_known_venue: bool = False,
    ) -> None:
        """Reject historical datasets whose exchange venue differs from expected."""
        normalized_expected = (
            expected_exchange.strip().upper()
            if expected_exchange and expected_exchange.strip()
            else None
        )
        normalized_dataset = (
            dataset_exchange.strip().upper()
            if dataset_exchange and dataset_exchange.strip()
            else None
        )
        if normalized_expected is None:
            return
        if normalized_dataset is None:
            if require_known_venue:
                raise DatasetIntegrityError(
                    f"Historical dataset is missing venue metadata; "
                    f"expected {normalized_expected}."
                )
            return
        if normalized_dataset != normalized_expected:
            raise DatasetIntegrityError(
                f"Cross-venue historical data rejected: dataset venue "
                f"{normalized_dataset} does not match expected venue "
                f"{normalized_expected}."
            )
