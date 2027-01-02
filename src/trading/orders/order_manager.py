from __future__ import annotations

import queue
import threading
from decimal import Decimal
from queue import Queue
from typing import Any, Optional
from uuid import uuid4

from api.interfaces.asset import Asset
from api.interfaces.order import Order
from api.interfaces.trade_action import OrderStatus, TradeAction
from src.core.interfaces.database_manager import DatabaseManager
from src.core.interfaces.event_bus import EventBus
from src.core.interfaces.trading_journal import TradingJournal
from src.database.repositories.providers.postgres_order_repository import PostgresOrderRepository
from src.database.repositories.providers.postgres_trade_repository import PostgresTradeRepository
from src.events.runtime_events import RuntimeErrorCapturedEvent
from src.exchange.managers.rest_manager import RestManager
from src.exchange.managers.websocket_manager import WebSocketManager
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.trading.events import (
    OrderCancelledEvent,
    OrderFilledEvent,
    OrderRejectedEvent,
    PositionChangedEvent,
    TradeClosedEvent,
)
from src.trading.helpers.request_helper import ExchangeRequestError
from src.trading.session.session_manager import SessionManager


# pylint: disable=too-many-instance-attributes
class OrderManager(ApplicationLoggingMixin):
    OPEN_STATUSES = {
        OrderStatus.PENDING,
        OrderStatus.PROCESSING,
    }

    def __init__(
            self,
            database_manager: DatabaseManager,
            trading_journal: TradingJournal,
            rest_manager: RestManager,
            websocket_manager: WebSocketManager,
            session_manager: SessionManager,
            event_bus: EventBus,
            synchronous_execution: bool = False,
    ):
        self._database_manager = database_manager
        self._rest_manager = rest_manager
        self._websocket_manager = websocket_manager
        self._session_manager = session_manager
        self._event_bus = event_bus
        self._order_queue = Queue()
        self._intent_lock = threading.Lock()
        self._in_flight_orders: dict[str, tuple[str, TradeAction]] = {}
        self._trading_journal = trading_journal
        self._assets = []
        self._synchronous_execution = synchronous_execution
        self._stop_event = threading.Event()
        self._execute_thread: Optional[threading.Thread] = None
        if not self._synchronous_execution:
            self._execute_thread = threading.Thread(target=self.process_order_queue, daemon=True)
            self._execute_thread.start()

    def place_order(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            exchange: str,
            uuid: str,
            ticker_symbol: str,
            quantity: str,
            price: Decimal,
            trade_action: TradeAction,
            created_time: Optional[float] = None,
            metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        self._rest_manager.place_order(
            exchange,
            uuid,
            ticker_symbol,
            quantity,
            price,
            trade_action,
            created_time=created_time,
            metadata=metadata,
        )

    def get_order(self, exchange: str, uuid: str) -> Order:
        return self._rest_manager.get_order(exchange, uuid)

    def process_order_queue(self):
        self.app_logger.info("Order processing thread started")
        while not self._stop_event.is_set():
            try:
                order = self._order_queue.get(timeout=0.1)
                self.app_logger.debug(f"Order queue processing: {order}")
                try:
                    self.execute_order(order)
                    self.app_logger.info(f"Order executed: {order.uuid}")
                except RuntimeError as exc:
                    self.app_logger.error(f"Executing order failed. Order={order}: {exc}", exc_info=True)
            except queue.Empty:
                pass
        self.app_logger.info("Order processing thread exiting")

    def stop(self) -> None:
        self._stop_order_executions()

    def _stop_order_executions(self):
        self.app_logger.info("Stopping order executions...")
        self._stop_event.set()
        if self._execute_thread and self._execute_thread.is_alive():
            self._execute_thread.join(timeout=5)
            if self._execute_thread.is_alive():
                self.app_logger.warning("Order execution thread failed to terminate in time.")

    def _save_orders_to_database(self, orders: list[Order]) -> None:
        try:
            with self._database_manager.get_unit_of_work() as uow:
                for order in orders:
                    if not order.commit_hash and self._session_manager:
                        order.commit_hash = self._session_manager.get_current_commit_hash()
                    self.app_logger.debug(f"Order update received, saving to DB: {order}")
                    if order.status not in self.OPEN_STATUSES:
                        with self._intent_lock:
                            self._in_flight_orders.pop(order.uuid, None)

                    if order.status == OrderStatus.COMPLETED:
                        self._trading_journal.record_fill(order)
                        trades = self._session_manager.record_order_fill(order)
                        trade_repository = uow.get_repository(PostgresTradeRepository)
                        for trade in trades:
                            trade_repository.upsert(trade)
                        if self._event_bus:
                            for trade in trades:
                                self._event_bus.publish(TradeClosedEvent(
                                    symbol=order.ticker_symbol,
                                    trade=trade,
                                ))
                            ctx = self._session_manager.get_trading_context_by_symbol(order.ticker_symbol)
                            if ctx:
                                fill_price = (
                                    order.fill_price
                                    if (order.fill_price is not None and order.fill_price > Decimal(0))
                                    else order.price
                                )
                                self._event_bus.publish(PositionChangedEvent(
                                    symbol=order.ticker_symbol,
                                    action=order.trade_action.value,
                                    quantity=Decimal(str(order.quantity)),
                                    price=fill_price,
                                    position_qty=ctx.position_qty,
                                    realized_pnl=ctx.realized_pnl,
                                ))
                            self._event_bus.publish(OrderFilledEvent(symbol=order.ticker_symbol, order=order))
                    elif order.status == OrderStatus.CANCELLED:
                        if self._event_bus:
                            self._event_bus.publish(OrderCancelledEvent(symbol=order.ticker_symbol, order=order))
                    order_repository = uow.get_repository(PostgresOrderRepository)
                    order_repository.upsert(order)
        except Exception as e:
            self.app_logger.error(f"Failed to save orders: {e}", exc_info=True)
            raise

    def has_outstanding_intent(
            self, ticker_symbol: str, trade_action: Optional[TradeAction] = None
    ) -> bool:
        with self._intent_lock:
            for sym, action in self._in_flight_orders.values():
                if sym == ticker_symbol:
                    if trade_action is None or action == trade_action:
                        return True
        try:
            for order in self._get_non_terminal_orders():
                if order.ticker_symbol == ticker_symbol and order.status in self.OPEN_STATUSES:
                    if trade_action is None or order.trade_action == trade_action:
                        return True
        except Exception as exc:
            self.app_logger.warning(
                f"Error checking outstanding intent for {ticker_symbol}: {exc}"
            )
        return False

    def initialize(self, assets: list[Asset]):
        self._assets = assets
        self._init_websocket(assets)
        self.reconcile_pending_orders()

    def _init_websocket(self, assets: list[Asset]):
        for asset in assets:
            self._websocket_manager.subscribe_order_update(
                exchange=asset.exchange.value,
                instrument_name=asset.ticker_symbol,
                callback=self._save_orders_to_database
            )

    def get_open_orders(self, exchange: str, ticker_symbol: str = None) -> list[Order]:
        open_orders: list[Order] = []
        try:
            exchange_open_orders = self._rest_manager.get_open_orders(exchange, ticker_symbol)
            if exchange_open_orders:
                open_orders.extend(exchange_open_orders)
        except (RuntimeError, RuntimeWarning) as exc:
            self.app_logger.warning(f"Unable to fetch open orders from {exchange}: {exc}")
        except Exception as exc:
            self.app_logger.error(f"Unexpected error fetching open orders from {exchange}: {exc}", exc_info=True)
            raise RuntimeError("Unable to fetch open orders:", exchange) from exc
        return open_orders

    def reconcile_pending_orders(self):
        try:
            non_terminal_orders = self._get_non_terminal_orders()
        except Exception as exc:
            self.app_logger.warning(f"Unable to load non-terminal orders for reconciliation: {exc}")
            return

        registered_providers = set(self._rest_manager.get_registered_services())
        for order in non_terminal_orders:
            if order.provider_name not in registered_providers:
                continue

            try:
                exchange_order = self.get_order(order.provider_name, order.uuid)
            except Exception as exc:
                self.app_logger.warning(
                    f"Unable to reconcile order {order.uuid} on {order.provider_name}: {exc}"
                )
                continue

            if exchange_order is None or exchange_order.status is None:
                self._mark_reconciliation_required(order)
                continue

            order.status = exchange_order.status
            order.fill_price = exchange_order.fill_price
            order.fees = exchange_order.fees
            order.executed_time = exchange_order.executed_time

            try:
                self._save_orders_to_database([order])
            except Exception as exc:
                self.app_logger.warning(
                    f"Failed to persist reconciled order {order.uuid}: {exc}"
                )

    def _mark_reconciliation_required(self, order: Order) -> None:
        order.status = OrderStatus.RECONCILIATION_REQUIRED
        try:
            self._save_orders_to_database([order])
        except Exception as exc:
            self.app_logger.warning(
                f"Failed to mark order {order.uuid} as reconciliation-required: {exc}"
            )

    # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    def open_order(
            self, ticker_symbol: str, provider_name: str, quantity: str,
            price: Decimal, trade_action: TradeAction,
            timestamp: float, commit_hash: Optional[str] = None, uuid: str = None,
            winning_strategy: Optional[str] = None,
            strategy_votes: Optional[dict[str, str]] = None,
            strategy_attributions: Optional[dict[str, float]] = None,
            decision_id: Optional[str] = None,
            regime: Optional[str] = None,
    ):
        resolved_commit_hash = (
                commit_hash
                or (self._session_manager.get_current_commit_hash() if self._session_manager else None)
        )
        order = Order(
            uuid=uuid or str(uuid4()),
            price=price,
            quantity=quantity,
            provider_name=provider_name,
            trade_action=trade_action,
            ticker_symbol=ticker_symbol,
            created_time=timestamp,
            commit_hash=resolved_commit_hash,
            winning_strategy=winning_strategy,
            strategy_votes=strategy_votes,
            strategy_attributions=strategy_attributions,
            decision_id=decision_id,
            regime=regime,
        )
        with self._intent_lock:
            self._in_flight_orders[order.uuid] = (order.ticker_symbol, order.trade_action)

        if self._synchronous_execution:
            self.execute_order(order)
        else:
            self._order_queue.put(order)
        return order

    def execute_order(self, order: Order):
        try:
            if not order.commit_hash and self._session_manager:
                order.commit_hash = self._session_manager.get_current_commit_hash()
            metadata = {
                "commit_hash": order.commit_hash or "HEAD",
                "winning_strategy": order.winning_strategy,
                "strategy_votes": order.strategy_votes,
                "strategy_attributions": order.strategy_attributions,
                "regime": order.regime,
            }
            self.place_order(
                order.provider_name,
                order.uuid,
                order.ticker_symbol,
                order.quantity,
                order.price,
                order.trade_action,
                order.created_time,
                metadata=metadata,
            )
            with self._database_manager.get_unit_of_work() as uow:
                order_repository = uow.get_repository(PostgresOrderRepository)
                order_repository.upsert(order)
        except Exception as exc:
            order.status = OrderStatus.REJECTED
            order.rejection_reason = self._extract_rejection_reason(exc)
            with self._intent_lock:
                self._in_flight_orders.pop(order.uuid, None)
            try:
                with self._database_manager.get_unit_of_work() as uow:
                    order_repository = uow.get_repository(PostgresOrderRepository)
                    order_repository.upsert(order)
            except Exception as save_exc:  # pylint: disable=broad-except
                self.app_logger.warning(
                    f"Unable to persist rejected order {order.uuid}: {save_exc}"
                )
            try:
                self._publish_rejection_events(order, exc)
            except Exception as publish_exc:  # pylint: disable=broad-except
                self.app_logger.warning(
                    f"Unable to publish rejection events for order {order.uuid}: {publish_exc}"
                )
            raise RuntimeError("Error executing and/or saving order:", order) from exc

    def _publish_rejection_events(self, order: Order, exc: Exception) -> None:
        if not self._event_bus:
            return
        self._event_bus.publish(OrderRejectedEvent(
            symbol=order.ticker_symbol,
            order=order,
            reason=order.rejection_reason or str(exc),
        ))
        from src.agent.runtime_debug.error_extractor import ErrorExtractor  # pylint: disable=import-outside-toplevel
        runtime_err = ErrorExtractor.extract_runtime_error_from_order_exception(exc, order=order)
        self._event_bus.publish(RuntimeErrorCapturedEvent(
            event_payload=runtime_err.to_dict(),
        ))

    @staticmethod
    def _extract_rejection_reason(exc: Exception) -> str:
        current: Optional[BaseException] = exc
        while current is not None:
            if isinstance(current, ExchangeRequestError):
                if isinstance(current.response_body, dict):
                    message = current.response_body.get("message")
                    code = current.response_body.get("code")
                    if message and code is not None:
                        return f"{message} (code {code})"
                    if message:
                        return str(message)
                return str(current)[:500]
            current = current.__cause__ or current.__context__
        return str(exc)[:500]

    def _cancel_order(self, open_order: Order) -> None:
        try:
            self._rest_manager.cancel_order(open_order.provider_name, open_order.uuid)
            open_order.status = OrderStatus.CANCELLED
            self._save_orders_to_database([open_order])
        except Exception as exc:
            raise RuntimeError("Unable to cancel order:", open_order) from exc

    def _get_non_terminal_orders(self) -> list[Order]:
        with self._database_manager.get_unit_of_work() as uow:
            order_repository = uow.get_repository(PostgresOrderRepository)
            return order_repository.get_non_terminal()

    def _cancel_open_orders(self):
        try:
            open_orders = [
                order for order in self._get_non_terminal_orders()
                if order.status in self.OPEN_STATUSES
            ]
        except Exception as exc:
            self.app_logger.warning(f"Unable to load open orders for cancellation: {exc}")
            return

        for order in open_orders:
            try:
                self._cancel_order(order)
            except Exception as exc:
                self.app_logger.warning(
                    f"Unable to cancel order {order.uuid} on {order.provider_name}: {exc}"
                )

    def shutdown(self):
        self._stop_order_executions()
        self.reconcile_pending_orders()
        self._cancel_open_orders()
        with self._intent_lock:
            self._in_flight_orders.clear()
        for asset in self._assets:
            self._websocket_manager.unsubscribe_order_update(
                exchange=asset.exchange.value,
                instrument_name=asset.ticker_symbol
            )
