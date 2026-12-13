from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from api.interfaces.asset import Asset
from api.interfaces.asset_schedule import AssetSchedule
from api.interfaces.candle import Candle
from api.interfaces.market_data import MarketData
from api.interfaces.timeframe import Timeframe
from api.interfaces.trade import Trade
from api.interfaces.trade_action import TradeAction
from api.interfaces.trading_context import TradingContext
from src.agent.configuration.configuration_service import ConfigurationService
from src.agent.configuration.graph import ConfigurationGraph
from src.agent.configuration.grounding import ProposalGroundingBuilder
from src.agent.configuration.nodes.generate_proposal import GenerateProposalNode
from src.agent.configuration.prompts import (
    CONFIGURATION_PROPOSAL_PROMPT,
    VALIDATION_ERROR_PROMPT,
)
from src.agent.configuration.schema import TRADING_CONFIG_ADAPTER, ConfigurationSchema
from src.agent.router.models import AgentGoal, AgentIntent, AgentRoute
from src.configuration.strategy_config import StrategyConfig, StrategyType
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.proposals.optimizer_proposal_builder import OptimizerProposalBuilder
from src.trading.analytics.strategy_optimizer import StrategyOptimizer
from src.trading.consensus.consensus_factor import ConsensusFactor
from src.trading.consensus.consensus_manager import ConsensusManager
from src.trading.consensus.strategies.hammer_accumulation_strategy import (
    HammerAccumulationStrategy,
)
from src.trading.regimes.market_regime import MarketRegime
from src.trading.strategies.strategy_registry import StrategyRegistry
from src.trading.strategies.strategy_resolver import StrategyResolver
from src.trading.strategies.strategy_weight_resolver import StrategyWeightResolver
from src.vcs.application.service import VCSService
from src.vcs.domain.diff import ConfigChange, ConfigurationProposal
from tests.unit.agent.fakes import FakeLlmAdapter


def _make_raw_config() -> dict:
    return {
        "assets": [
            {
                "base_ticker_symbol": "BTC",
                "quote_ticker_symbol": "USD",
                "quote_decimals": 2,
                "name": "Bitcoin",
                "exchange": "CRYPTO_DOT_COM",
                "min_quantity": 0.001,
                "quantity_decimals": 4,
                "schedule": 1,
                "candles_timeframe": "MIN1",
                "enabled": True,
                "consensus": {"buy": 0.5, "sell": 0.5},
                "guard_config": None,
                "portfolio": None,
                "strategies": [
                    {
                        "name": "RsiOversoldBuy",
                        "type": "DYNAMIC",
                        "action": "BUY",
                        "expression": "rsi(14) < 30",
                        "enabled": True,
                        "weight": 1.0,
                        "schedule": None,
                    },
                    {
                        "name": "RsiOverboughtSell",
                        "type": "DYNAMIC",
                        "action": "SELL",
                        "expression": "rsi(14) > 75",
                        "enabled": True,
                        "weight": 1.0,
                        "schedule": None,
                    },
                ],
            }
        ]
    }


def _make_service(raw_config: dict | None = None) -> ConfigurationService:
    vcs = MagicMock()
    vcs.checkout.return_value = raw_config if raw_config is not None else _make_raw_config()
    predefined = [
        StrategyConfig(
            name="TrendFollowingBuy",
            type=StrategyType.DYNAMIC,
            action=TradeAction.BUY,
            expression="sma(20) > sma(50)",
        )
    ]
    return ConfigurationService(vcs=vcs, strategy_registry=StrategyRegistry(predefined))


class TestStrategyConfigRegimes:
    def test_deduplicates_allowed_regimes_and_parses_regime_weights(self) -> None:
        cfg = StrategyConfig(
            name="TrendBuy",
            type=StrategyType.DYNAMIC,
            action=TradeAction.BUY,
            expression="close > sma(20)",
            allowed_regimes=[MarketRegime.TRENDING_UP, MarketRegime.TRENDING_UP, MarketRegime.RANGING],
            regime_weights={"TRENDING_UP": "1,5", "RANGING": 0.5},
        )
        assert cfg.allowed_regimes == [MarketRegime.TRENDING_UP, MarketRegime.RANGING]
        assert cfg.regime_weights == {MarketRegime.TRENDING_UP: 1.5, MarketRegime.RANGING: 0.5}

    def test_rejects_out_of_bounds_regime_weight(self) -> None:
        with pytest.raises(ValidationError):
            StrategyConfig(
                name="TrendBuy",
                type=StrategyType.DYNAMIC,
                action=TradeAction.BUY,
                expression="close > sma(20)",
                regime_weights={MarketRegime.TRENDING_UP: 12.0},
            )


