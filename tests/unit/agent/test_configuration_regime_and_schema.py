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
from src.agent.configuration.grounding import ProposalGroundingBuilder
from src.agent.configuration.schema import ConfigurationSchema
from src.configuration.strategy_config import StrategyConfig, StrategyType
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.proposals.optimizer_proposal_builder import OptimizerProposalBuilder
from src.trading.analytics.strategy_optimizer import StrategyOptimizer
from src.trading.consensus.consensus_factor import ConsensusFactor
from src.trading.consensus.consensus_manager import ConsensusManager
from src.trading.regimes.market_regime import MarketRegime
from src.trading.strategies.strategy_registry import StrategyRegistry
from src.trading.strategies.strategy_resolver import StrategyResolver
from src.trading.strategies.strategy_weight_resolver import StrategyWeightResolver
from src.vcs.domain.diff import ConfigChange, ConfigurationProposal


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
            ticker_symbol="BTC_USD",
            bid_price=Decimal("100"),
            ask_price=Decimal("101"),
            last_trade_price=Decimal("100.5"),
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
                {"name": "TrendBuy", "weight": 1.0, "type": "DYNAMIC", "action": "BUY"},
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
