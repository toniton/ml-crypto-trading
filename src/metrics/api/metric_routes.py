from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from src.metrics.models.metric_query import MetricQuery
from src.metrics.models.metric_series import MetricSeries
from src.metrics.models.metric_type import AggregationType
from src.metrics.services.metric_service import MetricService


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


def create_metric_router(metric_service: MetricService) -> APIRouter:
    router = APIRouter()

    @router.get("/metrics")
    def list_metrics():
        return {"metrics": sorted(metric_service.registered_names())}

    @router.get("/metrics/{metric_name}")
    def get_metric(
            metric_name: str,
            start: Optional[datetime] = None,
            end: Optional[datetime] = None,
            interval: int = 60,
            aggregation: Optional[str] = None,
            label: Optional[list[str]] = Query(default=None),
    ):
        query = MetricQuery(
            metric_names=(metric_name,),
            start_time=start,
            end_time=end,
            interval_seconds=interval,
            aggregation=_parse_aggregation(aggregation),
            labels=_parse_labels(label),
        )
        series = metric_service.query(query)
        if not series:
            raise HTTPException(status_code=404, detail=f"Unknown metric: {metric_name}")
        return _series_to_json(series[0])

    return router
