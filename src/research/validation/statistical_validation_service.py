from __future__ import annotations

from typing import Optional, Sequence

import numpy as np

from api.interfaces.research import (
    DeflatedSharpeResult,
    PboResult,
    PlaceboTestResult,
    ReturnInferenceResult,
    StatisticalValidationReport,
)
from src.research.validation.deflated_sharpe_calculator import DeflatedSharpeCalculator
from src.research.validation.pbo_calculator import PboCalculator
from src.research.validation.placebo_test_runner import PlaceboTestRunner
from src.research.validation.return_series_inference import ReturnSeriesInference


class StatisticalValidationService:
    """Evaluates whether a strategy's backtest performance is statistically credible."""

    MIN_RECOMMENDED_EFFECTIVE_SAMPLE = 30.0
    HIGH_PBO_WARNING_THRESHOLD = 0.50

    def __init__(
        self,
        periods_per_year: float = 252.0,
        placebo_count: int = PlaceboTestRunner.DEFAULT_PLACEBOS,
        bootstrap_samples: int = ReturnSeriesInference.DEFAULT_BOOTSTRAP_SAMPLES,
        seed: int = 42,
    ) -> None:
        self._inference = ReturnSeriesInference(
            periods_per_year=periods_per_year,
            bootstrap_samples=bootstrap_samples,
            seed=seed,
        )
        self._dsr = DeflatedSharpeCalculator(periods_per_year=periods_per_year)
        self._pbo = PboCalculator(seed=seed)
        self._placebo = PlaceboTestRunner(
            placebo_count=placebo_count,
            periods_per_year=periods_per_year,
            seed=seed,
        )

    def validate(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        ticker_symbol: str,
        returns: Sequence[float],
        raw_trials: int = 1,
        trial_return_matrix: Optional[Sequence[Sequence[float]]] = None,
        source_run_id: Optional[str] = None,
        periods_per_year: Optional[float] = None,
        market_returns: Optional[Sequence[float]] = None,
        positions: Optional[Sequence[float]] = None,
        selected_candidate_id: Optional[str] = None,
        campaign_id: Optional[str] = None,
        total_campaign_trials: Optional[int] = None,
        failed_or_cancelled_trials: int = 0,
    ) -> StatisticalValidationReport:
        """Run full statistical validation (inference, DSR, PBO, placebos) on a return series."""
        finite_arr = np.asarray(returns, dtype=np.float64)
        finite_arr = finite_arr[np.isfinite(finite_arr)]
        finite_count = int(finite_arr.size)
        if finite_count < ReturnSeriesInference.MIN_OBSERVATIONS:
            return StatisticalValidationReport(
                ticker_symbol=ticker_symbol,
                source_run_id=source_run_id,
                selected_candidate_id=selected_candidate_id,
                campaign_id=campaign_id,
                total_campaign_trials=total_campaign_trials,
                failed_or_cancelled_trials=failed_or_cancelled_trials,
                status="INSUFFICIENT_DATA",
                assessment=(
                    f"Only {finite_count} finite return observation(s) available; at least "
                    f"{ReturnSeriesInference.MIN_OBSERVATIONS} are required for statistical inference."
                ),
                outstanding_requirements=[
                    "Accumulate additional return observations before evaluating statistical significance."
                ],
            )

        inference = self._inference.evaluate(
            finite_arr,
            periods_per_year=periods_per_year,
        )
        dsr = self._dsr.calculate(
            inference=inference,
            raw_trials=raw_trials,
            trial_return_matrix=trial_return_matrix,
            periods_per_year=periods_per_year,
        )
        pbo = (
            self._pbo.calculate(trial_return_matrix)
            if trial_return_matrix is not None
            else PboResult(available=False, note="Multi-trial return matrix not provided.")
        )
        placebo = self._placebo.run(
            returns,
            market_returns=market_returns,
            positions=positions,
            periods_per_year=periods_per_year,
        )

        outstanding = self._collect_outstanding_requirements(inference, dsr, pbo, placebo)
        if failed_or_cancelled_trials > 0:
            outstanding.append(
                f"Multiple-testing deflation includes {failed_or_cancelled_trials} "
                f"failed or cancelled trial(s) from the experiment ledger."
            )
        assessment = self._build_assessment(inference, dsr, pbo, placebo, outstanding)

        return StatisticalValidationReport(
            ticker_symbol=ticker_symbol,
            source_run_id=source_run_id,
            selected_candidate_id=selected_candidate_id,
            campaign_id=campaign_id,
            total_campaign_trials=total_campaign_trials,
            failed_or_cancelled_trials=failed_or_cancelled_trials,
            status="SUFFICIENT",
            inference=inference,
            deflated_sharpe=dsr,
            pbo=pbo,
            placebo=placebo,
            assessment=assessment,
            outstanding_requirements=outstanding,
        )

    def _collect_outstanding_requirements(
        self,
        inference: ReturnInferenceResult,
        dsr: DeflatedSharpeResult,
        pbo: PboResult,
        placebo: PlaceboTestResult,
    ) -> list[str]:
        requirements: list[str] = []
        if inference.effective_sample_size < self.MIN_RECOMMENDED_EFFECTIVE_SAMPLE:
            requirements.append(
                f"Increase sample size (effective N={inference.effective_sample_size:.1f} < "
                f"{int(self.MIN_RECOMMENDED_EFFECTIVE_SAMPLE)})."
            )
        if not dsr.significant:
            requirements.append(
                f"Deflated Sharpe Ratio ({dsr.deflated_sharpe_ratio:.2f}) is below 0.95 after "
                f"adjusting for {dsr.effective_trials:.1f} effective trials."
            )
        if not pbo.available:
            requirements.append("Run a multi-candidate experiment to compute CSCV PBO.")
        elif pbo.pbo is not None and pbo.pbo >= self.HIGH_PBO_WARNING_THRESHOLD:
            requirements.append(
                f"High overfitting risk: PBO={pbo.pbo * 100:.1f}% (>= 50%). Reduce parameter degrees of freedom."
            )
        if placebo.available and placebo.empirical_p_value is not None and placebo.empirical_p_value > 0.05:
            requirements.append(
                f"Placebo test not significant (p={placebo.empirical_p_value:.3f}; outperformed "
                f"{placebo.outperformed_count}/{placebo.placebo_count} placebos)."
            )
        return requirements

    @staticmethod
    def _build_assessment(
        inference: ReturnInferenceResult,
        dsr: DeflatedSharpeResult,
        pbo: PboResult,
        placebo: PlaceboTestResult,
        outstanding: list[str],
    ) -> str:
        if not outstanding:
            return (
                f"Observed Sharpe {inference.sharpe_ratio:.2f} (adj. p={inference.p_value:.4f}) "
                f"remains statistically credible after multiple-testing adjustment "
                f"(DSR={dsr.deflated_sharpe_ratio:.2f}, placebo p={placebo.empirical_p_value})."
            )
        pbo_text = f", PBO={pbo.pbo * 100:.1f}%" if pbo.available and pbo.pbo is not None else ""
        return (
            f"Observed Sharpe {inference.sharpe_ratio:.2f} (adj. t={inference.t_statistic:.2f}, "
            f"DSR={dsr.deflated_sharpe_ratio:.2f}{pbo_text}) has {len(outstanding)} open statistical "
            f"caveat(s) that should be addressed before concluding the edge is robust."
        )
