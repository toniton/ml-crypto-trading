from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from api.interfaces.account_balance import AccountBalance
from api.interfaces.candle import Candle
from api.interfaces.instrument_metadata import InstrumentMetadata
from api.interfaces.market_data import MarketData
from api.interfaces.order import Order
from api.interfaces.trade_action import OrderStatus, TradeAction
from src.core.interfaces.mapper import Mapper
from src.exchange.clients.revolutx.revolutx_timeframe import RevolutXSymbol
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum


class RevolutXBaseMapper:
    """Shared constants and helpers for Revolut X payload mapping."""

    MILLISECONDS_PER_SECOND = 1_000
    DEFAULT_MAKER_FEE_PCT = Decimal("0.00")
    DEFAULT_TAKER_FEE_PCT = Decimal("0.09")
    PROVIDER_NAME = ExchangeProvidersEnum.REVOLUT_X.value

    _STATUS_MAP: dict[str, OrderStatus] = {
        "pending_new": OrderStatus.PENDING,
        "new": OrderStatus.PENDING,
        "partially_filled": OrderStatus.PROCESSING,
        "replaced": OrderStatus.PROCESSING,
        "filled": OrderStatus.COMPLETED,
        "cancelled": OrderStatus.CANCELLED,
        "canceled": OrderStatus.CANCELLED,
        "rejected": OrderStatus.REJECTED,
    }

    @classmethod
    def from_exchange_status(cls, status: Optional[str]) -> OrderStatus:
        """Translate a Revolut X order state string into internal OrderStatus."""
        if not status:
            return OrderStatus.UNKNOWN
        return cls._STATUS_MAP.get(status.strip().lower(), OrderStatus.UNKNOWN)

    @staticmethod
    def _to_decimal(value: Any, default: Optional[Decimal] = None) -> Optional[Decimal]:
        if value is None or value == "":
            return default
        return Decimal(str(value))

    @classmethod
    def _ms_to_sec(cls, value: Any) -> Optional[float]:
        if value is None:
            return None
        return float(value) / cls.MILLISECONDS_PER_SECOND

    @classmethod
    def _parse_timestamp(cls, value: Any) -> Optional[float]:
        if value is None or value == "":
            return None
        if isinstance(value, (int, float)):
            return float(value) / cls.MILLISECONDS_PER_SECOND
        raw = str(value).strip()
        if raw.isdigit():
            return float(raw) / cls.MILLISECONDS_PER_SECOND
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None


class RevolutXMarketDataMapper(
    Mapper[dict[str, Any], Optional[MarketData]], RevolutXBaseMapper
):
    """Maps Revolut X /1.0/public/tickers responses into MarketData."""

    def __init__(self, ticker_symbol: Optional[str] = None) -> None:
        self._target_symbol = (
            RevolutXSymbol.to_canonical_symbol(ticker_symbol)
            if ticker_symbol
            else None
        )

    def map(self, source: dict[str, Any]) -> Optional[MarketData]:
        if not isinstance(source, dict):
            return None

        metadata = source.get("metadata") or {}
        data = source.get("data")
        item: Optional[dict[str, Any]] = None
        if isinstance(data, list):
            item = self._select_ticker_item(data)
        elif isinstance(data, dict):
            item = data
        elif "last_price" in source or "mid" in source or "symbol" in source:
            item = source

        if item is None:
            return None

        raw_close = item.get("last_price")
        if raw_close is None:
            raw_close = item.get("mid")
        close_price = self._to_decimal(raw_close, Decimal("0"))
        timestamp = self._resolve_ticker_timestamp(item, metadata)

        return MarketData(
            volume=self._to_decimal(item.get("volume_24h"), Decimal("0")),
            high_price=self._to_decimal(item.get("high_24h"), close_price),
            low_price=self._to_decimal(item.get("low_24h"), close_price),
            close_price=close_price,
            timestamp=timestamp,
            bid_price=self._to_decimal(item.get("bid")),
            ask_price=self._to_decimal(item.get("ask")),
        )

    @classmethod
    def _resolve_ticker_timestamp(
            cls, item: dict[str, Any], metadata: dict[str, Any]
    ) -> float:
        for candidate in (
                item.get("timestamp"),
                metadata.get("source_event_generated_at"),
                metadata.get("timestamp"),
                metadata.get("sent_at"),
        ):
            parsed = cls._parse_timestamp(candidate)
            if parsed is not None:
                return parsed
        return 0.0

    def _select_ticker_item(
            self, items: list[Any]
    ) -> Optional[dict[str, Any]]:
        dict_items = [entry for entry in items if isinstance(entry, dict)]
        if not dict_items:
            return None
        if self._target_symbol is None:
            return dict_items[0]
        for entry in dict_items:
            raw_symbol = entry.get("symbol")
            if (
                    raw_symbol
                    and RevolutXSymbol.to_canonical_symbol(str(raw_symbol))
                    == self._target_symbol
            ):
                return entry
        return None


