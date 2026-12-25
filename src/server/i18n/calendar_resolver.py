from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.server.i18n.api_error import LocalizedHttpException


@dataclass(frozen=True)
class CalendarWindow:
    """UTC half-open [start_utc, end_utc) range covering local calendar dates."""

    start_date: date
    end_date: date
    start_utc: datetime
    end_utc: datetime
    tz: tzinfo


class CalendarBoundaryResolver:
    """Resolves timezone- and week-start-aware UTC boundaries for calendar queries."""

    DEFAULT_WEEK_START = 1  # Monday, matching legacy API behavior (0=Sun..6=Sat).

    @staticmethod
    def parse_timezone(tz_name: Optional[str] = None) -> tzinfo:
        """Validate and return an IANA ZoneInfo or UTC when omitted."""
        if tz_name is None or not tz_name.strip():
            return timezone.utc
        cleaned = tz_name.strip()
        if cleaned.upper() in ("UTC", "Z", "ETC/UTC"):
            return timezone.utc
        try:
            return ZoneInfo(cleaned)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise LocalizedHttpException(
                status_code=422,
                error_code="INVALID_TIMEZONE",
                detail=f"Invalid IANA timezone: '{cleaned}'.",
                error_params={"timezone": cleaned},
            ) from exc

    @staticmethod
    def validate_week_start(week_start: int) -> int:
        """Validate JS-style week start (0=Sunday .. 6=Saturday)."""
        if week_start < 0 or week_start > 6:
            raise LocalizedHttpException(
                status_code=422,
                error_code="INVALID_WEEK_START",
                detail="week_start must be between 0 (Sunday) and 6 (Saturday).",
                error_params={"week_start": week_start},
            )
        return week_start

    @staticmethod
    def to_js_weekday(target: date) -> int:
        """Convert Python date.weekday() (Mon=0..Sun=6) to JS weekday (Sun=0..Sat=6)."""
        return (target.weekday() + 1) % 7

    @classmethod
    def day_window(cls, target: date, tz_name: Optional[str] = None) -> CalendarWindow:
        """Compute the exact UTC [start_utc, end_utc) interval for one local day."""
        zone = cls.parse_timezone(tz_name)
        start_utc = datetime.combine(target, time.min, tzinfo=zone).astimezone(
            timezone.utc
        )
        end_utc = datetime.combine(
            target + timedelta(days=1), time.min, tzinfo=zone
        ).astimezone(timezone.utc)
        return CalendarWindow(
            start_date=target,
            end_date=target,
            start_utc=start_utc,
            end_utc=end_utc,
            tz=zone,
        )

    @classmethod
    def week_window(
        cls,
        target: date,
        tz_name: Optional[str] = None,
        week_start: int = DEFAULT_WEEK_START,
    ) -> CalendarWindow:
        """Compute the exact UTC [start_utc, end_utc) interval for one local week."""
        validated_start = cls.validate_week_start(week_start)
        zone = cls.parse_timezone(tz_name)
        offset = (cls.to_js_weekday(target) - validated_start) % 7
        start_date = target - timedelta(days=offset)
        end_date = start_date + timedelta(days=6)
        start_utc = datetime.combine(start_date, time.min, tzinfo=zone).astimezone(
            timezone.utc
        )
        end_utc = datetime.combine(
            end_date + timedelta(days=1), time.min, tzinfo=zone
        ).astimezone(timezone.utc)
        return CalendarWindow(
            start_date=start_date,
            end_date=end_date,
            start_utc=start_utc,
            end_utc=end_utc,
            tz=zone,
        )

    @classmethod
    def date_range_window(
        cls,
        start_date: date,
        end_date_exclusive: date,
        tz_name: Optional[str] = None,
    ) -> CalendarWindow:
        """Compute UTC bounds covering [start_date, end_date_exclusive) in tz_name."""
        zone = cls.parse_timezone(tz_name)
        start_utc = datetime.combine(start_date, time.min, tzinfo=zone).astimezone(
            timezone.utc
        )
        end_utc = datetime.combine(
            end_date_exclusive, time.min, tzinfo=zone
        ).astimezone(timezone.utc)
        return CalendarWindow(
            start_date=start_date,
            end_date=end_date_exclusive - timedelta(days=1),
            start_utc=start_utc,
            end_utc=end_utc,
            tz=zone,
        )

    @staticmethod
    def local_date(timestamp_seconds: float, zone: tzinfo) -> date:
        """Map a UTC epoch timestamp in seconds to a calendar date in zone."""
        return datetime.fromtimestamp(timestamp_seconds, tz=zone).date()

    @staticmethod
    def server_timezone_name() -> str:
        """Return the host runtime timezone name or UTC offset fallback."""
        local_tz = datetime.now().astimezone().tzinfo
        if isinstance(local_tz, ZoneInfo):
            return local_tz.key
        if local_tz is None:
            return "UTC"
        tz_key = local_tz.tzname(datetime.now())
        return tz_key or "UTC"
