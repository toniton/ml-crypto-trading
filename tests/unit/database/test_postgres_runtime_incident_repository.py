from datetime import datetime, timedelta, timezone
from uuid import uuid4
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from src.agent.runtime_debug.models import (
    ConfidenceLevel,
    DebugDiagnosis,
    DebugSuggestion,
    ErrorCategory,
    IncidentStatus,
    RiskLevel,
    RuntimeErrorEvent,
    RuntimeIncident,
)
from src.core.severity import Severity
from src.database.repositories.providers.postgres_runtime_incident_repository import (
    PostgresRuntimeIncidentRepository,
)
from src.database.sqlalchemy_database_manager import SqlAlchemyDatabaseManager


def setup_in_memory_db():
    engine = create_engine("sqlite:///:memory:")
    SqlAlchemyDatabaseManager.BaseTableModel.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    return session_factory()


def test_save_and_get_incident():
    session = setup_in_memory_db()
    repo = PostgresRuntimeIncidentRepository(database_session=session)

    incident = RuntimeIncident(
        id=uuid4(),
        fingerprint="fp-test-1",
        status=IncidentStatus.DETECTED,
        category=ErrorCategory.EXCHANGE_VALIDATION,
        severity=Severity.ERROR,
        component="trading.orders.order_manager",
        asset="BTC_USD",
        exchange="CRYPTO_DOT_COM",
        first_seen=datetime.now(timezone.utc),
        last_seen=datetime.now(timezone.utc),
        occurrence_count=1,
    )

    repo.save(incident)
    fetched = repo.get(str(incident.id))

    assert fetched is not None
    assert fetched.id == incident.id
    assert fetched.fingerprint == "fp-test-1"
    assert fetched.category == ErrorCategory.EXCHANGE_VALIDATION


def test_get_by_fingerprint_with_status_filter():
    session = setup_in_memory_db()
    repo = PostgresRuntimeIncidentRepository(database_session=session)

    incident = RuntimeIncident(
        id=uuid4(),
        fingerprint="fp-dedupe",
        status=IncidentStatus.DETECTED,
        category=ErrorCategory.EXCHANGE_VALIDATION,
        severity=Severity.ERROR,
        component="trading.orders.order_manager",
        asset="BTC_USD",
        first_seen=datetime.now(timezone.utc),
        last_seen=datetime.now(timezone.utc),
    )
    repo.save(incident)

    found = repo.get_by_fingerprint("fp-dedupe", status_filter=[IncidentStatus.DETECTED])
    assert found is not None
    assert found.id == incident.id

    not_found = repo.get_by_fingerprint("fp-dedupe", status_filter=[IncidentStatus.RESOLVED])
    assert not_found is None


def test_add_and_get_error_events():
    session = setup_in_memory_db()
    repo = PostgresRuntimeIncidentRepository(database_session=session)

    incident = RuntimeIncident(
        id=uuid4(),
        fingerprint="fp-events",
        status=IncidentStatus.DETECTED,
        category=ErrorCategory.EXCHANGE_VALIDATION,
        severity=Severity.ERROR,
        component="trading.orders.order_manager",
    )
    repo.save(incident)

    event1 = RuntimeErrorEvent(
        id=uuid4(),
        incident_id=incident.id,
        severity=Severity.ERROR,
        component="trading.orders.order_manager",
        error_type="RuntimeError",
        message="Invalid quantity format",
        fingerprint="fp-events",
    )
    repo.add_error_event(event1)

    events = repo.get_error_events(incident.id)
    assert len(events) == 1
    assert events[0].id == event1.id
    assert events[0].message == "Invalid quantity format"


def test_update_diagnosis_and_suggestion():
    session = setup_in_memory_db()
    repo = PostgresRuntimeIncidentRepository(database_session=session)

    incident = RuntimeIncident(
        id=uuid4(),
        fingerprint="fp-diag",
        status=IncidentStatus.DETECTED,
        category=ErrorCategory.EXCHANGE_VALIDATION,
        severity=Severity.ERROR,
        component="trading.orders.order_manager",
    )
    repo.save(incident)

    diag = DebugDiagnosis(
        summary="Quantity not normalized",
        suspected_component="order_manager",
        suspected_root_cause="precision",
        confidence=ConfidenceLevel.CONFIRMED,
    )
    repo.update_diagnosis(incident.id, diag, ConfidenceLevel.CONFIRMED.value)

    fetched = repo.get(str(incident.id))
    assert fetched.status == IncidentStatus.DIAGNOSED
    assert fetched.diagnosis.summary == "Quantity not normalized"

    sugg = DebugSuggestion(
        summary="Fix lot size",
        root_cause="precision",
        affected_component="order_manager",
        proposed_change="quantize",
        rationale="Crypto.com rules",
        risk=RiskLevel.MEDIUM,
    )
    repo.update_suggestion(incident.id, sugg, IncidentStatus.SUGGESTION_READY)

    fetched_after_sugg = repo.get(str(incident.id))
    assert fetched_after_sugg.status == IncidentStatus.SUGGESTION_READY
    assert fetched_after_sugg.suggestion.summary == "Fix lot size"


