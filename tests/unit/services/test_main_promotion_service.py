from __future__ import annotations

from unittest.mock import MagicMock
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.interfaces.promotion import (
    GateDecision,
    PromoteToMainRequest,
    PromotionLifecycleState,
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
    PostgresPromotionPolicyRepository,
    PostgresSimulatedRunRepository,
    PostgresSimulationReportRepository,
)
from src.database.sqlalchemy_database_manager import SqlAlchemyDatabaseManager
from src.database.tenant_context import TenantContext
from src.server.routes.promotion_routes import create_promotion_router
from src.server.services.canonical_config import CanonicalConfigService
from src.server.services.main_promotion_service import MainPromotionService
from src.server.services.promotion_policy import PromotionPolicy
from src.server.services.promotion_policy_service import PromotionPolicyService


class DummyDbManager:
    def __init__(self, session_factory):
        self._session_factory = session_factory

    def get_unit_of_work(self):
        from src.database.sqlalchemy_unit_of_work import SqlAlchemyUnitOfWork
        return SqlAlchemyUnitOfWork(self._session_factory())


class TestMainPromotionService:
    def setup_method(self):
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
            ],
        )
        self.session_factory = sessionmaker(bind=self.engine)
        self.db_manager = DummyDbManager(self.session_factory)

        self.candidate_config = {
            "candidate_id": "cand_trend",
            "name": "Trend Candidate",
            "strategy_weights": {"TrendBreakout": 1.5},
            "candidate_commit_hash": "a1b2c3d4e5f61234",
        }
        self.effective_config = CanonicalConfigService.build_effective_config(self.candidate_config, {})
        self.config_hash = CanonicalConfigService.compute_hash(self.effective_config)

        # Seed experiment
        with self.db_manager.get_unit_of_work() as uow:
            exp_repo = uow.get_repository(PostgresExperimentRepository)
            exp_repo.save_experiment(
                experiment_id="exp_btc",
                name="BTC Strategy Experiment",
                ticker_symbol="BTC_USD",
                branch_id="exp-branch-01",
                base_commit_hash="a1b2c3d4e5f61234",
                status="DRAFT",
                spec={
                    "candidates": [self.candidate_config]
                },
                run_bindings=[],
            )

            run_repo = uow.get_repository(PostgresSimulatedRunRepository)
            run_repo.save_run(
                run_id="run_pass_01",
                experiment_id="exp_btc",
                candidate_id="cand_trend",
                candidate_commit="a1b2c3d4e5f61234",
                config_hash=self.config_hash,
                status=PromotionLifecycleState.REPORT_READY.value,
                market_data_spec={},
                execution_spec={},
                effective_config=self.effective_config,
            )

            report_repo = uow.get_repository(PostgresSimulationReportRepository)
            report_repo.save_report(
                report_id="rep_pass_01",
                run_id="run_pass_01",
                config_hash=self.config_hash,
                decision=GateDecision.PASS.value,
                summary_metrics={"net_return_pct": 5.0, "executed_trades": 8},
                report_payload={
                    "baseline_comparison": {
                        "baseline_available": True,
                        "baseline_net_return_pct": 2.0,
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
        self.mock_vcs.preview_merge.return_value = mock_preview
        self.mock_vcs.checkout.return_value = {}

        mock_result = MagicMock()
        mock_result.merge_commit_hash = "merge_commit_999"
        self.mock_vcs.merge.return_value = mock_result

        self.service = MainPromotionService(
            db_manager=self.db_manager,
            vcs_service=self.mock_vcs,
            policy=PromotionPolicy(),
        )

    def teardown_method(self):
        self.engine.dispose()

    def test_preview_promotion_success(self):
        req = PromoteToMainRequest(
            idempotency_key="key_001",
            experiment_id="exp_btc",
            candidate_id="cand_trend",
            report_id="rep_pass_01",
            run_id="run_pass_01",
            approver="alice@rio.trade",
        )

        preview = self.service.preview_promotion(req)
        assert preview["eligible"] is True
        assert preview["gate_c"]["decision"] == "PASS"
        assert preview["source_commit"] == "a1b2c3d4e5f61234"

    def test_promote_to_main_executes_merge_and_records_audit(self):
        req = PromoteToMainRequest(
            idempotency_key="key_002",
            experiment_id="exp_btc",
            candidate_id="cand_trend",
            report_id="rep_pass_01",
            run_id="run_pass_01",
            approver="alice@rio.trade",
            approval_notes="Reviewed paper trading report.",
        )

        result = self.service.promote_to_main(req)
        assert result["status"] == "PROMOTED"
        assert result["merge_commit_hash"] == "merge_commit_999"
        assert result["live_trading_status"] == "UNTOUCHED_SAFEGUARDED"

        self.mock_vcs.merge.assert_called_once()

    def test_promote_to_main_is_idempotent(self):
        req = PromoteToMainRequest(
            idempotency_key="key_idempotent_01",
            experiment_id="exp_btc",
            candidate_id="cand_trend",
            report_id="rep_pass_01",
            run_id="run_pass_01",
            approver="alice@rio.trade",
        )

        first_res = self.service.promote_to_main(req)
        assert first_res["status"] == "PROMOTED"
        call_count_before = self.mock_vcs.merge.call_count

        # Second invocation with same idempotency key must not call VCS merge again
        second_res = self.service.promote_to_main(req)
        assert second_res["promotion_id"] == first_res["promotion_id"]
        assert self.mock_vcs.merge.call_count == call_count_before

    def test_promote_to_main_blocked_if_no_passing_simulation(self):
        req = PromoteToMainRequest(
            idempotency_key="key_003",
            experiment_id="exp_btc",
            candidate_id="cand_nonexistent",
            report_id="rep_missing",
            run_id="run_missing",
            approver="alice@rio.trade",
        )

        with pytest.raises(ValueError, match="not found"):
            self.service.promote_to_main(req)

    def test_promotion_audit_endpoint_returns_recorded_events(self):
        req = PromoteToMainRequest(
            idempotency_key="key_audit_01",
            experiment_id="exp_btc",
            candidate_id="cand_trend",
            report_id="rep_pass_01",
            run_id="run_pass_01",
            approver="alice@rio.trade",
        )
        promoted = self.service.promote_to_main(req)

        app = FastAPI()
        app.state.main_promotion_service = self.service
        app.include_router(create_promotion_router())
        client = TestClient(app)

        res = client.get(
            "/api/v1/promotions/audit",
            params={"promotion_id": promoted["promotion_id"]},
        )

        assert res.json()[0]["event_type"] == "PROMOTED_TO_MAIN"

    def test_partial_report_identifiers_rejected(self):
        req = PromoteToMainRequest(
            idempotency_key="key_partial_01",
            experiment_id="exp_btc",
            candidate_id="cand_trend",
            report_id="rep_pass_01",
            run_id=None,
            approver="alice@rio.trade",
        )
        with pytest.raises(ValueError, match="provided together"):
            self.service.preview_promotion(req)

    def test_missing_baseline_and_telemetry_is_inconclusive_not_fabricated(self):
        report = {
            "decision": GateDecision.PASS.value,
            "summary_metrics": {"net_return_pct": 5.0, "executed_trades": 8},
            "report_payload": {"operational_diagnostics": {"runtime_errors_count": 0}},
        }
        gate_b = self.service._evaluate_report_against_policy(report, PromotionPolicy())
        assert gate_b.decision == GateDecision.INCONCLUSIVE

    def test_promotion_policy_repository_isolates_tenants_on_default_id(self):
        PromotionPolicyDao.__table__.create(self.engine, checkfirst=True)
        base_policy = PromotionPolicy().to_config().model_dump(mode="json")
        with TenantContext.scope("tenant-a"):
            with self.db_manager.get_unit_of_work() as uow:
                repo = uow.get_repository(PostgresPromotionPolicyRepository)
                repo.save_policy({**base_policy, "policy_id": "default", "min_trades": 11})

        with TenantContext.scope("tenant-b"):
            with self.db_manager.get_unit_of_work() as uow:
                repo = uow.get_repository(PostgresPromotionPolicyRepository)
                repo.save_policy({**base_policy, "policy_id": "default", "min_trades": 22})
                loaded_b = repo.get_policy("default")
                all_b = [(row.user_id, row.min_trades) for row in repo.get_all()]

        with TenantContext.scope("tenant-a"):
            with self.db_manager.get_unit_of_work() as uow:
                repo = uow.get_repository(PostgresPromotionPolicyRepository)
                loaded_a = repo.get_policy("default")
                all_a = [(row.user_id, row.min_trades) for row in repo.get_all()]

        assert loaded_a is not None and loaded_a["min_trades"] == 11
        assert loaded_b is not None and loaded_b["min_trades"] == 22
        assert all_a == [("tenant-a", 11)]
        assert all_b == [("tenant-b", 22)]

    def test_evaluate_report_preserves_runtime_errors_when_telemetry_unavailable(self):
        policy = PromotionPolicy(
            require_baseline_comparison=False,
            require_telemetry=False,
            max_runtime_errors=0,
        )
        report = {
            "decision": GateDecision.FAIL.value,
            "summary_metrics": {
                "net_return_pct": 5.0,
                "max_drawdown_pct": 2.0,
                "executed_trades": 8,
            },
            "report_payload": {
                "operational_diagnostics": {
                    "telemetry_available": False,
                    "runtime_errors_count": 3,
                }
            },
        }

        gate_b = self.service._evaluate_report_against_policy(report, policy)
        assert gate_b.decision == GateDecision.FAIL
        runtime_check = next(c for c in gate_b.checks if c.name == "runtime_stability")
        assert runtime_check.status.value == "FAILED"
        assert runtime_check.value == 3

    @pytest.mark.parametrize("bad_ref", ["HEAD", "refs/heads/feature"])
    def test_preview_and_promote_reject_non_commit_refs(self, bad_ref: str):
        with self.db_manager.get_unit_of_work() as uow:
            exp_repo = uow.get_repository(PostgresExperimentRepository)
            exp_repo.save_experiment(
                experiment_id="exp_bad_ref",
                name="Unpinned Ref Experiment",
                ticker_symbol="BTC_USD",
                branch_id="exp-branch-bad",
                base_commit_hash=bad_ref,
                status="DRAFT",
                spec={
                    "candidates": [
                        {
                            "candidate_id": "cand_bad",
                            "name": "Bad Ref Candidate",
                            "strategy_weights": {"TrendBreakout": 1.0},
                            "candidate_commit_hash": bad_ref,
                        }
                    ]
                },
                run_bindings=[],
            )

        direct_req = PromoteToMainRequest(
            idempotency_key=f"key_bad_{bad_ref}",
            experiment_id="exp_bad_ref",
            candidate_id="cand_bad",
            approver="alice@rio.trade",
            bypass_gates=["paper_simulation"],
            override_reason="emergency direct promotion",
        )
        with pytest.raises(ValueError, match="immutable commit hash"):
            self.service.preview_promotion(direct_req)
        with pytest.raises(ValueError, match="immutable commit hash"):
            self.service.promote_to_main(direct_req)
        self.mock_vcs.merge.assert_not_called()

    def test_promotion_policy_service_updates_and_resets_atomically_across_tenants(self):
        PromotionPolicyDao.__table__.create(self.engine, checkfirst=True)
        uow_calls = 0
        original_get_uow = self.db_manager.get_unit_of_work

        def _counting_uow():
            nonlocal uow_calls
            uow_calls += 1
            return original_get_uow()

        self.db_manager.get_unit_of_work = _counting_uow
        policy_service = PromotionPolicyService(db_manager=self.db_manager)

        with TenantContext.scope("tenant-alpha"):
            updated_first = policy_service.update_policy(
                UpdatePromotionPolicyRequest(min_trades=12, actor="alice")
            )
            assert uow_calls == 1
            updated_second = policy_service.update_policy(
                UpdatePromotionPolicyRequest(max_drawdown_pct=20.0, actor="bob")
            )
            assert uow_calls == 2
            assert updated_first.min_trades == 12
            assert updated_second.min_trades == 12
            assert updated_second.max_drawdown_pct == 20.0

        with TenantContext.scope("tenant-beta"):
            policy_service.update_policy(
                UpdatePromotionPolicyRequest(min_trades=33, actor="carol")
            )
            assert uow_calls == 3
            reset_beta = policy_service.reset_policy(actor="carol")
            assert uow_calls == 4
            assert reset_beta.min_trades == 5

        with TenantContext.scope("tenant-alpha"):
            loaded_alpha = policy_service.get_policy_config()
            assert loaded_alpha.min_trades == 12
            assert loaded_alpha.max_drawdown_pct == 20.0

        with TenantContext.scope("tenant-beta"):
            loaded_beta = policy_service.get_policy_config()
            assert loaded_beta.min_trades == 5

    def test_postgres_policy_repository_uses_for_update_on_postgresql(self):
        session = MagicMock()
        bind = MagicMock()
        bind.dialect.name = "postgresql"
        session.get_bind.return_value = bind
        query = session.query.return_value
        filtered = query.filter.return_value
        locked = filtered.with_for_update.return_value
        locked.first.return_value = None

        repo = PostgresPromotionPolicyRepository(database_session=session)
        assert repo.get_policy("default", for_update=True) is None
        filtered.with_for_update.assert_called_once_with()

        default_data = PromotionPolicy().to_config().model_dump(mode="python")
        repo.ensure_policy_row(default_data)
        session.execute.assert_called_once()
        session.flush.assert_called_once()
