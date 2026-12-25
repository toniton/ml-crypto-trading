from __future__ import annotations

from pydantic import BaseModel, Field


class ExperimentBudget(BaseModel):
    """Explicit trial and parameter budgets for a research campaign."""

    max_trials: int = Field(default=30, ge=1)
    max_tunable_parameters: int = Field(default=5, ge=1)
    enforce_hard_limit: bool = True


class BudgetEvaluationResult(BaseModel):
    """Outcome of checking a proposed experiment against its budget."""

    allowed: bool
    campaign_id: str | None = None
    prior_trials: int
    new_trials: int
    projected_trials: int
    max_trials: int
    tunable_parameters: int
    max_tunable_parameters: int
    violations: list[str] = Field(default_factory=list)


class CampaignTrialSummary(BaseModel):
    """Aggregate count of attempted trials across completed, failed, and cancelled runs."""

    campaign_id: str | None = None
    total_experiments: int = 0
    completed_experiments: int = 0
    failed_or_cancelled_experiments: int = 0
    total_attempted_trials: int = 0
    failed_or_cancelled_trials: int = 0
    completed_session_ids: list[str] = Field(default_factory=list)
