from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from api.interfaces.research import CapitalCapacityReport, StrategyResearchReport
from src.research.capacity.capital_sensitivity_service import CapitalSensitivityService
from src.server.services.research_report_service import ResearchReportService


class CapitalCapacityRequest(BaseModel):
    capital_tiers: list[float] = Field(
        default_factory=lambda: list(CapitalSensitivityService.DEFAULT_CAPITAL_TIERS)
    )
    avg_bar_notional_volume: Optional[float] = Field(default=None, gt=0)
    avg_volatility: Optional[float] = Field(default=None, gt=0)


def create_research_router() -> APIRouter:
    router = APIRouter(tags=["research"])

    @router.get("/api/v1/research/report/{ticker_symbol}", response_model=StrategyResearchReport)
    async def get_research_report_endpoint(
        ticker_symbol: str,
        request: Request,
        experiment_id: Optional[str] = None,
        commit_hash: Optional[str] = None,
        candidate_id: Optional[str] = None,
    ):
        service: ResearchReportService = request.app.state.research_report_service
        return await asyncio.to_thread(
            service.build_report,
            ticker_symbol=ticker_symbol,
            experiment_id=experiment_id,
            commit_hash=commit_hash,
            candidate_id=candidate_id,
        )

    @router.post("/api/v1/research/capacity/{ticker_symbol}", response_model=CapitalCapacityReport)
    async def evaluate_capacity_endpoint(
        ticker_symbol: str,
        payload: CapitalCapacityRequest,
        request: Request,
    ):
        service: ResearchReportService = request.app.state.research_report_service
        return await asyncio.to_thread(
            service.evaluate_capacity,
            ticker_symbol=ticker_symbol,
            capital_tiers=payload.capital_tiers,
            avg_bar_notional_volume=payload.avg_bar_notional_volume,
            avg_volatility=payload.avg_volatility,
        )

    return router
