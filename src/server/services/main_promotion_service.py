from __future__ import annotations

import uuid
from typing import Any, Optional

from api.interfaces.promotion import (
    GateDecision,
    PromoteToMainRequest,
    PromotionLifecycleState,
)
from src.core.interfaces.database_manager import DatabaseManager
from src.database.repositories.providers.postgres_experiment_repository import (
    PostgresExperimentRepository,
)
from src.database.repositories.providers.postgres_promotion_repository import (
    PostgresPromotionAuditRepository,
    PostgresPromotionRecordRepository,
    PostgresSimulatedRunRepository,
    PostgresSimulationReportRepository,
)
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.server.services.canonical_config import CanonicalConfigService
from src.server.services.promotion_policy import PromotionPolicy
from src.server.services.promotion_policy_service import PromotionPolicyService
from src.vcs.application.service import VCSService


class MainPromotionService(ApplicationLoggingMixin):
    def __init__(
            self,
            db_manager: DatabaseManager,
            vcs_service: VCSService,
            policy: Optional[PromotionPolicy] = None,
            policy_service: Optional[PromotionPolicyService] = None,
    ) -> None:
        self._db_manager = db_manager
        self._vcs_service = vcs_service
        self._policy = policy or PromotionPolicy()
        self._policy_service = policy_service

    def _get_policy(self) -> PromotionPolicy:
        if self._policy_service is not None:
            return self._policy_service.get_active_policy()
        return self._policy

    @staticmethod
    def _resolve_has_report(req: PromoteToMainRequest) -> bool:
        report_id = (req.report_id or "").strip()
        run_id = (req.run_id or "").strip()
        if bool(report_id) != bool(run_id):
            raise ValueError("report_id and run_id must be provided together.")
        return bool(report_id and run_id)

    def preview_promotion(self, req: PromoteToMainRequest) -> dict[str, Any]:  # pylint: disable=too-many-locals,too-many-branches
        active_policy = self._get_policy()
        exp = self._get_experiment(req.experiment_id)
        candidate, source_commit = self._get_candidate_and_commit(exp, req.candidate_id)

        has_report = self._resolve_has_report(req)
        report: Optional[dict[str, Any]] = None
        gate_b_current: Optional[dict[str, Any]] = None
        if has_report:
            report = self._get_and_validate_report_integrity(
                experiment=exp,
                candidate=candidate,
                source_commit=source_commit,
                report_id=str(req.report_id),
                run_id=str(req.run_id),
            )
            gate_b_eval = self._evaluate_report_against_policy(report, active_policy)
            gate_b_current = gate_b_eval.model_dump(mode="json")

        merge_preview = self._vcs_service.preview_merge(
            source_ref_or_commit=source_commit,
            target_ref=req.target_ref,
        )

        if isinstance(merge_preview, dict):
            can_ff = bool(merge_preview.get("can_fast_forward", False))
            raw_conflicts = merge_preview.get("conflicts", [])
            base_hash = merge_preview.get("merge_base_hash")
            raw_merged_config = merge_preview.get("merged_config")
            merged_config = raw_merged_config if isinstance(raw_merged_config, dict) else None
        else:
            can_ff = bool(merge_preview.can_fast_forward)
            raw_conflicts = merge_preview.conflicts or []
            base_hash = merge_preview.merge_base_hash
            raw_merged_config = merge_preview.merged_config
            merged_config = raw_merged_config if isinstance(raw_merged_config, dict) else None

        if merged_config is None and self._vcs_service:
            try:
                checked_out = self._vcs_service.checkout(source_commit)
                if isinstance(checked_out, dict) and isinstance(checked_out.get("assets"), list):
                    merged_config = checked_out
            except Exception:
                pass
        if merged_config is None or not isinstance(merged_config, dict):
            merged_config = candidate

        conflicts = [
            c if isinstance(c, dict) else vars(c)
            for c in raw_conflicts
        ]
        preview_dict = {
            "can_fast_forward": can_ff,
            "conflicts": conflicts,
            "merge_base_hash": base_hash,
        }

        config_hash_match = True
        if has_report and report is not None:
            config_hash_match = False
            if not conflicts and merged_config is not None:
                with self._db_manager.get_unit_of_work() as uow:
                    run_repo = uow.get_repository(PostgresSimulatedRunRepository)
                    run_data = run_repo.get_run(str(req.run_id))
                actual_effective = CanonicalConfigService.build_effective_config(
                    candidate=merged_config,
                    experiment=exp,
                    execution_spec=run_data.get("execution_spec") if run_data else {},
                    market_data_spec=run_data.get("market_data_spec") if run_data else {},
                )
                actual_hash = CanonicalConfigService.compute_hash(actual_effective)
                config_hash_match = actual_hash == report.get("config_hash")

        gate_c = active_policy.evaluate_gate_c(
            approver=req.approver,
            merge_preview=preview_dict,
            config_hash_match=config_hash_match,
            paper_simulation_attached=has_report,
        )

        hard_errors = [
            c.message for c in gate_c.checks if c.status.value != "PASSED"
        ]
        required_overrides: list[str] = []
        override_messages: list[str] = []

        if not has_report and active_policy.require_paper_simulation:
            required_overrides.append("paper_simulation")
            override_messages.append(
                "Paper simulation is required by policy; override required for direct promotion."
            )
        elif has_report and gate_b_current is not None:
            if gate_b_current.get("decision") != GateDecision.PASS.value:
                required_overrides.append("gate_b")
                failed_b = [
                    c.get("message", "")
                    for c in gate_b_current.get("checks", [])
                    if c.get("status") != "PASSED"
                ]
                override_messages.append(
                    f"Gate B ({gate_b_current.get('decision')}): "
                    + ("; ".join(failed_b) or "Simulation checks did not pass.")
                )

        eligible = len(hard_errors) == 0 and len(required_overrides) == 0
        eligible_with_override = len(hard_errors) == 0 and len(required_overrides) > 0

        return {
            "eligible": eligible,
            "eligible_with_override": eligible_with_override,
            "required_overrides": required_overrides,
            "errors": hard_errors + override_messages,
            "gate_b_current": gate_b_current,
            "gate_c": gate_c.model_dump(mode="json"),
            "policy_snapshot": active_policy.to_config().model_dump(mode="json"),
            "merge_preview": preview_dict,
            "source_commit": source_commit,
            "target_ref": req.target_ref,
            "config_hash": report.get("config_hash") if report else None,
        }

    def promote_to_main(  # pylint: disable=too-many-locals,too-many-branches
            self,
            req: PromoteToMainRequest,
            resolved_config: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        with self._db_manager.get_unit_of_work() as uow:
            promo_repo = uow.get_repository(PostgresPromotionRecordRepository)
            existing = promo_repo.get_by_idempotency_key(req.idempotency_key)
            if existing and existing.get("status") == PromotionLifecycleState.PROMOTED.value:
                self.app_logger.info(
                    "Promotion with idempotency key '%s' already executed (promo_id %s). Returning existing record.",
                    req.idempotency_key,
                    existing["promotion_id"],
                )
                return existing

        exp = self._get_experiment(req.experiment_id)
        candidate, source_commit = self._get_candidate_and_commit(exp, req.candidate_id)
        has_report = self._resolve_has_report(req)
        report: Optional[dict[str, Any]] = None
        if has_report:
            report = self._get_and_validate_report_integrity(
                experiment=exp,
                candidate=candidate,
                source_commit=source_commit,
                report_id=str(req.report_id),
                run_id=str(req.run_id),
            )

        preview_result = self.preview_promotion(req)
        gate_c = preview_result["gate_c"]
        gate_b_current = preview_result.get("gate_b_current")
        required_overrides: list[str] = list(preview_result.get("required_overrides", []))
        policy_snapshot = preview_result.get("policy_snapshot", {})

        checks_by_name = {c["name"]: c for c in gate_c.get("checks", [])}
        approver_check = checks_by_name.get("authorized_approver")
        hash_check = checks_by_name.get("evidence_hash_match")
        conflict_check = checks_by_name.get("merge_conflict_free")

        if approver_check and approver_check.get("status") != "PASSED":
            raise ValueError(f"Promotion blocked: {approver_check.get('message')}")

        if conflict_check and conflict_check.get("status") != "PASSED":
            if not resolved_config:
                raise ValueError(f"Promotion blocked: {conflict_check.get('message')}")

        if resolved_config and has_report and report is not None:
            with self._db_manager.get_unit_of_work() as uow:
                run_repo = uow.get_repository(PostgresSimulatedRunRepository)
                run_data = run_repo.get_run(str(req.run_id))
            resolved_effective = CanonicalConfigService.build_effective_config(
                candidate=resolved_config,
                experiment=exp,
                execution_spec=run_data.get("execution_spec") if run_data else {},
                market_data_spec=run_data.get("market_data_spec") if run_data else {},
            )
            resolved_hash = CanonicalConfigService.compute_hash(resolved_effective)
            if resolved_hash != report.get("config_hash"):
                raise ValueError(
                    f"Resolved configuration hash '{resolved_hash}' does not match "
                    f"simulation report evidence hash '{report.get('config_hash')}'. "
                    "Simulation evidence is required for resolved configuration before promotion."
                )
        elif has_report and hash_check and hash_check.get("status") != "PASSED":
            raise ValueError(f"Promotion blocked: {hash_check.get('message')}")

        requested_bypasses = {
            g.strip().lower() for g in (req.bypass_gates or []) if g and g.strip()
        }
        missing_bypasses = [
            gate for gate in required_overrides if gate not in requested_bypasses
        ]
        if missing_bypasses:
            if "paper_simulation" in missing_bypasses:
                raise ValueError(
                    "Candidate promotion blocked: Paper simulation is required by policy. "
                    "Run a paper simulation or explicitly bypass 'paper_simulation' with an override_reason."
                )
            decision_str = (
                gate_b_current.get("decision")
                if gate_b_current
                else (report.get("decision") if report else "UNKNOWN")
            )
            raise ValueError(
                f"Candidate promotion blocked: Simulation report '{req.report_id}' has decision "
                f"'{decision_str}', must be 'PASS' (or explicitly bypass 'gate_b' with an override_reason)."
            )

        override_reason = (req.override_reason or "").strip()
        applied_overrides = [g for g in required_overrides if g in requested_bypasses]
        if applied_overrides and not override_reason:
            raise ValueError(
                "An override_reason is required when bypassing promotion gates."
            )

        report_line = (
            f"Report: {req.report_id} (run {req.run_id})"
            if has_report
            else "Report: None (Direct promotion)"
        )
        override_line = (
            f"\nBypassed Gates: {', '.join(applied_overrides)}\nOverride Reason: {override_reason}"
            if applied_overrides
            else ""
        )
        merge_message = (
            f"Promote candidate '{candidate.get('name', req.candidate_id)}' "
            f"from experiment '{req.experiment_id}' to {req.target_ref}\n\n"
            f"Approver: {req.approver}\n"
            f"{report_line}\n"
            f"Config Hash: {report.get('config_hash') if report else 'N/A'}\n"
            f"Notes: {req.approval_notes or 'None'}"
            f"{override_line}"
        )

        merge_result = self._vcs_service.merge(
            source_ref_or_commit=source_commit,
            target_ref=req.target_ref,
            author=req.approver,
            message=merge_message,
            resolved_config=resolved_config,
        )

        if isinstance(merge_result, dict):
            merge_commit = merge_result.get("merge_commit_hash")
        else:
            merge_commit = merge_result.merge_commit_hash
        promotion_id = f"promo_{uuid.uuid4().hex[:12]}"

        gate_results_payload: dict[str, Any] = {
            "gate_c": gate_c,
            "gate_b_current": gate_b_current,
            "policy_snapshot": policy_snapshot,
            "bypassed_gates": applied_overrides,
            "override_reason": override_reason or None,
            "merge_commit": merge_commit,
        }

        with self._db_manager.get_unit_of_work() as uow:
            promo_repo = uow.get_repository(PostgresPromotionRecordRepository)
            promo_repo.save_promotion(
                promotion_id=promotion_id,
                idempotency_key=req.idempotency_key,
                experiment_id=req.experiment_id,
                candidate_id=req.candidate_id,
                source_commit=source_commit,
                target_ref=req.target_ref,
                status=PromotionLifecycleState.PROMOTED.value,
                approver=req.approver,
                approval_notes=req.approval_notes,
                gate_results=gate_results_payload,
                merge_commit_hash=merge_commit,
                report_id=req.report_id if has_report else None,
                run_id=req.run_id if has_report else None,
                config_hash=report.get("config_hash") if report else None,
            )

            audit_repo = uow.get_repository(PostgresPromotionAuditRepository)
            if applied_overrides:
                audit_repo.record_event(
                    event_id=f"evt_{uuid.uuid4().hex[:10]}",
                    promotion_id=promotion_id,
                    event_type="PROMOTION_GATE_OVERRIDDEN",
                    from_state=PromotionLifecycleState.REPORT_READY.value
                    if has_report
                    else PromotionLifecycleState.EXPERIMENT.value,
                    to_state=PromotionLifecycleState.PROMOTED.value,
                    actor=req.approver,
                    payload={
                        "experiment_id": req.experiment_id,
                        "candidate_id": req.candidate_id,
                        "bypassed_gates": applied_overrides,
                        "override_reason": override_reason,
                        "policy_snapshot": policy_snapshot,
                    },
                )

            audit_repo.record_event(
                event_id=f"evt_{uuid.uuid4().hex[:10]}",
                promotion_id=promotion_id,
                event_type="PROMOTED_TO_MAIN",
                from_state=PromotionLifecycleState.PROMOTION_ELIGIBLE.value
                if not applied_overrides
                else (
                    PromotionLifecycleState.REPORT_READY.value
                    if has_report
                    else PromotionLifecycleState.EXPERIMENT.value
                ),
                to_state=PromotionLifecycleState.PROMOTED.value,
                actor=req.approver,
                payload={
                    "experiment_id": req.experiment_id,
                    "candidate_id": req.candidate_id,
                    "report_id": req.report_id if has_report else None,
                    "run_id": req.run_id if has_report else None,
                    "config_hash": report.get("config_hash") if report else None,
                    "source_commit": source_commit,
                    "merge_commit": merge_commit,
                    "target_ref": req.target_ref,
                    "bypassed_gates": applied_overrides,
                    "override_reason": override_reason or None,
                    "policy_snapshot": policy_snapshot,
                },
            )

        self.app_logger.info(
            "Successfully promoted candidate %s (experiment %s) to %s at commit %s. "
            "Live trading safeguards remain active.",
            req.candidate_id,
            req.experiment_id,
            req.target_ref,
            merge_commit,
        )

        return {
            "promotion_id": promotion_id,
            "idempotency_key": req.idempotency_key,
            "experiment_id": req.experiment_id,
            "candidate_id": req.candidate_id,
            "report_id": req.report_id if has_report else None,
            "run_id": req.run_id if has_report else None,
            "config_hash": report.get("config_hash") if report else None,
            "status": PromotionLifecycleState.PROMOTED.value,
            "merge_commit_hash": merge_commit,
            "approver": req.approver,
            "bypassed_gates": applied_overrides,
            "override_reason": override_reason or None,
            "live_trading_status": "UNTOUCHED_SAFEGUARDED",
        }

    def list_audit_events(
            self,
            promotion_id: Optional[str] = None,
            limit: int = 50,
            offset: int = 0,
    ) -> list[dict[str, Any]]:
        with self._db_manager.get_unit_of_work() as uow:
            audit_repo = uow.get_repository(PostgresPromotionAuditRepository)
            return audit_repo.list_events(promotion_id=promotion_id, limit=limit, offset=offset)

    def _get_experiment(self, experiment_id: str) -> dict[str, Any]:
        with self._db_manager.get_unit_of_work() as uow:
            exp_repo = uow.get_repository(PostgresExperimentRepository)
            exp = exp_repo.get_experiment(experiment_id)
            if not exp:
                raise ValueError(f"Experiment '{experiment_id}' not found.")
            return exp

    def _get_candidate_and_commit(self, exp: dict[str, Any], candidate_id: str) -> tuple[dict[str, Any], str]:
        candidates = (exp.get("spec") or {}).get("candidates", [])
        candidate = next((c for c in candidates if c.get("candidate_id") == candidate_id), None)
        if not candidate:
            raise ValueError(f"Candidate '{candidate_id}' not found in experiment '{exp.get('experiment_id')}'.")

        source_commit = candidate.get("candidate_commit_hash") or exp.get("base_commit_hash")
        if not source_commit:
            raise ValueError(f"Candidate '{candidate_id}' has no committed source hash.")
        if not CanonicalConfigService.validate_commit_hash(source_commit):
            raise ValueError(
                f"Candidate '{candidate_id}' must reference an immutable commit hash, "
                f"got '{source_commit}'."
            )

        return candidate, source_commit

    def _get_and_validate_report_integrity(
            self,
            experiment: dict[str, Any],
            candidate: dict[str, Any],
            source_commit: str,
            report_id: str,
            run_id: str,
    ) -> dict[str, Any]:
        with self._db_manager.get_unit_of_work() as uow:
            rep_repo = uow.get_repository(PostgresSimulationReportRepository)
            report = rep_repo.get_report(report_id)
            if not report:
                raise ValueError(f"Simulation report '{report_id}' not found.")

            if report.get("run_id") != run_id:
                raise ValueError(
                    f"Report '{report_id}' is associated with run '{report.get('run_id')}', not '{run_id}'."
                )

            run_repo = uow.get_repository(PostgresSimulatedRunRepository)
            run = run_repo.get_run(run_id)
            if not run:
                raise ValueError(f"Simulated run '{run_id}' not found.")

        if run.get("experiment_id") != experiment.get("experiment_id"):
            raise ValueError(
                f"Simulation run belongs to experiment '{run.get('experiment_id')}', "
                f"not '{experiment.get('experiment_id')}'."
            )

        if run.get("candidate_id") != candidate.get("candidate_id"):
            raise ValueError(
                f"Simulation report belongs to candidate '{run.get('candidate_id')}', "
                f"not '{candidate.get('candidate_id')}'."
            )

        if run.get("candidate_commit") != source_commit:
            raise ValueError(
                f"Simulation run commit '{run.get('candidate_commit')}' "
                f"does not match candidate source commit '{source_commit}'."
            )

        candidate_source = candidate
        if self._vcs_service and source_commit:
            try:
                checked_out = self._vcs_service.checkout(source_commit)
                if checked_out and isinstance(checked_out.get("assets"), list):
                    candidate_source = checked_out
            except Exception:
                candidate_source = candidate

        current_effective_config = CanonicalConfigService.build_effective_config(
            candidate=candidate_source,
            experiment=experiment,
            execution_spec=run.get("execution_spec"),
            market_data_spec=run.get("market_data_spec"),
        )
        current_hash = CanonicalConfigService.compute_hash(current_effective_config)
        if report.get("config_hash") != current_hash:
            raise ValueError(
                f"Candidate configuration hash mismatch: report hash '{report.get('config_hash')}' "
                f"!= current configuration hash '{current_hash}'."
            )

        return report

    @staticmethod
    def _evaluate_report_against_policy(
            report: dict[str, Any],
            policy: PromotionPolicy,
    ) -> Any:
        summary = report.get("summary_metrics") or {}
        payload = report.get("report_payload") or {}
        baseline_comp = payload.get("baseline_comparison") or {}
        baseline_metrics: Optional[dict[str, Any]] = None
        if baseline_comp.get("baseline_available") and (
            baseline_comp.get("baseline_net_return_pct") is not None
        ):
            baseline_metrics = {
                "net_return_pct": float(baseline_comp["baseline_net_return_pct"])
            }

        raw_diag = payload.get("operational_diagnostics")
        diagnostics: Optional[dict[str, Any]] = None
        if isinstance(raw_diag, dict):
            diagnostics = {
                **raw_diag,
                "telemetry_available": raw_diag.get("telemetry_available") is True,
            }

        return policy.evaluate_gate_b(
            metrics=summary,
            baseline_metrics=baseline_metrics,
            operational_diagnostics=diagnostics,
            research_report=payload.get("research_report"),
        )
