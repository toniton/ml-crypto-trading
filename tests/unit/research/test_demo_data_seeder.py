from __future__ import annotations

from contextlib import contextmanager
import sys
from typing import Any, Optional

import pytest

from api.interfaces.research import DriftCategory
from api.interfaces.trade import Trade
from src.backtest.domain.result import BacktestResult
from src.backtest.domain.session import BacktestSession
from src.configuration.application_config import ApplicationConfig
from src.database.repositories.mappers.backtest_db_vs_entity_mapper import (
    BacktestDBVSEntityMapper,
)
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
from src.server.services.demo_data_seeder import DemoDataSeeder
from src.server.services.research_report_service import ResearchReportService


class _FakeBacktestRepo:
    def __init__(self) -> None:
        self.sessions: dict[str, BacktestSession] = {}
        self.daos: dict[str, Any] = {}

    def save_session(self, session: BacktestSession) -> None:
        self.sessions[session.id] = session

    def save_result(self, result: BacktestResult, metrics: Optional[dict[str, Any]] = None) -> None:
        self.daos[result.session_id] = BacktestDBVSEntityMapper.result_to_dao(result, metrics)

    def get_result(self, session_id: str) -> Optional[BacktestResult]:
        dao = self.daos.get(session_id)
        return BacktestDBVSEntityMapper.dao_to_result(dao) if dao else None

    def list_sessions(self, limit: int = 50) -> list[BacktestSession]:
        return list(self.sessions.values())[:limit]


class _FakeExperimentRepo:
    def __init__(self) -> None:
        self.experiments: dict[str, dict[str, Any]] = {}

    def save_experiment(self, **kwargs: Any) -> None:
        self.experiments[kwargs["experiment_id"]] = dict(kwargs)

    def get_experiment(self, experiment_id: str) -> Optional[dict[str, Any]]:
        return self.experiments.get(experiment_id)

    def list_experiments(self, limit: int = 50) -> list[dict[str, Any]]:
        return list(self.experiments.values())[:limit]


class _FakeWalkForwardRepo:
    def __init__(self) -> None:
        self.runs: dict[str, dict[str, Any]] = {}

    def save_run(self, **kwargs: Any) -> None:
        self.runs[kwargs["run_id"]] = dict(kwargs)


class _FakeTradeRepo:
    def __init__(self) -> None:
        self.trades: dict[str, Trade] = {}

    def upsert(self, trade: Trade) -> None:
        self.trades[trade.trade_id] = trade

    def get_recent_by_ticker_symbol(self, ticker_symbol: str, limit: int) -> list[Trade]:
        matched = [t for t in self.trades.values() if t.ticker_symbol == ticker_symbol]
        matched.sort(key=lambda t: t.exit_timestamp, reverse=True)
        return matched[:limit]


class _FakeDbManager:
    def __init__(self) -> None:
        self.bt_repo = _FakeBacktestRepo()
        self.exp_repo = _FakeExperimentRepo()
        self.wf_repo = _FakeWalkForwardRepo()
        self.trade_repo = _FakeTradeRepo()
        self._repos = {
            PostgresBacktestRepository: self.bt_repo,
            PostgresExperimentRepository: self.exp_repo,
            PostgresWalkForwardRepository: self.wf_repo,
            PostgresTradeRepository: self.trade_repo,
        }

    @contextmanager
    def get_unit_of_work(self):
        class _Uow:
            def __init__(self, repos: dict[Any, Any]) -> None:
                self._repos = repos

            def get_repository(self, repo_cls: Any) -> Any:
                return self._repos[repo_cls]

        yield _Uow(self._repos)


class _FakeVcsService:
    def __init__(self, head_hash: str = "head1111aaaa2222") -> None:
        self._head_hash = head_hash

    def resolve_commit_hash(self, _ref: str) -> str:
        return self._head_hash

    def seed_if_empty(self, *_args: Any, **_kwargs: Any) -> None:
        return None


class TestDemoDataSeeder:
    def test_application_config_rejects_seed_demo_data_outside_simulated_mode(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["main.py"])
        with pytest.raises(ValueError, match="simulated=true"):
            ApplicationConfig.model_validate(
                {
                    "assets-conf": "trading-config.yaml",
                    "simulated": False,
                    "seed_demo_data": True,
                }
            )

        valid = ApplicationConfig.model_validate(
            {
                "assets-conf": "trading-config.yaml",
                "simulated": True,
                "seed_demo_data": True,
            }
        )
        assert valid.seed_demo_data is True

    def test_seeder_is_idempotent_and_powers_full_research_reports(self) -> None:
        db = _FakeDbManager()
        vcs = _FakeVcsService()
        seeder = DemoDataSeeder(db_manager=db, vcs_service=vcs, seed=42)

        first = seeder.seed_if_needed()
        assert first.seeded_assets == ["BTC_USD", "SOL_USD"]
        assert first.skipped_assets == []

        second = seeder.seed_if_needed()
        assert second.seeded_assets == []
        assert second.skipped_assets == ["BTC_USD", "SOL_USD"]

        report_service = ResearchReportService(db_manager=db, vcs_service=vcs)
        btc = report_service.build_report("BTC_USD")
        sol = report_service.build_report("SOL_USD")

        assert btc.statistical_validation.selected_candidate_id == "cand_regime_filtered"
        assert btc.statistical_validation.inference is not None
        assert btc.statistical_validation.inference.periods_per_year > 8000.0
        assert btc.statistical_validation.pbo.available is True
        assert "circular signal-shift" in btc.statistical_validation.placebo.note
        assert btc.robustness is not None
        assert btc.robustness.break_even_cost_multiplier is not None
        assert btc.capacity is not None
        assert btc.drift_classification is not None
        btc_ret_dist = next(
            d for d in btc.drift_classification.distributions if d.metric == "trade_return_pct"
        )
        assert btc_ret_dist.live_p50 is not None
        assert abs(btc_ret_dist.live_p50) < 20.0

        assert sol.statistical_validation.pbo.available is True
        assert sol.robustness is not None
        assert sol.robustness.regime_concentration_pct is not None
        assert sol.robustness.regime_concentration_pct >= 80.0
        assert sol.capacity is not None
        assert sol.capacity.tiers[-1].fill_rate_pct < btc.capacity.tiers[-1].fill_rate_pct
        assert sol.drift_classification is not None
        sol_categories = set(sol.drift_classification.categories)
        assert DriftCategory.CONFIG_DRIFT in sol_categories
        assert DriftCategory.CAPACITY_DRIFT in sol_categories
        assert sol.outstanding_requirements
