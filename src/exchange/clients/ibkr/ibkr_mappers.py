from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import logging
import math
import time
from typing import Any, ClassVar, Optional

from api.interfaces.account_balance import AccountBalance
from api.interfaces.candle import Candle
from api.interfaces.instrument_metadata import InstrumentMetadata
from api.interfaces.market_data import MarketData
from api.interfaces.order import Order
from api.interfaces.trade_action import OrderStatus, TradeAction
from src.core.interfaces.mapper import Mapper
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum

logger = logging.getLogger(__name__)

_UNSET_SENTINEL_THRESHOLD = 1e300


class IBKRNumberHelper:
    """Safe numeric conversion helpers guarding IBKR NaN and UNSET_DOUBLE sentinels."""

    @staticmethod
    def to_decimal(value: Any, default: Optional[Decimal] = None) -> Optional[Decimal]:
        """Convert a numeric value to Decimal, returning default for NaN/UNSET."""
        if value is None or isinstance(value, bool):
            return default
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return default
        if not math.isfinite(numeric) or abs(numeric) >= _UNSET_SENTINEL_THRESHOLD:
            return default
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return default

    @staticmethod
    def precision_from_step(step: Decimal) -> int:
        """Derive decimal places from a positive tick or lot step increment."""
        if step <= Decimal("0"):
            return 0
        normalized = step.normalize()
        exponent = normalized.as_tuple().exponent
        if isinstance(exponent, int) and exponent < 0:
            return abs(exponent)
        return 0


class IBKRMarketDataMapper(Mapper[Any, MarketData]):
    """Maps an IBKR Ticker snapshot/stream object into MCT MarketData."""

    def map(self, source: Any) -> MarketData:
        if source is None:
            raise ValueError("IBKR ticker payload cannot be None.")

        bid = IBKRNumberHelper.to_decimal(source.bid)
        ask = IBKRNumberHelper.to_decimal(source.ask)
        last = IBKRNumberHelper.to_decimal(source.last)
        close = IBKRNumberHelper.to_decimal(source.close)
        high = IBKRNumberHelper.to_decimal(source.high)
        low = IBKRNumberHelper.to_decimal(source.low)
        volume = IBKRNumberHelper.to_decimal(source.volume, Decimal("0")) or Decimal("0")

        if bid is not None and bid <= Decimal("0"):
            bid = None
        if ask is not None and ask <= Decimal("0"):
            ask = None

        close_price = self._resolve_price(last, close, bid, ask, source)
        high_price = high if (high is not None and high > Decimal("0")) else close_price
        low_price = low if (low is not None and low > Decimal("0")) else close_price

        raw_time = source.time
        if isinstance(raw_time, datetime):
            dt = (
                raw_time.replace(tzinfo=timezone.utc)
                if raw_time.tzinfo is None
                else raw_time.astimezone(timezone.utc)
            )
            ts = dt.timestamp()
        else:
            ts = time.time()

        return MarketData(
            volume=max(Decimal("0"), volume),
            high_price=high_price,
            low_price=low_price,
            close_price=close_price,
            timestamp=ts,
            bid_price=bid,
            ask_price=ask,
        )

    @staticmethod
    def _resolve_price(
            last: Optional[Decimal],
            close: Optional[Decimal],
            bid: Optional[Decimal],
            ask: Optional[Decimal],
            ticker: Any,
    ) -> Decimal:
        if last is not None and last > Decimal("0"):
            return last
        if close is not None and close > Decimal("0"):
            return close
        if bid is not None and ask is not None:
            return (bid + ask) / Decimal("2")
        if bid is not None:
            return bid
        if ask is not None:
            return ask
        try:
            fallback = IBKRNumberHelper.to_decimal(ticker.marketPrice())
            if fallback is not None and fallback > Decimal("0"):
                return fallback
        except Exception as exc:  # pylint: disable=broad-except
            logger.debug("IBKR ticker.marketPrice() unavailable: %s", exc)
        return Decimal("0")


