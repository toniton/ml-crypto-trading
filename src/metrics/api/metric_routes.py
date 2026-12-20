from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from src.metrics.models.metric import MetricDefinition
from src.metrics.models.metric_query import MetricQuery
from src.metrics.models.metric_series import MetricSeries
from src.metrics.models.metric_type import AggregationType
from src.metrics.services.metric_service import MetricService

_MAX_GROUP_BY_KEYS = 4


def _series_to_json(series: MetricSeries) -> dict:
    return {
        "metric": series.name,
        "unit": series.unit,
        "interval": series.interval_seconds,
        "start": series.start_time.isoformat(),
        "end": series.end_time.isoformat(),
        "series": [
            {"timestamp": point.timestamp.isoformat(), "value": point.value}
            for point in series.points
        ],
    }


def _grouped_series_to_json(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        definition: MetricDefinition,
        interval: int,
        start: datetime,
        end: datetime,
        group_by: tuple[str, ...],
        series_list: list[MetricSeries],
) -> dict:
    return {
        "metric": definition.name,
        "unit": definition.unit,
        "interval": interval,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "group_by": list(group_by),
        "groups": [
            {
                "labels": dict(item.labels),
                "series": [
                    {"timestamp": point.timestamp.isoformat(), "value": point.value}
                    for point in item.points
                ],
            }
            for item in series_list
        ],
    }


def _parse_aggregation(value: Optional[str]) -> Optional[AggregationType]:
    if not value:
        return None
    try:
        return AggregationType(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Unknown aggregation: {value}") from exc


def _parse_labels(label_params: Optional[list[str]]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    if not label_params:
        return parsed
    for item in label_params:
        key, sep, value = item.partition(":")
        clean_key = key.strip()
        clean_value = value.strip()
        if not sep or not clean_key or not clean_value:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid label filter '{item}'. Expected 'key:value'.",
            )
        parsed[clean_key] = clean_value
    return parsed


def _parse_group_by(group_by_params: Optional[list[str]]) -> tuple[str, ...]:
    if not group_by_params:
        return ()
    keys: list[str] = []
    seen: set[str] = set()
    for raw_item in group_by_params:
        for part in raw_item.split(","):
            clean_key = part.strip()
            if not clean_key:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid group_by parameter. Expected non-empty label key.",
                )
            if clean_key not in seen:
                seen.add(clean_key)
                keys.append(clean_key)
    if len(keys) > _MAX_GROUP_BY_KEYS:
        raise HTTPException(
            status_code=400,
            detail=f"Too many group_by keys ({len(keys)}). Maximum allowed is {_MAX_GROUP_BY_KEYS}.",
        )
    return tuple(keys)


def create_metric_router(metric_service: MetricService) -> APIRouter:
    router = APIRouter()

    @router.get("/metrics")
    def list_metrics():
        return {"metrics": sorted(metric_service.registered_names())}

    @router.get("/metrics/{metric_name}")
    def get_metric(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            metric_name: str,
            start: Optional[datetime] = None,
            end: Optional[datetime] = None,
            interval: int = 60,
            aggregation: Optional[str] = None,
            label: Optional[list[str]] = Query(default=None),
            group_by: Optional[list[str]] = Query(default=None),
    ):
        parsed_aggregation = _parse_aggregation(aggregation)
        parsed_labels = _parse_labels(label)
        parsed_group_by = _parse_group_by(group_by)

        if parsed_group_by:
            definition = metric_service.get_definition(metric_name)
            if definition is None:
                raise HTTPException(status_code=404, detail=f"Unknown metric: {metric_name}")
            resolved_end = end or datetime.now(timezone.utc)
            resolved_start = start or datetime.fromtimestamp(0, tz=timezone.utc)
            query = MetricQuery(
                metric_names=(metric_name,),
                start_time=resolved_start,
                end_time=resolved_end,
                interval_seconds=interval,
                aggregation=parsed_aggregation,
                labels=parsed_labels,
                group_by=parsed_group_by,
            )
            series_list = metric_service.query(query)
            return _grouped_series_to_json(
                definition, interval, resolved_start, resolved_end, parsed_group_by, series_list
            )

        query = MetricQuery(
            metric_names=(metric_name,),
            start_time=start,
            end_time=end,
            interval_seconds=interval,
            aggregation=parsed_aggregation,
            labels=parsed_labels,
        )
        series = metric_service.query(query)
        if not series:
            raise HTTPException(status_code=404, detail=f"Unknown metric: {metric_name}")
        return _series_to_json(series[0])

    return router
