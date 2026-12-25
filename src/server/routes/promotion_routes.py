from __future__ import annotations

import asyncio
from typing import Any, Callable, Optional

from fastapi import APIRouter, Request, status

from api.interfaces.promotion import (
    CreateSimulatedRunRequest,
    PromoteToMainRequest,
    UpdatePromotionPolicyRequest,
)
from src.server.i18n.api_error import LocalizedHttpException
from src.server.services.main_promotion_service import MainPromotionService
from src.server.services.promotion_policy_service import PromotionPolicyService
from src.server.services.simulation_orchestrator import SimulationOrchestrator
from src.server.services.simulation_report_service import SimulationReportService


async def _run_action(error_prefix: str, func: Callable[..., Any], *args: Any) -> Any:
    try:
        return await asyncio.to_thread(func, *args)
    except ValueError as exc:
        raise LocalizedHttpException(
            status_code=status.HTTP_400_BAD_REQUEST,
            error_code="PROMOTION_INVALID_REQUEST",
            detail=str(exc),
            error_params={"reason": str(exc)},
        ) from exc
    except Exception as exc:
        raise LocalizedHttpException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            error_code="PROMOTION_ACTION_FAILED",
            detail=f"{error_prefix}: {exc}",
            error_params={"prefix": error_prefix, "reason": str(exc)},
        ) from exc


def create_promotion_router() -> APIRouter:
    router = APIRouter(tags=["promotions"])

    @router.post("/api/v1/simulations", status_code=status.HTTP_201_CREATED)
    async def create_simulation_endpoint(req_body: CreateSimulatedRunRequest, request: Request):
        orch: SimulationOrchestrator = request.app.state.simulation_orchestrator
        return await _run_action("Failed to initiate simulated run", orch.start_simulated_run, req_body)

    @router.get("/api/v1/simulations")
    async def list_simulations_endpoint(
            request: Request,
            experiment_id: Optional[str] = None,
            candidate_id: Optional[str] = None,
            status_filter: Optional[str] = None,
            limit: int = 50,
            offset: int = 0,
    ):
        orch: SimulationOrchestrator = request.app.state.simulation_orchestrator
        return await asyncio.to_thread(
            orch.list_simulated_runs,
            experiment_id=experiment_id,
            candidate_id=candidate_id,
            status=status_filter,
            limit=limit,
            offset=offset,
        )

    @router.get("/api/v1/simulations/{run_id}")
    async def get_simulation_endpoint(run_id: str, request: Request):
        orch: SimulationOrchestrator = request.app.state.simulation_orchestrator
        run = await asyncio.to_thread(orch.get_simulated_run, run_id)
        if not run:
            raise LocalizedHttpException(
                status_code=status.HTTP_404_NOT_FOUND,
                error_code="SIMULATED_RUN_NOT_FOUND",
                detail=f"Simulated run '{run_id}' not found.",
                error_params={"run_id": run_id},
            )
        return run

    @router.post("/api/v1/simulations/{run_id}/cancel")
    async def cancel_simulation_endpoint(run_id: str, request: Request):
        orch: SimulationOrchestrator = request.app.state.simulation_orchestrator
        return await _run_action("Failed to cancel simulation", orch.cancel_simulated_run, run_id)

    @router.post("/api/v1/simulations/{run_id}/conclude")
    async def conclude_simulation_endpoint(run_id: str, request: Request):
        orch: SimulationOrchestrator = request.app.state.simulation_orchestrator
        return await _run_action("Failed to conclude simulation", orch.conclude_simulated_run, run_id)

    @router.get("/api/v1/simulations/{run_id}/report")
    async def get_simulation_report_endpoint(run_id: str, request: Request):
        rep_srv: SimulationReportService = request.app.state.simulation_report_service
        report = await asyncio.to_thread(rep_srv.get_report_by_run, run_id)
        if not report:
            raise LocalizedHttpException(
                status_code=status.HTTP_404_NOT_FOUND,
                error_code="SIMULATED_REPORT_NOT_FOUND",
                detail=f"Report for simulated run '{run_id}' is not ready or not found.",
                error_params={"run_id": run_id},
            )
        return report

    @router.post("/api/v1/promotions/preview-main")
    async def preview_promotion_endpoint(req_body: PromoteToMainRequest, request: Request):
        promo_srv: MainPromotionService = request.app.state.main_promotion_service
        return await _run_action("Failed to preview promotion", promo_srv.preview_promotion, req_body)

    @router.post("/api/v1/promotions/approve-to-main")
    async def approve_promotion_endpoint(req_body: PromoteToMainRequest, request: Request):
        promo_srv: MainPromotionService = request.app.state.main_promotion_service
        return await _run_action("Failed to promote to main", promo_srv.promote_to_main, req_body)

    @router.get("/api/v1/promotions/policy")
    async def get_promotion_policy_endpoint(request: Request):
        policy_srv: PromotionPolicyService = request.app.state.promotion_policy_service
        return await _run_action(
            "Failed to load promotion policy",
            lambda: policy_srv.get_policy_config().model_dump(mode="json"),
        )

    @router.put("/api/v1/promotions/policy")
    async def update_promotion_policy_endpoint(
            req_body: UpdatePromotionPolicyRequest,
            request: Request,
    ):
        policy_srv: PromotionPolicyService = request.app.state.promotion_policy_service
        return await _run_action(
            "Failed to update promotion policy",
            lambda: policy_srv.update_policy(req_body).model_dump(mode="json"),
        )

    @router.post("/api/v1/promotions/policy/reset")
    async def reset_promotion_policy_endpoint(request: Request, actor: str = "operator"):
        policy_srv: PromotionPolicyService = request.app.state.promotion_policy_service
        return await _run_action(
            "Failed to reset promotion policy",
            lambda: policy_srv.reset_policy(actor=actor).model_dump(mode="json"),
        )

    @router.get("/api/v1/promotions/audit")
    async def list_promotion_audit_endpoint(
            request: Request,
            promotion_id: Optional[str] = None,
            limit: int = 50,
            offset: int = 0,
    ):
        promo_srv: MainPromotionService = request.app.state.main_promotion_service
        return await asyncio.to_thread(
            promo_srv.list_audit_events,
            promotion_id=promotion_id,
            limit=limit,
            offset=offset,
        )

    return router
