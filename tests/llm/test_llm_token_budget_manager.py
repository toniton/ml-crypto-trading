from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import pytest

from src.configuration.llm_config import (
    LlmBudgetDefaultConfig,
    LlmConfig,
    LlmModelConfig,
    LlmPricingConfig,
    LlmProvider,
)
from src.database.repositories.providers.postgres_llm_token_usage_repository import (
    PostgresLlmTokenUsageRepository,
)
from src.entities.llm_token_budget import (
    GLOBAL_BUDGET_MODEL_ID,
    ExtractedTokenUsage,
    LlmCallAttribution,
    LlmTokenBudget,
    LlmTokenUsageRecord,
)
from src.llm.dynamic_llm_adapter import DynamicLlmAdapter
from src.llm.llm_pricing_service import LlmPricingService
from src.llm.llm_token_budget_manager import (
    LlmTokenBudgetManager,
    TokenBudgetExceededError,
)
from src.llm.llm_usage_recorder import LlmUsageRecorder
from tests.unit.api_server.helpers import make_db_manager


def _build_llm_config(*, include_ollama: bool = True) -> LlmConfig:
    models = [
        LlmModelConfig(
            id="deepseek-chat",
            name="DeepSeek Chat",
            provider=LlmProvider.DEEPSEEK,
            model_name="deepseek-chat",
            default=True,
            max_tokens=100,
            pricing=LlmPricingConfig(
                input_cost_per_1m=Decimal("1.00"),
                output_cost_per_1m=Decimal("2.00"),
                currency="USD",
                pricing_version="2026-04-01",
            ),
        ),
        LlmModelConfig(
            id="groq-qwen",
            name="Groq Qwen",
            provider=LlmProvider.GROQ,
            model_name="qwen/qwen3-32b",
            max_tokens=100,
            pricing=LlmPricingConfig(
                input_cost_per_1m=Decimal("0.50"),
                output_cost_per_1m=Decimal("1.00"),
                currency="USD",
                pricing_version="2026-04-01",
            ),
        ),
    ]
    if include_ollama:
        models.append(
            LlmModelConfig(
                id="ollama-local",
                name="Ollama Local",
                provider=LlmProvider.OLLAMA,
                model_name="llama3.2",
                capabilities=["chat", "tools"],
                default_budget=LlmBudgetDefaultConfig(policy_mode="unlimited"),
                pricing=LlmPricingConfig(
                    input_cost_per_1m=Decimal("0"),
                    output_cost_per_1m=Decimal("0"),
                    currency="USD",
                    pricing_version="2026-04-01",
                ),
            )
        )
    return LlmConfig.model_construct(
        models=models,
        default_budget=LlmBudgetDefaultConfig(
            policy_mode="enforced",
            daily_cost_limit=Decimal("5.00"),
            daily_token_limit=5000,
            warning_threshold_pct=80,
            background_reserve_pct=20,
            enforcement_mode="hard",
        ),
    )


def _make_manager(tmp_path, *, include_ollama: bool = True) -> tuple[LlmTokenBudgetManager, object]:
    db_mgr = make_db_manager(str(tmp_path / "budget.db"))
    cfg = _build_llm_config(include_ollama=include_ollama)
    pricing = LlmPricingService(cfg)
    recorder = LlmUsageRecorder(db_mgr, pricing)
    mgr = LlmTokenBudgetManager(cfg, db_mgr, pricing, recorder)
    return mgr, db_mgr


class _DummyInnerAdapter:
    """Minimal adapter stub supporting generate, stream, and generate_structured."""

    def __init__(self, *, chunks: list[str] | None = None, fail_mid_stream: bool = False):
        self._chunks = chunks or ["hello ", "world"]
        self._fail_mid_stream = fail_mid_stream
        self.calls: list[str] = []

    def generate(self, prompt: str, history=None, system_prompt=None) -> str:
        self.calls.append(f"generate:{prompt}")
        return "ok"

    async def stream(self, prompt: str, history=None, system_prompt=None):
        self.calls.append(f"stream:{prompt}")
        for idx, chunk in enumerate(self._chunks):
            yield chunk
            if self._fail_mid_stream and idx == 0:
                raise RuntimeError("socket dropped")

    def generate_structured(self, schema, prompt: str, system_prompt: str):
        self.calls.append(f"structured:{prompt}")
        return schema()


