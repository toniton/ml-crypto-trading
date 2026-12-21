from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from src.database.tenant_context import TenantContext
from src.entities.llm_token_budget import LlmTokenUsageRecord
from src.metrics.collectors.llm_metrics_collector import LlmMetricsCollector
from src.metrics.services.llm_metrics_usage_reporter import LlmMetricsUsageReporter
from src.metrics.services.metric_service import MetricService


def _make_record(
    *,
    reservation_id: str,
    model_id: str,
    caller_source: str,
    input_tokens: int,
    output_tokens: int,
    reasoning_tokens: int = 0,
    estimated_cost: Decimal | None = Decimal("0.01"),
) -> LlmTokenUsageRecord:
    return LlmTokenUsageRecord(
        reservation_id=reservation_id,
        request_id=reservation_id,
        model_id=model_id,
        provider="deepseek",
        caller_source=caller_source,
        status="completed",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        total_tokens=input_tokens + output_tokens + reasoning_tokens,
        estimated_cost=estimated_cost,
        currency="USD",
        pricing_version="2026-12",
    )


class TestLlmMetricsUsageReporter:
    """Unit tests verifying metrics-only LLM usage breakdown reporting."""

    def test_derives_summary_daily_by_caller_and_by_model(self, db_manager) -> None:
        service = MetricService(db_manager)
        collector = LlmMetricsCollector(service)
        reporter = LlmMetricsUsageReporter(service)

        collector.record_usage(
            _make_record(
                reservation_id="r1",
                model_id="deepseek-chat",
                caller_source="oracle",
                input_tokens=100,
                output_tokens=50,
                reasoning_tokens=25,
                estimated_cost=Decimal("0.0125"),
            )
        )
        collector.record_usage(
            _make_record(
                reservation_id="r2",
                model_id="groq-qwen",
                caller_source="chat",
                input_tokens=200,
                output_tokens=100,
                estimated_cost=Decimal("0.0075"),
            )
        )
        # Unpriced model has estimated_cost=None -> must still appear with 0.0 cost
        collector.record_usage(
            _make_record(
                reservation_id="r3",
                model_id="custom-unpriced",
                caller_source="oracle",
                input_tokens=40,
                output_tokens=10,
                estimated_cost=None,
            )
        )

        now = datetime.now(timezone.utc)
        window_start = now - timedelta(days=7)
        report = reporter.get_usage_report(window_start=window_start, now=now)

        assert report["summary"] == {
            "input_tokens": 340,
            "output_tokens": 160,
            "total_tokens": 525,  # includes 25 reasoning tokens
            "estimated_cost": 0.02,
            "requests": 3,
        }
        assert len(report["daily"]) == 1
        assert report["daily"][0]["total_tokens"] == 525

        # by_caller sorted descending by total_tokens: chat (300) > oracle (225)
        assert [c["caller_source"] for c in report["by_caller"]] == ["chat", "oracle"]
        assert report["by_caller"][0]["total_tokens"] == 300
        assert report["by_caller"][1]["total_tokens"] == 225

        # by_model includes unpriced model with 0.0 cost
        by_model = {m["model_id"]: m for m in report["by_model"]}
        assert list(by_model.keys()) == ["groq-qwen", "deepseek-chat", "custom-unpriced"]
        assert by_model["custom-unpriced"]["estimated_cost"] == 0.0
        assert by_model["custom-unpriced"]["total_tokens"] == 50
        assert by_model["deepseek-chat"]["total_tokens"] == 175

    def test_filters_by_model_id_and_tenant_scope(self, db_manager) -> None:
        service = MetricService(db_manager)
        collector = LlmMetricsCollector(service)
        reporter = LlmMetricsUsageReporter(service)

        with TenantContext.scope("tenant-a"):
            collector.record_usage(
                _make_record(
                    reservation_id="ta-1",
                    model_id="deepseek-chat",
                    caller_source="oracle",
                    input_tokens=100,
                    output_tokens=20,
                    estimated_cost=Decimal("0.01"),
                )
            )
            collector.record_usage(
                _make_record(
                    reservation_id="ta-2",
                    model_id="groq-qwen",
                    caller_source="chat",
                    input_tokens=50,
                    output_tokens=10,
                    estimated_cost=Decimal("0.005"),
                )
            )
        with TenantContext.scope("tenant-b"):
            collector.record_usage(
                _make_record(
                    reservation_id="tb-1",
                    model_id="deepseek-chat",
                    caller_source="chat",
                    input_tokens=900,
                    output_tokens=100,
                    estimated_cost=Decimal("0.50"),
                )
            )

        now = datetime.now(timezone.utc)
        window_start = now - timedelta(days=7)

        with TenantContext.scope("tenant-a"):
            filtered = reporter.get_usage_report(
                window_start=window_start,
                now=now,
                model_id="deepseek-chat",
            )
        assert filtered["summary"]["requests"] == 1
        assert filtered["summary"]["total_tokens"] == 120
        assert filtered["summary"]["estimated_cost"] == 0.01
        assert [m["model_id"] for m in filtered["by_model"]] == ["deepseek-chat"]

    def test_empty_window_returns_zeroed_report(self, db_manager) -> None:
        service = MetricService(db_manager)
        LlmMetricsCollector(service)
        reporter = LlmMetricsUsageReporter(service)

        now = datetime.now(timezone.utc)
        report = reporter.get_usage_report(window_start=now - timedelta(days=7), now=now)
        assert report == LlmMetricsUsageReporter.empty_report()
