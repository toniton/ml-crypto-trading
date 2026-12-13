from __future__ import annotations

from decimal import Decimal
import threading
from typing import Any, ClassVar, Optional

import ccxt

from src.core.interfaces.exchange_credential_provider import ExchangeCredentialProvider
from src.core.interfaces.exchange_rest_service import ExchangeRestService, R
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.ccxt.ccxt_config_helper import CCXTClientConfigHelper
from src.exchange.clients.ccxt.ccxt_rest_builder import (
    CCXTEndpoint,
    CCXTExchangeRestBuilder,
)
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.logging.application_logging_mixin import ApplicationLoggingMixin


class CCXTExchangeRestService(ExchangeRestService, ApplicationLoggingMixin):
    """REST service delegating exchange operations to CCXT."""

    _SUPPORTED_PROVIDERS: ClassVar[set[ExchangeProvidersEnum]] = {
        ExchangeProvidersEnum.CCXT_BINANCE,
        ExchangeProvidersEnum.CCXT_KRAKEN,
        ExchangeProvidersEnum.CCXT_COINBASE,
        ExchangeProvidersEnum.CCXT_BYBIT,
        ExchangeProvidersEnum.CCXT_KUCOIN,
        ExchangeProvidersEnum.CCXT_REVOLUTX,
    }

    _CLASS_MAP: ClassVar[dict[ExchangeProvidersEnum, type]] = {
        ExchangeProvidersEnum.CCXT_BINANCE: ccxt.binance,
        ExchangeProvidersEnum.CCXT_KRAKEN: ccxt.kraken,
        ExchangeProvidersEnum.CCXT_COINBASE: ccxt.coinbase,
        ExchangeProvidersEnum.CCXT_BYBIT: ccxt.bybit,
        ExchangeProvidersEnum.CCXT_KUCOIN: ccxt.kucoin,
        ExchangeProvidersEnum.CCXT_REVOLUTX: ccxt.revolutx,  # pylint: disable=no-member
    }

    _VENUE_ORDER_ID_PROVIDERS: ClassVar[set[ExchangeProvidersEnum]] = {
        ExchangeProvidersEnum.CCXT_REVOLUTX,
    }

    def __init__(
            self,
            provider: ExchangeProvidersEnum,
            credential_manager: Optional[ExchangeCredentialProvider] = None,
    ) -> None:
        self._provider = provider
        self._credential_manager = credential_manager
        self._lock = threading.RLock()
        self._extra_config: dict[str, Any] = {}
        self._client_to_venue_order_id: dict[str, str] = {}

        if provider not in self._CLASS_MAP:
            raise ValueError(f"CCXT does not support exchange: {provider}")

        resolved = self._resolve_initial_credentials()
        self._extra_config = dict(resolved.extra_config or {})
        self._exchange = self._build_exchange(resolved)

    def _resolve_initial_credentials(self) -> ResolvedExchangeCredentials:
        return CCXTClientConfigHelper.resolve_credentials(
            self._provider,
            credential_manager=self._credential_manager,
            logger=self.app_logger,
        )

    def _build_exchange(self, credentials: ResolvedExchangeCredentials) -> ccxt.Exchange:
        exchange_class = self._CLASS_MAP.get(self._provider)
        if exchange_class is None:
            raise ValueError(f"CCXT does not support exchange: {self._provider}")

        ccxt_config = CCXTClientConfigHelper.build_ccxt_config(
            credentials,
            default_options={"fetchOpenOrders": {"warnWithoutSymbol": False}},
        )

        try:
            return exchange_class(ccxt_config)
        except AttributeError as exc:
            raise ValueError(f"CCXT does not support exchange: {self._provider}") from exc
        except ImportError as exc:
            raise ImportError(
                "ccxt library not installed. Install with: pip install ccxt"
            ) from exc

    def reload_credentials(self, credentials: ResolvedExchangeCredentials) -> None:
        """Rebuild the underlying CCXT client with updated credentials."""
        with self._lock:
            self._extra_config = dict(credentials.extra_config or {})
            self._exchange = self._build_exchange(credentials)

    def get_provider_name(self) -> str:
        return self._provider.value

    @classmethod
    def get_supported_providers(cls) -> set[ExchangeProvidersEnum]:
        return cls._SUPPORTED_PROVIDERS

    @staticmethod
    def _normalize_symbol(symbol: Optional[str]) -> Optional[str]:
        if symbol is None:
            return None
        return symbol.replace("_", "/").replace("-", "/")

    def execute(self, builder: CCXTExchangeRestBuilder) -> R:
        endpoint = builder.get_endpoint()
        if not endpoint or not isinstance(endpoint, CCXTEndpoint):
            raise ValueError("Invalid builder for CCXTExchangeRestService")

        method_map = {
            "fetch_ticker": self._fetch_ticker,
            "fetch_order_book": self._fetch_order_book,
            "fetch_ohlcv": self._fetch_ohlcv,
            "fetch_balance": self._fetch_balance,
            "fetch_trading_fees": self._fetch_trading_fees,
            "fetch_trading_fee": self._fetch_trading_fee,
            "create_order": self._create_order,
            "fetch_order": self._fetch_order,
            "fetch_open_orders": self._fetch_open_orders,
            "cancel_order": self._cancel_order,
            "fetch_instrument_metadata": self._fetch_instrument_metadata,
        }
        method = method_map.get(endpoint.method_name)
        if method is None or not callable(method):
            raise ValueError(f"Exchange does not support method: {endpoint.method_name}")
        response = method(**endpoint.params)

        mapper = builder.mapper()
        if mapper:
            return mapper.map(response)
        return response

    def _get_exchange(self) -> ccxt.Exchange:
        with self._lock:
            return self._exchange

    def _fetch_ticker(self, symbol: str) -> dict[str, Any]:
        exchange = self._get_exchange()
        return exchange.fetch_ticker(symbol=self._normalize_symbol(symbol))

    def _fetch_order_book(self, symbol: str, limit: Optional[int] = None) -> dict[str, Any]:
        exchange = self._get_exchange()
        norm = self._normalize_symbol(symbol)
        if limit is not None:
            return exchange.fetch_order_book(symbol=norm, limit=limit)
        return exchange.fetch_order_book(symbol=norm)

    def _fetch_ohlcv(
            self,
            symbol: str,
            timeframe: str,
            limit: Optional[int] = None,
            since: Optional[int] = None,
    ) -> list[list[Any]]:
        exchange = self._get_exchange()
        CCXTClientConfigHelper.validate_timeframe(exchange, self._provider, timeframe)
        kwargs: dict[str, Any] = {
            "symbol": self._normalize_symbol(symbol),
            "timeframe": timeframe,
        }
        if limit is not None:
            kwargs["limit"] = limit
        if since is not None:
            kwargs["since"] = since
        return exchange.fetch_ohlcv(**kwargs)

    def _fetch_balance(self) -> dict[str, Any]:
        return self._get_exchange().fetch_balance()

    def _fee_override_dict(self) -> Optional[dict[str, float]]:
        with self._lock:
            extra = dict(self._extra_config)
        raw_maker = extra.get("maker_fee_pct")
        raw_taker = extra.get("taker_fee_pct")
        if raw_maker is None or raw_taker is None:
            return None
        return {
            "maker": float(Decimal(str(raw_maker)) / Decimal("100")),
            "taker": float(Decimal(str(raw_taker)) / Decimal("100")),
        }

    def _fetch_trading_fees(self) -> dict[str, Any]:
        override = self._fee_override_dict()
        if override is not None:
            return override
        exchange = self._get_exchange()
        if isinstance(exchange.has, dict) and exchange.has.get("fetchTradingFees"):
            return exchange.fetch_trading_fees()
        trading_fees = exchange.fees.get("trading", {}) if isinstance(exchange.fees, dict) else {}
        return {
            "maker": trading_fees.get("maker", 0),
            "taker": trading_fees.get("taker", 0),
        }

    def _fetch_trading_fee(self, symbol: str) -> dict[str, Any]:
        override = self._fee_override_dict()
        if override is not None:
            return override
        exchange = self._get_exchange()
        norm = self._normalize_symbol(symbol)
        if isinstance(exchange.has, dict) and exchange.has.get("fetchTradingFee"):
            return exchange.fetch_trading_fee(symbol=norm)
        market = self._fetch_instrument_metadata(symbol)
        if isinstance(market, dict) and (
                market.get("maker") is not None or market.get("taker") is not None
        ):
            return {
                "maker": market.get("maker", 0),
                "taker": market.get("taker", 0),
            }
        trading_fees = exchange.fees.get("trading", {}) if isinstance(exchange.fees, dict) else {}
        return {
            "maker": trading_fees.get("maker", 0),
            "taker": trading_fees.get("taker", 0),
        }

    def _record_order_id_mapping(self, order: Any) -> None:
        if not isinstance(order, dict):
            return
        client_id = order.get("clientOrderId")
        venue_id = order.get("id")
        if client_id and venue_id:
            with self._lock:
                self._client_to_venue_order_id[str(client_id)] = str(venue_id)

    def _create_order(  # pylint: disable=too-many-arguments,too-many-positional-arguments
            self,
            symbol: str,
            type: str,  # pylint: disable=redefined-builtin
            side: str,
            amount: float,
            price: float,
            params: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        exchange = self._get_exchange()
        norm = self._normalize_symbol(symbol)
        response = exchange.create_order(
            symbol=norm,
            type=type,
            side=side,
            amount=amount,
            price=price,
            params=params or {},
        )
        self._record_order_id_mapping(response)
        if isinstance(params, dict) and params.get("clientOrderId") and isinstance(response, dict):
            if response.get("id"):
                with self._lock:
                    self._client_to_venue_order_id[str(params["clientOrderId"])] = str(
                        response["id"]
                    )
        return response

    def _fetch_open_orders(self, symbol: Optional[str] = None) -> list[dict[str, Any]]:
        exchange = self._get_exchange()
        if symbol:
            orders = exchange.fetch_open_orders(symbol=self._normalize_symbol(symbol))
        else:
            orders = exchange.fetch_open_orders()
        if isinstance(orders, list):
            for order in orders:
                self._record_order_id_mapping(order)
        return orders

    def _resolve_venue_order_id(self, order_id: str) -> str:
        if self._provider not in self._VENUE_ORDER_ID_PROVIDERS:
            return order_id

        with self._lock:
            cached = self._client_to_venue_order_id.get(order_id)
        if cached:
            return cached

        exchange = self._get_exchange()
        for fetcher in (exchange.fetch_open_orders, exchange.fetch_orders):
            try:
                orders = fetcher()
            except Exception as exc:  # pylint: disable=broad-except
                self.app_logger.debug(
                    "Venue order lookup failed on %s: %s", self._provider.value, exc
                )
                continue
            if not isinstance(orders, list):
                continue
            for order in orders:
                self._record_order_id_mapping(order)
                if isinstance(order, dict) and order.get("clientOrderId") == order_id:
                    resolved_id = order.get("id")
                    if resolved_id:
                        return str(resolved_id)
        return order_id

    def _fetch_order(self, id: str) -> dict[str, Any]:  # pylint: disable=redefined-builtin,invalid-name
        exchange = self._get_exchange()
        resolved_id = self._resolve_venue_order_id(id)
        order = exchange.fetch_order(id=resolved_id)
        self._record_order_id_mapping(order)
        return order

    def _cancel_order(self, id: str) -> Any:  # pylint: disable=redefined-builtin,invalid-name
        exchange = self._get_exchange()
        resolved_id = self._resolve_venue_order_id(id)
        return exchange.cancel_order(id=resolved_id)

    def _fetch_instrument_metadata(self, symbol: str) -> dict:
        markets = self._get_exchange().load_markets()
        if symbol in markets:
            return markets[symbol]
        slash_symbol = self._normalize_symbol(symbol)
        if slash_symbol and slash_symbol in markets:
            return markets[slash_symbol]
        normalized = symbol.upper().replace("/", "_").replace("-", "_")
        for key, market in markets.items():
            if key.upper().replace("/", "_").replace("-", "_") == normalized:
                return market
        return {}

    def builder(self) -> CCXTExchangeRestBuilder:
        return CCXTExchangeRestBuilder(self.get_provider_name())
