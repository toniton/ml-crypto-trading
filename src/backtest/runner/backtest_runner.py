from __future__ import annotations

from dataclasses import replace
from queue import Queue
from typing import Mapping, Optional

from api.interfaces.asset import Asset
from api.interfaces.backtest_request import (BacktestRequest,
                                             ExecutionConfiguration)
from src.backtest.backtest_clock import BacktestClock
from src.backtest.backtest_engine import BacktestEngine
from src.backtest.backtest_event_bus import (BacktestDiagnosticEventBus,
                                             BacktestEventBus)
from src.backtest.backtest_infrastructure import BacktestInfrastructure
from src.backtest.backtest_rest_service import BacktestRestService
from src.backtest.backtest_result_collector import BacktestResultCollector
from src.backtest.backtest_trading_scheduler import BacktestTradingScheduler
from src.backtest.backtest_websocket_service import BacktestWebSocketService
from src.backtest.data.backtest_data_set import BacktestDataSet
from src.backtest.data.backtest_data_source_resolver import \
    BacktestDataSourceResolver
from src.backtest.domain.result import BacktestResult
from src.backtest.domain.session import BacktestSession
from src.backtest.events.domain_events import OrderFilledEvent
from src.backtest.execution.backtest_execution_engine import \
    BacktestExecutionEngine
from src.backtest.execution.execution_model import ExecutionModel
from src.backtest.execution.fees.percentage_fee import PercentageFee
from src.backtest.execution.latency.fixed_latency import FixedLatencyModel
from src.backtest.execution.slippage.fixed_tick_slippage import \
    FixedTickSlippage
from src.configuration.strategies_config import StrategiesConfig
from src.configuration.trading_config import TradingConfig
from src.core.interfaces.database_manager import DatabaseManager
from src.database.noop_database_manager import NoopDatabaseManager
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.recorder.market_data_store import MarketDataStore
from src.server.services.dataset_service import DatasetService
from src.trading.events.domain_events import (DecisionRejectedEvent,
                                              MarketRegimeObservedEvent,
                                              SignalGeneratedEvent,
                                              TradeClosedEvent)
from src.trading.managers.manager_container import ManagerContainer
from src.trading.managers.manager_factory import ManagerFactory
from src.trading.sizing import PositionSizer
from src.trading.strategies.strategy_registry import StrategyRegistry
from src.trading.trading_executor import TradingExecutor

EXECUTOR_DIAGNOSTIC_EVENT_TYPES: frozenset[str] = frozenset({
    SignalGeneratedEvent.__name__,
    DecisionRejectedEvent.__name__,
    MarketRegimeObservedEvent.__name__,
})


def build_execution_model(config: ExecutionConfiguration) -> ExecutionModel:
    return ExecutionModel(
        latency=FixedLatencyModel(config.latency_ms),
        slippage=FixedTickSlippage(config.slippage_ticks),
        fees=PercentageFee(config.fee_rate),
    )


