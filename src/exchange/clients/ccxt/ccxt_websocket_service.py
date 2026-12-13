from __future__ import annotations

import asyncio
import threading
from typing import Any, Callable, ClassVar, Optional

import ccxt.pro as ccxtpro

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
from src.exchange.clients.ccxt.ccxt_config_helper import CCXTClientConfigHelper
from src.exchange.clients.ccxt.ccxt_websocket_builder import (
    CCXTExchangeWebSocketBuilder,
)
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.logging.application_logging_mixin import ApplicationLoggingMixin


class CCXTExchangeWebSocketService(ExchangeWebSocketService, ApplicationLoggingMixin):
    """Streaming service delegating live exchange feeds to CCXT Pro."""

    _SUPPORTED_PROVIDERS: ClassVar[set[ExchangeProvidersEnum]] = {
        ExchangeProvidersEnum.CCXT_BINANCE,
        ExchangeProvidersEnum.CCXT_KRAKEN,
        ExchangeProvidersEnum.CCXT_COINBASE,
        ExchangeProvidersEnum.CCXT_BYBIT,
        ExchangeProvidersEnum.CCXT_KUCOIN,
    }

    _CLASS_MAP: ClassVar[dict[ExchangeProvidersEnum, type]] = {
        ExchangeProvidersEnum.CCXT_BINANCE: ccxtpro.binance,
        ExchangeProvidersEnum.CCXT_KRAKEN: ccxtpro.kraken,
        ExchangeProvidersEnum.CCXT_COINBASE: ccxtpro.coinbase,
        ExchangeProvidersEnum.CCXT_BYBIT: ccxtpro.bybit,
        ExchangeProvidersEnum.CCXT_KUCOIN: ccxtpro.kucoin,
    }

    def __init__(
            self,
            provider: ExchangeProvidersEnum,
            credential_manager: Optional[ExchangeCredentialProvider] = None,
    ) -> None:
        self._provider: ExchangeProvidersEnum = provider
        self._credential_manager = credential_manager
        self._exchange: Optional[Any] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._tasks: dict[str, asyncio.Task] = {}
        self._subscriptions: dict[str, SubscriptionData] = {}
        self._callback: Optional[
            Callable[[str, SubscriptionVisibility, dict], None]
        ] = None
        self._is_running: bool = False
        self._override_credentials: Optional[ResolvedExchangeCredentials] = None

    def get_provider_name(self) -> str:
        return self._provider.value

    @classmethod
    def get_supported_providers(cls) -> set[ExchangeProvidersEnum]:
        return cls._SUPPORTED_PROVIDERS

    def get_websocket_url(self, visibility: SubscriptionVisibility) -> str:
        return f"ccxt://{self._provider.value}/{visibility.value}"

    def get_auth_request(self) -> dict:
        return {}

    def get_auth_handler(self) -> Optional[AuthHandler]:
        return None

    def get_heartbeat_handler(self) -> Optional[HeartbeatHandler]:
        return None

    def builder(self) -> ExchangeWebSocketBuilder:
        return CCXTExchangeWebSocketBuilder(self.get_provider_name())

    def reload_credentials(self, credentials: ResolvedExchangeCredentials) -> None:
        """Update async exchange client credentials cleanly when modified in UI."""
        self._override_credentials = credentials
        if self._loop and self._loop.is_running() and self._is_running:
            asyncio.run_coroutine_threadsafe(
                self._rebuild_exchange_async(credentials), self._loop
            )

    async def _rebuild_exchange_async(
            self, credentials: ResolvedExchangeCredentials
    ) -> None:
        if self._exchange is not None:
            try:
                await self._exchange.close()
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.debug(
                    "Error closing previous async exchange for %s: %s",
                    self._provider.value,
                    exc,
                )
        self._exchange = self._instantiate_async_exchange(credentials)
        self.app_logger.info(
            "Reloaded streaming credentials for %s", self._provider.value
        )

    def _resolve_credentials(self) -> ResolvedExchangeCredentials:
        if self._override_credentials is not None:
            return self._override_credentials
        return CCXTClientConfigHelper.resolve_credentials(
            self._provider,
            credential_manager=self._credential_manager,
            logger=self.app_logger,
        )

    def _instantiate_async_exchange(
            self, credentials: ResolvedExchangeCredentials
    ) -> Any:
        exchange_class = self._CLASS_MAP.get(self._provider)
        if exchange_class is None:
            raise ValueError(
                f"CCXT streaming does not support exchange: {self._provider}"
            )

        ccxt_config = CCXTClientConfigHelper.build_ccxt_config(credentials)
        return exchange_class(ccxt_config)

    def connect(self, callback: Callable[[str, SubscriptionVisibility, dict], None]) -> None:
        if self._is_running:
            return

        self._callback = callback
        self._is_running = True
        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name=f"CCXT-WS-{self._provider.value}",
        )
        self._thread.start()
        self.app_logger.info(
            "Started CCXT stream connection for %s", self.get_provider_name()
        )

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

        try:
            credentials = self._resolve_credentials()
            self._exchange = self._instantiate_async_exchange(credentials)
            for sub_id, sub_data in list(self._subscriptions.items()):
                if sub_id not in self._tasks:
                    self._tasks[sub_id] = self._loop.create_task(
                        self._watch_subscription(sub_data)
                    )
            self._loop.run_until_complete(self._wait_for_shutdown())
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.error(
                "CCXT WebSocket loop error for %s: %s", self._provider.value, exc
            )
            self._notify_error("loop", type(exc).__name__)
        finally:
            if self._exchange:
                self._loop.run_until_complete(self._exchange.close())
            self._loop.close()

    async def _wait_for_shutdown(self) -> None:
        while self._is_running:
            await asyncio.sleep(1)

    @staticmethod
    def _normalize_symbol(symbol: Optional[str]) -> Optional[str]:
        if symbol is None:
            return None
        return symbol.replace("_", "/").replace("-", "/")

    async def _watch_subscription(self, sub: SubscriptionData) -> None:
        payload = sub.payload
        sub_type = payload["type"]
        symbol = payload["symbol"]
        normalized_symbol = self._normalize_symbol(symbol)
        provider_name = self.get_provider_name()

        disconnected = False
        while self._is_running:
            try:
                data = None
                if sub_type == "ticker":
                    data = await self._exchange.watch_ticker(normalized_symbol)
                elif sub_type == "ohlcv":
                    timeframe = payload["timeframe"]
                    data = await self._exchange.watch_ohlcv(
                        normalized_symbol, timeframe
                    )
                elif sub_type == "balance":
                    data = await self._exchange.watch_balance()
                elif sub_type == "orders":
                    data = await self._exchange.watch_orders(normalized_symbol)

                if disconnected:
                    disconnected = False
                    self._notify_reconnect()

                if data and self._callback:
                    wrapped_data = {
                        "type": sub_type,
                        "symbol": symbol,
                        "data": data,
                    }
                    self._callback(provider_name, sub.visibility, wrapped_data)
            except Exception as exc:  # pylint: disable=broad-except
                disconnected = True
                self.app_logger.error(
                    "CCXT Watch error for %s %s %s: %s",
                    self._provider.value,
                    sub_type,
                    symbol,
                    exc,
                )
                self._notify_error(f"{sub_type}_{symbol}", type(exc).__name__)
                await asyncio.sleep(5)

    def _notify_error(self, operation: str, error_type: str) -> None:
        if self._on_error:
            try:
                self._on_error(self.get_provider_name(), operation, error_type)
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.warning(
                    "Error callback failed for %s: %s", self._provider.value, exc
                )

    def _notify_reconnect(self) -> None:
        if self._on_reconnect:
            try:
                self._on_reconnect()
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.warning(
                    "Reconnect callback failed for %s: %s", self._provider.value, exc
                )

    def subscribe(self, builder: ExchangeWebSocketBuilder) -> None:
        sub_data = builder.get_subscription_data()
        payload = sub_data.payload
        sub_id = f"{payload['type']}_{payload['symbol']}"
        if payload.get("timeframe"):
            sub_id += f"_{payload['timeframe']}"

        if sub_id not in self._subscriptions:
            self._subscriptions[sub_id] = sub_data
            self.app_logger.info(
                "Subscribing to %s for %s on %s",
                payload["type"],
                payload.get("symbol", "N/A"),
                self.get_provider_name(),
            )
            if self._loop and self._loop.is_running():
                task = asyncio.run_coroutine_threadsafe(
                    self._watch_subscription(sub_data), self._loop
                )
                self._tasks[sub_id] = task

    def unsubscribe(self, builder: ExchangeWebSocketBuilder) -> None:
        sub_data = builder.get_subscription_data()
        payload = sub_data.payload
        sub_id = f"{payload['type']}_{payload['symbol']}"
        if payload.get("timeframe"):
            sub_id += f"_{payload['timeframe']}"

        if sub_id in self._tasks:
            self._tasks[sub_id].cancel()
            del self._tasks[sub_id]
        if sub_id in self._subscriptions:
            del self._subscriptions[sub_id]
            self.app_logger.info(
                "Unsubscribed from %s for %s on %s",
                payload["type"],
                payload.get("symbol", "N/A"),
                self.get_provider_name(),
            )
