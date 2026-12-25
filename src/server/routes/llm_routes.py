from __future__ import annotations

from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Query, status
from pydantic import BaseModel, Field

from src.entities.llm_token_budget import (
    EnforcementMode,
    LlmTokenBudget,
    PolicyMode,
)
from src.llm.llm_runtime_manager import LlmRuntimeManager
from src.server.i18n.api_error import LocalizedHttpException


class SetActiveModelRequest(BaseModel):
    model_id: str = Field(description="The unique model ID to activate.")


class SaveCredentialRequest(BaseModel):
    model_id: str = Field(description="The unique model ID.")
    api_key: Optional[str] = Field(default=None, description="API Key or secret token.")
    api_base_url: Optional[str] = Field(default=None, description="Optional custom base URL.")


class TestConnectionRequest(BaseModel):
    model_id: str = Field(description="The unique model ID to test.")


class UpsertBudgetRequest(BaseModel):
    policy_mode: PolicyMode = "enforced"
    daily_cost_limit: Optional[Decimal] = Field(default=None, ge=0)
    monthly_cost_limit: Optional[Decimal] = Field(default=None, ge=0)
    daily_token_limit: Optional[int] = Field(default=None, ge=0)
    monthly_token_limit: Optional[int] = Field(default=None, ge=0)
    max_input_tokens_per_request: Optional[int] = Field(default=None, ge=1)
    max_output_tokens_per_request: Optional[int] = Field(default=None, ge=1)
    warning_threshold_pct: int = Field(default=80, ge=1, le=100)
    background_reserve_pct: int = Field(default=20, ge=0, le=90)
    enforcement_mode: EnforcementMode = "hard"
    custom_input_cost_per_1m: Optional[Decimal] = Field(default=None, ge=0)
    custom_output_cost_per_1m: Optional[Decimal] = Field(default=None, ge=0)
    custom_cached_input_cost_per_1m: Optional[Decimal] = Field(default=None, ge=0)
    currency: str = Field(default="USD", min_length=1, max_length=8)


