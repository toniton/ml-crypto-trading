from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import random
import threading
import time
from typing import Any, Callable, ClassVar, Coroutine, Optional, TypeVar

from ib_async import IB

from src.configuration.environment_config import EnvironmentConfig
from src.configuration.exchanges_config import ExchangesConfig
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.ibkr.ibkr_contract_resolver import IBKRContractResolver
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.logging.application_logging_mixin import ApplicationLoggingMixin

T = TypeVar("T")


class IBKRGatewayState(str, Enum):
    """Lifecycle states exposed for fleet monitoring and UI telemetry."""

    DISCONNECTED = "DISCONNECTED"
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    RECONNECTING = "RECONNECTING"
    REAUTH_REQUIRED = "REAUTH_REQUIRED"


class IBKRExchangeError(RuntimeError):
    """Structured error carrying the numeric TWS/IB Gateway error code."""

    def __init__(self, code: int, message: str, req_id: int = -1) -> None:
        super().__init__(f"IBKR error {code}: {message}")
        self.code = code
        self.message = message
        self.req_id = req_id


@dataclass(frozen=True)
class IBKRConnectionSettings:
    """Validated connection parameters for an IB Gateway or TWS socket session."""

    host: str = "127.0.0.1"
    port: int = 4002
    client_id: int = 1
    account_id: Optional[str] = None
    trading_mode: str = "paper"
    market_data_type: int = 3
    use_settled_cash: bool = False
    readonly: bool = False
    managed_sidecar: bool = False
    maker_fee_pct: str = "0.00"
    taker_fee_pct: str = "0.05"

    @classmethod
    def infer_trading_mode(cls, port: int, explicit: Optional[str] = None) -> str:
        if explicit and explicit.strip().lower() in ("paper", "live"):
            return explicit.strip().lower()
        if port in (4001, 7496):
            return "live"
        return "paper"

    @classmethod
    def from_extra_config(
            cls, extra_config: dict[str, Any]
    ) -> IBKRConnectionSettings:
        host = str(extra_config.get("host") or "127.0.0.1").strip()
        port = int(extra_config.get("port") or 4002)
        client_id = int(
            extra_config.get("client_id")
            if extra_config.get("client_id") is not None
            else 1
        )
        raw_account = extra_config.get("account_id")
        account_id = str(raw_account).strip() if raw_account else None
        trading_mode = cls.infer_trading_mode(
            port, str(extra_config.get("trading_mode") or "")
        )
        market_data_type = int(extra_config.get("market_data_type") or 3)
        use_settled_cash = bool(extra_config.get("use_settled_cash", False))
        readonly = bool(extra_config.get("readonly", False))
        managed_sidecar = bool(extra_config.get("managed_sidecar", False))
        maker_fee_pct = str(
            extra_config.get("maker_fee_pct")
            if extra_config.get("maker_fee_pct") is not None
            else "0.00"
        )
        taker_fee_pct = str(
            extra_config.get("taker_fee_pct")
            if extra_config.get("taker_fee_pct") is not None
            else "0.05"
        )
        return cls(
            host=host,
            port=port,
            client_id=client_id,
            account_id=account_id,
            trading_mode=trading_mode,
            market_data_type=market_data_type,
            use_settled_cash=use_settled_cash,
            readonly=readonly,
            managed_sidecar=managed_sidecar,
            maker_fee_pct=maker_fee_pct,
            taker_fee_pct=taker_fee_pct,
        )


