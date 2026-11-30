from __future__ import annotations

import time
from decimal import Decimal
from unittest.mock import MagicMock
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.interfaces.market_data import MarketData
from api.interfaces.promotion import CreateSimulatedRunRequest, SimulatedRunMarketDataSpec
from src.database.dao.experiment_dao import ExperimentDao
from src.database.dao.promotion_audit_event_dao import PromotionAuditEventDao
from src.database.dao.simulated_run_dao import SimulatedRunDao
from src.database.dao.simulation_report_dao import SimulationReportDao
from src.database.repositories.providers.postgres_experiment_repository import (
    PostgresExperimentRepository,
)
from src.database.sqlalchemy_database_manager import SqlAlchemyDatabaseManager
from src.events.message_event_bus import MessageEventBus
from src.recorder.market_data_store import MarketDataStore
from src.server.services.promotion_policy import PromotionPolicy
from src.server.services.simulation_orchestrator import SimulationOrchestrator
from src.server.services.simulation_report_service import SimulationReportService
from src.simulation.live_market_data_provider import LiveSimulationMarketDataProvider
from src.trading.events import MarketDataEvent


class DummyDbManager:
    def __init__(self, session_factory):
        self._session_factory = session_factory

    def get_unit_of_work(self):
        from src.database.sqlalchemy_unit_of_work import SqlAlchemyUnitOfWork
        return SqlAlchemyUnitOfWork(self._session_factory())


