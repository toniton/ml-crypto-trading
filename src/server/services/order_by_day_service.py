from __future__ import annotations

from datetime import date
from typing import Optional

from pydantic import BaseModel

from api.interfaces.order import Order
from src.core.interfaces.database_manager import DatabaseManager
from src.database.repositories.providers.postgres_order_repository import (
    PostgresOrderRepository,
)
from src.server.i18n.calendar_resolver import CalendarBoundaryResolver, CalendarWindow


class OrderDetail(BaseModel):
    uuid: str
    ticker_symbol: str
    provider_name: str
    trade_action: str
    order_type: str
    price: str
    quantity: str
    status: str
    created_time: float
    latency_ms: Optional[float] = None
    fees: Optional[float] = None
    slippage: Optional[float] = None
    decision_id: Optional[str] = None
    commit_hash: Optional[str] = None
    rejection_reason: Optional[str] = None


class OrderByDayResponse(BaseModel):
    date: date
    count: int
    orders: list[OrderDetail]


class OrderByDayService:
    def __init__(self, database_manager: DatabaseManager) -> None:
        self._database_manager = database_manager

    def for_date(
        self,
        year: int,
        month: int,
        day: int,
        tz: Optional[str] = None,
    ) -> OrderByDayResponse:
        target = date(year, month, day)
        window = CalendarBoundaryResolver.day_window(target, tz_name=tz)
        orders = self._fetch_orders(window)
        details = [self._to_detail(order) for order in orders]
        details.sort(key=lambda order: order.created_time)
        return OrderByDayResponse(date=target, count=len(details), orders=details)

    def _fetch_orders(self, window: CalendarWindow) -> list[Order]:
        with self._database_manager.get_unit_of_work() as uow:
            repository = uow.get_repository(PostgresOrderRepository)
            return repository.get_by_date_range(window.start_utc, window.end_utc)

    @staticmethod
    def _to_detail(order: Order) -> OrderDetail:
        latency_ms = None
        if order.executed_time is not None:
            latency_ms = (order.executed_time - order.created_time) * 1000
        slippage = None
        if order.fill_price is not None and order.price and order.price != 0:
            slippage = float((order.fill_price - order.price) / order.price * 100)
        return OrderDetail(
            uuid=order.uuid,
            ticker_symbol=order.ticker_symbol,
            provider_name=order.provider_name,
            trade_action=order.trade_action.value,
            order_type="LIMIT",
            price=str(order.price),
            quantity=order.quantity,
            status=order.status.value if order.status is not None else "PENDING",
            created_time=order.created_time,
            latency_ms=latency_ms,
            fees=float(order.fees) if order.fees is not None else None,
            slippage=slippage,
            decision_id=order.decision_id,
            commit_hash=order.commit_hash,
            rejection_reason=order.rejection_reason,
        )
