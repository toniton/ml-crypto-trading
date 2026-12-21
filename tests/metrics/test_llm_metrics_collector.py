from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from src.entities.llm_token_budget import LlmTokenUsageRecord
from src.metrics.collectors.llm_metrics_collector import LlmMetricsCollector
from src.metrics.models.constants import MetricLabelKey, MetricName
from src.metrics.models.metric_query import MetricQuery
from src.metrics.services.metric_service import MetricService


class _FailingMetricService:
    """Stub MetricService that always raises on register/increment/gauge/observe."""

    def register(self, *args, **kwargs):
        raise RuntimeError("storage unavailable")

    def increment(self, *args, **kwargs):
        raise RuntimeError("storage unavailable")

    def gauge(self, *args, **kwargs):
        raise RuntimeError("storage unavailable")

    def observe(self, *args, **kwargs):
        raise RuntimeError("storage unavailable")

    def flush(self):
        raise RuntimeError("storage unavailable")


def _build_record(
    *,
    estimated_cost: Decimal | None = Decimal("0.0125"),
    cached_input_tokens: int = 20,
    reasoning_tokens: int = 10,
) -> LlmTokenUsageRecord:
    return LlmTokenUsageRecord(
        reservation_id="res-secret-123",
        request_id="req-secret-456",
        model_id="deepseek-chat",
        provider="deepseek",
        caller_source="oracle",
        agent_name="oracle_agent",
        workflow="market_analysis",
        operation="generate",
        status="completed",
        input_tokens=100,
        output_tokens=50,
        cached_input_tokens=cached_input_tokens,
        reasoning_tokens=reasoning_tokens,
        total_tokens=180,
        estimated_cost=estimated_cost,
        currency="USD",
        pricing_version="2026-04-01",
        is_estimated=False,
    )


