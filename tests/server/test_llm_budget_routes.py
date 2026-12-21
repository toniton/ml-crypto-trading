from __future__ import annotations

import json
import pytest
import yaml
from fastapi.testclient import TestClient

from src.agent import AgentGateway
from src.configuration.llm_config import (
    LlmConfig,
    LlmModelConfig,
    LlmPricingConfig,
    LlmProvider,
)
from src.entities.llm_token_budget import GLOBAL_BUDGET_MODEL_ID
from src.events.message_event_bus import MessageEventBus
from src.llm.dynamic_llm_adapter import DynamicLlmAdapter
from src.llm.llm_runtime_manager import LlmRuntimeManager
from src.recorder.market_data_store import MarketDataStore
from src.retention.manager import RetentionManager
from src.server.app import ChatApp
from src.vcs.application.service import VCSService
from tests.unit.agent.fakes import FakeLlmAdapter
from tests.unit.api_server.helpers import make_db_manager, make_test_trading_proxy

SAMPLE_CONFIG = """
assets:
  - name: "Bitcoin"
    base_ticker_symbol: "BTC"
    quote_ticker_symbol: "USD"
    exchange: "CRYPTO_DOT_COM"
    min_quantity: 0.00005
    quote_decimals: 2
    quantity_decimals: 5
    candles_timeframe: "MIN1"
    schedule: 1
    consensus:
      buy: 1.3
      sell: 0.5
dynamic_quantity: "max(min_qty, eq * 0.1)"
"""


@pytest.fixture
def db_manager(tmp_path):
    db_mgr = make_db_manager(str(tmp_path / "budget_routes.db"))
    VCSService(db_mgr).seed_if_empty(yaml.safe_load(SAMPLE_CONFIG), author="test", message="seed")
    return db_mgr


@pytest.fixture
def budget_client(db_manager, monkeypatch):
    monkeypatch.setattr(
        "src.llm.model_factory.ModelFactory.create_model",
        lambda *args, **kwargs: FakeLlmAdapter(["streamed hello"]),
    )
    llm_config = LlmConfig.model_construct(
        models=[
            LlmModelConfig(
                id="groq-qwen",
                name="Groq Qwen",
                provider=LlmProvider.GROQ,
                model_name="qwen/qwen3-32b",
                default=True,
                pricing=LlmPricingConfig(
                    input_cost_per_1m="0.29",
                    output_cost_per_1m="0.59",
                    currency="USD",
                    pricing_version="2026-04-01",
                ),
            ),
            LlmModelConfig(
                id="ollama-local",
                name="Ollama Local",
                provider=LlmProvider.OLLAMA,
                model_name="llama3.2",
            ),
        ]
    )
    llm_manager = LlmRuntimeManager(llm_config=llm_config, db_manager=db_manager)
    vcs = VCSService(db_manager)
    agent = AgentGateway(DynamicLlmAdapter(llm_manager), vcs=vcs)
    app = ChatApp.create(
        trading_proxy=make_test_trading_proxy(market_data_store=MarketDataStore(db_manager)),
        agent=agent,
        event_bus=MessageEventBus(),
        db_manager=db_manager,
        vcs=vcs,
        llm_manager=llm_manager,
        retention_manager=RetentionManager(db_manager),
    )
    return TestClient(app)


