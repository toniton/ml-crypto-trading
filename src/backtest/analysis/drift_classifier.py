from __future__ import annotations

from collections import Counter
from typing import Optional, Sequence

import numpy as np

from api.interfaces.research import (
    ClassifiedDriftReport,
    DistributionComparison,
    DriftCategory,
    DriftFinding,
)
from api.interfaces.trade import Trade
from src.backtest.analysis.drift_detector import DriftReport


class DriftClassifier:
    """Classifies live-vs-backtest drift into root-cause categories and distribution deltas."""

    PRICE_DRIFT_TOLERANCE_PCT = 0.5
    COST_DRIFT_RATIO_THRESHOLD = 1.15
    REGIME_SHIFT_L1_THRESHOLD = 0.35

    @classmethod
    def classify(
        cls,
        drift_report: Optional[DriftReport] = None,
        live_trades: Optional[Sequence[Trade]] = None,
        simulated_trades: Optional[Sequence[Trade]] = None,
        running_commit_hash: Optional[str] = None,
        validated_commit_hash: Optional[str] = None,
    ) -> ClassifiedDriftReport:
        """Analyze drift telemetry and trade distributions to produce classified findings."""
        findings: list[DriftFinding] = []
        cls._check_config_drift(findings, running_commit_hash, validated_commit_hash)
        if drift_report is not None:
            cls._check_replay_drift(findings, drift_report)
        cls._check_market_regime_drift(findings, live_trades, simulated_trades)
        cls._check_capacity_drift(findings, live_trades)

        distributions = cls._compare_distributions(live_trades, simulated_trades)
        categories = list(dict.fromkeys(f.category for f in findings))
        drifted = bool(drift_report.drifted) if drift_report is not None else bool(findings)

        return ClassifiedDriftReport(
            drifted=drifted or any(f.severity in ("WARNING", "CRITICAL") for f in findings),
            categories=categories,
            findings=findings,
            distributions=distributions,
        )

    @staticmethod
    def _check_config_drift(
        findings: list[DriftFinding],
        running_commit_hash: Optional[str],
        validated_commit_hash: Optional[str],
    ) -> None:
        if running_commit_hash and validated_commit_hash and running_commit_hash != validated_commit_hash:
            findings.append(
                DriftFinding(
                    category=DriftCategory.CONFIG_DRIFT,
                    severity="CRITICAL",
                    summary=(
                        f"Running commit {running_commit_hash[:8]} differs from validated "
                        f"commit {validated_commit_hash[:8]}."
                    ),
                )
            )

    @classmethod
    def _check_replay_drift(cls, findings: list[DriftFinding], report: DriftReport) -> None:
        if report.fill_count_drift != 0:
            qty_suffix = (
                f", quantity drift={report.quantity_drift}"
                if report.quantity_drift != 0
                else ""
            )
            findings.append(
                DriftFinding(
                    category=DriftCategory.SIGNAL_DRIFT,
                    severity="WARNING",
                    summary=(
                        f"Fill count diverged by {report.fill_count_drift:+d} "
                        f"(live={report.live_fill_count}, "
                        f"simulated={report.simulated_fill_count}){qty_suffix}."
                    ),
                    metric_value=float(report.live_fill_count),
                    expected_value=float(report.simulated_fill_count),
                )
            )
        elif report.quantity_drift != 0:
            findings.append(
                DriftFinding(
                    category=DriftCategory.SIGNAL_DRIFT,
                    severity="WARNING",
                    summary=(
                        f"Replay quantity diverged by {report.quantity_drift} "
                        f"(live={report.live_quantity}, simulated={report.simulated_quantity})."
                    ),
                    metric_value=float(report.live_quantity),
                    expected_value=float(report.simulated_quantity),
                )
            )

        if report.price_drift is not None and report.simulated_average_price:
            pct_diff = abs(float(report.price_drift) / float(report.simulated_average_price)) * 100.0
            if pct_diff > cls.PRICE_DRIFT_TOLERANCE_PCT:
                findings.append(
                    DriftFinding(
                        category=DriftCategory.EXECUTION_DRIFT,
                        severity="WARNING",
                        summary=(
                            f"Average execution price drifted by {pct_diff:.2f}% "
                            f"(live={report.live_average_price}, sim={report.simulated_average_price})."
                        ),
                        metric_value=round(pct_diff, 4),
                        expected_value=cls.PRICE_DRIFT_TOLERANCE_PCT,
                    )
                )

        sim_fees = float(report.simulated_fees)
        live_fees = float(report.live_fees)
        if sim_fees > 1e-6 and (live_fees / sim_fees) >= cls.COST_DRIFT_RATIO_THRESHOLD:
            findings.append(
                DriftFinding(
                    category=DriftCategory.COST_DRIFT,
                    severity="WARNING",
                    summary=(
                        f"Realized fees (${live_fees:.4f}) exceeded modeled fees "
                        f"(${sim_fees:.4f}) by {((live_fees / sim_fees) - 1.0) * 100:.1f}%."
                    ),
                    metric_value=round(live_fees, 4),
                    expected_value=round(sim_fees, 4),
                )
            )

    @classmethod
    def _check_market_regime_drift(
        cls,
        findings: list[DriftFinding],
        live_trades: Optional[Sequence[Trade]],
        simulated_trades: Optional[Sequence[Trade]],
    ) -> None:
        if not live_trades or not simulated_trades:
            return
        live_regimes = Counter(t.entry_regime or t.exit_regime or "UNKNOWN" for t in live_trades)
        sim_regimes = Counter(t.entry_regime or t.exit_regime or "UNKNOWN" for t in simulated_trades)
        all_keys = set(live_regimes) | set(sim_regimes)
        live_total = float(len(live_trades))
        sim_total = float(len(simulated_trades))
        l1_distance = 0.5 * sum(
            abs((live_regimes[k] / live_total) - (sim_regimes[k] / sim_total))
            for k in all_keys
        )
        if l1_distance >= cls.REGIME_SHIFT_L1_THRESHOLD:
            findings.append(
                DriftFinding(
                    category=DriftCategory.MARKET_DRIFT,
                    severity="WARNING",
                    summary=(
                        f"Live market regime mix diverged from backtest "
                        f"(total variation distance={l1_distance:.2f})."
                    ),
                    metric_value=round(l1_distance, 4),
                    expected_value=cls.REGIME_SHIFT_L1_THRESHOLD,
                )
            )

    @staticmethod
    def _check_capacity_drift(
        findings: list[DriftFinding],
        live_trades: Optional[Sequence[Trade]],
    ) -> None:
        if not live_trades or len(live_trades) < 5:
            return
        notionals = np.array([float(t.entry_price) * float(t.quantity) for t in live_trades], dtype=np.float64)
        slippages = np.array([float(t.slippage) for t in live_trades], dtype=np.float64)
        if np.std(notionals) <= 1e-9 or np.std(slippages) <= 1e-9:
            return
        corr = float(np.corrcoef(notionals, slippages)[0, 1])
        if corr >= 0.65:
            findings.append(
                DriftFinding(
                    category=DriftCategory.CAPACITY_DRIFT,
                    severity="WARNING",
                    summary=(
                        f"Positive correlation ({corr:.2f}) between live order size and realized "
                        f"slippage indicates emerging capacity pressure."
                    ),
                    metric_value=round(corr, 4),
                    expected_value=0.0,
                )
            )

    @staticmethod
    def _compare_distributions(
        live_trades: Optional[Sequence[Trade]],
        simulated_trades: Optional[Sequence[Trade]],
    ) -> list[DistributionComparison]:
        if not live_trades and not simulated_trades:
            return []

        def _quantiles(values: list[float]) -> tuple[Optional[float], Optional[float], Optional[float]]:
            if not values:
                return None, None, None
            arr = np.asarray(values, dtype=np.float64)
            return (
                round(float(np.percentile(arr, 10)), 4),
                round(float(np.percentile(arr, 50)), 4),
                round(float(np.percentile(arr, 90)), 4),
            )

        live_rets = [float(t.return_pct) * 100.0 for t in (live_trades or [])]
        sim_rets = [float(t.return_pct) * 100.0 for t in (simulated_trades or [])]
        lp10, lp50, lp90 = _quantiles(live_rets)
        sp10, sp50, sp90 = _quantiles(sim_rets)

        live_dur = [float(t.duration_seconds) for t in (live_trades or [])]
        sim_dur = [float(t.duration_seconds) for t in (simulated_trades or [])]
        ld10, ld50, ld90 = _quantiles(live_dur)
        sd10, sd50, sd90 = _quantiles(sim_dur)

        return [
            DistributionComparison(
                metric="trade_return_pct",
                live_p10=lp10,
                live_p50=lp50,
                live_p90=lp90,
                simulated_p10=sp10,
                simulated_p50=sp50,
                simulated_p90=sp90,
            ),
            DistributionComparison(
                metric="holding_period_seconds",
                live_p10=ld10,
                live_p50=ld50,
                live_p90=ld90,
                simulated_p10=sd10,
                simulated_p50=sd50,
                simulated_p90=sd90,
            ),
        ]
