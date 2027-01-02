from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
import re
from typing import Any, Optional

from api.interfaces.account_balance import AccountBalance
from api.interfaces.candle import Candle
from api.interfaces.instrument_metadata import InstrumentMetadata
from api.interfaces.market_data import MarketData
from api.interfaces.order import Order
from api.interfaces.trade_action import OrderStatus, TradeAction
from src.core.interfaces.mapper import Mapper
from src.exchange.clients.alpaca.alpaca_timeframe import AlpacaSymbol
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum


class AlpacaBaseMapper:
    """Shared constants and conversion helpers for Alpaca payload mapping."""

    DEFAULT_EQUITY_MAKER_FEE_PCT = Decimal("0.00")
    DEFAULT_EQUITY_TAKER_FEE_PCT = Decimal("0.00")
    DEFAULT_CRYPTO_MAKER_FEE_PCT = Decimal("0.15")
    DEFAULT_CRYPTO_TAKER_FEE_PCT = Decimal("0.25")
    PROVIDER_NAME = ExchangeProvidersEnum.ALPACA.value

    _FRAC_SECONDS_RE = re.compile(r"(\.\d{6})\d+")

    _STATUS_MAP: dict[str, OrderStatus] = {
        "new": OrderStatus.PENDING,
        "accepted": OrderStatus.PENDING,
        "pending_new": OrderStatus.PENDING,
        "accepted_for_bidding": OrderStatus.PENDING,
        "calculated": OrderStatus.PENDING,
        "partially_filled": OrderStatus.PROCESSING,
        "pending_cancel": OrderStatus.PROCESSING,
        "pending_replace": OrderStatus.PROCESSING,
        "replaced": OrderStatus.PROCESSING,
        "filled": OrderStatus.COMPLETED,
        "canceled": OrderStatus.CANCELLED,
        "cancelled": OrderStatus.CANCELLED,
        "expired": OrderStatus.CANCELLED,
        "done_for_day": OrderStatus.CANCELLED,
        "stopped": OrderStatus.CANCELLED,
        "rejected": OrderStatus.REJECTED,
        "suspended": OrderStatus.REJECTED,
    }

    @classmethod
    def from_exchange_status(cls, status: Optional[str]) -> OrderStatus:
        """Translate an Alpaca order status string into internal OrderStatus."""
        if not status:
            return OrderStatus.UNKNOWN
        return cls._STATUS_MAP.get(status.strip().lower(), OrderStatus.UNKNOWN)

    @staticmethod
    def _to_decimal(value: Any, default: Optional[Decimal] = None) -> Optional[Decimal]:
        if value is None or value == "":
            return default
        try:
            parsed = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            return default
        return parsed if parsed.is_finite() else default

    @classmethod
    def _parse_timestamp(cls, value: Any) -> Optional[float]:
        if value is None or value == "":
            return None
        if isinstance(value, (int, float)):
            numeric = float(value)
            return numeric / 1_000.0 if numeric > 1e12 else numeric
        raw = str(value).strip()
        if not raw:
            return None
        normalized = cls._FRAC_SECONDS_RE.sub(r"\1", raw)
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(normalized).timestamp()
        except ValueError:
            return None

    @staticmethod
    def _decimal_places(step: Decimal) -> int:
        exponent = step.normalize().as_tuple().exponent
        return abs(exponent) if isinstance(exponent, int) and exponent < 0 else 0