class TestSimulationOrchestrator:
    def setup_method(self):
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SqlAlchemyDatabaseManager.BaseTableModel.metadata.create_all(
            self.engine,
            tables=[
                ExperimentDao.__table__,
                SimulatedRunDao.__table__,
                SimulationReportDao.__table__,
                PromotionAuditEventDao.__table__,
            ],
        )
        self.session_factory = sessionmaker(bind=self.engine)
        self.db_manager = DummyDbManager(self.session_factory)

        # Seed valid experiment with a candidate
        with self.db_manager.get_unit_of_work() as uow:
            exp_repo = uow.get_repository(PostgresExperimentRepository)
            exp_repo.save_experiment(
                experiment_id="exp_btc",
                name="BTC Strategy Experiment",
                ticker_symbol="BTC_USD",
                branch_id="exp-branch-01",
                base_commit_hash="a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
                status="DRAFT",
                spec={
                    "candidates": [
                        {
                            "candidate_id": "cand_trend",
                            "name": "Trend Candidate",
                            "strategy_weights": {"TrendBreakout": 1.5},
                            "candidate_commit_hash": "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2",
                        },
                        {
                            "candidate_id": "cand_invalid",
                            "name": "Invalid Candidate",
                            "strategy_weights": {},
                        },
                    ]
                },
                run_bindings=[{"run_id": "prior_bt_1"}],
            )

        self.policy = PromotionPolicy(min_trades=5)
        self.report_service = SimulationReportService(self.db_manager, self.policy)

        tick_counter = 0

        def mock_feed(_exchange, _ticker):
            nonlocal tick_counter
            tick_counter += 1
            p = Decimal("50000.0") if (tick_counter % 2 != 0) else Decimal("52000.0")
            m = MagicMock()
            m.close_price = p
            return m

        self.mock_feed = mock_feed
        self.orchestrator = SimulationOrchestrator(
            db_manager=self.db_manager,
            report_service=self.report_service,
            policy=self.policy,
            market_data_provider=self.mock_feed,
        )

    def teardown_method(self):
        for run_id in list(self.orchestrator._cancellation_events.keys()):
            self.orchestrator.cancel_simulated_run(run_id)
        for thread in list(self.orchestrator._active_threads.values()):
            thread.join(timeout=1.0)
        self.engine.dispose()

    def test_start_simulated_run_enforces_gate_a(self):
        # Candidate with empty weights fails Gate A
        req = CreateSimulatedRunRequest(
            experiment_id="exp_btc",
            candidate_id="cand_invalid",
        )
        with pytest.raises(ValueError, match="Gate A failed"):
            self.orchestrator.start_simulated_run(req)

    def test_start_simulated_run_executes_and_reaches_report_ready(self):
        req = CreateSimulatedRunRequest(
            experiment_id="exp_btc",
            candidate_id="cand_trend",
            market_data=SimulatedRunMarketDataSpec(ticker_symbol="BTC_USD", duration_hours=3, real_time=False),
        )

        res = self.orchestrator.start_simulated_run(req)
        assert res["run_id"].startswith("sim_run_")
        assert res["status"] == "SIMULATION_QUEUED"

        run_id = res["run_id"]
        for _ in range(30):
            time.sleep(0.1)
            run = self.orchestrator.get_simulated_run(run_id)
            if run and run["status"] == "REPORT_READY":
                break

        final_run = self.orchestrator.get_simulated_run(run_id)
        assert final_run is not None
        assert final_run["status"] == "REPORT_READY"

        report = self.report_service.get_report_by_run(run_id)
        assert report is not None
        assert report["decision"] == "PASS"
        assert report["summary_metrics"]["executed_trades"] >= 5

    def test_real_time_simulated_run_observes_and_can_be_concluded(self):
        req = CreateSimulatedRunRequest(
            experiment_id="exp_btc",
            candidate_id="cand_trend",
            market_data=SimulatedRunMarketDataSpec(ticker_symbol="BTC_USD", duration_hours=48, real_time=True),
        )

        res = self.orchestrator.start_simulated_run(req)
        run_id = res["run_id"]

        time.sleep(0.2)
        simulating_run = self.orchestrator.get_simulated_run(run_id)
        assert simulating_run is not None
        assert simulating_run["status"] == "SIMULATING"
        assert "planned_end_at" in simulating_run["market_data_spec"]

        conclude_res = self.orchestrator.conclude_simulated_run(run_id)
        assert conclude_res["status"] == "REPORT_READY"

        final_run = self.orchestrator.get_simulated_run(run_id)
        assert final_run is not None
        assert final_run["status"] == "REPORT_READY"

        report = self.report_service.get_report_by_run(run_id)
        assert report is not None
        assert report["decision"] == "INCONCLUSIVE"

    def test_cancel_simulated_run(self):
        req = CreateSimulatedRunRequest(
            experiment_id="exp_btc",
            candidate_id="cand_trend",
        )
        res = self.orchestrator.start_simulated_run(req)
        run_id = res["run_id"]

        cancel_res = self.orchestrator.cancel_simulated_run(run_id)
        assert cancel_res["status"] == "CANCELLED"

        run = self.orchestrator.get_simulated_run(run_id)
        assert run["status"] == "CANCELLED"

    def test_direct_baseline_cancellation_is_rejected(self):
        req = CreateSimulatedRunRequest(
            experiment_id="exp_btc",
            candidate_id="cand_trend",
        )
        res = self.orchestrator.start_simulated_run(req)
        baseline_run_id = res["baseline_run_id"]

        with pytest.raises(ValueError, match="Direct cancellation of baseline run"):
            self.orchestrator.cancel_simulated_run(baseline_run_id)

    def test_unbacked_simulation_yields_inconclusive(self):
        unbacked_orchestrator = SimulationOrchestrator(
            db_manager=self.db_manager,
            report_service=self.report_service,
            policy=self.policy,
            market_data_provider=None,
        )
        req = CreateSimulatedRunRequest(
            experiment_id="exp_btc",
            candidate_id="cand_trend",
            market_data=SimulatedRunMarketDataSpec(ticker_symbol="BTC_USD", duration_hours=3, real_time=False),
        )
        res = unbacked_orchestrator.start_simulated_run(req)
        run_id = res["run_id"]
        for _ in range(30):
            time.sleep(0.1)
            run = unbacked_orchestrator.get_simulated_run(run_id)
            if run and run["status"] == "REPORT_READY":
                break

        report = self.report_service.get_report_by_run(run_id)
        assert report is not None
        assert report["decision"] == "INCONCLUSIVE"

    def test_candidate_with_disabled_strategy_produces_no_trades(self):
        with self.db_manager.get_unit_of_work() as uow:
            exp_repo = uow.get_repository(PostgresExperimentRepository)
            exp_repo.save_experiment(
                experiment_id="exp_disabled",
                name="Disabled Strategy Experiment",
                ticker_symbol="BTC_USD",
                branch_id="exp-branch-disabled",
                base_commit_hash="a1b2c3d4e5f6",
                status="DRAFT",
                spec={
                    "candidates": [
                        {
                            "candidate_id": "cand_off",
                            "name": "Disabled Candidate",
                            "candidate_commit_hash": "a1b2c3d4e5f6",
                            "strategies": [{"name": "TrendBreakout", "weight": 1.0, "enabled": False}],
                        }
                    ]
                },
                run_bindings=[{"run_id": "prior_bt_1"}],
            )

        req = CreateSimulatedRunRequest(
            experiment_id="exp_disabled",
            candidate_id="cand_off",
            market_data=SimulatedRunMarketDataSpec(ticker_symbol="BTC_USD", duration_hours=3, real_time=False),
        )
        res = self.orchestrator.start_simulated_run(req)
        run_id = res["run_id"]
        for _ in range(30):
            time.sleep(0.1)
            run = self.orchestrator.get_simulated_run(run_id)
            if run and run["status"] == "REPORT_READY":
                break

        report = self.report_service.get_report_by_run(run_id)
        assert report is not None
        assert report["summary_metrics"]["executed_trades"] == 0
        assert report["decision"] == "INCONCLUSIVE"


