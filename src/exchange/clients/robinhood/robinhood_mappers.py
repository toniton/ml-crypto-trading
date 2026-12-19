from __future__ import annotations

from datetime import datetime
from decimal import Decimal
import time
from typing import Any, Optional

from api.interfaces.account_balance import AccountBalance
from api.interfaces.instrument_metadata import InstrumentMetadata
from api.interfaces.market_data import MarketData
from api.interfaces.order import Order
from api.interfaces.trade_action import OrderStatus, TradeAction
from src.core.interfaces.mapper import Mapper
from src.exchange.clients.robinhood.robinhood_symbol import RobinhoodSymbol
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum


class RobinhoodBaseMapper:
    """Shared constants and parsing helpers for Robinhood Crypto API payloads."""

    PROVIDER_NAME = ExchangeProvidersEnum.ROBINHOOD_CRYPTO.value
    DEFAULT_MAKER_FEE_PCT = Decimal("0.00")
    DEFAULT_TAKER_FEE_PCT = Decimal("0.00")
    MILLISECONDS_THRESHOLD = 10_000_000_000

    _STATUS_MAP: dict[str, OrderStatus] = {
        "open": OrderStatus.PENDING,
        "queued": OrderStatus.PENDING,
        "unconfirmed": OrderStatus.PENDING,
        "confirmed": OrderStatus.PENDING,
        "pending": OrderStatus.PENDING,
        "new": OrderStatus.PENDING,
        "partially_filled": OrderStatus.PROCESSING,
        "filled": OrderStatus.COMPLETED,
        "canceled": OrderStatus.CANCELLED,
        "cancelled": OrderStatus.CANCELLED,
        "failed": OrderStatus.REJECTED,
        "rejected": OrderStatus.REJECTED,
        "expired": OrderStatus.REJECTED,
    }

    @classmethod
    def from_exchange_status(cls, status: Optional[str]) -> OrderStatus:
        """Translate a Robinhood order state string into internal OrderStatus."""
        if not status:
            return OrderStatus.UNKNOWN
        return cls._STATUS_MAP.get(status.strip().lower(), OrderStatus.UNKNOWN)

    @staticmethod
    def _to_decimal(value: Any, default: Optional[Decimal] = None) -> Optional[Decimal]:
        if value is None or value == "":
            return default
        return Decimal(str(value))

    @classmethod
    def _parse_timestamp(cls, value: Any) -> Optional[float]:
        if value is None or value == "":
            return None
        if isinstance(value, (int, float)):
            timestamp_val = float(value)
            return (
                timestamp_val / 1_000.0
                if timestamp_val > cls.MILLISECONDS_THRESHOLD
                else timestamp_val
            )
        raw = str(value).strip()
        if raw.isdigit():
            timestamp_val = float(raw)
            return (
                timestamp_val / 1_000.0
                if timestamp_val > cls.MILLISECONDS_THRESHOLD
                else timestamp_val
            )
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None

    @staticmethod
    def _extract_results(source: Any) -> list[dict[str, Any]]:
        if isinstance(source, list):
            return [item for item in source if isinstance(item, dict)]
        if isinstance(source, dict):
            results = source.get("results")
            if isinstance(results, list):
                return [item for item in results if isinstance(item, dict)]
            data = source.get("data")
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict)]
        return []


