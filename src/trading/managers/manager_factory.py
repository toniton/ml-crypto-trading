from typing import Optional, Tuple

from src.events.message_event_bus import MessageEventBus
from src.exchange.factories.client_factory import ClientFactory
from src.metrics.collectors.exchange_metrics_collector import ExchangeMetricsCollector
from src.metrics.services.metric_service import MetricService
from src.trading.accounts.account_manager import AccountManager
from src.trading.consensus.consensus_manager import ConsensusManager
from src.trading.decision.decision_manager import DecisionManager
from src.trading.fees.fees_manager import FeesManager
from src.trading.health import (
    ExchangeHealthReporter,
    HealthMonitor,
    RecoveryConfig,
    TradingHealthState,
)
from src.trading.managers.manager_container import ManagerContainer
from src.trading.markets.market_data_manager import MarketDataManager
from src.trading.orders.order_manager import OrderManager
from src.trading.protection.portfolio_risk_manager import PortfolioRiskManager
from src.trading.protection.protection_manager import ProtectionManager
from src.trading.reconciliation.exchange_reconciliation_engine import (
    ExchangeReconciliationEngine,
)
from src.trading.session.in_memory_trading_journal import InMemoryTradingJournal
from src.trading.session.session_manager import SessionManager
from src.vcs.application import VCSService


class ManagerFactory:
    @staticmethod
    def build_manager_container(
            database_manager,
            assets,
            is_simulated: bool = False,
            synchronous_execution: bool = False,
            event_bus=None,
            metric_service: Optional[MetricService] = None,
            metrics_collector: Optional[ExchangeMetricsCollector] = None,
            config_vcs: Optional[VCSService] = None,
    ) -> Tuple[ManagerContainer, InMemoryTradingJournal]:
        event_bus = event_bus if event_bus is not None else MessageEventBus()
        trading_journal = InMemoryTradingJournal()
        health_monitor = HealthMonitor.create(
            event_bus=event_bus,
            recovery_config=RecoveryConfig(),
            initial_state=TradingHealthState.STARTING,
        )
        collector = metrics_collector or (
            ExchangeMetricsCollector(metric_service) if metric_service else None
        )
        health_reporter = (
            None
            if is_simulated
            else ExchangeHealthReporter(
                health_monitor=health_monitor, event_bus=event_bus
            )
        )
        websocket_manager = ClientFactory.create_websocket_manager(
            is_simulated,
            metrics_collector=collector,
            health_reporter=health_reporter,
        )
        rest_manager = ClientFactory.create_rest_manager(
            is_simulated,
            metrics_collector=collector,
            health_reporter=health_reporter,
        )
        session_manager = SessionManager(event_bus=event_bus, config_vcs=config_vcs)
        order_manager = OrderManager(
            database_manager, trading_journal, rest_manager, websocket_manager,
            synchronous_execution=synchronous_execution, event_bus=event_bus,
            session_manager=session_manager,
        )
        portfolio_risk_manager = PortfolioRiskManager(assets=assets, event_bus=event_bus)
        protection_manager = ProtectionManager()
        account_manager = AccountManager(
            assets, rest_manager, websocket_manager, session_manager, event_bus=event_bus
        )
        fees_manager = FeesManager(assets, rest_manager)
        decision_manager = DecisionManager(database_manager=database_manager, event_bus=event_bus)
        reconciliation_engine = ExchangeReconciliationEngine.create(
            account_manager=account_manager,
            order_manager=order_manager,
            session_manager=session_manager,
            fees_manager=fees_manager,
            rest_manager=rest_manager,
            assets=assets,
            event_bus=event_bus,
            protection_manager=protection_manager,
        )

        container = ManagerContainer(
            account_manager=account_manager,
            fees_manager=fees_manager,
            order_manager=order_manager,
            market_data_manager=MarketDataManager(rest_manager, websocket_manager, event_bus),
            consensus_manager=ConsensusManager(event_bus=event_bus),
            protection_manager=protection_manager,
            session_manager=session_manager,
            websocket_manager=websocket_manager,
            rest_manager=rest_manager,
            portfolio_risk_manager=portfolio_risk_manager,
            reconciliation_engine=reconciliation_engine,
            health_monitor=health_monitor,
            decision_manager=decision_manager,
        )
        return container, trading_journal