class TestRegimeWeightResolutionAndConsensus:
    def test_weight_resolver_enforces_allowed_regimes_and_overrides(self) -> None:
        ts = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
        cfg = StrategyConfig(
            name="TrendBuy",
            type=StrategyType.DYNAMIC,
            action=TradeAction.BUY,
            expression="close > sma(20)",
            weight=1.0,
            allowed_regimes=[MarketRegime.TRENDING_UP, MarketRegime.RANGING],
            regime_weights={MarketRegime.TRENDING_UP: 2.0, MarketRegime.HIGH_VOLATILITY: 3.0},
        )
        assert StrategyWeightResolver.resolve_effective_weight(cfg, ts, regime=MarketRegime.TRENDING_UP) == 2.0
        assert StrategyWeightResolver.resolve_effective_weight(cfg, ts, regime=MarketRegime.RANGING) == 1.0
        assert StrategyWeightResolver.resolve_effective_weight(cfg, ts, regime=MarketRegime.HIGH_VOLATILITY) == 0.0
        # Fail-closed on UNKNOWN and None per #160 regime gating semantics
        assert StrategyWeightResolver.resolve_effective_weight(cfg, ts, regime=MarketRegime.UNKNOWN) == 0.0
        assert StrategyWeightResolver.resolve_effective_weight(cfg, ts, regime=None) == 0.0

    def test_strategy_resolver_propagates_regime_fields_and_consensus_uses_context_regime(self) -> None:
        asset = Asset(
            base_ticker_symbol="BTC",
            quote_ticker_symbol="USD",
            quote_decimals=2,
            name="Bitcoin",
            exchange=ExchangeProvidersEnum.CRYPTO_DOT_COM,
            min_quantity=0.001,
            quantity_decimals=4,
            schedule=AssetSchedule.EVERY_MINUTE,
            candles_timeframe=Timeframe.MIN1,
            consensus=ConsensusFactor(buy=0.5, sell=0.5),
            strategies=[
                StrategyConfig(
                    name="TrendBuy",
                    type=StrategyType.DYNAMIC,
                    action=TradeAction.BUY,
                    expression="close > 0",
                    weight=1.0,
                    allowed_regimes=[MarketRegime.TRENDING_UP],
                    regime_weights={MarketRegime.TRENDING_UP: 2.0},
                ),
                StrategyConfig(
                    name="HammerAccumulationStrategy",
                    type=StrategyType.STATIC,
                    class_name="HammerAccumulationStrategy",
                    action=TradeAction.BUY,
                    weight=1.0,
                    allowed_regimes=[MarketRegime.RANGING],
                ),
            ],
        )
        resolved = StrategyResolver.resolve_asset(asset)
        by_name = {s.name: s for s in resolved}
        assert by_name["TrendBuy"].allowed_regimes == frozenset({MarketRegime.TRENDING_UP})
        assert by_name["TrendBuy"].regime_weights == {MarketRegime.TRENDING_UP: 2.0}
        assert by_name["HammerAccumulationStrategy"].allowed_regimes == frozenset({MarketRegime.RANGING})

        manager = ConsensusManager()
        manager.set_factors([asset])
        manager.register_strategy(by_name["TrendBuy"])

        market_data = MarketData(
            bid_price=Decimal("100"),
            ask_price=Decimal("101"),
            high_price=Decimal("102"),
            low_price=Decimal("98"),
            close_price=Decimal("100.5"),
            volume=Decimal("10"),
            timestamp=1700000000.0,
        )
        candles = [
            Candle(
                start_time=1700000000,
                open=Decimal("99"),
                high=Decimal("102"),
                low=Decimal("98"),
                close=Decimal("100.5"),
                volume=Decimal("10"),
            )
        ]

        ctx_down = TradingContext(
            ticker_symbol="BTC_USD",
            exchange="CRYPTO_DOT_COM",
            starting_balance=Decimal("1000"),
            regime=MarketRegime.TRENDING_DOWN.value,
        )
        decision_down = manager.evaluate(TradeAction.BUY, "BTC_USD", ctx_down, market_data, candles)
        assert decision_down.weights["TrendBuy"] == 0.0
        assert decision_down.quorum is False

        ctx_up = TradingContext(
            ticker_symbol="BTC_USD",
            exchange="CRYPTO_DOT_COM",
            starting_balance=Decimal("1000"),
            regime=MarketRegime.TRENDING_UP.value,
        )
        decision_up = manager.evaluate(TradeAction.BUY, "BTC_USD", ctx_up, market_data, candles)
        assert decision_up.weights["TrendBuy"] == 2.0
        assert decision_up.quorum is True


