from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from src.core.expressions.catalog import ExpressionCatalog
from src.core.expressions.schema import ExpressionValueType
from src.core.interfaces.database_manager import DatabaseManager
from src.database.repositories.providers.postgres_trade_repository import PostgresTradeRepository
from src.logging.agent_logging_mixin import AgentLoggingMixin
from src.trading.analytics.trade_attribution_service import TradeAttributionService
from src.trading.regimes.market_regime import MarketRegime
from src.trading.strategies.strategy_registry import StrategyRegistry
from src.trading.strategies.strategy_resolver import StrategyResolver

DEFAULT_ATTRIBUTION_LOOKBACK_DAYS = 30


class ProposalGroundingBuilder(AgentLoggingMixin):
    """Builds strategy, expression, and regime-attribution context for configuration proposals."""

    @staticmethod
    def render_strategy_catalog(strategy_registry: StrategyRegistry) -> str:
        lines = ["AVAILABLE PREDEFINED STRATEGIES (from strategies.yaml):"]
        keys = sorted(strategy_registry.keys())
        if not keys:
            lines.append("- (none)")
        else:
            for key in keys:
                strat = strategy_registry.get(key)
                action = strat.action.value if strat.action else "UNSPECIFIED"
                detail = (
                    f"expression={strat.expression!r}"
                    if strat.expression
                    else f"class_name={strat.class_name!r}"
                )
                lines.append(f"- {strat.name} [{strat.type.value}, {action}]: {detail}")

        builtin_classes = sorted(StrategyResolver._builtin_strategy_classes().keys())  # pylint: disable=protected-access
        lines.append("\nAVAILABLE BUILT-IN STATIC STRATEGY CLASSES:")
        if not builtin_classes:
            lines.append("- (none)")
        else:
            lines.append("- " + ", ".join(builtin_classes))
        return "\n".join(lines)

    @staticmethod
    def render_expression_catalog() -> str:
        func_sigs = [f.signature for f in ExpressionCatalog.FUNCTIONS]
        var_names = [f"{v.name} ({ExpressionValueType(v.type).value})" for v in ExpressionCatalog.VARIABLES]
        regimes = ", ".join(regime.value for regime in MarketRegime)
        return (
            "AVAILABLE EXPRESSION SYNTAX (for DYNAMIC strategies and dynamic_quantity):\n"
            f"- Functions: {', '.join(func_sigs)}\n"
            f"- Variables: {', '.join(var_names)}\n"
            f"- MarketRegime values: {regimes}"
        )

    def render_regime_attribution(
            self,
            db_manager: Optional[DatabaseManager],
            ticker_symbol: Optional[str],
            lookback_days: int = DEFAULT_ATTRIBUTION_LOOKBACK_DAYS,
    ) -> str:
        if db_manager is None or not ticker_symbol:
            return ""
        try:
            now = datetime.now(timezone.utc)
            start = now - timedelta(days=max(1, lookback_days))
            with db_manager.get_unit_of_work() as uow:
                trade_repo = uow.get_repository(PostgresTradeRepository)
                trades = trade_repo.get_by_exit_range(ticker_symbol.strip(), start=start, end=now)
        except Exception as exc:  # pylint: disable=broad-except
            self.agent_logger.warning(f"Failed to load regime attribution trades for {ticker_symbol}: {exc}")
            return ""

        if not trades:
            return ""

        by_regime = TradeAttributionService.attribute_by_regime(trades)
        by_strategy_regime = TradeAttributionService.attribute_strategy_by_regime(trades)

        lines = [f"HISTORICAL REGIME ATTRIBUTION ({ticker_symbol}, last {lookback_days}d, {len(trades)} trades):"]
        for regime_name, metrics in sorted(by_regime.items()):
            lines.append(
                f"- Regime {regime_name}: trades={metrics.total_trades}, "
                f"win_rate={metrics.win_rate_pct:.1f}%, net_pnl={metrics.net_pnl:.4f}"
            )

        if by_strategy_regime:
            lines.append("\nSTRATEGY PERFORMANCE BY REGIME:")
            for strat_name, regime_map in sorted(by_strategy_regime.items()):
                parts = [
                    f"{reg}(n={m.total_trades}, wr={m.win_rate_pct:.0f}%, pnl={m.net_pnl:.4f})"
                    for reg, m in sorted(regime_map.items())
                ]
                lines.append(f"- {strat_name}: " + "; ".join(parts))

        return "\n".join(lines)

    def build_grounding_context(
            self,
            strategy_registry: StrategyRegistry,
            db_manager: Optional[DatabaseManager] = None,
            ticker_symbol: Optional[str] = None,
    ) -> str:
        sections = [
            self.render_strategy_catalog(strategy_registry),
            self.render_expression_catalog(),
        ]
        attribution = self.render_regime_attribution(db_manager, ticker_symbol)
        if attribution:
            sections.append(attribution)
        return "\n\n".join(sections)
