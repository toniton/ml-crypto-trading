from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import json
import time
from typing import Any, Optional, TypeVar
from urllib.parse import urlencode, urlparse
from urllib.request import Request

from pydantic import BaseModel

from api.interfaces.account_balance import AccountBalance
from api.interfaces.candle import Candle
from api.interfaces.fees import Fees
from api.interfaces.instrument_metadata import InstrumentMetadata
from api.interfaces.market_data import MarketData
from api.interfaces.order import Order
from api.interfaces.timeframe import Timeframe
from api.interfaces.trade_action import TradeAction
from src.core.interfaces.exchange_rest_builder import Endpoint, ExchangeRestBuilder
from src.core.interfaces.mapper import Mapper
from src.exchange.clients.revolutx.revolutx_mappers import (
    RevolutXAccountBalanceMapper,
    RevolutXCandleMapper,
    RevolutXInstrumentMetadataMapper,
    RevolutXMarketDataMapper,
    RevolutXOrderMapper,
    RevolutXOrdersMapper,
)
from src.exchange.clients.revolutx.revolutx_signer import (
    RevolutXSigner,
    RevolutXSigningPayload,
)
from src.exchange.clients.revolutx.revolutx_timeframe import (
    RevolutXSymbol,
    RevolutXTimeframe,
)
from src.trading.helpers.request_helper import RequestHelper

T = TypeVar("T", bound=BaseModel)
R = TypeVar("R")


@dataclass(frozen=True)
class RevolutXEndpoint(Endpoint):
    """Endpoint definition including HTTP verb and local computed operations."""

    http_method: str = "GET"
    local_op: Optional[str] = None


