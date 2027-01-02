from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Optional

from api.interfaces.timeframe import Timeframe
from api.interfaces.trade_action import TradeAction
from src.core.interfaces.exchange_rest_builder import Endpoint, ExchangeRestBuilder
from src.core.interfaces.mapper import Mapper
from src.exchange.clients.ibkr.ibkr_mappers import (
    IBKRAccountBalanceMapper,
    IBKRCandleMapper,
    IBKRInstrumentMetadataMapper,
    IBKRMarketDataMapper,
    IBKROrderMapper,
)
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum


@dataclass(frozen=True)
class IBKREndpoint(Endpoint):
    """Descriptor for an IBKR TWS/IB Gateway socket operation."""

    local_op: str = ""


class IBKRRestBuilder(ExchangeRestBuilder[Any, Any]):
    """Request builder for Interactive Brokers TWS / IB Gateway operations."""

    def __init__(
            self,
            provider_name: str = ExchangeProvidersEnum.INTERACTIVE_BROKERS.value,
            use_settled_cash: bool = False,
            account_id: Optional[str] = None,
    ) -> None:
        super().__init__()
        self._provider_name = provider_name
        self._use_settled_cash = use_settled_cash
        self._account_id = account_id
        self._endpoint: Optional[IBKREndpoint] = None
        self._params: dict[str, Any] = {}

    def market_data(self, ticker_symbol: str) -> IBKRRestBuilder:
        self._endpoint = IBKREndpoint(
            path="reqMktData",
            private=False,
            mapper=IBKRMarketDataMapper(),
            local_op="market_data",
        )
        self._mapper = self._endpoint.mapper
        self._params = {"ticker_symbol": ticker_symbol}
        return self

    def candles(
            self,
            ticker_symbol: str,
            timeframe: Timeframe,
            start_time: Optional[float] = None,
            end_time: Optional[float] = None,
            limit: Optional[int] = None,
    ) -> IBKRRestBuilder:
        self._endpoint = IBKREndpoint(
            path="reqHistoricalData",
            private=False,
            mapper=IBKRCandleMapper(),
            local_op="candles",
        )
        self._mapper = self._endpoint.mapper
        self._params = {
            "ticker_symbol": ticker_symbol,
            "timeframe": timeframe,
            "start_time": start_time,
            "end_time": end_time,
            "limit": limit,
        }
        return self

    def account_balance(self) -> IBKRRestBuilder:
        mapper = IBKRAccountBalanceMapper(
            use_settled_cash=self._use_settled_cash,
            account_id=self._account_id,
        )
        self._endpoint = IBKREndpoint(
            path="accountValues+positions",
            private=True,
            mapper=mapper,
            local_op="account_balance",
        )
        self._mapper = mapper
        self._params = {}
        return self

    def account_fees(self) -> IBKRRestBuilder:
        self._endpoint = IBKREndpoint(
            path="local/account_fees",
            private=False,
            local_op="account_fees",
        )
        self._mapper = None
        self._params = {}
        return self

    def instrument_fees(self, ticker_symbol: str) -> IBKRRestBuilder:
        self._endpoint = IBKREndpoint(
            path="local/instrument_fees",
            private=False,
            local_op="instrument_fees",
        )
        self._mapper = None
        self._params = {"ticker_symbol": ticker_symbol}
        return self

    def instrument_metadata(self, ticker_symbol: str) -> IBKRRestBuilder:
        mapper = IBKRInstrumentMetadataMapper(provider_name=self._provider_name)
        self._endpoint = IBKREndpoint(
            path="reqContractDetails",
            private=False,
            mapper=mapper,
            local_op="instrument_metadata",
        )
        self._mapper = mapper
        self._params = {"ticker_symbol": ticker_symbol}
        return self

    def create_order(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            uuid: str,
            ticker_symbol: str,
            quantity: str,
            price: Decimal,
            trade_action: TradeAction,
            created_time: Optional[float] = None,
            metadata: Optional[dict[str, Any]] = None,
    ) -> IBKRRestBuilder:
        self._endpoint = IBKREndpoint(
            path="placeOrder",
            private=True,
            local_op="create_order",
        )
        self._mapper = None
        self._params = {
            "uuid": uuid,
            "ticker_symbol": ticker_symbol,
            "quantity": quantity,
            "price": price,
            "trade_action": trade_action,
            "created_time": created_time,
            "metadata": metadata or {},
        }
        return self

    def get_order(self, uuid: str) -> IBKRRestBuilder:
        mapper = IBKROrderMapper(provider_name=self._provider_name)
        self._endpoint = IBKREndpoint(
            path="openTrades+completedOrders",
            private=True,
            mapper=mapper,
            local_op="get_order",
        )
        self._mapper = mapper
        self._params = {"uuid": uuid}
        return self

    def get_open_orders(
            self, ticker_symbol: Optional[str] = None
    ) -> IBKRRestBuilder:
        self._endpoint = IBKREndpoint(
            path="openTrades",
            private=True,
            local_op="get_open_orders",
        )
        self._mapper = None
        self._params = {"ticker_symbol": ticker_symbol}
        return self

    def cancel_order(self, uuid: str) -> IBKRRestBuilder:
        self._endpoint = IBKREndpoint(
            path="cancelOrder",
            private=True,
            local_op="cancel_order",
        )
        self._mapper = None
        self._params = {"uuid": uuid}
        return self

    def get_endpoint(self) -> Optional[Endpoint]:
        return self._endpoint

    def get_params(self) -> dict[str, Any]:
        return self._params

    def mapper(self) -> Optional[Mapper[Any, Any]]:
        return self._mapper