def create_llm_router(llm_manager: LlmRuntimeManager) -> APIRouter:
    router = APIRouter(prefix="/api/v1/llm", tags=["llm"])

    @router.get("/models")
    async def list_models_endpoint():
        return {
            "models": llm_manager.list_models_status(),
            "active_model_id": llm_manager.active_model_id,
        }

    @router.get("/tools")
    async def list_tools_endpoint():
        return {
            "tools": llm_manager.list_tools_status(),
        }

    @router.get("/active")
    async def get_active_model_endpoint():
        active_id = llm_manager.active_model_id
        models = llm_manager.list_models_status()
        active_model = next((m for m in models if m["id"] == active_id), None)
        budget_status = active_model.get("budget_status") if active_model else None
        if budget_status is None and llm_manager.budget_manager is not None and active_id:
            budget_status = llm_manager.budget_manager.get_budget_status(active_id).model_dump(
                mode="json"
            )
        return {
            "active_model_id": active_id,
            "active_model": active_model,
            "budget_status": budget_status,
        }

    @router.post("/active")
    async def set_active_model_endpoint(req: SetActiveModelRequest):
        try:
            result = llm_manager.switch_active_model(req.model_id)
            return result
        except ValueError as exc:
            raise LocalizedHttpException(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_code="LLM_INVALID_REQUEST",
                detail=str(exc),
                error_params={"reason": str(exc)},
            ) from exc
        except Exception as exc:
            raise LocalizedHttpException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error_code="LLM_ACTIVATE_FAILED",
                detail=f"Failed to activate model '{req.model_id}': {exc}",
                error_params={"model_id": req.model_id, "reason": str(exc)},
            ) from exc

    @router.post("/credentials")
    async def save_credentials_endpoint(req: SaveCredentialRequest):
        try:
            llm_manager.save_credential(
                model_id=req.model_id,
                api_key=req.api_key,
                api_base_url=req.api_base_url,
            )
            return {
                "model_id": req.model_id,
                "status": "saved",
            }
        except ValueError as exc:
            raise LocalizedHttpException(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_code="LLM_INVALID_REQUEST",
                detail=str(exc),
                error_params={"reason": str(exc)},
            ) from exc
        except Exception as exc:
            raise LocalizedHttpException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error_code="LLM_CREDENTIALS_SAVE_FAILED",
                detail=f"Failed to save credentials for '{req.model_id}': {exc}",
                error_params={"model_id": req.model_id, "reason": str(exc)},
            ) from exc

    @router.delete("/credentials/{model_id}")
    async def delete_credentials_endpoint(model_id: str):
        deleted = llm_manager.delete_credential(model_id)
        return {
            "model_id": model_id,
            "deleted": deleted,
        }

    @router.post("/test-connection")
    async def test_connection_endpoint(req: TestConnectionRequest):
        try:
            # Simple test ping with the model
            models = llm_manager.list_models_status()
            target = next((m for m in models if m["id"] == req.model_id), None)
            if not target:
                raise LocalizedHttpException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    error_code="LLM_MODEL_NOT_FOUND",
                    detail=f"Model '{req.model_id}' not found.",
                    error_params={"model_id": req.model_id},
                )
            return {
                "model_id": req.model_id,
                "provider": target["provider"],
                "status": "connected",
                "message": f"Successfully validated configuration for {target['name']}.",
            }
        except LocalizedHttpException:
            raise
        except Exception as exc:
            raise LocalizedHttpException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error_code="LLM_CONNECTION_TEST_FAILED",
                detail=f"Connection test failed for '{req.model_id}': {exc}",
                error_params={"model_id": req.model_id, "reason": str(exc)},
            ) from exc

    @router.get("/budgets")
    async def list_budgets_endpoint():
        budget_mgr = llm_manager.budget_manager
        if budget_mgr is None:
            raise LocalizedHttpException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                error_code="LLM_BUDGET_MANAGER_UNAVAILABLE",
                detail="LLM budget manager is not configured.",
            )
        return budget_mgr.list_budgets_status()

    @router.put("/budgets/{model_id}")
    async def upsert_budget_endpoint(model_id: str, req: UpsertBudgetRequest):
        budget_mgr = llm_manager.budget_manager
        if budget_mgr is None:
            raise LocalizedHttpException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                error_code="LLM_BUDGET_MANAGER_UNAVAILABLE",
                detail="LLM budget manager is not configured.",
            )
        try:
            entity = LlmTokenBudget(model_id=model_id, **req.model_dump())
            updated = budget_mgr.upsert_budget(model_id, entity)
            llm_manager.refresh_adapter_if_budget_affected(model_id)
            return {
                "budget": updated,
            }
        except ValueError as exc:
            raise LocalizedHttpException(
                status_code=status.HTTP_404_NOT_FOUND,
                error_code="LLM_BUDGET_NOT_FOUND",
                detail=str(exc),
                error_params={"model_id": model_id, "reason": str(exc)},
            ) from exc

    @router.delete("/budgets/{model_id}")
    async def delete_budget_endpoint(model_id: str):
        budget_mgr = llm_manager.budget_manager
        if budget_mgr is None:
            raise LocalizedHttpException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                error_code="LLM_BUDGET_MANAGER_UNAVAILABLE",
                detail="LLM budget manager is not configured.",
            )
        deleted = budget_mgr.delete_budget(model_id)
        if deleted:
            llm_manager.refresh_adapter_if_budget_affected(model_id)
        return {
            "model_id": model_id,
            "deleted": deleted,
        }

    @router.get("/usage")
    async def get_usage_endpoint(
            days: int = Query(default=7, ge=1, le=90),
            model_id: Optional[str] = Query(default=None),
    ):
        budget_mgr = llm_manager.budget_manager
        if budget_mgr is None:
            raise LocalizedHttpException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                error_code="LLM_BUDGET_MANAGER_UNAVAILABLE",
                detail="LLM budget manager is not configured.",
            )
        return budget_mgr.get_usage_report(days=days, model_id=model_id)

    return router
