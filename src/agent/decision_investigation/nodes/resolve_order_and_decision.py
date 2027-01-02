from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy.exc import SQLAlchemyError

from api.interfaces.order import Order
from api.interfaces.trade_action import OrderStatus
from src.agent.decision_investigation.state import DecisionInvestigationState
from src.agent.router.models import AgentReferences
from src.agent.router.nodes.extract_references import ExtractReferencesNode
from src.agent.runtime_debug.models import RuntimeErrorEvent
from src.core.interfaces.database_manager import DatabaseManager
from src.database.repositories.providers.postgres_order_repository import (
    PostgresOrderRepository,
)
from src.database.repositories.providers.postgres_runtime_incident_repository import (
    PostgresRuntimeIncidentRepository,
)
from src.database.repositories.providers.postgres_trading_decision_repository import (
    PostgresTradingDecisionRepository,
)
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.trading.decision.trading_decision import TradingDecision

_ERROR_WINDOW_MINUTES = 5
_MAX_ORDER_ERRORS = 10


class ResolveOrderAndDecisionNode(ApplicationLoggingMixin):
    """Loads persisted order, trading decision, and linked runtime errors."""

    def __init__(self, db_manager: Optional[DatabaseManager] = None):
        self._db_manager = db_manager

    def __call__(self, state: DecisionInvestigationState) -> dict[str, Any]:
        if self._db_manager is None:
            return {}

        refs = self._resolve_references(state)
        if not refs.order_id and not refs.decision_id:
            return {}

        order: Optional[Order] = None
        trading_decision: Optional[TradingDecision] = None
        runtime_errors: list[RuntimeErrorEvent] = []
        anchor_timestamp: Optional[datetime] = None

        try:
            with self._db_manager.get_unit_of_work() as uow:
                decision_repo = uow.get_repository(PostgresTradingDecisionRepository)
                order_repo = uow.get_repository(PostgresOrderRepository)
                incident_repo = uow.get_repository(PostgresRuntimeIncidentRepository)

                trading_decision = self._load_decision(decision_repo, refs)
                target_order_id = refs.order_id or (
                    trading_decision.resulting_order_id if trading_decision else None
                )
                order = self._load_order(order_repo, target_order_id)
                anchor_timestamp = self._resolve_anchor(order, trading_decision)
                runtime_errors = self._load_runtime_errors(
                    incident_repo=incident_repo,
                    order_id=target_order_id,
                    order=order,
                    anchor_timestamp=anchor_timestamp,
                )
                if anchor_timestamp is None and runtime_errors:
                    anchor_timestamp = self._ensure_utc(runtime_errors[0].timestamp)
        except (RuntimeError, ValueError, TypeError, OSError, SQLAlchemyError) as exc:
            self.app_logger.warning(
                "Failed to resolve order/decision evidence (order_id=%s, decision_id=%s): %s",
                refs.order_id,
                refs.decision_id,
                exc,
            )

        return {
            "order": order,
            "trading_decision": trading_decision,
            "runtime_errors": runtime_errors,
            "anchor_timestamp": anchor_timestamp,
        }

    @staticmethod
    def _resolve_references(state: DecisionInvestigationState) -> AgentReferences:
        request = state.get("request")
        base_refs = (
            (request.references if request and request.references else None)
            or state.get("references")
            or AgentReferences()
        )
        if base_refs.order_id and base_refs.decision_id:
            return base_refs

        extracted = ExtractReferencesNode.extract(state.get("user_prompt", ""))
        return base_refs.model_copy(
            update={
                "order_id": base_refs.order_id or extracted.order_id,
                "decision_id": base_refs.decision_id or extracted.decision_id,
            }
        )

    @staticmethod
    def _load_decision(
        decision_repo: PostgresTradingDecisionRepository,
        refs: AgentReferences,
    ) -> Optional[TradingDecision]:
        candidate: Any = None
        if refs.decision_id:
            candidate = decision_repo.get(refs.decision_id)
        if not isinstance(candidate, TradingDecision) and refs.order_id:
            candidate = decision_repo.get_by_order_id(refs.order_id)
        return candidate if isinstance(candidate, TradingDecision) else None

    @staticmethod
    def _load_order(
        order_repo: PostgresOrderRepository,
        order_id: Optional[str],
    ) -> Optional[Order]:
        if not order_id:
            return None
        candidate = order_repo.get(order_id)
        return candidate if isinstance(candidate, Order) else None

    @staticmethod
    def _resolve_anchor(
        order: Optional[Order],
        trading_decision: Optional[TradingDecision],
    ) -> Optional[datetime]:
        if order is not None and order.created_time is not None:
            return datetime.fromtimestamp(float(order.created_time), tz=timezone.utc)
        if trading_decision is not None and trading_decision.timestamp is not None:
            return datetime.fromtimestamp(float(trading_decision.timestamp), tz=timezone.utc)
        return None

    @classmethod
    def _load_runtime_errors(
        cls,
        incident_repo: PostgresRuntimeIncidentRepository,
        order_id: Optional[str],
        order: Optional[Order],
        anchor_timestamp: Optional[datetime],
    ) -> list[RuntimeErrorEvent]:
        if order_id:
            direct = incident_repo.get_error_events_by_order_id(
                order_id=order_id,
                limit=_MAX_ORDER_ERRORS,
            )
            valid_direct = [e for e in direct if isinstance(e, RuntimeErrorEvent)]
            if valid_direct:
                return valid_direct

        if (
            order is not None
            and order.status == OrderStatus.REJECTED
            and anchor_timestamp is not None
        ):
            recent = incident_repo.get_recent_error_events(
                asset=order.ticker_symbol,
                exchange=order.provider_name,
                limit=_MAX_ORDER_ERRORS,
            )
            window = timedelta(minutes=_ERROR_WINDOW_MINUTES)
            return [
                e
                for e in recent
                if isinstance(e, RuntimeErrorEvent)
                and abs(cls._ensure_utc(e.timestamp) - anchor_timestamp) <= window
            ]

        return []

    @staticmethod
    def _ensure_utc(ts: datetime) -> datetime:
        if ts.tzinfo is None:
            return ts.replace(tzinfo=timezone.utc)
        return ts.astimezone(timezone.utc)
