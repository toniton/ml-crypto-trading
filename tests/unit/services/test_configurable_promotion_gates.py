from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.interfaces.promotion import (
    CreateSimulatedRunRequest,
    GateCheckStatus,
    GateDecision,
    PromoteToMainRequest,
    PromotionLifecycleState,
    SimulatedRunMarketDataSpec,
    UpdatePromotionPolicyRequest,
)
from src.database.dao.experiment_dao import ExperimentDao
from src.database.dao.promotion_audit_event_dao import PromotionAuditEventDao
from src.database.dao.promotion_policy_dao import PromotionPolicyDao
from src.database.dao.promotion_record_dao import PromotionRecordDao
from src.database.dao.simulated_run_dao import SimulatedRunDao
from src.database.dao.simulation_report_dao import SimulationReportDao
from src.database.repositories.providers.postgres_experiment_repository import (
    PostgresExperimentRepository,
)
from src.database.repositories.providers.postgres_promotion_repository import (
    PostgresPromotionAuditRepository,
    PostgresPromotionRecordRepository,
    PostgresSimulatedRunRepository,
    PostgresSimulationReportRepository,
)
from src.database.sqlalchemy_database_manager import SqlAlchemyDatabaseManager
from src.database.sqlalchemy_unit_of_work import SqlAlchemyUnitOfWork
from src.server.routes.promotion_routes import create_promotion_router
from src.server.services.canonical_config import CanonicalConfigService
from src.server.services.main_promotion_service import MainPromotionService
from src.server.services.promotion_policy import PromotionPolicy
from src.server.services.promotion_policy_service import PromotionPolicyService
from src.server.services.simulation_orchestrator import SimulationOrchestrator
from src.server.services.simulation_report_service import SimulationReportService


class InMemoryDbManager:
    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    def get_unit_of_work(self) -> SqlAlchemyUnitOfWork:
        return SqlAlchemyUnitOfWork(self._session_factory())


