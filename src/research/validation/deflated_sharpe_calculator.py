from __future__ import annotations

import math
from statistics import NormalDist
from typing import Optional, Sequence

import numpy as np

from api.interfaces.research import DeflatedSharpeResult, ReturnInferenceResult

EULER_MASCHERONI = 0.5772156649015329


class DeflatedSharpeCalculator:
    """Computes Bailey & Lopez de Prado Deflated Sharpe Ratio (DSR) with N_eff adjustment."""

    SIGNIFICANCE_THRESHOLD = 0.95

    def __init__(self, periods_per_year: float = 365.0) -> None:
        self._periods_per_year = float(periods_per_year)
        self._normal = NormalDist()

    def calculate(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        inference: ReturnInferenceResult,
        raw_trials: int = 1,
        trial_return_matrix: Optional[Sequence[Sequence[float]]] = None,
        cross_trial_sharpe_std: Optional[float] = None,
        periods_per_year: Optional[float] = None,
    ) -> DeflatedSharpeResult:
        """Compute DSR adjusting observed Sharpe for skewness, kurtosis, and trial multiplicity."""
        effective_ppy = (
            float(periods_per_year)
            if periods_per_year is not None and periods_per_year > 0.0
            else self._periods_per_year
        )
        trials = max(1, int(raw_trials))
        effective_trials = float(trials)
        sharpe_std = cross_trial_sharpe_std

        if trial_return_matrix is not None:
            matrix = np.asarray(trial_return_matrix, dtype=np.float64)
            if matrix.ndim == 2 and matrix.shape[1] >= 2 and matrix.shape[0] >= 5:
                trials = max(trials, int(matrix.shape[1]))
                effective_trials = self.estimate_effective_trials(matrix)
                if sharpe_std is None:
                    sharpe_std = self._estimate_sharpe_dispersion(
                        matrix, periods_per_year=effective_ppy
                    )

        if sharpe_std is None or sharpe_std <= 0.0:
            sharpe_std = max(0.5, inference.adjusted_sharpe_se)

        expected_max_sr = self._expected_max_sharpe(effective_trials, sharpe_std)

        ann_factor = math.sqrt(effective_ppy)
        obs_per_period = inference.sharpe_ratio / ann_factor
        bench_per_period = expected_max_sr / ann_factor
        eff_n = max(2.0, inference.effective_sample_size)

        denom_inner = max(
            1e-9,
            1.0
            - inference.skewness * obs_per_period
            + ((inference.excess_kurtosis + 2.0) / 4.0) * (obs_per_period ** 2),
        )
        z_score = ((obs_per_period - bench_per_period) * math.sqrt(eff_n - 1.0)) / math.sqrt(denom_inner)
        dsr = self._normal.cdf(z_score)

        haircut = (
            max(0.0, min(100.0, (expected_max_sr / inference.sharpe_ratio) * 100.0))
            if inference.sharpe_ratio > 1e-9
            else 100.0
        )

        return DeflatedSharpeResult(
            observed_sharpe=round(inference.sharpe_ratio, 4),
            expected_max_sharpe=round(expected_max_sr, 4),
            deflated_sharpe_ratio=round(dsr, 4),
            raw_trials=trials,
            effective_trials=round(effective_trials, 2),
            haircut_pct=round(haircut, 2),
            significant=dsr >= self.SIGNIFICANCE_THRESHOLD,
        )

    @staticmethod
    def estimate_effective_trials(matrix: np.ndarray) -> float:
        """Estimate effective independent trials N_eff from pairwise trial return correlations."""
        n_trials = int(matrix.shape[1])
        if n_trials <= 1:
            return 1.0
        std = np.std(matrix, axis=0, ddof=1)
        valid_cols = std > 1e-12
        if int(np.sum(valid_cols)) < 2:
            return float(n_trials)
        corr = np.corrcoef(matrix[:, valid_cols], rowvar=False)
        corr = np.nan_to_num(corr, nan=0.0)
        k = corr.shape[0]
        off_diag_sum = float(np.sum(corr) - np.trace(corr))
        avg_corr = max(0.0, off_diag_sum / float(k * (k - 1)))
        return max(1.0, float(n_trials) / (1.0 + (float(n_trials) - 1.0) * avg_corr))

    def _estimate_sharpe_dispersion(
        self,
        matrix: np.ndarray,
        periods_per_year: Optional[float] = None,
    ) -> float:
        means = np.mean(matrix, axis=0)
        stds = np.std(matrix, axis=0, ddof=1)
        effective_ppy = (
            float(periods_per_year)
            if periods_per_year is not None and periods_per_year > 0.0
            else self._periods_per_year
        )
        ann = math.sqrt(effective_ppy)
        sharpes = np.where(stds > 1e-12, (means / stds) * ann, 0.0)
        dispersion = float(np.std(sharpes, ddof=1)) if sharpes.size > 1 else 0.5
        return max(0.25, dispersion)

    def _expected_max_sharpe(self, effective_trials: float, sharpe_std: float) -> float:
        if effective_trials <= 1.0:
            return 0.0
        p1 = min(1.0 - 1e-12, max(1e-12, 1.0 - (1.0 / effective_trials)))
        p2 = min(1.0 - 1e-12, max(1e-12, 1.0 - (1.0 / (effective_trials * math.e))))
        z1 = self._normal.inv_cdf(p1)
        z2 = self._normal.inv_cdf(p2)
        return sharpe_std * ((1.0 - EULER_MASCHERONI) * z1 + EULER_MASCHERONI * z2)
