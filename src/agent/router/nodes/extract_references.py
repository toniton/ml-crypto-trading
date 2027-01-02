from __future__ import annotations

import re
from typing import Any, Optional

from src.agent.router.models import AgentReferences
from src.agent.router.state import RouterState

_UUID_PATTERN = re.compile(
    r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b",
    re.IGNORECASE,
)
_LABELED_ORDER_ID_PATTERN = re.compile(
    r"(?:order[\s_-]*id[\s:\n]+)(ord-[a-zA-Z0-9_-]+|"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)
_SHORT_ORDER_ID_PATTERN = re.compile(r"\b(ord-[a-zA-Z0-9_-]+)\b", re.IGNORECASE)
_DECISION_ID_PATTERN = re.compile(r"\b(dec[_-][a-zA-Z0-9_-]+)\b", re.IGNORECASE)
_LABELED_COMMIT_HASH_PATTERN = re.compile(
    r"(?:(?:base|config)\s+commit|base|commit)[\s:\n]+([0-9a-f]{7,40})(?![0-9a-f-])",
    re.IGNORECASE,
)
_UNLABELED_COMMIT_HASH_PATTERN = re.compile(
    r"(?<![0-9a-f_-])([0-9a-f]{7,40})(?![0-9a-f_-])",
    re.IGNORECASE,
)
_NON_ORDER_UUID_PREFIX = re.compile(
    r"(?:proposal|approval|incident|event)[\s_-]*(?:id)?[\s:\n]+$",
    re.IGNORECASE,
)
_HEX_LETTER_PATTERN = re.compile(r"[a-f]", re.IGNORECASE)
_ASSET_PATTERN = re.compile(
    r"\b([A-Z0-9]{2,6})\s*[_/]\s*(USD|USDT|USDC|EUR|BTC|ETH)\b",
    re.IGNORECASE,
)
_PROPOSAL_PATTERN = re.compile(r"\b(prop-[a-f0-9]+|ebp_[a-zA-Z0-9_-]+)\b", re.IGNORECASE)
_APPROVAL_PATTERN = re.compile(r"\b(appr-[a-f0-9]+)\b", re.IGNORECASE)
_EXPERIMENT_PATTERN = re.compile(r"\b(exp_[a-zA-Z0-9_-]+)\b", re.IGNORECASE)
_CANDIDATE_PATTERN = re.compile(r"\b(cand_[a-zA-Z0-9_-]+)\b", re.IGNORECASE)


class ExtractReferencesNode:
    """Deterministically extracts structured entity references from user prompts."""

    @classmethod
    def extract(cls, prompt: str) -> AgentReferences:
        asset: Optional[str] = None
        asset_match = _ASSET_PATTERN.search(prompt)
        if asset_match:
            asset = f"{asset_match.group(1)}_{asset_match.group(2)}".upper()

        decision_match = _DECISION_ID_PATTERN.search(prompt)
        decision_id = decision_match.group(1) if decision_match else None

        order_id = cls._extract_order_id(prompt)
        commit_hash = cls._extract_commit_hash(prompt)

        prop_match = _PROPOSAL_PATTERN.search(prompt)
        proposal_id = prop_match.group(1) if prop_match else None

        appr_match = _APPROVAL_PATTERN.search(prompt)
        approval_id = appr_match.group(1) if appr_match else None

        exp_match = _EXPERIMENT_PATTERN.search(prompt)
        experiment_id = exp_match.group(1) if exp_match else None

        cand_match = _CANDIDATE_PATTERN.search(prompt)
        candidate_id = cand_match.group(1) if cand_match else None

        return AgentReferences(
            asset=asset,
            commit_hash=commit_hash,
            proposal_id=proposal_id,
            approval_id=approval_id,
            experiment_id=experiment_id,
            candidate_id=candidate_id,
            order_id=order_id,
            decision_id=decision_id,
        )

    @staticmethod
    def _extract_order_id(prompt: str) -> Optional[str]:
        labeled_match = _LABELED_ORDER_ID_PATTERN.search(prompt)
        if labeled_match:
            return labeled_match.group(1)

        short_match = _SHORT_ORDER_ID_PATTERN.search(prompt)
        if short_match:
            return short_match.group(1)

        for uuid_match in _UUID_PATTERN.finditer(prompt):
            prefix = prompt[max(0, uuid_match.start() - 32):uuid_match.start()]
            if not _NON_ORDER_UUID_PREFIX.search(prefix):
                return uuid_match.group(1)
        return None

    @staticmethod
    def _extract_commit_hash(prompt: str) -> Optional[str]:
        labeled_match = _LABELED_COMMIT_HASH_PATTERN.search(prompt)
        if labeled_match:
            return labeled_match.group(1).lower()

        scrubbed = _UUID_PATTERN.sub(" ", prompt)
        for match in _UNLABELED_COMMIT_HASH_PATTERN.finditer(scrubbed):
            candidate = match.group(1).lower()
            if _HEX_LETTER_PATTERN.search(candidate):
                return candidate
        return None

    def __call__(self, state: RouterState) -> dict[str, Any]:
        prompt = state.get("user_prompt", "")
        return {"references": self.extract(prompt)}


def extract_deterministic_references(prompt: str) -> AgentReferences:
    return ExtractReferencesNode.extract(prompt)
