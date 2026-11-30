from __future__ import annotations

from typing import Any, List, Tuple

from api.interfaces.timeframe import Timeframe
from api.interfaces.asset_schedule import AssetSchedule
from src.agent.configuration.configuration_service import ConfigurationService as AgentConfigurationService
from src.agent.configuration.models import ConfigurationProposal, ValidationResult
from src.configuration.trading_config import TradingConfig
from src.core.interfaces.database_manager import DatabaseManager
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.trading.regimes.market_regime import MarketRegime
from src.vcs.application.service import VCSService
from src.vcs.domain.exceptions import CommitNotFoundError, InvalidReferenceError


class ConfigurationService:
    def __init__(self, db_manager: DatabaseManager):
        self._db_manager = db_manager
        self._vcs = VCSService(db_manager)
        self._delegate = AgentConfigurationService(vcs=self._vcs)

    def get_config(self) -> dict:
        raw = self._delegate.load_raw_config()
        commit_hash = None
        try:
            head_commit = self._vcs.head("HEAD")
            commit_hash = head_commit.hash
        except (CommitNotFoundError, InvalidReferenceError):
            pass
        result = dict(raw) if raw else {}
        result["commit_hash"] = commit_hash
        if "assets" not in result:
            result["assets"] = []
        return result

    @classmethod
    def get_options(cls) -> dict:
        return {
            "exchanges": [
                exchange_provider.value for exchange_provider in ExchangeProvidersEnum
            ],
            "timeframes": [
                candle_timeframe.value for candle_timeframe in Timeframe
            ],
            "schedules": [
                {
                    "value": asset_schedule.value,
                    "label": asset_schedule.name.replace("_", " ").title(),
                }
                for asset_schedule in AssetSchedule
            ],
            "regimes": [regime.value for regime in MarketRegime],
        }

    def commit_config(
            self,
            config_data: dict,
            author: str = "user",
            message: str = "Update bot configuration",
            ref: str = "HEAD",
    ) -> Any:
        raw = self._delegate.load_raw_config()
        full_data = dict(raw) if raw else {}
        full_data.update(config_data)

        validated_config = TradingConfig.model_validate(full_data)
        return self._vcs.commit(
            validated_config,
            author=author,
            message=message,
            ref=ref,
        )

    def validate_proposal(self, proposal: ConfigurationProposal) -> ValidationResult:
        return self._delegate.validate_proposal(proposal)

    def apply_proposal_to_vcs(
            self,
            proposal: ConfigurationProposal,
            author: str = "user",
            ref: str = "HEAD",
    ) -> Tuple[Any, List[str]]:
        return self._delegate.apply_proposal_to_vcs(proposal, author=author, ref=ref)

    def get_vcs_log(self, ref: str = "HEAD", limit: int = 50) -> List[dict]:
        try:
            commits = self._vcs.log(ref=ref, limit=limit)
            return [
                {
                    "hash": commit.hash,
                    "blob_hash": commit.blob_hash,
                    "parent_hash": commit.parent_hash,
                    "author": commit.author,
                    "message": commit.message,
                    "created_at": commit.created_at.isoformat() if commit.created_at else None,
                    "metadata": commit.metadata or {},
                }
                for commit in commits
            ]
        except (CommitNotFoundError, InvalidReferenceError):
            return []

    def checkout_vcs(self, commit_hash_or_ref: str) -> dict:
        try:
            return self._vcs.checkout(commit_hash_or_ref)
        except (CommitNotFoundError, InvalidReferenceError) as exc:
            raise exc

