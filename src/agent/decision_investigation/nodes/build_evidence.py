from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from api.interfaces.order import Order
from api.interfaces.trade_action import OrderStatus
from src.agent.configuration.models import ConfigChange
from src.agent.decision_investigation.models import DecisionEvidence
from src.agent.decision_investigation.state import DecisionInvestigationState
from src.agent.runtime_debug.models import RuntimeErrorEvent
from src.trading.decision.trading_decision import TradingDecision

_TRIGGER_EVENT_KEYWORDS = (
    "STARVATION",
    "ANOMALY",
    "APPROVAL",
    "ERROR",
    "DECISION",
    "ORDER",
)
_TIMELINE_RELEVANCE_WINDOW = timedelta(minutes=10)
_MAX_TRIGGERING_EVENTS = 10
_MAX_UNCORROBORATED_MESSAGES = 3


class BuildEvidenceNode:
    """Assembles structured decision, order, runtime-error, and timeline evidence."""

    def __call__(self, state: DecisionInvestigationState) -> dict[str, Any]:
        request = state.get("request")
        refs = (
            (request.references if request and request.references else None)
            or state.get("references")
        )
        approval = state.get("approval")
        order = state.get("order")
        trading_decision = state.get("trading_decision")
        runtime_errors = state.get("runtime_errors") or []
        uncorroborated_errors = state.get("uncorroborated_runtime_errors") or []
        order_decision_mismatch = state.get("order_decision_mismatch")
        anchor_timestamp = state.get("anchor_timestamp")
        base_config = state.get("base_config")
        resolved_commit = state.get("resolved_commit_hash")
        timeline_items = state.get("timeline_items") or []

        has_execution_evidence = bool(order or trading_decision or runtime_errors)
        has_explicit_proposal_ref = bool(refs and (refs.approval_id or refs.proposal_id))
        use_approval = (
            approval
            if approval is not None and (not has_execution_evidence or has_explicit_proposal_ref)
            else None
        )

        asset = (
            (use_approval.asset if use_approval else None)
            or (order.ticker_symbol if order is not None else None)
            or (trading_decision.ticker_symbol if trading_decision is not None else None)
            or (refs.asset if refs else None)
        )
        base_commit = (
            (use_approval.base_commit if use_approval else None)
            or (refs.commit_hash if refs else None)
            or (order.commit_hash if order is not None else None)
            or (trading_decision.commit_hash if trading_decision is not None else None)
        )

        changes: list[ConfigChange] = []
        risks: list[str] = []
        expected_effect: Optional[str] = None
        proposal_rationale: Optional[str] = None
        consistency_warnings: list[str] = []
        evidence_limitations: list[str] = []

        if order_decision_mismatch:
            evidence_limitations.append(order_decision_mismatch)

        if use_approval and use_approval.proposed_change:
            raw_changes = use_approval.proposed_change.get("changes", [])
            for ch in raw_changes:
                if isinstance(ch, dict):
                    change_obj = ConfigChange(
                        path=ch.get("path", ""),
                        old_value=ch.get("old_value"),
                        new_value=ch.get("new_value"),
                        reason=ch.get("reason", ""),
                    )
                    changes.append(change_obj)

                    if base_config and change_obj.path:
                        actual_val = self._get_nested_val(base_config, change_obj.path)
                        if actual_val is not None and str(actual_val) != str(change_obj.old_value):
                            consistency_warnings.append(
                                f"Value mismatch for '{change_obj.path}': "
                                f"proposal says {change_obj.old_value!r}, "
                                f"base commit has {actual_val!r}."
                            )

            risks = use_approval.proposed_change.get("risks", [])
            expected_effect = use_approval.proposed_change.get("expected_effect")
            proposal_rationale = use_approval.description
        else:
            diff_changes = state.get("commit_diff_changes") or []
            if diff_changes:
                if asset:
                    matched = [
                        c for c in diff_changes if f"assets.{asset}" in c.path or c.path == asset
                    ]
                    changes = matched if matched else list(diff_changes)
                else:
                    changes = list(diff_changes)
                evidence_limitations.append(
                    "Reconstructed parameter changes directly from VCS commit diff."
                )
            elif not has_execution_evidence:
                evidence_limitations.append(
                    f"No persistent approval proposal record found matching "
                    f"asset '{asset}' and commit '{base_commit}'."
                )

        if order is not None and order.status == OrderStatus.REJECTED and not runtime_errors:
            if uncorroborated_errors:
                messages = list(
                    dict.fromkeys(
                        err.message for err in uncorroborated_errors if err.message
                    )
                )[:_MAX_UNCORROBORATED_MESSAGES]
                details = (
                    f" ({'; '.join(messages)})" if messages else ""
                )
                evidence_limitations.append(
                    "Order status is REJECTED and no order-linked exchange/runtime error "
                    f"matched this order directly; {len(uncorroborated_errors)} unlinked "
                    "asset-level error(s) occurred within +/-5 minutes and cannot be "
                    f"unambiguously attributed to this order{details}."
                )
            else:
                evidence_limitations.append(
                    "Order status is REJECTED, but no matching exchange/runtime error "
                    "event was found in storage for this order."
                )

        triggering_events = self._filter_triggering_events(timeline_items, anchor_timestamp)
        order_summary = self._serialize_order(order) if order is not None else None
        decision_summary = (
            self._serialize_decision(trading_decision)
            if trading_decision is not None
            else None
        )
        serialized_errors = [
            self._serialize_runtime_error(err)
            for err in runtime_errors
        ]

        resolved_commit_str = str(resolved_commit) if isinstance(resolved_commit, str) else None
        raw_msg = state.get("commit_message")
        raw_auth = state.get("commit_author")
        commit_message = str(raw_msg) if isinstance(raw_msg, str) else None
        commit_author = str(raw_auth) if isinstance(raw_auth, str) else None

        evidence = DecisionEvidence(
            asset=asset,
            base_commit=base_commit,
            resolved_commit_hash=resolved_commit_str,
            commit_message=commit_message,
            commit_author=commit_author,
            proposed_commit=use_approval.proposed_config_hash if use_approval else None,
            approval_id=use_approval.id if use_approval else (refs.approval_id if refs else None),
            proposal_id=use_approval.proposal_id if use_approval else (refs.proposal_id if refs else None),
            order_id=(order.uuid if order is not None else None) or (refs.order_id if refs else None),
            decision_id=(
                trading_decision.decision_id
                if trading_decision is not None
                else (
                    order.decision_id
                    if order_decision_mismatch and order is not None
                    else (refs.decision_id if refs else None)
                )
            ),
            order_summary=order_summary,
            decision_summary=decision_summary,
            runtime_errors=serialized_errors,
            configuration_changes=changes,
            triggering_events=triggering_events,
            proposal_rationale=proposal_rationale or commit_message,
            risks=risks,
            expected_effect=expected_effect,
            approval_status=use_approval.status.value if use_approval and use_approval.status else None,
            consistency_warnings=consistency_warnings,
            evidence_limitations=evidence_limitations,
        )

        return {"evidence": evidence}

    @staticmethod
    def _get_nested_val(data: dict[str, Any], path: str) -> Any:
        curr: Any = data
        for part in path.split("."):
            if isinstance(curr, dict) and part in curr:
                curr = curr[part]
            else:
                return None
        return curr

    @classmethod
    def _filter_triggering_events(
        cls,
        timeline_items: list[dict[str, Any]],
        anchor_timestamp: Optional[datetime],
    ) -> list[dict[str, Any]]:
        triggering_events: list[dict[str, Any]] = []
        for item in timeline_items:
            if anchor_timestamp is not None and not cls._is_within_window(
                item.get("timestamp"), anchor_timestamp
            ):
                continue
            category = str(item.get("category", "")).upper()
            title = str(item.get("title", ""))
            summary = str(item.get("summary", ""))
            if any(k in category or k in title.upper() for k in _TRIGGER_EVENT_KEYWORDS):
                triggering_events.append({
                    "timestamp": item.get("timestamp"),
                    "category": item.get("category"),
                    "title": title,
                    "summary": summary,
                })
                if len(triggering_events) >= _MAX_TRIGGERING_EVENTS:
                    break
        return triggering_events

    @staticmethod
    def _is_within_window(raw_timestamp: Any, anchor: datetime) -> bool:
        if not raw_timestamp:
            return True
        try:
            if isinstance(raw_timestamp, datetime):
                parsed = raw_timestamp
            else:
                parsed = datetime.fromisoformat(str(raw_timestamp).replace("Z", "+00:00"))
        except ValueError:
            return True
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        anchor_utc = (
            anchor.replace(tzinfo=timezone.utc)
            if anchor.tzinfo is None
            else anchor.astimezone(timezone.utc)
        )
        return abs(parsed.astimezone(timezone.utc) - anchor_utc) <= _TIMELINE_RELEVANCE_WINDOW

    @staticmethod
    def _serialize_order(order: Order) -> dict[str, Any]:
        notional: Optional[str] = None
        try:
            notional = str(Decimal(str(order.price)) * Decimal(str(order.quantity)))
        except InvalidOperation:
            notional = None
        created_iso = datetime.fromtimestamp(float(order.created_time), tz=timezone.utc).isoformat()
        return {
            "uuid": order.uuid,
            "provider_name": order.provider_name,
            "ticker_symbol": order.ticker_symbol,
            "trade_action": order.trade_action.value,
            "status": order.status.value if order.status is not None else None,
            "price": str(order.price),
            "quantity": str(order.quantity),
            "notional": notional,
            "created_time": created_iso,
            "commit_hash": order.commit_hash,
        }

    @staticmethod
    def _serialize_decision(decision: TradingDecision) -> dict[str, Any]:
        ts_iso = datetime.fromtimestamp(float(decision.timestamp), tz=timezone.utc).isoformat()
        return {
            "decision_id": decision.decision_id,
            "status": decision.status.value,
            "rejection_reason": decision.rejection_reason,
            "resulting_order_id": decision.resulting_order_id,
            "timestamp": ts_iso,
            "winning_strategy": decision.winning_strategy,
            "quorum": decision.consensus_snapshot.quorum,
            "vote_ratio": decision.consensus_snapshot.vote_ratio,
            "calculated_quantity": (
                str(decision.sizing_snapshot.calculated_quantity)
                if decision.sizing_snapshot.calculated_quantity is not None
                else None
            ),
            "final_quantity": (
                str(decision.sizing_snapshot.final_quantity)
                if decision.sizing_snapshot.final_quantity is not None
                else None
            ),
            "min_quantity": str(decision.sizing_snapshot.min_quantity),
            "close_price": str(decision.market_snapshot.close_price),
            "risk_passed": decision.risk_evaluation.passed,
            "risk_rejection_reason": decision.risk_evaluation.rejection_reason,
        }

    @staticmethod
    def _serialize_runtime_error(err: RuntimeErrorEvent) -> dict[str, Any]:
        ts = err.timestamp
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return {
            "timestamp": ts.astimezone(timezone.utc).isoformat(),
            "component": err.component,
            "error_type": err.error_type,
            "message": err.message,
            "exchange_code": err.exchange_code,
            "http_status": err.http_status,
            "order_id": err.order_id,
            "asset": err.asset,
            "exchange": err.exchange,
            "metadata": err.metadata,
        }
