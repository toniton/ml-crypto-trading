from __future__ import annotations

from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field


class ConfidenceIntervalDTO(BaseModel):
    lower: float
    upper: float
    confidence_level: float = 0.95


class ReturnInferenceResult(BaseModel):
    sharpe_ratio: float
    adjusted_sharpe_se: float
    t_statistic: float
    p_value: float
    skewness: float
    excess_kurtosis: float
    lag1_autocorrelation: float
    effective_sample_size: float
    raw_sample_size: int
    periods_per_year: float = 252.0
    sharpe_ci: ConfidenceIntervalDTO
    mean_return_ci: ConfidenceIntervalDTO
    max_drawdown_pct: float
    max_drawdown_ci: ConfidenceIntervalDTO


class DeflatedSharpeResult(BaseModel):
    observed_sharpe: float
    expected_max_sharpe: float
    deflated_sharpe_ratio: float
    raw_trials: int
    effective_trials: float
    haircut_pct: float
    significant: bool


class PboResult(BaseModel):
    pbo: Optional[float] = None
    is_vs_oos_rank_correlation: Optional[float] = None
    oos_degradation_ratio: Optional[float] = None
    num_blocks: int = 0
    num_splits: int = 0
    available: bool = False
    note: str = ""


class PlaceboTestResult(BaseModel):
    placebo_count: int = 0
    observed_sharpe: Optional[float] = None
    placebo_median_sharpe: Optional[float] = None
    placebo_p95_sharpe: Optional[float] = None
    empirical_p_value: Optional[float] = None
    outperformed_count: int = 0
    available: bool = False
    note: str = ""


class StatisticalValidationReport(BaseModel):
    ticker_symbol: str
    source_run_id: Optional[str] = None
    selected_candidate_id: Optional[str] = None
    campaign_id: Optional[str] = None
    total_campaign_trials: Optional[int] = None
    failed_or_cancelled_trials: int = 0
    status: Literal["SUFFICIENT", "INSUFFICIENT_DATA", "UNAVAILABLE"] = "UNAVAILABLE"
    inference: Optional[ReturnInferenceResult] = None
    deflated_sharpe: Optional[DeflatedSharpeResult] = None
    pbo: PboResult = Field(default_factory=PboResult)
    placebo: PlaceboTestResult = Field(default_factory=PlaceboTestResult)
    assessment: str = ""
    outstanding_requirements: list[str] = Field(default_factory=list)


class CostStressPoint(BaseModel):
    cost_multiplier: float
    net_return_pct: float
    sharpe_ratio: float
    max_drawdown_pct: float
    total_fees: float


class ParameterSensitivityPoint(BaseModel):
    parameter_path: str
    perturbation_pct: float
    value: float
    sharpe_ratio: float
    net_return_pct: float


class RobustnessReport(BaseModel):
    cost_stress: list[CostStressPoint] = Field(default_factory=list)
    break_even_cost_multiplier: Optional[float] = None
    parameter_sensitivity: list[ParameterSensitivityPoint] = Field(default_factory=list)
    stability_score: Optional[float] = None
    regime_concentration_pct: Optional[float] = None
    dominant_regime: Optional[str] = None
    notes: list[str] = Field(default_factory=list)


class CapitalTierMetrics(BaseModel):
    initial_capital: float
    net_return_pct: float
    capacity_adjusted_sharpe: float
    avg_slippage_bps: float
    fill_rate_pct: float
    capital_utilization_pct: float
    max_drawdown_pct: float


class CapitalCapacityReport(BaseModel):
    ticker_symbol: str
    max_practical_capital: Optional[float] = None
    target_sharpe_floor: float = 0.5
    tiers: list[CapitalTierMetrics] = Field(default_factory=list)
    limiting_factor: Optional[str] = None
    notes: list[str] = Field(default_factory=list)


class DriftCategory(str, Enum):
    MARKET_DRIFT = "MARKET_DRIFT"
    SIGNAL_DRIFT = "SIGNAL_DRIFT"
    EXECUTION_DRIFT = "EXECUTION_DRIFT"
    COST_DRIFT = "COST_DRIFT"
    CAPACITY_DRIFT = "CAPACITY_DRIFT"
    CONFIG_DRIFT = "CONFIG_DRIFT"


class DriftFinding(BaseModel):
    category: DriftCategory
    severity: Literal["INFO", "WARNING", "CRITICAL"]
    summary: str
    metric_value: Optional[float] = None
    expected_value: Optional[float] = None


class DistributionComparison(BaseModel):
    metric: str
    live_p10: Optional[float] = None
    live_p50: Optional[float] = None
    live_p90: Optional[float] = None
    simulated_p10: Optional[float] = None
    simulated_p50: Optional[float] = None
    simulated_p90: Optional[float] = None


class ClassifiedDriftReport(BaseModel):
    drifted: bool = False
    categories: list[DriftCategory] = Field(default_factory=list)
    findings: list[DriftFinding] = Field(default_factory=list)
    distributions: list[DistributionComparison] = Field(default_factory=list)


class StrategyResearchReport(BaseModel):
    ticker_symbol: str
    commit_hash: Optional[str] = None
    statistical_validation: StatisticalValidationReport
    robustness: Optional[RobustnessReport] = None
    capacity: Optional[CapitalCapacityReport] = None
    drift_classification: Optional[ClassifiedDriftReport] = None
    assessment: str = ""
    outstanding_requirements: list[str] = Field(default_factory=list)