class AlpacaMarketDataMapper(
    Mapper[dict[str, Any], Optional[MarketData]], AlpacaBaseMapper
):
    """Maps Alpaca snapshots and WebSocket trade/quote/bar frames into MarketData."""

    def __init__(self, ticker_symbol: Optional[str] = None) -> None:
        self._target_symbol = (
            AlpacaSymbol.to_canonical_symbol(ticker_symbol)
            if ticker_symbol
            else None
        )

    def map(self, source: dict[str, Any]) -> Optional[MarketData]:
        if not isinstance(source, dict):
            return None

        frame_type = source.get("T")
        if frame_type in ("t", "q", "b"):
            return self._map_ws_frame(source, str(frame_type))

        snapshot = self._unwrap_snapshot(source)
        if snapshot is None:
            return None

        return self._map_snapshot(snapshot)

    def _unwrap_snapshot(self, source: dict[str, Any]) -> Optional[dict[str, Any]]:
        snapshots = source.get("snapshots")
        if isinstance(snapshots, dict):
            if self._target_symbol is not None:
                for key, value in snapshots.items():
                    if (
                            isinstance(value, dict)
                            and AlpacaSymbol.to_canonical_symbol(str(key))
                            == self._target_symbol
                    ):
                        return value
            for value in snapshots.values():
                if isinstance(value, dict):
                    return value
            return None
        return source

    def _map_snapshot(self, snapshot: dict[str, Any]) -> Optional[MarketData]:
        latest_trade = snapshot.get("latestTrade")
        latest_quote = snapshot.get("latestQuote")
        daily_bar = snapshot.get("dailyBar")
        minute_bar = snapshot.get("minuteBar")

        trade = latest_trade if isinstance(latest_trade, dict) else {}
        quote = latest_quote if isinstance(latest_quote, dict) else {}
        d_bar = daily_bar if isinstance(daily_bar, dict) else {}
        m_bar = minute_bar if isinstance(minute_bar, dict) else {}

        close_price = (
            self._to_decimal(trade.get("p"))
            or self._to_decimal(m_bar.get("c"))
            or self._to_decimal(d_bar.get("c"))
        )
        bid_price = self._to_decimal(quote.get("bp"))
        ask_price = self._to_decimal(quote.get("ap"))
        if close_price is None:
            if bid_price is not None and ask_price is not None:
                close_price = (bid_price + ask_price) / Decimal("2")
            else:
                return None

        high_price = self._to_decimal(d_bar.get("h")) or self._to_decimal(
            m_bar.get("h"), close_price
        )
        low_price = self._to_decimal(d_bar.get("l")) or self._to_decimal(
            m_bar.get("l"), close_price
        )
        volume = self._to_decimal(d_bar.get("v")) or self._to_decimal(
            m_bar.get("v"), Decimal("0")
        )
        timestamp = self._first_timestamp(
            trade.get("t"),
            quote.get("t"),
            m_bar.get("t"),
            d_bar.get("t"),
        )

        return MarketData(
            volume=volume if volume is not None else Decimal("0"),
            high_price=high_price if high_price is not None else close_price,
            low_price=low_price if low_price is not None else close_price,
            close_price=close_price,
            timestamp=timestamp,
            bid_price=bid_price,
            ask_price=ask_price,
        )

    def _map_ws_frame(
            self, frame: dict[str, Any], frame_type: str
    ) -> Optional[MarketData]:
        timestamp = self._parse_timestamp(frame.get("t")) or 0.0
        if frame_type == "t":
            price = self._to_decimal(frame.get("p"))
            if price is None:
                return None
            return MarketData(
                volume=self._to_decimal(frame.get("s"), Decimal("0")) or Decimal("0"),
                high_price=price,
                low_price=price,
                close_price=price,
                timestamp=timestamp,
            )

        if frame_type == "q":
            bid = self._to_decimal(frame.get("bp"))
            ask = self._to_decimal(frame.get("ap"))
            if bid is None and ask is None:
                return None
            if bid is not None and ask is not None:
                mid = (bid + ask) / Decimal("2")
            else:
                mid = bid if bid is not None else ask
            assert mid is not None
            return MarketData(
                volume=Decimal("0"),
                high_price=mid,
                low_price=mid,
                close_price=mid,
                timestamp=timestamp,
                bid_price=bid,
                ask_price=ask,
            )

        close_price = self._to_decimal(frame.get("c"))
        if close_price is None:
            return None
        return MarketData(
            volume=self._to_decimal(frame.get("v"), Decimal("0")) or Decimal("0"),
            high_price=self._to_decimal(frame.get("h"), close_price) or close_price,
            low_price=self._to_decimal(frame.get("l"), close_price) or close_price,
            close_price=close_price,
            timestamp=timestamp,
        )

    @classmethod
    def _first_timestamp(cls, *candidates: Any) -> float:
        for candidate in candidates:
            parsed = cls._parse_timestamp(candidate)
            if parsed is not None:
                return parsed
        return 0.0


