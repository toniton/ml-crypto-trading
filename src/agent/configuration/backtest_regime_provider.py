from __future__ import annotations

from typing import Optional

from src.backtest.domain.session import BacktestSession
from src.core.interfaces.database_manager import DatabaseManager
from src.core.interfaces.execution_status import ExecutionStatus
from src.database.repositories.backtest_repository import BacktestRepository
from src.database.repositories.providers.postgres_backtest_repository import (
    PostgresBacktestRepository,
)
from src.logging.agent_logging_mixin import AgentLoggingMixin
from src.trading.analytics.trade_attribution_service import (
    AttributionMetrics,
    TradeAttributionService,
)


class BacktestRegimePerformanceProvider(AgentLoggingMixin):
    """Fetches and formats per-strategy regime performance from latest completed backtests."""

    DEFAULT_SESSION_SCAN_LIMIT = 50

    def __init__(
        self,
        db_manager: Optional[DatabaseManager] = None,
        repository: Optional[BacktestRepository] = None,
    ) -> None:
        self._db_manager = db_manager
        self._repository = repository

    def build_summary(self, target_asset: Optional[str] = None) -> str:
        """Return a prompt-ready summary of backtest strategy performance by market regime."""
        if self._repository is not None:
            return self._build_from_repository(self._repository, target_asset)

        if self._db_manager is None:
            return ""

        try:
            with self._db_manager.get_unit_of_work() as uow:
                repo = uow.get_repository(PostgresBacktestRepository)
                return self._build_from_repository(repo, target_asset)
        except Exception:  # pylint: disable=broad-except
            self.agent_logger.exception(
                "Failed to load backtest strategy-by-regime performance for proposal context"
            )
            return ""

    def _build_from_repository(
        self,
        repo: BacktestRepository,
        target_asset: Optional[str],
    ) -> str:
        sessions = repo.list_sessions(limit=self.DEFAULT_SESSION_SCAN_LIMIT)
        latest_by_asset = self._select_latest_completed(sessions, target_asset)
        if not latest_by_asset:
            return ""

        sections: list[str] = []
        for symbol in sorted(latest_by_asset):
            session = latest_by_asset[symbol]
            result = repo.get_result(session.id)
            if result is None or not result.trades:
                continue
            by_regime = TradeAttributionService.attribute_strategy_by_regime(result.trades)
            if not by_regime:
                continue
            sections.append(self._format_asset_section(symbol, session.id, by_regime))

        if not sections:
            return ""

        header = "BACKTEST STRATEGY PERFORMANCE BY REGIME (latest completed backtests):"
        return header + "\n" + "\n".join(sections)

    @staticmethod
    def _select_latest_completed(
        sessions: list[BacktestSession],
        target_asset: Optional[str],
    ) -> dict[str, BacktestSession]:
        selected: dict[str, BacktestSession] = {}
        normalized_target = target_asset.strip() if target_asset else None
        for session in sessions:
            if session.status != ExecutionStatus.COMPLETED:
                continue
            if normalized_target and session.ticker_symbol != normalized_target:
                continue
            if session.ticker_symbol not in selected:
                selected[session.ticker_symbol] = session
        return selected

    @staticmethod
    def _format_asset_section(
        ticker_symbol: str,
        session_id: str,
        by_regime: dict[str, dict[str, AttributionMetrics]],
    ) -> str:
        lines = [f"Asset {ticker_symbol} (backtest session {session_id}):"]
        for strategy_name in sorted(by_regime):
            lines.append(f"  - Strategy {strategy_name}:")
            regime_map = by_regime[strategy_name]
            for regime in sorted(regime_map):
                metrics = regime_map[regime]
                pf = (
                    f"{metrics.profit_factor:.2f}"
                    if metrics.profit_factor is not None
                    else "n/a"
                )
                lines.append(
                    f"      * {regime}: net_pnl={metrics.net_pnl:+.2f}, "
                    f"win_rate={metrics.win_rate_pct:.1f}%, "
                    f"trades={metrics.total_trades}, profit_factor={pf}"
                )
        return "\n".join(lines)
