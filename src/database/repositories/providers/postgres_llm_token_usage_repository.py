from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, List, Optional

from sqlalchemy import and_, func, or_

from src.database.dao.llm_token_usage_dao import LlmTokenUsageDao
from src.database.repositories.llm_token_usage_repository import LlmTokenUsageRepository
from src.database.tenant_context import TenantContext
from src.entities.llm_token_budget import (
    CostEstimate,
    ExtractedTokenUsage,
    LlmTokenUsageRecord,
    WindowUsageTotals,
)


class PostgresLlmTokenUsageRepository(LlmTokenUsageRepository):
    """SQLAlchemy repository for tenant-scoped LLM reservation and usage ledger."""

    @staticmethod
    def _dao_to_entity(dao: LlmTokenUsageDao) -> LlmTokenUsageRecord:
        return LlmTokenUsageRecord(
            id=dao.id,
            reservation_id=dao.reservation_id,
            request_id=dao.request_id,
            model_id=dao.model_id,
            provider=dao.provider,
            caller_source=dao.caller_source,
            agent_name=dao.agent_name,
            workflow=dao.workflow,
            operation=dao.operation,
            status=dao.status,  # type: ignore[arg-type]
            input_tokens=dao.input_tokens,
            output_tokens=dao.output_tokens,
            cached_input_tokens=dao.cached_input_tokens,
            reasoning_tokens=dao.reasoning_tokens,
            total_tokens=dao.total_tokens,
            estimated_cost=(
                Decimal(str(dao.estimated_cost))
                if dao.estimated_cost is not None
                else None
            ),
            currency=dao.currency,
            pricing_version=dao.pricing_version,
            is_estimated=bool(dao.is_estimated),
            expires_at=dao.expires_at,
            created_timestamp=dao.created_timestamp,
            last_updated_timestamp=dao.last_updated_timestamp,
        )

    def _query_for_tenant(self):
        tenant_id = TenantContext.get_current_tenant_id()
        return self.database_session.query(LlmTokenUsageDao).filter(
            LlmTokenUsageDao.user_id == tenant_id
        )

    def save(self, entity: LlmTokenUsageRecord) -> LlmTokenUsageRecord:
        return self.create_reservation(entity)

    def get(self, entity_id: str) -> Optional[LlmTokenUsageRecord]:
        dao = (
            self._query_for_tenant()
            .filter(LlmTokenUsageDao.reservation_id == entity_id)
            .first()
        )
        return self._dao_to_entity(dao) if dao is not None else None

    def update(self, entity_id: str, entity: LlmTokenUsageRecord) -> LlmTokenUsageRecord:
        updated = self.finalize_reservation(
            reservation_id=entity_id,
            status=entity.status,
            usage=ExtractedTokenUsage(
                input_tokens=entity.input_tokens,
                output_tokens=entity.output_tokens,
                cached_input_tokens=entity.cached_input_tokens,
                reasoning_tokens=entity.reasoning_tokens,
                total_tokens=entity.total_tokens,
                is_estimated=entity.is_estimated,
            ),
            cost=CostEstimate(
                estimated_cost=entity.estimated_cost,
                currency=entity.currency,
                pricing_version=entity.pricing_version,
            ),
        )
        return updated or entity

    def upsert(self, entity: LlmTokenUsageRecord) -> None:
        existing = self.get(entity.reservation_id)
        if existing is None:
            self.create_reservation(entity)
        else:
            self.update(entity.reservation_id, entity)

    def get_all(self) -> List[LlmTokenUsageRecord]:
        daos = (
            self._query_for_tenant()
            .order_by(LlmTokenUsageDao.created_timestamp.desc())
            .all()
        )
        return [self._dao_to_entity(dao) for dao in daos]

    def create_reservation(self, record: LlmTokenUsageRecord) -> LlmTokenUsageRecord:
        dao = LlmTokenUsageDao(
            reservation_id=record.reservation_id,
            request_id=record.request_id,
            model_id=record.model_id,
            provider=record.provider,
            caller_source=record.caller_source,
            agent_name=record.agent_name,
            workflow=record.workflow,
            operation=record.operation,
            status=record.status,
            input_tokens=record.input_tokens,
            output_tokens=record.output_tokens,
            cached_input_tokens=record.cached_input_tokens,
            reasoning_tokens=record.reasoning_tokens,
            total_tokens=record.total_tokens,
            estimated_cost=record.estimated_cost,
            currency=record.currency,
            pricing_version=record.pricing_version,
            is_estimated=record.is_estimated,
            expires_at=record.expires_at,
        )
        self.database_session.add(dao)
        self.database_session.flush()
        return self._dao_to_entity(dao)

    def finalize_reservation(
            self,
            reservation_id: str,
            status: str,
            usage: ExtractedTokenUsage,
            cost: CostEstimate,
    ) -> Optional[LlmTokenUsageRecord]:
        dao = (
            self._query_for_tenant()
            .filter(LlmTokenUsageDao.reservation_id == reservation_id)
            .first()
        )
        if dao is None:
            return None

        # Idempotent guard: finalized rows must never be overwritten or double-counted.
        if dao.status in ("completed", "failed"):
            return self._dao_to_entity(dao)

        dao.status = status
        dao.input_tokens = max(0, int(usage.input_tokens))
        dao.output_tokens = max(0, int(usage.output_tokens))
        dao.cached_input_tokens = max(0, int(usage.cached_input_tokens))
        dao.reasoning_tokens = max(0, int(usage.reasoning_tokens))
        dao.total_tokens = max(0, int(usage.total_tokens))
        dao.estimated_cost = cost.estimated_cost
        dao.currency = cost.currency
        dao.pricing_version = cost.pricing_version
        dao.is_estimated = usage.is_estimated
        dao.expires_at = None
        self.database_session.flush()
        return self._dao_to_entity(dao)

    def expire_stale_reservations(self, now: datetime) -> int:
        count = (
            self._query_for_tenant()
            .filter(
                and_(
                    LlmTokenUsageDao.status == "reserved",
                    LlmTokenUsageDao.expires_at.isnot(None),
                    LlmTokenUsageDao.expires_at <= now,
                )
            )
            .update(
                {
                    "status": "expired",
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cached_input_tokens": 0,
                    "reasoning_tokens": 0,
                    "total_tokens": 0,
                    "estimated_cost": Decimal("0"),
                },
                synchronize_session=False,
            )
        )
        self.database_session.flush()
        return int(count or 0)

    def sum_window_usage(
            self,
            model_id: Optional[str],
            window_start: datetime,
            now: datetime,
    ) -> WindowUsageTotals:
        active_reservation = and_(
            LlmTokenUsageDao.status == "reserved",
            or_(LlmTokenUsageDao.expires_at.is_(None), LlmTokenUsageDao.expires_at > now),
        )
        countable_status = or_(
            LlmTokenUsageDao.status.in_(["completed", "failed"]),
            active_reservation,
        )
        filters = [
            LlmTokenUsageDao.created_timestamp >= window_start,
            countable_status,
        ]
        if model_id is not None:
            filters.append(LlmTokenUsageDao.model_id == model_id)

        row = (
            self._query_for_tenant()
            .with_entities(
                func.coalesce(func.sum(LlmTokenUsageDao.input_tokens), 0),
                func.coalesce(func.sum(LlmTokenUsageDao.output_tokens), 0),
                func.coalesce(func.sum(LlmTokenUsageDao.cached_input_tokens), 0),
                func.coalesce(func.sum(LlmTokenUsageDao.reasoning_tokens), 0),
                func.coalesce(func.sum(LlmTokenUsageDao.total_tokens), 0),
                func.coalesce(func.sum(LlmTokenUsageDao.estimated_cost), 0),
                func.count(LlmTokenUsageDao.id),  # pylint: disable=not-callable
            )
            .filter(and_(*filters))
            .first()
        )
        if row is None:
            return WindowUsageTotals()
        return WindowUsageTotals(
            input_tokens=int(row[0] or 0),
            output_tokens=int(row[1] or 0),
            cached_input_tokens=int(row[2] or 0),
            reasoning_tokens=int(row[3] or 0),
            total_tokens=int(row[4] or 0),
            estimated_cost=Decimal(str(row[5] or 0)),
            request_count=int(row[6] or 0),
        )

    @staticmethod
    def _accumulate_bucket(
            buckets: dict[str, dict[str, Any]],
            key_field: str,
            key_value: str,
            dao: LlmTokenUsageDao,
            cost: Decimal,
    ) -> None:
        bucket = buckets.setdefault(
            key_value,
            {
                key_field: key_value,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "estimated_cost": Decimal("0"),
                "requests": 0,
            },
        )
        bucket["input_tokens"] += dao.input_tokens
        bucket["output_tokens"] += dao.output_tokens
        bucket["total_tokens"] += dao.total_tokens
        bucket["estimated_cost"] += cost
        bucket["requests"] += 1

    @staticmethod
    def _serialize_buckets(buckets: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{**item, "estimated_cost": float(item["estimated_cost"])} for item in buckets]

    def get_usage_breakdown(
            self,
            window_start: datetime,
            model_id: Optional[str] = None,
    ) -> dict[str, Any]:
        filters = [
            LlmTokenUsageDao.created_timestamp >= window_start,
            LlmTokenUsageDao.status.in_(["completed", "failed"]),
        ]
        if model_id is not None:
            filters.append(LlmTokenUsageDao.model_id == model_id)

        rows = (
            self._query_for_tenant()
            .filter(and_(*filters))
            .order_by(LlmTokenUsageDao.created_timestamp.asc())
            .all()
        )

        by_day: dict[str, dict[str, Any]] = {}
        by_caller: dict[str, dict[str, Any]] = {}
        by_model: dict[str, dict[str, Any]] = {}

        for dao in rows:
            ts = dao.created_timestamp or datetime.now(timezone.utc)
            day_key = ts.astimezone(timezone.utc).strftime("%Y-%m-%d")
            cost = (
                Decimal(str(dao.estimated_cost))
                if dao.estimated_cost is not None
                else Decimal("0")
            )
            self._accumulate_bucket(by_day, "date", day_key, dao, cost)
            self._accumulate_bucket(by_caller, "caller_source", dao.caller_source or "other", dao, cost)
            self._accumulate_bucket(by_model, "model_id", dao.model_id, dao, cost)

        return {
            "daily": self._serialize_buckets(list(by_day.values())),
            "by_caller": self._serialize_buckets(
                sorted(by_caller.values(), key=lambda x: x["total_tokens"], reverse=True)
            ),
            "by_model": self._serialize_buckets(
                sorted(by_model.values(), key=lambda x: x["total_tokens"], reverse=True)
            ),
        }
