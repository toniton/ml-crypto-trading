from __future__ import annotations

from decimal import Decimal

from src.configuration.llm_config import (
    LlmConfig,
    LlmModelConfig,
    LlmPricingConfig,
    LlmProvider,
)
from src.entities.llm_token_budget import ExtractedTokenUsage, LlmTokenBudget
from src.llm.llm_pricing_service import LlmPricingService


class TestLlmPricingService:
    """Unit tests for the local 3-tier LlmPricingService."""

    @staticmethod
    def _build_config() -> LlmConfig:
        return LlmConfig.model_construct(
            models=[
                LlmModelConfig(
                    id="deepseek-chat",
                    name="DeepSeek Chat",
                    provider=LlmProvider.DEEPSEEK,
                    model_name="deepseek-chat",
                    default=True,
                    pricing=LlmPricingConfig(
                        input_cost_per_1m=Decimal("0.28"),
                        output_cost_per_1m=Decimal("0.42"),
                        cached_input_cost_per_1m=Decimal("0.028"),
                        reasoning_cost_per_1m=Decimal("0.42"),
                        currency="USD",
                        pricing_version="2026-04-01",
                    ),
                ),
                LlmModelConfig(
                    id="ollama-local",
                    name="Ollama Local",
                    provider=LlmProvider.OLLAMA,
                    model_name="llama3.2",
                    pricing=LlmPricingConfig(
                        input_cost_per_1m=Decimal("0"),
                        output_cost_per_1m=Decimal("0"),
                        currency="USD",
                        pricing_version="2026-04-01",
                    ),
                ),
            ]
        )

    def test_tier2_yaml_pricing_with_cached_and_reasoning_tokens(self) -> None:
        service = LlmPricingService(self._build_config())
        usage = ExtractedTokenUsage(
            input_tokens=1_000_000,
            output_tokens=500_000,
            cached_input_tokens=500_000,
            reasoning_tokens=500_000,
            total_tokens=1_500_000,
        )

        estimate = service.estimate_cost("deepseek-chat", usage)

        assert estimate.source == "yaml"
        assert estimate.pricing_version == "2026-04-01"
        assert estimate.currency == "USD"
        # 500k non-cached input @ 0.28 = 0.14
        # 500k cached input @ 0.028 = 0.014
        # 500k output @ 0.42 = 0.21
        # 500k reasoning @ 0.42 = 0.21
        assert estimate.estimated_cost == Decimal("0.57400000")

    def test_tier1_db_custom_override_takes_precedence_over_yaml(self) -> None:
        service = LlmPricingService(self._build_config())
        override = LlmTokenBudget(
            model_id="deepseek-chat",
            custom_input_cost_per_1m=Decimal("1.00"),
            custom_output_cost_per_1m=Decimal("2.00"),
            custom_cached_input_cost_per_1m=Decimal("0.10"),
        )
        usage = ExtractedTokenUsage(
            input_tokens=1_000_000,
            output_tokens=500_000,
            total_tokens=1_500_000,
        )

        estimate = service.estimate_cost(
            "deepseek-chat",
            usage,
            budget_override=override,
        )

        assert estimate.source == "custom_db"
        assert estimate.pricing_version == "custom"
        assert estimate.estimated_cost == Decimal("2.000000")

    def test_local_ollama_is_priced_at_zero(self) -> None:
        service = LlmPricingService(self._build_config())
        usage = ExtractedTokenUsage(input_tokens=200_000, output_tokens=50_000, total_tokens=250_000)

        estimate = service.estimate_cost("ollama-local", usage)

        assert estimate.source == "yaml"
        assert estimate.estimated_cost == Decimal("0.000000")

    def test_tier3_unpriced_unknown_model_returns_none_cost(self) -> None:
        service = LlmPricingService(self._build_config())
        usage = ExtractedTokenUsage(input_tokens=10_000, output_tokens=5_000, total_tokens=15_000)

        estimate = service.estimate_cost("custom-unknown-model", usage)

        assert estimate.source == "unpriced"
        assert estimate.pricing_version == "unpriced"
        assert estimate.estimated_cost is None

    def test_partial_custom_override_inherits_omitted_rate_from_yaml(self) -> None:
        service = LlmPricingService(self._build_config())
        override = LlmTokenBudget(
            model_id="deepseek-chat",
            custom_input_cost_per_1m=Decimal("1.00"),
        )
        usage = ExtractedTokenUsage(
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            total_tokens=2_000_000,
        )

        estimate = service.estimate_cost(
            "deepseek-chat",
            usage,
            budget_override=override,
        )

        assert estimate.source == "custom_db"
        # Input overridden to 1.00; output inherited from YAML (0.42)
        assert estimate.estimated_cost == Decimal("1.42000000")

    def test_partial_custom_override_on_unpriced_model_stays_unpriced(self) -> None:
        service = LlmPricingService(self._build_config())
        override = LlmTokenBudget(
            model_id="custom-unknown-model",
            custom_input_cost_per_1m=Decimal("1.00"),
        )
        usage = ExtractedTokenUsage(
            input_tokens=100_000,
            output_tokens=100_000,
            total_tokens=200_000,
        )

        estimate = service.estimate_cost(
            "custom-unknown-model",
            usage,
            budget_override=override,
        )

        assert estimate.source == "unpriced"
        assert estimate.estimated_cost is None