class _FakeRuntimeManager:
    """Lightweight manager stand-in for testing DynamicLlmAdapter."""

    def __init__(self, budget_manager: LlmTokenBudgetManager, active_model_id: str = "deepseek-chat"):
        self.budget_manager = budget_manager
        self.active_model_id = active_model_id
        self.active_provider_name = "deepseek"
        self.adapters: dict[str, object] = {}

    def get_adapter_for_model(self, model_id: str):
        return self.adapters.get(model_id)

    def get_active_adapter(self):
        return self.adapters[self.active_model_id]

    def handle_call_failure(self, exc: Exception) -> bool:
        return True


class TestLlmTokenBudgetManager:
    """Unit tests covering policy inheritance, atomic reservations, modes, and streaming safety."""

    def test_policy_inheritance_and_explicit_overrides(self, tmp_path) -> None:
        mgr, _ = _make_manager(tmp_path)

        # YAML model default beats YAML global default for ollama-local
        local_status = mgr.get_budget_status("ollama-local")
        assert local_status.policy_mode == "unlimited"
        assert local_status.status == "unlimited"

        # Cloud model without DB row inherits YAML default
        cloud_status = mgr.get_budget_status("deepseek-chat")
        assert cloud_status.policy_source == "yaml"
        assert cloud_status.daily_token_limit == 5000

        # Global DB row overrides YAML global default
        mgr.upsert_budget(
            GLOBAL_BUDGET_MODEL_ID,
            LlmTokenBudget(
                model_id=GLOBAL_BUDGET_MODEL_ID,
                policy_mode="enforced",
                daily_token_limit=2000,
                daily_cost_limit=Decimal("2.00"),
            ),
        )
        assert mgr.get_budget_status("deepseek-chat").policy_source == "global"
        assert mgr.get_budget_status("deepseek-chat").daily_token_limit == 2000

        # Explicit model-level disabled row beats global row; delete reverts to global
        mgr.upsert_budget(
            "deepseek-chat",
            LlmTokenBudget(model_id="deepseek-chat", policy_mode="disabled"),
        )
        assert mgr.get_budget_status("deepseek-chat").policy_mode == "disabled"
        assert mgr.get_budget_status("deepseek-chat").status == "disabled"

        assert mgr.delete_budget("deepseek-chat") is True
        assert mgr.get_budget_status("deepseek-chat").policy_source == "global"

    def test_atomic_reservation_finalize_idempotency_and_ttl_expiry(self, tmp_path) -> None:
        mgr, db_mgr = _make_manager(tmp_path)
        mgr.upsert_budget(
            "deepseek-chat",
            LlmTokenBudget(
                model_id="deepseek-chat",
                policy_mode="enforced",
                daily_token_limit=250,
                enforcement_mode="hard",
            ),
        )
        attr = LlmCallAttribution(caller_source="chat", workflow="interactive_chat")

        # First reservation reserves ~110 tokens (10 in + 100 max_tokens out) -> ok
        h1 = mgr.reserve("deepseek-chat", "deepseek", 10, attr)
        assert h1 is not None

        # Second reservation reserve another 110 (total 220 <= 250) -> ok
        h2 = mgr.reserve("deepseek-chat", "deepseek", 10, attr)
        assert h2 is not None

        # Third concurrent reservation pushes past 250 -> rejected before calling provider
        with pytest.raises(TokenBudgetExceededError) as exc_info:
            mgr.reserve("deepseek-chat", "deepseek", 40, attr)
        assert exc_info.value.to_dict()["code"] == "TOKEN_BUDGET_EXCEEDED"

        # Finalize h1 & h2 with smaller actual counts (15 tokens each) -> frees headroom
        actual = ExtractedTokenUsage(input_tokens=10, output_tokens=5, total_tokens=15)
        mgr.finalize(h1, actual, status="completed")
        # Duplicate finalize must remain idempotent and not double-count
        mgr.finalize(h1, actual, status="completed")
        mgr.finalize(h2, actual, status="completed")

        status_after = mgr.get_budget_status("deepseek-chat")
        assert status_after.daily_tokens_used == 30

        # Insert an already-expired reservation row; next reserve() expires it cleanly
        past = datetime.now(timezone.utc) - timedelta(minutes=10)
        with db_mgr.get_unit_of_work() as uow:
            repo = uow.get_repository(PostgresLlmTokenUsageRepository)
            repo.create_reservation(
                LlmTokenUsageRecord(
                    reservation_id="stale-res-1",
                    request_id="stale-req-1",
                    model_id="deepseek-chat",
                    provider="deepseek",
                    status="reserved",
                    total_tokens=200,
                    expires_at=past,
                )
            )

        h3 = mgr.reserve("deepseek-chat", "deepseek", 10, attr)
        assert h3 is not None

    def test_background_reserve_blocks_oracle_before_chat(self, tmp_path) -> None:
        mgr, _ = _make_manager(tmp_path)
        mgr.upsert_budget(
            "deepseek-chat",
            LlmTokenBudget(
                model_id="deepseek-chat",
                policy_mode="enforced",
                daily_token_limit=1000,
                background_reserve_pct=20,
                enforcement_mode="hard",
            ),
        )

        # Consume 820 tokens interactively -> leaves 180 (18%), below 20% reserve floor
        chat_handle = mgr.reserve(
            "deepseek-chat",
            "deepseek",
            10,
            LlmCallAttribution(caller_source="chat", workflow="interactive_chat"),
        )
        assert chat_handle is not None
        mgr.finalize(
            chat_handle,
            ExtractedTokenUsage(input_tokens=500, output_tokens=320, total_tokens=820),
        )

        # Oracle (background) is blocked once usage + request exceeds 80% (800 tokens)
        with pytest.raises(TokenBudgetExceededError):
            mgr.reserve(
                "deepseek-chat",
                "deepseek",
                10,
                LlmCallAttribution(caller_source="oracle", agent_name="oracle"),
            )

        # Interactive chat still succeeds inside the reserved 20% buffer
        chat_handle_2 = mgr.reserve(
            "deepseek-chat",
            "deepseek",
            10,
            LlmCallAttribution(caller_source="chat", workflow="interactive_chat"),
        )
        assert chat_handle_2 is not None

    def test_soft_and_capability_gated_local_fallback_modes(self, tmp_path) -> None:
        mgr, _ = _make_manager(tmp_path, include_ollama=True)
        mgr.upsert_budget(
            "deepseek-chat",
            LlmTokenBudget(
                model_id="deepseek-chat",
                policy_mode="enforced",
                daily_token_limit=10,
                enforcement_mode="soft",
            ),
        )

        # Soft mode allows request with soft_warning action
        soft_handle = mgr.reserve(
            "deepseek-chat",
            "deepseek",
            50,
            LlmCallAttribution(caller_source="chat"),
        )
        assert soft_handle is not None
        assert soft_handle.action == "soft_warning"
        assert soft_handle.warning_message

        # Fallback local: non-critical caller routes to ollama-local, but structured output raises
        mgr.upsert_budget(
            "deepseek-chat",
            LlmTokenBudget(
                model_id="deepseek-chat",
                policy_mode="enforced",
                daily_token_limit=10,
                enforcement_mode="fallback_local",
            ),
        )
        fallback_handle = mgr.reserve(
            "deepseek-chat",
            "deepseek",
            50,
            LlmCallAttribution(caller_source="oracle", operation="generate"),
        )
        assert fallback_handle is not None
        assert fallback_handle.action == "fallback_local"
        assert fallback_handle.fallback_model_id == "ollama-local"

        with pytest.raises(TokenBudgetExceededError):
            mgr.reserve(
                "deepseek-chat",
                "deepseek",
                50,
                LlmCallAttribution(
                    caller_source="oracle",
                    operation="generate_structured",
                    required_capabilities=("structured_output",),
                ),
            )

    def test_dynamic_adapter_finalizes_partial_stream_and_never_fails_over_on_budget_error(
            self, tmp_path
    ) -> None:
        mgr, _ = _make_manager(tmp_path)
        mgr.upsert_budget(
            "deepseek-chat",
            LlmTokenBudget(
                model_id="deepseek-chat",
                policy_mode="enforced",
                daily_token_limit=1000,
                enforcement_mode="hard",
            ),
        )
        runtime = _FakeRuntimeManager(mgr, active_model_id="deepseek-chat")
        runtime.adapters["deepseek-chat"] = _DummyInnerAdapter(
            chunks=["partial ", "ignored"], fail_mid_stream=True
        )
        adapter = DynamicLlmAdapter(runtime)

        # Partial streaming failure still finalizes tokens generated before error
        async def _consume_failing_stream():
            chunks = []
            async for ch in adapter.stream("hi there"):
                chunks.append(ch)
            return chunks

        with pytest.raises(RuntimeError, match="socket dropped"):
            asyncio.run(_consume_failing_stream())

        status = mgr.get_budget_status("deepseek-chat")
        assert status.daily_tokens_used > 0

        # Tight cap triggers TokenBudgetExceededError without calling runtime.handle_call_failure
        failover_called = {"flag": False}

        def _failover(_exc):
            failover_called["flag"] = True
            return True

        runtime.handle_call_failure = _failover  # type: ignore[method-assign]
        mgr.upsert_budget(
            "deepseek-chat",
            LlmTokenBudget(
                model_id="deepseek-chat",
                policy_mode="enforced",
                max_input_tokens_per_request=2,
                enforcement_mode="hard",
            ),
        )
        with pytest.raises(TokenBudgetExceededError):
            adapter.generate("this prompt definitely exceeds two tokens")
        assert failover_called["flag"] is False

    def test_emits_cost_token_and_enforcement_metrics(self, tmp_path) -> None:
        from src.metrics.collectors.llm_metrics_collector import LlmMetricsCollector
        from src.metrics.models.constants import MetricName
        from src.metrics.models.metric_query import MetricQuery
        from src.metrics.services.metric_service import MetricService

        db_mgr = make_db_manager(str(tmp_path / "budget_metrics.db"))
        cfg = _build_llm_config(include_ollama=True)
        metric_service = MetricService(db_mgr)
        collector = LlmMetricsCollector(metric_service)
        pricing = LlmPricingService(cfg)
        recorder = LlmUsageRecorder(db_mgr, pricing, metrics_collector=collector)
        mgr = LlmTokenBudgetManager(
            cfg,
            db_mgr,
            pricing,
            recorder,
            metrics_collector=collector,
        )
        mgr.upsert_budget(
            "deepseek-chat",
            LlmTokenBudget(
                model_id="deepseek-chat",
                policy_mode="enforced",
                daily_token_limit=200,
                daily_cost_limit=Decimal("1.00"),
                enforcement_mode="hard",
            ),
        )
        attr = LlmCallAttribution(caller_source="oracle", workflow="market_analysis")

        handle = mgr.reserve("deepseek-chat", "deepseek", 20, attr)
        assert handle is not None
        mgr.finalize(
            handle,
            ExtractedTokenUsage(input_tokens=20, output_tokens=30, total_tokens=50),
            status="completed",
            duration_ms=123.4,
        )

        # Exceed limit to trigger hard rejection metric
        with pytest.raises(TokenBudgetExceededError):
            mgr.reserve("deepseek-chat", "deepseek", 180, attr)

        cost_series = metric_service.query(
            MetricQuery(
                metric_names=(MetricName.LLM_COST_ESTIMATED_TOTAL.value,),
                interval_seconds=3600,
                labels={"caller_source": "oracle", "model_id": "deepseek-chat"},
            )
        )
        assert len(cost_series[0].points) == 1
        assert cost_series[0].points[0].value > 0

        exceeded_series = metric_service.query(
            MetricQuery(
                metric_names=(MetricName.LLM_BUDGET_EXCEEDED_TOTAL.value,),
                interval_seconds=3600,
                labels={"enforcement_mode": "hard"},
            )
        )
        assert exceeded_series[0].points[0].value == 1.0

        duration_series = metric_service.query(
            MetricQuery(
                metric_names=(MetricName.LLM_REQUEST_DURATION.value,),
                interval_seconds=3600,
            )
        )
        assert duration_series[0].points[0].value == 123.4

        util_series = metric_service.query(
            MetricQuery(
                metric_names=(MetricName.LLM_BUDGET_DAILY_USAGE_PCT.value,),
                interval_seconds=3600,
                labels={"model_id": "deepseek-chat"},
            )
        )
        assert util_series[0].points[0].value == pytest.approx(0.25)

        # Fallback-local mode emits fallback metric
        mgr.upsert_budget(
            "deepseek-chat",
            LlmTokenBudget(
                model_id="deepseek-chat",
                policy_mode="enforced",
                daily_token_limit=200,
                enforcement_mode="fallback_local",
            ),
        )
        fallback_handle = mgr.reserve(
            "deepseek-chat",
            "deepseek",
            180,
            LlmCallAttribution(caller_source="chat", required_capabilities=["chat"]),
        )
        assert fallback_handle is not None
        assert fallback_handle.action == "fallback_local"

        fallback_series = metric_service.query(
            MetricQuery(
                metric_names=(MetricName.LLM_BUDGET_FALLBACK_LOCAL_TOTAL.value,),
                interval_seconds=3600,
                labels={"reason": "ollama-local"},
            )
        )
        assert fallback_series[0].points[0].value == 1.0
