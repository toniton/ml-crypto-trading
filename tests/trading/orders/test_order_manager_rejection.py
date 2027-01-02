# pylint: disable=protected-access
from decimal import Decimal
import threading
from unittest.mock import MagicMock
import pytest

from api.interfaces.order import Order
from api.interfaces.trade_action import OrderStatus, TradeAction
from src.core.interfaces.database_manager import DatabaseManager
from src.core.interfaces.trading_journal import TradingJournal
from src.database.repositories.mappers.order_db_vs_entity_mapper import OrderDBVSEntityMapper
from src.database.repositories.providers.postgres_order_repository import PostgresOrderRepository
from src.events.message_event_bus import CallbackSubscription, MessageEventBus
from src.trading.decision.decision_manager import DecisionManager
from src.trading.decision.trading_decision import (
    ConsensusSnapshot,
    DecisionStatus,
    MarketSnapshot,
    PortfolioSnapshot,
    RegimeSnapshot,
    RiskEvaluation,
    SizingSnapshot,
    TradingDecision,
)
from src.trading.events.domain_events import OrderRejectedEvent
from src.trading.helpers.request_helper import ExchangeRequestError
from src.trading.orders.order_manager import OrderManager


def test_synchronous_execution_does_not_spawn_thread():
    mock_db = MagicMock(spec=DatabaseManager)
    mock_journal = MagicMock(spec=TradingJournal)
    mock_rest = MagicMock()
    mock_ws = MagicMock()
    mock_session = MagicMock()
    mock_bus = MagicMock()

    manager = OrderManager(
        database_manager=mock_db,
        trading_journal=mock_journal,
        rest_manager=mock_rest,
        websocket_manager=mock_ws,
        session_manager=mock_session,
        event_bus=mock_bus,
        synchronous_execution=True,
    )

    assert manager._execute_thread is None


def test_execute_order_marks_status_rejected_on_failure():
    mock_db = MagicMock(spec=DatabaseManager)
    mock_uow = MagicMock()
    mock_repo = MagicMock(spec=PostgresOrderRepository)
    mock_uow.get_repository.return_value = mock_repo
    mock_db.get_unit_of_work.return_value.__enter__.return_value = mock_uow

    mock_journal = MagicMock(spec=TradingJournal)
    mock_rest = MagicMock()
    mock_rest.place_order.side_effect = RuntimeError("INSUFFICIENT_AVAILABLE_BALANCE")
    mock_ws = MagicMock()
    mock_session = MagicMock()
    mock_bus = MagicMock()

    manager = OrderManager(
        database_manager=mock_db,
        trading_journal=mock_journal,
        rest_manager=mock_rest,
        websocket_manager=mock_ws,
        session_manager=mock_session,
        event_bus=mock_bus,
        synchronous_execution=True,
    )

    order = Order(
        uuid="test-uuid-fail",
        provider_name="CRYPTO_DOT_COM",
        ticker_symbol="CRO_USD",
        price=Decimal("0.059"),
        quantity="19",
        trade_action=TradeAction.SELL,
        created_time=1000.0,
        commit_hash="c8a56f7",
        status=OrderStatus.PENDING,
    )

    with pytest.raises(RuntimeError):
        manager.execute_order(order)

    assert order.status == OrderStatus.REJECTED


