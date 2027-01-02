from __future__ import annotations

from typing import Any

from src.agent.decision_investigation.models import DecisionInvestigationPresentation
from src.agent.decision_investigation.state import DecisionInvestigationState


class PresentExplanationNode:
    def __call__(self, state: DecisionInvestigationState) -> dict[str, Any]:
        evidence = state.get("evidence")
        explanation = state.get("explanation")

        lines: list[str] = ["### 🔍 Decision & Proposal Investigation\n"]
        header_line = self._format_header(evidence)
        if header_line:
            lines.append(header_line + "\n")

        if evidence and evidence.commit_message:
            lines.append(f"**Commit Message:** {evidence.commit_message}")
            if evidence.commit_author:
                lines.append(f"**Author:** {evidence.commit_author}\n")
            else:
                lines.append("")

        if explanation and explanation.summary:
            lines.append(f"**Summary:** {explanation.summary}\n")

        if explanation and explanation.causal_story:
            lines.append("#### Causal Chain & Rationale")
            lines.append(explanation.causal_story + "\n")

        if evidence:
            lines.extend(self._format_runtime_errors(evidence.runtime_errors))
            lines.extend(self._format_evidence_sections(evidence))

        content = "\n".join(lines)
        presentation = DecisionInvestigationPresentation(
            blocks=[{"type": "markdown", "content": content}]
        )

        return {"presentation": presentation}

    @staticmethod
    def _format_header(evidence: Any) -> str:
        if evidence is None:
            return ""
        header_parts: list[str] = []
        if evidence.asset:
            header_parts.append(f"**Asset:** `{evidence.asset}`")
        if evidence.order_id:
            header_parts.append(f"**Order ID:** `{evidence.order_id}`")
        if evidence.decision_id:
            header_parts.append(f"**Decision ID:** `{evidence.decision_id}`")
        if evidence.base_commit:
            display_commit = evidence.base_commit[:7] if len(evidence.base_commit) > 7 else evidence.base_commit
            header_parts.append(f"**Base Commit:** `{display_commit}`")
        if evidence.resolved_commit_hash and evidence.resolved_commit_hash != evidence.base_commit:
            header_parts.append(f"**VCS HEAD:** `{evidence.resolved_commit_hash[:7]}`")
        if evidence.approval_status:
            header_parts.append(f"**Status:** `{evidence.approval_status.upper()}`")
        return " | ".join(header_parts)

    @staticmethod
    def _format_runtime_errors(runtime_errors: list[dict[str, Any]]) -> list[str]:
        if not runtime_errors:
            return []
        lines = ["#### Recorded Exchange / Runtime Errors"]
        for err in runtime_errors:
            ts = err.get("timestamp", "")
            http_status = err.get("http_status")
            exchange_code = err.get("exchange_code")
            message = err.get("message", "")
            details = []
            if http_status is not None:
                details.append(f"HTTP {http_status}")
            if exchange_code is not None:
                details.append(f"code {exchange_code}")
            detail_str = f" ({', '.join(details)})" if details else ""
            lines.append(f"- **{ts}** — `{message}`{detail_str}")
        lines.append("")
        return lines

    @staticmethod
    def _format_evidence_sections(evidence: Any) -> list[str]:
        lines: list[str] = []
        if evidence.configuration_changes:
            lines.append("#### Proposed Parameter Changes")
            for ch in evidence.configuration_changes:
                lines.append(f"- **`{ch.path}`**: `{ch.old_value}` ➔ `{ch.new_value}`")
                if ch.reason:
                    lines.append(f"  *Reason:* {ch.reason}")
            lines.append("")

        if evidence.consistency_warnings:
            lines.append("#### ⚠️ Evidence Consistency Checks")
            for warning in evidence.consistency_warnings:
                lines.append(f"- {warning}")
            lines.append("")

        if evidence.evidence_limitations:
            lines.append("#### Evidence Limitations")
            for limitation in evidence.evidence_limitations:
                lines.append(f"- {limitation}")
            lines.append("")

        if evidence.expected_effect:
            lines.append(f"**Expected Effect:** {evidence.expected_effect}\n")

        if evidence.risks:
            lines.append("#### Risks & Considerations")
            for risk in evidence.risks:
                lines.append(f"- {risk}")
            lines.append("")

        if evidence.triggering_events:
            lines.append("#### Related Timeline Events")
            for event in evidence.triggering_events[:5]:
                ts = event.get("timestamp", "")
                title = event.get("title", "")
                lines.append(f"- **{ts}** — {title}")
            lines.append("")
        return lines
