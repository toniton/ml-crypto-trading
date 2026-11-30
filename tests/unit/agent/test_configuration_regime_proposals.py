from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

from api.interfaces.backtest_request import BacktestRequest, ExecutionConfiguration
from api.interfaces.trade import Trade
from src.agent.configuration.backtest_regime_service import (
    BacktestRegimePerformanceService,
)
from src.agent.configuration.configuration_service import ConfigurationService
from src.agent.configuration.models import ConfigChange, ConfigurationProposal
from src.agent.configuration.nodes.generate_proposal import GenerateProposalNode
from src.agent.configuration.schema import ConfigurationSchema
from src.agent.router.models import (
    AgentGoal,
    AgentIntent,
    AgentRoute,
    ConfigurationAction,
)
from src.backtest.domain.result import BacktestResult
from src.backtest.domain.session import BacktestSession
from src.core.interfaces.execution_status import ExecutionStatus
from src.database.repositories.backtest_repository import BacktestRepository
from src.trading.regimes.market_regime import MarketRegime


def _raw_config() -> dict:
    return {
        "assets": [
            {
                "name": "BTC_USD",
                "base_ticker_symbol": "BTC",
                "quote_ticker_symbol": "USD",
                "exchange": "CRYPTO_DOT_COM",
                "min_quantity": 0.001,
                "quote_decimals": 2,
                "quantity_decimals": 4,
                "candles_timeframe": "HOUR1",
                "schedule": 1,
                "enabled": True,
                "consensus": {"buy": 1.0, "sell": 1.0},
                "strategies": [
                    {
                        "name": "TrendFollowingBuy",
                        "type": "DYNAMIC",
                        "action": "BUY",
                        "expression": "close > 0",
                        "enabled": True,
                        "weight": 1.0,
                    }
                ],
            }
        ]
    }


def _make_trade(
    trade_id: str,
    strategy: str,
    regime: str,
    pnl: str,
) -> Trade:
    pnl_val = Decimal(pnl)
    return Trade(
        trade_id=trade_id,
        ticker_symbol="BTC_USD",
        entry_order_uuid=f"entry_{trade_id}",
        exit_order_uuid=f"exit_{trade_id}",
        entry_price=Decimal("50000"),
        exit_price=Decimal("50000") + pnl_val,
        quantity=Decimal("1"),
        gross_pnl=pnl_val,
        fees=Decimal("0"),
        net_pnl=pnl_val,
        return_pct=pnl_val / Decimal("50000"),
        duration_seconds=3600.0,
        entry_timestamp=1_700_000_000.0,
        exit_timestamp=1_700_003_600.0,
        winning_strategy=strategy,
        entry_regime=regime,
    )


class TestConfigurationSchemaAllowedRegimes:
    def test_catalog_exposes_allowed_regimes_as_editable_enum_list(self) -> None:
        schema = ConfigurationSchema()
        fields = schema.build_field_catalog(_raw_config())
        by_path = {field.path: field for field in fields}

        path = "assets.BTC_USD.strategies.TrendFollowingBuy.allowed_regimes"
        assert path in by_path
        field = by_path[path]
        assert field.mutable is True
        assert field.type == "list[enum]"
        assert field.value is None
        assert any(
            MarketRegime.TRENDING_UP.value in constraint
            and MarketRegime.RANGING.value in constraint
            for constraint in field.constraints
        )

    def test_set_value_supports_allow_create_for_optional_strategy_field(self) -> None:
        raw = _raw_config()
        path = "assets.BTC_USD.strategies.TrendFollowingBuy.allowed_regimes"

        assert ConfigurationSchema.set_value(raw, path, ["TRENDING_UP"]) is False
        assert (
            ConfigurationSchema.set_value(
                raw, path, ["TRENDING_UP"], allow_create=True
            )
            is True
        )
        assert raw["assets"][0]["strategies"][0]["allowed_regimes"] == ["TRENDING_UP"]


class TestConfigurationServiceAllowedRegimesProposal:
    def test_validate_and_apply_proposal_adds_allowed_regimes_to_existing_strategy(
        self,
    ) -> None:
        vcs = MagicMock()
        vcs.checkout.return_value = _raw_config()
        service = ConfigurationService(vcs=vcs)

        proposal = ConfigurationProposal(
            summary="Restrict TrendFollowingBuy to TRENDING_UP",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies.TrendFollowingBuy.allowed_regimes",
                    old_value=None,
                    new_value=["TRENDING_UP", "RANGING"],
                    reason="Positive backtest PnL only in TRENDING_UP and RANGING",
                )
            ],
            expected_effect="Strategy only votes during TRENDING_UP or RANGING regimes.",
            risks=["Reduced trade frequency"],
        )

        validation = service.validate_proposal(proposal)
        assert validation.valid is True
        assert validation.errors == []

        patched, _ = service.apply_proposal(proposal)
        assert patched["assets"][0]["strategies"][0]["allowed_regimes"] == [
            "TRENDING_UP",
            "RANGING",
        ]

    def test_validate_proposal_rejects_invalid_regime_value(self) -> None:
        vcs = MagicMock()
        vcs.checkout.return_value = _raw_config()
        service = ConfigurationService(vcs=vcs)

        proposal = ConfigurationProposal(
            summary="Invalid regime test",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies.TrendFollowingBuy.allowed_regimes",
                    old_value=None,
                    new_value=["INVALID_REGIME"],
                    reason="Test invalid enum",
                )
            ],
            expected_effect="Should fail validation.",
            risks=[],
        )

        validation = service.validate_proposal(proposal)
        assert validation.valid is False
        assert validation.errors