class AlpacaCandleMapper(
    Mapper[dict[str, Any], list[Candle]], AlpacaBaseMapper
):
    """Maps Alpaca historical bar payloads or WS bar frames into sorted Candles."""

    def __init__(
            self,
            ticker_symbol: Optional[str] = None,
            limit: Optional[int] = None,
    ) -> None:
        self._target_symbol = (
            AlpacaSymbol.to_canonical_symbol(ticker_symbol)
            if ticker_symbol
            else None
        )
        self._limit = limit

    def map(self, source: dict[str, Any]) -> list[Candle]:
        items = self._extract_bar_items(source)
        candles: list[Candle] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            start_time = self._parse_timestamp(entry.get("t"))
            open_p = self._to_decimal(entry.get("o"))
            high_p = self._to_decimal(entry.get("h"))
            low_p = self._to_decimal(entry.get("l"))
            close_p = self._to_decimal(entry.get("c"))
            if (
                    start_time is None
                    or open_p is None
                    or high_p is None
                    or low_p is None
                    or close_p is None
            ):
                continue
            volume = self._to_decimal(entry.get("v"), Decimal("0")) or Decimal("0")
            candles.append(
                Candle(
                    open=open_p,
                    high=high_p,
                    low=low_p,
                    close=close_p,
                    start_time=start_time,
                    volume=volume,
                )
            )
        candles.sort(key=lambda candle: candle.start_time)
        if self._limit is not None and self._limit > 0 and len(candles) > self._limit:
            return candles[-self._limit:]
        return candles

    def _extract_bar_items(self, source: Any) -> list[Any]:
        if isinstance(source, list):
            return source
        if not isinstance(source, dict):
            return []
        if source.get("T") == "b":
            return [source]
        bars = source.get("bars")
        if isinstance(bars, list):
            return bars
        if isinstance(bars, dict):
            if self._target_symbol is not None:
                for key, value in bars.items():
                    if (
                            isinstance(value, list)
                            and AlpacaSymbol.to_canonical_symbol(str(key))
                            == self._target_symbol
                    ):
                        return value
            for value in bars.values():
                if isinstance(value, list):
                    return value
        return []


class AlpacaAccountBalanceMapper(
    Mapper[dict[str, Any], list[AccountBalance]], AlpacaBaseMapper
):
    """Synthesizes AccountBalance entries from Alpaca /v2/account and /v2/positions."""

    def map(self, source: dict[str, Any]) -> list[AccountBalance]:
        if not isinstance(source, dict):
            return []

        balances: list[AccountBalance] = []
        account = source.get("account")
        if isinstance(account, dict):
            currency = str(account.get("currency") or "USD").upper()
            raw_cash = account.get("non_marginable_buying_power")
            cash = self._to_decimal(raw_cash)
            if cash is None:
                cash = self._to_decimal(account.get("cash"), Decimal("0"))
            available_cash = max(Decimal("0"), cash or Decimal("0"))
            balances.append(
                AccountBalance(
                    currency=currency,
                    available_balance=available_cash,
                )
            )

        positions = source.get("positions")
        if isinstance(positions, list):
            for position in positions:
                if not isinstance(position, dict):
                    continue
                if str(position.get("side") or "long").lower() == "short":
                    continue
                symbol = position.get("symbol")
                if not symbol:
                    continue
                raw_qty = position.get("qty_available")
                qty = self._to_decimal(raw_qty)
                if qty is None:
                    qty = self._to_decimal(position.get("qty"), Decimal("0"))
                if qty is None or qty <= Decimal("0"):
                    continue
                base_symbol = AlpacaSymbol.position_symbol_to_base(
                    str(symbol),
                    str(position.get("asset_class"))
                    if position.get("asset_class") is not None
                    else None,
                )
                balances.append(
                    AccountBalance(
                        currency=base_symbol,
                        available_balance=qty,
                    )
                )

        return balances


