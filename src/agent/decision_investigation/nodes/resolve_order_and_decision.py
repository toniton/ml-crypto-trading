from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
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
from src.trading.decision.trading_decision import DecisionStatus, TradingDecision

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
        uncorroborated_runtime_errors: list[RuntimeErrorEvent] = []
        order_decision_mismatch: Optional[str] = None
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
                order_decision_mismatch = self._validate_order_decision_relationship(
                    order=order,
                    trading_decision=trading_decision,
                    requested_order_id=refs.order_id,
                )
                if order_decision_mismatch is not None:
                    trading_decision = None
                anchor_timestamp = self._resolve_anchor(order, trading_decision)
                runtime_errors, uncorroborated_runtime_errors = (
                    self._load_runtime_errors(
                        incident_repo=incident_repo,
                        order_id=target_order_id,
                        order=order,
                        anchor_timestamp=anchor_timestamp,
                    )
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
            "uncorroborated_runtime_errors": uncorroborated_runtime_errors,
            "order_decision_mismatch": order_decision_mismatch,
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
    def _validate_order_decision_relationship(
        order: Optional[Order],
        trading_decision: Optional[TradingDecision],
        requested_order_id: Optional[str],
    ) -> Optional[str]:
        if trading_decision is None:
            return None

        if order is not None:
            if order.decision_id is not None and order.decision_id != trading_decision.decision_id:
                return (
                    f"Supplied order '{order.uuid}' is linked to decision "
                    f"'{order.decision_id}', not supplied decision "
                    f"'{trading_decision.decision_id}'. Omitted the mismatched "
                    "decision record to avoid combining unrelated trades."
                )
            if (
                trading_decision.resulting_order_id is not None
                and trading_decision.resulting_order_id != order.uuid
            ):
                return (
                    f"Supplied decision '{trading_decision.decision_id}' produced order "
                    f"'{trading_decision.resulting_order_id}', not supplied order "
                    f"'{order.uuid}'. Omitted the mismatched decision record to avoid "
                    "combining unrelated trades."
                )
            if order.decision_id is None and trading_decision.resulting_order_id is None:
                if order.ticker_symbol != trading_decision.ticker_symbol:
                    return (
                        f"Supplied order '{order.uuid}' ({order.ticker_symbol}) and "
                        f"decision '{trading_decision.decision_id}' "
                        f"({trading_decision.ticker_symbol}) target different assets "
                        "with no linking IDs. Omitted the mismatched decision record "
                        "to avoid combining unrelated trades."
                    )
                if trading_decision.status != DecisionStatus.EXECUTED:
                    return (
                        f"Supplied decision '{trading_decision.decision_id}' has status "
                        f"'{trading_decision.status.value}' with no resulting order and "
                        f"cannot have produced order '{order.uuid}'. Omitted the "
                        "mismatched decision record to avoid combining unrelated trades."
                    )
            return None

        if (
            requested_order_id
            and trading_decision.resulting_order_id is not None
            and trading_decision.resulting_order_id != requested_order_id
        ):
            return (
                f"Supplied decision '{trading_decision.decision_id}' produced order "
                f"'{trading_decision.resulting_order_id}', not requested order "
                f"'{requested_order_id}'. Omitted the mismatched decision record to "
                "avoid combining unrelated trades."
            )
        return None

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
    ) -> tuple[list[RuntimeErrorEvent], list[RuntimeErrorEvent]]:
        if order_id:
            direct = incident_repo.get_error_events_by_order_id(
                order_id=order_id,
                limit=_MAX_ORDER_ERRORS,
            )
            valid_direct = [e for e in direct if isinstance(e, RuntimeErrorEvent)]
            if valid_direct:
                return valid_direct, []

        if (
            order is not None
            and order.status == OrderStatus.REJECTED
            and anchor_timestamp is not None
        ):
            window = timedelta(minutes=_ERROR_WINDOW_MINUTES)
            since = anchor_timestamp - window
            until = anchor_timestamp + window
            recent = incident_repo.get_recent_error_events(
                asset=order.ticker_symbol,
                exchange=order.provider_name,
                limit=_MAX_ORDER_ERRORS,
                since=since,
                until=until,
            )
            confirmed: list[RuntimeErrorEvent] = []
            uncorroborated: list[RuntimeErrorEvent] = []
            for event in recent:
                if not isinstance(event, RuntimeErrorEvent):
                    continue
                if abs(cls._ensure_utc(event.timestamp) - anchor_timestamp) > window:
                    continue
                if event.order_id:
                    if order_id and event.order_id == order_id:
                        confirmed.append(event)
                    continue
                classification = cls._correlate_unlinked_error(event=event, order=order)
                if classification == "matched":
                    confirmed.append(event)
                elif classification == "uncorroborated":
                    uncorroborated.append(event)
            return confirmed, [] if confirmed else uncorroborated

        return [], []

    @classmethod
    def _correlate_unlinked_error(
        cls,
        event: RuntimeErrorEvent,
        order: Order,
    ) -> str:
        if (
            event.commit_hash
            and order.commit_hash
            and event.commit_hash != order.commit_hash
        ):
            return "conflicting"

        meta = event.metadata or {}
        has_order_field_match = False

        if "order_quantity" in meta and meta["order_quantity"] is not None:
            if not cls._decimals_equal(meta["order_quantity"], order.quantity):
                return "conflicting"
            has_order_field_match = True

        if "order_price" in meta and meta["order_price"] is not None:
            if not cls._decimals_equal(meta["order_price"], order.price):
                return "conflicting"
            has_order_field_match = True

        if "trade_action" in meta and meta["trade_action"] is not None:
            if str(meta["trade_action"]).upper() != order.trade_action.value.upper():
                return "conflicting"

        return "matched" if has_order_field_match else "uncorroborated"

    @staticmethod
    def _decimals_equal(raw_left: Any, raw_right: Any) -> bool:
        try:
            return Decimal(str(raw_left)) == Decimal(str(raw_right))
        except InvalidOperation:
            return False

    @staticmethod
    def _ensure_utc(ts: datetime) -> datetime:
        if ts.tzinfo is None:
            return ts.replace(tzinfo=timezone.utc)
        return ts.astimezone(timezone.utc)