class TestConfigurablePromotionGates:  # pylint: disable=attribute-defined-outside-init
    def setup_method(self) -> None:
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SqlAlchemyDatabaseManager.BaseTableModel.metadata.create_all(
            self.engine,
            tables=[
                ExperimentDao.__table__,
                SimulatedRunDao.__table__,
                SimulationReportDao.__table__,
                PromotionRecordDao.__table__,
                PromotionAuditEventDao.__table__,
                PromotionPolicyDao.__table__,
            ],
        )
        self.session_factory = sessionmaker(bind=self.engine)
        self.db_manager = InMemoryDbManager(self.session_factory)
        self.policy_service = PromotionPolicyService(db_manager=self.db_manager)

        self.candidate_config: dict[str, Any] = {
            "candidate_id": "cand_fast",
            "name": "Fast Candidate",
            "strategy_weights": {"TrendBreakout": 1.0},
            "candidate_commit_hash": "a1b2c3d4e5f6a1b2c3d4e5f6",
        }
        self.effective_config = CanonicalConfigService.build_effective_config(
            self.candidate_config, {}
        )
        self.config_hash = CanonicalConfigService.compute_hash(self.effective_config)

        with self.db_manager.get_unit_of_work() as uow:
            exp_repo = uow.get_repository(PostgresExperimentRepository)
            exp_repo.save_experiment(
                experiment_id="exp_fast",
                name="Fast Experiment",
                ticker_symbol="BTC_USD",
                branch_id="exp-fast-01",
                base_commit_hash="a1b2c3d4e5f6a1b2c3d4e5f6",
                status="COMPLETED",
                spec={"candidates": [self.candidate_config]},
                run_bindings=[],
            )

            run_repo = uow.get_repository(PostgresSimulatedRunRepository)
            run_repo.save_run(
                run_id="run_short_01",
                experiment_id="exp_fast",
                candidate_id="cand_fast",
                candidate_commit="a1b2c3d4e5f6a1b2c3d4e5f6",
                config_hash=self.config_hash,
                status=PromotionLifecycleState.REPORT_READY.value,
                market_data_spec={"duration_minutes": 15},
                execution_spec={},
                effective_config=self.effective_config,
            )

            report_repo = uow.get_repository(PostgresSimulationReportRepository)
            report_repo.save_report(
                report_id="rep_short_01",
                run_id="run_short_01",
                config_hash=self.config_hash,
                decision=GateDecision.INCONCLUSIVE.value,
                summary_metrics={
                    "net_return_pct": 2.5,
                    "max_drawdown_pct": 3.0,
                    "executed_trades": 2,
                    "win_rate_pct": 100.0,
                    "profit_factor": 2.0,
                    "baseline_return_diff_pct": 1.0,
                    "runtime_errors_count": 0,
                },
                report_payload={
                    "baseline_comparison": {
                        "baseline_available": True,
                        "baseline_net_return_pct": 1.5,
                        "return_delta_pct": 1.0,
                    },
                    "operational_diagnostics": {
                        "telemetry_available": True,
                        "runtime_errors_count": 0,
                    },
                },
            )

        self.mock_vcs = MagicMock()
        mock_preview = MagicMock()
        mock_preview.can_fast_forward = True
        mock_preview.conflicts = []
        mock_preview.merge_base_hash = "base_123"
        mock_preview.merged_config = None
        self.mock_vcs.preview_merge.return_value = mock_preview
        self.mock_vcs.checkout.return_value = {}
        mock_merge = MagicMock()
        mock_merge.merge_commit_hash = "merge_commit_fast"
        self.mock_vcs.merge.return_value = mock_merge

        self.promo_service = MainPromotionService(
            db_manager=self.db_manager,
            vcs_service=self.mock_vcs,
            policy_service=self.policy_service,
        )

    def test_policy_configurable_gate_b_toggles(self) -> None:
        policy = PromotionPolicy(
            min_trades=0,
            max_drawdown_pct=25.0,
            require_baseline_comparison=False,
            require_telemetry=False,
            max_runtime_errors=2,
        )
        result = policy.evaluate_gate_b(
            metrics={
                "executed_trades": 0,
                "max_drawdown_pct": 20.0,
                "net_return_pct": -1.0,
            },
            baseline_metrics=None,
            operational_diagnostics={"runtime_errors_count": 2},
        )
        assert result.decision == GateDecision.PASS
        assert all(c.status == GateCheckStatus.PASSED for c in result.checks)

    def test_policy_service_update_and_reset_records_audit(self) -> None:
        default_cfg = self.policy_service.get_policy_config()
        assert default_cfg.min_trades == 5
        assert default_cfg.default_simulation_duration_minutes == 1440

        updated = self.policy_service.update_policy(
            UpdatePromotionPolicyRequest(
                min_trades=1,
                default_simulation_duration_minutes=15,
                require_paper_simulation=False,
                actor="toni",
            )
        )
        assert updated.min_trades == 1
        assert updated.default_simulation_duration_minutes == 15
        assert updated.require_paper_simulation is False
        assert updated.updated_by == "toni"

        reset = self.policy_service.reset_policy(actor="toni")
        assert reset.min_trades == 5
        assert reset.default_simulation_duration_minutes == 1440
        assert reset.require_paper_simulation is True

        with self.db_manager.get_unit_of_work() as uow:
            audit_repo = uow.get_repository(PostgresPromotionAuditRepository)
            events = audit_repo.list_events()
        event_types = {e["event_type"] for e in events}
        assert "PROMOTION_POLICY_UPDATED" in event_types
        assert "PROMOTION_POLICY_RESET" in event_types

    def test_relaxing_policy_unblocks_existing_inconclusive_report(self) -> None:
        req = PromoteToMainRequest(
            idempotency_key="promo_relax_1",
            experiment_id="exp_fast",
            candidate_id="cand_fast",
            report_id="rep_short_01",
            run_id="run_short_01",
            approver="toni@rio.trade",
        )
        before = self.promo_service.preview_promotion(req)
        assert before["eligible"] is False
        assert before["eligible_with_override"] is True
        assert before["required_overrides"] == ["gate_b"]

        self.policy_service.update_policy(
            UpdatePromotionPolicyRequest(min_trades=2, actor="toni")
        )
        after = self.promo_service.preview_promotion(req)
        assert after["eligible"] is True
        assert not after["required_overrides"]

        promoted = self.promo_service.promote_to_main(req)
        assert promoted["status"] == PromotionLifecycleState.PROMOTED.value
        assert promoted["bypassed_gates"] == []

    def test_override_gate_b_requires_reason_and_audits(self) -> None:
        req_no_reason = PromoteToMainRequest(
            idempotency_key="promo_override_no_reason",
            experiment_id="exp_fast",
            candidate_id="cand_fast",
            report_id="rep_short_01",
            run_id="run_short_01",
            approver="toni@rio.trade",
            bypass_gates=["gate_b"],
        )
        with pytest.raises(ValueError, match="override_reason"):
            self.promo_service.promote_to_main(req_no_reason)

        req_with_reason = PromoteToMainRequest(
            idempotency_key="promo_override_ok",
            experiment_id="exp_fast",
            candidate_id="cand_fast",
            report_id="rep_short_01",
            run_id="run_short_01",
            approver="toni@rio.trade",
            bypass_gates=["gate_b"],
            override_reason="Short 15m verification run looks healthy.",
        )
        result = self.promo_service.promote_to_main(req_with_reason)
        assert result["status"] == PromotionLifecycleState.PROMOTED.value
        assert result["bypassed_gates"] == ["gate_b"]
        assert result["override_reason"] == "Short 15m verification run looks healthy."

        with self.db_manager.get_unit_of_work() as uow:
            promo_repo = uow.get_repository(PostgresPromotionRecordRepository)
            rec = promo_repo.get_promotion(result["promotion_id"])
            audit_repo = uow.get_repository(PostgresPromotionAuditRepository)
            events = audit_repo.list_events(promotion_id=result["promotion_id"])

        assert rec is not None
        assert rec["gate_results"]["bypassed_gates"] == ["gate_b"]
        assert rec["gate_results"]["override_reason"] == "Short 15m verification run looks healthy."
        assert any(e["event_type"] == "PROMOTION_GATE_OVERRIDDEN" for e in events)

    def test_direct_promotion_without_paper_simulation(self) -> None:
        req = PromoteToMainRequest(
            idempotency_key="promo_direct_1",
            experiment_id="exp_fast",
            candidate_id="cand_fast",
            approver="toni@rio.trade",
        )
        preview = self.promo_service.preview_promotion(req)
        assert preview["eligible"] is False
        assert preview["eligible_with_override"] is True
        assert preview["required_overrides"] == ["paper_simulation"]

        with pytest.raises(ValueError, match="Paper simulation is required"):
            self.promo_service.promote_to_main(req)

        req_override = PromoteToMainRequest(
            idempotency_key="promo_direct_override",
            experiment_id="exp_fast",
            candidate_id="cand_fast",
            approver="toni@rio.trade",
            bypass_gates=["paper_simulation"],
            override_reason="Urgent parameter update verified offline.",
        )
        promoted = self.promo_service.promote_to_main(req_override)
        assert promoted["status"] == PromotionLifecycleState.PROMOTED.value
        assert promoted["report_id"] is None
        assert promoted["bypassed_gates"] == ["paper_simulation"]

        self.policy_service.update_policy(
            UpdatePromotionPolicyRequest(require_paper_simulation=False, actor="toni")
        )
        req_policy_open = PromoteToMainRequest(
            idempotency_key="promo_direct_policy_open",
            experiment_id="exp_fast",
            candidate_id="cand_fast",
            approver="toni@rio.trade",
        )
        promoted_open = self.promo_service.promote_to_main(req_policy_open)
        assert promoted_open["status"] == PromotionLifecycleState.PROMOTED.value
        assert promoted_open["bypassed_gates"] == []

    def test_hard_invariants_cannot_be_bypassed(self) -> None:
        conflict_preview = MagicMock()
        conflict_preview.can_fast_forward = False
        conflict_preview.conflicts = [{"path": "assets.BTC_USD.risk"}]
        conflict_preview.merge_base_hash = "base_123"
        conflict_preview.merged_config = None
        self.mock_vcs.preview_merge.return_value = conflict_preview

        req = PromoteToMainRequest(
            idempotency_key="promo_conflict_bypass",
            experiment_id="exp_fast",
            candidate_id="cand_fast",
            approver="toni@rio.trade",
            bypass_gates=["paper_simulation", "gate_b", "merge_conflict_free"],
            override_reason="Trying to bypass conflict",
        )
        preview = self.promo_service.preview_promotion(req)
        assert preview["eligible"] is False
        assert preview["eligible_with_override"] is False

        with pytest.raises(ValueError, match="conflict"):
            self.promo_service.promote_to_main(req)

    def test_orchestrator_minute_duration_and_gate_a_bypass(self) -> None:
        report_service = SimulationReportService(
            db_manager=self.db_manager,
            policy_service=self.policy_service,
        )
        orch = SimulationOrchestrator(
            db_manager=self.db_manager,
            report_service=report_service,
            vcs_service=self.mock_vcs,
            policy_service=self.policy_service,
        )
        orch._run_simulation_worker = MagicMock()  # type: ignore[method-assign]  # pylint: disable=protected-access

        req_blocked = CreateSimulatedRunRequest(
            experiment_id="exp_fast",
            candidate_id="cand_fast",
            market_data=SimulatedRunMarketDataSpec(
                ticker_symbol="BTC_USD",
                duration_minutes=15,
            ),
        )
        with pytest.raises(ValueError, match="Gate A failed"):
            orch.start_simulated_run(req_blocked)

        req_bypass = CreateSimulatedRunRequest(
            experiment_id="exp_fast",
            candidate_id="cand_fast",
            market_data=SimulatedRunMarketDataSpec(
                ticker_symbol="BTC_USD",
                duration_minutes=15,
            ),
            bypass_gate_a=True,
            override_reason="Quick live-tick smoke test",
        )
        started = orch.start_simulated_run(req_bypass)
        saved_run = orch.get_simulated_run(started["run_id"])
        assert saved_run is not None
        assert saved_run["market_data_spec"]["duration_minutes"] == 15

        with self.db_manager.get_unit_of_work() as uow:
            audit_repo = uow.get_repository(PostgresPromotionAuditRepository)
            events = audit_repo.list_events()
        assert any(
            e["event_type"] == "SIMULATION_QUEUED"
            and e["payload"].get("gate_a_overridden") is True
            and e["payload"].get("override_reason") == "Quick live-tick smoke test"
            and "prior_backtest_exists" in (e["payload"].get("bypassed_checks") or [])
            for e in events
        )

    def test_policy_routes_get_put_reset(self) -> None:
        app = FastAPI()
        app.state.promotion_policy_service = self.policy_service
        app.state.main_promotion_service = self.promo_service
        app.include_router(create_promotion_router())
        client = TestClient(app)

        res_get = client.get("/api/v1/promotions/policy")
        assert res_get.status_code == 200
        assert res_get.json()["min_trades"] == 5

        res_put = client.put(
            "/api/v1/promotions/policy",
            json={
                "min_trades": 1,
                "default_simulation_duration_minutes": 30,
                "require_prior_backtest": False,
                "actor": "toni",
            },
        )
        assert res_put.status_code == 200
        body = res_put.json()
        assert body["min_trades"] == 1
        assert body["default_simulation_duration_minutes"] == 30
        assert body["require_prior_backtest"] is False

        res_reset = client.post("/api/v1/promotions/policy/reset?actor=toni")
        assert res_reset.status_code == 200
        assert res_reset.json()["min_trades"] == 5
        assert res_reset.json()["default_simulation_duration_minutes"] == 1440
