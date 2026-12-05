import unittest
from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import MagicMock

from api.interfaces.asset import Asset
from api.interfaces.backtest_request import ExecutionConfiguration
from src.agent.backtest.backtest_service import BacktestService
from src.agent.configuration.configuration_service import ConfigurationService
from src.agent.oracle.oracle_service import OracleService
from src.backtest.analysis.drift_detector import BacktestDriftDetector, DriftReport
from src.backtest.domain.result import BacktestResult, PortfolioSnapshot
from src.configuration.llm_config import LlmConfig, ToolConfig, ToolRegistryConfig
from src.core.interfaces.database_manager import DatabaseManager
from src.core.interfaces.trading_journal import TradingJournal
from src.database.repositories.providers.postgres_backtest_repository import (
    PostgresBacktestRepository,
)
from src.database.repositories.providers.postgres_experiment_repository import (
    PostgresExperimentRepository,
)
from src.database.repositories.providers.postgres_trade_repository import (
    PostgresTradeRepository,
)
from src.exchange.managers.rest_manager import RestManager
from src.llm.tools.research_report_tool import ResearchReportTool
from src.llm.tools.tool_factory import ToolFactory
from src.metrics.services.metric_service import MetricService
from src.server.services.walk_forward_application_service import (
    WalkForwardApplicationService,
)
from src.server.timeline_projector import TimelineProjector
from src.trading.accounts.account_manager import AccountManager
from src.trading.consensus.consensus_manager import ConsensusManager
from src.trading.decision.decision_manager import DecisionManager
from src.trading.fees.fees_manager import FeesManager
from src.trading.health.health_monitor import HealthMonitor
from src.trading.managers.manager_container import ManagerContainer
from src.trading.markets.market_data_manager import MarketDataManager
from src.trading.orders.order_manager import OrderManager
from src.trading.protection.portfolio_risk_manager import PortfolioRiskManager
from src.trading.session.session_manager import SessionManager
from src.vcs.application.service import VCSService


