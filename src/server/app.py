import asyncio
from contextlib import asynccontextmanager
import json
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import AsyncGenerator, List, Literal, Optional

from fastapi import FastAPI, File, HTTPException, Query, Request, UploadFile, WebSocket, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from api.interfaces.backtest_run_spec import BacktestRunSpec
from src.configuration.trading_config import TradingConfig
from src.vcs.domain.diff import ConfigurationProposal
from src.agent import AgentGateway, ProposalDecision
from src.agent.automation import ExperimentCompletionAgentHandler
from src.agent.cache.cached_proposal_store import CachedProposalStore
from src.agent.events import AIEvent
from src.core.hooks import (
    HookCatalog,
    HookContext,
    HookExecutionMode,
    HookManager,
    HookStage,
)
from src.core.interfaces.conversation_store import (
    ConversationMessage,
    ConversationStore,
    ReservedSessionDeletionError,
)
from src.core.interfaces.event_bus import EventBus
from src.core.interfaces.llm_adapter import ChatTurn
from src.core.interfaces.proposal_store import ProposalStore
from src.core.interfaces.database_manager import DatabaseManager
from src.database.repositories.mappers.backtest_db_vs_entity_mapper import BacktestDBVSEntityMapper
from src.database.repositories.providers.postgres_backtest_repository import PostgresBacktestRepository
from src.events.agent_events import (
    AgentApprovalResolvedEvent,
    AgentExperimentRunRequestedEvent,
)
from src.events.message_event_bus import CallbackSubscription
from src.llm.llm_call_context import LlmCallContext
from src.llm.llm_token_budget_manager import TokenBudgetExceededError
from src.logging.factory import LoggingFactory
from src.metrics.api.metric_routes import create_metric_router
from src.retention.manager import RetentionManager
from src.server.routes.retention_routes import create_retention_router
from src.metrics.collectors.order_lifecycle_collector import OrderLifecycleCollector
from src.metrics.collectors.request_metrics_collector import (
    RequestMetricsCollector,
    RequestMetricsMiddleware,
)
from src.metrics.collectors.runtime_metrics_collector import RuntimeMetricsCollector
from src.metrics.services.metric_service import MetricService
from src.server.log_websocket import LogWebSocketHandler
from src.server.response_reconstructor import ResponseReconstructor
from api.interfaces.timeframe import Timeframe
from src.exchange.clients.alpaca.alpaca_rest_service import AlpacaRestService
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.server.services.asset_performance_service import (
    AssetPerformanceService,
    AssetsSummaryResponse,
)
from src.server.services.backtest_application_service import BacktestApplicationService
from src.server.services.backtest_service import BacktestService
from src.server.services.walk_forward_application_service import WalkForwardApplicationService
from src.server.routes.walk_forward_routes import create_walk_forward_router
from src.server.services.experiment_application_service import ExperimentApplicationService
from src.server.routes.experiment_routes import create_experiment_router
from src.server.services.configuration_service import ConfigurationService
from src.server.services.conversation_service import ConversationService
from src.server.services.dataset_service import DatasetService, DatasetValidationError
from src.server.services.order_by_day_service import OrderByDayService
from src.server.services.order_heatmap_service import OrderHeatmapService
from src.server.services.order_latency_service import OrderLatencyService
from src.server.services.order_week_service import OrderWeekService
from src.server.agent_event_projector import AgentEventProjector
from src.server.timeline_projector import TimelineProjector
from src.llm.llm_runtime_manager import LlmRuntimeManager
from src.server.agent_websocket import AgentWebSocketHandler
from src.server.i18n import (
    ApiErrorFormatter,
    CalendarBoundaryResolver,
    LocaleContext,
    LocaleResolver,
    LocalizedHttpException,
)
from src.core.interfaces.trading_engine_proxy import TradingEngineProxy
from src.server.routes.agent_action_routes import create_agent_action_router
from src.server.routes.decision_routes import create_decision_router
from src.server.routes.engine_routes import create_engine_router
from src.server.routes.exchange_routes import create_exchange_router
from src.server.routes.expression_routes import create_expression_router
from src.server.routes.health_routes import create_health_router
from src.server.routes.llm_routes import create_llm_router
from src.exchange.managers.exchange_credential_manager import ExchangeCredentialManager
from src.server.routes.reconciliation_routes import create_reconciliation_router
from src.server.routes.runtime_debug_routes import create_runtime_debug_router
from src.server.routes.timeline_routes import create_timeline_router
from src.server.routes.evidence_proposal_routes import create_evidence_proposal_router
from src.server.routes.promotion_routes import create_promotion_router
from src.server.routes.research_routes import create_research_router
from src.server.routes.drift_routes import create_drift_router
from src.server.routes.scorecard_routes import create_scorecard_router
from src.server.services.drift_application_service import DriftApplicationService
from src.server.services.strategy_scorecard_service import StrategyScorecardService
from src.server.services.evidence_proposal_application_service import (
    EvidenceProposalApplicationService,
)
from src.server.services.main_promotion_service import MainPromotionService
from src.server.services.promotion_policy import PromotionPolicy
from src.server.services.promotion_policy_service import PromotionPolicyService
from src.server.services.research_report_service import ResearchReportService
from src.server.services.simulation_orchestrator import SimulationOrchestrator
from src.server.services.simulation_report_service import SimulationReportService
from src.simulation.live_market_data_provider import LiveSimulationMarketDataProvider
from src.agent.runtime_debug.service import RuntimeDebugService
from src.vcs.application.service import VCSService
from src.vcs.domain.exceptions import InvalidReferenceError, VcsError


class CreateBranchRequest(BaseModel):
    name: str = Field(description="Name of the backtest branch")
    description: Optional[str] = Field(default="", description="Branch description")
    source_commit_hash: Optional[str] = Field(default=None, description="Source commit hash to fork from")
    author: Optional[str] = Field(default="user", description="Author")


class UpdateAssetConfigRequest(BaseModel):
    asset: dict = Field(description="Asset configuration object")
    author: Optional[str] = Field(default="user", description="Author")
    message: Optional[str] = Field(default=None, description="Commit message")


class MergeBranchRequest(BaseModel):
    commit_hash: Optional[str] = Field(default=None, description="Commit hash to merge")
    target_ref: Optional[str] = Field(default="refs/heads/main", description="Target branch ref")
    author: Optional[str] = Field(default="user", description="Author")
    message: Optional[str] = Field(default=None, description="Merge commit message")
    expected_target_head: Optional[str] = Field(default=None, description="Expected target HEAD for optimistic locking")
    resolved_config: Optional[dict] = Field(
        default=None,
        description="Resolved config if conflicts were manually resolved",
    )


class ChatRequest(BaseModel):
    prompt: Optional[str] = Field(default=None, description="Prompt query")
    query: Optional[str] = Field(default=None, description="Alternative prompt query")
    session_id: Optional[str] = Field(
        default=None,
        description="Optional session ID. If omitted or not found, a new session is created.",
    )
    locale: Optional[str] = Field(
        default=None,
        description="Optional BCP-47 locale for assistant replies.",
    )

    def get_prompt_text(self) -> str:
        raw: Optional[str] = self.prompt or self.query
        if not isinstance(raw, str) or not raw.strip():
            raise LocalizedHttpException(
                status_code=status.HTTP_400_BAD_REQUEST,
                error_code="CHAT_PROMPT_REQUIRED",
                detail="Either 'prompt' or 'query' must be provided.",
            )
        return raw.strip()


