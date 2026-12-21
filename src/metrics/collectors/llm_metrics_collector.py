from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from src.entities.llm_token_budget import LlmTokenUsageRecord
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.metrics.models.constants import (
    FallbackValue,
    MetricLabelKey,
    MetricName,
    MetricUnit,
)
from src.metrics.models.metric_type import AggregationType, MetricType
from src.metrics.services.metric_service import MetricService


_DEFAULT_RETENTION_SECONDS = 30 * 24 * 3600
_LLM_USAGE_RETENTION_SECONDS = 90 * 24 * 3600


@dataclass(frozen=True)
class _MetricSpec:
    name: MetricName
    metric_type: MetricType
    unit: MetricUnit
    description: str
    aggregation: AggregationType
    retention_seconds: int = _DEFAULT_RETENTION_SECONDS


_LLM_METRIC_SPECS: tuple[_MetricSpec, ...] = (
    _MetricSpec(
        name=MetricName.LLM_COST_ESTIMATED_TOTAL,
        metric_type=MetricType.COUNTER,
        unit=MetricUnit.CURRENCY,
        description="Cumulative estimated AI spend in USD.",
        aggregation=AggregationType.SUM,
        retention_seconds=_LLM_USAGE_RETENTION_SECONDS,
    ),
    _MetricSpec(
        name=MetricName.LLM_COST_PER_REQUEST,
        metric_type=MetricType.HISTOGRAM,
        unit=MetricUnit.CURRENCY,
        description="Estimated AI cost distribution per request in USD.",
        aggregation=AggregationType.AVG,
    ),
    _MetricSpec(
        name=MetricName.LLM_TOKENS_INPUT_TOTAL,
        metric_type=MetricType.COUNTER,
        unit=MetricUnit.COUNT,
        description="Total LLM input tokens consumed.",
        aggregation=AggregationType.SUM,
        retention_seconds=_LLM_USAGE_RETENTION_SECONDS,
    ),
    _MetricSpec(
        name=MetricName.LLM_TOKENS_OUTPUT_TOTAL,
        metric_type=MetricType.COUNTER,
        unit=MetricUnit.COUNT,
        description="Total LLM output tokens generated.",
        aggregation=AggregationType.SUM,
        retention_seconds=_LLM_USAGE_RETENTION_SECONDS,
    ),
    _MetricSpec(
        name=MetricName.LLM_TOKENS_CACHED_TOTAL,
        metric_type=MetricType.COUNTER,
        unit=MetricUnit.COUNT,
        description="Total prompt-cached LLM input tokens consumed.",
        aggregation=AggregationType.SUM,
        retention_seconds=_LLM_USAGE_RETENTION_SECONDS,
    ),
    _MetricSpec(
        name=MetricName.LLM_TOKENS_REASONING_TOTAL,
        metric_type=MetricType.COUNTER,
        unit=MetricUnit.COUNT,
        description="Total LLM reasoning tokens consumed.",
        aggregation=AggregationType.SUM,
        retention_seconds=_LLM_USAGE_RETENTION_SECONDS,
    ),
    _MetricSpec(
        name=MetricName.LLM_TOKENS_PER_REQUEST,
        metric_type=MetricType.HISTOGRAM,
        unit=MetricUnit.COUNT,
        description="Total token count distribution per LLM request.",
        aggregation=AggregationType.AVG,
    ),
    _MetricSpec(
        name=MetricName.LLM_REQUESTS_TOTAL,
        metric_type=MetricType.COUNTER,
        unit=MetricUnit.COUNT,
        description="Total finalized LLM requests.",
        aggregation=AggregationType.SUM,
        retention_seconds=_LLM_USAGE_RETENTION_SECONDS,
    ),
    _MetricSpec(
        name=MetricName.LLM_REQUEST_DURATION,
        metric_type=MetricType.HISTOGRAM,
        unit=MetricUnit.MILLISECONDS,
        description="End-to-end LLM request duration in milliseconds.",
        aggregation=AggregationType.AVG,
    ),
    _MetricSpec(
        name=MetricName.LLM_BUDGET_EXCEEDED_TOTAL,
        metric_type=MetricType.COUNTER,
        unit=MetricUnit.COUNT,
        description="Total LLM requests blocked or warned due to budget limits.",
        aggregation=AggregationType.SUM,
        retention_seconds=_LLM_USAGE_RETENTION_SECONDS,
    ),
    _MetricSpec(
        name=MetricName.LLM_BUDGET_FALLBACK_LOCAL_TOTAL,
        metric_type=MetricType.COUNTER,
        unit=MetricUnit.COUNT,
        description="Total LLM requests routed to a local fallback model.",
        aggregation=AggregationType.SUM,
    ),
    _MetricSpec(
        name=MetricName.LLM_BUDGET_DAILY_USAGE_PCT,
        metric_type=MetricType.GAUGE,
        unit=MetricUnit.RATIO,
        description="Current daily AI budget utilization ratio (0.0 to 1.0+).",
        aggregation=AggregationType.LAST,
    ),
    _MetricSpec(
        name=MetricName.LLM_BUDGET_MONTHLY_USAGE_PCT,
        metric_type=MetricType.GAUGE,
        unit=MetricUnit.RATIO,
        description="Current monthly AI budget utilization ratio (0.0 to 1.0+).",
        aggregation=AggregationType.LAST,
    ),
    _MetricSpec(
        name=MetricName.LLM_BUDGET_DAILY_COST_REMAINING,
        metric_type=MetricType.GAUGE,
        unit=MetricUnit.CURRENCY,
        description="Remaining daily monetary AI budget in USD.",
        aggregation=AggregationType.LAST,
    ),
)


