import unittest
from unittest.mock import MagicMock

from circuitbreaker import CircuitBreakerError

from src.events.runtime_events import RuntimeErrorCapturedEvent
from src.trading.health import (
    ExchangeHealthReporter,
    HealthMonitor,
    RecoveryConfig,
    TradingHealthCondition,
    TradingHealthState,
)
from src.trading.helpers.request_helper import ExchangeRequestError


class TestExchangeHealthReporter(unittest.TestCase):
    def setUp(self):
        self.published_events = []
        self.event_bus = MagicMock()
        self.event_bus.publish.side_effect = self.published_events.append
        self.health_monitor = HealthMonitor.create(
            event_bus=self.event_bus,
            recovery_config=RecoveryConfig(required_successful_checks=3),
            initial_state=TradingHealthState.TRADING,
        )
        self.reporter = ExchangeHealthReporter(
            health_monitor=self.health_monitor,
            event_bus=self.event_bus,
            incident_cooldown_seconds=60.0,
        )

    def _runtime_error_events(self):
        return [
            e for e in self.published_events
            if isinstance(e, RuntimeErrorCapturedEvent)
        ]

    def test_rest_auth_failure_degrades_health_and_recovers_only_when_failing_op_recovers(self):
        auth_exc = ExchangeRequestError(
            'HTTP error: {"code":40101,"message":"Authentication failure"}',
            http_status=401,
            response_body={"code": 40101, "message": "Authentication failure"},
        )

        self.reporter.report_rest_failure(
            "CRYPTO_DOT_COM", "get_account_balance", auth_exc
        )
        self.reporter.report_rest_failure(
            "CRYPTO_DOT_COM", "get_account_balance", auth_exc
        )

        self.assertEqual(
            self.health_monitor.current_state, TradingHealthState.DEGRADED
        )
        active = self.health_monitor.snapshot.active_conditions
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0].condition, TradingHealthCondition.EXCHANGE_UNAVAILABLE)
        self.assertEqual(active[0].scope.identifier, "CRYPTO_DOT_COM")

        # Rate-limited to 1 runtime error event within cooldown
        errors = self._runtime_error_events()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].event_payload["exchange_code"], 40101)
        self.assertEqual(errors[0].event_payload["http_status"], 401)

        # Unrelated public endpoint success must NOT resolve the private outage
        for _ in range(5):
            self.reporter.report_rest_success("CRYPTO_DOT_COM", "get_market_data")
        self.assertEqual(
            self.health_monitor.current_state, TradingHealthState.DEGRADED
        )

        # Once the failing operation succeeds 3 times, HealthMonitor returns to TRADING
        for _ in range(3):
            self.reporter.report_rest_success("CRYPTO_DOT_COM", "get_account_balance")
        self.assertEqual(self.health_monitor.current_state, TradingHealthState.TRADING)
        self.assertEqual(self.health_monitor.snapshot.active_conditions, ())

    def test_circuit_breaker_error_reports_unhealthy_without_spamming_incidents(self):
        mock_cb = MagicMock()
        mock_cb.name = "RestManager._fetch_account_balance"
        mock_cb.open_remaining = 30
        mock_cb.failure_count = 5
        mock_cb.last_failure = RuntimeError("down")
        cbe = CircuitBreakerError(mock_cb)

        self.reporter.report_rest_failure(
            "CRYPTO_DOT_COM", "get_account_balance", cbe, circuit_opened=True
        )

        self.assertEqual(
            self.health_monitor.current_state, TradingHealthState.DEGRADED
        )
        self.assertEqual(self._runtime_error_events(), [])

    def test_websocket_auth_failure_and_recovery(self):
        self.reporter.report_websocket_auth_result(
            "CRYPTO_DOT_COM", False, code=40103, message="Illegal IP"
        )
        self.assertEqual(
            self.health_monitor.current_state, TradingHealthState.DEGRADED
        )
        errors = self._runtime_error_events()
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].event_payload["exchange_code"], 40103)
        self.assertEqual(errors[0].event_payload["component"], "exchange.websocket")

        for _ in range(3):
            self.reporter.report_websocket_auth_result("CRYPTO_DOT_COM", True)
        self.assertEqual(self.health_monitor.current_state, TradingHealthState.TRADING)
