import functools
# pylint: disable=duplicate-code
import time
from decimal import Decimal
from typing import Any, List, Optional
from urllib.error import HTTPError

from cachetools import cached, TTLCache
from circuitbreaker import circuit, CircuitBreakerError, CircuitBreakerMonitor

from api.interfaces.account_balance import AccountBalance
from api.interfaces.candle import Candle
from api.interfaces.fees import Fees
from api.interfaces.instrument_metadata import InstrumentMetadata
from api.interfaces.market_data import MarketData
from api.interfaces.order import Order
from api.interfaces.timeframe import Timeframe
from api.interfaces.trade_action import TradeAction
from src.core.interfaces.exchange_health_reporter import (
    ExchangeHealthReporterInterface,
)
from src.exchange.interfaces.exchange_rest_manager import ExchangeRestManager
from src.exchange.registries.rest_registry import RestRegistry
from src.metrics.collectors.exchange_metrics_collector import ExchangeMetricsCollector


def _instrument_rest(operation: str):
    def decorator(func):
        cb_name = func.__qualname__

        @functools.wraps(func)
        def wrapper(self, exchange: str, *args, **kwargs):
            collector = self.metrics_collector
            reporter = self.health_reporter
            if collector is None and reporter is None:
                return func(self, exchange, *args, **kwargs)

            cb = CircuitBreakerMonitor.get(cb_name)
            was_opened = cb.opened if cb else False
            start_time = time.perf_counter()
            if collector is not None:
                collector.record_request(exchange, operation)
            try:
                result = func(self, exchange, *args, **kwargs)
                if reporter is not None:
                    reporter.report_rest_success(exchange, operation)
                return result
            except CircuitBreakerError as cbe:
                if collector is not None:
                    collector.record_circuit_trip(exchange, operation)
                    collector.record_error(exchange, operation, "CircuitBreakerError")
                if reporter is not None:
                    reporter.report_rest_failure(
                        exchange, operation, cbe, circuit_opened=True
                    )
                raise cbe
            except Exception as exc:
                if collector is not None:
                    collector.record_error(exchange, operation, type(exc).__name__)
                    if cb and not was_opened and cb.opened:
                        collector.record_circuit_trip(exchange, operation)
                if reporter is not None:
                    reporter.report_rest_failure(
                        exchange,
                        operation,
                        exc,
                        circuit_opened=bool(cb and cb.opened),
                    )
                raise exc
            finally:
                if collector is not None:
                    duration_ms = (time.perf_counter() - start_time) * 1000
                    collector.record_duration(exchange, operation, duration_ms)

        return wrapper

    return decorator


class RestManager(ExchangeRestManager, RestRegistry):
    def __init__(
            self,
            metrics_collector: Optional[ExchangeMetricsCollector] = None,
            health_reporter: Optional[ExchangeHealthReporterInterface] = None,
    ):
        super().__init__()
        self._metrics_collector = metrics_collector
        self._health_reporter = health_reporter

    @property
    def metrics_collector(self) -> Optional[ExchangeMetricsCollector]:
        return self._metrics_collector

    @property
    def health_reporter(self) -> Optional[ExchangeHealthReporterInterface]:
        return self._health_reporter

    @_instrument_rest("get_market_data")
    @circuit(failure_threshold=5, expected_exception=(HTTPError, RuntimeError), recovery_timeout=60)
    def get_market_data(self, exchange: str, ticker_symbol: str) -> MarketData:
        service = self.get_service(exchange)
        builder = service.builder().market_data(ticker_symbol)
        return service.execute(builder)

    @_instrument_rest("get_account_balance")
    @circuit(failure_threshold=5, expected_exception=(HTTPError, RuntimeError), recovery_timeout=60)
    def _fetch_account_balance(self, exchange: str) -> List[AccountBalance]:
        service = self.get_service(exchange)
        builder = service.builder().account_balance()
        return service.execute(builder)

    @cached(cache=TTLCache(maxsize=1024, ttl=600))
    def _cached_account_balance(self, exchange: str) -> List[AccountBalance]:
        return self._fetch_account_balance(exchange)

    def get_account_balance(self, exchange: str, force_refresh: bool = False) -> List[AccountBalance]:
        if force_refresh:
            return self._fetch_account_balance(exchange)
        return self._cached_account_balance(exchange)


    @cached(cache=TTLCache(maxsize=1024, ttl=6000))
    @_instrument_rest("get_account_fees")
    @circuit(failure_threshold=5, expected_exception=(HTTPError, RuntimeError), recovery_timeout=60)
    def get_account_fees(self, exchange: str) -> Fees:
        service = self.get_service(exchange)
        builder = service.builder().account_fees()
        return service.execute(builder)

    @cached(cache=TTLCache(maxsize=1024, ttl=6000))
    @_instrument_rest("get_instrument_fees")
    @circuit(failure_threshold=5, expected_exception=(HTTPError, RuntimeError), recovery_timeout=60)
    def get_instrument_fees(self, exchange: str, ticker_symbol: str) -> Fees:
        service = self.get_service(exchange)
        builder = service.builder().instrument_fees(ticker_symbol)
        return service.execute(builder)

    @cached(cache=TTLCache(maxsize=1024, ttl=3600))
    @_instrument_rest("get_instrument_metadata")
    @circuit(failure_threshold=5, expected_exception=(HTTPError, RuntimeError), recovery_timeout=60)
    def get_instrument_metadata(
            self, exchange: str, ticker_symbol: str
    ) -> Optional[InstrumentMetadata]:
        service = self.get_service(exchange)
        builder = service.builder().instrument_metadata(ticker_symbol)
        return service.execute(builder)

    @_instrument_rest("get_order")
    @circuit(failure_threshold=5, expected_exception=(HTTPError, RuntimeError), recovery_timeout=60)
    def get_order(self, exchange: str, uuid: str) -> Any:
        service = self.get_service(exchange)
        builder = service.builder().get_order(uuid)
        return service.execute(builder)

    @_instrument_rest("get_open_orders")
    @circuit(failure_threshold=5, expected_exception=(HTTPError, RuntimeError), recovery_timeout=60)
    def get_open_orders(self, exchange: str, ticker_symbol: str = None) -> List[Order]:
        service = self.get_service(exchange)
        builder = service.builder().get_open_orders(ticker_symbol)
        return service.execute(builder)

    @_instrument_rest("place_order")
    def place_order(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            exchange: str,
            uuid: str,
            ticker_symbol: str,
            quantity: str,
            price: Decimal,
            trade_action: TradeAction,
            created_time: Optional[float] = None,
            metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        service = self.get_service(exchange)
        builder = service.builder().create_order(
            uuid, ticker_symbol, quantity, price, trade_action, created_time,
            metadata=metadata,
        )
        service.execute(builder)

    @_instrument_rest("cancel_order")
    def cancel_order(self, exchange: str, uuid: str) -> None:
        service = self.get_service(exchange)
        builder = service.builder().cancel_order(uuid)
        service.execute(builder)

    @_instrument_rest("get_candles")
    @circuit(failure_threshold=5, expected_exception=(HTTPError, RuntimeError), recovery_timeout=60)
    def get_candles(
            self,
            exchange: str,
            ticker_symbol: str,
            timeframe: Timeframe,
            start_time: Optional[float] = None,
            end_time: Optional[float] = None,
            limit: Optional[int] = None,
    ) -> List[Candle]:
        service = self.get_service(exchange)
        builder = service.builder().candles(
            ticker_symbol,
            timeframe,
            start_time=start_time,
            end_time=end_time,
            limit=limit,
        )
        return service.execute(builder)
