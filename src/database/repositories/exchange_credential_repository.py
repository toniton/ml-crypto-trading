from __future__ import annotations

import abc
from typing import Any, Optional

from src.database.repositories.base_repository import BaseRepository
from src.entities.exchange_credential import ExchangeCredential


class ExchangeCredentialRepository(BaseRepository[ExchangeCredential]):
    """Abstract repository interface for persisted exchange credentials."""

    @abc.abstractmethod
    def get_by_provider(self, provider: str) -> Optional[ExchangeCredential]:
        raise NotImplementedError()

    @abc.abstractmethod
    def save_credential(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            provider: str,
            api_key: Optional[str] = None,
            secret_key: Optional[str] = None,
            private_key: Optional[str] = None,
            extra_config: Optional[dict[str, Any]] = None,
    ) -> ExchangeCredential:
        raise NotImplementedError()

    @abc.abstractmethod
    def delete_by_provider(self, provider: str) -> bool:
        raise NotImplementedError()
