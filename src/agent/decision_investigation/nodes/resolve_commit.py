from __future__ import annotations

from typing import Any, Optional

from src.agent.decision_investigation.state import DecisionInvestigationState
from src.vcs.application.service import VCSService


class ResolveCommitNode:
    def __init__(self, vcs: Optional[VCSService] = None):
        self._vcs = vcs

    def __call__(self, state: DecisionInvestigationState) -> dict[str, Any]:
        request = state.get("request")
        refs = (request.references if request and request.references else None) or state.get("references")
        approval = state.get("approval")
        order = state.get("order")
        trading_decision = state.get("trading_decision")

        order_commit = (
            order.commit_hash
            if order is not None and order.commit_hash and order.commit_hash != "HEAD"
            else None
        )
        decision_commit = (
            trading_decision.commit_hash
            if trading_decision is not None
            and trading_decision.commit_hash
            and trading_decision.commit_hash != "HEAD"
            else None
        )
        execution_commit = order_commit or decision_commit
        has_explicit_proposal_ref = bool(refs and (refs.approval_id or refs.proposal_id))
        if execution_commit and not has_explicit_proposal_ref:
            commit_ref = execution_commit
        else:
            commit_ref = (
                (approval.base_commit if approval and approval.base_commit else None)
                or (refs.commit_hash if refs else None)
                or execution_commit
            )
        resolved_commit_hash: Optional[str] = None
        commit_message: Optional[str] = None
        commit_author: Optional[str] = None
        base_config: Optional[dict[str, Any]] = None
        commit_diff_changes: list[Any] = []

        if self._vcs and commit_ref:
            try:
                resolved = self._vcs.resolve_commit_hash(commit_ref)
                if isinstance(resolved, str):
                    resolved_commit_hash = resolved
                
                target_hash = resolved_commit_hash or commit_ref
                commit_obj = self._vcs.head(target_hash)
                if commit_obj:
                    msg = getattr(commit_obj, "message", None)
                    auth = getattr(commit_obj, "author", None)
                    if isinstance(msg, str):
                        commit_message = msg
                    if isinstance(auth, str):
                        commit_author = auth

                    parent_h = getattr(commit_obj, "parent_hash", None)
                    if parent_h:
                        commit_diff_changes = self._vcs.diff(parent_h, target_hash)

                base = self._vcs.checkout(target_hash)
                if isinstance(base, dict):
                    base_config = base
            except Exception:
                pass

        return {
            "resolved_commit_hash": resolved_commit_hash,
            "commit_message": commit_message,
            "commit_author": commit_author,
            "base_config": base_config,
            "commit_diff_changes": commit_diff_changes,
        }
