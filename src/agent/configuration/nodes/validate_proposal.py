from __future__ import annotations

from src.agent.configuration.configuration_service import ConfigurationService
from src.agent.configuration.models import ValidationResult
from src.agent.configuration.state import ConfigurationAgentState


class ValidateProposalNode:
    HIGH_CONSENSUS_FACTOR_WARNING_THRESHOLD = 2.5

    def __init__(self, configuration_service: ConfigurationService):
        self._configuration_service = configuration_service

    def __call__(self, state: ConfigurationAgentState) -> dict:
        validation: ValidationResult = self._configuration_service.validate_proposal(state["proposal"])
        validation = self._apply_scoping_warnings(validation, state)
        validation = self._apply_consensus_warnings(validation, state)
        return {"validation": validation}

    @classmethod
    def _apply_consensus_warnings(
            cls,
            validation: ValidationResult,
            state: ConfigurationAgentState,
    ) -> ValidationResult:
        proposal = state["proposal"]
        for change in proposal.changes:
            if not (change.path.endswith(".consensus.buy") or change.path.endswith(".consensus.sell")):
                continue
            if isinstance(change.new_value, (int, float)) and not isinstance(change.new_value, bool):
                factor = float(change.new_value)
                if factor > cls.HIGH_CONSENSUS_FACTOR_WARNING_THRESHOLD:
                    quorum_pct = (factor / (1.0 + factor)) * 100.0
                    validation.warnings.append(
                        f"'{change.path}={factor}' is a weighted odds ratio requiring "
                        f"{quorum_pct:.1f}% weighted quorum (factor / (1 + factor)), "
                        "which may prevent strategies from reaching quorum."
                    )
        return validation

    @staticmethod
    def _apply_scoping_warnings(validation: ValidationResult, state: ConfigurationAgentState) -> ValidationResult:
        request = state.get("request")
        if not request or not request.goal or not request.goal.target_asset:
            return validation
        target_asset = request.goal.target_asset.strip()
        if not target_asset or target_asset.lower() in {"null", "none", "nil", "n/a", "undefined"}:
            return validation
        proposal = state["proposal"]
        asset_prefix = f"assets.{target_asset}."
        for change in proposal.changes:
            if change.path.startswith(asset_prefix):
                continue
            if change.path.startswith("assets."):
                validation.warnings.append(
                    f"Request was scoped to asset {target_asset}, but '{change.path}' targets a different asset."
                )
            else:
                validation.warnings.append(
                    f"Request was scoped to asset {target_asset}, but '{change.path}' is a global "
                    "setting that applies to all assets."
                )
        return validation
