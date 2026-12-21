from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from src.core.interfaces.database_manager import DatabaseManager
from src.database.repositories.providers.postgres_llm_token_budget_repository import (
    PostgresLlmTokenBudgetRepository,
)
from src.database.repositories.providers.postgres_llm_token_usage_repository import (
    PostgresLlmTokenUsageRepository,
)
from src.entities.llm_token_budget import (
    ExtractedTokenUsage,
    LlmTokenBudget,
    LlmTokenUsageRecord,
    UsageStatus,
    WindowUsageTotals,
)
from src.llm.llm_pricing_service import LlmPricingService
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.metrics.collectors.llm_metrics_collector import LlmMetricsCollector
from src.metrics.services.llm_metrics_usage_reporter import LlmMetricsUsageReporter


class LlmUsageRecorder(ApplicationLoggingMixin):
    """Coordinates persistence of reserved and finalized token/cost usage records."""

    def __init__(
            self,
            db_manager: DatabaseManager,
            pricing_service: LlmPricingService,
            metrics_collector: Optional[LlmMetricsCollector] = None,
            usage_reporter: Optional[LlmMetricsUsageReporter] = None,
    ):
        self._db_manager = db_manager
        self._pricing_service = pricing_service
        self._metrics_collector = metrics_collector
        self._usage_reporter = usage_reporter or (
            LlmMetricsUsageReporter(metrics_collector.metric_service)
            if metrics_collector is not None
            else None
        )

    def finalize_usage(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            reservation_id: str,
            model_id: str,
            usage: ExtractedTokenUsage,
            status: UsageStatus = "completed",
            duration_ms: Optional[float] = None,
    ) -> Optional[LlmTokenUsageRecord]:
        """Finalize a reserved usage ledger row with actual tokens and computed cost."""
        updated_record: Optional[LlmTokenUsageRecord] = None
        try:
            with self._db_manager.get_unit_of_work() as uow:
                budget_repo = uow.get_repository(PostgresLlmTokenBudgetRepository)
                usage_repo = uow.get_repository(PostgresLlmTokenUsageRepository)

                budget_override = budget_repo.get_by_model_id(model_id)
                resolved_override = (
                    budget_override
                    if isinstance(budget_override, LlmTokenBudget)
                    else None
                )
                cost = self._pricing_service.estimate_cost(
                    model_id=model_id,
                    usage=usage,
                    budget_override=resolved_override,
                )

                updated = usage_repo.finalize_reservation(
                    reservation_id=reservation_id,
                    status=status,
                    usage=usage,
                    cost=cost,
                )
                updated_record = (
                    updated if isinstance(updated, LlmTokenUsageRecord) else None
                )
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.warning(
                "Could not finalize LLM token reservation '%s': %s",
                reservation_id,
                exc,
            )
            return None

        if updated_record is not None and self._metrics_collector is not None:
            self._metrics_collector.record_usage(
                updated_record,
                duration_ms=duration_ms,
            )
        return updated_record

    def get_window_totals(
            self,
            model_id: Optional[str],
            window_start: datetime,
            now: datetime,
    ) -> WindowUsageTotals:
        """Query aggregated usage over a time window."""
        try:
            with self._db_manager.get_unit_of_work() as uow:
                usage_repo = uow.get_repository(PostgresLlmTokenUsageRepository)
                totals = usage_repo.sum_window_usage(
                    model_id=model_id,
                    window_start=window_start,
                    now=now,
                )
                if isinstance(totals, WindowUsageTotals):
                    return totals
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.debug("Could not query LLM window usage: %s", exc)
        return WindowUsageTotals()

    def get_usage_report(
            self,
            window_start: datetime,
            model_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Return multi-dimensional usage and cost breakdown from MetricService."""
        if self._usage_reporter is None:
            return LlmMetricsUsageReporter.empty_report()
        return self._usage_reporter.get_usage_report(
            window_start=window_start,
            model_id=model_id,
        )
