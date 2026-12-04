from __future__ import annotations

import itertools
import math
from typing import Sequence

import numpy as np

from api.interfaces.research import PboResult


class PboCalculator:
    """Computes Probability of Backtest Overfitting (PBO) via CSCV."""

    DEFAULT_BLOCKS = 12
    MAX_SPLITS = 256

    def __init__(
        self,
        num_blocks: int = DEFAULT_BLOCKS,
        max_splits: int = MAX_SPLITS,
        seed: int = 42,
    ) -> None:
        self._num_blocks = max(4, num_blocks - (num_blocks % 2))
        self._max_splits = max(16, int(max_splits))
        self._seed = int(seed)

    def calculate(self, trial_return_matrix: Sequence[Sequence[float]]) -> PboResult:
        """Evaluate CSCV PBO over a T x N matrix of candidate trial returns."""
        matrix = np.asarray(trial_return_matrix, dtype=np.float64)
        if matrix.ndim != 2 or matrix.shape[1] < 2:
            return PboResult(
                available=False,
                note="PBO requires at least 2 candidate trial return series.",
            )

        t_len, n_trials = matrix.shape
        blocks = min(self._num_blocks, t_len // 2)
        blocks = blocks - (blocks % 2)
        if blocks < 4:
            return PboResult(
                available=False,
                note=f"Insufficient observations ({t_len}) for CSCV block partitioning (need >= 8).",
            )

        usable_len = (t_len // blocks) * blocks
        trimmed = matrix[:usable_len]
        block_size = usable_len // blocks
        block_arrays = trimmed.reshape(blocks, block_size, n_trials)

        all_combos = list(itertools.combinations(range(blocks), blocks // 2))
        if len(all_combos) > self._max_splits:
            rng = np.random.default_rng(self._seed)
            chosen_idx = rng.choice(len(all_combos), size=self._max_splits, replace=False)
            combos = [all_combos[int(i)] for i in sorted(chosen_idx)]
        else:
            combos = all_combos

        all_block_set = set(range(blocks))
        logits: list[float] = []
        rank_corrs: list[float] = []
        degradations: list[float] = []

        for is_indices in combos:
            oos_indices = tuple(sorted(all_block_set - set(is_indices)))
            is_data = block_arrays[list(is_indices)].reshape(-1, n_trials)
            oos_data = block_arrays[list(oos_indices)].reshape(-1, n_trials)

            is_sr = self._column_sharpes(is_data)
            oos_sr = self._column_sharpes(oos_data)

            winner_idx = int(np.argmax(is_sr))
            oos_ranks = self._rank_percentiles(oos_sr)
            omega = float(np.clip(oos_ranks[winner_idx], 1e-6, 1.0 - 1e-6))
            logits.append(math.log(omega / (1.0 - omega)))

            corr = self._spearman_rank_corr(is_sr, oos_sr)
            rank_corrs.append(corr)
            if abs(float(is_sr[winner_idx])) > 1e-9:
                degradations.append(float(oos_sr[winner_idx]) / float(is_sr[winner_idx]))

        pbo = float(np.mean(np.asarray(logits) < 0.0))
        median_corr = float(np.median(rank_corrs)) if rank_corrs else 0.0
        median_deg = float(np.median(degradations)) if degradations else 0.0

        return PboResult(
            pbo=round(pbo, 4),
            is_vs_oos_rank_correlation=round(median_corr, 4),
            oos_degradation_ratio=round(median_deg, 4),
            num_blocks=blocks,
            num_splits=len(combos),
            available=True,
            note=f"Evaluated {len(combos)} CSCV splits across {blocks} blocks and {n_trials} trials.",
        )

    @staticmethod
    def _column_sharpes(data: np.ndarray) -> np.ndarray:
        means = np.mean(data, axis=0)
        stds = np.std(data, axis=0, ddof=1)
        return np.where(stds > 1e-12, means / stds, 0.0)

    @staticmethod
    def _rank_percentiles(values: np.ndarray) -> np.ndarray:
        order = np.argsort(values)
        ranks = np.empty_like(order, dtype=np.float64)
        ranks[order] = np.arange(1, values.size + 1, dtype=np.float64)
        return ranks / float(values.size + 1)

    @staticmethod
    def _spearman_rank_corr(x: np.ndarray, y: np.ndarray) -> float:
        rx = PboCalculator._rank_percentiles(x)
        ry = PboCalculator._rank_percentiles(y)
        if np.std(rx) <= 1e-12 or np.std(ry) <= 1e-12:
            return 0.0
        return float(np.corrcoef(rx, ry)[0, 1])