class TestLiveSimulationMarketDataProvider:
    def test_caches_latest_market_data_from_event_bus(self) -> None:
        event_bus = MessageEventBus()
        provider = LiveSimulationMarketDataProvider(event_bus=event_bus)
        provider.subscribe()
        try:
            older = MarketData(
                volume=Decimal("10"),
                high_price=Decimal("49500"),
                low_price=Decimal("49000"),
                close_price=Decimal("49200"),
                timestamp=1_700_000_000,
            )
            newer = MarketData(
                volume=Decimal("42.5"),
                high_price=Decimal("51000"),
                low_price=Decimal("50100"),
                close_price=Decimal("50500"),
                timestamp=1_700_000_060,
            )
            event_bus.publish(MarketDataEvent(ticker_symbol="BTC_USD", market_data=older))
            event_bus.publish(MarketDataEvent(ticker_symbol="BTC_USD", market_data=newer))

            assert provider("CRYPTO_DOT_COM", "BTC_USD") == newer
        finally:
            provider.close()
            event_bus.close()

    def test_ignores_non_positive_close_price_events(self) -> None:
        event_bus = MessageEventBus()
        provider = LiveSimulationMarketDataProvider(event_bus=event_bus)
        provider.subscribe()
        try:
            valid = MarketData(
                volume=Decimal("5"),
                high_price=Decimal("50100"),
                low_price=Decimal("49900"),
                close_price=Decimal("50000"),
                timestamp=1_700_000_000,
            )
            invalid = MarketData(
                volume=Decimal("0"),
                high_price=Decimal("0"),
                low_price=Decimal("0"),
                close_price=Decimal("0"),
                timestamp=1_700_000_060,
            )
            event_bus.publish(MarketDataEvent(ticker_symbol="BTC_USD", market_data=valid))
            event_bus.publish(MarketDataEvent(ticker_symbol="BTC_USD", market_data=invalid))

            assert provider("CRYPTO_DOT_COM", "BTC_USD") == valid
        finally:
            provider.close()
            event_bus.close()

    def test_falls_back_to_market_data_store_before_first_event(self) -> None:
        event_bus = MessageEventBus()
        store = MarketDataStore(max_age=None)
        recorded = MarketData(
            volume=Decimal("12"),
            high_price=Decimal("50200"),
            low_price=Decimal("49800"),
            close_price=Decimal("50050"),
            timestamp=1_700_000_000,
        )
        store.record("BTC_USD", recorded)

        provider = LiveSimulationMarketDataProvider(
            event_bus=event_bus,
            fallback_store=store,
        )
        provider.subscribe()
        try:
            assert provider("CRYPTO_DOT_COM", "BTC_USD") == recorded

            live_tick = MarketData(
                volume=Decimal("20"),
                high_price=Decimal("51200"),
                low_price=Decimal("50800"),
                close_price=Decimal("51000"),
                timestamp=1_700_000_060,
            )
            event_bus.publish(MarketDataEvent(ticker_symbol="BTC_USD", market_data=live_tick))
            assert provider("CRYPTO_DOT_COM", "BTC_USD") == live_tick
        finally:
            provider.close()
            event_bus.close()

    def test_close_unsubscribes_from_event_bus(self) -> None:
        event_bus = MessageEventBus()
        provider = LiveSimulationMarketDataProvider(event_bus=event_bus)
        provider.subscribe()
        provider.close()
        provider.close()
        try:
            tick = MarketData(
                volume=Decimal("10"),
                high_price=Decimal("50500"),
                low_price=Decimal("49900"),
                close_price=Decimal("50200"),
                timestamp=1_700_000_000,
            )
            event_bus.publish(MarketDataEvent(ticker_symbol="BTC_USD", market_data=tick))
            assert provider("CRYPTO_DOT_COM", "BTC_USD") is None
        finally:
            event_bus.close()

    def test_returns_none_when_no_event_or_fallback_available(self) -> None:
        event_bus = MessageEventBus()
        provider = LiveSimulationMarketDataProvider(event_bus=event_bus)
        try:
            assert provider("CRYPTO_DOT_COM", "BTC_USD") is None
        finally:
            event_bus.close()