class TestConfigurationSchemaAndService:
    def test_schema_expands_nested_portfolio_health_and_schedule_fields(self) -> None:
        schema = ConfigurationSchema()
        fields = schema.build_field_catalog(_make_raw_config())
        paths = {f.path for f in fields}

        assert "portfolio.exposure.max_total" in paths
        assert "portfolio.regime.high_volatility_threshold" in paths
        assert "portfolio.guard.max_drawdown" in paths
        assert "health.recovery.stable_period_seconds" in paths
        assert "health.thresholds.market_data_stale_seconds" in paths
        assert "assets.BTC_USD.portfolio.regime.period" in paths
        assert "assets.BTC_USD.strategies.RsiOversoldBuy.schedule.timezone" in paths
        assert "assets.BTC_USD.strategies.RsiOversoldBuy.schedule.windows" in paths
        assert "assets.BTC_USD.strategies.RsiOversoldBuy.allowed_regimes" in paths
        assert "assets.BTC_USD.strategies.RsiOversoldBuy.regime_weights" in paths

    def test_set_value_initializes_none_optional_sections(self) -> None:
        service = _make_service()
        proposal = ConfigurationProposal(
            summary="Enable asset regime override and schedule windows",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.portfolio.regime.period",
                    old_value=None,
                    new_value=30,
                    reason="Use 30-bar regime lookback for BTC_USD",
                ),
                ConfigChange(
                    path="assets.BTC_USD.strategies.RsiOversoldBuy.allowed_regimes",
                    old_value=None,
                    new_value=["RANGING", "TRENDING_UP"],
                    reason="Restrict RSI buy to favorable regimes",
                ),
            ],
        )
        result = service.validate_proposal(proposal)
        assert result.valid is True, result.errors
        patched, _ = service.apply_proposal(proposal)
        assert patched["assets"][0]["portfolio"]["regime"]["period"] == 30
        assert patched["assets"][0]["strategies"][0]["allowed_regimes"] == ["RANGING", "TRENDING_UP"]

    def test_add_and_remove_strategy_validation_and_warnings(self) -> None:
        service = _make_service()

        add_proposal = ConfigurationProposal(
            summary="Add regime-gated trend strategy",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies.RegimeTrendBuy",
                    operation="add",
                    new_value={
                        "name": "RegimeTrendBuy",
                        "type": "DYNAMIC",
                        "action": "BUY",
                        "expression": "sma(20) > sma(50) and regime() == 'TRENDING_UP'",
                        "enabled": True,
                        "weight": 1.5,
                        "allowed_regimes": ["TRENDING_UP"],
                    },
                    reason="Add trend strategy for uptrends",
                )
            ],
        )
        add_result = service.validate_proposal(add_proposal)
        assert add_result.valid is True, add_result.errors
        patched, _ = service.apply_proposal(add_proposal)
        names = [s["name"] for s in patched["assets"][0]["strategies"]]
        assert "RegimeTrendBuy" in names

        bad_static = ConfigurationProposal(
            summary="Add invalid static class",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies.FakeStatic",
                    operation="add",
                    new_value={
                        "name": "FakeStatic",
                        "type": "STATIC",
                        "class_name": "NonExistentStrategyClass",
                        "action": "BUY",
                    },
                    reason="Test invalid class",
                )
            ],
        )
        bad_result = service.validate_proposal(bad_static)
        assert bad_result.valid is False
        assert any("unknown class" in err.lower() for err in bad_result.errors)

        remove_last_buy = ConfigurationProposal(
            summary="Remove only BUY strategy",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies.RsiOversoldBuy",
                    operation="remove",
                    reason="Testing coverage warning",
                )
            ],
        )
        remove_result = service.validate_proposal(remove_last_buy)
        assert remove_result.valid is True
        assert any("no enabled BUY strategies" in w for w in remove_result.warnings)

    def test_configuration_view_exposes_strategy_weights_and_regimes(self) -> None:
        raw = _make_raw_config()
        raw["assets"][0]["strategies"][0]["allowed_regimes"] = ["RANGING"]
        raw["assets"][0]["strategies"][0]["regime_weights"] = {"RANGING": 1.5}
        service = _make_service(raw)
        view = service.build_configuration_view("BTC_USD")
        section_titles = {s.title for s in view.sections}
        assert "Market regime overrides" in section_titles
        card = next(c for c in view.strategies if c.name == "RsiOversoldBuy")
        assert card.weight == 1.0
        assert card.allowed_regimes == ["RANGING"]
        assert card.regime_weights == {"RANGING": 1.5}