class RobinhoodMarketDataMapper(
    Mapper[dict[str, Any], Optional[MarketData]], RobinhoodBaseMapper
):
    """Maps Robinhood /marketdata/best_bid_ask/ responses into MarketData."""

    def __init__(self, ticker_symbol: Optional[str] = None) -> None:
        self._target_symbol = (
            RobinhoodSymbol.to_canonical_symbol(ticker_symbol)
            if ticker_symbol
            else None
        )

    def map(self, source: dict[str, Any]) -> Optional[MarketData]:
        if not isinstance(source, dict):
            return None

        items = self._extract_results(source)
        item = self._select_quote(items) if items else (
            source if self._looks_like_quote(source) else None
        )
        if item is None:
            return None

        bid = self._to_decimal(
            item.get("bid_inclusive_of_sell_spread") or item.get("bid_price")
        )
        ask = self._to_decimal(
            item.get("ask_inclusive_of_buy_spread") or item.get("ask_price")
        )
        explicit_price = self._to_decimal(item.get("price"))

        if explicit_price is not None:
            close_price = explicit_price
        elif bid is not None and ask is not None:
            close_price = (bid + ask) / Decimal("2")
        else:
            close_price = bid if bid is not None else (ask if ask is not None else Decimal("0"))

        high_price = max(close_price, ask) if ask is not None else close_price
        low_price = min(close_price, bid) if bid is not None else close_price
        timestamp = self._parse_timestamp(item.get("timestamp")) or time.time()

        return MarketData(
            volume=self._to_decimal(item.get("volume"), Decimal("0")),
            high_price=high_price,
            low_price=low_price,
            close_price=close_price,
            timestamp=timestamp,
            bid_price=bid,
            ask_price=ask,
        )

    @staticmethod
    def _looks_like_quote(item: dict[str, Any]) -> bool:
        return any(
            key in item
            for key in (
                "price",
                "bid_inclusive_of_sell_spread",
                "ask_inclusive_of_buy_spread",
                "bid_price",
                "ask_price",
            )
        )

    def _select_quote(self, items: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        if not items:
            return None
        if self._target_symbol is None:
            return items[0]
        for entry in items:
            raw_symbol = entry.get("symbol")
            if (
                    raw_symbol
                    and RobinhoodSymbol.to_canonical_symbol(str(raw_symbol))
                    == self._target_symbol
            ):
                return entry
        return None


class RobinhoodAccountBalanceMapper(
    Mapper[Any, list[AccountBalance]], RobinhoodBaseMapper
):
    """Merges Robinhood /accounts/ buying power and /holdings/ into AccountBalance."""

    def map(self, source: Any) -> list[AccountBalance]:
        totals: dict[str, Decimal] = {}

        if isinstance(source, dict) and ("accounts" in source or "holdings" in source):
            raw_accounts = source.get("accounts") or []
            accounts = raw_accounts if isinstance(raw_accounts, list) else [raw_accounts]
            for account in accounts:
                if isinstance(account, dict):
                    self._add_account_buying_power(totals, account)
            raw_holdings = source.get("holdings") or []
            if isinstance(raw_holdings, list):
                for holding in raw_holdings:
                    if isinstance(holding, dict):
                        self._add_holding(totals, holding)
        elif isinstance(source, dict) and "buying_power" in source:
            self._add_account_buying_power(totals, source)
        else:
            for entry in self._extract_results(source):
                if "buying_power" in entry:
                    self._add_account_buying_power(totals, entry)
                elif "asset_code" in entry:
                    self._add_holding(totals, entry)

        return [
            AccountBalance(currency=currency, available_balance=amount)
            for currency, amount in totals.items()
            if amount > Decimal("0")
        ]

    @classmethod
    def _add_account_buying_power(
            cls, totals: dict[str, Decimal], account: dict[str, Any]
    ) -> None:
        buying_power = cls._to_decimal(account.get("buying_power"), Decimal("0"))
        if buying_power is None or buying_power <= Decimal("0"):
            return
        currency = str(account.get("buying_power_currency") or "USD").strip().upper()
        totals[currency] = totals.get(currency, Decimal("0")) + buying_power

    @classmethod
    def _add_holding(
            cls, totals: dict[str, Decimal], holding: dict[str, Any]
    ) -> None:
        asset_code = holding.get("asset_code")
        if not asset_code:
            return
        raw_available = holding.get("quantity_available_for_trading")
        if raw_available is None:
            raw_available = holding.get("total_quantity")
        available = cls._to_decimal(raw_available, Decimal("0"))
        if available is None or available <= Decimal("0"):
            return
        currency = str(asset_code).strip().upper()
        totals[currency] = totals.get(currency, Decimal("0")) + available


class RobinhoodOrderMapper(
    Mapper[dict[str, Any], Optional[Order]], RobinhoodBaseMapper
):
    """Maps a single Robinhood Crypto order dictionary into an internal Order."""

    _ORDER_CONFIG_KEYS = (
        "limit_order_config",
        "market_order_config",
        "stop_limit_order_config",
        "stop_loss_order_config",
    )

    def map(self, source: dict[str, Any]) -> Optional[Order]:
        if not isinstance(source, dict):
            return None
        results = self._extract_results(source)
        raw_order = results[0] if results else source
        if not raw_order.get("id") and not raw_order.get("client_order_id"):
            return None
        return self.map_order_item(raw_order)

    @classmethod
    def map_order_item(cls, raw: dict[str, Any]) -> Order:
        """Convert one Robinhood Crypto order payload into a domain Order."""
        status = cls.from_exchange_status(raw.get("state") or raw.get("status"))
        raw_symbol = raw.get("symbol") or ""
        updated_time = cls._parse_timestamp(raw.get("updated_at"))
        fill_price = cls._extract_fill_price(raw)

        return Order(
            uuid=str(raw.get("client_order_id") or raw.get("id") or ""),
            provider_name=cls.PROVIDER_NAME,
            ticker_symbol=(
                RobinhoodSymbol.to_canonical_symbol(str(raw_symbol))
                if raw_symbol
                else ""
            ),
            price=cls._extract_order_price(raw, fill_price),
            quantity=cls._extract_quantity(raw),
            trade_action=(
                TradeAction.SELL
                if str(raw.get("side") or "buy").upper() == TradeAction.SELL.value
                else TradeAction.BUY
            ),
            created_time=cls._parse_timestamp(raw.get("created_at")) or 0.0,
            executed_time=(
                updated_time
                if status == OrderStatus.COMPLETED and updated_time is not None
                else None
            ),
            status=status,
            fees=cls._extract_fees(raw),
            fill_price=fill_price,
        )

    @classmethod
    def _extract_quantity(cls, raw: dict[str, Any]) -> str:
        for config_key in cls._ORDER_CONFIG_KEYS:
            config = raw.get(config_key)
            if isinstance(config, dict) and config.get("asset_quantity") is not None:
                return str(config["asset_quantity"])
        filled = raw.get("filled_asset_quantity")
        if filled is not None:
            return str(filled)
        return "0"

    @classmethod
    def _extract_order_price(
            cls, raw: dict[str, Any], fill_price: Optional[Decimal]
    ) -> Decimal:
        for config_key in ("limit_order_config", "stop_limit_order_config"):
            config = raw.get(config_key)
            if isinstance(config, dict):
                limit_price = cls._to_decimal(config.get("limit_price"))
                if limit_price is not None:
                    return limit_price
        if fill_price is not None:
            return fill_price
        return Decimal("0")

    @classmethod
    def _extract_fill_price(cls, raw: dict[str, Any]) -> Optional[Decimal]:
        avg_price = cls._to_decimal(raw.get("average_price"))
        if avg_price is not None and avg_price > Decimal("0"):
            return avg_price

        executions = raw.get("executions")
        if not isinstance(executions, list) or not executions:
            return None

        total_qty = Decimal("0")
        total_notional = Decimal("0")
        for execution in executions:
            if not isinstance(execution, dict):
                continue
            exec_qty = cls._to_decimal(execution.get("quantity"))
            exec_price = cls._to_decimal(execution.get("effective_price"))
            if exec_qty is None or exec_price is None or exec_qty <= Decimal("0"):
                continue
            total_qty += exec_qty
            total_notional += exec_qty * exec_price

        if total_qty > Decimal("0"):
            return total_notional / total_qty
        return None

    @classmethod
    def _extract_fees(cls, raw: dict[str, Any]) -> Optional[Decimal]:
        for field_name in ("fee_amount", "total_fee"):
            direct = cls._to_decimal(raw.get(field_name))
            if direct is not None:
                return direct

        executions = raw.get("executions")
        if not isinstance(executions, list):
            return None
        total = Decimal("0")
        found = False
        for execution in executions:
            if not isinstance(execution, dict):
                continue
            fee = cls._to_decimal(execution.get("fee"))
            if fee is not None:
                total += fee
                found = True
        return total if found else None


class RobinhoodOrdersMapper(Mapper[Any, list[Order]], RobinhoodBaseMapper):
    """Maps a list of Robinhood Crypto orders into list[Order]."""

    def map(self, source: Any) -> list[Order]:
        return [
            RobinhoodOrderMapper.map_order_item(entry)
            for entry in self._extract_results(source)
        ]


class RobinhoodInstrumentMetadataMapper(
    Mapper[dict[str, Any], Optional[InstrumentMetadata]], RobinhoodBaseMapper
):
    """Maps Robinhood /trading_pairs/ responses into InstrumentMetadata."""

    _TRADABLE_STATUSES = {"tradable", "active"}

    def __init__(self, ticker_symbol: str) -> None:
        self._ticker_symbol = RobinhoodSymbol.to_canonical_symbol(ticker_symbol)

    def map(self, source: dict[str, Any]) -> Optional[InstrumentMetadata]:
        if not isinstance(source, dict):
            return None

        items = self._extract_results(source)
        if not items and "symbol" in source:
            items = [source]

        matched: Optional[dict[str, Any]] = None
        for entry in items:
            raw_symbol = entry.get("symbol")
            if (
                    raw_symbol
                    and RobinhoodSymbol.to_canonical_symbol(str(raw_symbol))
                    == self._ticker_symbol
            ):
                matched = entry
                break

        if matched is None:
            return None

        status = matched.get("status")
        if status is not None and str(status).strip().lower() not in self._TRADABLE_STATUSES:
            return None

        qty_step = self._to_decimal(matched.get("asset_increment"), Decimal("0.0001"))
        price_step = self._to_decimal(matched.get("quote_increment"), Decimal("0.01"))
        min_qty = self._to_decimal(matched.get("min_order_size"), qty_step)

        return InstrumentMetadata(
            exchange=self.PROVIDER_NAME,
            symbol=self._ticker_symbol,
            quantity_precision=self._decimal_places(qty_step),
            price_precision=self._decimal_places(price_step),
            min_quantity=min_qty,
            quantity_step=qty_step,
            min_price=price_step,
            min_notional=None,
        )

    @staticmethod
    def _decimal_places(step: Decimal) -> int:
        exponent = step.normalize().as_tuple().exponent
        return abs(exponent) if isinstance(exponent, int) and exponent < 0 else 0
