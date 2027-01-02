import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock
from uuid import uuid4

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from api.interfaces.order import Order
from api.interfaces.trade_action import OrderStatus, TradeAction
from src.agent.actions.models import AgentActionType, AgentApprovalRequest, ApprovalStatus
from src.agent.actions.service import AgentActionService, AgentApprovalService
from src.agent.decision_investigation.graph import DecisionInvestigationGraph
from src.agent.decision_investigation.models import DecisionExplanation
from src.agent.decision_investigation.nodes.build_evidence import BuildEvidenceNode
from src.agent.decision_investigation.nodes.load_timeline import LoadTimelineNode
from src.agent.decision_investigation.nodes.resolve_commit import ResolveCommitNode
from src.agent.gateway import AgentGateway
from src.agent.router.models import AgentIntent, AgentReferences, AgentRoute
from src.agent.runtime_debug.models import RuntimeErrorEvent
from src.core.severity import Severity
from src.database.repositories.providers.postgres_order_repository import (
    PostgresOrderRepository,
)
from src.database.repositories.providers.postgres_runtime_incident_repository import (
    PostgresRuntimeIncidentRepository,
)
from src.database.repositories.providers.postgres_trading_decision_repository import (
    PostgresTradingDecisionRepository,
)
from src.database.sqlalchemy_database_manager import SqlAlchemyDatabaseManager
from src.database.sqlalchemy_unit_of_work import SqlAlchemyUnitOfWork
from src.trading.decision.trading_decision import (
    ConsensusSnapshot,
    DecisionStatus,
    MarketSnapshot,
    PortfolioSnapshot,
    RegimeSnapshot,
    RiskEvaluation,
    SizingSnapshot,
    TradingDecision,
)
from tests.unit.agent.fakes import FakeLlmAdapter


class _InMemoryDb:
    def __init__(self):
        self.engine = create_engine("sqlite:///:memory:")
        SqlAlchemyDatabaseManager.BaseTableModel.metadata.create_all(self.engine)
        self.session_factory = sessionmaker(bind=self.engine)

    def get_unit_of_work(self):
        return SqlAlchemyUnitOfWork(self.session_factory())


