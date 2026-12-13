from abc import ABC, abstractmethod
from typing import TypeVar

from pydantic import BaseModel

from src.core.interfaces.exchange_rest_builder import ExchangeRestBuilder
from src.entities.exchange_credential import ResolvedExchangeCredentials

T = TypeVar('T', bound=BaseModel)
R = TypeVar('R')


class ExchangeRestService(ABC):

    @abstractmethod
    def get_provider_name(self) -> str:
        pass

    @abstractmethod
    def execute(self, builder: ExchangeRestBuilder[T, R]) -> R:
        pass

    @abstractmethod
    def builder(self) -> ExchangeRestBuilder[T, R]:
        pass

    def reload_credentials(self, credentials: ResolvedExchangeCredentials) -> None:
        """Refresh runtime credentials when updated via settings."""
        del credentials