class IBKRHistoricalPacer:
    """Enforces IBKR historical data pacing limits and 15s request deduplication."""

    MAX_REQUESTS_PER_WINDOW: ClassVar[int] = 55
    WINDOW_SECONDS: ClassVar[float] = 600.0
    DEDUP_TTL_SECONDS: ClassVar[float] = 15.0

    def __init__(
            self,
            max_requests: int = MAX_REQUESTS_PER_WINDOW,
            window_seconds: float = WINDOW_SECONDS,
            dedup_ttl_seconds: float = DEDUP_TTL_SECONDS,
    ) -> None:
        self._max_requests = max_requests
        self._window_seconds = window_seconds
        self._dedup_ttl_seconds = dedup_ttl_seconds
        self._timestamps: deque[float] = deque()
        self._cache: dict[tuple[Any, ...], tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get_cached(self, key: tuple[Any, ...]) -> tuple[bool, Any]:
        """Return (hit, value) if an identical request succeeded within dedup TTL."""
        now = time.monotonic()
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return False, None
            cached_at, payload = entry
            if (now - cached_at) < self._dedup_ttl_seconds:
                return True, payload
            self._cache.pop(key, None)
            return False, None

    def put_cached(self, key: tuple[Any, ...], value: Any) -> None:
        """Cache a historical response for deduplication."""
        with self._lock:
            self._cache[key] = (time.monotonic(), value)

    def acquire_wait_seconds(self) -> float:
        """Reserve a pacing slot and return seconds to sleep before sending."""
        now = time.monotonic()
        with self._lock:
            cutoff = now - self._window_seconds
            while self._timestamps and self._timestamps[0] <= cutoff:
                self._timestamps.popleft()
            if len(self._timestamps) < self._max_requests:
                self._timestamps.append(now)
                return 0.0
            wait_for = max(0.0, (self._timestamps[0] + self._window_seconds) - now)
            return wait_for


class IBKRSessionManager(ApplicationLoggingMixin):
    """Owns a single shared ib_async socket session, event loop, and reconnect logic."""

    MIN_RECOMMENDED_SERVER_VERSION: ClassVar[int] = 176
    INFO_STATUS_CODES: ClassVar[frozenset[int]] = frozenset({
        2103,
        2104,
        2105,
        2106,
        2107,
        2108,
        2119,
        2157,
        2158,
    })
    CONNECTIVITY_LOST_CODE: ClassVar[int] = 1100
    CONNECTIVITY_RESTORED_LOST_DATA_CODE: ClassVar[int] = 1101
    CONNECTIVITY_RESTORED_MAINTAINED_CODE: ClassVar[int] = 1102
    REAUTH_GRACE_SECONDS: ClassVar[float] = 300.0
    MAX_BACKOFF_SECONDS: ClassVar[float] = 60.0

    def __init__(
            self,
            provider: str = ExchangeProvidersEnum.INTERACTIVE_BROKERS.value,
            settings: Optional[IBKRConnectionSettings] = None,
            ib_factory: Optional[Callable[[], Any]] = None,
            contract_resolver: Optional[IBKRContractResolver] = None,
            reauth_grace_seconds: float = REAUTH_GRACE_SECONDS,
    ) -> None:
        self._provider = provider.strip().upper()
        self._settings = settings or self._load_default_settings()
        self._ib_factory: Callable[[], Any] = ib_factory or IB
        self._contract_resolver = contract_resolver or IBKRContractResolver()
        self._pacer = IBKRHistoricalPacer()
        self._reauth_grace_seconds = reauth_grace_seconds

        self._lock = threading.RLock()
        self._ib: Optional[Any] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._reconnect_task: Optional[asyncio.Future[Any]] = None

        self._state: IBKRGatewayState = IBKRGatewayState.DISCONNECTED
        self._server_version: Optional[int] = None
        self._last_connected_at: Optional[str] = None
        self._disconnected_since: Optional[float] = None
        self._reconnect_attempts: int = 0
        self._last_error: Optional[str] = None

        self._order_id_to_uuid: dict[int, str] = {}
        self._perm_id_to_uuid: dict[int, str] = {}
        self._uuid_to_order_id: dict[str, int] = {}

        self._reconnect_callbacks: list[Callable[[], None]] = []
        self._error_callbacks: list[Callable[[str, str, str], None]] = []
        self._auth_result_callbacks: list[Callable[[str, bool, int, str], None]] = []
        self._resubscribe_callbacks: list[Callable[[], None]] = []

    @staticmethod
    def _load_default_settings() -> IBKRConnectionSettings:
        cfg = ExchangesConfig().interactive_brokers
        extra: dict[str, Any] = {
            "host": cfg.host,
            "port": cfg.port,
            "client_id": cfg.client_id,
            "account_id": cfg.account_id,
            "trading_mode": cfg.trading_mode,
            "market_data_type": cfg.market_data_type,
            "use_settled_cash": cfg.use_settled_cash,
            "readonly": cfg.readonly,
            "managed_sidecar": cfg.managed_sidecar,
        }
        try:
            env_cfg = EnvironmentConfig()
            env_ibkr = env_cfg.interactive_brokers
            if env_ibkr is not None:
                for key in (
                    "host",
                    "port",
                    "client_id",
                    "account_id",
                    "trading_mode",
                    "market_data_type",
                    "use_settled_cash",
                    "readonly",
                    "managed_sidecar",
                ):
                    value = env_ibkr.model_dump().get(key)
                    if value is not None:
                        extra[key] = value
        except Exception:  # pylint: disable=broad-except
            pass
        return IBKRConnectionSettings.from_extra_config(extra)

    @property
    def provider(self) -> str:
        return self._provider

    @property
    def settings(self) -> IBKRConnectionSettings:
        with self._lock:
            return self._settings

    @property
    def contract_resolver(self) -> IBKRContractResolver:
        return self._contract_resolver

    @property
    def pacer(self) -> IBKRHistoricalPacer:
        return self._pacer

    @property
    def state(self) -> IBKRGatewayState:
        with self._lock:
            return self._state

    def get_ib(self) -> Optional[Any]:
        with self._lock:
            return self._ib

    def get_status_snapshot(self) -> dict[str, Any]:
        """Return sanitized gateway connection state for health and fleet dashboards."""
        with self._lock:
            return {
                "state": self._state.value,
                "server_version": self._server_version,
                "trading_mode": self._settings.trading_mode,
                "host": self._settings.host,
                "port": self._settings.port,
                "client_id": self._settings.client_id,
                "last_connected_at": self._last_connected_at,
                "reconnect_attempts": self._reconnect_attempts,
                "managed_sidecar": self._settings.managed_sidecar,
                "last_error": self._last_error,
            }

    def add_reconnect_callback(self, callback: Callable[[], None]) -> None:
        with self._lock:
            if callback not in self._reconnect_callbacks:
                self._reconnect_callbacks.append(callback)

    def add_error_callback(self, callback: Callable[[str, str, str], None]) -> None:
        with self._lock:
            if callback not in self._error_callbacks:
                self._error_callbacks.append(callback)

    def add_auth_result_callback(
            self, callback: Callable[[str, bool, int, str], None]
    ) -> None:
        with self._lock:
            if callback not in self._auth_result_callbacks:
                self._auth_result_callbacks.append(callback)

    def add_resubscribe_callback(self, callback: Callable[[], None]) -> None:
        with self._lock:
            if callback not in self._resubscribe_callbacks:
                self._resubscribe_callbacks.append(callback)

    def record_order_mapping(
            self,
            order_uuid: str,
            order_id: Optional[int] = None,
            perm_id: Optional[int] = None,
    ) -> None:
        """Persist bidirectional UUID <-> (orderId, permId) mapping for lookup."""
        clean_uuid = order_uuid.strip()
        if not clean_uuid:
            return
        with self._lock:
            if order_id is not None and order_id > 0:
                self._order_id_to_uuid[order_id] = clean_uuid
                self._uuid_to_order_id[clean_uuid] = order_id
            if perm_id is not None and perm_id > 0:
                self._perm_id_to_uuid[perm_id] = clean_uuid

    def resolve_order_id(self, order_uuid: str) -> Optional[int]:
        with self._lock:
            return self._uuid_to_order_id.get(order_uuid.strip())

    def resolve_uuid(
            self,
            order_id: Optional[int] = None,
            perm_id: Optional[int] = None,
    ) -> Optional[str]:
        with self._lock:
            if perm_id is not None and perm_id in self._perm_id_to_uuid:
                return self._perm_id_to_uuid[perm_id]
            if order_id is not None and order_id in self._order_id_to_uuid:
                return self._order_id_to_uuid[order_id]
        return None

    def start(self) -> None:
        """Start the background asyncio loop thread and begin connecting lazily."""
        with self._lock:
            if self._running:
                return
            self._running = True
            self._thread = threading.Thread(
                target=self._run_loop,
                daemon=True,
                name=f"IBKR-LOOP-{self._provider}",
            )
            self._thread.start()

    def ensure_connected(self, timeout: float = 15.0) -> Any:
        """Ensure background loop is running and socket is connected."""
        self.start()
        loop = self._wait_for_loop(timeout=5.0)
        future = asyncio.run_coroutine_threadsafe(
            self._connect_once_async(), loop
        )
        return future.result(timeout=timeout)

    def run_coro(
            self,
            coro: Coroutine[Any, Any, T],
            timeout: float = 30.0,
    ) -> T:
        """Execute an async coroutine on the session's dedicated event loop thread."""
        self.start()
        loop = self._wait_for_loop(timeout=5.0)
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        return future.result(timeout=timeout)

    def _wait_for_loop(self, timeout: float = 5.0) -> asyncio.AbstractEventLoop:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                loop = self._loop
            if loop is not None and loop.is_running():
                return loop
            time.sleep(0.02)
        raise RuntimeError(f"IBKR event loop for {self._provider} failed to start.")

    def reload_credentials(self, credentials: ResolvedExchangeCredentials) -> None:
        """Apply updated gateway settings and reconnect if connection target changed."""
        new_settings = IBKRConnectionSettings.from_extra_config(
            credentials.extra_config or {}
        )
        with self._lock:
            old = self._settings
            self._settings = new_settings
            needs_reconnect = (
                old.host != new_settings.host
                or old.port != new_settings.port
                or old.client_id != new_settings.client_id
                or old.readonly != new_settings.readonly
                or old.market_data_type != new_settings.market_data_type
            )
            ib = self._ib
            loop = self._loop
            running = self._running

        self._contract_resolver.clear_cache()
        if needs_reconnect and running and loop is not None and loop.is_running():
            if ib is not None and ib.isConnected():
                loop.call_soon_threadsafe(ib.disconnect)
            self.app_logger.info(
                "Reloaded IBKR gateway settings (%s:%s client=%s mode=%s)",
                new_settings.host,
                new_settings.port,
                new_settings.client_id,
                new_settings.trading_mode,
            )

    def disconnect(self) -> None:
        """Disconnect IBKR socket cleanly and terminate background event loop."""
        with self._lock:
            if not self._running and self._ib is None:
                return
            self._running = False
            ib = self._ib
            loop = self._loop
            thread = self._thread
            self._state = IBKRGatewayState.DISCONNECTED

        if loop is not None and loop.is_running():
            if ib is not None:
                loop.call_soon_threadsafe(self._safe_disconnect_ib, ib)
            if self._reconnect_task is not None:
                loop.call_soon_threadsafe(self._reconnect_task.cancel)
            loop.call_soon_threadsafe(loop.stop)

        if thread is not None and thread.is_alive():
            thread.join(timeout=5.0)

        with self._lock:
            self._ib = None
            self._loop = None
            self._thread = None
            self._reconnect_task = None
        self.app_logger.info("Disconnected IBKR session for %s", self._provider)

    @staticmethod
    def _safe_disconnect_ib(ib: Any) -> None:
        try:
            if ib.isConnected():
                ib.disconnect()
        except Exception:  # pylint: disable=broad-except
            pass

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        with self._lock:
            self._loop = loop
            self._reconnect_task = asyncio.ensure_future(
                self._maintain_connection_async(), loop=loop
            )
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            loop.close()

    async def _maintain_connection_async(self) -> None:
        attempt = 0
        while self._running:
            with self._lock:
                ib = self._ib
            if ib is not None and ib.isConnected():
                await asyncio.sleep(2.0)
                continue

            try:
                await self._connect_once_async()
                attempt = 0
                await asyncio.sleep(2.0)
            except Exception as exc:  # pylint: disable=broad-except
                attempt += 1
                self._handle_disconnect_failure(exc, attempt)
                backoff = min(
                    self.MAX_BACKOFF_SECONDS,
                    2.0 * (2 ** max(attempt - 1, 0)),
                ) + random.uniform(0.0, 1.0)
                await asyncio.sleep(backoff)

    async def _connect_once_async(self) -> Any:
        with self._lock:
            ib = self._ib
            settings = self._settings
        if ib is not None and ib.isConnected():
            return ib

        if ib is None:
            ib = self._ib_factory()
            ib.errorEvent += self._handle_ib_error
            ib.disconnectedEvent += self._handle_ib_disconnected
            with self._lock:
                self._ib = ib

        with self._lock:
            self._state = (
                IBKRGatewayState.RECONNECTING
                if self._reconnect_attempts > 0
                else IBKRGatewayState.CONNECTING
            )

        await ib.connectAsync(
            host=settings.host,
            port=settings.port,
            clientId=settings.client_id,
            readonly=settings.readonly,
            timeout=10.0,
        )
        ib.reqMarketDataType(settings.market_data_type)
        server_version = ib.client.serverVersion()
        if (
            isinstance(server_version, int)
            and 0 < server_version < self.MIN_RECOMMENDED_SERVER_VERSION
        ):
            self.app_logger.warning(
                "IBKR serverVersion %s is below recommended %s; "
                "consider updating Offline IB Gateway / TWS.",
                server_version,
                self.MIN_RECOMMENDED_SERVER_VERSION,
            )

        was_reconnect = self._reconnect_attempts > 0 or self._disconnected_since is not None
        with self._lock:
            self._state = IBKRGatewayState.CONNECTED
            self._server_version = server_version
            self._last_connected_at = datetime.now(timezone.utc).isoformat()
            self._disconnected_since = None
            self._reconnect_attempts = 0
            self._last_error = None

        self._notify_auth_result(True, 0, "Connected to IBKR gateway")
        if was_reconnect:
            self._notify_resubscribe()
            self._notify_reconnect()
        return ib

    def _handle_disconnect_failure(self, exc: Exception, attempt: int) -> None:
        now = time.monotonic()
        notify_reauth = False
        with self._lock:
            if self._disconnected_since is None:
                self._disconnected_since = now
            self._reconnect_attempts = attempt
            self._last_error = str(exc)
            elapsed = now - self._disconnected_since
            if elapsed >= self._reauth_grace_seconds:
                if self._state != IBKRGatewayState.REAUTH_REQUIRED:
                    notify_reauth = True
                self._state = IBKRGatewayState.REAUTH_REQUIRED
            else:
                self._state = IBKRGatewayState.RECONNECTING

        self.app_logger.warning(
            "IBKR connection attempt %d failed (%s:%s): %s",
            attempt,
            self.settings.host,
            self.settings.port,
            exc,
        )
        if notify_reauth:
            message = (
                "Interactive Brokers gateway session requires manual "
                "re-authentication (for example after the weekly Saturday-night reset)."
            )
            self._notify_error("gateway_auth", "REAUTH_REQUIRED")
            self._notify_auth_result(
                False, self.CONNECTIVITY_LOST_CODE, message
            )

    def _handle_ib_disconnected(self) -> None:
        with self._lock:
            if not self._running:
                return
            if self._disconnected_since is None:
                self._disconnected_since = time.monotonic()
            self._state = IBKRGatewayState.RECONNECTING
        self.app_logger.warning(
            "IBKR socket disconnected for %s; awaiting auto-reconnect.",
            self._provider,
        )
        self._notify_error("socket", "CONNECTIVITY_LOST")

    def _handle_ib_error(
            self,
            req_id: int,
            error_code: int,
            error_string: str,
            _contract: Any = None,
    ) -> None:
        if error_code in self.INFO_STATUS_CODES:
            self.app_logger.debug(
                "IBKR info [%d] (req=%s): %s", error_code, req_id, error_string
            )
            return

        if error_code == self.CONNECTIVITY_LOST_CODE:
            with self._lock:
                if self._disconnected_since is None:
                    self._disconnected_since = time.monotonic()
                self._state = IBKRGatewayState.RECONNECTING
                self._last_error = error_string
            self.app_logger.warning(
                "IBKR connectivity lost [1100]: %s", error_string
            )
            self._notify_error("connectivity", "CONNECTIVITY_LOST")
            return

        if error_code in (
            self.CONNECTIVITY_RESTORED_LOST_DATA_CODE,
            self.CONNECTIVITY_RESTORED_MAINTAINED_CODE,
        ):
            with self._lock:
                self._state = IBKRGatewayState.CONNECTED
                self._disconnected_since = None
                self._reconnect_attempts = 0
                self._last_error = None
                self._last_connected_at = datetime.now(timezone.utc).isoformat()
            self.app_logger.info(
                "IBKR connectivity restored [%d]: %s", error_code, error_string
            )
            self._notify_auth_result(True, 0, error_string)
            if error_code == self.CONNECTIVITY_RESTORED_LOST_DATA_CODE:
                self._notify_resubscribe()
            self._notify_reconnect()
            return

        self.app_logger.warning(
            "IBKR error [%d] (req=%s): %s", error_code, req_id, error_string
        )
        with self._lock:
            self._last_error = f"[{error_code}] {error_string}"
        self._notify_error(f"ibkr_{error_code}", f"IBKRError_{error_code}")

    def _notify_reconnect(self) -> None:
        with self._lock:
            callbacks = list(self._reconnect_callbacks)
        for cb in callbacks:
            try:
                cb()
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.warning("IBKR reconnect callback failed: %s", exc)

    def _notify_error(self, operation: str, error_type: str) -> None:
        with self._lock:
            callbacks = list(self._error_callbacks)
        for cb in callbacks:
            try:
                cb(self._provider, operation, error_type)
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.warning("IBKR error callback failed: %s", exc)

    def _notify_auth_result(
            self, authenticated: bool, code: int, message: str
    ) -> None:
        with self._lock:
            callbacks = list(self._auth_result_callbacks)
        for cb in callbacks:
            try:
                cb(self._provider, authenticated, code, message)
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.warning("IBKR auth callback failed: %s", exc)

    def _notify_resubscribe(self) -> None:
        with self._lock:
            callbacks = list(self._resubscribe_callbacks)
        for cb in callbacks:
            try:
                cb()
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.warning("IBKR resubscribe callback failed: %s", exc)


class IBKRSessionRegistry:
    """Thread-safe registry ensuring REST and streaming services share one session."""

    _lock: ClassVar[threading.RLock] = threading.RLock()
    _sessions: ClassVar[dict[str, IBKRSessionManager]] = {}

    @classmethod
    def get_or_create(
            cls, provider: str = ExchangeProvidersEnum.INTERACTIVE_BROKERS.value
    ) -> IBKRSessionManager:
        key = provider.strip().upper()
        with cls._lock:
            session = cls._sessions.get(key)
            if session is None:
                session = IBKRSessionManager(provider=key)
                cls._sessions[key] = session
            return session

    @classmethod
    def get_status_snapshot(
            cls, provider: str = ExchangeProvidersEnum.INTERACTIVE_BROKERS.value
    ) -> Optional[dict[str, Any]]:
        key = provider.strip().upper()
        with cls._lock:
            session = cls._sessions.get(key)
        if session is None:
            return None
        return session.get_status_snapshot()

    @classmethod
    def disconnect_all(cls) -> None:
        with cls._lock:
            sessions = list(cls._sessions.values())
        for session in sessions:
            session.disconnect()

    @classmethod
    def clear(cls) -> None:
        with cls._lock:
            sessions = list(cls._sessions.values())
            cls._sessions.clear()
        for session in sessions:
            session.disconnect()