class IBKRCandleMapper(Mapper[list[Any], list[Candle]]):
    """Maps a list of IBKR BarData objects into MCT Candle instances."""

    def map(self, source: list[Any]) -> list[Candle]:
        candles: list[Candle] = []
        for candle_bar in source or []:
            open_p = IBKRNumberHelper.to_decimal(candle_bar.open, Decimal("0")) or Decimal("0")
            high_p = IBKRNumberHelper.to_decimal(candle_bar.high, Decimal("0")) or Decimal("0")
            low_p = IBKRNumberHelper.to_decimal(candle_bar.low, Decimal("0")) or Decimal("0")
            close_p = (
                IBKRNumberHelper.to_decimal(candle_bar.close, Decimal("0")) or Decimal("0")
            )
            vol = IBKRNumberHelper.to_decimal(candle_bar.volume, Decimal("0")) or Decimal("0")
            start_ts = self._bar_date_to_epoch(candle_bar.date)
            candles.append(
                Candle(
                    open=open_p,
                    low=low_p,
                    high=high_p,
                    close=close_p,
                    start_time=start_ts,
                    volume=max(Decimal("0"), vol),
                )
            )
        return candles

    @staticmethod
    def _bar_date_to_epoch(raw_date: Any) -> float:
        if isinstance(raw_date, datetime):
            dt = (
                raw_date.replace(tzinfo=timezone.utc)
                if raw_date.tzinfo is None
                else raw_date.astimezone(timezone.utc)
            )
            return dt.timestamp()
        if isinstance(raw_date, date):
            return datetime(
                raw_date.year, raw_date.month, raw_date.day, tzinfo=timezone.utc
            ).timestamp()
        if isinstance(raw_date, (int, float)):
            return float(raw_date)
        return time.time()


class IBKRAccountBalanceMapper(Mapper[dict[str, Any], list[AccountBalance]]):
    """Synthesizes long-only AccountBalance entries from IBKR cash and positions."""

    def __init__(
            self,
            use_settled_cash: bool = False,
            account_id: Optional[str] = None,
    ) -> None:
        self._use_settled_cash = use_settled_cash
        self._account_id = account_id.strip() if account_id else None

    def map(self, source: dict[str, Any]) -> list[AccountBalance]:
        target_tag = "SettledCash" if self._use_settled_cash else "AvailableFunds"
        balances: dict[str, Decimal] = {}

        for av in source.get("account_values", []):
            if self._account_id and av.account != self._account_id:
                continue
            if av.tag != target_tag:
                continue
            currency = str(av.currency or "").strip().upper()
            if not currency or currency == "BASE":
                continue
            amount = IBKRNumberHelper.to_decimal(av.value)
            if amount is None:
                continue
            balances[currency] = amount

        for pos in source.get("positions", []):
            if self._account_id and pos.account != self._account_id:
                continue
            symbol = str(pos.contract.symbol or "").strip().upper()
            if not symbol:
                continue
            raw_qty = IBKRNumberHelper.to_decimal(pos.position, Decimal("0")) or Decimal(
                "0"
            )
            if raw_qty < Decimal("0"):
                logger.warning(
                    "Short position %s (%s) detected on IBKR account; "
                    "clamping to 0 for long-only mode.",
                    symbol,
                    raw_qty,
                )
                qty = Decimal("0")
            else:
                qty = raw_qty
            balances[symbol] = balances.get(symbol, Decimal("0")) + qty

        return [
            AccountBalance(currency=currency, available_balance=amount)
            for currency, amount in sorted(balances.items())
        ]