class TestGroundingAndOptimizerRegimes:
    def test_grounding_builder_renders_strategy_expression_and_regime_attribution(self) -> None:
        predefined = [
            StrategyConfig(
                name="TrendFollowingBuy",
                type=StrategyType.DYNAMIC,
                action=TradeAction.BUY,
                expression="sma(20) > sma(50)",
            )
        ]
        registry = StrategyRegistry(predefined)
        trades = [
            Trade.create(
                ticker_symbol="BTC_USD",
                entry_order_uuid=f"e-{i}",
                exit_order_uuid=f"x-{i}",
                quantity=Decimal("0.1"),
                entry_price=Decimal("100"),
                exit_price=Decimal("110"),
                entry_fee=Decimal("0"),
                exit_fee=Decimal("0"),
                entry_timestamp=1700000000.0 + i * 3600,
                exit_timestamp=1700001800.0 + i * 3600,
                entry_regime="TRENDING_UP",
                entry_strategy_attributions={"TrendFollowingBuy": 1.0},
            )
            for i in range(6)
        ]
        trade_repo = MagicMock()
        trade_repo.get_by_exit_range.return_value = trades
        uow = MagicMock()
        uow.get_repository.return_value = trade_repo
        db_manager = MagicMock()
        db_manager.get_unit_of_work.return_value.__enter__.return_value = uow

        builder = ProposalGroundingBuilder()
        text = builder.build_grounding_context(
            strategy_registry=registry,
            db_manager=db_manager,
            ticker_symbol="BTC_USD",
        )
        assert "TrendFollowingBuy" in text
        assert "HammerAccumulationStrategy" in text
        assert "regime(period: int = 20)" in text
        assert "HISTORICAL REGIME ATTRIBUTION (BTC_USD" in text
        assert "TRENDING_UP" in text

    def test_optimizer_proposes_regime_weights_and_allowed_regimes(self) -> None:
        trades: list[Trade] = []
        base_ts = 1700000000.0
        # 8 winning trades in TRENDING_UP
        for i in range(8):
            trades.append(
                Trade.create(
                    ticker_symbol="BTC_USD",
                    entry_order_uuid=f"eu-{i}",
                    exit_order_uuid=f"xu-{i}",
                    quantity=Decimal("1"),
                    entry_price=Decimal("100"),
                    exit_price=Decimal("110"),
                    entry_fee=Decimal("0"),
                    exit_fee=Decimal("0"),
                    entry_timestamp=base_ts + i * 3600,
                    exit_timestamp=base_ts + i * 3600 + 1800,
                    entry_regime="TRENDING_UP",
                    entry_strategy_attributions={"TrendBuy": 1.0},
                )
            )
        # 8 losing trades in RANGING
        for i in range(8):
            trades.append(
                Trade.create(
                    ticker_symbol="BTC_USD",
                    entry_order_uuid=f"er-{i}",
                    exit_order_uuid=f"xr-{i}",
                    quantity=Decimal("1"),
                    entry_price=Decimal("100"),
                    exit_price=Decimal("90"),
                    entry_fee=Decimal("0"),
                    exit_fee=Decimal("0"),
                    entry_timestamp=base_ts + (10 + i) * 3600,
                    exit_timestamp=base_ts + (10 + i) * 3600 + 1800,
                    entry_regime="RANGING",
                    entry_strategy_attributions={"TrendBuy": 1.0},
                )
            )

        asset_cfg = {
            "strategies": [
                {
                    "name": "TrendBuy",
                    "weight": 1.0,
                    "type": "DYNAMIC",
                    "action": "BUY",
                    "allowed_regimes": ["TRENDING_UP", "RANGING"],
                },
            ]
        }
        # Pass train_ratio=1.0 via _build_regime_changes directly and via OptimizerProposalBuilder
        changes = StrategyOptimizer._build_regime_changes("BTC_USD", asset_cfg["strategies"], trades)  # pylint: disable=protected-access
        paths = {c.path: c.new_value for c in changes}
        assert paths["assets.BTC_USD.strategies.TrendBuy.regime_weights"] == {
            "RANGING": 0.0,
            "TRENDING_UP": 1.25,
        }
        assert paths["assets.BTC_USD.strategies.TrendBuy.allowed_regimes"] == ["TRENDING_UP"]

        _, evidence = OptimizerProposalBuilder.build_evidence_proposal(
            ticker_symbol="BTC_USD",
            current_asset_config=asset_cfg,
            trades=trades,
        )
        assert evidence.sample_size.regimes_covered == ["RANGING", "TRENDING_UP"]