class LlmMetricsCollector(ApplicationLoggingMixin):
    """Records bounded-cardinality AI cost, token, latency, and budget metrics."""

    def __init__(self, metric_service: MetricService) -> None:
        self._metric_service = metric_service
        self._register_definitions()

    @property
    def metric_service(self) -> MetricService:
        """Expose the underlying MetricService for shared usage reporting."""
        return self._metric_service

    def _register_definitions(self) -> None:
        for spec in _LLM_METRIC_SPECS:
            try:
                self._metric_service.register(
                    name=spec.name.value,
                    metric_type=spec.metric_type,
                    unit=spec.unit.value,
                    description=spec.description,
                    aggregation=spec.aggregation,
                    retention_seconds=spec.retention_seconds,
                )
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.warning(
                    "Could not register LLM metric '%s': %s",
                    spec.name.value,
                    exc,
                )

    @staticmethod
    def _build_usage_labels(record: LlmTokenUsageRecord) -> dict[str, str]:
        return {
            MetricLabelKey.PROVIDER.value: record.provider or FallbackValue.UNKNOWN.value,
            MetricLabelKey.MODEL_ID.value: record.model_id or FallbackValue.UNKNOWN.value,
            MetricLabelKey.CALLER_SOURCE.value: (
                record.caller_source or FallbackValue.UNKNOWN.value
            ),
            MetricLabelKey.OPERATION.value: (
                record.operation or FallbackValue.UNKNOWN.value
            ),
            MetricLabelKey.STATUS.value: record.status or FallbackValue.UNKNOWN.value,
            MetricLabelKey.IS_ESTIMATED.value: (
                FallbackValue.TRUE.value
                if record.is_estimated
                else FallbackValue.FALSE.value
            ),
        }

    def record_usage(
        self,
        record: LlmTokenUsageRecord,
        duration_ms: Optional[float] = None,
    ) -> None:
        """Emit counters and histograms for a finalized LLM usage record."""
        try:
            labels = self._build_usage_labels(record)
            self._metric_service.increment(
                MetricName.LLM_REQUESTS_TOTAL.value,
                value=1.0,
                labels=labels,
            )
            self._metric_service.increment(
                MetricName.LLM_TOKENS_INPUT_TOTAL.value,
                value=float(record.input_tokens),
                labels=labels,
            )
            self._metric_service.increment(
                MetricName.LLM_TOKENS_OUTPUT_TOTAL.value,
                value=float(record.output_tokens),
                labels=labels,
            )
            if record.cached_input_tokens > 0:
                self._metric_service.increment(
                    MetricName.LLM_TOKENS_CACHED_TOTAL.value,
                    value=float(record.cached_input_tokens),
                    labels=labels,
                )
            if record.reasoning_tokens > 0:
                self._metric_service.increment(
                    MetricName.LLM_TOKENS_REASONING_TOTAL.value,
                    value=float(record.reasoning_tokens),
                    labels=labels,
                )
            self._metric_service.observe(
                MetricName.LLM_TOKENS_PER_REQUEST.value,
                value=float(record.total_tokens),
                labels=labels,
            )
            if record.estimated_cost is not None:
                cost_value = float(record.estimated_cost)
                self._metric_service.increment(
                    MetricName.LLM_COST_ESTIMATED_TOTAL.value,
                    value=cost_value,
                    labels=labels,
                )
                self._metric_service.observe(
                    MetricName.LLM_COST_PER_REQUEST.value,
                    value=cost_value,
                    labels=labels,
                )
            if duration_ms is not None and duration_ms >= 0:
                self._metric_service.observe(
                    MetricName.LLM_REQUEST_DURATION.value,
                    value=float(duration_ms),
                    labels=labels,
                )
            self._metric_service.flush()
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.warning("Could not record LLM usage metrics: %s", exc)

    def record_budget_exceeded(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        model_id: str,
        caller_source: str,
        limit_type: str,
        window: str,
        enforcement_mode: str,
    ) -> None:
        """Record a budget breach event (hard rejection or soft warning)."""
        try:
            labels = {
                MetricLabelKey.MODEL_ID.value: model_id or FallbackValue.UNKNOWN.value,
                MetricLabelKey.CALLER_SOURCE.value: (
                    caller_source or FallbackValue.UNKNOWN.value
                ),
                MetricLabelKey.LIMIT_TYPE.value: (
                    limit_type or FallbackValue.UNKNOWN.value
                ),
                MetricLabelKey.WINDOW.value: window or FallbackValue.UNKNOWN.value,
                MetricLabelKey.ENFORCEMENT_MODE.value: (
                    enforcement_mode or FallbackValue.UNKNOWN.value
                ),
            }
            self._metric_service.increment(
                MetricName.LLM_BUDGET_EXCEEDED_TOTAL.value,
                value=1.0,
                labels=labels,
            )
            self._metric_service.flush()
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.warning(
                "Could not record LLM budget exceeded metric: %s",
                exc,
            )

    def record_fallback_local(
        self,
        from_model_id: str,
        to_model_id: str,
        caller_source: str,
    ) -> None:
        """Record a request routed to a compatible local fallback model."""
        try:
            labels = {
                MetricLabelKey.MODEL_ID.value: (
                    from_model_id or FallbackValue.UNKNOWN.value
                ),
                MetricLabelKey.CALLER_SOURCE.value: (
                    caller_source or FallbackValue.UNKNOWN.value
                ),
                MetricLabelKey.REASON.value: (
                    to_model_id or FallbackValue.UNKNOWN.value
                ),
            }
            self._metric_service.increment(
                MetricName.LLM_BUDGET_FALLBACK_LOCAL_TOTAL.value,
                value=1.0,
                labels=labels,
            )
            self._metric_service.flush()
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.warning(
                "Could not record LLM fallback local metric: %s",
                exc,
            )

    def record_budget_utilization(
        self,
        model_id: str,
        daily_pct: Optional[float],
        monthly_pct: Optional[float],
        daily_cost_remaining: Optional[float],
    ) -> None:
        """Update utilization and remaining-cost gauges for a model."""
        try:
            labels = {
                MetricLabelKey.MODEL_ID.value: model_id or FallbackValue.UNKNOWN.value,
            }
            recorded = False
            if daily_pct is not None:
                self._metric_service.gauge(
                    MetricName.LLM_BUDGET_DAILY_USAGE_PCT.value,
                    value=float(daily_pct),
                    labels=labels,
                )
                recorded = True
            if monthly_pct is not None:
                self._metric_service.gauge(
                    MetricName.LLM_BUDGET_MONTHLY_USAGE_PCT.value,
                    value=float(monthly_pct),
                    labels=labels,
                )
                recorded = True
            if daily_cost_remaining is not None:
                self._metric_service.gauge(
                    MetricName.LLM_BUDGET_DAILY_COST_REMAINING.value,
                    value=float(daily_cost_remaining),
                    labels=labels,
                )
                recorded = True
            if recorded:
                self._metric_service.flush()
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.warning(
                "Could not record LLM budget utilization metrics: %s",
                exc,
            )