class TestDecisionInvestigationGraph:
    def test_reconstructs_evidence_and_synthesizes_causal_story(self):
        llm = FakeLlmAdapter([
            DecisionExplanation(
                summary="Reduced exposure and tightened consensus buy threshold due to quote balance constraints.",
                causal_story="1. Trigger: Starvation watchdog detected 0 fills.\n2. Action: Increased buy threshold.",
                key_factors=["Order starvation", "Quote reserve balance"],
            )
        ])

        action_service = AgentActionService()
        approval_service = AgentApprovalService(
            vcs=MagicMock(),
            configuration_service=MagicMock(),
            action_service=action_service,
        )

        approval_req = AgentApprovalRequest(
            id="appr-123",
            agent_action_id="act-123",
            action_type=AgentActionType.CREATE_PROPOSAL,
            title="Update CRO_USD parameters",
            description="Starvation detected on CRO_USD",
            base_commit="235f666a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e",
            asset="CRO_USD",
            status=ApprovalStatus.PENDING,
            proposed_change={
                "changes": [
                    {
                        "path": "assets.CRO_USD.consensus.buy",
                        "old_value": 0.5,
                        "new_value": 1.0,
                        "reason": "Tighten threshold after repeated starvation",
                    }
                ],
                "risks": ["May reduce trade frequency"],
                "expected_effect": "Avoid unfillable small orders",
            },
        )
        approval_service._approvals["appr-123"] = approval_req

        graph = DecisionInvestigationGraph(
            llm=llm,
            approval_service=approval_service,
        ).build()

        state = graph.invoke({
            "user_prompt": "Why are you proposing these changes for CRO_USD (Base: 235f666)?",
            "request": AgentRoute(
                intent=AgentIntent.DECISION_INVESTIGATION,
                references=AgentReferences(asset="CRO_USD", commit_hash="235f666"),
            ),
        })

        assert state["evidence"] is not None
        assert state["evidence"].asset == "CRO_USD"
        assert state["evidence"].base_commit == "235f666a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e"
        assert len(state["evidence"].configuration_changes) == 1
        assert state["evidence"].configuration_changes[0].new_value == 1.0

        assert state["explanation"] is not None
        assert "Starvation watchdog" in state["explanation"].causal_story

        assert state["presentation"] is not None
        assert len(state["presentation"].blocks) == 1
        assert "Proposed Parameter Changes" in state["presentation"].blocks[0]["content"]

    def test_gateway_stream_routes_to_decision_investigation(self):
        llm = FakeLlmAdapter([
            AgentRoute(
                intent=AgentIntent.DECISION_INVESTIGATION,
                references=AgentReferences(asset="CRO_USD", commit_hash="235f666"),
            ),
            DecisionExplanation(
                summary="Explanation of proposal for CRO_USD",
                causal_story="Reconstructed causal chain",
                key_factors=["Starvation"],
            ),
        ])

        vcs_mock = MagicMock()
        action_service = AgentActionService()
        approval_service = AgentApprovalService(
            vcs=vcs_mock,
            configuration_service=MagicMock(),
            action_service=action_service,
        )

        approval_req = AgentApprovalRequest(
            id="appr-cro",
            agent_action_id="act-cro",
            action_type=AgentActionType.CREATE_PROPOSAL,
            title="CRO proposal",
            description="Autonomous adjustment",
            base_commit="235f666",
            asset="CRO_USD",
            status=ApprovalStatus.PENDING,
            proposed_change={
                "changes": [{"path": "assets.CRO_USD.consensus.buy", "old_value": 0.5, "new_value": 1.0}],
            },
        )
        approval_service._approvals["appr-cro"] = approval_req

        gateway = AgentGateway(
            llm=llm,
            vcs=vcs_mock,
            approval_service=approval_service,
        )

        async def collect():
            return [ev async for ev in gateway.stream("Why are you proposing these changes for CRO_USD (Base: 235f666)?")]

        events = asyncio.run(collect())

        agents = [ev.agent for ev in events if ev.agent]
        assert "decision_investigation" in agents
        assert "configuration" not in agents  # Proves it did not run configuration graph!

        done_event = next(ev for ev in events if ev.type == "done")
        assert done_event.payload.get("kind") == "decision_investigation"

    def test_falls_back_to_timeline_projector_when_approval_service_empty(self):
        llm = FakeLlmAdapter([
            DecisionExplanation(
                summary="Fallback explanation reconstructed from timeline.",
                causal_story="1. Trigger: Anomaly detected.\n2. Action: Proposed change.",
                key_factors=["Anomaly"],
            )
        ])

        timeline_mock = MagicMock()
        timeline_mock.list_items.return_value = [
            {
                "id": "tl-appr-1",
                "title": "Anomaly adjustment",
                "summary": "Detected anomaly on CRO_USD",
                "metadata": {
                    "approval_id": "appr-timeline-1",
                    "asset": "CRO_USD",
                    "base_commit": "235f666a1b2c3d4e",
                    "status": "PENDING",
                    "proposed_change": {
                        "changes": [
                            {
                                "path": "assets.CRO_USD.consensus.buy",
                                "old_value": 0.5,
                                "new_value": 1.0,
                            }
                        ]
                    },
                },
            }
        ]

        graph = DecisionInvestigationGraph(
            llm=llm,
            timeline_projector=timeline_mock,
        ).build()

        state = graph.invoke({
            "user_prompt": "Why are you proposing these changes for CRO_USD (Base: 235f666)?",
            "request": AgentRoute(
                intent=AgentIntent.DECISION_INVESTIGATION,
                references=AgentReferences(asset="CRO_USD", commit_hash="235f666"),
            ),
        })

        assert state["evidence"] is not None
        assert state["evidence"].asset == "CRO_USD"
        assert state["evidence"].base_commit == "235f666a1b2c3d4e"
        assert len(state["evidence"].configuration_changes) == 1
        assert state["evidence"].configuration_changes[0].new_value == 1.0

    def test_detects_consistency_warning_when_base_config_mismatches_proposal(self):
        llm = FakeLlmAdapter([
            DecisionExplanation(
                summary="Mismatch detected between proposal baseline and VCS base commit.",
                causal_story="1. Baseline was 0.3 but proposal claimed 0.5.",
                key_factors=["State drift"],
            )
        ])

        vcs_mock = MagicMock()
        vcs_mock.resolve_commit_hash.return_value = "235f666a1b2c3d4e"
        commit_mock = MagicMock()
        commit_mock.message = "Autonomous adjustment commit"
        commit_mock.author = "agent"
        vcs_mock.head.return_value = commit_mock
        vcs_mock.checkout.return_value = {
            "assets": {
                "CRO_USD": {
                    "consensus": {
                        "buy": 0.3  # Actual base has 0.3, while proposal claims old_value is 0.5!
                    }
                }
            }
        }

        approval_service = AgentApprovalService(
            vcs=vcs_mock,
            configuration_service=MagicMock(),
            action_service=AgentActionService(),
        )

        approval_req = AgentApprovalRequest(
            id="appr-drift",
            agent_action_id="act-drift",
            action_type=AgentActionType.CREATE_PROPOSAL,
            title="Update CRO_USD",
            description="Adjust buy consensus",
            base_commit="235f666a1b2c3d4e",
            asset="CRO_USD",
            status=ApprovalStatus.PENDING,
            proposed_change={
                "changes": [
                    {
                        "path": "assets.CRO_USD.consensus.buy",
                        "old_value": 0.5,
                        "new_value": 1.0,
                    }
                ]
            },
        )
        approval_service._approvals["appr-drift"] = approval_req

        graph = DecisionInvestigationGraph(
            llm=llm,
            vcs=vcs_mock,
            approval_service=approval_service,
        ).build()

        state = graph.invoke({
            "user_prompt": "Why are you proposing these changes for CRO_USD (Base: 235f666)?",
            "request": AgentRoute(
                intent=AgentIntent.DECISION_INVESTIGATION,
                references=AgentReferences(asset="CRO_USD", commit_hash="235f666"),
            ),
        })

        assert state["evidence"] is not None
        assert len(state["evidence"].consistency_warnings) == 1
        assert "Value mismatch for 'assets.CRO_USD.consensus.buy'" in state["evidence"].consistency_warnings[0]
        assert state["evidence"].commit_message == "Autonomous adjustment commit"
        assert state["evidence"].commit_author == "agent"

    def test_investigates_historical_commit_without_approval(self):
        llm = FakeLlmAdapter([
            DecisionExplanation(
                summary="Explains historical commit 235f666 based on commit message and VCS history.",
                causal_story="Commit made by developer to adjust parameters.",
                key_factors=["Manual change"],
            )
        ])

        vcs_mock = MagicMock()
        vcs_mock.resolve_commit_hash.return_value = "235f666a1b2c3d4e"
        commit_mock = MagicMock()
        commit_mock.message = "Fix authoritative exchange available balance propagation"
        commit_mock.author = "toniton"
        vcs_mock.head.return_value = commit_mock
        vcs_mock.checkout.return_value = {"assets": {"CRO_USD": {}}}

        graph = DecisionInvestigationGraph(
            llm=llm,
            vcs=vcs_mock,
        ).build()

        state = graph.invoke({
            "user_prompt": "Why was commit 235f666 created?",
            "request": AgentRoute(
                intent=AgentIntent.DECISION_INVESTIGATION,
                references=AgentReferences(commit_hash="235f666"),
            ),
        })

        assert state["evidence"] is not None
        assert state["evidence"].resolved_commit_hash == "235f666a1b2c3d4e"
        assert state["evidence"].commit_message == "Fix authoritative exchange available balance propagation"
        assert state["evidence"].commit_author == "toniton"
        assert state["presentation"] is not None
        assert "Commit Message" in state["presentation"].blocks[0]["content"]

    def test_investigates_rejected_order_with_runtime_error_and_time_bounded_timeline(self):
        db = _InMemoryDb()
        order_id = "c952daf7-67f0-4b35-8327-beb8c2924a19"
        decision_id = "dec_76912c17484647bf80f666c5d0eaa42c"
        commit_hash = "e2e628b33bf2b006b3f349867eed607215ca81955c13a48bf9a76cabe76bf4a6"
        order_ts = datetime(2027, 1, 1, 4, 31, 19, tzinfo=timezone.utc).timestamp()

        with db.get_unit_of_work() as uow:
            uow.get_repository(PostgresOrderRepository).upsert(
                Order(
                    uuid=order_id,
                    provider_name="CRYPTO_DOT_COM",
                    ticker_symbol="CRO_USD",
                    price=Decimal("0.031050"),
                    quantity="32",
                    trade_action=TradeAction.BUY,
                    created_time=order_ts,
                    commit_hash=commit_hash,
                    status=OrderStatus.REJECTED,
                    decision_id=decision_id,
                )
            )
            uow.get_repository(PostgresTradingDecisionRepository).save(
                TradingDecision(
                    decision_id=decision_id,
                    timestamp=order_ts,
                    ticker_symbol="CRO_USD",
                    exchange="CRYPTO_DOT_COM",
                    trade_action=TradeAction.BUY,
                    status=DecisionStatus.EXECUTED,
                    commit_hash=commit_hash,
                    winning_strategy="BreakoutBuy",
                    resulting_order_id=order_id,
                    market_snapshot=MarketSnapshot(close_price=Decimal("0.031050")),
                    regime_snapshot=RegimeSnapshot(
                        regime="LOW_VOLATILITY",
                        volatility=0.0006,
                        trend_strength=0.0,
                        spread=0.00032,
                    ),
                    consensus_snapshot=ConsensusSnapshot(
                        action=TradeAction.BUY,
                        votes={"BreakoutBuy": True, "RsiOversoldBuy": True, "HammerAccumulationStrategy": False},
                        weights={"BreakoutBuy": 1.0, "RsiOversoldBuy": 1.0, "HammerAccumulationStrategy": 1.0},
                        factor=1.0,
                        quorum=True,
                        quorum_margin=0.1,
                        vote_ratio=0.667,
                        winning_strategy="BreakoutBuy",
                    ),
                    sizing_snapshot=SizingSnapshot(
                        calculated_quantity=Decimal("32"),
                        min_quantity=Decimal("32"),
                        final_quantity=Decimal("32"),
                    ),
                    portfolio_snapshot=PortfolioSnapshot(
                        available_cash=Decimal("86.54"),
                        total_equity=Decimal("88.53"),
                    ),
                    risk_evaluation=RiskEvaluation(passed=True),
                )
            )
            uow.get_repository(PostgresRuntimeIncidentRepository).add_error_event(
                RuntimeErrorEvent(
                    id=uuid4(),
                    timestamp=datetime(2027, 1, 1, 4, 31, 21, tzinfo=timezone.utc),
                    severity=Severity.CRITICAL,
                    component="trading.orders.order_manager",
                    error_type="RuntimeError",
                    message="BELOW_MIN_ORDER_SIZE",
                    asset="CRO_USD",
                    order_id=order_id,
                    exchange="CRYPTO_DOT_COM",
                    exchange_code=415,
                    http_status=500,
                    commit_hash=commit_hash,
                    metadata={"order_quantity": "32", "order_price": "0.031050"},
                    fingerprint="fp-cro-min",
                )
            )

        timeline_mock = MagicMock()
        timeline_mock.list_items.return_value = [
            {
                "id": "tl-stale-no-quorum",
                "timestamp": "2027-01-01T16:31:33.001964+00:00",
                "category": "DECISION",
                "title": "Trading Decision: BUY CRO_USD (REJECTED)",
                "summary": "NO_QUORUM",
            }
        ]

        llm = FakeLlmAdapter([
            DecisionExplanation(
                summary="Order rejected by Crypto.com with BELOW_MIN_ORDER_SIZE (code 415).",
                causal_story="Decision executed locally, then exchange rejected $0.9936 order.",
                key_factors=["BELOW_MIN_ORDER_SIZE"],
            )
        ])

        graph = DecisionInvestigationGraph(
            llm=llm,
            timeline_projector=timeline_mock,
            db_manager=db,
        ).build()

        state = graph.invoke({
            "user_prompt": (
                f"Debug order {order_id} decision {decision_id} Config Commit e2e628b3 CRO / USD"
            ),
            "request": AgentRoute(
                intent=AgentIntent.DECISION_INVESTIGATION,
                references=AgentReferences(
                    asset="CRO_USD",
                    order_id=order_id,
                    decision_id=decision_id,
                    commit_hash="e2e628b3",
                ),
            ),
        })

        evidence = state["evidence"]
        assert evidence.order_id == order_id
        assert evidence.decision_id == decision_id
        assert evidence.base_commit == "e2e628b3"
        assert len(evidence.runtime_errors) == 1
        assert evidence.runtime_errors[0]["message"] == "BELOW_MIN_ORDER_SIZE"
        assert evidence.runtime_errors[0]["exchange_code"] == 415
        assert evidence.triggering_events == []

        asset_calls = [
            call.kwargs
            for call in timeline_mock.list_items.call_args_list
            if call.kwargs.get("entity_type") == "ASSET" and "since" in call.kwargs
        ]
        assert len(asset_calls) == 1
        assert asset_calls[0]["since"] is not None
        assert asset_calls[0]["until"] is not None

        prompt_sent = llm.structured_calls[0][1]
        assert "BELOW_MIN_ORDER_SIZE" in prompt_sent
        assert "415" in prompt_sent
        assert "0.9936" in prompt_sent
        assert "Order Status: REJECTED" in prompt_sent
        assert "Decision Status: EXECUTED" in prompt_sent

        rendered = state["presentation"].blocks[0]["content"]
        assert "e2e628b" in rendered
        assert order_id in rendered
        assert decision_id in rendered
        assert "BELOW_MIN_ORDER_SIZE" in rendered

    def test_rejected_order_without_runtime_errors_records_limitation(self):
        db = _InMemoryDb()
        order_id = "c952daf7-67f0-4b35-8327-beb8c2924a19"
        with db.get_unit_of_work() as uow:
            uow.get_repository(PostgresOrderRepository).upsert(
                Order(
                    uuid=order_id,
                    provider_name="CRYPTO_DOT_COM",
                    ticker_symbol="CRO_USD",
                    price=Decimal("0.031050"),
                    quantity="32",
                    trade_action=TradeAction.BUY,
                    created_time=datetime(2027, 1, 1, 4, 31, 19, tzinfo=timezone.utc).timestamp(),
                    commit_hash="e2e628b3",
                    status=OrderStatus.REJECTED,
                )
            )

        llm = FakeLlmAdapter([
            DecisionExplanation(
                summary="Order rejected without stored runtime error.",
                causal_story="No runtime error event recorded.",
                key_factors=["Missing runtime error event"],
            )
        ])
        graph = DecisionInvestigationGraph(llm=llm, db_manager=db).build()
        state = graph.invoke({
            "user_prompt": f"Why was {order_id} rejected?",
            "request": AgentRoute(
                intent=AgentIntent.DECISION_INVESTIGATION,
                references=AgentReferences(order_id=order_id),
            ),
        })

        limitations = state["evidence"].evidence_limitations
        assert any("no matching exchange/runtime error event" in lim for lim in limitations)
        assert not any("No persistent approval proposal record" in lim for lim in limitations)
        rendered = state["presentation"].blocks[0]["content"]
        assert "#### Evidence Limitations" in rendered
        assert "no matching exchange/runtime error event" in rendered

    def test_fallback_excludes_error_tagged_with_different_order_id(self):
        db = _InMemoryDb()
        order_a = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        order_b = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        created_dt = datetime(2027, 1, 1, 4, 31, 19, tzinfo=timezone.utc)
        with db.get_unit_of_work() as uow:
            uow.get_repository(PostgresOrderRepository).upsert(
                Order(
                    uuid=order_a,
                    provider_name="CRYPTO_DOT_COM",
                    ticker_symbol="CRO_USD",
                    price=Decimal("0.031050"),
                    quantity="32",
                    trade_action=TradeAction.BUY,
                    created_time=created_dt.timestamp(),
                    commit_hash="e2e628b3",
                    status=OrderStatus.REJECTED,
                )
            )
            uow.get_repository(PostgresRuntimeIncidentRepository).add_error_event(
                RuntimeErrorEvent(
                    id=uuid4(),
                    timestamp=created_dt + timedelta(seconds=5),
                    severity=Severity.CRITICAL,
                    component="trading.orders.order_manager",
                    error_type="RuntimeError",
                    message="OTHER_ORDER_INSUFFICIENT_BALANCE",
                    asset="CRO_USD",
                    order_id=order_b,
                    exchange="CRYPTO_DOT_COM",
                    exchange_code=308,
                    commit_hash="e2e628b3",
                    metadata={
                        "order_quantity": "32",
                        "order_price": "0.031050",
                        "trade_action": "BUY",
                    },
                    fingerprint="fp-other-order",
                )
            )

        llm = FakeLlmAdapter([
            DecisionExplanation(
                summary="No matching error for order A.",
                causal_story="Other order error excluded.",
                key_factors=["No matching error"],
            )
        ])
        graph = DecisionInvestigationGraph(llm=llm, db_manager=db).build()
        state = graph.invoke({
            "user_prompt": f"Why was {order_a} rejected?",
            "request": AgentRoute(
                intent=AgentIntent.DECISION_INVESTIGATION,
                references=AgentReferences(order_id=order_a),
            ),
        })

        evidence = state["evidence"]
        assert evidence.runtime_errors == []
        assert any(
            "no matching exchange/runtime error event" in lim
            for lim in evidence.evidence_limitations
        )

    def test_fallback_correlates_unlinked_error_by_order_metadata(self):
        db = _InMemoryDb()
        order_id = "cccccccc-cccc-cccc-cccc-cccccccccccc"
        created_dt = datetime(2027, 1, 1, 4, 31, 19, tzinfo=timezone.utc)
        with db.get_unit_of_work() as uow:
            uow.get_repository(PostgresOrderRepository).upsert(
                Order(
                    uuid=order_id,
                    provider_name="CRYPTO_DOT_COM",
                    ticker_symbol="CRO_USD",
                    price=Decimal("0.031050"),
                    quantity="32",
                    trade_action=TradeAction.BUY,
                    created_time=created_dt.timestamp(),
                    commit_hash="e2e628b3",
                    status=OrderStatus.REJECTED,
                )
            )
            incident_repo = uow.get_repository(PostgresRuntimeIncidentRepository)
            incident_repo.add_error_event(
                RuntimeErrorEvent(
                    id=uuid4(),
                    timestamp=created_dt + timedelta(seconds=3),
                    severity=Severity.CRITICAL,
                    component="trading.orders.order_manager",
                    error_type="RuntimeError",
                    message="BELOW_MIN_ORDER_SIZE",
                    asset="CRO_USD",
                    order_id=None,
                    exchange="CRYPTO_DOT_COM",
                    exchange_code=415,
                    commit_hash="e2e628b3",
                    metadata={
                        "order_quantity": "32",
                        "order_price": "0.03105",
                        "trade_action": "BUY",
                    },
                    fingerprint="fp-unlinked-match",
                )
            )
            incident_repo.add_error_event(
                RuntimeErrorEvent(
                    id=uuid4(),
                    timestamp=created_dt + timedelta(seconds=4),
                    severity=Severity.CRITICAL,
                    component="trading.orders.order_manager",
                    error_type="RuntimeError",
                    message="CONFLICTING_ORDER_ERROR",
                    asset="CRO_USD",
                    order_id=None,
                    exchange="CRYPTO_DOT_COM",
                    exchange_code=308,
                    commit_hash="e2e628b3",
                    metadata={
                        "order_quantity": "100",
                        "order_price": "0.031050",
                        "trade_action": "BUY",
                    },
                    fingerprint="fp-unlinked-conflict",
                )
            )

        llm = FakeLlmAdapter([
            DecisionExplanation(
                summary="Matched BELOW_MIN_ORDER_SIZE via metadata.",
                causal_story="Unlinked error corroborated by order fields.",
                key_factors=["BELOW_MIN_ORDER_SIZE"],
            )
        ])
        graph = DecisionInvestigationGraph(llm=llm, db_manager=db).build()
        state = graph.invoke({
            "user_prompt": f"Why was {order_id} rejected?",
            "request": AgentRoute(
                intent=AgentIntent.DECISION_INVESTIGATION,
                references=AgentReferences(order_id=order_id),
            ),
        })

        evidence = state["evidence"]
        assert [e["message"] for e in evidence.runtime_errors] == [
            "BELOW_MIN_ORDER_SIZE"
        ]

    def test_fallback_flags_uncorroborated_unlinked_error_as_ambiguous(self):
        db = _InMemoryDb()
        order_id = "dddddddd-dddd-dddd-dddd-dddddddddddd"
        created_dt = datetime(2027, 1, 1, 4, 31, 19, tzinfo=timezone.utc)
        with db.get_unit_of_work() as uow:
            uow.get_repository(PostgresOrderRepository).upsert(
                Order(
                    uuid=order_id,
                    provider_name="CRYPTO_DOT_COM",
                    ticker_symbol="CRO_USD",
                    price=Decimal("0.031050"),
                    quantity="32",
                    trade_action=TradeAction.BUY,
                    created_time=created_dt.timestamp(),
                    commit_hash="e2e628b3",
                    status=OrderStatus.REJECTED,
                )
            )
            uow.get_repository(PostgresRuntimeIncidentRepository).add_error_event(
                RuntimeErrorEvent(
                    id=uuid4(),
                    timestamp=created_dt + timedelta(seconds=6),
                    severity=Severity.ERROR,
                    component="trading.orders.order_manager",
                    error_type="RuntimeError",
                    message="AMBIGUOUS_ASSET_ERROR",
                    asset="CRO_USD",
                    order_id=None,
                    exchange="CRYPTO_DOT_COM",
                    metadata={},
                    fingerprint="fp-uncorroborated",
                )
            )

        llm = FakeLlmAdapter([
            DecisionExplanation(
                summary="Unlinked error could not be attributed unambiguously.",
                causal_story="No confirmed order-level error.",
                key_factors=["Ambiguous error"],
            )
        ])
        graph = DecisionInvestigationGraph(llm=llm, db_manager=db).build()
        state = graph.invoke({
            "user_prompt": f"Why was {order_id} rejected?",
            "request": AgentRoute(
                intent=AgentIntent.DECISION_INVESTIGATION,
                references=AgentReferences(order_id=order_id),
            ),
        })

        evidence = state["evidence"]
        assert evidence.runtime_errors == []
        assert any(
            "cannot be unambiguously attributed" in lim
            and "AMBIGUOUS_ASSET_ERROR" in lim
            for lim in evidence.evidence_limitations
        )

    def test_fallback_finds_in_window_error_during_newer_error_burst(self):
        db = _InMemoryDb()
        order_id = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
        created_dt = datetime(2027, 1, 1, 4, 31, 19, tzinfo=timezone.utc)
        with db.get_unit_of_work() as uow:
            uow.get_repository(PostgresOrderRepository).upsert(
                Order(
                    uuid=order_id,
                    provider_name="CRYPTO_DOT_COM",
                    ticker_symbol="CRO_USD",
                    price=Decimal("0.031050"),
                    quantity="32",
                    trade_action=TradeAction.BUY,
                    created_time=created_dt.timestamp(),
                    commit_hash="e2e628b3",
                    status=OrderStatus.REJECTED,
                )
            )
            incident_repo = uow.get_repository(PostgresRuntimeIncidentRepository)
            incident_repo.add_error_event(
                RuntimeErrorEvent(
                    id=uuid4(),
                    timestamp=created_dt + timedelta(seconds=2),
                    severity=Severity.CRITICAL,
                    component="trading.orders.order_manager",
                    error_type="RuntimeError",
                    message="BELOW_MIN_ORDER_SIZE",
                    asset="CRO_USD",
                    order_id=None,
                    exchange="CRYPTO_DOT_COM",
                    exchange_code=415,
                    commit_hash="e2e628b3",
                    metadata={
                        "order_quantity": "32",
                        "order_price": "0.031050",
                        "trade_action": "BUY",
                    },
                    fingerprint="fp-burst-target",
                )
            )
            for offset_minutes in range(30, 42):
                incident_repo.add_error_event(
                    RuntimeErrorEvent(
                        id=uuid4(),
                        timestamp=created_dt + timedelta(minutes=offset_minutes),
                        severity=Severity.ERROR,
                        component="trading.orders.order_manager",
                        error_type="RuntimeError",
                        message=f"BURST_NOISE_{offset_minutes}",
                        asset="CRO_USD",
                        order_id=None,
                        exchange="CRYPTO_DOT_COM",
                        fingerprint=f"fp-burst-noise-{offset_minutes}",
                    )
                )

        llm = FakeLlmAdapter([
            DecisionExplanation(
                summary="Found in-window rejection despite newer error burst.",
                causal_story="SQL window filter avoided truncation.",
                key_factors=["BELOW_MIN_ORDER_SIZE"],
            )
        ])
        graph = DecisionInvestigationGraph(llm=llm, db_manager=db).build()
        state = graph.invoke({
            "user_prompt": f"Why was {order_id} rejected?",
            "request": AgentRoute(
                intent=AgentIntent.DECISION_INVESTIGATION,
                references=AgentReferences(order_id=order_id),
            ),
        })

        evidence = state["evidence"]
        assert [e["message"] for e in evidence.runtime_errors] == [
            "BELOW_MIN_ORDER_SIZE"
        ]

    def test_build_evidence_filters_all_timeline_items_before_capping(self):
        anchor = datetime(2027, 1, 1, 4, 31, 19, tzinfo=timezone.utc)
        timeline_items = [
            {
                "timestamp": (anchor + timedelta(seconds=idx)).isoformat(),
                "category": "HEARTBEAT",
                "title": f"Routine tick {idx}",
                "summary": "No issue",
            }
            for idx in range(12)
        ]
        timeline_items.append({
            "timestamp": (anchor + timedelta(seconds=15)).isoformat(),
            "category": "ANOMALY",
            "title": "Starvation Detected",
            "summary": "CRO_USD had zero fills",
        })
        for idx in range(12):
            timeline_items.append({
                "timestamp": (anchor + timedelta(seconds=20 + idx)).isoformat(),
                "category": "ERROR",
                "title": f"Triggering Error {idx}",
                "summary": "Repeated failure",
            })

        result = BuildEvidenceNode()({
            "anchor_timestamp": anchor,
            "timeline_items": timeline_items,
        })

        triggering = result["evidence"].triggering_events
        assert len(triggering) == 10
        assert triggering[0]["title"] == "Starvation Detected"

    def test_mismatched_order_and_decision_omits_unrelated_decision_and_warns(self):
        db = _InMemoryDb()
        order_a = "11111111-1111-1111-1111-111111111111"
        order_b = "22222222-2222-2222-2222-222222222222"
        decision_a = "dec_order_a"
        decision_b = "dec_order_b"
        ts = datetime(2027, 1, 1, 4, 31, 19, tzinfo=timezone.utc).timestamp()

        with db.get_unit_of_work() as uow:
            uow.get_repository(PostgresOrderRepository).upsert(
                Order(
                    uuid=order_a,
                    provider_name="CRYPTO_DOT_COM",
                    ticker_symbol="CRO_USD",
                    price=Decimal("0.031050"),
                    quantity="32",
                    trade_action=TradeAction.BUY,
                    created_time=ts,
                    commit_hash="e2e628b3",
                    status=OrderStatus.REJECTED,
                    decision_id=decision_a,
                )
            )
            uow.get_repository(PostgresTradingDecisionRepository).save(
                TradingDecision(
                    decision_id=decision_b,
                    timestamp=ts + 60,
                    ticker_symbol="BTC_USD",
                    exchange="CRYPTO_DOT_COM",
                    trade_action=TradeAction.SELL,
                    status=DecisionStatus.EXECUTED,
                    commit_hash="e2e628b3",
                    winning_strategy="OtherStrategy",
                    resulting_order_id=order_b,
                    market_snapshot=MarketSnapshot(close_price=Decimal("90000")),
                    regime_snapshot=RegimeSnapshot(
                        regime="HIGH_VOLATILITY",
                        volatility=0.02,
                        trend_strength=0.5,
                        spread=0.0001,
                    ),
                    consensus_snapshot=ConsensusSnapshot(
                        action=TradeAction.SELL,
                        votes={"OtherStrategy": True},
                        weights={"OtherStrategy": 1.0},
                        factor=1.0,
                        quorum=True,
                        quorum_margin=0.2,
                        vote_ratio=1.0,
                        winning_strategy="OtherStrategy",
                    ),
                    sizing_snapshot=SizingSnapshot(
                        calculated_quantity=Decimal("0.01"),
                        min_quantity=Decimal("0.001"),
                        final_quantity=Decimal("0.01"),
                    ),
                    portfolio_snapshot=PortfolioSnapshot(
                        available_cash=Decimal("100"),
                        total_equity=Decimal("1000"),
                    ),
                    risk_evaluation=RiskEvaluation(passed=True),
                )
            )

        mock_decision_tool = MagicMock()
        mock_decision_tool.name = "inspect_trading_decision"
        mock_decision_tool.invoke.return_value = "UNRELATED_DECISION_B_TOOL_OUTPUT"

        llm = FakeLlmAdapter(
            structured_results=[
                DecisionExplanation(
                    summary="Order A investigated without mismatched decision B.",
                    causal_story="Only order A evidence retained.",
                    key_factors=["Order/decision mismatch"],
                )
            ],
            tools=[mock_decision_tool],
        )
        graph = DecisionInvestigationGraph(llm=llm, db_manager=db).build()
        state = graph.invoke({
            "user_prompt": f"Debug order {order_a} decision {decision_b}",
            "request": AgentRoute(
                intent=AgentIntent.DECISION_INVESTIGATION,
                references=AgentReferences(order_id=order_a, decision_id=decision_b),
            ),
        })

        mock_decision_tool.invoke.assert_not_called()
        prompt_sent = llm.structured_calls[0][1]
        assert "UNRELATED_DECISION_B_TOOL_OUTPUT" not in prompt_sent
        assert "UNRELATED_DECISION_B_TOOL_OUTPUT" not in state["explanation"].causal_story

        evidence = state["evidence"]
        assert evidence.order_id == order_a
        assert evidence.decision_summary is None
        assert evidence.decision_id == decision_a
        assert any(
            order_a in lim and decision_b in lim
            for lim in evidence.evidence_limitations
        )
        rendered = state["presentation"].blocks[0]["content"]
        assert "#### Evidence Limitations" in rendered
        assert order_a in rendered
        assert decision_b in rendered
        assert "UNRELATED_DECISION_B_TOOL_OUTPUT" not in rendered

    def test_load_timeline_prefers_order_anchor_over_approval_requested_at(self):
        order_anchor = datetime(2027, 1, 1, 4, 31, 19, tzinfo=timezone.utc)
        approval_time = datetime(2027, 1, 1, 16, 0, 0, tzinfo=timezone.utc)
        approval = AgentApprovalRequest(
            id="appr-unrelated",
            agent_action_id="act-unrelated",
            action_type=AgentActionType.CREATE_PROPOSAL,
            title="Unrelated approval",
            description="Later approval",
            base_commit="e2e628b3",
            asset="CRO_USD",
            status=ApprovalStatus.PENDING,
            requested_at=approval_time,
        )
        order = Order(
            uuid="order-anchor-test",
            provider_name="CRYPTO_DOT_COM",
            ticker_symbol="CRO_USD",
            price=Decimal("0.031050"),
            quantity="32",
            trade_action=TradeAction.BUY,
            created_time=order_anchor.timestamp(),
            commit_hash="e2e628b3",
            status=OrderStatus.REJECTED,
        )

        timeline_mock = MagicMock()
        timeline_mock.list_items.return_value = []
        node = LoadTimelineNode(timeline_projector=timeline_mock)

        node({
            "anchor_timestamp": order_anchor,
            "approval": approval,
            "order": order,
        })
        asset_calls = [
            call.kwargs
            for call in timeline_mock.list_items.call_args_list
            if call.kwargs.get("entity_type") == "ASSET"
        ]
        assert len(asset_calls) == 1
        assert asset_calls[0]["since"] == order_anchor - timedelta(minutes=5)
        assert asset_calls[0]["until"] == order_anchor + timedelta(minutes=5)

        timeline_mock.reset_mock()
        node({
            "anchor_timestamp": None,
            "approval": approval,
        })
        proposal_asset_calls = [
            call.kwargs
            for call in timeline_mock.list_items.call_args_list
            if call.kwargs.get("entity_type") == "ASSET"
        ]
        assert len(proposal_asset_calls) == 1
        assert proposal_asset_calls[0]["since"] == approval_time - timedelta(minutes=15)
        assert proposal_asset_calls[0]["until"] == approval_time + timedelta(minutes=2)

    def test_order_only_investigation_does_not_attach_unrelated_approval_from_timeline(self):
        db = _InMemoryDb()
        order_id = "f1f1f1f1-f1f1-f1f1-f1f1-f1f1f1f1f1f1"
        created_dt = datetime(2027, 1, 1, 4, 31, 19, tzinfo=timezone.utc)
        with db.get_unit_of_work() as uow:
            uow.get_repository(PostgresOrderRepository).upsert(
                Order(
                    uuid=order_id,
                    provider_name="CRYPTO_DOT_COM",
                    ticker_symbol="CRO_USD",
                    price=Decimal("0.031050"),
                    quantity="32",
                    trade_action=TradeAction.BUY,
                    created_time=created_dt.timestamp(),
                    commit_hash="e2e628b3",
                    status=OrderStatus.REJECTED,
                )
            )

        timeline_mock = MagicMock()
        timeline_mock.list_items.return_value = [
            {
                "id": "tl-unrelated-approval",
                "timestamp": created_dt.isoformat(),
                "category": "APPROVAL",
                "title": "Unrelated BTC proposal",
                "summary": "Adjust BTC_USD consensus",
                "metadata": {
                    "id": "appr-unrelated-btc",
                    "base_commit": "unrelated_commit_999",
                    "asset": "BTC_USD",
                    "proposed_change": {
                        "changes": [
                            {
                                "path": "assets.BTC_USD.consensus.buy",
                                "old_value": 0.5,
                                "new_value": 0.8,
                            }
                        ]
                    },
                },
            }
        ]
        vcs_mock = MagicMock()
        vcs_mock.resolve_commit_hash.return_value = "e2e628b3"
        vcs_mock.head.return_value = None
        vcs_mock.checkout.return_value = None

        llm = FakeLlmAdapter([
            DecisionExplanation(
                summary="Order investigated without unrelated approval.",
                causal_story="Only persisted order evidence used.",
                key_factors=["Order evidence"],
            )
        ])
        graph = DecisionInvestigationGraph(
            llm=llm,
            timeline_projector=timeline_mock,
            vcs=vcs_mock,
            db_manager=db,
        ).build()

        state = graph.invoke({
            "user_prompt": f"Debug order {order_id}",
            "request": AgentRoute(
                intent=AgentIntent.DECISION_INVESTIGATION,
                references=AgentReferences(order_id=order_id),
            ),
        })

        assert state["approval"] is None
        assert state["evidence"].configuration_changes == []
        assert state["evidence"].base_commit == "e2e628b3"
        vcs_mock.resolve_commit_hash.assert_called_once_with("e2e628b3")

    def test_resolve_commit_and_build_evidence_ignore_unrelated_approval_when_order_present(self):
        order = Order(
            uuid="order-exec-commit",
            provider_name="CRYPTO_DOT_COM",
            ticker_symbol="CRO_USD",
            price=Decimal("0.031050"),
            quantity="32",
            trade_action=TradeAction.BUY,
            created_time=datetime(2027, 1, 1, 4, 31, 19, tzinfo=timezone.utc).timestamp(),
            commit_hash="order_commit_111",
            status=OrderStatus.REJECTED,
        )
        approval = AgentApprovalRequest(
            id="appr-wrong-commit",
            agent_action_id="act-wrong",
            action_type=AgentActionType.CREATE_PROPOSAL,
            title="Wrong proposal",
            description="Unrelated proposal",
            base_commit="approval_commit_222",
            asset="BTC_USD",
            status=ApprovalStatus.PENDING,
            proposed_change={
                "changes": [
                    {
                        "path": "assets.BTC_USD.consensus.buy",
                        "old_value": 0.5,
                        "new_value": 0.9,
                    }
                ]
            },
        )
        refs = AgentReferences(order_id=order.uuid)

        vcs_mock = MagicMock()
        vcs_mock.resolve_commit_hash.return_value = "order_commit_111"
        vcs_mock.head.return_value = None
        vcs_mock.checkout.return_value = None

        ResolveCommitNode(vcs=vcs_mock)({
            "order": order,
            "approval": approval,
            "references": refs,
        })
        vcs_mock.resolve_commit_hash.assert_called_once_with("order_commit_111")

        result = BuildEvidenceNode()({
            "order": order,
            "approval": approval,
            "references": refs,
        })
        assert result["evidence"].configuration_changes == []
        assert result["evidence"].approval_id is None

    def test_unlinked_order_and_executed_decision_same_ticker_treated_as_unverified(self):
        db = _InMemoryDb()
        order_a = "a2a2a2a2-a2a2-a2a2-a2a2-a2a2a2a2a2a2"
        decision_b = "dec_unlinked_cro_executed"
        ts = datetime(2027, 1, 1, 4, 31, 19, tzinfo=timezone.utc).timestamp()

        with db.get_unit_of_work() as uow:
            uow.get_repository(PostgresOrderRepository).upsert(
                Order(
                    uuid=order_a,
                    provider_name="CRYPTO_DOT_COM",
                    ticker_symbol="CRO_USD",
                    price=Decimal("0.031050"),
                    quantity="32",
                    trade_action=TradeAction.BUY,
                    created_time=ts,
                    commit_hash="e2e628b3",
                    status=OrderStatus.REJECTED,
                    decision_id=None,
                )
            )
            uow.get_repository(PostgresTradingDecisionRepository).save(
                TradingDecision(
                    decision_id=decision_b,
                    timestamp=ts,
                    ticker_symbol="CRO_USD",
                    exchange="CRYPTO_DOT_COM",
                    trade_action=TradeAction.BUY,
                    status=DecisionStatus.EXECUTED,
                    commit_hash="e2e628b3",
                    winning_strategy="BreakoutBuy",
                    resulting_order_id=None,
                    market_snapshot=MarketSnapshot(close_price=Decimal("0.031050")),
                    regime_snapshot=RegimeSnapshot(
                        regime="LOW_VOLATILITY",
                        volatility=0.0006,
                        trend_strength=0.0,
                        spread=0.00032,
                    ),
                    consensus_snapshot=ConsensusSnapshot(
                        action=TradeAction.BUY,
                        votes={"BreakoutBuy": True},
                        weights={"BreakoutBuy": 1.0},
                        factor=1.0,
                        quorum=True,
                        quorum_margin=0.1,
                        vote_ratio=1.0,
                        winning_strategy="BreakoutBuy",
                    ),
                    sizing_snapshot=SizingSnapshot(
                        calculated_quantity=Decimal("32"),
                        min_quantity=Decimal("32"),
                        final_quantity=Decimal("32"),
                    ),
                    portfolio_snapshot=PortfolioSnapshot(
                        available_cash=Decimal("86.54"),
                        total_equity=Decimal("88.53"),
                    ),
                    risk_evaluation=RiskEvaluation(passed=True),
                )
            )

        llm = FakeLlmAdapter([
            DecisionExplanation(
                summary="Unlinked decision omitted.",
                causal_story="No linking IDs between order and decision.",
                key_factors=["Unverified link"],
            )
        ])
        graph = DecisionInvestigationGraph(llm=llm, db_manager=db).build()
        state = graph.invoke({
            "user_prompt": f"Debug order {order_a} decision {decision_b}",
            "request": AgentRoute(
                intent=AgentIntent.DECISION_INVESTIGATION,
                references=AgentReferences(order_id=order_a, decision_id=decision_b),
            ),
        })

        evidence = state["evidence"]
        assert evidence.decision_summary is None
        assert evidence.decision_id is None
        assert any(
            "linking identifier" in lim and order_a in lim and decision_b in lim
            for lim in evidence.evidence_limitations
        )



