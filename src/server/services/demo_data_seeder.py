from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import math

import numpy as np

from api.interfaces.backtest_request import (
    BacktestDataSourceRequest,
    BacktestDataSourceType,
    BacktestRequest,
    ExecutionConfiguration,
)
from api.interfaces.market_data import MarketData
from api.interfaces.trade import Trade
from src.backtest.domain.result import BacktestResult, PortfolioSnapshot
from src.backtest.domain.session import BacktestSession
from src.core.interfaces.database_manager import DatabaseManager
from src.core.interfaces.execution_status import ExecutionStatus
from src.database.repositories.providers.postgres_backtest_repository import (
    PostgresBacktestRepository,
)
from src.database.repositories.providers.postgres_experiment_repository import (
    PostgresExperimentRepository,
)
from src.database.repositories.providers.postgres_trade_repository import (
    PostgresTradeRepository,
)
from src.database.repositories.providers.postgres_walk_forward_repository import (
    PostgresWalkForwardRepository,
)
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.vcs.application.service import VCSService
from src.vcs.domain.exceptions import VcsError


@dataclass(frozen=True)
class DemoSeedSummary:
    """Summary of assets seeded or skipped by DemoDataSeeder."""

    seeded_assets: list[str]
    skipped_assets: list[str]
    commit_hashes: dict[str, str]


@dataclass(frozen=True)
class _AssetSeedSpec:
    ticker_symbol: str
    experiment_id: str
    experiment_name: str
    walk_forward_id: str
    base_price: float
    bar_notional_volume: float
    bar_step_amp: float
    candidate_ids: tuple[str, ...]
    winner_id: str
    regimes: tuple[str, ...]
    live_regimes: tuple[str, ...]
    fee_rate: float
    slippage_base: float
    correlate_live_slippage: bool
    use_diverged_commit: bool