class TestReviewFixesRoundTripAndGroundingWiring:
    def test_collection_level_add_validates_and_applies_preserving_strategy_dict(self) -> None:
        svc = _make_service()
        proposal = ConfigurationProposal(
            summary="Add predefined TrendFollowingBuy at collection path",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies",
                    operation="add",
                    old_value=None,
                    new_value={
                        "name": "TrendFollowingBuy",
                        "type": "DYNAMIC",
                        "action": "BUY",
                        "expression": "sma(20) > sma(50)",
                        "weight": "1,5",
                    },
                    reason="Add trend strategy",
                )
            ],
        )

        validation = svc.validate_proposal(proposal)
        assert validation.valid is True
        assert isinstance(proposal.changes[0].new_value, dict)
        assert proposal.changes[0].new_value["name"] == "TrendFollowingBuy"
        assert proposal.changes[0].new_value["weight"] == 1.5

        patched, warnings = svc.apply_proposal(proposal)
        assert not warnings
        names = [entry["name"] for entry in patched["assets"][0]["strategies"]]
        assert "TrendFollowingBuy" in names

    def test_add_rejects_conflicting_path_and_payload_strategy_name(self) -> None:
        svc = _make_service()
        mismatched = ConfigurationProposal(
            summary="Mismatched strategy name",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies.StrategyA",
                    operation="add",
                    old_value=None,
                    new_value={
                        "name": "StrategyB",
                        "type": "DYNAMIC",
                        "action": "BUY",
                        "expression": "close > sma(20)",
                    },
                    reason="Test mismatch",
                )
            ],
        )
        validation = svc.validate_proposal(mismatched)
        assert validation.valid is False
        assert any("StrategyA" in err and "StrategyB" in err for err in validation.errors)

        for payload in (
            {
                "name": "StrategyA",
                "type": "DYNAMIC",
                "action": "BUY",
                "expression": "close > sma(20)",
            },
            {
                "type": "DYNAMIC",
                "action": "BUY",
                "expression": "close > sma(20)",
            },
        ):
            valid_proposal = ConfigurationProposal(
                summary="Consistent strategy add",
                changes=[
                    ConfigChange(
                        path="assets.BTC_USD.strategies.StrategyA",
                        operation="add",
                        old_value=None,
                        new_value=payload,
                        reason="Valid add",
                    )
                ],
            )
            res = svc.validate_proposal(valid_proposal)
            assert res.valid is True
            patched, warnings = svc.apply_proposal(valid_proposal)
            assert not warnings
            assert any(s["name"] == "StrategyA" for s in patched["assets"][0]["strategies"])

    def test_vcs_diff_strategy_add_remove_round_trips_through_proposal_service(self) -> None:
        base_cfg = _make_raw_config()
        target_cfg = _make_raw_config()
        target_cfg["assets"][0]["strategies"] = [
            s for s in target_cfg["assets"][0]["strategies"] if s["name"] != "RsiOversoldBuy"
        ]
        target_cfg["assets"][0]["strategies"].append(
            {
                "name": "TrendFollowingBuy",
                "type": "DYNAMIC",
                "action": "BUY",
                "expression": "sma(20) > sma(50)",
                "enabled": True,
                "weight": 1.0,
            }
        )

        diff = VCSService.compute_config_diff(base_cfg, target_cfg)
        by_path = {change.path: change for change in diff}
        assert by_path["assets.BTC_USD.strategies.TrendFollowingBuy"].operation == "add"
        assert by_path["assets.BTC_USD.strategies.RsiOversoldBuy"].operation == "remove"

        svc = _make_service(raw_config=base_cfg)
        proposal = ConfigurationProposal(summary="Sync strategies via VCS diff", changes=diff)
        validation = svc.validate_proposal(proposal)
        assert validation.valid is True

        patched, warnings = svc.apply_proposal(proposal)
        assert not warnings
        resulting_names = {s["name"] for s in patched["assets"][0]["strategies"]}
        expected_names = {s["name"] for s in target_cfg["assets"][0]["strategies"]}
        assert resulting_names == expected_names

    @staticmethod
    def _mock_db_with_trades() -> MagicMock:
        trades = [
            Trade.create(
                ticker_symbol="BTC_USD",
                entry_order_uuid=f"ge-{i}",
                exit_order_uuid=f"gx-{i}",
                quantity=Decimal("0.1"),
                entry_price=Decimal("100"),
                exit_price=Decimal("112"),
                entry_fee=Decimal("0"),
                exit_fee=Decimal("0"),
                entry_timestamp=1700000000.0 + i * 3600,
                exit_timestamp=1700001800.0 + i * 3600,
                entry_regime="TRENDING_UP",
                entry_strategy_attributions={"RsiOversoldBuy": 1.0},
            )
            for i in range(3)
        ]
        trade_repo = MagicMock()
        trade_repo.get_by_exit_range.return_value = trades
        uow = MagicMock()
        uow.get_repository.return_value = trade_repo
        db_manager = MagicMock()
        db_manager.get_unit_of_work.return_value.__enter__.return_value = uow
        return db_manager

    def test_generate_proposal_node_threads_explicit_and_vcs_db_manager(self) -> None:
        db_manager = self._mock_db_with_trades()
        svc_without_vcs_db = _make_service()
        llm_explicit = FakeLlmAdapter([ConfigurationProposal(summary="s", changes=[])])
        node_explicit = GenerateProposalNode(
            llm_explicit, svc_without_vcs_db, db_manager=db_manager
        )
        route = AgentRoute(
            intent=AgentIntent.CONFIGURATION,
            goal=AgentGoal(objective="tune regime weights", target_asset="BTC_USD"),
        )
        node_explicit({"user_prompt": "x", "request": route, "catalog_context": "cat", "proposal_attempts": 0})
        prompt_explicit = llm_explicit.structured_calls[0][1]
        assert "HISTORICAL REGIME ATTRIBUTION (BTC_USD" in prompt_explicit
        assert "STRATEGY PERFORMANCE BY REGIME:" in prompt_explicit

        vcs_with_db = MagicMock(spec=VCSService)
        vcs_with_db.db_manager = db_manager
        vcs_with_db.checkout.return_value = _make_raw_config()
        svc_with_vcs_db = ConfigurationService(vcs=vcs_with_db)
        llm_fallback = FakeLlmAdapter([ConfigurationProposal(summary="s", changes=[])])
        node_fallback = GenerateProposalNode(llm_fallback, svc_with_vcs_db)
        node_fallback({"user_prompt": "x", "request": route, "catalog_context": "cat", "proposal_attempts": 0})
        prompt_fallback = llm_fallback.structured_calls[0][1]
        assert "HISTORICAL REGIME ATTRIBUTION (BTC_USD" in prompt_fallback
        assert "STRATEGY PERFORMANCE BY REGIME:" in prompt_fallback

    def test_configuration_graph_forwards_db_manager_to_generate_proposal_node(self) -> None:
        db_manager = self._mock_db_with_trades()
        svc = _make_service()
        llm = FakeLlmAdapter(
            [
                ConfigurationProposal(
                    summary="adjust buy consensus",
                    changes=[
                        ConfigChange(
                            path="assets.BTC_USD.consensus.buy",
                            old_value=0.5,
                            new_value=0.6,
                            reason="test",
                        )
                    ],
                )
            ]
        )
        graph = ConfigurationGraph(llm, svc, db_manager=db_manager).build()
        route = AgentRoute(
            intent=AgentIntent.CONFIGURATION,
            goal=AgentGoal(objective="tune buy consensus", target_asset="BTC_USD"),
        )
        graph.invoke({"user_prompt": "x", "request": route})
        prompt = llm.structured_calls[0][1]
        assert "HISTORICAL REGIME ATTRIBUTION (BTC_USD" in prompt
        assert "STRATEGY PERFORMANCE BY REGIME:" in prompt


