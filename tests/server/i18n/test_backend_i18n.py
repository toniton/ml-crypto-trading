from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from src.agent.monitoring.starvation_watchdog import (
    TradingActivityAnomalyDetectedEvent,
)
from src.database.repositories.mappers.timeline_db_vs_entity_mapper import (
    TimelineDBVSEntityMapper,
)
from src.events.agent_events import AgentApprovalRequestedEvent
from src.events.message_event_bus import MessageEventBus
from src.server.i18n import (
    ApiErrorFormatter,
    CalendarBoundaryResolver,
    LanguageInstructionBuilder,
    LocaleContext,
    LocaleResolver,
    LocalizedHttpException,
)
from src.server.timeline_projector import TimelineProjector
from src.timeline.timeline_models import TimelineCategory, TimelineItem
from src.core.severity import Severity
from src.vcs.application.events import RefChangedEvent


class TestLocaleResolver:
    """Unit tests for BCP-47 locale resolution and LocaleContext scoping."""

    def test_exact_supported_match_wins(self) -> None:
        result = LocaleResolver.resolve(accept_language="fr-CA,en-US;q=0.8")
        assert result == "fr-CA"

    def test_quality_weight_ordering(self) -> None:
        result = LocaleResolver.resolve(accept_language="sv-SE;q=0.5,ar-AE;q=0.9,en;q=0.4")
        assert result == "ar-AE"

    def test_language_prefix_fallback(self) -> None:
        assert LocaleResolver.resolve(accept_language="sv") == "sv-SE"
        assert LocaleResolver.resolve(accept_language="zh-Hans-CN") == "zh-CN"
        assert LocaleResolver.resolve(accept_language="hi") == "hi-IN"
        assert LocaleResolver.resolve(accept_language="de-AT") == "de-DE"
        assert LocaleResolver.resolve(accept_language="es-MX") == "es-ES"
        assert LocaleResolver.resolve(accept_language="it-CH") == "it-IT"
        assert LocaleResolver.resolve(accept_language="ar") == "ar-SA"
        assert LocaleResolver.resolve(accept_language="en-GB") == "en-US"

    def test_explicit_locale_overrides_header(self) -> None:
        result = LocaleResolver.resolve(accept_language="de-DE", explicit_locale="en-NG")
        assert result == "en-NG"

    def test_unsupported_falls_back_to_en_us(self) -> None:
        result = LocaleResolver.resolve(accept_language="xx-YY,zz;q=0.9")
        assert result == "en-US"

    def test_locale_context_scope_restores_previous(self) -> None:
        assert LocaleContext.current() == "en-US"
        with LocaleContext.scope("ar-SA"):
            assert LocaleContext.current() == "ar-SA"
            with LocaleContext.scope("sv-SE"):
                assert LocaleContext.current() == "sv-SE"
            assert LocaleContext.current() == "ar-SA"
        assert LocaleContext.current() == "en-US"


class TestApiErrorFormatter:
    """Unit tests for structured API error formatting."""

    def test_localized_exception_payload_preserves_detail(self) -> None:
        exc = LocalizedHttpException(
            status_code=422,
            error_code="INVALID_DATE",
            detail="Invalid date.",
            error_params={"year": 2026, "month": 13, "day": 1},
        )
        response = ApiErrorFormatter.format_localized(exc)
        assert response.status_code == 422
        assert b'"detail":"Invalid date."' in response.body
        assert b'"error_code":"INVALID_DATE"' in response.body
        assert b'"month":13' in response.body


