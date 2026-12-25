from __future__ import annotations

from datetime import date, timedelta
from typing import Optional

from pydantic import BaseModel

from api.interfaces.order import Order
from src.core.interfaces.database_manager import DatabaseManager
from src.database.repositories.providers.postgres_order_repository import (
    PostgresOrderRepository,
)
from src.server.i18n.calendar_resolver import CalendarBoundaryResolver, CalendarWindow


class OrderWeekDay(BaseModel):
    date: date
    count: int


class OrderWeekResponse(BaseModel):
    start: date
    end: date
    days: list[OrderWeekDay]


class OrderWeekService:
    def __init__(self, database_manager: DatabaseManager) -> None:
        self._database_manager = database_manager

    def for_week(
        self,
        year: int,
        month: int,
        day: int,
        tz: Optional[str] = None,
        week_start: int = CalendarBoundaryResolver.DEFAULT_WEEK_START,
    ) -> OrderWeekResponse:
        target = date(year, month, day)
        window = CalendarBoundaryResolver.week_window(
            target, tz_name=tz, week_start=week_start
        )
        orders = self._fetch_orders(window)
        all_days = self._days(window.start_date, window.end_date)
        counts = {d: 0 for d in all_days}
        for order in orders:
            order_date = CalendarBoundaryResolver.local_date(
                order.created_time, window.tz
            )
            if order_date in counts:
                counts[order_date] += 1
        days = [OrderWeekDay(date=d, count=counts[d]) for d in all_days]
        return OrderWeekResponse(
            start=window.start_date, end=window.end_date, days=days
        )

    def _fetch_orders(self, window: CalendarWindow) -> list[Order]:
        with self._database_manager.get_unit_of_work() as uow:
            repository = uow.get_repository(PostgresOrderRepository)
            return repository.get_by_date_range(window.start_utc, window.end_utc)

    @staticmethod
    def _days(start: date, end: date) -> list[date]:
        days: list[date] = []
        current = start
        while current <= end:
            days.append(current)
            current += timedelta(days=1)
        return days