class TestReviewCommentFixes:
    def test_strategy_card_and_noop_warning_coerce_decimal_comma_weights(self) -> None:
        raw = _make_raw_config()
        raw["assets"][0]["strategies"][0]["weight"] = "1,5"
        raw["assets"][0]["strategies"][0]["regime_weights"] = {"trending_down": "0,4"}
        svc = _make_service(raw)

        view = svc.build_configuration_view("BTC_USD")
        buy_card = next(card for card in view.strategies if card.name == "RsiOversoldBuy")
        assert buy_card.weight == 1.5
        assert buy_card.regime_weights == {"TRENDING_DOWN": 0.4}

        proposal = ConfigurationProposal(
            summary="raise buy consensus",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.consensus.buy",
                    old_value=0.5,
                    new_value=0.6,
                    reason="test",
                )
            ],
        )
        result = svc.validate_proposal(proposal)
        assert result.valid is True
        assert not result.errors

    def test_add_unnamed_static_strategy_normalizes_and_removes_by_class_name(self) -> None:
        class_name = HammerAccumulationStrategy.__name__
        svc = _make_service()

        add_proposal = ConfigurationProposal(
            summary="add unnamed static strategy",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies",
                    operation="add",
                    old_value=None,
                    new_value={
                        "type": "STATIC",
                        "class_name": class_name,
                        "action": "BUY",
                        "enabled": True,
                        "weight": "0,5",
                    },
                    reason="add static strategy",
                )
            ],
        )
        add_validation = svc.validate_proposal(add_proposal)
        assert add_validation.valid is True
        assert add_proposal.changes[0].new_value["class_name"] == class_name
        assert add_proposal.changes[0].new_value["weight"] == 0.5

        patched, _ = svc.apply_proposal(add_proposal)
        svc_after_add = _make_service(patched)
        remove_proposal = ConfigurationProposal(
            summary="remove unnamed static strategy by class name",
            changes=[
                ConfigChange(
                    path=f"assets.BTC_USD.strategies.{class_name}",
                    operation="remove",
                    old_value=patched["assets"][0]["strategies"][-1],
                    new_value=None,
                    reason="remove static strategy",
                )
            ],
        )
        remove_validation = svc_after_add.validate_proposal(remove_proposal)
        assert remove_validation.valid is True
        reverted, _ = svc_after_add.apply_proposal(remove_proposal)
        assert len(reverted["assets"][0]["strategies"]) == 2

    def test_validate_resolved_strategies_skips_disabled_asset_and_disabled_strategy(
        self,
    ) -> None:
        raw = _make_raw_config()
        raw["assets"].append(
            {
                "base_ticker_symbol": "ETH",
                "quote_ticker_symbol": "USD",
                "quote_decimals": 2,
                "enabled": False,
                "exchange": "BINANCE_DOT_COM",
                "candles_timeframe": "15m",
                "candles_history_length": 200,
                "consensus": {"buy": 0.5, "sell": 0.5, "cooldown_seconds": 60, "factors": None},
                "portfolio": None,
                "strategies": [
                    {
                        "name": "DisabledAssetBrokenStatic",
                        "type": "STATIC",
                        "class_name": "NonExistentStrategyClass",
                        "action": "BUY",
                        "enabled": True,
                        "weight": 1.0,
                        "schedule": None,
                    }
                ],
            }
        )
        raw["assets"][0]["strategies"].append(
            {
                "name": "DisabledBrokenStatic",
                "type": "STATIC",
                "class_name": "NonExistentStrategyClass",
                "action": "BUY",
                "enabled": False,
                "weight": 1.0,
                "schedule": None,
            }
        )
        svc = _make_service(raw)
        proposal = ConfigurationProposal(
            summary="update consensus thresholds on enabled and disabled assets",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.consensus.buy",
                    old_value=0.5,
                    new_value=0.6,
                    reason="test",
                ),
                ConfigChange(
                    path="assets.ETH_USD.consensus.buy",
                    old_value=0.5,
                    new_value=0.6,
                    reason="test",
                ),
            ],
        )
        result = svc.validate_proposal(proposal)
        assert result.valid is True
        assert not result.errors

    def test_prompts_document_structural_add_and_remove_operations(self) -> None:
        for prompt_template in (CONFIGURATION_PROPOSAL_PROMPT, VALIDATION_ERROR_PROMPT):
            assert 'operation="add"' in prompt_template
            assert 'operation="remove"' in prompt_template
            assert "assets.<SYMBOL>.strategies" in prompt_template
            assert "assets.<SYMBOL>.strategies.<NAME>" in prompt_template

    def test_build_configuration_view_includes_health_and_routes_nested_enabled_fields(
        self,
    ) -> None:
        raw = _make_raw_config()
        raw["health"] = {"enabled": True, "consecutive_failures_for_degraded": 3}
        raw["assets"][0]["portfolio"] = {
            "regime": {"enabled": True, "period": 20},
            "guard": {"enabled": False, "max_daily_loss": 0.05},
        }
        svc = _make_service(raw)

        view = svc.build_configuration_view("BTC_USD")
        sections_by_title = {section.title: section for section in view.sections}

        assert "Health monitoring" in sections_by_title
        health_section = sections_by_title["Health monitoring"]
        assert health_section.path == "health"
        health_paths = {row.path for row in health_section.fields}
        assert "health.enabled" in health_paths

        identity_paths = {row.path for row in sections_by_title["Asset identity"].fields}
        assert "health.enabled" not in identity_paths
        assert "assets.BTC_USD.portfolio.regime.enabled" not in identity_paths
        assert "assets.BTC_USD.portfolio.guard.enabled" not in identity_paths
        assert "assets.BTC_USD.portfolio.regime.enabled" in {
            row.path for row in sections_by_title["Market regime overrides"].fields
        }
        assert "assets.BTC_USD.portfolio.guard.enabled" in {
            row.path for row in sections_by_title["Portfolio guard overrides"].fields
        }

    def test_camel_case_portfolio_snapshot_reads_patches_and_validates_without_alias_shadowing(
        self,
    ) -> None:
        raw = _make_raw_config()
        raw["portfolio"] = {
            "exposure": {"maxTotal": 0.8},
            "guard": {"maxDailyLoss": 0.05},
        }
        raw["assets"][0]["portfolio"] = {
            "exposure": {"maxPerAsset": 0.30},
        }
        svc = _make_service(raw)

        catalog_by_path = {field.path: field.value for field in svc.get_field_catalog()}
        assert catalog_by_path["portfolio.exposure.max_total"] == 0.8
        assert catalog_by_path["portfolio.guard.max_daily_loss"] == 0.05
        assert catalog_by_path["assets.BTC_USD.portfolio.exposure.max_per_asset"] == 0.30

        proposal = ConfigurationProposal(
            summary="tighten camelCase portfolio caps via snake_case catalog paths",
            changes=[
                ConfigChange(
                    path="portfolio.exposure.max_total",
                    old_value=0.8,
                    new_value=0.6,
                    reason="test",
                ),
                ConfigChange(
                    path="assets.BTC_USD.portfolio.exposure.max_per_asset",
                    old_value=0.30,
                    new_value=0.20,
                    reason="test",
                ),
            ],
        )
        validation = svc.validate_proposal(proposal)
        assert validation.valid is True

        patched, warnings = svc.apply_proposal(proposal)
        assert not warnings
        assert "maxTotal" not in patched["portfolio"]["exposure"]
        assert Decimal(str(patched["portfolio"]["exposure"]["max_total"])) == Decimal("0.6")
        assert "maxPerAsset" not in patched["assets"][0]["portfolio"]["exposure"]
        assert (
            Decimal(str(patched["assets"][0]["portfolio"]["exposure"]["max_per_asset"]))
            == Decimal("0.20")
        )

        validated = TRADING_CONFIG_ADAPTER.validate_python(patched)
        assert validated.portfolio.exposure.max_total == Decimal("0.6")
        assert validated.assets[0].portfolio is not None
        assert validated.assets[0].portfolio.exposure is not None
        assert validated.assets[0].portfolio.exposure.max_per_asset == Decimal("0.2")

        invalid = ConfigurationProposal(
            summary="invalid max_total should fail even when camelCase existed",
            changes=[
                ConfigChange(
                    path="portfolio.exposure.max_total",
                    old_value=0.8,
                    new_value=2.0,
                    reason="test",
                )
            ],
        )
        invalid_result = svc.validate_proposal(invalid)
        assert invalid_result.valid is False
        assert any("portfolio.exposure.max_total" in err for err in invalid_result.errors)

    def test_vcs_diff_and_proposals_with_camel_case_portfolio_paths_round_trip(self) -> None:
        base_raw = _make_raw_config()
        base_raw["portfolio"] = {
            "exposure": {"maxTotal": 0.8},
        }
        base_raw["assets"][0]["portfolio"] = {
            "exposure": {"maxPerAsset": 0.30},
        }
        target_raw = _make_raw_config()
        target_raw["portfolio"] = {
            "exposure": {"maxTotal": 0.65},
        }
        target_raw["assets"][0]["portfolio"] = {
            "exposure": {"maxPerAsset": 0.20},
        }

        diff_changes = VCSService.compute_config_diff(base_raw, target_raw)
        diff_paths = {ch.path for ch in diff_changes}
        assert diff_paths == {
            "portfolio.exposure.max_total",
            "assets.BTC_USD.portfolio.exposure.max_per_asset",
        }

        svc = _make_service(base_raw)
        diff_proposal = ConfigurationProposal(summary="Apply camelCase diff", changes=diff_changes)
        diff_validation = svc.validate_proposal(diff_proposal)
        assert diff_validation.valid is True
        patched_diff, warnings_diff = svc.apply_proposal(diff_proposal)
        assert not warnings_diff
        validated_diff = TRADING_CONFIG_ADAPTER.validate_python(patched_diff)
        assert validated_diff.portfolio.exposure.max_total == Decimal("0.65")
        assert validated_diff.assets[0].portfolio is not None
        assert validated_diff.assets[0].portfolio.exposure is not None
        assert validated_diff.assets[0].portfolio.exposure.max_per_asset == Decimal("0.2")

        camel_proposal = ConfigurationProposal(
            summary="Propose via camelCase paths",
            changes=[
                ConfigChange(
                    path="portfolio.exposure.maxTotal",
                    old_value=0.8,
                    new_value=0.55,
                    reason="test",
                ),
                ConfigChange(
                    path="assets.BTC_USD.portfolio.exposure.maxPerAsset",
                    old_value=0.30,
                    new_value=0.15,
                    reason="test",
                ),
            ],
        )
        camel_validation = svc.validate_proposal(camel_proposal)
        assert camel_validation.valid is True
        assert [ch.path for ch in camel_proposal.changes] == [
            "portfolio.exposure.max_total",
            "assets.BTC_USD.portfolio.exposure.max_per_asset",
        ]
        patched_camel, warnings_camel = svc.apply_proposal(camel_proposal)
        assert not warnings_camel
        assert "maxTotal" not in patched_camel["portfolio"]["exposure"]
        assert "maxPerAsset" not in patched_camel["assets"][0]["portfolio"]["exposure"]
        validated_camel = TRADING_CONFIG_ADAPTER.validate_python(patched_camel)
        assert validated_camel.portfolio.exposure.max_total == Decimal("0.55")
        assert validated_camel.assets[0].portfolio is not None
        assert validated_camel.assets[0].portfolio.exposure is not None
        assert validated_camel.assets[0].portfolio.exposure.max_per_asset == Decimal("0.15")

    def test_remove_strategy_reconciles_old_value_name_mismatch_and_stale_dict(self) -> None:
        svc = _make_service()
        name_only_remove = ConfigurationProposal(
            summary="remove by matching name-only old_value",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies.RsiOversoldBuy",
                    operation="remove",
                    old_value="RsiOversoldBuy",
                    new_value=None,
                    reason="test",
                )
            ],
        )
        name_validation = svc.validate_proposal(name_only_remove)
        assert name_validation.valid is True
        assert not any("rebased" in w for w in name_validation.warnings)
        patched_name, warnings_name = svc.apply_proposal(name_only_remove)
        assert not warnings_name
        assert [s["name"] for s in patched_name["assets"][0]["strategies"]] == ["RsiOverboughtSell"]

        raw_static = _make_raw_config()
        raw_static["assets"][0]["strategies"].append(
            {
                "type": "STATIC",
                "class_name": HammerAccumulationStrategy.__name__,
                "action": "BUY",
                "enabled": True,
                "weight": 0.5,
                "schedule": None,
            }
        )
        svc_static = _make_service(raw_static)
        static_class_name = HammerAccumulationStrategy.__name__
        static_remove = ConfigurationProposal(
            summary="remove unnamed static by matching class_name string old_value",
            changes=[
                ConfigChange(
                    path=f"assets.BTC_USD.strategies.{static_class_name}",
                    operation="remove",
                    old_value=static_class_name,
                    new_value=None,
                    reason="test",
                )
            ],
        )
        static_validation = svc_static.validate_proposal(static_remove)
        assert static_validation.valid is True
        assert not any("rebased" in w for w in static_validation.warnings)
        patched_static, warnings_static = svc_static.apply_proposal(static_remove)
        assert not warnings_static
        assert len(patched_static["assets"][0]["strategies"]) == 2

        for bad_old_value in ("OtherStrategy", {"name": "OtherStrategy"}):
            mismatch = ConfigurationProposal(
                summary="remove with mismatched old_value",
                changes=[
                    ConfigChange(
                        path="assets.BTC_USD.strategies.RsiOversoldBuy",
                        operation="remove",
                        old_value=bad_old_value,
                        new_value=None,
                        reason="test",
                    )
                ],
            )
            mismatch_validation = svc.validate_proposal(mismatch)
            assert mismatch_validation.valid is False
            patched_mismatch, warnings_mismatch = svc.apply_proposal(mismatch)
            assert warnings_mismatch
            assert [s["name"] for s in patched_mismatch["assets"][0]["strategies"]] == [
                "RsiOversoldBuy",
                "RsiOverboughtSell",
            ]

        original_entry = dict(_make_raw_config()["assets"][0]["strategies"][0])
        edited_raw = _make_raw_config()
        edited_raw["assets"][0]["strategies"][0]["weight"] = 2.0
        svc_edited = _make_service(edited_raw)
        stale_remove = ConfigurationProposal(
            summary="remove strategy edited concurrently",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies.RsiOversoldBuy",
                    operation="remove",
                    old_value=original_entry,
                    new_value=None,
                    reason="test",
                )
            ],
        )
        stale_validation = svc_edited.validate_proposal(stale_remove)
        assert stale_validation.valid is True
        assert any("rebased to the current strategy" in w for w in stale_validation.warnings)
        patched_stale, warnings_stale = svc_edited.apply_proposal(stale_remove)
        assert any("rebased to the current strategy" in w for w in warnings_stale)
        assert [s["name"] for s in patched_stale["assets"][0]["strategies"]] == [
            "RsiOverboughtSell"
        ]

    def test_remove_strategy_handles_null_strategies_without_type_error(self) -> None:
        raw = _make_raw_config()
        raw["assets"][0]["strategies"] = None
        assert ConfigurationSchema.find_asset_strategy_entry(raw["assets"][0], "RsiOversoldBuy") is None
        svc = _make_service(raw)

        proposal = ConfigurationProposal(
            summary="remove when asset strategies is null",
            changes=[
                ConfigChange(
                    path="assets.BTC_USD.strategies.RsiOversoldBuy",
                    operation="remove",
                    old_value="RsiOversoldBuy",
                    new_value=None,
                    reason="test",
                )
            ],
        )
        result = svc.validate_proposal(proposal)
        assert result.valid is False
        assert any("no strategies configured" in err for err in result.errors)
