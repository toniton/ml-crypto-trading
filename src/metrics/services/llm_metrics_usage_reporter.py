from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.metrics.models.constants import FallbackValue, MetricLabelKey, MetricName
from src.metrics.models.metric_query import MetricQuery
from src.metrics.models.metric_type import AggregationType
from src.metrics.services.metric_service import MetricService

_DAY_SECONDS = 86400
_COST_QUANTUM = Decimal("0.00000001")

_METRIC_FIELDS: tuple[tuple[str, str], ...] = (
    (MetricName.LLM_TOKENS_INPUT_TOTAL.value, "input_tokens"),
    (MetricName.LLM_TOKENS_OUTPUT_TOTAL.value, "output_tokens"),
    (MetricName.LLM_TOKENS_REASONING_TOTAL.value, "reasoning_tokens"),
    (MetricName.LLM_COST_ESTIMATED_TOTAL.value, "estimated_cost"),
    (MetricName.LLM_REQUESTS_TOTAL.value, "requests"),
)
_METRIC_NAMES: tuple[str, ...] = tuple(name for name, _ in _METRIC_FIELDS)
_FIELD_BY_METRIC: dict[str, str] = dict(_METRIC_FIELDS)


@dataclass
class _UsageBucket:
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    estimated_cost: Decimal = field(default_factory=lambda: Decimal("0"))
    requests: int = 0

    def add(self, field_name: str, value: float) -> None:
        if field_name == "input_tokens":
            self.input_tokens += int(round(value))
        elif field_name == "output_tokens":
            self.output_tokens += int(round(value))
        elif field_name == "reasoning_tokens":
            self.reasoning_tokens += int(round(value))
        elif field_name == "estimated_cost":
            self.estimated_cost += Decimal(str(value))
        elif field_name == "requests":
            self.requests += int(round(value))

    def to_dict(self, key_field: str, key_value: str) -> dict[str, Any]:
        total_tokens = self.input_tokens + self.output_tokens + self.reasoning_tokens
        return {
            key_field: key_value,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": total_tokens,
            "estimated_cost": float(self.estimated_cost.quantize(_COST_QUANTUM)),
            "requests": self.requests,
        }


class LlmMetricsUsageReporter(ApplicationLoggingMixin):
    """Derives multi-dimensional LLM usage and cost reports from MetricService."""

    def __init__(self, metric_service: MetricService) -> None:
        self._metric_service = metric_service

    @staticmethod
    def empty_report() -> dict[str, Any]:
        """Return an empty usage report matching the /api/v1/llm/usage contract."""
        return {
            "summary": {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "estimated_cost": 0.0,
                "requests": 0,
            },
            "daily": [],
            "by_caller": [],
            "by_model": [],
        }

    def _query_daily(
            self,
            window_start: datetime,
            end: datetime,
            labels: dict[str, str],
    ) -> dict[str, _UsageBucket]:
        buckets: dict[str, _UsageBucket] = {}
        series_list = self._metric_service.query(
            MetricQuery(
                metric_names=_METRIC_NAMES,
                start_time=window_start,
                end_time=end,
                interval_seconds=_DAY_SECONDS,
                aggregation=AggregationType.SUM,
                labels=labels,
            )
        )
        for series in series_list:
            field_name = _FIELD_BY_METRIC.get(series.name)
            if field_name is None:
                continue
            for point in series.points:
                day_key = point.timestamp.astimezone(timezone.utc).strftime("%Y-%m-%d")
                buckets.setdefault(day_key, _UsageBucket()).add(field_name, point.value)
        return buckets

    def _query_grouped(
            self,
            window_start: datetime,
            end: datetime,
            labels: dict[str, str],
            group_key: str,
    ) -> dict[str, _UsageBucket]:
        buckets: dict[str, _UsageBucket] = {}
        full_window_seconds = max(
            _DAY_SECONDS,
            int((end - window_start).total_seconds()) + _DAY_SECONDS,
        )
        series_list = self._metric_service.query(
            MetricQuery(
                metric_names=_METRIC_NAMES,
                start_time=window_start,
                end_time=end,
                interval_seconds=full_window_seconds,
                aggregation=AggregationType.SUM,
                labels=labels,
                group_by=(group_key,),
            )
        )
        for series in series_list:
            field_name = _FIELD_BY_METRIC.get(series.name)
            if field_name is None:
                continue
            key_value = series.labels.get(group_key) or FallbackValue.UNKNOWN.value
            bucket = buckets.setdefault(key_value, _UsageBucket())
            for point in series.points:
                bucket.add(field_name, point.value)
        return buckets

    @staticmethod
    def _build_summary(daily_buckets: dict[str, _UsageBucket]) -> dict[str, Any]:
        input_tokens = sum(b.input_tokens for b in daily_buckets.values())
        output_tokens = sum(b.output_tokens for b in daily_buckets.values())
        reasoning_tokens = sum(b.reasoning_tokens for b in daily_buckets.values())
        estimated_cost = sum(
            (b.estimated_cost for b in daily_buckets.values()),
            Decimal("0"),
        )
        requests = sum(b.requests for b in daily_buckets.values())
        return {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens + reasoning_tokens,
            "estimated_cost": float(estimated_cost.quantize(_COST_QUANTUM)),
            "requests": requests,
        }

    def get_usage_report(
            self,
            window_start: datetime,
            now: Optional[datetime] = None,
            model_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Return summary, daily, by_caller, and by_model usage derived from metrics."""
        end = now or datetime.now(timezone.utc)
        labels = {MetricLabelKey.MODEL_ID.value: model_id} if model_id else {}
        try:
            daily_buckets = self._query_daily(window_start, end, labels)
            caller_buckets = self._query_grouped(
                window_start,
                end,
                labels,
                MetricLabelKey.CALLER_SOURCE.value,
            )
            model_buckets = self._query_grouped(
                window_start,
                end,
                labels,
                MetricLabelKey.MODEL_ID.value,
            )
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.warning("Could not query LLM usage metrics report: %s", exc)
            return self.empty_report()

        daily = [
            daily_buckets[day].to_dict("date", day)
            for day in sorted(daily_buckets.keys())
        ]
        by_caller = sorted(
            (
                bucket.to_dict(MetricLabelKey.CALLER_SOURCE.value, caller)
                for caller, bucket in caller_buckets.items()
            ),
            key=lambda item: (-item["total_tokens"], item["caller_source"]),
        )
        by_model = sorted(
            (
                bucket.to_dict(MetricLabelKey.MODEL_ID.value, model)
                for model, bucket in model_buckets.items()
            ),
            key=lambda item: (-item["total_tokens"], item["model_id"]),
        )
        return {
            "summary": self._build_summary(daily_buckets),
            "daily": daily,
            "by_caller": by_caller,
            "by_model": by_model,
        }
