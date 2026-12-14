from __future__ import annotations

from abc import ABC, abstractmethod
from enum import Enum

from src.entities.exchange_credential import ResolvedExchangeCredentials


class ExchangeCredentialProvider(ABC):
    """Interface for resolving runtime credentials for exchange services."""

    @abstractmethod
    def resolve_credentials(
            self, provider: str | Enum
    ) -> ResolvedExchangeCredentials:
        """Resolve runtime credentials for the given exchange provider."""
