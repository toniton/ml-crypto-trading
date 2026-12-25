from __future__ import annotations

from collections.abc import Iterable
from typing import Mapping, Optional

from src.research.governance.models import CampaignTrialSummary

_COMPLETED_STATUS = "COMPLETED"
_FAILED_OR_CANCELLED_STATUSES = frozenset({"FAILED", "CANCELLED"})
_TRACKED_STATUSES = frozenset({_COMPLETED_STATUS, *_FAILED_OR_CANCELLED_STATUSES})


class CampaignTrialLedger:
    """Aggregates attempted trials across experiments for multiple-testing accounting."""

    @staticmethod
    def _normalize_ticker(symbol: str) -> str:
        return symbol.strip().replace("/", "_").replace("-", "_").upper()

    @classmethod
    def _extract_campaign_id(cls, experiment: Mapping[str, object]) -> Optional[str]:
        spec = experiment.get("spec")
        if isinstance(spec, Mapping):
            raw = spec.get("campaign_id")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        raw_top = experiment.get("campaign_id")
        if isinstance(raw_top, str) and raw_top.strip():
            return raw_top.strip()
        return None

    @staticmethod
    def _count_experiment_trials(experiment: Mapping[str, object]) -> int:
        bindings = experiment.get("run_bindings")
        if isinstance(bindings, list) and bindings:
            return len(bindings)
        spec = experiment.get("spec")
        if isinstance(spec, Mapping):
            candidates = spec.get("candidates")
            if isinstance(candidates, list) and candidates:
                return len(candidates)
        return 0

    @classmethod
    def summarize_experiments(
            cls,
            experiments: Iterable[Mapping[str, object]],
            ticker_symbol: str,
            campaign_id: Optional[str] = None,
            exclude_experiment_id: Optional[str] = None,
    ) -> CampaignTrialSummary:
        """Summarize completed, failed, and cancelled trials for a ticker or campaign."""
        target_ticker = cls._normalize_ticker(ticker_symbol)
        target_campaign = campaign_id.strip() if campaign_id and campaign_id.strip() else None

        total_experiments = 0
        completed_experiments = 0
        failed_or_cancelled_experiments = 0
        total_attempted_trials = 0
        failed_or_cancelled_trials = 0
        completed_session_ids: list[str] = []

        for experiment in experiments:
            exp_id = str(experiment.get("experiment_id") or "")
            if exclude_experiment_id and exp_id == exclude_experiment_id:
                continue

            exp_ticker = experiment.get("ticker_symbol")
            if not isinstance(exp_ticker, str):
                continue
            if cls._normalize_ticker(exp_ticker) != target_ticker:
                continue

            if target_campaign is not None:
                if cls._extract_campaign_id(experiment) != target_campaign:
                    continue

            status = str(experiment.get("status") or "").upper()
            if status not in _TRACKED_STATUSES:
                continue

            trial_count = cls._count_experiment_trials(experiment)
            total_experiments += 1
            total_attempted_trials += trial_count

            if status == _COMPLETED_STATUS:
                completed_experiments += 1
                bindings = experiment.get("run_bindings")
                if isinstance(bindings, list):
                    for binding in bindings:
                        if isinstance(binding, Mapping):
                            sid = binding.get("backtest_session_id")
                            if isinstance(sid, str) and sid:
                                completed_session_ids.append(sid)
            else:
                failed_or_cancelled_experiments += 1
                failed_or_cancelled_trials += trial_count

        return CampaignTrialSummary(
            campaign_id=target_campaign,
            total_experiments=total_experiments,
            completed_experiments=completed_experiments,
            failed_or_cancelled_experiments=failed_or_cancelled_experiments,
            total_attempted_trials=total_attempted_trials,
            failed_or_cancelled_trials=failed_or_cancelled_trials,
            completed_session_ids=completed_session_ids,
        )

    @classmethod
    def collect_completed_session_ids(
            cls,
            experiments: Iterable[Mapping[str, object]],
            ticker_symbol: str,
            campaign_id: Optional[str] = None,
            exclude_experiment_id: Optional[str] = None,
    ) -> list[str]:
        """Return all backtest session IDs from completed experiments in scope."""
        return cls.summarize_experiments(
            experiments=experiments,
            ticker_symbol=ticker_symbol,
            campaign_id=campaign_id,
            exclude_experiment_id=exclude_experiment_id,
        ).completed_session_ids
