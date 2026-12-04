from __future__ import annotations

import uuid
from typing import Optional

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
        current = self.get_policy_config()
        updates = req.model_dump(exclude_none=True, exclude={"actor"})
        merged_data = current.model_dump(mode="python")
        merged_data.update(updates)
        merged_data["policy_id"] = self.DEFAULT_POLICY_ID
        merged_data["updated_by"] = (req.actor or "operator").strip() or "operator"

        validated = PromotionPolicyConfig.model_validate(merged_data)
        with self._db_manager.get_unit_of_work() as uow:
            repo = uow.get_repository(PostgresPromotionPolicyRepository)
            saved = repo.save_policy(validated.model_dump(mode="python"))
            audit_repo = uow.get_repository(PostgresPromotionAuditRepository)
            audit_repo.record_event(
                event_id=f"evt_{uuid.uuid4().hex[:10]}",
                event_type="PROMOTION_POLICY_UPDATED",
                to_state="POLICY_ACTIVE",
                actor=merged_data["updated_by"],
                payload={
                    "previous": current.model_dump(mode="json"),
                    "updated": saved,
                },
            )
        return PromotionPolicyConfig.model_validate(saved)

    def reset_policy(self, actor: str = "operator") -> PromotionPolicyConfig:
        current = self.get_policy_config()
        clean_actor = (actor or "operator").strip() or "operator"
        defaults = PromotionPolicyConfig(
            policy_id=self.DEFAULT_POLICY_ID,
            updated_by=clean_actor,
        )
        with self._db_manager.get_unit_of_work() as uow:
            repo = uow.get_repository(PostgresPromotionPolicyRepository)
            saved = repo.save_policy(defaults.model_dump(mode="python"))
            audit_repo = uow.get_repository(PostgresPromotionAuditRepository)
            audit_repo.record_event(
                event_id=f"evt_{uuid.uuid4().hex[:10]}",
                event_type="PROMOTION_POLICY_RESET",
                to_state="POLICY_ACTIVE",
                actor=clean_actor,
                payload={
                    "previous": current.model_dump(mode="json"),
                    "updated": saved,
                },
            )
        return PromotionPolicyConfig.model_validate(saved)