class TestCalendarBoundaryResolver:
    """Unit tests for timezone and week-start UTC boundary computation."""

    def test_dst_spring_forward_day_is_23_hours_in_new_york(self) -> None:
        # US spring forward in 2026 is March 8.
        window = CalendarBoundaryResolver.day_window(date(2026, 3, 8), "America/New_York")
        duration_hours = (window.end_utc - window.start_utc).total_seconds() / 3600
        assert duration_hours == 23.0

    def test_dst_fall_back_day_is_25_hours_in_stockholm(self) -> None:
        # EU fall back in 2026 is October 25.
        window = CalendarBoundaryResolver.day_window(date(2026, 10, 25), "Europe/Stockholm")
        duration_hours = (window.end_utc - window.start_utc).total_seconds() / 3600
        assert duration_hours == 25.0

    def test_week_window_respects_sunday_and_monday_start(self) -> None:
        # 2026-12-25 is a Friday.
        mon_window = CalendarBoundaryResolver.week_window(date(2026, 12, 25), "UTC", week_start=1)
        sun_window = CalendarBoundaryResolver.week_window(date(2026, 12, 25), "UTC", week_start=0)
        sat_window = CalendarBoundaryResolver.week_window(date(2026, 12, 25), "UTC", week_start=6)
        assert mon_window.start_date == date(2026, 12, 21)
        assert mon_window.end_date == date(2026, 12, 27)
        assert sun_window.start_date == date(2026, 12, 20)
        assert sun_window.end_date == date(2026, 12, 26)
        assert sat_window.start_date == date(2026, 12, 19)
        assert sat_window.end_date == date(2026, 12, 25)

    def test_invalid_timezone_raises_localized_422(self) -> None:
        with pytest.raises(LocalizedHttpException) as exc_info:
            CalendarBoundaryResolver.parse_timezone("Mars/Olympus")
        assert exc_info.value.status_code == 422
        assert exc_info.value.error_code == "INVALID_TIMEZONE"

    def test_local_date_maps_utc_timestamp_to_zone(self) -> None:
        # 2026-12-25 02:00 UTC is 2026-12-24 21:00 in America/New_York.
        ts = datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc).timestamp()
        assert CalendarBoundaryResolver.local_date(ts, ZoneInfo("America/New_York")) == date(
            2026, 12, 24
        )
        assert CalendarBoundaryResolver.local_date(ts, ZoneInfo("Asia/Riyadh")) == date(
            2026, 12, 25
        )


class TestLanguageInstructionBuilder:
    """Unit tests for LLM response-language prompt injection."""

    def test_english_returns_empty_instruction(self) -> None:
        assert LanguageInstructionBuilder.build(None) == ""
        assert LanguageInstructionBuilder.build("en") == ""
        assert LanguageInstructionBuilder.build("en-US") == ""
        assert LanguageInstructionBuilder.build("en-IN") == ""
        assert LanguageInstructionBuilder.build("en-NG") == ""

    def test_non_english_includes_display_name_and_invariants(self) -> None:
        instruction = LanguageInstructionBuilder.build("ar-SA")
        assert "Arabic (Saudi Arabia)" in instruction
        assert "ar-SA" in instruction
        assert "BTC_USD" in instruction

    def test_append_to_prompt_preserves_english_prompt_exactly(self) -> None:
        base = "System prompt."
        assert LanguageInstructionBuilder.append_to_prompt(base, "en-CA") == base


class TestTimelineI18nMapping:
    """Unit tests for TimelineItem structured i18n persistence and projection."""

    def test_db_mapper_round_trips_i18n_without_leaking_metadata(self) -> None:
        item = TimelineItem(
            timeline_id="tl-1",
            timestamp="2026-12-25T05:00:00+00:00",
            category=TimelineCategory.VCS,
            severity=Severity.INFO,
            title="VCS Updated: main",
            summary="Ref main pointed to commit abcdef12",
            title_key="events.vcsUpdated.title",
            summary_key="events.vcsUpdated.summary",
            message_params={"ref": "main", "commitShort": "abcdef12"},
            metadata={"ref": "main"},
        )
        dao = TimelineDBVSEntityMapper.map_to_db(item)
        assert "_i18n" in dao.metadata_
        restored = TimelineDBVSEntityMapper.map_to_entity(dao)
        assert restored.title_key == "events.vcsUpdated.title"
        assert restored.summary_key == "events.vcsUpdated.summary"
        assert restored.message_params == {"ref": "main", "commitShort": "abcdef12"}
        assert "_i18n" not in restored.metadata
        assert restored.metadata == {"ref": "main"}

    def test_timeline_projector_emits_i18n_keys_and_english_fallbacks(self) -> None:
        bus = MessageEventBus()
        projector = TimelineProjector(event_bus=bus)
        projector.subscribe()
        try:
            bus.publish(RefChangedEvent(ref="main", commit_hash="1234567890abcdef"))
            bus.publish(
                TradingActivityAnomalyDetectedEvent(
                    asset="BTC_USD",
                    anomaly_kind="NO_ORDERS",
                    threshold=3600.0,
                )
            )
            bus.publish(
                AgentApprovalRequestedEvent(
                    approval_id="appr-1",
                    approval_payload={"title": "Raise stop loss", "description": "Lower risk"},
                )
            )
            items = projector.list_items(limit=10)
            keys = {item["title_key"] for item in items}
            assert "events.vcsUpdated.title" in keys
            assert "events.anomaly.title" in keys
            assert "events.approvalRequested.title" in keys
            vcs_item = next(i for i in items if i["title_key"] == "events.vcsUpdated.title")
            assert vcs_item["title"] == "VCS Updated: main"
            assert vcs_item["message_params"]["commitShort"] == "12345678"
        finally:
            projector.close()
