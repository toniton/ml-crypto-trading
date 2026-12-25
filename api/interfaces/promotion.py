from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Optional
from pydantic import BaseModel, Field


class PromotionLifecycleState(str, Enum):
    EXPERIMENT = "EXPERIMENT"
    READY_FOR_SIMULATION = "READY_FOR_SIMULATION"
    SIMULATION_QUEUED = "SIMULATION_QUEUED"
    SIMULATING = "SIMULATING"
    REPORT_READY = "REPORT_READY"
    PROMOTION_ELIGIBLE = "PROMOTION_ELIGIBLE"
    PROMOTED = "PROMOTED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class GateDecision(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"


class GateCheckStatus(str, Enum):
    PENDING = "PENDING"
    PASSED = "PASSED"
    FAILED = "FAILED"


class GateCheckItem(BaseModel):
    name: str
    status: GateCheckStatus
    message: str
    value: Optional[Any] = None
    threshold: Optional[Any] = None


class GateEvaluationResult(BaseModel):
    gate_name: str
    decision: GateDecision
    checks: list[GateCheckItem] = Field(default_factory=list)
    evaluated_at: Optional[datetime] = None


class PromotionPolicyConfig(BaseModel):
    """Configurable thresholds and toggles governing promotion gates."""

    policy_id: str = "default"
    require_prior_backtest: bool = True
    require_paper_simulation: bool = True
    default_simulation_duration_minutes: int = Field(default=1440, ge=1, le=10080)
    min_trades: int = Field(default=5, ge=0)
    max_drawdown_pct: float = Field(default=15.0, ge=0.0, le=100.0)
    require_baseline_comparison: bool = True
    min_return_vs_baseline_pct: float = 0.0
    require_telemetry: bool = True
    max_runtime_errors: int = Field(default=0, ge=0)
    require_statistical_validation: bool = False
    min_effective_sample_size: float = Field(default=30.0, ge=0.0)
    min_deflated_sharpe_ratio: float = Field(default=0.95, ge=0.0, le=1.0)
    max_pbo: float = Field(default=0.50, ge=0.0, le=1.0)
    max_placebo_p_value: float = Field(default=0.05, ge=0.0, le=1.0)
    min_break_even_cost_multiplier: float = Field(default=1.5, ge=0.0)
    updated_by: Optional[str] = None
    updated_at: Optional[datetime] = None


class UpdatePromotionPolicyRequest(BaseModel):
    """Payload to update configurable promotion gate settings."""

    require_prior_backtest: Optional[bool] = None
    require_paper_simulation: Optional[bool] = None
    default_simulation_duration_minutes: Optional[int] = Field(
        default=None, ge=1, le=10080
    )
    min_trades: Optional[int] = Field(default=None, ge=0)
    max_drawdown_pct: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    require_baseline_comparison: Optional[bool] = None
    min_return_vs_baseline_pct: Optional[float] = None
    require_telemetry: Optional[bool] = None
    max_runtime_errors: Optional[int] = Field(default=None, ge=0)
    require_statistical_validation: Optional[bool] = None
    min_effective_sample_size: Optional[float] = Field(default=None, ge=0.0)
    min_deflated_sharpe_ratio: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    max_pbo: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    max_placebo_p_value: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    min_break_even_cost_multiplier: Optional[float] = Field(default=None, ge=0.0)
    actor: str = "operator"


class SimulatedRunMarketDataSpec(BaseModel):
    ticker_symbol: str
    timeframe: str = "MIN1"
    exchange: str = "SIMULATED"
    duration_hours: Optional[int] = None
    duration_minutes: Optional[int] = None
    started_at: Optional[datetime] = None
    planned_end_at: Optional[datetime] = None
    real_time: bool = True
    simulation_mode: str = "FORWARD_PAPER"


class SimulatedRunExecutionSpec(BaseModel):
    initial_balance: float = 10000.0
    slippage_ticks: int = 1
    fee_rate: float = 0.001


class CreateSimulatedRunRequest(BaseModel):
    experiment_id: str
    candidate_id: str
    market_data: Optional[SimulatedRunMarketDataSpec] = None
    execution: Optional[SimulatedRunExecutionSpec] = None
    notes: Optional[str] = None
    bypass_gate_a: bool = False
    override_reason: Optional[str] = None


class SimulatedRunRecord(BaseModel):
    run_id: str
    experiment_id: str
    candidate_id: str
    candidate_commit: str
    config_hash: str
    status: PromotionLifecycleState
    effective_config: dict[str, Any] = Field(default_factory=dict)
    baseline_run_id: Optional[str] = None
    market_data_spec: dict[str, Any] = Field(default_factory=dict)
    execution_spec: dict[str, Any] = Field(default_factory=dict)
    error_message: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class SimulationReportSummary(BaseModel):
    net_return_pct: float
    max_drawdown_pct: float
    executed_trades: int
    win_rate_pct: float
    profit_factor: float
    baseline_return_diff_pct: float
    runtime_errors_count: int


class SimulationReportRecord(BaseModel):
    report_id: str
    run_id: str
    config_hash: str
    decision: GateDecision
    summary_metrics: SimulationReportSummary
    report_payload: dict[str, Any] = Field(default_factory=dict)
    created_at: Optional[datetime] = None


class PromoteToMainRequest(BaseModel):
    idempotency_key: str
    experiment_id: str
    candidate_id: str
    report_id: Optional[str] = None
    run_id: Optional[str] = None
    approver: str
    approval_notes: Optional[str] = None
    target_ref: str = "refs/heads/main"
    bypass_gates: list[str] = Field(default_factory=list)
    override_reason: Optional[str] = None


class PromotionRecord(BaseModel):
    promotion_id: str
    idempotency_key: str
    experiment_id: str
    candidate_id: str
    source_commit: str
    target_ref: str
    merge_commit_hash: Optional[str] = None
    report_id: Optional[str] = None
    run_id: Optional[str] = None
    config_hash: Optional[str] = None
    status: PromotionLifecycleState
    approver: str
    approval_notes: Optional[str] = None
    gate_results: dict[str, Any] = Field(default_factory=dict)
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class PromotionAuditEventRecord(BaseModel):
    event_id: str
    promotion_id: Optional[str] = None
    event_type: str
    from_state: Optional[str] = None
    to_state: str
    actor: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: Optional[datetime] = None
