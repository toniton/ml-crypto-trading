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
from api.interfaces.trade_action import TradeAction
from api.interfaces.trading_context import TradingContext
from src.configuration.strategy_config import StrategyConfig, StrategyType
from src.core.interfaces.trading_strategy import TradingStrategy
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.llm.tools.consensus_tool import ConsensusTool
from src.llm.tools.strategy_votes_tool import StrategyVotesTool
from src.server.services.configuration_service import ConfigurationService
from src.trading.consensus.consensus_decision import ConsensusDecision
from src.trading.consensus.consensus_factor import ConsensusFactor
from src.trading.consensus.consensus_manager import ConsensusManager
from src.trading.markets.market_data_manager import MarketDataManager
from src.trading.regimes.market_regime import MarketRegime
from src.trading.session.session_manager import SessionManager
from src.trading.strategies.models.strategy_schedule import (
    StrategySchedule,
    TradingWindow,
    Weekday,
)
from src.trading.strategies.strategy_registry import StrategyRegistry
from src.trading.strategies.strategy_resolver import StrategyResolver
from src.trading.strategies.strategy_weight_resolver import StrategyWeightResolver
from src.trading.trading_executor import TradingExecutor


class _SpyStrategy(TradingStrategy):
    def __init__(
        self,
        name: str,
        action: TradeAction = TradeAction.BUY,
        vote: bool = True,
        weight: float = 1.0,
        allowed_regimes: list[MarketRegime] | None = None,
    ) -> None:
        super().__init__(
            ticker_symbols={"BTC_USD"},
            weight=weight,
            allowed_regimes=allowed_regimes,
        )
        self._name = name
        self.action = action
        self._vote = vote
        self.call_count = 0

    @property
    def name(self) -> str:
        return self._name

    def get_quorum(
        self,
        trade_action: TradeAction,
        ticker_symbol: str,
        trading_context: TradingContext,
        market_data: MarketData,
        candles: list[Candle],
    ) -> bool:
        self.call_count += 1
        return self._vote


def _make_asset(strategies: list[StrategyConfig] | None = None) -> Asset:
    return Asset(
        base_ticker_symbol="BTC",
        quote_ticker_symbol="USD",
        name="BTC_USD",
        exchange=ExchangeProvidersEnum.BACKTEST,
        min_quantity=0.001,
        quantity_decimals=4,
        quote_decimals=2,
        schedule=AssetSchedule.EVERY_MINUTE,
        candles_timeframe=Timeframe.MIN1,
        consensus=ConsensusFactor(buy=1.0, sell=1.0),
        strategies=strategies or [],
    )


def _make_market_data(ts: int = 1_700_000_000) -> MarketData:
    return MarketData(
        timestamp=ts,
        close_price=Decimal("50000"),
        high_price=Decimal("50500"),
        low_price=Decimal("49500"),
        volume=Decimal("100"),
        bid_price=Decimal("49995"),
        ask_price=Decimal("50005"),
    )


def _make_context(regime: str | None = None) -> TradingContext:
    return TradingContext(
        ticker_symbol="BTC_USD",
        exchange="BACKTEST",
        starting_balance=Decimal("10000"),
        regime=regime,
    )


class TestStrategyConfigAllowedRegimes:
    def test_defaults_to_none(self) -> None:
        cfg = StrategyConfig(
            name="TestStrat",
            type=StrategyType.DYNAMIC,
            action=TradeAction.BUY,
            expression="close > 0",
        )
        assert cfg.allowed_regimes is None

    def test_normalizes_empty_list_to_none(self) -> None:
        cfg = StrategyConfig(
            name="TestStrat",
            type=StrategyType.DYNAMIC,
            action=TradeAction.BUY,
            expression="close > 0",
            allowed_regimes=[],
        )
        assert cfg.allowed_regimes is None

    def test_coerces_case_insensitive_strings_and_deduplicates(self) -> None:
        cfg = StrategyConfig(
            name="TestStrat",
            type=StrategyType.DYNAMIC,
            action=TradeAction.BUY,
            expression="close > 0",
            allowed_regimes=["trending_up", "RANGING", MarketRegime.TRENDING_UP],
        )
        assert cfg.allowed_regimes == [MarketRegime.TRENDING_UP, MarketRegime.RANGING]

    def test_rejects_invalid_regime_name(self) -> None:
        with pytest.raises(ValidationError):
            StrategyConfig(
                name="TestStrat",
                type=StrategyType.DYNAMIC,
                action=TradeAction.BUY,
                expression="close > 0",
                allowed_regimes=["NOT_A_REGIME"],
            )