class AppendMessageRequest(BaseModel):
    message_id: Optional[str] = Field(default=None, description="Optional message ID.")
    role: Literal["user", "assistant"] = Field(default="assistant", description="Message role.")
    content: str = Field(default="", description="Message content.")
    payload: Optional[dict] = Field(default=None, description="Structured block payload.")


class ProposalDecisionRequest(BaseModel):
    action: ProposalDecision = Field(description="Decision to take on the pending proposal.")
    experiment_id: Optional[str] = Field(
        default=None,
        description="Optional existing experiment ID to repoint to the newly forked branch and re-run.",
    )


class ConfigCommitRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    assets: list[dict] = Field(default_factory=list, description="List of asset configurations.")
    dynamic_quantity: Optional[str] = Field(default=None, description="Dynamic quantity expression.")
    portfolio: Optional[dict] = Field(default=None, description="Global portfolio configuration.")
    health: Optional[dict] = Field(default=None, description="Health configuration.")
    message: Optional[str] = Field(default="Update bot configuration", description="Commit message.")
    author: Optional[str] = Field(default="user", description="Author of the commit.")


class ChatApp:
    @staticmethod
    def create(
            trading_proxy: TradingEngineProxy,
            agent: AgentGateway,
            event_bus: EventBus,
            db_manager: DatabaseManager,
            vcs: VCSService,
            llm_manager: LlmRuntimeManager,
            retention_manager: RetentionManager,
            runtime_debug_service: Optional[RuntimeDebugService] = None,
            exchange_credential_manager: Optional[ExchangeCredentialManager] = None,
            metric_service: Optional[MetricService] = None,
    ) -> FastAPI:
        conversation_service = ConversationService(db_manager)
        configuration_service = ConfigurationService(db_manager)
        dataset_service = DatasetService()
        hook_manager = HookManager()
        resolved_exchange_credential_manager = (
            exchange_credential_manager
            or ExchangeCredentialManager(db_manager=db_manager)
        )

        backtest_service = BacktestApplicationService(
            db_manager=db_manager,
            vcs_service=vcs,
            market_data_store=trading_proxy.get_market_data_store(),
            dataset_service=dataset_service,
            credential_manager=resolved_exchange_credential_manager,
        )
        walk_forward_service = WalkForwardApplicationService(
            db_manager=db_manager,
            vcs_service=vcs,
            market_data_store=trading_proxy.get_market_data_store(),
            dataset_service=dataset_service,
            credential_manager=resolved_exchange_credential_manager,
        )

        metric_service = metric_service or MetricService(db_manager)
        request_collector = RequestMetricsCollector(metric_service)
        runtime_collector = RuntimeMetricsCollector(metric_service)
        order_lifecycle_collector = OrderLifecycleCollector(metric_service, db_manager)

        @asynccontextmanager
        async def lifespan(_app_instance: FastAPI):
            try:
                await runtime_collector.start_monitoring()
            except RuntimeError:
                pass
            await asyncio.to_thread(conversation_service.ensure_reserved_agent_session)
            await asyncio.to_thread(walk_forward_service.recover_on_startup)
            await asyncio.to_thread(backtest_service.recover_on_startup)
            if hasattr(_app_instance.state, "simulation_orchestrator"):
                await asyncio.to_thread(_app_instance.state.simulation_orchestrator.recover_interrupted_runs)
            yield
            runtime_collector.stop_monitoring()
            simulation_market_data_provider.close()
            timeline_projector.close()
            hook_manager.close(wait=False)

        app = FastAPI(title="ml-stocks-trading API", version="1.0.0", lifespan=lifespan)
        app.state.db_manager = db_manager
        app.state.agent = agent
        app.state.vcs = vcs
        app.state.trading_proxy = trading_proxy
        app.state.conversation_service = conversation_service
        app.state.configuration_service = configuration_service
        app.state.llm_manager = llm_manager
        app.state.exchange_credential_manager = resolved_exchange_credential_manager
        app.state.proposal_store = CachedProposalStore(conversations=conversation_service)
        app.state.runtime_collector = runtime_collector
        app.state.order_lifecycle_collector = order_lifecycle_collector
        app.state.retention_manager = retention_manager

        app.add_middleware(
            CORSMiddleware,
            allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

        @app.exception_handler(LocalizedHttpException)
        async def localized_http_exception_handler(
            _request: Request, exc: LocalizedHttpException
        ):
            return ApiErrorFormatter.format_localized(exc)

        @app.exception_handler(HTTPException)
        async def http_exception_handler(_request: Request, exc: HTTPException):
            return ApiErrorFormatter.format_http(exc)

        @app.middleware("http")
        async def locale_context_middleware(request: Request, call_next):
            resolved = LocaleResolver.resolve(
                accept_language=request.headers.get("accept-language")
            )
            request.state.locale = resolved
            with LocaleContext.scope(resolved):
                response = await call_next(request)
            response.headers["Content-Language"] = resolved
            return response

        runtime_debug_service = runtime_debug_service or RuntimeDebugService(
            database_manager=db_manager,
            vcs=vcs,
            llm=llm_manager.proxy_adapter,
            event_bus=event_bus,
        )
        app.state.runtime_debug_service = runtime_debug_service

        agent_event_projector = AgentEventProjector(
            event_bus=event_bus,
            conversation_store=conversation_service,
        )
        agent_event_projector.subscribe()
        app.state.agent_event_projector = agent_event_projector

        timeline_projector = TimelineProjector(
            event_bus=event_bus,
            db_manager=db_manager,
        )
        timeline_projector.subscribe()
        app.state.timeline_projector = timeline_projector

        app.add_middleware(RequestMetricsMiddleware, collector=request_collector)
        app.include_router(create_metric_router(metric_service))
        app.include_router(create_retention_router(retention_manager))
        app.include_router(create_runtime_debug_router(runtime_debug_service))
        app.include_router(create_llm_router(llm_manager))
        app.include_router(create_exchange_router(resolved_exchange_credential_manager))
        app.include_router(
            create_agent_action_router(
                event_bus=event_bus,
                projector=agent_event_projector,
                compare_backtest=trading_proxy.compare_backtest_drift,
            )
        )
        app.include_router(create_timeline_router(timeline_projector))
        app.include_router(create_expression_router())
        app.include_router(create_engine_router(trading_proxy))
        app.include_router(create_reconciliation_router(trading_proxy))
        app.include_router(create_health_router(trading_proxy))
        app.include_router(create_decision_router(db_manager))

        agent_ws_handler = AgentWebSocketHandler(event_bus)

        @app.websocket("/api/v1/agent/ws")
        async def agent_websocket(websocket: WebSocket) -> None:
            await agent_ws_handler.handle(websocket)

        @app.get("/api/v1/runtime")
        async def runtime_health_endpoint():
            collector: Optional[RuntimeMetricsCollector] = app.state.runtime_collector
            if not collector:
                raise LocalizedHttpException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    error_code="RUNTIME_COLLECTOR_UNAVAILABLE",
                    detail="Runtime collector is not initialized.",
                )
            snapshot = collector.collect_and_record()
            if isinstance(snapshot, dict) and "server_timezone" not in snapshot:
                return {
                    **snapshot,
                    "server_timezone": CalendarBoundaryResolver.server_timezone_name(),
                }
            return snapshot

        @app.get("/api/v1/orders/lifecycle")
        async def order_lifecycle_endpoint():
            collector: Optional[OrderLifecycleCollector] = app.state.order_lifecycle_collector
            if not collector:
                raise LocalizedHttpException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    error_code="ORDER_LIFECYCLE_COLLECTOR_UNAVAILABLE",
                    detail="Order lifecycle collector is not initialized.",
                )
            return collector.collect_and_record()

        log_handler = LogWebSocketHandler(event_bus)

        @app.websocket("/api/v1/logs/ws")
        async def log_websocket(websocket: WebSocket) -> None:
            await log_handler.handle(websocket)

        heatmap_service = OrderHeatmapService(db_manager)

        @app.get("/api/v1/heatmap/orders/{year}/{month}")
        async def order_heatmap_endpoint(
            year: int,
            month: int,
            tz: Optional[str] = Query(default=None),
        ):
            if month < 1 or month > 12:
                raise LocalizedHttpException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    error_code="INVALID_MONTH",
                    detail="month must be between 1 and 12.",
                    error_params={"month": month},
                )
            return heatmap_service.daily_counts(year, month, tz=tz)

        order_by_day_service = OrderByDayService(db_manager)
        order_week_service = OrderWeekService(db_manager)
        order_latency_service = OrderLatencyService(db_manager)
        asset_performance_service = AssetPerformanceService(db_manager, trading_proxy=trading_proxy)

        @app.get("/api/v1/orders/latency/{year}/{month}")
        async def order_latency_endpoint(year: int, month: int):
            if month < 1 or month > 12:
                raise LocalizedHttpException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    error_code="INVALID_MONTH",
                    detail="month must be between 1 and 12.",
                    error_params={"month": month},
                )
            return order_latency_service.for_month(year, month)

        @app.get("/api/v1/orders/week/{year}/{month}/{day}")
        async def order_week_endpoint(
            year: int,
            month: int,
            day: int,
            tz: Optional[str] = Query(default=None),
            week_start: int = Query(
                default=CalendarBoundaryResolver.DEFAULT_WEEK_START, ge=0, le=6
            ),
        ):
            ChatApp._validate_date(year, month, day)
            return order_week_service.for_week(
                year, month, day, tz=tz, week_start=week_start
            )

        @app.get("/api/v1/orders/{year}/{month}/{day}")
        async def order_by_day_endpoint(
            year: int,
            month: int,
            day: int,
            tz: Optional[str] = Query(default=None),
        ):
            ChatApp._validate_date(year, month, day)
            return order_by_day_service.for_date(year, month, day, tz=tz)

        @app.get("/api/v1/performance/assets/summary", response_model=AssetsSummaryResponse)
        async def assets_summary_endpoint(
                req: Request,
                period: Literal["24h", "7d", "30d", "all"] = Query(default="7d"),
        ):
            now = datetime.now(timezone.utc)
            if period == "24h":
                start_dt = now - timedelta(days=1)
            elif period == "7d":
                start_dt = now - timedelta(days=7)
            elif period == "30d":
                start_dt = now - timedelta(days=30)
            else:
                start_dt = datetime(2020, 1, 1, tzinfo=timezone.utc)

            raw_assets: Optional[list[dict]] = None
            try:
                cfg_svc: ConfigurationService = req.app.state.configuration_service
                cfg_data = await asyncio.to_thread(cfg_svc.get_config)
                if isinstance(cfg_data, dict) and isinstance(cfg_data.get("assets"), list):
                    raw_assets = cfg_data["assets"]
            except Exception:  # pylint: disable=broad-except
                raw_assets = None

            return await asyncio.to_thread(
                asset_performance_service.calculate_assets_summary,
                configured_assets=raw_assets,
                period=period,
                start=start_dt,
                end=now,
            )

        @app.get("/api/v1/performance/assets/{ticker_symbol}")
        async def asset_performance_endpoint(
                ticker_symbol: str,
                start: Optional[str] = None,
                end: Optional[str] = None,
        ):
            now = datetime.now(timezone.utc)
            try:
                start_dt = datetime.fromisoformat(start) if start else now - timedelta(days=30)
                end_dt = datetime.fromisoformat(end) if end else now
            except ValueError as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    error_code="INVALID_DATE_FORMAT",
                    detail=f"Invalid date format: {exc}",
                    error_params={"reason": str(exc)},
                ) from exc

            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=timezone.utc)
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=timezone.utc)

            if start_dt > end_dt:
                raise LocalizedHttpException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    error_code="INVALID_DATE_RANGE",
                    detail="'start' date must be before or equal to 'end' date.",
                )

            return await asyncio.to_thread(
                asset_performance_service.calculate_performance,
                ticker_symbol=ticker_symbol,
                start=start_dt,
                end=end_dt,
            )

        @app.get("/api/v1/performance/attribution/{ticker_symbol}")
        async def performance_attribution_endpoint(
                ticker_symbol: str,
                start: Optional[str] = None,
                end: Optional[str] = None,
        ):
            now = datetime.now(timezone.utc)
            try:
                start_dt = datetime.fromisoformat(start) if start else now - timedelta(days=30)
                end_dt = datetime.fromisoformat(end) if end else now
            except ValueError as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    error_code="INVALID_DATE_FORMAT",
                    detail=f"Invalid date format: {exc}",
                    error_params={"reason": str(exc)},
                ) from exc

            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=timezone.utc)
            if end_dt.tzinfo is None:
                end_dt = end_dt.replace(tzinfo=timezone.utc)

            if start_dt > end_dt:
                raise LocalizedHttpException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    error_code="INVALID_DATE_RANGE",
                    detail="'start' date must be before or equal to 'end' date.",
                )

            perf = await asyncio.to_thread(
                asset_performance_service.calculate_performance,
                ticker_symbol=ticker_symbol,
                start=start_dt,
                end=end_dt,
            )
            return {
                "ticker_symbol": ticker_symbol,
                "period": perf.period,
                "strategy_attribution": perf.strategy_attribution,
                "commit_attribution": perf.commit_attribution,
            }

        app.state.dataset_service = dataset_service
        app.state.backtest_service = backtest_service
        app.state.walk_forward_service = walk_forward_service
        app.include_router(create_walk_forward_router())

        backtest_branch_service = BacktestService(db_manager)
        app.state.backtest_branch_service = backtest_branch_service

        experiment_service = ExperimentApplicationService(
            db_manager=db_manager,
            vcs_service=vcs,
            backtest_service=backtest_branch_service,
            backtest_app_service=backtest_service,
            walk_forward_app_service=walk_forward_service,
            hook_manager=hook_manager,
        )
        app.state.hook_manager = hook_manager
        app.state.experiment_service = experiment_service
        app.include_router(create_experiment_router())

        if event_bus is not None:
            def _handle_experiment_run_requested(event) -> None:
                if not isinstance(event, AgentExperimentRunRequestedEvent):
                    return
                try:
                    created_exp = experiment_service.create_and_start_from_suggestion(
                        suggestion=event.experiment_config or {},
                        triggered_by={
                            "source": "agent_anomaly_approval",
                            "approval_id": event.approval_id,
                            "author": event.author,
                        },
                    )
                    experiment_id = (
                        created_exp.get("experiment_id") or created_exp.get("id")
                    )
                    branch_id = created_exp.get("branch_id")
                    resolved = AgentApprovalResolvedEvent(
                        approval_id=event.approval_id,
                        decision="approve",
                        approval_payload={
                            "approval_id": event.approval_id,
                            "action_type": "RUN_EXPERIMENT",
                            "title": event.title,
                            "asset": event.asset,
                            "experiment_id": experiment_id,
                            "branch_id": branch_id,
                            "conversation_id": event.conversation_id,
                            "status": "APPROVED",
                        },
                    )
                    resolved.set_causality(
                        correlation_id=(
                            str(event.correlation_id) if event.correlation_id else None
                        ),
                        causation_id=event.approval_id,
                        actor_type="USER",
                        source="experiment_application_service",
                    )
                    event_bus.publish(resolved)
                except Exception as exc:  # pylint: disable=broad-except
                    event_bus.publish(
                        AgentApprovalResolvedEvent(
                            approval_id=event.approval_id,
                            decision="error",
                            error_code="EXPERIMENT_LAUNCH_FAILED",
                            error_message=str(exc),
                            approval_payload={
                                "approval_id": event.approval_id,
                                "action_type": "RUN_EXPERIMENT",
                                "title": event.title,
                                "conversation_id": event.conversation_id,
                                "error_code": "EXPERIMENT_LAUNCH_FAILED",
                                "error_message": str(exc),
                            },
                        )
                    )

            experiment_run_subscription = CallbackSubscription(
                _handle_experiment_run_requested
            )
            for exp_event_type in (
                AgentExperimentRunRequestedEvent.EVENT_TYPE,
                "AgentExperimentRunRequestedEvent",
            ):
                event_bus.subscribe(
                    exp_event_type,
                    experiment_run_subscription,
                )

        evidence_proposal_service = EvidenceProposalApplicationService(
            db_manager=db_manager,
            vcs_service=vcs,
            proposal_store=app.state.proposal_store,
        )
        app.state.evidence_proposal_service = evidence_proposal_service
        app.include_router(create_evidence_proposal_router())

        promotion_policy = PromotionPolicy()
        promotion_policy_service = PromotionPolicyService(db_manager=db_manager)
        simulation_report_service = SimulationReportService(
            db_manager=db_manager,
            policy=promotion_policy,
            policy_service=promotion_policy_service,
        )
        simulation_market_data_provider = LiveSimulationMarketDataProvider(
            event_bus=event_bus,
        )
        simulation_market_data_provider.subscribe()
        app.state.simulation_market_data_provider = simulation_market_data_provider
        simulation_orchestrator = SimulationOrchestrator(
            db_manager=db_manager,
            report_service=simulation_report_service,
            vcs_service=vcs,
            policy=promotion_policy,
            market_data_provider=simulation_market_data_provider,
            policy_service=promotion_policy_service,
        )
        main_promotion_service = MainPromotionService(
            db_manager=db_manager,
            vcs_service=vcs,
            policy=promotion_policy,
            policy_service=promotion_policy_service,
        )
        app.state.promotion_policy = promotion_policy
        app.state.promotion_policy_service = promotion_policy_service
        app.state.simulation_report_service = simulation_report_service
        app.state.simulation_orchestrator = simulation_orchestrator
        app.state.main_promotion_service = main_promotion_service
        app.include_router(create_promotion_router())

        def _detect_live_drift(symbol: str, commit_hash: Optional[str] = None):
            report = trading_proxy.detect_live_drift(symbol, commit_hash=commit_hash)
            if report is None:
                raise RuntimeError("Live-vs-backtest drift detection is unavailable on this engine instance.")
            return report

        research_report_service = ResearchReportService(
            db_manager=db_manager,
            drift_detect_fn=_detect_live_drift,
            vcs_service=vcs,
        )
        app.state.research_report_service = research_report_service
        app.include_router(create_research_router())

        drift_service = DriftApplicationService(
            detect_fn=_detect_live_drift,
            vcs_service=vcs,
            asset_performance_service=asset_performance_service,
        )
        scorecard_service = StrategyScorecardService(
            db_manager=db_manager,
            vcs_service=vcs,
            walk_forward_service=walk_forward_service,
            simulation_orchestrator=simulation_orchestrator,
            simulation_report_service=simulation_report_service,
            experiment_service=experiment_service,
            asset_performance_service=asset_performance_service,
            drift_service=drift_service,
            configuration_service=configuration_service,
        )
        app.state.drift_service = drift_service
        app.state.scorecard_service = scorecard_service
        app.include_router(create_drift_router())
        app.include_router(create_scorecard_router())

        def _on_experiment_completed_hook(context: HookContext) -> None:
            symbol = context.payload.get("ticker_symbol")
            commit_hash = context.payload.get("base_commit_hash")
            if not symbol:
                return
            drift_service.run_drift_check(str(symbol), commit_hash=commit_hash)
            scorecard_service.save_snapshot(
                symbol=str(symbol),
                trigger="drift_run",
                commit_hash=commit_hash,
            )

        hook_manager.register(
            HookCatalog.EXPERIMENT_RUN,
            _on_experiment_completed_hook,
            stages=(HookStage.COMPLETED,),
            priority=50,
            mode=HookExecutionMode.ASYNC,
            name="post_experiment_drift_and_scorecard",
        )

        if event_bus is not None:
            experiment_completion_handler = ExperimentCompletionAgentHandler(
                event_bus=event_bus,
            )
            experiment_completion_handler.register(hook_manager, priority=100)
            app.state.experiment_completion_handler = experiment_completion_handler

        @app.get("/api/v1/backtests/branches")
        async def list_backtest_branches_endpoint():
            return await asyncio.to_thread(backtest_branch_service.list_branches)

        @app.post("/api/v1/backtests/branches")
        async def create_backtest_branch_endpoint(payload: CreateBranchRequest):
            try:
                return await asyncio.to_thread(
                    backtest_branch_service.create_branch,
                    name=payload.name,
                    description=payload.description,
                    source_commit_hash=payload.source_commit_hash,
                    author=payload.author or "user",
                )
            except Exception as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    error_code="BACKTEST_BRANCH_CREATE_FAILED",
                    detail=f"Failed to create backtest branch: {exc}",
                    error_params={"reason": str(exc)},
                ) from exc

        @app.get("/api/v1/backtests/branches/{branch_id}")
        async def get_backtest_branch_endpoint(branch_id: str):
            try:
                return await asyncio.to_thread(backtest_branch_service.get_branch, branch_id=branch_id)
            except InvalidReferenceError as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    error_code="BACKTEST_BRANCH_NOT_FOUND",
                    detail=f"Backtest branch '{branch_id}' not found.",
                    error_params={"branch_id": branch_id},
                ) from exc

        @app.delete("/api/v1/backtests/branches/{branch_id}")
        async def delete_backtest_branch_endpoint(branch_id: str):
            try:
                deleted = await asyncio.to_thread(backtest_branch_service.delete_branch, branch_id=branch_id)
                return {"branch_id": branch_id, "deleted": deleted}
            except Exception as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    error_code="BACKTEST_BRANCH_DELETE_FAILED",
                    detail=str(exc),
                    error_params={"branch_id": branch_id, "reason": str(exc)},
                ) from exc

        @app.get("/api/v1/backtests/branches/{branch_id}/configuration")
        async def get_branch_configuration_endpoint(branch_id: str, commit_hash: Optional[str] = None):
            try:
                return await asyncio.to_thread(
                    backtest_branch_service.get_configuration,
                    branch_id=branch_id,
                    commit_hash=commit_hash,
                )
            except Exception as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    error_code="CONFIG_LOAD_FAILED",
                    detail=f"Failed to load configuration: {exc}",
                    error_params={"reason": str(exc)},
                ) from exc

        @app.put("/api/v1/backtests/branches/{branch_id}/configuration/assets/{asset_symbol}")
        async def update_branch_asset_configuration_endpoint(
            branch_id: str,
            asset_symbol: str,
            payload: UpdateAssetConfigRequest,
        ):
            try:
                return await asyncio.to_thread(
                    backtest_branch_service.update_asset_configuration,
                    branch_id=branch_id,
                    asset_symbol=asset_symbol,
                    asset_data=payload.asset,
                    author=payload.author or "user",
                    message=payload.message,
                )
            except Exception as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    error_code="CONFIG_VALIDATION_FAILED",
                    detail=f"Configuration validation failed: {exc}",
                    error_params={"reason": str(exc)},
                ) from exc

        @app.post("/api/v1/backtests/branches/{branch_id}/merge-preview")
        async def preview_branch_merge_endpoint(
            branch_id: str,
            payload: Optional[MergeBranchRequest] = None,
        ):
            commit_hash = payload.commit_hash if payload else None
            target_ref = (payload.target_ref if payload and payload.target_ref else "refs/heads/main")
            try:
                preview = await asyncio.to_thread(
                    backtest_branch_service.preview_merge,
                    branch_id=branch_id,
                    commit_hash=commit_hash,
                    target_ref=target_ref,
                )
                return preview.model_dump()
            except Exception as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    error_code="VCS_MERGE_PREVIEW_FAILED",
                    detail=f"Failed to preview merge: {exc}",
                    error_params={"reason": str(exc)},
                ) from exc

        @app.post("/api/v1/backtests/branches/{branch_id}/merge")
        async def execute_branch_merge_endpoint(
            branch_id: str,
            payload: MergeBranchRequest,
        ):
            try:
                result = await asyncio.to_thread(
                    backtest_branch_service.execute_merge,
                    branch_id=branch_id,
                    commit_hash=payload.commit_hash,
                    target_ref=payload.target_ref or "refs/heads/main",
                    author=payload.author or "user",
                    message=payload.message,
                    expected_target_head=payload.expected_target_head,
                    resolved_config=payload.resolved_config,
                )
                return result.model_dump()
            except VcsError as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_409_CONFLICT,
                    error_code="VCS_MERGE_CONFLICT",
                    detail=str(exc),
                    error_params={"reason": str(exc)},
                ) from exc
            except Exception as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    error_code="VCS_MERGE_FAILED",
                    detail=f"Merge execution failed: {exc}",
                    error_params={"reason": str(exc)},
                ) from exc

        @app.get("/api/v1/backtests")
        async def list_backtests_endpoint(limit: int = 50):
            with db_manager.get_unit_of_work() as uow:
                repo = uow.get_repository(PostgresBacktestRepository)
                sessions = repo.list_sessions(limit=limit)
                results = []
                for s in sessions:
                    res = repo.get_result(s.id)
                    metrics = repo.get_result_metrics(s.id)
                    results.append({
                        "session_id": s.id,
                        "ticker_symbol": s.ticker_symbol,
                        "status": s.status.value,
                        "initial_balance": str(s.request.initial_balance) if s.request else None,
                        "final_equity": str(res.final_equity) if res else None,
                        "created_at": s.created_at.isoformat() if s.created_at else None,
                        "started_at": s.started_at.isoformat() if s.started_at else None,
                        "completed_at": s.completed_at.isoformat() if s.completed_at else None,
                        "metrics": metrics,
                    })
                return results

        @app.post("/api/v1/backtests")
        async def start_backtest_endpoint(spec: BacktestRunSpec, req: Request):
            srv: BacktestApplicationService = req.app.state.backtest_service
            try:
                session = srv.start_backtest_run(spec)
                return {
                    "session_id": session.id,
                    "ticker_symbol": session.ticker_symbol,
                    "status": session.status.value,
                    "created_at": session.created_at.isoformat() if session.created_at else None,
                    "started_at": session.started_at.isoformat() if session.started_at else None,
                }
            except ValueError as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    error_code="BACKTEST_INVALID_REQUEST",
                    detail=str(exc),
                    error_params={"reason": str(exc)},
                ) from exc
            except Exception as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    error_code="BACKTEST_START_FAILED",
                    detail=str(exc),
                    error_params={"reason": str(exc)},
                ) from exc

        @app.get("/api/v1/backtests/datasets")
        async def list_datasets_endpoint(req: Request):
            ds_srv: DatasetService = req.app.state.dataset_service
            datasets = await asyncio.to_thread(ds_srv.list_datasets)
            return [d.to_dict() for d in datasets]

        @app.post("/api/v1/backtests/datasets")
        async def upload_dataset_endpoint(
                file: UploadFile = File(...),
                req: Request = None,
        ):
            ds_srv: DatasetService = req.app.state.dataset_service
            content = await file.read()
            try:
                metadata = await asyncio.to_thread(
                    ds_srv.validate_and_save_csv,
                    filename=file.filename or "dataset.csv",
                    content=content,
                )
                return metadata.to_dict()
            except DatasetValidationError as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    error_code="DATASET_VALIDATION_FAILED",
                    detail=str(exc),
                    error_params={"reason": str(exc)},
                ) from exc
            except Exception as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    error_code="DATASET_PROCESS_FAILED",
                    detail=f"Failed to process CSV dataset: {exc}",
                    error_params={"reason": str(exc)},
                ) from exc

        @app.post("/api/v1/backtests/datasets/import/alpaca")
        async def import_alpaca_dataset_endpoint(payload: dict, req: Request):
            ds_srv: DatasetService = req.app.state.dataset_service
            ticker_symbol = str(payload.get("ticker_symbol") or "").strip().upper()
            if not ticker_symbol:
                raise LocalizedHttpException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    error_code="DATASET_PROCESS_FAILED",
                    detail="ticker_symbol is required.",
                    error_params={"reason": "ticker_symbol is required."},
                )
            raw_tf = str(payload.get("timeframe") or "HOUR1").strip().upper()
            try:
                timeframe = Timeframe(raw_tf)
            except ValueError as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    error_code="DATASET_PROCESS_FAILED",
                    detail=f"Unsupported timeframe '{raw_tf}'.",
                    error_params={"reason": f"Unsupported timeframe '{raw_tf}'."},
                ) from exc

            def _parse_optional_epoch(raw_value: Optional[str]) -> Optional[float]:
                if not raw_value:
                    return None
                cleaned = str(raw_value).strip()
                if cleaned.endswith("Z"):
                    cleaned = cleaned[:-1] + "+00:00"
                return datetime.fromisoformat(cleaned).timestamp()

            try:
                start_epoch = _parse_optional_epoch(payload.get("start_time"))
                end_epoch = _parse_optional_epoch(payload.get("end_time"))
                alpaca_service = AlpacaRestService(
                    credential_manager=req.app.state.exchange_credential_manager,
                )
                candles = await asyncio.to_thread(
                    lambda: alpaca_service.execute(
                        alpaca_service.builder().candles(
                            ticker_symbol=ticker_symbol,
                            timeframe=timeframe,
                            start_time=start_epoch,
                            end_time=end_epoch,
                        )
                    )
                )
                filename = f"alpaca_{ticker_symbol}_{timeframe.value}.csv"
                metadata = await asyncio.to_thread(
                    ds_srv.save_candles_as_csv,
                    filename=filename,
                    candles=candles,
                    exchange=ExchangeProvidersEnum.ALPACA.value,
                )
                return metadata.to_dict()
            except DatasetValidationError as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    error_code="DATASET_VALIDATION_FAILED",
                    detail=str(exc),
                    error_params={"reason": str(exc)},
                ) from exc
            except Exception as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    error_code="DATASET_PROCESS_FAILED",
                    detail=f"Failed to import Alpaca dataset: {exc}",
                    error_params={"reason": str(exc)},
                ) from exc

        @app.get("/api/v1/backtests/datasets/{dataset_id}")
        async def get_dataset_endpoint(dataset_id: str, req: Request):
            ds_srv: DatasetService = req.app.state.dataset_service
            metadata = await asyncio.to_thread(ds_srv.get_dataset, dataset_id)
            if not metadata:
                raise LocalizedHttpException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    error_code="DATASET_NOT_FOUND",
                    detail=f"Dataset '{dataset_id}' not found.",
                    error_params={"dataset_id": dataset_id},
                )
            return metadata.to_dict()

        @app.get("/api/v1/backtests/recorded-data")
        async def list_recorded_data_endpoint(req: Request):
            proxy: TradingEngineProxy = req.app.state.trading_proxy
            return [item.model_dump() for item in proxy.get_recorded_market_data()]

        @app.get("/api/v1/backtests/{session_id}")
        async def get_backtest_endpoint(session_id: str):
            with db_manager.get_unit_of_work() as uow:
                repo = uow.get_repository(PostgresBacktestRepository)
                session = repo.get_session(session_id)
                if not session:
                    session = None
                    res = None
                    metrics = None
                else:
                    res = repo.get_result(session_id)
                    metrics = repo.get_result_metrics(session_id)

            if not session:
                raise LocalizedHttpException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    error_code="BACKTEST_SESSION_NOT_FOUND",
                    detail=f"Backtest session '{session_id}' not found.",
                    error_params={"session_id": session_id},
                )
            return {
                "session_id": session.id,
                "ticker_symbol": session.ticker_symbol,
                "status": session.status.value,
                "created_at": session.created_at.isoformat() if session.created_at else None,
                "started_at": session.started_at.isoformat() if session.started_at else None,
                "completed_at": session.completed_at.isoformat() if session.completed_at else None,
                "initial_balance": str(session.request.initial_balance) if session.request else None,
                "final_balance": str(res.final_balance) if res else None,
                "final_equity": str(res.final_equity) if res else None,
                "execution_config": {
                    "latency_ms": res.execution.latency_ms,
                    "slippage_ticks": res.execution.slippage_ticks,
                    "fee_rate": str(res.execution.fee_rate),
                } if res else None,
                "metrics": metrics,
                "trades": [
                    BacktestDBVSEntityMapper.serialize_trade(trade)
                    for trade in res.trades
                ] if res else [],
            }

        @app.post("/api/v1/backtests/{session_id}/cancel")
        async def cancel_backtest_endpoint(session_id: str, req: Request):
            srv: BacktestApplicationService = req.app.state.backtest_service
            success = await asyncio.to_thread(srv.cancel_session, session_id)
            if not success:
                raise LocalizedHttpException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    error_code="BACKTEST_SESSION_NOT_FOUND",
                    detail=f"Backtest session '{session_id}' not found or already finished.",
                    error_params={"session_id": session_id},
                )
            return {"session_id": session_id, "cancelled": True}

        @app.post("/api/v1/chat")
        async def chat_endpoint(chat_req: ChatRequest, req: Request) -> StreamingResponse:
            gateway: Optional[AgentGateway] = req.app.state.agent
            if not gateway:
                raise LocalizedHttpException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    error_code="AGENT_NOT_CONFIGURED",
                    detail="Agent is not configured.",
                )

            prompt_text = chat_req.get_prompt_text()
            resolved_locale = LocaleResolver.resolve(
                accept_language=req.headers.get("accept-language"),
                explicit_locale=chat_req.locale,
            )
            store: ConversationStore = req.app.state.conversation_service
            proposal_store: Optional[ProposalStore] = req.app.state.proposal_store

            session_id = await asyncio.to_thread(store.get_or_create, chat_req.session_id)
            history: List[ChatTurn] = await asyncio.to_thread(store.history, session_id)
            message_id = uuid.uuid4().hex
            await asyncio.to_thread(
                store.append,
                session_id,
                ConversationMessage(role="user", content=prompt_text, message_id=message_id),
            )

            async def stream_generator() -> AsyncGenerator[str, None]:
                reconstructor = ResponseReconstructor()
                blocks: list = []
                tokens: List[str] = []
                proposal = None
                try:
                    yield ChatApp.format_event(
                        AIEvent(type="session", message_id=message_id, payload={"session_id": session_id})
                    )
                    with LocaleContext.scope(resolved_locale), LlmCallContext.scope(
                        caller_source="chat",
                        workflow="interactive_chat",
                        operation="chat_stream",
                        request_id=message_id,
                    ):
                        async for event in gateway.stream(
                            prompt_text,
                            history=history,
                            message_id=message_id,
                            locale=resolved_locale,
                        ):
                            reconstructor.feed(event)
                            ChatApp._capture(event, blocks, tokens)
                            if event.type == "done":
                                payload = event.payload if isinstance(event.payload, dict) else {}
                                if payload.get("proposal") is not None:
                                    proposal = payload["proposal"]
                                    if proposal_store is not None:
                                        proposal_store.register(message_id, proposal)
                            yield ChatApp.format_event(event)
                except TokenBudgetExceededError as exc:
                    yield f"event: error\ndata: {json.dumps(exc.to_dict())}\n\n"
                except Exception as exc:  # pylint: disable=broad-except
                    error_msg = str(exc).replace("\n", " ").replace("\r", " ")
                    yield f"event: error\ndata: {error_msg}\n\n"
                finally:
                    assistant_text = reconstructor.reconstruct()
                    if assistant_text:
                        payload = {"blocks": blocks, "tokens": "".join(tokens)} if blocks or tokens else None
                        if proposal is not None:
                            payload = payload or {}
                            payload["proposal"] = (
                                proposal.model_dump(mode="json")
                                if isinstance(proposal, BaseModel)
                                else proposal
                            )
                        await asyncio.to_thread(
                            store.append,
                            session_id,
                            ConversationMessage(
                                role="assistant",
                                content=assistant_text,
                                message_id=message_id,
                                payload=payload,
                            ),
                        )

            return StreamingResponse(stream_generator(), media_type="text/event-stream")

        @app.get("/api/v1/sessions")
        async def list_sessions_endpoint(req: Request):
            store: ConversationStore = req.app.state.conversation_service
            sessions = await asyncio.to_thread(store.list_sessions)
            return [session.model_dump(mode="json") for session in sessions]

        @app.get("/api/v1/sessions/{session_id}")
        async def get_session_endpoint(session_id: str, req: Request):
            store: ConversationStore = req.app.state.conversation_service
            messages = await asyncio.to_thread(store.messages, session_id)
            return {
                "session_id": session_id,
                "messages": [message.model_dump(mode="json") for message in messages],
            }

        @app.delete("/api/v1/sessions/{session_id}")
        async def delete_session_endpoint(session_id: str, req: Request):
            store: ConversationService = req.app.state.conversation_service
            try:
                deleted = await asyncio.to_thread(store.delete_session, session_id)
            except ReservedSessionDeletionError as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    error_code="CONVERSATION_RESERVED_SESSION",
                    detail=str(exc),
                    error_params={"reason": str(exc)},
                ) from exc
            if not deleted:
                raise LocalizedHttpException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    error_code="CONVERSATION_SESSION_NOT_FOUND",
                    detail=f"Session '{session_id}' not found.",
                    error_params={"session_id": session_id},
                )
            return {"session_id": session_id, "deleted": True}

        @app.post("/api/v1/sessions/{session_id}/messages")
        async def append_session_message_endpoint(session_id: str, msg_req: AppendMessageRequest, req: Request):
            store: ConversationStore = req.app.state.conversation_service
            session_id = await asyncio.to_thread(store.get_or_create, session_id)
            message_id = msg_req.message_id or uuid.uuid4().hex
            message = ConversationMessage(
                message_id=message_id,
                role=msg_req.role,
                content=msg_req.content,
                payload=msg_req.payload,
                conversation_id=session_id,
            )
            await asyncio.to_thread(store.append, session_id, message)
            return message.model_dump(mode="json")

        @app.post("/api/v1/proposals/{message_id}/decision")
        async def decide_proposal_endpoint(message_id: str, decision: ProposalDecisionRequest, req: Request):
            configuration_service: ConfigurationService = req.app.state.configuration_service
            proposal_store: ProposalStore = req.app.state.proposal_store
            store: ConversationStore = req.app.state.conversation_service

            proposal = await asyncio.to_thread(proposal_store.get, message_id)
            if proposal is None:
                raise LocalizedHttpException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    error_code="PROPOSAL_NOT_FOUND",
                    detail=f"No pending proposal for message '{message_id}'.",
                    error_params={"message_id": message_id},
                )

            if decision.action == ProposalDecision.REJECT:
                await asyncio.to_thread(proposal_store.remove, message_id)
                await ChatApp._record_decision(store, message_id, proposal, ProposalDecision.REJECT)
                if event_bus:
                    event_bus.publish(
                        AgentApprovalResolvedEvent(
                            approval_id=message_id,
                            decision="reject",
                            approval_payload={
                                "approval_id": message_id,
                                "title": proposal.summary,
                                "status": "REJECTED",
                            },
                        )
                    )
                return {"action": decision.action.value, "message_id": message_id}

            validation = await asyncio.to_thread(configuration_service.validate_proposal, proposal)
            if not validation.valid:
                raise LocalizedHttpException(
                    status_code=status.HTTP_409_CONFLICT,
                    error_code="PROPOSAL_VALIDATION_CONFLICT",
                    detail={"errors": validation.errors},
                )

            ChatApp._revalidate_live_approval_guardrails(req, proposal)

            def _apply_to_forked_branch():
                base_ref = "refs/heads/main"
                source_commit = None
                if proposal.base_commit_hash:
                    head_hash = vcs.resolve_commit_hash("HEAD")
                    base_hash = proposal.base_commit_hash.strip()
                    if head_hash and (
                        head_hash == base_hash
                        or (len(base_hash) >= 7 and head_hash.startswith(base_hash))
                    ):
                        source_commit = head_hash
                    else:
                        source_commit = base_hash
                if not source_commit:
                    try:
                        source_commit = vcs.resolve_commit_hash(base_ref)
                    except VcsError:
                        source_commit = vcs.resolve_commit_hash("HEAD")

                branch_info = backtest_branch_service.create_branch(
                    name=f"ai-proposal-{uuid.uuid4().hex[:8]}",
                    description=proposal.summary,
                    source_commit_hash=source_commit,
                    author="agent-proposal",
                )
                branch_id = branch_info["branch_id"]
                branch_ref = branch_info.get("ref") or f"refs/heads/backtest/{branch_id}"
                commit_obj, warn_list = configuration_service.apply_proposal_to_vcs(
                    proposal,
                    ref=branch_ref,
                )
                return branch_id, commit_obj, warn_list

            try:
                forked_branch_id, commit, warnings = await asyncio.to_thread(_apply_to_forked_branch)
            except VcsError as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_409_CONFLICT,
                    error_code="VCS_COMMIT_CONFLICT",
                    detail=str(exc),
                    error_params={"reason": str(exc)},
                ) from exc

            target_experiment_id = decision.experiment_id
            if target_experiment_id:
                try:
                    await asyncio.to_thread(
                        experiment_service.repoint_and_rerun,
                        target_experiment_id,
                        forked_branch_id,
                        commit.hash,
                    )
                except ValueError:
                    target_experiment_id = None

            if not target_experiment_id:
                inferred_ticker = ChatApp._infer_ticker_from_proposal(proposal, configuration_service)
                if inferred_ticker:
                    created_exp = await asyncio.to_thread(
                        experiment_service.create_and_start_on_branch,
                        name=(proposal.summary or f"AI Proposal ({inferred_ticker})")[:80],
                        ticker_symbol=inferred_ticker,
                        branch_id=forked_branch_id,
                        commit_hash=commit.hash,
                        triggered_by={"source": "ai_proposal", "message_id": message_id},
                    )
                    target_experiment_id = created_exp.get("experiment_id") or created_exp.get("id")

            await asyncio.to_thread(proposal_store.remove, message_id)
            await ChatApp._record_decision(
                store,
                message_id,
                proposal,
                ProposalDecision.APPROVE,
                commit_hash=commit.hash,
                branch_id=forked_branch_id,
                experiment_id=target_experiment_id,
            )
            if event_bus:
                event_bus.publish(
                    AgentApprovalResolvedEvent(
                        approval_id=message_id,
                        decision="approve",
                        approval_payload={
                            "approval_id": message_id,
                            "title": proposal.summary,
                            "commit_hash": commit.hash,
                            "branch_id": forked_branch_id,
                            "experiment_id": target_experiment_id,
                            "status": "APPROVED",
                        },
                    )
                )

            return {
                "action": decision.action.value,
                "message_id": message_id,
                "commit_hash": commit.hash,
                "branch_id": forked_branch_id,
                "experiment_id": target_experiment_id,
                "summary": proposal.summary,
                "warnings": warnings,
            }

        @app.get("/api/v1/config")
        @app.get("/api/v1/configuration")
        async def get_config_endpoint(req: Request):
            _configuration_service: ConfigurationService = req.app.state.configuration_service
            return await asyncio.to_thread(_configuration_service.get_config)

        @app.get("/api/v1/config/options")
        @app.get("/api/v1/configuration/options")
        async def get_config_options_endpoint(req: Request):
            _configuration_service: ConfigurationService = req.app.state.configuration_service
            return await asyncio.to_thread(_configuration_service.get_options)

        @app.post("/api/v1/config")
        @app.post("/api/v1/configuration")
        async def commit_config_endpoint(payload: ConfigCommitRequest, req: Request):
            _configuration_service: ConfigurationService = req.app.state.configuration_service
            payload_dict = payload.model_dump(exclude_unset=False)
            message = payload_dict.pop("message", None) or "Update bot configuration"
            author = payload_dict.pop("author", None) or "user"
            config_data = {k: v for k, v in payload_dict.items() if v is not None}
            try:
                commit = await asyncio.to_thread(
                    _configuration_service.commit_config,
                    config_data=config_data,
                    author=author,
                    message=message,
                )
                ChatApp._sync_trading_proxy_config(req, _configuration_service, commit.hash)
                return {
                    "commit_hash": commit.hash,
                    "summary": commit.message,
                    "status": "committed",
                }
            except Exception as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    error_code="VCS_COMMIT_FAILED",
                    detail=str(exc),
                    error_params={"reason": str(exc)},
                ) from exc

        @app.get("/api/v1/vcs/log")
        async def get_vcs_log_endpoint(req: Request, limit: int = 50, ref: str = "HEAD"):
            _configuration_service: ConfigurationService = req.app.state.configuration_service
            return await asyncio.to_thread(_configuration_service.get_vcs_log, ref=ref, limit=limit)

        @app.get("/api/v1/vcs/checkout/{commit_hash}")
        async def get_vcs_checkout_endpoint(commit_hash: str, req: Request):
            _configuration_service: ConfigurationService = req.app.state.configuration_service
            try:
                return await asyncio.to_thread(_configuration_service.checkout_vcs, commit_hash_or_ref=commit_hash)
            except Exception as exc:
                raise LocalizedHttpException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    error_code="VCS_REFERENCE_NOT_FOUND",
                    detail=str(exc),
                    error_params={"reason": str(exc)},
                ) from exc

        return app

    @staticmethod
    def _revalidate_live_approval_guardrails(
            req: Request,
            proposal: ConfigurationProposal,
    ) -> None:
        if proposal.created_at and proposal.ttl_seconds:
            if time.time() - proposal.created_at > proposal.ttl_seconds:
                raise LocalizedHttpException(
                    status_code=status.HTTP_409_CONFLICT,
                    error_code="PROPOSAL_EXPIRED",
                    detail=f"Configuration proposal '{proposal.summary}' has expired. "
                           f"Evidence must be refreshed against current market conditions.",
                    error_params={"summary": proposal.summary},
                )
        proxy: Optional[TradingEngineProxy] = getattr(req.app.state, "trading_proxy", None)
        if proxy is not None:
            engine_status = proxy.get_status()
            if engine_status and engine_status.state in ("PAUSED", "STOPPED"):
                raise LocalizedHttpException(
                    status_code=status.HTTP_409_CONFLICT,
                    error_code="ENGINE_NOT_RUNNING",
                    detail=f"Trading engine is currently in '{engine_status.state}' state. "
                           f"Cannot activate new configuration until engine is RUNNING.",
                    error_params={"state": str(engine_status.state)},
                )
            health = proxy.get_health_snapshot()
            if health and health.get("status") in (
                    "CIRCUIT_BREAKER_TRIPPED",
                    "CRITICAL",
                    "EMERGENCY_STOP",
            ):
                raise LocalizedHttpException(
                    status_code=status.HTTP_409_CONFLICT,
                    error_code="ENGINE_GUARDRAIL_BLOCKED",
                    detail=f"Trading engine health is {health.get('status')}. "
                           f"Configuration activation is blocked by active risk guardrails.",
                    error_params={"status": str(health.get("status"))},
                )

    @staticmethod
    def _sync_trading_proxy_config(
            req: Request,
            config_service: ConfigurationService,
            commit_hash: str,
    ) -> None:
        proxy: Optional[TradingEngineProxy] = req.app.state.trading_proxy
        if proxy is None:
            return
        try:
            raw_config = config_service.checkout_vcs(commit_hash)
            validated_config = TradingConfig.model_validate(raw_config)
            proxy.update_config(validated_config)
            proxy.set_applied_commit_hash(commit_hash)
        except Exception as exc:  # pylint: disable=broad-except
            logger = LoggingFactory.get_application_logger("ChatApp")
            logger.error(
                "Runtime configuration sync failed for commit %s: %s",
                commit_hash,
                exc,
                exc_info=True,
            )
            proxy.record_sync_error(commit_hash, str(exc))

    @staticmethod
    def _validate_date(year: int, month: int, day: int) -> None:
        try:
            date(year, month, day)
        except ValueError as exc:
            raise LocalizedHttpException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                error_code="INVALID_DATE",
                detail="Invalid date.",
                error_params={"year": year, "month": month, "day": day},
            ) from exc

    @staticmethod
    def format_event(event: AIEvent) -> str:
        name = event.type if isinstance(event, AIEvent) else "message"
        data = event.to_json() if isinstance(event, AIEvent) else str(event)
        return f"event: {name}\ndata: {data}\n\n"

    @staticmethod
    def _capture(event: AIEvent, blocks: list, tokens: List[str]) -> None:
        if event.type == "block":
            payload = event.payload
            blocks.append(payload.model_dump() if isinstance(payload, BaseModel) else payload)
        elif event.type == "clarification":
            payload = event.payload or {}
            if isinstance(payload, dict):
                blocks.append(
                    {
                        "type": "clarification",
                        "content": payload.get("question", ""),
                        "intent": payload.get("intent"),
                    }
                )
        elif event.type == "token" and isinstance(event.payload, str):
            tokens.append(event.payload)

    @staticmethod
    def _infer_ticker_from_proposal(
            proposal: ConfigurationProposal,
            config_service: ConfigurationService,
    ) -> Optional[str]:
        for change in proposal.changes or []:
            parts = str(change.path or "").split(".")
            if len(parts) >= 2 and parts[0] == "assets" and parts[1]:
                return parts[1]
        try:
            cfg = config_service.load_config()
            assets = cfg.get("assets", []) if isinstance(cfg, dict) else []
            if assets and isinstance(assets[0], dict):
                first = assets[0]
                if first.get("ticker"):
                    return str(first["ticker"])
                base = first.get("base_ticker_symbol")
                quote = first.get("quote_ticker_symbol")
                if base and quote:
                    return f"{base}_{quote}"
        except Exception:  # pylint: disable=broad-except
            pass
        return None

    @staticmethod
    async def _record_decision(
            store: ConversationStore,
            message_id: str,
            proposal,
            action: ProposalDecision,
            commit_hash: Optional[str] = None,
            branch_id: Optional[str] = None,
            experiment_id: Optional[str] = None,
    ) -> None:
        message = await asyncio.to_thread(store.get_message, message_id)
        session_id = message.conversation_id if message else None
        if not session_id:
            return

        decision_data: dict = {
            "action": action.value,
            "proposal_id": message_id,
            "approval_id": message_id,
            "proposal_message_id": message_id,
            "summary": proposal.summary,
            "decided_at": datetime.now(timezone.utc).isoformat(),
        }
        if commit_hash:
            decision_data["commit_hash"] = commit_hash
        if branch_id:
            decision_data["branch_id"] = branch_id
        if experiment_id:
            decision_data["experiment_id"] = experiment_id

        await asyncio.to_thread(
            store.append,
            session_id,
            ConversationMessage(
                role="assistant",
                content=f"{action.label} configuration change: {proposal.summary}",
                message_id=message_id,
                payload={"decision": decision_data},
            ),
        )