class TestLlmBudgetRoutes:
    """API tests for /api/v1/llm/budgets, /usage, /active, and /chat SSE budget errors."""

    def test_budget_crud_usage_and_active_status(self, budget_client) -> None:
        # Initial list + active include budget_status
        res_list = budget_client.get("/api/v1/llm/budgets")
        assert res_list.status_code == 200
        body = res_list.json()
        assert body["global_budget"]["model_id"] == GLOBAL_BUDGET_MODEL_ID
        assert len(body["budgets"]) == 2

        res_active = budget_client.get("/api/v1/llm/active")
        assert res_active.status_code == 200
        assert res_active.json()["budget_status"]["model_id"] == "groq-qwen"

        # Update __global__ budget
        res_global = budget_client.put(
            f"/api/v1/llm/budgets/{GLOBAL_BUDGET_MODEL_ID}",
            json={
                "policy_mode": "enforced",
                "daily_cost_limit": 3.0,
                "daily_token_limit": 750000,
                "enforcement_mode": "hard",
            },
        )
        assert res_global.status_code == 200
        assert res_global.json()["budget"]["daily_token_limit"] == 750000

        # Override per-model budget
        res_put = budget_client.put(
            "/api/v1/llm/budgets/groq-qwen",
            json={
                "policy_mode": "enforced",
                "daily_cost_limit": 1.25,
                "daily_token_limit": 100000,
                "background_reserve_pct": 25,
                "enforcement_mode": "soft",
            },
        )
        assert res_put.status_code == 200
        put_budget = res_put.json()["budget"]
        assert put_budget["policy_source"] == "model"
        assert put_budget["daily_token_limit"] == 100000
        assert put_budget["enforcement_mode"] == "soft"

        # Usage report endpoint responds cleanly
        res_usage = budget_client.get("/api/v1/llm/usage?days=7")
        assert res_usage.status_code == 200
        usage_body = res_usage.json()
        assert "daily" in usage_body
        assert "by_caller" in usage_body
        assert "by_model" in usage_body

        # Delete per-model override -> reverts to global inheritance
        res_del = budget_client.delete("/api/v1/llm/budgets/groq-qwen")
        assert res_del.status_code == 200
        assert res_del.json()["deleted"] is True

        res_active_after = budget_client.get("/api/v1/llm/active")
        assert res_active_after.json()["budget_status"]["policy_source"] == "global"

    def test_chat_sse_emits_structured_token_budget_exceeded_error(self, budget_client) -> None:
        # Enforce strict per-request token limit so /api/v1/chat immediately triggers breach
        res_put = budget_client.put(
            "/api/v1/llm/budgets/groq-qwen",
            json={
                "policy_mode": "enforced",
                "max_input_tokens_per_request": 1,
                "enforcement_mode": "hard",
            },
        )
        assert res_put.status_code == 200

        res_chat = budget_client.post(
            "/api/v1/chat",
            json={"prompt": "Please analyze Bitcoin market structure in detail"},
        )
        assert res_chat.status_code == 200
        raw_sse = res_chat.text
        assert "event: error" in raw_sse

        error_lines = [
            line[len("data: "):]
            for line in raw_sse.splitlines()
            if line.startswith("data: ") and "TOKEN_BUDGET_EXCEEDED" in line
        ]
        assert len(error_lines) == 1
        payload = json.loads(error_lines[0])
        assert payload["code"] == "TOKEN_BUDGET_EXCEEDED"
        assert payload["model_id"] == "groq-qwen"
        assert payload["window"] == "request"

    def test_budget_mutation_refreshes_active_adapter_when_affected(
            self,
            budget_client,
            monkeypatch,
    ) -> None:
        refresh_calls: list[str] = []
        llm_manager = budget_client.app.state.llm_manager
        orig_rebuild = llm_manager.rebuild_active_adapter

        def _tracking_rebuild():
            refresh_calls.append(llm_manager.active_model_id)
            return orig_rebuild()

        monkeypatch.setattr(llm_manager, "rebuild_active_adapter", _tracking_rebuild)

        # Updating active model refreshes adapter
        res_model = budget_client.put(
            "/api/v1/llm/budgets/groq-qwen",
            json={
                "policy_mode": "enforced",
                "max_output_tokens_per_request": 256,
                "enforcement_mode": "hard",
            },
        )
        assert res_model.status_code == 200
        assert len(refresh_calls) == 1

        # Updating unrelated model does NOT refresh active adapter
        res_other = budget_client.put(
            "/api/v1/llm/budgets/ollama-local",
            json={
                "policy_mode": "unlimited",
            },
        )
        assert res_other.status_code == 200
        assert len(refresh_calls) == 1

        # Updating __global__ refreshes active adapter
        res_global = budget_client.put(
            f"/api/v1/llm/budgets/{GLOBAL_BUDGET_MODEL_ID}",
            json={
                "policy_mode": "enforced",
                "max_output_tokens_per_request": 512,
                "enforcement_mode": "hard",
            },
        )
        assert res_global.status_code == 200
        assert len(refresh_calls) == 2

        # Deleting active model override refreshes adapter
        res_del = budget_client.delete("/api/v1/llm/budgets/groq-qwen")
        assert res_del.status_code == 200
        assert res_del.json()["deleted"] is True
        assert len(refresh_calls) == 3

    def test_usage_endpoint_returns_metrics_backed_report_after_finalize(
            self,
            budget_client,
    ) -> None:
        from src.entities.llm_token_budget import ExtractedTokenUsage, LlmCallAttribution

        llm_manager = budget_client.app.state.llm_manager
        budget_mgr = llm_manager.budget_manager
        handle = budget_mgr.reserve(
            "groq-qwen",
            "groq",
            100,
            LlmCallAttribution(caller_source="oracle", workflow="market_analysis"),
        )
        assert handle is not None
        budget_mgr.finalize(
            handle,
            ExtractedTokenUsage(
                input_tokens=100,
                output_tokens=50,
                reasoning_tokens=10,
                total_tokens=160,
            ),
            status="completed",
        )

        res = budget_client.get("/api/v1/llm/usage?days=7")
        assert res.status_code == 200
        body = res.json()
        assert body["summary"]["requests"] == 1
        assert body["summary"]["input_tokens"] == 100
        assert body["summary"]["output_tokens"] == 50
        assert body["summary"]["total_tokens"] == 160
        assert body["summary"]["estimated_cost"] > 0
        assert len(body["daily"]) == 1
        assert body["by_caller"][0]["caller_source"] == "oracle"
        assert body["by_model"][0]["model_id"] == "groq-qwen"