class TestStrategyConfigRegimeWeights:
    def test_defaults_to_none_and_preserves_empty_dict(self) -> None:
        default_cfg = StrategyConfig(
            name="TestStrat",
            type=StrategyType.DYNAMIC,
            action=TradeAction.BUY,
            expression="close > 0",
        )
        empty_cfg = StrategyConfig(
            name="TestStrat",
            type=StrategyType.DYNAMIC,
            action=TradeAction.BUY,
            expression="close > 0",
            regime_weights={},
        )
        assert default_cfg.regime_weights is None
        assert empty_cfg.regime_weights == {}

    def test_normalizes_case_insensitive_keys_and_comma_weights(self) -> None:
        cfg = StrategyConfig(
            name="TestStrat",
            type=StrategyType.DYNAMIC,
            action=TradeAction.BUY,
            expression="close > 0",
            regime_weights={
                "trending_up": "1,5",
                " Ranging ": 0.5,
                MarketRegime.TRENDING_DOWN: 0.0,
            },
        )
        assert cfg.regime_weights == {
            MarketRegime.TRENDING_UP: 1.5,
            MarketRegime.RANGING: 0.5,
            MarketRegime.TRENDING_DOWN: 0.0,
        }

    def test_rejects_duplicate_keys_after_case_folding(self) -> None:
        with pytest.raises(ValidationError):
            StrategyConfig(
                name="TestStrat",
                type=StrategyType.DYNAMIC,
                action=TradeAction.BUY,
                expression="close > 0",
                regime_weights={"trending_up": 1.0, "TRENDING_UP": 2.0},
            )

    def test_rejects_invalid_key_and_out_of_bounds_weights(self) -> None:
        with pytest.raises(ValidationError):
            StrategyConfig(
                name="TestStrat",
                type=StrategyType.DYNAMIC,
                action=TradeAction.BUY,
                expression="close > 0",
                regime_weights={"not_a_regime": 1.0},
            )
        with pytest.raises(ValidationError):
            StrategyConfig(
                name="TestStrat",
                type=StrategyType.DYNAMIC,
                action=TradeAction.BUY,
                expression="close > 0",
                regime_weights={"trending_up": -0.1},
            )
        with pytest.raises(ValidationError):
            StrategyConfig(
                name="TestStrat",
                type=StrategyType.DYNAMIC,
                action=TradeAction.BUY,
                expression="close > 0",
                regime_weights={"trending_up": 10.1},
            )

    @pytest.mark.parametrize(
        "bad_weight",
        [float("nan"), float("inf"), float("-inf"), "nan"],
    )
    def test_rejects_non_finite_regime_weights(self, bad_weight: float | str) -> None:
        with pytest.raises(ValidationError):
            StrategyConfig(
                name="TestStrat",
                type=StrategyType.DYNAMIC,
                action=TradeAction.BUY,
                expression="close > 0",
                regime_weights={"trending_up": bad_weight},
            )


class TestStrategyResolverAllowedRegimes:
    def test_dynamic_strategy_propagates_allowed_regimes(self) -> None:
        asset = _make_asset(
            strategies=[
                StrategyConfig(
                    name="TrendBuy",
                    type=StrategyType.DYNAMIC,
                    action=TradeAction.BUY,
                    expression="close > 0",
                    allowed_regimes=[MarketRegime.TRENDING_UP],
                )
            ]
        )
        resolved = StrategyResolver.resolve_asset(asset)
        assert len(resolved) == 1
        assert resolved[0].allowed_regimes == frozenset({MarketRegime.TRENDING_UP})

    def test_dynamic_strategy_inherits_allowed_regimes_from_registry(self) -> None:
        registry = StrategyRegistry(
            [
                StrategyConfig(
                    name="PredefinedTrend",
                    type=StrategyType.DYNAMIC,
                    action=TradeAction.BUY,
                    expression="close > 0",
                    allowed_regimes=[MarketRegime.TRENDING_UP, MarketRegime.RANGING],
                )
            ]
        )
        asset = _make_asset(
            strategies=[
                StrategyConfig(
                    name="PredefinedTrend",
                    type=StrategyType.DYNAMIC,
                )
            ]
        )
        resolved = StrategyResolver.resolve_asset(asset, registry=registry)
        assert len(resolved) == 1
        assert resolved[0].allowed_regimes == frozenset(
            {MarketRegime.TRENDING_UP, MarketRegime.RANGING}
        )

    def test_static_strategy_propagates_allowed_regimes(self) -> None:
        asset = _make_asset(
            strategies=[
                StrategyConfig(
                    name="HammerAccumulationStrategy",
                    type=StrategyType.STATIC,
                    class_name="HammerAccumulationStrategy",
                    allowed_regimes=[MarketRegime.RANGING, MarketRegime.LOW_VOLATILITY],
                )
            ]
        )
        resolved = StrategyResolver.resolve_asset(asset)
        assert len(resolved) == 1
        assert resolved[0].allowed_regimes == frozenset(
            {MarketRegime.RANGING, MarketRegime.LOW_VOLATILITY}
        )


