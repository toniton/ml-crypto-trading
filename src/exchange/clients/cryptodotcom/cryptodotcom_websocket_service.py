from __future__ import annotations

import json
import threading
import time
from typing import Callable, ClassVar, Optional
from websocket import WebSocketApp

from src.configuration.exchanges_config import ExchangesConfig
from src.core.interfaces.auth_handler import AuthHandler
from src.core.interfaces.exchange_credential_provider import ExchangeCredentialProvider
from src.core.interfaces.exchange_websocket_builder import ExchangeWebSocketBuilder
from src.core.interfaces.exchange_websocket_service import ExchangeWebSocketService
from src.core.interfaces.heartbeat_handler import HeartbeatHandler
from src.core.interfaces.subscription_data import SubscriptionVisibility
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.cryptodotcom.cryptodotcom_websocket_builder import CryptoDotComWebSocketBuilder
from src.exchange.clients.cryptodotcom.handlers.auths.cryptodotcom_auth_handler import CryptoDotComAuthHandler
from src.exchange.clients.cryptodotcom.handlers.heartbeats.cryptodotcom_heartbeat_handler import \
    CryptoDotComHeartbeatHandler
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.logging.application_logging_mixin import ApplicationLoggingMixin


class CryptoDotComWebSocketService(ExchangeWebSocketService, ApplicationLoggingMixin):
    _SUPPORTED_PROVIDERS: ClassVar[set[str]] = {ExchangeProvidersEnum.CRYPTO_DOT_COM.name.lower()}
    BASE_RECONNECT_DELAY_SECONDS: ClassVar[float] = 2.0
    MAX_RECONNECT_DELAY_SECONDS: ClassVar[float] = 60.0
    AUTH_FAILURE_BASE_DELAY_SECONDS: ClassVar[float] = 15.0
    AUTH_FAILURE_MAX_DELAY_SECONDS: ClassVar[float] = 300.0

    def __init__(
            self,
            provider: str = None,
            credential_manager: Optional[ExchangeCredentialProvider] = None,
    ):
        config = ExchangesConfig()
        self._provider = provider or ExchangeProvidersEnum.CRYPTO_DOT_COM.name.lower()
        self._credential_manager = credential_manager
        self._websocket_url = config.crypto_dot_com.websocket_endpoint
        self._api_key: Optional[str] = None
        self._secret_key: Optional[str] = None
        self._credentials_managed: bool = False
        if credential_manager is not None:
            resolved = credential_manager.resolve_credentials(
                ExchangeProvidersEnum.CRYPTO_DOT_COM
            )
            self._api_key = resolved.api_key
            self._secret_key = resolved.secret_key
            self._credentials_managed = True
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._connections: dict[str, dict[SubscriptionVisibility, WebSocketApp | None]] = {}
        self._connection_threads: dict[str, dict[SubscriptionVisibility, threading.Thread]] = {}
        self._active_subscriptions: dict[str, dict[str, ExchangeWebSocketBuilder]] = {}
        self._authenticated_connections: set[str] = set()
        self._last_heartbeat: dict[str, float] = {}
        self._callback: Optional[Callable] = None
        self._connection_events: dict[str, threading.Event] = {}
        self._auth_events: dict[str, threading.Event] = {}
        self._reconnect_attempts: dict[str, int] = {}
        self._auth_failure_attempts: dict[str, int] = {}

    def reload_credentials(self, credentials: ResolvedExchangeCredentials) -> None:
        """Refresh Crypto.com WebSocket auth credentials at runtime."""
        private_conn_id = (
            f"{self.get_provider_name()}-{SubscriptionVisibility.PRIVATE.value}"
        )
        with self._lock:
            self._api_key = credentials.api_key
            self._secret_key = credentials.secret_key
            self._credentials_managed = True
            self._reconnect_attempts[private_conn_id] = 0
            self._auth_failure_attempts[private_conn_id] = 0
            private_conn = self._connections.get(self.get_provider_name(), {}).get(
                SubscriptionVisibility.PRIVATE
            )
        if private_conn is not None:
            try:
                private_conn.close()
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.debug(
                    "Error closing Crypto.com private WebSocket on reload: %s", exc
                )

    @classmethod
    def get_supported_providers(cls) -> set[str]:
        return cls._SUPPORTED_PROVIDERS

    def get_provider_name(self) -> str:
        return self._provider.upper()

    def get_websocket_url(self, visibility: SubscriptionVisibility) -> str:
        endpoint = "user" if visibility is SubscriptionVisibility.PRIVATE else "market"
        return self._websocket_url + endpoint

    def get_auth_request(self) -> Optional[dict]:
        handler = self.get_auth_handler()
        return handler.get_auth_request() if handler is not None else None

    def get_auth_handler(self) -> Optional[AuthHandler]:
        with self._lock:
            managed = self._credentials_managed
            api_key = self._api_key
            secret_key = self._secret_key
        if managed:
            return CryptoDotComAuthHandler(
                api_key=api_key,
                secret_key=secret_key,
            )
        return CryptoDotComAuthHandler.from_config()

    def get_heartbeat_handler(self) -> Optional[HeartbeatHandler]:
        return CryptoDotComHeartbeatHandler()

    def builder(self) -> ExchangeWebSocketBuilder:
        return CryptoDotComWebSocketBuilder()

    def connect(self, callback: Callable):
        self._callback = callback
        provider_name = self.get_provider_name()
        if provider_name not in self._connections:
            self._connections[provider_name] = {}

        self._ensure_connection(self, SubscriptionVisibility.PUBLIC)
        self._ensure_connection(self, SubscriptionVisibility.PRIVATE)

    def _ensure_connection(
            self, service: ExchangeWebSocketService,
            visibility: SubscriptionVisibility
    ):
        exchange = service.get_provider_name()
        with self._lock:
            if exchange in self._connection_threads and visibility in self._connection_threads[exchange]:
                return
            if exchange in self._connections and visibility in self._connections[exchange]:
                return
            if exchange not in self._connection_threads:
                self._connection_threads[exchange] = {}

        conn_id = f"{exchange}-{visibility.value}"
        if conn_id not in self._connection_events:
            self._connection_events[conn_id] = threading.Event()
        if visibility == SubscriptionVisibility.PRIVATE and conn_id not in self._auth_events:
            self._auth_events[conn_id] = threading.Event()

        thread = threading.Thread(
            target=self._run_connection_loop,
            args=(service, visibility),
            daemon=True,
            name=f"WS-{conn_id}"
        )
        with self._lock:
            self._connection_threads[exchange][visibility] = thread

        thread.start()
        self.app_logger.info(f"Started WebSocket connection for {conn_id}")

        # Wait for connection to be established
        if not self._connection_events[conn_id].wait(timeout=10):
            self.app_logger.warning(f"Timeout waiting for WebSocket connection {conn_id}")
            self._notify_error(exchange, conn_id, "ConnectionTimeout")

    def _run_connection_loop(self, service: ExchangeWebSocketService, visibility: SubscriptionVisibility):
        exchange = service.get_provider_name()
        conn_id = f"{exchange}-{visibility.value}"
        url = service.get_websocket_url(visibility)

        while not self._stop_event.is_set():
            if conn_id in self._connection_events:
                self._connection_events[conn_id].clear()
            if visibility == SubscriptionVisibility.PRIVATE and conn_id in self._auth_events:
                self._auth_events[conn_id].clear()

            handler = WebSocketApp(
                url=url,
                on_open=lambda ws: self._handle_open(exchange, visibility),
                on_message=lambda ws, data: self._handle_message(exchange, visibility, data),
                on_error=lambda ws, e: self._handle_error(exchange, conn_id, e),
                on_close=lambda ws, code, msg: self._handle_close(exchange, visibility, code, msg)
            )

            with self._lock:
                if exchange not in self._connections:
                    self._connections[exchange] = {}
                self._connections[exchange][visibility] = handler

            try:
                handler.run_forever(ping_interval=30, ping_timeout=10)
            except Exception as e:
                self.app_logger.error(f"Error in WebSocket run_forever for {conn_id}: {e}")

            with self._lock:
                if exchange in self._connections:
                    self._connections[exchange].pop(visibility, None)

            if self._stop_event.is_set():
                break

            delay = self._next_reconnect_delay(conn_id, visibility)
            self._stop_event.wait(delay)

    def _next_reconnect_delay(
            self, conn_id: str, visibility: SubscriptionVisibility
    ) -> float:
        with self._lock:
            auth_failures = self._auth_failure_attempts.get(conn_id, 0)
            if visibility == SubscriptionVisibility.PRIVATE and auth_failures > 0:
                return min(
                    self.AUTH_FAILURE_BASE_DELAY_SECONDS * (2 ** (auth_failures - 1)),
                    self.AUTH_FAILURE_MAX_DELAY_SECONDS,
                )
            attempts = self._reconnect_attempts.get(conn_id, 0) + 1
            self._reconnect_attempts[conn_id] = attempts
            return min(
                self.BASE_RECONNECT_DELAY_SECONDS * (2 ** (attempts - 1)),
                self.MAX_RECONNECT_DELAY_SECONDS,
            )

    def _handle_error(self, exchange: str, conn_id: str, error: Exception | str):
        self.app_logger.error(f"WebSocket error for {conn_id}: {error}")
        self._notify_error(
            exchange,
            conn_id,
            type(error).__name__ if isinstance(error, Exception) else str(error),
        )

    def _notify_error(self, exchange: str, operation: str, error_type: str):
        if self._on_error:
            try:
                self._on_error(exchange, operation, error_type)
            except Exception as e:
                self.app_logger.warning(f"Error callback failed for {self._provider}: {e}")

    def _notify_auth_result(
            self, exchange: str, authenticated: bool, code: int, message: str
    ) -> None:
        if self._on_auth_result:
            try:
                self._on_auth_result(exchange, authenticated, code, message)
            except Exception as e:  # pylint: disable=broad-except
                self.app_logger.warning(
                    f"Auth result callback failed for {self._provider}: {e}"
                )

    def _handle_open(self, exchange: str, visibility: SubscriptionVisibility):
        conn_id = f"{exchange}-{visibility.value}"
        self.app_logger.info(f"WebSocket connected for {conn_id}")
        self._connection_events[conn_id].set()

        if visibility == SubscriptionVisibility.PRIVATE:
            handler = self._connections.get(exchange, {}).get(visibility)
            auth_request = self.get_auth_request()
            if auth_request and handler:
                handler.send(json.dumps(auth_request))
                self.app_logger.info(f"Sent auth request for {conn_id}")
        else:
            with self._lock:
                self._reconnect_attempts[conn_id] = 0
            self._resubscribe_active(exchange, visibility)

        self._notify_reconnect()

    def _resubscribe_active(self, exchange: str, visibility: SubscriptionVisibility):
        with self._lock:
            subs = list(self._active_subscriptions.get(exchange, {}).values())
            handler = self._connections.get(exchange, {}).get(visibility)

        for builder in subs:
            sub_data = builder.get_subscription_data()
            if sub_data.visibility == visibility and handler:
                try:
                    handler.send(json.dumps(sub_data.payload))
                    self.app_logger.info(f"Re-subscribed to {builder.key} on {exchange}")
                except Exception as e:
                    self.app_logger.error(f"Failed to re-subscribe to {builder.key} on {exchange}: {e}")

    def _notify_reconnect(self):
        if self._on_reconnect:
            try:
                self._on_reconnect()
            except Exception as e:
                self.app_logger.warning(f"Reconnect callback failed for {self._provider}: {e}")

    def subscribe(self, builder: ExchangeWebSocketBuilder):
        sub_data = builder.get_subscription_data()
        key = builder.key
        exchange = self.get_provider_name()
        with self._lock:
            if exchange not in self._active_subscriptions:
                self._active_subscriptions[exchange] = {}
            self._active_subscriptions[exchange][key] = builder

        self._ensure_connection(self, sub_data.visibility)

        conn_id = f"{exchange}-{sub_data.visibility.value}"
        if not self._connection_events[conn_id].wait(timeout=5):
            self.app_logger.warning(
                f"Cannot subscribe to {key}: WebSocket connection {conn_id} was not established within 5s"
            )
            return

        if sub_data.visibility == SubscriptionVisibility.PRIVATE:
            if conn_id in self._auth_events:
                if not self._auth_events[conn_id].wait(timeout=5):
                    self.app_logger.warning(
                        f"Timeout waiting for WebSocket authentication on {conn_id} before subscribing to {key}"
                    )

        with self._lock:
            handler = self._connections.get(exchange, {}).get(sub_data.visibility)
            if handler is None:
                self.app_logger.warning(f"Cannot subscribe to {key}: No active handler for {conn_id}")
                return
            try:
                handler.send(json.dumps(sub_data.payload))
                self.app_logger.info(f"Subscribed to {key} on {exchange}")
            except Exception as e:
                self.app_logger.error(f"Failed to send subscription payload for {key} on {exchange}: {e}")

    def _handle_message(self, exchange: str, visibility: SubscriptionVisibility, message: str):
        try:
            data = json.loads(message)
            self.inject_message(exchange, visibility, data)
        except Exception as e:
            self.app_logger.error(f"Error handling message from {exchange}: {e}", exc_info=True)

    def inject_message(self, exchange: str, visibility: SubscriptionVisibility, data: dict):
        # Auth handling
        auth_handler = self.get_auth_handler()
        if auth_handler and auth_handler.is_auth_response(data):
            code = auth_handler.handle_auth_response(data)
            conn_id = f"{exchange}-{visibility.value}"
            if code == 0:
                with self._lock:
                    self._auth_failure_attempts[conn_id] = 0
                    self._reconnect_attempts[conn_id] = 0
                self._authenticated_connections.add(conn_id)
                if conn_id in self._auth_events:
                    self._auth_events[conn_id].set()
                self._resubscribe_active(exchange, visibility)
                self._notify_auth_result(exchange, True, 0, "")
            else:
                with self._lock:
                    self._auth_failure_attempts[conn_id] = (
                        self._auth_failure_attempts.get(conn_id, 0) + 1
                    )
                self._notify_error(exchange, conn_id, f"AuthError_{code}")
                self._notify_auth_result(
                    exchange, False, code, str(data.get("message") or "")
                )
            return

        # Heartbeat handling
        heartbeat_handler = self.get_heartbeat_handler()
        if heartbeat_handler and heartbeat_handler.is_heartbeat(data):
            conn_id = f"{exchange}-{visibility.value}"
            with self._lock:
                self._last_heartbeat[conn_id] = time.time()
                handler = self._connections.get(exchange, {}).get(visibility)

            response = heartbeat_handler.get_heartbeat_response(data)
            if response and handler:
                handler.send(json.dumps(response))
            return

        # Error response logging
        if data.get("code") not in (0, None):
            self.app_logger.warning(
                "Exchange response error on %s (%s): %s",
                exchange,
                visibility.value,
                CryptoDotComAuthHandler.sanitize_payload(data),
            )

        # Pass everything else to the central manager
        if self._callback:
            self._callback(exchange, visibility, data)

    def _handle_close(self, exchange: str, visibility: SubscriptionVisibility, code: int, msg: str):
        conn_id = f"{exchange}-{visibility.value}"
        self.app_logger.info(f"WebSocket closed for {conn_id}. Code: {code}, Msg: {msg}")

        with self._lock:
            if conn_id in self._authenticated_connections:
                self._authenticated_connections.remove(conn_id)

            if conn_id in self._auth_events:
                self._auth_events[conn_id].clear()

            if exchange in self._connections:
                self._connections[exchange].pop(visibility, None)

        if code != 1000:
            self.app_logger.warning(f"Abnormal closure for {conn_id}, attempting to reconnect...")
            self._notify_error(exchange, conn_id, f"AbnormalClosure_{code or 'None'}")

    def unsubscribe(self, builder: ExchangeWebSocketBuilder):
        exchange = self.get_provider_name()
        sub_data = builder.get_subscription_data()
        key = builder.key
        with self._lock:
            if exchange in self._active_subscriptions:
                self._active_subscriptions[exchange].pop(key, None)

            handler = self._connections.get(exchange, {}).get(sub_data.visibility)
            if handler is None:
                self.app_logger.warning(
                    f"Cannot unsubscribe from {key}: no active connection for {exchange}-{sub_data.visibility.value}"
                )
                return
            unsub_payload = builder.get_unsubscribe_payload(sub_data.payload)
            handler.send(json.dumps(unsub_payload))

        self.app_logger.info(f"Unsubscribed from {key} on {exchange}")
