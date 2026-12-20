from __future__ import annotations

from decimal import Decimal
from typing import Optional

from src.configuration.llm_config import LlmConfig, LlmModelConfig
from src.entities.llm_token_budget import (
    CostEstimate,
    ExtractedTokenUsage,
    LlmTokenBudget,
    ModelPricingRates,
)

_ONE_MILLION = Decimal("1000000")


class LlmPricingService:
    """Pure local 3-tier pricing resolver for estimating LLM monetary expenditure."""

    def __init__(self, llm_config: LlmConfig):
        self._llm_config = llm_config

    def _find_model_config(self, model_id: str) -> Optional[LlmModelConfig]:
        for model in self._llm_config.models:
            if model_id in (model.id, model.name, model.model_name):
                return model
        return None

    def get_rates(
            self,
            model_id: str,
            budget_override: Optional[LlmTokenBudget] = None,
    ) -> ModelPricingRates:
        """Resolve per-1M token rates from DB custom override, YAML catalog, or unpriced."""
        model_cfg = self._find_model_config(model_id)
        yaml_pricing = model_cfg.pricing if model_cfg is not None else None

        if budget_override is not None and (
            budget_override.custom_input_cost_per_1m is not None
            or budget_override.custom_output_cost_per_1m is not None
        ):
            input_rate = (
                budget_override.custom_input_cost_per_1m
                if budget_override.custom_input_cost_per_1m is not None
                else (yaml_pricing.input_cost_per_1m if yaml_pricing is not None else None)
            )
            output_rate = (
                budget_override.custom_output_cost_per_1m
                if budget_override.custom_output_cost_per_1m is not None
                else (yaml_pricing.output_cost_per_1m if yaml_pricing is not None else None)
            )
            if input_rate is None or output_rate is None:
                return ModelPricingRates(
                    model_id=model_id,
                    currency=budget_override.currency or "USD",
                    pricing_version="unpriced",
                    source="unpriced",
                )
            cached_rate = (
                budget_override.custom_cached_input_cost_per_1m
                if budget_override.custom_cached_input_cost_per_1m is not None
                else (
                    yaml_pricing.cached_input_cost_per_1m
                    if (
                        budget_override.custom_input_cost_per_1m is None
                        and yaml_pricing is not None
                        and yaml_pricing.cached_input_cost_per_1m is not None
                    )
                    else input_rate
                )
            )
            reasoning_rate = (
                yaml_pricing.reasoning_cost_per_1m
                if (
                    budget_override.custom_output_cost_per_1m is None
                    and yaml_pricing is not None
                    and yaml_pricing.reasoning_cost_per_1m is not None
                )
                else output_rate
            )
            return ModelPricingRates(
                model_id=model_id,
                input_cost_per_1m=input_rate,
                output_cost_per_1m=output_rate,
                cached_input_cost_per_1m=cached_rate,
                reasoning_cost_per_1m=reasoning_rate,
                currency=budget_override.currency or "USD",
                pricing_version="custom",
                source="custom_db",
            )

        if yaml_pricing is not None:
            pricing = yaml_pricing
            cached_rate = (
                pricing.cached_input_cost_per_1m
                if pricing.cached_input_cost_per_1m is not None
                else pricing.input_cost_per_1m
            )
            reasoning_rate = (
                pricing.reasoning_cost_per_1m
                if pricing.reasoning_cost_per_1m is not None
                else pricing.output_cost_per_1m
            )
            return ModelPricingRates(
                model_id=model_id,
                input_cost_per_1m=pricing.input_cost_per_1m,
                output_cost_per_1m=pricing.output_cost_per_1m,
                cached_input_cost_per_1m=cached_rate,
                reasoning_cost_per_1m=reasoning_rate,
                currency=pricing.currency,
                pricing_version=pricing.pricing_version,
                source="yaml",
            )

        return ModelPricingRates(
            model_id=model_id,
            currency="USD",
            pricing_version="unpriced",
            source="unpriced",
        )

    def estimate_cost(
            self,
            model_id: str,
            usage: ExtractedTokenUsage,
            budget_override: Optional[LlmTokenBudget] = None,
    ) -> CostEstimate:
        """Compute estimated USD cost for extracted token usage."""
        rates = self.get_rates(model_id, budget_override=budget_override)
        if (
            rates.source == "unpriced"
            or rates.input_cost_per_1m is None
            or rates.output_cost_per_1m is None
        ):
            return CostEstimate(
                estimated_cost=None,
                currency=rates.currency,
                pricing_version=rates.pricing_version,
                source="unpriced",
            )

        uncached_input = max(0, usage.input_tokens - usage.cached_input_tokens)
        cached_input = min(usage.input_tokens, max(0, usage.cached_input_tokens))
        output_tokens = max(0, usage.output_tokens)
        reasoning_tokens = max(0, usage.reasoning_tokens)

        output_rate = rates.output_cost_per_1m or Decimal("0")
        cached_rate = (
            rates.cached_input_cost_per_1m
            if rates.cached_input_cost_per_1m is not None
            else rates.input_cost_per_1m
        )
        reasoning_rate = (
            rates.reasoning_cost_per_1m
            if rates.reasoning_cost_per_1m is not None
            else output_rate
        )

        total_cost = (
            (Decimal(uncached_input) * rates.input_cost_per_1m)
            + (Decimal(cached_input) * cached_rate)
            + (Decimal(output_tokens) * output_rate)
            + (Decimal(reasoning_tokens) * reasoning_rate)
        ) / _ONE_MILLION

        return CostEstimate(
            estimated_cost=total_cost.quantize(Decimal("0.00000001")),
            currency=rates.currency,
            pricing_version=rates.pricing_version,
            source=rates.source,
        )