class TestStrategyWeightResolverRegimes:
    def test_unrestricted_strategy_allows_any_regime(self) -> None:
        strategy = _SpyStrategy(name="AnyRegime", weight=1.5, allowed_regimes=None)
        ts = datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)

        assert StrategyWeightResolver.is_regime_allowed(strategy, None) is True
        assert (
            StrategyWeightResolver.is_regime_allowed(strategy, MarketRegime.HIGH_VOLATILITY)
            is True
        )
        assert (
            StrategyWeightResolver.resolve_effective_weight(
                strategy, ts, regime=MarketRegime.HIGH_VOLATILITY
            )
            == 1.5
        )

    def test_restricted_strategy_allows_matching_and_blocks_others(self) -> None:
        strategy = _SpyStrategy(
            name="TrendOnly",
            weight=2.0,
            allowed_regimes=[MarketRegime.TRENDING_UP],
        )
        ts = datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)

        assert (
            StrategyWeightResolver.resolve_effective_weight(
                strategy, ts, regime=MarketRegime.TRENDING_UP
            )
            == 2.0
        )
        assert (
            StrategyWeightResolver.resolve_effective_weight(
                strategy, ts, regime="trending_up"
            )
            == 2.0
        )
        assert (
            StrategyWeightResolver.resolve_effective_weight(
                strategy, ts, regime=MarketRegime.RANGING
            )
            == 0.0
        )
        assert (
            StrategyWeightResolver.resolve_effective_weight(strategy, ts, regime=None)
            == 0.0
        )
        assert (
            StrategyWeightResolver.resolve_effective_weight(
                strategy, ts, regime="INVALID_REGIME"
            )
            == 0.0
        )

    def test_combines_regime_and_schedule_checks(self) -> None:
        schedule = StrategySchedule(
            timezone="UTC",
            windows=[
                TradingWindow(
                    days=[Weekday.WEDNESDAY],
                    start_time="09:00:00",
                    end_time="17:00:00",
                )
            ],
        )
        strategy = _SpyStrategy(
            name="ScheduledTrend",
            weight=1.2,
            allowed_regimes=[MarketRegime.TRENDING_UP],
        )
        strategy.schedule = schedule

        in_window = datetime(2026, 6, 10, 12, 0, tzinfo=timezone.utc)
        out_of_window = datetime(2026, 6, 10, 20, 0, tzinfo=timezone.utc)

        assert (
            StrategyWeightResolver.resolve_effective_weight(
                strategy, in_window, regime=MarketRegime.TRENDING_UP
            )
            == 1.2
        )
        assert (
            StrategyWeightResolver.resolve_effective_weight(
                strategy, out_of_window, regime=MarketRegime.TRENDING_UP
            )
            == 0.0
        )
        assert (
            StrategyWeightResolver.resolve_effective_weight(
                strategy, in_window, regime=MarketRegime.RANGING
            )
            == 0.0
        )


class TestConsensusManagerRegimeGating:
    def test_gated_strategy_is_skipped_and_does_not_penalize_active_strategy(self) -> None:
        manager = ConsensusManager()
        manager.set_factors([_make_asset()])

        active = _SpyStrategy(name="AlwaysOn", vote=True, weight=1.0, allowed_regimes=None)
        restricted = _SpyStrategy(
            name="TrendOnly",
            vote=False,
            weight=2.0,
            allowed_regimes=[MarketRegime.TRENDING_UP],
        )
        manager.register_strategy(active)
        manager.register_strategy(restricted)

        decision = manager.evaluate(
            TradeAction.BUY,
            "BTC_USD",
            _make_context(regime=MarketRegime.RANGING.value),
            _make_market_data(),
            [],
            regime=MarketRegime.RANGING,
        )

        assert decision.quorum is True
        assert decision.weights == {"AlwaysOn": 1.0, "TrendOnly": 0.0}
        assert decision.votes == {"AlwaysOn": True, "TrendOnly": False}
        assert active.call_count == 1
        assert restricted.call_count == 0
        assert "TrendOnly" in decision.strategy_rejections
        assert "REGIME_NOT_ALLOWED" in decision.strategy_rejections["TrendOnly"]

    def test_all_strategies_gated_returns_no_quorum(self) -> None:
        manager = ConsensusManager()
        manager.set_factors([_make_asset()])

        restricted = _SpyStrategy(
            name="TrendOnly",
            vote=True,
            weight=1.0,
            allowed_regimes=[MarketRegime.TRENDING_UP],
        )
        manager.register_strategy(restricted)

        decision = manager.evaluate(
            TradeAction.BUY,
            "BTC_USD",
            _make_context(),
            _make_market_data(),
            [],
            regime=MarketRegime.HIGH_VOLATILITY,
        )

        assert decision.quorum is False
        assert decision.weights == {"TrendOnly": 0.0}
        assert restricted.call_count == 0
        assert "TrendOnly" in decision.strategy_rejections

    def test_falls_back_to_trading_context_regime_when_arg_omitted(self) -> None:
        manager = ConsensusManager()
        manager.set_factors([_make_asset()])

        restricted = _SpyStrategy(
            name="RangingOnly",
            vote=True,
            weight=1.0,
            allowed_regimes=[MarketRegime.RANGING],
        )
        manager.register_strategy(restricted)

        decision = manager.evaluate(
            TradeAction.BUY,
            "BTC_USD",
            _make_context(regime=MarketRegime.RANGING.value),
            _make_market_data(),
            [],
        )

        assert decision.quorum is True
        assert restricted.call_count == 1


