from __future__ import annotations

import asyncio
import json
import random
import threading
import time
from typing import Any, Callable, ClassVar, Optional
from urllib.parse import urlparse

from websockets.asyncio import client as ws_client
from websockets.exceptions import InvalidStatus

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
from src.exchange.clients.revolutx.revolutx_rest_service import RevolutXRestService
from src.exchange.clients.revolutx.revolutx_signer import (
    RevolutXSigner,
    RevolutXSigningPayload,
)
from src.exchange.clients.revolutx.revolutx_timeframe import RevolutXSymbol
from src.exchange.clients.revolutx.revolutx_websocket_builder import (
    RevolutXWebSocketBuilder,
)
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.logging.application_logging_mixin import ApplicationLoggingMixin


class RevolutXWebSocketService(ExchangeWebSocketService, ApplicationLoggingMixin):
    """Native WebSocket (tickers) + REST polling streaming adapter for Revolut X."""

    DEFAULT_WS_ENDPOINT: ClassVar[str] = "wss://revx.revolut.com/api/ws/1.0"
    WS_PING_INTERVAL_SEC: ClassVar[float] = 10.0
    WS_PING_TIMEOUT_SEC: ClassVar[float] = 10.0
    WS_MAX_BACKOFF_SEC: ClassVar[float] = 60.0
    WS_FALLBACK_GRACE_SEC: ClassVar[float] = 1.5
    RATE_LIMIT_BASE_BACKOFF_SEC: ClassVar[float] = 5.0

    POLL_INTERVAL_TICKER: ClassVar[float] = 2.0
    POLL_INTERVAL_ORDERS: ClassVar[float] = 5.0
    POLL_INTERVAL_CANDLES: ClassVar[float] = 15.0
    POLL_INTERVAL_BALANCE: ClassVar[float] = 15.0
    MAX_ERROR_BACKOFF_SEC: ClassVar[float] = 30.0
    ORDER_LOOKBACK_MS: ClassVar[int] = 60_000

    _SUPPORTED_PROVIDERS: ClassVar[set[str]] = {
        ExchangeProvidersEnum.REVOLUT_X.value,
    }

    def __init__(
            self,
            provider: Optional[str] = None,
            credential_manager: Optional[ExchangeCredentialProvider] = None,
            rest_service: Optional[RevolutXRestService] = None,
    ) -> None:
        self._provider = (
            provider.strip().upper()
            if provider
            else ExchangeProvidersEnum.REVOLUT_X.value
        )
        self._rest_service = rest_service or RevolutXRestService(
            provider=self._provider,
            credential_manager=credential_manager,
        )
        ws_endpoint = ExchangesConfig().revolut_x.websocket_endpoint
        self._websocket_url = (ws_endpoint or self.DEFAULT_WS_ENDPOINT).strip()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._tasks: dict[str, asyncio.Future[Any]] = {}
        self._ws_task: Optional[asyncio.Future[Any]] = None
        self._ticker_fallback_task: Optional[asyncio.Future[Any]] = None
        self._shutdown_event: Optional[asyncio.Event] = None
        self._loop_ready = threading.Event()
        self._subscriptions: dict[str, SubscriptionData] = {}
        self._ticker_subscriptions: dict[str, tuple[str, str]] = {}
        self._ws_lock = threading.Lock()
        self._active_ws: Optional[Any] = None
        self._ws_connected: bool = False
        self._ws_scope_rejected: bool = False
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
        return self._websocket_url

    def get_auth_request(self) -> dict[str, Any]:
        return {}

    def get_auth_handler(self) -> Optional[AuthHandler]:
        return None

    def get_heartbeat_handler(self) -> Optional[HeartbeatHandler]:
        return None

    def builder(self) -> RevolutXWebSocketBuilder:
        return RevolutXWebSocketBuilder()

    def reload_credentials(self, credentials: ResolvedExchangeCredentials) -> None:
        """Forward runtime credential updates and trigger a clean WS reconnect."""
        self._rest_service.reload_credentials(credentials)
        with self._ws_lock:
            self._ws_scope_rejected = False
            active_ws = self._active_ws
        if active_ws is not None and self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self._close_ws_quietly(active_ws), self._loop
            )
        self.app_logger.info("Reloaded native Revolut X stream credentials")

    def connect(
            self,
            callback: Callable[[str, SubscriptionVisibility, dict[str, Any]], None],
    ) -> None:
        if self._is_running:
            return
        self._callback = callback
        self._is_running = True
        self._loop_ready.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            daemon=True,
            name=f"REVOLUTX-STREAM-{self._provider}",
        )
        self._thread.start()
        self._loop_ready.wait(timeout=2.0)
        self.app_logger.info("Started native Revolut X WebSocket and stream service")

    def disconnect(self) -> None:
        """Stop WebSocket streaming, background polling tasks, and event loop thread."""
        self._is_running = False
        with self._ws_lock:
            active_ws = self._active_ws
            self._active_ws = None
            self._ws_connected = False
        loop = self._loop
        shutdown_event = self._shutdown_event
        if loop and loop.is_running():
            if active_ws is not None:
                asyncio.run_coroutine_threadsafe(
                    self._close_ws_quietly(active_ws), loop
                )
            if shutdown_event is not None:
                loop.call_soon_threadsafe(shutdown_event.set)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5)
        self.app_logger.info("Disconnected native Revolut X stream service")

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._shutdown_event = asyncio.Event()
        self._ws_task = asyncio.ensure_future(
            self._run_ws_loop(), loop=self._loop
        )
        self._ticker_fallback_task = asyncio.ensure_future(
            self._run_ticker_fallback_loop(), loop=self._loop
        )
        for sub_id, sub_data in list(self._subscriptions.items()):
            if sub_data.payload.get("type") == "ticker":
                continue
            task = asyncio.ensure_future(
                self._poll_subscription(sub_data), loop=self._loop
            )
            self._tasks[sub_id] = task
        self._loop_ready.set()
        try:
            self._loop.run_until_complete(self._wait_for_shutdown())
        finally:
            self._loop.run_until_complete(self._shutdown_tasks())
            self._loop.close()
            self._loop = None
            self._shutdown_event = None

    async def _wait_for_shutdown(self) -> None:
        if self._is_running and self._shutdown_event is not None:
            await self._shutdown_event.wait()

    async def _shutdown_tasks(self) -> None:
        with self._ws_lock:
            active_ws = self._active_ws
            self._active_ws = None
            self._ws_connected = False
        if active_ws is not None:
            await self._close_ws_quietly(active_ws)
        if self._loop is not None:
            current_task = asyncio.current_task(loop=self._loop)
            pending = [
                task
                for task in asyncio.all_tasks(self._loop)
                if task is not current_task and not task.done()
            ]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        self._tasks.clear()
        self._ws_task = None
        self._ticker_fallback_task = None

    async def _sleep_interruptible(self, seconds: float) -> None:
        if self._shutdown_event is None:
            await asyncio.sleep(seconds)
            return
        if self._shutdown_event.is_set() or not self._is_running:
            return
        try:
            await asyncio.wait_for(self._shutdown_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    def _build_ws_auth_headers(self) -> Optional[dict[str, str]]:
        api_key, secret_key = self._rest_service.get_credentials_pair()
        if not api_key or not secret_key:
            return None
        request_path = urlparse(self._websocket_url).path or "/api/ws/1.0"
        payload = RevolutXSigningPayload(method="GET", request_path=request_path)
        return RevolutXSigner.sign_headers(
            api_key=api_key,
            secret_key_pem=secret_key,
            payload=payload,
        )

    async def _run_ws_loop(self) -> None:
        attempt = 0
        was_disconnected = False
        while self._is_running:
            with self._ws_lock:
                has_tickers = bool(self._ticker_subscriptions)
                scope_rejected = self._ws_scope_rejected
            if not has_tickers or scope_rejected:
                await self._sleep_interruptible(1.0)
                continue

            headers = self._build_ws_auth_headers()
            if headers is None:
                await self._sleep_interruptible(2.0)
                continue

            try:
                async with ws_client.connect(
                        self._websocket_url,
                        additional_headers=headers,
                        ping_interval=self.WS_PING_INTERVAL_SEC,
                        ping_timeout=self.WS_PING_TIMEOUT_SEC,
                ) as websocket:
                    attempt = 0
                    await self._consume_ws_session(websocket, was_disconnected)
                    was_disconnected = False
            except InvalidStatus as exc:
                self._mark_ws_disconnected()
                if exc.response.status_code == 403:
                    with self._ws_lock:
                        self._ws_scope_rejected = True
                    self.app_logger.warning(
                        "Revolut X WebSocket rejected with HTTP 403 (missing ws.md.read "
                        "scope); continuing with REST ticker fallback"
                    )
                    self._notify_error("ws_connect", "HTTP403")
                    continue
                attempt += 1
                was_disconnected = True
                self.app_logger.error("Revolut X WebSocket HTTP error: %s", exc)
                self._notify_error("ws_connect", type(exc).__name__)
                await self._sleep_interruptible(self._compute_ws_backoff(attempt))
            except asyncio.CancelledError:
                self._mark_ws_disconnected()
                raise
            except Exception as exc:  # pylint: disable=broad-except
                self._mark_ws_disconnected()
                attempt += 1
                was_disconnected = True
                self.app_logger.warning("Revolut X WebSocket connection closed: %s", exc)
                self._notify_error("ws_connect", type(exc).__name__)
                await self._sleep_interruptible(self._compute_ws_backoff(attempt))

    def _mark_ws_disconnected(self) -> None:
        with self._ws_lock:
            self._ws_connected = False
            self._active_ws = None

    def _compute_ws_backoff(self, attempt: int) -> float:
        base = min(self.WS_MAX_BACKOFF_SEC, 2.0 * (2 ** max(attempt - 1, 0)))
        return base + random.uniform(0.0, 1.0)

    async def _consume_ws_session(
            self, websocket: Any, was_disconnected: bool
    ) -> None:
        with self._ws_lock:
            self._active_ws = websocket
            self._ws_connected = True
            pending = list(self._ticker_subscriptions.items())
        if was_disconnected:
            self._notify_reconnect()

        for ws_sub_id, (_, raw_symbol) in pending:
            frame = self._build_ws_subscribe_frame(ws_sub_id, raw_symbol)
            await websocket.send(json.dumps(frame))

        try:
            async for raw_message in websocket:
                if not self._is_running:
                    break
                self._handle_ws_frame(raw_message)
        finally:
            self._mark_ws_disconnected()

    def _handle_ws_frame(self, raw_message: str | bytes) -> None:
        try:
            text = (
                raw_message.decode("utf-8")
                if isinstance(raw_message, bytes)
                else raw_message
            )
            frame = json.loads(text)
        except (UnicodeDecodeError, ValueError, TypeError) as exc:
            self.app_logger.debug("Ignoring malformed Revolut X WS frame: %s", exc)
            return

        if not isinstance(frame, dict):
            return

        metadata = frame.get("metadata")
        meta = metadata if isinstance(metadata, dict) else {}
        data = frame.get("data")
        msg_type = meta.get("type")
        channel = meta.get("channel")

        if msg_type == "subscription_ack":
            ack_status = data.get("status") if isinstance(data, dict) else None
            self.app_logger.debug(
                "Revolut X WS subscription_ack (%s): %s", channel, ack_status
            )
            return

        if "code" in frame:
            err_code = str(frame.get("code") or "ws_error")
            self.app_logger.warning(
                "Revolut X WS application error [%s]: %s",
                err_code,
                frame.get("message"),
            )
            self._notify_error(str(frame.get("channel") or "tickers"), err_code)
            return

        if channel == "tickers" and msg_type == "resync":
            reason = data.get("reason") if isinstance(data, dict) else None
            self.app_logger.warning("Revolut X WS ticker resync (%s)", reason)
            return

        if channel == "tickers" and msg_type == "snapshot" and isinstance(data, dict):
            raw_symbol = self._resolve_ticker_symbol(data)
            if raw_symbol and self._callback:
                wrapped = {
                    "type": "ticker",
                    "symbol": raw_symbol,
                    "timeframe": None,
                    "data": frame,
                }
                self._callback(self._provider, SubscriptionVisibility.PUBLIC, wrapped)

    def _resolve_ticker_symbol(self, data: dict[str, Any]) -> Optional[str]:
        ws_sub_id = data.get("subscription_id")
        incoming_symbol = data.get("symbol")
        canonical_in = (
            RevolutXSymbol.to_canonical_symbol(str(incoming_symbol))
            if incoming_symbol
            else None
        )
        with self._ws_lock:
            if ws_sub_id and str(ws_sub_id) in self._ticker_subscriptions:
                return self._ticker_subscriptions[str(ws_sub_id)][1]
            if canonical_in:
                for _, raw_symbol in self._ticker_subscriptions.values():
                    if RevolutXSymbol.to_canonical_symbol(raw_symbol) == canonical_in:
                        return raw_symbol
        return None

    @staticmethod
    def _build_ws_subscribe_frame(ws_sub_id: str, raw_symbol: str) -> dict[str, Any]:
        return {
            "action": "subscribe",
            "args": {
                "channel": "tickers",
                "symbols": RevolutXSymbol.to_api_symbol(raw_symbol),
                "subscription_id": ws_sub_id,
            },
        }

    @staticmethod
    def _build_ws_unsubscribe_frame(ws_sub_id: str) -> dict[str, Any]:
        return {
            "action": "unsubscribe",
            "args": {
                "channel": "tickers",
                "subscription_id": ws_sub_id,
            },
        }

    @staticmethod
    def _build_ws_sub_id(raw_symbol: str) -> str:
        return f"ticker-{RevolutXSymbol.to_api_symbol(raw_symbol)}"

    async def _send_ws_frame(self, websocket: Any, frame: dict[str, Any]) -> None:
        try:
            await websocket.send(json.dumps(frame))
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.debug("Failed to send Revolut X WS frame: %s", exc)

    @staticmethod
    async def _close_ws_quietly(websocket: Any) -> None:
        try:
            await websocket.close()
        except Exception:  # pylint: disable=broad-except
            pass

    async def _run_ticker_fallback_loop(self) -> None:
        consecutive_errors = 0
        ws_grace_applied = False
        while self._is_running:
            try:
                with self._ws_lock:
                    raw_symbols = [
                        raw_sym for _, raw_sym in self._ticker_subscriptions.values()
                    ]
                    ws_live = self._ws_connected
                    scope_rejected = self._ws_scope_rejected

                if not raw_symbols or ws_live:
                    if ws_live:
                        ws_grace_applied = False
                    await self._sleep_interruptible(self.POLL_INTERVAL_TICKER)
                    continue

                if (
                        not ws_grace_applied
                        and not scope_rejected
                        and self._rest_service.has_private_credentials()
                ):
                    ws_grace_applied = True
                    await self._sleep_interruptible(self.WS_FALLBACK_GRACE_SEC)
                    with self._ws_lock:
                        if not self._is_running or self._ws_connected:
                            continue

                payload = await asyncio.to_thread(
                    self._fetch_batched_tickers, raw_symbols
                )
                if consecutive_errors > 0:
                    consecutive_errors = 0
                    self._notify_reconnect()

                self._dispatch_batched_tickers(payload, raw_symbols)
                await self._sleep_interruptible(self.POLL_INTERVAL_TICKER)
            except asyncio.CancelledError:
                return
            except Exception as exc:  # pylint: disable=broad-except
                consecutive_errors += 1
                self.app_logger.error("Revolut X batched ticker poll error: %s", exc)
                self._notify_error("ticker_batch", type(exc).__name__)
                backoff = self._compute_poll_backoff(exc, consecutive_errors)
                await self._sleep_interruptible(backoff)

    def _fetch_batched_tickers(self, raw_symbols: list[str]) -> Any:
        builder = self._rest_service.builder().market_data_batch(raw_symbols)
        return self._rest_service.execute_raw(builder)

    def _dispatch_batched_tickers(
            self, payload: Any, raw_symbols: list[str]
    ) -> None:
        if not payload or not self._callback:
            return
        if isinstance(payload, dict):
            items = payload.get("data", [])
            metadata = payload.get("metadata") or {}
        elif isinstance(payload, list):
            items = payload
            metadata = {}
        else:
            return

        by_canonical: dict[str, dict[str, Any]] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            item_symbol = item.get("symbol")
            if item_symbol:
                canonical = RevolutXSymbol.to_canonical_symbol(str(item_symbol))
                by_canonical[canonical] = item

        for raw_symbol in raw_symbols:
            canonical = RevolutXSymbol.to_canonical_symbol(raw_symbol)
            matched = by_canonical.get(canonical)
            if matched is None:
                continue
            wrapped = {
                "type": "ticker",
                "symbol": raw_symbol,
                "timeframe": None,
                "data": {"data": [matched], "metadata": metadata},
            }
            self._callback(self._provider, SubscriptionVisibility.PUBLIC, wrapped)

    def _compute_poll_backoff(self, exc: Exception, consecutive_errors: int) -> float:
        message = str(exc).lower()
        if "429" in message or "rate limit" in message:
            exponent = min(consecutive_errors - 1, 3)
            return min(
                self.MAX_ERROR_BACKOFF_SEC,
                self.RATE_LIMIT_BASE_BACKOFF_SEC * (2**exponent),
            )
        return min(self.MAX_ERROR_BACKOFF_SEC, 5.0 * consecutive_errors)

    async def _poll_subscription(self, sub: SubscriptionData) -> None:
        payload = sub.payload
        sub_type = payload["type"]
        raw_symbol = payload.get("symbol")
        timeframe_name = payload.get("timeframe")
        last_order_poll_ms = int(time.time() * 1000) - self.ORDER_LOOKBACK_MS

        interval = {
            "ticker": self.POLL_INTERVAL_TICKER,
            "candles": self.POLL_INTERVAL_CANDLES,
            "balance": self.POLL_INTERVAL_BALANCE,
            "orders": self.POLL_INTERVAL_ORDERS,
        }.get(sub_type, 5.0)

        consecutive_errors = 0
        while self._is_running:
            try:
                if sub_type == "ticker":
                    with self._ws_lock:
                        ws_live = self._ws_connected
                    if ws_live:
                        await self._sleep_interruptible(interval)
                        continue

                if (
                        sub.visibility == SubscriptionVisibility.PRIVATE
                        and not self._rest_service.has_private_credentials()
                ):
                    await self._sleep_interruptible(self.POLL_INTERVAL_BALANCE)
                    continue

                data, last_order_poll_ms = await asyncio.to_thread(
                    self._fetch_poll_payload,
                    sub_type,
                    raw_symbol,
                    timeframe_name,
                    last_order_poll_ms,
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

                await self._sleep_interruptible(interval)
            except asyncio.CancelledError:
                return
            except Exception as exc:  # pylint: disable=broad-except
                consecutive_errors += 1
                self.app_logger.error(
                    "Revolut X poll error for %s %s: %s",
                    sub_type,
                    raw_symbol,
                    exc,
                )
                self._notify_error(f"{sub_type}_{raw_symbol}", type(exc).__name__)
                backoff = self._compute_poll_backoff(exc, consecutive_errors)
                await self._sleep_interruptible(backoff)

    def _fetch_poll_payload(
            self,
            sub_type: str,
            raw_symbol: Optional[str],
            timeframe_name: Optional[str],
            last_order_poll_ms: int,
    ) -> tuple[Any, int]:
        if sub_type == "ticker" and raw_symbol:
            builder = self._rest_service.builder().market_data(raw_symbol)
            return self._rest_service.execute_raw(builder), last_order_poll_ms

        if sub_type == "candles" and raw_symbol and timeframe_name:
            timeframe = Timeframe(timeframe_name)
            builder = self._rest_service.builder().candles(
                raw_symbol, timeframe, limit=5
            )
            return self._rest_service.execute_raw(builder), last_order_poll_ms

        if sub_type == "balance":
            builder = self._rest_service.builder().account_balance()
            return self._rest_service.execute_raw(builder), last_order_poll_ms

        if sub_type == "orders":
            now_ms = int(time.time() * 1000)
            active_builder = self._rest_service.builder().get_open_orders(raw_symbol)
            hist_builder = self._rest_service.builder().get_historical_orders(
                ticker_symbol=raw_symbol,
                start_date_ms=last_order_poll_ms,
                end_date_ms=now_ms,
            )
            active_payload = self._rest_service.execute_raw(active_builder)
            hist_payload = self._rest_service.execute_raw(hist_builder)
            changed = self._collect_changed_orders(active_payload, hist_payload)
            return {"data": changed} if changed else None, max(
                last_order_poll_ms, now_ms - 5_000
            )

        return None, last_order_poll_ms

    def _collect_changed_orders(
            self, active_payload: Any, hist_payload: Any
    ) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        for payload in (active_payload, hist_payload):
            raw_items = (
                payload.get("data", [])
                if isinstance(payload, dict)
                else (payload if isinstance(payload, list) else [])
            )
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                order_id = str(
                    item.get("client_order_id")
                    or item.get("id")
                    or item.get("venue_order_id")
                    or ""
                )
                if order_id:
                    merged[order_id] = item

        changed: list[dict[str, Any]] = []
        for order_id, item in merged.items():
            fingerprint = (
                str(item.get("status") or item.get("state") or ""),
                item.get("filled_quantity"),
                item.get("updated_date"),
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
        if sub_id in self._subscriptions:
            return
        self._subscriptions[sub_id] = sub_data
        raw_symbol = sub_data.payload.get("symbol")
        if sub_data.payload.get("type") == "ticker" and raw_symbol:
            ws_sub_id = self._build_ws_sub_id(str(raw_symbol))
            with self._ws_lock:
                self._ticker_subscriptions[ws_sub_id] = (sub_id, str(raw_symbol))
                active_ws = self._active_ws if self._ws_connected else None
            if active_ws is not None and self._loop and self._loop.is_running():
                frame = self._build_ws_subscribe_frame(ws_sub_id, str(raw_symbol))
                asyncio.run_coroutine_threadsafe(
                    self._send_ws_frame(active_ws, frame), self._loop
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
        if sub_data.payload.get("type") == "ticker":
            ws_sub_id = None
            active_ws = None
            with self._ws_lock:
                for cand_id, (mapped_sub_id, _) in list(
                        self._ticker_subscriptions.items()
                ):
                    if mapped_sub_id == sub_id:
                        ws_sub_id = cand_id
                        del self._ticker_subscriptions[cand_id]
                        break
                if ws_sub_id and self._ws_connected:
                    active_ws = self._active_ws
            if active_ws is not None and ws_sub_id and self._loop and self._loop.is_running():
                frame = self._build_ws_unsubscribe_frame(ws_sub_id)
                asyncio.run_coroutine_threadsafe(
                    self._send_ws_frame(active_ws, frame), self._loop
                )

        task = self._tasks.pop(sub_id, None)
        if task is not None:
            loop = self._loop
            if loop and loop.is_running():
                loop.call_soon_threadsafe(task.cancel)
            else:
                task.cancel()
        if sub_id in self._subscriptions:
            del self._subscriptions[sub_id]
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
