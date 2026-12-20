from __future__ import annotations

from dataclasses import field
from datetime import datetime

from pydantic.dataclasses import dataclass

from src.database.tenant_context import TenantContext


@dataclass(frozen=True)
class MetricSample:
    metric_id: str
    timestamp: datetime
    value: float
    labels: dict[str, str] = field(default_factory=dict)
    user_id: str = field(default_factory=TenantContext.get_current_tenant_id)
