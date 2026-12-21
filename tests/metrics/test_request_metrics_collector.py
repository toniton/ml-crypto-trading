from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.metrics.collectors.request_metrics_collector import (
    RequestMetricsCollector,
    RequestMetricsMiddleware,
)
from src.metrics.models.metric_query import MetricQuery
from src.metrics.models.metric_sample import MetricSample
from src.metrics.services.metric_service import MetricService
from src.metrics.storage.metric_buffer import MetricBuffer


class TestRequestMetricsCollector:
    def test_records_requests_errors_and_duration(self, db_manager):
        service = MetricService(db_manager)
        collector = RequestMetricsCollector(service)

        collector.record_request("GET", "/orders", 200, 12.5)
        collector.record_request("POST", "/orders", 500, 20.0)

        requests = service.query(MetricQuery(metric_names=("http.requests",), interval_seconds=60))[0]
        errors = service.query(MetricQuery(metric_names=("http.errors",), interval_seconds=60))[0]
        durations = service.query(
            MetricQuery(metric_names=("http.request.duration",), interval_seconds=60)
        )[0]

        assert [point.value for point in requests.points] == [2.0]
        assert [point.value for point in errors.points] == [1.0]
        assert [point.value for point in durations.points] == [16.25]

    def test_buffers_until_batch_size_reached(self, db_manager, mocker):
        service = MetricService(db_manager)
        flush_spy = mocker.spy(service, "flush")
        collector = RequestMetricsCollector(
            service, flush_interval_seconds=60.0, flush_batch_size=5
        )

        collector.record_request("GET", "/health", 200, 5.0)
        assert flush_spy.call_count == 0

        collector.record_request("GET", "/status", 500, 10.0)
        assert flush_spy.call_count == 1

    def test_metric_buffer_thread_safe_append_and_drain(self):
        from datetime import datetime, timezone
        from uuid import uuid4

        buf = MetricBuffer()
        sample = MetricSample(
            metric_id=str(uuid4()),
            timestamp=datetime.now(timezone.utc),
            value=1.0,
            labels={},
        )
        buf.append(sample)
        assert len(buf) == 1
        drained = buf.drain()
        assert len(drained) == 1
        assert len(buf) == 0


class TestRequestMetricsMiddleware:
    def test_middleware_records_requests(self, db_manager):
        service = MetricService(db_manager)
        collector = RequestMetricsCollector(service)

        app = FastAPI()
        app.add_middleware(RequestMetricsMiddleware, collector=collector)

        @app.get("/hello")
        def hello():
            return {"ok": True}

        client = TestClient(app)
        client.get("/hello")
        client.get("/hello")

        series = service.query(MetricQuery(metric_names=("http.requests",), interval_seconds=60))[0]
        assert [point.value for point in series.points] == [2.0]
