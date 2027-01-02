from __future__ import annotations

import threading
import time
from decimal import Decimal
from typing import Any, ClassVar, Literal, Optional

from api.interfaces.fees import Fees
from src.configuration.environment_config import (
    AlpacaCredentials,
    EnvironmentConfig,
)
from src.configuration.exchanges_config import ExchangesConfig
from src.core.interfaces.exchange_credential_provider import ExchangeCredentialProvider
from src.core.interfaces.exchange_rest_service import ExchangeRestService, R
from src.entities.exchange_credential import ResolvedExchangeCredentials
from src.exchange.clients.alpaca.alpaca_mappers import AlpacaBaseMapper
from src.exchange.clients.alpaca.alpaca_rest_builder import (
    AlpacaEndpoint,
    AlpacaRestBuilder,
)
from src.exchange.clients.alpaca.alpaca_timeframe import AlpacaSymbol
from src.exchange.interfaces.exchange_rest_manager import ExchangeProvidersEnum
from src.logging.application_logging_mixin import ApplicationLoggingMixin
from src.trading.helpers.request_helper import ExchangeRequestError, RequestHelper


class AlpacaRestService(ExchangeRestService, ApplicationLoggingMixin):
    """Native REST service for Alpaca Markets Trading and Market Data APIs."""

    _SUPPORTED_PROVIDERS: ClassVar[set[str]] = {
        ExchangeProvidersEnum.ALPACA.value,
    }
    DEFAULT_PAPER_ENDPOINT: ClassVar[str] = "https://paper-api.alpaca.markets"
    DEFAULT_LIVE_ENDPOINT: ClassVar[str] = "https://api.alpaca.markets"
    DEFAULT_DATA_ENDPOINT: ClassVar[str] = "https://data.alpaca.markets"
    METADATA_CACHE_TTL_SEC: ClassVar[float] = 300.0
    MAX_CANDLE_PAGES: ClassVar[int] = 100
    MAX_CANDLES_PER_PAGE: ClassVar[int] = 10_000

    def __init__(
            self,
            provider: Optional[str] = None,
            credential_manager: Optional[ExchangeCredentialProvider] = None,
    ) -> None:
        self._provider = (
            provider.strip().upper()
            if provider
            else ExchangeProvidersEnum.ALPACA.value
        )
        self._credential_manager = credential_manager
        self._lock = threading.RLock()
        self._paper_endpoint = self.DEFAULT_PAPER_ENDPOINT
        self._live_endpoint = self.DEFAULT_LIVE_ENDPOINT
        self._data_endpoint = self.DEFAULT_DATA_ENDPOINT
        self._trading_mode: str = "paper"
        self._data_feed: str = "iex"
        self._extended_hours: bool = False
        self._api_key: Optional[str] = None
        self._secret_key: Optional[str] = None
        self._extra_config: dict[str, Any] = {}
        self._client_to_venue_order_id: dict[str, str] = {}
        self._asset_cache: dict[str, tuple[float, Optional[dict[str, Any]]]] = {}
        self._load_initial_config()

    def _load_initial_config(self) -> None:
        alpaca_cfg = ExchangesConfig().alpaca
        self._paper_endpoint = alpaca_cfg.paper_rest_endpoint.rstrip("/")
        self._live_endpoint = alpaca_cfg.live_rest_endpoint.rstrip("/")
        self._data_endpoint = alpaca_cfg.data_rest_endpoint.rstrip("/")
        self._trading_mode = self._normalize_mode(alpaca_cfg.trading_mode)
        self._data_feed = self._normalize_feed(alpaca_cfg.data_feed)
        self._extended_hours = bool(alpaca_cfg.extended_hours)

        if self._credential_manager is not None:
            resolved = self._credential_manager.resolve_credentials(
                ExchangeProvidersEnum.ALPACA
            )
            self._apply_resolved(resolved)
            return

        creds = self._load_env_credentials(alpaca_cfg)
        if creds is None:
            return
        self._api_key = creds.api_key.strip() if creds.api_key else None
        if creds.secret_key is not None:
            self._secret_key = creds.secret_key.get_secret_value().strip() or None
        if creds.trading_mode:
            self._trading_mode = self._normalize_mode(creds.trading_mode)
        if creds.data_feed:
            self._data_feed = self._normalize_feed(creds.data_feed)
        if creds.extended_hours is not None:
            self._extended_hours = bool(creds.extended_hours)

    def _load_env_credentials(
            self, yaml_fallback: AlpacaCredentials
    ) -> Optional[AlpacaCredentials]:
        try:
            env_cfg = EnvironmentConfig()
            if env_cfg.alpaca is not None:
                return env_cfg.alpaca
        except Exception as exc:  # pylint: disable=broad-except
            self.app_logger.debug(
                "EnvironmentConfig unavailable for Alpaca fallback: %s", exc
            )
        return yaml_fallback

    def _apply_resolved(self, credentials: ResolvedExchangeCredentials) -> None:
        self._api_key = credentials.api_key
        self._secret_key = credentials.secret_key
        extra = dict(credentials.extra_config or {})
        self._extra_config = extra
        if extra.get("trading_mode"):
            self._trading_mode = self._normalize_mode(str(extra["trading_mode"]))
        else:
            self._trading_mode = "paper"
        if extra.get("data_feed"):
            self._data_feed = self._normalize_feed(str(extra["data_feed"]))
        else:
            self._data_feed = "iex"
        if "extended_hours" in extra and extra["extended_hours"] is not None:
            self._extended_hours = bool(extra["extended_hours"])
        else:
            self._extended_hours = False
        self._asset_cache.clear()

    @staticmethod
    def _normalize_mode(mode: Optional[str]) -> str:
        cleaned = (mode or "paper").strip().lower()
        return cleaned if cleaned in ("paper", "live") else "paper"

    @staticmethod
    def _normalize_feed(feed: Optional[str]) -> str:
        cleaned = (feed or "iex").strip().lower()
        return cleaned if cleaned in ("iex", "sip") else "iex"

    @classmethod
    def get_supported_providers(cls) -> set[str]:
        return cls._SUPPORTED_PROVIDERS

    def get_provider_name(self) -> str:
        return self._provider

    def has_private_credentials(self) -> bool:
        """Return True when both Alpaca API key and secret key are configured."""
        with self._lock:
            return bool(self._api_key and self._secret_key)

    def get_runtime_settings(self) -> tuple[Optional[str], Optional[str], str, str]:
        """Return (api_key, secret_key, trading_mode, data_feed) under lock."""
        with self._lock:
            return (
                self._api_key,
                self._secret_key,
                self._trading_mode,
                self._data_feed,
            )

    def reload_credentials(self, credentials: ResolvedExchangeCredentials) -> None:
        """Refresh Alpaca REST credentials and runtime options at runtime."""
        with self._lock:
            self._apply_resolved(credentials)

    def builder(self) -> AlpacaRestBuilder:
        return AlpacaRestBuilder()

    def resolve_asset_class(
            self, ticker_symbol: str
    ) -> Literal["us_equity", "crypto"]:
        """Resolve asset class from cached /v2/assets metadata or heuristic."""
        canonical = AlpacaSymbol.to_canonical_symbol(ticker_symbol)
        with self._lock:
            cached = self._asset_cache.get(canonical)
            if cached is not None:
                cached_at, payload = cached
                if (
                        payload is not None
                        and (time.monotonic() - cached_at) < self.METADATA_CACHE_TTL_SEC
                ):
                    asset_class = str(payload.get("class") or "us_equity").lower()
                    return "crypto" if asset_class == "crypto" else "us_equity"
        return "crypto" if AlpacaSymbol.is_crypto_symbol(ticker_symbol) else "us_equity"

    def discover_asset_class(
            self, ticker_symbol: str
    ) -> Literal["us_equity", "crypto"]:
        """Discover asset class via cached or live /v2/assets lookup before routing."""
        canonical = AlpacaSymbol.to_canonical_symbol(ticker_symbol)
        heuristic: Literal["us_equity", "crypto"] = (
            "crypto" if AlpacaSymbol.is_crypto_symbol(ticker_symbol) else "us_equity"
        )
        payload: Optional[dict[str, Any]] = None
        cache_hit = False
        with self._lock:
            cached = self._asset_cache.get(canonical)
            if (
                    cached is not None
                    and (time.monotonic() - cached[0]) < self.METADATA_CACHE_TTL_SEC
            ):
                payload = cached[1]
                cache_hit = True

        if not cache_hit and self.has_private_credentials():
            try:
                payload = self._fetch_asset_metadata(ticker_symbol, heuristic)
            except (ExchangeRequestError, RuntimeError, OSError) as exc:
                self.app_logger.warning(
                    "Asset class discovery failed for %s on %s; falling back to %s: %s",
                    ticker_symbol,
                    self._provider,
                    heuristic,
                    exc,
                )

        if isinstance(payload, dict):
            asset_class = str(payload.get("class") or "us_equity").lower()
            return "crypto" if asset_class == "crypto" else "us_equity"
        return heuristic

    def execute(self, builder: AlpacaRestBuilder) -> R:
        endpoint = builder.get_endpoint()
        if not endpoint or not isinstance(endpoint, AlpacaEndpoint):
            raise ValueError("Invalid builder type for AlpacaRestService")

        if endpoint.local_op in ("account_fees", "instrument_fees"):
            return self._compute_fees(builder.get_params().get("_ticker_symbol"))

        raw_response = self.execute_raw(builder)
        mapper = builder.mapper()
        return mapper.map(raw_response) if mapper else raw_response

    def execute_raw(self, builder: AlpacaRestBuilder) -> Any:
        """Execute an Alpaca REST builder and return raw parsed JSON response."""
        endpoint = builder.get_endpoint()
        if not endpoint or not isinstance(endpoint, AlpacaEndpoint):
            raise ValueError("Invalid builder type for AlpacaRestService")

        if endpoint.local_op in ("account_fees", "instrument_fees"):
            return self._compute_fees(builder.get_params().get("_ticker_symbol"))

        ticker_symbol = builder.get_params().get("_ticker_symbol")
        if isinstance(ticker_symbol, str) and endpoint.local_op in (
                "market_data",
                "candles",
                "create_order",
                "get_open_orders",
        ):
            asset_class = self.discover_asset_class(ticker_symbol)
            builder.rewrite_for_asset_class(ticker_symbol, asset_class)
            endpoint = builder.get_endpoint()
            assert endpoint is not None

        if endpoint.local_op == "account_balance":
            account_payload = self._send_request(self.builder().account_summary())
            positions_payload = self._send_request(self.builder().positions())
            return {
                "account": account_payload if isinstance(account_payload, dict) else {},
                "positions": (
                    positions_payload if isinstance(positions_payload, list) else []
                ),
            }

        if endpoint.local_op == "instrument_metadata":
            return self._fetch_asset_metadata(
                str(ticker_symbol or ""),
                endpoint.asset_class or "us_equity",
            )

        if endpoint.local_op == "market_data":
            if endpoint.asset_class == "us_equity":
                with self._lock:
                    builder.set_param("feed", self._data_feed)
            return self._send_request(builder)

        if endpoint.local_op == "candles":
            return self._execute_candles(builder)

        if endpoint.local_op == "cancel_order":
            raw_client_id = str(builder.get_params().get("_client_order_id", ""))
            if raw_client_id:
                venue_id = self._resolve_venue_order_id(raw_client_id)
                builder.replace_path_order_id(venue_id)
            return self._send_request(builder)

        if endpoint.local_op == "create_order":
            self._apply_extended_hours_default(builder)

        response = self._send_request(builder)
        if endpoint.local_op in ("create_order", "get_open_orders", "get_order"):
            self._record_order_mappings(response)
        return response

    def _apply_extended_hours_default(self, builder: AlpacaRestBuilder) -> None:
        endpoint = builder.get_endpoint()
        body = builder.get_body()
        if endpoint is None or body is None:
            return
        with self._lock:
            extended_hours = self._extended_hours
        if (
                extended_hours
                and endpoint.asset_class == "us_equity"
                and body.get("type") == "limit"
                and body.get("time_in_force") == "day"
                and "extended_hours" not in body
        ):
            body["extended_hours"] = True

    def _compute_fees(self, ticker_symbol: Optional[str]) -> Fees:
        with self._lock:
            extra = dict(self._extra_config)
        is_crypto = bool(
            ticker_symbol and self.discover_asset_class(ticker_symbol) == "crypto"
        )
        default_maker = (
            AlpacaBaseMapper.DEFAULT_CRYPTO_MAKER_FEE_PCT
            if is_crypto
            else AlpacaBaseMapper.DEFAULT_EQUITY_MAKER_FEE_PCT
        )
        default_taker = (
            AlpacaBaseMapper.DEFAULT_CRYPTO_TAKER_FEE_PCT
            if is_crypto
            else AlpacaBaseMapper.DEFAULT_EQUITY_TAKER_FEE_PCT
        )
        raw_maker = extra.get("maker_fee_pct")
        raw_taker = extra.get("taker_fee_pct")
        return Fees(
            maker_fee_pct=(
                Decimal(str(raw_maker)) if raw_maker is not None else default_maker
            ),
            taker_fee_pct=(
                Decimal(str(raw_taker)) if raw_taker is not None else default_taker
            ),
        )

    def _fetch_asset_metadata(
            self,
            ticker_symbol: str,
            asset_class: Literal["us_equity", "crypto"],
    ) -> Optional[dict[str, Any]]:
        canonical = AlpacaSymbol.to_canonical_symbol(ticker_symbol)
        now = time.monotonic()
        with self._lock:
            cached = self._asset_cache.get(canonical)
            if (
                    cached is not None
                    and (now - cached[0]) < self.METADATA_CACHE_TTL_SEC
            ):
                return cached[1]

        candidates: list[Literal["us_equity", "crypto"]] = [asset_class]
        alternate: Literal["us_equity", "crypto"] = (
            "us_equity" if asset_class == "crypto" else "crypto"
        )
        candidates.append(alternate)

        payload: Optional[dict[str, Any]] = None
        for candidate_class in candidates:
            req_builder = self.builder().instrument_metadata(
                ticker_symbol,
                asset_class=candidate_class,
            )
            try:
                result = self._send_request(req_builder)
            except ExchangeRequestError as exc:
                if exc.http_status == 404:
                    continue
                raise
            if isinstance(result, dict):
                payload = result
                break

        with self._lock:
            self._asset_cache[canonical] = (time.monotonic(), payload)
        return payload

    def _execute_candles(self, builder: AlpacaRestBuilder) -> dict[str, Any]:
        endpoint = builder.get_endpoint()
        assert endpoint is not None
        params = dict(builder.get_params())
        if endpoint.asset_class == "us_equity":
            with self._lock:
                params["feed"] = self._data_feed

        requested_limit = params.get("limit")
        remaining_limit = int(requested_limit) if requested_limit is not None else None
        if remaining_limit is None:
            params["limit"] = self.MAX_CANDLES_PER_PAGE

        collected_bars: list[dict[str, Any]] = []
        page_token: Optional[str] = None
        ticker_symbol = str(params.get("_ticker_symbol") or "")

        for _ in range(self.MAX_CANDLE_PAGES):
            page_params = dict(params)
            if page_token:
                page_params["page_token"] = page_token
            if remaining_limit is not None:
                page_params["limit"] = min(self.MAX_CANDLES_PER_PAGE, remaining_limit)

            page_builder = AlpacaRestBuilder()
            page_builder._set_endpoint(  # pylint: disable=protected-access
                endpoint,
                params=page_params,
            )
            payload = self._send_request(page_builder)
            if not isinstance(payload, dict):
                break

            page_bars = self._extract_page_bars(payload, ticker_symbol)
            collected_bars.extend(page_bars)

            if remaining_limit is not None:
                remaining_limit -= len(page_bars)
                if remaining_limit <= 0:
                    break

            next_token = payload.get("next_page_token")
            if not next_token or not page_bars:
                break
            page_token = str(next_token)

        return {"bars": collected_bars}

    @staticmethod
    def _extract_page_bars(
            payload: dict[str, Any], ticker_symbol: str
    ) -> list[dict[str, Any]]:
        bars = payload.get("bars")
        if isinstance(bars, list):
            return [item for item in bars if isinstance(item, dict)]
        if isinstance(bars, dict):
            canonical_target = AlpacaSymbol.to_canonical_symbol(ticker_symbol)
            for key, value in bars.items():
                if (
                        isinstance(value, list)
                        and AlpacaSymbol.to_canonical_symbol(str(key))
                        == canonical_target
                ):
                    return [item for item in value if isinstance(item, dict)]
            for value in bars.values():
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
        return []

    def _select_base_url_unlocked(
            self, api_scope: Literal["trading", "data"]
    ) -> str:
        if api_scope == "data":
            return self._data_endpoint
        if self._trading_mode == "live":
            return self._live_endpoint
        return self._paper_endpoint

    def _base_url_for(self, api_scope: Literal["trading", "data"]) -> str:
        with self._lock:
            return self._select_base_url_unlocked(api_scope)

    def _send_request(self, builder: AlpacaRestBuilder) -> Any:
        endpoint = builder.get_endpoint()
        assert endpoint is not None
        with self._lock:
            api_key = self._api_key
            secret_key = self._secret_key
            base_url = self._select_base_url_unlocked(endpoint.api_scope)
        if endpoint.private and (not api_key or not secret_key):
            raise ValueError("Alpaca credentials are not configured.")
        if api_key and secret_key:
            builder.sign(api_key, secret_key)
        request = builder.build_request(base_url)
        return RequestHelper.execute_request(request)

    def _record_order_mappings(self, response: Any) -> None:
        items = (
            response
            if isinstance(response, list)
            else ([response] if isinstance(response, dict) else [])
        )
        with self._lock:
            for item in items:
                if not isinstance(item, dict):
                    continue
                venue_id = item.get("id")
                client_id = item.get("client_order_id")
                if client_id and venue_id:
                    self._client_to_venue_order_id[str(client_id)] = str(venue_id)

    def _resolve_venue_order_id(self, client_order_id: str) -> str:
        with self._lock:
            cached = self._client_to_venue_order_id.get(client_order_id)
        if cached:
            return cached

        lookup_builder = self.builder().get_order(client_order_id)
        try:
            payload = self._send_request(lookup_builder)
        except ExchangeRequestError as exc:
            self.app_logger.debug(
                "Venue order lookup failed on %s for %s: %s",
                self._provider,
                client_order_id,
                exc,
            )
            return client_order_id

        self._record_order_mappings(payload)
        with self._lock:
            return self._client_to_venue_order_id.get(
                client_order_id, client_order_id
            )
