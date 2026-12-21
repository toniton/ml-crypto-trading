from __future__ import annotations

import asyncio
import threading
import time

from starlette.middleware.base import BaseHTTPMiddleware

from src.metrics.models.constants import MetricName
from src.metrics.services.metric_service import MetricService


class RequestMetricsCollector:
    def __init__(
            self,
            metric_service: MetricService,
            flush_interval_seconds: float = 5.0,
            flush_batch_size: int = 50,
    ) -> None:
        self._metric_service = metric_service
        self._flush_interval_seconds = flush_interval_seconds
        self._flush_batch_size = flush_batch_size
        self._lock = threading.Lock()
        self._pending_count = 0
        self._last_flush = time.monotonic()

    @staticmethod
    def _status_class(status_code: int) -> str:
        return f"{status_code // 100}xx"

    def record_request(
            self,
            method: str,
            route: str,
            status_code: int,
            duration_ms: float,
    ) -> None:
        labels = {
            "method": method,
            "route": route,
            "status_class": RequestMetricsCollector._status_class(status_code),
        }
        self._metric_service.increment(MetricName.HTTP_REQUESTS.value, labels=labels)
        self._metric_service.observe(MetricName.HTTP_REQUEST_DURATION.value, duration_ms, labels=labels)
        recorded_samples = 2
        if status_code >= 400:
            self._metric_service.increment(MetricName.HTTP_ERRORS.value, labels=labels)
            recorded_samples += 1

        should_flush = False
        now = time.monotonic()
        with self._lock:
            self._pending_count += recorded_samples
            if (
                self._pending_count >= self._flush_batch_size
                or (now - self._last_flush) >= self._flush_interval_seconds
            ):
                self._pending_count = 0
                self._last_flush = now
                should_flush = True

        if should_flush:
            self._metric_service.flush()


class RequestMetricsMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, collector: RequestMetricsCollector):
        super().__init__(app)
        self._collector = collector

    async def dispatch(self, request, call_next):
        start = time.perf_counter()
        response = await call_next(request)
        duration_ms = (time.perf_counter() - start) * 1000
        try:
            await asyncio.to_thread(
                self._collector.record_request,
                request.method,
                request.url.path,
                response.status_code,
                duration_ms,
            )
        except Exception:  # pylint: disable=broad-except
            # Metrics must never affect the request/response path.
            pass
        return response