class TestLlmMetricsCollector:
    """Unit tests for LlmMetricsCollector registration, emission, and resilience."""

    def test_registers_all_llm_metric_definitions(self, db_manager) -> None:
        service = MetricService(db_manager)
        LlmMetricsCollector(service)

        registered = set(service.registered_names())
        expected = {
            MetricName.LLM_COST_ESTIMATED_TOTAL.value,
            MetricName.LLM_COST_PER_REQUEST.value,
            MetricName.LLM_TOKENS_INPUT_TOTAL.value,
            MetricName.LLM_TOKENS_OUTPUT_TOTAL.value,
            MetricName.LLM_TOKENS_CACHED_TOTAL.value,
            MetricName.LLM_TOKENS_REASONING_TOTAL.value,
            MetricName.LLM_TOKENS_PER_REQUEST.value,
            MetricName.LLM_REQUESTS_TOTAL.value,
            MetricName.LLM_REQUEST_DURATION.value,
            MetricName.LLM_BUDGET_EXCEEDED_TOTAL.value,
            MetricName.LLM_BUDGET_FALLBACK_LOCAL_TOTAL.value,
            MetricName.LLM_BUDGET_DAILY_USAGE_PCT.value,
            MetricName.LLM_BUDGET_MONTHLY_USAGE_PCT.value,
            MetricName.LLM_BUDGET_DAILY_COST_REMAINING.value,
        }
        assert expected.issubset(registered)

        ninety_days = 90 * 24 * 3600
        thirty_days = 30 * 24 * 3600
        assert (
            service.get_definition(MetricName.LLM_COST_ESTIMATED_TOTAL.value).retention_seconds
            == ninety_days
        )
        assert (
            service.get_definition(MetricName.LLM_TOKENS_INPUT_TOTAL.value).retention_seconds
            == ninety_days
        )
        assert (
            service.get_definition(MetricName.LLM_TOKENS_OUTPUT_TOTAL.value).retention_seconds
            == ninety_days
        )
        assert (
            service.get_definition(MetricName.LLM_REQUESTS_TOTAL.value).retention_seconds
            == ninety_days
        )
        assert (
            service.get_definition(MetricName.LLM_BUDGET_EXCEEDED_TOTAL.value).retention_seconds
            == ninety_days
        )
        assert (
            service.get_definition(MetricName.LLM_REQUEST_DURATION.value).retention_seconds
            == thirty_days
        )
        assert (
            service.get_definition(MetricName.LLM_BUDGET_DAILY_USAGE_PCT.value).retention_seconds
            == thirty_days
        )

    def test_record_usage_emits_bounded_labels_and_cost(self, db_manager) -> None:
        service = MetricService(db_manager)
        collector = LlmMetricsCollector(service)
        record = _build_record()

        collector.record_usage(record, duration_ms=245.5)

        cost_series = service.query(
            MetricQuery(
                metric_names=(MetricName.LLM_COST_ESTIMATED_TOTAL.value,),
                interval_seconds=3600,
                labels={
                    MetricLabelKey.MODEL_ID.value: "deepseek-chat",
                    MetricLabelKey.CALLER_SOURCE.value: "oracle",
                    MetricLabelKey.PROVIDER.value: "deepseek",
                    MetricLabelKey.STATUS.value: "completed",
                },
            )
        )
        assert len(cost_series) == 1
        assert cost_series[0].points[0].value == 0.0125

        start = datetime.fromtimestamp(0, tz=timezone.utc)
        end = datetime(2100, 1, 1, tzinfo=timezone.utc)
        with db_manager.get_unit_of_work() as uow:
            from src.database.repositories.providers.postgres_metric_repository import (
                PostgresMetricRepository,
            )

            repo = uow.get_repository(PostgresMetricRepository)
            defn = repo.get_definition(MetricName.LLM_REQUESTS_TOTAL.value)
            samples = repo.get_samples(defn.id, start, end)

        assert len(samples) == 1
        assert "request_id" not in samples[0].labels
        assert "reservation_id" not in samples[0].labels
        assert samples[0].labels[MetricLabelKey.IS_ESTIMATED.value] == "false"

        duration_series = service.query(
            MetricQuery(
                metric_names=(MetricName.LLM_REQUEST_DURATION.value,),
                interval_seconds=3600,
            )
        )
        assert duration_series[0].points[0].value == 245.5

        cached_series = service.query(
            MetricQuery(
                metric_names=(MetricName.LLM_TOKENS_CACHED_TOTAL.value,),
                interval_seconds=3600,
            )
        )
        assert cached_series[0].points[0].value == 20.0

    def test_unpriced_model_skips_cost_metrics(self, db_manager) -> None:
        service = MetricService(db_manager)
        collector = LlmMetricsCollector(service)
        record = _build_record(
            estimated_cost=None,
            cached_input_tokens=0,
            reasoning_tokens=0,
        )

        collector.record_usage(record)

        cost_series = service.query(
            MetricQuery(
                metric_names=(MetricName.LLM_COST_ESTIMATED_TOTAL.value,),
                interval_seconds=3600,
            )
        )
        assert cost_series[0].points == ()

        req_series = service.query(
            MetricQuery(
                metric_names=(MetricName.LLM_REQUESTS_TOTAL.value,),
                interval_seconds=3600,
            )
        )
        assert req_series[0].points[0].value == 1.0

    def test_record_budget_events_and_utilization(self, db_manager) -> None:
        service = MetricService(db_manager)
        collector = LlmMetricsCollector(service)

        collector.record_budget_exceeded(
            model_id="deepseek-chat",
            caller_source="oracle",
            limit_type="cost",
            window="daily",
            enforcement_mode="hard",
        )
        collector.record_fallback_local(
            from_model_id="deepseek-chat",
            to_model_id="ollama-local",
            caller_source="chat",
        )
        collector.record_budget_utilization(
            model_id="deepseek-chat",
            daily_pct=0.75,
            monthly_pct=0.40,
            daily_cost_remaining=1.25,
        )

        exceeded = service.query(
            MetricQuery(
                metric_names=(MetricName.LLM_BUDGET_EXCEEDED_TOTAL.value,),
                interval_seconds=3600,
                labels={MetricLabelKey.ENFORCEMENT_MODE.value: "hard"},
            )
        )
        assert exceeded[0].points[0].value == 1.0

        fallback = service.query(
            MetricQuery(
                metric_names=(MetricName.LLM_BUDGET_FALLBACK_LOCAL_TOTAL.value,),
                interval_seconds=3600,
                labels={MetricLabelKey.REASON.value: "ollama-local"},
            )
        )
        assert fallback[0].points[0].value == 1.0

        daily_pct = service.query(
            MetricQuery(
                metric_names=(MetricName.LLM_BUDGET_DAILY_USAGE_PCT.value,),
                interval_seconds=3600,
                labels={MetricLabelKey.MODEL_ID.value: "deepseek-chat"},
            )
        )
        assert daily_pct[0].points[0].value == 0.75

        remaining = service.query(
            MetricQuery(
                metric_names=(MetricName.LLM_BUDGET_DAILY_COST_REMAINING.value,),
                interval_seconds=3600,
            )
        )
        assert remaining[0].points[0].value == 1.25

    def test_storage_errors_do_not_raise(self) -> None:
        collector = LlmMetricsCollector(_FailingMetricService())  # type: ignore[arg-type]

        collector.record_usage(_build_record(), duration_ms=100.0)
        collector.record_budget_exceeded("m", "oracle", "cost", "daily", "hard")
        collector.record_fallback_local("m", "local", "interactive")
        collector.record_budget_utilization("m", 0.5, 0.2, 2.5)