class RevolutXCandleMapper(
    Mapper[dict[str, Any], list[Candle]], RevolutXBaseMapper
):
    """Maps Revolut X /1.0/public/candles/{symbol} payloads into sorted Candles."""

    def __init__(self, limit: Optional[int] = None) -> None:
        self._limit = limit

    def map(self, source: dict[str, Any]) -> list[Candle]:
        if isinstance(source, list):
            items = source
        elif isinstance(source, dict):
            items = source.get("data") or []
        else:
            return []

        candles = [
            Candle(
                open=Decimal(str(entry["open"])),
                high=Decimal(str(entry["high"])),
                low=Decimal(str(entry["low"])),
                close=Decimal(str(entry["close"])),
                start_time=float(entry["start"]) / self.MILLISECONDS_PER_SECOND,
                volume=self._to_decimal(entry.get("volume"), Decimal("0")),
            )
            for entry in items
            if isinstance(entry, dict) and entry.get("start") is not None
        ]
        candles.sort(key=lambda candle: candle.start_time)
        if self._limit is not None and self._limit > 0 and len(candles) > self._limit:
            return candles[-self._limit:]
        return candles


class RevolutXAccountBalanceMapper(
    Mapper[Any, list[AccountBalance]], RevolutXBaseMapper
):
    """Maps Revolut X /1.0/balances responses into AccountBalance entries."""

    def map(self, source: Any) -> list[AccountBalance]:
        if isinstance(source, list):
            items = source
        elif isinstance(source, dict):
            items = source.get("data") or []
        else:
            return []

        balances: list[AccountBalance] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            currency = entry.get("currency")
            if not currency:
                continue
            available = self._to_decimal(entry.get("available"), Decimal("0"))
            if available is None or available <= Decimal("0"):
                continue
            balances.append(
                AccountBalance(
                    currency=str(currency).upper(),
                    available_balance=available,
                )
            )
        return balances


