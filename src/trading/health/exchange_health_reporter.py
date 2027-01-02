from __future__ import annotations

from datetime import datetime, timezone
import threading
import time
from typing import Optional

from circuitbreaker import CircuitBreakerError

from src.agent.runtime_debug.models import RuntimeErrorEvent
from src.core.interfaces.event_bus import EventBus
from src.core.interfaces.exchange_health_reporter import (
    ExchangeHealthReporterInterface,
)
from src.core.severity import Severity
from src.events.runtime_events import RuntimeErrorCapturedEvent
from src.trading.health.enums import TradingHealthCondition
from src.trading.health.health_monitor import HealthMonitor
from src.trading.health.models import HealthObservation, HealthScope
from src.exchange.clients.ibkr.ibkr_session import IBKRExchangeError
from src.trading.helpers.request_helper import ExchangeRequestError


class ExchangeHealthReporter(ExchangeHealthReporterInterface):
    """Reports exchange auth/circuit failures to HealthMonitor and RuntimeErrorCapturedEvent."""

    DEFAULT_INCIDENT_COOLDOWN_SECONDS = 60.0
    AUTH_HTTP_STATUSES: frozenset[int] = frozenset({401, 403})
    AUTH_EXCHANGE_CODES: frozenset[int] = frozenset({40101, 40102, 40103, 1100})

    def __init__(
            self,
            health_monitor: Optional[HealthMonitor] = None,
            event_bus: Optional[EventBus] = None,
            incident_cooldown_seconds: float = DEFAULT_INCIDENT_COOLDOWN_SECONDS,
    ) -> None:
        self._health_monitor = health_monitor
        self._event_bus = event_bus
        self._incident_cooldown_seconds = incident_cooldown_seconds
        self._lock = threading.Lock()
        self._unhealthy_operations: dict[str, set[str]] = {}
        self._tracked_exchanges: set[str] = set()
        self._last_incident_at: dict[tuple[str, str, str], float] = {}

    def report_rest_success(self, exchange: str, operation: str) -> None:
        """Record a successful REST operation and clear exchange outage once all ops recover."""
        ex_key = exchange.upper()
        op_key = f"rest:{operation}"
        self._resolve_if_recovered(ex_key, op_key)

    def report_rest_failure(
            self,
            exchange: str,
            operation: str,
            exc: Exception,
            circuit_opened: bool = False,
    ) -> None:
        """Report REST auth or open-circuit failures to health monitor and error bus."""
        http_status, exchange_code, detail_message = self._extract_rest_error_details(exc)
        is_auth = self._is_auth_failure(http_status, exchange_code, detail_message)
        is_circuit = circuit_opened or isinstance(exc, CircuitBreakerError)
        if not is_auth and not is_circuit:
            return

        ex_key = exchange.upper()
        op_key = f"rest:{operation}"
        self._mark_unhealthy(
            ex_key=ex_key,
            op_key=op_key,
            measured_value=detail_message[:200],
            metadata={
                "operation": operation,
                "error_type": type(exc).__name__,
                "http_status": http_status,
                "exchange_code": exchange_code,
            },
        )

        if is_auth or (circuit_opened and not isinstance(exc, CircuitBreakerError)):
            error_key = str(exchange_code or http_status or type(exc).__name__)
            error_event = RuntimeErrorEvent(
                severity=Severity.CRITICAL,
                component="exchange.rest",
                error_type=type(exc).__name__,
                message=detail_message,
                operation=operation,
                exchange=ex_key,
                exchange_code=exchange_code,
                http_status=http_status,
                metadata={"circuit_opened": circuit_opened},
            )
            self._publish_runtime_error((ex_key, operation, error_key), error_event)

    def report_websocket_auth_result(
            self,
            exchange: str,
            authenticated: bool,
            code: int = 0,
            message: str = "",
    ) -> None:
        """Report WebSocket private authentication success or failure."""
        ex_key = exchange.upper()
        op_key = "ws:private_auth"
        if authenticated:
            self._resolve_if_recovered(ex_key, op_key)
            return

        detail_message = message or f"WebSocket authentication failed (code {code})"
        self._mark_unhealthy(
            ex_key=ex_key,
            op_key=op_key,
            measured_value=detail_message[:200],
            metadata={
                "operation": "private_auth",
                "exchange_code": code,
            },
        )
        http_status = 401 if code in self.AUTH_EXCHANGE_CODES else None
        error_event = RuntimeErrorEvent(
            severity=Severity.CRITICAL,
            component="exchange.websocket",
            error_type="WebSocketAuthError",
            message=detail_message,
            operation="private_auth",
            exchange=ex_key,
            exchange_code=code,
            http_status=http_status,
        )
        self._publish_runtime_error((ex_key, "private_auth", str(code)), error_event)

    def _mark_unhealthy(
            self,
            ex_key: str,
            op_key: str,
            measured_value: str,
            metadata: dict[str, object],
    ) -> None:
        with self._lock:
            if ex_key not in self._unhealthy_operations:
                self._unhealthy_operations[ex_key] = set()
            self._unhealthy_operations[ex_key].add(op_key)
            self._tracked_exchanges.add(ex_key)

        if self._health_monitor is None:
            return
        self._health_monitor.report_observation(
            HealthObservation(
                source=op_key,
                condition=TradingHealthCondition.EXCHANGE_UNAVAILABLE,
                scope=HealthScope.exchange_scope(ex_key),
                healthy=False,
                severity=Severity.CRITICAL,
                observed_at=datetime.now(timezone.utc),
                measured_value=measured_value,
                metadata=metadata,
            )
        )

    def _resolve_if_recovered(self, ex_key: str, op_key: str) -> None:
        with self._lock:
            ops = self._unhealthy_operations.get(ex_key)
            if ops is not None:
                ops.discard(op_key)
            if ex_key not in self._tracked_exchanges or ops:
                return

        if self._health_monitor is None:
            with self._lock:
                self._tracked_exchanges.discard(ex_key)
            return

        snapshot = self._health_monitor.report_observation(
            HealthObservation(
                source=op_key,
                condition=TradingHealthCondition.EXCHANGE_UNAVAILABLE,
                scope=HealthScope.exchange_scope(ex_key),
                healthy=True,
                severity=Severity.CRITICAL,
                observed_at=datetime.now(timezone.utc),
            )
        )
        still_active = any(
            c.condition == TradingHealthCondition.EXCHANGE_UNAVAILABLE
            and c.scope.identifier == ex_key
            for c in snapshot.active_conditions
        )
        if not still_active:
            with self._lock:
                if not self._unhealthy_operations.get(ex_key):
                    self._tracked_exchanges.discard(ex_key)

    def _publish_runtime_error(
            self,
            rate_key: tuple[str, str, str],
            error_event: RuntimeErrorEvent,
    ) -> None:
        if self._event_bus is None:
            return
        now = time.monotonic()
        with self._lock:
            last_sent = self._last_incident_at.get(rate_key)
            if (
                last_sent is not None
                and (now - last_sent) < self._incident_cooldown_seconds
            ):
                return
            self._last_incident_at[rate_key] = now

        self._event_bus.publish(
            RuntimeErrorCapturedEvent(event_payload=error_event.to_dict())
        )

    @staticmethod
    def _extract_rest_error_details(
            exc: Exception,
    ) -> tuple[Optional[int], Optional[int], str]:
        http_status: Optional[int] = None
        exchange_code: Optional[int] = None
        detail_message = str(exc)

        current: Optional[BaseException] = exc
        while current is not None:
            if isinstance(current, IBKRExchangeError):
                exchange_code = current.code
                detail_message = current.message
                break
            if isinstance(current, ExchangeRequestError):
                http_status = current.http_status
                if isinstance(current.response_body, dict):
                    raw_code = current.response_body.get("code")
                    if isinstance(raw_code, int):
                        exchange_code = raw_code
                    raw_msg = current.response_body.get("message")
                    if isinstance(raw_msg, str) and raw_msg:
                        detail_message = raw_msg
                break
            current = current.__cause__ or current.__context__

        return http_status, exchange_code, detail_message

    @classmethod
    def _is_auth_failure(
            cls,
            http_status: Optional[int],
            exchange_code: Optional[int],
            message: str,
    ) -> bool:
        if http_status in cls.AUTH_HTTP_STATUSES:
            return True
        if exchange_code in cls.AUTH_EXCHANGE_CODES:
            return True
        lower_msg = message.lower()
        return (
            "authentication failure" in lower_msg
            or "unauthorized" in lower_msg
            or "illegal ip" in lower_msg
        )
