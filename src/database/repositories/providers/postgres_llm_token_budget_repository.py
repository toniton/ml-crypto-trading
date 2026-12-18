from __future__ import annotations

from decimal import Decimal
from typing import List, Optional

from src.database.dao.llm_token_budget_dao import LlmTokenBudgetDao
from src.database.repositories.llm_token_budget_repository import (
    LlmTokenBudgetRepository,
)
from src.database.tenant_context import TenantContext
from src.entities.llm_token_budget import LlmTokenBudget


class PostgresLlmTokenBudgetRepository(LlmTokenBudgetRepository):
    """SQLAlchemy repository for tenant-scoped LLM token & monetary budgets."""

    @staticmethod
    def _to_decimal(value: object) -> Optional[Decimal]:
        if value is None:
            return None
        return Decimal(str(value))

    @classmethod
    def _dao_to_entity(cls, dao: LlmTokenBudgetDao) -> LlmTokenBudget:
        return LlmTokenBudget(
            id=dao.id,
            model_id=dao.model_id,
            policy_mode=dao.policy_mode,  # type: ignore[arg-type]
            daily_cost_limit=cls._to_decimal(dao.daily_cost_limit),
            monthly_cost_limit=cls._to_decimal(dao.monthly_cost_limit),
            daily_token_limit=dao.daily_token_limit,
            monthly_token_limit=dao.monthly_token_limit,
            max_input_tokens_per_request=dao.max_input_tokens_per_request,
            max_output_tokens_per_request=dao.max_output_tokens_per_request,
            warning_threshold_pct=dao.warning_threshold_pct,
            background_reserve_pct=dao.background_reserve_pct,
            enforcement_mode=dao.enforcement_mode,  # type: ignore[arg-type]
            custom_input_cost_per_1m=cls._to_decimal(dao.custom_input_cost_per_1m),
            custom_output_cost_per_1m=cls._to_decimal(dao.custom_output_cost_per_1m),
            custom_cached_input_cost_per_1m=cls._to_decimal(
                dao.custom_cached_input_cost_per_1m
            ),
            currency=dao.currency,
            created_timestamp=dao.created_timestamp,
            last_updated_timestamp=dao.last_updated_timestamp,
        )

    def _query_for_tenant(self):
        tenant_id = TenantContext.get_current_tenant_id()
        return self.database_session.query(LlmTokenBudgetDao).filter(
            LlmTokenBudgetDao.user_id == tenant_id
        )

    def save(self, entity: LlmTokenBudget) -> LlmTokenBudget:
        return self.save_budget(entity)

    def get(self, entity_id: str) -> Optional[LlmTokenBudget]:
        return self.get_by_model_id(entity_id)

    def update(self, entity_id: str, entity: LlmTokenBudget) -> LlmTokenBudget:
        payload = entity.model_copy(update={"model_id": entity_id})
        return self.save_budget(payload)

    def upsert(self, entity: LlmTokenBudget) -> None:
        self.save_budget(entity)

    def get_all(self) -> List[LlmTokenBudget]:
        daos = self._query_for_tenant().order_by(LlmTokenBudgetDao.model_id.asc()).all()
        return [self._dao_to_entity(dao) for dao in daos]

    def get_by_model_id(
            self,
            model_id: str,
            for_update: bool = False,
    ) -> Optional[LlmTokenBudget]:
        query = self._query_for_tenant().filter(LlmTokenBudgetDao.model_id == model_id)
        if for_update:
            bind = self.database_session.get_bind()
            if bind is not None and bind.dialect.name == "postgresql":
                query = query.with_for_update()
        dao = query.first()
        return self._dao_to_entity(dao) if dao is not None else None

    def save_budget(self, budget: LlmTokenBudget) -> LlmTokenBudget:
        dao = (
            self._query_for_tenant()
            .filter(LlmTokenBudgetDao.model_id == budget.model_id)
            .first()
        )
        if dao is None:
            dao = LlmTokenBudgetDao(model_id=budget.model_id)
            self.database_session.add(dao)

        dao.policy_mode = budget.policy_mode
        dao.daily_cost_limit = budget.daily_cost_limit
        dao.monthly_cost_limit = budget.monthly_cost_limit
        dao.daily_token_limit = budget.daily_token_limit
        dao.monthly_token_limit = budget.monthly_token_limit
        dao.max_input_tokens_per_request = budget.max_input_tokens_per_request
        dao.max_output_tokens_per_request = budget.max_output_tokens_per_request
        dao.warning_threshold_pct = budget.warning_threshold_pct
        dao.background_reserve_pct = budget.background_reserve_pct
        dao.enforcement_mode = budget.enforcement_mode
        dao.custom_input_cost_per_1m = budget.custom_input_cost_per_1m
        dao.custom_output_cost_per_1m = budget.custom_output_cost_per_1m
        dao.custom_cached_input_cost_per_1m = budget.custom_cached_input_cost_per_1m
        dao.currency = budget.currency

        self.database_session.flush()
        return self._dao_to_entity(dao)

    def delete_by_model_id(self, model_id: str) -> bool:
        count = (
            self._query_for_tenant()
            .filter(LlmTokenBudgetDao.model_id == model_id)
            .delete()
        )
        self.database_session.flush()
        return count > 0