class TestBacktestRegimePerformanceService:
    def test_formats_latest_completed_backtest_strategy_by_regime(self) -> None:
        completed_btc = BacktestSession(
            id="bt_btc_latest",
            ticker_symbol="BTC_USD",
            request=BacktestRequest(ticker_symbol="BTC_USD"),
            status=ExecutionStatus.COMPLETED,
        )
        failed_btc = BacktestSession(
            id="bt_btc_failed",
            ticker_symbol="BTC_USD",
            request=BacktestRequest(ticker_symbol="BTC_USD"),
            status=ExecutionStatus.FAILED,
        )
        completed_eth = BacktestSession(
            id="bt_eth_latest",
            ticker_symbol="ETH_USD",
            request=BacktestRequest(ticker_symbol="ETH_USD"),
            status=ExecutionStatus.COMPLETED,
        )

        btc_result = BacktestResult(
            session_id="bt_btc_latest",
            ticker_symbol="BTC_USD",
            initial_balance=Decimal("10000"),
            final_balance=Decimal("10030"),
            final_equity=Decimal("10030"),
            execution=ExecutionConfiguration(),
            trades=[
                _make_trade("t1", "TrendFollowingBuy", "TRENDING_UP", "50.0"),
                _make_trade("t2", "TrendFollowingBuy", "RANGING", "-20.0"),
            ],
        )

        repo = MagicMock(spec=BacktestRepository)
        repo.list_sessions.return_value = [failed_btc, completed_btc, completed_eth]
        repo.get_result.side_effect = lambda sid: (
            btc_result if sid == "bt_btc_latest" else None
        )

        db_manager = MagicMock()
        uow = db_manager.get_unit_of_work.return_value.__enter__.return_value
        uow.get_repository.return_value = repo

        service = BacktestRegimePerformanceService(db_manager=db_manager)
        summary = service.build_summary(target_asset="BTC_USD")

        assert "BACKTEST STRATEGY PERFORMANCE BY REGIME" in summary
        assert "Asset BTC_USD (backtest session bt_btc_latest)" in summary
        assert "Strategy TrendFollowingBuy" in summary
        assert "TRENDING_UP: net_pnl=+50.00" in summary
        assert "RANGING: net_pnl=-20.00" in summary
        assert "ETH_USD" not in summary


class TestGenerateProposalNodeRegimeContext:
    def test_injects_backtest_regime_summary_when_goal_mentions_regimes(self) -> None:
        llm = MagicMock()
        llm.get_tool.return_value = None
        expected_proposal = ConfigurationProposal(
            summary="Restrict strategies by regime (hypothesis)",
            changes=[],
            expected_effect="Only trade in profitable regimes.",
            risks=[],
        )
        llm.generate_structured.return_value = expected_proposal

        regime_service = MagicMock(spec=BacktestRegimePerformanceService)
        regime_service.build_summary.return_value = (
            "BACKTEST STRATEGY PERFORMANCE BY REGIME (latest completed backtests):\n"
            "Asset BTC_USD: TrendFollowingBuy -> TRENDING_UP +50.00"
        )

        service = MagicMock(spec=ConfigurationService)
        node = GenerateProposalNode(
            llm=llm,
            configuration_service=service,
            regime_performance_service=regime_service,
        )
        request = AgentRoute(
            target_agent="configuration",
            action=ConfigurationAction.MODIFY,
            goal=AgentGoal(
                intent=AgentIntent.CONFIGURATION,
                objective="Update strategies with the regimes they are most suitable based on backtest performance",
                target_asset="BTC_USD",
            ),
        )

        node({"request": request, "catalog_context": "catalog"})

        regime_service.build_summary.assert_called_once_with(target_asset="BTC_USD")
        call_kwargs = llm.generate_structured.call_args.kwargs
        assert "BACKTEST STRATEGY PERFORMANCE BY REGIME" in call_kwargs["prompt"]

    def test_skips_regime_summary_for_unrelated_config_goal(self) -> None:
        llm = MagicMock()
        llm.get_tool.return_value = None
        llm.generate_structured.return_value = ConfigurationProposal(
            summary="Raise min quantity (hypothesis)",
            changes=[],
            expected_effect="Avoid min notional errors.",
            risks=[],
        )

        regime_service = MagicMock(spec=BacktestRegimePerformanceService)
        service = MagicMock(spec=ConfigurationService)
        node = GenerateProposalNode(
            llm=llm,
            configuration_service=service,
            regime_performance_service=regime_service,
        )
        request = AgentRoute(
            target_agent="configuration",
            action=ConfigurationAction.MODIFY,
            goal=AgentGoal(
                intent=AgentIntent.CONFIGURATION,
                objective="Set min_quantity to 0.005",
                target_asset="BTC_USD",
            ),
        )

        node({"request": request, "catalog_context": "catalog"})

        regime_service.build_summary.assert_not_called()
