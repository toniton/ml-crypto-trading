from __future__ import annotations

import threading
from typing import Optional

from api.interfaces.market_data import MarketData
from src.core.interfaces.event import Event
from src.core.interfaces.event_bus import EventBus
from src.events.message_event_bus import CallbackSubscription
from src.recorder.market_data_store import MarketDataStore
from src.trading.events import MarketDataEvent


class LiveSimulationMarketDataProvider:
    """Provides latest market data for simulations from MarketDataEvent ticks."""

    def __init__(
        self,
        event_bus: EventBus,
        fallback_store: Optional[MarketDataStore] = None,
    ) -> None:
        self._event_bus = event_bus
        self._fallback_store = fallback_store
        self._lock = threading.Lock()
        self._latest_by_symbol: dict[str, MarketData] = {}
        self._subscription_id: Optional[str] = None

    def subscribe(self) -> str:
        """Subscribe to MarketDataEvent messages on the configured event bus."""
        if self._subscription_id is not None:
            return self._subscription_id
        self._subscription_id = self._event_bus.subscribe(
            MarketDataEvent.__name__,
            CallbackSubscription(self.on_market_data),
        )
        return self._subscription_id

    def close(self) -> None:
        """Unsubscribe from the event bus."""
        if self._subscription_id is None:
            return
        self._event_bus.unsubscribe(self._subscription_id)
        self._subscription_id = None

    def on_market_data(self, event: Event) -> None:
        """Cache the latest valid market data tick by ticker symbol."""
        if not isinstance(event, MarketDataEvent):
            return
        if event.market_data.close_price <= 0:
            return
        with self._lock:
            self._latest_by_symbol[event.ticker_symbol] = event.market_data

    def __call__(self, exchange: str, ticker_symbol: str) -> Optional[MarketData]:
        del exchange
        with self._lock:
            latest = self._latest_by_symbol.get(ticker_symbol)
        if latest is not None:
            return latest
        if self._fallback_store is not None:
            recorded = self._fallback_store.latest_observation(ticker_symbol)
            if recorded is not None and recorded.close_price > 0:
                return recorded
        return None