class TestOptionsAndLlmToolsRegimeIntegration:
    def test_config_options_includes_all_market_regimes(self) -> None:
        options = ConfigurationService.get_options()
        assert "regimes" in options
        assert options["regimes"] == [regime.value for regime in MarketRegime]

    def test_consensus_and_strategy_votes_tools_pass_detected_regime(self) -> None:
        asset = _make_asset()
        context = _make_context()
        market_data = _make_market_data()

        session = MagicMock()
        session.trading_contexts = {asset.key: context}
        session_manager = MagicMock(spec=SessionManager)
        session_manager.current_session = session

        market_data_manager = MagicMock(spec=MarketDataManager)
        market_data_manager.get_market_data.return_value = market_data
        market_data_manager.get_candles.return_value = []

        consensus_manager = ConsensusManager()
        consensus_manager.set_factors([asset])
        restricted = _SpyStrategy(
            name="TrendOnly",
            vote=True,
            weight=1.0,
            allowed_regimes=[MarketRegime.TRENDING_UP],
        )
        consensus_manager.register_strategy(restricted)

        consensus_tool = ConsensusTool(
            consensus_manager=consensus_manager,
            session_manager=session_manager,
            market_data_manager=market_data_manager,
            assets=[asset],
        )
        votes_tool = StrategyVotesTool(
            consensus_manager=consensus_manager,
            session_manager=session_manager,
            market_data_manager=market_data_manager,
            assets=[asset],
        )

        # With empty candles, MarketRegimeDetector classifies UNKNOWN -> TrendOnly gated out
        consensus_output = consensus_tool._run("BTC_USD", "BUY")
        votes_output = votes_tool._run("BTC_USD", "BUY")

        assert "Quorum: False" in consensus_output
        assert "TrendOnly=False" in votes_output
        assert restricted.call_count == 0


class TestTradingExecutorRegimeIntegration:
    def test_assets_changed_detects_allowed_regimes_modification(self) -> None:
        base_asset = _make_asset(
            strategies=[
                StrategyConfig(
                    name="TrendBuy",
                    type=StrategyType.DYNAMIC,
                    action=TradeAction.BUY,
                    expression="close > 0",
                    allowed_regimes=[MarketRegime.TRENDING_UP],
                )
            ]
        )
        updated_asset = _make_asset(
            strategies=[
                StrategyConfig(
                    name="TrendBuy",
                    type=StrategyType.DYNAMIC,
                    action=TradeAction.BUY,
                    expression="close > 0",
                    allowed_regimes=[MarketRegime.TRENDING_UP, MarketRegime.RANGING],
                )
            ]
        )
        assert TradingExecutor._assets_changed([updated_asset], [base_asset]) is True
        assert TradingExecutor._assets_changed([base_asset], [base_asset]) is False

    def test_build_consensus_snapshot_propagates_strategy_rejections(self) -> None:
        executor = object.__new__(TradingExecutor)
        decision = ConsensusDecision(
            trade_action=TradeAction.BUY,
            ticker_symbol="BTC_USD",
            votes={"TrendOnly": False},
            weights={"TrendOnly": 0.0},
            factor=1.0,
            strategy_rejections={
                "TrendOnly": "REGIME_NOT_ALLOWED (current=RANGING, allowed=['TRENDING_UP'])"
            },
        )
        snapshot = executor._build_consensus_snapshot(TradeAction.BUY, decision)
        assert snapshot.strategy_rejections == {
            "TrendOnly": "REGIME_NOT_ALLOWED (current=RANGING, allowed=['TRENDING_UP'])"
        }
