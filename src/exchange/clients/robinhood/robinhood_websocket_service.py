from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import threading
import time
from typing import Any, Callable, ClassVar, Optional

from api.interfaces.timeframe import Timeframe
from src.core.interfaces.auth_handler import AuthHandler
from src.core.interfaces.exchange_credential_provider import ExchangeCredentialProvider
from src.core.interfaces.exchange_websocket_builder import ExchangeWebSocketBuilder
from src.core.interfaces.exchange_websocket_service import ExchangeWebSocketService
from src.core.interfaces.heartbeat_handler import HeartbeatHandler
from src.core.interfaces.subscription_data import (
    SubscriptionData,
    SubscriptionVisibility,
)
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.robinhood.robinhood_rest_service import RobinhoodRestService
from src.exchange.clients.robinhood.robinhood_symbol import RobinhoodSymbol
from src.exchange.clients.robinhood.robinhood_websocket_builder import (
    RobinhoodWebSocketBuilder,
)
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.logging.application_logging_mixin import ApplicationLoggingMixin


class RobinhoodWebSocketService(ExchangeWebSocketService, ApplicationLoggingMixin):
    """REST-polling streaming adapter for the Robinhood Crypto Trading API."""

    POLL_INTERVAL_TICKER: ClassVar[float] = 2.0
    POLL_INTERVAL_ORDERS: ClassVar[float] = 5.0
    POLL_INTERVAL_CANDLES: ClassVar[float] = 15.0
    POLL_INTERVAL_BALANCE: ClassVar[float] = 15.0
    MAX_ERROR_BACKOFF_SEC: ClassVar[float] = 30.0
    ORDER_LOOKBACK_SEC: ClassVar[float] = 60.0

    _SUPPORTED_PROVIDERS: ClassVar[set[str]] = {
        ExchangeProvidersEnum.ROBINHOOD_CRYPTO.value,
    }

    def __init__(
            self,
            provider: Optional[str] = None,
            credential_manager: Optional[ExchangeCredentialProvider] = None,
            rest_service: Optional[RobinhoodRestService] = None,
    ) -> None:
        self._provider = (
            provider.strip().upper()
            if provider
            else ExchangeProvidersEnum.ROBINHOOD_CRYPTO.value
        )
        self._rest_service = rest_service or RobinhoodRestService(
            provider=self._provider,
            credential_manager=credential_manager,
        )
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._tasks: dict[str, asyncio.Future[Any]] = {}
        self._ticker_task: Optional[asyncio.Future[Any]] = None
        self._subscriptions: dict[str, SubscriptionData] = {}
        self._ticker_symbols: dict[str, str] = {}
        self._lock = threading.Lock()
        self._callback: Optional[
            Callable[[str, SubscriptionVisibility, dict[str, Any]], None]
        ] = None
        self._is_running = False
        self._last_order_snapshots: dict[str, tuple[Any, Any, Any]] = {}

    def get_provider_name(self) -> str:
        return self._provider

    @classmethod
    def get_supported_providers(cls) -> set[str]:
        return cls._SUPPORTED_PROVIDERS

    def get_websocket_url(self, visibility: SubscriptionVisibility) -> str:
        del visibility
        return ""

    def get_auth_request(self) -> dict[str, Any]:
        return {}

    def get_auth_handler(self) -> Optional[AuthHandler]:
        return None

    def get_heartbeat_handler(self) -> Optional[HeartbeatHandler]:
        return None

    def builder(self) -> RobinhoodWebSocketBuilder:
        return RobinhoodWebSocketBuilder()

    def reload_credentials(self, credentials: ResolvedExchangeCredentials) -> None:
        """Forward runtime credential updates to the underlying REST service."""
        self._rest_service.reload_credentials(credentials)
        self.app_logger.info("Reloaded native Robinhood Crypto stream credentials")

    def connect(
            self,
            callback: Callable[[str, SubscriptionVisibility, dict[str, Any]], None],
    ) -> None:
        if self._is_running:
            return
        self._callback = callback
        self._is_running = True
        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name=f"ROBINHOOD-STREAM-{self._provider}",
        )
        self._thread.start()
        self.app_logger.info("Started native Robinhood Crypto polling stream service")

    def disconnect(self) -> None:
        """Stop all background polling tasks and shut down the event loop thread."""
        self._is_running = False
        if self._ticker_task is not None:
            self._ticker_task.cancel()
            self._ticker_task = None
        for task in list(self._tasks.values()):
            task.cancel()
        self._tasks.clear()
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        self.app_logger.info("Disconnected native Robinhood Crypto stream service")

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._ticker_task = asyncio.ensure_future(
            self._poll_tickers_loop(), loop=self._loop
        )
        for sub_id, sub_data in list(self._subscriptions.items()):
            if sub_data.payload.get("type") == "ticker":
                continue
            self._tasks[sub_id] = asyncio.ensure_future(
                self._poll_subscription(sub_data), loop=self._loop
            )
        self._loop.run_until_complete(self._wait_for_shutdown())
        self._loop.close()

    async def _wait_for_shutdown(self) -> None:
        while self._is_running:
            await asyncio.sleep(1.0)

    async def _poll_tickers_loop(self) -> None:
        consecutive_errors = 0
        while self._is_running:
            with self._lock:
                symbol_map = dict(self._ticker_symbols)
            if not symbol_map or not self._rest_service.has_private_credentials():
                await asyncio.sleep(self.POLL_INTERVAL_TICKER)
                continue

            try:
                raw_symbols = list(symbol_map.values())
                payload = await asyncio.to_thread(
                    self._fetch_batch_tickers, raw_symbols
                )
                if consecutive_errors > 0:
                    consecutive_errors = 0
                    self._notify_reconnect()
                self._emit_batched_tickers(raw_symbols, payload)
                await asyncio.sleep(self.POLL_INTERVAL_TICKER)
            except Exception as exc:  # pylint: disable=broad-except
                consecutive_errors += 1
                self.app_logger.error(
                    "Robinhood Crypto ticker poll error: %s", exc
                )
                self._notify_error("ticker_batch", type(exc).__name__)
                backoff = min(self.MAX_ERROR_BACKOFF_SEC, 5.0 * consecutive_errors)
                await asyncio.sleep(backoff)

    def _fetch_batch_tickers(self, raw_symbols: list[str]) -> Any:
        builder = self._rest_service.builder().batch_market_data(raw_symbols)
        return self._rest_service.execute_raw(builder)

    def _emit_batched_tickers(
            self, raw_symbols: list[str], payload: Any
    ) -> None:
        if not self._callback or not isinstance(payload, dict):
            return
        results = payload.get("results")
        if not isinstance(results, list):
            return
        by_canonical: dict[str, dict[str, Any]] = {}
        for entry in results:
            if isinstance(entry, dict) and entry.get("symbol"):
                key = RobinhoodSymbol.to_canonical_symbol(str(entry["symbol"]))
                by_canonical[key] = entry

        for raw_symbol in raw_symbols:
            canonical = RobinhoodSymbol.to_canonical_symbol(raw_symbol)
            quote = by_canonical.get(canonical)
            if quote is None:
                continue
            wrapped = {
                "type": "ticker",
                "symbol": raw_symbol,
                "timeframe": None,
                "data": {"results": [quote]},
            }
            self._callback(self._provider, SubscriptionVisibility.PUBLIC, wrapped)

    async def _poll_subscription(self, sub: SubscriptionData) -> None:
        payload = sub.payload
        sub_type = payload["type"]
        raw_symbol = payload.get("symbol")
        timeframe_name = payload.get("timeframe")
        last_order_poll_sec = time.time() - self.ORDER_LOOKBACK_SEC

        interval = {
            "candles": self.POLL_INTERVAL_CANDLES,
            "balance": self.POLL_INTERVAL_BALANCE,
            "orders": self.POLL_INTERVAL_ORDERS,
        }.get(sub_type, 5.0)

        consecutive_errors = 0
        while self._is_running:
            if not self._rest_service.has_private_credentials():
                await asyncio.sleep(interval)
                continue

            try:
                data, last_order_poll_sec = await asyncio.to_thread(
                    self._fetch_poll_payload,
                    sub_type,
                    raw_symbol,
                    timeframe_name,
                    last_order_poll_sec,
                )
                if consecutive_errors > 0:
                    consecutive_errors = 0
                    self._notify_reconnect()

                if data and self._callback:
                    wrapped = {
                        "type": sub_type,
                        "symbol": raw_symbol,
                        "timeframe": timeframe_name,
                        "data": data,
                    }
                    self._callback(self._provider, sub.visibility, wrapped)

                await asyncio.sleep(interval)
            except Exception as exc:  # pylint: disable=broad-except
                consecutive_errors += 1
                self.app_logger.error(
                    "Robinhood Crypto poll error for %s %s: %s",
                    sub_type,
                    raw_symbol,
                    exc,
                )
                self._notify_error(f"{sub_type}_{raw_symbol}", type(exc).__name__)
                backoff = min(self.MAX_ERROR_BACKOFF_SEC, 5.0 * consecutive_errors)
                await asyncio.sleep(backoff)

    def _fetch_poll_payload(
            self,
            sub_type: str,
            raw_symbol: Optional[str],
            timeframe_name: Optional[str],
            last_order_poll_sec: float,
    ) -> tuple[Any, float]:
        if sub_type == "candles" and raw_symbol and timeframe_name:
            timeframe = Timeframe(timeframe_name)
            builder = self._rest_service.builder().candles(
                raw_symbol, timeframe, limit=5
            )
            return self._rest_service.execute_raw(builder), last_order_poll_sec

        if sub_type == "balance":
            builder = self._rest_service.builder().account_balance()
            return self._rest_service.execute_raw(builder), last_order_poll_sec

        if sub_type == "orders":
            now_sec = time.time()
            updated_at_start = datetime.fromtimestamp(
                last_order_poll_sec, tz=timezone.utc
            ).isoformat()
            orders_builder = self._rest_service.builder().get_orders(
                ticker_symbol=raw_symbol,
                updated_at_start=updated_at_start,
            )
            orders_payload = self._rest_service.execute_raw(orders_builder)
            changed = self._collect_changed_orders(orders_payload)
            return (
                {"results": changed} if changed else None,
                max(last_order_poll_sec, now_sec - 5.0),
            )

        return None, last_order_poll_sec

    def _collect_changed_orders(self, payload: Any) -> list[dict[str, Any]]:
        raw_items = (
            payload.get("results", [])
            if isinstance(payload, dict)
            else (payload if isinstance(payload, list) else [])
        )
        changed: list[dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            order_id = str(item.get("client_order_id") or item.get("id") or "")
            if not order_id:
                continue
            fingerprint = (
                str(item.get("state") or item.get("status") or ""),
                item.get("filled_asset_quantity"),
                item.get("updated_at"),
            )
            if self._last_order_snapshots.get(order_id) != fingerprint:
                self._last_order_snapshots[order_id] = fingerprint
                changed.append(item)
        return changed

    def _notify_error(self, operation: str, error_type: str) -> None:
        if self._on_error:
            try:
                self._on_error(self._provider, operation, error_type)
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.warning(
                    "Error callback failed for %s: %s", self._provider, exc
                )

    def _notify_reconnect(self) -> None:
        if self._on_reconnect:
            try:
                self._on_reconnect()
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.warning(
                    "Reconnect callback failed for %s: %s", self._provider, exc
                )

    def subscribe(self, builder: ExchangeWebSocketBuilder) -> None:
        sub_data = builder.get_subscription_data()
        sub_id = builder.key or self._build_sub_id(sub_data.payload)
        with self._lock:
            if sub_id in self._subscriptions:
                return
            self._subscriptions[sub_id] = sub_data
            sub_type = sub_data.payload.get("type")
            raw_symbol = sub_data.payload.get("symbol")
            if sub_type == "ticker" and raw_symbol:
                self._ticker_symbols[sub_id] = str(raw_symbol)
            elif sub_type == "candles" and raw_symbol and sub_data.payload.get("timeframe"):
                self._rest_service.candle_provider.register_series(
                    str(raw_symbol), Timeframe(str(sub_data.payload["timeframe"]))
                )

        self.app_logger.info(
            "Subscribing to %s for %s on %s",
            sub_data.payload.get("type"),
            sub_data.payload.get("symbol", "N/A"),
            self._provider,
        )
        if (
                sub_data.payload.get("type") != "ticker"
                and self._loop
                and self._loop.is_running()
        ):
            self._tasks[sub_id] = asyncio.run_coroutine_threadsafe(
                self._poll_subscription(sub_data), self._loop
            )

    def unsubscribe(self, builder: ExchangeWebSocketBuilder) -> None:
        sub_data = builder.get_subscription_data()
        sub_id = builder.key or self._build_sub_id(sub_data.payload)
        with self._lock:
            self._ticker_symbols.pop(sub_id, None)
            removed = self._subscriptions.pop(sub_id, None)

        if sub_id in self._tasks:
            self._tasks[sub_id].cancel()
            del self._tasks[sub_id]
        if removed is not None:
            self.app_logger.info(
                "Unsubscribed from %s for %s on %s",
                sub_data.payload.get("type"),
                sub_data.payload.get("symbol", "N/A"),
                self._provider,
            )

    @staticmethod
    def _build_sub_id(payload: dict[str, Any]) -> str:
        sub_id = f"{payload.get('type')}_{payload.get('symbol')}"
        if payload.get("timeframe"):
            sub_id += f"_{payload['timeframe']}"
        return sub_id
