from __future__ import annotations

import uuid
from typing import Callable, Optional

from api.interfaces.promotion import (
    PromotionPolicyConfig,
    UpdatePromotionPolicyRequest,
)
from src.core.interfaces.database_manager import DatabaseManager
from src.database.repositories.providers.postgres_promotion_repository import (
    PostgresPromotionAuditRepository,
    PostgresPromotionPolicyRepository,
)
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.server.services.promotion_policy import PromotionPolicy


class PromotionPolicyService(ApplicationLoggingMixin):
    """Loads, updates, and audits persisted promotion gate policies."""

    DEFAULT_POLICY_ID = "default"

    def __init__(
            self,
            db_manager: DatabaseManager,
            authorized_approvers: Optional[set[str]] = None,
    ) -> None:
        self._db_manager = db_manager
        self._authorized_approvers = authorized_approvers

    def get_policy_config(self) -> PromotionPolicyConfig:
        with self._db_manager.get_unit_of_work() as uow:
            repo = uow.get_repository(PostgresPromotionPolicyRepository)
            stored = repo.get_policy(self.DEFAULT_POLICY_ID)
        if not stored:
            return PromotionPolicyConfig(policy_id=self.DEFAULT_POLICY_ID)
        return PromotionPolicyConfig.model_validate(stored)

    def get_active_policy(self) -> PromotionPolicy:
        return PromotionPolicy.from_config(
            self.get_policy_config(),
            authorized_approvers=self._authorized_approvers,
        )

    def update_policy(
            self,
            req: UpdatePromotionPolicyRequest,
    ) -> PromotionPolicyConfig:
        clean_actor = (req.actor or "operator").strip() or "operator"
        updates = req.model_dump(exclude_none=True, exclude={"actor"})

        def _build_next(current: PromotionPolicyConfig) -> PromotionPolicyConfig:
            merged_data = current.model_dump(mode="python")
            merged_data.update(updates)
            merged_data["policy_id"] = self.DEFAULT_POLICY_ID
            merged_data["updated_by"] = clean_actor
            return PromotionPolicyConfig.model_validate(merged_data)

        return self._mutate_policy(
            event_type="PROMOTION_POLICY_UPDATED",
            actor=clean_actor,
            build_next=_build_next,
        )

    def reset_policy(self, actor: str = "operator") -> PromotionPolicyConfig:
        clean_actor = (actor or "operator").strip() or "operator"
        defaults = PromotionPolicyConfig(
            policy_id=self.DEFAULT_POLICY_ID,
            updated_by=clean_actor,
        )
        return self._mutate_policy(
            event_type="PROMOTION_POLICY_RESET",
            actor=clean_actor,
            build_next=lambda _current: defaults,
        )

    def _mutate_policy(
            self,
            event_type: str,
            actor: str,
            build_next: Callable[[PromotionPolicyConfig], PromotionPolicyConfig],
    ) -> PromotionPolicyConfig:
        with self._db_manager.get_unit_of_work() as uow:
            repo = uow.get_repository(PostgresPromotionPolicyRepository)
            default_config = PromotionPolicyConfig(policy_id=self.DEFAULT_POLICY_ID)
            repo.ensure_policy_row(default_config.model_dump(mode="python"))
            stored = repo.get_policy(self.DEFAULT_POLICY_ID, for_update=True)
            current = (
                PromotionPolicyConfig.model_validate(stored)
                if stored
                else default_config
            )
            validated = build_next(current)
            saved = repo.save_policy(validated.model_dump(mode="python"))
            audit_repo = uow.get_repository(PostgresPromotionAuditRepository)
            audit_repo.record_event(
                event_id=f"evt_{uuid.uuid4().hex[:10]}",
                event_type=event_type,
                to_state="POLICY_ACTIVE",
                actor=actor,
                payload={
                    "previous": current.model_dump(mode="json"),
                    "updated": saved,
                },
            )
        return PromotionPolicyConfig.model_validate(saved)
