from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Optional

from api.interfaces.promotion import (
    GateCheckItem,
    GateCheckStatus,
    GateDecision,
    GateEvaluationResult,
    PromotionPolicyConfig,
)
from api.interfaces.research import StrategyResearchReport
from src.server.services.canonical_config import CanonicalConfigService


class PromotionPolicy:
    """Evaluates promotion Gates A, B, and C against configurable thresholds."""

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            min_trades: int = 5,
            max_drawdown_pct: float = 15.0,
            require_prior_backtest: bool = True,
            authorized_approvers: Optional[set[str]] = None,
            require_paper_simulation: bool = True,
            default_simulation_duration_minutes: int = 1440,
            require_baseline_comparison: bool = True,
            min_return_vs_baseline_pct: float = 0.0,
            require_telemetry: bool = True,
            max_runtime_errors: int = 0,
            require_statistical_validation: bool = False,
            min_effective_sample_size: float = 30.0,
            min_deflated_sharpe_ratio: float = 0.95,
            max_pbo: float = 0.50,
            max_placebo_p_value: float = 0.05,
            min_break_even_cost_multiplier: float = 1.5,
    ) -> None:
        self.min_trades = min_trades
        self.max_drawdown_pct = max_drawdown_pct
        self.require_prior_backtest = require_prior_backtest
        self.authorized_approvers = authorized_approvers
        self.require_paper_simulation = require_paper_simulation
        self.default_simulation_duration_minutes = default_simulation_duration_minutes
        self.require_baseline_comparison = require_baseline_comparison
        self.min_return_vs_baseline_pct = min_return_vs_baseline_pct
        self.require_telemetry = require_telemetry
        self.max_runtime_errors = max_runtime_errors
        self.require_statistical_validation = require_statistical_validation
        self.min_effective_sample_size = min_effective_sample_size
        self.min_deflated_sharpe_ratio = min_deflated_sharpe_ratio
        self.max_pbo = max_pbo
        self.max_placebo_p_value = max_placebo_p_value
        self.min_break_even_cost_multiplier = min_break_even_cost_multiplier

    @classmethod
    def from_config(
            cls,
            config: PromotionPolicyConfig,
            authorized_approvers: Optional[set[str]] = None,
    ) -> PromotionPolicy:
        return cls(
            min_trades=config.min_trades,
            max_drawdown_pct=config.max_drawdown_pct,
            require_prior_backtest=config.require_prior_backtest,
            authorized_approvers=authorized_approvers,
            require_paper_simulation=config.require_paper_simulation,
            default_simulation_duration_minutes=config.default_simulation_duration_minutes,
            require_baseline_comparison=config.require_baseline_comparison,
            min_return_vs_baseline_pct=config.min_return_vs_baseline_pct,
            require_telemetry=config.require_telemetry,
            max_runtime_errors=config.max_runtime_errors,
            require_statistical_validation=config.require_statistical_validation,
            min_effective_sample_size=config.min_effective_sample_size,
            min_deflated_sharpe_ratio=config.min_deflated_sharpe_ratio,
            max_pbo=config.max_pbo,
            max_placebo_p_value=config.max_placebo_p_value,
            min_break_even_cost_multiplier=config.min_break_even_cost_multiplier,
        )

    def to_config(self) -> PromotionPolicyConfig:
        return PromotionPolicyConfig(
            require_prior_backtest=self.require_prior_backtest,
            require_paper_simulation=self.require_paper_simulation,
            default_simulation_duration_minutes=self.default_simulation_duration_minutes,
            min_trades=self.min_trades,
            max_drawdown_pct=self.max_drawdown_pct,
            require_baseline_comparison=self.require_baseline_comparison,
            min_return_vs_baseline_pct=self.min_return_vs_baseline_pct,
            require_telemetry=self.require_telemetry,
            max_runtime_errors=self.max_runtime_errors,
            require_statistical_validation=self.require_statistical_validation,
            min_effective_sample_size=self.min_effective_sample_size,
            min_deflated_sharpe_ratio=self.min_deflated_sharpe_ratio,
            max_pbo=self.max_pbo,
            max_placebo_p_value=self.max_placebo_p_value,
            min_break_even_cost_multiplier=self.min_break_even_cost_multiplier,
        )

    def _evaluate_statistical_checks(
            self,
            research_report: Optional[StrategyResearchReport | Mapping[str, Any]],
    ) -> tuple[list[GateCheckItem], bool]:
        if not self.require_statistical_validation:
            return [], False

        payload: Optional[dict[str, Any]] = None
        if isinstance(research_report, StrategyResearchReport):
            payload = research_report.model_dump(mode="python")
        elif isinstance(research_report, Mapping):
            payload = dict(research_report)

        if payload is None:
            return [
                GateCheckItem(
                    name="statistical_validation_available",
                    status=GateCheckStatus.FAILED,
                    message="Statistical research report is missing.",
                )
            ], True

        validation = payload.get("statistical_validation")
        inference = validation.get("inference") if isinstance(validation, Mapping) else None
        if (
            not isinstance(validation, Mapping)
            or validation.get("status") != "SUFFICIENT"
            or not isinstance(inference, Mapping)
        ):
            status_val = validation.get("status") if isinstance(validation, Mapping) else None
            return [
                GateCheckItem(
                    name="statistical_validation_available",
                    status=GateCheckStatus.FAILED,
                    message=(
                        "Statistical validation evidence is insufficient "
                        f"(status={status_val})."
                    ),
                    value=status_val,
                    threshold="SUFFICIENT",
                )
            ], True

        checks: list[GateCheckItem] = []
        evidence_missing = False

        eff_n = float(inference.get("effective_sample_size", 0.0))
        eff_n_ok = eff_n >= self.min_effective_sample_size
        checks.append(
            GateCheckItem(
                name="statistical_effective_sample_size",
                status=GateCheckStatus.PASSED if eff_n_ok else GateCheckStatus.FAILED,
                message=(
                    f"Effective sample size {eff_n:.1f} meets minimum "
                    f"{self.min_effective_sample_size:.1f}."
                    if eff_n_ok
                    else (
                        f"Effective sample size {eff_n:.1f} below minimum "
                        f"{self.min_effective_sample_size:.1f}."
                    )
                ),
                value=eff_n,
                threshold=self.min_effective_sample_size,
            )
        )

        dsr = validation.get("deflated_sharpe")
        if isinstance(dsr, Mapping) and dsr.get("deflated_sharpe_ratio") is not None:
            dsr_val = float(dsr["deflated_sharpe_ratio"])
            dsr_ok = dsr_val >= self.min_deflated_sharpe_ratio
            checks.append(
                GateCheckItem(
                    name="statistical_deflated_sharpe_ratio",
                    status=GateCheckStatus.PASSED if dsr_ok else GateCheckStatus.FAILED,
                    message=(
                        f"DSR {dsr_val:.3f} meets minimum {self.min_deflated_sharpe_ratio:.3f}."
                        if dsr_ok
                        else (
                            f"DSR {dsr_val:.3f} below minimum "
                            f"{self.min_deflated_sharpe_ratio:.3f}."
                        )
                    ),
                    value=dsr_val,
                    threshold=self.min_deflated_sharpe_ratio,
                )
            )
        else:
            evidence_missing = True
            checks.append(
                GateCheckItem(
                    name="statistical_deflated_sharpe_ratio",
                    status=GateCheckStatus.FAILED,
                    message="Deflated Sharpe Ratio result is missing.",
                    value=None,
                    threshold=self.min_deflated_sharpe_ratio,
                )
            )

        pbo = validation.get("pbo")
        if isinstance(pbo, Mapping) and pbo.get("available") is True and pbo.get("pbo") is not None:
            pbo_val = float(pbo["pbo"])
            pbo_ok = pbo_val <= self.max_pbo
            checks.append(
                GateCheckItem(
                    name="statistical_pbo",
                    status=GateCheckStatus.PASSED if pbo_ok else GateCheckStatus.FAILED,
                    message=(
                        f"PBO {pbo_val:.3f} within limit {self.max_pbo:.3f}."
                        if pbo_ok
                        else f"PBO {pbo_val:.3f} exceeds limit {self.max_pbo:.3f}."
                    ),
                    value=pbo_val,
                    threshold=self.max_pbo,
                )
            )

        placebo = validation.get("placebo")
        if (
            isinstance(placebo, Mapping)
            and placebo.get("available") is True
            and placebo.get("empirical_p_value") is not None
        ):
            placebo_p = float(placebo["empirical_p_value"])
            placebo_ok = placebo_p <= self.max_placebo_p_value
            checks.append(
                GateCheckItem(
                    name="statistical_placebo_p_value",
                    status=GateCheckStatus.PASSED if placebo_ok else GateCheckStatus.FAILED,
                    message=(
                        f"Placebo p-value {placebo_p:.4f} within limit "
                        f"{self.max_placebo_p_value:.4f}."
                        if placebo_ok
                        else (
                            f"Placebo p-value {placebo_p:.4f} exceeds limit "
                            f"{self.max_placebo_p_value:.4f}."
                        )
                    ),
                    value=placebo_p,
                    threshold=self.max_placebo_p_value,
                )
            )

        robustness = payload.get("robustness")
        if (
            isinstance(robustness, Mapping)
            and robustness.get("break_even_cost_multiplier") is not None
        ):
            cost_mult = float(robustness["break_even_cost_multiplier"])
            cost_ok = cost_mult >= self.min_break_even_cost_multiplier
            checks.append(
                GateCheckItem(
                    name="robustness_break_even_cost_multiplier",
                    status=GateCheckStatus.PASSED if cost_ok else GateCheckStatus.FAILED,
                    message=(
                        f"Break-even cost multiplier {cost_mult:.2f}x meets minimum "
                        f"{self.min_break_even_cost_multiplier:.2f}x."
                        if cost_ok
                        else (
                            f"Break-even cost multiplier {cost_mult:.2f}x below minimum "
                            f"{self.min_break_even_cost_multiplier:.2f}x."
                        )
                    ),
                    value=cost_mult,
                    threshold=self.min_break_even_cost_multiplier,
                )
            )

        return checks, evidence_missing

    def evaluate_gate_a(
            self,
            candidate: dict[str, Any],
            experiment: dict[str, Any],
            base_commit: Optional[str] = None,
            run_bindings: Optional[list[dict[str, Any]]] = None,
            research_report: Optional[StrategyResearchReport | Mapping[str, Any]] = None,
    ) -> GateEvaluationResult:
        checks: list[GateCheckItem] = []

        weights = candidate.get("strategy_weights") or {}
        strategies = candidate.get("strategies") or []
        has_weights = isinstance(weights, dict) and len(weights) > 0
        has_strategies = isinstance(strategies, list) and len(strategies) > 0
        has_config = has_weights or has_strategies
        checks.append(
            GateCheckItem(
                name="configuration_valid",
                status=(
                    GateCheckStatus.PASSED if has_config else GateCheckStatus.FAILED
                ),
                message=(
                    "Candidate contains valid strategy configuration."
                    if has_config
                    else "Candidate strategy configuration is missing or empty."
                ),
                value=len(weights) if weights else len(strategies),
            )
        )

        source_commit = (
            candidate.get("candidate_commit_hash")
            or base_commit
            or experiment.get("base_commit_hash")
        )
        valid_commit = CanonicalConfigService.validate_commit_hash(source_commit)
        checks.append(
            GateCheckItem(
                name="source_commit_traceable",
                status=(
                    GateCheckStatus.PASSED if valid_commit else GateCheckStatus.FAILED
                ),
                message=(
                    f"Tied to immutable source commit {str(source_commit)[:8]}."
                    if valid_commit
                    else (
                        f"Source commit '{source_commit}' is invalid, "
                        "uncommitted, or unpinned HEAD."
                    )
                ),
                value=source_commit,
            )
        )

        bindings = run_bindings or experiment.get("run_bindings", [])
        has_backtest = bool(bindings and len(bindings) > 0)
        backtest_passed = has_backtest or not self.require_prior_backtest
        if has_backtest:
            backtest_msg = f"Found {len(bindings)} prior test run(s)."
        elif not self.require_prior_backtest:
            backtest_msg = "Prior backtest requirement disabled by promotion policy."
        else:
            backtest_msg = "No prior backtest run bindings found for candidate."

        checks.append(
            GateCheckItem(
                name="prior_backtest_exists",
                status=(
                    GateCheckStatus.PASSED
                    if backtest_passed
                    else GateCheckStatus.FAILED
                ),
                message=backtest_msg,
                value=len(bindings),
            )
        )

        stat_checks, _ = self._evaluate_statistical_checks(research_report)
        checks.extend(stat_checks)

        all_passed = all(c.status == GateCheckStatus.PASSED for c in checks)
        decision = GateDecision.PASS if all_passed else GateDecision.FAIL

        return GateEvaluationResult(
            gate_name="Gate A: Experiment to Simulation",
            decision=decision,
            checks=checks,
            evaluated_at=datetime.now(timezone.utc),
        )

    def evaluate_gate_b(
            self,
            metrics: dict[str, Any],
            baseline_metrics: Optional[dict[str, Any]] = None,
            operational_diagnostics: Optional[dict[str, Any]] = None,
            research_report: Optional[StrategyResearchReport | Mapping[str, Any]] = None,
    ) -> GateEvaluationResult:
        checks: list[GateCheckItem] = []

        trades = int(metrics.get("executed_trades", 0))
        max_dd = float(metrics.get("max_drawdown_pct", 0.0))
        net_return = float(metrics.get("net_return_pct", 0.0))

        trades_passed = trades >= self.min_trades
        checks.append(
            GateCheckItem(
                name="minimum_executed_trades",
                status=(
                    GateCheckStatus.PASSED
                    if trades_passed
                    else GateCheckStatus.FAILED
                ),
                message=(
                    f"Executed {trades} trades (min {self.min_trades})."
                    if trades_passed
                    else f"Insufficient trades executed ({trades} < {self.min_trades})."
                ),
                value=trades,
                threshold=self.min_trades,
            )
        )

        dd_passed = max_dd <= self.max_drawdown_pct
        checks.append(
            GateCheckItem(
                name="maximum_drawdown_limit",
                status=(
                    GateCheckStatus.PASSED if dd_passed else GateCheckStatus.FAILED
                ),
                message=(
                    f"Max drawdown {max_dd:.2f}% within {self.max_drawdown_pct:.1f}% limit."
                    if dd_passed
                    else (
                        f"Max drawdown {max_dd:.2f}% exceeds limit of "
                        f"{self.max_drawdown_pct:.1f}%."
                    )
                ),
                value=max_dd,
                threshold=self.max_drawdown_pct,
            )
        )

        baseline_missing = False
        if baseline_metrics is not None and "net_return_pct" in baseline_metrics:
            baseline_return = float(baseline_metrics["net_return_pct"])
            return_diff = net_return - baseline_return
            return_passed = return_diff >= self.min_return_vs_baseline_pct
            if not self.require_baseline_comparison:
                return_passed = True
                baseline_msg = (
                    f"Net return delta vs baseline is {return_diff:+.2f}% "
                    "(baseline check disabled by policy)."
                )
            elif return_passed:
                baseline_msg = (
                    f"Net return delta vs baseline is {return_diff:+.2f}% "
                    f"(min {self.min_return_vs_baseline_pct:+.2f}%)."
                )
            else:
                baseline_msg = (
                    f"Candidate underperformed baseline threshold "
                    f"({return_diff:+.2f}% < {self.min_return_vs_baseline_pct:+.2f}%)."
                )
            checks.append(
                GateCheckItem(
                    name="return_vs_baseline",
                    status=(
                        GateCheckStatus.PASSED
                        if return_passed
                        else GateCheckStatus.FAILED
                    ),
                    message=baseline_msg,
                    value=return_diff,
                    threshold=self.min_return_vs_baseline_pct,
                )
            )
        elif not self.require_baseline_comparison:
            return_passed = True
            checks.append(
                GateCheckItem(
                    name="return_vs_baseline",
                    status=GateCheckStatus.PASSED,
                    message="Baseline comparison skipped per promotion policy.",
                    value=None,
                    threshold=self.min_return_vs_baseline_pct,
                )
            )
        else:
            baseline_missing = True
            return_passed = False
            checks.append(
                GateCheckItem(
                    name="return_vs_baseline",
                    status=GateCheckStatus.FAILED,
                    message="Mandatory baseline comparison metrics are missing.",
                    value=None,
                    threshold=self.min_return_vs_baseline_pct,
                )
            )

        has_diagnostics = (
            operational_diagnostics is not None
            and operational_diagnostics.get("telemetry_available") is True
        )
        runtime_errors = int(
            (operational_diagnostics or {}).get("runtime_errors_count", 0)
        )
        telemetry_missing = self.require_telemetry and not has_diagnostics
        if telemetry_missing:
            errors_passed = False
            stability_msg = "Diagnostic telemetry missing or unavailable."
        else:
            errors_passed = runtime_errors <= self.max_runtime_errors
            if errors_passed and runtime_errors == 0:
                stability_msg = (
                    "Zero runtime errors verified by active telemetry."
                    if has_diagnostics
                    else "Zero runtime errors (telemetry requirement disabled by policy)."
                )
            elif errors_passed:
                stability_msg = (
                    f"Runtime errors ({runtime_errors}) within allowed limit "
                    f"({self.max_runtime_errors})."
                )
            else:
                stability_msg = (
                    f"Encountered {runtime_errors} runtime error(s) "
                    f"(max allowed {self.max_runtime_errors})."
                )

        checks.append(
            GateCheckItem(
                name="runtime_stability",
                status=(
                    GateCheckStatus.PASSED if errors_passed else GateCheckStatus.FAILED
                ),
                message=stability_msg,
                value=runtime_errors if (has_diagnostics or not self.require_telemetry) else None,
                threshold=self.max_runtime_errors,
            )
        )

        stat_checks, stat_missing = self._evaluate_statistical_checks(research_report)
        checks.extend(stat_checks)
        stat_failed = any(c.status == GateCheckStatus.FAILED for c in stat_checks)

        if not trades_passed or baseline_missing or telemetry_missing or stat_missing:
            decision = GateDecision.INCONCLUSIVE
        elif dd_passed and return_passed and errors_passed and not stat_failed:
            decision = GateDecision.PASS
        else:
            decision = GateDecision.FAIL

        return GateEvaluationResult(
            gate_name="Gate B: Simulation to Promotion Eligibility",
            decision=decision,
            checks=checks,
            evaluated_at=datetime.now(timezone.utc),
        )

    def evaluate_gate_c(
            self,
            approver: str,
            merge_preview: dict[str, Any],
            config_hash_match: bool = True,
            paper_simulation_attached: bool = True,
    ) -> GateEvaluationResult:
        checks: list[GateCheckItem] = []

        clean_approver = (approver or "").strip()
        invalid_approvers = {"anonymous", "unknown", "none"}
        is_known = (
            len(clean_approver) >= 3
            and clean_approver.lower() not in invalid_approvers
        )
        if self.authorized_approvers is not None:
            is_authorized = clean_approver in self.authorized_approvers
        else:
            is_authorized = is_known

        checks.append(
            GateCheckItem(
                name="authorized_approver",
                status=(
                    GateCheckStatus.PASSED if is_authorized else GateCheckStatus.FAILED
                ),
                message=(
                    f"Authorized operator approval verified: {clean_approver}."
                    if is_authorized
                    else f"Operator '{clean_approver}' is not authorized to promote to main."
                ),
                value=clean_approver,
            )
        )

        if paper_simulation_attached:
            hash_status = (
                GateCheckStatus.PASSED
                if config_hash_match
                else GateCheckStatus.FAILED
            )
            hash_message = (
                "Simulation report config hash matches candidate canonical snapshot."
                if config_hash_match
                else (
                    "Candidate configuration was modified after simulation report "
                    "was generated."
                )
            )
        else:
            hash_status = GateCheckStatus.PASSED
            hash_message = (
                "Direct promotion without paper simulation; report hash check not applicable."
            )

        checks.append(
            GateCheckItem(
                name="evidence_hash_match",
                status=hash_status,
                message=hash_message,
                value=config_hash_match if paper_simulation_attached else None,
            )
        )

        conflicts = merge_preview.get("conflicts", [])
        no_conflicts = len(conflicts) == 0
        checks.append(
            GateCheckItem(
                name="merge_conflict_free",
                status=(
                    GateCheckStatus.PASSED if no_conflicts else GateCheckStatus.FAILED
                ),
                message=(
                    "No merge conflicts against main HEAD."
                    if no_conflicts
                    else f"Found {len(conflicts)} conflict(s) with current main."
                ),
                value=len(conflicts),
                threshold=0,
            )
        )

        all_passed = all(c.status == GateCheckStatus.PASSED for c in checks)
        decision = GateDecision.PASS if all_passed else GateDecision.FAIL

        return GateEvaluationResult(
            gate_name="Gate C: Promotion to Main",
            decision=decision,
            checks=checks,
            evaluated_at=datetime.now(timezone.utc),
        )
