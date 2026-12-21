from __future__ import annotations

from abc import ABC, abstractmethod


class ExchangeHealthReporterInterface(ABC):
    """Interface for reporting exchange health and auth/circuit failures."""

    @abstractmethod
    def report_rest_success(self, exchange: str, operation: str) -> None:
        raise NotImplementedError()

    @abstractmethod
    def report_rest_failure(
            self,
            exchange: str,
            operation: str,
            exc: Exception,
            circuit_opened: bool = False,
    ) -> None:
        raise NotImplementedError()

    @abstractmethod
    def report_websocket_auth_result(
            self,
            exchange: str,
            authenticated: bool,
            code: int = 0,
            message: str = "",
    ) -> None:
        raise NotImplementedError()
