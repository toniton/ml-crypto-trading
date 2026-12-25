from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Optional
from pydantic import BaseModel, Field

from api.interfaces.backtest_run_spec import (
    BacktestExecutionSpec,
    BacktestMarketDataSpec,
    BacktestPeriodSpec,
)
from api.interfaces.walk_forward import WalkForwardWindowSpec
from src.research.governance.models import ExperimentBudget


class ExperimentStatus(str, Enum):
    DRAFT = "DRAFT"
    PREPARING = "PREPARING"
    RUNNING = "RUNNING"
    AGGREGATING = "AGGREGATING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class TestSelection(str, Enum):
    __test__ = False
    BACKTEST_ONLY = "BACKTEST_ONLY"
    WALK_FORWARD_ONLY = "WALK_FORWARD_ONLY"
    BOTH = "BOTH"


class CandidateType(str, Enum):
    CURRENT_CONFIG = "CURRENT_CONFIG"
    EQUAL_WEIGHT = "EQUAL_WEIGHT"
    PROPOSED_WEIGHTS = "PROPOSED_WEIGHTS"
    RANDOM_CONTROL = "RANDOM_CONTROL"
    LEAVE_ONE_OUT = "LEAVE_ONE_OUT"
    SINGLE_STRATEGY = "SINGLE_STRATEGY"
    CUSTOM_COMBINATION = "CUSTOM_COMBINATION"


class ExperimentCandidate(BaseModel):
    candidate_id: str
    name: str
    candidate_type: CandidateType
    strategy_weights: dict[str, float] = Field(default_factory=dict)
    strategies_to_add: list[dict[str, Any]] = Field(default_factory=list)
    strategy_enabled_overrides: dict[str, bool] = Field(default_factory=dict)
    consensus_override: Optional[dict[str, float]] = None
    candidate_commit_hash: Optional[str] = None
    removed_strategy: Optional[str] = None
    random_seed: Optional[int] = None
    description: Optional[str] = None


class ControlPolicySpec(BaseModel):
    enable_equal_weight_baseline: bool = True
    enable_random_pick_control: bool = False
    random_seeds: list[int] = Field(default_factory=lambda: [42])
    enable_leave_one_out_ablations: bool = False


class ExperimentSpec(BaseModel):
    name: str
    ticker_symbol: str
    base_commit_hash: str
    branch_id: str
    test_selection: TestSelection = TestSelection.BOTH
    data_source: BacktestMarketDataSpec = Field(default_factory=BacktestMarketDataSpec)
    period: Optional[BacktestPeriodSpec] = None
    windows: Optional[WalkForwardWindowSpec] = None
    initial_balance: Decimal = Decimal("10000.0")
    execution: BacktestExecutionSpec = Field(default_factory=BacktestExecutionSpec)
    control_policy: ControlPolicySpec = Field(default_factory=ControlPolicySpec)
    candidates: list[ExperimentCandidate] = Field(default_factory=list)
    triggered_by: Optional[dict[str, Any]] = None
    campaign_id: Optional[str] = None
    hypothesis: Optional[str] = None
    acceptance_criteria: list[str] = Field(default_factory=list)
    budget: Optional[ExperimentBudget] = None


class CandidateRunBinding(BaseModel):
    candidate_id: str
    backtest_session_id: Optional[str] = None
    walk_forward_run_id: Optional[str] = None
    backtest_status: Optional[str] = None
    backtest_error: Optional[str] = None
    walk_forward_status: Optional[str] = None
    walk_forward_error: Optional[str] = None
    status: str = "PENDING"
    error: Optional[str] = None


class ExperimentRunConfigSnapshot(BaseModel):
    data_source: BacktestMarketDataSpec = Field(default_factory=BacktestMarketDataSpec)
    period: Optional[BacktestPeriodSpec] = None
    windows: Optional[WalkForwardWindowSpec] = None
    initial_balance: Decimal = Decimal("10000.0")
    execution: BacktestExecutionSpec = Field(default_factory=BacktestExecutionSpec)


class ExperimentRunHistoryEntry(BaseModel):
    run_number: int
    started_at: str
    completed_at: Optional[str] = None
    test_selection: TestSelection
    status: str
    config: ExperimentRunConfigSnapshot
    candidate_summaries: dict[str, Any] = Field(default_factory=dict)
    error: Optional[str] = None


class ExperimentRecord(BaseModel):
    experiment_id: str
    name: str
    ticker_symbol: str
    branch_id: str
    base_commit_hash: str
    status: ExperimentStatus = ExperimentStatus.DRAFT
    spec: ExperimentSpec
    candidates: list[ExperimentCandidate] = Field(default_factory=list)
    run_bindings: list[CandidateRunBinding] = Field(default_factory=list)
    report: Optional[dict[str, Any]] = None
    run_history: list[ExperimentRunHistoryEntry] = Field(default_factory=list)
    error_message: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class CreateExperimentRequest(BaseModel):
    name: str
    ticker_symbol: str
    test_selection: TestSelection = TestSelection.BOTH
    data_source: BacktestMarketDataSpec = Field(default_factory=BacktestMarketDataSpec)
    period: Optional[BacktestPeriodSpec] = None
    windows: Optional[WalkForwardWindowSpec] = None
    initial_balance: Decimal = Decimal("10000.0")
    execution: BacktestExecutionSpec = Field(default_factory=BacktestExecutionSpec)
    control_policy: ControlPolicySpec = Field(default_factory=ControlPolicySpec)
    source_commit_hash: Optional[str] = None
    triggered_by: Optional[dict[str, Any]] = None
    campaign_id: Optional[str] = None
    hypothesis: Optional[str] = None
    acceptance_criteria: list[str] = Field(default_factory=list)
    budget: Optional[ExperimentBudget] = None


class StartExperimentRequest(BaseModel):
    test_selection: Optional[TestSelection] = None
    data_source: Optional[BacktestMarketDataSpec] = None
    period: Optional[BacktestPeriodSpec] = None
    windows: Optional[WalkForwardWindowSpec] = None
    initial_balance: Optional[Decimal] = None
    execution: Optional[BacktestExecutionSpec] = None
    preserve_other_results: bool = True
