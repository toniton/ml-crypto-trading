from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from typing import Any, Literal, Optional, TypeVar
from urllib.parse import quote, urlencode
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
from src.exchange.clients.alpaca.alpaca_mappers import (
    AlpacaAccountBalanceMapper,
    AlpacaCandleMapper,
    AlpacaInstrumentMetadataMapper,
    AlpacaMarketDataMapper,
    AlpacaOrderMapper,
    AlpacaOrdersMapper,
)
from src.exchange.clients.alpaca.alpaca_timeframe import (
    AlpacaSymbol,
    AlpacaTimeframe,
)
from src.trading.helpers.request_helper import RequestHelper

T = TypeVar("T", bound=BaseModel)
R = TypeVar("R")


@dataclass(frozen=True)
class AlpacaEndpoint(Endpoint):
    """Endpoint definition routing between Alpaca Trading API and Data API."""

    http_method: str = "GET"
    local_op: Optional[str] = None
    api_scope: Literal["trading", "data"] = "trading"
    asset_class: Optional[Literal["us_equity", "crypto"]] = None


class AlpacaRestBuilder(ExchangeRestBuilder[T, R]):
    """Fluent REST request builder for native Alpaca Markets HTTP endpoints."""

    def __init__(self) -> None:
        super().__init__()
        self._endpoint: Optional[AlpacaEndpoint] = None
        self._params: dict[str, Any] = {}
        self._body: Optional[dict[str, Any]] = None
        self._headers: dict[str, str] = {}

    def mapper(self) -> Optional[Mapper]:
        return self._mapper

    def get_endpoint(self) -> Optional[AlpacaEndpoint]:
        return self._endpoint

    def get_params(self) -> dict[str, Any]:
        return self._params

    def get_body(self) -> Optional[dict[str, Any]]:
        return self._body

    def sign(self, api_key: str, secret_key: str) -> AlpacaRestBuilder:
        """Attach Alpaca APCA-API-KEY-ID and APCA-API-SECRET-KEY auth headers."""
        self._headers = {
            "APCA-API-KEY-ID": api_key,
            "APCA-API-SECRET-KEY": secret_key,
            "Accept": "application/json",
        }
        return self

    def build_request(self, base_url: str) -> Request:
        """Construct urllib Request with sorted query string and JSON body."""
        if self._endpoint is None:
            raise RuntimeError("Endpoint not set before execution")
        clean_base = base_url.rstrip("/")
        query_items = [
            (key, value)
            for key, value in sorted(self._params.items())
            if value is not None and not key.startswith("_")
        ]
        query_string = urlencode(query_items) if query_items else ""
        path_with_query = (
            f"{self._endpoint.path}?{query_string}"
            if query_string
            else self._endpoint.path
        )
        body_str = (
            json.dumps(self._body, separators=(",", ":"))
            if self._body is not None
            else ""
        )
        data_bytes = body_str.encode("utf-8") if body_str else None
        headers = dict(self._headers)
        headers.setdefault("Accept", "application/json")
        return RequestHelper.create_request(
            clean_base,
            path_with_query,
            method=self._endpoint.http_method,
            data=data_bytes,
            headers=headers,
        )

    def set_param(self, key: str, value: Any) -> AlpacaRestBuilder:
        """Set or overwrite a query parameter on the current builder."""
        self._params[key] = value
        return self

    def replace_path_order_id(self, venue_order_id: str) -> None:
        """Substitute the resolved Alpaca server order ID into cancel_order path."""
        if self._endpoint is None:
            return
        if self._endpoint.local_op == "cancel_order":
            self._endpoint = AlpacaEndpoint(
                path=f"/v2/orders/{venue_order_id}",
                private=True,
                mapper=None,
                http_method="DELETE",
                local_op="cancel_order",
                api_scope="trading",
            )

    def rewrite_for_asset_class(
            self,
            ticker_symbol: str,
            asset_class: Literal["us_equity", "crypto"],
    ) -> None:
        """Update endpoint path and parameters for the resolved asset class."""
        if self._endpoint is None or self._endpoint.asset_class == asset_class:
            return

        if self._endpoint.local_op == "market_data":
            self.market_data(ticker_symbol, asset_class=asset_class)
        elif self._endpoint.local_op == "candles":
            timeframe_str = self._params.get("timeframe")
            start_iso = self._params.get("start")
            end_iso = self._params.get("end")
            limit = self._params.get("limit")
            if asset_class == "crypto":
                api_symbol = AlpacaSymbol.to_api_symbol(ticker_symbol, "crypto")
                new_params: dict[str, Any] = {
                    "symbols": api_symbol,
                    "timeframe": timeframe_str,
                    "_ticker_symbol": ticker_symbol,
                }
                if start_iso is not None:
                    new_params["start"] = start_iso
                if end_iso is not None:
                    new_params["end"] = end_iso
                if limit is not None:
                    new_params["limit"] = limit
                self._set_endpoint(
                    AlpacaEndpoint(
                        path="/v1beta3/crypto/us/bars",
                        private=True,
                        mapper=self._mapper,
                        http_method="GET",
                        local_op="candles",
                        api_scope="data",
                        asset_class="crypto",
                    ),
                    params=new_params,
                )
            else:
                api_symbol = AlpacaSymbol.to_api_symbol(ticker_symbol, "us_equity")
                new_params = {
                    "timeframe": timeframe_str,
                    "_ticker_symbol": ticker_symbol,
                }
                if start_iso is not None:
                    new_params["start"] = start_iso
                if end_iso is not None:
                    new_params["end"] = end_iso
                if limit is not None:
                    new_params["limit"] = limit
                self._set_endpoint(
                    AlpacaEndpoint(
                        path=f"/v2/stocks/{quote(api_symbol, safe='')}/bars",
                        private=True,
                        mapper=self._mapper,
                        http_method="GET",
                        local_op="candles",
                        api_scope="data",
                        asset_class="us_equity",
                    ),
                    params=new_params,
                )
        elif self._endpoint.local_op == "create_order" and self._body is not None:
            api_symbol = AlpacaSymbol.to_api_symbol(ticker_symbol, asset_class)
            updated_body = dict(self._body)
            updated_body["symbol"] = api_symbol
            qty = str(updated_body.get("qty") or "0")
            order_type = str(updated_body.get("type") or "limit").lower()
            requested_tif = str(updated_body.get("time_in_force") or "").lower()
            updated_body["time_in_force"] = self._resolve_time_in_force(
                asset_class=asset_class,
                quantity=qty,
                requested_tif=requested_tif,
            )
            if asset_class == "crypto":
                updated_body.pop("extended_hours", None)
            elif (
                    order_type != "limit"
                    or updated_body["time_in_force"] != "day"
            ):
                updated_body.pop("extended_hours", None)
            self._body = updated_body
            self._endpoint = AlpacaEndpoint(
                path="/v2/orders",
                private=True,
                mapper=None,
                http_method="POST",
                local_op="create_order",
                api_scope="trading",
                asset_class=asset_class,
            )
        elif self._endpoint.local_op == "get_open_orders":
            api_symbol = AlpacaSymbol.to_api_symbol(ticker_symbol, asset_class)
            self._params["symbols"] = api_symbol
            self._endpoint = AlpacaEndpoint(
                path="/v2/orders",
                private=True,
                mapper=self._mapper,
                http_method="GET",
                local_op="get_open_orders",
                api_scope="trading",
                asset_class=asset_class,
            )
        elif self._endpoint.local_op == "instrument_metadata":
            self.instrument_metadata(ticker_symbol, asset_class=asset_class)

    def market_data(
            self,
            ticker_symbol: str,
            asset_class: Optional[Literal["us_equity", "crypto"]] = None,
    ) -> AlpacaRestBuilder[T, Optional[MarketData]]:
        resolved_class: Literal["us_equity", "crypto"] = asset_class or (
            "crypto" if AlpacaSymbol.is_crypto_symbol(ticker_symbol) else "us_equity"
        )
        api_symbol = AlpacaSymbol.to_api_symbol(ticker_symbol, resolved_class)
        if resolved_class == "crypto":
            endpoint = AlpacaEndpoint(
                path="/v1beta3/crypto/us/snapshots",
                private=True,
                mapper=AlpacaMarketDataMapper(ticker_symbol),
                http_method="GET",
                local_op="market_data",
                api_scope="data",
                asset_class="crypto",
            )
            return self._set_endpoint(
                endpoint,
                params={"symbols": api_symbol, "_ticker_symbol": ticker_symbol},
            )

        endpoint = AlpacaEndpoint(
            path=f"/v2/stocks/{quote(api_symbol, safe='')}/snapshot",
            private=True,
            mapper=AlpacaMarketDataMapper(ticker_symbol),
            http_method="GET",
            local_op="market_data",
            api_scope="data",
            asset_class="us_equity",
        )
        return self._set_endpoint(
            endpoint,
            params={"_ticker_symbol": ticker_symbol},
        )

    def candles(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            ticker_symbol: str,
            timeframe: Timeframe,
            start_time: Optional[float] = None,
            end_time: Optional[float] = None,
            limit: Optional[int] = None,
            asset_class: Optional[Literal["us_equity", "crypto"]] = None,
    ) -> AlpacaRestBuilder[T, list[Candle]]:
        api_tf = AlpacaTimeframe.to_api_timeframe(timeframe)
        resolved_class: Literal["us_equity", "crypto"] = asset_class or (
            "crypto" if AlpacaSymbol.is_crypto_symbol(ticker_symbol) else "us_equity"
        )
        api_symbol = AlpacaSymbol.to_api_symbol(ticker_symbol, resolved_class)
        params: dict[str, Any] = {
            "timeframe": api_tf,
            "_ticker_symbol": ticker_symbol,
        }
        if start_time is not None:
            params["start"] = self._epoch_to_rfc3339(start_time)
        if end_time is not None:
            params["end"] = self._epoch_to_rfc3339(end_time)
        if limit is not None:
            params["limit"] = min(10_000, max(1, int(limit)))

        if resolved_class == "crypto":
            params["symbols"] = api_symbol
            path = "/v1beta3/crypto/us/bars"
        else:
            path = f"/v2/stocks/{quote(api_symbol, safe='')}/bars"

        endpoint = AlpacaEndpoint(
            path=path,
            private=True,
            mapper=AlpacaCandleMapper(ticker_symbol=ticker_symbol, limit=limit),
            http_method="GET",
            local_op="candles",
            api_scope="data",
            asset_class=resolved_class,
        )
        return self._set_endpoint(endpoint, params=params)

    def account_balance(self) -> AlpacaRestBuilder[T, list[AccountBalance]]:
        endpoint = AlpacaEndpoint(
            path="/v2/account",
            private=True,
            mapper=AlpacaAccountBalanceMapper(),
            http_method="GET",
            local_op="account_balance",
            api_scope="trading",
        )
        return self._set_endpoint(endpoint)

    def account_summary(self) -> AlpacaRestBuilder[T, dict[str, Any]]:
        """Build GET /v2/account request for account status and connectivity check."""
        endpoint = AlpacaEndpoint(
            path="/v2/account",
            private=True,
            mapper=None,
            http_method="GET",
            local_op="account_summary",
            api_scope="trading",
        )
        return self._set_endpoint(endpoint)

    def positions(self) -> AlpacaRestBuilder[T, list[dict[str, Any]]]:
        """Build GET /v2/positions request for open holdings."""
        endpoint = AlpacaEndpoint(
            path="/v2/positions",
            private=True,
            mapper=None,
            http_method="GET",
            local_op="positions",
            api_scope="trading",
        )
        return self._set_endpoint(endpoint)

    def market_clock(self) -> AlpacaRestBuilder[T, dict[str, Any]]:
        """Build GET /v2/clock request for US equity market session status."""
        endpoint = AlpacaEndpoint(
            path="/v2/clock",
            private=True,
            mapper=None,
            http_method="GET",
            local_op="market_clock",
            api_scope="trading",
        )
        return self._set_endpoint(endpoint)

    def account_fees(self) -> AlpacaRestBuilder[T, Fees]:
        endpoint = AlpacaEndpoint(
            path="",
            private=False,
            mapper=None,
            local_op="account_fees",
            api_scope="trading",
        )
        return self._set_endpoint(endpoint)

    def instrument_fees(self, ticker_symbol: str) -> AlpacaRestBuilder[T, Fees]:
        endpoint = AlpacaEndpoint(
            path="",
            private=False,
            mapper=None,
            local_op="instrument_fees",
            api_scope="trading",
        )
        return self._set_endpoint(endpoint, params={"_ticker_symbol": ticker_symbol})

    def instrument_metadata(
            self,
            ticker_symbol: str,
            asset_class: Optional[Literal["us_equity", "crypto"]] = None,
    ) -> AlpacaRestBuilder[T, Optional[InstrumentMetadata]]:
        resolved_class: Literal["us_equity", "crypto"] = asset_class or (
            "crypto" if AlpacaSymbol.is_crypto_symbol(ticker_symbol) else "us_equity"
        )
        api_symbol = AlpacaSymbol.to_api_symbol(ticker_symbol, resolved_class)
        encoded = quote(api_symbol, safe="")
        endpoint = AlpacaEndpoint(
            path=f"/v2/assets/{encoded}",
            private=True,
            mapper=AlpacaInstrumentMetadataMapper(ticker_symbol),
            http_method="GET",
            local_op="instrument_metadata",
            api_scope="trading",
            asset_class=resolved_class,
        )
        return self._set_endpoint(
            endpoint,
            params={"_ticker_symbol": ticker_symbol},
        )

    def create_order(  # pylint: disable=too-many-arguments,too-many-positional-arguments,unused-argument
            self,
            uuid: str,
            ticker_symbol: str,
            quantity: str,
            price: Decimal,
            trade_action: TradeAction,
            created_time: Optional[float] = None,
            metadata: Optional[dict[str, Any]] = None,
    ) -> AlpacaRestBuilder[T, None]:
        meta = metadata if isinstance(metadata, dict) else {}
        asset_class: Literal["us_equity", "crypto"] = (
            "crypto" if AlpacaSymbol.is_crypto_symbol(ticker_symbol) else "us_equity"
        )
        order_type = str(meta.get("order_type") or meta.get("type") or "limit").lower()
        requested_tif = str(meta.get("time_in_force") or "").lower()
        time_in_force = self._resolve_time_in_force(
            asset_class=asset_class,
            quantity=str(quantity),
            requested_tif=requested_tif,
        )
        body: dict[str, Any] = {
            "symbol": AlpacaSymbol.to_api_symbol(ticker_symbol, asset_class),
            "qty": str(quantity),
            "side": trade_action.value.lower(),
            "type": order_type,
            "time_in_force": time_in_force,
            "client_order_id": uuid,
        }
        if order_type == "limit":
            body["limit_price"] = str(price)
        extended_hours = meta.get("extended_hours")
        if (
                extended_hours is True
                and asset_class == "us_equity"
                and order_type == "limit"
                and time_in_force == "day"
        ):
            body["extended_hours"] = True

        endpoint = AlpacaEndpoint(
            path="/v2/orders",
            private=True,
            mapper=None,
            http_method="POST",
            local_op="create_order",
            api_scope="trading",
            asset_class=asset_class,
        )
        return self._set_endpoint(
            endpoint,
            params={"_ticker_symbol": ticker_symbol},
            body=body,
        )

    def get_order(self, uuid: str) -> AlpacaRestBuilder[T, Optional[Order]]:
        endpoint = AlpacaEndpoint(
            path="/v2/orders:by_client_order_id",
            private=True,
            mapper=AlpacaOrderMapper(),
            http_method="GET",
            local_op="get_order",
            api_scope="trading",
        )
        return self._set_endpoint(endpoint, params={"client_order_id": uuid})

    def get_open_orders(
            self, ticker_symbol: Optional[str] = None
    ) -> AlpacaRestBuilder[T, list[Order]]:
        params: dict[str, Any] = {"status": "open", "limit": 500}
        if ticker_symbol:
            asset_class: Literal["us_equity", "crypto"] = (
                "crypto"
                if AlpacaSymbol.is_crypto_symbol(ticker_symbol)
                else "us_equity"
            )
            params["symbols"] = AlpacaSymbol.to_api_symbol(ticker_symbol, asset_class)
            params["_ticker_symbol"] = ticker_symbol
        endpoint = AlpacaEndpoint(
            path="/v2/orders",
            private=True,
            mapper=AlpacaOrdersMapper(),
            http_method="GET",
            local_op="get_open_orders",
            api_scope="trading",
        )
        return self._set_endpoint(endpoint, params=params)

    def cancel_order(self, uuid: str) -> AlpacaRestBuilder[T, None]:
        endpoint = AlpacaEndpoint(
            path=f"/v2/orders/{uuid}",
            private=True,
            mapper=None,
            http_method="DELETE",
            local_op="cancel_order",
            api_scope="trading",
        )
        return self._set_endpoint(endpoint, params={"_client_order_id": uuid})

    @staticmethod
    def _resolve_time_in_force(
            asset_class: Literal["us_equity", "crypto"],
            quantity: str,
            requested_tif: str,
    ) -> str:
        if asset_class == "crypto":
            if requested_tif in ("gtc", "ioc"):
                return requested_tif
            return "gtc"

        if AlpacaRestBuilder._is_fractional_quantity(quantity):
            return "day"
        if requested_tif in ("day", "gtc", "opg", "cls", "ioc", "fok"):
            return requested_tif
        return "day"

    @staticmethod
    def _is_fractional_quantity(quantity: str) -> bool:
        try:
            qty_dec = Decimal(quantity)
        except (InvalidOperation, ValueError, TypeError):
            return False
        return qty_dec != qty_dec.to_integral_value()

    @staticmethod
    def _epoch_to_rfc3339(epoch_seconds: float) -> str:
        dt = datetime.fromtimestamp(float(epoch_seconds), tz=timezone.utc)
        return dt.isoformat().replace("+00:00", "Z")

    def _set_endpoint(
            self,
            endpoint: AlpacaEndpoint,
            params: Optional[dict[str, Any]] = None,
            body: Optional[dict[str, Any]] = None,
    ) -> AlpacaRestBuilder:
        self._endpoint = endpoint
        self._mapper = endpoint.mapper
        self._params = dict(params) if params else {}
        self._body = dict(body) if body else None
        return self
