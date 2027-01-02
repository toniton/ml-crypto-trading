from __future__ import annotations

import threading
import time
from typing import ClassVar, Optional

from ib_async import Contract, ContractDetails, Forex, Stock

from api.interfaces.instrument_config import InstrumentConfig, SecurityType


class IBKRContractResolver:
    """Builds, qualifies, and caches IBKR Stock and Forex contracts."""

    MAJOR_FOREX_CURRENCIES: ClassVar[frozenset[str]] = frozenset({
        "USD",
        "EUR",
        "GBP",
        "JPY",
        "CHF",
        "AUD",
        "CAD",
        "NZD",
        "SEK",
        "NOK",
        "HKD",
        "SGD",
    })
    DEFAULT_CACHE_TTL_SEC: ClassVar[float] = 300.0

    def __init__(self, cache_ttl_sec: float = DEFAULT_CACHE_TTL_SEC) -> None:
        self._cache_ttl_sec = cache_ttl_sec
        self._lock = threading.RLock()
        self._configs: dict[str, InstrumentConfig] = {}
        self._details_cache: dict[str, tuple[float, Contract, ContractDetails]] = {}

    @staticmethod
    def normalize_symbol(ticker_symbol: str) -> str:
        """Normalize ticker symbol separators to uppercase BASE_QUOTE format."""
        return ticker_symbol.strip().upper().replace("/", "_").replace("-", "_")

    def register_config(
            self, ticker_symbol: str, config: InstrumentConfig
    ) -> None:
        """Register explicit InstrumentConfig for a symbol and invalidate its cache."""
        normalized = self.normalize_symbol(ticker_symbol)
        with self._lock:
            self._configs[normalized] = config
            self._details_cache.pop(normalized, None)

    def get_config(self, ticker_symbol: str) -> Optional[InstrumentConfig]:
        """Return any registered InstrumentConfig for the normalized symbol."""
        normalized = self.normalize_symbol(ticker_symbol)
        with self._lock:
            return self._configs.get(normalized)

    def clear_cache(self) -> None:
        """Drop all cached qualified contracts and details."""
        with self._lock:
            self._details_cache.clear()

    def build_contract(
            self,
            ticker_symbol: str,
            config: Optional[InstrumentConfig] = None,
    ) -> tuple[Contract, SecurityType]:
        """Construct an unqualified IBKR Stock or Forex contract for ticker_symbol."""
        normalized = self.normalize_symbol(ticker_symbol)
        if "_" not in normalized:
            base, quote = normalized, "USD"
        else:
            base, quote = normalized.split("_", 1)

        if not base or not quote:
            raise ValueError(f"Invalid IBKR ticker symbol: '{ticker_symbol}'")

        effective_config = config or self.get_config(normalized)
        is_forex = (
            effective_config.sec_type == SecurityType.CASH
            if effective_config is not None
            else (
                base in self.MAJOR_FOREX_CURRENCIES
                and quote in self.MAJOR_FOREX_CURRENCIES
                and base != quote
            )
        )

        if is_forex:
            exchange = (
                effective_config.routing_exchange
                if effective_config is not None
                and effective_config.routing_exchange != "SMART"
                else "IDEALPRO"
            )
            return Forex(pair=f"{base}{quote}", exchange=exchange), SecurityType.CASH

        routing = (
            effective_config.routing_exchange
            if effective_config is not None
            else "SMART"
        )
        primary = (
            effective_config.primary_exchange or ""
            if effective_config is not None
            else ""
        )
        stock = Stock(
            symbol=base,
            exchange=routing,
            currency=quote,
            primaryExchange=primary,
        )
        return stock, SecurityType.STK

    def get_cached(
            self, ticker_symbol: str
    ) -> Optional[tuple[Contract, ContractDetails]]:
        """Return cached (Contract, ContractDetails) when present and unexpired."""
        normalized = self.normalize_symbol(ticker_symbol)
        now = time.monotonic()
        with self._lock:
            entry = self._details_cache.get(normalized)
            if entry is None:
                return None
            cached_at, contract, details = entry
            if (now - cached_at) >= self._cache_ttl_sec:
                self._details_cache.pop(normalized, None)
                return None
            return contract, details

    def put_cached(
            self,
            ticker_symbol: str,
            contract: Contract,
            details: ContractDetails,
    ) -> None:
        """Store qualified (Contract, ContractDetails) in the TTL cache."""
        normalized = self.normalize_symbol(ticker_symbol)
        with self._lock:
            self._details_cache[normalized] = (time.monotonic(), contract, details)

    def what_to_show(self, sec_type: SecurityType) -> str:
        """Return IBKR historical data whatToShow series for the security type."""
        if sec_type == SecurityType.CASH:
            return "MIDPOINT"
        return "TRADES"