class DemoDataSeeder(ApplicationLoggingMixin):
    """Seeds deterministic, idempotent demo research data for simulated mode."""

    BAR_COUNT = 240
    BASE_TIMESTAMP = 1_735_689_600  # 2025-01-01T00:00:00Z
    HOUR_SECONDS = 3600
    INITIAL_BALANCE = Decimal("10000.0")
    BTC_EXPERIMENT_ID = "demo_exp_btc_usd"
    SOL_EXPERIMENT_ID = "demo_exp_sol_usd"

    def __init__(
        self,
        db_manager: DatabaseManager,
        vcs_service: VCSService,
        seed: int = 42,
    ) -> None:
        self._db_manager = db_manager
        self._vcs = vcs_service
        self._seed = int(seed)

    def seed_if_needed(self, force: bool = False) -> DemoSeedSummary:
        """Seed demo BTC_USD and SOL_USD research artifacts if not already present."""
        rng = np.random.default_rng(self._seed)
        validated_commit, head_commit = self._ensure_demo_commits()
        specs = (
            _AssetSeedSpec(
                ticker_symbol="BTC_USD",
                experiment_id=self.BTC_EXPERIMENT_ID,
                experiment_name="Demo BTC_USD Research Suite",
                walk_forward_id="demo_wf_btc_usd",
                base_price=95_000.0,
                bar_notional_volume=25_000_000.0,
                bar_step_amp=0.008,
                candidate_ids=(
                    "cand_current",
                    "cand_equal_weight",
                    "cand_random_control_42",
                    "cand_momentum_tuned",
                    "cand_regime_filtered",
                    "cand_tight_quorum",
                ),
                winner_id="cand_regime_filtered",
                regimes=("TRENDING_UP", "RANGING", "HIGH_VOLATILITY"),
                live_regimes=("TRENDING_UP", "RANGING", "HIGH_VOLATILITY"),
                fee_rate=0.0005,
                slippage_base=0.6,
                correlate_live_slippage=False,
                use_diverged_commit=False,
            ),
            _AssetSeedSpec(
                ticker_symbol="SOL_USD",
                experiment_id=self.SOL_EXPERIMENT_ID,
                experiment_name="Demo SOL_USD Overfit Warning Suite",
                walk_forward_id="demo_wf_sol_usd",
                base_price=180.0,
                bar_notional_volume=120_000.0,
                bar_step_amp=0.018,
                candidate_ids=(
                    "cand_current",
                    "cand_equal_weight",
                    "cand_random_control_42",
                    "cand_fast_rsi_1",
                    "cand_fast_rsi_2",
                    "cand_fast_rsi_3",
                    "cand_fast_rsi_4",
                    "cand_fast_rsi_5",
                ),
                winner_id="cand_fast_rsi_3",
                regimes=("TRENDING_UP",),
                live_regimes=("HIGH_VOLATILITY", "RANGING"),
                fee_rate=0.0020,
                slippage_base=2.5,
                correlate_live_slippage=True,
                use_diverged_commit=True,
            ),
        )

        seeded: list[str] = []
        skipped: list[str] = []
        commit_hashes: dict[str, str] = {}
        for spec in specs:
            if not force and self._experiment_exists(spec.experiment_id):
                skipped.append(spec.ticker_symbol)
                commit_hashes[spec.ticker_symbol] = (
                    validated_commit if spec.use_diverged_commit else head_commit
                )
                continue
            base_commit = validated_commit if spec.use_diverged_commit else head_commit
            self._seed_asset(spec=spec, base_commit=base_commit, rng=rng)
            seeded.append(spec.ticker_symbol)
            commit_hashes[spec.ticker_symbol] = base_commit

        return DemoSeedSummary(
            seeded_assets=seeded,
            skipped_assets=skipped,
            commit_hashes=commit_hashes,
        )

    def _ensure_demo_commits(self) -> tuple[str, str]:
        try:
            current_head = self._vcs.resolve_commit_hash("HEAD")
        except VcsError:
            demo_config = {
                "version": "1.0",
                "assets": [
                    {"ticker_symbol": "BTC_USD", "strategies": []},
                    {"ticker_symbol": "SOL_USD", "strategies": []},
                ],
            }
            created = self._vcs.seed_if_empty(
                demo_config,
                author="demo-seeder",
                message="Seed initial demo trading configuration",
            )
            current_head = (
                created.hash
                if created is not None
                else self._vcs.resolve_commit_hash("HEAD")
            )
        validated_hash = f"demo_val_{current_head[:12]}"
        return validated_hash, current_head

    def _experiment_exists(self, experiment_id: str) -> bool:
        with self._db_manager.get_unit_of_work() as uow:
            repo = uow.get_repository(PostgresExperimentRepository)
            return repo.get_experiment(experiment_id) is not None

    def _seed_asset(
        self,
        spec: _AssetSeedSpec,
        base_commit: str,
        rng: np.random.Generator,
    ) -> None:
        market_bars, bar_returns = self._build_market_series(spec, rng)
        start_dt = datetime.fromtimestamp(self.BASE_TIMESTAMP, tz=timezone.utc)
        end_dt = start_dt + timedelta(hours=self.BAR_COUNT - 1)

        bindings: list[dict[str, object]] = []
        report_candidates: dict[str, object] = {}

        with self._db_manager.get_unit_of_work() as uow:
            bt_repo = uow.get_repository(PostgresBacktestRepository)
            exp_repo = uow.get_repository(PostgresExperimentRepository)
            wf_repo = uow.get_repository(PostgresWalkForwardRepository)
            trade_repo = uow.get_repository(PostgresTradeRepository)

            for idx, cid in enumerate(spec.candidate_ids):
                session_id = f"demo_bt_{spec.ticker_symbol.lower()}_{cid}"
                result, metrics = self._build_candidate_result(
                    spec=spec,
                    candidate_id=cid,
                    session_id=session_id,
                    idx=idx,
                    market_bars=market_bars,
                    bar_returns=bar_returns,
                    rng=rng,
                )
                session = BacktestSession(
                    id=session_id,
                    ticker_symbol=spec.ticker_symbol,
                    request=BacktestRequest(
                        ticker_symbol=spec.ticker_symbol,
                        start_time=start_dt,
                        end_time=end_dt,
                        data_source=BacktestDataSourceRequest(
                            source_type=BacktestDataSourceType.MARKET_DATA,
                        ),
                        initial_balance=self.INITIAL_BALANCE,
                        execution=result.execution,
                    ),
                    commit_hash=base_commit,
                    status=ExecutionStatus.COMPLETED,
                    started_at=start_dt,
                    completed_at=end_dt,
                )
                bt_repo.save_session(session)
                bt_repo.save_result(result, metrics=metrics)
                bindings.append(
                    {
                        "candidate_id": cid,
                        "backtest_session_id": session_id,
                        "backtest_status": "COMPLETED",
                        "status": "COMPLETED",
                    }
                )
                wf_oos_ret = (
                    14.2
                    if cid == spec.winner_id and not spec.use_diverged_commit
                    else (
                        3.5
                        if cid == spec.winner_id
                        else round(float(rng.normal(1.2, 2.8)), 2)
                    )
                )
                report_candidates[cid] = {
                    "candidate_id": cid,
                    "name": cid.replace("_", " ").title(),
                    "backtest": metrics,
                    "walk_forward": {"aggregate_oos_return_pct": wf_oos_ret},
                }

            exp_repo.save_experiment(
                experiment_id=spec.experiment_id,
                name=spec.experiment_name,
                ticker_symbol=spec.ticker_symbol,
                branch_id=f"demo_branch_{spec.ticker_symbol.lower()}",
                base_commit_hash=base_commit,
                status="COMPLETED",
                spec={
                    "name": spec.experiment_name,
                    "ticker_symbol": spec.ticker_symbol,
                    "base_commit_hash": base_commit,
                    "branch_id": f"demo_branch_{spec.ticker_symbol.lower()}",
                },
                run_bindings=bindings,
                report={"candidates": report_candidates},
            )
            wf_repo.save_run(
                run_id=spec.walk_forward_id,
                ticker_symbol=spec.ticker_symbol,
                status="COMPLETED",
                spec={
                    "ticker_symbol": spec.ticker_symbol,
                    "configuration": {"vcs_commit_hash": base_commit},
                },
                summary=self._build_walk_forward_summary(spec),
                started_at=start_dt,
                completed_at=end_dt,
            )
            for live_trade in self._build_live_trades(spec, base_commit, rng):
                trade_repo.upsert(live_trade)

    def _build_market_series(
        self,
        spec: _AssetSeedSpec,
        rng: np.random.Generator,
    ) -> tuple[list[MarketData], list[float]]:
        bars: list[MarketData] = []
        returns: list[float] = []
        price = spec.base_price
        for i in range(self.BAR_COUNT):
            ts = float(self.BASE_TIMESTAMP + i * self.HOUR_SECONDS)
            wave = spec.bar_step_amp * math.sin(i * 0.42)
            noise = float(rng.normal(0.0, spec.bar_step_amp * 0.25))
            bar_ret = wave + noise
            bar_volume = (spec.bar_notional_volume / max(price, 1e-6)) * float(
                rng.uniform(0.85, 1.15)
            )
            bars.append(
                MarketData(
                    volume=Decimal(f"{bar_volume:.6f}"),
                    high_price=Decimal(f"{price * 1.004:.4f}"),
                    low_price=Decimal(f"{price * 0.996:.4f}"),
                    close_price=Decimal(f"{price:.4f}"),
                    timestamp=ts,
                )
            )
            returns.append(bar_ret)
            price = max(1.0, price * (1.0 + bar_ret))
        return bars, returns

    def _build_candidate_result(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
        self,
        spec: _AssetSeedSpec,
        candidate_id: str,
        session_id: str,
        idx: int,
        market_bars: list[MarketData],
        bar_returns: list[float],
        rng: np.random.Generator,
    ) -> tuple[BacktestResult, dict[str, object]]:
        is_winner = candidate_id == spec.winner_id
        equity = float(self.INITIAL_BALANCE)
        snapshots: list[PortfolioSnapshot] = []
        for i, market_bar in enumerate(market_bars):
            mkt_ret = bar_returns[i]
            if is_winner and not spec.use_diverged_commit:
                exposure = 0.85 if mkt_ret > 0.0 else 0.0
            elif spec.use_diverged_commit:
                phase = (i + idx * 2) % 3
                exposure = 0.7 if (phase != 0 and float(rng.random()) > 0.3) else 0.0
            else:
                exposure = 0.7 if (i + idx) % 4 < 2 else 0.1
            price = float(market_bar.close_price)
            qty = (equity * exposure) / price
            snapshots.append(
                PortfolioSnapshot(
                    timestamp=int(market_bar.timestamp),
                    cash=Decimal(f"{equity * (1.0 - exposure):.4f}"),
                    positions=(
                        {spec.ticker_symbol: Decimal(f"{qty:.6f}")}
                        if qty > 0.0
                        else {}
                    ),
                    equity=Decimal(f"{equity:.4f}"),
                )
            )
            fee_drag = spec.fee_rate * 0.25 if exposure > 0.0 else 0.0
            equity = max(100.0, equity * (1.0 + exposure * mkt_ret - fee_drag))

        trades = self._build_simulated_trades(spec, candidate_id, is_winner, rng)
        exec_cfg = ExecutionConfiguration(
            latency_ms=250.0,
            slippage_ticks=2,
            fee_rate=Decimal(str(spec.fee_rate)),
        )
        result = BacktestResult(
            session_id=session_id,
            ticker_symbol=spec.ticker_symbol,
            initial_balance=self.INITIAL_BALANCE,
            final_balance=Decimal(f"{equity:.4f}"),
            final_equity=Decimal(f"{equity:.4f}"),
            execution=exec_cfg,
            portfolio_snapshots=snapshots,
            market_series=market_bars,
            trades=trades,
        )
        pct_return = round(
            ((equity - float(self.INITIAL_BALANCE)) / float(self.INITIAL_BALANCE)) * 100.0,
            2,
        )
        metrics: dict[str, object] = {
            "percentage_return": pct_return,
            "total_trades": len(trades),
            "absolute_pnl": round(equity - float(self.INITIAL_BALANCE), 2),
        }
        return result, metrics

    def _build_simulated_trades(
        self,
        spec: _AssetSeedSpec,
        candidate_id: str,
        is_winner: bool,
        rng: np.random.Generator,
    ) -> list[Trade]:
        trades: list[Trade] = []
        base_price = spec.base_price
        for i in range(24):
            qty_val = 0.05 if spec.ticker_symbol == "BTC_USD" else 20.0
            if not spec.use_diverged_commit:
                edge = 0.018 if (is_winner and i % 4 != 0) else (-0.006 if i % 4 == 0 else 0.007)
            else:
                edge = 0.0105 if i % 3 != 0 else -0.003
            entry_p = base_price * float(rng.uniform(0.98, 1.02))
            exit_p = entry_p * (1.0 + edge)
            entry_fee = Decimal(f"{entry_p * qty_val * spec.fee_rate:.4f}")
            exit_fee = Decimal(f"{exit_p * qty_val * spec.fee_rate:.4f}")
            regime = spec.regimes[i % len(spec.regimes)]
            ts = float(self.BASE_TIMESTAMP + i * 8 * self.HOUR_SECONDS)
            trades.append(
                Trade.create(
                    trade_id=f"demo_sim_{spec.ticker_symbol.lower()}_{candidate_id}_{i}",
                    ticker_symbol=spec.ticker_symbol,
                    entry_order_uuid=f"demo_se_{candidate_id}_{i}",
                    exit_order_uuid=f"demo_sx_{candidate_id}_{i}",
                    entry_price=Decimal(f"{entry_p:.4f}"),
                    exit_price=Decimal(f"{exit_p:.4f}"),
                    quantity=Decimal(f"{qty_val:.6f}"),
                    entry_fee=entry_fee,
                    exit_fee=exit_fee,
                    entry_timestamp=ts,
                    exit_timestamp=ts + 3600.0 * (1.0 + (i % 3)),
                    slippage=Decimal(f"{spec.slippage_base:.4f}"),
                    winning_strategy="DemoRegimeMomentum",
                    entry_regime=regime,
                    exit_regime=regime,
                )
            )
        return trades

    def _build_live_trades(
        self,
        spec: _AssetSeedSpec,
        base_commit: str,
        rng: np.random.Generator,
    ) -> list[Trade]:
        trades: list[Trade] = []
        start_ts = float(self.BASE_TIMESTAMP + (self.BAR_COUNT - 48) * self.HOUR_SECONDS)
        for i in range(20):
            base_qty = 0.05 if spec.ticker_symbol == "BTC_USD" else 10.0 + i * 2.5
            edge = 0.011 if (not spec.use_diverged_commit and i % 3 != 0) else -0.004
            entry_p = spec.base_price * float(rng.uniform(0.99, 1.01))
            exit_p = entry_p * (1.0 + edge)
            entry_fee = Decimal(f"{entry_p * base_qty * spec.fee_rate * 1.15:.4f}")
            exit_fee = Decimal(f"{exit_p * base_qty * spec.fee_rate * 1.15:.4f}")
            slip = (
                spec.slippage_base + i * 2.2
                if spec.correlate_live_slippage
                else spec.slippage_base * 1.2
            )
            regime = spec.live_regimes[i % len(spec.live_regimes)]
            ts = start_ts + i * 2 * self.HOUR_SECONDS
            trades.append(
                Trade.create(
                    trade_id=f"demo_live_{spec.ticker_symbol.lower()}_{i}",
                    ticker_symbol=spec.ticker_symbol,
                    entry_order_uuid=f"demo_le_{spec.ticker_symbol.lower()}_{i}",
                    exit_order_uuid=f"demo_lx_{spec.ticker_symbol.lower()}_{i}",
                    entry_price=Decimal(f"{entry_p:.4f}"),
                    exit_price=Decimal(f"{exit_p:.4f}"),
                    quantity=Decimal(f"{base_qty:.6f}"),
                    entry_fee=entry_fee,
                    exit_fee=exit_fee,
                    entry_timestamp=ts,
                    exit_timestamp=ts + 2700.0 + (i % 4) * 900.0,
                    slippage=Decimal(f"{slip:.4f}"),
                    commit_hash=base_commit,
                    winning_strategy="DemoRegimeMomentum",
                    entry_regime=regime,
                    exit_regime=regime,
                )
            )
        return trades

    @staticmethod
    def _build_walk_forward_summary(spec: _AssetSeedSpec) -> dict[str, object]:
        if not spec.use_diverged_commit:
            return {
                "in_sample_return_pct": 16.4,
                "out_of_sample_return_pct": 14.2,
                "aggregate_oos_return_pct": 14.2,
                "max_out_of_sample_drawdown_pct": 4.8,
                "out_of_sample_sharpe_ratio": 1.85,
                "walk_forward_efficiency_ratio": 0.87,
                "stability_classification": "ROBUST",
                "regime_breakdown": {
                    "TRENDING_UP": {"return_pct": 9.1, "trade_count": 10, "net_pnl": 910.0},
                    "RANGING": {"return_pct": 3.4, "trade_count": 8, "net_pnl": 340.0},
                    "HIGH_VOLATILITY": {"return_pct": 1.7, "trade_count": 6, "net_pnl": 170.0},
                },
            }
        return {
            "in_sample_return_pct": 21.0,
            "out_of_sample_return_pct": 3.5,
            "aggregate_oos_return_pct": 3.5,
            "max_out_of_sample_drawdown_pct": 14.2,
            "out_of_sample_sharpe_ratio": 0.34,
            "walk_forward_efficiency_ratio": 0.17,
            "stability_classification": "FRAGILE",
            "regime_breakdown": {
                "TRENDING_UP": {"return_pct": 3.5, "trade_count": 18, "net_pnl": 350.0},
            },
        }
