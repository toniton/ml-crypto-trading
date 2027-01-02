from __future__ import annotations

import asyncio
from concurrent.futures import Future as ConcurrentFuture
import json
import random
import threading
from typing import Any, Callable, ClassVar, Optional

from websockets.asyncio import client as ws_client

from api.interfaces.timeframe import Timeframe
from src.configuration.exchanges_config import ExchangesConfig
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
from src.exchange.clients.alpaca.alpaca_rest_service import AlpacaRestService
from src.exchange.clients.alpaca.alpaca_timeframe import AlpacaSymbol
from src.exchange.clients.alpaca.alpaca_websocket_builder import (
    AlpacaWebSocketBuilder,
)
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.logging.application_logging_mixin import ApplicationLoggingMixin


class AlpacaWebSocketService(ExchangeWebSocketService, ApplicationLoggingMixin):
    """Multiplexed WebSocket + REST polling streaming service for Alpaca Markets."""

    DEFAULT_PAPER_WS: ClassVar[str] = "wss://paper-api.alpaca.markets/stream"
    DEFAULT_LIVE_WS: ClassVar[str] = "wss://api.alpaca.markets/stream"
    DEFAULT_DATA_WS: ClassVar[str] = "wss://stream.data.alpaca.markets"
    WS_PING_INTERVAL_SEC: ClassVar[float] = 20.0
    WS_PING_TIMEOUT_SEC: ClassVar[float] = 20.0
    WS_AUTH_TIMEOUT_SEC: ClassVar[float] = 15.0
    WS_MAX_BACKOFF_SEC: ClassVar[float] = 60.0

    POLL_INTERVAL_TICKER: ClassVar[float] = 2.0
    POLL_INTERVAL_CANDLES: ClassVar[float] = 15.0
    POLL_INTERVAL_BALANCE: ClassVar[float] = 15.0
    MAX_ERROR_BACKOFF_SEC: ClassVar[float] = 30.0

    _SUPPORTED_PROVIDERS: ClassVar[set[str]] = {
        ExchangeProvidersEnum.ALPACA.value,
    }

    def __init__(
            self,
            provider: Optional[str] = None,
            credential_manager: Optional[ExchangeCredentialProvider] = None,
            rest_service: Optional[AlpacaRestService] = None,
    ) -> None:
        self._provider = (
            provider.strip().upper()
            if provider
            else ExchangeProvidersEnum.ALPACA.value
        )
        self._rest_service = rest_service or AlpacaRestService(
            provider=self._provider,
            credential_manager=credential_manager,
        )
        cfg = ExchangesConfig().alpaca
        self._paper_ws_url = cfg.paper_websocket_endpoint.rstrip("/")
        self._live_ws_url = cfg.live_websocket_endpoint.rstrip("/")
        self._data_ws_base = cfg.data_websocket_endpoint.rstrip("/")
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._shutdown_event: Optional[asyncio.Event] = None
        self._thread: Optional[threading.Thread] = None
        self._tasks: dict[str, asyncio.Future[Any] | ConcurrentFuture[Any]] = {}
        self._stream_tasks: list[asyncio.Future[Any]] = []
        self._subscriptions: dict[str, SubscriptionData] = {}
        self._ws_lock = threading.Lock()
        self._active_sockets: dict[str, Any] = {}
        self._connected_streams: set[str] = set()
        self._callback: Optional[
            Callable[[str, SubscriptionVisibility, dict[str, Any]], None]
        ] = None
        self._is_running = False

    def get_provider_name(self) -> str:
        return self._provider

    @classmethod
    def get_supported_providers(cls) -> set[str]:
        return cls._SUPPORTED_PROVIDERS

    def get_websocket_url(self, visibility: SubscriptionVisibility) -> str:
        _, _, trading_mode, data_feed = self._rest_service.get_runtime_settings()
        if visibility == SubscriptionVisibility.PRIVATE:
            return self._live_ws_url if trading_mode == "live" else self._paper_ws_url
        return f"{self._data_ws_base}/v2/{data_feed}"

    def _get_data_ws_url(self, stream_name: str, data_feed: str) -> str:
        if stream_name == "crypto":
            return f"{self._data_ws_base}/v1beta3/crypto/us"
        return f"{self._data_ws_base}/v2/{data_feed}"

    def get_auth_request(self) -> dict[str, Any]:
        return {}

    def get_auth_handler(self) -> Optional[AuthHandler]:
        return None

    def get_heartbeat_handler(self) -> Optional[HeartbeatHandler]:
        return None

    def builder(self) -> AlpacaWebSocketBuilder:
        return AlpacaWebSocketBuilder()

    def reload_credentials(self, credentials: ResolvedExchangeCredentials) -> None:
        """Forward credential updates and cleanly reconnect active Alpaca sockets."""
        self._rest_service.reload_credentials(credentials)
        with self._ws_lock:
            sockets = list(self._active_sockets.values())
        if sockets and self._loop and self._loop.is_running():
            for ws in sockets:
                asyncio.run_coroutine_threadsafe(
                    self._close_ws_quietly(ws), self._loop
                )
        self.app_logger.info("Reloaded native Alpaca stream credentials")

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
            name=f"ALPACA-STREAM-{self._provider}",
        )
        self._thread.start()
        self.app_logger.info("Started native Alpaca WebSocket and stream service")

    def disconnect(self) -> None:
        """Stop all WebSocket streams, polling tasks, and background event loop."""
        self._is_running = False
        with self._ws_lock:
            loop = self._loop
            shutdown_event = self._shutdown_event
        if loop is not None and loop.is_running() and shutdown_event is not None:
            loop.call_soon_threadsafe(shutdown_event.set)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        self.app_logger.info("Disconnected native Alpaca stream service")

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        shutdown_event = asyncio.Event()
        with self._ws_lock:
            self._loop = loop
            self._shutdown_event = shutdown_event
        try:
            if self._is_running:
                self._stream_tasks = [
                    asyncio.ensure_future(self._run_trading_ws_loop(), loop=loop),
                    asyncio.ensure_future(self._run_data_ws_loop("stock"), loop=loop),
                    asyncio.ensure_future(self._run_data_ws_loop("crypto"), loop=loop),
                ]
                with self._ws_lock:
                    initial_subs = list(self._subscriptions.items())
                for sub_id, sub_data in initial_subs:
                    self._tasks[sub_id] = asyncio.ensure_future(
                        self._poll_subscription(sub_data), loop=loop
                    )
                loop.run_until_complete(self._wait_for_shutdown(shutdown_event))
        finally:
            loop.close()
            with self._ws_lock:
                self._loop = None
                self._shutdown_event = None

    async def _wait_for_shutdown(self, shutdown_event: asyncio.Event) -> None:
        if self._is_running:
            await shutdown_event.wait()
        await self._shutdown_async()

    async def _shutdown_async(self) -> None:
        with self._ws_lock:
            sockets = list(self._active_sockets.values())
            self._active_sockets.clear()
            self._connected_streams.clear()
        if sockets:
            try:
                await asyncio.wait_for(
                    asyncio.gather(
                        *(self._close_ws_quietly(ws) for ws in sockets),
                        return_exceptions=True,
                    ),
                    timeout=2.0,
                )
            except asyncio.TimeoutError:
                self.app_logger.debug("Timed out closing Alpaca WebSocket connections")

        pending_tasks: list[asyncio.Future[Any]] = list(self._stream_tasks)
        self._stream_tasks.clear()
        with self._ws_lock:
            poll_tasks = list(self._tasks.values())
            self._tasks.clear()
        for task in poll_tasks:
            if isinstance(task, asyncio.Future):
                pending_tasks.append(task)
            else:
                task.cancel()

        for task in pending_tasks:
            if not task.done():
                task.cancel()
        if pending_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending_tasks, return_exceptions=True),
                    timeout=3.0,
                )
            except asyncio.TimeoutError:
                self.app_logger.debug("Timed out waiting for Alpaca tasks to cancel")

    def _collect_symbols_for_stream(self, stream_name: str) -> list[str]:
        symbols: list[str] = []
        target_class = "crypto" if stream_name == "crypto" else "us_equity"
        with self._ws_lock:
            subs = list(self._subscriptions.values())
        for sub in subs:
            if sub.payload.get("type") not in ("ticker", "candles"):
                continue
            raw_symbol = sub.payload.get("symbol")
            if not raw_symbol:
                continue
            resolved = self._rest_service.resolve_asset_class(str(raw_symbol))
            if resolved != target_class:
                continue
            if (
                    sub.payload.get("type") == "candles"
                    and sub.payload.get("timeframe") != Timeframe.MIN1.value
            ):
                continue
            api_sym = AlpacaSymbol.to_api_symbol(str(raw_symbol), resolved)
            if api_sym not in symbols:
                symbols.append(api_sym)
        return symbols

    def _has_order_subscriptions(self) -> bool:
        with self._ws_lock:
            return any(
                sub.payload.get("type") == "orders"
                for sub in self._subscriptions.values()
            )

    def _matching_canonical_symbols(
            self, api_symbol: str, sub_type: str, timeframe_value: Optional[str] = None
    ) -> list[str]:
        canonical_in = AlpacaSymbol.to_canonical_symbol(api_symbol)
        matches: list[str] = []
        with self._ws_lock:
            subs = list(self._subscriptions.values())
        for sub in subs:
            if sub.payload.get("type") != sub_type:
                continue
            if timeframe_value and sub.payload.get("timeframe") != timeframe_value:
                continue
            raw_symbol = sub.payload.get("symbol")
            if raw_symbol and AlpacaSymbol.to_canonical_symbol(str(raw_symbol)) == canonical_in:
                matches.append(str(raw_symbol))
        return matches

    async def _ensure_symbol_classes_discovered(self) -> None:
        with self._ws_lock:
            subs = list(self._subscriptions.values())
        symbols: list[str] = []
        for sub in subs:
            if not self._is_data_ws_subscription(sub.payload):
                continue
            raw_symbol = sub.payload.get("symbol")
            if raw_symbol and str(raw_symbol) not in symbols:
                symbols.append(str(raw_symbol))
        for symbol in symbols:
            await asyncio.to_thread(self._rest_service.discover_asset_class, symbol)

    @staticmethod
    def _is_data_ws_subscription(payload: dict[str, Any]) -> bool:
        sub_type = payload.get("type")
        if sub_type == "ticker":
            return True
        return sub_type == "candles" and payload.get("timeframe") == Timeframe.MIN1.value

    async def _authenticate_trading_socket(
            self, websocket: Any, api_key: str, secret_key: str
    ) -> None:
        await websocket.send(
            json.dumps(
                {
                    "action": "auth",
                    "key": api_key,
                    "secret": secret_key,
                }
            )
        )
        while self._is_running:
            raw_message = await asyncio.wait_for(
                websocket.recv(), timeout=self.WS_AUTH_TIMEOUT_SEC
            )
            frame = self._decode_json_frame(raw_message)
            if (
                    isinstance(frame, dict)
                    and frame.get("stream") == "authorization"
                    and isinstance(frame.get("data"), dict)
            ):
                status = str(frame["data"].get("status") or "")
                authorized = status.lower() == "authorized"
                self._notify_auth_result(
                    authenticated=authorized,
                    code=0 if authorized else 401,
                    message=status,
                )
                if authorized:
                    return
                raise RuntimeError(
                    f"Alpaca trading WS authorization failed: "
                    f"{status or 'unauthorized'}"
                )
            self._handle_trading_frame(raw_message)
        raise RuntimeError("Alpaca trading WS stopped before authorization completed")

    async def _wait_for_data_ws_status(
            self, websocket: Any, expected_msg: str
    ) -> None:
        phase = "auth" if expected_msg == "authenticated" else "connect"
        while self._is_running:
            raw_message = await asyncio.wait_for(
                websocket.recv(), timeout=self.WS_AUTH_TIMEOUT_SEC
            )
            payload = self._decode_json_frame(raw_message)
            items = payload if isinstance(payload, list) else [payload]
            for item in items:
                if not isinstance(item, dict):
                    continue
                msg_type = item.get("T")
                if msg_type == "success":
                    if str(item.get("msg") or "").lower() == expected_msg:
                        return
                    continue
                if msg_type == "error":
                    err_code = str(item.get("code") or f"{phase}_error")
                    self.app_logger.warning(
                        "Alpaca data WS %s error [%s]: %s",
                        phase,
                        err_code,
                        item.get("msg"),
                    )
                    self._notify_error("data_ws", err_code)
                    raise RuntimeError(
                        f"Alpaca data WS {phase} error: {item.get('msg')}"
                    )
        raise RuntimeError(
            f"Alpaca data WS stopped before {expected_msg} handshake completed"
        )

    async def _authenticate_data_socket(
            self, websocket: Any, api_key: str, secret_key: str
    ) -> None:
        await self._wait_for_data_ws_status(websocket, "connected")
        await websocket.send(
            json.dumps(
                {
                    "action": "auth",
                    "key": api_key,
                    "secret": secret_key,
                }
            )
        )
        await self._wait_for_data_ws_status(websocket, "authenticated")

    async def _run_trading_ws_loop(self) -> None:
        attempt = 0
        was_disconnected = False
        while self._is_running:
            if not self._has_order_subscriptions():
                await asyncio.sleep(1.0)
                continue
            api_key, secret_key, trading_mode, _ = (
                self._rest_service.get_runtime_settings()
            )
            if not api_key or not secret_key:
                await asyncio.sleep(2.0)
                continue
            ws_url = (
                self._live_ws_url if trading_mode == "live" else self._paper_ws_url
            )
            try:
                async with ws_client.connect(
                        ws_url,
                        ping_interval=self.WS_PING_INTERVAL_SEC,
                        ping_timeout=self.WS_PING_TIMEOUT_SEC,
                ) as websocket:
                    await self._authenticate_trading_socket(
                        websocket, api_key, secret_key
                    )
                    attempt = 0
                    with self._ws_lock:
                        self._active_sockets["trading"] = websocket
                        self._connected_streams.add("trading")
                    if was_disconnected:
                        self._notify_reconnect()
                    was_disconnected = False
                    await websocket.send(
                        json.dumps(
                            {
                                "action": "listen",
                                "data": {"streams": ["trade_updates"]},
                            }
                        )
                    )
                    async for raw_message in websocket:
                        if not self._is_running:
                            break
                        self._handle_trading_frame(raw_message)
            except Exception as exc:  # pylint: disable=broad-except
                attempt += 1
                was_disconnected = True
                self.app_logger.warning("Alpaca trading WS closed: %s", exc)
                self._notify_error("trading_ws", type(exc).__name__)
                await asyncio.sleep(self._compute_ws_backoff(attempt))
            finally:
                with self._ws_lock:
                    self._active_sockets.pop("trading", None)
                    self._connected_streams.discard("trading")

    async def _run_data_ws_loop(self, stream_name: str) -> None:
        attempt = 0
        was_disconnected = False
        while self._is_running:
            await self._ensure_symbol_classes_discovered()
            symbols = self._collect_symbols_for_stream(stream_name)
            if not symbols:
                await asyncio.sleep(1.0)
                continue
            api_key, secret_key, _, data_feed = (
                self._rest_service.get_runtime_settings()
            )
            if not api_key or not secret_key:
                await asyncio.sleep(2.0)
                continue
            ws_url = self._get_data_ws_url(stream_name, data_feed)
            try:
                async with ws_client.connect(
                        ws_url,
                        ping_interval=self.WS_PING_INTERVAL_SEC,
                        ping_timeout=self.WS_PING_TIMEOUT_SEC,
                ) as websocket:
                    await self._authenticate_data_socket(
                        websocket, api_key, secret_key
                    )
                    attempt = 0
                    with self._ws_lock:
                        self._active_sockets[stream_name] = websocket
                        self._connected_streams.add(stream_name)
                    if was_disconnected:
                        self._notify_reconnect()
                    was_disconnected = False
                    await websocket.send(
                        json.dumps(
                            {
                                "action": "subscribe",
                                "trades": symbols,
                                "quotes": symbols,
                                "bars": symbols,
                            }
                        )
                    )
                    async for raw_message in websocket:
                        if not self._is_running:
                            break
                        self._handle_data_frame(raw_message)
            except Exception as exc:  # pylint: disable=broad-except
                attempt += 1
                was_disconnected = True
                self.app_logger.warning(
                    "Alpaca %s data WS closed: %s", stream_name, exc
                )
                self._notify_error(f"{stream_name}_ws", type(exc).__name__)
                await asyncio.sleep(self._compute_ws_backoff(attempt))
            finally:
                with self._ws_lock:
                    self._active_sockets.pop(stream_name, None)
                    self._connected_streams.discard(stream_name)

    def _decode_json_frame(self, raw_message: str | bytes) -> Any:
        try:
            text = (
                raw_message.decode("utf-8")
                if isinstance(raw_message, bytes)
                else raw_message
            )
            return json.loads(text)
        except (UnicodeDecodeError, ValueError, TypeError) as exc:
            self.app_logger.debug("Ignoring malformed Alpaca WS frame: %s", exc)
            return None

    def _handle_trading_frame(self, raw_message: str | bytes) -> None:
        frame = self._decode_json_frame(raw_message)
        if not isinstance(frame, dict):
            return

        stream = frame.get("stream")
        data = frame.get("data")
        if stream == "authorization" and isinstance(data, dict):
            authorized = str(data.get("status") or "").lower() == "authorized"
            self._notify_auth_result(
                authenticated=authorized,
                code=0 if authorized else 401,
                message=str(data.get("status") or ""),
            )
            return

        if stream != "trade_updates" or not isinstance(data, dict):
            return

        order_payload = data.get("order")
        if not isinstance(order_payload, dict) or not self._callback:
            return

        raw_symbol = str(order_payload.get("symbol") or "")
        for target_symbol in self._matching_canonical_symbols(raw_symbol, "orders"):
            wrapped = {
                "type": "orders",
                "symbol": target_symbol,
                "timeframe": None,
                "data": frame,
            }
            self._callback(self._provider, SubscriptionVisibility.PRIVATE, wrapped)

        event_name = str(data.get("event") or "").lower()
        if event_name in ("fill", "partial_fill"):
            self._trigger_balance_refresh()

    def _handle_data_frame(self, raw_message: str | bytes) -> None:
        payload = self._decode_json_frame(raw_message)
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if not isinstance(item, dict):
                continue
            msg_type = item.get("T")
            if msg_type == "error":
                err_code = str(item.get("code") or "ws_error")
                self.app_logger.warning(
                    "Alpaca data WS error [%s]: %s", err_code, item.get("msg")
                )
                self._notify_error("data_ws", err_code)
                continue
            if msg_type == "success":
                continue

            api_symbol = str(item.get("S") or "")
            if not api_symbol or not self._callback:
                continue

            if msg_type in ("t", "q", "b"):
                for target_symbol in self._matching_canonical_symbols(
                        api_symbol, "ticker"
                ):
                    wrapped = {
                        "type": "ticker",
                        "symbol": target_symbol,
                        "timeframe": None,
                        "data": item,
                    }
                    self._callback(
                        self._provider, SubscriptionVisibility.PUBLIC, wrapped
                    )

            if msg_type == "b":
                for target_symbol in self._matching_canonical_symbols(
                        api_symbol, "candles", timeframe_value=Timeframe.MIN1.value
                ):
                    wrapped_bar = {
                        "type": "candles",
                        "symbol": target_symbol,
                        "timeframe": Timeframe.MIN1.value,
                        "data": item,
                    }
                    self._callback(
                        self._provider, SubscriptionVisibility.PUBLIC, wrapped_bar
                    )

    def _trigger_balance_refresh(self) -> None:
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self._refresh_balance_once(), self._loop
            )

    async def _refresh_balance_once(self) -> None:
        if not self._callback or not self._rest_service.has_private_credentials():
            return
        try:
            builder = self._rest_service.builder().account_balance()
            data = await asyncio.to_thread(self._rest_service.execute_raw, builder)
            if data and self._callback:
                wrapped = {
                    "type": "balance",
                    "symbol": None,
                    "timeframe": None,
                    "data": data,
                }
                self._callback(self._provider, SubscriptionVisibility.PRIVATE, wrapped)
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.debug(
                "Immediate Alpaca balance refresh failed: %s", exc
            )

    async def _poll_subscription(self, sub: SubscriptionData) -> None:
        payload = sub.payload
        sub_type = payload["type"]
        raw_symbol = payload.get("symbol")
        timeframe_name = payload.get("timeframe")
        interval = {
            "ticker": self.POLL_INTERVAL_TICKER,
            "candles": self.POLL_INTERVAL_CANDLES,
            "balance": self.POLL_INTERVAL_BALANCE,
        }.get(sub_type, 5.0)
        if sub_type == "orders":
            return

        consecutive_errors = 0
        while self._is_running:
            try:
                if not self._rest_service.has_private_credentials():
                    await asyncio.sleep(self.POLL_INTERVAL_BALANCE)
                    continue

                if self._should_skip_poll(sub_type, raw_symbol, timeframe_name):
                    await asyncio.sleep(interval)
                    continue

                data = await asyncio.to_thread(
                    self._fetch_poll_payload,
                    sub_type,
                    raw_symbol,
                    timeframe_name,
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
                    "Alpaca poll error for %s %s: %s",
                    sub_type,
                    raw_symbol,
                    exc,
                )
                self._notify_error(f"{sub_type}_{raw_symbol}", type(exc).__name__)
                backoff = min(self.MAX_ERROR_BACKOFF_SEC, 5.0 * consecutive_errors)
                await asyncio.sleep(backoff)

    def _should_skip_poll(
            self,
            sub_type: str,
            raw_symbol: Optional[str],
            timeframe_name: Optional[str],
    ) -> bool:
        if sub_type == "ticker" and raw_symbol:
            asset_class = self._rest_service.resolve_asset_class(raw_symbol)
            stream_name = "crypto" if asset_class == "crypto" else "stock"
            with self._ws_lock:
                return stream_name in self._connected_streams
        if (
                sub_type == "candles"
                and raw_symbol
                and timeframe_name == Timeframe.MIN1.value
        ):
            asset_class = self._rest_service.resolve_asset_class(raw_symbol)
            stream_name = "crypto" if asset_class == "crypto" else "stock"
            with self._ws_lock:
                return stream_name in self._connected_streams
        return False

    def _fetch_poll_payload(
            self,
            sub_type: str,
            raw_symbol: Optional[str],
            timeframe_name: Optional[str],
    ) -> Any:
        if sub_type == "ticker" and raw_symbol:
            builder = self._rest_service.builder().market_data(raw_symbol)
            return self._rest_service.execute_raw(builder)
        if sub_type == "candles" and raw_symbol and timeframe_name:
            timeframe = Timeframe(timeframe_name)
            builder = self._rest_service.builder().candles(
                raw_symbol, timeframe, limit=5
            )
            return self._rest_service.execute_raw(builder)
        if sub_type == "balance":
            builder = self._rest_service.builder().account_balance()
            return self._rest_service.execute_raw(builder)
        return None

    def _compute_ws_backoff(self, attempt: int) -> float:
        base = min(self.WS_MAX_BACKOFF_SEC, 2.0 * (2 ** max(attempt - 1, 0)))
        return base + random.uniform(0.0, 1.0)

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

    def _notify_auth_result(
            self, authenticated: bool, code: int, message: str
    ) -> None:
        if self._on_auth_result:
            try:
                self._on_auth_result(self._provider, authenticated, code, message)
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.warning(
                    "Auth callback failed for %s: %s", self._provider, exc
                )

    @staticmethod
    async def _close_ws_quietly(websocket: Any) -> None:
        try:
            await websocket.close()
        except Exception:  # pylint: disable=broad-except
            pass

    def subscribe(self, builder: ExchangeWebSocketBuilder) -> None:
        sub_data = builder.get_subscription_data()
        sub_id = builder.key or self._build_sub_id(sub_data.payload)
        with self._ws_lock:
            if sub_id in self._subscriptions:
                return
            self._subscriptions[sub_id] = sub_data
        self.app_logger.info(
            "Subscribing to %s for %s on %s",
            sub_data.payload.get("type"),
            sub_data.payload.get("symbol", "N/A"),
            self._provider,
        )
        if (
                sub_data.payload.get("type") != "orders"
                and self._loop
                and self._loop.is_running()
        ):
            self._tasks[sub_id] = asyncio.run_coroutine_threadsafe(
                self._poll_subscription(sub_data), self._loop
            )
        if self._is_data_ws_subscription(sub_data.payload):
            self._trigger_data_resubscribe(sub_data.payload.get("symbol"))

    def _trigger_data_resubscribe(self, raw_symbol: Optional[str]) -> None:
        if not raw_symbol or not self._loop or not self._loop.is_running():
            return
        asset_class = self._rest_service.resolve_asset_class(str(raw_symbol))
        stream_name = "crypto" if asset_class == "crypto" else "stock"
        with self._ws_lock:
            active_ws = self._active_sockets.get(stream_name)
        if active_ws is not None:
            api_sym = AlpacaSymbol.to_api_symbol(str(raw_symbol), asset_class)
            frame = {
                "action": "subscribe",
                "trades": [api_sym],
                "quotes": [api_sym],
                "bars": [api_sym],
            }
            asyncio.run_coroutine_threadsafe(
                self._send_ws_frame(active_ws, frame), self._loop
            )

    def _trigger_data_unsubscribe(self, raw_symbol: Optional[str]) -> None:
        if not raw_symbol or not self._loop or not self._loop.is_running():
            return
        asset_class = self._rest_service.resolve_asset_class(str(raw_symbol))
        stream_name = "crypto" if asset_class == "crypto" else "stock"
        api_sym = AlpacaSymbol.to_api_symbol(str(raw_symbol), asset_class)
        if api_sym in self._collect_symbols_for_stream(stream_name):
            return
        with self._ws_lock:
            active_ws = self._active_sockets.get(stream_name)
            loop = self._loop
        if active_ws is not None and loop is not None and loop.is_running():
            frame = {
                "action": "unsubscribe",
                "trades": [api_sym],
                "quotes": [api_sym],
                "bars": [api_sym],
            }
            asyncio.run_coroutine_threadsafe(
                self._send_ws_frame(active_ws, frame), loop
            )

    def _trigger_trading_unsubscribe(self) -> None:
        if self._has_order_subscriptions():
            return
        with self._ws_lock:
            active_ws = self._active_sockets.get("trading")
            loop = self._loop
        if active_ws is not None and loop is not None and loop.is_running():
            frame = {"action": "listen", "data": {"streams": []}}
            asyncio.run_coroutine_threadsafe(
                self._send_ws_frame(active_ws, frame), loop
            )

    async def _send_ws_frame(self, websocket: Any, frame: dict[str, Any]) -> None:
        try:
            await websocket.send(json.dumps(frame))
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.debug("Failed to send Alpaca WS frame: %s", exc)

    def unsubscribe(self, builder: ExchangeWebSocketBuilder) -> None:
        sub_data = builder.get_subscription_data()
        sub_id = builder.key or self._build_sub_id(sub_data.payload)
        with self._ws_lock:
            task = self._tasks.pop(sub_id, None)
            loop = self._loop
            removed = self._subscriptions.pop(sub_id, None)
        if task is not None:
            if isinstance(task, asyncio.Future) and loop is not None and loop.is_running():
                loop.call_soon_threadsafe(task.cancel)
            else:
                task.cancel()
        if removed is not None:
            if self._is_data_ws_subscription(removed.payload):
                self._trigger_data_unsubscribe(removed.payload.get("symbol"))
            elif removed.payload.get("type") == "orders":
                self._trigger_trading_unsubscribe()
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