def test_execute_order_persists_exchange_rejection_reason_and_mapper_round_trips():
    mock_db = MagicMock(spec=DatabaseManager)
    mock_uow = MagicMock()
    mock_repo = MagicMock(spec=PostgresOrderRepository)
    mock_uow.get_repository.return_value = mock_repo
    mock_db.get_unit_of_work.return_value.__enter__.return_value = mock_uow

    exchange_err = ExchangeRequestError(
        "HTTP error",
        http_status=500,
        response_body={"code": 415, "message": "BELOW_MIN_ORDER_SIZE"},
    )
    mock_rest = MagicMock()
    mock_rest.place_order.side_effect = exchange_err

    manager = OrderManager(
        database_manager=mock_db,
        trading_journal=MagicMock(spec=TradingJournal),
        rest_manager=mock_rest,
        websocket_manager=MagicMock(),
        session_manager=MagicMock(),
        event_bus=MagicMock(),
        synchronous_execution=True,
    )

    order = Order(
        uuid="c952daf7-67f0-4b35-8327-beb8c2924a19",
        provider_name="CRYPTO_DOT_COM",
        ticker_symbol="CRO_USD",
        price=Decimal("0.031050"),
        quantity="32",
        trade_action=TradeAction.BUY,
        created_time=1798777879.658,
        commit_hash="e2e628b3",
        status=OrderStatus.PENDING,
        decision_id="dec_76912c17484647bf80f666c5d0eaa42c",
    )

    with pytest.raises(RuntimeError):
        manager.execute_order(order)

    assert order.status == OrderStatus.REJECTED
    assert order.rejection_reason == "BELOW_MIN_ORDER_SIZE (code 415)"
    mock_repo.upsert.assert_called_once_with(order)

    dao = OrderDBVSEntityMapper.map_to_db(order)
    restored = OrderDBVSEntityMapper.map_to_entity(dao)
    assert restored.rejection_reason == "BELOW_MIN_ORDER_SIZE (code 415)"


def _make_decision(decision_id: str, order_id: str) -> TradingDecision:
    return TradingDecision(
        decision_id=decision_id,
        ticker_symbol="CRO_USD",
        exchange="CRYPTO_DOT_COM",
        trade_action=TradeAction.BUY,
        status=DecisionStatus.EXECUTED,
        resulting_order_id=order_id,
        market_snapshot=MarketSnapshot(close_price=Decimal("0.031050")),
        regime_snapshot=RegimeSnapshot(regime="LOW_VOLATILITY", volatility=0.0, trend_strength=0.0, spread=0.0),
        consensus_snapshot=ConsensusSnapshot(
            action=TradeAction.BUY,
            votes={"BreakoutBuy": True},
            weights={"BreakoutBuy": 1.0},
            factor=1.0,
            quorum=True,
            quorum_margin=0.1,
            vote_ratio=1.0,
        ),
        sizing_snapshot=SizingSnapshot(min_quantity=Decimal("32"), final_quantity=Decimal("32")),
        portfolio_snapshot=PortfolioSnapshot(),
        risk_evaluation=RiskEvaluation(passed=True),
    )


def test_decision_manager_reconciles_decision_on_order_rejected_event():
    event_bus = MessageEventBus()
    decision_repo = MagicMock()
    decision = _make_decision("dec_1", "ord_1")
    decision_repo.get.return_value = decision

    DecisionManager(repository=decision_repo, event_bus=event_bus)

    rejected_order = Order(
        uuid="ord_1",
        provider_name="CRYPTO_DOT_COM",
        ticker_symbol="CRO_USD",
        price=Decimal("0.031050"),
        quantity="32",
        trade_action=TradeAction.BUY,
        created_time=1000.0,
        status=OrderStatus.REJECTED,
        decision_id="dec_1",
        rejection_reason="BELOW_MIN_ORDER_SIZE (code 415)",
    )
    event_bus.publish(OrderRejectedEvent(symbol="CRO_USD", order=rejected_order))

    assert decision.status == DecisionStatus.REJECTED
    assert decision.rejection_reason == "EXCHANGE_REJECTED: BELOW_MIN_ORDER_SIZE (code 415)"
    decision_repo.save.assert_called_once_with(decision)


def test_decision_manager_falls_back_to_order_id_lookup_on_rejection():
    event_bus = MessageEventBus()
    decision_repo = MagicMock()
    decision = _make_decision("dec_2", "ord_2")
    decision_repo.get.return_value = None
    decision_repo.get_by_order_id.return_value = decision

    DecisionManager(repository=decision_repo, event_bus=event_bus)

    rejected_order = Order(
        uuid="ord_2",
        provider_name="CRYPTO_DOT_COM",
        ticker_symbol="CRO_USD",
        price=Decimal("0.031050"),
        quantity="32",
        trade_action=TradeAction.BUY,
        created_time=1000.0,
        status=OrderStatus.REJECTED,
    )
    event_bus.publish(
        OrderRejectedEvent(
            symbol="CRO_USD",
            order=rejected_order,
            reason="BELOW_MIN_ORDER_SIZE (code 415)",
        )
    )

    assert decision.status == DecisionStatus.REJECTED
    assert decision.rejection_reason == "EXCHANGE_REJECTED: BELOW_MIN_ORDER_SIZE (code 415)"
    decision_repo.get_by_order_id.assert_called_once_with("ord_2")


