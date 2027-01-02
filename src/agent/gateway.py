from __future__ import annotations

import uuid
from typing import Any, AsyncIterator, List, Optional, Union

from src.core.interfaces.llm_adapter import ChatTurn, LlmAdapter
from src.agent.actions.service import AgentApprovalService
from src.agent.backtest.graph import BacktestGraph
from src.agent.configuration.backtest_regime_service import (
    BacktestRegimePerformanceService,
)
from src.agent.configuration.configuration_service import ConfigurationService
from src.agent.configuration.graph import ConfigurationGraph
from src.agent.configuration.models import (
    ClarificationResult,
    ConfigurationPresentation,
    ConfigurationResult,
    GeneralResult,
    ValidationResult,
)
from src.agent.decision_investigation.graph import DecisionInvestigationGraph
from src.agent.decision_investigation.models import DecisionInvestigationResult
from src.agent.evidence_proposal.graph import EvidenceProposalGraph
from src.agent.evidence_proposal.models import EvidenceProposalResult
from src.agent.portfolio_insights.graph import PortfolioInsightsGraph
from src.agent.performance_analysis.graph import PerformanceAnalysisGraph
from src.agent.router.graph import RouterGraph
from src.agent.router.models import AgentIntent, AgentRoute
from src.agent.runtime.agent import AgentDefinition
from src.agent.runtime.registry import AgentRegistry
from src.agent.runtime_debug.graph import RuntimeDebugGraph
from src.agent.runtime_debug.tools import RuntimeDebugToolbox
from src.agent.events import AIEvent
from src.llm.math_normalizer import DelimiterStream
from src.server.i18n.language_instruction import LanguageInstructionBuilder
from src.server.i18n.locale_resolver import LocaleContext
from src.server.timeline_projector import TimelineProjector
from src.vcs.application.service import VCSService

from src.trading.health.health_monitor import HealthMonitor

AgentResult = Union[
    ConfigurationResult,
    DecisionInvestigationResult,
    EvidenceProposalResult,
    ClarificationResult,
    GeneralResult,
]