class IBKROrderMapper(Mapper[Any, Order]):
    """Maps an IBKR Trade (Order + OrderStatus + Fills) into an MCT Order."""

    _STATUS_MAP: ClassVar[dict[str, OrderStatus]] = {
        "pendingsubmit": OrderStatus.PENDING,
        "presubmitted": OrderStatus.PENDING,
        "apipending": OrderStatus.PENDING,
        "submitted": OrderStatus.PROCESSING,
        "filled": OrderStatus.COMPLETED,
        "pendingcancel": OrderStatus.CANCELLED,
        "cancelled": OrderStatus.CANCELLED,
        "apicancelled": OrderStatus.CANCELLED,
        "inactive": OrderStatus.REJECTED,
    }

    def __init__(
            self,
            provider_name: str = ExchangeProvidersEnum.INTERACTIVE_BROKERS.value,
    ) -> None:
        self._provider_name = provider_name

    def map(self, source: Any) -> Order:
        ib_order = source.order
        ib_status = source.orderStatus
        contract = source.contract
        fills = source.fills or []

        order_ref = str(ib_order.orderRef or "").strip()
        fallback_id = str(ib_order.permId or ib_order.orderId)
        order_uuid = order_ref or fallback_id

        symbol = str(contract.symbol or "").strip().upper()
        currency = str(contract.currency or "USD").strip().upper()
        ticker_symbol = f"{symbol}_{currency}" if symbol else currency

        action_str = str(ib_order.action or "BUY").strip().upper()
        trade_action = TradeAction.SELL if action_str == "SELL" else TradeAction.BUY

        raw_price = IBKRNumberHelper.to_decimal(ib_order.lmtPrice, Decimal("0"))
        price = raw_price if raw_price is not None else Decimal("0")
        raw_qty = IBKRNumberHelper.to_decimal(ib_order.totalQuantity, Decimal("0"))
        qty_dec = raw_qty if raw_qty is not None else Decimal("0")

        status_key = str(ib_status.status or "").strip().lower()
        status = self._STATUS_MAP.get(status_key, OrderStatus.UNKNOWN)

        avg_fill = IBKRNumberHelper.to_decimal(ib_status.avgFillPrice)
        fill_price = (
            avg_fill if (avg_fill is not None and avg_fill > Decimal("0")) else None
        )

        total_commission = self._sum_commissions(fills)
        executed_time = self._resolve_executed_time(fills, status)
        created_time = time.time()
        if source.log:
            first_time = source.log[0].time
            if isinstance(first_time, datetime):
                created_time = first_time.timestamp()

        return Order(
            uuid=order_uuid,
            provider_name=self._provider_name,
            ticker_symbol=ticker_symbol,
            price=price,
            quantity=format(qty_dec, "f"),
            trade_action=trade_action,
            created_time=created_time,
            executed_time=executed_time,
            status=status,
            fees=total_commission,
            fill_price=fill_price,
        )

    @staticmethod
    def _sum_commissions(fills: list[Any]) -> Optional[Decimal]:
        total = Decimal("0")
        found = False
        for fill in fills:
            report = fill.commissionReport
            if report is None:
                continue
            comm = IBKRNumberHelper.to_decimal(report.commission)
            if comm is not None and comm >= Decimal("0"):
                total += comm
                found = True
        return total if found else None

    @staticmethod
    def _resolve_executed_time(
            fills: list[Any], status: OrderStatus
    ) -> Optional[float]:
        if not fills:
            return time.time() if status == OrderStatus.COMPLETED else None
        latest_ts: Optional[float] = None
        for fill in fills:
            execution = fill.execution
            if execution is None:
                continue
            exec_time = execution.time
            if isinstance(exec_time, datetime):
                ts = (
                    exec_time.replace(tzinfo=timezone.utc)
                    if exec_time.tzinfo is None
                    else exec_time.astimezone(timezone.utc)
                ).timestamp()
                if latest_ts is None or ts > latest_ts:
                    latest_ts = ts
        return latest_ts


class IBKRInstrumentMetadataMapper(Mapper[Any, Optional[InstrumentMetadata]]):
    """Maps IBKR ContractDetails into MCT InstrumentMetadata."""

    def __init__(
            self,
            provider_name: str = ExchangeProvidersEnum.INTERACTIVE_BROKERS.value,
            allow_fractional: bool = False,
    ) -> None:
        self._provider_name = provider_name
        self._allow_fractional = allow_fractional

    def map(self, source: Any) -> Optional[InstrumentMetadata]:
        if source is None:
            return None
        contract = source.contract
        symbol = str(contract.symbol or "").strip().upper()
        currency = str(contract.currency or "USD").strip().upper()
        if not symbol:
            return None

        min_tick = IBKRNumberHelper.to_decimal(source.minTick, Decimal("0.01"))
        if min_tick is None or min_tick <= Decimal("0"):
            min_tick = Decimal("0.01")
        price_precision = IBKRNumberHelper.precision_from_step(min_tick)

        min_size = IBKRNumberHelper.to_decimal(source.minSize)
        size_inc = IBKRNumberHelper.to_decimal(source.sizeIncrement)
        if self._allow_fractional:
            default_qty = Decimal("0.01")
        else:
            default_qty = Decimal("1")

        min_qty = min_size if (min_size is not None and min_size > Decimal("0")) else default_qty
        qty_step = (
            size_inc if (size_inc is not None and size_inc > Decimal("0")) else default_qty
        )
        qty_precision = IBKRNumberHelper.precision_from_step(qty_step)

        return InstrumentMetadata(
            exchange=self._provider_name,
            symbol=f"{symbol}_{currency}",
            quantity_precision=qty_precision,
            price_precision=price_precision,
            min_quantity=min_qty,
            quantity_step=qty_step,
            min_price=min_tick,
            min_notional=None,
        )
