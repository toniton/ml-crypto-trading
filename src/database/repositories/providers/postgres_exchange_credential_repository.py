from __future__ import annotations

from typing import Any, List, Optional

from src.database.dao.exchange_credential_dao import ExchangeCredentialDao
from src.database.repositories.exchange_credential_repository import (
    ExchangeCredentialRepository,
)
from src.database.tenant_context import TenantContext
from src.entities.exchange_credential import ExchangeCredential


class PostgresExchangeCredentialRepository(ExchangeCredentialRepository):
    """SQLAlchemy repository for tenant-scoped exchange credentials."""

    @staticmethod
    def _normalize_provider(provider: str) -> str:
        return provider.strip().upper()

    @staticmethod
    def _dao_to_entity(dao: ExchangeCredentialDao) -> ExchangeCredential:
        return ExchangeCredential(
            id=dao.id,
            provider=dao.provider,
            api_key=dao.api_key,
            secret_key=dao.secret_key,
            private_key=dao.private_key,
            extra_config=dict(dao.extra_config or {}),
            created_timestamp=dao.created_timestamp,
            last_updated_timestamp=dao.last_updated_timestamp,
        )

    def _query_for_tenant(self):
        tenant_id = TenantContext.get_current_tenant_id()
        return self.database_session.query(ExchangeCredentialDao).filter(
            ExchangeCredentialDao.user_id == tenant_id
        )

    def save(self, entity: ExchangeCredential) -> ExchangeCredential:
        return self.save_credential(
            provider=entity.provider,
            api_key=entity.api_key,
            secret_key=entity.secret_key,
            private_key=entity.private_key,
            extra_config=entity.extra_config,
        )

    def get(self, entity_id: str) -> Optional[ExchangeCredential]:
        return self.get_by_provider(entity_id)

    def get_all(self) -> List[ExchangeCredential]:
        daos = self._query_for_tenant().all()
        return [self._dao_to_entity(dao) for dao in daos]

    def update(self, entity_id: str, entity: ExchangeCredential) -> ExchangeCredential:
        return self.save_credential(
            provider=entity_id,
            api_key=entity.api_key,
            secret_key=entity.secret_key,
            private_key=entity.private_key,
            extra_config=entity.extra_config,
        )

    def upsert(self, entity: ExchangeCredential) -> None:
        self.save(entity)

    def get_by_provider(self, provider: str) -> Optional[ExchangeCredential]:
        normalized = self._normalize_provider(provider)
        dao = (
            self._query_for_tenant()
            .filter(ExchangeCredentialDao.provider == normalized)
            .first()
        )
        return self._dao_to_entity(dao) if dao else None

    def save_credential(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            provider: str,
            api_key: Optional[str] = None,
            secret_key: Optional[str] = None,
            private_key: Optional[str] = None,
            extra_config: Optional[dict[str, Any]] = None,
    ) -> ExchangeCredential:
        normalized = self._normalize_provider(provider)
        dao = (
            self._query_for_tenant()
            .filter(ExchangeCredentialDao.provider == normalized)
            .first()
        )

        if dao is None:
            cleaned_extra = self._merge_extra_config({}, extra_config)
            dao = ExchangeCredentialDao(
                provider=normalized,
                api_key=api_key,
                secret_key=secret_key,
                private_key=private_key,
                extra_config=cleaned_extra,
            )
            self.database_session.add(dao)
        else:
            if api_key is not None:
                dao.api_key = api_key
            if secret_key is not None:
                dao.secret_key = secret_key
            if private_key is not None:
                dao.private_key = private_key
            if extra_config is not None:
                dao.extra_config = self._merge_extra_config(
                    dao.extra_config or {}, extra_config
                )

        self.database_session.flush()
        return self._dao_to_entity(dao)

    def delete_by_provider(self, provider: str) -> bool:
        normalized = self._normalize_provider(provider)
        count = (
            self._query_for_tenant()
            .filter(ExchangeCredentialDao.provider == normalized)
            .delete()
        )
        self.database_session.flush()
        return count > 0

    @staticmethod
    def _merge_extra_config(
            existing: dict[str, Any], updates: Optional[dict[str, Any]]
    ) -> dict[str, Any]:
        merged = dict(existing)
        if not updates:
            return merged
        for key, value in updates.items():
            if value is None or (isinstance(value, str) and value.strip() == ""):
                merged.pop(key, None)
            else:
                merged[key] = value.strip() if isinstance(value, str) else value
        return merged