class TestToolFactory(unittest.TestCase):
    def _create_mock_managers(self) -> ManagerContainer:
        managers = MagicMock(spec=ManagerContainer)
        managers.fees_manager = MagicMock(spec=FeesManager)
        managers.market_data_manager = MagicMock(spec=MarketDataManager)
        managers.order_manager = MagicMock(spec=OrderManager)
        managers.account_manager = MagicMock(spec=AccountManager)
        managers.session_manager = MagicMock(spec=SessionManager)
        managers.consensus_manager = MagicMock(spec=ConsensusManager)
        managers.rest_manager = MagicMock(spec=RestManager)
        managers.portfolio_risk_manager = MagicMock(spec=PortfolioRiskManager)
        managers.decision_manager = MagicMock(spec=DecisionManager)
        managers.health_monitor = MagicMock(spec=HealthMonitor)
        return managers

    def test_build_core_trading_tools(self):
        managers = self._create_mock_managers()
        mock_asset = MagicMock(spec=Asset)
        trading_journal = MagicMock(spec=TradingJournal)

        core_tools = ToolFactory.build_core_trading_tools(
            managers=managers,
            assets=[mock_asset],
            trading_journal=trading_journal,
        )

        expected_tools = [
            "trading_context",
            "exchange_fees",
            "market_statistics",
            "open_orders",
            "account_balance",
            "position",
            "session_summary",
            "consensus",
            "strategy_votes",
            "inspect_trading_decision",
            "exchange_read",
            "portfolio_summary",
            "trading_health",
            "recent_trades",
        ]
        for name in expected_tools:
            self.assertIn(name, core_tools)

    def test_build_vcs_tools(self):
        vcs = MagicMock(spec=VCSService)
        tools = ToolFactory.build_vcs_tools(vcs=vcs)
        self.assertIn("configuration", tools)
        self.assertIn("configuration_history", tools)

    def test_build_backtest_tools(self):
        backtest_service = MagicMock(spec=BacktestService)
        trading_journal = MagicMock(spec=TradingJournal)
        tools = ToolFactory.build_backtest_tools(backtest_service, trading_journal)
        self.assertIn("backtest", tools)
        self.assertIn("backtest_drift", tools)

    def test_build_metric_tools(self):
        metric_service = MagicMock(spec=MetricService)
        tools = ToolFactory.build_metric_tools(metric_service)
        self.assertIn("metrics", tools)

    def test_build_attribution_tools(self):
        db_manager = MagicMock(spec=DatabaseManager)
        session_manager = MagicMock(spec=SessionManager)
        tools = ToolFactory.build_attribution_tools(db_manager, session_manager)
        self.assertIn("trade_attribution", tools)
        self.assertNotIn("strategy_optimizer", tools)

        config_service = MagicMock(spec=ConfigurationService)
        tools_with_config = ToolFactory.build_attribution_tools(db_manager, session_manager, config_service)
        self.assertIn("trade_attribution", tools_with_config)
        self.assertIn("strategy_optimizer", tools_with_config)

    def test_build_oracle_tools(self):
        oracle_service = MagicMock(spec=OracleService)
        timeline_projector = MagicMock(spec=TimelineProjector)
        tools = ToolFactory.build_oracle_tools(oracle_service, timeline_projector)
        self.assertIn("trading_summary", tools)
        self.assertIn("analyze_trading_state", tools)

    def test_build_walk_forward_tools(self):
        wf_service = MagicMock(spec=WalkForwardApplicationService)
        tools = ToolFactory.build_walk_forward_tools(wf_service)
        self.assertIn("walk_forward", tools)

    def test_build_tool_map_and_filtering(self):
        managers = self._create_mock_managers()
        mock_asset = MagicMock(spec=Asset)
        wf_service = MagicMock(spec=WalkForwardApplicationService)

        tool_map = ToolFactory.build_tool_map(
            managers=managers,
            assets=[mock_asset],
            trading_journal=MagicMock(spec=TradingJournal),
            vcs=MagicMock(spec=VCSService),
            oracle_service=MagicMock(spec=OracleService),
            timeline_projector=MagicMock(spec=TimelineProjector),
            backtest_service=MagicMock(spec=BacktestService),
            metric_service=MagicMock(spec=MetricService),
            db_manager=MagicMock(spec=DatabaseManager),
            walk_forward_service=wf_service,
        )

        self.assertIn("walk_forward", tool_map)

        self.assertIn("trading_context", tool_map)
        self.assertIn("exchange_fees", tool_map)
        self.assertIn("market_statistics", tool_map)
        self.assertIn("open_orders", tool_map)
        self.assertIn("account_balance", tool_map)
        self.assertIn("position", tool_map)
        self.assertIn("recent_trades", tool_map)
        self.assertIn("consensus", tool_map)
        self.assertIn("strategy_votes", tool_map)
        self.assertIn("configuration", tool_map)
        self.assertIn("configuration_history", tool_map)
        self.assertIn("session_summary", tool_map)
        self.assertIn("trading_summary", tool_map)
        self.assertIn("analyze_trading_state", tool_map)
        self.assertIn("backtest", tool_map)
        self.assertIn("backtest_drift", tool_map)
        self.assertIn("metrics", tool_map)
        self.assertIn("trade_attribution", tool_map)
        self.assertIn("strategy_optimizer", tool_map)
        self.assertIn("inspect_trading_decision", tool_map)
        self.assertIn("exchange_read", tool_map)
        self.assertIn("portfolio_summary", tool_map)
        self.assertIn("trading_health", tool_map)
        self.assertIn("get_research_report", tool_map)

        # Test filtering disabled tools
        config = LlmConfig.model_construct(
            tools=ToolRegistryConfig(
                bot_tools=[
                    ToolConfig(name="trading_context", enabled=True),
                    ToolConfig(name="exchange_fees", enabled=False),
                ]
            )
        )
        enabled_tools = ToolFactory.get_enabled_tools(
            {"trading_context": tool_map["trading_context"], "exchange_fees": tool_map["exchange_fees"]},
            config,
        )
        self.assertEqual(len(enabled_tools), 1)

    @staticmethod
    def _create_research_db_manager() -> MagicMock:
        snapshots = [
            PortfolioSnapshot(
                timestamp=1000 + i * 60,
                cash=Decimal(str(10_000 + i * 25)),
                positions={},
                equity=Decimal(str(10_000 + i * 25)),
            )
            for i in range(8)
        ]
        bt_result = BacktestResult(
            session_id="sess_btc",
            ticker_symbol="BTC_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal("10175"),
            final_equity=Decimal("10175"),
            execution=ExecutionConfiguration(),
            portfolio_snapshots=snapshots,
        )
        bt_repo = MagicMock()
        bt_repo.get_result.return_value = bt_result
        exp_repo = MagicMock()
        exp_repo.list_experiments.return_value = [
            {
                "ticker_symbol": "BTC_USD",
                "status": "COMPLETED",
                "base_commit_hash": "abc1234",
                "run_bindings": [{"backtest_session_id": "sess_btc"}],
            }
        ]
        trade_repo = MagicMock()
        trade_repo.get_recent_by_ticker_symbol.return_value = []
        repos = {
            PostgresBacktestRepository: bt_repo,
            PostgresExperimentRepository: exp_repo,
            PostgresTradeRepository: trade_repo,
        }
        uow = MagicMock()
        uow.get_repository.side_effect = repos.get

        @contextmanager
        def _uow_ctx():
            yield uow

        db_manager = MagicMock(spec=DatabaseManager)
        db_manager.get_unit_of_work.side_effect = _uow_ctx
        return db_manager

    def test_build_tool_map_wires_drift_detector_into_research_report_tool(self):
        managers = self._create_mock_managers()
        mock_asset = MagicMock(spec=Asset)
        db_manager = self._create_research_db_manager()
        drift_detector = MagicMock(spec=BacktestDriftDetector)
        drift_detector.detect.return_value = DriftReport(
            ticker_symbol="BTC_USD",
            simulated_fill_count=2,
            live_fill_count=1,
            simulated_quantity=Decimal("2"),
            live_quantity=Decimal("1"),
            simulated_average_price=Decimal("100"),
            live_average_price=Decimal("100"),
            fill_count_drift=-1,
            quantity_drift=Decimal("-1"),
            price_drift=Decimal("0"),
            drifted=True,
        )

        tool_map = ToolFactory.build_tool_map(
            managers=managers,
            assets=[mock_asset],
            trading_journal=MagicMock(spec=TradingJournal),
            db_manager=db_manager,
            drift_detector=drift_detector,
        )

        report_tool = tool_map["get_research_report"]
        self.assertIsInstance(report_tool, ResearchReportTool)
        report_tool.invoke({"ticker_symbol": "BTC_USD"})
        drift_detector.detect.assert_called_once_with("BTC_USD", commit_hash=None)

    def test_build_tool_map_wires_fallback_drift_detector_into_research_report_tool(self):
        managers = self._create_mock_managers()
        mock_asset = MagicMock(spec=Asset)
        db_manager = self._create_research_db_manager()
        backtest_service = MagicMock(spec=BacktestService)
        trading_journal = MagicMock(spec=TradingJournal)

        tool_map = ToolFactory.build_tool_map(
            managers=managers,
            assets=[mock_asset],
            trading_journal=trading_journal,
            backtest_service=backtest_service,
            db_manager=db_manager,
        )

        report_tool = tool_map["get_research_report"]
        self.assertIsInstance(report_tool, ResearchReportTool)
        report_tool.invoke({"ticker_symbol": "BTC_USD"})
        backtest_service.build_request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