class RevolutXOrderMapper(
    Mapper[dict[str, Any], Optional[Order]], RevolutXBaseMapper
):
    """Maps a single Revolut X order payload into an internal Order object."""

    def map(self, source: dict[str, Any]) -> Optional[Order]:
        raw_order = self._unwrap_order_dict(source)
        if raw_order is None:
            return None
        return self.map_order_item(raw_order)

    @staticmethod
    def _unwrap_order_dict(source: Any) -> Optional[dict[str, Any]]:
        if not isinstance(source, dict):
            return None
        data = source.get("data")
        if isinstance(data, list):
            return data[0] if data and isinstance(data[0], dict) else None
        if isinstance(data, dict):
            return data
        return source

    @classmethod
    def map_order_item(cls, raw: dict[str, Any]) -> Order:
        """Convert one Revolut X order dictionary into a domain Order."""
        status = cls.from_exchange_status(raw.get("status") or raw.get("state"))
        raw_symbol = raw.get("symbol") or ""
        raw_qty = raw.get("quantity") if raw.get("quantity") is not None else raw.get("amount")
        updated_time = cls._ms_to_sec(raw.get("updated_date"))
        avg_fill = cls._to_decimal(raw.get("average_fill_price"))

        return Order(
            uuid=str(
                raw.get("client_order_id") or raw.get("id") or raw.get("venue_order_id") or ""
            ),
            provider_name=cls.PROVIDER_NAME,
            ticker_symbol=(
                RevolutXSymbol.to_canonical_symbol(str(raw_symbol)) if raw_symbol else ""
            ),
            price=cls._extract_price(raw),
            quantity=str(raw_qty) if raw_qty is not None else "0",
            trade_action=(
                TradeAction.SELL
                if str(raw.get("side") or "buy").upper() == TradeAction.SELL.value
                else TradeAction.BUY
            ),
            created_time=cls._ms_to_sec(raw.get("created_date")) or 0.0,
            executed_time=(
                updated_time
                if status == OrderStatus.COMPLETED and updated_time is not None
                else None
            ),
            status=status,
            fees=cls._to_decimal(raw.get("total_fee")),
            fill_price=(
                avg_fill if (avg_fill is not None and avg_fill > Decimal("0")) else None
            ),
        )

    @classmethod
    def _extract_price(cls, raw: dict[str, Any]) -> Decimal:
        direct_price = cls._to_decimal(raw.get("price"))
        if direct_price is not None:
            return direct_price
        conditional = raw.get("conditional")
        if isinstance(conditional, dict):
            cond_price = cls._to_decimal(conditional.get("limit_price"))
            if cond_price is not None:
                return cond_price
        return Decimal("0")


class RevolutXOrdersMapper(
    Mapper[Any, list[Order]], RevolutXBaseMapper
):
    """Maps a list of Revolut X orders (or wrapped {data: [...]}) into list[Order]."""

    def map(self, source: Any) -> list[Order]:
        if isinstance(source, list):
            items = source
        elif isinstance(source, dict):
            raw_data = source.get("data")
            items = raw_data if isinstance(raw_data, list) else []
        else:
            return []

        return [
            RevolutXOrderMapper.map_order_item(entry)
            for entry in items
            if isinstance(entry, dict)
        ]


class RevolutXInstrumentMetadataMapper(
    Mapper[dict[str, Any], Optional[InstrumentMetadata]], RevolutXBaseMapper
):
    """Maps Revolut X /1.0/public/configuration/pairs responses to InstrumentMetadata."""

    def __init__(self, ticker_symbol: str) -> None:
        self._ticker_symbol = RevolutXSymbol.to_canonical_symbol(ticker_symbol)

    def map(self, source: dict[str, Any]) -> Optional[InstrumentMetadata]:
        if not isinstance(source, dict):
            return None
        pairs = source.get("data")
        if not isinstance(pairs, dict):
            pairs = source

        matched: Optional[dict[str, Any]] = None
        for key, value in pairs.items():
            if not isinstance(value, dict):
                continue
            base = value.get("base")
            quote = value.get("quote")
            candidate = (
                f"{str(base).upper()}_{str(quote).upper()}"
                if base and quote
                else RevolutXSymbol.to_canonical_symbol(str(key))
            )
            if candidate == self._ticker_symbol:
                matched = value
                break

        if matched is None:
            return None

        qty_step = self._to_decimal(matched.get("base_step"), Decimal("0.0001"))
        price_step = self._to_decimal(matched.get("quote_step"), Decimal("0.01"))
        min_qty = self._to_decimal(matched.get("min_order_size"), qty_step)
        min_notional = self._to_decimal(matched.get("min_order_size_quote"))

        return InstrumentMetadata(
            exchange=self.PROVIDER_NAME,
            symbol=self._ticker_symbol,
            quantity_precision=self._decimal_places(qty_step),
            price_precision=self._decimal_places(price_step),
            min_quantity=min_qty,
            quantity_step=qty_step,
            min_price=price_step,
            min_notional=min_notional,
        )

    @staticmethod
    def _decimal_places(step: Decimal) -> int:
        exponent = step.normalize().as_tuple().exponent
        return abs(exponent) if isinstance(exponent, int) and exponent < 0 else 0