class TestSimulationExchangeAndTickResolution:  # pylint: disable=protected-access
    def test_resolve_exchange_prefers_explicit_market_data_spec(self) -> None:
        spec = SimulatedRunMarketDataSpec(ticker_symbol="BTC_USD", exchange="CRYPTO_DOT_COM")
        resolved = SimulationOrchestrator._resolve_exchange(
            mkt_spec=spec,
            candidate_source={"exchange": "BINANCE"},
            base_config={},
            target_ticker="BTC_USD",
        )
        assert resolved == "CRYPTO_DOT_COM"

    def test_resolve_exchange_falls_back_to_matching_asset_config(self) -> None:
        spec = SimulatedRunMarketDataSpec(ticker_symbol="BTC_USD", exchange="SIMULATED")
        resolved = SimulationOrchestrator._resolve_exchange(
            mkt_spec=spec,
            candidate_source={},
            base_config={
                "assets": [
                    {
                        "base_ticker_symbol": "ETH",
                        "quote_ticker_symbol": "USD",
                        "exchange": "BINANCE",
                    },
                    {
                        "base_ticker_symbol": "BTC",
                        "quote_ticker_symbol": "USD",
                        "exchange": "CRYPTO_DOT_COM",
                    },
                ]
            },
            target_ticker="BTC_USD",
        )
        assert resolved == "CRYPTO_DOT_COM"

    def test_fetch_tick_price_returns_live_flag_and_forwards_exchange(self) -> None:
        rest_manager = MagicMock()
        rest_manager.get_market_data.return_value = MarketData(
            volume=Decimal("5"),
            high_price=Decimal("50500"),
            low_price=Decimal("49900"),
            close_price=Decimal("50250"),
            timestamp=1_700_000_000,
        )

        price, is_live = SimulationOrchestrator._fetch_tick_price(
            rest_manager=rest_manager,
            exchange="CRYPTO_DOT_COM",
            ticker="BTC_USD",
            base_mkt_price=50000.0,
            step_idx=0,
        )
        assert price == 50250.0
        assert is_live is True
        rest_manager.get_market_data.assert_called_once_with("CRYPTO_DOT_COM", "BTC_USD")

    def test_fetch_tick_price_returns_synthetic_fallback_on_missing_feed(self) -> None:
        rest_manager = MagicMock()
        rest_manager.get_market_data.return_value = None

        price, is_live = SimulationOrchestrator._fetch_tick_price(
            rest_manager=rest_manager,
            exchange="CRYPTO_DOT_COM",
            ticker="BTC_USD",
            base_mkt_price=50000.0,
            step_idx=3,
        )
        assert price == 50000.0
        assert is_live is False