def test_list_active_incidents_paginated_and_excludes_error_events():
    session = setup_in_memory_db()
    repo = PostgresRuntimeIncidentRepository(database_session=session)

    for idx in range(3):
        inc = RuntimeIncident(
            id=uuid4(),
            fingerprint=f"fp-page-{idx}",
            status=IncidentStatus.DETECTED,
            category=ErrorCategory.EXCHANGE_VALIDATION,
            severity=Severity.CRITICAL,
            component="trading.orders.order_manager",
        )
        repo.save(inc)
        repo.add_error_event(
            RuntimeErrorEvent(
                id=uuid4(),
                incident_id=inc.id,
                severity=Severity.CRITICAL,
                component="trading.orders.order_manager",
                error_type="RuntimeError",
                message="err",
                fingerprint=f"fp-page-{idx}",
            )
        )

    page = repo.list_active_incidents(limit=2, offset=0)
    assert len(page) == 2
    assert all(inc.error_events == [] for inc in page)

    detail = repo.get(str(page[0].id))
    assert detail is not None
    assert len(detail.error_events) == 1


def test_get_error_events_by_order_id_filters_and_orders_desc():
    session = setup_in_memory_db()
    repo = PostgresRuntimeIncidentRepository(database_session=session)
    base_ts = datetime(2027, 1, 1, 4, 31, 21, tzinfo=timezone.utc)
    target_order_id = "c952daf7-67f0-4b35-8327-beb8c2924a19"

    older = RuntimeErrorEvent(
        id=uuid4(),
        timestamp=base_ts,
        severity=Severity.CRITICAL,
        component="trading.orders.order_manager",
        error_type="RuntimeError",
        message="FIRST_ERROR",
        order_id=target_order_id,
        asset="CRO_USD",
        exchange="CRYPTO_DOT_COM",
        exchange_code=415,
        fingerprint="fp-order-1",
    )
    newer = RuntimeErrorEvent(
        id=uuid4(),
        timestamp=base_ts + timedelta(seconds=10),
        severity=Severity.CRITICAL,
        component="trading.orders.order_manager",
        error_type="RuntimeError",
        message="BELOW_MIN_ORDER_SIZE",
        order_id=target_order_id,
        asset="CRO_USD",
        exchange="CRYPTO_DOT_COM",
        exchange_code=415,
        fingerprint="fp-order-2",
    )
    other = RuntimeErrorEvent(
        id=uuid4(),
        timestamp=base_ts + timedelta(seconds=20),
        severity=Severity.CRITICAL,
        component="trading.orders.order_manager",
        error_type="RuntimeError",
        message="OTHER_ORDER_ERROR",
        order_id="00000000-0000-0000-0000-000000000000",
        asset="CRO_USD",
        exchange="CRYPTO_DOT_COM",
        fingerprint="fp-order-3",
    )
    repo.add_error_event(older)
    repo.add_error_event(newer)
    repo.add_error_event(other)

    events = repo.get_error_events_by_order_id(target_order_id)
    assert [e.message for e in events] == ["BELOW_MIN_ORDER_SIZE", "FIRST_ERROR"]


def test_get_recent_error_events_filters_time_window_before_limit():
    session = setup_in_memory_db()
    repo = PostgresRuntimeIncidentRepository(database_session=session)
    anchor_ts = datetime(2027, 1, 1, 4, 31, 19, tzinfo=timezone.utc)

    repo.add_error_event(
        RuntimeErrorEvent(
            id=uuid4(),
            timestamp=anchor_ts - timedelta(minutes=10),
            severity=Severity.ERROR,
            component="trading.orders.order_manager",
            error_type="RuntimeError",
            message="TOO_OLD",
            asset="CRO_USD",
            exchange="CRYPTO_DOT_COM",
            fingerprint="fp-old",
        )
    )
    repo.add_error_event(
        RuntimeErrorEvent(
            id=uuid4(),
            timestamp=anchor_ts + timedelta(seconds=2),
            severity=Severity.CRITICAL,
            component="trading.orders.order_manager",
            error_type="RuntimeError",
            message="IN_WINDOW_MATCH",
            asset="CRO_USD",
            exchange="CRYPTO_DOT_COM",
            exchange_code=415,
            fingerprint="fp-in-window",
        )
    )
    for offset_minutes in range(30, 45):
        repo.add_error_event(
            RuntimeErrorEvent(
                id=uuid4(),
                timestamp=anchor_ts + timedelta(minutes=offset_minutes),
                severity=Severity.ERROR,
                component="trading.orders.order_manager",
                error_type="RuntimeError",
                message=f"NEWER_BURST_{offset_minutes}",
                asset="CRO_USD",
                exchange="CRYPTO_DOT_COM",
                fingerprint=f"fp-burst-{offset_minutes}",
            )
        )

    events = repo.get_recent_error_events(
        asset="CRO_USD",
        exchange="CRYPTO_DOT_COM",
        limit=10,
        since=anchor_ts - timedelta(minutes=5),
        until=anchor_ts + timedelta(minutes=5),
    )

    assert [e.message for e in events] == ["IN_WINDOW_MATCH"]

