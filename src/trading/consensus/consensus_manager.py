import time
from typing import Optional

from api.interfaces.asset import Asset
from api.interfaces.candle import Candle
from api.interfaces.market_data import MarketData
from api.interfaces.trade_action import TradeAction
from api.interfaces.trading_context import TradingContext
from src.core.interfaces.event_bus import EventBus
from src.core.interfaces.trading_strategy import TradingStrategy
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.trading.consensus.consensus_decision import ConsensusDecision
from src.trading.consensus.consensus_factor import ConsensusFactor
from src.trading.events.domain_events import ConsensusEvaluatedEvent
from src.trading.regimes.market_regime import MarketRegime
from src.trading.strategies.strategy_weight_resolver import StrategyWeightResolver


class ConsensusManager(ApplicationLoggingMixin):

    def __init__(self, event_bus: Optional[EventBus] = None):
        self.strategies = {}
        self._asset_factors: dict[str, ConsensusFactor] = {}
        self._event_bus = event_bus

    def set_factors(self, assets: list[Asset]) -> None:
        self._asset_factors = {
            asset.ticker_symbol: asset.consensus
            for asset in assets
            if asset.consensus is not None
        }

    def factor_for(self, ticker_symbol: str) -> Optional[ConsensusFactor]:
        return self._asset_factors[ticker_symbol] if ticker_symbol in self._asset_factors else None

    def register_strategy(self, strategy: TradingStrategy):
        if strategy.ticker_symbols is not None and not strategy.ticker_symbols:
            raise ValueError(
                f"Strategy '{strategy.name}' is not bound to any ticker symbol; refusing to register"
            )
        existing = self.strategies[strategy.action] if strategy.action in self.strategies else []
        for other in existing:
            if other.name != strategy.name:
                continue
            other_tickers = other.ticker_symbols
            new_tickers = strategy.ticker_symbols
            if other_tickers is None or new_tickers is None:
                raise ValueError(
                    f"Duplicate strategy name '{strategy.name}' for action "
                    f"{strategy.action.value}: unrestricted strategy already registered"
                )
            overlap = other_tickers & new_tickers
            if overlap:
                raise ValueError(
                    f"Duplicate strategy name '{strategy.name}' for action "
                    f"{strategy.action.value} and tickers {sorted(overlap)}"
                )
        if strategy.action not in self.strategies:
            self.strategies[strategy.action] = []
        self.strategies[strategy.action].append(strategy)

    def unregister_strategy(self, strategy: TradingStrategy):
        actions_to_check = [strategy.action] if strategy.action in self.strategies else list(self.strategies.keys())
        for action in actions_to_check:
            if action in self.strategies and strategy in self.strategies[action]:
                self.strategies[action].remove(strategy)
                if len(self.strategies[action]) == 0:
                    del self.strategies[action]

    @staticmethod
    def _eligible_strategies(strategies: list[TradingStrategy], ticker_symbol: str) -> list[TradingStrategy]:
        return [
            strategy
            for strategy in strategies
            if strategy.enabled
               and (strategy.ticker_symbols is None or ticker_symbol in strategy.ticker_symbols)
        ]

    @staticmethod
    def _resolve_active_regime(
            regime: Optional[MarketRegime | str],
            trading_context: Optional[TradingContext],
    ) -> Optional[MarketRegime | str]:
        if regime is not None:
            return regime
        if trading_context is not None:
            return trading_context.regime
        return None

    def evaluate(
            self,
            trade_action: TradeAction, ticker_symbol: str,
            trading_context: TradingContext,
            market_data: MarketData,
            candles: list[Candle],
            regime: Optional[MarketRegime | str] = None,
    ) -> ConsensusDecision:
        if trade_action not in self.strategies:
            self.app_logger.info(
                f"Consensus [{ticker_symbol} {trade_action.value}]: no strategies registered -> Quorum=False"
            )
            return ConsensusDecision(
                trade_action=trade_action, ticker_symbol=ticker_symbol,
                votes={}, weights={}, factor=0.0
            )

        strategies = self._eligible_strategies(self.strategies[trade_action], ticker_symbol)
        if not strategies:
            self.app_logger.info(
                f"Consensus [{ticker_symbol} {trade_action.value}]: no strategies registered -> Quorum=False"
            )
            return ConsensusDecision(
                trade_action=trade_action, ticker_symbol=ticker_symbol,
                votes={}, weights={}, factor=0.0
            )

        consensus_factor = self.factor_for(ticker_symbol)
        if consensus_factor is None:
            raise ValueError(
                f"Asset '{ticker_symbol}' has no consensus factor configured; "
                f"consensus must be specified per asset."
            )
        factor = consensus_factor.buy if trade_action == TradeAction.BUY else consensus_factor.sell

        timestamp = (
            float(market_data.timestamp)
            if market_data is not None and market_data.timestamp is not None
            else time.time()
        )
        votes, weights, strategy_rejections = self._collect_strategy_votes(
            strategies,
            trade_action,
            ticker_symbol,
            trading_context,
            market_data,
            candles,
            timestamp,
            self._resolve_active_regime(regime, trading_context),
        )

        decision = ConsensusDecision(
            trade_action=trade_action,
            ticker_symbol=ticker_symbol,
            votes=votes,
            weights=weights,
            factor=factor,
            strategy_rejections=strategy_rejections,
        )
        self.app_logger.info(
            f"Consensus [{ticker_symbol} {trade_action.value}]: "
            f"{', '.join(f'{name}={vote}' for name, vote in votes.items())} "
            f"-> Quorum={decision.quorum} ({decision.true_count}/{decision.total})"
        )
        self._publish_evaluated_event(
            ticker_symbol=ticker_symbol,
            trade_action=trade_action,
            decision=decision,
            market_data=market_data,
            factor=factor,
            votes=votes,
            weights=weights,
        )
        return decision

    def _collect_strategy_votes(
            self,
            strategies: list[TradingStrategy],
            trade_action: TradeAction,
            ticker_symbol: str,
            trading_context: TradingContext,
            market_data: MarketData,
            candles: list[Candle],
            timestamp: float,
            active_regime: Optional[MarketRegime | str] = None,
    ) -> tuple[dict[str, bool], dict[str, float], dict[str, str]]:
        votes: dict[str, bool] = {}
        weights: dict[str, float] = {}
        strategy_rejections: dict[str, str] = {}
        for strategy in strategies:
            if not strategy.enabled:
                continue
            effective_weight = StrategyWeightResolver.resolve_effective_weight(
                strategy, timestamp, regime=active_regime
            )
            weights[strategy.name] = effective_weight
            if effective_weight > 0:
                vote, rejection = strategy.evaluate_with_reason(
                    trade_action, ticker_symbol, trading_context, market_data, candles
                )
                votes[strategy.name] = bool(vote)
                if not votes[strategy.name] and rejection:
                    strategy_rejections[strategy.name] = rejection
            else:
                votes[strategy.name] = False
                rejection = self._describe_zero_weight(strategy, timestamp, active_regime)
                if rejection is not None:
                    strategy_rejections[strategy.name] = rejection
            self.app_logger.debug(f"Strategy: {strategy.name} Weight: {effective_weight} Vote: {votes[strategy.name]}")
        return votes, weights, strategy_rejections

    @staticmethod
    def _describe_zero_weight(
            strategy: TradingStrategy,
            timestamp: float,
            active_regime: Optional[MarketRegime | str],
    ) -> Optional[str]:
        if strategy.weight <= 0.0:
            return None
        if not StrategyWeightResolver.is_regime_allowed(strategy, active_regime):
            current = (
                active_regime.value
                if isinstance(active_regime, MarketRegime)
                else str(active_regime or MarketRegime.UNKNOWN.value)
            )
            allowed = sorted(r.value for r in (strategy.allowed_regimes or ()))
            return f"REGIME_NOT_ALLOWED (current={current}, allowed={allowed})"
        if strategy.schedule is not None and not StrategyWeightResolver.is_schedule_active(
            strategy.schedule, timestamp
        ):
            return "OUTSIDE_SCHEDULE"
        resolved = StrategyWeightResolver._coerce_regime(active_regime)
        if (
            resolved is not None
            and resolved is not MarketRegime.UNKNOWN
            and strategy.regime_weights is not None
            and resolved in strategy.regime_weights
            and strategy.regime_weights[resolved] <= 0.0
        ):
            return f"REGIME_WEIGHT_ZERO (regime={resolved.value})"
        return None

    def _publish_evaluated_event(
            self,
            ticker_symbol: str,
            trade_action: TradeAction,
            decision: ConsensusDecision,
            market_data: MarketData,
            factor: float,
            votes: dict[str, bool],
            weights: dict[str, float],
    ) -> None:
        if self._event_bus is None:
            return
        try:
            evaluated_at = (
                float(market_data.timestamp)
                if market_data is not None and market_data.timestamp is not None
                else time.time()
            )
            event = ConsensusEvaluatedEvent(
                symbol=ticker_symbol,
                decision=trade_action.value if decision.quorum else "HOLD",
                buy_votes=decision.true_count if trade_action == TradeAction.BUY else 0,
                sell_votes=decision.true_count if trade_action == TradeAction.SELL else 0,
                total_strategies=decision.total,
                quorum_met=decision.quorum,
                evaluated_at=evaluated_at,
                factors={
                    "factor": factor,
                    "votes": votes,
                    "weights": weights,
                    "trade_action": trade_action.value,
                },
            )
            event.set_causality(
                asset=ticker_symbol,
                actor_type="SYSTEM",
                source="consensus_manager",
            )
            self._event_bus.publish(event)
        except Exception:  # pylint: disable=broad-except
            self.app_logger.exception("Failed to publish ConsensusEvaluatedEvent")

    def get_quorum(
            self,
            trade_action: TradeAction, ticker_symbol: str,
            trading_context: TradingContext,
            market_data: MarketData,
            candles: list[Candle],
            regime: Optional[MarketRegime | str] = None,
    ) -> bool:
        return self.evaluate(
            trade_action, ticker_symbol, trading_context, market_data, candles, regime=regime
        ).quorum
