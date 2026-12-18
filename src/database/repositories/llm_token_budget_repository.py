from __future__ import annotations

import abc
from typing import List, Optional

from src.database.repositories.base_repository import BaseRepository
from src.entities.llm_token_budget import LlmTokenBudget


class LlmTokenBudgetRepository(BaseRepository[LlmTokenBudget]):
    """Repository interface for tenant-scoped LLM token & monetary budgets."""

    @abc.abstractmethod
    def get_by_model_id(
            self,
            model_id: str,
            for_update: bool = False,
    ) -> Optional[LlmTokenBudget]:
        raise NotImplementedError()

    @abc.abstractmethod
    def save_budget(self, budget: LlmTokenBudget) -> LlmTokenBudget:
        raise NotImplementedError()

    @abc.abstractmethod
    def delete_by_model_id(self, model_id: str) -> bool:
        raise NotImplementedError()

    @abc.abstractmethod
    def get_all(self) -> List[LlmTokenBudget]:
        raise NotImplementedError()