class BacktestRunner:
    def __init__(
            self,
            db_manager: DatabaseManager = NoopDatabaseManager(),
            assets: Mapping[str, Asset] = None,
            strategy_registry: Optional[StrategyRegistry] = None,
            activity_queue: Optional[Queue] = None,
            dynamic_quantity: Optional[str] = None,
            data_source_resolver: Optional[BacktestDataSourceResolver] = None,
    ):
        self._db_manager = db_manager
        self._assets = assets
        self._strategy_registry = (
            strategy_registry
            if strategy_registry is not None
            else StrategyRegistry(StrategiesConfig().strategies)
        )
        self._activity_queue = activity_queue or Queue()
        self._dynamic_quantity = dynamic_quantity
        self._resolver = data_source_resolver or BacktestDataSourceResolver(
            market_data_store=MarketDataStore(),
            dataset_service=DatasetService(),
        )

    def with_config(self, trading_config: TradingConfig) -> "BacktestRunner":
        return BacktestRunner(
            db_manager=self._db_manager,
            assets={asset.ticker_symbol: asset for asset in trading_config.assets},
            strategy_registry=self._strategy_registry,
            activity_queue=self._activity_queue,
            dynamic_quantity=trading_config.dynamic_quantity,
            data_source_resolver=self._resolver,
        )

    def run(self, requests: list[BacktestRequest]) -> list[BacktestResult]:
        if not requests:
            return []

        assets = [self._resolve_asset(request.ticker_symbol) for request in requests]
        engine, bus, managers = self._build_engine(requests, assets)

        results = []
        try:
            for asset, request in zip(assets, requests):
                session = BacktestSession(ticker_symbol=request.ticker_symbol, request=request)
                results.append(self._run_session(session, asset, engine, bus, managers))
        finally:
            engine.stop()
            managers.order_manager.stop()
        return results

    def run_one(self, request: BacktestRequest) -> BacktestResult:
        return self.run_session(BacktestSession(ticker_symbol=request.ticker_symbol, request=request))

    def run_session(self, session: BacktestSession) -> BacktestResult:
        asset = self._resolve_asset(session.request.ticker_symbol)
        engine, bus, managers = self._build_engine([session.request], [asset])
        try:
            return self._run_session(session, asset, engine, bus, managers)
        finally:
            engine.stop()
            managers.order_manager.stop()

    def _build_engine(self, requests, assets):  # pylint: disable=too-many-locals
        first = requests[0]
        datasets = self._load_datasets(requests, assets)
        timestamps = {symbol: list(dataset.timestamps) for symbol, dataset in datasets.items()}
        clock = BacktestClock(timestamps, tick_delay=0.0)
        bus = BacktestEventBus()
        execution_engine = BacktestExecutionEngine(
            clock=clock,
            datasets=datasets,
            bus=bus,
            execution_model=build_execution_model(first.execution),
            assets={asset.ticker_symbol: asset for asset in assets},
            initial_balance=first.initial_balance,
        )

        managers, _ = ManagerFactory.build_manager_container(
            self._db_manager, assets, synchronous_execution=True
        )
        managers.rest_manager.register_service(BacktestRestService(clock, bus, datasets, execution_engine))
        managers.websocket_manager.register_service(BacktestWebSocketService(bus))

        scheduler = BacktestTradingScheduler(clock)
        executor = TradingExecutor(
            assets=assets,
            manager_container=managers,
            activity_queue=self._activity_queue,
            position_sizer=PositionSizer(
                global_formula=self._dynamic_quantity,
                assets=assets,
            ),
            strategies_registry=self._strategy_registry,
            event_bus=BacktestDiagnosticEventBus(bus, EXECUTOR_DIAGNOSTIC_EVENT_TYPES),
        )
        infrastructure = BacktestInfrastructure(
            clock=clock, datasets=datasets, bus=bus, execution_engine=execution_engine
        )
        warmup_cutoff = (
            int(first.start_time.timestamp())
            if first.warmup_start_time is not None and first.start_time is not None
            else None
        )
        engine = BacktestEngine(
            scheduler,
            executor,
            infrastructure=infrastructure,
            assets=assets,
            warmup_cutoff_timestamp=warmup_cutoff,
        )

        engine.start_application()
        return engine, bus, managers

    @staticmethod
    def _run_session(
            session: BacktestSession,
            asset: Asset,
            engine: BacktestEngine,
            bus: BacktestEventBus,
            managers: ManagerContainer,
    ) -> BacktestResult:
        session_manager = managers.session_manager
        collector = BacktestResultCollector(bus)
        if session_manager.is_running.is_set():
            session_manager.end_session()
        session_manager.create_session(
            session_id=session.id,
            commit_hash=session.commit_hash or "HEAD",
        )
        session_manager.init_asset_balance(asset, starting_balance=session.request.initial_balance)
        session_manager.start_session()

        def _on_order_filled(event: OrderFilledEvent) -> None:
            if event.order:
                trades = session_manager.record_order_fill(event.order)
                for trade in trades:
                    bus.publish(TradeClosedEvent(symbol=event.order.ticker_symbol, trade=trade))

        bus.subscribe_callback(OrderFilledEvent, _on_order_filled)

        session.start()
        try:
            engine.run([asset])
            result = collector.build_result(session)
        except Exception as exc:  # pylint: disable=broad-except
            session.fail(str(exc))
            raise
        finally:
            if session_manager.is_running.is_set():
                session_manager.end_session()
        session.complete(result)
        return result

    def configured_exchange_for(self, ticker_symbol: str) -> Optional[str]:
        """Return the configured execution venue for a ticker, excluding BACKTEST."""
        if not self._assets:
            return None
        asset = self._assets.get(ticker_symbol)
        if asset is None or asset.exchange == ExchangeProvidersEnum.BACKTEST:
            return None
        return asset.exchange.value

    def _resolve_asset(self, ticker_symbol: str) -> Asset:
        asset = self._assets.get(ticker_symbol)
        if asset is None:
            raise ValueError(
                f"Asset '{ticker_symbol}' not found. Available: {sorted(self._assets)}"
            )
        return self._as_backtest_asset(asset)

    @staticmethod
    def _as_backtest_asset(asset: Asset) -> Asset:
        # Backtest services register under the BACKTEST provider and Asset.enabled only
        # governs live trading; normalize both so disabled live assets still simulate.
        if asset.exchange == ExchangeProvidersEnum.BACKTEST and asset.enabled:
            return asset
        return replace(asset, exchange=ExchangeProvidersEnum.BACKTEST, enabled=True)

    def _load_datasets(
            self,
            requests: list[BacktestRequest],
            assets: list[Asset],
    ) -> dict[str, BacktestDataSet]:
        datasets: dict[str, BacktestDataSet] = {}
        for asset, request in zip(assets, requests):
            effective_request = request
            if effective_request.expected_exchange is None:
                configured_exchange = self.configured_exchange_for(
                    effective_request.ticker_symbol
                )
                if configured_exchange is not None:
                    effective_request = replace(
                        effective_request,
                        expected_exchange=configured_exchange,
                    )
            source = self._resolver.resolve(effective_request.data_source)
            datasets[asset.ticker_symbol] = source.load(effective_request)
        return datasets
