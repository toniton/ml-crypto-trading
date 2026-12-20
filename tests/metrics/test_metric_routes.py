from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.metrics.api.metric_routes import create_metric_router
from src.metrics.services.metric_service import MetricService


class TestMetricRoutes:
    def test_get_metric_series(self, db_manager):
        service = MetricService(db_manager)
        service.increment("http.requests")
        service.increment("http.requests")
        service.flush()

        app = FastAPI()
        app.include_router(create_metric_router(service))
        client = TestClient(app)

        response = client.get("/metrics/http.requests")

        assert response.status_code == 200
        data = response.json()
        assert data["metric"] == "http.requests"
        assert data["interval"] == 60
        assert len(data["series"]) == 1

    def test_list_metrics(self, db_manager):
        service = MetricService(db_manager)
        service.increment("http.requests")
        service.increment("http.errors")
        service.flush()

        app = FastAPI()
        app.include_router(create_metric_router(service))
        client = TestClient(app)

        response = client.get("/metrics")

        assert response.status_code == 200
        assert response.json()["metrics"] == ["http.errors", "http.requests"]

    def test_unknown_metric_returns_404(self, db_manager):
        service = MetricService(db_manager)

        app = FastAPI()
        app.include_router(create_metric_router(service))
        client = TestClient(app)

        response = client.get("/metrics/does.not.exist")

        assert response.status_code == 404

    def test_exchange_health_metrics_queries(self, db_manager):
        service = MetricService(db_manager)
        service.increment("exchange.requests", labels={"exchange": "BINANCE", "operation": "get_candles"})
        service.increment("exchange.errors", labels={"exchange": "BINANCE", "operation": "get_candles"})
        service.increment("circuit_breaker.tripped", labels={"exchange": "BINANCE", "operation": "get_candles"})
        service.flush()

        app = FastAPI()
        app.include_router(create_metric_router(service))
        client = TestClient(app)

        res_req = client.get("/metrics/exchange.requests?interval=60")
        assert res_req.status_code == 200
        assert res_req.json()["metric"] == "exchange.requests"
        assert len(res_req.json()["series"]) == 1

        res_err = client.get("/metrics/exchange.errors?interval=60")
        assert res_err.status_code == 200
        assert res_err.json()["metric"] == "exchange.errors"

        res_trip = client.get("/metrics/circuit_breaker.tripped?interval=60")
        assert res_trip.status_code == 200
        assert res_trip.json()["metric"] == "circuit_breaker.tripped"

    def test_percentile_aggregation_query(self, db_manager):
        service = MetricService(db_manager)
        service.observe("runtime.event_loop_lag", 2.0)
        service.observe("runtime.event_loop_lag", 8.0)
        service.observe("runtime.event_loop_lag", 41.0)
        service.observe("runtime.event_loop_lag", 812.0)
        service.flush()

        app = FastAPI()
        app.include_router(create_metric_router(service))
        client = TestClient(app)

        res = client.get("/metrics/runtime.event_loop_lag?interval=60&aggregation=p95")
        assert res.status_code == 200
        data = res.json()
        assert data["metric"] == "runtime.event_loop_lag"
        assert len(data["series"]) == 1
        assert data["series"][0]["value"] >= 41.0

    def test_label_filter_query_params(self, db_manager):
        service = MetricService(db_manager)
        service.increment(
            "llm.cost.estimated.total",
            value=0.25,
            labels={"caller_source": "oracle", "model_id": "gpt-4o"},
        )
        service.increment(
            "llm.cost.estimated.total",
            value=0.75,
            labels={"caller_source": "chat", "model_id": "gpt-4o"},
        )
        service.flush()

        app = FastAPI()
        app.include_router(create_metric_router(service))
        client = TestClient(app)

        res = client.get(
            "/metrics/llm.cost.estimated.total?interval=3600"
            "&label=caller_source:oracle&label=model_id:gpt-4o"
        )
        assert res.status_code == 200
        assert res.json()["series"][0]["value"] == 0.25

        res_empty = client.get(
            "/metrics/llm.cost.estimated.total?interval=3600&label=model_id:unknown"
        )
        assert res_empty.status_code == 200
        assert res_empty.json()["series"] == []

    def test_invalid_label_filter_returns_400(self, db_manager):
        service = MetricService(db_manager)
        service.increment("llm.cost.estimated.total", value=0.1)
        service.flush()

        app = FastAPI()
        app.include_router(create_metric_router(service))
        client = TestClient(app)

        res = client.get("/metrics/llm.cost.estimated.total?label=malformed")
        assert res.status_code == 400
        assert "key:value" in res.json()["detail"]

    def test_group_by_single_and_multi_key(self, db_manager):
        service = MetricService(db_manager)
        service.increment(
            "llm.cost.estimated.total",
            value=0.25,
            labels={"model_id": "deepseek-chat", "caller_source": "oracle"},
        )
        service.increment(
            "llm.cost.estimated.total",
            value=0.75,
            labels={"model_id": "deepseek-chat", "caller_source": "chat"},
        )
        service.increment(
            "llm.cost.estimated.total",
            value=0.5,
            labels={"model_id": "groq-qwen", "caller_source": "oracle"},
        )
        service.flush()

        app = FastAPI()
        app.include_router(create_metric_router(service))
        client = TestClient(app)

        res = client.get("/metrics/llm.cost.estimated.total?interval=3600&group_by=model_id")
        assert res.status_code == 200
        body = res.json()
        assert body["group_by"] == ["model_id"]
        assert [(g["labels"], g["series"][0]["value"]) for g in body["groups"]] == [
            ({"model_id": "deepseek-chat"}, 1.0),
            ({"model_id": "groq-qwen"}, 0.5),
        ]

        res_multi = client.get(
            "/metrics/llm.cost.estimated.total?interval=3600"
            "&group_by=model_id&group_by=caller_source&label=caller_source:oracle"
        )
        assert res_multi.status_code == 200
        multi_body = res_multi.json()
        assert multi_body["group_by"] == ["model_id", "caller_source"]
        assert [(g["labels"], g["series"][0]["value"]) for g in multi_body["groups"]] == [
            ({"model_id": "deepseek-chat", "caller_source": "oracle"}, 0.25),
            ({"model_id": "groq-qwen", "caller_source": "oracle"}, 0.5),
        ]

    def test_group_by_empty_match_unknown_metric_and_validation_errors(self, db_manager):
        service = MetricService(db_manager)
        service.increment("llm.cost.estimated.total", value=0.25, labels={"model_id": "m1"})
        service.flush()

        app = FastAPI()
        app.include_router(create_metric_router(service))
        client = TestClient(app)

        # Known metric with zero matching samples returns 200 with empty groups
        res_empty = client.get(
            "/metrics/llm.cost.estimated.total?group_by=model_id&label=model_id:none"
        )
        assert res_empty.status_code == 200
        assert res_empty.json()["groups"] == []

        # Unknown metric returns 404
        res_404 = client.get("/metrics/does.not.exist?group_by=model_id")
        assert res_404.status_code == 404

        # Blank group_by returns 400
        res_blank = client.get("/metrics/llm.cost.estimated.total?group_by=")
        assert res_blank.status_code == 400

        # More than 4 keys returns 400
        res_too_many = client.get(
            "/metrics/llm.cost.estimated.total?group_by=a&group_by=b&group_by=c&group_by=d&group_by=e"
        )
        assert res_too_many.status_code == 400
