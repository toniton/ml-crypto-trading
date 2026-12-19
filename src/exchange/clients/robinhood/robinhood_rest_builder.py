from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import json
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
from src.exchange.clients.robinhood.robinhood_mappers import (
    RobinhoodAccountBalanceMapper,
    RobinhoodInstrumentMetadataMapper,
    RobinhoodMarketDataMapper,
    RobinhoodOrderMapper,
    RobinhoodOrdersMapper,
)
from src.exchange.clients.robinhood.robinhood_signer import (
    RobinhoodSigner,
    RobinhoodSigningPayload,
)
from src.exchange.clients.robinhood.robinhood_symbol import RobinhoodSymbol
from src.trading.helpers.request_helper import RequestHelper

T = TypeVar("T", bound=BaseModel)
R = TypeVar("R")


@dataclass(frozen=True)
class RobinhoodEndpoint(Endpoint):
    """Endpoint definition including HTTP verb and local/composite operations."""

    http_method: str = "GET"
    local_op: Optional[str] = None


class RobinhoodRestBuilder(ExchangeRestBuilder[T, R]):
    """Fluent REST request builder for native Robinhood Crypto HTTP endpoints."""

    DEFAULT_API_VERSION = "v1"
    SUPPORTED_API_VERSIONS = {"v1", "v2"}

    def __init__(self, api_version: str = DEFAULT_API_VERSION) -> None:
        super().__init__()
        normalized_version = (api_version or self.DEFAULT_API_VERSION).strip().lower()
        if normalized_version not in self.SUPPORTED_API_VERSIONS:
            raise ValueError(
                f"Unsupported Robinhood API version '{api_version}'. Expected 'v1' or 'v2'."
            )
        self._api_version = normalized_version
        self._endpoint: Optional[RobinhoodEndpoint] = None
        self._param_pairs: list[tuple[str, str]] = []
        self._client_order_id_lookup: Optional[str] = None
        self._body: Optional[dict[str, Any]] = None
        self._signed_headers: dict[str, str] = {}
        self._candle_request: Optional[dict[str, Any]] = None

    @property
    def api_version(self) -> str:
        """Return configured Robinhood API version ('v1' or 'v2')."""
        return self._api_version

    def mapper(self) -> Optional[Mapper]:
        return self._mapper

    def get_endpoint(self) -> Optional[RobinhoodEndpoint]:
        return self._endpoint

    def get_params(self) -> dict[str, Any]:
        params: dict[str, Any] = {}
        for key, value in self._param_pairs:
            if key in params:
                existing = params[key]
                if isinstance(existing, list):
                    existing.append(value)
                else:
                    params[key] = [existing, value]
            else:
                params[key] = value
        return params

    def get_param_pairs(self) -> list[tuple[str, str]]:
        """Return ordered query parameter pairs preserving repeated keys."""
        return list(self._param_pairs)

    def get_body(self) -> Optional[dict[str, Any]]:
        return self._body

    def get_candle_request(self) -> Optional[dict[str, Any]]:
        """Return parameters for a local/reference candle lookup operation."""
        return dict(self._candle_request) if self._candle_request is not None else None

    def pop_client_order_id_lookup(self) -> Optional[str]:
        """Return and clear the client_order_id pending venue ID resolution."""
        value = self._client_order_id_lookup
        self._client_order_id_lookup = None
        return value

    def set_account_number(self, account_number: str) -> None:
        """Attach v2 account_number query parameter if not already present."""
        clean_number = account_number.strip()
        if not clean_number:
            return
        if any(key == "account_number" for key, _ in self._param_pairs):
            return
        self._param_pairs.append(("account_number", clean_number))

    def replace_path_order_id(self, order_id: str) -> None:
        """Substitute the resolved Robinhood server order ID in path endpoints."""
        if self._endpoint is None:
            return
        prefix = f"/api/{self._api_version}/crypto/trading/orders/{order_id}"
        if self._endpoint.local_op == "get_order":
            self._endpoint = RobinhoodEndpoint(
                path=f"{prefix}/",
                private=True,
                mapper=self._endpoint.mapper,
                http_method="GET",
                local_op="get_order",
            )
        elif self._endpoint.local_op == "cancel_order":
            self._endpoint = RobinhoodEndpoint(
                path=f"{prefix}/cancel/",
                private=True,
                mapper=self._endpoint.mapper,
                http_method="POST",
                local_op="cancel_order",
            )

    def sign(
            self,
            api_key: str,
            secret_key: str,
            base_url: str = "https://trading.robinhood.com",
    ) -> RobinhoodRestBuilder:
        """Compute Ed25519 x-api-key / x-timestamp / x-signature headers."""
        if self._endpoint is None or not self._endpoint.private:
            self._signed_headers = {}
            return self

        path_with_query, body_str = self._serialize_request_parts(base_url)
        payload = RobinhoodSigningPayload(
            method=self._endpoint.http_method,
            request_path=path_with_query,
            body=body_str,
        )
        self._signed_headers = RobinhoodSigner.sign_headers(
            api_key=api_key,
            secret_key=secret_key,
            payload=payload,
        )
        return self

    def build_request(self, base_url: str) -> Request:
        """Construct urllib Request matching exact signed path, query, and body."""
        if self._endpoint is None:
            raise RuntimeError("Endpoint not set before execution")
        clean_base = base_url.rstrip("/")
        path_with_query, body_str = self._serialize_request_parts(clean_base)
        data_bytes = body_str.encode("utf-8") if body_str else None
        headers = dict(self._signed_headers)
        headers.setdefault("Accept", "application/json")
        return RequestHelper.create_request(
            clean_base,
            path_with_query,
            method=self._endpoint.http_method,
            data=data_bytes,
            headers=headers,
        )

    def _serialize_request_parts(self, base_url: str) -> tuple[str, str]:
        assert self._endpoint is not None
        base_path = urlparse(base_url.rstrip("/")).path.rstrip("/")
        endpoint_path = f"{base_path}{self._endpoint.path}"
        sorted_pairs = sorted(self._param_pairs, key=lambda pair: (pair[0], pair[1]))
        query_string = urlencode(sorted_pairs) if sorted_pairs else ""
        path_with_query = (
            f"{endpoint_path}?{query_string}" if query_string else endpoint_path
        )
        body_str = (
            json.dumps(self._body, separators=(",", ":"))
            if self._body is not None
            else ""
        )
        return path_with_query, body_str

    def accounts(self) -> RobinhoodRestBuilder[T, dict[str, Any]]:
        """Build GET /api/{ver}/crypto/trading/accounts/ request."""
        endpoint = RobinhoodEndpoint(
            path=f"/api/{self._api_version}/crypto/trading/accounts/",
            private=True,
            mapper=None,
            http_method="GET",
        )
        return self._set_endpoint(endpoint)

    def holdings(
            self, asset_code: Optional[str] = None
    ) -> RobinhoodRestBuilder[T, dict[str, Any]]:
        """Build GET /api/{ver}/crypto/trading/holdings/ request."""
        endpoint = RobinhoodEndpoint(
            path=f"/api/{self._api_version}/crypto/trading/holdings/",
            private=True,
            mapper=None,
            http_method="GET",
        )
        params: list[tuple[str, str]] = []
        if asset_code:
            params.append(("asset_code", asset_code.strip().upper()))
        return self._set_endpoint(endpoint, param_pairs=params)

    def account_balance(self) -> RobinhoodRestBuilder[T, list[AccountBalance]]:
        endpoint = RobinhoodEndpoint(
            path=f"/api/{self._api_version}/crypto/trading/accounts/",
            private=True,
            mapper=RobinhoodAccountBalanceMapper(),
            http_method="GET",
            local_op="account_balance",
        )
        return self._set_endpoint(endpoint)

    def market_data(
            self, ticker_symbol: str
    ) -> RobinhoodRestBuilder[T, Optional[MarketData]]:
        api_symbol = RobinhoodSymbol.to_api_symbol(ticker_symbol)
        endpoint = RobinhoodEndpoint(
            path="/api/v1/crypto/marketdata/best_bid_ask/",
            private=True,
            mapper=RobinhoodMarketDataMapper(ticker_symbol),
            http_method="GET",
            local_op="market_data",
        )
        return self._set_endpoint(endpoint, param_pairs=[("symbol", api_symbol)])

    def batch_market_data(
            self, ticker_symbols: list[str]
    ) -> RobinhoodRestBuilder[T, dict[str, Any]]:
        """Build batched GET /api/v1/crypto/marketdata/best_bid_ask/ request."""
        param_pairs = [
            ("symbol", RobinhoodSymbol.to_api_symbol(symbol))
            for symbol in sorted(set(ticker_symbols))
            if symbol
        ]
        endpoint = RobinhoodEndpoint(
            path="/api/v1/crypto/marketdata/best_bid_ask/",
            private=True,
            mapper=None,
            http_method="GET",
            local_op="batch_market_data",
        )
        return self._set_endpoint(endpoint, param_pairs=param_pairs)

    def candles(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            ticker_symbol: str,
            timeframe: Timeframe,
            start_time: Optional[float] = None,
            end_time: Optional[float] = None,
            limit: Optional[int] = None,
    ) -> RobinhoodRestBuilder[T, list[Candle]]:
        endpoint = RobinhoodEndpoint(
            path="",
            private=False,
            mapper=None,
            local_op="candles",
        )
        self._set_endpoint(endpoint)
        self._candle_request = {
            "ticker_symbol": ticker_symbol,
            "timeframe": timeframe,
            "start_time": start_time,
            "end_time": end_time,
            "limit": limit,
        }
        return self

    def account_fees(self) -> RobinhoodRestBuilder[T, Fees]:
        endpoint = RobinhoodEndpoint(
            path="",
            private=False,
            mapper=None,
            local_op="account_fees",
        )
        return self._set_endpoint(endpoint)

    def instrument_fees(self, ticker_symbol: str) -> RobinhoodRestBuilder[T, Fees]:
        endpoint = RobinhoodEndpoint(
            path="",
            private=False,
            mapper=None,
            local_op="instrument_fees",
        )
        return self._set_endpoint(endpoint, param_pairs=[("symbol", ticker_symbol)])

    def instrument_metadata(
            self, ticker_symbol: str
    ) -> RobinhoodRestBuilder[T, Optional[InstrumentMetadata]]:
        endpoint = RobinhoodEndpoint(
            path=f"/api/{self._api_version}/crypto/trading/trading_pairs/",
            private=True,
            mapper=RobinhoodInstrumentMetadataMapper(ticker_symbol),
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
    ) -> RobinhoodRestBuilder[T, None]:
        order_type, order_config_key, order_config = self._build_order_configuration(
            quantity, price, metadata
        )
        body: dict[str, Any] = {
            "client_order_id": str(uuid),
            "symbol": RobinhoodSymbol.to_api_symbol(ticker_symbol),
            "side": trade_action.value.lower(),
            "type": order_type,
            order_config_key: order_config,
        }
        endpoint = RobinhoodEndpoint(
            path=f"/api/{self._api_version}/crypto/trading/orders/",
            private=True,
            mapper=None,
            http_method="POST",
            local_op="create_order",
        )
        return self._set_endpoint(endpoint, body=body)

    @staticmethod
    def _build_order_configuration(
            quantity: str, price: Decimal, metadata: Optional[dict[str, Any]]
    ) -> tuple[str, str, dict[str, Any]]:
        meta = metadata if isinstance(metadata, dict) else {}
        order_type = str(meta.get("order_type") or meta.get("type") or "limit").lower()
        if order_type == "market":
            return "market", "market_order_config", {"asset_quantity": str(quantity)}

        limit_config: dict[str, Any] = {
            "asset_quantity": str(quantity),
            "limit_price": str(price),
            "time_in_force": str(meta.get("time_in_force") or "gtc").lower(),
        }
        return "limit", "limit_order_config", limit_config

    def get_order(self, uuid: str) -> RobinhoodRestBuilder[T, Optional[Order]]:
        endpoint = RobinhoodEndpoint(
            path=f"/api/{self._api_version}/crypto/trading/orders/{uuid}/",
            private=True,
            mapper=RobinhoodOrderMapper(),
            http_method="GET",
            local_op="get_order",
        )
        self._set_endpoint(endpoint)
        self._client_order_id_lookup = str(uuid)
        return self

    def get_open_orders(
            self, ticker_symbol: Optional[str] = None
    ) -> RobinhoodRestBuilder[T, list[Order]]:
        return self.get_orders(
            ticker_symbol=ticker_symbol,
            state="open",
            local_op="get_open_orders",
        )

    def get_orders(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            ticker_symbol: Optional[str] = None,
            state: Optional[str] = None,
            updated_at_start: Optional[str] = None,
            limit: Optional[int] = None,
            local_op: str = "get_orders",
    ) -> RobinhoodRestBuilder[T, list[Order]]:
        """Build GET /api/{ver}/crypto/trading/orders/ request with optional filters."""
        endpoint = RobinhoodEndpoint(
            path=f"/api/{self._api_version}/crypto/trading/orders/",
            private=True,
            mapper=RobinhoodOrdersMapper(),
            http_method="GET",
            local_op=local_op,
        )
        params: list[tuple[str, str]] = []
        if ticker_symbol:
            params.append(("symbol", RobinhoodSymbol.to_api_symbol(ticker_symbol)))
        if state:
            params.append(("state", state.strip().lower()))
        if updated_at_start:
            params.append(("updated_at_start", updated_at_start))
        if limit is not None:
            params.append(("limit", str(limit)))
        return self._set_endpoint(endpoint, param_pairs=params)

    def cancel_order(self, uuid: str) -> RobinhoodRestBuilder[T, None]:
        endpoint = RobinhoodEndpoint(
            path=f"/api/{self._api_version}/crypto/trading/orders/{uuid}/cancel/",
            private=True,
            mapper=None,
            http_method="POST",
            local_op="cancel_order",
        )
        self._set_endpoint(endpoint)
        self._client_order_id_lookup = str(uuid)
        return self

    def raw_path_get(
            self, path: str, param_pairs: Optional[list[tuple[str, str]]] = None
    ) -> RobinhoodRestBuilder[T, dict[str, Any]]:
        """Build an authenticated GET request for a pagination cursor URL."""
        endpoint = RobinhoodEndpoint(
            path=path,
            private=True,
            mapper=None,
            http_method="GET",
        )
        return self._set_endpoint(endpoint, param_pairs=param_pairs)

    def _set_endpoint(
            self,
            endpoint: RobinhoodEndpoint,
            param_pairs: Optional[list[tuple[str, str]]] = None,
            body: Optional[dict[str, Any]] = None,
    ) -> RobinhoodRestBuilder:
        self._endpoint = endpoint
        self._mapper = endpoint.mapper
        self._param_pairs = list(param_pairs) if param_pairs else []
        self._client_order_id_lookup = None
        self._body = dict(body) if body else None
        self._signed_headers = {}
        self._candle_request = None
        return self
