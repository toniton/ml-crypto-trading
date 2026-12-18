from __future__ import annotations

import abc
from datetime import datetime
from typing import Any, Optional

from src.database.repositories.base_repository import BaseRepository
from src.entities.llm_token_budget import (
    CostEstimate,
    ExtractedTokenUsage,
    LlmTokenUsageRecord,
    WindowUsageTotals,
)


class LlmTokenUsageRepository(BaseRepository[LlmTokenUsageRecord]):
    """Repository interface for reserved and finalized LLM token & cost records."""

    @abc.abstractmethod
    def create_reservation(self, record: LlmTokenUsageRecord) -> LlmTokenUsageRecord:
        raise NotImplementedError()

    @abc.abstractmethod
    def finalize_reservation(
            self,
            reservation_id: str,
            status: str,
            usage: ExtractedTokenUsage,
            cost: CostEstimate,
    ) -> Optional[LlmTokenUsageRecord]:
        raise NotImplementedError()

    @abc.abstractmethod
    def expire_stale_reservations(self, now: datetime) -> int:
        raise NotImplementedError()

    @abc.abstractmethod
    def sum_window_usage(
            self,
            model_id: Optional[str],
            window_start: datetime,
            now: datetime,
    ) -> WindowUsageTotals:
        raise NotImplementedError()

    @abc.abstractmethod
    def get_usage_breakdown(
            self,
            window_start: datetime,
            model_id: Optional[str] = None,
    ) -> dict[str, Any]:
        raise NotImplementedError()