class RevolutXRestBuilder(ExchangeRestBuilder[T, R]):
    """Fluent REST request builder for native Revolut X HTTP endpoints."""

    def __init__(self) -> None:
        super().__init__()
        self._endpoint: Optional[RevolutXEndpoint] = None
        self._params: dict[str, Any] = {}
        self._body: Optional[dict[str, Any]] = None
        self._signed_headers: dict[str, str] = {}

    def mapper(self) -> Optional[Mapper]:
        return self._mapper

    def get_endpoint(self) -> Optional[RevolutXEndpoint]:
        return self._endpoint

    def get_params(self) -> dict[str, Any]:
        return self._params

    def get_body(self) -> Optional[dict[str, Any]]:
        return self._body

    def set_region(self, region: Optional[str]) -> None:
        """Attach optional region query filter to public market data endpoints."""
        if (
                region
                and self._endpoint is not None
                and not self._endpoint.private
                and self._endpoint.local_op is None
        ):
            self._params["region"] = region.strip().upper()

    def replace_path_order_id(self, order_id: str) -> None:
        """Substitute the resolved venue_order_id in get_order / cancel_order paths."""
        if self._endpoint is None:
            return
        if self._endpoint.local_op == "get_order":
            self._endpoint = RevolutXEndpoint(
                path=f"/1.0/orders/{order_id}",
                private=True,
                mapper=self._endpoint.mapper,
                http_method="GET",
                local_op="get_order",
            )
        elif self._endpoint.local_op == "cancel_order":
            self._endpoint = RevolutXEndpoint(
                path=f"/1.0/orders/{order_id}",
                private=True,
                mapper=self._endpoint.mapper,
                http_method="DELETE",
                local_op="cancel_order",
            )

    def sign(
            self,
            api_key: str,
            secret_key: str,
            base_url: str = "https://revx.revolut.com/api",
    ) -> RevolutXRestBuilder:
        """Compute Ed25519 signature headers for private endpoints."""
        if self._endpoint is None or not self._endpoint.private:
            self._signed_headers = {}
            return self

        clean_base = base_url.rstrip("/")
        full_url, query_string, body_str = self._serialize_request_parts(clean_base)
        request_path = urlparse(full_url).path
        payload = RevolutXSigningPayload(
            method=self._endpoint.http_method,
            request_path=request_path,
            query_string=query_string,
            body=body_str,
        )
        self._signed_headers = RevolutXSigner.sign_headers(
            api_key=api_key,
            secret_key_pem=secret_key,
            payload=payload,
        )
        return self

    def build_request(self, base_url: str) -> Request:
        """Construct urllib Request matching exact signed path, query, and body."""
        if self._endpoint is None:
            raise RuntimeError("Endpoint not set before execution")
        clean_base = base_url.rstrip("/")
        _, query_string, body_str = self._serialize_request_parts(clean_base)
        path_with_query = (
            f"{self._endpoint.path}?{query_string}"
            if query_string
            else self._endpoint.path
        )
        data_bytes = body_str.encode("utf-8") if body_str else None
        headers = dict(self._signed_headers)
        if not self._endpoint.private and self._endpoint.http_method == "GET":
            headers.setdefault("Accept", "application/json")
        return RequestHelper.create_request(
            clean_base,
            path_with_query,
            method=self._endpoint.http_method,
            data=data_bytes,
            headers=headers or None,
        )

    def _serialize_request_parts(self, clean_base: str) -> tuple[str, str, str]:
        assert self._endpoint is not None
        query_items = [
            (k, v) for k, v in sorted(self._params.items()) if v is not None
        ]
        query_string = urlencode(query_items) if query_items else ""
        full_url = f"{clean_base}{self._endpoint.path}"
        body_str = (
            json.dumps(self._body, separators=(",", ":"))
            if self._body is not None
            else ""
        )
        return full_url, query_string, body_str

    def market_data(
            self, ticker_symbol: str
    ) -> RevolutXRestBuilder[T, Optional[MarketData]]:
        endpoint = RevolutXEndpoint(
            path="/1.0/public/tickers",
            private=False,
            mapper=RevolutXMarketDataMapper(ticker_symbol),
            http_method="GET",
        )
        return self._set_endpoint(
            endpoint,
            params={"symbols": RevolutXSymbol.to_api_symbol(ticker_symbol)},
        )

    def market_data_batch(
            self, ticker_symbols: list[str]
    ) -> RevolutXRestBuilder[T, Any]:
        """Build a batched GET /1.0/public/tickers request for multiple symbols."""
        unique_symbols = list(
            dict.fromkeys(
                RevolutXSymbol.to_api_symbol(symbol)
                for symbol in ticker_symbols
                if symbol and symbol.strip()
            )
        )
        if not unique_symbols:
            raise ValueError("At least one ticker symbol is required.")
        endpoint = RevolutXEndpoint(
            path="/1.0/public/tickers",
            private=False,
            mapper=None,
            http_method="GET",
        )
        return self._set_endpoint(
            endpoint,
            params={"symbols": ",".join(unique_symbols)},
        )

    def candles(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            ticker_symbol: str,
            timeframe: Timeframe,
            start_time: Optional[float] = None,
            end_time: Optional[float] = None,
            limit: Optional[int] = None,
    ) -> RevolutXRestBuilder[T, list[Candle]]:
        interval = RevolutXTimeframe.to_interval(timeframe)
        api_symbol = RevolutXSymbol.to_api_symbol(ticker_symbol)
        endpoint = RevolutXEndpoint(
            path=f"/1.0/public/candles/{api_symbol}",
            private=False,
            mapper=RevolutXCandleMapper(limit=limit),
            http_method="GET",
            local_op="candles",
        )
        until_ms = (
            int(end_time * 1000) if end_time is not None else int(time.time() * 1000)
        )
        params: dict[str, Any] = {
            "interval": interval,
            "until": until_ms,
        }
        if start_time is not None:
            params["since"] = int(start_time * 1000)
        return self._set_endpoint(endpoint, params=params)

    def account_balance(self) -> RevolutXRestBuilder[T, list[AccountBalance]]:
        endpoint = RevolutXEndpoint(
            path="/1.0/balances",
            private=True,
            mapper=RevolutXAccountBalanceMapper(),
            http_method="GET",
        )
        return self._set_endpoint(endpoint)

    def account_fees(self) -> RevolutXRestBuilder[T, Fees]:
        endpoint = RevolutXEndpoint(
            path="",
            private=False,
            mapper=None,
            local_op="account_fees",
        )
        return self._set_endpoint(endpoint)

    def instrument_fees(self, ticker_symbol: str) -> RevolutXRestBuilder[T, Fees]:
        endpoint = RevolutXEndpoint(
            path="",
            private=False,
            mapper=None,
            local_op="instrument_fees",
        )
        return self._set_endpoint(endpoint, params={"symbol": ticker_symbol})

    def instrument_metadata(
            self, ticker_symbol: str
    ) -> RevolutXRestBuilder[T, Optional[InstrumentMetadata]]:
        endpoint = RevolutXEndpoint(
            path="/1.0/public/configuration/pairs",
            private=False,
            mapper=RevolutXInstrumentMetadataMapper(ticker_symbol),
            http_method="GET",
            local_op="instrument_metadata",
        )
        return self._set_endpoint(endpoint)

    def create_order(  # pylint: disable=too-many-arguments,too-many-positional-arguments,unused-argument
            self,
            uuid: str,
            ticker_symbol: str,
            quantity: str,
            price: Decimal,
            trade_action: TradeAction,
            created_time: Optional[float] = None,
            metadata: Optional[dict[str, Any]] = None,
    ) -> RevolutXRestBuilder[T, None]:
        order_config = self._build_order_configuration(quantity, price, metadata)
        body = {
            "client_order_id": uuid,
            "symbol": RevolutXSymbol.to_api_symbol(ticker_symbol),
            "side": trade_action.value.lower(),
            "order_configuration": order_config,
        }
        endpoint = RevolutXEndpoint(
            path="/1.0/orders",
            private=True,
            mapper=None,
            http_method="POST",
            local_op="create_order",
        )
        return self._set_endpoint(endpoint, body=body)

    @staticmethod
    def _build_order_configuration(
            quantity: str, price: Decimal, metadata: Optional[dict[str, Any]]
    ) -> dict[str, Any]:
        meta = metadata if isinstance(metadata, dict) else {}
        order_type = str(meta.get("order_type") or meta.get("type") or "limit").lower()
        if order_type == "market":
            return {"market": {"base_size": str(quantity)}}

        limit_config: dict[str, Any] = {
            "base_size": str(quantity),
            "price": str(price),
            "time_in_force": str(meta.get("time_in_force") or "gtc").lower(),
        }
        exec_instructions = meta.get("execution_instructions")
        if exec_instructions:
            limit_config["execution_instructions"] = list(exec_instructions)
        return {"limit": limit_config}

    def get_order(self, uuid: str) -> RevolutXRestBuilder[T, Optional[Order]]:
        endpoint = RevolutXEndpoint(
            path=f"/1.0/orders/{uuid}",
            private=True,
            mapper=RevolutXOrderMapper(),
            http_method="GET",
            local_op="get_order",
        )
        return self._set_endpoint(endpoint, params={"_client_order_id": uuid})

    def get_open_orders(
            self, ticker_symbol: Optional[str] = None
    ) -> RevolutXRestBuilder[T, list[Order]]:
        endpoint = RevolutXEndpoint(
            path="/1.0/orders/active",
            private=True,
            mapper=RevolutXOrdersMapper(),
            http_method="GET",
            local_op="get_open_orders",
        )
        params: dict[str, Any] = {}
        if ticker_symbol:
            params["symbols"] = RevolutXSymbol.to_api_symbol(ticker_symbol)
        return self._set_endpoint(endpoint, params=params)

    def get_historical_orders(
            self,
            ticker_symbol: Optional[str] = None,
            start_date_ms: Optional[int] = None,
            end_date_ms: Optional[int] = None,
            limit: Optional[int] = None,
    ) -> RevolutXRestBuilder[T, list[Order]]:
        """Build GET /1.0/orders/historical request for closed/filled order lookup."""
        endpoint = RevolutXEndpoint(
            path="/1.0/orders/historical",
            private=True,
            mapper=RevolutXOrdersMapper(),
            http_method="GET",
            local_op="get_historical_orders",
        )
        params: dict[str, Any] = {}
        if ticker_symbol:
            params["symbols"] = RevolutXSymbol.to_api_symbol(ticker_symbol)
        if start_date_ms is not None:
            params["start_date"] = start_date_ms
        if end_date_ms is not None:
            params["end_date"] = end_date_ms
        if limit is not None:
            params["limit"] = limit
        return self._set_endpoint(endpoint, params=params)

    def cancel_order(self, uuid: str) -> RevolutXRestBuilder[T, None]:
        endpoint = RevolutXEndpoint(
            path=f"/1.0/orders/{uuid}",
            private=True,
            mapper=None,
            http_method="DELETE",
            local_op="cancel_order",
        )
        return self._set_endpoint(endpoint, params={"_client_order_id": uuid})

    def _set_endpoint(
            self,
            endpoint: RevolutXEndpoint,
            params: Optional[dict[str, Any]] = None,
            body: Optional[dict[str, Any]] = None,
    ) -> RevolutXRestBuilder:
        self._endpoint = endpoint
        self._mapper = endpoint.mapper
        self._params = dict(params) if params else {}
        self._body = dict(body) if body else None
        self._signed_headers = {}
        return self
