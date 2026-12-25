from __future__ import annotations

from collections.abc import Sequence
from typing import Mapping, Optional, Protocol

from src.research.governance.models import BudgetEvaluationResult, ExperimentBudget


class CandidateParameterView(Protocol):
    """Typed contract for candidate objects inspected by the budget enforcer."""

    strategy_weights: Mapping[str, float]
    strategy_enabled_overrides: Mapping[str, bool]
    consensus_override: Optional[Mapping[str, float]]
    strategies_to_add: Sequence[Mapping[str, object]]


class ExperimentBudgetExceededError(ValueError):
    """Raised when an experiment violates a hard research budget limit."""


class ExperimentBudgetEnforcer:
    """Validates experiment candidates and cumulative trials against an ExperimentBudget."""

    @staticmethod
    def _extract_dict(
            candidate: CandidateParameterView | Mapping[str, object],
            field_name: str,
    ) -> dict[str, object]:
        if isinstance(candidate, Mapping):
            raw = candidate.get(field_name)
            return dict(raw) if isinstance(raw, Mapping) else {}
        if field_name == "strategy_weights":
            return dict(candidate.strategy_weights)
        if field_name == "strategy_enabled_overrides":
            return dict(candidate.strategy_enabled_overrides)
        if field_name == "consensus_override":
            raw_override = candidate.consensus_override
            return dict(raw_override) if isinstance(raw_override, Mapping) else {}
        return {}

    @staticmethod
    def _extract_strategies_to_add(
            candidate: CandidateParameterView | Mapping[str, object],
    ) -> list[dict[str, object]]:
        raw = (
            candidate.get("strategies_to_add")
            if isinstance(candidate, Mapping)
            else candidate.strategies_to_add
        )
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
            return []
        return [dict(item) for item in raw if isinstance(item, Mapping)]

    @classmethod
    def count_tunable_parameters(
            cls,
            candidates: Sequence[CandidateParameterView | Mapping[str, object]],
    ) -> int:
        """Count distinct tunable parameter names referenced across candidates."""
        names: set[str] = set()
        for candidate in candidates:
            for key in cls._extract_dict(candidate, "strategy_weights"):
                names.add(f"weight:{key}")
            for key in cls._extract_dict(candidate, "strategy_enabled_overrides"):
                names.add(f"enabled:{key}")
            for key in cls._extract_dict(candidate, "consensus_override"):
                names.add(f"consensus:{key}")
            for idx, added in enumerate(cls._extract_strategies_to_add(candidate)):
                strat_name = added.get("name")
                label = str(strat_name) if strat_name else f"index_{idx}"
                names.add(f"added_strategy:{label}")
        return len(names)

    @classmethod
    def evaluate(
            cls,
            budget: ExperimentBudget,
            prior_trials: int,
            candidates: Sequence[CandidateParameterView | Mapping[str, object]],
            campaign_id: Optional[str] = None,
    ) -> BudgetEvaluationResult:
        """Evaluate whether adding candidates stays within budget limits."""
        new_trials = len(candidates)
        projected_trials = max(0, prior_trials) + new_trials
        tunable_count = cls.count_tunable_parameters(candidates)
        violations: list[str] = []

        if projected_trials > budget.max_trials:
            violations.append(
                f"Trial budget exceeded: {projected_trials} projected trial(s) "
                f"(prior={prior_trials}, new={new_trials}) > max_trials={budget.max_trials}."
            )
        if tunable_count > budget.max_tunable_parameters:
            violations.append(
                f"Parameter budget exceeded: {tunable_count} tunable parameter(s) "
                f"> max_tunable_parameters={budget.max_tunable_parameters}."
            )

        return BudgetEvaluationResult(
            allowed=not violations,
            campaign_id=campaign_id,
            prior_trials=max(0, prior_trials),
            new_trials=new_trials,
            projected_trials=projected_trials,
            max_trials=budget.max_trials,
            tunable_parameters=tunable_count,
            max_tunable_parameters=budget.max_tunable_parameters,
            violations=violations,
        )

    @classmethod
    def enforce(
            cls,
            budget: ExperimentBudget,
            prior_trials: int,
            candidates: Sequence[CandidateParameterView | Mapping[str, object]],
            campaign_id: Optional[str] = None,
    ) -> BudgetEvaluationResult:
        """Evaluate budget and raise when hard enforcement blocks the experiment."""
        result = cls.evaluate(
            budget=budget,
            prior_trials=prior_trials,
            candidates=candidates,
            campaign_id=campaign_id,
        )
        if not result.allowed and budget.enforce_hard_limit:
            raise ExperimentBudgetExceededError(" ".join(result.violations))
        return result