class AlpacaOrderMapper(
    Mapper[dict[str, Any], Optional[Order]], AlpacaBaseMapper
):
    """Maps a single Alpaca order JSON or trade_updates frame to Order."""

    def map(self, source: dict[str, Any]) -> Optional[Order]:
        raw_order = self._unwrap_order(source)
        if raw_order is None:
            return None
        return self.map_order_item(raw_order)

    @staticmethod
    def _unwrap_order(source: Any) -> Optional[dict[str, Any]]:
        if not isinstance(source, dict):
            return None
        data = source.get("data")
        if isinstance(data, dict) and isinstance(data.get("order"), dict):
            return data["order"]
        if isinstance(source.get("order"), dict):
            return source["order"]
        return source

    @classmethod
    def map_order_item(cls, raw: dict[str, Any]) -> Order:
        """Convert one Alpaca order dictionary into a domain Order."""
        status = cls.from_exchange_status(raw.get("status"))
        raw_symbol = str(raw.get("symbol") or "")
        fill_price = cls._to_decimal(raw.get("filled_avg_price"))
        limit_price = cls._to_decimal(raw.get("limit_price"))
        effective_price = (
            limit_price
            if limit_price is not None
            else (fill_price if fill_price is not None else Decimal("0"))
        )
        raw_qty = raw.get("qty")
        if raw_qty is None or raw_qty == "":
            raw_qty = raw.get("filled_qty")
        created_time = cls._parse_timestamp(raw.get("created_at")) or 0.0
        filled_at = cls._parse_timestamp(raw.get("filled_at"))

        return Order(
            uuid=str(raw.get("client_order_id") or raw.get("id") or ""),
            provider_name=cls.PROVIDER_NAME,
            ticker_symbol=(
                AlpacaSymbol.to_canonical_symbol(raw_symbol) if raw_symbol else ""
            ),
            price=effective_price,
            quantity=str(raw_qty) if raw_qty is not None else "0",
            trade_action=(
                TradeAction.SELL
                if str(raw.get("side") or "buy").upper() == TradeAction.SELL.value
                else TradeAction.BUY
            ),
            created_time=created_time,
            executed_time=(
                filled_at
                if status == OrderStatus.COMPLETED and filled_at is not None
                else None
            ),
            status=status,
            fees=None,
            fill_price=(
                fill_price
                if (fill_price is not None and fill_price > Decimal("0"))
                else None
            ),
        )


class AlpacaOrdersMapper(Mapper[Any, list[Order]], AlpacaBaseMapper):
    """Maps a list of Alpaca orders or trade_updates frames into list[Order]."""

    def map(self, source: Any) -> list[Order]:
        if isinstance(source, list):
            items = source
        elif isinstance(source, dict):
            data = source.get("data")
            if isinstance(data, list):
                items = data
            elif isinstance(data, dict) and isinstance(data.get("order"), dict):
                items = [data["order"]]
            elif isinstance(source.get("order"), dict):
                items = [source["order"]]
            else:
                items = []
        else:
            return []

        return [
            AlpacaOrderMapper.map_order_item(entry)
            for entry in items
            if isinstance(entry, dict)
        ]


class AlpacaInstrumentMetadataMapper(
    Mapper[Optional[dict[str, Any]], Optional[InstrumentMetadata]], AlpacaBaseMapper
):
    """Maps Alpaca /v2/assets/{symbol} responses into InstrumentMetadata."""

    def __init__(self, ticker_symbol: str) -> None:
        self._ticker_symbol = AlpacaSymbol.to_canonical_symbol(ticker_symbol)

    def map(
            self, source: Optional[dict[str, Any]]
    ) -> Optional[InstrumentMetadata]:
        if not source or not isinstance(source, dict):
            return None
        if source.get("tradable") is False:
            return None
        asset_status = str(source.get("status") or "").lower()
        if asset_status and asset_status != "active":
            return None

        asset_class = str(source.get("class") or "us_equity").lower()
        if asset_class == "crypto":
            qty_step = self._to_decimal(
                source.get("min_trade_increment"), Decimal("0.0001")
            ) or Decimal("0.0001")
            min_qty = self._to_decimal(
                source.get("min_order_size"), qty_step
            ) or qty_step
            price_step = self._to_decimal(
                source.get("price_increment"), Decimal("0.01")
            ) or Decimal("0.01")
            return InstrumentMetadata(
                exchange=self.PROVIDER_NAME,
                symbol=self._ticker_symbol,
                quantity_precision=self._decimal_places(qty_step),
                price_precision=self._decimal_places(price_step),
                min_quantity=min_qty,
                quantity_step=qty_step,
                min_price=price_step,
                min_notional=Decimal("1.00"),
            )

        fractionable = bool(source.get("fractionable"))
        if fractionable:
            qty_step = self._to_decimal(
                source.get("min_trade_increment"), Decimal("0.0001")
            ) or Decimal("0.0001")
            min_qty = self._to_decimal(
                source.get("min_order_size"), qty_step
            ) or qty_step
            min_notional: Optional[Decimal] = Decimal("1.00")
        else:
            qty_step = Decimal("1")
            min_qty = Decimal("1")
            min_notional = None

        return InstrumentMetadata(
            exchange=self.PROVIDER_NAME,
            symbol=self._ticker_symbol,
            quantity_precision=self._decimal_places(qty_step),
            price_precision=2,
            min_quantity=min_qty,
            quantity_step=qty_step,
            min_price=Decimal("0.01"),
            min_notional=min_notional,
        )