class AgentGateway:
    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            llm: LlmAdapter,
            vcs: VCSService,
            registry: Optional[AgentRegistry] = None,
            approval_service: Optional[AgentApprovalService] = None,
            timeline_projector: Optional[TimelineProjector] = None,
            health_monitor: Optional[HealthMonitor] = None,
            tools: Optional[Any] = None,
    ):
        self._llm = llm
        if tools is not None:
            self._llm.bind_tools(tools)
        self._vcs = vcs
        self._registry = registry or self.build_default_registry(
            llm,
            vcs=vcs,
            approval_service=approval_service,
            timeline_projector=timeline_projector,
            health_monitor=health_monitor,
        )
        self._router = RouterGraph(
            llm,
            self._registry.agent_name_for,
            health_monitor=health_monitor,
        ).build()
        self.last_route: Optional[AgentRoute] = None

    def handle(
        self,
        prompt: str,
        history: Optional[List[ChatTurn]] = None,
        locale: Optional[str] = None,
    ) -> AgentResult:
        resolved_locale = locale or LocaleContext.current()
        with LocaleContext.scope(resolved_locale):
            router_state = self._router.invoke(
                {"user_prompt": prompt, "history": history or []}
            )
            route = router_state.get("route") or AgentRoute(intent=AgentIntent.GENERAL)
            operational_context = router_state.get("operational_context")
            self.last_route = route
            if route.requires_clarification:
                return ClarificationResult(
                    question=route.clarification_question or "",
                    intent=route.intent,
                    goal=route.goal,
                )
            definition = self._registry.get(route.intent)
            if definition.graph is None:
                return GeneralResult()

            downstream_state = {
                "user_prompt": prompt,
                "request": route,
                "history": history or [],
                "locale": resolved_locale,
            }
            if operational_context is not None:
                downstream_state["operational_context"] = operational_context

            state = definition.graph.invoke(downstream_state)
        if route.intent == AgentIntent.DECISION_INVESTIGATION:
            return DecisionInvestigationResult(
                goal=route.goal,
                evidence=state.get("evidence"),
                explanation=state.get("explanation"),
                presentation=state["presentation"],
            )
        if route.intent == AgentIntent.EVIDENCE_PROPOSAL:
            return EvidenceProposalResult(
                goal=route.goal,
                evidence_proposal=state.get("evidence_proposal"),
                presentation=state["presentation"],
                resolution_status=state.get("resolution_status"),
                status_message=state.get("status_message"),
            )

        raw_presentation = state["presentation"]
        if not isinstance(raw_presentation, ConfigurationPresentation):
            raw_presentation = ConfigurationPresentation(
                blocks=list(getattr(raw_presentation, "blocks", []))
            )

        raw_validation = state.get("validation")
        if raw_validation is not None and not isinstance(raw_validation, ValidationResult):
            raw_validation = ValidationResult(
                valid=bool(getattr(raw_validation, "valid", True)),
                errors=list(getattr(raw_validation, "errors", [])),
                warnings=list(getattr(raw_validation, "warnings", [])),
            )

        return ConfigurationResult(
            goal=route.goal,
            proposal=state.get("proposal"),
            validation=raw_validation,
            presentation=raw_presentation,
        )

    def _route(self, prompt: str, history: Optional[List[ChatTurn]] = None) -> AgentRoute:
        state = self._router.invoke({"user_prompt": prompt, "history": history or []})
        return state.get("route") or AgentRoute(intent=AgentIntent.GENERAL)

    async def stream(  # pylint: disable=too-many-locals
            self,
            prompt: str,
            history: Optional[List[ChatTurn]] = None,
            message_id: Optional[str] = None,
            locale: Optional[str] = None,
    ) -> AsyncIterator[AIEvent]:
        message_id = message_id or uuid.uuid4().hex
        resolved_locale = locale or LocaleContext.current()
        captures: dict[str, Any] = {}

        with LocaleContext.scope(resolved_locale):
            async for event in self._router.astream_events(
                {"user_prompt": prompt, "history": history or []},
                version="v2",
            ):
                mapped = self._map_stream_event(event, message_id, agent="router", captures=captures)
                if mapped is not None:
                    yield mapped

            route: Optional[AgentRoute] = captures.get("route") or AgentRoute(intent=AgentIntent.GENERAL)
            if route.requires_clarification:
                yield AIEvent(
                    type="clarification",
                    message_id=message_id,
                    payload={
                        "question": route.clarification_question or "",
                        "intent": route.intent.value,
                        "goal": route.goal,
                    },
                )
                yield AIEvent(type="done", message_id=message_id, payload={"kind": "clarification"})
                return

            agent_name: str = captures.get("agent") or self._registry.agent_name_for(route.intent)
            definition = self._registry.get_by_name(agent_name) or self._registry.get(route.intent)

            if definition.graph is None:
                sanitizer = DelimiterStream()
                language_prompt = LanguageInstructionBuilder.build(resolved_locale) or None
                async for chunk in self._llm.stream(
                    prompt,
                    history=history,
                    system_prompt=language_prompt,
                ):
                    if chunk:
                        text = sanitizer.push(str(chunk))
                        if text:
                            yield AIEvent(
                                type="token",
                                message_id=message_id,
                                agent=definition.name,
                                payload=text,
                            )
                tail = sanitizer.flush()
                if tail:
                    yield AIEvent(
                        type="token",
                        message_id=message_id,
                        agent=definition.name,
                        payload=tail,
                    )
                yield AIEvent(type="done", message_id=message_id, agent=definition.name,
                              payload={"kind": definition.name})
                return

            block_index = 0
            downstream_state = {
                "user_prompt": prompt,
                "request": route,
                "history": history or [],
                "locale": resolved_locale,
            }
            operational_context = captures.get("operational_context")
            if operational_context is not None:
                downstream_state["operational_context"] = operational_context

            async for event in definition.graph.astream_events(
                downstream_state,
                version="v2",
            ):
                mapped = self._map_stream_event(
                    event,
                    message_id,
                    agent=definition.name,
                    captures=captures,
                )
                if mapped is not None:
                    yield mapped
                presentation = captures.pop("presentation", None)
                if presentation is None:
                    continue
                for block in presentation.blocks:
                    block_index += 1
                    yield AIEvent(
                        type="block",
                        message_id=message_id,
                        id=f"b{block_index}",
                        agent=definition.name,
                        payload=block,
                    )

            done_payload: dict[str, Any] = {"kind": definition.name}
            proposal = captures.get("proposal")
            if proposal is not None:
                done_payload["proposal"] = proposal
            yield AIEvent(type="done", message_id=message_id, agent=definition.name, payload=done_payload)

    @staticmethod
    def build_default_registry(
            llm: LlmAdapter,
            vcs: VCSService,
            approval_service: Optional[AgentApprovalService] = None,
            timeline_projector: Optional[TimelineProjector] = None,
            health_monitor: Optional[HealthMonitor] = None,
    ) -> AgentRegistry:
        configuration_service = ConfigurationService(vcs=vcs)
        definitions = [
            AgentDefinition(
                name="decision_investigation",
                description="Investigates and explains why automated decisions, proposals, or commits were made",
                graph=DecisionInvestigationGraph(
                    llm=llm,
                    approval_service=approval_service,
                    vcs=vcs,
                    timeline_projector=timeline_projector,
                    db_manager=vcs.db_manager,
                ).build(),
                presentation_node="present_explanation",
                capabilities=frozenset({
                    "decisions.read", "vcs.read", "approvals.read", "timeline.read", "trading_config.read"
                }),
            ),
            AgentDefinition(
                name="configuration",
                description="Creates and validates trading configuration changes",
                graph=ConfigurationGraph(
                    llm,
                    configuration_service,
                    regime_performance_service=(
                        BacktestRegimePerformanceService(db_manager=vcs.db_manager)
                        if vcs.db_manager is not None
                        else None
                    ),
                    db_manager=vcs.db_manager,
                ).build(),
                presentation_node="present_proposal",
                capabilities=frozenset({"trading_config.read", "asset_config.read", "config.propose"}),
            ),
            AgentDefinition(
                name="general",
                description="Answers general questions and any request without a specialized agent",
                capabilities=frozenset(),
            ),
            AgentDefinition(
                name="performance_analysis",
                description="Analyzes trading performance, system and analytical metrics",
                graph=PerformanceAnalysisGraph(llm).build(),
                presentation_node="present_analysis",
                capabilities=frozenset({"metrics.read", "reports.read", "logs.read", "trading_config.read"}),
            ),
            AgentDefinition(
                name="portfolio_review",
                description=(
                    "Analyzes total mark-to-market equity, quote portfolio cash reserves, "
                    "drawdowns, and asset concentration"
                ),
                graph=PortfolioInsightsGraph(llm).build(),
                presentation_node="present_insights",
                capabilities=frozenset({"portfolio.read", "exchange.read", "trading_config.read"}),
            ),
            AgentDefinition(
                name="risk_analysis",
                description="Analyzes exposure, drawdown, position sizing, and risk-adjusted returns",
                capabilities=frozenset({"trading_config.read", "asset_balance.read", "reports.read"}),
            ),
            AgentDefinition(
                name="market_analysis",
                description="Analyzes markets, news, and sentiment",
                capabilities=frozenset({"news.read", "sentiment.read"}),
            ),
            AgentDefinition(
                name="reporting",
                description="Produces reports and activity summaries",
                capabilities=frozenset({"reports.read", "trade_logs.read"}),
            ),
            AgentDefinition(
                name="system_help",
                description="Explains what the bot can do and how to use it",
                capabilities=frozenset(),
            ),
            AgentDefinition(
                name="backtest",
                description="Runs and analyzes historical trading strategy backtests",
                graph=BacktestGraph(llm).build(),
                presentation_node="present_result",
                capabilities=frozenset(
                    {"backtest.run", "trading_config.read", "market_data.read"}
                ),
            ),
            AgentDefinition(
                name="runtime_debug",
                description="Investigates and diagnoses live runtime errors, order rejections, and exchange failures",
                graph=RuntimeDebugGraph(
                    toolbox=RuntimeDebugToolbox(
                        database_manager=vcs.db_manager,
                        vcs=vcs,
                        health_monitor=health_monitor,
                    ),
                    llm=llm,
                ).build(),
                presentation_node="present_suggestion",
                capabilities=frozenset(
                    {"runtime_errors.read", "trading_config.read", "orders.read", "vcs.read", "exchange_metadata.read"}
                ),
            ),
            AgentDefinition(
                name="evidence_proposal",
                description=(
                    "Generates evidence-based strategy proposals backed by deterministic backtest, "
                    "walk-forward, sample size, uncertainty, and risk evaluations"
                ),
                graph=EvidenceProposalGraph(
                    llm=llm,
                    db_manager=vcs.db_manager,
                    vcs=vcs,
                ).build(),
                presentation_node="present_proposal",
                capabilities=frozenset(
                    {"reports.read", "trading_config.read", "vcs.read", "config.propose"}
                ),
            ),
        ]

        registry = AgentRegistry(definitions)
        for intent, name in (
                (AgentIntent.DECISION_INVESTIGATION, "decision_investigation"),
                (AgentIntent.CONFIGURATION, "configuration"),
                (AgentIntent.PERFORMANCE_ANALYSIS, "performance_analysis"),
                (AgentIntent.PORTFOLIO_REVIEW, "portfolio_review"),
                (AgentIntent.RISK_ANALYSIS, "risk_analysis"),
                (AgentIntent.MARKET_ANALYSIS, "market_analysis"),
                (AgentIntent.REPORTING, "reporting"),
                (AgentIntent.SYSTEM_HELP, "system_help"),
                (AgentIntent.GENERAL, "general"),
                (AgentIntent.BACKTEST, "backtest"),
                (AgentIntent.RUNTIME_DEBUG, "runtime_debug"),
                (AgentIntent.EVIDENCE_PROPOSAL, "evidence_proposal"),
        ):
            registry.register(intent, name)
        return registry

    @staticmethod
    def _map_stream_event(
            event: dict,
            message_id: str,
            agent: str,
            captures: dict[str, Any],
    ) -> Optional[AIEvent]:
        node = event.get("metadata", {}).get("langgraph_node")
        if not node or node.startswith("__") or event.get("name") != node:
            return None

        if event["event"] == "on_chain_start":
            return AIEvent(type="node_started", message_id=message_id, agent=agent, payload={"node": node})

        if event["event"] == "on_chain_end":
            output = event["data"].get("output") or {}
            if node == "operational_status":
                captures["operational_context"] = output.get("operational_context")
            elif node == "understand_goal":
                captures["route"] = output.get("route")
            elif node == "route":
                captures["agent"] = output.get("agent")
            if isinstance(output, dict) and "presentation" in output:
                captures["presentation"] = output["presentation"]
            if isinstance(output, dict) and "proposal" in output:
                captures["proposal"] = output["proposal"]
            return AIEvent(type="node_completed", message_id=message_id, agent=agent, payload={"node": node})

        return None
