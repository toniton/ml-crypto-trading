from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable, Optional

from src.core.interfaces.auth_handler import AuthHandler
from src.core.interfaces.exchange_websocket_builder import ExchangeWebSocketBuilder
from src.core.interfaces.heartbeat_handler import HeartbeatHandler
from src.core.interfaces.subscription_data import SubscriptionVisibility
from src.entities.exchange_credential import ResolvedExchangeCredentials


class ExchangeWebSocketService(ABC):
    _on_reconnect: Optional[Callable] = None
    _on_error: Optional[Callable[[str, str, str], None]] = None
    _on_auth_result: Optional[Callable[[str, bool, int, str], None]] = None

    @abstractmethod
    def get_provider_name(self) -> str:
        pass

    @abstractmethod
    def get_websocket_url(self, visibility: SubscriptionVisibility) -> str:
        pass

    @abstractmethod
    def get_auth_request(self) -> dict:
        pass

    @abstractmethod
    def get_auth_handler(self) -> Optional[AuthHandler]:
        pass

    @abstractmethod
    def get_heartbeat_handler(self) -> Optional[HeartbeatHandler]:
        pass

    @abstractmethod
    def builder(self) -> ExchangeWebSocketBuilder:
        pass

    @abstractmethod
    def connect(self, callback: Callable):
        pass

    def set_reconnect_callback(self, callback: Optional[Callable]) -> None:
        self._on_reconnect = callback

    def set_error_callback(self, callback: Optional[Callable[[str, str, str], None]]) -> None:
        self._on_error = callback

    def set_auth_result_callback(
            self, callback: Optional[Callable[[str, bool, int, str], None]]
    ) -> None:
        self._on_auth_result = callback

    @abstractmethod
    def subscribe(self, builder: ExchangeWebSocketBuilder):
        pass

    @abstractmethod
    def unsubscribe(self, builder: ExchangeWebSocketBuilder):
        pass

    def reload_credentials(self, credentials: ResolvedExchangeCredentials) -> None:
        """Refresh runtime credentials when updated via settings."""
        del credentials
