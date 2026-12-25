from __future__ import annotations

import math
from typing import Optional, Sequence

import numpy as np

from api.interfaces.research import ConfidenceIntervalDTO, ReturnInferenceResult


class ReturnSeriesInference:
    """Autocorrelation- and non-normality-aware statistical inference on return series."""

    DEFAULT_BOOTSTRAP_SAMPLES = 400
    DEFAULT_ANNUALIZATION_FACTOR = 365.0
    MIN_OBSERVATIONS = 5

    def __init__(
        self,
        periods_per_year: float = DEFAULT_ANNUALIZATION_FACTOR,
        bootstrap_samples: int = DEFAULT_BOOTSTRAP_SAMPLES,
        seed: int = 42,
    ) -> None:
        self._periods_per_year = float(periods_per_year)
        self._bootstrap_samples = max(50, int(bootstrap_samples))
        self._seed = int(seed)

    def evaluate(
        self,
        returns: Sequence[float],
        periods_per_year: Optional[float] = None,
    ) -> ReturnInferenceResult:
        """Compute Sharpe, autocorrelation-adjusted SE/t/p, moments, and block-bootstrap CIs."""
        arr = np.asarray(returns, dtype=np.float64)
        arr = arr[np.isfinite(arr)]
        n = int(arr.size)
        if n < self.MIN_OBSERVATIONS:
            raise ValueError(
                f"At least {self.MIN_OBSERVATIONS} finite return observations are required (got {n})."
            )

        effective_ppy = (
            float(periods_per_year)
            if periods_per_year is not None and periods_per_year > 0.0
            else self._periods_per_year
        )
        mean = float(np.mean(arr))
        std = float(np.std(arr, ddof=1))
        ann_factor = math.sqrt(effective_ppy)
        sharpe = (mean / std) * ann_factor if std > 1e-12 else 0.0

        skew, excess_kurt = self._compute_moments(arr, mean, std)
        lag1_rho, newey_west_ratio = self._newey_west_variance_ratio(arr, mean)
        eff_n = max(2.0, float(n) / max(1.0, newey_west_ratio))

        per_period_sr = mean / std if std > 1e-12 else 0.0
        non_normal_term = max(
            1e-9,
            1.0 - skew * per_period_sr + ((excess_kurt + 2.0) / 4.0) * (per_period_sr ** 2),
        )
        adjusted_se = math.sqrt((non_normal_term * max(1.0, newey_west_ratio)) / max(1.0, float(n - 1))) * ann_factor

        mean_se = (std * math.sqrt(max(1.0, newey_west_ratio))) / math.sqrt(float(n)) if std > 1e-12 else 0.0
        t_stat = mean / mean_se if mean_se > 1e-12 else 0.0
        df = max(1.0, eff_n - 1.0)
        p_val = self._two_sided_student_t_p_value(t_stat, df)

        max_dd_pct = self._max_drawdown_pct(arr)
        sharpe_ci, mean_ci, dd_ci = self._stationary_block_bootstrap(arr, lag1_rho, ann_factor)

        return ReturnInferenceResult(
            sharpe_ratio=round(sharpe, 4),
            adjusted_sharpe_se=round(adjusted_se, 4),
            t_statistic=round(t_stat, 4),
            p_value=round(p_val, 6),
            skewness=round(skew, 4),
            excess_kurtosis=round(excess_kurt, 4),
            lag1_autocorrelation=round(lag1_rho, 4),
            effective_sample_size=round(eff_n, 2),
            raw_sample_size=n,
            periods_per_year=round(effective_ppy, 2),
            sharpe_ci=sharpe_ci,
            mean_return_ci=mean_ci,
            max_drawdown_pct=round(max_dd_pct, 4),
            max_drawdown_ci=dd_ci,
        )

    @classmethod
    def _two_sided_student_t_p_value(cls, t_stat: float, df: float) -> float:
        """Exact two-sided Student-t p-value via regularized incomplete beta I_x(df/2, 1/2)."""
        abs_t = abs(float(t_stat))
        if abs_t <= 0.0:
            return 1.0
        if not math.isfinite(abs_t):
            return 0.0
        x = df / (df + abs_t * abs_t)
        return max(0.0, min(1.0, cls._regularized_incomplete_beta(x, 0.5 * df, 0.5)))

    @classmethod
    def _regularized_incomplete_beta(cls, x: float, a: float, b: float) -> float:
        if x <= 0.0:
            return 0.0
        if x >= 1.0:
            return 1.0
        log_bt = (
            math.lgamma(a + b)
            - math.lgamma(a)
            - math.lgamma(b)
            + a * math.log(x)
            + b * math.log(1.0 - x)
        )
        bt = math.exp(log_bt)
        if x < (a + 1.0) / (a + b + 2.0):
            return bt * cls._beta_cf(x, a, b) / a
        return 1.0 - bt * cls._beta_cf(1.0 - x, b, a) / b

    @staticmethod
    def _beta_cf(x: float, a: float, b: float) -> float:
        tiny = 1e-30
        qab = a + b
        qap = a + 1.0
        qam = a - 1.0
        c = 1.0
        d = 1.0 - qab * x / qap
        if abs(d) < tiny:
            d = tiny
        d = 1.0 / d
        h = d
        for m in range(1, 201):
            m2 = 2 * m
            aa = m * (b - m) * x / ((qam + m2) * (a + m2))
            d = 1.0 + aa * d
            if abs(d) < tiny:
                d = tiny
            c = 1.0 + aa / c
            if abs(c) < tiny:
                c = tiny
            d = 1.0 / d
            h *= d * c

            aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
            d = 1.0 + aa * d
            if abs(d) < tiny:
                d = tiny
            c = 1.0 + aa / c
            if abs(c) < tiny:
                c = tiny
            d = 1.0 / d
            delta = d * c
            h *= delta
            if abs(delta - 1.0) < 1e-12:
                break
        return h

    @staticmethod
    def _compute_moments(arr: np.ndarray, mean: float, std: float) -> tuple[float, float]:
        if std <= 1e-12:
            return 0.0, 0.0
        z = (arr - mean) / std
        skew = float(np.mean(z ** 3))
        excess_kurt = float(np.mean(z ** 4) - 3.0)
        return skew, excess_kurt

    @staticmethod
    def _newey_west_variance_ratio(arr: np.ndarray, mean: float) -> tuple[float, float]:
        n = int(arr.size)
        centered = arr - mean
        denom = float(np.dot(centered, centered))
        if denom <= 1e-18 or n < 4:
            return 0.0, 1.0

        max_lag = max(1, min(int(math.floor(4.0 * ((n / 100.0) ** (2.0 / 9.0)))), n // 3))
        lag1_rho = float(np.dot(centered[1:], centered[:-1]) / denom)
        variance_ratio = 1.0
        for lag in range(1, max_lag + 1):
            rho = float(np.dot(centered[lag:], centered[:-lag]) / denom)
            weight = 1.0 - (lag / float(max_lag + 1))
            variance_ratio += 2.0 * weight * rho
        return lag1_rho, max(0.25, variance_ratio)

    @staticmethod
    def _max_drawdown_pct(arr: np.ndarray) -> float:
        clipped = np.clip(arr, -0.9999, None)
        equity = np.cumprod(1.0 + clipped)
        peaks = np.maximum.accumulate(equity)
        drawdowns = (peaks - equity) / np.where(peaks > 0, peaks, 1.0)
        return float(np.max(drawdowns) * 100.0) if drawdowns.size else 0.0

    def _stationary_block_bootstrap(
        self,
        arr: np.ndarray,
        lag1_rho: float,
        ann_factor: float,
    ) -> tuple[ConfidenceIntervalDTO, ConfidenceIntervalDTO, ConfidenceIntervalDTO]:
        n = int(arr.size)
        rng = np.random.default_rng(self._seed)
        expected_block = max(2.0, min(float(n) / 4.0, 1.0 + 4.0 * max(0.0, lag1_rho) * math.sqrt(n)))
        stop_prob = 1.0 / expected_block

        sharpes = np.empty(self._bootstrap_samples, dtype=np.float64)
        means = np.empty(self._bootstrap_samples, dtype=np.float64)
        drawdowns = np.empty(self._bootstrap_samples, dtype=np.float64)

        for idx in range(self._bootstrap_samples):
            indices = self._sample_block_indices(rng, n, stop_prob)
            sample = arr[indices]
            s_mean = float(np.mean(sample))
            s_std = float(np.std(sample, ddof=1))
            means[idx] = s_mean
            sharpes[idx] = (s_mean / s_std) * ann_factor if s_std > 1e-12 else 0.0
            drawdowns[idx] = self._max_drawdown_pct(sample)

        return (
            ConfidenceIntervalDTO(
                lower=round(float(np.percentile(sharpes, 2.5)), 4),
                upper=round(float(np.percentile(sharpes, 97.5)), 4),
            ),
            ConfidenceIntervalDTO(
                lower=round(float(np.percentile(means, 2.5)), 6),
                upper=round(float(np.percentile(means, 97.5)), 6),
            ),
            ConfidenceIntervalDTO(
                lower=round(float(np.percentile(drawdowns, 2.5)), 4),
                upper=round(float(np.percentile(drawdowns, 97.5)), 4),
            ),
        )

    @staticmethod
    def _sample_block_indices(rng: np.random.Generator, n: int, stop_prob: float) -> np.ndarray:
        new_block = rng.random(n) < stop_prob
        new_block[0] = True
        starts = rng.integers(0, n, size=n)
        indices = np.empty(n, dtype=np.int64)
        curr = int(starts[0])
        for i in range(n):
            if new_block[i]:
                curr = int(starts[i])
            else:
                curr = (curr + 1) % n
            indices[i] = curr
        return indices
