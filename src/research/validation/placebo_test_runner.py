from __future__ import annotations

import math
from typing import Optional, Sequence

import numpy as np

from api.interfaces.research import PlaceboTestResult


class PlaceboTestRunner:
    """Structure-preserving circular-shift / block-sign placebo test for strategy returns."""

    DEFAULT_PLACEBOS = 40

    def __init__(
        self,
        placebo_count: int = DEFAULT_PLACEBOS,
        periods_per_year: float = 252.0,
        seed: int = 42,
    ) -> None:
        self._placebo_count = max(10, int(placebo_count))
        self._periods_per_year = float(periods_per_year)
        self._seed = int(seed)

    def run(
        self,
        strategy_returns: Sequence[float],
        market_returns: Optional[Sequence[float]] = None,
        positions: Optional[Sequence[float]] = None,
        periods_per_year: Optional[float] = None,
    ) -> PlaceboTestResult:
        """Run structure-preserving placebo permutations and compute empirical p-value."""
        strat_arr = np.asarray(strategy_returns, dtype=np.float64)
        strat_arr = strat_arr[np.isfinite(strat_arr)]
        n = int(strat_arr.size)
        if n < 8:
            return PlaceboTestResult(
                available=False,
                note=f"Placebo testing requires at least 8 return observations (got {n}).",
            )

        effective_ppy = (
            float(periods_per_year)
            if periods_per_year is not None and periods_per_year > 0.0
            else self._periods_per_year
        )
        ann = math.sqrt(effective_ppy)
        observed_sr = self._sharpe(strat_arr, ann)
        rng = np.random.default_rng(self._seed)

        if market_returns is not None and positions is not None:
            mkt = np.asarray(market_returns, dtype=np.float64)
            pos = np.asarray(positions, dtype=np.float64)
            if mkt.size == pos.size == n and mkt.size >= 8 and np.all(np.isfinite(mkt)) and np.all(np.isfinite(pos)):
                # Compare unshifted and shifted exposures on the same gross return basis
                # so rounding/fee offsets cannot fabricate timing alpha for constant exposure.
                observed_sr = self._sharpe(pos * mkt, ann)
                placebo_sharpes = self._circular_shift_placebos(mkt, pos, rng, ann)
                method = "circular signal-shift"
            else:
                placebo_sharpes = self._block_sign_flip_placebos(strat_arr, rng, ann)
                method = "block sign-flip"
        else:
            placebo_sharpes = self._block_sign_flip_placebos(strat_arr, rng, ann)
            method = "block sign-flip"

        tol = 1e-9
        ge_count = int(np.sum(placebo_sharpes >= observed_sr - tol))
        outperformed = int(np.sum(observed_sr > placebo_sharpes + tol))
        empirical_p = float(ge_count + 1) / float(self._placebo_count + 1)

        return PlaceboTestResult(
            placebo_count=self._placebo_count,
            observed_sharpe=round(observed_sr, 4),
            placebo_median_sharpe=round(float(np.median(placebo_sharpes)), 4),
            placebo_p95_sharpe=round(float(np.percentile(placebo_sharpes, 95)), 4),
            empirical_p_value=round(empirical_p, 4),
            outperformed_count=outperformed,
            available=True,
            note=f"Real signal outperformed {outperformed}/{self._placebo_count} {method} placebos.",
        )

    def _circular_shift_placebos(
        self,
        market_returns: np.ndarray,
        positions: np.ndarray,
        rng: np.random.Generator,
        ann: float,
    ) -> np.ndarray:
        n = int(market_returns.size)
        min_shift = max(1, n // 10)
        shifts = rng.integers(min_shift, max(min_shift + 1, n - min_shift), size=self._placebo_count)
        results = np.empty(self._placebo_count, dtype=np.float64)
        for i, shift in enumerate(shifts):
            shifted_pos = np.roll(positions, int(shift))
            placebo_ret = shifted_pos * market_returns
            results[i] = self._sharpe(placebo_ret, ann)
        return results

    def _block_sign_flip_placebos(
        self,
        strat_returns: np.ndarray,
        rng: np.random.Generator,
        ann: float,
    ) -> np.ndarray:
        n = int(strat_returns.size)
        block_size = max(2, int(round(math.sqrt(n))))
        num_blocks = int(math.ceil(n / float(block_size)))
        signs = rng.choice(np.array([-1.0, 1.0]), size=(self._placebo_count, num_blocks))
        repeated_signs = np.repeat(signs, block_size, axis=1)[:, :n]
        permuted = repeated_signs * strat_returns[np.newaxis, :]
        means = np.mean(permuted, axis=1)
        stds = np.std(permuted, axis=1, ddof=1)
        return np.where(stds > 1e-12, (means / stds) * ann, 0.0)

    @staticmethod
    def _sharpe(arr: np.ndarray, ann: float) -> float:
        std = float(np.std(arr, ddof=1))
        if std <= 1e-12:
            return 0.0
        return (float(np.mean(arr)) / std) * ann
