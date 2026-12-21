from datetime import datetime, timezone

from src.database.repositories.providers.postgres_metric_repository import (
    PostgresMetricRepository,
)
from src.database.tenant_context import TenantContext
from src.metrics.models.metric_query import MetricQuery
from src.metrics.models.metric_type import AggregationType, MetricType
from src.metrics.services.metric_service import MetricService


def _ts(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


class TestMetricService:
    def test_register_sets_default_aggregation(self, db_manager):
        service = MetricService(db_manager)

        counter = service.register("http.requests", metric_type=MetricType.COUNTER)
        gauge = service.register("queue.depth", metric_type=MetricType.GAUGE)
        histogram = service.register("http.duration", metric_type=MetricType.HISTOGRAM)

        assert counter.aggregation == AggregationType.SUM
        assert gauge.aggregation == AggregationType.LAST
        assert histogram.aggregation == AggregationType.AVG

    def test_increment_counter_sums_within_buckets(self, db_manager):
        service = MetricService(db_manager)
        service.increment("http.requests", value=1, timestamp=_ts(0))
        service.increment("http.requests", value=2, timestamp=_ts(0))
        service.increment("http.requests", value=3, timestamp=_ts(61))

        series = service.query(MetricQuery(metric_names=("http.requests",), interval_seconds=60))

        assert len(series) == 1
        assert [point.value for point in series[0].points] == [3.0, 3.0]

    def test_gauge_uses_last_aggregation(self, db_manager):
        service = MetricService(db_manager)
        service.gauge("portfolio.balance", value=100.0, timestamp=_ts(0))
        service.gauge("portfolio.balance", value=150.0, timestamp=_ts(10))

        series = service.query(MetricQuery(metric_names=("portfolio.balance",), interval_seconds=60))

        assert [point.value for point in series[0].points] == [150.0]

    def test_observe_uses_avg_aggregation(self, db_manager):
        service = MetricService(db_manager)
        service.observe("http.request.duration", value=10.0, timestamp=_ts(0))
        service.observe("http.request.duration", value=20.0, timestamp=_ts(0))

        series = service.query(MetricQuery(metric_names=("http.request.duration",), interval_seconds=60))

        assert [point.value for point in series[0].points] == [15.0]

    def test_query_filters_by_labels(self, db_manager):
        service = MetricService(db_manager)
        service.increment("http.requests", labels={"route": "/orders"}, timestamp=_ts(0))
        service.increment("http.requests", labels={"route": "/balance"}, timestamp=_ts(0))

        series = service.query(MetricQuery(
            metric_names=("http.requests",),
            interval_seconds=60,
            labels={"route": "/orders"},
        ))

        assert [point.value for point in series[0].points] == [1.0]

    def test_flush_persists_buffered_samples(self, db_manager):
        service = MetricService(db_manager)
        service.increment("http.requests", timestamp=_ts(0))
        assert service._buffer.__len__() == 1

        service.flush()

        assert service._buffer.__len__() == 0
        series = service.query(MetricQuery(metric_names=("http.requests",), interval_seconds=60))
        assert [point.value for point in series[0].points] == [1.0]

    def test_registered_names(self, db_manager):
        service = MetricService(db_manager)
        service.increment("http.requests")
        service.increment("http.errors")

        assert service.registered_names() == ["http.errors", "http.requests"]

    def test_register_is_idempotent(self, db_manager):
        service1 = MetricService(db_manager)
        def1 = service1.register("runtime.uptime", metric_type=MetricType.GAUGE)

        # Same service instance register call
        def2 = service1.register("runtime.uptime", metric_type=MetricType.GAUGE)
        assert def1.id == def2.id

        # New service instance against same database (simulating process restart)
        service2 = MetricService(db_manager)
        def3 = service2.register("runtime.uptime", metric_type=MetricType.GAUGE)
        assert def1.id == def3.id

    def test_group_by_single_and_multi_key_with_unknown_fallback(self, db_manager):
        service = MetricService(db_manager)
        service.increment(
            "llm.cost.estimated.total",
            value=1.0,
            labels={"model_id": "deepseek-chat", "caller_source": "oracle"},
            timestamp=_ts(0),
        )
        service.increment(
            "llm.cost.estimated.total",
            value=2.0,
            labels={"model_id": "deepseek-chat", "caller_source": "chat"},
            timestamp=_ts(10),
        )
        service.increment(
            "llm.cost.estimated.total",
            value=0.5,
            labels={"model_id": "groq-qwen"},
            timestamp=_ts(20),
        )

        by_model = service.query(
            MetricQuery(
                metric_names=("llm.cost.estimated.total",),
                interval_seconds=60,
                group_by=("model_id",),
            )
        )
        assert [(s.labels, s.points[0].value) for s in by_model] == [
            ({"model_id": "deepseek-chat"}, 3.0),
            ({"model_id": "groq-qwen"}, 0.5),
        ]

        by_both = service.query(
            MetricQuery(
                metric_names=("llm.cost.estimated.total",),
                interval_seconds=60,
                group_by=("model_id", "caller_source"),
            )
        )
        assert [(s.labels, s.points[0].value) for s in by_both] == [
            ({"model_id": "deepseek-chat", "caller_source": "chat"}, 2.0),
            ({"model_id": "deepseek-chat", "caller_source": "oracle"}, 1.0),
            ({"model_id": "groq-qwen", "caller_source": "unknown"}, 0.5),
        ]

    def test_group_by_combined_with_label_filter_and_avg(self, db_manager):
        service = MetricService(db_manager)
        service.observe(
            "llm.request.duration",
            value=100.0,
            labels={"model_id": "m1", "caller_source": "oracle"},
            timestamp=_ts(0),
        )
        service.observe(
            "llm.request.duration",
            value=200.0,
            labels={"model_id": "m1", "caller_source": "oracle"},
            timestamp=_ts(10),
        )
        service.observe(
            "llm.request.duration",
            value=50.0,
            labels={"model_id": "m2", "caller_source": "chat"},
            timestamp=_ts(20),
        )

        series = service.query(
            MetricQuery(
                metric_names=("llm.request.duration",),
                interval_seconds=60,
                aggregation=AggregationType.AVG,
                labels={"caller_source": "oracle"},
                group_by=("model_id",),
            )
        )
        assert len(series) == 1
        assert series[0].labels == {"model_id": "m1"}
        assert [p.value for p in series[0].points] == [150.0]

    def test_register_upgrades_retention_without_downgrading(self, db_manager):
        thirty_days = 30 * 24 * 3600
        ninety_days = 90 * 24 * 3600
        service1 = MetricService(db_manager)
        d1 = service1.register(
            "llm.tokens.input.total",
            metric_type=MetricType.COUNTER,
            retention_seconds=thirty_days,
        )
        assert d1.retention_seconds == thirty_days

        # Upgrade cached definition
        d2 = service1.register(
            "llm.tokens.input.total",
            metric_type=MetricType.COUNTER,
            retention_seconds=ninety_days,
        )
        assert d2.retention_seconds == ninety_days

        # Verify persisted across a new MetricService instance and never downgrades
        service2 = MetricService(db_manager)
        d3 = service2.register(
            "llm.tokens.input.total",
            metric_type=MetricType.COUNTER,
            retention_seconds=thirty_days,
        )
        assert d3.retention_seconds == ninety_days

        # Also upgrade uncached DB definition
        service3 = MetricService(db_manager)
        service3.register("llm.cost.test", metric_type=MetricType.COUNTER, retention_seconds=100)
        service4 = MetricService(db_manager)
        d4 = service4.register("llm.cost.test", metric_type=MetricType.COUNTER, retention_seconds=500)
        assert d4.retention_seconds == 500

    def test_register_handles_mock_db_definition_without_type_error(self):
        from unittest.mock import MagicMock

        mock_db = MagicMock()
        mock_repo = mock_db.get_unit_of_work.return_value.__enter__.return_value.get_repository.return_value
        mock_def = MagicMock()
        mock_repo.get_definition.return_value = mock_def

        service = MetricService(mock_db)
        result = service.register("http.requests", metric_type=MetricType.COUNTER)
        cached_result = service.register("http.requests", metric_type=MetricType.COUNTER)

        assert result is mock_def
        assert cached_result is mock_def
        mock_repo.update_definition_retention.assert_not_called()

    def test_samples_are_tenant_isolated_on_mixed_flush(self, db_manager):
        service = MetricService(db_manager)

        with TenantContext.scope("tenant-a"):
            service.increment("llm.cost.estimated.total", value=1.5, timestamp=_ts(0))
        with TenantContext.scope("tenant-b"):
            service.increment("llm.cost.estimated.total", value=4.25, timestamp=_ts(0))

        # Single flush persists each buffered sample under its own tenant
        service.flush()

        with TenantContext.scope("tenant-a"):
            series_a = service.query(
                MetricQuery(metric_names=("llm.cost.estimated.total",), interval_seconds=60)
            )
        with TenantContext.scope("tenant-b"):
            series_b = service.query(
                MetricQuery(metric_names=("llm.cost.estimated.total",), interval_seconds=60)
            )

        assert [p.value for p in series_a[0].points] == [1.5]
        assert [p.value for p in series_b[0].points] == [4.25]

    def test_delete_samples_before_respects_tenant_scope(self, db_manager):
        service = MetricService(db_manager)

        with TenantContext.scope("tenant-a"):
            service.increment("http.requests", value=2.0, timestamp=_ts(0))
        with TenantContext.scope("tenant-b"):
            service.increment("http.requests", value=5.0, timestamp=_ts(0))
        service.flush()

        definition = service.register("http.requests", metric_type=MetricType.COUNTER)
        with TenantContext.scope("tenant-a"):
            with db_manager.get_unit_of_work() as uow:
                repo = uow.get_repository(PostgresMetricRepository)
                deleted = repo.delete_samples_before(definition.id, _ts(120), batch_size=10)

        assert deleted == 1
        with TenantContext.scope("tenant-a"):
            remaining_a = service.query(
                MetricQuery(metric_names=("http.requests",), interval_seconds=60)
            )
        with TenantContext.scope("tenant-b"):
            remaining_b = service.query(
                MetricQuery(metric_names=("http.requests",), interval_seconds=60)
            )

        assert remaining_a[0].points == ()
        assert [p.value for p in remaining_b[0].points] == [5.0]

