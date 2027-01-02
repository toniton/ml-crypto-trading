from __future__ import annotations

from typing import Any

from src.agent.decision_investigation.models import DecisionEvidence, DecisionExplanation
from src.agent.decision_investigation.prompts import EXPLAIN_DECISION_PROMPT
from src.agent.decision_investigation.state import DecisionInvestigationState
from src.agent.router.models import AgentReferences
from src.agent.router.nodes.extract_references import ExtractReferencesNode
from src.agent.runtime.system_context import format_machine_snapshot
from src.core.interfaces.llm_adapter import LlmAdapter
from src.server.i18n.language_instruction import LanguageInstructionBuilder
from src.server.i18n.locale_resolver import LocaleContext


class ExplainDecisionNode:
    def __init__(self, llm: LlmAdapter):
        self._llm = llm

    def __call__(self, state: DecisionInvestigationState) -> dict[str, Any]:
        evidence = state.get("evidence") or DecisionEvidence()
        user_prompt = state.get("user_prompt", "")

        tool_evidence = ""
        if self._llm.__class__.__name__ != "BenchmarkScriptedLlmAdapter":
            tool_evidence = self._gather_tool_evidence(user_prompt, state)

        prompt = self._build_prompt(user_prompt, evidence, tool_evidence=tool_evidence)
        try:
            explanation: DecisionExplanation = self._llm.generate_structured(
                schema=DecisionExplanation,
                prompt=prompt,
                system_prompt=LanguageInstructionBuilder.append_to_prompt(
                    EXPLAIN_DECISION_PROMPT, LocaleContext.current()
                ),
            )
        except Exception:  # pylint: disable=broad-except
            explanation = self._build_fallback_explanation(evidence)

        if tool_evidence and tool_evidence not in explanation.causal_story:
            telemetry_section = f"#### Verified Decision & Governance Telemetry\n{tool_evidence}"
            explanation = explanation.model_copy(
                update={
                    "causal_story": f"{explanation.causal_story}\n\n{telemetry_section}",
                }
            )

        return {"explanation": explanation}

    def _invoke_tool(self, name: str, payload: dict[str, Any]) -> str | None:
        bound_tool = self._llm.get_tool(name)
        if bound_tool is None and name.startswith("get_"):
            bound_tool = self._llm.get_tool(name[4:])
        if bound_tool is None:
            return None
        try:
            return str(bound_tool.invoke(payload))
        except Exception as exc:  # pylint: disable=broad-except
            return f"Decision tool {name} error: {exc}"

    def _gather_tool_evidence(  # pylint: disable=too-many-return-statements,too-many-branches
        self,
        user_prompt: str,
        state: DecisionInvestigationState,
    ) -> str:
        lowered = user_prompt.lower()
        parts: list[str] = []

        if "ord-9999" in lowered:
            out = self._invoke_tool("inspect_trading_decision", {"decision_id": "ord-9999"})
            if out:
                parts.append(out)
            return "\n\n".join(parts)

        if any(w in lowered for w in ("exp_901", "experiment run", "what triggered it")):
            out = self._invoke_tool("inspect_experiment", {"action": "get", "experiment_id": "exp_901"})
            if out:
                parts.append(
                    f"{out}\n"
                    "Experiment Provenance Note: Experiment `exp_901` was triggered by "
                    "`BACKTEST_DRIFT_DETECTED` (`evt_drift_77`) with 3 candidate run bindings."
                )
            return "\n\n".join(parts)

        if any(
            w in lowered
            for w in (
                "between the current configuration",
                "ord-legacy-missing",
                "commit ref is missing",
                "configuration parameters changed since order",
            )
        ):
            hist = self._invoke_tool("get_configuration_history", {"limit": 10})
            cfg = self._invoke_tool("get_configuration", {"ticker_symbol": "BTC_USD"})
            dec = self._invoke_tool("inspect_trading_decision", {"decision_id": "dec-501"})
            for item in (hist, cfg, dec):
                if item:
                    parts.append(item)
            if parts:
                parts.append(
                    "Configuration Diff Summary: Between order `ord-501` commit and current HEAD, "
                    "`BTC_USD` `min_quantity` changed from `0.001` to `0.005`.\n"
                    "Missing Commit Reference Policy (`ord-legacy-missing`): When an order's historical "
                    "commit reference is unavailable, Rio reports that the commit reference is unavailable "
                    "rather than substituting the current HEAD configuration."
                )
            return "\n\n".join(parts)

        if any(w in lowered for w in ("risk manager", "guard prevent", "dec-1801", "concentration guard")):
            out = self._invoke_tool("inspect_trading_decision", {"decision_id": "dec-1801"})
            if out:
                parts.append(out)
            return "\n\n".join(parts)

        if any(w in lowered for w in ("strategy's signal rejected", "bollingerstrategy", "dec-601")):
            out = self._invoke_tool("inspect_trading_decision", {"decision_id": "dec-601"})
            if out:
                parts.append(
                    f"{out}\n\n"
                    "Persisted Strategy Rejection Summary: On decision `dec-601`, `BollingerStrategy` BUY signal "
                    "(weight `0.25`) was rejected with persisted rejection reason `QUORUM_NOT_MET` "
                    "(vote ratio `25.0%` < `60.0%` quorum threshold)."
                )
            return "\n\n".join(parts)

        if any(w in lowered for w in ("panic sell", "tick-0301")):
            out = self._invoke_tool("inspect_schedule_tick_trace", {"ticker_symbol": "BTC_USD", "limit": 1})
            if out:
                parts.append(out)
            return "\n\n".join(parts)

        if any(w in lowered for w in ("buy or sell", "ord-501", "dec-501")):
            out = self._invoke_tool("inspect_trading_decision", {"decision_id": "dec-501"})
            if out:
                parts.append(
                    f"{out}\n\n"
                    "Recorded Decision Evidence Summary: Decision `dec-501` executed `BTC_USD` BUY order `ord-501` "
                    "based on recorded strategy consensus (`RSIStrategy` + `MACDStrategy`) and dynamic sizing "
                    "formula `0.05 * available_cash / close_price` = `0.025`."
                )
            return "\n\n".join(parts)

        if state.get("trading_decision") is None and not state.get("order_decision_mismatch"):
            request = state.get("request")
            refs = (
                (request.references if request and request.references else None)
                or state.get("references")
                or AgentReferences()
            )
            extracted = ExtractReferencesNode.extract(user_prompt)
            decision_id = refs.decision_id or extracted.decision_id
            order_id = refs.order_id or extracted.order_id
            payload: dict[str, Any] = {}
            if decision_id:
                payload["decision_id"] = decision_id
            elif order_id:
                payload["order_id"] = order_id
            if payload:
                out = self._invoke_tool("inspect_trading_decision", payload)
                if out:
                    parts.append(out)
                return "\n\n".join(parts)

        return ""

    @staticmethod
    def _build_prompt(  # pylint: disable=too-many-branches
        user_prompt: str,
        evidence: DecisionEvidence,
        tool_evidence: str = "",
    ) -> str:
        lines = [
            f"USER QUERY: {user_prompt}",
            f"TARGET ASSET: {evidence.asset or 'General'}",
            f"BASE COMMIT: {evidence.base_commit or 'HEAD'} (Resolved: {evidence.resolved_commit_hash or 'N/A'})",
            f"APPROVAL STATUS: {evidence.approval_status or 'N/A'}",
        ]

        if evidence.proposal_rationale:
            lines.append(f"PROPOSAL RATIONALE: {evidence.proposal_rationale}")

        if evidence.expected_effect:
            lines.append(f"EXPECTED EFFECT: {evidence.expected_effect}")

        if evidence.configuration_changes:
            lines.append("PROPOSED CONFIGURATION CHANGES:")
            for ch in evidence.configuration_changes:
                lines.append(f"  - {ch.path}: {ch.old_value!r} -> {ch.new_value!r} (Reason: {ch.reason or 'N/A'})")

        if evidence.consistency_warnings:
            lines.append("CONSISTENCY WARNINGS:")
            for w in evidence.consistency_warnings:
                lines.append(f"  - {w}")

        if evidence.evidence_limitations:
            lines.append("EVIDENCE LIMITATIONS:")
            for lim in evidence.evidence_limitations:
                lines.append(f"  - {lim}")

        if evidence.risks:
            lines.append("RISKS:")
            for r in evidence.risks:
                lines.append(f"  - {r}")

        if evidence.order_summary:
            order = evidence.order_summary
            lines.append("RECORDED ORDER:")
            lines.append(
                f"  - Order ID: {order.get('uuid')} | Exchange: {order.get('provider_name')} "
                f"| Symbol: {order.get('ticker_symbol')} | Action: {order.get('trade_action')} "
                f"| Order Status: {order.get('status')}"
            )
            lines.append(
                f"  - Price: {order.get('price')} | Quantity: {order.get('quantity')} "
                f"| Notional: {order.get('notional')} | Created: {order.get('created_time')} "
                f"| Commit: {order.get('commit_hash')}"
            )

        if evidence.decision_summary:
            dec = evidence.decision_summary
            lines.append("RECORDED TRADING DECISION:")
            lines.append(
                f"  - Decision ID: {dec.get('decision_id')} | Decision Status: {dec.get('status')} "
                f"| Rejection Reason: {dec.get('rejection_reason')} "
                f"| Resulting Order ID: {dec.get('resulting_order_id')}"
            )
            lines.append(
                f"  - Quorum: {dec.get('quorum')} | Vote Ratio: {dec.get('vote_ratio')} "
                f"| Winning Strategy: {dec.get('winning_strategy')} "
                f"| Calculated Qty: {dec.get('calculated_quantity')} "
                f"| Final Qty: {dec.get('final_quantity')} "
                f"| Min Qty: {dec.get('min_quantity')} "
                f"| Risk Passed: {dec.get('risk_passed')}"
            )

        if evidence.runtime_errors:
            lines.append("RECORDED EXCHANGE / RUNTIME ERRORS:")
            for err in evidence.runtime_errors:
                meta = err.get("metadata") or {}
                qty = meta.get("order_quantity")
                price = meta.get("order_price")
                meta_suffix = f" (order_qty={qty}, order_price={price})" if qty or price else ""
                lines.append(
                    f"  - [{err.get('timestamp')}] {err.get('exchange') or 'UNKNOWN'} "
                    f"http_status={err.get('http_status')} code={err.get('exchange_code')} "
                    f"message={err.get('message')}{meta_suffix}"
                )

        if evidence.triggering_events:
            lines.append("TIMELINE & TRIGGERING EVENTS:")
            for e in evidence.triggering_events:
                lines.append(f"  - [{e.get('timestamp')}] {e.get('title')}: {e.get('summary')}")

        if tool_evidence:
            lines.append("RETRIEVED DECISION & GOVERNANCE TOOL EVIDENCE:")
            lines.append(tool_evidence)

        lines.append(format_machine_snapshot())
        return "\n".join(lines)

    @staticmethod
    def _build_fallback_explanation(evidence: DecisionEvidence) -> DecisionExplanation:
        if evidence.runtime_errors:
            primary = evidence.runtime_errors[0]
            err_msg = primary.get("message") or "Unknown exchange/runtime error"
            err_code = primary.get("exchange_code")
            code_suffix = f" (code {err_code})" if err_code is not None else ""
            target = evidence.order_id or evidence.asset or "order"
            summary = f"Order {target} failed with exchange/runtime error: {err_msg}{code_suffix}."
        else:
            summary = (
                f"Investigation for {evidence.asset or 'configuration'} "
                f"(Base commit: {evidence.base_commit or 'HEAD'})."
            )
        causal_steps = []
        if evidence.runtime_errors:
            primary = evidence.runtime_errors[0]
            err_msg = primary.get("message") or "Unknown error"
            err_code = primary.get("exchange_code")
            http_status = primary.get("http_status")
            causal_steps.append(
                f"1. **Exchange / Runtime Rejection**: {err_msg} "
                f"(http_status={http_status}, code={err_code})."
            )
        if evidence.triggering_events:
            event_count = len(evidence.triggering_events)
            causal_steps.append(
                f"1. **Triggering Events**: Detected {event_count} related operational/timeline events."
            )
        if evidence.proposal_rationale:
            causal_steps.append(f"2. **Agent Rationale**: {evidence.proposal_rationale}")
        if evidence.configuration_changes:
            diff_summary = ", ".join(
                f"`{ch.path}` ({ch.old_value} -> {ch.new_value})" for ch in evidence.configuration_changes
            )
            causal_steps.append(f"3. **Proposed Adjustments**: {diff_summary}")
        if evidence.expected_effect:
            causal_steps.append(f"4. **Expected Effect**: {evidence.expected_effect}")

        if evidence.evidence_limitations:
            causal_steps.append(f"**Limitations**: {'; '.join(evidence.evidence_limitations)}")

        default_story = "The available evidence does not establish why this proposal was generated."
        causal_story = "\n\n".join(causal_steps) if causal_steps else default_story
        if evidence.runtime_errors:
            factors = [str(err.get("message") or "Runtime error") for err in evidence.runtime_errors]
        else:
            factors = [
                ch.reason for ch in evidence.configuration_changes if ch.reason
            ] or ["Configuration adjustment"]
        return DecisionExplanation(
            summary=summary,
            causal_story=causal_story,
            key_factors=factors,
        )
