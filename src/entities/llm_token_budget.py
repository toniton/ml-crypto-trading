from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

GLOBAL_BUDGET_MODEL_ID = "__global__"

PolicyMode = Literal["inherit", "enforced", "unlimited", "disabled"]
EnforcementMode = Literal["hard", "soft", "fallback_local"]
UsageStatus = Literal["reserved", "completed", "failed", "expired"]
CallerSource = Literal["chat", "oracle", "runtime_debug", "other"]
BudgetHealthStatus = Literal["ok", "warning", "exceeded", "unlimited", "disabled"]
ReservationAction = Literal["allow", "soft_warning", "fallback_local"]


class LlmTokenBudget(BaseModel):
    """Persisted token and monetary budget policy for a model or tenant global default."""

    id: Optional[int] = None
    model_id: str
    policy_mode: PolicyMode = "enforced"
    daily_cost_limit: Optional[Decimal] = None
    monthly_cost_limit: Optional[Decimal] = None
    daily_token_limit: Optional[int] = None
    monthly_token_limit: Optional[int] = None
    max_input_tokens_per_request: Optional[int] = None
    max_output_tokens_per_request: Optional[int] = None
    warning_threshold_pct: int = Field(default=80, ge=1, le=100)
    background_reserve_pct: int = Field(default=20, ge=0, le=90)
    enforcement_mode: EnforcementMode = "hard"
    custom_input_cost_per_1m: Optional[Decimal] = None
    custom_output_cost_per_1m: Optional[Decimal] = None
    custom_cached_input_cost_per_1m: Optional[Decimal] = None
    currency: str = "USD"
    created_timestamp: Optional[datetime] = None
    last_updated_timestamp: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class EffectiveBudgetPolicy(BaseModel):
    """Resolved budget policy after inheritance lookup."""

    model_id: str
    source: Literal["model", "global", "yaml", "default"]
    scope: Literal["model", "global"] = "model"
    policy_mode: PolicyMode
    daily_cost_limit: Optional[Decimal] = None
    monthly_cost_limit: Optional[Decimal] = None
    daily_token_limit: Optional[int] = None
    monthly_token_limit: Optional[int] = None
    max_input_tokens_per_request: Optional[int] = None
    max_output_tokens_per_request: Optional[int] = None
    warning_threshold_pct: int = 80
    background_reserve_pct: int = 20
    enforcement_mode: EnforcementMode = "hard"
    currency: str = "USD"


class ExtractedTokenUsage(BaseModel):
    """Normalized token counts extracted from an LLM response."""

    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    is_estimated: bool = False


class ModelPricingRates(BaseModel):
    """Per-million-token pricing rates resolved for a model."""

    model_id: str
    input_cost_per_1m: Optional[Decimal] = None
    output_cost_per_1m: Optional[Decimal] = None
    cached_input_cost_per_1m: Optional[Decimal] = None
    reasoning_cost_per_1m: Optional[Decimal] = None
    currency: str = "USD"
    pricing_version: str = "unpriced"
    source: Literal["custom_db", "yaml", "unpriced"] = "unpriced"


class CostEstimate(BaseModel):
    """Monetary cost estimate for a request or usage snapshot."""

    estimated_cost: Optional[Decimal] = None
    currency: str = "USD"
    pricing_version: str = "unpriced"
    source: Literal["custom_db", "yaml", "unpriced"] = "unpriced"


class LlmCallAttribution(BaseModel):
    """Caller attribution metadata resolved via ContextVar."""

    caller_source: CallerSource = "other"
    agent_name: str = ""
    workflow: str = ""
    operation: str = "generate"
    request_id: str = ""
    required_capabilities: tuple[str, ...] = ("tools",)
    critical: bool = False


class LlmTokenUsageRecord(BaseModel):
    """Ledger row tracking a reservation and finalized token/cost usage."""

    id: Optional[int] = None
    reservation_id: str
    request_id: str
    model_id: str
    provider: str
    caller_source: str = "other"
    agent_name: str = ""
    workflow: str = ""
    operation: str = "generate"
    status: UsageStatus = "reserved"
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    estimated_cost: Optional[Decimal] = None
    currency: str = "USD"
    pricing_version: str = "unpriced"
    is_estimated: bool = False
    expires_at: Optional[datetime] = None
    created_timestamp: Optional[datetime] = None
    last_updated_timestamp: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class WindowUsageTotals(BaseModel):
    """Aggregated token and cost totals over a time window."""

    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    estimated_cost: Decimal = Decimal("0")
    request_count: int = 0


class ReservationHandle(BaseModel):
    """Handle returned after an atomic budget pre-flight reservation."""

    reservation_id: str
    request_id: str
    model_id: str
    provider: str
    action: ReservationAction = "allow"
    warning_message: Optional[str] = None
    fallback_model_id: Optional[str] = None
    estimated_reserved_tokens: int = 0
    estimated_reserved_cost: Decimal = Decimal("0")


class LlmBudgetStatus(BaseModel):
    """Live budget status summary exposed to backend callers and UI."""

    model_id: str
    policy_mode: PolicyMode
    policy_source: str
    enforcement_mode: EnforcementMode
    status: BudgetHealthStatus
    currency: str = "USD"
    pricing_version: str = "unpriced"
    is_priced: bool = False
    daily_tokens_used: int = 0
    daily_token_limit: Optional[int] = None
    monthly_tokens_used: int = 0
    monthly_token_limit: Optional[int] = None
    daily_cost_used: Decimal = Decimal("0")
    daily_cost_limit: Optional[Decimal] = None
    monthly_cost_used: Decimal = Decimal("0")
    monthly_cost_limit: Optional[Decimal] = None
    max_input_tokens_per_request: Optional[int] = None
    max_output_tokens_per_request: Optional[int] = None
    warning_threshold_pct: int = 80
    background_reserve_pct: int = 20
    daily_usage_pct: Optional[float] = None
    monthly_usage_pct: Optional[float] = None
    daily_reset_at: str = ""
    monthly_reset_at: str = ""
