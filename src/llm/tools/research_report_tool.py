from __future__ import annotations

from typing import Optional, Type

from langchain_core.tools import BaseTool
from pydantic import BaseModel, ConfigDict, Field

from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.server.services.research_report_service import ResearchReportService


class ResearchReportInput(BaseModel):
    ticker_symbol: str = Field(
        description="Ticker symbol of the asset (e.g., 'BTC_USD')."
    )
    experiment_id: Optional[str] = Field(
        default=None,
        description="Optional experiment ID to scope statistical validation.",
    )


class ResearchReportTool(BaseTool, ApplicationLoggingMixin):
    model_config = ConfigDict(arbitrary_types_allowed=True)
    name: str = "get_research_report"
    description: str = (
        "Returns statistical validation (Sharpe, adjusted t-stat/p-value, Deflated Sharpe Ratio, "
        "PBO, placebo test), cost robustness, capital capacity, and classified drift for an asset."
    )
    args_schema: Type[BaseModel] = ResearchReportInput
    research_report_service: ResearchReportService

    def __init__(self, research_report_service: ResearchReportService) -> None:
        super().__init__(research_report_service=research_report_service)

    def _run(self, ticker_symbol: str, experiment_id: Optional[str] = None) -> str:  # pylint: disable=arguments-differ
        report = self.research_report_service.build_report(
            ticker_symbol=ticker_symbol.strip(),
            experiment_id=experiment_id,
        )
        sv = report.statistical_validation
        lines = [f"Strategy Research Report [{report.ticker_symbol}]:", f"  Assessment: {report.assessment}"]
        if sv.inference is not None:
            inf = sv.inference
            lines.append(
                f"  Sharpe: {inf.sharpe_ratio:.2f} (95% CI [{inf.sharpe_ci.lower:.2f}, {inf.sharpe_ci.upper:.2f}]) | "
                f"adj t={inf.t_statistic:.2f}, p={inf.p_value:.4f}, eff_N={inf.effective_sample_size:.1f}"
            )
        if sv.deflated_sharpe is not None:
            dsr = sv.deflated_sharpe
            lines.append(
                f"  Deflated Sharpe Ratio: {dsr.deflated_sharpe_ratio:.2f} "
                f"(trials={dsr.raw_trials}, eff_trials={dsr.effective_trials:.1f}, significant={dsr.significant})"
            )
        if sv.pbo.available and sv.pbo.pbo is not None:
            lines.append(f"  PBO: {sv.pbo.pbo * 100:.1f}% ({sv.pbo.note})")
        if sv.placebo.available:
            lines.append(
                f"  Placebos: outperformed {sv.placebo.outperformed_count}/{sv.placebo.placebo_count} "
                f"(p={sv.placebo.empirical_p_value})"
            )
        if report.capacity is not None:
            cap = report.capacity.max_practical_capital
            cap_str = f"${cap:,.0f}" if cap is not None else "None met Sharpe floor"
            lines.append(f"  Max practical capital: {cap_str}")
        if report.drift_classification is not None:
            drift = report.drift_classification
            categories = ", ".join(category.value for category in drift.categories) or "none"
            lines.append(
                f"  Drift: {'detected' if drift.drifted else 'not detected'} "
                f"(categories={categories})"
            )
            for finding in drift.findings:
                lines.append(f"    - [{finding.severity}] {finding.summary}")
        if report.outstanding_requirements:
            lines.append("  Outstanding requirements:")
            for req in report.outstanding_requirements:
                lines.append(f"    - {req}")
        return "\n".join(lines)
