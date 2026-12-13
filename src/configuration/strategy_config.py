from __future__ import annotations

from enum import Enum
import math
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from api.interfaces.trade_action import TradeAction
from src.core.expressions.expression_parser import ExpressionParser
from src.trading.regimes.market_regime import MarketRegime
from src.trading.strategies.models.strategy_schedule import StrategySchedule


class StrategyType(str, Enum):
    STATIC = "STATIC"
    DYNAMIC = "DYNAMIC"


class StrategyConfig(BaseModel):
    name: Optional[str] = Field(
        default=None,
        description="Unique identifier of the strategy within the asset.",
        json_schema_extra={"mutable": False},
    )
    type: StrategyType = Field(
        description="How the strategy is implemented: STATIC (built-in Python strategy) or DYNAMIC (expression).",
        json_schema_extra={"mutable": True},
    )
    action: Optional[TradeAction] = Field(
        default=None,
        description="Direction the strategy votes for: BUY or SELL.",
        json_schema_extra={"mutable": True},
    )
    expression: Optional[str] = Field(
        default=None,
        min_length=1,
        description=(
            "Expression evaluated by a DYNAMIC strategy. True means it votes in its direction. "
            "May reference market, position and indicator variables."
        ),
        json_schema_extra={"mutable": True},
    )
    class_name: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Fully-qualified class name for STATIC strategies.",
        json_schema_extra={"mutable": True},
    )
    enabled: bool = Field(
        default=True,
        description="Whether the strategy is active in the consensus calculation.",
        json_schema_extra={"mutable": True},
    )
    weight: float = Field(
        default=1.0,
        ge=0.0,
        le=10.0,
        description="Relative influence of the strategy in consensus aggregation.",
        json_schema_extra={"mutable": True},
    )
    schedule: Optional[StrategySchedule] = Field(
        default=None,
        description="Weekly trading schedule and timezone.",
        json_schema_extra={"mutable": True},
    )
    regime_weights: Optional[dict[MarketRegime, float]] = Field(
        default=None,
        description=(
            "Optional per-regime weight overrides (0.0 to 10.0). "
            "Unlisted regimes fall back to base weight."
        ),
        json_schema_extra={"mutable": True},
    )
    allowed_regimes: Optional[list[MarketRegime]] = Field(
        default=None,
        description=(
            "Optional list of market regimes in which this strategy is active. "
            "None or empty means active in all regimes."
        ),
        json_schema_extra={"mutable": True},
    )

    @field_validator("allowed_regimes", mode="before")
    @classmethod
    def _normalize_allowed_regimes(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, (list, tuple, set, frozenset)):
            if not value:
                return None
            normalized: list[MarketRegime] = []
            seen: set[MarketRegime] = set()
            for item in value:
                regime = (
                    item
                    if isinstance(item, MarketRegime)
                    else MarketRegime(str(item).strip().upper())
                )
                if regime not in seen:
                    seen.add(regime)
                    normalized.append(regime)
            return normalized
        return value

    @field_validator("weight", mode="before")
    @classmethod
    def _parse_weight(cls, value: Any) -> Any:
        if isinstance(value, str):
            return float(value.replace(",", ".").strip())
        return value

    @field_validator("regime_weights", mode="before")
    @classmethod
    def _parse_regime_weights(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        parsed: dict[MarketRegime, Any] = {}
        for key, weight_val in value.items():
            regime = (
                key
                if isinstance(key, MarketRegime)
                else MarketRegime(str(key).strip().upper())
            )
            if regime in parsed:
                raise ValueError(
                    f"Duplicate regime key '{regime.value}' in regime_weights"
                )
            if isinstance(weight_val, str):
                parsed[regime] = float(weight_val.replace(",", ".").strip())
            else:
                parsed[regime] = weight_val
        return parsed

    @field_validator("regime_weights")
    @classmethod
    def _validate_regime_weight_bounds(
            cls, value: Optional[dict[MarketRegime, float]]
    ) -> Optional[dict[MarketRegime, float]]:
        if value is None:
            return None
        for regime, weight_val in value.items():
            if not math.isfinite(weight_val) or weight_val < 0.0 or weight_val > 10.0:
                raise ValueError(
                    f"Regime weight for '{regime.value}' must be a finite number "
                    f"between 0.0 and 10.0, got {weight_val}"
                )
        return value

    @model_validator(mode="after")
    def _validate_strategy(self) -> StrategyConfig:
        if self.type is StrategyType.DYNAMIC:
            if self.name is None:
                raise ValueError("Dynamic strategy must define a name")
            if self.class_name is not None:
                raise ValueError(
                    f"Dynamic strategy '{self.name}' cannot define a class_name"
                )
            if self.expression is not None:
                if self.action is None:
                    raise ValueError(f"Strategy '{self.name}' defines an expression but no action")
                ExpressionParser.validate(self.expression)
        else:
            if self.expression is not None:
                raise ValueError(
                    f"Strategy '{self.name}' defines an expression but type is not {StrategyType.DYNAMIC.value}"
                )
            if self.class_name is None:
                raise ValueError(
                    f"Strategy '{self.name or ''}' of type {StrategyType.STATIC.value} must define a class_name"
                )
            if self.name is None:
                self.name = self.class_name
        return self