def test_synchronous_open_order_failure_publishes_rejection_and_reconciles_decision():
    mock_db = MagicMock(spec=DatabaseManager)
    mock_uow = MagicMock()
    mock_repo = MagicMock(spec=PostgresOrderRepository)
    mock_uow.get_repository.return_value = mock_repo
    mock_db.get_unit_of_work.return_value.__enter__.return_value = mock_uow

    event_bus = MessageEventBus()
    received: list[OrderRejectedEvent] = []
    event_bus.subscribe(OrderRejectedEvent.__name__, CallbackSubscription(received.append))

    decision = _make_decision("dec_sync", "ord_sync")
    decision_repo = MagicMock()
    decision_repo.get.return_value = decision
    DecisionManager(repository=decision_repo, event_bus=event_bus)

    mock_rest = MagicMock()
    mock_rest.place_order.side_effect = ExchangeRequestError(
        "HTTP error",
        http_status=500,
        response_body={"code": 415, "message": "BELOW_MIN_ORDER_SIZE"},
    )
    manager = OrderManager(
        database_manager=mock_db,
        trading_journal=MagicMock(spec=TradingJournal),
        rest_manager=mock_rest,
        websocket_manager=MagicMock(),
        session_manager=MagicMock(),
        event_bus=event_bus,
        synchronous_execution=True,
    )

    with pytest.raises(RuntimeError):
        manager.open_order(
            ticker_symbol="CRO_USD",
            provider_name="CRYPTO_DOT_COM",
            quantity="32",
            price=Decimal("0.031050"),
            trade_action=TradeAction.BUY,
            timestamp=1000.0,
            commit_hash="e2e628b3",
            uuid="ord_sync",
            decision_id="dec_sync",
        )

    assert len(received) == 1
    assert received[0].reason == "BELOW_MIN_ORDER_SIZE (code 415)"
    assert decision.status == DecisionStatus.REJECTED
    assert decision.rejection_reason == "EXCHANGE_REJECTED: BELOW_MIN_ORDER_SIZE (code 415)"
    assert manager.has_outstanding_intent("CRO_USD", TradeAction.BUY) is False


def test_queued_execution_failure_publishes_rejection_event_once():
    mock_db = MagicMock(spec=DatabaseManager)
    mock_uow = MagicMock()
    mock_repo = MagicMock(spec=PostgresOrderRepository)
    mock_uow.get_repository.return_value = mock_repo
    mock_db.get_unit_of_work.return_value.__enter__.return_value = mock_uow

    event_bus = MessageEventBus()
    received: list[OrderRejectedEvent] = []

    mock_rest = MagicMock()
    mock_rest.place_order.side_effect = ExchangeRequestError(
        "HTTP error",
        http_status=500,
        response_body={"code": 415, "message": "BELOW_MIN_ORDER_SIZE"},
    )
    manager = OrderManager(
        database_manager=mock_db,
        trading_journal=MagicMock(spec=TradingJournal),
        rest_manager=mock_rest,
        websocket_manager=MagicMock(),
        session_manager=MagicMock(),
        event_bus=event_bus,
        synchronous_execution=False,
    )

    event_received = threading.Event()

    def _capture(event: OrderRejectedEvent) -> None:
        received.append(event)
        event_received.set()

    event_bus.subscribe(OrderRejectedEvent.__name__, CallbackSubscription(_capture))
    manager.open_order(
        ticker_symbol="CRO_USD",
        provider_name="CRYPTO_DOT_COM",
        quantity="32",
        price=Decimal("0.031050"),
        trade_action=TradeAction.BUY,
        timestamp=1000.0,
        commit_hash="e2e628b3",
        uuid="ord_queued",
        decision_id="dec_queued",
    )
    assert event_received.wait(timeout=5.0)
    manager.stop()

    assert len(received) == 1
    assert manager.has_outstanding_intent("CRO_USD", TradeAction.BUY) is False
